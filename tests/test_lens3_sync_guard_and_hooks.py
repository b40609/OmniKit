from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claude_allow
import edition
import fs_guard
import homes
import kit
import session_nudge
import sync


def _seed_minimal_repo(repo: Path) -> None:
    (repo / "data" / "rules").mkdir(parents=True, exist_ok=True)
    (repo / "data" / "rules" / "baseline.md").write_text("# 安全底線 v1\n", encoding="utf-8")
    (repo / "data" / "profiles" / "default").mkdir(parents=True, exist_ok=True)
    (repo / "data" / "profiles" / "default" / "AGENTS.md").write_text("# default profile\n", encoding="utf-8")
    (repo / "data" / "harness").mkdir(parents=True, exist_ok=True)
    for fn in ("claude-allow.txt", "claude-allow-retired.txt", "claude-deny.txt", "claude-deny-retired.txt"):
        (repo / "data" / "harness" / fn).write_text("", encoding="utf-8")
    (repo / "data" / "mcp").mkdir(parents=True, exist_ok=True)
    (repo / "data" / "mcp" / "servers.yaml").write_text("servers: {}\n", encoding="utf-8")
    (repo / "engine" / "skills").mkdir(parents=True, exist_ok=True)


def test_fg01_fg02_fg03_glob_overlap_and_bom(tmp_path: Path) -> None:
    # FG-01：前導 ./ 與 .\ 萬用字元應與字面路徑一致匹配
    target = str(tmp_path / "out" / "ok.txt")
    assert fs_guard.matches(["./out/ok.txt"], "out/ok.txt", target) is True
    assert fs_guard.matches(["./out/*"], "out/ok.txt", target) is True
    assert fs_guard.matches(["././out/*.txt"], "out/ok.txt", target) is True
    if os.name == "nt":
        assert fs_guard.matches([r".\out\*"], "out/ok.txt", target) is True

    # FG-02：重疊父子 --watch（子目錄在前、父目錄在後），--allow 相對父目錄之路徑不得誤判為違規
    parent = tmp_path / "overlap"
    child = parent / "sub"
    child.mkdir(parents=True)
    before = fs_guard.take_snapshot([child, parent])
    (child / "ok.txt").write_text("deliverable\n", encoding="utf-8")
    (child / "bad.txt").write_text("unexpected\n", encoding="utf-8")
    after = fs_guard.take_snapshot([child, parent], prev=before)
    res = fs_guard.compare(before, after, allow=["sub/ok.txt"])
    assert [it["path"] for it in res["allowed"]] == [str((child / "ok.txt").resolve())]
    assert [it["path"] for it in res["unallowed"]] == [str((child / "bad.txt").resolve())]

    # FG-03：含 UTF-8 BOM 之快照檔可正常載入
    snap_p = tmp_path / "bom_snap.json"
    fs_guard.write_json(snap_p, before)
    snap_p.write_bytes(b"\xef\xbb\xbf" + snap_p.read_bytes())
    loaded = fs_guard.load_snapshot(snap_p)
    assert loaded["tool"] == "fs_guard" and loaded["spec"] == fs_guard.SPEC


def test_sy01_codex_toml_single_quote_and_multiline() -> None:
    # 單引號合法鍵名 [mcp_servers.'devtools']
    toml_sq = "[mcp_servers.'devtools']\ncommand = \"npx\"\nargs = []\n"
    out_sq = sync.set_codex_approval_mode_toml(toml_sq, "devtools", "approve")
    assert tomllib.loads(out_sq)["mcp_servers"]["devtools"]["default_tools_approval_mode"] == "approve"
    removed_sq = sync.set_codex_approval_mode_toml(out_sq, "devtools", None)
    assert "default_tools_approval_mode" not in tomllib.loads(removed_sq)["mcp_servers"]["devtools"]

    # 多行字串內含行首 '[' 不得誤判離開區段而產生重複鍵
    toml_ml = (
        '[mcp_servers.devtools]\n'
        'note = """\n'
        '[not-a-header]\n'
        '"""\n'
        'default_tools_approval_mode = "old"\n'
    )
    out_ml = sync.set_codex_approval_mode_toml(toml_ml, "devtools", "approve")
    parsed_ml = tomllib.loads(out_ml)
    assert parsed_ml["mcp_servers"]["devtools"]["default_tools_approval_mode"] == "approve"
    assert "[not-a-header]" in parsed_ml["mcp_servers"]["devtools"]["note"]

    # 舊值本身為多行字串時也能完整取代或移除
    toml_ml_val = (
        '[mcp_servers.devtools]\n'
        'command = "npx"\n'
        'default_tools_approval_mode = """\n'
        'old\n'
        '"""\n'
    )
    out_ml_val = sync.set_codex_approval_mode_toml(toml_ml_val, "devtools", "approve")
    assert tomllib.loads(out_ml_val)["mcp_servers"]["devtools"]["default_tools_approval_mode"] == "approve"


