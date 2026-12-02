# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 盲審 0-byte 硬防線閘門（G1–G7 依序判定，單一純函式）。

嚴格遵守 Wave 2 B2 鎖定契約 §3：
- G1：OMNIKIT_MEM / OMNIKIT_WARROOM_HOOK 為關閉值，或 OMNIKIT_BLIND / OMNIKIT_EVAL_ISOLATED 有設值 → off；
- G2：payload 含 agent_id / agent_type / compact / 子代理旗標，或缺 cwd → off；
- G3：同時檢查「原始 cwd」與「realpath(cwd)」，任一落於 ~/.t3/scratch、~/.omnikit/harness 或系統暫存根目錄 → off
      （防 scratch 底下 git worktree 或指向專案的 junction 繞過）；
- G4：realpath(cwd) 落於已登記專案根目錄底下（最長前綴）→ 放行該專案；
- G5：否則必須位於 ~/.t3/worktrees/<Project>/<name>/ 且 .git 為檔案（純讀檔對回主 repo）→ 放行該專案；
- G6：僅對 G5 的 worktree <name> 片段切詞（[-_./]），含 blind|eval|sandbox|review|verdict|scratch → off
      （絕不檢查專案根目錄以下路徑，如 engine/skills/omnikit-eval 照常放行）；
- G7：回傳該專案所屬 domain（預設 personal，或依專案登記／NOW.md 領域設定），跨 domain 嚴格隔離。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

