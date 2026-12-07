"""omnikit-research 的 sweep.py：PR #29 跨家審查（11-30，GPT 判 BLOCK）13 條，加上複審（12-01，GPT 再判 BLOCK）
6 條的回歸測試。

每條一組測試，對應審查編號（P0、P1-2 … P2-13；複審的是 R2-1 … R2-6）。全部不連外：gh、網路、Exa 都用替身。
R2-5 會實際叫 powershell.exe（5.1）與 pwsh（7）跑印出來的 related 指令參數，找不到那個 shell 就跳過。
要確認測試在修正前是紅的：把舊版 sweep.py、SKILL.md 存到別處，用環境變數指過去再跑，例如
  OMNIKIT_SWEEP_PATH=<舊 sweep.py> OMNIKIT_RESEARCH_SKILL_MD=<舊 SKILL.md> pytest tests/test_research_sweep.py
"""
import base64
import importlib.util
import json
import os
import re
import shlex
import shutil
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
elif role == "race":
    ledger, keyword, started, go = sys.argv[3:7]

    def fake(keyword, limit, topics=(), only=None, **kw):
        Path(started).write_text("1", encoding="utf-8")
        wait_for(go)
        return {ch: {"rows": [], "notes": [], "error": None, "skipped": None, "rate_limited": False} for ch in only}

    m.run_channels = fake
    sys.exit(m.main(["channels", keyword, "--ledger", ledger]))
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
                "a/b/src/y.ts:102-108", "a/b/src/y.ts:5", "https://docs.example.com/p?utm_source=news&fbclid=x#sec",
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
    # 含雙引號的關鍵字 PS 5.1 會改寫，改印固定格式（R2-5 的測試）；這裡驗其他 shell 特殊字元照字面包起來
    kw = "a; echo PWNED; b $(id) `x` | & %PATH% > out"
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


# ======================================================================
# 複審（12-01，GPT 再判 BLOCK）：R2-1 … R2-6
# ======================================================================

def fake_channels(calls):
    return lambda kw, limit, topics=(), only=None, **k: calls.append(kw) or fake_result(only)


# ---------- R2-1 預算：連網前在鎖內保留名額；准入只看組數，跟停法成不成立無關 ----------

def test_r2_budget_one_slot_two_processes_only_one_runs(tmp_path, helper):
    """預算 1 組、兩個程序同時開 channels：只能有一個連網（exit 0），另一個拒絕（exit 3），帳本只多 1 組。"""
    led, go = tmp_path / "led.json", tmp_path / "go"
    write_ledger(led, {"groups": [], "budget": 1})
    started = [tmp_path / "started-1", tmp_path / "started-2"]
    procs = [spawn(helper, "race", led, f"kw-{i}", started[i - 1], go) for i in (1, 2)]
    try:
        deadline = time.time() + 60
        # 每個程序都「卡在連網」或「已經結束（被拒絕）」才放行；舊版兩個都會卡在連網
        while not all(s.exists() or p.poll() is not None for s, p in zip(started, procs, strict=True)):
            assert time.time() < deadline, "等不到兩個程序就位"
            time.sleep(0.02)
        go.write_text("1", encoding="utf-8")
        outs = [p.communicate(timeout=120) for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    codes = sorted(p.returncode for p in procs)
    assert codes == [0, 3], (codes, [o[1][-300:] for o in outs])
    data = read_ledger(led)
    assert len(data["groups"]) == 1 and not data.get("over_budget_runs")
    assert not data.get("reservations"), "連網完要放掉自己保留的名額"
    assert sum(s.exists() for s in started) == 1, "被拒絕的那個不能連網"


def test_r2_live_reservation_blocks_another_run(sw, tmp_path, helper, monkeypatch):
    """另一個程序已保留最後一格、還在連網：這邊連網前就要被拒絕。"""
    led, started, go = tmp_path / "led.json", tmp_path / "started", tmp_path / "go"
    write_ledger(led, {"groups": [], "budget": 1})
    a = spawn(helper, "race", led, "kw-a", started, go)
    try:
        wait_file(started, a)
        calls = []
        monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
        assert sw.main(["channels", "kw-b", "--ledger", str(led)]) == 3 and calls == []
        assert sw.status(read_ledger(led))["reserved"] == ["kw-a"]
        go.write_text("1", encoding="utf-8")
        _, err = a.communicate(timeout=120)
    finally:
        if a.poll() is None:
            a.kill()
    assert a.returncode == 0, err
    assert [g["group"] for g in read_ledger(led)["groups"]] == ["kw-a"]


def test_r2_budget_full_refuses_even_when_saturated(sw, tmp_path, monkeypatch, capsys):
    """停法已成立（can_stop）而且組數到了預算：一樣不能再開第 4 組（舊版 budget_reached 依賴 not can_stop）。"""
    path = tmp_path / "led.json"
    led = {"groups": [], "budget": 3, "min_stars": 1000, "stars": {"x/same": {"stars": 5}}}
    for i in range(3):
        full_group(sw, led, f"s{i}", ["x/same"], extra=("hn", "web-zh", "related") if i == 0 else ("hn",))
    st = sw.status(led, 1000)
    assert st["can_stop"] and len(st["groups"]) == 3
    write_ledger(path, led)
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    assert sw.main(["channels", "after-saturation", "--ledger", str(path)]) == 3
    assert calls == [] and len(read_ledger(path)["groups"]) == 3
    assert "預算到了" in capsys.readouterr().err


def test_r2_rerun_of_existing_group_needs_no_new_slot(sw, tmp_path, monkeypatch):
    """重跑已有的組（例如限速後重查）不會多一組，不佔新名額：預算到了也照跑，不記 over_budget。"""
    path = tmp_path / "led.json"
    budget_ledger(sw, path)
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    assert sw.main(["channels", "b2", "--ledger", str(path)]) == 0
    data = read_ledger(path)
    assert calls == ["b2"] and len(data["groups"]) == 3 and not data.get("over_budget_runs")


def test_r2_interrupted_run_returns_slot(sw, tmp_path, monkeypatch):
    """連網途中中斷（例外、Ctrl+C）：保留的名額退回、這組不記、slot 鎖檔清掉，下一個 channels 照樣能用這格。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 1})

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(sw, "run_channels", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sw.main(["channels", "kw-interrupted", "--ledger", str(path)])
    data = read_ledger(path)
    assert data["groups"] == [] and not data.get("reservations")
    assert not list(tmp_path.glob("*.slot-*")), "slot 鎖檔要清掉"
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    assert sw.main(["channels", "kw-next", "--ledger", str(path)]) == 0
    assert [g["group"] for g in read_ledger(path)["groups"]] == ["kw-next"]


def test_r2_slot_of_killed_process_is_reclaimed(sw, tmp_path, monkeypatch):
    """保留名額的程序被強制結束、沒機會放掉保留：它的 slot 鎖已被作業系統放掉，下一個 channels 收回名額並記下來。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 1,
                        "reservations": [{"group": "ghost", "token": "f" * 16, "at": "2026-12-01T00:00:00"}]})
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    assert sw.main(["channels", "kw-after-crash", "--ledger", str(path)]) == 0
    data = read_ledger(path)
    assert [g["group"] for g in data["groups"]] == ["kw-after-crash"] and not data.get("reservations")
    assert [r["group"] for r in data["reclaimed_slots"]] == ["ghost"]
    assert any("ghost" in g for g in sw.status(data)["gaps"])


