# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 控制面板：跨專案待挑選樣品與靜態預覽安全託管引擎。

設計原則（對應 L2 跨家調研定案 1A+2A+3A+4A）：
- 零外部依賴（純 Python 標準庫），不改任何專案業務碼，亦相容 .gitignore 產出目錄。
- 雙軌發現：<project>/.omnikit/previews/<pack>/（有 manifest 或 index.html 即收錄）與
  <project>/outputs/<pack>/（僅收錄含 omnikit.preview.json 者），另支援專案選配 omnikit.previews.yaml。
- 單埠同源隔離：所有 /previews/** 回應（含 400/403/404/405/413/501）統一強制 HTTP CSP: sandbox（嚴禁
  allow-same-origin、allow-popups、allow-top-navigation），connect-src 'none' 阻擋 fetch/XHR/WS/beacon
  API 回打與資料外洩（殘餘風險：瀏覽器規範下同分頁頂層導覽 location=... 無法由 CSP 完全攔截，故不應將機密
  資料寫入不受信任預覽 HTML）；預覽路徑強制攜帶 HMAC capability（/previews/<cap>/<pid>/<pack>/...）防止
  任意跨站頁面透過 sandbox iframe 讀取靜態資產或探測專案名；寫死白名單 MIME 表避免 Windows 登錄檔錯標
  .js/.mjs，並依 Sec-Fetch-Dest 精準分流 ES module / SVG 圖片 / 字型 CORS。
- 路徑安全：URL 解碼前後擋反斜線、雙重編碼、空字元、NTFS ADS(:)、尾端點/空白、Windows 裝置保留名與 8.3
  短檔名型樣；逐層 os.path.realpath + os.path.normcase 鎖在專案與預覽包根目錄內（嚴禁把專案根目錄本身當包），
  拒點檔與越界 symlink/junction。
- Agent ↔ 人類雙向閉環：本機拍板原子寫入 omnikit.preview.decision.json（帶遞增 rev 與微秒時間戳，絕不覆蓋
  Agent 產出之 manifest），若 manifest updated_at 晚於上次拍板自動恢復 pending，並提供 CLI preview
  init/list/decision/wait/resolve/reopen 供各家 coding agent 直接消費。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

MANIFEST_FILE = "omnikit.preview.json"
DECISION_FILE = "omnikit.preview.decision.json"
CUSTOM_LIST_FILE = "omnikit.previews.yaml"
SECRET_FILE_NAME = "preview-secret.key"

MAX_PACKS_PER_PROJECT = 20
MAX_ITEMS_PER_PACK = 50
MAX_MANIFEST_BYTES = 256 * 1024
MAX_PREVIEW_FILE_BYTES = 25 * 1024 * 1024
MAX_OPEN_WINDOWS = 10

CAPABILITY_RE = re.compile(r"^[0-9a-f]{24}$")
PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
WIN_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
WIN_SHORTNAME_RE = re.compile(r"^[A-Z0-9_!#$%&'()\-@^`{}]+~\d+(?:\.|$)", re.IGNORECASE)

VALID_KINDS = frozenset({"variants", "before-after", "report", "screenshot-check"})
VALID_STATUSES = frozenset({"pending", "decided", "resolved", "archived"})
VALID_VIEWPORTS = frozenset({"phone", "desktop"})
VALID_ACTIONS = frozenset({"use", "mix", "regenerate", "reject", "acknowledge", "abandoned", "reopen", "archive"})
VALID_LAYOUTS = frozenset({"phone_row", "side_by_side", "desktop_cascade"})
ASSET_CORS_DESTS = frozenset({"script", "style", "font", "image", "audio", "video"})

# 寫死白名單 MIME 表：絕不依賴 Windows 登錄檔 mimetypes.guess_type()，防 .js/.mjs 被標成 text/plain
SAFE_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
DOCUMENT_EXTS = frozenset({".html", ".htm", ".svg"})


class PreviewSecurityError(PermissionError):
    """預覽路徑越界、禁用副檔名或格式不合法（對應 HTTP 400/403）。"""

    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


class PreviewTooLargeError(ValueError):
    """預覽檔案超過單檔上限（對應 HTTP 413）。"""


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    # 帶時區直接轉 UTC；沒帶時區（naive）視為本機時區再轉 UTC（攔截 Windows 1970 前／9999 年 OSError 與 OverflowError）
    try:
        return dt.astimezone(UTC)
    except (OverflowError, OSError, ValueError):
        return None


def load_or_create_preview_secret(state_dir: Path | None, *, fallback_token: str = "") -> bytes:
    """載入或建立持久化預覽 capability 密鑰（跨 Cockpit 重啟不失效；絕不落入公開 repo 或 snapshot.json）。"""
    if state_dir is not None:
        key_path = state_dir / "cockpit" / SECRET_FILE_NAME
        try:
            if key_path.is_file() and not key_path.is_symlink():
                txt = key_path.read_text(encoding="ascii").strip()
                if len(txt) >= 32:
                    return bytes.fromhex(txt) if re.fullmatch(r"[0-9a-fA-F]+", txt) and len(txt) % 2 == 0 else txt.encode("utf-8")
            key_path.parent.mkdir(parents=True, exist_ok=True)
            raw_hex = secrets.token_hex(32)
            fd, tmp_name = tempfile.mkstemp(prefix=".omnikit-pvkey-", suffix=".tmp", dir=str(key_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="ascii") as fh:
                    fh.write(raw_hex + "\n")
                    fh.flush()
                try:
                    os.chmod(tmp_name, 0o600)
                except OSError:
                    pass
                os.replace(tmp_name, key_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return bytes.fromhex(raw_hex)
        except OSError:
            pass
    seed = f"omnikit-preview-cap:{fallback_token or secrets.token_hex(16)}".encode()
    return hashlib.sha256(seed).digest()


def preview_capability(secret: bytes, project_id: str, pack_id: str) -> str:
    """依伺服器密鑰與 (project_id, pack_id) 計算 96-bit 不可猜測 URL capability。"""
    msg = f"{project_id.lower()}\0{pack_id}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]


def inject_capability_url(url: str, cap: str) -> str:
    """將 /previews/<pid>/<pack>/... 轉換為帶 capability 之 /previews/<cap>/<pid>/<pack>/...。"""
    if not url or not url.startswith("/previews/") or not cap:
        return url
    rest = url[len("/previews/"):]
    if rest.startswith(f"{cap}/"):
        return url
    return f"/previews/{cap}/{rest}"


def attach_capabilities(summary: dict[str, Any], secret: bytes) -> dict[str, Any]:
    """回傳注入 URL capability 之新預覽摘要副本（專供 HTTP API 回應，不污染 snapshot.json）。"""
    out_packs: list[dict[str, Any]] = []
    for pk in summary.get("packs") or []:
        cap = preview_capability(secret, str(pk.get("project_id") or ""), str(pk.get("id") or ""))
        new_pk = dict(pk)
        if new_pk.get("index_url"):
            new_pk["index_url"] = inject_capability_url(str(new_pk["index_url"]), cap)
        new_items = []
        for it in pk.get("items") or []:
            nit = dict(it)
            if nit.get("url"):
                nit["url"] = inject_capability_url(str(nit["url"]), cap)
            new_items.append(nit)
        new_pk["items"] = new_items
        out_packs.append(new_pk)
    return {
        "packs": out_packs,
        "pending_count": int(summary.get("pending_count") or 0),
        "total_count": int(summary.get("total_count") or 0),
    }


def _clean_text(val: Any, limit: int = 240) -> str:
    txt = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    return txt[:limit] if len(txt) > limit else txt


def _clean_note(val: Any, limit: int = 2000) -> str:
    txt = str(val or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return txt[:limit] if len(txt) > limit else txt


def _is_within(child: Path, parent: Path) -> bool:
    """大小寫正規化後以 commonpath 驗證 child 是否位於 parent 之內（含相等）。"""
    c_norm = os.path.normcase(os.path.abspath(str(child)))
    p_norm = os.path.normcase(os.path.abspath(str(parent)))
    try:
        return os.path.commonpath([c_norm, p_norm]) == p_norm
    except ValueError:
        return False


def _validate_rel_segments(raw_rel: str) -> list[str]:
    """嚴格驗證 URL 相對路徑：拒反斜線、雙重編碼、控制字元、ADS、點檔、尾端點空白與 Windows 保留名。"""
    if not isinstance(raw_rel, str):
        raise PreviewSecurityError("無效的預覽路徑", status=400)
    raw_low = raw_rel.lower()
    if "\\" in raw_rel or "%5c" in raw_low or "%00" in raw_low or "\x00" in raw_rel:
        raise PreviewSecurityError("預覽路徑包含禁用字元", status=400)

    decoded = unquote(raw_rel)
    if "\\" in decoded or ":" in decoded or "\x00" in decoded:
        raise PreviewSecurityError("預覽路徑包含禁用分隔符或磁碟機符號", status=403)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
        raise PreviewSecurityError("預覽路徑包含控制字元", status=400)

    # 防雙重編碼繞過（如 %252e%252e 或 %255c）
    double_dec = unquote(decoded)
    if double_dec != decoded and ("\\" in double_dec or ".." in double_dec or ":" in double_dec or "\x00" in double_dec):
        raise PreviewSecurityError("預覽路徑疑似雙重編碼穿越", status=403)

    stripped = decoded.strip("/")
    if not stripped:
        return ["index.html"]
    if decoded.endswith("/"):
        stripped = stripped + "/index.html"

    segs = stripped.split("/")
    out: list[str] = []
    for seg in segs:
        if not seg or seg in (".", ".."):
            raise PreviewSecurityError("禁止相對上層或空路徑段", status=403)
        if seg.startswith("."):
            raise PreviewSecurityError("禁止存取隱藏檔或點目錄", status=403)
        if seg.endswith((".", " ")) or seg.startswith(" "):
            raise PreviewSecurityError("禁止尾端點或首尾空白檔名", status=403)
        if WIN_RESERVED_RE.match(seg) or WIN_SHORTNAME_RE.match(seg):
            raise PreviewSecurityError("禁止存取系統保留或短檔名路徑", status=403)
        out.append(seg)
    return out


def safe_resolve_preview_file(project_root: Path, pack_root: Path, raw_rel_path: str) -> tuple[Path, str, bool]:
    """雙重 realpath 與逐層 symlink/junction 驗證，回傳 (檔案真實路徑, MIME, 是否為文件型)。"""
    segs = _validate_rel_segments(raw_rel_path)
    try:
        proj_real = Path(os.path.realpath(project_root, strict=True))
        pack_real = Path(os.path.realpath(pack_root, strict=True))
    except OSError as exc:
        raise FileNotFoundError("找不到預覽目錄") from exc

    if not proj_real.is_dir() or not pack_real.is_dir() or not _is_within(pack_real, proj_real):
        raise PreviewSecurityError("預覽包根目錄超出專案邊界", status=403)

    # 逐層檢查中間每一段：擋透過 symlink 或 Windows NTFS junction 跳出包根目錄
    cur = pack_real
    for seg in segs:
        cur = cur / seg
        try:
            step_real = Path(os.path.realpath(cur, strict=True))
        except OSError as exc:
            raise FileNotFoundError(f"找不到預覽檔案：{'/'.join(segs)}") from exc
        if not _is_within(step_real, pack_real):
            raise PreviewSecurityError("偵測到越界符號連結或目錄聯結", status=403)

    target_real = Path(os.path.realpath(cur, strict=True))
    if not _is_within(target_real, pack_real):
        raise PreviewSecurityError("預覽檔案超出預覽包邊界", status=403)
    if not target_real.is_file():
        raise FileNotFoundError("目標不是一般檔案")

    ext = target_real.suffix.lower()
    mime = SAFE_MIME_TYPES.get(ext)
    if not mime:
        raise PreviewSecurityError(f"不允許託管的預覽副檔名：{ext or '(無)'}", status=403)

    size = target_real.stat().st_size
    if size > MAX_PREVIEW_FILE_BYTES:
        raise PreviewTooLargeError(f"預覽檔案超過 {MAX_PREVIEW_FILE_BYTES // (1024 * 1024)} MB 上限")

    return target_real, mime, (ext in DOCUMENT_EXTS)


def build_preview_headers(
    *,
    is_document: bool,
    is_svg: bool = False,
    pack_url_prefix: str = "",
    cockpit_origin: str = "",
    allow_google_fonts: bool = False,
    req_origin: str = "",
    sec_fetch_dest: str = "",
) -> dict[str, str]:
    """組裝 /previews/** 全狀態碼統一安全標頭（嚴禁 allow-same-origin、connect-src 永為 'none'）。"""
    headers: dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    dest = sec_fetch_dest.strip().lower()
    origin_low = req_origin.strip().lower()

    # SVG 經由 <img> / CSS url() 載入時（Sec-Fetch-Dest 屬資產類）走資產 CORS 分支並保留最嚴格 sandbox CSP；
    # 直接當文件導覽打開（document/iframe/無 dest）才走文件分支（P1-1 修補）
    treat_as_asset = (not is_document) or (is_svg and dest in ASSET_CORS_DESTS)
    if not treat_as_asset:
        headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if pack_url_prefix and cockpit_origin:
            style_extra = " https://fonts.googleapis.com" if allow_google_fonts else ""
            font_extra = " https://fonts.gstatic.com" if allow_google_fonts else ""
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts allow-forms allow-modals; "
                "default-src 'none'; "
                f"script-src {pack_url_prefix} 'unsafe-inline' blob:; "
                f"style-src {pack_url_prefix} 'unsafe-inline'{style_extra}; "
                f"img-src {pack_url_prefix} data: blob:; "
                f"font-src {pack_url_prefix} data:{font_extra}; "
                f"media-src {pack_url_prefix} data: blob:; "
                "connect-src 'none'; "
                "frame-src 'none'; "
                "object-src 'none'; "
                "form-action 'none'; "
                f"base-uri {pack_url_prefix}; "
                f"frame-ancestors {cockpit_origin}"
            )
        else:
            # 400/403/404/405/413/501 錯誤回應最嚴格封死
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; frame-ancestors 'none'"
        return headers

    # 純靜態資產（JS/MJS/CSS/字型/圖片/SVG 子資源）：直接導覽仍鎖 sandbox；同包 opaque origin 載入依 Sec-Fetch-Dest 放行
    headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    if dest in ASSET_CORS_DESTS:
        headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        headers["Vary"] = "Origin, Sec-Fetch-Dest"
        if origin_low == "null":
            headers["Access-Control-Allow-Origin"] = "*"
    else:
        headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return headers


def _split_entry_and_frag(raw_entry: str) -> tuple[str, str]:
    """分離相對路徑與 #hash / ?query（只保留安全 hash，移除 query 防參數外洩）。"""
    txt = str(raw_entry or "").strip().lstrip("/")
    frag = ""
    if "#" in txt:
        txt, frag_part = txt.split("#", 1)
        frag = "#" + re.sub(r"[^A-Za-z0-9_./:-]", "", frag_part)[:80]
    if "?" in txt:
        txt = txt.split("?", 1)[0]
    return txt or "index.html", frag


def _build_preview_url(project_id: str, pack_id: str, entry: str) -> str:
    rel, frag = _split_entry_and_frag(entry)
    segs = _validate_rel_segments(rel)
    encoded_rel = "/".join(quote(s, safe="") for s in segs)
    return f"/previews/{quote(project_id, safe='')}/{quote(pack_id, safe='')}/{encoded_rel}{frag}"


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
            return None
        doc = json.loads(path.read_bytes().decode("utf-8-sig"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _compute_trait_overlaps(items: list[dict[str, Any]]) -> None:
    """依 oil-ui 四維度差異度規則：若任兩版在 layout/type/palette/anchor 共享 >= 2 項，標記近似提醒。"""
    trait_keys = ("layout", "type", "palette", "anchor")
    parsed: list[tuple[str, dict[str, str]]] = []
    for it in items:
        tr = it.get("traits")
        if isinstance(tr, dict):
            norm = {k: str(tr[k]).strip().lower() for k in trait_keys if tr.get(k)}
            if norm:
                parsed.append((it["id"], norm))
    for it in items:
        cur = next((m for iid, m in parsed if iid == it["id"]), None)
        if not cur:
            continue
        similar: list[str] = []
        for other_id, other in parsed:
            if other_id == it["id"]:
                continue
            shared = sum(1 for k, v in cur.items() if other.get(k) == v)
            if shared >= 2:
                similar.append(other_id)
        if similar:
            it["similar_to"] = similar[:4]


def _normalize_decision(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status") or "").strip().lower()
    action = str(raw.get("action") or "").strip().lower()
    if status not in VALID_STATUSES:
        status = "pending" if action in ("reopen", "regenerate") else ("archived" if action == "archive" else "decided")
    picked = [str(x).strip() for x in (raw.get("picked_ids") or raw.get("picked") or []) if str(x).strip()][:MAX_ITEMS_PER_PACK]
    rejected = [str(x).strip() for x in (raw.get("rejected_ids") or raw.get("rejected") or []) if str(x).strip()][:MAX_ITEMS_PER_PACK]
    raw_notes = raw.get("item_notes") if isinstance(raw.get("item_notes"), dict) else {}
    item_notes = {
        str(k).strip()[:64]: _clean_text(v, 300)
        for k, v in list(raw_notes.items())[:MAX_ITEMS_PER_PACK]
        if str(k).strip() and _clean_text(v, 300)
    }
    try:
        rev = max(0, int(raw.get("rev") or 0))
    except (TypeError, ValueError):
        rev = 0
    return {
        "schema": "omnikit.preview.decision/1",
        "rev": rev,
        "action": action if action in VALID_ACTIONS else "use",
        "status": status,
        "picked_ids": picked,
        "rejected_ids": rejected,
        "item_notes": item_notes,
        "note": _clean_note(raw.get("note") or ""),
        "decided_at": _clean_text(raw.get("decided_at") or "", 64),
        "resolved_at": _clean_text(raw.get("resolved_at") or "", 64) or None,
    }


def _load_pack(project_root: Path, project_id: str, pack_dir: Path, source: str) -> dict[str, Any] | None:
    pack_id = pack_dir.name
    if not PACK_ID_RE.match(pack_id):
        return None
    try:
        proj_real = Path(os.path.realpath(project_root, strict=True))
        pack_real = Path(os.path.realpath(pack_dir, strict=True))
    except OSError:
        return None
    # 嚴禁將專案根目錄本身當作預覽包託管（P2-2 防呆：防暴露整個專案目錄下的設定檔）
    if (
        not pack_real.is_dir()
        or not _is_within(pack_real, proj_real)
        or os.path.normcase(str(pack_real)) == os.path.normcase(str(proj_real))
    ):
        return None

    manifest_path = pack_real / MANIFEST_FILE
    manifest = _read_json_safe(manifest_path)
    has_manifest = manifest is not None
    if manifest is None:
        if source != "dot_omnikit" or not (pack_real / "index.html").is_file():
            return None
        manifest = {
            "schema": 1,
            "title": pack_id,
            "summary": "自動偵測之靜態預覽包",
            "status": "pending",
            "index": "index.html",
            "items": [],
        }

    kind = str(manifest.get("kind") or "variants").strip().lower()
    if kind not in VALID_KINDS:
        kind = "variants"
    base_status = str(manifest.get("status") or "pending").strip().lower()
    if base_status not in VALID_STATUSES:
        base_status = "pending"
    default_vp = str(manifest.get("default_viewport") or "desktop").strip().lower()
    if default_vp not in VALID_VIEWPORTS:
        default_vp = "desktop"
    baseline_id = _clean_text(manifest.get("baseline") or "", 64)

    raw_items = manifest.get("items") if isinstance(manifest.get("items"), list) else []
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw_it in enumerate(raw_items[:MAX_ITEMS_PER_PACK]):
        if not isinstance(raw_it, dict):
            continue
        iid = _clean_text(raw_it.get("id") or f"item-{idx + 1}", 64)
        if not ITEM_ID_RE.match(iid) or iid in seen_ids:
            continue
        entry = str(raw_it.get("entry") or "").strip()
        if not entry:
            continue
        try:
            url = _build_preview_url(project_id, pack_id, entry)
        except PreviewSecurityError:
            continue
        seen_ids.add(iid)
        item_obj: dict[str, Any] = {
            "id": iid,
            "label": _clean_text(raw_it.get("label") or raw_it.get("title") or iid, 80),
            "group": _clean_text(raw_it.get("group") or "", 40),
            "entry": entry,
            "url": url,
            "desc": _clean_text(raw_it.get("desc") or raw_it.get("summary") or "", 200),
            "is_baseline": bool(baseline_id and iid == baseline_id),
        }
        if isinstance(raw_it.get("traits"), dict):
            item_obj["traits"] = {
                k: _clean_text(v, 48)
                for k, v in raw_it["traits"].items()
                if k in ("layout", "type", "palette", "anchor") and _clean_text(v, 48)
            }
        items.append(item_obj)

    index_entry = str(manifest.get("index") or "").strip()
    index_url = ""
    if index_entry:
        try:
            index_url = _build_preview_url(project_id, pack_id, index_entry)
        except PreviewSecurityError:
            index_url = ""
    elif (pack_real / "index.html").is_file():
        index_url = _build_preview_url(project_id, pack_id, "index.html")

    # 若未填 items 但有 index.html，補一筆主預覽項讓報告／單頁原型同樣可直接開窗與評選
    if not items and index_url:
        items.append({
            "id": "index",
            "label": _clean_text(manifest.get("title") or pack_id, 80),
            "group": "",
            "entry": index_entry or "index.html",
            "url": index_url,
            "desc": _clean_text(manifest.get("summary") or "", 200),
            "is_baseline": False,
        })

    # Baseline 基準版永遠排第一位（借鏡 oil-ui）
    if baseline_id:
        items.sort(key=lambda x: (0 if x["is_baseline"] else 1))
    _compute_trait_overlaps(items)

    updated_at = _clean_text(manifest.get("updated_at") or "", 64)
    if not updated_at:
        try:
            # 僅取 manifest 或 index.html 檔案 mtime，絕不取資料夾 mtime（寫入 decision.json 會改動資料夾 mtime）
            mtime_src = manifest_path if has_manifest else (pack_real / "index.html")
            mtime = mtime_src.stat().st_mtime
            updated_at = datetime.fromtimestamp(mtime, tz=UTC).isoformat(timespec="microseconds")
        except OSError:
            updated_at = ""

    decision = _normalize_decision(_read_json_safe(pack_real / DECISION_FILE))
    # P1-4 修補：僅限具備實體 manifest 檔之預覽包，若 Agent 重產並更新 manifest（status=pending 且 updated_at > decided_at）
    # 自動恢復為 pending 推上「等你」球權；無 manifest 之自動收錄包不因目錄寫入 decision.json 而被拉回 pending
    manifest_dt = _parse_iso_dt(updated_at)
    decided_dt = _parse_iso_dt(decision["decided_at"]) if decision else None
    manifest_is_newer = bool(
        has_manifest
        and decision is not None
        and base_status == "pending"
        and manifest_dt is not None
        and decided_dt is not None
        and manifest_dt > decided_dt
    )
    if decision is None or manifest_is_newer:
        effective_status = base_status
    else:
        effective_status = decision["status"]

    rel_dir = os.path.relpath(str(pack_real), str(proj_real)).replace("\\", "/")
    return {
        "id": pack_id,
        "project_id": project_id,
        "title": _clean_text(manifest.get("title") or pack_id, 120),
        "summary": _clean_text(manifest.get("summary") or "", 280),
        "question": _clean_text(manifest.get("question") or "", 200),
        "kind": kind,
        "status": effective_status,
        "base_status": base_status,
        "default_viewport": default_vp,
        "baseline": baseline_id or None,
        "allow_google_fonts": bool(manifest.get("allow_google_fonts", False)),
        "updated_at": updated_at,
        "source": source,
        "rel_dir": rel_dir,
        "pack_root": str(pack_real),
        "index_url": index_url,
        "items": items,
        "item_count": len(items),
        "decision": decision,
    }


def _load_custom_pack_dirs(project_root: Path) -> list[Path]:
    """讀專案選配 omnikit.previews.yaml（格式：packs: [rel/path, ...]），強制位於專案根目錄內。"""
    cfg = project_root / CUSTOM_LIST_FILE
    if not cfg.is_file() or cfg.stat().st_size > 64 * 1024:
        return []
    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(cfg.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return []
    raw_list = doc.get("packs") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    if not isinstance(raw_list, list):
        return []
    out: list[Path] = []
    for entry in raw_list[:MAX_PACKS_PER_PROJECT]:
        rel = str(entry.get("path") if isinstance(entry, dict) else entry or "").strip().replace("\\", "/")
        parts = [seg for seg in rel.split("/") if seg]
        if not rel or not parts or rel.startswith("/") or ":" in rel or any(seg in (".", "..") for seg in parts):
            continue
        cand = project_root / rel
        if cand.is_dir():
            out.append(cand)
    return out


def discover_project_previews(project_root: Path | None, project_id: str) -> dict[str, Any]:
    """掃描單一已登記本機專案的所有預覽包（不暴露磁碟絕對路徑給遠端 JSON 呼叫者前需剝除 pack_root）。"""
    if project_root is None or not project_root.is_dir():
        return {"packs": [], "pending_count": 0, "total_count": 0}

    candidates: list[tuple[Path, str]] = []
    dot_dir = project_root / ".omnikit" / "previews"
    if dot_dir.is_dir():
        try:
            for child in sorted(dot_dir.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir():
                    candidates.append((child, "dot_omnikit"))
        except OSError:
            pass

    out_dir = project_root / "outputs"
    if out_dir.is_dir():
        try:
            for child in sorted(out_dir.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and (child / MANIFEST_FILE).is_file():
                    candidates.append((child, "outputs"))
        except OSError:
            pass

    for custom_dir in _load_custom_pack_dirs(project_root):
        candidates.append((custom_dir, "custom_yaml"))

    packs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for pdir, src in candidates:
        if len(packs) >= MAX_PACKS_PER_PROJECT:
            break
        if pdir.name in seen_ids:
            continue
        pack = _load_pack(project_root, project_id, pdir, src)
        if pack is None:
            continue
        seen_ids.add(pack["id"])
        packs.append(pack)

    status_rank = {"pending": 0, "decided": 1, "resolved": 2, "archived": 3}
    packs.sort(key=lambda x: x["id"].lower())
    packs.sort(key=lambda x: x["updated_at"] or "", reverse=True)
    packs.sort(key=lambda x: status_rank.get(x["status"], 9))
    pending_count = sum(1 for pk in packs if pk["status"] == "pending")
    return {"packs": packs, "pending_count": pending_count, "total_count": len(packs)}


def public_preview_summary(data: dict[str, Any]) -> dict[str, Any]:
    """回傳供前端 API 消費的安全結構（剝除本機磁碟絕對路徑 pack_root）。"""
    safe_packs = [{k: v for k, v in pk.items() if k != "pack_root"} for pk in data.get("packs") or []]
    return {
        "packs": safe_packs,
        "pending_count": int(data.get("pending_count") or 0),
        "total_count": int(data.get("total_count") or 0),
    }


def find_pack(project_root: Path | None, project_id: str, pack_id: str) -> dict[str, Any] | None:
    if not PACK_ID_RE.match(pack_id):
        return None
    data = discover_project_previews(project_root, project_id)
    for pk in data["packs"]:
        if pk["id"] == pack_id:
            return pk
    return None


def format_decision_prompt(project_name: str, pack: dict[str, Any], decision: dict[str, Any]) -> str:
    """產出結構化 Markdown 拍板指令（借鏡 Agentation 結構化輸出，貼回任意 Agent 即可推進）。"""
    act_map = {
        "use": "採用選定版本",
        "mix": "混搭以下版本優點",
        "regenerate": "依備註再產一批新版本",
        "reject": "全部退回重設計",
        "acknowledge": "確認已閱報告／驗收",
        "abandoned": "先中止這批挑選",
        "reopen": "重新打開待挑選",
        "archive": "歸檔此預覽包",
    }
    label_by_id = {it["id"]: it["label"] for it in pack.get("items") or []}
    lines = [
        f"【OmniKit 預覽拍板】專案「{project_name}」／預覽包「{pack['title']}」（`{pack['rel_dir']}`）",
        f"- 決定：{act_map.get(decision['action'], decision['action'])}（`{decision['action']}`）",
    ]
    if decision.get("picked_ids"):
        picked_txt = "、".join(f"{label_by_id.get(i, i)} (`{i}`)" for i in decision["picked_ids"])
        lines.append(f"- 選中版本：{picked_txt}")
    if decision.get("rejected_ids"):
        rej_txt = "、".join(f"`{i}`" for i in decision["rejected_ids"])
        lines.append(f"- 淘汰排除：{rej_txt}")
    if decision.get("item_notes"):
        lines.append("- 分版短評：")
        for iid, ntxt in decision["item_notes"].items():
            lines.append(f"  - {label_by_id.get(iid, iid)} (`{iid}`): {ntxt}")
    if decision.get("note"):
        lines.append(f"- 總體備註：{decision['note']}")
    decided_at = str(decision.get("decided_at") or "").strip()
    if decided_at:
        rev_suffix = f"（rev {decision['rev']}）" if decision.get("rev") else ""
        lines.append(f"- 決策時間戳：`{decided_at}`{rev_suffix}")
    lines.append(f"- 決策檔：`{pack['rel_dir']}/{DECISION_FILE}`")
    return "\n".join(lines)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".omnikit-dec-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_preview_decision(
    project_root: Path,
    project_id: str,
    project_name: str,
    pack_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """本機原子寫入 omnikit.preview.decision.json，絕不覆蓋原 omnikit.preview.json。"""
    pack = find_pack(project_root, project_id, pack_id)
    if pack is None:
        raise FileNotFoundError(f"找不到預覽包：{project_id}/{pack_id}")

    action = str(payload.get("action") or "use").strip().lower()
    if action not in VALID_ACTIONS:
        raise ValueError(f"不支援的拍板動作：{action}")

    valid_item_ids = {it["id"] for it in pack["items"]}
    picked_raw = payload.get("picked_ids") if isinstance(payload.get("picked_ids"), list) else []
    rejected_raw = payload.get("rejected_ids") if isinstance(payload.get("rejected_ids"), list) else []
    picked = [str(x).strip() for x in picked_raw if str(x).strip() in valid_item_ids][:MAX_ITEMS_PER_PACK]
    rejected = [str(x).strip() for x in rejected_raw if str(x).strip() in valid_item_ids and str(x).strip() not in picked][:MAX_ITEMS_PER_PACK]

    raw_item_notes = payload.get("item_notes") if isinstance(payload.get("item_notes"), dict) else {}
    item_notes = {
        str(k).strip(): _clean_text(v, 300)
        for k, v in raw_item_notes.items()
        if str(k).strip() in valid_item_ids and _clean_text(v, 300)
    }

    if action == "reopen":
        status = "pending"
    elif action == "archive":
        status = "archived"
    elif action == "regenerate":
        status = "decided"
    else:
        status = "decided"

    pack_real = Path(os.path.realpath(pack["pack_root"], strict=True))
    proj_real = Path(os.path.realpath(project_root, strict=True))
    if not _is_within(pack_real, proj_real):
        raise PreviewSecurityError("預覽包根目錄超出專案邊界", status=403)

    dec_path = pack_real / DECISION_FILE
    if dec_path.is_symlink():
        raise PreviewSecurityError("拒絕寫入符號連結目標", status=403)
    prev_dec = _normalize_decision(_read_json_safe(dec_path))
    next_rev = (prev_dec["rev"] if prev_dec else 0) + 1
    now_dt = datetime.now(UTC)
    prev_dt = _parse_iso_dt(prev_dec["decided_at"]) if prev_dec else None
    if prev_dt is not None and now_dt <= prev_dt:
        try:
            now_dt = prev_dt + timedelta(microseconds=1)
        except OverflowError:
            now_dt = prev_dt
    decided_at = now_dt.isoformat(timespec="microseconds")

    decision = {
        "schema": "omnikit.preview.decision/1",
        "rev": next_rev,
        "project_id": project_id,
        "pack_id": pack_id,
        "action": action,
        "status": status,
        "picked_ids": picked,
        "rejected_ids": rejected,
        "item_notes": item_notes,
        "note": _clean_note(payload.get("note") or ""),
        "decided_at": decided_at,
        "resolved_at": None,
    }
    _atomic_write_json(dec_path, decision)
    return {
        "ok": True,
        "decision": decision,
        "copy_prompt": format_decision_prompt(project_name, pack, decision),
        "decision_rel_path": f"{pack['rel_dir']}/{DECISION_FILE}",
    }


def resolve_preview_decision(
    project_root: Path,
    project_id: str,
    pack_id: str,
    *,
    expected_decided_at: str | None = None,
    expected_rev: int | None = None,
) -> dict[str, Any]:
    """Agent 處理完拍板結果後，將 decision.json 標記為 resolved（僅限 decided/archived 狀態且強制核對決策版本，不吃掉 reopen 或改選）。"""
    pack = find_pack(project_root, project_id, pack_id)
    if pack is None:
        raise FileNotFoundError(f"找不到預覽包：{project_id}/{pack_id}")
    pack_real = Path(os.path.realpath(pack["pack_root"], strict=True))
    proj_real = Path(os.path.realpath(project_root, strict=True))
    if not _is_within(pack_real, proj_real):
        raise PreviewSecurityError("預覽包根目錄超出專案邊界", status=403)
    dec_path = pack_real / DECISION_FILE
    if dec_path.is_symlink():
        raise PreviewSecurityError("拒絕寫入符號連結目標", status=403)
    cur = _read_json_safe(dec_path)
    if cur is None:
        raise FileNotFoundError(f"尚未產生拍板決策檔：{pack['rel_dir']}/{DECISION_FILE}")
    norm = _normalize_decision(cur)
    if norm is None or norm["status"] not in ("decided", "archived") or pack["status"] == "pending":
        raise ValueError(f"目前預覽包狀態為 {pack['status']}（決策狀態 {norm['status'] if norm else 'none'}），不可直接標記為 resolved")
    if not isinstance(expected_decided_at, str) or not expected_decided_at.strip():
        raise ValueError("結案必須提供 expected_decided_at（目標決策時間戳），不可省略版本核對")
    exp_ts = expected_decided_at.strip()
    if not norm["decided_at"] or norm["decided_at"] != exp_ts:
        raise ValueError(f"決策時間戳已變更（預期 {exp_ts}，實際 {norm['decided_at'] or '空值'}），請重讀最新決策")
    if expected_rev is not None:
        if isinstance(expected_rev, bool) or not isinstance(expected_rev, int) or expected_rev <= 0:
            raise ValueError(f"無效的 expected_rev：{expected_rev!r}")
        if norm["rev"] != expected_rev:
            raise ValueError(f"決策修訂號已變更（預期 rev {expected_rev}，實際 rev {norm['rev']}），請重讀最新決策")
    cur["status"] = "resolved"
    cur["resolved_at"] = _iso_now()
    _atomic_write_json(dec_path, cur)
    return {"ok": True, "decision": cur}


def _find_chrome_executable() -> str | None:
    env_override = str(os.environ.get("OMNIKIT_CHROME_BIN") or "").strip()
    if env_override and Path(env_override).is_file():
        return env_override
    candidates: list[str] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else "",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


def open_chrome_windows(
    project_root: Path,
    project_id: str,
    pack_id: str,
    *,
    server_port: int,
    capability: str = "",
    item_ids: list[str] | None = None,
    layout: str = "phone_row",
    dry_run: bool = False,
) -> dict[str, Any]:
    """本機白名單批次啟動 Chrome --app 獨立並排視窗（絕不接受外部 URL 或任意參數）。"""
    if layout not in VALID_LAYOUTS:
        raise ValueError(f"不支援的並排模式：{layout}")
    pack = find_pack(project_root, project_id, pack_id)
    if pack is None:
        raise FileNotFoundError(f"找不到預覽包：{project_id}/{pack_id}")

    by_id = {it["id"]: it for it in pack["items"]}
    if item_ids:
        chosen = [by_id[str(i)] for i in item_ids if str(i) in by_id]
    else:
        chosen = list(pack["items"])
    chosen = chosen[:MAX_OPEN_WINDOWS]
    if not chosen:
        raise ValueError("沒有可開啟的樣品項目")

    chrome = _find_chrome_executable()
    if not chrome and not dry_run:
        raise FileNotFoundError("找不到本機 Google Chrome 或 Microsoft Edge 執行檔")
    exe = chrome or "chrome.exe"

    commands: list[list[str]] = []
    urls: list[str] = []
    for idx, item in enumerate(chosen):
        rel_url = inject_capability_url(item["url"], capability) if capability else item["url"]
        url = f"http://127.0.0.1:{int(server_port)}{rel_url}"
        urls.append(url)
        if layout == "phone_row":
            x = 40 + (idx % 4) * 435
            y = 30 + (idx // 4) * 60
            args = [exe, f"--app={url}", "--window-size=418,890", f"--window-position={x},{y}"]
        elif layout == "side_by_side":
            x = 24 + (idx % 2) * 720
            y = 30 + (idx // 2) * 48
            args = [exe, f"--app={url}", "--window-size=700,880", f"--window-position={x},{y}"]
        else:
            x = 40 + (idx % 5) * 36
            y = 30 + (idx % 5) * 32
            args = [exe, f"--app={url}", "--window-size=1360,860", f"--window-position={x},{y}"]
        commands.append(args)

    if not dry_run:
        for idx, cmd in enumerate(commands):
            subprocess.Popen(cmd, shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if idx + 1 < len(commands):
                time.sleep(0.14)

    return {
        "ok": True,
        "opened": len(commands),
        "layout": layout,
        "dry_run": dry_run,
        "urls": urls,
        "commands": commands if dry_run else [],
    }


def init_preview_manifest(
    pack_dir: Path,
    *,
    title: str = "",
    summary: str = "",
    question: str = "",
    kind: str = "variants",
    default_viewport: str = "desktop",
    baseline: str = "",
    allow_google_fonts: bool = False,
) -> Path:
    """掃描目錄下子資料夾的 index.html（或頂層 .html）一鍵生成 omnikit.preview.json。"""
    pack_dir = pack_dir.resolve()
    if not pack_dir.is_dir():
        raise FileNotFoundError(f"找不到預覽目錄：{pack_dir}")
    if kind not in VALID_KINDS:
        raise ValueError(f"不支援的 kind：{kind}")
    if default_viewport not in VALID_VIEWPORTS:
        raise ValueError(f"不支援的 default_viewport：{default_viewport}")

    items: list[dict[str, Any]] = []
    for child in sorted(pack_dir.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith(".") or not child.is_dir():
            continue
        if (child / "index.html").is_file() and ITEM_ID_RE.match(child.name):
            items.append({
                "id": child.name,
                "label": child.name,
                "group": "",
                "entry": f"{child.name}/index.html",
                "desc": "",
            })
    if not items:
        for f in sorted(pack_dir.iterdir(), key=lambda p: p.name.lower()):
            if f.is_file() and f.suffix.lower() in (".html", ".htm") and not f.name.startswith("."):
                stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", f.stem).strip("-") or "page"
                if ITEM_ID_RE.match(stem):
                    items.append({"id": stem, "label": f.stem, "group": "", "entry": f.name, "desc": ""})

    doc: dict[str, Any] = {
        "schema": 1,
        "kind": kind,
        "title": _clean_text(title or pack_dir.name, 120),
        "summary": _clean_text(summary or f"共 {len(items)} 個項目待檢視", 280),
        "question": _clean_text(question, 200),
        "status": "pending",
        "updated_at": _iso_now(),
        "default_viewport": default_viewport,
        "allow_google_fonts": bool(allow_google_fonts),
        "items": items[:MAX_ITEMS_PER_PACK],
    }
    if baseline:
        doc["baseline"] = baseline
    if (pack_dir / "index.html").is_file():
        doc["index"] = "index.html"

    out = pack_dir / MANIFEST_FILE
    _atomic_write_json(out, doc)
    return out


def wait_for_decision(
    project_root: Path,
    project_id: str,
    pack_id: str,
    *,
    timeout_s: float = 1800.0,
    interval_s: float = 1.0,
    since_decided_at: str | None = None,
    since_rev: int | None = None,
    include_existing_unresolved: bool = True,
) -> dict[str, Any] | None:
    """阻塞輪詢直到人類在 Cockpit 完成拍板（P1-3：若已有未 resolve 之有效拍板且未被新版 manifest 取代，立即回傳）。"""
    pack = find_pack(project_root, project_id, pack_id)
    if pack is None:
        raise FileNotFoundError(f"找不到預覽包：{project_id}/{pack_id}")
    dec_path = Path(pack["pack_root"]) / DECISION_FILE
    existing = _normalize_decision(_read_json_safe(dec_path))

    # P1-3 修補：已有「已拍板但尚未 resolve」且未被新版 manifest 覆蓋的決策時，直接回傳不漏接
    if (
        include_existing_unresolved
        and since_decided_at is None
        and since_rev is None
        and existing is not None
        and existing["status"] in ("decided", "archived")
        and not existing.get("resolved_at")
        and pack["status"] != "pending"
    ):
        return existing

    baseline_rev = since_rev if since_rev is not None else (existing["rev"] if existing else 0)
    baseline_ts = since_decided_at if since_decided_at is not None else (existing["decided_at"] if existing else "")

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    step = max(0.05, min(float(interval_s), 5.0))
    while True:
        cur = _normalize_decision(_read_json_safe(dec_path))
        if cur is not None and cur["status"] in ("decided", "archived"):
            changed = (cur["rev"] > baseline_rev) or (bool(cur["decided_at"]) and cur["decided_at"] != baseline_ts)
            if changed:
                return cur
        if time.monotonic() >= deadline:
            return None
        time.sleep(step)


def _selftest() -> int:
    fails: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if not cond:
            fails.append(f"{name}: {detail}")

    with tempfile.TemporaryDirectory(prefix="omnikit-prev-") as td:
        root = Path(td) / "DemoProj"
        pack = root / ".omnikit" / "previews" / "ui-v1"
        (pack / "v1").mkdir(parents=True)
        (pack / "v2").mkdir(parents=True)
        (pack / "v1" / "index.html").write_text("<h1>V1</h1>", encoding="utf-8")
        (pack / "v2" / "index.html").write_text("<h1>V2</h1>", encoding="utf-8")
        (pack / "common.js").write_text("console.log(1);", encoding="utf-8")
        (pack / ".env").write_text("SECRET=1", encoding="utf-8")
        (pack / "script.py").write_text("print(1)", encoding="utf-8")

        manifest_file = init_preview_manifest(pack, title="Demo 改版", baseline="v1", default_viewport="phone")
        check("init manifest exists", manifest_file.is_file())

        disc = discover_project_previews(root, "DemoProj")
        check("discover count", disc["pending_count"] == 1 and disc["total_count"] == 1, str(disc))
        check("baseline first", disc["packs"][0]["items"][0]["id"] == "v1" and disc["packs"][0]["items"][0]["is_baseline"])

        # 合法檔案解析
        fpath, mime, is_doc = safe_resolve_preview_file(root, pack, "v1/index.html")
        check("resolve html ok", fpath.name == "index.html" and mime == "text/html; charset=utf-8" and is_doc is True)
        _, js_mime, js_doc = safe_resolve_preview_file(root, pack, "common.js")
        check("fixed js mime", js_mime == "text/javascript; charset=utf-8" and js_doc is False)

        # 安全防線測試
        for bad in ("../outside.html", r"v1\index.html", "v1%5cindex.html", ".env", "script.py", "con.html", "v1/index.html::$DATA", "PROGRA~1/a.html"):
            blocked = False
            try:
                safe_resolve_preview_file(root, pack, bad)
            except PreviewSecurityError:
                blocked = True
            check(f"block {bad}", blocked)

        # 標頭檢查：doc 嚴禁 allow-same-origin 且 connect-src 'none'；ES module 只對 dest=script + Origin:null 給 ACAO
        h_doc = build_preview_headers(
            is_document=True,
            pack_url_prefix="http://127.0.0.1:3780/previews/DemoProj/ui-v1/",
            cockpit_origin="http://127.0.0.1:3780",
        )
        check("csp sandbox no same-origin", "allow-same-origin" not in h_doc["Content-Security-Policy"] and "connect-src 'none'" in h_doc["Content-Security-Policy"])
        h_mod = build_preview_headers(is_document=False, req_origin="null", sec_fetch_dest="script")
        h_fetch = build_preview_headers(is_document=False, req_origin="null", sec_fetch_dest="empty")
        check("cors module only", h_mod.get("Access-Control-Allow-Origin") == "*" and "Access-Control-Allow-Origin" not in h_fetch)

        # 拍板 + dry-run 開窗 + resolve
        dec_res = save_preview_decision(root, "DemoProj", "DemoProj", "ui-v1", {"action": "mix", "picked_ids": ["v1", "v2"], "item_notes": {"v2": "喜歡排版"}, "note": "混搭"})
        check("save decision", dec_res["ok"] and dec_res["decision"]["status"] == "decided" and "混搭" in dec_res["copy_prompt"])
        disc2 = discover_project_previews(root, "DemoProj")
        check("pending cleared after decision", disc2["pending_count"] == 0)
        win = open_chrome_windows(root, "DemoProj", "ui-v1", server_port=3780, item_ids=["v1", "v2"], layout="phone_row", dry_run=True)
        check("chrome dry_run", win["opened"] == 2 and all("http://127.0.0.1:3780/previews/" in u for u in win["urls"]))
        missing_blocked = False
        try:
            resolve_preview_decision(root, "DemoProj", "ui-v1")
        except ValueError:
            missing_blocked = True
        check("resolve requires expected_decided_at", missing_blocked)
        res_ok = resolve_preview_decision(
            root,
            "DemoProj",
            "ui-v1",
            expected_decided_at=dec_res["decision"]["decided_at"],
            expected_rev=dec_res["decision"]["rev"],
        )
        check("resolve decision", res_ok["decision"]["status"] == "resolved")

    if fails:
        for f in fails:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1
    print("OK: previews.py selftest passed")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print("Usage: uv run engine/cockpit/previews.py --selftest")
