"""Read-only local suite inventory. Descriptions classify possible peers, never quality."""
from __future__ import annotations

import os
import re
import tomllib
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import autoscan
import autoscan_history as hist
import cachescan
import doctor
import homes
import sync
import tool_usage
import yaml

POLICY = Path(__file__).resolve().parents[2] / "data/tool-purposes.yaml"
IDENT = re.compile(r"[a-zA-Z0-9][\w.-]{0,79}")
ON, OFF, CACHE = "開著", "關著", "只剩快取"
KEEP, STOP, COMPARE, IGNORE = "留著", "建議停用", "值得比一次", "先不管"


def sources(home):
    dirs = autoscan.config_dirs(home, os.environ if homes.is_real_home(home) else {})
    for agent, prefix in homes.DEFAULTS.items():
        roots = dirs[agent]
        seen = {homes.canonical(x[0] if isinstance(x, tuple) else x) for x in roots}
        for root in home.glob(prefix + "-*"):
            if (root.name == ".claude-mem" or not root.is_dir() or homes.canonical(root) in seen
                    or not any((root / p).is_dir() for p in ("skills", "plugins/cache", "config/skills"))):
                continue
            seen.add(homes.canonical(root))
            roots.append((root, False) if agent == "antigravity" else root)
    if not dirs["codex"] and (home / ".agents/skills").is_dir():
        dirs["codex"].append(home / ".codex")
    return dirs


def switches(folder, agent):
    """Project only plugin and server booleans. Never evaluate command, args or env."""
    if agent == "claude-code":
        path = folder / "settings.json"
        if path.is_file():
            raw = hist.guarded_read_text(path)
            flags = cachescan.top_key(raw, "enabledPlugins", is_text=True) or {}
            for name, enabled in flags.items():
                if isinstance(enabled, bool):
                    yield name.partition("@")[0], enabled, "plugin"
    elif agent == "codex":
        path = folder / "config.toml"
        if not path.is_file():
            return
        # Discard all unrelated fields immediately. Parsing TOML handles quoted keys,
        # multiline strings and inline tables without mistaking examples for switches.
        doc = tomllib.loads(hist.guarded_read_text(path))
        for section, kind in (("plugins", "plugin"), ("mcp_servers", "mcp")):
            for key, spec in doc.get(section, {}).items():
                enabled = spec.get("enabled", True if kind == "mcp" else None)
                if isinstance(enabled, bool):
                    yield key.partition("@")[0], enabled, kind


def _metadata(path, agent):
    with hist.guarded_open(path) as f:
        text = f.read(32768).decode("utf-8-sig", errors="replace")
    parts = re.split(r"(?m)^---\s*$", text, maxsplit=2)
    meta = yaml.safe_load(parts[1]) if len(parts) == 3 else {}
    desc = " ".join(str(meta.get("description") or "").split())
    manual = meta.get("disable-model-invocation") is True
    if agent == "codex":
        policy = path.parent / "agents/openai.yaml"
        manual = policy.is_file() and (yaml.safe_load(hist.guarded_read_text(policy)) or {}).get(
            "policy", {}).get("allow_implicit_invocation") is False
    return desc, manual


def _suite(name, policy):
    name = policy["aliases"].get(name, name)
    for key, prefixes in policy["series"].items():
        if any(name == p or name.startswith(p + "-") for p in prefixes):
            return key
    return name


def _group(tid, descriptions, policy):
    for label, rules in policy["groups"].items():
        if tid in rules["ids"]:
            return label
    text = " ".join(descriptions).casefold()
    return next((label for label, rules in policy["groups"].items()
                 if any(phrase in text for phrase in rules["text"])), "")


