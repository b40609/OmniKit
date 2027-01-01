"""本機工具建議。只比較用途與啟動條件，不執行候選，也不替使用者改設定。"""
from __future__ import annotations

import hashlib
import json
import os
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import collector

WEEK = timedelta(days=7)
# 支援名冊外的常見名稱。只認完整詞，不把「browserless」當成 browser。
SLOTS = {
    "browser": ({"browser", "playwright", "puppeteer", "devtools", "selenium"}, "以同一頁面截圖，核對畫面與主控台錯誤。"),
    "frontend-design": ({"impeccable", "frontend-design", "ui-design"}, "用同一個元件比較手機版排版。"),
    "git-security-gate": ({"gitleaks", "betterleaks", "trufflehog"}, "在範例專案比較提交前掃描結果。"),
    "tool-discovery": ({"claude-code-setup", "claude-automation-recommender"}, "核對它能否指出這個專案缺少的自動化。"),
}
LABELS = {"keep": "保留", "try": "試用", "skip": "先不裝"}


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


def _configured(folder, aid):
    """僅取已啟用的外掛名稱與 Codex MCP 名稱，不回傳設定值。"""
    if aid == "claude-code":
        path = folder / "settings.json"
        doc = json.loads(collector.read_utf8(path)) if path.is_file() else {}
        return {name.split("@")[0] for name, enabled in (doc.get("enabledPlugins") or {}).items() if enabled is True}
    if aid == "codex":
        path = folder / "config.toml"
        doc = tomllib.loads(collector.read_utf8(path)) if path.is_file() else {}
        names = {name.split("@")[0] for name, opt in doc.get("plugins", {}).items()
                 if isinstance(opt, dict) and opt.get("enabled") is True}
        names.update(name for name, opt in doc.get("mcp_servers", {}).items()
                     if isinstance(opt, dict) and opt.get("enabled") is not False)
        return names
    return set()


def _inventory(home, state, project, which, *, include_gui):
    import homes
    import scan

    agents, names, partial = {}, set(), False
    extra = homes.discover(home)
    for aid, label, folders, commands in scan.AGENTS:
        if aid not in scan.SUPPORTED or not scan.agent_evidence(home, folders if include_gui else (), commands, which):
            continue
        agents[aid] = label
        for folder in scan.SKILLS[aid]:
            names.update(scan.names_in(home / folder))
            if project:
                names.update(scan.names_in(project / folder))
        if aid == "antigravity":
            try:
                names.update(scan.antigravity_skills_from_manifest(home, strict=True))
            except (OSError, ValueError, TypeError):
                partial = True
        for folder in [home / homes.DEFAULTS[aid], *homes.extra(aid, home, found=extra)]:
            try:
                names.update(scan.names_in(folder / "skills"))
                names.update(_configured(folder, aid))
                if aid == "claude-code" and folder != home / homes.DEFAULTS[aid]:
                    names.update(scan.json_mcp_names(folder / ".claude.json"))
            except (OSError, ValueError, AttributeError, TypeError):
                partial = True
        if aid != "codex":
            servers = scan.mcp_names(aid, home, state)
            if isinstance(servers, list):
                names.update(servers)
            else:
                partial = True
    for cli in ("gitleaks", "betterleaks", "trufflehog", "playwright", "playwright-cli"):
        if which(cli):
            names.add(cli)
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


