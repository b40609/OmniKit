"""標籤式帳密遮罩回歸：短密碼、換行分隔、「帳密」寫法不得經交接錨點或記憶摘要帶出。憑證全為合成值。"""
import json
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.cockpit import devmap, memory_view

sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import anti_rot
import cred_redact
import homes
import inbox
import mem
import mem_gate
import mem_notes
import mem_search
import omnikit_mem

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
    # .env 標籤行：值在下一行，標籤行被濾掉後不得剩下裸密碼
    ("PASSWORD=\n{f}", [FAKE]), ("DB_PASSWORD=\n{f}", [FAKE]), ("export SECRET=\n{f}", [FAKE]), ("DB_PASSWORD_PROD={f}", [FAKE]),
    # 引號成對
    ('帳密："acct_u" / "{f}"', ["acct_u", FAKE]), ("帳密：`acct_u` / `{f}`", ["acct_u", FAKE]),
    ("帳密：'acct_u' '{f}'", ["acct_u", FAKE]), ("帳密：「acct_u」「{f}」", ["acct_u", FAKE]),
    ('credentials: "acct_u" "{f}"', ["acct_u", FAKE]), ('帳號/密碼："acct_u" {f}', ["acct_u", FAKE]), ('帳密："" {f}', [FAKE]),
    ('"credentials": ["acct_u", "{f}"]', ["acct_u", FAKE]), ('credentials: [\n  "acct_u",\n  "{f}"\n]', ["acct_u", FAKE]),
    # 帳號一行、密碼下一行
    ("帳密：acct_u \n{f}", ["acct_u", FAKE]), ("帳密：`acct_u`\n{f}", ["acct_u", FAKE]), ('帳密："acct_u"\n"{f}"', ["acct_u", FAKE]),
    ("帳密：acct_u，\n{f}", ["acct_u", FAKE]), ("帳密：測試帳號\n{f}", [FAKE]), ("帳密：corp/acct_u\n{f}", ["acct_u", FAKE]),
    ("帳密：\n測試機 acct_u / {f}", [FAKE]), ("密碼：\n1. 測試機：{f}\n2. 正式機：{f}x", [FAKE]),
    # YAML 多行值與行尾註解
    ("password: |\n  {f}", [FAKE]), ("password: |-\n  {f}", [FAKE]), ("password: >\n  {f}", [FAKE]), ("password: # prod\n  {f}", [FAKE]),
    # 表格
    ("| 帳號 | 登入密碼 |\n|---|---|\n| demo | {f} |", [FAKE]), ("| User | DB Password |\n|---|---|\n| demo | {f} |", [FAKE]),
    ("| 帳號 | 密碼（測試） |\n|---|---|\n| demo | {f} |", [FAKE]), ("| 帳號 | 密碼 |\n|---|---|\n| demo | 「{f}」 |", [FAKE]),
    ("| 帳號 | 密碼 |\n|---|---|\n| demo | 測試 {f} |", [FAKE]), ("| 密碼 | -{f} |", [FAKE]), ("| 密碼 | :{f} |", [FAKE]),
    ("| 密碼 | 「{f}」 |", [FAKE]), ("帳號 | 密碼\ndemo | {f}", [FAKE]),
    # 全形括號、Unicode 空白、零寬字元
    ("密碼：【{f}】", [FAKE]), ("密碼：《{f}》", [FAKE]), ("密碼：〔{f}〕", [FAKE]), ("密碼：（{f}）", [FAKE]),
    ("密碼：\n\u3000{f}", [FAKE]), ("密碼：\n\xa0{f}", [FAKE]), ("密碼：\u2003{f}", [FAKE]), ("密碼：\u202f{f}", [FAKE]),
    ("密\u200b碼：{f}", [FAKE]), ("密碼\u200b：{f}", [FAKE]),
    # 複合鍵、弱標籤與變體寫法
    ("dbPwd: {f}", [FAKE]), ("userPw: {f}", [FAKE]), ("mySecret: {f}", [FAKE]), ("secret_key:\n{f}", [FAKE]), ("token:\n{f}", [FAKE]),
    ("pwd 是 {f}", [FAKE]), ("pw 是 {f}", [FAKE]), ("secret is {f}", [FAKE]), ("密碼是：{f}", [FAKE]), ("password is: {f}", [FAKE]),
    ("密碼 - {f}", [FAKE]), ("password for demo: {f}", [FAKE]), ('password: str = "{f}"', [FAKE]), ("ID/PW: acct_u / {f}", ["acct_u", FAKE]),
    # 標籤與值之間夾幾個字、XML
    ("密碼我設成 {f}", [FAKE]), ("密碼先用 {f}", [FAKE]), ("密碼應該是 {f}", [FAKE]), ("帳密我放這：acct_u / {f}", ["acct_u", FAKE]),
    ("密碼（舊）{f}，換新", [FAKE]), ("登入資訊：acct_u / {f}", ["acct_u", FAKE]), ("<password>{f}</password>", [FAKE]),
    # URI
    ("postgres://acct_u:{f}@db.local:5432/app", [FAKE]), ("redis://:{f}@127.0.0.1:6379", [FAKE]),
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
    if template == "{}\n改選乙案。" or template.startswith("改選乙案"):
        assert "改選乙案" in saved["user_prompts"][0]["preview"]  # 只遮帳密，旁邊的決定要留著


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
    assert "整理完成。" in body and "下一步跑測試。" in body  # 前後整句都要完整留著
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
    "pass: 12/12, fail: 0", "pass: 100%", "pass: 3 passed", "密碼改用 PBKDF2", "金鑰用 X25519", "憑證 X.509 更新", "密碼 TLS1.3 傳輸",
    "def login(password: str, secret: bool = False)", "見 docs/密碼/v1.md", "帳密 PR #131", "pwd: /home/demo/project",
    "密碼先改成必填", "密碼應該用 argon2id", "登入資訊：見內部文件", "<password>請輸入</password>",
    "密碼：不要寫進檔案", "金鑰：由環境變數讀取", "密鑰：交給維運保管", "憑證：放在金鑰圈",
    "| 密碼 | username |\n|---|---|\n| 必填 | 說明 |",
])
def test_prose_about_passwords_is_kept(tmp_path, text):
    assert anti_rot.redact_sensitive(text) == text
    assert mem.redact(text, state_dir=tmp_path, env={}) == text


