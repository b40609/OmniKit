"""PR #132 附記之 5 個安裝／移除已知問題的回歸測試（全隔離沙盒）。

1. cockpit.py stop 缺少 server.json（或遇到別份 state_dir 的面板）不得誤關別份安裝的面板。
2. Windows stdin 接 NUL（DEVNULL）或遇到 EOFError 時，sync.py approvals --ask 不得中斷或誤記拒絕。
3. Windows install.ps1 的 Install-Gitleaks 遇到既有 gitleaks.exe 無法執行（如防毒 Access is denied）不得中斷安裝。
4. 使用者有同名自裝 skill 連結或實體目錄時，sync --check 不得永遠失敗。
5. 移除後不殘留 install-record.json.bak-omnikit、harness/tripwire-hits.jsonl，且 .codex/config.toml 不多出空行
   （.claude/settings.json.bak-omnikit 屬使用者安裝前備份，交由維護者拍板前維持保留）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine.cockpit import server as cockpit_server
from scripts import cockpit

sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import claude_allow
import codex_hooks
import edition
import homes
import sync

WINDOWS = os.name == "nt"


# ---------- 問題 1：cockpit stop 不誤關別份安裝的面板 ----------


def _start_test_cockpit(state_dir: Path, home_dir: Path):
    app = cockpit_server.CockpitApp(
        state_dir=state_dir,
        home_dir=home_dir,
        default_repo_root=None,
        t3_runner=lambda _p: [],
        cache_ttl=0,
        token="test-token-isolation",
    )
    httpd = cockpit_server.create_server("127.0.0.1", 0, app=app)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return app, httpd, port


def test_cockpit_stop_without_server_json_does_not_stop_foreign_panel(tmp_path: Path):
    """缺少 server.json 且未指定 --port 時，stop_running_server 不得退回預設埠關掉別份安裝的面板。"""
    other_state = tmp_path / "other-state"
    mine_state = tmp_path / "mine-state"
    fake_home = tmp_path / "home"
    for d in (other_state, mine_state, fake_home):
        d.mkdir(parents=True)

    app, httpd, port = _start_test_cockpit(other_state, fake_home)
    try:
        cockpit.write_server_info(other_state, host="127.0.0.1", port=port, app=app)
        alive_before, hdoc = cockpit.probe_cockpit_health("127.0.0.1", port)
        assert alive_before is True
        assert hdoc.get("state_id") == cockpit_server.state_dir_id(other_state)

        # mine_state 沒有 server.json，default_port 剛好是別人的面板埠（模擬 3780）
        res = cockpit.stop_running_server(mine_state, default_host="127.0.0.1", default_port=port)
        assert res["ok"] is True
        assert res["stopped"] is False
        alive_after, _ = cockpit.probe_cockpit_health("127.0.0.1", port)
        assert alive_after is True, "缺少 server.json 時不應關掉別份安裝的面板"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_cockpit_stop_refuses_foreign_state_id_even_with_stale_info_or_explicit_port(tmp_path: Path):
    """即使有過期 server.json 或指定 explicit_port，若目標面板屬於別份 state_dir，不得誤關。"""
    other_state = tmp_path / "other-state"
    mine_state = tmp_path / "mine-state"
    fake_home = tmp_path / "home"
    for d in (other_state, mine_state, fake_home):
        d.mkdir(parents=True)

    app, httpd, port = _start_test_cockpit(other_state, fake_home)
    try:
        cockpit.write_server_info(other_state, host="127.0.0.1", port=port, app=app)
        # 模擬 mine_state 殘留過期的 server.json 指到同一個 port
        stale_path = cockpit.server_info_path(mine_state)
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "pid": 0, "instance": "stale-mine"}),
            encoding="utf-8",
        )

        res_stale = cockpit.stop_running_server(mine_state)
        assert res_stale["ok"] is True and res_stale["stopped"] is False
        assert res_stale.get("skipped_foreign") is True
        assert not stale_path.exists(), "應清掉自己過期的 server.json"
        assert cockpit.probe_cockpit_health("127.0.0.1", port)[0] is True

        # 明確指定 --port 也不得關掉別份 state_dir 的面板
        res_explicit = cockpit.stop_running_server(mine_state, explicit_port=port)
        assert res_explicit["ok"] is True and res_explicit["stopped"] is False
        assert res_explicit.get("skipped_foreign") is True
        assert cockpit.probe_cockpit_health("127.0.0.1", port)[0] is True

        # 自己的 state_dir 可以正常關閉自己的面板
        res_own = cockpit.stop_running_server(other_state)
        assert res_own["ok"] is True and res_own["stopped"] is True
        assert cockpit.probe_cockpit_health("127.0.0.1", port)[0] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------- 問題 2：stdin 接 NUL / EOFError 時 approvals --ask 不中斷 ----------


def test_approvals_ask_with_devnull_stdin_never_raises_eof(tmp_path: Path):
    """Windows 下 stdin=DEVNULL（NUL 裝置）會讓 isatty() 回 True；approvals --ask 不得丟出 EOFError 或誤記拒絕。"""
    home = tmp_path / "home"
    state = home / ".omnikit"
    home.mkdir(parents=True)
    env = homes.isolated_environ(home)
    env["OMNIKIT_STATE_DIR"] = str(state)
    env["PYTHONUTF8"] = "1"

    r = subprocess.run(
        [sys.executable, str(ROOT / "engine" / "scripts" / "sync.py"), "approvals", "--ask"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "EOFError" not in (r.stdout + r.stderr)
    assert "略過免問核准詢問" in r.stdout
    assert edition.decided(state, "chrome_devtools") is None


def test_approvals_cmd_catches_eof_without_recording_false(tmp_path: Path):
    """即使互動中讀到 EOF，approvals_cmd 也不得崩潰或把未決工具誤記為 False。"""
    home = tmp_path / "home"
    state = home / ".omnikit"
    home.mkdir(parents=True)
    env = sync.Env(home=home, repo=ROOT, state=state, environ={})

    def _raise_eof(_tool: str) -> bool:
        raise EOFError("simulated EOF")

    lines = sync.approvals_cmd(env, ask_fn=_raise_eof)
    assert edition.decided(state, "chrome_devtools") is None
    assert any("略過免問核准詢問" in ln for ln in lines)


# ---------- 問題 3：gitleaks.exe 無法執行（防毒 Access is denied）時不中斷 ----------


@pytest.mark.skipif(not WINDOWS, reason="install.ps1 只支援 Windows")
def test_install_gitleaks_survives_blocked_existing_binary(tmp_path: Path):
    """既有 gitleaks.exe 啟動被拒絕／損毀時，Install-Gitleaks 應接住例外並改走重裝（或無法覆寫時降級警告），不中斷安裝。"""
    import hashlib
    import re
    import zipfile

    repo = tmp_path / "repo"
    (repo / "engine" / "scripts").mkdir(parents=True)
    for name in ("install.ps1", "uv-run.ps1"):
        shutil.copyfile(ROOT / "engine" / "scripts" / name, repo / "engine" / "scripts" / name)

    good_zip = tmp_path / "good.zip"
    expand_exe = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "expand.exe"
    with zipfile.ZipFile(good_zip, "w") as z:
        z.write(expand_exe, "gitleaks.exe")
    zip_sha = hashlib.sha256(good_zip.read_bytes()).hexdigest()

    inst_path = repo / "engine" / "scripts" / "install.ps1"
    text = inst_path.read_text(encoding="utf-8-sig")
    pinned = re.search(r"\$GitleaksSha256 = @\{.*?\}", text, re.DOTALL)[0]
    patched = re.sub(r"'[0-9a-f]{64}'", f"'{zip_sha}'", pinned)
    lib_text = text.replace(pinned, patched)
    cut = lib_text.index("if ($SelfTest)")
    lib_path = repo / "engine" / "scripts" / "install_lib.ps1"
    lib_path.write_text(lib_text[:cut], encoding="utf-8-sig", newline="")

    local_app = tmp_path / "local"
    gitleaks_exe = local_app / "Programs" / "gitleaks" / "gitleaks.exe"
    gitleaks_exe.parent.mkdir(parents=True)
    # 寫入無效 PE 執行檔（Windows 直接呼叫 & $GitleaksExe 會丟 ApplicationFailedException / Win32Exception）
    gitleaks_exe.write_bytes(b"blocked-or-corrupt-binary")

    state_dir = tmp_path / "state"
    env = {k: v for k, v in homes.isolated_environ(tmp_path / "home").items() if k.upper() != "PSMODULEPATH"}
    env.update(
        LOCALAPPDATA=str(local_app),
        OMNIKIT_STATE_DIR=str(state_dir),
        TEMP=str(tmp_path / "tmp"),
        TMP=str(tmp_path / "tmp"),
        TEST_ZIP=str(good_zip),
    )
    (tmp_path / "tmp").mkdir()

    ps_script = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
function global:Invoke-WebRequest {{ param($Uri, $OutFile, [switch]$UseBasicParsing) Copy-Item -LiteralPath $env:TEST_ZIP $OutFile }}
. '{lib_path}'
Install-Gitleaks
if ((Get-Item -LiteralPath $GitleaksExe).Length -le 64) {{ throw 'gitleaks was not reinstalled' }}
Write-Output 'REINSTALL_OK'
"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert r.returncode == 0 and "REINSTALL_OK" in r.stdout, r.stdout + r.stderr


# ---------- 問題 4：同名自裝 skill 連結／目錄不讓 sync --check 永敗 ----------


def test_sync_check_passes_with_user_same_name_skill_link_and_dir(tmp_path: Path):
    """使用者有同名自裝 skill 連結或實體目錄時，sync 後立即 sync --check 必須回傳 0 且保留使用者自裝項。"""
    home = tmp_path / "home"
    state = home / ".omnikit"
    outside = tmp_path / "outside"
    (home / ".claude" / "skills").mkdir(parents=True)
    (home / ".codex" / "skills").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("# user\n", encoding="utf-8")
    (home / ".codex" / "AGENTS.md").write_text("# user\n", encoding="utf-8")

    # 1) 同名自裝連結（ambitious）
    user_link_target = outside / "ambitious"
    user_link_target.mkdir(parents=True)
    (user_link_target / "SKILL.md").write_text("---\nname: ambitious\ndescription: user\n---\n", encoding="utf-8")
    sync.make_dir_link(user_link_target, home / ".claude" / "skills" / "ambitious")

    # 2) 同名自裝實體目錄（ok，無 .omnikit.json 標記）
    user_dir = home / ".codex" / "skills" / "ok"
    user_dir.mkdir(parents=True)
    (user_dir / "SKILL.md").write_text("---\nname: ok\ndescription: user dir\n---\n", encoding="utf-8")

    env = sync.Env(home=home, repo=ROOT, state=state, which=lambda _n: None, environ={})
    rc_sync, _ = sync.run_sync(
        env,
        do_rules=False,
        do_skills=True,
        do_mcp=False,
        do_user_plugins=False,
        agents_override=["claude-code", "codex"],
        dev=True,
    )
    assert rc_sync == 0
    assert sync.same_path(sync.link_target(home / ".claude" / "skills" / "ambitious"), user_link_target)
    assert user_dir.is_dir() and not sync.is_link(user_dir)

    rc_check, check_lines = sync.run_sync(
        env,
        do_rules=False,
        do_skills=True,
        do_mcp=False,
        do_user_plugins=False,
        agents_override=["claude-code", "codex"],
        dev=True,
        check_only=True,
    )
    assert rc_check == 0, f"同名自裝 skill 不應造成 sync --check 失敗：{check_lines}"
    assert any("略過非 OmniKit" in ln for ln in check_lines)

    # 反驗證（防假綠燈）：刪掉一個受管 skill 連結後，sync --check 必須回傳 1
    sync.remove_dir_link(home / ".claude" / "skills" / "ok")
    rc_missing, missing_lines = sync.run_sync(
        env,
        do_rules=False,
        do_skills=True,
        do_mcp=False,
        do_user_plugins=False,
        agents_override=["claude-code", "codex"],
        dev=True,
        check_only=True,
    )
    assert rc_missing == 1, f"缺少受管 skill 時 sync --check 應回 1：{missing_lines}"


# ---------- 問題 5：config.toml 空行與 install-record.json.bak-omnikit ----------


def test_codex_config_toml_roundtrip_leaves_no_extra_blank_lines():
    """model_verbosity 與 MCP 區塊加入再移除，連續兩輪不得累積空行。"""
    orig = (
        'model = "gpt-example"\n\n'
        "[mcp_servers.my_server]\n"
        'command = "my-server"\n'
        'args = ["--stdio"]\n'
    )
    cur = orig
    for _ in range(2):
        added = sync.set_codex_top_level_key_toml(cur, "model_verbosity", "low")
        removed = sync.set_codex_top_level_key_toml(added, "model_verbosity", None)
        assert removed == orig, f"移除頂層鍵後與原檔不符：\n{removed!r}\n!=\n{orig!r}"
        cur = removed

    # 舊版已多塞空行的檔案移除時也應收乾淨
    legacy = (
        'model = "gpt-example"\n\n'
        'model_verbosity = "low"\n\n'
        "[mcp_servers.my_server]\n"
        'command = "my-server"\n'
    )
    cleaned_legacy = sync.set_codex_top_level_key_toml(legacy, "model_verbosity", None)
    assert cleaned_legacy == (
        'model = "gpt-example"\n\n'
        "[mcp_servers.my_server]\n"
        'command = "my-server"\n'
    )


def test_install_record_never_creates_bak_omnikit_while_user_settings_still_does(tmp_path: Path):
    """claude_allow／codex_hooks／sync 更新內部 install-record.json 時不應產生 install-record.json.bak-omnikit。"""
    home = tmp_path / "home"
    state = home / ".omnikit"
    settings = home / ".claude" / "settings.json"
    codex_cfg = home / ".codex" / "config.toml"
    record = state / "install-record.json"

    settings.parent.mkdir(parents=True)
    codex_cfg.parent.mkdir(parents=True)
    state.mkdir(parents=True)
    settings.write_text('{"model": "sonnet"}\n', encoding="utf-8")
    codex_cfg.write_text('model = "gpt-example"\n', encoding="utf-8")
    record.write_text('{"paths": []}\n', encoding="utf-8")

    claude_allow.apply(settings, record, state, ROOT, lambda _r: "")
    sync.sync_codex_model_verbosity([home / ".codex"], record, "low")
    import argparse
    codex_hooks.apply(argparse.Namespace(config=codex_cfg, record=record, uninstall=False, include_delegation=False))

    assert (settings.parent / "settings.json.bak-omnikit").is_file(), "使用者 settings.json 備份應保留"
    assert not (state / "install-record.json.bak-omnikit").exists(), "內部 install-record.json 不應產生 .bak-omnikit"


def test_codex_mcp_block_strip_leaves_no_extra_blank_lines():
    """離線 Codex MCP 區塊加入再移除，檔尾與區段間不殘留多餘空行。"""
    orig = (
        'model = "gpt-example"\n\n'
        "[mcp_servers.my_server]\n"
        'command = "my-server"\n'
        'args = ["--stdio"]\n'
    )
    block = f"{sync.CODEX_MCP_BEGIN}\n[mcp_servers.chrome_devtools]\ncommand = \"npx\"\n{sync.CODEX_MCP_END}\n"
    added = orig.rstrip("\n") + "\n\n" + block
    assert sync._strip_codex_mcp_block(added) == orig

    with_after = added + '\n[[hooks.Stop]]\ncommand = "x"\n'
    assert sync._strip_codex_mcp_block(with_after) == orig + '\n[[hooks.Stop]]\ncommand = "x"\n'


@pytest.mark.skipif(not WINDOWS, reason="install.ps1 只支援 Windows")
def test_install_gitleaks_degrades_on_access_denied_write_but_still_throws_on_sha256_mismatch(tmp_path: Path):
    """覆寫 gitleaks.exe 遭防毒 Access is denied 時降級警告繼續；SHA256 不符時仍必須嚴格中止。"""
    import hashlib
    import re
    import zipfile

    repo = tmp_path / "repo"
    (repo / "engine" / "scripts").mkdir(parents=True)
    for name in ("install.ps1", "uv-run.ps1"):
        shutil.copyfile(ROOT / "engine" / "scripts" / name, repo / "engine" / "scripts" / name)

    good_zip = tmp_path / "good.zip"
    expand_exe = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "expand.exe"
    with zipfile.ZipFile(good_zip, "w") as z:
        z.write(expand_exe, "gitleaks.exe")
    zip_sha = hashlib.sha256(good_zip.read_bytes()).hexdigest()
    tampered_zip = tmp_path / "tampered.zip"
    tampered_zip.write_bytes(good_zip.read_bytes() + b"bad")

    inst_path = repo / "engine" / "scripts" / "install.ps1"
    text = inst_path.read_text(encoding="utf-8-sig")
    pinned = re.search(r"\$GitleaksSha256 = @\{.*?\}", text, re.DOTALL)[0]
    patched = re.sub(r"'[0-9a-f]{64}'", f"'{zip_sha}'", pinned)
    lib_text = text.replace(pinned, patched)
    cut = lib_text.index("if ($SelfTest)")
    lib_path = repo / "engine" / "scripts" / "install_lib.ps1"
    lib_path.write_text(lib_text[:cut], encoding="utf-8-sig", newline="")

    local_app = tmp_path / "local"
    gitleaks_exe = local_app / "Programs" / "gitleaks" / "gitleaks.exe"
    gitleaks_exe.parent.mkdir(parents=True)
    gitleaks_exe.write_bytes(b"corrupt")
    (tmp_path / "tmp").mkdir()

    env = {k: v for k, v in homes.isolated_environ(tmp_path / "home").items() if k.upper() != "PSMODULEPATH"}
    env.update(
        LOCALAPPDATA=str(local_app),
        OMNIKIT_STATE_DIR=str(tmp_path / "state"),
        TEMP=str(tmp_path / "tmp"),
        TMP=str(tmp_path / "tmp"),
        GOOD_ZIP=str(good_zip),
        BAD_ZIP=str(tampered_zip),
    )

    # Windows Sandbox 可能缺少 ArchiveResources.psd1，仍要能解開已驗證的 zip。
    ps_archive = f"""
