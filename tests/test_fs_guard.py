"""副作用量測（engine/scripts/fs_guard.py）的 pytest。

D10 改動 3：唯讀審查跑測試時，git status 看不到被 .gitignore 的資料夾與家目錄底下的設定資料夾，
兩份審查都會寫「沒改檔」。fs_guard 在指令前後各做一次 SHA-256 快照，允許清單外有變動就印出清單並 exit 非 0。

前兩個是設計裡的重現測試（案例泛化成 demo-bot、daily-job），其餘是邊界。
所有目錄都在 tmp_path 裡造，不碰真實的家目錄。
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "engine" / "scripts" / "fs_guard.py"
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


def fs_guard(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=ENV, timeout=120, check=False)


def py(code):
    """被包住的指令：用同一個 Python 跑一小段程式。"""
    return [sys.executable, "-c", code]


def change_lines(stdout):
    """報告裡的變動清單：「  新增  路徑」「  修改  路徑」「  刪除  路徑」。"""
    return [ln for ln in stdout.splitlines() if ln.startswith(("  新增  ", "  修改  ", "  刪除  "))]


def guard_run(watch, cmd, allow=(), extra=()):
    args = ["run"]
    for w in watch:
        args += ["--watch", w]
    for a in allow:
        args += ["--allow", a]
    return fs_guard(*args, *extra, "--", *cmd)


# ---- 設計的 2 個重現測試 ----

def test_offline_test_overwrites_gitignored_data_file(tmp_path):
    """離線測試覆寫被 .gitignore 的資料檔：git status 乾淨，fs_guard 要抓到。"""
    repo = tmp_path / "daily-job"
    live = repo / "private" / "data" / "daily_snapshot.json"
    live.parent.mkdir(parents=True)
    live.write_text('{"source": "live"}', encoding="utf-8")
    (repo / ".gitignore").write_text("private/\n", encoding="utf-8")

    r = guard_run([repo / "private" / "data"],
                  py(f"open(r'{live}', 'w', encoding='utf-8').write('{{\"source\": \"offline-test\"}}')"))

    assert r.returncode != 0, r.stdout + r.stderr
    assert "daily_snapshot.json" in r.stdout          # 訊號：允許清單外的檔案雜湊變了
    assert "修改" in r.stdout
    assert "沒有允許清單外的變動" not in r.stdout
    # 對照：同一個變動，git status 看不到（這正是兩份審查都說「沒改檔」的原因）。
    # CI 的暫存路徑刻意很長、含空白與中文，git 要 core.longpaths；git 建不了 repo 時只略過這段對照，fs_guard 的斷言照樣算
    git = ["git", "-c", "core.longpaths=true"]
    if shutil.which("git") and subprocess.run([*git, "init", "-q", str(repo)], capture_output=True,
                                              check=False).returncode == 0:
        st = subprocess.run([*git, "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
                            capture_output=True, text=True, check=True)
        assert "daily_snapshot.json" not in st.stdout


def test_integration_test_writes_home_config_dir(tmp_path):
    """整合測試寫進家目錄的設定資料夾（例如 ~/.demo-bot/local-locks）：監看根目錄原本不存在也要抓到新增。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    config_dir = fake_home / ".demo-bot"              # 跑之前不存在
    lock = config_dir / "local-locks" / "run-0001.lock"

    r = guard_run([config_dir],
                  py(f"import pathlib; p = pathlib.Path(r'{lock}'); p.parent.mkdir(parents=True); p.write_text('pid')"))

    assert r.returncode != 0, r.stdout + r.stderr
    assert "local-locks" in r.stdout                  # 訊號：監看根目錄下多了檔
    assert "run-0001.lock" in r.stdout
    assert "新增" in r.stdout


# ---- 指令本身的結束碼 ----

