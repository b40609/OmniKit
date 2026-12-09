"""工具名冊三層處理與 omnikit-lab（2026-12-08 定案 Q4、Q7）的 pytest。

- validate：公開名冊不收 pending 卡（治理檢查擋 CI），真實名冊目前 0 張
- _omnikit：設了 OMNIKIT_LAB 才併入 lab 的卡與漏斗；壞卡略過；同 id 以公開名冊為準
- digest：lab 一段的提示、併入 lab 的 pending 卡
- record_decision：正式回寫（不指定資料目錄）時，approve_l2 的草稿與漏斗寫進 lab，不碰公開名冊
- build：評估紀錄面板不列 data/evals/README.md
- tiers.py：自我測試（三層規則、快照、輸出）
"""
from __future__ import annotations

import importlib
import io
import sys
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
EVAL = ROOT / "engine" / "skills" / "omnikit-eval" / "scripts"
for p in (SCRIPTS, EVAL):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import _omnikit
import validate

PENDING = "id: {id}\nname: {id}\nslots: [{slot}]\nstatus: pending\nadded: '2026-11-01'\nurl: https://github.com/o/{id}\n"


def write_card(folder: Path, tid: str, slot: str = "browser", body: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{tid}.yaml"
    path.write_text(body if body is not None else PENDING.format(id=tid, slot=slot), encoding="utf-8")
    return path


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """假的 omnikit-lab：一張合格草稿、一張槽位不存在、一張跟公開卡同 id；結束後還原 _omnikit。"""
    root = tmp_path / "omnikit-lab"
    write_card(root / "data" / "tools", "lab-draft-ok", slot="memory")
    write_card(root / "data" / "tools", "lab-draft-bad-slot", slot="no-such-slot")
    write_card(root / "data" / "tools", "exa", slot="browser")
    (root / "data" / "funnel").mkdir(parents=True)
    monkeypatch.setenv("OMNIKIT_LAB", str(root))
    importlib.reload(_omnikit)
    yield root
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)


def test_public_roster_rejects_pending_cards(tmp_path):
    data = tmp_path / "data"
    write_card(data / "tools", "draft-x")
    (data / "tools" / "kept.yaml").write_text(
        "id: kept\nname: K\nslots: [browser]\nstatus: rejected\ndecided_at: '2026-11-04'\nreason: r\nadded: '2026-11-04'\n",
        encoding="utf-8")
    errs = validate.check_public_roster(data)
    assert len(errs) == 1 and "draft-x.yaml" in errs[0] and "omnikit-lab" in errs[0]
    assert any("draft-x.yaml" in e and "pending" in e for e in validate.check_governance(data))
    assert validate.check_public_roster(tmp_path / "no-data") == []


def test_real_public_roster_has_no_pending_cards():
    assert validate.check_public_roster(ROOT / "data") == []
    statuses = {validate.load_yaml(p)["status"] for p in (ROOT / "data" / "tools").glob("*.yaml")}
    assert "pending" not in statuses and statuses <= {"default", "trial", "on_demand", "assess", "rejected", "retired"}


def test_without_lab_only_public_roster(monkeypatch):
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)
    assert _omnikit.LAB is None
    assert _omnikit.FUNNEL == _omnikit.ROOT / "data" / "funnel"
    assert _omnikit.DRAFT_TOOLS == _omnikit.ROOT / "data" / "tools"
    assert not any(t.get("lab") for t in _omnikit.roster()["tools"].values())


def test_lab_cards_merge_into_roster(lab, capsys):
    assert _omnikit.LAB == lab
    assert _omnikit.FUNNEL == lab / "data" / "funnel"
    assert _omnikit.DRAFT_TOOLS == lab / "data" / "tools"
    tools = _omnikit.roster()["tools"]
    assert tools["lab-draft-ok"]["lab"] is True and tools["lab-draft-ok"]["status"] == "pending"
    assert "lab-draft-bad-slot" not in tools
    assert "名冊沒有這些槽位：no-such-slot" in capsys.readouterr().err
    assert tools["exa"]["status"] == "default" and not tools["exa"].get("lab")


