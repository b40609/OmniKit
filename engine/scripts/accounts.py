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
import json
import os
import re
import sys
import tempfile
from datetime import UTC, date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch  # noqa: E402  同一個資料夾：讀 Markdown 裡的 yaml 區塊、政策、profile
import file_lock
from fsretry import retry

THINKING = dispatch.THINKING
PERMS = ("allowed", "needs_ack", "forbidden")
VERDICTS = ("ok", "caution", "avoid", "unknown")
SCOPES = ("auto_dispatch", "fallback_only", "manual_only")
TERMS_STALE_DAYS = 90
LEVEL_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")


# ---------- 來源 ----------

def t3_home():
    base = os.environ.get("T3CODE_HOME")
    return (Path(base) / "userdata") if base else Path.home() / ".t3" / "userdata"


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


def registry(t3, mine, terms, now=None):
    """T3 實例＋profile 登記 → 名冊。兩邊對不上的也列出來，附問題。"""
    reg = ((mine or {}).get("instances") or {})
    ids = list(t3 or {}) + [i for i in reg if i not in (t3 or {})]
    rows = []
    for iid in ids:
        live = (t3 or {}).get(iid)
        spec = reg.get(iid) or {}
        driver = (live or {}).get("driver") or spec.get("driver")
        if driver not in ("antigravity", "claudeAgent", "codex"):
            continue  # T3 其他 driver（cursor、grok 等）OmniKit 目前不派
        auth, term = terms_row(terms, driver, spec.get("auth_mode") or (live or {}).get("auth_mode"))
        if "usage_scope" in spec and spec["usage_scope"] is not None:
            scope = spec["usage_scope"]
        else:
            scope = "auto_dispatch" if spec.get("classes") else "manual_only"
        live_has_hp = isinstance(live, dict) and "home_path" in live
        hpath = live.get("home_path") if live_has_hp and isinstance(live.get("home_path"), str) else None
        r = {"id": iid, "driver": driver, "label": (live or {}).get("label") or spec.get("account") or iid,
             "account": spec.get("account"), "config_dir": spec.get("config_dir"),
             "home_path": hpath, "home_path_checked": live_has_hp,
             "enabled": (live or {}).get("enabled", True) if live else None,
             "in_t3": (live is not None) if t3 is not None else None, "registered": iid in reg, "auth_mode": auth, "owner": spec.get("owner"),
             "usage_scope": scope, "classes": list(spec.get("classes") or []), "tos_ack": spec.get("tos_ack"),
             "access_ends": spec.get("access_ends"), "terms": term, "problems": []}
        end_dt = access_end(spec)
        if spec.get("access_ends") is not None and end_dt is None:
            r["problems"].append(f"access_ends 要是 ISO 8601 時刻（例如 2026-11-28T00:00:00+08:00）：{spec.get('access_ends')}")
        elif end_dt is not None and end_dt <= (now or datetime.now(timezone.utc)):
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
    if row["usage_scope"] not in SCOPES:
        return False, f"usage_scope 不合法（{row['usage_scope']!r}）；須為 {list(SCOPES)} 之一"
    raw_end = row.get("access_ends")
    end = access_end(row)
    if raw_end is not None and str(raw_end).strip() != "" and end is None:
        return False, f"access_ends 格式不合法（{raw_end!r}），無法確認到期時間，拒用"
    if end is not None and end <= (now or datetime.now(timezone.utc)):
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
    if perm == "needs_ack" and not row["tos_ack"]:
        return False, f"規約要知情同意，profile 沒填 tos_ack（{row['driver']} {row['auth_mode']}，verdict {row['terms'].get('verdict')}）"
    note = f"；已知情同意（{row['tos_ack']}）" if perm == "needs_ack" else ""
    return True, f"{row['usage_scope']}，規約 {row['terms'].get('verdict')}{note}"


def by_id(rows):
    return {r["id"]: r for r in rows}


# ---------- 模型淘汰過濾 ----------

def norm(model):
    return LEVEL_SUFFIX.sub("", (model or "").lower())


