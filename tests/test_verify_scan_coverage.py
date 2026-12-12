"""外部專案驗收的涵蓋率與結束碼。所有輸入都寫入隔離暫存目錄。"""
import json
import os
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import homes
import validate
import wiring_audit as audit


@pytest.fixture
def project(tmp_path, monkeypatch):
    for key, value in homes.isolated_environ(tmp_path / "home").items():
        if os.environ.get(key) != value:
            monkeypatch.setenv(key, value)
    for key in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    repo = tmp_path / "project"
    repo.mkdir()
    return repo


@pytest.fixture
def git_project(project):
    location = nullcontext(project)
    if os.name == "nt" and len(str(project)) > 160:
        # Git for Windows 在讀取 core.longpaths 前就會解析 .git 的絕對路徑。
        parents = [os.environ.get("RUNNER_TEMP"), tempfile.gettempdir(),
                   os.path.join(os.environ["SystemRoot"], "Temp")]
        parent = next(p for p in parents if p and len(p) < 160 and Path(p).is_dir())
        location = tempfile.TemporaryDirectory(prefix="okverify-", dir=parent)
    with location as root:
        repo = Path(root)
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "core.longpaths", "true"], check=True)
        yield repo


CONFLICT = "<" * 7 + " HEAD\r\nleft\r\n=======\r\nright\r\n" + ">" * 7 + " topic\r\n"


@pytest.mark.parametrize("suffix", ["mjs", "cjs", "mts", "cts", "JS", "jsx", "tsx", "py", "ps1", "sh"])
def test_project_conflicts_and_counts(project, suffix):
    source = project / f"source.{suffix}"
    source.write_bytes(CONFLICT.encode("utf-8-sig"))
    result = audit.audit_user_project(project)
    assert not result["ok"]
    assert [(p["kind"], p["file"]) for p in result["problems"]] == [("merge_conflict", source.name)]
    assert result["scanned_by_extension"] == {"." + suffix.lower(): 1}
    assert result["scanned_files"] == 1


@pytest.mark.parametrize("data", [CONFLICT.encode("utf-16"), CONFLICT.encode("utf-32"),
                                  b"# \xff\r\n" + CONFLICT.encode()])
def test_windows_encodings(project, data):
    (project / "run.ps1").write_bytes(data)
    assert [p["kind"] for p in audit.audit_user_project(project)["problems"]] == ["merge_conflict"]


def test_no_arbitrary_cutoff(project):
    for i in range(1503):
        (project / f"run{i}.js").touch()
    # 最後才走到的子目錄，避免依賴同層列舉順序。
    nested = project / "src"
    nested.mkdir()
    (nested / "broken.js").write_bytes(CONFLICT.encode())
    result = audit.audit_user_project(project)
    assert result["scanned_files"] == 1504
    assert [p["file"] for p in result["problems"]] == ["src/broken.js"]


@pytest.mark.parametrize(("target", "kind"), [(".", "empty_scan"), ("absent", "missing_dir")])
def test_empty_and_missing_cli(project, target, kind):
    proc = subprocess.run([sys.executable, str(SCRIPTS / "wiring_audit.py"), "--project",
                           str(project / target), "--json"], check=False, capture_output=True, encoding="utf-8")
    result = json.loads(proc.stdout)
    assert proc.returncode == 1
    assert (result["ok"], result["scanned_files"], result["scanned_by_extension"]) == (False, 0, {})
    assert result["problems"][0]["kind"] == kind
    assert result["test_tampering"] == result["warnings"] == []


def test_unreadable_is_not_counted(project, monkeypatch):
    source = project / "app.js"
    source.touch()
    real_open = Path.open

    def read_denied(path, *args, **kwargs):
        if path == source:
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read_denied)
    result = audit.audit_user_project(project)
    assert not result["ok"]
    assert result["scanned_files"] == 0
    assert ("scan_error", source.name) in [(p["kind"], p["file"]) for p in result["problems"]]


