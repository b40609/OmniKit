# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""dispatch roster / brief --probe，僅消費 T3 目錄投影，不改設定或自動套用計畫。"""
import json
import sys
from pathlib import Path

import account_pool
import accounts
import dispatch
import routing_compiler


def providers(doc):
    """保留與 policy 相關的 driver，拒絕重複或缺欄造成的假下線。"""
    result = {}
    for p in doc["providers"]:
        driver = p["driverKind"]
        if driver not in accounts.PRIMARY_DRIVERS:
            continue
        iid = p["providerInstanceId"]
        if not isinstance(iid, str) or not iid or iid in result or not isinstance(p["canRunChildTask"], bool):
            raise ValueError("實例重複或不可判讀")
        models = p["models"]
        if not isinstance(models, list) or len({m["id"] for m in models}) != len(models):
            raise ValueError("模型清單重複或不可判讀")
        for m in models:
            if not isinstance(m["id"], str) or not m["id"]:
                raise ValueError("模型 id 不完整")
            options = m.get("options") or []
            if (len({o["id"] for o in options}) != len(options)
                    or any(not isinstance(o["values"], list)
                           or not all(isinstance(v, str) for v in o["values"]) for o in options)):
                raise ValueError("模型選項不可判讀")
        result[iid] = p
    if not result:
        raise ValueError("缺少支援的 provider，請取得完整目錄")
    return result


def impact(pol, classes):
    """列出政策引用位置，包含有條件的備援，不推論它一定是首選。"""
    return sorted({f"{level}.{role}"
                   for level, spec in pol["levels"].items()
                   for role in ("prework", "route", "second_opinion")
                   for opt in dispatch.upgrade_options(pol, spec.get(role, []))
                   if opt["class"] in classes})


def option_gaps(pol, cls, model, probe, service_tier="default"):
    cfg = pol["model_classes"].get(cls) or pol["probe_classes"][cls]
    opts = {o["id"]: o["values"] for o in model.get("options") or []}
    required = {"high"} if probe else {
        opt["thinking"] for level in pol["levels"].values()
        for role in ("prework", "route", "second_opinion")
        for opt in dispatch.upgrade_options(pol, level.get(role, [])) if opt["class"] == cls
    }
    gaps = required.difference(opts.get(dispatch.thinking_option(cfg["driver"]), []))
    if cfg["driver"] == "codex" and "default" not in opts.get("serviceTier", ["default"]):
        gaps.add("serviceTier=default")
    if cfg["driver"] == "codex" and service_tier == "priority" and "priority" not in opts.get("serviceTier", []):
        gaps.add("serviceTier=priority")
    return sorted(gaps)


def compare(pol, mine, catalog, priors, matrix):
    classes = pol["model_classes"] | (pol.get("probe_classes") or {})
    registered = mine.get("instances") or {}
    result = {}
    issues = []
    for iid in sorted(set(registered) | set(catalog)):
        p = catalog.get(iid, {})
        spec = registered.get(iid, {})
        driver = p.get("driverKind", spec.get("driver"))
        configured = set(spec.get("classes") or [])
        probes = set(spec.get("probe_classes") or [])
        if not p:
            status = "absent"
        elif spec.get("driver", driver) != driver:
            status = "driver_changed"
        elif not p["canRunChildTask"]:
            status = "disabled"
        elif not spec:
            status = "unregistered"
        elif not configured or not dispatch.is_auto_eligible_scope(spec.get("usage_scope")):
            status = "manual"
        else:
            status = "registered"
        models = {m["id"]: m for m in p.get("models", [])}
        partial = bool(p.get("omittedModels")) or (p.get("canRunChildTask") and not models)
        expected = {c: classes[c]["model"] for c in configured | probes
                    if c in classes and classes[c]["driver"] == driver}
        invalid = (configured | probes) - expected.keys()
        missing = sorted(c for c, mid in expected.items() if mid not in models)
        tier = dispatch.codex_service_tier(mine, iid)
        gaps = {c: diff for c, mid in expected.items() if mid in models
                and (diff := option_gaps(pol, c, models[mid], c in probes and c not in configured, tier))}
        if (invalid or partial or missing or gaps or status in ("absent", "driver_changed")
                or (status == "disabled" and (configured or probes))):
            issues.append(iid)
        lost = set(missing) | invalid | set(gaps)
        if status in ("disabled", "absent", "driver_changed"):
            lost.update(c for c, cfg in classes.items() if cfg["driver"] == driver)
        observed = {}
        for mid, m in sorted(models.items()):
            prev = (matrix.get(iid, {}).get("models") or {}).get(mid, {})
            prior = routing_compiler.resolve_model_prior(mid, priors)
            observed[mid] = {
                "efforts": next((o["values"] for o in m.get("options") or []
                                 if o["id"] == dispatch.thinking_option(driver)), []),
                "tiers": prior["tiers"], "probe": prev.get("status", "listed"),
                "tested_effort": prev.get("level"),
            }
        result[iid] = {
            "status": status, "partial": bool(partial), "classes": sorted(configured),
            "probe_classes": sorted(probes), "invalid_classes": sorted(invalid),
            "unsupported_options": gaps,
            "missing" if not partial else "unconfirmed": missing,
            "advertised_only": sorted(set(models) - set(expected.values())),
            "affected": impact(pol, lost), "models": observed,
        }
    decisions = {old: {**rule, "decision": dispatch.upgrade_decision(rule)}
                 for old, rule in (pol.get("model_upgrades") or {}).items()}
    # 主控由工作包紀錄判定有無參與，T3 目錄不能證明它的可用性、能力或用量。
    return {"instances": result, "issues": issues, "upgrades": decisions,
            "controller_evaluation": pol.get("external_controllers") or {}}


