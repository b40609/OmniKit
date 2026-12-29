# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""唯讀工具健檢。只比對公開名冊和名稱，不執行受測工具、不載入使用者 profile。

uv run engine/scripts/tool_check.py [--agent codex] [--slot browser] [--include-mcp]
uv run engine/scripts/tool_check.py --json
uv run engine/scripts/tool_check.py --compare  # 從標準輸入讀前一次 JSON
"""
import argparse
import hashlib
import json
import re
import stat
import sys
from datetime import date
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcp_keys
import scan
import validate
import yaml

ROOT = Path(__file__).resolve().parents[2]
AGENTS = {"claude": "claude-code", "codex": "codex", "antigravity": "antigravity"}
MCP = {"claude": ".claude.json", "codex": ".codex/config.toml",
       "antigravity": ".gemini/config/mcp_config.json"}
MCP_ALIASES = {"chrome_devtools": "chrome-devtools-mcp"}
STATUS = {"default": "名冊預設", "on_demand": "按需保留", "retired": "已退役，檢視替代方案",
          "rejected": "名冊未採用", "assess": "待評估", "pending": "待評估", "trial": "試用中"}


def public_roster():
    # validate.check 另會尋找本機 profile 和主工作樹，健檢只讀隨附名冊。
    data = ROOT / "data"
    errors, modules = validate.load_modules(data)
    slots = {s["id"]: s for s in validate.flatten(modules)}
    check = validate.validator("tool.schema.json")
    cards = {}
    for path in sorted((data / "tools").glob("*.yaml")):
        card = validate.load_yaml(path)
        if not check.is_valid(card) or card["id"] != path.stem or set(card["slots"]) - slots.keys():
            raise ValueError
        cards[path.stem] = card
    if errors or not slots or not cards:
        raise ValueError
    return slots, cards


def local_path(home, relative):
    """逐層檢查固定的相對路徑，略過 symlink、junction 和其他 reparse point。"""
    if Path(relative).anchor or ".." in Path(relative).parts:
        raise ValueError
    path = home
    for part in Path(relative).parts:
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    if not path.resolve(strict=True).is_relative_to(home.resolve(strict=True)):
        raise ValueError
    return path


def revision(path):
    # 只用檔案中繼資料提示可能的來源異動。絕不雜湊設定值或 Skill 內容。
    info = path.stat()
    meta = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return hashlib.sha256(str(meta).encode()).hexdigest()[:16]


def mcp_names(home, agent):
    path = local_path(home, MCP[agent])
    if not path.is_file() or path.stat().st_size > 2_000_000:
        raise ValueError
    version = revision(path)
    with path.open("rb") as f:
        names = mcp_keys.toml_names(f) if agent == "codex" else mcp_keys.json_names(f)
    if revision(path) != version:
        raise ValueError
    return [("mcp", name, MCP[agent], version) for name in names]


def inventory(home, agent, include_mcp):
    found, warnings = [], []
    for relative in scan.SKILLS[AGENTS[agent]]:
        try:
            folder = local_path(home, relative)
            for entry in folder.iterdir():
                if entry.name.startswith("."):
                    continue
                try:
                    path = local_path(folder, entry.name + "/SKILL.md")
                    if path.is_file():
                        found.append(("skill", entry.name, relative, revision(path)))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    warnings.append("部分 Skill 無法檢查或為連結")
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            warnings.append("部分 Skill 目錄無法檢查或為連結")
    if include_mcp:
        try:
            found.extend(mcp_names(home, agent))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError, OverflowError):
            warnings.append("MCP 設定無法檢查，已略過")
    return sorted(found), sorted(set(warnings))


_NUMBER = re.compile(r"\d{4}-\d\d-\d\d|\d+(?:,\d{3})*(?:\.\d+)?(?:%|/\d+)?")


def has_evidence(source, reason=""):
    """必要條件為本機評測原文出現完整數值，語意與試驗設計仍須獨立複核。"""
    if not source or not re.fullmatch(r"data/evals/[a-zA-Z0-9_.-]+\.md", source):
        return False
    try:
        path = local_path(ROOT, source)
        if not path.is_file():
            return False
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, RuntimeError):
        return False
    return bool(text.strip()) and set(_NUMBER.findall(reason)) <= set(_NUMBER.findall(text))


def card_row(card, today):
    status = card["status"]
    action = STATUS[status]
    if card.get("recheck_on", "9999-12-31") <= today and status not in ("retired", "rejected"):
        action = "到期重評"
    if status == "trial" and card["trial_until"] < today:
        action = "試用已過期"
    return {"action": action, "reason": card.get("trigger_when") or card.get("reason") or "尚無結論",
            "source": f"data/tools/{card['id']}.yaml", "date": card.get("decided_at", card["added"])}


def advice(slot, agent, cards, matched, today):
    """優先採用分助手的實測。沒有判定時，只補充範圍明確的單一用途對照結果。"""
    answer = slot.get("answers", {}).get(agent, {})
    source = answer.get("evidence")
    verdict = answer.get("verdict")
    if verdict in ("native", "none", "tool") and has_evidence(source, answer["reason"]):
        action = {"native": "受測情境先用內建", "none": "暫無合適工具", "tool": "評估"}[verdict]
        if verdict == "tool":
            tid = answer["tool"]
            card = cards.get(tid)
            if (not card or slot["id"] not in card["slots"] or agent not in card.get("works_with", [])
                    or card["status"] not in ("default", "on_demand") or card.get("recheck_on", "9999-12-31") <= today):
                return None
            action = ("已見同名設定，先核對 " if tid in matched else "評估 ") + card["name"]
        return {"action": action, "reason": answer["reason"], "date": answer["decided_at"], "source": source}
    if answer:
        return None
    for card in cards.values():
        ev = card.get("baseline_eval", {})
        if (card["slots"] == [slot["id"]] and card["status"] == "default" and agent in card.get("works_with", [])
                and card.get("recheck_on", "9999-12-31") > today and ev.get("verdict") == "scoped_beats_vanilla"
                and ev.get("scope_note") and has_evidence(ev.get("eval_doc"), ev["scope_note"])):
            return {"action": f"限定用途參考 {card['name']}（未分助手）", "reason": ev["scope_note"],
                    "date": ev["verified_at"], "source": ev["eval_doc"]}
    return None


def report(home, slots, cards, agents, slot_id, include_mcp, today):
    rows, coverage, observations, counts = {}, {}, {}, {}
    roster = json.dumps([slots, cards], sort_keys=True, separators=(",", ":"))
    for agent in agents:
        found, warnings = inventory(home, agent, include_mcp)
        items = observations[agent] = []
        for kind, name, location, version in found:
            tid = MCP_ALIASES.get(name, name) if kind == "mcp" else name
            card = cards.get(tid)
            if not card or card.get("kind") != kind or agent not in card.get("works_with", []):
                continue  # 非公開名稱不得進入快照
            item = {"kind": kind, "key": name, "card": tid, "location": location,
                    "revision": version, "identity": "待核對"}
            if kind == "mcp":
                section = "mcp_servers" if agent == "codex" else "mcpServers"
                item["command_ref"] = f"{section}.{name}.command"
            items.append(item)
        # counts 逐筆計數。coverage.matched 沿用命中的名冊卡數，僅用於列卡，不代表工具數。
        matched = {item["card"] for item in items}
        unknown = len(found) - len(items)
        counts[agent] = {"matched": len(items), "unknown": unknown, "total": len(found)}
        coverage[agent] = {"matched": len(matched), "unknown": unknown, "warnings": warnings}
        for sid, slot in slots.items():
            if slot_id and sid != slot_id:
                continue
            row = advice(slot, agent, cards, matched, today)
            if row or slot_id:
                rows[f"{agent}/slot/{sid}"] = {"name": slot["name"], **(row or {
                    "action": "暫不判斷", "reason": "缺少適用的實測證據", "source": "", "date": ""})}
        for tid in sorted(matched):
            card = cards[tid]
            if not slot_id or slot_id in card["slots"]:
                rows[f"{agent}/found/{tid}"] = {"name": tid, **card_row(card, today),
                                               "identity": "待核對"}
    return {"schema": 2, "as_of": today, "scope": {"agents": agents, "slot": slot_id, "mcp": include_mcp},
            "roster_version": hashlib.sha256(roster.encode()).hexdigest(),
            "counts": counts, "observations": observations, "coverage": coverage, "rows": rows}


def check_snapshot(previous, current):
    if (not isinstance(previous, dict) or previous.get("schema") != current["schema"]
            or previous.get("scope") != current["scope"] or not isinstance(previous.get("rows"), dict)
            or not isinstance(previous.get("as_of"), str)
            or not isinstance(previous.get("roster_version"), str)
            or not re.fullmatch("[a-f0-9]{64}", previous["roster_version"])):
        raise ValueError
    for field in ("counts", "observations", "coverage"):
        if not isinstance(previous.get(field), dict) or previous[field].keys() != current[field].keys():
            raise ValueError
    for agent, counts in previous["counts"].items():
        items = previous["observations"][agent]
        if (not isinstance(counts, dict) or counts.keys() != current["counts"][agent].keys()
                or not all(type(n) is int and 0 <= n <= 2_000_000 for n in counts.values())
                or counts["total"] != counts["matched"] + counts["unknown"]
                or not isinstance(items, list) or len(items) != counts["matched"]
                or not all(isinstance(item, dict) for item in items)):
            raise ValueError


def render(current, previous=None):
    lines = [f"OmniKit 唯讀工具健檢  {current['as_of']}  |  本機名冊 {current['roster_version'][:12]}，未連網更新",
             "同名不代表來源、版本或啟用狀態相同。未辨識項目只計數，沒有更動任何設定。"]
    if not current["scope"]["mcp"]:
        lines.append("未讀 MCP 設定。要比對頂層伺服器名稱可加 --include-mcp。")
    old = {}
    changed = False
    if previous is not None:
        check_snapshot(previous, current)
        start = date.fromisoformat(previous["as_of"])
        if start > date.fromisoformat(current["as_of"]):
            raise ValueError
        lines.append(f"與 {start} 比較盤點及建議。")
        if previous["roster_version"] != current["roster_version"]:
            changed = True
            lines.append(f"名冊版本變更，前版 {previous['roster_version'][:12]}。")
        old = previous["rows"]
        for key, row in old.items():
            if (not re.fullmatch(r"(claude|codex|antigravity)/(slot|found)/[a-z0-9-]+", key)
                    or key.split("/")[0] not in current["scope"]["agents"] or not isinstance(row, dict)
                    or not all(isinstance(row.get(k), str) for k in ("name", "action", "reason", "date", "source"))):
                raise ValueError
    for agent, summary in current["coverage"].items():
        counts = current["counts"][agent]
        items = current["observations"][agent]
        lines.append(f"\n{agent}  共 {counts['total']} 筆，同名 {counts['matched']} 筆，"
                     f"對應 {summary['matched']} 張卡，未辨識或不適用 {summary['unknown']} 筆")
        lines.extend(f"  注意　{w}" for w in summary["warnings"])
        if previous is not None:
            before = previous["counts"][agent]
            for field, text in (("total", "全部"), ("matched", "同名"), ("unknown", "未辨識或不適用")):
                if before[field] != counts[field]:
                    changed = True
                    lines.append(f"  {text}筆數變更　{before[field]} → {counts[field]}")
            if previous["coverage"][agent] != summary:
                changed = True
                lines.append("  名冊比對數量或掃描警告有變化。")
            if previous["observations"][agent] != items:
                changed = True
                lines.append("  同名項目或來源變更，請核對目前的位置。設定檔異動不代表命令已變更。")
        if previous is None or previous["observations"][agent] != items:
            for item in items:
                if f"{agent}/found/{item['card']}" in current["rows"]:
                    ref = item.get("command_ref", item["key"] + "/SKILL.md")
                    lines.append(f"  [待核對] {item['location']} · {ref} → {item['card']}")
        for key, row in current["rows"].items():
            if not key.startswith(agent + "/") or old.get(key) == row:
                continue
            label = "同名" if "/found/" in key else "用途"
            if previous is not None:
                label += "變更" if key in old else "新增"
            note = "（身分待核對，僅列名冊判定）" if "/found/" in key else ""
            lines.append(f"  [{label}] {row['name']}{note} → {row['action']}")
            lines.append(f"    {row['reason']}")
            if row["source"]:
                lines.append(f"    {row['date']}  {row['source']}")
    if previous is not None:
        removed = old.keys() - current["rows"].keys()
        if removed:
            lines.append(f"舊報告有 {len(removed)} 筆本次未列出，請核對掃描範圍和名冊，無法據此判定移除。")
        if not changed and old == current["rows"] and not any(s["warnings"] for s in current["coverage"].values()):
            lines.append("建議無變化。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="依助手和用途比對公開名冊，不安裝、不調整權限。")
    parser.add_argument("--agent", choices=AGENTS, help="預設列出三家")
    parser.add_argument("--slot", help="用途代號，例如 browser、code-understanding、web-sources")
    parser.add_argument("--include-mcp", action="store_true", help="串流掃描標準 MCP 設定，只取伺服器名稱")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="輸出可比較的完整快照")
    output.add_argument("--compare", action="store_true", help="從標準輸入讀前一次 JSON，顯示差異")
    output.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        slots, cards = public_roster()
    except (OSError, ValueError, yaml.YAMLError):
        parser.error("公開名冊讀取失敗，請確認使用完整的 OmniKit 原始碼。")
    if args.selftest:
        mcp_keys.selftest()
        assert advice(slots["browser"], "claude", cards, set(), "2026-12-28")["action"] == "受測情境先用內建"
        assert advice(slots["browser"], "codex", cards, set(), "2026-12-28")["source"]
        assert advice(slots["code-understanding"], "codex", cards, set(), "2026-12-28") is None
        print("tool_check selftest OK")
        return
    if args.slot and args.slot not in slots:
        parser.error("用途代號請選 " + ", ".join(sorted(slots)))
    current = report(Path.home(), slots, cards, [args.agent] if args.agent else list(AGENTS),
                     args.slot, args.include_mcp, date.today().isoformat())
    if args.json:
        print(json.dumps(current, sort_keys=True))
    elif args.compare:
        try:
            raw = sys.stdin.buffer.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError
            previous = json.loads(raw.decode("utf-8-sig"))
            if previous is None:
                raise ValueError
            print(render(current, previous))
        except (ValueError, RecursionError, OverflowError):
            parser.error("請提供相同範圍、日期不晚於今天的第 2 版 --json 報告。舊版請重新建立快照。")
    else:
        print(render(current))


if __name__ == "__main__":
    main()