function global:Expand-Archive {{ throw 'ArchiveResources.psd1 unavailable' }}
function global:Invoke-WebRequest {{ param($Uri, $OutFile, [switch]$UseBasicParsing) Copy-Item -LiteralPath $env:GOOD_ZIP $OutFile }}
. '{lib_path}'
Install-PinnedZip 'https://example.com/tool.zip' '{zip_sha}' @('gitleaks.exe') (Join-Path $env:TEMP test)
"""
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_archive],
                   env=env, check=True, capture_output=True, timeout=60)
    assert (tmp_path / "tmp/test/gitleaks.exe").read_bytes() == expand_exe.read_bytes()

    # 1) 模擬覆寫 gitleaks.exe 也遭 Access is denied：必須降級不中止
    ps_degrade = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
function global:Invoke-WebRequest {{ param($Uri, $OutFile, [switch]$UseBasicParsing) Copy-Item -LiteralPath $env:GOOD_ZIP $OutFile }}
. '{lib_path}'
function Install-PinnedZip {{ param($url, $sha256, $exeNames, $dest) throw (New-Object System.UnauthorizedAccessException 'Access to the path gitleaks.exe is denied.') }}
Install-Gitleaks
Write-Output 'ACCESS_DENIED_DEGRADED'
"""
    r1 = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_degrade],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert r1.returncode == 0 and "ACCESS_DENIED_DEGRADED" in r1.stdout, r1.stdout + r1.stderr

    # 2) 使用真實 Install-PinnedZip，餵竄改過的 zip：SHA256 不符必須嚴格 throw
    ps_sha = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
