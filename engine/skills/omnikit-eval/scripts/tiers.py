# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""待評草稿三層處理（2026-12-08 定案 Q7）：腳本先篩、外部佐證不混進推薦、只自測三個缺口用途。全程不呼叫模型。

第一層：腳本先篩。只用卡片、GitHub 快照（fetch 一次 GraphQL 批次查詢）與漏斗裡既有的結果。命中任一條就篩掉、留在 lab 不再評：
  archived 已封存｜repo_missing 查不到｜no_license 沒有授權｜stale 超過 365 天沒 push｜maintainer_fail 維護者確認淘汰
  ｜prior_layer1_reject 第 1 層既有結果是 reject（沿用，不重跑模型）｜duplicate_of_decided 跟公開名冊的定案卡同網址
  ｜no_slot 沒有用途｜frozen_slot_only 所有用途都凍結
  另外只標旗標、不篩：stale_soft、young、low_adoption、license_other、not_github、no_snapshot、same_repo_as_draft
  （同一個合集 repo 常有好幾張不同 plugin 的卡，所以跟草稿同網址只標不篩）。
第二層：通過第一層、但不屬於缺口用途的卡，一律標「外部佐證、未自測」：手上只有別人的結論（星數、README、issue、
  第 1 層摘要、外部證據卡），不進任何推薦。
第三層：通過第一層、而且屬於缺口用途（static-guardrails 靜態護欄、code-understanding 程式碼理解、memory 記憶）的卡，
  依優先序列成待自測清單。這支腳本只產出清單，不跑自測。

卡片與漏斗預設讀 omnikit-lab（環境變數 OMNIKIT_LAB；沒設就讀 repo 的 data/，公開名冊沒有 pending 卡會是 0 張）。
輸出寫到 <漏斗>/tiers/：tiers.json（逐張結果）、tiers.md（給人看）、self-test-todo.md（待自測清單）。

用法：
  uv run scripts/tiers.py fetch [--cards DIR] [--funnel DIR]     查 GitHub 寫快照 tiers/github-<日期>.json（不呼叫模型）
  uv run scripts/tiers.py run [--cards DIR] [--funnel DIR] [--snapshot 檔] [--today YYYY-MM-DD]
  uv run scripts/tiers.py --selftest