# ---------- R2-2 覆蓋與退化：曾成功、最後一次實際請求、未送出原因分開看 ----------

def test_r2_names_only_script_channels_are_not_requests(sw, tmp_path):
    """add 只補記程式管道的名字（或空的補記）不算查過：HN 不算進整次組數、下組照排；
    GitHub topic 整組沒實際查詢的組維持原連續數，★ 停法不能因此成立。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 12, "min_stars": 1000, "stars": {}})
    for i in range(3):
        g = f"g{i}"
        assert sw.main(["add", str(path), "--group", g, "--channel", "github-topic"]) == 0
        assert sw.main(["add", str(path), "--group", g, "--channel", "hn", "--names", "SameName"]) == 0
        with sw.locked_ledger(path) as led:
            for ch in ("github-keyword", "exa", "web-en", "web-zh", "related"):
                sw.record(led, g, ch, [])
            if i == 2:
                sw.record(led, g, "github-topic", [], skipped="no request")
                sw.record(led, g, "github-topic", ["SameName"], attempt=False)
    led = read_ledger(path)
    st = sw.status(led, 1000)
    assert "hn" in st["once_missing"], "只補記名字的 HN 不算查過"
    assert "hn" in sw.planned_channels(led)
    assert all(not sw.channel_ok(g["channels"]["hn"]) for g in led["groups"])
    assert all("github-topic" in g["degraded"] for g in st["groups"]), "必要管道整組沒實際查詢"
    assert [g["notable_streak"] for g in st["groups"]] == [0, 0, 0] and not st["stop_notable"]


def test_r2_ok_then_rate_limit_then_skipped_stays_degraded(sw):
    """同組：成功 → 429 → 沒發請求（再補記名字），以最後一次實際請求（429）決定，照樣 degraded。"""
    led = base_two_groups(sw)
    full_group(sw, led, "g3")
    sw.record(led, "g3", "github-topic", [], hits=0)
    sw.record(led, "g3", "github-topic", [], "HTTP Error 429: Too Many Requests", hits=0)
    sw.record(led, "g3", "github-topic", [], skipped="關鍵字轉不出 GitHub topic")
    sw.record(led, "g3", "github-topic", ["x/a"], attempt=False)
    assert sw.channel_outcome(led["groups"][-1]["channels"]["github-topic"]) == "error"
    st = sw.status(led)
    row = st["groups"][-1]
    assert row["degraded"] == ["github-topic"] and row["rate_limited"] == ["github-topic"]
    assert st["streak"] == 1


def test_r2_legacy_success_survives_first_new_write(sw):
    """舊帳本（沒有 ok 欄位）的成功空結果，第一次用新版追加 429：那次成功要留著（整次覆蓋不掉），這組照樣 degraded。"""
    led = {"groups": [{"group": g, "channels": {"hn": {"names": [], "errors": [], "hits": 0}}} for g in ("g1", "g2")]}
    c = led["groups"][1]["channels"]["hn"]
    assert sw.channel_ok(c)
    sw.record(led, "g2", "hn", [], "HTTP Error 429: Too Many Requests", hits=0)
    assert sw.channel_ok(c), "舊版成功的那次不能因為追加限速就不見"
    assert sw.channel_outcome(c) == "error"
    assert "hn" not in sw.once_missing_of(led)


def test_r2_unsent_required_channel_holds_streak_new_names_reset_missing_still_missing(sw):
    led = base_two_groups(sw)          # 連續 1 組
    for ch in ("github-keyword", "exa", "web-en"):
        sw.record(led, "g3", ch, [])
    sw.record(led, "g3", "github-topic", [], attempt=False)      # 只有欄位，沒實際查
    st = sw.status(led)
    assert st["groups"][-1]["degraded"] == ["github-topic"] and st["streak"] == 1, "沒新東西：維持原連續數"
    sw.record(led, "g3", "web-en", ["brand/new"])
    assert sw.status(led)["streak"] == 0, "有新名字照原規則歸零"
    del led["groups"][-1]["channels"]["github-topic"]
    st = sw.status(led)
    assert st["groups"][-1]["missing"] == ["github-topic"] and st["streak"] == 0, "完全缺紀錄仍列缺項"


# ---------- R2-3 來源格式：寫入前驗證，讀到壞的列缺口 ----------

def test_r2_note_rejects_malformed_source_url(sw, tmp_path, capsys):
    path = tmp_path / "led.json"
    assert sw.main(["init", str(path), "--question", "q", "--sub", "第一", "--sub", "第二"]) == 0
    assert sw.main(["add", str(path), "--group", "g", "--channel", "web-en"]) == 0
    capsys.readouterr()
    rc = sw.main(["note", str(path), "--sub", "1", "--source", "https://[example.org/doc", "--pattern", "p"])
    assert rc == 2 and "來源" in capsys.readouterr().err
    assert read_ledger(path)["patterns"] == [], "格式錯的來源不能寫進帳本"
    assert sw.main(["note", str(path), "--sub", "1", "--source", "  https://example.org/a#x  ", "--pattern", "p"]) == 0
    assert read_ledger(path)["patterns"][0]["source"] == "https://example.org/a#x"
    assert sw.main(["status", str(path)]) == 0


def test_r2_existing_invalid_source_is_a_gap_not_a_crash(sw, tmp_path, capsys):
    path = tmp_path / "led.json"
    led = {"groups": [], "subquestions": ["第一"], "patterns": []}
    full_group(sw, led, "g")
    led["patterns"] = [{"pattern": "p", "source": "https://[example.org/doc", "sub": "第一", "names": [], "group": "g"},
                       {"pattern": "q", "source": "https://example.org/ok", "sub": "第一", "names": [], "group": "g"}]
    write_ledger(path, led)
    assert sw.main(["status", str(path), "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["sources"]["第一"] == 1
    assert any("https://[example.org/doc" in g for g in st["gaps"])
    assert sw.main(["report", str(path)]) == 0


# ---------- R2-4 管道隔離涵蓋必要欄位與序列化 ----------

def test_r2_response_missing_envelope_is_channel_error(sw, tmp_path, monkeypatch):
    res = sw.run_channels("architecture diagram", 5, gh=lambda a: [], fetch=lambda url: {"unexpected": True},
                          exa=fake_exa, only=["hn", "npm", "exa"])
    assert res["hn"]["error"] and res["npm"]["error"] and res["exa"]["error"] is None
    assert sw.run_channels("x y", 5, fetch=lambda url: {"hits": None}, only=["hn"])["hn"]["error"] is None, \
        "欄位在、值是 null 當成零筆，不是錯誤"
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": []})
    real = sw.run_channels
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k: real(
        kw, limit, topics, gh=lambda a: [], fetch=lambda url: {"unexpected": True}, exa=fake_exa, only=only))
    assert sw.main(["channels", "architecture diagram", "--ledger", str(path)]) == 0
    hn = read_ledger(path)["groups"][0]["channels"]["hn"]
    assert hn["ok"] == 0 and hn["errors"] and hn["last"] == "error"


def test_r2_unencodable_text_is_channel_error_others_committed(sw, tmp_path, monkeypatch):
    """回應裡有孤立的 UTF-16 代理碼元：記成那個管道的錯誤，其他管道照常入帳、原始列照寫。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": []})
    real = sw.run_channels
    bad = {"hits": [{"title": "title" + chr(0xD800), "points": 4, "url": ""}]}
    monkeypatch.setattr(sw, "run_channels", lambda kw, limit, topics=(), only=None, **k: real(
        kw, limit, topics, gh=lambda a: [{"fullName": "a/b", "stargazersCount": 3}], fetch=lambda url: bad,
        exa=fake_exa, only=only))
    assert sw.main(["channels", "architecture diagram", "--ledger", str(path)]) == 0
    ch = read_ledger(path)["groups"][0]["channels"]
    assert ch["hn"]["errors"] and ch["hn"]["ok"] == 0
    assert ch["exa"]["ok"] == 1 and ch["exa"]["hits"] == 1 and ch["github-keyword"]["hits"] == 1
    assert sw.raw_path(path, "architecture diagram").read_text(encoding="utf-8")


