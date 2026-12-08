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

專案由目前資料夾判斷（已登記的專案根目錄，或 git 專案根目錄會自動登記）；也可以用 -p 指定。
盲審、評測與暫存資料夾裡不讀也不寫（mem_gate 的 G1、G3、G6）。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_gate
import mem_notes
import mem_search
import statedir
import status as status_mod

REGISTRY = "projects.json"
SELFCHECK_PROJECT = "omnikit-selfcheck"
READ_CMDS = frozenset({"search", "context", "get", "list", "hot"})
_ID_CLEAN_RE = re.compile(r"[^\w.-]+")


# ---------- 專案判斷與自動登記 ----------

def _registry_path(state_dir: Path) -> Path:
    return state_dir / "mem" / REGISTRY


def _load_registry(state_dir: Path) -> list[dict[str, str]]:
    with contextlib.suppress(OSError, ValueError):
        doc = json.loads(_registry_path(state_dir).read_text(encoding="utf-8-sig"))
        return [p for p in (doc.get("projects") or []) if isinstance(p, dict) and p.get("id") and p.get("path")]
    return []


def detect_root(cwd: Path, home: Path) -> Path | None:
    """找專案根目錄：linked worktree 對回主 repo；否則往上找 .git；都沒有時，資料夾本身有 AGENTS.md／CLAUDE.md 也算。"""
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
    """把專案根目錄記進 `<狀態目錄>/mem/projects.json`（文字檔）；同名不同路徑時在代號後面加 4 碼。"""
    base = _ID_CLEAN_RE.sub("-", root.name).strip("-.") or "project"
    root_norm = mem_gate._norm_real(root)
    with status_mod.status_lock(state_dir):
        known = mem_gate.registered_projects(state_dir, env=env)
        for p in known:
            with contextlib.suppress(OSError):
                if mem_gate._norm_real(p["root"]) == root_norm:
                    return p
        pid = base
        if any(p["project_id"].casefold() == pid.casefold() for p in known):
            pid = f"{base}-{hashlib.sha256(root_norm.encode('utf-8')).hexdigest()[:4]}"
        try:
            status_mod.validate_project_id(pid)
        except ValueError:
            return None
        rows = [*_load_registry(state_dir), {"id": pid, "path": str(root)}]
        mem._atomic_write_text(_registry_path(state_dir), json.dumps({"projects": rows}, ensure_ascii=False, indent=2) + "\n")
    return {"project_id": pid, "root": str(root), "domain": mem_gate.infer_domain(pid, str(root), env=env)}


