"""M1 四軸總收斂基礎工程（2026-12-01 盲審定案）：檔案契約 v2、跨程序鎖、零錯帳、R1 修復、主線 sidecar 與 GC dry-run、第 0 層入口。

全部用隔離的 tmp_path，不碰使用者真實家目錄；單元測試絕不叫真的 t3（t3_runner／t3_show_runner 一律注入）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from engine.cockpit import collector, threads_gov

NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
DESKCAT_ITEM_KEYS = {"kind", "project_id", "project_name", "thread_id", "title", "is_mainline", "status_tag", "reason",
                     "provider_instance_id", "model", "updated_at", "open_url"}


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


@pytest.fixture
def short_tmp():
    """在系統 TEMP（含 windows-ci 長路徑與中文空白）下建立簡短暫存目錄，避免 pytest 多層前綴讓 Windows git init 超出 260 字元。"""
    with tempfile.TemporaryDirectory(prefix="m1") as d:
        yield Path(d)


def _git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (
        ["git", "-c", "core.longpaths=true", "init", "-q", "--template="],
        ["git", "-c", "core.longpaths=true", "config", "core.longpaths", "true"],
        ["git", "-c", "core.longpaths=true", "config", "user.name", "t"],
        ["git", "-c", "core.longpaths=true", "config", "user.email", "t@example.invalid"],
    ):
        subprocess.run(args, cwd=str(path), check=True, env=env, capture_output=True)
    (path / "README.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-c", "core.longpaths=true", "add", "README.md"], cwd=str(path), check=True, env=env, capture_output=True)
    subprocess.run(["git", "-c", "core.longpaths=true", "commit", "-q", "-m", "init"], cwd=str(path), check=True, env=env, capture_output=True)


def _thread(tid: str, status: str, *, updated: datetime = NOW - timedelta(hours=1), **extra) -> dict:
    return {"threadId": tid, "title": f"title-{tid}", "status": status, "settled": False, "itemCount": 10,
            "updatedAt": iso(updated), "createdAt": iso(updated - timedelta(hours=2)),
            "providerInstanceId": "claudeAgent", "model": "claude-opus-5-5",
            "link": f"https://app.t3.codes/threads/env/{tid}", "pinned": False, "snoozed": False, **extra}


def _project(state: Path, tmp: Path, name: str, *, now_extra: str = "", main_thread: str = "") -> Path:
    repo = tmp / name
    _git_repo(repo)
    (state / "status" / name).mkdir(parents=True, exist_ok=True)
    main_line = f"- 主線對話：[主線](t3-thread://v2/env/{main_thread})\n" if main_thread else ""
    (state / "status" / name / "NOW.md").write_text(
        f"# {name}\n- 更新時間：2026-12-01 16:59\n- 專案路徑：`{repo}`\n{main_line}\n{now_extra}", encoding="utf-8")
    return repo


# ---------------- 軸 A：跨程序鎖、零倒退、讀檔重試 ----------------

WRITER = textwrap.dedent('''
    import json, sys
    from datetime import datetime, timedelta, UTC
    sys.path.insert(0, sys.argv[1])
    from engine.cockpit import collector
    from pathlib import Path
    state, offset, n = Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    for i in range(n):
        ts = (base + timedelta(seconds=2 * i + offset)).isoformat(timespec="seconds")
        ov = {"generated_at": ts, "projects": [], "summary": {"total": 0}, "writer": offset, "seq": i}
        collector.write_snapshot(state, ov)
''')


def test_two_processes_concurrent_snapshot_writes_never_regress(tmp_path: Path):
    """真實雙子行程並發寫 snapshot.json：讀到的 overview_generated_at 永不倒退，最後留下最新一份，JSON 始終完整。"""
    state = tmp_path / "state"
    script = tmp_path / "writer.py"
    script.write_text(WRITER, encoding="utf-8")
    n = 40
    procs = [subprocess.Popen([sys.executable, str(script), str(ROOT), str(state), str(off), str(n)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for off in (0, 1)]
    seen: list[str] = []
    path = state / "cockpit" / "snapshot.json"
    deadline = time.monotonic() + 60
    while any(p.poll() is None for p in procs) and time.monotonic() < deadline:
        doc = collector.read_snapshot(state)
        if doc.get("overview_generated_at"):
            seen.append(doc["overview_generated_at"])
        time.sleep(0.005)
    for p in procs:
        _out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err.decode("utf-8", "replace")
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["overview_generated_at"] == iso(datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC) + timedelta(seconds=2 * (n - 1) + 1))
    assert final["schema_version"] == 2 and isinstance(final["attention_queue"], list)
    assert seen == sorted(seen), "讀者看到 overview_generated_at 倒退"
    assert len(seen) > 0
    assert not list(path.parent.glob(".omnikit-tmp-*"))


def test_older_overview_and_runtime_never_overwrite_newer(tmp_path: Path):
    state = tmp_path / "state"
    new = {"generated_at": iso(NOW), "projects": [{"id": "A"}], "summary": {}}
    old = {"generated_at": iso(NOW - timedelta(minutes=5)), "projects": [{"id": "OLD"}], "summary": {}}
    collector.write_snapshot(state, new)
    collector.write_snapshot(state, old)
    doc = collector.read_snapshot(state)
    assert doc["overview_generated_at"] == iso(NOW) and doc["projects"][0]["id"] == "A"
    rt_new = {"generated_at": iso(NOW + timedelta(minutes=1)), "projects": {"A": {"services": [], "m": 2}}}
    rt_old = {"generated_at": iso(NOW), "projects": {"A": {"services": [], "m": 1}}}
    collector.write_snapshot(state, runtime=rt_new)
    collector.write_snapshot(state, runtime=rt_old)
    doc = collector.read_snapshot(state)
    assert doc["runtime"]["projects"]["A"]["m"] == 2 and doc["generated_at"] == iso(NOW + timedelta(minutes=1))


def test_file_lock_is_reentrant_and_cross_process(tmp_path: Path):
    lock = tmp_path / "x.lock"
    with collector.file_lock(lock), collector.file_lock(lock):  # 同執行緒重入不會自己卡死
        holder = textwrap.dedent(f'''
            import sys, time
            sys.path.insert(0, {str(ROOT)!r})
            from engine.cockpit import collector
            from pathlib import Path
            t0 = time.monotonic()
            try:
                with collector.file_lock(Path({str(lock)!r}), timeout_s=0.5):
                    print("GOT")
            except TimeoutError:
                print("TIMEOUT")
        ''')
        r = subprocess.run(check=False, args=[sys.executable, "-c", holder], capture_output=True, text=True, timeout=30)
        assert r.stdout.strip() == "TIMEOUT", r.stderr
    r = subprocess.run(check=False, args=[sys.executable, "-c", holder], capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "GOT", r.stderr


def test_read_snapshot_retries_and_falls_back_to_last_good(tmp_path: Path, monkeypatch):
    state = tmp_path / "state"
    collector.write_snapshot(state, {"generated_at": iso(NOW), "projects": [], "summary": {}})
    good = collector.read_snapshot(state)
    assert good["overview_generated_at"] == iso(NOW)
    path = state / "cockpit" / "snapshot.json"
    path.write_text('{"schema_version": 2, "attention_qu', encoding="utf-8")   # 寫一半
    monkeypatch.setattr(collector, "SNAPSHOT_READ_DELAY_S", 0.001)
    assert collector.read_snapshot(state)["overview_generated_at"] == iso(NOW)   # 回上一次的完好版本，不閃空
    path.unlink()
    assert collector.read_snapshot(state) == {}                                   # 找不到檔回 {}


@pytest.mark.skipif(os.name != "nt", reason="Windows 分享違規（msvcrt 位元組鎖）專屬")
def test_windows_locked_snapshot_read_falls_back(tmp_path: Path, monkeypatch):
    import msvcrt

    state = tmp_path / "state"
    collector.write_snapshot(state, {"generated_at": iso(NOW), "projects": [], "summary": {}})
    assert collector.read_snapshot(state)
    path = state / "cockpit" / "snapshot.json"
    monkeypatch.setattr(collector, "SNAPSHOT_READ_DELAY_S", 0.001)
    with open(path, "r+b") as f:
        size = path.stat().st_size
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, size)
        try:
            with pytest.raises(PermissionError):
                path.read_bytes()
            doc = collector.read_snapshot(state)
            assert doc.get("overview_generated_at") == iso(NOW)
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, size)
    # 拿著 snapshot.lock（寫入者的鎖）時，讀者照樣讀得到：鎖的是旁邊的 .lock 檔
    with collector.snapshot_lock(state):
        assert collector.read_snapshot(state).get("schema_version") == 2


# ---------------- 軸 A：R1 資料面修復 ----------------

def test_status_tags_drive_buckets_and_never_misfile_needs_me_as_settle(tmp_path: Path, monkeypatch):
    calls: list[str] = []
    replies = {
        "t-decide": "【等你決定】要選 A 還是 B\n細節",
        "t-stuck": "  【卡住】缺金鑰",
        "t-prog": "【進行中】還在跑",
        "t-done": "【完成待收尾】已推送 `abc1234`，[報告](/x/y.md)，.done 已寫",
        "t-main": "【完成待收尾】主線收尾",
        "t-none": "沒有標籤的頂層回覆",
    }

    def show(tid: str) -> str:
        calls.append(tid)
        return replies[tid]

    raw = [_thread("t-decide", "completed"), _thread("t-stuck", "idle"), _thread("t-prog", "completed"),
           _thread("t-done", "completed"), _thread("t-main", "idle"), _thread("t-none", "completed"),
           _thread("t-run", "running"), _thread("t-wait", "waiting")]
    cache = tmp_path / "cache.json"
    info = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw, t3_show_runner=show,
                                      mainline_ids={"t-main"}, tag_cache=cache)
    by = {t["thread_id"]: t for t in info["threads"]}
    assert len(info["threads"]) == 8                                   # 不再截斷 [:10]
    assert by["t-decide"]["status_tag"] == "【等你決定】" and by["t-decide"]["bucket"] == "needs_me"
    assert by["t-stuck"]["bucket"] == "needs_me" and by["t-prog"]["bucket"] == "in_progress"
    assert by["t-done"]["bucket"] == "harvestable" and by["t-done"]["deliverable_hint"] and by["t-done"]["done_marker"]
    assert by["t-main"]["bucket"] == "idle" and by["t-main"]["is_mainline"]       # 主線永不算可收尾
    assert by["t-none"]["bucket"] == "idle"                                         # 讀到了但沒標籤的頂層對話不猜
    assert info["waiting_count"] == 3 and info["tag_waiting_count"] == 2 and info["ready_to_settle_count"] == 1
    assert info["running_count"] == 1 and info["in_progress_count"] == 1
    assert {"pinned", "snoozed", "snoozed_until", "created_at"} <= set(by["t-done"])
    assert sorted(calls) == sorted(replies)                             # running／waiting 不讀標籤
    # (thread_id, updated_at) 快取：第二次不開子行程；updated_at 變了才重讀
    calls.clear()
    collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw, t3_show_runner=show, tag_cache=cache)
    assert calls == []
    raw2 = [dict(t) for t in raw]
    raw2[0]["updatedAt"] = iso(NOW)
    collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw2, t3_show_runner=show, tag_cache=cache)
    assert calls == ["t-decide"]


def test_injected_t3_runner_never_calls_real_t3_and_budget_defers(tmp_path: Path, monkeypatch):
    def boom(_tid):
        raise AssertionError("單元測試不能叫真的 t3 thread show")

    monkeypatch.setattr(collector, "_default_t3_show", boom)
    raw = [_thread("a", "completed"), _thread("b", "idle", parentThreadId="p")]
    info = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw)
    assert info["ready_to_settle_count"] == 2 and all(not t["tag_known"] for t in info["threads"])  # 舊規則回退
    spent = {"remaining": 0.0}
    info2 = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw, t3_show_runner=lambda _t: "【卡住】x",
                                       tag_budget=spent)
    assert info2["tags_deferred"] == 2 and info2["tags_fetched"] == 0


def test_collect_project_r1_blocked_parked_and_primary_url(short_tmp: Path):
    state = short_tmp / "s"
    _project(state, short_tmp, "Crit", now_extra="## 不滿意待改\n- [ ] 首屏太擠\n")
    _project(state, short_tmp, "Parked", now_extra="## 等你決定\n- 要不要改版\n")
    _project(state, short_tmp, "ParkedLive", now_extra="## 等你決定\n- x\n")
    _project(state, short_tmp, "Main", main_thread="m-main")
    _project(state, short_tmp, "Sub", main_thread="s-main")
    collector.save_config(state, {**collector.DEFAULT_CONFIG, "projects": [
        {"id": "Parked", "name": "Parked", "path": str(short_tmp / "Parked"), "parked": True},
        {"id": "ParkedLive", "name": "ParkedLive", "path": str(short_tmp / "ParkedLive"), "parked": True}]})
    threads = {
        "ParkedLive": [_thread("pl", "completed")],
        "Main": [_thread("m-main", "idle"), _thread("m-sub", "running")],
        "Sub": [_thread("s-main", "idle"), _thread("s-wait", "completed")],
    }
    replies = {"pl": "【等你決定】要你拍板", "m-main": "【進行中】", "s-main": "【進行中】", "s-wait": "【卡住】缺權限"}
    ov = collector.collect_overview(state, now=NOW, default_repo_root=None,
                                    t3_runner=lambda p: threads.get(p.name, []), t3_show_runner=replies.get)
    by = {p["id"]: p for p in ov["projects"]}
    assert by["Crit"]["lane"] != "blocked_on_me" and by["Crit"]["health"] == "refining"     # R1-2
    assert by["Parked"]["lane"] == "parked"                                                  # 停泊蓋過 NOW.md 文字理由
    assert by["ParkedLive"]["lane"] == "blocked_on_me"                                       # P2-A5：末句等你決定蓋過停泊
    assert by["Main"]["primary_t3_url"].endswith("/m-main") and by["Main"]["primary_t3_reason"] == "mainline"
    assert by["Sub"]["primary_t3_url"].endswith("/s-wait") and by["Sub"]["primary_t3_reason"] == "waiting_thread"
    assert by["Sub"]["mainline"]["thread_id"] == "s-main" and by["Sub"]["mainline"]["source"] == "now_md"


# ---------------- 主線 sidecar、pin_drift、GC dry-run、病態單 ----------------

def test_extract_thread_id_and_sidecar_priority(tmp_path: Path):
    assert threads_gov.extract_thread_id("[x](t3-thread://v2/0847/9bc5e4f5-5cc5)") == "9bc5e4f5-5cc5"
    assert threads_gov.extract_thread_id("https://app.t3.codes/threads/env/mcp%3Alaunch%3Aabc") == "mcp:launch:abc"
    assert threads_gov.extract_thread_id("t3://thread/abc") == "abc"
    assert threads_gov.extract_thread_id("javascript:alert(1)") == ""
    state = tmp_path / "state"
    m = threads_gov.mainline_map(state, {"P": "t3-thread://v2/e/from-now"})
    assert m["p"]["thread_id"] == "from-now" and m["p"]["source"] == "now_md"
    threads_gov.register_mainline(state, "P", "explicit-id", now=NOW)
    m = threads_gov.mainline_map(state, {"P": "t3-thread://v2/e/from-now"})
    assert m["p"]["thread_id"] == "explicit-id" and m["p"]["source"] == "sidecar"        # 顯式登記優先
    assert threads_gov.all_mainline_ids(state, {"P": "t3-thread://v2/e/from-now"}) == {"explicit-id", "from-now"}
    with pytest.raises(ValueError):
        threads_gov.register_mainline(state, "../evil", "x1")


def test_gc_dry_run_mainline_is_100_percent_immune(tmp_path: Path):
    state = tmp_path / "state"
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=30)), "project": "P", "instance": "claudeAgent"}) + "\n",
                   encoding="utf-8")
    base = {"settled": False, "pinned": False, "snoozed": False, "open_pr_count": 0, "status": "completed",
            "status_tag": "【完成待收尾】", "provider_instance_id": "claudeAgent", "deliverable_hint": True, "done_marker": True,
            "created_at": iso(NOW - timedelta(hours=2)), "updated_at": iso(NOW - timedelta(hours=1))}
    threads = [
        {**base, "thread_id": "main-now", "title": "NOW.md 主線（掉 pin＋完成待收尾）"},
        {**base, "thread_id": "main-side", "title": "sidecar 主線"},
        {**base, "thread_id": "ok", "title": "可收"},
        {**base, "thread_id": "nolog", "title": "沒有委派紀錄", "provider_instance_id": "other"},
        {**base, "thread_id": "pinned", "pinned": True},
        {**base, "thread_id": "snoozed", "snoozed": True},
        {**base, "thread_id": "pr", "open_pr_count": 1},
        {**base, "thread_id": "sched", "schedule_hint": True},
        {**base, "thread_id": "bg", "pending_background_tasks": 1},
        {**base, "thread_id": "prog", "status_tag": "【進行中】"},
    ]
    threads_gov.register_mainline(state, "P", "main-side")
    projects = [{"id": "P", "name": "P", "t3": {"threads": threads}, "now": {"main_thread": "[m](t3-thread://v2/e/main-now)"}}]
    ids = threads_gov.all_mainline_ids(state, {"P": "[m](t3-thread://v2/e/main-now)"})
    res = threads_gov.evaluate_gc_dry_run(projects, ids, now=NOW, log_path=log)
    got = {g["thread_id"]: g for g in res["proposals"]}
    assert set(got) == {"ok", "nolog"} and res["excluded_mainlines"] == 2 and res["executed"] is False
    assert got["ok"]["artifacts_verified"] is True and got["nolog"]["artifacts_verified"] is False
    assert "log.jsonl" in got["nolog"]["artifacts_reason"]
    # 主線掉 pin 也進 pin_drift
    mains = threads_gov.mainline_map(state, {"P": "[m](t3-thread://v2/e/main-now)"})
    drift = threads_gov.pin_drift([{"id": "P", "name": "P", "t3": {"threads": threads}}], mains)
    assert [d["thread_id"] for d in drift] == ["main-side"]


def test_detect_sick_threads():
    threads = [
        {"thread_id": "big", "status": "failed", "item_count": 1500, "updated_at": iso(NOW - timedelta(hours=1))},
        {"thread_id": "stall", "status": "interrupted", "item_count": 5, "updated_at": iso(NOW - timedelta(hours=30))},
        {"thread_id": "fresh", "status": "failed", "item_count": 5, "updated_at": iso(NOW - timedelta(hours=1))},
        {"thread_id": "fine", "status": "completed", "item_count": 5000, "updated_at": iso(NOW - timedelta(hours=50))},
    ]
    sick = threads_gov.detect_sick_threads([{"id": "P", "name": "P", "t3": {"threads": threads}}], overload_items=1000, now=NOW)
    assert {s["thread_id"] for s in sick} == {"big", "stall"} and all(s["kind"] == "sick" for s in sick)


# ---------------- snapshot v2 契約（對齊 t3-deskcat warroom.rs／warroom.mjs） ----------------

def test_snapshot_v2_contract_matches_deskcat(short_tmp: Path):
    state = short_tmp / "s"
    _project(state, short_tmp, "Alpha", main_thread="a-main")
    _project(state, short_tmp, "Beta")
    threads = {"Alpha": [_thread("a-main", "waiting", updated=NOW - timedelta(hours=3), pinned=False),
                         _thread("a-run", "running"),
                         _thread("a-done", "completed", parentThreadId="a-main", link="javascript:alert(1)")],
               "Beta": [_thread("b-decide", "completed", updated=NOW - timedelta(hours=5)),
                        _thread("b-sick", "failed", itemCount=2000)]}
    replies = {"a-done": "【完成待收尾】ok", "b-decide": "【等你決定】選方案"}
    ov = collector.collect_overview(state, now=NOW, default_repo_root=None,
                                    t3_runner=lambda p: threads.get(p.name, []), t3_show_runner=replies.get)
    collector.write_snapshot(state, ov)
    doc = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert doc["schema_version"] == 2
    for key in ("projects", "summary", "generated_at", "overview_generated_at", "settings", "runtime"):   # v1 欄位完整保留
        assert key in doc
    for key in ("attention_queue", "running_threads", "sick_threads", "pin_drift", "gc_proposals"):
        assert isinstance(doc[key], list), key
    for it in doc["attention_queue"] + doc["running_threads"]:
        assert set(it) == DESKCAT_ITEM_KEYS, set(it) ^ DESKCAT_ITEM_KEYS
        assert it["kind"] in ("needs_me", "harvestable", "sick", "running")
        assert it["open_url"] is None or collector.safe_open_url(it["open_url"]) == it["open_url"]
    kinds = [(it["kind"], it["thread_id"]) for it in doc["attention_queue"]]
    # 輪到你（等最久的在前）→ 可收割 → 病態
    assert kinds == [("needs_me", "b-decide"), ("needs_me", "a-main"), ("harvestable", "a-done"), ("sick", "b-sick")]
    assert doc["attention_queue"][1]["is_mainline"] is True
    assert doc["attention_queue"][2]["open_url"] == "https://app.t3.codes/threads/env/a-main"   # javascript: 被擋，退回專案主線連結
    assert [r["thread_id"] for r in doc["running_threads"]] == ["a-run"]
    assert [d["thread_id"] for d in doc["pin_drift"]] == ["a-main"]
    warroom_rs_env = os.environ.get("OMNIKIT_DESKCAT_WARROOM_RS", "").strip()
    if warroom_rs_env and Path(warroom_rs_env).is_file():   # 明確提供對方 repo 路徑時，加驗 Rust struct 欄位
        body = re.search(r"pub struct WarRoomItem \{(.*?)\}", Path(warroom_rs_env).read_text(encoding="utf-8"), re.DOTALL).group(1)
        assert set(re.findall(r"pub (\w+):", body)) == DESKCAT_ITEM_KEYS


def test_safe_open_url_allowlist():
    for ok in ("https://app.t3.codes/threads/e/t1", "http://127.0.0.1:3773/x", "http://localhost", "t3://thread/a", "t3-thread://v2/e/t"):
        assert collector.safe_open_url(ok) == ok
    for bad in ("javascript:alert(1)", "file:///C:/x", "http://example.com", "http://127.0.0.1.evil.com/", "http://localhost@evil.com",
                "https://evil.com/threads/x", "t3://", "https://app.t3.codes/ x", "", None):
        assert collector.safe_open_url(bad) is None


def test_collector_write_snapshot_cli_real_run(tmp_path: Path):
    """真跑 `collector.py --write-snapshot --state <tmp> --json`（DeskCat [刷新] 的同一個入口）。"""
    state = tmp_path / "state"
    env = {**os.environ, "OMNIKIT_STATE_DIR": str(state), "PYTHONUTF8": "1"}
    r = subprocess.run(check=False, args=[sys.executable, str(ROOT / "engine" / "cockpit" / "collector.py"), "--write-snapshot",
                        "--state", str(state), "--json", "--no-tags"],
                       capture_output=True, text=True, encoding="utf-8", timeout=120, env=env, cwd=str(ROOT / "engine" / "cockpit"))
    assert r.returncode == 0, r.stderr
    summary = json.loads(r.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True and summary["schema_version"] == 2
    doc = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert doc["schema_version"] == 2 and "attention_queue" in doc and "projects" in doc


# ---------------- 軸 C：11 實例零錯帳 ----------------

def _eleven(owner_missing: str | None = None):
    import accounts

    ids = ["antigravity_ryan", "antigravity_kanny163", "antigravity_km0529", "antigravity_stk608", "antigravity_stk824",
           "antigravity_itri", "antigravity_ava", "antigravity_kai", "antigravity_lk519", "antigravity_1102kj", "antigravity_ka924"]
    t3 = {i: {"driver": "antigravity", "label": i, "enabled": True, "auth_mode": None} for i in ids}
    inst = {i: {"driver": "antigravity", "classes": [], "owner": "self"} for i in ids}
    inst["antigravity_ryan"] = {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "2026-12-01"}
    if owner_missing:
        inst[owner_missing] = {k: v for k, v in inst[owner_missing].items() if k != "owner"}
    terms = accounts.load_terms(ROOT / "data")
    return accounts.registry(t3, {"instances": inst}, terms), {"instances": inst}


def test_eleven_antigravity_instances_owner_and_agy_cli_binding():
    import account_pool
    import accounts

    rows, mine = _eleven()
    by = accounts.by_id(rows)
    assert len([r for r in rows if r["driver"] == "antigravity"]) == 11
    assert by["antigravity_ryan"]["auto"][0] and not any(r["problems"] for r in rows)
    assert all(not by[i]["auto"][0] for i in by if i != "antigravity_ryan")                  # 1A 手動不自動派
    assert account_pool.agy_cli_target(rows, mine) is None                                  # 多個實例、沒標 agy_cli：不猜
    mine["instances"]["antigravity_kai"]["agy_cli"] = True
    assert account_pool.agy_cli_target(rows, mine) == "antigravity_kai"
    # 缺 owner 的 Antigravity 實例：拒用並列問題，即使有 classes 與 tos_ack
    rows2, _mine2 = _eleven(owner_missing="antigravity_ryan")
    r = accounts.by_id(rows2)["antigravity_ryan"]
    assert not r["auto"][0] and "owner: self" in r["auto"][1] and any("owner: self" in p for p in r["problems"])


def test_refresh_agy_cli_refuses_when_unbound(tmp_path: Path, monkeypatch, capsys):
    import account_pool
    import accounts
    import dispatch

    rows, mine = _eleven()
    calls = []
    monkeypatch.setattr(dispatch, "context", lambda **_k: (ROOT / "data", tmp_path / "state", "ryan", tmp_path / "prof"))
    monkeypatch.setattr(dispatch, "personal", lambda _f: mine)
    monkeypatch.setattr(accounts, "t3_instances", lambda *_a, **_k: {r["id"]: {"driver": "antigravity", "label": r["id"],
                                                                             "enabled": True, "auth_mode": None} for r in rows})
    monkeypatch.setattr(account_pool, "refresh_agy_usage", lambda *a, **k: calls.append(a) or {"ok": True})
    rc = account_pool.main(["usage", "--refresh-agy", "--json"])
    assert rc == 2 and calls == [] and "未綁定" in capsys.readouterr().err


def test_agy_bucket_status_unknown_vs_exhausted_and_failover_fields():
    import account_pool

    no_ts = account_pool._agy_bucket_status({"source": "agy_usage", "buckets": {"gemini": {"weekly_remaining_pct": 0}}}, "gemini", NOW)
    assert no_ts["stale"] is True and no_ts["exhausted"] is False and no_ts["quota_state"] == "unknown"
    bad_ts = account_pool._agy_bucket_status({"fetched_at": "not-a-date", "buckets": {"gemini": {"five_hour_remaining_pct": 0}}}, "gemini", NOW)
    assert bad_ts["stale"] and not bad_ts["exhausted"]
    old = account_pool._agy_bucket_status({"source": "t3_cache", "fetched_at": iso(NOW - timedelta(hours=40)),
                                           "buckets": {"gemini": {"weekly_remaining_pct": 0}}}, "gemini", NOW)
    assert old["stale"] and not old["exhausted"] and "T3 快取已過期" in old["text"] and old["quota_state"] == "unknown"
    fresh0 = account_pool._agy_bucket_status({"source": "agy_usage", "fetched_at": iso(NOW - timedelta(minutes=5)),
                                              "buckets": {"gemini": {"weekly_remaining_pct": 0}}}, "gemini", NOW)
    assert fresh0["exhausted"] and fresh0["quota_state"] == "known_exhausted"
    fresh = account_pool._agy_bucket_status({"source": "agy_usage", "fetched_at": iso(NOW - timedelta(minutes=5)),
                                             "buckets": {"gemini": {"weekly_remaining_pct": 40}}}, "gemini", NOW)
    assert fresh["quota_state"] == "known_available" and not fresh["exhausted"]
    import dispatch
    import profiles

    rows, mine = _eleven()
    pol = dispatch.policy(profiles.DATA)
    plan = account_pool.failover_plan(pol, mine, rows, {}, [], now=NOW, home=Path("Z:/no-such-home"))
    for st in plan["steps"]:
        assert "dispatch_allowed" in st and "status" in st
        if st["stage"].startswith("antigravity_"):
            assert st["quota_state"] in ("known_available", "known_exhausted", "unknown")
    manual = next(s for s in plan["steps"] if s["stage"] == "prompt_manual_switch")["manual_accounts"]
    assert len(manual) == 10 and all(m["dispatch_allowed"] is False and m["quota_state"] == "unknown" for m in manual)


# ---------------- 軸 B：kit.py next 與 warroom_hook 靜默隔離 ----------------

def _snapshot_doc(proj_path: Path, *, made: datetime) -> dict:
    item = {"project_id": "P", "project_name": "Proj", "is_mainline": False, "status_tag": "", "reason": "r",
            "provider_instance_id": "claudeAgent", "model": "claude-opus-5-5", "open_url": None}
    return {"schema_version": 2, "generated_at": iso(made), "overview_generated_at": iso(made),
            "projects": [{"id": "P", "name": "Proj", "path": str(proj_path)}],
            "attention_queue": [{**item, "kind": "harvestable", "thread_id": "h", "title": "收", "updated_at": iso(made)},
                                {**item, "kind": "needs_me", "thread_id": "n", "title": "決定", "status_tag": "【等你決定】",
                                 "updated_at": iso(made)}],
            "running_threads": [{**item, "kind": "running", "thread_id": "r", "title": "跑", "updated_at": iso(made)}],
            "sick_threads": [], "pin_drift": [], "gc_proposals": [], "gc_summary": {"excluded_mainlines": 2}}


def test_kit_next_cli(tmp_path: Path):
    state = tmp_path / "state"
    kit = [sys.executable, "-X", "utf8", str(SCRIPTS / "kit.py"), "--state-dir", str(state)]
    env = {**os.environ, "PYTHONUTF8": "1", "OMNIKIT_STATE_DIR": str(state)}
    r = subprocess.run(check=False, args=[*kit, "next"], capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r.returncode == 1 and "還沒有 snapshot.json" in r.stdout and not state.exists()
    (state / "cockpit").mkdir(parents=True)
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(_snapshot_doc(tmp_path, made=datetime.now(UTC))), encoding="utf-8")
    r = subprocess.run(check=False, args=[*kit, "next", "--json"], capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    view = json.loads(r.stdout)
    assert [x["thread_id"] for x in view["items"]] == ["n", "h", "r"]
    assert all("quota" in x for x in view["items"])
    r = subprocess.run(check=False, args=[*kit, "next", "--gc-dry-run"], capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert "排除主線 2 條" in r.stdout and "推薦" not in r.stdout
    r = subprocess.run(check=False, args=[*kit, "next", "--register-mainline", "P", "https://app.t3.codes/threads/e/m%3A1"],
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    assert json.loads((state / "cockpit" / "threads.json").read_text(encoding="utf-8"))["mainlines"]["P"]["thread_id"] == "m:1"


def _hook(stdin: dict | str, env: dict) -> bytes:
    data = stdin if isinstance(stdin, str) else json.dumps(stdin)
    r = subprocess.run(check=False, args=[sys.executable, str(SCRIPTS / "warroom_hook.py")], input=data.encode("utf-8"),
                       capture_output=True, env=env, timeout=30)
    assert r.returncode == 0
    return r.stdout


def test_warroom_hook_silent_isolation_and_output(tmp_path: Path):
    state = tmp_path / "state"
    proj = Path.home() / "omnikit-m1-test-not-created"     # 已登記專案不能在暫存目錄底下（暫存目錄一律靜默）
    env = {**{k: v for k, v in os.environ.items() if k not in ("OMNIKIT_WARROOM_HOOK", "OMNIKIT_MEM")},
           "OMNIKIT_STATE_DIR": str(state)}
    start = {"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)}
    assert _hook(start, env) == b""                                                   # 沒有快照
    (state / "cockpit").mkdir(parents=True)
    snap = state / "cockpit" / "snapshot.json"
    snap.write_text(json.dumps(_snapshot_doc(proj, made=datetime.now(UTC))), encoding="utf-8")
    out = _hook(start, env)
    assert 0 < len(out) <= 600
    ctx = json.loads(out.decode("utf-8"))["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart" and "輪到你" in ctx["additionalContext"]
    assert _hook(start, {**env, "OMNIKIT_WARROOM_HOOK": "off"}) == b""
    assert _hook(start, {**env, "OMNIKIT_MEM": "off"}) == b""
    assert _hook({**start, "cwd": str(tmp_path)}, env) == b""                         # 暫存目錄（盲審隔離）
    assert _hook({**start, "cwd": str(Path.home() / "unregistered-dir")}, env) == b""  # 未登記目錄
    assert _hook({**start, "agent_id": "sub-1"}, env) == b""                            # 子代理
    assert _hook("garbage", env) == b""
    snap.write_text(json.dumps(_snapshot_doc(proj, made=datetime.now(UTC) - timedelta(hours=25))), encoding="utf-8")
    assert _hook(start, env) == b""                                                   # 逾 24 小時
    snap.write_text("{broken", encoding="utf-8")
    assert _hook(start, env) == b""                                                   # 損毀


def test_warroom_hook_is_wired_into_claude_plugin():
    import claude_allow
    import hook_python

    assert ("SessionStart", "warroom_hook.py", 10) in claude_allow.HOOKS
    assert claude_allow.HOOK_NAMES["warroom_hook.py"]
    assert hook_python.stdlib_only(SCRIPTS / "warroom_hook.py")
