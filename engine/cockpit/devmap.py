# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 開發地圖（Development Map）純唯讀資料投影核心（R3）。

定位與不變量：
- 100% 純唯讀、0 Token 確定性投影：不修改任何 repo、狀態庫或 SQLite（外部 DB 一律 ?mode=ro）。
- 與 UI／Port（:3780 或 :8765/map）完全解耦：輸出標準 devmap.json（schema_version 1 / contract_version "1.0"）。
- 複用既有真相源：snapshot.json v2.1、specs/S-*.md、NOW.md、t3.threads[]、git worktree、
  omnikit-mem、inbox.py considered、competitor_watch.py（OmniKeep）與 Floorplan 偵測。
- 盲審與記憶隔離：當 mem_notes.isolated(env) 或專案位於隔離區時，不讀記憶與私人 OmniKeep，
  且所有文字欄位經 mem.redact 去敏。
- 公開核心零硬編碼：不寫死任何個人專案名、帳號或路徑；缺 T3／OmniKeep 時自動優雅降級。

用法：
  uv run engine/cockpit/devmap.py --summary
  uv run engine/cockpit/devmap.py --json [--project <id>]
  uv run engine/cockpit/devmap.py --export-canvas --project <id>
  uv run engine/cockpit/devmap.py --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "engine" / "scripts"