def resolve_project(
    cwd: str | Path, *, explicit: str = "", state_dir: Path, env: dict[str, str] | None = None, home: Path | None = None,
    auto_register: bool = False,
) -> tuple[str, dict[str, str] | None, str]:
    """回傳 (狀態, 專案, 原因)。狀態：ok｜isolated（盲審、評測、暫存資料夾）｜unknown（不在任何專案裡）。"""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    if explicit:
        try:
            pid = status_mod.validate_project_id(explicit)
        except ValueError as exc:
            return "unknown", None, str(exc)
        # 指定了專案也要過隔離檢查：把 cwd 當成該專案的根目錄去跑同一套閘門，只看 G1、G3、G6
        probe = [{"project_id": pid, "root": str(cwd), "domain": "personal"}]
        allowed, reason, _ = mem_gate.should_inject({"cwd": str(cwd)}, env=e, state_dir=state_dir, home=h, projects=probe)
        if not allowed and reason.split(":")[0] in ("G1", "G3", "G6"):
            return "isolated", None, reason
        known = {p["project_id"].casefold(): p for p in mem_gate.registered_projects(state_dir, env=e)}
        hit = known.get(pid.casefold())
        if hit is not None:
            return "ok", hit, "explicit"
        pdir = mem.status_proj_dir(state_dir, pid)
        return "ok", {"project_id": pid, "root": "", "domain": mem_gate.infer_domain(pid, str(pdir), env=e)}, "explicit"
    allowed, reason, proj = mem_gate.should_inject({"cwd": str(cwd)}, env=e, state_dir=state_dir, home=h)
    if allowed and proj:
        return "ok", proj, reason
    if reason.split(":")[0] != "G5":
        return "isolated", None, reason
    if reason not in ("G5:outside_whitelisted_worktrees", "G5:main_repo_unregistered"):
        return "unknown", None, reason
    root = detect_root(Path(cwd), h)
    if root is None:
        return "unknown", None, "不在任何專案裡（找不到 .git、AGENTS.md 或 CLAUDE.md）"
    # 專案根目錄本身也不能落在隔離區
    probe = [{"project_id": "probe", "root": str(root), "domain": "personal"}]
    ok_root, root_reason, _ = mem_gate.should_inject({"cwd": str(root)}, env=e, state_dir=state_dir, home=h, projects=probe)
    if not ok_root:
        return "isolated", None, root_reason
    if not auto_register:
        return "unknown", None, f"這個專案還沒登記（{root}）；寫入任何一條記憶或跑 init 就會登記"
    proj = register_project(state_dir, root, env=e)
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
    """每個已登記的專案都要有索引：缺的、過期的補建。回傳這次重建了哪些專案。"""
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
    """寫一條測試記憶、換資料夾搜出來、刪掉，回傳一行結果。跑完不留測試資料。"""
    e = dict(os.environ if env is None else env)
    shim = shutil.which(mem_notes.COMMAND, path=str(e.get("PATH") or ""))
    run = runner or (_shim_runner(shim) if shim else _inprocess_runner(home))
    via = "自訂" if runner else (f"PATH 上的 {mem_notes.COMMAND}" if shim else f"PATH 上沒有 {mem_notes.COMMAND}，行程內測；指令退回 {mem_notes.base_command(e)}")
    if mem_notes.isolated(e):
        return {"ok": True, "skipped": True, "line": "記憶來回測試：略過（盲審或評測對話，記憶已隔離）"}
    e["OMNIKIT_STATE_DIR"] = str(state_dir)
    a = cwd_a or mem.ROOT

    def iso(where: Path) -> str:
        st, _, why = resolve_project(where, explicit=SELFCHECK_PROJECT, state_dir=state_dir, env=e, home=home)
        return why if st == "isolated" else ""

    # 第二個資料夾：呼叫端有指定就只用那個。沒指定時先用狀態目錄；狀態目錄落在隔離區（放在暫存區的試用、測試、CI）
    # 就依序改用第一個資料夾的上一層、它底下的 engine（都只拿來當搜尋時的所在位置，不會寫東西進去）。
    others = [cwd_b] if cwd_b else [state_dir, *(p for p in (a.parent, a / "engine") if p.is_dir())]
    why_a = iso(a)
    b = None if why_a else next((o for o in others if o != a and not iso(o)), None)
    if b is None:  # 兩個資料夾有一個落在隔離區（暫存、scratch）就測不了，照實說略過，不當成通過
        where, why = (a, why_a) if why_a else (others[0], iso(others[0]))
        return {"ok": True, "skipped": True, "line": f"記憶來回測試：略過（{where} 在隔離區 {why}，這裡不讀也不寫）"}
    b.mkdir(parents=True, exist_ok=True)
    token = "selfcheck" + uuid.uuid4().hex[:10]
    base = ["--state-dir", str(state_dir)]
    t0 = time.monotonic()
    steps: list[str] = []
    note_id = ""
    try:
        rc, out = run([*base, "pitfall", f"selfcheck roundtrip {token} (safe to delete)", "-p", SELFCHECK_PROJECT, "--json"], a, e)
        with contextlib.suppress(ValueError):
            note_id = str(json.loads(out.strip().splitlines()[-1]).get("id") or "") if out.strip() else ""
        if rc != 0 or not note_id:
            return {"ok": False, "line": f"記憶來回測試：失敗（寫入這一步，exit {rc}）：{out.strip()[:160]}"}
        steps.append("寫入")
        rc, out = run([*base, "search", token, "-p", SELFCHECK_PROJECT], b, e)
        if rc != 0 or note_id not in out:
            return {"ok": False, "line": f"記憶來回測試：失敗（換資料夾後搜不到，exit {rc}）：{out.strip()[:160]}"}
        steps.append("換資料夾搜到")
        rc, out = run([*base, "forget", note_id, "-p", SELFCHECK_PROJECT], a, e)
        if rc != 0:
            return {"ok": False, "line": f"記憶來回測試：失敗（忘掉這一步，exit {rc}）：{out.strip()[:160]}"}
        steps.append("忘掉")
        rc, out = run([*base, "search", token, "-p", SELFCHECK_PROJECT], b, e)
        if rc != 0 or note_id in out:
            return {"ok": False, "line": f"記憶來回測試：失敗（忘掉後還搜得到，exit {rc}）：{out.strip()[:160]}"}
        steps.append("搜不到")
    finally:
        _cleanup_selfcheck(state_dir)
    ms = int((time.monotonic() - t0) * 1000)
    return {"ok": True, "ms": ms, "line": f"記憶來回測試：通過（{'→'.join(steps)}；{ms} ms；{via}）", "on_path": bool(shim)}


