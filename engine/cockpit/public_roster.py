"""只讀官方公開工具卡。下載內容不進安裝、外掛或指令解析流程。"""
import hashlib
import json
import re
import time
import urllib.request
from datetime import date, timedelta
from http.client import HTTPException

import yaml

from . import collector

INDEX = "https://api.github.com/repos/b40609/OmniKit/contents/data/tools?ref=main"
RAW = "https://raw.githubusercontent.com/b40609/OmniKit/main/data/tools/"
LIMIT = 512 * 1024
INVALID = (OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError, RecursionError, yaml.YAMLError)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url):
    if url != INDEX and not re.fullmatch(re.escape(RAW) + r"[a-z0-9-]+\.yaml", url):
        raise ValueError("只允許官方公開名冊")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(url, timeout=4) as stream:
        data = stream.read(LIMIT + 1)
        if stream.url != url or len(data) > LIMIT:
            raise ValueError
        return data


def set_enabled(state, enabled):
    if type(enabled) is not bool:
        raise ValueError("請指定是否更新公開名冊")
    collector.write_utf8_atomic(collector.cockpit_dir(state) / "public-updates", "on" if enabled else "off")


def _blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def _refresh(fetch, data, cached):
    deadline = time.monotonic() + 10
    index = json.loads(fetch(INDEX))
    if not isinstance(index, list) or not 0 < len(index) < 512:
        raise ValueError
    entries = {}
    for item in index:
        name, sha = item["name"], item["sha"]
        if (item["type"] != "file" or not re.fullmatch(r"[a-z0-9-]+\.yaml", name)
                or not re.fullmatch("[a-f0-9]{40}", sha) or name in entries or time.monotonic() > deadline):
            raise ValueError
        raw = cached.get(name, {}).get("text", "").encode()
        local = data / "tools" / name
        if _blob(raw) != sha and local.is_file() and not local.is_symlink():
            raw = local.read_bytes().replace(b"\r\n", b"\n")
        if _blob(raw) != sha:
            raw = fetch(RAW + name)
        if _blob(raw) != sha or len(raw) > 65536:
            raise ValueError
        entries[name] = {"sha": sha, "text": raw.decode()}
    return entries


def _verify(entries, catalog, today):
    import dispositions
    import validate

    validator = validate.validator("tool.schema.json")
    cards, defaults = {}, set()
    for name, entry in entries.items():
        text = entry["text"]
        if (_blob(text.encode()) != entry["sha"] or len(text) > 65536
                or any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(text))):
            raise ValueError
        doc = yaml.load(text, Loader=validate.Loader)
        if not validator.is_valid(doc) or dispositions.date_problems(doc) or name != doc["id"] + ".yaml":
            raise ValueError
        slots = set(doc["slots"])
        if not slots <= catalog["slots"].keys():
            raise ValueError
        if doc["status"] == "default":
            if defaults & slots:
                raise ValueError
            defaults.update(slots)
        old = catalog["cards"].get(doc["id"], {})
        when = doc.get("decided_at", "")
        if when and date.fromisoformat(when) > today:
            raise ValueError
        if when < old.get("decided_at", ""):
            raise ValueError
        if doc["status"] in ("default", "retired", "rejected") and (not when or not doc.get("reason")):
            raise ValueError
        if old and doc["status"] != old["status"] and when <= old.get("decided_at", ""):
            raise ValueError
        cards[doc["id"]] = {k: doc[k] for k in (
            "id", "name", "kind", "slots", "status", "works_with", "decided_at", "reason", "trial_until"
        ) if k in doc}
    if not catalog["cards"].keys() <= cards.keys():
        raise ValueError
    return cards


def resolve(catalog, data, state, today, due, fetch):
    folder = collector.cockpit_dir(state)
    switch, cache = folder / "public-updates", folder / "public-cards.json"
    try:
        enabled = not switch.exists() or collector.read_utf8(switch) == "on"
    except (ValueError, OSError):
        enabled = False
    local = catalog["cards"]
    stamp = max((c.get("decided_at", "") for c in local.values()), default="")
    source = f"隨附名冊，最近決策 {stamp}"
    entries, last = {}, None
    failed = folder / "public-failure"
    if cache.exists():
        try:
            doc = json.loads(collector.read_utf8(cache))
            checked = date.fromisoformat(doc["checked"])
            if checked > today:
                raise ValueError
            cards = _verify(doc["entries"], catalog, today)
            entries, last = doc["entries"], checked
            catalog["cards"] = cards
            source = f"公開名冊，核對於 {last}"
        except INVALID:
            source = "快取驗證失敗，沿用" + source
    try:
        if enabled and fetch and due and (not last or today >= last + timedelta(days=7)):
            updated = _refresh(fetch, data, entries)
            cards = _verify(updated, catalog, today)
            collector.write_utf8_atomic(cache, json.dumps({"checked": str(today), "entries": updated}))
            catalog["cards"] = cards
            source = f"公開名冊，核對於 {today}"
        elif enabled and failed.exists() and collector.read_utf8(failed) > str(last or ""):
            source = "更新失敗，沿用" + source
    except INVALID:
        try:
            collector.write_utf8_atomic(failed, str(today))
        except OSError:
            pass
        source = "更新失敗，沿用" + source
    return source, enabled
