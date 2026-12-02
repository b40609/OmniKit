# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 結構化規格（specs/S-*.md）、considered-not-done 收件匣與 OmniKeep 唯讀雙向收件匣引擎。

嚴格對齊 Wave 2 B2 兩階段盲審鎖定契約 §5–§6 與 P2-5/P2-6：
- specs：唯一 ```json omnikit-spec 區塊，passes 必須為真 JSON bool，passes=true 時 evidence 必非空，舊檔標 legacy；
- considered-not-done：從指定標題抽取，NFKC+casefold+sha1 去重（append-last-wins），走 mem.redact 去敏與 G1–G6 盲審隔離；
- OmniKeep 雙向收件匣：只讀 ?mode=ro（嚴禁 immutable=1），kept = is_starred=1 OR swipe_up，
  lens 用 token 切分（非 SQL LIKE），item_evaluations 取最新一筆並正規化 reject->rejected，ledger 依最新 ts 去重。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_gate
import statedir
import status as status_mod

_SPEC_FENCE_RE = re.compile(r"```json[ \t]+omnikit-spec[ \t]*\r?\n([\s\S]*?)```")
_CONSIDERED_HEADINGS = frozenset({"## 考慮過沒做", "### Considered Not Done", "考慮但未做："})
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_REASON_RE = re.compile(r"(?:原因|理由|reason)\s*[:：]\s*([^；;）)]+)", re.IGNORECASE)
_REVISIT_RE = re.compile(r"(?:改判|重審|revisit(?:_when)?)\s*[:：]\s*([^；;）)]+)", re.IGNORECASE)
_LENS_SPLIT_RE = re.compile(r"[,\s;]+")
KNOWN_DECISIONS = frozenset({"approve_l2", "adopted", "on_demand", "rejected", "defer"})


# ---------- §6.1 specs/S-*.md 結構化解析 ----------

def parse_spec_file(path: Path, rel_path: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return {"id": path.stem, "path": rel_path, "status": "invalid", "reason": str(exc),
                "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
    blocks = _SPEC_FENCE_RE.findall(raw)
    if not blocks:
        return {"id": path.stem, "path": rel_path, "status": "legacy", "reason": None,
                "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
    if len(blocks) > 1:
        return {"id": path.stem, "path": rel_path, "status": "invalid", "reason": "multiple_spec_blocks",
                "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
    try:
        doc = json.loads(blocks[0])
    except ValueError as exc:
        return {"id": path.stem, "path": rel_path, "status": "invalid", "reason": f"json_error:{exc}",
                "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        return {"id": path.stem, "path": rel_path, "status": "invalid", "reason": "missing_items_list",
                "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}

    spec_id = str(doc.get("id") or path.stem).strip() or path.stem
    norm_items: list[dict[str, Any]] = []
    passed = 0
    next_ac: str | None = None
    for idx, it in enumerate(doc["items"]):
        if not isinstance(it, dict):
            return {"id": spec_id, "path": rel_path, "status": "invalid", "reason": f"item_{idx}_not_object",
                    "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
        pv = it.get("passes")
        if type(pv) is not bool:  # 嚴格排除 "true" / 1 / None
            return {"id": spec_id, "path": rel_path, "status": "invalid", "reason": f"item_{idx}_passes_not_bool",
                    "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
        ev = it.get("evidence")
        if pv is True and (not isinstance(ev, str) or not ev.strip()):
            return {"id": spec_id, "path": rel_path, "status": "invalid", "reason": f"item_{idx}_missing_evidence",
                    "total": 0, "passed": 0, "pct": None, "next_ac": None, "items": []}
        item_id = str(it.get("id") or f"AC-{idx + 1}").strip()
        if pv:
            passed += 1
        elif next_ac is None:
            next_ac = item_id
        norm_items.append({
            "id": item_id,
            "title": str(it.get("title") or it.get("description") or "").strip(),
            "passes": pv,
            "evidence": ev if isinstance(ev, str) else None,
            "verified_by": it.get("verified_by") if isinstance(it.get("verified_by"), str) else None,
        })
    total = len(norm_items)
    pct = (passed * 100 // total) if total > 0 else None
    return {
        "id": spec_id, "path": rel_path, "status": "ok", "reason": None,
        "total": total, "passed": passed, "pct": pct, "next_ac": next_ac, "items": norm_items,
    }


def collect_project_specs(state_dir: Path, project_id: str) -> dict[str, Any]:
    """彙總單一專案 specs/S-*.md，輸出吻合 snapshot.json b2.projects.<pid>.specs 契約。"""
    pdir = state_dir / "status" / status_mod.validate_project_id(project_id)
    sdir = pdir / "specs"
    if not sdir.is_dir():
        return {
            "status": "ok", "reason": None, "total_specs": 0, "legacy_specs": 0, "invalid_specs": 0,
            "items_total": 0, "items_passed": 0, "overall_pct": None, "specs": [],
        }
    specs_out: list[dict[str, Any]] = []
    legacy = invalid = items_total = items_passed = 0
    for fp in sorted(sdir.glob("S-*.md")):
        rel = fp.relative_to(pdir).as_posix()
        parsed = parse_spec_file(fp, rel)
        st = parsed["status"]
        if st == "legacy":
            legacy += 1
        elif st == "invalid":
            invalid += 1
        else:
            items_total += parsed["total"]
            items_passed += parsed["passed"]
        specs_out.append({
            "id": parsed["id"], "path": parsed["path"], "status": st,
            "total": parsed["total"], "passed": parsed["passed"],
            "pct": parsed["pct"], "next_ac": parsed["next_ac"],
        })
    overall_pct = (items_passed * 100 // items_total) if items_total > 0 else None
    return {
        "status": "ok", "reason": None,
        "total_specs": len(specs_out), "legacy_specs": legacy, "invalid_specs": invalid,
        "items_total": items_total, "items_passed": items_passed, "overall_pct": overall_pct,
        "specs": specs_out,
    }


# ---------- §6.2 considered-not-done 收尾捕捉 ----------

def considered_id(project_id: str, text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "").casefold().strip()
    digest = hashlib.sha1(f"{project_id}|{norm}".encode()).hexdigest()[:12]
    return f"C-{digest}"


def extract_considered_items(reply_text: str) -> list[dict[str, Any]]:
    """從最後一則回覆抽取標題完全等於指定 3 種格式之一的清單項。"""
    if not reply_text:
        return []
    lines = reply_text.replace("\r\n", "\n").splitlines()
    in_sec = False
    in_fence = False
    out: list[dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if s in _CONSIDERED_HEADINGS:
            in_sec = True
            continue
        if in_sec:
            if s.startswith("#") or (not s and out):
                in_sec = False
                continue
            m = _BULLET_RE.match(ln)
            if not m:
                continue
            raw_item = m.group(1).strip()
            if not raw_item or raw_item in ("無", "沒有", "none", "N/A", "-"):
                continue
            rm = _REASON_RE.search(raw_item)
            rvm = _REVISIT_RE.search(raw_item)
            core_text = re.sub(r"\s*[（(][^）)]*(?:原因|理由|reason|改判|重審|revisit)[^）)]*[）)]\s*$", "", raw_item, flags=re.IGNORECASE).strip() or raw_item
            out.append({
                "text": core_text[:200],
                "reason": rm.group(1).strip()[:160] if rm else None,
                "revisit_when": rvm.group(1).strip()[:120] if rvm else None,
            })
    return out


def considered_path(state_dir: Path, project_id: str) -> Path:
    return state_dir / "status" / status_mod.validate_project_id(project_id) / "inbox" / "considered-not-done.jsonl"


def record_considered(
    state_dir: Path,
    project_id: str,
    items: list[dict[str, Any]],
    *,
    provider: str = "claude",
    session_id: str = "",
    state_val: str = "open",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """去敏並以 append-last-wins 寫入 considered-not-done.jsonl（跳過指令口吻拒收項）。"""
    if not items:
        return {"ok": True, "added": 0}
    pid = status_mod.validate_project_id(project_id)
    target = considered_path(state_dir, pid)
    target.parent.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    rows: list[dict[str, Any]] = []
    for it in items:
        clean_text = mem.redact(str(it.get("text") or ""), state_dir=state_dir, env=env).strip()[:200]
        if not clean_text or mem._IMPERATIVE_RE.search(clean_text):
            continue
        reason = mem.redact(str(it.get("reason") or ""), state_dir=state_dir, env=env).strip() or None
        revisit = mem.redact(str(it.get("revisit_when") or ""), state_dir=state_dir, env=env).strip() or None
        rows.append({
            "v": 1,
            "id": str(it.get("id") or considered_id(pid, clean_text)),
            "date": str(it.get("date") or today)[:10],
            "project_id": pid,
            "provider": provider if provider in ("claude", "codex", "agy") else "claude",
            "session_id": session_id[:64],
            "text": clean_text,
            "reason": reason,
            "revisit_when": revisit,
            "state": state_val if state_val in ("open", "promoted", "dismissed") else "open",
        })
    if not rows:
        return {"ok": True, "added": 0}
    with status_mod.status_lock(state_dir), target.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return {"ok": True, "added": len(rows), "path": str(target)}


def capture_considered_from_hook(
    payload: dict[str, Any],
    reply_text: str,
    *,
    provider: str,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> int:
    """Stop hook 專用：先過 mem_gate G1–G6 盲審隔離，再安全捕捉 considered-not-done。"""
    allowed, _, proj = mem_gate.should_inject(payload, env=env, state_dir=state_dir, home=home)
    if not allowed or not proj:
        return 0
    items = extract_considered_items(reply_text)
    if not items:
        return 0
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    sid = str(payload.get("session_id") or payload.get("conversationId") or "")
    res = record_considered(sdir, proj["project_id"], items, provider=provider, session_id=sid, env=e)
    return int(res.get("added") or 0)


def collect_project_considered(state_dir: Path, project_id: str) -> dict[str, Any]:
    """讀取並依 append-last-wins 去重，輸出吻合 snapshot.json b2.projects.<pid>.considered 契約。"""
    path = considered_path(state_dir, project_id)
    if not path.is_file():
        return {"status": "ok", "reason": None, "open": 0, "items": []}
    by_id: dict[str, dict[str, Any]] = {}
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            with contextlib.suppress(ValueError):
                obj = json.loads(ln)
                if isinstance(obj, dict) and obj.get("id"):
                    by_id[str(obj["id"])] = obj
    except OSError as exc:
        return {"status": "error", "reason": str(exc), "open": 0, "items": []}

    items = [
        {
            "id": str(r["id"]),
            "date": str(r.get("date") or "")[:10],
            "text": str(r.get("text") or ""),
            "reason": r.get("reason"),
            "revisit_when": r.get("revisit_when"),
            "state": str(r.get("state") or "open"),
            "provider": str(r.get("provider") or "claude"),
        }
        for r in by_id.values()
    ]
    items.sort(key=lambda it: (it["date"], it["id"]), reverse=False)
    # 依盲審 §5：date 降冪、id 升冪
    items.sort(key=lambda it: it["id"])
    items.sort(key=lambda it: it["date"], reverse=True)
    open_cnt = sum(1 for it in items if it["state"] == "open")
    return {"status": "ok", "reason": None, "open": open_cnt, "items": items}


# ---------- §6.3 OmniKeep 唯讀雙向收件匣 ----------

def parse_intent_lenses(intent: str | None) -> list[str]:
    lenses: list[str] = []
    for tok in _LENS_SPLIT_RE.split(str(intent or "").strip()):
        low = tok.strip().lower()
        if low.startswith("lens:") and len(low) > 5:
            val = low[5:]
            if val not in lenses:
                lenses.append(val)
    return lenses


def normalize_decision(raw: str | None) -> tuple[str | None, str | None, bool]:
    s = str(raw or "").strip()
    if not s:
        return None, None, False
    low = s.lower()
    if low == "reject":
        return "rejected", s, False
    if low in KNOWN_DECISIONS:
        return low, s, False
    return s, s, True


def default_omnikeep_db(home: Path | None = None, env: dict[str, str] | None = None) -> Path | None:
    e = os.environ if env is None else env
    raw = str(e.get("OMNIKEEP_DB") or "").strip()
    if raw:
        return Path(raw).expanduser()
    h = home if home is not None else Path.home()
    cand = h / "Desktop" / "OmniKeep" / "omnikeep.db"
    return cand if cand.is_file() else None


def collect_omnikeep_inbox(
    *,
    db_path: Path | None = None,
    ledger_path: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 1.0,
    limit: int = 50,
) -> dict[str, Any]:
    """唯讀採集 OmniKeep 活卡＋評估＋internalized_ledger.jsonl（絕不寫鎖、絕不用 immutable=1）。"""
    t0 = time.monotonic()
    db_f = db_path if db_path is not None else default_omnikeep_db(home=home, env=env)
    led_f = ledger_path if ledger_path is not None else (db_f.parent / "internalized_ledger.jsonl" if db_f else None)
    if (db_f is None or not db_f.is_file()) and (led_f is None or not led_f.is_file()):
        return {
            "status": "unavailable", "reason": "omnikeep_not_found",
            "live_total": 0, "kept_total": 0, "must_total": 0,
            "ledger_total": 0, "ledger_bad_lines": 0,
            "ledger_by_disposition": {"internalized": 0, "dismissed": 0},
            "by_decision": {"approve_l2": 0, "adopted": 0, "on_demand": 0, "rejected": 0, "defer": 0, "none": 0, "unknown": 0},
            "items": [],
        }

    by_decision = {"approve_l2": 0, "adopted": 0, "on_demand": 0, "rejected": 0, "defer": 0, "none": 0, "unknown": 0}
    merged: dict[str, dict[str, Any]] = {}
    live_total = kept_total = must_total = 0

    # 1. 讀取 internalized_ledger.jsonl（同 item_id 取 ts 最大）
    ledger_latest: dict[str, dict[str, Any]] = {}
    ledger_bad = 0
    if led_f and led_f.is_file():
        try:
            for ln in led_f.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    ledger_bad += 1
                    continue
                if not isinstance(obj, dict) or not obj.get("item_id"):
                    ledger_bad += 1
                    continue
                iid = str(obj["item_id"])
                prev = ledger_latest.get(iid)
                if prev is None or str(obj.get("ts") or "") >= str(prev.get("ts") or ""):
                    ledger_latest[iid] = obj
        except OSError as exc:
            return {
                "status": "error", "reason": f"ledger_read_failed:{exc}",
                "live_total": 0, "kept_total": 0, "must_total": 0,
                "ledger_total": 0, "ledger_bad_lines": ledger_bad,
                "ledger_by_disposition": {"internalized": 0, "dismissed": 0},
                "by_decision": by_decision, "items": [],
            }

    ledger_by_disp = {"internalized": 0, "dismissed": 0}
    for obj in ledger_latest.values():
        disp = str(obj.get("disposition") or "").lower()
        if disp in ledger_by_disp:
            ledger_by_disp[disp] += 1

    # 2. 唯讀開啟 omnikeep.db（?mode=ro，嚴禁 immutable=1）
    if db_f and db_f.is_file():
        uri = f"file:{quote(db_f.resolve().as_posix(), safe='/:')}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=min(max(0.1, timeout_s), 1.0))
            conn.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            return {
                "status": "error", "reason": f"ro_open_failed:{exc}",
                "live_total": 0, "kept_total": 0, "must_total": 0,
                "ledger_total": len(ledger_latest), "ledger_bad_lines": ledger_bad,
                "ledger_by_disposition": ledger_by_disp, "by_decision": by_decision, "items": [],
            }
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            has_behavior = "behavior_events" in tables
            has_evals = "item_evaluations" in tables
            eval_by_item: dict[str, dict[str, Any]] = {}
            if has_evals:
                for er in conn.execute(
                    "SELECT item_id, decision, trigger_when, status, updated_at, id "
                    "FROM item_evaluations ORDER BY updated_at DESC, id DESC"
                ).fetchall():
                    iid = str(er["item_id"])
                    if iid not in eval_by_item:
                        eval_by_item[iid] = dict(er)
            if "items" in tables:
                if has_behavior:
                    sql = (
                        "SELECT i.id, i.title_l1, i.url, i.is_starred, i.intent, "
                        "EXISTS(SELECT 1 FROM behavior_events b WHERE b.item_id = i.id AND b.event_type = 'swipe_up') AS swiped_up "
                        "FROM items i WHERE i.archived_at IS NULL"
                    )
                else:
                    sql = "SELECT id, title_l1, url, is_starred, intent, 0 AS swiped_up FROM items WHERE archived_at IS NULL"
                for row in conn.execute(sql).fetchall():
                    if time.monotonic() - t0 > timeout_s:
                        break
                    live_total += 1
                    iid = str(row["id"])
                    kept = bool(row["is_starred"]) or bool(row["swiped_up"])
                    lenses = parse_intent_lenses(row["intent"])
                    if kept:
                        kept_total += 1
                    if "must" in lenses:
                        must_total += 1
                    ev = eval_by_item.get(iid) or {}
                    dec, dec_raw, is_unk = normalize_decision(ev.get("decision"))
                    if dec is None:
                        by_decision["none"] += 1
                    elif is_unk:
                        by_decision["unknown"] += 1
                    else:
                        by_decision[dec] += 1
                    merged[iid] = {
                        "item_id": iid, "source": "db",
                        "title": str(row["title_l1"] or iid), "url": str(row["url"] or ""),
                        "kept": kept, "lenses": lenses, "decision": dec, "decision_raw": dec_raw,
                        "trigger_when": ev.get("trigger_when") or None,
                        "eval_status": ev.get("status") or None, "target_project": None,
                    }
        except sqlite3.Error as exc:
            return {
                "status": "error", "reason": f"ro_query_failed:{exc}",
                "live_total": live_total, "kept_total": kept_total, "must_total": must_total,
                "ledger_total": len(ledger_latest), "ledger_bad_lines": ledger_bad,
                "ledger_by_disposition": ledger_by_disp, "by_decision": by_decision, "items": [],
            }
        finally:
            conn.close()

    # 3. 活卡以外，補入 ledger 中帶有 approve_l2 等評估或最近內化項目（活卡優先不覆蓋）
    for iid, obj in ledger_latest.items():
        if iid in merged:
            continue
        ev_d = obj.get("evaluation") if isinstance(obj.get("evaluation"), dict) else {}
        dec, dec_raw, is_unk = normalize_decision(ev_d.get("decision") or obj.get("decision"))
        if dec == "approve_l2":
            by_decision["approve_l2"] += 1
            merged[iid] = {
                "item_id": iid, "source": "ledger",
                "title": str(obj.get("title_l1") or obj.get("title") or iid),
                "url": str(obj.get("url") or obj.get("source_url") or ""),
                "kept": False, "lenses": [], "decision": dec, "decision_raw": dec_raw,
                "trigger_when": ev_d.get("trigger_when") or None,
                "eval_status": ev_d.get("status") or None,
                "target_project": obj.get("target_project") or None,
            }

    items = list(merged.values())
    # 依盲審 §5：kept 降冪、decision=="approve_l2" 優先、item_id 升冪
    items.sort(key=lambda it: (0 if it["kept"] else 1, 0 if it["decision"] == "approve_l2" else 1, it["item_id"]))
    return {
        "status": "ok", "reason": None,
        "live_total": live_total, "kept_total": kept_total, "must_total": must_total,
        "ledger_total": len(ledger_latest), "ledger_bad_lines": ledger_bad,
        "ledger_by_disposition": ledger_by_disp,
        "by_decision": by_decision,
        "items": items[:limit],
    }


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description="OmniKit 規格、considered-not-done 與 OmniKeep 雙向收件匣工具")
    ap.add_argument("--state-dir", type=Path, default=None)
    sub = ap.add_subparsers(dest="cmd")

    p_sp = sub.add_parser("specs")
    p_sp.add_argument("--project", required=True)
    p_co = sub.add_parser("considered")
    p_co.add_argument("--project", required=True)
    p_ca = sub.add_parser("considered-add")
    p_ca.add_argument("--project", required=True)
    p_ca.add_argument("--text", required=True)
    p_ca.add_argument("--reason", default="")
    p_ca.add_argument("--revisit-when", default="")
    p_ca.add_argument("--provider", default="claude")
    p_ok = sub.add_parser("omnikeep")
    p_ok.add_argument("--db", type=Path, default=None)

    args = ap.parse_args(argv)
    st = args.state_dir if args.state_dir is not None else statedir.state_dir()
    if args.cmd == "specs":
        out = collect_project_specs(st, args.project)
    elif args.cmd == "considered":
        out = collect_project_considered(st, args.project)
    elif args.cmd == "considered-add":
        out = record_considered(st, args.project, [{"text": args.text, "reason": args.reason, "revisit_when": args.revisit_when}], provider=args.provider)
    elif args.cmd == "omnikeep":
        out = collect_omnikeep_inbox(db_path=args.db)
    else:
        ap.print_help()
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("status", "ok") != "error" and out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