def run_digest(*args) -> str:
    import digest
    out = io.StringIO()
    saved = sys.argv
    sys.argv = ["digest", "--no-usage", *args]
    try:
        with redirect_stdout(out):
            digest.main()
    finally:
        sys.argv = saved
    return out.getvalue()


def test_digest_lab_section(lab):
    text = run_digest("--today", "2027-06-01")
    assert "## 待評草稿（omnikit-lab）" in text and "1 張併進上面各段" in text
    assert "`lab-draft-ok`：lab-draft-ok｜memory｜pending" in text


def test_digest_hint_without_lab(monkeypatch):
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    importlib.reload(_omnikit)
    text = run_digest()
    assert "沒設 OMNIKIT_LAB：只看公開名冊" in text and "## 評估漏斗" not in text


def test_record_decision_approve_l2_writes_draft_into_lab(lab):
    import record_decision
    importlib.reload(record_decision)
    before = sorted(p.name for p in (ROOT / "data" / "tools").glob("*.yaml"))
    res = record_decision.record_decision({
        "schema_version": "1.0", "tool_id": "lab-probe-tool", "target_repo": "acme/lab-probe-tool",
        "target_url": "https://github.com/acme/lab-probe-tool", "decision": "approve_l2",
        "decision_note": "pytest", "decided_at": "2026-12-09", "slots": ["browser"],
    }, state_dir=lab / "state")
    assert res["status"] == "ok", res
    assert Path(res["card_path"]) == lab / "data" / "tools" / "lab-probe-tool.yaml"
    assert Path(res["layer2_todo_path"]) == lab / "data" / "funnel" / "layer2-todo.md"
    assert validate.load_yaml(Path(res["card_path"]))["status"] == "pending"
    assert sorted(p.name for p in (ROOT / "data" / "tools").glob("*.yaml")) == before
    assert not (ROOT / "data" / "funnel").exists()


def test_build_eval_panel_skips_readme():
    import build
    html = build.eval_panel({"repo": "o/r"})
    assert "data/evals/README.md" not in html and "data/evals/2026-11-04-browser-u1.md" in html


def test_tiers_selftest():
    import tiers
    out = io.StringIO()
    with redirect_stdout(out):
        assert tiers.selftest() == 0
    assert "✗" not in out.getvalue()


# ---------- R1 審查（2026-12-09）B1–B4 回歸 ----------

@pytest.fixture
def pub_lab(tmp_path, monkeypatch):
    """假的公開倉（複製真名冊的 data/）＋空 lab；用 OMNIKIT_HOME 指過去，真 repo 與真 lab 都不碰。
    回傳 setup(lab=True/False)，結束後還原 _omnikit 與 record_decision。"""
    import shutil
    pub, lab_dir = tmp_path / "pub", tmp_path / "lab"
    shutil.copytree(ROOT / "data", pub / "data", ignore=shutil.ignore_patterns("profiles", "funnel"))
    (pub / "data" / "profiles").mkdir()
    shutil.copytree(ROOT / "data" / "profiles" / "default", pub / "data" / "profiles" / "default")
    (lab_dir / "data" / "tools").mkdir(parents=True)
    (lab_dir / "data" / "funnel").mkdir(parents=True)
    monkeypatch.setenv("OMNIKIT_HOME", str(pub))
    import record_decision

    def setup(use_lab):
        if use_lab:
            monkeypatch.setenv("OMNIKIT_LAB", str(lab_dir))
        else:
            monkeypatch.delenv("OMNIKIT_LAB", raising=False)
        importlib.reload(_omnikit)
        importlib.reload(record_decision)
        assert _omnikit.ROOT == pub
        return record_decision, pub, lab_dir

    yield setup
    monkeypatch.delenv("OMNIKIT_LAB", raising=False)
    monkeypatch.delenv("OMNIKIT_HOME", raising=False)
    importlib.reload(_omnikit)
    importlib.reload(record_decision)


