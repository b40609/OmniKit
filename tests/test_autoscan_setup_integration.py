"""自動盤點接進安裝流程與開場 hook（階段 B #2，Q25–Q27，實驗中）的 pytest。

全部在 tmp_path 造假的家目錄（homes.isolated_environ），不碰真實的 agent 設定。涵蓋：
- autoscan_hook 的零干擾閘門：開關、盲審／評測隔離、子代理、compact、隔離 cwd、無基線、損毀基線、例外、逾時。
- t3_watch.py（Claude Code、Codex）與 mem_hook.py（Antigravity）的接線：各家只印一次、提示同時給 agent 與使用者、
  比對壞掉不吃掉原本的 T3 提醒與記憶熱頭、Antigravity 提示另守預算（超過就捨棄提示保住熱頭）。
- R1 審查修補：盲審 linked worktree（分支名、.claude/worktrees、外部 review）與 junction、缺 cwd／壞輸入 fail-closed、
  cp950 下的 UTF-8 stdin、接近 1,000 B 真實熱頭加多類提示。
- 隔離端到端：用子行程真的跑兩支 hook（空家目錄、有變更的合成家目錄、相同、盲審隔離、損毀基線）。
- 使用者觸發入口：setup.py autoscan 轉發、report 預設讀上次統計、/ok 盤點路由、提示裡的指令都真的存在。
- omnikit-setup SKILL.md 的 Q25 契約：先盤點、照建議／改第 N 行、新電腦 0 題、點頭才套用、純手動與體積上限。
"""
import importlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
SETUP_DIR = ROOT / "engine" / "skills" / "omnikit-setup"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoscan
import autoscan_hook
import claude_allow
import codex_hooks
import homes
import mem_gate
import mem_hook
import sync
import t3_watch

ta = importlib.import_module("test_autoscan")  # 共用 test_autoscan 的「用過一陣子的假電腦」產生器

CONFIG_VARS = ("OMNIKIT_AUTOSCAN_HOME", "OMNIKIT_STATE_DIR", "OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED",
               "OMNIKIT_AUTOSCAN_CHECK", "T3CODE_HOME", "OMNIKIT_MEM", "OMNIKIT_WARROOM_HOOK", "PYTHONUTF8")
CLAUDE_START = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1"}
AGY_START = {"hookEventName": "SessionStart", "conversationId": "c1"}


def iso_env(home: Path, tmp: Path, **extra) -> dict:
    """隔離環境：家目錄換成 home；系統暫存（TEMP／TMP／TMPDIR、LOCALAPPDATA）指到 tmp 底下的假資料夾，
    這樣 Windows 上 tmp_path 本身（在真的 %TEMP% 底下）不會被 mem_gate 的 G3 當成隔離區。"""
    env = homes.isolated_environ(home)
    for k in CONFIG_VARS:
        env.pop(k, None)
    fake_temp = tmp / "fake_temp"
    fake_temp.mkdir(parents=True, exist_ok=True)
    env.update({"LOCALAPPDATA": str(tmp / "local"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                "TEMP": str(fake_temp), "TMP": str(fake_temp), "TMPDIR": str(fake_temp)})
    env.update(extra)
    return env


def project(tmp: Path, name: str = "Proj") -> Path:
    """一般專案資料夾（不在暫存、scratch、盲審 worktree 底下）：開場比對該出聲的地方。"""
    d = tmp / "repos" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def claude_at(cwd: Path, **extra) -> dict:
    return {**CLAUDE_START, "cwd": str(cwd), **extra}


def agy_at(cwd: Path, **extra) -> dict:
    return {**AGY_START, "workspacePaths": [str(cwd)], **extra}


def _env_temp_roots(e):
    """只認環境變數指定的暫存目錄（Linux／macOS 的 /tmp、/var/tmp 是寫死的，tmp_path 一定在底下）。"""
    return [n for k in ("TMPDIR", "TEMP", "TMP") if e.get(k) for n in (mem_gate._norm_raw(e[k]), mem_gate._norm_real(e[k]))]


@pytest.fixture(autouse=True)
def _posix_tmp_is_not_isolated(monkeypatch):
    """只在非 Windows：tmp_path 在寫死的 /tmp 底下，不收窄的話「一般專案」也會被 G3 判成隔離，正向對照就測不到。
    Windows 不動（iso_env 已把 TEMP 指開），走的是完全沒改過的 mem_gate。"""
    if os.name != "nt":
        monkeypatch.setattr(mem_gate, "_temp_roots", _env_temp_roots)


def baseline(home: Path, env: dict) -> Path:
    """用跟 hook 一樣的環境跑一次 scan（不掃對話、不跑外部指令），寫到預設位置當開場比對的基線。"""
    assert autoscan.main(["scan", "--no-history", "--no-exec"], home=home, environ=env) == 0
    out = autoscan.default_out(home, env)
    assert out == home / ".omnikit" / "autoscan" / "scan.json" and out.is_file()
    return out


def change_default_model(home: Path):
    settings = home / ".t3" / "userdata" / "settings.json"
    doc = json.loads(settings.read_text(encoding="utf-8"))
    doc["defaultModelSelection"] = {"instanceId": "ag_main", "model": "gemini-4-neon"}
    settings.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def machine(tmp_path):
    """（假家目錄, 隔離環境, 在一般專案資料夾開場的 Claude／Codex SessionStart 輸入）。"""
    home = ta.make_home(tmp_path)
    env = iso_env(home, tmp_path)
    return home, env, claude_at(project(tmp_path))


# ---------- autoscan_hook：零干擾閘門 ----------

def test_hook_silent_without_baseline_and_never_calls_checker(machine):
    home, env, START = machine
    called = []
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: called.append(a)) is None
    assert called == []


