"""工具名冊三層處理與 omnikit-lab（2026-12-08 定案 Q4、Q7）的 pytest。

- validate：公開名冊不收 pending 卡（治理檢查擋 CI），真實名冊目前 0 張
- _omnikit：設了 OMNIKIT_LAB 才併入 lab 的卡與漏斗；壞卡略過；同 id 以公開名冊為準
- digest：lab 一段的提示、併入 lab 的 pending 卡
- record_decision：正式回寫（不指定資料目錄）時，approve_l2 的草稿與漏斗寫進 lab，不碰公開名冊
- build：評估紀錄面板不列 data/evals/README.md
- tiers.py：自我測試（三層規則、快照、輸出）
"""
from __future__ import annotations

import importlib
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
EVAL = ROOT / "engine" / "skills" / "omnikit-eval" / "scripts"
for p in (SCRIPTS, EVAL):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import _omnikit
import validate

PENDING = "id: {id}\nname: {id}\nslots: [{slot}]\nstatus: pending\nadded: '2026-11-01'\nurl: https://github.com/o/{id}\n"


def write_card(folder: Path, tid: str, slot: str = "browser", body: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{tid}.yaml"
    path.write_text(body if body is not None else PENDING.format(id=tid, slot=slot), encoding="utf-8")
    return path


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """假的 omnikit-lab：一張合格草稿、一張槽位不存在、一張跟公開卡同 id；結束後還原 _omnikit。"""
    root = tmp_path / "omnikit-lab"
    write_card(root / "data" / "tools", "lab-draft-ok", slot="memory")
    write_card(root / "data" / "tools", "lab-draft-bad-slot", slot="no-such-slot")
    write_card(root / "data" / "tools", "exa", slot="browser")
    (root / "data" / "funnel").mkdir(parents=True)
    monkeypatch.setenv("OMNIKIT_LAB", str(root))
    importlib.reload(_omnikit)
    yield root
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)


def test_public_roster_rejects_pending_cards(tmp_path):
    data = tmp_path / "data"
    write_card(data / "tools", "draft-x")
    (data / "tools" / "kept.yaml").write_text(
        "id: kept\nname: K\nslots: [browser]\nstatus: rejected\ndecided_at: '2026-11-04'\nreason: r\nadded: '2026-11-04'\n",
        encoding="utf-8")
    errs = validate.check_public_roster(data)
    assert len(errs) == 1 and "draft-x.yaml" in errs[0] and "omnikit-lab" in errs[0]
    assert any("draft-x.yaml" in e and "pending" in e for e in validate.check_governance(data))
    assert validate.check_public_roster(tmp_path / "no-data") == []


def test_real_public_roster_has_no_pending_cards():
    assert validate.check_public_roster(ROOT / "data") == []
    statuses = {validate.load_yaml(p)["status"] for p in (ROOT / "data" / "tools").glob("*.yaml")}
    assert "pending" not in statuses and statuses <= {"default", "trial", "on_demand", "assess", "rejected", "retired"}


def test_without_lab_only_public_roster(monkeypatch):
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)
    assert _omnikit.LAB is None
    assert _omnikit.FUNNEL == _omnikit.ROOT / "data" / "funnel"
    assert _omnikit.DRAFT_TOOLS == _omnikit.ROOT / "data" / "tools"
    assert not any(t.get("lab") for t in _omnikit.roster()["tools"].values())


def test_lab_cards_merge_into_roster(lab, capsys):
    assert _omnikit.LAB == lab
    assert _omnikit.FUNNEL == lab / "data" / "funnel"
    assert _omnikit.DRAFT_TOOLS == lab / "data" / "tools"
    tools = _omnikit.roster()["tools"]
    assert tools["lab-draft-ok"]["lab"] is True and tools["lab-draft-ok"]["status"] == "pending"
    assert "lab-draft-bad-slot" not in tools
    assert "名冊沒有這些槽位：no-such-slot" in capsys.readouterr().err
    assert tools["exa"]["status"] == "default" and not tools["exa"].get("lab")


def run_digest(*args) -> str:
    import digest
    out = io.StringIO()
    saved = sys.argv
    sys.argv = ["digest", "--no-usage", *args]
    try:
        with redirect_stdout(out):
            digest.main()
    finally:
        sys.argv = saved
    return out.getvalue()


def test_digest_lab_section(lab):
    text = run_digest("--today", "2027-06-01")
    assert "## 待評草稿（omnikit-lab）" in text and "1 張併進上面各段" in text
    assert "`lab-draft-ok`：lab-draft-ok｜memory｜pending" in text


def test_digest_hint_without_lab(monkeypatch):
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)
    text = run_digest()
    assert "沒設 OMNIKIT_LAB：只看公開名冊" in text and "## 評估漏斗" not in text


def test_record_decision_approve_l2_writes_draft_into_lab(lab):
    import record_decision
    importlib.reload(record_decision)
    before = sorted(p.name for p in (ROOT / "data" / "tools").glob("*.yaml"))
    res = record_decision.record_decision({
        "schema_version": "1.0", "tool_id": "lab-probe-tool", "target_repo": "acme/lab-probe-tool",
        "target_url": "https://github.com/acme/lab-probe-tool", "decision": "approve_l2",
        "decision_note": "pytest", "decided_at": "2026-12-09", "slots": ["browser"],
    }, state_dir=lab / "state")
    assert res["status"] == "ok", res
    assert Path(res["card_path"]) == lab / "data" / "tools" / "lab-probe-tool.yaml"
    assert Path(res["layer2_todo_path"]) == lab / "data" / "funnel" / "layer2-todo.md"
    assert validate.load_yaml(Path(res["card_path"]))["status"] == "pending"
    assert sorted(p.name for p in (ROOT / "data" / "tools").glob("*.yaml")) == before
    assert not (ROOT / "data" / "funnel").exists()


def test_build_eval_panel_skips_readme():
    import build
    html = build.eval_panel({"repo": "o/r"})
    assert "data/evals/README.md" not in html and "data/evals/2026-11-04-browser-u1.md" in html


def test_tiers_selftest():
    import tiers
    out = io.StringIO()
    with redirect_stdout(out):
        assert tiers.selftest() == 0
    assert "✗" not in out.getvalue()
