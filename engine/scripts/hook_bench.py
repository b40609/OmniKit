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
ANTIROT = HERE / "anti_rot.py"
PAYLOAD = {"session_id": "omnikit-hook-bench", "hook_event_name": "PreToolUse", "tool_name": "Bash",
           "tool_input": {"command": "git status"}, "cwd": str(HERE)}
BUDGET_MS = 150
ANTIROT_INPROC_BUDGET_MS = 30.0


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


def bench_anti_rot_papercuts(n: int = 10) -> dict:
    """執行 Anti-Rot Harness v1 四大真實翻車案例確定性回歸檢核與毫秒級增量延遲基準（硬門檻 p50 < 30 ms）。"""
    import tempfile

    import anti_rot
    import harness_hooks as hh
    import mem_gate

    cases: dict[str, bool] = {}
    inc_samples_ms: list[float] = []
    compact_samples_ms: list[float] = []

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        home = tp / "home"
        state = tp / "state"
        p_alpha = tp / "repos" / "ProjAlpha"
        p_beta = tp / "repos" / "ProjBeta"
        (home / ".t3" / "scratch").mkdir(parents=True)
        for p in (p_alpha, p_beta):
            (p / ".git").mkdir(parents=True)
        (state / "cockpit").mkdir(parents=True)
        (state / "cockpit" / "config.json").write_text(
            json.dumps({
                "projects": [
                    {"id": "ProjAlpha", "path": str(p_alpha), "domain": "personal"},
                    {"id": "ProjBeta", "path": str(p_beta), "domain": "personal"},
                ]
            }),
            encoding="utf-8",
        )
        rep_a = p_alpha / "reports" / "strategy_alpha.md"
        rep_b = p_alpha / "reports" / "strategy_beta.md"
        rep_a.parent.mkdir(parents=True)
        rep_a.write_text("# Alpha 動能突破策略\n", encoding="utf-8")
        rep_b.write_text("# Beta 均值回歸策略\n", encoding="utf-8")

        orig_temp_roots = mem_gate._temp_roots
        fake_sys_tmp = tp / "isolated_sys_temp"
        fake_sys_tmp.mkdir()
        mem_gate._temp_roots = lambda _e: [mem_gate._norm_raw(fake_sys_tmp), mem_gate._norm_real(fake_sys_tmp)]
        env_isolated = {"OMNIKIT_STATE_DIR": str(state), "OMNIKIT_TRIPWIRE_LOG": "off"}
        try:
            tfile = tp / "bench-antirot.jsonl"
            seed_lines = [
                json.dumps({
                    "type": "user",
                    "timestamp": "2026-12-08T01:00:00Z",
                    "message": {"content": "請處理：1. 核對 Alpha 與 Beta 兩份報告不可張冠李戴 2. 同步檢查 ProjBeta 對位，哪個參數需要收緊？"},
                }, ensure_ascii=False),
                json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-12-08T01:01:00Z",
                    "message": {"content": [
                        {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": str(rep_a)}},
                        {"type": "tool_use", "id": "r2", "name": "Read", "input": {"file_path": str(rep_b)}},
                        {"type": "tool_use", "id": "w1", "name": "Write", "input": {
                            "file_path": str(p_alpha / "src" / "alpha_runner.py"),
                            "content": "def run_alpha():\n    return 1\n",
                        }},
                    ]},
                }, ensure_ascii=False),
            ]
            tfile.write_text("\n".join(seed_lines) + "\n", encoding="utf-8")

            # 翻車案例 1 & 2：PreCompact + SessionStart(compact) 保留雙實體綁定與多項編號問句（<= 1,200 B）
            pre_payload = {"hook_event_name": "PreCompact", "session_id": "bench-s1", "cwd": str(p_alpha), "transcript_path": str(tfile)}
            anti_rot.handle_precompact(pre_payload, env=env_isolated, state_dir=state, home=home)
            ss_payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "bench-s1",
                          "cwd": str(p_alpha), "transcript_path": str(tfile)}
            ss_out = json.loads(anti_rot.handle_session_start_compact(ss_payload, env=env_isolated, state_dir=state, home=home))
            ctx = ss_out["hookSpecificOutput"]["additionalContext"]
            cases["case1_entity_swap_guard"] = (
                "Alpha 動能突破策略" in ctx and "Beta 均值回歸策略" in ctx and "file:line" in ctx
            )
            cases["case2_numbered_promise_retention"] = (
                "[編號題][問句]" in ctx and len(ctx.encode("utf-8")) <= anti_rot.MAX_INJECT_BYTES
            )

            # 翻車案例 3：跨專案偏廢（只交代 ProjAlpha 漏提 ProjBeta -> Stop 第一次攔回，第二次放行）
            tfile.write_text(
                tfile.read_text(encoding="utf-8")
                + json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-12-08T01:02:00Z",
                    "message": {"id": "m2", "content": [{"type": "text", "text": "已完成 ProjAlpha 修改。"}]},
                }, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            stop_1 = hh.handle(
                {"hook_event_name": "Stop", "session_id": "bench-s1", "cwd": str(p_alpha), "transcript_path": str(tfile)},
                env=env_isolated,
            )
            stop_2 = hh.handle(
                {"hook_event_name": "Stop", "session_id": "bench-s1", "cwd": str(p_alpha), "transcript_path": str(tfile),
                 "stop_hook_active": True},
                env=env_isolated,
            )
            cases["case3_cross_project_scope_guard"] = (
                bool(stop_1) and stop_1.get("decision") == "block" and "ProjBeta" in stop_1.get("reason", "") and stop_2 is None
            )

            # 翻車案例 4：Antigravity 靜默壓縮探針（CHECKPOINT / <CONTEXT_SUMMARY>）與紅燈水位表
            agy_tf = tp / "agy-transcript.jsonl"
            agy_tf.write_text(
                json.dumps({"type": "USER_INPUT", "created_at": "2026-12-08T01:00:00Z", "content": "檢查任務"}) + "\n"
                + json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n<CONTEXT_SUMMARY>\nsum\n</CONTEXT_SUMMARY>"}) + "\n",
                encoding="utf-8",
            )
            agy_pre_1 = hh.handle({
                "hookEventName": "PreToolUse",
                "conversationId": "agy-bench-1",
                "cwd": str(p_alpha),
                "transcriptPath": str(agy_tf),
                "toolCall": {"name": "read_file", "args": {"Path": str(rep_a)}},
            }, env=env_isolated)
            agy_pre_2 = hh.handle({
                "hookEventName": "PreToolUse",
                "conversationId": "agy-bench-1",
                "cwd": str(p_alpha),
                "transcriptPath": str(agy_tf),
                "toolCall": {"name": "read_file", "args": {"Path": str(rep_a)}},
            }, env=env_isolated)
            wl_red = anti_rot.evaluate_waterline({"turns": 520, "transcript_bytes": 900_000, "compaction_count": 2})
            cases["case4_silent_compaction_and_red_waterline"] = (
                bool(agy_pre_1)
                and agy_pre_1.get("decision") == "allow"
                and "原件必讀" in agy_pre_1.get("reason", "")
                and agy_pre_2 == {"decision": "allow"}
                and wl_red == "red"
            )

            # 量測增量游標快路徑與增量追加單行之純 Python 延遲（硬門檻 < 30 ms）
            for idx in range(max(1, n)):
                t0 = time.perf_counter()
                anti_rot.sync_anchors_from_payload(pre_payload, env=env_isolated, state_dir=state, home=home)
                inc_samples_ms.append((time.perf_counter() - t0) * 1000.0)

                with tfile.open("a", encoding="utf-8") as af:
                    af.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"step {idx}"}]}}) + "\n")
                t1 = time.perf_counter()
                doc_cur = anti_rot.sync_anchors_from_payload(pre_payload, env=env_isolated, state_dir=state, home=home)
                _ = anti_rot.render_six_checks(doc_cur) if doc_cur else ""
                compact_samples_ms.append((time.perf_counter() - t1) * 1000.0)
        finally:
            mem_gate._temp_roots = orig_temp_roots

    return {
        "cases": cases,
        "all_cases_passed": all(cases.values()),
        "incremental_noop": summary(inc_samples_ms),
        "incremental_append_and_render": summary(compact_samples_ms),
        "budget_ms": ANTIROT_INPROC_BUDGET_MS,
    }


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
    ar_bench = bench_anti_rot_papercuts(6)
    ok(
        f"Anti-Rot 4 大翻車案例全擋且增量處理 p50 <= {ANTIROT_INPROC_BUDGET_MS} ms"
        f"（noop={ar_bench['incremental_noop']['p50']}ms, append={ar_bench['incremental_append_and_render']['p50']}ms）",
        ar_bench["all_cases_passed"]
        and ar_bench["incremental_noop"]["p50"] <= ANTIROT_INPROC_BUDGET_MS
        and ar_bench["incremental_append_and_render"]["p50"] <= ANTIROT_INPROC_BUDGET_MS,
    )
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
    ap.add_argument("--anti-rot", action="store_true", help="一併執行 Anti-Rot 4 大真實翻車案例與 < 30ms 增量基準量測")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    vs = variants([m.strip() for m in args.mode.split(",") if m.strip()], harness=args.script.resolve())
    results = bench(vs, args.n)
    if args.anti_rot:
        results["anti_rot_inproc"] = bench_anti_rot_papercuts(args.n)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    for name, r in results.items():
        if name == "anti_rot_inproc":
            inc_p50 = r["incremental_append_and_render"]["p50"]
            print(f"anti_rot  4 大翻車案例={'PASS' if r['all_cases_passed'] else 'FAIL'}"
                  f"  noop_p50={r['incremental_noop']['p50']} ms  append_render_p50={inc_p50} ms"
                  f"  （<= {r['budget_ms']} ms 預算）")
            continue
        verdict = "" if name == "uv" else ("（<= 150 ms 停損線）" if r["p50"] <= BUDGET_MS else "（超過 150 ms 停損線）")
        print(f"{name:9s} n={r['n']} p50={r['p50']:7.1f} ms  p95={r['p95']:7.1f} ms  min={r['min']:7.1f}  max={r['max']:7.1f}"
              f"  exit={r['exit_codes']} {verdict}")
        print(f"          指令：{r['argv']}")
        print(f"          樣本（ms）：{r['samples_ms']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