def test_sy02_sy03_skills_json_and_t3code_home(tmp_path: Path) -> None:
    home, repo, state = tmp_path / "home", tmp_path / "repo", tmp_path / "state"
    (home / ".gemini" / "config").mkdir(parents=True)
    _seed_minimal_repo(repo)
    edition.set_edition(state, "dev")

    # SY-02：空檔 skills.json 不崩潰並自動寫入；損毀非空 skills.json 回報警告且不覆寫壞檔、disconnect 亦不崩潰
    sj = home / ".gemini" / "config" / "skills.json"
    sj.write_text("", encoding="utf-8")
    env_empty = sync.Env(home=home, repo=repo, state=state, which=lambda _: None, environ=homes.isolated_environ(home))
    diffs_empty = sync.sync_antigravity_skills(env_empty, repo / "engine" / "skills", set())
    assert any("skills.json" in d for d in diffs_empty)
    assert len(json.loads(sj.read_text(encoding="utf-8"))["entries"]) == 1

    corrupt_raw = "{not-valid-json"
    sj.write_text(corrupt_raw, encoding="utf-8")
    diffs_bad = sync.sync_antigravity_skills(env_empty, repo / "engine" / "skills", set())
    assert any("警告" in d for d in diffs_bad)
    assert sj.read_text(encoding="utf-8") == corrupt_raw
    disc_lines = sync.disconnect(env_empty)
    assert any("警告" in ln for ln in disc_lines)
    assert sj.read_text(encoding="utf-8") == corrupt_raw
    sj.write_text("   \n", encoding="utf-8")
    sync.disconnect(env_empty)
    assert not sj.exists()

    # SY-03：T3CODE_HOME 環境變數完整透傳至 sync_antigravity_plugins / refresh_t3_rule_copies / disconnect
    custom_t3 = tmp_path / "custom_t3"
    t3_s = custom_t3 / "userdata" / "settings.json"
    t3_s.parent.mkdir(parents=True)
    t3_s.write_text(json.dumps({"providerInstances": {"ag_custom": {"driver": "antigravity"}}}), encoding="utf-8")
    custom_env = {**homes.isolated_environ(home), "T3CODE_HOME": str(custom_t3)}
    agy_inst = homes.t3_antigravity_dir(home, "ag_custom", custom_env)
    (agy_inst / "config").mkdir(parents=True)
    (home / ".gemini" / "AGENTS.md").write_bytes(b"# v2\n")
    (agy_inst / "AGENTS.md").write_bytes(b"# v1\n")
    (agy_inst / sync.T3_RULE_RECORD).write_bytes(json.dumps({"AGENTS.md": "# v1\n"}).encode("utf-8"))

    env_t3 = sync.Env(home=home, repo=repo, state=state, which=lambda _: None, environ=custom_env)
    sync.sync_antigravity_plugins(env_t3, repo, {})
    assert (agy_inst / "config" / "plugins" / "omnikit" / "hooks.json").is_file()

    notes = sync.refresh_t3_rule_copies(home, environ=custom_env)
    assert any("已刷新" in n and "ag_custom" in n for n in notes)
    assert (agy_inst / "AGENTS.md").read_bytes() == b"# v2\n"

    sync.disconnect(env_t3)
    assert not (agy_inst / "config" / "plugins" / "omnikit" / "hooks.json").exists()


