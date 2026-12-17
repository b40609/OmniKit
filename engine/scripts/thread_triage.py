# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 歷史對話高風險漏斗探針（USD 0 純離線 CLI，Hamel Husain 三段漏斗第 1 段）。

功能：
- 不發任何 LLM 請求（USD 0）、不寫鎖任何資料庫，純離線掃描：
  1. `--t3-json <檔案>`（或 `-` 讀 stdin）：解析對話清單或單筆 T3 回覆。
     查派工加 `--include-subagents`，提供含 recentRuns[].executedModel 的資料，以實跑檔位為準。
  2. `--scan-local` / `--transcripts-dir <目錄>`：串流掃描本機三家（Claude Code / Codex / Antigravity）對話紀錄 JSONL，
     自動統計步數（`turns` / `items`）、位元組（`transcript_bytes`）、壓縮次數（`compaction_count`）與異常結束狀態。
- 高風險分級（`tier`）：
  - `extreme`：`items >= 1,000` 或 `compaction_count >= 2` 或 `transcript_bytes >= 3 MiB`
  - `high`：`500 <= items < 1,000` 或 `compaction_count == 1` 或 `transcript_bytes >= 800 KiB`
  - `abnormal_exit`：`items >= 200` 且狀態為 `failed / interrupted / cancelled / error`
    （若同時達 `extreme` / `high`，`abnormal_exit` 亦會寫入 `flags` 與 `reasons` 並提升審計優先序）
  - `medium`：`300 <= items < 500`
  - `low`：`< 300` items 且無壓縮無異常（免審計）
- 自動產出建議分批審計清單（`batches`，預設取 Top 35、每批 10 條），供零壓縮拆帳與 Axial Coding 聚類反哺 `hook_bench.py`。

用法：
  uv run engine/scripts/thread_triage.py --scan-local [--since YYYY-MM-DD] [--top 35] [--batch-size 10] [--json]
  uv run engine/scripts/thread_triage.py --t3-json <threads.json> [--top 35] [--batch-size 10] [--json]
  uv run engine/scripts/thread_triage.py --transcripts-dir <資料夾> [--json]
  uv run engine/scripts/thread_triage.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anti_rot
import mem_gate

EXTREME_ITEMS = 1000
HIGH_ITEMS = 500
MEDIUM_ITEMS = 300
ABNORMAL_MIN_ITEMS = 200
EXTREME_BYTES = 3 * 1024 * 1024
HIGH_BYTES = 800 * 1024

ABNORMAL_STATUSES = frozenset({"failed", "interrupted", "cancelled", "canceled", "error", "errored", "aborted"})
HIGH_RISK_TIERS = ("extreme", "high", "abnormal_exit")
TIER_PRIORITY = {"extreme": 4, "high": 3, "abnormal_exit": 2, "medium": 1, "low": 0}


def classify_record(
    *,
    items: int,
    compaction_count: int = 0,
    transcript_bytes: int = 0,
    status: str = "completed",
) -> tuple[str, list[str]]:
    """依步數、壓縮次數、檔案大小與結束狀態回傳 `(tier, reasons)`。"""
    reasons: list[str] = []
    st_low = str(status or "").strip().lower()
    is_abnormal = st_low in ABNORMAL_STATUSES and items >= ABNORMAL_MIN_ITEMS

    if items >= EXTREME_ITEMS:
        reasons.append("extreme_length_ge_1000")
    elif items >= HIGH_ITEMS:
        reasons.append("high_length_500_to_999")
    elif items >= MEDIUM_ITEMS:
        reasons.append("medium_length_300_to_499")

    if compaction_count >= 2:
        reasons.append(f"multi_compaction_x{compaction_count}")
    elif compaction_count == 1:
        reasons.append("compacted_once")

    if transcript_bytes >= EXTREME_BYTES:
        reasons.append("transcript_ge_3mb")
    elif transcript_bytes >= HIGH_BYTES:
        reasons.append("transcript_ge_800kb")

    if is_abnormal:
        reasons.append(f"abnormal_exit_{st_low}")

    if items >= EXTREME_ITEMS or compaction_count >= 2 or transcript_bytes >= EXTREME_BYTES:
        tier = "extreme"
    elif is_abnormal and items < HIGH_ITEMS and compaction_count == 0 and transcript_bytes < HIGH_BYTES:
        tier = "abnormal_exit"
    elif items >= HIGH_ITEMS or compaction_count >= 1 or transcript_bytes >= HIGH_BYTES:
        tier = "high"
    elif items >= MEDIUM_ITEMS:
        tier = "medium"
    else:
        tier = "low"
    return tier, reasons


