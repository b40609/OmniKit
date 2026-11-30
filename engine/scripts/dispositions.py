# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""工具決定帳（Q4）：五種處置（disposition）對卡片 status 的對照、套用處置、找出拖太久的 pending 與到期的改判日。

五種處置與 omnikit-watch／competitor_watch 的五選一同名，評估（omnikit-eval）與巡檢共用這一份對照：

  adopt_or_integrate     直接導入或改接      -> trial（給 trigger_when 時改 on_demand）
  steal_pattern          只借鏡模式          -> rejected，並記 pattern_taken（借了什麼、落在哪個檔）
  replace_or_retire      取代或退役現任      -> 現任 retired（有挑戰者時挑戰者 trial 並寫 replaces）
  watch_with_trigger     帶改判條件觀望      -> assess，recheck_on 必填（recheck_when 寫條件）
  dismiss_with_evidence  附證據排除          -> rejected

pending 的起算日是 pending_since；沒寫就用 added（不回頭大量改寫舊卡）。超過 14 天算拖太久，
validate.py 印軟警告、digest.py 每週列最舊 10 張讓使用者勾處置。

用法：
  uv run engine/scripts/dispositions.py table                      印對照表（JSON）
  uv run engine/scripts/dispositions.py pending [--days 14] [--today YYYY-MM-DD] [--json]
  uv run engine/scripts/dispositions.py due [--today YYYY-MM-DD] [--json]
  uv run engine/scripts/dispositions.py apply <卡片 id> <處置> --reason <理由> [--recheck-on 日期] [--recheck-when 條件]
        [--pattern-taken 借了什麼] [--incumbent 現任 id] [--trigger-when 觸發條件] [--today 日期] [--write]
      預設只印套用後的卡片（不寫檔）；加 --write 才寫回 data/tools/<id>.yaml。
  uv run engine/scripts/dispositions.py --selftest
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TOOL_SCHEMA = ROOT / "engine" / "schema" / "tool.schema.json"
PENDING_STALE_DAYS = 14
TRIAL_DAYS = 14

# 處置 -> 套用後卡片的 status；label 是給人看的一句話（與 competitor_watch 的五選一同義）
DISPOSITIONS: dict[str, dict] = {
    "adopt_or_integrate": {"status": "trial", "label": "直接導入或改接現有方案（進試用；給觸發條件時收為按需備案）"},
    "steal_pattern": {"status": "rejected", "label": "只借鏡關鍵模式或規格，工具本身不收（記 pattern_taken）"},
    "replace_or_retire": {"status": "retired", "label": "取代或退役現任（現任 retired；有挑戰者時挑戰者進試用）"},
    "watch_with_trigger": {"status": "assess", "label": "暫不動作，寫明可檢驗的改判條件與改判日（recheck_on 必填）"},
    "dismiss_with_evidence": {"status": "rejected", "label": "明確排除，記下反例與現任差距免日後重踩"},
}

# 卡片寫了 disposition 時，status 只能是這些（套用之後可能再往前走，例如試用轉正成 default）
ALLOWED_STATUS: dict[str, frozenset[str]] = {
    "adopt_or_integrate": frozenset({"trial", "on_demand", "default"}),
    "steal_pattern": frozenset({"rejected"}),
    "replace_or_retire": frozenset({"retired", "trial", "default"}),
    "watch_with_trigger": frozenset({"assess"}),
    "dismiss_with_evidence": frozenset({"rejected"}),
}

# 換處置時先清掉：上一個處置留下的附屬欄位，再由新處置重寫自己需要的
DISPOSITION_FIELDS = ("recheck_on", "recheck_when", "pattern_taken", "trial_until", "trigger_when", "replaces")
# 有寫就要是真的日期（schema 的 pattern 只管格式）
DATE_FIELDS = ("pending_since", "recheck_on")
# 這些 status 不再看改判日
CLOSED_STATUS = frozenset({"rejected", "retired"})


class Loader(yaml.SafeLoader):
    """日期維持字串（跟 validate.py 一樣），交給 schema 的 pattern 檢查。"""


