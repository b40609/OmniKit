# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-research 召回基準：同一份題組（recall_bench.json）與固定關鍵字，量某一版 sweep.py 的召回，兩版並排比。

為什麼有這支：2026-12-07 實機翻車，一題 L1 跑滿 9 組，github-keyword 第 4 到 9 組 0 筆、萬星龍頭幾乎全漏。
改 sweep.py 的管道、排序或輸出之前後各跑一次，用數字證明沒退化。

用法（路徑相對於這個 skill 的資料夾）：
  uv run scripts/recall_bench.py run --sweep <sweep.py> --label A --out <資料夾> [--only q1-quant] [--pace 25]
      照題組逐組跑 channels（像 agent 一樣照它印的 related 指令跑一次 related），存下輸出與指標 <資料夾>/<label>.json。
      兩版不要同時跑（共用 GitHub 限額）；--pace 是組與組之間停幾秒，模擬 agent 讀結果的時間、也避開每分鐘限額。
  uv run scripts/recall_bench.py compare <A.json> <B.json> [--out <報告.md>]
      兩版指標並排成 Markdown 成績單。
  uv run scripts/recall_bench.py history <帳本.json>...
      既有帳本的 github-keyword 0 筆比率（看歷史基線，不連網）。
  uv run scripts/recall_bench.py --selftest

指標：
  - kw_zero：github-keyword 成功回 0 筆的組數比率（查詢出錯的組另記 kw_error，不算 0 筆；B 版另記第一段字面查詢
    0 筆、靠降階救回的組數）。
  - recall_top：龍頭出現在 agent 實際看得到的精簡清單（channels 每管道印的列、龍頭基線、related 前 15 名）。
  - recall_any：龍頭出現在任何印出來的地方（含 related 印出的整串未排序連結）。
  - recall_raw：龍頭出現在原始列（<帳本名>.raw）或 related 結果裡。
  - recall_budget：同量比較，每組 channels 只看印出順序的前 BUDGET 個 repo、related 只看前 BUDGET 名（B 版印得多，
    不能靠量取勝；2026-12-07 R1 審查）。compare 從存下的輸出現算，舊版跑出來的 JSON 也比得了。
  - primary：印出來的不重複一手來源（GitHub repo、論文）與實戰派網域命中數。
  - rate_limited、seconds：限速事件數（每組每個管道最多 1 次，related 每個錯誤 1 次）與 channels／related 實際耗時
    （不含 --pace）。
  - output_bytes：各組 channels 印出的位元組數（agent 要讀的量；召回升高不能靠無限加量）。
  - sweep_sha256：跑的那支 sweep.py 的雜湊（成績單對得回是哪一版）。