FIRST_PARTY = ("", "gemini", "vertex_ai", "anthropic", "openai")  # 原廠自己的條目；其他是轉售平台（Azure、Copilot 等）
# 同帳號、同額度桶內明確的「同家族上下位」能力關係（規則 2）：
# 2026-11-23 agy -p /usage 一手證實：Antigravity 帳號的「Claude and GPT models」桶共用 Opus 5.5 與 Sonnet 5.5，
# 且共用政策裡 antigravity 沒有任何角色使用 Sonnet；同帳號同桶已有 Opus 時，Sonnet 被壓過而過濾。
# Claude Code 原生實例（claudeAgent）有 claude-sonnet 角色（中級／Sonnet 試行），不受此條過濾。
SAME_BUCKET_SUPERIOR = {
    "antigravity": {
        "claude-sonnet-5-5": ("claude-opus-5-5", "Claude and GPT models"),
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
        better, bucket_name = sup
        if have is None or better in have:
            return "filtered", f"同帳號同額度桶（{bucket_name}）已有更強的 {better}，且這個供應商沒有角色使用"
    if not all_succ:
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
    """模型選項裡思考程度的最高檔（T3 的 thought_level 或 effort）。"""
    for o in options or []:
        if o.get("id") in ("thought_level", "effort", "reasoning_effort"):
            vals = [v for v in o.get("values") or [] if v in THINKING]
            if vals:
                return o["id"], max(vals, key=THINKING.index)
    return None, None


def probe_plan(catalog, rows, mine, rates, only=None, roles=None, pol=None):
    """每個實例要測的模型與程度；被過濾的模型跳過並寫原因。只排 T3 裡啟用的 Antigravity 與 Claude 實例。"""
    known = by_id(rows)
    plan = []
    for p in (catalog or {}).get("providers") or []:
        iid = p.get("providerInstanceId")
        if only and iid not in only:
            continue
        drv = p.get("driverKind")
        if drv not in ("antigravity", "claudeAgent") or not p.get("canRunChildTask"):
            continue
        drv_roles = role_models(pol, drv) if pol is not None else roles
        models = p.get("models") or []
        avail = [m["id"] for m in models]
        steps, skipped = [], []
        for m in models:
            st, why = model_status(m["id"], avail, mine, rates, drv_roles, driver=drv)
            if st == "filtered":
                skipped.append({"model": m["id"], "why": why})
                continue
            opt, lv = top_level(m.get("options"))
            steps.append({"model": m["id"], "option": opt, "level": lv, "label": m.get("label")})
        plan.append({"instance": iid, "label": p.get("displayName"), "registered": iid in known and known[iid]["registered"],
                     "steps": steps, "skipped": skipped,
                     "note": "catalog 沒列模型：用 orchestrator_capabilities 的 search 帶這個實例 id 再抓一次" if not models else ""})
    return plan


PROBE_PROMPT = ("探測：只回一行「OK <模型> <你目前讀到的 OmniKit 規則版本>」，不要做別的事。")


def probe_steps_text(plan):
    lines = ["探測步驟（T3 MCP；一個實例一條對話，同一條對話輪流換模型）：",
             "  1. t3_thread_launch 開對話（providerInstanceId＝實例、第一個模型、程度照下表），送：" + PROBE_PROMPT,
             "  2. 其餘模型：t3_thread_configure 換模型與程度 → t3_thread_send（mode queue）同一句 → t3_thread_wait",
             "  3. 記每個模型：能不能用、回覆的規則版本、耗時；寫成 JSON 交給 probe-record",
             "  4. t3_thread_organize 帶 action settle 結案，回讀確認 settled: true"]
    for p in plan:
        lines.append(f"\n{p['instance']}（{p['label']}）{'' if p['registered'] else '【profile 沒登記】'}")
        if p["note"]:
            lines.append(f"  {p['note']}")
        for s in p["steps"]:
            lines.append(f"  - {s['model']}：{s['option'] or '沒有程度選項'} {s['level'] or ''}".rstrip())
        for s in p["skipped"]:
            lines.append(f"  - 跳過 {s['model']}：{s['why']}")
    return "\n".join(lines)


def record(state, results, now=None):
    """results：[{instance, model, ok, level?, rules_version?, seconds?, note?}]。同實例同模型以新的為準。"""
    for r in results:
        if not isinstance(r, dict) or not r.get("instance") or not r.get("model") or "ok" not in r:
            raise ValueError(f"每一筆要有 instance、model、ok：{r}")
    base = Path(state)
    ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")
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
            inst["models"][r["model"]] = (
                {k: r[k] for k in ("ok", "level", "rules_version", "seconds", "note") if k in r}
                | {"checked_at": ts}
            )
        file_lock.atomic_write_text(matrix_path(base), json.dumps(m, ensure_ascii=False, indent=2))
    return m


# ---------- 給 dispatch.py show 用 ----------

def annotate(pol, mine, data, state, t3=None, rates=None, pool_doc=None):
    """回傳 (名冊, 判斷函式, 模型過濾函式)。判斷函式 (實例, 模型) → (能不能自動派, 原因)。"""
    import account_pool
    rows = registry(t3_instances() if t3 is None else t3, mine, load_terms(data))
    reg = by_id(rows)
    rates = rates_index() if rates is None else rates
    avail = instance_models(state)
    roles_all = role_models(pol)
    pdoc = account_pool.load_dispatch_state(state) if pool_doc is None else pool_doc
    shared_agy = account_pool.deskcat_agy_snapshot() if any(r["driver"] == "antigravity" for r in rows) else {}

    def judge(iid, model):
        if iid == "native":
            return True, "目前這段對話的帳號"
        r = reg.get(iid)
        if r is None:
            return False, "名冊裡沒有"
        ok, why = can_auto(r, "auto_dispatch")
        if not ok:
            return False, why
        blk, bwhy, _ = account_pool.is_blocked(pdoc, iid, driver=r["driver"], model=model)
        if blk:
            return False, bwhy
        if r["driver"] == "antigravity":
            observed = account_pool.effective_agy_quota(pdoc["accounts"].get(iid), iid, shared=shared_agy)
            bucket = account_pool.bucket_of("antigravity", model)
            status = account_pool._agy_bucket_status(observed, bucket, account_pool.utc_now(None))
            if status and status["exhausted"]:
                return False, f"{bucket} 額度已用盡，{status['text']}"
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
    # 補上供應商限定的同桶壓過（例如 Antigravity 裡的 Sonnet 5.5 被同桶 Opus 5.5 壓過）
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
    p = sub.add_parser("models")
    p.add_argument("--catalog")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("probe-plan")
    p.add_argument("--catalog", required=True)
    p.add_argument("--instance", action="append")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("probe-record")
    p.add_argument("--file", required=True)
    sub.add_parser("check")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    data, state, name, folder = dispatch.context()
    mine = dispatch.personal(folder)
    terms = load_terms(data)
    if args.cmd == "check":
        errs = check_terms(terms)
        print("\n".join(errs) if errs else f"規約表沒有問題（查證日 {terms.get('checked')}）")
        return 1 if errs else 0
    if args.cmd == "probe-record":
        results = json.loads(Path(args.file).read_text(encoding="utf-8"))
        m = record(state, results)
        print(f"已寫進 {matrix_path(state)}：{len(results)} 筆，{len(m)} 個實例")
        return 0
    t3 = t3_instances()
    rows = registry(t3, mine, terms)
    rates = rates_index()
    pol = dispatch.policy(data)
    roles = role_models(pol)
    if args.cmd == "scan":
        if t3 is None:
            print("（這台讀不到 T3 的 settings.json，只列 profile 登記的實例）")
        print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else scan_text(rows))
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
        plan = probe_plan(catalog, rows, mine, rates, set(args.instance or []) or None, roles, pol=pol)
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
    ro = by_id(registry(t3, mine_orphan, terms, now=datetime(2026, 12, 2, tzinfo=timezone.utc)))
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