def test_sy04_sy05_cp950_rule_copy_and_file_symlink(tmp_path: Path) -> None:
    home = tmp_path / "home"
    gemini = home / ".gemini"
    gemini.mkdir(parents=True)
    t3_s = home / ".t3" / "userdata" / "settings.json"
    t3_s.parent.mkdir(parents=True)
    t3_s.write_text(json.dumps({"providerInstances": {"ag_inst1": {"driver": "antigravity"}}}), encoding="utf-8")
    iso_env = homes.isolated_environ(home)
    pdir = homes.t3_antigravity_dir(home, "ag_inst1", iso_env)
    pdir.mkdir(parents=True)

    (gemini / "AGENTS.md").write_bytes(b"# v1\n")
    (pdir / "AGENTS.md").write_bytes(b"# v1\n")
    (pdir / sync.T3_RULE_RECORD).write_bytes(json.dumps({"AGENTS.md": "# v1\n"}).encode("utf-8"))

    # SY-04：寫入非 UTF-8 位元組不得半寫覆蓋 pdir/AGENTS.md，修回 UTF-8 後仍為 pending 且能正常刷新
    (gemini / "AGENTS.md").write_bytes("中文規則\n".encode("cp950"))
    out_warn = sync.refresh_t3_rule_copies(home, environ=iso_env)
    assert any("警告" in s and "UTF-8" in s for s in out_warn)
    assert (pdir / "AGENTS.md").read_bytes() == b"# v1\n"

    (gemini / "AGENTS.md").write_bytes(b"# v2 utf8\n")
    pending, stuck = sync.t3_rule_copy_state(pdir, gemini)
    assert pending == ["AGENTS.md"] and stuck == []
    out_ok = sync.refresh_t3_rule_copies(home, environ=iso_env)
    assert any("已刷新" in s for s in out_ok)
    assert (pdir / "AGENTS.md").read_bytes() == b"# v2 utf8\n"

    # SY-05：Windows 下 remove_dir_link 遇到真 file symlink（S_ISLNK）退回 os.unlink；非 symlink 則拋出不誤刪
    target_f = tmp_path / "real_target.txt"
    target_f.write_text("keep-me", encoding="utf-8")
    fake_link = tmp_path / "omnikit-stale-link"
    fake_link.write_text("link-placeholder", encoding="utf-8")
    fake_lstat = mock.Mock(st_mode=stat.S_IFLNK | 0o777)
    with mock.patch.object(sync.os, "name", "nt"), \
         mock.patch.object(sync.os, "rmdir", side_effect=NotADirectoryError("not a dir")), \
         mock.patch.object(sync.os, "lstat", return_value=fake_lstat):
        sync.remove_dir_link(fake_link)
    assert not fake_link.exists()
    assert target_f.read_text(encoding="utf-8") == "keep-me"

    non_symlink = tmp_path / "onedrive-placeholder"
    non_symlink.write_text("user-file", encoding="utf-8")
    with mock.patch.object(sync.os, "name", "nt"), \
         mock.patch.object(sync.os, "rmdir", side_effect=NotADirectoryError("not a dir")), \
         pytest.raises(NotADirectoryError):
        sync.remove_dir_link(non_symlink)
    assert non_symlink.read_text(encoding="utf-8") == "user-file"


