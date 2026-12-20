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
