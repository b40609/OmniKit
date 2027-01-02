import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine/scripts"))
import acceptance


def test_pinned_opt_in():
    card = yaml.safe_load((ROOT / "data/tools/ponytail.yaml").read_text(encoding="utf8"))
    assert card["status"] == "on_demand" and card["context_cost"] == 0
    assert "c01848810e995f356b91dfcf5d1d24fa8c5dda67" in card["url"]
    assert (ROOT / card["sources"][0]).is_file()
    assert "無法直接執行" in card["notes"]
    assert "Copyright (c) 2026 DietrichGebert" in card["notes"]
    assert card["url"].split("/skills/")[0] + "/LICENSE" in card["notes"]


@pytest.mark.parametrize("second,result,expected", [
    ("已啟動", "fail", True), ("有權限", "fail", False), ("已啟動", "timeout", False),
])
def test_replay(tmp_path, capsys, second, result, expected):
    path = tmp_path / "attempts.json"
    rows = [{"check": "ready", "premise": p, "fix": str(i), "result": result}
            for i, p in enumerate(["已啟動", second])]
    path.write_text(json.dumps(rows))
    assert acceptance.main(["diagnose", "--attempts", str(path)]) == 0
    assert ("推翻" in capsys.readouterr().err) == expected
    assert not acceptance.premise_hint([rows[0], rows[0]])
    assert not acceptance.premise_hint([rows[0], dict(rows[1], check="other")])


def test_failed_verification_keeps_exit(tmp_path, monkeypatch, capsys):
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"check": "health", "premise": "started", "fix": fix, "result": "fail"}
                                for fix in ("retry", "wait")]))
    monkeypatch.setattr(acceptance, "prepare", lambda *_: ({"app": {}}, {}, "pin", "version"))
    monkeypatch.setattr(acceptance, "read", lambda *_: {})
    monkeypatch.setattr(acceptance, "verify", lambda *_: ["failed"])
    args = ["verify", "--baseline", "pin", "--report", "proof.json", "--attempts", str(path)]
    assert acceptance.main(args) == 1
    assert "推翻" in capsys.readouterr().err