def test_sy06_multi_account_drift_protection_and_restore(tmp_path: Path) -> None:
    home, repo, state = tmp_path / "home", tmp_path / "repo", tmp_path / "state"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-sub").mkdir(parents=True)
    t3_s = home / ".t3" / "userdata" / "settings.json"
    t3_s.parent.mkdir(parents=True)
    t3_s.write_text(json.dumps({"providerInstances": {
        "cl_sub": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-sub"}},
    }}), encoding="utf-8")
    _seed_minimal_repo(repo)
    edition.set_edition(state, "dev")
    iso_env = homes.isolated_environ(home)

    env = sync.Env(home=home, repo=repo, state=state, which=lambda _: None, runner=lambda c, e: (0, "[]", ""), environ=iso_env)
    sync.run_sync(env, profile="default", agents_override=["claude-code"], take_over=True, do_skills=False, do_mcp=False)

    main_md = home / ".claude" / "CLAUDE.md"
    sub_md = home / ".claude-sub" / "CLAUDE.md"
    sub_md.write_text(sub_md.read_text(encoding="utf-8").replace("baseline.md", "baseline.md\n# sub-hand-edit"), encoding="utf-8")

    # 次要目錄手改：detect_drift 抓出 rule:claude-code:.claude-sub，background sync 保留手改且不影響主目錄更新
    drifts = kit.detect_drift(state, home, environ=iso_env)
    assert [d["id"] for d in drifts] == ["rule:claude-code:.claude-sub"]

    rc, lines = sync.run_sync(env, agents_override=["claude-code"], do_skills=False, do_mcp=False, background=True)
    assert rc == 0
    assert any("同步保護" in ln and ".claude-sub" in ln for ln in lines)
    assert "# sub-hand-edit" in sub_md.read_text(encoding="utf-8")

    # 主目錄也手改時，restore 次要目錄只還原次要目錄，不連坐覆寫主目錄手改
    main_md.write_text(main_md.read_text(encoding="utf-8").replace("baseline.md", "baseline.md\n# main-hand-edit"), encoding="utf-8")
    res = kit.resolve_drift("rule:claude-code:.claude-sub", "restore", state=state, home=home, repo_root=repo, environ=iso_env)
    assert res["ok"] is True
    assert "# sub-hand-edit" not in sub_md.read_text(encoding="utf-8")
    assert "# main-hand-edit" in main_md.read_text(encoding="utf-8")

    # 主目錄仍在漂移保護中，新增第三個目錄 .claude-new 時 background sync 仍能接上 .claude-new 且保留主目錄手改
    (home / ".claude-new").mkdir(parents=True)
    t3_s.write_text(json.dumps({"providerInstances": {
        "cl_sub": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-sub"}},
        "cl_new": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-new"}},
    }}), encoding="utf-8")
    sync.run_sync(env, agents_override=["claude-code"], do_skills=False, do_mcp=False, background=True)
    assert "# main-hand-edit" in main_md.read_text(encoding="utf-8")
    assert (home / ".claude-new" / "CLAUDE.md").is_file()

    # R1-B1 / R2-B2 真實紅綠對照回歸：
    # 1) 首次同步時只有主目錄 .codex；2) 主檔受管區塊被手改進入 drifted；
    # 3) 之後才新增額外目錄 .codex-sub 且已有無區塊手寫 AGENTS.md（不在 drifted 亦非空檔）；
    # 4) 舊版 skillshare rules-codex 存在時，background sync 絕不得將 .codex-sub 升格為主檔套用 legacy 整份洗掉手寫內容
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    sync.run_sync(env, profile="default", agents_override=["codex"], take_over=True, do_skills=False, do_mcp=False)
    main_cx = home / ".codex" / "AGENTS.md"
    main_cx.write_text(main_cx.read_text(encoding="utf-8").replace("安全底線", "安全底線\n# codex-main-drift"), encoding="utf-8")

    (home / ".codex-sub").mkdir(parents=True, exist_ok=True)
    sub_cx = home / ".codex-sub" / "AGENTS.md"
    custom_txt = "# pure user custom codex rules without omnikit block\n"
    sub_cx.write_text(custom_txt, encoding="utf-8")
    t3_s.write_text(json.dumps({"providerInstances": {
        "cl_sub": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-sub"}},
        "cl_new": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-new"}},
        "cx_sub": {"driver": "codex", "config": {"homePath": "~/.codex-sub"}},
    }}), encoding="utf-8")
    assert kit.drifted_rule_keys(state, home, environ=iso_env) >= {"rule:codex"}
    assert "rule:codex:.codex-sub" not in kit.drifted_rule_keys(state, home, environ=iso_env)

    legacy_ss = tmp_path / "legacy-skillshare.yaml"
    legacy_ss.write_text("targets:\n  - name: rules-codex\n", encoding="utf-8")
    apply_calls: list[dict[str, object]] = []
    orig_apply = sync.profiles.apply

    def spy_apply(*a: object, **kw: object) -> list[str]:
        kw.setdefault("skillshare_config", legacy_ss)
        apply_calls.append({"paths": dict(kw.get("paths") or {}), "codex_extra": list(kw.get("codex_extra") or [])})  # type: ignore[arg-type]
        return orig_apply(*a, **kw)  # type: ignore[arg-type]

    with mock.patch.object(sync.profiles, "SKILLSHARE_CONFIG", legacy_ss), \
         mock.patch.object(sync.profiles, "apply", side_effect=spy_apply):
        sync.run_sync(env, agents_override=["codex"], do_skills=False, do_mcp=False, background=True)
    assert "# codex-main-drift" in main_cx.read_text(encoding="utf-8")
    assert sub_cx.read_text(encoding="utf-8") == "# pure user custom codex rules without omnikit block\n"
    assert len(apply_calls) == 1
    assert apply_calls[0]["paths"]["codex"] is None  # type: ignore[index]
    assert apply_calls[0]["codex_extra"] == [sub_cx]


