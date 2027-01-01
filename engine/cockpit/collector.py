"""OmniKit 個人面板核心採集與對帳引擎。

職責：
1. 專案探索（本機設定 ∪ ~/.omnikit/status/* 聯集，原生支援單機與多機專案）。
2. 三源自動對帳：本地 Git 實體狀態 ＋ `t3 thread list --json`（絕不讀 statev2.sqlite）＋ 私人 NOW.md 四格契約。
3. 球權分流（blocked_on_me / ready_to_settle / active / parked）與過期／超載紅燈偵測。
4. NOW.md「不滿意待改（Critique Delta）」無損新增與勾銷寫回（保留原對帳時間不洗掉過期紅燈）。
5. 個人疊層讀取：整合既有工具名冊（含私有模組與個人 profile 屏蔽模型）與多帳號額度（account_pool）。
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlsplit

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import statedir  # type: ignore
except ImportError:
    statedir = None

try:
    from fsretry import retry as fs_retry  # type: ignore
except ImportError:
    def fs_retry(fn, *args, **kwargs):
        return fn(*args, **kwargs)


SAFE_PROJECT_ID = re.compile(r"^[\w.-]+$")
WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"),
    re.compile(r'(?i)(refresh_token|access_token|api_key|password|secret)["\']?\s*[:=]\s*["\']?[^\s"\',}]{6,}'),
)

DEFAULT_CONFIG: dict[str, Any] = {
    "t3_base_url": "",
    "parked_days": 3,
    "overload_items": 1000,
    "auto_commit_status": True,
    "auto_push_status": False,
    "projects": [],
}

LANE_META = {
    "blocked_on_me": {"label": "卡在你身上", "short": "等你", "order": 0},
    "ready_to_settle": {"label": "跑完待收尾／需對帳", "short": "待收尾", "order": 1},
    "active": {"label": "執行中／隨時可推進", "short": "執行中", "order": 2},
    "parked": {"label": "已停泊", "short": "停泊", "order": 3},
}

EMPTY_PLACEHOLDERS = {"無", "目前無", "沒有", "暫無", "無。", "none", "n/a", "-", "（無）", "(無)"}
CHECKBOX_RE = re.compile(r"^\s*[-*+]\s*\[([ xX])\]\s*(.+?)\s*$")
BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
PROGRESS_ZH_RE = re.compile(r"還有\s*(\d+)\s*步[^0-9]*完成\s*(\d+)\s*步")
PROGRESS_ZH_REV_RE = re.compile(r"完成\s*(\d+)\s*[/／]\s*(\d+)\s*步?")
PROGRESS_FRAC_RE = re.compile(r"(?:\[|\b)(\d+)\s*/\s*(\d+)(?:\s*步)?(?:\]|\b)")
TS_ISO_RE = re.compile(r"(\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)")


def sanitize(text: Any, limit: int = 240) -> str:
    """遮罩疑似金鑰並壓成安全字串。"""
    if isinstance(text, BaseException) and re.search(r"(?:[A-Za-z]:[\\/]|\\\\|(?:^|[\s'\"])/(?:[^/\s]+/))", str(text)):
        if "名冊" in str(text):
            return "本機名冊無法讀取，請檢查設定。"
        return "本機檔案無法讀取或寫入，請檢查設定。"
    s = " ".join(str(text or "").split())
    for pat in SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s[:limit] + ("…" if len(s) > limit else "")


def default_state_dir() -> Path:
    if statedir is not None:
        return statedir.state_dir()
    env_dir = os.environ.get("OMNIKIT_STATE_DIR")
    return Path(env_dir) if env_dir else Path.home() / ".omnikit"


def utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return utc_now(dt).isoformat(timespec="seconds")


def parse_timestamp(raw: str | None) -> datetime | None:
    """寬鬆解析 ISO8601、YYYY-MM-DD HH:MM 或 YYYY-MM-DD（無時區時當成當地時間）。"""
    if not raw:
        return None
    m = TS_ISO_RE.search(str(raw).strip())
    if not m:
        return None
    token = m.group(1).strip().replace(" ", "T")
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", token):
        token = token[:-2] + ":" + token[-2:]
    try:
        dt = datetime.fromisoformat(token)
    except ValueError:
        return None
    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(UTC)


def fmt_local_time(dt: datetime | None) -> str:
    if dt is None:
        return "未知"
    return utc_now(dt).astimezone().strftime("%m-%d %H:%M")


def fmt_age(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "無紀錄"
    ref = utc_now(now)
    diff = int((ref - utc_now(dt)).total_seconds())
    if diff < 60:
        return "剛剛"
    mins = diff // 60
    if mins < 60:
        return f"{mins} 分鐘前"
    hours = mins // 60
    if hours < 24:
        return f"{hours} 小時前"
    days = hours // 24
    return f"{days} 天前"


def _run_cmd(args: list[str], cwd: Path | None = None, timeout: int = 8) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if args and args[0] == "git" and "core.longpaths=true" not in args:
            extra_git_flags = ["-c", "core.longpaths=true"]
            subcmd = next((a for a in args[1:] if not a.startswith("-")), "")
            if (
                cwd is not None
                and subcmd not in ("init", "clone")
                and not any(a.startswith(("--git-dir", "--work-tree")) for a in args[1:])
                and (cwd / ".git").exists()
            ):
                extra_git_flags.extend(["--git-dir=.git", "--work-tree=."])
            args = ["git", *extra_git_flags, *args[1:]]
    try:
        proc = subprocess.run(args, check=False, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", sanitize(exc)


def read_utf8(path: Path) -> str:
    return fs_retry(path.read_bytes).decode("utf-8-sig")


def write_utf8_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.replace("\r\n", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".omnikit-tmp-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        fs_retry(os.replace, tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------- 跨行程檔案鎖（同執行緒可重入） ----------

def _file_lock_held() -> dict[str, int]:
    """全行程共用的同執行緒鎖計數表（掛在 sys 上：`engine.cockpit.collector` 與直接執行的 __main__ 兩份載入共用）。"""
    tl = getattr(sys, "_omnikit_cockpit_lock_local", None)
    if tl is None:
        tl = threading.local()
        sys._omnikit_cockpit_lock_local = tl  # type: ignore[attr-defined]
    held = getattr(tl, "held", None)
    if held is None:
        held = {}
        tl.held = held
    return held


@contextlib.contextmanager
def file_lock(lock_file: Path, *, timeout_s: float = 20.0) -> Iterator[None]:
    """跨行程與跨執行緒排他鎖（對齊 kit.py 的 kit_lock）：Windows 用 msvcrt.locking、其他用 fcntl.flock。
    同一執行緒重入只加計數，不會自己卡死；鎖的是旁邊的 .lock 檔，讀者（DeskCat）讀 snapshot.json 不受影響。"""
    key = os.path.normcase(os.path.abspath(str(lock_file)))
    held = _file_lock_held()
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
            if held[key] <= 0:
                held.pop(key, None)
        return
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_file, "a+b")  # noqa: SIM115  鎖要跨 yield 持有，手動關閉
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"等 {lock_file.name} 超過 {timeout_s:g} 秒") from None
                    time.sleep(0.02)
            held[key] = 1
            try:
                yield
            finally:
                held.pop(key, None)
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"等 {lock_file.name} 超過 {timeout_s:g} 秒") from None
                    time.sleep(0.02)
            held[key] = 1
            try:
                yield
            finally:
                held.pop(key, None)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


def snapshot_lock(state_dir: Path):
    """snapshot.json 的讀改寫鎖：`<state>/cockpit/snapshot.lock`。"""
    return file_lock(cockpit_dir(state_dir) / "snapshot.lock")


# ---------- 設定與安全路徑 ----------

def cockpit_dir(state_dir: Path) -> Path:
    return state_dir / "cockpit"


def config_path(state_dir: Path) -> Path:
    return cockpit_dir(state_dir) / "config.json"


def status_repo_dir(state_dir: Path) -> Path:
    return state_dir / "status"


def validate_project_id(project_id: str) -> str:
    pid = str(project_id or "").strip()
    if (
        not pid
        or pid.startswith(".")
        or pid.strip(".") == ""
        or pid.endswith(".")
        or pid.split(".")[0].upper() in WIN_RESERVED_NAMES
        or not SAFE_PROJECT_ID.match(pid)
    ):
        raise ValueError("專案代號不可為空白、句點開頭、純句點或系統保留字，且只允許中英數字、點、底線與連字號")
    return pid


def _slug_project_id(name: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "-", str(name or "").strip()).strip("-.")
    if not cleaned or cleaned.startswith(".") or cleaned.strip(".") == "" or cleaned.split(".")[0].upper() in WIN_RESERVED_NAMES:
        digest = hashlib.sha1(str(name or "").encode("utf-8")).hexdigest()[:6]
        return f"proj-{digest}"
    return cleaned


def _default_desktop_dir(home: Path | None = None) -> Path:
    h = home if home is not None else Path.home()
    is_real_home = os.path.normcase(str(h.resolve())) == os.path.normcase(str(Path.home().resolve()))
    candidates: list[Path] = []
    if is_real_home:
        if os.name == "nt":
            try:
                import winreg

                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                    raw_desk, _ = winreg.QueryValueEx(k, "Desktop")
                    if isinstance(raw_desk, str) and raw_desk.strip():
                        candidates.append(Path(os.path.expandvars(raw_desk.strip())))
            except OSError:
                pass
        for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
            od_env = os.environ.get(env_key, "").strip()
            if od_env:
                candidates.append(Path(od_env) / "Desktop")
    candidates.extend([h / "OneDrive" / "Desktop", h / "Desktop"])
    for cand in candidates:
        if cand.is_dir():
            return cand
    return h / "Projects"


def safe_status_now_path(state_dir: Path, project_id: str) -> Path:
    pid = validate_project_id(project_id)
    base = status_repo_dir(state_dir).resolve()
    target = (base / pid / "NOW.md").resolve()
    if base not in target.parents:
        raise ValueError("不合法的專案路徑")
    return target


def load_config(state_dir: Path) -> dict[str, Any]:
    path = config_path(state_dir)
    doc: dict[str, Any] = {}
    if path.is_file():
        try:
            parsed = json.loads(read_utf8(path))
            if isinstance(parsed, dict):
                doc = parsed
        except (OSError, ValueError):
            doc = {}
    merged = {**DEFAULT_CONFIG, **doc}
    if not isinstance(merged.get("projects"), list):
        merged["projects"] = []
    merged["parked_days"] = max(1, min(60, int(merged.get("parked_days") or 3)))
    merged["overload_items"] = max(100, min(10000, int(merged.get("overload_items") or 1000)))
    merged["t3_base_url"] = str(merged.get("t3_base_url") or "").strip().rstrip("/")
    merged["auto_commit_status"] = bool(merged.get("auto_commit_status", True))
    merged["auto_push_status"] = bool(merged.get("auto_push_status", False))
    return merged


def save_config(state_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    p = config_path(state_dir)
    if p.is_file():
        try:
            raw = json.loads(read_utf8(p))
            if isinstance(raw, dict):
                existing = raw
        except (OSError, ValueError):
            existing = {}
    normalized = {
        **existing,
        **cfg,
        "t3_base_url": str(cfg.get("t3_base_url") or "").strip().rstrip("/"),
        "parked_days": max(1, min(60, int(cfg.get("parked_days") or 3))),
        "overload_items": max(100, min(10000, int(cfg.get("overload_items") or 1000))),
        "auto_commit_status": bool(cfg.get("auto_commit_status", True)),
        "auto_push_status": bool(cfg.get("auto_push_status", False)),
        "projects": list(cfg.get("projects") or []),
    }
    write_utf8_atomic(p, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    return normalized


def update_settings(state_dir: Path, patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config(state_dir)
    if "t3_base_url" in patch:
        url = str(patch["t3_base_url"] or "").strip().rstrip("/")
        if url:
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("t3_base_url 必須是有效的 http:// 或 https:// 網址")
        cfg["t3_base_url"] = url
    if "parked_days" in patch:
        cfg["parked_days"] = max(1, min(60, int(patch["parked_days"])))
    if "overload_items" in patch:
        cfg["overload_items"] = max(100, min(10000, int(patch["overload_items"])))
    if "auto_commit_status" in patch:
        cfg["auto_commit_status"] = bool(patch["auto_commit_status"])
    if "auto_push_status" in patch:
        cfg["auto_push_status"] = bool(patch["auto_push_status"])
    return save_config(state_dir, cfg)


def register_project(
    state_dir: Path,
    *,
    name: str,
    path: str | None = None,
    project_id: str | None = None,
    parked: bool | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """在 ~/.omnikit/cockpit/config.json 登記、更新或移除專案設定。"""
    cfg = load_config(state_dir)
    raw_id = str(project_id).strip() if (project_id is not None and str(project_id).strip()) else _slug_project_id(name)
    pid = validate_project_id(raw_id)
    projects = [p for p in cfg["projects"] if isinstance(p, dict)]
    existing_idx = next((i for i, p in enumerate(projects) if str(p.get("id", "")).lower() == pid.lower()), None)
    if remove:
        if existing_idx is not None:
            projects.pop(existing_idx)
        cfg["projects"] = projects
        save_config(state_dir, cfg)
        return {"id": pid, "removed": True}

    entry = dict(projects[existing_idx]) if existing_idx is not None else {"id": pid}
    entry["id"] = pid
    if name.strip():
        entry["name"] = name.strip()
    elif "name" not in entry:
        entry["name"] = pid
    if path is not None:
        entry["path"] = str(path).strip()
    if parked is not None:
        entry["parked"] = bool(parked)
    if existing_idx is not None:
        projects[existing_idx] = entry
    else:
        projects.append(entry)
    cfg["projects"] = projects
    save_config(state_dir, cfg)
    return entry


# ---------- NOW.md 解析與無損寫回 ----------

def _clean_line_value(raw: str) -> str:
    s = raw.strip()
    if s.startswith("`") and s.endswith("`") and len(s) >= 2:
        s = s[1:-1].strip()
    return s


def _strip_md_inline(raw: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", raw)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return s.strip()


def _is_empty_item(text: str) -> bool:
    t = _strip_md_inline(text).strip().lower()
    return not t or t in EMPTY_PLACEHOLDERS


def _classify_section(title: str) -> str | None:
    t = title.strip().lower()
    if any(k in t for k in ("不滿意", "驗收差距", "critique", "待改")):
        return "critiques"
    if any(k in t for k in ("完工路徑", "里程碑", "roadmap", "完成度", "進度")):
        return "roadmap"
    if any(k in t for k in ("目前結論", "現行定案", "已定案", "現行結論", "結論")):
        return "conclusions"
    if any(k in t for k in ("等使用者", "等你決定", "待拍板", "等待決定", "需你決定")):
        return "decisions"
    if any(k in t for k in ("下一步", "next action", "next step")):
        return "next_actions"
    if any(k in t for k in ("進行中", "活躍", "active lane")):
        return "active_lines"
    return None


def _parse_critique_item(index: int, done: bool, text: str) -> dict[str, Any]:
    clean = text.strip()
    parts = [p.strip() for p in re.split(r"\s*(?:->|→)\s*", clean) if p.strip()]
    item: dict[str, Any] = {
        "index": index,
        "done": done,
        "text": clean,
        "symptom": "",
        "pain": "",
        "criteria": "",
    }
    if len(parts) >= 3:
        item["symptom"] = parts[0]
        item["pain"] = parts[1]
        item["criteria"] = " -> ".join(parts[2:])
    elif len(parts) == 2:
        item["pain"] = parts[0]
        item["criteria"] = parts[1]
    return item


_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_LEADING_OWNER_TAG_RE = re.compile(r"^\s*[【\[]([^】\]]+)[】\]]")


def _strip_html_comments(text: str) -> str:
    """移除單行與多行 HTML 註解（含 <!-- omnikit-mem:decisions:* -->；遇未閉合孤立 <!-- 行僅略過該行）。"""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    out: list[str] = []
    for ln in cleaned.splitlines():
        if ln.lstrip().startswith("<!--"):
            continue
        if "<!--" in ln:
            ln = ln.split("<!--", 1)[0].rstrip()
        out.append(ln)
    return "\n".join(out)


def _parse_owner(text: str) -> str:
    s = str(text or "").strip()
    m = _LEADING_OWNER_TAG_RE.match(s)
    if m:
        tag = m.group(1).strip().lower()
        if any(k in tag for k in ("已完成", "另案保留", "擱置")):
            return "unassigned"
        if any(k in tag for k in ("進行中", "agent", "可直接", "自動")) and not any(
            u in tag for u in ("等使用者", "等你")
        ):
            return "agent"
        if any(u in tag for u in ("等使用者", "等你", "使用者", "待拍板", "人工", "卡住")):
            return "user"
    low = s.lower()
    if low.startswith("進行中"):
        return "agent"
    if any(k in low for k in ("等使用者", "等你決定", "等你驗收", "待拍板", "需使用者", "人工")):
        return "user"
    if any(k in low for k in ("agent 可直接", "可直接做", "可直接跑", "自動執行", "agent")):
        return "agent"
    return "unassigned"


def parse_now_md(text: str | None, mtime: datetime | None = None) -> dict[str, Any]:
    """寬鬆解析 NOW.md 成結構化 4 格契約，完整向下相容舊格式。"""
    if not text:
        return {
            "exists": False,
            "updated_at": None,
            "updated_source": "none",
            "project_path": "",
            "branch": "",
            "main_thread": "",
            "progress": {"done": None, "total": None, "slope": "unknown", "summary": "", "steps": []},
            "conclusions": [],
            "critiques": [],
            "decisions": [],
            "next_actions": [],
            "active_lines": [],
            "next_action": None,
            "raw_excerpt": "",
        }

    lines = _strip_html_comments(text).replace("\r\n", "\n").splitlines()
    meta_updated: datetime | None = None
    project_path = ""
    branch = ""
    main_thread = ""

    sections: dict[str, list[str]] = {
        "roadmap": [],
        "conclusions": [],
        "critiques": [],
        "decisions": [],
        "next_actions": [],
        "active_lines": [],
    }
    current_sec: str | None = None

    for line in lines:
        hm = HEADING_RE.match(line)
        if hm:
            current_sec = _classify_section(hm.group(2))
            continue

        if current_sec is None:
            stripped = _strip_md_inline(line).lstrip("-* ").strip()
            for key_pat, field in (
                (r"^(?:更新時間|最後更新|updated)\s*[:：]\s*(.+)$", "updated"),
                (r"^(?:專案路徑|本機路徑|路徑|workspace|path)\s*[:：]\s*(.+)$", "path"),
                (r"^(?:分支|branch)\s*[:：]\s*(.+)$", "branch"),
                (r"^(?:主線對話|主線|main thread)\s*[:：]\s*(.+)$", "main_thread"),
            ):
                mm = re.match(key_pat, stripped, flags=re.IGNORECASE)
                if mm:
                    val = _clean_line_value(mm.group(1))
                    if field == "updated" and meta_updated is None:
                        meta_updated = parse_timestamp(val)
                    elif field == "path" and not project_path:
                        # 支援「C:\dev\CatOS（分支 main）」這類附註
                        path_only = re.split(r"\s*[（(｜|]\s*", val, maxsplit=1)[0].strip()
                        project_path = _clean_line_value(path_only)
                    elif field == "branch" and not branch:
                        branch = val
                    elif field == "main_thread" and not main_thread:
                        main_thread = val
        else:
            sections[current_sec].append(line)

    # 1. 完工路徑：解析 M/N 與坡度
    done_steps: int | None = None
    total_steps: int | None = None
    slope = "unknown"
    roadmap_steps: list[dict[str, Any]] = []
    roadmap_summary = ""
    cb_done = 0
    cb_total = 0

    for line in sections["roadmap"]:
        s = line.strip()
        if not s:
            continue
        if not roadmap_summary and not s.startswith(("-", "*", "#")):
            roadmap_summary = _strip_md_inline(s)
        if "上坡" in s or "⛰" in s:
            slope = "uphill"
        elif "下坡" in s or "🛷" in s:
            slope = "downhill"

        if total_steps is None:
            m_zh = PROGRESS_ZH_RE.search(s)
            if m_zh:
                rem, done_val = int(m_zh.group(1)), int(m_zh.group(2))
                done_steps = done_val
                total_steps = done_val + rem if rem + done_val > 0 else done_val
            else:
                m_rev = PROGRESS_ZH_REV_RE.search(s) or PROGRESS_FRAC_RE.search(s)
                if m_rev:
                    a, b = int(m_rev.group(1)), int(m_rev.group(2))
                    if 0 <= a <= b <= 200:
                        done_steps, total_steps = a, b

        cb = CHECKBOX_RE.match(line)
        if cb:
            is_done = cb.group(1).lower() == "x"
            cb_total += 1
            if is_done:
                cb_done += 1
            roadmap_steps.append({"done": is_done, "text": _strip_md_inline(cb.group(2))})
        else:
            bm = BULLET_RE.match(line)
            if bm and not _is_empty_item(bm.group(1)):
                item_txt = _strip_md_inline(bm.group(1))
                is_done = any(tok in item_txt for tok in ("已完成", "已通過", "✅", "[done]"))
                roadmap_steps.append({"done": is_done, "text": item_txt})

    if total_steps is None and cb_total > 0:
        done_steps, total_steps = cb_done, cb_total
    elif total_steps is None and roadmap_steps:
        total_steps = len(roadmap_steps)
        done_steps = sum(1 for st in roadmap_steps if st["done"])

    # 2. 目前結論
    conclusions: list[str] = []
    for line in sections["conclusions"]:
        bm = BULLET_RE.match(line)
        if bm and not _is_empty_item(bm.group(1)):
            conclusions.append(_strip_md_inline(bm.group(1)))
        elif line.strip() and not line.strip().startswith("#") and not conclusions and not _is_empty_item(line):
            conclusions.append(_strip_md_inline(line))

    # 3. 不滿意待改（Critique Delta）
    critiques: list[dict[str, Any]] = []
    for line in sections["critiques"]:
        cb = CHECKBOX_RE.match(line)
        if cb:
            if not _is_empty_item(cb.group(2)):
                critiques.append(_parse_critique_item(len(critiques), cb.group(1).lower() == "x", cb.group(2)))
            continue
        bm = BULLET_RE.match(line)
        if bm and not _is_empty_item(bm.group(1)):
            critiques.append(_parse_critique_item(len(critiques), False, bm.group(1)))

    # 4. 等使用者決定的事
    decisions: list[str] = []
    for line in sections["decisions"]:
        cb = CHECKBOX_RE.match(line)
        if cb:
            if cb.group(1).lower() != "x" and not _is_empty_item(cb.group(2)):
                decisions.append(_strip_md_inline(cb.group(2)))
            continue
        bm = BULLET_RE.match(line)
        if bm and not _is_empty_item(bm.group(1)):
            decisions.append(_strip_md_inline(bm.group(1)))

    # 5. 下一步
    next_actions: list[dict[str, Any]] = []
    for line in sections["next_actions"]:
        cb = CHECKBOX_RE.match(line)
        if cb:
            if cb.group(1).lower() == "x" or _is_empty_item(cb.group(2)):
                continue
            txt = _strip_md_inline(cb.group(2))
            next_actions.append({"text": txt, "owner": _parse_owner(txt)})
            continue
        bm = BULLET_RE.match(line)
        if bm and not _is_empty_item(bm.group(1)):
            txt = _strip_md_inline(bm.group(1))
            next_actions.append({"text": txt, "owner": _parse_owner(txt)})

    # 6. 進行中的線
    active_lines: list[str] = []
    for line in sections["active_lines"]:
        bm = BULLET_RE.match(line)
        if bm and not _is_empty_item(bm.group(1)):
            active_lines.append(_strip_md_inline(bm.group(1)))

    updated_dt = meta_updated or mtime
    updated_source = "header" if meta_updated else ("mtime" if mtime else "none")

    return {
        "exists": True,
        "updated_at": iso_utc(updated_dt),
        "updated_source": updated_source,
        "project_path": project_path,
        "branch": branch,
        "main_thread": main_thread,
        "progress": {
            "done": done_steps,
            "total": total_steps,
            "slope": slope,
            "summary": roadmap_summary,
            "steps": roadmap_steps[:8],
        },
        "conclusions": conclusions[:5],
        "critiques": critiques,
        "decisions": decisions[:8],
        "next_actions": next_actions[:6],
        "next_action": next_actions[0] if next_actions else None,
        "active_lines": active_lines[:8],
    }


def _find_critique_section_bounds(lines: list[str]) -> tuple[int, int] | None:
    """回傳不滿意待改區塊的 (標題行 index, 區塊結束行 index 不含)。"""
    start = None
    start_level = 2
    for idx, line in enumerate(lines):
        hm = HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            if start is None:
                if _classify_section(hm.group(2)) == "critiques":
                    start = idx
                    start_level = level
            elif level <= start_level:
                return start, idx
    if start is not None:
        return start, len(lines)
    return None


def _build_initial_now_md(project_id: str, project_path: str = "") -> str:
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    path_line = f"`{project_path}`" if project_path else "（未指定）"
    return (
        f"# {project_id} 狀態板\n\n"
        f"- 更新時間：{now_str}\n"
        f"- 專案路徑：{path_line}\n\n"
        "## 完工路徑\n"
        "- （待補：寫明還有 N 步、完成 M 步與上坡／下坡）\n\n"
        "## 目前結論\n"
        "- （待補：最新生效的 1 到 3 條定案）\n\n"
        "## 不滿意待改\n\n"
        "## 等使用者決定的事\n"
        "- 無\n\n"
        "## 下一步\n"
        "- 【agent 可直接做】補齊本專案 NOW.md 四格現況\n"
    )


def _format_critique_line(text: str = "", symptom: str = "", pain: str = "", criteria: str = "") -> str:
    stamp = datetime.now().astimezone().strftime("%m-%d %H:%M")
    s, p, c = symptom.strip(), pain.strip(), criteria.strip()
    if s or p or c:
        parts = [x for x in (s, p, c) if x]
        body = " -> ".join(parts)
    else:
        body = " ".join(text.strip().splitlines())
    if not body:
        raise ValueError("不滿意待改內容不能空白")
    return f"- [ ] {body}（{stamp} 記）"


def _maybe_git_commit_status(state_dir: Path, target: Path, message: str) -> dict[str, Any]:
    cfg = load_config(state_dir)
    if not cfg.get("auto_commit_status", True):
        return {"committed": False, "pushed": False, "note": "已寫入檔案（未啟用自動記錄歷史）"}
    try:
        import status as status_mod  # type: ignore

        repo = status_repo_dir(state_dir)
        rel = target.relative_to(repo).as_posix()
        res = status_mod.save_status(
            state=state_dir,
            message=message,
            rel_paths=[rel],
            push=bool(cfg.get("auto_push_status", False)),
        )
        return {
            "committed": bool(res.get("committed")),
            "pushed": bool(res.get("pushed")),
            "note": str(res.get("note") or res.get("error") or ""),
        }
    except Exception as exc:  # noqa: BLE001
        return {"committed": False, "pushed": False, "note": f"已寫入檔案（本機歷史略過：{sanitize(exc)}）"}


def add_critique(
    state_dir: Path,
    project_id: str,
    *,
    text: str = "",
    symptom: str = "",
    pain: str = "",
    criteria: str = "",
    project_path: str = "",
) -> dict[str, Any]:
    """新增一條不滿意待改到指定專案的 NOW.md；保留原頂部更新時間以免掩蓋 Git 過期紅燈。"""
    target = safe_status_now_path(state_dir, project_id)
    new_line = _format_critique_line(text=text, symptom=symptom, pain=pain, criteria=criteria)

    if not target.is_file():
        content = _build_initial_now_md(project_id, project_path=project_path)
    else:
        content = read_utf8(target)

    lines = content.replace("\r\n", "\n").splitlines()
    bounds = _find_critique_section_bounds(lines)
    if bounds is not None:
        sec_start, sec_end = bounds
        # 移除區塊裡原本的「- 無」佔位行
        cleaned_body = [
            ln for ln in lines[sec_start + 1 : sec_end]
            if not (BULLET_RE.match(ln) and _is_empty_item(BULLET_RE.match(ln).group(1)))  # type: ignore[union-attr]
        ]
        while cleaned_body and not cleaned_body[-1].strip():
            cleaned_body.pop()
        cleaned_body.append(new_line)
        cleaned_body.append("")
        lines = lines[: sec_start + 1] + cleaned_body + lines[sec_end:]
    else:
        # 找不到區塊時，插在「下一步」或「進行中的線」前面，或附加在尾端
        insert_at = len(lines)
        for idx, ln in enumerate(lines):
            hm = HEADING_RE.match(ln)
            if hm and _classify_section(hm.group(2)) in ("decisions", "next_actions", "active_lines"):
                insert_at = idx
                break
        block = ["## 不滿意待改", new_line, ""]
        if insert_at > 0 and lines[insert_at - 1].strip():
            block = [""] + block
        lines = lines[:insert_at] + block + lines[insert_at:]

    final_text = "\n".join(lines).rstrip("\n") + "\n"
    write_utf8_atomic(target, final_text)
    git_res = _maybe_git_commit_status(state_dir, target, f"cockpit({project_id}): 新增不滿意待改")
    parsed = parse_now_md(final_text)
    return {"ok": True, "project_id": project_id, "critiques": parsed["critiques"], "git": git_res}


def toggle_critique(state_dir: Path, project_id: str, index: int, done: bool | None = None) -> dict[str, Any]:
    """勾銷或重開指定專案 NOW.md 中第 index 條不滿意待改。"""
    target = safe_status_now_path(state_dir, project_id)
    if not target.is_file():
        raise FileNotFoundError(f"找不到 {project_id} 的 NOW.md")

    lines = read_utf8(target).replace("\r\n", "\n").splitlines()
    bounds = _find_critique_section_bounds(lines)
    if bounds is None:
        raise ValueError("NOW.md 中沒有不滿意待改區塊")
    sec_start, sec_end = bounds

    item_idx = 0
    changed = False
    for line_no in range(sec_start + 1, sec_end):
        ln = lines[line_no]
        cb = CHECKBOX_RE.match(ln)
        if cb and not _is_empty_item(cb.group(2)):
            if item_idx == index:
                cur_done = cb.group(1).lower() == "x"
                nxt_done = (not cur_done) if done is None else bool(done)
                mark = "x" if nxt_done else " "
                lines[line_no] = f"- [{mark}] {cb.group(2).strip()}"
                changed = True
                break
            item_idx += 1
            continue
        bm = BULLET_RE.match(ln)
        if bm and not _is_empty_item(bm.group(1)):
            if item_idx == index:
                nxt_done = True if done is None else bool(done)
                mark = "x" if nxt_done else " "
                lines[line_no] = f"- [{mark}] {bm.group(1).strip()}"
                changed = True
                break
            item_idx += 1

    if not changed:
        raise IndexError(f"找不到第 {index} 條不滿意待改項目")

    final_text = "\n".join(lines).rstrip("\n") + "\n"
    write_utf8_atomic(target, final_text)
    git_res = _maybe_git_commit_status(state_dir, target, f"cockpit({project_id}): 更新不滿意待改狀態")
    parsed = parse_now_md(final_text)
    return {"ok": True, "project_id": project_id, "critiques": parsed["critiques"], "git": git_res}


# ---------- 本地 Git 與 T3 CLI 探測 ----------

def probe_git(project_path: Path, now_updated_at: datetime | None = None) -> dict[str, Any]:
    """純唯讀探測本地 Git 狀態。"""
    if not project_path.is_dir():
        return {"available": False, "reason": "本機無此目錄"}
    rc_top, top_out, _ = _run_cmd(["git", "rev-parse", "--is-inside-work-tree"], cwd=project_path, timeout=5)
    if rc_top != 0 or top_out.strip() != "true":
        return {"available": False, "reason": "非 Git 儲存庫"}

    _, branch_out, _ = _run_cmd(["git", "branch", "--show-current"], cwd=project_path, timeout=5)
    branch = branch_out.strip() or "(detached)"

    _, status_out, _ = _run_cmd(["git", "status", "--porcelain"], cwd=project_path, timeout=6)
    dirty_lines = [ln for ln in status_out.splitlines() if ln.strip()]

    rc_log, log_out, _ = _run_cmd(["git", "log", "-1", "--format=%h%x1f%cI%x1f%s"], cwd=project_path, timeout=5)
    last_hash = ""
    last_commit_at: str | None = None
    last_subject = ""
    if rc_log == 0 and log_out.strip():
        parts = log_out.strip().split("\x1f")
        if len(parts) >= 3:
            last_hash = parts[0].strip()
            last_commit_at = iso_utc(parse_timestamp(parts[1]))
            last_subject = parts[2].strip()

    ahead, behind = 0, 0
    rc_ab, ab_out, _ = _run_cmd(["git", "rev-list", "--left-right", "--count", "HEAD...@{upstream}"], cwd=project_path, timeout=5)
    if rc_ab == 0 and ab_out.strip():
        nums = ab_out.strip().split()
        if len(nums) == 2 and nums[0].isdigit() and nums[1].isdigit():
            ahead, behind = int(nums[0]), int(nums[1])

    commits_since_now = 0
    if now_updated_at is not None and last_commit_at:
        last_dt = parse_timestamp(last_commit_at)
        if last_dt and (last_dt - now_updated_at) > timedelta(minutes=10):
            since_iso = iso_utc(now_updated_at + timedelta(seconds=1))
            rc_cnt, cnt_out, _ = _run_cmd(["git", "rev-list", "--count", f"--since={since_iso}", "HEAD"], cwd=project_path, timeout=5)
            if rc_cnt == 0 and cnt_out.strip().isdigit():
                commits_since_now = int(cnt_out.strip())
            else:
                commits_since_now = 1

    return {
        "available": True,
        "branch": branch,
        "dirty_count": len(dirty_lines),
        "ahead": ahead,
        "behind": behind,
        "last_hash": last_hash,
        "last_commit_at": last_commit_at,
        "last_subject": last_subject,
        "commits_since_now": commits_since_now,
    }


def _find_t3_cli(*, environ: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    env = os.environ if environ is None else environ
    is_win = os.name == "nt"
    exe_names = ("t3.cmd", "t3.exe", "t3") if is_win else ("t3",)
    if environ is None:
        for name in exe_names:
            found = shutil.which(name)
            if found:
                return found
    else:
        path_val = env.get("PATH")
        if path_val:
            for name in exe_names:
                found = shutil.which(name, path=path_val)
                if found:
                    return found

    base_home = Path(home) if home is not None else Path.home()
    candidates: list[Path] = []
    t3_home = env.get("T3CODE_HOME", "").strip()
    if t3_home:
        for name in exe_names:
            candidates.append(Path(t3_home) / "bin" / name)
    for name in exe_names:
        candidates.append(base_home / ".t3" / "bin" / name)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def rewrite_t3_link(original_link: str | None, t3_base_url: str) -> str:
    """若有設定個人 T3 base URL（如 Tailscale Serve），改寫成對應連結；否則保留原 link。"""
    link = str(original_link or "").strip()
    base = t3_base_url.strip().rstrip("/")
    if not link:
        return base
    if link.startswith("t3-thread://v2/"):
        link = "https://app.t3.codes/threads/" + link.removeprefix("t3-thread://v2/")
    if link.startswith("t3://thread/"):
        # 舊格式沒有環境 ID，無法還原可供手機開啟的網頁網址。
        return ""
    if not base:
        return link
    parsed = urlparse(link)
    if parsed.path.startswith("/threads/"):
        return f"{base}{parsed.path}"
    return link


STATUS_TAG_RE = re.compile(r"^\s*(【(?:等你決定|卡住|進行中|完成待收尾)】)")
NEEDS_ME_TAGS = ("【等你決定】", "【卡住】")
IN_PROGRESS_TAG = "【進行中】"
DONE_TAG = "【完成待收尾】"
RUNNING_STATES = ("running", "starting", "preparing", "queued")
FAILED_STATES = ("failed", "interrupted")
TAG_CACHE_MAX = 1500
TAG_CACHE_VERSION = 18  # v18 起硬停吞尾封殺懸空 \ / 與緊接硬停之非法起點外洩，且 _classify_glued_slash 跳詞不再吞越 \、//、:、../ 與尾端懸空 /
TAG_FETCH_TIMEOUT_S = 6
SCHEDULE_HINT_RE = re.compile(r"排程|回查|schedule|cron", re.IGNORECASE)
_COMMIT_SHA_RE = re.compile(r"`([0-9a-f]{7,40})`|\bcommit\s+([0-9a-f]{7,40})\b", re.IGNORECASE)
_FORGE_DELIVERABLE_URL_RE = re.compile(
    r"https://(?:github\.com|gitlab\.com)/[\w.-]+/[\w.-]+/(?:pull/\d+|merge_requests/\d+|commit/[0-9a-f]{7,40}|releases/tag/[^\s)\]]+)",
    re.IGNORECASE,
)
# 顯式定界路徑：Markdown 連結（O(N) 單向掃描）、反引號、雙引號（限 .done 路徑且不含中文斷句標點）、尖括號（限 .done 路徑）
_BACKTICK_SPAN_RE = re.compile(r"`([^`\r\n]+)`")
_DQUOTE_SPAN_RE = re.compile(r'"([^\s"\r\n][^"\r\n，。；、：]*\.done)"', re.IGNORECASE)
_ANGLE_SPAN_RE = re.compile(r"<([^\s<>\r\n][^<>\r\n]*\.done)>", re.IGNORECASE)
# 確定性 O(N) 裸路徑詞法掃描器（預索引 URI + 單向消費、零回溯：每段起點一旦命中必整段抹除，絕不回退較短前綴或外洩尾段）
# 硬停字元收斂為換行、反引號、雙引號與中文句間斷句標點（若硬停前尚未出現 .done，會一併吞除緊黏後方的非空白尾段防外洩）
_HARD_STOP_CHARS = frozenset("\r\n`\"，。；、")
_URI_STOP_CHARS = frozenset(" \t\r\n)\"`'<>|，。；、：！？（）「」『』【】*")
_DONE_AFTER_STOP_CHARS = frozenset(")]}>([{,;'\"!*，。；、：！？（）「」『』【】|<>")
_PUNCT_AFTER_DOT_OR_Q = frozenset(" \t\r\n,;:)]}>\"'`，。；、：！？（）「」『』【】|<>*")
_POSIX_LB_CHARS = frozenset(" \t\r\n([<{,;)]}\"'=：，。；、！？（【「『）】」』|*`")
_SCHEME_PREV_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_WIN_PREV_FORBID = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_\\/.?")
_BRACKET_OPEN_TO_CLOSE: dict[str, str] = {
    "(": ")", "（": "）", "[": "]", "【": "】", "{": "}", "「": "」", "『": "』",
}
_BRACKET_CLOSE_TO_OPEN: dict[str, str] = {v: k for k, v in _BRACKET_OPEN_TO_CLOSE.items()}
_OUTER_CLOSE_FOLLOW_CHARS = frozenset(" \t\r\n,;:.!?)]}）】」』`\"<>|，。；、：！？*")
_WORD_SEP_CHARS = frozenset(" \t\r\n,;|<>\"'`，。；、：!！？*()[]{}（）【】「」『』")
# 純相對 token 切分：保留括號、撇號與 ：！？*，避免把 M1：final.done、report（v2）.done、O'Brien.done 或 missing(1)final.done 切碎
_RAW_TOKEN_SPLIT_RE = re.compile(r"[\s,;|<>\"`，。；、]+")
_OUTER_DELIM_PAIRS: tuple[tuple[str, str], ...] = (
    ("(", ")"), ("（", "）"), ("[", "]"), ("【", "】"), ("{", "}"), ("「", "」"), ("『", "』"), ("'", "'"), ("*", "*"),
)
_DONE_FOLLOWED_BY_OPEN_RE = re.compile(r"^(.+?\.done)([(\[（【「『：！？*].*)$", re.IGNORECASE)
_INNER_BRACKET_DONE_RE = re.compile(
    r"[(\[（【「『]([^()\[\]（）【】「」『』]+?\.done)[)\]）】」』]",
    re.IGNORECASE,
)


_HEX_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")


def _git_commit_exists(project_path: Path | None, sha: str) -> bool:
    """嚴格驗證 sha 在該專案 git 物件庫中對應到唯一一個 commit 物件雜湊
    （使用 --disambiguate 只查物件雜湊前綴，絕不把同名分支／tag 如 deadbee 誤當提交）。"""
    cand = str(sha or "").strip()
    if project_path is None or not _HEX_SHA_RE.fullmatch(cand):
        return False
    try:
        if not project_path.is_dir() or not (project_path / ".git").exists():
            return False
    except OSError:
        return False
    low = cand.lower()
    rc, out, _err = _run_cmd(
        ["git", "--no-replace-objects", "-C", str(project_path), "rev-parse", f"--disambiguate={low}"],
        timeout=3,
    )
    if rc != 0:
        return False
    matches = [ln.strip().lower() for ln in out.splitlines() if ln.strip()]
    if len(matches) != 1 or not matches[0].startswith(low) or not _HEX_SHA_RE.fullmatch(matches[0]):
        return False
    rc_t, out_t, _err_t = _run_cmd(
        ["git", "--no-replace-objects", "-C", str(project_path), "cat-file", "-t", matches[0]],
        timeout=3,
    )
    return rc_t == 0 and out_t.strip() == "commit"


_WIN_DRIVE_REL_RE = re.compile(r"\A[A-Za-z]:(?![\\/])")
_WIN_ABS_PATH_RE = re.compile(r"\A[A-Za-z]:[\\/]")


def _is_strict_abs_path(txt: str) -> bool:
    """嚴格判定是否為無 cwd 相依性的絕對路徑（排除 Windows 磁碟機相對路徑 C:foo、根相對 \\foo 與 UNC）。"""
    if not txt or _WIN_DRIVE_REL_RE.match(txt) or txt.startswith(("\\\\", "//")):
        return False
    p = Path(txt)
    if os.name == "nt":
        return bool(_WIN_ABS_PATH_RE.match(txt)) and p.is_absolute()
    return txt.startswith("/") and p.is_absolute()


def _resolve_local_file(
    raw_target: str, project_path: Path | None, *, allow_fragment: bool = False
) -> Path | None:
    """解析交付檔或 .done 路徑並回傳規範化絕對路徑：
    - 嚴格拒絕 Windows 磁碟機相對路徑（如 C:deliver.md）、根相對（/foo、\\foo）、UNC 與逃逸出 project_path 的相對路徑；
    - 嚴格絕對路徑／本機 file:// 直接驗證存在並回 resolve() 後的絕對路徑；
    - 相對路徑一律只相對於 project_path.resolve() 解析並驗證 is_relative_to(proj_root)，絕不依賴行程 cwd；
    - 預設 allow_fragment=False（.done 絕不剝離 #/?，保護 report #42.done 且杜絕 real.done#missing.done 誤放行）；
      僅 Markdown 交付連結開啟 allow_fragment=True，並一律先查原檔名再退回剝離 #/?。"""
    target = str(raw_target or "").strip().strip("`<>\"")
    if len(target) >= 2 and target[0] == "'" and target[-1] == "'":
        target = target[1:-1].strip()
    if not target:
        return None
    low = target.lower()
    if low.startswith("file://"):
        try:
            sp = urlsplit(target)
        except ValueError:
            return None
        if sp.netloc and sp.netloc.lower() != "localhost":
            return None
        if not allow_fragment and (sp.fragment or sp.query or "#" in target or "?" in target):
            return None
        path_str = unquote(sp.path)
        if os.name == "nt" and len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        if not _is_strict_abs_path(path_str):
            return None
        cand = Path(path_str)
        try:
            if len(path_str) > 32767 or not cand.is_file():
                return None
            resolved = cand.resolve()
            return resolved if resolved.is_file() else None
        except (OSError, ValueError):
            return None
    if "://" in target or len(target) > 32767:
        return None
    # 辨識 Windows 合法擴展長路徑前綴 \\?\<Drive>:\（避免把前綴內的 ? 當成 query 截斷；\\?\UNC\ 仍拒絕）
    if os.name == "nt" and target.startswith("\\\\?\\") and _WIN_ABS_PATH_RE.match(target[4:]):
        ext_cands = [target]
        if allow_fragment:
            tail = target[4:].split("#", 1)[0].split("?", 1)[0]
            if tail and _WIN_ABS_PATH_RE.match(tail) and f"\\\\?\\{tail}" != target:
                ext_cands.append(f"\\\\?\\{tail}")
        for clean_ext in ext_cands:
            try:
                p_ext = Path(clean_ext)
                if not p_ext.is_file():
                    continue
                resolved = p_ext.resolve()
                if resolved.is_file():
                    return resolved
            except (OSError, ValueError):
                continue
        return None
    cands = [target]
    if allow_fragment:
        stripped = target.split("#", 1)[0].split("?", 1)[0]
        if stripped and stripped != target:
            cands.append(stripped)
    for clean in cands:
        if not clean or _WIN_DRIVE_REL_RE.match(clean) or clean.startswith(("\\\\", "//")):
            continue
        if _is_strict_abs_path(clean):
            try:
                p_abs = Path(clean)
                if not p_abs.is_file():
                    continue
                resolved = p_abs.resolve()
                if resolved.is_file():
                    return resolved
            except (OSError, ValueError):
                continue
            continue
        # 純專案相對路徑：嚴格拒絕根相對前綴（Windows 的 /foo、\foo）與任何磁碟機前綴，一律限制在 project_path 內
        if project_path is None or clean.startswith(("/", "\\")):
            continue
        if _WIN_DRIVE_REL_RE.match(clean) or _WIN_ABS_PATH_RE.match(clean):
            continue
        p_rel = Path(clean)
        if p_rel.drive or p_rel.root:
            continue
        try:
            proj_root = project_path.resolve()
            raw_cand = proj_root / p_rel
            if not raw_cand.is_file():
                continue
            cand = raw_cand.resolve()
            if cand.is_relative_to(proj_root) and cand.is_file():
                return cand
        except (OSError, ValueError):
            continue
    return None


