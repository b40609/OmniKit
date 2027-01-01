"""Only explicit calls with event timestamps and stable identifiers. No prompts or arguments leave the parser."""
import json
from collections import defaultdict
from datetime import datetime, timedelta

import autoscan_history as hist


def _events(agent, record):
    if agent == "claude-code" and record.get("type") == "assistant":
        for block in record["message"]["content"]:
            if block.get("type") != "tool_use":
                continue
            name = block["name"]
            yield block.get("id"), name, block.get("input", {}).get("skill") if name == "Skill" else None
    elif agent == "codex" and record.get("type") == "response_item":
        call = record["payload"]
        if call.get("type") in ("function_call", "custom_tool_call"):
            yield call.get("call_id"), call["name"], None
    elif agent == "antigravity" and record.get("type") == "PLANNER_RESPONSE":
        for call in record.get("tool_calls", []):
            yield call.get("id"), call["name"], None


def _match(name, skill, aliases):
    if name == "Skill" and skill:
        return aliases.get(skill) or aliases.get(skill.partition(":")[0])
    if name.startswith("mcp__"):
        server = name.split("__", 2)[1]
        if server.startswith("plugin_"):
            return aliases.get(server[7:].partition("_")[0])
        return aliases.get(server)
    return None


def summarize(sources, aliases, now):
    """A zero is eligible only for explicit Claude skills and 90 observed days per source.

    Call counts are lower bounds. A missing event channel, unreadable line or
    timestamp gap disqualifies negative evidence. Never infer calls from prose.
    """
    hits = defaultdict(list)
    seen = set()
    dates = defaultdict(set)
    incomplete = set()
    start = now.date() - timedelta(days=89)
    for agent, roots in sources.items():
        for index, root in enumerate(roots):
            origin = (agent, index)
            for _, path, _, _ in hist.transcript_files({agent: [root]}, 0):
                try:
                    with hist.guarded_open(path) as stream:
                        for raw in stream:
                            if agent != "claude-code" and b"mcp__" not in raw:
                                continue
                            if agent == "claude-code" and b"tool_use" not in raw and b'"type":"user"' in raw:
                                # Plain user messages provide no call evidence.
                                continue
                            try:
                                record = json.loads(raw)
                                for uid, name, skill in _events(agent, record):
                                    if not isinstance(uid, str) or not uid or not isinstance(name, str):
                                        incomplete.add(origin)
                                        continue
                                    stamp = datetime.fromisoformat(record["timestamp"])
                                    if not stamp.tzinfo or stamp > now:
                                        incomplete.add(origin)
                                        continue
                                    day = stamp.astimezone(now.tzinfo).date()
                                    if day < start:
                                        continue
                                    if name == "Skill" and not isinstance(skill, str):
                                        incomplete.add(origin)
                                        continue
                                    dates[origin].add(day)
                                    target = _match(name, skill, aliases)
                                    if target and (agent, uid) not in seen:
                                        hits[target].append(day)
                                        seen.add((agent, uid))
                            except (TypeError, KeyError, ValueError, AttributeError, RecursionError):
                                incomplete.add(origin)
                except OSError:
                    incomplete.add(origin)
    complete = {source for source, days in dates.items()
                if len(days) == 90 and source[0] == "claude-code" and source not in incomplete}
    return hits, complete