def decision(tid, kind, **extra):
    return {"schema_version": "1.0", "tool_id": tid, "target_repo": f"acme/{tid}",
            "target_url": f"https://github.com/acme/{tid}", "decision": kind, "decided_at": "2026-12-09",
            **({"trigger_when": "t"} if kind == "on_demand" else {}), **extra}


def test_r1_b1_approve_l2_without_lab_refuses_public_pending(pub_lab, tmp_path):
    rd, pub, _ = pub_lab(use_lab=False)
    res = rd.record_decision(decision("new-pending-leak", "approve_l2", slots=["browser"]), state_dir=tmp_path / "s")
    assert res["status"] == "error" and "OMNIKIT_LAB" in res["error"]
    assert not (pub / "data" / "tools" / "new-pending-leak.yaml").exists()
    assert validate.check_public_roster(pub / "data") == []


def test_r1_b1_bad_lab_draft_is_not_written_and_roster_stays_usable(pub_lab, tmp_path):
    rd, pub, lab_dir = pub_lab(use_lab=True)
    write_card(lab_dir / "data" / "tools", "bad-extra", body=(
        "id: bad-extra\nname: Bad\nslots: [browser]\nstatus: pending\nadded: '2026-11-04'\nextra_unknown_field: 1\n"))
    r2 = rd.record_decision(decision("bad-extra", "on_demand"), state_dir=tmp_path / "s")
    assert r2["status"] == "error" and "tool.schema.json" in r2["error"] and "extra_unknown_field" in r2["error"]
    assert not (pub / "data" / "tools" / "bad-extra.yaml").exists()
    r3 = rd.record_decision(decision("clean-tool", "on_demand"), state_dir=tmp_path / "s")
    assert r3["status"] == "ok", r3
    assert validate.check(pub / "data")[0] == []


def test_r1_b1_non_mapping_lab_draft_returns_error(pub_lab, tmp_path):
    rd, pub, lab_dir = pub_lab(use_lab=True)
    write_card(lab_dir / "data" / "tools", "list-card", body="- a\n- b\n")
    res = rd.record_decision(decision("list-card", "reject"), state_dir=tmp_path / "s")
    assert res["status"] == "error" and "不是 YAML 物件" in res["error"]
    assert not (pub / "data" / "tools" / "list-card.yaml").exists()


def test_r1_b1_post_check_failure_restores_public_card(pub_lab, tmp_path, monkeypatch):
    rd, pub, _ = pub_lab(use_lab=True)
    path = pub / "data" / "tools" / "exa.yaml"
    before = path.read_bytes()
    real_check, calls = validate.check, []

    def flaky_check(data, state=None):
        calls.append(data)
        return (["boom"], None) if len(calls) > 1 else real_check(data, state=state)

    monkeypatch.setattr(rd.validate, "check", flaky_check)
    res = rd.record_decision(decision("exa", "reject"), state_dir=tmp_path / "s")
    assert res["status"] == "error" and "已還原 exa.yaml" in res["error"]
    assert path.read_bytes() == before
    res = rd.record_decision(decision("brand-new-tool", "reject"), state_dir=tmp_path / "s")
    assert res["status"] == "error" and not (pub / "data" / "tools" / "brand-new-tool.yaml").exists()


def test_r1_b2_repo_only_decision_hits_lab_draft_with_other_id(pub_lab, tmp_path):
    rd, pub, lab_dir = pub_lab(use_lab=True)
    write_card(lab_dir / "data" / "tools", "stanford-storm", body=(
        "id: stanford-storm\nname: STORM\nslots: [memory]\nstatus: pending\n"
        "url: https://github.com/stanford-oval/storm\nnotes: existing\nadded: '2026-11-04'\n"))
    repo_only = {"schema_version": "1.0", "target_repo": "stanford-oval/storm",
                 "target_url": "https://github.com/stanford-oval/storm", "decided_at": "2026-12-09"}
    res = rd.record_decision({**repo_only, "decision": "approve_l2"}, state_dir=tmp_path / "s")
    assert res["status"] == "ok" and res["tool_id"] == "stanford-storm"
    assert sorted(p.name for p in (lab_dir / "data" / "tools").glob("*.yaml")) == ["stanford-storm.yaml"]
    res = rd.record_decision({**repo_only, "decision": "reject"}, state_dir=tmp_path / "s")
    assert res["status"] == "ok" and res["tool_id"] == "stanford-storm"
    card = validate.load_yaml(pub / "data" / "tools" / "stanford-storm.yaml")
    assert card["status"] == "rejected" and card["slots"] == ["memory"] and card["notes"].startswith("existing")
    assert str(card["added"]) == "2026-11-04"
    assert not (pub / "data" / "tools" / "storm.yaml").exists()