def test_hook_same_settings_is_zero_output_and_change_is_one_line(machine):
    home, env, START = machine
    baseline(home, env)
    assert autoscan_hook.hint(START, env=env, home=home) is None
    change_default_model(home)
    line = autoscan_hook.hint(START, env=env, home=home)
    assert line and "\n" not in line and "預設模型" in line and "帳號" not in line
    assert "/ok 盤點" in line and "$ok 盤點" in line and "autoscan.py scan" in line and "不會自動改設定" in line


def test_hook_flags_model_unknown_to_routing(machine):
    home, env, START = machine
    baseline(home, env)
    cache = home / ".t3" / "caches" / "ag_main.json"
    c = json.loads(cache.read_text(encoding="utf-8"))
    c["models"].append({"slug": "gemini-10-flux"})
    cache.write_text(json.dumps(c), encoding="utf-8")
    line = autoscan_hook.hint(START, env=env, home=home)
    assert line and "路由表不認得的模型名字（gemini-10-flux）" in line


@pytest.mark.parametrize("var,val", [("OMNIKIT_AUTOSCAN_CHECK", "off"), ("OMNIKIT_AUTOSCAN_CHECK", "0"),
                                     ("OMNIKIT_AUTOSCAN_CHECK", "FALSE"), ("OMNIKIT_AUTOSCAN_CHECK", "no"),
                                     ("OMNIKIT_BLIND", "1"), ("OMNIKIT_EVAL_ISOLATED", "1")])
def test_hook_switch_and_blind_isolation_are_silent_even_when_changed(machine, var, val):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(START, env=env, home=home)  # 沒關時確實會提示
    assert autoscan_hook.hint(START, env={**env, var: val}, home=home) is None


def test_hook_switch_other_values_keep_it_on(machine):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(START, env={**env, "OMNIKIT_AUTOSCAN_CHECK": "on"}, home=home)


@pytest.mark.parametrize("extra", [
    {"agent_id": "a1"}, {"agent_type": "Explore"}, {"isSubagent": True}, {"source": "compact"}, {"source": "COMPACT"}])
def test_hook_subagent_and_compact_are_silent(machine, extra):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(START, env=env, home=home)  # 同一個 cwd、沒有子代理旗標時確實會提示
    assert autoscan_hook.hint({**START, **extra}, env=env, home=home) is None


def test_hook_isolated_cwd_is_silent_but_normal_cwd_is_not(machine, tmp_path, monkeypatch):
    home, env, START = machine
    # 系統暫存根目錄只認這個測試指定的 TEMP（Linux CI 的 tmp_path 本身就在 /tmp 底下，不然一般目錄也會被當成隔離區）
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda e: [mem_gate._norm_raw(e["TEMP"]), mem_gate._norm_real(e["TEMP"])])
    baseline(home, env)
    change_default_model(home)
    scratch = home / ".t3" / "scratch" / "x"
    blind_wt = home / ".t3" / "worktrees" / "Proj" / "blind-review-7"
    normal_wt = home / ".t3" / "worktrees" / "Proj" / "feat-login"
    for d in (scratch, blind_wt, normal_wt):
        d.mkdir(parents=True)
    env2 = {**env, "TEMP": str(tmp_path / "t"), "TMP": str(tmp_path / "t"), "TMPDIR": str(tmp_path / "t")}
    assert autoscan_hook.hint({**START, "cwd": str(scratch)}, env=env2, home=home) is None
    assert autoscan_hook.hint({**AGY_START, "workspacePaths": [str(blind_wt)]}, env=env2, home=home) is None
    assert autoscan_hook.hint({**START, "cwd": str(tmp_path / "t" / "job")}, env=env2, home=home) is None
    assert autoscan_hook.hint({**START, "cwd": str(normal_wt)}, env=env2, home=home)


@pytest.mark.parametrize("damage", ["{壞掉", "", "[]", '{"fingerprint": 3}', '{"fingerprint": {"version": 1}}',
                                    '{"fingerprint": {"version": 2, "accounts": 1}}'])
def test_hook_damaged_baseline_is_silent(machine, damage):
    home, env, START = machine
    out = baseline(home, env)
    change_default_model(home)
    out.write_text(damage, encoding="utf-8")
    assert autoscan_hook.hint(START, env=env, home=home) is None


def test_hook_baseline_path_is_a_directory_is_silent(machine):
    home, env, START = machine
    (home / ".omnikit" / "autoscan" / "scan.json").mkdir(parents=True)
    assert autoscan_hook.hint(START, env=env, home=home) is None


def test_hook_errors_bad_output_and_timeout_are_silent(machine):
    home, env, START = machine
    baseline(home, env)
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: 1 / 0) is None
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: ("一\n二", "x")) is None
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: ("   ", "x")) is None
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: "不是 tuple") is None
    assert autoscan_hook.hint(START, env=env, home=home, checker=lambda *a: ("一行", "x")) == "一行"
    # R1 阻擋 2：不是 JSON 物件、缺 cwd 一律 fail-closed（跟 mem_gate G2 一致），不再當成 {} 放行
    assert autoscan_hook.hint("不是 dict", env=env, home=home, checker=lambda *a: ("一行", "x")) is None
    t0 = time.perf_counter()
    slow = autoscan_hook.hint(START, env=env, home=home, budget_s=0.2,
                              checker=lambda *a: time.sleep(5) or ("太慢", "x"))
    assert slow is None and time.perf_counter() - t0 < 2.0


