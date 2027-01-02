"""Local, opt-in trials for reviewed standalone skill pairs. Never execute skill text."""
import hashlib
import json
import re
import tomllib
from datetime import date, timedelta
from pathlib import Path

import autoscan_history as hist
import kit

# Official formats: developers.openai.com/codex/skills, code.claude.com/docs/en/skills,
# antigravity.google/docs/customization-discovery (top-level exclude, not entries).
CONFIG = {"codex": "config.toml", "claude-code": "settings.json", "antigravity": "config/skills.json"}
LABEL = {"codex": "Codex", "claude-code": "Claude Code", "antigravity": "Antigravity"}
# Full-text review: both cover search_skills, cloud_browse_skills and import_skill.
# The latter also executes delegated work. Re-review either document after any edit.
REVIEWS = [{
    "id": "skill-discovery", "keeper": "delegate-task",
    "loss": "少了只找技能、不交辦的專用入口。接手者也能搜尋及匯入 OpenSpace 技能。",
    "hashes": ["ba52cb7778dbb38e800b15e9304b48282d925f19dc087be04b2db66437ffdb97",
               "da0e70bb33d7e6b4f2958f9e68eaf9d50fe7f7c52661d5c20ee015cc66b3f063"],
}]
ERRORS = (ValueError, OSError, AttributeError, TypeError, RecursionError, KeyError, IndexError)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _read(path):
    with hist.guarded_open(path) as stream:
        return stream.read()


def _hash(path):
    return digest(hist.guarded_read_text(path).replace("\r\n", "\n").encode())


def _roots(home):
    import tool_priorities

    for agent, roots in tool_priorities.sources(home).items():
        for root in roots:
            folder = root[0] if isinstance(root, tuple) else root
            paths = [folder / "skills"]
            if agent == "codex":
                paths.append(home / ".agents/skills")
            if agent == "antigravity":
                paths.extend(folder / sub / "skills" for sub in ("config", "antigravity", "antigravity-cli"))
            yield agent, folder, paths


def _references(home, roots, name, projects):
    term = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", re.IGNORECASE | re.ASCII)
    files = set()
    for root in [home, *projects, Path(__file__).resolve().parents[2], *(r for _, r, _ in roots)]:
        files.update(root / n for n in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "AGENTS.override.md"))
        for sub in ("rules", ".claude/rules", ".codex/rules", "config/rules", "data/rules", ".agents/rules", "antigravity/rules"):
            files.update(p for p in (root / sub).rglob("*") if p.suffix in (".md", ".mdc", ".rules", ".yaml", ".yml"))
    for project in projects:
        for sub in (".agents", ".claude", ".codex", ".gemini"):
            files.update((project / sub / "skills").rglob("SKILL.md"))
    for _, root, bases in roots:
        for base in [*bases, root / "plugins/cache", root / "config/plugins"]:
            files.update(base.rglob("SKILL.md"))
    for path in files:
        if path.is_file() and path.parent.name != name and term.search(hist.guarded_read_text(path)):
            return True
    return False


def disabled_names(agent, folder):
    cfg = folder / CONFIG[agent]
    if not cfg.is_file():
        return set()
    text = hist.guarded_read_text(cfg)
    if agent == "codex":
        entries = tomllib.loads(text).get("skills", {}).get("config", [])
        return {Path(x["path"]) for x in entries if x.get("enabled") is False}
    if agent == "antigravity":
        return set(json.loads(text).get("exclude", []))
    import cachescan

    switches = cachescan.top_key(text, "skillOverrides", is_text=True) or {}
    return {k for k, v in switches.items() if v == "off"}


def _disabled(doc, agent, path):
    name = path.parent.name
    if agent == "claude-code":
        return doc.get("skillOverrides", {}).get(name) == "off"
    if agent == "antigravity":
        return name in doc.get("exclude", [])
    return any(x.get("enabled") is False and Path(x["path"]) in (path, path.parent)
               for x in doc.get("skills", {}).get("config", []))


def _flip(raw, pattern, replacement, expected, parse):
    # A matching string in a comment, another table or a nested object must not change.
    for match in re.finditer(pattern, raw):
        start, end = match.span(1)
        after = raw[:start] + replacement + raw[end:]
        if parse(after.decode("utf-8-sig")) == expected:
            return after, start, len(replacement), raw[start:end].decode()
    raise ValueError