OFF_VALUES = frozenset({"0", "off", "false", "no"})
BLIND_TOKENS = frozenset({"blind", "eval", "sandbox", "review", "verdict", "scratch"})
_TOKEN_SPLIT_RE = re.compile(r"[-_./\\]+")
_PATH_LINE_RE = re.compile(r"^\s*[-*]\s*(?:專案路徑|本機路徑|路徑|workspace|path)\s*[:：]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_DOMAIN_LINE_RE = re.compile(r"^\s*[-*]\s*(?:領域|domain)\s*[:：]\s*([A-Za-z0-9_/-]+)", re.IGNORECASE | re.MULTILINE)


def _norm_raw(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _norm_real(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(str(p))))


def _inside(child: str, parent: str) -> bool:
    base = parent.rstrip("\\/")
    return child == base or child.startswith(base + os.sep)


def _temp_roots(env: dict[str, str]) -> list[str]:
    raw: list[str] = []
    for k in ("TMPDIR", "TEMP", "TMP"):
        v = str(env.get(k) or "").strip()
        if v:
            raw.append(v)
    if os.name == "nt":
        sys_root = str(env.get("SystemRoot") or env.get("WINDIR") or r"C:\Windows").strip()
        if sys_root:
            raw.append(os.path.join(sys_root, "Temp"))
        local_app = str(env.get("LOCALAPPDATA") or "").strip()
        if local_app:
            raw.append(os.path.join(local_app, "Temp"))
    else:
        raw.extend(("/tmp", "/var/tmp"))
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        for norm in (_norm_raw(p), _norm_real(p)):
            if norm and norm not in seen:
                seen.add(norm)
                out.append(norm)
    return out


def infer_domain(project_id: str, project_path: str = "", explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip().lower()
    raw_rules = str(os.environ.get("OMNIKIT_DOMAIN_RULES") or "").strip()
    if raw_rules:
        joined = f"{project_id} {project_path}".lower()
        for pair in raw_rules.split(","):
            if "=" not in pair:
                continue
            needle, dom = pair.split("=", 1)
            if needle.strip().lower() and needle.strip().lower() in joined and dom.strip():
                return dom.strip().lower()
    return "personal"


def registered_projects(state_dir: Path) -> list[dict[str, str]]:
    """從 cockpit/config.json 與 status/*/NOW.md 讀取已登記專案（不開 git 子行程）。"""
    by_id: dict[str, dict[str, str]] = {}
    cfg = state_dir / "cockpit" / "config.json"
    if cfg.is_file():
        try:
            doc = json.loads(cfg.read_text(encoding="utf-8-sig"))
            for p in (doc.get("projects") or []) if isinstance(doc, dict) else []:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "").strip()
                raw_path = str(p.get("path") or "").strip()
                if pid and raw_path:
                    by_id[pid.casefold()] = {
                        "project_id": pid,
                        "root": raw_path,
                        "domain": infer_domain(pid, raw_path, str(p.get("domain") or "")),
                    }
        except (OSError, ValueError):
            pass

    sdir = state_dir / "status"
    if sdir.is_dir():
        for entry in sorted(sdir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            now_f = entry / "NOW.md"
            if not now_f.is_file():
                continue
            try:
                head = now_f.read_text(encoding="utf-8-sig", errors="replace")[:2048]
            except OSError:
                continue
            m = _PATH_LINE_RE.search(head)
            if not m:
                continue
            raw_val = re.split(r"\s*[（(｜|]\s*", m.group(1).strip(), maxsplit=1)[0].strip("`\"' ")
            if not raw_val or raw_val.startswith("（"):
                continue
            dm = _DOMAIN_LINE_RE.search(head)
            dom = dm.group(1) if dm else ""
            key = entry.name.casefold()
            if key not in by_id:
                by_id[key] = {
                    "project_id": entry.name,
                    "root": raw_val,
                    "domain": infer_domain(entry.name, raw_val, dom),
                }
            elif dom:
                by_id[key]["domain"] = infer_domain(entry.name, raw_val, dom)
    return list(by_id.values())


def _resolve_worktree_main_repo(cwd_path: Path) -> str | None:
    """純讀檔解析 linked git worktree 的主 repo 路徑（絕不開 git 子行程）。"""
    cur = cwd_path
    for _ in range(25):
        dot_git = cur / ".git"
        if dot_git.is_file():
            try:
                txt = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            if not txt.lower().startswith("gitdir:"):
                return None
            raw_gd = txt.split(":", 1)[1].strip()
            gd = Path(raw_gd)
            if not gd.is_absolute():
                gd = (cur / gd).resolve()
            commondir_f = gd / "commondir"
            if not commondir_f.is_file():
                return None
            try:
                raw_cd = commondir_f.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            cd = Path(raw_cd)
            if not cd.is_absolute():
                cd = (gd / cd).resolve()
            if cd.name.lower() == ".git":
                return _norm_real(cd.parent)
            return _norm_real(cd)
        if dot_git.is_dir():
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _match_registered(norm_target: str, projects: list[dict[str, str]]) -> dict[str, str] | None:
    best: dict[str, str] | None = None
    best_len = -1
    for p in projects:
        try:
            root_norm = _norm_real(p["root"])
        except OSError:
            continue
        if _inside(norm_target, root_norm) and len(root_norm) > best_len:
            best = p
            best_len = len(root_norm)
    return best


def should_inject(
    payload: dict[str, Any] | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    projects: list[dict[str, str]] | None = None,
) -> tuple[bool, str, dict[str, str] | None]:
    """依序檢查 G1–G7，回傳 (allowed, reason, project_info)。"""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))

    # G1：環境變數熔斷
    if str(e.get("OMNIKIT_MEM") or "").strip().lower() in OFF_VALUES:
        return False, "G1:OMNIKIT_MEM_off", None
    if str(e.get("OMNIKIT_WARROOM_HOOK") or "").strip().lower() in OFF_VALUES:
        return False, "G1:OMNIKIT_WARROOM_HOOK_off", None
    if str(e.get("OMNIKIT_BLIND") or "").strip():
        return False, "G1:OMNIKIT_BLIND_set", None
    if str(e.get("OMNIKIT_EVAL_ISOLATED") or "").strip():
        return False, "G1:OMNIKIT_EVAL_ISOLATED_set", None

    # G2：子代理、compact 或缺 cwd
    p = payload if isinstance(payload, dict) else {}
    if p.get("agent_id") or p.get("agent_type") or p.get("subagent") or p.get("isSubagent"):
        return False, "G2:subagent", None
    if str(p.get("source") or "").strip().lower() == "compact":
        return False, "G2:compact", None
    ws = p.get("workspacePaths") if isinstance(p.get("workspacePaths"), list) else []
    raw_cwd = str(p.get("cwd") or (ws[0] if ws else "") or "").strip()
    if not raw_cwd:
        return False, "G2:missing_cwd", None

    # G3：原始 cwd 與 realpath(cwd) 雙重比對隔離根目錄（先於 worktree 與專案比對）
    try:
        c_raw = _norm_raw(raw_cwd)
        c_real = _norm_real(raw_cwd)
    except OSError:
        return False, "G3:cwd_unresolvable", None

    iso_roots = [
        *(_norm_raw(h / ".t3" / "scratch"), _norm_real(h / ".t3" / "scratch")),
        *(_norm_raw(sdir / "harness"), _norm_real(sdir / "harness")),
        *_temp_roots(e),
    ]
    for root in iso_roots:
        if _inside(c_raw, root) or _inside(c_real, root):
            return False, "G3:isolated_root", None
    if c_real in (_norm_raw(h), _norm_real(h)):
        return False, "G3:home_root", None

    reg = projects if projects is not None else registered_projects(sdir)

    # G4：已登記專案根目錄內（最長前綴）
    hit = _match_registered(c_real, reg)
    if hit is not None:
        return True, "G4:registered_project", hit

    # G5：僅允許 ~/.t3/worktrees/<Project>/<name>/ 底下之 linked worktree 對回已登記主 repo
    wt_bases = (_norm_raw(h / ".t3" / "worktrees"), _norm_real(h / ".t3" / "worktrees"))
    wt_rel: str | None = None
    for base in wt_bases:
        prefix = base.rstrip("\\/") + os.sep
        if c_raw.startswith(prefix):
            wt_rel = c_raw[len(prefix):]
            break
        if c_real.startswith(prefix):
            wt_rel = c_real[len(prefix):]
            break
    if not wt_rel:
        return False, "G5:outside_whitelisted_worktrees", None

    parts = [seg for seg in wt_rel.split(os.sep) if seg]
    if len(parts) < 2:
        return False, "G5:incomplete_worktree_path", None
    wt_name = parts[1]

    # G6：僅檢查 worktree <name> 片段（絕不檢查專案內部子路徑）
    tokens = {tok for tok in _TOKEN_SPLIT_RE.split(wt_name.lower()) if tok}
    if tokens & BLIND_TOKENS:
        return False, f"G6:blind_worktree_token:{wt_name}", None

    main_repo = _resolve_worktree_main_repo(Path(raw_cwd))
    if not main_repo:
        return False, "G5:not_linked_worktree", None
    main_hit = _match_registered(main_repo, reg)
    if main_hit is None:
        return False, "G5:main_repo_unregistered", None

    # G7：已通過全部隔離防線，帶回專案與 domain
    return True, "G5:whitelisted_worktree", main_hit
