# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""帳號名冊、規約、模型淘汰過濾與探測計畫（帳號池第一階段，docs/proposals/2026-11-23-account-pool.md）。

四個來源，都只讀：
- T3 的 settings.json（providerInstances）：這台有哪些實例、哪個 driver、有沒有啟用。不讀 token，也不讀環境變數的值。
- 個人層 profile 的 dispatch.md：實例的用途（classes、usage_scope）、本人與否（owner）、知情同意（tos_ack）、
  模型排除（exclude_models、include_models）。
- 共用層 data/rules/provider-terms.md：每種「driver＋登入方式」能不能自動派工、自動挑帳號，附一手原文。
- T3 每天下載的模型單價表 usage-model-rates.json（LiteLLM 的價格資料）：successor_model、deprecation_date。

能力矩陣（探測結果）存在 ~/.omnikit/dispatch/capabilities.json，可刪重建，不進 git。

模型淘汰過濾（資料驅動，不寫死模型名）：
1. 單價表任何一筆同名模型寫了 successor_model 或 deprecation_date → 「已淘汰」。
2. 已淘汰的模型，只在同一個實例還有沒被淘汰的模型可用時才過濾；整個帳號只剩舊模型時照用，並標原因。
3. profile 的 exclude_models 一律排除；include_models 一律保留（覆寫 1、2）。

用法：
  uv run engine/scripts/accounts.py scan [--json]                      帳號名冊：每個實例的用途、規約、能不能自動派、原因
  uv run engine/scripts/accounts.py models [--catalog <檔>] [--json]   每個實例的模型與過濾結果
  uv run engine/scripts/accounts.py probe-plan --catalog <檔> [--instance <id>] [--json]
        探測計畫：catalog 是 T3 orchestrator_capabilities 的回應（存成檔）；列出每個實例要測哪些模型、開到哪一檔
  uv run engine/scripts/accounts.py probe-record --file <檔>           把探測結果寫進能力矩陣
  uv run engine/scripts/accounts.py check                              規約表欄位與查證日期
  uv run engine/scripts/accounts.py --selftest
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cachescan
import dispatch  # 同一個資料夾：讀 Markdown 裡的 yaml 區塊、政策、profile
import file_lock
from fsretry import retry

THINKING = dispatch.THINKING
PERMS = ("allowed", "needs_ack", "forbidden")
VERDICTS = ("ok", "caution", "avoid", "unknown")
SCOPES = ("auto_dispatch", "fallback_only", "manual_only")
PRIMARY_DRIVERS = ("antigravity", "claudeAgent", "codex")
DEFAULT_CLASSES_BY_DRIVER = {
    "claudeAgent": ("claude-opus", "claude-sonnet"),
    "antigravity": ("gemini-pro", "gemini-fast", "gemini-carbon", "gemini-orchestrator", "antigravity-opus"),
    "codex": ("codex-sol", "codex-astra63", "codex-astra", "codex-terra", "codex-luna"),
}
THINKING_OPTION_IDS = ("thought_level", "effort", "reasoningEffort", "reasoning_effort", "variant")
PROBE_STATUSES = ("listed", "verified", "denied", "transient_error", "stale")
DENIED_REPROBE_DAYS = 30
TERMS_STALE_DAYS = 90
LEVEL_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")
AGY_CLI_LEVEL_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)
_SENSITIVE_NAME_TOKENS = ("credential", "token", "secret", "oauth", "auth", "cookie", "key")


# ---------- 來源 ----------

def t3_home():
    base = os.environ.get("T3CODE_HOME")
    return (Path(base) / "userdata") if base else Path.home() / ".t3" / "userdata"


def t3_default_selection(home=None):
    """讀取 T3 settings.json 的 defaultModelSelection（回傳含 explicit_id/provider/model 的字典，未設定回 None）。"""
    path = Path(home or t3_home()) / "settings.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    sel = doc.get("defaultModelSelection")
    if not isinstance(sel, dict):
        return None
    explicit = ""
    for key in ("instanceId", "providerInstanceId"):
        val = sel.get(key)
        if isinstance(val, str) and val.strip():
            explicit = val.strip()
            break
    provider = sel.get("provider").strip() if isinstance(sel.get("provider"), str) else ""
    model = sel.get("model").strip() if isinstance(sel.get("model"), str) else ""
    if not (explicit or provider or model):
        return None
    return {"explicit_id": explicit, "provider": provider, "model": model}


def t3_default_instance_id(home=None):
    """讀取 T3 settings.json 的 defaultModelSelection 目標實例 ID；讀不到或未設定回 None。"""
    sel = t3_default_selection(home=home)
    if not sel:
        return None
    return sel["explicit_id"] or sel["provider"] or None


def t3_instances(home=None):
    """T3 settings.json 的 providerInstances。讀不到或頂層非物件回 None（這台沒有 T3）。"""
    path = Path(home or t3_home()) / "settings.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    raw = doc.get("providerInstances")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return None
    out = {}
    for iid, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {}
        cfg = spec.get("config") if isinstance(spec.get("config"), dict) else {}
        cfg_auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
        cfg_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        spec_env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
        raw_auth = cfg.get("authMethod")
        if not isinstance(raw_auth, str) or not raw_auth.strip():
            raw_auth = cfg_auth.get("authMethod")
        auth = raw_auth.strip() if isinstance(raw_auth, str) and raw_auth.strip() else None
        env_keys = set(cfg_env.keys()) | set(spec_env.keys())  # 只看有沒有這個名字，不讀值
        drv = spec.get("driver") if isinstance(spec.get("driver"), str) else None
        if not auth and drv == "claudeAgent" and {"ANTHROPIC_API_KEY"} & env_keys:
            auth = "api-key"
        if not auth and drv == "codex" and {"OPENAI_API_KEY", "CODEX_API_KEY"} & env_keys:
            auth = "api-key"
        disp = spec.get("displayName")
        label = disp if isinstance(disp, str) and disp else iid
        enabled = spec.get("enabled") if isinstance(spec.get("enabled"), bool) else True
        out[iid] = {"driver": drv, "label": label,
                    "enabled": enabled, "auth_mode": auth,
                    "home_path": cfg.get("homePath") if isinstance(cfg.get("homePath"), str) else None}
    return out


def _iter_entries(path):
    """列舉目錄項目；目錄不存在回 ([], False)，權限不足或非目錄照拋 OSError 供上層 fail-closed。"""
    try:
        with os.scandir(path) as it:
            return [(Path(e.path), e.name, e.is_dir(follow_symlinks=True)) for e in it], True
    except FileNotFoundError:
        return [], False


def _deskcat_prefix(iid):
    """對齊 DeskCat profileSlugForAccount 前綴規則：非 [A-Za-z0-9._-] 換 _、小寫、去頭尾點後截 48 字元。"""
    mapped = re.sub(r"[^A-Za-z0-9._-]", "_", iid.strip()).lower()
    return mapped.strip(".")[:48] or "acct"


def unregistered_profiles():
    """比對獨立設定目錄與 T3 名冊。只看目錄名稱，絕不由舊快取推論登入、額度或授權。"""
    import account_pool
    import homes

    home = t3_home()
    found = {}
    try:
        try:
            (home / "settings.json").stat()
        except FileNotFoundError:
            registered = {}
            has_settings = False
        else:
            has_settings = True
            registered = t3_instances(home)
            if registered is None:
                return None

        prov_root = home / "providers" / "antigravity"
        prov_entries, has_prov = _iter_entries(prov_root)
        try:
            has_env_id = stat.S_ISREG((home / "environment-id").stat().st_mode)
        except FileNotFoundError:
            has_env_id = False

        # 對齊 homes.t3_instances：T3 已初始化時內建預設實例 antigravity，不應誤報為未登記目錄。
        known_registered = set(registered)
        if has_settings or has_prov or has_env_id:
            known_registered.add(homes.T3_DEFAULT_ANTIGRAVITY)

        # 快取檔名只協助還原實例名稱（不讀內容、不單獨產出未登記項目），不限 antigravity_ 前綴。
        names = set(known_registered)
        cache_entries, _ = _iter_entries(home.parent / "caches")
        for path, name, is_dir in cache_entries:
            if not is_dir and name.endswith(".json"):
                stem = path.stem
                if stem and re.fullmatch(r"[A-Za-z0-9_.-]+", stem):
                    names.add(stem)

        if not os.environ.get("T3CODE_HOME"):
            desk_root = account_pool.deskcat_config_dir() / "agy-profiles"
            desk_entries, _ = _iter_entries(desk_root)
            # DeskCat 會把前綴轉成小寫，但雜湊使用原始大小寫；已登記與未登記候選分開比對，避免快取掩蓋未登記目錄。
            reg_by_suffix = {}
            for iid in known_registered:
                reg_by_suffix.setdefault(hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10], []).append(iid)
            cand_by_suffix = {}
            for iid in names - known_registered:
                cand_by_suffix.setdefault(hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10], []).append(iid)
            for _, name, is_dir in desk_entries:
                if not is_dir:
                    continue
                prefix, sep, suffix = name.rpartition("-")
                if not sep or not prefix or not re.fullmatch(r"[0-9a-f]{10}", suffix):
                    continue
                p_low = prefix.lower()
                if any(p_low == _deskcat_prefix(iid) for iid in reg_by_suffix.get(suffix, ())):
                    continue
                matched = next(
                    (iid for iid in sorted(cand_by_suffix.get(suffix, ())) if p_low == _deskcat_prefix(iid)),
                    None,
                )
                if matched is not None:
                    names.add(matched)
                    sources = found.setdefault(matched, [])
                    if "DeskCat" not in sources:
                        sources.append("DeskCat")
                    continue
                if (re.fullmatch(r"[A-Za-z0-9_.-]+", prefix)
                        and hashlib.sha256(("ag:" + prefix).encode()).hexdigest()[:10] == suffix):
                    if prefix not in known_registered:
                        names.add(prefix)
                        sources = found.setdefault(prefix, [])
                        if "DeskCat" not in sources:
                            sources.append("DeskCat")
                    continue
                # 僅存小寫、截短或前綴不吻合時，無法確定還原原始實例名，仍一律列為未識別目錄。
                sources = found.setdefault(f"未識別目錄-{suffix}", [])
                if "DeskCat" not in sources:
                    sources.append("DeskCat")

        # 對齊 homes.t3_antigravity_profiles：直接掃描 providers/antigravity/<sha256> 實體目錄，不綁死 usage-home。
        by_hash = {hashlib.sha256(iid.encode()).hexdigest(): iid for iid in names}
        reg_hashes = {hashlib.sha256(iid.encode()).hexdigest() for iid in known_registered}
        for _, name, is_dir in prov_entries:
            if not is_dir or not re.fullmatch(r"[0-9a-fA-F]{64}", name):
                continue
            key = name.lower()
            if key in reg_hashes:
                continue
            iid = by_hash.get(key, f"未識別目錄-{key[:12]}")
            if iid not in known_registered:
                sources = found.setdefault(iid, [])
                if "T3" not in sources:
                    sources.insert(0, "T3")
    except OSError:
        return None
    return dict(sorted(found.items()))


def terms_path(data):
    return Path(data) / "rules" / "provider-terms.md"


def load_terms(data):
    p = terms_path(data)
    return dispatch.block(p) if p.is_file() else {"terms": {}, "default_auth": {}}


def rates_index(home=None):
    """單價表 → {模型名: [(來源鍵, successor, deprecation_date)]}；只留有 successor 或下架日的。"""
    path = Path(home or t3_home()) / "usage-model-rates.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        doc = parsed.get("document") if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    idx = {}
    for key, v in doc.items():
        if not isinstance(v, dict):
            continue
        raw_succ = v.get("successor_model")
        succ = (raw_succ.rsplit("/", 1)[-1] or None) if isinstance(raw_succ, str) else None
        raw_dep = v.get("deprecation_date")
        dep = raw_dep if isinstance(raw_dep, str) and raw_dep.strip() else None
        if not (succ or dep):
            continue
        name = key.rsplit("/", 1)[-1].lower()
        idx.setdefault(name, []).append((key, succ, dep))
    return idx


