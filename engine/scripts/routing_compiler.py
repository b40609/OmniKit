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
  uv run engine/scripts/routing_compiler.py apply [--force] [--json]
  uv run engine/scripts/routing_compiler.py rollback [--version <檔名>] [--json]
  uv run engine/scripts/routing_compiler.py digest [--days 7] [--json]
  uv run engine/scripts/routing_compiler.py escalate --task <類型> --class <類別> --thinking <檔位> [--json]
  uv run engine/scripts/routing_compiler.py refresh-benchmarks [--scheduled] [--benchmarks-file <檔>] [--json]
  uv run engine/scripts/routing_compiler.py recommend [--fetch|--no-fetch] [--benchmarks-file <檔>] [--agy-cli] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
import zlib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import accounts
import dispatch
import file_lock

SCHEMA_VERSION = 1
TIER_RANK: dict[str, int] = {"T1": 1, "T2": 2, "T3": 3, "T4": 4}
MIN_TRIAL_SAMPLES = 20
MIN_BASELINE_SAMPLES = 10
MAX_GAP_PP = 10.0
QUOTA_HIT_WARN = 3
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


def benchmarks_http_cache_path(state: Path | str) -> Path:
    return Path(state) / "dispatch" / "benchmarks-http-cache.json"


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


WEEKLY_BENCHMARK_ENV = "OMNIKIT_WEEKLY_BENCHMARKS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
AIHOT_USER_AGENT = "omnikit-routing/1.0 (personal-local-cache; +https://aihot.news/terms)"
MAX_BENCHMARK_BYTES = 4 * 1024 * 1024
AIHOT_LEADERBOARD_URLS: dict[str, tuple[str, str]] = {
    "aihot.news/coding": ("coding", "https://aihot.news/leaderboard/category/coding.md"),
    "aihot.news/reasoning": ("reasoning", "https://aihot.news/leaderboard/category/reasoning.md"),
    "aihot.news/overall": ("review", "https://aihot.news/leaderboard.md"),
}
AA_API_URL = "https://artificialanalysis.ai/api/v2/language/models"
_AIHOT_ROW_RE = re.compile(
    r"^\|\s*(?:\d+|-|—)?\s*\|\s*\[([^\]]+)\]\(https?://aihot\.news/leaderboard/([A-Za-z0-9._-]+)\)\s*\|"
    r"\s*([^|]*)\|\s*([0-9]+(?:\.[0-9]+)?)\s*\|\s*([^|]*)\|"
)
_AIHOT_UPDATED_RE = re.compile(r"更新[：:]\s*(\d{4}-\d{2}-\d{2})")


def _dash_digits(model_id: str) -> str:
    """將版號數字間的小數點轉為連字號（如 gpt-6.2-astra -> gpt-6-2-astra），對齊 AIHOT URL slug 與本機代號。"""
    return re.sub(r"(?<=\d)\.(?=\d)", "-", accounts.norm(model_id))