function global:Invoke-WebRequest {{ param($Uri, $OutFile, [switch]$UseBasicParsing) Copy-Item -LiteralPath $env:BAD_ZIP $OutFile }}
. '{lib_path}'
$shaBlocked = $false
try {{ Install-Gitleaks }} catch {{ if ("$_" -match 'SHA256') {{ $shaBlocked = $true }} }}
if (-not $shaBlocked) {{ throw 'SHA256 mismatch was not thrown' }}
Write-Output 'SHA256_STILL_BLOCKED'
"""
    r2 = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_sha],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert r2.returncode == 0 and "SHA256_STILL_BLOCKED" in r2.stdout, r2.stdout + r2.stderr


@pytest.mark.skipif(not WINDOWS, reason="uninstall.ps1 只支援 Windows")
def test_uninstall_cleans_tripwire_hits_and_legacy_record_bak_preserving_other_harness_and_settings_bak(tmp_path: Path):
    """uninstall.ps1 -Yes 清掉 tripwire-hits.jsonl 與舊版 install-record.json.bak-omnikit，
    不誤刪 harness/papercuts-state.json 與使用者 .claude/settings.json.bak-omnikit。"""
    home = tmp_path / "home"
    state = home / ".omnikit"
    (state / "harness").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (state / "install-record.json").write_text('{"paths": []}\n', encoding="utf-8")
    (state / "install-record.json.bak-omnikit").write_text('{"paths": []}\n', encoding="utf-8")
    (state / "harness" / "tripwire-hits.jsonl").write_text('{"rule": "demo"}\n', encoding="utf-8")
    (state / "harness" / "papercuts-state.json").write_text('{"cases": []}\n', encoding="utf-8")
    (state / "edition.json").write_text('{"edition": "standard"}\n', encoding="utf-8")
    (home / ".claude" / "settings.json.bak-omnikit").write_text('{"model": "sonnet"}\n', encoding="utf-8")

    env = homes.isolated_environ(home)
    env["OMNIKIT_STATE_DIR"] = str(state)
    # 隔離 PATH：不讓 uninstall.ps1 找不到 uv 時失敗，且不連到外部工具
    root_win = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    env["PATH"] = os.pathsep.join([
        str(root_win / "System32"),
        str(root_win),
        str(root_win / "System32" / "WindowsPowerShell" / "v1.0"),
        str(Path(shutil.which("git")).parent),
    ])

    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(ROOT / "engine" / "scripts" / "uninstall.ps1"), "-Yes"],
        env=env,
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (state / "harness" / "tripwire-hits.jsonl").exists()
    assert not (state / "install-record.json.bak-omnikit").exists()
    assert (state / "harness" / "papercuts-state.json").is_file(), "不得誤刪其他 harness 檔案"
    assert (home / ".claude" / "settings.json.bak-omnikit").is_file(), "原 settings.json 不存在時應保留備份"


# ---------- 問題 5d（Kai 拍板選項 2）：settings.json.bak-omnikit 對齊 .pre-omnikit 清理規則 ----------


def _seed_claude_settings_and_install(tmp_path: Path, initial_text: str) -> tuple[Path, Path, Path, Path]:
    home = tmp_path / "home"
    state = home / ".omnikit"
    settings = home / ".claude" / "settings.json"
    record = state / "install-record.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(initial_text.encode("utf-8"))
    claude_allow.apply(settings, record, state, ROOT, lambda _r: "")
    return home, state, settings, record


def test_uninstall_removes_settings_bak_when_bytes_identical(tmp_path: Path):
    """移除後 settings.json 與 settings.json.bak-omnikit 位元組完全相同時，自動刪除多餘備份。"""
    initial = json.dumps({"model": "sonnet", "permissions": {"allow": ["Bash(my-tool:*)"]}}, ensure_ascii=False, indent=2) + "\n"
    _, _, settings, record = _seed_claude_settings_and_install(tmp_path, initial)
    bak = settings.with_name("settings.json.bak-omnikit")
    assert bak.is_file()

    lines = claude_allow.uninstall_one(settings, claude_allow.load(record), repo=ROOT)
    assert settings.read_bytes() == initial.encode("utf-8")
    assert not bak.exists(), f"位元組完全相同時應刪除多餘備份：{lines}"


def test_uninstall_keeps_settings_bak_with_notice_when_bytes_differ(tmp_path: Path):
    """移除後 settings.json 與備份位元組不同（例如安裝後使用者改過設定）時，保留備份並印出提示。"""
    initial = json.dumps({"model": "sonnet", "permissions": {"allow": ["Bash(my-tool:*)"]}}, ensure_ascii=False, indent=2) + "\n"
    _, _, settings, record = _seed_claude_settings_and_install(tmp_path, initial)
    bak = settings.with_name("settings.json.bak-omnikit")
    assert bak.is_file()

    # 安裝後使用者修改了 model
    cur = claude_allow.load(settings)
    cur["model"] = "opus"
    claude_allow.save(settings, cur, backup=False)

    lines = claude_allow.uninstall_one(settings, claude_allow.load(record), repo=ROOT)
    assert bak.is_file() and bak.read_bytes() == initial.encode("utf-8")
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines), lines


def test_uninstall_keeps_settings_bak_with_notice_when_settings_missing(tmp_path: Path):
    """原 settings.json 不存在但備份存在時，保留備份並印出提示。"""
    claude_dir = tmp_path / "home" / ".claude"
    claude_dir.mkdir(parents=True)
    settings = claude_dir / "settings.json"
    bak = claude_dir / "settings.json.bak-omnikit"
    bak.write_text('{"model": "sonnet"}\n', encoding="utf-8")

    lines = claude_allow.uninstall_one(settings, {}, repo=ROOT)
    assert bak.is_file()
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines), lines


def test_uninstall_when_backup_missing_does_not_recreate_backup_or_warn(tmp_path: Path):
    """備份不存在時（例如使用者已自行刪除），卸載不應重新建立備份，也不應印出備份殘留提示。"""
    initial = json.dumps({"model": "sonnet"}, ensure_ascii=False, indent=2) + "\n"
    _, _, settings, record = _seed_claude_settings_and_install(tmp_path, initial)
    bak = settings.with_name("settings.json.bak-omnikit")
    bak.unlink()

    lines = claude_allow.uninstall_one(settings, claude_allow.load(record), repo=ROOT)
    assert settings.read_bytes() == initial.encode("utf-8")
    assert not bak.exists(), "卸載時不應重新建立 .bak-omnikit"
    assert not any("settings.json.bak-omnikit" in ln for ln in lines), lines


def test_uninstall_keeps_settings_bak_when_backup_or_settings_is_link(tmp_path: Path, monkeypatch):
    """備份或 settings.json 為連結（symlink / junction）時，即使內容相同也絕不刪除，並印出提示。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    content = json.dumps({"model": "sonnet"}, ensure_ascii=False, indent=2) + "\n"

    # 1) 真實目錄連結（Windows junction / POSIX symlink）假扮 .bak-omnikit：跨平台免管理員權限
    d1 = tmp_path / "case_dir_link" / ".claude"
    d1.mkdir(parents=True)
    s1 = d1 / "settings.json"
    s1.write_text(content, encoding="utf-8")
    target_dir = outside / "bak_target_dir"
    target_dir.mkdir()
    b1 = d1 / "settings.json.bak-omnikit"
    sync.make_dir_link(target_dir, b1)
    lines1 = claude_allow.uninstall_one(s1, {}, repo=ROOT)
    assert os.path.lexists(b1) and target_dir.is_dir()
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines1), lines1

    # 2) 檔案 symlink（能建真 symlink 就真測；若 Windows 無權限建立檔案 symlink 則以 monkeypatch 驗證）
    d2 = tmp_path / "case_file_link" / ".claude"
    d2.mkdir(parents=True)
    s2 = d2 / "settings.json"
    s2.write_text(content, encoding="utf-8")
    target_file = outside / "bak_target.json"
    target_file.write_text(content, encoding="utf-8")
    b2 = d2 / "settings.json.bak-omnikit"
    try:
        os.symlink(target_file, b2)
        created_real_symlink = True
    except OSError:
        created_real_symlink = False
        b2.write_text(content, encoding="utf-8")
        monkeypatch.setattr(claude_allow, "_is_link_path", lambda p: Path(p) == b2)
    lines2 = claude_allow.uninstall_one(s2, {}, repo=ROOT)
    assert os.path.lexists(b2) and target_file.is_file()
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines2), lines2

    # 3) settings.json 本身為連結時，亦不得刪除 .bak-omnikit
    d3 = tmp_path / "case_settings_link" / ".claude"
    d3.mkdir(parents=True)
    s3 = d3 / "settings.json"
    b3 = d3 / "settings.json.bak-omnikit"
    b3.write_text(content, encoding="utf-8")
    if created_real_symlink:
        os.symlink(target_file, s3)
    else:
        s3.write_text(content, encoding="utf-8")
        monkeypatch.setattr(claude_allow, "_is_link_path", lambda p: Path(p) == s3)
    lines3 = claude_allow.uninstall_one(s3, {}, repo=ROOT)
    assert b3.is_file()
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines3), lines3