TIER_SLOTS = {"product-research": {"id": "product-research", "name": "產品研究", "focus": "frozen"},
              "dev-workflow": {"id": "dev-workflow", "name": "開發流程", "focus": "active"}}


def test_r1_b3_tier2_groups_by_active_known_slot():
    import tiers
    cards = {"ria": {"id": "ria", "name": "RIA", "slots": ["product-research", "dev-workflow"], "status": "pending"},
             "ghost": {"id": "ghost", "name": "G", "slots": ["no-such-slot", "dev-workflow"], "status": "pending"}}
    res = tiers.classify(cards, {}, TIER_SLOTS, None, {}, {}, {}, date(2026, 12, 9))
    assert {r["id"]: (r["tier"], r["slot"]) for r in res["tools"]} == {"ria": (2, "dev-workflow"), "ghost": (2, "dev-workflow")}
    md = tiers.render_md(res, {"today": "2026-12-09", "snapshot": "none"}, TIER_SLOTS, {})
    tier2 = md.split("## 第二層")[1].split("## 第三層")[0]
    assert "product-research" not in tier2 and "no-such-slot" not in tier2
    assert "### 開發流程（`dev-workflow`，2 張）" in tier2


def test_r1_b3_same_id_as_public_decided_card_is_screened():
    import tiers
    cards = {"ria": {"id": "ria", "name": "RIA", "slots": ["dev-workflow"], "status": "pending"},
             "exa": {"id": "exa", "name": "Exa", "slots": ["dev-workflow"], "status": "pending",
                     "url": "https://example.com/other-spelling"}}
    public = {"ria": {"id": "ria", "slots": ["dev-workflow"], "status": "rejected"},
              "exa": {"id": "exa", "slots": ["dev-workflow"], "status": "default", "url": "https://exa.ai"}}
    res = tiers.classify(cards, public, TIER_SLOTS, None, {}, {}, {}, date(2026, 12, 9))
    rows = {r["id"]: r for r in res["tools"]}
    for tid in ("ria", "exa"):
        assert rows[tid]["tier"] == 1 and rows[tid]["screened_by"] == ["duplicate_of_decided"]
        assert rows[tid]["duplicate_of"] == tid


