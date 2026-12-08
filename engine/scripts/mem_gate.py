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
- G4：realpath(cwd) 落於已登記專案根目錄底下（最長前綴）→ 放行該專案；但 cwd 與該根目錄之間隔著另一個 git 專案
      （最近的 .git 不是這個專案自己的 linked worktree）時不算，回 G5:nested_repo_unregistered；
- G5：否則必須位於 ~/.t3/worktrees/<Project>/<name>/ 且 .git 為檔案（純讀檔對回主 repo）→ 放行該專案；
- G6：僅對 worktree <name> 片段切詞（[-_./]），含 blind|eval|sandbox|review|verdict|scratch → off
      （原始路徑與真實路徑都驗，先於 G4；相對路徑先轉絕對；每一層祖先的 linked worktree 都驗，盲審 worktree 裡的
      submodule 或巢狀 repo 也算在盲審區；絕不檢查專案根目錄以下路徑，如 engine/skills/omnikit-eval 照常放行）；
- G7：回傳該專案所屬 domain（預設 personal，或依專案登記／NOW.md 領域設定），跨 domain 嚴格隔離。

公開的隔離判斷 isolation_reason／is_isolated_cwd：只抽 G3 隔離根目錄與 G6 盲審 worktree 兩段（缺 cwd 或解析失敗
一律當隔離），跟 should_inject 共用同一份實作；給「不注入記憶、但在盲審區也必須 0 輸出」的開場 hook 用（autoscan_hook）。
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