def _is_subagent_t3_row(row: dict[str, Any]) -> bool:
    if row.get("parentThreadId") or row.get("parentId") or row.get("isSubagent"):
        return True
    kind = str(row.get("kind") or row.get("role") or "").strip().lower()
    return kind in ("subagent", "child", "worker")


def _extract_t3_rows(doc: Any) -> list[dict[str, Any]]:
    if isinstance(doc, list):
        rows = []
        for item in doc:
            if isinstance(item, dict):
                if isinstance(item.get("thread"), dict):
                    rows.extend(_extract_t3_rows(item))
                else:
                    rows.append(item)
        return rows
    if isinstance(doc, dict):
        if isinstance(doc.get("thread"), dict):
            row = dict(doc["thread"])
            if "recentRuns" in doc:
                row["recentRuns"] = doc["recentRuns"]
            return [row]
        if doc.get("threadId") and ("recentRuns" in doc or "executedModel" in doc):
            return [doc]
        for key in ("threads", "candidates", "items", "data"):
            val = doc.get(key)
            if isinstance(val, list):
                return _extract_t3_rows(val)
        if doc.get("threadId"):
            return [doc]
    return []


def _parse_iso_utc(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _latest_run(runs: Any) -> dict[str, Any] | None:
    """從 recentRuns 挑出最新一筆 run（依 completedAt / startedAt / ordinal，不盲信索引 0 順序）。"""
    if not isinstance(runs, list):
        return None
    dict_runs = [r for r in runs if isinstance(r, dict)]
    if not dict_runs:
        return None

    def _key(item: tuple[int, dict[str, Any]]) -> tuple[float, int, int]:
        idx, r = item
        dt = _parse_iso_utc(r.get("completedAt") or r.get("completed_at") or r.get("startedAt") or r.get("started_at"))
        ts_val = dt.timestamp() if dt is not None else float("-inf")
        ord_raw = r.get("ordinal")
        ord_val = int(ord_raw) if isinstance(ord_raw, int) and not isinstance(ord_raw, bool) else -1
        return (ts_val, ord_val, -idx)

    return max(enumerate(dict_runs), key=_key)[1]


def detect_settled_on_failure(row: dict[str, Any]) -> bool:
    """TAX-05 / PC-HIST-023：偵測失敗或中斷當下（或最後 run 為 failed/interrupted）即被封存的斷尾對話。"""
    is_settled = bool(row.get("settled") or row.get("settledAt") or row.get("settled_at"))
    if not is_settled:
        return False
    status = str(row.get("status") or row.get("state") or "").strip().lower()
    last_run_status = str(row.get("last_run_status") or row.get("lastRunStatus") or "").strip().lower()
    if not last_run_status:
        latest = _latest_run(row.get("recentRuns") or row.get("recent_runs"))
        if latest is not None:
            last_run_status = str(latest.get("status") or "").strip().lower()
    return last_run_status in ABNORMAL_STATUSES or status in ABNORMAL_STATUSES


def detect_done_unsettled_24h(row: dict[str, Any], *, now: datetime | None = None) -> bool:
    """TAX-05 / F-30：偵測最後回覆已標【完成待收尾】但超過 24 小時仍未 settle 之對話。"""
    if row.get("settled") or row.get("settledAt") or row.get("archived"):
        return False
    tag = str(row.get("status_tag") or row.get("statusTag") or "").strip()
    last_reply = str(row.get("lastReply") or row.get("last_reply") or "").strip()
    if tag != "【完成待收尾】" and "【完成待收尾】" not in last_reply[:40]:
        return False
    upd = _parse_iso_utc(row.get("updatedAt") or row.get("updated_at"))
    if upd is None:
        return False
    ref = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    return (ref - upd).total_seconds() >= 24 * 3600


def gemini_execution_findings(row: dict[str, Any]) -> list[str]:
    """逐次檢查實跑模型，不把請求的檔位當成執行證據，也不輸出原始模型字串。"""
    runs = row.get("recentRuns") or row.get("recent_runs") or []
    findings = []
    for run in [row, *(runs if isinstance(runs, list) else [])]:
        if not isinstance(run, dict):
            continue
        model = run.get("executedModel") or run.get("executed_model")
        if not isinstance(model, str) or not model.lower().startswith("gemini-"):
            requested = run.get("requestedModel") or run.get("model")
            # 頂層清單只有選用的模型時，不憑它推論歷次實跑。已結束的 run 缺證據才列待查。
            if (run.get("status") in ("completed", "interrupted", "failed", "cancelled", "rolled_back")
                    and (run is not row or not runs)
                    and isinstance(requested, str) and requested.lower().startswith("gemini-")):
                findings.append("gemini_effort_unverified")
            continue
        level = model.lower().rsplit("-", 1)[-1]
        if level in ("minimal", "low", "medium"):
            findings.append("gemini_effort_below_high")
        elif level not in ("high", "xhigh"):
            findings.append("gemini_effort_unverified")
    return list(dict.fromkeys(findings))


def parse_t3_threads(
    doc: Any,
    *,
    since: str = "",
    include_subagents: bool = False,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """將 T3 JSON 清單正規化並評定風險分級（含 TAX-05 失敗即封存 `settled_on_failure` 與逾 24h 未 settle 偵測）。"""
    rows = _extract_t3_rows(doc)
    out: list[dict[str, Any]] = []
    for r in rows:
        if not include_subagents and _is_subagent_t3_row(r):
            continue
        tid = str(r.get("threadId") or r.get("id") or "").strip()
        if not tid:
            continue
        updated = str(r.get("updatedAt") or r.get("updated_at") or r.get("createdAt") or r.get("created_at") or "").strip()
        if since and updated and updated[:10] < since:
            continue
        items = int(r.get("itemCount") or r.get("turns") or r.get("stepCount") or 0)
        comp = int(r.get("compactionCount") or r.get("compaction_count") or 0)
        tbytes = int(r.get("transcriptBytes") or r.get("transcript_bytes") or 0)
        status = str(r.get("status") or r.get("state") or "completed").strip()
        proj = str(r.get("project") or r.get("projectName") or r.get("projectId") or "No project").strip() or "No project"
        title = anti_rot.redact_sensitive(str(r.get("title") or "").strip())[:120]
        tier, reasons = classify_record(items=items, compaction_count=comp, transcript_bytes=tbytes, status=status)
        existing_reasons = [str(x) for x in (r.get("reasons") or []) if isinstance(x, str)]
        extra_reasons: list[str] = []
        sof = detect_settled_on_failure(r)
        du24 = detect_done_unsettled_24h(r, now=now)
        findings = gemini_execution_findings(r)
        if findings:
            extra_reasons.extend(findings)
            if tier in ("low", "medium"):
                tier = "high"
        if sof:
            extra_reasons.append("settled_on_failure")
            if tier in ("low", "medium"):
                tier = "abnormal_exit"
        if du24:
            extra_reasons.append("done_unsettled_24h")
        merged_reasons = list(dict.fromkeys([*reasons, *extra_reasons, *existing_reasons]))
        is_abn = (
            sof
            or any(x.startswith("abnormal_exit") for x in merged_reasons)
            or (status.lower() in ABNORMAL_STATUSES and items >= ABNORMAL_MIN_ITEMS)
        )
        out.append({
            "id": tid,
            "source": "t3_json",
            "provider": str(r.get("driver") or r.get("provider") or "").strip(),
            "project": proj,
            "title": title,
            "items": items,
            "transcript_bytes": tbytes,
            "compaction_count": comp,
            "status": status,
            "abnormal_exit": is_abn,
            "gemini_execution_findings": findings,
            "settled_on_failure": sof,
            "done_unsettled_24h": du24,
            "updated_at": updated,
            "tier": tier,
            "reasons": merged_reasons,
        })
    return out


def inspect_transcript_file(
    path: Path,
    *,
    reg_projects: list[dict[str, str]] | None = None,
    include_subagents: bool = False,
) -> dict[str, Any] | None:
    """串流離線掃描單一 JSONL 對話紀錄檔，0 LLM 計算步數、壓縮次數、標題、專案與結束狀態。"""
    if not path.is_file() or path.name == "transcript_full.jsonl":
        return None
    if not include_subagents and "subagents" in {p.lower() for p in path.parts}:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    size_b = st.st_size
    if size_b == 0:
        return None

    reg = reg_projects or []
    turns = 0
    raw_rows = 0
    compactions = 0
    hook_state: dict[str, Any] = {"claude_boundary_open": False, "codex_compacted_open": False}
    provider = "unknown"
    title = ""
    cwd_seen = ""
    status = "completed"
    is_subagent = False
    last_ts = ""

    try:
        with path.open("rb") as f:
            for raw_ln in f:
                txt_ln = raw_ln.decode("utf-8", errors="replace").strip()
                if not txt_ln:
                    continue
                try:
                    obj = json.loads(txt_ln)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = str(obj.get("type") or "")
                if etype == "api-request-blob":
                    continue
                raw_rows += 1

                if provider == "unknown":
                    if etype in ("session_meta", "response_item", "turn_context", "event_msg"):
                        provider = "codex"
                    elif etype in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE", "CHECKPOINT"):
                        provider = "agy"
                    elif etype in ("user", "assistant", "system", "attachment"):
                        provider = "claude"

                if raw_rows <= 15:
                    if obj.get("isSidechain") is True:
                        is_subagent = True
                    if etype == "session_meta" and isinstance(obj.get("payload"), dict):
                        orig = str(obj["payload"].get("originator") or "").lower()
                        if "subagent" in orig:
                            is_subagent = True
                        cwd_seen = cwd_seen or str(obj["payload"].get("cwd") or "")
                    if not cwd_seen and isinstance(obj.get("cwd"), str):
                        cwd_seen = obj["cwd"]

                if not include_subagents and is_subagent:
                    return None

                ts_cand = str(obj.get("timestamp") or obj.get("created_at") or "")
                if ts_cand:
                    last_ts = ts_cand

                added_c = anti_rot._detect_entry_compaction(obj, hook_state)
                if added_c > 0:
                    compactions += added_c
                    if etype == "compacted" and isinstance(obj.get("payload"), dict):
                        wn = obj["payload"].get("window_number")
                        if isinstance(wn, int) and wn > compactions:
                            compactions = wn

                turns += anti_rot.count_entry_steps(obj, hook_state, added_comp=added_c)

                # 擷取首則使用者題目當標題與專案線索
                if not title:
                    raw_u = ""
                    if etype == "USER_INPUT":
                        raw_u = str(obj.get("content") or "")
                    elif etype == "user" and not obj.get("isMeta") and not obj.get("isCompactSummary"):
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        mc = msg.get("content")
                        if isinstance(mc, str):
                            raw_u = mc
                        elif isinstance(mc, list):
                            raw_u = "\n".join(b.get("text", "") for b in mc if isinstance(b, dict) and b.get("type") == "text")
                    elif etype == "response_item" and isinstance(obj.get("payload"), dict):
                        p = obj["payload"]
                        if p.get("role") == "user" and p.get("type") == "message":
                            raw_u = anti_rot._extract_codex_user_blocks_text(p.get("content"))
                    elif etype == "event_msg" and isinstance(obj.get("payload"), dict):
                        p = obj["payload"]
                        if p.get("type") == "user_message" and isinstance(p.get("message"), str):
                            raw_u = p["message"]
                    if raw_u and not anti_rot._has_compaction_marker_text(raw_u):
                        cleaned_u = anti_rot.clean_user_prompt(raw_u)
                        if cleaned_u:
                            title = " ".join(cleaned_u.split())[:80]

                # 偵測最後收場是否為錯誤或中斷
                if etype == "ERROR_MESSAGE":
                    status = "failed"
                elif etype == "PLANNER_RESPONSE":
                    status = "completed"
                elif etype == "event_msg" and isinstance(obj.get("payload"), dict):
                    pt = str(obj["payload"].get("type") or "")
                    if pt in ("turn_aborted", "task_interrupted", "error"):
                        status = "interrupted"
                    elif pt == "task_complete":
                        status = "completed"
    except OSError:
        return None

    if turns == 0:
        return None

    if not last_ts:
        last_ts = datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    proj = anti_rot._infer_project_from_path(cwd_seen, reg) if cwd_seen else ""
    if not proj:
        touched_tmp: list[str] = []
        anti_rot._scan_prompt_for_registered_projects(title, reg, touched_tmp)
        proj = touched_tmp[0] if touched_tmp else "No project"

    if path.name == "transcript.jsonl" and path.parent.name == "logs":
        sid = path.parent.parent.parent.name
    else:
        sid = path.stem

    tier, reasons = classify_record(items=turns, compaction_count=compactions, transcript_bytes=size_b, status=status)
    return {
        "id": sid,
        "source": "local_transcript",
        "provider": provider,
        "project": proj,
        "title": title or sid,
        "items": turns,
        "transcript_bytes": size_b,
        "compaction_count": compactions,
        "status": status,
        "abnormal_exit": status in ABNORMAL_STATUSES and turns >= ABNORMAL_MIN_ITEMS,
        "updated_at": last_ts,
        "tier": tier,
        "reasons": reasons,
        "path": path.as_posix(),
    }


def default_local_roots(home: Path) -> list[Path]:
    """探索本機三家預設對話紀錄根目錄（只讀存在的目錄）。"""
    roots: list[Path] = []
    for d in sorted(home.glob(".claude*")):
        if (d / "projects").is_dir():
            roots.append(d / "projects")
    for d in sorted(home.glob(".codex*")):
        if (d / "sessions").is_dir():
            roots.append(d / "sessions")
    gem = home / ".gemini"
    if gem.is_dir():
        for sub in sorted(gem.glob("antigravity*")):
            if (sub / "brain").is_dir():
                roots.append(sub / "brain")
    t3_agy = home / ".t3" / "userdata" / "providers" / "antigravity"
    if t3_agy.is_dir():
        roots.append(t3_agy)
    return roots


def scan_transcript_dirs(
    dirs: list[Path],
    *,
    since: str = "",
    include_subagents: bool = False,
    reg_projects: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        for root_s, subdirs, files in os.walk(base):
            if not include_subagents:
                subdirs[:] = [d for d in subdirs if d.lower() != "subagents"]
            for fn in files:
                if not fn.endswith(".jsonl") or fn == "transcript_full.jsonl":
                    continue
                fp = Path(root_s) / fn
                norm_p = os.path.normcase(str(fp))
                if norm_p in seen_paths:
                    continue
                seen_paths.add(norm_p)
                if since:
                    try:
                        mtime_day = datetime.fromtimestamp(fp.stat().st_mtime, tz=UTC).strftime("%Y-%m-%d")
                        if mtime_day < since:
                            continue
                    except OSError:
                        continue
                rec = inspect_transcript_file(fp, reg_projects=reg_projects, include_subagents=include_subagents)
                if rec is not None:
                    if since and rec["updated_at"] and rec["updated_at"][:10] < since:
                        continue
                    records.append(rec)
    return records


def build_triage_report(
    records: list[dict[str, Any]],
    *,
    top_n: int = 35,
    batch_size: int = 10,
) -> dict[str, Any]:
    """對對話紀錄進行分級彙總、風險優先排序與建議分批審計切分。"""
    tier_counts = Counter(r["tier"] for r in records)
    abnormal_count = sum(1 for r in records if r.get("abnormal_exit"))
    settled_on_failure_count = sum(1 for r in records if r.get("settled_on_failure"))
    done_unsettled_24h_count = sum(1 for r in records if r.get("done_unsettled_24h"))
    high_risk = [r for r in records if r["tier"] in HIGH_RISK_TIERS or r.get("abnormal_exit") or r.get("settled_on_failure")]

    # 優先序：(1) 風險等級 (2) 是否異常結束 (3) 壓縮次數 (4) 步數 / bytes
    high_risk.sort(
        key=lambda r: (
            TIER_PRIORITY.get(r["tier"], 0),
            1 if r.get("abnormal_exit") else 0,
            int(r.get("compaction_count") or 0),
            int(r.get("items") or 0),
            int(r.get("transcript_bytes") or 0),
        ),
        reverse=True,
    )

    selected = high_risk[:top_n] if top_n > 0 else list(high_risk)
    eff_batch = max(1, batch_size)
    batches: list[dict[str, Any]] = []
    for idx in range(0, len(selected), eff_batch):
        chunk = selected[idx: idx + eff_batch]
        projs = list(dict.fromkeys(c["project"] for c in chunk))
        batches.append({
            "batch": (idx // eff_batch) + 1,
            "count": len(chunk),
            "projects": projs,
            "focus": "優先核對壓縮前後實體對照、未答編號承諾、跨專案邊界與異常中斷未完項",
            "thread_ids": [c["id"] for c in chunk],
            "items": chunk,
        })

    by_project = Counter(r["project"] for r in high_risk)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_scanned": len(records),
        "summary": {
            "gemini_effort_below_high": sum("gemini_effort_below_high" in r.get("reasons", []) for r in records),
            "gemini_effort_unverified": sum("gemini_effort_unverified" in r.get("reasons", []) for r in records),
            "extreme": tier_counts["extreme"],
            "high": tier_counts["high"],
            "abnormal_exit": abnormal_count,
            "settled_on_failure": settled_on_failure_count,
            "done_unsettled_24h": done_unsettled_24h_count,
            "abnormal_exit_only_tier": tier_counts["abnormal_exit"],
            "medium": tier_counts["medium"],
            "low": tier_counts["low"],
            "high_risk_total": len(high_risk),
            "selected_for_audit": len(selected),
            "batch_count": len(batches),
        },
        "high_risk_by_project": dict(by_project.most_common()),
        "candidates": selected,
        "batches": batches,
    }


def format_human_report(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"OmniKit 歷史對話高風險漏斗盤點（共掃描 {report['total_scanned']} 條頂層對話，USD 0 純離線）",
        f"- 風險分佈：極高風險（extreme）{s['extreme']} 條｜高風險（high）{s['high']} 條｜異常收場（abnormal_exit）{s['abnormal_exit']} 條｜中風險 {s['medium']} 條｜健康免審 {s['low']} 條",
        f"- 納入精準漏斗候選：{s['selected_for_audit']} / {s['high_risk_total']} 條（切為 {s['batch_count']} 個審計批次）",
    ]
    if s.get("gemini_effort_below_high") or s.get("gemini_effort_unverified"):
        lines.append(f"- Gemini 實跑低於 high {s['gemini_effort_below_high']} 條，檔位待查 {s['gemini_effort_unverified']} 條")
    if report["high_risk_by_project"]:
        proj_str = "、".join(f"{k} {v}" for k, v in list(report["high_risk_by_project"].items())[:8])
        lines.append(f"- 高風險專案分佈：{proj_str}")
    for b in report["batches"]:
        lines.append(f"\n[Batch {b['batch']}]（{b['count']} 條｜涵蓋專案：{'、'.join(b['projects'][:5])}）")
        for it in b["items"]:
            abn = " [異常中斷]" if it.get("abnormal_exit") else ""
            if it.get("gemini_execution_findings"):
                abn += " [" + ", ".join(it["gemini_execution_findings"]) + "]"
            comp = f" / 壓縮 {it['compaction_count']} 次" if it.get("compaction_count") else ""
            lines.append(
                f"  - [{it['tier']}{abn}] {it['project']}｜{it['items']} items{comp}｜{it['title']} ({it['id']})"
            )
    return "\n".join(lines)


def selftest() -> int:
    import tempfile

    fails: list[str] = []

    def ok(label: str, cond: bool) -> None:
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    # 1. T3 JSON 風險分級與子代理過濾測試
    sample_t3 = {
        "threads": [
            {"threadId": "t-ext-1", "project": "ProjAlpha", "title": "極長架構主線", "itemCount": 1420, "status": "completed"},
            {"threadId": "t-high-1", "project": "ProjBeta", "title": "高風險多輪實作", "itemCount": 680, "status": "completed"},
            {"threadId": "t-abn-1", "project": "ProjAlpha", "title": "中斷任務 token=secret123", "itemCount": 260, "status": "cancelled"},
            {"threadId": "t-low-1", "project": "ProjBeta", "title": "短問答", "itemCount": 42, "status": "completed"},
            {"threadId": "t-sub-1", "parentThreadId": "t-ext-1", "project": "ProjAlpha", "title": "子代理", "itemCount": 1200, "status": "completed"},
        ]
    }
    recs = parse_t3_threads(sample_t3)
    rep = build_triage_report(recs, top_n=10, batch_size=2)
    ok("T3 JSON 解析：預設過濾子代理，精準分出 extreme / high / abnormal_exit 與遮罩標題機密",
       rep["total_scanned"] == 4
       and rep["summary"]["extreme"] == 1
       and rep["summary"]["high"] == 1
       and rep["summary"]["abnormal_exit"] == 1
       and rep["summary"]["low"] == 1
       and rep["summary"]["selected_for_audit"] == 3
       and rep["summary"]["batch_count"] == 2
       and all("secret123" not in c["title"] for c in rep["candidates"]))

    # 2. 本機 JSONL 對話紀錄離線掃描測試（含多輪壓縮與異常結束）
    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        agy_log = tp / "conv-agy-1" / ".system_generated" / "logs" / "transcript.jsonl"
        agy_log.parent.mkdir(parents=True)
        agy_lines = [
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-07T01:00:00Z", "content": "跨專案重構檢視"}),
            json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\nsummary 1"}),
            json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\nsummary 2"}),
            json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "done"}),
        ]
        agy_log.write_text("\n".join(agy_lines) + "\n", encoding="utf-8")

        scanned = scan_transcript_dirs([tp])
        rep_local = build_triage_report(scanned)
        ok("本機 transcript 串流掃描：偵測 2 次 CHECKPOINT 壓縮自動判為 extreme",
           len(scanned) == 1
           and scanned[0]["id"] == "conv-agy-1"
           and scanned[0]["compaction_count"] == 2
           and scanned[0]["items"] == 4
           and rep_local["summary"]["extreme"] == 1)

    # 3. TAX-05：失敗同毫秒封存（settled_on_failure）與 settle-guard 未來排程防呆
    sof_t3 = {
        "threads": [
            {
                "threadId": "t-sof-1",
                "project": "OmniKit",
                "title": "失敗瞬間被封存",
                "itemCount": 42,
                "status": "failed",
                "settled": True,
                "settledAt": "2026-12-08T02:33:55.963Z",
                "recentRuns": [{"status": "failed", "completedAt": "2026-12-08T02:33:55.963Z"}],
            },
            {
                "threadId": "t-ok-settled",
                "project": "OmniKit",
                "title": "正常完工封存",
                "itemCount": 42,
                "status": "completed",
                "settled": True,
                "settledAt": "2026-12-08T02:33:55.963Z",
                "recentRuns": [{"status": "completed", "completedAt": "2026-12-08T02:33:55.963Z"}],
            },
        ]
    }
    sof_recs = parse_t3_threads(sof_t3)
    sof_rep = build_triage_report(sof_recs)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from cockpit import threads_gov
    sg_block = threads_gov.check_settle_guard(
        {"threadId": "t-sched-1", "status": "completed"},
        [{"scheduledTaskId": "s1", "title": "12-11 驗收", "enabled": True, "boundThreadId": "t-sched-1", "nextRunAt": "2026-12-11T02:00:00Z"}],
        now=datetime(2026, 12, 8, 1, 0, tzinfo=UTC),
    )
    sg_ok = threads_gov.check_settle_guard(
        {"threadId": "t-sched-1", "status": "completed"},
        [{"scheduledTaskId": "s1", "title": "12-11 驗收", "enabled": True, "boundThreadId": None, "nextRunAt": "2026-12-11T02:00:00Z"}],
        now=datetime(2026, 12, 8, 1, 0, tzinfo=UTC),
    )
    ok("TAX-05 失敗即封存偵測與 settle 前守衛（攔截未來排程死綁與失敗對話）",
       sof_rep["summary"]["settled_on_failure"] == 1
       and any(c["id"] == "t-sof-1" and "settled_on_failure" in c["reasons"] for c in sof_rep["candidates"])
       and all(c["id"] != "t-ok-settled" for c in sof_rep["candidates"])
       and sg_block["allow"] is False and sg_ok["allow"] is True)

    print(f"\nthread_triage.py selftest：{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 歷史對話高風險漏斗探針（USD 0 純離線）")
    parser.add_argument("action", nargs="?", choices=("scan", "triage", "settle-guard"), help="選填子指令（預設直接執行漏斗分級）")
    parser.add_argument("--t3-json", default="", help="讀取 T3 對話清單或含 recentRuns 的單筆 JSON，查派工請加 --include-subagents（傳 `-` 代表從 stdin 讀取）")
    parser.add_argument("--thread-json", default="", help="settle-guard 用：單條對話 JSON 檔")
    parser.add_argument("--schedules-json", default="", help="settle-guard 用：排程清單 JSON 檔（選填）")
    parser.add_argument("--transcripts-dir", action="append", default=[], help="指定要掃描的對話紀錄目錄（可重複指定）")
    parser.add_argument("--scan-local", action="store_true", help="掃描本機三家預設對話紀錄目錄")
    parser.add_argument("--since", default="", help="僅納入 YYYY-MM-DD（含）之後更新的對話")
    parser.add_argument("--top", type=int, default=35, help="排入分批審計清單的高風險上限（0 代表全部納入，預設 35）")
    parser.add_argument("--batch-size", type=int, default=10, help="每批建議審計對話數（預設 10）")
    parser.add_argument("--include-subagents", action="store_true", help="納入子代理／sidechain 對話（預設僅看頂層對話）")
    parser.add_argument("--json", action="store_true", help="輸出 JSON 格式")
    parser.add_argument("--out", default="", help="將結果寫入指定檔案路徑")
    parser.add_argument("--selftest", action="store_true", help="執行內建自我測試")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    if args.action == "settle-guard":
        if not args.thread_json:
            print("settle-guard 需要 --thread-json <檔案>", file=sys.stderr)
            return 2
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from cockpit import threads_gov
        th_doc = json.loads(Path(args.thread_json).read_text(encoding="utf-8-sig"))
        th_obj = th_doc.get("thread") if isinstance(th_doc, dict) and isinstance(th_doc.get("thread"), dict) else th_doc
        scheds: list[dict[str, Any]] = []
        if args.schedules_json:
            s_doc = json.loads(Path(args.schedules_json).read_text(encoding="utf-8-sig"))
            if isinstance(s_doc, list):
                scheds = [x for x in s_doc if isinstance(x, dict)]
            elif isinstance(s_doc, dict) and isinstance(s_doc.get("tasks"), list):
                scheds = [x for x in s_doc["tasks"] if isinstance(x, dict)]
        guard_res = threads_gov.check_settle_guard(th_obj if isinstance(th_obj, dict) else {}, scheds)
        print(json.dumps(guard_res, ensure_ascii=False, indent=2) if args.json else (
            "允許 settle" if guard_res["allow"] else "拒絕 settle：\n- " + "\n- ".join(guard_res["reasons"])
        ))
        return 0 if guard_res["allow"] else 1

    records: list[dict[str, Any]] = []
    sdir = anti_rot._resolve_state_dir()
    reg_projects = mem_gate.registered_projects(sdir)

    if args.t3_json:
        raw_txt = sys.stdin.read() if args.t3_json == "-" else Path(args.t3_json).read_text(encoding="utf-8-sig")
        doc = json.loads(raw_txt)
        records.extend(parse_t3_threads(doc, since=args.since, include_subagents=args.include_subagents))

    target_dirs = [Path(p) for p in args.transcripts_dir if p]
    if args.scan_local or (not args.t3_json and not target_dirs):
        target_dirs.extend(default_local_roots(Path.home()))

    if target_dirs:
        records.extend(
            scan_transcript_dirs(
                target_dirs,
                since=args.since,
                include_subagents=args.include_subagents,
                reg_projects=reg_projects,
            )
        )

    report = build_triage_report(records, top_n=args.top, batch_size=args.batch_size)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) if args.json else format_human_report(report)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
