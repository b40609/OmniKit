import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine/scripts"))
import acceptance
import homes
import project_checks as checks


@pytest.mark.parametrize(
    "history", [False, True] if os.getenv("OMNIKIT_REPLAY_131") == "1" else [False]
)
def test_old_labels(tmp_path, monkeypatch, history):
    # Regression from #131, e2b8f2e -> 5b8879f. Only synthetic field names.
    monkeypatch.chdir(tmp_path)
    env = homes.isolated_environ(tmp_path / "home", {"PATH": os.environ["PATH"]})
    (tmp_path / "tests").mkdir()
    (tmp_path / "design.md").write_text("labels")
    old = 'suffixes = ("金鑰", "密鑰", "密碼", "憑證")'
    fixed = old[:-1] + ', "帳密", "私鑰", "口令")'
    inputs = ["labels.py"]
    if history:
        repo = Path(__file__).resolve().parents[1]
        revision = "5b8879fad21e37377bcfdcec0ef03af75c3509d7"

        def blob(ref, module):
            return subprocess.check_output(
                ["git", "-C", str(repo), "show", f"{ref}:engine/scripts/{module}.py"]
            ).decode()

        old = blob(revision + "^", "anti_rot")
        fixed = blob(revision, "anti_rot")
        for module in ("mem_gate", "cred_redact"):
            inputs.append(module + ".py")
            (tmp_path / inputs[-1]).write_text(blob(revision, module), encoding="utf8")
    source = tmp_path / "labels.py"
    source.write_text(fixed, encoding="utf8")
    probe = tmp_path / "measure.py"
    probe.write_text(
        """import json,sys,runpy
labels=runpy.run_path("labels.py")["suffixes"]
keys={"pair":"測試帳密","phrase":"測試口令"}
print(json.dumps({k:{"kind":"state","observed":{"covered":keys[k].endswith(labels)}} for k in json.load(sys.stdin)}))
""",
        encoding="utf8",
    )
    if history:
        probe.write_text(
            """import json,sys,runpy
redact=runpy.run_path("labels.py")["redact_sensitive"]
keys={"pair":"password: Zq","phrase":"password:"+chr(10)+"Zq7Dmy"}
print(json.dumps({k:{"kind":"state","observed":{"covered":"Zq" not in redact(keys[k])}} for k in json.load(sys.stdin)}))
""",
            encoding="utf8",
        )
    state = tmp_path / "state"
    for key, value in homes.isolated_environ(tmp_path / "home", {}).items():
        monkeypatch.setenv(key, value)

    def git(*args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-c",
                    "core.longpaths=true",
                    "-c",
                    "user.name=example",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.autocrlf=false",
                    *args,
                ]
            )
            .decode()
            .strip()
        )

    git("init", "-q")
    commits = []
    for version in (old, fixed):
        source.write_text(version, encoding="utf8")
        git("add", *inputs)
        git("commit", "-qm", "labels")
        commits.append(git("rev-parse", "HEAD"))
    ids = {}
    for key in ("pair", "phrase"):
        assert (
            checks.papercut.main(
                [
                    "--state-dir",
                    str(state),
                    "log",
                    "--surface",
                    "script:example",
                    "--summary",
                    key,
                    "--repro",
                    "check " + key,
                    "--correction-out",
                    str(state / "cases"),
                ]
            )
            == 0
        )
        ids[key] = next(
            r["id"]
            for r in checks.papercut.list_papercuts(state)
            if r["summary"] == key
        )
    cases = {
        k: {"kind": "state", "expect": {"covered": True}, "correction": v}
        for k, v in ids.items()
    }
    doc = {
        "inputs": inputs,
        "sources": ["design.md"],
        "probeSha256": acceptance.sha(probe.read_bytes()),
        "decisions": [
            {
                "id": "labels",
                "intent": "mask",
                "decision": "mask",
                "source": "design.md:1",
                "references": ["design.md"],
                "status": "已驗證",
                "cases": cases,
            }
        ],
    }
    manifest = tmp_path / "ACCEPTANCE.json"
    manifest.write_text(json.dumps(doc))
    plan = acceptance.prepare(manifest)
    before, commit = commits
    measured = acceptance.observe(
        manifest, tmp_path, plan, ["labels"], probe, commit, before
    )
    measured["review"] = {
        "baseline": plan[2],
        "read": {"design.md": {"notes": "labels", "sha256": acceptance.sha(b"labels")}},
    }
    proof = tmp_path / "proof.json"
    proof.write_text(json.dumps(measured))
    for pc in ids.values():
        assert checks.papercut.resolve_papercut(
            state,
            pc,
            commit=commit,
            project=tmp_path,
            baseline=plan[2],
            probe=probe,
            manifest=manifest,
            report=proof,
        )["ok"]
    rows = checks.papercut.list_papercuts(state)
    assert len(checks.groups(plan, rows)) == 1
    assert not checks.groups(
        plan, [{**r, "status": "regression_reopened"} for r in rows]
    )
    args = ["--state", str(tmp_path / "state"), "--probe", "measure.py"]
    assert checks.main(["plan", *args]) == 0
    assert not list(Path("tests").iterdir())
    assert checks.main(["enable", *args, "--confirm", "unknown"]) != 0
    Path("tests/test_existing.py").write_text(
        "import unittest\nclass Existing(unittest.TestCase):\n    def test_existing(self): self.assertTrue(__import__('pathlib').Path('labels.py').is_file())\n"
    )
    for key in ids:
        assert checks.main(["enable", *args, "--confirm", key]) == 0
        assert checks.main(["enable", *args, "--confirm", key]) != 0

    def run():
        return subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            check=False,
            env=env,
            capture_output=True,
        )

    assert run().returncode == 0
    pair = Path("tests") / f"test_correction_{b'pair'.hex()}.py"
    backup = pair.with_suffix(".disabled")
    original = pair.read_bytes()
    assert checks.main(["disable", "--confirm", "pair"]) == 0
    assert checks.main(["enable", *args, "--confirm", "pair"]) == 0
    assert backup.read_bytes() == original
    source.write_text(fixed + "\nother = 1", encoding="utf8")
    assert run().returncode == 0
    source.write_text(old, encoding="utf8")
    result = run()
    assert result.returncode and b"failures=2" in result.stderr
    assert checks.main(["disable", "--confirm", "pair"]) == 0
    assert b"failures=1" in run().stderr
    assert backup.read_bytes() == original
    assert pair.with_suffix(".1.disabled").read_bytes() == original
    assert checks.main(["disable", "--confirm", "phrase"]) == 0
    assert run().returncode == 0
    statements = ast.parse(original).body
    first_assignment = next(i for i, node in enumerate(statements) if isinstance(node, ast.Assign))
    assert not any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in statements[first_assignment:])