# ---------- R2-5 PowerShell 5.1 會改寫的參數 ----------

# (帳本路徑, 組名)：PS_MANGLED 是 PS 5.1 會改寫的（雙引號被丟掉；含空白又以 \ 結尾，結尾的 \ 吃掉 PS 自己加的引號）
PS_MANGLED = [("C:\\Review folder\\ledger.json", 'a"b'), ("C:\\Review folder\\ledger.json", "a b\\"),
              ('C:\\Review "x"\\ledger.json', "kw")]
PS_SAFE = [("C:\\Review folder\\ledger.json", "$(id) `x` ; & | %PATH% ! ^ @{}[]# 中文 關鍵字"),
           ("C:\\a b\\研究 帳本.json", "x\\ y a\u3000b"), ("C:\\a b\\ledger.json", "a\\b c"), ("led.json", "x\\y")]


def test_r2_related_hint_falls_back_where_ps51_rewrites(sw):
    for ledger, group in PS_MANGLED:
        hint = sw.related_hint("team/tool", ledger, group)
        if '"' in group or group.endswith("\\"):
            assert "<這組關鍵字>" in hint and f"'{group}'" not in hint, hint
        if '"' in ledger:
            assert "<帳本路徑>" in hint and f"'{ledger}'" not in hint, hint
    for ledger, group in PS_SAFE:
        assert "<" not in sw.related_hint("team/tool", ledger, group)


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_r2_related_hint_args_survive_powershell(sw, tmp_path, shell):
    """把印出來的 related 參數真的丟給 Windows PowerShell 5.1 與 PowerShell 7 跑，程式收到的要跟原字串一樣；
    直接叫 python 與經過 uv run（PS 5.1 傳給 uv 會丟雙引號）兩種都跑。"""
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"找不到 {shell}")
    argv_py = tmp_path / "argv.py"
    argv_py.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    runners = [f"& '{sys.executable}' '{argv_py}'"]
    uv = shutil.which("uv")
    if uv:
        runners.append(f"& '{uv}' run --no-project --python '{sys.executable}' '{argv_py}'")
    lines, expected = [], []
    for ledger, group in PS_MANGLED + PS_SAFE:
        hint = sw.related_hint("team/tool", ledger, group)
        if "<這組關鍵字>" in hint or "<帳本路徑>" in hint:
            continue        # 退回固定格式：不給 shell 跑
        args = hint.split("scripts/sweep.py related ", 1)[1]
        for r in runners:
            lines.append(f"{r} {args}")
            expected.append(["team/tool", "--ledger", ledger, "--group", group])
    assert len(expected) >= len(PS_SAFE) * len(runners)
    enc = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode()
    out = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", enc], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=300, check=False)
    got = [json.loads(x) for x in out.stdout.splitlines() if x.startswith("[")]
    assert got == expected, out.stderr[-800:]


# ---------- R2-6 只去掉追蹤參數與錨點，識別文件的查詢參數要留著 ----------

def test_r2_query_params_that_identify_a_document_are_kept(sw):
    a, b = sw.norm_source("https://example.org/doc?id=101"), sw.norm_source("https://example.org/doc?id=202")
    assert a != b
    assert sw.norm_source("https://example.org/doc?utm_source=x&id=101&fbclid=y&gclid=z&ref=hn#frag") == a
    assert sw.norm_source("https://example.org/doc?b=2&a=1") == sw.norm_source("https://example.org/doc?a=1&b=2")
    led = {"groups": [], "subquestions": ["第一"], "patterns": []}
    full_group(sw, led, "g")
    sw.note(led, "p", "https://example.org/doc?id=101", "1")
    sw.note(led, "p", "https://example.org/doc?id=202#top", "1")
    sw.note(led, "p", "https://example.org/doc?id=202&utm_medium=social", "1")
    assert sw.answer_state(led)["sources"]["第一"] == 2


