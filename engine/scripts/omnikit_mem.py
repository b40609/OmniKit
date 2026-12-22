# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem：跨對話記憶的單一指令（任何資料夾都能跑，不用先 cd 到 OmniKit）。

安裝後 PATH 上有 `omnikit-mem`（shim 由 sync.py 產生）；PATH 沒設好時用
`uv run "<OmniKit>/engine/scripts/omnikit_mem.py"`，開場注入會自動印出這台電腦當下能用的那一種。

三步檢索（省 token）：
  omnikit-mem search "<關鍵詞>"      第一步：精簡索引，每筆一行（來源 ID、日期、類型、節錄），預設 3 筆
  omnikit-mem context <ID>           第二步：看那一筆的前後文
  omnikit-mem get <ID>               第三步：取全文

寫入（agent 只能寫這兩種；都會標「未驗證，用前先查」）：
  omnikit-mem pitfall "<根因或發現>"   找到根因、踩到坑之後
  omnikit-mem summary "<一到三句>"     收尾或交接時（上一場沒寫，下一場開場會提醒跑 backfill 補那一場）
決策只有使用者拍板的才算：
  omnikit-mem decide --title … --why … --revisit-when … --user-said "<使用者原話>"
整理：
  omnikit-mem supersede <舊ID> [--by <新ID>]   標成已取代（排到現役後面）
  omnikit-mem forget <ID>                      忘掉
  omnikit-mem list / hot / reindex / init / doctor

專案由目前資料夾判斷（已登記的專案根目錄，或 git 專案根目錄會自動登記；外層專案裡另有自己 .git 的內層專案算它自己的）；
也可以用 -p 指定，但 -p 跨不過領域邊界：唯讀跟 --cross-project 同一條規則（工作與個人永不互通，子領域讀得到上層）；
寫、刪、改要領域完全相同。「目前所在的領域」不只看已登記專案：白名單外的 linked worktree 照主 repo 的領域，
還沒登記的 git 專案照它登記時會拿到的領域。
忘掉、標成已取代、略過補摘要、取代決策只能動同一個領域寫下的那一筆（專案改領域後，舊領域寫的讀不到也動不了）。
盲審、評測與暫存資料夾裡不讀也不寫（mem_gate 的 G1、G3、G6；經 junction 或 symlink 進去、cwd 給相對路徑、
站在盲審 worktree 裡的 submodule 或巢狀 repo 都一樣；不看專案的 reindex --all 與 doctor 也照擋）。
專案名冊（<狀態目錄>/mem/projects.json）讀不懂時不會被覆寫：指令回報「專案名冊損壞」並傳回非零。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_lock
import mem
import mem_gate
import mem_notes
import mem_optional
import mem_search
import mem_semantic
import statedir
import status as status_mod

REGISTRY = "projects.json"
SELFCHECK_PROJECT = "omnikit-selfcheck"
READ_CMDS = frozenset({"search", "context", "get", "list", "hot"})
_ID_CLEAN_RE = re.compile(r"[^\w.-]+")


# ---------- 專案判斷與自動登記 ----------

def _registry_path(state_dir: Path) -> Path:
    return state_dir / "mem" / REGISTRY


class RegistryCorrupt(ValueError):
    """專案名冊存在但讀不懂。不可當成空名冊，更不可覆寫：裡面的登記多半還救得回來。"""


def _read_registry(state_dir: Path) -> dict[str, Any]:
    """讀整份名冊（保留看不懂的其他欄位）。沒有檔案回空名冊；殘缺、不是物件、或有壞掉的列一律丟 RegistryCorrupt。"""
    path = _registry_path(state_dir)
    hint = "原檔沒有動；請修好它，或把它改名移開後再試"
    raw = None
    for attempt in range(4):  # Windows 上別的行程正好在換檔時會短暫讀不到，稍等再讀
        try:
            raw = path.read_text(encoding="utf-8-sig")
            break
        except FileNotFoundError:
            return {"projects": []}
        except (OSError, UnicodeDecodeError) as exc:
            if attempt == 3 or isinstance(exc, UnicodeDecodeError):
                raise RegistryCorrupt(f"專案名冊損壞：{path} 讀不出來（{type(exc).__name__}）。{hint}") from exc
            time.sleep(0.03)
    try:
        doc = json.loads(raw or "")
    except ValueError as exc:
        raise RegistryCorrupt(f"專案名冊損壞：{path} 不是完整的 JSON。{hint}") from exc
    # 沒有 projects 這個鍵＝還沒登記過任何專案；鍵在但不是清單（含 null）就是壞的，不能當成空名冊蓋掉
    rows = doc.get("projects", []) if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not all(_valid_registry_row(p) for p in rows):
        raise RegistryCorrupt(f"專案名冊損壞：{path} 的內容不是「projects 清單，每列有文字的 id 與 path」。{hint}")
    return {**doc, "projects": rows}


def _valid_registry_row(row: Any) -> bool:
    """名冊的一列：物件，而且 id 與 path 都是有內容的字串（數字、清單、空字串、整串空白都不算）。"""
    return isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip() for k in ("id", "path"))


def _load_registry(state_dir: Path) -> list[dict[str, str]]:
    return list(_read_registry(state_dir)["projects"])


def registry_error(state_dir: Path) -> str:
    """名冊壞掉時回一句說明；正常或還沒有名冊回空字串。只讀，不改檔。"""
    try:
        _read_registry(state_dir)
    except RegistryCorrupt as exc:
        return str(exc)
    return ""


def detect_root(cwd: Path, home: Path) -> Path | None:
    """找專案根目錄：linked worktree 對回主 repo；否則往上找 .git；都沒有時，資料夾本身有 AGENTS.md／CLAUDE.md 也算。"""
    cwd = Path(os.path.abspath(str(cwd)))  # 相對路徑（"."、"sub"）往上走不到，先轉絕對
    main_repo, _, _ = mem_gate._resolve_worktree_info(cwd)
    if main_repo:
        return Path(main_repo)
    home_norm = mem_gate._norm_real(home)
    cur = cwd
    for _ in range(25):
        if mem_gate._norm_real(cur) == home_norm:
            break
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    if mem_gate._norm_real(cwd) != home_norm and any((cwd / n).is_file() for n in ("AGENTS.md", "CLAUDE.md")):
        return cwd
    return None


