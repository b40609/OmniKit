# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""hook 直接用 Python 直譯器的絕對路徑跑，不經 `uv run`（2026-11-29，Rust 化評估選項 (b)，停損線 p50 150 ms）。

為什麼：hook 每次工具呼叫都會啟動。`uv run --script` 每次都要解析腳本標頭、找直譯器；Claude Code 的
shell form 在 Windows 還要先起一個 Git Bash。hook 腳本都只用標準函式庫（PEP 723 標頭 `dependencies = []`），
可以直接交給直譯器。量測方式見 hook_bench.py。

怎麼做：
- 找直譯器：sync 時跑 `uv python find --no-project <requires-python>`，找的就是 `uv run --script` 本來會用的那支
  （uv 會在快取建一個空的虛擬環境，基底就是這支；找到虛擬環境就換成它的基底，因為 `uv cache clean` 會清掉），
  實跑一次確認版本，再把絕對路徑寫進 hook 指令。
  路徑是每台電腦當場找的，repo 裡不寫死任何人的路徑；Windows、macOS、Linux 同一套。
- 腳本標頭有任何依賴、找不到 uv、找不到合用的直譯器：那支 hook 照舊走 `uv run --script`。
- 直譯器加 `-S`：不載入 site。`uv run --script` 本來就是在快取的空虛擬環境裡跑（看不到系統的 site-packages），
  `-S` 讓直接跑的行為跟它一樣，使用者裝的 .pth（例如可編輯安裝）也不會拖慢或干擾 hook。
  不加 `-E`：使用者設的 PYTHONIOENCODING 這類變數照常生效，跟 uv run 時一樣。
- 不直接跑 `python 腳本.py`，改用 `-P -c <LAUNCH> 腳本.py` 這段小啟動碼：
  - 腳本不見了（repo 搬走、刪掉）時回 exit 0。直接跑腳本或 `uv run` 都是 exit 2，在 PreToolUse 代表擋下工具呼叫。
  - 用 `runpy.run_module(..., run_name="__main__")` 跑，行為跟直接跑腳本一樣，但會用 `__pycache__` 的 pyc，
    不用每次從原始碼重新編譯（主程式的 .py 不會被快取）。
  - `-P` 不把目前資料夾放進 sys.path：hook 的工作目錄是使用者的專案，專案裡同名的 .py 不會蓋掉標準函式庫。
  - 啟動碼不含任何引號，exec form、pwsh、cmd、sh 都不用處理跳脫。
- 一律 fail-open，直譯器之後被移除或升級掉時：
  - Claude Code 用官方 exec form（`command` 是直譯器、`args` 是參數，不經 shell，v2.1.139 起支援）。
    執行檔不存在時官方定義為 non-blocking error，工具呼叫照常進行；SessionStart 的 home_watch 照舊走 uv run，
    開新對話時發現直譯器不見了就在背景重跑 sync（改回可用的直譯器或 uv run）並提示一行。
    `claude --version` 低於 v2.1.139 或查不到版本時不用 exec form，照舊走 uv run。
  - Codex（Windows 用 pwsh 跑）與 Antigravity（Windows 用 cmd /c 跑）：指令本身先檢查直譯器在不在，
    不在就退回 `uv run --script`，shell 已經起好了，退回不多花啟動時間。
- `OMNIKIT_HOOK_PYTHON`：設成直譯器路徑就用那支（一樣會實跑確認）；設成 `uv`（或 off）就一律走 uv run。

用法：uv run engine/scripts/hook_python.py            印出這台會用的直譯器與 Claude exec form 判斷
      uv run engine/scripts/hook_python.py --selftest