Loader.yaml_implicit_resolvers = {
    key: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _iso(d: date | str) -> str:
    return d if isinstance(d, str) else d.isoformat()


def _as_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 查詢


def pending_since(card: dict) -> str | None:
    """pending 卡的起算日：pending_since，沒寫或不是真的日期（例如 2026-02-30）就退回 added；不是 pending 回 None。"""
    if not isinstance(card, dict) or card.get("status") != "pending":
        return None
    d = _as_date(card.get("pending_since")) or _as_date(card.get("added"))
    return d.isoformat() if d else None


def pending_age(card: dict, today: date | str) -> int | None:
    since = pending_since(card)
    if since is None:
        return None
    return (_as_date(today) - date.fromisoformat(since)).days


def stale_pending(tools, today: date | str, days: int = PENDING_STALE_DAYS) -> list[dict]:
    """pending 超過 days 天的卡，最舊的在前（同一天依 id 排）。每筆：{id, name, since, age, source, slots}。"""
    rows = []
    for card in tools:
        age = pending_age(card, today)
        if age is None or age <= days:
            continue
        rows.append({
            "id": card.get("id"), "name": card.get("name") or card.get("id"),
            "since": pending_since(card), "age": age,
            "source": "pending_since" if _as_date(card.get("pending_since")) else "added",
            "slots": list(card.get("slots") or []),
        })
    return sorted(rows, key=lambda r: (r["since"], str(r["id"])))


def due_rechecks(tools, today: date | str) -> list[dict]:
    """recheck_on 已到（<= today）的卡，最早到期的在前。每筆：{id, name, status, recheck_on, recheck_when, overdue}。
    已排除或退役（rejected／retired）的卡就算殘留 recheck_on 也不列。"""
    t = _as_date(today)
    rows = []
    for card in tools:
        if not isinstance(card, dict) or card.get("status") in CLOSED_STATUS:
            continue
        d = _as_date(card.get("recheck_on"))
        if d is None or d > t:
            continue
        rows.append({
            "id": card.get("id"), "name": card.get("name") or card.get("id"), "status": card.get("status"),
            "recheck_on": d.isoformat(), "recheck_when": card.get("recheck_when") or "",
            "overdue": (t - d).days,
        })
    return sorted(rows, key=lambda r: (r["recheck_on"], str(r["id"])))


def date_problems(card: dict) -> list[str]:
    """pending_since、recheck_on 有寫就要是真的日期：schema 的 pattern 擋不到 2026-02-30 這種。validate 當錯誤。"""
    if not isinstance(card, dict):
        return []
    out = []
    for key in DATE_FIELDS:
        value = card.get(key)
        if value is None:
            continue
        try:
            date.fromisoformat(str(value))
        except ValueError:
            out.append(f"{key}「{value}」不是存在的日期（要寫 YYYY-MM-DD）")
    return out


def card_problems(card: dict) -> list[str]:
    """schema 管不到的跨欄位規則：日期要存在（date_problems），寫了 disposition 時 status 要對得上（status_problems）。
    apply() 兩種都硬擋；validate.py 只把日期問題當錯誤，處置／status 不一致只提醒。"""
    return date_problems(card) + status_problems(card)


def status_problems(card: dict) -> list[str]:
    """寫了 disposition 時 status 要在 ALLOWED_STATUS 裡。回傳問題文字清單。"""
    disp = card.get("disposition") if isinstance(card, dict) else None
    if not disp or disp not in ALLOWED_STATUS:
        return []  # 沒寫或寫錯值交給 schema 報
    status = card.get("status")
    if status not in ALLOWED_STATUS[disp]:
        allowed = "／".join(sorted(ALLOWED_STATUS[disp]))
        return [f"disposition「{disp}」的卡片 status 應是 {allowed}，現在是「{status}」"]
    return []


# ---------------------------------------------------------------- 套用


def _schema_validator():
    from jsonschema import Draft202012Validator
    return Draft202012Validator(json.loads(TOOL_SCHEMA.read_text(encoding="utf-8")))


def _finish(card: dict, *, disposition: str, status: str, reason: str, today: str) -> dict:
    card["status"] = status
    card["disposition"] = disposition
    card["reason"] = reason
    card["decided_at"] = today
    card.pop("pending_since", None)  # 已經有處置，不再算 pending
    card.pop("ring", None)           # ring 由 status 推導，舊值可能跟新 status 不一致
    for key in DISPOSITION_FIELDS:   # 上一個處置的附屬欄位，由這次的處置重寫
        card.pop(key, None)
    return card


def apply(card: dict, disposition: str, *, reason: str, today: date | str | None = None,
          recheck_on: date | str | None = None, recheck_when: str | None = None,
          pattern_taken: str | None = None, incumbent: dict | None = None,
          trigger_when: str | None = None, trial_days: int = TRIAL_DAYS) -> dict[str, dict]:
    """套用處置，回傳 {卡片 id: 套用後的卡片}（深拷貝，不動傳入的 dict、不寫檔）。

    - adopt_or_integrate：card -> trial，trial_until = today + trial_days；給 trigger_when 時改 on_demand。
    - steal_pattern：card -> rejected，pattern_taken 必填。
    - replace_or_retire：有 incumbent 時 incumbent -> retired、card -> trial 並寫 replaces；
      沒有 incumbent 時 card 自己就是要退役的現任 -> retired。
    - watch_with_trigger：card -> assess，recheck_on 必填（應晚於今天），recheck_when 建議寫。
    - dismiss_with_evidence：card -> rejected，reason 寫證據。
    套用後每張卡都過 tool.schema.json 與 card_problems()，不過就 ValueError（例如進試用卻沒有槽位）。
    """
    if disposition not in DISPOSITIONS:
        raise ValueError(f"不認得的處置「{disposition}」；可用：{'、'.join(DISPOSITIONS)}")
    if not (reason or "").strip():
        raise ValueError("reason 必填：寫判定理由或排除證據")
    today_s = _iso(today or date.today())
    out: dict[str, dict] = {}
    c = copy.deepcopy(card)

    if disposition == "adopt_or_integrate":
        if trigger_when:
            _finish(c, disposition=disposition, status="on_demand", reason=reason, today=today_s)
            c["trigger_when"] = trigger_when
        else:
            _finish(c, disposition=disposition, status="trial", reason=reason, today=today_s)
            c["trial_until"] = (date.fromisoformat(today_s) + timedelta(days=trial_days)).isoformat()
    elif disposition == "steal_pattern":
        if not (pattern_taken or "").strip():
            raise ValueError("steal_pattern 要寫 pattern_taken：借了什麼模式、落在哪個檔")
        _finish(c, disposition=disposition, status="rejected", reason=reason, today=today_s)
        c["pattern_taken"] = pattern_taken
    elif disposition == "replace_or_retire":
        if incumbent is not None:
            if incumbent.get("id") == c.get("id"):
                raise ValueError("incumbent 不能是同一張卡")
            inc = _finish(copy.deepcopy(incumbent), disposition=disposition, status="retired",
                          reason=f"由 {c.get('id')} 取代：{reason}", today=today_s)
            out[inc["id"]] = inc
            _finish(c, disposition=disposition, status="trial", reason=reason, today=today_s)
            c["replaces"] = inc["id"]
            c["trial_until"] = (date.fromisoformat(today_s) + timedelta(days=trial_days)).isoformat()
        else:
            _finish(c, disposition=disposition, status="retired", reason=reason, today=today_s)
    elif disposition == "watch_with_trigger":
        if not recheck_on:
            raise ValueError("watch_with_trigger 要寫 recheck_on（改判日）")
        r = _as_date(recheck_on)
        if r is None:
            raise ValueError(f"recheck_on 不是日期：{recheck_on}")
        if r <= date.fromisoformat(today_s):
            raise ValueError(f"recheck_on（{r}）要晚於今天（{today_s}）")
        _finish(c, disposition=disposition, status="assess", reason=reason, today=today_s)
        c["recheck_on"] = r.isoformat()
        if recheck_when:
            c["recheck_when"] = recheck_when
    else:  # dismiss_with_evidence
        _finish(c, disposition=disposition, status="rejected", reason=reason, today=today_s)

    out[c["id"]] = c
    check = _schema_validator()
    problems = []
    for cid, doc in out.items():
        problems += [f"{cid}: {'/'.join(map(str, e.absolute_path)) or '(整份)'}: {e.message}" for e in check.iter_errors(doc)]
        problems += [f"{cid}: {p}" for p in card_problems(doc)]
    if problems:
        raise ValueError("套用後的卡片不合格：" + "；".join(problems))
    return out


# ---------------------------------------------------------------- 讀寫名冊


def load_card(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=Loader)


def load_tools(data: Path) -> list[dict]:
    out = []
    for p in sorted((data / "tools").glob("*.yaml")):
        try:
            doc = load_card(p)
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


def _dump(doc: dict) -> str:
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=1000)


