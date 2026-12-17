"""跨對話決策與交付落差，僅使用合成專案。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine/scripts"))
import acceptance
import anti_rot
import done_check
import homes
import papercut


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    for key, value in homes.isolated_environ(tmp_path, {}).items():
        monkeypatch.setenv(key, value)
    (tmp_path / "design.md").write_text("入口及四分頁", encoding="utf-8")
    (tmp_path / "app.js").write_text("const label = '新增';", encoding="utf-8")

    def row(key, kind, name, expected, **extra):
        return {"id": key, "intent": name, "decision": name, "source": "design.md:1", "status": "待驗證",
                "references": ["design.md"], "cases": {name: {"kind": kind, "expect": expected}}, **extra}
    probe = tmp_path / "measure.py"
    probe.write_text(
        "import json, sys, pathlib\n"
        "count = int(pathlib.Path('app.js').read_text().split()[-1])\n"
        "print(json.dumps({'tasks': {'kind':'state','observed':{'count':count}}}))\n",
        encoding="utf-8",
    )
    doc = {"probeSha256": acceptance.sha(probe.read_bytes()), "sources": ["design.md"], "inputs": ["app.js"], "decisions": [
        row("old", "visual", "previous", {"tabs": 5}),
        row("navigation", "spec", "tabs", {"tabs": 4}, replaces=["old"]),
        row("add", "journey", "home", {"visible": 1}),
        row("retry", "state", "tasks", {"count": 1}),
        row("first", "human", "discovery", {"found": True}),
    ]}
    return write(tmp_path / "ACCEPTANCE.json", doc)


def test_resume_rejects_lost_intent_and_missing_attachment(project):
    active, retired, pin, _ = acceptance.prepare(project)
    assert retired == {"old": "navigation"} and "old" not in active
    args = ["resume", "--manifest", str(project), "--baseline", pin]
    assert acceptance.main(args) == 2
    args.extend(["--review", str(write(project.parent / "read.json", review(project)))])
    assert acceptance.main(args) == 0
    doc = acceptance.read(project)
    doc["decisions"].pop()
    write(project, doc)
    assert acceptance.main(args) == 2
    doc["sources"].append("missing.html")
    write(project, doc)
    with pytest.raises(FileNotFoundError):
        acceptance.prepare(project)


def test_evidence_is_versioned_and_scoped(project):
    plan = acceptance.prepare(project)
    result = {"kind": "visual", "observed": {"visible": 1}}
    report = {"version": plan[3], "observations": {"home": result}}
    assert acceptance.grade(plan, report, ["add"])
    result.update(kind="journey", observed={"visible": 0})
    assert acceptance.grade(plan, report, ["add"])
    result.update(observed={"visible": 1})
    assert not acceptance.grade(plan, report, ["add"])
    assert acceptance.grade(plan, report)
    with pytest.raises(ValueError):
        acceptance.grade(plan, report, ["old"])
    report["observations"]["discovery"] = {"kind": "human", "observed": {"found": True}}
    assert acceptance.grade(plan, report, ["first"])
    (project.parent / "app.js").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="重跑"):
        acceptance.grade(acceptance.prepare(project), report, ["add"])


def test_claim_hint_keeps_existing_log_policy(project):
    result = done_check.check("已完成全部前端並接通所有 API。", cwd=str(project.parent))
    assert not result.triggered
    assert "decision-evidence" in str(done_check.describe(result))


def test_explicit_correction_requires_before_and_after(project):
    root = project.parent
    args = ["--state-dir", str(root), "log", "--surface", "script:example", "--summary", "重送兩筆",
            "--repro", "送出同一請求兩次", "--correction-out", str(root / "cases")]
    assert papercut.main(args) == 0
    item, = papercut.list_papercuts(root)
    assert item["status"] == "ready_for_triage" and Path(item["promoted_case"]).is_file()
    pc = item["id"]
    assert not papercut.resolve_papercut(root, pc, commit="abcdef0")["ok"]
    doc = acceptance.read(project)
    doc["decisions"][3]["cases"]["tasks"]["correction"] = pc
    old, new = commits(root)
    plan = acceptance.prepare(write(project, doc))
    observation = {"kind": "state", "observed": {"count": 1}}
    evidence = {"version": plan[3], "commit": new, "beforeCommit": old, "review": review(project),
                "observations": {"tasks": observation}}
    probe = root / "measure.py"

    def resolve():
        return papercut.resolve_papercut(root, pc, commit=new, baseline=plan[2], probe=probe,
                                          manifest=project, report=write(root / "proof.json", evidence))["ok"]
    assert not resolve()
    observation.update(before={"count": 2})
    assert not resolve()
    measured = acceptance.observe(project, None, plan, ["retry"], probe, new, old)
    evidence["beforeVersion"] = measured["beforeVersion"]
    observation.update(before={"count": 3})
    assert not resolve()
    observation.update(before={"count": 2})
    evidence.update(beforeCommit=new)
    assert not resolve()
    evidence.update(beforeCommit=old)
    assert resolve()
    assert papercut.main(args) == 0
    assert not resolve()

def commits(root):
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=example", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgsign=false", *args], cwd=root).decode().strip()

    git("init", "-q")
    ids = []
    for n in (2, 1):
        (root / "app.js").write_text(f"const count = {n}", encoding="utf-8")
        git("add", "app.js")
        git("commit", "-qm", f"result {n}")
        ids.append(git("rev-parse", "HEAD"))
    return ids


def review(project):
    return {"baseline": acceptance.prepare(project)[2],
            "read": {"design.md": {"notes": "入口與分頁",
                                   "sha256": acceptance.sha((project.parent / "design.md").read_bytes())}}}


def test_missing_sources_scope_and_unsafe_files(project):
    doc = acceptance.read(project)
    row = doc["decisions"][0]
    for source in ("design.md:0", "other.md:1", "design.md:2", "design.md"):
        row["source"] = source
        with pytest.raises(ValueError):
            acceptance.prepare(write(project, doc))
    row["source"] = "design.md:1"
    doc["decisions"][1]["cases"] = row["cases"]
    with pytest.raises(ValueError, match="重複"):
        acceptance.prepare(write(project, doc))
    for name in ("../app.js", "C:/app.js", ".env", "secrets.json", "NUL.md", "a:b", "keys.pem"):
        with pytest.raises(ValueError):
            acceptance.entry(project.parent, name)
    with pytest.raises(ValueError, match="重複"):
        acceptance.parse('{"a":{"x":1,"x":2}}')


def test_replay_and_review(project, capsys):
    root = project.parent
    commits(root)
    probe = root / "measure.py"
    pin = acceptance.prepare(project)[2]
    args = ["--manifest", str(project), "--baseline", pin, "--only", "retry", "--probe", str(probe)]
    record = review(project)
    assert acceptance.main(["observe", *args, "--review", str(write(root / "read.json", record))]) == 0
    result = acceptance.parse(capsys.readouterr().out)
    proof = write(root / "proof.json", result)
    assert acceptance.main(["verify", *args, "--report", str(proof)]) == 0
    record["read"].clear()
    assert acceptance.main(["observe", *args, "--review", str(write(root / "read.json", record))]) == 2
    probe.write_text("raise SystemExit(1)", encoding="utf-8")
    assert acceptance.main(["verify", *args, "--report", str(proof)]) == 2


def test_first_use_is_not_spec_review(project):
    plan = acceptance.prepare(project)
    spec = {"kind": "spec", "observed": {"tabs": 4}, "reviewer": "a",
            "notes": "四頁", "source": "design.md:1"}
    first = {"kind": "human", "observed": {"found": True}, "participant": "a",
             "notes": "自行找到", "firstUse": True, "unassisted": True}
    report = {"version": plan[3], "review": review(project),
              "observations": {"tabs": spec, "discovery": first}}
    selected = ["navigation", "first"]
    with pytest.raises(ValueError, match="獨立"):
        acceptance.verify(project, None, plan, selected, None, report)
    first["participant"] = "b"
    assert not acceptance.verify(project, None, plan, selected, None, report)
    first["unassisted"] = False
    assert acceptance.verify(project, None, plan, selected, None, report)
    spec["source"] = "invented"
    assert len(acceptance.grade(plan, report, selected)) == 2


@pytest.mark.parametrize("trigger", ["compact", "handoff"])
def test_recovery_budget(trigger):
    doc = {"metrics": {"turns": 600}, "touched_projects": ["範例" * 80] * 4,
           "user_prompts": [{"turn": 1, "preview": "測試" * 1000}]}
    prompt = anti_rot.render_six_checks(doc, trigger=trigger)
    assert "acceptance.py resume" in prompt and len(prompt.encode()) <= 1200