def infer_domain(
    project_id: str,
    project_path: str = "",
    explicit: str = "",
    *,
    env: dict[str, str] | None = None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip().lower()
    e = os.environ if env is None else env
    raw_rules = str(e.get("OMNIKIT_DOMAIN_RULES") or "").strip()
    if raw_rules:
        joined = f"{project_id} {project_path}".lower()
        for pair in raw_rules.split(","):
            if "=" not in pair:
                continue
            needle, dom = pair.split("=", 1)
            if needle.strip().lower() and needle.strip().lower() in joined and dom.strip():
                return dom.strip().lower()
    return "personal"


def _parse_now_project_path(raw_line_val: str) -> str:
    """解析 NOW.md 專案路徑欄位：明確引號／反引號內視作字面路徑絕不剝括號，僅對裸路徑切全形備註、管線或尾端備註括號。"""
    s = raw_line_val.strip()
    if not s or s.startswith("（"):
        return ""
    if s[0] in ("`", '"', "'"):
        q = s[0]
        end = s.find(q, 1)
        if end > 1:
            return s[1:end].strip()
    val = re.split(r"\s*[（｜|]\s*", s, maxsplit=1)[0].strip("`\"' ")
    if not val or val.startswith("（"):
        return ""
    if "(" in val:
        m_tail = re.search(r"\s+\([^/\\]*\)\s*$", val)
        if m_tail:
            try:
                if not Path(val).exists():
                    val = val[:m_tail.start()].strip("`\"' ")
            except OSError:
                val = val[:m_tail.start()].strip("`\"' ")
    return val


def registered_projects(state_dir: Path, *, env: dict[str, str] | None = None) -> list[dict[str, str]]:
    """從 cockpit/config.json、status/*/NOW.md 與 mem/projects.json 讀取已登記專案（不開 git 子行程）。"""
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
                        "domain": infer_domain(pid, raw_path, str(p.get("domain") or ""), env=env),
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
            raw_val = _parse_now_project_path(m.group(1))
            if not raw_val:
                continue
            dm = _DOMAIN_LINE_RE.search(head)
            dom = dm.group(1) if dm else ""
            key = entry.name.casefold()
            if key not in by_id:
                by_id[key] = {
                    "project_id": entry.name,
                    "root": raw_val,
                    "domain": infer_domain(entry.name, raw_val, dom, env=env),
                }
            elif dom:
                by_id[key]["domain"] = infer_domain(entry.name, raw_val, dom, env=env)

    # 第三來源：omnikit-mem 自動登記的專案（<狀態目錄>/mem/projects.json）；不覆蓋前兩個來源已有的代號
    auto = state_dir / "mem" / "projects.json"
    if auto.is_file():
        try:
            doc = json.loads(auto.read_text(encoding="utf-8-sig"))
            for p in (doc.get("projects") or []) if isinstance(doc, dict) else []:
                if not isinstance(p, dict):
                    continue
                pid, raw_path = str(p.get("id") or "").strip(), str(p.get("path") or "").strip()
                if pid and raw_path and pid.casefold() not in by_id:
                    by_id[pid.casefold()] = {
                        "project_id": pid, "root": raw_path,
                        "domain": infer_domain(pid, raw_path, str(p.get("domain") or ""), env=env),
                    }
        except (OSError, ValueError):
            pass
    return list(by_id.values())


def _gitfile_info(cur: Path) -> tuple[str | None, str | None, str | None]:
    """cur/.git 是「檔案」時解析它，回傳 (主 repo 規範路徑, 分支名, 目錄名)；純讀檔，絕不開 git 子行程。

    linked worktree 三個都有（detached 時分支是 None）；submodule 這類沒有 commondir 的，主 repo 是 None；讀不懂回三個 None。
    """
    dot_git = cur / ".git"
    try:
        txt = dot_git.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None, None, None
    if not txt.lower().startswith("gitdir:"):
        return None, None, None
    raw_gd = txt.split(":", 1)[1].strip()
    gd = Path(raw_gd)
    if not gd.is_absolute():
        gd = (cur / gd).resolve()
    branch: str | None = None
    head_f = gd / "HEAD"
    if head_f.is_file():
        try:
            head_txt = head_f.read_text(encoding="utf-8-sig", errors="replace").strip()
            if head_txt.lower().startswith("ref:"):
                ref = head_txt.split(":", 1)[1].strip()
                branch = ref.removeprefix("refs/heads/")
        except OSError:
            branch = None
    commondir_f = gd / "commondir"
    if not commondir_f.is_file():
        return None, branch, cur.name
    try:
        raw_cd = commondir_f.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None, branch, cur.name
    cd = Path(raw_cd)
    if not cd.is_absolute():
        cd = (gd / cd).resolve()
    main_norm = _norm_real(cd.parent) if cd.name.lower() == ".git" else _norm_real(cd)
    return main_norm, branch, cur.name


def _resolve_worktree_info(cwd_path: str | Path) -> tuple[str | None, str | None, str | None]:
    """純讀檔解析「最近一層 .git」是不是 linked git worktree，回傳 (主 repo 規範路徑, 分支名, worktree 目錄名)。

    一律先轉成絕對路徑再往上找：相對路徑（"."、"sub"）的 `.name` 是空字串、`.parent` 也走不上去，
    不轉的話名稱檢查與往上找都會落空。
    """
    cur = Path(os.path.abspath(str(cwd_path)))
    for _ in range(25):
        dot_git = cur / ".git"
        if dot_git.is_file():
            return _gitfile_info(cur)
        if dot_git.is_dir():
            return None, None, None
        if cur.parent == cur:
            return None, None, None
        cur = cur.parent
    return None, None, None


def _blind_worktree_above(start: str | Path) -> str:
    """從 start 一路往上掃完每一層祖先：只要有一層是目錄名或分支名帶盲審字樣的 linked worktree，就回 G6 原因；都沒有回空字串。

    碰到內層的 submodule 或巢狀 .git 不停下來：在盲審 worktree 裡再包一層 repo，人還是在盲審區裡。
    """
    cur = Path(os.path.abspath(str(start)))
    for _ in range(64):
        if (cur / ".git").is_file():
            repo_norm, branch, dir_name = _gitfile_info(cur)
            if repo_norm is not None:
                if _has_blind_token(branch):
                    return f"G6:blind_worktree_branch:{branch}"
                if _has_blind_token(dir_name):
                    return f"G6:blind_worktree_token:{dir_name}"
        if cur.parent == cur:
            break
        cur = cur.parent
    return ""


def _resolve_worktree_main_repo(cwd_path: Path) -> str | None:
    """純讀檔解析 linked git worktree 的主 repo 路徑（絕不開 git 子行程）。"""
    return _resolve_worktree_info(cwd_path)[0]


def _t3_base_dirs(home: Path, env: dict[str, str]) -> list[Path]:
    out = [home / ".t3"]
    custom = str(env.get("T3CODE_HOME") or "").strip()
    if custom:
        p = Path(custom)
        if _norm_raw(p) != _norm_raw(out[0]):
            out.insert(0, p)
    return out


def _has_blind_token(name: str | None) -> bool:
    if not name:
        return False
    tokens = {tok for tok in _TOKEN_SPLIT_RE.split(name.lower()) if tok}
    return bool(tokens & BLIND_TOKENS)


def _worktree_rel_under(norm_path: str, wt_bases: list[str]) -> str | None:
    for base in wt_bases:
        prefix = base.rstrip("\\/") + os.sep
        if norm_path.startswith(prefix):
            return norm_path[len(prefix):]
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


def _nested_repo_below(c_real: str, root_norm: str) -> bool:
    """cwd 與已登記根目錄之間是否隔著另一個 git 專案：往上找最近的 .git，找到且不是「這個專案自己的 linked worktree」就算。

    外層專案已登記時，內層獨立 repo（自己的 .git 目錄、submodule、別的 repo 的 worktree）裡的對話不能掛到外層。純讀檔，不開 git 子行程。
    """
    base = root_norm.rstrip("\\/")
    cur = Path(c_real)
    for _ in range(40):
        if str(cur) == base or not _inside(str(cur), base) or cur.parent == cur:
            return False
        if os.path.lexists(cur / ".git"):
            return _resolve_worktree_info(cur)[0] != base
        cur = cur.parent
    return False


def _wt_bases(t3_bases: list[Path]) -> list[str]:
    return [norm for tb in t3_bases for norm in (_norm_raw(tb / "worktrees"), _norm_real(tb / "worktrees"))]


def _isolated_root_reason(c_raw: str, c_real: str, t3_bases: list[Path], sdir: Path, e: dict[str, str]) -> str:
    """G3：原始 cwd 與 realpath(cwd) 任一落於 scratch、harness 或系統暫存根目錄 → 回原因；否則回空字串。"""
    iso_roots = [
        *(norm for tb in t3_bases for norm in (_norm_raw(tb / "scratch"), _norm_real(tb / "scratch"))),
        *(_norm_raw(sdir / "harness"), _norm_real(sdir / "harness")),
        *_temp_roots(e),
    ]
    for root in iso_roots:
        if _inside(c_raw, root) or _inside(c_real, root):
            return "G3:isolated_root"
    return ""


def _blind_worktree_reason(c_raw: str, c_real: str, wt_bases: list[str]) -> str:
    """G6：原始路徑與真實路徑都驗（不短路），worktrees/<Project>/<wt_name> 名稱，以及每一層祖先 linked worktree 的分支名與目錄名。"""
    # 原始路徑與真實路徑只要有一個落於 worktrees/<Project>/<wt_name> 就先檢查盲審名稱。
    # 兩個方向都要擋：指向主 repo 的 junction（原始路徑是盲審 worktree），與工作區外中性名稱、指向盲審 worktree 的 junction（真實路徑才是）。
    for rel in (_worktree_rel_under(c_raw, wt_bases), _worktree_rel_under(c_real, wt_bases)):
        rel_parts = [seg for seg in (rel or "").split(os.sep) if seg]
        if len(rel_parts) >= 2 and _has_blind_token(rel_parts[1]):
            return f"G6:blind_worktree_token:{rel_parts[1]}"

    # linked worktree（含 T3 t3-<hash> 與專案內 .claude/worktrees/*）純讀檔驗 HEAD 分支名與 worktree 目錄名；
    # 經 junction 或 symlink 進來時，真實路徑上的目錄名也要驗（別名取得再中性也一樣）。
    # 一律用絕對路徑（cwd 給 "." 或 "sub" 也一樣），而且每一層祖先都驗：盲審 worktree 裡的 submodule 或巢狀 repo 仍在盲審區。
    for start in dict.fromkeys((c_raw, c_real)):
        blind_why = _blind_worktree_above(start)
        if blind_why:
            return blind_why
    return ""


def isolation_reason(
    raw_cwd: str | Path | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """公開的單一事實來源：cwd 是不是在盲審／暫存隔離區（G3 隔離根目錄 ＋ G6 盲審 worktree），回原因；不是回空字串。

    跟 should_inject 用同一組判斷（G3 先、G6 後，原始與真實路徑都驗、每層祖先的分支名與目錄名都驗），
    給「不是記憶注入、但也必須在盲審區閉嘴」的開場 hook 共用（例如 autoscan_hook）。fail-closed：
    cwd 空白回 G2:missing_cwd，路徑解析失敗回 G3:cwd_unresolvable。
    不含 G1 環境變數、G2 子代理、家目錄根與 G4／G5 專案登記：那些是「要不要注入記憶」的判斷，不是隔離。
    """
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    raw = str(raw_cwd or "").strip()
    if not raw:
        return "G2:missing_cwd"
    try:
        c_raw = _norm_raw(raw)
        c_real = _norm_real(raw)
    except (OSError, ValueError):
        return "G3:cwd_unresolvable"
    t3_bases = _t3_base_dirs(h, e)
    return _isolated_root_reason(c_raw, c_real, t3_bases, sdir, e) or _blind_worktree_reason(c_raw, c_real, _wt_bases(t3_bases))


def is_isolated_cwd(
    raw_cwd: str | Path | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> bool:
    """isolation_reason 的布林版：True 表示 cwd 在隔離區（或缺 cwd、解析失敗，一律當隔離）。"""
    return bool(isolation_reason(raw_cwd, env=env, state_dir=state_dir, home=home))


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

    t3_bases = _t3_base_dirs(h, e)
    iso_why = _isolated_root_reason(c_raw, c_real, t3_bases, sdir, e)
    if iso_why:
        return False, iso_why, None
    if c_real in (_norm_raw(h), _norm_real(h)):
        return False, "G3:home_root", None

    # G6 前置守門（先於 G4）：與 isolation_reason 共用 _blind_worktree_reason（原始＋真實路徑、每層祖先分支名與目錄名）
    wt_bases = _wt_bases(t3_bases)
    blind_why = _blind_worktree_reason(c_raw, c_real, wt_bases)
    if blind_why:
        return False, blind_why, None
    main_repo = _resolve_worktree_info(c_raw)[0]

    reg = projects if projects is not None else registered_projects(sdir, env=e)

    # G4：已登記專案根目錄內（最長前綴）。中間隔著另一個 git 專案時不算這個專案的：交回 G5，由呼叫端照最近的 git 根目錄處理
    hit = _match_registered(c_real, reg)
    if hit is not None:
        if _nested_repo_below(c_real, _norm_real(hit["root"])):
            return False, "G5:nested_repo_unregistered", None
        return True, "G4:registered_project", hit

    # G5：僅允許 <t3_base>/worktrees/<Project>/<name>/ 底下之 linked worktree 對回已登記主 repo
    wt_rel = _worktree_rel_under(c_raw, wt_bases) or _worktree_rel_under(c_real, wt_bases)
    if not wt_rel:
        return False, "G5:outside_whitelisted_worktrees", None

    parts = [seg for seg in wt_rel.split(os.sep) if seg]
    if len(parts) < 2:
        return False, "G5:incomplete_worktree_path", None
    wt_name = parts[1]

    # G6：僅檢查 worktree <name> 片段（絕不檢查專案內部子路徑）
    if _has_blind_token(wt_name):
        return False, f"G6:blind_worktree_token:{wt_name}", None

    if not main_repo:
        return False, "G5:not_linked_worktree", None
    main_hit = _match_registered(main_repo, reg)
    if main_hit is None:
        return False, "G5:main_repo_unregistered", None

    # G7：已通過全部隔離防線，帶回專案與 domain
    return True, "G5:whitelisted_worktree", main_hit
