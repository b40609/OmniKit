# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""把一份題目檔丟給 omnikit-mem 的第一步檢索（search），輸出可交給評分程式的作答檔。

題目檔每行一個 JSON：至少要有 id、project，以及 question（整句問法）；
用自擬查詢時另給 --queries（每行 {"id": ..., "queries": ["查詢1", "查詢2", ...]}）與 --query-index（從 0 起算）。
這支只讀題目的 id、project 與問句，不讀答案欄位；不改任何狀態（索引缺或過期時會重建可重建的 index.sqlite）。

作答檔每行：{"question_id", "results": [{"rank", "source_id", "text"}], "bytes_read"}
- results：search 回的前幾筆（預設 3），text 是那一筆實際印出來的一整行
- bytes_read：這一題 search 整份輸出文字的 UTF-8 bytes（查無時是那一句「查無」的 bytes）

用法：
  uv run scripts/mem_exam.py --questions <題目.jsonl> --out <作答.jsonl> [--state-dir <狀態目錄>]
  uv run scripts/mem_exam.py --questions <題目.jsonl> --queries <查詢.jsonl> --query-index 0 --out <作答.jsonl>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))
import mem_notes
import mem_search
import statedir


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]


def answer(state: Path, project: str, query: str, limit: int) -> dict:
    domain = mem_notes.proj_domain_of(state, project, "", {})
    mem_notes.ensure_index(state, project, domain=domain, env={})
    res = mem_search.search(state, project, query, limit=limit, domain=domain, env={})
    rows = [{"rank": i + 1, "source_id": r["id"], "text": mem_search.format_line(i + 1, r)}
            for i, r in enumerate(res["results"])]
    return {"results": rows, "bytes_read": len(res["text"].encode("utf-8"))}


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="omnikit-mem 考題轉接：題目檔 → 作答檔")
    ap.add_argument("--questions", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--queries", type=Path, default=None, help="自擬查詢檔；不給就用題目的 question 整句")
    ap.add_argument("--query-index", type=int, default=0)
    ap.add_argument("--limit", type=int, default=mem_search.DEFAULT_LIMIT)
    ap.add_argument("--state-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    state = args.state_dir or (Path(os.environ["OMNIKIT_STATE_DIR"]) if os.environ.get("OMNIKIT_STATE_DIR") else statedir.state_dir())
    queries = {str(r["id"]): r["queries"] for r in load_jsonl(args.queries)} if args.queries else {}
    lines, hits, total = [], 0, 0
    for q in load_jsonl(args.questions):
        qid = str(q["id"])
        text = queries[qid][args.query_index] if queries else str(q["question"])
        ans = answer(state, str(q["project"]), text, args.limit)
        hits += bool(ans["results"])
        total += ans["bytes_read"]
        lines.append(json.dumps({"question_id": qid, **ans}, ensure_ascii=False))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    n = len(lines)
    print(f"已寫 {args.out}：{n} 題，其中 {n - hits} 題回查無；平均讀取 {total / max(1, n):.0f} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
