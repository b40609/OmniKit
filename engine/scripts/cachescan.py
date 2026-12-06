# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""T3 與本地 CLI 快取白名單安全掃描器（Routing v4 PR-1 共用原語）。

設計鐵律：
1. 嚴禁對整個快取檔做 `json.loads()`：非白名單頂層鍵（如 `auth`、`token`、`cookie`、`secret`、`key`）
   僅逐字元驗語法並跳過，不建立任何 Python 字串或物件。
2. 錯誤訊息固定、絕不夾帶檔案原文，且不在 `except` 內拋新例外（避免 `__context__` 留存帶整份檔案的
   `JSONDecodeError`）。
3. 對抽取出的 `models` 陣列執行第二層白名單投影，剔除巢狀物件內可能夾帶的任何敏感欄位。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

T3_CACHE_MAX_BYTES = 4 * 1024 * 1024  # 供應商快取正常只有幾 KB；超過就不讀
_JSON_WS = " \t\r\n"
_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_JSON_ESCAPES = '"\\/bfnrt'
_JSON_HEX = "0123456789abcdefABCDEF"
_JSON_MAX_DEPTH = 256

_T3_MODEL_TOP_KEYS = frozenset({"instanceId", "driver", "enabled", "checkedAt", "models"})
_CODEX_MODEL_TOP_KEYS = frozenset({"fetched_at", "models"})


class CacheFormatError(ValueError):
    """快取格式不對。訊息固定、不含檔案內容（auth 等敏感區塊絕不經由例外帶出去）。"""


def _skip_ws(text: str, i: int) -> int:
    while i < len(text) and text[i] in _JSON_WS:
        i += 1
    return i


def _skip_json_string(text: str, i: int) -> int:
    """嚴格驗一個 JSON 字串（跳脫序列、不能有未跳脫的控制字元），回傳結束後的位置。不建立物件。"""
    n = len(text)
    i += 1
    while i < n:
        ch = text[i]
        if ch == '"':
            return i + 1
        if ch == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "u":
                if len(text[i + 2:i + 6]) != 4 or any(h not in _JSON_HEX for h in text[i + 2:i + 6]):
                    raise CacheFormatError("快取裡有不合法的 \\u 跳脫")
                i += 6
                continue
            if not nxt or nxt not in _JSON_ESCAPES:
                raise CacheFormatError("快取裡有不合法的跳脫字元")
            i += 2
            continue
        if ord(ch) < 0x20:
            raise CacheFormatError("快取的字串裡有未跳脫的控制字元")
        i += 1
    raise CacheFormatError("快取裡有沒結束的字串")


def _skip_json_value(text: str, i: int, depth: int = 0) -> int:
    """從 text[i] 嚴格驗並跳過一個 JSON 值，回傳它結束後的位置。只掃字元、不建立任何物件。"""
    n = len(text)
    if depth > _JSON_MAX_DEPTH:
        raise CacheFormatError("快取的巢狀層數太深")
    if i >= n:
        raise CacheFormatError("快取在值的位置提早結束")
    c = text[i]
    if c == '"':
        return _skip_json_string(text, i)
    if c in "{[":
        close = "}" if c == "{" else "]"
        i = _skip_ws(text, i + 1)
        if i < n and text[i] == close:
            return i + 1
        while True:
            if c == "{":
                if i >= n or text[i] != '"':
                    raise CacheFormatError("快取的鍵不是字串")
                i = _skip_ws(text, _skip_json_string(text, i))
                if i >= n or text[i] != ":":
                    raise CacheFormatError("快取的鍵後面少了冒號")
                i = _skip_ws(text, i + 1)
            i = _skip_ws(text, _skip_json_value(text, i, depth + 1))
            if i < n and text[i] == ",":
                i = _skip_ws(text, i + 1)
                continue
            if i < n and text[i] == close:
                return i + 1
            raise CacheFormatError("快取裡有沒結束的物件或陣列")
    for lit in ("true", "false", "null"):
        if text.startswith(lit, i):
            return i + len(lit)
    m = _JSON_NUMBER_RE.match(text, i)
    if not m:
        raise CacheFormatError("快取裡有看不懂的值")
    return m.end()


def _json_key_name(token: str) -> str:
    """頂層鍵的解碼後名稱（等價的 \\u 跳脫寫法也要認得）。鍵本身已驗過語法；沒有跳脫就直接去引號。"""
    if "\\" not in token:
        return token[1:-1]
    bad, name = False, None
    try:
        name = json.loads(token)
    except ValueError:
        bad = True
    if bad or not isinstance(name, str):
        raise CacheFormatError("快取的鍵不是合法的 JSON 字串")
    return name