for _p in (str(ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import inbox
import mem
import mem_gate
import mem_notes
import omnikit_mem
import status as status_mod

try:
    import competitor_watch
except ImportError:  # pragma: no cover - 若缺少 pyyaml 則優雅降級關閉廣度配對
    competitor_watch = None  # type: ignore[assignment]


SCHEMA_VERSION = 1
CONTRACT_VERSION = "1.0"

_UPHILL_RE = re.compile(r"上坡|\buphill\b", re.IGNORECASE)
_DOWNHILL_RE = re.compile(r"下坡|\bdownhill\b", re.IGNORECASE)
_PHASE_PREFIX_RE = re.compile(r"^([A-Za-z]+)(\d+)(?:[-_.:：]|$)")
_STALE_WT_SEGMENT_RE = re.compile(
    r"^(?:review-|verify-|scratch$|wt-|tmp[-_]|pr\d+-review)",
    re.IGNORECASE,
)
_SPEC_FENCE_RE = re.compile(r"```json[ \t]+omnikit-spec[ \t]*\r?\n([\s\S]*?)```")
_EXTERNAL_GATE_RE = re.compile(
    r"定案|拍板|決策|審批|吸收|等待|前提|確認|核准|瘦身線|外部|待定|未定",
    re.IGNORECASE,
)
_NO_DECISION_RE = re.compile(r"^(?:無|none|n/a|—|-|暫無|目前無)$", re.IGNORECASE)

VALID_BRANCH_KINDS = frozenset({"parallel", "breadth", "unblock"})
VALID_BRANCH_STATES = frozenset({"draft", "spawned", "deferred", "rejected"})

GitRunner = Callable[[Path, list[str]], tuple[int, str]]


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(OSError, ValueError):
                reconf(encoding="utf-8", errors="replace")


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _redact_clip(
    text: str | None,
    *,
    state_dir: Path,
    env: dict[str, str],
    limit: int = 160,
) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = " ".join(mem.redact(raw, state_dir=state_dir, env=env).split())  # 先遮再併行，理由同 memory_view._row
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _clamp_int(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, round(val)))


def _default_git_runner(cwd: Path, args: list[str]) -> tuple[int, str]:
    """純唯讀執行 git（強制 --no-optional-locks 與短逾時，不寫鎖）。"""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _default_state_dir(env: dict[str, str], home: Path) -> Path:
    override = str(env.get("OMNIKIT_STATE_DIR") or "").strip()
    if override:
        return Path(override)
    return home / ".omnikit"


# ---------- 1. 山丘位置推算（Hill Chart） ----------


def compute_hill_position(project: dict[str, Any]) -> dict[str, Any]:
    """確定性推算單一專案在 Hill Chart 上的位置（x 介於 5..95，50 為山頂分水嶺）。"""
    lane = str(project.get("lane") or "active")
    block_tier = str(project.get("block_tier") or "none")
    ms = project.get("milestone") or {}
    now = project.get("now") or {}
    prog = now.get("progress") or {}

    done = ms.get("milestones_done")
    total = ms.get("milestones_total")
    if not isinstance(done, int) or not isinstance(total, int) or total <= 0:
        done = prog.get("done") if isinstance(prog.get("done"), int) else None
        total = prog.get("total") if isinstance(prog.get("total"), int) else None
    ratio = (max(0, min(done, total)) / total) if (done is not None and total and total > 0) else None

    # 收集 NOW.md / milestone 明文標註
    explicit_corpus = " ".join(
        str(part or "")
        for part in (
            prog.get("summary"),
            ms.get("current_phase"),
            *(now.get("active_lines") or [])[:2],
        )
    )
    has_up = bool(_UPHILL_RE.search(explicit_corpus))
    has_down = bool(_DOWNHILL_RE.search(explicit_corpus))

    if has_up and not has_down:
        x = _clamp_int(14 + (ratio if ratio is not None else 0.35) * 32, 10, 46)
        return {"side": "uphill", "x": x, "source": "now_explicit", "reason": "NOW.md 明文標示上坡"}
    if has_down and not has_up:
        x = _clamp_int(56 + (ratio if ratio is not None else 0.5) * 38, 54, 94)
        return {"side": "downhill", "x": x, "source": "now_explicit", "reason": "NOW.md 明文標示下坡"}

    if ratio is not None:
        if ratio >= 1.0:
            return {"side": "downhill", "x": 94, "source": "spec_progress", "reason": "里程碑已完成"}
        t3_threads = (project.get("t3") or {}).get("threads") or []
        open_prs = sum(int(t.get("open_pr_count") or 0) for t in t3_threads if isinstance(t, dict))
        if ratio < 0.45 or (block_tier == "urgent_blocked" and open_prs == 0 and ratio < 0.65):
            x = _clamp_int(15 + (ratio / 0.5) * 30, 12, 46)
            return {
                "side": "uphill",
                "x": x,
                "source": "spec_progress",
                "reason": "進度前段或尚待定案，位於上坡探索期",
            }
        x = _clamp_int(54 + ((ratio - 0.45) / 0.55) * 38, 54, 92)
        return {
            "side": "downhill",
            "x": x,
            "source": "spec_progress",
            "reason": "已進入實作收尾期，位於下坡執行期",
        }

    if lane == "parked":
        return {"side": "uphill", "x": 12, "source": "lane_fallback", "reason": "暫停專案（無結構化進度）"}
    if lane == "ready_to_settle":
        return {"side": "downhill", "x": 88, "source": "lane_fallback", "reason": "待收尾專案"}
    return {"side": "uphill", "x": 22, "source": "lane_fallback", "reason": "無結構化進度，預設於上坡前段"}


# ---------- 2. Spec DAG、環檢測與 Ready Frontier ----------


def _parse_spec_raw_items(path: Path) -> tuple[str, list[dict[str, Any]]] | None:
    """從單一 specs/S-*.md 讀取 omnikit-spec 並保留選填 depends_on / hill 欄位。"""
    rel = path.name
    parsed = inbox.parse_spec_file(path, rel)
    if parsed["status"] != "ok" or parsed["total"] <= 0:
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    blocks = _SPEC_FENCE_RE.findall(raw)
    if len(blocks) != 1:
        return None
    try:
        doc = json.loads(blocks[0])
    except ValueError:
        return None
    raw_items = doc.get("items") or []
    merged: list[dict[str, Any]] = []
    for idx, norm in enumerate(parsed["items"]):
        src = raw_items[idx] if idx < len(raw_items) and isinstance(raw_items[idx], dict) else {}
        deps_raw = src.get("depends_on")
        deps: list[str] = []
        if isinstance(deps_raw, list):
            for d in deps_raw:
                ds = str(d or "").strip()
                if ds and ds not in deps:
                    deps.append(ds)
        hill_raw = str(src.get("hill") or "").strip().lower()
        hill = hill_raw if hill_raw in ("uphill", "downhill") else ("downhill" if norm["passes"] else "uphill")
        merged.append({
            "id": norm["id"],
            "title": norm["title"],
            "passes": bool(norm["passes"]),
            "evidence": norm.get("evidence"),
            "verified_by": norm.get("verified_by"),
            "depends_on": deps,
            "hill": hill,
        })
    return parsed["id"], merged


def _detect_cycles(node_ids: list[str], deps_map: dict[str, list[str]]) -> list[list[str]]:
    """三色 DFS 偵測依賴圖中的所有環（確保確定性排序且永不無窮迴圈）。"""
    id_set = set(node_ids)
    color: dict[str, int] = {nid: 0 for nid in node_ids}  # 0=未訪, 1=訪問中, 2=已完成
    stack: list[str] = []
    pos_in_stack: dict[str, int] = {}
    seen_canonical: set[tuple[str, ...]] = set()
    cycles: list[list[str]] = []

    def dfs(u: str) -> None:
        color[u] = 1
        pos_in_stack[u] = len(stack)
        stack.append(u)
        for dep in deps_map.get(u, []):
            if dep not in id_set:
                continue
            if color[dep] == 0:
                dfs(dep)
            elif color[dep] == 1:
                cyc = stack[pos_in_stack[dep] :]
                # 正規化環的起點以去重
                min_i = min(range(len(cyc)), key=lambda i: cyc[i])
                canon = tuple(cyc[min_i:] + cyc[:min_i])
                if canon not in seen_canonical:
                    seen_canonical.add(canon)
                    cycles.append(list(canon))
        stack.pop()
        pos_in_stack.pop(u, None)
        color[u] = 2

    for nid in node_ids:
        if color[nid] == 0:
            dfs(nid)
    return cycles


def _infer_phase_group(item_id: str) -> tuple[str, int] | None:
    m = _PHASE_PREFIX_RE.match(item_id.strip())
    if not m:
        return None
    return m.group(1).upper(), int(m.group(2))


def build_spec_spine(
    state_dir: Path,
    project_id: str,
    project: dict[str, Any],
    *,
    env: dict[str, str],
) -> dict[str, Any]:
    """建構單一專案的路徑脊柱（nodes + edges + ready_frontier + cycles）。"""
    ms = project.get("milestone") or {}
    active_spec_id = str(ms.get("active_spec_id") or "").strip() or None
    now = project.get("now") or {}
    source = str(ms.get("source") or "none")

    spec_items: list[dict[str, Any]] | None = None
    chosen_spec_id: str | None = None

    with contextlib.suppress(ValueError):
        pid = status_mod.validate_project_id(project_id)
        sdir = state_dir / "status" / pid / "specs"
        if sdir.is_dir():
            candidates: list[tuple[str, list[dict[str, Any]]]] = []
            for fp in sorted(sdir.glob("S-*.md")):
                res = _parse_spec_raw_items(fp)
                if res is not None:
                    candidates.append(res)
            if active_spec_id:
                for sid, items in candidates:
                    if sid == active_spec_id:
                        chosen_spec_id, spec_items = sid, items
                        break
            if spec_items is None and candidates:
                incomplete = [c for c in candidates if any(not it["passes"] for it in c[1])]
                chosen_spec_id, spec_items = incomplete[-1] if incomplete else candidates[-1]

    if spec_items is not None:
        node_ids = [it["id"] for it in spec_items]
        id_set = set(node_ids)
        has_explicit = any(it["depends_on"] for it in spec_items)
        edges: list[dict[str, str]] = []
        deps_map: dict[str, list[str]] = {nid: [] for nid in node_ids}
        missing_deps_map: dict[str, list[str]] = {nid: [] for nid in node_ids}

        if has_explicit:
            for it in spec_items:
                for dep in it["depends_on"]:
                    if dep in id_set:
                        deps_map[it["id"]].append(dep)
                        edges.append({"from": dep, "to": it["id"], "kind": "explicit"})
                    else:
                        missing_deps_map[it["id"]].append(dep)
        else:
            # 無顯式 depends_on 時，依波次前綴（如 W1-* -> W2-* -> W3-*）推導波次相依邊
            phase_groups: dict[tuple[str, int], list[str]] = {}
            for it in spec_items:
                pg = _infer_phase_group(it["id"])
                if pg is not None:
                    phase_groups.setdefault(pg, []).append(it["id"])
            by_prefix: dict[str, list[int]] = {}
            for pref, num in phase_groups:
                by_prefix.setdefault(pref, []).append(num)
            for pref, nums in by_prefix.items():
                nums.sort()
                for prev_n, cur_n in itertools.pairwise(nums):
                    prev_ids = phase_groups[(pref, prev_n)]
                    for cur_id in phase_groups[(pref, cur_n)]:
                        for prev_id in prev_ids:
                            deps_map[cur_id].append(prev_id)
                            edges.append({"from": prev_id, "to": cur_id, "kind": "phase_inferred"})

        cycles = _detect_cycles(node_ids, deps_map)
        in_cycle = {nid for cyc in cycles for nid in cyc}
        passed_set = {it["id"] for it in spec_items if it["passes"]}

        nodes_out: list[dict[str, Any]] = []
        ready_frontier: list[str] = []
        # 若既無顯式邊也無波次推導邊，避免全部未完成項一次都亮成 ready，只標註首個未完成項
        inferred_linear_only = not has_explicit and not edges
        linear_picked = False

        for it in spec_items:
            nid = it["id"]
            pg = _infer_phase_group(nid)
            group_label = f"{pg[0]}{pg[1]}" if pg else "SPEC"
            missing = missing_deps_map[nid]
            if it["passes"]:
                st = "done"
            elif nid in in_cycle or missing:
                st = "blocked"
            elif inferred_linear_only:
                if not linear_picked:
                    st = "ready"
                    ready_frontier.append(nid)
                    linear_picked = True
                else:
                    st = "blocked"
            elif all(dep in passed_set for dep in deps_map[nid]):
                st = "ready"
                ready_frontier.append(nid)
            else:
                st = "blocked"

            nodes_out.append({
                "id": nid,
                "title": _redact_clip(it["title"] or nid, state_dir=state_dir, env=env, limit=120),
                "group": group_label,
                "status": st,
                "hill": it["hill"],
                "depends_on": deps_map[nid],
                "missing_depends": missing,
                "evidence": _redact_clip(it.get("evidence"), state_dir=state_dir, env=env, limit=200) or None,
                "verified_by": _redact_clip(it.get("verified_by"), state_dir=state_dir, env=env, limit=80) or None,
            })

        return {
            "source": source if source in ("spec+now", "spec") else "spec",
            "active_spec_id": chosen_spec_id,
            "nodes": nodes_out,
            "edges": edges,
            "ready_frontier": ready_frontier,
            "cycles": cycles,
        }

    # 回退：投影 NOW.md 的 progress.steps
    steps = (now.get("progress") or {}).get("steps") or []
    nodes_out = []
    edges = []
    ready_frontier = []
    picked = False
    for idx, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            continue
        nid = f"NOW-{idx:02d}"
        is_done = bool(step.get("done"))
        if is_done:
            st = "done"
        elif not picked:
            st = "ready"
            ready_frontier.append(nid)
            picked = True
        else:
            st = "blocked"
        if idx > 1:
            edges.append({"from": f"NOW-{idx - 1:02d}", "to": nid, "kind": "phase_inferred"})
        nodes_out.append({
            "id": nid,
            "title": _redact_clip(step.get("text") or nid, state_dir=state_dir, env=env, limit=120),
            "group": "NOW",
            "status": st,
            "hill": "downhill" if is_done else "uphill",
            "depends_on": [f"NOW-{idx - 1:02d}"] if idx > 1 else [],
            "missing_depends": [],
            "evidence": None,
            "verified_by": None,
        })

    return {
        "source": "now" if nodes_out else "none",
        "active_spec_id": None,
        "nodes": nodes_out,
        "edges": edges,
        "ready_frontier": ready_frontier,
        "cycles": [],
    }


# ---------- 3. 平行拓撲：T3 對話樹 × Git Worktree × 同檔衝突預警 ----------


def _parse_worktree_porcelain(raw: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip():
            if cur.get("path"):
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            if cur.get("path"):
                entries.append(cur)
            cur = {"path": line[9:].strip(), "head": "", "branch": None, "detached": False, "bare": False}
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()[:12]
        elif line.startswith("branch "):
            ref = line[7:].strip()
            cur["branch"] = ref.removeprefix("refs/heads/")
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
    if cur.get("path"):
        entries.append(cur)
    return entries


def _parse_status_files(raw: str) -> list[str]:
    files: list[str] = []
    for line in raw.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"').replace("\\", "/")
        if path_part and path_part not in files:
            files.append(path_part)
    return files


def _is_stale_review_worktree(wt: dict[str, Any], dirty_count: int) -> bool:
    if dirty_count > 0 or not wt.get("detached"):
        return False
    parts = Path(str(wt.get("path") or "")).parts
    tail = parts[-3:] if len(parts) >= 3 else parts
    return any(_STALE_WT_SEGMENT_RE.search(seg) for seg in tail)


def collect_parallel_topology(
    project: dict[str, Any],
    *,
    state_dir: Path,
    env: dict[str, str],
    scan_worktrees: bool = True,
    git_runner: GitRunner = _default_git_runner,
) -> dict[str, Any]:
    """整合 T3 未結案對話樹、Git worktree 清單與跨 worktree 同檔修改衝突預警。"""
    t3_threads_raw = (project.get("t3") or {}).get("threads") or []
    threads_out: list[dict[str, Any]] = []
    for t in t3_threads_raw:
        if not isinstance(t, dict):
            continue
        if t.get("settled") or t.get("archived"):
            continue
        threads_out.append({
            "thread_id": str(t.get("thread_id") or ""),
            "parent_thread_id": t.get("parent_thread_id") or None,
            "title": _redact_clip(t.get("title") or "", state_dir=state_dir, env=env, limit=100),
            "status": str(t.get("status") or ""),
            "status_tag": str(t.get("status_tag") or ""),
            "is_mainline": bool(t.get("is_mainline")),
            "is_subagent": bool(t.get("is_subagent")),
            "model": str(t.get("model") or ""),
            "open_pr_count": int(t.get("open_pr_count") or 0),
            "link": str(t.get("link") or t.get("app_link") or ""),
        })

    active_wts: list[dict[str, Any]] = []
    stale_count = 0
    scan_errors = 0
    file_owners: dict[str, list[str]] = {}

    proj_path_raw = str(project.get("path") or "").strip()
    proj_path = Path(proj_path_raw) if proj_path_raw else None
    has_local_dir = bool(proj_path is not None and proj_path.is_dir())
    if not has_local_dir:
        wt_scan_status = "unavailable"
    elif not scan_worktrees:
        wt_scan_status = "skipped"
    else:
        assert proj_path is not None
        rc, out = git_runner(proj_path, ["worktree", "list", "--porcelain"])
        if rc == 0 and out.strip():
            wt_entries = [wt for wt in _parse_worktree_porcelain(out) if not wt.get("bare")]

            def _scan_one(wt: dict[str, Any]) -> tuple[bool, list[str]]:
                wt_p = Path(wt["path"])
                if not wt_p.is_dir():
                    return False, []
                src_rc, src_out = git_runner(wt_p, ["status", "--porcelain"])
                if src_rc != 0:
                    return False, []
                return True, _parse_status_files(src_out)

            if git_runner is _default_git_runner and len(wt_entries) > 4:
                with ThreadPoolExecutor(max_workers=min(8, len(wt_entries))) as pool:
                    scanned_per_wt = list(pool.map(_scan_one, wt_entries))
            else:
                scanned_per_wt = [_scan_one(wt) for wt in wt_entries]

            for wt, (status_ok, changed) in zip(wt_entries, scanned_per_wt, strict=True):
                wt_path = Path(wt["path"])
                if not status_ok:
                    scan_errors += 1
                is_stale = status_ok and _is_stale_review_worktree(wt, len(changed))
                if is_stale:
                    stale_count += 1
                    continue
                label = str(wt.get("branch") or wt_path.name)
                for rel_f in changed:
                    owners = file_owners.setdefault(rel_f, [])
                    if label not in owners:
                        owners.append(label)
                active_wts.append({
                    "path": wt_path.as_posix(),
                    "branch": wt.get("branch"),
                    "head": wt.get("head") or "",
                    "detached": bool(wt.get("detached")),
                    "dirty_count": len(changed),
                    "changed_files": changed[:20],
                    "status_ok": status_ok,
                    "is_stale_review": False,
                })
            wt_scan_status = "partial_error" if scan_errors > 0 else "ok"
        elif (proj_path / ".git").exists():
            wt_scan_status = "error"
            scan_errors = 1
        else:
            wt_scan_status = "unavailable"

    file_conflicts = [
        {"file": rel_f, "worktrees": sorted(owners)}
        for rel_f, owners in sorted(file_owners.items())
        if len(owners) >= 2
    ]
    return {
        "threads": threads_out,
        "worktrees": active_wts,
        "stale_worktrees_count": stale_count,
        "file_conflicts": file_conflicts,
        "worktree_scan_status": wt_scan_status,
        "worktree_scan_errors": scan_errors,
    }


# ---------- 4. 深度因果層：記憶決策、踩坑、Considered 與 Floorplan ----------


def _detect_floorplan(project_path: str) -> dict[str, Any]:
    if not project_path:
        return {"available": False, "path": None}
    cand = Path(project_path) / "engine" / "site" / "map.html"
    if cand.is_file():
        return {"available": True, "path": cand.as_posix()}
    return {"available": False, "path": None}


def collect_project_depth(
    state_dir: Path,
    project_id: str,
    project: dict[str, Any],
    *,
    env: dict[str, str],
    home: Path,
) -> dict[str, Any]:
    """純唯讀投影專案的因果記憶（有效決策＋踩坑）、considered 與 Floorplan 偵測。"""
    floorplan = _detect_floorplan(str(project.get("path") or ""))
    proj_root = str(project.get("path") or "").strip()

    is_iso = mem_notes.isolated(env)
    if not is_iso and proj_root:
        with contextlib.suppress(OSError, ValueError):
            is_iso = bool(omnikit_mem.isolation_reason(proj_root, state_dir=state_dir, env=env, home=home))

    if is_iso:
        return {
            "isolated": True,
            "decisions": [],
            "pitfalls": [],
            "considered": [],
            "floorplan": floorplan,
        }

    decisions_out: list[dict[str, Any]] = []
    pitfalls_out: list[dict[str, Any]] = []
    considered_out: list[dict[str, Any]] = []

    with contextlib.suppress(ValueError, OSError):
        pid = status_mod.validate_project_id(project_id)
        known = {str(p.get("project_id") or "").casefold(): p for p in mem_gate.registered_projects(state_dir, env=env)}
        reg = known.get(pid.casefold())
        domain = str((reg or {}).get("domain") or "") or mem_notes.proj_domain_of(state_dir, pid, "", env=env)
        forgotten = mem.load_forgotten(state_dir, pid)

        for d in mem.list_decisions(state_dir, pid):
            meta = d.get("meta") or {}
            did = str(meta.get("id") or "")
            if not did or did in forgotten or not mem_notes.in_domain(meta, domain):
                continue
            status_val = str(meta.get("status") or "active").strip().lower()
            if status_val == "active" and meta.get("invalid_at"):
                status_val = "superseded"
            if status_val != "active":
                continue
            decisions_out.append({
                "id": did,
                "date": str(meta.get("valid_from") or "")[:10],
                "title": _redact_clip(meta.get("title") or did, state_dir=state_dir, env=env, limit=120),
                "status": status_val,
                "revisit_when": _redact_clip(meta.get("revisit_when") or "", state_dir=state_dir, env=env, limit=120) or None,
            })

        for n in mem_notes.list_notes(state_dir, pid):
            meta = n.get("meta") or {}
            if str(meta.get("kind") or "") != "pitfall":
                continue
            nid = str(meta.get("id") or "")
            if not nid or nid in forgotten or not mem_notes.in_domain(meta, domain):
                continue
            if str(meta.get("status") or "active").strip().lower() != "active" or meta.get("invalid_at"):
                continue
            pitfalls_out.append({
                "id": nid,
                "date": str(meta.get("valid_from") or "")[:10],
                "title": _redact_clip(meta.get("title") or n.get("body") or nid, state_dir=state_dir, env=env, limit=120),
            })

        decisions_out.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
        pitfalls_out.sort(key=lambda r: (r["date"], r["id"]), reverse=True)

        cons = inbox.collect_project_considered(state_dir, pid)
        if cons.get("status") == "ok":
            for it in cons.get("items") or []:
                if it.get("state") == "open":
                    considered_out.append({
                        "id": str(it.get("id") or ""),
                        "date": str(it.get("date") or ""),
                        "text": _redact_clip(it.get("text") or "", state_dir=state_dir, env=env, limit=140),
                        "reason": _redact_clip(it.get("reason") or "", state_dir=state_dir, env=env, limit=120) or None,
                        "revisit_when": _redact_clip(it.get("revisit_when") or "", state_dir=state_dir, env=env, limit=120) or None,
                        "state": "open",
                    })

    return {
        "isolated": False,
        "decisions": decisions_out[:12],
        "pitfalls": pitfalls_out[:8],
        "considered": considered_out[:12],
        "floorplan": floorplan,
    }


# ---------- 5. 廣度探索軌：AI 草稿分支（devmap-branches.jsonl）＋ OmniKeep 配對 ----------


def load_ai_branches(
    state_dir: Path,
    project_id: str,
    *,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    """唯讀讀取 ~/.omnikit/status/<pid>/devmap-branches.jsonl（append-last-wins，壞行安全跳過）。"""
    try:
        pid = status_mod.validate_project_id(project_id)
    except ValueError:
        return []
    path = state_dir / "status" / pid / "devmap-branches.jsonl"
    if not path.is_file():
        return []
    by_id: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        title = _redact_clip(obj.get("title") or "", state_dir=state_dir, env=env, limit=120)
        if not title:
            continue
        bid = str(obj.get("id") or "").strip() or hashlib.sha1(f"{pid}:{title}".encode()).hexdigest()[:10]
        kind = str(obj.get("kind") or "breadth").strip().lower()
        if kind not in VALID_BRANCH_KINDS:
            kind = "breadth"
        st = str(obj.get("state") or "draft").strip().lower()
        if st not in VALID_BRANCH_STATES:
            st = "draft"
        deps = [str(d).strip() for d in (obj.get("depends_on") or []) if str(d).strip()] if isinstance(obj.get("depends_on"), list) else []
        why = _redact_clip(obj.get("why") or "", state_dir=state_dir, env=env, limit=180)
        by_id[bid] = {
            "id": bid,
            "title": title,
            "why": why,
            "kind": kind,
            "state": st,
            "depends_on": deps,
            "created_at": str(obj.get("created_at") or "")[:19],
            "prompt_seed": f"針對 {pid} 推進候選分支「{title}」：{why or '請先對齊驗收範圍並開獨立 Worktree 執行'}",
        }
    out = list(by_id.values())
    out.sort(key=lambda r: (r["state"] != "draft", r["created_at"], r["id"]))
    return out


def _collect_breadth_index(
    state_dir: Path,
    *,
    env: dict[str, str],
    home: Path,
    omnikeep_db: Path | None = None,
    days: int = 7,
) -> tuple[str, dict[str, list[dict[str, Any]]], dict[str, int] | None]:
    """單次唯讀掃描 OmniKeep 並依專案分組，供全專案共吃（O(1) DB 讀取）。"""
    if mem_notes.isolated(env):
        return "isolated", {}, None
    if competitor_watch is None:
        return "unavailable", {}, None

    watch_cfg = competitor_watch.load_watch_config(state_dir / "watch.yaml")
    db_path = omnikeep_db if omnikeep_db is not None else competitor_watch.resolve_db_path(
        str(env.get("OMNIKEEP_DB") or ""),
        watch_cfg,
    )
    if db_path is None or not db_path.is_file():
        return "unavailable", {}, None

    ledger_stats: dict[str, int] | None = None
    led_p = db_path.parent / "internalized_ledger.jsonl"
    if led_p.is_file():
        # 僅讀取 ledger 統計，避免重複開啟 omnikeep.db
        ok_inbox = inbox.collect_omnikeep_inbox(
            db_path=led_p.parent / "__ledger_only__",
            ledger_path=led_p,
            home=home,
            env=env,
            limit=1,
        )
        if ok_inbox.get("status") == "ok":
            disp = ok_inbox.get("ledger_by_disposition") or {}
            ledger_stats = {
                "internalized": int(disp.get("internalized") or 0),
                "dismissed": int(disp.get("dismissed") or 0),
            }

    try:
        status_dir = state_dir / "status"
        local_dir = state_dir / "local-status"
        extra = [local_dir] if local_dir.is_dir() else []
        projects = competitor_watch.load_project_profiles(status_dir, extra_status_dirs=extra, watch_cfg=watch_cfg)
        roster = competitor_watch.load_roster_tools(ROOT / "data")
        items = competitor_watch.fetch_recent_items(db_path, days=days, include_radar=False, since_iso="")
        packet = competitor_watch.build_scan_packet(items, roster, projects, days=days, max_deep=5, verify_gh=False)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
        return "error", {}, ledger_stats

    by_proj_raw = packet.get("by_project") or {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for pname, entries in by_proj_raw.items():
        if not isinstance(entries, list):
            continue
        cleaned_list: list[dict[str, Any]] = []
        for e in entries[:6]:
            title = _redact_clip(e.get("title") or "", state_dir=state_dir, env=env, limit=100)
            eid = str(e.get("id") or "")
            lenses = [str(lv) for lv in (e.get("intent_lenses") or []) if lv]
            repos = [str(rp) for rp in (e.get("repos") or []) if rp]
            cleaned_list.append({
                "id": eid,
                "title": title,
                "score": int(e.get("score") or 0),
                "lenses": lenses,
                "repos": repos[:4],
                "fast_track": bool(e.get("fast_track")),
                "prompt_seed": f"針對 {pname} 結合外部靈感 [{eid}]「{title}」評估是否納入下一步開發",
            })
        grouped[pname.casefold()] = cleaned_list
    return "ok", grouped, ledger_stats


# ---------- 5.5 前提核實與可先推進項目判定（防僅依 depends_on 誤報可開始） ----------


def assess_project_readiness(
    proj: dict[str, Any],
    spine: dict[str, Any],
    parallel: dict[str, Any],
    depth: dict[str, Any],
    breadth: dict[str, Any],
    *,
    state_dir: Path,
    env: dict[str, str],
) -> dict[str, Any]:
    """純唯讀評估前沿節點是否仍有未核實外部前提，並列出不卡前提可先推進的工作。"""
    lane = str(proj.get("lane") or "active")
    block_tier = str(proj.get("block_tier") or "none")
    now = proj.get("now") or {}

    block_reasons = [
        _redact_clip(r, state_dir=state_dir, env=env, limit=140)
        for r in (proj.get("block_reasons") or [])
        if str(r or "").strip()
    ]
    pending_decisions: list[str] = []
    for raw_dec in (now.get("decisions") or []):
        cleaned = _redact_clip(raw_dec, state_dir=state_dir, env=env, limit=140)
        if cleaned and not _NO_DECISION_RE.match(cleaned):
            pending_decisions.append(cleaned)

    open_critiques: list[str] = []
    for c in (now.get("critiques") or []):
        if isinstance(c, dict) and not c.get("done"):
            txt = _redact_clip(c.get("text") or c.get("symptom") or "", state_dir=state_dir, env=env, limit=140)
            if txt:
                open_critiques.append(txt)

    next_act = now.get("next_action") if isinstance(now.get("next_action"), dict) else {}
    next_owner = str(next_act.get("owner") or "").strip() or None
    next_text = _redact_clip(next_act.get("text") or "", state_dir=state_dir, env=env, limit=140)

    conflicts = parallel.get("file_conflicts") or []
    wt_scan_status = str(parallel.get("worktree_scan_status") or "ok")
    wt_unverified = wt_scan_status in ("skipped", "partial_error", "error")
    nodes_by_id = {str(n["id"]): n for n in (spine.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
    frontier_ids = [str(fid) for fid in (spine.get("ready_frontier") or [])]

    frontier_checks: list[dict[str, Any]] = []
    for fid in frontier_ids:
        node = nodes_by_id.get(fid) or {}
        title = str(node.get("title") or fid)
        reasons: list[str] = []
        if lane == "blocked_on_me" or block_tier == "urgent_blocked":
            reasons.append("專案處於等待決定或緊急阻塞狀態")
        if pending_decisions:
            reasons.append(f"NOW.md 尚有 {len(pending_decisions)} 件待使用者決定")
        if block_reasons:
            reasons.append(f"存在阻塞訊號：{block_reasons[0]}")
        if conflicts:
            reasons.append(f"存在 {len(conflicts)} 項多 Worktree 同檔修改衝突")
        if wt_unverified:
            wt_msg = "尚未掃描 Worktree 衝突" if wt_scan_status == "skipped" else "部分 Worktree 狀態掃描失敗"
            reasons.append(f"{wt_msg}，無法確認零同檔衝突")
        if next_owner == "user":
            reasons.append("NOW.md 下一步球權目前標示在使用者")
        if _EXTERNAL_GATE_RE.search(title):
            reasons.append("驗收文字含外部前提或定案條件，結構化相依無法自動證明已齊備")
        if spine.get("source") not in ("spec", "spec+now"):
            reasons.append("僅依 NOW.md 步驟推估，缺乏結構化規格相依契約")
        frontier_checks.append({
            "node_id": fid,
            "title": title,
            "status": "needs_confirmation" if reasons else "ready_for_review",
            "reasons": reasons,
        })

    # 盤點不卡上述外部前提、現在就能先推進的工作
    can_do_now: list[dict[str, str]] = []
    conflict_branches = {
        str(wt_name)
        for cf in conflicts
        for wt_name in (cf.get("worktrees") or [])
    }
    for fc in frontier_checks:
        if fc["status"] == "ready_for_review":
            can_do_now.append({
                "kind": "frontier",
                "label": fc["node_id"],
                "detail": fc["title"],
            })
    for th in (parallel.get("threads") or []):
        if len(can_do_now) >= 6:
            break
        st = str(th.get("status") or "").lower()
        tag = str(th.get("status_tag") or "")
        if st in ("running", "working") and "等" not in tag and "卡" not in tag:
            can_do_now.append({
                "kind": "thread",
                "label": str(th.get("title") or th.get("thread_id") or "活躍對話"),
                "detail": f"進行中對話（PR {int(th.get('open_pr_count') or 0)}）",
            })
    # 活躍且已通過 status 掃描的無衝突分支優先於乾淨舊分支；掃描失敗的 worktree 絕不誤列為可先做
    candidate_wts = [
        wt
        for wt in (parallel.get("worktrees") or [])
        if wt.get("status_ok", True)
        and str(wt.get("branch") or "").strip() not in ("", "main", "master")
        and str(wt.get("branch") or "").strip() not in conflict_branches
    ]
    candidate_wts.sort(key=lambda w: (int(w.get("dirty_count") or 0) == 0, str(w.get("branch") or "")))
    for wt in candidate_wts:
        if len(can_do_now) >= 6:
            break
        branch = str(wt.get("branch") or "").strip()
        dirty = int(wt.get("dirty_count") or 0)
        can_do_now.append({
            "kind": "worktree",
            "label": branch,
            "detail": f"無同檔衝突的活躍分支（{dirty} 檔變更）" if dirty else "無同檔衝突的獨立工作樹分支",
        })
    if not depth.get("isolated"):
        for br in (breadth.get("ai_branches") or []):
            if len(can_do_now) >= 6:
                break
            if br.get("state") == "draft":
                can_do_now.append({
                    "kind": "branch_draft",
                    "label": str(br.get("title") or br.get("id") or ""),
                    "detail": str(br.get("why") or "候選平行／廣度草稿，可先評估"),
                })

    external_check_needed = bool(
        any(fc["status"] == "needs_confirmation" for fc in frontier_checks)
        or pending_decisions
        or block_reasons
        or conflicts
        or wt_unverified
    )
    return {
        "external_check_needed": external_check_needed,
        "worktree_scan_status": wt_scan_status,
        "block_reasons": block_reasons[:6],
        "pending_decisions": pending_decisions[:8],
        "open_critiques": open_critiques[:6],
        "next_owner": next_owner,
        "next_text": next_text,
        "frontier_checks": frontier_checks,
        "can_do_now": can_do_now[:6],
    }


# ---------- 6. 主入口：投影完整 devmap.json ----------


def build_devmap(
    snapshot: dict[str, Any],
    *,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
    project_filter: str | None = None,
    scan_worktrees: bool = True,
    include_breadth: bool = True,
    omnikeep_db: Path | None = None,
    breadth_days: int = 7,
    git_runner: GitRunner = _default_git_runner,
) -> dict[str, Any]:
    """由既有 snapshot.json dict 純唯讀投影完整四層開發地圖（schema_version 1）。"""
    eff_env = dict(os.environ if env is None else env)
    eff_home = home if home is not None else Path.home()
    eff_state = state_dir if state_dir is not None else _default_state_dir(eff_env, eff_home)

    raw_projects = [p for p in (snapshot.get("projects") or []) if isinstance(p, dict) and p.get("id")]
    if project_filter:
        pf = project_filter.strip().casefold()
        raw_projects = [p for p in raw_projects if str(p.get("id") or "").casefold() == pf]

    if include_breadth:
        ok_status, breadth_by_proj, ledger_stats = _collect_breadth_index(
            eff_state,
            env=eff_env,
            home=eff_home,
            omnikeep_db=omnikeep_db,
            days=breadth_days,
        )
    else:
        ok_status, breadth_by_proj, ledger_stats = "unavailable", {}, None

    projects_out: dict[str, dict[str, Any]] = {}
    hill_chart: list[dict[str, Any]] = []
    focus_queue: list[dict[str, Any]] = []

    has_t3 = False
    has_floorplan = False
    any_mem_isolated = mem_notes.isolated(eff_env)
    uphill_cnt = downhill_cnt = blocked_cnt = active_threads_total = open_prs_total = 0

    for proj in raw_projects:
        pid = str(proj["id"])
        name = str(proj.get("name") or pid)
        lane = str(proj.get("lane") or "active")
        block_tier = str(proj.get("block_tier") or "none")
        ms = proj.get("milestone") or {}

        if (proj.get("t3") or {}).get("available"):
            has_t3 = True

        hill = compute_hill_position(proj)
        if hill["side"] == "uphill":
            uphill_cnt += 1
        else:
            downhill_cnt += 1

        spine = build_spec_spine(eff_state, pid, proj, env=eff_env)
        parallel = collect_parallel_topology(
            proj,
            state_dir=eff_state,
            env=eff_env,
            scan_worktrees=scan_worktrees,
            git_runner=git_runner,
        )
        depth = collect_project_depth(eff_state, pid, proj, env=eff_env, home=eff_home)
        if depth["isolated"]:
            any_mem_isolated = True
        if (depth.get("floorplan") or {}).get("available"):
            has_floorplan = True

        ai_branches = [] if depth["isolated"] else load_ai_branches(eff_state, pid, env=eff_env)
        matches = [] if depth["isolated"] else breadth_by_proj.get(pid.casefold(), [])
        proj_ok_status = "isolated" if depth["isolated"] else ok_status

        proj_threads = len(parallel["threads"])
        proj_prs = sum(int(t.get("open_pr_count") or 0) for t in parallel["threads"])
        active_threads_total += proj_threads
        open_prs_total += proj_prs

        done = ms.get("milestones_done")
        total = ms.get("milestones_total")
        pct = ms.get("pct")

        hill_entry = {
            "project_id": pid,
            "name": name,
            "lane": lane,
            "block_tier": block_tier,
            "side": hill["side"],
            "x": hill["x"],
            "reason": hill["reason"],
            "done": done,
            "total": total,
            "pct": pct,
            "active_threads": proj_threads,
            "open_prs": proj_prs,
        }
        hill_chart.append(hill_entry)

        if lane == "blocked_on_me" or block_tier == "urgent_blocked":
            blocked_cnt += 1
            reasons = [str(r) for r in (proj.get("block_reasons") or []) if r]
            summary_txt = reasons[0] if reasons else str(ms.get("next_milestone") or ms.get("current_phase") or "")
            focus_queue.append({
                "project_id": pid,
                "name": name,
                "lane": lane,
                "block_tier": block_tier,
                "hill_side": hill["side"],
                "hill_x": hill["x"],
                "phase": _redact_clip(ms.get("current_phase") or "", state_dir=eff_state, env=eff_env, limit=80),
                "done": done,
                "total": total,
                "summary": _redact_clip(summary_txt, state_dir=eff_state, env=eff_env, limit=140),
                "primary_t3_url": str(proj.get("primary_t3_url") or ""),
            })

        breadth_obj = {
            "omnikeep_status": proj_ok_status,
            "omnikeep_matches": matches,
            "ai_branches": ai_branches,
            "ledger_stats": None if depth["isolated"] else ledger_stats,
        }
        readiness = assess_project_readiness(
            proj,
            spine,
            parallel,
            depth,
            breadth_obj,
            state_dir=eff_state,
            env=eff_env,
        )
        head_short = ""
        for wt in parallel.get("worktrees") or []:
            if wt.get("branch") in ("main", "master") and wt.get("head"):
                head_short = f"{wt['branch']} · {str(wt['head'])[:7]}"
                break
        if not head_short and (parallel.get("worktrees") or []):
            wt0 = parallel["worktrees"][0]
            if wt0.get("head"):
                b0 = wt0.get("branch") or "HEAD"
                head_short = f"{b0} · {str(wt0['head'])[:7]}"

        projects_out[pid] = {
            "meta": {
                "id": pid,
                "name": name,
                "path": str(proj.get("path") or ""),
                "lane": lane,
                "block_tier": block_tier,
                "primary_t3_url": str(proj.get("primary_t3_url") or ""),
                "stale": bool(proj.get("stale")),
                "git_head": head_short,
            },
            "hill": hill,
            "spine": spine,
            "parallel": parallel,
            "depth": depth,
            "breadth": breadth_obj,
            "readiness": readiness,
        }

    # Zoom 0 焦點排序：上坡高風險優先，其次進度較低者
    focus_queue.sort(key=lambda r: (r["hill_side"] != "uphill", r["hill_x"], r["project_id"].casefold()))
    hill_chart.sort(key=lambda r: (r["x"], r["project_id"].casefold()))

    return {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "generated_at": _iso_now(),
        "capabilities": {
            "has_t3": has_t3,
            "has_omnikeep": ok_status == "ok",
            "has_floorplan": has_floorplan,
            "memory_isolated": any_mem_isolated,
        },
        "zoom0": {
            "counts": {
                "total": len(projects_out),
                "blocked": blocked_cnt,
                "uphill": uphill_cnt,
                "downhill": downhill_cnt,
                "active_threads": active_threads_total,
                "open_prs": open_prs_total,
            },
            "focus_queue": focus_queue,
            "hill_chart": hill_chart,
        },
        "projects": projects_out,
    }


def load_snapshot_file(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "cockpit" / "snapshot.json"
    if not path.is_file():
        return {"schema_version": 2, "contract_version": "2.1", "projects": []}
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else {"projects": []}
    except (OSError, ValueError):
        return {"projects": []}


# ---------- 7. R2 開放格式匯出：JSON Canvas 1.0 (MIT) ----------


def export_json_canvas(project_map: dict[str, Any]) -> dict[str, Any]:
    """將單專案開發地圖投影為標準 JSON Canvas 1.0（{nodes, edges}），零私有格式鎖定。"""
    meta = project_map.get("meta") or {}
    pid = str(meta.get("id") or "project")
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    # 三個水平分層群組
    breadth = project_map.get("breadth") or {}
    spine = project_map.get("spine") or {}
    parallel = project_map.get("parallel") or {}

    breadth_items = [
        *(("idea", it) for it in (breadth.get("omnikeep_matches") or [])[:4]),
        *(("branch", it) for it in (breadth.get("ai_branches") or [])[:4]),
    ]
    spine_nodes = spine.get("nodes") or []
    threads = parallel.get("threads") or []

    nodes.append({"id": "grp-breadth", "type": "group", "x": 0, "y": 0, "width": 1120, "height": 200, "label": f"{pid} · 廣度探索軌"})
    nodes.append({"id": "grp-spine", "type": "group", "x": 0, "y": 240, "width": 1120, "height": 220, "label": f"{pid} · 路徑脊柱與 Ready Frontier"})
    nodes.append({"id": "grp-parallel", "type": "group", "x": 0, "y": 500, "width": 1120, "height": 200, "label": f"{pid} · 平行開發拓撲"})

    for idx, (kind, it) in enumerate(breadth_items):
        cid = f"b-{idx}-{it.get('id', idx)}"
        prefix = "AI 分支" if kind == "branch" else "廣度靈感"
        nodes.append({
            "id": cid,
            "type": "text",
            "x": 20 + idx * 270,
            "y": 40,
            "width": 250,
            "height": 130,
            "color": "5" if kind == "branch" else "6",
            "text": f"**[{prefix}]** {it.get('title', '')}",
        })

    spine_id_map: dict[str, str] = {}
    status_color = {"done": "4", "ready": "4", "in_progress": "3", "blocked": "1"}
    for idx, n in enumerate(spine_nodes):
        cid = f"s-{n['id']}"
        spine_id_map[str(n["id"])] = cid
        nodes.append({
            "id": cid,
            "type": "text",
            "x": 20 + idx * 240,
            "y": 285,
            "width": 215,
            "height": 140,
            "color": status_color.get(str(n.get("status") or ""), "2"),
            "text": f"**{n['id']}**（{n.get('status')}）\n{n.get('title', '')}",
        })
    for idx, e in enumerate(spine.get("edges") or []):
        fn = spine_id_map.get(str(e.get("from") or ""))
        tn = spine_id_map.get(str(e.get("to") or ""))
        if fn and tn:
            edges.append({"id": f"se-{idx}", "fromNode": fn, "toNode": tn, "label": str(e.get("kind") or "")})

    thread_id_map: dict[str, str] = {}
    for idx, t in enumerate(threads[:6]):
        tid = str(t.get("thread_id") or idx)
        cid = f"t-{idx}"
        thread_id_map[tid] = cid
        nodes.append({
            "id": cid,
            "type": "text",
            "x": 20 + idx * 270,
            "y": 540,
            "width": 250,
            "height": 130,
            "color": "3" if t.get("is_mainline") else "2",
            "text": f"**{t.get('title', '')}**\nstatus: {t.get('status', '')} / PR: {t.get('open_pr_count', 0)}",
        })
    for idx, t in enumerate(threads[:6]):
        parent = str(t.get("parent_thread_id") or "")
        tid = str(t.get("thread_id") or "")
        if parent and parent in thread_id_map and tid in thread_id_map:
            edges.append({"id": f"te-{idx}", "fromNode": thread_id_map[parent], "toNode": thread_id_map[tid], "label": "sub"})

    return {"nodes": nodes, "edges": edges}


# ---------- 8. 人眼友善摘要輸出與 --selftest ----------


def render_summary(devmap: dict[str, Any]) -> str:
    z0 = devmap["zoom0"]
    c = z0["counts"]
    caps = devmap["capabilities"]
    lines = [
        f"OmniKit 開發地圖投影（contract {devmap['contract_version']}｜{devmap['generated_at']}）",
        (
            f"能力偵測：T3={'開' if caps['has_t3'] else '關'}｜OmniKeep={'開' if caps['has_omnikeep'] else '關'}"
            f"｜Floorplan={'開' if caps['has_floorplan'] else '關'}｜記憶隔離={'是' if caps['memory_isolated'] else '否'}"
        ),
        (
            f"Zoom 0 總覽：共 {c['total']} 案｜阻擋 {c['blocked']}｜上坡 {c['uphill']}｜下坡 {c['downhill']}"
            f"｜未結案對話 {c['active_threads']}｜開放 PR {c['open_prs']}"
        ),
        "",
        "【此刻焦點】",
    ]
    for f in z0["focus_queue"]:
        prog = f"{f['done']}/{f['total']}" if f["done"] is not None and f["total"] else "—"
        side = "上坡" if f["hill_side"] == "uphill" else "下坡"
        lines.append(f"  - {f['project_id']}（{side} x={f['hill_x']}｜{prog}）：{f['summary']}")
    if not z0["focus_queue"]:
        lines.append("  - 無即時阻擋專案")

    lines.append("")
    lines.append("【單專案前沿與平行拓撲】")
    for pid, pmap in devmap["projects"].items():
        hill = pmap["hill"]
        spine = pmap["spine"]
        par = pmap["parallel"]
        br = pmap["breadth"]
        side = "上坡" if hill["side"] == "uphill" else "下坡"
        rf = ", ".join(spine["ready_frontier"]) or "無"
        conf = len(par["file_conflicts"])
        lines.append(
            f"  - {pid}｜{side}({hill['x']})｜前沿:[{rf}]｜對話:{len(par['threads'])}"
            f"｜活躍WT:{len(par['worktrees'])}(摺疊舊WT:{par['stale_worktrees_count']})"
            f"｜衝突:{conf}｜廣度靈感:{len(br['omnikeep_matches'])}｜AI分支:{len(br['ai_branches'])}"
        )
    return "\n".join(lines)


def run_selftest() -> int:
    """全隔離離線自測（絕不讀寫真實家目錄或執行外部 git）。"""
    from unittest.mock import patch

    import homes

    with tempfile.TemporaryDirectory(prefix="omnikit-devmap-selftest-") as td:
        tmp = Path(td)
        state = tmp / "state"
        env = homes.isolated_environ(tmp, base={})
        env["OMNIKIT_STATE_DIR"] = str(state)
        repo_a = tmp / "alpha_app"
        wt_a1 = tmp / "wt-alpha-1"
        wt_a2 = tmp / "wt-alpha-2"
        wt_stale = tmp / "review-pr99-abc1234"
        for d in (repo_a, wt_a1, wt_a2, wt_stale):
            d.mkdir(parents=True, exist_ok=True)
        (repo_a / "engine" / "site").mkdir(parents=True, exist_ok=True)
        (repo_a / "engine" / "site" / "map.html").write_text("<html></html>", encoding="utf-8")

        # 建立 alpha_app 的 spec（含顯式 depends_on）與 AI 分支草稿
        sdir = state / "status" / "alpha_app" / "specs"
        sdir.mkdir(parents=True, exist_ok=True)
        spec_doc = {
            "spec_version": 1,
            "id": "S-2026-12-15-alpha",
            "items": [
                {"id": "A-01", "title": "建立基礎契約", "passes": True, "evidence": "pytest 10 passed"},
                {"id": "A-02", "title": "平行分支甲", "depends_on": ["A-01"], "passes": False, "evidence": None},
                {"id": "A-03", "title": "平行分支乙", "depends_on": ["A-01"], "passes": False, "evidence": None},
                {"id": "A-04", "title": "整合收尾", "depends_on": ["A-02", "A-03"], "passes": False, "evidence": None},
            ],
        }
        (sdir / "S-2026-12-15-alpha.md").write_text(
            f"# Alpha\n\n```json omnikit-spec\n{json.dumps(spec_doc, ensure_ascii=False)}\n```\n",
            encoding="utf-8",
        )
        (state / "status" / "alpha_app" / "devmap-branches.jsonl").write_text(
            json.dumps({"id": "br1", "title": "試作平行快取", "why": "降低延遲", "kind": "parallel", "state": "draft"}, ensure_ascii=False)
            + "\n{broken json}\n",
            encoding="utf-8",
        )

        # 建立 beta_svc 的環狀依賴 spec，驗證防當機與阻擋判定
        sdir_b = state / "status" / "beta_svc" / "specs"
        sdir_b.mkdir(parents=True, exist_ok=True)
        cyc_doc = {
            "spec_version": 1,
            "id": "S-2026-12-15-beta",
            "items": [
                {"id": "B-01", "title": "節點一", "depends_on": ["B-02"], "passes": False, "evidence": None},
                {"id": "B-02", "title": "節點二", "depends_on": ["B-01"], "passes": False, "evidence": None},
            ],
        }
        (sdir_b / "S-2026-12-15-beta.md").write_text(
            f"# Beta\n\n```json omnikit-spec\n{json.dumps(cyc_doc, ensure_ascii=False)}\n```\n",
            encoding="utf-8",
        )

        # 假 git runner（含同檔衝突與 1 個殘留 detached 審查 worktree）
        def fake_git(cwd: Path, args: list[str]) -> tuple[int, str]:
            if args[:2] == ["worktree", "list"]:
                return 0, (
                    f"worktree {wt_a1}\nHEAD 111111111111\nbranch refs/heads/feat/a1\n\n"
                    f"worktree {wt_a2}\nHEAD 222222222222\nbranch refs/heads/feat/a2\n\n"
                    f"worktree {wt_stale}\nHEAD 333333333333\ndetached\n"
                )
            if args[:2] == ["status", "--porcelain"]:
                if cwd == wt_a1:
                    return 0, " M engine/shared.py\n M engine/only_a1.py\n"
                if cwd == wt_a2:
                    return 0, " M engine/shared.py\n"
                return 0, ""
            return 1, ""

        snapshot = {
            "schema_version": 2,
            "contract_version": "2.1",
            "projects": [
                {
                    "id": "alpha_app",
                    "name": "alpha_app",
                    "path": str(repo_a),
                    "lane": "blocked_on_me",
                    "block_tier": "urgent_blocked",
                    "block_reasons": ["待拍板架構分支"],
                    "milestone": {"current_phase": "架構定案（上坡）", "milestones_done": 1, "milestones_total": 4, "pct": 25, "active_spec_id": "S-2026-12-15-alpha", "source": "spec+now"},
                    "now": {"progress": {"summary": "還有 3 步，完成 1 步（上坡）"}},
                    "t3": {"available": True, "threads": [{"thread_id": "t1", "title": "主線", "status": "running", "is_mainline": True, "open_pr_count": 1}]},
                },
                {
                    "id": "beta_svc",
                    "name": "beta_svc",
                    "path": "",
                    "lane": "active",
                    "block_tier": "none",
                    "milestone": {"current_phase": "收尾（下坡）", "milestones_done": 0, "milestones_total": 2, "pct": 0, "active_spec_id": "S-2026-12-15-beta", "source": "spec"},
                    "now": {"progress": {"summary": "下坡收尾中"}},
                    "t3": {"available": False, "threads": []},
                },
            ],
        }

        # Linux 會隔離整個 /tmp。只在一般專案情境模擬沙盒內的暫存根，
        # 保留正式隔離判斷，並在下方用真實 TMPDIR 規則驗證相反情境。
        with patch.object(mem_gate, "_temp_roots", return_value=[str(tmp / "sandbox-temp")]):
            dm = build_devmap(
                snapshot,
                state_dir=state,
                env=env,
                home=tmp,
                include_breadth=False,
                git_runner=fake_git,
            )
        assert dm["schema_version"] == SCHEMA_VERSION
        assert dm["capabilities"]["has_floorplan"] is True
        assert dm["zoom0"]["counts"]["blocked"] == 1
        pa = dm["projects"]["alpha_app"]
        assert pa["depth"]["isolated"] is False
        assert pa["hill"]["side"] == "uphill"
        assert pa["spine"]["ready_frontier"] == ["A-02", "A-03"], f"unexpected frontier: {pa['spine']['ready_frontier']}"
        assert pa["parallel"]["stale_worktrees_count"] == 1
        assert pa["parallel"]["file_conflicts"] == [{"file": "engine/shared.py", "worktrees": ["feat/a1", "feat/a2"]}]
        assert len(pa["breadth"]["ai_branches"]) == 1
        assert pa["readiness"]["external_check_needed"] is True
        assert all(fc["status"] == "needs_confirmation" for fc in pa["readiness"]["frontier_checks"])
        assert any(it["kind"] == "branch_draft" for it in pa["readiness"]["can_do_now"])

        pb = dm["projects"]["beta_svc"]
        assert pb["hill"]["side"] == "downhill"
        assert len(pb["spine"]["cycles"]) == 1
        assert pb["spine"]["ready_frontier"] == []

        canvas = export_json_canvas(pa)
        assert len(canvas["nodes"]) >= 7 and len(canvas["edges"]) >= 3

        dm_temp = build_devmap(
            snapshot,
            state_dir=state,
            env={**env, "TMPDIR": str(tmp)},
            home=tmp,
            include_breadth=False,
            git_runner=fake_git,
        )
        assert dm_temp["projects"]["alpha_app"]["depth"]["isolated"] is True
        assert dm_temp["projects"]["alpha_app"]["breadth"]["ai_branches"] == []

        # 盲審隔離檢查
        dm_iso = build_devmap(
            snapshot,
            state_dir=state,
            env={**env, "OMNIKIT_MEM": "off"},
            home=tmp,
            include_breadth=True,
            git_runner=fake_git,
        )
        assert dm_iso["capabilities"]["memory_isolated"] is True
        assert dm_iso["projects"]["alpha_app"]["breadth"]["ai_branches"] == []
        assert dm_iso["projects"]["alpha_app"]["breadth"]["omnikeep_status"] == "isolated"

    print("SELFTEST PASS: devmap.py（山丘推算、Spec DAG/Ready Frontier、環檢測、Worktree 衝突預警、盲審隔離、JSON Canvas 匯出）全部通過。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="OmniKit 開發地圖純唯讀資料投影核心")
    p.add_argument("--selftest", action="store_true", help="執行離線隔離自我測試")
    p.add_argument("--state-dir", type=Path, default=None, help="指定狀態目錄（預設 ~/.omnikit）")
    p.add_argument("--snapshot", type=Path, default=None, help="指定 snapshot.json 路徑")
    p.add_argument("--project", default="", help="僅投影單一專案 ID")
    p.add_argument("--no-worktrees", action="store_true", help="跳過本機 git worktree 掃描")
    p.add_argument("--no-breadth", action="store_true", help="跳過 OmniKeep 廣度配對掃描")
    p.add_argument("--days", type=int, default=7, help="OmniKeep 廣度靈感回看天數（預設 7）")
    p.add_argument("--json", action="store_true", dest="as_json", help="輸出完整 devmap.json")
    p.add_argument("--export-canvas", action="store_true", help="將指定 --project 匯出為標準 JSON Canvas 1.0")
    p.add_argument("--summary", action="store_true", help="輸出人眼友善摘要（預設）")
    return p


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    if args.selftest:
        return run_selftest()

    env = dict(os.environ)
    home = Path.home()
    state_dir = args.state_dir if args.state_dir is not None else _default_state_dir(env, home)
    if args.snapshot is not None:
        try:
            snap = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            print(f"錯誤：無法讀取快照檔 {args.snapshot}（{exc}）", file=sys.stderr)
            return 1
    else:
        snap = load_snapshot_file(state_dir)

    dm = build_devmap(
        snap,
        state_dir=state_dir,
        env=env,
        home=home,
        project_filter=args.project or None,
        scan_worktrees=not args.no_worktrees,
        include_breadth=not args.no_breadth,
        breadth_days=max(1, args.days),
    )

    if args.export_canvas:
        if not args.project:
            print("錯誤：--export-canvas 必須搭配 --project <id>。", file=sys.stderr)
            return 2
        pmap = next((v for k, v in dm["projects"].items() if k.casefold() == args.project.casefold()), None)
        if pmap is None:
            print(f"錯誤：找不到專案 {args.project}。", file=sys.stderr)
            return 1
        print(json.dumps(export_json_canvas(pmap), ensure_ascii=False, indent=2))
        return 0

    if args.as_json:
        print(json.dumps(dm, ensure_ascii=False, indent=2))
        return 0

    print(render_summary(dm))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
