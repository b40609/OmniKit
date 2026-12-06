# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""OmniKit Routing v4 確定性模型分工編譯器、雙層先驗與時間衰減 Beta 後驗引擎。

職責（依據定版規格 spec-v4.md 2.4 節與第 3 節 PR-3）：
- 雙層先驗：讀取倉庫公開離散序位 data/routing/model-priors.yaml（0 bytes 常駐開銷），
  選配結合本機私有快取 ~/.omnikit/dispatch/benchmarks.json（同源內換算百分位轉離散 T1–T4、
  跨源取保守最差 tier；缺分或超過 90 天過期一律為 None，絕不填 0.70）。
- 本機時間衰減 Beta 後驗：唯讀投影 log.jsonl（不改 Schema），只採計 origin == "field" 且具獨立
  品質結果之紀錄，同工作包去重，30 天半衰期時間衰減，精準計算 Beta 90% 信賴區間；
  變更提案嚴格要求同時滿足 n_raw >= 20 AND n_eff >= 8.0 AND Beta 90% 區間不重疊。
- 確定性字典序求解：過濾停權／denied／淘汰／違約／未宣告 opt_in／未達職務下限 → 手動 pins 置頂
  → 品質優先 vs 省額度字典序（絕不混加權）→ 思考檔位交集（max／ultra 永不預設）。
- 升版轉檔與簽核流：import-v3（保留執行與各級審查清單，升版當天 brief 逐位元組不變）、
  bootstrap（新用戶自動初始化）、plan（僅自動填補空缺，替換進 pending-plan.json）、
  apply（備份進 plan-history/ 後原子生效）、rollback（秒退歷史版本）。

用法：
  uv run engine/scripts/routing_compiler.py --selftest
  uv run engine/scripts/routing_compiler.py import-v3 [--json]
  uv run engine/scripts/routing_compiler.py bootstrap [--json]
  uv run engine/scripts/routing_compiler.py plan [--json]
  uv run engine/scripts/routing_compiler.py apply [--json]
  uv run engine/scripts/routing_compiler.py rollback [--version <檔名>] [--json]
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import sys
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import accounts
import dispatch
import file_lock

SCHEMA_VERSION = 1
TIER_RANK: dict[str, int] = {"T1": 1, "T2": 2, "T3": 3, "T4": 4}
RANK_TO_TIER: dict[int, str] = {v: k for k, v in TIER_RANK.items()}
COST_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}

# Beta 先驗對照（n0 = 4.0，離散 tier → 合理初始勝率中心；僅供後驗平滑，不與先驗重複計算）
PRIOR_N0 = 4.0
TIER_PRIOR_MEAN: dict[str, float] = {"T1": 0.85, "T2": 0.78, "T3": 0.68, "T4": 0.55}
UNKNOWN_PRIOR_MEAN = 0.50

# 變更提案三條件門檻（2026-12-05 實測校準，缺一不可）
PROPOSAL_MIN_RAW = 20
PROPOSAL_MIN_EFF = 8.0
HALF_LIFE_DAYS = 30.0
DEFAULT_STALE_DAYS = 90

# 各職務安全起手思考檔位（依順序挑第一個同時落在實例支援與個人未禁用的檔位；max／ultra 永不預設）
DUTY_SAFE_THINKING: dict[str, tuple[str, ...]] = {
    "scout": ("xhigh", "high", "medium"),
    "builder": ("xhigh", "high", "medium"),
    "lead": ("high", "xhigh"),
    "risk-lead": ("high", "xhigh"),
    "debugger": ("xhigh", "high"),
    "verifier": ("xhigh", "high"),
    "architect": ("xhigh", "high"),
    "reviewer_code": ("high", "xhigh"),
    "reviewer_arch": ("xhigh", "high"),
}

# 職務對應能力軸
DUTY_AXIS: dict[str, str] = {
    "scout": "coding",
    "builder": "coding",
    "lead": "reasoning",
    "risk-lead": "reasoning",
    "debugger": "coding",
    "verifier": "review",
    "architect": "reasoning",
    "reviewer_code": "review",
    "reviewer_arch": "review",
}

# 執行職務與對應級別／任務（用於產出 brief 可消費之 routes_by_level）
EXEC_DUTIES = ("scout", "builder", "lead", "risk-lead", "debugger", "verifier", "architect")
LEVEL_REVIEW_DUTY = {
    "medium": "reviewer_code",
    "high": "reviewer_arch",
    "higher": "reviewer_arch",
    "verify": "reviewer_arch",
    "architecture": "reviewer_arch",
}


# ---------- 檔案路徑 ----------

def priors_path(data: Path | str) -> Path:
    return Path(data) / "routing" / "model-priors.yaml"


def benchmarks_path(state: Path | str) -> Path:
    return Path(state) / "dispatch" / "benchmarks.json"


def compiled_plan_path(state: Path | str) -> Path:
    return Path(state) / "dispatch" / "compiled-plan.json"


def pending_plan_path(state: Path | str) -> Path:
    return Path(state) / "dispatch" / "pending-plan.json"


def plan_history_dir(state: Path | str) -> Path:
    return Path(state) / "dispatch" / "plan-history"


# ---------- 純標準庫 Beta 正則化不完全函式與 90% 信賴區間 ----------