# ---------- R3（2026-12-01 第三輪複審）----------

def test_r3_same_group_joiner_keeps_its_own_reservation(sw, tmp_path, monkeypatch):
    """預算 1：A 保留 same，B 同組加入也記自己的保留；A 被強制結束、名額被收回後，C 開別組要被擋，
    帳本不會因為 B 寫回變成兩組。"""
    lp = tmp_path / "led.json"
    alive = set()
    monkeypatch.setattr(sw, "holder_alive", lambda path, token: token in alive)
    led = {"groups": [], "budget": 1}
    a, b, c = "a" * 16, "b" * 16, "c" * 16
    alive |= {a}
    assert sw.admit(led, lp, "same", a)["token"] == a
    alive |= {b}
    joined = sw.admit(led, lp, "same", b)
    assert joined and joined["token"] == b and "forced" not in joined, "同組加入不多佔名額、不算硬跑"
    alive.discard(a)                       # A 被強制結束
    with pytest.raises(sw.BudgetFull):
        sw.admit(led, lp, "other", c)
    assert [r["token"] for r in led["reservations"]] == [b]
    assert [r["group"] for r in led["reclaimed_slots"]] == ["same"]


def test_r3_same_group_joiner_releases_after_merge(sw, tmp_path, monkeypatch):
    """B 跑完照常把自己的保留拿掉，別的程序（還活著的 A）的保留留著。"""
    path = tmp_path / "led.json"
    a = "a" * 16
    write_ledger(path, {"groups": [], "budget": 1,
                        "reservations": [{"group": "same", "token": a, "at": "2026-12-01T00:00:00"}]})
    real = sw.holder_alive
    monkeypatch.setattr(sw, "holder_alive", lambda p, t: True if t == a else real(p, t))
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    assert sw.main(["channels", "same", "--ledger", str(path)]) == 0
    data = read_ledger(path)
    assert [g["group"] for g in data["groups"]] == ["same"]
    assert [r["token"] for r in data["reservations"]] == [a]
    assert not data.get("over_budget_runs")


def test_r3_legacy_names_only_script_channel_is_not_a_request(sw):
    """舊帳本：程式管道只有 add 補記的名字（沒有 hits 欄位）不算查過，第一次新寫入也不能升級成 ok=1；
    舊版 channels 寫過 hits（成功零筆也寫 hits: 0）才算；agent 管道（網頁）記過名字照舊算查過。"""
    legacy = {"groups": [{"group": f"g{i}", "channels": {
        "hn": {"names": ["x/y"], "errors": []},
        "github-topic": {"names": [], "errors": [], "hits": 0},
        "npm": {"names": [], "errors": ["URLError"], "hits": 0},
        "web-en": {"names": ["a/b"], "errors": []},
    }} for i in range(3)]}
    g = legacy["groups"][0]["channels"]
    assert not sw.channel_ok(g["hn"], "hn") and sw.channel_outcome(g["hn"], "hn") == "skipped"
    assert sw.channel_ok(g["github-topic"], "github-topic")
    assert not sw.channel_ok(g["npm"], "npm") and sw.channel_outcome(g["npm"], "npm") == "error"
    assert sw.channel_ok(g["web-en"], "web-en")
    assert "hn" in sw.once_missing_of(legacy), "只補記過名字的 HN 不能湊滿整次組數"
    sw.record(legacy, "g0", "hn", ["z/w"], attempt=False)
    assert legacy["groups"][0]["channels"]["hn"]["ok"] == 0, "第一次新寫入不能把補記升級成成功"
    assert "last" not in legacy["groups"][0]["channels"]["hn"]
    assert "hn" in sw.planned_channels(legacy)


@pytest.mark.parametrize("bad", ["https:/broken", "http:example.org/doc", "https://bad host/doc",
                                 "https://exa mple.org", "https:///nohost", "https://<x>/a"])
def test_r3_invalid_urls_are_rejected_everywhere(sw, bad):
    with pytest.raises(ValueError):
        sw.check_source(bad)
    with pytest.raises(ValueError):
        sw.norm_source(bad)
    led = {"groups": [], "subquestions": ["第一"], "patterns": []}
    full_group(sw, led, "g")
    led["patterns"] = [{"pattern": "p", "source": bad, "sub": "第一", "names": [], "group": "g"},
                       {"pattern": "q", "source": "https://example.org/ok", "sub": "第一", "names": [], "group": "g"}]
    ans = sw.answer_state(led)
    assert ans["sources"]["第一"] == 1 and ans["invalid"] == [bad], "壞網址不能湊來源門檻"


@pytest.mark.parametrize("good", ["https://[::1]/x", "file:///C:/notes/a.md", "arxiv:2401.00001", "src/a.ts:L5",
                                  "a/b/y.ts:102-108", "https://例子.測試/a", "https://x.org:8443/a?id=1",
                                  "C:/repo/x.py:10", "doi:10.1000/182"])
def test_r3_valid_sources_still_accepted(sw, good):
    assert sw.check_source(good) == good
    sw.norm_source(good)


def test_r3_repeated_params_keep_order_and_git_ref_is_a_version(sw):
    n = sw.norm_source
    assert n("https://x.org/d?id=101&id=202") != n("https://x.org/d?id=202&id=101")
    assert n("https://x.org/d?b=2&a=1") == n("https://x.org/d?a=1&b=2")
    assert n("https://github.com/o/r/tree?ref=main") != n("https://github.com/o/r/tree?ref=dev")
    assert n("https://api.github.com/repos/o/r/contents/x?ref=v1") != n("https://api.github.com/repos/o/r/contents/x")
    assert n("https://gitlab.com/o/r/-/raw/x?ref=main") != n("https://gitlab.com/o/r/-/raw/x")
    assert n("https://example.org/doc?ref=hn&id=1") == n("https://example.org/doc?id=1"), "一般網站的 ref 仍是追蹤參數"


# ---------- R4（2026-12-01 第四輪複審）----------

@pytest.mark.parametrize("bad", ["https://bad%20host.example/doc", "https://bad%host.example/doc",
                                 "https://bad%3Chost%3E.example/doc"])
