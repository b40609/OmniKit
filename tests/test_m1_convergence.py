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
    done_file = tmp_path / "task.done"
    done_file.write_text("done\n", encoding="utf-8")
    report_file = tmp_path / "report.md"
    report_file.write_text("# report\n", encoding="utf-8")
    replies = {
        "t-decide": "【等你決定】要選 A 還是 B\n細節",
        "t-stuck": "  【卡住】缺金鑰",
        "t-prog": "【進行中】還在跑",
        "t-done": f"【完成待收尾】已推送 `abc1234`，[報告]({report_file.name})，完成標記 {done_file.name}",
        "t-fake-done": "【完成待收尾】 no .done yet; background [reference](https://example.invalid/)",
        "t-main": "【完成待收尾】主線收尾",
        "t-none": "沒有標籤的頂層回覆",
    }

    def show(tid: str) -> str:
        calls.append(tid)
        return replies[tid]

    raw = [_thread("t-decide", "completed"), _thread("t-stuck", "idle"), _thread("t-prog", "completed"),
           _thread("t-done", "completed", openPullRequestCount=0),
           _thread("t-fake-done", "completed"),
           _thread("t-main", "idle"), _thread("t-none", "completed"),
           _thread("t-run", "running"), _thread("t-wait", "waiting")]
    cache = tmp_path / "cache.json"
    info = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw, t3_show_runner=show,
                                      mainline_ids={"t-main"}, tag_cache=cache)
    by = {t["thread_id"]: t for t in info["threads"]}
    assert len(info["threads"]) == 9                                   # 不再截斷 [:10]
    assert by["t-decide"]["status_tag"] == "【等你決定】" and by["t-decide"]["bucket"] == "needs_me"
    assert by["t-stuck"]["bucket"] == "needs_me" and by["t-prog"]["bucket"] == "in_progress"
    assert by["t-done"]["bucket"] == "harvestable" and by["t-done"]["deliverable_hint"] and by["t-done"]["done_marker"]
    assert by["t-done"]["open_pr_count"] == 0
    # P1-2：不可把 'no .done yet' 與 example.invalid 背景參考當成有效工件；未知 PR 數不得偽裝為 0
    assert by["t-fake-done"]["deliverable_hint"] is False and by["t-fake-done"]["done_marker"] is False
    assert by["t-fake-done"]["open_pr_count"] is None
    assert by["t-main"]["bucket"] == "idle" and by["t-main"]["is_mainline"]       # 主線永不算可收尾
    assert by["t-none"]["bucket"] == "idle"                                         # 讀到了但沒標籤的頂層對話不猜
    assert info["waiting_count"] == 3 and info["tag_waiting_count"] == 2 and info["ready_to_settle_count"] == 2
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
    _project(state, short_tmp, "Indep", main_thread="i-main")
    collector.save_config(state, {**collector.DEFAULT_CONFIG, "projects": [
        {"id": "Parked", "name": "Parked", "path": str(short_tmp / "Parked"), "parked": True},
        {"id": "ParkedLive", "name": "ParkedLive", "path": str(short_tmp / "ParkedLive"), "parked": True}]})
    threads = {
        "ParkedLive": [_thread("pl", "completed")],
        "Main": [_thread("m-main", "idle"), _thread("m-sub", "running")],
        "Sub": [_thread("s-main", "idle"), _thread("s-wait", "completed", parentThreadId="s-main")],
        # P2-2：較早的獨立非子單等待對話不得當成子單覆蓋主線連結
        "Indep": [_thread("i-main", "idle", updated=NOW - timedelta(minutes=10)),
                  _thread("i-other", "waiting", updated=NOW - timedelta(hours=3))],
    }
    replies = {"pl": "【等你決定】要你拍板", "m-main": "【進行中】", "s-main": "【進行中】",
               "s-wait": "【卡住】缺權限", "i-main": "【進行中】"}
    ov = collector.collect_overview(state, now=NOW, default_repo_root=None,
                                    t3_runner=lambda p: threads.get(p.name, []), t3_show_runner=replies.get)
    by = {p["id"]: p for p in ov["projects"]}
    assert by["Crit"]["lane"] != "blocked_on_me" and by["Crit"]["health"] == "refining"     # R1-2
    assert by["Parked"]["lane"] == "parked"                                                  # 停泊蓋過 NOW.md 文字理由
    assert by["ParkedLive"]["lane"] == "blocked_on_me"                                       # P2-A5：末句等你決定蓋過停泊
    assert by["Main"]["primary_t3_url"].endswith("/m-main") and by["Main"]["primary_t3_reason"] == "mainline"
    assert by["Sub"]["primary_t3_url"].endswith("/s-wait") and by["Sub"]["primary_t3_reason"] == "waiting_thread"
    assert by["Sub"]["mainline"]["thread_id"] == "s-main" and by["Sub"]["mainline"]["source"] == "now_md"
    assert by["Indep"]["primary_t3_url"].endswith("/i-main") and by["Indep"]["primary_t3_reason"] == "mainline"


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
    done_file = tmp_path / "ok.done"
    done_file.write_text("ok\n", encoding="utf-8")
    # 寫入 ok 的精確 thread_id 紀錄，以及同專案同實例的另一條無關對話紀錄（不可替 other-thread 背書）
    log.write_text(
        json.dumps({"ts": iso(NOW - timedelta(minutes=30)), "project": "P", "instance": "claudeAgent", "thread_id": "ok"}) + "\n"
        + json.dumps({"ts": iso(NOW - timedelta(minutes=25)), "project": "P", "instance": "claudeAgent", "thread_id": "unrelated"}) + "\n",
        encoding="utf-8",
    )
    base = {"settled": False, "pinned": False, "snoozed": False, "open_pr_count": 0, "status": "completed",
            "status_tag": "【完成待收尾】", "provider_instance_id": "claudeAgent", "deliverable_hint": True,
            "done_marker": True, "done_marker_path": str(done_file),
            "created_at": iso(NOW - timedelta(hours=2)), "updated_at": iso(NOW - timedelta(hours=1))}
    threads = [
        {**base, "thread_id": "main-now", "title": "NOW.md 主線（掉 pin＋完成待收尾）"},
        {**base, "thread_id": "main-side", "title": "sidecar 主線"},
        {**base, "thread_id": "ok", "title": "可收"},
        {**base, "thread_id": "nolog", "title": "同專案同實例但沒自己紀錄"},
        {**base, "thread_id": "unknown-pr", "open_pr_count": None},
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
    assert "unknown-pr" not in got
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

    mine["instances"]["antigravity_ryan"]["agy_cli"] = True
    for cli in (account_pool, dispatch):
        assert cli.main(["usage", "--refresh-agy", "--json"]) == 0
        output = capsys.readouterr()
        assert "refreshed_agy" not in output.out
        assert output.err == ""
    assert not calls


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


def test_warroom_hook_is_wired_into_claude_plugin(tmp_path: Path):
    import claude_allow
    import doctor
    import hook_python
    import sync

    assert ("SessionStart", "warroom_hook.py", 10) in claude_allow.HOOKS
    assert claude_allow.HOOK_NAMES["warroom_hook.py"]
    assert hook_python.stdlib_only(SCRIPTS / "warroom_hook.py")
    # P2-6：doctor 必須檢查實際安裝並啟用於 Claude 設定目錄的 hook（空目錄即使有來源檔仍判 WARN，畸形 JSON 不拋錯）
    state = tmp_path / "state"
    cdir = tmp_path / "claude_home"
    cdir.mkdir(parents=True)
    rows_uninstalled = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_uninstalled if "warroom_hook.py" in r["item"])["status"] == doctor.WARN
    sync.build_claude_marketplace(state, ROOT, {})
    # 僅有 marketplace 來源檔、Claude 設定目錄仍空 → 必判 WARN
    rows_src_only = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_src_only if "warroom_hook.py" in r["item"])["status"] == doctor.WARN
    # 畸形 hooks.json（{"hooks": [1]}）不得拋 AttributeError，應判 WARN
    plug_hooks = state / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json"
    orig_txt = plug_hooks.read_text(encoding="utf-8")
    plug_hooks.write_text('{"hooks": [1]}', encoding="utf-8")
    rows_bad = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_bad if "warroom_hook.py" in r["item"])["status"] == doctor.WARN
    plug_hooks.write_text(orig_txt, encoding="utf-8")
    # 在 Claude 設定目錄實際啟用薄 plugin 後判 OK
    (cdir / "settings.json").write_text(json.dumps({"enabledPlugins": {sync.PLUGIN_ID: True}}), encoding="utf-8")
    rows_installed = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_installed if "warroom_hook.py" in r["item"])["status"] == doctor.OK


# ---------------- R1 跨家審查（Kai GPT-6.2-Sol high）5 P1 + 7 P2 防回歸測試 ----------------

def test_r1_p1_1_register_mainline_filters_existing_snapshot_and_protects_corrupt_sidecar(tmp_path: Path):
    """P1-1：登記主線後立刻讀舊快照，m1 從 gc_proposals 與 attention_queue.harvestable 消失；
    sidecar 讀失敗時拒絕覆寫原檔並暫停 GC 提案。"""
    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    snap = {
        "schema_version": 2,
        "generated_at": iso(NOW),
        "overview_generated_at": iso(NOW),
        "projects": [{"id": "P", "name": "P", "path": str(tmp_path), "t3": {"threads": [
            {"thread_id": "m1", "title": "main1", "pinned": False, "status": "completed", "status_tag": "【完成待收尾】"},
            {"thread_id": "c1", "title": "child1", "pinned": False, "status": "completed", "status_tag": "【完成待收尾】"},
        ]}}],
        "attention_queue": [
            {"kind": "harvestable", "project_id": "P", "project_name": "P", "thread_id": "m1", "title": "main1",
             "is_mainline": False, "status_tag": "【完成待收尾】", "reason": "done", "provider_instance_id": "claudeAgent",
             "model": "claude-opus-5-5", "updated_at": iso(NOW), "open_url": None},
            {"kind": "harvestable", "project_id": "P", "project_name": "P", "thread_id": "c1", "title": "child1",
             "is_mainline": False, "status_tag": "【完成待收尾】", "reason": "done", "provider_instance_id": "claudeAgent",
             "model": "claude-opus-5-5", "updated_at": iso(NOW), "open_url": None},
        ],
        "running_threads": [], "sick_threads": [], "pin_drift": [],
        "gc_proposals": [
            {"kind": "gc_proposal", "project_id": "P", "project_name": "P", "thread_id": "m1", "title": "main1",
             "artifacts_verified": False, "artifacts_reason": "x"},
            {"kind": "gc_proposal", "project_id": "P", "project_name": "P", "thread_id": "c1", "title": "child1",
             "artifacts_verified": False, "artifacts_reason": "x"},
        ],
        "gc_summary": {"excluded_mainlines": 0, "checked": 2, "executed": False},
    }
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    kit_cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "kit.py"), "--state-dir", str(state)]
    env = {**os.environ, "PYTHONUTF8": "1", "OMNIKIT_STATE_DIR": str(state)}
    r1 = subprocess.run(check=False, args=[*kit_cmd, "next", "--register-mainline", "P", "m1"],
                        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r1.returncode == 0, r1.stderr
    r2 = subprocess.run(check=False, args=[*kit_cmd, "next", "--gc-dry-run", "--json"],
                        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r2.returncode == 0, r2.stderr
    view = json.loads(r2.stdout)
    assert [g["thread_id"] for g in view["gc_proposals"]] == ["c1"]
    assert [x["thread_id"] for x in view["attention_queue"]["harvestable"]] == ["c1"]
    assert [x["thread_id"] for x in view["items"]] == ["c1"]
    assert view["total"]["harvestable"] == 1
    assert [d["thread_id"] for d in view["pin_drift"]] == ["m1"]

    # 模擬 sidecar 損毀：登記 q1 必須失敗且保留原檔；GC 提案必須暫停為空
    sidecar = state / "cockpit" / "threads.json"
    broken = "{corrupt-sidecar-keep-me"
    sidecar.write_text(broken, encoding="utf-8")
    r3 = subprocess.run(check=False, args=[*kit_cmd, "next", "--register-mainline", "Q", "q1"],
                        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r3.returncode == 2 and sidecar.read_text(encoding="utf-8") == broken
    r4 = subprocess.run(check=False, args=[*kit_cmd, "next", "--gc-dry-run", "--json"],
                        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r4.returncode == 0
    view_broken = json.loads(r4.stdout)
    assert view_broken["gc_proposals"] == [] and view_broken["gc_summary"]["paused"] is True
    assert view_broken.get("sidecar_error")


def test_r1_p1_2_gc_artifacts_reject_false_positives_and_unknown_pr(tmp_path: Path):
    """P1-2：同專案別條對話紀錄＋'no .done yet; background [reference](https://example.invalid/)' 不可誤判工件齊備。"""
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=10)), "project": "P",
                               "instance": "claudeAgent", "thread_id": "other-thread"}) + "\n", encoding="utf-8")
    raw_unknown_pr = [_thread("t-bad", "completed")]
    raw_zero_pr = [_thread("t-bad", "completed", openPullRequestCount=0)]
    reply = "【完成待收尾】 no .done yet; background [reference](https://example.invalid/)"

    info_u = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw_unknown_pr, t3_show_runner=lambda _t: reply)
    gc_u = threads_gov.evaluate_gc_dry_run([{"id": "P", "name": "P", "t3": info_u}], set(), now=NOW, log_path=log)
    assert gc_u["proposals"] == []  # 未知 PR 數不得進提案

    info_z = collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: raw_zero_pr, t3_show_runner=lambda _t: reply)
    gc_z = threads_gov.evaluate_gc_dry_run([{"id": "P", "name": "P", "t3": info_z}], set(), now=NOW, log_path=log)
    assert len(gc_z["proposals"]) == 1
    p = gc_z["proposals"][0]
    assert p["artifacts_verified"] is False
    assert p["artifacts"] == {"log_entry": False, "deliverable": False, "done_marker": False}