def _is_existing_abs_file(raw_path: str) -> bool:
    """只接受嚴格絕對路徑並查驗磁碟檔案存在（拒絕相對路徑、Windows 磁碟機相對路徑 C:foo 與 UNC）。"""
    txt = str(raw_path or "").strip()
    if not _is_strict_abs_file_str(txt):
        return False
    try:
        return Path(txt).is_file()
    except OSError:
        return False


def _is_strict_abs_file_str(txt: str) -> bool:
    if not txt:
        return False
    if os.name == "nt" and txt.startswith("\\\\?\\") and _WIN_ABS_PATH_RE.match(txt[4:]):
        return True
    return _is_strict_abs_path(txt)


def _verify_deliverable_ref(deliver_ref: str, project_path: Path | None = None) -> bool:
    """實時重驗已記錄的可重查交付座標（commit:<sha>、GitHub/GitLab URL 或磁碟絕對路徑檔）。"""
    ref = str(deliver_ref or "").strip()
    if not ref:
        return False
    if ref.startswith("commit:"):
        sha = ref.split(":", 1)[1].strip()
        return bool(sha) and _git_commit_exists(project_path, sha)
    if ref.startswith(("https://", "http://")):
        return bool(_FORGE_DELIVERABLE_URL_RE.fullmatch(ref))
    return _is_existing_abs_file(ref)