def test_r4_percent_encoded_bad_hosts_are_rejected(sw, bad):
    """主機名稱先百分比解碼再檢查（WHATWG host parsing）：解出空白、%、<> 的不收，也不能湊第二份來源。"""
    with pytest.raises(ValueError):
        sw.check_source(bad)
    led = {"groups": [], "subquestions": ["第一"], "patterns": []}
    full_group(sw, led, "g")
    led["patterns"] = [{"pattern": "p", "source": bad, "sub": "第一", "names": [], "group": "g"},
                       {"pattern": "q", "source": "https://example.org/ok", "sub": "第一", "names": [], "group": "g"}]
    ans = sw.answer_state(led)
    assert ans["sources"]["第一"] == 1 and ans["invalid"] == [bad]


@pytest.mark.parametrize("good, same_as", [("file:/tmp/document.md", "file:///tmp/document.md"),
                                           ("file:/C:/notes/a.md", "file:///C:/notes/a.md")])
def test_r4_single_slash_file_uri_is_accepted(sw, good, same_as):
    """RFC 8089 §2：file: 後面直接接絕對路徑合法；跟 file:/// 寫法算同一份。"""
    assert sw.check_source(good) == good
    assert sw.norm_source(good) == sw.norm_source(same_as)


def test_r4_same_document_spelled_differently_counts_once(sw):
    n = sw.norm_source
    base = n("https://example.org/doc")
    for alt in ["https://ex%61mple.org/doc", "https://example.org./doc", "https://EXAMPLE.org:443/doc",
                "https://user@example.org/doc"]:
        assert n(alt) == base, alt
    assert n("https://example.org:8443/doc") != base, "非預設連接埠是不同服務"
    assert n("http://example.org:80/doc") == n("http://example.org/doc")


def test_r4_git_ref_kept_for_trailing_dot_and_self_hosted_gitlab(sw):
    n = sw.norm_source
    assert n("https://api.github.com./repos/o/r/contents/x?ref=main") != n("https://api.github.com./repos/o/r/contents/x?ref=dev")
    assert n("https://git.corp.example/api/v4/projects/1/repository/files/x/raw?ref=main") != \
        n("https://git.corp.example/api/v4/projects/1/repository/files/x/raw?ref=dev")
    assert n("https://gitlab.corp.example/o/r/blob/x?ref=main") != n("https://gitlab.corp.example/o/r/blob/x?ref=dev")
    assert n("https://code.corp.example/o/r/-/raw/x?ref=main") != n("https://code.corp.example/o/r/-/raw/x?ref=dev")
    assert n("https://blog.example/post?ref=hn") == n("https://blog.example/post"), "一般網站的 ref 仍是追蹤參數"