def write_card(path: Path, doc: dict) -> None:
    """跟 record_decision.py 同一種寫法：safe_dump、保留欄位順序、原子替換。

    注意：safe_dump 重寫整份檔案，原卡片裡的 YAML 註解（# 開頭）會遺失。2026-11-30 名冊 174 張卡只有 2 張含 #，
    所以不換成保留註解的寫法；要保留註解的卡請手改，或寫回後自己補。
    """
    write_cards([(path, doc)])


def write_cards(items: list[tuple[Path, dict]]) -> None:
    """一次寫多張卡，全有或全無：先全部寫成暫存檔，再逐一替換；任何一步失敗就把已替換的卡還原成原內容、
    刪掉暫存檔，再把錯誤往上丟（不會留下「現任已退役、挑戰者沒進試用」的半套狀態）。"""
    originals: dict[Path, bytes | None] = {p: (p.read_bytes() if p.is_file() else None) for p, _ in items}
    tmps: list[Path] = []
    replaced: list[Path] = []
    try:
        for path, doc in items:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmps.append(tmp)
            tmp.write_text(_dump(doc), encoding="utf-8", newline="\n")
        for (path, _), tmp in zip(items, tmps):
            os.replace(tmp, path)
            replaced.append(path)
    except BaseException:
        for path in reversed(replaced):
            old = originals[path]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(old)
        for tmp in tmps:
            tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- CLI