def test_r1_p1_3_snapshot_timezone_partial_runtime_and_first_runtime_v2(tmp_path: Path):
    """P1-3：跨時區 UTC 比較、同時間戳部分更新保留 runtime.projects、缺時間戳不覆蓋、首次只寫 runtime 補齊 v2 契約。"""
    state = tmp_path / "state"
    # 1. 首次只寫 runtime（無 overview）仍符合 schema v2 必要欄位
    rt1 = {"generated_at": "2026-12-01T10:00:00+08:00", "projects": {"A": {"services": [], "v": 1}}}
    collector.write_snapshot(state, runtime=rt1)
    d1 = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert d1["schema_version"] == 2
    for key in ("projects", "summary", "attention_queue", "running_threads", "sick_threads", "pin_drift", "gc_proposals", "gc_summary"):
        assert key in d1, key

    # 2. 寫晚一小時但字串較小的 UTC 時間（03:00+00:00 = 11:00+08:00 > 10:00+08:00）必須更新成功
    rt2 = {"generated_at": "2026-12-01T03:00:00+00:00", "projects": {"A": {"services": [], "v": 2}}}
    collector.write_snapshot(state, runtime=rt2)
    d2 = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert d2["runtime"]["projects"]["A"]["v"] == 2 and d2["runtime"]["generated_at"] == "2026-12-01T03:00:00+00:00"

    # 3. 缺時間戳的新 runtime 不得覆蓋有合法時間戳的舊 runtime
    collector.write_snapshot(state, runtime={"projects": {"A": {"v": 99}}})
    d3 = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert d3["runtime"]["projects"]["A"]["v"] == 2

    # 4. 同時間戳的部分更新（如 overview.runtime 剝掉 projects）不可刪掉既有 runtime.projects
    ov_partial = {"generated_at": "2026-12-01T03:00:00+00:00", "projects": [{"id": "A"}], "summary": {},
                  "runtime": {"generated_at": "2026-12-01T03:00:00+00:00", "wake_grace_active": False}}
    collector.write_snapshot(state, ov_partial)
    d4 = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert d4["runtime"]["projects"]["A"]["v"] == 2


def test_r1_p1_4_safe_open_url_strict_parsing():
    """P1-4：拒絕 userinfo 外部主機、空埠號、非法埠號、反斜線、空 T3 URI。"""
    for bad in (
        "http://localhost:80@evil.example/t",
        "http://127.0.0.1:80@evil.example/t",
        "http://localhost:/t",
        "http://localhost:99999/t",
        "http://localhost:abc/t",
        "https://app.t3.codes/",
        "https://app.t3.codes:99999/threads/a",
        "https://app.t3.codes@evil.example/threads/a",
        "t3:///",
        "t3-thread:///",
        "t3://thread",
        "t3://thread/..",
        "http://localhost\\evil",
        "http://127.0.0.1/a\nb",
    ):
        assert collector.safe_open_url(bad) is None, bad


def test_r1_p1_5_agy_refresh_rejects_non_agy_unknown_and_non_self(tmp_path: Path, monkeypatch, capsys):
    """P1-5：agy_cli: true 標在 Claude 實例、或 --agy-instance 指向非 Antigravity／未登記／非本人皆拒用。"""
    import account_pool
    import accounts
    import dispatch

    rows, mine = _eleven()
    rows.append({"id": "claude_a", "driver": "claudeAgent", "owner": "self", "in_t3": True, "auto": (True, "")})
    mine["instances"]["claude_a"] = {"driver": "claudeAgent", "owner": "self", "agy_cli": True}
    assert account_pool.agy_cli_target(rows, mine) is None

    calls = []
    monkeypatch.setattr(dispatch, "context", lambda **_k: (ROOT / "data", tmp_path / "state", "ryan", tmp_path / "prof"))
    monkeypatch.setattr(dispatch, "personal", lambda _f: mine)
    monkeypatch.setattr(accounts, "t3_instances", lambda *_a, **_k: {
        r["id"]: {"driver": r["driver"], "label": r["id"], "enabled": True, "auth_mode": None} for r in rows
    })
    monkeypatch.setattr(account_pool, "refresh_agy_usage", lambda *a, **k: calls.append(a) or {"ok": True})
    for bad_arg in ("claude_a", "nonexistent_inst"):
        rc = account_pool.main(["usage", "--refresh-agy", "--agy-instance", bad_arg, "--json"])
        assert rc == 2 and calls == [] and capsys.readouterr().err

    # 缺 owner: self 的 Antigravity 實例也拒用
    rows_no_owner, mine_no_owner = _eleven(owner_missing="antigravity_kai")
    assert account_pool.resolve_agy_cli_target(rows_no_owner, mine_no_owner, explicit="antigravity_kai")[0] is None


def test_r1_p2_1_t3_show_user_only_cache_type_and_remaining_budget_timeout(tmp_path: Path, monkeypatch):
    """P2-1：僅使用者訊息回 None（未知）；快取非 dict 不拋錯；單次查詢 timeout 不超過剩餘預算。"""
    monkeypatch.setattr(collector, "_find_t3_cli", lambda: "t3")
    seen_timeouts: list[float] = []

    def fake_run_cmd(_cmd, timeout=10):
        seen_timeouts.append(timeout)
        return 0, json.dumps({"messages": [{"role": "user", "text": "hi"}]}), ""

    monkeypatch.setattr(collector, "_run_cmd", fake_run_cmd)
    assert collector._default_t3_show("t1", timeout=2.5) is None
    assert seen_timeouts == [2.5]

    bad_cache = tmp_path / "bad_cache.json"
    bad_cache.write_text(json.dumps({"entries": [1]}), encoding="utf-8")
    assert collector._load_tag_cache(bad_cache) == {}

    got_timeout: list[float] = []

    def show_with_timeout(_tid: str, timeout: float = 6.0) -> str:
        got_timeout.append(timeout)
        return "【進行中】ok"

    collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: [_thread("t1", "completed")],
                               t3_show_runner=show_with_timeout, tag_budget={"remaining": 1.5})
    assert got_timeout and got_timeout[0] <= 1.5


