# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""量 OmniKit hook 每次呼叫的牆鐘延遲（p50／p95），比較「經 uv run」與「直接用直譯器」（hook_python.py）。

用同一份固定的 PreToolUse payload（Bash 跑 `git status`，護欄放行、不寫檔），每種跑法先暖機一次，
再各跑 N 次；各跑法輪流交錯（第 1 輪 A、B、C，第 2 輪 A、B、C…），機器負載起伏才不會只落在某一種跑法上。
跑法照 Claude Code 實際的執行方式：
- uv：舊的 shell form 指令 `"<uv>" run --quiet --script "<harness_hooks.py>"`，交給 Claude Code 用的 shell
  （Windows 是 Git Bash，沒有 Git Bash 時直接起 uv；macOS／Linux 是 sh -c）。
- direct：exec form，直接起 `<直譯器> -S -P -c <啟動碼> <harness_hooks.py>`（見 hook_python.py），不經 shell。
- installed：讀這台 Claude 薄 plugin 實際裝的 PreToolUse 指令，照它的形式（exec form 或 shell form）跑。
p95 用最近排名法（排序後第 ceil(0.95 × N) 個）。停損線：direct（或 installed）的 p50 <= 150 ms。

用法：uv run engine/scripts/hook_bench.py [-n 20] [--mode uv,direct,installed] [--script <harness_hooks.py>] [--json]
      --script 換成別的版本（例如 `git show origin/main:engine/scripts/harness_hooks.py` 存出來的舊版）做同條件對照
      uv run engine/scripts/hook_bench.py --selftest