def _strip_md_link_title(raw: str) -> str:
    """嚴格 O(N) 剝除 Markdown 連結末尾可選的引號標題（如 `path "title"`），杜絕大量空白觸發正則平方回溯。"""
    s = raw.strip()
    if len(s) >= 3 and s.endswith('"'):
        open_q = s.rfind('"', 0, len(s) - 1)
        if open_q > 0 and s[open_q - 1].isspace():
            return s[:open_q].rstrip()
    return s


def _extract_and_strip_md_links(text: str) -> tuple[list[str], str]:
    """嚴格 O(N) 單向掃描 Markdown 連結 `](...)`（支援尖括號 `<...>` 與一層平衡括號如 `Program Files (x86)`），
    回傳 (targets, stripped_text)，杜絕大量未閉合 `](` 觸發平方回溯。"""
    if "](" not in text or ")" not in text:
        return [], text
    n = len(text)
    targets: list[str] = []
    out: list[str] = []
    has_gt = ">" in text
    pos = 0
    while pos < n:
        idx = text.find("](", pos)
        if idx == -1:
            out.append(text[pos:])
            break
        start = idx + 2
        if start < n and text[start] == "<":
            if has_gt:
                gt = text.find(">", start + 1)
                if gt == -1:
                    has_gt = False
                elif gt + 1 < n and text[gt + 1] == ")":
                    seg = text[start + 1 : gt]
                    if "\r" not in seg and "\n" not in seg:
                        raw = seg.strip()
                        if raw:
                            targets.append(raw)
                        out.append(text[pos:idx])
                        out.append(" ")
                        pos = gt + 2
                        continue
            out.append(text[pos : idx + 2])
            pos = idx + 2
            continue
        j = start
        depth = 0
        closed = -1
        while j < n:
            ch = text[j]
            if ch in "\r\n":
                break
            if ch == "(":
                if depth >= 1:
                    break
                depth += 1
            elif ch == ")":
                if depth == 0:
                    closed = j
                    break
                depth -= 1
            elif ch == "]" and j + 1 < n and text[j + 1] == "(":
                break
            j += 1
        if closed != -1:
            raw = _strip_md_link_title(text[start:closed])
            if raw:
                targets.append(raw)
            out.append(text[pos:idx])
            out.append(" ")
            pos = closed + 1
        else:
            adv = max(idx + 2, j)
            out.append(text[pos:adv])
            pos = adv
    return targets, "".join(out)


def _iter_md_link_targets(body: str) -> Iterator[str]:
    targets, _ = _extract_and_strip_md_links(body)
    yield from targets


def _find_deliverable(body: str, project_path: Path | None = None) -> tuple[bool, str]:
    """檢查回覆是否帶有可重查的實際交付（GitHub/GitLab PR/commit URL、磁碟存在之交付檔、或專案 git 真實存在的 commit）；
    不放行背景參考連結（example.invalid）與不存在的 commit hash（例如 commit deadbee）。"""
    m_url = _FORGE_DELIVERABLE_URL_RE.search(body)
    if m_url:
        return True, m_url.group(0)
    for target in _iter_md_link_targets(body):
        if _FORGE_DELIVERABLE_URL_RE.fullmatch(target):
            return True, target
        found = _resolve_local_file(target, project_path, allow_fragment=True)
        if found is not None:
            return True, str(found)
    for m in _COMMIT_SHA_RE.finditer(body):
        sha = m.group(1) or m.group(2) or ""
        if sha and _git_commit_exists(project_path, sha):
            return True, f"commit:{sha}"
    return False, ""


def _is_wrapped_by_pair(txt: str, left: str, right: str) -> bool:
    if len(txt) < 2 or txt[0] != left or txt[-1] != right:
        return False
    if left == right:
        return True
    depth = 0
    for idx, ch in enumerate(txt):
        if ch == left:
            depth += 1
        elif ch == right:
            depth -= 1
            if depth == 0:
                return idx == len(txt) - 1
    return False


def _strip_outer_delims(txt: str) -> str:
    cur = txt.strip()
    for _ in range(4):
        nxt = cur.rstrip(".,;:")
        changed = False
        for lch, rch in _OUTER_DELIM_PAIRS:
            if _is_wrapped_by_pair(nxt, lch, rch):
                cur = nxt[1:-1].strip()
                changed = True
                break
        if not changed:
            return cur
    return cur


def _is_posix_lb(line: str, idx: int) -> bool:
    if idx == 0:
        return True
    prev = line[idx - 1]
    if prev in _POSIX_LB_CHARS:
        return True
    if prev == ">":
        # 允許 HTML 標籤後如 <br>/abs，排除箭頭 ->/ 與 =>/
        return idx < 2 or line[idx - 2] not in ("-", "=")
    if prev == ":":
        # 允許行首 :\、非 ASCII/非字母冒號（路徑:\）與多字母標籤冒號（path:\），排除單字母磁碟機 C:\
        if idx == 1:
            return True
        p2 = line[idx - 2]
        if not (p2.isascii() and p2.isalpha()):
            return True
        return idx >= 3 and line[idx - 3].isascii() and line[idx - 3].isalpha()
    return False


def _done_stop_next_idx(line: str, j: int, span_start: int) -> int | None:
    """若位置 j 剛結束 .done 且此處為合法停止邊界，回傳 j；
    若為連續 ./? 續接（如 .done..bak）回傳跳過後的下一個索引（> j，不停）；否則回傳 None。"""
    if j < span_start + 5 or line[j - 5 : j].lower() != ".done":
        return None
    n = len(line)
    c = line[j]
    if c in _DONE_AFTER_STOP_CHARS:
        return j
    if c == ":" and (j + 1 == n or line[j + 1] in _PUNCT_AFTER_DOT_OR_Q or not line[j + 1].isascii()):
        return j
    if c in ".?":
        m = j + 1
        while m < n and line[m] == c:
            m += 1
        if m == n or line[m] in _PUNCT_AFTER_DOT_OR_Q:
            return j
        return m
    return None


def _index_uri_starts(line: str) -> dict[int, tuple[str, int]]:
    """O(N) 預掃描整行所有 `://` 並反推最左 scheme 起點，消除逐字元重跑正則的平方退化。"""
    if "://" not in line:
        return {}
    starts: dict[int, tuple[str, int]] = {}
    n = len(line)
    pos = 0
    min_left = 0
    while True:
        sep = line.find("://", pos)
        if sep == -1:
            break
        left = sep
        while left > min_left and line[left - 1] in _SCHEME_PREV_CHARS:
            left -= 1
        scheme = line[left:sep]
        after = sep + 3
        if scheme:
            low_s = scheme.lower()
            glued_digit = left > 0 and line[left - 1].isdigit()
            if low_s == "file" and not glued_digit:
                if after < n and line[after] == "/":
                    starts[left] = ("valid", after + 1)
                elif line[after : after + 10].lower() == "localhost/":
                    starts[left] = ("valid", after + 10)
                else:
                    starts[left] = ("invalid", after)
            elif low_s.endswith("file"):
                # 如 1file:///、１file:/// 或 xfile:/// 黏著畸形前綴：整段標為 invalid 抹除
                starts[left] = ("invalid", after)
            elif any(c.isascii() and c.isalpha() for c in scheme):
                starts[left] = ("invalid_uri", after)
        min_left = after
        pos = after
    return starts


def _is_win_prev_glued(line: str, idx: int) -> bool:
    if idx <= 0:
        return False
    prev = line[idx - 1]
    return prev in _WIN_PREV_FORBID or prev.isdigit()


def _match_bare_start(
    line: str, idx: int, uri_starts: dict[int, tuple[str, int]]
) -> tuple[str, int] | None:
    """嚴格 O(1) 辨識游標 idx 之裸路徑／URI 起點，回傳 (kind, prefix_end)；未命中回 None。
    kind 值：valid、invalid、invalid_uri、invalid_win_rel。"""
    uri_hit = uri_starts.get(idx)
    if uri_hit is not None:
        return uri_hit
    n = len(line)
    if idx >= n:
        return None
    ch = line[idx]
    if ch.isascii() and ch.isalpha():
        if idx + 2 < n and line[idx + 1] == ":":
            nxt = line[idx + 2]
            if nxt in ("\\", "/"):
                if _is_win_prev_glued(line, idx):
                    return "invalid", idx + 3
                return "valid", idx + 3
            if not nxt.isspace():
                if not _is_win_prev_glued(line, idx):
                    return "invalid_win_rel", idx + 2
                prev = line[idx - 1]
                if not (prev.isascii() and prev.isalpha()):
                    return "invalid", idx + 2
        return None
    if ch == "\\":
        if idx + 1 < n and line[idx + 1] == "\\":
            if idx > 0 and line[idx - 1] == "\\":
                return None
            if (
                idx + 6 < n
                and line[idx + 2] == "?"
                and line[idx + 3] == "\\"
                and line[idx + 4].isascii()
                and line[idx + 4].isalpha()
                and line[idx + 5] == ":"
                and line[idx + 6] in ("\\", "/")
            ):
                if _is_win_prev_glued(line, idx):
                    return "invalid", idx + 7
                return "valid", idx + 7
            return "invalid", idx + 2
        if (
            _is_posix_lb(line, idx)
            and idx + 1 < n
            and not line[idx + 1].isspace()
            and line[idx + 1] not in _HARD_STOP_CHARS
        ):
            return "invalid", idx + 1
        return None
    if ch == "/":
        if idx + 1 < n and line[idx + 1] == "/":
            if idx > 0 and line[idx - 1] == "/":
                return None
            return "invalid", idx + 2
        if (
            _is_posix_lb(line, idx)
            and idx + 1 < n
            and not line[idx + 1].isspace()
            and line[idx + 1] not in _HARD_STOP_CHARS
        ):
            return "valid", idx + 1
        return None
    if ch == ".":
        if idx + 2 < n and line[idx + 1] == "." and line[idx + 2] in ("\\", "/"):
            return "invalid", idx + 3
        if idx + 1 < n and line[idx + 1] in ("\\", "/") and _is_posix_lb(line, idx):
            return "valid", idx + 2
    return None


def _classify_glued_slash(
    line: str, idx: int, word_start: int, uri_starts: dict[int, tuple[str, int]]
) -> tuple[str, int, int] | None:
    """頂層與硬停吞尾共用之單一真相判定：
    辨識非 _is_posix_lb 的黏著單反斜線（1\\、見\\、~\\、報告\\）與黏著／相對單正斜線（1/tmp/...、->/、報告/ok.done）。
    回傳：
      - ("valid"|"invalid", word_start, idx + 1)：啟動跨空白 span 消費；
      - ("skip", idx, w_end)：自然語言斜線詞（CI/CD）或全數字分數／日期（1/2、2026/12/01），一次跳至 w_end 維持 O(N)；
      - None：非上述起點。"""
    n = len(line)
    ch = line[idx]
    if (
        ch == "\\"
        and idx + 1 < n
        and line[idx + 1] != "\\"
        and not line[idx + 1].isspace()
        and line[idx + 1] not in _HARD_STOP_CHARS
    ):
        prefix_word = line[word_start:idx]
        if not prefix_word or prefix_word.isdigit() or not prefix_word[0].isalpha():
            return "invalid", word_start, idx + 1
        return "valid", word_start, idx + 1
    if (
        ch == "/"
        and idx + 1 < n
        and line[idx + 1] != "/"
        and not line[idx + 1].isspace()
        and line[idx + 1] not in _HARD_STOP_CHARS
    ):
        prefix_word = line[word_start:idx]
        w_end = idx + 1
        while (
            w_end < n
            and not line[w_end].isspace()
            and line[w_end] not in _WORD_SEP_CHARS
            and line[w_end] not in ("\\", ":")
            and w_end not in uri_starts
        ):
            if line[w_end] == "/" and w_end + 1 < n and line[w_end + 1] == "/":
                break
            if (
                line[w_end] == "."
                and w_end + 2 < n
                and line[w_end + 1] == "."
                and line[w_end + 2] in ("\\", "/")
            ):
                break
            stop_res = _done_stop_next_idx(line, w_end, word_start)
            if stop_res == w_end:
                break
            if stop_res is not None:
                w_end = stop_res
                continue
            w_end += 1
        full_word = line[word_start:w_end]
        if idx == word_start or not line[idx - 1].isalnum():
            return "invalid", word_start, idx + 1
        if prefix_word.isdigit():
            if w_end > idx + 1 and all(seg.isdigit() for seg in full_word.split("/")):
                return "skip", idx, w_end
            return "invalid", word_start, idx + 1
        if full_word.lower().endswith(".done"):
            return "valid", word_start, idx + 1
        if w_end > idx + 1 and line[w_end - 1] == "/":
            w_end -= 1
        if w_end == idx + 1:
            return None
        return "skip", idx, w_end
    return None


