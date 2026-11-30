# /// script
# requires-python = ">=3.11"
# dependencies = []
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""分級調研的輔助：開帳本、查程式管道、記名字與底層模式、算什麼時候可以停或預算到了、產附錄、實測星數與授權。

用法（路徑相對於這個 skill 的資料夾）：
  uv run scripts/sweep.py init <帳本.json> --question "<要回答的問題>" --criteria "<判斷標準>" --sub "<子問題>"...
      [--level L0|L1|L2] [--size small|medium|large] [--budget N] [--kind general|skill|mcp|cli|package|product]...
      開帳本（或改帳本的題目設定）：級別與題目大小決定組數預算（L0 3 組；L1 6／9／12 組；L2 每個研究者 6 組）。
  uv run scripts/sweep.py channels "<關鍵字>" [--ledger <帳本.json>] [--topic <topic>]... [--with <管道>]... [--top 5] [--all]
      查這一組該查的程式管道（核心：GitHub topic、GitHub 關鍵字、Exa；按題目：skills.sh、npm、MCP Registry；
      HN 整次前 3 組；awesome 整次 1 次），8 個平行跑。預設每管道只印帳本沒見過的前 5 列（依字面相關度與星數），
      原始列全部寫到帳本旁的 <帳本名>.raw/<組>.jsonl；--all 回到舊行為（8 個管道全查、全部印）。
      限速（HTTP 403 rate limit、429、Exa rateLimit）自動退避重試 1 次，仍失敗就把這組標 degraded。
  uv run scripts/sweep.py add <帳本.json> --group "<關鍵字>" --channel web-zh|web-en|producthunt|related|... --names A B ...
      把網頁搜尋這類 agent 自己查的結果、以及判斷過跟題目相關的名字記進同一組。
  uv run scripts/sweep.py note <帳本.json> --pattern "<底層模式>" --source <一手來源> --sub <子問題編號或原文>
      [--names <代表名字>...] [--group "<組>"]
      答案帳本：記一個底層模式與它的一手來源（官方文件、原始碼行、論文）；沒給 --group 記在最新一組。
  uv run scripts/sweep.py related <owner/repo> [--ledger <帳本.json> --group "<關鍵字>"] [--forks 10]
      主要專案星數最高的 fork，加上 README 裡連到的其他 GitHub repo（競品、awesome 清單的條目）。
  uv run scripts/sweep.py status <帳本.json> [--min-stars 1000]
      名字帳本（連續幾組沒新名字、★N 以上連續幾組沒新的）與答案帳本（每個子問題幾個一手來源、連續幾組沒新模式），
      可不可以停、預算到了沒、缺口。--min-stars 的星數先用搜尋結果帶回來的，沒有的才用 gh 查。
  uv run scripts/sweep.py report <帳本.json> [--min-stars 1000] [--out <附錄.md>]
      從帳本產生報告附錄：查了哪些管道、每組關鍵字、停在第幾組、哪裡查不到、模式表、缺口。不連網。
  uv run scripts/sweep.py verify <owner/repo>...
      用 gh api 實測星數、授權、是否封存、最後 push，附查詢日期。
  uv run scripts/sweep.py --selftest