def test_hook_internal_error_outside_checker_is_silent(machine, monkeypatch):
    home, env, START = machine
    baseline(home, env)

    def broken(*a, **k):
        raise OSError("讀不到")

    monkeypatch.setattr(autoscan_hook, "baseline_path", broken)
    assert autoscan_hook.hint(START, env=env, home=home) is None
    monkeypatch.setattr(autoscan_hook, "silent_reason", broken)
    assert autoscan_hook.hint(START, env=env, home=home) is None


def test_hook_latency_with_real_quick_check_is_within_budget(machine):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    t0 = time.perf_counter()
    for _ in range(5):
        assert autoscan_hook.hint(START, env=env, home=home)
    assert (time.perf_counter() - t0) / 5 < autoscan_hook.BUDGET_S


def test_hook_never_writes_anything(machine):
    home, env, START = machine
    out = baseline(home, env)
    change_default_model(home)

    def snapshot():
        return {p: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()}

    before = snapshot()
    assert autoscan_hook.hint(START, env=env, home=home)
    assert snapshot() == before and out.is_file()


# ---------- t3_watch.py（Claude Code 與 Codex） ----------

def test_t3_watch_hint_goes_to_agent_and_user_and_keeps_other_parts():
    code, text = t3_watch.run(lambda: "T3 連不上", scan_hint=lambda s: "OmniKit 自動盤點：預設模型變了")
    doc = json.loads(text)
    assert code == 0 and doc["systemMessage"] == "OmniKit 自動盤點：預設模型變了"
    assert doc["hookSpecificOutput"]["additionalContext"] == "T3 連不上\n\nOmniKit 自動盤點：預設模型變了"


def test_t3_watch_without_hint_output_is_unchanged():
    assert t3_watch.run(lambda: None, scan_hint=lambda s: None) == (0, "")
    assert t3_watch.run(lambda: None, scan_hint=lambda s: "  ") == (0, "")
    _, text = t3_watch.run(lambda: "T3 連不上", scan_hint=lambda s: None)
    assert json.loads(text) == {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "T3 連不上"}}


def test_t3_watch_broken_hint_never_eats_t3_reminder():
    def boom(_):
        raise RuntimeError("壞掉")
    code, text = t3_watch.run(lambda: "T3 連不上", scan_hint=boom)
    assert code == 0 and json.loads(text)["hookSpecificOutput"]["additionalContext"] == "T3 連不上"
    assert "systemMessage" not in json.loads(text)


def test_t3_watch_main_wires_the_autoscan_hint(monkeypatch):
    seen = {}

    def fake_run(**kw):
        seen.update(kw)
        return 0, ""

    monkeypatch.setattr(t3_watch, "run", fake_run)
    raw = json.dumps(claude_at(Path("C:/使用者/專案")), ensure_ascii=False)
    # 真的 stdin 是位元組：hook 一律當 UTF-8 解（R1 阻擋 2），不跟系統語系（中文 Windows 的 cp950）走
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw.encode("utf-8")), encoding="cp950"))
    monkeypatch.setattr(sys, "argv", ["t3_watch.py"])
    assert t3_watch.main() == 0
    assert seen["scan_hint"] is t3_watch._autoscan_hint and seen["stdin_text"] == raw


def test_t3_watch_autoscan_hint_passes_payload_and_swallows_errors(monkeypatch):
    got = []
    monkeypatch.setattr(autoscan_hook, "hint", lambda p: got.append(p) or "一行")
    assert t3_watch._autoscan_hint(json.dumps(CLAUDE_START)) == "一行" and got == [CLAUDE_START]
    assert t3_watch._autoscan_hint("{壞") is None
    monkeypatch.setattr(autoscan_hook, "hint", lambda p: 1 / 0)
    assert t3_watch._autoscan_hint("{}") is None


def test_r1_t3_watch_never_turns_bad_stdin_into_an_empty_payload(monkeypatch):
    """R1 阻擋 2：空 stdin、解析失敗、不是 JSON 物件時，t3_watch 根本不呼叫 autoscan_hook（不當成 {} 放行）。"""
    called = []
    monkeypatch.setattr(autoscan_hook, "hint", lambda p: called.append(p) or "一行")
    for bad in ("", "  \n", "[]", '"x"', "3", "null", "{壞"):
        assert t3_watch._autoscan_hint(bad) is None
    assert called == []
    assert t3_watch._autoscan_hint(json.dumps(CLAUDE_START)) == "一行" and called == [CLAUDE_START]


# ---------- mem_hook.py（Antigravity） ----------

def test_mem_hook_agy_gets_hint_claude_does_not():
    def hint(_, **kw):
        return "OmniKit 自動盤點：x"

    agy = json.loads(mem_hook.handle_start(json.dumps(AGY_START), scan_hint=hint))
    assert agy == {"injectSteps": [{"systemMessage": {"systemMessage": "OmniKit 自動盤點：x"}}]}
    assert mem_hook.handle_start(json.dumps(CLAUDE_START), scan_hint=hint) == ""