def test_r1_p2_2_app_js_respects_backend_bucket_for_idle_completed():
    """P2-2：前端 renderThreadCommandDeck 優先採後端 bucket，不把無標籤 completed（bucket=idle）誤丟進可收尾。"""
    node_code = textwrap.dedent(f"""
        const fs = require('fs');
        const src = fs.readFileSync({str(ROOT / 'engine' / 'cockpit' / 'static' / 'app.js')!r}, 'utf8');
        const start = src.indexOf('function renderThreadCommandDeck(ov)');
        if (start < 0) throw new Error('renderThreadCommandDeck not found');
        let depth = 0, end = -1, inStr = null, escChar = false;
        for (let i = src.indexOf('{{', start); i < src.length; i++) {{
          const ch = src[i];
          if (escChar) {{ escChar = false; continue; }}
          if (inStr) {{
            if (ch === '\\\\') escChar = true;
            else if (ch === inStr) inStr = null;
            continue;
          }}
          if (ch === "'" || ch === '"' || ch === '`') {{ inStr = ch; continue; }}
          if (ch === '{{') depth++;
          else if (ch === '}}') {{ depth--; if (depth === 0) {{ end = i + 1; break; }} }}
        }}
        if (end < 0) throw new Error('renderThreadCommandDeck end not found');
        const fnBody = src.slice(start, end);
        const helper = `
          const safeUrl = (u) => u || '';
          const esc = (s) => String(s || '');
          const formatShortAge = () => '1m';
          ${{fnBody}}
          return renderThreadCommandDeck(ov);
        `;
        const render = new Function('ov', helper);
        const html = render({{
          projects: [{{
            id: 'P', name: 'P',
            t3: {{ available: true, threads: [
              {{ thread_id: 'idle-top', title: 'TopIdleCompleted', status: 'completed', status_tag: '', tag_known: true, bucket: 'idle', is_mainline: false, is_subagent: false }},
              {{ thread_id: 'harv', title: 'DoneSub', status: 'completed', status_tag: '【完成待收尾】', tag_known: true, bucket: 'harvestable', is_mainline: false, is_subagent: true }}
            ] }}
          }}]
        }});
        console.log(JSON.stringify({{ hasIdle: html.includes('TopIdleCompleted'), hasHarv: html.includes('DoneSub') }}));
    """)
    r = subprocess.run(check=False, args=["node", "-e", node_code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout.strip())
    assert res["hasIdle"] is False and res["hasHarv"] is True


def test_r1_p2_3_non_dict_snapshot_retries_last_good_and_doctor_warns(tmp_path: Path, monkeypatch):
    """P2-3：snapshot.json 為 [] 時，read_snapshot 重試回 last_good；doctor 回 WARN 不拋 AttributeError。"""
    import doctor

    state = tmp_path / "state"
    collector.write_snapshot(state, {"generated_at": iso(NOW), "projects": [], "summary": {}})
    assert collector.read_snapshot(state)["overview_generated_at"] == iso(NOW)
    (state / "cockpit" / "snapshot.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(collector, "SNAPSHOT_READ_DELAY_S", 0.001)
    assert collector.read_snapshot(state)["overview_generated_at"] == iso(NOW)
    rows = doctor.check_warroom(state, now=NOW)
    snap_row = next(r for r in rows if r["item"] == "snapshot.json")
    assert snap_row["status"] == doctor.WARN and "結構錯誤" in snap_row["detail"]


def test_r1_p2_4_sidecar_input_validation_and_case_dedup(tmp_path: Path):
    """P2-4：拒絕外部網域、解碼換行、破損 IPv6 不拋錯；登記鍵 P 與 p 大小寫統一不分裂。"""
    for bad in (
        "https://evil.example/threads/e/t1",
        "http://evil.example/threads/e/t1",
        "https://app.t3.codes/threads/e/t1%0Aevil",
        "t3-thread://v2/e/t1%0A",
        "t1\n",
        "http://[::1/threads/t1",
        "t3:///",
    ):
        assert threads_gov.extract_thread_id(bad) == "", bad
    state = tmp_path / "state"
    threads_gov.register_mainline(state, "P", "m-upper", now=NOW)
    threads_gov.register_mainline(state, "p", "m-lower", now=NOW)
    doc = json.loads((state / "cockpit" / "threads.json").read_text(encoding="utf-8"))
    assert list(doc["mainlines"].keys()) == ["p"] and doc["mainlines"]["p"]["thread_id"] == "m-lower"


def test_r1_p2_5_quota_age_boundary_shared_eval_and_paused_not_exhausted(tmp_path: Path):
    """P2-5：121 分鐘與 24h01m 邊界精準過期；顯示與 failover 共用模型桶判定；paused 不誤標 known_exhausted。"""
    import account_pool
    import dispatch
    import kit
    import profiles

    q_121m = account_pool._agy_bucket_status(
        {"source": "agy_usage", "fetched_at": iso(NOW - timedelta(minutes=121)),
         "buckets": {"gemini": {"weekly_remaining_pct": 0}}}, "gemini", NOW)
    assert q_121m["stale"] is True and q_121m["exhausted"] is False and q_121m["quota_state"] == "unknown"

    q_24h1m = account_pool._agy_bucket_status(
        {"source": "t3_cache", "fetched_at": iso(NOW - timedelta(hours=24, minutes=1)),
         "buckets": {"gemini": {"weekly_remaining_pct": 50}}}, "gemini", NOW)
    assert q_24h1m["stale"] is True and "T3 快取已過期" in q_24h1m["text"]

    # gemini 桶冷卻時，quota_view_data 與 failover_plan 的 dispatch_allowed 一致為 False
    state = tmp_path / "state"
    rows, mine = _eleven()
    pol = dispatch.policy(profiles.DATA)
    account_pool.record_error(state, "antigravity_ryan", "quota_exhausted", driver="antigravity",
                              model="gemini-4-neon", resets_at=iso(NOW + timedelta(hours=1)), now=NOW)
    view = account_pool.quota_view_data(state, pol, mine, rows, home=Path("Z:/no-such-home"), now=NOW)
    plan = account_pool.failover_plan(pol, mine, rows, account_pool.load_state(state), [], now=NOW, home=Path("Z:/no-such-home"))
    v_ryan = next(a for a in view["antigravity"] if a["instance"] == "antigravity_ryan")
    p_ryan = next(s for s in plan["steps"] if s["stage"] == "antigravity_gemini" and s["instance"] == "antigravity_ryan")
    assert v_ryan["dispatch_allowed"] is False and p_ryan["dispatch_allowed"] is False
    assert v_ryan["quota_state"] == p_ryan["quota_state"] == "known_exhausted"

    # 手動停用帳號：kit._quota_hint 絕不標成 known_exhausted
    state2 = tmp_path / "state2"
    account_pool.set_paused(state2, "claudeAgent", True, "暫停測試", now=NOW)
    hint = kit._quota_hint(state2, "claudeAgent")
    assert hint["quota_state"] != "known_exhausted" and hint.get("blocked_code") == "paused"


def test_r1_p2_6_warroom_hook_checks_all_temp_env_vars_without_gettempdir(tmp_path: Path):
    """P2-6：TEMP 與 TMP 指向不同目錄時，即使已把 TMP 下的子資料夾登記為專案，hook 仍靜默輸出 0 bytes。"""
    import warroom_hook

    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    t1 = tmp_path / "t1"
    t2 = tmp_path / "t2"
    app_in_t2 = t2 / "App"
    app_in_t2.mkdir(parents=True)
    t1.mkdir(parents=True)
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(_snapshot_doc(app_in_t2, made=NOW)), encoding="utf-8")
    env = {"OMNIKIT_STATE_DIR": str(state), "TEMP": str(t1), "TMP": str(t2)}
    out = warroom_hook.decide(json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(app_in_t2)}),
                              env=env, now=NOW)
    assert out == ""


def test_r1_p2_7_antigravity_terms_attribution_is_explicit():
    """P2-7：規則直接引用 https://antigravity.google/terms 第 6 條並明確區分 OmniKit 自訂護欄。"""
    dp = (ROOT / "data" / "rules" / "dispatch-policy.md").read_text(encoding="utf-8")
    pt = (ROOT / "data" / "rules" / "provider-terms.md").read_text(encoding="utf-8")
    assert "https://antigravity.google/terms" in dp and "第 6 條" in dp and "OmniKit 自訂" in dp
    assert "https://antigravity.google/terms" in pt and "第 6 條" in pt and "OmniKit 自訂" in pt


# ---------------- R2 跨家複審（Kai GPT-6.2-Sol high）3 P1 + 6 P2 防回歸測試 ----------------

