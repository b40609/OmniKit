"""推薦專用。只翻轉唯一可定位的既有外掛布林，不序列化設定、不碰解除安裝。"""
import hashlib
import json
import re
import tomllib

import homes


def _parse(raw, claude):
    text = raw.decode("utf-8-sig")
    return json.loads(text) if claude else tomllib.loads(text)


def _target(home, tid):
    if not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", tid):
        raise ValueError("工具代號無效")
    targets = []
    found = homes.discover(home)
    for aid, filename in (("claude-code", "settings.json"), ("codex", "config.toml")):
        claude = aid == "claude-code"
        for folder in [home / homes.DEFAULTS[aid], *homes.extra(aid, home, found=found)]:
            path = folder / filename
            if not path.is_file():
                continue
            raw = path.read_bytes()
            doc = _parse(raw, claude)
            for key, value in doc.get("enabledPlugins" if claude else "plugins", {}).items():
                if key.partition("@")[0] != tid:
                    continue
                if path.resolve() != path.absolute() or path.stat().st_nlink != 1:
                    raise ValueError("共用設定需手動處理")
                enabled = value if claude else value.get("enabled")
                if not isinstance(enabled, bool):
                    raise TypeError("沒有明確啟用旗標")
                name = re.escape(key.encode())
                # Stay within one table. Reparse below to reject comments and multiline lookalikes.
                header = rb"(?:\"" + name + rb"\"|'" + name + rb"'|" + name + rb")"
                prefix = (rb'"' + name + rb'"\s*:\s*' if claude else
                          rb"(?m)^(?:\xef\xbb\xbf)?[ \t]*\[plugins\." + header +
                          rb"\][^\n]*\n(?:(?![ \t]*\[)[^\n]*\n)*?[ \t]*enabled\s*=\s*")
                matches = list(re.finditer(prefix + rb"(true|false)\b", raw))
                if len(matches) != 1:
                    raise ValueError("設定無法唯一定位")
                start, end = matches[0].span(1)
                new = raw[:start] + (b"false" if enabled else b"true") + raw[end:]
                if claude:
                    doc["enabledPlugins"][key] = not enabled
                else:
                    doc["plugins"][key]["enabled"] = not enabled
                if _parse(new, claude) != doc:
                    raise ValueError("設定格式不支援安全復原")
                targets.append((path, enabled, raw, new))
    if len(targets) != 1:
        raise ValueError("沒有唯一的外掛設定")
    return targets[0]


def _fingerprint(path, raw):
    return hashlib.sha256(str(path).encode() + b"\0" + raw).hexdigest()


def _plan(home, state, tid):
    path, enabled, raw, new = _target(home, tid)
    receipt = state / "cockpit" / "disabled" / (tid + ".txt")
    if not enabled and (not receipt.is_file() or receipt.read_bytes() != _fingerprint(path, raw).encode()):
        raise ValueError("設定已改動，請手動核對")
    return path, enabled, raw, new, receipt


def available(home, state, tid):
    try:
        return "disable" if _plan(home, state, tid)[1] else "undo"
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        return None


def change(home, state, tid, tier, write):
    try:
        path, enabled, raw, new, receipt = _plan(home, state, tid)
        if tier != ("disabled" if enabled else "undo"):
            raise ValueError
        if enabled:
            write(receipt, _fingerprint(path, new).encode())
        if path.read_bytes() != raw:
            raise ValueError
        write(path, new)
        if not enabled:
            write(receipt, b"")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("設定已變更或無法安全切換，請重新檢查。") from None
    return {"ok": True}
