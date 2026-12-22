"""標籤式帳密遮罩回歸：短密碼、換行分隔、「帳密」寫法不得經交接錨點或記憶摘要帶出。憑證全為合成值。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))

import anti_rot
import cred_redact
import homes
import mem
import mem_notes

FAKE = "Zq7" + "Dmy"
SHORT = FAKE[:2]

LEAKY = [
    # 短密碼
    ("password: {s}", [SHORT]), ("password={s}x", [SHORT]), ("密碼：zqx", ["zqx"]), ("密碼：8317", ["8317"]),
    ('password="{s}"', [SHORT]), ("pwd: {s}", [SHORT]), ("PIN 碼：8317", ["8317"]),
    # 換行分隔
    ("password:\n{f}", [FAKE]), ("密碼：\r\n{f}", [FAKE]), ("密碼：\n\n  - {f}", [FAKE]), ("password\n: {f}", [FAKE]),
    ("密碼\n{f}", [FAKE]), ("密碼：\n```text\n{f}\n```", [FAKE]), ("帳密：\ndemo\n{f}", ["demo", FAKE]),
    ("帳密：demo\n{f}", ["demo", FAKE]), ("帳密如下\ndemo\n{f}", ["demo", FAKE]),
    # 「帳密」類寫法
    ("帳密：demo / {f}", ["demo", FAKE]), ("帳密：demo/{f}", ["demo", FAKE]), ("帳密 demo {f}", ["demo", FAKE]),
    ("帳密是 demo / {f}", ["demo", FAKE]), ("帳密：測試帳號 / {f}", [FAKE]), ("帳號密碼：demo {f}", [FAKE]),
    ("帳號/密碼：demo / {f}", [FAKE]), ("credentials: demo {f}", [FAKE]),
    # 沒有冒號、裝飾與表格
    ("密碼是 {f}", [FAKE]), ("密碼為{f}", [FAKE]), ("密碼 {f}", [FAKE]), ("password is {f}", [FAKE]), ("口令：{f}", [FAKE]),
    ("私鑰：{f}", [FAKE]), ("password: {s} Dmy", [SHORT, "Dmy"]), ("密碼 -> {f}", [FAKE]), ("**password:** {f}", [FAKE]),
    ("密碼（測試機）：{f}", [FAKE]), ("密碼：\u3000{f}", [FAKE]), ("| 密碼 | {f} |", [FAKE]), ("{f} 是密碼", [FAKE]),
    ("| 帳號 | 密碼 |\n|---|---|\n| demo | {f} |", [FAKE]),
]


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
@pytest.mark.parametrize("template", ["{}\n改選乙案。", "改選乙案 {}", "禁止外流 {}", "文" * 400 + "。改選乙案 {}"])
def test_handoff_anchor_never_carries_labeled_credential(tmp_path, raw, fakes, template):
    home, state = tmp_path / "home", tmp_path / "state"
    opts = {"env": homes.isolated_environ(home), "state_dir": state, "home": home}
    doc = anti_rot.empty_anchors("cred")
    text = template.format(raw.format(f=FAKE, s=SHORT))
    anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": text}, 0, [])
    path = anti_rot.save_anchors(doc, **opts)
    saved = anti_rot.load_anchors("cred", **opts)
    outputs = [path.read_text(encoding="utf-8"), anti_rot.render_six_checks(saved, trigger="handoff")]
    saved["hook_state"]["checkpoint_truncated"] = True
    outputs.append(anti_rot.render_six_checks(saved, trigger="compact"))
    for out in outputs:
        assert not [x for x in fakes if x in out]


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
def test_compact_summary_never_carries_labeled_credential(tmp_path, raw, fakes):
    env = homes.isolated_environ(tmp_path / "home")
    state = tmp_path / "state"
    text = "整理完成。\n" + raw.format(f=FAKE, s=SHORT) + "\n下一步跑測試。"
    got = mem_notes.write_note(state, "Demo", "summary", text, title="壓縮摘要（自動）", source="compact", env=env)
    assert got["ok"], got
    notes = list((state / "status").rglob("S-*.md"))
    assert notes
    body = "".join(p.read_text(encoding="utf-8") for p in notes)
    assert "整理完成" in body and "下一步跑測試" in body
    assert not [x for x in fakes if x in body]


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
def test_redaction_is_idempotent(tmp_path, raw, fakes):
    text = raw.format(f=FAKE, s=SHORT)
    once = anti_rot.redact_sensitive(text)
    assert anti_rot.redact_sensitive(once) == once
    summary = mem.redact(text, state_dir=tmp_path, env={})
    assert mem.redact(summary, state_dir=tmp_path, env={}) == summary


@pytest.mark.parametrize("text", [
    "密碼欄位改成必填", "密碼改用 bcrypt，改選乙案", "密碼長度改成 12 碼", "密碼 8-20 字", "帳密外洩修正 PR #127",
    "帳密：不要寫進檔案，改選乙案", "帳密：\n1. 不要寫進檔案\n2. 改選乙案", "password reset 流程", "password is required",
    "pass: 2713, skipped: 3", "token 預算 1200", "登入 / 密碼 頁面改版", "密碼：無", "以下提到帳密\n改選乙案",
])
def test_prose_about_passwords_is_kept(tmp_path, text):
    assert anti_rot.redact_sensitive(text) == text
    assert mem.redact(text, state_dir=tmp_path, env={}) == text


def test_text_after_credential_is_kept():
    assert anti_rot.redact_sensitive(f"密碼：{FAKE}，改選乙案") == "密碼：[REDACTED]，改選乙案"
    assert anti_rot.redact_sensitive(f"帳密：demo {FAKE} 改選乙案") == "帳密：[REDACTED_SPAN] 改選乙案"


@pytest.mark.parametrize("form", ['token="{}"', '{{"api_key":"{}"}}', "token={}"])
def test_ban_survives_reload_when_cut_hits_mask(tmp_path, form):
    """120 字截斷落在遮罩記號內時，禁令不得在重載後消失（PR #127 審查 F2）。"""
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    for pad in range(80, 118):
        doc = anti_rot.empty_anchors("cut")
        anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "嚴禁" + "刪" * pad + " " + form.format("example" * 3)}, 0, [])
        assert doc["safety_decisions"], pad
        anti_rot.save_anchors(doc, **opts)
        assert anti_rot.load_anchors("cut", **opts)["safety_decisions"] == doc["safety_decisions"], pad
        assert "example" not in json.dumps(doc["safety_decisions"]), pad


def test_long_single_line_stays_linear():
    import time

    for text in ("密碼" * 150_000, "密碼：ab " * 50_000, "帳密：\n" * 50_000):
        start = time.perf_counter()
        cred_redact.redact(text)
        assert time.perf_counter() - start < 10