def test_sy07_subprocess_timeout_and_missing_binary(tmp_path: Path) -> None:
    env = sync.Env(home=tmp_path / "home", repo=ROOT, state=tmp_path / "state", environ=homes.isolated_environ(tmp_path / "home"))
    rc_to, _, err_to = sync._run_cli(env, [sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.05)
    assert rc_to == 124 and "timed out" in err_to.lower()

    rc_nf, _, err_nf = sync._run_cli(env, ["definitely_nonexistent_cli_binary_xyz_999"])
    assert rc_nf == 127 and err_nf

    fake_repo = tmp_path / "fake_repo"
    (fake_repo / ".git").mkdir(parents=True)
    with mock.patch.object(sync.shutil, "which", return_value="git"), \
         mock.patch.object(sync.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=1)):
        chosen, warn_lines = sync.ensure_current_clone(fake_repo, tmp_path / "state", dev=False, check_only=False)
    assert chosen == fake_repo and any("警告" in w for w in warn_lines)


def test_hooks_slimming_lazy_inbox_and_async_home_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. home_watch 於 SessionStart 標記 async: true；其他需注入 context 或攔截的 hooks 保持同步
    hw = claude_allow.hook_entry("SessionStart", claude_allow.WATCH, 15, exec_form=False)
    assert hw.get("async") is True
    for ev, sc, to in claude_allow.HOOKS:
        if (ev, sc) != ("SessionStart", claude_allow.WATCH):
            ent = claude_allow.hook_entry(ev, sc, to, exec_form=False)
            assert "async" not in ent

    # 舊版無 async 的 home_watch 項目經 add_hook 會自動補上 async: True
    legacy_settings = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hw["command"], "timeout": 15}]}]}}
    assert claude_allow.add_hook(legacy_settings, "SessionStart", claude_allow.WATCH, 15, exec_form=False) is True
    assert legacy_settings["hooks"]["SessionStart"][0]["hooks"][0].get("async") is True
    assert claude_allow.add_hook(legacy_settings, "SessionStart", claude_allow.WATCH, 15, exec_form=False) is False

    # 2. session_nudge.main() 在一般回覆（無「考慮」/ considered）時絕不載入重型 inbox 模組
    tp = tmp_path / "transcript.jsonl"
    tp.write_text(
        json.dumps({"type": "user", "message": {"content": "hello"}, "turnOrigin": "human"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "plain answer"}], "usage": {"input_tokens": 10}}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "second"}, "turnOrigin": "human"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "second plain answer"}], "usage": {"input_tokens": 20}}}) + "\n",
        encoding="utf-8",
    )
    sdir = tmp_path / "state"
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(sdir))
    sys.modules.pop("inbox", None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(tp), "session_id": "s1"})))
    assert session_nudge.main() == 0
    assert "inbox" not in sys.modules

    # 含「## 考慮過沒做」時照常載入 inbox 並寫入 considered.jsonl
    tp_c = tmp_path / "transcript_considered.jsonl"
    tp_c.write_text(
        json.dumps({"type": "user", "message": {"content": "hello"}, "turnOrigin": "human"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok\n\n## 考慮過沒做\n- 方案 B（原因：目前不需要；改判：流量破萬）"}], "usage": {"input_tokens": 10}}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "second"}, "turnOrigin": "human"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "done\n\n## 考慮過沒做\n- 方案 C（原因：成本太高；改判：降價後）"}], "usage": {"input_tokens": 20}}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(tp_c), "session_id": "s2", "cwd": str(tmp_path)})))
    assert session_nudge.main() == 0
    assert "inbox" in sys.modules


def test_disconnect_removes_skill_links_that_point_at_current(tmp_path: Path) -> None:
    """標準安裝的 skill 連結指向 ~/.omnikit/current，不是來源 repo；移除時也要拿掉，不能留下斷掉的連結。"""
    home, state = tmp_path / "home", tmp_path / "home" / ".omnikit"
    src = state / "current" / "engine" / "skills"
    (src / "omnikit-handoff").mkdir(parents=True)
    foreign = tmp_path / "someone-else" / "omnikit-custom"
    foreign.mkdir(parents=True)
    dirs = [home / ".claude" / "skills", home / ".codex" / "skills"]
    for sdir in dirs:
        sdir.mkdir(parents=True)
        sync.make_dir_link(src / "omnikit-handoff", sdir / "omnikit-handoff")
        sync.make_dir_link(foreign, sdir / "omnikit-custom")
    env = sync.Env(home=home, repo=ROOT, state=state, which=lambda _: None, environ=homes.isolated_environ(home))
    sync.disconnect(env)
    for sdir in dirs:
        assert not sync.is_link(sdir / "omnikit-handoff")
        assert sync.is_link(sdir / "omnikit-custom")
    assert foreign.is_dir() and (src / "omnikit-handoff").is_dir()