def _cleanup_selfcheck(state_dir: Path) -> None:
    """只清健檢專案自己產生的檔案（逐檔刪除，不做遞迴刪除）。"""
    pdir = state_dir / "status" / SELFCHECK_PROJECT
    mdir = state_dir / "mem" / SELFCHECK_PROJECT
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
            if f.is_file() and (f.name.startswith(("index.sqlite", "hot.")) or f.name in ("forget.jsonl", "last-session.json")):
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
    return ap


def _list_rows(state_dir: Path, pid: str, kind: str, limit: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if kind in ("", "pitfall", "summary"):
        for n in mem_notes.list_notes(state_dir, pid, (kind,) if kind else None):
            m = n["meta"]
            rows.append({"id": m["id"], "kind": m.get("kind"), "date": str(m.get("valid_from") or "")[:10],
                         "status": m.get("status"), "by": m.get("decided_by"), "session": m.get("session") or "",
                         "title": m.get("title") or ""})
    if kind in ("", "decision"):
        for d in mem.list_decisions(state_dir, pid):
            m = d["meta"]
            rows.append({"id": m["id"], "kind": "decision", "date": str(m.get("valid_from") or "")[:10],
                         "status": m.get("status"), "by": m.get("decided_by"), "session": "", "title": m.get("title") or ""})
    rows.sort(key=lambda r: (r["date"], str(r["id"])), reverse=True)
    return rows[: max(1, limit)]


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
    here = Path(cwd) if cwd is not None else Path.cwd()
    as_json = bool(getattr(args, "json", False))

    def emit(obj: dict[str, Any], text: str = "") -> None:
        print(json.dumps(obj, ensure_ascii=False) if as_json or not text else text, file=stream)

    if args.cmd == "doctor":
        res = roundtrip(state, env=dict(e), home=home)
        emit(res, res["line"])
        return 0 if res["ok"] else 1
    if args.cmd == "reindex" and args.all:
        if mem_notes.isolated(e):
            emit({"ok": True, "isolated": True, "rebuilt": []}, "盲審或評測對話：記憶已隔離，不重建")
            return 0
        rebuilt = reindex_all(state, env=dict(e))
        emit({"ok": True, "rebuilt": rebuilt}, f"已重建索引：{'、'.join(rebuilt) if rebuilt else '（都已是最新）'}")
        return 0

    writing = args.cmd not in READ_CMDS
    status_v, proj, reason = resolve_project(here, explicit=args.project, state_dir=state, env=dict(e), home=home,
                                             auto_register=writing)
    if status_v == "isolated" or mem_notes.isolated(e):
        emit({"ok": not writing, "isolated": True, "reason": reason, "results": []},
             f"盲審、評測或暫存資料夾：記憶已隔離（{reason}），不讀也不寫。")
        return 3 if writing else 0
    if status_v != "ok" or proj is None:
        emit({"ok": False, "error": reason}, f"無法判斷專案：{reason}。可用 -p <專案代號> 指定。")
        return 2
    pid, domain = proj["project_id"], proj["domain"]

    if args.cmd in ("search", "context", "get"):
        with contextlib.suppress(OSError, ValueError, mem.sqlite3.Error):
            mem_notes.ensure_index(state, pid, domain=domain, env=dict(e))
    if args.cmd == "search":
        res = mem_search.search(state, pid, args.query, limit=args.limit, domain=domain, cross_project=args.cross_project,
                                kinds=set(args.kind) or None, include_sessions=not args.no_sessions, env=dict(e))
    elif args.cmd == "context":
        res = mem_search.context(state, pid, args.doc_id, query=args.query, before=args.before, after=args.after, env=dict(e))
    elif args.cmd == "get":
        res = mem_search.get(state, pid, args.doc_id, max_bytes=args.max_bytes, env=dict(e))
    elif args.cmd in ("pitfall", "summary"):
        res = mem_notes.write_note(state, pid, args.cmd, args.text, title=args.title, tags=args.tag, session=args.session,
                                   written_by="user" if args.by_user else "agent", domain=domain, env=dict(e))
        if res.get("ok"):
            res["text"] = f"已記下 {res['id']}" + (f"〔{res['label']}〕" if res.get("label") else "")
    elif args.cmd == "decide":
        by_user = bool(args.user_said.strip())
        res = mem.decide(state, pid, title=args.title, why=args.why, revisit_when=args.revisit_when, body=args.body,
                         domain=domain, decided_by="user" if by_user else "agent",
                         supersedes=args.supersedes if by_user else [],  # 沒有使用者原話就不能讓舊決策失效
                         source=("使用者原話：" + args.user_said.strip()) if by_user else "", env=dict(e))
        if res.get("ok"):
            res["text"] = (f"已記下決策 {res['id']}（{res['status']}）" if by_user else
                           f"已存成待確認 {res['id']}（proposed）：決策只有使用者拍板才算，請附 --user-said \"<使用者原話>\"")
    elif args.cmd == "supersede":
        res = mem_notes.supersede(state, pid, args.doc_id, by=args.by, reason=args.reason, undo=args.undo, env=dict(e))
        if res.get("ok"):
            res["text"] = f"{args.doc_id} 已{'恢復為現役' if args.undo else '標成已取代'}"
    elif args.cmd == "forget":
        res = mem_notes.forget(state, pid, args.doc_id, reason=args.reason, env=dict(e))
        if res.get("ok"):
            res["text"] = f"已忘掉 {args.doc_id}" + ("（真相檔已刪）" if res.get("deleted_file") else "（已從索引剔除，重建也不會回來）")
    elif args.cmd == "backfill":
        key = args.session or str((mem_notes.pending_backfill(state, pid) or {}).get("key") or "")
        if not key:
            res = {"ok": True, "text": "沒有需要補摘要的對話。"}
        elif args.skip:
            res = {"ok": mem_notes.dismiss_backfill(state, pid, key), "text": f"已略過 {key}，不再提醒。"}
        else:
            res = mem_notes.backfill_excerpt(state, pid, key, max_bytes=args.max_bytes, env=dict(e))
            if res.get("ok"):
                res["text"] = f"{res['text']}\n\n看完上面的節錄，寫一到三句摘要後執行：\n{res['next']}\n（不想補就跑 backfill --skip）"
    elif args.cmd == "list":
        rows = _list_rows(state, pid, args.kind, args.limit)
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