def test_r2_p1_1_invalid_sidecar_thread_id_type_blocks_overwrite_and_pauses_gc(tmp_path: Path):
    """R2 P1-1：mainlines.P.thread_id 改成 [] 時視為 sidecar 損毀，拒絕覆寫原檔並暫停 GC 提案。"""
    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    snap = {
        "schema_version": 2, "generated_at": iso(NOW), "overview_generated_at": iso(NOW),
        "projects": [{"id": "P", "name": "P", "path": str(tmp_path)}],
        "attention_queue": [], "running_threads": [], "sick_threads": [], "pin_drift": [],
        "gc_proposals": [{"kind": "gc_proposal", "project_id": "P", "thread_id": "m1", "artifacts_verified": False}],
        "gc_summary": {"excluded_mainlines": 0, "checked": 1, "executed": False},
    }
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
    sidecar = state / "cockpit" / "threads.json"
    corrupt_doc = json.dumps({"version": 1, "mainlines": {"P": {"thread_id": []}}})
    sidecar.write_text(corrupt_doc, encoding="utf-8")
    kit_cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "kit.py"), "--state-dir", str(state)]
    env = {**os.environ, "PYTHONUTF8": "1", "OMNIKIT_STATE_DIR": str(state)}
    r_reg = subprocess.run(check=False, args=[*kit_cmd, "next", "--register-mainline", "P", "q1"],
                           capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r_reg.returncode == 2 and sidecar.read_text(encoding="utf-8") == corrupt_doc
    r_gc = subprocess.run(check=False, args=[*kit_cmd, "next", "--gc-dry-run", "--json"],
                          capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert r_gc.returncode == 0
    view = json.loads(r_gc.stdout)
    assert view["gc_proposals"] == [] and view["gc_summary"]["paused"] is True


def test_r2_p1_2_gc_strict_log_real_git_commit_and_live_done_recheck(short_tmp: Path):
    """R2 P1-2：別條對話 note 含目標 ID 不算 log 命中；假 commit deadbee 不算交付；移走 .done 後重讀快照即時翻紅。"""
    import kit

    state = short_tmp / "st"
    repo = _project(state, short_tmp, "GProj")
    head_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    done_file = repo / "task.done"
    done_file.write_text("ok\n", encoding="utf-8")

    # 1. 別條對話的 note 提到 target-1，絕不算 target-1 的委派紀錄；commit deadbee 不在 repo 裡，絕不算交付
    log_path = state / "dispatch" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps({"ts": iso(NOW - timedelta(minutes=5)), "project": "GProj", "instance": "claudeAgent",
                    "thread_id": "other-thread", "note": "mentions target-1 in free text"}) + "\n",
        encoding="utf-8",
    )
    raw = [_thread("target-1", "completed", openPullRequestCount=0)]
    info_fake = collector.probe_t3_threads(
        repo, t3_runner=lambda _p: raw,
        t3_show_runner=lambda _t: f"【完成待收尾】commit deadbee 已寫 {done_file.name}",
    )
    gc_fake = threads_gov.evaluate_gc_dry_run([{"id": "GProj", "name": "GProj", "t3": info_fake}], set(), now=NOW, log_path=log_path)
    assert len(gc_fake["proposals"]) == 1
    assert gc_fake["proposals"][0]["artifacts"] == {"log_entry": False, "deliverable": False, "done_marker": True}
    assert gc_fake["proposals"][0]["artifacts_verified"] is False

    # 2. 補齊真實 HEAD commit、精確 thread_id log 與真實 .done → 產出 snapshots 時為 True；移走 .done 後 kit next 立刻翻 False
    log_path.write_text(
        json.dumps({"ts": iso(NOW - timedelta(minutes=5)), "project": "GProj", "instance": "claudeAgent",
                    "thread_id": "target-1"}) + "\n",
        encoding="utf-8",
    )
    ov = collector.collect_overview(
        state, now=NOW, default_repo_root=None,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda _t: f"【完成待收尾】commit {head_sha} 完成，{done_file.name}",
    )
    collector.write_snapshot(state, ov)
    v1 = kit.next_view(state)
    assert len(v1["gc_proposals"]) == 1 and v1["gc_proposals"][0]["artifacts_verified"] is True

    done_file.unlink()
    v2 = kit.next_view(state)
    assert len(v2["gc_proposals"]) == 1 and v2["gc_proposals"][0]["artifacts_verified"] is False
    assert v2["gc_proposals"][0]["artifacts"]["done_marker"] is False


def test_r2_p1_4_and_p2_4_ctrl_chars_and_encoded_newlines_in_all_segments():
    """R2 P1-4 與 P2-4：首尾控制字元、任意路徑段 %0A 解碼換行皆一律拒絕。"""
    for bad in (
        "\nhttp://localhost/t\r",
        "\thttp://127.0.0.1:3773/t",
        "t3-thread://v2/env%0A/abc",
        "t3-thread://v2/env%0D/abc",
        "http://localhost/a%0Ab",
        "https://app.t3.codes/threads/env%0A/abc",
    ):
        assert collector.safe_open_url(bad) is None, bad
    for bad_id in (
        "https://app.t3.codes/threads/env%0A/abc",
        "t3-thread://v2/env%0A/abc",
        "\nt3-thread://v2/env/abc\r",
    ):
        assert threads_gov.extract_thread_id(bad_id) == "", bad_id


def test_r2_p2_1_small_remaining_budget_not_inflated(tmp_path: Path, monkeypatch):
    """R2 P2-1：剩餘預算 0.05s 時，排程與 _default_t3_show 皆遵守 0.05s，不抬高成 0.2s。"""
    seen_default: list[float] = []
    monkeypatch.setattr(collector, "_find_t3_cli", lambda: "t3")
    monkeypatch.setattr(collector, "_run_cmd", lambda _cmd, timeout=10: (seen_default.append(timeout) or (0, '{"messages":[]}', "")))
    assert collector._default_t3_show("t1", timeout=0.05) is None
    assert seen_default == [0.05]

    seen_probe: list[float] = []

    def show(_tid: str, timeout: float = 6.0) -> str:
        seen_probe.append(timeout)
        return "【進行中】ok"

    collector.probe_t3_threads(tmp_path, t3_runner=lambda _p: [_thread("t1", "completed")],
                               t3_show_runner=show, tag_budget={"remaining": 0.05})
    assert seen_probe == [0.05]


def test_r2_p2_2_lineage_subagent_vs_mcp_and_fork(short_tmp: Path):
    """R2 P2-2：獨立 mcp 對話與 fork 不是子單；巢狀 lineage subagent 是子單且能接管主連結。"""
    state = short_tmp / "s"
    _project(state, short_tmp, "NonSub", main_thread="m1")
    _project(state, short_tmp, "NestedSub", main_thread="m2")
    threads = {
        "NonSub": [
            _thread("m1", "idle", updated=NOW - timedelta(minutes=5)),
            _thread("mcp-top", "waiting", updated=NOW - timedelta(hours=4), creationSource="mcp"),
            _thread("fork-1", "waiting", updated=NOW - timedelta(hours=3), parentThreadId="m1", relationshipToParent="fork"),
        ],
        "NestedSub": [
            _thread("m2", "idle", updated=NOW - timedelta(minutes=5)),
            _thread("sub-lin", "waiting", updated=NOW - timedelta(hours=2),
                    lineage={"parentThreadId": "m2", "relationship": "subagent"}),
        ],
    }
    replies = {"m1": "【進行中】", "m2": "【進行中】"}
    ov = collector.collect_overview(state, now=NOW, default_repo_root=None,
                                    t3_runner=lambda p: threads.get(p.name, []), t3_show_runner=replies.get)
    by = {p["id"]: p for p in ov["projects"]}
    ns_by = {t["thread_id"]: t for t in by["NonSub"]["t3"]["threads"]}
    assert ns_by["mcp-top"]["is_subagent"] is False and ns_by["fork-1"]["is_subagent"] is False
    assert by["NonSub"]["primary_t3_url"].endswith("/m1") and by["NonSub"]["primary_t3_reason"] == "mainline"
    sub_by = {t["thread_id"]: t for t in by["NestedSub"]["t3"]["threads"]}
    assert sub_by["sub-lin"]["is_subagent"] is True
    assert by["NestedSub"]["primary_t3_url"].endswith("/sub-lin") and by["NestedSub"]["primary_t3_reason"] == "waiting_thread"


def test_r2_p2_5_kit_next_checks_model_bucket_for_paused_opus(tmp_path: Path, monkeypatch):
    """R2 P2-5：Antigravity Gemini 0%、Opus (3p) 80% 且帳號 paused 時，kit next 對 Opus 對話保留 known_available。"""
    import account_pool
    import kit

    monkeypatch.setattr(account_pool, "deskcat_agy_snapshot", lambda home=None: {})
    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    account_pool.set_paused(state, "antigravity_ryan", True, "手動暫停", now=NOW)
    doc = account_pool.load_state(state)
    doc["accounts"]["antigravity_ryan"]["quota"] = {
        "source": "agy_usage",
        "fetched_at": iso(datetime.now(UTC) - timedelta(minutes=5)),
        "stale": False,
        "buckets": {
            "gemini": {"weekly_remaining_pct": 0.0, "five_hour_remaining_pct": 0.0},
            "3p": {"weekly_remaining_pct": 80.0, "five_hour_remaining_pct": 80.0},
        },
    }
    account_pool.save_state(state, doc)
    snap = {
        "schema_version": 2, "generated_at": iso(NOW), "overview_generated_at": iso(NOW),
        "projects": [{"id": "P", "name": "P", "path": str(tmp_path)}],
        "attention_queue": [{
            "kind": "needs_me", "project_id": "P", "project_name": "P", "thread_id": "opus-th",
            "title": "Opus 任務", "is_mainline": False, "status_tag": "【等你決定】", "reason": "waiting",
            "provider_instance_id": "antigravity_ryan", "model": "claude-opus-5-5",
            "updated_at": iso(NOW), "open_url": None,
        }],
        "running_threads": [], "sick_threads": [], "pin_drift": [], "gc_proposals": [], "gc_summary": {},
    }
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    view = kit.next_view(state)
    q = view["items"][0]["quota"]
    assert q["quota_state"] == "known_available" and q["blocked_code"] == "paused" and q["dispatch_allowed"] is False


def test_r2_new_p2_collect_overview_preserves_fresh_runtime_projects(short_tmp: Path, monkeypatch):
    """R2 新增 P2：舊快照 runtime 逾 6 分鐘時，collect_overview 掃出新 runtime.projects 並寫回快照後不得遺失。"""
    from engine.cockpit import probes

    state = short_tmp / "st"
    _project(state, short_tmp, "RtProj")
    stale_rt = {"generated_at": iso(NOW - timedelta(minutes=6)), "projects": {"RtProj": {"services": [], "v": "old"}}}
    collector.write_snapshot(state, runtime=stale_rt)

    scan_calls = 0

    def fake_scan(sdir, **_kw):
        nonlocal scan_calls
        scan_calls += 1
        return {"generated_at": iso(NOW), "generated_local": "now",
                "projects": {"RtProj": {"services": [{"id": "web", "level": "ok"}], "v": "fresh"}}}

    monkeypatch.setattr(probes, "scan_all", fake_scan)
    ov = collector.collect_overview(state, now=NOW, default_repo_root=None, t3_runner=lambda _p: [])
    assert "projects" not in ov["runtime"]
    collector.write_snapshot(state, ov)
    saved = json.loads((state / "cockpit" / "snapshot.json").read_text(encoding="utf-8"))
    assert scan_calls == 1
    assert saved["runtime"]["projects"]["RtProj"]["v"] == "fresh"
    # 緊接著下一輪 latest_runtime 應直接命中快取，不再重掃
    cached = collector.latest_runtime(state, now=NOW + timedelta(seconds=10), default_repo_root=None)
    assert scan_calls == 1 and cached["projects"]["RtProj"]["v"] == "fresh"


# ---------------- R3 跨家複審（Kai GPT-6.2-Sol high）防回歸測試 ----------------

def test_r3_p1_gc_rechecks_removed_log_and_invalidates_v1_tag_cache(short_tmp: Path):
    """R3 P1：移走 log.jsonl 後重讀快照立刻翻 False；舊版 v1 標籤快取必失效重讀不沿用假 deadbee。"""
    import kit

    state = short_tmp / "st"
    repo = _project(state, short_tmp, "R3Proj")
    head_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    done_file = repo / "ok.done"
    done_file.write_text("ok\n", encoding="utf-8")
    log_path = state / "dispatch" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=5)), "project": "R3Proj",
                                    "instance": "claudeAgent", "thread_id": "t-live"}) + "\n", encoding="utf-8")
    raw = [_thread("t-live", "completed", openPullRequestCount=0)]
    ov = collector.collect_overview(
        state, now=NOW, default_repo_root=None,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda _t: f"【完成待收尾】commit {head_sha}，{done_file.name}",
    )
    collector.write_snapshot(state, ov)
    v1 = kit.next_view(state)
    assert v1["gc_proposals"][0]["artifacts_verified"] is True

    # 移走 dispatch/log.jsonl → 立刻重驗翻為 False
    log_path.unlink()
    v2 = kit.next_view(state)
    assert v2["gc_proposals"][0]["artifacts"]["log_entry"] is False
    assert v2["gc_proposals"][0]["artifacts_verified"] is False

    # 舊版 v1 標籤快取（把不存在的 commit deadbee 標成 deliverable_hint=True）升級後必失效重讀
    cache = state / "cockpit" / "thread-tags-cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    upd = iso(NOW - timedelta(hours=1))
    cache.write_text(json.dumps({
        "version": 1,
        "entries": {"t-old": {"thread_id": "t-old", "updated_at": upd, "status_tag": "【完成待收尾】",
                              "first_line": "【完成待收尾】commit deadbee", "deliverable_hint": True, "done_marker": True}},
    }), encoding="utf-8")
    read_calls: list[str] = []

    def show(tid: str) -> str:
        read_calls.append(tid)
        return f"【完成待收尾】commit deadbee，{done_file.name}"

    info = collector.probe_t3_threads(repo, t3_runner=lambda _p: [_thread("t-old", "completed", updated=NOW - timedelta(hours=1), openPullRequestCount=0)],
                                      t3_show_runner=show, tag_cache=cache)
    assert read_calls == ["t-old"]
    assert info["threads"][0]["deliverable_hint"] is False


def test_r3_p2_doctor_offline_disabled_plugin_and_fallback_hook_priority(tmp_path: Path):
    """R3 P2：enabledPlugins 明確 False 即使 installed_plugins 仍登錄也判 WARN；
    settings.json 有效備案存在時，不因損壞的 plugin hooks.json 提前誤判 WARN。"""
    import claude_allow
    import doctor
    import sync

    state = tmp_path / "state"
    cdir = tmp_path / "claude"
    (cdir / "plugins").mkdir(parents=True)
    sync.build_claude_marketplace(state, ROOT, {})

    # 1. installed_plugins 保留登錄，但 settings.json enabledPlugins 明確設為 False → 必須 WARN
    (cdir / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {sync.PLUGIN_ID: {"version": "1.0.0"}}}), encoding="utf-8")
    (cdir / "settings.json").write_text(json.dumps({"enabledPlugins": {sync.PLUGIN_ID: False}}), encoding="utf-8")
    rows_disabled = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_disabled if "warroom_hook.py" in r["item"])["status"] == doctor.WARN

    # 2. marketplace hooks.json 損壞，但 settings.json 有有效的 SessionStart warroom_hook.py 備案 → 必須 OK
    plug_hooks = state / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json"
    plug_hooks.write_text('{"hooks": [1]}', encoding="utf-8")
    (cdir / "settings.json").write_text(json.dumps({
        "enabledPlugins": {sync.PLUGIN_ID: False},
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"uv run {claude_allow.WARROOM}", "timeout": 10}]}]},
    }), encoding="utf-8")
    rows_fb = doctor.check_warroom(state, claude_dirs=[cdir])
    assert next(r for r in rows_fb if "warroom_hook.py" in r["item"])["status"] == doctor.OK