def probe_target(pol, mine, catalog, matrix, iid, cls):
    """只允許明列的類別與 high，廣告清單不構成派工授權。"""
    p = catalog.get(iid, {})
    spec = (mine.get("instances") or {}).get(iid, {})
    classes = pol["model_classes"] | (pol.get("probe_classes") or {})
    cfg = classes.get(cls, {})
    driver = cfg.get("driver")
    mid = cfg.get("model")
    allowed = spec.get("probe_classes") or []
    if not (mid and p.get("canRunChildTask") and not p.get("omittedModels")
            and driver == p.get("driverKind") == spec.get("driver")
            and spec.get("owner") == "self" and isinstance(allowed, list) and cls in allowed
            and spec.get("usage_scope") in (None, "auto_dispatch") and spec.get("classes")):
        raise ValueError("未啟用、非自有自動帳號或未列入該實例 probe_classes")
    combined = pol | {"model_classes": classes}
    if accounts.is_unopted_opt_in_model(combined, mine, mid)[0] or accounts.norm(mid).startswith("claude-fable"):
        raise ValueError("選配模型未啟用或只允許手動指定")
    prev = (matrix.get(iid, {}).get("models") or {}).get(mid, {})
    if prev.get("status") == "denied" or (prev.get("level") == "high" and prev.get("ok") is True):
        raise ValueError("先前遭拒或已驗證 high，不重複探測")
    model = next((m for m in p["models"] if m["id"] == mid), {})
    opts = {o["id"]: o["values"] for o in model.get("options") or []}
    key = dispatch.thinking_option(driver)
    if ("high" not in opts.get(key, []) or "high" in dispatch.forbidden_thinking(combined, cls, mine)
            or cfg.get("max_thinking") in ("low", "medium")):
        raise ValueError("沒有允許且明列的 high 檔")
    options = {key: "high"}
    if driver == "codex" and "serviceTier" in opts:
        if "default" not in opts["serviceTier"]:
            raise ValueError("未提供標準服務檔")
        tier = dispatch.codex_service_tier(mine, iid)
        options["serviceTier"] = tier if tier in opts["serviceTier"] else "default"
    return {"instance": iid, "class": cls, "model": mid, "driver": driver,
            "channel": "delegate_task", "thinking": "high", "options": options}


def check_live(pol, mine, data, state, target):
    iid, drv = target["instance"], target["driver"]
    pool = account_pool.load_dispatch_state(state)
    rows, judge, _ = accounts.annotate(pol, mine, data, state, pool_doc=pool)
    row = accounts.by_id(rows).get(iid, {})
    if (not row.get("in_t3") or row.get("driver") != drv or not row.get("classes")
            or not judge(iid, target["model"])[0]):
        raise ValueError("即時名冊、規約、模型或額度閘拒絕")
    if drv == "antigravity":
        if any(a.get("tos_banned") for a in pool["accounts"].values()):
            raise ValueError("停權待處理，禁止探測")
    else:
        quotas = (account_pool.codex_quotas if drv == "codex" else account_pool.claude_quotas)(
            state, rows, mine, state_doc=pool)
        selection = account_pool.select_claude_instance(rows, mine, quotas, pool, driver=drv)
        if iid in account_pool.depleted_instances(selection):
            raise ValueError("短窗或週額度耗盡")


def run(args, pol, mine, data, state):
    try:
        if not args.catalog:
            raise ValueError("需要 --catalog")
        catalog = providers(json.loads(Path(args.catalog).read_text(encoding="utf-8-sig")))
        matrix = accounts.load_matrix(state)
        if args.cmd == "roster":
            report = compare(pol, mine, catalog, routing_compiler.load_priors(data), matrix)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return int(args.check and bool(report["issues"]))
        if not args.probe or args.task != "readonly" or args.author_class or args.force_review or args.override_floor:
            raise ValueError("探測只允許 brief --task readonly --probe <實例> <類別>")
        primary = probe_target(pol, mine, catalog, matrix, *args.probe)
        check_live(pol, mine, data, state, primary)
        brief = {"task": "readonly", "level": pol["tasks"]["readonly"]["level"],
                 "primary": primary, "prompt": accounts.PROBE_PROMPT, "origin": "probe"}
        if args.track:
            brief["brief_id"], _ = dispatch.write_pending(state, brief)
        print(json.dumps(brief, ensure_ascii=False))
        return 0
    except (json.JSONDecodeError, UnicodeError, KeyError, OSError, TypeError, AttributeError):
        print("無法讀取目錄或名冊格式不完整，請重新取得 T3 清單")
        return 2
    except ValueError as exc:
        print(f"名冊或探測失敗：{exc}")
        return 2


def selftest():
    data = Path(__file__).resolve().parents[2] / "data"
    pol = dispatch.policy(data)
    mine = {"instances": {"example": {"driver": "codex", "classes": ["codex-sol"]}}}
    catalog = providers({"providers": [{"driverKind": "codex", "providerInstanceId": "example",
                                        "canRunChildTask": False, "models": []}]})
    report = compare(pol, mine, catalog, routing_compiler.load_priors(data), {})
    assert report["issues"] == ["example"]
    assert "verify.route" in report["instances"]["example"]["affected"]
    print("model_roster selftest OK")


if __name__ == "__main__":
    if sys.argv[1:] != ["--selftest"]:
        sys.exit("使用 omnikit-dispatch 的 run.py roster 或 brief --probe")
    selftest()