def test_uninstall_keeps_settings_bak_with_notice_when_unreadable(tmp_path: Path, monkeypatch):
    """備份或 settings.json 無法讀取（OSError）時，保留備份並印出提示，不中斷卸載。"""
    claude_dir = tmp_path / "home" / ".claude"
    claude_dir.mkdir(parents=True)
    settings = claude_dir / "settings.json"
    bak = claude_dir / "settings.json.bak-omnikit"
    content = json.dumps({"model": "sonnet"}, ensure_ascii=False, indent=2) + "\n"
    settings.write_text(content, encoding="utf-8")
    bak.write_text(content, encoding="utf-8")

    orig_read_bytes = Path.read_bytes

    def _deny_bak(self: Path) -> bytes:
        if self == bak:
            raise PermissionError("simulated unreadable backup")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny_bak)
    lines = claude_allow.uninstall_one(settings, {}, repo=ROOT)
    assert bak.is_file()
    assert any("settings.json.bak-omnikit" in ln and "備份" in ln for ln in lines), lines



@pytest.mark.parametrize("case", ["legacy", "legacy_upgrade", "port_only", "recorded", "waiting"])
def test_foreign_panel_never_stopped_or_reused(tmp_path, monkeypatch, case):
    health = {"version": cockpit_server.SERVER_VERSION, "instance": "other"}
    if case == "legacy_upgrade":
        health["version"] = "old"
    if not case.startswith("legacy"):
        health["state_id"] = cockpit_server.state_dir_id(tmp_path / "other")
    record = {"port": 3780, "instance": "other"} if case == "recorded" else None
    if case == "port_only":
        record = {"port": 3780}
    monkeypatch.setattr(cockpit, "read_server_info", lambda _: record)
    monkeypatch.setattr(cockpit, "probe_cockpit_health", lambda *a, **k: (True, health))
    monkeypatch.setattr(cockpit, "_http_json", lambda *a, **k: pytest.fail("foreign stop"))
    monkeypatch.setattr(cockpit, "_spawn_detached_windows", lambda *a: None)
    monkeypatch.setattr(cockpit.subprocess, "Popen", lambda *a, **k: None)
    if case == "legacy":
        assert cockpit.stop_running_server(tmp_path, explicit_port=3780)["skipped_foreign"]
    assert not cockpit.launch_on_demand(tmp_path, wait_seconds=0.05)["ok"]


