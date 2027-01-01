"""omnikit-eval 與面板共用的同用途查詢。只使用傳入的名冊。"""


def peers(cards, slot):
    return [c for c in cards.values() if slot in c["slots"]]


def compare(row, catalog):
    lines = ["omnikit-eval 同用途核對（本機，0 模型額度）"]
    for slot in row["slots"]:
        task = catalog["policy"]["tasks"].get(slot, "用相同輸入比較任務完成度、啟動條件與耗用。")
        lines.append(f"{slot} · {task}")
        for card in peers(catalog["cards"], slot):
            if card.get("decided_at"):
                reason = card.get("reason") or card["status"]
                lines.append(f'{card["id"]} · {card["decided_at"]} · {reason.split("。")[0]}。')
    if not row["slots"]:
        lines.append("名冊未收錄用途，先指定要比較的工作與現用工具。")
    lines.append("尚無同題結果，保留現狀。要實測時先確認預算，再向助手提出下列要求。")
    lines.append("請用 omnikit-eval 在隔離環境以同一題比較這項工具和現任，各跑一次、盲評。"
                 "先做 budget-check --planned-runs 2，預估約用單一帳號每週額度 1%（每次 0.5%，實際依模型而異）。"
                 "等我同意才執行，不改預設。")
    return "\n".join(lines)