def test_package_script_literal_paths(project):
    scripts = {"run": r'node ".\scripts\with space.CTS"', "missing": "tsx scripts/gone.tsx",
               "flag": "pwsh -File 'scripts/gone.ps1'", "build": "node scripts/run.mts"}
    (project / "scripts").mkdir()
    for name in ("with space.CTS", "run.mts"):
        (project / "scripts" / name).touch()
    (project / "package.json").write_bytes(json.dumps({"scripts": scripts}).encode("utf-8-sig"))
    result = audit.audit_user_project(project)
    assert [p["kind"] for p in result["problems"]] == ["dangling_script"] * 2
    assert [p["detail"].split("：")[-1] for p in result["problems"]] == ["scripts/gone.tsx", "scripts/gone.ps1"]


@pytest.mark.parametrize("manifest", ["[]", '{"scripts": []}', '{"scripts": 1}'])
def test_invalid_package_shape_is_json_problem(project, manifest):
    (project / "package.json").write_text(manifest, encoding="utf-8")
    assert [p["kind"] for p in audit.audit_user_project(project)["problems"]] == ["invalid_json"]


def test_git_base_requires_actual_comparison(git_project):
    project = git_project
    (project / "app.js").touch()
    result = audit.audit_user_project(project, base_ref="missing-baseline")
    assert not result["ok"]
    assert "git_error" in {p["kind"] for p in result["problems"]}


def test_untracked_test_directory_and_noarg_skip(git_project):
    project = git_project
    (project / "tests").mkdir()
    (project / "tests" / "integration.mjs").write_text(
        "test." + "skip();\ntest." + "skip(process.platform === 'win32', 'Windows');\n", encoding="utf-8")
    assert [p["rule"] for p in audit.scan_fakegreen_diff(project)] == ["test-skip-js"]


def test_bom_in_protected_python_source():
    original = "\ufeffdef test_value():\n    assert value() == 1\n"
    findings = audit.scan_test_tampering_ast(Path("."), old_sources={"test_x.py": original},
                                            new_sources={"test_x.py": original.replace("== 1", "== 2")})
    assert [hit["rule"] for hit in findings] == ["assertion_modified_or_relaxed"]


def test_empty_skip_is_advisory_in_completion_hook(git_project):
    import done_check

    project = git_project
    subprocess.run(["git", "-C", str(project), "-c", "user.name=example", "-c", "user.email=example@example.org",
                    "commit", "--allow-empty", "-qm", "example"], check=True)
    source = project / "check.test.mjs"
    empty = "test." + "skip();"
    source.write_text(empty, encoding="utf-8")
    hints = []
    assert done_check.fakegreen_problems(str(project), hints=hints) == []
    assert [key for key, _ in hints] == ["skip-no-args"]
    source.write_text(empty + " test." + "only('same line');", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "."], check=True)
    assert [key for key, _ in done_check.fakegreen_problems(str(project), hints=[])] == ["fake-green"]


def test_unavailable_assertion_check_is_reported_as_hint(project, monkeypatch):
    import done_check

    for error in (PermissionError, AttributeError):
        def unavailable(*args, _error=error, **kwargs):
            raise _error("unavailable")

        monkeypatch.setattr(audit, "scan_test_tampering_ast", unavailable)
        hints = done_check._test_tamper_hints(str(project), None)
        assert [key for key, _ in hints] == ["test-protection-unavailable"]


def test_skill_linter_covers_js_family(project):
    skill = project / "fixture"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: fixture\ndescription: 測試用技能\n---\n# 測試\n",
                                   encoding="utf-8")
    for ext in audit.JS_EXTS:
        (skill / ("run" + ext)).write_text("// \u202e\n", encoding="utf-8")
    errors, _ = validate.check_skills(project)
    assert all(any("run" + ext + ":" in error and "[SKL-001]" in error for error in errors)
               for ext in audit.JS_EXTS)