def test_default_language_follows_request():
    rules = (ROOT / "data/profiles/default/AGENTS.md").read_text("utf-8")
    assert "Reply in the user's language" in rules
    assert "用繁體中文（台灣用語）回覆" not in rules


def test_claude_empty_containers_survive(tmp_path):
    path = tmp_path / "settings.json"
    raw = b'{"permissions":{"allow":[],"deny":[]},"hooks":{}}'
    path.write_bytes(raw)
    entry = {}
    claude_allow.apply_one(path, entry, [], ["Read(example)"], deny_wanted=["Read(private)"])
    claude_allow.uninstall_one(path, entry)
    assert path.read_bytes() == raw


def test_preexisting_permission_is_not_owned(tmp_path):
    settings = tmp_path / "settings.json"
    name = "mcp__chrome_devtools"
    raw = json.dumps({"permissions": {"allow": [name]}}).encode()
    settings.write_bytes(raw)
    entry = {}
    claude_allow.apply_one(settings, entry, [name], [])
    assert name in claude_allow.load(settings)["permissions"]["allow"]
    claude_allow.uninstall_one(settings, entry)
    assert settings.read_bytes() == raw


def test_first_user_backup_never_snapshots_generated_settings(tmp_path):
    path = tmp_path / "settings.json"
    record = tmp_path / "install-record.json"
    claude_allow.apply(path, record, tmp_path, ROOT, lambda _: "")
    claude_allow.apply_output_styles([path], record, "Concise")
    claude_allow.apply(path, record, tmp_path, ROOT, lambda _: "")
    assert not (tmp_path / "settings.json.bak-omnikit").exists()