def _scan_bare_paths(
    line: str, on_valid: Callable[[str], None], uri_starts: dict[int, tuple[str, int]] | None = None
) -> str:
    """嚴格 O(N) 單向詞法掃描一行裸文：
    - 命中任何路徑／URI 起點（含跨平台黏著 / 與 \\ 前綴）時單向消費至硬停邊界並整段抹除，絕不回溯或外洩尾段；
    - 連續空白與連續句點／問號皆單次跳躍推進，消除平方效能退化；
    - 頂層與硬停吞尾共用 _match_bare_start 與 _classify_glued_slash，確保行為 100% 一致無規則分歧。"""
    n = len(line)
    if uri_starts is None:
        uri_starts = _index_uri_starts(line)
    out: list[str] = []
    open_before: dict[str, int] = {k: 0 for k in _BRACKET_OPEN_TO_CLOSE}
    word_start = 0
    word_out_idx = 0
    i = 0
    while i < n:
        started = _match_bare_start(line, i, uri_starts)
        span_start = i
        if started is None:
            glued = _classify_glued_slash(line, i, word_start, uri_starts)
            if glued is not None:
                g_kind, g_start, g_end = glued
                if g_kind == "skip":
                    out.append(line[i:g_end])
                    i = g_end
                    word_start = g_end
                    word_out_idx = len(out)
                    continue
                del out[word_out_idx:]
                span_start = g_start
                started = (g_kind, g_end)
        if started is None:
            ch = line[i]
            out.append(ch)
            if ch in _BRACKET_OPEN_TO_CLOSE:
                open_before[ch] += 1
            elif ch in _BRACKET_CLOSE_TO_OPEN:
                op = _BRACKET_CLOSE_TO_OPEN[ch]
                if open_before[op] > 0:
                    open_before[op] -= 1
            i += 1
            if ch.isspace() or ch in _WORD_SEP_CHARS or ch == ":":
                word_start = i
                word_out_idx = len(out)
            continue
        kind, prefix_end = started
        j = prefix_end
        if kind == "invalid_uri":
            bdepth = 0
            while j < n:
                c = line[j]
                if c == "[":
                    bdepth += 1
                    j += 1
                    continue
                if c == "]" and bdepth > 0:
                    bdepth -= 1
                    j += 1
                    continue
                if c in _URI_STOP_CHARS or (c == "]" and bdepth == 0):
                    break
                if c in ",;":
                    if j >= span_start + 5 and line[j - 5 : j].lower() == ".done":
                        break
                    if j + 1 < n and _match_bare_start(line, j + 1, uri_starts) is not None:
                        break
                j += 1
            out.append(" ")
            i = j
            word_start = i
            word_out_idx = len(out)
            continue
        local_depth: dict[str, int] = {k: 0 for k in _BRACKET_OPEN_TO_CLOSE}
        while True:
            hard_stopped_ch = ""
            while j < n:
                c = line[j]
                if c in _HARD_STOP_CHARS:
                    hard_stopped_ch = c
                    break
                stop_res = _done_stop_next_idx(line, j, span_start)
                if stop_res == j:
                    break
                if stop_res is not None:
                    j = stop_res
                    continue
                just_done = j >= span_start + 5 and line[j - 5 : j].lower() == ".done"
                if c.isspace():
                    k = j + 1
                    while k < n and line[k].isspace():
                        k += 1
                    if k == n:
                        j = n
                        break
                    if just_done and line[k] in "([（【「『":
                        break
                    nxt = _match_bare_start(line, k, uri_starts)
                    if nxt is not None and (just_done or nxt[0] != "invalid_win_rel"):
                        break
                    j = k
                    continue
                if c in _BRACKET_OPEN_TO_CLOSE:
                    local_depth[c] += 1
                elif c in _BRACKET_CLOSE_TO_OPEN:
                    op = _BRACKET_CLOSE_TO_OPEN[c]
                    if local_depth[op] > 0:
                        local_depth[op] -= 1
                    elif open_before[op] > 0 and (
                        j + 1 == n
                        or line[j + 1] in _OUTER_CLOSE_FOLLOW_CHARS
                        or _match_bare_start(line, j + 1, uri_starts) is not None
                    ):
                        break
                j += 1
            span_end = j
            if kind == "valid":
                span = line[span_start:span_end]
                pos = span.lower().rfind(".done")
                if pos != -1:
                    end_pos = pos + 5
                    tail = span[end_pos:]
                    if not tail or tail[0].isspace():
                        on_valid(span[:end_pos])
            if hard_stopped_ch and hard_stopped_ch not in "\r\n":
                ended_at_done = span_end >= span_start + 5 and line[span_end - 5 : span_end].lower() == ".done"
                if not ended_at_done:
                    # 路徑中段硬停且硬停點前未緊接 .done：與頂層共用 _match_bare_start / _classify_glued_slash 單向吞尾，
                    # 遇黏著 \ 或斜線路徑即時以 invalid 重進跨空白消費；尾段含懸空 \ / 或緊接硬停之非法起點亦於空白處續以 invalid 消費
                    j += 1
                    t_word_start = j
                    tail_local_depth: dict[str, int] = {k: 0 for k in _BRACKET_OPEN_TO_CLOSE}
                    reenter_span: tuple[int, int] | None = None
                    dangling_outer = False
                    dangling_inner = False
                    while j < n and not line[j].isspace() and line[j] not in "\r\n":
                        bare_hit = _match_bare_start(line, j, uri_starts)
                        if bare_hit is not None:
                            b_kind, b_end = bare_hit
                            if b_kind in ("invalid", "invalid_win_rel") and b_end < n and line[b_end] in _HARD_STOP_CHARS:
                                if any(tail_local_depth.values()):
                                    dangling_inner = True
                                else:
                                    dangling_outer = True
                                j = b_end
                                t_word_start = j
                                continue
                            break
                        c_tail = line[j]
                        if c_tail in _BRACKET_CLOSE_TO_OPEN:
                            op = _BRACKET_CLOSE_TO_OPEN[c_tail]
                            if tail_local_depth[op] == 0 and open_before[op] > 0:
                                break
                        glued = _classify_glued_slash(line, j, t_word_start, uri_starts)
                        if glued is not None:
                            g_kind, g_start, g_end = glued
                            if g_kind == "skip":
                                j = g_end
                                t_word_start = j
                                continue
                            reenter_span = (g_start, g_end)
                            break
                        if c_tail in ("\\", "/"):
                            nxt_is_paired_close = False
                            if j + 1 < n and line[j + 1] in _BRACKET_CLOSE_TO_OPEN:
                                op_nxt = _BRACKET_CLOSE_TO_OPEN[line[j + 1]]
                                nxt_is_paired_close = tail_local_depth[op_nxt] > 0 or open_before[op_nxt] > 0
                            if not nxt_is_paired_close and (
                                j + 1 == n
                                or line[j + 1].isspace()
                                or line[j + 1] in _HARD_STOP_CHARS
                                or line[j + 1] in _WORD_SEP_CHARS
                                or line[j + 1] == ":"
                            ):
                                if any(tail_local_depth.values()):
                                    dangling_inner = True
                                else:
                                    dangling_outer = True
                        if c_tail in _BRACKET_OPEN_TO_CLOSE:
                            tail_local_depth[c_tail] += 1
                        elif c_tail in _BRACKET_CLOSE_TO_OPEN:
                            op = _BRACKET_CLOSE_TO_OPEN[c_tail]
                            if tail_local_depth[op] > 0:
                                tail_local_depth[op] -= 1
                        j += 1
                        if c_tail in _WORD_SEP_CHARS or c_tail == ":":
                            t_word_start = j
                    has_unclosed_tail = any(tail_local_depth.values())
                    for bk, bv in tail_local_depth.items():
                        if bv:
                            open_before[bk] += bv
                    if reenter_span is not None:
                        kind = "invalid"
                        span_start, j = reenter_span
                        local_depth = {k: 0 for k in _BRACKET_OPEN_TO_CLOSE}
                        continue
                    if j < n and line[j].isspace() and (dangling_outer or (dangling_inner and has_unclosed_tail)):
                        kind = "invalid"
                        span_start = j
                        local_depth = {k: 0 for k in _BRACKET_OPEN_TO_CLOSE}
                        continue
            break
        out.append(" ")
        i = j
        word_start = i
        word_out_idx = len(out)
    return "".join(out)


def _has_inner_bare_start(txt: str) -> bool:
    """檢查雙引號內容是否為「前綴文字 + 空白 + 明確路徑起點」（如 "見 C:\\...\\ok.done"），嚴格 O(N) 避免誤抹。"""
    uri_starts = _index_uri_starts(txt)
    if _match_bare_start(txt, 0, uri_starts) is not None:
        return False
    n = len(txt)
    idx = 0
    while idx < n:
        if txt[idx].isspace():
            while idx < n and txt[idx].isspace():
                idx += 1
            if idx < n:
                nxt = _match_bare_start(txt, idx, uri_starts)
                if nxt is not None and nxt[0] != "invalid_win_rel":
                    return True
        else:
            idx += 1
    return False


def _extract_done_candidates(body: str) -> list[str]:
    """以完整原子單位抽出所有 .done 候選路徑：
    - 優先以顯式定界符（Markdown 連結、反引號、雙引號 .done 路徑、尖括號 .done 路徑）完整保留含空白與特殊字元之合法檔名；
    - 裸文階段以嚴格 O(N) 確定性單向掃描器（`_scan_bare_paths`）消費合法絕對／顯式相對路徑與非法前綴／遠端 URI，
      零回溯絕不回退較短前綴、整段抹除絕不外洩尾段；
    - 最後切分剩餘純相對 token（保留檔名內部括號、撇號與全形冒號，只剝成對外層定界符與 `.done` 後分隔附註）。"""
    if ".done" not in body.lower():
        return []
    cands: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = _strip_outer_delims(val).rstrip(".,;:!！？")
        v = _strip_outer_delims(v).rstrip(".,;:!！？")
        if v and v.lower().endswith(".done") and v not in seen:
            seen.add(v)
            cands.append(v)

    def _expand_raw_token(tok: str, depth: int = 0) -> None:
        if depth > 3 or ".done" not in tok.lower():
            return
        cur = _strip_outer_delims(tok)
        if not cur or ".done" not in cur.lower():
            return
        trimmed = cur.rstrip(".,;:!！？")
        if trimmed.lower().endswith(".done"):
            _add(trimmed)
            return
        m_follow = _DONE_FOLLOWED_BY_OPEN_RE.match(cur)
        if m_follow:
            _add(m_follow.group(1))
            _expand_raw_token(m_follow.group(2), depth + 1)
            return
        if trimmed.endswith((")", "）", "]", "】", "}", "」", "』")):
            for m_in in _INNER_BRACKET_DONE_RE.finditer(trimmed):
                _add(m_in.group(1))

    def _sub_dquote(m: re.Match[str]) -> str:
        inner = m.group(1)
        if _has_inner_bare_start(inner):
            return m.group(0)
        _add(inner)
        return " "

    for line in body.splitlines():
        if ".done" not in line.lower():
            continue
        stripped = line
        if "](" in stripped and ")" in stripped:
            md_targets, stripped = _extract_and_strip_md_links(stripped)
            for target in md_targets:
                _add(target)
        if "`" in stripped:
            for m in _BACKTICK_SPAN_RE.finditer(stripped):
                _add(m.group(1))
            stripped = _BACKTICK_SPAN_RE.sub(" ", stripped)
        if '"' in stripped:
            stripped = _DQUOTE_SPAN_RE.sub(_sub_dquote, stripped)
        if "<" in stripped and ">" in stripped:
            for m in _ANGLE_SPAN_RE.finditer(stripped):
                _add(m.group(1))
            stripped = _ANGLE_SPAN_RE.sub(" ", stripped)
        stripped = _scan_bare_paths(stripped, _add)
        for tok in _RAW_TOKEN_SPLIT_RE.split(stripped):
            _expand_raw_token(tok)
    return cands


def _find_existing_done_marker(body: str, project_path: Path | None = None) -> str:
    """從回覆中擷取完整 .done 檔案路徑並實際查驗磁碟存在；停用 #/? 片段截斷，找不到實體檔回空字串。"""
    for cand in _extract_done_candidates(body):
        found = _resolve_local_file(cand, project_path, allow_fragment=False)
        if found is not None:
            return str(found)
    return ""


def parse_status_tag(text: str | None) -> str:
    """最後一則回覆首行的狀態標籤（只認四個：等你決定、卡住、進行中、完成待收尾）；沒有回空字串。"""
    first = next((ln for ln in str(text or "").splitlines() if ln.strip()), "")
    m = STATUS_TAG_RE.match(first)
    return m.group(1) if m else ""


def _tag_record(thread_id: str, updated_at: str | None, text: str | None,
                *, project_path: Path | None = None) -> dict[str, Any]:
    body = str(text or "")
    first = next((ln for ln in body.splitlines() if ln.strip()), "")
    deliver_ok, deliver_ref = _find_deliverable(body, project_path)
    done_path = _find_existing_done_marker(body, project_path)
    return {
        "v": TAG_CACHE_VERSION,
        "thread_id": thread_id,
        "updated_at": updated_at,
        "status_tag": parse_status_tag(body),
        "first_line": sanitize(first, 160),
        "schedule_hint": bool(SCHEDULE_HINT_RE.search(body)),
        "deliverable_hint": deliver_ok,
        "deliverable_ref": deliver_ref,
        "done_marker": bool(done_path),
        "done_marker_path": done_path,
    }


def _default_t3_show(thread_id: str, timeout: float = TAG_FETCH_TIMEOUT_S) -> str | None:
    """跑 `t3 thread show --messages 1 --json <id>`，回最後一則 assistant 回覆的文字；失敗或找不到 assistant 訊息回 None（未知）。"""
    cli = _find_t3_cli()
    if not cli:
        return None
    req_timeout = float(timeout)
    if req_timeout <= 0:
        return None
    eff_timeout = min(float(TAG_FETCH_TIMEOUT_S), req_timeout)
    rc, out, _err = _run_cmd([cli, "thread", "show", "--messages", "1", "--json", thread_id], timeout=eff_timeout)
    if rc != 0:
        return None
    try:
        doc = json.loads(out)
    except ValueError:
        return None
    msgs = doc.get("messages") if isinstance(doc, dict) else None
    if not isinstance(msgs, list):
        return None
    for msg in reversed(msgs):
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return str(msg.get("text") or "")
    # 僅回傳使用者訊息或沒有任何 assistant 回覆時保留未知（None），不當成「已知無標籤」
    return None


def _call_show_runner(show: Callable[..., str | None], tid: str, timeout_s: float) -> str | None:
    """支援帶 timeout 參數的預設 runner 與單參數測試注入 runner。"""
    if show is _default_t3_show:
        return _default_t3_show(tid, timeout=timeout_s)
    try:
        sig = inspect.signature(show)
        if "timeout" in sig.parameters:
            return show(tid, timeout=timeout_s)
    except (TypeError, ValueError):
        pass
    return show(tid)


def tag_cache_path(state_dir: Path) -> Path:
    return cockpit_dir(state_dir) / "thread-tags-cache.json"


def _load_tag_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    try:
        doc = json.loads(read_utf8(path))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("version") != TAG_CACHE_VERSION:
        return {}
    entries = doc.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(k): v for k, v in entries.items() if isinstance(v, dict) and v.get("v") == TAG_CACHE_VERSION}


def _save_tag_cache(path: Path | None, entries: dict[str, dict[str, Any]]) -> None:
    if path is None:
        return
    try:
        with file_lock(path.with_suffix(".lock")):
            merged = _load_tag_cache(path)
            merged.update(entries)
            if len(merged) > TAG_CACHE_MAX:
                keep = sorted(merged.items(), key=lambda kv: str(kv[1].get("updated_at") or ""), reverse=True)
                merged = dict(keep[:TAG_CACHE_MAX])
            write_utf8_atomic(path, json.dumps({"version": TAG_CACHE_VERSION, "entries": merged}, ensure_ascii=False) + "\n")
    except (OSError, TimeoutError) as exc:
        sys.stderr.write(f"[cockpit] 標籤快取寫入失敗：{sanitize(exc)}\n")


def classify_thread(entry: dict[str, Any]) -> str:
    """單條未結案對話的分流：needs_me / running / harvestable / failed / in_progress / deferred / idle。

    正在執行（running）最優先；已手動暫緩或 T3 snooze 者歸為 deferred（稍後處理，不佔待決與收尾）；
    末句標籤優先：【等你決定】【卡住】一律算 needs_me、【進行中】不算可收尾；主線永遠不算可收尾。
    沒讀到標籤（測試、這台沒有 t3、時間預算用完）時退回舊規則：completed，或子代理 idle，算可收尾。
    讀到了但沒有標籤：只有子代理 completed／idle 算可收尾，頂層對話不猜。
    """
    status = entry.get("status") or "idle"
    tag = entry.get("status_tag") or ""
    if status in RUNNING_STATES:
        return "running"
    if entry.get("manual_deferred") or entry.get("deferred") or entry.get("snoozed"):
        return "deferred"
    if status == "waiting":
        return "needs_me"
    if status in FAILED_STATES:
        return "failed"
    if tag in NEEDS_ME_TAGS:
        return "needs_me"
    if tag == IN_PROGRESS_TAG:
        return "in_progress"
    if entry.get("is_mainline"):
        return "idle"
    if tag == DONE_TAG:
        return "harvestable"
    is_sub = bool(entry.get("is_subagent"))
    if entry.get("tag_known"):
        return "harvestable" if is_sub and status in ("completed", "idle") else "idle"
    if status == "completed" or (status == "idle" and is_sub):
        return "harvestable"
    return "idle"


def _extract_lineage(th: dict[str, Any]) -> tuple[str, str, bool]:
    """解析 T3 對話的父對話與關係，精準判定是否為子代理（subagent）：
    - 僅 creationSource='mcp' 但無父對話者為獨立頂層對話（例如 t3_thread_launch 主線），非子單；
    - 明確標為 fork／branch 等非 subagent 關係者非子單；
    - 支援頂層 parentThreadId/relationshipToParent 以及巢狀 lineage 物件。"""
    lin = th.get("lineage") if isinstance(th.get("lineage"), dict) else {}
    parent_id = str(th.get("parentThreadId") or lin.get("parentThreadId") or "").strip()
    rel = str(
        th.get("relationshipToParent")
        or lin.get("relationshipToParent")
        or lin.get("relationship")
        or ""
    ).strip().lower()
    is_sub = (rel == "subagent") or (bool(parent_id) and rel == "")
    return parent_id, rel, is_sub