"""
import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hook_python
import statedir

HERE = Path(__file__).resolve().parent
HARNESS = HERE / "harness_hooks.py"
PAYLOAD = {"session_id": "omnikit-hook-bench", "hook_event_name": "PreToolUse", "tool_name": "Bash",
           "tool_input": {"command": "git status"}, "cwd": str(HERE)}
BUDGET_MS = 150


def percentile(values: list[float], q: float) -> float:
    """最近排名法：排序後取第 ceil(q × N) 個。"""
    s = sorted(values)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def summary(samples: list[float]) -> dict:
    return {"n": len(samples), "p50": round(statistics.median(samples), 1), "p95": round(percentile(samples, 0.95), 1),
            "min": round(min(samples), 1), "max": round(max(samples), 1), "samples_ms": [round(x, 1) for x in samples]}


def git_bash() -> str | None:
    """Claude Code 在 Windows 用的 Git Bash（不是 System32 的 WSL bash）：CLAUDE_CODE_GIT_BASH_PATH，
    或從 git.exe 往上找 Git 安裝資料夾的 bin/bash.exe（git 可能在 Git/cmd 或 Git/mingw64/bin）。"""
    env = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if env and Path(env).is_file():
        return env
    git = shutil.which("git")
    if git:
        for root in list(Path(git).resolve().parents)[:3]:
            cand = root / "bin" / "bash.exe"
            if cand.is_file():
                return str(cand)
    return None


def shell_argv(command: str) -> list[str] | str:
    """shell form 指令交給哪個 shell：Windows 用 Git Bash（沒有就直接交給 CreateProcess），其他平台 sh -c。"""
    if os.name != "nt":
        return ["sh", "-c", command]
    bash = git_bash()
    return [bash, "-c", command] if bash else command


def entry_argv(entry: dict) -> list[str] | str:
    if isinstance(entry.get("args"), list):
        return [entry["command"], *entry["args"]]
    return shell_argv(entry["command"])


def installed_entry(state: Path | None = None) -> dict | None:
    """這台 Claude 薄 plugin 實際裝的 PreToolUse 護欄 hook。"""
    hj = (state or statedir.STATE) / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json"
    try:
        doc = json.loads(hj.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    for group in doc.get("hooks", {}).get("PreToolUse", []):
        for h in group.get("hooks", []):
            if "harness_hooks.py" in json.dumps(h):
                return h
    return None


def variants(modes: list[str], state: Path | None = None, harness: Path = HARNESS) -> dict[str, list[str] | str]:
    out: dict[str, list[str] | str] = {}
    script = harness.as_posix()
    if "uv" in modes:
        uv = hook_python.uv_path()
        if uv:
            out["uv"] = shell_argv(hook_python.uv_command(Path(uv).as_posix(), script))
    if "direct" in modes:
        py = hook_python.python_for(harness)
        if py:
            out["direct"] = [py, *hook_python.direct_args(script)]
    if "installed" in modes:
        entry = installed_entry(state)
        if entry:
            out["installed"] = entry_argv(entry)
    return out


def run_once(argv, payload: bytes, env: dict) -> tuple[float, int, bytes]:
    t0 = time.perf_counter()
    r = subprocess.run(argv, input=payload, capture_output=True, env=env, check=False, timeout=60)
    return (time.perf_counter() - t0) * 1000, r.returncode, r.stdout


def bench(vs: dict, n: int, payload: bytes | None = None, runner=run_once) -> dict:
    """各跑法先暖機一次（檔案快取、防毒第一次掃描、寫 pyc），再輪流交錯各跑 n 次。"""
    payload = payload if payload is not None else json.dumps(PAYLOAD).encode("utf-8")
    env = {**os.environ, "OMNIKIT_TRIPWIRE_LOG": "off"}
    samples: dict = {k: [] for k in vs}
    rcs: dict = {k: set() for k in vs}
    for argv in vs.values():
        runner(argv, payload, env)
    for _ in range(n):
        for name, argv in vs.items():
            ms, rc, _ = runner(argv, payload, env)
            samples[name].append(ms)
            rcs[name].add(rc)
    return {name: {"argv": argv if isinstance(argv, list) else [argv], **summary(samples[name]),
                   "exit_codes": sorted(rcs[name])} for name, argv in vs.items()}


def selftest() -> int:
    fails = []

    def ok(label, cond):
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    vals = [float(x) for x in range(1, 21)]
    ok("p95 最近排名法：1..20 取第 19 個、p50 取中位數", percentile(vals, 0.95) == 19.0 and summary(vals)["p50"] == 10.5)
    ok("p95：N=1 時就是那一個", percentile([7.0], 0.95) == 7.0)
    calls = []

    def fake(argv, payload, env):
        calls.append(argv[0])
        return float(len(calls)), 0, b""
    r = bench({"a": ["a"], "b": ["b"]}, 2, b"{}", runner=fake)
    ok("bench：各暖機一次不算進樣本，之後 a、b 輪流交錯",
       calls == ["a", "b", "a", "b", "a", "b"] and r["a"]["samples_ms"] == [3.0, 5.0] and r["b"]["samples_ms"] == [4.0, 6.0]
       and r["a"]["exit_codes"] == [0])
    ok("exec form 直接起程式、shell form 交給 shell",
       entry_argv({"command": "/py", "args": ["-S", "/s.py"]}) == ["/py", "-S", "/s.py"]
       and (entry_argv({"command": "uv run x"}) == ["sh", "-c", "uv run x"] if os.name != "nt"
            else entry_argv({"command": "uv run x"})[-1] == "uv run x"))
    # 實跑一次 direct：harness 放行 git status、exit 0、不印東西
    py = hook_python.verify(sys.executable)
    r = bench({"direct": [py, *hook_python.direct_args(HARNESS.as_posix())]}, 2)["direct"] if py else None
    ok("實跑 direct 兩次：exit 0", r is not None and r["exit_codes"] == [0] and r["n"] == 2)
    print(f"\nhook_bench selftest：{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv[1:]:
        return selftest()
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=20)
    ap.add_argument("--mode", default="uv,direct,installed")
    ap.add_argument("--script", type=Path, default=HARNESS)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    vs = variants([m.strip() for m in args.mode.split(",") if m.strip()], harness=args.script.resolve())
    results = bench(vs, args.n)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    for name, r in results.items():
        verdict = "" if name == "uv" else ("（<= 150 ms 停損線）" if r["p50"] <= BUDGET_MS else "（超過 150 ms 停損線）")
        print(f"{name:9s} n={r['n']} p50={r['p50']:7.1f} ms  p95={r['p95']:7.1f} ms  min={r['min']:7.1f}  max={r['max']:7.1f}"
              f"  exit={r['exit_codes']} {verdict}")
        print(f"          指令：{r['argv']}")
        print(f"          樣本（ms）：{r['samples_ms']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
