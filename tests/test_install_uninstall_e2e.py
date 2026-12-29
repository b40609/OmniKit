"""「安裝到移除」端到端測試：真的跑 install.ps1、uninstall.ps1 與 sync.py，全部關在暫存沙盒裡。

跑的是「這份工作目錄」複製出來的 repo（含還沒 commit 的修改），家目錄、AppData、暫存資料夾與 PATH 都換成沙盒的：
- PATH 只留系統資料夾、git 與沙盒裡的 bin（uv 連結、假的 npm），真的 claude／codex／agy／npm／gh 都叫不到。
- 下載：Invoke-WebRequest 換成讀沙盒裡的假 zip；沙盒 repo 的 gitleaks 指紋改成假 zip 的，SHA256 仍由 install.ps1 真的比對。
- 控制面板：uninstall.ps1 會跑 `cockpit.py stop`，沒有 server.json 時預設去找 3780 埠，會關掉這台真的在用的面板。
  所以移除前一律放好指到沒人聽的埠的 server.json，另外把 HTTP_PROXY 指到同一個死埠（兩層都擋住）。

沒涵蓋：真的 GitHub 下載、真的 npm 安裝、真的 claude／codex CLI 掛載薄 plugin 與 MCP（這裡走找不到 CLI 的備案）、
控制面板啟動與開始功能表捷徑、看門狗的工作排程、由 OmniKit 裝的 uv（移除時會清 uv 快取，沙盒的快取指到這台真的快取，不能測）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tomllib
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import homes
import sync

WINDOWS = os.name == "nt"
BLOCK_BEGIN = "<!-- omnikit:rules:begin -->"
SKIP_CHECKS = "@('git','github','npm','pypi','proxy','antivirus','policy')"
# 這些開頭的變數可能把沙盒裡的行程帶回真的設定資料夾、真的 repo 或正在跑的對話
LEAKY_ENV = ("OMNIKIT_", "CLAUDE", "ANTHROPIC_", "CODEX_", "GEMINI_", "T3", "GIT_", "NPM_", "PSMODULEPATH",
             "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "XDG_", "HOMEDRIVE", "HOMEPATH", "PYTHON", "VIRTUAL_ENV")
BASE_LIMIT = 110  # Windows 路徑上限 260：沙盒底下最長還會再長約 110 字元

# 使用者原本就有的東西：安裝要保留，移除後要一個位元組都不差
USER_FILES = {
    ".claude/CLAUDE.md": "# 我自己的 Claude 規則\n\n- 回答前先看測試\n",
    ".claude/settings.json": json.dumps(
        {
            "model": "sonnet",
            "permissions": {"allow": ["Bash(my-tool:*)"], "deny": ["Read(./private/**)"]},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo my-own-stop-hook"}]}]},
        },
        ensure_ascii=False, indent=2,
    ) + "\n",
    ".claude/skills/my-skill/SKILL.md": "---\nname: my-skill\ndescription: 使用者自己的 skill\n---\n",
    ".codex/AGENTS.md": "# 我自己的 Codex 規則\n",
    ".codex/config.toml": 'model = "gpt-example"\n\n[mcp_servers.my_server]\ncommand = "my-server"\nargs = ["--stdio"]\n',
    ".gemini/GEMINI.md": "# 我自己的 Gemini 規則\n",
    ".gemini/config/skills.json": json.dumps({"entries": [{"path": "C:/my/skills"}]}, indent=2) + "\n",
    "Documents/筆記 note.txt": "不能動\n",
}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(base: Path, skip: tuple[str, ...] = ()) -> dict[str, str]:
    """base 底下每個檔案的指紋；資料夾連結只記目標、不走進去。"""
    out: dict[str, str] = {}
    for folder, dirs, files in os.walk(base):
        here = Path(folder)
        for d in list(dirs):
            p = here / d
            rel = p.relative_to(base).as_posix()
            if sync.is_link(p):
                out[rel] = f"link:{sync.link_target(p)}"
                dirs.remove(d)
            elif rel in skip:
                dirs.remove(d)
        for f in files:
            p = here / f
            out[p.relative_to(base).as_posix()] = _digest(p)
    return out


class Sandbox:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.home = base / "使用者 home"
        self.repo = base / "repo"
        self.bin = base / "bin"
        self.tmp = base / "tmp"
        self.state = self.home / ".omnikit"
        self.outside = base / "outside"  # 沙盒裡、安裝範圍外：誤刪探測用
        for d in (self.home, self.repo, self.bin, self.tmp, self.outside):
            d.mkdir(parents=True)
        self._socket = socket.socket()  # 綁住但不 listen：連過去一定被拒絕，也不會被別的程式拿去用
        self._socket.bind(("127.0.0.1", 0))
        self.dead_port = self._socket.getsockname()[1]
        self._copy_repo()
        self._seed_user_files()
        self.env = self._environ()

    def close(self) -> None:
        self._socket.close()

    def _copy_repo(self) -> None:
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True,
        ).stdout.decode("utf-8")
        for rel in filter(None, listed.split("\0")):
            # 測試、文件與評測紀錄跟安裝無關，不複製（省時間，也避免路徑太長）
            if rel.startswith(("tests/", "docs/", "data/evals/")) or not (ROOT / rel).is_file():
                continue
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, dest)

    def commit_repo(self) -> None:
        git = [shutil.which("git", path=self.env["PATH"]), "-C", str(self.repo), "-c", "core.autocrlf=false", "-c", "core.longpaths=true",
               "-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "-c", "commit.gpgsign=false"]
        for args in (["init", "--quiet"], ["config", "core.autocrlf", "false"], ["add", "-A"],
                     ["commit", "--quiet", "--no-gpg-sign", "-m", "sandbox"], ["tag", "v0.0.1"]):
            subprocess.run([*git, *args], env=self.env, capture_output=True, check=True)

    def _seed_user_files(self) -> None:
        for rel, text in USER_FILES.items():
            _write(self.home / rel, text)
        # 使用者把別處的資料夾連進 skills，其中一個剛好跟 OmniKit 的 skill 同名：移除時不能順著連結刪到目標
        for name in ("linked-skill", "ambitious"):
            target = self.outside / name
            _write(target / "SKILL.md", f"---\nname: {name}\ndescription: 別處連過來的\n---\n")
            sync.make_dir_link(target, self.home / ".claude" / "skills" / name)
        _write(self.outside / "canary.txt", "範圍外的檔案\n")

    def _environ(self) -> dict[str, str]:
        env = homes.isolated_environ(self.home)
        for name in list(env):
            if name.upper().startswith(LEAKY_ENV) or name.upper() == "UV":
                del env[name]
        dead = f"http://127.0.0.1:{self.dead_port}"
        env.update(
            TEMP=str(self.tmp), TMP=str(self.tmp), TMPDIR=str(self.tmp), PYTHONUTF8="1",
            HTTP_PROXY=dead, OMNIKIT_NO_LAUNCH="1", OMNIKIT_NO_BROWSER="1", GIT_CONFIG_NOSYSTEM="1",
        )
        git = shutil.which("git")
        assert git, "這個測試需要 git"
        uv = shutil.which("uv")
        assert uv, "這個測試需要 uv"
        # Git for Windows 一般只有 Git\\cmd 在 PATH；直接用 mingw64\\bin 的 git 又沒有 usr\\bin 會當掉
        git_dir = next((p / "cmd" for p in Path(git).parents if (p / "cmd" / "git.exe").is_file()), Path(git).parent)
        path = [str(self.bin), str(git_dir)]
        if WINDOWS:
            root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
            path += [str(root / "System32"), str(root), str(root / "System32" / "WindowsPowerShell" / "v1.0")]
        else:
            path += ["/usr/bin", "/bin"]
        env.pop("Path", None)
        env["PATH"] = os.pathsep.join(path)
        # uv 常跟 claude 等工具放在同一個資料夾，所以單獨連結進來，不把整個資料夾放進 PATH
        dest = self.bin / Path(uv).name
        try:
            os.link(os.path.realpath(uv), dest)
        except OSError:
            shutil.copy2(os.path.realpath(uv), dest)
        return env

    def sync(self, *args: str) -> subprocess.CompletedProcess:
        return self.python("sync.py", *args)

    def python(self, script: str, *args: str) -> subprocess.CompletedProcess:
        # stdin 給空的管線：跟 agent 在背景跑一樣，不能互動
        return subprocess.run(
            [sys.executable, str(self.repo / "engine" / "scripts" / script), *args],
            env=self.env, cwd=self.base, input="", capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300, check=False,
        )

    # ---------- 只有 Windows：真的 install.ps1／uninstall.ps1 ----------

    def prepare_windows(self) -> None:
        self.npm_log, self.web_log = self.base / "npm.log", self.base / "web.log"
        npm_state, npm_installed = self.base / "npm-state.json", self.base / "npm-installed.json"
        spec = next(ln.strip() for ln in (self.repo / "data/mcp/packages.txt").read_text("utf-8").splitlines()
                    if ln.strip() and not ln.startswith("#"))
        self.npm_name, version = spec.rsplit("@", 1)
        self.npm_spec = spec
        npm_installed.write_text(json.dumps({"dependencies": {self.npm_name: {"version": version}}}), encoding="ascii")
        (self.bin / "npm.cmd").write_text(
            "@echo off\r\n"
            '>>"%OKE2E_NPM_LOG%" echo %*\r\n'
            'if "%1"=="ls" goto ls\r\n'
            'if "%1"=="install" copy /y "%OKE2E_NPM_INSTALLED%" "%OKE2E_NPM_STATE%" >nul\r\n'
            'if "%1"=="uninstall" del "%OKE2E_NPM_STATE%"\r\n'
            "exit /b 0\r\n"
            ":ls\r\n"
            'if exist "%OKE2E_NPM_STATE%" (type "%OKE2E_NPM_STATE%") else (echo {})\r\n'
            "exit /b 0\r\n", encoding="ascii", newline="")
        (self.bin / "gh.cmd").write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii", newline="")
        self.zip = self.base / "served.zip"
        self.env.update(OKE2E_NPM_LOG=str(self.npm_log), OKE2E_NPM_STATE=str(npm_state),
                        OKE2E_NPM_INSTALLED=str(npm_installed), OKE2E_ZIP=str(self.zip), OKE2E_WEB_LOG=str(self.web_log))
        # 假的 gitleaks：拿系統內建、有簽章的程式代替（現編的 exe 會被防毒擋）。版本對不上，所以重跑時會再「下載」一次
        install = self.repo / "engine" / "scripts" / "install.ps1"
        text = install.read_text(encoding="utf-8-sig")
        self.good_zip, self.tampered_zip = self.base / "good.zip", self.base / "tampered.zip"
        with zipfile.ZipFile(self.good_zip, "w") as z:
            z.write(Path(self.env.get("SystemRoot") or self.env["SYSTEMROOT"]) / "System32" / "expand.exe", "gitleaks.exe")
        self.tampered_zip.write_bytes(self.good_zip.read_bytes() + b"tampered")
        pinned = re.search(r"\$GitleaksSha256 = @\{.*?\}", text, re.DOTALL)[0]
        patched = re.sub(r"'[0-9a-f]{64}'", f"'{_digest(self.good_zip)}'", pinned)
        assert patched != pinned
        install.write_text(text.replace(pinned, patched), encoding="utf-8-sig", newline="")

    def powershell(self, command: str) -> subprocess.CompletedProcess:
        prelude = (
            "[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false); "
            "function global:Invoke-WebRequest { param($Uri, $OutFile, $Method, [switch]$UseBasicParsing, $TimeoutSec) "
            "  [IO.File]::AppendAllText($env:OKE2E_WEB_LOG, \"$Uri`n\"); "
            "  if (-not $OutFile) { throw 'sandbox: no network' }; Copy-Item -LiteralPath $env:OKE2E_ZIP $OutFile }; "
        )
        return subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
             f"{prelude} try {{ {command}; exit 0 }} catch {{ Write-Host \"THROWN: $_\"; exit 97 }}"],
            env=self.env, cwd=self.base, input="", capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, check=False,
        )

    def install(self, *, zip_file: Path) -> subprocess.CompletedProcess:
        shutil.copyfile(zip_file, self.zip)
        script = self.repo / "engine" / "scripts" / "install.ps1"
        return self.powershell(f"& '{script}' -SkipCheck {SKIP_CHECKS}")

    def uninstall(self, *flags: str) -> subprocess.CompletedProcess:
        # 接過 OmniKit 才會走到 cockpit.py stop；那時一定要先放好指到死埠的 server.json（見檔頭說明）
        if (self.state / "edition.json").is_file():
            _write(self.state / "cockpit" / "server.json",
                   json.dumps({"host": "127.0.0.1", "port": self.dead_port, "pid": 0}))
        script = self.repo / "engine" / "scripts" / "uninstall.ps1"
        return self.powershell(f"& '{script}' {' '.join(flags)}")


# ---------- 共用斷言 ----------

NOISE = ("AppData/Local/Microsoft/",)  # PowerShell 自己的快取
# 目前移除後會留下的：備份檔（使用者原本的設定、安裝紀錄）與護欄攔截紀錄；之後改成會清掉也算通過
KNOWN_LEFTOVERS = {".claude/settings.json.bak-omnikit", ".omnikit/install-record.json.bak-omnikit",
                   ".omnikit/harness/tripwire-hits.jsonl"}
# 重跑安裝時內容會變是正常的：套用時間、_assert_runnable 觸發的護欄紀錄
VOLATILE = {".omnikit/state/applied.json", ".omnikit/harness/tripwire-hits.jsonl"}
ADDED_LATER = "\n- 安裝之後才加的規則\n"
EDITED = ".gemini/GEMINI.md"


def _home_tree(box: Sandbox) -> dict[str, str]:
    tree = _tree(box.home, skip=(".omnikit/current",))
    return {k: v for k, v in tree.items() if not k.startswith(NOISE)}


def _lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _edit_after_install(box: Sandbox) -> None:
    path = box.home / EDITED
    path.write_bytes(path.read_bytes() + ADDED_LATER.encode("utf-8"))


def _assert_connected(box: Sandbox) -> None:
    """安裝後：規則、skills、MCP 與 hook 都接上，使用者原本的內容還在。"""
    skills_src = box.state / "current" / "engine" / "skills"
    assert (skills_src / "ok" / "SKILL.md").is_file()
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md"):
        text = (box.home / rel).read_text(encoding="utf-8")
        assert text.count(BLOCK_BEGIN) == 1, rel
        assert USER_FILES[rel].strip() in text, rel
    expected = {d.name for d in (box.repo / "engine" / "skills").iterdir() if (d / "SKILL.md").is_file()}
    for agent in (".claude", ".codex"):
        for name in expected - ({"ambitious"} if agent == ".claude" else set()):  # 使用者自己的同名連結不搶
            link = box.home / agent / "skills" / name
            assert sync.is_link(link) and sync.same_path(sync.link_target(link), skills_src / name), link
            assert (link / "SKILL.md").is_file(), link
    assert sync.same_path(sync.link_target(box.home / ".claude/skills/ambitious"), box.outside / "ambitious")

    settings = json.loads((box.home / ".claude/settings.json").read_text(encoding="utf-8"))
    assert settings["model"] == "sonnet"
    assert "Bash(my-tool:*)" in settings["permissions"]["allow"]
    assert {"Read(./private/**)", "Read(.env)"} <= set(settings["permissions"]["deny"])
    assert "my-own-stop-hook" in json.dumps(settings["hooks"]["Stop"])
    assert "harness_hooks.py" in json.dumps(settings["hooks"])
    codex = tomllib.loads((box.home / ".codex/config.toml").read_text(encoding="utf-8"))
    assert codex["model"] == "gpt-example"
    assert {"my_server", "chrome_devtools"} <= set(codex["mcp_servers"])
    entries = [e["path"] for e in json.loads((box.home / ".gemini/config/skills.json").read_text("utf-8"))["entries"]]
    assert "C:/my/skills" in entries and sync.agy_posix_skills_path(skills_src) in entries
    assert (box.home / ".gemini/config/plugins/omnikit/plugin.json").is_file()


def _assert_runnable(box: Sandbox) -> None:
    """接上的東西真的能跑：Codex 設定裡的護欄指令放行一般指令、擋下 --no-verify；omnikit-mem 啟動檔能執行。"""
    codex = tomllib.loads((box.home / ".codex/config.toml").read_text(encoding="utf-8"))
    command = next(h["command"] for g in codex["hooks"]["PreToolUse"] for h in g["hooks"] if "harness_hooks.py" in h["command"])
    shell = ["powershell", "-NoProfile", "-Command", command] if WINDOWS else ["sh", "-c", command]
    decisions = []
    for cmd in ("git status", "git commit --no-verify -m x"):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd},
                   "cwd": str(box.repo), "session_id": "e2e"}
        r = subprocess.run(shell, env=box.env, cwd=box.base, input=json.dumps(payload), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60, check=False)
        assert r.returncode == 0, r.stderr
        decisions.append("deny" if '"permissionDecision": "deny"' in r.stdout else "allow")
    assert decisions == ["allow", "deny"]
    shim = box.state / "bin" / ("omnikit-mem.cmd" if WINDOWS else "omnikit-mem")
    r = subprocess.run([str(shim), "--help"], env=box.env, cwd=box.base, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120, check=False)
    assert r.returncode == 0 and "omnikit-mem" in r.stdout, r.stderr


def _assert_restored(box: Sandbox, before: dict[str, str], after: dict[str, str], skip: frozenset[str] = frozenset()) -> None:
    """移除後：使用者的檔案回到安裝前（_edit_after_install 加的那行要留著），沒有多出計畫外的殘留。"""
    toml = ".codex/config.toml"  # 目前會多出空行，內容要一樣
    assert _lines(box.home / toml) == [ln for ln in USER_FILES[toml].splitlines() if ln.strip()]
    assert after.get(toml) == before[toml]
    assert (box.home / EDITED).read_text(encoding="utf-8") == USER_FILES[EDITED] + ADDED_LATER
    changed = {k for k, v in before.items() if after.get(k) != v} - {toml, EDITED} - skip
    assert changed == set(), f"移除後跟安裝前不一樣：{changed}"
    left = {k for k in after.keys() - before.keys() if not k.startswith(".omnikit/status/")}
    assert left <= KNOWN_LEFTOVERS | {EDITED + ".pre-omnikit"}, f"沒清乾淨：{left}"
    backup = box.home / ".claude/settings.json.bak-omnikit"
    assert not backup.exists() or backup.read_text(encoding="utf-8") == USER_FILES[".claude/settings.json"]


# ---------- 沙盒 ----------

def _rmtree(path: Path) -> None:
    def force(func, target, _exc):  # git 物件是唯讀的
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass  # 防毒或索引服務還鎖著：留給系統清暫存
    shutil.rmtree(path, onerror=force)


@pytest.fixture(scope="module")
def make_sandbox():
    boxes: list[Sandbox] = []

    def make() -> Sandbox:
        # 不用 tmp_path：Windows CI 的暫存資料夾故意很長，uninstall.ps1（PowerShell 5.1）刪不掉超過 260 字元的路徑
        base = Path(tempfile.mkdtemp(prefix="ok-iu-", dir=os.environ.get("RUNNER_TEMP") or None)).resolve()
        if WINDOWS and len(str(base)) > BASE_LIMIT and not os.environ.get("CI"):
            _rmtree(base)
            pytest.skip(f"暫存資料夾太長（{len(str(base))} 字元），請把 TEMP 換短一點")
        box = Sandbox(base)
        boxes.append(box)
        return box

    yield make
    for box in boxes:
        box.close()
        _rmtree(box.base)


def test_sandbox_cannot_reach_real_panel_or_agent_clis(make_sandbox):
    """沙盒自己的防護：叫不到真的 agent CLI；就算有面板在跑，沙盒裡的 cockpit.py stop 也連不到它。"""
    box = make_sandbox()
    for name in ("claude", "codex", "agy", "npm"):
        assert shutil.which(name, path=box.env["PATH"]) is None, name
    hits: list[str] = []

    class Panel(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b'{"service": "omnikit-cockpit"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    panel = HTTPServer(("127.0.0.1", 0), Panel)
    threading.Thread(target=panel.serve_forever, daemon=True).start()
    try:
        r = subprocess.run(
            [sys.executable, str(box.repo / "scripts" / "cockpit.py"), "--state-dir", str(box.state),
             "stop", "--port", str(panel.server_address[1])],
            env=box.env, cwd=box.base, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    finally:
        panel.shutdown()
        panel.server_close()
    assert r.returncode == 0, r.stderr
    assert hits == []


def test_sync_connect_twice_then_disconnect(make_sandbox):
    """跨平台：sync.py connect 兩次再移除（uninstall.ps1 叫的三支 Python 腳本，順序一樣）。"""
    box = make_sandbox()
    box.commit_repo()
    before, outside = _home_tree(box), _tree(box.outside)

    r = box.sync("connect", "--no-dev")
    assert r.returncode == 0, r.stdout + r.stderr
    _assert_connected(box)
    _assert_runnable(box)
    first = _home_tree(box)

    r = box.sync("connect", "--no-dev")
    assert r.returncode == 0, r.stdout + r.stderr
    second = _home_tree(box)
    assert {k for k in first.keys() | second.keys() if first.get(k) != second.get(k)} <= VOLATILE

    _edit_after_install(box)
    for script, arg in (("sync.py", "disconnect"), ("claude_allow.py", "--uninstall"), ("codex_hooks.py", "--uninstall")):
        r = box.python(script, arg)
        assert r.returncode == 0, r.stdout + r.stderr
    after = {k: v for k, v in _home_tree(box).items() if not k.startswith(".omnikit/")}  # 狀態資料夾由 uninstall.ps1 清
    # ~/.claude/CLAUDE.md 的區塊由 uninstall.ps1 自己拿掉，這三支腳本不碰；區塊以外要跟原本一樣
    claude_md = ".claude/CLAUDE.md"
    _assert_restored(box, before, after, skip=frozenset({claude_md}))
    text = (box.home / claude_md).read_text(encoding="utf-8")
    assert re.sub(r"(?s)<!-- omnikit:rules:begin -->.*?<!-- omnikit:rules:end -->\n?", "", text).strip() == USER_FILES[claude_md].strip()
    assert _tree(box.outside) == outside
    assert (box.repo / "engine/skills/ok/SKILL.md").is_file()


# ---------- Windows：install.ps1 → uninstall.ps1 整條走一次，下面每個測試看其中一段 ----------

windows_only = pytest.mark.skipif(not WINDOWS, reason="install.ps1 與 uninstall.ps1 只支援 Windows")


def _ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("original", [
    b"{}", b'{"entries":[]}', b'{"inherits":false}', b"", b"  \r\n",
    json.dumps({"entries": [{"path": "C:/個人 skills"}]}).encode(),
])
def test_preserve_gemini_skills_file(make_sandbox, original):
    box = make_sandbox()
    path = box.home / ".gemini/config/skills.json"
    path.write_bytes(original)
    _ok(box.sync("connect", "--dev", "--agents", "antigravity"))
    _ok(box.sync("disconnect"))
    assert path.is_file() and path.read_bytes() == original


def test_disconnect_keeps_later_edits(make_sandbox):
    box = make_sandbox()
    claude = box.home / ".claude/settings.json"
    gemini = box.home / ".gemini/config/skills.json"
    codex = box.home / ".codex/config.toml"
    _ok(box.sync("connect", "--dev"))
    for path, old, new in ((claude, b"sonnet", b"example"), (gemini, b"C:/my/skills", b"C:/my /skills"),
                           (codex, b"gpt-example", b"gpt- example")):
        path.write_bytes(path.read_bytes().replace(old, new))
    _ok(box.sync("disconnect"))
    _ok(box.python("claude_allow.py", "--uninstall"))
    assert json.loads(claude.read_bytes())["model"] == "example"
    assert json.loads(gemini.read_bytes())["entries"] == [{"path": "C:/my /skills"}]
    assert tomllib.loads(codex.read_text("utf-8"))["model"] == "gpt- example"


def test_disconnect_cleans_both_codex_homes_and_preserves_empty_files(make_sandbox):
    box = make_sandbox()
    extra = box.home / "另一個 Codex"
    box.env["CODEX_HOME"] = str(extra)
    originals = {
        box.home / ".claude/settings.json": "{}",
        box.home / ".codex/config.toml": "",
        extra / "config.toml": '# 個人設定\r\nmodel = "extra"\r\n\r\n[features]\r\nexample = true',
    }
    for path, content in originals.items():
        _write(path, content)
    _ok(box.sync("connect", "--dev"))
    for d in (box.home / ".codex", extra):
        assert b"harness_hooks.py" in (d / "config.toml").read_bytes()
    _ok(box.sync("disconnect"))
    _ok(box.python("claude_allow.py", "--uninstall"))
    for path, content in originals.items():
        assert path.read_bytes() == content.encode()


def test_skipped_invalid_codex_does_not_block_removal(make_sandbox):
    box = make_sandbox()
    extra = box.home / "設定有誤 Codex"
    box.env["CODEX_HOME"] = str(extra)
    path = extra / "config.toml"
    _write(path, "invalid = [")
    _ok(box.sync("connect", "--dev"))
    _ok(box.sync("disconnect"))
    assert path.read_bytes() == b"invalid = ["
    assert b"harness_hooks.py" not in (box.home / ".codex/config.toml").read_bytes()


@windows_only
def test_update_sync_and_restore_custom_formats(make_sandbox):
    """切到有實質變更的第二個 tag，預設與另指定的 Codex 都必須能完整移除。"""
    box = make_sandbox()
    box.prepare_windows()
    box.commit_repo()
    extra = box.home / "另一個 Codex"
    box.env["CODEX_HOME"] = str(extra)
    originals = {
        box.home / ".claude/settings.json": b'\xef\xbb\xbf{"model":"sonnet"}\r\n',
        box.home / ".gemini/config/skills.json": b'{"entries":[{"path":"C:/my/skills"}]}',
        box.home / ".codex/config.toml": b'# custom\r\nmodel = "example"',
        extra / "config.toml": b'model = "extra"\n',
    }
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md"):
        originals[box.home / rel] = "# 個人規則\r\n下一行".encode("utf-8-sig")
    for path, raw in originals.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    _ok(box.install(zip_file=box.good_zip))
    for d in (box.home / ".codex", extra):
        assert b"harness_hooks.py" in (d / "config.toml").read_bytes()
    marker = "更新測試 v0.0.2"
    profile = box.repo / "data/profiles/default/AGENTS.md"
    with profile.open("ab") as stream:
        stream.write(f"\n{marker}\n".encode())
    for args in (["add", "data/profiles/default/AGENTS.md"], ["commit", "-qm", "update"], ["tag", "v0.0.2"]):
        subprocess.run(["git", "-C", str(box.repo), "-c", "user.name=e2e", "-c", "user.email=e2e@example.com",
                        *args], env=box.env, check=True, capture_output=True)
    script = box.repo / "engine/scripts/install.ps1"
    _ok(box.powershell(f"& '{script}' -Tag v0.0.2 -SkipCheck {SKIP_CHECKS}"))
    assert marker in (box.state / "current/data/profiles/default/AGENTS.md").read_text("utf-8")
    for _ in range(2):
        _ok(box.sync("sync"))
    for rel in (".codex/AGENTS.md", ".gemini/GEMINI.md"):
        assert (box.home / rel).read_text("utf-8").count(marker) == 1
    _ok(box.uninstall("-Yes"))
    _ok(box.uninstall("-Yes"))
    changed = [str(p.relative_to(box.home)) for p, raw in originals.items() if not p.is_file() or p.read_bytes() != raw]
    assert not changed, changed


@windows_only
def test_uninstall_after_partial_connect(make_sandbox):
    box = make_sandbox()
    box.prepare_windows()
    box.commit_repo()
    _write(box.home / ".gemini/GEMINI.md", "太長" * 5000)
    before = _home_tree(box)
    result = box.install(zip_file=box.good_zip)
    assert result.returncode != 0 and "24,000" in result.stdout + result.stderr, result.stdout + result.stderr
    assert BLOCK_BEGIN in (box.home / ".claude/CLAUDE.md").read_text("utf-8")
    _ok(box.uninstall("-Yes"))
    after = _home_tree(box)
    assert {k: after.get(k) for k in before} == before


@windows_only
@pytest.mark.parametrize("missing", [".claude", ".codex", ".gemini"])
def test_missing_agent_stays_absent(make_sandbox, monkeypatch, missing):
    def seed(box):
        for rel, content in USER_FILES.items():
            if not rel.startswith(missing + "/"):
                _write(box.home / rel, content)

    monkeypatch.setattr(Sandbox, "_seed_user_files", seed)
    box = make_sandbox()
    box.prepare_windows()
    box.commit_repo()
    _ok(box.install(zip_file=box.good_zip))
    assert not (box.home / missing).exists()
    _ok(box.sync("sync"))
    assert not (box.home / missing).exists()
    _ok(box.uninstall("-Yes"))
    assert not (box.home / missing).exists()


def _configs(box: Sandbox) -> dict[str, dict]:
    consent = box.state / "consent.json"
    return {
        ".claude/settings.json": json.loads((box.home / ".claude/settings.json").read_text(encoding="utf-8")),
        ".codex/config.toml": tomllib.loads((box.home / ".codex/config.toml").read_text(encoding="utf-8")),
        ".omnikit/install-record.json": json.loads((box.state / "install-record.json").read_text(encoding="utf-8")),
        "consent": json.loads(consent.read_text(encoding="utf-8")) if consent.is_file() else {},  # 沒人回答過就沒有這個檔
    }


def _without_approval(configs: dict[str, dict]) -> dict[str, dict]:
    """拿掉免問核准寫進各設定檔的欄位（它自己有一個測試）。"""
    doc = json.loads(json.dumps(configs))
    allow = doc[".claude/settings.json"]["permissions"]["allow"]
    doc[".claude/settings.json"]["permissions"]["allow"] = [r for r in allow if r != "mcp__chrome_devtools"]
    doc[".codex/config.toml"]["mcp_servers"]["chrome_devtools"].pop("default_tools_approval_mode", None)
    doc[".omnikit/install-record.json"].pop("claude_allow", None)
    return doc


@pytest.fixture(scope="module")
def journey(make_sandbox):
    box = make_sandbox()
    box.prepare_windows()
    box.commit_repo()
    log: dict[str, subprocess.CompletedProcess] = {}
    trees = {"before": _home_tree(box)}
    checks: dict[str, str] = {}

    def step(name: str, result: subprocess.CompletedProcess) -> None:
        log[name], trees[name] = result, _home_tree(box)

    outside = _tree(box.outside)
    repo_before = _tree(box.repo / "engine")
    step("uninstall_never_installed", box.uninstall("-Yes"))
    step("install_tampered", box.install(zip_file=box.tampered_zip))
    step("uninstall_partial", box.uninstall("-Yes"))
    step("install", box.install(zip_file=box.good_zip))
    configs = {"install": _configs(box)}
    for name, check in (("connected", _assert_connected), ("runnable", _assert_runnable)):
        try:
            check(box)
            checks[name] = ""
        except Exception as exc:  # noqa: BLE001  記下來由對應的測試回報，後面的移除照樣要跑
            checks[name] = f"{type(exc).__name__}: {exc}"
    step("reinstall", box.install(zip_file=box.good_zip))
    configs["reinstall"] = _configs(box)
    step("uninstall_unconfirmed", box.uninstall())
    _edit_after_install(box)
    step("uninstall", box.uninstall("-Yes"))
    step("uninstall_again", box.uninstall("-Yes"))
    return {"box": box, "log": log, "trees": trees, "checks": checks, "outside": outside, "repo": repo_before,
            "configs": configs}


def _output(journey: dict, name: str) -> str:
    r = journey["log"][name]
    return r.stdout + r.stderr


@windows_only
def test_uninstall_on_clean_machine_is_a_noop(journey):
    assert "沒有接在這台電腦上" in _output(journey, "uninstall_never_installed")
    assert journey["trees"]["uninstall_never_installed"] == journey["trees"]["before"]


@windows_only
def test_tampered_download_stops_install_before_touching_agents(journey):
    """下載內容跟寫死的 SHA256 不符：中斷，agent 設定一個位元組都沒動；這種半套狀態也移除得乾淨。"""
    out = _output(journey, "install_tampered")
    assert journey["log"]["install_tampered"].returncode == 97 and "SHA256 不符" in out, out
    before, partial = journey["trees"]["before"], journey["trees"]["install_tampered"]
    assert {k for k in partial if partial[k] != before.get(k)} == {".omnikit/edition.json"}
    assert before.keys() <= partial.keys()
    assert journey["log"]["uninstall_partial"].returncode == 0, _output(journey, "uninstall_partial")
    assert journey["trees"]["uninstall_partial"] == before


@windows_only
def test_install_connects_agents_and_records_what_it_added(journey):
    out = _output(journey, "install")
    assert journey["log"]["install"].returncode == 0 and "OmniKit 已接上 Claude Code、Codex、Antigravity" in out, out
    assert journey["checks"]["connected"] == ""
    tree = journey["trees"]["install"]
    for rel in (".omnikit/config.json", ".omnikit/kit.yaml", ".omnikit/install-record.json", ".omnikit/status/.git/HEAD",
                "AppData/Local/Programs/gitleaks/gitleaks.exe"):
        assert rel in tree, rel


@windows_only
def test_installed_guardrail_and_command_actually_run(journey):
    assert journey["checks"]["runnable"] == ""


@windows_only
def test_reinstall_is_idempotent(journey):
    out = _output(journey, "reinstall")
    assert journey["log"]["reinstall"].returncode == 0 and "OmniKit 已接上" in out, out
    first, second = journey["trees"]["install"], journey["trees"]["reinstall"]
    configs = journey["configs"]
    assert {k for k in first.keys() | second.keys() if first.get(k) != second.get(k)} <= VOLATILE | configs["install"].keys()
    assert _without_approval(configs["reinstall"]) == _without_approval(configs["install"])
    assert configs["reinstall"] == configs["install"]


@windows_only
def test_unattended_install_never_grants_auto_approval(journey):
    """docs/install.md：免問核准預設否，本人同意才寫入。全程沒有人回答過，就不該有任何同意紀錄。"""
    granted = [t for t, v in (journey["configs"]["install"]["consent"].get("auto_approve") or {}).items() if v["granted"]]
    assert granted == []
    assert "mcp__chrome_devtools" not in journey["configs"]["reinstall"][".claude/settings.json"]["permissions"]["allow"]
    codex = journey["configs"]["reinstall"][".codex/config.toml"]["mcp_servers"]["chrome_devtools"]
    assert "default_tools_approval_mode" not in codex


@windows_only
def test_uninstall_refuses_without_confirmation(journey):
    out = _output(journey, "uninstall_unconfirmed")
    assert journey["log"]["uninstall_unconfirmed"].returncode == 97 and "加上 -Yes" in out, out
    extra = {".omnikit/cockpit/server.json"}  # 測試自己放的（見 Sandbox.uninstall）
    before, after = journey["trees"]["reinstall"], journey["trees"]["uninstall_unconfirmed"]
    assert {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)} <= extra


@windows_only
def test_uninstall_restores_user_files_and_leaves_nothing_else(journey):
    box = journey["box"]
    out = _output(journey, "uninstall")
    assert journey["log"]["uninstall"].returncode == 0 and "OmniKit 已從這台電腦移除" in out, out
    _assert_restored(box, journey["trees"]["before"], journey["trees"]["uninstall"])
    assert not (box.state / "current").exists()
    # npm 只動過 packages.txt 的那一個：第一次裝、重跑不重裝、移除一次
    calls = [ln for ln in box.npm_log.read_text(encoding="utf-8").splitlines() if not ln.startswith("ls ")]
    assert [c.strip() for c in calls] == [f"install -g {box.npm_spec}", f"uninstall -g {box.npm_name}"]
    assert journey["trees"]["uninstall_again"] == journey["trees"]["uninstall"]
    assert "沒有接在這台電腦上" in _output(journey, "uninstall_again")


@windows_only
def test_uninstall_does_not_reach_outside_its_scope(journey):
    """範圍外的檔案、使用者連進來的資料夾、repo 本身都完好（沒有順著資料夾連結刪進去）。"""
    box = journey["box"]
    assert _tree(box.outside) == journey["outside"]
    now = {k: v for k, v in _tree(box.repo / "engine").items() if "__pycache__" not in k}
    assert now == {k: v for k, v in journey["repo"].items() if "__pycache__" not in k}

@windows_only
@pytest.mark.parametrize("agent", ["claude", "codex", "gemini"])
def test_single_agent_custom_home(make_sandbox, monkeypatch, agent):
    monkeypatch.setattr(Sandbox, "_seed_user_files", lambda self: None)
    box = make_sandbox()
    box.prepare_windows()
    box.commit_repo()
    directory = box.home / (".gemini" if agent == "gemini" else "自訂 " + agent)
    if agent != "gemini":
        box.env["CLAUDE_CONFIG_DIR" if agent == "claude" else "CODEX_HOME"] = str(directory)
    for rel, content in USER_FILES.items():
        if rel.startswith("." + agent + "/"):
            _write(directory / rel.split("/", 1)[1], content)
    before = _tree(directory)
    _ok(box.install(zip_file=box.good_zip))
    assert before != _tree(directory)
    for other in {"claude", "codex", "gemini"} - {agent}:
        assert not (box.home / ("." + other)).exists()
    box.env.pop("CLAUDE_CONFIG_DIR", None)
    box.env.pop("CODEX_HOME", None)
    _ok(box.uninstall("-Yes"))
    assert before == _tree(directory)