def test_text_after_credential_is_kept():
    assert anti_rot.redact_sensitive(f"密碼：{FAKE}，改選乙案") == "密碼：[REDACTED]，改選乙案"
    assert anti_rot.redact_sensitive(f"帳密：demo {FAKE} 改選乙案") == "帳密：[REDACTED_SPAN] 改選乙案"
    assert anti_rot.clean_user_prompt(f"PASSWORD=\n{FAKE}\n改選乙案。") == "[REDACTED]\n改選乙案。"
    assert anti_rot.redact_sensitive(f"密碼：請用 {FAKE} 登入，改選乙案") == "密碼：請用 [REDACTED] 登入，改選乙案"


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


def test_mask_is_never_cut_in_half_when_rendered():
    for pad in range(60, 110):
        doc = anti_rot.empty_anchors("cut")
        anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "嚴禁" + "刪" * pad + f" 密碼：{FAKE}"}, 0, [])
        for trigger in ("handoff", "compact"):
            out = anti_rot.render_six_checks(doc, trigger=trigger)
            assert not re.search(r"\[RED(?!ACTED(?:_[A-Z]+)?\])", out), pad


def test_long_single_line_stays_linear():
    import time

    for text in ("密碼" * 150_000, "密碼：ab " * 50_000, "帳密：\n" * 50_000):
        start = time.perf_counter()
        cred_redact.redact(text)
        assert time.perf_counter() - start < 10


@pytest.mark.parametrize("make", [
    lambda n: "密碼\naccount" + " " * 6 * n + "X", lambda n: "密碼\n---" + " " * 6 * n + "X", lambda n: "密碼：中" * n,
    lambda n: "| 密碼 |\n|---|\n" * n, lambda n: "密碼「" * n, lambda n: "password/" * n, lambda n: "x credentials\nabc\n" * n,
    lambda n: "SECRET" * n, lambda n: "密碼" + "a" * 6 * n, lambda n: "密碼a" * n + "*" * n, lambda n: " " * 6 * n + "x",
], ids=["label-spaces", "rule-spaces", "clause", "tables", "open-quote", "slash", "header-lines", "env-name", "url-scheme",
        "stars", "spaces"])