def test_r4_earliest_ledger_real_query_still_counts(sw, tmp_path):
    """fd0c00c 的 channels 只記 names、errors：整本帳本都沒有 hits／ok 時照當時規則讀（有名字或沒錯誤算查過），
    新版寫入後也不降成 ok=0。有 hits 的帳本仍照第三輪的嚴格規則（另一個測試管）。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [{"group": "g0", "channels": {
        "hn": {"names": ["x/y"], "errors": []},
        "npm": {"names": [], "errors": []},
        "github-topic": {"names": [], "errors": ["URLError"]},
        "web-en": {"names": ["a/b"], "errors": []}}}]})
    led = sw.load(path)
    g = led["groups"][0]["channels"]
    assert sw.channel_ok(g["hn"], "hn") and sw.channel_outcome(g["hn"], "hn") == "ok"
    assert sw.channel_ok(g["npm"], "npm"), "最早版成功零筆也算查過"
    assert sw.channel_outcome(g["github-topic"], "github-topic") == "error"
    assert g["hn"]["hits_inferred"] is True and "hits_inferred" not in g["web-en"]
    sw.record(led, "g0", "hn", ["z/w"], attempt=False)
    assert led["groups"][0]["channels"]["hn"]["ok"] == 1


def test_r4_over_budget_record_survives_when_forced_holder_dies(sw, tmp_path, monkeypatch):
    """預算滿了，A 以 --over-budget 硬跑 same；B 同組加入後 A 被強制結束，B 寫回時照樣記超支，而且只記一筆
    （A 先寫回過同一筆也不重複）。"""
    lp = tmp_path / "led.json"
    alive = set()
    monkeypatch.setattr(sw, "holder_alive", lambda path, token: token in alive)
    led = {"groups": [{"group": "old", "channels": {}}], "budget": 1}
    a, b = "a" * 16, "b" * 16
    alive |= {a, b}
    forced = sw.admit(led, lp, "same", a, over_budget=True)["forced"]
    joined = sw.admit(led, lp, "same", b)
    assert joined["forced"] == forced, "同組加入要帶上硬跑紀錄"

    real = sw.holder_alive
    monkeypatch.setattr(sw, "holder_alive", lambda p, t: True if t == a else real(p, t))
    calls = []
    monkeypatch.setattr(sw, "run_channels", fake_channels(calls))
    for i, prior in enumerate(([], [dict(forced)])):
        path = tmp_path / f"led{i}.json"
        write_ledger(path, {"groups": [{"group": "old", "channels": {}}], "budget": 1,
                            "reservations": [{"group": "same", "token": a, "at": forced["at"], "forced": forced}],
                            "over_budget_runs": prior})
        assert sw.main(["channels", "same", "--ledger", str(path)]) == 0
        data = read_ledger(path)
        assert [g["group"] for g in data["groups"]] == ["old", "same"]
        assert data["over_budget_runs"] == [forced]


# ---------- R5（2026-12-01 第五輪複審）----------

@pytest.mark.parametrize("bad", [
    "https://bad%00host.example/doc",
    "https://bad%0Ahost.example/doc",
    "https://bad%7Fhost.example/doc",
    "https://bad%FFhost.example/doc",
    "https://example.org/doc%00",
    "https://example..org/doc",
    "https://-bad.example.org/doc",
    "https://[bad%00]/doc",
])
def test_r5_percent_encoded_control_or_invalid_hosts_never_advance_answer_stop(sw, tmp_path, bad):
    """R5-1：百分比編碼的控制字元（%00/%0A/%7F）、無效 UTF-8（%FF）與非法點分標籤一律拒絕，不湊滿第 2 份來源。"""
    with pytest.raises(ValueError):
        sw.check_source(bad)
    with pytest.raises(ValueError):
        sw.norm_source(bad)
    lp = tmp_path / "led.json"
    assert sw.main(["init", str(lp), "--question", "q", "--sub", "first", "--level", "L1", "--size", "small"]) == 0
    led = sw.load(lp)
    full_group(sw, led, "g1", ["a/b"], extra=("hn", "web-zh", "related"))
    sw.note(led, "p1", "https://example.org/ok", "first")
    full_group(sw, led, "g2", [], extra=("hn",))
    full_group(sw, led, "g3", [])
    sw.save(lp, led)
    assert sw.main(["note", str(lp), "--pattern", "p1", "--source", bad, "--sub", "first"]) == 2
    after = sw.load(lp)
    assert sw.status(after)["sources"]["first"] == 1
    assert not sw.status(after)["stop_answer"]


def test_r5_reinit_rejects_question_change_or_subquestion_removal_without_force(sw, tmp_path):
    """R5-2：既有帳本重跑 init 預設禁止改題目、移除尚未找齊來源的子問題或降為 L0；只調預算或追加子問題則放行。"""
    lp = tmp_path / "led.json"
    assert sw.main(["init", str(lp), "--question", "orig", "--sub", "first", "--sub", "second",
                    "--level", "L2", "--size", "small"]) == 0
    led = sw.load(lp)
    full_group(sw, led, "g1", ["a/b"], extra=("hn", "web-zh", "related"))
    sw.note(led, "p1", "https://example.org/1", "first")
    sw.note(led, "p1", "https://docs.example.org/2", "first")
    full_group(sw, led, "g2", [], extra=("hn",))
    full_group(sw, led, "g3", [])
    sw.save(lp, led)
    assert not sw.status(sw.load(lp))["stop_answer"]

    before = lp.read_bytes()
    # 試圖改題目並刪掉尚未找齊來源的 second → exit 2，帳本位元組不變，stop_answer 仍為 False
    assert sw.main(["init", str(lp), "--question", "replacement", "--sub", "first", "--budget", "7"]) == 2
    assert lp.read_bytes() == before
    # 試圖只刪掉 second → exit 2
    assert sw.main(["init", str(lp), "--question", "orig", "--sub", "first"]) == 2
    assert lp.read_bytes() == before
    # 試圖降成 L0 繞過子問題 → exit 2
    assert sw.main(["init", str(lp), "--level", "L0"]) == 2
    assert lp.read_bytes() == before

    # 合法調高預算（不重傳 --question 與 --level 也不洗掉既有設定）→ exit 0
    assert sw.main(["init", str(lp), "--budget", "8"]) == 0
    updated = sw.load(lp)
    assert updated["question"] == "orig"
    assert updated["subquestions"] == ["first", "second"]
    assert updated["level"] == "L2"
    assert updated["budget"] == 8
    assert not sw.status(updated)["stop_answer"]

    # 合法追加第三個子問題 → exit 0
    assert sw.main(["init", str(lp), "--sub", "first", "--sub", "second", "--sub", "third"]) == 0
    assert sw.load(lp)["subquestions"] == ["first", "second", "third"]

    # 顯式帶 --force 才允許覆寫，且寫入 init_overrides 並列進 gaps
    assert sw.main(["init", str(lp), "--question", "replacement", "--sub", "first", "--force"]) == 0
    forced_led = sw.load(lp)
    assert forced_led["question"] == "replacement"
    assert forced_led["init_overrides"]
    assert any("--force" in g for g in sw.status(forced_led)["gaps"])


# ---------- R6（2026-12-01 第六輪複審）----------

@pytest.mark.parametrize("bad", [
    "https://example.org../doc",
    "file://bad%0Ahost.example/doc",
    "http://[::1%GG]/doc",
    "http://[fe80::1%61]/doc",
    "https://example.org%GG/doc",
    "https://example.org/doc%GG",
    "https://example.org/doc?id=%GG",
    "https://example.org/doc#sec%GG",
    "https://example.org/doc%FF",
    "https://example.org/doc%0A",
    "http://[::1%25bad space]/doc",
    "file://[::1]:445/doc",
    "file://user@[::1]/doc",
    "file://example.org:445/doc",
    "file://user@example.org/doc",
])
def test_r6_double_trailing_dot_file_bad_host_and_bad_ipv6_zone_rejected(sw, bad):
    """R6-1 & R7：雙尾點網域、file:// 惡意主機、任何段落不完整或控制字元百分比序列與非法 IPv6 zone 一律拒絕。"""
    with pytest.raises(ValueError):
        sw.check_source(bad)
    with pytest.raises(ValueError):
        sw.norm_source(bad)


def test_r6_ipv6_canonical_and_file_localhost_count_as_one_source(sw):
    """R6-1 & R7：[::1] 與 [0:0:0:0:0:0:0:1] 正規化為同一份來源且冪等；file 支援合法 IPv6 主機。"""
    n = sw.norm_source
    for sample in [
        "http://[::1]/doc",
        "http://[fe80::1%25eth0]/doc",
        "file://[2001:db8::1]/share/doc",
        "file://localhost/tmp/doc.md",
        "https://example.org/a%20b?id=1",
        "C:/notes/100%_done.md",
    ]:
        first = n(sample)
        assert n(first) == first, f"norm_source 必須冪等：{sample} -> {first}"
    assert n("http://[::1]/doc") == n("http://[0:0:0:0:0:0:0:1]/doc")
    assert n("http://[fe80::1%25eth0]/doc") == n("http://[fe80:0:0:0:0:0:0:1%25ETH0]/doc")
    assert sw.check_source("file://[2001:db8::1]/share/doc") == "file://[2001:db8::1]/share/doc"
    assert n("file://[2001:db8::1]/share/doc") == n("file://[2001:0db8:0:0:0:0:0:1]/share/doc")
    assert n("file://localhost/tmp/doc.md") == n("file:///tmp/doc.md")
    assert sw.check_source("C:/notes/100%_done.md") == "C:/notes/100%_done.md"


def test_r6_force_removed_subquestion_allows_later_append_and_failed_init_never_unlinks_ledger(sw, tmp_path):
    """R6-2 & R6-3：強制移除有筆記的子問題後可合法追加新子問題；失敗的 init 絕不刪除既有帳本檔。"""
    lp = tmp_path / "led.json"
    assert sw.main(["init", str(lp), "--question", "q", "--sub", "a", "--sub", "b", "--level", "L1"]) == 0
    led = sw.load(lp)
    full_group(sw, led, "g1", ["x/y"], extra=("hn", "web-zh", "related"))
    sw.note(led, "p1", "https://example.org/1", "b")
    sw.save(lp, led)

    # 先以 --force 移除有筆記的 b，再合法追加 c → exit 0
    assert sw.main(["init", str(lp), "--sub", "a", "--force"]) == 0
    assert sw.main(["init", str(lp), "--sub", "a", "--sub", "c"]) == 0
    assert sw.load(lp)["subquestions"] == ["a", "c"]

    # 失敗的 init（例如 --min-stars -1）不會刪掉既有帳本，全新路徑失敗也不建立帳本 JSON
    saved = lp.read_bytes()
    assert sw.main(["init", str(lp), "--min-stars", "-1"]) == 2
    assert lp.is_file() and lp.read_bytes() == saved

    fresh = tmp_path / "never_created.json"
    assert sw.main(["init", str(fresh), "--min-stars", "-1"]) == 2
    assert not fresh.exists()