def _utf8():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def cmd_apply(args) -> int:
    data = args.data
    path = data / "tools" / f"{args.id}.yaml"
    if not path.is_file():
        print(f"找不到卡片：{path}", file=sys.stderr)
        return 2
    card = load_card(path)
    # 卡內 id 必須等於檔名 id：不然 apply() 回傳的 key 會把卡寫到別的檔名
    if not isinstance(card, dict) or card.get("id") != args.id:
        got = card.get("id") if isinstance(card, dict) else None
        print(f"卡片 id「{got}」跟命令列給的「{args.id}」不同（{path}）；沒有寫任何檔", file=sys.stderr)
        return 2
    incumbent = None
    if args.incumbent:
        ipath = data / "tools" / f"{args.incumbent}.yaml"
        if not ipath.is_file():
            print(f"找不到現任卡片：{ipath}", file=sys.stderr)
            return 2
        incumbent = load_card(ipath)
        if not isinstance(incumbent, dict) or incumbent.get("id") != args.incumbent:
            got = incumbent.get("id") if isinstance(incumbent, dict) else None
            print(f"現任卡片 id「{got}」跟 --incumbent 給的「{args.incumbent}」不同（{ipath}）；沒有寫任何檔",
                  file=sys.stderr)
            return 2
    try:
        result = apply(card, args.disposition, reason=args.reason, today=args.today,
                       recheck_on=args.recheck_on, recheck_when=args.recheck_when,
                       pattern_taken=args.pattern_taken, incumbent=incumbent, trigger_when=args.trigger_when)
    except ValueError as e:
        print(f"沒有套用：{e}", file=sys.stderr)
        return 1
    # 寫檔一律用檔名 id（命令列給的 id），不靠卡內 id 決定路徑
    by_file = {args.id: result.get(args.id)}
    if args.incumbent:
        by_file[args.incumbent] = result.get(args.incumbent)
    if set(by_file) != set(result) or any(doc is None for doc in by_file.values()):
        print(f"沒有套用：套用結果的卡片（{'、'.join(result)}）跟命令列給的（{'、'.join(by_file)}）對不上",
              file=sys.stderr)
        return 2
    if args.write:
        try:
            write_cards([(data / "tools" / f"{fid}.yaml", doc) for fid, doc in by_file.items()])
        except OSError as e:
            print(f"寫回失敗，已還原所有卡片：{e}", file=sys.stderr)
            return 1
        print(f"已寫回 {len(by_file)} 張卡：{'、'.join(by_file)}（請再跑 uv run engine/scripts/validate.py）")
    else:
        print("（預覽，沒寫檔；加 --write 才寫回）")
        for cid, doc in result.items():
            print(f"--- data/tools/{cid}.yaml")
            print(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=1000), end="")
    return 0


