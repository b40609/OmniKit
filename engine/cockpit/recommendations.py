"""本機工具建議。只比較用途與啟動條件，不執行候選，也不替使用者改設定。"""
from __future__ import annotations

import hashlib
import json
import os
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import collector, public_roster

WEEK = timedelta(days=7)
LABELS = {"disable": "建議停用", "keep": "保留", "try": "試用", "compare": "還沒比過",
          "skip": "先不裝", "inactive": "已停用", "cached": "僅快取"}
COMPARE = "還沒比過。按「比較」用 omnikit-eval 核對同用途決策，耗用 0 模型額度。"


def _key(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _projects(home, state):
    registered = collector.load_config(state).get("projects") or []
    projects = {}
    for p in [*registered, *collector.scan_candidate_projects(home, state)]:
        if isinstance(p, dict) and p.get("path"):
            path = Path(p["path"])
            if path.is_dir():
                projects[_key(os.path.normcase(str(path.resolve())))] = (p.get("name") or path.name, path)
    return projects


def _configured(folder, aid, add):
    if aid not in ("claude-code", "codex"):
        return
    claude = aid == "claude-code"
    path = folder / ("settings.json" if claude else "config.toml")
    for market in (folder / "plugins/cache").glob("*"):
        for name in market.glob("*"):
            if name.is_dir():
                add(name.name, "僅快取")
    if not path.is_file():
        return
    doc = (json.loads if claude else tomllib.loads)(collector.read_utf8(path))
    for key, opt in doc.get("enabledPlugins" if claude else "plugins", {}).items():
        flag = opt if claude else opt.get("enabled")
        add(key.partition("@")[0], "啟用中" if flag is True else "已停用" if flag is False else "已登記")
    if not claude:
        for name, opt in doc.get("mcp_servers", {}).items():
            add(name, "已停用" if opt.get("enabled") is False else "已登記")


def _inventory(home, state, project, which, catalog, *, include_gui):
    import homes
    import scan

    agents, names, partial = {}, {}, False

    def add(name, status):
        names.setdefault(name, set()).add(status)

    def skills(folder):
        for name in scan.names_in(folder):
            add(name, "找到技能")

    extra = homes.discover(home)
    for aid, label, folders, commands in scan.AGENTS:
        if aid not in scan.SUPPORTED:
            continue
        dirs = [home / homes.DEFAULTS[aid], *(f.path for f in extra if f.agent == aid)]
        if not scan.agent_evidence(home, folders if include_gui else (), commands, which) and not (include_gui and any(
                f.is_dir() for f in dirs[1:])):
            continue
        agents[aid] = label
        for folder in scan.SKILLS[aid]:
            skills(home / folder)
            if project:
                skills(project / folder)
        if aid == "antigravity":
            try:
                for name in scan.antigravity_skills_from_manifest(home, strict=True):
                    add(name, "已登記")
            except (OSError, ValueError, TypeError):
                partial = True
        for folder in dirs:
            try:
                skills(folder / "skills")
                _configured(folder, aid, add)
                if aid == "claude-code" and folder != dirs[0]:
                    for name in scan.json_mcp_names(folder / ".claude.json"):
                        add(name, "已登記")
                if aid == "antigravity" and folder != dirs[0]:
                    skills(folder / "config/skills")
                    for name in scan.json_mcp_names(folder / "config/mcp_config.json"):
                        add(name, "已登記")
            except (OSError, ValueError, AttributeError, TypeError):
                partial = True
        if aid != "codex":
            servers = scan.mcp_names(aid, home, state)
            if isinstance(servers, list):
                for name in servers:
                    add(name, "已登記")
            else:
                partial = True
    commands = set(catalog["policy"].get("commands", []))
    commands.update(t for t, card in catalog["cards"].items() if card.get("kind") == "cli")
    for cli in sorted(commands):
        if which(cli):
            add(cli, "可執行")
    return agents, names, partial


def _browser_entry(home, node, which, entry):
    """只查可執行檔及已知入口，不執行 npm 或版本管理器。"""
    if which("chrome-devtools-mcp"):
        return True
    env = os.environ if home == Path.home() else {}
    roaming = Path(env.get("APPDATA") or home / "AppData/Roaming")
    if entry.startswith("%APPDATA%/") and (roaming / entry.removeprefix("%APPDATA%/")).is_file():
        return True
    package = "node_modules/chrome-devtools-mcp/"
    _, marker, script = entry.replace("\\", "/").partition(package)
    if not marker or not script:
        raise ValueError("MCP 套件入口格式不符")
    prefixes = {home / ".npm-global", home / ".local"}
    for key in ("npm_config_prefix", "NPM_CONFIG_PREFIX", "NVM_BIN", "NVM_SYMLINK", "FNM_MULTISHELL_PATH"):
        if env.get(key):
            prefixes.add(Path(env[key]))
    volta = Path(env.get("VOLTA_HOME") or home / ".volta")
    prefixes.add(volta / "tools/image/packages/chrome-devtools-mcp")
    if isinstance(node, (str, os.PathLike)) and Path(node).is_absolute():
        # nvm、fnm 的目前版本由 PATH 決定。兼顧 bin/node 與 Windows node.exe。
        prefixes.update((Path(node).parent, Path(node).resolve().parent))
    prefixes.update(p.parent for p in list(prefixes) if p.name.lower() == "bin")
    return any((base / package / script).is_file()
               for prefix in prefixes if prefix.is_absolute() for base in (prefix, prefix / "lib"))


def _browser_gaps(home, data, which):
    import yaml

    # 依同步器實際使用的參數核對入口，不能只看 chrome_devtools 已登記。
    config = yaml.safe_load(collector.read_utf8(data / "mcp" / "servers.yaml"))
    args = config["servers"]["chrome_devtools"]["args"]
    entry = next((arg for arg in args if isinstance(arg, str) and "node_modules/chrome-devtools-mcp/" in arg), None)
    if not entry:
        raise ValueError("缺少 MCP 套件入口設定")
    node = which("node")
    missing = [] if node else ["Node.js"]
    if not _browser_entry(home, node, which, entry):
        missing.append("MCP 套件入口")
    return missing


def _normal(name):
    return name.casefold().replace("_", "-")


def _evidence(card):
    return _key(json.dumps([card.get(k) for k in ("status", "reason", "summary", "decided_at", "trial_until",
                                                  "works_with", "compatible_agents", "slots")], default=str))


def _reason(card):
    date = card.get("decided_at", "")
    reason = str(card.get("reason") or card.get("trigger_when") or card.get("summary") or "依名冊決策").removeprefix(date).strip()
    return f"{date} {reason.split('。')[0].split('；')[0]}。"


def decide(catalog, names, gaps, today):
    """卡片定用途，精確代號才套用決策。提示詞只供比較，不據此汰換。"""
    import kit

    cards = catalog.get("cards") or {i["id"]: i for i in catalog["items"]}
    policy = catalog.get("policy", {})
    aliases, hints = policy.get("aliases", {}), policy.get("hints", {})
    agents = catalog.get("agents")
    present, rows, possible = {}, [], set()
    for name in sorted(names, key=str.casefold):
        flags = names[name] if isinstance(names, dict) else {"找到技能"}
        normal = _normal(name)
        tid = aliases.get(normal, normal)
        if tid in cards:
            present.setdefault(tid, set()).update(flags)
            continue
        slot = next((slot for slot, words in hints.items()
                     if any(f"-{word}-" in f"-{normal}-" for word in words)), "")
        first = slot and slot not in possible
        if flags - {"已停用", "僅快取"}:
            possible.add(slot)
        inactive = flags <= {"已停用", "僅快取"}
        # 舊版的 local/browser 保留相同識別碼與保留現狀的語意，畫面明示尚未比較。
        hold = first and slot == "browser" and not inactive
        rows.append({"id": "local/" + (slot if first else _key(name)), "name": name, "slots": [slot] if slot else [],
                     "action": "cached" if flags == {"僅快取"} else "inactive" if inactive else "keep" if hold else "compare",
                     "unrated": True, "state": "、".join(sorted(flags)),
                     "reason": "未確認啟用，還沒比過。" if inactive else "用途待比較。" + COMPARE})

    def supported(c):
        return agents is None or bool(agents.intersection(kit.normalize_agent_ids(
            c.get("works_with") or ["claude", "codex", "antigravity"])))

    defaults = {slot: tid for tid, c in cards.items() if c["status"] == "default" and c.get("decided_at")
                and supported(c) for slot in c["slots"]}
    active = {tid for tid, flags in present.items() if flags - {"已停用", "僅快取"}}
    groups = {}
    for tid in sorted(active):
        for slot in cards[tid]["slots"]:
            groups.setdefault(slot, []).append(tid)

    for tid, c in sorted(cards.items()):
        slots, status, flags = c["slots"], c["status"], present.get(tid, set())
        date = c.get("decided_at")
        peers = sorted({t for slot in slots for t in groups.get(slot, []) if t != tid
                        and cards[t]["status"] not in ("retired", "rejected", "assess", "pending")})
        preferred = next((defaults[s] for s in slots if s in defaults and defaults[s] != tid), None)
        fallback = next((policy["alternatives"][s] for s in slots if s in policy.get("alternatives", {})), None)
        alternatives = [t for t, alt in cards.items() if set(alt["slots"]).intersection(slots)
                        and alt["status"] == "on_demand" and alt.get("decided_at") and supported(alt)]
        replacement = preferred or fallback or "、".join(sorted(alternatives)) or "助手內建功能"
        pair = policy.get("on_demand_pairs", {}).get(tid, {})
        task = next((policy["tasks"][s] for s in slots if s in policy.get("tasks", {})), "")
        browser = tid == "chrome-devtools-mcp"
        inactive = flags and tid not in active
        missing = browser and gaps and (tid in active or "Node.js" in gaps)
        expired = c.get("trial_until") and str(c["trial_until"]) <= today
        if flags == {"僅快取"}:
            action, reason = "cached", "未確認啟用。"
            if status in ("rejected", "retired") and date and c.get("reason"):
                reason += "若仍啟用，建議停用。" + _reason(c) + f"替代可用 {replacement}。"
        elif inactive and not (browser and flags == {"已停用"}):
            action, reason = "inactive", "未見啟用，無須重複停用。"
        elif tid in active:
            if status in ("rejected", "retired") and date and c.get("reason"):
                action, reason = "disable", _reason(c) + f"替代可用 {replacement}。"
            elif missing:
                action, reason = "skip", "已登記，缺少 " + "、".join(gaps) + "，目前無法按預設設定啟動。"
            elif not date or not supported(c) or expired or status in ("assess", "pending", "rejected", "retired"):
                action, reason = "compare", ("目前助手不在相容清單。" if not supported(c) else "") + COMPARE
            elif (preferred in peers and status == "on_demand" and pair.get("keep") == preferred
                  and pair.get("decision") == date):
                action, reason = "disable", f"日常保留 {preferred}，本項停用常駐，按需再開。" + _reason(c)
            elif peers and status != "default":
                action, reason = "compare", f"與 {'、'.join(peers)} 用途重疊。" + COMPARE
            else:
                action = "keep"
                reason = f"{date} " + {"default": "名冊預設", "on_demand": "按需留用", "trial": "試用中"}[status] + "。"
                if peers:
                    reason += "同用途另有 " + "、".join(peers) + "。"
        else:
            relevant = [s for s in slots if s in catalog.get("relevant", {})]
            marker = c.get("recommended_reason") or (catalog["relevant"][relevant[0]] if relevant else "")
            if (not (marker or relevant) or not supported(c) or tid in catalog.get("off", set())
                    or not date or status not in ("default", "trial", "on_demand") or peers
                    or (preferred and status != "default")):
                continue
            if missing:
                action, reason = "skip", "缺少 " + "、".join(gaps) + "，目前無法按預設設定啟動。"
            elif expired:
                action, reason = "skip", "試用已到期，等重新評估。"
            elif possible.intersection(slots):
                action, reason = "skip", "本機另有待比較的工具，先核對同一任務。"
            else:
                action, reason = "try", f"{date} " + (f"參考 {marker}" if marker else "提交前檢查機密") + "。" + task
        rows.append({"id": tid, "name": tid if flags else c["name"], "action": action, "reason": reason,
                     "state": "、".join(sorted(flags)), "slots": slots, "evidence": _evidence(c)})
    return sorted(rows, key=lambda r: list(LABELS).index(r["action"]))


def _controls(rows, home, state):
    import plugin_flags

    for row in rows:
        if row["action"] not in ("disable", "inactive") or row["id"].startswith("local/"):
            continue
        toggle = plugin_flags.available(home, state, row["id"])
        if toggle == "undo" or (toggle == "disable" and row["action"] == "disable"):
            row["toggle"] = toggle
            if toggle == "undo" and row["action"] != "inactive":
                row["reason"] += "外掛已停用，其他入口仍可見。復原只會重開外掛。"
        elif row["action"] == "disable":
            row["reason"] += "請手動到助手的外掛或工具設定關閉此項。若只找到技能目錄，停止呼叫即可，保留檔案。"


def _snapshot(rows):
    # 只保存名冊代號、結論與比對摘要，不把個人 Skill 名稱、專案路徑寫進週報。
    return {r["id"]: [r["action"], _key(json.dumps(r, sort_keys=True))] for r in rows}


def _changes(before, after):
    changes = []
    for tid in sorted(set(before) | set(after)):
        if before.get(tid) == after.get(tid):
            continue
        old, new = (LABELS.get(d.get(tid, [None])[0], "未列入") for d in (before, after))
        name = "現有工具" if tid.startswith("local/") else tid
        changes.append(f"{name} · " + (f"{old} → {new}" if old != new else f"依據更新，仍建議{new}"))
    return changes


def _load(path, now):
    try:
        doc = json.loads(collector.read_utf8(path))
        history = {}
        for key, row in doc["history"].items():
            if datetime.fromisoformat(row["checked"]) > now:
                continue
            if not isinstance(row["changes"], list) or not all(isinstance(c, str) for c in row["changes"]):
                continue
            if all(isinstance(v, list) and len(v) == 2 and v[0] in LABELS for v in row["snapshot"].values()):
                history[key] = row
        if isinstance(doc["project"], str):
            return doc["project"], history
    except (FileNotFoundError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return "", {}


def review(home, state, data, which, *, project=None, now=None, background=False, include_gui=False, last_good=None,
           fetch=None, compare_id=None):
    """首次建立基準，七天後才輪替。平常開頁仍顯示現況，不延後下次週檢。"""
    import kit
    import scan
    import yaml

    now = now or datetime.now(UTC)
    path = collector.cockpit_dir(state) / "recommendations.json"
    if background and not path.is_file():
        return None  # 尚未在本機開過建議，不啟動巡檢
    with collector.file_lock(path.with_suffix(".lock")):
        previous, history = _load(path, now)
        prior = history.get(previous)
        if background and prior and now < datetime.fromisoformat(prior["checked"]) + WEEK:
            return None
        projects = _projects(home, state)
        if project is not None and project not in projects:
            raise ValueError("找不到這個專案，請重整後再選。")
        selected = project or previous
        if selected not in projects:
            selected = next(iter(projects), "")
        _, folder = projects.get(selected, ("", None))
        prior = history.get(selected)
        due = not prior or now >= datetime.fromisoformat(prior["checked"]) + WEEK
        try:
            catalog = kit.build_workbench_catalog(state, data, project_files=scan.project_names(folder),
                                                  available_agents=set(), require_valid=True, for_advice=True)
            agents, names, partial = _inventory(home, state, folder, which, catalog, include_gui=include_gui)
            catalog["agents"] = set(agents)
            source, enabled = public_roster.resolve(catalog, data, state, now.date(), due and prior is not None and not partial, fetch)
            rows = decide(catalog, names, _browser_gaps(home, data, which), now.date().isoformat())
            # 保留與當前專案無關、僅登記且無法啟動的項目，另列為盤點資料。
            registered = [r for r in rows if r["state"] == "已登記" and r["action"] == "skip"
                          and not set(r["slots"]).intersection(catalog["relevant"])]
            rows = [r for r in rows if r not in registered]
            for row in rows + registered:
                row["purposes"] = [catalog["slots"][s]["name"] for s in row["slots"] if s in catalog["slots"]]
            _controls(rows, home, state)
            # Preserve the legacy library result, but never advertise an unrated tool as a winner.
            panel_rows = [{**r, "action": "compare"} if r.get("unrated") and r["action"] == "keep"
                          else r for r in rows]
            if include_gui:
                rows = panel_rows
        except (yaml.YAMLError, OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, RecursionError):
            # YAML 例外可能夾帶路徑與設定內容。失敗時不寫入，也不可顯示別的專案的結果。
            warning = "工具名冊或 MCP 設定無法讀取，請檢查後重試。"
            if last_good is not None and selected in last_good:
                return {**last_good[selected], "partial": True, "warning": warning + "目前顯示上次的建議。"}
            raise ValueError(warning) from None
        if due and not partial:
            snapshot = _snapshot(panel_rows)
            changes = _changes(prior["snapshot"], snapshot) if prior else []
            evidence = {k: _evidence(c) for k, c in catalog["cards"].items()}
            if prior and prior.get("evidence"):
                for tid, digest in evidence.items():
                    if digest != prior["evidence"].get(tid) and (tid in snapshot or tid in prior["snapshot"]):
                        new = next((r for r in rows if r["id"] == tid), None)
                        reason = new["reason"] if new else _reason(catalog["cards"][tid])
                        changes.append(f"{tid} · 名冊改判依據 {reason}")
            prior = {"checked": now.isoformat(), "snapshot": snapshot, "changes": changes,
                     "compared": bool(prior), "evidence": evidence}
        if not partial and (due or previous != selected):
            # 切換專案保留原本的週期，只保留最近查看的 32 份摘要。
            history.pop(selected, None)
            history[selected] = prior
            doc = {"project": selected, "history": dict(list(history.items())[-32:])}
            collector.write_utf8_atomic(path, json.dumps(doc, ensure_ascii=False))
        checked = prior["checked"] if prior else None
        result = {
            "source": source, "updates_enabled": enabled,
            "agents": list(agents.values()), "project": selected,
            "projects": [{"id": key, "name": value[0]} for key, value in projects.items()],
            "rows": rows, "registered": registered, "partial": partial, "checked": checked,
            "next": (datetime.fromisoformat(checked) + WEEK).isoformat() if checked else None,
            "changes": prior["changes"] if prior else [], "compared": bool(prior and prior.get("compared")),
        }
        if compare_id is not None and not partial:
            import eval_peers

            row = next((r for r in rows if r["id"] == compare_id), None)
            if not row or (not row.get("unrated") and row["action"] != "compare"):
                raise ValueError("項目已變動，請重新檢查。")
            result["comparison"] = eval_peers.compare(row, catalog)
            return result
        if last_good is not None and not partial:
            last_good.pop(selected, None)
            last_good[selected] = result
            if len(last_good) > 32:
                last_good.pop(next(iter(last_good)))
        return result
