"""自動盤點接進安裝流程與開場 hook（階段 B #2，Q25–Q27，實驗中）的 pytest。

全部在 tmp_path 造假的家目錄（homes.isolated_environ），不碰真實的 agent 設定。涵蓋：
- autoscan_hook 的零干擾閘門：開關、盲審／評測隔離、子代理、compact、隔離 cwd、無基線、損毀基線、例外、逾時。
- t3_watch.py（Claude Code、Codex）與 mem_hook.py（Antigravity）的接線：各家只印一次、提示同時給 agent 與使用者、
  比對壞掉不吃掉原本的 T3 提醒與記憶熱頭、Antigravity 超過 1,400 B 就捨棄提示保住熱頭。
- 隔離端到端：用子行程真的跑兩支 hook（空家目錄、有變更的合成家目錄、相同、盲審隔離、損毀基線）。
- 使用者觸發入口：setup.py autoscan 轉發、report 預設讀上次統計、/ok 盤點路由、提示裡的指令都真的存在。
- omnikit-setup SKILL.md 的 Q25 契約：先盤點、照建議／改第 N 行、新電腦 0 題、點頭才套用、純手動與體積上限。
"""
import importlib
import io
import json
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
               "OMNIKIT_AUTOSCAN_CHECK", "T3CODE_HOME")
CLAUDE_START = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1"}
AGY_START = {"hookEventName": "SessionStart", "conversationId": "c1"}


def iso_env(home: Path, tmp: Path, **extra) -> dict:
    env = homes.isolated_environ(home)
    for k in CONFIG_VARS:
        env.pop(k, None)
    env.update({"LOCALAPPDATA": str(tmp / "local"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"})
    env.update(extra)
    return env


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
    home = ta.make_home(tmp_path)
    env = iso_env(home, tmp_path)
    return home, env


# ---------- autoscan_hook：零干擾閘門 ----------

def test_hook_silent_without_baseline_and_never_calls_checker(machine):
    home, env = machine
    called = []
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home, checker=lambda *a: called.append(a)) is None
    assert called == []


def test_hook_same_settings_is_zero_output_and_change_is_one_line(machine):
    home, env = machine
    baseline(home, env)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home) is None
    change_default_model(home)
    line = autoscan_hook.hint(CLAUDE_START, env=env, home=home)
    assert line and "\n" not in line and "預設模型" in line and "帳號" not in line
    assert "/ok 盤點" in line and "$ok 盤點" in line and "autoscan.py scan" in line and "不會自動改設定" in line


def test_hook_flags_model_unknown_to_routing(machine):
    home, env = machine
    baseline(home, env)
    cache = home / ".t3" / "caches" / "ag_main.json"
    c = json.loads(cache.read_text(encoding="utf-8"))
    c["models"].append({"slug": "gemini-10-flux"})
    cache.write_text(json.dumps(c), encoding="utf-8")
    line = autoscan_hook.hint(CLAUDE_START, env=env, home=home)
    assert line and "路由表不認得的模型名字（gemini-10-flux）" in line


@pytest.mark.parametrize("var,val", [("OMNIKIT_AUTOSCAN_CHECK", "off"), ("OMNIKIT_AUTOSCAN_CHECK", "0"),
                                     ("OMNIKIT_AUTOSCAN_CHECK", "FALSE"), ("OMNIKIT_AUTOSCAN_CHECK", "no"),
                                     ("OMNIKIT_BLIND", "1"), ("OMNIKIT_EVAL_ISOLATED", "1")])
def test_hook_switch_and_blind_isolation_are_silent_even_when_changed(machine, var, val):
    home, env = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home)  # 沒關時確實會提示
    assert autoscan_hook.hint(CLAUDE_START, env={**env, var: val}, home=home) is None


def test_hook_switch_other_values_keep_it_on(machine):
    home, env = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(CLAUDE_START, env={**env, "OMNIKIT_AUTOSCAN_CHECK": "on"}, home=home)


