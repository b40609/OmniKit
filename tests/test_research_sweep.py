"""omnikit-research 的 sweep.py：PR #29 跨家審查（11-30，GPT 判 BLOCK）13 條的回歸測試。

每條一組測試，對應審查編號（P0、P1-2 … P2-13）。全部不連外：gh、網路、Exa 都用替身。
要確認測試在修正前是紅的：把舊版 sweep.py、SKILL.md 存到別處，用環境變數指過去再跑，例如
  OMNIKIT_SWEEP_PATH=<舊 sweep.py> OMNIKIT_RESEARCH_SKILL_MD=<舊 SKILL.md> pytest tests/test_research_sweep.py
"""
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SWEEP = Path(os.environ.get("OMNIKIT_SWEEP_PATH") or ROOT / "engine/skills/omnikit-research/scripts/sweep.py")
SKILL_MD = Path(os.environ.get("OMNIKIT_RESEARCH_SKILL_MD") or ROOT / "engine/skills/omnikit-research/SKILL.md")
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}

# 子程序用的小程式：照路徑載入 sweep.py，依角色跑一段（假的管道、等訊號檔）
HELPER = r'''
import importlib.util, json, sys, time
from pathlib import Path

spec = importlib.util.spec_from_file_location("sweep_under_test", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
role = sys.argv[2]


def wait_for(path, limit=60):
    deadline = time.time() + limit
    while not Path(path).exists():
        if time.time() > deadline:
            raise SystemExit(f"等不到 {path}")
        time.sleep(0.02)


if role == "channels":
    ledger, started, go = sys.argv[3:6]

    def fake(keyword, limit, topics=(), only=None, **kw):
        Path(started).write_text("1", encoding="utf-8")
        wait_for(go)
        return {ch: {"rows": [{"name": "x/from-channels", "stars": 7}], "notes": [], "error": None,
                     "skipped": None, "rate_limited": False} for ch in only}

    m.run_channels = fake
    sys.exit(m.main(["channels", "kw-a", "--ledger", ledger]))
elif role == "add":
    ledger, group, *names = sys.argv[3:]
    sys.exit(m.main(["add", ledger, "--group", group, "--channel", "web-en", "--names", *names]))
elif role == "adds":
    ledger, prefix, n, go = sys.argv[3:7]
    wait_for(go)
    for i in range(int(n)):
        m.main(["add", ledger, "--group", f"{prefix}{i}", "--channel", "web-en", "--names", f"{prefix}/n{i}"])
elif role == "hold":
    ledger, started, go = sys.argv[3:6]
    with m.file_lock(m.lock_path(ledger)):
        Path(started).write_text("1", encoding="utf-8")
        wait_for(go)
        led = m.load(ledger)
        m.record(led, "held", "web-en", ["h/held"])
        m.save(ledger, led)
elif role == "skills":
    stamp, gap, go, out = sys.argv[3:7]
    m.SKILLS_STAMP = Path(stamp)
    m.SKILLS_GAP = float(gap)
    wait_for(go)

    def fetch(url):
        with open(out, "a", encoding="utf-8") as f:
            f.write(repr(time.time()) + "\n")
        return {"skills": []}

    m.ch_skills("architecture diagram", 5, fetch)
'''


def load_sweep():
    spec = importlib.util.spec_from_file_location("omnikit_sweep_under_test", SWEEP)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def sw(monkeypatch, tmp_path):
    m = load_sweep()
    # skills.sh 的跨程序時間戳不要寫到真的暫存資料夾
    monkeypatch.setattr(m, "SKILLS_STAMP", tmp_path / "stamp" / "skills-sh.stamp", raising=False)
    return m


@pytest.fixture
def helper(tmp_path):
    p = tmp_path / "helper.py"
    p.write_text(HELPER, encoding="utf-8")
    return p