def is_weekly_benchmark_enabled(
    mine: dict[str, Any] | None = None,
    state: Path | str | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> bool:
    """Q27：每週自動抓榜單改為選配且預設關閉（False）。
    僅於個人設定／覆寫檔顯式設 weekly_benchmark_refresh: true、
    或 ~/.omnikit/config.json 設 weekly_benchmark_refresh: true、
    或環境變數 OMNIKIT_WEEKLY_BENCHMARKS 為真值時才啟用。"""
    if isinstance(mine, dict) and isinstance(mine.get("weekly_benchmark_refresh"), bool):
        return bool(mine["weekly_benchmark_refresh"])
    env = os.environ if environ is None else environ
    raw_env = str(env.get(WEEKLY_BENCHMARK_ENV) or "").strip().lower()
    if raw_env:
        return raw_env in _TRUTHY_ENV_VALUES
    if state is not None:
        cfg_p = Path(state) / "config.json"
        if cfg_p.is_file():
            try:
                doc = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
                if isinstance(doc, dict) and isinstance(doc.get("weekly_benchmark_refresh"), bool):
                    return bool(doc["weekly_benchmark_refresh"])
            except (OSError, ValueError):
                pass
    return False


def parse_aihot_leaderboard_md(markdown_text: str) -> tuple[str | None, list[dict[str, Any]]]:
    """解析 AIHOT 模型榜 Markdown 版（https://aihot.news/leaderboard*.md）：
    - 回傳 (checked_date, entries)；
    - 嚴格過濾標註「评测数量还不够」之樣本不足模型（當作尚無正式評分）；
    - 每模型僅保留一筆 canonical slug，確保同源百分位分母精準不重複。"""
    text = str(markdown_text or "")
    m_dt = _AIHOT_UPDATED_RE.search(text)
    checked = m_dt.group(1) if m_dt else None
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        m = _AIHOT_ROW_RE.match(s)
        if not m:
            continue
        _disp, slug, _vendor, score_s, date_col = m.groups()
        if "评测数量还不够" in date_col or "評測數量還不夠" in date_col:
            continue
        try:
            score = float(score_s)
        except ValueError:
            continue
        mid = accounts.norm(slug)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        entries.append({"model": mid, "score": score})
    return checked, entries


def _load_http_cache(state: Path | str | None) -> dict[str, Any]:
    if state is None:
        return {}
    p = benchmarks_http_cache_path(state)
    if not p.is_file():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_http_cache(state: Path | str | None, doc: dict[str, Any]) -> None:
    if state is None:
        return
    base = Path(state)
    with file_lock.reentrant_file_lock(base / "locks" / "benchmarks.lock"):
        file_lock.atomic_write_text(benchmarks_http_cache_path(base), json.dumps(doc, ensure_ascii=False, indent=2))


def fetch_aihot_benchmarks(
    *,
    state: Path | str | None = None,
    timeout: float = 10.0,
    opener: Any = None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """按需從 AIHOT 公開 Markdown 榜單抓取最新評分（遵守 AIHOT 公開使用規則 v1.1：
    個人非商業／本機必要快取、必帶 Accept-Encoding: gzip 與 If-None-Match 條件請求，絕不提交進公開倉庫）。"""
    today_s = (now or datetime.now(UTC)).date().isoformat()
    http_cache = _load_http_cache(state)
    cache_changed = False
    out: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    open_fn = opener or urllib.request.urlopen

    for src_name, (axis, url) in AIHOT_LEADERBOARD_URLS.items():
        cached_item = http_cache.get(url) if isinstance(http_cache.get(url), dict) else {}
        headers = {
            "User-Agent": AIHOT_USER_AGENT,
            "Accept-Encoding": "gzip",
            "Accept": "text/markdown, text/plain;q=0.9, */*;q=0.1",
        }
        if isinstance(cached_item.get("etag"), str) and cached_item.get("body"):
            headers["If-None-Match"] = cached_item["etag"]
        req = urllib.request.Request(url, headers=headers)
        md_text: str | None = None
        try:
            with open_fn(req, timeout=timeout) as resp:
                try:
                    raw = resp.read(MAX_BENCHMARK_BYTES + 1)
                except TypeError:
                    raw = resp.read()
                if len(raw) > MAX_BENCHMARK_BYTES:
                    raise ValueError(f"{src_name} 回應超過 4 MiB 安全上限")
                enc = str(resp.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz_f:
                        raw = gz_f.read(MAX_BENCHMARK_BYTES + 1)
                    if len(raw) > MAX_BENCHMARK_BYTES:
                        raise ValueError(f"{src_name} 解壓後超過 4 MiB 安全上限")
                md_text = raw.decode("utf-8", errors="replace")
                etag = resp.headers.get("ETag")
                if etag:
                    http_cache[url] = {"etag": str(etag), "body": md_text, "fetched_at": today_s}
                    cache_changed = True
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and isinstance(cached_item.get("body"), str):
                md_text = cached_item["body"]
            else:
                errors.append(f"{src_name} HTTP {exc.code}")
        except (urllib.error.URLError, OSError, TimeoutError, EOFError, gzip.BadGzipFile, zlib.error, ValueError) as exc:
            if isinstance(cached_item.get("body"), str):
                md_text = cached_item["body"]
            else:
                errors.append(f"{src_name} 讀取失敗：{exc}")
        if md_text:
            chk, entries = parse_aihot_leaderboard_md(md_text)
            if entries:
                out[src_name] = {
                    "checked": chk or today_s,
                    "axis": axis,
                    "canonical_url": url.removesuffix(".md"),
                    "entries": entries,
                }
    if cache_changed:
        _save_http_cache(state, http_cache)
    if not out:
        detail = "；".join(errors) if errors else "無有效榜單條目"
        raise ValueError(f"AIHOT 榜單抓取失敗（{detail}）")
    return out


def fetch_artificial_analysis_benchmarks(
    *,
    api_key: str,
    timeout: float = 10.0,
    opener: Any = None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """選配透過使用者自備 ARTIFICIAL_ANALYSIS_API_KEY 抓取 Artificial Analysis API v2（絕不落盤或印出金鑰值）。"""
    today_s = (now or datetime.now(UTC)).date().isoformat()
    open_fn = opener or urllib.request.urlopen
    req = urllib.request.Request(
        AA_API_URL,
        headers={
            "User-Agent": "omnikit-routing/1.0",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "x-api-key": api_key,
        },
    )
    with open_fn(req, timeout=timeout) as resp:
        raw = resp.read()
        if str(resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    raw_rows = payload.get("data") if isinstance(payload, dict) else payload
    rows: list[Any] | None = raw_rows if isinstance(raw_rows, list) else None
    if rows is None:
        raise ValueError("Artificial Analysis API v2 回應缺少 data 陣列")
    by_axis: dict[str, list[dict[str, Any]]] = {"coding": [], "reasoning": [], "review": []}
    for item in rows:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or item.get("name") or "").strip()
        if not slug:
            continue
        evals = item.get("evaluations") if isinstance(item.get("evaluations"), dict) else item
        c_sc = evals.get("artificial_analysis_coding_index") or evals.get("livecodebench")
        r_sc = evals.get("artificial_analysis_math_index") or evals.get("gpqa")
        o_sc = evals.get("artificial_analysis_intelligence_index")
        for axis, val in (("coding", c_sc), ("reasoning", r_sc), ("review", o_sc)):
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                by_axis[axis].append({"model": accounts.norm(slug), "score": float(val)})
    out = {
        f"artificialanalysis.ai/{ax}": {"checked": today_s, "axis": ax, "entries": ents}
        for ax, ents in by_axis.items() if ents
    }
    if not out:
        raise ValueError("Artificial Analysis API v2 未解析到有效指標")
    return out


def refresh_benchmarks_on_demand(
    state: Path | str,
    *,
    mine: dict[str, Any] | None = None,
    scheduled: bool = False,
    benchmarks_file: Path | str | None = None,
    fetcher: Any = None,
    environ: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Q27 按需更新本機私有基準快取 ~/.omnikit/dispatch/benchmarks.json：
    - scheduled=True（每週排程模式）：預設關閉（is_weekly_benchmark_enabled 為 False 時零連網、零寫檔直接跳過）；
    - 使用者主動下指令（scheduled=False）：抓取 AIHOT（及選配 ARTIFICIAL_ANALYSIS_API_KEY）或匯入指定檔案；
    - 失敗時保留上一份有效快取並誠實回報降級原因。"""
    base = Path(state)
    env = os.environ if environ is None else environ
    if scheduled and not is_weekly_benchmark_enabled(mine, base, environ=env):
        return {
            "refreshed": False,
            "skipped_scheduled": True,
            "weekly_auto_enabled": False,
            "reason": "每週自動抓榜單預設關閉（Q27）；請在使用者需要時執行按需指令，或顯式設 weekly_benchmark_refresh: true",
            "benchmarks_path": str(benchmarks_path(base)),
            "models_count": len(load_benchmarks(base).get("models") or {}),
            "warnings": [],
        }

    warnings: list[str] = []
    if benchmarks_file is not None:
        p = Path(benchmarks_file)
        def _file_fetcher() -> dict[str, Any]:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(doc, dict) and isinstance(doc.get("models"), dict) and "schema_version" in doc:
                # 已正規化過的 benchmarks.json 結構也允許直接驗證載入
                return {"__pre_normalized__": doc}
            return doc

        try:
            loaded = _file_fetcher()
            if "__pre_normalized__" in loaded:
                norm_doc = loaded["__pre_normalized__"]
                with file_lock.reentrant_file_lock(base / "locks" / "benchmarks.lock"):
                    file_lock.atomic_write_text(benchmarks_path(base), json.dumps(norm_doc, ensure_ascii=False, indent=2))
                return {
                    "refreshed": True,
                    "skipped_scheduled": False,
                    "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=env),
                    "reason": None,
                    "benchmarks_path": str(benchmarks_path(base)),
                    "models_count": len(norm_doc.get("models") or {}),
                    "warnings": warnings,
                }
            doc, err = refresh_benchmarks(base, lambda: loaded, now=now)
        except (OSError, ValueError) as exc:
            doc, err = load_benchmarks(base), f"讀取本地基準檔失敗（{exc}），已保留上一份有效快取"
    elif fetcher is not None:
        doc, err = refresh_benchmarks(base, fetcher, now=now)
    else:
        def _live_fetcher() -> dict[str, dict[str, Any]]:
            combined: dict[str, dict[str, Any]] = {}
            try:
                combined.update(fetch_aihot_benchmarks(state=base, now=now))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"AIHOT 抓取降級：{exc}")
            aa_key = str(env.get("ARTIFICIAL_ANALYSIS_API_KEY") or "").strip()
            if aa_key:
                try:
                    combined.update(fetch_artificial_analysis_benchmarks(api_key=aa_key, now=now))
                except Exception:  # noqa: BLE001
                    warnings.append("Artificial Analysis API v2 抓取失敗（已略過，不影響本機既有快取）")
            else:
                warnings.append("未設定 ARTIFICIAL_ANALYSIS_API_KEY，已略過選配來源 artificialanalysis.ai")
            if not combined:
                raise ValueError("所有線上榜單來源皆無法取得（離線或限流）")
            return combined

        doc, err = refresh_benchmarks(base, _live_fetcher, now=now)

    return {
        "refreshed": err is None,
        "skipped_scheduled": False,
        "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=env),
        "reason": err,
        "benchmarks_path": str(benchmarks_path(base)),
        "models_count": len(doc.get("models") or {}),
        "warnings": warnings,
    }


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

    # 結合本機私有基準快取（同一能力軸取更保守／較差 tier；過期忽略；支援版號小數點與連字號等價對齊）
    bm_models = (benchmarks or {}).get("models") if isinstance(benchmarks, dict) else None
    bm = None
    if isinstance(bm_models, dict):
        bm = bm_models.get(cm)
        if bm is None:
            cm_dashed = _dash_digits(cm)
            bm = bm_models.get(cm_dashed)
            if bm is None:
                for bk, bv in bm_models.items():
                    if _dash_digits(str(bk)) == cm_dashed:
                        bm = bv
                        break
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


def _forbidden_thinking_for_class(
    pol: dict[str, Any],
    cls_name: str,
    mine: dict[str, Any] | None,
    *,
    model: str = "",
    family: str = "",
    driver: str = "",
) -> set[str]:
    """類別或 auto:<slug> 候選的禁用思考檔（同時套用共用與個人家族 forbid_thinking）。"""
    if cls_name in (pol.get("model_classes") or {}):
        return dispatch.forbidden_thinking(pol, cls_name, mine)
    out: set[str] = set()
    per_forbid = (mine or {}).get("forbid_thinking")
    if isinstance(per_forbid, dict):
        c_model = str(model or cls_name.removeprefix("auto:"))
        c_fam = str(family or _infer_family(cls_name, c_model, pol, driver=driver))
        for key, ths in per_forbid.items():
            if (key == cls_name or (key in dispatch.FORBID_FAMILY_KEYS and key == c_fam)) and isinstance(ths, list):
                out |= {t for t in ths if t in dispatch.THINKING}
    return out


def _pick_thinking(
    duty: str,
    cls_name: str,
    cls_spec: dict[str, Any],
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    supported: list[str] | None = None,
    *,
    family: str = "",
) -> str | None:
    """步驟 4：職務安全起手檔 ∩ 實例實測支援檔 ∩ 個人 forbid_thinking（max／ultra 永不預設；無合規檔回 None）。"""
    max_th = str(cls_spec.get("max_thinking") or "xhigh")
    max_idx = dispatch.THINKING.index(max_th) if max_th in dispatch.THINKING else dispatch.THINKING.index("xhigh")
    forbid = _forbidden_thinking_for_class(
        pol, cls_name, mine,
        model=str(cls_spec.get("model") or ""),
        family=family,
        driver=str(cls_spec.get("driver") or ""),
    )
    sup_set = {s for s in (supported or []) if s in dispatch.THINKING}
    base_order = list(DUTY_SAFE_THINKING.get(duty, ("high", "xhigh")))
    if str(cls_spec.get("default_thinking") or "") == "xhigh" and "xhigh" in base_order and base_order[0] != "xhigh":
        base_order = ["xhigh"] + [t for t in base_order if t != "xhigh"]
    for cand in base_order:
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
    return None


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
    opt_in_declared = set(dispatch.validated_opt_in_classes(pol, (mine or {}).get("opt_in_classes")))
    mine_insts = ((mine or {}).get("instances") if isinstance((mine or {}).get("instances"), dict) else {}) or {}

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
        if isinstance(sp, dict) and dispatch.is_auto_eligible_scope(sp.get("usage_scope")):
            declared_classes.update(dispatch.validated_instance_classes(pol, sp.get("classes"), driver=sp.get("driver")))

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
            fam = _infer_family(f"auto:{mid}", mid, pol, driver=drv)
            if fam == "other":
                fam = drv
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
            th = (
                pin_th if (is_pinned and pin_th)
                else _pick_thinking(duty, c["class"], c["cls_spec"], pol, mine, c["supported_thinking"], family=c["family"])
            )
            if th is None:
                duty_exp.append({"class": c["class"], "decision": "excluded_thinking", "why": "所有支援思考檔皆被禁用或無合規檔位"})
                continue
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
                "posterior_qualified": has_qual_post,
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

        # 取得該職務於靜態政策中的順位與任務適配性（用於平手排序與防止僅限他職的省額度模型越位）
        duty_tasks = {t for t, ts_spec in (pol.get("tasks") or {}).items() if dispatch.duty_for(t) == duty}
        duty_level = next((str(ts_spec.get("level") or "") for t, ts_spec in (pol.get("tasks") or {}).items() if t in duty_tasks), "")
        pol_route_list = ((pol.get("levels") or {}).get(duty_level) or {}).get("route") or []
        policy_match_idx: dict[str, int] = {}
        policy_any_seen: set[str] = set()
        for r_i, r_o in enumerate(pol_route_list):
            if not isinstance(r_o, dict) or not r_o.get("class"):
                continue
            r_cls = str(r_o["class"])
            policy_any_seen.add(r_cls)
            r_tasks = set(r_o.get("tasks") or []) if r_o.get("tasks") else None
            if r_tasks is None or bool(r_tasks & duty_tasks):
                policy_match_idx.setdefault(r_cls, r_i)
        policy_excluded_for_duty = policy_any_seen - set(policy_match_idx)

        # 步驟 3：確定性字典序排序（絕不混加權）
        def _sort_key(
            e: dict[str, Any],
            _goal: str = goal,
            _p_idx: dict[str, int] = policy_match_idx,
            _p_excl: set[str] = policy_excluded_for_duty,
        ) -> tuple[Any, ...]:
            t_rank = TIER_RANK.get(e["tier"], 99)
            c_rank = COST_RANK.get(e["cost_band"], 2)
            post = e.get("posterior") or {}
            qual = 1 if post.get("qualified") else 0
            lo90 = float(post.get("lo90", 0.0)) if qual else 0.0
            p_rank = _p_idx.get(e["class"], 999)
            if _goal == "quality":
                return (0 if e["pinned"] else 1, -qual, -lo90, t_rank, c_rank, 0 if e["has_evidence"] else 1, p_rank, e["class"])
            scope_pen = 1 if (e["class"] in _p_excl and not e.get("posterior_qualified")) else 0
            return (0 if e["pinned"] else 1, 0 if e["has_evidence"] else 1, scope_pen, c_rank, t_rank, -qual, -lo90, p_rank, e["class"])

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
                {k: e[k] for k in ("class", "model", "driver", "family", "thinking", "tier", "cost_band", "pinned", "posterior_qualified", "why")}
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

    def _prune_inverted_fallbacks(
        items: list[dict[str, Any]],
        pinned_pairs: set[tuple[str | None, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """編譯排序或手動 pin 後，若 fallback_for 目標未出現在該項之前（或該職務該項本身被 pin），移除 fallback_for 防靜默架空。"""
        pinned = pinned_pairs or set()
        seen_before: list[tuple[str, set[str] | None]] = []
        for it in items:
            fb = it.get("fallback_for")
            it_tasks = set(it.get("tasks") or []) if it.get("tasks") else None
            if fb:
                is_pinned = (it.get("duty"), str(it.get("class") or "")) in pinned
                preceded = any(
                    cls == fb and (t_set is None or it_tasks is None or bool(t_set & it_tasks))
                    for cls, t_set in seen_before
                )
                if is_pinned or not preceded:
                    it.pop("fallback_for", None)
            seen_before.append((str(it.get("class") or ""), it_tasks))
        return items

    # 審查端（依級別鍵保存，職務僅作標籤；守住 P1-A、P1-B <= T3 與 P1-3 reviewer_arch <= T2/author_tier）
    reviews_by_level: dict[str, list[dict[str, Any]]] = {}
    review_floor_audit: dict[str, list[dict[str, Any]]] = {}
    for lv_name, rev_duty in LEVEL_REVIEW_DUTY.items():
        lv_opts: list[dict[str, Any]] = []
        audit_rows: list[dict[str, Any]] = []
        rev_policy_idx: dict[str, int] = {}
        for r_i, r_o in enumerate(((pol.get("levels") or {}).get(lv_name) or {}).get("second_opinion") or []):
            if isinstance(r_o, dict) and r_o.get("class"):
                rev_policy_idx.setdefault(str(r_o["class"]), r_i)
        if rev_duty == "reviewer_code":
            # 跨家且能力不低於 T3（<= T3，即 T1/T2/T3；T4 與未知 null 一律被拒）
            rev_cands = []
            for c in cands:
                t = c["tiers"].get("review")
                if tier_meets_floor(t, "T3"):
                    th = _pick_thinking("reviewer_code", c["class"], c["cls_spec"], pol, mine, c["supported_thinking"], family=c["family"])
                    if th is None:
                        audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": "所有支援思考檔皆被禁用或無合規檔位"})
                        continue
                    opt_item = _inherit_policy_flags(lv_name, "second_opinion", c["class"], c["driver"], {
                        "class": c["class"],
                        "thinking": th,
                        "tasks": ["ui-small", "code-small"],
                        "duty": "reviewer_code",
                        "tier": t,
                        "role": f"一般程式跨家唯讀審查（reviewer_code，{t}）",
                    })
                    in_pol = 0 if c["class"] in rev_policy_idx else 1
                    p_idx = rev_policy_idx.get(c["class"], 999)
                    rev_cands.append((in_pol, TIER_RANK[t], COST_RANK.get(c["cost_band"], 2), p_idx, c["class"], opt_item))
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": True, "why": f"符合 reviewer_code <= T3（{t}）"})
                else:
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": f"未達 reviewer_code <= T3（目前 {t or '未知 null'}）"})
            rev_cands.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
            lv_opts = [x[5] for x in rev_cands]
        else:
            # P1-3：reviewer_arch 僅納入具備強深度審查能力之 <= T2（T1/T2），嚴禁收進 T3/T4；
            # 並在 brief_pick::_family_ok 依 author_tier 進一步執行 <= author_tier 檢查
            rev_cands = []
            for c in cands:
                t = c["tiers"].get("review")
                if tier_meets_floor(t, "T2"):
                    th = _pick_thinking("reviewer_arch", c["class"], c["cls_spec"], pol, mine, c["supported_thinking"], family=c["family"])
                    if th is None:
                        audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": "所有支援思考檔皆被禁用或無合規檔位"})
                        continue
                    opt_item = _inherit_policy_flags(lv_name, "second_opinion", c["class"], c["driver"], {
                        "class": c["class"],
                        "thinking": th,
                        "duty": "reviewer_arch",
                        "tier": t,
                        "role": f"跨家深度唯讀審查（reviewer_arch，{t}）",
                    })
                    p_idx = rev_policy_idx.get(c["class"], 999)
                    rev_cands.append((TIER_RANK[t], COST_RANK.get(c["cost_band"], 2), p_idx, c["class"], opt_item))
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": True, "why": f"可審 tier >= {t} 之作者（作者未知時須 <= T2）"})
                else:
                    audit_rows.append({"class": c["class"], "tier": t, "eligible": False, "why": f"未達 reviewer_arch 基礎門檻 <= T2（目前 {t or '未知 null'}）"})
            rev_cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            lv_opts = [x[4] for x in rev_cands]
        reviews_by_level[lv_name] = _prune_inverted_fallbacks(lv_opts)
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
        pinned_pairs: set[tuple[str | None, str]] = set()
        for d, d_tasks in duty_groups.items():
            for cand in duties_out[d]["candidates"]:
                if cand.get("pinned"):
                    pinned_pairs.add((d, str(cand["class"])))
                item = _inherit_policy_flags(lv_name, "route", cand["class"], cand["driver"], {
                    "class": cand["class"],
                    "thinking": cand["thinking"],
                    "duty": d,
                    "note": cand["why"],
                })
                if len(duty_groups) > 1:
                    item["tasks"] = list(d_tasks)
                route_items.append(item)
        routes_by_level[lv_name] = _prune_inverted_fallbacks(route_items, pinned_pairs)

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
    proposed.pop("rolled_back_from", None)
    proposed.pop("rolled_back_at", None)
    proposed["source"] = "compiler"
    proposed["duties"] = candidate["duties"]
    proposed["model_tiers"] = candidate["model_tiers"]
    proposed["review_floor_audit"] = candidate["review_floor_audit"]
    proposed["candidates_explained"] = candidate["candidates_explained"]

    pins_raw = (mine or {}).get("pins") or {}
    opt_in_declared = set(dispatch.validated_opt_in_classes(pol, (mine or {}).get("opt_in_classes")))
    mine_insts = ((mine or {}).get("instances") if isinstance((mine or {}).get("instances"), dict) else {}) or {}
    declared_classes: set[str] = set()
    declared_auto_drivers: set[str] = set()
    for sp in mine_insts.values():
        if isinstance(sp, dict) and dispatch.is_auto_eligible_scope(sp.get("usage_scope")):
            valid_sp_cls = dispatch.validated_instance_classes(pol, sp.get("classes"), driver=sp.get("driver"))
            declared_classes.update(valid_sp_cls)
            if sp.get("driver") and valid_sp_cls:
                declared_auto_drivers.add(str(sp["driver"]))
    evidence_notes: list[dict[str, str]] = []

    # 收集實例實測支援檔位（按 driver 隔離），供後驗掃描雙重確認不採用不支援或被禁用檔位
    inv_supported_by_drv_cls: dict[tuple[str, str], set[str]] = {}
    pol_classes = (pol or {}).get("model_classes") or {}
    if isinstance(inv, dict):
        for irec in (inv.get("instances") or {}).values():
            if not isinstance(irec, dict) or not irec.get("primary_driver", True):
                continue
            drv = str(irec.get("driver") or "")
            for m in irec.get("models") or []:
                if m.get("filter_status") == "filtered" or m.get("probe_status") == "denied":
                    continue
                mid = accounts.norm(str(m.get("id") or ""))
                sup = {
                    str(v)
                    for o in (m.get("options") or [])
                    if o.get("id") in accounts.THINKING_OPTION_IDS
                    for v in (o.get("values") or [])
                    if str(v) in dispatch.THINKING
                }
                if sup:
                    inv_supported_by_drv_cls.setdefault((drv, f"auto:{mid}"), set()).update(sup)
                    for cname, cfg in pol_classes.items():
                        cfg_drv = str(cfg.get("driver") or "")
                        if accounts.norm(str(cfg.get("model") or "")) == mid and (not drv or not cfg_drv or cfg_drv == drv):
                            inv_supported_by_drv_cls.setdefault((cfg_drv or drv, cname), set()).update(sup)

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

            # 條件 2：現任已從可用／合規候選池消失（淘汰／停權／denied／移出實例）；
            # 跳過純 opt_in 與單廠牌原本就沒設定的異廠 driver（brief 執行期本來就會自動 skip，免每次零 log 重提）
            inc_cfg = (pol.get("model_classes") or {}).get(inc_cls) or {}
            inc_drv = str(inc_cfg.get("driver") or "")
            driver_configured = (not mine_insts) or (not inc_drv) or (inc_drv in declared_auto_drivers)
            if (
                inc_cls not in valid_cls
                and cand_list
                and not inc_cfg.get("opt_in")
                and driver_configured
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
                forbid_ch = _forbidden_thinking_for_class(
                    pol, ch["class"], mine,
                    model=str(ch.get("model") or ""),
                    family=str(ch.get("family") or ""),
                    driver=str(ch.get("driver") or ""),
                )
                ch_cfg = pol_classes.get(ch["class"]) or {}
                ch_max_th = str(ch_cfg.get("max_thinking") or "xhigh")
                ch_max_idx = dispatch.THINKING.index(ch_max_th) if ch_max_th in dispatch.THINKING else dispatch.THINKING.index("xhigh")
                ch_drv = str(ch.get("driver") or ch_cfg.get("driver") or "")
                ch_sup = inv_supported_by_drv_cls.get((ch_drv, ch["class"])) or set()

                def _band_ok(tb: str, _forbid=forbid_ch, _max_idx=ch_max_idx, _sup=ch_sup) -> bool:
                    return (
                        tb in dispatch.THINKING
                        and tb not in dispatch.MANUAL_ONLY_THINKING
                        and tb not in _forbid
                        and dispatch.THINKING.index(tb) <= _max_idx
                        and (not _sup or tb in _sup)
                    )

                ch_th = str(ch.get("thinking") or "")
                observed_bands = [ch_th] if _band_ok(ch_th) else []
                for (p_duty, p_cm, p_tb) in posts:
                    if p_duty == duty and p_cm == ch_cm and p_tb not in observed_bands and _band_ok(p_tb):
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
            "base_plan_sha256": _file_sha256(compiled_plan_path(base)) or "absent",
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
    """將 pending-plan.json 簽核生效：驗證基準雜湊（含原本不存在之防呆）、備份舊版至 plan-history/，再原子寫入新計畫並移除 pending。"""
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
        if not force:
            if expected_sha == "absent" and actual_sha is not None:
                raise ValueError("現行 compiled-plan.json 已在產出提案後建立，拒絕盲覆蓋；請重新執行 plan 或傳入 --force")
            if expected_sha and expected_sha != "absent" and actual_sha and actual_sha != expected_sha:
                raise ValueError("現行 compiled-plan.json 已在產出提案後被修改，拒絕盲覆蓋；請重新執行 plan 或傳入 --force")
        backup_path: str | None = None
        if cpath.is_file():
            hdir = plan_history_dir(base)
            hdir.mkdir(parents=True, exist_ok=True)
            bfile = hdir / f"{stamp}.json"
            file_lock.atomic_write_text(bfile, cpath.read_text(encoding="utf-8"))
            backup_path = str(bfile)
        accepted = {**pending_doc, "status": "accepted", "applied_at": now_dt.isoformat(timespec="seconds")}
        for k in ("diffs", "base_plan_sha256", "rolled_back_from", "rolled_back_at"):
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


# ---------- PR-4：高風險能力下限閘、動態升級鏈與每週差異 digest ----------

def _load_trials_readonly(state: Path | str) -> dict[str, Any]:
    """唯讀讀取舊版 ~/.omnikit/dispatch/trials.json（不寫回，僅供 digest 相容與過渡建議）。"""
    p = Path(state) / "dispatch" / "trials.json"
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(doc, dict) and isinstance(doc.get("models"), dict):
            return doc
    except (OSError, ValueError):
        pass
    return {"schema_version": 1, "updated_at": None, "models": {}}


def _infer_family(cls_name: str, model_id: str, pol: dict[str, Any], *, driver: str = "") -> str:
    classes = (pol or {}).get("model_classes") or {}
    if cls_name in classes:
        return dispatch.class_family(classes[cls_name])
    low = f"{cls_name} {model_id}".casefold()
    if "claude" in low:
        return "claude"
    if "gemini" in low:
        return "gemini"
    if "gpt" in low or "codex" in low or driver == "codex":
        return "codex"
    return "other"


def _duty_max_thinking(duty: str) -> str:
    """職務允許自動升級的最高思考檔位（永不碰 max / ultra）。"""
    opts = DUTY_SAFE_THINKING.get(duty, ("high", "xhigh"))
    valid = [t for t in opts if t in dispatch.THINKING and t not in dispatch.MANUAL_ONLY_THINKING]
    if not valid:
        return "xhigh"
    return max(valid, key=lambda t: dispatch.THINKING.index(t))


def evaluate_floor_gate(
    pol: dict[str, Any],
    brief_doc: dict[str, Any],
    *,
    data: Path | str | None = None,
    state: Path | str | None = None,
    priors: dict[str, Any] | None = None,
    benchmarks: dict[str, Any] | None = None,
    usable_routes: list[dict[str, Any]] | None = None,
    fallback_routes: list[dict[str, Any]] | None = None,
    override_floor: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """PR-4：於 brief 讀取執行期強制判定高風險能力下限（唯讀零寫檔）與單廠牌高風險守門提示。

    規則（spec-v4.md 2.5 節）：
    - 對高風險硬下限職務（risk-lead/architect <= T1、verifier <= T2）與降級提示職務（lead/debugger <= T2），
      檢核主路由能力（無論是否帶 --author-class，確保主路由不繞過下限閘）。
    - P2-1：若 primary 不達標但 usable_routes（含 backup 與同級其他可用候選）內有達標候選，自動提拔第一個達標者
      成為 primary 並附 floor_warning；全部可用候選都不達標才觸發 hard_stop。
    - hard_stop 未傳 --override-floor 時標記 floor_blocked（供 brief_text 置於永不截斷的第 0 行並標【等你決定】）
      並撤下 primary/backup；若根本無任何可派主路由，不提示無效的 --override-floor。
    - 帶 --author-class 之審查查詢若落於單廠牌無跨家（source == 'none' 且無 manual）且為高風險任務，
      附 single_vendor_high_risk_gate（確定性驗證閘＋使用者簽核），維持 source: none 不改派同家審查。
    """
    out = dict(brief_doc)
    task = str(out.get("task") or "")
    if task not in dispatch.TASK_DUTY_MAP:
        return out
    exec_duty = dispatch.duty_for(task)
    if not exec_duty:
        return out
    dspec = dispatch.duty_spec(exec_duty)
    floor_tier = dspec.get("floor_tier")
    on_miss = str(dspec.get("on_miss") or "allow")

    # 帶 --author-class 之單廠牌高風險審查查詢：附確定性驗證閘＋使用者簽核提示（仍會續檢主路由下限，見 P2-2）
    rev = out.get("review")
    if rev is not None and on_miss == "hard_stop" and rev.get("source") == "none" and not rev.get("manual"):
        out["single_vendor_high_risk_gate"] = (
            "高風險單廠牌守門：無跨家審查，改採確定性驗證閘（pytest／fs_guard／done_check）＋使用者簽核"
        )

    if not floor_tier or on_miss == "allow":
        return out

    data_dir = Path(data) if data is not None else (Path(__file__).resolve().parents[2] / "data")
    pr_doc = priors if priors is not None else (load_priors(data_dir) if data_dir.is_dir() else {"aliases": {}, "models": {}})
    bm_doc = benchmarks if benchmarks is not None else (load_benchmarks(state) if state is not None else None)
    plan_doc = load_compiled_plan(state) if state is not None else None
    axis = DUTY_AXIS.get(exec_duty, "reasoning")

    def _opt_meets(opt: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not isinstance(opt, dict) or not opt.get("model"):
            return False, None
        resolved_pr = resolve_model_prior(str(opt["model"]), pr_doc, bm_doc, now=now)
        t_val = resolved_pr["tiers"].get(axis)
        qual = False
        if isinstance(plan_doc, dict):
            duty_cands = ((plan_doc.get("duties") or {}).get(exec_duty) or {}).get("candidates") or []
            matched = next((c for c in duty_cands if isinstance(c, dict) and c.get("class") == opt.get("class")), None)
            if matched and (matched.get("posterior_qualified") is True or "合格後驗" in str(matched.get("why") or "")):
                qual = True
        return (tier_meets_floor(t_val, str(floor_tier)) or qual), t_val

    primary = out.get("primary")
    meets, actual_tier = _opt_meets(primary)
    if meets:
        return out

    # P2-1：primary 不達標時，先檢查同級其餘可用候選（含 backup）是否有達標者，有就提拔不誤停
    pool_opts: list[dict[str, Any]] = []
    if usable_routes:
        pool_opts = [o for o in usable_routes if isinstance(o, dict)]
    else:
        for cand_opt in (primary, out.get("backup")):
            if isinstance(cand_opt, dict):
                pool_opts.append(cand_opt)
    if on_miss == "hard_stop":
        # R2-C + R3-C：primary 不達硬下限時，解鎖被其 fallback_for 遮蔽的同級合格備援，並嚴格維持原始政策順位
        ordered_pool: list[tuple[int, int, dict[str, Any]]] = [
            (int(o.get("_route_order", i)), i, o) for i, o in enumerate(pool_opts)
        ]
        if fallback_routes:
            unmet_classes = {o.get("class") for o in pool_opts if not _opt_meets(o)[0] and o.get("class")}
            if isinstance(primary, dict) and primary.get("class"):
                unmet_classes.add(primary["class"])
            base_i = len(ordered_pool)
            for j, fb_opt in enumerate(fallback_routes):
                if not isinstance(fb_opt, dict):
                    continue
                sup_by = fb_opt.get("_superseded_by")
                if not sup_by or sup_by in unmet_classes:
                    ord_key = int(fb_opt.get("_route_order", base_i + j))
                    ordered_pool.append((ord_key, base_i + j, fb_opt))
        ordered_pool.sort(key=lambda x: (x[0], x[1]))
        cleaned_pool = [
            {k: v for k, v in item.items() if k not in ("_superseded_by", "_route_order")}
            for _, _, item in ordered_pool
        ]
        qual_opts = [o for o in cleaned_pool if _opt_meets(o)[0]]
        if qual_opts:
            promoted = qual_opts[0]
            next_bk = qual_opts[1] if len(qual_opts) > 1 else None
            orig_cls = primary.get("class") if isinstance(primary, dict) else "無"
            out["primary"] = promoted
            out["backup"] = next_bk
            out["floor_warning"] = (
                f"能力下限自動升級：{orig_cls}（{actual_tier or '未知 null'}）未達 {exec_duty} 硬下限 <= {floor_tier}，"
                f"已由達標候選 {promoted['class']} 接手"
            )
            return out

    has_primary = isinstance(primary, dict) and bool(primary.get("class"))
    actual_label = f"{primary['class']}（{actual_tier or '未知 null'}）" if has_primary else "無可用模型"
    if on_miss == "hard_stop":
        if override_floor:
            out["floor_override"] = (
                f"已由使用者 --override-floor 覆寫高風險職務 {exec_duty} 硬下限（需求 <= {floor_tier}，實際 {actual_label}）"
            )
        else:
            if has_primary:
                headline = (
                    f"【等你決定】高風險職務 {exec_duty} 硬下限停派：需要 <= {floor_tier}，"
                    f"目前僅有 {actual_label}；加 --override-floor 才放行"
                )
            else:
                headline = (
                    f"【等你決定】高風險職務 {exec_duty} 硬下限停派：需要 <= {floor_tier}，"
                    "這一級目前沒有可派的主路由（請補齊達標實例）"
                )
            out["floor_blocked"] = {
                "duty": exec_duty,
                "floor_tier": str(floor_tier),
                "actual_class": primary.get("class") if has_primary else None,
                "actual_tier": actual_tier,
                "headline": headline,
            }
            out["floor_suppressed_primary"] = primary
            out["primary"] = None
            out["backup"] = None
    elif on_miss == "degrade_warn" and has_primary:
        out["floor_warning"] = f"能力降級提醒：{exec_duty} 目標 <= {floor_tier}，目前僅 {actual_label}"
    return out


def dynamic_escalation_chain(
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    task_or_duty: str,
    start_class: str,
    start_thinking: str = "high",
    *,
    priors: dict[str, Any] | None = None,
    plan_doc: dict[str, Any] | None = None,
    inventory: dict[str, Any] | None = None,
    max_steps: int = 16,
    visited_classes: set[str] | None = None,
    vendor_switched: bool = False,
    failure_count: int | None = None,
) -> dict[str, Any]:
    """PR-4（修 P1-5 與 PR-4 R1 P1-1/P2-3/P2-4/P2-5）：依職務動態產生嚴格單調升級鏈，適用所有類別含 auto:<slug>。

    不變量（嚴格單調、絕不往弱模型退、無循環、絕不碰 max/ultra 與 forbid_thinking、有限步必抵 stop）：
    1. 既有 pol['escalation'] 舊類別覆寫優先（完整解析規則層 thinking/same、when、after_peer、once 與 forbid_thinking）；
    2. 同模型升一檔（不超過模型 max_thinking 與職務上限，且不在 forbid_thinking／MANUAL_ONLY_THINKING）；
    3. 同職務候選鏈下一名（同家優先，嚴格要求已知 tier 且不弱於現任 TIER_RANK[c] <= TIER_RANK[cur]；
       PR-4 R2 P2：現任 tier 已知時由近至遠逐級升級，不跳過中間層）；
    4. 換家一次（跨家接手，全鏈最多 1 次，同樣要求已知 tier 且不弱於現任）；
    5. 終點 stop，回報【等你決定】。
    """
    if task_or_duty in dispatch.DUTIES:
        duty = task_or_duty
        level = next((v["level"] for t, v in (pol.get("tasks") or {}).items() if dispatch.duty_for(t) == duty), "high")
    elif task_or_duty in dispatch.TASK_DUTY_MAP:
        duty = dispatch.duty_for(task_or_duty) or "builder"
        level = str(((pol.get("tasks") or {}).get(task_or_duty) or {}).get("level") or "high")
    else:
        raise ValueError(f"未知任務類型或職務：{task_or_duty}")

    pr_doc = priors if priors is not None else load_priors(Path(__file__).resolve().parents[2] / "data")
    classes = (pol or {}).get("model_classes") or {}
    axis = DUTY_AXIS.get(duty, "reasoning")

    # 取得該職務合規候選清單（優先使用已傳入的 plan_doc，其次即時編譯，僅在無 mine 失敗時退回靜態路由）
    compiled_plan_cache: dict[str, Any] | None = plan_doc if isinstance(plan_doc, dict) else None
    duty_cands: list[dict[str, Any]] = []
    if isinstance(compiled_plan_cache, dict) and isinstance((compiled_plan_cache.get("duties") or {}).get(duty), dict):
        duty_cands = list(compiled_plan_cache["duties"][duty].get("candidates") or [])
    else:
        try:
            compiled_plan_cache = compile_plan(pol, mine, pr_doc, inventory=inventory)
            duty_cands = list((compiled_plan_cache["duties"].get(duty) or {}).get("candidates") or [])
        except ValueError:
            duty_cands = []
        if not duty_cands and mine is None:
            for o in ((pol.get("levels") or {}).get(level) or {}).get("route") or []:
                c = o.get("class")
                if c in classes:
                    duty_cands.append({
                        "class": c,
                        "model": classes[c]["model"],
                        "driver": classes[c]["driver"],
                        "family": dispatch.class_family(classes[c]),
                        "thinking": o.get("thinking") or "high",
                    })

    cand_by_class: dict[str, dict[str, Any]] = {str(c["class"]): c for c in duty_cands if c.get("class")}

    def _class_axis_tier(cls_name: str) -> str | None:
        if cls_name in cand_by_class and cand_by_class[cls_name].get("tier") in TIER_RANK:
            return str(cand_by_class[cls_name]["tier"])
        if cls_name in classes:
            mid = str(classes[cls_name].get("model") or "")
        elif cls_name in cand_by_class:
            mid = str(cand_by_class[cls_name].get("model") or "")
        else:
            mid = cls_name.removeprefix("auto:")
        return resolve_model_prior(mid, pr_doc)["tiers"].get(axis)

    # 收集實例實測支援思考檔位與 driver
    supported_by_cls: dict[str, set[str]] = {}
    driver_by_cls: dict[str, str] = {}
    if isinstance(inventory, dict):
        for irec in (inventory.get("instances") or {}).values():
            if not isinstance(irec, dict):
                continue
            drv = str(irec.get("driver") or "")
            for m in irec.get("models") or []:
                mid = accounts.norm(str(m.get("id") or ""))
                if drv and mid:
                    driver_by_cls.setdefault(f"auto:{mid}", drv)
                sup = {
                    str(v)
                    for o in (m.get("options") or [])
                    if o.get("id") in accounts.THINKING_OPTION_IDS
                    for v in (o.get("values") or [])
                    if str(v) in dispatch.THINKING
                }
                if sup:
                    supported_by_cls[f"auto:{mid}"] = sup
                    for cname, cfg in classes.items():
                        cfg_drv = str(cfg.get("driver") or "")
                        if accounts.norm(str(cfg.get("model") or "")) == mid and (not drv or not cfg_drv or cfg_drv == drv):
                            supported_by_cls[cname] = sup

    start_model = (
        str(classes[start_class]["model"])
        if start_class in classes
        else (str(cand_by_class[start_class]["model"]) if start_class in cand_by_class else start_class.removeprefix("auto:"))
    )
    start_meta = cand_by_class.get(start_class) or {}
    start_family = str(
        start_meta.get("family")
        or _infer_family(start_class, start_model, pol, driver=str(start_meta.get("driver") or driver_by_cls.get(start_class) or ""))
    )
    duty_cap_idx = dispatch.THINKING.index(_duty_max_thinking(duty))

    cur_cls = start_class
    cur_th = start_thinking if start_thinking in dispatch.THINKING else "high"
    cur_fam = start_family
    cur_tier = _class_axis_tier(cur_cls)
    visited_states: set[tuple[str, str]] = {(cur_cls, cur_th)}
    visited_classes = {cur_cls} | {str(c) for c in (visited_classes or ())}
    used_once_rules: set[int] = set()
    vendor_switched = bool(vendor_switched)
    steps: list[dict[str, Any]] = []

    def _safe_target_thinking(cls_name: str, wanted_th: str, *, strictly_above: str | None = None) -> str | None:
        """P2-4：統一檢查 MANUAL_ONLY_THINKING、max_thinking、職務上限、個人 forbid_thinking 與實測支援檔。"""
        cfg = classes.get(cls_name) or {}
        m_max = str(cfg.get("max_thinking") or "xhigh")
        m_cap = dispatch.THINKING.index(m_max) if m_max in dispatch.THINKING else dispatch.THINKING.index("xhigh")
        cap = min(m_cap, duty_cap_idx)
        c_meta = cand_by_class.get(cls_name) or {}
        forbid = _forbidden_thinking_for_class(
            pol, cls_name, mine,
            model=str(c_meta.get("model") or ""),
            family=str(c_meta.get("family") or ""),
            driver=str(c_meta.get("driver") or driver_by_cls.get(cls_name) or ""),
        )
        sup = supported_by_cls.get(cls_name) or set()
        min_idx = (dispatch.THINKING.index(strictly_above) + 1) if strictly_above in dispatch.THINKING else 0

        def _ok(th_name: str) -> bool:
            if th_name not in dispatch.THINKING or th_name in dispatch.MANUAL_ONLY_THINKING or th_name in forbid:
                return False
            idx = dispatch.THINKING.index(th_name)
            if idx < min_idx or idx > cap:
                return False
            return not (sup and th_name not in sup)

        if _ok(wanted_th):
            return wanted_th
        # 若期望檔位被禁用或超上限：同模型升檔往上找，換模型則優先往附近合法檔找
        if strictly_above is not None:
            for idx in range(min_idx, cap + 1):
                if _ok(dispatch.THINKING[idx]):
                    return dispatch.THINKING[idx]
            return None
        w_idx = dispatch.THINKING.index(wanted_th) if wanted_th in dispatch.THINKING else cap
        for idx in range(min(w_idx, cap), -1, -1):
            if _ok(dispatch.THINKING[idx]):
                return dispatch.THINKING[idx]
        for idx in range(min(w_idx + 1, cap + 1), cap + 1):
            if _ok(dispatch.THINKING[idx]):
                return dispatch.THINKING[idx]
        return None

    def _when_matches(when_text: Any) -> bool:
        """P2-5：精準解析 dispatch-policy.md escalation.when 條件，尊重舊規則終點語意。"""
        w = str(when_text or "").strip()
        if not w:
            return True
        if "沒有可用的 Fable" in w or "無可用的 Fable" in w:
            return "claude-fable" not in cand_by_class
        if "有可用的 Fable" in w:
            return "claude-fable" in cand_by_class
        if "尚未跑過 Neon" in w:
            return "gemini-pro" in cand_by_class and "gemini-pro" not in visited_classes
        if "尚未跑過 Carbon" in w:
            return "gemini-carbon" in cand_by_class and "gemini-carbon" not in visited_classes
        if "沒有 Claude 實例" in w:
            return not any(c.get("family") == "claude" for c in duty_cands)
        if "有 Claude 實例" in w:
            return any(c.get("family") == "claude" for c in duty_cands)
        if "沒有 Gemini 實例" in w:
            return not any(c.get("family") == "gemini" for c in duty_cands)
        if "有 Gemini" in w:
            return any(c.get("family") == "gemini" for c in duty_cands)
        return True

    def _is_monotonic_upgrade(target_tier: str | None) -> bool:
        """P1-1：升級目標必須有已知 tier，且在職務軸上絕不可比現任更弱（TIER_RANK 數字越小越強）。"""
        if target_tier not in TIER_RANK:
            return False
        if cur_tier not in TIER_RANK:
            return True
        return TIER_RANK[target_tier] <= TIER_RANK[cur_tier]

    esc_rules = list((pol or {}).get("escalation") or [])
    # R3-E2：累計失敗次數基準（考慮呼叫端傳入之 failure_count、已訪類別數，以及 scout 中已跳過首選 gemini-fast 進入 gemini-pro 的隱含前次失敗）
    prior_failures = 0
    if failure_count is not None:
        prior_failures = max(0, int(failure_count) - 1)
    prior_failures = max(prior_failures, max(0, len(visited_classes) - 1))
    if duty == "scout" and start_class != "gemini-fast" and "gemini-fast" in cand_by_class:
        prior_failures = max(prior_failures, 1)

    for step_no in range(1, max_steps + 1):
        moved = False
        effective_failures = prior_failures + step_no

        # 0. R2-E + R3-E1/E2：級別升級規則（如 from: medium, to: higher, after_failures: 2），僅自合規編譯候選補入，絕不放回 denied／未登記類別
        for r_idx, rule in enumerate(esc_rules):
            if r_idx in used_once_rules:
                continue
            raw_fr, raw_to = rule.get("from"), rule.get("to")
            if isinstance(raw_fr, str) and isinstance(raw_to, str) and raw_fr == level and raw_to in (pol.get("levels") or {}):
                after_n = int(rule.get("after_failures") or 1)
                if effective_failures >= after_n and _when_matches(rule.get("when")):
                    level = raw_to
                    used_once_rules.add(r_idx)
                    target_duties = {
                        dispatch.duty_for(t)
                        for t, tspec in (pol.get("tasks") or {}).items()
                        if tspec.get("level") == level and dispatch.duty_for(t)
                    }
                    if isinstance(compiled_plan_cache, dict):
                        for td in sorted(target_duties):
                            for cand in ((compiled_plan_cache.get("duties") or {}).get(td) or {}).get("candidates") or []:
                                c = str(cand.get("class") or "")
                                if c and c not in cand_by_class:
                                    duty_cands.append(dict(cand))
                                    cand_by_class[c] = dict(cand)
                    elif mine is None:
                        for o in ((pol.get("levels") or {}).get(level) or {}).get("route") or []:
                            c = o.get("class")
                            if c in classes and c not in cand_by_class:
                                cand_entry = {
                                    "class": c,
                                    "model": classes[c]["model"],
                                    "driver": classes[c]["driver"],
                                    "family": dispatch.class_family(classes[c]),
                                    "thinking": o.get("thinking") or "high",
                                }
                                duty_cands.append(cand_entry)
                                cand_by_class[c] = cand_entry
                    break

        # 1. 優先比對舊類別政策覆寫規則（完整解析規則層 thinking/same、when、after_peer、once 與 forbid_thinking）
        for r_idx, rule in enumerate(esc_rules):
            if rule.get("once") and r_idx in used_once_rules:
                continue
            raw_fr = rule.get("from")
            fr = {"class": raw_fr} if isinstance(raw_fr, str) else (raw_fr if isinstance(raw_fr, dict) else {})
            if fr.get("class") != cur_cls:
                continue
            if fr.get("thinking") and fr.get("thinking") != cur_th:
                continue
            if fr.get("levels") and level not in (fr.get("levels") or []):
                continue
            if not _when_matches(rule.get("when")):
                continue

            raw_to = rule.get("to")
            if raw_to == "stop":
                if rule.get("after_peer"):
                    has_unvisited_peer = any(
                        c["class"] not in visited_classes
                        and c.get("family") != cur_fam
                        and _is_monotonic_upgrade(_class_axis_tier(str(c["class"])))
                        for c in duty_cands
                    )
                    if not vendor_switched and has_unvisited_peer:
                        continue
                steps.append({
                    "step": step_no,
                    "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
                    "to": "stop",
                    "reason": "policy_stop",
                    "why": str(rule.get("why") or "命中政策升級終點，回報【等你決定】"),
                })
                return {
                    "duty": duty,
                    "level": level,
                    "start": {"class": start_class, "thinking": start_thinking, "family": start_family, "tier": _class_axis_tier(start_class)},
                    "steps": steps,
                    "terminated_with_stop": True,
                }

            if isinstance(raw_to, str):
                to = {"class": raw_to, "thinking": rule.get("thinking")}
            elif isinstance(raw_to, dict):
                to = dict(raw_to)
            else:
                continue

            if to.get("class") in cand_by_class:
                t_cls = str(to["class"])
                t_tier = _class_axis_tier(t_cls)
                if not _is_monotonic_upgrade(t_tier):
                    continue
                raw_th = to.get("thinking")
                if raw_th == "same":
                    wanted_th = cur_th
                elif isinstance(raw_th, str) and raw_th:
                    wanted_th = raw_th
                else:
                    wanted_th = str(cand_by_class[t_cls].get("thinking") or "high")
                t_th = _safe_target_thinking(t_cls, wanted_th, strictly_above=cur_th if t_cls == cur_cls else None)
                if t_th is None or (t_cls, t_th) in visited_states:
                    continue
                t_fam = str(cand_by_class[t_cls].get("family") or _infer_family(t_cls, cand_by_class[t_cls].get("model", ""), pol))
                is_cross = t_fam != cur_fam
                if is_cross and vendor_switched:
                    continue
                if is_cross:
                    vendor_switched = True
                if rule.get("once"):
                    used_once_rules.add(r_idx)
                steps.append({
                    "step": step_no,
                    "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
                    "to": {"class": t_cls, "thinking": t_th, "family": t_fam, "tier": t_tier},
                    "reason": "policy_override",
                    "why": str(rule.get("why") or f"依政策升級規則轉至 {t_cls}({t_th})"),
                })
                cur_cls, cur_th, cur_fam, cur_tier = t_cls, t_th, t_fam, t_tier
                visited_states.add((cur_cls, cur_th))
                visited_classes.add(cur_cls)
                moved = True
                break
        if moved:
            continue

        # 2. 同模型升一檔（不超過職務／模型上限、絕不碰 max/ultra 與 forbid_thinking）
        nxt_th = _safe_target_thinking(cur_cls, cur_th, strictly_above=cur_th)
        if nxt_th and (cur_cls, nxt_th) not in visited_states:
            steps.append({
                "step": step_no,
                "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
                "to": {"class": cur_cls, "thinking": nxt_th, "family": cur_fam, "tier": cur_tier},
                "reason": "step_up_thinking",
                "why": f"同模型 {cur_cls} 升一檔思考：{cur_th} -> {nxt_th}",
            })
            cur_th = nxt_th
            visited_states.add((cur_cls, cur_th))
            continue

        # 3. 同職務候選鏈下一名（同家優先；P1-1 嚴格單調：僅挑已知 tier 且不弱於現任之候選）
        same_fam_pool = [
            (TIER_RANK[_class_axis_tier(str(c["class"]))], idx, c)
            for idx, c in enumerate(duty_cands)
            if c["class"] not in visited_classes
            and c.get("family") == cur_fam
            and _is_monotonic_upgrade(_class_axis_tier(str(c["class"])))
        ]
        if cur_cls in [str(c["class"]) for c in duty_cands]:
            cur_idx = [str(c["class"]) for c in duty_cands].index(cur_cls)
            # 若同家有更強 tier（rank 更小）可升；同 tier 則只取排在現任之後者
            same_fam_pool = [
                item for item in same_fam_pool
                if (cur_tier in TIER_RANK and item[0] < TIER_RANK[cur_tier]) or item[1] > cur_idx
            ]
        if cur_tier in TIER_RANK:
            # PR-4 R2 P2：同家依候選鏈由近至遠逐級升級（T3 -> T2 -> T1），不直接跳到同家最強而跳過中間層；
            # 距離＝現任 rank − 目標 rank（>= 0，單調不退），同距離照候選鏈順序。
            same_fam_pool.sort(key=lambda x: (TIER_RANK[cur_tier] - x[0], x[1]))
        else:
            # 現任 tier 未知：無從判斷遠近，沿用最強優先（不冒險落到可能比現任弱的候選）
            same_fam_pool.sort(key=lambda x: (x[0], x[1]))
        picked_same = None
        for _, _, cand in same_fam_pool:
            t_cls = str(cand["class"])
            t_th = _safe_target_thinking(t_cls, str(cand.get("thinking") or "high"))
            if t_th is not None and (t_cls, t_th) not in visited_states:
                picked_same = (t_cls, t_th, _class_axis_tier(t_cls))
                break
        if picked_same is not None:
            t_cls, t_th, t_tier = picked_same
            steps.append({
                "step": step_no,
                "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
                "to": {"class": t_cls, "thinking": t_th, "family": cur_fam, "tier": t_tier},
                "reason": "next_candidate_same_family",
                "why": f"同職務 {duty} 候選鏈下一名（同家 {cur_fam}，{t_tier}）：{t_cls}({t_th})",
            })
            cur_cls, cur_th, cur_tier = t_cls, t_th, t_tier
            visited_states.add((cur_cls, cur_th))
            visited_classes.add(cur_cls)
            continue

        # 4. 換家一次（跨家接手，全鏈最多 1 次；P1-1 + R3-F 嚴格單調偏序：只升往更強 tier，或同 tier 時依固定家族拓撲序 gemini < codex < claude，保證逐步無狀態查詢 0 循環）
        if not vendor_switched:
            fam_ord = {"gemini": 0, "codex": 1, "claude": 2}
            cur_f_rank = fam_ord.get(str(cur_fam or "").lower(), 3)
            cross_pool = []
            for idx, c in enumerate(duty_cands):
                c_cls = str(c["class"])
                if c_cls in visited_classes or c.get("family") == cur_fam or c.get("family") == start_family:
                    continue
                c_tier = _class_axis_tier(c_cls)
                if not _is_monotonic_upgrade(c_tier):
                    continue
                c_t_rank = TIER_RANK[c_tier]
                strictly_stronger = (cur_tier not in TIER_RANK) or (c_t_rank < TIER_RANK[cur_tier])
                if not strictly_stronger and fam_ord.get(str(c.get("family") or "").lower(), 3) <= cur_f_rank:
                    continue
                cross_pool.append((c_t_rank, idx, c))
            cross_pool.sort(key=lambda x: (x[0], x[1]))
            picked_cross = None
            for _, _, cand in cross_pool:
                t_cls = str(cand["class"])
                t_th = _safe_target_thinking(t_cls, str(cand.get("thinking") or "high"))
                if t_th is not None and (t_cls, t_th) not in visited_states:
                    t_fam = str(cand.get("family") or _infer_family(t_cls, cand.get("model", ""), pol))
                    picked_cross = (t_cls, t_th, t_fam, _class_axis_tier(t_cls))
                    break
            if picked_cross is not None:
                t_cls, t_th, t_fam, t_tier = picked_cross
                vendor_switched = True
                steps.append({
                    "step": step_no,
                    "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
                    "to": {"class": t_cls, "thinking": t_th, "family": t_fam, "tier": t_tier},
                    "reason": "cross_vendor_once",
                    "why": f"同職務 {duty} 換家接手一次（{cur_fam} -> {t_fam}，{t_tier}）：{t_cls}({t_th})",
                })
                cur_cls, cur_th, cur_fam, cur_tier = t_cls, t_th, t_fam, t_tier
                visited_states.add((cur_cls, cur_th))
                visited_classes.add(cur_cls)
                continue

        # 5. 終點 stop
        steps.append({
            "step": step_no,
            "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
            "to": "stop",
            "reason": "stop",
            "why": "升級鏈終點：同模型升檔、同職務候選與換家一次皆無法收斂，停下來回報【等你決定】",
        })
        return {
            "duty": duty,
            "level": level,
            "start": {"class": start_class, "thinking": start_thinking, "family": start_family, "tier": _class_axis_tier(start_class)},
            "steps": steps,
            "terminated_with_stop": True,
        }

    # 防禦性上限收斂（保證不論 max_steps 多小皆必以 stop 結尾）
    steps.append({
        "step": len(steps) + 1,
        "from": {"class": cur_cls, "thinking": cur_th, "tier": cur_tier},
        "to": "stop",
        "reason": "stop_max_steps",
        "why": f"已達升級步數上限（{max_steps}），強制停下來回報【等你決定】",
    })
    return {
        "duty": duty,
        "level": level,
        "start": {"class": start_class, "thinking": start_thinking, "family": start_family, "tier": _class_axis_tier(start_class)},
        "steps": steps,
        "terminated_with_stop": True,
    }


def next_escalation(
    pol: dict[str, Any],
    mine: dict[str, Any] | None,
    task_or_duty: str,
    current_class: str,
    current_thinking: str = "high",
    **kwargs: Any,
) -> dict[str, Any]:
    """回傳目前 (class, thinking) 在該職務動態升級鏈中的單一「下一步」。"""
    chain = dynamic_escalation_chain(pol, mine, task_or_duty, current_class, current_thinking, **kwargs)
    return chain["steps"][0]


def digest(
    state: Path | str,
    data: Path | str,
    mine: dict[str, Any] | None = None,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """PR-4 每週差異提醒（完整承接原每週差異報表，純唯讀零寫檔）：

    彙整：
    1. 舊 trials.json 唯讀相容（status=trial 去噪判定 trial_promote/trial_demote，導向 pending-plan 簽核）；
    2. 環境新發現但尚未探測驗證之模型（inventory.json / capabilities.json）；
    3. 待簽核分工提案（pending-plan.json）；
    4. 實地良率觸頂提醒（clean_table ceiling_warn：n >= 20 且 Wilson 95% CI 下限 > 85%）；
    5. 近 N 天撞額度與 thinking_preference 體檢；
    6. 規約表新鮮度檢查；
    7. Phase 3 真實翻車題庫（papercut）回歸與待處置彙整。
    """
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    base = Path(state)
    data_dir = Path(data)
    pol = dispatch.policy(data_dir)
    trials = _load_trials_readonly(base)
    log_rows, _ = dispatch.read_log(dispatch.log_path(base))
    anns = dispatch.read_annotations(base)
    legacy_counts: dict[str, int] = {}
    for r in log_rows:
        lk = dispatch.legacy_record_fingerprint(r)
        if lk:
            legacy_counts[lk] = legacy_counts.get(lk, 0) + 1
    ambiguous_legacy = {k for k, c in legacy_counts.items() if c > 1}
    proj_rows = [
        dispatch.project_record(r, annotations=anns, pol=pol, ambiguous_legacy_keys=ambiguous_legacy)
        for r in log_rows
    ]
    items: list[dict[str, Any]] = []

    # 1. 舊版 trials.json 唯讀相容（只計去噪口徑 origin=="field" 且 model_ok is not None）
    clean_field = [p for p in proj_rows if p.get("origin") == "field" and p.get("model_ok") is not None]
    classes_cfg = pol.get("model_classes") or {}
    for model, info in sorted((trials.get("models") or {}).items()):
        if not isinstance(info, dict):
            continue
        st = info.get("status")
        if st == "discovered":
            items.append({
                "kind": "unverified_models",
                "model": model,
                "message": f"舊試用檔記錄新模型 {model} 尚未驗證（改跑 accounts.py probe-plan 與 routing_compiler.py plan）",
            })
        elif st == "trial":
            norm_m = accounts.norm(model)
            m_rows = [p for p in clean_field if accounts.norm(p.get("judged_model") or p.get("model")) == norm_m]
            base_cls = info.get("baseline")
            base_model = (classes_cfg.get(base_cls) or {}).get("model") if base_cls else None
            if base_model:
                norm_b = accounts.norm(base_model)
                b_rows = [p for p in clean_field if accounts.norm(p.get("judged_model") or p.get("model")) == norm_b]
            elif base_cls:
                b_rows = [p for p in clean_field if p.get("class") == base_cls]
            else:
                b_rows = []
            if len(m_rows) < MIN_TRIAL_SAMPLES:
                items.append({
                    "kind": "trial_progress",
                    "model": model,
                    "message": f"試用中 {model}：目前去噪可評 {len(m_rows)}/{MIN_TRIAL_SAMPLES} 筆委派紀錄，樣本不足尚不判定",
                })
            else:
                ra = sum(1 for p in m_rows if p.get("model_ok") is True) / len(m_rows) * 100
                if base_cls and len(b_rows) >= MIN_BASELINE_SAMPLES:
                    rb = sum(1 for p in b_rows if p.get("model_ok") is True) / len(b_rows) * 100
                    gap = round(rb - ra, 1)
                    if gap >= MAX_GAP_PP:
                        items.append({
                            "kind": "trial_demote",
                            "model": model,
                            "message": f"建議退回 {model}（可執行 routing_compiler.py plan 產出提案）：去噪 model_ok 良率 {ra:.1f}%，比 {base_cls}（{rb:.1f}%）低 {gap} 個百分點",
                        })
                    else:
                        items.append({
                            "kind": "trial_promote",
                            "model": model,
                            "message": f"建議透過 routing_compiler.py plan 升級 {model}：去噪 model_ok 良率 {ra:.1f}%（{len(m_rows)} 筆），與 {base_cls} 差距 {gap} 個百分點（門檻 {MAX_GAP_PP}）",
                        })
                else:
                    items.append({
                        "kind": "trial_ready",
                        "model": model,
                        "message": f"試用中 {model} 已達去噪 {len(m_rows)} 筆（model_ok 良率 {ra:.1f}%），可執行 routing_compiler.py plan 評估進正式分工",
                    })

    # 1a. 環境新發現但尚未探測驗證之模型格（零耗額 inventory.json）
    inv = accounts.load_inventory(base)
    if isinstance(inv, dict):
        unver_n = 0
        for irec in (inv.get("instances") or {}).values():
            if not isinstance(irec, dict) or not irec.get("primary_driver", True):
                continue
            for m in irec.get("models") or []:
                if m.get("filter_status") == "keep" and m.get("probe_status") in ("listed", "stale", "transient_error"):
                    unver_n += 1
        if unver_n > 0:
            items.append({
                "kind": "unverified_models",
                "model": None,
                "message": f"發現 {unver_n} 格尚未探測驗證之模型；要探測請執行 accounts.py probe-plan",
            })

    # 1b. 待簽核分工提案（pending-plan.json）
    ppath = pending_plan_path(base)
    if ppath.is_file():
        try:
            pdoc = json.loads(ppath.read_text(encoding="utf-8-sig"))
            ndiffs = len(pdoc.get("diffs") or [])
            items.append({
                "kind": "pending_plan",
                "model": None,
                "message": f"有待簽核分工變更提案（{ndiffs} 項變動）：檢視後執行 routing_compiler.py apply 套用",
            })
        except (OSError, ValueError):
            pass

    # 2. 實地良率觸頂提醒（clean_table 有 ceiling_warn：n >= 20 且 Wilson 95% CI 下限 > 85%）
    st_summary = dispatch.stats(pol, log_rows, annotations=anns)
    ceilings = [c for c in (st_summary.get("clean_table") or []) if c.get("ceiling_warn")]
    if ceilings:
        labels = "、".join(f"{c['level']}/{c['model']}({c['thinking']} {c['ok']}/{c['n']})" for c in ceilings[:4])
        more = f" 等 {len(ceilings)} 組" if len(ceilings) > 4 else ""
        items.append({
            "kind": "ceiling_warn",
            "model": None,
            "message": f"實地良率觸頂提醒：{labels}{more} 的 Wilson 95% CI 下限已高於 85%，跨模型排名請改看同題配對盲評",
        })

    # 3. 近 N 天撞額度體檢（納入 error_kind == "quota_exhausted" 與投影後 infra_issue == "quota"）
    cutoff = now_dt - timedelta(days=days)
    recent_quota = 0
    for r, p in zip(log_rows, proj_rows):
        if r.get("error_kind") != "quota_exhausted" and p.get("infra_issue") != "quota":
            continue
        ts_s = str(p.get("ts") or r.get("ts") or "")
        dt = _parse_dt(ts_s)
        if dt is not None and dt >= cutoff:
            recent_quota += 1
    pref = (mine or {}).get("thinking_preference")
    if pref == "max_available" and recent_quota >= QUOTA_HIT_WARN:
        items.append({
            "kind": "thinking_downgrade_hint",
            "model": None,
            "message": f"近 {days} 天撞額度（含 quota_exhausted 與投影額度問題）{recent_quota} 次；目前 thinking_preference 是 max_available，可考慮降一級到 balanced（由你決定）",
        })

    # 4. 規約表新鮮度檢查
    term_errs = accounts.check_terms(accounts.load_terms(data_dir), now_dt.date())
    for e in term_errs:
        items.append({"kind": "terms_check", "model": None, "message": f"規約表提醒：{e}"})

    # 5. Phase 3 真實翻車題庫（papercut）回歸與待處置彙整（唯讀）
    try:
        import papercut

        if papercut.state_path(base).is_file():
            ps = papercut.summarize(base, now=now_dt, readonly=True)
            if ps.get("regression_reopened", 0) > 0:
                items.append({
                    "kind": "papercut_reopened",
                    "model": None,
                    "message": f"papercut 有 {ps['regression_reopened']} 筆結案後回歸重開，請優先檢視（papercut.py list --status regression_reopened）",
                })
            if ps.get("ready_for_triage", 0) > 0:
                items.append({
                    "kind": "papercut_ready",
                    "model": None,
                    "message": f"papercut 有 {ps['ready_for_triage']} 筆達處置門檻，可升級進 skill_eval 校準考題（papercut.py promote <id>）",
                })
    except Exception:  # noqa: BLE001, S110  papercut 狀態不可讀時降級略過，不中斷每週差異報表
        pass

    return {
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "window_days": days,
        "recent_quota_hits": recent_quota,
        "items": items,
    }


def _infer_driver_from_model(model_id: str) -> str | None:
    m = accounts.norm(model_id)
    if m.startswith("claude-"):
        return "claudeAgent"
    if m.startswith("gemini-"):
        return "antigravity"
    if m.startswith("gpt-") or "codex" in m:
        return "codex"
    return None


def _load_autoscan_unknowns(state: Path | str | None) -> list[str]:
    """若本機已有 B2 autoscan.py 產出的 scan.json，一併讀取 models.unknown_to_routing 串接 Q27 新模型偵測。"""
    if state is None:
        return []
    p = Path(state) / "autoscan" / "scan.json"
    if not p.is_file():
        return []
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    models_sec = doc.get("models") if isinstance(doc, dict) else None
    unk = models_sec.get("unknown_to_routing") if isinstance(models_sec, dict) else None
    if not isinstance(unk, list):
        return []
    return [accounts.norm(str(x)) for x in unk if isinstance(x, str) and accounts.norm(str(x))]


def _dry_run_benchmarks(
    state: Path | str,
    *,
    mine: dict[str, Any] | None = None,
    benchmarks_file: Path | str | None = None,
    fetcher: Any = None,
    environ: dict[str, str] | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """dry_run=True 時僅於記憶體計算基準正規化，對磁碟零寫入。"""
    base = Path(state)
    env = os.environ if environ is None else environ
    warnings: list[str] = []
    prev = load_benchmarks(base)
    try:
        if benchmarks_file is not None:
            loaded = json.loads(Path(benchmarks_file).read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict) and isinstance(loaded.get("models"), dict) and "schema_version" in loaded:
                doc = loaded
            else:
                doc = normalize_benchmark_sources(loaded, now=now)
        elif fetcher is not None:
            raw_sources = fetcher()
            doc = normalize_benchmark_sources(raw_sources, now=now)
        else:
            combined: dict[str, dict[str, Any]] = {}
            try:
                combined.update(fetch_aihot_benchmarks(state=None, now=now))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"AIHOT 抓取降級：{exc}")
            aa_key = str(env.get("ARTIFICIAL_ANALYSIS_API_KEY") or "").strip()
            if aa_key:
                try:
                    combined.update(fetch_artificial_analysis_benchmarks(api_key=aa_key, now=now))
                except Exception:  # noqa: BLE001
                    warnings.append("Artificial Analysis API v2 抓取失敗（已略過）")
            else:
                warnings.append("未設定 ARTIFICIAL_ANALYSIS_API_KEY，已略過選配來源 artificialanalysis.ai")
            if not combined:
                raise ValueError("所有線上榜單來源皆無法取得（離線或限流）")
            doc = normalize_benchmark_sources(combined, now=now)
        return doc, {
            "refreshed": True,
            "dry_run": True,
            "skipped_scheduled": False,
            "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=env),
            "reason": None,
            "benchmarks_path": str(benchmarks_path(base)),
            "models_count": len(doc.get("models") or {}),
            "warnings": warnings,
        }
    except Exception as exc:  # noqa: BLE001
        return prev, {
            "refreshed": False,
            "dry_run": True,
            "skipped_scheduled": False,
            "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=env),
            "reason": f"外部基準更新失敗（{exc}），已沿用本機既有快取",
            "benchmarks_path": str(benchmarks_path(base)),
            "models_count": len(prev.get("models") or {}),
            "warnings": warnings,
        }


def recommend_routing(
    data: Path | str,
    state: Path | str,
    pol: dict[str, Any] | None = None,
    mine: dict[str, Any] | None = None,
    *,
    fetch: bool = True,
    benchmarks_file: Path | str | None = None,
    fetcher: Any = None,
    inventory: dict[str, Any] | None = None,
    include_agy_cli: bool = False,
    agy_runner: Any = None,
    dry_run: bool = False,
    home: Path | str | None = None,
    environ: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Q27 新模型與按需榜單建議閉環：
    1. 結合環境模型探索（T3 快取、Claude *-cc.json、Codex models_cache.json、選配 agy models）與 autoscan 掃描結果，
       找出路由表尚未收錄之新模型（unknown_models）；
    2. 按需抓榜單（預設不排程自動抓；使用者下指令才抓，或用 --no-fetch 僅讀既有快取）；
    3. 尚無榜單評分（或樣本不足）的新模型明確標示「尚無評分，先不改路由」，絕不混入路由變更候選；
    4. 已有評分且達門檻／優於或平手現任的新模型，結合 compile_plan 與 diff_plans 產出結構化修改建議（diff）；
    5. 嚴守「使用者點頭才套用、不自動改設定」：絕不修改 compiled-plan.json、dispatch-policy.md、dispatch.md 或 overrides.yaml；
       僅在有實質 diff 且 dry_run=False 時寫入待簽核提案 pending-plan.json，待使用者確認後執行 apply 才生效。
    """
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    base = Path(state)
    data_dir = Path(data)
    pol = pol or dispatch.policy(data_dir)
    if mine is None:
        mine = dispatch.effective_personal(None, state=base, data=data_dir, pol=pol, home=home, environ=environ)
    priors = load_priors(data_dir)
    terms = accounts.load_terms(data_dir)
    caps = accounts.load_matrix(base)
    current_accepted = load_compiled_plan(base)

    exc_norms: set[str] = {
        accounts.norm(str(x))
        for x in ((mine or {}).get("exclude_models") or [])
        if isinstance(x, str) and x.strip()
    }
    inc_norms: set[str] = {
        accounts.norm(str(x))
        for x in ((mine or {}).get("include_models") or [])
        if isinstance(x, str) and x.strip()
    }
    effective_excluded_norms: set[str] = exc_norms - inc_norms

    # 1. 整理已知模型（dispatch-policy.md 的 model_classes ＋ 已簽核 compiled-plan.json 內未遭 exclude_models 排除的 auto:<slug>）
    known_norms: set[str] = set()
    known_canonicals: set[str] = set()
    for cfg in ((pol.get("model_classes") or {}).values()):
        if isinstance(cfg, dict) and cfg.get("model"):
            nm = accounts.norm(str(cfg["model"]))
            if nm not in effective_excluded_norms:
                known_norms.add(nm)
                known_canonicals.add(canonical_model(nm, priors))
    if isinstance(current_accepted, dict):
        for sec in ("routes_by_level", "reviews_by_level"):
            for items in ((current_accepted.get(sec) or {}).values()):
                for it in (items or []):
                    cname = str((it or {}).get("class") or "")
                    if cname.startswith("auto:"):
                        nm = accounts.norm(cname.removeprefix("auto:"))
                        if nm not in effective_excluded_norms:
                            known_norms.add(nm)
                            known_canonicals.add(canonical_model(nm, priors))
    retired_prior_models: set[str] = {
        accounts.norm(str(pk))
        for pk, pv in ((priors.get("models") or {}).items())
        if isinstance(pv, dict)
        and pv.get("kind") != "citation"
        and accounts.norm(str(pk)) not in known_norms
        and canonical_model(str(pk), priors) not in known_canonicals
    }

    # 2. 環境模型探索＋串接 autoscan unknown_to_routing（R1 B2 + R3 B3：僅可用非 filtered/denied/excluded 型號可作後繼替代參照）
    inv = copy.deepcopy(inventory) if isinstance(inventory, dict) else accounts.discover_env_models(
        home=home, state=base, data=data_dir, mine=mine, pol=pol,
        environ=environ, now=now_dt, include_agy_cli=include_agy_cli, agy_runner=agy_runner,
    )
    usable_inv_norms: set[str] = set()
    blocked_inv_norms: set[str] = set()
    for irec in ((inv.get("instances") or {}).values()):
        if not isinstance(irec, dict) or not irec.get("primary_driver", True):
            continue
        if str(irec.get("driver") or "") not in accounts.PRIMARY_DRIVERS:
            continue
        for m in (irec.get("models") or []):
            if not isinstance(m, dict):
                continue
            mid_s = accounts.norm(str(m.get("id") or ""))
            if not mid_s:
                continue
            if mid_s in effective_excluded_norms or m.get("probe_status") == "denied" or m.get("filter_status") == "filtered":
                blocked_inv_norms.add(mid_s)
                continue
            if accounts.is_unopted_opt_in_model(pol, mine, mid_s)[0]:
                blocked_inv_norms.add(mid_s)
                continue
            usable_inv_norms.add(mid_s)

    cap_denied_norms: set[str] = set()
    cap_ok_norms: set[str] = set()
    for crec in ((caps or {}).values()):
        if not isinstance(crec, dict):
            continue
        for mid_k, cinfo in ((crec.get("models") or {}).items()):
            if not isinstance(cinfo, dict):
                continue
            cm = accounts.norm(str(mid_k or ""))
            if not cm:
                continue
            if cinfo.get("ok") is True or cinfo.get("status") in ("verified", "listed"):
                cap_ok_norms.add(cm)
            elif cinfo.get("status") == "denied":
                cap_denied_norms.add(cm)

    unavailable_norms: set[str] = (
        effective_excluded_norms
        | (blocked_inv_norms - usable_inv_norms)
        | (cap_denied_norms - cap_ok_norms - usable_inv_norms)
    )
    all_seen_norms: set[str] = set(known_norms) | usable_inv_norms
    for asc_m in _load_autoscan_unknowns(base):
        if asc_m and asc_m not in unavailable_norms and not accounts.is_unopted_opt_in_model(pol, mine, asc_m)[0]:
            all_seen_norms.add(asc_m)

    excluded_legacy_map: dict[str, list[str]] = {}
    excluded_opt_in_map: dict[str, str] = {}
    opt_in_family_by_model: dict[str, str] = {}

    def _classify_special_exclusion(mid: str) -> str | None:
        """檢查是否應因『舊代型號』或『未宣告 opt_in 選配家族』排除出新模型提案；回傳排除類別或 None。"""
        newer_vers = accounts.superseded_by_newer_version(mid, all_seen_norms)
        if newer_vers or mid in retired_prior_models:
            excluded_legacy_map.setdefault(mid, newer_vers or ["現役後繼模型"])
            return "legacy"
        unopt, opt_parent = accounts.is_unopted_opt_in_model(pol, mine, mid)
        if opt_parent:
            if unopt:
                excluded_opt_in_map.setdefault(mid, opt_parent)
                return "opt_in"
            opt_in_family_by_model[mid] = opt_parent
        return None

    unknown_by_model: dict[str, dict[str, Any]] = {}
    active_drivers_in_inv: set[str] = set()
    for iid, irec in ((inv.get("instances") or {}).items()):
        if not isinstance(irec, dict) or not irec.get("primary_driver", True):
            continue
        drv = str(irec.get("driver") or "")
        if drv not in accounts.PRIMARY_DRIVERS:
            continue
        active_drivers_in_inv.add(drv)
        for m in (irec.get("models") or []):
            if m.get("probe_status") == "denied":
                continue
            mid = accounts.norm(str(m.get("id") or ""))
            if not mid or mid in effective_excluded_norms or mid in known_norms or canonical_model(mid, priors) in known_canonicals:
                if mid in effective_excluded_norms:
                    m["filter_status"] = "filtered"
                continue
            excl_kind = _classify_special_exclusion(mid)
            if excl_kind is not None:
                m["filter_status"] = "filtered"
                continue
            if m.get("filter_status") == "filtered":
                continue
            st, _ = accounts.model_status(mid, None, mine, None, accounts.role_models(pol, drv), driver=drv)
            if st == "filtered":
                m["filter_status"] = "filtered"
                continue
            rec_u = unknown_by_model.setdefault(mid, {"drivers": set(), "instances": set()})
            rec_u["drivers"].add(drv)
            rec_u["instances"].add(str(iid))

    for asc_mid in _load_autoscan_unknowns(base):
        if (
            asc_mid in unavailable_norms
            or asc_mid in unknown_by_model
            or asc_mid in known_norms
            or canonical_model(asc_mid, priors) in known_canonicals
        ):
            continue
        if _classify_special_exclusion(asc_mid) is not None:
            continue
        drv = _infer_driver_from_model(asc_mid)
        if drv not in accounts.PRIMARY_DRIVERS:
            st, _ = accounts.model_status(asc_mid, None, mine, None, accounts.role_models(pol))
            if st != "filtered":
                unknown_by_model[asc_mid] = {"drivers": set(), "instances": {"autoscan"}}
            continue
        if active_drivers_in_inv and drv not in active_drivers_in_inv:
            continue
        st, _ = accounts.model_status(asc_mid, None, mine, None, accounts.role_models(pol, drv), driver=drv)
        if st == "filtered":
            continue
        unknown_by_model[asc_mid] = {"drivers": {drv}, "instances": {"autoscan"}}
        # 補入記憶體 inventory 供後續已評分編譯使用
        insts_map = inv.setdefault("instances", {})
        target_irec = next(
            (r for r in insts_map.values() if isinstance(r, dict) and r.get("driver") == drv and r.get("primary_driver", True)),
            None,
        )
        if target_irec is not None:
            target_irec.setdefault("models", []).append({
                "id": asc_mid, "label": asc_mid, "options": [], "filter_status": "keep", "probe_status": "listed",
            })
        else:
            insts_map[f"autoscan_{drv}"] = {
                "id": f"autoscan_{drv}", "driver": drv, "label": f"autoscan-{drv}",
                "source": "autoscan", "checked_at": now_dt.isoformat(timespec="seconds"),
                "primary_driver": True, "default_usage_scope": "auto_dispatch", "tos_status": "managed",
                "models": [{"id": asc_mid, "label": asc_mid, "options": [], "filter_status": "keep", "probe_status": "listed"}],
            }

    unknown_models = sorted(unknown_by_model.keys())
    excluded_legacy_list = [
        {"model": m_id, "replaced_by": repl, "note": f"{m_id}（舊型號：同系列已有 {'、'.join(repl)}，已排除）"}
        for m_id, repl in sorted(excluded_legacy_map.items())
    ]
    excluded_opt_in_list = [
        {"model": m_id, "opt_in_class": p_cls, "note": f"{m_id}（選配家族：繼承 {p_cls} opt_in，未列於 opt_in_classes，先不改路由）"}
        for m_id, p_cls in sorted(excluded_opt_in_map.items())
    ]

    # 3. 按需抓榜單（或唯讀既有快取）
    want_refresh = bool(fetch or benchmarks_file is not None or fetcher is not None)
    if want_refresh:
        if dry_run:
            bm, bm_res = _dry_run_benchmarks(
                base, mine=mine, benchmarks_file=benchmarks_file, fetcher=fetcher, environ=environ, now=now_dt,
            )
        else:
            bm_res = refresh_benchmarks_on_demand(
                base, mine=mine, scheduled=False, benchmarks_file=benchmarks_file,
                fetcher=fetcher, environ=environ, now=now_dt,
            )
            bm = load_benchmarks(base)
    else:
        bm = load_benchmarks(base)
        bm_res = {
            "refreshed": False,
            "skipped_scheduled": False,
            "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=environ),
            "reason": "已指定 --no-fetch，僅使用本機既有快取與公開先驗表",
            "benchmarks_path": str(benchmarks_path(base)),
            "models_count": len(bm.get("models") or {}),
            "warnings": [],
        }

    # 4. 逐一判定新模型評分狀態（無分數者明寫「尚無評分，先不改路由」）
    assessments: list[dict[str, Any]] = []
    scored_unknowns: set[str] = set()
    unscored_unknowns: set[str] = set()
    for mid in unknown_models:
        pr = resolve_model_prior(mid, priors, bm, now=now_dt)
        tiers = pr["tiers"]
        has_score = any(tiers.get(ax) in TIER_RANK for ax in ("coding", "reasoning", "review"))
        opt_fam = opt_in_family_by_model.get(mid)
        opt_tag = f"［選配家族：{opt_fam}］" if opt_fam else ""
        if not has_score:
            unscored_unknowns.add(mid)
            assessments.append({
                "model": mid,
                "class": f"auto:{mid}",
                "drivers": sorted(unknown_by_model[mid]["drivers"]),
                "opt_in_family": opt_fam,
                "scored": False,
                "tiers": tiers,
                "sources": pr["sources"],
                "action": "hold_no_score",
                "recommendation": f"{mid}{opt_tag}：尚無評分，先不改路由",
            })
        else:
            scored_unknowns.add(mid)
            t_summary = "、".join(f"{ax}={tiers[ax]}" for ax in ("coding", "reasoning", "review") if tiers.get(ax))
            assessments.append({
                "model": mid,
                "class": f"auto:{mid}",
                "drivers": sorted(unknown_by_model[mid]["drivers"]),
                "opt_in_family": opt_fam,
                "scored": True,
                "tiers": tiers,
                "sources": pr["sources"],
                "action": "evaluated",
                "recommendation": f"{mid}{opt_tag}：已取得榜單序位（{t_summary}）",
            })

    current = current_accepted if current_accepted is not None else import_v3(data_dir, None, pol, mine, now=now_dt, write=False)
    changes: list[dict[str, Any]] = []
    evidence_notes: list[dict[str, str]] = []
    pending_path_str: str | None = None

    # 5. 僅針對「已有評分」的新模型結合 compile_plan 評估路由修改建議（無評分新模型嚴格排除，絕不混入提案）
    if scored_unknowns:
        scored_inv = copy.deepcopy(inv)
        for irec in ((scored_inv.get("instances") or {}).values()):
            if isinstance(irec, dict) and isinstance(irec.get("models"), list):
                irec["models"] = [
                    m for m in irec["models"]
                    if accounts.norm(str(m.get("id") or "")) not in unscored_unknowns
                ]
        log_rows = dispatch.read_log(dispatch.log_path(base))[0]
        ann = dispatch.read_annotations(base)
        posts = compute_posteriors(log_rows, pol, priors, benchmarks=bm, annotations=ann, now=now_dt)
        candidate = compile_plan(
            pol, mine, priors,
            benchmarks=bm, posteriors=posts, inventory=scored_inv, capabilities=caps, terms=terms,
            now=now_dt, status="pending",
        )

        proposed = copy.deepcopy(current)
        proposed.pop("rolled_back_from", None)
        proposed.pop("rolled_back_at", None)
        proposed["source"] = "recommend"
        proposed["duties"] = candidate["duties"]
        proposed["model_tiers"] = {**(current.get("model_tiers") or {}), **candidate["model_tiers"]}
        proposed["review_floor_audit"] = candidate["review_floor_audit"]
        proposed["candidates_explained"] = candidate["candidates_explained"]

        pol_classes = pol.get("model_classes") or {}

        def _cls_axis_tier(cls_name: str, axis_name: str) -> str | None:
            cfg = pol_classes.get(cls_name) or {}
            mid_lookup = str(cfg.get("model") or cls_name.removeprefix("auto:"))
            return resolve_model_prior(mid_lookup, priors, bm, now=now_dt)["tiers"].get(axis_name)

        def _cls_driver(cls_name: str) -> str | None:
            cfg = pol_classes.get(cls_name) or {}
            if cfg.get("driver"):
                return str(cfg["driver"])
            if cls_name.startswith("auto:"):
                return _infer_driver_from_model(cls_name.removeprefix("auto:"))
            return None

        promoted_classes_levels: dict[str, list[str]] = {}

        # 5a. 執行端路由建議（新模型序位優於現任則建議置頂；同級達標則建議列為同級第一備援；若劣於同供應商現役主力則不搶位）
        for lv_name, cur_items in list((proposed.get("routes_by_level") or {}).items()):
            lv_tasks = [t for t, ts_spec in (pol.get("tasks") or {}).items() if ts_spec.get("level") == lv_name]
            lv_duties = list(dict.fromkeys(dispatch.duty_for(t) for t in lv_tasks if t in dispatch.TASK_DUTY_MAP))
            new_items = copy.deepcopy(cur_items or [])
            changed_lv = False
            for duty in lv_duties:
                if not duty:
                    continue
                axis = DUTY_AXIS.get(duty, "coding")
                duty_tasks = {t for t in lv_tasks if dispatch.duty_for(t) == duty}
                cand_list = (candidate["duties"].get(duty) or {}).get("candidates") or []
                scored_cands = [
                    c for c in cand_list
                    if str(c.get("class") or "").startswith("auto:")
                    and accounts.norm(str(c.get("model") or "")) in scored_unknowns
                    and c.get("tier") in TIER_RANK
                ]
                if not scored_cands:
                    continue

                inc_idx = None
                first_match = None
                best_tier_by_drv: dict[str, str] = {}
                for idx, it in enumerate(new_items):
                    it_tasks = set(it.get("tasks") or [])
                    if not it_tasks or (it_tasks & duty_tasks):
                        if first_match is None:
                            first_match = idx
                        ic = str(it.get("class") or "")
                        if not dispatch.opted_in(pol, mine, ic):
                            continue
                        if inc_idx is None:
                            inc_idx = idx
                        ic_drv = _cls_driver(ic)
                        ic_t = _cls_axis_tier(ic, axis)
                        if ic_drv and ic_t in TIER_RANK and (
                            ic_drv not in best_tier_by_drv or TIER_RANK[ic_t] < TIER_RANK[best_tier_by_drv[ic_drv]]
                        ):
                            best_tier_by_drv[ic_drv] = ic_t
                if inc_idx is None:
                    inc_idx = first_match
                inc_cls = str(new_items[inc_idx].get("class") or "") if inc_idx is not None else ""
                inc_tier = _cls_axis_tier(inc_cls, axis) if inc_cls else None

                for ac in scored_cands:
                    ac_cls = str(ac["class"])
                    ac_tier = str(ac["tier"])
                    ac_drv = str(ac.get("driver") or _cls_driver(ac_cls) or "")
                    same_drv_best = best_tier_by_drv.get(ac_drv)
                    if same_drv_best in TIER_RANK and TIER_RANK[ac_tier] > TIER_RANK[same_drv_best]:
                        continue
                    if any(it.get("class") == ac_cls and (not duty_tasks or not it.get("tasks") or (set(it.get("tasks") or []) & duty_tasks)) for it in new_items):
                        continue
                    opt_fam_ac = opt_in_family_by_model.get(accounts.norm(str(ac.get("model") or "")))
                    opt_note = f"［選配家族：{opt_fam_ac}］" if opt_fam_ac else ""
                    item_new: dict[str, Any] = {
                        "class": ac_cls,
                        "thinking": ac["thinking"],
                        "duty": duty,
                        "note": f"按需榜單建議{opt_note}：{ac['why']}",
                    }
                    if len(lv_duties) > 1:
                        item_new["tasks"] = sorted(duty_tasks)
                    if inc_idx is None or inc_tier not in TIER_RANK or TIER_RANK[ac_tier] < TIER_RANK[inc_tier]:
                        ins_pos = inc_idx if inc_idx is not None else len(new_items)
                        new_items.insert(ins_pos, item_new)
                        if inc_idx is not None:
                            inc_idx += 1
                        changed_lv = True
                        promoted_classes_levels.setdefault(ac_cls, []).append(f"執行路由.{lv_name}（優於現任 {inc_cls or '無'}）")
                        evidence_notes.append({
                            "target": f"routes_by_level.{lv_name}({duty})",
                            "reason": f"{ac_cls}{opt_note}（{ac_tier}）優於現任 {inc_cls or '空缺'}（{inc_tier or '未知'}）",
                        })
                    elif TIER_RANK[ac_tier] == TIER_RANK[inc_tier]:
                        ins_pos = min(len(new_items), (inc_idx or 0) + 1)
                        new_items.insert(ins_pos, item_new)
                        changed_lv = True
                        promoted_classes_levels.setdefault(ac_cls, []).append(f"執行路由.{lv_name}（與現任 {inc_cls} 同級 {ac_tier}，列為備援）")
                        evidence_notes.append({
                            "target": f"routes_by_level.{lv_name}({duty})",
                            "reason": f"{ac_cls}{opt_note}（{ac_tier}）與現任 {inc_cls} 同級，建議納入備援路由",
                        })
            if changed_lv:
                proposed.setdefault("routes_by_level", {})[lv_name] = new_items

        # 5b. 審查端清單建議（已達 reviewer_code <= T3 或 reviewer_arch <= T2 的新模型建議加入跨家審查候選，且不劣於同供應商現任審查主力）
        for lv_name, cand_revs in (candidate.get("reviews_by_level") or {}).items():
            auto_revs = [
                r for r in (cand_revs or [])
                if str(r.get("class") or "").startswith("auto:")
                and accounts.norm(str(r.get("class") or "").removeprefix("auto:")) in scored_unknowns
                and r.get("tier") in TIER_RANK
            ]
            if not auto_revs:
                continue
            cur_revs = copy.deepcopy((proposed.get("reviews_by_level") or {}).get(lv_name) or [])
            best_rev_by_drv: dict[str, str] = {}
            for cur_r in cur_revs:
                c_cls = str(cur_r.get("class") or "")
                if not dispatch.opted_in(pol, mine, c_cls):
                    continue
                c_drv = _cls_driver(c_cls)
                c_t = cur_r.get("tier") or _cls_axis_tier(c_cls, "review")
                if c_drv and c_t in TIER_RANK and (
                    c_drv not in best_rev_by_drv or TIER_RANK[c_t] < TIER_RANK[best_rev_by_drv[c_drv]]
                ):
                    best_rev_by_drv[c_drv] = c_t
            changed_rev = False
            for ra in auto_revs:
                ra_cls = str(ra["class"])
                ra_tier = str(ra["tier"])
                ra_drv = str(ra.get("driver") or _cls_driver(ra_cls) or "")
                same_rev_best = best_rev_by_drv.get(ra_drv)
                if same_rev_best in TIER_RANK and TIER_RANK[ra_tier] > TIER_RANK[same_rev_best]:
                    continue
                if any(x.get("class") == ra_cls for x in cur_revs):
                    continue
                ins_pos = None
                same_tier_after = None
                for idx, cur_r in enumerate(cur_revs):
                    c_cls = str(cur_r.get("class") or "")
                    if not dispatch.opted_in(pol, mine, c_cls):
                        continue
                    c_tier = cur_r.get("tier") or _cls_axis_tier(c_cls, "review")
                    if c_tier not in TIER_RANK or TIER_RANK[ra_tier] < TIER_RANK[c_tier]:
                        ins_pos = idx
                        break
                    if TIER_RANK[ra_tier] == TIER_RANK[c_tier] and same_tier_after is None:
                        same_tier_after = idx + 1
                if ins_pos is None and same_tier_after is not None:
                    ins_pos = same_tier_after
                elif ins_pos is None and not cur_revs:
                    ins_pos = 0
                if ins_pos is not None:
                    cur_revs.insert(ins_pos, copy.deepcopy(ra))
                    changed_rev = True
                    opt_fam_ra = opt_in_family_by_model.get(accounts.norm(ra_cls.removeprefix("auto:")))
                    opt_note_ra = f"［選配家族：{opt_fam_ra}］" if opt_fam_ra else ""
                    promoted_classes_levels.setdefault(ra_cls, []).append(f"審查清單.{lv_name}（{ra_tier}）")
                    evidence_notes.append({
                        "target": f"reviews_by_level.{lv_name}",
                        "reason": f"{ra_cls}{opt_note_ra}（review={ra_tier}）符合跨家審查門檻，建議納入候選",
                    })
            if changed_rev:
                proposed.setdefault("reviews_by_level", {})[lv_name] = cur_revs

        changes = diff_plans(current, proposed)
        for item_a in assessments:
            if not item_a["scored"]:
                continue
            where = promoted_classes_levels.get(item_a["class"])
            opt_tag_a = f"［選配家族：{item_a['opt_in_family']}］" if item_a.get("opt_in_family") else ""
            t_summary = "、".join(f"{ax}={item_a['tiers'][ax]}" for ax in ("coding", "reasoning", "review") if item_a["tiers"].get(ax))
            if where and changes:
                item_a["action"] = "propose_update"
                item_a["recommendation"] = f"{item_a['model']}{opt_tag_a}（{t_summary}）：建議納入 {'；'.join(where[:3])}"
            else:
                item_a["action"] = "no_change_lower_tier"
                item_a["recommendation"] = f"{item_a['model']}{opt_tag_a}（{t_summary}）：未優於現任主力，先不改路由"

        if changes and not dry_run:
            p_file = pending_plan_path(base)
            if p_file.is_file():
                try:
                    prev_pend = json.loads(p_file.read_text(encoding="utf-8-sig"))
                    prev_src = prev_pend.get("source") if isinstance(prev_pend, dict) else None
                    if prev_src != "recommend":
                        bm_res.setdefault("warnings", []).append(
                            f"已覆寫既有待簽核提案 pending-plan.json（原來源：{prev_src or '未知'}）"
                        )
                except (OSError, ValueError):
                    pass
            pending_doc = {
                **proposed,
                "status": "pending",
                "diffs": changes,
                "evidence": evidence_notes,
                "model_assessments": assessments,
                "excluded_legacy_models": excluded_legacy_list,
                "excluded_opt_in_models": excluded_opt_in_list,
                "base_plan_sha256": _file_sha256(compiled_plan_path(base)) or "absent",
            }
            with file_lock.reentrant_file_lock(base / "locks" / "routing-plan.lock"):
                file_lock.atomic_write_text(p_file, json.dumps(pending_doc, ensure_ascii=False, indent=2))
            pending_path_str = str(p_file)

    def _annotate_diff_token(token: str) -> str:
        cls_part = token.rsplit(":", 1)[0] if ":" in token else token
        if cls_part.startswith("auto:"):
            fam = opt_in_family_by_model.get(accounts.norm(cls_part.removeprefix("auto:")))
            if fam:
                return f"{token}［選配家族：{fam}］"
        elif dispatch.opt_in_parent_class(pol, cls_part):
            return f"{token}［選配家族］"
        return token

    diff_lines: list[str] = []
    if excluded_legacy_list:
        leg_brief = "、".join(f"{x['model']}（已有 {'/'.join(x['replaced_by'])}）" for x in excluded_legacy_list)
        diff_lines.append(f"# ［舊型號已排除］{leg_brief}")
    if excluded_opt_in_list:
        opt_brief = "、".join(f"{x['model']}（繼承 {x['opt_in_class']} opt_in，未列於 opt_in_classes）" for x in excluded_opt_in_list)
        diff_lines.append(f"# ［選配家族未啟用］{opt_brief}")
    for d in changes:
        diff_lines.append(f"@@ {d['label']} @@")
        diff_lines.append(f"- 現況：{', '.join(d['before']) or '（空）'}")
        after_annotated = [_annotate_diff_token(str(tok)) for tok in d["after"]]
        diff_lines.append(f"+ 建議：{', '.join(after_annotated) or '（空）'}")

    return {
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "weekly_auto_enabled": is_weekly_benchmark_enabled(mine, base, environ=environ),
        "dry_run": dry_run,
        "benchmark_refresh": bm_res,
        "unknown_models": unknown_models,
        "excluded_legacy_models": excluded_legacy_list,
        "excluded_opt_in_models": excluded_opt_in_list,
        "model_assessments": assessments,
        "has_pending": bool(changes and not dry_run),
        "has_recommendations": bool(changes),
        "diffs": changes,
        "diff_text": "\n".join(diff_lines),
        "evidence": evidence_notes,
        "pending_path": pending_path_str,
        "apply_command": "uv run engine/scripts/routing_compiler.py apply" if (changes and not dry_run) else None,
        "inventory_errors": list(inv.get("errors") or []),
    }


def recommend_text(res: dict[str, Any]) -> str:
    """人類可讀之新模型與按需榜單修改建議輸出（Q27：無評分明寫『尚無評分，先不改路由』，標明舊型號／選配家族，有建議必先經點頭套用）。"""
    bm_info = res.get("benchmark_refresh") or {}
    lines = [
        f"按需榜單與新模型路由建議（每週自動抓榜單：{'已選配開啟' if res.get('weekly_auto_enabled') else '預設關閉'}）：",
    ]
    if bm_info.get("refreshed"):
        tag = "（預覽未落盤）" if bm_info.get("dry_run") else ""
        lines.append(f"  榜單快取：已更新（共 {bm_info.get('models_count', 0)} 筆模型評分）{tag}")
    elif bm_info.get("reason"):
        lines.append(f"  榜單快取：{bm_info['reason']}（目前本機快取 {bm_info.get('models_count', 0)} 筆）")
    for w in bm_info.get("warnings") or []:
        lines.append(f"  提醒：{w}")
    for ie in res.get("inventory_errors") or []:
        lines.append(f"  CLI 探索提示：{ie}")
    for leg in res.get("excluded_legacy_models") or []:
        lines.append(f"  ［舊型號已排除］{leg['note']}")
    for opt_ex in res.get("excluded_opt_in_models") or []:
        lines.append(f"  ［選配家族未啟用］{opt_ex['note']}")

    assessments = res.get("model_assessments") or []
    if not assessments:
        lines.append("  新模型偵測：目前環境沒有路由表以外的新模型，無須變更路由。")
        return "\n".join(lines)

    lines.append("  新模型評估結果：")
    for a in assessments:
        lines.append(f"    - {a['recommendation']}")

    if res.get("diffs"):
        lines.append("\n  建議路由變更（diff）：")
        for dl in (res.get("diff_text") or "").splitlines():
            lines.append(f"    {dl}")
        if res.get("dry_run"):
            lines.append("\n  ［預覽模式 --dry-run］未寫入任何檔案；正式產出待簽核提案請去掉 --dry-run，點頭後再執行 apply。")
        else:
            lines.append(f"\n  以上僅為修改建議（已暫存至待簽核提案 {res.get('pending_path')}，現行路由設定尚未改動）。")
            lines.append(f"  若你同意套用，請執行：{res.get('apply_command')}")
    else:
        lines.append("  結論：目前無須調整現行路由設定（未修改任何路由檔）。")
    return "\n".join(lines)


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

    # 4. import-v3 → plan → apply → rollback（含 P2-N2/P2-N3 回歸）
    root = Path(__file__).resolve().parents[2]
    data = root / "data"
    pol = dispatch.policy(data)
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    t0 = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        v3 = import_v3(data, st, pol, mine, now=t0)
        assert v3["status"] == "accepted" and v3["source"] == "import-v3"
        assert load_compiled_plan(st) is not None
        res0 = plan(data, st, pol, mine, now=t0, rows=[])
        assert res0["has_pending"] is False, f"零 log 不應亂產提案：{res0}"
        mine_pin = {**mine, "pins": {"builder": "claude-opus"}}
        res = plan(data, st, pol, mine_pin, now=t0 + timedelta(seconds=1), rows=[])
        assert res["has_pending"] is True, f"明確 pin 應產待簽核提案：{res}"
        ap_res = apply(st, now=t0 + timedelta(seconds=2))
        assert ap_res["applied"] and ap_res["backup_path"] is not None
        rb_res = rollback(st, now=t0 + timedelta(seconds=3))
        assert rb_res["rolled_back"] and load_compiled_plan(st)["source"] == "import-v3"

        # 5. PR-4 高風險下限硬停與 --override-floor 驗證
        weak_brief = {
            "task": "orders", "level": "high", "level_name": "高",
            "primary": {"class": "gemini-fast", "model": "gemini-4-hydrogen", "thinking": "xhigh"},
            "backup": None, "review": None,
        }
        blocked = evaluate_floor_gate(pol, weak_brief, data=data, now=t0)
        assert blocked.get("floor_blocked") and blocked["primary"] is None
        assert "【等你決定】" in blocked["floor_blocked"]["headline"]
        overridden = evaluate_floor_gate(pol, weak_brief, data=data, override_floor=True, now=t0)
        assert overridden.get("floor_override") and overridden["primary"]["class"] == "gemini-fast"

        # 6. PR-4 動態升級鏈：任意 auto:<slug> 有限步單調收斂至 stop，絕不碰 max/ultra
        esc = dynamic_escalation_chain(pol, mine, "code-small", "auto:local/unknown-coder", "medium")
        assert esc["terminated_with_stop"] is True and esc["steps"][-1]["to"] == "stop"
        for stp in esc["steps"]:
            if isinstance(stp["to"], dict):
                assert stp["to"]["thinking"] not in dispatch.MANUAL_ONLY_THINKING

        # 7. PR-4 每週差異 digest（承接既有每週差異與去噪試用有效斷言）
        st_dig = Path(td) / "dig"
        tr_file = st_dig / "dispatch" / "trials.json"
        tr_file.parent.mkdir(parents=True, exist_ok=True)
        tr_file.write_text(json.dumps({
            "schema_version": 1,
            "models": {
                "gemini-4-argon": {"status": "trial", "baseline": "gemini-pro", "smoke": {}},
                "gemini-new-beta": {"status": "discovered", "smoke": {}},
            },
        }, ensure_ascii=False), encoding="utf-8")
        lp = dispatch.log_path(st_dig)
        for i in range(20):
            dispatch.append(lp, {
                "ts": t0.isoformat(), "class": "gemini-argon", "model": "gemini-4-argon",
                "verdict": "pass" if i < 18 else "fail", "first_pass": i < 18,
                "error_kind": "quota_exhausted" if i < 3 else None,
            })
        for i in range(10):
            dispatch.append(lp, {
                "ts": t0.isoformat(), "class": "gemini-pro", "model": "gemini-4-neon",
                "verdict": "pass" if i < 9 else "fail", "first_pass": i < 9,
            })
        dig = digest(st_dig, data, {"thinking_preference": "max_available"}, days=7, now=t0)
        kinds = {it["kind"] for it in dig["items"]}
        assert {"unverified_models", "trial_promote", "thinking_downgrade_hint"} <= kinds, kinds
        assert dig["recent_quota_hits"] == 3

        # 8. Q27：每週自動抓榜單預設關閉、AIHOT 解析過濾「评测数量还不够」、無評分新模型「尚無評分，先不改路由」、點頭才套用
        st_q27 = Path(td) / "q27"
        assert is_weekly_benchmark_enabled({}, st_q27, environ={}) is False
        sched_skip = refresh_benchmarks_on_demand(st_q27, mine={}, scheduled=True, environ={}, now=t0)
        assert sched_skip["skipped_scheduled"] is True and not benchmarks_path(st_q27).exists()

        sample_md = (
            "# AIHOT 模型榜 · 编程\n"
            "更新：2026-12-09\n"
            "| 排名 | 模型 | 厂商 | 综合评分 | 发布时间 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| 1 | [GPT 6.5 Nova](https://aihot.news/leaderboard/gpt-6-5-nova) | OpenAI | 98.5 | 2026-12 |\n"
            "| 2 | [Model B](https://aihot.news/leaderboard/model-b) | Lab | 85.0 | 2026-11 |\n"
            "| 3 | [Model C](https://aihot.news/leaderboard/model-c) | Lab | 75.0 | 2026-10 |\n"
            "| 4 | [Model D](https://aihot.news/leaderboard/model-d) | Lab | 65.0 | 2026-09 |\n"
            "| 5 | [Model E](https://aihot.news/leaderboard/model-e) | Lab | 55.0 | 2026-08 |\n"
            "| 6 | [Model F](https://aihot.news/leaderboard/model-f) | Lab | 45.0 | 2026-07 |\n"
            "| 7 | [Model G](https://aihot.news/leaderboard/model-g) | Lab | 35.0 | 2026-06 |\n"
            "| - | [BrandNew Unrated](https://aihot.news/leaderboard/brandnew-unrated) | Lab | 91.0 | 2026-12 · 评测数量还不够 |"
        )
        chk_dt, parsed_rows = parse_aihot_leaderboard_md(sample_md)
        assert chk_dt == "2026-12-09"
        parsed_ids = {r["model"] for r in parsed_rows}
        assert "gpt-6-5-nova" in parsed_ids and "brandnew-unrated" not in parsed_ids

        # 8a. 僅有無評分新模型：必須輸出「尚無評分，先不改路由」，且不產生 pending-plan.json、不改 compiled-plan.json
        fake_inv_unrated = {
            "schema_version": 1,
            "scanned_at": t0.isoformat(),
            "has_t3": True,
            "instances": {
                "codex": {
                    "id": "codex", "driver": "codex", "primary_driver": True,
                    "models": [{"id": "brandnew-unrated", "options": [], "filter_status": "keep", "probe_status": "listed"}],
                },
            },
            "errors": [],
        }
        fake_sources = {
            "aihot.news/coding": {"checked": "2026-12-09", "axis": "coding", "entries": parsed_rows},
            "aihot.news/reasoning": {"checked": "2026-12-09", "axis": "reasoning", "entries": parsed_rows},
            "aihot.news/overall": {"checked": "2026-12-09", "axis": "review", "entries": parsed_rows},
        }
        rec_unrated = recommend_routing(
            data, st_q27, pol, mine,
            fetcher=lambda: fake_sources, inventory=fake_inv_unrated, now=t0,
        )
        txt_unrated = recommend_text(rec_unrated)
        assert "brandnew-unrated：尚無評分，先不改路由" in txt_unrated, txt_unrated
        assert rec_unrated["has_pending"] is False and not pending_plan_path(st_q27).exists()
        assert not compiled_plan_path(st_q27).exists()

        # 8b. 有高分新模型（gpt-6.5-nova 對齊 AIHOT slug gpt-6-5-nova 拿 T1）：產出 diff 至 pending，apply 前不改現行計畫
        fake_inv_scored = {
            "schema_version": 1,
            "scanned_at": t0.isoformat(),
            "has_t3": True,
            "instances": {
                "codex": {
                    "id": "codex", "driver": "codex", "primary_driver": True,
                    "models": [
                        {"id": "gpt-6.5-nova", "options": [], "filter_status": "keep", "probe_status": "listed"},
                        {"id": "brandnew-unrated", "options": [], "filter_status": "keep", "probe_status": "listed"},
                    ],
                },
            },
            "errors": [],
        }
        rec_scored = recommend_routing(
            data, st_q27, pol, mine,
            fetcher=lambda: fake_sources, inventory=fake_inv_scored, now=t0,
        )
        txt_scored = recommend_text(rec_scored)
        assert "brandnew-unrated：尚無評分，先不改路由" in txt_scored
        assert rec_scored["has_pending"] is True and len(rec_scored["diffs"]) > 0
        assert not compiled_plan_path(st_q27).exists(), "使用者點頭 apply 前絕不可自動建立或覆寫 compiled-plan.json"
        ap_q27 = apply(st_q27, now=t0 + timedelta(seconds=5))
        assert ap_q27["applied"] is True and compiled_plan_path(st_q27).is_file()
        accepted_q27 = load_compiled_plan(st_q27)
        flat_classes = [
            o.get("class")
            for sec in ("routes_by_level", "reviews_by_level")
            for items in ((accepted_q27 or {}).get(sec) or {}).values()
            for o in (items or [])
        ]
        assert "auto:gpt-6.5-nova" in flat_classes
        assert "auto:brandnew-unrated" not in flat_classes

    print("routing_compiler.py selftest：全部通過")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OmniKit Routing v4 分工編譯器、簽核流、升級鏈與按需榜單建議")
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
    p_dg = sub.add_parser("digest")
    p_dg.add_argument("--days", type=int, default=7)
    p_dg.add_argument("--json", action="store_true")
    p_es = sub.add_parser("escalate")
    p_es.add_argument("--task", required=True, help="任務類型或職務名稱")
    p_es.add_argument("--class", dest="cls", required=True, help="起始類別（可含 auto:<slug>）")
    p_es.add_argument("--thinking", default="high", help="起始思考檔位")
    p_es.add_argument("--json", action="store_true")
    p_rf = sub.add_parser("refresh-benchmarks", help="按需更新本機私有基準快取 benchmarks.json（每週自動排程預設關閉）")
    p_rf.add_argument("--scheduled", action="store_true", help="排程自動觸發模式（預設關閉，未顯式啟用 weekly_benchmark_refresh 即跳過）")
    p_rf.add_argument("--benchmarks-file", help="指定離線外部基準 JSON 檔匯入")
    p_rf.add_argument("--json", action="store_true")
    p_rec = sub.add_parser("recommend", help="按需抓榜單並針對環境新模型產出路由修改建議（點頭 apply 才套用）")
    p_rec.add_argument("--fetch", action="store_true", help="強制線上抓取最新榜單（預設開啟，除非帶 --no-fetch）")
    p_rec.add_argument("--no-fetch", action="store_true", help="只用本機既有快取與先驗表，不連網")
    p_rec.add_argument("--benchmarks-file", help="指定離線外部基準 JSON 檔匯入")
    p_rec.add_argument("--agy-cli", action="store_true", help="一併按需執行 agy models 檢查純 CLI Antigravity 模型")
    p_rec.add_argument("--dry-run", action="store_true", help="僅預覽建議與 diff，不寫入任何檔案")
    p_rec.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    data, state, _name, folder = dispatch.context()
    pol = dispatch.policy(data)
    mine = dispatch.effective_personal(folder, state=state, data=data, pol=pol)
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
        if args.cmd == "digest":
            d = digest(state, data, mine, days=args.days)
            if args.json:
                print(json.dumps(d, ensure_ascii=False, indent=2))
            else:
                print(f"每週差異提醒（近 {d['window_days']} 天撞額度 {d['recent_quota_hits']} 次）：")
                if not d["items"]:
                    print("  目前沒有需要調整的項目。")
                for it in d["items"]:
                    print(f"  - [{it['kind']}] {it['message']}")
            return 0
        if args.cmd == "escalate":
            plan_doc = load_compiled_plan(state)
            inv = accounts.load_inventory(state)
            res = dynamic_escalation_chain(pol, mine, args.task, args.cls, args.thinking, plan_doc=plan_doc, inventory=inv)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"動態升級鏈（職務 {res['duty']}，起點 {res['start']['class']} {res['start']['thinking']}）：")
                for stp in res["steps"]:
                    dst = "stop" if stp["to"] == "stop" else f"{stp['to']['class']}({stp['to']['thinking']})"
                    print(f"  {stp['step']}. -> {dst}：{stp['why']}")
            return 0
        if args.cmd == "refresh-benchmarks":
            res = refresh_benchmarks_on_demand(
                state,
                mine=mine,
                scheduled=bool(args.scheduled),
                benchmarks_file=args.benchmarks_file,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res.get("skipped_scheduled"):
                print(res["reason"])
            elif res.get("refreshed"):
                print(f"已更新本機私有基準快取：{res['benchmarks_path']}（共 {res['models_count']} 筆模型）")
                for w in res.get("warnings") or []:
                    print(f"  提醒：{w}")
            else:
                print(f"榜單快取未更新：{res.get('reason')}")
                return 1
            return 0
        if args.cmd == "recommend":
            do_fetch = (not bool(args.no_fetch)) or bool(args.fetch)
            res = recommend_routing(
                data,
                state,
                pol,
                mine,
                fetch=do_fetch,
                benchmarks_file=args.benchmarks_file,
                include_agy_cli=bool(args.agy_cli),
                dry_run=bool(args.dry_run),
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(recommend_text(res))
            return 0
    except (ValueError, FileNotFoundError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