def _inventory(home, dirs, policy):
    rows, aliases, residue = {}, {}, set()
    partial = False

    def add(name, status, kind, path=None):
        nonlocal partial
        if name.startswith(("plugin-install-", "plugin-backup-")):
            residue.add(name)
            return
        if not IDENT.fullmatch(name) or sync.is_omnikit_skill(name):
            return
        tid = _suite(name, policy)
        row = rows.setdefault(tid, {"states": set(), "origins": set(), "skills": {}, "cost": defaultdict(dict),
                                    "descs": set(), "manual": True, "kinds": set(), "names": set()})
        row["states"].add(status)
        row["names"].add(name)
        row["kinds"].add(kind)
        aliases[name] = tid
        if status == ON:
            row["origins"].add(origin)
            if kind != "skill":
                row["manual"] = False
        if path is None:
            return
        child = path.parent.name
        if not IDENT.fullmatch(child) or sync.is_omnikit_skill(child):
            return
        try:
            desc, manual = _metadata(path, agent)
        except (ValueError, OSError, AttributeError, yaml.YAMLError, RecursionError):
            desc, manual = "", False
            partial = True
        row["descs"].add(desc)
        if status == ON:
            row["manual"] &= manual and bool(desc)
            aliases[f"{name}:{child}"] = tid
            if child not in aliases or aliases[child] == tid:
                aliases[child] = tid
            else:
                aliases[child] = None
        cost = 0 if status != ON or manual else doctor._est_tokens_str(f"{child}: {desc}") if desc else None
        if status == ON:
            row["cost"][origin][child] = cost
        if child not in row["skills"] or status == ON:
            row["skills"][child] = {"name": child, "chars": len(desc), "tokens": cost, "state": status}

    for agent, roots in dirs.items():
        for index, root in enumerate(roots):
            folder = root[0] if isinstance(root, tuple) else root
            origin = (agent, index)
            flags = {}
            try:
                for name, enabled, kind in switches(folder, agent):
                    status = ON if enabled else OFF
                    add(name, status, kind)
                    if kind == "plugin":
                        flags[name] = status
            except (OSError, ValueError, AttributeError, TypeError):
                partial = True
            locations = [folder / "skills"]
            if agent == "codex":
                locations.append(home / ".agents/skills")
            if agent == "antigravity":
                locations += [folder / part / "skills" for part in ("config", "antigravity", "antigravity-cli")]
                for plugin in (folder / "config/plugins").glob("*"):
                    if plugin.is_dir():
                        add(plugin.name, ON, "plugin")
                        for path in plugin.glob("skills/*/SKILL.md"):
                            add(plugin.name, ON, "plugin", path)
            import skill_trials

            try:
                disabled = skill_trials.disabled_names(agent, folder)
            except (OSError, ValueError, AttributeError, TypeError, KeyError, RecursionError):
                disabled = set()
                partial = True
            for base in locations:
                for path in [*base.glob("*/SKILL.md"), *base.glob("synced/*/*/SKILL.md")]:
                    child = path.parent.name
                    status = flags.get(_suite(child, policy), ON)
                    if agent == "codex":
                        if path in disabled or path.parent in disabled:
                            status = OFF
                    elif child in disabled and (agent == "claude-code" or base == folder / "config/skills"):
                        status = OFF
                    add(child, status, "skill", path)
                for part in base.glob("plugin-*-*"):
                    if part.name.startswith(("plugin-install-", "plugin-backup-")):
                        residue.add(part.name)
            for plugin in (folder / "plugins/cache").glob("*/*"):
                if not plugin.is_dir():
                    continue
                name = plugin.name
                status = flags.get(name, CACHE)
                add(name, status, "plugin")
                if status == ON:
                    for path in plugin.glob("*/skills/*/SKILL.md"):
                        add(name, status, "plugin", path)
    return rows, aliases, sorted(residue), partial


def _counts(calls, verified, today):
    if not calls and not verified:
        return None, None, None
    return sum((today - d).days < 30 for d in calls), len(calls), max(calls).isoformat() if calls else None


def inspect_tools(home, *, consent=False, now=None, policy_path=None):
    now = now or datetime.now().astimezone()
    policy = yaml.safe_load((policy_path or POLICY).read_text(encoding="utf-8-sig"))
    if not isinstance(policy, dict) or not all(isinstance(policy.get(k), dict) and policy[k]
                                               for k in ("aliases", "series", "groups")):
        raise ValueError("用途資料不完整")
    for rules in policy["groups"].values():
        for field in ("ids", "text"):
            if not isinstance(rules[field], list) or not all(isinstance(v, str) and v for v in rules[field]):
                raise ValueError("用途資料格式有誤")
    dirs = sources(home)
    rows, aliases, residue, partial = _inventory(home, dirs, policy)
    hits, complete = tool_usage.summarize(dirs, aliases, now) if consent is True else ({}, set())
    suites = []
    for tid, row in sorted(rows.items()):
        state = next(v for v in (ON, OFF, CACHE) if v in row["states"])
        verified = (not partial and row["manual"] and bool(row["origins"]) and row["origins"] <= complete
                    and all(aliases.get(n) == tid for n in row["names"]))
        n30, n90, last = _counts(hits.get(tid, []), verified, now.date())
        costs = [sum(x.values()) for x in row["cost"].values() if None not in x.values()]
        tokens = max(costs) if costs and len(costs) == len(row["cost"]) else None
        usage = "無法判斷使用情況（無法確認）" if n90 is None else (
            f"近 30 天 {n30} 次、90 天 {n90} 次" + (f"，最後 {last}" if last else ""))
        if n90 and not verified:
            usage += "（僅計可辨識呼叫，無法判斷自動載入）"
        suites.append({"id": tid, "state": state, "states": sorted(row["states"]),
                       "skills": list(row["skills"].values()), "tokens": tokens,
                       "group": _group(tid, row["descs"], policy), "open_count": len(row["origins"]),
                       "calls30": n30, "calls90": n90, "last": last, "usage": usage})

    for row in suites:
        peers = [p for p in suites if row["group"] and p["group"] == row["group"]
                 and p["id"] != row["id"] and p["state"] == ON]
        used = [p["id"] for p in peers if p["calls90"]]
        row["peers"] = [p["id"] for p in peers]
        if row["state"] != ON:
            action, reason = IGNORE, "已關閉，不用處理。" if row["state"] == OFF else "僅有快取，沒有啟用證據。"
        elif row["calls90"]:
            action, reason = KEEP, "有明確的呼叫紀錄。" + row["usage"]
        elif row["calls90"] == 0 and used:
            action, reason = STOP, f"90 天可核對且沒有呼叫，同用途的 {used[0]} 仍有使用。"
        elif peers:
            action, reason = COMPARE, f"與 {peers[0]['id']} 的用途可能重疊，先用同一題比較。"
        else:
            action, reason = IGNORE, "目前沒有可確認的常用替代工具。"
        row.update(action=action, reason=reason)
    ranked = sorted((r for r in suites if r["action"] in (STOP, COMPARE)),
                    key=lambda r: (r["action"] != STOP, -(r["tokens"] or 0), -r["open_count"], r["id"]))
    return {"sets": suites, "top": [r["id"] for r in ranked[:5]], "residue": residue,
            "partial": partial, "consent": consent is True}