def cmd_pending(args) -> int:
    rows = stale_pending(load_tools(args.data), args.today, args.days)
    if args.json:
        print(json.dumps({"days": args.days, "today": _iso(args.today), "total": len(rows), "items": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print(f"pending 超過 {args.days} 天：{len(rows)} 張")
    for r in rows:
        print(f"- {r['id']}：{r['age']} 天（自 {r['since']}，取自 {r['source']}）")
    return 0


def cmd_due(args) -> int:
    rows = due_rechecks(load_tools(args.data), args.today)
    if args.json:
        print(json.dumps({"today": _iso(args.today), "total": len(rows), "items": rows}, ensure_ascii=False, indent=2))
        return 0
    print(f"改判日到期：{len(rows)} 張")
    for r in rows:
        print(f"- {r['id']}（{r['status']}）：改判日 {r['recheck_on']}" + (f"，條件：{r['recheck_when']}" if r["recheck_when"] else ""))
    return 0


def selftest() -> int:
    fails: list[str] = []

    def check(name, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
        if not ok:
            fails.append(name)

    def raises(fn):
        try:
            fn()
        except ValueError as e:
            return str(e)
        return None

    today = "2026-11-30"
    base = {"id": "demo-tool", "name": "Demo", "kind": "cli", "slots": ["browser"], "status": "pending",
            "added": "2026-11-04", "url": "https://example.com/demo"}
    inc = {"id": "old-tool", "name": "Old", "slots": ["browser"], "status": "default", "added": "2026-10-01",
           "reason": "原本的預設", "decided_at": "2026-10-01", "ring": "adopt"}

    check("對照表：五種處置都有 status 與允許清單",
          set(DISPOSITIONS) == set(ALLOWED_STATUS) and all(DISPOSITIONS[k]["status"] in ALLOWED_STATUS[k] for k in DISPOSITIONS))
    check("對照表：與 tool.schema.json 的 disposition enum 一致",
          set(json.loads(TOOL_SCHEMA.read_text(encoding="utf-8"))["properties"]["disposition"]["enum"]) == set(DISPOSITIONS))

    r = apply(base, "adopt_or_integrate", reason="實測勝出", today=today)["demo-tool"]
    check("adopt_or_integrate -> trial，trial_until 兩週後", r["status"] == "trial" and r["trial_until"] == "2026-12-14"
          and r["disposition"] == "adopt_or_integrate" and r["decided_at"] == today)
    check("apply 不動傳入的卡", base["status"] == "pending" and "disposition" not in base)
    r = apply(base, "adopt_or_integrate", reason="按需", today=today, trigger_when="要截長網頁時")["demo-tool"]
    check("adopt_or_integrate＋trigger_when -> on_demand", r["status"] == "on_demand" and r["trigger_when"] == "要截長網頁時")
    check("adopt_or_integrate：沒有槽位不能進試用",
          (raises(lambda: apply({**base, "slots": []}, "adopt_or_integrate", reason="x", today=today)) or "").find("slots") >= 0)

    check("steal_pattern 沒寫 pattern_taken 會擋", raises(lambda: apply(base, "steal_pattern", reason="x", today=today)) is not None)
    r = apply(base, "steal_pattern", reason="只取快照 ref 模式", today=today, pattern_taken="ref 選取 -> scripts/x.py")["demo-tool"]
    check("steal_pattern -> rejected 並記 pattern_taken", r["status"] == "rejected" and r["pattern_taken"].startswith("ref"))

    out = apply(base, "replace_or_retire", reason="新版更輕", today=today, incumbent=inc)
    check("replace_or_retire＋現任：現任 retired、挑戰者 trial＋replaces",
          out["old-tool"]["status"] == "retired" and "ring" not in out["old-tool"]
          and out["demo-tool"]["status"] == "trial" and out["demo-tool"]["replaces"] == "old-tool")
    r = apply(inc, "replace_or_retire", reason="自建方案過重，退役", today=today)
    check("replace_or_retire 沒有挑戰者：卡片自己 retired", r["old-tool"]["status"] == "retired" and len(r) == 1)
    check("replace_or_retire：現任不能是自己", raises(lambda: apply(inc, "replace_or_retire", reason="x", today=today, incumbent=inc)) is not None)

    check("watch_with_trigger 沒寫 recheck_on 會擋", raises(lambda: apply(base, "watch_with_trigger", reason="x", today=today)) is not None)
    check("watch_with_trigger 改判日不能是今天或更早",
          raises(lambda: apply(base, "watch_with_trigger", reason="x", today=today, recheck_on=today)) is not None)
    r = apply({**base, "pending_since": "2026-11-10"}, "watch_with_trigger", reason="等 v2",
              today=today, recheck_on="2027-01-15", recheck_when="發佈 v2.0 正式版")["demo-tool"]
    check("watch_with_trigger -> assess，寫 recheck_on／recheck_when，移除 pending_since",
          r["status"] == "assess" and r["recheck_on"] == "2027-01-15" and r["recheck_when"] == "發佈 v2.0 正式版"
          and "pending_since" not in r)

    r = apply(base, "dismiss_with_evidence", reason="Windows 不支援（README 第 3 節）", today=today)["demo-tool"]
    check("dismiss_with_evidence -> rejected", r["status"] == "rejected")
    check("不認得的處置會擋", raises(lambda: apply(base, "keep", reason="x", today=today)) is not None)
    check("reason 空白會擋", raises(lambda: apply(base, "dismiss_with_evidence", reason="  ", today=today)) is not None)

    check("card_problems：disposition 與 status 對不上會報",
          card_problems({**base, "disposition": "steal_pattern"}) != [] and card_problems({**base}) == []
          and card_problems({**base, "status": "rejected", "disposition": "dismiss_with_evidence"}) == [])

    watched = apply(base, "watch_with_trigger", reason="等 v2", today=today, recheck_on="2027-01-15", recheck_when="v2")
    redo = apply(watched["demo-tool"], "dismiss_with_evidence", reason="v2 也不行", today=today)["demo-tool"]
    check("改判清掉上一個處置的欄位（recheck_on／recheck_when）", "recheck_on" not in redo and "recheck_when" not in redo)
    check("不存在的日期：card_problems 報出、pending 退回 added",
          card_problems({**base, "pending_since": "2026-02-30"}) != []
          and pending_since({**base, "pending_since": "2026-02-30"}) == "2026-11-04")

    tools = [
        {**base, "id": "a-old", "added": "2026-11-04"},
        {**base, "id": "b-reset", "added": "2026-11-04", "pending_since": "2026-11-25"},
        {**base, "id": "c-edge", "added": "2026-11-16"},            # 剛好 14 天：不算
        {**base, "id": "d-older", "added": "2026-10-20"},
        {**inc, "id": "e-default", "added": "2026-01-01"},           # 不是 pending
        {**base, "id": "f-watch", "status": "assess", "recheck_on": "2026-11-30", "recheck_when": "v2"},
        {**base, "id": "g-watch", "status": "assess", "recheck_on": "2026-12-01"},
    ]
    rows = stale_pending(tools, today)
    check("stale_pending：超過 14 天、最舊在前、pending_since 優先於 added",
          [r["id"] for r in rows] == ["d-older", "a-old"] and rows[1]["source"] == "added" and rows[0]["age"] == 41)
    check("pending_age：pending_since 有寫就用它", pending_age(tools[1], today) == 5)
    due = due_rechecks(tools, today)
    check("due_rechecks：recheck_on <= 今天才列", [r["id"] for r in due] == ["f-watch"] and due[0]["overdue"] == 0)

    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        (data / "tools").mkdir(parents=True)
        write_card(data / "tools" / "demo-tool.yaml", base)
        rc = cmd_apply(argparse.Namespace(data=data, id="demo-tool", disposition="dismiss_with_evidence",
                                          reason="證據", today=today, recheck_on=None, recheck_when=None,
                                          pattern_taken=None, incumbent=None, trigger_when=None, write=False))
        check("CLI apply 預設不寫檔", rc == 0 and load_card(data / "tools" / "demo-tool.yaml")["status"] == "pending")
        rc = cmd_apply(argparse.Namespace(data=data, id="demo-tool", disposition="dismiss_with_evidence",
                                          reason="證據", today=today, recheck_on=None, recheck_when=None,
                                          pattern_taken=None, incumbent=None, trigger_when=None, write=True))
        written = load_card(data / "tools" / "demo-tool.yaml")
        check("CLI apply --write 寫回且日期維持字串", rc == 0 and written["status"] == "rejected"
              and written["added"] == "2026-11-04" and isinstance(written["decided_at"], str))

    print(f"\n{'全部通過' if not fails else f'失敗 {len(fails)} 項'}（dispositions.py selftest）")
    return 1 if fails else 0


def main(argv=None) -> int:
    _utf8()
    if argv is None:
        argv = sys.argv[1:]
    if "--selftest" in argv:
        return selftest()
    parser = argparse.ArgumentParser(description="工具決定帳：處置對照、套用處置、拖太久的 pending、到期的改判日")
    parser.add_argument("--data", type=Path, default=ROOT / "data", help="資料目錄，預設是 repo 的 data/")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("table", help="印五種處置的對照表（JSON）")
    p = sub.add_parser("pending", help="列出 pending 超過 N 天的卡")
    p.add_argument("--days", type=int, default=PENDING_STALE_DAYS)
    p.add_argument("--today", type=date.fromisoformat, default=date.today())
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("due", help="列出改判日已到的卡")
    p.add_argument("--today", type=date.fromisoformat, default=date.today())
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("apply", help="對一張卡套用處置（預設預覽，--write 才寫回）")
    p.add_argument("id")
    p.add_argument("disposition", choices=list(DISPOSITIONS))
    p.add_argument("--reason", required=True)
    p.add_argument("--today", type=date.fromisoformat, default=date.today())
    p.add_argument("--recheck-on")
    p.add_argument("--recheck-when")
    p.add_argument("--pattern-taken")
    p.add_argument("--incumbent", help="replace_or_retire：被取代的現任卡片 id")
    p.add_argument("--trigger-when", help="adopt_or_integrate：給了就收為按需備案（on_demand）")
    p.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    args.data = args.data.resolve()
    if args.cmd == "table":
        print(json.dumps({k: {"status": v["status"], "allowed_status": sorted(ALLOWED_STATUS[k]), "label": v["label"]}
                          for k, v in DISPOSITIONS.items()}, ensure_ascii=False, indent=2))
        return 0
    return {"pending": cmd_pending, "due": cmd_due, "apply": cmd_apply}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
