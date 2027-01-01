"""以虛構帳號驗證上線、下線、授權、計畫隔離與探測紀錄。"""
import json
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import accounts
import dispatch
import homes
import model_roster as roster
import pool_setup
import routing_compiler

DATA = ROOT / "data"
POL = dispatch.policy(DATA)
PRIORS = routing_compiler.load_priors(DATA)
# 新型號轉正後仍用虛構、未分級的後繼型號測試完整探測隔離。
MID = "gpt-9.9-example"
CLS = "codex-example"
POL["probe_classes"][CLS] = {**POL["model_classes"]["codex-astra63"], "model": MID}
IID = "example"


def profile():
    return {"instances": {IID: {"driver": "codex", "classes": ["codex-sol"], "owner": "self",
                                "probe_classes": [CLS]}}}


def catalog():
    return {"providers": [{"providerInstanceId": IID, "driverKind": "codex", "canRunChildTask": True,
                           "models": [{"id": MID, "options": [
                               {"id": "reasoningEffort", "values": ["high", "persistent"]},
                               {"id": "serviceTier", "values": ["default", "priority"]}]}]}]}


def test_roster_detects_losses_additions_and_partial_catalog():
    doc = catalog()
    p = doc["providers"][0]
    rows = roster.providers(doc)
    result = roster.compare(POL, profile(), rows, PRIORS, {})
    assert result["issues"] == [IID]
    observed = result["instances"][IID]
    assert observed["missing"] == ["codex-sol"]
    assert "verify.route" in observed["affected"]
    assert set(observed["models"][MID]["tiers"].values()) == {None}
    p["omittedModels"] = 2
    partial = roster.compare(POL, profile(), rows, PRIORS, {})["instances"][IID]
    assert partial["unconfirmed"] == ["codex-sol"] and "missing" not in partial
    p.pop("omittedModels")
    assert roster.compare(POL, {}, rows, PRIORS, {})["instances"][IID]["status"] == "unregistered"
    assert roster.compare(POL, profile(), {}, PRIORS, {})["instances"][IID]["status"] == "absent"
    p["canRunChildTask"] = False
    assert roster.compare(POL, profile(), rows, PRIORS, {})["instances"][IID]["status"] == "disabled"
    doc["providers"].append(p)
    with pytest.raises(ValueError):
        roster.providers(doc)


