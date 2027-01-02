"""Offer verified corrections as individually approved local unittest checks."""

import argparse
import sys
from collections import defaultdict
from pathlib import Path

import acceptance as acc
import papercut


def groups(plan, rows):
    """Group by affected surface and observable contract, never raw conversation text."""
    active, _, baseline, version = plan
    index = {
        r["id"]: r
        for r in rows
        if r.get("correction") and not r.get("untrusted_context")
    }
    result = defaultdict(list)
    for decision, row in active.items():
        if row["status"] in {"延後實作", "已定案"}:
            continue
        for name, spec in row["cases"].items():
            item = index.get(spec.get("correction"))
            if not item or item["status"] != "resolved":
                continue
            if (
                item.get("verified_baseline") != baseline
                or item.get("verified_version") != version
                or decision not in item.get("verified_decisions", [])
                or not item.get("before_commit")
                or not item.get("resolved_commit")
                or item["before_commit"] == item["resolved_commit"]
            ):
                continue
            key = (item["surface"], spec["kind"], tuple(sorted(spec["expect"])))
            result[key].append((name, spec, item))
    return result


MARK = "# OmniKit approved regression v1\n"
TEMPLATE = """
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# CASE CONFIG

class Regression(unittest.TestCase):
    def test_correction(self):
        root = Path(__file__).resolve().parents[1]

        def checked(name):
            path = root
            for part in name.split("/"):
                path /= part
                self.assertFalse(path.is_symlink() or getattr(path, "is_junction", lambda: False)())
            self.assertTrue(path.resolve(strict=True).is_relative_to(root))
            self.assertEqual(path.stat().st_nlink, 1)
            return path.read_bytes()

        program = checked(PROBE)
        self.assertEqual(hashlib.sha256(program).hexdigest(), PIN)
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            target = home / "subject"
            target.mkdir()
            for name in INPUTS:
                dest = target / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(checked(name))
            probe = home / "probe.py"
            probe.write_bytes(program)
            env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "COMSPEC", "WINDIR") if k in os.environ}
            env.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"), folder))
            run = subprocess.run([sys.executable, "-I", "-B", str(probe)], cwd=target, env=env,
                                 input=json.dumps([CASE]).encode(), capture_output=True, check=True, timeout=180)
            self.assertEqual(json.dumps(json.loads(run.stdout), sort_keys=True), json.dumps(EXPECTED, sort_keys=True))
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "enable", "disable"])
    parser.add_argument("--state", type=Path)
    parser.add_argument("--probe")
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        name = args.confirm
        if args.action != "plan":
            acc.require(name and acc.IDENT.fullmatch(name), "每次須確認一個案例編號")
            tests = root / "tests"
            acc.require(
                tests.is_dir() and not tests.is_symlink() and tests.resolve() == tests,
                "需在有本地 tests 目錄的專案根目錄執行",
            )
            path = tests / ("test_correction_" + name.encode().hex() + ".py")
            acc.require(not path.is_symlink(), "拒絕連結")
            if args.action == "disable":
                disabled = path.with_suffix(".disabled")
                acc.require(path.read_text(encoding="utf8").startswith(MARK), "非產生檔")
                index = 0
                while disabled.exists() or disabled.is_symlink():
                    index += 1
                    disabled = path.with_suffix(f".{index}.disabled")
                path.rename(disabled)
                return 0
        acc.require(args.state and args.probe, "請指定 --state 和已審閱的 --probe")
        manifest = acc.entry(root, "ACCEPTANCE.json")
        plan = acc.prepare(manifest)
        doc = acc.read(manifest)
        probe = acc.entry(root, args.probe)
        acc.require(
            probe.suffix == ".py" and acc.sha(probe.read_bytes()) == doc["probeSha256"],
            "觀察程式不符",
        )
        candidates = {}
        for key, members in groups(
            plan, papercut.list_papercuts(args.state, readonly=True)
        ).items():
            print(*key, "同類", len(members))
            for case, spec, item in members:
                print(case, item["id"], "曾重開", item.get("reopened_count", 0))
                candidates[case] = spec
        if args.action == "plan":
            return 0
        acc.require(name in candidates, "只接受本版已驗證結案的糾正")
        spec = candidates[name]
        expected = {name: {"kind": spec["kind"], "observed": spec["expect"]}}
        observed = acc.run_probe(
            probe, doc["probeSha256"], acc.snapshot(root, doc["inputs"]), {name: spec}
        )
        acc.require(acc.encode(observed) == acc.encode(expected), "單獨重跑未通過")
        config = {
            "CASE": name,
            "PROBE": args.probe,
            "PIN": doc["probeSha256"],
            "INPUTS": doc["inputs"],
            "EXPECTED": expected,
        }
        assignments = "".join(f"{k} = {v!r}\n" for k, v in config.items())
        code = MARK + TEMPLATE.replace("# CASE CONFIG", assignments)
        with path.open("x", encoding="utf8") as stream:
            stream.write(code)
        print(path.name)
        return 0
    except acc.ERRORS as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        assert not groups(({}, {}, "", ""), [])
        compile(TEMPLATE, "test_correction.py", "exec")
        print("project_checks selftest OK")
    else:
        sys.exit(main())