def test_redaction_time_stays_linear(tmp_path, make):
    """R1 審查的平方級輸入（15 KB 曾要 3 到 12 秒）放大到約 100 KB：平方級會是數分鐘，線性遠低於門檻。"""
    text = make(17_000)
    for call in (cred_redact.redact, anti_rot.clean_user_prompt, lambda t: mem.redact(t, state_dir=tmp_path, env={})):
        start = time.perf_counter()
        call(text)
        assert time.perf_counter() - start < 10


# --- 舊資料：遮罩規則變嚴以前寫下的檔案，讀出來時也要遮 ---

OLD_CRED = f"帳密：acct_u / {FAKE}"
OLD_TITLE = "鯨魚儀表板" * 7 + f" {OLD_CRED}"  # 代號只取標題前 32 字，帳密放在後面才只測標題欄位


def test_old_anchor_file_is_cleaned_on_load(tmp_path):
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    doc = anti_rot.empty_anchors("old")
    doc["entity_bindings"] = [
        {"entity": f"密碼 {FAKE}", "path": "docs/plan.md", "op": "write"}, {"entity": "計畫", "path": "docs/ok.md", "op": "write"},
        {"entity": "x", "path": f"docs/password={FAKE}.md", "op": "write"},
    ]
    for key in anti_rot._RESUME_MARKERS:
        doc["hook_state"]["resume_" + key] = {"turn": 3, key: f"改選乙案，待辦：密碼 {FAKE}"}
    path = anti_rot.save_anchors(doc, **opts)
    assert FAKE in path.read_text(encoding="utf-8")
    got = anti_rot.load_anchors("old", **opts)
    assert FAKE not in json.dumps(got, ensure_ascii=False)
    assert [(b["entity"], b["path"]) for b in got["entity_bindings"]] == [("plan.md", "docs/plan.md"), ("計畫", "docs/ok.md")]
    for trigger in ("handoff", "compact"):
        assert FAKE not in anti_rot.render_six_checks(got, trigger=trigger)


def test_safe_resume_survives_load(tmp_path):
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    doc = anti_rot.empty_anchors("keep")
    anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "改選乙案。\n待辦：補測試。"}, 0, [])
    kept = {k: doc["hook_state"][k] for k in ("resume_choice", "resume_pending")}
    anti_rot.save_anchors(doc, **opts)
    loaded = anti_rot.load_anchors("keep", **opts)["hook_state"]
    assert {k: loaded[k] for k in kept} == kept


@pytest.fixture()
def old_memory(tmp_path, monkeypatch):
    """用「還沒有標籤式遮罩」的規則寫出整套記憶（真相檔、索引、對話原文庫、考慮過的帳本），再換回現在的規則。"""
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: [str(tmp_path / "no-such-temp")])
    state, home, proj = tmp_path / "state", tmp_path / "home", tmp_path / "work" / "Demo"
    for p in (state / "mem", home, proj / ".git"):
        p.mkdir(parents=True)
    (state / "mem" / "projects.json").write_text(json.dumps({"projects": [{"id": "Demo", "path": str(proj)}]}), encoding="utf-8")
    env = homes.isolated_environ(home)
    talk = tmp_path / "sess-old.jsonl"
    talk.write_text("".join(json.dumps({
        "type": role, "timestamp": "2026-12-01T08:00:00Z",
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
    }, ensure_ascii=False) + "\n" for role, text in [
        ("user", f"幫我查鯨魚儀表板登入失敗。{OLD_CRED}"), ("assistant", f"鯨魚儀表板的原因是逾時。{OLD_CRED}\n下一步補測試。"),
    ]), encoding="utf-8")
    with monkeypatch.context() as old:
        old.setattr(cred_redact, "redact", lambda s, *_a, **_k: s)
        old.setattr(cred_redact, "RULES_VERSION", 0)
        ids = {
            "pitfall": mem_notes.write_note(state, "Demo", "pitfall", f"鯨魚儀表板踩坑。{OLD_CRED}", title=OLD_TITLE, env=env)["id"],
            "summary": mem_notes.write_note(state, "Demo", "summary", f"鯨魚儀表板摘要。{OLD_CRED}", title=OLD_TITLE, env=env)["id"],
            "decision": mem.decide(state, "Demo", title=OLD_TITLE, slug="whale", why=f"逾時 {OLD_CRED}", revisit_when=f"改版 {OLD_CRED}",
                                   decided_by="user", source="使用者原話", env=env)["id"],
        }
        mem.index_session_incremental(state, "Demo", talk, provider="claude", session_id="sess-old", env=env)
        inbox.record_considered(state, "Demo", [{"text": f"鯨魚快取 {OLD_CRED}", "reason": f"太貴 {OLD_CRED}", "revisit_when": f"改版 {OLD_CRED}"}],
                                provider="claude", session_id="sess-old", env=env)
    leaked = [p for p in state.rglob("*") if p.is_file() and FAKE.encode() in p.read_bytes()]
    assert {p.name for p in leaked} >= {"index.sqlite", "episodic.sqlite"} and any(p.suffix == ".md" for p in leaked)
    return {"state": state, "home": home, "env": env, "ids": ids}