def test_r4_p1_branch_named_like_sha_not_treated_as_commit(short_tmp: Path):
    """R4 P1：建立名為 deadbee 的分支後，不得把分支名誤認為提交物件雜湊；僅真實唯一的 commit SHA（短／長）才通過。"""
    import kit

    state = short_tmp / "st"
    repo = _project(state, short_tmp, "BrProj")
    subprocess.run(["git", "-C", str(repo), "branch", "deadbee"], check=True, capture_output=True)
    short_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                               capture_output=True, text=True, check=True).stdout.strip()
    full_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    assert collector._git_commit_exists(repo, "deadbee") is False
    assert collector._git_commit_exists(repo, short_sha) is True
    assert collector._git_commit_exists(repo, full_sha) is True

    # R5：替 blob 物件建立指向 commit 的 git replacement ref，加 --no-replace-objects 後仍必判 False
    blob_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD:README.md"],
                              capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "replace", "-f", blob_sha, full_sha], check=True, capture_output=True)
    assert collector._git_commit_exists(repo, blob_sha[:7]) is False
    assert collector._git_commit_exists(repo, blob_sha) is False

    done_file = repo / "r4.done"
    done_file.write_text("ok\n", encoding="utf-8")
    log_path = state / "dispatch" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=2)), "project": "BrProj",
                                    "instance": "claudeAgent", "thread_id": "t-br"}) + "\n", encoding="utf-8")
    raw = [_thread("t-br", "completed", openPullRequestCount=0)]

    # 1. probe_t3_threads 遇到 commit deadbee（雖有同名分支）必判 deliverable_hint=False
    ov = collector.collect_overview(
        state, now=NOW, default_repo_root=None,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda _t: f"【完成待收尾】commit deadbee，{done_file.name}",
    )
    assert ov["projects"][0]["t3"]["threads"][0]["deliverable_hint"] is False
    assert ov["gc_proposals"][0]["artifacts"]["deliverable"] is False
    assert ov["gc_proposals"][0]["artifacts_verified"] is False

    # 2. 既有快照若強塞 deliverable_ref='commit:deadbee'，kit next 重驗亦必翻 False
    ov["gc_proposals"][0]["deliverable_ref"] = "commit:deadbee"
    ov["gc_proposals"][0]["artifacts"]["deliverable"] = True
    ov["gc_proposals"][0]["artifacts_verified"] = True
    collector.write_snapshot(state, ov)
    v = kit.next_view(state)
    assert v["gc_proposals"][0]["artifacts"]["deliverable"] is False
    assert v["gc_proposals"][0]["artifacts_verified"] is False

    # 3. R6/R21：前版 v17 快取（含 replacement blob 的 deliverable_hint=True）升級至 v18 後必失效重讀且 GC 判 False；
    #    且即使強寫成 v18 快取，快取命中時仍會即時重驗 deliverable_ref 並翻 False
    cache = state / "cockpit" / "thread-tags-cache.json"
    upd = iso(NOW - timedelta(hours=1))
    for ver, expect_reads in ((17, 1), (18, 0)):
        cache.write_text(json.dumps({
            "version": ver,
            "entries": {"t-br": {
                "v": ver, "thread_id": "t-br", "updated_at": upd, "status_tag": "【完成待收尾】",
                "first_line": f"【完成待收尾】commit {blob_sha[:7]}",
                "deliverable_hint": True, "deliverable_ref": f"commit:{blob_sha[:7]}",
                "done_marker": True, "done_marker_path": str(done_file.resolve()),
            }},
        }), encoding="utf-8")
        reads: list[str] = []
        info = collector.probe_t3_threads(
            repo,
            t3_runner=lambda _p: [_thread("t-br", "completed", updated=NOW - timedelta(hours=1), openPullRequestCount=0)],
            t3_show_runner=lambda tid, _r=reads: (_r.append(tid) or f"【完成待收尾】commit {blob_sha[:7]}，{done_file.name}"),
            tag_cache=cache,
        )
        assert len(reads) == expect_reads
        assert info["threads"][0]["deliverable_hint"] is False
        gc = threads_gov.evaluate_gc_dry_run(
            [{"id": "BrProj", "name": "BrProj", "path": str(repo), "t3": info}], set(), now=NOW, log_path=log_path
        )
        assert gc["proposals"][0]["artifacts"]["deliverable"] is False
        assert gc["proposals"][0]["artifacts_verified"] is False


def test_r7_p1_relative_paths_saved_as_absolute_and_cwd_independent(short_tmp: Path, monkeypatch):
    """R7 P1：相對路徑交付檔與 .done 一律存為絕對路徑；切換 cwd 既不把別處同名檔誤判 True，也不把原檔仍在誤判 False。"""
    state = short_tmp / "st"
    repo = _project(state, short_tmp, "RelProj")
    other_cwd = short_tmp / "other_cwd"
    other_cwd.mkdir()
    report_file = repo / "deliver.md"
    done_file = repo / "job.done"
    report_file.write_text("# ok\n", encoding="utf-8")
    done_file.write_text("ok\n", encoding="utf-8")
    log_path = state / "dispatch" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=2)), "project": "RelProj",
                                    "instance": "claudeAgent", "thread_id": "t-rel"}) + "\n", encoding="utf-8")
    cache = state / "cockpit" / "thread-tags-cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    raw = [_thread("t-rel", "completed", updated=NOW - timedelta(hours=1), openPullRequestCount=0)]

    # 1. 先切到 repo 目錄跑一次（模擬從專案目錄首次採集），確認快取與 entry 存的都是絕對路徑
    monkeypatch.chdir(repo)
    reads: list[str] = []
    info1 = collector.probe_t3_threads(
        repo, t3_runner=lambda _p: raw,
        t3_show_runner=lambda tid: (reads.append(tid) or "[交付](deliver.md)\njob.done\n").replace("[交付]", "【完成待收尾】[交付]"),
        tag_cache=cache,
    )
    th1 = info1["threads"][0]
    assert reads == ["t-rel"]
    assert Path(th1["deliverable_ref"]).is_absolute() and Path(th1["done_marker_path"]).is_absolute()
    assert th1["deliverable_hint"] is True and th1["done_marker"] is True

    # 2. 原檔仍在，切換到空目錄 other_cwd，快取命中且仍判 True
    monkeypatch.chdir(other_cwd)
    reads.clear()
    info2 = collector.probe_t3_threads(repo, t3_runner=lambda _p: raw, t3_show_runner=lambda tid: reads.append(tid) or "", tag_cache=cache)
    assert reads == [] and info2["threads"][0]["deliverable_hint"] is True and info2["threads"][0]["done_marker"] is True
    gc2 = threads_gov.evaluate_gc_dry_run([{"id": "RelProj", "name": "RelProj", "path": str(repo), "t3": info2}], set(), now=NOW, log_path=log_path)
    assert gc2["proposals"][0]["artifacts_verified"] is True

    # 3. 移走專案內原檔，在 other_cwd 放同名假檔 → 仍必須翻 False（絕不看 cwd！）
    report_file.unlink()
    done_file.unlink()
    (other_cwd / "deliver.md").write_text("decoy\n", encoding="utf-8")
    (other_cwd / "job.done").write_text("decoy\n", encoding="utf-8")
    info3 = collector.probe_t3_threads(repo, t3_runner=lambda _p: raw, t3_show_runner=lambda tid: reads.append(tid) or "", tag_cache=cache)
    assert reads == [] and info3["threads"][0]["deliverable_hint"] is False and info3["threads"][0]["done_marker"] is False
    gc3 = threads_gov.evaluate_gc_dry_run([{"id": "RelProj", "name": "RelProj", "path": str(repo), "t3": info3}], set(), now=NOW, log_path=log_path)
    assert gc3["proposals"][0]["artifacts"] == {"log_entry": True, "deliverable": False, "done_marker": False}
    assert gc3["proposals"][0]["artifacts_verified"] is False

    # 4. 舊版 v8 快取含相對路徑（即使 other_cwd 有同名檔）升級至 v9 後必失效重讀並判 False
    cache.write_text(json.dumps({
        "version": 8,
        "entries": {"t-rel": {
            "v": 8, "thread_id": "t-rel", "updated_at": iso(NOW - timedelta(hours=1)), "status_tag": "【完成待收尾】",
            "first_line": "【完成待收尾】ok", "deliverable_hint": True, "deliverable_ref": "deliver.md",
            "done_marker": True, "done_marker_path": "job.done",
        }},
    }), encoding="utf-8")
    info4 = collector.probe_t3_threads(
        repo, t3_runner=lambda _p: raw,
        t3_show_runner=lambda tid: (reads.append(tid) or "【完成待收尾】[交付](deliver.md) job.done"),
        tag_cache=cache,
    )
    assert reads == ["t-rel"] and info4["threads"][0]["deliverable_hint"] is False and info4["threads"][0]["done_marker"] is False