def test_disabled_claude_and_exclusions_block_third_party():
    mine = {"instances": {"cl_a": {"classes": [], "driver": "claudeAgent"}},
            "exclude_models": ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"]}
    providers = roster.providers({"providers": [
        {"providerInstanceId": "cl_a", "driverKind": "claudeAgent", "canRunChildTask": False,
         "models": [{"id": "claude-opus-5-5"}]}]})
    report = roster.compare(POL, mine, providers, PRIORS, {})
    assert report["issues"] == []
    assert "architecture.route" in report["instances"]["cl_a"]["affected"]
    inv = {"instances": {"ag_main": {"driver": "antigravity", "models": [
        {"id": "claude-opus-5-5"}, {"id": "claude-sonnet-5-5"}, {"id": "gemini-4-carbon"}]}}}
    cands = routing_compiler._extract_candidates(POL, mine, PRIORS, inventory=inv)
    assert cands and not any(c["model"].startswith("claude-") for c in cands)


def test_antigravity_same_bucket_uses_available_opus_version():
    sonnet = "claude-sonnet-5-5"
    opus = "claude-opus-5-6"
    for available in ([opus, sonnet], ["claude-opus-5-5", opus, sonnet]):
        status, reason = accounts.model_status(sonnet, available, {}, {}, {"gemini-4-hydrogen", opus},
                                               driver="antigravity")
        assert status == "filtered" and opus in reason
    assert accounts.model_status(sonnet, [opus, sonnet], {}, {}, {sonnet}, driver="antigravity")[0] == "keep"
    assert accounts.model_status(sonnet, [opus, sonnet], {"exclude_models": [opus]}, {}, set(),
                                 driver="antigravity")[0] == "keep"


def test_inventory_requires_matching_opus_version_for_undeclared_class():
    mine = profile()
    models = [{"id": "claude-opus-5-5-high"}]
    inv = {"instances": {"ag_main": {"driver": "antigravity", "models": models}}}

    def candidates():
        return {c["class"] for c in routing_compiler._extract_candidates(POL, mine, PRIORS, inventory=inv)}

    assert "antigravity-opus" not in candidates()
    models.append({"id": "claude-opus-5-6-high"})
    assert "antigravity-opus" in candidates()
    mine["exclude_models"] = ["claude-opus-5-6"]
    assert "antigravity-opus" not in candidates()


def test_probe_only_excludes_native_alias_compiler_and_legacy_probe():
    pol = deepcopy(POL)
    pol["model_classes"]["auto:" + MID] = {"model": MID, "driver": "codex"}
    for cls in [CLS, "auto:" + MID]:
        assert dispatch.instances_for(pol, profile(), cls, agent="codex") == []
    inv = {"instances": {IID: {"driver": "codex", "models": [{"id": MID}]}}}
    cands = routing_compiler._extract_candidates(pol, profile(), PRIORS, inventory=inv)
    assert cands and not any(c["model"] == MID for c in cands)
    assert not accounts.probe_plan(catalog(), [], profile(), {}, pol=POL)[0]["steps"]
    mine = profile()
    mine["instances"][IID]["classes"].append(CLS)
    assert any("probe_classes" in e for e in dispatch.check(POL, mine, t3={}))
    pol["levels"]["medium"]["route"].append({"class": CLS, "thinking": "high"})
    assert any("只開放探測" in e for e in dispatch.check(pol, t3={}))


@pytest.mark.parametrize("change", [
    {"owner": "other"}, {"usage_scope": "manual_only"}, {"classes": []}, {"probe_classes": []},
    {"driver": "antigravity"}, {"probe_classes": CLS}, {"usage_scope": "fallback_only"},
])
def test_catalog_cannot_authorize(change):
    mine = profile()
    mine["instances"][IID].update(change)
    with pytest.raises(ValueError):
        roster.probe_target(POL, mine, roster.providers(catalog()), {}, IID, CLS)


def test_probe_requires_explicit_high_and_default():
    p = catalog()
    opts = p["providers"][0]["models"][0]["options"]
    rows = roster.providers(p)
    assert roster.probe_target(POL, profile(), rows, {}, IID, CLS)["options"] == {
        "reasoningEffort": "high", "serviceTier": "default"}
    for option in opts:
        value = option["values"].pop(0)
        assert CLS in roster.compare(POL, profile(), rows, PRIORS, {})["instances"][IID]["unsupported_options"]
        with pytest.raises(ValueError):
            roster.probe_target(POL, profile(), rows, {}, IID, CLS)
        option["values"].append(value)
    for prev in ({"status": "denied"}, {"ok": True, "level": "high"}):
        with pytest.raises(ValueError):
            roster.probe_target(POL, profile(), rows, {IID: {"models": {MID: prev}}}, IID, CLS)


def test_probe_cli_and_pending(tmp_path, monkeypatch, capsys):
    env = homes.isolated_environ(tmp_path)
    state = Path(env["HOME"])
    f = state / "catalog.json"
    f.write_text(json.dumps(catalog()), encoding="utf-8")
    args = SimpleNamespace(cmd="roster", catalog=str(f), check=True)
    assert roster.run(args, POL, profile(), DATA, state) == 1
    assert json.loads(capsys.readouterr().out)["issues"] == [IID]
    args = SimpleNamespace(cmd="brief", catalog=str(f), task="readonly", probe=[IID, CLS],
                           track=True, author_class=None, force_review=None, override_floor=False)
    monkeypatch.setattr(roster.account_pool, "load_dispatch_state", lambda state: {"accounts": {}})
    row = {"id": IID, "driver": "codex", "classes": ["codex-sol"], "in_t3": True}
    monkeypatch.setattr(accounts, "by_id", lambda rows: {IID: row})
    monkeypatch.setattr(accounts, "annotate", lambda *a, **kw: ([row], lambda *a: (False, "quota"), None))
    assert roster.run(args, POL, profile(), DATA, state) == 2
    assert "額度" in capsys.readouterr().out and not dispatch.pending_dir(state).exists()
    monkeypatch.setattr(roster, "check_live", lambda *a: None)
    assert roster.run(args, POL, profile(), DATA, state) == 0
    result = json.loads(capsys.readouterr().out)
    pending = json.loads((dispatch.pending_dir(state) / (result["brief_id"] + ".json")).read_text("utf-8"))
    assert pending["origin"] == "probe"
    log = SimpleNamespace(origin="field", verdict="pass")
    dispatch.apply_pending(log, pending, POL)
    assert log.origin == "probe" and log.cls == CLS
    record = dispatch.make_record(POL, log, "test", "example", "example", mine=profile())
    assert record["model"] == MID and record["origin"] == "probe"
    log.origin = "field"
    with pytest.raises(SystemExit, match="模型類別不存在"):
        dispatch.make_record(POL, log, "test", "example", "example", mine=profile())


def test_probe_blocks_depleted_account(tmp_path, monkeypatch):
    state = Path(homes.isolated_environ(tmp_path)["HOME"])
    target = roster.probe_target(POL, profile(), roster.providers(catalog()), {}, IID, CLS)
    row = {"id": IID, "driver": "codex", "classes": ["codex-sol"], "in_t3": True}
    monkeypatch.setattr(accounts, "annotate", lambda *a, **kw: ([row], lambda *a: (True, ""), None))
    monkeypatch.setattr(accounts, "by_id", lambda rows: {IID: row})
    monkeypatch.setattr(roster.account_pool, "codex_quotas", lambda *a, **kw: {})
    monkeypatch.setattr(roster.account_pool, "select_claude_instance", lambda *a, **kw: {})
    monkeypatch.setattr(roster.account_pool, "depleted_instances", lambda sel: {IID})
    with pytest.raises(ValueError, match="額度耗盡"):
        roster.check_live(POL, profile(), DATA, state, target)


def test_upgrade_decisions_apply_keep_collect_and_ask_only_on_material_tradeoffs():
    rule = POL["model_upgrades"]["codex-astra"]
    assert dispatch.upgrade_decision({**rule, "high_impact": True}) == "apply"
    assert dispatch.upgrade_decision({**rule, "evidence": ""}) == "collect_evidence"
    assert dispatch.upgrade_decision({**rule, "comparison": {"price": "better"}}) == "collect_evidence"
    equal = dict.fromkeys(rule["comparison"], "equal")
    assert dispatch.upgrade_decision({**rule, "comparison": equal, "irreversible": True}) == "keep"
    assert dispatch.upgrade_decision({**rule, "comparison": {**equal, "price": "worse"}}) == "keep"
    trade = {**rule, "comparison": {**rule["comparison"], "new_limit": "worse"}}
    assert dispatch.upgrade_decision(trade) == "keep"
    for key in ["high_impact", "irreversible"]:
        assert dispatch.upgrade_decision({**trade, key: True}) == "ask"
    assert dispatch.preferred_classes({**POL, "model_upgrades": {"codex-astra": trade}}, "codex-astra") == ["codex-astra"]


def test_fast_deadline_is_per_instance_and_exclusive():
    deadline = "2026-12-31T00:00:00+08:00"
    mine = profile()
    account = mine["instances"][IID]
    account["codex_priority_until"] = deadline
    before = datetime.fromisoformat("2026-12-30T15:59:59.999999+00:00")
    assert dispatch.codex_service_tier(mine, IID, before) == "priority"
    assert dispatch.codex_service_tier(mine, IID, datetime.fromisoformat(deadline)) == "default"
    assert dispatch.codex_service_tier(mine, IID, datetime.fromisoformat("2027-01-01T00:00:00Z")) == "default"
    assert dispatch.codex_service_tier(mine, "other", before) == "default"
    for raw in ["2026-12-31T00:00:00", "invalid", datetime(2026, 12, 31), False]:
        account["codex_priority_until"] = raw
        assert dispatch.codex_service_tier(mine, IID, before) == "default"
        assert any("codex_priority_until" in e for e in dispatch.check(POL, mine, t3={}))


def test_astra_promotion_and_fallback_across_formal_routes():
    pol = dispatch.policy(DATA)
    mine = {"instances": {IID: {"driver": "codex", "classes": ["codex-sol", "codex-astra63", "codex-astra"],
                                "codex_priority_until": "2099-01-01T00:00:00+08:00"}}}
    assert routing_compiler.resolve_model_prior("gpt-6.3-astra", PRIORS)["tiers"] == dict.fromkeys(
        ("coding", "reasoning", "review"), "T1")
    assert "codex-astra63" not in pol["probe_classes"]
    assert pol["model_classes"]["codex-astra63"]["manual_modes"] == ["persistent"]
    compiled = routing_compiler.compile_plan(pol, mine, PRIORS)
    groups = [d["candidates"] for d in compiled["duties"].values()] + list(compiled["reviews_by_level"].values())
    pairs = [[o["class"] for o in group if o["class"] in ("codex-astra", "codex-astra63")] for group in groups]
    assert any(len(pair) == 2 for pair in pairs)
    assert all(pair == ["codex-astra63", "codex-astra"] for pair in pairs if len(pair) == 2)
    table = dispatch.resolved(pol, mine, "codex")
    blocked = dispatch.resolved(pol, mine, "codex", judge=lambda i, mid: (mid != "gpt-6.3-astra", "unavailable"))
    high = {"synthesis", "major-change", "accounting", "risk", "orders", "design-decision"}
    xhigh = {"hard-bug", "acceptance-loop", "architecture"}
    for task in high | xhigh:
        p = dispatch.brief_pick(pol, mine, table, None, task)["primary"]
        assert (p["model"], p["thinking"], p["trial"]) == ("gpt-6.3-astra", "high" if task in high else "xhigh", None)
        assert p["options"] == {"serviceTier": "priority"}
        assert dispatch.brief_pick(pol, mine, blocked, None, task)["primary"]["model"] == "gpt-6.2-astra"
    for level in table.values():
        for opt in level["options"]:
            if opt["class"] == "codex-astra":
                assert opt["fallback_for"] == "codex-astra63" and opt["skip"]
    # 既有計畫即使只引用舊類別也要自動升級，保留角色限制。
    old = {"class": "codex-astra", "thinking": "high", "tasks": ["risk"], "trial": "gpt-shadow"}
    assert dispatch.upgrade_options(pol, [old]) == [
        {"class": "codex-astra63", "thinking": "high", "tasks": ["risk"]}, {**old, "fallback_for": "codex-astra63"}]


def test_external_controller_never_becomes_a_provider_or_model():
    doc = catalog()
    doc["providers"].append({"providerInstanceId": "external_example", "driverKind": "muse",
                             "canRunChildTask": False, "models": []})
    report = roster.compare(POL, profile(), roster.providers(doc), PRIORS, {})
    assert set(report["instances"]) == {IID}
    assert report["upgrades"]["codex-astra"]["decision"] == "apply"
    ctrl = report["controller_evaluation"]["omi"]
    assert ctrl["scope"] == "outside_t3" and ctrl["cost_bucket"] == "controller_subscription"
    assert "quota_delta" in ctrl["metrics"] and "independent_review" in ctrl["delegate"]
    assert not {"omi", "muse"} & (POL["model_classes"].keys() | POL["probe_classes"].keys())
    assert "model" not in ctrl and "tiers" not in ctrl


def test_t3_live_probe_override_reaches_roster(tmp_path):
    env = homes.isolated_environ(tmp_path)
    home = Path(env["HOME"])
    overrides = home / "dispatch" / "overrides.yaml"
    overrides.parent.mkdir()
    overrides.write_text(yaml.safe_dump({"instance_overrides": {
        IID: {**profile()["instances"][IID], "tos_ack": "example"},
    }}), encoding="utf-8")
    mine = dispatch.effective_personal(state=home, home=home, environ=env, data=DATA, pol=POL,
                                       t3={IID: {"driver": "codex", "enabled": True}})
    rows = roster.providers(catalog())
    observed = roster.compare(POL, mine, rows, PRIORS, {})["instances"][IID]
    assert observed["probe_classes"] == [CLS]
    assert observed["classes"] == ["codex-sol"]
    assert MID not in observed["advertised_only"]
    assert roster.probe_target(POL, mine, rows, {}, IID, CLS)["model"] == MID
    rows[IID]["models"][0]["options"][0]["values"].remove("high")
    assert CLS in roster.compare(POL, mine, rows, PRIORS, {})["instances"][IID]["unsupported_options"]
    with pytest.raises(ValueError, match="high"):
        roster.probe_target(POL, mine, rows, {}, IID, CLS)


@pytest.mark.parametrize("raw, expected", [
    ("2026-12-31T00:00:00+08:00", "priority"),
    ("null", "default"),
])
def test_yaml_priority_deadline(raw, expected):
    mine = profile()
    account = mine["instances"][IID]
    account.update(yaml.safe_load(f"codex_priority_until: {raw}"))
    before = datetime.fromisoformat("2026-12-30T15:59:59+00:00")
    assert dispatch.codex_service_tier(mine, IID, before) == expected
    assert dispatch.codex_service_tier(mine, IID, datetime.fromisoformat("2026-12-30T16:00:00Z")) == "default"
    assert not any("codex_priority_until" in e for e in dispatch.check(POL, mine, t3={}))


def test_codex_defaults_prefer_astra63_and_keep_astra_fallback(tmp_path):
    env = homes.isolated_environ(tmp_path)
    live = accounts.infer_t3_instance_classes(IID, "codex", POL, home=env["HOME"], environ=env)
    setup = pool_setup.infer_classes_for_instance("codex", [], POL)
    assert live == setup
    assert live.index("codex-astra63") < live.index("codex-astra")
    assert pool_setup.infer_classes_for_instance("codex", ["gpt-6.2-astra"], POL) == ["codex-astra"]