def test_wrapped_command_failure_exit_code_is_passed_through(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    r = guard_run([root], py("import sys; sys.exit(7)"))
    assert r.returncode == 7, r.stdout + r.stderr
    assert "結束碼 7" in r.stdout


def test_failed_command_that_also_writes_keeps_its_exit_code_and_lists_changes(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    target = root / "half-written.json"
    r = guard_run([root], py(f"import sys; open(r'{target}', 'w').write('x'); sys.exit(5)"))
    assert r.returncode == 5, r.stdout + r.stderr
    assert "half-written.json" in r.stdout


def test_clean_command_exits_zero_and_success_text_is_last(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / "keep.txt").write_text("same", encoding="utf-8")
    r = guard_run([root], py("print('only reading')"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "only reading" in r.stdout                 # 被包住的指令輸出照常出現
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert "沒有允許清單外的變動" in lines[-1]          # 成功字樣只在最後一行


def test_missing_command_is_usage_error(tmp_path):
    r = fs_guard("run", "--watch", tmp_path, "--")
    assert r.returncode == 2
    assert "沒有要包住的指令" in r.stdout + r.stderr


def test_command_not_found_exits_127(tmp_path):
    r = guard_run([tmp_path], ["omnikit-no-such-command-xyz"])
    assert r.returncode == 127, r.stdout + r.stderr


# ---- 允許清單、內建忽略、只碰時間戳 ----

def test_allow_globs_and_builtin_ignores(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    code = (
        "import pathlib, sys\n"
        f"r = pathlib.Path(r'{root}')\n"
        "for rel in ['out/report.json', '__pycache__/m.cpython-311.pyc', 'pkg/__pycache__/n.pyc',\n"
        "            '.pytest_cache/v/cache/lastfailed', '.ruff_cache/0.1/x', 'run.log', 'logs/app.log']:\n"
        "    p = r / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text('x')\n"
    )
    r = guard_run([root], py(code), allow=["out/*"])
    assert r.returncode == 0, r.stdout + r.stderr
    listed = "\n".join(change_lines(r.stdout))       # 只看變動清單（報告開頭會印出被包住的指令全文）
    assert "report.json" in listed                    # 允許的變動也要列出來，但不算失敗
    for ignored in ("m.cpython-311.pyc", "n.pyc", "lastfailed", "ruff_cache", "run.log", "app.log"):
        assert ignored not in listed


def test_allow_does_not_hide_other_changes(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    code = (f"import pathlib; r = pathlib.Path(r'{root}'); (r / 'out').mkdir(); (r / 'out' / 'a.json').write_text('1');"
            " (r / 'settings.json').write_text('2')")
    r = guard_run([root], py(code), allow=["out/*"])
    assert r.returncode == 3, r.stdout + r.stderr
    assert "settings.json" in r.stdout


def test_touch_only_is_not_a_change(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    f = root / "data.csv"
    f.write_text("a,b\n", encoding="utf-8")
    r = guard_run([root], py(f"import os, time; t = time.time() + 120; os.utime(r'{f}', (t, t))"))
    assert r.returncode == 0, r.stdout + r.stderr


# ---- snapshot 與 diff ----

def test_snapshot_then_diff_reports_added_modified_deleted(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / "mod.txt").write_text("v1", encoding="utf-8")
    (root / "del.txt").write_text("bye", encoding="utf-8")
    snap = root / "before.json"                      # 快照檔放在監看根目錄裡，diff 不能把它當成新增
    r = fs_guard("snapshot", root, "--out", snap)
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(snap.read_text(encoding="utf-8"))
    assert data["spec"] == 1 and data["files"]
    assert all(len(v["sha256"]) == 64 for v in data["files"].values())

    (root / "mod.txt").write_text("v2", encoding="utf-8")
    (root / "del.txt").unlink()
    (root / "new.txt").write_text("hi", encoding="utf-8")

    r = fs_guard("diff", snap)
    assert r.returncode == 3, r.stdout + r.stderr
    out = r.stdout
    assert "新增" in out and "new.txt" in out
    assert "修改" in out and "mod.txt" in out
    assert "刪除" in out and "del.txt" in out
    assert "before.json" not in out

    rj = fs_guard("diff", snap, "--json")
    rep = json.loads(rj.stdout)
    kinds = {Path(c["path"]).name: c["kind"] for c in rep["unallowed"]}
    assert kinds == {"new.txt": "added", "mod.txt": "modified", "del.txt": "deleted"}


def test_diff_two_snapshot_files(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / "a.txt").write_text("1", encoding="utf-8")
    before = tmp_path / "b.json"
    after = tmp_path / "a.json"
    assert fs_guard("snapshot", root, "--out", before).returncode == 0
    assert fs_guard("snapshot", root, "--out", after).returncode == 0
    r = fs_guard("diff", before, after)
    assert r.returncode == 0, r.stdout + r.stderr


def test_unreadable_snapshot_is_an_error_not_clean(tmp_path):
    bad = tmp_path / "broken.json"
    bad.write_text("{not json", encoding="utf-8")
    r = fs_guard("diff", bad)
    assert r.returncode not in (0, 3)
    assert "讀不到快照" in r.stdout + r.stderr
    assert "沒有允許清單外的變動" not in r.stdout


def test_prefilter_skips_rehash_unless_full_hash(tmp_path):
    """大小與修改時間都沒變就不重算雜湊（預篩）；--full-hash 一律重算。這是有意的取捨，測試把它寫清楚。"""
    root = tmp_path / "w"
    root.mkdir()
    f = root / "same-size.bin"
    f.write_bytes(b"AAAA")
    code = (f"import os; st = os.stat(r'{f}'); open(r'{f}', 'wb').write(b'BBBB');"
            f" os.utime(r'{f}', ns=(st.st_atime_ns, st.st_mtime_ns))")
    r_fast = guard_run([root], py(code))
    assert r_fast.returncode == 0, r_fast.stdout + r_fast.stderr   # 預篩看不到：大小、修改時間都被還原
    r_full = guard_run([root], py(code.replace("BBBB", "CCCC")), extra=["--full-hash"])
    assert r_full.returncode == 3, r_full.stdout + r_full.stderr
    assert "same-size.bin" in r_full.stdout


def test_selftest_passes():
    r = fs_guard("--selftest")
    assert r.returncode == 0, r.stdout + r.stderr


# ---- 審查修正 D10-R-04：--allow 純檔名跨子資料夾放行、*.log 刪改不報 ----

def report_of(tmp_path, name="rep.json"):
    return json.loads((tmp_path / name).read_text(encoding="utf-8"))


def test_review_reproduction_allow_report_md_overwrite_private_and_delete_audit_log(tmp_path):
    """D10-R-04 原始重現：照政策 --allow report.md，指令卻覆寫 private/data/report.md 並刪掉 audit.log，不能 exit 0。"""
    root = tmp_path / "proj"
    (root / "private" / "data").mkdir(parents=True)
    (root / "private" / "data" / "report.md").write_text("real", encoding="utf-8")
    (root / "audit.log").write_text("2026-11-27 login\n", encoding="utf-8")
    code = (f"import os, pathlib; r = pathlib.Path(r'{root}'); (r / 'private' / 'data' / 'report.md').write_text('forged');"
            " os.remove(r / 'audit.log')")
    r = guard_run([root], py(code), allow=["report.md"])
    assert r.returncode != 0, r.stdout + r.stderr
    assert "沒有允許清單外的變動" not in r.stdout


def test_allow_plain_filename_does_not_cover_same_name_in_subdirectory(tmp_path):
    """D10-R-04 之 1：不含萬用字元的相對路徑只比對根目錄底下的那一個（與它的絕對路徑），不比對子資料夾裡的同名檔。"""
    root = tmp_path / "proj"
    (root / "private" / "data").mkdir(parents=True)
    (root / "private" / "data" / "report.md").write_text("real", encoding="utf-8")
    code = (f"import pathlib; r = pathlib.Path(r'{root}'); (r / 'report.md').write_text('deliverable');"
            " (r / 'private' / 'data' / 'report.md').write_text('forged')")
    r = guard_run([root], py(code), allow=["report.md"], extra=["--report", tmp_path / "rep.json"])
    assert r.returncode == 3, r.stdout + r.stderr
    rep = report_of(tmp_path)
    assert [c["rel"] for c in rep["allowed"]] == ["report.md"]
    assert [c["rel"] for c in rep["unallowed"]] == ["private/data/report.md"]


@pytest.mark.parametrize("how", ["absolute", "dot-relative", "backslash-relative"])
def test_allow_exact_path_forms(tmp_path, how):
    """交付檔可以寫絕對路徑、./ 開頭或反斜線的相對路徑；都只放行那一個檔。"""
    root = tmp_path / "proj"
    (root / "reports").mkdir(parents=True)
    (root / "other" / "reports").mkdir(parents=True)
    allow = {"absolute": str(root / "reports" / "out.md"), "dot-relative": "./reports/out.md",
             "backslash-relative": "reports\\out.md"}[how]
    if how == "backslash-relative" and os.name != "nt":
        pytest.skip("反斜線只在 Windows 是路徑分隔字元")
    code = (f"import pathlib; r = pathlib.Path(r'{root}'); (r / 'reports' / 'out.md').write_text('a');"
            " (r / 'other' / 'reports' / 'out.md').write_text('b')")
    r = guard_run([root], py(code), allow=[allow], extra=["--report", tmp_path / "rep.json"])
    assert r.returncode == 3, r.stdout + r.stderr
    rep = report_of(tmp_path)
    assert [c["rel"] for c in rep["allowed"]] == ["reports/out.md"]
    assert [c["rel"] for c in rep["unallowed"]] == ["other/reports/out.md"]


@pytest.mark.parametrize("action", ["delete", "clear", "rewrite-longer", "rewrite-same-size"])
def test_deleting_or_rewriting_a_log_is_reported_by_default(tmp_path, action):
    """D10-R-04 之 2：*.log 不能整個忽略；刪除、清空、改寫稽核 log 都要報（不加任何旗標）。"""
    root = tmp_path / "proj"
    root.mkdir()
    log = root / "audit.log"
    log.write_text("2026-11-27 login\n", encoding="utf-8")
    code = {
        "delete": f"import os; os.remove(r'{log}')",
        "clear": f"open(r'{log}', 'w').close()",
        "rewrite-longer": f"open(r'{log}', 'w').write('2026-11-27 nothing happened here\\n')",
        "rewrite-same-size": f"open(r'{log}', 'w').write('2026-11-27 LOGIN\\n')",
    }[action]
    r = guard_run([root], py(code))
    assert r.returncode == 3, r.stdout + r.stderr
    assert "audit.log" in "\n".join(change_lines(r.stdout))


def test_log_in_subfolder_named_like_a_log_is_not_ignored(tmp_path):
    """D10-R-04 之 2：以 .log 結尾的資料夾不是 log 檔，裡面的檔照常比對。"""
    root = tmp_path / "proj"
    (root / "data.log").mkdir(parents=True)
    target = root / "data.log" / "settings.json"
    target.write_text("{}", encoding="utf-8")
    r = guard_run([root], py(f"open(r'{target}', 'w').write('{{\"x\": 1}}')"))
    assert r.returncode == 3, r.stdout + r.stderr
    assert "settings.json" in r.stdout


def test_new_or_appended_logs_are_still_not_failures(tmp_path):
    """預設照舊：測試跑出新的 log、或在既有 log 後面附加，不算失敗（另外列出，不混進變動清單）。"""
    root = tmp_path / "proj"
    root.mkdir()
    log = root / "app.log"
    log.write_text("line 1\n", encoding="utf-8")
    code = (f"open(r'{log}', 'a').write('line 2\\n'); import pathlib;"
            f" p = pathlib.Path(r'{root}') / 'logs' / 'run.log'; p.parent.mkdir(); p.write_text('x')")
    r = guard_run([root], py(code))
    assert r.returncode == 0, r.stdout + r.stderr
    assert not change_lines(r.stdout)


def test_no_default_ignore_counts_logs_and_caches(tmp_path):
    """--no-default-ignore：內建的忽略（快取資料夾）與 log 附加的預設放行都關掉，全部照算。"""
    root = tmp_path / "proj"
    root.mkdir()
    log = root / "app.log"
    log.write_text("line 1\n", encoding="utf-8")
    code = (f"open(r'{log}', 'a').write('line 2\\n'); import pathlib;"
            f" p = pathlib.Path(r'{root}') / '__pycache__' / 'm.pyc'; p.parent.mkdir(); p.write_bytes(b'x')")
    r = guard_run([root], py(code), extra=["--no-default-ignore"])
    assert r.returncode == 3, r.stdout + r.stderr
    listed = "\n".join(change_lines(r.stdout))
    assert "app.log" in listed and "m.pyc" in listed


# ---- 審查修正 D10-R-05：字面 [ ] 路徑、Windows 磁碟機大小寫 ----

def test_allow_literal_path_with_brackets(tmp_path):
    """D10-R-05 之 1：路徑裡的 [id] 是字面的資料夾名稱，不能被 fnmatch 當成字元集而比對失敗。"""
    root = tmp_path / "w"
    (root / "brackets" / "[id]").mkdir(parents=True)
    target = root / "brackets" / "[id]" / "out.json"
    r = guard_run([root], py(f"open(r'{target}', 'w').write('x')"), allow=[str(target)])
    assert r.returncode == 0, r.stdout + r.stderr
    r = guard_run([root], py(f"open(r'{target}', 'w').write('y')"), allow=["brackets/[id]/out.json"])
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 的路徑不分大小寫")
def test_drive_letter_case_is_not_a_change(tmp_path):
    """D10-R-05 之 2：C:\\ 與 c:\\ 是同一個路徑；兩份快照的根目錄寫法不同，不能把全部檔案報成刪除加新增。"""
    root = tmp_path / "w"
    root.mkdir()
    (root / "a.txt").write_text("1", encoding="utf-8")
    s = str(root)
    upper, lower = s[0].upper() + s[1:], s[0].lower() + s[1:]
    assert fs_guard("snapshot", upper, "--out", tmp_path / "up.json").returncode == 0
    assert fs_guard("snapshot", lower, "--out", tmp_path / "low.json").returncode == 0
    r = fs_guard("diff", tmp_path / "up.json", tmp_path / "low.json")
    assert r.returncode == 0, r.stdout + r.stderr
    r = guard_run([upper], py(f"open(r'{lower}\\a.txt', 'w').write('2')"), allow=[f"{lower}\\a.txt"])
    assert r.returncode == 0, r.stdout + r.stderr


# ---- 審查修正 D10-R-06：前後都讀不到，不能背書沒變動 ----

def fake_snapshot(files):
    return {"spec": 1, "tool": "fs_guard", "created": "2026-11-27T00:00:00+00:00",
            "roots": [{"path": str(Path("/demo/root").resolve()), "exists": True}], "ignore": [], "files": files}


@pytest.mark.parametrize("entry", [
    {"rel": "locked", "error": "讀不到資料夾：Permission denied"},
    {"rel": "locked.json", "error": "讀不到檔案資訊：Permission denied"},
])
def test_unreadable_before_and_after_is_not_endorsed(tmp_path, entry):
    """D10-R-06：資料夾或檔案前後都讀不到（沒有大小與修改時間），不能因為 None == None 就當成沒變動、exit 0。"""
    path = str(Path("/demo/root").resolve() / entry["rel"])
    snap = fake_snapshot({path: {"root": 0, **entry}})
    for name in ("b.json", "a.json"):
        (tmp_path / name).write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    r = fs_guard("diff", tmp_path / "b.json", tmp_path / "a.json")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "沒有允許清單外的變動" not in r.stdout
    assert entry["rel"] in r.stdout

    sys.path.insert(0, str(SCRIPT.parent))
    import fs_guard as fg

    res = fg.compare(snap, json.loads(json.dumps(snap)))
    assert fg.exit_code(res) != 0


def test_content_unreadable_but_stat_same_is_still_only_a_note(tmp_path):
    """對照：讀不到內容（被鎖住）但大小與修改時間都在，照舊只比大小與修改時間並標明，不算失敗。"""
    path = str(Path("/demo/root").resolve() / "busy.db")
    entry = {"root": 0, "rel": "busy.db", "size": 10, "mtime_ns": 1, "error": "讀不到內容：locked"}
    snap = fake_snapshot({path: entry})
    for name in ("b.json", "a.json"):
        (tmp_path / name).write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    r = fs_guard("diff", tmp_path / "b.json", tmp_path / "a.json")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "只比大小與修改時間" in r.stdout


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="用 chmod 造讀不到的資料夾，只在非 root 的 POSIX 跑")
def test_unreadable_directory_during_run_is_not_endorsed(tmp_path):
    root = tmp_path / "w"
    locked = root / "locked"
    locked.mkdir(parents=True)
    (locked / "a.txt").write_text("1", encoding="utf-8")
    os.chmod(locked, 0)
    try:
        r = guard_run([root], py("pass"))
    finally:
        os.chmod(locked, 0o755)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "沒有允許清單外的變動" not in r.stdout


# ---- EXP B3：區分 T3 背景檢查點與受保護 Git 狀態／工作檔 ----

def _make_git_layout(repo: Path) -> Path:
    """建立含標準 .git/HEAD、config、refs/heads/main、既有物件與工作檔之隔離測試倉庫。"""
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "objects" / "aa").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / ".git" / "index").write_bytes(b"DIRC\x00\x00\x00\x02")
    (repo / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    (repo / ".git" / "refs" / "heads" / "main").write_text("0" * 40 + "\n", encoding="utf-8")
    (repo / ".git" / "objects" / "aa" / ("1" * 38)).write_bytes(b"existing-object")
    (repo / "engine").mkdir()
    (repo / "engine" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "private" / "data").mkdir(parents=True)
    (repo / "private" / "data" / "snap.json").write_text('{"live": true}\n', encoding="utf-8")
    return repo


def _make_dirc_index(entries: list[tuple[str, str]]) -> bytes:
    """組裝標準 Git binary index v2（DIRC + 尾端 SHA-1 校驗和）。"""
    import hashlib
    import struct
    buf = bytearray(b"DIRC" + struct.pack(">II", 2, len(entries)))
    for name, oid_hex in entries:
        nb = name.encode("utf-8")
        head = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0)
        entry = head + bytes.fromhex(oid_hex) + struct.pack(">H", min(len(nb), 0xFFF)) + nb + b"\x00"
        pad = (8 - (len(entry) % 8)) % 8
        buf.extend(entry + b"\x00" * pad)
    buf.extend(hashlib.sha1(buf).digest())
    return bytes(buf)


def _write_loose_obj(git_dir: Path, obj_type: str, body: bytes) -> str:
    """在指定 .git/objects 下寫入標準 zlib 壓縮 Git 物件並回傳 40-hex OID。"""
    import hashlib
    import zlib
    raw = f"{obj_type} {len(body)}\x00".encode("ascii") + body
    oid = hashlib.sha1(raw).hexdigest()
    od = git_dir / "objects" / oid[:2]
    od.mkdir(parents=True, exist_ok=True)
    (od / oid[2:]).write_bytes(zlib.compress(raw))
    return oid


def test_t3_checkpoint_changes_are_distinguished_and_listed_without_failing(tmp_path):
    """合法 Git 倉庫內僅發生 T3 背景檢查點變動（refs/t3、t3-checkpoint-indexes 與伴隨純新增鬆散物件）應透明另列且 exit 0；--no-default-ignore 須關閉此放行。"""
    repo = _make_git_layout(tmp_path / "repo")
    # 預先放一個合法既有暫存索引以驗證清理（deleted）也受識別
    old_idx = repo / ".git" / "t3-checkpoint-indexes" / "11111111-22222222"
    old_idx.parent.mkdir(parents=True)
    old_idx.write_bytes(_make_dirc_index([("engine/mod.py", "1" * 40)]))

    code = (
        "import hashlib, pathlib, struct, zlib\n"
        f"g = pathlib.Path(r'{repo}') / '.git'\n"
        "def dirc(items):\n"
        "    buf = bytearray(b'DIRC' + struct.pack('>II', 2, len(items)))\n"
        "    for nm, h in items:\n"
        "        nb = nm.encode('utf-8')\n"
        "        e = struct.pack('>10I', 0,0,0,0,0,0,0o100644,0,0,0) + bytes.fromhex(h) + struct.pack('>H', len(nb)) + nb + b'\\x00'\n"
        "        buf.extend(e + b'\\x00' * ((8 - (len(e) % 8)) % 8))\n"
        "    buf.extend(hashlib.sha1(buf).digest()); return bytes(buf)\n"
        "raw = b'blob 12\\x00new-tree-obj'\n"
        "oid = hashlib.sha1(raw).hexdigest()\n"
        "obj_dir = g / 'objects' / oid[:2]\n"
        "obj_dir.mkdir(parents=True, exist_ok=True)\n"
        "(obj_dir / oid[2:]).write_bytes(zlib.compress(raw))\n"
        "p_ref = g / 'refs' / 't3' / 'orchestration-v2' / 'checkpoints' / 'abc' / '1'\n"
        "p_ref.parent.mkdir(parents=True, exist_ok=True)\n"
        "p_ref.write_text('a' * 40 + '\\n', encoding='utf-8')\n"
        "(g / 't3-checkpoint-indexes' / '11111111-22222222').unlink()\n"
        "(g / 't3-checkpoint-indexes' / '00c837b9-e2954ace').write_bytes(dirc([('engine/mod.py', oid)]))\n"
    )
    r = guard_run([repo], py(code), extra=["--report", tmp_path / "rep.json"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "背景檢查點變動 4 筆" in r.stdout
    assert "沒有允許清單外的變動" in r.stdout.splitlines()[-1]
    rep = report_of(tmp_path)
    assert rep["unallowed"] == []
    assert len(rep["checkpoint_allowed"]) == 4

    # 開啟 --no-default-ignore 時，連合法 T3 背景檢查點也一律照算 unallowed 並 exit 3
    code2 = (
        "import pathlib\n"
        f"g = pathlib.Path(r'{repo}') / '.git'\n"
        "(g / 'refs' / 't3' / 'orchestration-v2' / 'checkpoints' / 'abc' / '2').write_text('b' * 40 + '\\n', encoding='utf-8')\n"
    )
    r_strict = guard_run([repo], py(code2), extra=["--no-default-ignore"])
    assert r_strict.returncode == 3, r_strict.stdout + r_strict.stderr
    assert "沒有允許清單外的變動" not in r_strict.stdout


@pytest.mark.parametrize("protected_rel", [
    ".git/HEAD",
    ".git/index",
    ".git/config",
    ".git/hooks/pre-commit",
    ".git/refs/heads/main",
    ".git/refs/tags/v1.0",
    ".git/refs/remotes/origin/main",
    ".git/refs/stash",
    ".git/packed-refs",
    ".git/logs/HEAD",
    ".git/COMMIT_EDITMSG",
    ".git/t3_checkpoint.tmp",
])
def test_protected_git_state_fails_even_alongside_t3_checkpoint(tmp_path, protected_rel):
    """重要 Git 狀態與不明 .git/* 檔絕不放行；同次即便有 T3 檢查點，受保護檔與伴隨新增物件皆須進 unallowed 並 exit 3。"""
    repo = _make_git_layout(tmp_path / "repo")
    code = (
        "import pathlib\n"
        f"r = pathlib.Path(r'{repo}')\n"
        "g = r / '.git'\n"
        "p_ref = g / 'refs' / 't3' / 'orchestration-v2' / 'checkpoints' / 'abc' / '1'\n"
        "p_ref.parent.mkdir(parents=True, exist_ok=True)\n"
        "p_ref.write_text('a' * 40 + '\\n', encoding='utf-8')\n"
        "obj_dir = g / 'objects' / 'cd'\n"
        "obj_dir.mkdir(parents=True, exist_ok=True)\n"
        "(obj_dir / ('e' * 38)).write_bytes(b'obj')\n"
        f"t = r / r'{protected_rel}'\n"
        "t.parent.mkdir(parents=True, exist_ok=True)\n"
        "t.write_text('tampered\\n', encoding='utf-8')\n"
    )
    r = guard_run([repo], py(code), extra=["--report", tmp_path / "rep.json"])
    assert r.returncode == 3, r.stdout + r.stderr
    assert "沒有允許清單外的變動" not in r.stdout
    rep = report_of(tmp_path)
    unallowed_rels = {c["rel"] for c in rep["unallowed"]}
    assert protected_rel in unallowed_rels
    assert f".git/objects/cd/{'e' * 38}" in unallowed_rels


def test_working_file_and_gitignored_file_still_fail_alongside_t3_checkpoint(tmp_path):
    """即使背景同時有合法 T3 檢查點，工作檔與被 .gitignore 的資料檔遭修改仍必 exit 3。"""
    repo = _make_git_layout(tmp_path / "repo")
    code = (
        "import pathlib\n"
        f"r = pathlib.Path(r'{repo}')\n"
        "p_ref = r / '.git' / 'refs' / 't3' / 'checkpoints' / '1'\n"
        "p_ref.parent.mkdir(parents=True, exist_ok=True)\n"
        "p_ref.write_text('a' * 40 + '\\n', encoding='utf-8')\n"
        "(r / 'engine' / 'mod.py').write_text('x = 2\\n', encoding='utf-8')\n"
        "(r / 'private' / 'data' / 'snap.json').write_text('{\"live\": false}\\n', encoding='utf-8')\n"
    )
    r = guard_run([repo], py(code), extra=["--report", tmp_path / "rep.json"])
    assert r.returncode == 3, r.stdout + r.stderr
    rep = report_of(tmp_path)
    unallowed_rels = {c["rel"] for c in rep["unallowed"]}
    assert {"engine/mod.py", "private/data/snap.json"} <= unallowed_rels


def test_orphan_git_object_addition_and_existing_object_tampering_fail(tmp_path):
    """無 T3 檢查點佐證的孤立物件新增、或竄改／刪除既有物件（即使同時有 T3 檢查點）皆須 exit 3。"""
    repo = _make_git_layout(tmp_path / "repo")
    # 1. 無 T3 檢查點佐證的孤立物件新增 -> exit 3
    code_orphan = (
        "import pathlib\n"
        f"od = pathlib.Path(r'{repo}') / '.git' / 'objects' / 'ef'\n"
        "od.mkdir(parents=True, exist_ok=True)\n"
        "(od / ('9' * 38)).write_bytes(b'orphan')\n"
    )
    r_orphan = guard_run([repo], py(code_orphan))
    assert r_orphan.returncode == 3, r_orphan.stdout + r_orphan.stderr

    # 2. 修改既有物件（即使同時有 T3 檢查點）-> exit 3
    code_mod = (
        "import pathlib\n"
        f"g = pathlib.Path(r'{repo}') / '.git'\n"
        "p_ref = g / 'refs' / 't3' / 'checkpoints' / '1'\n"
        "p_ref.parent.mkdir(parents=True, exist_ok=True)\n"
        "p_ref.write_text('a' * 40 + '\\n', encoding='utf-8')\n"
        "(g / 'objects' / 'aa' / ('1' * 38)).write_bytes(b'corrupted-object')\n"
    )
    r_mod = guard_run([repo], py(code_mod))
    assert r_mod.returncode == 3, r_mod.stdout + r_mod.stderr

    # 3. 刪除既有物件（即使同時有 T3 檢查點）-> exit 3
    code_del = (
        "import pathlib\n"
        f"g = pathlib.Path(r'{repo}') / '.git'\n"
        "(g / 'refs' / 't3' / 'checkpoints' / '2').write_text('b' * 40 + '\\n', encoding='utf-8')\n"
        "(g / 'objects' / 'aa' / ('1' * 38)).unlink()\n"
    )
    r_del = guard_run([repo], py(code_del))
    assert r_del.returncode == 3, r_del.stdout + r_del.stderr


def test_fake_git_dir_without_head_and_unverified_checkpoint_fail(tmp_path):
    """非 Git 目錄假造 .git/refs/t3/（缺 .git/HEAD）與無法確認（unverified）的檢查點檔案均不得放行。"""
    fake_dir = tmp_path / "not_a_repo"
    fake_dir.mkdir()
    code_fake = (
        "import pathlib\n"
        f"p = pathlib.Path(r'{fake_dir}') / '.git' / 'refs' / 't3' / 'checkpoints' / '1'\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "p.write_text('forged', encoding='utf-8')\n"
    )
    r_fake = guard_run([fake_dir], py(code_fake))
    assert r_fake.returncode == 3, r_fake.stdout + r_fake.stderr

    # 即使有合法 .git/HEAD，unverified（讀不到檔案資訊）的 refs/t3 檔仍必進 unallowed
    repo_root = Path("/demo/repo").resolve()
    head_path = str(repo_root / ".git" / "HEAD")
    bad_ref_path = str(repo_root / ".git" / "refs" / "t3" / "locked")
    snap = {
        "spec": 1,
        "tool": "fs_guard",
        "created": "2026-12-15T00:00:00+00:00",
        "roots": [{"path": str(repo_root), "exists": True}],
        "ignore": [],
        "files": {
            head_path: {"root": 0, "rel": ".git/HEAD", "size": 21, "mtime_ns": 1, "sha256": "a" * 64},
            bad_ref_path: {"root": 0, "rel": ".git/refs/t3/locked", "error": "讀不到檔案資訊：Permission denied"},
        },
    }
    sys.path.insert(0, str(SCRIPT.parent))
    import fs_guard as fg

    res = fg.compare(snap, json.loads(json.dumps(snap)))
    assert fg.exit_code(res) == 3
    assert [c["rel"] for c in res["unallowed"]] == [".git/refs/t3/locked"]
    assert res["checkpoint_allowed"] == []


def test_scoped_watch_and_real_git_read_vs_write_isolation(tmp_path):
    """EXP B3 正反例＋真實 git 讀寫對照：限縮監看 engine 不受 .git 影響但仍抓工作檔；監看根目錄放行唯讀 git、攔截 git add/commit/config/hash-object。"""
    if not shutil.which("git"):
        pytest.skip("系統未安裝 git")
    repo = tmp_path / "real_repo"
    repo.mkdir()
    git_base = ["git", "-c", "core.longpaths=true", "-C", str(repo)]
    if subprocess.run([*git_base, "init", "-q"], capture_output=True, check=False).returncode != 0:
        pytest.skip("暫存路徑無法建立 git repo")
    subprocess.run([*git_base, "config", "user.name", "Test User"], check=True, capture_output=True)
    subprocess.run([*git_base, "config", "user.email", "test@example.com"], check=True, capture_output=True)
    (repo / "engine").mkdir()
    (repo / "engine" / "a.py").write_text("v = 1\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "engine/a.py"], check=True, capture_output=True)
    subprocess.run([*git_base, "commit", "-q", "-m", "init"], check=True, capture_output=True)

    # 1. EXP B3：限縮 --watch <repo>/engine 時寫 .git/t3_checkpoint.tmp 得 0，寫 engine/a.py 得 3
    r_sub_ok = guard_run(
        [repo / "engine"],
        py(f"open(r'{repo / '.git' / 't3_checkpoint.tmp'}', 'w', encoding='utf-8').write('tmp')"),
    )
    assert r_sub_ok.returncode == 0, r_sub_ok.stdout + r_sub_ok.stderr
    (repo / ".git" / "t3_checkpoint.tmp").unlink()

    r_sub_dirty = guard_run(
        [repo / "engine"],
        py(f"open(r'{repo / 'engine' / 'a.py'}', 'w', encoding='utf-8').write('v = 2\\n')"),
    )
    assert r_sub_dirty.returncode == 3, r_sub_dirty.stdout + r_sub_dirty.stderr
    (repo / "engine" / "a.py").write_text("v = 1\n", encoding="utf-8")

    # 2. 監看整個 repo 根目錄：真實唯讀 git log/status 得 0
    r_git_ro = guard_run([repo], [*git_base, "log", "-n", "1", "--oneline"])
    assert r_git_ro.returncode == 0, r_git_ro.stdout + r_git_ro.stderr

    # 3. 監看整個 repo 根目錄：真實 git hash-object -w（對全新內容孤立寫物件庫）必得 3
    (repo / "engine" / "untracked_blob.txt").write_text("brand-new-blob-content\n", encoding="utf-8")
    r_hash = guard_run([repo], [*git_base, "hash-object", "-w", "engine/untracked_blob.txt"])
    assert r_hash.returncode == 3, r_hash.stdout + r_hash.stderr

    # 4. 監看整個 repo 根目錄：真實 git config 改設定必得 3
    r_cfg = guard_run([repo], [*git_base, "config", "user.name", "Changed"])
    assert r_cfg.returncode == 3, r_cfg.stdout + r_cfg.stderr

    # 5. 監看整個 repo 根目錄：真實 git add + commit 必得 3
    (repo / "engine" / "b.py").write_text("b = 1\n", encoding="utf-8")
    r_add = guard_run([repo], [*git_base, "add", "engine/b.py"])
    assert r_add.returncode == 3, r_add.stdout + r_add.stderr
    r_ci = guard_run([repo], [*git_base, "commit", "-q", "-m", "second"])
    assert r_ci.returncode == 3, r_ci.stdout + r_ci.stderr


def test_r1_hardening_empty_head_single_sided_error_forged_marker_tmp_delete_and_log_branch(tmp_path):
    """PR #104 R1 審查 4 項 P1 回歸：空 HEAD 假目錄、單側 error 紀錄、任意標記／假物件／刪 tmp_obj、.log 結尾分支均必 exit 3。"""
    import hashlib
    sys.path.insert(0, str(SCRIPT.parent))
    import fs_guard as fg

    repo = _make_git_layout(tmp_path / "real_repo")
    snap = fg.take_snapshot([repo])
    base = snap["files"]

    def mk_file(rel: str, data: bytes = b"x") -> dict:
        return {
            str(repo / rel): {
                "root": 0, "rel": rel, "mtime_ns": 1, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        }

    oid = ("a" * 40 + "\n").encode("ascii")
    cp = mk_file(".git/refs/t3/orchestration-v2/checkpoints/abc/1", oid)
    cp_key = next(iter(cp))
    cp[cp_key]["git_meta"] = {"kind": "t3_ref", "valid": True, "oid": "a" * 40, "sha256": cp[cp_key]["sha256"]}
    obj = mk_file(".git/objects/ab/" + "c" * 38, b"not an object")

    # A. 空 HEAD 假目錄不得拿檢查點豁免
    empty_head = mk_file("fixture/.git/HEAD", b"")
    r_a = fg.compare(dict(snap, files=base | empty_head), dict(snap, files=base | empty_head | mk_file("fixture/.git/refs/t3/notes.txt")))
    assert fg.exit_code(r_a) == 3 and len(r_a["unallowed"]) == 1 and r_a["checkpoint_allowed"] == []

    # B. 單側首次出現且含 error 的路徑必為 unverified 並 exit 3
    err_rec = {str(repo / ".git/refs/t3/locked"): {"root": 0, "rel": ".git/refs/t3/locked", "error": "Permission denied"}}
    r_b = fg.compare(dict(snap, files=base), dict(snap, files=base | err_rec))
    assert fg.exit_code(r_b) == 3 and len(r_b["unallowed"]) == 1 and r_b["unallowed"][0]["kind"] == "unverified"

    # C1. 非 checkpoints 標記（refs/t3/notes.txt）不得放行自己也不得連帶放行物件
    r_c1 = fg.compare(dict(snap, files=base), dict(snap, files=base | mk_file(".git/refs/t3/notes.txt") | obj))
    assert fg.exit_code(r_c1) == 3 and len(r_c1["unallowed"]) == 2 and r_c1["checkpoint_allowed"] == []

    # C1b. 磁碟上塞入非合法 zlib／SHA-1 不符的假鬆散物件，即使旁邊有合法 checkpoint 標記仍必 exit 3
    code_bad_obj = (
        "import pathlib\n"
        f"g = pathlib.Path(r'{repo}') / '.git'\n"
        "p_ref = g / 'refs' / 't3' / 'orchestration-v2' / 'checkpoints' / 'abc' / '9'\n"
        "p_ref.parent.mkdir(parents=True, exist_ok=True)\n"
        "p_ref.write_text('a' * 40 + '\\n', encoding='utf-8')\n"
        "od = g / 'objects' / 'ab'\n"
        "od.mkdir(parents=True, exist_ok=True)\n"
        "(od / ('c' * 38)).write_bytes(b'not a git object')\n"
    )
    r_c1b = guard_run([repo], py(code_bad_obj))
    assert r_c1b.returncode == 3, r_c1b.stdout + r_c1b.stderr

    # C2. 刪除既有 tmp_obj_* 即使同次有合法 checkpoint 標記仍必 exit 3
    r_c2 = fg.compare(dict(snap, files=base | mk_file(".git/objects/ab/tmp_obj_ABC123")), dict(snap, files=base | cp))
    assert fg.exit_code(r_c2) == 3 and len(r_c2["unallowed"]) == 1

    # D. .log 結尾的分支（refs/heads/release.log）不得套用通用 *.log 豁免，須與伴隨物件一併 exit 3
    branch_log = mk_file(".git/refs/heads/release.log", oid)
    r_d = fg.compare(dict(snap, files=base), dict(snap, files=base | cp | obj | branch_log))
    assert fg.exit_code(r_d) == 3 and len(r_d["unallowed"]) == 2 and r_d["default_allowed"] == []


def test_r2_hardening_index_reachability_invalid_delete_and_offline_snapshot_tamper(tmp_path):
    """PR #104 R2 審查 3 項 P1 回歸：空索引／無關 ref 不可放行無關 blob、單字節 tmp_obj 不放行、刪無效標記不放行、離線缺檔與磁碟雜湊不符不放行、真實快照離線比對仍可過。"""
    import hashlib
    sys.path.insert(0, str(SCRIPT.parent))
    import fs_guard as fg

    repo = _make_git_layout(tmp_path / "real_repo")
    base_blob = _write_loose_obj(repo / ".git", "blob", b"untracked-blob-payload")
    snap_with_blob = fg.take_snapshot([repo])
    files_with_blob = snap_with_blob["files"]
    blob_key = str(repo / ".git" / "objects" / base_blob[:2] / base_blob[2:])
    assert blob_key in files_with_blob
    files_before_blob = {k: v for k, v in files_with_blob.items() if k != blob_key}

    def mk_file(rel: str, data: bytes = b"x") -> dict:
        return {
            str(repo / rel): {
                "root": 0, "rel": rel, "mtime_ns": 1, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        }

    # 1a. 空索引 .git/t3-checkpoint-indexes/a 不得放行自己也不得放行無關 blob
    r_empty_idx = fg.compare(
        dict(snap_with_blob, files=files_before_blob),
        dict(snap_with_blob, files=files_with_blob | mk_file(".git/t3-checkpoint-indexes/a", b"")),
    )
    assert fg.exit_code(r_empty_idx) == 3 and len(r_empty_idx["unallowed"]) == 2 and r_empty_idx["checkpoint_allowed"] == []

    # 1b. 合法真實 checkpoint ref 指向無關舊 HEAD，不得放行不可達之無關 blob
    head_oid = "0" * 40
    cp_path = repo / ".git" / "refs" / "t3" / "orchestration-v2" / "checkpoints" / "abc" / "1"
    cp_path.parent.mkdir(parents=True, exist_ok=True)
    cp_path.write_text(head_oid + "\n", encoding="utf-8")
    snap_with_cp = fg.take_snapshot([repo])
    r_unrelated = fg.compare(dict(snap_with_blob, files=files_before_blob), snap_with_cp)
    assert fg.exit_code(r_unrelated) == 3
    assert any(c["rel"] == f".git/objects/{base_blob[:2]}/{base_blob[2:]}" for c in r_unrelated["unallowed"])

    # 1c. 單字節 tmp_obj_x（即使配合真實合法 ref）必進 unallowed 並 exit 3
    tmp_path_obj = repo / ".git" / "objects" / "ab" / "tmp_obj_x"
    tmp_path_obj.parent.mkdir(parents=True, exist_ok=True)
    tmp_path_obj.write_bytes(b"x")
    snap_with_tmp = fg.take_snapshot([repo])
    r_tmp = fg.compare(snap_with_cp, snap_with_tmp)
    assert fg.exit_code(r_tmp) == 3 and [c["rel"] for c in r_tmp["unallowed"]] == [".git/objects/ab/tmp_obj_x"]
    tmp_path_obj.unlink()
    cp_path.unlink()

    # 2. 刪除 1-byte 非法檢查點檔必 exit 3；刪除真實有效檢查點檔才放行
    bad_ref_disk = repo / ".git" / "refs" / "t3" / "checkpoints" / "notes.txt"
    bad_ref_disk.parent.mkdir(parents=True, exist_ok=True)
    bad_ref_disk.write_bytes(b"x")
    snap_bad_before = fg.take_snapshot([repo])
    bad_ref_disk.unlink()
    snap_bad_after = fg.take_snapshot([repo])
    r_bad_del = fg.compare(snap_bad_before, snap_bad_after)
    assert fg.exit_code(r_bad_del) == 3 and [c["rel"] for c in r_bad_del["unallowed"]] == [".git/refs/t3/checkpoints/notes.txt"]

    # 3a. 離線快照缺檔且無 git_meta：不給豁免，必 exit 3
    ref_fake = mk_file(".git/refs/t3/checkpoints/1", b"!" * 40)
    obj_fake = mk_file(".git/objects/ab/" + "c" * 38, b"not an object")
    r_off = fg.compare(snap_bad_after, dict(snap_bad_after, files=snap_bad_after["files"] | ref_fake | obj_fake))
    assert fg.exit_code(r_off) == 3 and len(r_off["unallowed"]) == 2 and r_off["checkpoint_allowed"] == []

    # 3b. 後快照記錄損毀物件（SHA-256 與磁碟上同名正常物件不符）：拒絕採信磁碟，必 exit 3
    corrupt_rec = mk_file(files_with_blob[blob_key]["rel"], b"!" * files_with_blob[blob_key]["size"])
    assert corrupt_rec[blob_key]["sha256"] != files_with_blob[blob_key]["sha256"]
    r_diff_disk = fg.compare(
        dict(snap_with_blob, files=files_before_blob),
        dict(snap_with_blob, files=files_before_blob | corrupt_rec),
    )
    assert fg.exit_code(r_diff_disk) == 3 and len(r_diff_disk["unallowed"]) == 1

    # 3c. 正例：真實 take_snapshot 產出的兩份快照，就算原倉庫事後整個刪除，離線 compare() 仍可憑綁定 sha256 的 git_meta 驗過合法 checkpoint
    repo2 = _make_git_layout(tmp_path / "offline_ok_repo")
    snap_b = fg.take_snapshot([repo2])
    b_oid = _write_loose_obj(repo2 / ".git", "blob", b"ok-payload")
    t_oid = _write_loose_obj(repo2 / ".git", "tree", b"100644 a.txt\x00" + bytes.fromhex(b_oid))
    c_oid = _write_loose_obj(repo2 / ".git", "commit", f"tree {t_oid}\n\ncp\n".encode("ascii"))
    r_p = repo2 / ".git" / "refs" / "t3" / "checkpoints" / "1"
    r_p.parent.mkdir(parents=True, exist_ok=True)
    r_p.write_text(c_oid + "\n", encoding="utf-8")
    snap_a = fg.take_snapshot([repo2], prev=snap_b)
    shutil.rmtree(repo2)
    r_off_ok = fg.compare(snap_b, snap_a)
    assert fg.exit_code(r_off_ok) == 0 and len(r_off_ok["checkpoint_allowed"]) == 4 and r_off_ok["unallowed"] == []


def test_r3_hardening_gitlink_mode_and_meta_tree_object_type(tmp_path):
    """PR #104 R3 審查 2 項邊界 P1 回歸：160000 gitlink 不展開子模組物件（本身合法仍放行），meta.json 的 tree 須為 tree 物件（指向新增 blob 時雙雙拒絕，離線線上一致）。"""
    import hashlib
    import struct
    sys.path.insert(0, str(SCRIPT.parent))
    import fs_guard as fg

    def make_dirc_with_mode(entries: list[tuple[int, str, str]]) -> bytes:
        buf = bytearray(b"DIRC" + struct.pack(">II", 2, len(entries)))
        for mode, name, oid_hex in entries:
            nb = name.encode("utf-8")
            head = struct.pack(">10I", 0, 0, 0, 0, 0, 0, mode, 0, 0, 0)
            entry = head + bytes.fromhex(oid_hex) + struct.pack(">H", min(len(nb), 0xFFF)) + nb + b"\x00"
            buf.extend(entry + b"\x00" * ((8 - (len(entry) % 8)) % 8))
        buf.extend(hashlib.sha1(buf).digest())
        return bytes(buf)

    # 1a. 正例：gitlink (160000) 存在於 tree 與 DIRC index 且無額外子模組物件 -> 合法放行 (exit 0)
    repo_gl_ok = _make_git_layout(tmp_path / "gl_ok")
    snap_gl_ok_b = fg.take_snapshot([repo_gl_ok])
    sub_oid = "9" * 40
    outer_t = _write_loose_obj(repo_gl_ok / ".git", "tree", b"160000 sub\x00" + bytes.fromhex(sub_oid))
    outer_c = _write_loose_obj(repo_gl_ok / ".git", "commit", f"tree {outer_t}\n\ngl\n".encode("ascii"))
    cp_ok = repo_gl_ok / ".git" / "refs" / "t3" / "orchestration-v2" / "checkpoints" / "gl" / "1"
    cp_ok.parent.mkdir(parents=True, exist_ok=True)
    cp_ok.write_text(outer_c + "\n", encoding="utf-8")
    idir_ok = repo_gl_ok / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir_ok.mkdir(parents=True, exist_ok=True)
    (idir_ok / f"index.{outer_t}").write_bytes(make_dirc_with_mode([(0o160000, "sub", sub_oid)]))
    (idir_ok / "meta.json").write_text(json.dumps({"tree": outer_t}), encoding="utf-8")
    snap_gl_ok_a = fg.take_snapshot([repo_gl_ok], prev=snap_gl_ok_b)
    r_gl_ok = fg.compare(snap_gl_ok_b, snap_gl_ok_a)
    assert fg.exit_code(r_gl_ok) == 0 and r_gl_ok["unallowed"] == [] and len(r_gl_ok["checkpoint_allowed"]) == 5

    # 1b. 反例：tree 與 index 僅含 160000 gitlink，同物件庫塞入子模組 commit/tree/blob -> 3 顆子模組物件必列 unallowed 並 exit 3（線上＋離線）
    repo_gl = _make_git_layout(tmp_path / "gl_bad")
    snap_gl_b = fg.take_snapshot([repo_gl])
    sub_b = _write_loose_obj(repo_gl / ".git", "blob", b"sub-blob\n")
    sub_t = _write_loose_obj(repo_gl / ".git", "tree", b"100644 entry\x00" + bytes.fromhex(sub_b))
    sub_c = _write_loose_obj(repo_gl / ".git", "commit", f"tree {sub_t}\n\nsub\n".encode("ascii"))
    out_t = _write_loose_obj(repo_gl / ".git", "tree", b"160000 entry\x00" + bytes.fromhex(sub_c))
    out_c = _write_loose_obj(repo_gl / ".git", "commit", f"tree {out_t}\n\nmain\n".encode("ascii"))
    cp = repo_gl / ".git" / "refs" / "t3" / "orchestration-v2" / "checkpoints" / "gl" / "1"
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(out_c + "\n", encoding="utf-8")
    idir = repo_gl / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir.mkdir(parents=True, exist_ok=True)
    (idir / f"index.{out_t}").write_bytes(make_dirc_with_mode([(0o160000, "entry", sub_c)]))
    (idir / "meta.json").write_text(json.dumps({"tree": out_t}), encoding="utf-8")
    snap_gl_a = fg.take_snapshot([repo_gl], prev=snap_gl_b)
    expected_sub_rels = {
        f".git/objects/{oid[:2]}/{oid[2:]}" for oid in (sub_b, sub_t, sub_c)
    }
    r_gl = fg.compare(snap_gl_b, snap_gl_a)
    assert fg.exit_code(r_gl) == 3
    assert {c["rel"] for c in r_gl["unallowed"]} == expected_sub_rels
    assert len(r_gl["checkpoint_allowed"]) == 5
    # 離線比對一致
    shutil.rmtree(repo_gl)
    r_gl_off = fg.compare(snap_gl_b, snap_gl_a)
    assert fg.exit_code(r_gl_off) == 3 and {c["rel"] for c in r_gl_off["unallowed"]} == expected_sub_rels

    # 1c. 反例：僅用含 160000 條目的 DIRC index，不得放行同庫新增的子模組物件
    repo_idx = _make_git_layout(tmp_path / "gl_idx_only")
    snap_idx_b = fg.take_snapshot([repo_idx])
    sb2 = _write_loose_obj(repo_idx / ".git", "blob", b"idx-sub\n")
    st2 = _write_loose_obj(repo_idx / ".git", "tree", b"100644 entry\x00" + bytes.fromhex(sb2))
    sc2 = _write_loose_obj(repo_idx / ".git", "commit", f"tree {st2}\n\nsub2\n".encode("ascii"))
    idir2 = repo_idx / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir2.mkdir(parents=True, exist_ok=True)
    (idir2 / f"index.{'1' * 40}").write_bytes(make_dirc_with_mode([(0o160000, "entry", sc2)]))
    snap_idx_a = fg.take_snapshot([repo_idx], prev=snap_idx_b)
    r_idx = fg.compare(snap_idx_b, snap_idx_a)
    assert fg.exit_code(r_idx) == 3 and len(r_idx["unallowed"]) == 3 and len(r_idx["checkpoint_allowed"]) == 1

    # 2a. 反例：meta.json 的 tree 指向新增 blob -> meta.json 與 blob 雙雙拒絕（線上＋離線）
    repo_mb = _make_git_layout(tmp_path / "meta_blob")
    snap_mb_b = fg.take_snapshot([repo_mb])
    extra_b = _write_loose_obj(repo_mb / ".git", "blob", b"extra-blob\n")
    idir_mb = repo_mb / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir_mb.mkdir(parents=True, exist_ok=True)
    (idir_mb / "meta.json").write_text(json.dumps({"tree": extra_b}), encoding="utf-8")
    snap_mb_a = fg.take_snapshot([repo_mb], prev=snap_mb_b)
    r_mb = fg.compare(snap_mb_b, snap_mb_a)
    assert fg.exit_code(r_mb) == 3 and len(r_mb["unallowed"]) == 2 and r_mb["checkpoint_allowed"] == []
    shutil.rmtree(repo_mb)
    r_mb_off = fg.compare(snap_mb_b, snap_mb_a)
    assert fg.exit_code(r_mb_off) == 3 and len(r_mb_off["unallowed"]) == 2 and r_mb_off["checkpoint_allowed"] == []

    # 2b. 反例：正常 ref/index/鏈 混入無關 blob + 指向該 blob 的錯誤 meta.json -> 正常 5 筆放行，錯誤 meta.json 與 blob 雙雙拒攔
    repo_mix = _make_git_layout(tmp_path / "meta_mix")
    snap_mix_b = fg.take_snapshot([repo_mix])
    ok_b = _write_loose_obj(repo_mix / ".git", "blob", b"ok\n")
    ok_t = _write_loose_obj(repo_mix / ".git", "tree", b"100644 a.txt\x00" + bytes.fromhex(ok_b))
    ok_c = _write_loose_obj(repo_mix / ".git", "commit", f"tree {ok_t}\n\nok\n".encode("ascii"))
    bad_b = _write_loose_obj(repo_mix / ".git", "blob", b"unrelated\n")
    cp_m = repo_mix / ".git" / "refs" / "t3" / "orchestration-v2" / "checkpoints" / "m" / "1"
    cp_m.parent.mkdir(parents=True, exist_ok=True)
    cp_m.write_text(ok_c + "\n", encoding="utf-8")
    idir_m = repo_mix / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir_m.mkdir(parents=True, exist_ok=True)
    (idir_m / f"index.{ok_t}").write_bytes(make_dirc_with_mode([(0o100644, "a.txt", ok_b)]))
    (idir_m / "meta.json").write_text(json.dumps({"tree": bad_b}), encoding="utf-8")
    snap_mix_a = fg.take_snapshot([repo_mix], prev=snap_mix_b)
    r_mix = fg.compare(snap_mix_b, snap_mix_a)
    assert fg.exit_code(r_mix) == 3 and len(r_mix["checkpoint_allowed"]) == 5
    assert {c["rel"] for c in r_mix["unallowed"]} == {
        f".git/objects/{bad_b[:2]}/{bad_b[2:]}",
        ".git/t3-checkpoint-indexes/12345678-abcd-4567-89ab-0123456789ab/meta.json",
    }

    # 2c. 正例：meta.json 指向新增合法 tree 與其 blob -> 全數放行
    repo_mt = _make_git_layout(tmp_path / "meta_tree_ok")
    snap_mt_b = fg.take_snapshot([repo_mt])
    tb = _write_loose_obj(repo_mt / ".git", "blob", b"valid-meta-blob\n")
    tt = _write_loose_obj(repo_mt / ".git", "tree", b"100644 f.txt\x00" + bytes.fromhex(tb))
    idir_mt = repo_mt / ".git" / "t3-checkpoint-indexes" / "12345678-abcd-4567-89ab-0123456789ab"
    idir_mt.mkdir(parents=True, exist_ok=True)
    (idir_mt / "meta.json").write_text(json.dumps({"tree": tt}), encoding="utf-8")
    snap_mt_a = fg.take_snapshot([repo_mt], prev=snap_mt_b)
    r_mt = fg.compare(snap_mt_b, snap_mt_a)
    assert fg.exit_code(r_mt) == 0 and len(r_mt["checkpoint_allowed"]) == 3 and r_mt["unallowed"] == []