@pytest.mark.parametrize("payload", [
    {**CLAUDE_START, "agent_id": "a1"}, {**CLAUDE_START, "agent_type": "Explore"}, {**CLAUDE_START, "isSubagent": True},
    {**CLAUDE_START, "source": "compact"}, {**CLAUDE_START, "source": "COMPACT"}])
def test_hook_subagent_and_compact_are_silent(machine, payload):
    home, env = machine
    baseline(home, env)
    change_default_model(home)
    assert autoscan_hook.hint(payload, env=env, home=home) is None


def test_hook_isolated_cwd_is_silent_but_normal_cwd_is_not(machine, tmp_path, monkeypatch):
    home, env = machine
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
    assert autoscan_hook.hint({**CLAUDE_START, "cwd": str(scratch)}, env=env2, home=home) is None
    assert autoscan_hook.hint({**AGY_START, "workspacePaths": [str(blind_wt)]}, env=env2, home=home) is None
    assert autoscan_hook.hint({**CLAUDE_START, "cwd": str(tmp_path / "t" / "job")}, env=env2, home=home) is None
    assert autoscan_hook.hint({**CLAUDE_START, "cwd": str(normal_wt)}, env=env2, home=home)


@pytest.mark.parametrize("damage", ["{壞掉", "", "[]", '{"fingerprint": 3}', '{"fingerprint": {"version": 1}}',
                                    '{"fingerprint": {"version": 2, "accounts": 1}}'])
def test_hook_damaged_baseline_is_silent(machine, damage):
    home, env = machine
    out = baseline(home, env)
    change_default_model(home)
    out.write_text(damage, encoding="utf-8")
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home) is None


def test_hook_baseline_path_is_a_directory_is_silent(machine):
    home, env = machine
    (home / ".omnikit" / "autoscan" / "scan.json").mkdir(parents=True)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home) is None


def test_hook_errors_bad_output_and_timeout_are_silent(machine):
    home, env = machine
    baseline(home, env)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home, checker=lambda *a: 1 / 0) is None
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home, checker=lambda *a: ("一\n二", "x")) is None
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home, checker=lambda *a: ("   ", "x")) is None
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home, checker=lambda *a: "不是 tuple") is None
    assert autoscan_hook.hint("不是 dict", env=env, home=home, checker=lambda *a: ("一行", "x")) == "一行"
    t0 = time.perf_counter()
    slow = autoscan_hook.hint(CLAUDE_START, env=env, home=home, budget_s=0.2,
                              checker=lambda *a: time.sleep(5) or ("太慢", "x"))
    assert slow is None and time.perf_counter() - t0 < 2.0


def test_hook_internal_error_outside_checker_is_silent(machine, monkeypatch):
    home, env = machine
    baseline(home, env)

    def broken(*a, **k):
        raise OSError("讀不到")

    monkeypatch.setattr(autoscan_hook, "baseline_path", broken)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home) is None
    monkeypatch.setattr(autoscan_hook, "silent_reason", broken)
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home) is None


def test_hook_latency_with_real_quick_check_is_within_budget(machine):
    home, env = machine
    baseline(home, env)
    change_default_model(home)
    t0 = time.perf_counter()
    for _ in range(5):
        assert autoscan_hook.hint(CLAUDE_START, env=env, home=home)
    assert (time.perf_counter() - t0) / 5 < autoscan_hook.BUDGET_S


def test_hook_never_writes_anything(machine):
    home, env = machine
    out = baseline(home, env)
    change_default_model(home)

    def snapshot():
        return {p: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()}

    before = snapshot()
    assert autoscan_hook.hint(CLAUDE_START, env=env, home=home)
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
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(CLAUDE_START)))
    monkeypatch.setattr(sys, "argv", ["t3_watch.py"])
    assert t3_watch.main() == 0
    assert seen["scan_hint"] is t3_watch._autoscan_hint and seen["stdin_text"] == json.dumps(CLAUDE_START)