@pytest.mark.parametrize("agent", ["claude", "codex", "antigravity"])
def test_custom_mcp_same_name_kept(tmp_path, agent):
    home = tmp_path / "home"
    state = home / ".omnikit"
    state.mkdir(parents=True)
    env = sync.Env(home, ROOT, state, which=lambda _: None, environ=homes.isolated_environ(home))
    servers = sync.load_mcp_manifest(ROOT)
    name = "chrome_devtools"
    raw = json.dumps({"mcpServers": {name: {"command": "example"}}}).encode()
    calls = []

    def runner(cmd, environ):
        calls.append(cmd)
        return 0, "[]", ""

    if agent == "codex":
        path = home / ".codex/config.toml"
        raw = b'[mcp_servers.chrome_devtools]\ncommand = "example"\ndefault_tools_approval_mode = "prompt"\n'
    elif agent == "claude":
        path = home / ".claude.json"
    else:
        path = home / ".gemini/config/mcp_config.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(raw)
    if agent == "codex":
        sync.sync_codex_mcp_and_hooks(env, [path.parent], servers)
        assert b'default_tools_approval_mode = "prompt"' in path.read_bytes()
        env.runner = runner
        sync.sync_codex_mcp_and_hooks(env, [path.parent], servers)
        sync.disconnect(env)
        assert not any(c[1:4] in (["mcp", "add", name], ["mcp", "remove", name]) for c in calls)
    elif agent == "claude":
        env.runner = runner
        sync.sync_claude_plugin_and_settings(env, [home / ".claude"], ROOT, servers)
    else:
        sync.sync_antigravity_plugins(env, ROOT, servers)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("rel", [".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md"])