def top_keys(
    source: Path | str,
    keys: set[str] | frozenset[str],
    *,
    is_text: bool = False,
    max_bytes: int = T3_CACHE_MAX_BYTES,
) -> dict[str, Any] | None:
    """只解析 JSON 頂層鍵名落在 `keys` 內的值；其餘鍵（如 auth）僅掃字元不解碼。

    頂層不是物件回傳 None；格式壞掉或尾端有多餘內容丟出 CacheFormatError（訊息固定不含檔案內容）。
    """
    if is_text:
        text = str(source)
        if len(text.encode("utf-8")) > max_bytes:
            raise CacheFormatError("快取檔太大，不讀")
    else:
        path = Path(source)
        if path.stat().st_size > max_bytes:
            raise CacheFormatError("快取檔太大，不讀")
        raw = path.read_bytes()
        bad_utf8, text = False, ""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            bad_utf8 = True  # 不在 except 內 raise，避免 __context__ 夾帶含檔案原始位元組的 UnicodeDecodeError.object
        if bad_utf8:
            raise CacheFormatError("快取檔不是合法的 UTF-8")
    text = text.removeprefix("\ufeff")
    i = _skip_ws(text, 0)
    if i >= len(text) or text[i] != "{":
        return None
    i = _skip_ws(text, i + 1)
    if i < len(text) and text[i] == "}":
        if _skip_ws(text, i + 1) != len(text):
            raise CacheFormatError("快取的頂層物件後面還有多餘內容")
        return {}
    wanted = set(keys)
    dec = json.JSONDecoder()
    out: dict[str, Any] = {}
    while True:
        if i >= len(text) or text[i] != '"':
            raise CacheFormatError("快取的鍵不是字串")
        key_end = _skip_json_string(text, i)
        kname = _json_key_name(text[i:key_end])
        i = _skip_ws(text, key_end)
        if i >= len(text) or text[i] != ":":
            raise CacheFormatError("快取的鍵後面少了冒號")
        i = _skip_ws(text, i + 1)
        if kname in wanted:
            end = _skip_json_value(text, i)  # 先嚴格驗語法（json 預設收 NaN／Infinity）
            bad, val, used = False, None, -1
            try:
                val, used = dec.raw_decode(text[:end], i)
            except ValueError:
                bad = True  # 不在 except 內 raise，免得 __context__ 夾帶含全文的 JSONDecodeError
            if bad or used != end:
                raise CacheFormatError("快取的白名單欄位不是合法的 JSON")
            out[kname] = val  # 重複鍵與 json.loads 一致取最後一個
            i = _skip_ws(text, end)
        else:
            i = _skip_ws(text, _skip_json_value(text, i))
        if i < len(text) and text[i] == ",":
            i = _skip_ws(text, i + 1)
            continue
        if i < len(text) and text[i] == "}":
            if _skip_ws(text, i + 1) != len(text):
                raise CacheFormatError("快取的頂層物件後面還有多餘內容")
            return out
        raise CacheFormatError("快取的頂層物件格式不對")


def top_key(
    source: Path | str,
    key: str,
    *,
    is_text: bool = False,
    max_bytes: int = T3_CACHE_MAX_BYTES,
) -> Any:
    """只解析單一頂層鍵的值；頂層非物件或缺少該鍵回傳 None。"""
    got = top_keys(source, {key}, is_text=is_text, max_bytes=max_bytes)
    if not isinstance(got, dict) or key not in got:
        return None
    return got[key]


SAFE_CURRENT_VALUE_TYPES = frozenset({"select", "enum", "boolean", "toggle"})
SAFE_CURRENT_VALUE_IDS = frozenset({
    "effort",
    "thought_level",
    "reasoningEffort",
    "reasoning_effort",
    "variant",
    "serviceTier",
})


