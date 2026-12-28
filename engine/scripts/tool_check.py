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
import json
import re
import stat
import sys
import tomllib
from datetime import date
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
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
    path = home
    for part in Path(relative).parts:
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    return path


def mcp_names(home, agent):
    # 只解析固定的頂層設定。不得沿著 marketplace、外掛或設定內指定的路徑再開檔。
    path = local_path(home, MCP[agent])
    if not path.is_file():
        raise ValueError
    with path.open("rb") as f:
        raw = f.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError
    text = raw.decode("utf-8-sig")
    doc = tomllib.loads(text) if agent == "codex" else json.loads(text)
    servers = doc.get("mcp_servers" if agent == "codex" else "mcpServers", {}) if isinstance(doc, dict) else None
    if not isinstance(servers, dict) or not all(isinstance(v, dict) for v in servers.values()):
        raise ValueError
    return {MCP_ALIASES.get(name, name) for name in servers}


def inventory(home, agent, include_mcp):
    found, warnings = set(), []
    for relative in scan.SKILLS[AGENTS[agent]]:
        try:
            folder = local_path(home, relative)
            for entry in folder.iterdir():
                if entry.name.startswith("."):
                    continue
                try:
                    if local_path(folder, entry.name + "/SKILL.md").is_file():
                        found.add(("skill", entry.name))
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
            found.update(("mcp", name) for name in mcp_names(home, agent))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError, OverflowError):
            warnings.append("MCP 設定無法檢查，已略過")
    return found, sorted(set(warnings))


def has_evidence(source):
    return bool(source and re.fullmatch(r"data/evals/[a-zA-Z0-9_.-]+\.md", source)
                and (ROOT / source).is_file())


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
    if verdict in ("native", "none", "tool") and has_evidence(source):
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
                and ev.get("scope_note") and has_evidence(ev.get("eval_doc"))):
            return {"action": f"限定用途參考 {card['name']}（未分助手）", "reason": ev["scope_note"],
                    "date": ev["verified_at"], "source": ev["eval_doc"]}
    return None


def report(home, slots, cards, agents, slot_id, include_mcp, today):
    rows, coverage = {}, {}
    for agent in agents:
        found, warnings = inventory(home, agent, include_mcp)
        matched = {name for kind, name in found if name in cards and cards[name].get("kind") == kind
                   and agent in cards[name].get("works_with", [])}
        coverage[agent] = {"matched": len(matched), "unknown": len(found) - len(matched), "warnings": warnings}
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
                rows[f"{agent}/found/{tid}"] = {"name": tid, **card_row(card, today)}
    return {"schema": 1, "as_of": today, "scope": {"agents": agents, "slot": slot_id, "mcp": include_mcp},
            "coverage": coverage, "rows": rows}


def render(current, previous=None):
    lines = [f"OmniKit 唯讀工具健檢  {current['as_of']}  |  本機名冊，未連網更新",
             "同名不代表來源、版本或啟用狀態相同。未辨識項目只計數，沒有更動任何設定。"]
    if not current["scope"]["mcp"]:
        lines.append("未讀 MCP 設定。要比對頂層伺服器名稱可加 --include-mcp。")
    old = {}
    if previous is not None:
        if (not isinstance(previous, dict) or previous.get("schema") != 1 or previous.get("scope") != current["scope"]
                or not isinstance(previous.get("rows"), dict) or not isinstance(previous.get("as_of"), str)):
            raise ValueError
        start = date.fromisoformat(previous["as_of"])
        if start > date.fromisoformat(current["as_of"]):
            raise ValueError
        lines.append(f"與 {start} 比較，只列建議差異。")
        old = previous["rows"]
        for key, row in old.items():
            if (not re.fullmatch(r"(claude|codex|antigravity)/(slot|found)/[a-z0-9-]+", key)
                    or key.split("/")[0] not in current["scope"]["agents"] or not isinstance(row, dict)
                    or not all(isinstance(row.get(k), str) for k in ("name", "action", "reason", "date", "source"))):
                raise ValueError
    for agent, summary in current["coverage"].items():
        lines.append(f"\n{agent}  全部同名 {summary['matched']}，未辨識或不適用 {summary['unknown']}")
        lines.extend(f"  注意　{w}" for w in summary["warnings"])
        for key, row in current["rows"].items():
            if not key.startswith(agent + "/") or old.get(key) == row:
                continue
            label = "同名" if "/found/" in key else "用途"
            if previous is not None:
                label += "變更" if key in old else "新增"
            lines.append(f"  [{label}] {row['name']} → {row['action']}")
            lines.append(f"    {row['reason']}")
            if row["source"]:
                lines.append(f"    {row['date']}  {row['source']}")
    if previous is not None:
        removed = old.keys() - current["rows"].keys()
        if removed:
            lines.append(f"舊報告有 {len(removed)} 筆本次未列出，請核對掃描範圍和名冊，無法據此判定移除。")
        if old == current["rows"] and not any(s["warnings"] for s in current["coverage"].values()):
            lines.append("建議無變化。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="依助手和用途比對公開名冊，不安裝、不調整權限。")
    parser.add_argument("--agent", choices=AGENTS, help="預設列出三家")
    parser.add_argument("--slot", help="用途代號，例如 browser、code-understanding、web-sources")
    parser.add_argument("--include-mcp", action="store_true", help="另解析預設 MCP 設定，只比對伺服器名稱")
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
            parser.error("請提供同一掃描範圍、日期不晚於今天的 --json 報告。")
    else:
        print(render(current))


if __name__ == "__main__":
    main()