# ======================================================================
# 12-07 召回升級：實機翻車（L1 跑滿 9 組，github-keyword 第 4 到 9 組 0 筆、萬星龍頭被擠出前 5 名）
# ======================================================================

def test_recall_selftest_section_passes(sw):
    """sweep.py 內建的召回自我測試（漏斗、偽相關回饋、龍頭查詢、awesome 展開、RRF、topic 反哺…）全部通過。"""
    fails = []
    sw.selftest_recall(lambda name, ok: ok or fails.append(name))
    assert fails == []


def test_long_query_falls_back_through_graphql_and_surfaces_leaders(sw):
    """6 個詞的長查詢字面 0 筆：降階子查詢與龍頭查詢都走 GraphQL（不多花 REST 搜尋），龍頭標 anchor。"""
    rest, gql_calls = [], []

    def gh(args):
        rest.append(args)
        return []

    def gql(query):
        gql_calls.append(query)
        node = {"nameWithOwner": "freqtrade/freqtrade", "stargazerCount": 57634, "description": "crypto trading bot",
                "repositoryTopics": {"nodes": [{"topic": {"name": "algorithmic-trading"}}]}}
        seed = {"nameWithOwner": "a/b", "stargazerCount": 10, "description": "",
                "repositoryTopics": {"nodes": [{"topic": {"name": "algorithmic-trading"}}]}}
        seed2 = dict(seed, nameWithOwner="c/d")
        return {f"s{i}": {"repositoryCount": 2, "nodes": [node] if "stars:>=" in query else [seed, seed2]}
                for i in range(6) if f"s{i}:" in query}

    rows, notes = sw.ch_github_keyword("open source systematic quantitative trading engine", 20, gh, gql)
    assert len(rest) == 1 and len(gql_calls) == 2
    assert [r["name"] for r in rows if r.get("anchor")] == ["freqtrade/freqtrade"]
    assert any(n.startswith("降階：") for n in notes) and any("algorithmic-trading" in n for n in notes)


def test_fake_gh_never_reaches_real_graphql(sw, monkeypatch):
    """測試注入假 gh 時，run_channels 不會偷用真的 gh_graphql（不連網）。"""
    monkeypatch.setattr(sw, "gh_graphql", lambda q: pytest.fail("不該連真的 GraphQL"))
    res = sw.run_channels("open source systematic quantitative trading engine", 5, gh=lambda a: [],
                          only=["github-keyword", "awesome"])
    assert res["github-keyword"]["error"] is None and res["awesome"]["error"] is None


def test_awesome_success_with_zero_rows_is_retried_next_group(sw):
    """根因 3：awesome 第 1 組（常是中文關鍵字）成功但 0 筆，舊版之後整次都不再查。"""
    led = {"groups": []}
    sw.record(led, "中文組", "awesome", [], hits=0)
    assert "awesome" in sw.planned_channels(led)
    sw.record(led, "英文組", "awesome", [], hits=4)
    assert "awesome" not in sw.planned_channels(led)


def test_leader_outranks_tiny_literal_match(sw):
    """根因 4：只寫 Quant 的 5 萬星 microsoft/qlib 要排在字面全中、5 顆星的小 repo 前面。"""
    rows = [{"name": "tiny/exact", "stars": 5, "desc": "open source systematic quantitative trading engine"},
            *({"name": f"small/r{i}", "stars": 3, "desc": "systematic quantitative trading engine"} for i in range(5)),
            {"name": "microsoft/qlib", "stars": 50905, "desc": "Quant investment platform",
             "topics": ["quantitative-finance"]}]
    got = sw.pick({"github-keyword": {"rows": rows}}, "open source systematic quantitative trading engine",
                  {"groups": []}, top=5)
    assert got["github-keyword"][0][0]["name"] == "microsoft/qlib"


def test_channels_records_anchors_topic_pool_and_prints_leaderboard(sw, tmp_path, monkeypatch, capsys):
    """channels 把龍頭基線記進帳本、topic 進反哺池、印出龍頭區塊；status 缺口列還沒記的龍頭；下一組補回饋 topic。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 5})
    seen_topics = []

    def fake(kw, limit, topics=(), only=None, **k):
        seen_topics.append(list(topics))
        out = fake_result(only)
        out["github-keyword"]["rows"] = [
            {"name": f"lead/r{i}", "stars": 50000 - i, "via": "anchor", "anchor": True,
             "topics": ["algorithmic-trading"]} for i in range(3)]
        return out

    monkeypatch.setattr(sw, "run_channels", fake)
    assert sw.main(["channels", "quantitative trading", "--ledger", str(path)]) == 0
    out = capsys.readouterr().out
    assert "龍頭基線" in out and "- lead/r0 ★50000" in out
    led = read_ledger(path)
    assert set(led["anchors"]) == {"lead/r0", "lead/r1", "lead/r2"} and led["topic_pool"]["algorithmic-trading"] == 3
    assert sw.status(led)["anchors_unjudged"] == ["lead/r0", "lead/r1", "lead/r2"]
    assert sw.main(["channels", "量化交易", "--ledger", str(path)]) == 0
    assert seen_topics[-1] == ["algorithmic-trading"], "中文組也要補進前幾組反覆出現的 topic"


def test_related_cli_ranks_readme_links_and_records_only_visible(sw, tmp_path, monkeypatch, capsys):
    """SKILL.md 寫的 related --rank（預設 15）要真的接上 CLI；帳本只記 agent 看得到的（fork＋前 N 名）。
    B2 實測：記進整份 README 的 290 條連結後，之後各組 channels 把 backtrader 等 7 個龍頭當成看過、不再印。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": []})
    links = "\n".join(f"https://github.com/o/r{i}" for i in range(30)) + "\nhttps://github.com/big/leader"

    def gh(args):
        if "/forks" in args[1]:
            return []
        return {"content": base64.b64encode(links.encode()).decode()}

    def gql(query):
        out = {}
        for alias, owner, name in re.findall(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\)', query):
            out[alias] = {"nameWithOwner": f"{owner}/{name}", "isArchived": False,
                          "stargazerCount": 90000 if name == "leader" else int(name[1:]) + 1,
                          "description": "algorithmic trading engine" if name == "leader" else ""}
        return out

    monkeypatch.setattr(sw, "gh_json", gh)
    monkeypatch.setattr(sw, "gh_graphql", gql)
    assert sw.main(["related", "x/list", "--ledger", str(path), "--group", "trading engine", "--forks", "0",
                    "--rank", "3"]) == 0
    out = capsys.readouterr().out
    assert "前 3 名" in out and "- big/leader ★90000" in out and "readme_stars" not in out
    names = read_ledger(path)["groups"][0]["channels"]["related"]["names"]
    assert names == ["big/leader", "o/r29", "o/r28"], "只記印出來的前 3 名，其餘 28 條連結之後還能被 channels 印"
    assert read_ledger(path)["stars"]["o/r0"]["via"] == "graphql"
    assert sw.main(["related", "x/list", "--forks", "0"]) == 0
    lines = capsys.readouterr().out.split("前 15 名", 1)[1].splitlines()
    assert sum(x.startswith("- ") for x in lines) == 15, "不帶 --rank 預設印 15 名"


