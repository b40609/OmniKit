# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""自動盤點的開場比對（Q26–Q27，狀態：實驗中）：給既有 SessionStart hook 在行程內呼叫的薄閘門。

不是獨立 hook、不另開行程、不改任何 hook 註冊表；接在三家原本就有的開場 hook 裡：
- Claude Code 與 Codex：t3_watch.py（兩家共用的 SessionStart，見 claude_allow.HOOKS 與 codex_hooks.EVENTS）。
- Antigravity：mem_hook.py 的 SessionStart（只對 Antigravity 的輸入加這一行；Claude 也跑 mem_hook，交給 t3_watch，避免印兩次）。

做的事：先做零成本的靜默判斷，全部通過且有上次的掃描結果（基線檔）時，才在行程內載入 autoscan.quick_check
重算「帳號實例與啟用狀態、預設模型、可用模型名字」的指紋跟基線比；有變動或出現路由表不認得的模型才回一行提示，
請使用者自己跑盤點（/ok 盤點 或 autoscan.py scan）。不呼叫模型、不連網、不跑外部指令、不寫任何檔案、不自動改設定。

一律 0 輸出（回 None）的情況：
- 環境變數 OMNIKIT_AUTOSCAN_CHECK 是 0／off／false／no（使用者關掉開場比對）；
- OMNIKIT_BLIND 或 OMNIKIT_EVAL_ISOLATED 有設值（盲審、工具評測隔離）；
- 輸入看得出是子代理 session（agent_id、agent_type、subagent、isSubagent），或是 compact 觸發的 SessionStart；
- cwd 在 T3 暫存對話（~/.t3/scratch）、~/.omnikit/harness 或系統暫存目錄底下，或 T3 worktree 名稱帶盲審字樣
  （判斷沿用 mem_gate 的 G3、G6）；
- 從沒跑過掃描（沒有基線檔）、基線檔損毀或版本不同（交給 autoscan.quick_check，照它的規則安靜結束）；
- 比對超過 BUDGET_S 秒，或過程中任何例外（I/O、解析、匯入失敗）。

用法（由 hook 呼叫）：autoscan_hook.hint(payload) -> str | None
自我測試：uv run engine/scripts/autoscan_hook.py --selftest
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent

SWITCH = "OMNIKIT_AUTOSCAN_CHECK"
OFF_VALUES = frozenset({"0", "off", "false", "no"})
BLIND_VARS = ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED")
SUBAGENT_KEYS = ("agent_id", "agent_type", "subagent", "isSubagent")
BUDGET_S = 1.5  # 開場比對最多等幾秒；實測這台 17 個 T3 實例約 0.2 秒（含載入約 0.4 秒）


def _ensure_path():
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))


def _home(home, env) -> Path:
    """跟 autoscan.main 同一套：OMNIKIT_AUTOSCAN_HOME > 呼叫端給的 home > 真家目錄。"""
    return Path(env.get("OMNIKIT_AUTOSCAN_HOME") or home or Path.home())


def _cwd(payload: dict) -> str:
    ws = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
    return str(payload.get("cwd") or (ws[0] if ws else "") or "").strip()


def _isolated_cwd(raw_cwd: str, env: dict, home: Path) -> bool:
    """cwd 落在盲審／暫存隔離區：沿用 mem_gate 的 G3（scratch、harness、系統暫存）與 G6（worktree 名稱帶盲審字樣）。"""
    _ensure_path()
    import mem_gate as g
    c_raw, c_real = g._norm_raw(raw_cwd), g._norm_real(raw_cwd)
    sdir = Path(env.get("OMNIKIT_STATE_DIR") or (home / ".omnikit"))
    bases = g._t3_base_dirs(home, env)
    roots = [*(n for tb in bases for n in (g._norm_raw(tb / "scratch"), g._norm_real(tb / "scratch"))),
             g._norm_raw(sdir / "harness"), g._norm_real(sdir / "harness"), *g._temp_roots(env)]
    if any(g._inside(c_raw, r) or g._inside(c_real, r) for r in roots):
        return True
    wt_bases = [n for tb in bases for n in (g._norm_raw(tb / "worktrees"), g._norm_real(tb / "worktrees"))]
    rel = g._worktree_rel_under(c_raw, wt_bases) or g._worktree_rel_under(c_real, wt_bases)
    parts = [p for p in (rel or "").split(os.sep) if p]
    return len(parts) >= 2 and g._has_blind_token(parts[1])


def silent_reason(payload, env: dict, home: Path) -> str | None:
    """不用比對、直接 0 輸出的原因；None 表示要比對。只看環境變數與輸入，不讀基線以外的檔案。"""
    if str(env.get(SWITCH) or "").strip().lower() in OFF_VALUES:
        return f"{SWITCH}=off"
    for var in BLIND_VARS:
        if str(env.get(var) or "").strip():
            return f"{var} 有設值"
    p = payload if isinstance(payload, dict) else {}
    if any(p.get(k) for k in SUBAGENT_KEYS):
        return "子代理"
    if str(p.get("source") or "").strip().lower() == "compact":
        return "compact"
    raw_cwd = _cwd(p)
    if raw_cwd and _isolated_cwd(raw_cwd, env, home):
        return "隔離目錄"
    return None