def test_git_index_restores_only_project_sources(git_project):
    project = git_project
    for rel in ("dist/test.js", "dist/untracked.js", "node_modules/lib/build/test.js", ".pytest_cache/tmp.js"):
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(CONFLICT.encode())
    subprocess.run(["git", "-C", str(project), "add", "-f", "dist/test.js", "node_modules/lib/build/test.js"], check=True)
    result = audit.audit_user_project(project)
    assert result["scanned_by_extension"] == {".js": 1}
    assert [(p["kind"], p["file"]) for p in result["problems"]] == [("merge_conflict", "dist/test.js")]


def test_directory_link_stays_outside_scan(project):
    external = project.parent / "external"
    external.mkdir()
    (external / "test.js").write_bytes(CONFLICT.encode())
    (project / "main.js").touch()
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(project / "linked"), str(external)], check=True)
    else:
        (project / "linked").symlink_to(external, target_is_directory=True)
    result = audit.audit_user_project(project)
    assert result["ok"]
    assert result["scanned_files"] == 1
    assert [(w["kind"], w["file"]) for w in result["warnings"]] == [("skipped_link", "linked")]


def test_binary_source_is_a_read_failure(project):
    (project / "source.ts").write_bytes(b"binary\x00data")
    result = audit.audit_user_project(project)
    assert result["scanned_files"] == 0
    assert [p["kind"] for p in result["problems"]] == ["scan_error"]


def test_conflict_examples_require_matching_order_and_width(project):
    (project / "example.js").write_text(">>>>>>> end\n<<<<<<<< open\n=======\n>>>>>>> end\n", encoding="utf-8")
    result = audit.audit_user_project(project)
    assert result["ok"] and result["scanned_files"] == 1


