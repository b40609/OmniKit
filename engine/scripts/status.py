# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 本機優先狀態板引擎（免 GitHub 私人 repo 即可開箱使用 NOW.md 與交接，相容既有遠端狀態庫）。

設計要點（回應盲審 P0-3、P1-6、P1-7）：
1. 零帳號預設：~/.omnikit/status 不存在或無 .git 時，自動以 `git init -b main` 初始化本機狀態庫，
   並僅在 OmniKit 新初始化的本機庫設定 repo 層級固定身分（OmniKit <omnikit@localhost.invalid>）與
   `commit.gpgsign=false`，即使新電腦完全沒設全域 git 身分或開了 GPG 簽章也能穩定保留版本紀錄。
2. 零干擾相容：若 ~/.omnikit/status 原本已是綁定遠端的 git repo（例如維護者的私人狀態庫），不改任何 git config，
   自動識別為 `remote` 模式。
3. 邊界隔離：所有 git 呼叫明確指定 `--git-dir` 與 `--work-tree`，並設 `GIT_CEILING_DIRECTORIES`、
   `GIT_TERMINAL_PROMPT=0`、`GCM_INTERACTIVE=Never` 與 `stdin=DEVNULL`，絕不誤寫上層家目錄 repo、絕不彈憑證視窗。
4. 跨行程排他鎖：`~/.omnikit/locks/status.lock`（Windows 用 msvcrt.locking，POSIX 用 fcntl.flock）。

用法：
  uv run engine/scripts/status.py init [--json]
  uv run engine/scripts/status.py sync [--json]
  uv run engine/scripts/status.py path <專案代號> [--project-path <路徑>] [--ensure] [--json]
  uv run engine/scripts/status.py save [-m <訊息>] [--path <相對路徑>...] [--push] [--json]
  uv run engine/scripts/status.py history <專案代號> [--limit 10] [--json]
  uv run engine/scripts/status.py restore <專案代號> --rev <commit> [--json]
  uv run engine/scripts/status.py --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_lock
import statedir
from fsretry import retry