def _betacf(a: float, b: float, x: float) -> float:
    """Lentz 連分數展開計算正則化不完全 Beta 函式核心因子。"""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def beta_cdf(x: float, a: float, b: float) -> float:
    """Beta(a, b) 累積分布函式 I_x(a, b)，0 <= x <= 1。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def beta_ppf(p: float, a: float, b: float) -> float:
    """二分法求 Beta(a, b) 分位數（誤差 < 1e-12，保證單調收斂）。"""
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(52):
        mid = 0.5 * (lo + hi)
        if beta_cdf(mid, a, b) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def beta_ci90(alpha: float, beta_param: float) -> tuple[float, float]:
    """回傳 Beta(alpha, beta_param) 之 90% 信賴區間 (q05, q95)。"""
    return round(beta_ppf(0.05, alpha, beta_param), 6), round(beta_ppf(0.95, alpha, beta_param), 6)


# ---------- 雙層先驗與本機私有基準快取 ----------

def _parse_date(val: Any) -> date | None:
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return date.fromisoformat(val.strip()[:10])
    except ValueError:
        return None


def _parse_dt(val: Any) -> datetime | None:
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip())
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def load_priors(data: Path | str) -> dict[str, Any]:
    """讀取公開先驗表 data/routing/model-priors.yaml（缺檔回空結構）。"""
    p = priors_path(data)
    if not p.is_file():
        return {"stale_days": DEFAULT_STALE_DAYS, "aliases": {}, "models": {}}
    doc = yaml.safe_load(p.read_text(encoding="utf-8-sig")) or {}
    return doc if isinstance(doc, dict) else {"stale_days": DEFAULT_STALE_DAYS, "aliases": {}, "models": {}}


def load_benchmarks(state: Path | str | None) -> dict[str, Any]:
    """唯讀載入本機私有快取 ~/.omnikit/dispatch/benchmarks.json（不進 Git）。"""
    if state is None:
        return {}
    p = benchmarks_path(state)
    if not p.is_file():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def percentile_to_tier(pct: float) -> str:
    """同源內百分位（0..100，越高越強）轉離散序位 T1–T4。"""
    if pct >= 85.0:
        return "T1"
    if pct >= 60.0:
        return "T2"
    if pct >= 30.0:
        return "T3"
    return "T4"


def normalize_benchmark_sources(sources: dict[str, dict[str, Any]], *, now: datetime | None = None) -> dict[str, Any]:
    """將多個外部基準來源先於同源內換算百分位再轉離散 tier；同一能力軸取各源最保守（最差）tier，保留 at 檔位標記。

    sources 形狀：{source_name: {"checked": "YYYY-MM-DD", "axis": "coding|reasoning|review",
                                 "entries": [{"model": "...", "score": 78.5, "at": "high"}, ...]}}
    """
    ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    merged: dict[str, dict[str, Any]] = {}
    for sname, sbody in (sources or {}).items():
        if not isinstance(sbody, dict):
            continue
        axis = str(sbody.get("axis") or "coding")
        checked = str(sbody.get("checked") or ts[:10])
        entries = [e for e in (sbody.get("entries") or []) if isinstance(e, dict) and e.get("model") and isinstance(e.get("score"), (int, float))]
        if not entries:
            continue
        scores = sorted(float(e["score"]) for e in entries)
        n = len(scores)
        for e in entries:
            mid = accounts.norm(str(e["model"]))
            sc = float(e["score"])
            # 嚴格同源內經驗百分位
            rank_pos = sum(1 for v in scores if v <= sc)
            pct = (rank_pos / n) * 100.0
            tier = percentile_to_tier(pct)
            rec = merged.setdefault(mid, {"tiers": {}, "at_by_axis": {}, "sources": [], "checked": checked})
            prev_t = rec["tiers"].get(axis)
            # 跨源取保守（最差，即 TIER_RANK 較大）tier
            if prev_t is None or TIER_RANK[tier] > TIER_RANK[prev_t]:
                rec["tiers"][axis] = tier
            if e.get("at"):
                rec["at_by_axis"][axis] = str(e["at"])
            if sname not in rec["sources"]:
                rec["sources"].append(sname)
            rec["checked"] = max(rec["checked"], checked)
    return {"schema_version": SCHEMA_VERSION, "updated_at": ts, "models": merged}


def refresh_benchmarks(
    state: Path | str,
    fetcher: Any,
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], str | None]:
    """按需刷新本機私有快取 benchmarks.json；失敗保留上一份有效快取並回傳錯誤訊息。"""
    base = Path(state)
    prev = load_benchmarks(base)
    try:
        raw_sources = fetcher()
        if not isinstance(raw_sources, dict) or not raw_sources:
            raise ValueError("外部基準來源未回傳有效資料")
        doc = normalize_benchmark_sources(raw_sources, now=now)
        with file_lock.reentrant_file_lock(base / "locks" / "benchmarks.lock"):
            file_lock.atomic_write_text(benchmarks_path(base), json.dumps(doc, ensure_ascii=False, indent=2))
        return doc, None
    except Exception as exc:  # noqa: BLE001
        return prev, f"外部基準更新失敗（{exc}），已保留上一份有效快取"


def canonical_model(model: str, priors: dict[str, Any] | None) -> str:
    """依 aliases 正規化模型代號。"""
    m = accounts.norm(model)
    aliases = {accounts.norm(k): accounts.norm(v) for k, v in ((priors or {}).get("aliases") or {}).items()}
    return aliases.get(m, m)


def resolve_model_prior(
    model: str,
    priors: dict[str, Any],
    benchmarks: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """合併公開先驗與本機私有基準，回傳 {tiers, at, cost_band, stale, source}；
    缺分或超過 stale_days（預設 90 天）過期一律為 None（絕非 0.70 或 0）。"""
    today = (now or datetime.now(UTC)).date()
    stale_days = int((priors or {}).get("stale_days") or DEFAULT_STALE_DAYS)
    cm = canonical_model(model, priors)
    models_map = {accounts.norm(k): v for k, v in ((priors or {}).get("models") or {}).items() if isinstance(v, dict)}
    entry = models_map.get(cm)
    tiers: dict[str, str | None] = {"coding": None, "reasoning": None, "review": None}
    at: str | None = None
    cost_band: str = "medium"
    stale = False
    sources: list[str] = []

    if entry and entry.get("kind") != "citation":
        chk = _parse_date(entry.get("checked"))
        if chk is not None and (today - chk).days > stale_days:
            stale = True
        else:
            raw_tiers = entry.get("tiers") or {}
            for axis in tiers:
                tv = raw_tiers.get(axis)
                if tv in TIER_RANK:
                    tiers[axis] = tv
            at = entry.get("at")
            if entry.get("cost_band") in COST_RANK:
                cost_band = str(entry["cost_band"])
            if entry.get("source"):
                sources.append(str(entry["source"]))

    # 結合本機私有基準快取（同一能力軸取更保守／較差 tier；過期忽略）
    bm_models = (benchmarks or {}).get("models") if isinstance(benchmarks, dict) else None
    bm = bm_models.get(cm) if isinstance(bm_models, dict) else None
    if isinstance(bm, dict):
        bchk = _parse_date(bm.get("checked"))
        if bchk is None or (today - bchk).days <= stale_days:
            for axis, btv in (bm.get("tiers") or {}).items():
                if (
                    axis in tiers
                    and btv in TIER_RANK
                    and (tiers[axis] is None or TIER_RANK[btv] > TIER_RANK[tiers[axis]])
                ):
                    tiers[axis] = btv
            for s in bm.get("sources") or []:
                if s not in sources:
                    sources.append(str(s))

    return {
        "model": cm,
        "tiers": tiers,
        "at": at,
        "cost_band": cost_band,
        "stale": stale,
        "sources": sources,
    }


def tier_meets_floor(tier: str | None, floor_tier: str | None) -> bool:
    """檢查離散 tier 是否達到下限（數字越小越強：<= floor_tier 才過；tier 為 None 必不達非空下限）。"""
    if floor_tier is None:
        return True
    if tier not in TIER_RANK or floor_tier not in TIER_RANK:
        return False
    return TIER_RANK[tier] <= TIER_RANK[floor_tier]


# ---------- 本機時間衰減 Beta 後驗引擎 ----------

def _thinking_band(thinking: Any) -> str:
    th = str(thinking or "").strip().lower()
    if th in ("minimal", "low"):
        return "low"
    if th == "medium":
        return "medium"
    if th == "high":
        return "high"
    if th in ("xhigh", "max", "ultra"):
        return "xhigh"
    return "unknown"


def _project_duty_from_record(rec: dict[str, Any]) -> str | None:
    """從投影紀錄推導無廠牌 duty（不改 log.jsonl Schema）：
    - prework／judge 回 None，絕不污染執行與審查後驗；
    - verify 區分執行格（verifier）與跨家二審（reviewer_arch，當 judged_model 與 model 不同或標註 review target 時）。"""
    task = str(rec.get("task") or "")
    role = rec.get("role")
    if task not in dispatch.TASK_DUTY_MAP:
        return None
    if role in ("prework", "judge"):
        return None
    if task == "verify":
        target = rec.get("target")
        jm = rec.get("judged_model")
        m = rec.get("model")
        if target == "review" or (jm and m and accounts.norm(str(jm)) != accounts.norm(str(m))):
            return "reviewer_arch"
        return dispatch.duty_for(task, role=role)
    return dispatch.duty_for(task, role=role)


def _record_quality_outcome(rec: dict[str, Any]) -> bool | None:
    """抽取獨立品質結果：只採計具跨家審查結果（subject_pass / review_findings）或確定性驗收紀錄，作者自評不算。"""
    if rec.get("origin") != "field":
        return None
    role = rec.get("role")
    if role == "reviewer":
        if rec.get("subject_pass") is not None:
            return bool(rec["subject_pass"])
        rf = rec.get("review_findings")
        if isinstance(rf, int):
            return rf == 0
        if rec.get("task") == "verify" and rec.get("model_ok") is not None:
            return bool(rec["model_ok"])
        return None
    # 非 reviewer 僅於明確具獨立驗收或綁定審查結果（非純作者自評）時採計；單純 author verdict 不算
    return None


def compute_posteriors(
    rows: list[dict[str, Any]],
    pol: dict[str, Any],
    priors: dict[str, Any],
    *,
    benchmarks: dict[str, Any] | None = None,
    annotations: dict[str, dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """從 log.jsonl 紀錄計算每個 (duty, model, thinking_band) 之時間衰減 Beta 後驗與 90% 信賴區間。"""
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)

    # 先投影並同工作包去重（保留最新一筆獨立結果，避免同一工作包反覆刷分）
    deduped: dict[tuple[str, str, str, str, str], tuple[datetime, bool]] = {}
    seq = 0
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        proj = dispatch.project_record(raw, annotations=annotations)
        outcome = _record_quality_outcome(proj)
        if outcome is None:
            continue
        duty = _project_duty_from_record(proj)
        if duty is None:
            continue
        # P2-5：非 verify 審查紀錄缺少顯式 judged_model 時（project_record 會預設回填審查者自身 model），
        # 直接略過，絕不把被審者通過與否錯算到審查者模型
        if proj.get("role") == "reviewer" and proj.get("task") != "verify":
            raw_jm = raw.get("judged_model")
            proj_jm = proj.get("judged_model")
            if not raw_jm and (not proj_jm or proj_jm == proj.get("model")):
                continue
            target_model = raw_jm or proj_jm
            eval_duty = dispatch.duty_for(str(proj["task"]))
        else:
            target_model = proj.get("model")
            eval_duty = duty
        if not target_model or not eval_duty:
            continue
        cm = canonical_model(str(target_model), priors)
        tband = _thinking_band(proj.get("judged_thinking") or proj.get("thinking"))
        ts = _parse_dt(proj.get("ts")) or now_dt
        wid = str(proj.get("work_id") or "").strip()
        if not wid or wid == dispatch.UNSCOPED_REVIEW_WORK_ID:
            seq += 1
            wid = f"__seq_{seq}"
        proj_key = str(proj.get("project") or "").strip().casefold()
        dkey = (proj_key, wid, eval_duty, cm, tband)
        prev = deduped.get(dkey)
        if prev is None or ts >= prev[0]:
            deduped[dkey] = (ts, outcome)

    grouped: dict[tuple[str, str, str], list[tuple[datetime, bool]]] = {}
    for (_, _, eval_duty, cm, tband), val in deduped.items():
        grouped.setdefault((eval_duty, cm, tband), []).append(val)

    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for (duty, cm, tband), samples in grouped.items():
        pr = resolve_model_prior(cm, priors, benchmarks, now=now_dt)
        axis = DUTY_AXIS.get(duty, "coding")
        t_val = pr["tiers"].get(axis)
        p0 = TIER_PRIOR_MEAN.get(t_val, UNKNOWN_PRIOR_MEAN)
        a0 = PRIOR_N0 * p0
        b0 = PRIOR_N0 * (1.0 - p0)
        n_raw = len(samples)
        w_pass = 0.0
        w_fail = 0.0
        for ts, ok in samples:
            age_days = max(0.0, (now_dt - ts).total_seconds() / 86400.0)
            w = 0.5 ** (age_days / HALF_LIFE_DAYS)
            if ok:
                w_pass += w
            else:
                w_fail += w
        n_eff = w_pass + w_fail
        alpha = a0 + w_pass
        beta_p = b0 + w_fail
        lo90, hi90 = beta_ci90(alpha, beta_p)
        out[(duty, cm, tband)] = {
            "duty": duty,
            "model": cm,
            "thinking_band": tband,
            "n_raw": n_raw,
            "n_eff": round(n_eff, 4),
            "w_pass": round(w_pass, 4),
            "w_fail": round(w_fail, 4),
            "alpha": round(alpha, 4),
            "beta": round(beta_p, 4),
            "mean": round(alpha / (alpha + beta_p), 4),
            "lo90": lo90,
            "hi90": hi90,
            "qualified": n_raw >= PROPOSAL_MIN_RAW and n_eff >= PROPOSAL_MIN_EFF,
        }
    return out


def should_propose_swap(challenger: dict[str, Any] | None, incumbent: dict[str, Any] | None) -> tuple[bool, str]:
    """變更提案三條件（缺一不可）：n_raw >= 20 AND n_eff >= 8.0 AND Beta 90% 區間不重疊且挑戰者下界領先現任。"""
    if not challenger or not incumbent:
        return False, "缺少挑戰者或現任後驗資料"
    if challenger.get("n_raw", 0) < PROPOSAL_MIN_RAW:
        return False, f"挑戰者未衰減樣本不足（n_raw={challenger.get('n_raw', 0)} < {PROPOSAL_MIN_RAW}）"
    if challenger.get("n_eff", 0.0) < PROPOSAL_MIN_EFF:
        return False, f"挑戰者 30 天衰減有效樣本不足（n_eff={challenger.get('n_eff', 0.0):.2f} < {PROPOSAL_MIN_EFF}）"
    if incumbent.get("n_raw", 0) < PROPOSAL_MIN_RAW or incumbent.get("n_eff", 0.0) < PROPOSAL_MIN_EFF:
        return False, "現任樣本不足，維持保守不提替換"
    c_lo = float(challenger.get("lo90", 0.0))
    i_hi = float(incumbent.get("hi90", 1.0))
    if c_lo <= i_hi:
        return False, f"Beta 90% 區間重疊或未領先（挑戰者下界 {c_lo:.3f} <= 現任上界 {i_hi:.3f}）"
    return True, f"三條件皆達標（n_raw={challenger['n_raw']}, n_eff={challenger['n_eff']:.1f}, lo90={c_lo:.3f} > hi90={i_hi:.3f}）"


# ---------- 確定性字典序編譯器 ----------

def _pin_for_duty(pins_raw: dict[str, Any], duty: str) -> tuple[str | None, str | None]:
    """同時支援以職務名或映射到該職務的任務名設定 pins（職務名優先）。"""
    spec = pins_raw.get(duty)
    if spec is None:
        for task_name, (exec_d, _rev_d) in dispatch.TASK_DUTY_MAP.items():
            if exec_d == duty and task_name in pins_raw:
                spec = pins_raw[task_name]
                break
    if isinstance(spec, str):
        return spec, None
    if isinstance(spec, dict):
        cls_name = spec.get("class")
        th = spec.get("thinking")
        return (cls_name if isinstance(cls_name, str) else None), (th if isinstance(th, str) else None)
    return None, None


def validate_pins(
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    terms: dict[str, Any] | None = None,
    priors: dict[str, Any] | None = None,
    *,
    benchmarks: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """檢查個人 dispatch.md 的 pins 欄位：
    1. 指向存在模型類別且不得預設 max/ultra；
    2. 不得違反 provider-terms.md 的 auto_dispatch: forbidden（含未列實例時以預設 auth_mode 檢查）；
    3. 針對 hard_stop 高風險職務（architect/risk-lead/verifier），不得 pin 未達硬下限之弱模型或未知模型（P1-2）。"""
    pins = (mine or {}).get("pins")
    if pins is None:
        return []
    if not isinstance(pins, dict):
        return ["pins 必須是對照表（鍵為職務或任務名，值為類別名或 {class, thinking}）"]
    classes = (pol or {}).get("model_classes") or {}
    valid_targets = set(dispatch.DUTIES.keys()) | set(dispatch.TASK_DUTY_MAP.keys())
    default_data = Path(__file__).resolve().parents[2] / "data"
    if terms is None and default_data.is_dir():
        try:
            terms = accounts.load_terms(default_data)
        except (OSError, ValueError):
            terms = None
    if priors is None and default_data.is_dir():
        priors = load_priors(default_data)

    errs: list[str] = []
    for target, spec in pins.items():
        if target not in valid_targets:
            errs.append(f"pins.{target}：未知職務或任務名")
            continue
        cls_name = spec if isinstance(spec, str) else (spec.get("class") if isinstance(spec, dict) else None)
        if not isinstance(cls_name, str) or cls_name not in classes:
            errs.append(f"pins.{target}：指向不存在的模型類別「{cls_name}」")
            continue
        if isinstance(spec, dict) and spec.get("thinking"):
            th = spec["thinking"]
            if th not in dispatch.THINKING:
                errs.append(f"pins.{target}.thinking 不合法：{th}")
            elif th in dispatch.MANUAL_ONLY_THINKING:
                errs.append(f"pins.{target}.thinking 不可預設為 {th}")
        if terms:
            drv = classes[cls_name].get("driver")
            insts = [
                sp for sp in ((mine or {}).get("instances") or {}).values()
                if isinstance(sp, dict) and sp.get("driver") == drv
            ]
            if insts:
                all_forbid = all(
                    accounts.terms_row(terms, drv, sp.get("auth_mode"))[1].get("auto_dispatch") == "forbidden"
                    for sp in insts
                )
            else:
                all_forbid = accounts.terms_row(terms, drv, None)[1].get("auto_dispatch") == "forbidden"
            if all_forbid:
                errs.append(f"pins.{target}：{cls_name} 違反 provider-terms.md（auto_dispatch: forbidden）")
        # P1-2：檢查高風險硬下限，pin 不得繞過 hard_stop（architect / risk-lead / verifier）
        duty_name = target if target in dispatch.DUTIES else dispatch.duty_for(target)
        if duty_name and priors is not None:
            dspec = dispatch.duty_spec(duty_name)
            floor_tier = dspec.get("floor_tier")
            if dspec.get("on_miss") == "hard_stop" and floor_tier:
                axis = DUTY_AXIS.get(duty_name, "reasoning")
                pr = resolve_model_prior(str(classes[cls_name].get("model") or ""), priors, benchmarks, now=now)
                t_val = pr["tiers"].get(axis)
                if not tier_meets_floor(t_val, str(floor_tier)):
                    errs.append(
                        f"pins.{target}：{cls_name}（{t_val or '未知 null'}）未達高風險職務 {duty_name} 硬下限 <= {floor_tier}"
                    )
            elif duty_name == "reviewer_code" and floor_tier:
                pr = resolve_model_prior(str(classes[cls_name].get("model") or ""), priors, benchmarks, now=now)
                t_val = pr["tiers"].get("review")
                if not tier_meets_floor(t_val, str(floor_tier)):
                    errs.append(
                        f"pins.{target}：{cls_name}（{t_val or '未知 null'}）未達 reviewer_code 硬下限 <= {floor_tier}"
                    )
    return errs


def _pick_thinking(
    duty: str,
    cls_name: str,
    cls_spec: dict[str, Any],
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    supported: list[str] | None = None,
) -> str:
    """步驟 4：職務安全起手檔 ∩ 實例實測支援檔 ∩ 個人 forbid_thinking（max／ultra 永不預設）。"""
    max_th = str(cls_spec.get("max_thinking") or "xhigh")
    max_idx = dispatch.THINKING.index(max_th) if max_th in dispatch.THINKING else dispatch.THINKING.index("xhigh")
    forbid = dispatch.forbidden_thinking(pol, cls_name, mine) if cls_name in (pol.get("model_classes") or {}) else set()
    sup_set = {s for s in (supported or []) if s in dispatch.THINKING}
    for cand in DUTY_SAFE_THINKING.get(duty, ("high", "xhigh")):
        if cand in dispatch.MANUAL_ONLY_THINKING:
            continue
        if cand in forbid:
            continue
        if dispatch.THINKING.index(cand) > max_idx:
            continue
        if sup_set and cand not in sup_set:
            continue
        return cand
    # 保守退路：找 max_idx 以下最高未禁用且非 max/ultra 之檔位
    for cand in reversed(dispatch.THINKING[: max_idx + 1]):
        if cand in dispatch.MANUAL_ONLY_THINKING or cand in forbid:
            continue
        if sup_set and cand not in sup_set:
            continue
        return cand
    return str(cls_spec.get("default_thinking") or "high")


def _extract_candidates(
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    priors: dict[str, Any],
    *,
    benchmarks: dict[str, Any] | None = None,
    inventory: dict[str, Any] | None = None,
    capabilities: dict[str, Any] | None = None,
    terms: dict[str, Any] | None = None,
    rates: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """從 pol.model_classes 與環境發現快照整理已過濾（步驟 1）之合規候選清單。"""
    classes = (pol or {}).get("model_classes") or {}
    opt_in_declared = set((mine or {}).get("opt_in_classes") or [])
    mine_insts = (mine or {}).get("instances") or {}

    # 收集每個 driver 在環境中可用的非 denied 模型與支援檔位
    inv_models_by_drv: dict[str, dict[str, list[str]]] = {}
    for iid, irec in ((inventory or {}).get("instances") or {}).items():
        if not isinstance(irec, dict) or not irec.get("primary_driver", True):
            continue
        drv = str(irec.get("driver") or "")
        for m in irec.get("models") or []:
            if m.get("filter_status") == "filtered" or m.get("probe_status") == "denied":
                continue
            mid = accounts.norm(str(m.get("id") or ""))
            sup = []
            for o in m.get("options") or []:
                if o.get("id") in accounts.THINKING_OPTION_IDS:
                    sup = [str(v) for v in (o.get("values") or []) if str(v) in dispatch.THINKING]
            inv_models_by_drv.setdefault(drv, {}).setdefault(mid, sup)

    # 檢視 capabilities.json 中全數 denied 的模型
    denied_by_drv: dict[str, set[str]] = {}
    for iid, crec in (capabilities or {}).items():
        if not isinstance(crec, dict):
            continue
        drv = (mine_insts.get(iid) or {}).get("driver") or ((inventory or {}).get("instances") or {}).get(iid, {}).get("driver")
        if not drv:
            continue
        for mid, info in (crec.get("models") or {}).items():
            if isinstance(info, dict) and info.get("status") == "denied":
                denied_by_drv.setdefault(str(drv), set()).add(accounts.norm(str(mid)))

    # 哪些類別在個人設定或環境裡真的有實例可用
    declared_classes: set[str] = set()
    for sp in mine_insts.values():
        if isinstance(sp, dict) and sp.get("usage_scope") != "manual_only":
            declared_classes.update(sp.get("classes") or [])

    cands: list[dict[str, Any]] = []
    seen_models: set[tuple[str, str]] = set()

    for cname, cfg in classes.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("opt_in") and cname not in opt_in_declared and cname not in declared_classes:
            continue
        drv = str(cfg.get("driver") or "")
        mid = str(cfg.get("model") or "")
        if mine_insts and cname not in declared_classes and drv not in inv_models_by_drv:
            continue
        st, _ = accounts.model_status(mid, None, mine, rates, driver=drv)
        if st == "filtered":
            continue
        if accounts.norm(mid) in denied_by_drv.get(drv, set()) and accounts.norm(mid) not in inv_models_by_drv.get(drv, {}):
            continue
        if terms:
            # 若此 driver 有宣告實例且全部被規約 forbidden，跳過
            drv_insts = [sp for sp in mine_insts.values() if isinstance(sp, dict) and sp.get("driver") == drv]
            if drv_insts and all(accounts.terms_row(terms, drv, sp.get("auth_mode"))[1].get("auto_dispatch") == "forbidden" for sp in drv_insts):
                continue
        pr = resolve_model_prior(mid, priors, benchmarks, now=now)
        cands.append({
            "class": cname,
            "model": mid,
            "canonical_model": pr["model"],
            "driver": drv,
            "family": dispatch.class_family(cfg),
            "tiers": pr["tiers"],
            "cost_band": pr["cost_band"],
            "at": pr["at"],
            "sources": pr["sources"],
            "supported_thinking": inv_models_by_drv.get(drv, {}).get(accounts.norm(mid)) or [],
            "cls_spec": cfg,
            "auto_discovered": False,
        })
        seen_models.add((drv, accounts.norm(mid)))

    # 納入環境發現但尚未登記在 model_classes 的新模型（auto:<slug>）
    for drv, mdict in inv_models_by_drv.items():
        for mid, sup in mdict.items():
            if (drv, mid) in seen_models:
                continue
            st, _ = accounts.model_status(mid, None, mine, rates, driver=drv)
            if st == "filtered":
                continue
            pr = resolve_model_prior(mid, priors, benchmarks, now=now)
            fam = "claude" if "claude" in mid else ("gemini" if "gemini" in mid else ("codex" if drv == "codex" else drv))
            cands.append({
                "class": f"auto:{mid}",
                "model": mid,
                "canonical_model": pr["model"],
                "driver": drv,
                "family": fam,
                "tiers": pr["tiers"],
                "cost_band": pr["cost_band"],
                "at": pr["at"],
                "sources": pr["sources"],
                "supported_thinking": sup,
                "cls_spec": {"driver": drv, "model": mid, "default_thinking": "high", "max_thinking": "xhigh"},
                "auto_discovered": True,
            })
    return cands


def _candidate_posterior(
    posteriors: dict[tuple[str, str, str], dict[str, Any]] | None,
    duty: str,
    canonical_m: str,
    thinking: str,
) -> dict[str, Any] | None:
    if not posteriors:
        return None
    tb = _thinking_band(thinking)
    return posteriors.get((duty, canonical_m, tb))


def compile_plan(
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    priors: dict[str, Any],
    *,
    benchmarks: dict[str, Any] | None = None,
    posteriors: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    inventory: dict[str, Any] | None = None,
    capabilities: dict[str, Any] | None = None,
    terms: dict[str, Any] | None = None,
    rates: dict[str, Any] | None = None,
    now: datetime | None = None,
    status: str = "pending",
) -> dict[str, Any]:
    """確定性字典序編譯器：產出含 duties、routes_by_level、reviews_by_level、model_tiers 與 candidates_explained 之分工計畫。"""
    pin_errs = validate_pins(pol, mine, terms=terms, priors=priors, benchmarks=benchmarks, now=now)
    if pin_errs:
        raise ValueError("；".join(pin_errs))

    now_dt = now or datetime.now(UTC)
    ts = now_dt.isoformat(timespec="seconds")
    pins_raw = (mine or {}).get("pins") or {}
    cands = _extract_candidates(
        pol, mine, priors,
        benchmarks=benchmarks, inventory=inventory, capabilities=capabilities,
        terms=terms, rates=rates, now=now_dt,
    )

    duties_out: dict[str, Any] = {}
    explained: dict[str, list[dict[str, Any]]] = {}

    for duty in EXEC_DUTIES:
        spec = dispatch.duty_spec(duty)
        goal = str(spec["goal"])
        floor_tier = spec["floor_tier"]
        on_miss = str(spec["on_miss"])
        axis = DUTY_AXIS[duty]
        pin_cls, pin_th = _pin_for_duty(pins_raw, duty)

        eligible: list[dict[str, Any]] = []
        degraded_pool: list[dict[str, Any]] = []
        duty_exp: list[dict[str, Any]] = []

        for c in cands:
            is_pinned = bool(pin_cls and c["class"] == pin_cls)
            tier = c["tiers"].get(axis)
            th = pin_th if (is_pinned and pin_th) else _pick_thinking(duty, c["class"], c["cls_spec"], pol, mine, c["supported_thinking"])
            post = _candidate_posterior(posteriors, duty, c["canonical_model"], th)
            has_qual_post = bool(post and post.get("qualified") and float(post.get("lo90", 0.0)) >= 0.75)
            has_evidence = (tier is not None) or has_qual_post
            meets = tier_meets_floor(tier, str(floor_tier) if floor_tier else None) or has_qual_post

            entry = {
                "class": c["class"],
                "model": c["model"],
                "driver": c["driver"],
                "family": c["family"],
                "thinking": th,
                "tier": tier,
                "cost_band": c["cost_band"],
                "pinned": is_pinned,
                "has_evidence": has_evidence,
                "posterior": post,
                "why": (
                    "手動 pin 置頂" if is_pinned
                    else (f"合格後驗 lo90={post['lo90']:.3f}" if has_qual_post else (f"先驗 {tier}（{axis}）" if tier else "無先驗與後驗（排末位）"))
                ),
            }

            if on_miss == "hard_stop":
                # P1-2：步驟 1 硬下限先於步驟 2 pin；未知或未達下限模型必被排除
                if meets and has_evidence:
                    eligible.append(entry)
                    duty_exp.append({"class": c["class"], "decision": "selected_pin" if is_pinned else "eligible", "why": entry["why"]})
                else:
                    duty_exp.append({"class": c["class"], "decision": "excluded_floor",
                                     "why": f"未達硬下限 <= {floor_tier}（目前 {tier or '未知 null'}）"})
            elif is_pinned:
                eligible.append(entry)
                duty_exp.append({"class": c["class"], "decision": "selected_pin", "why": entry["why"]})
            elif on_miss == "degrade_warn":
                if meets and has_evidence:
                    eligible.append(entry)
                    duty_exp.append({"class": c["class"], "decision": "eligible", "why": entry["why"]})
                elif has_evidence:
                    degraded_pool.append({**entry, "degraded": True, "why": f"降級（未達目標 <= {floor_tier}，目前 {tier}）"})
                    duty_exp.append({"class": c["class"], "decision": "degraded_fallback", "why": f"未達目標 <= {floor_tier}"})
                else:
                    duty_exp.append({"class": c["class"], "decision": "excluded_no_evidence", "why": "未知模型不進品質職務"})
            else:
                # scout / builder：無證據模型可進但必排末位
                eligible.append(entry)
                duty_exp.append({"class": c["class"], "decision": "eligible", "why": entry["why"]})

        degraded_used = False
        pool = eligible
        if not pool and degraded_pool:
            pool = degraded_pool
            degraded_used = True

        # 步驟 3：確定性字典序排序（絕不混加權）
        def _sort_key(e: dict[str, Any], _goal: str = goal) -> tuple[Any, ...]:
            t_rank = TIER_RANK.get(e["tier"], 99)
            c_rank = COST_RANK.get(e["cost_band"], 2)
            post = e.get("posterior") or {}
            qual = 1 if post.get("qualified") else 0
            lo90 = float(post.get("lo90", 0.0)) if qual else 0.0
            if _goal == "quality":
                return (0 if e["pinned"] else 1, -qual, -lo90, t_rank, c_rank, 0 if e["has_evidence"] else 1, e["class"])
            return (0 if e["pinned"] else 1, 0 if e["has_evidence"] else 1, c_rank, t_rank, -qual, -lo90, e["class"])

        pool.sort(key=_sort_key)
        blocked_floor = (on_miss == "hard_stop" and not pool)
        duties_out[duty] = {
            "duty": duty,
            "goal": goal,
            "floor_tier": floor_tier,
            "on_miss": on_miss,
            "blocked_capability_floor": blocked_floor,
            "degraded": degraded_used,
            "candidates": [
                {k: e[k] for k in ("class", "model", "driver", "family", "thinking", "tier", "cost_band", "pinned", "why")}
                for e in pool
            ],
        }
        explained[duty] = duty_exp

    # 建立模型 review tier 對照表（供 brief_pick::_family_ok 強制執行 reviewer_arch <= author_tier）
    model_tiers: dict[str, str | None] = {}
    for cname, cfg in ((pol or {}).get("model_classes") or {}).items():
        if isinstance(cfg, dict):
            pr = resolve_model_prior(str(cfg.get("model") or ""), priors, benchmarks, now=now_dt)
            model_tiers[cname] = pr["tiers"].get("review")
    for c in cands:
        model_tiers[c["class"]] = c["tiers"].get("review")

    def _inherit_policy_flags(lv_name: str, kind: str, cls_name: str, driver: str, item: dict[str, Any]) -> dict[str, Any]:
        """P1-3：繼承既有政策選項之 usage_gate、author_families、fallback_for、trial、when 等治理欄位。"""
        orig_list = ((pol.get("levels") or {}).get(lv_name) or {}).get(kind) or []
        orig = next((o for o in orig_list if isinstance(o, dict) and o.get("class") == cls_name), None)
        if orig:
            for fk in ("usage_gate", "author_families", "fallback_for", "trial", "when"):
                if orig.get(fk) is not None and fk not in item:
                    item[fk] = copy.deepcopy(orig[fk])
        elif kind == "second_opinion" and driver == "codex":
            item["usage_gate"] = "below_threshold"
        return item

    # 審查端（依級別鍵保存，職務僅作標籤；守住 P1-A、P1-B <= T3 與 P1-3 reviewer_arch <= T2/author_tier）
    reviews_by_level: dict[str, list[dict[str, Any]]] = {}
    review_floor_audit: dict[str, list[dict[str, Any]]] = {}
    for lv_name, rev_duty in LEVEL_REVIEW_DUTY.items():
        lv_opts: list[dict[str, Any]] = []
        audit_rows: list[dict[str, Any]] = []
        if rev_duty == "reviewer_code":
            # 跨家且能力不低於 T3（<= T3，即 T1/T2/T3；T4 與未知 null 一律被拒）
            rev_cands = []
            for c in cands:
                t = c["tiers"].get("review")
                if tier_meets_floor(t, "T3"):
                    th = _pick_thinking("reviewer_code", c["class"], c["cls_spec"], pol, mine, c["supported_thinking"])
                    opt_item = _inherit_policy_flags(lv_name, "second_opinion", c["class"], c["driver"], {
                        "class": c["class"],
                        "thinking": th,
                        "tasks": ["ui-small", "code-small"],
                        "duty": "reviewer_code",
                        "tier": t,
                        "role": f"一般程式跨家唯讀審查（reviewer_code，{t}）",
                    })
                    rev_cands.append((COST_RANK.get(c["cost_band"], 2), TIER_RANK[t], c["class"], opt_item))
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": True, "why": f"符合 reviewer_code <= T3（{t}）"})
                else:
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": f"未達 reviewer_code <= T3（目前 {t or '未知 null'}）"})
            rev_cands.sort(key=lambda x: (x[0], x[1], x[2]))
            lv_opts = [x[3] for x in rev_cands]
        else:
            # P1-3：reviewer_arch 僅納入具備強深度審查能力之 <= T2（T1/T2），嚴禁收進 T3/T4；
            # 並在 brief_pick::_family_ok 依 author_tier 進一步執行 <= author_tier 檢查
            rev_cands = []
            for c in cands:
                t = c["tiers"].get("review")
                if tier_meets_floor(t, "T2"):
                    th = _pick_thinking("reviewer_arch", c["class"], c["cls_spec"], pol, mine, c["supported_thinking"])
                    opt_item = _inherit_policy_flags(lv_name, "second_opinion", c["class"], c["driver"], {
                        "class": c["class"],
                        "thinking": th,
                        "duty": "reviewer_arch",
                        "tier": t,
                        "role": f"跨家深度唯讀審查（reviewer_arch，{t}）",
                    })
                    rev_cands.append((TIER_RANK[t], COST_RANK.get(c["cost_band"], 2), c["class"], opt_item))
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": True, "why": f"可審 tier >= {t} 之作者（作者未知時須 <= T2）"})
                else:
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": f"未達 reviewer_arch 基礎門檻 <= T2（目前 {t or '未知 null'}）"})
            rev_cands.sort(key=lambda x: (x[0], x[1], x[2]))
            lv_opts = [x[3] for x in rev_cands]
        reviews_by_level[lv_name] = lv_opts
        review_floor_audit[lv_name] = audit_rows

    # 依各級任務產出 routes_by_level（供 brief 唯讀消費，並保留 trial／usage_gate／when 欄位）
    routes_by_level: dict[str, list[dict[str, Any]]] = {}
    for lv_name in ("medium", "high", "higher", "verify", "architecture"):
        lv_tasks = [t for t, ts_spec in (pol.get("tasks") or {}).items() if ts_spec.get("level") == lv_name]
        duty_groups: dict[str, list[str]] = {}
        for t in lv_tasks:
            d = dispatch.duty_for(t)
            duty_groups.setdefault(d, []).append(t)
        route_items: list[dict[str, Any]] = []
        for d, d_tasks in duty_groups.items():
            for cand in duties_out[d]["candidates"]:
                item = _inherit_policy_flags(lv_name, "route", cand["class"], cand["driver"], {
                    "class": cand["class"],
                    "thinking": cand["thinking"],
                    "duty": d,
                    "note": cand["why"],
                })
                if len(duty_groups) > 1:
                    item["tasks"] = list(d_tasks)
                route_items.append(item)
        routes_by_level[lv_name] = route_items

    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "source": "compiler",
        "created_at": ts,
        "model_tiers": model_tiers,
        "duties": duties_out,
        "routes_by_level": routes_by_level,
        "reviews_by_level": reviews_by_level,
        "review_floor_audit": review_floor_audit,
        "candidates_explained": explained,
    }


def check_reviewer_arch_eligible(reviewer_tier: str | None, author_tier: str | None) -> bool:
    """R3 N-5：reviewer_arch 審查者 tier 不得低於作者（<= author_tier）；作者 tier 為 null 時保守要求 <= T2。"""
    if reviewer_tier not in TIER_RANK:
        return False
    if author_tier not in TIER_RANK:
        return TIER_RANK[reviewer_tier] <= TIER_RANK["T2"]
    return TIER_RANK[reviewer_tier] <= TIER_RANK[author_tier]


# ---------- 升版無痛轉檔與簽核流 ----------

def import_v3(
    data: Path | str,
    state: Path | str | None,
    pol: dict[str, Any] | None = None,
    mine: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """既有使用者升版當天把現行 route 與各級 second_opinion 逐字轉成 status: accepted 的 compiled-plan.json。
    審查候選以級別鍵 reviews_by_level[level] 儲存（職務僅作標籤），確保升版當天執行與審查 brief 逐位元組不變。"""
    pol = pol or dispatch.policy(data)
    ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    routes_by_level: dict[str, list[dict[str, Any]]] = {}
    reviews_by_level: dict[str, list[dict[str, Any]]] = {}
    for lv_name, lv in (pol.get("levels") or {}).items():
        routes_by_level[lv_name] = copy.deepcopy(list(lv.get("route") or []))
        revs = []
        for o in lv.get("second_opinion") or []:
            cp = copy.deepcopy(o)
            cp.setdefault("duty", LEVEL_REVIEW_DUTY.get(lv_name, "reviewer_arch"))
            revs.append(cp)
        reviews_by_level[lv_name] = revs

    doc = {
        "schema_version": SCHEMA_VERSION,
        "status": "accepted",
        "source": "import-v3",
        "created_at": ts,
        "routes_by_level": routes_by_level,
        "reviews_by_level": reviews_by_level,
        "duties": {},
        "candidates_explained": {},
    }
    if write and state is not None:
        base = Path(state)
        with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
            file_lock.atomic_write_text(compiled_plan_path(base), json.dumps(doc, ensure_ascii=False, indent=2))
    return doc


def load_compiled_plan(state: Path | str | None) -> dict[str, Any] | None:
    """唯讀載入已簽核 compiled-plan.json（毀損或缺檔回 None，永不寫檔）。"""
    if state is None:
        return None
    p = compiled_plan_path(state)
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(doc, dict) and doc.get("status") in ("accepted", "bootstrap"):
            return doc
    except (OSError, ValueError):
        return None
    return None


def bootstrap(
    data: Path | str,
    state: Path | str,
    pol: dict[str, Any] | None = None,
    mine: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """全新無設定使用者自動編譯寫入 status: bootstrap；已有已簽核計畫則不覆蓋（回 (plan, created)）。"""
    existing = load_compiled_plan(state)
    if existing is not None:
        return existing, False
    pol = pol or dispatch.policy(data)
    priors = load_priors(data)
    bm = load_benchmarks(state)
    inv = accounts.load_inventory(state)
    caps = accounts.load_matrix(state)
    terms = accounts.load_terms(data)
    doc = compile_plan(
        pol, mine, priors,
        benchmarks=bm, inventory=inv, capabilities=caps, terms=terms,
        now=now, status="bootstrap",
    )
    base = Path(state)
    with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
        file_lock.atomic_write_text(compiled_plan_path(base), json.dumps(doc, ensure_ascii=False, indent=2))
    return doc, True


def diff_plans(old_plan: dict[str, Any], new_plan: dict[str, Any]) -> list[dict[str, Any]]:
    """計算兩份計畫間的主力與審查清單差異，供 pending-plan.json 呈現人審證據。"""
    diffs: list[dict[str, Any]] = []
    for section, key_label in (("routes_by_level", "執行路由"), ("reviews_by_level", "審查清單")):
        old_s = (old_plan or {}).get(section) or {}
        new_s = (new_plan or {}).get(section) or {}
        for lv in sorted(set(old_s) | set(new_s)):
            o_sig = [(o.get("class"), o.get("thinking"), tuple(o.get("tasks") or ())) for o in (old_s.get(lv) or [])]
            n_sig = [(o.get("class"), o.get("thinking"), tuple(o.get("tasks") or ())) for o in (new_s.get(lv) or [])]
            if o_sig != n_sig:
                diffs.append({
                    "section": section,
                    "label": f"{key_label}.{lv}",
                    "before": [f"{c}:{th}" for c, th, _ in o_sig[:4]],
                    "after": [f"{c}:{th}" for c, th, _ in n_sig[:4]],
                })
    return diffs


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _class_to_canonical(cls_name: str, pol: dict[str, Any], priors: dict[str, Any]) -> str:
    cfg = ((pol or {}).get("model_classes") or {}).get(cls_name) or {}
    mid = cfg.get("model") or cls_name.removeprefix("auto:")
    return canonical_model(str(mid), priors)


def plan(
    data: Path | str,
    state: Path | str,
    pol: dict[str, Any] | None = None,
    mine: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """產出分工變更提案（嚴守 P1-1 三條件門檻）：
    - 空缺職務／級別自動填補；
    - 既有非空級別之主力替換，僅於以下三種授權情境之一成立時才寫進 pending-plan.json：
      (1) 使用者設定了新的 pins；
      (2) 現任主力已從可用／合規候選中消失（被排除、停權或 denied）；
      (3) 挑戰者與現任於該職務同時滿足 should_propose_swap 三條件（n_raw >= 20 AND n_eff >= 8.0 AND 90% CI 不重疊）。
    零證據時絕不依字母序替換既有主力。"""
    base = Path(state)
    pol = pol or dispatch.policy(data)
    priors = load_priors(data)
    bm = load_benchmarks(base)
    inv = accounts.load_inventory(base)
    caps = accounts.load_matrix(base)
    terms = accounts.load_terms(data)
    log_rows = rows if rows is not None else dispatch.read_log(dispatch.log_path(base))[0]
    ann = dispatch.read_annotations(base)
    posts = compute_posteriors(log_rows, pol, priors, benchmarks=bm, annotations=ann, now=now)

    candidate = compile_plan(
        pol, mine, priors,
        benchmarks=bm, posteriors=posts, inventory=inv, capabilities=caps, terms=terms,
        now=now, status="pending",
    )
    current = load_compiled_plan(base)
    if current is None:
        current = import_v3(data, None, pol, mine, now=now, write=False)

    filled_vacancies: list[str] = []
    merged_current = copy.deepcopy(current)
    for section in ("routes_by_level", "reviews_by_level"):
        cur_sec = merged_current.setdefault(section, {})
        cand_sec = candidate.get(section) or {}
        for lv, items in cand_sec.items():
            if not cur_sec.get(lv) and items:
                cur_sec[lv] = copy.deepcopy(items)
                filled_vacancies.append(f"{section}.{lv}")

    proposed = copy.deepcopy(merged_current)
    proposed["source"] = "compiler"
    proposed["duties"] = candidate["duties"]
    proposed["model_tiers"] = candidate["model_tiers"]
    proposed["review_floor_audit"] = candidate["review_floor_audit"]
    proposed["candidates_explained"] = candidate["candidates_explained"]

    pins_raw = (mine or {}).get("pins") or {}
    opt_in_declared = set((mine or {}).get("opt_in_classes") or [])
    declared_classes: set[str] = set()
    for sp in ((mine or {}).get("instances") or {}).values():
        if isinstance(sp, dict) and sp.get("usage_scope") != "manual_only":
            declared_classes.update(sp.get("classes") or [])
    evidence_notes: list[dict[str, str]] = []

    # 逐級檢查執行路由是否符合三條件之一才提出變更
    for lv_name, cur_items in (merged_current.get("routes_by_level") or {}).items():
        if not cur_items:
            continue
        lv_tasks = [t for t, ts_spec in (pol.get("tasks") or {}).items() if ts_spec.get("level") == lv_name]
        lv_duties = list(dict.fromkeys(dispatch.duty_for(t) for t in lv_tasks if t in dispatch.TASK_DUTY_MAP))
        new_items = copy.deepcopy(cur_items)
        changed_lv = False
        for duty in lv_duties:
            if not duty:
                continue
            duty_tasks = {t for t in lv_tasks if dispatch.duty_for(t) == duty}
            # 找出這個職務目前實際啟用、排第一的現任選項（跳過使用者未 opt-in 的 opt_in 類別）
            inc_idx = None
            first_match = None
            for idx, it in enumerate(new_items):
                it_tasks = set(it.get("tasks") or [])
                if not it_tasks or (it_tasks & duty_tasks):
                    if first_match is None:
                        first_match = idx
                    ic = str(it.get("class") or "")
                    if ((pol.get("model_classes") or {}).get(ic) or {}).get("opt_in") and ic not in opt_in_declared and ic not in declared_classes:
                        continue
                    inc_idx = idx
                    break
            if inc_idx is None:
                inc_idx = first_match
            if inc_idx is None:
                continue
            inc = new_items[inc_idx]
            inc_cls = str(inc.get("class") or "")
            inc_th = str(inc.get("thinking") or "high")
            cand_list = (candidate["duties"].get(duty) or {}).get("candidates") or []
            valid_cls = {c["class"] for c in cand_list}

            # 條件 1：使用者明確 pin
            pin_cls, pin_th = _pin_for_duty(pins_raw, duty)
            if pin_cls and pin_cls in valid_cls and (pin_cls != inc_cls or (pin_th and pin_th != inc_th)):
                chosen_c = next(c for c in cand_list if c["class"] == pin_cls)
                promoted = {"class": pin_cls, "thinking": pin_th or chosen_c["thinking"], "duty": duty, "note": "手動 pin 置頂"}
                if len(lv_duties) > 1:
                    promoted["tasks"] = sorted(duty_tasks)
                new_items.insert(inc_idx, promoted)
                changed_lv = True
                evidence_notes.append({"target": f"routes_by_level.{lv_name}({duty})", "reason": f"使用者手動 pin -> {pin_cls}"})
                continue

            # 條件 2：現任已從可用／合規候選池消失（淘汰／停權／denied／移出實例）；跳過純 opt_in 避免無環境變化時亂換
            if (
                inc_cls not in valid_cls
                and cand_list
                and not ((pol.get("model_classes") or {}).get(inc_cls) or {}).get("opt_in")
            ):
                repl = cand_list[0]
                promoted = {"class": repl["class"], "thinking": repl["thinking"], "duty": duty, "note": "現任已不可用，改由編譯首選接替"}
                if len(lv_duties) > 1:
                    promoted["tasks"] = sorted(duty_tasks)
                new_items[inc_idx] = promoted
                changed_lv = True
                evidence_notes.append({"target": f"routes_by_level.{lv_name}({duty})", "reason": f"現任 {inc_cls} 已不可用 -> {repl['class']}"})
                continue

            # 條件 3：後驗三條件（n_raw >= 20 AND n_eff >= 8.0 AND Beta 90% CI 不重疊）
            # 按 (duty, model, thinking_band) 獨立比對，並掃描挑戰者在 log 中所有合規（非 max/ultra、未禁用）實測檔位
            inc_cm = _class_to_canonical(inc_cls, pol, priors)
            inc_post = _candidate_posterior(posts, duty, inc_cm, inc_th)
            cur_lv_classes = {str(it.get("class") or "") for it in new_items}
            best_win: tuple[tuple[float, int], dict[str, Any], str, str] | None = None
            for ch in cand_list:
                if ch["class"] == inc_cls:
                    continue
                ch_cm = _class_to_canonical(ch["class"], pol, priors)
                forbid_ch = dispatch.forbidden_thinking(pol, ch["class"], mine) if ch["class"] in (pol.get("model_classes") or {}) else set()
                observed_bands = [ch["thinking"]]
                for (p_duty, p_cm, p_tb) in posts:
                    if (
                        p_duty == duty
                        and p_cm == ch_cm
                        and p_tb not in observed_bands
                        and p_tb not in dispatch.MANUAL_ONLY_THINKING
                        and p_tb not in forbid_ch
                        and p_tb in dispatch.THINKING
                    ):
                        observed_bands.append(p_tb)
                for tb in observed_bands:
                    ch_post = _candidate_posterior(posts, duty, ch_cm, tb)
                    ok_swap, why_swap = should_propose_swap(ch_post, inc_post)
                    if ok_swap and ch_post is not None:
                        rank_key = (float(ch_post.get("lo90", 0.0)), 1 if ch["class"] in cur_lv_classes else 0)
                        if best_win is None or rank_key > best_win[0]:
                            best_win = (rank_key, ch, tb, why_swap)
            if best_win is not None:
                _, ch, win_th, why_swap = best_win
                promoted = {"class": ch["class"], "thinking": win_th, "duty": duty, "note": f"後驗勝出：{why_swap}"}
                if len(lv_duties) > 1:
                    promoted["tasks"] = sorted(duty_tasks)
                new_items.insert(inc_idx, promoted)
                changed_lv = True
                evidence_notes.append({"target": f"routes_by_level.{lv_name}({duty})", "reason": f"{ch['class']}({win_th}) 勝過 {inc_cls}({inc_th})：{why_swap}"})
        if changed_lv:
            proposed["routes_by_level"][lv_name] = new_items

    changes = diff_plans(merged_current, proposed)
    if filled_vacancies and compiled_plan_path(base).is_file():
        with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
            file_lock.atomic_write_text(compiled_plan_path(base), json.dumps(merged_current, ensure_ascii=False, indent=2))

    if changes:
        pending_doc = {
            **proposed,
            "status": "pending",
            "diffs": changes,
            "evidence": evidence_notes,
            "filled_vacancies": filled_vacancies,
            "base_plan_sha256": _file_sha256(compiled_plan_path(base)),
        }
        with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
            file_lock.atomic_write_text(pending_plan_path(base), json.dumps(pending_doc, ensure_ascii=False, indent=2))
        return {
            "has_pending": True,
            "diffs": changes,
            "evidence": evidence_notes,
            "filled_vacancies": filled_vacancies,
            "pending_path": str(pending_plan_path(base)),
        }
    return {"has_pending": False, "diffs": [], "evidence": [], "filled_vacancies": filled_vacancies, "pending_path": None}


def apply(state: Path | str, *, now: datetime | None = None, force: bool = False) -> dict[str, Any]:
    """將 pending-plan.json 簽核生效：驗證基準雜湊、先備份現行 compiled-plan.json 至 plan-history/，再原子寫入新計畫並移除 pending。"""
    base = Path(state)
    ppath = pending_plan_path(base)
    if not ppath.is_file():
        raise FileNotFoundError(f"沒有待簽核的提案：{ppath}（先執行 plan）")
    now_dt = now or datetime.now(UTC)
    stamp = now_dt.strftime("%Y%m%d-%H%M%S-%f")
    with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
        pending_doc = json.loads(ppath.read_text(encoding="utf-8-sig"))
        cpath = compiled_plan_path(base)
        expected_sha = pending_doc.get("base_plan_sha256")
        actual_sha = _file_sha256(cpath)
        if expected_sha and actual_sha and actual_sha != expected_sha and not force:
            raise ValueError("現行 compiled-plan.json 已在產出提案後被修改，拒絕盲覆蓋；請重新執行 plan 或傳入 --force")
        backup_path: str | None = None
        if cpath.is_file():
            hdir = plan_history_dir(base)
            hdir.mkdir(parents=True, exist_ok=True)
            bfile = hdir / f"{stamp}.json"
            file_lock.atomic_write_text(bfile, cpath.read_text(encoding="utf-8"))
            backup_path = str(bfile)
        accepted = {**pending_doc, "status": "accepted", "applied_at": now_dt.isoformat(timespec="seconds")}
        for k in ("diffs", "base_plan_sha256"):
            accepted.pop(k, None)
        file_lock.atomic_write_text(cpath, json.dumps(accepted, ensure_ascii=False, indent=2))
        ppath.unlink(missing_ok=True)
    return {"applied": True, "compiled_path": str(compiled_plan_path(base)), "backup_path": backup_path}


def rollback(state: Path | str, version: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """從 plan-history/ 還原指定或上一份已簽核分工計畫：還原前先備份當下計畫，並支援連續多步退回。"""
    base = Path(state)
    hdir = plan_history_dir(base)
    if not hdir.is_dir():
        raise FileNotFoundError(f"沒有歷史備份目錄：{hdir}")
    all_files = sorted(hdir.glob("*.json"))
    if not all_files:
        raise FileNotFoundError("plan-history 內沒有可還原的歷史版本")
    cpath = compiled_plan_path(base)
    now_dt = now or datetime.now(UTC)
    stamp = now_dt.strftime("%Y%m%d-%H%M%S-%f")

    with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
        cur_doc = load_compiled_plan(base)
        if version:
            target = next((f for f in all_files if f.name == version or f.stem == version), None)
            if target is None:
                raise FileNotFoundError(f"找不到指定歷史版本：{version}")
        else:
            # 連續退回依已簽核歷史鏈往前跳，跳過 pre-rollback 快照以免陷入無限循環
            chain = [f for f in all_files if not f.name.startswith("pre-rollback-")]
            if not chain:
                raise FileNotFoundError("plan-history 內沒有可還原的歷史版本")
            cur_from = (cur_doc or {}).get("rolled_back_from")
            if cur_from and any(f.name == cur_from for f in chain):
                idx = [f.name for f in chain].index(cur_from)
                if idx == 0:
                    raise FileNotFoundError(f"已退至最早歷史版本（{cur_from}），沒有更早的備份可還原")
                target = chain[idx - 1]
            else:
                target = chain[-1]
        pre_backup: str | None = None
        if cpath.is_file():
            pre_file = hdir / f"pre-rollback-{stamp}.json"
            file_lock.atomic_write_text(pre_file, cpath.read_text(encoding="utf-8"))
            pre_backup = str(pre_file)
        doc = json.loads(target.read_text(encoding="utf-8-sig"))
        doc["status"] = "accepted"
        doc["rolled_back_at"] = now_dt.isoformat(timespec="seconds")
        doc["rolled_back_from"] = target.name
        file_lock.atomic_write_text(cpath, json.dumps(doc, ensure_ascii=False, indent=2))
    return {
        "rolled_back": True,
        "restored_from": target.name,
        "pre_rollback_backup": pre_backup,
        "compiled_path": str(cpath),
    }


# ---------- CLI 與自我測試 ----------

def selftest() -> int:
    # 1. Beta 分位數精準度驗證（Beta(1, 1) == Uniform(0, 1)）
    lo, hi = beta_ci90(1.0, 1.0)
    assert abs(lo - 0.05) < 1e-4 and abs(hi - 0.95) < 1e-4, (lo, hi)

    # 2. 提案三條件缺一不可
    strong = {"n_raw": 25, "n_eff": 18.0, "lo90": 0.88, "hi90": 0.97}
    weak = {"n_raw": 25, "n_eff": 18.0, "lo90": 0.50, "hi90": 0.72}
    ok_swap, _ = should_propose_swap(strong, weak)
    assert ok_swap is True
    assert should_propose_swap({**strong, "n_raw": 19}, weak)[0] is False
    assert should_propose_swap({**strong, "n_eff": 7.9}, weak)[0] is False
    assert should_propose_swap({**strong, "lo90": 0.70}, weak)[0] is False

    # 3. 未知模型（null）與 reviewer_code <= T3 驗證
    assert tier_meets_floor("T2", "T3") is True
    assert tier_meets_floor("T4", "T3") is False
    assert tier_meets_floor(None, "T2") is False
    assert check_reviewer_arch_eligible("T2", None) is True
    assert check_reviewer_arch_eligible("T3", None) is False

    # 4. import-v3 → plan → apply → rollback 完整生命週期
    root = Path(__file__).resolve().parents[2]
    data = root / "data"
    pol = dispatch.policy(data)
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        v3 = import_v3(data, st, pol, mine)
        assert v3["status"] == "accepted" and v3["source"] == "import-v3"
        assert load_compiled_plan(st) is not None
        res0 = plan(data, st, pol, mine, rows=[])
        assert res0["has_pending"] is False, f"零 log 不應亂產提案：{res0}"
        mine_pin = {**mine, "pins": {"builder": "claude-opus"}}
        res = plan(data, st, pol, mine_pin, rows=[])
        assert res["has_pending"] is True, f"明確 pin 應產待簽核提案：{res}"
        ap_res = apply(st)
        assert ap_res["applied"] and ap_res["backup_path"] is not None
        rb_res = rollback(st)
        assert rb_res["rolled_back"] and load_compiled_plan(st)["source"] == "import-v3"

    print("routing_compiler.py selftest：全部通過")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OmniKit Routing v4 分工編譯器與簽核流")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("import-v3").add_argument("--json", action="store_true")
    sub.add_parser("bootstrap").add_argument("--json", action="store_true")
    sub.add_parser("plan").add_argument("--json", action="store_true")
    p_ap = sub.add_parser("apply")
    p_ap.add_argument("--force", action="store_true", help="忽略基準計畫雜湊變更強制套用")
    p_ap.add_argument("--json", action="store_true")
    p_rb = sub.add_parser("rollback")
    p_rb.add_argument("--version", help="指定 plan-history 內的備份檔名")
    p_rb.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    data, state, _name, folder = dispatch.context()
    pol = dispatch.policy(data)
    mine = dispatch.personal(folder)
    try:
        if args.cmd == "import-v3":
            doc = import_v3(data, state, pol, mine)
            print(json.dumps(doc, ensure_ascii=False, indent=2) if args.json else f"已將現行 v3 路由原樣轉存為 {compiled_plan_path(state)}（status: accepted）")
            return 0
        if args.cmd == "bootstrap":
            doc, created = bootstrap(data, state, pol, mine)
            msg = f"已初始化分工計畫：{compiled_plan_path(state)}" if created else f"已存在分工計畫（未覆蓋）：{compiled_plan_path(state)}"
            print(json.dumps(doc, ensure_ascii=False, indent=2) if args.json else msg)
            return 0
        if args.cmd == "plan":
            res = plan(data, state, pol, mine)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res["has_pending"]:
                print(f"已產出待簽核提案（{len(res['diffs'])} 項變動）：{res['pending_path']}")
                for d in res["diffs"]:
                    print(f"  - {d['label']}：{d['before']} -> {d['after']}")
                print("確認無誤後執行 apply 套用（自動備份舊版，隨時可 rollback）")
            else:
                print("現行已簽核分工計畫無須變更。")
            return 0
        if args.cmd == "apply":
            res = apply(state, force=bool(args.force))
            print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"已套用新分工計畫：{res['compiled_path']}（舊版備份：{res['backup_path'] or '無'}）")
            return 0
        if args.cmd == "rollback":
            res = rollback(state, version=args.version)
            print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"已還原分工計畫：{res['restored_from']} -> {res['compiled_path']}")
            return 0
    except (ValueError, FileNotFoundError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