def test_first_commit_skip_is_checked(git_project):
    project = git_project
    (project / "example.test.mjs").write_text("test." + "skip('example');\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "."], check=True)
    subprocess.run(["git", "-C", str(project), "-c", "user.name=example", "-c", "user.email=example@example.org",
                    "commit", "-qm", "example"], check=True)
    assert [p["rule"] for p in audit.scan_fakegreen_diff(project)] == ["test-skip-js"]


def test_git_diff_failure_is_visible(git_project, monkeypatch):
    run_git = audit._run_git
    project = git_project

    def fail_diff(repo, command):
        if command[0] == "diff":
            return 1, ""
        return run_git(repo, command)

    monkeypatch.setattr(audit, "_run_git", fail_diff)
    assert [p["kind"] for p in audit.scan_fakegreen_diff(project, staged_only=True)] == ["git_error"]


def test_utf16_untracked_test_skip(git_project):
    project = git_project
    (project / "integration.test.mjs").write_bytes(("test." + "skip('x');").encode("utf-16"))
    assert [p["rule"] for p in audit.scan_fakegreen_diff(project)] == ["test-skip-js"]


def test_strict_browser_and_offline_selftest_conflict(project):
    proc = subprocess.run([sys.executable, str(SCRIPTS / "cleanroom_e2e.py"), "--selftest", "--require-browser"],
                          check=False, capture_output=True, encoding="utf-8")
    assert proc.returncode == 2
    assert "--require-browser" in proc.stderr and "--selftest" in proc.stderr


def test_module_writes_recorded_for_handoff(project):
    import anti_rot

    state = {"entity_bindings": [], "touched_projects": [], "hook_state": {}, "metrics": {"turns": 1}}
    for suffix in (".mts", ".cts", ".psm1", ".bash"):
        anti_rot._record_file_touch(state, str(project / ("run" + suffix)), "write", [])
    assert {Path(path).suffix for path in state["hook_state"]["turn_writes"]} == {".mts", ".cts", ".psm1", ".bash"}


def test_legacy_test_finding_is_valid_utf8_json(git_project):
    project = git_project
    (project / "legacy.test.mjs").write_bytes(b"test." + b"skip('\xff');\n")
    proc = subprocess.run([sys.executable, str(SCRIPTS / "wiring_audit.py"), "--project", str(project),
                           "--json"], capture_output=True, check=False)
    assert proc.returncode == 1
    result = json.loads(proc.stdout.decode("utf-8"))
    assert [(p["file"], p["rule"]) for p in result["problems"]] == [("legacy.test.mjs", "test-skip-js")]


def test_project_and_selftest_are_distinct_cli_modes(project):
    proc = subprocess.run([sys.executable, str(SCRIPTS / "wiring_audit.py"), "--selftest",
                           "--project", str(project)], capture_output=True, check=False)
    assert proc.returncode == 2
    assert b"--selftest" in proc.stderr and b"--project" in proc.stderr


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_binary_git_snapshots(git_project, encoding):
    path = git_project / "中文 example.test.mjs"
    git = ["git", "-C", str(git_project), "-c", "user.name=example", "-c", "user.email=example@example.org"]
    skip = "test." + "skip('x');\n"
    path.write_bytes(skip.encode(encoding))
    subprocess.run([*git, "add", "."], check=True)
    path.write_bytes(b"")
    assert [p["file"] for p in audit.scan_fakegreen_diff(git_project, staged_only=True)] == [path.name]
    path.write_bytes(skip.encode(encoding))
    subprocess.run([*git, "commit", "-qm", "first"], check=True)
    assert [p["rule"] for p in audit.scan_fakegreen_diff(git_project)] == ["test-skip-js"]
    path.write_bytes((skip + "// unchanged skip\n").encode(encoding))
    assert audit.scan_fakegreen_diff(git_project) == []
    path.write_bytes((skip + skip).encode(encoding))
    subprocess.run([*git, "commit", "-qam", "second"], check=True)
    for base in (None, "HEAD~1"):
        assert [p["rule"] for p in audit.scan_fakegreen_diff(git_project, base_ref=base)] == ["test-skip-js"]


def test_unborn_worktree_skip(git_project):
    path = git_project / "login.test.mjs"
    path.write_bytes(b"// safe\n")
    subprocess.run(["git", "-C", str(git_project), "add", "."], check=True)
    path.write_text("test." + "skip('login');", encoding="utf-8")
    assert audit.scan_fakegreen_diff(git_project, staged_only=True) == []
    assert [p["rule"] for p in audit.audit_user_project(git_project)["problems"]] == ["test-skip-js"]


@pytest.mark.skipif(os.name != "nt", reason="Windows Junction")
def test_dangling_junction(git_project):
    (git_project / "index.mjs").write_bytes(b"export {}")
    subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(git_project / "linked"),
                    str(git_project / "missing")], check=True, capture_output=True)
    result = audit.audit_user_project(git_project)
    assert result["ok"]
    assert [(w["kind"], w["file"]) for w in result["warnings"]] == [("skipped_link", "linked")]


def _git_env(project):
    return ["git", "-C", str(project), "-c", "user.name=example", "-c", "user.email=example@example.org"]


def test_binary_path_containing_and_b(git_project):
    # 路徑本身含「 and b/」時，不能在第一個分隔處切開。
    folder = git_project / "x and b"
    folder.mkdir()
    path = folder / "y.test.mjs"
    path.write_bytes("// safe\n".encode("utf-16"))
    subprocess.run([*_git_env(git_project), "add", "."], check=True)
    subprocess.run([*_git_env(git_project), "commit", "-qm", "first"], check=True)
    path.write_bytes(("// safe\n" + "test." + "skip('x');\n").encode("utf-16"))
    found = audit.scan_fakegreen_diff(git_project)
    assert [(p["rule"], p["file"]) for p in found] == [("test-skip-js", "x and b/y.test.mjs")]


@pytest.mark.parametrize(("files", "expected"), [
    ("a/x and b/y.mjs and b/x and b/y.mjs", "x and b/y.mjs"),
    ("/dev/null and b/x and b/y.mjs", "x and b/y.mjs"),
    ("a/x and b/y.mjs and /dev/null", None),
    ('"a/\\344\\270\\255\\"q.mjs" and "b/\\344\\270\\255\\"q.mjs"', '中"q.mjs'),
    ('"a/中\\"q.mjs" and "b/中\\"q.mjs"', '中"q.mjs'),
    ('/dev/null and "b/中\\tq.mjs"', "中\tq.mjs"),
])
def test_binary_new_path_parsing(files, expected):
    assert audit._binary_new_path("", files) == expected