def _clean(out, *keep):
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
    assert FAKE not in text and "acct_u" not in text
    for word in keep:
        assert word in text
    return text


def test_old_memory_is_masked_on_every_read_path(old_memory):
    state, env, home, ids = (old_memory[k] for k in ("state", "env", "home", "ids"))
    # 先測不會重建索引的讀取點，舊索引還在
    _clean(memory_view.search(state, "Demo", "鯨魚儀表板", env=env, home=home), "鯨魚")
    _clean(memory_view.project_view(state, "Demo", env=env, home=home), "鯨魚")
    _clean(mem_search.search(state, "Demo", "鯨魚儀表板", env=env), "鯨魚")
    rows = mem_search.search(state, "Demo", "逾時", kinds={"episodic"}, env=env)["results"]
    assert rows
    _clean(rows, "ep:claude:sess-old", "逾時")
    for doc_id in [*ids.values(), *(r["id"] for r in rows)]:
        _clean(mem_search.get(state, "Demo", doc_id, env=env), "鯨魚")
        _clean(mem_search.context(state, "Demo", doc_id, query="鯨魚", env=env), "鯨魚")
    _clean(mem.recall(state, "Demo", "鯨魚儀表板", env=env), "鯨魚")
    _clean(mem_notes.backfill_excerpt(state, "Demo", "sess-old", env=env), "鯨魚", "下一步補測試")
    _clean(omnikit_mem._list_rows(state, "Demo", "", 20, env=env), "鯨魚")
    _clean(inbox.collect_project_considered(state, "Demo"), "鯨魚", "太貴")
    _clean(mem_notes.render_start(state, "Demo", "", env=env), "鯨魚")


def test_index_is_rebuilt_when_redaction_rules_change(old_memory):
    """規則版本進了摘要：舊 index.sqlite 視為過期，重建後不再含舊規則漏掉的內容。"""
    state, env = old_memory["state"], old_memory["env"]
    db = mem.mem_dir(state, "Demo") / "index.sqlite"
    assert FAKE.encode() in db.read_bytes()
    assert mem._index_integrity_state(db, mem.compute_source_digest(state, "Demo", "personal")) == (False, True)
    mem.recall(state, "Demo", "鯨魚", env=env)
    assert FAKE.encode() not in db.read_bytes()


def test_decision_id_and_source_do_not_carry_credentials(tmp_path):
    env = homes.isolated_environ(tmp_path / "home")
    got = mem.decide(tmp_path, "Demo", title=f"密碼 {FAKE} 改放金鑰圈", why="避免外洩", revisit_when="換工具時", decided_by="user",
                     source=f"使用者原話：{OLD_CRED}", env=env)
    assert got["ok"], got
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files and FAKE.lower() not in " ".join(str(p) for p in files).lower()
    assert not [p.name for p in files if FAKE.lower().encode() in p.read_bytes().lower()]


@pytest.mark.parametrize("body", ["password: |\n  {f}", "密碼：\n1. 測試機：{f}\n2. 正式機：{f}x", "PASSWORD=\n{f}"])
def test_cockpit_masks_before_joining_lines(tmp_path, body):
    text = "踩坑紀錄。\n" + body.format(f=FAKE)
    row = memory_view._row("pitfall", {"id": "P-1"}, text, state_dir=tmp_path, env={})
    assert FAKE not in row["body"] and "踩坑紀錄" in row["body"]
    clip = devmap._redact_clip(text, state_dir=tmp_path, env={})
    assert FAKE not in clip and "踩坑紀錄" in clip