def probe_t3_threads(
    project_path: Path,
    *,
    overload_items: int = 1000,
    t3_base_url: str = "",
    t3_runner: Callable[[Path], list[dict[str, Any]] | None] | None = None,
    mainline_ids: set[str] | None = None,
    deferred_map: dict[str, dict[str, Any]] | None = None,
    t3_show_runner: Callable[[str], str | None] | None = None,
    tag_cache: Path | None = None,
    tag_budget: dict[str, float] | None = None,
) -> dict[str, Any]:
    """透過官方 `t3 thread list --project <path> --json` 抓該專案對話（絕不碰 statev2.sqlite）。

    未結案且 completed／idle 的對話再讀最後一則回覆首行的狀態標籤（`t3 thread show --messages 1 --json`），
    以 (thread_id, updated_at) 快取在 tag_cache；有注入 t3_runner（測試）卻沒注入 t3_show_runner 時不讀標籤，
    絕不在單元測試叫真的 t3。tag_budget（{"remaining": 秒}）只計開子行程的時間，用完就不再開，留給下一輪補。
    """
    raw_threads: list[dict[str, Any]] | None
    if t3_runner is not None:
        raw_threads = t3_runner(project_path)
        show = t3_show_runner
    else:
        cli = _find_t3_cli()
        if not cli or not project_path.is_dir():
            return {"available": False, "reason": "找不到 t3 CLI 或本機目錄", "threads": []}
        rc, out, err = _run_cmd([cli, "thread", "list", "--project", str(project_path), "--json"], timeout=10)
        if rc != 0:
            raw_err = err or "t3 thread list 執行失敗"
            if "no t3 code project matches" in raw_err.lower():
                return {
                    "available": False,
                    "unregistered": True,
                    "reason": "尚未在 T3 Code 註冊此專案資料夾（請先在 T3 Code 開啟該資料夾）",
                    "threads": [],
                }
            return {"available": False, "reason": sanitize(raw_err), "threads": []}
        try:
            parsed = json.loads(out)
            raw_threads = parsed if isinstance(parsed, list) else []
        except ValueError:
            return {"available": False, "reason": "t3 回傳非合法 JSON", "threads": []}
        show = t3_show_runner if t3_show_runner is not None else _default_t3_show

    if raw_threads is None:
        return {"available": False, "reason": "略過 T3 探測", "threads": []}

    mains = {str(x) for x in (mainline_ids or set()) if x}
    def_map = deferred_map or {}
    cache = _load_tag_cache(tag_cache) if show is not None else {}
    cache_dirty: dict[str, dict[str, Any]] = {}
    tag_fetched = 0
    tag_deferred = 0

    unsettled: list[dict[str, Any]] = []
    counts = {"running": 0, "needs_me": 0, "failed": 0, "harvestable": 0, "in_progress": 0, "deferred": 0, "idle": 0}
    tag_waiting_count = 0
    overloaded: list[dict[str, Any]] = []
    latest_dt: datetime | None = None

    for th in raw_threads:
        if not isinstance(th, dict):
            continue
        if th.get("settled") or th.get("archived"):
            continue
        status = str(th.get("status") or "idle").lower()
        items = int(th.get("itemCount") or 0)
        parent_tid, rel_to_parent, is_sub = _extract_lineage(th)
        upd_dt = parse_timestamp(th.get("updatedAt"))
        if upd_dt and (latest_dt is None or upd_dt > latest_dt):
            latest_dt = upd_dt
        tid = str(th.get("threadId") or "")
        pinned_raw = th.get("pinned")

        pr_raw = th.get("openPullRequestCount")
        open_pr_count = pr_raw if isinstance(pr_raw, int) and not isinstance(pr_raw, bool) else None

        def_info = def_map.get(tid) if tid else None
        manual_deferred = isinstance(def_info, dict)
        is_snoozed = bool(th.get("snoozed"))

        entry: dict[str, Any] = {
            "thread_id": tid,
            "title": str(th.get("title") or "未命名對話"),
            "status": status,
            "item_count": items,
            "updated_at": iso_utc(upd_dt),
            "created_at": iso_utc(parse_timestamp(th.get("createdAt"))),
            "model": str(th.get("model") or ""),
            "provider": str(th.get("providerInstanceId") or ""),
            "provider_instance_id": str(th.get("providerInstanceId") or ""),
            "is_subagent": is_sub,
            "is_mainline": bool(tid and tid in mains),
            "parent_thread_id": parent_tid,
            "relationship_to_parent": rel_to_parent,
            "pinned": bool(pinned_raw) if pinned_raw is not None else None,
            "snoozed": is_snoozed,
            "snoozed_until": str(th.get("snoozedUntil") or "") or None,
            "manual_deferred": manual_deferred,
            "deferred": manual_deferred or is_snoozed,
            "deferred_at": str(def_info.get("deferred_at") or "") or None if manual_deferred else None,
            "deferred_note": str(def_info.get("note") or "") if manual_deferred else "",
            "pending_background_tasks": len(th.get("pendingBackgroundTasks") or []),
            "blocked_on_thread_wait": bool(th.get("blockedOnThreadWait")),
            "open_pr_count": open_pr_count,
            "overloaded": items >= overload_items,
            "link": rewrite_t3_link(th["link"], t3_base_url) if th.get("link") else "",
            "app_link": str(th.get("link") or ""),
            "status_tag": "",
            "tag_known": False,
        }

        if show is not None and tid and status in ("completed", "idle"):
            rec = cache.get(tid)
            if rec is not None and rec.get("updated_at") != entry["updated_at"]:
                rec = None
            if rec is None:
                rem = float(tag_budget.get("remaining", 0.0)) if tag_budget is not None else float(TAG_FETCH_TIMEOUT_S)
                if tag_budget is None or rem > 0:
                    call_timeout = min(float(TAG_FETCH_TIMEOUT_S), rem)
                    started = time.monotonic()
                    try:
                        text = _call_show_runner(show, tid, call_timeout)
                    except Exception as exc:  # noqa: BLE001  單條讀不到不能讓整個探測掛掉
                        sys.stderr.write(f"[cockpit] 讀 {sanitize(tid, 80)} 最後一則回覆失敗：{sanitize(exc)}\n")
                        text = None
                    if tag_budget is not None:
                        tag_budget["remaining"] = tag_budget.get("remaining", 0.0) - (time.monotonic() - started)
                    tag_fetched += 1
                    if text is not None:
                        rec = _tag_record(tid, entry["updated_at"], text, project_path=project_path)
                        cache_dirty[tid] = rec
                else:
                    tag_deferred += 1
            if rec is not None:
                entry["status_tag"] = str(rec.get("status_tag") or "")
                entry["tag_known"] = True
                entry["last_reply_first_line"] = str(rec.get("first_line") or "")
                entry["schedule_hint"] = bool(rec.get("schedule_hint"))
                deliver_ref = str(rec.get("deliverable_ref") or "").strip()
                done_path = str(rec.get("done_marker_path") or "").strip()
                # 即使命中標籤快取，仍即時重驗交付座標與磁碟 .done 檔，防止快取過期誤報
                if deliver_ref:
                    entry["deliverable_ref"] = deliver_ref
                    entry["deliverable_hint"] = _verify_deliverable_ref(deliver_ref, project_path)
                else:
                    entry["deliverable_hint"] = False
                if done_path:
                    entry["done_marker_path"] = done_path
                    entry["done_marker"] = _is_existing_abs_file(done_path)
                else:
                    entry["done_marker"] = False

        bucket = classify_thread(entry)
        entry["bucket"] = bucket
        unsettled.append(entry)
        counts[bucket] += 1
        if bucket == "needs_me" and status != "waiting":
            tag_waiting_count += 1
        if items >= overload_items:
            overloaded.append(entry)

    if cache_dirty:
        _save_tag_cache(tag_cache, cache_dirty)

    unsettled.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return {
        "available": True,
        "total_threads": len(raw_threads),
        "unsettled_count": len(unsettled),
        "running_count": counts["running"],
        "waiting_count": counts["needs_me"],
        "tag_waiting_count": tag_waiting_count,
        "failed_count": counts["failed"],
        "ready_to_settle_count": counts["harvestable"],
        "in_progress_count": counts["in_progress"],
        "deferred_count": counts["deferred"],
        "overloaded_count": len(overloaded),
        "overloaded_threads": overloaded[:5],
        "latest_updated_at": iso_utc(latest_dt),
        "tags_fetched": tag_fetched,
        "tags_deferred": tag_deferred,
        "threads": unsettled,
    }


# ---------- 專案探索、球權分流與全景總覽 ----------

def sync_status_repo(state_dir: Path) -> dict[str, Any]:
    """對 ~/.omnikit/status 執行安全同步（本機模式自動初始化不報錯，遠端模式 git pull --ff-only）。"""
    try:
        import status as status_mod  # type: ignore

        res = status_mod.sync_status(state_dir)
        return {
            "synced": bool(res.get("synced")),
            "mode": res.get("mode", "local"),
            "message": sanitize(res.get("message") or ""),
            **({"reason": sanitize(res.get("reason"))} if not res.get("synced") else {}),
        }
    except Exception as exc:  # noqa: BLE001
        return {"synced": False, "reason": sanitize(exc)}