def register_project(state_dir: Path, root: Path, *, env: dict[str, str] | None = None) -> dict[str, str] | None:
    """把專案根目錄記進 `<狀態目錄>/mem/projects.json`（文字檔）；同名不同路徑時在代號後面加 4 碼。

    名冊讀不懂時丟 RegistryCorrupt，不寫任何東西（原檔逐位元組保留）。
    """
    base = _ID_CLEAN_RE.sub("-", root.name).strip("-.") or "project"
    root_norm = mem_gate._norm_real(root)
    with status_mod.status_lock(state_dir):
        doc = _read_registry(state_dir)
        known = mem_gate.registered_projects(state_dir, env=env)
        already = registered_at(state_dir, root, env=env, known=known)
        if already is not None:
            return already
        pid = base
        if any(p["project_id"].casefold() == pid.casefold() for p in known):
            pid = f"{base}-{hashlib.sha256(root_norm.encode('utf-8')).hexdigest()[:4]}"
        try:
            status_mod.validate_project_id(pid)
        except ValueError:
            return None
        doc["projects"] = [*doc["projects"], {"id": pid, "path": str(root)}]
        # 換檔那一下若別的行程正好在讀名冊，Windows 會拒絕；這個寫法會稍等再換，不會讓登記失敗
        file_lock.atomic_write_text(_registry_path(state_dir), json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return {"project_id": pid, "root": str(root), "domain": mem_gate.infer_domain(pid, str(root), env=env)}


def registered_at(state_dir: Path, root: str | Path, *, env: dict[str, str] | None = None,
                  known: list[dict[str, str]] | None = None) -> dict[str, str] | None:
    """根目錄正好是 root 的已登記專案（三個來源都算）；沒有回 None。只讀。"""
    root_norm = mem_gate._norm_real(root)
    for p in (mem_gate.registered_projects(state_dir, env=env) if known is None else known):
        with contextlib.suppress(OSError):
            if mem_gate._norm_real(p["root"]) == root_norm:
                return p
    return None


def isolation_reason(cwd: str | Path, *, state_dir: Path, env: dict[str, str], home: Path) -> str:
    """這個資料夾是不是隔離區（盲審、評測、暫存；G1、G3、G6）：是就回原因，不是回空字串。

    跟「在不在哪個專案裡」無關：把 cwd 自己當成專案根目錄去跑同一套閘門，只看 G1、G3、G6。
    帶 -p 的指令、不看專案的指令（reindex --all、doctor）都靠這個擋，不能只看環境變數。
    """
    probe = [{"project_id": "probe", "root": str(cwd), "domain": "personal"}]
    allowed, reason, _ = mem_gate.should_inject({"cwd": str(cwd)}, env=env, state_dir=state_dir, home=home, projects=probe)
    return reason if not allowed and reason.split(":")[0] in ("G1", "G3", "G6") else ""


def caller_domain(cwd: str | Path, *, state_dir: Path, env: dict[str, str], home: Path) -> str:
    """目前所在資料夾屬於哪個領域；不在任何專案裡（往上找不到 .git、AGENTS.md、CLAUDE.md）才回空字串。

    不能只看記憶閘放不放行：已登記專案在白名單外的 linked worktree、還沒登記的 git 專案，閘門都不放行（G5），
    但它們有領域——前者是主 repo 登記的領域，後者是它登記時會拿到的領域（OMNIKIT_DOMAIN_RULES，沒對到就是 personal）。
    這裡回空字串，-p 的領域邊界就整個被跳過。
    """
    allowed, reason, proj = mem_gate.should_inject({"cwd": str(cwd)}, env=env, state_dir=state_dir, home=home)
    if allowed and proj:
        return str(proj["domain"])
    if reason.split(":")[0] != "G5":
        return ""  # 隔離區（G1、G3、G6）由呼叫端另外擋，這裡不替它推領域
    root = detect_root(Path(cwd), home)
    if root is None:
        return ""
    known = registered_at(state_dir, root, env=env)
    return str(known["domain"]) if known else mem_gate.infer_domain(root.name, str(root), env=env)


def resolve_project(
    cwd: str | Path, *, explicit: str = "", state_dir: Path, env: dict[str, str] | None = None, home: Path | None = None,
    auto_register: bool = False, writing: bool = False,
) -> tuple[str, dict[str, str] | None, str]:
    """回傳 (狀態, 專案, 原因)。

    狀態：ok｜isolated（盲審、評測、暫存資料夾）｜unknown（不在任何專案裡）｜cross_domain（-p 指到別的領域）｜
    registry_corrupt（專案名冊讀不懂，原檔不動）。
    writing：這次是會寫、刪、改的指令。帶 -p 時領域要完全相同；唯讀才沿用 --cross-project 那條（子領域讀得到上層）。
    """
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    if explicit:
        try:
            pid = status_mod.validate_project_id(explicit)
        except ValueError as exc:
            return "unknown", None, str(exc)
        # 指定了專案也要過隔離檢查（G1、G3、G6）
        reason = isolation_reason(cwd, state_dir=state_dir, env=e, home=h)
        if reason:
            return "isolated", None, reason
        known = {p["project_id"].casefold(): p for p in mem_gate.registered_projects(state_dir, env=e)}
        hit = known.get(pid.casefold())
        if hit is None:
            bad = registry_error(state_dir)
            if bad:  # 名冊讀不懂就不知道這個代號的領域，不能猜
                return "registry_corrupt", None, bad
            pdir = mem.status_proj_dir(state_dir, pid)
            hit = {"project_id": pid, "root": "", "domain": mem_gate.infer_domain(pid, str(pdir), env=e)}
        # 領域邊界（Q12）：-p 指到別的專案時，以「目前所在專案」的領域為準。
        # 唯讀跟 --cross-project 同一條規則（子領域讀得到上層）；寫、刪、改要完全相同，子領域不能動上層共用的記憶。
        here = caller_domain(cwd, state_dir=state_dir, env=e, home=h)
        same = mem_notes.same_domain(hit["domain"], here) if writing else mem._domain_matches(hit["domain"], here)
        if here and not same:
            return "cross_domain", None, f"目前所在的專案屬於 {here} 領域，{pid} 屬於 {hit['domain']} 領域" + (
                "（寫入、忘掉、標成已取代這類指令要領域完全相同）" if writing and mem._domain_matches(hit["domain"], here) else "")
        return "ok", hit, "explicit"
    allowed, reason, proj = mem_gate.should_inject({"cwd": str(cwd)}, env=e, state_dir=state_dir, home=h)
    if allowed and proj:
        return "ok", proj, reason
    if reason.split(":")[0] != "G5":
        return "isolated", None, reason
    if reason not in ("G5:outside_whitelisted_worktrees", "G5:main_repo_unregistered", "G5:nested_repo_unregistered"):
        return "unknown", None, reason
    root = detect_root(Path(cwd), h)
    if root is None:
        return "unknown", None, "不在任何專案裡（找不到 .git、AGENTS.md 或 CLAUDE.md）"
    # 專案根目錄本身也不能落在隔離區
    probe = [{"project_id": "probe", "root": str(root), "domain": "personal"}]
    ok_root, root_reason, _ = mem_gate.should_inject({"cwd": str(root)}, env=e, state_dir=state_dir, home=h, projects=probe)
    if not ok_root:
        return "isolated", None, root_reason
    # 根目錄其實登記過（例：已登記專案放在白名單外、或放在別的專案裡的 linked worktree）：就是那個專案，唯讀指令也認得
    listed = registered_at(state_dir, root, env=e)
    if listed is not None:
        return "ok", listed, "registered_root"
    if not auto_register:
        # 「還沒登記」可能其實是名冊壞了讀不到：照實說是哪一種
        return ("registry_corrupt", None, bad) if (bad := registry_error(state_dir)) else (
            "unknown", None, f"這個專案還沒登記（{root}）；寫入任何一條記憶或跑 init 就會登記")
    try:
        proj = register_project(state_dir, root, env=e)
    except RegistryCorrupt as exc:
        return "registry_corrupt", None, str(exc)
    if proj is None:
        return "unknown", None, f"資料夾名稱不能當專案代號：{root.name}（請用 -p 指定）"
    return "ok", proj, "auto_registered"


# ---------- PATH 上的指令（shim） ----------

def _portable(path: Path, home: Path, *, windows: bool) -> str:
    """家目錄底下的路徑改用環境變數表示，避免 .cmd 因使用者名稱含非 ASCII 字元而壞掉。"""
    with contextlib.suppress(ValueError):
        rel = path.resolve().relative_to(home.resolve())
        return ("%USERPROFILE%\\" + str(rel).replace("/", "\\")) if windows else ("$HOME/" + rel.as_posix())
    # .cmd 一律用反斜線：在非 Windows 上產生時 str(path) 是正斜線，兩個分支要給同一種寫法（那裡的 .cmd 不會被執行，只求內容一致）
    return str(path).replace("/", "\\") if windows else path.as_posix()


def shim_files(script: Path, home: Path) -> dict[str, str]:
    win, posix = _portable(script, home, windows=True), _portable(script, home, windows=False)
    return {
        "omnikit-mem.cmd": f'@echo off\r\nuv run --quiet --script "{win}" %*\r\n',
        "omnikit-mem": f'#!/bin/sh\nexec uv run --quiet --script "{posix}" "$@"\n',
    }


def shim_dirs(state_dir: Path, home: Path, environ: dict[str, str] | None = None) -> list[Path]:
    """一定寫 `<狀態目錄>/bin`；`~/.local/bin` 已存在且已經在 PATH 上時也寫一份（不改 PATH）。"""
    e = os.environ if environ is None else environ
    out = [state_dir / "bin"]
    local_bin = home / ".local" / "bin"
    on_path = {mem_gate._norm_raw(p) for p in str(e.get("PATH") or "").split(os.pathsep) if p.strip()}
    if local_bin.is_dir() and mem_gate._norm_raw(local_bin) in on_path:
        out.append(local_bin)
    return out


def install_shims(state_dir: Path, target_root: Path, home: Path, *, environ: dict[str, str] | None = None,
                  check_only: bool = False) -> list[str]:
    """寫入（或更新）omnikit-mem 的啟動檔；回傳變動說明。已是最新就回空清單。"""
    files = shim_files(target_root / "engine" / "scripts" / "omnikit_mem.py", home)
    diffs: list[str] = []
    written: list[str] = []
    for d in shim_dirs(state_dir, home, environ):
        for name, text in files.items():
            p = d / name
            raw = text.encode("utf-8")
            written.append(str(p))
            if p.is_file() and p.read_bytes() == raw:
                continue
            diffs.append(f"更新 omnikit-mem 啟動檔：{p}")
            if not check_only:
                d.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        p.chmod(0o755)
    record = state_dir / "bin" / "shims.json"
    body = json.dumps({"files": written}, ensure_ascii=False, indent=2) + "\n"
    if not check_only and (not record.is_file() or record.read_text(encoding="utf-8") != body):
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(body, encoding="utf-8")
    return diffs


def remove_shims(state_dir: Path) -> list[str]:
    """移除 install_shims 寫過的啟動檔（只刪紀錄裡列的檔案）。"""
    record = state_dir / "bin" / "shims.json"
    removed: list[str] = []
    with contextlib.suppress(OSError, ValueError):
        for raw in json.loads(record.read_text(encoding="utf-8")).get("files") or []:
            p = Path(str(raw))
            if p.name in ("omnikit-mem", "omnikit-mem.cmd") and p.is_file():
                p.unlink()
                removed.append(str(p))
        record.unlink()
        record.parent.rmdir()  # 只在 bin 已空時才會成功
    return removed


def reindex_all(state_dir: Path, *, env: dict[str, str] | None = None) -> list[str]:
    """每個已登記的專案都要有索引：缺的、過期的補建。回傳這次重建了哪些專案。

    名冊讀不懂時丟 RegistryCorrupt：讀不到名冊不等於「都已是最新」。
    """
    _read_registry(state_dir)
    rebuilt: list[str] = []
    for p in mem_gate.registered_projects(state_dir, env=env):
        with contextlib.suppress(OSError, ValueError, mem.sqlite3.Error):
            if mem_notes.ensure_index(state_dir, p["project_id"], domain=p["domain"], env=env):
                rebuilt.append(p["project_id"])
    return rebuilt


# ---------- 健檢：真的來回一次（Q17） ----------

def _shim_runner(shim: str):
    """真的用 PATH 上的 omnikit-mem 跑（連啟動檔一起驗）。"""
    def run(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
        cp = subprocess.run([shim, *argv], cwd=str(cwd), env=env, capture_output=True, timeout=90, check=False)
        return cp.returncode, cp.stdout.decode("utf-8", errors="replace") + cp.stderr.decode("utf-8", errors="replace")
    return run


def _inprocess_runner(home: Path | None):
    """PATH 上沒有 omnikit-mem 時在同一個行程裡跑同一套指令（換的是 cwd 參數，不開子行程）。"""
    def run(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
        buf = io.StringIO()
        try:
            rc = main(argv, cwd=cwd, env=env, home=home, out=buf)
        except SystemExit as exc:
            rc = int(exc.code or 0) if isinstance(exc.code, int) else 1
        return rc, buf.getvalue()
    return run


def roundtrip(state_dir: Path, *, runner=None, env: dict[str, str] | None = None, cwd_a: Path | None = None,
              cwd_b: Path | None = None, home: Path | None = None) -> dict[str, Any]:
    """寫一條測試記憶、換資料夾搜出來、刪掉，回傳一行結果。跑完不留測試資料。

    測試資料寫在這一次專用、跑之前確認過不存在的專案代號底下（`omnikit-selfcheck-<8 碼>`），收尾只清那個代號的資料夾：
    使用者自己叫 `omnikit-selfcheck` 的專案、或任何既有專案的記憶，健檢都不碰。
    """
    e = dict(os.environ if env is None else env)
    shim = shutil.which(mem_notes.COMMAND, path=str(e.get("PATH") or ""))
    run = runner or (_shim_runner(shim) if shim else _inprocess_runner(home))
    via = "自訂" if runner else (f"PATH 上的 {mem_notes.COMMAND}" if shim else f"PATH 上沒有 {mem_notes.COMMAND}，行程內測；指令退回 {mem_notes.base_command(e)}")
    if mem_notes.isolated(e):
        return {"ok": True, "skipped": True, "line": "記憶來回測試：略過（盲審或評測對話，記憶已隔離）"}
    bad = registry_error(state_dir)
    if bad:
        return {"ok": False, "line": f"記憶來回測試：失敗（{bad}）"}
    e["OMNIKIT_STATE_DIR"] = str(state_dir)
    h = home if home is not None else Path.home()
    a = cwd_a or mem.ROOT
    pid = _selfcheck_id(state_dir, e)
    if not pid:
        return {"ok": False, "line": "記憶來回測試：失敗（找不到沒被用過的測試專案代號）"}
    # 測試專案跟第一個資料夾同一個領域（工作領域的專案裡跑健檢，-p 才不會被領域邊界擋下）
    here = caller_domain(a, state_dir=state_dir, env=e, home=h)
    if here:
        e["OMNIKIT_DOMAIN_RULES"] = f"{pid.lower()}={here}," + str(e.get("OMNIKIT_DOMAIN_RULES") or "")

    def blocked(where: Path) -> tuple[str, str]:
        st, _, why = resolve_project(where, explicit=pid, state_dir=state_dir, env=e, home=home)
        return ("", "") if st == "ok" else (st, why)

    def skip_line(where: Path, st: str, why: str) -> str:
        what = f"在隔離區 {why}" if st == "isolated" else why
        return f"記憶來回測試：略過（{where} {what}，這裡不讀也不寫）"

    # 第二個資料夾：呼叫端有指定就只用那個。沒指定時先用狀態目錄；狀態目錄落在隔離區（放在暫存區的試用、測試、CI）
    # 就依序改用第一個資料夾的上一層、它底下的 engine（都只拿來當搜尋時的所在位置，不會寫東西進去）。
    others = [cwd_b] if cwd_b else [state_dir, *(p for p in (a.parent, a / "engine") if p.is_dir())]
    st_a, why_a = blocked(a)
    b = None if st_a else next((o for o in others if o != a and not blocked(o)[0]), None)
    if b is None:  # 兩個資料夾有一個落在隔離區（暫存、scratch）就測不了，照實說略過，不當成通過
        return {"ok": True, "skipped": True,
                "line": skip_line(a, st_a, why_a) if st_a else skip_line(others[0], *blocked(others[0]))}
    b.mkdir(parents=True, exist_ok=True)
    token = "selfcheck" + uuid.uuid4().hex[:10]
    base = ["--state-dir", str(state_dir)]
    t0 = time.monotonic()
    steps: list[str] = []
    note_id = ""
    try:
        rc, out = run([*base, "pitfall", f"selfcheck roundtrip {token} (safe to delete)", "-p", pid, "--json"], a, e)
        with contextlib.suppress(ValueError):
            note_id = str(json.loads(out.strip().splitlines()[-1]).get("id") or "") if out.strip() else ""
        if rc != 0 or not note_id:
            return {"ok": False, "line": f"記憶來回測試：失敗（寫入這一步，exit {rc}）：{out.strip()[:160]}"}
        steps.append("寫入")
        rc, out = run([*base, "search", token, "-p", pid], b, e)
        if rc != 0 or note_id not in out:
            return {"ok": False, "line": f"記憶來回測試：失敗（換資料夾後搜不到，exit {rc}）：{out.strip()[:160]}"}
        steps.append("換資料夾搜到")
        rc, out = run([*base, "forget", note_id, "-p", pid], a, e)
        if rc != 0:
            return {"ok": False, "line": f"記憶來回測試：失敗（忘掉這一步，exit {rc}）：{out.strip()[:160]}"}
        steps.append("忘掉")
        rc, out = run([*base, "search", token, "-p", pid], b, e)
        if rc != 0 or note_id in out:
            return {"ok": False, "line": f"記憶來回測試：失敗（忘掉後還搜得到，exit {rc}）：{out.strip()[:160]}"}
        steps.append("搜不到")
    finally:
        _cleanup_selfcheck(state_dir, pid)
    ms = int((time.monotonic() - t0) * 1000)
    return {"ok": True, "ms": ms, "line": f"記憶來回測試：通過（{'→'.join(steps)}；{ms} ms；{via}）", "on_path": bool(shim)}


def _selfcheck_id(state_dir: Path, env: dict[str, str]) -> str:
    """挑一個這次專用的測試專案代號：狀態目錄裡沒有它的資料夾，也沒有哪個專案登記成這個名字。"""
    taken = {p["project_id"].casefold() for p in mem_gate.registered_projects(state_dir, env=env)}
    for _ in range(8):
        pid = f"{SELFCHECK_PROJECT}-{uuid.uuid4().hex[:8]}"
        if (pid.casefold() not in taken and not os.path.lexists(state_dir / "status" / pid)
                and not os.path.lexists(state_dir / "mem" / pid.casefold())):
            return pid
    return ""


def _cleanup_selfcheck(state_dir: Path, pid: str) -> None:
    """只清這一次健檢專用的那個代號底下的檔案（逐檔刪除，不做遞迴刪除）；代號不是 `omnikit-selfcheck-<8 碼>` 就什麼都不做。"""
    if not re.fullmatch(re.escape(SELFCHECK_PROJECT) + r"-[0-9a-f]{8}", pid):
        return
    pdir = state_dir / "status" / pid
    mdir = state_dir / "mem" / pid.casefold()
    for folder in mem_notes.NOTE_FOLDERS:
        base = pdir / folder
        if base.is_dir():
            for f in sorted(base.rglob("*.md")):
                f.unlink(missing_ok=True)
            for d in sorted((p for p in base.rglob("*") if p.is_dir()), reverse=True):
                with contextlib.suppress(OSError):
                    d.rmdir()
            with contextlib.suppress(OSError):
                base.rmdir()
    if mdir.is_dir():
        for f in mdir.iterdir():
            if f.is_file() and (
                f.name.startswith(("index.sqlite", "hot.", "semantic.sqlite"))
                or f.name in ("forget.jsonl", "last-session.json", "optional.json", "outbound.jsonl")
            ):
                f.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            mdir.rmdir()
    with contextlib.suppress(OSError):
        pdir.rmdir()


# ---------- 指令列 ----------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="omnikit-mem", description="OmniKit 跨對話記憶：三步檢索（search → context → get）與寫入")
    ap.add_argument("--state-dir", type=Path, default=None, help="狀態目錄（預設 ~/.omnikit，或環境變數 OMNIKIT_STATE_DIR）")
    sub = ap.add_subparsers(dest="cmd")

    def add(name: str, help_: str, *, pos: tuple[str, ...] = ()) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        for a in pos:
            p.add_argument(a)
        p.add_argument("-p", "--project", default="", help="專案代號（不給就照目前資料夾判斷）")
        p.add_argument("--json", action="store_true")
        return p

    p = add("search", "第一步：回精簡索引（每筆一行）", pos=("query",))
    p.add_argument("--limit", type=int, default=mem_search.DEFAULT_LIMIT)
    p.add_argument("--kind", action="append", default=[], help="只看某種：decision、pitfall、summary、episodic、handoff、report、spec")
    p.add_argument("--cross-project", action="store_true", help="也搜同一個領域的其他專案（工作與個人永不互通）")
    p.add_argument("--no-sessions", action="store_true", help="不搜對話原文")
    p = add("context", "第二步：看某一筆的前後文", pos=("doc_id",))
    p.add_argument("-q", "--query", default="")
    p.add_argument("--before", type=int, default=2)
    p.add_argument("--after", type=int, default=2)
    p = add("get", "第三步：取全文", pos=("doc_id",))
    p.add_argument("--max-bytes", type=int, default=0)
    for name, help_ in (("pitfall", "寫一條踩坑或發現（找到根因後）"), ("summary", "寫收尾摘要（收尾或交接時）")):
        p = add(name, help_, pos=("text",))
        p.add_argument("--title", default="")
        p.add_argument("--tag", action="append", default=[])
        p.add_argument("--session", default="", help="這條記憶屬於哪一場（補上一場摘要時照 backfill 印的填）")
        p.add_argument("--by-user", action="store_true", help="這句是使用者親口說的（不標未驗證）")
    p = add("decide", "記一條決策（只有使用者拍板的才算）")
    for flag in ("--title", "--why", "--revisit-when"):
        p.add_argument(flag, required=True)
    p.add_argument("--body", default="")
    p.add_argument("--supersedes", action="append", default=[])
    p.add_argument("--user-said", default="", help="使用者拍板的原話；沒有就只存成 proposed，不會進開場注入")
    p = add("supersede", "標成已取代", pos=("doc_id",))
    p.add_argument("--by", default="")
    p.add_argument("--reason", default="")
    p.add_argument("--undo", action="store_true")
    p = add("forget", "忘掉", pos=("doc_id",))
    p.add_argument("--reason", default="")
    p = add("backfill", "印出上一場的原文節錄，補寫那一場的摘要")
    p.add_argument("--session", default="")
    p.add_argument("--skip", action="store_true", help="這一場不補了")
    p.add_argument("--max-bytes", type=int, default=mem_notes.BACKFILL_MAX_BYTES)
    p = add("list", "列出踩坑、摘要或決策")
    p.add_argument("--kind", default="", choices=("", "pitfall", "summary", "decision"))
    p.add_argument("--limit", type=int, default=20)
    add("hot", "印出下一場開場會注入的內容")
    p = add("reindex", "重建索引（--all：每個已登記的專案）")
    p.add_argument("--all", action="store_true")
    add("init", "把目前資料夾登記成專案")
    add("doctor", "健檢：寫一條測試記憶、換資料夾搜出來、刪掉")
    p = add("optional", f"選配層（{mem_optional.STATUS}，預設關閉）：摘要提煉驅動、語意搜尋與送出紀錄")
    p.add_argument("action", nargs="?", default="status",
                   choices=("status", "set", "disable", "distill", "reindex-semantic", "outbound-log"))
    p.add_argument("--driver", default=None, choices=mem_optional.DRIVERS)
    p.add_argument("--spare-cli", default=None, choices=("on", "off"))
    p.add_argument("--spare-command", default=None, help="備用帳號無頭 CLI 完整指令字串（如 \"claude -p\"）")
    p.add_argument("--spare-cmd", action="append", default=[], help="備用帳號無頭 CLI 單一參數（含 - 旗標請寫 --spare-cmd=--flag）")
    p.add_argument("--spare-home", default=None, help="備用帳號獨立設定目錄")
    p.add_argument("--local-model", default=None, choices=("on", "off"))
    p.add_argument("--local-endpoint", default=None)
    p.add_argument("--local-name", default=None)
    p.add_argument("--semantic", default=None, choices=("on", "off"))
    p.add_argument("--semantic-provider", default=None, choices=("none", "ollama", "custom"))
    p.add_argument("--semantic-endpoint", default=None)
    p.add_argument("--semantic-model", default=None)
    p.add_argument("--semantic-weight", type=float, default=None)
    p.add_argument("--session", default="", help="distill 指定單一場次；省略則整批提煉尚未補摘要的場次")
    p.add_argument("--max-sessions", type=int, default=5)
    p.add_argument("--limit", type=int, default=20)
    return ap


def _list_rows(state_dir: Path, pid: str, kind: str, limit: int, domain: str = "",
               env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """列出踩坑、摘要、決策；給了 domain 就只列來源領域對得上的（專案改過領域後，舊領域寫的不列）。"""
    rows: list[dict[str, Any]] = []

    def visible(meta: dict[str, Any]) -> bool:
        return not domain or mem_notes.in_domain(meta, domain)

    if kind in ("", "pitfall", "summary"):
        for n in mem_notes.list_notes(state_dir, pid, (kind,) if kind else None):
            m = n["meta"]
            if not visible(m):
                continue
            rows.append({"id": m["id"], "kind": m.get("kind"), "date": str(m.get("valid_from") or "")[:10],
                         "status": m.get("status"), "by": m.get("decided_by"), "session": m.get("session") or "",
                         "title": m.get("title") or ""})
    if kind in ("", "decision"):
        for d in mem.list_decisions(state_dir, pid):
            m = d["meta"]
            if not visible(m):
                continue
            rows.append({"id": m["id"], "kind": "decision", "date": str(m.get("valid_from") or "")[:10],
                         "status": m.get("status"), "by": m.get("decided_by"), "session": "", "title": m.get("title") or ""})
    rows.sort(key=lambda r: (r["date"], str(r["id"])), reverse=True)
    rows = rows[: max(1, limit)]
    for r in rows:
        r["title"] = mem.redact(str(r["title"]), state_dir=state_dir, env=env)
    return rows


def _run_optional_cmd(
    args: argparse.Namespace, *, state: Path, pid: str, domain: str, here: Path, env: dict[str, str], home: Path | None,
) -> dict[str, Any]:
    """處理 omnikit-mem optional 子指令（狀態一律標明「實驗中」）。"""
    act = args.action
    if act == "status":
        cfg = mem_optional.load_config(state, pid)
        work_blocked = mem_optional.is_work_domain(domain)
        sc_on = bool(cfg["extract"]["spare_cli"]["enabled"]) and not work_blocked
        lm_on = bool(cfg["extract"]["local_model"]["enabled"])
        sem_on = bool(cfg["semantic"]["enabled"])
        drv = str(cfg["extract"]["driver"])
        note = "（工作領域硬禁止開啟備用帳號提煉）" if work_blocked else ""
        text = (
            f"記憶選配層（{mem_optional.STATUS}）｜專案 {pid}（領域 {domain}）\n"
            f"- 摘要提煉驅動：{drv}｜備用帳號 CLI：{'開' if sc_on else '關'}{note}｜本機模型：{'開' if lm_on else '關'}\n"
            f"- 語意搜尋層：{'開' if sem_on else '關'}（後端：{cfg['semantic']['provider']}）"
        )
        return {
            "ok": True, "status": mem_optional.STATUS, "project_id": pid, "domain": domain,
            "work_domain_spare_forbidden": work_blocked, "config": cfg, "text": text,
        }
    if act == "outbound-log":
        rows = mem_optional.read_outbound_log(state, pid, limit=args.limit, cwd=here, env=env, home=home)
        lines = [f"{r['ts']}｜{r['project_id']}｜{r['driver']}｜{r['records']} 筆｜{r['bytes']} B｜{'成功' if r['ok'] else '失敗'}"
                 for r in rows]
        return {"ok": True, "status": mem_optional.STATUS, "project_id": pid, "results": rows,
                "text": "\n".join(lines) or "（沒有送出紀錄）"}
    if act == "disable":
        out_cfg = mem_optional.configure_project(
            state, pid, domain=domain, extract_driver="default",
            spare_cli_enabled=False, local_model_enabled=False, semantic_enabled=False,
            cwd=here, env=env, home=home,
        )
        if out_cfg.get("ok"):
            out_cfg["text"] = f"已關閉專案 {pid} 的全部記憶選配功能（退回預設層）。"
        return out_cfg
    if act == "set":
        parsed_cmd: list[str] | None = None
        if args.spare_command is not None:
            try:
                parsed_cmd = [c.strip("\"'") for c in shlex.split(args.spare_command, posix=(os.name != "nt")) if c.strip("\"'")]
            except ValueError as exc:
                return {"ok": False, "error": f"無法解析 --spare-command：{exc}"}
        elif args.spare_cmd:
            parsed_cmd = list(args.spare_cmd)
        out_cfg = mem_optional.configure_project(
            state, pid, domain=domain,
            extract_driver=args.driver,
            spare_cli_enabled=(args.spare_cli == "on") if args.spare_cli is not None else None,
            spare_cli_command=parsed_cmd,
            spare_cli_home=args.spare_home,
            local_model_enabled=(args.local_model == "on") if args.local_model is not None else None,
            local_model_endpoint=args.local_endpoint,
            local_model_name=args.local_name,
            semantic_enabled=(args.semantic == "on") if args.semantic is not None else None,
            semantic_provider=args.semantic_provider,
            semantic_endpoint=args.semantic_endpoint,
            semantic_model=args.semantic_model,
            semantic_weight=args.semantic_weight,
            cwd=here, env=env, home=home,
        )
        if out_cfg.get("ok"):
            out_cfg["text"] = f"已更新專案 {pid} 的記憶選配層設定（{mem_optional.STATUS}）。"
        return out_cfg
    if act == "distill":
        if args.session.strip():
            return mem_optional.distill_session(state, pid, args.session.strip(), domain=domain, cwd=here, env=env, home=home)
        return mem_optional.distill_pending(state, pid, domain=domain, max_sessions=args.max_sessions, cwd=here, env=env, home=home)
    if act == "reindex-semantic":
        res = mem_semantic.build_semantic_index(state, pid, domain=domain, cwd=here, env=env, home=home)
        if res.get("ok"):
            res["text"] = f"已重建 {pid} 的選配語意向量快取（{mem_optional.STATUS}，{res.get('indexed', 0)} 筆）。"
        return res
    return {"ok": False, "error": f"未知的 optional 動作：{act}"}


def main(argv: list[str] | None = None, *, cwd: str | Path | None = None, env: dict[str, str] | None = None,
         home: Path | None = None, out=None) -> int:
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    stream = out if out is not None else sys.stdout
    e = os.environ if env is None else env
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help(stream)
        return 2
    state = args.state_dir or (Path(e["OMNIKIT_STATE_DIR"]) if e.get("OMNIKIT_STATE_DIR") else statedir.state_dir())
    here = Path(os.path.abspath(str(cwd if cwd is not None else Path.cwd())))  # 相對路徑先轉絕對，隔離與專案判斷才準
    as_json = bool(getattr(args, "json", False))

    def emit(obj: dict[str, Any], text: str = "") -> None:
        print(json.dumps(obj, ensure_ascii=False) if as_json or not text else text, file=stream)

    # 不看專案的兩個指令也要先看「人站在哪裡」：盲審 worktree（含經 junction、symlink 進去）與暫存資料夾裡不讀也不寫
    where_iso = isolation_reason(here, state_dir=state, env=dict(e), home=home if home is not None else Path.home())
    if args.cmd == "doctor":
        if where_iso.split(":")[0] == "G6" or where_iso == "G3:isolated_root":
            res = {"ok": True, "skipped": True, "line": f"記憶來回測試：略過（{here} 在隔離區 {where_iso}，這裡不讀也不寫）"}
        else:
            res = roundtrip(state, env=dict(e), home=home)
        emit(res, res["line"])
        return 0 if res["ok"] else 1
    if args.cmd == "reindex" and args.all:
        if where_iso or mem_notes.isolated(e):  # 不印任何專案名、不建任何索引
            emit({"ok": False, "isolated": True, "reason": where_iso, "rebuilt": []},
                 f"盲審、評測或暫存資料夾：記憶已隔離（{where_iso or 'G1'}），不讀也不寫。")
            return 3
        try:
            rebuilt = reindex_all(state, env=dict(e))
        except RegistryCorrupt as exc:
            emit({"ok": False, "registry_corrupt": True, "error": str(exc)}, f"失敗：{exc}")
            return 1
        emit({"ok": True, "rebuilt": rebuilt}, f"已重建索引：{'、'.join(rebuilt) if rebuilt else '（都已是最新）'}")
        return 0

    writing = (
        args.action not in ("status", "outbound-log")
        if args.cmd == "optional"
        else (args.cmd not in READ_CMDS)
    )
    status_v, proj, reason = resolve_project(here, explicit=args.project, state_dir=state, env=dict(e), home=home,
                                             auto_register=writing, writing=writing)
    if status_v == "isolated" or mem_notes.isolated(e):
        emit({"ok": not writing, "isolated": True, "reason": reason, "results": []},
             f"盲審、評測或暫存資料夾：記憶已隔離（{reason}），不讀也不寫。")
        return 3 if writing else 0
    if status_v == "registry_corrupt":
        emit({"ok": False, "registry_corrupt": True, "error": reason}, f"失敗：{reason}")
        return 1
    if status_v == "cross_domain":
        emit({"ok": False, "cross_domain": True, "error": reason, "results": []},
             f"跨領域：{reason}。工作與個人的記憶不互通，這裡不讀也不寫。")
        return 2
    if status_v != "ok" or proj is None:
        emit({"ok": False, "error": reason}, f"無法判斷專案：{reason}。可用 -p <專案代號> 指定。")
        return 2
    pid, domain = proj["project_id"], proj["domain"]

    sem_search_on = (
        args.cmd == "search"
        and mem_optional.load_config(state, pid)["semantic"]["enabled"] is True
    )
    if not sem_search_on and args.cmd in ("search", "context", "get", "supersede", "forget"):  # 後兩個要照索引裡那一筆的領域判斷能不能動
        with contextlib.suppress(OSError, ValueError, mem.sqlite3.Error):
            mem_notes.ensure_index(state, pid, domain=domain, env=dict(e))
    if args.cmd == "search":
        res = mem_search.search(state, pid, args.query, limit=args.limit, domain=domain, cross_project=args.cross_project,
                                kinds=set(args.kind) or None, include_sessions=not args.no_sessions, env=dict(e),
                                cwd=here, home=home)
    elif args.cmd == "context":
        res = mem_search.context(state, pid, args.doc_id, query=args.query, before=args.before, after=args.after,
                                 domain=domain, env=dict(e))
    elif args.cmd == "get":
        res = mem_search.get(state, pid, args.doc_id, max_bytes=args.max_bytes, domain=domain, env=dict(e))
    elif args.cmd in ("pitfall", "summary"):
        res = mem_notes.write_note(state, pid, args.cmd, args.text, title=args.title, tags=args.tag, session=args.session,
                                   written_by="user" if args.by_user else "agent", domain=domain, env=dict(e))
        if res.get("ok"):
            res["text"] = f"已記下 {res['id']}" + (f"〔{res['label']}〕" if res.get("label") else "")
    elif args.cmd == "decide":
        by_user = bool(args.user_said.strip())
        sup = [s.strip() for s in (args.supersedes if by_user else []) if s.strip()]  # 沒有使用者原話就不能讓舊決策失效
        # 要取代的舊決策必須是這個領域寫下的：專案改過領域後，新領域不能把舊領域的決策標成失效（找不到與別的領域同一句話）
        mine = {str(d["meta"].get("id")) for d in mem.list_decisions(state, pid)
                if mem_notes.same_domain(str(d["meta"].get("domain") or ""), domain)}
        lost = [s for s in sup if s not in mine]
        res = {"ok": False, "error": f"找不到要取代的決策 {'、'.join(lost)}（先用 list --kind decision 確認 ID）"} if lost else mem.decide(
            state, pid, title=args.title, why=args.why, revisit_when=args.revisit_when, body=args.body,
            domain=domain, decided_by="user" if by_user else "agent", supersedes=sup,
            source=("使用者原話：" + args.user_said.strip()) if by_user else "", env=dict(e))
        if res.get("ok"):
            res["text"] = (f"已記下決策 {res['id']}（{res['status']}）" if by_user else
                           f"已存成待確認 {res['id']}（proposed）：決策只有使用者拍板才算，請附 --user-said \"<使用者原話>\"")
    elif args.cmd == "supersede":
        res = mem_notes.supersede(state, pid, args.doc_id, by=args.by, reason=args.reason, undo=args.undo, domain=domain,
                                  env=dict(e))
        if res.get("ok"):
            res["text"] = f"{args.doc_id} 已{'恢復為現役' if args.undo else '標成已取代'}"
    elif args.cmd == "forget":
        res = mem_notes.forget(state, pid, args.doc_id, reason=args.reason, domain=domain, env=dict(e))
        if res.get("ok"):
            res["text"] = (f"{args.doc_id} 先前已經忘掉了，這次沒有動任何東西" if res.get("already") else
                           f"已忘掉 {args.doc_id}" + ("（真相檔已刪）" if res.get("deleted_file") else "（已從索引剔除，重建也不會回來）"))
    elif args.cmd == "backfill":
        key = args.session or str((mem_notes.pending_backfill(state, pid) or {}).get("key") or "")
        if key and not args.session and not mem_notes.session_rows(state, pid, key, domain):
            key = ""  # 上一場是別的領域收錄的（專案改過領域）：這裡補不了也略過不了，連場次代號都不印
        if not key:
            res = {"ok": True, "text": "沒有需要補摘要的對話。"}
        elif args.skip:
            done = mem_notes.dismiss_backfill(state, pid, key, domain=domain, env=dict(e))
            res = {"ok": True, "text": f"已略過 {key}，不再提醒。"} if done else {"ok": False, "error": f"找不到 {key} 的對話原文"}
        else:
            res = mem_notes.backfill_excerpt(state, pid, key, max_bytes=args.max_bytes, domain=domain, env=dict(e))
            if res.get("ok"):
                res["text"] = f"{res['text']}\n\n看完上面的節錄，寫一到三句摘要後執行：\n{res['next']}\n（不想補就跑 backfill --skip）"
    elif args.cmd == "list":
        rows = _list_rows(state, pid, args.kind, args.limit, domain, dict(e))
        res = {"ok": True, "results": rows, "text": "\n".join(
            f"{r['id']}｜{r['date']}｜{mem_search.KIND_LABELS.get(str(r['kind']), r['kind'])}｜{r['status']}｜{r['by']}｜{r['title']}"
            for r in rows) or "（沒有紀錄）"}
    elif args.cmd == "hot":
        text = mem_notes.render_start(state, pid, domain, env=dict(e))
        res = {"ok": True, "bytes": len(text.encode("utf-8")), "text": text or "（這個專案目前沒有可注入的內容）"}
    elif args.cmd == "reindex":
        out_r = mem.rebuild_index(state, pid, domain=domain, env=dict(e))
        res = {**out_r, "text": f"已重建 {pid} 的索引（{out_r.get('indexed')} 筆）"}
    elif args.cmd == "init":
        res = {"ok": True, "project": proj, "text": f"專案 {pid}（{proj.get('root') or '未記路徑'}）已登記，領域 {domain}"}
        mem_notes.ensure_index(state, pid, domain=domain, env=dict(e))
    elif args.cmd == "optional":
        res = _run_optional_cmd(args, state=state, pid=pid, domain=domain, here=here, env=dict(e), home=home)
    else:
        ap.print_help(stream)
        return 2
    if not res.get("ok", True):
        emit(res, f"失敗：{res.get('error') or res.get('reason') or '未知原因'}")
        return 1
    emit(res, str(res.get("text") or ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