只送關鍵字與 repo 名稱出去。GitHub 走本機 gh（要先 gh auth login）；其他都是不用金鑰的公開端點
（Exa 匿名有限速；設了 EXA_API_KEY 就帶上，額度較高）。
skills.sh 依 IP 限速：每次至少隔 3 秒，被擋就記「查不到」，不繞過。
"""
import argparse
import base64
import datetime as dt
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STOP_AFTER = 3  # 名字停法：連續幾組沒有新名字（或 ★N 以上沒有新的）就停
ANSWER_STREAK = 2  # 答案停法：連續幾組沒有新的底層模式
ANSWER_MIN_SOURCES = 2  # 答案停法：每個子問題至少幾個不同的一手來源
# 舊帳本沒寫預算時的組數上限。2026-11-17 P3 實測：兩個題目各跑 13 組都沒收斂，兩條平行的調研就把
# Antigravity 一個帳號的額度用完了；2026-11-30 診斷：35 本帳本 40% 兩種名字停法都沒達成。
MAX_GROUPS = 12
LEVELS = ("L0", "L1", "L2")
SIZES = ("small", "medium", "large")
# 組數預算：L0 快查 3 組；L1 依題目大小 6／9／12 組；L2 兩個研究者各一本帳本、每本 6 組
BUDGETS = {"L0": {"small": 3, "medium": 3, "large": 3},
           "L1": {"small": 6, "medium": 9, "large": 12},
           "L2": {"small": 6, "medium": 6, "large": 6}}
# 8 個程式管道（--all 全查，就是舊行為）
SCRIPT_CHANNELS = ("github-topic", "github-keyword", "awesome", "skills-sh", "npm", "mcp-registry", "hn", "exa")
# 核心：每組都查。2026-11-30 診斷（349 組）：記名率 exa 21.5%、github-keyword 20.9%、github-topic 16.4%
CORE_CHANNELS = ("github-topic", "github-keyword", "exa")
# 按題目才查：skills-sh 5.4%、npm 4.2%、mcp-registry 1.6%，只對同類題目有用
KINDS = ("general", "skill", "mcp", "cli", "package", "product")
KIND_CHANNELS = {"general": (), "skill": ("skills-sh",), "mcp": ("mcp-registry",), "cli": ("npm",),
                 "package": ("npm",), "product": ()}
HN_MIN, HN_MAX = 2, 3  # HN 9.8%、多為文章線索：整次查 2 到 3 組（channels 自動查前 3 組）
# awesome 349 組只貢獻 1 個名字：整次查 1 次，挑 1 份最相關的清單走 related
# Exa 語意搜尋（2026-11-30 轉正，349 組記名率 21.5%；見 data/tools/exa.yaml）：直接對 hosted MCP 講協定，
# 不裝進任何 agent。匿名可用、有限速；有環境變數 EXA_API_KEY 就用 x-api-key 標頭帶上（不印、不存）。
EXA_MCP = "https://mcp.exa.ai/mcp"
WEB = ("web-zh", "web-en")
# 整次調研至少各查一次的（producthunt 只在 --kind product；hn 至少 HN_MIN 組）
ONCE = {"web-zh": "中文網頁搜尋", "web-en": "英文網頁搜尋", "related": "主要專案的 fork 與 README 提到的競品（related）",
        "producthunt": "Product Hunt（網頁搜尋 site:producthunt.com）", "hn": f"Hacker News（整次至少 {HN_MIN} 組）"}
TOP_N = 5  # channels 每個管道預設印幾列
RETRY_WAIT = 8.0  # 限速時退避幾秒再重試 1 次
HN = "https://hn.algolia.com/api/v1/search"
NPM = "https://registry.npmjs.org/-/v1/search"
REGISTRY = "https://registry.modelcontextprotocol.io/v0/servers"
SKILLS = "https://skills.sh/api/search"
SKILLS_GAP = 3
# 虛詞：組相鄰詞時直接跳過；STOP_WORDS 其他的（ai、agent…）是通用字，組相鄰詞時當斷點
FUNCTION_WORDS = {"for", "the", "and", "with", "a", "an", "to", "of", "from", "in", "on", "by", "into", "using",
                  "your", "any"}
STOP_WORDS = {"mcp", "skill", "skills", "plugin", "plugins", "agent", "agents", "claude", "codex", "tool", "tools",
              "server", "servers", "ai", "llm", "cli"} | FUNCTION_WORDS
# 相鄰兩個字都是這種就不當 topic（open-source、source-framework 這類只剩通用字的詞組）
GENERIC_WORDS = {"open", "source", "framework", "frameworks", "library", "libraries", "app", "apps", "application",
                 "manager", "management", "system", "systems", "platform", "generator", "best", "free", "simple",
                 "awesome", "list", "based", "online", "service", "services", "api", "sdk", "design", "data"}
RATE_LIMIT = re.compile(r"rate[\s_-]?limit|\b429\b|too many requests", re.IGNORECASE)
REPO = re.compile(r"github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")
NOT_REPO_OWNERS = {"orgs", "topics", "sponsors", "features", "marketplace", "apps", "settings", "about", "login",
                   "collections", "search", "site", "pricing", "enterprise", "users", "user-attachments"}


# ---------- 名字與帳本 ----------

def repo_of(text):
    """從網址或文字抓出 owner/repo（小寫）；不是 repo 的（topics、orgs…）回 None。"""
    m = REPO.search(text or "")
    if not m or m.group(1).lower() in NOT_REPO_OWNERS:
        return None
    name = re.sub(r"\.git$", "", m.group(2)).rstrip(".")
    return f"{m.group(1)}/{name}".lower() if name else None


def key_of(name):
    """帳本裡比對用的名字：有 owner/repo 就用它，否則用小寫、去掉空白與標點的名稱。"""
    repo = repo_of(name) or (name.lower() if re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name or "") else None)
    return repo or re.sub(r"[^0-9a-z一-鿿]+", "", (name or "").lower())


def short(key):
    return re.sub(r"[^0-9a-z]+", "", key.split("/")[-1])


def seen_before(key, keys, shorts):
    """repo 比全名；沒有 owner 的名字也比 repo 的短名，避免「archify」跟「tt-a1i/archify」算成兩個。"""
    if key in keys:
        return True
    return ("/" not in key and key in shorts) or ("/" in key and short(key) in keys)


def is_rate_limited(text):
    return bool(RATE_LIMIT.search(text or ""))


def norm_text(s):
    return re.sub(r"[\s\W_]+", "", (s or "").lower())


def norm_source(s):
    return (s or "").strip().rstrip("/").lower()


def load(path):
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"created": dt.date.today().isoformat(), "groups": []}


def save(path, ledger):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")


def kinds_of(ledger):
    return [k for k in (ledger.get("kinds") or ["general"]) if k in KIND_CHANNELS] or ["general"]


def required_channels(ledger):
    """每組都要查的程式管道：核心加上題目類型帶進來的。網頁搜尋另算（web-zh 或 web-en 至少一種）。"""
    out = list(CORE_CHANNELS)
    for k in kinds_of(ledger):
        out += [c for c in KIND_CHANNELS[k] if c not in out]
    return out


def budget_of(ledger):
    b = ledger.get("budget")
    return b if isinstance(b, int) and b > 0 else MAX_GROUPS


def init_ledger(ledger, question, criteria=None, subs=(), level="L1", size="medium", budget=None, kinds=(),
                min_stars=1000):
    """寫入（或改）帳本的題目設定；已記的組、模式、星數都保留。min_stars 存進帳本，之後 status、add、note
    不給 --min-stars 也照它算 ★ 停法（2026-11-30 L1 實跑：只跑不帶門檻的 status，★ 停法第 8 組就成立卻多跑 1 組）。
    回傳警告清單。"""
    if level not in LEVELS:
        raise ValueError(f"級別要是 {LEVELS} 之一：{level}")
    if size not in SIZES:
        raise ValueError(f"題目大小要是 {SIZES} 之一：{size}")
    bad = [k for k in kinds if k not in KIND_CHANNELS]
    if bad:
        raise ValueError(f"題目類型要是 {KINDS} 之一：{', '.join(bad)}")
    warns = []
    ledger["question"] = question
    if criteria is not None:
        ledger["criteria"] = criteria
    if subs:
        old = {p.get("sub") for p in ledger.get("patterns", [])}
        ledger["subquestions"] = list(dict.fromkeys(s.strip() for s in subs if s.strip()))
        gone = sorted(s for s in old if s and s not in ledger["subquestions"])
        if gone:
            warns.append("這些子問題已經有模式、但新設定沒有：" + "、".join(gone))
    ledger.setdefault("subquestions", [])
    if level != "L0" and not ledger["subquestions"]:
        warns.append("L1、L2 要用 --sub 寫 2 到 5 個子問題，答案停法才算得出來")
    ledger["level"], ledger["size"] = level, size
    ledger["budget"] = budget or BUDGETS[level][size]
    ledger["kinds"] = list(dict.fromkeys(kinds)) or ["general"]
    ledger["min_stars"] = min_stars
    ledger.setdefault("patterns", [])
    ledger.setdefault("groups", [])
    return warns


def record(ledger, group, channel, names, error=None, hits=None):
    """一個管道的結果記進一組（同一組可以分好幾次記）。names 是判斷過、跟題目相關的工具名；
    hits 是這個管道回了幾筆原始結果（程式管道只記這個，雜訊不算名字）。error 不是 None 就是「查不到」，
    錯誤是限速的另外標 rate_limited（這組算 degraded，不推進停機連續數）。"""
    g = next((x for x in ledger["groups"] if x["group"] == group), None)
    if g is None:
        g = {"group": group, "channels": {}, "at": dt.datetime.now().isoformat(timespec="seconds")}
        ledger["groups"].append(g)
    c = g["channels"].setdefault(channel, {"names": [], "errors": []})
    for n in names:
        if n and n not in c["names"]:
            c["names"].append(n)
    if error:
        c["errors"].append(error)
        if is_rate_limited(error):
            c["rate_limited"] = True
    if hits is not None:
        c["hits"] = c.get("hits", 0) + hits
    return g


def note(ledger, pattern, source, sub, names=(), group=None):
    """答案帳本記一筆：底層模式、一手來源、對應子問題、代表名字。sub 可寫編號（1 起算）或原文。"""
    subs = ledger.get("subquestions") or []
    if not subs:
        raise ValueError("帳本還沒有子問題：先用 init --sub 寫子問題")
    if str(sub).isdigit() and 1 <= int(sub) <= len(subs):
        sub = subs[int(sub) - 1]
    if sub not in subs:
        raise ValueError(f"子問題「{sub}」不在帳本裡（有：{'；'.join(f'{i}. {s}' for i, s in enumerate(subs, 1))}）")
    if not (pattern or "").strip() or not (source or "").strip():
        raise ValueError("--pattern 與 --source 都要寫；來源要是一手的（官方文件、原始碼行、論文），不是搜尋摘要")
    groups = [g["group"] for g in ledger.get("groups", [])]
    if group is None:
        if not groups:
            raise ValueError("帳本還沒有任何一組：先跑 channels 或 add")
        group = groups[-1]
    elif group not in groups:
        raise ValueError(f"帳本沒有「{group}」這組")
    entry = {"pattern": pattern.strip(), "source": source.strip(), "sub": sub, "names": list(names), "group": group}
    ledger.setdefault("patterns", []).append(entry)
    return entry


def answer_state(ledger):
    """答案帳本：每個子問題的一手來源、每組首見的模式（依組別順序，不依記錄順序）。"""
    subs = ledger.get("subquestions") or []
    order = {g["group"]: i for i, g in enumerate(ledger.get("groups", []))}
    sources = {s: set() for s in subs}
    first = {}  # 模式 → (組別序號, 名稱)
    for p in ledger.get("patterns", []):
        if p.get("sub") in sources:
            sources[p["sub"]].add(norm_source(p.get("source")))
        k, i = norm_text(p.get("pattern")), order.get(p.get("group"))
        if k and i is not None and (k not in first or i < first[k][0]):
            first[k] = (i, p["pattern"])
    new_by_group = {}
    for i, name in first.values():
        new_by_group.setdefault(i, []).append(name)
    return {"subs": subs, "sources": {s: len(v) for s, v in sources.items()}, "new_by_group": new_by_group,
            "patterns": len(first)}


def status(ledger, min_stars=None):
    """依帳本的組別順序算三種停法與預算。
    - 名字停法：連續 STOP_AFTER 組沒有新名字；或給了 min_stars 時，★min_stars 以上的 GitHub repo 連續 STOP_AFTER 組沒有
      新的（帳本裡還有 repo 沒查過星數時不判定）。
    - 答案停法：每個子問題都有 ANSWER_MIN_SOURCES 個以上不同的一手來源，而且連續 ANSWER_STREAK 組沒有新模式。
    三種都要整次該查一次的管道（ONCE）都查過。一組裡有該查的管道沒查過，那組不算完成、連續數歸零；
    一組有管道被限速（degraded）而且沒有新東西，連續數不推進也不歸零。
    到預算還沒有任何停法成立：budget_reached，交卷並列缺口。"""
    stars = ledger.get("stars", {})
    req = required_channels(ledger)
    ans = answer_state(ledger)
    keys, shorts, rows = set(), set(), []
    streak = nstreak = pstreak = 0
    for gi, g in enumerate(ledger["groups"]):
        names = []
        for c in g["channels"].values():
            names += c["names"]
        new = []
        for n in names:
            k = key_of(n)
            if k and not seen_before(k, keys, shorts) and k not in [key_of(x) for x in new]:
                new.append(n)
        for n in names:
            k = key_of(n)
            if k and not seen_before(k, keys, shorts):
                keys.add(k)
                shorts.add(short(k))
        failed = sorted(ch for ch, c in g["channels"].items() if c["errors"] and not c["names"] and not c.get("hits"))
        degraded = sorted(ch for ch in failed
                          if g["channels"][ch].get("rate_limited") or any(map(is_rate_limited, g["channels"][ch]["errors"])))
        missing = [ch for ch in req if ch not in g["channels"]]
        if not any(ch in g["channels"] for ch in WEB):
            missing.append("web-zh 或 web-en")
        complete = not missing
        notable = [n for n in new if min_stars is not None
                   and ((stars.get(key_of(n)) or {}).get("stars") or 0) >= min_stars]
        newp = ans["new_by_group"].get(gi, [])
        streak, nstreak, pstreak = (advance(s, found, complete, degraded)
                                    for s, found in ((streak, new), (nstreak, notable), (pstreak, newp)))
        rows.append({"group": g["group"], "names": len({key_of(n) for n in names if key_of(n)}), "new": new,
                     "new_notable": notable, "new_patterns": newp, "missing": missing, "failed": failed,
                     "degraded": degraded, "complete": complete, "streak": streak, "notable_streak": nstreak,
                     "pattern_streak": pstreak, "channels": list(g["channels"])})
    once_missing = once_missing_of(ledger)
    unpriced = repos_without_stars(ledger) if min_stars is not None else []
    stop = streak >= STOP_AFTER and not once_missing
    stop_notable = min_stars is not None and nstreak >= STOP_AFTER and not once_missing and not unpriced
    thin = [s for s in ans["subs"] if ans["sources"][s] < ANSWER_MIN_SOURCES]
    stop_answer = bool(ans["subs"]) and not thin and pstreak >= ANSWER_STREAK and not once_missing
    can_stop = stop or stop_notable or stop_answer
    budget = budget_of(ledger)
    budget_reached = not can_stop and len(rows) >= budget
    gaps = [f"子問題「{s}」只有 {ans['sources'][s]} 個一手來源（要 {ANSWER_MIN_SOURCES} 個）" for s in thin]
    if ans["subs"] and pstreak < ANSWER_STREAK:
        gaps.append(f"答案停法沒成立：連續 {pstreak} 組沒有新模式（要 {ANSWER_STREAK} 組）")
    if stop_notable and not stop:
        gaps.append(f"長尾未飽和：★{min_stars} 以下與沒有星數的名字不保證找齊")
    gaps += [f"整次調研還沒查過：{ONCE[k]}" for k in once_missing]
    if unpriced:
        gaps.append(f"{len(unpriced)} 個 repo 沒查到星數")
    dg = [r["group"] for r in rows if r["degraded"]]
    if dg:
        gaps.append("被限速、沒查完整的組：" + "、".join(dg))
    return {"groups": rows, "total": len(keys), "streak": streak, "once_missing": once_missing, "stop": stop,
            "min_stars": min_stars, "notable_streak": nstreak, "unpriced": unpriced, "stop_notable": stop_notable,
            "subquestions": ans["subs"], "sources": ans["sources"], "patterns": ans["patterns"],
            "pattern_streak": pstreak, "stop_answer": stop_answer, "can_stop": can_stop,
            "level": ledger.get("level"), "budget": budget, "budget_reached": budget_reached,
            "over_budget": budget_reached, "gaps": gaps}


def advance(streak, found, complete, degraded):
    """連續數往下一組：沒查完或有新東西歸零；被限速（degraded）不推進也不歸零；否則加 1。"""
    if not complete or found:
        return 0
    return streak if degraded else streak + 1


def once_missing_of(ledger):
    groups = ledger["groups"]
    need = ["web-zh", "web-en", "related"] + (["producthunt"] if "product" in kinds_of(ledger) else [])
    out = [k for k in need if not any(k in g["channels"] for g in groups)]
    if sum("hn" in g["channels"] for g in groups) < HN_MIN:
        out.append("hn")
    return out


def stop_point(ledger, min_stars=None):
    """逐組重算：第幾組起哪種停法成立（1 起算）；都沒成立回 (None, None)。"""
    for k in range(1, len(ledger["groups"]) + 1):
        names = {g["group"] for g in ledger["groups"][:k]}
        sub = dict(ledger, groups=ledger["groups"][:k],
                   patterns=[p for p in ledger.get("patterns", []) if p.get("group") in names])
        st = status(sub, min_stars)
        if st["can_stop"]:
            how = "答案停法" if st["stop_answer"] else ("名字停法（飽和）" if st["stop"] else f"名字停法（★{min_stars}）")
            return k, how
    return None, None


def repos_without_stars(ledger):
    stars = ledger.get("stars", {})
    return sorted({key_of(n) for g in ledger["groups"] for c in g["channels"].values() for n in c["names"]
                   if "/" in key_of(n) and key_of(n) not in stars})


def price(ledger, gh=None, today=None):
    """帳本裡還沒有星數的 GitHub repo 用 gh 查一次，存進 ledger["stars"]（key 是帳本裡的名字）。
    搜尋結果帶回來的星數 channels 已經先存了，這裡只查剩下的；查不到的記 0 星與錯誤，下次不重查。回傳這次查了幾個。"""
    stars = ledger.setdefault("stars", {})
    todo = repos_without_stars(ledger)
    for key in todo:
        row = verify([key], gh=gh or gh_json, today=today)[0]
        stars[key] = {"stars": row.get("stars") or 0, "checked": row["checked"]}
        if row.get("error"):
            stars[key]["error"] = row["error"]
    return len(todo)


def keep_stars(ledger, res, today=None):
    """GitHub 搜尋結果本來就帶星數：順手存進帳本，status --min-stars 就不用再逐個 gh api 查。回傳新存幾個。"""
    stars = ledger.setdefault("stars", {})
    day, n = (today or dt.date.today()).isoformat(), 0
    for ch in ("github-topic", "github-keyword", "awesome"):
        for r in (res.get(ch) or {}).get("rows", []):
            k = key_of(r.get("name"))
            if "/" in k and r.get("stars") is not None and k not in stars:
                stars[k] = {"stars": r["stars"], "checked": day, "via": "search"}
                n += 1
    return n


# ---------- 連網 ----------

def http_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "omnikit-research", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def gh_json(args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                         check=False)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "gh 失敗").strip().splitlines()[-1][:200])
    return json.loads(out.stdout or "null")


MAX_TOPICS = 5


def topics_of(keyword):
    """關鍵字 → GitHub topic：整串、拿掉通用字後的整串，再加原文相鄰的兩個字（architecture-diagram 這種最常見的
    topic 長這樣）；空白換 -，最多 MAX_TOPICS 個。相鄰只跳過虛詞（from、for…），中間隔著 ai、agent 這類通用字的
    不算相鄰（bookmark manager ai tagging 不產生 manager-tagging）；兩個字都是 GENERIC_WORDS 的也不產生
    （open-source、source-framework）。中文關鍵字沒有 topic。"""
    words = re.findall(r"[a-z0-9]+", keyword.lower())
    core = [w for w in words if w not in STOP_WORDS]
    pairs = []
    if len(core) >= 3:
        seq = [w for w in words if w not in FUNCTION_WORDS]
        for a, b in itertools.pairwise(seq):
            if a in STOP_WORDS or b in STOP_WORDS or (a in GENERIC_WORDS and b in GENERIC_WORDS):
                continue
            pairs.append([a, b])
    out = []
    for ws in [words, core] + pairs:
        t = "-".join(ws)
        if ws and len(t) >= 3 and t not in out:
            out.append(t)
    return out[:MAX_TOPICS]


def term_of(keyword):
    words = [w for w in re.findall(r"[a-z0-9]+", keyword.lower()) if w not in STOP_WORDS]
    return " ".join(words)


GH_FIELDS = "fullName,stargazersCount,description,license,updatedAt,isArchived"


def repo_rows(items):
    return [{"name": i["fullName"].lower(), "stars": i.get("stargazersCount"),
             "license": (i.get("license") or {}).get("key"), "archived": i.get("isArchived"),
             "desc": (i.get("description") or "")[:100]} for i in items or []]


def ch_github_topic(keyword, limit, gh, extra_topics=()):
    rows, notes = [], []
    for t in list(dict.fromkeys([*extra_topics, *topics_of(keyword)])):
        got = repo_rows(gh(["search", "repos", "--topic", t, "--sort", "stars", "--limit", str(limit), "--json", GH_FIELDS]))
        notes.append(f"topic:{t}={len(got)}")
        rows += [r for r in got if r["name"] not in {x["name"] for x in rows}]
    return rows, notes


def ch_github_keyword(keyword, limit, gh):
    # 一個參數帶空白，gh 會當成整句精確比對（實測「codebase diagram generator」0 筆）；拆成字是每個字都要中
    words = keyword.split()
    return repo_rows(gh(["search", "repos", *words, "--sort", "stars", "--limit", str(limit), "--json", GH_FIELDS])), []


def ch_awesome(keyword, limit, gh):
    words = (term_of(keyword) or keyword).split()[:3]
    rows = repo_rows(gh(["search", "repos", "awesome", *words, "--sort", "stars", "--limit", str(min(limit, 5)),
                         "--json", GH_FIELDS]))
    return rows, ["awesome 清單本身不是候選：挑最相關的 1 份用 related 抽條目"]


def ch_hn(keyword, limit, fetch):
    doc = fetch(f"{HN}?{urllib.parse.urlencode({'query': keyword, 'tags': 'story', 'hitsPerPage': limit})}")
    rows = []
    for h in doc.get("hits") or []:
        url = h.get("url") or ""
        rows.append({"name": repo_of(url) or (h.get("title") or "")[:80], "points": h.get("points"),
                     "url": url or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                     "lead": not repo_of(url)})
    return rows, ["lead=true 的是文章標題，不是工具名：點進去看，有工具名再用 add 記"]


def ch_npm(keyword, limit, fetch):
    doc = fetch(f"{NPM}?{urllib.parse.urlencode({'text': keyword, 'size': limit})}")
    rows = []
    for o in doc.get("objects") or []:
        p = o.get("package") or {}
        repo = repo_of(((p.get("links") or {}).get("repository")) or "")
        rows.append({"name": repo or p.get("name"), "npm": p.get("name"), "desc": (p.get("description") or "")[:100]})
    return rows, []


def ch_registry(keyword, limit, fetch):
    term = next((w for w in re.findall(r"[a-z0-9]+", keyword.lower()) if w not in STOP_WORDS and len(w) >= 3), None)
    if not term:
        return [], ["關鍵字沒有 3 個字元以上的英文字，Registry 不查"]
    doc = fetch(f"{REGISTRY}?{urllib.parse.urlencode({'search': term, 'version': 'latest', 'limit': min(limit, 100)})}")
    rows = []
    for item in doc.get("servers") or []:
        s = item.get("server") or {}
        repo = repo_of((s.get("repository") or {}).get("url") or "")
        rows.append({"name": repo or s.get("name"), "registry": s.get("name"), "desc": (s.get("description") or "")[:100]})
    return rows, [f"Registry 只比對名稱子字串，送出的字：{term}"]


_last_skills = [0.0]


def ch_skills(keyword, limit, fetch, sleep=time.sleep, clock=time.monotonic):
    term = term_of(keyword)
    if len(term) < 2:
        return [], ["拿掉通用字後沒有關鍵字，skills.sh 不查"]
    wait = SKILLS_GAP - (clock() - _last_skills[0])
    if wait > 0:
        sleep(wait)
    try:
        doc = fetch(f"{SKILLS}?{urllib.parse.urlencode({'q': term, 'limit': limit})}")
    finally:
        _last_skills[0] = clock()
    rows = []
    for s in doc.get("skills") or []:
        src, skill = str(s.get("source") or ""), str(s.get("skillId") or s.get("name") or "")
        if re.fullmatch(r"[A-Za-z0-9-]+/[\w.-]+", src):
            rows.append({"name": src.lower(), "skill": skill, "installs": s.get("installs")})
    return rows, []


def exa_post(payload, session=None):
    """對 Exa hosted MCP 送一個 JSON-RPC 訊息，回（回應, session id）。回應可能是 JSON 或 SSE。"""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "User-Agent": "omnikit-research"}
    if session:
        headers["Mcp-Session-Id"] = session
    if os.environ.get("EXA_API_KEY"):
        headers["x-api-key"] = os.environ["EXA_API_KEY"]
    req = urllib.request.Request(EXA_MCP, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=90) as resp:
        session = resp.headers.get("Mcp-Session-Id") or session
        body = resp.read().decode("utf-8", "replace")
    if not body.strip():
        return None, session
    if body.lstrip().startswith("{"):
        return json.loads(body), session
    msgs = [json.loads(x[5:]) for x in body.splitlines() if x.startswith("data:") and x[5:].strip()]
    return next((m for m in msgs if "result" in m or "error" in m), None), session


def ch_exa(keyword, limit, post=exa_post):
    _, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "omnikit-research", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    # objective 必填；實測寫不寫任務描述結果幾乎一樣，所以用關鍵字本身
    res, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "web_search_exa",
                              "arguments": {"query": keyword, "objective": keyword, "numResults": min(limit, 10)}}}, sid)
    if not res or res.get("error") or (res.get("result") or {}).get("isError"):
        raise RuntimeError(f"Exa 回錯誤：{str((res or {}).get('error') or res)[:150]}")
    text = "".join(x.get("text", "") for x in res["result"].get("content", []))
    rows = []
    # 一筆結果一個 Title 區塊，網址取區塊裡第一個 URL 行：頁面內文也可能出現「URL: …」，
    # 兩串各自 findall 再 zip 會錯位（2026-11-30 實測「deep research max tool calls」這組標題配錯網址）
    for block in re.split(r"^(?=Title: )", text, flags=re.MULTILINE):
        t = re.search(r"^Title: (.*)$", block, re.MULTILINE)
        u = re.search(r"^URL: (.*)$", block, re.MULTILINE)
        if t and u:
            rows.append({"name": repo_of(u.group(1)) or t.group(1).strip()[:80], "url": u.group(1).strip(),
                         "lead": not repo_of(u.group(1))})
    auth = "金鑰" if os.environ.get("EXA_API_KEY") else "匿名"
    return rows, [f"{auth}；名字取 repo 或頁面標題，標題要自己判斷工具名"]


CHANNEL_ERRORS = (RuntimeError, OSError, ValueError, KeyError, TypeError, urllib.error.URLError,
                  subprocess.TimeoutExpired)


def run_channels(keyword, limit, topics=(), gh=gh_json, fetch=http_json, exa=exa_post, only=None,
                 sleep=time.sleep, retry_wait=None):
    """查 only 指定的管道（None 就是 8 個全查），平行跑；限速的錯誤退避 retry_wait 秒重試 1 次。
    回傳 {管道: {rows, notes, error, rate_limited}}，順序照 SCRIPT_CHANNELS。"""
    jobs = {
        "github-topic": lambda: ch_github_topic(keyword, limit, gh, topics),
        "github-keyword": lambda: ch_github_keyword(keyword, limit, gh),
        "awesome": lambda: ch_awesome(keyword, limit, gh),
        "skills-sh": lambda: ch_skills(keyword, limit, fetch),
        "npm": lambda: ch_npm(keyword, limit, fetch),
        "mcp-registry": lambda: ch_registry(keyword, limit, fetch),
        "hn": lambda: ch_hn(keyword, limit, fetch),
        "exa": lambda: ch_exa(keyword, limit, exa),
    }
    names = [n for n in jobs if only is None or n in only]
    wait = RETRY_WAIT if retry_wait is None else retry_wait

    def one(name):
        for attempt in (1, 2):
            try:
                rows, notes = jobs[name]()
                return name, {"rows": rows, "notes": notes + (["限速，退避後重試 1 次成功"] if attempt == 2 else []),
                              "error": None, "rate_limited": False}
            except CHANNEL_ERRORS as e:
                err = f"{type(e).__name__}: {str(e)[:200]}"
                if attempt == 1 and is_rate_limited(err):
                    sleep(wait)
                    continue
                return name, {"rows": [], "notes": [], "error": err + ("（重試 1 次仍被限速）" if attempt == 2 else ""),
                              "rate_limited": is_rate_limited(err)}

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
        got = dict(ex.map(one, names))
    return {n: got[n] for n in names}


def planned_channels(ledger, extra=(), everything=False):
    """這一組要查的程式管道：核心＋題目類型帶的；HN 整次前 HN_MAX 組；awesome 整次 1 次；extra 是 --with 指定的。"""
    if everything:
        return list(SCRIPT_CHANNELS)
    out = required_channels(ledger)
    groups = ledger.get("groups", [])
    if sum("hn" in g["channels"] for g in groups) < HN_MAX:
        out.append("hn")
    if not any("awesome" in g["channels"] for g in groups):
        out.append("awesome")
    out += [c for c in extra if c not in out]
    bad = [c for c in out if c not in SCRIPT_CHANNELS]
    if bad:
        raise ValueError(f"沒有這個程式管道：{', '.join(bad)}（有：{', '.join(SCRIPT_CHANNELS)}）")
    return [c for c in SCRIPT_CHANNELS if c in out]


def terms_of(keyword):
    words = [w for w in re.findall(r"[a-z0-9]+", keyword.lower()) if w not in STOP_WORDS]
    return words or re.findall(r"[a-z0-9]+|[一-鿿]+", keyword.lower())


def score(row, terms):
    """字面相關度（關鍵字的字有幾成出現在名字與說明裡）＋熱門度（星數、安裝數或 HN 分數取 log，最多 1 分）。"""
    text = " ".join(str(row.get(k) or "") for k in ("name", "desc", "npm", "registry", "skill", "url")).lower()
    rel = sum(t in text for t in terms) / len(terms) if terms else 0.0
    pop = row.get("stars") or row.get("installs") or row.get("points") or 0
    return rel + min(math.log10(max(pop, 0) + 1) / 5, 1.0)


def pick(res, keyword, ledger, top=TOP_N):
    """每個管道只挑帳本沒見過、這次也還沒印過的列，依 score 取前 top 列（awesome 只取 1 份）。
    回傳 {管道: (要印的列, 新列數)}；已印的名字加進 ledger["shown"]，下一組不再重印。"""
    keys, shorts = set(), set()
    for k in ledger.get("shown", []) + [key_of(n) for g in ledger.get("groups", [])
                                         for c in g["channels"].values() for n in c["names"]]:
        if k:
            keys.add(k)
            shorts.add(short(k))
    terms, out, shown = terms_of(keyword), {}, ledger.setdefault("shown", [])
    for ch, r in res.items():
        fresh = [(i, x) for i, x in enumerate(r["rows"]) if key_of(x.get("name")) and
                 not seen_before(key_of(x.get("name")), keys, shorts)]
        fresh.sort(key=lambda ix: (-score(ix[1], terms), ix[0]))
        chosen = [x for _, x in fresh[:1 if ch == "awesome" else top]]
        for x in chosen:
            k = key_of(x["name"])
            keys.add(k)
            shorts.add(short(k))
            shown.append(k)
        out[ch] = (chosen, len(fresh))
    return out


def slug(text):
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", text.strip())[:80].strip("._")
    return s or "group"


def raw_path(ledger_path, group):
    p = Path(ledger_path)
    return p.with_name(p.stem + ".raw") / f"{slug(group)}.jsonl"


def write_raw(ledger_path, group, res, shown_keys):
    """原始列全部寫到帳本旁 <帳本名>.raw/<組>.jsonl（同一組再查就接在後面），供事後稽核漏抓。"""
    path = raw_path(ledger_path, group)
    path.parent.mkdir(parents=True, exist_ok=True)
    at = dt.datetime.now().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as f:
        for ch, r in res.items():
            if r["error"]:
                f.write(json.dumps({"at": at, "channel": ch, "error": r["error"]}, ensure_ascii=False) + "\n")
            for x in r["rows"]:
                f.write(json.dumps({"at": at, "channel": ch, "shown": key_of(x.get("name")) in shown_keys, **x},
                                   ensure_ascii=False) + "\n")
    return path


def related(repo, forks, gh=gh_json):
    """主要專案星數最高的 fork，加上 README 連到的其他 GitHub repo。"""
    out = {"forks": [], "readme_links": [], "errors": []}
    try:
        items = gh(["api", f"repos/{repo}/forks?sort=stargazers&per_page={forks}"])
        out["forks"] = [{"name": i["full_name"].lower(), "stars": i.get("stargazers_count")} for i in items or []
                        if i.get("stargazers_count")]
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        out["errors"].append(f"forks: {e}")
    try:
        doc = gh(["api", f"repos/{repo}/readme"])
        text = base64.b64decode(doc.get("content") or "").decode("utf-8", "replace")
        me = repo.lower()
        links = []
        for m in REPO.finditer(text):
            r = repo_of(m.group(0))
            if r and r != me and r not in links:
                links.append(r)
        out["readme_links"] = links
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        out["errors"].append(f"readme: {e}")
    return out


def verify(repos, gh=gh_json, today=None):
    today = (today or dt.date.today()).isoformat()
    rows = []
    for r in repos:
        r = repo_of(r) or r.lower()
        try:
            d = gh(["api", f"repos/{r}"])
            rows.append({"repo": d.get("full_name"), "stars": d.get("stargazers_count"),
                         "license": ((d.get("license") or {}).get("spdx_id")) or "無", "archived": d.get("archived"),
                         "pushed": (d.get("pushed_at") or "")[:10], "checked": today})
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            rows.append({"repo": r, "error": str(e)[:200], "checked": today})
    return rows


# ---------- 輸出 ----------

def fmt_row(r):
    bits = [r["name"]]
    for k, label in (("stars", "★"), ("installs", "裝"), ("points", "HN分")):
        if r.get(k) is not None:
            bits.append(f"{label}{r[k]}")
    if r.get("license"):
        bits.append(r["license"])
    if r.get("archived"):
        bits.append("已封存")
    if r.get("lead"):
        bits.append(f"(標題) {r.get('url', '')}")
    return " ".join(str(b) for b in bits)


def print_status(st):
    lv = f"{st['level']}，" if st.get("level") else ""
    print(f"帳本：{lv}預算 {st['budget']} 組，已跑 {len(st['groups'])} 組")
    print(f"名字：總共 {st['total']} 個不重複；連續 {st['streak']} 組沒有新名字（要 {STOP_AFTER} 組）")
    if st.get("min_stars") is not None:
        print(f"★{st['min_stars']} 以上的 GitHub repo：連續 {st['notable_streak']} 組沒有新的（要 {STOP_AFTER} 組）"
              + (f"；還有 {len(st['unpriced'])} 個 repo 沒查到星數" if st["unpriced"] else ""))
    if st["subquestions"]:
        print(f"答案：{st['patterns']} 個底層模式；連續 {st['pattern_streak']} 組沒有新模式（要 {ANSWER_STREAK} 組）")
        for i, s in enumerate(st["subquestions"], 1):
            n = st["sources"][s]
            print(f"  子問題 {i}「{s}」：一手來源 {n} 個" + ("" if n >= ANSWER_MIN_SOURCES else f"（要 {ANSWER_MIN_SOURCES} 個）"))
    if st["stop_answer"]:
        print("可以停（答案停法）：每個子問題都有一手來源、模式不再增加。交卷：答案卡在前，附錄用 report 產")
    elif st["stop"]:
        print("可以停（名字停法：飽和）")
    elif st["stop_notable"]:
        print(f"可以停（名字停法：★{st['min_stars']}），報告寫「長尾未飽和」並附上面兩種連續數")
    elif st["budget_reached"]:
        print(f"預算到了（{st['budget']} 組）：交卷並列缺口，不再加組，也不用問使用者要不要繼續。"
              "委派紀錄記 --verdict pass --scope-capped")
    else:
        print(f"還不能停（預算還剩 {st['budget'] - len(st['groups'])} 組）")
    if st["gaps"]:
        print("缺口：" + "；".join(st["gaps"]))
    for i, g in enumerate(st["groups"], 1):
        line = f"第 {i} 組「{g['group']}」：{g['names']} 個名字，新的 {len(g['new'])} 個"
        if g["new_patterns"]:
            line += f"，新模式 {len(g['new_patterns'])} 個"
        if g["missing"]:
            line += f"；沒查的管道：{', '.join(g['missing'])}（這組不算完成）"
        if g["degraded"]:
            line += f"；被限速（degraded，不推進連續數）：{', '.join(g['degraded'])}"
        other = [c for c in g["failed"] if c not in g["degraded"]]
        if other:
            line += f"；查不到：{', '.join(other)}"
        line += "；管道：" + ", ".join(g["channels"])
        print(line)
        if g["new"]:
            print("  新：" + ", ".join(g["new"][:30]) + (" …" if len(g["new"]) > 30 else ""))
        if g.get("new_notable"):
            print(f"  ★{st['min_stars']} 以上的新名字：" + ", ".join(g["new_notable"]))
        if g["new_patterns"]:
            print("  新模式：" + "；".join(g["new_patterns"]))


def report(ledger, min_stars=None, ledger_path=None):
    """報告附錄（Markdown）：題目設定、停在第幾組、管道表、每組關鍵字、哪裡查不到、模式表、缺口。"""
    min_stars = min_stars if min_stars is not None else (ledger.get("min_stars") or 1000)
    st = status(ledger, min_stars)
    at, how = stop_point(ledger, min_stars)
    L = ["## 附錄：調研過程（sweep.py report 產生）", ""]
    if ledger.get("question"):
        L.append(f"- 問題：{ledger['question']}")
    if ledger.get("criteria"):
        L.append(f"- 判斷標準：{ledger['criteria']}")
    L.append(f"- 級別：{ledger.get('level') or '未設（舊帳本）'}；題目類型：{'、'.join(kinds_of(ledger))}；"
             f"預算 {st['budget']} 組；實跑 {len(st['groups'])} 組")
    if at:
        L.append(f"- 停機：第 {at} 組起{how}成立")
    elif st["budget_reached"]:
        L.append(f"- 停機：預算到了（{st['budget']} 組），停法都沒成立，交卷並列缺口")
    else:
        L.append("- 停機：還沒到可以停，也還沒到預算")
    L.append(f"- 名字：{st['total']} 個不重複；連續 {st['streak']} 組沒有新名字；"
             f"★{min_stars} 以上連續 {st['notable_streak']} 組沒有新的"
             + (f"（{len(st['unpriced'])} 個 repo 沒查到星數）" if st["unpriced"] else ""))
    if st["subquestions"]:
        L.append(f"- 答案：{st['patterns']} 個底層模式；連續 {st['pattern_streak']} 組沒有新模式")
    if ledger_path:
        L.append(f"- 原始列：`{Path(ledger_path).with_name(Path(ledger_path).stem + '.raw')}`")
    L += ["", "### 管道", "", "| 管道 | 查過幾組 | 原始筆數 | 記名數 | 查不到（組數） |", "|---|---|---|---|---|"]
    chans = {}
    for g in ledger["groups"]:
        for ch, c in g["channels"].items():
            d = chans.setdefault(ch, {"groups": 0, "hits": 0, "names": 0, "fail": 0})
            d["groups"] += 1
            d["hits"] += c.get("hits", 0)
            d["names"] += len(c["names"])
            d["fail"] += bool(c["errors"] and not c["names"] and not c.get("hits"))
    for ch, d in chans.items():
        L.append(f"| {ch} | {d['groups']} | {d['hits']} | {d['names']} | {d['fail']} |")
    L += ["", "### 每組關鍵字", "", "| # | 關鍵字 | 名字 | 新名字 | 新模式 | 完整 | 限速 | 查不到 |", "|---|---|---|---|---|---|---|---|"]
    for i, g in enumerate(st["groups"], 1):
        other = [c for c in g["failed"] if c not in g["degraded"]]
        L.append(f"| {i} | {g['group']} | {g['names']} | {len(g['new'])} | {len(g['new_patterns'])} | "
                 f"{'是' if g['complete'] else '缺 ' + '、'.join(g['missing'])} | {'、'.join(g['degraded']) or '—'} | "
                 f"{'、'.join(other) or '—'} |")
    errs = [(g["group"], ch, e) for g in ledger["groups"] for ch, c in g["channels"].items() for e in c["errors"]]
    L += ["", "### 哪裡查不到", ""]
    L += [f"- 「{grp}」{ch}：{e}" for grp, ch, e in errs] or ["- 沒有"]
    if st["once_missing"]:
        L.append("- 整次沒查過：" + "、".join(ONCE[k] for k in st["once_missing"]))
    if ledger.get("patterns"):
        L += ["", "### 模式表", "", "| 模式 | 子問題 | 一手來源 | 代表名字 | 記在哪組 |", "|---|---|---|---|---|"]
        for p in ledger["patterns"]:
            L.append(f"| {p['pattern']} | {p['sub']} | {p['source']} | {'、'.join(p.get('names') or []) or '—'} | {p['group']} |")
    if st["subquestions"]:
        L += ["", "### 子問題覆蓋", ""]
        for i, s in enumerate(st["subquestions"], 1):
            L.append(f"{i}. {s}：一手來源 {st['sources'][s]} 個")
    notable = sorted(((k, v.get("stars") or 0) for k, v in (ledger.get("stars") or {}).items()
                      if (v.get("stars") or 0) >= min_stars and k in
                      {key_of(n) for g in ledger["groups"] for c in g["channels"].values() for n in c["names"]}),
                     key=lambda kv: -kv[1])
    if notable:
        L += ["", f"### 記進帳本的 ★{min_stars} 以上 repo（星數取帳本，寫進正文前用 verify 重查）", ""]
        L += [f"- {k} ★{s}" for k, s in notable[:30]]
    L += ["", "### 缺口", ""]
    L += [f"- {x}" for x in st["gaps"]] or ["- 沒有"]
    return "\n".join(L) + "\n"


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="分級調研的輔助")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    i = sub.add_parser("init")
    i.add_argument("ledger")
    i.add_argument("--question", required=True)
    i.add_argument("--criteria")
    i.add_argument("--sub", action="append", default=[], help="子問題，2 到 5 個")
    i.add_argument("--level", default="L1", choices=LEVELS)
    i.add_argument("--size", default="medium", choices=SIZES)
    i.add_argument("--budget", type=int, help="組數預算；不給就照級別與題目大小")
    i.add_argument("--kind", action="append", default=[], choices=KINDS)
    i.add_argument("--min-stars", type=int, default=1000, help="★ 停法的門檻，存進帳本（預設 1000）")
    c = sub.add_parser("channels")
    c.add_argument("keyword")
    c.add_argument("--ledger", help="L0 快查可以不給；給了才記帳本、寫原始列、跨組去重")
    c.add_argument("--topic", action="append", default=[])
    c.add_argument("--with", dest="extra", action="append", default=[], help="這組另外加查的程式管道")
    c.add_argument("--limit", type=int, default=20)
    c.add_argument("--top", type=int, default=TOP_N)
    c.add_argument("--all", action="store_true", help="舊行為：8 個程式管道全查、原始列全部印")
    c.add_argument("--json", action="store_true")
    a = sub.add_parser("add")
    a.add_argument("ledger")
    a.add_argument("--group", required=True)
    a.add_argument("--channel", required=True)
    a.add_argument("--names", nargs="*", default=[])
    a.add_argument("--error", help="這個管道查不到的原因（連不上、要 token、限速…）")
    n = sub.add_parser("note")
    n.add_argument("ledger")
    n.add_argument("--pattern", required=True)
    n.add_argument("--source", required=True)
    n.add_argument("--sub", required=True)
    n.add_argument("--names", nargs="*", default=[])
    n.add_argument("--group")
    r = sub.add_parser("related")
    r.add_argument("repo")
    r.add_argument("--ledger")
    r.add_argument("--group")
    r.add_argument("--forks", type=int, default=10)
    s = sub.add_parser("status")
    s.add_argument("ledger")
    s.add_argument("--json", action="store_true")
    s.add_argument("--min-stars", type=int, help="另外只看 ★N 以上的 GitHub repo 算連續數（缺星數的用 gh 查、存進帳本）")
    p = sub.add_parser("report")
    p.add_argument("ledger")
    p.add_argument("--min-stars", type=int, help="不給就用帳本的設定（預設 1000）")
    p.add_argument("--out")
    v = sub.add_parser("verify")
    v.add_argument("repos", nargs="+")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.cmd == "init":
        ledger = load(args.ledger)
        try:
            warns = init_ledger(ledger, args.question, args.criteria, args.sub, args.level, args.size, args.budget,
                                args.kind, args.min_stars)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        save(args.ledger, ledger)
        print(f"帳本 {args.ledger}：{ledger['level']}，預算 {ledger['budget']} 組，題目類型 {'、'.join(ledger['kinds'])}；"
              f"每組要查：{', '.join(required_channels(ledger))} 加網頁搜尋")
        for i2, s2 in enumerate(ledger["subquestions"], 1):
            print(f"  子問題 {i2}：{s2}")
        for w in warns:
            print("提醒：" + w)
        return 0
    if args.cmd == "channels":
        ledger = load(args.ledger) if args.ledger else {"groups": []}
        try:
            chans = planned_channels(ledger, args.extra, args.all)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        res = run_channels(args.keyword, args.limit, args.topic, only=chans)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
            picked = {ch: (r["rows"], len(r["rows"])) for ch, r in res.items()}
        elif args.all:
            picked = {ch: (r["rows"], len(r["rows"])) for ch, r in res.items()}
        else:
            picked = pick(res, args.keyword, ledger, args.top)
        if args.ledger:
            for ch, out in res.items():
                # 只記查過、回了幾筆；相關的工具名由 agent 判斷後用 add 記，停止條件只算那些
                record(ledger, args.keyword, ch, [], out["error"], hits=len(out["rows"]))
            keep_stars(ledger, res)
            if args.all:
                ledger.setdefault("shown", []).extend(key_of(x["name"]) for rows, _ in picked.values() for x in rows)
            raw = write_raw(args.ledger, args.keyword, res, {key_of(x["name"]) for rows, _ in picked.values() for x in rows})
            save(args.ledger, ledger)
        if args.json:
            return 0
        total = sum(len(r["rows"]) for r in res.values())
        printed = 0
        for ch, out in res.items():
            rows, fresh = picked[ch]
            if out["error"]:
                head = f"## {ch}：查不到（{out['error']}）" + ("　限速：這組算 degraded" if out.get("rate_limited") else "")
            elif args.all:
                head = f"## {ch}：{len(out['rows'])} 筆"
            else:
                head = f"## {ch}：{len(out['rows'])} 筆，帳本沒見過 {fresh} 筆，印前 {len(rows)} 筆"
            print(head + ("　" + "；".join(out["notes"]) if out["notes"] else ""))
            for x in rows:
                print("- " + fmt_row(x))
            printed += len(rows)
            if ch == "awesome" and rows and not args.all:
                print(f"  → 最相關的清單走 related：uv run scripts/sweep.py related {rows[0]['name']}"
                      + (f" --ledger {args.ledger} --group \"{args.keyword}\"" if args.ledger else ""))
        print()
        skipped = [c for c in SCRIPT_CHANNELS if c not in res]
        print(f"原始 {total} 筆，印 {printed} 筆"
              + (f"；全部原始列在 {raw}" if args.ledger else "")
              + (f"；這組沒查：{', '.join(skipped)}（--with 加查、--all 全查）" if skipped else ""))
        print(f"跟題目相關的工具名用 add 記進「{args.keyword}」這組（--channel 寫在哪個管道看到的）；"
              "讀到一手來源裡的底層做法用 note 記。停止條件只算 add 與 note 記的。")
        return 0
    if args.cmd == "add":
        ledger = load(args.ledger)
        record(ledger, args.group, args.channel, args.names, args.error)
        save(args.ledger, ledger)
        print_status(status(ledger, ledger.get("min_stars")))
        return 0
    if args.cmd == "note":
        ledger = load(args.ledger)
        try:
            note(ledger, args.pattern, args.source, args.sub, args.names, args.group)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        save(args.ledger, ledger)
        print_status(status(ledger, ledger.get("min_stars")))
        return 0
    if args.cmd == "related":
        res = related(args.repo, args.forks)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        if args.ledger and args.group:
            ledger = load(args.ledger)
            record(ledger, args.group, "related", [f["name"] for f in res["forks"]] + res["readme_links"],
                   "; ".join(res["errors"]) or None)
            stars, day = ledger.setdefault("stars", {}), dt.date.today().isoformat()
            for f in res["forks"]:
                stars.setdefault(f["name"], {"stars": f["stars"] or 0, "checked": day, "via": "forks"})
            save(args.ledger, ledger)
        return 0
    if args.cmd == "status":
        ledger = load(args.ledger)
        ms = args.min_stars if args.min_stars is not None else ledger.get("min_stars")
        if ms is not None and price(ledger):
            save(args.ledger, ledger)
        st = status(ledger, ms)
        print(json.dumps(st, ensure_ascii=False, indent=1) if args.json else "", end="")
        if not args.json:
            print_status(st)
        return 0
    if args.cmd == "report":
        text = report(load(args.ledger), args.min_stars, args.ledger)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"附錄寫到 {args.out}")
        else:
            print(text, end="")
        return 0
    if args.cmd == "verify":
        for row in verify(args.repos):
            print(json.dumps(row, ensure_ascii=False))
        return 0
    ap.print_help()
    return 1


# ---------- 自我測試（不連網） ----------

def selftest():
    fails = []

    def check(name, ok):
        print(("ok   " if ok else "FAIL ") + name)
        if not ok:
            fails.append(name)

    check("repo_of 抓 owner/repo、去掉 .git", repo_of("https://github.com/tt-a1i/Archify.git") == "tt-a1i/archify")
    check("repo_of 不收 topics、orgs", repo_of("https://github.com/topics/architecture-diagram") is None)
    check("短名對上 repo 不算新", seen_before("archify", {"tt-a1i/archify"}, {"archify"}))
    check("repo 對上先前的短名不算新", seen_before("tt-a1i/archify", {"archify"}, {"archify"}))
    check("不同名字算新", not seen_before("codeflow", {"tt-a1i/archify"}, {"archify"}))
    check("topic 拿掉通用字", topics_of("architecture diagram agent skill") == ["architecture-diagram-agent-skill",
                                                                                "architecture-diagram"])
    check("topic 加相鄰兩個字（跳過虛詞）、最多 5 個",
          topics_of("agent skill architecture diagram from codebase")
          == ["agent-skill-architecture-diagram-from-codebase", "architecture-diagram-codebase",
              "architecture-diagram", "diagram-codebase"])
    check("topic 不產生隔著通用字的相鄰詞（manager-tagging）",
          topics_of("bookmark manager ai tagging") == ["bookmark-manager-ai-tagging", "bookmark-manager-tagging",
                                                       "bookmark-manager"])
    check("topic 不產生只剩通用字的相鄰詞（open-source）",
          "open-source" not in topics_of("open source workflow framework")
          and "source-workflow" in topics_of("open source workflow framework"))
    seen_args = []
    ch_github_keyword("codebase diagram generator", 5, lambda a: seen_args.append(a) or [])
    check("GitHub 關鍵字拆成字送（不是整句）", seen_args[0][2:5] == ["codebase", "diagram", "generator"])
    check("中文關鍵字沒有 topic", topics_of("架構圖 工具") == [])

    # ---- 名字帳本（核心管道＋網頁；general 題目） ----
    led = {"groups": []}

    def group(name, names, skip=(), web="web-en", ledger=None, extra=()):
        ledger = led if ledger is None else ledger
        for ch in (*required_channels(ledger), web, *extra):
            if ch not in skip:
                record(ledger, name, ch, names if ch == web else [])

    group("g1", ["tt-a1i/archify", "codeflow"], extra=("hn",))
    group("g2", ["Archify"], web="web-zh", extra=("hn",))   # 短名重複
    group("g3", [])
    st = status(led)
    check("兩組沒有新名字：還不能停", not st["stop"] and st["streak"] == 2)
    group("g4", ["codeflow"], skip=("exa",))   # 少查一個核心管道：不算完成、連續數歸零
    st = status(led)
    check("少查核心管道的組不算、連續數歸零", st["streak"] == 0 and st["groups"][-1]["missing"] == ["exa"])
    record(led, "g4", "exa", [], "URLError: 連不上")
    st = status(led)
    check("查不到（非限速）也算查過，列在 failed", st["groups"][-1]["failed"] == ["exa"] and st["streak"] == 3)
    check("總數不重複", st["total"] == 2)
    check("連續 3 組但 related 沒查過：還不能停", not st["stop"] and st["once_missing"] == ["related"])
    record(led, "g4", "related", ["someone/codeflow"])   # 短名跟先前的 codeflow 一樣
    check("general 題目不必查 Product Hunt；整次的管道都查過才可以停", status(led)["stop"])
    record(led, "g4", "related", ["x/brand-new"])
    check("related 帶出新名字，連續數歸零", status(led)["streak"] == 0)

    # ---- 管道分級 ----
    gen = {"groups": []}
    check("general：核心 3 管道＋前 3 組 HN＋整次 1 次 awesome",
          planned_channels(gen) == ["github-topic", "github-keyword", "awesome", "hn", "exa"])
    group("p1", [], ledger=gen, extra=("hn", "awesome"))
    group("p2", [], ledger=gen, extra=("hn",))
    group("p3", [], ledger=gen, extra=("hn",))
    check("HN 查滿 3 組、awesome 查過 1 次就不再查", planned_channels(gen) == ["github-topic", "github-keyword", "exa"])
    check("--with 可以加查；--all 回到 8 個全查",
          "npm" in planned_channels(gen, ["npm"]) and planned_channels(gen, everything=True) == list(SCRIPT_CHANNELS))
    sk = {"groups": [], "kinds": ["skill", "mcp"]}
    check("skill／mcp 題目才查 skills.sh 與 MCP Registry",
          required_channels(sk) == ["github-topic", "github-keyword", "exa", "skills-sh", "mcp-registry"]
          and "npm" not in planned_channels(sk))
    check("cli 題目查 npm", "npm" in required_channels({"kinds": ["cli"]}))
    record(sk, "s1", "web-en", [])
    for ch in CORE_CHANNELS:
        record(sk, "s1", ch, [])
    check("skill 題目少查 skills.sh：這組不算完成", status(sk)["groups"][0]["missing"] == ["skills-sh", "mcp-registry"])
    prod = {"groups": [], "kinds": ["product"]}
    group("q1", [], ledger=prod, extra=("hn", "web-zh", "related"))
    group("q2", [], ledger=prod, extra=("hn",))
    check("product 題目整次要查 Product Hunt", status(prod)["once_missing"] == ["producthunt"])
    check("HN 不到 2 組不能停", once_missing_of({"groups": [{"group": "x", "channels": {"hn": {}}}]})[-1] == "hn")

    # ---- 限速降級 ----
    dg = {"groups": []}
    for nm in ("d1", "d2"):
        group(nm, ["x/a"] if nm == "d1" else [], ledger=dg, extra=("hn", "web-zh", "related"))
    check("沒限速時：第 2 組推進連續數", status(dg)["streak"] == 1)
    group("d3", [], ledger=dg, skip=("github-topic",))
    record(dg, "d3", "github-topic", [], "RuntimeError: HTTP 403: API rate limit exceeded for user")
    st = status(dg)
    check("限速的組標 degraded、不推進連續數（也不歸零）",
          st["groups"][-1]["degraded"] == ["github-topic"] and st["streak"] == 1
          and dg["groups"][-1]["channels"]["github-topic"]["rate_limited"])
    group("d4", ["y/new"], ledger=dg, skip=("exa",))
    record(dg, "d4", "exa", [], "RuntimeError: Exa 回錯誤：{'code': -32000, 'message': 'rateLimit exceeded'}")
    check("degraded 的組有新名字照樣歸零", status(dg)["streak"] == 0 and status(dg)["groups"][-1]["degraded"] == ["exa"])
    check("舊帳本沒有 rate_limited 旗標，看錯誤原文也認得限速",
          status({"groups": [{"group": "o", "channels": {"exa": {"names": [], "errors": ["HTTP Error 429: Too Many Requests"]}}}]})
          ["groups"][0]["degraded"] == ["exa"])

    # ---- 答案帳本與雙帳本停法 ----
    ans = load(Path(tempfile.gettempdir()) / "omnikit-sweep-selftest-not-exist.json")
    ws = init_ledger(ans, "深度研究的停機條件", "要有一手來源", ["停機條件", "預算設計"], "L1", "small")
    check("init：L1 small 預算 6 組、保留題目與子問題",
          ans["budget"] == 6 and ans["subquestions"] == ["停機條件", "預算設計"] and not ws
          and ans["min_stars"] == 1000)
    check("init：L0 預算 3、L2 每人 6、L1 large 12",
          init_ledger({"groups": []}, "q", level="L0") == [] and BUDGETS["L0"]["medium"] == 3
          and BUDGETS["L2"]["large"] == 6 and BUDGETS["L1"]["large"] == 12)
    check("init：L1 沒子問題要提醒", init_ledger({"groups": []}, "q") != [])
    try:
        note(ans, "固定迭代上限", "https://github.com/a/b/blob/main/x.py#L10", "1")
        check("還沒有任何一組就 note 要報錯", False)
    except ValueError:
        check("還沒有任何一組就 note 要報錯", True)
    group("a1", ["a/b"], ledger=ans, extra=("hn", "web-zh", "related"))
    note(ans, "固定迭代上限", "https://github.com/a/b/blob/main/x.py#L10", "1", ["a/b"])
    note(ans, "breadth×depth 遞迴", "https://github.com/c/d/blob/main/y.ts#L102", "預算設計", ["c/d"])
    try:
        note(ans, "x", "y", "不存在的子問題")
        check("子問題不在帳本要報錯", False)
    except ValueError:
        check("子問題不在帳本要報錯", True)
    group("a2", ["e/f"], ledger=ans, extra=("hn",))
    note(ans, "固定迭代上限", "https://docs.example.com/limits", "1")       # 同模式，第 2 個來源
    note(ans, "breadth×depth 遞迴", "https://arxiv.org/abs/1234", "2")
    st = status(ans)
    check("每個子問題 2 個來源、但連續 1 組沒新模式：還不能停",
          st["sources"] == {"停機條件": 2, "預算設計": 2} and st["pattern_streak"] == 1 and not st["stop_answer"])
    group("a3", ["g/h"], ledger=ans)
    st = status(ans)
    check("答案停法：連續 2 組沒新模式就可以停（名字還在增加也行）",
          st["stop_answer"] and st["can_stop"] and not st["stop"] and st["streak"] == 0)
    note(ans, "回填到第 1 組的新模式", "https://example.org/a", "1", group="a1")
    check("模式首見依組別順序算（回填第 1 組不打斷連續數）", status(ans)["stop_answer"])
    note(ans, "第 3 組的新模式", "https://example.org/b", "2", group="a3")
    check("最新一組有新模式：連續數歸零", status(ans)["pattern_streak"] == 0 and not status(ans)["stop_answer"])
    check("stop_point：第 3 組起答案停法成立（重放前綴）",
          stop_point(dict(ans, patterns=ans["patterns"][:4]))[0] == 3)

    # ---- 預算 ----
    led5 = {"groups": [], "budget": 6}
    for i in range(6):
        group(f"b{i}", [f"x/n{i}"], ledger=led5, extra=("hn", "web-zh", "related") if i == 0 else ("hn",))
    st5 = status(led5)
    check("到預算還沒停：budget_reached，缺口列出", st5["budget_reached"] and st5["over_budget"] and st5["budget"] == 6)
    old = {"groups": [{"group": f"o{i}", "channels": {}} for i in range(MAX_GROUPS)]}
    check(f"舊帳本沒寫預算：沿用 {MAX_GROUPS} 組", status(old)["budget"] == MAX_GROUPS and status(old)["budget_reached"])
    led5["stars"] = {f"x/n{i}": {"stars": 0} for i in range(6)}
    group("b6", [], ledger=led5)
    group("b7", [], ledger=led5)
    st5 = status(led5, 1000)
    check("★ 門檻已經可以停就不算 budget_reached", st5["stop_notable"] and not st5["budget_reached"])

    # 有分量的名字：只算 ★門檻以上、而且查過星數的 repo
    led4 = {"groups": [], "stars": {"big/one": {"stars": 5000}, "small/a": {"stars": 3}, "small/b": {"stars": 10},
                                    "small/c": {"stars": 1}}}

    def group4(name, names):
        for ch in (*SCRIPT_CHANNELS, "web-en", "web-zh", "producthunt", "related"):
            record(led4, name, ch, names if ch == "web-en" else [])

    group4("n1", ["big/one", "small/a"])
    group4("n2", ["small/b"])
    group4("n3", ["small/c", "某個產品"])
    st4 = status(led4, 1000)
    check("長尾一直有新名字：全部名字還不能停", not st4["stop"] and st4["streak"] == 0)
    check("★1000 以上連續 2 組沒有新的：還不能停", not st4["stop_notable"] and st4["notable_streak"] == 2)
    group4("n4", ["small/d"])
    st4 = status(led4, 1000)
    check("有 repo 沒查過星數：不能用 ★ 門檻停", not st4["stop_notable"] and st4["unpriced"] == ["small/d"])
    led4["stars"]["small/d"] = {"stars": 0}
    st4 = status(led4, 1000)
    check("★1000 以上連續 3 組沒有新的：可以停", st4["stop_notable"] and st4["groups"][0]["new_notable"] == ["big/one"])
    check("照 ★ 停法停：缺口寫「長尾未飽和」", any("長尾未飽和" in g for g in st4["gaps"]))
    check("沒給門檻就不算 ★", status(led4)["stop_notable"] is False and status(led4)["groups"][0]["new_notable"] == [])
    led6 = {"groups": [{"group": "g", "channels": {"web-en": {"names": ["X/Y", "tool"], "errors": []}}}]}
    n_priced = price(led6, gh=lambda a: {"full_name": "X/Y", "stargazers_count": 42}, today=dt.date(2026, 11, 18))
    check("price 只查還沒查過的 repo（產品名不查）、存在帳本的名字下",
          n_priced == 1 and led6["stars"]["x/y"]["stars"] == 42 and price(led6, gh=None) == 0)
    led2 = {"groups": []}
    for ch in SCRIPT_CHANNELS:
        record(led2, "only-script", ch, [])
    check("一組沒做任何網頁搜尋不算完成", status(led2)["groups"][0]["missing"] == ["web-zh 或 web-en"])
    led3 = {"groups": []}
    record(led3, "k", "npm", [], None, hits=20)          # 程式管道只記筆數，雜訊不算名字
    record(led3, "k", "npm", ["x/real-tool"])            # agent 判斷相關的才記名字
    record(led3, "k", "hn", [], "URLError", hits=0)
    st3 = status(led3)["groups"][0]
    check("原始筆數不算名字、只算 add 的", st3["names"] == 1 and led3["groups"][0]["channels"]["npm"]["hits"] == 20)
    check("有錯誤又 0 筆才算查不到", st3["failed"] == ["hn"])

    def fake_gh(args):
        if args[:2] == ["search", "repos"]:
            if "--topic" in args:
                return [{"fullName": "tt-a1i/archify", "stargazersCount": 96600, "license": {"key": "apache-2.0"}}]
            return [{"fullName": "Owner/Other", "stargazersCount": 5}]
        if args[0] == "api" and args[1].endswith("/forks?sort=stargazers&per_page=10"):
            return [{"full_name": "a/fork1", "stargazers_count": 3}, {"full_name": "b/fork0", "stargazers_count": 0}]
        if args[0] == "api" and args[1].endswith("/readme"):
            body = "見 https://github.com/Cocoon-AI/architecture-diagram-generator 與 github.com/topics/x 和 github.com/tt-a1i/archify"
            return {"content": base64.b64encode(body.encode()).decode()}
        if args[0] == "api":
            return {"full_name": "tt-a1i/archify", "stargazers_count": 96600, "license": {"spdx_id": "Apache-2.0"},
                    "archived": False, "pushed_at": "2026-11-15T00:00:00Z"}
        raise RuntimeError("unexpected")

    def fake_fetch(url):
        if url.startswith(HN):
            return {"hits": [{"title": "Show HN: Archify", "url": "https://github.com/tt-a1i/archify", "points": 900},
                             {"title": "Diagrams for codebases", "url": "https://blog.example.com/x", "points": 10}]}
        if url.startswith(NPM):
            return {"objects": [{"package": {"name": "repo-viz", "links": {"repository": "git+https://github.com/x/repo-viz.git"}}}]}
        if url.startswith(REGISTRY):
            raise urllib.error.URLError("連不上")
        if url.startswith(SKILLS):
            return {"skills": [{"source": "Konraddzbik/architecture-diagram-skill", "skillId": "arch", "installs": 12},
                               {"source": "https://evil.example", "skillId": "x"}]}
        raise ValueError(url)

    exa_calls = []

    def fake_exa(payload, session=None):
        exa_calls.append((payload.get("method"), session))
        if payload.get("method") == "initialize":
            return {"result": {}}, "sid-1"
        if payload.get("method") == "tools/call":
            text = ("Title: GitDiagram - Visualize Any GitHub Repository\nURL: https://gitdiagram.com/\n"
                    "Text: 內文引用別頁\nURL: https://example.com/quoted\n\n"
                    "Title: konraddzbik/architecture-diagram-skill\nURL: https://github.com/konraddzbik/architecture-diagram-skill\n")
            return {"result": {"content": [{"type": "text", "text": text}]}}, session
        return None, session

    global SKILLS_GAP
    gap, SKILLS_GAP = SKILLS_GAP, 0
    try:
        res = run_channels("architecture diagram", 5, gh=fake_gh, fetch=fake_fetch, exa=fake_exa)
        part = run_channels("architecture diagram", 5, gh=fake_gh, fetch=fake_fetch, exa=fake_exa,
                            only=["github-topic", "exa"])
    finally:
        SKILLS_GAP = gap
    check("八個程式管道都有結果或錯誤，順序固定", list(res) == list(SCRIPT_CHANNELS))
    check("only 只查指定的管道", list(part) == ["github-topic", "exa"])
    check("Exa：先 initialize 再帶 session 呼叫、名字取 repo 或標題",
          [r["name"] for r in res["exa"]["rows"]] == ["GitDiagram - Visualize Any GitHub Repository",
                                                      "konraddzbik/architecture-diagram-skill"]
          and exa_calls[-1] == ("tools/call", "sid-1"))
    check("Exa：內文夾帶的 URL 行不讓標題配錯網址",
          [r["url"] for r in res["exa"]["rows"]] == ["https://gitdiagram.com/",
                                                     "https://github.com/konraddzbik/architecture-diagram-skill"])
    try:
        ch_exa("x", 5, post=lambda p, s=None: ({"error": {"message": "rate limited"}}, "s"))
        check("Exa 回錯誤要丟例外（記成查不到）", False)
    except RuntimeError:
        check("Exa 回錯誤要丟例外（記成查不到）", True)
    check("topic 搜尋找得到 Archify", res["github-topic"]["rows"][0]["name"] == "tt-a1i/archify")
    check("Registry 連不上記成錯誤（不是限速）", res["mcp-registry"]["error"] and not res["mcp-registry"]["rows"]
          and not res["mcp-registry"]["rate_limited"])
    check("HN：github 網址取 repo、其他標成線索",
          res["hn"]["rows"][0]["name"] == "tt-a1i/archify" and res["hn"]["rows"][1]["lead"])
    check("npm 用 repository 連結", res["npm"]["rows"][0]["name"] == "x/repo-viz")
    check("skills.sh 只收 owner/repo 來源", [r["name"] for r in res["skills-sh"]["rows"]]
          == ["konraddzbik/architecture-diagram-skill"])
    # 限速退避重試 1 次
    calls, slept = [], []

    def flaky_gh(args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("HTTP 403: API rate limit exceeded for user ID 1")
        return [{"fullName": "a/b", "stargazersCount": 1}]

    r1 = run_channels("x y", 5, gh=flaky_gh, only=["github-keyword"], sleep=slept.append, retry_wait=0.5)
    check("限速自動退避重試 1 次成功", r1["github-keyword"]["error"] is None and slept == [0.5] and len(calls) == 2)
    r2 = run_channels("x y", 5, gh=lambda a: (_ for _ in ()).throw(RuntimeError("HTTP 403: API rate limit exceeded")),
                      only=["github-keyword"], sleep=slept.append, retry_wait=0)
    check("重試 1 次仍限速：標 rate_limited、只重試 1 次",
          r2["github-keyword"]["rate_limited"] and "重試 1 次仍被限速" in r2["github-keyword"]["error"] and len(slept) == 2)
    r3 = run_channels("x y", 5, gh=lambda a: (_ for _ in ()).throw(RuntimeError("HTTP 404")), only=["github-keyword"],
                      sleep=slept.append, retry_wait=0)
    check("不是限速的錯誤不重試", not r3["github-keyword"]["rate_limited"] and len(slept) == 2)

    # 輸出過濾：只印帳本沒見過的、每管道前 N 列，搜尋星數存進帳本
    flt = {"groups": [], "shown": []}
    record(flt, "old", "web-en", ["tt-a1i/archify"])
    many = {"github-keyword": {"rows": [{"name": f"o/r{i}", "stars": i * 10, "desc": "architecture diagram" if i % 2 else ""}
                                       for i in range(12)] + [{"name": "tt-a1i/archify", "stars": 96600}],
                               "notes": [], "error": None},
            "github-topic": {"rows": [{"name": "o/r11", "stars": 110}, {"name": "o/zz", "stars": 1}], "notes": [], "error": None},
            "awesome": {"rows": [{"name": "x/awesome-a", "stars": 5, "desc": "awesome architecture"},
                                 {"name": "x/awesome-b", "stars": 900}], "notes": [], "error": None}}
    got = pick(many, "architecture diagram", flt, top=5)
    kw = [x["name"] for x in got["github-keyword"][0]]
    check("過濾：帳本記過的不印、每管道最多 5 列、相關度高的先印",
          len(kw) == 5 and "tt-a1i/archify" not in kw and kw[0] == "o/r11" and got["github-keyword"][1] == 12)
    check("過濾：同一次前面管道印過的不重印", [x["name"] for x in got["github-topic"][0]] == ["o/zz"])
    check("過濾：awesome 只挑 1 份", len(got["awesome"][0]) == 1)
    again = pick(many, "architecture diagram", flt, top=5)
    check("過濾：印過的記進 shown，下一組不再重印",
          not {x["name"] for x in again["github-keyword"][0]} & set(kw) and len(flt["shown"]) == 7 + 6)
    n_kept = keep_stars(flt, many, today=dt.date(2026, 11, 30))
    check("搜尋結果的星數存進帳本（price 不重查）",
          n_kept == 16 and flt["stars"]["o/r11"]["stars"] == 110 and flt["stars"]["o/r11"]["via"] == "search")

    rel = related("tt-a1i/archify", 10, gh=fake_gh)
    check("related：0 星的 fork 不列、README 連結去掉自己與 topics",
          [f["name"] for f in rel["forks"]] == ["a/fork1"]
          and rel["readme_links"] == ["cocoon-ai/architecture-diagram-generator"])
    v = verify(["https://github.com/tt-a1i/archify"], gh=fake_gh, today=dt.date(2026, 11, 16))[0]
    check("verify 附日期與 SPDX 授權", v["license"] == "Apache-2.0" and v["checked"] == "2026-11-16" and v["stars"] == 96600)

    # report 產出
    rep = report(dict(ans, patterns=ans["patterns"][:5]), 1000, "C:/tmp/topic-ledger.json")
    check("report：題目、停在第幾組、管道表、每組關鍵字、模式表、子問題覆蓋",
          all(s in rep for s in ("問題：深度研究的停機條件", "停機：第 3 組起答案停法成立", "### 管道", "### 每組關鍵字",
                                 "### 哪裡查不到", "### 模式表", "breadth×depth 遞迴", "### 子問題覆蓋", "topic-ledger.raw")))
    rep5 = report(dict(led5, stars={}), 1000)
    check("report：預算到了寫明交卷", "預算到了" in report({"groups": led5["groups"][:6], "budget": 6}, 1000)
          and "### 缺口" in rep5)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sub" / "ledger.json"
        ledger = load(path)
        record(ledger, "中文 關鍵字", "web-zh", ["工具甲"])
        save(path, ledger)
        check("帳本存取（中文）", load(path)["groups"][0]["channels"]["web-zh"]["names"] == ["工具甲"])
        rp = write_raw(path, "a/b: c?", {"exa": {"rows": [{"name": "x/y"}], "error": None},
                                         "hn": {"rows": [], "error": "URLError"}}, {"x/y"})
        lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines()]
        check("原始列寫到 <帳本名>.raw/<組>.jsonl（檔名去掉不合法字元）",
              rp.parent.name == "ledger.raw" and rp.name == "a_b_c.jsonl"
              and lines[0]["shown"] is True and lines[1]["error"] == "URLError")

    print(f"\n{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