def test_r8_p1_windows_drive_relative_and_traversal_rejected(short_tmp: Path, monkeypatch):
    """R8 P1：Windows 磁碟機相對路徑（C:deliver.md）搭配 \\\\?\\ 專案路徑與 .. 逃逸路徑一律拒絕，絕不落到 cwd 假檔。"""
    state = short_tmp / "st"
    repo = _project(state, short_tmp, "WinDrv")
    other_cwd = short_tmp / "other_cwd"
    other_cwd.mkdir()
    done_file = repo / "ok.done"
    done_file.write_text("ok\n", encoding="utf-8")
    (other_cwd / "deliver.md").write_text("decoy\n", encoding="utf-8")
    log_path = state / "dispatch" / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps({"ts": iso(NOW - timedelta(minutes=2)), "project": "WinDrv",
                                    "instance": "claudeAgent", "thread_id": "t-win"}) + "\n", encoding="utf-8")
    monkeypatch.chdir(other_cwd)
    drive = Path(other_cwd).drive or "C:"
    ext_repo = Path(f"\\\\?\\{repo.resolve()}") if os.name == "nt" else repo
    raw = [_thread("t-win", "completed", openPullRequestCount=0)]

    for bad_link in (f"{drive}deliver.md", "../other_cwd/deliver.md"):
        info = collector.probe_t3_threads(
            ext_repo,
            t3_runner=lambda _p: raw,
            t3_show_runner=lambda _tid, _lnk=bad_link: f"【完成待收尾】[交付]({_lnk}) {done_file.name}",
            tag_cache=state / "cockpit" / f"cache-{abs(hash(bad_link))}.json",
        )
        assert info["threads"][0]["deliverable_hint"] is False, bad_link
        gc = threads_gov.evaluate_gc_dry_run(
            [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info}], set(), now=NOW, log_path=log_path
        )
        assert gc["proposals"][0]["artifacts"]["deliverable"] is False, bad_link
        assert gc["proposals"][0]["artifacts_verified"] is False, bad_link

    # 重驗端同樣拒絕磁碟機相對路徑
    assert collector._is_existing_abs_file(f"{drive}deliver.md") is False
    assert collector._verify_deliverable_ref(f"{drive}deliver.md", ext_repo) is False

    # R9：Windows 合法擴展長路徑絕對路徑 \\?\<Drive>:\... 不得被 ? 截斷；\\?\UNC\... 仍拒絕
    real_deliver = repo / "real_deliver.md"
    real_deliver.write_text("# real\n", encoding="utf-8")
    ext_deliver_str = f"\\\\?\\{real_deliver.resolve()}" if os.name == "nt" else str(real_deliver.resolve())
    ext_done_str = f"\\\\?\\{done_file.resolve()}" if os.name == "nt" else str(done_file.resolve())
    info_ok = collector.probe_t3_threads(
        ext_repo,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda _tid: f"【完成待收尾】[交付]({ext_deliver_str}) {ext_done_str}",
        tag_cache=state / "cockpit" / "cache-ext-ok.json",
    )
    assert info_ok["threads"][0]["deliverable_hint"] is True and info_ok["threads"][0]["done_marker"] is True
    gc_ok = threads_gov.evaluate_gc_dry_run(
        [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_ok}], set(), now=NOW, log_path=log_path
    )
    assert gc_ok["proposals"][0]["artifacts_verified"] is True
    assert collector._resolve_local_file(r"\\?\UNC\server\share\deliver.md", ext_repo) is None

    # R10：含空白的合法絕對／擴展長路徑交付檔與 .done 均須通過；非法 UNC 與磁碟機相對 .done 不得偷切尾段命中專案內 ok.done
    spaced_dir = repo / "sub dir with spaces"
    spaced_dir.mkdir(parents=True)
    spaced_deliver = spaced_dir / "deliver with space.md"
    spaced_done = spaced_dir / "done with space.done"
    spaced_deliver.write_text("# spaced\n", encoding="utf-8")
    spaced_done.write_text("ok\n", encoding="utf-8")
    sp_del_str = f"\\\\?\\{spaced_deliver.resolve()}" if os.name == "nt" else str(spaced_deliver.resolve())
    sp_done_str = f"\\\\?\\{spaced_done.resolve()}" if os.name == "nt" else str(spaced_done.resolve())
    info_sp = collector.probe_t3_threads(
        ext_repo,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda _tid: f"【完成待收尾】[交付]({sp_del_str}) {sp_done_str}",
        tag_cache=state / "cockpit" / "cache-spaced-ok.json",
    )
    assert info_sp["threads"][0]["deliverable_hint"] is True and info_sp["threads"][0]["done_marker"] is True
    gc_sp = threads_gov.evaluate_gc_dry_run(
        [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_sp}], set(), now=NOW, log_path=log_path
    )
    assert gc_sp["proposals"][0]["artifacts_verified"] is True

    # 非法 UNC、磁碟機相對與不存在的含空白絕對 .done 路徑（即使專案內存在同名 ok.done）皆不得偷切尾段誤判 done_marker=True
    for bad_done in (
        r"\\server\share\ok.done",
        r"\\server\share\sub dir\ok.done",
        r"\\?\UNC\server\share\sub dir\ok.done",
        f"{drive}ok.done",
        f"{drive}sub dir\\ok.done",
        "//server/share/sub dir/ok.done",
        r"Z:\no such dir\with space\ok.done",
    ):
        info_bd = collector.probe_t3_threads(
            ext_repo,
            t3_runner=lambda _p: raw,
            t3_show_runner=lambda _tid, _bd=bad_done: f"【完成待收尾】[交付]({ext_deliver_str}) {_bd}",
            tag_cache=state / "cockpit" / f"cache-bd-{abs(hash(bad_done))}.json",
        )
        assert info_bd["threads"][0]["done_marker"] is False, bad_done
        gc_bd = threads_gov.evaluate_gc_dry_run(
            [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_bd}], set(), now=NOW, log_path=log_path
        )
        assert gc_bd["proposals"][0]["artifacts"]["done_marker"] is False, bad_done
        assert gc_bd["proposals"][0]["artifacts_verified"] is False, bad_done

    # R11：
    # 1. 不存在的含多個 .done 絕對路徑（missing.done final.done）不得在第一個 .done 提前截斷並把 final.done 當專案相對檔
    (repo / "final.done").write_text("unrelated\n", encoding="utf-8")
    missing_multi = str((repo / "missing.done final.done").resolve())
    info_mm = collector.probe_t3_threads(
        ext_repo, t3_runner=lambda _p: raw,
        t3_show_runner=lambda _tid: f"【完成待收尾】[交付]({ext_deliver_str}) {missing_multi}",
        tag_cache=state / "cockpit" / "cache-mm.json",
    )
    assert info_mm["threads"][0]["done_marker"] is False
    gc_mm = threads_gov.evaluate_gc_dry_run(
        [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_mm}], set(), now=NOW, log_path=log_path
    )
    assert gc_mm["proposals"][0]["artifacts_verified"] is False

    # 2. 真實存在的含多個 .done 絕對路徑（phase.done final.done）必須完整擷取並通過
    real_multi = repo / "phase.done final.done"
    real_multi.write_text("real\n", encoding="utf-8")
    info_rm = collector.probe_t3_threads(
        ext_repo, t3_runner=lambda _p: raw,
        t3_show_runner=lambda _tid: f"【完成待收尾】[交付]({ext_deliver_str}) {real_multi.resolve()}",
        tag_cache=state / "cockpit" / "cache-rm.json",
    )
    assert info_rm["threads"][0]["done_marker"] is True
    gc_rm = threads_gov.evaluate_gc_dry_run(
        [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_rm}], set(), now=NOW, log_path=log_path
    )
    assert gc_rm["proposals"][0]["artifacts_verified"] is True

    # 3. 裸寫 file:/// 與 file://localhost/、全形括號檔名、半形 (x86)/[v1]、#42、撇號 O'Brien、逗號檔名、顯式雙引號/尖括號、
    #    以及 .done 後緊接分隔符（, ; （）與括號隔開的獨立標記皆必須通過
    file_uri_done = done_file.resolve().as_uri()
    localhost_uri = file_uri_done.replace("file:///", "file://localhost/", 1)
    fw_no_sp = repo / "report（v2）.done"
    fw_sp = repo / "build（v2） finish.done"
    pf_dir = repo / "Program Files (x86)" / "app"
    pf_dir.mkdir(parents=True)
    pf_real = pf_dir / "real [v1].done"
    hash_real = repo / "report #42.done"
    apos_real = repo / "O'Brien report.done"
    apos_rel = repo / "O'Brien.done"
    comma_real = repo / "Q1, Q2.done"
    pf_deliver = pf_dir / "deliver (x86).md"
    pf_deliver.write_text("# x86\n", encoding="utf-8")
    for f in (fw_no_sp, fw_sp, pf_real, hash_real, apos_real, apos_rel, comma_real):
        f.write_text("ok\n", encoding="utf-8")
    fw_colon_real = repo / "M1 驗收：real.done"
    fw_colon_real.write_text("ok\n", encoding="utf-8")
    cjk_sub_dir = repo / "報告"
    cjk_sub_dir.mkdir(exist_ok=True)
    cjk_sub_done = cjk_sub_dir / "ok_sub.done"
    cjk_sub_done.write_text("ok\n", encoding="utf-8")
    for body_ok, tag in (
        (f"【完成待收尾】[交付]({ext_deliver_str}) {file_uri_done}", "fu"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見{file_uri_done}（已完成）", "fu-cjk"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {localhost_uri}", "fu-localhost"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}，ghost.done", "punct-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}（ghost.done）", "fw-paren-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}(ghost.done)", "hw-paren-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()} (ghost.done)", "sp-hw-paren-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()},ghost.done", "comma-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()};ghost.done", "semi-sep"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}.", "trailing-period"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}...", "trailing-ellipsis"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}：已驗證", "fw-colon-after-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}: verified", "ascii-colon-space-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {fw_colon_real.resolve()}", "mid-fw-colon-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) ok.done：已驗證", "rel-fw-colon-after-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) **ok.done**", "rel-bold-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 報告/ok_sub.done", "rel-cjk-subdir-slash-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) **{done_file.resolve()}**", "bold-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) |{done_file.resolve()}|通過|", "md-table-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()}<br>通過", "html-br-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {fw_no_sp.resolve()}", "cjk-fw-nosp"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {fw_sp.resolve()}", "cjk-fw-sp"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) report（v2）.done", "rel-fw-nosp"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) （report（v2）.done）", "rel-fw-wrapped"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 已完成（ok.done）", "rel-cjk-wrapped"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) ok.done（ghost.done）", "rel-fw-follow"),
        (f"【完成待收尾】[交付]({pf_deliver.resolve()}) {pf_real.resolve()}", "paren-bracket-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {hash_real.resolve()}", "hash-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {hash_real.resolve().as_uri()}", "hash-real-uri"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {apos_real.resolve()}", "apos-abs-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) '{apos_real.resolve()}'", "apos-abs-squote-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) O'Brien.done", "apos-rel-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 'O'Brien.done'", "apos-rel-squote-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) CI/CD 完成 ok.done", "slash-word-then-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 2026/12/01 進度 1/2 完成 ok.done", "date-fraction-then-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 1 / 2 完成 A: ok.done", "math-slash-and-label-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {comma_real.resolve()}", "comma-inside-real"),
        (f'【完成待收尾】[交付]({ext_deliver_str}#L1-L2) "{hash_real.resolve()}"', "dquote-and-deliver-frag"),
        (f'【完成待收尾】[交付]({ext_deliver_str}) 回報："已完成，見 {done_file.resolve()} 並通過"', "dquote-sentence-not-eaten"),
        (f'【完成待收尾】[交付]({ext_deliver_str}) 回報："見 {done_file.resolve()}"', "dquote-prefix-not-eaten"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) <{apos_real.resolve()}>", "angle-delim"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 3 < 5 且 {done_file.resolve()} 且 5 > 3", "math-lt-gt"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) file://evilhost/share/missing.done {done_file.resolve()}", "remote-then-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) {done_file.resolve()} https://example.com/missing.done", "real-then-https"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) https://example.com/missing.done,{done_file.resolve()}", "https-comma-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) ./ok.done", "dot-rel-ok"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) ({(repo / 'missing.done').resolve()}) final.done", "paren-wrapped-then-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) (見 {(repo / 'readme.txt').resolve()}) final.done", "paren-non-done-then-real"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，另外 ok.done", "cjk-comma-then-space-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，CI/CD ok.done", "cjk-comma-then-cicd-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，2026/12/01 ok.done", "cjk-comma-then-date-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，2026/12/01：完成 ok.done", "r19-d2-date-fwcolon-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，1/2（附註） ok.done", "r19-d2-frac-fwparen-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，(1/tmp/foo/missing) ok.done", "r19-paren-glued-then-ok"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，CI/CD: ok.done", "r21-cicd-colon-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，CI/CD: {done_file.resolve()}", "r21-cicd-colon-sp-abs"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，CI/CD：{done_file.resolve()}", "r21-cicd-fwcolon-abs"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，(1/) ok.done", "r21-closed-paren-slash-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，(1/、) ok.done", "r21-closed-paren-slash-stop-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，(報告\\) ok.done", "r21-closed-paren-bslash-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，(1/ final.done) ok.done", "r21-dangling-inside-paren-then-ok"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}{os.sep}，另外 ok.done", "r21-trailing-sep-dir-comma-rel"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'M1').resolve()}，報告\\、{done_file.resolve()}", "r21-dangling-then-abs"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'M1').resolve()}，報告\\ final.done，ok.done", "r21-dangling-done-then-comma-ok"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，{done_file.resolve()}", "cjk-comma-then-abs-direct"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，見：{done_file.resolve()}", "cjk-comma-then-fwcolon-abs"),
        (f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，見 {done_file.resolve()}", "cjk-comma-then-space-abs"),
    ):
        info_ok_extra = collector.probe_t3_threads(
            ext_repo, t3_runner=lambda _p: raw,
            t3_show_runner=lambda _tid, _b=body_ok: _b,
            tag_cache=state / "cockpit" / f"cache-{tag}.json",
        )
        assert info_ok_extra["threads"][0]["done_marker"] is True, tag
        gc_ok_extra = threads_gov.evaluate_gc_dry_run(
            [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_ok_extra}], set(), now=NOW, log_path=log_path
        )
        assert gc_ok_extra["proposals"][0]["artifacts_verified"] is True, tag

    # 4. R12/R13/R14/R15 fail-closed 防回歸：
    #    - 存在短前綴但不完整之長檔名（無論結尾有無 ! / ? / ** / ： / ~~ / .bak / #foo 均絕不回退 ok.done）；
    #    - 副檔名續接（ok.done.bak、ok.done..bak）、#/? 片段偽造、含撇號／括號不存在檔名；
    #    - 全形冒號（：）、表格線（|）、HTML（<br>）、省略號（...）與黏著前綴（1C:\、1\\?\C:\、1file:///）後之尾段絕不外洩
    missing_prefix_full = str((repo / "ok.done missing-tail.done").resolve())
    hash_fake = f"{done_file.resolve()}#missing.done"
    apos_fake = str((repo / "O'Brien final.done").resolve())
    pf_missing = str((pf_dir / "missing.done final.done").resolve())
    ext_missing_multi = (
        f"\\\\?\\{(repo / 'missing final.done').resolve()}"
        if os.name == "nt"
        else str((repo / "missing final.done").resolve())
    )
    for bad_extra, tag in (
        (missing_prefix_full, "existing-prefix-missing-full"),
        (f"{missing_prefix_full}!", "r14-d2-bang"),
        (f"{missing_prefix_full}?", "r14-d2-qmark"),
        (f"**{missing_prefix_full}**", "r14-d2-bold"),
        (f"~~{missing_prefix_full}~~", "r14-d2-strike"),
        (f"{missing_prefix_full}：已驗證", "r14-d2-fw-colon"),
        (f"{missing_prefix_full}.bak", "r14-d2-bak"),
        (f"{missing_prefix_full}#L1", "r14-d2-hash"),
        (f"{apos_fake}：已驗證", "r14-d1-apos-fw-colon"),
        (r"\missing.done final.done：完成", "r14-d1-root-bs-fw-colon"),
        (r"\unwritten folder\missing final.done：完成", "r14-d1-root-bs-dir-fw-colon"),
        (r"\\server\share\missing final.done：完成", "r14-d1-unc-fw-colon"),
        ("file://evilhost/share/missing.done final.done：完成", "r14-d1-rfile-fw-colon"),
        ("./missing.done final.done：完成", "r14-d1-dot-rel-fw-colon"),
        (f"{ext_missing_multi}：完成", "r14-d1-ext-win-fw-colon"),
        (f"|{apos_fake}|通過|", "r14-d3-md-table"),
        (f"{apos_fake}<br>通過", "r14-d3-html-br"),
        (f"{apos_fake}...", "r14-d3-ellipsis"),
        (f"1{(repo / 'missing final.done').resolve()}", "r14-d4-digit-glued"),
        (f"1{ext_done_str}", "r14-d4-digit-glued-ext"),
        (f"１{ext_done_str}", "r15-fw-digit-glued-ext"),
        (f"1{file_uri_done}", "r14-d4-digit-glued-file"),
        (f"１{file_uri_done}", "r15-fw-digit-glued-file"),
        ("1../missing.done final.done", "r14-d4-digit-glued-parent"),
        ("1C:missing.done final.done", "r14-d4-digit-glued-win-rel"),
        ("1/tmp/foo/missing final.done", "r15-b1-posix-digit-glued"),
        ("1/missing.done final.done", "r15-b1-posix-digit-glued-short"),
        (r"1\missing.done final.done", "r15-b1-bslash-digit-glued"),
        (r"見\missing.done final.done", "r15-b1-bslash-cjk-glued"),
        (r"~\missing final.done", "r15-b1-bslash-tilde-glued"),
        ("->/missing final.done", "r15-b1-slash-arrow-glued"),
        ("~/missing final.done", "r15-b1-slash-tilde-glued"),
        (r"報告\missing final.done", "r15-b1-cjk-subdir-bslash-multi"),
        ("報告/missing.done final.done", "r15-b1-cjk-subdir-slash-multi"),
        (f"{(repo / 'M1 驗收：final.done').resolve()}", "r15-b3-mid-fw-colon"),
        (f"{(repo / 'M1 驗收！final.done').resolve()}", "r15-b3-mid-fw-bang"),
        (f"{(repo / 'M1 驗收？final.done').resolve()}", "r15-b3-mid-fw-qmark"),
        (f"{repo.resolve()}\\M1*final.done", "r15-b3-mid-star"),
        (f"{repo.resolve()}\\M1|final.done", "r15-b3-mid-pipe"),
        (f"{repo.resolve()}\\M1<final.done", "r15-b3-mid-lt"),
        (f"{repo.resolve()}\\M1>final.done", "r15-b3-mid-gt"),
        (f"{(repo / 'M1 驗收，final.done').resolve()}", "r16-d3-mid-cjk-comma"),
        (f"{(repo / 'M1 驗收。final.done').resolve()}", "r16-d3-mid-cjk-period"),
        (f"{(repo / 'M1 驗收；final.done').resolve()}", "r16-d3-mid-cjk-semi"),
        (f"{(repo / 'M1 驗收、final.done').resolve()}", "r16-d3-mid-cjk-ideog-comma"),
        (f'{repo.resolve()}\\M1 驗收"final.done', "r16-d3-mid-dquote"),
        (f"{repo.resolve()}\\M1 驗收`final.done", "r16-d3-mid-backtick"),
        (f"{(repo / 'x.done.bak' / 'M1，final.done').resolve()}", "r17-f2-donebak-cjk-comma"),
        (f"{(repo / 'x.done.bak' / 'M1。final.done').resolve()}", "r17-f2-donebak-cjk-period"),
        (f"{(repo / 'x.done.bak' / 'M1；final.done').resolve()}", "r17-f2-donebak-cjk-semi"),
        (f"{(repo / 'x.done.bak' / 'M1、final.done').resolve()}", "r17-f2-donebak-ideog-comma"),
        (f'{repo.resolve()}\\x.done.bak\\M1"final.done', "r17-f2-donebak-dquote"),
        (f"{repo.resolve()}\\x.done.bak\\M1`final.done", "r17-f2-donebak-backtick"),
        (f"{(repo / 'missing.done').resolve()} 說明 M1，final.done", "r17-f2-early-done-cjk-comma"),
        (f"{(repo / 'x.done.bak' / 'M1，報告').resolve()}\\missing final.done", "r18-n1-donebak-comma-bslash"),
        (f"{(repo / 'x.done.bak' / 'M1，報告').resolve()}/missing.done final.done", "r18-n1-donebak-comma-slash"),
        (f"{(repo / 'missing.done').resolve()} 說明，報告\\missing final.done", "r18-n1-early-done-comma-bslash"),
        (f"{(repo / 'missing.done').resolve()} 說明。見\\missing.done final.done", "r18-n1-early-done-period-bslash"),
        (f'{repo.resolve()}\\x.done.bak\\M1"報告\\missing final.done', "r18-n1-donebak-dquote-bslash"),
        (f"{(repo / 'M1，報告').resolve()}\\missing final.done", "r18-n1-plain-comma-bslash"),
        (f"{(repo / 'x.done.bak' / 'M1，報告').resolve()}\\missing，final.done", "r18-n1-chained-hardstop"),
        (f"{(repo / 'M1，1').resolve()}/tmp/foo/missing final.done", "r18-n1-comma-digit-posix"),
        (f"{(repo / 'M1').resolve()}，(1/tmp/foo/missing final.done", "r19-d1-paren-digit-posix"),
        (f"{(repo / 'M1').resolve()}，說明：1/tmp/foo/missing final.done", "r19-d1-fwcolon-digit-posix"),
        (f"{(repo / 'x.done.bak' / 'M1').resolve()}，a,1/tmp/missing final.done", "r19-d1-comma-digit-posix"),
        (f"{(repo / 'missing.done').resolve()} 說明，「1/tmp/missing final.done", "r19-d1-quote-digit-posix"),
        (f"{(repo / 'M1').resolve()}，(a)final.done", "r19-local-paren-tail-closed"),
        (f"{(repo / 'M1').resolve()}，報告\\ final.done", "r20-n1-dangling-bslash"),
        (f"{(repo / 'M1').resolve()}，1/ final.done", "r20-n1-dangling-digit-slash"),
        (f"{(repo / 'M1').resolve()}，\\ final.done", "r20-n1-dangling-bare-bslash"),
        (f"{(repo / 'M1').resolve()}，說明：1\\ final.done", "r20-n1-dangling-fwcolon-bslash"),
        (f"{(repo / 'M1').resolve()}，報告\\、 final.done", "r20-n1-dangling-bslash-ideog"),
        (
            f"\\\\?\\{(repo / 'M1').resolve()}，報告\\ final.done"
            if os.name == "nt"
            else r"\\?\C:\no\M1，報告\ final.done",
            "r20-n1-ext-dangling-bslash",
        ),
        (f"{(repo / 'M1' / '報告').resolve()}\\ final.done", "r20-n1-ctrl-no-hardstop"),
        (f"{(repo / 'M1').resolve()}，(1/ final.done", "r20-n1-dangling-unclosed-paren-slash"),
        (f"{(repo / 'M1').resolve()}，1/、 final.done", "r20-n1-dangling-digit-slash-ideog"),
        (f"{(repo / 'M1').resolve()}，/ final.done", "r21-dangling-bare-slash"),
        (f"{(repo / 'M1').resolve()}，docs/ final.done", "r21-dangling-word-slash"),
        (f"{(repo / 'M1').resolve()}，docs/sub/ final.done", "r21-dangling-nested-slash"),
        (f"{(repo / 'M1').resolve()}，docs/sub/、 final.done", "r21-dangling-nested-slash-ideog"),
        (f"{(repo / 'M1').resolve()}，docs/sub\\missing final.done", "r21-mixed-slash-bslash-tail"),
        (f"{(repo / 'M1').resolve()}，docs/sub\\ final.done", "r21-mixed-slash-dangling-bslash"),
        (f"{(repo / 'M1').resolve()}，報告/, final.done", "r21-dangling-slash-comma"),
        (f"{(repo / 'M1').resolve()}，報告/： final.done", "r21-dangling-slash-fwcolon"),
        (f"{(repo / 'M1').resolve()}，報告/: final.done", "r21-dangling-slash-colon"),
        (f"{(repo / 'M1').resolve()}，報告\\\\、 final.done", "r21-dangling-double-bslash-ideog"),
        (f"{(repo / 'M1').resolve()}，//、 final.done", "r21-dangling-double-slash-ideog"),
        (f"{(repo / 'M1').resolve()}，a/b//c final.done", "r21-nested-double-slash-tail"),
        (r"docs/sub\missing final.done", "r21-top-mixed-slash-bslash"),
        ("a/b//missing final.done", "r21-top-nested-double-slash"),
        ("sub/../missing final.done", "r21-top-nested-parent-no-done"),
        ("a/b/../missing final.done", "r21-top-deep-parent-no-done"),
        ("=>/missing final.done", "r16-d1-fat-arrow-glued"),
        ("M1：final.done", "r15-b3-rel-fw-colon"),
        (f"{done_file.resolve()}:missing.done", "r15-ntfs-ads-fake"),
        (f"{done_file.resolve()}.bak", "ext-bak-abs"),
        (f"{done_file.resolve()}..bak", "ext-double-dot-bak-abs"),
        (f"{done_file.resolve()}.2026", "ext-num-abs"),
        ("ok.done.bak", "ext-bak-rel"),
        (hash_fake, "hash-fake-abs"),
        ("ok.done#missing.done", "hash-fake-rel"),
        ("[完成](ok.done#missing.done)", "hash-fake-md"),
        (f"{file_uri_done}#missing.done", "hash-fake-uri"),
        (f"{file_uri_done}?x=1.done", "query-fake-uri"),
        (apos_fake, "apos-fake-abs"),
        ("O'final.done", "apos-fake-rel"),
        ("missing(1)final.done", "paren-fake-rel"),
        ("missing（1）final.done", "fw-paren-fake-rel"),
        ("missing[1]final.done", "bracket-fake-rel"),
        (r"\missing.done final.done", "root-rel-bslash-multi"),
        (r"\unwritten folder\missing final.done", "root-rel-bslash-dir"),
        (r"路徑:\missing.done final.done", "cjk-label-bslash-multi"),
        (r"path:\missing.done final.done", "ascii-label-bslash-multi"),
        ("路徑://server/share/missing.done final.done", "cjk-label-unc-multi"),
        (r"..\missing.done final.done", "parent-bslash-multi"),
        ("../missing.done final.done", "parent-slash-multi"),
        (r"見..\missing.done final.done", "cjk-parent-bslash-multi"),
        ("見../missing.done final.done", "cjk-parent-slash-multi"),
        ("sub/../missing.done final.done", "nested-parent-slash-multi"),
        ("./missing.done final.done", "dot-rel-multi"),
        ("報告/final.done", "cjk-rel-dir"),
        (r"報告\final.done", "cjk-rel-dir-bslash"),
        ("/final.done", "root-rel-slash"),
        ("見//server/share/missing.done final.done", "cjk-unc"),
        ("file://evilhost/share/missing.done final.done", "remote-file"),
        ("file://[::1]/final.done", "remote-file-ipv6"),
        ("file://[::1]/missing.done final.done", "remote-file-ipv6-multi"),
        ("https://[::1]/final.done", "https-ipv6"),
        ("網址:https://[::1]/final.done", "label-https-ipv6"),
        ("https://[fe80::1%25eth0]/final.done", "scoped-https-ipv6"),
        ("路徑:C:missing.done final.done", "label-drive-rel"),
        (pf_missing, "pf-missing-multi"),
        (r"\\server\share\dir (1)\missing.done final.done", "unc-paren-multi"),
    ):
        info_bx = collector.probe_t3_threads(
            ext_repo, t3_runner=lambda _p: raw,
            t3_show_runner=lambda _tid, _b=bad_extra: f"【完成待收尾】[交付]({ext_deliver_str}) {_b}",
            tag_cache=state / "cockpit" / f"cache-{tag}.json",
        )
        assert info_bx["threads"][0]["done_marker"] is False, tag
        gc_bx = threads_gov.evaluate_gc_dry_run(
            [{"id": "WinDrv", "name": "WinDrv", "path": str(ext_repo), "t3": info_bx}], set(), now=NOW, log_path=log_path
        )
        assert gc_bx["proposals"][0]["artifacts_verified"] is False, tag

    # 4b. R16 D1 / R17 F1 跨平台鎖定：Windows 本機亦驗證 POSIX 絕對路徑於各分隔符與中段硬停後完整抽出，而 ->/ 與 =>/ 仍拒
    for posix_sample in (
        "x,/tmp/m1abc/WinDrv/ok.done",
        "https://example.com/missing.done,/tmp/m1abc/WinDrv/ok.done",
        "x;/tmp/m1abc/WinDrv/ok.done",
        "<br>/tmp/m1abc/WinDrv/ok.done",
        "{/tmp/m1abc/WinDrv/ok.done}",
        "(/x)/tmp/m1abc/WinDrv/ok.done",
        "[x]/tmp/m1abc/WinDrv/ok.done",
        "（註）/tmp/m1abc/WinDrv/ok.done",
        "【註】/tmp/m1abc/WinDrv/ok.done",
        "「註」/tmp/m1abc/WinDrv/ok.done",
        "見 /tmp/m1abc/WinDrv/docs，/tmp/m1abc/WinDrv/ok.done",
        "見 /tmp/m1abc/WinDrv/docs，見：/tmp/m1abc/WinDrv/ok.done",
        "見 /tmp/m1abc/WinDrv/docs，見 /tmp/m1abc/WinDrv/ok.done",
    ):
        assert "/tmp/m1abc/WinDrv/ok.done" in collector._extract_done_candidates(posix_sample), posix_sample
    assert collector._extract_done_candidates("->/missing final.done") == []
    assert collector._extract_done_candidates("=>/missing final.done") == []
    for posix_dangling in (
        "/tmp/m1abc/WinDrv/M1，報告\\ final.done",
        "/tmp/m1abc/WinDrv/M1，1/ final.done",
        "/tmp/m1abc/WinDrv/M1，報告\\、 final.done",
        "/tmp/m1abc/WinDrv/M1，1/、 final.done",
        "/tmp/m1abc/WinDrv/M1，(1/ final.done",
        "/tmp/m1abc/WinDrv/M1，docs/sub/ final.done",
    ):
        assert "final.done" not in collector._extract_done_candidates(posix_dangling), posix_dangling
    if os.name == "nt":
        info_win_cjk = collector.probe_t3_threads(
            ext_repo, t3_runner=lambda _p: raw,
            t3_show_runner=lambda _tid: f"【完成待收尾】[交付]({ext_deliver_str}) 見 {(repo / 'docs').resolve()}，見{done_file.resolve()}",
            tag_cache=state / "cockpit" / "cache-win-cjk-drive.json",
        )
        assert info_win_cjk["threads"][0]["done_marker"] is True

    # 5. 線性效能防回歸（B2 / R16 D2 / N1）：涵蓋連續空白、全形空白、連續字母、未閉合 ](、巢狀斜線、a/x.done!、a/x.done:見 與 md 連結中段/尾端多空白
    import time as _time
    for perf_tag, stress_line in (
        ("k-a", ("k:a " * 4000) + f"{done_file.resolve()}.bak"),
        ("spaces-64k", f"{repo.resolve()}\\x" + (" " * 65536) + "y.done"),
        ("ideog-spaces-32k", f"{repo.resolve()}\\x" + ("\u3000" * 32768) + "y.done"),
        ("ascii-128k", ("a" * 131072) + " x.done"),
        ("unclosed-md-32k", ("](" * 32768) + "a) x.done"),
        ("deep-slash-64k", ("a/" * 32768) + "x.done"),
        ("deep-slash-16k", ("a/" * 8192) + "x.done"),
        ("slash-done-bang-4k", ("a/x.done!" * 4096) + "a/x.done"),
        ("slash-done-colon-4k", ("a/x.done:見" * 4096) + "a/x.done"),
        ("md-title-spaces-32k", "[x](foo" + (" " * 32768) + ") x.done"),
        ("md-mid-spaces-32k", "[x](foo" + (" " * 32768) + "bar) x.done"),
        ("dangling-bs-4k", f"{repo.resolve()}\\M1" + ("，報告\\ " * 4096) + "final.done"),
        ("dangling-slash-4k", f"{repo.resolve()}\\M1" + ("，docs/sub/ " * 4096) + "final.done"),
    ):
        t0 = _time.perf_counter()
        assert collector._find_existing_done_marker(stress_line, ext_repo) == "", perf_tag
        assert (_time.perf_counter() - t0) < 0.5, perf_tag

    # 6. 快取升版 v17 -> v18：舊版快取（錯誤將 ok.done#missing.done 記成 True）必須僅重讀一次並覆寫為 v18 且維持 False
    stale_cache = state / "cockpit" / "cache-v17-upgrade.json"
    stale_cache.parent.mkdir(parents=True, exist_ok=True)
    stale_cache.write_text(
        json.dumps(
            {
                "version": 17,
                "entries": {
                    "t-win": {
                        "v": 17,
                        "updated_at": raw[0]["updatedAt"],
                        "status_tag": "【完成待收尾】",
                        "deliverable_hint": True,
                        "deliverable_ref": str(real_deliver.resolve()),
                        "done_marker": True,
                        "done_marker_path": str(done_file.resolve()),
                        "has_schedule": False,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    show_calls = {"n": 0}

    def _show_once(_tid: str) -> str:
        show_calls["n"] += 1
        return f"【完成待收尾】[交付]({ext_deliver_str}) {hash_fake}"

    info_v18_a = collector.probe_t3_threads(ext_repo, t3_runner=lambda _p: raw, t3_show_runner=_show_once, tag_cache=stale_cache)
    info_v18_b = collector.probe_t3_threads(ext_repo, t3_runner=lambda _p: raw, t3_show_runner=_show_once, tag_cache=stale_cache)
    assert show_calls["n"] == 1
    assert info_v18_a["threads"][0]["done_marker"] is False
    assert info_v18_b["threads"][0]["done_marker"] is False
    saved_doc = json.loads(stale_cache.read_text(encoding="utf-8"))
    assert saved_doc["version"] == collector.TAG_CACHE_VERSION == 18

def test_deskcat_agy_snapshot_is_authoritative_and_preserves_history(tmp_path: Path):
    import account_pool
    import dispatch
    import profiles

    rows, mine = _eleven()
    iid = "antigravity_ryan"
    rows = [row for row in rows if row["id"] == iid]
    state = tmp_path / "state"
    now = datetime.fromtimestamp(1796000000, tz=UTC)
    path = account_pool.deskcat_config_dir(tmp_path) / "quota_v1.json"
    path.parent.mkdir(parents=True)
    entry = {
        "accountId": f"ag:{iid}", "provider": "antigravity", "bindings": {"t3InstanceId": iid},
        "updatedAt": 1796000000, "stale": True, "agyConnected": True,
        "windows": [{"span": "5h", "family": "gemini", "remainingPercent": 37, "resetsAt": 1796003600}],
    }
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": [entry, {**entry, "accountId": "ag:other"}]}), encoding="utf-8")
    assert list(account_pool.deskcat_agy_snapshot(tmp_path)) == [iid]
    own = {"quota": {"source": "agy_usage", "buckets": {"gemini": {"five_hour_remaining_pct": 91}}}}
    quota = account_pool.effective_agy_quota(own, iid, tmp_path)
    assert quota["source"] == "deskcat" and quota["stale"] and quota["connected"]
    assert quota["buckets"]["gemini"]["five_hour_remaining_pct"] == 37

    view = account_pool.quota_view_data(state, dispatch.policy(profiles.DATA), mine, rows, home=tmp_path, now=now)
    summary = collector._collect_accounts_summary_b2(
        state, accounts_collector=lambda *_args, **_kwargs: {**view, "available": True},
    )
    # 2026-12-02 驗收 P0：過期（stale）觀測不再折成可用餘額；逐桶數字、觀測時間與 stale 原樣帶給前端
    assert summary["accounts"] == [{
        "instance": iid, "provider": "agy", "source": "deskcat", "used_pct": None, "resets_at": None,
        "observed_at": iso(now),
        "buckets": {
            "gemini": {"five_hour_remaining_pct": 37.0, "weekly_remaining_pct": None,
                       "five_hour_resets_at": iso(now + timedelta(hours=1)), "weekly_resets_at": None,
                       "quota_state": "unknown", "stale": True},
            "3p": {"five_hour_remaining_pct": None, "weekly_remaining_pct": None,
                   "five_hour_resets_at": None, "weekly_resets_at": None,
                   "quota_state": "unknown", "stale": True},
        },
        "rejection": None,
    }]

    entry["windows"] = []
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": [entry]}), encoding="utf-8")
    # P-11（2026-12-04 拍板）：DeskCat 條目沒有任何窗口數字時，退回本機有效額度來源；本機也沒有數字時才保留 DeskCat 空條目
    fallback = account_pool.effective_agy_quota(own, iid, tmp_path)
    assert fallback["source"] == "agy_usage"
    assert fallback["buckets"]["gemini"]["five_hour_remaining_pct"] == 91
    empty_local = account_pool.effective_agy_quota({}, iid, tmp_path)
    assert empty_local["buckets"] == {} and empty_local["connected"] is True


def test_long_running_thread_keeps_active_lane_and_registered_mobile_link(short_tmp: Path, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-30T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-11-30T00:00:00Z")
    state = short_tmp / "s"
    _project(state, short_tmp, "Project", main_thread="main-active")
    threads_gov.register_mainline(state, "Project", "main-active")
    ov = collector.collect_overview(
        state, now=NOW, default_repo_root=None,
        t3_runner=lambda _: [_thread("worker", "running", itemCount=1000)],
    )
    project = ov["projects"][0]
    assert project["t3"]["overloaded_count"] == 1
    assert project["lane"] == "active"
    assert project["mainline"]["link"].endswith("/threads/env/main-active")
    assert project["primary_t3_url"] == project["mainline"]["link"]
    assert "交接" not in project["commands"]["reconcile_prompt"]
