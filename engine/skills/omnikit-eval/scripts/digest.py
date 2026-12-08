# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""每週彙整：試用快到期、改判日到期、pending 超過 14 天、這段期間新進的工具、本週的深度評估額度、建議這週評估的槽位與評估漏斗進度。輸出 Markdown。

平常新工具只記進名冊，不逐筆通知；每週看一次這份彙整。

用法：uv run scripts/digest.py [--since YYYY-MM-DD] [--today YYYY-MM-DD]
"""
import argparse
import re
import sys
from datetime import date, timedelta

import _omnikit

FOCUS = {"active": "主動找", "watch": "有新工具才看", "frozen": "凍結"}
STALE_LIST_MAX = 10  # pending 超過 14 天只列最舊這幾張，其餘只給總數


def ledger_sections(tools, today):
    """工具決定帳（Q4）：改判日到期、pending 超過 14 天（最舊 10 張，附空白處置欄位讓使用者勾）。"""
    import dispositions  # engine/scripts/dispositions.py（_omnikit 已把 engine/scripts 放進 sys.path）

    lines = ["", "## 改判日到期", ""]
    due = dispositions.due_rechecks(tools, today)
    for r in due:
        late = "今天到期" if r["overdue"] == 0 else f"已過 {r['overdue']} 天"
        cond = f"；條件：{r['recheck_when']}" if r["recheck_when"] else ""
        lines.append(f"- {r['name']}（{r['id']}，{r['status']}）：改判日 {r['recheck_on']}，{late}{cond}")
    lines.append(f"- 共 {len(due)} 張" if due else "- 沒有到期的改判日")

    days = dispositions.PENDING_STALE_DAYS
    stale = dispositions.stale_pending(tools, today, days)
    lines += ["", f"## pending 超過 {days} 天", ""]
    if not stale:
        return lines + ["- 沒有拖太久的 pending"]
    shown = stale[:STALE_LIST_MAX]
    lines.append(f"- 共 {len(stale)} 張；以下是最舊的 {len(shown)} 張，每張勾一個處置"
                 "（套用：uv run engine/scripts/dispositions.py apply <id> <處置> --reason <理由> --write；"
                 "不加 --write 只預覽）")
    blank = "　".join(f"[ ] {k}" for k in dispositions.DISPOSITIONS)
    for r in shown:
        where = "、".join(r["slots"]) or "未分配"
        lines.append(f"- `{r['id']}`：{r['name']}｜{where}｜pending {r['age']} 天（自 {r['since']}，取自 {r['source']}）")
        lines.append(f"  - 處置：{blank}")
    return lines


def funnel_section(funnel, today):
    """維護者週報的評估漏斗：第 0 層淘汰與要勾選的候選、第 1 層建議排實測的、值得實測的外部證據。
    funnel 是 data/funnel 資料夾（設了 OMNIKIT_LAB 就是 lab 的）；還沒跑過 batch0.py 就略過整段。"""
    import json

    path = funnel / "layer0.json"
    if not path.exists():
        return []
    doc = json.loads(path.read_text(encoding="utf-8"))
    s = doc["summary"]
    lines = ["", "## 評估漏斗", "",
             f"- 第 0 層（{doc['generated']}）：{s['total']} 張，通過 {s['pass']}、只標旗標 {s['flagged']}、淘汰 {s['fail']}、未知 {s['unknown']}"]
    for t in doc["tools"]:
        if t["fails"]:
            lines.append(f"  - 淘汰 {t['id']}：{'；'.join(f['detail'] for f in t['fails'])}")
    pick = s.get("candidates_to_pick") or []
    if pick:
        suggested = doc.get("suggested") or {}
        lines.append(f"- 請勾選候選 repo（{len(pick)} 張，data/funnel/candidates.yaml；建議都對就跑 batch0.py --accept-suggested）：")
        lines += [f"  - [ ] {tid}" + (f"（建議 {suggested[tid]}）" if tid in suggested else "") for tid in pick]
    deep = []
    for p in sorted((funnel / "layer1").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        if d["recommendation"] == "deep_eval":
            deep.append(f"{d['tool_id']}（{'、'.join(d['slots']) or '未分配'}）")
    if deep:
        lines.append(f"- 第 1 層建議排實測：{'、'.join(deep)}")
    # 證據卡（evidence.py）與自動排程（schedule.py）2026-11-15 停用，改看手寫的待測清單
    todo = funnel / "layer2-todo.md"
    if todo.exists():
        items = [line[6:].strip() for line in todo.read_text(encoding="utf-8").splitlines() if line.startswith("- [ ] ")]
        lines.append(f"- 第 2 層待測清單（{'omnikit-lab 的 ' if _omnikit.LAB else ''}data/funnel/layer2-todo.md）：{len(items)} 項")
        lines += [f"  - {item}" for item in items]
    return lines


def lab_section(tools):
    """待評草稿在 omnikit-lab（2026-12-08 定案 Q4）：設了 OMNIKIT_LAB 才把 lab 的卡併進上面各段，這裡只交代來源。"""
    from_lab = sum(1 for t in tools if t.get("lab"))
    if _omnikit.LAB:
        return ["", "## 待評草稿（omnikit-lab）", "", f"- 讀 {_omnikit.LAB}：{from_lab} 張併進上面各段（公開名冊不收 pending 卡）"]
    hint = ("- 沒設 OMNIKIT_LAB：只看公開名冊。待評草稿、評估漏斗與歷史評測產物在私有庫 omnikit-lab，"
            "設 OMNIKIT_LAB=<lab 根目錄> 再跑一次就會一起列出")
    return ["", "## 待評草稿（omnikit-lab）", "", hint]


def main():
    parser = argparse.ArgumentParser(description="每週彙整")
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    parser.add_argument("--since", type=date.fromisoformat, help="預設是 7 天前")
    parser.add_argument("--usage-days", type=int, default=30, help="多少天沒用到算「沒在用」，預設 30")
    parser.add_argument("--no-usage", action="store_true", help="不讀本機的使用紀錄")
    args = parser.parse_args()
    today = args.today
    since = args.since or today - timedelta(days=7)

    roster = _omnikit.roster()
    tools = list(roster["tools"].values())
    slots = sorted(roster["slots"], key=lambda s: list(FOCUS).index(s["focus"]))
    lines = [f"# OmniKit 每週彙整（{since} ～ {today}）", ""]

    lines += ["## 試用快到期", ""]
    trials = sorted((t for t in tools if t["status"] == "trial"), key=lambda t: t["trial_until"])
    for t in trials:
        left = (date.fromisoformat(t["trial_until"]) - today).days
        when = f"剩 {left} 天" if left > 0 else ("今天到期" if left == 0 else f"已過期 {-left} 天")
        lines.append(f"- {t['name']}（{'、'.join(t['slots'])}）：試用到 {t['trial_until']}，{when}；到期要決定 Keep 或 Update")
    if not trials:
        lines.append("- 沒有試用中的工具")

    lines += ledger_sections(tools, today)

    lines += ["", "## 這段期間新進的工具", ""]
    new = [t for t in tools if date.fromisoformat(t["added"]) >= since]
    for slot in slots:
        items = [t for t in new if slot["id"] in t["slots"]]
        if items:
            names = "、".join(f"{t['name']}（{t['status']}）" for t in items)
            lines.append(f"- {slot['name']}［{FOCUS[slot['focus']]}］：{names}")
    unassigned = [t for t in new if not t["slots"]]
    if unassigned:
        lines.append(f"- 未分配：{'、'.join(t['name'] for t in unassigned)}")
    if not new:
        lines.append("- 沒有新工具")

    monday = today - timedelta(days=today.weekday())
    used = [p.name for p in (_omnikit.ROOT / "data" / "evals").glob("*.md")
            if (m := re.match(r"(\d{4}-\d{2}-\d{2})", p.name)) and monday <= date.fromisoformat(m.group(1)) <= today]
    limit = (roster["config"].get("eval") or {}).get("weekly_deep_limit", 0)
    lines += ["", "## 本週的深度評估", "", f"- 已用 {len(used)}／上限 {limit}" + (f"：{'、'.join(used)}" if used else "")]

    # 只有主動找的槽位用得到每週的深度評估額度；依待評估數量排，讓使用者勾選
    lines += ["", "## 建議這週評估的槽位（請勾選）", ""]
    active = [(s, sum(1 for t in tools if s["id"] in t["slots"] and t["status"] == "pending"))
              for s in slots if s["focus"] == "active"]
    for slot, pending in sorted(active, key=lambda x: -x[1]):
        if pending:
            lines.append(f"- [ ] {slot['name']}（{slot['id']}）：{pending} 個待評估")

    lines += funnel_section(_omnikit.FUNNEL, today)
    lines += lab_section(tools)

    _omnikit.utf8_stdout()
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
