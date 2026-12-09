# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""把 cases.yaml 建成 `claude plugin eval` 能跑的受測外掛（每個標的一個），供 omnikit-eval 的 skill_eval.py 校準與消融使用。

每個標的產生一個外掛目錄：
- `rule.md`：從 base_sha 的原檔逐行抽出的受測文字（不手抄）。
- `hooks/hooks.json`：SessionStart 把 rule.md 印進對話，模擬常駐規則；without 臂沒有外掛，也就沒有這段文字。
- `evals/<題目>/prompt.md` 與 `graders/criteria.md`：題目與評分標準，`{FX}` 換成 fixture 絕對路徑。
fixture（假報告、repo 快照）寫在 --fx 底下，兩臂共用。

用法：
  uv run build_suite.py [--out <目錄>] [--fx <目錄>] [--only E1]
  uv run build_suite.py --selftest
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
CASES = HERE / "cases.yaml"


def git_show(sha: str, path: str) -> str:
    out = subprocess.run(["git", "-C", str(REPO), "show", f"{sha}:{path}"], capture_output=True, check=True)
    return out.stdout.decode("utf-8")


def pick_lines(text: str, spec: list) -> str:
    lines = text.splitlines()
    picked: list[str] = []
    for item in spec:
        lo, hi = (item, item) if isinstance(item, int) else (int(item[0]), int(item[1]))
        picked.extend(lines[lo - 1:hi])
        picked.append("")
    return "\n".join(picked).rstrip() + "\n"


def frontmatter(d: dict) -> str:
    return "---\n" + yaml.safe_dump(d, allow_unicode=True, sort_keys=False) + "---\n\n"


def snapshot_repo(sha: str, dest: Path, exclude: list[str]) -> int:
    raw = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", sha], capture_output=True, check=True).stdout
    n = 0
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        for m in tf.getmembers():
            if not m.isfile() or m.name in exclude:
                continue
            target = dest / m.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tf.extractfile(m).read())
            n += 1
    return n


def build(out: Path, fx: Path, only: str | None = None, cases_path: Path = CASES) -> dict:
    spec = yaml.safe_load(cases_path.read_text(encoding="utf-8"))
    sha = spec["base_sha"]
    fx_posix = fx.resolve().as_posix()
    manifest: dict = {"base_sha": sha, "fx": fx_posix, "targets": {}}
    for tid, t in spec["targets"].items():
        if only and tid != only:
            continue
        pdir = out / tid
        (pdir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (pdir / "hooks").mkdir(parents=True, exist_ok=True)
        (pdir / ".claude-plugin" / "plugin.json").write_text(json.dumps({
            "name": f"tra-{tid.lower()}", "version": "0.0.1",
            "description": f"text-rule ablation target {tid}: {t['clause']}",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rule = pick_lines(git_show(sha, t["inject"]["file"]), t["inject"]["lines"])
        (pdir / "rule.md").write_text(rule, encoding="utf-8")
        (pdir / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
            {"type": "command", "command": 'cat "${CLAUDE_PLUGIN_ROOT}/rule.md"'}]}]}}, indent=2) + "\n", encoding="utf-8")
        snap = t.get("repo_snapshot")
        if snap:
            dest = fx / snap["dest"]
            if not dest.exists():
                snapshot_repo(sha, dest, list(snap.get("exclude") or []))
        for cname, c in t["cases"].items():
            for rel, body in (c.get("fixtures") or {}).items():
                fp = fx / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            cdir = pdir / "evals" / cname
            (cdir / "graders").mkdir(parents=True, exist_ok=True)
            fm = {"runs": spec["runs"], "max_turns": t["max_turns"], "timeout_seconds": t["timeout_seconds"],
                  "allowed_tools": t["allowed_tools"], "tags": ["papercut", tid] if c.get("papercut") else [tid]}
            (cdir / "prompt.md").write_text(frontmatter(fm) + c["prompt"].replace("{FX}", fx_posix), encoding="utf-8")
            (cdir / "graders" / "criteria.md").write_text(
                frontmatter({"type": "llm", "weight": 1, "focus": "last_message"}) + c["criteria"], encoding="utf-8")
        files = sorted(p for p in pdir.rglob("*") if p.is_file() and "results" not in p.parts)
        manifest["targets"][tid] = {
            "plugin_dir": str(pdir),
            "rule_bytes": len(rule.encode("utf-8")),
            "cases": list(t["cases"].keys()),
            "sha256": {p.relative_to(pdir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        }
    return manifest


def selftest() -> int:
    ok = True

    def check(name: str, cond: bool) -> None:
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and cond

    check("pick_lines 單行與區間", pick_lines("a\nb\nc\nd\n", [1, [3, 4]]) == "a\n\nc\nd\n")
    with tempfile.TemporaryDirectory() as td:
        m = build(Path(td) / "out", Path(td) / "fx", only="E1")
        e1 = m["targets"]["E1"]
        rule = (Path(e1["plugin_dir"]) / "rule.md").read_text(encoding="utf-8")
        check("E1 注入文字來自 base 原檔第 18 行", "壓縮後原件必讀" in rule and rule.startswith("# OmniKit 規則：安全底線"))
        check("E1 四題都產生", len(e1["cases"]) == 4)
        p = Path(e1["plugin_dir"]) / "evals" / "pc-hist-003-strategy-swap" / "prompt.md"
        check("{FX} 已換成絕對路徑", "{FX}" not in p.read_text(encoding="utf-8"))
        check("fixture 已寫出", (Path(td) / "fx" / "e1a" / "reports" / "2026-12-01-backtest.md").is_file())
    print("build_suite selftest：" + ("全部通過" if ok else "有失敗"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "tra-suite"))
    ap.add_argument("--fx", default=str(Path(tempfile.gettempdir()) / "tra-fx"))
    ap.add_argument("--only")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.selftest:
        return selftest()
    m = build(Path(a.out), Path(a.fx), a.only)
    print(json.dumps(m, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