def scan_candidate_projects(home: Path | None = None, state_dir: Path | None = None) -> list[dict[str, str]]:
    """淺層掃描使用者常見開發資料夾，找出尚未登記到面板的本機專案供一鍵匯入（不讀檔案內容）。"""
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else default_state_dir()
    cfg = load_config(sdir)
    known_paths = {
        os.path.normcase(str(Path(p["path"]).resolve()))
        for p in (cfg.get("projects") or [])
        if isinstance(p, dict) and p.get("path")
    }
    known_ids = {str(p.get("id", "")).lower() for p in (cfg.get("projects") or []) if isinstance(p, dict)}
    if status_repo_dir(sdir).is_dir():
        known_ids.update(d.name.lower() for d in status_repo_dir(sdir).iterdir() if d.is_dir())
    known_ids.add("omnikit")

    markers = (".git", "package.json", "pyproject.toml", "Cargo.toml", "go.mod", "requirements.txt")
    roots = [
        h / "OneDrive" / "Desktop",
        h / "Desktop",
        h / "Documents" / "GitHub",
        h / "Documents",
        h / "source" / "repos",
        h / "dev",
        h / "projects",
        h / "workspace",
        h / "repos",
        h / "code",
    ]
    found: list[dict[str, str]] = []
    seen_norm: set[str] = set(known_paths)
    for rdir in roots:
        if not rdir.is_dir():
            continue
        try:
            children = sorted(rdir.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for child in children[:60]:
            if not child.is_dir() or child.name.startswith((".", "$", "_")):
                continue
            try:
                norm = os.path.normcase(str(child.resolve()))
            except OSError:
                continue
            if norm in seen_norm:
                continue
            raw_id = _slug_project_id(child.name)
            try:
                raw_id = validate_project_id(raw_id)
            except ValueError:
                continue
            if raw_id.lower() in known_ids:
                continue
            if any((child / mk).exists() for mk in markers):
                seen_norm.add(norm)
                found.append({"id": raw_id, "name": child.name, "path": str(child)})
                if len(found) >= 16:
                    return found
    return found


def create_starter_project(
    state_dir: Path,
    *,
    name: str,
    parent_dir: Path | None = None,
    ok_prefix: str = "/ok",
) -> dict[str, Any]:
    """為零專案新手一鍵建立新專案資料夾、初始化本地 Git 與首份本機 NOW.md，並回傳 3 句破冰提示詞。"""
    clean_name = str(name or "").strip()
    if (
        not clean_name
        or clean_name.strip(".") == ""
        or clean_name.endswith(".")
        or clean_name.split(".")[0].upper() in WIN_RESERVED_NAMES
        or any(ch in clean_name for ch in '<>:"/\\|?*')
        or any(ord(ch) < 32 for ch in clean_name)
    ):
        raise ValueError("請輸入合法的專案名稱（不可為純句點、系統保留字或包含路徑特殊符號）")
    pid = validate_project_id(_slug_project_id(clean_name))

    base_parent = parent_dir if parent_dir is not None else _default_desktop_dir()
    base_resolved = base_parent.resolve()
    target_dir = (base_resolved / clean_name).resolve()
    if target_dir == base_resolved or target_dir.parent != base_resolved:
        raise ValueError("不合法的專案目錄名稱（解析路徑脫離上層資料夾）")

    cfg = load_config(state_dir)
    for existing_p in cfg.get("projects") or []:
        if isinstance(existing_p, dict) and str(existing_p.get("id") or "").lower() == pid.lower():
            raise FileExistsError(f"專案代號「{pid}」已存在，請換一個名稱或使用「登記既有資料夾」")
    if target_dir.exists() and any(target_dir.iterdir()):
        raise FileExistsError(f"目標資料夾「{target_dir}」已存在且非空白，為保護既有檔案不直接覆寫；請換個名稱或改用「登記既有資料夾」")

    target_dir.mkdir(parents=True, exist_ok=True)
    readme = target_dir / "README.md"
    if not readme.exists():
        write_utf8_atomic(readme, f"# {clean_name}\n\n由 OmniKit 控制面板建立的專案工作區。\n")
    if not (target_dir / ".git").exists() and shutil.which("git"):
        _run_cmd(["git", "init", "-b", "main"], cwd=target_dir, timeout=6)

    reg = register_project(state_dir, name=clean_name, path=str(target_dir), project_id=pid)
    import status as status_mod  # type: ignore

    now_res = status_mod.project_now_path(pid, state=state_dir, project_path=str(target_dir), ensure=True)
    verify_cmd = "$ok 驗收" if ok_prefix == "$ok" else "/ok 驗收（Codex 用 $ok 驗收）"
    starters = [
        f"請先讀 ~/.omnikit/status/{pid}/NOW.md，我想在「{clean_name}」做一個新工具，先用 /plan 問我幾個問題幫我規劃步驟。",
        f"幫我在「{clean_name}」做出第一個可用的頁面或腳本，完成後請照 {verify_cmd} 實際跑過並檢查 0 錯誤再回報。",
        "幫我先調查這個點子目前業界與開源有哪些現成好用的做法，比較優缺點後給我建議。",
    ]
    return {"ok": True, "project": reg, "now_path": now_res.get("path"), "starter_prompts": starters}


def discover_projects(state_dir: Path, cfg: dict[str, Any], default_repo_root: Path | None = ROOT) -> list[dict[str, Any]]:
    """合併「本機登記專案 ∪ ~/.omnikit/status/* ∪ 維護者或既有 OmniKit 狀態板」成不重複清單。"""
    merged: dict[str, dict[str, Any]] = {}

    def _upsert(pid: str, *, name: str | None = None, path: str | None = None, source: str, parked: bool | None = None):
        key = pid.lower()
        cur = merged.get(key)
        if cur is None:
            cur = {
                "id": pid,
                "name": name or pid,
                "path": path or "",
                "sources": [source],
                "manual_parked": bool(parked) if parked is not None else False,
            }
            merged[key] = cur
        else:
            if source not in cur["sources"]:
                cur["sources"].append(source)
            if name and (not cur["name"] or cur["name"] == cur["id"]):
                cur["name"] = name
            if path and not cur["path"]:
                cur["path"] = path
            if parked is not None:
                cur["manual_parked"] = bool(parked)

    # 1. 個人 config 登記（優先權最高）
    for item in cfg.get("projects") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        try:
            pid = validate_project_id(str(item["id"]))
        except ValueError:
            continue
        _upsert(
            pid,
            name=str(item.get("name") or pid),
            path=str(item.get("path") or ""),
            source="config",
            parked=bool(item.get("parked", False)),
        )

    # 2. ~/.omnikit/status/*（多機同步來源）
    sdir = status_repo_dir(state_dir)
    if sdir.is_dir():
        for child in sorted(sdir.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith(".") or child.name.startswith("_"):
                continue
            try:
                validate_project_id(child.name)
            except ValueError:
                continue
            now_file = child / "NOW.md"
            hint_path = ""
            if now_file.is_file():
                try:
                    parsed_hdr = parse_now_md(read_utf8(now_file))
                    hint_path = parsed_hdr.get("project_path") or ""
                except OSError:
                    hint_path = ""
            _upsert(child.name, name=child.name, path=hint_path, source="status_repo")

    # 3. 僅在已有 OmniKit/NOW.md 或開發模式（-Dev）環境時自動納入 OmniKit repo，避免零專案新手看見無關的缺檔紅燈
    if default_repo_root is not None and default_repo_root.is_dir():
        has_omnikit_now = (sdir / default_repo_root.name / "NOW.md").is_file()
        is_dev = False
        ed_file = state_dir / "edition.json"
        if ed_file.is_file():
            try:
                is_dev = json.loads(read_utf8(ed_file)).get("edition") in ("dev", "maintainer")
            except (OSError, ValueError):
                is_dev = False
        if has_omnikit_now or is_dev:
            _upsert(default_repo_root.name, name=default_repo_root.name, path=str(default_repo_root), source="workspace")

    return list(merged.values())


def _build_commands(pid: str, now_rel: str, now_info: dict[str, Any], stale_reasons: list[str], t3_info: dict[str, Any]) -> dict[str, str]:
    nxt = now_info.get("next_action")
    open_crit = [c for c in now_info.get("critiques", []) if not c.get("done")]
    if open_crit:
        first_c = open_crit[0]["text"]
        next_prompt = f"請先讀 ~/.omnikit/status/{now_rel}，我們先處理這條不滿意待改：{first_c}"
    elif nxt and nxt.get("text"):
        next_prompt = f"請先讀 ~/.omnikit/status/{now_rel}，接著推進下一步：{nxt['text']}"
    else:
        next_prompt = f"請先讀 ~/.omnikit/status/{now_rel}，向我回報目前進度、結論與下一步。"

    parts = [f"請讀 ~/.omnikit/status/{now_rel} 並對照本專案最近 Git commit 與近期對話，更新 NOW.md 四格欄位（完工路徑步數與坡度、目前結論、不滿意待改、唯一球權下一步）。"]
    if stale_reasons:
        parts.append(f"偵測到狀態提醒：{'；'.join(stale_reasons)}。")
    if t3_info.get("ready_to_settle_count"):
        parts.append(f"另外請檢查 {t3_info['ready_to_settle_count']} 條已完成但未 settle 的子對話並協助收尾。")
    if any(t.get("is_mainline") and t.get("overloaded") for t in t3_info.get("threads") or []):
        parts.append("主線紀錄較長，請把已定案、未完事項與唯一下一步寫進狀態板，沿用已登記的主線。")
    reconcile_prompt = "".join(parts)
    return {"next_prompt": next_prompt, "reconcile_prompt": reconcile_prompt}


def collect_project(
    entry: dict[str, Any],
    *,
    state_dir: Path,
    cfg: dict[str, Any],
    now: datetime,
    t3_runner: Callable[[Path], list[dict[str, Any]] | None] | None = None,
    runtime_project: dict[str, Any] | None = None,
    mainline: dict[str, Any] | None = None,
    deferred_threads: dict[str, dict[str, Any]] | None = None,
    t3_show_runner: Callable[[str], str | None] | None = None,
    tag_budget: dict[str, float] | None = None,
) -> dict[str, Any]:
    """採集並對帳單一專案的完整 4 格狀態與球權分流。

    mainline 是這個專案登記的主線（threads_gov.mainline_map 的一筆：sidecar 顯式登記優先、NOW.md 保底）。

    runtime_project 是這個專案的運行態三軸（engine/cockpit/probes.py 掃出來的）：有服務異常就進「卡在你身上」。
    它只加進 block_reasons，不碰 stale_reasons（那是 NOW.md、Git、T3 三源對帳的契約，重新對帳靠它決定要不要開對話）。
    """
    pid = entry["id"]
    now_path = status_repo_dir(state_dir) / pid / "NOW.md"
    now_mtime = None
    now_raw = None
    if now_path.is_file():
        try:
            now_mtime = datetime.fromtimestamp(now_path.stat().st_mtime, UTC)
            now_raw = read_utf8(now_path)
        except OSError:
            now_raw = None

    now_info = parse_now_md(now_raw, mtime=now_mtime)
    now_dt = parse_timestamp(now_info.get("updated_at"))

    raw_path = entry.get("path") or now_info.get("project_path") or ""
    local_path = Path(raw_path) if raw_path else None
    local_available = bool(local_path and local_path.is_dir())
    remote_only = not local_available

    git_info = probe_git(local_path, now_updated_at=now_dt) if local_available and local_path else {"available": False, "reason": "遠端專案或未設定本機路徑"}
    main_ids = {str(mainline["thread_id"])} if mainline and mainline.get("thread_id") else set()
    t3_info = (
        probe_t3_threads(
            local_path,
            overload_items=cfg["overload_items"],
            t3_base_url=cfg["t3_base_url"],
            t3_runner=t3_runner,
            mainline_ids=main_ids,
            deferred_map=deferred_threads,
            t3_show_runner=t3_show_runner,
            tag_cache=tag_cache_path(state_dir),
            tag_budget=tag_budget,
        )
        if local_available and local_path
        else {"available": False, "reason": "遠端專案（無本機 T3 資訊）", "threads": []}
    )

    # 計算最近活動時間
    activity_candidates = [
        parse_timestamp(git_info.get("last_commit_at")),
        parse_timestamp(t3_info.get("latest_updated_at")),
        now_dt,
    ]
    valid_times = [dt for dt in activity_candidates if dt is not None]
    last_activity_dt = max(valid_times) if valid_times else None
    days_idle = (now - last_activity_dt).total_seconds() / 86400.0 if last_activity_dt else 999.0

    # 過期紅燈對帳
    stale_reasons: list[str] = []
    if not now_info["exists"]:
        stale_reasons.append("尚未建立 NOW.md")
    else:
        commits_behind = int(git_info.get("commits_since_now") or 0)
        if commits_behind > 0:
            stale_reasons.append(f"NOW.md 落後 Git {commits_behind} 個 commit")
        t3_latest_dt = parse_timestamp(t3_info.get("latest_updated_at"))
        if t3_latest_dt and now_dt and (t3_latest_dt - now_dt) > timedelta(hours=1):
            stale_reasons.append("T3 對話已推進，NOW.md 尚未更新")

    open_critiques = [c for c in now_info.get("critiques", []) if not c.get("done")]
    decisions = now_info.get("decisions", [])
    next_action = now_info.get("next_action")
    next_owner = next_action["owner"] if next_action else "unassigned"

    failed_count = int(t3_info.get("failed_count") or 0)
    running_count = int(t3_info.get("running_count") or 0)
    in_progress_count = int(t3_info.get("in_progress_count") or 0)
    ready_settle_count = int(t3_info.get("ready_to_settle_count") or 0)
    dirty_count = int(git_info.get("dirty_count") or 0)

    from . import previews

    try:
        raw_previews = (
            previews.discover_project_previews(local_path, pid)
            if local_available and local_path
            else {"packs": [], "pending_count": 0, "total_count": 0}
        )
        previews_pub = previews.public_preview_summary(raw_previews)
    except Exception as exc:  # noqa: BLE001  單一專案預覽掃描失敗絕不可拖垮整個總覽
        sys.stderr.write(f"[cockpit] 預覽包掃描失敗（{pid}）：{sanitize(exc)}\n")
        previews_pub = {"packs": [], "pending_count": 0, "total_count": 0}

    # 球權分流與紅燈疲勞分級（R1-2 + W1-02）：
    # 區分「此刻真正阻擋（urgent_blocked：即時 T3 waiting/failed/最新末句等你決定或卡住、待挑樣品、服務異常、或新鮮 NOW.md 待決）」
    # 與「陳年擱置待決（stale_pending：逾 parked_days 未動且無即時阻擋）／主線執行中暫緩（active_deferred）」。
    threads_list = t3_info.get("threads") or []
    main_tid = str((mainline or {}).get("thread_id") or "")
    main_thread = next((t for t in threads_list if main_tid and t.get("thread_id") == main_tid), None)

    stale_threshold_days = float(cfg["parked_days"])
    now_age_days = (now - now_dt).total_seconds() / 86400.0 if now_dt is not None else days_idle
    now_text_stale = days_idle > stale_threshold_days or now_age_days > stale_threshold_days

    main_blocked = bool(main_thread and main_thread.get("bucket") in ("needs_me", "failed"))
    main_in_progress = bool(main_thread and main_thread.get("bucket") in ("running", "in_progress"))
    agent_actively_working = (
        not main_blocked
        and (running_count > 0 or in_progress_count > 0)
        and (next_owner == "agent" or (next_owner != "user" and main_in_progress))
    )

    all_waiting_threads = [t for t in threads_list if t.get("bucket") == "needs_me"]
    fresh_waiting_threads: list[dict[str, Any]] = []
    stale_waiting_threads: list[dict[str, Any]] = []
    for th in all_waiting_threads:
        is_main_child = bool(main_tid and th.get("parent_thread_id") == main_tid)
        if th.get("status") == "waiting" or th.get("is_mainline") or is_main_child:
            fresh_waiting_threads.append(th)
            continue
        th_dt = parse_timestamp(th.get("updated_at"))
        th_age_days = (now - th_dt).total_seconds() / 86400.0 if th_dt is not None else 0.0
        superseded_by_active_now = (
            agent_actively_working
            and next_owner == "agent"
            and now_dt is not None
            and th_dt is not None
            and th_dt < now_dt
        )
        aged_out_idle = th_age_days > stale_threshold_days and days_idle > stale_threshold_days
        if superseded_by_active_now or aged_out_idle:
            stale_waiting_threads.append(th)
        else:
            fresh_waiting_threads.append(th)

    block_reasons: list[str] = []
    stale_block_reasons: list[str] = []
    if decisions:
        if now_text_stale:
            stale_block_reasons.append(f"{len(decisions)} 件等你決定（陳年擱置）")
        elif agent_actively_working:
            stale_block_reasons.append(f"{len(decisions)} 件等你決定（執行中暫緩）")
        else:
            block_reasons.append(f"{len(decisions)} 件等你決定")
    if previews_pub["pending_count"] > 0:
        first_title = next(
            (pk["title"] for pk in previews_pub["packs"] if pk.get("status") == "pending"),
            "",
        )
        suffix = f"：{sanitize(first_title, 48)}" if first_title else ""
        block_reasons.append(f"{previews_pub['pending_count']} 組樣品待挑選{suffix}")
    if next_owner == "user":
        if now_text_stale:
            stale_block_reasons.append("下一步卡在你身上（陳年擱置）")
        else:
            block_reasons.append("下一步卡在你身上")
    eff_waiting_count = len(fresh_waiting_threads)
    if eff_waiting_count > 0:
        eff_tag_waiting = sum(1 for t in fresh_waiting_threads if t.get("status") != "waiting")
        block_reasons.append(
            f"{eff_waiting_count} 條對話等待回覆"
            + (f"（{eff_tag_waiting} 條末句標【等你決定】或【卡住】）" if eff_tag_waiting else "")
        )
    if stale_waiting_threads:
        stale_block_reasons.append(f"{len(stale_waiting_threads)} 條歷史未結案對話標待決")
    if failed_count > 0:
        block_reasons.append(f"{failed_count} 條對話異常中斷")
    # T3 即時訊號（等待回覆、異常中斷、最新末句等你決定／卡住）：手動停泊也蓋不過（P2-A5）
    t3_live_block = eff_waiting_count > 0 or failed_count > 0
    runtime_counts = runtime_reasons(runtime_project, block_reasons)

    settle_reasons: list[str] = []
    if ready_settle_count > 0:
        settle_reasons.append(f"{ready_settle_count} 條對話待 settle")
    if stale_reasons and days_idle <= cfg["parked_days"]:
        settle_reasons.append(stale_reasons[0])

    if entry.get("manual_parked") and not t3_live_block:
        # P2-A5：手動停泊優先於 NOW.md 文字類理由與收尾理由，但絕不蓋過 T3 即時 waiting／failed／末句等你決定
        lane = "parked"
    elif block_reasons:
        lane = "blocked_on_me"
    elif settle_reasons:
        lane = "ready_to_settle"
    elif running_count > 0 or in_progress_count > 0 or dirty_count > 0 or days_idle <= cfg["parked_days"]:
        lane = "active"
    else:
        lane = "parked"

    if lane == "blocked_on_me":
        block_tier = "urgent_blocked"
    elif stale_block_reasons and agent_actively_working and not now_text_stale:
        block_tier = "active_deferred"
    elif stale_block_reasons or (entry.get("manual_parked") and block_reasons):
        block_tier = "stale_pending"
    else:
        block_tier = "none"

    # 健康三態（對應 Linear：Blocked on Me / Refining / On Track / Parked）
    if lane == "parked":
        health = "parked"
    elif open_critiques:
        health = "refining"
    elif block_reasons:
        health = "blocked"
    else:
        health = "on_track"

    commands = _build_commands(pid, f"{pid}/NOW.md", now_info, stale_reasons, t3_info)

    # 主入口連結：只有「正在等你」的是某條非主線子單時才直連它；否則指向登記的主線，再退回最新未結案對話與 T3 首頁
    waiting_threads = fresh_waiting_threads
    waiting_subagents = [t for t in waiting_threads if t.get("is_subagent") and not t.get("is_mainline")]
    main_url = (main_thread or {}).get("link") or ""
    registered = str((mainline or {}).get("link") or "")
    if not main_url and registered.startswith(("http://", "https://", "t3-thread://v2/")):
        main_url = rewrite_t3_link(registered, cfg["t3_base_url"])
    primary_t3_url = ""
    primary_reason = ""
    if waiting_subagents and not any(t.get("is_mainline") for t in waiting_threads):
        oldest = min(waiting_subagents, key=lambda t: t.get("updated_at") or "")
        primary_t3_url, primary_reason = oldest.get("link") or "", "waiting_thread"
    if not primary_t3_url and main_url:
        primary_t3_url, primary_reason = main_url, "mainline" if main_thread else "mainline_now_md"
    if not primary_t3_url:
        latest_link = (
            next((t["link"] for t in threads_list if t.get("link") and not t.get("deferred")), "")
            or next((t["link"] for t in threads_list if t.get("link")), "")
        )
        primary_t3_url, primary_reason = latest_link, "latest_thread"
    if not primary_t3_url:
        primary_t3_url, primary_reason = cfg["t3_base_url"], "t3_home"

    try:
        import inbox as inbox_mod  # type: ignore

        raw_ms = inbox_mod.collect_project_milestone(
            state_dir, pid, now_info=now_info, now_text=now_raw, lane=lane, next_owner=next_owner
        )
        milestone = {k: v for k, v in raw_ms.items() if k not in ("status", "reason")}
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[cockpit] 里程碑摘要計算失敗（{pid}）：{sanitize(exc)}\n")
        milestone = {
            "current_phase": "",
            "milestones_done": now_info["progress"]["done"],
            "milestones_total": now_info["progress"]["total"],
            "pct": None,
            "next_milestone": None,
            "ball_owner": "user" if lane == "blocked_on_me" else ("parked" if lane == "parked" else "agent"),
            "source": "error",
            "active_spec_id": None,
        }

    return {
        "id": pid,
        "name": entry.get("name") or pid,
        "path": str(local_path) if local_path else raw_path,
        "local_available": local_available,
        "remote_only": remote_only,
        "manual_parked": bool(entry.get("manual_parked", False)),
        "sources": entry.get("sources") or [],
        "lane": lane,
        "lane_label": LANE_META[lane]["label"],
        "health": health,
        "block_tier": block_tier,
        "live_block": lane == "blocked_on_me",
        "block_reasons": block_reasons,
        "stale_block_reasons": stale_block_reasons,
        "stale_waiting_thread_ids": [str(t.get("thread_id")) for t in stale_waiting_threads if t.get("thread_id")],
        "settle_reasons": settle_reasons,
        "stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
        "last_activity_at": iso_utc(last_activity_dt),
        "last_activity_age": fmt_age(last_activity_dt, now),
        "days_idle": round(days_idle, 2),
        "git": git_info,
        "t3": t3_info,
        "now": now_info,
        "milestone": milestone,
        "open_critiques_count": len(open_critiques),
        "commands": commands,
        "primary_t3_url": primary_t3_url,
        "primary_t3_reason": primary_reason,
        "mainline": ({"thread_id": main_tid, "source": (mainline or {}).get("source"), "link": main_url,
                      "pinned": main_thread.get("pinned") if main_thread else None,
                      "title": main_thread.get("title") if main_thread else ""} if main_tid else None),
        "runtime": runtime_project,
        "runtime_counts": runtime_counts,
        "previews": previews_pub,
    }


def runtime_flags(service: dict[str, Any]) -> str:
    """一個異常服務的短說明：哪一軸出事（活著嗎 DOWN、版本 DRIFT、資料 STALE）。"""
    parts: list[str] = []
    alive = str((service.get("alive") or {}).get("state") or "")
    sync_state = str((service.get("sync") or {}).get("state") or "")
    fresh = str((service.get("fresh") or {}).get("state") or "")
    if alive in ("DOWN", "DEGRADED"):
        parts.append("沒在跑" if alive == "DOWN" else "部分異常")
    if fresh in ("DOWN", "STALE"):
        parts.append("資料沒更新" if fresh == "STALE" else "讀不到產出")
    if sync_state == "DRIFT":
        parts.append("改碼後沒重啟")
    return "、".join(parts) or "異常"


def runtime_reasons(runtime_project: dict[str, Any] | None, block_reasons: list[str]) -> dict[str, int]:
    """把運行態異常寫成「卡在你身上」的理由（已確認、還沒到期的不算），回傳這個專案各等級的服務數。"""
    counts = {"services": 0, "ok": 0, "warn": 0, "bad": 0, "idle": 0}
    services = (runtime_project or {}).get("services") or []
    for svc in services:
        counts["services"] += 1
        level = str(svc.get("level") or "idle")
        counts[level if level in counts else "idle"] += 1
    for level, label in (("bad", "個服務異常"), ("warn", "個服務要留意")):
        hit = [s for s in services if s.get("level") == level and not s.get("acknowledged")]
        if hit:
            names = "、".join(f"{sanitize(s.get('name') or s.get('id'), 40)}（{runtime_flags(s)}）" for s in hit[:3])
            block_reasons.append(f"{len(hit)} {label}：{names}" + ("…" if len(hit) > 3 else ""))
    return counts


RUNTIME_SNAPSHOT_MAX_AGE_S = 300.0   # 快照裡的運行態超過這麼久就不採信，改成當場掃一輪


SNAPSHOT_READ_ATTEMPTS = 3
SNAPSHOT_READ_DELAY_S = 0.04
_SNAPSHOT_LAST_GOOD: dict[str, dict[str, Any]] = {}


def read_snapshot(state_dir: Path) -> dict[str, Any]:
    """讀 snapshot.json：遇到暫時的鎖檔（Windows 分享違規）、寫一半或非物件 JSON 時短暫重試 3 次；
    都失敗就回這個行程上一次讀到的完好版本（避免畫面閃空），找不到檔回 {}。"""
    path = cockpit_dir(state_dir) / "snapshot.json"
    key = os.path.normcase(os.path.abspath(str(path)))
    for attempt in range(SNAPSHOT_READ_ATTEMPTS):
        if not path.is_file():
            _SNAPSHOT_LAST_GOOD.pop(key, None)
            return {}
        try:
            doc = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict):
            _SNAPSHOT_LAST_GOOD[key] = doc
            return doc
        if attempt + 1 < SNAPSHOT_READ_ATTEMPTS:
            time.sleep(SNAPSHOT_READ_DELAY_S)
    return dict(_SNAPSHOT_LAST_GOOD.get(key) or {})


def latest_runtime(state_dir: Path, *, now: datetime, default_repo_root: Path | None = ROOT,
                   cfg: dict[str, Any] | None = None, entries: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """最新的運行態三軸：先用背景巡檢寫在 snapshot.json 裡的（5 分鐘內），沒有或太舊就當場掃一輪（安全回退）。"""
    runtime = read_snapshot(state_dir).get("runtime")
    if isinstance(runtime, dict) and isinstance(runtime.get("projects"), dict):
        made = parse_timestamp(runtime.get("generated_at"))
        if made is not None and 0 <= (now - made).total_seconds() <= RUNTIME_SNAPSHOT_MAX_AGE_S:
            return runtime
    try:
        # 這裡才載入：probes 會 import 這個模組
        from . import probes

        return probes.scan_all(state_dir, cfg=cfg, entries=entries, now=now, default_repo_root=default_repo_root)
    except Exception as exc:  # noqa: BLE001  探針掃描失敗不能讓整個總覽掛掉
        sys.stderr.write(f"[cockpit] 運行態掃描失敗：{sanitize(exc)}\n")
        return None


SNAPSHOT_SCHEMA_VERSION = 2
SNAPSHOT_CONTRACT_VERSION = "2.1"
B2_OMNIKEEP_BUDGET_S = 1.0
B2_PROJECTS_BUDGET_S = 1.0
TAG_FETCH_BUDGET_S = 4.0   # 一次總覽最多花這麼久開 `t3 thread show` 讀末句標籤（只計子行程時間；DeskCat 刷新逾時 15 秒），沒讀完的下一輪補
SAFE_OPEN_URL_PREFIXES = ("t3-thread://", "t3://", "https://app.t3.codes/")
SAFE_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_T3_SAFE_NETLOC_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
KIND_ORDER = {"needs_me": 0, "harvestable": 1, "sick": 2}


def _has_valid_port(netloc: str, parsed) -> bool:
    if ":" in netloc:
        if netloc.endswith("]"):
            return True
        _, sep, port_str = netloc.rpartition(":")
        if sep and (not port_str or not port_str.isdigit()):
            return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port is None or (1 <= port <= 65535)


def safe_open_url(raw: Any) -> str | None:
    """戰情台 open_url 嚴格白名單（對齊 t3-deskcat warroom.rs／warroom.mjs，並把 https 收窄到 app.t3.codes）：
    先擋原始首尾與內嵌控制字元／反斜線，再以 urlsplit 驗證 scheme、hostname、無認證資訊、合法連接埠、
    解碼後無控制字元與 T3 URI 結構；只放行 `t3-thread://`、`t3://`、`https://app.t3.codes/...`、`http://127.0.0.1[:port]...`、`http://localhost[:port]...`。"""
    if raw is None:
        return None
    raw_str = str(raw)
    if (not raw_str or len(raw_str) > 2048 or "\\" in raw_str
            or any(ord(c) < 32 or ord(c) == 127 for c in raw_str)):
        return None
    url = raw_str.strip(" ")
    if not url or any(c.isspace() for c in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    for decoded in (unquote(parsed.path), unquote(parsed.query), unquote(parsed.fragment)):
        if "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
            return None
    scheme = parsed.scheme.lower()
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host not in SAFE_LOOPBACK_HOSTS or not _has_valid_port(parsed.netloc, parsed):
            return None
        return url
    if scheme == "https":
        host = (parsed.hostname or "").lower()
        if host != "app.t3.codes" or not _has_valid_port(parsed.netloc, parsed):
            return None
        if not parsed.path.startswith("/") or len(parsed.path) <= 1:
            return None
        return url
    if scheme in ("t3", "t3-thread"):
        if not parsed.netloc or not _T3_SAFE_NETLOC_RE.fullmatch(parsed.netloc):
            return None
        segs = [unquote(s) for s in parsed.path.split("/") if s]
        if not segs or any(not s or s in (".", "..") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in s) for s in segs):
            return None
        return url
    return None


def _warroom_item(kind: str, project: dict[str, Any], th: dict[str, Any] | None, *, reason: str,
                  mainline_ids: set[str]) -> dict[str, Any]:
    th = th or {}
    tid = str(th.get("thread_id") or "")
    return {
        "kind": kind,
        "project_id": project.get("id") or "",
        "project_name": project.get("name") or project.get("id") or "",
        "thread_id": tid,
        "title": th.get("title") or project.get("name") or "",
        "is_mainline": bool(tid and (tid in mainline_ids or th.get("is_mainline"))),
        "status_tag": th.get("status_tag") or "",
        "reason": reason,
        "provider_instance_id": th.get("provider_instance_id") or th.get("provider") or "",
        "model": th.get("model") or "",
        "updated_at": th.get("updated_at") or project.get("last_activity_at") or "",
        "open_url": safe_open_url(th.get("app_link") or th.get("link")) or safe_open_url(project.get("primary_t3_url")),
    }


def build_warroom(projects: list[dict[str, Any]], *, state_dir: Path, overload_items: int = 1000,
                  now: datetime | None = None, log_path: Path | None = None) -> dict[str, Any]:
    """snapshot v2 的戰情台欄位：attention_queue、running_threads、sick_threads、pin_drift、gc_proposals。

    attention_queue 依優先級排：輪到你（等最久的在前）→ 可收割 → 病態。
    """
    from . import threads_gov

    now_links = {str(p.get("id")): str(((p.get("now") or {}).get("main_thread")) or "") for p in projects}
    mains, main_ids, sidecar_err = threads_gov.resolve_mainlines(state_dir, now_links)
    deferred_ids = threads_gov.all_deferred_ids(state_dir)
    sick = threads_gov.detect_sick_threads(projects, overload_items=overload_items, now=now)
    sick_ids = {x["thread_id"] for x in sick}
    attention: list[dict[str, Any]] = []
    running: list[dict[str, Any]] = []
    deferred_list: list[dict[str, Any]] = []
    for p in projects:
        threads = (p.get("t3") or {}).get("threads") or []
        stale_wids = set(p.get("stale_waiting_thread_ids") or ())
        thread_needs = False
        for th in threads:
            bucket = th.get("bucket")
            if th.get("thread_id") in sick_ids:
                continue
            if bucket == "needs_me":
                if th.get("thread_id") in stale_wids:
                    continue
                thread_needs = True
                why = "T3 等你回覆" if th.get("status") == "waiting" else f"末句 {th.get('status_tag') or '等你決定'}"
                attention.append(_warroom_item("needs_me", p, th, reason=why, mainline_ids=main_ids))
            elif bucket == "failed":
                thread_needs = True
                attention.append(_warroom_item("needs_me", p, th, reason=f"對話{th.get('status')}（異常中斷）", mainline_ids=main_ids))
            elif bucket == "harvestable":
                why = "末句【完成待收尾】" if th.get("status_tag") == "【完成待收尾】" else "子單已完成待收尾"
                attention.append(_warroom_item("harvestable", p, th, reason=why, mainline_ids=main_ids))
            elif bucket == "running":
                running.append(_warroom_item("running", p, th, reason="執行中", mainline_ids=main_ids))
            elif bucket == "deferred":
                why = "手動暫緩" if th.get("manual_deferred") else (f"T3 延後至 {th.get('snoozed_until')}" if th.get("snoozed_until") else "T3 延後中")
                deferred_list.append(_warroom_item("deferred", p, th, reason=why, mainline_ids=main_ids))
        # NOW.md 等你決定／下一步卡你／運行態異常這類專案層理由：沒有對應的單條對話時，掛在主線上
        other = [r for r in p.get("block_reasons") or [] if "對話" not in r]
        if p.get("lane") == "blocked_on_me" and other and not thread_needs:
            ml = mains.get(str(p.get("id") or "").lower()) or {}
            main_th = next((t for t in threads if ml and t.get("thread_id") == ml.get("thread_id")), None)
            item = _warroom_item("needs_me", p, main_th or {"thread_id": ml.get("thread_id") or ""},
                                 reason="；".join(other[:2]), mainline_ids=main_ids)
            if main_th is None:
                item["title"] = p.get("name") or p.get("id") or ""
                item["is_mainline"] = bool(ml.get("thread_id"))
                item["updated_at"] = p.get("last_activity_at") or ""
                item["open_url"] = safe_open_url(p.get("primary_t3_url")) or safe_open_url(ml.get("link"))
            attention.append(item)
    for x in sick:
        x["open_url"] = safe_open_url(x.get("open_url"))
        attention.append({k: x[k] for k in ("kind", "project_id", "project_name", "thread_id", "title", "is_mainline",
                                            "status_tag", "reason", "provider_instance_id", "model", "updated_at", "open_url")})
    attention.sort(key=lambda it: (KIND_ORDER.get(it["kind"], 9), it.get("updated_at") or "9999"))
    running.sort(key=lambda it: it.get("updated_at") or "", reverse=True)
    deferred_list.sort(key=lambda it: it.get("updated_at") or "", reverse=True)
    gc = threads_gov.evaluate_gc_dry_run(projects, main_ids, now=now,
                                         log_path=log_path if log_path is not None else state_dir / "dispatch" / "log.jsonl",
                                         sidecar_error=sidecar_err,
                                         deferred_ids=deferred_ids)
    for g in gc["proposals"]:
        g["open_url"] = safe_open_url(g.get("open_url"))
    gc_summary: dict[str, Any] = {
        "excluded_mainlines": gc["excluded_mainlines"],
        "checked": gc["checked"],
        "executed": False,
        "paused": bool(gc.get("paused")),
        "paused_reason": gc.get("paused_reason"),
    }
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "attention_queue": attention,
        "running_threads": running,
        "deferred_threads": deferred_list,
        "sick_threads": sick,
        "pin_drift": threads_gov.pin_drift(projects, mains),
        "gc_proposals": gc["proposals"],
        "gc_summary": gc_summary,
        "mainlines": {v["project_id"]: {"thread_id": v["thread_id"], "source": v["source"]} for v in mains.values()},
        **({"sidecar_error": sidecar_err} if sidecar_err else {}),
    }


def _git_head_short(repo_root: Path | None = None) -> str:
    """取得目前程式碼的短 commit hash，供 snapshot.json writer.code_rev 與 doctor W5 漂移比對。"""
    target = repo_root if repo_root is not None else ROOT
    if not target.is_dir():
        return "unknown"
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 2.0,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(["git", "-C", str(target), "rev-parse", "--short", "HEAD"], check=False, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    rev = (proc.stdout or "").strip()
    return rev if proc.returncode == 0 and rev else "unknown"


def _collect_project_rules_bridge(local_path: Path | None) -> dict[str, Any]:
    """檢查單一專案根目錄之 AGENTS.md / CLAUDE.md 單一真源橋接五態（synced|missing_claude_bridge|legacy_claude_only|dual_drift|none）。"""
    if local_path is None or not local_path.is_dir():
        return {
            "status": "unavailable",
            "reason": "無本機專案目錄",
            "state": "none",
            "agents_bytes": 0,
            "claude_bytes": 0,
        }
    agents_f = local_path / "AGENTS.md"
    claude_f = local_path / "CLAUDE.md"
    has_agents = agents_f.is_file()
    has_claude = claude_f.is_file()
    agents_bytes = agents_f.stat().st_size if has_agents else 0
    claude_bytes = claude_f.stat().st_size if has_claude else 0
    if not has_agents and not has_claude:
        state = "none"
    elif has_claude and not has_agents:
        state = "legacy_claude_only"
    elif has_agents and not has_claude:
        state = "missing_claude_bridge"
    else:
        ctext = claude_f.read_text(encoding="utf-8-sig", errors="replace")
        has_bridge = any(ln.strip() == "@AGENTS.md" for ln in ctext.splitlines())
        state = "synced" if has_bridge else "dual_drift"
    return {
        "status": "ok",
        "reason": None,
        "state": state,
        "agents_bytes": agents_bytes,
        "claude_bytes": claude_bytes,
    }


def _collect_project_now_b2(state_dir: Path, project_id: str) -> dict[str, Any]:
    """採集單一專案 NOW.md 長度閘、受管區標記狀態與封存檔數量。"""
    import mem as mem_mod  # type: ignore
    import status as status_mod  # type: ignore

    pdir = status_repo_dir(state_dir) / project_id
    now_f = pdir / "NOW.md"
    archive_dir = pdir / "archive"
    archive_count = len(list(archive_dir.glob("NOW-*.md"))) if archive_dir.is_dir() else 0
    limit = int(getattr(status_mod, "NOW_MAX_BYTES", 6144))
    if not now_f.is_file():
        return {
            "status": "unavailable",
            "reason": "找不到 NOW.md",
            "bytes": 0,
            "limit": limit,
            "over": False,
            "managed_block": "missing",
            "archive_count": archive_count,
        }
    raw = now_f.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    b_cnt = text.count(mem_mod.NOW_BEGIN)
    e_cnt = text.count(mem_mod.NOW_END)
    if b_cnt == 0 and e_cnt == 0:
        managed = "missing"
    elif b_cnt == 1 and e_cnt == 1 and text.index(mem_mod.NOW_BEGIN) < text.index(mem_mod.NOW_END):
        managed = "ok"
    else:
        managed = "duplicate"
    return {
        "status": "ok",
        "reason": None,
        "bytes": len(raw),
        "limit": limit,
        "over": len(raw) > limit,
        "managed_block": managed,
        "archive_count": archive_count,
    }


def _collect_project_mem_b2(state_dir: Path, project_id: str, *, local_path: Path | None = None) -> dict[str, Any]:
    """採集單一專案記憶健康度（零寫檔：直接複用 mem.doctor_status）。"""
    import mem as mem_mod  # type: ignore

    info = mem_mod.doctor_status(state_dir, project_id, repo_root=local_path)
    return {
        "status": "ok",
        "reason": None,
        "decisions_active": int(info["decisions_active"]),
        "decisions_proposed": int(info["decisions_proposed"]),
        "lint_errors": int(info["lint_errors"]),
        "source_digest": info["source_digest"],
        "hot_bytes": int(info["hot_bytes"]),
        "index_present": bool(info["index_present"]),
        "index_stale": bool(info["index_stale"]),
    }


def _norm_resets_at(raw: Any) -> str | None:
    if not raw:
        return None
    dt = parse_timestamp(raw)
    return iso_utc(dt) if dt is not None else None


def _pick_used_and_reset(entry: dict[str, Any]) -> tuple[float | None, str | None]:
    pairs: list[tuple[float, str | None]] = []
    for span in ("weekly", "five_hour"):
        val = entry.get(f"{span}_used_pct")
        if val is None and not entry.get(f"{span}_reset_passed"):
            remaining = entry.get(f"{span}_remaining_pct")
            if type(remaining) in (int, float) and 0 <= remaining <= 100:
                val = 100.0 - remaining
        if isinstance(val, (int, float)):
            pairs.append((float(val), _norm_resets_at(entry.get(f"{span}_resets_at"))))
    if not pairs:
        rem = entry.get("remaining_pct")
        if isinstance(rem, (int, float)):
            pairs.append((max(0.0, min(100.0, 100.0 - float(rem))), _norm_resets_at(entry.get("resets_at"))))
    if not pairs:
        return None, _norm_resets_at(entry.get("weekly_resets_at") or entry.get("five_hour_resets_at") or entry.get("resets_at"))
    best_pct, best_rst = max(pairs, key=lambda x: x[0])
    return round(best_pct, 1), best_rst


def _collect_accounts_summary_b2(
    state_dir: Path,
    *,
    accounts_collector: Callable[..., dict[str, Any]] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """複用 collect_accounts(refresh_agy=False) 產出 B2 accounts_summary（遵守 P2-9 不另開路徑）。"""
    if accounts_collector is not None:
        doc = accounts_collector(state_dir, refresh_agy=False)
    else:
        doc = collect_accounts(state_dir, refresh_agy=False, home=home)
    if not isinstance(doc, dict):
        return {"status": "error", "reason": "collect_accounts 回傳非物件", "accounts": []}
    if not doc.get("available"):
        return {
            "status": "unavailable",
            "reason": str(doc.get("error") or "帳號額度資料不可用"),
            "accounts": [],
        }
    accounts: list[dict[str, Any]] = []
    for item in doc.get("claude") or []:
        if not isinstance(item, dict) or not item.get("instance"):
            continue
        used_pct, resets_at = _pick_used_and_reset(item)
        accounts.append({
            "instance": str(item["instance"]),
            "provider": "claude",
            "used_pct": used_pct,
            "resets_at": resets_at,
        })
    codex_usage = doc.get("codex_usage") if isinstance(doc.get("codex_usage"), list) else []
    if codex_usage:
        for item in codex_usage:
            if not isinstance(item, dict) or not item.get("instance"):
                continue
            used_pct, resets_at = _pick_used_and_reset(item)
            accounts.append({
                "instance": str(item["instance"]),
                "provider": "codex",
                "used_pct": used_pct,
                "resets_at": resets_at,
            })
    else:
        for item in doc.get("codex") or []:
            if not isinstance(item, dict):
                continue
            inst = str(item.get("instance") or item.get("id") or "").strip()
            if not inst:
                continue
            used_pct, resets_at = _pick_used_and_reset(item)
            accounts.append({
                "instance": inst,
                "provider": "codex",
                "used_pct": used_pct,
                "resets_at": resets_at,
            })
    for item in doc.get("antigravity") or []:
        if not isinstance(item, dict) or not item.get("instance"):
            continue
        buckets = item.get("buckets") if isinstance(item.get("buckets"), dict) else {}
        best_pct: float | None = None
        best_rst: str | None = None
        partial_evidence = False
        out_buckets: dict[str, dict[str, Any]] = {}
        for bkey in AGY_B2_BUCKETS:
            bval = buckets.get(bkey) if isinstance(buckets.get(bkey), dict) else {}
            q_state = str(bval.get("quota_state") or "unknown")
            stale = bval.get("stale") is not False
            out_buckets[bkey] = {
                "five_hour_remaining_pct": _num_or_none(bval.get("five_hour_remaining_pct")),
                "weekly_remaining_pct": _num_or_none(bval.get("weekly_remaining_pct")),
                "five_hour_resets_at": bval.get("five_hour_resets_at"),
                "weekly_resets_at": bval.get("weekly_resets_at"),
                "quota_state": q_state if q_state in AGY_QUOTA_STATES else "unknown",
                "stale": stale,
            }
            if stale or q_state == "unknown" or bval.get("pending_refresh"):
                partial_evidence = True
            # 過期觀測不再折成「剩餘 N%」（2026-12-02 驗收：18:52 的 54% 在 22:48 仍顯示成可用餘額）
            if stale or bval.get("pending_refresh") or not bval:
                continue
            bp, br = _pick_used_and_reset(bval)
            if bp is not None and (best_pct is None or bp > best_pct):
                best_pct, best_rst = bp, br
            elif best_rst is None and br is not None:
                best_rst = br
        rejection = _agy_rejection_b2(item.get("rejection"))
        if partial_evidence or (rejection and rejection["active"]):
            best_pct, best_rst = None, None
        accounts.append({
            "instance": str(item["instance"]),
            "provider": "agy",
            "source": item.get("quota_source"),
            "used_pct": best_pct,
            "resets_at": best_rst,
            "observed_at": item.get("observed_at") or item.get("quota_fetched_at"),
            "buckets": out_buckets,
            "rejection": rejection,
        })
    return {"status": "ok", "reason": None, "accounts": accounts}


AGY_B2_BUCKETS = ("gemini", "3p")
AGY_QUOTA_STATES = ("known_available", "known_exhausted", "unknown")


def _num_or_none(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _agy_rejection_b2(raw: Any) -> dict[str, Any] | None:
    """被動拒絕事件（account_pool 的 pool-state 冷卻紀錄）→ b2 契約：None 或 {at, resets_at, bucket, scope, active}。"""
    if not isinstance(raw, dict) or not raw.get("at"):
        return None
    scope = "bucket" if raw.get("scope") == "bucket" and raw.get("bucket") else "unconfirmed"
    return {
        "at": raw.get("at"),
        "resets_at": raw.get("resets_at"),
        "resets_at_source": raw.get("resets_at_source"),
        "bucket": raw.get("bucket") if scope == "bucket" else None,
        "scope": scope,
        "active": bool(raw.get("active")),
        **{key: raw[key] for key in ("source", "model") if raw.get(key)},
    }


def collect_b2_section(
    projects: list[dict[str, Any]],
    *,
    state_dir: Path,
    now: datetime,
    omnikeep_db: Path | None = None,
    omnikeep_ledger: Path | None = None,
    accounts_collector: Callable[..., dict[str, Any]] | None = None,
    projects_budget_s: float = B2_PROJECTS_BUDGET_S,
    omnikeep_budget_s: float = B2_OMNIKEEP_BUDGET_S,
    home: Path | None = None,
) -> dict[str, Any]:
    """產出 snapshot.json contract_version 2.1 之獨立頂層 b2 命名空間（嚴守盲審 §5 W1–W3）。"""
    import inbox as inbox_mod  # type: ignore

    b2_projects: dict[str, dict[str, Any]] = {}
    t_proj_start = time.monotonic()
    for p in projects:
        pid = str(p.get("id") or "").strip()
        if not pid:
            continue
        pid_key = pid.casefold()
        local_path = Path(p["path"]) if p.get("local_available") and p.get("path") else None
        if (time.monotonic() - t_proj_start) > projects_budget_s:
            budget_err = {"status": "error", "reason": f"超過 specs/now/mem 採集時間預算（{projects_budget_s:.1f}s）"}
            b2_projects[pid_key] = {
                "specs": dict(budget_err),
                "milestone": dict(budget_err),
                "now": dict(budget_err),
                "mem": dict(budget_err),
                "rules_bridge": dict(budget_err),
                "considered": dict(budget_err),
            }
            continue
        entry: dict[str, Any] = {}
        # 直接沿用專案摘要，不重讀會持續更新的 NOW.md 與 specs。
        ms = p.get("milestone")
        if isinstance(ms, dict):
            failed = ms.get("source") == "error"
            entry["milestone"] = {**ms, "status": "error" if failed else "ok",
                                  "reason": "milestone unavailable" if failed else None}
        for key, fn in (
            ("specs", lambda _pid=pid: inbox_mod.collect_project_specs(state_dir, _pid)),
            ("now", lambda _pid=pid: _collect_project_now_b2(state_dir, _pid)),
            ("mem", lambda _pid=pid, _lp=local_path: _collect_project_mem_b2(state_dir, _pid, local_path=_lp)),
            ("rules_bridge", lambda _lp=local_path: _collect_project_rules_bridge(_lp)),
            ("considered", lambda _pid=pid: inbox_mod.collect_project_considered(state_dir, _pid)),
        ):
            try:
                entry[key] = fn()
            except Exception as exc:  # noqa: BLE001
                # W3：單區段失敗回 status=error 絕不補空集合
                entry[key] = {"status": "error", "reason": sanitize(exc)}
        b2_projects[pid_key] = entry

    try:
        omnikeep_inbox = inbox_mod.collect_omnikeep_inbox(
            db_path=omnikeep_db,
            ledger_path=omnikeep_ledger,
            timeout_s=omnikeep_budget_s,
        )
    except Exception as exc:  # noqa: BLE001
        # W3：OmniKeep 採集例外只記 error 與 reason
        omnikeep_inbox = {"status": "error", "reason": sanitize(exc)}

    try:
        accounts_summary = _collect_accounts_summary_b2(state_dir, accounts_collector=accounts_collector, home=home)
    except Exception as exc:  # noqa: BLE001
        # W3：帳號摘要例外只記 error 與 reason
        accounts_summary = {"status": "error", "reason": sanitize(exc)}

    return {
        "generated_at": iso_utc(now),
        "projects": b2_projects,
        "omnikeep_inbox": omnikeep_inbox,
        "accounts_summary": accounts_summary,
    }


def collect_overview(
    state_dir: Path | None = None,
    *,
    sync: bool = False,
    now: datetime | None = None,
    default_repo_root: Path | None = ROOT,
    t3_runner: Callable[[Path], list[dict[str, Any]] | None] | None = None,
    runtime: dict[str, Any] | None = None,
    t3_show_runner: Callable[[str], str | None] | None = None,
    tag_budget_s: float | None = TAG_FETCH_BUDGET_S,
    accounts_collector: Callable[..., dict[str, Any]] | None = None,
    omnikeep_db: Path | None = None,
    omnikeep_ledger: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """產出跨專案指揮台完整快照（schema v2：v1 全部欄位＋戰情台 attention_queue 等頂層欄位）。

    runtime 是運行態三軸快照（伺服器的背景巡檢會傳進來）；沒給就讀 snapshot.json 裡最新的，太舊或沒有就當場掃一輪。
    """
    sdir = state_dir if state_dir is not None else default_state_dir()
    ref_now = utc_now(now)
    sync_result = sync_status_repo(sdir) if sync else None
    cfg = load_config(sdir)
    entries = discover_projects(sdir, cfg, default_repo_root=default_repo_root)
    if runtime is None:
        runtime = latest_runtime(sdir, now=ref_now, default_repo_root=default_repo_root, cfg=cfg, entries=entries)
    runtime_by_id = {str(k).lower(): v for k, v in ((runtime or {}).get("projects") or {}).items() if isinstance(v, dict)}

    from . import threads_gov

    now_links: dict[str, str] = {}
    for e in entries:
        now_file = status_repo_dir(sdir) / str(e["id"]) / "NOW.md"
        if now_file.is_file():
            try:
                now_links[str(e["id"])] = parse_now_md(read_utf8(now_file)).get("main_thread") or ""
            except OSError:
                pass
    mains = threads_gov.mainline_map(sdir, now_links)
    def_threads = threads_gov.deferred_map(sdir)
    budget = {"remaining": float(tag_budget_s)} if tag_budget_s is not None else None
    projects = [
        collect_project(e, state_dir=sdir, cfg=cfg, now=ref_now, t3_runner=t3_runner,
                        runtime_project=runtime_by_id.get(str(e["id"]).lower()),
                        mainline=mains.get(str(e["id"]).lower()),
                        deferred_threads=def_threads,
                        t3_show_runner=t3_show_runner,
                        tag_budget=budget)
        for e in entries
    ]
    projects.sort(
        key=lambda p: (
            LANE_META[p["lane"]]["order"],
            -p["open_critiques_count"],
            -len(p["block_reasons"]),
            -(1 if p["stale"] else 0),
            p["days_idle"],
            p["name"].lower(),
        )
    )

    counts = {lane: 0 for lane in LANE_META}
    stale_count = 0
    overloaded_total = 0
    settle_total = 0
    deferred_total = 0
    open_critiques_total = 0
    pending_previews_total = 0
    stale_pending_total = 0
    for p in projects:
        counts[p["lane"]] += 1
        if p.get("block_tier") in ("stale_pending", "active_deferred"):
            stale_pending_total += 1
        if p["stale"]:
            stale_count += 1
        overloaded_total += int(p["t3"].get("overloaded_count") or 0)
        settle_total += int(p["t3"].get("ready_to_settle_count") or 0)
        deferred_total += int(p["t3"].get("deferred_count") or 0)
        open_critiques_total += p["open_critiques_count"]
        pending_previews_total += int((p.get("previews") or {}).get("pending_count") or 0)
    runtime_total = {k: sum(p["runtime_counts"][k] for p in projects) for k in ("services", "ok", "warn", "bad", "idle")}

    b2_section = collect_b2_section(
        projects,
        state_dir=sdir,
        now=ref_now,
        omnikeep_db=omnikeep_db,
        omnikeep_ledger=omnikeep_ledger,
        accounts_collector=accounts_collector,
        home=home,
    )
    code_rev = _git_head_short(default_repo_root if default_repo_root is not None else ROOT)
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "contract_version": SNAPSHOT_CONTRACT_VERSION,
        "writer": {
            "name": "collector",
            "code_rev": code_rev,
            "contract_version": SNAPSHOT_CONTRACT_VERSION,
        },
        "generated_at": iso_utc(ref_now),
        "generated_local": fmt_local_time(ref_now),
        "state_dir": str(sdir),
        "status_repo_exists": status_repo_dir(sdir).is_dir(),
        "sync": sync_result,
        "settings": {
            "t3_base_url": cfg["t3_base_url"],
            "parked_days": cfg["parked_days"],
            "overload_items": cfg["overload_items"],
            "auto_commit_status": cfg["auto_commit_status"],
            "auto_push_status": cfg["auto_push_status"],
        },
        "summary": {
            "total": len(projects),
            "blocked_on_me": counts["blocked_on_me"],
            "ready_to_settle": counts["ready_to_settle"],
            "active": counts["active"],
            "parked": counts["parked"],
            "stale": stale_count,
            "open_critiques": open_critiques_total,
            "ready_to_settle_threads": settle_total,
            "deferred_threads": deferred_total,
            "overloaded_threads": overloaded_total,
            "runtime_services": runtime_total["services"],
            "runtime_bad": runtime_total["bad"],
            "runtime_warn": runtime_total["warn"],
            "pending_previews": pending_previews_total,
            "stale_pending": stale_pending_total,
        },
        "runtime": {k: v for k, v in runtime.items() if k != "projects"} if isinstance(runtime, dict) else None,
        "projects": projects,
        "b2": b2_section,
        **build_warroom(projects, state_dir=sdir, overload_items=cfg["overload_items"], now=ref_now),
    }


_SNAPSHOT_LOCK = threading.RLock()


def _newer(a: Any, b: Any) -> bool:
    """a 的時間是否嚴格比 b 新（一律轉 UTC datetime 比較；解析不了的當最舊）。"""
    da, db = parse_timestamp(a), parse_timestamp(b)
    if da is None:
        return False
    return db is None or da > db


def _merge_runtime(kept: dict[str, Any] | None, incoming: dict[str, Any] | None) -> dict[str, Any] | None:
    """合併舊快照與本次寫入的 runtime：
    - 統一以 UTC datetime 比較 generated_at（避免 +08:00 與 +00:00 字串排序倒退）；
    - 缺合法時間戳的新物件不得覆蓋已有合法時間戳的舊物件；
    - 同時間戳（或 incoming 為不含 projects 的部分更新，例如 overview.runtime）時保留既有 runtime.projects。"""
    if not isinstance(kept, dict) or not kept:
        return dict(incoming) if isinstance(incoming, dict) else None
    if not isinstance(incoming, dict) or not incoming:
        return dict(kept)
    dt_k = parse_timestamp(kept.get("generated_at"))
    dt_i = parse_timestamp(incoming.get("generated_at"))
    if dt_k is not None and (dt_i is None or dt_k > dt_i):
        return dict(kept)
    if dt_k is not None and dt_i is not None and dt_k == dt_i:
        merged = {**kept, **incoming}
        if isinstance(kept.get("projects"), dict) and not isinstance(incoming.get("projects"), dict):
            merged["projects"] = kept["projects"]
        return merged
    # incoming 嚴格較新（或 kept 缺合法時間戳）
    return dict(incoming)


def _ensure_v2_fields(doc: dict[str, Any], *, state_dir: Path) -> None:
    """發布 schema_version: 2 前確保契約必要欄位全部齊全（含首次只寫 runtime 的情況）。"""
    if not isinstance(doc.get("projects"), list):
        doc["projects"] = []
    if not isinstance(doc.get("summary"), dict):
        doc["summary"] = {}
    if not isinstance(doc.get("attention_queue"), list):
        try:
            doc.update(build_warroom(doc["projects"], state_dir=state_dir, overload_items=int(
                (doc.get("settings") or {}).get("overload_items") or DEFAULT_CONFIG["overload_items"])))
        except Exception as exc:  # noqa: BLE001  戰情台欄位算不出來不能讓快照寫不進去
            sys.stderr.write(f"[cockpit] 戰情台欄位計算失敗：{sanitize(exc)}\n")
    doc.setdefault("attention_queue", [])
    doc.setdefault("running_threads", [])
    doc.setdefault("deferred_threads", [])
    doc.setdefault("sick_threads", [])
    doc.setdefault("pin_drift", [])
    doc.setdefault("gc_proposals", [])
    doc.setdefault("gc_summary", {"excluded_mainlines": 0, "checked": 0, "executed": False,
                                  "paused": False, "paused_reason": None})
    doc.setdefault("mainlines", {})
    doc["schema_version"] = SNAPSHOT_SCHEMA_VERSION
    # W2：僅於缺值時補 2.0，絕不補 b2，也絕不覆蓋成 2.1（防止舊碼／純 runtime 寫入偽裝成已計算 B2）
    doc.setdefault("contract_version", "2.0")


def write_snapshot(state_dir: Path, overview: dict[str, Any] | None = None, *, runtime: dict[str, Any] | None = None) -> Path:
    """原子寫入 ~/.omnikit/cockpit/snapshot.json（給面板以外的讀者，例如桌面小工具 DeskCat）。

    兩個寫入者共用這一份：開面板／`--write-snapshot` 時的總覽（專案清單、球權分流、戰情台 v2 欄位），與背景巡檢每一輪的運行態三軸。
    - 整段讀改寫都在跨行程鎖（cockpit/snapshot.lock）與行程內 RLock 裡做，兩個程序同時寫不會互蓋。
    - 給 overview：統一用 UTC 比較 overview_generated_at，較舊或缺時間戳不覆蓋既有總覽，防並發倒退。
    - 給 runtime：統一用 UTC 比較 runtime.generated_at，同時間戳部分更新保留既有 runtime.projects，較舊或缺時間戳保留舊的。
    - 發布 schema_version: 2 前一定補齊必要頂層欄位（含首次只寫 runtime）。
    """
    out = cockpit_dir(state_dir) / "snapshot.json"
    with _SNAPSHOT_LOCK, snapshot_lock(state_dir):
        prev = read_snapshot(state_dir)
        prev_ov_at = prev.get("overview_generated_at") or (
            prev.get("generated_at")
            if prev.get("schema_version") != SNAPSHOT_SCHEMA_VERSION and prev.get("projects") is not None
            else None
        )
        use_overview = False
        if overview is not None:
            ov_at = overview.get("generated_at")
            prev_dt = parse_timestamp(prev_ov_at)
            ov_dt = parse_timestamp(ov_at)
            if prev_dt is None or (ov_dt is not None and ov_dt >= prev_dt):
                use_overview = True
        if use_overview and overview is not None:
            doc = dict(overview)
            doc["overview_generated_at"] = overview.get("generated_at")
        else:
            doc = dict(prev)
            if prev_ov_at is not None:
                doc.setdefault("overview_generated_at", prev_ov_at)
        kept = prev.get("runtime") if isinstance(prev.get("runtime"), dict) else None
        incoming_rt = runtime if runtime is not None else (
            overview.get("runtime") if (use_overview and isinstance((overview or {}).get("runtime"), dict)) else None
        )
        merged_rt = _merge_runtime(kept, incoming_rt)
        if merged_rt is not None:
            if not isinstance(merged_rt.get("projects"), dict) and isinstance(doc.get("projects"), list):
                # collect_overview() 的回傳契約將 runtime.projects 剝離至各專案的 p["runtime"]；
                # 寫入 snapshot.json 時還原為 dict（即使為 {} 亦保留鍵），確保 latest_runtime() 命中快取
                rebuilt = {
                    str(p["id"]): p["runtime"]
                    for p in doc["projects"]
                    if isinstance(p, dict) and p.get("id") and isinstance(p.get("runtime"), dict)
                }
                if rebuilt or use_overview:
                    merged_rt["projects"] = rebuilt
            doc["runtime"] = merged_rt
            rt_ts = merged_rt.get("generated_at")
            cur_ts = doc.get("generated_at")
            if _newer(rt_ts, cur_ts) or (parse_timestamp(cur_ts) is None and rt_ts):
                doc["generated_at"] = rt_ts
                doc["generated_local"] = merged_rt.get("generated_local") or doc.get("generated_local")
            elif not cur_ts and rt_ts:
                doc["generated_at"] = rt_ts
            if isinstance(merged_rt.get("projects"), dict) and isinstance(doc.get("projects"), list):
                by_id = {str(k).lower(): v for k, v in merged_rt["projects"].items()}
                doc["projects"] = [{**p, "runtime": by_id.get(str(p.get("id")).lower())} if isinstance(p, dict) else p
                                   for p in doc["projects"]]
        doc["wake_grace_active"] = bool((doc.get("runtime") or {}).get("wake_grace_active"))
        if doc:
            _ensure_v2_fields(doc, state_dir=state_dir)
        write_utf8_atomic(out, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return out


# ---------- 個人疊層：工具名冊與模型偏好 ----------

def collect_tools_overlay(state_dir: Path | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    """讀取 OmniKit 共用名冊並疊加目前個人 profile、私有模組與模型偏好。"""
    sdir = state_dir if state_dir is not None else default_state_dir()
    ddir = data_dir if data_dir is not None else (ROOT / "data")
    try:
        import dispatch as dispatch_mod  # type: ignore
        import profiles as profiles_mod  # type: ignore
        import validate as validate_mod  # type: ignore
    except ImportError as exc:
        return {"available": False, "error": f"缺少必要相依套件（請以 uv run 執行）：{sanitize(exc)}"}

    errors, roster = validate_mod.check(ddir, state=sdir, private=True)
    profile_name = roster.get("profile") or "default"
    profile_dir_str = roster.get("profile_dir")
    profile_dir = Path(profile_dir_str) if profile_dir_str else profiles_mod.folder(ddir, sdir, profile_name)

    personal_dispatch: dict[str, Any] = {}
    try:
        personal_dispatch = dispatch_mod.personal(profile_dir) or {}
    except (OSError, ValueError, KeyError, TypeError):
        personal_dispatch = {}

    slots_by_id = {s["id"]: s for s in roster.get("slots") or []}
    modules_by_id = {m["id"]: m for m in roster.get("modules") or []}
    enabled_set = set(roster.get("enabled") or [])

    status_counts: dict[str, int] = {}
    tools_list: list[dict[str, Any]] = []
    for tid, doc in sorted((roster.get("tools") or {}).items()):
        st = str(doc.get("status") or "pending")
        status_counts[st] = status_counts.get(st, 0) + 1
        slot_names = [slots_by_id[s]["name"] for s in doc.get("slots", []) if s in slots_by_id]
        mod_ids = list(dict.fromkeys(slots_by_id[s].get("module", "") for s in doc.get("slots", []) if s in slots_by_id))
        tools_list.append({
            "id": tid,
            "name": doc.get("name") or tid,
            "status": st,
            "kind": doc.get("kind") or "",
            "slots": doc.get("slots") or [],
            "slot_names": slot_names,
            "modules": [modules_by_id[m]["name"] for m in mod_ids if m in modules_by_id],
            "enabled_in_profile": (not mod_ids) or any(m in enabled_set for m in mod_ids),
            "summary": doc.get("summary") or doc.get("reason") or "",
            "trigger_when": doc.get("trigger_when") or "",
            "url": doc.get("url") or "",
            "works_with": doc.get("works_with") or [],
            "trial_until": doc.get("trial_until") or "",
            "replaces": doc.get("replaces") or "",
        })

    order_map = {"default": 0, "trial": 1, "on_demand": 2, "assess": 3, "retired": 4, "rejected": 5, "pending": 6}
    tools_list.sort(key=lambda t: (order_map.get(t["status"], 9), t["name"].lower()))

    # 整理個人實例清單（絕不印出任何敏感資料）
    instances_summary = []
    for inst_id, info in (personal_dispatch.get("instances") or {}).items():
        if not isinstance(info, dict):
            continue
        instances_summary.append({
            "id": inst_id,
            "driver": info.get("driver") or "",
            "account": info.get("account") or "",
            "classes": info.get("classes") or [],
            "auto_dispatch": bool(info.get("classes")),
            "note": info.get("note") or "",
        })

    return {
        "available": True,
        "validation_errors": errors[:10],
        "profile": {
            "name": profile_name,
            "dir": str(profile_dir) if profile_dir else "",
            "domains": roster.get("domains"),
            "private_modules": (roster.get("private") or {}).get("loaded") or [],
            "visibility": personal_dispatch.get("visibility") or "visible",
            "thinking_preference": personal_dispatch.get("thinking_preference") or "default",
            "on_exhausted": personal_dispatch.get("on_exhausted") or "fail_closed",
            "exclude_models": personal_dispatch.get("exclude_models") or [],
            "instances": instances_summary,
        },
        "counts": {
            "total": len(tools_list),
            **status_counts,
        },
        "tools": tools_list,
    }


# ---------- 個人疊層：多帳號與額度 ----------

def _collect_codex_status(home: Path | None = None) -> list[dict[str, Any]]:
    """讀取本機 Codex 設定目錄狀態（不讀任何 auth.json 憑證值），讓無 Claude 用戶在額度頁也能看見 Codex。"""
    h = home if home is not None else Path.home()
    dirs = [h / ".codex"]
    try:
        import homes as homes_mod  # type: ignore

        for f in homes_mod.discover(h):
            if f.agent == "codex" and f.path not in dirs:
                dirs.append(f.path)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[cockpit] 無法列舉其他 Codex 設定目錄（{type(exc).__name__}），僅檢查預設目錄。\n")

    out: list[dict[str, Any]] = []
    has_cli = bool(shutil.which("codex") or shutil.which("codex.cmd"))
    for idx, d in enumerate(dirs):
        if not d.is_dir() and not (idx == 0 and has_cli):
            continue
        logged_in = (d / "auth.json").is_file()
        import doctor

        hooks_trusted, _ = doctor._codex_toml_hooks_wired(d, all_scripts=True)
        has_rules = (d / "AGENTS.md").is_file()
        out.append({
            "id": "codex" if idx == 0 else d.name,
            "label": "Codex（預設）" if idx == 0 else f"Codex（{d.name}）",
            "cli_installed": has_cli,
            "logged_in": logged_in,
            "rules_connected": has_rules,
            "hooks_trusted": hooks_trusted,
            "quota_note": "OpenAI Codex CLI 目前未公開本地剩餘額度快取檔；可在 Codex 輸入 /status 查看即時用量",
        })
    return out


def _deskcat_port(home=None):
    appdata = os.environ.get("APPDATA") if home is None or Path(home) == Path.home() else None
    base = Path(appdata) if appdata else (Path(home) if home is not None else Path.home()) / ".config"
    try:
        settings = json.loads((base / "t3-deskcat" / "settings.json").read_text(encoding="utf-8-sig"))
        port = int(settings.get("mobilePort", 8765))
    except (OSError, ValueError, TypeError, AttributeError):
        port = 8765
    return port if 1024 <= port <= 65535 else 8765


def collect_accounts(state_dir: Path | None = None, *, refresh_agy: bool = False, home: Path | None = None) -> dict[str, Any]:
    """透過 account_pool.py 讀取 Claude + Antigravity 多帳號額度，並整合 Codex 連線狀態（不存不印任何 token）。"""
    sdir = state_dir if state_dir is not None else default_state_dir()
    codex_list = _collect_codex_status(home)
    script = SCRIPTS_DIR / "account_pool.py"
    if not script.is_file():
        return {"available": False, "error": "找不到 account_pool.py", "codex": codex_list}

    import homes as homes_mod  # type: ignore

    if home is not None and not homes_mod.is_real_home(home):
        env = homes_mod.isolated_environ(home)
    else:
        env = dict(os.environ)
    env["OMNIKIT_STATE_DIR"] = str(sdir)
    env["PYTHONUTF8"] = "1"
    cmd = [sys.executable, str(script), "usage", "--json"]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 12,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, check=False, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "error": sanitize(exc), "codex": codex_list}

    if proc.returncode != 0:
        return {"available": False, "error": sanitize(proc.stderr or proc.stdout or "讀取帳號額度失敗"), "codex": codex_list}
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        return {"available": False, "error": "帳號額度回傳非合法 JSON", "codex": codex_list}

    # 去除本機敏感絕對設定目錄不必要資訊，保留乾淨展示欄位
    return {
        "available": True,
        "refreshed_agy": False,
        "deskcat_web_port": _deskcat_port(home),
        "generated_at": iso_utc(utc_now()),
        "claude": doc.get("claude") or [],
        "claude_selection": doc.get("claude_selection"),
        "antigravity": doc.get("antigravity") or [],
        "codex": codex_list,
        "codex_usage": doc.get("codex") or [],
        "alerts": doc.get("alerts") or [],
    }


# ---------- CLI：給 DeskCat [刷新] 與 `kit.py next --refresh` 用 ----------

def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="OmniKit 戰情台快照採集（寫 ~/.omnikit/cockpit/snapshot.json，schema v2）")
    ap.add_argument("--write-snapshot", action="store_true", help="採一輪總覽並原子寫入 snapshot.json")
    ap.add_argument("--state", help="狀態目錄（預設 ~/.omnikit 或 OMNIKIT_STATE_DIR）")
    ap.add_argument("--json", action="store_true", help="印出寫入的快照摘要（JSON）")
    ap.add_argument("--no-tags", action="store_true", help="這一輪不開 t3 thread show 讀末句標籤（只用快取）")
    args = ap.parse_args(argv)
    if not args.write_snapshot:
        ap.print_help()
        return 2
    state = Path(args.state).expanduser() if args.state else default_state_dir()
    ov = collect_overview(state, tag_budget_s=0.0 if args.no_tags else TAG_FETCH_BUDGET_S)
    path = write_snapshot(state, ov)
    doc = read_snapshot(state)
    summary = {
        "ok": True, "path": str(path), "schema_version": doc.get("schema_version"),
        "contract_version": doc.get("contract_version"),
        "writer_code_rev": (doc.get("writer") or {}).get("code_rev") if isinstance(doc.get("writer"), dict) else None,
        "generated_at": doc.get("generated_at"), "overview_generated_at": doc.get("overview_generated_at"),
        "projects": len(doc.get("projects") or []), "attention": len(doc.get("attention_queue") or []),
        "running": len(doc.get("running_threads") or []), "sick": len(doc.get("sick_threads") or []),
        "pin_drift": len(doc.get("pin_drift") or []), "gc_proposals": len(doc.get("gc_proposals") or []),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(f"snapshot.json 已寫入（schema v{summary['schema_version']} / contract {summary['contract_version']}）：{path}；"
              f"輪到你／可收割／病態 {summary['attention']} 筆、在跑 {summary['running']} 條、掉 pin 主線 {summary['pin_drift']} 條")
    return 0


if __name__ == "__main__":
    # 直接 `uv run engine/cockpit/collector.py` 時改用套件身分載入，讓 `from . import probes, threads_gov` 可用
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    from engine.cockpit import collector as _pkg_collector

    sys.exit(_pkg_collector.main())