"""
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

FLAGS = ("-S", "-P")
# -c 啟動碼：腳本不在就 exit 0（fail-open）；在就用腳本所在資料夾當 sys.path[0]、以 __main__ 身分跑（會用 pyc 快取）。
# -c 裡 __name__ 就是 "__main__"，所以不用寫引號
LAUNCH = ("import sys,os;s=sys.argv[1];sys.path.insert(0,os.path.dirname(s));sys.argv=sys.argv[1:];"
          "os.path.isfile(s)or sys.exit(0);import runpy;"
          "runpy.run_module(os.path.basename(s)[:-3],run_name=__name__,alter_sys=True)")
DEFAULT_SPEC = ">=3.11"
CLAUDE_EXEC_MIN = (2, 1, 139)  # Claude Code changelog 2.1.139：command hook 加 args（exec form），不經 shell 直接起程式
OFF = {"uv", "off", "0", "false", "no"}
ENV = "OMNIKIT_HOOK_PYTHON"
_HEADER = re.compile(r"^# /// script\s*$(.*?)^# ///\s*$", re.MULTILINE | re.DOTALL)


def script_header(path: Path) -> dict | None:
    """讀 PEP 723 標頭；沒有標頭或讀不懂回 None。"""
    try:
        m = _HEADER.search(Path(path).read_text(encoding="utf-8"))
        if not m:
            return None
        body = "\n".join(line[2:] if line.startswith("# ") else line[1:] for line in m.group(1).splitlines() if line.startswith("#"))
        return tomllib.loads(body)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None


def stdlib_only(path: Path) -> bool:
    """標頭明寫 dependencies = [] 才算只用標準函式庫；沒寫或有依賴都要交給 uv run 處理。"""
    head = script_header(path)
    return isinstance(head, dict) and head.get("dependencies") == []


def spec_of(path: Path) -> str:
    head = script_header(path)
    spec = head.get("requires-python") if isinstance(head, dict) else None
    return spec if isinstance(spec, str) and spec.strip() else DEFAULT_SPEC


def _min_version(spec: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"\s*>=\s*(\d+)\.(\d+)\s*", spec)
    return (int(m[1]), int(m[2])) if m else None


def verify(candidate: str, spec: str = DEFAULT_SPEC, runner=subprocess.run, _depth: int = 0) -> str | None:
    """實跑一次：存在、不是 Microsoft Store 別名、版本符合 requires-python，才回傳正規化的絕對路徑。
    找到的是虛擬環境（例如 uv 的快取環境，`uv cache clean` 就沒了）就改用它的基底直譯器。"""
    if not candidate:
        return None
    p = Path(candidate)
    if not p.is_absolute() or not p.is_file() or "windowsapps" in str(p).lower():
        return None
    # 是不是虛擬環境不能只比 sys.prefix：Python 3.13 以前由 site 模組改 prefix，這裡加了 -S，看起來會跟基底一樣，
    # 所以也看執行檔旁邊或上一層有沒有 pyvenv.cfg
    probe = ("import os,sys;d=os.path.dirname(sys.executable);print('%d.%d' % sys.version_info[:2]);"
             "print(int(sys.prefix != sys.base_prefix or any(os.path.isfile(os.path.join(x, 'pyvenv.cfg'))"
             " for x in (d, os.path.dirname(d)))));print(getattr(sys, '_base_executable', '') or '')")
    try:
        r = runner([str(p), *FLAGS, "-c", probe], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (r.stdout or "").strip().splitlines()
    m = re.fullmatch(r"(\d+)\.(\d+)", lines[0].strip()) if lines else None
    if r.returncode != 0 or not m:
        return None
    want = _min_version(spec)
    if want and (int(m[1]), int(m[2])) < want:
        return None
    if len(lines) >= 3 and lines[1].strip() == "1":
        base = lines[2].strip()
        if _depth or not base or Path(base) == p:
            return None
        return verify(base, spec, runner, _depth + 1)
    return p.as_posix()


def uv_path(environ=None) -> str | None:
    environ = os.environ if environ is None else environ
    return environ.get("UV") or shutil.which("uv")


@functools.lru_cache(maxsize=16)
def _resolve_cached(spec: str, uv: str | None, override: str) -> str | None:
    if override.lower() in OFF:
        return None
    if override:
        return verify(override, spec)
    if not uv:
        return None
    try:
        # 在 uv run 裡（VIRTUAL_ENV 指到暫存環境）或資料夾裡有 .venv 時，find 會回那個環境；拿掉並換到暫存資料夾找
        env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "CONDA_PREFIX")}
        r = subprocess.run([uv, "python", "find", "--no-project", spec], capture_output=True, text=True, timeout=30,
                           check=False, env=env, cwd=tempfile.gettempdir())
    except (OSError, subprocess.SubprocessError):
        return None
    found = (r.stdout or "").strip().splitlines()
    return verify(found[-1].strip(), spec) if r.returncode == 0 and found else None


def resolve(spec: str = DEFAULT_SPEC, uv: str | None = None, environ=None) -> str | None:
    """這台 hook 要用的直譯器絕對路徑（POSIX 斜線）；回 None 代表照舊走 uv run。同一個程序內只找一次。"""
    environ = os.environ if environ is None else environ
    return _resolve_cached(spec, uv if uv is not None else uv_path(environ), str(environ.get(ENV) or "").strip())


def python_for(script: Path, environ=None) -> str | None:
    """這支 hook 腳本能直接跑時回傳直譯器路徑，否則 None（交給 uv run）。"""
    return resolve(spec_of(script), environ=environ) if stdlib_only(script) else None


def parse_version(text: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


@functools.lru_cache(maxsize=4)
def _claude_version(exe: str | None) -> tuple[int, ...] | None:
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(r.stdout) if r.returncode == 0 else None


def claude_exec_ok(exe: str | None = None, environ=None) -> bool:
    """這台的 Claude Code 支援 exec form（args）才用；查不到版本就當不支援，照舊走 uv run。"""
    environ = os.environ if environ is None else environ
    if str(environ.get(ENV) or "").strip().lower() in OFF:
        return False
    ver = _claude_version(exe or shutil.which("claude"))
    return ver is not None and ver >= CLAUDE_EXEC_MIN


def uv_command(uv: str, script: str) -> str:
    """POSIX / Git Bash 退回寫法：腳本不存在時短路回 exit 0（fail-open，不回 exit 2 擋下工具）。"""
    return f'[ ! -f "{script}" ] || "{uv}" run --quiet --script "{script}"'


def cmd_uv_command(uv: str, script: str) -> str:
    """Windows cmd /c 退回寫法：腳本不存在時安全降級回 exit 0（fail-open）。"""
    return f'if exist "{script}" call "{uv}" run --quiet --script "{script}"'


def direct_args(script: str) -> list[str]:
    """直接跑的直譯器參數：-S -P -c <啟動碼> <腳本>。"""
    return [*FLAGS, "-c", LAUNCH, script]


def claude_entry(py: str, script: str, timeout: int) -> dict:
    """Claude Code exec form：不經 shell，直接起直譯器。"""
    return {"type": "command", "command": py, "args": direct_args(script), "timeout": timeout}


def _ps(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def pwsh_command(py: str, uv: str, script: str) -> str:
    """Codex 在 Windows 用 `pwsh -NoProfile -Command` 跑：直譯器不在就退回 uv run（腳本不在則 fail-open）；最後把結束碼原樣傳出去。
    用 .NET 的 File.Exists 檢查，不用 Test-Path：Test-Path 會讓 pwsh 自動載入模組，每次多約 140 ms（hook_bench 實測）。"""
    flags = " ".join(FLAGS)
    return (f"if ([System.IO.File]::Exists({_ps(py)})) {{ & {_ps(py)} {flags} -c {_ps(LAUNCH)} {_ps(script)} }} "
            f"else {{ if ([System.IO.File]::Exists({_ps(script)})) {{ & {_ps(uv)} run --quiet --script {_ps(script)} }} }}; exit $LASTEXITCODE")


def pwsh_uv_command(uv: str, script: str) -> str:
    """Codex 在 Windows 沒有能直接跑的直譯器時的退回寫法（pwsh）：腳本不存在時回 exit 0（fail-open）。"""
    return (f"if (-not [System.IO.File]::Exists({_ps(script)})) {{ exit 0 }}; "
            f"& {_ps(uv)} run --quiet --script {_ps(script)}; exit $LASTEXITCODE")


def cmd_command(py: str, uv: str, script: str) -> str:
    """Antigravity 在 Windows 用 `cmd /c` 跑：開頭不是引號，cmd 不會剝掉頭尾雙引號；直譯器不在就退回 uv run（腳本不在則 fail-open）。"""
    flags = " ".join(FLAGS)
    return (f'if exist "{py}" (call "{py}" {flags} -c "{LAUNCH}" "{script}") '
            f'else (if exist "{script}" call "{uv}" run --quiet --script "{script}")')


def sh_command(py: str, uv: str, script: str) -> str:
    """macOS／Linux 的 sh：直譯器不在就退回 uv run（腳本不在則 fail-open）。"""
    flags = " ".join(FLAGS)
    q = shlex.quote
    return (f"if [ -x {q(py)} ]; then exec {q(py)} {flags} -c {q(LAUNCH)} {q(script)}; "
            f"elif [ -f {q(script)} ]; then exec {q(uv)} run --quiet --script {q(script)}; fi")


_PWSH_PY = re.compile(r"^if \(\[System\.IO\.File\]::Exists\('((?:[^']|'')+)'\)\)")
_CMD_PY = re.compile(r'^if exist "([^"]+)" \(call ')
_SH_PY_PREFIX = "if [ -x "


def direct_python(command: str) -> str | None:
    """從 hook 指令讀出寫進去的直譯器路徑（pwsh、cmd、sh 三種寫法）；舊的 uv run 寫法回 None。"""
    s = command.removeprefix("& ")
    if m := _PWSH_PY.match(s):
        return m[1].replace("''", "'")
    if m := _CMD_PY.match(s):
        return m[1]
    if s.startswith(_SH_PY_PREFIX):
        lex = shlex.shlex(s[len(_SH_PY_PREFIX):], posix=True, punctuation_chars=";")
        lex.whitespace_split = True
        lex.commenters = ""
        try:
            tok = lex.get_token()
            nxt = lex.get_token()
        except ValueError:
            return None
        return tok if tok and tok != "]" and nxt == "]" else None
    return None


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def installed_pythons(path: Path) -> set[str]:
    """一個 hook 設定檔（Claude／Antigravity 的 JSON、Codex 的 config.toml）裡 OmniKit hook 寫進去的直譯器路徑。
    Claude exec form 看 args 有沒有 engine/scripts 的 .py；pwsh、cmd、sh 寫法看 direct_python。讀不到回空集合。"""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        doc = tomllib.loads(text) if Path(path).suffix == ".toml" else json.loads(text)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return set()
    found = set()
    for d in _walk(doc):
        cmd = d.get("command")
        if not isinstance(cmd, str):
            continue
        args = d.get("args")
        if isinstance(args, list) and any(str(a).endswith(".py") and "engine/scripts/" in str(a) for a in args):
            found.add(cmd)
        elif py := direct_python(cmd):
            found.add(py)
    return found


def missing_pythons(paths) -> list[str]:
    """這些 hook 設定檔寫進去、但已經不存在的直譯器（被移除或升級掉）。"""
    gone = {py for p in paths for py in installed_pythons(p) if not Path(py).is_file()}
    return sorted(gone)


def selftest() -> int:
    fails = []

    def ok(label, cond):
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    here = Path(__file__).resolve().parent
    ok("hook 腳本都只用標準函式庫（dependencies = []）", all(stdlib_only(here / s) for s in (
        "session_nudge.py", "home_watch.py", "claim_check.py", "t3_watch.py", "harness_hooks.py", "done_check.py",
        "warroom_hook.py", "mem_hook.py", "mem_compact_hook.py", "anti_rot.py", "thread_triage.py")))
    ok("output_budget.py 只用標準函式庫（dependencies = []）", stdlib_only(here / "output_budget.py"))
    ok("有依賴的腳本（dispatch.py 用 pyyaml）不直接跑", not stdlib_only(here / "dispatch.py"))
    with tempfile.TemporaryDirectory() as t:
        noh = Path(t) / "x.py"
        noh.write_text("print(1)\n", encoding="utf-8")
        ok("沒有 PEP 723 標頭的腳本不直接跑", not stdlib_only(noh) and spec_of(noh) == DEFAULT_SPEC)
    me = verify(sys.executable)
    ok("verify：這支直譯器實跑通過，回傳存在的 POSIX 絕對路徑（虛擬環境換成基底）",
       bool(me) and "\\" not in me and Path(me).is_file())
    ok("verify：版本不夠、不存在、相對路徑、Store 別名都不收",
       verify(sys.executable, ">=99.0") is None and verify("C:/nope/python.exe") is None
       and verify("python") is None and verify("C:/Users/u/AppData/Local/Microsoft/WindowsApps/python.exe") is None)
    ok("verify：啟動失敗（rc!=0、印出看不懂的東西）不收",
       verify(sys.executable, runner=lambda *a, **k: subprocess.CompletedProcess(a, 1, "3.12", "")) is None
       and verify(sys.executable, runner=lambda *a, **k: subprocess.CompletedProcess(a, 0, "oops", "")) is None)
    with tempfile.TemporaryDirectory() as t:
        fake_venv = Path(t) / "venv" / "python.exe"
        fake_venv.parent.mkdir()
        fake_venv.write_bytes(b"")

        def venv_runner(cmd, **_):
            if cmd[0] == str(fake_venv):
                return subprocess.CompletedProcess(cmd, 0, f"3.12\n1\n{sys.executable}\n", "")
            return subprocess.CompletedProcess(cmd, 0, "3.12\n0\n\n", "")

        def self_base(cmd, **_):
            return subprocess.CompletedProcess(cmd, 0, f"3.12\n1\n{fake_venv}\n", "")
        ok("verify：找到的是虛擬環境（uv 快取環境）就改用基底直譯器；基底還是自己就不收",
           verify(str(fake_venv), runner=venv_runner) == Path(sys.executable).as_posix()
           and verify(str(fake_venv), runner=self_base) is None)
    ok("OMNIKIT_HOOK_PYTHON=uv 一律走 uv run；設成路徑就用那支（一樣實跑確認）",
       resolve(environ={ENV: "uv"}) is None and resolve(environ={ENV: sys.executable}) == me
       and resolve(environ={ENV: "C:/nope/python.exe"}) is None
       and not claude_exec_ok(sys.executable, environ={ENV: "off"}))
    ok("找不到 uv 就不直接跑", _resolve_cached(DEFAULT_SPEC, None, "") is None)
    ok("Claude 版本解析與門檻 2.1.139",
       parse_version("2.1.332 (Claude Code)") == (2, 1, 332) and parse_version("x") is None
       and (2, 1, 139) >= CLAUDE_EXEC_MIN > (2, 1, 138))
    py, uv, s = "C:/Py 3/python.exe", "C:/uv/uv.exe", "C:/O'K/engine/scripts/done_check.py"
    e = claude_entry(py, s, 15)
    ok("Claude exec form：command 是直譯器、args 是 -S -P -c 啟動碼與腳本；啟動碼不含引號", e == {"type": "command",
       "command": py, "args": ["-S", "-P", "-c", LAUNCH, s], "timeout": 15} and not set("'\"$%^&|<>") & set(LAUNCH))
    pc, cc, sc = pwsh_command(py, uv, s), cmd_command(py, uv, s), sh_command(py, uv, s)
    ok("pwsh／cmd／sh 指令都先檢查直譯器、退回 uv run，讀得回直譯器路徑",
       "File]::Exists(" in pc and "run --quiet --script" in pc and pc.endswith("exit $LASTEXITCODE")
       and cc.startswith('if exist "') and "run --quiet --script" in cc
       and sc.startswith("if [ -x ") and "run --quiet --script" in sc
       and direct_python(pc) == py and direct_python("& " + pc) == py and direct_python(cc) == py and direct_python(sc) == py
       and direct_python(uv_command(uv, s)) is None)
    with tempfile.TemporaryDirectory() as t:
        alive, gone = Path(sys.executable).as_posix(), Path(t, "gone", "python.exe").as_posix()
        sp = Path(t, "engine", "scripts", "harness_hooks.py").as_posix()
        cj = Path(t) / "hooks.json"
        cj.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            claude_entry(gone, sp, 10), {"type": "command", "command": uv_command(uv, sp)},
            {"type": "command", "command": "node", "args": ["x.js"]}]}]}}), encoding="utf-8")
        ag = Path(t) / "agy.json"
        ag.write_text(json.dumps({"omnikit-harness": {"Stop": [{"type": "command", "command": cmd_command(alive, uv, sp)}]}}),
                      encoding="utf-8")
        tm = Path(t) / "config.toml"
        tm.write_text('[[hooks.Stop]]\n\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = '
                      + json.dumps(pwsh_command(gone, uv, sp)) + "\n", encoding="utf-8")
        ok("installed_pythons：讀得出 Claude exec form、Antigravity cmd、Codex pwsh 寫進去的直譯器，別人的 hook 不算",
           installed_pythons(cj) == {gone} and installed_pythons(ag) == {alive} and installed_pythons(tm) == {gone}
           and installed_pythons(Path(t) / "nope.json") == set())
        ok("missing_pythons：只列已經不存在的直譯器（去重）", missing_pythons([cj, ag, tm, Path(t) / "nope.json"]) == [gone])
    print(f"\nhook_python selftest：{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv[1:]:
        return selftest()
    py = resolve()
    exe = shutil.which("claude")
    print(f"hook 直譯器：{py or '找不到合用的，照舊走 uv run'}")
    print(f"Claude exec form：{'可用' if claude_exec_ok(exe) else '不用（版本查不到或低於 2.1.139）'}"
          f"（claude {'.'.join(map(str, _claude_version(exe) or ())) or '沒找到'}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