def test_mem_hook_hint_appends_after_hot_header_and_drops_when_too_big(monkeypatch):
    monkeypatch.setattr(mem_hook, "render_context", lambda *a, **k: "熱頭")
    two = json.loads(mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p, **kw: "提示"))
    assert [s["systemMessage"]["systemMessage"] for s in two["injectSteps"]] == ["熱頭", "提示"]
    big = mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p, **kw: "長" * 600)
    assert json.loads(big) == {"injectSteps": [{"systemMessage": {"systemMessage": "熱頭"}}]}
    assert len(big.encode("utf-8")) <= mem_hook.MAX_JSON_BYTES


def test_mem_hook_broken_hint_keeps_hot_header(monkeypatch):
    monkeypatch.setattr(mem_hook, "render_context", lambda *a, **k: "熱頭")
    out = mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p, **kw: 1 / 0)
    assert json.loads(out) == {"injectSteps": [{"systemMessage": {"systemMessage": "熱頭"}}]}
    assert mem_hook.handle_start(json.dumps(AGY_START)) == mem_hook.format_output("agy", "熱頭")


def test_mem_hook_main_wires_hint_only_for_start(monkeypatch):
    seen = []
    monkeypatch.setattr(mem_hook, "handle_start", lambda raw, **kw: seen.append(("start", kw)) or "")
    monkeypatch.setattr(mem_hook, "handle_stop", lambda raw, **kw: seen.append(("stop", kw)) or "")
    for payload in (agy_at(Path("C:/使用者/專案")), {"hookEventName": "Stop"}):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp950"))
        assert mem_hook.main([]) == 0
    # 正式入口不帶 env／state_dir／home（真實環境）；提示只交給開場
    assert [(ev, kw.get("scan_hint")) for ev, kw in seen] == [("start", mem_hook._autoscan_hint), ("stop", None)]
    assert [(kw["env"], kw["state_dir"], kw["home"]) for _, kw in seen] == [(None, None, None)] * 2


def test_each_family_has_exactly_one_hint_entry(tmp_path):
    """Claude 與 Codex 的 SessionStart 都有 t3_watch；Antigravity 只有 mem_hook。Claude 也跑 mem_hook，但 mem_hook 只對
    Antigravity 的輸入加提示，所以三家各印一次。"""
    assert ("SessionStart", claude_allow.T3W, 30) in claude_allow.HOOKS
    assert ("SessionStart", claude_allow.MEM, 10) in claude_allow.HOOKS
    assert codex_hooks.EVENTS[codex_hooks.T3W] == "SessionStart"
    plug = tmp_path / "plugins" / "omnikit"
    plug.mkdir(parents=True)
    sync.write_agy_thin_plugin(plug, ROOT, {})
    hooks = json.loads((plug / "hooks.json").read_text(encoding="utf-8"))
    starts = [h["command"] for grp in hooks.values() for h in grp.get("SessionStart", [])]
    assert len(starts) == 1 and "mem_hook.py" in starts[0]


# ---------- 隔離端到端：子行程真的跑兩支 hook ----------