def test_r1_b4_tiers_tolerates_broken_inputs(tmp_path, capsys):
    import tiers
    cards_dir = tmp_path / "cards"
    write_card(cards_dir, "bad", body="id: bad\n  broken: : yaml\n")
    write_card(cards_dir, "listy", body="- a\n- b\n")
    write_card(cards_dir, "odd", body="id: odd\nname: Odd\nslots: memory\nstatus: pending\nurl: 42\n")
    cards = tiers.load_cards(cards_dir)
    assert list(cards) == ["odd"] and cards["odd"]["slots"] == ["memory"] and cards["odd"]["url"] is None
    funnel = tmp_path / "funnel"
    (funnel / "layer1").mkdir(parents=True)
    (funnel / "layer1" / "x.json").write_text("{}", encoding="utf-8")
    (funnel / "layer1" / "y.json").write_text("{not json", encoding="utf-8")
    (funnel / "layer1" / "z.json").write_text("[1, 2]", encoding="utf-8")
    (funnel / "evidence").mkdir()
    (funnel / "evidence" / "e.yaml").write_text("tool: odd\ncards: oops\n", encoding="utf-8")
    (funnel / "evidence" / "f.yaml").write_text("cards: [1, {direction: '+'}]\n", encoding="utf-8")
    (funnel / "decisions.yaml").write_text(
        "tools:\n  odd: {fail: malicious}\n  meh: {fail: not-a-reason}\n  junk: 3\n", encoding="utf-8")
    layer1, evidence, decisions = tiers.load_funnel(funnel)
    assert layer1 == {"x": {"recommendation": None, "summary": ""}}
    assert evidence == {"odd": {"cards": 0, "plus": 0, "minus": 0}, "f": {"cards": 1, "plus": 1, "minus": 0}}
    assert list(decisions) == ["odd"]
    assert "略過（讀不懂）" in capsys.readouterr().err
    today = date(2026, 12, 9)
    assert tiers._days("2026-12-01T00:00:00Z", today) == 8
    assert tiers._days("not-a-date", today) is None and tiers._days(None, today) is None
    assert tiers._gh_brief({"github": {"stars": None}}).startswith("★?")
    assert tiers._gh_brief({"github": {"license": "MIT"}}).startswith("★?、MIT")
    snap = {"repos": {"o/a": {"stars": None, "pushed": "2026-12-01T00:00:00Z"}, "o/b": "garbage"}}
    two = {"a": {"id": "a", "slots": ["dev-workflow"], "url": "https://github.com/o/a"},
           "b": {"id": "b", "slots": "dev-workflow", "url": "https://github.com/o/b"}}
    rows = {r["id"]: r for r in tiers.classify(two, {}, TIER_SLOTS, snap, {}, {}, {}, today)["tools"]}
    # 缺 archived、stars 是 None、pushed 是完整時間戳：不崩潰，只判得出的規則（沒授權）
    assert rows["a"]["screened_by"] == ["no_license"] and "low_adoption" not in rows["a"]["flags"]
    assert rows["b"]["flags"] == ["no_snapshot"] and rows["b"]["slot"] == "dev-workflow"
    tiers.render_md({"tools": list(rows.values()), "summary": tiers.classify(two, {}, TIER_SLOTS, snap, {}, {}, {}, today)["summary"]},
                    {"today": "2026-12-09", "snapshot": "x"}, TIER_SLOTS, {})


# ---------- R2 審查（2026-12-09）R2-B1、R2-B2 回歸 ----------

def test_r2_b1_list_fields_keep_strings_whole_and_reject_bad_types(pub_lab, tmp_path):
    rd, pub, lab_dir = pub_lab(use_lab=True)
    tools = lab_dir / "data" / "tools"
    write_card(tools, "str-src", body=(
        "id: str-src\nname: StrSrc\nslots: browser\nstatus: pending\nsources: interview\nadded: '2026-11-04'\n"))
    res = rd.record_decision(decision("str-src", "on_demand"), state_dir=tmp_path / "s")
    assert res["status"] == "ok", res
    card = validate.load_yaml(pub / "data" / "tools" / "str-src.yaml")
    assert card["sources"] == ["interview", "omnikeep"] and card["slots"] == ["browser"]
    for tid, field in (("int-slots", "slots: 123\n"), ("bool-src", "slots: [browser]\nsources: true\n")):
        write_card(tools, tid, body=f"id: {tid}\nname: X\n{field}status: pending\nadded: '2026-11-04'\n")
        res = rd.record_decision(decision(tid, "reject"), state_dir=tmp_path / "s")
        assert res["status"] == "error" and "要是清單或單一字串" in res["error"], res
        assert not (pub / "data" / "tools" / f"{tid}.yaml").exists()
    # payload 的 slots 亂給（數字）只是忽略，不拋 TypeError
    res = rd.record_decision(decision("payload-int-slots", "on_demand", slots=123), state_dir=tmp_path / "s")
    assert res["status"] == "ok", res


