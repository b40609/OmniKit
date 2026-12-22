"""長訊息換手回歸。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))

import anti_rot
import homes


def record(doc, text, **metadata):
    anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": text, **metadata}, 0, [])


@pytest.mark.parametrize("length", [0, 94, 95, 119, 120, 198, 199, 200, 201, 359, 360, 361, 4096, 32768])
@pytest.mark.parametrize("trigger", ["handoff", "compact"])
def test_recovery_prioritizes_latest_after_restart(tmp_path, length, trigger):
    home = tmp_path / "home"
    state = tmp_path / "state"
    env = homes.isolated_environ(home)
    doc = anti_rot.empty_anchors("demo")
    record(doc, "定案採用甲案。")
    for i in range(8):
        record(doc, f"{i}. 還要檢查什麼？" + "背景" * 80)
    record(doc, "文" * length + "改選乙案。未完項目丙丁。")
    record(doc, "改選戊案。", messageId="scheduled-task-message:example")
    record(doc, "改選己案。", createdBy="agent")
    record(doc, "是否改選庚案？")
    record(doc, "繼續")
    doc["hook_state"]["checkpoint_truncated"] = True
    anti_rot.save_anchors(doc, env=env, state_dir=state, home=home)
    saved = anti_rot.load_anchors("demo", env=env, state_dir=state, home=home)
    text = anti_rot.render_six_checks(saved, trigger=trigger)
    assert "改選乙案" in text and "未完項目丙丁" in text
    assert "戊案" not in text and "己案" not in text
    assert "庚案" not in text.split("4.")[0]
    assert len(text.encode()) <= 1200
    assert text.endswith(anti_rot.ANTIROT_SENTINEL_END)


def test_latest_reselection_and_masking():
    doc = anti_rot.empty_anchors("demo")
    marker = "example" * 5
    record(doc, "改選甲案，改選乙案。")
    record(doc, "改回甲案。待辦驗證。")
    record(doc, "文" * 4096 + f"。未完資料 token={marker}")
    text = anti_rot.render_six_checks(doc)
    assert "改回甲案" in text
    assert marker not in json.dumps(doc, ensure_ascii=False) + text
    assert anti_rot._resume_excerpts("是否改選乙案？") == {}
    assert anti_rot._safe_resume({"choice": None, "pending": 1}) == {}
    assert anti_rot._safe_resume({"choice": f"改選乙案 token={marker}"}).get("choice", "").find(marker) == -1


def test_legacy_anchor_uses_available_preview_without_replaying():
    doc = anti_rot.empty_anchors("old")
    doc["user_prompts"] = [{"turn": 1, "preview": "文" * 150 + "改選乙案。未完項目丙丁。"}]
    text = anti_rot.render_six_checks(doc)
    assert "改選乙案" in text and "未完項目丙丁" in text
    assert "resume" not in doc["user_prompts"][0]


@pytest.mark.parametrize("sep", ["?", "！", "!"])
def test_legacy_mask_before_split(sep):
    doc = anti_rot.empty_anchors("legacy")
    marker = "DUMMY" + "X" * 18
    doc["user_prompts"] = [{"turn": 1, "preview": f"未完資料 password=YYYY{sep}改選乙案_{marker}"}]
    assert marker not in anti_rot.render_six_checks(doc)


@pytest.mark.parametrize("suffix", ['token="example"', "password='example'", '{"api_key":"example"}',
                                     "說" * 37 + " token=example"])
def test_redacted_choice_survives_eviction(tmp_path, suffix):
    doc = anti_rot.empty_anchors("long")
    record(doc, "定案採用甲案。待辦事項一。")
    record(doc, "文" * 4096 + "。改選乙案 " + suffix + "。未完項目丙丁。")
    for i in range(90):
        record(doc, f"繼續{i}")
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    anti_rot.save_anchors(doc, **opts)
    text = anti_rot.render_six_checks(anti_rot.load_anchors("long", **opts))
    assert "改選乙案" in text and "未完項目丙丁" in text
    assert "example" not in text and len(text.encode()) <= 1200


def test_safety_budget_before_excerpts():
    doc = anti_rot.empty_anchors("limited")
    doc["touched_projects"] = ["ProjAlpha", "ProjBeta"]
    doc["metrics"].update(turns=510, handoff_count=1)
    record(doc, "1. 初始任務？" + "背景說明" * 30)
    record(doc, "文" * 400 + "。嚴禁刪除未備份分支與正式資料庫。")
    record(doc, "文" * 4096 + "。改選乙案" + "說明" * 18 + "。未完項目" + "背景" * 12)
    text = anti_rot.render_six_checks(doc, trigger="handoff")
    assert "嚴禁刪除" in text and "改選乙案" in text and "未完項目" in text
    assert len(text.encode()) <= 1200


@pytest.mark.parametrize("prefix", ['token="example"', 'token=none', 'token_budget=1200'])
def test_mask_keeps_following_clauses(prefix):
    doc = anti_rot.empty_anchors("demo")
    record(doc, "文" * 4096 + "。" + prefix + "，改選乙案，未完項目丙丁。")
    text = anti_rot.render_six_checks(doc)
    assert "改選乙案" in text and "未完項目丙丁" in text and "example" not in text


def test_r2_priority_and_mask():
    doc = anti_rot.empty_anchors("demo")
    doc["touched_projects"] = ["ProjAlpha", "ProjBeta"]
    doc["metrics"].update(turns=510, handoff_count=1)
    record(doc, "定案採用甲案" + "文" * 90)
    record(doc, "不要修改外部介面" + "文" * 90)
    record(doc, "文" * 400 + '。嚴禁刪除未備份分支 token="example"。')
    record(doc, "文" * 4096 + "。改選乙案。未完項目丙丁。")
    text = anti_rot.render_six_checks(doc, trigger="handoff")
    assert "嚴禁刪除" in text and "乙案" in text and "丙丁" in text
    assert "example" not in text and len(text.encode()) <= 1200


def test_migrate_before_eviction():
    doc = anti_rot.empty_anchors("demo")
    doc["metrics"]["user_turns"] = 2
    doc["user_prompts"] = [{"turn": 1, "preview": "定案採用甲案。"},
                           {"turn": 2, "preview": "文" * 150 + "改選乙案。未完項目丙丁。"}]
    for i in range(80):
        record(doc, f"繼續{i}")
    text = anti_rot.render_six_checks(doc)
    assert "改選乙案" in text and "未完項目丙丁" in text


FAKE_LONG = "DUMMY0" + "Xy9" * 4
FAKE_SHORT = "Dmy#7x"


@pytest.mark.parametrize("fake", [FAKE_LONG, FAKE_SHORT, "Dmy7;Xy9", "Dmy7!Xy9", "Dmy7?Xy9"])
@pytest.mark.parametrize("clause", [
    "改選乙案 credentials: admin {}",
    "改選乙案 憑證：demo / {}",
    "改選乙案，password: Basic {}",
    "credentials: admin {} 未完項目丙丁",
    "改選乙案 {} credentials: admin",
])
def test_value_with_spaces_never_reaches_excerpt(tmp_path, clause, fake):
    """值含空白時，敏感鍵後面的憑證不得經節錄落盤或注入；同訊息其他句子照常保留。"""
    doc = anti_rot.empty_anchors("spaced")
    record(doc, "文" * 400 + "。改回丁案。待辦戊己。" + clause.format(fake) + "。")
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    anti_rot.save_anchors(doc, **opts)
    disk = "".join(f.read_text(encoding="utf-8") for f in (tmp_path / "state").rglob("*") if f.is_file())
    saved = anti_rot.load_anchors("spaced", **opts)
    text = anti_rot.render_six_checks(saved, trigger="handoff")
    assert "改回丁案" in disk and "待辦戊己" in disk
    assert "改回丁案" in text and "待辦戊己" in text
    for leaked in (fake, "Xy9", "Dmy"):
        assert leaked not in disk and leaked not in text