def _project_option_descriptor(raw: Any) -> dict[str, Any] | None:
    """白名單投影單一 optionDescriptor，剔除任何非白名單屬性（如 apiKey／auth／secret）
    與自由文字型欄位的 currentValue，避免使用者設定值外洩。"""
    if not isinstance(raw, dict):
        return None
    oid = raw.get("id")
    if not isinstance(oid, str) or not oid.strip():
        return None
    clean_id = oid.strip()
    entry: dict[str, Any] = {"id": clean_id}
    for k in ("label", "type", "role"):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            entry[k] = v.strip()
    opts_raw = raw.get("options")
    if isinstance(opts_raw, list):
        opts: list[dict[str, Any]] = []
        default_val: str | bool | None = None
        for o in opts_raw:
            if not isinstance(o, dict):
                continue
            ov = o.get("id")
            if not isinstance(ov, (str, bool)):
                continue
            o_proj: dict[str, Any] = {"id": ov}
            if isinstance(o.get("label"), str) and o["label"].strip():
                o_proj["label"] = o["label"].strip()
            if isinstance(o.get("isDefault"), bool) and o["isDefault"]:
                o_proj["isDefault"] = True
                default_val = ov
            opts.append(o_proj)
        if opts:
            entry["options"] = opts
            entry["values"] = [o["id"] for o in opts]
        if default_val is not None:
            entry["default"] = default_val
    elif isinstance(raw.get("values"), list):
        vals = [v for v in raw["values"] if isinstance(v, (str, bool))]
        if vals:
            entry["values"] = vals
        if isinstance(raw.get("default"), (str, bool)):
            entry["default"] = raw["default"]
    cv = raw.get("currentValue")
    allowed_vals = set(entry.get("values") or [])
    if isinstance(cv, bool):
        entry["currentValue"] = cv
    elif isinstance(cv, str):
        otype = str(entry.get("type") or "").lower()
        if (otype in SAFE_CURRENT_VALUE_TYPES and cv in allowed_vals) or (
            clean_id in SAFE_CURRENT_VALUE_IDS and (not allowed_vals or cv in allowed_vals)
        ):
            entry["currentValue"] = cv
    return entry


def project_t3_cache_models(
    source: Path | str,
    *,
    is_text: bool = False,
    max_bytes: int = T3_CACHE_MAX_BYTES,
) -> dict[str, Any] | None:
    """從 T3 供應商快取檔安全投影實例基本欄位與模型／選項清單（雙層白名單，絕不攜帶敏感資料）。"""
    raw = top_keys(source, _T3_MODEL_TOP_KEYS, is_text=is_text, max_bytes=max_bytes)
    if not isinstance(raw, dict):
        return None
    models_out: list[dict[str, Any]] = []
    raw_models = raw.get("models")
    if isinstance(raw_models, list):
        for m in raw_models:
            if not isinstance(m, dict):
                continue
            slug = m.get("slug") or m.get("id")
            if not isinstance(slug, str) or not slug.strip():
                continue
            proj: dict[str, Any] = {"id": slug.strip()}
            label = m.get("name") or m.get("label")
            if isinstance(label, str) and label.strip():
                proj["label"] = label.strip()
            caps = m.get("capabilities")
            raw_descs = caps.get("optionDescriptors") if isinstance(caps, dict) else None
            if raw_descs is None and isinstance(m.get("options"), list):
                raw_descs = m.get("options")
            if isinstance(raw_descs, list):
                descs = [d for d in (_project_option_descriptor(x) for x in raw_descs) if d is not None]
                if descs:
                    proj["options"] = descs
            models_out.append(proj)
    out: dict[str, Any] = {"models": models_out}
    for k in ("instanceId", "driver", "checkedAt"):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    return out


def project_codex_models_cache(
    source: Path | str,
    *,
    is_text: bool = False,
    max_bytes: int = T3_CACHE_MAX_BYTES,
) -> dict[str, Any] | None:
    """從無 T3 環境的 ~/.codex/models_cache.json 安全投影模型與支援的 reasoningEffort 清單。"""
    raw = top_keys(source, _CODEX_MODEL_TOP_KEYS, is_text=is_text, max_bytes=max_bytes)
    if not isinstance(raw, dict):
        return None
    models_out: list[dict[str, Any]] = []
    raw_models = raw.get("models")
    if isinstance(raw_models, list):
        for m in raw_models:
            if not isinstance(m, dict):
                continue
            slug = m.get("slug") or m.get("id")
            if not isinstance(slug, str) or not slug.strip():
                continue
            proj: dict[str, Any] = {"id": slug.strip()}
            label = m.get("display_name") or m.get("name")
            if isinstance(label, str) and label.strip():
                proj["label"] = label.strip()
            levels = m.get("supported_reasoning_levels")
            vals: list[str] = []
            if isinstance(levels, list):
                for lv in levels:
                    if isinstance(lv, dict) and isinstance(lv.get("effort"), str) and lv["effort"].strip():
                        vals.append(lv["effort"].strip())
                    elif isinstance(lv, str) and lv.strip():
                        vals.append(lv.strip())
            if vals:
                opt: dict[str, Any] = {"id": "reasoningEffort", "values": vals}
                dval = m.get("default_reasoning_level")
                if isinstance(dval, str) and dval.strip():
                    opt["default"] = dval.strip()
                proj["options"] = [opt]
            models_out.append(proj)
    out: dict[str, Any] = {"models": models_out}
    if isinstance(raw.get("fetched_at"), str) and raw["fetched_at"].strip():
        out["checkedAt"] = raw["fetched_at"].strip()
    return out