# 非 Windows 才用：/tmp、/var/tmp 在 mem_gate 裡寫死，tmp_path 一定在底下；子行程先把暫存根目錄收窄成只認環境變數，
# 再照 __main__ 跑真的 hook。Windows 直接跑沒改過的 hook（iso_env 已把 TEMP 指到假資料夾）。
POSIX_NARROW_TEMP = (
    "import runpy, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import mem_gate\n"
    "mem_gate._temp_roots = lambda e: [n for k in ('TMPDIR', 'TEMP', 'TMP') if e.get(k)"
    " for n in (mem_gate._norm_raw(e[k]), mem_gate._norm_real(e[k]))]\n"
    "sys.argv = sys.argv[2:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)


def hook_cmd(script: str) -> list[str]:
    path = str(SCRIPTS / script)
    if os.name == "nt":
        return [sys.executable, path]
    return [sys.executable, "-c", POSIX_NARROW_TEMP, str(SCRIPTS), path]


def run_hook(script: str, payload, env: dict, tmp: Path, *, where: Path | None = None):
    """payload 是 dict 就照三家的方式送 UTF-8 JSON；是 bytes 就原封不動送（測壞掉的輸入）。where：hook 行程的 cwd。"""
    data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    t0 = time.perf_counter()
    p = subprocess.run(hook_cmd(script), input=data, capture_output=True, env=env, cwd=str(where or tmp),
                       timeout=60, check=False)
    return p.returncode, p.stdout.decode("utf-8", "replace"), time.perf_counter() - t0


def hint_from(script: str, stdout: str):
    if not stdout.strip():
        return None
    doc = json.loads(stdout)
    if script == "t3_watch.py":
        return doc.get("systemMessage")
    lines = [s["systemMessage"]["systemMessage"] for s in doc.get("injectSteps", [])]
    return next((s for s in lines if s.startswith("OmniKit 自動盤點")), None)


@pytest.mark.parametrize("script,at", [("t3_watch.py", claude_at), ("mem_hook.py", agy_at)])
def test_e2e_hooks_in_isolated_homes(tmp_path, script, at):
    payload = at(project(tmp_path))
    # 1. 空家目錄（新電腦、從沒掃過）：0 提示
    empty = tmp_path / "empty"
    empty.mkdir()
    rc, out, _ = run_hook(script, payload, iso_env(empty, tmp_path), tmp_path)
    assert rc == 0 and hint_from(script, out) is None and "自動盤點" not in out
    # 2. 合成家目錄、基線相同：0 提示
    home = ta.make_home(tmp_path / "m")
    env = iso_env(home, tmp_path)
    base = baseline(home, env)
    rc, out, _ = run_hook(script, payload, env, tmp_path)
    assert rc == 0 and hint_from(script, out) is None and "自動盤點" not in out
    # 3. 有變更：剛好一行提示
    change_default_model(home)
    rc, out, _ = run_hook(script, payload, env, tmp_path)
    line = hint_from(script, out)
    assert rc == 0 and line and "預設模型" in line and "/ok 盤點" in line and out.count("OmniKit 自動盤點") == (
        2 if script == "t3_watch.py" else 1)  # t3_watch：additionalContext 與 systemMessage 各一次
    # 4. 盲審／評測隔離與開關：0 提示
    for k, v in (("OMNIKIT_BLIND", "1"), ("OMNIKIT_EVAL_ISOLATED", "1"), ("OMNIKIT_AUTOSCAN_CHECK", "off")):
        rc, out, _ = run_hook(script, payload, {**env, k: v}, tmp_path)
        assert rc == 0 and "自動盤點" not in out, k
    # 5. 損毀基線：0 提示、exit 0
    base.write_text("{壞掉", encoding="utf-8")
    rc, out, _ = run_hook(script, payload, env, tmp_path)
    assert rc == 0 and "自動盤點" not in out


def test_e2e_mem_hook_claude_payload_never_gets_hint(tmp_path):
    home = ta.make_home(tmp_path)
    env = iso_env(home, tmp_path)
    baseline(home, env)
    change_default_model(home)
    rc, out, _ = run_hook("mem_hook.py", claude_at(project(tmp_path)), env, tmp_path)
    assert rc == 0 and "自動盤點" not in out


# ---------- R1 審查修補 ----------
# 阻擋 1：盲審／評測 linked worktree（分支名、.claude/worktrees、外部 review worktree）與 junction 要跟 mem_gate 一樣 0 輸出
# 阻擋 2：缺 cwd／不是 JSON 物件一律 fail-closed；hook 的 stdin 一律當 UTF-8 解（中文 Windows 的 cp950 不能讓中文路徑繞過 G3）
# 阻擋 3：Antigravity 的提示另守預算，接近 1,000 B 的真實熱頭加上多類提示也不會被吃掉

def mk_linked_wt(main_repo: Path, wt: Path, meta_name: str, branch: str) -> Path:
    """純檔案造一個 linked git worktree：.git 是檔案，指回主 repo 的 .git/worktrees/<meta>，HEAD 指到 branch。"""
    wt.mkdir(parents=True, exist_ok=True)
    meta = main_repo / ".git" / "worktrees" / meta_name
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "commondir").write_text("../..\n", encoding="utf-8")
    (meta / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {meta.as_posix()}\n", encoding="utf-8")
    return wt


BLIND_PLACES = ("t3_hash_blind_branch", "t3_hash_eval_branch", "claude_native_blind_wt", "external_review_wt",
                "subdir_of_blind_branch_wt", "junction_neutral_to_blind")


@pytest.fixture
def places(machine, tmp_path):
    """（家目錄, 環境, 一般 worktree, {盲審場景: 路徑}）；基線已建、預設模型已改（不閉嘴就一定會提示）。"""
    home, env, _ = machine
    baseline(home, env)
    change_default_model(home)
    repo = project(tmp_path, "DemoProj")
    t3wt = home / ".t3" / "worktrees" / "DemoProj"
    hashed = mk_linked_wt(repo, t3wt / "t3-deadbeef", "t3-deadbeef", "blind-review-r1")
    sub = hashed / "engine" / "skills"
    sub.mkdir(parents=True)
    blind_real = t3wt / "blind-target"
    blind_real.mkdir(parents=True)
    junc = t3wt / "feat-alias"
    sync.make_dir_link(blind_real, junc)
    found = {
        "t3_hash_blind_branch": hashed,
        "t3_hash_eval_branch": mk_linked_wt(repo, t3wt / "t3-cafebabe", "t3-cafebabe", "eval-skill-x"),
        "claude_native_blind_wt": mk_linked_wt(repo, repo / ".claude" / "worktrees" / "blind-review-1", "claude-blind-1",
                                               "worktree-blind-review-1"),
        "external_review_wt": mk_linked_wt(repo, tmp_path / "repos" / "wt-review-pr75", "ext-review", "review-pr75"),
        "subdir_of_blind_branch_wt": sub,
        "junction_neutral_to_blind": junc,
    }
    normal = mk_linked_wt(repo, t3wt / "feat-normal", "feat-normal", "feat-x")
    try:
        yield home, env, normal, found
    finally:
        if sync.is_link(junc):
            sync.remove_dir_link(junc)


@pytest.mark.parametrize("which", BLIND_PLACES)
def test_r1_blind_worktrees_and_junction_are_silent_like_mem_gate(places, which):
    home, env, normal, found = places
    assert autoscan_hook.hint(claude_at(normal), env=env, home=home)  # 正向對照：一般 worktree 照樣提示
    cwd = found[which]
    assert mem_gate.isolation_reason(str(cwd), env=env, home=home).startswith("G6:")
    assert mem_gate.is_isolated_cwd(cwd, env=env, home=home) is True
    assert mem_gate.should_inject({"cwd": str(cwd)}, env=env, home=home)[0] is False
    assert autoscan_hook.hint(claude_at(cwd), env=env, home=home) is None
    assert autoscan_hook.hint(agy_at(cwd), env=env, home=home) is None


def test_r1_blind_worktrees_e2e_real_hooks(places, tmp_path):
    """子行程真的跑 t3_watch.py（Claude Code、Codex）與 mem_hook.py（Antigravity）：一般 worktree 有提示，盲審場景全部 0 提示。"""
    _, env, normal, found = places
    # 盲審路徑只放在輸入的 cwd（hook 只看輸入，不看行程的 cwd）；行程本身在 tmp_path 跑：
    # CI 刻意用超長、含空白與中文的暫存路徑，worktree 再往下幾層就超過 Windows 建行程時工作目錄的長度上限（WinError 267）
    for script, at in (("t3_watch.py", claude_at), ("mem_hook.py", agy_at)):
        rc, out, _ = run_hook(script, at(normal), env, tmp_path)
        assert rc == 0 and hint_from(script, out), (script, "normal")
        for which, cwd in found.items():
            rc, out, _ = run_hook(script, at(cwd), env, tmp_path)
            assert rc == 0 and "自動盤點" not in out, (script, which)


def test_r1_isolation_is_mem_gate_single_source(machine, monkeypatch):
    """autoscan_hook 只透過 mem_gate 的公開函式判斷隔離（不再複製 G3／G6、不碰 mem_gate 的私有函式）。"""
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    body = Path(autoscan_hook.__file__).read_text(encoding="utf-8").split("\ndef selftest", 1)[0]
    assert "mem_gate.isolation_reason(" in body
    assert [w for w in body.split() if "mem_gate._" in w] == []
    assert autoscan_hook.hint(START, env=env, home=home)
    monkeypatch.setattr(mem_gate, "isolation_reason", lambda *a, **k: "G6:blind_worktree_branch:x")
    assert autoscan_hook.hint(START, env=env, home=home) is None


def test_r1_isolation_reason_contract(machine, tmp_path):
    home, env, START = machine
    scratch = home / ".t3" / "scratch" / "job"
    scratch.mkdir(parents=True)
    assert mem_gate.isolation_reason(START["cwd"], env=env, home=home) == ""
    assert mem_gate.is_isolated_cwd(START["cwd"], env=env, home=home) is False
    assert mem_gate.isolation_reason(str(scratch), env=env, home=home) == "G3:isolated_root"
    assert mem_gate.isolation_reason(str(tmp_path / "fake_temp" / "x"), env=env, home=home) == "G3:isolated_root"
    for empty in ("", "  ", None):
        assert mem_gate.isolation_reason(empty, env=env, home=home) == "G2:missing_cwd"
        assert mem_gate.is_isolated_cwd(empty, env=env, home=home) is True
    # should_inject 改成共用同一段實作後，隔離區的判定原因不變
    assert mem_gate.should_inject({"cwd": str(scratch)}, env=env, home=home) == (False, "G3:isolated_root", None)


@pytest.mark.parametrize("payload", [None, [], "字串", 3, {}, {"hook_event_name": "SessionStart"},
                                     {"hookEventName": "SessionStart", "workspacePaths": []}, {"cwd": "   "}])
def test_r1_malformed_or_cwdless_input_is_fail_closed(machine, payload):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(START, env=env, home=home)  # 正向對照
    assert autoscan_hook.hint(payload, env=env, home=home) is None


def test_r1_cp950_stdin_and_cwdless_input_in_real_hooks(machine, tmp_path):
    """模擬繁中 Windows：子行程的 stdio 預設編碼是 cp950，三家照樣送 UTF-8 JSON。"""
    home, env, _ = machine
    baseline(home, env)
    change_default_model(home)
    env950 = {**env, "PYTHONIOENCODING": "cp950"}
    env950.pop("PYTHONUTF8", None)
    zh_proj = project(tmp_path, "中文專案")
    zh_scratch = home / ".t3" / "scratch" / "盲審測試"
    en_scratch = home / ".t3" / "scratch" / "blind-en"
    for d in (zh_scratch, en_scratch):
        d.mkdir(parents=True)
    for script, at in (("t3_watch.py", claude_at), ("mem_hook.py", agy_at)):
        # 正向對照：中文的一般專案路徑在 cp950 下也要解對、照樣提示（證明不是一律閉嘴）
        rc, out, _ = run_hook(script, at(zh_proj), env950, tmp_path, where=zh_proj)
        assert rc == 0 and hint_from(script, out) and "預設模型" in hint_from(script, out), script
        for cwd in (zh_scratch, en_scratch):
            rc, out, _ = run_hook(script, at(cwd), env950, tmp_path, where=cwd)
            assert rc == 0 and "自動盤點" not in out, (script, cwd.name)
        cwdless = {k: v for k, v in at(zh_proj).items() if k not in ("cwd", "workspacePaths")}
        broken = [json.dumps(cwdless).encode("utf-8"), b"", b"[]", b"{bad", b"null",
                  json.dumps(at(zh_proj), ensure_ascii=False).encode("cp950")]  # 最後一個：不是 UTF-8 的位元組
        for data in broken:
            for where in (en_scratch, tmp_path / "fake_temp", zh_proj):
                rc, out, _ = run_hook(script, data, env950, tmp_path, where=where)
                assert rc == 0 and "自動盤點" not in out, (script, data[:30], where.name)


def near_full_hot_header() -> str:
    """接近 mem.HOT_MAX_BYTES（1,000 B）的熱頭，含換行與引號（JSON 轉義後更長），比照真實多條決策的熱頭。"""
    line = '- D-20261209-01-示範決策（2026-12-09）：主線負責跨線核對與接續（revisit："仍需翻別線"）\n'
    text = "⟦omnikit-mem hv1 Proj⟧\n有效決策（personal）：\n"
    while len((text + line).encode("utf-8")) <= 1000 - len("⟦/omnikit-mem⟧".encode()):
        text += line
    return text + "⟦/omnikit-mem⟧"


def test_r1_agy_keeps_real_multi_category_notice_with_near_full_hot_header(machine, tmp_path, monkeypatch):
    home, env, _ = machine
    baseline(home, env)
    # 三類同時變：帳號啟用狀態、預設模型、5 個路由表不認得的模型（提示最長的情況）
    settings = home / ".t3" / "userdata" / "settings.json"
    doc = json.loads(settings.read_text(encoding="utf-8"))
    doc["providerInstances"]["ag_old"]["enabled"] = True
    doc["defaultModelSelection"] = {"instanceId": "ag_main", "model": "gemini-4-neon"}
    settings.write_text(json.dumps(doc), encoding="utf-8")
    cache = home / ".t3" / "caches" / "ag_main.json"
    c = json.loads(cache.read_text(encoding="utf-8"))
    c["models"] += [{"slug": f"gemini-10-flux-preview-06{i}"} for i in range(5)]
    cache.write_text(json.dumps(c), encoding="utf-8")
    payload = agy_at(project(tmp_path))
    notice = mem_hook._autoscan_hint(payload, env=env, home=home)  # 非阻擋 2：env／home 一路傳到 autoscan_hook
    assert notice and "帳號實例或啟用狀態" in notice and "預設模型" in notice and "等 5 個" in notice
    assert len(notice.encode("utf-8")) <= mem_hook.MAX_NOTICE_BYTES
    hot = near_full_hot_header()
    assert 950 <= len(hot.encode("utf-8")) <= 1000
    assert len(mem_hook.format_output("agy", hot).encode("utf-8")) <= mem_hook.MAX_JSON_BYTES  # 熱頭單獨的契約不變
    monkeypatch.setattr(mem_hook, "render_context", lambda *a, **k: hot)
    out = mem_hook.handle_start(json.dumps(payload, ensure_ascii=False), env=env, home=home,
                                state_dir=tmp_path / "state", scan_hint=mem_hook._autoscan_hint)
    steps = [s["systemMessage"]["systemMessage"] for s in json.loads(out)["injectSteps"]]
    assert steps == [hot, notice]
    assert len(out.encode("utf-8")) <= mem_hook.MAX_JSON_WITH_NOTICE_BYTES


def test_r1_agy_budget_drops_only_the_notice(monkeypatch):
    hot = near_full_hot_header()
    too_long = "OmniKit 自動盤點：" + "長" * mem_hook.MAX_NOTICE_BYTES
    assert mem_hook.format_agy_with_notice(hot, too_long) == mem_hook.format_output("agy", hot)
    # 沒有熱頭時整份遠低於 2,000 B，提示單獨超過 MAX_NOTICE_BYTES 仍要捨棄（異常長的一行不進開場）
    assert mem_hook.format_agy_with_notice("", too_long) == ""
    assert mem_hook.format_agy_with_notice("", "長" * (mem_hook.MAX_NOTICE_BYTES // 3))  # 剛好在上限內照送
    # 熱頭本身超過 1,400 B 契約（照舊不注入熱頭），提示仍可單獨送出
    huge = "熱" * 600
    assert mem_hook.format_output("agy", huge) == ""
    alone = json.loads(mem_hook.format_agy_with_notice(huge, "OmniKit 自動盤點：x"))
    assert alone == {"injectSteps": [{"systemMessage": {"systemMessage": "OmniKit 自動盤點：x"}}]}
    assert mem_hook.format_agy_with_notice("", None) == mem_hook.format_output("agy", "")


@pytest.mark.parametrize("sessions,first", [({"zh-Hans": 9, "en": 1}, "zh-TW"), ({"ja": 8, "unknown": 3}, "en"),
                                             ({"ko": 5}, "en"), ({"zh-Hant": 4, "ja": 3, "zh-Hans": 3}, "zh-TW")])
def test_r1_report_language_suggestions_are_values_the_profile_accepts(sessions, first):
    """R1 非阻擋 1：建議頁的語言只能是 answers.schema.json 收的 zh-TW／en；簡中、日文、韓文推不出設定值，改成題目問。"""
    import autoscan_report
    enum = json.loads((ROOT / "engine" / "schema" / "answers.schema.json").read_text(encoding="utf-8"))[
        "properties"]["language"]["enum"]
    scan = {"options": {"days": 60, "recent_days": 30}, "history": {"enabled": True, "windows": {
        "60d": {"sessions": 10}, "30d": {"sessions": 10, "languages": {"sessions": sessions}}}}}
    b = autoscan_report.build(scan)
    assert [r for r in b["recommendations"] if r["id"] == "language"] == []
    q = next(q for q in b["questions"] if q["id"] == "language")
    codes = [o["label"].split("（")[1].split("）")[0] for o in q["options"]]
    assert codes[0] == first and "（建議）" in q["options"][0]["label"]
    assert set(codes) <= set(enum) and len(codes) == len(set(codes)) >= 2


# ---------- 使用者觸發入口 ----------

def run_setup(args, env, tmp):
    p = subprocess.run([sys.executable, str(SETUP_DIR / "scripts" / "setup.py"), *args], capture_output=True,
                       env={**env, "OMNIKIT_HOME": str(ROOT)}, cwd=str(tmp), timeout=120, check=False)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def test_setup_autoscan_forwards_scan_report_and_check(tmp_path):
    home = ta.make_home(tmp_path)
    env = iso_env(home, tmp_path)
    rc, out, err = run_setup(["autoscan", "scan", "--no-exec"], env, tmp_path)
    assert rc == 0 and "已寫出統計" in out and "只在本機" in err and "--no-history" in err
    # R1 非阻擋 5：scan 只寫統計，接著印出看建議頁的實際指令（用這支腳本的真實路徑）
    assert f"看一頁建議配置：uv run {(SCRIPTS / 'autoscan.py').resolve().as_posix()} report" in out
    assert (home / ".omnikit" / "autoscan" / "scan.json").is_file()
    rc, out, _ = run_setup(["autoscan", "report"], env, tmp_path)
    assert rc == 0 and out.startswith("# OmniKit 建議配置") and "照建議" in out and "| # | 建議 | 依據 |" in out
    rc, out, _ = run_setup(["autoscan", "check"], env, tmp_path)
    assert rc == 0 and out == ""
    rc, _, err = run_setup(["bogus"], env, tmp_path)
    assert rc != 0 and "autoscan" in err


def test_report_without_scan_reads_default_and_fails_cleanly_when_missing(tmp_path, capsys):
    home = ta.make_home(tmp_path)
    env = iso_env(home, tmp_path)
    assert autoscan.main(["report"], home=home, environ=env) == 2
    assert "讀不到掃描結果" in capsys.readouterr().err
    baseline(home, env)
    capsys.readouterr()
    assert autoscan.main(["report"], home=home, environ=env) == 0
    assert capsys.readouterr().out.startswith("# OmniKit 建議配置")


def test_fresh_machine_report_has_lean_defaults_and_zero_questions(tmp_path):
    home = tmp_path / "fresh"
    home.mkdir()
    env = iso_env(home, tmp_path)
    rc, _, _ = run_setup(["autoscan", "scan", "--no-exec"], env, tmp_path)
    rc2, out, _ = run_setup(["autoscan", "report"], env, tmp_path)
    assert rc == 0 and rc2 == 0 and "問題：0 題" in out
    for skill in ("omnikit-setup", "omnikit-handoff", "omnikit-mem", "omnikit-verify", "omnikit-research"):
        assert skill in out


def test_hint_commands_and_ok_route_really_exist(machine):
    home, env, START = machine
    baseline(home, env)
    change_default_model(home)
    line = autoscan_hook.hint(START, env=env, home=home)
    assert "/ok 盤點" in line and "$ok 盤點" in line and "uv run ~/.omnikit/current/engine/scripts/autoscan.py scan" in line
    with pytest.raises(SystemExit) as e:  # 提示裡的 scan 子指令真的存在
        autoscan.main(["scan", "--help"], home=home, environ=env)
    assert e.value.code == 0
    ok_raw = (ROOT / "engine" / "skills" / "ok" / "SKILL.md").read_text(encoding="utf-8")
    row = next(ln for ln in ok_raw.splitlines() if ln.startswith("| `scan`、`盤點`"))
    assert "omnikit-setup" in row and "實驗中" in row and "`盤點`" in row
    menu = ok_raw.split("## 主選單", 1)[1].split("## 錯誤恢復", 1)[0]
    assert "盤點" not in menu  # 實驗中：不列進主選單
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "盤點" not in readme and "autoscan" not in readme  # Q21：實驗中不進 README


# ---------- omnikit-setup SKILL.md：Q25 契約 ----------

def test_setup_skill_follows_q25_and_stays_manual_and_small():
    raw = (SETUP_DIR / "SKILL.md").read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["disable-model-invocation"] is True and len(fm["description"]) <= 60
    policy = yaml.safe_load((SETUP_DIR / "agents" / "openai.yaml").read_text(encoding="utf-8"))
    assert policy["policy"]["allow_implicit_invocation"] is False
    assert len(raw.encode("utf-8")) < 12000
    body = raw.split("## 1. 盤點", 1)
    assert len(body) == 2, "第 1 步必須是自動盤點"
    for must in ("uv run scripts/setup.py autoscan scan", "uv run scripts/setup.py autoscan report", "--no-history",
                 "不上傳", "不呼叫模型", "不開金鑰", "是告知不是提問", "照建議", "改第 N 行", "0 題", "點頭",
                 "每題附建議選項", "$ARGUMENTS", "`盤點`", "實驗中", "OMNIKIT_AUTOSCAN_CHECK=off",
                 "uv run scripts/setup.py profile --answers <answers_file> --write --apply"):
        assert must in raw, must
    # 盤點在預覽之前、預覽在寫入之前
    i_scan = raw.index("setup.py autoscan scan")
    i_preview = raw.index("uv run scripts/setup.py profile --answers <answers_file>\n")
    i_write = raw.index("--write --apply")
    assert i_scan < i_preview < i_write
    assert "最多 5 題" not in raw and "第一輪" not in raw  # 不再是先問 4–5 題的訪談