def test_binary_new_path_prefers_rename_target():
    block = 'a/old.mjs b/中 and b/new.mjs\nrename from old.mjs\nrename to "中 and b/new\\".mjs"\n'
    assert audit._binary_new_path(block, "a/old.mjs and b/x") == '中 and b/new".mjs'


def test_binary_new_path_rejects_ambiguous_names():
    with pytest.raises(ValueError):
        audit._binary_new_path("", "a/x and b/y.mjs and b/z.mjs")


def test_quoted_chinese_path_with_quotepath_off(git_project):
    # core.quotepath=off 時中文不逸出，但含引號的路徑仍會加引號；不能因 latin1 編碼失敗而中斷稽核。
    blob = subprocess.run([*_git_env(git_project), "hash-object", "-w", "--stdin"],
                          input=("test." + "skip('x');\n").encode("utf-16"), capture_output=True, check=True)
    name = '中文"q.test.mjs'
    # Windows 的 core.protectNTFS 預設拒收含引號的路徑；只在建索引時關閉，模擬 Linux／macOS 端提交的檔名。
    subprocess.run([*_git_env(git_project), "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo",
                    f"100644,{blob.stdout.decode().strip()},{name}"], check=True)
    errors = []
    diff, _ = audit.collect_diff(git_project, staged_only=True, errors=errors)
    assert errors == []
    assert f"+++ b/{name}" in diff and "test." + "skip('x');" in diff


def test_binary_worktree_link_is_reported_not_empty(git_project):
    # 工作樹裡不是一般檔案時要報錯，不能靜默當成空檔而漏掃新增行。
    (git_project / "linked.test.mjs").mkdir()
    patch = ("diff --git a/linked.test.mjs b/linked.test.mjs\n"
             f"index {'0' * 40}..{'0' * 40}\n"
             "Binary files a/linked.test.mjs and b/linked.test.mjs differ\n")
    errors = []
    audit._binary_text_patch(git_project, patch, True, errors)
    assert [(e["kind"], e["file"]) for e in errors] == [("scan_error", "linked.test.mjs")]


def test_only_real_links_are_link_reparse_points():
    import stat
    from types import SimpleNamespace

    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    dirmode = stat.S_IFDIR
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
    assert audit._is_link_stat(SimpleNamespace(st_mode=stat.S_IFLNK))
    assert audit._is_link_stat(SimpleNamespace(st_mode=dirmode, st_file_attributes=reparse,
                                               st_reparse_tag=mount_tag))
    assert audit._is_link_stat(SimpleNamespace(st_mode=dirmode, st_file_attributes=reparse,
                                               st_reparse_tag=symlink_tag))
    # OneDrive 雲端檔（IO_REPARSE_TAG_CLOUD_6）與重複資料刪除（IO_REPARSE_TAG_DEDUP）是真實目錄。
    for tag in (0x9000601A, 0x80000013):
        assert not audit._is_link_stat(SimpleNamespace(st_mode=dirmode, st_file_attributes=reparse, st_reparse_tag=tag))
    assert not audit._is_link_stat(SimpleNamespace(st_mode=dirmode, st_file_attributes=0))


def test_non_link_reparse_directory_is_scanned(project, monkeypatch):
    import stat
    from types import SimpleNamespace

    cloud = project / "cloud"
    cloud.mkdir()
    (cloud / "app.js").write_bytes(CONFLICT.encode())
    real_lstat = Path.lstat

    def fake_lstat(self, *args, **kwargs):
        if self == cloud:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                   st_reparse_tag=0x9000601A)
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    result = audit.audit_user_project(project)
    assert result["warnings"] == []
    assert [(p["kind"], p["file"]) for p in result["problems"]] == [("merge_conflict", "cloud/app.js")]