def selftest() -> int:
    c1, c2, c3 = "CANARY_TOP_AUTH_9f2a", "CANARY_MODEL_AUTH_7c4b", "CANARY_CAP_APIKEY_3e8d"
    sample = json.dumps({
        "auth": {"accessToken": c1, "refreshToken": c1},
        "instanceId": "cx_demo",
        "driver": "codex",
        "enabled": True,
        "checkedAt": "2026-12-06T00:00:00Z",
        "usageLimits": {"windows": [{"id": "primary", "usedPercent": 12}]},
        "models": [
            {
                "slug": "gpt-6.2-sol",
                "name": "GPT-6.2-Sol",
                "auth": {"bearer": c2},
                "capabilities": {
                    "apiKey": c3,
                    "optionDescriptors": [
                        {
                            "id": "reasoningEffort",
                            "label": "Reasoning",
                            "type": "select",
                            "secret": c3,
                            "options": [
                                {"id": "medium", "label": "Medium", "isDefault": True},
                                {"id": "high", "label": "High", "token": c2},
                            ],
                        },
                        {
                            "id": "serviceTier",
                            "options": [
                                {"id": "default", "label": "Standard"},
                                {"id": "priority", "label": "Fast", "isDefault": True},
                            ],
                            "currentValue": "priority",
                        },
                        {
                            "id": "apiKey",
                            "type": "text",
                            "currentValue": c3,
                        },
                    ],
                },
            }
        ],
    })
    proj = project_t3_cache_models(sample, is_text=True)
    assert proj is not None and proj["instanceId"] == "cx_demo" and len(proj["models"]) == 1
    dumped = json.dumps(proj, ensure_ascii=False)
    for canary in (c1, c2, c3):
        assert canary not in dumped, f"金絲雀外洩：{canary}"
    assert proj["models"][0]["options"][0]["values"] == ["medium", "high"]
    assert proj["models"][0]["options"][0]["default"] == "medium"
    assert proj["models"][0]["options"][1]["default"] == "priority"
    assert proj["models"][0]["options"][1]["currentValue"] == "priority"
    assert "currentValue" not in proj["models"][0]["options"][2]

    # 非合法 UTF-8 位元組快取：統一轉 CacheFormatError 且 __context__ 為 None（不夾帶原始位元組）
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        bad_bin = Path(td) / "bad.json"
        bad_bin.write_bytes(b'{"auth":"' + c1.encode("ascii") + b'\xff\xfe","models":[]}')
        caught_utf8 = None
        try:
            top_keys(bad_bin, {"models"})
        except CacheFormatError as e:
            caught_utf8 = e
        assert caught_utf8 is not None and caught_utf8.__context__ is None
        assert c1 not in str(caught_utf8) and not hasattr(caught_utf8, "object")

    # Unicode 跳脫鍵名等價比對
    esc = '{"auth": "' + c1 + '", "\\u0075sageLimits": {"windows": []}}'
    lim = top_key(esc, "usageLimits", is_text=True)
    assert lim == {"windows": []}

    # 壞格式與尾端多餘字元：錯誤訊息與 __context__ 不得帶出金絲雀
    for bad_txt in (
        '{"auth": "' + c1 + '", "models": [1, 2,]}',
        '{"auth": "' + c1 + '", "models": []} trailing',
        '{"auth": "' + c1 + '", "models": [NaN]}',
    ):
        caught = None
        try:
            project_t3_cache_models(bad_txt, is_text=True)
        except CacheFormatError as e:
            caught = e
        assert caught is not None, f"應丟出 CacheFormatError：{bad_txt}"
        assert c1 not in str(caught) and caught.__context__ is None

    # Codex 本地 models_cache 投影
    cx_local = json.dumps({
        "fetched_at": "2026-12-06T00:00:00Z",
        "auth": c1,
        "models": [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "GPT-6.2-Astra",
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
                "secret": c2,
            }
        ],
    })
    cproj = project_codex_models_cache(cx_local, is_text=True)
    assert cproj is not None and cproj["models"][0]["id"] == "gpt-6.2-astra"
    assert cproj["models"][0]["options"][0]["values"] == ["low", "high", "xhigh"]
    assert cproj["models"][0]["options"][0]["default"] == "low"
    assert c1 not in json.dumps(cproj) and c2 not in json.dumps(cproj)

    print("cachescan.py selftest：全部通過")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T3／CLI 快取白名單安全掃描器")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