def test_r2_b1_lookup_prefers_public_card_then_explicit_tool_id(pub_lab, tmp_path):
    rd, _, lab_dir = pub_lab(use_lab=True)
    # lab 草稿 id 排在前面、網址跟公開卡 bmad 同一個 repo（合集 repo 的情況）
    write_card(lab_dir / "data" / "tools", "aaa-bmad-plugin", body=(
        "id: aaa-bmad-plugin\nname: A\nslots: [browser]\nstatus: pending\n"
        "url: https://github.com/bmad-code-org/BMAD-METHOD\nadded: '2026-11-04'\n"))
    repo_only = {"schema_version": "1.0", "target_repo": "bmad-code-org/BMAD-METHOD", "decided_at": "2026-12-09"}
    res = rd.record_decision({**repo_only, "decision": "approve_l2"}, state_dir=tmp_path / "s")
    assert res["status"] == "ok" and res["tool_id"] == "bmad", res
    res = rd.record_decision({**repo_only, "decision": "approve_l2", "tool_id": "aaa-bmad-plugin"}, state_dir=tmp_path / "s")
    assert res["status"] == "ok" and res["tool_id"] == "aaa-bmad-plugin", res


def test_r2_b2_tiers_type_edges(tmp_path):
    import tiers
    today = date(2026, 12, 9)
    cards_dir = tmp_path / "cards"
    write_card(cards_dir, "s-str", body=(
        "id: s-str\nname: S1\nslots: [dev-workflow]\nstatus: pending\nsources: data/evals/2026-11-27-trial-expiry.md\n"))
    write_card(cards_dir, "s-int", body="id: s-int\nname: S2\nslots: [dev-workflow]\nstatus: pending\nsources: 123\n")
    loaded = tiers.load_cards(cards_dir)
    assert loaded["s-str"]["sources"] == ["data/evals/2026-11-27-trial-expiry.md"] and loaded["s-int"]["sources"] == []
    rows = {r["id"]: r for r in tiers.classify(loaded, {}, TIER_SLOTS, None, {}, {}, {}, today)["tools"]}
    assert rows["s-str"]["label"] == tiers.LABEL_TESTED and rows["s-str"]["eval_docs"] == ["2026-11-27-trial-expiry"]
    assert rows["s-int"]["label"] == tiers.LABEL_EXTERNAL
    # classify 直接收到沒正規化的 sources（數字）也不崩潰
    raw = {"r": {"id": "r", "slots": ["dev-workflow"], "status": "pending", "sources": 123}}
    assert tiers.classify(raw, {}, TIER_SLOTS, None, {}, {}, {}, today)["tools"][0]["tier"] == 2
    for stars in (True, False):
        snap = {"repos": {"o/b": {"archived": False, "license": "MIT", "pushed": "2026-12-08", "stars": stars}}}
        row = tiers.classify({"b": {"id": "b", "slots": ["dev-workflow"], "url": "https://github.com/o/b"}},
                             {}, TIER_SLOTS, snap, {}, {}, {}, today)["tools"][0]
        assert "low_adoption" not in row["flags"] and tiers._gh_brief(row).startswith("★?、MIT")
        assert tiers.priority_key(row)[3] == 0
    assert tiers.star_count({"stars": 50}) == 50 and tiers.star_count({"stars": "50"}) is None
    funnel = tmp_path / "f"
    (funnel / "layer1").mkdir(parents=True)
    (funnel / "layer1" / "m.json").write_text('{"recommendation": ["reject"], "summary": {"x": 1}}', encoding="utf-8")
    (funnel / "decisions.yaml").write_text("tools:\n  m:\n    fail: [malicious]\n  n:\n    fail: {a: 1}\n", encoding="utf-8")
    layer1, evidence, decisions = tiers.load_funnel(funnel)
    assert layer1 == {"m": {"recommendation": None, "summary": ""}} and decisions == {}
    slots = {**TIER_SLOTS, "memory": {"id": "memory", "name": "記憶", "focus": "active"}}
    res = tiers.classify({"m": {"id": "m", "slots": ["memory"], "status": "pending"}}, {}, slots, None,
                         {"m": {"recommendation": ["reject"]}}, evidence, decisions, today)
    assert res["tools"][0]["layer1"] is None and res["tools"][0]["tier"] == 3
    assert "`m`" in tiers.render_md(res, {"today": "2026-12-09", "snapshot": "x"}, slots, {})
    assert "m（客觀；第三層優先 3 張）" in tiers.render_todo(res, slots, {}, "2026-12-09")