def decide(catalog, names, gaps, today):
    """同一用途只提出一個待試方案，名稱相似只提示待比較。"""
    items = catalog["items"]
    matches = {slot: set() for slot in SLOTS}
    for name in names:
        normal = _normal(name)
        for slot, (aliases, _) in SLOTS.items():
            if any(f"-{word}-" in f"-{normal}-" for word in aliases):
                matches[slot].add(name)
        for item in items:
            if normal == item["id"]:
                for slot in item["slots"]:
                    if slot in matches:
                        matches[slot].add(name)

    rows = []
    for slot, (_, task) in SLOTS.items():
        choices = [i for i in items if i["recommended_reason"] and slot in i["slots"]]
        if not choices:
            continue
        choices.sort(key=lambda i: (i["status"] != "default", i["id"]))
        candidate = choices[0]
        current = sorted(matches[slot], key=str.casefold)
        browser = slot == "browser"
        if browser:
            current = [n for n in current if _normal(n) not in {"chrome-devtools", "chrome-devtools-mcp"}]
        exact = next((i for i in choices if any(_normal(n) == i["id"] for n in current)), None)
        if exact:
            candidate = exact
        tid = candidate["id"]
        title = candidate["name"]
        existing = bool(exact) or (browser and any(
            _normal(n) in {"chrome-devtools", "chrome-devtools-mcp"} for n in names
        ))
        if current and not exact:
            rows.append({"id": f"local/{slot}", "name": "、".join(current), "action": "keep",
                         "reason": f"可能與 {title} 用途相同，待比較。" + task})
        if browser and gaps and (existing or "Node.js" in gaps):
            action = "skip"
            reason = ("已登記，" if existing else "") + "缺少 " + "、".join(gaps) + "，目前無法按預設設定啟動。"
        elif candidate["trial_until"] and str(candidate["trial_until"]) <= today:
            action, reason = "skip", "試用已到期，等重新評估。" + task
        elif existing:
            action, reason = "keep", "已在本機找到，無須重裝。" + task
        elif current:
            action, reason = "skip", "先用現有工具完成同一項任務，確認有缺口再試。"
        else:
            action = "try"
            reason = candidate["recommended_reason"] + "。" + task
        rows.append({"id": tid, "name": title, "action": action, "reason": reason,
                     "evidence": _key(json.dumps([candidate[k] for k in
                         ("status", "summary", "decided_at", "trial_until", "compatible_agents")], default=str))})
    return sorted(rows, key=lambda r: list(LABELS).index(r["action"]))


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


def review(home, state, data, which, *, project=None, now=None, background=False, include_gui=False, last_good=None):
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
        agents, names, partial = _inventory(home, state, folder, which, include_gui=include_gui)
        try:
            catalog = kit.build_workbench_catalog(state, data, project_files=scan.project_names(folder),
                                                  available_agents=set(agents), require_valid=True)
            rows = decide(catalog, names, _browser_gaps(home, data, which), now.date().isoformat())
        except (yaml.YAMLError, OSError, KeyError, ValueError, TypeError, AttributeError, IndexError):
            # YAML 例外可能夾帶路徑與設定內容。失敗時不寫入，也不可顯示別的專案的結果。
            warning = "工具名冊或 MCP 設定無法讀取，請檢查後重試。"
            if last_good is not None and selected in last_good:
                return {**last_good[selected], "partial": True, "warning": warning + "目前顯示上次的建議。"}
            raise ValueError(warning) from None
        prior = history.get(selected)
        due = not prior or now >= datetime.fromisoformat(prior["checked"]) + WEEK
        if due and not partial:
            snapshot = _snapshot(rows)
            changes = _changes(prior["snapshot"], snapshot) if prior else []
            prior = {"checked": now.isoformat(), "snapshot": snapshot, "changes": changes, "compared": bool(prior)}
        if not partial and (due or previous != selected):
            # 切換專案保留原本的週期，只保留最近查看的 32 份摘要。
            history.pop(selected, None)
            history[selected] = prior
            doc = {"project": selected, "history": dict(list(history.items())[-32:])}
            collector.write_utf8_atomic(path, json.dumps(doc, ensure_ascii=False))
        checked = prior["checked"] if prior else None
        result = {
            "agents": list(agents.values()), "project": selected,
            "projects": [{"id": key, "name": value[0]} for key, value in projects.items()],
            "rows": rows, "partial": partial, "checked": checked,
            "next": (datetime.fromisoformat(checked) + WEEK).isoformat() if checked else None,
            "changes": prior["changes"] if prior else [], "compared": bool(prior and prior.get("compared")),
        }
        if last_good is not None and not partial:
            last_good.pop(selected, None)
            last_good[selected] = result
            if len(last_good) > 32:
                last_good.pop(next(iter(last_good)))
        return result