SAFE_PROJECT_ID = re.compile(r"^[\w.-]+$")
WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
SAFE_REV = re.compile(r"^[0-9a-fA-F]{4,40}$")
GITATTRIBUTES = "* text=auto eol=lf\n*/handoffs/** merge=union\nhandoffs/** merge=union\n"
GITIGNORE = ".omnikit-tmp-*\n*.bak*\n"
NOW_MAX_BYTES = 6144
NOW_MAX_LINE_CHARS = 500
MEM_DECISIONS_BEGIN = "<!-- omnikit-mem:decisions:begin -->"
MEM_DECISIONS_END = "<!-- omnikit-mem:decisions:end -->"
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_H23_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
_CHECKBOX_OPEN_RE = re.compile(r"^\s*[-*+]\s*\[\s\]\s+")
_CHECKBOX_ANY_RE = re.compile(r"^\s*[-*+]\s*\[([ xX])\]\s*(.+?)\s*$")
_BULLET_ANY_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_NOW_REL_RE = re.compile(r"^([^/\\]+)/NOW\.md$", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_TRAILING_NOTE_RE = re.compile(r"(?:\s*[（(][^（()）]{1,48}[)）])+\s*$")
_NORM_STRIP_RE = re.compile(r"[\s`*_~「」『』()（）\[\].,，。、：:；;！？!?—–\-]+")
_ARCHIVE_READ_BUDGET_BYTES = 4 * 1024 * 1024
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def validate_project_id(project_id: str) -> str:
    pid = str(project_id or "").strip()
    if (
        not pid
        or pid.startswith(".")
        or pid.strip(".") == ""
        or pid.endswith((".", " "))
        or pid.split(".")[0].upper() in WIN_RESERVED
        or not SAFE_PROJECT_ID.match(pid)
    ):
        raise ValueError(f"不合法的專案代號：{project_id!r}（只允許中英數字、底線、點與連字號，且不可為句點開頭或全為點號）")
    return pid


def status_dir(state: Path | None = None) -> Path:
    base = state if state is not None else statedir.state_dir()
    return base / "status"


@contextlib.contextmanager
def status_lock(state: Path):
    with file_lock.reentrant_file_lock(Path(state) / "locks" / "status.lock"):
        yield


def _git_env(sdir: Path, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    base = dict(extra_env if extra_env is not None else os.environ)
    for k in list(base):
        if k.startswith("GIT_") and k not in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_EXEC_PATH"):
            base.pop(k, None)
    base["GIT_CEILING_DIRECTORIES"] = str(sdir.parent.resolve())
    base["GIT_TERMINAL_PROMPT"] = "0"
    base["GCM_INTERACTIVE"] = "Never"
    return base


def _run_git(sdir: Path, args: list[str], *, timeout: int = 15, extra_env: dict[str, str] | None = None,
             use_git_dir: bool = True, strip_stdout: bool = True, literal_pathspecs: bool = False) -> tuple[int, str, str]:
    git_exe = shutil.which("git")
    if not git_exe:
        return 127, "", "找不到 git 執行檔"
    cmd = [git_exe, "-c", "core.longpaths=true", "-c", "core.quotepath=false"]
    if literal_pathspecs:
        cmd.append("--literal-pathspecs")
    if use_git_dir:
        # 使用相對於 cwd(sdir) 的 .git，避免 Windows 含中文長路徑超過 260 UTF-8 bytes 觸發 fatal: '$GIT_DIR' too big
        cmd.extend(["--git-dir=.git", "--work-tree=."])
    cmd.extend(args)
    kw: dict[str, Any] = {
        "cwd": str(sdir),
        "env": _git_env(sdir, extra_env),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, check=False, **kw)
        out = (proc.stdout or "").strip() if strip_stdout else (proc.stdout or "")
        return proc.returncode, out, (proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def detect_mode(sdir: Path, *, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    git_dir = sdir / ".git"
    if not git_dir.exists():
        return {"initialized": False, "mode": "uninitialized", "remote": "", "stale_lock": False}
    lock_p = git_dir / "index.lock"
    stale_lock = False
    if lock_p.is_file():
        try:
            age_sec = datetime.now().timestamp() - lock_p.stat().st_mtime
            stale_lock = age_sec > 600
        except OSError:
            stale_lock = False
    rc, out, _ = _run_git(sdir, ["remote", "get-url", "origin"], extra_env=extra_env)
    remote = out.strip() if rc == 0 and out.strip() else ""
    return {
        "initialized": True,
        "mode": "remote" if remote else "local",
        "remote": remote,
        "stale_lock": stale_lock,
    }


def _write_text_lf(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    retry(path.write_bytes, content.replace("\r\n", "\n").encode("utf-8"))


def init_status(state: Path | None = None, *, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    sdir = status_dir(base_state)
    sdir.mkdir(parents=True, exist_ok=True)
    with status_lock(base_state):
        info = detect_mode(sdir, extra_env=extra_env)
        if info["initialized"]:
            return {"ok": True, "created": False, "dir": str(sdir), **info}

        if not shutil.which("git"):
            return {
                "ok": True,
                "created": False,
                "initialized": False,
                "mode": "plain",
                "remote": "",
                "dir": str(sdir),
                "note": "找不到 git，暫以純資料夾模式運作",
            }

        had_files = any(p.name not in (".gitattributes", ".gitignore") for p in sdir.iterdir())
        rc, _, err = _run_git(sdir, ["init", "-b", "main", "--template="], extra_env=extra_env, use_git_dir=False)
        if rc != 0:
            rc, _, err = _run_git(sdir, ["init", "--template="], extra_env=extra_env, use_git_dir=False)
            if rc == 0:
                _run_git(sdir, ["symbolic-ref", "HEAD", "refs/heads/main"], extra_env=extra_env)
        if rc != 0:
            return {"ok": False, "created": False, "initialized": False, "mode": "error", "dir": str(sdir), "error": err}

        # 只對 OmniKit 新建的本機庫設定 repo 層級固定身分與關簽章，絕不碰全域設定
        for k, v in (
            ("user.name", "OmniKit"),
            ("user.email", "omnikit@localhost.invalid"),
            ("commit.gpgsign", "false"),
            ("tag.gpgSign", "false"),
            ("core.autocrlf", "false"),
            ("core.longpaths", "true"),
        ):
            _run_git(sdir, ["config", "--local", k, v], extra_env=extra_env)

        if not (sdir / ".gitattributes").is_file():
            _write_text_lf(sdir / ".gitattributes", GITATTRIBUTES)
        if not (sdir / ".gitignore").is_file():
            _write_text_lf(sdir / ".gitignore", GITIGNORE)

        _run_git(sdir, ["add", "-A"], extra_env=extra_env)
        msg = "chore: 匯入既有本機狀態板" if had_files else "chore: 初始化本機狀態板"
        rc_c, _, err_c = _run_git(sdir, ["commit", "-m", msg], extra_env=extra_env)
        return {
            "ok": rc_c == 0,
            "created": True,
            "initialized": True,
            "mode": "local",
            "remote": "",
            "stale_lock": False,
            "dir": str(sdir),
            **({"error": err_c} if rc_c != 0 else {}),
        }


def sync_status(state: Path | None = None, *, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    sdir = status_dir(base_state)
    if not (sdir / ".git").exists():
        init_res = init_status(base_state, extra_env=extra_env)
        if not init_res.get("ok"):
            return {"ok": False, "synced": False, "mode": "error", "reason": init_res.get("error") or "初始化狀態板失敗"}
    with status_lock(base_state):
        info = detect_mode(sdir, extra_env=extra_env)
        if info["mode"] != "remote":
            return {
                "ok": True,
                "synced": True,
                "mode": info["mode"],
                "message": "本機狀態板就緒（免遠端帳號）",
                "stale_lock": info["stale_lock"],
            }
        rc_up, _, _ = _run_git(sdir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], extra_env=extra_env)
        if rc_up != 0:
            rc_f, _, err_f = _run_git(sdir, ["fetch", "origin"], timeout=20, extra_env=extra_env)
            if rc_f != 0:
                return {"ok": False, "synced": False, "mode": "remote", "reason": err_f or "遠端連線 fetch 失敗"}
            rc_rm, _, _ = _run_git(sdir, ["rev-parse", "--verify", "-q", "refs/remotes/origin/main"], extra_env=extra_env)
            if rc_rm != 0:
                return {"ok": True, "synced": True, "mode": "remote", "message": "遠端狀態庫目前為空（首次 save --push 時將自動建立分支）"}
            _run_git(sdir, ["branch", "--set-upstream-to=origin/main", "main"], extra_env=extra_env)
        rc, out, err = _run_git(sdir, ["pull", "--ff-only"], timeout=20, extra_env=extra_env)
        if rc == 0:
            return {"ok": True, "synced": True, "mode": "remote", "message": out or "已同步遠端狀態庫"}
        return {"ok": False, "synced": False, "mode": "remote", "reason": err or out or "git pull --ff-only 失敗"}


def initial_now_template(project_id: str, project_path: str = "") -> str:
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    path_line = f"`{project_path}`" if project_path else "（本機專案）"
    return (
        f"# {project_id} 狀態板\n\n"
        f"- 更新時間：{now_str}\n"
        f"- 專案路徑：{path_line}\n\n"
        "## 完工路徑\n"
        "還有 1 步，完成 0 步（上坡）\n"
        "- [ ] 盤點需求與建立第一階段完工步驟\n\n"
        "## 目前結論\n"
        "- 已建立本機狀態板（零帳號免 GitHub，自動保留本機歷史紀錄）\n\n"
        "## 不滿意待改\n\n"
        "## 等使用者決定的事\n"
        "- 無\n\n"
        "## 下一步\n"
        "- 【agent 可直接做】開啟專案對話，對照程式碼與目標更新 NOW.md\n"
    )


def project_now_path(
    project_id: str,
    *,
    state: Path | None = None,
    project_path: str = "",
    ensure: bool = False,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    pid = validate_project_id(project_id)
    sdir = status_dir(base_state)
    sdir.mkdir(parents=True, exist_ok=True)
    base_resolved = sdir.resolve()
    target = (sdir / pid / "NOW.md").resolve()
    if base_resolved not in target.parents:
        raise ValueError("不合法的狀態板路徑")
    created = False
    if ensure and not target.is_file():
        init_status(base_state, extra_env=extra_env)
        _write_text_lf(target, initial_now_template(pid, project_path=project_path))
        save_status(
            state=base_state,
            message=f"status({pid}): 建立初始 NOW.md",
            rel_paths=[f"{pid}/NOW.md"],
            extra_env=extra_env,
        )
        created = True
    return {"ok": True, "project_id": pid, "path": str(target), "exists": target.is_file(), "created": created}


def now_section_sizes(text: str) -> list[tuple[str, int]]:
    """回傳 NOW.md 各 ## 區段（含開頭標頭）依 UTF-8 bytes 降冪排序之清單。"""
    sections: list[tuple[str, list[str]]] = [("（開頭標頭）", [])]
    for ln in text.replace("\r\n", "\n").splitlines():
        m = _H2_RE.match(ln)
        if m:
            sections.append((m.group(1).strip(), [ln]))
        else:
            sections[-1][1].append(ln)
    sized = [(name, len("\n".join(lines).encode("utf-8"))) for name, lines in sections if lines]
    sized.sort(key=lambda pair: (-pair[1], pair[0]))
    return sized


def inspect_now_file(path: Path) -> dict[str, Any]:
    """檢查單份 NOW.md 之大小、最大 3 個區段與單行超長提醒。"""
    if not path.is_file():
        return {"exists": False, "bytes": 0, "limit": NOW_MAX_BYTES, "over": False, "top_sections": [], "long_lines": 0}
    raw = path.read_bytes()
    txt = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    long_lines = sum(1 for ln in txt.splitlines() if len(ln) > NOW_MAX_LINE_CHARS)
    b_cnt, e_cnt = txt.count(MEM_DECISIONS_BEGIN), txt.count(MEM_DECISIONS_END)
    managed = "ok" if (b_cnt == 1 and e_cnt == 1 and txt.index(MEM_DECISIONS_BEGIN) < txt.index(MEM_DECISIONS_END)) else (
        "missing" if (b_cnt == 0 and e_cnt == 0) else "duplicate"
    )
    return {
        "exists": True,
        "bytes": len(raw),
        "limit": NOW_MAX_BYTES,
        "over": len(raw) > NOW_MAX_BYTES,
        "top_sections": now_section_sizes(txt)[:3],
        "long_lines": long_lines,
        "managed_block": managed,
    }


def _is_reparse_or_link(path: Path) -> bool:
    """跨平台判定路徑是否為符號連結或 Windows NTFS 目錄接合點／重解析點（防透過 junction 越界讀取）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return True
    if os.name == "nt":
        try:
            attrs = getattr(os.lstat(path), "st_file_attributes", 0)
            if attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
                return True
        except OSError:
            return False
    return False


def _safe_rel_in_sdir(sdir: Path, rel: str) -> Path | None:
    """逐層驗證相對路徑不含 `..`、絕對前綴、symlink 或 Windows NTFS junction，且解析後嚴格位於 `sdir` 之內（防前置越界讀取）。"""
    raw = str(rel or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    try:
        sdir_resolved = sdir.resolve()
        cur = sdir
        for part in parts:
            cur = cur / part
            if (cur.exists() or cur.is_symlink()) and _is_reparse_or_link(cur):
                return None
        cand_resolved = cur.resolve()
        if sdir_resolved not in cand_resolved.parents:
            return None
    except OSError:
        return None
    return cur


def _candidate_now_rels(sdir: Path, rel_paths: list[str] | None, extra_env: dict[str, str] | None) -> list[str]:
    found: list[str] = []
    if rel_paths:
        for raw in rel_paths:
            norm = os.path.normpath(str(raw)).replace("\\", "/").lstrip("/").removeprefix("./")
            if norm in (".", ""):
                for nf in sorted(sdir.glob("*/NOW.md")):
                    found.append(f"{nf.parent.name}/NOW.md")
            elif _NOW_REL_RE.match(norm):
                found.append(norm)
            else:
                target = _safe_rel_in_sdir(sdir, norm)
                if target is not None and target.is_dir():
                    cand = target / "NOW.md"
                    if cand.is_file() or cand.is_symlink():
                        found.append(f"{target.relative_to(sdir).as_posix()}/NOW.md")
    status_args = ["status", "--porcelain=v1", "-z", "-uall"]
    if rel_paths:
        status_args.extend(["--", *rel_paths])
    rc, out, _ = _run_git(sdir, status_args, extra_env=extra_env, strip_stdout=False)
    if rc == 0 and out:
        tokens = out.split("\0")
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            idx += 1
            if len(tok) < 4:
                continue
            xy = tok[:2]
            raw_p = tok[3:]
            orig_p = ""
            if (xy[0] in ("R", "C") or xy[1] in ("R", "C")) and idx < len(tokens):
                orig_p = tokens[idx]
                idx += 1  # porcelain -z 對 rename/copy 為「XY new_path\0orig_path\0」
            for cand_raw in (raw_p, orig_p):
                if not cand_raw:
                    continue
                norm_p = os.path.normpath(cand_raw).replace("\\", "/").lstrip("/").removeprefix("./")
                if _NOW_REL_RE.match(norm_p):
                    found.append(norm_p)
    return list(dict.fromkeys(found))


def _norm_task_text(text: str) -> str:
    """正規化待辦項目文字以便跨標點／排版微調比對。"""
    no_links = _MD_LINK_RE.sub(r"\1", str(text or ""))
    return _NORM_STRIP_RE.sub("", no_links).casefold()


def _task_core_norm(body: str) -> str:
    """先剝除 Markdown 連結，再僅剝除尾端狀態括號備註（如「（進行中）」「（已完成）」），絕不截斷冒號或任務主體。"""
    no_links = _MD_LINK_RE.sub(r"\1", str(body or "")).strip()
    core = _TRAILING_NOTE_RE.sub("", no_links).strip()
    return _NORM_STRIP_RE.sub("", core).casefold()


_INITIAL_TEMPLATE_TASKS = frozenset({"盤點需求與建立第一階段完工步驟"})


def _extract_checkbox_items(text: str) -> tuple[list[str], list[str]]:
    """抽出 NOW.md 中所有非佔位的未勾選 [ ] 與已勾選 [x] 條目內文（剝除開頭 UTF-8 BOM 並排除初始模板預設佔位句）。"""
    unchecked: list[str] = []
    checked: list[str] = []
    clean_text = str(text or "").lstrip("\ufeff").replace("\r\n", "\n")
    for ln in clean_text.splitlines():
        m = _CHECKBOX_ANY_RE.match(ln)
        if not m:
            continue
        body = m.group(2).strip()
        if _is_placeholder_item(body) or body in _INITIAL_TEMPLATE_TASKS:
            continue
        if m.group(1) == " ":
            unchecked.append(body)
        else:
            checked.append(body)
    return unchecked, checked


def _extract_wont_do_items(text: str) -> list[str]:
    """抽出 NOW.md『定了不做』區段中的非佔位項目（剝除開頭 UTF-8 BOM；使用者否決改移入定了不做不算誤丟）。"""
    out: list[str] = []
    in_wont = False
    clean_text = str(text or "").lstrip("\ufeff").replace("\r\n", "\n")
    for ln in clean_text.splitlines():
        hm = _H23_RE.match(ln)
        if hm:
            in_wont = _classify_now_heading(hm.group(2)) == "wont_do"
            continue
        if not in_wont:
            continue
        s = ln.strip()
        if not s:
            continue
        cb = _CHECKBOX_ANY_RE.match(ln)
        body = cb.group(2).strip() if cb else (_BULLET_ANY_RE.match(ln).group(1).strip() if _BULLET_ANY_RE.match(ln) else s)
        if not _is_placeholder_item(body):
            out.append(body)
    return out


def _consume_task_matches(
    pending: list[tuple[str, str, str]],
    pool: list[tuple[str, str]],
) -> tuple[list[tuple[str, str, str]], bool]:
    """以一對一消費制比對未配對舊條目與候選池（每筆候選最多抵銷 1 筆舊條目，防同文重複或歧義前綴碰撞）：
    1. 完整正規化完全相等；
    2. 剝除 Markdown 連結與尾端狀態括號後核心完全相等；
    3. 僅限長度 >= 6 之完整句被包含（如移入定了不做加前綴）或新版精簡後仍保留 >= 60% 且 >= 8 字。"""
    if not pending or not pool:
        return pending, False
    used = [False] * len(pool)
    matched = [False] * len(pending)
    any_hit = False

    # 第 1 輪：精確完整配對
    for i, (_body, old_full, _old_core) in enumerate(pending):
        for j, (cand_full, _cand_core) in enumerate(pool):
            if not used[j] and old_full == cand_full:
                used[j] = True
                matched[i] = True
                any_hit = True
                break

    # 第 2 輪：尾端括號剝除後核心精確配對
    for i, (_body, _old_full, old_core) in enumerate(pending):
        if matched[i] or not old_core:
            continue
        for j, (_cand_full, cand_core) in enumerate(pool):
            if not used[j] and cand_core and old_core == cand_core:
                used[j] = True
                matched[i] = True
                any_hit = True
                break

    # 第 3 輪：安全完整包含或 >= 60% 適度精簡（挑最長匹配並消耗）
    for i, (_body, old_full, _old_core) in enumerate(pending):
        if matched[i] or len(old_full) < 6:
            continue
        best_j = -1
        best_score = -1
        for j, (cand_full, _cand_core) in enumerate(pool):
            if used[j]:
                continue
            ok = (old_full in cand_full) or (
                len(cand_full) >= 8 and len(cand_full) * 10 >= len(old_full) * 6 and cand_full in old_full
            )
            if ok and len(cand_full) > best_score:
                best_j = j
                best_score = len(cand_full)
        if best_j >= 0:
            used[best_j] = True
            matched[i] = True
            any_hit = True

    remaining = [item for i, item in enumerate(pending) if not matched[i]]
    return remaining, any_hit


def _collect_archive_checkbox_norms(proj_dir: Path) -> list[tuple[str, str]]:
    """唯讀收集專案 archive/*.md 中所有 checkbox 條目之 (full_norm, core_norm)；嚴格拒絕 symlink 與 Windows NTFS junction 越界。"""
    if not proj_dir.is_dir() or _is_reparse_or_link(proj_dir):
        return []
    arch_dir = proj_dir / "archive"
    if not arch_dir.is_dir() or _is_reparse_or_link(arch_dir):
        return []
    try:
        proj_resolved = proj_dir.resolve()
        arch_resolved = arch_dir.resolve()
        if proj_resolved not in arch_resolved.parents:
            return []
    except OSError:
        return []
    norms: list[tuple[str, str]] = []
    read_bytes = 0
    for f in sorted(arch_dir.glob("*.md")):
        if _is_reparse_or_link(f) or not f.is_file():
            continue
        try:
            rf = f.resolve()
            if arch_resolved not in rf.parents or proj_resolved not in rf.parents:
                continue
            sz = rf.stat().st_size
            if sz <= 0 or read_bytes + sz > _ARCHIVE_READ_BUDGET_BYTES:
                continue
            txt = rf.read_bytes().decode("utf-8-sig", errors="replace")
            read_bytes += sz
        except OSError:
            continue
        u_items, c_items = _extract_checkbox_items(txt)
        for item in (*u_items, *c_items):
            n = _norm_task_text(item)
            if n:
                norms.append((n, _task_core_norm(item)))
    return norms


def _extract_now_item_pools(text: str) -> tuple[list[str], list[str], list[str]]:
    """單趟按行抽取 NOW.md 項目，確保每一行最多只歸屬一個候選桶（絕不將『定了不做』內之勾選項重複計數）：
    回傳 `(unchecked, checked, wont_do_non_checkbox)`。"""
    unchecked: list[str] = []
    checked: list[str] = []
    wont_do: list[str] = []
    in_wont = False
    clean_text = str(text or "").lstrip("\ufeff").replace("\r\n", "\n")
    for ln in clean_text.splitlines():
        hm = _H23_RE.match(ln)
        if hm:
            in_wont = _classify_now_heading(hm.group(2)) == "wont_do"
            continue
        cb = _CHECKBOX_ANY_RE.match(ln)
        if cb:
            body = cb.group(2).strip()
            if _is_placeholder_item(body) or body in _INITIAL_TEMPLATE_TASKS:
                continue
            if cb.group(1) == " ":
                unchecked.append(body)
            else:
                checked.append(body)
            continue
        if in_wont:
            s = ln.strip()
            if not s:
                continue
            bm = _BULLET_ANY_RE.match(ln)
            body = bm.group(1).strip() if bm else s
            if not _is_placeholder_item(body):
                wont_do.append(body)
    return unchecked, checked, wont_do


def _subtract_prior_items(prior_bodies: list[str], candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """一對一扣除上一版原本就已存在的 `[x]` 或『定了不做』項目，防止舊項頂替新刪掉的同名未勾選 `[ ]`。"""
    if not prior_bodies or not candidates:
        return candidates
    used = [False] * len(candidates)
    prior_pairs = [(_norm_task_text(x), _task_core_norm(x)) for x in prior_bodies if _norm_task_text(x)]
    matched_prior = [False] * len(prior_pairs)
    for i, (pf, _pc) in enumerate(prior_pairs):
        for j, (cf, _cc) in enumerate(candidates):
            if not used[j] and pf == cf:
                used[j] = True
                matched_prior[i] = True
                break
    for i, (_pf, pc) in enumerate(prior_pairs):
        if matched_prior[i] or not pc:
            continue
        for j, (_cf, cc) in enumerate(candidates):
            if not used[j] and cc and pc == cc:
                used[j] = True
                matched_prior[i] = True
                break
    return [item for j, item in enumerate(candidates) if not used[j]]


def check_dropped_unchecked(
    sdir: Path,
    rel: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[list[str], bool]:
    """檢查新版 NOW.md 是否遺失上一版 HEAD 中的未勾選 `- [ ]` 項目。
    回傳 `(dropped_items, used_archive)`：若條目保留於新版 [ ]/[x]、移入定了不做、或存在於同專案 archive/*.md 即一對一抵銷放行。"""
    fp = _safe_rel_in_sdir(sdir, rel)
    if fp is None:
        return [], False
    rc_old, old_txt, _ = _run_git(sdir, ["show", f"HEAD:{rel}"], extra_env=extra_env, strip_stdout=False)
    if rc_old != 0 or not old_txt:
        return [], False
    old_unchecked, old_checked, old_wont = _extract_now_item_pools(old_txt)
    if not old_unchecked:
        return [], False

    new_txt = ""
    if fp.is_file() and not _is_reparse_or_link(fp):
        with contextlib.suppress(OSError):
            new_txt = fp.read_bytes().decode("utf-8-sig", errors="replace")
    new_u, new_c, new_wont = _extract_now_item_pools(new_txt)

    rem_new_c = _subtract_prior_items(old_checked, [(_norm_task_text(x), _task_core_norm(x)) for x in new_c if _norm_task_text(x)])
    rem_new_wont = _subtract_prior_items(old_wont, [(_norm_task_text(x), _task_core_norm(x)) for x in new_wont if _norm_task_text(x)])
    new_pool = [
        *[(_norm_task_text(x), _task_core_norm(x)) for x in new_u if _norm_task_text(x)],
        *rem_new_c,
        *rem_new_wont,
    ]

    pending: list[tuple[str, str, str]] = []
    for old_body in old_unchecked:
        full_n = _norm_task_text(old_body)
        if full_n:
            pending.append((old_body, full_n, _task_core_norm(old_body)))

    pending, _ = _consume_task_matches(pending, new_pool)
    used_archive = False
    if pending:
        pid = rel.split("/", 1)[0]
        arch_pool = _collect_archive_checkbox_norms(sdir / pid)
        pending, used_archive = _consume_task_matches(pending, arch_pool)
    return [body for body, _f, _c in pending], used_archive


def _collect_dirty_status_paths(
    sdir: Path,
    *,
    rel_paths: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> set[str]:
    """收集狀態庫（或指定 `rel_paths` 範圍內）所有未提交／已暫存／已刪除／未追蹤檔案的標準化相對路徑（含 rename/copy 兩端）。"""
    args = ["status", "--porcelain=v1", "-z", "-uall"]
    if rel_paths:
        args.extend(["--", *rel_paths])
    rc, out, _ = _run_git(sdir, args, extra_env=extra_env, strip_stdout=False)
    dirty: set[str] = set()
    if rc != 0 or not out:
        return dirty
    tokens = out.split("\0")
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if len(tok) < 4:
            continue
        xy = tok[:2]
        raw_p = tok[3:]
        orig_p = ""
        if (xy[0] in ("R", "C") or xy[1] in ("R", "C")) and idx < len(tokens):
            orig_p = tokens[idx]
            idx += 1
        for p in (raw_p, orig_p):
            if p:
                norm_p = p.replace("\\", "/").strip("/")
                if norm_p:
                    dirty.add(norm_p)
    return dirty


def _paths_overlap(paths_a: set[str], paths_b: set[str]) -> list[str]:
    """檢查兩組相對路徑是否存在同名或檔案／目錄前綴碰撞（Windows 不區分大小寫）。"""
    if not paths_a or not paths_b:
        return []

    def _norm(p: str) -> str:
        s = p.replace("\\", "/").strip("/")
        return s.casefold() if os.name == "nt" else s

    b_norm = {_norm(p) for p in paths_b}
    b_prefixes: set[str] = set()
    for bn in b_norm:
        parts = bn.split("/")
        for k in range(1, len(parts)):
            b_prefixes.add("/".join(parts[:k]))

    overlaps: list[str] = []
    for pa in sorted(paths_a):
        an = _norm(pa)
        if an in b_norm or an in b_prefixes:
            overlaps.append(pa)
            continue
        parts = an.split("/")
        if any("/".join(parts[:k]) in b_norm for k in range(1, len(parts))):
            overlaps.append(pa)
    return overlaps


def _git_diff_z_paths(sdir: Path, rev_a: str, rev_b: str, *, diff_filter: str = "", extra_env: dict[str, str] | None = None) -> list[str]:
    args = ["diff", "-z", "--name-only", "--no-renames"]
    if diff_filter:
        args.append(f"--diff-filter={diff_filter}")
    args.extend([rev_a, rev_b])
    rc, out, _ = _run_git(sdir, args, extra_env=extra_env, strip_stdout=False)
    if rc != 0 or not out:
        return []
    return [p.replace("\\", "/").strip("/") for p in out.split("\0") if p.strip()]


def _short_temp_root() -> Path:
    """為臨時隔離 worktree 挑選較短路徑根目錄，避免 Windows 260 字元路徑限制。"""
    if os.name == "nt":
        for cand in (os.environ.get("RUNNER_TEMP"), os.environ.get("TEMP"), os.environ.get("SystemDrive", "C:") + "\\Windows\\Temp"):
            if cand and len(cand) <= 80 and Path(cand).is_dir():
                return Path(cand)
    return Path(tempfile.gettempdir())


def _untracked_disk_conflicts(
    sdir: Path,
    target_paths: set[str],
    *,
    extra_env: dict[str, str] | None = None,
) -> list[str]:
    """檢查遠端異動路徑中，是否在本機磁碟已有未受版本控制之既有檔案（含被 .gitignore / .git/info/exclude 忽略的草稿）。"""
    if not target_paths:
        return []
    rc, out, _ = _run_git(sdir, ["ls-files", "-z"], extra_env=extra_env, strip_stdout=False)
    if rc != 0:
        return sorted(target_paths)[:5]
    tracked_raw = [p.replace("\\", "/").strip("/") for p in out.split("\0") if p.strip()]
    tracked = {p.casefold() if os.name == "nt" else p for p in tracked_raw}
    hits: list[str] = []
    for p in sorted(target_paths):
        key = p.casefold() if os.name == "nt" else p
        if key in tracked:
            continue
        fp = sdir / p
        if fp.exists() or fp.is_symlink():
            hits.append(p)
            continue
        # 若任一父路徑在磁碟上已是非目錄檔案，也會發生寫入碰撞
        cur = sdir
        for part in p.split("/")[:-1]:
            cur = cur / part
            if cur.is_file() or cur.is_symlink():
                hits.append(p)
                break
    return hits


def _unsafe_target_paths(sdir: Path, target_paths: set[str]) -> list[str]:
    """檢查目標路徑集合中是否包含穿越狀態庫或經由 symlink／Windows NTFS junction 越界之路徑。"""
    return [p for p in sorted(target_paths) if _safe_rel_in_sdir(sdir, p) is None]


def _integrate_behind_isolated(
    sdir: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """在 `behind > 0` 時安全整合遠端 `@{u}`，絕不破壞他案已暫存（index）版本、未暫存修改、刪除、未追蹤或被忽略草稿，且絕不透過 junction 寫出狀態庫外：
    1. 若 index 已有未合併衝突立即中止；
    2. 先計算遠端變更路徑，檢查越界（junction/symlink）、磁碟未受控／被忽略草稿碰撞與本機髒檔重疊；
    3. 工作樹完全乾淨且無衝突時直接 `git rebase @{u}`；
    4. 有他案髒檔且不重疊時，於隔離臨時 worktree 完成 rebase，套用前再次重讀最新髒檔／未合併索引／越界／被忽略草稿，再原子推進分支並完整同步含 `T` 型別變更之檔案。"""
    rc_u, out_u, _ = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
    if rc_u != 0 or out_u.strip():
        return False, "已記錄本機歷史，但工作區存在未解決的合併衝突（unmerged index），未執行變基與推送"

    rc_mb, mb_sha, err_mb = _run_git(sdir, ["merge-base", "HEAD", "@{u}"], extra_env=extra_env)
    if rc_mb != 0 or not mb_sha.strip():
        return False, f"已記錄本機歷史，但無法計算遠端共同祖先（未推送）：{err_mb}"
    remote_paths = set(_git_diff_z_paths(sdir, mb_sha.strip(), "@{u}", extra_env=extra_env))

    unsafe_remote = _unsafe_target_paths(sdir, remote_paths)
    if unsafe_remote:
        preview = "、".join(unsafe_remote[:5])
        return (
            False,
            f"已記錄本機歷史，但遠端變更目標經過不安全或越界路徑（含符號連結／目錄接合點：{preview}），已安全中止變基且未推送",
        )

    ignored_conflicts = _untracked_disk_conflicts(sdir, remote_paths, extra_env=extra_env)
    if ignored_conflicts:
        preview = "、".join(ignored_conflicts[:5])
        return (
            False,
            f"已記錄本機歷史，但遠端新增檔案與本機既有未追蹤／被忽略檔案重疊（{preview}），已保留原檔並中止變基與推送",
        )

    dirty_paths = _collect_dirty_status_paths(sdir, extra_env=extra_env)
    if not dirty_paths:
        rc_rb, _, err_rb = _run_git(sdir, ["rebase", "@{u}"], timeout=20, extra_env=extra_env)
        if rc_rb != 0:
            if (sdir / ".git" / "rebase-merge").exists() or (sdir / ".git" / "rebase-apply").exists():
                _run_git(sdir, ["rebase", "--abort"], timeout=10, extra_env=extra_env)
            return False, f"已記錄本機歷史，但遠端同步衝突已自動中止 rebase（未推送）：{err_rb}"
        rc_u2, out_u2, _ = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
        if rc_u2 != 0 or out_u2.strip():
            return False, "已記錄本機歷史，但變基後仍存在未合併衝突，已中止推送"
        return True, ""

    overlaps = _paths_overlap(remote_paths, dirty_paths)
    if overlaps:
        preview = "、".join(overlaps[:5])
        return (
            False,
            f"已記錄本機歷史，但遠端變更與他案未提交／已暫存／未追蹤檔案重疊（{preview}），已安全中止變基且未推送（他案暫存與工作檔維持原樣）",
        )

    rc_h, old_head, err_h = _run_git(sdir, ["rev-parse", "HEAD"], extra_env=extra_env)
    rc_up, up_sha, err_up = _run_git(sdir, ["rev-parse", "@{u}"], extra_env=extra_env)
    rc_b, branch_ref, err_b = _run_git(sdir, ["symbolic-ref", "-q", "HEAD"], extra_env=extra_env)
    if rc_h != 0 or not old_head.strip() or rc_up != 0 or not up_sha.strip() or rc_b != 0 or not branch_ref.strip():
        return False, f"已記錄本機歷史，但目前非正常分支狀態無法隔離變基（未推送）：{err_h or err_up or err_b}"
    old_head = old_head.strip()
    up_sha = up_sha.strip()
    branch_ref = branch_ref.strip()

    tmp_root = Path(tempfile.mkdtemp(prefix="okrb-", dir=str(_short_temp_root())))
    tmp_wt = tmp_root / "wt"
    new_head = ""
    try:
        rc_wa, _, err_wa = _run_git(
            sdir, ["worktree", "add", "--detach", "--quiet", str(tmp_wt), old_head], timeout=20, extra_env=extra_env
        )
        if rc_wa != 0:
            return False, f"已記錄本機歷史，但建立隔離變基工作樹失敗（未推送，他案維持原樣）：{err_wa}"
        rc_rb, _, err_rb = _run_git(
            tmp_wt, ["rebase", up_sha], timeout=20, extra_env=extra_env, use_git_dir=False
        )
        if rc_rb != 0:
            _run_git(tmp_wt, ["rebase", "--abort"], timeout=10, extra_env=extra_env, use_git_dir=False)
            return False, f"已記錄本機歷史，但遠端同步衝突已自動中止變基（未推送，他案暫存與工作檔維持原樣）：{err_rb}"
        rc_nh, nh_out, err_nh = _run_git(
            tmp_wt, ["rev-parse", "HEAD"], extra_env=extra_env, use_git_dir=False
        )
        if rc_nh != 0 or not nh_out.strip():
            return False, f"已記錄本機歷史，但讀取隔離變基結果失敗（未推送）：{err_nh}"
        new_head = nh_out.strip()
    finally:
        _run_git(sdir, ["worktree", "remove", "--force", str(tmp_wt)], timeout=10, extra_env=extra_env)
        shutil.rmtree(tmp_root, ignore_errors=True)
        _run_git(sdir, ["worktree", "prune"], timeout=10, extra_env=extra_env)

    # 納入 T（檔案類型變更，如一般檔 <-> symlink）：先在 delete_files 拆舊型別，再於 upsert_files 重建新型別
    upsert_files = _git_diff_z_paths(sdir, old_head, new_head, diff_filter="ACMRT", extra_env=extra_env)
    delete_files = _git_diff_z_paths(sdir, old_head, new_head, diff_filter="DT", extra_env=extra_env)
    tree_changed = set(upsert_files) | set(delete_files)

    # 套用前重新讀取最新本機狀態（防隔離變基期間外部並發編輯、新增未合併索引、junction 越界或被忽略草稿遭覆寫）
    rc_uf, out_uf, _ = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
    if rc_uf != 0 or out_uf.strip():
        return False, "已記錄本機歷史，但變基期間出現未解決的合併衝突（unmerged index），已安全中止套用且未推送"
    unsafe_changed = _unsafe_target_paths(sdir, tree_changed)
    if unsafe_changed:
        preview = "、".join(unsafe_changed[:5])
        return (
            False,
            f"已記錄本機歷史，但變基目標經過不安全或越界路徑（含符號連結／目錄接合點：{preview}），已安全中止套用且未推送",
        )
    fresh_dirty = _collect_dirty_status_paths(sdir, extra_env=extra_env)
    overlaps2 = _paths_overlap(tree_changed, dirty_paths | fresh_dirty)
    if overlaps2:
        preview = "、".join(overlaps2[:5])
        return (
            False,
            f"已記錄本機歷史，但變基結果與他案未提交檔案（含變基期間新增修改）重疊（{preview}），已安全中止套用且未推送（他案暫存與工作檔維持原樣）",
        )
    ignored_conflicts2 = _untracked_disk_conflicts(sdir, set(upsert_files), extra_env=extra_env)
    if ignored_conflicts2:
        preview = "、".join(ignored_conflicts2[:5])
        return (
            False,
            f"已記錄本機歷史，但變基目標與本機既有未追蹤／被忽略檔案重疊（{preview}），已保留原檔並安全中止套用與推送",
        )

    rc_ur, _, err_ur = _run_git(sdir, ["update-ref", branch_ref, new_head, old_head], extra_env=extra_env)
    if rc_ur != 0:
        return False, f"已記錄本機歷史，但推進本機分支失敗（未推送）：{err_ur}"

    sync_err = ""
    # 先移除遠端已刪／改名舊路徑／型別變更舊檔，再寫出遠端新增／更新／新型別檔案（同時相容大小寫改名與 file↔dir 轉換），且一律啟用 --literal-pathspecs
    for i in range(0, len(delete_files), 50):
        batch = delete_files[i : i + 50]
        rc_rm, _, err_rm = _run_git(
            sdir,
            ["rm", "-f", "--ignore-unmatch", "--", *batch],
            timeout=20,
            extra_env=extra_env,
            literal_pathspecs=True,
        )
        if rc_rm != 0:
            sync_err = err_rm or "git rm 失敗"
            break
    if not sync_err:
        for i in range(0, len(upsert_files), 50):
            batch = upsert_files[i : i + 50]
            rc_co, _, err_co = _run_git(
                sdir,
                ["checkout", new_head, "--", *batch],
                timeout=20,
                extra_env=extra_env,
                literal_pathspecs=True,
            )
            if rc_co != 0:
                sync_err = err_co or "git checkout 失敗"
                break
    if not sync_err and tree_changed:
        changed_list = sorted(tree_changed)
        for i in range(0, len(changed_list), 50):
            batch = changed_list[i : i + 50]
            rc_chk, out_chk, _ = _run_git(
                sdir,
                ["diff", "--cached", "--name-only", "--", *batch],
                timeout=15,
                extra_env=extra_env,
                literal_pathspecs=True,
            )
            if rc_chk != 0 or out_chk.strip():
                sync_err = f"同步後索引與新 HEAD 仍不一致（{out_chk.strip()[:120]}）"
                break
    if sync_err:
        _run_git(sdir, ["update-ref", branch_ref, old_head, new_head], extra_env=extra_env)
        for i in range(0, len(delete_files), 50):
            batch = delete_files[i : i + 50]
            _run_git(sdir, ["checkout", old_head, "--", *batch], timeout=20, extra_env=extra_env, literal_pathspecs=True)
        return False, f"已記錄本機歷史，但同步遠端檔案至工作樹失敗已回滾分支（未推送）：{sync_err}"

    rc_u3, out_u3, _ = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
    if rc_u3 != 0 or out_u3.strip():
        return False, "已記錄本機歷史，但索引區仍有未合併衝突，已中止推送"
    return True, ""


def save_status(
    *,
    state: Path | None = None,
    message: str = "status: 更新狀態板",
    rel_paths: list[str] | None = None,
    push: bool = False,
    allow_oversize: bool = False,
    oversize_reason: str = "",
    allow_drop_unchecked: bool = False,
    drop_reason: str = "",
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    sdir = status_dir(base_state)
    if not (sdir / ".git").exists():
        init_res = init_status(base_state, extra_env=extra_env)
        if not init_res.get("initialized"):
            return {"ok": True, "committed": False, "pushed": False, "mode": "plain", "note": "已寫入本機檔案（環境無 git）"}

    with status_lock(base_state):
        info = detect_mode(sdir, extra_env=extra_env)
        if info["stale_lock"]:
            return {
                "ok": False,
                "committed": False,
                "pushed": False,
                "mode": info["mode"],
                "note": f"狀態板鎖定檔殘留（{sdir / '.git' / 'index.lock'}），請確認無 git 執行後移除該鎖檔",
            }
        # 任何暫存／提交前先確認整個 index 無未合併衝突且無進行中 rebase（防 git add 清掉衝突階段或破壞半成品狀態）
        if (sdir / ".git" / "rebase-merge").exists() or (sdir / ".git" / "rebase-apply").exists():
            return {
                "ok": False,
                "committed": False,
                "pushed": False,
                "mode": info["mode"],
                "warnings": [],
                "note": "狀態庫正處於未完成的 rebase 中，已拒絕暫存與提交（請先完成或執行 git rebase --abort）",
            }
        rc_unm_pre, out_unm_pre, err_unm_pre = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
        if rc_unm_pre != 0 or out_unm_pre.strip():
            return {
                "ok": False,
                "committed": False,
                "pushed": False,
                "mode": info["mode"],
                "warnings": [],
                "note": f"狀態庫存在未解決的合併衝突（unmerged index），已拒絕暫存與提交（請先解決衝突）：{err_unm_pre or out_unm_pre.splitlines()[0][:120]}",
            }
        # B5 硬閘：NOW.md 超過 6,144 B 預設拒絕 commit；PC-HIST-007 防丟守衛：禁止未歸檔直接刪除未勾選 - [ ] 條目
        warnings: list[str] = []
        oversize_hits: list[dict[str, Any]] = []
        dropped_hits: list[dict[str, Any]] = []
        if rel_paths:
            for raw_rp in rel_paths:
                rp_s = str(raw_rp or "").strip()
                rp_norm = rp_s.replace("\\", "/")
                if rp_norm.startswith("/") or (len(rp_norm) >= 2 and rp_norm[1] == ":") or ".." in rp_norm.split("/"):
                    return {
                        "ok": False,
                        "committed": False,
                        "pushed": False,
                        "mode": info["mode"],
                        "warnings": warnings,
                        "note": f"拒絕存取不安全或越界路徑（含上層目錄跳脫或絕對路徑）：{rp_s}",
                    }
                if rp_s in ("", ".") or any(ch in rp_s for ch in "*?["):
                    continue
                if _safe_rel_in_sdir(sdir, rp_s) is None:
                    return {
                        "ok": False,
                        "committed": False,
                        "pushed": False,
                        "mode": info["mode"],
                        "warnings": warnings,
                        "note": f"拒絕存取不安全或越界路徑（含符號連結／目錄接合點或跳出狀態庫）：{rp_s}",
                    }
        # 全面檢查本次暫存範圍內的所有異動檔案（不限 NOW.md），任一經由 symlink／NTFS junction 越界即拒存（防 glob / all 繞過）
        scoped_dirty = _collect_dirty_status_paths(sdir, rel_paths=rel_paths, extra_env=extra_env)
        unsafe_scoped = _unsafe_target_paths(sdir, scoped_dirty)
        if unsafe_scoped:
            return {
                "ok": False,
                "committed": False,
                "pushed": False,
                "mode": info["mode"],
                "warnings": warnings,
                "note": f"拒絕存取不安全或越界路徑（含符號連結／目錄接合點或跳出狀態庫）：{'、'.join(unsafe_scoped[:5])}",
            }
        cand_now_rels = _candidate_now_rels(sdir, rel_paths, extra_env)
        for rel in cand_now_rels:
            fp = _safe_rel_in_sdir(sdir, rel)
            if fp is None:
                return {
                    "ok": False,
                    "committed": False,
                    "pushed": False,
                    "mode": info["mode"],
                    "warnings": warnings,
                    "note": f"拒絕存取不安全或越界路徑（含符號連結／目錄接合點或跳出狀態庫）：{rel}",
                }
            if fp.is_file():
                insp = inspect_now_file(fp)
                if insp["long_lines"] > 0:
                    warnings.append(f"{rel} 有 {insp['long_lines']} 行超過 {NOW_MAX_LINE_CHARS} 字元")
                if insp["over"]:
                    oversize_hits.append({"rel": rel, **insp})
            dropped_items, used_arch = check_dropped_unchecked(sdir, rel, extra_env=extra_env)
            if dropped_items:
                dropped_hits.append({"rel": rel, "items": dropped_items})
            elif used_arch and rel_paths:
                pid = rel.split("/", 1)[0]
                rc_ua, out_ua, _ = _run_git(
                    sdir, ["status", "--porcelain=v1", "--untracked-files=all", "--", f"{pid}/archive"], extra_env=extra_env
                )
                if rc_ua == 0 and out_ua.strip() and not any(
                    os.path.normpath(str(rp)).replace("\\", "/").startswith(f"{pid}/archive")
                    or os.path.normpath(str(rp)).replace("\\", "/").strip("/") in (".", pid)
                    for rp in rel_paths
                ):
                    warnings.append(f"提醒：{pid}/archive/ 有未提交歸檔檔，建議一併納入 status.py save 保留歷史")
        if dropped_hits:
            eff_drop_reason = str(drop_reason or oversize_reason or "").strip()
            if not allow_drop_unchecked or not eff_drop_reason:
                details = [
                    f"{h['rel']} 遺失 {len(h['items'])} 項未勾選：" + "、".join(it[:60] for it in h["items"][:3])
                    for h in dropped_hits
                ]
                return {
                    "ok": False,
                    "committed": False,
                    "pushed": False,
                    "mode": info["mode"],
                    "dropped_unchecked": dropped_hits,
                    "warnings": warnings,
                    "note": "NOW.md 防丟守衛已拒絕 commit（上一版未勾選 `- [ ]` 未出現在新版或 archive/）："
                    + "；".join(details)
                    + "。請先執行 status.py now-archive --project <代號> 歸檔，或確認要捨棄時同時傳 --allow-drop-unchecked 與 --reason",
                }
            for h in dropped_hits:
                warnings.append(
                    f"已依 --allow-drop-unchecked 放行捨棄 {h['rel']} 之 {len(h['items'])} 項未勾選（理由：{eff_drop_reason}）"
                )
        if oversize_hits:
            if not allow_oversize or not str(oversize_reason or "").strip():
                details = []
                for h in oversize_hits:
                    top3 = "、".join(f"{n}({b} B)" for n, b in h["top_sections"])
                    details.append(f"{h['rel']}={h['bytes']} B > {NOW_MAX_BYTES} B［最大 3 段：{top3}］")
                return {
                    "ok": False,
                    "committed": False,
                    "pushed": False,
                    "mode": info["mode"],
                    "oversize": oversize_hits,
                    "warnings": warnings,
                    "note": "NOW.md 超過 6 KB 硬上限，已拒絕 commit：" + "；".join(details)
                    + "。請先執行 status.py now-archive --project <代號> 歸檔瘦身（或於例外時同時傳 --allow-oversize 與 --reason）",
                }
            # 記錄特批超標放行
            for h in oversize_hits:
                pid = h["rel"].split("/", 1)[0]
                audit_f = sdir / pid / "oversize-audit.jsonl"
                audit_row = {
                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "rel": h["rel"],
                    "bytes": h["bytes"],
                    "limit": NOW_MAX_BYTES,
                    "reason": str(oversize_reason).strip(),
                }
                with audit_f.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(audit_row, ensure_ascii=False) + "\n")
                warnings.append(f"已依 --allow-oversize 記錄超標放行：{h['rel']}（{h['bytes']} B）")

        add_args = ["add", "--", *rel_paths] if rel_paths else ["add", "-A"]
        rc_add, _, err_add = _run_git(sdir, add_args, extra_env=extra_env)
        if rc_add != 0:
            return {"ok": False, "committed": False, "pushed": False, "mode": info["mode"], "note": f"git add 失敗：{err_add}"}

        diff_args = ["diff", "--cached", "--quiet", "--", *(rel_paths or [])]
        rc_diff, _, _ = _run_git(sdir, diff_args, extra_env=extra_env)
        committed = False
        if rc_diff == 0:
            has_unpushed = False
            if push and info["mode"] == "remote":
                rc_up_chk, _, _ = _run_git(sdir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], extra_env=extra_env)
                if rc_up_chk == 0:
                    rc_cnt, out_cnt, _ = _run_git(sdir, ["rev-list", "--count", "@{u}..HEAD"], extra_env=extra_env)
                    try:
                        has_unpushed = (rc_cnt == 0 and int((out_cnt or "0").strip()) > 0)
                    except ValueError:
                        has_unpushed = False
                else:
                    rc_head, _, _ = _run_git(sdir, ["rev-parse", "--verify", "-q", "HEAD"], extra_env=extra_env)
                    has_unpushed = (rc_head == 0)
            if not has_unpushed:
                return {"ok": True, "committed": False, "pushed": False, "mode": info["mode"], "warnings": warnings, "note": "內容無變更，無須新增歷史紀錄"}
        else:
            commit_args = ["commit", "-m", message]
            if rel_paths:
                commit_args.extend(["--", *rel_paths])
            rc_c, _, err_c = _run_git(sdir, commit_args, extra_env=extra_env)
            if rc_c != 0:
                # 萬一舊有本機 repo 還沒設身分導致失敗，當僅為 local 模式時自動補上 repo 級預設身分重試一次
                if info["mode"] == "local" and ("identity unknown" in err_c.lower() or "please tell me who you are" in err_c.lower()):
                    _run_git(sdir, ["config", "--local", "user.name", "OmniKit"], extra_env=extra_env)
                    _run_git(sdir, ["config", "--local", "user.email", "omnikit@localhost.invalid"], extra_env=extra_env)
                    _run_git(sdir, ["config", "--local", "commit.gpgsign", "false"], extra_env=extra_env)
                    rc_c, _, err_c = _run_git(sdir, commit_args, extra_env=extra_env)
                if rc_c != 0:
                    return {
                        "ok": False,
                        "committed": False,
                        "pushed": False,
                        "mode": info["mode"],
                        "warnings": warnings,
                        "note": f"已寫入檔案，但建立本機歷史紀錄失敗：{err_c}",
                    }
            committed = True

        pushed = False
        push_failed = False
        note = "已儲存並記錄本機版本歷史" if committed else "無新變更，正在補推先前未同步的本機歷史"
        if push and info["mode"] == "remote":
            rc_up, _, _ = _run_git(sdir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], extra_env=extra_env)
            if rc_up != 0:
                rc_f, _, err_f = _run_git(sdir, ["fetch", "origin"], timeout=20, extra_env=extra_env)
                if rc_f != 0:
                    push_failed = True
                    note = f"已記錄本機歷史，但無法連線至遠端狀態庫（未推送）：{err_f}"
                else:
                    rc_rm, _, _ = _run_git(sdir, ["rev-parse", "--verify", "-q", "refs/remotes/origin/main"], extra_env=extra_env)
                    if rc_rm != 0:
                        rc_p0, _, err_p0 = _run_git(sdir, ["push", "-u", "origin", "main"], timeout=20, extra_env=extra_env)
                        if rc_p0 == 0:
                            pushed = True
                            note = "已儲存並首次同步推送至遠端狀態庫（已綁定 origin/main）"
                        else:
                            push_failed = True
                            note = f"已記錄本機歷史，但首次推送至遠端失敗：{err_p0}"
                    else:
                        _run_git(sdir, ["branch", "--set-upstream-to=origin/main", "main"], extra_env=extra_env)
                        rc_up = 0
                        if not committed:
                            rc_cnt2, out_cnt2, _ = _run_git(sdir, ["rev-list", "--count", "@{u}..HEAD"], extra_env=extra_env)
                            try:
                                if rc_cnt2 == 0 and int((out_cnt2 or "0").strip()) == 0:
                                    return {"ok": True, "committed": False, "pushed": False, "mode": info["mode"],
                                            "warnings": warnings, "note": "內容無變更，本機已與遠端同步（已補綁 origin/main）"}
                            except ValueError:
                                pass
            if rc_up == 0 and not pushed and not push_failed:
                rc_f2, _, err_f2 = _run_git(sdir, ["fetch"], timeout=20, extra_env=extra_env)
                if rc_f2 != 0:
                    push_failed = True
                    note = f"已記錄本機歷史，但無法連線至遠端狀態庫（未推送）：{err_f2}"
                else:
                    rc_lr, out_lr, _ = _run_git(
                        sdir, ["rev-list", "--left-right", "--count", "HEAD...@{u}"], extra_env=extra_env
                    )
                    ahead_n, behind_n = 1, 0
                    if rc_lr == 0 and out_lr:
                        parts_lr = out_lr.strip().split()
                        if len(parts_lr) == 2:
                            with contextlib.suppress(ValueError):
                                ahead_n, behind_n = int(parts_lr[0]), int(parts_lr[1])
                    if behind_n > 0:
                        ok_int, err_int = _integrate_behind_isolated(sdir, extra_env=extra_env)
                        if not ok_int:
                            push_failed = True
                            note = err_int
                    if not push_failed:
                        rc_unm, out_unm, _ = _run_git(sdir, ["ls-files", "-u"], extra_env=extra_env)
                        if rc_unm == 0 and out_unm.strip():
                            push_failed = True
                            note = "已記錄本機歷史，但索引區存在未解決的合併衝突，已中止推送"
                        elif ahead_n == 0 and behind_n == 0 and not committed:
                            note = "內容無變更，本機已與遠端同步"
                        else:
                            rc_p, _, err_p = _run_git(sdir, ["push"], timeout=20, extra_env=extra_env)
                            if rc_p == 0:
                                pushed = True
                                note = "已儲存並同步至遠端狀態庫" if committed else "已補推先前未同步的本機歷史至遠端狀態庫"
                            else:
                                push_failed = True
                                note = f"已記錄本機歷史，但遠端推送未完成：{err_p}"
        return {"ok": not push_failed, "committed": committed, "pushed": pushed, "mode": info["mode"], "warnings": warnings, "note": note}


def _split_now_sections(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    header: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for ln in text.replace("\r\n", "\n").splitlines():
        m = _H2_RE.match(ln)
        if m:
            sections.append((m.group(1).strip(), []))
        elif not sections:
            header.append(ln)
        else:
            sections[-1][1].append(ln)
    return header, sections


def _compact_lines(lines: list[str], *, limit_items: int, max_chars: int = 220) -> list[str]:
    out: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if len(s) > max_chars:
            s = s[: max_chars - 1].rstrip() + "…"
        out.append(s)
        if len(out) >= limit_items:
            break
    return out


def _classify_now_heading(title: str) -> str | None:
    """對齊 engine/cockpit/collector.py::_classify_section，確保歸檔前後 parse_now_md 四格完全保真。"""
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
    if any(k in t for k in ("定了不做", "不做")):
        return "wont_do"
    return None


def _is_placeholder_item(text: str) -> bool:
    cleaned = str(text or "").strip().strip("()（）").strip().lower()
    return cleaned in {"", "無", "暫無", "none", "n/a", "-"}


def archive_project_now(
    project_id: str,
    *,
    state: Path | None = None,
    dry_run: bool = False,
    max_bytes: int = NOW_MAX_BYTES,
) -> dict[str, Any]:
    """將 NOW.md 全文原樣歸檔至 archive/NOW-<YYYYMMDD>.md，產出 <= 6 KB 且保留四格與受管區之精簡熱板。"""
    base_state = state if state is not None else statedir.state_dir()
    pid = validate_project_id(project_id)
    sdir = status_dir(base_state)
    proj_dir = sdir / pid
    now_f = proj_dir / "NOW.md"
    lock_ctx = contextlib.nullcontext() if dry_run else status_lock(base_state)
    with lock_ctx:
        if not now_f.is_file():
            return {"ok": False, "error": f"找不到 {now_f}"}

        raw_bytes = retry(now_f.read_bytes)
        raw_text = raw_bytes.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
        day = datetime.now().astimezone().strftime("%Y%m%d")
        arch_dir = proj_dir / "archive"
        arch_f = arch_dir / f"NOW-{day}.md"
        seq = 2
        while arch_f.is_file():
            arch_f = arch_dir / f"NOW-{day}-{seq}.md"
            seq += 1
        arch_rel = f"archive/{arch_f.name}"

        # 依 collector.parse_now_md 完全相同的 ## / ### 分類規則收集各段落，防止跨子標題的 roadmap 步驟流失
        header: list[str] = []
        buckets: dict[str, list[str]] = {
            "roadmap": [],
            "conclusions": [],
            "critiques": [],
            "decisions": [],
            "next_actions": [],
            "active_lines": [],
            "wont_do": [],
        }
        cur_bucket: str | None = None
        seen_heading = False
        for ln in raw_text.splitlines():
            hm = _H23_RE.match(ln)
            if hm:
                seen_heading = True
                cur_bucket = _classify_now_heading(hm.group(2))
                continue
            if not seen_heading:
                header.append(ln)
            elif cur_bucket in buckets:
                buckets[cur_bucket].append(ln)

        # 保留開頭標題與 meta（更新時間、專案路徑、分支、主線對話），裁掉過長括號註記但不丟主線連結
        clean_header: list[str] = []
        for ln in header:
            s = ln.rstrip()
            if not s:
                continue
            if s.startswith("# ") or any(k in s for k in ("更新時間", "專案路徑", "本機路徑", "分支", "主線對話")):
                if "分支" in s and len(s) > 180:
                    s = re.split(r"[（(]", s, maxsplit=1)[0].strip()
                clean_header.append(s)

        # 完工路徑：原樣保留進度摘要句與「全部」會被 parse_now_md 算進 progress.steps 的項目（絕不截斷或砍條數）
        roadmap_lines: list[str] = []
        got_summary = False
        for ln in buckets["roadmap"]:
            s = ln.strip()
            if not s:
                continue
            if _CHECKBOX_ANY_RE.match(ln) or _BULLET_ANY_RE.match(ln):
                roadmap_lines.append(ln.rstrip())
            elif not got_summary and not s.startswith(("-", "*", "#")):
                roadmap_lines.append(s)
                got_summary = True
            elif any(k in s for k in ("上坡", "下坡", "⛰", "🛷")):
                roadmap_lines.append(s)

        # 不滿意待改：保留未勾選 [ ] 以及未加勾選框的手寫未結案項目；僅濾除已勾選 [x] 與「無」佔位句
        open_critiques: list[str] = []
        for ln in buckets["critiques"]:
            s = ln.strip()
            if not s:
                continue
            cb = _CHECKBOX_ANY_RE.match(ln)
            if cb:
                if cb.group(1) == " " and not _is_placeholder_item(cb.group(2)):
                    open_critiques.append(s)
                continue
            bm = _BULLET_ANY_RE.match(ln)
            body = bm.group(1) if bm else s
            if not _is_placeholder_item(body):
                open_critiques.append(s)

        def _non_placeholder_lines(raw_list: list[str], *, strip_both: bool = True) -> list[str]:
            out_lines: list[str] = []
            for ln in raw_list:
                s = ln.strip() if strip_both else ln.rstrip()
                if not s.strip():
                    continue
                bm = _BULLET_ANY_RE.match(ln)
                body = bm.group(1) if bm else s
                if not _is_placeholder_item(body):
                    out_lines.append(s)
            return out_lines

        decisions_wait = _non_placeholder_lines(buckets["decisions"], strip_both=False)
        next_raw = _non_placeholder_lines(buckets["next_actions"], strip_both=False)
        active_raw = _non_placeholder_lines(buckets["active_lines"], strip_both=True)
        wont_raw = _non_placeholder_lines(buckets["wont_do"], strip_both=True)

        # 目前結論：精準識別成對受管標記（含與文字同行情況），保留受管區前後手寫結論順序；單邊孤兒標記時剝除標記不吞手寫行
        concl_raw = "\n".join(buckets["conclusions"])
        managed_inner = "- （由 `mem.py render` 自動編譯現役定案）"
        if (
            concl_raw.count(MEM_DECISIONS_BEGIN) == 1
            and concl_raw.count(MEM_DECISIONS_END) == 1
            and concl_raw.index(MEM_DECISIONS_BEGIN) < concl_raw.index(MEM_DECISIONS_END)
        ):
            b_pos = concl_raw.index(MEM_DECISIONS_BEGIN)
            e_pos = concl_raw.index(MEM_DECISIONS_END)
            inner_txt = concl_raw[b_pos + len(MEM_DECISIONS_BEGIN) : e_pos].strip()
            if inner_txt:
                managed_inner = inner_txt
            before_src = concl_raw[:b_pos].splitlines()
            after_src = concl_raw[e_pos + len(MEM_DECISIONS_END) :].splitlines()
        else:
            if (
                raw_text.count(MEM_DECISIONS_BEGIN) == 1
                and raw_text.count(MEM_DECISIONS_END) == 1
                and raw_text.index(MEM_DECISIONS_BEGIN) < raw_text.index(MEM_DECISIONS_END)
            ):
                b_pos = raw_text.index(MEM_DECISIONS_BEGIN) + len(MEM_DECISIONS_BEGIN)
                e_pos = raw_text.index(MEM_DECISIONS_END)
                if raw_text[b_pos:e_pos].strip():
                    managed_inner = raw_text[b_pos:e_pos].strip()
            if concl_raw.count(MEM_DECISIONS_BEGIN) + concl_raw.count(MEM_DECISIONS_END) == 1:
                cleaned_concl = concl_raw.replace(MEM_DECISIONS_BEGIN, "").replace(MEM_DECISIONS_END, "")
                before_src = cleaned_concl.splitlines()
            else:
                before_src = buckets["conclusions"]
            after_src = []

        mc_before = _non_placeholder_lines(before_src, strip_both=True)
        mc_after = _non_placeholder_lines(after_src, strip_both=True)

        def _slice_compact(items: list[str], limit_n: int | None, max_c: int | None) -> str:
            if limit_n is None:
                return "\n".join(items)
            if limit_n > 0:
                return "\n".join(_compact_lines(items, limit_items=limit_n, max_chars=max_c or 220))
            return ""

        def _assemble(
            act_n: int | None,
            wd_n: int | None,
            mc_n: int | None,
            cr_n: int | None,
            max_c: int | None,
            *,
            compact_managed: bool = False,
            dec_n: int | None = None,
            nxt_n: int | None = None,
        ) -> str:
            act_body = _slice_compact(active_raw, act_n, max_c)
            wd_body = _slice_compact(wont_raw, wd_n, max_c)
            cr_body = _slice_compact(open_critiques, cr_n, max_c)
            dec_body = _slice_compact(decisions_wait, dec_n, max_c)
            nxt_body = _slice_compact(next_raw, nxt_n, max_c)

            if mc_n is None and max_c is None:
                mcb_body = "\n".join(mc_before)
                mca_body = "\n".join(mc_after)
            elif mc_n and mc_n > 0:
                b_take = min(len(mc_before), mc_n)
                a_take = max(0, mc_n - b_take)
                mcb_body = _slice_compact(mc_before, b_take, max_c)
                mca_body = _slice_compact(mc_after, a_take, max_c)
            else:
                mcb_body = ""
                mca_body = ""

            m_body = "- （由 `mem.py render` 自動編譯現役定案）" if compact_managed else managed_inner
            concl_blocks = [x for x in (mcb_body, f"{MEM_DECISIONS_BEGIN}\n{m_body}\n{MEM_DECISIONS_END}", mca_body) if x]
            act_fallback = f"- 詳見 [{arch_f.name}]({arch_rel})" if active_raw else "- 無"
            wd_fallback = f"- 詳見 [{arch_f.name}]({arch_rel})" if wont_raw else "- 無"
            cr_fallback = f"- 詳見 [{arch_f.name}]({arch_rel})" if open_critiques else "- 無"
            dec_fallback = f"- 詳見 [{arch_f.name}]({arch_rel})" if decisions_wait else "- 無"
            nxt_fallback = f"- 詳見 [{arch_f.name}]({arch_rel})" if next_raw else "- 無"
            parts = [
                "\n".join(clean_header),
                "\n## 完工路徑\n\n" + ("\n".join(roadmap_lines) if roadmap_lines else "- （無）"),
                "\n## 目前結論\n\n" + "\n".join(concl_blocks),
                "\n## 不滿意待改\n\n" + (cr_body or cr_fallback),
                "\n## 進行中的線\n\n" + (act_body or act_fallback),
                "\n## 等使用者決定的事\n\n" + (dec_body or dec_fallback),
                "\n## 定了不做\n\n" + (wd_body or wd_fallback),
                "\n## 下一步\n\n" + (nxt_body or nxt_fallback),
                f"\n## 封存\n\n- 完整歷史紀錄已歸檔至 [{arch_f.name}]({arch_rel})（歸檔前 {len(raw_bytes):,} bytes）\n",
            ]
            return "\n".join(parts).rstrip() + "\n"

        # 先嘗試不裁切任何項目（原檔未超標時零資訊流失、順序完全保真）
        rendered = _assemble(None, None, None, None, None)
        min_act = 1 if active_raw else 0
        min_mc = 1 if (mc_before or mc_after) else 0
        min_cr = 1 if open_critiques else 0
        min_dec = 1 if decisions_wait else 0
        min_nxt = 1 if next_raw else 0
        for act_n, wd_n, mc_n, cr_n, max_c, cm, dec_n, nxt_n in (
            (8, 8, 8, 8, 300, False, None, None),
            (5, 6, 5, 5, 220, False, None, None),
            (3, 6, 3, 3, 220, False, None, None),
            (3, 4, 3, 3, 160, False, None, None),
            (2, 2, 2, 2, 120, False, None, None),
            (1, 1, 1, 1, 90, False, None, None),
            (1, 0, 1, 1, 80, False, None, None),
            (1, 0, 1, 1, 80, True, None, None),
            (1, 0, 1, 1, 48, True, None, None),
            (1, 0, 1, 1, 48, True, max(min_dec, 2), max(min_nxt, 2)),
            (1, 0, 1, 1, 48, True, min_dec, min_nxt),
        ):
            if len(rendered.encode("utf-8")) <= max_bytes:
                break
            rendered = _assemble(
                max(min_act, act_n),
                wd_n,
                max(min_mc, mc_n),
                max(min_cr, cr_n),
                max_c,
                compact_managed=cm,
                dec_n=dec_n,
                nxt_n=nxt_n,
            )

        new_bytes = len(rendered.encode("utf-8"))
        within_limit = new_bytes <= max_bytes
        if not dry_run and within_limit:
            arch_dir.mkdir(parents=True, exist_ok=True)
            retry(arch_f.write_bytes, raw_bytes)
            _write_text_lf(now_f, rendered)
        return {
            "ok": within_limit,
            "project_id": pid,
            "dry_run": dry_run,
            "archive_path": str(arch_f),
            "archive_rel": arch_rel,
            "before_bytes": len(raw_bytes),
            "after_bytes": new_bytes,
            "limit": max_bytes,
            "note": (
                f"NOW.md 冷熱歸檔完成：{len(raw_bytes):,} B → {new_bytes:,} B（封存於 {arch_rel}）"
                if within_limit
                else f"NOW.md 保留全部進度步驟後仍超過上限（{new_bytes:,} B > {max_bytes:,} B），未覆寫原檔"
            ),
        }


def bind_remote(remote_url: str, *, state: Path | None = None, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    """將已初始化的本機 ~/.omnikit/status 無縫綁定至遠端私人儲存庫，並完成上游追蹤與首次推送（修 M-P1-3）。"""
    url = str(remote_url or "").strip()
    if not url:
        raise ValueError("請提供遠端 Git 儲存庫網址")
    base_state = state if state is not None else statedir.state_dir()
    init_status(base_state, extra_env=extra_env)
    sdir = status_dir(base_state)
    with status_lock(base_state):
        _run_git(sdir, ["branch", "-M", "main"], extra_env=extra_env)
        rc_get, _, _ = _run_git(sdir, ["remote", "get-url", "origin"], extra_env=extra_env)
        if rc_get == 0:
            rc, _, err = _run_git(sdir, ["remote", "set-url", "origin", url], extra_env=extra_env)
        else:
            rc, _, err = _run_git(sdir, ["remote", "add", "origin", url], extra_env=extra_env)
        if rc != 0:
            return {"ok": False, "error": err or "設定遠端 origin 失敗"}

        rc_f, _, err_f = _run_git(sdir, ["fetch", "origin"], timeout=25, extra_env=extra_env)
        if rc_f != 0:
            return {
                "ok": False,
                "mode": "remote",
                "remote": url,
                "pushed": False,
                "error": f"已寫入遠端網址，但無法連線 fetch（請確認儲存庫存在與權限）：{err_f}",
            }

        rc_rm, _, _ = _run_git(sdir, ["rev-parse", "--verify", "-q", "refs/remotes/origin/main"], extra_env=extra_env)
        if rc_rm != 0:
            rc_p, _, err_p = _run_git(sdir, ["push", "-u", "origin", "main"], timeout=25, extra_env=extra_env)
            if rc_p != 0:
                return {"ok": False, "mode": "remote", "remote": url, "pushed": False, "error": f"首次推送至空遠端失敗：{err_p}"}
            return {
                "ok": True,
                "mode": "remote",
                "remote": url,
                "pushed": True,
                "note": f"已綁定並將本機狀態歷史推送至遠端：{url}",
            }

        # 遠端已有 origin/main：先打本機備份 tag 防遺失，再安全整合並綁定 upstream
        bak_tag = f"backup-local-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        _run_git(sdir, ["tag", "-f", bak_tag, "HEAD"], extra_env=extra_env)
        rc_anc, _, _ = _run_git(sdir, ["merge-base", "--is-ancestor", "refs/remotes/origin/main", "HEAD"], extra_env=extra_env)
        if rc_anc != 0:
            rc_m, _, err_m = _run_git(
                sdir,
                ["merge", "--no-edit", "--allow-unrelated-histories", "refs/remotes/origin/main"],
                timeout=20,
                extra_env=extra_env,
            )
            if rc_m != 0:
                _run_git(sdir, ["merge", "--abort"], timeout=10, extra_env=extra_env)
                return {
                    "ok": False,
                    "mode": "remote",
                    "remote": url,
                    "pushed": False,
                    "backup_tag": bak_tag,
                    "error": f"本機與遠端狀態庫有同名檔案衝突（已中止合併並建立本機備份標籤 {bak_tag}）：{err_m}",
                }
        rc_p2, _, err_p2 = _run_git(sdir, ["push", "-u", "origin", "main"], timeout=25, extra_env=extra_env)
        if rc_p2 != 0:
            return {
                "ok": False,
                "mode": "remote",
                "remote": url,
                "pushed": False,
                "backup_tag": bak_tag,
                "error": f"已完成本機整合（備份標籤 {bak_tag}），但推送遠端失敗：{err_p2}",
            }
        return {
            "ok": True,
            "mode": "remote",
            "remote": url,
            "pushed": True,
            "backup_tag": bak_tag,
            "note": f"已綁定並與遠端狀態庫完成同步推送：{url}",
        }


def project_history(
    project_id: str,
    *,
    state: Path | None = None,
    limit: int = 12,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    pid = validate_project_id(project_id)
    sdir = status_dir(base_state)
    if not (sdir / ".git").exists():
        return {"ok": True, "project_id": pid, "entries": []}
    n = max(1, min(50, int(limit)))
    rc, out, _ = _run_git(
        sdir,
        ["log", f"-n{n}", "--format=%h%x1f%cI%x1f%s", "--", f"{pid}/NOW.md"],
        extra_env=extra_env,
    )
    entries = []
    if rc == 0 and out:
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 3:
                entries.append({"rev": parts[0].strip(), "at": parts[1].strip(), "summary": parts[2].strip()})
    return {"ok": True, "project_id": pid, "entries": entries}


def restore_project_now(
    project_id: str,
    rev: str,
    *,
    state: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_state = state if state is not None else statedir.state_dir()
    pid = validate_project_id(project_id)
    clean_rev = str(rev or "").strip()
    if not SAFE_REV.match(clean_rev):
        raise ValueError("不合法的版本代號")
    sdir = status_dir(base_state)
    if not (sdir / ".git").exists():
        raise FileNotFoundError("此狀態板尚未建立版本紀錄")
    rel = f"{pid}/NOW.md"
    with status_lock(base_state):
        rc, content, err = _run_git(sdir, ["show", f"{clean_rev}:{rel}"], extra_env=extra_env, strip_stdout=False)
        if rc != 0:
            raise ValueError(f"找不到指定版本的狀態板內容：{err}")
        base_resolved = sdir.resolve()
        target = (sdir / pid / "NOW.md").resolve()
        if base_resolved not in target.parents:
            raise ValueError("不合法的狀態板路徑")
        had_prev = target.is_file()
        prev_bytes = retry(target.read_bytes) if had_prev else b""
        rc_ls, ls_out, _ = _run_git(sdir, ["ls-files", "-s", "--", rel], extra_env=extra_env)
        prev_idx_meta: tuple[str, str] | None = None
        if rc_ls == 0 and ls_out:
            first_ln = ls_out.splitlines()[0]
            meta_cols = first_ln.split("\t", 1)[0].split()
            if len(meta_cols) >= 2:
                prev_idx_meta = (meta_cols[0], meta_cols[1])

        _write_text_lf(target, content + ("\n" if content and not content.endswith("\n") else ""))
        save_res = save_status(
            state=base_state,
            message=f"status({pid}): 還原至版本 {clean_rev[:7]}",
            rel_paths=[rel],
            allow_drop_unchecked=True,
            drop_reason=f"restore 還原至版本 {clean_rev[:7]}",
            extra_env=extra_env,
        )
        if not save_res.get("ok"):
            if had_prev:
                retry(target.write_bytes, prev_bytes)
            else:
                target.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    if target.parent != base_resolved and not any(target.parent.iterdir()):
                        target.parent.rmdir()
            if prev_idx_meta is not None:
                mode_s, sha_s = prev_idx_meta
                _run_git(sdir, ["update-index", "--cacheinfo", f"{mode_s},{sha_s},{rel}"], extra_env=extra_env)
            else:
                _run_git(sdir, ["rm", "--cached", "-q", "-f", "--", rel], extra_env=extra_env)
            return {
                "ok": False,
                "project_id": pid,
                "restored_from": clean_rev,
                "error": save_res.get("note") or save_res.get("error") or "還原狀態板失敗",
                "save": save_res,
            }
        return {"ok": True, "project_id": pid, "restored_from": clean_rev, "save": save_res}


def selftest() -> int:
    fails: list[str] = []

    def check(label: str, cond: bool, detail: str = "") -> None:
        print(f"{'通過' if cond else '失敗'}：{label}" + (f"（{detail}）" if detail else ""))
        if not cond:
            fails.append(label)

    with tempfile.TemporaryDirectory(prefix="ok-st-") as tmp:
        root = Path(tmp)
        empty_global = root / "empty.gitconfig"
        empty_global.write_text("[commit]\n\tgpgsign = true\n", encoding="utf-8")
        isolated_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(empty_global),
            "EMAIL": "",
        }
        for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            isolated_env.pop(k, None)

        # 1. 上層目錄本身是 git repo 時，init/save 絕不污染上層 repo，且無全域 git 身分＋全域開 gpgsign 仍 100% 成功
        outer = root / "outer_home"
        outer.mkdir()
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "--template=", "--quiet", "."], cwd=str(outer), check=True)
        state = outer / ".omnikit"

        r_init = init_status(state, extra_env=isolated_env)
        check("無全域 git 身分＋全域 gpgsign=true 下 init -b main 成功",
              r_init["ok"] is True and r_init["mode"] == "local" and (state / "status" / ".git").is_dir(),
              str(r_init))
        _, br, _ = _run_git(state / "status", ["branch", "--show-current"], extra_env=isolated_env)
        check("預設分支固定為 main（避免日後綁 GitHub 時 master/main 分裂）", br == "main", br)

        r_path = project_now_path("DemoApp", state=state, project_path=r"C:\dev\DemoApp", ensure=True, extra_env=isolated_env)
        now_f = Path(r_path["path"])
        check("path --ensure 自動建立初始 NOW.md 並寫入首筆歷史", r_path["created"] is True and now_f.is_file())

        _write_text_lf(now_f, now_f.read_text("utf-8") + "\n- 新增結論測試\n")
        r_save = save_status(state=state, message="status(DemoApp): 第二版", rel_paths=["DemoApp/NOW.md"], extra_env=isolated_env)
        check("無全域身分下 save 成功 commit", r_save["ok"] is True and r_save["committed"] is True, str(r_save))

        r_sync = sync_status(state, extra_env=isolated_env)
        check("本機模式 sync 直接成功、不跑 git pull 報錯", r_sync["ok"] is True and r_sync["synced"] is True and r_sync["mode"] == "local")

        hist = project_history("DemoApp", state=state, extra_env=isolated_env)
        check("history 可讀出 2 筆本機歷史紀錄", len(hist["entries"]) == 2, str(hist["entries"]))

        first_rev = hist["entries"][-1]["rev"]
        r_rest = restore_project_now("DemoApp", first_rev, state=state, extra_env=isolated_env)
        check("restore 一鍵還原回舊版內容並留存新紀錄",
              r_rest["ok"] is True and "新增結論測試" not in now_f.read_text("utf-8"))

        # 確認既有遠端狀態庫不會被改動設定
        rem_state = root / "remote_state"
        rem_sdir = rem_state / "status"
        rem_sdir.mkdir(parents=True)
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "--template=", "--quiet", "."], cwd=str(rem_sdir), check=True)
        subprocess.run(["git", "--git-dir=.git", "--work-tree=.", "config", "--local", "user.email", "me@private.example"], cwd=str(rem_sdir), check=True)
        subprocess.run(["git", "--git-dir=.git", "--work-tree=.", "remote", "add", "origin", "https://example.com/me/status.git"], cwd=str(rem_sdir), check=True)
        r_rem = init_status(rem_state, extra_env=isolated_env)
        _, kept_email, _ = _run_git(rem_sdir, ["config", "--local", "--get", "user.email"], extra_env=isolated_env)
        check("既有遠端狀態庫識別為 remote 且完全保留使用者原 git 設定",
              r_rem["mode"] == "remote" and r_rem["created"] is False and kept_email == "me@private.example")

        # 路徑穿越與隱藏目錄防禦（修 Fable P2-8：禁止 .git 當代號）
        blocked = False
        try:
            project_now_path("../evil", state=state)
        except ValueError:
            blocked = True
        dot_blocked = False
        try:
            project_now_path(".git", state=state)
        except ValueError:
            dot_blocked = True
        check("拒絕路徑穿越與 .git 句點開頭專案代號", blocked and dot_blocked)

        # 遠端綁定、上游追蹤與推送完整測試（修 M-P1-3 / Fable P1-5 & Opus P1-2；相容 Windows >260 UTF-8 bytes 中文長路徑）
        bare_remote = root / "rb.git"
        bare_remote.mkdir(parents=True)
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "--bare", "--template=", "-b", "main", "--quiet", "."], cwd=str(bare_remote), check=True)
        subprocess.run(["git", "--git-dir=.", "config", "core.longpaths", "true"], cwd=str(bare_remote), check=True)
        rel_bare = os.path.relpath(bare_remote, status_dir(state))
        r_bind = bind_remote(rel_bare, state=state, extra_env=isolated_env)
        r_sync_rem = sync_status(state, extra_env=isolated_env)
        _write_text_lf(now_f, now_f.read_text("utf-8") + "\n- 綁定遠端後新增紀錄\n")
        r_push = save_status(state=state, message="status(DemoApp): 推送遠端", rel_paths=["DemoApp/NOW.md"], push=True, extra_env=isolated_env)
        rem_cnt = subprocess.run(
            ["git", "--git-dir=.", "rev-list", "--count", "main"],
            cwd=str(bare_remote),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        check(
            "bind-remote 空遠端自動設 upstream 並首次推送，後續 sync 與 save --push 真實寫入遠端",
            r_bind["ok"] is True
            and r_bind.get("pushed") is True
            and r_sync_rem["ok"] is True
            and r_push["ok"] is True
            and r_push["pushed"] is True
            and int(rem_cnt) >= 4,
            f"remote_commits={rem_cnt}",
        )

        # B5：NOW.md > 6,144 B 硬閘拒存；--allow-oversize 必配 --reason 才放行；now-archive 壓回 <= 6 KB
        big_body = now_f.read_text("utf-8") + "\n## 進行中的線\n" + ("\n".join(f"- 紀錄 {i}：" + "甲" * 120 for i in range(40))) + "\n"
        _write_text_lf(now_f, big_body)
        r_block = save_status(state=state, message="status(DemoApp): 超標測試", rel_paths=["DemoApp/NOW.md"], extra_env=isolated_env)
        r_no_reason = save_status(state=state, message="status(DemoApp): 缺理由", rel_paths=["DemoApp/NOW.md"],
                                  allow_oversize=True, oversize_reason="", extra_env=isolated_env)
        r_allow = save_status(state=state, message="status(DemoApp): 特批放行", rel_paths=["DemoApp/NOW.md"],
                              allow_oversize=True, oversize_reason="測試例外留痕", extra_env=isolated_env)
        audit_f = status_dir(state) / "DemoApp" / "oversize-audit.jsonl"
        r_arch = archive_project_now("DemoApp", state=state)
        check(
            "NOW.md > 6 KB 預設拒存、缺理由拒存、--allow-oversize+--reason 放行留痕、now-archive 壓回 <= 6 KB",
            r_block["ok"] is False and r_block["committed"] is False
            and r_no_reason["ok"] is False
            and r_allow["ok"] is True and r_allow["committed"] is True and audit_f.is_file()
            and r_arch["ok"] is True and r_arch["after_bytes"] <= NOW_MAX_BYTES and Path(r_arch["archive_path"]).is_file(),
            f"block={r_block['ok']} arch={r_arch.get('after_bytes')}",
        )

    print(f"\n{'status.py selftest：全部通過' if not fails else f'status.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 本機優先狀態板管理工具")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="初始化本機狀態板目錄與版本紀錄")
    p_init.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync", help="同步狀態板（本機模式免遠端直接就緒；遠端模式安全快轉）")
    p_sync.add_argument("--json", action="store_true")

    p_path = sub.add_parser("path", help="取得指定專案的 NOW.md 路徑（可選 --ensure 自動建立）")
    p_path.add_argument("project_id")
    p_path.add_argument("--project-path", default="")
    p_path.add_argument("--ensure", action="store_true")
    p_path.add_argument("--json", action="store_true")

    p_save = sub.add_parser("save", help="儲存狀態板變更至本機歷史（選配 --push 推送遠端）")
    p_save.add_argument("-m", "--message", default="status: 更新狀態板")
    p_save.add_argument("--path", dest="paths", action="append", default=None)
    p_save.add_argument("--push", action="store_true")
    p_save.add_argument("--allow-oversize", action="store_true", help="例外放行超過 6 KB 之 NOW.md（須配 --reason）")
    p_save.add_argument("--allow-drop-unchecked", action="store_true", help="例外放行移除未歸檔之未勾選 `- [ ]` 項目（須配 --reason）")
    p_save.add_argument("--reason", default="", help="搭配 --allow-oversize 或 --allow-drop-unchecked 使用之放行理由")
    p_save.add_argument("--json", action="store_true")

    p_arch = sub.add_parser("now-archive", help="將過長 NOW.md 原樣歸檔至 archive/ 並產出 <= 6 KB 熱板")
    p_arch.add_argument("--project", required=True)
    p_arch.add_argument("--dry-run", action="store_true")
    p_arch.add_argument("--json", action="store_true")

    p_hist = sub.add_parser("history", help="列出專案狀態板本機歷史版本")
    p_hist.add_argument("project_id")
    p_hist.add_argument("--limit", type=int, default=12)
    p_hist.add_argument("--json", action="store_true")

    p_rest = sub.add_parser("restore", help="還原專案狀態板至指定歷史版本")
    p_rest.add_argument("project_id")
    p_rest.add_argument("--rev", required=True)
    p_rest.add_argument("--json", action="store_true")

    p_rem = sub.add_parser("bind-remote", help="將既有本機狀態板綁定至遠端私人 Git 儲存庫")
    p_rem.add_argument("url")
    p_rem.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    st = args.state_dir
    if args.cmd == "init":
        res = init_status(st)
    elif args.cmd == "sync":
        res = sync_status(st)
    elif args.cmd == "path":
        res = project_now_path(args.project_id, state=st, project_path=args.project_path, ensure=args.ensure)
        if not args.json:
            print(res["path"])
            return 0
    elif args.cmd == "save":
        res = save_status(
            state=st,
            message=args.message,
            rel_paths=args.paths,
            push=args.push,
            allow_oversize=args.allow_oversize,
            oversize_reason=args.reason,
            allow_drop_unchecked=args.allow_drop_unchecked,
            drop_reason=args.reason,
        )
    elif args.cmd == "now-archive":
        res = archive_project_now(args.project, state=st, dry_run=args.dry_run)
    elif args.cmd == "history":
        res = project_history(args.project_id, state=st, limit=args.limit)
    elif args.cmd == "restore":
        res = restore_project_now(args.project_id, args.rev, state=st)
    elif args.cmd == "bind-remote":
        res = bind_remote(args.url, state=st)
    else:
        parser.print_help()
        return 2

    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False))
    else:
        print("\n".join(text_result_lines(res)))
    return 0 if res.get("ok", True) else 1


def text_result_lines(res: dict[str, Any]) -> list[str]:
    """非 --json 模式要印的行：主訊息之後，save 的 warnings（單行超過 500 字元、超標特批放行）逐行印出，不再只放在 JSON 裡。"""
    msg = res.get("note") or res.get("message") or res.get("reason") or res.get("error") or json.dumps(res, ensure_ascii=False)
    return [str(msg)] + [f"警告：{w}" for w in res.get("warnings") or []]


if __name__ == "__main__":
    sys.exit(main())