def _patch(agent, raw, path, keeper):
    """Insert only the switch. Validate the parsed result before returning an inverse byte range."""
    text = raw.decode("utf-8-sig")
    parse = tomllib.loads if agent == "codex" else json.loads
    doc = parse(text)
    if any(_disabled(doc, agent, p) for p in (path, keeper)):
        raise ValueError
    name = path.parent.name
    if agent == "codex":
        entries = doc.setdefault("skills", {}).setdefault("config", [])
        existing = [x for x in entries if Path(x["path"]) in (path, path.parent)]
        if len(existing) == 1 and existing[0].get("enabled") is True:
            existing[0]["enabled"] = False
            return _flip(raw, rb"(?m)^\s*enabled\s*=\s*(true)\b", b"false", doc, parse)
        if existing:
            raise ValueError
        entries.append({"path": str(path), "enabled": False})
        pos = len(raw)
        extra = '\n[[skills.config]]\npath = ' + json.dumps(str(path), ensure_ascii=False) + '\nenabled = false\n'
    else:
        claude = agent == "claude-code"
        key = "skillOverrides" if claude else "exclude"
        item = {name: "off"} if claude else [name]
        if key in doc:
            obj = doc[key]
            if claude and obj.get(name) in ("on", "name-only", "user-invocable-only"):
                obj[name] = "off"
                pattern = re.escape(json.dumps(name).encode()) + rb'\s*:\s*("(?:on|name-only|user-invocable-only)")'
                return _flip(raw, pattern, b'"off"', doc, parse)
            if name in obj:
                raise ValueError
            marker = re.escape(json.dumps(key)) + r"\s*:\s*" + (r"\{" if claude else r"\[")
            found = list(re.finditer(marker, text))
            if len(found) != 1:
                raise ValueError
            offset = found[0].end()
            extra = json.dumps(item)[1:-1] + ("," if obj else "")
            if claude:
                obj.update(item)
            else:
                obj[:0] = item
        else:
            offset = text.index("{") + 1
            extra = json.dumps({key: item})[1:-1] + ("," if doc else "")
            doc[key] = item
        pos = len(raw) - len(text[offset:].encode())
    fragment = extra.encode()
    after = raw[:pos] + fragment + raw[pos:]
    if parse(after.decode("utf-8-sig")) != doc:
        raise ValueError
    return after, pos, len(fragment), ""


def _options(home, state, today, projects):
    roots = list(_roots(home))
    for agent, folder, bases in roots:
        cfg = folder / CONFIG[agent]
        for review in REVIEWS:
            name, keeper = review["id"], review["keeper"]
            key = digest(str(cfg).encode() + b"\0" + name.encode())
            receipt = state / "cockpit/skill-trials" / (key + ".json")
            row = {"key": key, "agent": LABEL[agent], "id": name, "keeper": keeper, "loss": review["loss"],
                       "status": "ready", "blocked": "", "referenced": False}
            try:
                info = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
                if info:
                    due = info["due"]
                    status = "kept" if not due else "due" if due <= today.isoformat() else "paused"
                    row.update(status=status, due=due, started=info["started"])
                    if cfg.is_symlink() or not cfg.resolve().is_relative_to(home.resolve()) or digest(_read(cfg)) != info["after"]:
                        row["blocked"] = "設定已變動，請手動核對，未覆寫。"
                    yield row, cfg, receipt, info, None
                    continue
                pairs = [(b / name / "SKILL.md", b / keeper / "SKILL.md") for b in bases
                         if (b / name / "SKILL.md").is_file() and (b / keeper / "SKILL.md").is_file()]
                if len(pairs) != 1:
                    continue
                path, other = pairs[0]
                if [_hash(path), _hash(other)] != review["hashes"]:
                    continue
                row["referenced"] = _references(home, roots, name, projects)
                if row["referenced"]:
                    row["blocked"] = "其他技能或規則有引用，不試停。"
                elif agent == "antigravity" and any((b / n / "SKILL.md").exists()
                        for b in bases if b != folder / "config/skills" for n in (name, keeper)):
                    row["blocked"] = "這個助手不能單獨停用此來源。"
                elif cfg.is_symlink() or not cfg.is_file() or not cfg.resolve().is_relative_to(home.resolve()):
                    row["blocked"] = "沒有可安全復原的本機設定檔。"
                if row["blocked"]:
                    yield row, cfg, receipt, {}, None
                    continue
                raw = _read(cfg)
                patch = _patch(agent, raw, path, other)
                yield row, cfg, receipt, {}, (raw, *patch)
            except ERRORS:
                row["blocked"] = "無法確認設定或引用，暫不操作。"
                yield row, cfg, receipt, {}, None


def listing(home, state, today=None, *, projects=()):
    return [r for r, *_ in _options(home, state, today or date.today(), projects)]


def change(home, state, key, op, today=None, *, projects=()):
    today = today or date.today()
    with kit.kit_lock(state):
        try:
            for row, cfg, receipt, info, patch in _options(home, state, today, projects):
                if row["key"] != key or row["blocked"]:
                    continue
                due = (today + timedelta(days=14)).isoformat()
                if op == "start" and patch:
                    before, after, pos, length, previous = patch
                    info = {"started": today.isoformat(), "due": due, "before": digest(before),
                                "after": digest(after), "pos": pos, "length": length, "previous": previous}
                    if _read(cfg) != before:
                        raise ValueError
                    kit._atomic_write_bytes(receipt, json.dumps(info).encode())
                    if _read(cfg) != before:
                        raise ValueError
                    kit._atomic_write_bytes(cfg, after)
                elif op == "restore" and info:
                    raw = _read(cfg)
                    pos = info["pos"]
                    original = raw[:pos] + info["previous"].encode() + raw[pos + info["length"]:]
                    if digest(raw) != info["after"] or digest(original) != info["before"]:
                        raise ValueError
                    kit._atomic_write_bytes(cfg, original)
                    kit._atomic_write_bytes(receipt, b"{}")
                elif op in ("extend", "keep") and row["status"] == "due":
                    info["due"] = due if op == "extend" else None
                    kit._atomic_write_bytes(receipt, json.dumps(info).encode())
                else:
                    raise ValueError
                return {"ok": True}
        except ERRORS:
            pass
    raise ValueError("試停條件已改變，請重新檢查。")