def test_t3_watch_autoscan_hint_passes_payload_and_swallows_errors(monkeypatch):
    got = []
    monkeypatch.setattr(autoscan_hook, "hint", lambda p: got.append(p) or "一行")
    assert t3_watch._autoscan_hint(json.dumps(CLAUDE_START)) == "一行" and got == [CLAUDE_START]
    assert t3_watch._autoscan_hint("{壞") is None
    monkeypatch.setattr(autoscan_hook, "hint", lambda p: 1 / 0)
    assert t3_watch._autoscan_hint("{}") is None


# ---------- mem_hook.py（Antigravity） ----------

def test_mem_hook_agy_gets_hint_claude_does_not():
    def hint(_):
        return "OmniKit 自動盤點：x"

    agy = json.loads(mem_hook.handle_start(json.dumps(AGY_START), scan_hint=hint))
    assert agy == {"injectSteps": [{"systemMessage": {"systemMessage": "OmniKit 自動盤點：x"}}]}
    assert mem_hook.handle_start(json.dumps(CLAUDE_START), scan_hint=hint) == ""


def test_mem_hook_hint_appends_after_hot_header_and_drops_when_too_big(monkeypatch):
    monkeypatch.setattr(mem_hook, "render_context", lambda *a, **k: "熱頭")
    two = json.loads(mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p: "提示"))
    assert [s["systemMessage"]["systemMessage"] for s in two["injectSteps"]] == ["熱頭", "提示"]
    big = mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p: "長" * 600)
    assert json.loads(big) == {"injectSteps": [{"systemMessage": {"systemMessage": "熱頭"}}]}
    assert len(big.encode("utf-8")) <= mem_hook.MAX_JSON_BYTES


def test_mem_hook_broken_hint_keeps_hot_header(monkeypatch):
    monkeypatch.setattr(mem_hook, "render_context", lambda *a, **k: "熱頭")
    out = mem_hook.handle_start(json.dumps(AGY_START), scan_hint=lambda p: 1 / 0)
    assert json.loads(out) == {"injectSteps": [{"systemMessage": {"systemMessage": "熱頭"}}]}
    assert mem_hook.handle_start(json.dumps(AGY_START)) == mem_hook.format_output("agy", "熱頭")


def test_mem_hook_main_wires_hint_only_for_start(monkeypatch):
    seen = []
    monkeypatch.setattr(mem_hook, "handle_start", lambda raw, **kw: seen.append(("start", kw)) or "")
    monkeypatch.setattr(mem_hook, "handle_stop", lambda raw, **kw: seen.append(("stop", kw)) or "")
    for payload in (AGY_START, {"hookEventName": "Stop"}):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert mem_hook.main([]) == 0
    assert seen == [("start", {"scan_hint": mem_hook._autoscan_hint}), ("stop", {})]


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

def run_hook(script: str, payload: dict, env: dict, tmp: Path):
    t0 = time.perf_counter()
    p = subprocess.run([sys.executable, str(SCRIPTS / script)], input=json.dumps(payload).encode("utf-8"),
                       capture_output=True, env=env, cwd=str(tmp), timeout=60, check=False)
    return p.returncode, p.stdout.decode("utf-8", "replace"), time.perf_counter() - t0


def hint_from(script: str, stdout: str):
    if not stdout.strip():
        return None
    doc = json.loads(stdout)
    if script == "t3_watch.py":
        return doc.get("systemMessage")
    lines = [s["systemMessage"]["systemMessage"] for s in doc.get("injectSteps", [])]
    return next((s for s in lines if s.startswith("OmniKit 自動盤點")), None)


@pytest.mark.parametrize("script,payload", [("t3_watch.py", CLAUDE_START), ("mem_hook.py", AGY_START)])
def test_e2e_hooks_in_isolated_homes(tmp_path, script, payload):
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
    rc, out, _ = run_hook("mem_hook.py", CLAUDE_START, env, tmp_path)
    assert rc == 0 and "自動盤點" not in out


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
    home, env = machine
    baseline(home, env)
    change_default_model(home)
    line = autoscan_hook.hint(CLAUDE_START, env=env, home=home)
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