def test_related_cli_rank_rate_limited_records_only_forks(sw, tmp_path, monkeypatch, capsys):
    """R1 審查：--rank 的星數排序被限速時，舊版把整份 README 連結記成看過、也沒標限速。
    現在退避重試 1 次仍失敗就只記 fork，related 這次記成限速錯誤。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": []})
    links = "\n".join(f"https://github.com/o/r{i}" for i in range(30))
    naps = []

    def gh(args):
        if "/forks" in args[1]:
            return [{"full_name": "Fork/One", "stargazers_count": 12}]
        return {"content": base64.b64encode(links.encode()).decode()}

    def gql(query):
        raise RuntimeError("RATE_LIMITED: API rate limit exceeded for user")

    monkeypatch.setattr(sw, "gh_json", gh)
    monkeypatch.setattr(sw, "gh_graphql", gql)
    monkeypatch.setattr(sw.time, "sleep", naps.append)
    assert sw.main(["related", "x/list", "--ledger", str(path), "--group", "trading engine", "--forks", "1"]) == 0
    c = read_ledger(path)["groups"][0]["channels"]["related"]
    assert c["names"] == ["fork/one"], "排名失敗就不記 30 條沒印出來的連結"
    assert c["last"] == "error" and c.get("rate_limited") is True
    assert naps == [sw.RETRY_WAIT], "限速要退避重試 1 次"
    assert "前 15 名" not in capsys.readouterr().out


def test_channels_prints_anchor_block_first(sw, tmp_path, monkeypatch, capsys):
    """龍頭基線印在 channels 輸出最前面（答案卡要涵蓋它的前 10 名）；awesome 只算真的清單的筆數。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 5})

    def fake(kw, limit, topics=(), only=None, **k):
        out = fake_result(only)
        out["github-topic"]["rows"] = [{"name": "topic/first", "stars": 10}] if "github-topic" in out else []
        out["github-keyword"]["rows"] = [{"name": "lead/r0", "stars": 50000, "via": "anchor", "anchor": True,
                                          "anchor_rel": 2}]
        if "awesome" in out:
            out["awesome"]["rows"] = [{"name": "example/trader", "stars": 900, "desc": "awesome trading"}]
        return out

    monkeypatch.setattr(sw, "run_channels", fake)
    assert sw.main(["channels", "quantitative trading", "--ledger", str(path)]) == 0
    out = capsys.readouterr().out
    assert out.index("## 龍頭基線") < out.index("## github-topic") and out.index("- lead/r0") < out.index("- topic/first")
    aw = read_ledger(path)["groups"][0]["channels"]["awesome"]
    assert aw["hits"] == 0, "名字不含 awesome 的一般 repo 不算找到清單"
    assert "awesome" in sw.planned_channels(read_ledger(path)), "沒找到清單，下一組照排 awesome"


def test_channels_keeps_rows_when_graphql_rate_limited(sw, tmp_path, monkeypatch, capsys):
    """R2 審查：REST 字面查詢已成功、GraphQL 一直限速時，舊版整個 github-keyword 回空、awesome 連清單一起清掉。
    現在已拿到的列照印，這組這兩個管道照樣記限速 degraded（下一組照排，不算成功 0 筆）。"""
    path = tmp_path / "led.json"
    write_ledger(path, {"groups": [], "budget": 5})
    naps = []

    def gh(args):
        if args[0] == "api":
            return {"content": base64.b64encode(b"https://github.com/o/good").decode()}
        if "awesome" in args:
            return [{"fullName": "o/awesome-domain", "stargazersCount": 50}]
        return [{"fullName": "o/good", "stargazersCount": 30}]

    def gql(query):
        raise RuntimeError("RATE_LIMITED: API rate limit exceeded for user")

    real = sw.run_channels

    def wrapped(kw, limit, topics=(), only=None, **k):
        keep = [c for c in (only or []) if c in ("github-keyword", "awesome")]   # 其他管道會連網，不跑
        return real(kw, limit, topics, gh=gh, gql=gql, only=keep, sleep=naps.append, retry_wait=0)

    monkeypatch.setattr(sw, "run_channels", wrapped)
    assert sw.main(["channels", "alpha beta", "--ledger", str(path)]) == 0
    out = capsys.readouterr().out
    assert "## github-keyword：只拿到部分結果" in out and "- o/good" in out
    assert "## awesome：只拿到部分結果" in out and "- o/awesome-domain" in out
    led = read_ledger(path)
    kw = led["groups"][0]["channels"]["github-keyword"]
    assert kw["last"] == "error" and kw.get("rate_limited") is True and kw["hits"] == 1
    row = sw.status(led)["groups"][-1]
    assert {"github-keyword", "awesome"} <= set(row["degraded"]) and {"github-keyword", "awesome"} <= set(row["rate_limited"])
    assert "awesome" in sw.planned_channels(led), "awesome 展開被限速：下一組照排"
    assert naps == [0, 0], "github-keyword 與 awesome 展開各退避重試 1 次"