"""
import argparse
import json
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

# 同目錄的模組：在 repo 根目錄跑 ruff 算第三方、在這個目錄跑算本專案，跟下一段分開兩邊都排得對；
# _omnikit 要先 import（它把 engine/scripts 加進 sys.path，validate 才找得到）
import _github
import _omnikit
import batch0
import layer0

# isort: split
import validate
import yaml

GAP_SLOTS = {"static-guardrails": "靜態護欄", "code-understanding": "程式碼理解", "memory": "記憶"}
LABEL_EXTERNAL = "外部佐證、未自測"
LABEL_SELF_TEST = "待自測"
LABEL_TESTED = "已有自測紀錄、待拍板"
# 只做第 0、1 層書面重評、沒有實際跑過的報告：卡片引用它不算「已有自測紀錄」（新增這類報告時加進來）
DESK_REPORTS = {"2026-11-18-tool-reeval": "第 0、1 層重評，沒跑第 2 層（報告開頭的「做法」）"}
EVAL_REF = re.compile(r"(20\d\d-\d\d-\d\d-[A-Za-z0-9._-]+?)\.md")
STALE_DAYS = 365
STALE_SOFT_DAYS = 180
YOUNG_DAYS = 30
LOW_STARS = 100
BATCH = 40  # 一次 GraphQL 查幾個 repo

SCREEN = {
    "archived": "repo 已封存",
    "repo_missing": "GitHub 查不到這個 repo（刪除、改名或轉私有）",
    "no_license": "GitHub 上沒有授權",
    "stale": f"超過 {STALE_DAYS} 天沒有 push",
    "maintainer_fail": "維護者確認淘汰（data/funnel/decisions.yaml）",
    "prior_layer1_reject": "第 1 層既有結果是 reject（沿用，不重跑模型）",
    "duplicate_of_decided": "網址或 id 跟公開名冊的定案卡相同（同 id 以公開名冊為準）",
    "no_slot": "沒有對應的槽位（用途）",
    "frozen_slot_only": "所有槽位都已凍結（focus: frozen）",
}
FLAGS = {
    "stale_soft": f"{STALE_SOFT_DAYS} 到 {STALE_DAYS} 天沒有 push",
    "young": f"建立不到 {YOUNG_DAYS} 天",
    "low_adoption": f"星數少於 {LOW_STARS}",
    "license_other": "授權是 GitHub 認不出的「其他」，要人工看",
    "not_github": "不在 GitHub，腳本查不了健康度",
    "no_snapshot": "快照裡沒有這個 repo（先跑 fetch）",
    "same_repo_as_draft": "網址跟一張較早加入的草稿相同（多半是同一個合集 repo 裡的不同 plugin，只標不篩）",
    "self_tested_before": "卡片引用了 OmniKit 自己的評測報告（data/evals），已經測過、待拍板，不是「未自測」",
}
LAYER1_RANK = {"deep_eval": 0, None: 1, "keep_pending": 2}


def norm_url(url):
    """比對重複用：小寫、去掉結尾斜線與 .git、http 換成 https。不是字串就當沒有網址。"""
    u = (url if isinstance(url, str) else "").strip().lower().replace("http://", "https://").rstrip("/")
    return u.removesuffix(".git")


def str_list(value):
    """手寫卡的清單欄位（slots、sources）：單一字串當一個元素（不逐字元拆）；不是 list 就當沒有；只留非空字串。"""
    if isinstance(value, str):
        value = [value]
    return [s for s in value if isinstance(s, str) and s] if isinstance(value, list) else []


slot_list = str_list


def star_count(gh):
    """快照的星數：只認真正的整數（bool 是 int 的子類別，True／False 不算星數）；其他當未知回 None。"""
    stars = (gh or {}).get("stars") if isinstance(gh, dict) else None
    return stars if isinstance(stars, int) and not isinstance(stars, bool) else None


def _str_or_none(value):
    return value if isinstance(value, str) else None


def _warn(path, e):
    sys.stderr.write(f"略過（讀不懂）：{path}：{(str(e).splitlines() or [type(e).__name__])[0][:160]}\n")


def _read(path, loader):
    """讀一個 JSON／YAML 檔；壞檔印到 stderr 回 None，不讓單一檔案拖垮整批。"""
    try:
        return loader(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as e:  # json.JSONDecodeError 是 ValueError
        _warn(path, e)
        return None


def load_cards(tools_dir):
    cards = {}
    for path in sorted(Path(tools_dir).glob("*.yaml")):
        doc = _read(path, yaml.safe_load)
        if not isinstance(doc, dict) or doc.get("status") != "pending":
            continue
        tid = doc.get("id") if isinstance(doc.get("id"), str) and doc.get("id") else path.stem
        url = doc.get("url")
        cards[tid] = {**doc, "id": tid, "slots": str_list(doc.get("slots")), "sources": str_list(doc.get("sources")),
                      "url": url if isinstance(url, str) else None}
    return cards


def _dicts(items):
    return [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []


def load_funnel(funnel):
    """第 1 層結果、外部證據卡、維護者決定。壞檔、缺欄或型別不對的節點略過（印到 stderr），不整支停。"""
    funnel = Path(funnel)
    layer1 = {}
    for p in sorted((funnel / "layer1").glob("*.json")):
        d = _read(p, json.loads)
        if not isinstance(d, dict):
            continue
        tid = d.get("tool_id") if isinstance(d.get("tool_id"), str) and d.get("tool_id") else p.stem
        summary = d.get("summary")
        layer1[tid] = {"recommendation": _str_or_none(d.get("recommendation")), "summary": (_str_or_none(summary) or "")[:160]}
    evidence = {}
    for p in sorted((funnel / "evidence").glob("*.yaml")):
        d = _read(p, yaml.safe_load)
        if not isinstance(d, dict):
            continue
        items = _dicts(d.get("cards"))
        tool = d.get("tool") if isinstance(d.get("tool"), str) and d.get("tool") else p.stem
        evidence[tool] = {
            "cards": len(items),
            "plus": sum(1 for c in items if c.get("direction") == "+"),
            "minus": sum(1 for c in items if c.get("direction") == "-"),
        }
    dpath = funnel / "decisions.yaml"
    doc = _read(dpath, yaml.safe_load) if dpath.exists() else None
    tools = doc.get("tools") if isinstance(doc, dict) else None
    # 只收 fail 是 batch0 認得的淘汰理由（malicious／high_risk／incompatible），跟 batch0.assess 同一套
    decisions = {tid: d for tid, d in tools.items()
                 if isinstance(d, dict) and _str_or_none(d.get("fail")) in batch0.DECISION_FAILS} if isinstance(tools, dict) else {}
    return layer1, evidence, decisions


def latest_snapshot(funnel):
    snaps = sorted((Path(funnel) / "tiers").glob("github-*.json"))
    return snaps[-1] if snaps else None


QUERY_FIELDS = ("nameWithOwner isArchived isFork pushedAt createdAt stargazerCount "
                "licenseInfo { spdxId } description")


def fetch_snapshot(cards, client, today):
    """查每張卡的 GitHub repo（GraphQL 一次 BATCH 個）；查不到的記 None。回傳快照 dict。"""
    repos = sorted({r for c in cards.values() if (r := layer0.parse_repo(c.get("url") or ""))}, key=str.lower)
    out = {}
    for i in range(0, len(repos), BATCH):
        chunk = repos[i:i + BATCH]
        parts = []
        for j, repo in enumerate(chunk):
            owner, name = repo.split("/", 1)
            parts.append(f'r{j}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {QUERY_FIELDS} }}')
        data = client.graphql("query { " + " ".join(parts) + " }")
        for j, repo in enumerate(chunk):
            node = data.get(f"r{j}")
            out[repo.lower()] = None if node is None else {
                "repo": node["nameWithOwner"],
                "archived": node["isArchived"],
                "fork": node["isFork"],
                "pushed": (node.get("pushedAt") or "")[:10] or None,
                "created": (node.get("createdAt") or "")[:10] or None,
                "stars": node["stargazerCount"],
                "license": (node.get("licenseInfo") or {}).get("spdxId"),
                "description": (node.get("description") or "")[:160],
            }
    return {"generated": today.isoformat(), "source": "GitHub GraphQL", "repos": out}


def _days(since, today):
    """since 是日期或完整 ISO 時間戳（只看前 10 碼）；空的或解析不了回 None。"""
    if not isinstance(since, str) or not since:
        return None
    try:
        return (today - date.fromisoformat(since[:10])).days
    except ValueError:
        return None


def classify(cards, public_tools, slots, snapshot, layer1, evidence, decisions, today):
    """純函式：回傳 {"tools": [...], "summary": {...}}。slots 是 {槽位 id: 槽位}（名冊的 slots）。"""
    repos = (snapshot or {}).get("repos") if isinstance(snapshot, dict) else None
    repos = repos if isinstance(repos, dict) else {}
    decided = {tid for tid, t in public_tools.items() if t.get("status") != "pending"}
    decided_urls = {norm_url(t.get("url")): tid for tid, t in public_tools.items()
                    if tid in decided and norm_url(t.get("url"))}
    first_by_url = {}
    for tid in sorted(cards, key=lambda t: (str(cards[t].get("added") or ""), t)):
        if tid in decided:
            continue
        u = norm_url(cards[tid].get("url"))
        if u:
            first_by_url.setdefault(u, tid)
    rows = []
    for tid in sorted(cards):
        c = cards[tid]
        screen, flags = [], []
        url = c.get("url") if isinstance(c.get("url"), str) else ""
        repo = layer0.parse_repo(url)
        gh = repos.get(repo.lower()) if repo else None
        if gh is not None and not isinstance(gh, dict):
            gh = None
            flags.append("no_snapshot")  # 快照這筆格式不對：當成沒查到，不當成 repo 不存在
        elif not repo:
            flags.append("not_github")
        elif repo.lower() not in repos:
            flags.append("no_snapshot")
        elif gh is None:
            screen.append("repo_missing")
        if gh:
            if gh.get("archived"):
                screen.append("archived")
            if not gh.get("license"):
                screen.append("no_license")
            elif gh["license"] == "NOASSERTION":
                flags.append("license_other")
            idle = _days(gh.get("pushed"), today)
            if idle is not None and idle > STALE_DAYS:
                screen.append("stale")
            elif idle is not None and idle > STALE_SOFT_DAYS:
                flags.append("stale_soft")
            age = _days(gh.get("created"), today)
            if age is not None and age < YOUNG_DAYS:
                flags.append("young")
            stars = star_count(gh)
            if stars is not None and stars < LOW_STARS:
                flags.append("low_adoption")
        if tid in decisions:
            screen.append("maintainer_fail")
        l1 = layer1.get(tid) or {}
        rec = _str_or_none(l1.get("recommendation"))
        if rec == "reject":
            screen.append("prior_layer1_reject")
        u = norm_url(url)
        dup_of = None
        if tid in decided:  # 同 id 已在公開名冊定案（lab 草稿還沒刪）：以公開名冊為準，同 _omnikit.roster()
            screen.append("duplicate_of_decided")
            dup_of = tid
        elif u and u in decided_urls:
            screen.append("duplicate_of_decided")
            dup_of = decided_urls[u]
        elif u and first_by_url.get(u) != tid:
            flags.append("same_repo_as_draft")
            dup_of = first_by_url[u]
        card_slots = slot_list(c.get("slots"))
        own = [s for s in card_slots if s in slots]
        active = [s for s in own if slots[s].get("focus") != "frozen"]
        if not own:
            screen.append("no_slot")
        elif not active:
            screen.append("frozen_slot_only")
        gaps = [s for s in active if s in GAP_SLOTS]
        text = " ".join(str(c.get(k) or "") for k in ("notes", "reason")) + " " + " ".join(str_list(c.get("sources")))
        tested = sorted({m.group(1) for m in EVAL_REF.finditer(text)} - set(DESK_REPORTS))
        if tested:
            flags.append("self_tested_before")
        if screen:
            tier, label = 1, "第一層篩掉"
        elif gaps:
            tier, label = 3, LABEL_SELF_TEST
        else:
            tier, label = 2, LABEL_TESTED if tested else LABEL_EXTERNAL
        ev = evidence.get(tid) or {"cards": 0, "plus": 0, "minus": 0}
        rows.append({
            "id": tid, "name": c.get("name", tid), "url": url or None, "slots": card_slots,
            # 分組用的槽位：第一個名冊有、沒凍結的；全凍結或都不認得時才退回第一個認得的（只出現在第一層）
            "slot": (active or own or [None])[0],
            "added": str(c.get("added") or ""), "tier": tier, "label": label,
            "screened_by": screen, "flags": flags, "gap_slots": gaps, "duplicate_of": dup_of,
            "github": gh, "layer1": rec, "layer1_summary": l1.get("summary"), "eval_docs": tested,
            "evidence": ev,
        })
    by_rule = {k: sum(1 for r in rows if k in r["screened_by"]) for k in SCREEN}
    summary = {
        "total": len(rows),
        "tier1_screened": sum(1 for r in rows if r["tier"] == 1),
        "tier2_external": sum(1 for r in rows if r["tier"] == 2),
        "tier3_self_test": sum(1 for r in rows if r["tier"] == 3),
        "self_tested_before": {t: sum(1 for r in rows if r["tier"] == t and r["eval_docs"]) for t in (1, 2, 3)},
        "screened_by_rule": by_rule,
        "self_test_by_slot": {s: sum(1 for r in rows if r["tier"] == 3 and s in r["gap_slots"]) for s in GAP_SLOTS},
    }
    return {"tools": rows, "summary": summary}


def priority_key(row):
    """已經測過的排最後（先拍板），其次第 1 層建議實測的、外部證據卡多的、星數高的。"""
    return (bool(row["eval_docs"]), LAYER1_RANK.get(_str_or_none(row["layer1"]), 1), -row["evidence"]["cards"],
            -(star_count(row["github"]) or 0), row["id"])


def incumbents(slot, public_tools):
    """缺口用途的現任：公開名冊裡這個槽位 default／trial／on_demand 的卡，加上各 agent 的槽位答案。"""
    cards = [t["id"] for t in public_tools.values()
             if slot["id"] in t.get("slots", []) and t.get("status") in ("default", "trial", "on_demand")]
    answers = {a: (v.get("tool") if v.get("verdict") == "tool" else v.get("verdict"))
               for a, v in (slot.get("answers") or {}).items()}
    return cards, answers


def _gh_brief(row):
    gh = row["github"]
    if not gh:
        return "GitHub 無資料"
    stars = star_count(gh)
    star = "★?" if stars is None else f"★{stars:,}"
    return f"{star}、{gh.get('license') or '無授權'}、最後 push {gh.get('pushed') or '?'}"


def _flags(row):
    if not row["flags"]:
        return ""
    same = f"（同 repo：`{row['duplicate_of']}`）" if "same_repo_as_draft" in row["flags"] else ""
    return f"｜旗標 {'、'.join(row['flags'])}{same}"


def _tested(row):
    return f"｜已測：{'、'.join(row['eval_docs'])}" if row["eval_docs"] else ""


def render_md(result, meta, slots, public_tools):
    s = result["summary"]
    rows = result["tools"]
    tested2 = s["self_tested_before"][2]
    out = [f"# 待評草稿三層處理結果（{meta['today']}）", "",
           (f"依據：2026-12-08 定案 Q7。產生：`engine/skills/omnikit-eval/scripts/tiers.py run`；GitHub 快照 {meta['snapshot']}。"
            "全程不呼叫模型；第 1 層 reject 沿用 2026-11-05 的既有結果。"), "",
           "| 層 | 張數 | 處理 |", "|---|---:|---|",
           f"| 第一層：腳本篩掉 | {s['tier1_screened']} | 留在 omnikit-lab，不再評 |",
           f"| 第二層：{LABEL_EXTERNAL} | {s['tier2_external'] - tested2} | 只有外部結論，不進推薦 |",
           f"| 第二層：{LABEL_TESTED} | {tested2} | 卡片引用了 OmniKit 的評測報告但還是 pending，不進推薦，等拍板 |",
           f"| 第三層：{LABEL_SELF_TEST} | {s['tier3_self_test']} | 缺口用途，列進待自測清單（這次不跑） |",
           f"| 合計 | {s['total']} | |", "",
           "## 第一層：腳本篩掉（一張可能命中多條）", "", "| 規則 | 張數 | 說明 |", "|---|---:|---|"]
    out += [f"| `{k}` | {n} | {SCREEN[k]} |" for k, n in s["screened_by_rule"].items()]
    out += [""]
    for r in sorted((r for r in rows if r["tier"] == 1), key=lambda r: r["id"]):
        dup = f"（同 `{r['duplicate_of']}`）" if r["duplicate_of"] and "duplicate_of_decided" in r["screened_by"] else ""
        out.append(f"- `{r['id']}`：{'、'.join(r['screened_by'])}{dup}｜{_gh_brief(r)}{_tested(r)}")
    out += ["", f"## 第二層：{LABEL_EXTERNAL}（依槽位）", "",
            "這些卡的資訊全部來自外部：星數、README、issue、第 1 層摘要、外部證據卡。沒有 OmniKit 自己的實測，不進推薦、不進工作台。",
            f"標「已測」的 {tested2} 張例外：卡片引用了 OmniKit 自己的評測報告，標「{LABEL_TESTED}」，同樣不進推薦。", ""]
    by_slot = {}
    for r in rows:
        if r["tier"] == 2:
            by_slot.setdefault(r.get("slot") or "（無）", []).append(r)
    for sid in sorted(by_slot):
        name = (slots.get(sid) or {}).get("name", sid)
        out.append(f"### {name}（`{sid}`，{len(by_slot[sid])} 張）")
        out.append("")
        for r in sorted(by_slot[sid], key=priority_key):
            ev = r["evidence"]
            extra = f"｜證據卡 {ev['cards']} 張（+{ev['plus']}／-{ev['minus']}）" if ev["cards"] else ""
            l1 = f"｜第 1 層 {r['layer1']}" if r["layer1"] else ""
            out.append(f"- `{r['id']}`（{r['label']}）：{_gh_brief(r)}{l1}{extra}{_flags(r)}{_tested(r)}")
        out.append("")
    out += [f"## 第三層：{LABEL_SELF_TEST}（缺口用途）", "",
            "排序：第 1 層建議實測的在前，其次外部證據卡多、星數高的；已經有 OmniKit 評測紀錄的排最後（先拍板，再決定要不要重測）。", ""]
    for sid, zh in GAP_SLOTS.items():
        slot = slots.get(sid) or {"id": sid}
        cards, answers = incumbents(slot, public_tools)
        cand = sorted((r for r in rows if r["tier"] == 3 and sid in r["gap_slots"]), key=priority_key)
        ans = "、".join(f"{a} {v}" for a, v in answers.items()) or "未填"
        out += [f"### {zh}（`{sid}`，{len(cand)} 張）", "", f"- 現任：{'、'.join(cards) or '公開名冊沒有卡'}（槽位答案：{ans}）"]
        for r in cand:
            l1 = f"｜第 1 層 {r['layer1']}" if r["layer1"] else "｜第 1 層未跑"
            out.append(f"- `{r['id']}`：{_gh_brief(r)}{l1}｜證據卡 {r['evidence']['cards']} 張{_flags(r)}{_tested(r)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_todo(result, slots, public_tools, today):
    out = ["# 待自測清單（Q7 第三層）", "",
           f"{today} 由 `tiers.py run` 產生；只列三個缺口用途（靜態護欄、程式碼理解、記憶）。這次只列清單，不跑自測。",
           ("格式沿用 layer2-todo.md：`- [ ] 槽位：現任 對 挑戰者（客觀或盲選；備註）`。測完把結論報告寫進 OmniKit 的 data/evals/，"
            "定案的卡搬回公開名冊。"), ""]
    for sid, zh in GAP_SLOTS.items():
        slot = slots.get(sid) or {"id": sid}
        cards, answers = incumbents(slot, public_tools)
        cand = sorted((r for r in result["tools"] if r["tier"] == 3 and sid in r["gap_slots"]), key=priority_key)
        if not cand:
            out += [f"## {zh}（`{sid}`）", "", "- 沒有通過第一層的候選", ""]
            continue
        current = "、".join(cards) or ("內建" if "native" in answers.values() else "（無現任）")
        vs = f"{current}對" if current.endswith("）") else f"{current} 對"
        out += [f"## {zh}（`{sid}`）", ""]
        fresh = [r for r in cand if not r["eval_docs"]]
        if fresh:
            out.append(f"- [ ] {sid}：{vs} {'、'.join(r['id'] for r in fresh[:3])}（客觀；第三層優先 3 張）")
        out += [f"- [ ] {sid}：{vs} {r['id']}（客觀；第三層候補）" for r in fresh[3:]]
        out += [f"- [ ] {sid}：{vs} {r['id']}（已有實測 {'、'.join(r['eval_docs'])}：先拍板，再決定要不要重測）"
                for r in cand if r["eval_docs"]]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def public_roster():
    errors, roster = validate.check(_omnikit.ROOT / "data")
    if errors:
        sys.exit("公開名冊驗證失敗，先修正：\n" + "\n".join(f"- {e}" for e in errors[:10]))
    return {t["id"]: t for t in roster["tools"].values()}, {s["id"]: s for s in roster["slots"]}


def cmd_fetch(args):
    cards = load_cards(args.cards)
    snap = fetch_snapshot(cards, _github.Client(), args.today)
    out = Path(args.funnel) / "tiers" / f"github-{args.today.isoformat()}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    missing = sum(1 for v in snap["repos"].values() if v is None)
    print(f"已寫 {out}：{len(snap['repos'])} 個 repo（查不到 {missing} 個）")
    return 0


def cmd_run(args):
    cards = load_cards(args.cards)
    if not cards:
        print(f"{args.cards} 沒有 pending 卡：待評草稿在 omnikit-lab，請設 OMNIKIT_LAB 或用 --cards 指定")
        return 1
    snap_path = Path(args.snapshot) if args.snapshot else latest_snapshot(args.funnel)
    snapshot = _read(snap_path, json.loads) if snap_path else None
    if snap_path and not isinstance(snapshot, dict):
        sys.stderr.write(f"快照 {snap_path.name} 讀不懂或格式不對：當成沒有快照（GitHub 健康度規則全部不判）\n")
        snapshot = None
    public_tools, slots = public_roster()
    layer1, evidence, decisions = load_funnel(args.funnel)
    result = classify(cards, public_tools, slots, snapshot, layer1, evidence, decisions, args.today)
    generated = (snapshot.get("generated") or snap_path.stem.removeprefix("github-")) if snapshot else None
    meta = {"today": args.today.isoformat(), "snapshot": generated or "（沒有，先跑 fetch）",
            "cards": str(args.cards), "funnel": str(args.funnel)}
    out = Path(args.funnel) / "tiers"
    out.mkdir(parents=True, exist_ok=True)
    doc = {"generated": meta["today"], "decision": "2026-12-08 Q7", "inputs": {**meta, "snapshot_file": snap_path.name if snap_path else None},
           "gap_slots": GAP_SLOTS, "screen_rules": SCREEN, "flags": FLAGS, **result}
    (out / "tiers.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    (out / "tiers.md").write_text(render_md(result, meta, slots, public_tools), encoding="utf-8", newline="\n")
    (out / "self-test-todo.md").write_text(render_todo(result, slots, public_tools, meta["today"]), encoding="utf-8", newline="\n")
    s = result["summary"]
    tested2 = s["self_tested_before"][2]
    print(f"{s['total']} 張：第一層篩掉 {s['tier1_screened']}、第二層 {s['tier2_external']}（{LABEL_EXTERNAL} "
          f"{s['tier2_external'] - tested2}、{LABEL_TESTED} {tested2}）、"
          f"第三層{LABEL_SELF_TEST} {s['tier3_self_test']}（{'、'.join(f'{k} {v}' for k, v in s['self_test_by_slot'].items())}）")
    print(f"已寫 {out / 'tiers.json'}、tiers.md、self-test-todo.md")
    return 0


def selftest():
    checks = []

    def check(name, ok):
        checks.append((name, bool(ok)))

    today = date(2026, 12, 9)
    slots = {"memory": {"id": "memory", "name": "記憶", "focus": "active", "answers": {"claude": {"verdict": "native"}}},
             "browser": {"id": "browser", "name": "瀏覽器", "focus": "active"},
             "product-research": {"id": "product-research", "name": "產品研究", "focus": "frozen"}}
    public = {"inc": {"id": "inc", "status": "default", "slots": ["browser"], "url": "https://github.com/o/inc"}}

    def card(tid, slots_, url=None, added="2026-11-01"):
        return {"id": tid, "name": tid, "slots": slots_, "status": "pending", "added": added,
                **({"url": url} if url else {})}
    cards = {
        "mem-ok": card("mem-ok", ["memory"], "https://github.com/o/mem-ok"),
        "mem-b": card("mem-b", ["memory", "browser"], "https://github.com/o/mem-b"),
        "br-ok": card("br-ok", ["browser"], "https://github.com/o/br-ok"),
        "br-tested": {**card("br-tested", ["browser"], "https://github.com/o/br-tested"),
                      "reason": "試用到期消融輸給裸模型（見 data/evals/2026-11-27-trial-expiry.md）"},
        "mem-tested": {**card("mem-tested", ["memory"], "https://github.com/o/mem-tested"),
                       "notes": "實測：data/evals/2026-11-16-code-understanding-C1C2.md：12 次沒被叫用"},
        "br-desk": {**card("br-desk", ["browser"], "https://github.com/o/br-desk"),
                    "sources": ["data/evals/2026-11-18-tool-reeval.md 第 4 節"]},
        "arch": card("arch", ["browser"], "https://github.com/o/arch"),
        "gone": card("gone", ["memory"], "https://github.com/o/gone"),
        "nolic": card("nolic", ["browser"], "https://github.com/o/nolic"),
        "old": card("old", ["browser"], "https://github.com/o/old"),
        "l1rej": card("l1rej", ["browser"], "https://github.com/o/l1rej"),
        "dupdec": card("dupdec", ["browser"], "https://github.com/O/inc/"),
        "dup-a": card("dup-a", ["browser"], "https://github.com/o/dup", added="2026-11-01"),
        "dup-b": card("dup-b", ["browser"], "https://github.com/o/dup.git", added="2026-11-05"),
        "noslot": card("noslot", [], "https://github.com/o/noslot"),
        "frozen": card("frozen", ["product-research"], "https://github.com/o/frozen"),
        "offgh": card("offgh", ["memory"], "https://example.com/tool"),
        "maint": card("maint", ["browser"], "https://github.com/o/maint"),
    }

    def repo(name, **kw):
        base = {"repo": f"o/{name}", "archived": False, "fork": False, "pushed": "2026-12-01", "created": "2025-01-01",
                "stars": 500, "license": "MIT", "description": ""}
        return {**base, **kw}
    snapshot = {"generated": "2026-12-09", "repos": {
        "o/mem-ok": repo("mem-ok", pushed="2026-05-01", stars=50), "o/mem-b": repo("mem-b", created="2026-12-01"),
        "o/br-ok": repo("br-ok", license="NOASSERTION"), "o/arch": repo("arch", archived=True), "o/gone": None,
        "o/nolic": repo("nolic", license=None), "o/old": repo("old", pushed="2025-10-01"), "o/l1rej": repo("l1rej"),
        "o/inc": repo("inc"), "o/dup": repo("dup"), "o/noslot": repo("noslot"), "o/frozen": repo("frozen"),
        "o/maint": repo("maint"), "o/br-tested": repo("br-tested"), "o/mem-tested": repo("mem-tested"),
        "o/br-desk": repo("br-desk")}}
    layer1 = {"l1rej": {"recommendation": "reject"}, "mem-b": {"recommendation": "deep_eval"}}
    evidence = {"br-ok": {"cards": 2, "plus": 1, "minus": 1}}
    decisions = {"maint": {"fail": "high_risk", "evidence": "x", "date": "2026-11-05"}}
    res = classify(cards, public, slots, snapshot, layer1, evidence, decisions, today)
    by = {r["id"]: r for r in res["tools"]}
    check("第三層：缺口用途且通過第一層", by["mem-ok"]["tier"] == 3 and by["mem-ok"]["label"] == LABEL_SELF_TEST)
    check("第三層：一張卡只要有一個缺口用途就進第三層", by["mem-b"]["tier"] == 3 and by["mem-b"]["gap_slots"] == ["memory"])
    check("第二層：非缺口用途標外部佐證、未自測", by["br-ok"]["tier"] == 2 and by["br-ok"]["label"] == LABEL_EXTERNAL)
    check("第二層：引用了自己的評測報告的不標「未自測」，改標已有自測紀錄、待拍板",
          by["br-tested"]["tier"] == 2 and by["br-tested"]["label"] == LABEL_TESTED
          and by["br-tested"]["eval_docs"] == ["2026-11-27-trial-expiry"] and "self_tested_before" in by["br-tested"]["flags"])
    check("第二層：只引用書面重評報告的仍是外部佐證、未自測",
          by["br-desk"]["label"] == LABEL_EXTERNAL and by["br-desk"]["eval_docs"] == [] and not by["br-desk"]["flags"])
    check("第三層：已測過的照樣在第三層但排最後", by["mem-tested"]["tier"] == 3
          and by["mem-tested"]["eval_docs"] == ["2026-11-16-code-understanding-C1C2"])
    for tid, rule in (("arch", "archived"), ("gone", "repo_missing"), ("nolic", "no_license"), ("old", "stale"),
                      ("l1rej", "prior_layer1_reject"), ("dupdec", "duplicate_of_decided"),
                      ("noslot", "no_slot"), ("frozen", "frozen_slot_only"), ("maint", "maintainer_fail")):
        check(f"第一層：{rule} 篩掉 {tid}", by[tid]["tier"] == 1 and rule in by[tid]["screened_by"])
    check("同網址的草稿：較晚那張只標 same_repo_as_draft、照樣分層",
          by["dup-a"]["tier"] == 2 and by["dup-b"]["tier"] == 2 and by["dup-b"]["flags"] == ["same_repo_as_draft"]
          and by["dup-b"]["duplicate_of"] == "dup-a" and not by["dup-a"]["flags"])
    check("重複：跟定案卡同網址（大小寫、結尾斜線不同）", by["dupdec"]["duplicate_of"] == "inc")
    check("旗標：180 到 365 天沒 push 只標不篩、星數少只標", by["mem-ok"]["flags"] == ["stale_soft", "low_adoption"])
    check("旗標：建立不到 30 天", "young" in by["mem-b"]["flags"])
    check("旗標：授權認不出只標", by["br-ok"]["flags"] == ["license_other"] and by["br-ok"]["tier"] == 2)
    check("不在 GitHub：只標 not_github、照樣分層", by["offgh"]["flags"] == ["not_github"] and by["offgh"]["tier"] == 3)
    check("沒有快照：只標 no_snapshot，不當作查不到",
          classify({"x": cards["br-ok"]}, public, slots, None, {}, {}, {}, today)["tools"][0]["flags"] == ["no_snapshot"])
    s = res["summary"]
    check("統計：三層加總等於總數", s["tier1_screened"] + s["tier2_external"] + s["tier3_self_test"] == s["total"] == len(cards))
    check("統計：第三層依缺口用途計", s["self_test_by_slot"] == {"static-guardrails": 0, "code-understanding": 0, "memory": 4})
    check("統計：各層已有自測紀錄的張數", s["self_tested_before"] == {1: 0, 2: 1, 3: 1})
    order = [r["id"] for r in sorted((r for r in res["tools"] if r["tier"] == 3), key=priority_key)]
    check("排序：第 1 層 deep_eval 在前、已測過的最後", order[0] == "mem-b" and order[-1] == "mem-tested")
    md = render_md(res, {"today": "2026-12-09", "snapshot": "2026-12-09"}, slots, public)
    check("報告：三層表與外部佐證標籤", "| 第二層：外部佐證、未自測 | 4 |" in md and "| 第二層：已有自測紀錄、待拍板 | 1 |" in md
          and "| 合計 | 18 |" in md and "`br-tested`（已有自測紀錄、待拍板）" in md)
    todo = render_todo(res, slots, public, "2026-12-09")
    check("待自測清單：只列缺口用途、沿用 layer2-todo 格式", "- [ ] memory：內建 對 mem-b、mem-ok、offgh（客觀；第三層優先 3 張）" in todo
          and "browser：" not in todo and "沒有通過第一層的候選" in todo)
    check("待自測清單：已測過的另列、先拍板",
          "- [ ] memory：內建 對 mem-tested（已有實測 2026-11-16-code-understanding-C1C2：先拍板，再決定要不要重測）" in todo)
    no_inc = render_todo(res, {**slots, "memory": {**slots["memory"], "answers": {}}}, public, "2026-12-09")
    check("待自測清單：沒有現任寫（無現任）對", "- [ ] memory：（無現任）對 mem-b" in no_inc)

    calls = []

    def fake_graphql(query, variables):
        calls.append(query)
        node = {"nameWithOwner": "o/a", "isArchived": False, "isFork": False, "pushedAt": "2026-12-01T00:00:00Z",
                "createdAt": "2025-01-01T00:00:00Z", "stargazerCount": 7, "licenseInfo": None, "description": "d"}
        return {"r0": node, "r1": None}
    snap = fetch_snapshot({"a": card("a", [], "https://github.com/o/a"), "b": card("b", [], "https://github.com/o/b/tree/main"),
                           "c": card("c", [], "https://example.com")}, _github.Fake(graphql=fake_graphql), today)
    check("快照：一次 GraphQL 查完、查不到記 None、不在 GitHub 的不查",
          len(calls) == 1 and snap["repos"] == {"o/a": {"repo": "o/a", "archived": False, "fork": False, "pushed": "2026-12-01",
                                                         "created": "2025-01-01", "stars": 7, "license": None, "description": "d"},
                                                 "o/b": None})

    with tempfile.TemporaryDirectory(prefix="oktiers-") as td:
        td = Path(td)
        (td / "tools").mkdir()
        (td / "tools" / "p.yaml").write_text("id: p\nname: P\nslots: [memory]\nstatus: pending\nadded: '2026-11-01'\n", encoding="utf-8")
        (td / "tools" / "d.yaml").write_text("id: d\nname: D\nslots: [memory]\nstatus: rejected\nadded: '2026-11-01'\n", encoding="utf-8")
        check("讀卡：只讀 pending", list(load_cards(td / "tools")) == ["p"])
        f = td / "funnel"
        (f / "layer1").mkdir(parents=True)
        (f / "layer1" / "p.json").write_text(json.dumps({"tool_id": "p", "recommendation": "deep_eval", "summary": "s"}), encoding="utf-8")
        (f / "evidence").mkdir()
        (f / "evidence" / "p.yaml").write_text("tool: p\ncards:\n- direction: '+'\n- direction: '-'\n- direction: '+'\n", encoding="utf-8")
        l1, ev, dec = load_funnel(f)
        check("讀漏斗：第 1 層、證據卡正反面、沒有 decisions.yaml 也行",
              l1["p"]["recommendation"] == "deep_eval" and ev["p"] == {"cards": 3, "plus": 2, "minus": 1} and dec == {})
        check("快照：沒有 fetch 過就是 None", latest_snapshot(f) is None)

    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'✓' if ok else '✗'} {name}")
    print(f"tiers 自我測試：{len(checks) - len(failed)}/{len(checks)} 通過")
    return 1 if failed else 0


def main(argv=None):
    _omnikit.utf8_stdio()
    parser = argparse.ArgumentParser(description="待評草稿三層處理（Q7）")
    parser.add_argument("--selftest", action="store_true")
    sub = parser.add_subparsers(dest="cmd")
    for name in ("fetch", "run"):
        p = sub.add_parser(name)
        p.add_argument("--cards", type=Path, default=_omnikit.DRAFT_TOOLS, help="待評草稿資料夾（預設 lab 的 data/tools）")
        p.add_argument("--funnel", type=Path, default=_omnikit.FUNNEL, help="評估漏斗資料夾（預設 lab 的 data/funnel）")
        p.add_argument("--today", type=date.fromisoformat, default=date.today())
        if name == "run":
            p.add_argument("--snapshot", help="GitHub 快照檔（預設 <漏斗>/tiers 裡最新的 github-*.json）")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "fetch":
        return cmd_fetch(args)
    if args.cmd == "run":
        return cmd_run(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