def spawn(helper, *args):
    return subprocess.Popen([sys.executable, str(helper), str(SWEEP), *map(str, args)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=ENV)


def run(helper, *args):
    return subprocess.run([sys.executable, str(helper), str(SWEEP), *map(str, args)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=ENV, timeout=120, check=False)


def wait_file(path, proc=None, limit=60):
    deadline = time.time() + limit
    while not Path(path).exists():
        if proc is not None and proc.poll() is not None:
            _, err = proc.communicate()
            pytest.fail(f"子程序先結束了（exit {proc.returncode}）：{err[-500:]}")
        assert time.time() < deadline, f"等不到 {path}"
        time.sleep(0.02)


def full_group(sw, led, name, names=(), web="web-en", extra=()):
    """一組把該查的管道都成功查過（names 記在網頁那個管道）。"""
    for ch in (*sw.required_channels(led), web, *extra):
        sw.record(led, name, ch, list(names) if ch == web else [])


def fake_result(only, rows=None):
    return {ch: {"rows": list(rows or []), "notes": [], "error": None, "skipped": None, "rate_limited": False}
            for ch in only}


def write_ledger(path, ledger):
    path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")


def read_ledger(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------- P0（1）channels 連網後才在鎖內重讀、合併 ----------

def test_p0_channels_keeps_add_made_while_network_was_running(tmp_path, helper):
    """A 跑 channels（連網卡住），B 在這段時間 add；A 回來後 B 的資料要還在。"""
    led, started, go = tmp_path / "led.json", tmp_path / "started", tmp_path / "go"
    write_ledger(led, {"groups": [], "budget": 12})
    a = spawn(helper, "channels", led, started, go)
    try:
        wait_file(started, a)
        b = run(helper, "add", led, "kw-b", "y/from-add")
        assert b.returncode == 0, b.stderr
        go.write_text("1", encoding="utf-8")
        _, err = a.communicate(timeout=120)
    finally:
        if a.poll() is None:
            a.kill()
    assert a.returncode == 0, err
    groups = {g["group"]: g for g in read_ledger(led)["groups"]}
    assert groups["kw-b"]["channels"]["web-en"]["names"] == ["y/from-add"], "等待期間 add 的資料被舊快照蓋掉"
    assert {"github-topic", "github-keyword", "exa"} <= set(groups["kw-a"]["channels"])


def test_p0_writer_waits_for_lock_holder_then_merges(tmp_path, helper):
    """另一個程序拿著帳本鎖時，add 要等它放鎖，再在新內容上合併（兩邊都留著）。"""
    led, started, go = tmp_path / "led.json", tmp_path / "started", tmp_path / "go"
    write_ledger(led, {"groups": []})
    h = spawn(helper, "hold", led, started, go)
    procs = [h]
    try:
        wait_file(started, h)
        b = spawn(helper, "add", led, "kw-b", "y/b")
        procs.append(b)
        time.sleep(1.0)
        assert b.poll() is None, "鎖被別人拿著，add 不該直接寫完"
        go.write_text("1", encoding="utf-8")
        h.communicate(timeout=60)
        _, berr = b.communicate(timeout=60)
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    assert h.returncode == 0 and b.returncode == 0, berr
    groups = {g["group"] for g in read_ledger(led)["groups"]}
    assert groups == {"held", "kw-b"}


def test_p0_concurrent_adds_lose_nothing(tmp_path, helper):
    led, go = tmp_path / "led.json", tmp_path / "go"
    write_ledger(led, {"groups": []})
    procs = [spawn(helper, "adds", led, p, 12, go) for p in ("a", "b")]
    go.write_text("1", encoding="utf-8")
    for p in procs:
        _, err = p.communicate(timeout=300)
        assert p.returncode == 0, err
    assert len(read_ledger(led)["groups"]) == 24


def test_p0_save_is_atomic_and_leaves_no_temp(sw, tmp_path):
    path = tmp_path / "led.json"
    with sw.locked_ledger(path) as led:
        sw.record(led, "g", "web-en", ["x/y"])
    assert read_ledger(path)["groups"][0]["group"] == "g"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["led.json", "led.json.lock"]
    with pytest.raises(RuntimeError), sw.locked_ledger(path) as led:
        led["groups"].clear()
        raise RuntimeError("中途失敗")
    assert read_ledger(path)["groups"], "區塊中途失敗不能寫回"


# ---------- P1（2）整次的管道要至少成功一次 ----------

def test_once_channels_need_at_least_one_success(sw):
    led = {"groups": []}
    full_group(sw, led, "g1", ["x/a"], extra=("related",))
    sw.record(led, "g1", "web-zh", [], "HTTP Error 429: Too Many Requests")
    sw.record(led, "g1", "hn", [], "HTTP Error 429: Too Many Requests")
    full_group(sw, led, "g2")
    sw.record(led, "g2", "hn", [], "URLError: 連不上")
    st = sw.status(led)
    assert "web-zh" in st["once_missing"] and "hn" in st["once_missing"]
    assert not st["stop"]
    sw.record(led, "g2", "web-zh", [])
    sw.record(led, "g2", "hn", [], hits=3)
    sw.record(led, "g1", "hn", [], hits=2)
    assert sw.status(led)["once_missing"] == []


# ---------- P1（3）同組先前結果不能遮蔽後續限速 ----------

def base_two_groups(sw):
    led = {"groups": []}
    full_group(sw, led, "g1", ["x/a"], extra=("hn", "web-zh", "related"))
    full_group(sw, led, "g2", extra=("hn",))
    assert sw.status(led)["streak"] == 1
    return led


def test_later_rate_limit_in_same_group_is_not_masked(sw):
    led = base_two_groups(sw)
    full_group(sw, led, "g3")
    sw.record(led, "g3", "github-keyword", [], hits=20)       # 第一次 channels 成功
    sw.record(led, "g3", "github-keyword", [], "RuntimeError: HTTP 403: API rate limit exceeded", hits=0)
    st = sw.status(led)
    row = st["groups"][-1]
    assert row["degraded"] == ["github-keyword"] and row["rate_limited"] == ["github-keyword"]
    assert st["streak"] == 1, "這組有限速，不能推進連續數"


def test_any_error_in_group_marks_degraded(sw):
    led = base_two_groups(sw)
    full_group(sw, led, "g3")
    sw.record(led, "g3", "exa", [], "URLError: 連不上")
    st = sw.status(led)
    assert st["groups"][-1]["degraded"] == ["exa"] and st["streak"] == 1


def test_add_names_on_script_channel_does_not_unmask_rate_limit(sw, tmp_path):
    path = tmp_path / "led.json"
    led = base_two_groups(sw)
    full_group(sw, led, "g3")
    sw.record(led, "g3", "exa", [], "RuntimeError: Exa 回錯誤：rateLimit exceeded")
    write_ledger(path, led)
    assert sw.main(["add", str(path), "--group", "g3", "--channel", "exa", "--names", "x/a"]) == 0
    st = sw.status(read_ledger(path))
    assert st["groups"][-1]["degraded"] == ["exa"] and st["streak"] == 1


def test_retry_success_after_rate_limit_recovers(sw):
    led = base_two_groups(sw)
    full_group(sw, led, "g3", extra=())
    sw.record(led, "g3", "exa", [], "RuntimeError: Exa 回錯誤：rateLimit exceeded")
    sw.record(led, "g3", "exa", [], hits=5)                    # 同一組重跑成功
    st = sw.status(led)
    assert st["groups"][-1]["degraded"] == [] and st["streak"] == 2


# ---------- P1（4）沒發出請求的管道記 skipped ----------

def test_unsent_requests_are_skipped_not_zero_results(sw):
    gh_calls = []

    def gh(args):
        gh_calls.append(args)
        return []

    res = sw.run_channels("架構圖 工具", 5, gh=gh, fetch=lambda url: {"servers": [], "skills": []},
                          exa=lambda p, s=None: (None, s), only=["github-topic", "mcp-registry", "skills-sh"])
    for ch in ("github-topic", "mcp-registry", "skills-sh"):
        assert res[ch].get("skipped"), f"{ch} 沒發請求要記 skipped"
        assert res[ch]["error"] is None and res[ch]["rows"] == []
    assert not any("--topic" in a for a in gh_calls)


def test_skipped_required_channel_holds_streak_and_is_not_checked(sw):
    led = base_two_groups(sw)
    for ch in sw.required_channels(led):
        if ch != "github-topic":
            sw.record(led, "g3", ch, [], hits=4)
    sw.record(led, "g3", "github-topic", [], skipped="關鍵字轉不出 GitHub topic", hits=0)
    sw.record(led, "g3", "web-zh", [])
    st = sw.status(led)
    row = st["groups"][-1]
    assert row["skipped"] == ["github-topic"] and "github-topic" in row["degraded"]
    assert st["streak"] == 1, "沒發請求的組不算零結果，不推進連續數"
    c = led["groups"][-1]["channels"]["github-topic"]
    assert "hits" not in c and not c["ok"]


def test_skipped_hn_does_not_count_for_whole_run(sw):
    led = {"groups": []}
    full_group(sw, led, "g1", extra=("web-zh", "related"))
    sw.record(led, "g1", "hn", [], skipped="沒查")
    sw.record(led, "g1", "hn", [], skipped="沒查")
    assert "hn" in sw.status(led)["once_missing"]


# ---------- P1（5）一手來源以文件計 ----------

def test_primary_sources_counted_per_document(sw):
    led = {"groups": [], "subquestions": ["停機條件"], "patterns": []}
    full_group(sw, led, "g1")
    for src in ("https://github.com/a/b/blob/main/x.py#L10", "https://github.com/a/b/blob/main/x.py#L20-L30",
                "a/b/src/y.ts:102-108", "a/b/src/y.ts:5", "https://docs.example.com/p?utm=1#sec",
                "https://docs.example.com/p/"):
        sw.note(led, "固定迭代上限", src, "1")
    assert sw.answer_state(led)["sources"]["停機條件"] == 3
    assert sw.norm_source("arxiv:1234") != sw.norm_source("arxiv:5678")


def test_two_anchors_of_one_document_do_not_satisfy_answer_stop(sw):
    led = {"groups": [], "subquestions": ["停機條件"], "patterns": []}
    for g in ("g1", "g2", "g3"):
        full_group(sw, led, g, extra=("hn", "web-zh", "related") if g == "g1" else ("hn",))
    sw.note(led, "固定迭代上限", "https://github.com/a/b/blob/main/x.py#L10", "1", group="g1")
    sw.note(led, "固定迭代上限", "https://github.com/a/b/blob/main/x.py#L99", "1", group="g1")
    st = sw.status(led)
    assert st["sources"]["停機條件"] == 1 and not st["stop_answer"]


# ---------- P1（6）星數查詢失敗記成未知 ----------

def test_failed_star_lookup_is_unknown_and_retried(sw):
    import datetime as dt
    led = {"groups": [{"group": "g", "channels": {"web-en": {"names": ["X/Y"], "errors": []}}}]}

    def broken(args):
        raise RuntimeError("HTTP 502: Bad Gateway")

    assert sw.price(led, gh=broken, today=dt.date(2026, 11, 30)) == 1
    assert led["stars"]["x/y"]["stars"] is None and led["stars"]["x/y"]["error"]
    assert sw.repos_without_stars(led) == ["x/y"], "查失敗的下次要補查"
    st = sw.status(led, 1000)
    assert st["unpriced"] == ["x/y"] and not st["stop_notable"]
    assert sw.price(led, gh=lambda a: {"full_name": "X/Y", "stargazers_count": 5000}) == 1
    assert led["stars"]["x/y"]["stars"] == 5000 and sw.repos_without_stars(led) == []


def test_legacy_zero_with_error_counts_as_unknown(sw):
    led = {"groups": [{"group": "g", "channels": {"web-en": {"names": ["x/y"], "errors": []}}}],
           "stars": {"x/y": {"stars": 0, "checked": "2026-11-29", "error": "HTTP 502"}}}
    assert sw.repos_without_stars(led) == ["x/y"]


# ---------- P1（7）預算 ----------

def budget_ledger(sw, path):
    led = {"groups": [], "budget": 3}
    for i in range(3):
        full_group(sw, led, f"b{i}", [f"x/n{i}"], extra=("hn", "web-zh", "related") if i == 0 else ())
    assert sw.status(led)["budget_reached"]
    write_ledger(path, led)


def test_channels_refuses_when_budget_reached(sw, tmp_path, monkeypatch, capsys):
    path = tmp_path / "led.json"
    budget_ledger(sw, path)
    calls = []
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k:
                        calls.append(kw) or fake_result(only))
    rc = sw.main(["channels", "kw-over", "--ledger", str(path)])
    assert rc != 0 and calls == [], "預算到了不能再連網"
    assert "預算到了" in capsys.readouterr().err
    assert "kw-over" not in {g["group"] for g in read_ledger(path)["groups"]}


def test_over_budget_flag_runs_and_is_recorded(sw, tmp_path, monkeypatch):
    path = tmp_path / "led.json"
    budget_ledger(sw, path)
    calls = []
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k:
                        calls.append(kw) or fake_result(only))
    assert sw.main(["channels", "kw-over", "--ledger", str(path), "--over-budget"]) == 0
    led = read_ledger(path)
    assert calls == ["kw-over"] and [f["group"] for f in led["over_budget_runs"]] == ["kw-over"]
    assert any("--over-budget" in g for g in sw.status(led)["gaps"])
    assert "預算到了還硬跑" in sw.report(led, 1000)


@pytest.mark.parametrize("bad", ["0", "-3", "abc"])
def test_budget_must_be_positive_integer(sw, tmp_path, bad):
    with pytest.raises(SystemExit) as e:
        sw.main(["init", str(tmp_path / "led.json"), "--question", "q", "--budget", bad])
    assert e.value.code == 2
    assert not (tmp_path / "led.json").exists()
    with pytest.raises(ValueError):
        sw.init_ledger({"groups": []}, "q", budget=0)


# ---------- P1（8）skills.sh 間隔跨程序 ----------

def test_skills_gap_reads_stamp_left_by_another_process(sw, tmp_path):
    stamp = tmp_path / "stamp" / "skills-sh.stamp"
    stamp.parent.mkdir(parents=True)
    stamp.write_text(repr(time.time()), encoding="utf-8")       # 另一個程序剛打完
    sw.SKILLS_STAMP = stamp
    slept = []
    sw.ch_skills("architecture diagram", 5, lambda url: {"skills": []}, sleep=slept.append)
    assert slept and slept[0] > sw.SKILLS_GAP - 1, "要照時間戳檔等滿間隔"
    assert float(stamp.read_text(encoding="utf-8")) > 0


def test_skills_gap_holds_across_two_processes(tmp_path, helper):
    stamp, go, out = tmp_path / "s" / "skills.stamp", tmp_path / "go", tmp_path / "times.txt"
    procs = [spawn(helper, "skills", stamp, 1.0, go, out) for _ in range(2)]
    time.sleep(0.3)
    go.write_text("1", encoding="utf-8")
    for p in procs:
        _, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
    times = sorted(float(x) for x in out.read_text(encoding="utf-8").split())
    assert len(times) == 2 and times[1] - times[0] >= 0.9, times


# ---------- P1（9）單一管道解析到非預期 JSON ----------

def fake_exa(payload, session=None):
    if payload.get("method") == "tools/call":
        return {"result": {"content": [{"type": "text", "text": "Title: t\nURL: https://github.com/e/x\n"}]}}, session
    return {"result": {}}, "sid"


def test_unexpected_json_is_caught_inside_the_channel(sw):
    res = sw.run_channels("architecture diagram", 5, gh=lambda a: [{"fullName": "a/b", "stargazersCount": "lots"}],
                          fetch=lambda url: [1, 2, 3], exa=fake_exa, only=["github-keyword", "hn", "npm", "exa"])
    assert res["hn"]["error"] and res["npm"]["error"]
    assert res["exa"]["rows"][0]["name"] == "e/x"
    assert res["github-keyword"]["rows"][0]["stars"] is None, "星數不是數字要清掉，不能讓後面排序炸掉"
    sw.pick(res, "architecture diagram", {"groups": []})


def test_bad_channel_does_not_block_ledger_write(sw, tmp_path, monkeypatch):
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": []})
    real = sw.run_channels
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k: real(
        kw, limit, topics, gh=lambda a: [], fetch=lambda url: ["not", "a", "dict"], exa=fake_exa, only=only))
    assert sw.main(["channels", "architecture diagram", "--ledger", str(path)]) == 0
    ch = read_ledger(path)["groups"][0]["channels"]
    assert ch["hn"]["errors"] and ch["exa"]["hits"] == 1