"""
import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE / "recall_bench.json"
REPO_LINE = re.compile(r"^-\s+([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)\b")
URL = re.compile(r"https?://[^\s)\]>\"']+")
GH = re.compile(r"github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")
RATE = re.compile(r"rate[\s_-]?limit|\b429\b|too many requests|限速", re.IGNORECASE)
# 只跟「最相關的清單走 related」：沒找到清單時 sweep 另印的「不是清單…再走 related」是選用的，模擬 agent 不跟
HINT = re.compile(r"清單走 related：\s*(uv run scripts/sweep\.py related .+)$", re.MULTILINE)
BUDGET = 10  # 同量比較：每組看前幾個 repo（A 版每組平均印 7 到 9 個）
BENCH_TXT = re.compile(r"g\d+(-related)?\.txt")   # run_question 自己寫的每組輸出
RAW_JSONL = re.compile(r".+-[0-9a-f]{8}\.jsonl")   # sweep.py write_raw 的檔名（slug 加 8 碼雜湊）
PAPER_HOSTS = ("doi.org", "arxiv.org", "openalex.org", "ssrn.com", "semanticscholar.org", "aclanthology.org")


def norm_repo(s):
    s = (s or "").strip().lower().rstrip(".")
    s = re.sub(r"\.git$", "", s)
    return s


def anchor_keys(q):
    """每個龍頭的所有可接受名字（正名＋舊名）。"""
    return [(a["repo"].lower(), {a["repo"].lower(), *[x.lower() for x in a.get("aliases") or []]})
            for a in q["anchors"]]


def found(anchors, names):
    names = {norm_repo(n) for n in names}
    return [repo for repo, keys in anchors if keys & names]


def repos_in_text(text):
    out = set()
    for m in GH.finditer(text or ""):
        out.add(norm_repo(f"{m.group(1)}/{m.group(2)}"))
    return out


def visible_names(stdout):
    """channels 印給 agent 看的列：`- owner/repo ★N…`，外加列內網址指到的 repo。"""
    out = set()
    for line in (stdout or "").splitlines():
        m = REPO_LINE.match(line.strip())
        if m:
            out.add(norm_repo(m.group(1)))
        if line.strip().startswith("- "):
            out |= repos_in_text(line)
    return out


def ordered_names(stdout):
    """channels 印出的 repo，依印出順序、去重（每列先算列首 repo，再算列內網址指到的）。"""
    out = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        m = REPO_LINE.match(line)
        if m:
            out.append(norm_repo(m.group(1)))
        out += sorted(repos_in_text(line))
    return list(dict.fromkeys(out))


def rate_events(stdout):
    """channels 輸出裡的限速事件：每個管道標頭（## 開頭那列，含備註）提到限速就算 1 次。舊版用整段文字的
    regex 次數，一次限速會因為標頭、錯誤原文、「重試 1 次仍被限速」被算成 3、4 次（R1 審查）。"""
    return sum(1 for line in (stdout or "").splitlines() if line.startswith("## ") and RATE.search(line))


def related_rate_events(stdout):
    """related 的 JSON 輸出裡的限速事件：提到限速的錯誤（forks、readme、rank 各算 1 次），加上退避後重試成功的
    retried（R2 審查：重試成功不留紀錄會低估 B 版承受的限速）。"""
    try:
        doc, _ = json.JSONDecoder().raw_decode(stdout[stdout.index("{"):])
    except ValueError:
        return 0
    return sum(1 for e in [*(doc.get("errors") or []), *(doc.get("retried") or [])] if RATE.search(str(e)))


def budget_names(qdir, n=BUDGET):
    """同量比較用的名字：每組 channels 印出順序的前 n 個，加上 related 前 n 名（有排名用排名，沒有用 README 連結順序）。"""
    names = set()
    for f in sorted(Path(qdir).glob("g*.txt")):
        text = f.read_text(encoding="utf-8")
        if "-related" in f.name:
            _, top = related_lists(text)
            names |= set(top[:n])
        else:
            names |= set(ordered_names(text.split("\n[stderr]\n")[0])[:n])
    return names


def kw_zero_groups(per_group_kw):
    """github-keyword 成功但 0 筆的組。出錯的組（last=error，例如限速）另算 kw_error，不混進 0 筆（R1 審查）。"""
    return [x for x in per_group_kw if x.get("hits") == 0 and x.get("last") != "error"]


def printed_urls(stdout):
    return [u.rstrip(".,;") for line in (stdout or "").splitlines() if line.strip().startswith("- ")
            for u in URL.findall(line)]


def host_of(url):
    m = re.match(r"https?://([^/:?#]+)", url or "")
    return (m.group(1).lower() if m else "").removeprefix("www.")


def raw_rows(ledger):
    p = Path(ledger)
    d = p.with_name(p.stem + ".raw")
    rows = []
    for f in sorted(d.glob("*.jsonl")) if d.exists() else []:
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def related_lists(stdout):
    """related 的 JSON 輸出：回（依印出順序的所有連結, agent 看得到的前 15 名）。B 版有 readme_ranked 就用排序後的；
    沒有（A 版從來不排、B 版排名失敗）就用 readme_links 的順序：兩種情況 JSON 都印出完整 readme_links，agent
    看到的一樣，A、B 用同一套算法（R2 審查問過；B 版排名失敗時帳本只記 fork，是為了之後各組還印得出這些連結）。"""
    try:
        start = stdout.index("{")
        doc, _ = json.JSONDecoder().raw_decode(stdout[start:])
    except ValueError:
        return [], []
    forks = [norm_repo(f.get("name")) for f in doc.get("forks") or [] if isinstance(f, dict)]
    links = [norm_repo(x) for x in doc.get("readme_links") or []]
    ranked = [norm_repo(x.get("name")) for x in doc.get("readme_ranked") or [] if isinstance(x, dict)]
    top = (ranked or links)[:15] + forks[:5]
    return forks + links, top


def related_target(cmd):
    """`uv run scripts/sweep.py related <repo> …` 拆開後的 <repo>。"""
    i = cmd.index("related") if "related" in cmd else -1
    return cmd[i + 1] if 0 <= i < len(cmd) - 1 else None


def output_bytes(qdir):
    """這題各組 channels 印出的位元組數（不含 related）：B 版印得多，成績單要並列，不能只看 recall。"""
    return sum(len(f.read_bytes()) for f in Path(qdir).glob("g*.txt") if "-related" not in f.name)


def run_cmd(cmd, cwd):
    t0 = time.monotonic()
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return p, time.monotonic() - t0


def uv():
    return ["uv", "run", "--quiet"]


def clear_outputs(qdir, ledger):
    """重跑前清掉上一次的輸出：只刪這支腳本與 sweep.py 寫的檔（帳本、g<N>.txt、g<N>-related.txt、帳本 .raw 裡
    sweep 命名的 jsonl），使用者放在同一個資料夾的其他檔不動（2026-12-07 R3 審查：舊版刪掉所有 *.txt 與 *.jsonl）。
    回傳刪掉的檔名。"""
    rawdir = ledger.with_name(ledger.stem + ".raw")
    targets = [ledger, *(f for f in qdir.glob("*.txt") if BENCH_TXT.fullmatch(f.name)),
               *(f for f in (rawdir.glob("*.jsonl") if rawdir.exists() else []) if RAW_JSONL.fullmatch(f.name))]
    gone = []
    for f in targets:
        if f.exists():
            f.unlink()
            gone.append(f.name)
    return gone


def run_question(q, sweep, out, pace, log=print):
    sweep = Path(sweep).resolve()
    cwd = sweep.parent.parent  # skill 資料夾（related 指令是 scripts/sweep.py 相對路徑）
    qdir = Path(out) / q["id"]
    qdir.mkdir(parents=True, exist_ok=True)
    ledger = qdir / "ledger.json"
    clear_outputs(qdir, ledger)
    rawdir = ledger.with_name(ledger.stem + ".raw")
    init = [*uv(), str(sweep), "init", str(ledger), "--question", q["question"], "--level", "L1", "--size", "large",
            "--budget", str(len(q["keywords"]))]
    for s in q["subs"]:
        init += ["--sub", s]
    for k in q.get("kinds") or []:
        init += ["--kind", k]
    p, _ = run_cmd(init, cwd)
    if p.returncode != 0:
        raise RuntimeError(f"init 失敗：{p.stderr[-300:]}")
    groups, seconds, related_done = [], 0.0, False
    vis_top, vis_any, rel_all = set(), set(), set()
    urls = []
    for i, kw in enumerate(q["keywords"], 1):
        if i > 1 and pace:
            time.sleep(pace)
        p, sec = run_cmd([*uv(), str(sweep), "channels", kw, "--ledger", str(ledger)], cwd)
        seconds += sec
        (qdir / f"g{i}.txt").write_text(p.stdout + ("\n[stderr]\n" + p.stderr if p.stderr.strip() else ""),
                                        encoding="utf-8")
        names = visible_names(p.stdout)
        vis_top |= names
        vis_any |= names
        urls += printed_urls(p.stdout)
        g = {"keyword": kw, "exit": p.returncode, "seconds": round(sec, 1), "printed": len(names),
             "rate_limited": rate_events(p.stdout)}
        m = HINT.search(p.stdout)
        if m and not related_done:
            related_done = True
            cmd = shlex.split(m.group(1).split("（")[0])
            pr, rsec = run_cmd([*uv(), str(sweep), *cmd[3:]], cwd)
            seconds += rsec
            (qdir / f"g{i}-related.txt").write_text(pr.stdout, encoding="utf-8")
            allr, top = related_lists(pr.stdout)
            rel_all |= set(allr)
            vis_top |= set(top)
            vis_any |= set(allr)
            g["related"] = {"repo": related_target(cmd), "links": len(allr), "seconds": round(rsec, 1)}
            g["rate_limited"] += related_rate_events(pr.stdout)
        groups.append(g)
        log(f"  [{q['id']}] 第 {i} 組完成（{sec:.1f}s，印 {len(names)} 個 repo）：{kw}")
    rows = raw_rows(ledger)
    raw_names = {norm_repo(r.get("name")) for r in rows if r.get("name")} | rel_all
    raw_names |= {norm_repo(r.get("entry")) for r in rows if r.get("entry")}
    per_group_kw = []
    files = sorted(rawdir.glob("*.jsonl")) if rawdir.exists() else []
    led = json.loads(ledger.read_text(encoding="utf-8"))
    for g in led.get("groups", []):
        c = (g.get("channels") or {}).get("github-keyword") or {}
        per_group_kw.append({"group": g["group"], "hits": c.get("hits"), "last": c.get("last"),
                             "errors": len(c.get("errors") or [])})
    literal_zero = 0
    for f in files:
        lines = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
        kw_rows = [x for x in lines if x.get("channel") == "github-keyword" and x.get("name")]
        if any("via" in x for x in kw_rows) and not any(x.get("via") == "literal" for x in kw_rows):
            literal_zero += 1
    anchors = anchor_keys(q)
    hosts = {host_of(u) for u in urls}
    prac = sorted(d for d in q.get("practitioner_domains") or [] if any(h == d or h.endswith("." + d) for h in hosts))
    paper_urls = {u for u in urls if any(host_of(u) == h or host_of(u).endswith("." + h) for h in PAPER_HOSTS)}
    zero = kw_zero_groups(per_group_kw)
    err = [x for x in per_group_kw if x["last"] == "error"]
    return {
        "id": q["id"], "title": q["title"], "groups": groups, "kw": per_group_kw,
        "kw_zero": len(zero), "kw_error": len(err), "kw_groups": len(per_group_kw), "literal_zero": literal_zero,
        "anchors": len(anchors),
        "recall_top": found(anchors, vis_top), "recall_any": found(anchors, vis_any),
        "recall_raw": found(anchors, raw_names), "recall_budget": found(anchors, budget_names(qdir)),
        "printed_repos": len(vis_top), "printed_papers": len(paper_urls), "practitioner_domains": prac,
        "rate_limited": sum(g["rate_limited"] for g in groups),
        "channel_errors": sum(1 for r in rows if r.get("error")),
        "seconds": round(seconds, 1), "output_bytes": output_bytes(qdir),
    }


def cmd_run(args):
    bench = json.loads(Path(args.bench).read_text(encoding="utf-8"))
    out = Path(args.out) / args.label
    out.mkdir(parents=True, exist_ok=True)
    res = {"label": args.label, "sweep": str(Path(args.sweep).resolve()),
           "sweep_sha256": hashlib.sha256(Path(args.sweep).read_bytes()).hexdigest(),
           "started": time.strftime("%Y-%m-%d %H:%M:%S"), "pace": args.pace, "questions": []}
    for q in bench["questions"]:
        if args.only and q["id"] not in args.only:
            continue
        print(f"== {args.label}：{q['id']}（{len(q['keywords'])} 組）", flush=True)
        res["questions"].append(run_question(q, args.sweep, out, args.pace, log=lambda s: print(s, flush=True)))
        if args.cool and q is not bench["questions"][-1]:
            time.sleep(args.cool)
    res["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    path = Path(args.out) / f"{args.label}.json"
    path.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"指標寫到 {path}")
    for q in res["questions"]:
        print(summary_line(q))
    return 0


def pct(n, d):
    return f"{n}/{d}（{(100 * n / d if d else 0):.0f}%）"


def summary_line(q):
    return (f"{q['id']}：kw 0 筆 {pct(q['kw_zero'], q['kw_groups'])}；龍頭 recall 精簡清單 "
            f"{pct(len(q['recall_top']), q['anchors'])}、任何印出 {pct(len(q['recall_any']), q['anchors'])}、"
            f"原始列 {pct(len(q['recall_raw']), q['anchors'])}；印出 repo {q['printed_repos']}、論文 {q['printed_papers']}、"
            f"實戰派網域 {len(q['practitioner_domains'])}；限速 {q['rate_limited']}；耗時 {q['seconds']}s")


def bytes_of(res, q, base=None):
    """成績單的輸出量：JSON 有記就用，沒有（舊版跑出來的）就從 <JSON 所在資料夾>/<label>/<題號>/g*.txt 現算。"""
    if isinstance(q.get("output_bytes"), int):
        return q["output_bytes"]
    if base is None:
        return None
    qdir = Path(base) / res["label"] / q["id"]
    return output_bytes(qdir) if qdir.exists() else None


def qdir_of(res, q, base):
    d = Path(base) / res["label"] / q["id"] if base is not None else None
    return d if d is not None and d.exists() else None


def budget_of(res, q, base, anchors):
    """同量 recall：有存下的輸出就現算（舊版 JSON 沒這欄也比得了），沒有就用 JSON 記的。"""
    d = qdir_of(res, q, base)
    if d is not None and anchors:
        return found(anchors, budget_names(d))
    return q.get("recall_budget")


def rate_of(res, q, base):
    """限速事件：有存下的輸出就用 rate_events 現算（舊版 JSON 的算法會重複計），沒有就用 JSON 記的。"""
    d = qdir_of(res, q, base)
    if d is None:
        return q["rate_limited"]
    n = 0
    for f in sorted(d.glob("g*.txt")):
        text = f.read_text(encoding="utf-8")
        n += related_rate_events(text) if "-related" in f.name else rate_events(text)
    return n


def compare(a, b, base_a=None, base_b=None, anchors_of=None):
    """兩版並排。anchors_of：題號 → anchor_keys，給了才算同量 recall。"""
    qa = {q["id"]: q for q in a["questions"]}
    anchors_of = anchors_of or {}
    L = [f"| 指標 | 題目 | {a['label']} | {b['label']} |", "|---|---|---|---|"]
    for qb in b["questions"]:
        q = qa.get(qb["id"])
        if not q:
            continue
        rows = [
            ("github-keyword 0 筆組數", pct(q["kw_zero"], q["kw_groups"]), pct(qb["kw_zero"], qb["kw_groups"])),
            ("字面查詢 0 筆、靠降階救回", "—", str(qb.get("literal_zero", 0))),
            ("龍頭 recall（精簡清單）", pct(len(q["recall_top"]), q["anchors"]), pct(len(qb["recall_top"]), qb["anchors"])),
            ("龍頭 recall（任何印出）", pct(len(q["recall_any"]), q["anchors"]), pct(len(qb["recall_any"]), qb["anchors"])),
            ("龍頭 recall（原始列）", pct(len(q["recall_raw"]), q["anchors"]), pct(len(qb["recall_raw"]), qb["anchors"])),
            (f"龍頭 recall（同量：每組前 {BUDGET} 個＋related 前 {BUDGET} 名）",
             *(pct(len(r), x["anchors"]) if r is not None else "—" for r, x in (
                 (budget_of(a, q, base_a, anchors_of.get(qb["id"])), q),
                 (budget_of(b, qb, base_b, anchors_of.get(qb["id"])), qb)))),
            ("印出不重複 repo", str(q["printed_repos"]), str(qb["printed_repos"])),
            ("印出論文", str(q["printed_papers"]), str(qb["printed_papers"])),
            ("實戰派／官方網域命中", str(len(q["practitioner_domains"])), str(len(qb["practitioner_domains"]))),
            ("限速事件（每組每管道最多 1 次）", str(rate_of(a, q, base_a)), str(rate_of(b, qb, base_b))),
            ("管道錯誤列", str(q["channel_errors"]), str(qb["channel_errors"])),
            ("channels＋related 耗時（秒）", str(q["seconds"]), str(qb["seconds"])),
            ("channels 印出位元組（agent 要讀的量）", str(bytes_of(a, q, base_a) or "—"), str(bytes_of(b, qb, base_b) or "—")),
        ]
        for name, va, vb in rows:
            L.append(f"| {name} | {qb['id']} | {va} | {vb} |")
    return "\n".join(L) + "\n"


def cmd_compare(args):
    a = json.loads(Path(args.a).read_text(encoding="utf-8"))
    b = json.loads(Path(args.b).read_text(encoding="utf-8"))
    bench = json.loads(Path(args.bench).read_text(encoding="utf-8"))
    text = compare(a, b, Path(args.a).parent, Path(args.b).parent, {q["id"]: anchor_keys(q) for q in bench["questions"]})
    for res in (a, b):
        text += f"\n- {res['label']} 的 sweep.py：{(res.get('sweep_sha256') or '')[:12] or '（舊版 JSON 沒記雜湊）'}"
    for q in bench["questions"]:
        anchors = [r for r, _ in anchor_keys(q)]
        for res in (a, b):
            r = next((x for x in res["questions"] if x["id"] == q["id"]), None)
            if r:
                miss = [x for x in anchors if x not in r["recall_top"]]
                text += f"\n- {res['label']}／{q['id']} 精簡清單漏掉：{'、'.join(miss) or '無'}"
    text += "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"成績單寫到 {args.out}")
    else:
        print(text)
    return 0


def history(paths):
    tot = zero = 0
    for p in paths:
        try:
            led = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for g in led.get("groups", []):
            c = (g.get("channels") or {}).get("github-keyword")
            if isinstance(c, dict) and "hits" in c and c.get("last") != "error":
                tot += 1
                zero += c.get("hits") == 0
    return tot, zero


def cmd_history(args):
    tot, zero = history(args.ledgers)
    print(f"github-keyword 實際查詢 {tot} 組，0 筆 {zero} 組（{(100 * zero / tot if tot else 0):.0f}%）")
    return 0


def selftest():
    fails = []

    def check(name, ok):
        print(("ok   " if ok else "FAIL ") + name)
        if not ok:
            fails.append(name)

    out = "## github-keyword：3 筆\n- Freqtrade/freqtrade ★57634 gpl-3.0\n- x/y\n## exa\n- 標題 (標題) https://github.com/QuantConnect/LEAN\n"
    check("visible_names 抓列首 repo 與列內 GitHub 網址", visible_names(out) == {"freqtrade/freqtrade", "x/y",
                                                                               "quantconnect/lean"})
    q = {"anchors": [{"repo": "d2lang/d2", "aliases": ["terrastruct/d2"]}, {"repo": "a/b"}]}
    check("舊名也算命中", found(anchor_keys(q), {"terrastruct/d2"}) == ["d2lang/d2"])
    rel = 'x\n{"forks": [{"name": "f/1", "stars": 3}], "readme_links": ["a/b", "c/d"], "errors": []}\n'
    allr, top = related_lists(rel)
    check("related：A 版依印出順序、B 版用 readme_ranked", allr == ["f/1", "a/b", "c/d"] and top == ["a/b", "c/d", "f/1"]
          and related_lists('{"forks": [], "readme_links": ["a/b"], "readme_ranked": [{"name": "z/z"}]}')[1] == ["z/z"])
    check("hint 抓得到 related 指令", HINT.search("  → 最相關的清單走 related：uv run scripts/sweep.py related 'a/b' "
                                              "--ledger 'x' --group 'k'") is not None
          and HINT.search("  → 這組沒找到 awesome 清單；分數最高的這個 repo 不是清單，要看它的 fork 與 README 競品再走 "
                          "related：uv run scripts/sweep.py related 'a/b'") is None)
    check("related 目標：從拆開的指令找 related 後面那個", related_target(shlex.split(
        "uv run scripts/sweep.py related 'a/b' --ledger x")) == "a/b" and related_target(["uv", "related"]) is None)
    check("輸出量：JSON 沒記就回 None（不讓成績單爆掉）", bytes_of({"label": "A"}, {"id": "q"}) is None
          and bytes_of({"label": "A"}, {"id": "q", "output_bytes": 7}) == 7)
    check("kw_zero：出錯的組不算成功 0 筆", [x["group"] for x in kw_zero_groups([
        {"group": "ok0", "hits": 0, "last": "ok"}, {"group": "err", "hits": 0, "last": "error"},
        {"group": "hit", "hits": 3, "last": "ok"}])] == ["ok0"])
    lim = ("## github-keyword：查不到（RuntimeError: API rate limit exceeded（重試 1 次仍被限速））　這組算 degraded（限速）\n"
           "## hn：3 筆，帳本沒見過 3 筆，印前 3 筆　限速，退避後重試 1 次成功\n## npm：0 筆\n- rate-limit/lib ★5\n")
    check("限速事件：一個管道標頭只算 1 次（不因錯誤原文、degraded 標記重複計）；列內文字不算",
          rate_events(lim) == 2 and related_rate_events('{"errors": ["rank: RATE_LIMITED: x", "forks: boom"]}') == 1)
    check("限速事件（R2）：related 退避後重試成功的 retried 也算；awesome 備註裡的重試紀錄跟著標頭算 1 次",
          related_rate_events('{"errors": [], "retried": ["readme: 限速，退避後重試 1 次"]}') == 1
          and rate_events("## awesome：2 筆　抓 o/awesome-x 的 README 限速，退避後重試 1 次；已展開 o/awesome-x\n") == 1)
    order = "## 龍頭基線\n- b/lead ★9\n- a/x ★1 https://github.com/c/d\n## github-topic\n- b/lead ★9\n- e/f ★2\n"
    check("同量比較：依印出順序去重取名字（列首 repo 先、再列內網址）", ordered_names(order) == ["b/lead", "a/x", "c/d", "e/f"])
    with tempfile.TemporaryDirectory() as td:
        Path(td, "g1.txt").write_text("".join(f"- o/r{i} ★1\n" for i in range(BUDGET + 5)) + "\n[stderr]\n- s/t\n",
                                      encoding="utf-8")
        Path(td, "g1-related.txt").write_text(json.dumps({"forks": [], "readme_links": [f"l/{i}" for i in range(30)]}),
                                              encoding="utf-8")
        got = budget_names(td)
    check(f"同量比較：每組只看前 {BUDGET} 個、related 前 {BUDGET} 名、stderr 不算",
          got == {f"o/r{i}" for i in range(BUDGET)} | {f"l/{i}" for i in range(BUDGET)})
    with tempfile.TemporaryDirectory() as td:
        qd = Path(td)
        (qd / "ledger.raw").mkdir()
        for name in ("notes.txt", "g1.txt", "g12-related.txt", "ledger.json"):
            (qd / name).write_text("x", encoding="utf-8")
        for name in ("keep.jsonl", "alpha_beta-0123abcd.jsonl"):
            (qd / "ledger.raw" / name).write_text("{}", encoding="utf-8")
        gone = clear_outputs(qd, qd / "ledger.json")
        left = sorted(p.name for p in qd.rglob("*") if p.is_file())
    check("重跑清理（R3）：只刪帳本、g<N>.txt、g<N>-related.txt 與 sweep 命名的 raw 檔，使用者的檔不動",
          sorted(gone) == ["alpha_beta-0123abcd.jsonl", "g1.txt", "g12-related.txt", "ledger.json"]
          and left == ["keep.jsonl", "notes.txt"])
    check("bench 題組可讀、三題、每題有龍頭與關鍵字",
          all(q["anchors"] and q["keywords"] for q in json.loads(BENCH.read_text(encoding="utf-8"))["questions"]))
    print(f"\n{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="omnikit-research 召回基準")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--sweep", required=True)
    r.add_argument("--label", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--bench", default=str(BENCH))
    r.add_argument("--only", action="append", default=[])
    r.add_argument("--pace", type=float, default=25.0)
    r.add_argument("--cool", type=float, default=30.0, help="題與題之間停幾秒")
    c = sub.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    c.add_argument("--bench", default=str(BENCH))
    c.add_argument("--out")
    h = sub.add_parser("history")
    h.add_argument("ledgers", nargs="+")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "compare":
        return cmd_compare(args)
    if args.cmd == "history":
        return cmd_history(args)
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