def baseline_path(home: Path, env: dict) -> Path:
    """上次掃描的統計檔：跟 autoscan.default_out 同一個位置。"""
    _ensure_path()
    import homes
    return homes.state_dir_for(home, env) / "autoscan" / "scan.json"


def _bounded(fn, budget_s: float):
    """在 daemon 執行緒跑 fn，最多等 budget_s 秒；逾時或丟例外都回 None（hook 結束時不等它）。"""
    box = {}

    def target():
        try:
            box["v"] = fn()
        except Exception:  # noqa: BLE001  開場比對壞掉不能干擾對話
            box["v"] = None

    t = threading.Thread(target=target, name="omnikit-autoscan-check", daemon=True)
    t.start()
    t.join(budget_s)
    return None if t.is_alive() else box.get("v")


def hint(payload=None, *, env=None, home=None, against=None, budget_s: float = BUDGET_S, checker=None) -> str | None:
    """回一行提示或 None。任何錯誤都回 None，絕不丟例外。checker 只給測試替換 autoscan.quick_check。"""
    try:
        e = os.environ if env is None else env
        h = _home(home, e)
        if silent_reason(payload, e, h):
            return None
        base = Path(against) if against else baseline_path(h, e)
        if not base.is_file():
            return None  # 從沒跑過掃描：照 autoscan.quick_check 的規則安靜，不在每次開場洗版
        if checker is None:
            _ensure_path()
            import autoscan
            checker = autoscan.quick_check
        res = _bounded(lambda: checker(h, dict(e), base), budget_s)
        line = res[0] if isinstance(res, tuple) and res else None
        if not isinstance(line, str) or not line.strip() or "\n" in line.strip():
            return None
        return line.strip()
    except Exception:  # noqa: BLE001
        return None


def selftest() -> int:
    import json
    import tempfile
    import time
    fails = []

    def ok(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as t:
        home = Path(t) / "home"
        base = home / ".omnikit" / "autoscan" / "scan.json"
        env = {"PATH": ""}

        def same(h, e, b):
            return None, "相同"

        def diff(h, e, b):
            return "OmniKit 自動盤點：預設模型跟上次掃描不同，請跑 autoscan.py scan。", "不同"

        ok("沒有基線檔：0 輸出（不呼叫比對）", hint({}, env=env, home=home, checker=lambda *a: 1 / 0) is None)
        base.parent.mkdir(parents=True)
        base.write_text(json.dumps({"fingerprint": {}}), encoding="utf-8")
        ok("基線相同：0 輸出", hint({}, env=env, home=home, checker=same) is None)
        ok("有變動：回一行", (hint({}, env=env, home=home, checker=diff) or "").count("\n") == 0
           and "autoscan.py scan" in hint({}, env=env, home=home, checker=diff))
        for k, v in ((SWITCH, "off"), (SWITCH, "0"), ("OMNIKIT_BLIND", "1"), ("OMNIKIT_EVAL_ISOLATED", "1")):
            ok(f"{k}={v}：0 輸出", hint({}, env={**env, k: v}, home=home, checker=diff) is None)
        for p in ({"agent_id": "x"}, {"agent_type": "Explore"}, {"source": "compact"}):
            ok(f"輸入 {p}：0 輸出", hint(p, env=env, home=home, checker=diff) is None)
        scratch = home / ".t3" / "scratch" / "blind-a"
        scratch.mkdir(parents=True)
        ok("cwd 在 T3 scratch：0 輸出", hint({"cwd": str(scratch)}, env=env, home=home, checker=diff) is None)
        wt = home / ".t3" / "worktrees" / "Proj" / "blind-review-1"
        wt.mkdir(parents=True)
        ok("T3 worktree 名稱帶盲審字樣：0 輸出", hint({"cwd": str(wt)}, env=env, home=home, checker=diff) is None)
        ok("比對丟例外：0 輸出", hint({}, env=env, home=home, checker=lambda *a: 1 / 0) is None)
        ok("比對回多行：0 輸出", hint({}, env=env, home=home, checker=lambda *a: ("a\nb", "x")) is None)
        t0 = time.perf_counter()
        slow = hint({}, env=env, home=home, checker=lambda *a: time.sleep(3) or ("慢", "x"), budget_s=0.2)
        ok("比對逾時：0 輸出且不等到底", slow is None and time.perf_counter() - t0 < 1.5)
        base.write_text("{壞掉", encoding="utf-8")
        ok("基線檔損毀（真的 quick_check）：0 輸出", hint({}, env=env, home=home) is None)
    print("autoscan_hook selftest", "FAIL" if fails else "OK")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.exit(selftest())
    print("這支是給 t3_watch.py、mem_hook.py 在行程內呼叫的；自我測試用 --selftest", file=sys.stderr)
    sys.exit(2)