def test_preexisting_blank_rules_are_files(tmp_path, rel):
    path = tmp_path / rel
    path.parent.mkdir()
    original = b"\xef\xbb\xbf \r\n"
    path.write_bytes(original)
    if rel.startswith(".claude"):
        sync.profiles.connect_claude(path, sync.profiles.content_block("rules"))
    elif rel.startswith(".codex"):
        sync.profiles.connect_block(path, "rules", True)
    else:
        sync.profiles.connect_antigravity(path, "shared", "personal", True)
    sync.profiles.disconnect_block(path)
    assert path.read_bytes() == original


def test_upgrade_legacy_claude_record_preserves_original_bytes(tmp_path):
    path = tmp_path / "settings.json"
    raw = b'\xef\xbb\xbf{"model":"example"}\r\n'
    path.write_bytes(raw)
    entry = {}
    claude_allow.apply_one(path, entry, [], [])
    entry.pop("claude_original_sha256")
    claude_allow.apply_one(path, entry, [], [])
    claude_allow.uninstall_one(path, entry)
    assert path.read_bytes() == raw


def test_language_is_loaded_by_all_three_agents(tmp_path):
    data = ROOT / "data"
    state = tmp_path / ".omnikit"
    profile = data / "profiles/default/AGENTS.md"
    assert sync.profiles.import_line(profile) in sync.profiles.claude_block(data, state, "default")
    for compile_rules in (sync.profiles.compose, sync.profiles.compose_personal):
        assert "Reply in the user's language" in compile_rules(data, state, "default")