# ---------- P1（10）印出的 related 指令要加引號 ----------

def related_line(sw, tmp_path, monkeypatch, capsys, keyword, repo="x/awesome-a"):
    path = tmp_path / "dir with space" / "led.json"
    path.parent.mkdir()
    write_ledger(path, {"groups": []})
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k: {
        **fake_result(only), "awesome": {"rows": [{"name": repo, "stars": 9}], "notes": [], "error": None,
                                         "skipped": None, "rate_limited": False}})
    assert sw.main(["channels", keyword, "--ledger", str(path)]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if "related：" in x)
    return path, line.split("related：", 1)[1]


def test_related_hint_quotes_user_strings(sw, tmp_path, monkeypatch, capsys):
    kw = 'a"; echo PWNED; "b $(id) `x`'
    path, cmd = related_line(sw, tmp_path, monkeypatch, capsys, kw)
    tokens = shlex.split(cmd)
    assert tokens[-4:] == ["--ledger", str(path), "--group", kw], cmd
    assert f"'{kw}'" in cmd and f"'{path}'" in cmd, "PowerShell 也要是單引號字面字串"
    assert tokens[tokens.index("related") + 1] == "x/awesome-a"


def test_related_hint_falls_back_to_placeholders(sw, tmp_path, monkeypatch, capsys):
    kw = "it's 'quoted'"
    _, cmd = related_line(sw, tmp_path, monkeypatch, capsys, kw, repo="x/evil;rm")
    assert kw not in cmd and "<這組關鍵字>" in cmd and "<owner/repo>" in cmd and "evil;rm" not in cmd