def matrix_path(state):
    return Path(state) / "dispatch" / "capabilities.json"


def load_matrix(state):
    try:
        parsed = json.loads(retry(matrix_path(state).read_bytes).decode("utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def inventory_path(state):
    return Path(state) / "dispatch" / "inventory.json"


def load_inventory(state):
    try:
        parsed = json.loads(retry(inventory_path(state).read_bytes).decode("utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def save_inventory(state, doc):
    base = Path(state)
    with file_lock.reentrant_file_lock(base / "locks" / "inventory.lock"):
        file_lock.atomic_write_text(inventory_path(base), json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return doc


def models_fingerprint(model_ids):
    """對實例可見模型集合算穩定指紋（供 denied 狀態在方案升級改變模型清單時解除）。"""
    cleaned = sorted({str(m).strip().lower() for m in (model_ids or []) if str(m).strip()})
    if not cleaned:
        return ""
    return hashlib.sha256("\n".join(cleaned).encode("utf-8")).hexdigest()[:16]


def _normalize_model_entry(raw_m, driver=None):
    """將白名單投影後的模型條目正規化為發現層統一格式（含思考檔位與 serviceTier 自動偵測）。"""
    mid = str(raw_m.get("id") or "").strip()
    opts = list(raw_m.get("options") or [])
    opt_id, top_lv, vals, default_lv = None, None, [], None
    inject_options = {}
    for o in opts:
        oid = o.get("id")
        if oid in THINKING_OPTION_IDS and opt_id is None:
            ovals = [v for v in (o.get("values") or []) if isinstance(v, str)]
            known_vals = [v for v in ovals if v in THINKING]
            if ovals:
                opt_id = oid
                vals = ovals
                if known_vals:
                    top_lv = max(known_vals, key=THINKING.index)
                dval = o.get("default") or o.get("currentValue")
                if isinstance(dval, str) and dval in ovals:
                    default_lv = dval
        elif oid == "serviceTier":
            st_vals = [v for v in (o.get("values") or []) if isinstance(v, str)]
            if "default" in st_vals:
                inject_options["serviceTier"] = "default"
    entry = {
        "id": mid,
        "label": raw_m.get("label") or mid,
        "thinking_option": opt_id,
        "thinking_values": vals,
        "default_thinking": default_lv,
        "max_thinking": top_lv,
        "options": opts,
    }
    if inject_options:
        entry["inject_options"] = inject_options
    return entry


def _claude_local_catalog_ids(cdir: Path) -> list[str]:
    """離線讀取 Claude Code 本機非憑證模型目錄快取 <CLAUDE_CONFIG_DIR>/cache/model-catalog/*-cc.json（Q27 實證）。
    讀不到或格式不符時回空串列，由呼叫端退回政策預設非選配清單。"""
    cat_dir = Path(cdir) / "cache" / "model-catalog"
    try:
        files = [
            p for p in sorted(cat_dir.glob("*-cc.json"))
            if p.is_file() and not any(tok in p.name.lower() for tok in _SENSITIVE_NAME_TOKENS)
        ]
    except OSError:
        return []
    if not files:
        return []
    try:
        newest = max(files, key=lambda p: p.stat().st_mtime)
        doc = json.loads(newest.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    catalog = doc.get("catalog") if isinstance(doc, dict) else None
    cfg = catalog.get("config") if isinstance(catalog, dict) else None
    models = cfg.get("models") if isinstance(cfg, dict) and isinstance(cfg.get("models"), list) else []
    out: list[str] = []
    for m in models:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip():
            mid = m["id"].strip()
            if mid not in out:
                out.append(mid)
    return out


def parse_agy_models_output(raw_text: str) -> list[dict]:
    """解析 `agy models` 標準輸出（Q27 一手實證格式：`<model-or-model-level>\\t<Label>`）為正規化模型清單。"""
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for line in str(raw_text or "").splitlines():
        s = line.strip()
        if not s or s.lower().startswith(("fetching available models", "available models", "usage:", "flags:")):
            continue
        parts = re.split(r"\t+|\s{2,}", s, maxsplit=1)
        raw_id = parts[0].strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*-[A-Za-z0-9._-]+", raw_id):
            continue
        raw_label = parts[1].strip() if len(parts) > 1 and parts[1].strip() else raw_id
        m_lv = AGY_CLI_LEVEL_SUFFIX.search(raw_id)
        if m_lv:
            lv = m_lv.group(1).lower()
            base_id = raw_id[: m_lv.start()]
            clean_label = re.sub(r"\s*\([^)]*\)\s*$", "", raw_label).strip() or base_id
        else:
            lv = None
            base_id = raw_id
            clean_label = raw_label
        if base_id not in grouped:
            grouped[base_id] = {"id": base_id, "label": clean_label, "levels": []}
            order.append(base_id)
        if lv and lv in THINKING and lv not in grouped[base_id]["levels"]:
            grouped[base_id]["levels"].append(lv)
    out: list[dict] = []
    for bid in order:
        rec = grouped[bid]
        lvs = sorted(rec["levels"], key=lambda x: THINKING.index(x))
        opts = []
        if lvs:
            non_manual = [x for x in lvs if x not in dispatch.MANUAL_ONLY_THINKING]
            dflt = "high" if "high" in lvs else (non_manual[-1] if non_manual else lvs[-1])
            opts.append({"id": "thought_level", "values": lvs, "default": dflt})
        out.append({"id": bid, "label": rec["label"], "options": opts})
    return out


def probe_agy_cli_models(*, which_fn=None, runner=None, timeout: int = 15, environ=None) -> tuple[list[dict], str | None]:
    """按需執行 `agy models` 取得純 CLI Antigravity 可用模型清單（需連網，僅在使用者下指令要求時呼叫，開場不呼叫）。"""
    import shutil
    import subprocess

    if runner is not None:
        try:
            raw = runner()
        except Exception as exc:  # noqa: BLE001
            return [], f"agy models 執行失敗：{exc}"
        parsed = parse_agy_models_output(raw)
        return (parsed, None) if parsed else ([], "agy models 未回傳可解析的模型清單")

    env = dict(os.environ if environ is None else environ)
    wf = which_fn or (lambda cmd: shutil.which(cmd, path=env.get("PATH")))
    exe = wf("agy")
    if not exe:
        return [], "找不到 agy CLI（未安裝或不在 PATH）"
    run_env = {**env, "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "BROWSER": ""}
    try:
        r = subprocess.run(
            [exe, "models"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, env=run_env, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"agy models 無法取得清單（離線或逾時：{exc}）"
    if r.returncode != 0:
        err_line = " ".join(((r.stderr or "") or (r.stdout or "")).split())[:160]
        return [], f"agy models 回傳非 0（exit {r.returncode}）：{err_line or '未知錯誤'}"
    parsed = parse_agy_models_output((r.stdout or "") + "\n" + (r.stderr or ""))
    if not parsed:
        return [], "agy models 輸出為空或格式無法解析"
    return parsed, None


def cached_model_ids(iid, *, home=None, environ=None):
    """只讀 T3 模型白名單。空集合表示未取得清單，不能據此擴大授權。"""
    import homes

    home_p = Path(home) if home is not None else Path.home()
    # 維持 environ=None 透傳，保留 homes.t3_base_dir 對非真實家目錄的沙盒防穿透保護。
    t3_base = homes.t3_base_dir(home_p, environ)
    vis_norm: set[str] = set()
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(iid or "")):
        cache_file = t3_base / "caches" / f"{iid}.json"
        if cache_file.is_file():
            try:
                proj = cachescan.project_t3_cache_models(cache_file)
                vis_norm = {norm(m.get("id")) for m in ((proj or {}).get("models") or []) if m.get("id")}
            except (OSError, UnicodeDecodeError, cachescan.CacheFormatError):
                vis_norm = set()
    return vis_norm


def infer_t3_instance_classes(iid, driver, pol=None, *, home=None, environ=None, opt_in=()) -> list[str]:
    """依 T3 實例本機模型快取（白名單投影，不讀 auth）推導可用模型類別；無快取或無交集時退回 driver 預設類別（Q20）。"""
    defaults = list(DEFAULT_CLASSES_BY_DRIVER.get(driver, ()))
    if driver not in DEFAULT_CLASSES_BY_DRIVER:
        return []
    vis_norm = cached_model_ids(iid, home=home, environ=environ)
    if not vis_norm or not isinstance(pol, dict):
        return defaults
    mc = pol.get("model_classes") or {}
    opt_set = set(opt_in or ())
    matched = []
    for cname, cfg in mc.items():
        if not isinstance(cfg, dict) or cfg.get("driver") != driver:
            continue
        if dispatch.probe_only(pol, driver, cfg.get("model")) or (cfg.get("opt_in") and cname not in opt_set):
            continue
        m = cfg.get("model")
        if isinstance(m, str) and norm(m) in vis_norm:
            matched.append(cname)
    return matched or defaults


def _opt_in_models(pol, mine):
    """回傳屬於選配類別（opt_in: true）且個人層未顯式宣告（亦無可自動派實例有效宣告）的模型集合（自動發現須排除）。"""
    declared = set(dispatch.validated_opt_in_classes(pol, (mine or {}).get("opt_in_classes")))
    insts = ((mine or {}).get("instances") if isinstance((mine or {}).get("instances"), dict) else {}) or {}
    for spec in insts.values():
        if isinstance(spec, dict) and dispatch.is_auto_eligible_scope(spec.get("usage_scope")):
            declared.update(dispatch.validated_instance_classes(pol, spec.get("classes"), driver=spec.get("driver")))
    out = set()
    for cname, cfg in ((pol or {}).get("model_classes") or {}).items():
        if isinstance(cfg, dict) and cfg.get("opt_in") and cname not in declared:
            m = cfg.get("model")
            if isinstance(m, str) and m.strip():
                out.add(norm(m))
    return out


def is_unopted_opt_in_model(pol, mine, model_id: str) -> tuple[bool, str | None]:
    """判斷模型是否屬於政策 opt_in 家族（含同家族後繼如 claude-fable-6）且個人層尚未宣告啟用。"""
    parent = dispatch.opt_in_parent_class(pol, model_id)
    if not parent:
        return False, None
    if dispatch.opted_in(pol, mine, parent) or dispatch.opted_in(pol, mine, f"auto:{norm(model_id)}"):
        return False, parent
    return True, parent


def discover_env_models(home=None, state=None, data=None, *, t3=None, mine=None, pol=None, rates=None,
                        environ=None, now=None, include_agy_cli=False, agy_runner=None):
    """零耗額四來源環境發現（Routing v4 PR-1）：
    1. t3_cache：經 cachescan.project_t3_cache_models 白名單讀 ~/.t3/caches/<實例>.json（絕不讀 auth/token）；
       非三大 driver（如 opencode）同步辨識列出但標 manual_only。格式損毀時保留上一份有效 inventory.json 並記 errors。
    2. codex_local：無 T3 時經 cachescan.project_codex_models_cache 讀 ~/.codex/models_cache.json（含額外 CODEX_HOME）。
    3. claude_local：無 T3 時讀 ~/.claude（及額外 CLAUDE_CONFIG_DIR）推導非 opt_in Claude 模型與 effort 梯。
    4. passive_verified：合併 dispatch.verified_pairs(state) 與 capabilities.json 已通過格作為零耗額已驗證訊號。
    """
    import homes

    home_p = Path(home) if home else homes.HOME
    env = os.environ if environ is None else environ
    t3_base = homes.t3_base_dir(home_p, env)
    t3_raw = t3_instances(t3_base / "userdata") if t3 is None else t3
    prev_inv = load_inventory(state) if state is not None else {}
    prev_insts = prev_inv.get("instances") if isinstance(prev_inv.get("instances"), dict) else {}
    matrix = load_matrix(state) if state is not None else {}
    passive = dispatch.verified_pairs(state) if state is not None else set()
    if pol is None and data is not None:
        try:
            pol = dispatch.policy(data)
        except (OSError, ValueError):
            pol = None
    if rates is None:
        rates = rates_index(t3_base / "userdata")
    opt_in_hidden = _opt_in_models(pol, mine)
    ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")

    instances_out = {}
    errors = []

    if t3_raw is not None:
        cache_dir = t3_base / "caches"
        for iid, spec in t3_raw.items():
            if not isinstance(spec, dict) or not spec.get("enabled", True):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(iid or "")):
                continue
            drv = spec.get("driver") or "unknown"
            cache_file = cache_dir / f"{iid}.json"
            source = "t3_cache"
            proj = None
            if cache_file.is_file():
                try:
                    proj = cachescan.project_t3_cache_models(cache_file)
                except (OSError, UnicodeDecodeError, cachescan.CacheFormatError) as e:
                    errors.append(f"{iid}: T3 快取格式異常（{e}），已保留上一份有效掃描結果")
                    if iid in prev_insts and isinstance(prev_insts[iid], dict):
                        kept = dict(prev_insts[iid])
                        kept["stale_fallback"] = True
                        instances_out[iid] = kept
                        continue
            raw_models = (proj or {}).get("models") or []
            norm_models = [_normalize_model_entry(m, driver=drv) for m in raw_models]
            mids = [m["id"] for m in norm_models]
            for m in norm_models:
                cap_info = ((matrix.get(iid) or {}).get("models") or {}).get(m["id"])
                if (iid, m["id"]) in passive or (isinstance(cap_info, dict) and cap_info.get("ok") is True):
                    m["probe_status"] = "verified"
                elif isinstance(cap_info, dict) and cap_info.get("status") in PROBE_STATUSES:
                    m["probe_status"] = cap_info["status"]
                    if cap_info.get("deny_reason"):
                        m["deny_reason"] = cap_info["deny_reason"]
                else:
                    m["probe_status"] = "listed"
            usable_mids = [m["id"] for m in norm_models if m.get("probe_status") != "denied"]
            drv_roles = role_models(pol, drv) if pol is not None and drv in PRIMARY_DRIVERS else None
            for m in norm_models:
                st, why = model_status(m["id"], usable_mids, mine, rates, drv_roles, driver=drv)
                unopt, opt_parent = is_unopted_opt_in_model(pol, mine, m["id"])
                if st == "keep" and (norm(m["id"]) in opt_in_hidden or unopt):
                    st = "filtered"
                    why = f"選配家族（繼承 {opt_parent} opt_in），個人層未宣告" if (unopt and opt_parent) else "選配類別（opt_in），個人層未宣告"
                m["filter_status"] = st
                if why:
                    m["filter_why"] = why
            is_primary = drv in PRIMARY_DRIVERS
            instances_out[iid] = {
                "id": iid,
                "driver": drv,
                "label": spec.get("label") or iid,
                "source": source if proj is not None else "t3_settings_only",
                "checked_at": (proj or {}).get("checkedAt") or ts,
                "primary_driver": is_primary,
                "default_usage_scope": "auto_dispatch" if is_primary else "manual_only",
                "tos_status": "managed" if is_primary else "unverified_external",
                "models_fingerprint": models_fingerprint(mids),
                "models": norm_models,
            }
    else:
        found_homes = homes.discover(home_p, env)
        codex_dirs = ([home_p / ".codex"] if (home_p / ".codex").is_dir() else []) + homes.extra("codex", home_p, env, found_homes)
        for idx, cdir in enumerate(codex_dirs):
            iid = "codex" if idx == 0 else f"codex_{cdir.name.lstrip('.')}"
            mc = cdir / "models_cache.json"
            proj = None
            if mc.is_file():
                try:
                    proj = cachescan.project_codex_models_cache(mc)
                except (OSError, UnicodeDecodeError, cachescan.CacheFormatError) as e:
                    errors.append(f"{iid}: Codex 快取格式異常（{e}），已保留上一份有效掃描結果")
                    if iid in prev_insts and isinstance(prev_insts[iid], dict):
                        kept = dict(prev_insts[iid])
                        kept["stale_fallback"] = True
                        instances_out[iid] = kept
                        continue
            norm_models = [_normalize_model_entry(m, driver="codex") for m in ((proj or {}).get("models") or [])]
            mids = [m["id"] for m in norm_models]
            for m in norm_models:
                cap_info = ((matrix.get(iid) or {}).get("models") or {}).get(m["id"])
                if (iid, m["id"]) in passive or (isinstance(cap_info, dict) and cap_info.get("ok") is True):
                    m["probe_status"] = "verified"
                elif isinstance(cap_info, dict) and cap_info.get("status") in PROBE_STATUSES:
                    m["probe_status"] = cap_info["status"]
                    if cap_info.get("deny_reason"):
                        m["deny_reason"] = cap_info["deny_reason"]
                else:
                    m["probe_status"] = "listed"
            usable_mids = [m["id"] for m in norm_models if m.get("probe_status") != "denied"]
            drv_roles = role_models(pol, "codex") if pol is not None else None
            for m in norm_models:
                st, why = model_status(m["id"], usable_mids, mine, rates, drv_roles, driver="codex")
                unopt, opt_parent = is_unopted_opt_in_model(pol, mine, m["id"])
                if st == "keep" and (norm(m["id"]) in opt_in_hidden or unopt):
                    st = "filtered"
                    why = f"選配家族（繼承 {opt_parent} opt_in），個人層未宣告" if (unopt and opt_parent) else "選配類別（opt_in），個人層未宣告"
                m["filter_status"] = st
                if why:
                    m["filter_why"] = why
            instances_out[iid] = {
                "id": iid,
                "driver": "codex",
                "label": cdir.name,
                "source": "codex_local",
                "checked_at": (proj or {}).get("checkedAt") or ts,
                "primary_driver": True,
                "default_usage_scope": "auto_dispatch",
                "tos_status": "managed",
                "models_fingerprint": models_fingerprint(mids),
                "models": norm_models,
            }
        claude_dirs = ([home_p / ".claude"] if (home_p / ".claude").is_dir() else []) + homes.extra("claude-code", home_p, env, found_homes)
        for idx, cdir in enumerate(claude_dirs):
            iid = "claudeAgent" if idx == 0 else f"claude_{cdir.name.lstrip('.')}"
            cat_ids = _claude_local_catalog_ids(cdir)
            norm_models = []
            drv_roles = role_models(pol, "claudeAgent") if pol is not None else None
            if cat_ids:
                default_by_model = {
                    norm(cfg.get("model") or ""): (cfg.get("default_thinking") or "medium")
                    for cfg in ((pol or {}).get("model_classes") or {}).values()
                    if isinstance(cfg, dict) and cfg.get("driver") == "claudeAgent"
                }
                for mid in cat_ids:
                    opts = [{"id": "effort", "values": ["low", "medium", "high", "xhigh", "max"],
                             "default": default_by_model.get(norm(mid), "high")}]
                    nm = _normalize_model_entry({"id": mid, "label": mid, "options": opts}, driver="claudeAgent")
                    st, why = model_status(mid, cat_ids, mine, rates, drv_roles, driver="claudeAgent")
                    unopt, opt_parent = is_unopted_opt_in_model(pol, mine, mid)
                    if st == "keep" and (norm(mid) in opt_in_hidden or unopt):
                        st = "filtered"
                        why = f"選配家族（繼承 {opt_parent} opt_in），個人層未宣告" if (unopt and opt_parent) else "選配類別（opt_in），個人層未宣告"
                    nm["filter_status"] = st
                    if why:
                        nm["filter_why"] = why
                    nm["probe_status"] = "verified" if (iid, mid) in passive else "listed"
                    norm_models.append(nm)
                src_label = "claude_local_catalog"
            else:
                for cfg in ((pol or {}).get("model_classes") or {}).values():
                    if not isinstance(cfg, dict) or cfg.get("driver") != "claudeAgent":
                        continue
                    if cfg.get("opt_in") and norm(cfg.get("model") or "") in opt_in_hidden:
                        continue
                    mid = cfg.get("model")
                    if not mid:
                        continue
                    opts = [{"id": "effort", "values": ["low", "medium", "high", "xhigh", "max"],
                             "default": cfg.get("default_thinking") or "medium"}]
                    nm = _normalize_model_entry({"id": mid, "label": mid, "options": opts}, driver="claudeAgent")
                    nm["filter_status"] = "keep"
                    nm["probe_status"] = "verified" if (iid, mid) in passive else "listed"
                    norm_models.append(nm)
                src_label = "claude_local"
            mids = [m["id"] for m in norm_models]
            instances_out[iid] = {
                "id": iid,
                "driver": "claudeAgent",
                "label": cdir.name,
                "source": src_label,
                "checked_at": ts,
                "primary_driver": True,
                "default_usage_scope": "auto_dispatch",
                "tos_status": "managed",
                "models_fingerprint": models_fingerprint(mids),
                "models": norm_models,
            }
        if include_agy_cli:
            agy_raw, agy_err = probe_agy_cli_models(runner=agy_runner, environ=env)
            if agy_err:
                errors.append(f"antigravity_cli: {agy_err}")
            elif agy_raw:
                norm_models = [_normalize_model_entry(m, driver="antigravity") for m in agy_raw]
                mids = [m["id"] for m in norm_models]
                drv_roles = role_models(pol, "antigravity") if pol is not None else None
                for m in norm_models:
                    st, why = model_status(m["id"], mids, mine, rates, drv_roles, driver="antigravity")
                    unopt, opt_parent = is_unopted_opt_in_model(pol, mine, m["id"])
                    if st == "keep" and (norm(m["id"]) in opt_in_hidden or unopt):
                        st = "filtered"
                        why = f"選配家族（繼承 {opt_parent} opt_in），個人層未宣告" if (unopt and opt_parent) else "選配類別（opt_in），個人層未宣告"
                    m["filter_status"] = st
                    if why:
                        m["filter_why"] = why
                    m["probe_status"] = "verified" if ("antigravity", m["id"]) in passive else "listed"
                instances_out["antigravity"] = {
                    "id": "antigravity",
                    "driver": "antigravity",
                    "label": "agy-cli",
                    "source": "agy_cli",
                    "checked_at": ts,
                    "primary_driver": True,
                    "default_usage_scope": "manual_only",
                    "tos_status": "managed",
                    "models_fingerprint": models_fingerprint(mids),
                    "models": norm_models,
                }

    return {
        "schema_version": 1,
        "scanned_at": ts,
        "has_t3": t3_raw is not None,
        "instances": instances_out,
        "errors": errors,
    }


# ---------- 名冊與規約 ----------

def terms_row(terms, driver, auth):
    if auth is not None and not isinstance(auth, str):
        auth = None
    auth = auth or (terms.get("default_auth") or {}).get(driver)
    if not isinstance(auth, str):
        auth = None
    drv_terms = (terms.get("terms") or {}).get(driver)
    row = drv_terms.get(auth) if isinstance(drv_terms, dict) and auth is not None else None
    if not row:
        return auth, {"verdict": "unknown", "auto_dispatch": "needs_ack", "auto_select": "needs_ack",
                      "quote": "規約表沒有這種登入方式，當成要知情同意"}
    return auth, row


def access_end(row):
    """profile 實例的 access_ends（訂閱或方案到期的時刻）→ 有時區的 datetime；沒寫或寫錯回 None。
    沒寫時區的照這台的本地時區解讀。"""
    v = (row or {}).get("access_ends")
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        dt = datetime(v.year, v.month, v.day)
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.strip())
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def _expand_dir(raw: str, home: Path | None = None) -> Path:
    s = raw.strip()
    base = Path(home) if home is not None else Path.home()
    if s == "~" or s.startswith(("~/", "~\\")):
        return base / s[2:] if len(s) > 1 else base
    return Path(os.path.expandvars(s))


def _canonical_dir(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _is_default_claude_dir(path: Path, home: Path | None = None) -> bool:
    base = Path(home) if home is not None else Path.home()
    return os.path.normcase(str(_canonical_dir(path))) == os.path.normcase(str(_canonical_dir(base / ".claude")))


def _claude_dir_problem(iid, cdir, in_t3, home_path_checked, hpath, *, home: Path | None = None) -> str | None:
    """驗證 Claude 實例設定目錄：拒用非字串／空白 config_dir、不存在目錄，以及副實例指向主目錄 ~/.claude。
    保留純 CLI（in_t3 is None）副實例使用獨立存在目錄（如 ~/.claude-alt）的合法能力。"""
    if cdir is not None:
        if not (isinstance(cdir, str) and cdir.strip()):
            return f"Claude config_dir 格式無效（須為非空路徑字串）：{cdir!r}"
        exp_c = _expand_dir(cdir, home)
        if not exp_c.is_dir():
            return f"Claude 設定目錄不存在：{cdir}"
        if iid != "claudeAgent" and _is_default_claude_dir(exp_c, home):
            return f"Claude 副實例 config_dir 不可指向主目錄 ~/.claude：{cdir}"
        return None
    if iid != "claudeAgent":
        if in_t3 is None:
            return "沒有 T3 設定檔且未設定有效 config_dir，拒用 Claude 副實例以免誤綁 ~/.claude"
        if in_t3 is True and home_path_checked:
            if not (isinstance(hpath, str) and hpath.strip()):
                return "T3 裡的 Claude 副實例未設定 homePath 或 config_dir，拒用以免誤綁 ~/.claude"
            exp_h = _expand_dir(hpath, home)
            if not exp_h.is_dir():
                return f"T3 Claude 副實例 homePath 目錄不存在：{hpath}"
            if _is_default_claude_dir(exp_h, home):
                return f"T3 Claude 副實例 homePath 不可指向主目錄 ~/.claude：{hpath}"
    return None


_DEFAULT_POL_CACHE: dict | None = None


def _default_policy() -> dict:
    global _DEFAULT_POL_CACHE
    if _DEFAULT_POL_CACHE is None:
        data_dir = Path(__file__).resolve().parents[2] / "data"
        try:
            _DEFAULT_POL_CACHE = dispatch.policy(data_dir)
        except (OSError, ValueError):
            _DEFAULT_POL_CACHE = {}
    return _DEFAULT_POL_CACHE


def _effective_pol_or_default(pol, data=None, state=None) -> dict:
    if isinstance(pol, dict) and isinstance(pol.get("model_classes"), dict) and pol["model_classes"]:
        return pol
    if data is not None:
        try:
            base_pol = dispatch.policy(data)
            return dispatch.effective_policy(base_pol, state) if state is not None else base_pol
        except (OSError, ValueError):
            pass
    return _default_policy()


def registry(t3, mine, terms, now=None, pol=None):
    """T3 實例＋profile 登記 → 名冊。兩邊對不上的也列出來，附問題。"""
    eff_pol = _effective_pol_or_default(pol)
    reg = ((mine or {}).get("instances") or {}) if isinstance((mine or {}).get("instances"), dict) else {}
    ids = list(t3 or {}) + [i for i in reg if i not in (t3 or {})]
    rows = []
    for iid in ids:
        live = (t3 or {}).get(iid)
        spec = reg.get(iid) if isinstance(reg.get(iid), dict) else {}
        driver = (live or {}).get("driver") or spec.get("driver")
        if driver not in ("antigravity", "claudeAgent", "codex"):
            continue  # T3 其他 driver（cursor、grok 等）OmniKit 目前不派
        auth, term = terms_row(terms, driver, spec.get("auth_mode") or (live or {}).get("auth_mode"))
        has_cls_key = "classes" in spec and spec.get("classes") is not None
        raw_cls = spec.get("classes") if has_cls_key else None
        safe_cls = dispatch.validated_instance_classes(eff_pol, raw_cls, driver=driver) if has_cls_key else []
        invalid_nonempty_cls = bool(
            has_cls_key
            and not safe_cls
            and (not isinstance(raw_cls, (list, tuple)) or len(raw_cls) > 0)
        )
        raw_ack = spec.get("tos_ack")
        safe_ack = raw_ack.strip() if isinstance(raw_ack, str) and raw_ack.strip() else None
        if invalid_nonempty_cls:
            scope = "manual_only"
        elif "usage_scope" in spec and spec["usage_scope"] is not None:
            scope = spec["usage_scope"]
        else:
            scope = "auto_dispatch" if safe_cls else "manual_only"
        if not dispatch.is_auto_eligible_scope(scope):
            safe_cls = []
        live_has_hp = isinstance(live, dict) and "home_path" in live
        hpath = live.get("home_path") if live_has_hp and isinstance(live.get("home_path"), str) else None
        r = {"id": iid, "driver": driver, "label": (live or {}).get("label") or spec.get("account") or iid,
             "account": spec.get("account"), "config_dir": spec.get("config_dir"),
             "home_path": hpath, "home_path_checked": live_has_hp,
             "enabled": (live or {}).get("enabled", True) if live else None,
             "in_t3": (live is not None) if t3 is not None else None, "registered": iid in reg, "auth_mode": auth, "owner": spec.get("owner"),
             "usage_scope": scope, "classes": safe_cls, "tos_ack": safe_ack,
             "access_ends": spec.get("access_ends"), "terms": term, "problems": []}
        if invalid_nonempty_cls:
            r["problems"].append(f"classes 含無效或未知的模型類別，已降為 manual_only：{raw_cls!r}")
        end_dt = access_end(spec)
        if spec.get("access_ends") is not None and end_dt is None:
            r["problems"].append(f"access_ends 要是 ISO 8601 時刻（例如 2026-11-28T00:00:00+08:00）：{spec.get('access_ends')}")
        elif end_dt is not None and end_dt <= (now or datetime.now(UTC)):
            r["problems"].append(f"訂閱已到期（access_ends {end_dt.isoformat()}）：請從個人 dispatch.md 移除或更新")
        if t3 is not None and live is None:
            r["problems"].append("T3 裡沒有這個實例（登記了但沒接上，或改名了）")
        # T3 裡有、但 profile 沒寫進 dispatch.md 的實例預設為 manual_only（registered=False），
        # 不當作問題：純手動備用帳號在 T3 登入即可用，不必為了消警告手改 dispatch.md。
        if live is not None and not live.get("enabled", True):
            r["problems"].append("T3 裡停用")
        if driver == "claudeAgent":
            c_prob = _claude_dir_problem(iid, spec.get("config_dir"), r["in_t3"], live_has_hp, hpath)
            if c_prob:
                r["problems"].append(c_prob)
        if scope not in SCOPES:
            r["problems"].append(f"usage_scope 要是 {list(SCOPES)} 之一：{scope}")
        if driver == "antigravity" and iid in reg and spec.get("owner") != "self":
            # P1-C3（2026-12-01 盲審定案）：Antigravity 一定要逐帳號登記本人持有，缺填或不是本人都拒用
            r["problems"].append(f"Antigravity 實例沒有登記 owner: self（目前 {spec.get('owner')!r}）；補登記本人持有前一律拒用")
        r["auto"] = can_auto(r, "auto_dispatch", now=now)
        rows.append(r)
    return rows


def can_auto(row, what="auto_dispatch", now=None):
    """這個實例能不能讓 agent 自動用：回 (True/False, 原因)。what：auto_dispatch 或 auto_select。
    profile 寫了 access_ends、而且已經過了或格式不合法，或 usage_scope 不在合法列舉內，一律 fail-closed 拒用。"""
    if row["usage_scope"] == "manual_only":
        return False, "只給手動（manual_only）"
    if not isinstance(row["usage_scope"], str) or row["usage_scope"] not in SCOPES:
        return False, f"usage_scope 不合法（{row['usage_scope']!r}）；須為 {list(SCOPES)} 之一"
    raw_end = row.get("access_ends")
    end = access_end(row)
    if raw_end is not None and str(raw_end).strip() != "" and end is None:
        return False, f"access_ends 格式不合法（{raw_end!r}），無法確認到期時間，拒用"
    if end is not None and end <= (now or datetime.now(UTC)):
        return False, f"訂閱已到期（access_ends {end.isoformat()}）"
    if row["enabled"] is False:
        return False, "T3 裡停用"
    if row["registered"] and row["owner"] not in (None, "self"):
        return False, f"帳號不是本人的（owner: {row['owner']}）；三家條款都禁止把帳號給別人用"
    if row["driver"] == "antigravity" and row.get("owner") != "self":
        # P1-C3：Antigravity 不接受「沒寫就當本人」；缺填 owner 一樣拒用，避免把別人的帳號排進派工
        return False, f"Antigravity 實例沒有登記 owner: self（目前 {row.get('owner')!r}）；本人持有確認前拒用"
    if row["driver"] == "claudeAgent":
        if row["id"] != "claudeAgent" and row["in_t3"] is False:
            return False, "T3 裡沒有這個實例"
        c_prob = _claude_dir_problem(
            row["id"], row.get("config_dir"), row["in_t3"], bool(row.get("home_path_checked")), row.get("home_path")
        )
        if c_prob:
            return False, c_prob
    elif row["in_t3"] is False:
        return False, "T3 裡沒有這個實例"
    perm = row["terms"].get(what, "needs_ack")
    if perm == "forbidden":
        return False, f"規約不允許（{row['driver']} {row['auth_mode']}：{what} forbidden）"
    raw_ack = row.get("tos_ack")
    ack_ok = isinstance(raw_ack, str) and bool(raw_ack.strip())
    if perm == "needs_ack" and not ack_ok:
        return False, f"規約要知情同意，profile 沒填 tos_ack（{row['driver']} {row['auth_mode']}，verdict {row['terms'].get('verdict')}）"
    note = f"；已知情同意（{raw_ack.strip()}）" if perm == "needs_ack" else ""
    return True, f"{row['usage_scope']}，規約 {row['terms'].get('verdict')}{note}"


def by_id(rows):
    return {r["id"]: r for r in rows}


# ---------- 模型淘汰過濾 ----------

def norm(model):
    return LEVEL_SUFFIX.sub("", (model or "").lower())


_DATE_TAIL_RE = re.compile(r"-(?:\d{8}|(?:19|20)\d{2}-\d{2}-\d{2})$")
_LINE_THEN_VER_RE = re.compile(r"^([a-z]+-[a-z][a-z0-9]*)-(\d+(?:[.-]\d+)*)$")
_VER_THEN_LINE_RE = re.compile(r"^([a-z]+)-(\d+(?:[.-]\d+)*)-([a-z][a-z0-9-]*)$")
_PREFIX_ONLY_VER_RE = re.compile(r"^([a-z]+)-(\d+(?:[.-]\d+)*)$")


def _pad_ver(ver_str: str, width: int = 4) -> tuple[int, ...]:
    nums = [int(p) for p in re.split(r"[.-]", ver_str) if p.isdigit()]
    return tuple((nums + [0] * width)[:width])


def parse_model_series_version(model_id: str) -> tuple[str, tuple[int, ...]] | None:
    """解析模型代號之 `(系列鍵, 對齊版本元組)`（如 claude-opus-5 -> ('claude-opus', (5,0,0,0))，
    gpt-6.2-astra / gpt-6-2-astra -> ('gpt-astra', (6,2,0,0))，無尾綴 gpt-6.2 / gpt-6.10 -> ('gpt', (6,2/10,0,0))）；
    非標準版本結構（如 gpt-oss-120b）回 None。"""
    m = _DATE_TAIL_RE.sub("", norm(model_id))
    if not m:
        return None
    m1 = _LINE_THEN_VER_RE.match(m)
    if m1:
        return m1.group(1), _pad_ver(m1.group(2))
    m2 = _VER_THEN_LINE_RE.match(m)
    if m2:
        return f"{m2.group(1)}-{m2.group(3)}", _pad_ver(m2.group(2))
    m3 = _PREFIX_ONLY_VER_RE.match(m)
    if m3:
        return m3.group(1), _pad_ver(m3.group(2))
    return None


def superseded_by_newer_version(model_id: str, reference_models) -> list[str]:
    """在無 T3 單價表（純 CLI）時，檢查 reference_models 內是否已有同系列且版本號嚴格更高的模型。"""
    parsed = parse_model_series_version(model_id)
    if not parsed:
        return []
    series, ver = parsed
    cur_norm = norm(model_id)
    newer: set[str] = set()
    for ref in reference_models or ():
        rn = norm(ref)
        if not rn or rn == cur_norm:
            continue
        rp = parse_model_series_version(rn)
        if rp and rp[0] == series and rp[1] > ver:
            newer.add(rn)
    return sorted(newer)


FIRST_PARTY = ("", "gemini", "vertex_ai", "anthropic", "openai")  # 原廠自己的條目；其他是轉售平台（Azure、Copilot 等）
# 同帳號、同額度桶內明確的「同家族上下位」能力關係（規則 2）：
# 2026-11-23 的同桶實測為 Opus 5.5 與 Sonnet 5.5。現役政策優先 5.6，舊帳號按可用型號比對。
# 且共用政策裡 antigravity 沒有任何角色使用 Sonnet；同帳號同桶已有 Opus 時，Sonnet 被壓過而過濾。
# Claude Code 原生實例（claudeAgent）有 claude-sonnet 角色（中級／Sonnet 試行），不受此條過濾。
SAME_BUCKET_SUPERIOR = {
    "antigravity": {
        "claude-sonnet-5-5": (("claude-opus-5-6", "claude-opus-5-5"), "Claude and GPT models"),
    },
}


def _is_first_party_host(host, model):
    m = norm(model)
    if not host:
        return True
    if m.startswith("claude-"):
        return host == "anthropic"
    if m.startswith("gemini-"):
        return host in ("gemini", "vertex_ai")
    if m.startswith(("gpt-", "o1", "o3", "o4")):
        return host == "openai"
    return host in FIRST_PARTY


def lineage(model, rates, today=None):
    """單價表裡這個模型的後繼與下架日：(立即生效後繼集合, 全部後繼集合, 原廠已過的下架日或 None, 說明字串)。
    轉售／雲端託管平台常替現役主力模型排一年後的 endpoint 輪替日，甚至出現互指（例如 azure_ai 寫 Opus 5.5 於 2027-09 後繼 Fable 5.2，
    vertex_ai 又寫 Fable 5.2 於 2027-11 後繼 Opus 5.5）：凡是掛著未來下架日（> today）的條目，對「仍在分工裡服役的模型」只當提醒、不過濾；
    對「已不在分工裡的模型」仍可依全部後繼過濾。原廠條目的下架日已過才算真的下架。"""
    today_d = today or date.today()
    active_succ, all_succ, past, notes = set(), set(), None, []
    m = norm(model)
    for key, s, dep in (rates or {}).get(m, []):
        host = key.rsplit("/", 1)[0] if "/" in key else ""
        dep_future = False
        if dep:
            try:
                dep_d = date.fromisoformat(str(dep)[:10])
                if dep_d > today_d:
                    dep_future = True
                elif _is_first_party_host(host, m):
                    past = str(dep)[:10]
            except ValueError:
                pass
        if s and norm(s) != m:
            ns = norm(s)
            all_succ.add(ns)
            # 排除互為後繼（A -> B 且 B -> A）以及尚未到期的遠期輪替排程，避免誤殺現役分工模型
            reverse_targets = {norm(rs) for _, rs, _ in (rates or {}).get(ns, []) if rs}
            if m not in reverse_targets and not dep_future:
                active_succ.add(ns)
            notes.append(f"{key} 寫後繼 {s}" + (f"（排程 {str(dep)[:10]}）" if dep_future else ""))
    return active_succ, all_succ, past, "；".join(notes[:2])


def model_status(model, available, mine, rates, role_models=None, driver=None):
    """一個實例上的一個模型：('keep'|'filtered', 原因)。
    available：同一個實例能用的模型（不知道給 None，當成都有）；role_models：分派政策用到的模型（不知道給 None）。
    過濾條件（資料驅動）：profile 排除；原廠下架日已過；同帳號同額度桶已有更強的同家族模型且這個供應商沒有角色使用；
    無遠期排程的單向後繼已是你分工裡的模型且帳號就有；沒有任何角色使用而且已有後繼（帳號沒別的模型可用時照用）。其他有後繼的只回提醒、不過濾。"""
    inc = {norm(m) for m in (mine or {}).get("include_models") or []}
    exc = {norm(m) for m in (mine or {}).get("exclude_models") or []}
    m = norm(model)
    active_succ, all_succ, past, notes = lineage(model, rates)
    if m in inc:
        return "keep", "profile include_models 保留"
    if m in exc:
        return "filtered", "profile exclude_models 排除" + (f"；{notes}" if notes else "")
    if past:
        return "filtered", f"原廠下架日 {past} 已過"
    roles = {norm(x) for x in role_models} if role_models is not None else None
    have = {norm(a) for a in available} if available is not None else None
    # 規則 2：同帳號同額度桶內被更強模型完全壓過，而且這個供應商沒有角色使用它
    sup = (SAME_BUCKET_SUPERIOR.get(driver) or {}).get(m)
    if sup and (roles is None or m not in roles):
        candidates, bucket_name = sup
        better = next((c for c in candidates if c not in (exc - inc) and (have is None or c in have)), None)
        if better:
            return "filtered", f"同帳號同額度桶（{bucket_name}）已有更強的 {better}，且這個供應商沒有角色使用"
    if not all_succ:
        if roles is not None and m not in roles:
            ref_pool = roles | ((have - exc) if have is not None else set())
            newer_vers = superseded_by_newer_version(m, ref_pool)
            if newer_vers:
                alive_ver = None if have is None else [
                    a for a in have if a != m and a not in exc and not superseded_by_newer_version(a, ref_pool)
                ]
                if alive_ver is None or alive_ver:
                    return "filtered", f"同系列已有更新版 {'、'.join(newer_vers)}，舊型號自動跳過"
        return "keep", ""
    if roles is not None:
        took = sorted(s for s in active_succ & roles if have is None or s in have)
        if took:
            return "filtered", f"被 {'、'.join(took)} 取代（已是你分工裡的模型{'，這個帳號就有' if have is not None else ''}）；{notes}"
        if m not in roles:
            alive = None if have is None else [a for a in have if a != m and a not in exc and not lineage(a, rates)[1]]
            if alive is None or alive:
                return "filtered", f"沒有角色使用，而且已有後繼；{notes}"
            return "keep", f"已有後繼，但這個帳號沒有別的模型可用，照用；{notes}"
    return "keep", f"提醒：{notes}（要不要換由你決定）"


def role_models(pol, driver=None):
    return {c["model"] for c in ((pol or {}).get("model_classes") or {}).values()
            if driver is None or c.get("driver") == driver}


def instance_models(state, catalog=None):
    """每個實例能用的模型：先看這次給的 catalog（orchestrator_capabilities），再看能力矩陣。"""
    out = {}
    for p in (catalog or {}).get("providers") or []:
        if p.get("models"):
            out[p["providerInstanceId"]] = [m["id"] for m in p["models"]]
    for iid, rec in load_matrix(state).items():
        out.setdefault(iid, list((rec.get("models") or {}).keys()))
    return out


# ---------- 探測 ----------

def top_level(options):
    """模型選項裡思考程度的最高檔（支援 thought_level、effort、reasoningEffort、reasoning_effort、variant）。"""
    for o in options or []:
        if o.get("id") in THINKING_OPTION_IDS:
            vals = [v for v in o.get("values") or [] if v in THINKING]
            if vals:
                return o["id"], max(vals, key=THINKING.index)
    return None, None


def _parse_iso_dt(val):
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip())
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _inventory_to_catalog(inv):
    """將 discover_env_models 結果轉為 probe_plan 可消費之 catalog 形狀。"""
    providers = []
    for iid, rec in (inv.get("instances") or {}).items():
        drv = rec.get("driver")
        providers.append({
            "providerInstanceId": iid,
            "driverKind": drv,
            "displayName": rec.get("label") or iid,
            "canRunChildTask": drv in PRIMARY_DRIVERS,
            "models_fingerprint": rec.get("models_fingerprint") or "",
            "models": [
                {
                    "id": m["id"],
                    "label": m.get("label"),
                    "options": m.get("options") or [],
                    "inject_options": m.get("inject_options") or {},
                }
                for m in (rec.get("models") or [])
            ],
        })
    return {"providers": providers}


def probe_plan(catalog, rows, mine, rates, only=None, roles=None, pol=None, *,
               state=None, auto_only=False, reprobe=False, now=None, home=None, data=None, environ=None):
    """每個實例要測的模型與程度；支援 antigravity、claudeAgent 與 codex 三大 driver。

    - 傳入 catalog 且 state=None、auto_only=False：保持向下相容。
    - catalog=None：零耗額呼叫 discover_env_models 自動探索本機快取，且自動套用 auto_only=True（僅排 owner: self 合規自動派實例，
      同供應商嚴格序列 concurrency=1）與 capabilities.json 差量狀態機。
    """
    if catalog is None:
        inv = discover_env_models(home=home, state=state, data=data, mine=mine, pol=pol, rates=rates,
                                  environ=environ, now=now)
        if state is not None and inv.get("instances"):
            save_inventory(state, inv)
        catalog = _inventory_to_catalog(inv)
        auto_only = True
    known = by_id(rows)
    matrix = load_matrix(state) if state is not None else {}
    passive = dispatch.verified_pairs(state) if state is not None else set()
    opt_in_hidden = _opt_in_models(pol, mine)
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)

    plan = []
    for p in (catalog or {}).get("providers") or []:
        iid = p.get("providerInstanceId")
        if only and iid not in only:
            continue
        drv = p.get("driverKind")
        if drv not in PRIMARY_DRIVERS or not p.get("canRunChildTask"):
            continue
        reg_row = known.get(iid)
        if auto_only and (
            not reg_row or reg_row.get("owner") != "self" or not can_auto(reg_row, "auto_dispatch")[0]
        ):
            continue
        drv_roles = role_models(pol, drv) if pol is not None else roles
        models = p.get("models") or []
        avail = [m["id"] for m in models]
        cur_fp = p.get("models_fingerprint") or models_fingerprint(avail)
        inst_cap = (matrix.get(iid) or {}).get("models") or {}
        steps, skipped, reprobe_cands = [], [], []
        for m in models:
            mid = m["id"]
            if pol and dispatch.probe_only(pol, drv, mid):
                skipped.append({"model": mid, "why": "僅限 roster 流程，以 brief --probe 指定實例與類別"})
                continue
            st, why = model_status(mid, avail, mine, rates, drv_roles, driver=drv)
            if st == "filtered":
                skipped.append({"model": mid, "why": why})
                continue
            unopt_p, opt_p = is_unopted_opt_in_model(pol, mine, mid)
            if norm(mid) in opt_in_hidden or unopt_p:
                why_opt = f"選配家族（繼承 {opt_p} opt_in），個人層未宣告" if (unopt_p and opt_p) else "選配類別（opt_in），個人層未宣告"
                skipped.append({"model": mid, "why": why_opt})
                continue
            if state is not None:
                cinfo = inst_cap.get(mid) if isinstance(inst_cap.get(mid), dict) else {}
                if (iid, mid) in passive or cinfo.get("ok") is True or cinfo.get("status") == "verified":
                    skipped.append({"model": mid, "why": "已驗證可用（跳過重複探測）"})
                    continue
                if not reprobe and cinfo.get("status") == "denied":
                    old_fp = cinfo.get("models_fingerprint") or ""
                    checked_dt = _parse_iso_dt(cinfo.get("checked_at"))
                    fp_changed = bool(cur_fp and old_fp and cur_fp != old_fp)
                    age_days = (now_dt - checked_dt).days if checked_dt else 0
                    if not fp_changed:
                        reason = cinfo.get("deny_reason") or cinfo.get("note") or "先前探測權限拒絕"
                        if not old_fp and cur_fp:
                            reprobe_cands.append({
                                "model": mid,
                                "why": f"先前拒絕紀錄缺少模型清單指紋（{reason}），若方案已變更可帶 --reprobe 重測",
                            })
                        elif checked_dt and age_days >= DENIED_REPROBE_DAYS:
                            reprobe_cands.append({
                                "model": mid,
                                "why": f"已拒絕超過 {age_days} 天（{reason}），若方案已升級可帶 --reprobe 重測",
                            })
                        skipped.append({"model": mid, "why": f"已拒絕（{reason}）"})
                        continue
            opt, lv = top_level(m.get("options"))
            step = {"model": mid, "option": opt, "level": lv, "label": m.get("label")}
            if cur_fp:
                step["models_fingerprint"] = cur_fp
            if m.get("inject_options"):
                step["inject_options"] = dict(m["inject_options"])
            elif drv == "codex":
                for o in m.get("options") or []:
                    if o.get("id") == "serviceTier" and "default" in (o.get("values") or []):
                        step["inject_options"] = {"serviceTier": "default"}
                        break
            if drv == "codex" and "serviceTier" in step.get("inject_options", {}):
                tier = dispatch.codex_service_tier(mine, iid)
                supported = next((o.get("values") for o in m.get("options") or []
                                  if o.get("id") == "serviceTier"), None) or []
                step["inject_options"]["serviceTier"] = tier if tier in supported else "default"
            steps.append(step)
        entry = {
            "instance": iid,
            "driver": drv,
            "label": p.get("displayName"),
            "registered": iid in known and known[iid]["registered"],
            "concurrency": 1,
            "models_fingerprint": cur_fp,
            "steps": steps,
            "skipped": skipped,
            "note": "catalog 沒列模型：用 orchestrator_capabilities 的 search 帶這個實例 id 再抓一次" if not models else "",
        }
        if reprobe_cands:
            entry["reprobe_candidates"] = reprobe_cands
        plan.append(entry)
    return plan


PROBE_PROMPT = ("探測：只回一行「OK <模型> <你目前讀到的 OmniKit 規則版本>」，不要做別的事。")


def probe_steps_text(plan):
    lines = ["探測步驟（T3 MCP；同供應商嚴格序列 1 條 1 條跑，絕不並發；一個實例一條對話）：",
             "  1. t3_thread_launch 開對話（providerInstanceId＝實例、第一個模型、程度照下表；Codex 有 serviceTier 照本次計畫，跨期限重算），送：" + PROBE_PROMPT,
             "  2. 其餘模型：t3_thread_configure 換模型與程度 → t3_thread_send（mode queue）同一句 → t3_thread_wait",
             "  3. 記每個模型：能不能用、回覆的規則版本、耗時（失敗附 error_text，建議保留該實例之 models_fingerprint；未填時 probe-record 會自動從本機環境快照補齊）；寫成 JSON 交給 probe-record",
             "  4. t3_thread_organize 帶 action settle 結案，回讀確認 settled: true"]
    for p in plan:
        lines.append(f"\n{p['instance']}（{p['label']}）{'' if p['registered'] else '【profile 沒登記】'}")
        if p["note"]:
            lines.append(f"  {p['note']}")
        for s in p["steps"]:
            extra = f" + {s['inject_options']}" if s.get("inject_options") else ""
            lines.append(f"  - {s['model']}：{s['option'] or '沒有程度選項'} {s['level'] or ''}{extra}".rstrip())
        for s in p["skipped"]:
            lines.append(f"  - 跳過 {s['model']}：{s['why']}")
        for rc in p.get("reprobe_candidates") or []:
            lines.append(f"  - 可重測（未自動排入）{rc['model']}：{rc['why']}")
    return "\n".join(lines)


_DENY_PATTERNS = (
    "requires usage credits",
    "model_forbidden",
    "model is not supported",
    "model not supported",
    "does not have access",
    "permission denied",
    "plan does not include",
    "unavailable for your account",
)
_DENY_KINDS = frozenset({"model_forbidden"})
_TRANSIENT_KINDS = frozenset({
    "rate_limit",
    "quota_exhausted",
    "timeout_15min",
    "auth_expired",
    "validation_required",
    "tos_banned",
    "hard_forbidden",
})


def _classify_probe_status(r):
    """依探測結果分類狀態機：verified / denied / transient_error。
    額度窗滿（quota_exhausted）、驗證鎖（validation_required）、登入過期（auth_expired）歸 transient_error，
    避免暫時或帳號層異常把單一模型誤標 30 天 denied。"""
    if r.get("status") in PROBE_STATUSES:
        return r["status"], r.get("deny_reason") or r.get("note") or ""
    if r.get("ok") is True:
        return "verified", ""
    err_kind = r.get("error_kind") or ""
    err_text = str(r.get("error_text") or r.get("note") or "")
    if not err_kind and err_text:
        import account_pool
        cls = account_pool.classify_error(err_text, status_code=r.get("status_code"), model=r.get("model"))
        err_kind = (cls or {}).get("kind") or ""
    low = err_text.lower()
    if err_kind in _DENY_KINDS:
        return "denied", err_kind or err_text[:120]
    if err_kind in _TRANSIENT_KINDS:
        return "transient_error", err_kind or err_text[:120]
    if "user location" in low and "not supported" in low:
        return "transient_error", "hard_forbidden"
    if any(p in low for p in _DENY_PATTERNS):
        return "denied", err_kind or err_text[:120]
    if any(w in low for w in ("429", "timeout", "temporar", "rate limit", "overloaded")):
        return "transient_error", err_kind or err_text[:120]
    return "denied" if ("403" in low or "forbidden" in low) else "transient_error", err_kind or err_text[:120]


def record(state, results, now=None, *, inventory=None, home=None, environ=None):
    """results：[{instance, model, ok, level?, rules_version?, seconds?, note?, error_text?, error_kind?, status?, models_fingerprint?}]。
    同實例同模型以新的為準；並依狀態機寫入 verified／denied／transient_error。
    若某筆未提供 models_fingerprint，依序從 inventory 參數、state/dispatch/inventory.json 或顯式 home 自動補齊。"""
    for r in results:
        if not isinstance(r, dict) or not r.get("instance") or not r.get("model") or "ok" not in r:
            raise ValueError(f"每一筆要有 instance、model、ok：{r}")
    base = Path(state)
    ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    inv_insts = (inventory or {}).get("instances") if isinstance(inventory, dict) else None
    if inv_insts is None:
        loaded_inv = load_inventory(base)
        inv_insts = loaded_inv.get("instances") if isinstance(loaded_inv, dict) else {}
    if not inv_insts and home is not None:
        auto_inv = discover_env_models(home=home, state=base, environ=environ, now=now)
        inv_insts = auto_inv.get("instances") or {}
    with file_lock.reentrant_file_lock(base / "locks" / "capabilities.lock"):
        m = load_matrix(base)
        for r in results:
            inst = m.get(r["instance"])
            if not isinstance(inst, dict):
                inst = {"models": {}}
                m[r["instance"]] = inst
            if not isinstance(inst.get("models"), dict):
                inst["models"] = {}
            inst["checked_at"] = ts
            status, reason = _classify_probe_status(r)
            rec_entry = (
                {k: r[k] for k in ("ok", "level", "rules_version", "seconds", "note", "models_fingerprint") if k in r}
                | {"status": status, "checked_at": ts}
            )
            if not rec_entry.get("models_fingerprint"):
                auto_fp = ((inv_insts or {}).get(r["instance"]) or {}).get("models_fingerprint")
                if auto_fp:
                    rec_entry["models_fingerprint"] = auto_fp
            if status == "denied" and reason:
                rec_entry["deny_reason"] = reason
            inst["models"][r["model"]] = rec_entry
        file_lock.atomic_write_text(matrix_path(base), json.dumps(m, ensure_ascii=False, indent=2))
    return m


def unverified_probe_hint(state, data, home=None, mine=None, *, now=None, environ=None, t3=None):
    """零耗額唯讀檢查：找出合規自動派實例上尚未驗證的新模型格，回傳 (單行提示或 None, 快取錯誤列表)。
    絕不自動發起任何探測請求。"""
    import homes

    home_p = Path(home) if home else homes.HOME
    env = os.environ if environ is None else environ
    t3_base = homes.t3_base_dir(home_p, env)
    t3_raw = t3_instances(t3_base / "userdata") if t3 is None else t3
    terms = load_terms(data)
    pol = dispatch.effective_policy(dispatch.policy(data), state)
    rates = rates_index(t3_base / "userdata")
    inv = discover_env_models(home=home_p, state=state, data=data, t3=t3_raw, mine=mine, pol=pol, rates=rates,
                              environ=env, now=now)
    rows = registry(t3_raw, mine, terms, now=now, pol=pol)
    plan = probe_plan(_inventory_to_catalog(inv), rows, mine, rates, pol=pol, state=state, auto_only=True, now=now)
    pending_cells = sum(len(p["steps"]) for p in plan)
    reprobe_cnt = sum(len(p.get("reprobe_candidates") or []) for p in plan)
    parts = []
    if pending_cells > 0:
        parts.append(f"發現 {pending_cells} 個未驗證模型格")
    if reprobe_cnt > 0:
        parts.append(f"{reprobe_cnt} 個已拒絕模型滿 {DENIED_REPROBE_DAYS} 天可重測")
    hint = None
    if parts:
        hint = f"{'、'.join(parts)}；請執行 uv run engine/scripts/accounts.py probe-plan 檢視並驗證（絕不背景自動探測）"
    return hint, list(inv.get("errors") or [])


# ---------- 給 dispatch.py show 用 ----------

def _driver_for_native_model(pol, model):
    m = norm(model)
    if m.startswith("claude-"):
        return "claudeAgent"
    if m.startswith(("gpt-", "o1", "o3", "o4")):
        return "codex"
    if m.startswith("gemini-"):
        return "antigravity"
    for spec in ((pol or {}).get("model_classes") or {}).values():
        if isinstance(spec, dict) and norm(spec.get("model") or "") == m and spec.get("driver"):
            return spec["driver"]
    return None


def annotate(pol, mine, data, state, t3=None, rates=None, pool_doc=None, *, home=None):
    """回傳 (名冊, 判斷函式, 模型過濾函式)。判斷函式 (實例, 模型) → (能不能自動派, 原因)。"""
    import account_pool
    import homes

    home_p = Path(home) if home is not None else None
    t3_ud = homes.t3_userdata_dir(home_p) if home_p is not None else None
    isolated_synthetic = t3 is not None and home_p is None
    t3_map = t3_instances(t3_ud) if t3 is None else t3
    t3_def_sel = t3_default_selection(t3_ud) if t3 is None else None
    t3_def_id = (t3_def_sel["explicit_id"] or t3_def_sel["provider"]) if t3_def_sel else None
    eff_pol = _effective_pol_or_default(pol, data=data, state=state)
    rows = registry(t3_map, mine, load_terms(data), pol=eff_pol)
    reg = by_id(rows)
    rates = ({} if isolated_synthetic else rates_index(t3_ud)) if rates is None else rates
    matrix = load_matrix(state)
    avail = {iid: list(rec.get("models") or {}) for iid, rec in matrix.items()}
    roles_all = role_models(pol)
    if pool_doc is None:
        pdoc = account_pool.load_state(state) if isolated_synthetic else account_pool.load_dispatch_state(state, home=home_p)
    else:
        pdoc = pool_doc
    shared_agy = {} if isolated_synthetic else (account_pool.deskcat_agy_snapshot(home_p) if any(r["driver"] == "antigravity" for r in rows) else {})
    catalogs = {}

    def judge(iid, model):
        if iid == "native":
            if isinstance(t3_map, dict):
                drv = _driver_for_native_model(pol, model)
                if drv:
                    drv_label = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Antigravity"}.get(drv, drv)
                    drv_t3 = {
                        k: v for k, v in t3_map.items()
                        if isinstance(v, dict) and v.get("driver") == drv
                    }
                    if drv_t3 and not any(v.get("enabled", True) for v in drv_t3.values()):
                        return False, f"T3 裡所有 {drv_label} 實例已停用"
                    if drv in drv_t3 and drv_t3[drv].get("enabled", True) is False:
                        return False, f"T3 裡預設 {drv_label} 實例已停用"
                    if t3_def_sel:
                        exp_id = t3_def_sel["explicit_id"]
                        prov_id = t3_def_sel["provider"]
                        sel_drv = (
                            (t3_map.get(exp_id) or {}).get("driver")
                            or (t3_map.get(prov_id) or {}).get("driver")
                            or (prov_id if prov_id in ("claudeAgent", "codex", "antigravity") else None)
                            or _driver_for_native_model(pol, t3_def_sel["model"])
                        )
                        if sel_drv == drv:
                            if exp_id:
                                if exp_id not in t3_map:
                                    return False, f"T3 裡預設 {drv_label} 實例 {exp_id} 不存在"
                                if t3_map[exp_id].get("enabled", True) is False:
                                    return False, f"T3 裡預設 {drv_label} 實例已停用"
                                if t3_map[exp_id].get("driver") != drv:
                                    return False, f"T3 裡預設 {drv_label} 實例類型不符"
                            elif prov_id and prov_id != drv:
                                if prov_id not in t3_map:
                                    return False, f"T3 裡預設 {drv_label} 實例 {prov_id} 不存在"
                                if t3_map[prov_id].get("enabled", True) is False:
                                    return False, f"T3 裡預設 {drv_label} 實例已停用"
                            elif not drv_t3:
                                return False, f"T3 裡沒有任何 {drv_label} 實例"
                    if (
                        drv_t3
                        and drv not in drv_t3
                        and any(v.get("enabled", True) is False for v in drv_t3.values())
                        and not (t3_def_id and t3_def_id in drv_t3 and drv_t3[t3_def_id].get("enabled", True))
                    ):
                        return False, f"T3 裡找不到啟用中的預設 {drv_label} 實例"
            return True, "目前這段對話的帳號"
        r = reg.get(iid)
        if r is None:
            return False, "名冊裡沒有"
        ok, why = can_auto(r, "auto_dispatch")
        if not ok:
            return False, why
        record = (matrix.get(iid, {}).get("models") or {}).get(model) or {}
        if record.get("status") == "denied":
            return False, "該實例已拒絕此模型，待重新驗證"
        blk, bwhy, _ = account_pool.is_blocked(pdoc, iid, driver=r["driver"], model=model)
        if blk:
            return False, bwhy
        if r["driver"] == "antigravity":
            if isolated_synthetic:
                acc_rec = (pdoc.get("accounts") or {}).get(iid)
                observed = acc_rec.get("quota") if isinstance(acc_rec, dict) and isinstance(acc_rec.get("quota"), dict) else None
            else:
                observed = account_pool.effective_agy_quota((pdoc.get("accounts") or {}).get(iid), iid, home=home_p, shared=shared_agy)
            bucket = account_pool.bucket_of("antigravity", model)
            status = account_pool._agy_bucket_status(observed, bucket, account_pool.utc_now(None))
            if status and status["exhausted"]:
                return False, f"{bucket} 額度已用盡，{status['text']}"
            if bucket == "gemini" and not isolated_synthetic:
                if iid not in catalogs:
                    catalogs[iid] = cached_model_ids(iid, home=home_p)
                if catalogs[iid] and norm(model) not in catalogs[iid]:
                    return False, "T3 模型清單未列出此模型"
        st, mwhy = model_status(model, avail.get(iid), mine, rates, role_models(pol, r["driver"]), driver=r["driver"])
        if st == "filtered":
            return False, mwhy
        return True, why

    def model_note(model):
        st, why = model_status(model, None, mine, rates, roles_all)
        return why if st == "filtered" else ""

    return rows, judge, model_note


def filtered_summary(pol, mine, state, rates):
    """政策用到的模型與能力矩陣裡的模型：(被過濾的, 只提醒的)，各附原因（show 的帳號段）。"""
    seen = {c["model"] for c in (pol.get("model_classes") or {}).values()}
    for ms in instance_models(state).values():
        seen.update(ms)
    seen.update((mine or {}).get("exclude_models") or [])
    out, hints = [], []
    for m in sorted(seen):
        st, why = model_status(m, None, mine, rates, role_models(pol))
        if st == "filtered":
            out.append(f"{m}（{why}）")
        elif why.startswith("提醒"):
            hints.append(f"{m}：{why[3:]}")
    # 補上供應商限定的同桶壓過（例如 Antigravity 裡的 Sonnet 5.5 被同桶 Opus 壓過）
    for drv, rules in SAME_BUCKET_SUPERIOR.items():
        drv_roles = role_models(pol, drv)
        for m in sorted(rules):
            st, why = model_status(m, None, mine, rates, drv_roles, driver=drv)
            if st == "filtered":
                out.append(f"{drv}/{m}（{why}）")
    return out, hints


# ---------- 文字 ----------

def scan_text(rows):
    lines = []
    for r in rows:
        ok, why = r["auto"]
        sel = can_auto(r, "auto_select")
        lines.append(f"{r['id']}（{r['driver']}，{r['label']}，{r['auth_mode']}）：自動派工 {'可' if ok else '不可'}：{why}")
        if r["driver"] in ("claudeAgent", "codex") and ok:
            lines.append(f"    依額度自動挑帳號：{'可' if sel[0] else '不可'}：{sel[1]}")
        for p in r["problems"]:
            lines.append(f"    問題：{p}")
    return "\n".join(lines)


def check_terms(terms, today=None):
    errs = []
    checked = terms.get("checked")
    try:
        age = ((today or date.today()) - date.fromisoformat(str(checked))).days
        if age > TERMS_STALE_DAYS:
            errs.append(f"規約表 {age} 天沒重查（上次 {checked}），條款可能改了")
    except ValueError:
        errs.append(f"規約表的 checked 不是日期：{checked}")
    for drv, modes in (terms.get("terms") or {}).items():
        for auth, row in (modes or {}).items():
            where = f"terms.{drv}.{auth}"
            if row.get("verdict") not in VERDICTS:
                errs.append(f"{where}.verdict 要是 {list(VERDICTS)} 之一")
            for k in ("auto_dispatch", "auto_select"):
                if row.get(k) not in PERMS:
                    errs.append(f"{where}.{k} 要是 {list(PERMS)} 之一：{row.get(k)}")
            if not row.get("source"):
                errs.append(f"{where} 少了 source（一手原文網址）")
    return errs


# ---------- 入口 ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description="帳號名冊、規約、模型淘汰過濾與探測計畫")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("scan")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("discover")
    p.add_argument("--save", action="store_true", help="將零耗額發現結果寫入 ~/.omnikit/dispatch/inventory.json")
    p.add_argument("--agy-cli", action="store_true", help="按需執行 agy models 補齊純 CLI Antigravity 可用模型清單（需連網）")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("models")
    p.add_argument("--catalog")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("probe-plan")
    p.add_argument("--catalog", help="選填：外部 orchestrator_capabilities JSON 檔；省略時自動零耗額讀取本機環境快取")
    p.add_argument("--instance", action="append")
    p.add_argument("--reprobe", action="store_true", help="強制將先前 denied 模型重新排入探測")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("probe-record")
    p.add_argument("--file", required=True)
    sub.add_parser("check")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    data, state, _name, folder = dispatch.context()
    pol = dispatch.effective_policy(dispatch.policy(data), state)
    mine = dispatch.effective_personal(folder, state=state, data=data, pol=pol)
    terms = load_terms(data)
    if args.cmd == "check":
        errs = check_terms(terms)
        print("\n".join(errs) if errs else f"規約表沒有問題（查證日 {terms.get('checked')}）")
        return 1 if errs else 0
    if args.cmd == "probe-record":
        results = json.loads(Path(args.file).read_text(encoding="utf-8"))
        t3_now = t3_instances()
        pol_now = dispatch.effective_policy(dispatch.policy(data), state)
        inv_now = discover_env_models(state=state, data=data, t3=t3_now, mine=mine, pol=pol_now, rates=rates_index())
        if inv_now.get("instances"):
            save_inventory(state, inv_now)
        m = record(state, results, inventory=inv_now)
        print(f"已寫進 {matrix_path(state)}：{len(results)} 筆，{len(m)} 個實例")
        return 0
    t3 = t3_instances()
    rows = registry(t3, mine, terms, pol=pol)
    rates = rates_index()
    roles = role_models(pol)
    if args.cmd == "scan":
        if t3 is None:
            print("（這台讀不到 T3 的 settings.json，只列 profile 登記的實例）")
        print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else scan_text(rows))
        return 0
    if args.cmd == "discover":
        inv = discover_env_models(state=state, data=data, t3=t3, mine=mine, pol=pol, rates=rates,
                                  include_agy_cli=bool(getattr(args, "agy_cli", False)))
        if args.save:
            save_inventory(state, inv)
        if args.json:
            print(json.dumps(inv, ensure_ascii=False, indent=2))
        else:
            for iid, rec in inv["instances"].items():
                keep = sum(m.get("filter_status") == "keep" for m in rec["models"])
                ver = sum(m.get("probe_status") == "verified" for m in rec["models"])
                tag = "" if rec["primary_driver"] else "［非三大 driver，預設 manual_only］"
                print(f"{iid}（{rec['driver']}，{rec['source']}）{tag}：可見 {len(rec['models'])} 個模型（保留 {keep}、已驗證 {ver}）")
            for err in inv["errors"]:
                print(f"警告：{err}")
        return 0
    catalog = json.loads(Path(args.catalog).read_text(encoding="utf-8")) if getattr(args, "catalog", None) else None
    if args.cmd == "models":
        known = by_id(rows)
        out = {}
        for iid, ms in instance_models(state, catalog).items():
            drv = (known.get(iid) or {}).get("driver")
            drv_roles = role_models(pol, drv) if drv else roles
            out[iid] = {m: dict(zip(("status", "why"), model_status(m, ms, mine, rates, drv_roles, driver=drv))) for m in ms}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            if not out:
                print("沒有能力矩陣也沒給 catalog：先跑探測，或用 --catalog 帶 orchestrator_capabilities 的回應")
            for iid, ms in out.items():
                bad = [f"{m}（{v['why']}）" for m, v in ms.items() if v["status"] == "filtered"]
                print(f"{iid}：可用 {sum(v['status'] == 'keep' for v in ms.values())} 個；已過濾：{'、'.join(bad) or '無'}")
            if rates is None:
                print("（讀不到 T3 的模型單價表，只套 profile 的 exclude_models）")
        return 0
    if args.cmd == "probe-plan":
        plan = probe_plan(catalog, rows, mine, rates, set(args.instance or []) or None, roles, pol=pol,
                          state=state, auto_only=(catalog is None), reprobe=bool(getattr(args, "reprobe", False)), data=data)
        print(json.dumps(plan, ensure_ascii=False, indent=2) if args.json else probe_steps_text(plan))
        return 0
    ap.print_help()
    return 2


# ---------- 自我測試 ----------

def selftest():
    terms = {"checked": "2026-11-23", "default_auth": {"antigravity": "oauth-personal", "claudeAgent": "subscription"},
             "terms": {"antigravity": {"oauth-personal": {"verdict": "avoid", "auto_dispatch": "needs_ack", "auto_select": "forbidden", "source": "x"},
                                       "gemini-api-key": {"verdict": "ok", "auto_dispatch": "allowed", "auto_select": "allowed", "source": "x"}},
                       "claudeAgent": {"subscription": {"verdict": "caution", "auto_dispatch": "needs_ack", "auto_select": "needs_ack", "source": "x"}}}}
    t3 = {"ag_main": {"driver": "antigravity", "label": "Main", "enabled": True, "auth_mode": None},
          "ag_spare": {"driver": "antigravity", "label": "Spare", "enabled": True, "auth_mode": None},
          "ag_key": {"driver": "antigravity", "label": "Key", "enabled": True, "auth_mode": "gemini-api-key"},
          "cl_a": {"driver": "claudeAgent", "label": "A", "enabled": True, "auth_mode": None},
          "cl_off": {"driver": "claudeAgent", "label": "Off", "enabled": False, "auth_mode": None},
          "grok": {"driver": "grok", "label": "Grok", "enabled": False, "auth_mode": None}}
    mine = {"instances": {"ag_main": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "2026-11-22 2B"},
                          "ag_spare": {"driver": "antigravity", "classes": [], "owner": "self"},
                          "ag_key": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self"},
                          "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
                          "cl_off": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
                          "cl_friend": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "friend", "tos_ack": "x"},
                          "ag_gone": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "x"},
                          "ag_noowner": {"driver": "antigravity", "classes": ["gemini-pro"], "tos_ack": "x"},
                          "ag_friend": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "friend", "tos_ack": "x"}},
            "exclude_models": ["gpt-oss-120b"]}
    rows = by_id(registry(t3, mine, terms))
    assert "grok" not in rows
    assert rows["ag_main"]["auto"][0] and "知情同意" in rows["ag_main"]["auto"][1]
    assert not rows["ag_spare"]["auto"][0] and "manual_only" in rows["ag_spare"]["auto"][1]
    assert rows["ag_key"]["auto"][0] and rows["ag_key"]["auth_mode"] == "gemini-api-key"
    assert can_auto(rows["ag_key"], "auto_select")[0]
    assert not can_auto(rows["ag_main"], "auto_select")[0]  # 訂閱不自動輪換
    assert rows["cl_a"]["auto"][0] and can_auto(rows["cl_a"], "auto_select")[0]
    assert not rows["cl_off"]["auto"][0] and "停用" in rows["cl_off"]["auto"][1]
    assert not rows["cl_friend"]["auto"][0] and "本人" in rows["cl_friend"]["auto"][1]
    assert not rows["ag_gone"]["auto"][0] and rows["ag_gone"]["problems"]
    # Wave 1 B1：已從 T3 移除且無獨立 config_dir（或 access_ends 已過期）之 claudeAgent 副實例一律拒用並列入 problems
    mine_orphan = {"instances": {
        "claudeAgent": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
        "claudeAgent_sub_gone": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
        "claudeAgent_sub_expired": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23",
                                    "access_ends": "2026-11-28T00:00:00+08:00"},
    }}
    ro = by_id(registry(t3, mine_orphan, terms, now=datetime(2026, 12, 2, tzinfo=UTC)))
    assert ro["claudeAgent"]["auto"][0]  # 預設主實例可走本機 CLI
    assert not ro["claudeAgent_sub_gone"]["auto"][0] and "T3 裡沒有這個實例" in ro["claudeAgent_sub_gone"]["auto"][1]
    assert not ro["claudeAgent_sub_expired"]["auto"][0] and "訂閱已到期" in ro["claudeAgent_sub_expired"]["auto"][1]
    assert any("訂閱已到期" in p for p in ro["claudeAgent_sub_expired"]["problems"])
    # P1-C3：Antigravity 缺填 owner 或不是本人一律拒用，並列進 problems
    t3x = {**t3, "ag_noowner": {"driver": "antigravity", "label": "N", "enabled": True, "auth_mode": None},
           "ag_friend": {"driver": "antigravity", "label": "F", "enabled": True, "auth_mode": None}}
    rx = by_id(registry(t3x, mine, terms))
    assert not rx["ag_noowner"]["auto"][0] and "owner: self" in rx["ag_noowner"]["auto"][1]
    assert any("owner: self" in p for p in rx["ag_noowner"]["problems"])
    assert not rx["ag_friend"]["auto"][0] and any("owner: self" in p for p in rx["ag_friend"]["problems"])
    assert not can_auto(rx["ag_noowner"], "auto_select")[0]
    assert rx["ag_main"]["auto"][0] and not rx["ag_main"]["problems"]
    mine2 = {"instances": {"ag_main": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self"}}}
    r2 = by_id(registry(t3, mine2, terms))
    assert not r2["ag_main"]["auto"][0] and "tos_ack" in r2["ag_main"]["auto"][1]
    r3 = by_id(registry(None, mine, terms))  # 這台沒有 T3（CI、只用 Claude Code 的人）：照 profile 判斷
    assert r3["ag_main"]["auto"][0] and r3["ag_main"]["in_t3"] is None and not r3["ag_main"]["problems"]
    assert not r2["ag_spare"]["registered"] and r2["ag_spare"]["usage_scope"] == "manual_only" and not r2["ag_spare"]["problems"]
    # 單價表的過濾
    rates = {"gemini-3.8-flash": [("github_copilot/gemini-3.8-flash", "gemini-4-hydrogen", None)],
             "gpt-oss-120b": [("azure_ai/gpt-oss-120b", "gpt-6.1-terra", "2027-09-15")],
             "gemini-4-hydrogen": [("x/gemini-4-hydrogen", "gemini-4-hydrogen", None)],
             "claude-opus-5-5": [("azure_ai/claude-opus-5-5", "claude-fable-5-2", "2027-09-18")],
             "old-model": [("gemini/old-model", None, "2026-01-01")]}
    roles = {"gemini-4-hydrogen", "gemini-3.8-flash", "claude-opus-5-5"}
    full = ["gemini-4-hydrogen", "gemini-3.8-flash", "gpt-oss-120b-medium", "gemini-4-neon"]
    st, why = model_status("gemini-3.8-flash", full, {}, rates, roles)
    assert st == "filtered" and "gemini-4-hydrogen 取代" in why  # 後繼已在分工裡、帳號就有
    assert model_status("gemini-3.8-flash", ["gemini-3.8-flash", "gpt-oss-120b"], {}, rates, roles)[0] == "keep"  # 帳號沒有後繼
    assert model_status("gemini-4-hydrogen", full, {}, rates, roles)[0] == "keep"  # 後繼是自己不算
    st, why = model_status("gpt-oss-120b-medium", full, {}, rates, roles)
    assert st == "filtered" and "沒有角色使用" in why  # 去掉程度字尾再比
    st, why = model_status("gpt-oss-120b", ["gpt-oss-120b", "gemini-3.8-flash"], {}, rates, roles)
    assert st == "keep" and "沒有別的模型" in why  # 只剩舊模型的帳號照用
    st, why = model_status("claude-opus-5-5", None, {}, rates, roles)
    assert st == "keep" and why.startswith("提醒")  # 轉售平台的後繼只提醒，主力模型不濾
    # 轉售／雲端平台同時把 Opus 與 Fable 互標遠期後繼、且兩者都在分工裡時：兩邊都保留（只提醒），絕不互相消滅
    cyc_rates = {**rates, "claude-fable-5-2": [("vertex_ai/claude-fable-5-2", "claude-opus-5-5", "2027-11-09")]}
    cyc_roles = {"claude-opus-5-5", "claude-fable-5-2"}
    assert model_status("claude-opus-5-5", ["claude-opus-5-5", "claude-fable-5-2"], {}, cyc_rates, cyc_roles)[0] == "keep"
    assert model_status("claude-fable-5-2", ["claude-opus-5-5", "claude-fable-5-2"], {}, cyc_rates, cyc_roles)[0] == "keep"
    assert model_status("old-model", None, {}, rates, roles)[0] == "filtered"  # 原廠下架日已過
    assert model_status("gemini-4-neon", full, {}, rates, roles) == ("keep", "")  # 沒後繼、沒角色：只是不在政策裡
    assert model_status("gemini-3.8-flash", full, {"include_models": ["gemini-3.8-flash"]}, rates, roles)[0] == "keep"
    assert model_status("gemini-4-hydrogen", full, {"exclude_models": ["gemini-4-hydrogen"]}, rates, roles)[0] == "filtered"
    assert model_status("gemini-3.8-flash", None, {}, rates, roles)[0] == "filtered"
    assert model_status("gemini-3.8-flash", full, {}, rates, None)[0] == "keep"  # 不知道角色：只提醒
    assert model_status("anything", full, {}, None, roles)[0] == "keep"
    # 規則 2：Antigravity 帳號裡 Sonnet 與 Opus 同桶且 Antigravity 沒有角色使用 Sonnet → 過濾；無 Opus 或原生 Claude 實例則保留
    st_ag_son, why_ag_son = model_status("claude-sonnet-5-5", ["claude-opus-5-5", "claude-sonnet-5-5"], {}, rates,
                                         {"gemini-4-hydrogen", "claude-opus-5-5"}, driver="antigravity")
    assert st_ag_son == "filtered" and "claude-opus-5-5" in why_ag_son
    assert model_status("claude-sonnet-5-5", ["claude-sonnet-5-5"], {}, rates,
                        {"gemini-4-hydrogen", "claude-opus-5-5"}, driver="antigravity")[0] == "keep"
    assert model_status("claude-sonnet-5-5", ["claude-opus-5-5", "claude-sonnet-5-5"], {}, rates,
                        {"claude-opus-5-5", "claude-sonnet-5-5"}, driver="claudeAgent")[0] == "keep"
    assert model_status("claude-sonnet-5-5", ["claude-opus-5-5", "claude-sonnet-5-5"],
                        {"include_models": ["claude-sonnet-5-5"]}, rates,
                        {"gemini-4-hydrogen", "claude-opus-5-5"}, driver="antigravity")[0] == "keep"
    # 探測計畫
    catalog = {"providers": [
        {"providerInstanceId": "ag_main", "driverKind": "antigravity", "displayName": "Main", "canRunChildTask": True,
         "models": [{"id": "gemini-4-hydrogen", "options": [{"id": "thought_level", "values": ["low", "medium", "high", "xhigh"]}]},
                    {"id": "gemini-3.8-flash", "options": [{"id": "thought_level", "values": ["low", "high"]}]},
                    {"id": "gemini-pro-orchestrator-neon", "options": []}]},
        {"providerInstanceId": "ag_spare", "driverKind": "antigravity", "displayName": "Spare", "canRunChildTask": True, "models": []},
        {"providerInstanceId": "grok", "driverKind": "grok", "canRunChildTask": False, "models": []}]}
    plan = probe_plan(catalog, list(rows.values()), mine, rates, roles=roles)
    assert [p["instance"] for p in plan] == ["ag_main", "ag_spare"]
    st = {s["model"]: s for s in plan[0]["steps"]}
    assert st["gemini-4-hydrogen"]["level"] == "xhigh" and "gemini-3.8-flash" not in st
    assert st["gemini-pro-orchestrator-neon"]["level"] is None
    assert plan[0]["skipped"][0]["model"] == "gemini-3.8-flash" and plan[1]["note"]
    assert "跳過 gemini-3.8-flash" in probe_steps_text(plan)
    # 能力矩陣
    with tempfile.TemporaryDirectory() as tmp:
        record(tmp, [{"instance": "ag_main", "model": "gemini-4-neon", "ok": True, "level": "xhigh"}])
        m = record(tmp, [{"instance": "ag_main", "model": "gemini-4-argon", "ok": False, "note": "403"}])
        assert set(m["ag_main"]["models"]) == {"gemini-4-neon", "gemini-4-argon"}
        assert instance_models(tmp)["ag_main"] == ["gemini-4-neon", "gemini-4-argon"]
        try:
            record(tmp, [{"instance": "x"}])
            raise AssertionError("缺欄位要報錯")
        except ValueError:
            pass
    # 規約表檢查
    assert check_terms(terms, date(2026, 12, 1)) == []
    assert any("沒重查" in e for e in check_terms(terms, date(2027, 6, 1)))
    bad = {"checked": "x", "terms": {"a": {"b": {"verdict": "nope", "auto_dispatch": "yes", "auto_select": "allowed"}}}}
    assert len(check_terms(bad)) == 4
    print("accounts.py selftest：全部通過")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