# ---------- P1（11）同一管道先依名字去重再取前 5 ----------

def test_pick_dedupes_names_before_top_n(sw):
    rows = [{"name": "x/dup", "stars": 900}, {"name": "x/dup", "stars": 800}, {"name": "x/dup", "stars": 700},
            *({"name": f"y/r{i}", "stars": 10 - i} for i in range(5))]
    got = sw.pick({"npm": {"rows": rows, "notes": [], "error": None}}, "architecture diagram", {"groups": []}, top=5)
    names = [x["name"] for x in got["npm"][0]]
    assert len(names) == 5 and len(set(names)) == 5 and names[0] == "x/dup"
    assert got["npm"][1] == 6


# ---------- P2（12）raw 檔名 ----------

def test_raw_names_do_not_collide_and_avoid_windows_reserved(sw, tmp_path):
    ledger = tmp_path / "led.json"
    assert sw.raw_path(ledger, "a/b").name != sw.raw_path(ledger, "a:b").name
    for group in ("CON", "nul", "com1", "LPT9", "con.txt", "aux "):
        name = sw.raw_path(ledger, group).name
        assert name.split(".")[0].upper() not in RESERVED, name
        assert name.rsplit(".", 1)[0].upper() not in RESERVED, name
    path = sw.write_raw(ledger, "CON", {"exa": {"rows": [{"name": "x/y"}], "error": None}}, set())
    assert path.exists() and path.read_text(encoding="utf-8").strip()


# ---------- P2（13）SKILL.md 研究者人數措辭 ----------

def test_skill_md_researcher_count_is_consistent():
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "三家同題只用在模型實驗（agent 判斷）；L2 照下一行用兩位研究者；L0、L1 一位" in text
    assert "其他一律只依使用者實際擁有的家族挑一位研究者" not in text
