# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""子任務分派：讀分派政策、寫委派紀錄、算 Sonnet 試行的比較、讀本週 Claude 用量。

政策分兩層，都是 Markdown 檔裡的一個 ```yaml 區塊（agent 載入規則時讀得懂，這支腳本也讀得到）：
- data/rules/dispatch-policy.md：共用層的完整政策（任務類型 → 級別 → 模型類別 → 思考程度 → 升級）；
  常駐載入的 data/rules/dispatch.md 只有幾行原則，沒有 yaml
- <profile>/dispatch.md：個人層，自己有哪些供應商實例、每個類別用哪個；沒有就只用原生子代理
profiles.py 把兩份接進 Claude Code、Codex 與 Antigravity 的規則；這支不改規則，只讀。

委派紀錄存在本機 ~/.omnikit/dispatch/log.jsonl（一次委派一行，不進 repo、不上傳）。
這份紀錄之後要拿來依數據調整分派規則；這支只負責記錄與計算，不會自己改規則。

本週 Claude 用量：Claude Code 狀態列的 JSON 輸入有 rate_limits.seven_day.used_percentage
（https://code.claude.com/docs/en/statusline）。`statusline` 子指令可以設成狀態列指令（或串在原本的前面），
把它存成 ~/.omnikit/dispatch/claude-usage.json；`usage` 讀這份快照。
T3 透過 Agent SDK 跑 Claude 時狀態列會不會執行，還沒實測（待驗證）。

用法：
  uv run engine/scripts/dispatch.py show [--agent claude|codex|antigravity] [--json]   套上這台 profile 之後的分派表
  uv run engine/scripts/dispatch.py brief --task <類型> [--agent claude|codex|antigravity] [--author-class <類別>]
        [--burn <實例>] [--track] [--json]                                           單步選路：只印這個任務該用的主路由、最多 1 個備援、
                                                                                     log 樣板（純文字 <= 1,500 bytes）；預設不寫檔，
                                                                                     --track 才寫 ~/.omnikit/dispatch/pending/<brief_id>.json
  uv run engine/scripts/dispatch.py check                                            檢查兩層政策
  uv run engine/scripts/dispatch.py log --task <類型> --class <類別> --thinking <程度> --verdict pass|fail|partial|skipped
        [--from-brief <brief_id>]（有它時 --task、--class、--thinking、--channel、--instance 沒給的由 pending 檔帶入並自動算耗時）
        [--first-pass yes|no] [--retries N] [--retries-infra N] [--retries-quality N] [--escalations N] [--final-class <類別>]
        [--origin field|eval|probe] [--role author|reviewer|prework|judge] [--infra <基礎設施問題>]
        [--scope complete|capped_by_caller|truncated_by_model | --scope-capped] [--unverified]
        [--subject-pass yes|no|na] [--model-ok yes|no|na] [--defect <缺陷類別>]
        [--duration-sec <秒>] [--work <群組ID>] [--eval-ref-json <JSON>]
        [--channel native|agy_cli|t3_cli|delegate_task|t3_thread_launch]
        [--instance <實例>] [--level <級別>] [--project <名稱>] [--control] [--note <文字>] [--dry-run]
  uv run engine/scripts/dispatch.py stats [--mode both|raw|clean] [--json]           去噪模型良率（Wilson 95% CI）、原始通過率與試行判定
  uv run engine/scripts/dispatch.py backfill-audit [--limit 30] [--json]             唯讀回溯投影對帳與原 log 零寫改雜湊驗證
  uv run engine/scripts/dispatch.py usage [--json]                                   本週 Claude 用量（快照）
  uv run engine/scripts/dispatch.py statusline [--then "<原本的狀態列指令>"]          給 Claude Code 狀態列用
  uv run engine/scripts/dispatch.py agy --class <類別> --thinking <程度> (--brief <文字> | --brief-file <檔>) [--cwd <資料夾>]
        [--timeout 秒] [--log-file <檔>]                                              用 agy 無頭派（visibility: headless；T3 看不到）
  uv run engine/scripts/dispatch.py --selftest
"""
import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_lock
import profiles  # 同一個資料夾：這台選的 profile 與它的資料夾
from fsretry import retry

# ultra（2026-11-30）：GPT（codex）的最高檔，含自動拆子代理；max、ultra 都不當任何路由預設，只在使用者明確指定時用
THINKING = ["low", "medium", "high", "xhigh", "max", "ultra"]
MANUAL_ONLY_THINKING = ("max", "ultra")
# 思考參數在各 driver 的名字：Claude 叫 effort、GPT（codex）叫 reasoningEffort，其他（Antigravity）叫 thought_level
THINKING_OPTION = {"claudeAgent": "effort", "codex": "reasoningEffort"}
# 類別固定保留安全的 default，限時優惠僅於選定實例後計算。
REQUIRED_CLASS_OPTIONS = {"codex": {"serviceTier": "default"}}
VERDICTS = ("pass", "fail", "partial", "skipped")
SCHEMA_VERSION = 2
ORIGINS = ("field", "eval", "probe")
ROLES = ("author", "reviewer", "prework", "judge")
INFRA_ISSUES = (
    "quota",
    "rate_limit",
    "model_unavailable",
    "auth",
    "account_suspended",  # 帳號被停權（例如 Antigravity「disabled ... for violation of Terms of Service」），政策要求同家全停
    "harness_timeout",
    "harness_permission",
    "harness_tooling",
    "cancelled",
)
SCOPES = ("complete", "capped_by_caller", "truncated_by_model")
DEFECT_KINDS = (
    "wrong_fact",
    "false_claim",
    "missed_requirement",
    "overreach",
    "unfinished",
    "low_quality",
    "other",
)
STATS_MODES = ("both", "raw", "clean")
ERROR_TO_INFRA = {
    "quota_exhausted": "quota",
    "rate_limit": "rate_limit",
    "model_forbidden": "model_unavailable",
    "auth_expired": "auth",
    "validation_required": "auth",
    "tos_banned": "account_suspended",
    "hard_forbidden": "auth",
    "timeout_15min": "harness_timeout",
    "other": "harness_tooling",
}
QUOTA_INFRA = frozenset({"quota", "rate_limit", "model_unavailable", "auth", "account_suspended"})
HARNESS_INFRA = frozenset({"harness_timeout", "harness_permission", "harness_tooling", "cancelled"})
LEGACY_CLASS_MODELS = {
    "claude-fable": "claude-fable-5-2",
    "claude-opus": "claude-opus-5-5",
    "claude-sonnet": "claude-sonnet-5-5",
    "gemini-carbon": "gemini-4-carbon",
    "gemini-pro": "gemini-4-neon",
    "gemini-fast": "gemini-4-hydrogen",
    "gemini-orchestrator": "gemini-pro-orchestrator-neon",
    "antigravity-opus": "claude-opus-5-5",
    "gemini-flash": "gemini-3.8-flash",
    "gemini-argon": "gemini-4-argon",
}
LOG_FIELDS = (
    "ts", "project", "task", "level", "channel", "instance", "class", "model", "thinking",
    "first_pass", "retries", "escalations", "final_class", "verdict", "error_kind",
    "rules_version", "profile", "control", "note",
    "schema_version", "origin", "role", "infra_issue", "scope", "unverified",
    "subject_pass", "model_ok", "defect_kind", "retries_infra", "retries_quality",
    "judged_model", "judged_thinking", "duration_sec", "work_id", "eval_ref", "inferred",
    "effort_trial", "review_findings", "trial",
)
# 管道名稱要和共用層 channels 的 key 一致（check 會比對）。t3_cli：不在 T3 裡，用本機 t3 thread CLI 開 T3 對話。
CHANNELS = ("native", "agy_cli", "t3_cli", "delegate_task", "t3_thread_launch")
# 派給 Antigravity 時看不看得到過程：個人層 dispatch.md 的 visibility，沒寫用共用層 visibility.default（2026-11-21）。
VISIBILITY = ("visible", "headless")
AGY_MAX_BRIEF = 30000  # Windows 命令列上限約 32k 字元，任務說明走參數，留一點餘裕
AGENT_DRIVER = {"claude": "claudeAgent", "codex": "codex", "antigravity": "antigravity"}
FENCE = re.compile(r"```ya?ml\s*\n(.*?)\n```", re.DOTALL)
VERSION = re.compile(r"規則版本：\s*(\S+)")
STALE_HOURS = 12  # 快照超過這麼久，用量可能偏低（週用量只會往上加）
# 自我測試用的假個人層（2026-11-27）：個人 profile 不進公開 repo，自測與 tests/ 改讀這份，實例名與帳號名都是假的
SAMPLE_PROFILE = Path(__file__).resolve().parent / "testdata" / "profile-sample"

# Routing v4（PR-2）：9 個無廠牌內部職務與完整 28 格（14 任務 × 有／無 --author-class）映射單一來源
# tier 依序號比較，數字越小越強（T1 頂規、T2 強主力、T3 中階均衡、T4 輕量快模）
DUTIES: dict[str, dict[str, object]] = {
    "scout": {"goal": "economy", "floor_tier": None, "on_miss": "fallback", "cross_vendor": False},
    "builder": {"goal": "economy", "floor_tier": None, "on_miss": "fallback", "cross_vendor": False},
    "lead": {"goal": "quality", "floor_tier": "T2", "on_miss": "degrade_warn", "cross_vendor": False},
    "risk-lead": {"goal": "quality", "floor_tier": "T1", "on_miss": "hard_stop", "cross_vendor": False},
    "debugger": {"goal": "quality", "floor_tier": "T2", "on_miss": "degrade_warn", "cross_vendor": False},
    "verifier": {"goal": "quality", "floor_tier": "T2", "on_miss": "hard_stop", "cross_vendor": False},
    "architect": {"goal": "quality", "floor_tier": "T1", "on_miss": "hard_stop", "cross_vendor": False},
    "reviewer_code": {"goal": "economy", "floor_tier": "T3", "on_miss": "none_with_manual", "cross_vendor": True},
    "reviewer_arch": {"goal": "quality", "floor_tier": "author", "on_miss": "none_with_manual", "cross_vendor": True},
}
TASK_DUTY_MAP: dict[str, tuple[str, str]] = {
    # task: (執行職務, 審查職務)
    "docs": ("scout", "reviewer_code"),
    "readonly": ("scout", "reviewer_code"),
    "ui-small": ("builder", "reviewer_code"),
    "code-small": ("builder", "reviewer_code"),
    "synthesis": ("lead", "reviewer_arch"),
    "major-change": ("lead", "reviewer_arch"),
    "design-decision": ("lead", "reviewer_arch"),
    "accounting": ("risk-lead", "reviewer_arch"),
    "risk": ("risk-lead", "reviewer_arch"),
    "orders": ("risk-lead", "reviewer_arch"),
    "hard-bug": ("debugger", "reviewer_arch"),
    "acceptance-loop": ("debugger", "reviewer_arch"),
    "verify": ("verifier", "reviewer_arch"),
    "architecture": ("architect", "reviewer_arch"),
}


def duty_for(task: str, *, author_class: str | None = None, role: str | None = None, target: str | None = None) -> str | None:
    """將 14 任務 × 有／無 --author-class（或歷史紀錄 role）唯一映射到 9 個無廠牌內部職務。
    prework／judge 紀錄回傳 None，避免污染執行與審查後驗；verify 支援 target=='review' 區分 verifier 與 reviewer_arch。"""
    if task not in TASK_DUTY_MAP:
        raise ValueError(f"未知任務類型（不在 28 格職務映射表內）：{task}")
    exec_duty, rev_duty = TASK_DUTY_MAP[task]
    if str(author_class or "").strip():
        return rev_duty
    if role in ("prework", "judge"):
        return None
    if task == "verify":
        if target == "review":
            return rev_duty
        if role == "author":
            return None
        return exec_duty
    if role == "reviewer":
        return rev_duty
    return exec_duty


def duty_role(task: str, *, author_class: str | None = None) -> str:
    """回傳該格的紀錄角色（verify 與所有審查格為 reviewer，其餘執行格為 author；hard-bug 與 verifier 拆開防污染）。"""
    if task not in TASK_DUTY_MAP:
        raise ValueError(f"未知任務類型：{task}")
    return "reviewer" if (str(author_class or "").strip() or task == "verify") else "author"


def duty_spec(duty: str) -> dict[str, object]:
    """回傳指定內部職務之目標、能力下限與未達動作元資料。"""
    if duty not in DUTIES:
        raise ValueError(f"未知內部職務：{duty}")
    return dict(DUTIES[duty])


# ---------- 讀政策 ----------

class NoDupLoader(yaml.SafeLoader):
    """同一層重複的鍵直接報錯：PyYAML 預設只留後面那個，前面的規則會悄悄消失（2026-11-16 delegate_task 寫了兩個 note）。"""


def _no_dup(loader, node, deep=False):
    keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
    dup = sorted({str(k) for k in keys if keys.count(k) > 1})
    if dup:
        raise ValueError(f"yaml 有重複的鍵（第 {node.start_mark.line + 1} 行那一層）：{'、'.join(dup)}")
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


NoDupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dup)


def block(path):
    """Markdown 檔裡第一個 ```yaml 區塊；檔案不存在回 None。"""
    if not Path(path).is_file():
        return None
    m = FENCE.search(Path(path).read_bytes().decode("utf-8-sig").replace("\r\n", "\n"))
    if not m:
        raise ValueError(f"{path}：找不到 ```yaml 區塊")
    raw_doc = yaml.load(m.group(1), NoDupLoader)  # SafeLoader 的子類別
    doc = raw_doc if isinstance(raw_doc, dict) else None
    if doc is None:
        raise ValueError(f"{path}：yaml 區塊不是對照表")
    return doc


def policy_path(data):
    """完整政策在 dispatch-policy.md（不載入每段對話）；舊版放在 dispatch.md 的 yaml 區塊，還讀得到。"""
    rules = Path(data) / "rules"
    return rules / "dispatch-policy.md" if (rules / "dispatch-policy.md").is_file() else rules / "dispatch.md"


UPGRADE_AXES = {"price", "allowance", "speed", "coding", "reasoning", "review", "compatibility", "risk"}


def upgrade_decision(rule):
    """逐項相對現況。未知先補證據，只有重大或不可逆的真取捨才提問。"""
    axes = rule.get("comparison")
    if (not isinstance(axes, dict) or not UPGRADE_AXES.issubset(axes)
            or not isinstance(rule.get("evidence"), str) or not rule["evidence"].strip()
            or any(v not in ("better", "equal", "worse") for v in axes.values())):
        return "collect_evidence"
    values = set(axes.values())
    if "better" not in values:
        return "keep"
    if "worse" not in values:
        return "apply"
    return "ask" if rule.get("high_impact") or rule.get("irreversible") else "keep"


def preferred_classes(pol, cls):
    """同職務新舊版順序，授權、額度和模型可用性仍由原有閘門檢查。"""
    rule = (pol.get("model_upgrades") or {}).get(cls)
    if rule and upgrade_decision(rule) == "apply":
        return [rule["successor"], cls]
    return [cls]


def upgrade_options(pol, items):
    """舊計畫也在派送時展開，沿用原職務限制，不繼承舊版試行標籤。"""
    result = []
    for opt in items:
        order = preferred_classes(pol, opt["class"])
        if len(order) == 2:
            new = order[0]
            if not any(o["class"] == new and o.get("tasks") == opt.get("tasks") for o in items):
                promoted = {**opt, "class": new}
                promoted.pop("trial", None)
                result.append(promoted)
            opt = {**opt, "fallback_for": new}
        result.append(opt)
    return result


def priority_deadline(spec):
    raw = spec.get("codex_priority_until")
    if isinstance(raw, str):
        try:
            raw = datetime.fromisoformat(raw)
        except ValueError:
            return None
    # PyYAML 會將未加引號的時間戳記直接解析成 datetime。
    return raw if isinstance(raw, datetime) and raw.utcoffset() is not None else None


def codex_service_tier(mine, iid, now=None):
    """截止點不含。無明確實例、無時區或未確認優惠，一律顯式 default。"""
    spec = ((mine or {}).get("instances") or {}).get(iid) or {}
    end = priority_deadline(spec)
    current = now or datetime.now(UTC)
    if spec.get("driver") == "codex" and end and current.tzinfo and current < end:
        return "priority"
    return "default"


def dispatch_options(cls, mine, instances):
    opts = dict(cls.get("options") or {})
    if cls.get("driver") == "codex" and "serviceTier" in opts:
        opts["serviceTier"] = codex_service_tier(mine, instances[0] if instances else None)
    return opts


def policy(data):
    path = policy_path(data)
    if path.name == "dispatch.md" and path.is_file() and not FENCE.search(path.read_bytes().decode("utf-8-sig")):
        return None  # 只有原則、沒有政策：當成沒有共用層
    return block(path)


def personal(profile_dir):
    return block(Path(profile_dir) / "dispatch.md") if profile_dir else None


INSTANCES_SOURCES = ("dispatch_md", "t3_live")


def yaml_or_block(path):
    """讀取純 YAML 檔（.yaml/.yml）或 Markdown 內第一個 ```yaml 區塊；檔案不存在回 None。"""
    p = Path(path)
    if not p.is_file():
        return None
    if p.suffix.lower() in (".yaml", ".yml"):
        raw = p.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
        if not raw.strip():
            return {}
        raw_doc = yaml.load(raw, NoDupLoader)  # SafeLoader 子類別，防重複鍵
        doc = raw_doc if isinstance(raw_doc, dict) else None
        if doc is None:
            raise ValueError(f"{p}：YAML 頂層不是對照表")
        return doc
    return block(p)


def overrides_paths(profile_dir=None, state=None):
    """例外覆寫檔候選路徑（Q20：由本機 state 層到個人 profile 層依序疊加，皆為選填）。"""
    cands = []
    if state is not None:
        sbase = Path(state) / "dispatch"
        for name in ("overrides.yaml", "overrides.yml", "dispatch-overrides.yaml"):
            p = sbase / name
            if p.is_file():
                cands.append(p)
                break
    if profile_dir is not None:
        pbase = Path(profile_dir)
        for name in ("dispatch-overrides.yaml", "dispatch-overrides.yml", "dispatch-overrides.md"):
            p = pbase / name
            if p.is_file():
                cands.append(p)
                break
    return cands


def _merge_override_layers(base_doc, ov_doc):
    """合併兩層個人設定／例外覆寫：頂層欄位後者蓋前者，instances 與 instance_overrides 逐實例淺層合併。"""
    out = copy.deepcopy(base_doc) if isinstance(base_doc, dict) else {}
    if not isinstance(ov_doc, dict):
        return out
    for k, v in ov_doc.items():
        if k in ("instances", "instance_overrides") and isinstance(v, dict):
            dst = out.setdefault(k, {})
            if not isinstance(dst, dict):
                dst = {}
                out[k] = dst
            for iid, spec in v.items():
                if isinstance(spec, dict):
                    cur = dst.get(iid) if isinstance(dst.get(iid), dict) else {}
                    dst[iid] = {**cur, **copy.deepcopy(spec)}
                else:
                    dst[iid] = copy.deepcopy(spec)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_overrides_with_errors(profile_dir=None, state=None):
    """載入並合併本機與 profile 例外覆寫檔；回傳 `(merged_or_none, errors)`，壞檔 fail-closed 略過不崩潰。"""
    paths = overrides_paths(profile_dir, state)
    if not paths:
        return None, []
    merged = {}
    errors = []
    valid_any = False
    for p in paths:
        try:
            doc = yaml_or_block(p)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{p}：覆寫檔解析失敗（{exc}）")
            continue
        if isinstance(doc, dict):
            merged = _merge_override_layers(merged, doc)
            valid_any = True
    return (merged if valid_any else None), errors


def load_overrides(profile_dir=None, state=None):
    """載入並合併本機與 profile 例外覆寫檔；無任何有效覆寫檔時回傳 None（壞檔 fail-closed 略過）。"""
    merged, _ = load_overrides_with_errors(profile_dir, state)
    return merged


def _clean_ack_str(val):
    return val.strip() if isinstance(val, str) and val.strip() else None


def effective_personal(
    profile_dir=None,
    *,
    state=None,
    data=None,
    pol=None,
    home=None,
    t3=None,
    environ=None,
    base_mine=None,
):
    """解析生效的個人分派設定（Q20 ＋ R1 B1 計費同意與手寫模式保護）：
    1. 任何既有手寫 `<profile>/dispatch.md`（包含完整 `instances`、`instances: {}`、或僅寫偏好無 `instances` 鍵），
       除非顯式寫 `instances_source: t3_live`，一律維持手寫模式（僅疊加明確寫在例外覆寫檔裡的欄位，絕不切 T3 直讀）。
    2. 無個人 `dispatch.md`（或顯式設 `instances_source: t3_live`）時，直讀 T3 目前啟用實例：
       - 訂閱實例預設 `manual_only`，須填非空字串 `tos_ack`／`default_tos_ack`（Antigravity 另須 `owner: self`）才升 `auto_dispatch`；
       - API key／規約 `allowed` 按量計費實例預設亦維持 `manual_only`（防未經同意自動扣費），須顯式設 `default_auto_api_key: true`、
         `auto_api_key: true`、或逐實例設 `usage_scope: auto_dispatch`／非空 `classes` 才升 `auto_dispatch`。
    3. 無 T3 且無個人設定時回傳 None（純終端機單帳號零設定走 native）。
    """
    import accounts
    import homes

    if base_mine is not None:
        raw_mine = copy.deepcopy(base_mine)
    else:
        try:
            raw_mine = personal(profile_dir)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            raw_mine = None
    ov, ov_errs = load_overrides_with_errors(profile_dir, state)

    has_legacy_dispatch_md = (
        isinstance(raw_mine, dict)
        and raw_mine.get("instances_source") != "t3_live"
    )
    if has_legacy_dispatch_md:
        if not ov:
            return raw_mine
        merged_legacy = copy.deepcopy(raw_mine)
        for k, v in ov.items():
            if k not in ("instances", "instance_overrides"):
                merged_legacy[k] = copy.deepcopy(v)
        ov_map = {}
        for key_name in ("instances", "instance_overrides"):
            if isinstance(ov.get(key_name), dict):
                for iid, sp in ov[key_name].items():
                    if isinstance(sp, dict):
                        ov_map.setdefault(iid, {}).update(copy.deepcopy(sp))
        if ov_map:
            dst_insts = merged_legacy.get("instances")
            if not isinstance(dst_insts, dict):
                dst_insts = {}
                merged_legacy["instances"] = dst_insts
            for iid, sp in ov_map.items():
                if iid in dst_insts and isinstance(dst_insts[iid], dict):
                    dst_insts[iid] = {**dst_insts[iid], **sp}
                elif sp.get("driver") in accounts.PRIMARY_DRIVERS:
                    dst_insts[iid] = sp
        if ov_errs:
            merged_legacy["_override_errors"] = ov_errs
        return merged_legacy

    eff_home = Path(home) if home is not None else Path.home()
    if t3 is None:
        t3_ud = homes.t3_userdata_dir(eff_home, environ)
        t3_map = accounts.t3_instances(t3_ud)
    else:
        t3_map = t3

    merged = {}
    if isinstance(raw_mine, dict):
        merged = _merge_override_layers(merged, raw_mine)
    if isinstance(ov, dict):
        merged = _merge_override_layers(merged, ov)

    ov_insts: dict[str, dict] = {}
    for src_doc in (raw_mine, ov):
        if not isinstance(src_doc, dict):
            continue
        for key_name in ("instances", "instance_overrides"):
            sec = src_doc.get(key_name)
            if isinstance(sec, dict):
                for iid, sp in sec.items():
                    if isinstance(sp, dict):
                        ov_insts.setdefault(str(iid), {}).update(copy.deepcopy(sp))

    if t3_map is None:
        if raw_mine is None and ov is None:
            return None
        if ov_insts and not merged.get("instances"):
            merged["instances"] = {
                iid: sp for iid, sp in ov_insts.items()
                if sp.get("driver") in accounts.PRIMARY_DRIVERS or iid in accounts.PRIMARY_DRIVERS
            }
            for iid, sp in merged["instances"].items():
                sp.setdefault("driver", iid if iid in accounts.PRIMARY_DRIVERS else sp.get("driver"))
        if ov_errs:
            merged["_override_errors"] = ov_errs
        return merged

    data_dir = Path(data) if data is not None else profiles.DATA
    pol_doc = pol
    if pol_doc is None and data_dir.is_dir():
        with contextlib.suppress(OSError, ValueError):
            pol_doc = policy(data_dir)
    terms_doc = accounts.load_terms(data_dir) if data_dir.is_dir() else {"terms": {}, "default_auth": {}}

    raw_def_owner = merged.get("default_owner") if merged.get("default_owner") is not None else merged.get("owner")
    def_owner = raw_def_owner.strip() if isinstance(raw_def_owner, str) and raw_def_owner.strip() else None
    raw_def_ack = merged.get("default_tos_ack") if merged.get("default_tos_ack") is not None else merged.get("tos_ack")
    def_ack = _clean_ack_str(raw_def_ack)
    def_auto_api = merged.get("default_auto_api_key") is True
    raw_opt_in = merged.get("opt_in_classes")
    opt_in = validated_opt_in_classes(pol_doc, raw_opt_in)

    synth_insts: dict[str, dict] = {}
    enabled_primary: list[str] = []
    enabled_drivers: set[str] = set()

    for iid, live_spec in t3_map.items():
        if not isinstance(live_spec, dict):
            continue
        drv = live_spec.get("driver")
        if drv not in accounts.PRIMARY_DRIVERS:
            continue
        enabled = live_spec.get("enabled", True) is not False
        ov_sp = dict(ov_insts.get(iid) or {})
        has_ov_cls = "classes" in ov_sp and ov_sp.get("classes") is not None
        raw_ov_cls = ov_sp.get("classes") if has_ov_cls else None
        valid_ov_cls = (
            validated_instance_classes(pol_doc, raw_ov_cls, driver=drv)
            if has_ov_cls
            else None
        )
        invalid_nonempty_ov_cls = bool(
            has_ov_cls
            and not valid_ov_cls
            and (not isinstance(raw_ov_cls, (list, tuple)) or len(raw_ov_cls) > 0)
        )
        if not enabled:
            if iid in ov_insts:
                entry_off = {"driver": drv, **ov_sp}
                if invalid_nonempty_ov_cls:
                    entry_off["usage_scope"] = "manual_only"
                entry_off["classes"] = (
                    list(valid_ov_cls or [])
                    if is_auto_eligible_scope(entry_off.get("usage_scope"))
                    else []
                )
                synth_insts[iid] = entry_off
            continue

        enabled_primary.append(iid)
        enabled_drivers.add(drv)
        raw_owner = ov_sp.get("owner") if "owner" in ov_sp else def_owner
        owner = raw_owner.strip() if isinstance(raw_owner, str) and raw_owner.strip() else None
        tos_ack = _clean_ack_str(ov_sp.get("tos_ack")) if "tos_ack" in ov_sp else def_ack
        inst_auto_api = (ov_sp.get("auto_api_key") is True) if "auto_api_key" in ov_sp else def_auto_api
        auth_mode = ov_sp.get("auth_mode") or live_spec.get("auth_mode")
        _, term = accounts.terms_row(terms_doc, drv, auth_mode)
        perm = term.get("auto_dispatch", "needs_ack")
        explicit_inst_auto = (
            not invalid_nonempty_ov_cls
            and (
                ov_sp.get("usage_scope") in ("auto_dispatch", "fallback_only")
                or bool(valid_ov_cls)
            )
        )
        if perm == "needs_ack":
            consent_ok = bool(tos_ack)
        elif perm == "allowed":
            # B1：API key／規約 allowed 實例不因規約單獨升為自動派工，必須有顯式且合法的計費派工同意
            consent_ok = bool(inst_auto_api or explicit_inst_auto)
        else:
            consent_ok = False
        owner_ok = (owner == "self") if drv == "antigravity" else (owner in (None, "self"))

        if invalid_nonempty_ov_cls:
            scope = "manual_only"
        elif "usage_scope" in ov_sp and ov_sp["usage_scope"] is not None:
            scope = ov_sp["usage_scope"]
        elif has_ov_cls and not valid_ov_cls:
            scope = "manual_only"
        elif consent_ok and owner_ok:
            scope = "auto_dispatch"
        else:
            scope = "manual_only"

        if has_ov_cls:
            cls_list = list(valid_ov_cls or []) if is_auto_eligible_scope(scope) else []
        elif not is_auto_eligible_scope(scope):
            cls_list = []
        else:
            cls_list = accounts.infer_t3_instance_classes(
                iid, drv, pol_doc, home=eff_home, environ=environ, opt_in=opt_in,
            )

        entry = {
            "driver": drv,
            "account": ov_sp.get("account") or live_spec.get("label") or iid,
            "usage_scope": scope,
            "classes": cls_list,
        }
        if owner is not None:
            entry["owner"] = owner
        elif "owner" in ov_sp and ov_sp["owner"] is not None:
            entry["owner"] = ov_sp["owner"]
        if tos_ack is not None:
            entry["tos_ack"] = tos_ack
        if auth_mode:
            entry["auth_mode"] = auth_mode
        cfg_dir = ov_sp.get("config_dir") or live_spec.get("home_path")
        if cfg_dir:
            entry["config_dir"] = cfg_dir
        if "probe_classes" in ov_sp:
            entry["probe_classes"] = ov_sp["probe_classes"]
        if drv == "codex" and "codex_priority_until" in ov_sp:
            entry["codex_priority_until"] = ov_sp["codex_priority_until"]
        if "access_ends" in ov_sp and ov_sp["access_ends"] is not None:
            entry["access_ends"] = ov_sp["access_ends"]
        if "agy_cli" in ov_sp:
            entry["agy_cli"] = ov_sp["agy_cli"]
        synth_insts[iid] = entry

    for iid, ov_sp in ov_insts.items():
        if iid in synth_insts:
            continue
        drv = ov_sp.get("driver") or (iid if iid in accounts.PRIMARY_DRIVERS else None)
        if drv not in accounts.PRIMARY_DRIVERS:
            continue
        orphan = {"driver": drv, **ov_sp}
        if "owner" not in orphan and def_owner is not None:
            orphan["owner"] = def_owner
        if "tos_ack" in orphan:
            c_ack = _clean_ack_str(orphan.get("tos_ack"))
            if c_ack is not None:
                orphan["tos_ack"] = c_ack
            else:
                orphan.pop("tos_ack", None)
        elif def_ack is not None:
            orphan["tos_ack"] = def_ack
        has_orc_cls = "classes" in orphan and orphan.get("classes") is not None
        raw_orc = orphan.get("classes") if has_orc_cls else None
        if has_orc_cls:
            valid_orc = validated_instance_classes(pol_doc, raw_orc, driver=drv)
            if not valid_orc and (not isinstance(raw_orc, (list, tuple)) or len(raw_orc) > 0):
                orphan["usage_scope"] = "manual_only"
            orphan["classes"] = valid_orc if is_auto_eligible_scope(orphan.get("usage_scope")) else []
        else:
            orphan["classes"] = (
                list(accounts.DEFAULT_CLASSES_BY_DRIVER.get(drv, ()))
                if is_auto_eligible_scope(orphan.get("usage_scope"))
                else []
            )
        synth_insts[iid] = orphan

    merged["instances"] = synth_insts
    merged["_t3_live"] = True
    merged["_has_overrides"] = bool(raw_mine is not None or ov is not None)
    merged["_t3_enabled_count"] = len(enabled_primary)
    merged["_t3_enabled_drivers"] = sorted(enabled_drivers)
    if ov_errs:
        merged["_override_errors"] = ov_errs
    return merged


def rules_version(data):
    m = VERSION.search((Path(data) / "rules" / "baseline.md").read_text(encoding="utf-8"))
    return m.group(1) if m else "unknown"


def options(pol, level):
    lv = pol["levels"][level]
    return list(lv.get("prework") or []) + list(lv.get("route") or []) + list(lv.get("second_opinion") or [])


TRIAL_GROUP_KEYS = ("class", "role")  # 試行除了級別之外還能再分組的欄位（gpt-shadow 依類別與角色分開看）


def check_effort_trial(name, tr, classes, levels):
    """降檔閘（trials 裡 kind: effort 的項目）的欄位檢查。"""
    errs, where = [], f"trials.{name}"
    for k in ("class", "levels", "arm", "baseline", "min_samples", "max_gap_pp", "min_speedup_pct"):
        if k not in tr:
            errs.append(f"{where} 少了 {k}")
    cls = classes.get(tr.get("class"))
    if tr.get("class") is not None and cls is None:
        errs.append(f"{where}.class 的模型類別不存在：{tr.get('class')}")
    lvs = tr.get("levels")
    if lvs is not None and (not isinstance(lvs, list) or not lvs or any(lv not in levels for lv in lvs)):
        errs.append(f"{where}.levels 要是存在的級別清單：{lvs}")
    for k in ("arm", "baseline"):
        th = tr.get(k)
        if th is None:
            continue
        if th not in THINKING:
            errs.append(f"{where}.{k} 要是 {THINKING} 之一：{th}")
        elif th in MANUAL_ONLY_THINKING:
            errs.append(f"{where}.{k}：{th} 只在使用者明確指定時用，不能自動輪流派")
        elif cls and THINKING.index(th) > THINKING.index(cls.get("max_thinking", "max")):
            errs.append(f"{where}.{k}：{tr.get('class')} 最高 {cls.get('max_thinking')}，寫了 {th}")
    if tr.get("arm") in THINKING and tr.get("baseline") in THINKING and \
            THINKING.index(tr["arm"]) >= THINKING.index(tr["baseline"]):
        errs.append(f"{where}：arm 是要試的低檔，要比 baseline 低（寫了 arm {tr['arm']}、baseline {tr['baseline']}）")
    for k in ("min_samples", "min_reviewed"):
        v = tr.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
            errs.append(f"{where}.{k} 要是正整數：{v}")
    for k in ("max_gap_pp", "min_speedup_pct"):
        v = tr.get(k)
        if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= 100):
            errs.append(f"{where}.{k} 要是 0 到 100 的數字：{v}")
    return errs


def check_brief_block_trial(name, tr, tasks):
    """深化區塊試行（trials 裡 kind: brief_block 的項目）的欄位檢查。"""
    errs, where = [], f"trials.{name}"
    for k in ("tasks", "min_samples", "min_reviewed", "max_duration_overhead_pct", "block_text"):
        if k not in tr:
            errs.append(f"{where} 少了 {k}")
    tlist = tr.get("tasks")
    if tlist is not None and (not isinstance(tlist, list) or not tlist or any(t not in tasks for t in tlist)):
        errs.append(f"{where}.tasks 要是存在的任務類型清單：{tlist}")
    for k in ("min_samples", "min_reviewed"):
        v = tr.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
            errs.append(f"{where}.{k} 要是正整數：{v}")
    ov = tr.get("max_duration_overhead_pct")
    if ov is not None and (not isinstance(ov, (int, float)) or isinstance(ov, bool) or not 0 < ov <= 200):
        errs.append(f"{where}.max_duration_overhead_pct 要是 0 到 200 的正數：{ov}")
    bt = tr.get("block_text")
    if bt is not None and (not isinstance(bt, str) or not bt.strip()):
        errs.append(f"{where}.block_text 不可為空")
    return errs


def check(pol, mine=None, *, t3=None):
    """兩層政策的跨欄位檢查，回傳問題清單。"""
    errors = []
    classes = pol.get("model_classes") or {}
    levels = pol.get("levels") or {}
    for key in ("model_classes", "tasks", "levels", "escalation", "channels", "visibility", "antigravity_turns", "usage_signal", "trials", "log"):
        if key not in pol:
            errors.append(f"共用層少了 {key}")
    for old, rule in (pol.get("model_upgrades") or {}).items():
        new = rule.get("successor") if isinstance(rule, dict) else None
        if (old not in classes or not isinstance(new, str) or new not in classes or old == new
                or classes[old]["driver"] != classes[new]["driver"]):
            errors.append(f"model_upgrades.{old} 需指定同供應商的另一個有效類別")
    susp = pol.get("account_suspension")
    if susp is not None and (not isinstance(susp, dict) or susp.get("infra_issue") not in INFRA_ISSUES):
        errors.append(f"account_suspension.infra_issue 要是 --infra 可選的值 {INFRA_ISSUES} 之一")
    rcb = pol.get("review_circuit_breaker")
    if rcb is not None:
        if not isinstance(rcb, dict):
            errors.append("review_circuit_breaker 要是對照表")
        else:
            mr = rcb.get("max_rounds")
            if not isinstance(mr, int) or isinstance(mr, bool) or mr < 1 or mr > 10:
                errors.append(f"review_circuit_breaker.max_rounds 要是 1 到 10 的整數：{mr}")
            pr = rcb.get("prompt_rule")
            if not isinstance(pr, str) or not pr.strip():
                errors.append("review_circuit_breaker.prompt_rule 不可為空")
            fam = rcb.get("final_round_auto_merge")
            if fam is not None and (not isinstance(fam, str) or not fam.strip()):
                errors.append("review_circuit_breaker.final_round_auto_merge 若提供則不可為空")
    if "log" in pol:
        log_cfg = pol.get("log")
        fields = (log_cfg or {}).get("fields") if isinstance(log_cfg, dict) else None
        if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            errors.append("log.fields 要是欄位名稱清單")
        else:
            expected_fields = set(LOG_FIELDS)
            valid_task = next(
                (tk for tk, tv in (pol.get("tasks") or {}).items()
                 if isinstance(tv, dict) and tv.get("level") in levels),
                None,
            )
            valid_cls = next(
                (ck for ck, cv in classes.items()
                 if isinstance(cv, dict) and cv.get("model") and cv.get("default_thinking") in THINKING
                 and THINKING.index(cv["default_thinking"]) <= THINKING.index(cv.get("max_thinking", "max")
                 if cv.get("max_thinking") in THINKING else "max")),
                None,
            )
            if valid_task and valid_cls:
                try:
                    sample_rec = make_record(
                        pol,
                        argparse.Namespace(
                            task=valid_task, cls=valid_cls,
                            thinking=classes[valid_cls]["default_thinking"],
                            verdict="pass", first_pass=None, retries=0, escalations=0,
                            final_class=None, channel="native", instance=None,
                            level=None, project="p", control=False, note=None,
                        ),
                        "v", "default", "p", datetime(2026, 11, 29, tzinfo=UTC),
                    )
                    expected_fields = set(sample_rec.keys())
                except SystemExit:
                    pass
            f_set = set(fields)
            if len(fields) != len(f_set):
                errors.append(f"log.fields 有重複欄位：{sorted(f for f in f_set if fields.count(f) > 1)}")
            if f_set != expected_fields:
                errors.append(
                    f"log.fields 和 make_record 實際欄位對不上：政策多了 {sorted(f_set - expected_fields)}，"
                    f"少了 {sorted(expected_fields - f_set)}"
                )
    turns = pol.get("antigravity_turns") or {}
    if "antigravity_turns" in pol:
        if len(turns.get("brief") or []) != 4:
            errors.append("antigravity_turns.brief 要列四件事（交付檔、完成標記、10 行內的回覆、伺服器背景啟動）")
        for k in ("verify", "failed_15min"):
            if not turns.get(k):
                errors.append(f"antigravity_turns 少了 {k}")
    vis = pol.get("visibility") or {}
    modes = vis.get("modes") or {}
    if "visibility" in pol:
        if set(modes) != set(VISIBILITY):
            errors.append(f"visibility.modes 要剛好是 {list(VISIBILITY)}：{sorted(modes)}")
        if vis.get("default") not in VISIBILITY:
            errors.append(f"visibility.default 要是 {list(VISIBILITY)} 之一：{vis.get('default')}")
        for m, spec in modes.items():
            chs = [(c or {}).get("channel") for c in ((spec or {}).get("channels") or [])]
            if not chs or any(c not in CHANNELS for c in chs):
                errors.append(f"visibility.modes.{m}.channels 要列存在的管道：{chs}")
            if not (spec or {}).get("fallback"):
                errors.append(f"visibility.modes.{m} 少了 fallback（這個偏好的管道用不了時怎麼退）")
        if "agy_cli" in [(c or {}).get("channel") for c in ((modes.get("visible") or {}).get("channels") or [])]:
            errors.append("visibility.modes.visible.channels 不能有 agy_cli（T3 看不到）")
    chans = set(pol.get("channels") or {})
    if "channels" in pol and chans != set(CHANNELS):
        errors.append(f"channels 和 dispatch.py 的 CHANNELS 對不上：政策多了 {sorted(chans - set(CHANNELS))}，"
                      f"少了 {sorted(set(CHANNELS) - chans)}")
    sob = pol.get("second_opinion_burn")
    if sob is not None:
        if not isinstance(sob, dict):
            errors.append("second_opinion_burn 要是對照表")
        else:
            if not isinstance(sob.get("within_hours"), (int, float)) or not 0 < sob["within_hours"] <= 168:
                errors.append(f"second_opinion_burn.within_hours 要是 1 到 168 的小時數：{sob.get('within_hours')}")
            if not isinstance(sob.get("min_weekly_remaining_pct"), (int, float)) or not 0 <= sob["min_weekly_remaining_pct"] <= 100:
                errors.append(f"second_opinion_burn.min_weekly_remaining_pct 要是 0 到 100：{sob.get('min_weekly_remaining_pct')}")
            for a, rv in (sob.get("same_vendor") or {}).items():
                rc = (rv or {}).get("class")
                if a not in classes or rc not in classes:
                    errors.append(f"second_opinion_burn.same_vendor.{a}：模型類別不存在（{a} → {rc}）")
                    continue
                if rc == a or classes[rc].get("model") == classes[a].get("model"):
                    errors.append(f"second_opinion_burn.same_vendor.{a}：審查者跟作者同一個模型，同一個模型不能審自己")
                if classes[rc].get("driver") != classes[a].get("driver"):
                    errors.append(f"second_opinion_burn.same_vendor.{a}：改判要同一家，{rc} 是別家")
                if (rv or {}).get("thinking") not in THINKING:
                    errors.append(f"second_opinion_burn.same_vendor.{a}：thinking 要是 {THINKING} 之一")
                elif rv["thinking"] in MANUAL_ONLY_THINKING:
                    errors.append(f"second_opinion_burn.same_vendor.{a}：{rv['thinking']} 只在使用者明確指定時用，不能寫進自動改判")
    for lv_name, lv in levels.items():
        for kind in ("prework", "route", "second_opinion"):
            for o in (lv or {}).get(kind) or []:
                if o.get("usage_gate") not in (None, "below_threshold"):
                    errors.append(f"levels.{lv_name}.{kind}：usage_gate 只能是 below_threshold：{o.get('usage_gate')}")
    missing_duties = sorted(set(pol.get("tasks") or {}) - set(TASK_DUTY_MAP))
    if missing_duties:
        errors.append(f"tasks 缺少 28 格職務映射（TASK_DUTY_MAP）：{'、'.join(missing_duties)}")
    probes = pol.get("probe_classes") or {}
    if not isinstance(probes, dict) or not all(isinstance(v, dict) for v in probes.values()):
        errors.append("probe_classes 要是模型類別對照表")
        probes = {}
    for name, c in classes.items():
        if name in probes or probe_only(pol, c.get("driver"), c.get("model")):
            errors.append(f"{name} 只開放探測，不得同時列入 model_classes")
    all_classes = classes | probes
    for name, c in all_classes.items():
        for k in ("model", "driver", "default_thinking", "max_thinking"):
            if k not in c:
                errors.append(f"model_classes.{name} 少了 {k}")
        for k in ("default_thinking", "max_thinking"):
            if k in c and c[k] not in THINKING:
                errors.append(f"model_classes.{name}.{k} 不是 {THINKING} 之一：{c[k]}")
        if "opt_in" in c and not isinstance(c["opt_in"], bool):
            errors.append(f"model_classes.{name}.opt_in 要是 true 或 false：{c['opt_in']}")
        opts = c.get("options")
        if opts is not None and (not isinstance(opts, dict)
                                 or any(not isinstance(v, (str, int, float, bool)) for v in opts.values())):
            errors.append(f"model_classes.{name}.options 要是 {{選項 id: 值}} 的對照表：{opts}")
        for k, v in (REQUIRED_CLASS_OPTIONS.get(c.get("driver")) or {}).items():
            if not isinstance(opts, dict) or opts.get(k) != v:
                errors.append(f"model_classes.{name}：{c.get('driver')} 的類別要在 options 顯式寫 {k}: {v}（T3 預設值會多耗額度）")
    for task, t in (pol.get("tasks") or {}).items():
        if t.get("level") not in levels:
            errors.append(f"tasks.{task} 的級別不存在：{t.get('level')}")
    for level in levels:
        if not levels[level].get("route"):
            errors.append(f"levels.{level} 沒有 route")
        for i, o in enumerate(options(pol, level)):
            where = f"levels.{level} 第 {i + 1} 個選項"
            c = classes.get(o.get("class"))
            if c is None:
                if o.get("class") in probes:
                    errors.append(f"{where}：{o['class']} 只開放探測")
                    continue
                errors.append(f"{where}：模型類別不存在：{o.get('class')}")
                continue
            th = o.get("thinking")
            if th not in THINKING:
                errors.append(f"{where}：thinking 要寫明（{THINKING} 之一），不要靠預設值：{th}")
            elif THINKING.index(th) > THINKING.index(c.get("max_thinking", "max")):
                errors.append(f"{where}：{o['class']} 的 thinking 最高 {c['max_thinking']}，寫了 {th}")
            elif th in (c.get("forbid_thinking") or []):
                errors.append(f"{where}：{o['class']} 禁用 thinking {th}")
            elif th in MANUAL_ONLY_THINKING:
                errors.append(f"{where}：{th} 只在使用者明確指定時用，不能當路由預設")
            for task in o.get("tasks") or []:
                if task not in (pol.get("tasks") or {}):
                    errors.append(f"{where}：tasks 裡的任務類型不存在：{task}")
            if o.get("trial") and o["trial"] not in (pol.get("trials") or {}):
                errors.append(f"{where}：試行不存在：{o['trial']}")
            fb = o.get("fallback_for")
            if fb is not None and (fb not in classes or fb == o.get("class")):
                errors.append(f"{where}：fallback_for 要寫另一個存在的模型類別：{fb}")
            af = o.get("author_families")
            if af is not None and (not isinstance(af, list) or any(f not in set(FAMILY_ALIASES.values()) for f in af)):
                errors.append(f"{where}：author_families 要是 {sorted(set(FAMILY_ALIASES.values()))} 組成的清單：{af}")
    for name, tr in (pol.get("trials") or {}).items():
        tr = tr or {}
        if tr.get("kind") == "effort":
            errors += check_effort_trial(name, tr, classes, levels)
            continue
        if tr.get("kind") == "brief_block":
            errors += check_brief_block_trial(name, tr, pol.get("tasks") or {})
            continue
        for k in ("class", "baseline", "min_samples", "max_gap_pp"):
            if k not in tr:
                errors.append(f"trials.{name} 少了 {k}")
        for k in ("class", "baseline"):
            vals = tr.get(k) if isinstance(tr.get(k), list) and k == "class" else [tr.get(k)]
            for v in vals:
                if v and v not in classes:
                    errors.append(f"trials.{name}.{k} 的模型類別不存在：{v}")
        if any(g not in TRIAL_GROUP_KEYS for g in (tr.get("group_by") or [])):
            errors.append(f"trials.{name}.group_by 只能用 {list(TRIAL_GROUP_KEYS)}：{tr.get('group_by')}")
        if "require_tag" in tr and not isinstance(tr["require_tag"], bool):
            errors.append(f"trials.{name}.require_tag 要是 true 或 false：{tr['require_tag']}")
        if tr.get("require_tag") and not any(o.get("trial") == name for lv in levels.values() for o in (lv or {}).get("route") or []):
            errors.append(f"trials.{name}.require_tag：沒有任何路由選項標 trial: {name}，brief 帶不出標記")
    esc_edges = {}
    for i, e in enumerate(pol.get("escalation") or []):
        for k in ("from", "to"):
            raw = e.get(k)
            v = raw.get("class") if isinstance(raw, dict) else raw
            allowed_special = ("level", "higher", "stop") if k == "to" else ("level", "higher")
            if v not in classes and v not in allowed_special and v not in levels:
                errors.append(f"escalation 第 {i + 1} 條的 {k} 不認得：{v}")
            if isinstance(raw, dict) and "levels" in raw:
                for lv_name in raw.get("levels") or []:
                    if lv_name not in levels:
                        errors.append(f"escalation 第 {i + 1} 條的 {k}.levels 不認得：{lv_name}")
        esc_to = e.get("to")
        to_th = (esc_to.get("thinking") if isinstance(esc_to, dict) else None) or e.get("thinking")
        if to_th in MANUAL_ONLY_THINKING:
            errors.append(f"escalation 第 {i + 1} 條升到 {to_th}：max、ultra 只在使用者明確指定時用，不能寫進升級鏈")
        if not e.get("once"):
            f_raw, t_raw = e.get("from"), e.get("to")
            fc = f_raw.get("class") if isinstance(f_raw, dict) else f_raw
            tc = t_raw.get("class") if isinstance(t_raw, dict) else t_raw
            f_th = f_raw.get("thinking") if isinstance(f_raw, dict) else None
            t_th = (t_raw.get("thinking") if isinstance(t_raw, dict) else None) or e.get("thinking")
            if fc in classes and tc in classes:
                src_ths = [f_th] if f_th in THINKING else [th for th in THINKING if th not in (classes[fc].get("forbid_thinking") or []) and THINKING.index(th) <= THINKING.index(classes[fc].get("max_thinking", "max"))]
                for sth in src_ths:
                    dth = sth if t_th == "same" else (t_th if t_th in THINKING else classes[tc].get("default_thinking", "medium"))
                    if (fc, sth) != (tc, dth):
                        esc_edges.setdefault((fc, sth), set()).add((tc, dth))
            elif fc in levels and tc in levels:
                for r_opt in (levels[fc].get("route") or []):
                    for t_opt in (levels[tc].get("route") or []):
                        if r_opt.get("class") in classes and t_opt.get("class") in classes:
                            u = (r_opt["class"], r_opt.get("thinking"))
                            v_node = (t_opt["class"], t_opt.get("thinking"))
                            if u != v_node:
                                esc_edges.setdefault(u, set()).add(v_node)
    visiting, visited = set(), set()

    def _has_cycle(node):
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in esc_edges.get(node, ()):
            if _has_cycle(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    if any(_has_cycle(n) for n in list(esc_edges)):
        errors.append("escalation 升級鏈出現無 once 限制的循環")
    if mine is not None:
        if not isinstance(mine, dict):
            errors.append("個人層設定頂層要是對照表")
            return errors
        import accounts

        def _validate_inst_spec(where_prefix: str, inst_id: str, raw_sp, def_owner_val):
            if not isinstance(raw_sp, dict):
                errors.append(f"個人層 {where_prefix}.{inst_id} 要是對照表")
                return
            if "usage_scope" in raw_sp and raw_sp.get("usage_scope") is not None and (
                not isinstance(raw_sp.get("usage_scope"), str) or raw_sp.get("usage_scope") not in accounts.SCOPES
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.usage_scope 要是 {list(accounts.SCOPES)} 之一：{raw_sp.get('usage_scope')}")
            if "tos_ack" in raw_sp and raw_sp.get("tos_ack") is not None and (
                not isinstance(raw_sp.get("tos_ack"), str) or not raw_sp["tos_ack"].strip()
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.tos_ack 要是非空字串：{raw_sp.get('tos_ack')!r}")
            if "auto_api_key" in raw_sp and raw_sp.get("auto_api_key") is not None and not isinstance(raw_sp.get("auto_api_key"), bool):
                errors.append(f"個人層 {where_prefix}.{inst_id}.auto_api_key 要是 true 或 false：{raw_sp.get('auto_api_key')!r}")
            if "owner" in raw_sp and raw_sp.get("owner") is not None and (
                not isinstance(raw_sp.get("owner"), str) or not raw_sp["owner"].strip()
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.owner 要是非空字串：{raw_sp.get('owner')!r}")
            t3_drv = (((t3 or {}).get(inst_id) or {}).get("driver") if isinstance(t3, dict) else None)
            eff_drv = raw_sp.get("driver") or t3_drv or (inst_id if inst_id in accounts.PRIMARY_DRIVERS else None)
            is_agy = eff_drv == "antigravity" or str(inst_id) == "antigravity"
            if is_agy and raw_sp.get("usage_scope") in ("auto_dispatch", "fallback_only"):
                eff_own = raw_sp.get("owner") if "owner" in raw_sp else def_owner_val
                if eff_own != "self":
                    errors.append(f"個人層 {where_prefix}.{inst_id}：Antigravity 設為自動派工時必須登記 owner: self")
            if "access_ends" in raw_sp and raw_sp.get("access_ends") is not None and (
                not isinstance(raw_sp.get("access_ends"), str)
                or not raw_sp["access_ends"].strip()
                or accounts.access_end(raw_sp) is None
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.access_ends 要是含時區的 ISO 8601 時刻：{raw_sp.get('access_ends')!r}")
            if raw_sp.get("codex_priority_until") is not None and (
                eff_drv != "codex" or priority_deadline(raw_sp) is None
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.codex_priority_until 僅限 Codex，需含時區")
            allowed_probes = raw_sp.get("probe_classes", [])
            if not isinstance(allowed_probes, list) or any(
                not isinstance(k, str) or k not in all_classes or all_classes[k].get("driver") != eff_drv
                for k in allowed_probes
            ):
                errors.append(f"個人層 {where_prefix}.{inst_id}.probe_classes 需列出同供應商的有效類別")
            if "classes" in raw_sp and raw_sp.get("classes") is not None:
                c_val = raw_sp.get("classes")
                if not isinstance(c_val, list):
                    errors.append(f"個人層 {where_prefix}.{inst_id}.classes 要是模型類別清單：{c_val!r}")
                else:
                    for cls in c_val:
                        if isinstance(cls, str) and cls in probes:
                            errors.append(f"個人層 {where_prefix}.{inst_id}：{cls} 只能登記在 probe_classes")
                        elif not is_valid_model_class(pol, cls):
                            errors.append(f"個人層 {where_prefix}.{inst_id}：模型類別不存在：{cls}")
                        elif eff_drv and cls in classes and classes[cls].get("driver") != eff_drv:
                            errors.append(f"個人層 {where_prefix}.{inst_id}：{cls} 要用 {classes[cls]['driver']} 的實例，這個是 {eff_drv}")

        def_own_chk = mine.get("default_owner") if mine.get("default_owner") is not None else mine.get("owner")
        raw_insts_sec = mine.get("instances")
        if raw_insts_sec is not None:
            if not isinstance(raw_insts_sec, dict):
                errors.append("個人層 instances 要是對照表")
            else:
                for inst, spec in raw_insts_sec.items():
                    _validate_inst_spec("instances", str(inst), {} if spec is None else spec, def_own_chk)
        opt = mine.get("opt_in_classes")
        if opt is not None:
            if not isinstance(opt, list):
                errors.append("個人層 opt_in_classes 要是模型類別清單，例如 [claude-fable]")
            else:
                for cls in opt:
                    if not isinstance(cls, str) or cls not in classes:
                        errors.append(f"個人層 opt_in_classes：模型類別不存在：{cls}")
                    elif not classes[cls].get("opt_in"):
                        errors.append(f"個人層 opt_in_classes：{cls} 不是選配類別，不用宣告")
        if "visibility" in mine and (not isinstance(mine.get("visibility"), str) or mine.get("visibility") not in VISIBILITY):
            errors.append(f"個人層 visibility 要是 {list(VISIBILITY)} 之一：{mine.get('visibility')}")
        per_forbid = mine.get("forbid_thinking")
        if per_forbid is not None:
            if not isinstance(per_forbid, dict):
                errors.append("個人層 forbid_thinking 要是對照表（{模型類別或 gemini: [思考程度…]}），例如 {gemini: [low, medium]}")
            else:
                for k, ths in per_forbid.items():
                    if not isinstance(k, str) or (k not in classes and k not in FORBID_FAMILY_KEYS and not is_auto_class_key(k)):
                        errors.append(f"個人層 forbid_thinking 的鍵要是模型類別、auto:<模型> 或家族鍵 {'、'.join(FORBID_FAMILY_KEYS)}：{k}")
                    elif not isinstance(ths, list) or any(not isinstance(t, str) or t not in THINKING for t in ths):
                        errors.append(f"個人層 forbid_thinking.{k} 要是 {THINKING} 組成的清單：{ths}")
        et = mine.get("effort_trials")
        if et is not None:
            trials = pol.get("trials") or {}
            if not isinstance(et, list):
                errors.append("個人層 effort_trials 要是降檔閘名稱清單，例如 [effort-opus-high-vs-xhigh]")
            else:
                for tname in et:
                    tr = trials.get(tname) if isinstance(tname, str) else None
                    if not isinstance(tr, dict) or tr.get("kind") != "effort":
                        errors.append(f"個人層 effort_trials：共用層 trials 沒有這個降檔閘（kind: effort）：{tname}")
                        continue
                    bad_th = [t for t in (tr.get("arm"), tr.get("baseline"))
                              if tr.get("class") in classes and t in forbidden_thinking(pol, tr["class"], mine)]
                    if bad_th:
                        errors.append(f"個人層 effort_trials：{tname} 的檔位 {'、'.join(bad_th)} 被你的 forbid_thinking 禁用")
        bt_list = mine.get("brief_trials")
        if bt_list is not None:
            trials = pol.get("trials") or {}
            if not isinstance(bt_list, list):
                errors.append("個人層 brief_trials 要是深化區塊試行名稱清單，例如 [ambitious-brief]")
            else:
                for tname in bt_list:
                    tr = trials.get(tname) if isinstance(tname, str) else None
                    if not isinstance(tr, dict) or tr.get("kind") != "brief_block":
                        errors.append(f"個人層 brief_trials：共用層 trials 沒有這個深化區塊試行（kind: brief_block）：{tname}")
        if mine.get("pins") is not None:
            import accounts
            import routing_compiler
            repo_data = Path(__file__).resolve().parents[2] / "data"
            terms_doc = accounts.load_terms(repo_data) if repo_data.is_dir() else None
            priors_doc = routing_compiler.load_priors(repo_data) if repo_data.is_dir() else None
            errors.extend(routing_compiler.validate_pins(pol, mine, terms=terms_doc, priors=priors_doc))
        overrides = mine.get("effort_overrides")
        if overrides is not None:
            if not isinstance(overrides, dict):
                errors.append("個人層 effort_overrides 要是對照表（{模型類別或級別: 思考程度}）")
            else:
                for k, th in overrides.items():
                    # 鍵可以是「模型類別」「級別」或「級別.模型類別」（effective_thinking 依序查 級別.類別 → 級別 → 類別）
                    lvl, cname = str(k).split(".", 1) if "." in str(k) else (None, k)
                    if not isinstance(k, str):
                        errors.append(f"個人層 effort_overrides 的鍵不是模型類別也不是級別：{k}")
                    elif lvl is not None and (lvl not in levels or cname not in classes):
                        errors.append(f"個人層 effort_overrides 的鍵要是「級別.模型類別」：{k}")
                    elif lvl is None and k not in classes and k not in levels:
                        errors.append(f"個人層 effort_overrides 的鍵不是模型類別也不是級別：{k}")
                    elif not isinstance(th, str) or th not in THINKING:
                        errors.append(f"個人層 effort_overrides.{k} 要是 {THINKING} 之一：{th}")
                    elif cname in classes:
                        if THINKING.index(th) > THINKING.index(classes[cname].get("max_thinking", "max")):
                            errors.append(f"個人層 effort_overrides.{k} 超過上限 {classes[cname].get('max_thinking')}：{th}")
                        elif th in forbidden_thinking(pol, cname, mine):
                            errors.append(f"個人層 effort_overrides.{k} 禁用 {th}")
        import account_pool
        for key, allowed in (("thinking_preference", account_pool.THINKING_PREFS),
                             ("on_exhausted", account_pool.ON_EXHAUSTED_MODES),
                             ("account_strategy", account_pool.ACCOUNT_STRATEGIES),
                             ("notify", account_pool.NOTIFY_MODES)):
            if key in mine and (not isinstance(mine.get(key), str) or mine.get(key) not in allowed):
                errors.append(f"個人層 {key} 要是 {list(allowed)} 之一：{mine.get(key)}")
        if "instances_source" in mine and (
            not isinstance(mine.get("instances_source"), str) or mine.get("instances_source") not in INSTANCES_SOURCES
        ):
            errors.append(f"個人層 instances_source 要是 {list(INSTANCES_SOURCES)} 之一：{mine.get('instances_source')}")
        if "weekly_benchmark_refresh" in mine and not isinstance(mine.get("weekly_benchmark_refresh"), bool):
            errors.append(f"個人層 weekly_benchmark_refresh 要是 true 或 false：{mine.get('weekly_benchmark_refresh')}")
        if "default_auto_api_key" in mine and not isinstance(mine.get("default_auto_api_key"), bool):
            errors.append(f"個人層 default_auto_api_key 要是 true 或 false：{mine.get('default_auto_api_key')}")
        for dkey in ("default_owner", "default_tos_ack"):
            if dkey in mine and mine.get(dkey) is not None and (not isinstance(mine.get(dkey), str) or not mine[dkey].strip()):
                errors.append(f"個人層 {dkey} 要是非空字串：{mine.get(dkey)!r}")
        iov = mine.get("instance_overrides")
        if iov is not None:
            if not isinstance(iov, dict):
                errors.append("個人層 instance_overrides 要是對照表")
            else:
                for inst, spec in iov.items():
                    _validate_inst_spec("instance_overrides", str(inst), spec, def_own_chk)
    return errors


def visibility(pol, mine=None):
    """這個使用者派給 Antigravity 時的偏好與對應管道：個人層的 visibility，沒寫用共用層的預設。"""
    vis = pol.get("visibility") or {}
    mode = (mine or {}).get("visibility") or vis.get("default") or "visible"
    spec = (vis.get("modes") or {}).get(mode) or {}
    return {"mode": mode, "source": "profile" if (mine or {}).get("visibility") else "default",
            "desc": spec.get("desc", ""), "channels": list(spec.get("channels") or []),
            "fallback": re.sub(r"(?<=[，。；：、（）])\s+", "", " ".join(str(spec.get("fallback", "")).split()))}


def opt_in_parent_class(pol, cls_or_model: str | None) -> str | None:
    """回傳指定類別或模型代號所屬之政策 opt_in 基礎類別名（如 claude-fable-6 / auto:claude-fable-6 -> 'claude-fable'）；
    不屬於任何 opt_in 家族時回傳 None（R1 B2：選配家族繼承）。"""
    if not isinstance(cls_or_model, str) or not cls_or_model.strip() or not isinstance(pol, dict):
        return None
    mc = pol.get("model_classes") or {}
    key = cls_or_model.strip()
    if key in mc and isinstance(mc[key], dict):
        if mc[key].get("opt_in"):
            return str(mc[key].get("opt_in_family") or key)
        target_model = str(mc[key].get("model") or "")
    elif key.startswith("auto:"):
        target_model = key.removeprefix("auto:")
    else:
        target_model = key
    if not target_model:
        return None
    import accounts

    t_norm = accounts.norm(target_model)
    t_parsed = accounts.parse_model_series_version(t_norm)
    t_series = t_parsed[0] if t_parsed else None
    for base_cls, cfg in mc.items():
        if not isinstance(cfg, dict) or not cfg.get("opt_in") or base_cls.startswith("auto:"):
            continue
        base_m = accounts.norm(str(cfg.get("model") or ""))
        if not base_m:
            continue
        if t_norm == base_m or t_norm == base_cls.lower() or t_norm.startswith(f"{base_cls.lower()}-"):
            return str(base_cls)
        b_parsed = accounts.parse_model_series_version(base_m)
        if t_series and b_parsed and t_series == b_parsed[0]:
            return str(base_cls)
    return None


AUTO_ELIGIBLE_INSTANCE_SCOPES = ("auto_dispatch", "fallback_only")


def is_auto_eligible_scope(scope) -> bool:
    """判斷實例 usage_scope 是否允許參與自動派工（None 代表未顯式限制，排除 manual_only 與任何非法值）。"""
    return scope is None or (isinstance(scope, str) and scope in AUTO_ELIGIBLE_INSTANCE_SCOPES)


def is_valid_model_class(pol, cls, *, driver=None) -> bool:
    """判斷單一模型類別名稱是否合法（非空白字串、已登錄於有效 pol.model_classes，且若已知實例 driver 則須相符）。"""
    if not isinstance(cls, str) or not cls.strip() or cls != cls.strip():
        return False
    mc = ((pol or {}).get("model_classes") or {}) if isinstance(pol, dict) else {}
    if cls not in mc:
        return False
    spec = mc.get(cls)
    if not isinstance(spec, dict):
        return False
    return not (driver and spec.get("driver") and spec.get("driver") != driver)


def validated_instance_classes(pol, raw_classes, *, driver=None) -> list[str]:
    """驗證實例 classes 清單：須為非空 list/tuple 且『所有元素』皆通過 is_valid_model_class；
    含任何空白、未知、非字串／不可雜湊或跨 driver 錯配元素時，整組 fail-closed 回傳 []。"""
    if not isinstance(raw_classes, (list, tuple)) or not raw_classes:
        return []
    out: list[str] = []
    for c in raw_classes:
        if not is_valid_model_class(pol, c, driver=driver):
            return []
        out.append(c)
    return out


def validated_opt_in_classes(pol, raw_opt) -> tuple[str, ...]:
    """驗證個人層 opt_in_classes 清單：須為非空 list/tuple 且全部元素皆為 pol.model_classes 中 opt_in: true 之合法字串類別；
    含任何非字串／不可雜湊、不存在或非選配元素時，整組 fail-closed 回傳 ()。"""
    if not isinstance(raw_opt, (list, tuple)) or not raw_opt:
        return ()
    mc = ((pol or {}).get("model_classes") or {}) if isinstance(pol, dict) else {}
    out: list[str] = []
    for c in raw_opt:
        if not isinstance(c, str) or not c.strip() or c != c.strip():
            return ()
        if mc and (c not in mc or not isinstance(mc[c], dict) or not mc[c].get("opt_in")):
            return ()
        out.append(c)
    return tuple(out)


def opted_in(pol, mine, cls):
    """選配類別（opt_in: true，含同家族後繼如 auto:claude-fable-6）：個人層 opt_in_classes 有列、
    或非 manual_only 可自動派實例的有效 classes 宣告它（或其選配家族基礎類別），才算這個人有；一般類別一律算有。"""
    cls_cfg = ((pol or {}).get("model_classes") or {}).get(cls) or {}
    parent = opt_in_parent_class(pol, cls)
    if not cls_cfg.get("opt_in") and parent is None:
        return True
    mine = mine or {}
    valid_tags = {cls} | ({parent} if parent else set())
    if valid_tags & set(validated_opt_in_classes(pol, mine.get("opt_in_classes"))):
        return True
    insts = (mine.get("instances") if isinstance(mine.get("instances"), dict) else {}) or {}
    for spec in insts.values():
        if not isinstance(spec, dict) or not is_auto_eligible_scope(spec.get("usage_scope")):
            continue
        valid_c = set(validated_instance_classes(pol, spec.get("classes"), driver=spec.get("driver")))
        if valid_tags & valid_c:
            return True
    return False


def _current_native_config_dir(ag_drv: str) -> Path | None:
    """回傳當前行程執行 native 子代理時實際綁定之本機設定目錄（供多目錄分帳時識別哪個自訂實例對應 native）。"""
    import homes

    if ag_drv == "claudeAgent":
        raw = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(raw).expanduser() if (isinstance(raw, str) and raw.strip()) else (homes.HOME / ".claude")
        return base.resolve(strict=False)
    if ag_drv == "codex":
        raw = os.environ.get("CODEX_HOME")
        base = Path(raw).expanduser() if (isinstance(raw, str) and raw.strip()) else (homes.HOME / ".codex")
        return base.resolve(strict=False)
    return None


def _native_opt_in_allowed(pol, mine, cls, ag_drv) -> bool:
    """確認選配類別（或其後繼）是否允許走同供應商 native：
    1. opted_in(pol, mine, cls) 必須為 True；非選配類別或個人層已設全域 opt_in_classes 授權者直接允許；
    2. 個人層未設全域 opt_in_classes 時：
       - 若 mine.instances 明列預設主實例 ID（如 claudeAgent），以該主實例為準；
       - 否則若同供應商所有具非空有效 classes 之可自動派實例皆已授權該選配家族，允許 native；
       - 若同供應商實例間選配授權不一致：有配置獨立 config_dir 時僅在對應當前行程本機目錄（或未填 config_dir）之主實例已授權時放行；
         均未配置 config_dir 時以第一個同 driver 實例作為本機主實例（避免 YAML 字母排序讓外部 config_dir 副帳號擴散至 native）。"""
    if not opted_in(pol, mine, cls):
        return False
    cls_cfg = ((pol or {}).get("model_classes") or {}).get(cls) or {}
    parent = opt_in_parent_class(pol, cls)
    if not cls_cfg.get("opt_in") and parent is None:
        return True
    mine = mine or {}
    valid_tags = {cls} | ({parent} if parent else set())
    if valid_tags & set(validated_opt_in_classes(pol, mine.get("opt_in_classes"))):
        return True
    insts = (mine.get("instances") if isinstance(mine.get("instances"), dict) else {}) or {}
    if not ag_drv:
        return True
    if ag_drv in insts:
        primary_spec = insts.get(ag_drv)
        if not isinstance(primary_spec, dict) or not is_auto_eligible_scope(primary_spec.get("usage_scope")):
            return False
        primary_cls = set(
            validated_instance_classes(pol, primary_spec.get("classes"), driver=primary_spec.get("driver") or ag_drv)
        )
        return bool(valid_tags & primary_cls)

    drv_specs = [sp for sp in insts.values() if isinstance(sp, dict) and sp.get("driver") == ag_drv]
    if not drv_specs:
        return True
    auto_cls_sets = [
        set(validated_instance_classes(pol, sp.get("classes"), driver=ag_drv))
        for sp in drv_specs
        if is_auto_eligible_scope(sp.get("usage_scope"))
    ]
    nonempty_auto = [vc for vc in auto_cls_sets if vc]
    if nonempty_auto and all(bool(valid_tags & vc) for vc in nonempty_auto):
        return True

    any_has_cdir = any(isinstance(sp.get("config_dir"), str) and sp["config_dir"].strip() for sp in drv_specs)
    if any_has_cdir:
        native_dir = _current_native_config_dir(ag_drv)
        native_norm = os.path.normcase(str(native_dir)) if native_dir is not None else None
        primary_spec = None
        for sp in drv_specs:
            raw_cd = sp.get("config_dir")
            if not (isinstance(raw_cd, str) and raw_cd.strip()):
                primary_spec = sp
                break
            if native_norm is not None:
                cand_norm = os.path.normcase(str(Path(raw_cd.strip()).expanduser().resolve(strict=False)))
                if cand_norm == native_norm:
                    primary_spec = sp
                    break
        if primary_spec is None:
            return False
    else:
        primary_spec = drv_specs[0]

    if not is_auto_eligible_scope(primary_spec.get("usage_scope")):
        return False
    primary_cls = set(validated_instance_classes(pol, primary_spec.get("classes"), driver=ag_drv))
    return bool(valid_tags & primary_cls)


GEMINI_FAMILY = "gemini"  # 個人層 forbid_thinking 的家族鍵：model 以 gemini- 開頭的類別（含之後新增的）
CODEX_FAMILY = "codex"    # 2026-11-30：GPT（driver codex 或 model 以 gpt- 開頭）的家族鍵
FORBID_FAMILY_KEYS = (GEMINI_FAMILY, CODEX_FAMILY)
AUTO_CLASS_KEY_RE = re.compile(r"\Aauto:[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")
# brief --author-class 可以直接寫家族名：claude、gemini、codex（gpt 是 codex 的別名）
FAMILY_ALIASES = {"claude": "claude", "gemini": "gemini", "codex": "codex", "gpt": "codex"}


def is_auto_class_key(key):
    """判斷是否為編譯器自動發現之模型類別鍵（auto:<slug>）。"""
    return isinstance(key, str) and bool(AUTO_CLASS_KEY_RE.match(key))


def class_family(cls_spec):
    """模型類別屬於哪一家：看模型代號（antigravity-opus 跑的是 Claude 的模型，算 claude）；GPT 算 codex。"""
    c = cls_spec or {}
    model = str(c.get("model", ""))
    if model.startswith("claude-"):
        return "claude"
    if model.startswith("gemini-"):
        return "gemini"
    if model.startswith("gpt-") or c.get("driver") == "codex":
        return "codex"
    return c.get("driver")


def thinking_option(driver):
    """派送時思考參數的名字（delegate_task 的 target.options、t3_thread_launch 的 modelSelection.options 的 id）。"""
    return THINKING_OPTION.get(driver, "thought_level")


def forbidden_thinking(pol, cls_name, mine=None, *, driver=None):
    """這個類別禁用的思考程度：共用層 model_classes.<類別>.forbid_thinking 加上個人層 forbid_thinking。
    個人層寫法（2026-11-29 起共用層不再替 Gemini 禁用 low、medium，由每個人自己選）：
    forbid_thinking: {gemini: [low, medium], codex: [low], claude-sonnet: [low], auto:my-model: [medium]}，鍵是模型類別、auto:<模型> 或家族鍵 gemini、codex。"""
    cls = (pol.get("model_classes") or {}).get(cls_name) or {}
    out = set(cls.get("forbid_thinking") or [])
    per = (mine or {}).get("forbid_thinking")
    if isinstance(per, dict):
        if cls:
            fam = class_family(cls)
        elif is_auto_class_key(cls_name):
            fam = class_family({"model": cls_name.removeprefix("auto:"), "driver": driver or ""})
        else:
            fam = None
        for key, ths in per.items():
            hit = key == cls_name or (key in FORBID_FAMILY_KEYS and key == fam)
            if hit and isinstance(ths, list):
                out |= {t for t in ths if t in THINKING}
    return out


def probe_only(pol, driver, model):
    """舊計畫或 auto: 別名也不能把探測中的模型升格。"""
    import accounts
    probes = (pol or {}).get("probe_classes") or {}
    return isinstance(probes, dict) and any(
        isinstance(c, dict) and c.get("driver") == driver
        and accounts.norm(c.get("model")) == accounts.norm(model)
        for c in probes.values()
    )


def instances_for(pol, mine, cls, agent="claude"):
    """這個模型類別可以用的實例，依序。目前的 agent 跟類別同一個供應商時，原生子代理（native）排第一；
    選配類別沒宣告的不算原生子代理（避免派給方案裡沒有的模型）。
    Q20 單帳號零設定：尚未宣告該供應商外部自動派實例之 Codex／Antigravity 單帳號使用者亦自動走同供應商 native。"""
    found = []
    if cls in (pol.get("probe_classes") or {}):
        return []
    cls_spec = pol["model_classes"][cls]
    if probe_only(pol, cls_spec.get("driver"), cls_spec.get("model")):
        return []
    ag_drv = AGENT_DRIVER.get(agent)
    if cls_spec.get("driver") == ag_drv and _native_opt_in_allowed(pol, mine, cls, ag_drv):
        if cls.startswith(("claude-",)) or (ag_drv == "claudeAgent" and class_family(cls_spec) == "claude"):
            found.append("native")
        elif ag_drv in ("codex", "antigravity"):
            is_legacy_manual_dispatch = bool(
                isinstance(mine, dict) and not mine.get("_t3_live")
            )
            insts_map = (mine.get("instances") if isinstance(mine, dict) and isinstance(mine.get("instances"), dict) else {}) or {}
            explicitly_manual_drv = False
            if isinstance(mine, dict):
                for ov_sec_key in ("instance_overrides", "instances"):
                    sec = mine.get(ov_sec_key)
                    if not isinstance(sec, dict):
                        continue
                    # 在 _t3_live 下 synth_insts 的預設 manual_only 不算顯式禁止，只看使用者覆寫區或非 _t3_live 的顯式設定
                    if ov_sec_key == "instances" and mine.get("_t3_live"):
                        continue
                    if any(
                        isinstance(ov_s, dict)
                        and ov_s.get("usage_scope") == "manual_only"
                        and (ov_s.get("driver") == ag_drv or (insts_map.get(iid) or {}).get("driver") == ag_drv or iid == ag_drv)
                        for iid, ov_s in sec.items()
                    ):
                        explicitly_manual_drv = True
                        break
            same_family_native = (
                (ag_drv == "codex" and class_family(cls_spec) == "codex")
                or (ag_drv == "antigravity" and class_family(cls_spec) == "gemini")
            )
            has_configured_drv_inst = any(
                isinstance(sp, dict)
                and sp.get("driver") == ag_drv
                and is_auto_eligible_scope(sp.get("usage_scope"))
                and bool(validated_instance_classes(pol, sp.get("classes"), driver=ag_drv))
                for sp in insts_map.values()
            )
            if (
                not is_legacy_manual_dispatch
                and not explicitly_manual_drv
                and same_family_native
                and not has_configured_drv_inst
            ):
                found.append("native")
    insts_iter = ((mine or {}).get("instances") or {}) if isinstance((mine or {}).get("instances"), dict) else {}
    for inst, spec in insts_iter.items():
        if not isinstance(spec, dict) or not is_auto_eligible_scope(spec.get("usage_scope")):
            continue
        valid_c = validated_instance_classes(pol, spec.get("classes"), driver=spec.get("driver"))
        if cls in valid_c:
            found.append(inst)
    if is_auto_class_key(cls) and opted_in(pol, mine, cls) and not [x for x in found if x != "native"]:
        target_drv = cls_spec.get("driver")
        opt_parent = opt_in_parent_class(pol, cls)
        req_opt_tags: set[str] = set()
        global_opt_ok = True
        if cls_spec.get("opt_in") or opt_parent is not None:
            req_opt_tags = {cls} | ({opt_parent} if opt_parent else set())
            global_opt_ok = bool(
                req_opt_tags & set(validated_opt_in_classes(pol, (mine or {}).get("opt_in_classes")))
            )
        for inst, spec in insts_iter.items():
            if not isinstance(spec, dict) or spec.get("driver") != target_drv:
                continue
            if not is_auto_eligible_scope(spec.get("usage_scope")):
                continue
            valid_c = validated_instance_classes(pol, spec.get("classes"), driver=target_drv)
            if not valid_c:
                continue
            if req_opt_tags and not global_opt_ok and not (req_opt_tags & set(valid_c)):
                continue
            if inst not in found:
                found.append(inst)
    return found


def effective_thinking(pol, cls_name, base_thinking, level, kind, mine=None):
    """套用個人層 effort_overrides 與 thinking_preference（max_available / balanced / economy / custom）後的思考程度與原因。"""
    cls = pol["model_classes"][cls_name]
    forbid = forbidden_thinking(pol, cls_name, mine)
    top = cls.get("max_thinking", base_thinking)
    if base_thinking in forbid:
        # 政策選項的檔位被這個人禁用：往上找第一個沒禁用、不超過上限的檔位；沒有才往下找
        idx, top_i = THINKING.index(base_thinking), THINKING.index(top) if top in THINKING else len(THINKING) - 1
        alt = next((t for t in THINKING[idx + 1:top_i + 1] if t not in forbid), None) or next(
            (t for t in reversed(THINKING[:idx]) if t not in forbid), None)
        if alt:
            base_thinking, bumped = alt, f"個人層 forbid_thinking 禁用 {base_thinking}，改用 {alt}"
            th, why = effective_thinking(pol, cls_name, base_thinking, level, kind, mine)
            return th, why or bumped
    overrides = (mine or {}).get("effort_overrides")
    if isinstance(overrides, dict):
        for key in (f"{level}.{cls_name}", level, cls_name):
            ov = overrides.get(key)
            if ov in THINKING and ov not in forbid and THINKING.index(ov) <= THINKING.index(top):
                return (ov, f"effort_overrides: {key}") if ov != base_thinking else (ov, "")
    pref = (mine or {}).get("thinking_preference")
    if not pref or pref in ("balanced", "custom"):
        return base_thinking, ""
    if pref == "max_available":
        # 限定對 Antigravity 的 Gemini 模型拉到該模型能開的最高檔（Neon/Hydrogen xhigh；Carbon high）；
        # Claude 類別維持政策分級，絕不強制把 Opus / Fable 子任務拉到 max
        if (
            cls.get("driver") == "antigravity"
            and str(cls.get("model", "")).startswith("gemini-")
            and top in THINKING
            and top not in forbid
            and THINKING.index(top) > THINKING.index(base_thinking)
        ):
            return top, "thinking_preference: max_available"
        return base_thinking, ""
    if pref == "economy" and (level == "medium" or kind == "prework"):
        # 只有定案（high/higher/verify/architecture 的 route）與第二意見維持高檔；其餘降一檔且絕不碰 forbid_thinking
        idx = THINKING.index(base_thinking)
        while idx > 0 and THINKING[idx - 1] in forbid:
            idx -= 1
        if idx > 0 and THINKING[idx - 1] not in forbid:
            return THINKING[idx - 1], "thinking_preference: economy"
    return base_thinking, ""


def verified_pairs(state):
    """實測成功過的 (實例, 模型)：委派紀錄裡 verdict pass、沒有錯誤、沒有升級換類別的那幾行，加上能力矩陣 ok 的模型。
    選配類別（例如 Fable）宣告在某個實例、卻沒有這裡的紀錄時，show 標「未實測」並排到已實測的後面。"""
    import accounts
    rows, _ = read_log(log_path(state))
    out = set()
    for r in rows:
        if (r.get("verdict") == "pass" and not r.get("error_kind") and r.get("instance") and r.get("model")
                and r.get("final_class") in (None, r.get("class"))):
            out.add((r["instance"], r["model"]))
    for iid, rec in (accounts.load_matrix(state) or {}).items():
        for m, v in ((rec or {}).get("models") or {}).items():
            if isinstance(v, dict) and v.get("ok"):
                out.add((iid, m))
    return out


def resolved(pol, mine, agent="claude", judge=None, model_note=None, claude_order=None, verified=None, usage=None,
             orders=None, depleted=None, gemini_limits=None):
    """每一級的選項，加上可以用的實例；沒有實例的標 skip。
    judge（accounts.annotate 給的）：(實例, 模型) → (能不能自動派, 原因)；不能派的實例移到 blocked 並附原因。
    model_note：模型被淘汰過濾時回原因（整個選項跳過）。
    claude_order：依額度策略排好的 Claude 實例優先順序（工作包邊界挑）。
    orders：其他 driver 的同類排序，{driver: [實例…]}（例如 codex 的 weekly-first）；claude_order 等於 orders["claudeAgent"]。
      也可用類別名當 key（例如 Antigravity 依額度桶排的 {"gemini-pro": [...]}），類別 key 優先於 driver key。
    verified：verified_pairs 的結果；給了就把選配類別沒實測過的實例標 unverified、排到後面。
    usage：實例 → instance_usage 的結果；選項寫 usage_gate: below_threshold 的，已達門檻的實例移到 blocked。
    depleted：實例 → 原因（account_pool.depleted_instances）；5 小時或每週額度已見底的實例，不論選項都移到 blocked。"""
    orders = dict(orders or {})
    if claude_order:
        orders["claudeAgent"] = claude_order
    # 第二家：只算真的能派的實例（有 classes、不是只給手動）；登記了但只給手動的帳號不算有第二家
    configured_drivers = {
        (spec or {}).get("driver")
        for spec in (((mine or {}).get("instances") if isinstance((mine or {}).get("instances"), dict) else {}) or {}).values()
        if isinstance(spec, dict)
        and spec.get("driver")
        and is_auto_eligible_scope(spec.get("usage_scope"))
        and bool(validated_instance_classes(pol, spec.get("classes"), driver=spec.get("driver")))
    }
    if AGENT_DRIVER.get(agent):
        configured_drivers.add(AGENT_DRIVER[agent])

    def budget_for(model, iid):
        if gemini_limits and model.startswith("gemini-"):
            return gemini_limits.get(level, {}).get(iid, {})
        return {}

    def usable(cls_name):
        """這個類別在 judge 與模型淘汰過濾之後還剩的實例（判斷 fallback_for 的主選項是不是真的能用）。"""
        model = pol["model_classes"][cls_name]["model"]
        if model_note and model_note(model):
            return []
        got = [i for i in instances_for(pol, mine, cls_name, agent) if i not in (depleted or {})]
        return [i for i in got if not budget_for(model, i).get("blocked") and (not judge or judge(i, model)[0])]

    def candidates(o, cls):
        """這個選項可以派的實例（依額度策略排序，過 judge、已見底、usage_gate、未實測），回 (實例, 不派的, 未實測)。"""
        inst, blocked = instances_for(pol, mine, o["class"], agent), []
        order = orders.get(o["class"]) or orders.get(cls["driver"])
        if order and inst:
            rank = {iid: idx for idx, iid in enumerate(order)}
            head = [i for i in inst if i == "native"]
            rest = [i for i in inst if i != "native"]
            rest.sort(key=lambda i: (rank.get(i, 999), inst.index(i)))
            inst = head + rest
        if judge and inst:
            verdicts = [(i, *judge(i, cls["model"])) for i in inst]
            inst = [i for i, ok, _ in verdicts if ok]
            blocked = [{"instance": i, "why": why} for i, ok, why in verdicts if not ok]
        if gemini_limits and cls["model"].startswith("gemini-"):
            limits = {i: budget_for(cls["model"], i) for i in inst}
            for i, item in limits.items():
                if item.get("blocked"):
                    blocked.append({"instance": i, "why": item["blocked"] + "，" + item["text"],
                                    "quota_reserve": True})
            inst = [i for i in inst if not limits[i].get("blocked")]
            # 穩定排序，同等額度與負載沿用原本的重置優先順序。
            def capacity_key(i):
                budget = limits[i]
                band = budget.get("band", 3)
                # 健康且非即將重置時，優先派給專用帳號，保留多模型帳號給稀缺工作。
                breadth = 0
                if band == 0 and not budget.get("expiring") and i != "native":
                    spec = ((mine or {}).get("instances") or {}).get(i, {})
                    registered = validated_instance_classes(pol, spec.get("classes"), driver=cls["driver"])
                    breadth = len({pol["model_classes"][key]["model"] for key in registered
                                   if pol["model_classes"][key]["model"].startswith("gemini-") and i in usable(key)})
                return band, budget.get("pending", 0), breadth

            inst.sort(key=capacity_key)
        if depleted and inst:  # 額度已見底（5 小時或每週 100%）：主路由、備援、審查一律不派
            gone = [i for i in inst if i in depleted]
            blocked += [{"instance": i, "why": depleted[i]} for i in gone]
            inst = [i for i in inst if i not in gone]
        if o.get("usage_gate") == "below_threshold" and usage and inst:
            over = [i for i in inst if (usage.get(i) or {}).get("over")]
            blocked += [{"instance": i, "why": f"本週用量 {usage[i]['pct']:.0f}% 已達門檻 {usage[i]['threshold']}%（usage_signal）"}
                        for i in over]
            inst = [i for i in inst if i not in over]
        unverified = []
        if verified is not None and cls.get("opt_in") and inst:
            unverified = [i for i in inst if i != "native" and (i, cls["model"]) not in verified]
            inst = [i for i in inst if i not in unverified] + unverified
        return inst, blocked, unverified

    out = {}
    for level, lv in pol["levels"].items():
        tasks = [t for t, v in pol["tasks"].items() if v["level"] == level]
        rows = []
        for kind, items in (("prework", lv.get("prework") or []), ("route", lv.get("route") or []),
                            ("second_opinion", lv.get("second_opinion") or [])):
            items = upgrade_options(pol, items)
            for o in items:
                cls = pol["model_classes"][o["class"]]
                single_vendor_skip = kind == "second_opinion" and not (configured_drivers - {cls["driver"]})
                # fallback_for：主選項的類別這個人有、而且過了 judge 與淘汰過濾還能派（例如有 Fable），這個備援就不用。
                # 主選項寫了 author_families（例如 Fable 只審 Gemini 產出）時，只在審那幾家產出時不用；
                # 審其他家（例如 GPT）產出仍用這個備援，實例放 standby 給 brief 依作者家族取用。
                superseded = o.get("fallback_for") if o.get("fallback_for") and usable(o["fallback_for"]) else None
                if (superseded and o.get("usage_gate") == "below_threshold" and usage
                        and all((usage.get(i) or {}).get("over") for i in usable(superseded))):
                    superseded = None
                superseded_for, standby = None, None
                if superseded:
                    prim = [x for x in items if x.get("class") == superseded]
                    if prim and all(x.get("author_families") for x in prim):
                        superseded_for = sorted({f for x in prim for f in x["author_families"]})
                opt_in_missing = not opted_in(pol, mine, o["class"])
                inst, blocked, unverified = [], [], []
                # 單一供應商仍要查明阻斷原因，但不可產生可派實例或啟用備援。
                if not superseded:
                    inst, blocked, unverified = candidates(o, cls)
                    if single_vendor_skip:
                        inst, unverified = [], []
                elif superseded_for:
                    s_inst, s_blocked, s_unv = candidates(o, cls)
                    if single_vendor_skip:
                        s_inst, s_unv = [], []
                    standby = {"instances": s_inst, "blocked": s_blocked, "unverified": s_unv}
                filtered = model_note(cls["model"]) if model_note else ""
                if filtered and standby:
                    standby = {**standby, "instances": []}
                th, th_why = effective_thinking(pol, o["class"], o["thinking"], level, kind, mine)
                rows.append({"kind": kind, "class": o["class"], "model": cls["model"], "thinking": th,
                             "quota": {i: budget_for(cls["model"], i) for i in
                                       (inst or (standby or {}).get("instances", [])) if budget_for(cls["model"], i)},
                             "policy_thinking": o["thinking"], "thinking_name": thinking_option(cls["driver"]),
                             "options": dispatch_options(cls, mine, inst), "author_families": o.get("author_families"),
                             "thinking_why": th_why, "when": o.get("when"), "tasks": o.get("tasks"),
                             "instances": [] if filtered else inst, "blocked": blocked, "filtered": filtered,
                             "single_vendor_skip": single_vendor_skip, "superseded": superseded,
                             "superseded_for": superseded_for, "standby": standby,
                             "opt_in_missing": opt_in_missing, "fallback_for": o.get("fallback_for"), "unverified": unverified,
                             "skip": bool(filtered) or single_vendor_skip or bool(superseded) or not inst,
                             "trial": o.get("trial"), "pending": o.get("pending"), "note": o.get("note"), "role": o.get("role"),
                             "duty": o.get("duty"), "tier": o.get("tier")})
        out[level] = {"name": lv.get("name", level), "tasks": tasks, "options": rows}
    return out


VENDOR_NAMES = {"claudeAgent": "Claude", "antigravity": "Gemini（Antigravity）", "codex": "Codex"}

# 2026-12-03 修正：寫的與審的必須不同家（data/rules/dispatch.md 硬規則）。額度到期改判（second_opinion_burn）
# 只能用在作者或附加工作，不能取代、也不能覆蓋跨家審查；brief 只在已有跨家審查者時把它附成附加工作提示。
BURN_EXTRA_WHY = "額度快到期：同家不同模型只能接作者或附加工作，不算審查、不取代跨家審查"


def cross_family_review_guard(pol, author_class, review):
    """審查最終選路的家族閘：審查者（含備援）跟作者同家就撤下，改回 source none 並寫明原因。
    不論上游哪一段邏輯選出審查者，都要過這一關；沒有跨家人選時不做跨家審查，也不讓同一個模型審自己。"""
    if not review or not author_class or not review.get("class"):
        return review
    classes = pol["model_classes"]
    fam = model_family(pol, author_class)
    if model_family(pol, review["class"]) != fam and review["class"] != author_class:
        return review
    return {"source": "none", "author_class": author_class,
            "why": (f"審查者 {review['class']} 跟作者 {author_class} 同家（{fam}），不能當審查：寫的與審的必須不同家；"
                    f"沒有能自動派的對等不同家審查者時不做跨家審查，也不讓同一個模型審自己"
                    f"（作者模型 {classes[author_class]['model']}）")}


def burn_decision(pol, mine, cands, agent="claude", judge=None, model_note=None, verified=None, depleted=None):
    """額度到期改判（政策 second_opinion_burn）：作者那一家有快到期的帳號、另一家沒有時，
    算出同一家、不同模型、不同帳號的人選，讓快到期的額度用在作者或附加工作。cands 是 account_pool.burn_candidates 的結果。
    改判不當審查：寫的與審的必須不同家，審查一律走跨家（brief_pick 與 cross_family_review_guard 把關）。
    depleted：額度已見底的實例（account_pool.depleted_instances），不當改判人選。
    回傳 {triggered, author_driver, reason, expiring, swaps: [{author_class, class, model, thinking, instances, unverified}]}。"""
    cfg = pol.get("second_opinion_burn") or {}
    if not cfg:
        return {"triggered": False, "reason": "政策沒有 second_opinion_burn", "swaps": []}
    hrs, pct = cfg.get("within_hours", 48), cfg.get("min_weekly_remaining_pct", 20)
    configured = {
        (spec or {}).get("driver")
        for spec in (((mine or {}).get("instances") if isinstance((mine or {}).get("instances"), dict) else {}) or {}).values()
        if isinstance(spec, dict)
        and spec.get("driver")
        and is_auto_eligible_scope(spec.get("usage_scope"))
        and bool(validated_instance_classes(pol, spec.get("classes"), driver=spec.get("driver")))
    }
    if AGENT_DRIVER.get(agent):
        configured.add(AGENT_DRIVER[agent])
    expiring = {d: lst for d, lst in (cands or {}).items() if lst and d in configured}
    base = {"triggered": False, "author_driver": None, "expiring": expiring, "swaps": []}
    if not expiring:
        return {**base, "reason": f"沒有可自動派的帳號距週重置 < {hrs} 小時且週剩 >= {pct}%，第二意見照原本的跨家審查"}
    if len(expiring) > 1:
        names = "、".join(VENDOR_NAMES.get(d, d) for d in expiring)
        return {**base, "reason": f"{names} 都有快到期的額度，維持原本的跨家審查"}
    drv, lst = next(iter(expiring.items()))
    others = configured - {drv}
    if not others:
        return {**base, "author_driver": drv, "reason": "只有一家模型，本來就沒有跨家第二意見"}
    if drv == "antigravity":
        import account_pool as _ap

    def _burn_bucket_matches(bucket, model_name):
        if drv != "antigravity" or bucket is None:
            return True
        m_bkt = _ap.bucket_of("antigravity", model_name)
        return bucket == m_bkt or (bucket in ("argon", "carbon") and m_bkt == "gemini")

    def _burn_rank(iid, model_name):
        for idx, c in enumerate(lst):
            if c["instance"] == iid and _burn_bucket_matches(c.get("bucket"), model_name):
                return idx
        return None

    swaps = []
    for author_cls, rv in (cfg.get("same_vendor") or {}).items():
        a = pol["model_classes"].get(author_cls) or {}
        for rc in preferred_classes(pol, (rv or {}).get("class")):
            rcls = pol["model_classes"].get(rc) or {}
            if a.get("driver") != drv or rcls.get("driver") != drv or rc == author_cls:
                continue
            model = rcls["model"]
            if model_note and model_note(model):
                continue
            inst = [i for i in instances_for(pol, mine, rc, agent)
                    if i not in (depleted or {}) and (not judge or judge(i, model)[0])]
            if inst and any(_burn_rank(i, model) is not None for i in inst):
                break
            inst = []
        else:
            continue
        orig = list(inst)
        inst.sort(key=lambda i: (0, r) if (r := _burn_rank(i, model)) is not None else (1, orig.index(i)))
        unverified = ([i for i in inst if i != "native" and (i, model) not in verified]
                      if verified is not None and rcls.get("opt_in") else [])
        if unverified:
            inst = [i for i in inst if i not in unverified] + unverified
        if inst:
            swaps.append({"author_class": author_cls, "class": rc, "model": model, "thinking": rv.get("thinking"),
                          "thinking_name": thinking_option(drv), "options": dispatch_options(rcls, mine, inst),
                          "instances": inst, "unverified": unverified})
    vendor = VENDOR_NAMES.get(drv, drv)
    other_names = "、".join(VENDOR_NAMES.get(d, d) for d in sorted(others))
    why = "、".join(f"{c['instance']}（{c['why']}）" for c in lst)
    reason = (f"{vendor} 有帳號額度快作廢（距週重置 < {hrs} 小時且週剩 >= {pct}%，或使用者指定要燒）：{why}；"
              f"{other_names} 沒有快到期的額度")
    if not swaps:
        return {**base, "author_driver": drv,
                "reason": reason + "；但同一家找不到能派的不同模型人選，審查照樣走跨家"}
    return {**base, "triggered": True, "author_driver": drv, "swaps": swaps,
            "reason": reason + f" → {vendor} 快到期的額度只用在作者或附加工作（同一家、不同模型、不同帳號，快到期的帳號排前面）；"
                               f"審 {vendor} 產出照樣走跨家審查，不改判成同家"}


def options_text(o):
    """模型類別要顯式帶的派送選項（例如 codex 的 serviceTier: default），接在思考程度後面印。"""
    return "".join(f"、{k}: {v}" for k, v in ((o or {}).get("options") or {}).items())


def active_effort_trials(pol, mine):
    """個人層 effort_trials 宣告、共用層也有的降檔閘：{名稱: 設定}；沒宣告就是空的（預設關閉）。"""
    names = (mine or {}).get("effort_trials")
    if not isinstance(names, list):
        return {}
    trials = (pol or {}).get("trials") or {}
    return {n: trials[n] for n in names if isinstance(trials.get(n), dict) and trials[n].get("kind") == "effort"}


def active_brief_trials(pol, mine):
    """個人層 brief_trials 宣告、共用層也有的深化區塊配對試行：{名稱: 設定}。"""
    names = (mine or {}).get("brief_trials")
    if not isinstance(names, list):
        return {}
    trials = (pol or {}).get("trials") or {}
    return {n: trials[n] for n in names if isinstance(trials.get(n), dict) and trials[n].get("kind") == "brief_block"}


def effort_trial_lines(pol, mine):
    """show 的降檔閘段落：只在個人層有啟用時印。"""
    act = active_effort_trials(pol, mine)
    if not act:
        return []
    lines = ["\n降檔閘（個人層 effort_trials 啟用；brief 以工作包為單位交替兩臂，log 帶 --effort-trial）："]
    for n, tr in act.items():
        lines.append(f"  {n}：{tr['class']} 在 {'、'.join(tr.get('levels') or [])} 輪流 {tr['arm']} 對 {tr['baseline']}；"
                     "stats 看對照，達標只建議、不自動改 effort_overrides")
    return lines


def burn_lines(burn):
    """show 的「額度到期改判」段落：改判只用在作者或附加工作，審查一律走跨家。"""
    if not burn:
        return []
    lines = ["\n額度到期改判（政策 second_opinion_burn；只用在作者或附加工作，不當審查）：",
             f"  {'改判' if burn['triggered'] else '不改判'}：{burn['reason']}"]
    for sw in burn.get("swaps") or []:
        unv = f"（未實測：{'、'.join(sw['unverified'])}）" if sw.get("unverified") else ""
        lines.append(f"  作者 {sw['author_class']} → 附加工作 {sw['class']}（{sw['model']}）{sw['thinking_name']} {sw['thinking']}"
                     f"{options_text(sw)}；"
                     f"實例：{'、'.join(sw['instances'])}{unv}")
    if burn["triggered"]:
        lines.append("  附加工作不算審查、不取代跨家審查：寫的與審的必須不同家，同一個模型也不審自己；"
                     "附加人選不能用作者那個帳號，只剩作者那個帳號時不附。")
    return lines


# ---------- 委派紀錄 ----------

NOISE_PROJECT_RE = re.compile(
    r"(?i)(?:^\d{4}-\d{2}-\d{2}(?:[-_]|$)|[-_][0-9a-f]{7,}$|^[0-9a-f]{7,}$|^omnikit-)"
)


def looks_like_noise_project(name):
    """project 名稱看起來像日期、hash、worktree 或 skill 子目錄名時回傳 True（KIT-X-06）。"""
    return bool(name and NOISE_PROJECT_RE.search(str(name).strip()))


def log_path(state):
    return Path(state) / "dispatch" / "log.jsonl"


def annotations_path(state):
    return Path(state) / "dispatch" / "annotations.jsonl"


def _safe_int(val, default=0):
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


_FINGERPRINT_CONTENT_FIELDS = (
    "ts", "project", "task", "level", "channel", "instance", "class", "model",
    "thinking", "first_pass", "retries", "escalations", "final_class", "verdict",
    "error_kind", "note",
)


def legacy_record_fingerprint(row):
    """舊版紀錄指紋鍵：ts|class|instance|task（僅於整份 log 唯一時接受，碰撞時拒用）。"""
    if not isinstance(row, dict):
        return ""
    return f"{row.get('ts') or ''}|{row.get('class') or ''}|{row.get('instance') or ''}|{row.get('task') or ''}"


def record_content_hash(row):
    """對該筆紀錄的穩定核心欄位計算內容雜湊（sha256 前 12 碼），防止同秒同類多筆碰撞。"""
    if not isinstance(row, dict):
        return ""
    core = {k: row.get(k) for k in _FINGERPRINT_CONTENT_FIELDS}
    raw = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def record_fingerprint(row):
    """紀錄主指紋鍵：ts|class|instance|task#<內容雜湊前12碼>，避免同秒多筆碰撞。"""
    base = legacy_record_fingerprint(row)
    if not base or base == "|||":
        return ""
    return f"{base}#{record_content_hash(row)}"


def _validate_annotation_override(ov):
    """驗證 annotations.jsonl 覆寫欄位型別，濾除型別錯誤（例如字串 'true' 誤填布林欄），回傳 (合法 dict, 無效欄位名清單)。"""
    clean, invalid = {}, []
    for k, v in ov.items():
        if k in ("model_ok", "subject_pass"):
            if v is None or isinstance(v, bool):
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "unverified":
            if isinstance(v, bool):
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "infra_issue":
            if v is None or v in INFRA_ISSUES:
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "scope":
            if v in SCOPES:
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "defect_kind":
            if v is None or v in DEFECT_KINDS:
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "origin":
            if v in ORIGINS:
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "role":
            if v in ROLES:
                clean[k] = v
            else:
                invalid.append(k)
        elif k in ("retries_infra", "retries_quality"):
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "review_findings":
            if v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
                clean[k] = v
            else:
                invalid.append(k)
        elif k == "duration_sec":
            if v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 and not math.isnan(v) and not math.isinf(v)):
                clean[k] = float(v) if v is not None else None
            else:
                invalid.append(k)
        else:
            clean[k] = v
    return clean, invalid


def read_annotations_detailed(state):
    """讀取可選覆寫檔 ~/.omnikit/dispatch/annotations.jsonl，回傳 (mapping, bad_lines, invalid_fields_count)。"""
    if state is None:
        return {}, 0, 0
    p = Path(state)
    if p.suffix.lower() != ".jsonl":
        p = annotations_path(p)
    if not p.is_file():
        return {}, 0, 0
    meta_keys = {"key", "fingerprint", "by", "author", "updated_at", "reason", "comment"}
    id_keys = {"ts", "class", "instance", "task"}
    out = {}
    bad_lines = 0
    invalid_fields = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad_lines += 1
            continue
        if not isinstance(obj, dict):
            bad_lines += 1
            continue
        explicit_key = obj.get("key") or obj.get("fingerprint")
        key = str(explicit_key) if explicit_key else legacy_record_fingerprint(obj)
        if not key or key == "|||":
            bad_lines += 1
            continue
        if isinstance(obj.get("override"), dict):
            ov = dict(obj["override"])
        elif isinstance(obj.get("fields"), dict):
            ov = dict(obj["fields"])
        else:
            skip = meta_keys | (set() if explicit_key else id_keys)
            ov = {k: v for k, v in obj.items() if k not in skip}
        clean_ov, inv = _validate_annotation_override(ov)
        invalid_fields += len(inv)
        if clean_ov:
            out.setdefault(key, {}).update(clean_ov)
    return out, bad_lines, invalid_fields


def read_annotations(state):
    """讀取可選覆寫檔 ~/.omnikit/dispatch/annotations.jsonl（或直接傳入 .jsonl 路徑），回傳 {指紋鍵: 覆寫欄位 dict}。"""
    return read_annotations_detailed(state)[0]


def project_name(cwd=None):
    """專案名稱：優先用 git common-dir 取主 repo 資料夾名（worktree 也能回到主專案名）；
    次用 --show-toplevel；不在 repo 裡就用目前資料夾名。只記名稱，不記完整路徑。"""
    cwd = Path(cwd or os.getcwd())
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.quotepath=false", "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            raw = Path(r.stdout.strip())
            common = raw.resolve() if raw.is_absolute() else (cwd / raw).resolve()
            if common.name == ".git":
                return common.parent.name
            if common.name.endswith(".git") and len(common.name) > 4:
                return common.name[:-4]
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.quotepath=false", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip()).name
    except (OSError, subprocess.TimeoutExpired):
        pass
    return cwd.name


def _clamp_thinking_for_class(cls_spec, thinking):
    if not isinstance(cls_spec, dict) or thinking not in THINKING:
        return thinking
    top = cls_spec.get("max_thinking", "max")
    forbid = set(cls_spec.get("forbid_thinking") or [])
    if top in THINKING and THINKING.index(thinking) > THINKING.index(top):
        return cls_spec.get("default_thinking") or top
    if thinking in forbid:
        return cls_spec.get("default_thinking") or thinking
    return thinking


def make_record(pol, args, version, profile, project, now=None, *, mine=None):
    """命令列參數 → 一筆 Schema v2 紀錄；不合政策或違反源頭防呆的直接失敗（SystemExit），不寫半筆。"""
    tasks, classes = pol["tasks"], pol["model_classes"]
    if getattr(args, "origin", None) in ("probe", "eval"):
        classes = classes | (pol.get("probe_classes") or {})
    lacking = [flag for flag, key in (("--task", "task"), ("--class", "cls"), ("--thinking", "thinking"))
               if not getattr(args, key, None)]
    if lacking:  # 命令列那層已改成選填（--from-brief 可以補），這裡守住不寫半筆
        raise SystemExit(f"缺少必填參數：{'、'.join(lacking)}")
    if args.task not in tasks:
        raise SystemExit(f"任務類型不存在：{args.task}，可選：{'、'.join(tasks)}")
    level = getattr(args, "level", None) or tasks[args.task]["level"]
    if level not in pol["levels"]:
        raise SystemExit(f"級別不存在：{level}")
    for k in ("cls", "final_class"):
        v = getattr(args, k, None)
        if v and v not in classes:
            raise SystemExit(f"模型類別不存在：{v}，可選：{'、'.join(classes)}")
    if args.thinking not in THINKING:
        raise SystemExit(f"思考程度要是 {THINKING} 之一：{args.thinking}")
    top = classes[args.cls].get("max_thinking", "max")
    if THINKING.index(args.thinking) > THINKING.index(top):
        raise SystemExit(f"{args.cls} 的思考程度最高 {top}，寫了 {args.thinking}")
    if args.verdict not in VERDICTS:
        raise SystemExit(f"驗收結論要是 {VERDICTS} 之一：{args.verdict}")
    if getattr(args, "escalations", 0) and not getattr(args, "final_class", None):
        raise SystemExit("有升級（--escalations）就要寫最後用哪個類別（--final-class）")

    inferred = []

    origin = getattr(args, "origin", None)
    if origin is None:
        origin = "field"
    elif origin not in ORIGINS:
        raise SystemExit(f"來源（--origin）要是 {ORIGINS} 之一：{origin}")

    role = getattr(args, "role", None)
    if role is None:
        role = "reviewer" if args.task == "verify" else "author"
        inferred.append("role")
    elif role not in ROLES:
        raise SystemExit(f"角色（--role）要是 {ROLES} 之一：{role}")

    error_kind = getattr(args, "error", None)
    error_text = getattr(args, "error_text", None)
    note = getattr(args, "note", None)
    if error_kind or error_text:
        import account_pool
        if error_kind and error_kind not in account_pool.ERROR_KINDS:
            raise SystemExit(f"錯誤種類不存在：{error_kind}，可選：{'、'.join(account_pool.ERROR_KINDS)}")
        if not error_kind and error_text:
            c = account_pool.classify_error(error_text, model=classes[args.cls]["model"], now=now)
            error_kind = c["kind"]
            if not note:
                note = c["summary"]

    infra_arg = getattr(args, "infra", None)
    if infra_arg is not None:
        if infra_arg not in INFRA_ISSUES:
            raise SystemExit(f"基礎設施問題（--infra）要是 {INFRA_ISSUES} 之一：{infra_arg}")
        infra_issue = infra_arg
    elif error_kind:
        infra_issue = ERROR_TO_INFRA.get(error_kind)
        if infra_issue is not None:
            inferred.append("infra_issue")
    else:
        infra_issue = None

    scope_arg = getattr(args, "scope", None)
    scope_capped = bool(getattr(args, "scope_capped", False))
    if scope_capped:
        if scope_arg is not None and scope_arg != "capped_by_caller":
            raise SystemExit(f"--scope-capped 與 --scope {scope_arg} 衝突")
        scope = "capped_by_caller"
    elif scope_arg is not None:
        if scope_arg not in SCOPES:
            raise SystemExit(f"範圍（--scope）要是 {SCOPES} 之一：{scope_arg}")
        scope = scope_arg
    else:
        scope = "complete"

    unverified = bool(getattr(args, "unverified", False))

    defect_kind = getattr(args, "defect", None)
    if defect_kind is not None and defect_kind not in DEFECT_KINDS:
        raise SystemExit(f"缺陷類別（--defect）要是 {DEFECT_KINDS} 之一：{defect_kind}")

    subj_arg = getattr(args, "subject_pass", None)
    if subj_arg not in (None, "yes", "no", "na"):
        raise SystemExit(f"--subject-pass 要是 yes|no|na 之一：{subj_arg}")
    if subj_arg in ("yes", "no") and role not in ("reviewer", "judge"):
        raise SystemExit("--subject-pass 僅適用於 reviewer 或 judge 角色")

    model_ok_arg = getattr(args, "model_ok", None)
    if model_ok_arg not in (None, "yes", "no", "na"):
        raise SystemExit(f"--model-ok 要是 yes|no|na 之一：{model_ok_arg}")

    # 源頭寫入防呆
    if model_ok_arg == "no" and not defect_kind:
        raise SystemExit("顯式指定 --model-ok no 時必填 --defect（缺陷類別）")
    if model_ok_arg in ("yes", "na") and defect_kind:
        raise SystemExit(f"顯式指定 --model-ok {model_ok_arg} 時不可同時指定 --defect")
    if (args.verdict == "skipped" or unverified) and defect_kind:
        raise SystemExit("--verdict skipped 或 --unverified 時不可同時指定 --defect（請改記實際結論與 --model-ok no）")
    if role == "reviewer" and args.verdict in ("fail", "partial") and subj_arg is None and infra_issue is None and defect_kind is None:
        raise SystemExit("審查者抓到真問題請記 --verdict pass --subject-pass no，環境故障請帶 --infra 或 --error，審查者本身失誤請帶 --defect")

    r_inf_arg = getattr(args, "retries_infra", None)
    r_qual_arg = getattr(args, "retries_quality", None)
    r_legacy = getattr(args, "retries", 0) or 0
    if r_legacy < 0 or (r_inf_arg is not None and r_inf_arg < 0) or (r_qual_arg is not None and r_qual_arg < 0):
        raise SystemExit("重跑次數不可為負數")
    if r_inf_arg is not None or r_qual_arg is not None:
        retries_infra = int(r_inf_arg or 0)
        retries_quality = int(r_qual_arg or 0)
        if r_legacy > retries_infra + retries_quality:
            rem = int(r_legacy) - (retries_infra + retries_quality)
            if r_inf_arg is not None and r_qual_arg is None:
                retries_quality += rem
                inferred.append("retries_quality")
            elif r_qual_arg is not None and r_inf_arg is None:
                retries_infra += rem
                inferred.append("retries_infra")
        split_sum = retries_infra + retries_quality
        retries = int(r_legacy) if r_legacy > split_sum else split_sum
    else:
        retries = int(r_legacy)
        if retries > 0:
            if infra_issue is not None and defect_kind is None:
                retries_infra, retries_quality = retries, 0
                inferred.append("retries_infra")
            else:
                retries_infra, retries_quality = 0, retries
                inferred.append("retries_quality")
        else:
            retries_infra, retries_quality = 0, 0

    escalations = int(getattr(args, "escalations", 0) or 0)
    first_arg = getattr(args, "first_pass", None)
    first = {"yes": True, "no": False, None: None}[first_arg]
    if first is None:  # 沒寫就從結論推：一次就過、沒有重跑與升級才算
        first = args.verdict == "pass" and not retries and not escalations

    final_cls = getattr(args, "final_class", None) or args.cls
    model = classes[args.cls]["model"]
    # 僅當基礎設施觸發換手（infra_issue 非空）時 judged_* 指向接手的 final_class；
    # 品質升級（infra_issue 為空且 final_class != class）時這筆失敗屬於初始模型，絕不誤扣到接手模型。
    if getattr(args, "final_class", None) and args.final_class != args.cls and infra_issue is not None:
        judged_model = classes[args.final_class]["model"]
        judged_thinking = _clamp_thinking_for_class(classes[args.final_class], args.thinking)
        inferred.extend(["judged_model", "judged_thinking"])
    else:
        judged_model = model
        judged_thinking = args.thinking

    if subj_arg is not None:
        subject_pass = {"yes": True, "no": False, "na": None}[subj_arg]
    elif role in ("reviewer", "judge"):
        if args.verdict == "pass" and first and not unverified and infra_issue is None:
            subject_pass = True
            inferred.append("subject_pass")
        else:
            subject_pass = None
    else:
        subject_pass = None

    if model_ok_arg is not None:
        model_ok = {"yes": True, "no": False, "na": None}[model_ok_arg]
    else:
        inferred.append("model_ok")
        if args.verdict == "skipped" or unverified:
            model_ok = None
        elif defect_kind is not None:
            model_ok = False
        elif infra_issue is not None and not first:
            model_ok = None
        elif (role in ("reviewer", "judge") and subject_pass is False) or (
            scope == "capped_by_caller" and args.verdict == "partial"
        ):
            model_ok = True
        else:
            model_ok = bool(first)

    dur_raw = getattr(args, "duration_sec", None)
    if dur_raw is not None:
        duration_sec = float(dur_raw)
        if duration_sec < 0 or math.isnan(duration_sec) or math.isinf(duration_sec):
            raise SystemExit(f"--duration-sec 必須是非負實數：{dur_raw}")
    else:
        duration_sec = None

    work_id = str(getattr(args, "work", None) or "").strip() or None
    if work_id is None and origin == "field" and role in ("reviewer", "judge"):
        work_id = UNSCOPED_REVIEW_WORK_ID
    eval_raw = getattr(args, "eval_ref_json", None)
    if eval_raw is not None:
        if isinstance(eval_raw, dict):
            eval_ref = eval_raw
        else:
            try:
                eval_ref = json.loads(eval_raw)
            except ValueError as e:
                raise SystemExit(f"--eval-ref-json JSON 解析失敗：{e}") from e
            if not isinstance(eval_ref, dict):
                raise SystemExit("--eval-ref-json 必須是 JSON 物件（dict）")
    else:
        eval_ref = None

    raw_channel = getattr(args, "channel", None)
    raw_instance = getattr(args, "instance", None)
    if not raw_channel and raw_instance and raw_instance != "native":
        drv = classes[args.cls].get("driver")
        ext_chans = [c for c in brief_channels(pol, mine, drv, raw_instance) if c != "native"]
        channel = ext_chans[0] if ext_chans else T3_CHANNELS[0]
    else:
        channel = raw_channel or "native"
    instance = raw_instance or ("native" if channel == "native" else None)

    # 降檔閘（kind: effort 的試行）：只記這筆屬於哪一個閘，臂從 thinking 判斷；類別與檔位要對得上，免得錯記污染比較
    effort_trial = getattr(args, "effort_trial", None) or None
    if effort_trial:
        tr = (pol.get("trials") or {}).get(effort_trial)
        if not isinstance(tr, dict) or tr.get("kind") != "effort":
            raise SystemExit(f"--effort-trial：共用層 trials 沒有這個降檔閘（kind: effort）：{effort_trial}")
        if args.cls != tr.get("class") or args.thinking not in (tr.get("arm"), tr.get("baseline")):
            raise SystemExit(f"--effort-trial {effort_trial} 只收 {tr.get('class')} 的 {tr.get('arm')} 或 {tr.get('baseline')}："
                             f"這筆是 {args.cls} {args.thinking}")
        if level not in (tr.get("levels") or []):
            raise SystemExit(f"--effort-trial {effort_trial} 只收級別 {'、'.join(tr.get('levels') or [])}：這筆是 {level}")
    # 試行標記（路由選項的 trial 如 gpt-shadow，或深化區塊試行 kind: brief_block 如 ambitious-brief）
    trial = getattr(args, "trial", None) or None
    if trial:
        tr = (pol.get("trials") or {}).get(trial)
        if not isinstance(tr, dict) or tr.get("kind") == "effort":
            raise SystemExit(f"--trial：共用層 trials 沒有這個試行（降檔閘用 --effort-trial）：{trial}")
        if tr.get("kind") == "brief_block":
            allowed_tasks = list(tr.get("tasks") or [])
            if args.task not in allowed_tasks:
                raise SystemExit(f"--trial {trial} 只收任務類型 {'、'.join(allowed_tasks)}：這筆是 {args.task}")
            if not str(getattr(args, "work", None) or "").strip():
                raise SystemExit(f"--trial {trial} 是按工作包配對的試行，必須指定非空 --work <工作包ID>")
        elif args.cls not in trial_classes(tr):
            raise SystemExit(f"--trial {trial} 只收 {'、'.join(trial_classes(tr))}：這筆是 {args.cls}")
    rf_raw = getattr(args, "review_findings", None)
    if rf_raw is None:
        review_findings = None
    else:
        try:
            review_findings = int(rf_raw)
        except (TypeError, ValueError):
            raise SystemExit(f"--review-findings 要是非負整數（跨家審查確認的 P0／P1 數）：{rf_raw}") from None
        if review_findings < 0 or isinstance(rf_raw, bool) or (isinstance(rf_raw, float) and rf_raw != review_findings):
            raise SystemExit(f"--review-findings 要是非負整數（跨家審查確認的 P0／P1 數）：{rf_raw}")

    return {
        "ts": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "project": getattr(args, "project", None) or project,
        "task": args.task,
        "level": level,
        "channel": channel,
        "instance": instance,
        "class": args.cls,
        "model": model,
        "thinking": args.thinking,
        "first_pass": first,
        "retries": retries,
        "escalations": escalations,
        "final_class": final_cls,
        "verdict": args.verdict,
        "error_kind": error_kind,
        "rules_version": version,
        "profile": profile,
        "control": bool(getattr(args, "control", False)),
        "note": note,
        "schema_version": SCHEMA_VERSION,
        "origin": origin,
        "role": role,
        "infra_issue": infra_issue,
        "scope": scope,
        "unverified": unverified,
        "subject_pass": subject_pass,
        "model_ok": model_ok,
        "defect_kind": defect_kind,
        "retries_infra": retries_infra,
        "retries_quality": retries_quality,
        "judged_model": judged_model,
        "judged_thinking": judged_thinking,
        "duration_sec": duration_sec,
        "work_id": work_id,
        **getattr(args, "review_scope", {}),
        "eval_ref": eval_ref,
        "inferred": inferred,
        "effort_trial": effort_trial,
        "review_findings": review_findings,
        "trial": trial,
    }


def append(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def read_log(path):
    rows, bad = [], 0
    p = Path(path)
    if p.is_file():
        raw = p.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        for line_b in raw.splitlines():
            if not line_b.strip():
                continue
            try:
                line = line_b.decode("utf-8")
                obj = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                bad += 1
                continue
            if not isinstance(obj, dict):
                bad += 1
                continue
            rows.append(obj)
    return rows, bad


# ---------- 非破壞性讀取期投影（v1 回溯瀑布流 ＋ 複合缺陷覆寫保護） ----------

_ZERO_FALSE_POSITIVE_RE = re.compile(
    r"(?:0\s*誤報|零誤報|無誤報|沒有誤報|誤報\s*0\s*[件條筆處]?|0\s*缺漏|0\s*佔位符錯|0\s*missing)"
)
DEFECT_EVIDENCE_RE = re.compile(
    r"漏掉官方|結論不可靠|數字對不上|經核對不成立|誤報|寫錯|未對官方頁|"
    r"把文件當成已實作|引文有對不上|宣稱沒改檔|夾帶自行添加|抽測抓到.*失敗|"
    r"查無原文|報告本身\s*\d+\s*處(?:小)?錯"
)
_INFRA_NOTE_PATTERNS = (
    ("cancelled", re.compile(r"提前取消|使用者取消|手動取消")),
    ("model_unavailable", re.compile(r"無此模型|未開通.*credits|無\s*Fable|model_forbidden", re.IGNORECASE)),
    ("rate_limit", re.compile(r"\b429\b|rate[-_ ]?limit", re.IGNORECASE)),
    ("quota", re.compile(
        r"額度|配額|限額|quota|5h\s*(?:上限|限額|中斷|桶)|"
        r"撞\s*(?:02:00|2am|上限|個人|Gemini|週|[A-Za-z][A-Za-z0-9_-]{1,15}\s*5h)|週上限|冷卻至|"
        r"前半\s*[A-Za-z0-9_-]{2,20}.*收尾\s*(?:antigravity|claude)",
        re.IGNORECASE,
    )),
    ("harness_timeout", re.compile(r"15\s*分鐘無輸出|sent nothing for 15 minutes", re.IGNORECASE)),
    ("harness_permission", re.compile(r"無頭權限擋|權限核准|守工作目錄邊界|觸發審批")),
    ("harness_tooling", re.compile(r"靜默結束|Git Bash\s*路徑|provider\s*錯誤|斷線|ECONNREFUSED|被中斷.*換手", re.IGNORECASE)),
)
_SCOPE_CAP_RE = re.compile(
    r"(?:跑滿|查滿|到|第)?\s*\d+\s*組(?:上限|未飽和|未收斂|完整|到頂)|\d+-group\s+cap|照\s*★\s*停法停|長尾未飽和",
    re.IGNORECASE,
)
_UNVERIFIED_RE = re.compile(r"內容待主控查證|待主控查證")
_VERIFY_CATCH_RE = re.compile(
    r"抓到|抓出|初審|首輪\s*FAIL|第一輪\s*FAIL|初驗\s*(?:FAIL|PASS)|修後窄範圍重驗|[DB]\d+\s*[-–]\s*[DB]?\d+"
)
_NOTE_THINKING_RE = re.compile(
    r"(?:Opus(?:\s*5\.5)?|Fable(?:\s*5\.2)?|Carbon|Neon|Hydrogen)\s+(low|medium|high|xhigh|max)(?![A-Za-z])",
    re.IGNORECASE,
)


def _infer_defect_kind(clean_note):
    if "宣稱沒改檔" in clean_note:
        return "false_claim"
    if "夾帶自行添加" in clean_note:
        return "overreach"
    if "漏掉官方" in clean_note or "漏看後續決定" in clean_note:
        return "missed_requirement"
    if re.search(r"抽測抓到.*失敗", clean_note):
        return "unfinished"
    if DEFECT_EVIDENCE_RE.search(clean_note):
        return "wrong_fact"
    return "other"


def _derive_attribution(proj):
    """依投影後的正交欄位決定一致的 failure_attribution。"""
    verdict = proj.get("verdict")
    infra = proj.get("infra_issue")
    scope = proj.get("scope")
    model_ok = proj.get("model_ok")
    if model_ok is False:
        if infra is not None or scope == "capped_by_caller" or "compound_defect" in (proj.get("inferred") or []):
            return "compound_defect"
        return "model_defect"
    if verdict == "skipped":
        if infra in QUOTA_INFRA:
            return "infra_quota"
        if infra in HARNESS_INFRA:
            return "infra_harness"
        return "skipped"
    if proj.get("unverified"):
        return "unverified"
    if proj.get("role") in ("reviewer", "judge") and proj.get("subject_pass") is False and model_ok is True:
        return "verify_subject_fail"
    if infra is not None and model_ok is None:
        return "infra_quota" if infra in QUOTA_INFRA else "infra_harness"
    if scope == "capped_by_caller" and model_ok is True and (verdict == "partial" or not proj.get("first_pass", True)):
        return "scope_cap_partial"
    return None


def _resolve_judged_pair(row, pol=None, infra_issue=None):
    cls = row.get("class")
    final_cls = row.get("final_class") or cls
    raw_model = row.get("model")
    raw_th = row.get("thinking")
    classes = (pol or {}).get("model_classes") or {}
    # v1 舊紀錄未填接手模型時，依當時的類別回推，避免將舊評測歸給現役版本。
    legacy = LEGACY_CLASS_MODELS if _safe_int(row.get("schema_version"), 0) < 2 else {}
    # 僅在基礎設施觸發換手（infra_issue 非空）時才指向接手的 final_class；
    # 品質升級（infra_issue 為空）代表初始模型未過關，judged_* 應留在初始模型免得誤扣接手模型。
    if not final_cls or final_cls == cls or infra_issue is None:
        jm = raw_model or legacy.get(cls) or (classes.get(cls) or {}).get("model") or LEGACY_CLASS_MODELS.get(cls) or cls
        return jm, raw_th, False
    t_spec = classes.get(final_cls) or {}
    jm = legacy.get(final_cls) or t_spec.get("model") or LEGACY_CLASS_MODELS.get(final_cls) or raw_model or final_cls
    note = str(row.get("note") or "")
    matches = _NOTE_THINKING_RE.findall(note)
    if matches:
        jt = matches[-1].lower()
    else:
        jt = _clamp_thinking_for_class(t_spec, raw_th) if t_spec else raw_th
    return jm, jt, True


def project_record(row, annotations=None, pol=None, *, ambiguous_legacy_keys=None):
    """非破壞性讀取期投影：不修改傳入的 row、不改寫 log.jsonl。
    v1 紀錄（無 schema_version）透過確定性瀑布流與複合缺陷覆寫保護（Defect-Override Guard）投影為 v2 結構；
    若有 annotations（dict: key -> override）命中主指紋鍵（含內容雜湊）則覆寫；舊鍵僅在未碰撞（不在 ambiguous_legacy_keys）時接受。"""
    out = dict(row)
    fp_key = record_fingerprint(out)
    leg_key = legacy_record_fingerprint(out)

    if _safe_int(out.get("schema_version"), 0) >= 2:
        inferred = list(out.get("inferred") or [])
        out.setdefault("origin", "field")
        out.setdefault("role", "reviewer" if out.get("task") == "verify" else "author")
        out.setdefault("infra_issue", ERROR_TO_INFRA.get(out.get("error_kind")) if out.get("error_kind") else None)
        out.setdefault("scope", "complete")
        out.setdefault("unverified", False)
        out.setdefault("subject_pass", None)
        out.setdefault("defect_kind", None)
        out.setdefault("retries_infra", 0)
        out.setdefault("retries_quality", 0)
        jm, jt, _ = _resolve_judged_pair(out, pol, infra_issue=out.get("infra_issue"))
        out.setdefault("judged_model", jm)
        out.setdefault("judged_thinking", jt)
        out.setdefault("duration_sec", None)
        out.setdefault("work_id", None)
        out.setdefault("eval_ref", None)
        out.setdefault("effort_trial", None)
        out.setdefault("review_findings", None)
        out.setdefault("trial", None)
        out["inferred"] = inferred
        if "failure_attribution" not in out:
            out["failure_attribution"] = _derive_attribution(out)
    else:
        inferred = ["v1_backfill"]
        verdict = out.get("verdict")
        task = out.get("task")
        retries = _safe_int(out.get("retries"), 0)
        escalations = _safe_int(out.get("escalations"), 0)
        if isinstance(out.get("first_pass"), bool):
            first_pass = out["first_pass"]
        else:
            first_pass = verdict == "pass" and not retries and not escalations
            out["first_pass"] = first_pass

        origin = "field"
        role = "reviewer" if task == "verify" else "author"
        inferred.extend(["origin", "role"])

        note = str(out.get("note") or "")
        clean_note = _ZERO_FALSE_POSITIVE_RE.sub("", note)

        error_kind = out.get("error_kind")
        infra_issue = ERROR_TO_INFRA.get(error_kind) if error_kind else None
        if infra_issue is None and note:
            for kind, pat in _INFRA_NOTE_PATTERNS:
                if pat.search(note):
                    infra_issue = kind
                    break
        if infra_issue is not None:
            inferred.append("infra_issue")

        scope = "capped_by_caller" if (note and _SCOPE_CAP_RE.search(note)) else "complete"
        if scope != "complete":
            inferred.append("scope")

        unverified = bool(note and _UNVERIFIED_RE.search(note) and verdict in ("partial", "skipped"))
        if unverified:
            inferred.append("unverified")

        is_verify_catch = bool(
            role in ("reviewer", "judge")
            and (verdict in ("fail", "partial") or retries > 0)
            and infra_issue is None
            and note
            and _VERIFY_CATCH_RE.search(note)
        )
        has_defect_evidence = bool(clean_note and DEFECT_EVIDENCE_RE.search(clean_note) and not is_verify_catch)

        subject_pass = None
        defect_kind = None
        retries_infra = 0
        retries_quality = 0

        # 確定性優先序瀑布流 ＋ 複合缺陷覆寫保護（Defect-Override Guard）
        if first_pass and verdict == "pass":
            model_ok = True
            if role in ("reviewer", "judge"):
                subject_pass = True
                inferred.append("subject_pass")
            failure_attribution = None
        elif first_pass and verdict == "partial":
            if has_defect_evidence:
                model_ok = False
                defect_kind = _infer_defect_kind(clean_note)
                retries_quality = retries
                if infra_issue is not None or scope == "capped_by_caller":
                    failure_attribution = "compound_defect"
                    inferred.append("compound_defect")
                else:
                    failure_attribution = "model_defect"
                inferred.append("defect_kind")
            else:
                model_ok = True
                failure_attribution = "scope_cap_partial" if scope == "capped_by_caller" else None
        elif verdict == "skipped":
            if has_defect_evidence:
                model_ok = False
                defect_kind = _infer_defect_kind(clean_note)
                if infra_issue is not None or scope == "capped_by_caller":
                    failure_attribution = "compound_defect"
                    inferred.append("compound_defect")
                else:
                    failure_attribution = "model_defect"
                inferred.append("defect_kind")
            else:
                model_ok = None
                retries_infra = retries if infra_issue is not None else 0
                if infra_issue in QUOTA_INFRA:
                    failure_attribution = "infra_quota"
                elif infra_issue in HARNESS_INFRA:
                    failure_attribution = "infra_harness"
                else:
                    failure_attribution = "skipped"
        elif has_defect_evidence:
            # Defect-Override Guard：即使同筆撞額度、逾時或 12/15 組上限，真實模型缺陷絕不洗白！
            model_ok = False
            defect_kind = _infer_defect_kind(clean_note)
            if infra_issue is not None:
                retries_infra = retries
            else:
                retries_quality = retries
            if infra_issue is not None or scope == "capped_by_caller":
                failure_attribution = "compound_defect"
                inferred.append("compound_defect")
            else:
                failure_attribution = "model_defect"
            inferred.append("defect_kind")
        elif unverified:
            model_ok = None
            failure_attribution = "unverified"
        elif is_verify_catch:
            subject_pass = False
            model_ok = True
            retries_quality = 0
            failure_attribution = "verify_subject_fail"
            inferred.append("subject_pass")
        elif infra_issue is not None:
            model_ok = None
            retries_infra = retries
            failure_attribution = "infra_quota" if infra_issue in QUOTA_INFRA else "infra_harness"
        elif scope == "capped_by_caller":
            model_ok = True
            retries_quality = 0
            failure_attribution = "scope_cap_partial"
        else:
            model_ok = False
            defect_kind = "other"
            retries_quality = retries
            failure_attribution = "model_defect"
            inferred.extend(["defect_kind", "fallback_non_first_pass"])

        inferred.append("model_ok")
        jm, jt, changed_jm = _resolve_judged_pair(out, pol, infra_issue=infra_issue)
        if changed_jm:
            inferred.extend(["judged_model", "judged_thinking"])

        out.update({
            "schema_version": SCHEMA_VERSION,
            "raw_schema_version": 1,
            "origin": origin,
            "role": role,
            "infra_issue": infra_issue,
            "scope": scope,
            "unverified": unverified,
            "subject_pass": subject_pass,
            "model_ok": model_ok,
            "defect_kind": defect_kind,
            "retries_infra": retries_infra,
            "retries_quality": retries_quality,
            "judged_model": jm,
            "judged_thinking": jt,
            "duration_sec": out.get("duration_sec"),
            "work_id": out.get("work_id"),
            "eval_ref": out.get("eval_ref"),
            "effort_trial": out.get("effort_trial"),
            "review_findings": out.get("review_findings"),
            "failure_attribution": failure_attribution,
            "inferred": inferred,
        })

    if annotations:
        ov = None
        if fp_key and fp_key in annotations:
            ov = annotations[fp_key]
        elif leg_key and leg_key in annotations and (not ambiguous_legacy_keys or leg_key not in ambiguous_legacy_keys):
            ov = annotations[leg_key]
        if isinstance(ov, dict) and ov:
            clean_ov, _ = _validate_annotation_override(ov)
            if clean_ov:
                out.update(clean_ov)
                inf = list(out.get("inferred") or [])
                if "annotation" not in inf:
                    inf.append("annotation")
                out["inferred"] = inf
                if "failure_attribution" not in clean_ov:
                    out["failure_attribution"] = _derive_attribution(out)

    return out


# ---------- 統計、Wilson 信賴區間與回溯對帳 ----------

def wilson_ci(k, n, z=1.96):
    """純標準庫計算 Wilson score 信賴區間，回傳 [lo, hi]（0..1 浮點數）。"""
    if n <= 0:
        return [0.0, 0.0]
    k = max(0, min(int(k), int(n)))
    n = float(n)
    p = k / n
    z2 = float(z) * float(z)
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (float(z) / denom) * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return [round(max(0.0, min(1.0, center - half)), 4), round(max(0.0, min(1.0, center + half)), 4)]


def rate(rows):
    return (sum(1 for r in rows if r.get("first_pass")) / len(rows)) if rows else None


def trial_classes(tr):
    """試行的類別：class 可以是單一類別或清單（gpt-shadow 同時看 Sol 與 Astra）。"""
    c = (tr or {}).get("class")
    return [x for x in c if isinstance(x, str)] if isinstance(c, list) else ([c] if isinstance(c, str) else [])


def _median(vals):
    vals = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(statistics.median(vals), 1) if vals else None


def record_family(p, pol=None):
    """紀錄實際用的模型屬於哪一家（看 judged_model，沒有就看 model；antigravity-opus 跑的是 Claude 的模型，算 claude）。"""
    cls = ((pol or {}).get("model_classes") or {}).get(p.get("class")) or {}
    return class_family({"model": p.get("judged_model") or p.get("model") or cls.get("model"), "driver": cls.get("driver")})


def record_time(p):
    """紀錄的 ts 轉成有時區的 datetime；沒有或讀不懂回 None（沒時區的當 UTC）。"""
    try:
        dt = datetime.fromisoformat(str(p.get("ts") or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


_TIME_FLOOR = datetime.min.replace(tzinfo=UTC)
_OK_ORDER = {False: 0, None: 1, True: 2}


def sample_order_key(p):
    """試行樣本「最早一筆」的排序鍵（2026-12-01 PR #30 第三輪複審 P1：不能用 ts 字串排序，+08:00 與 Z 混用會選錯）：
    ts 解析成有時區的時間比；讀不懂時間的排最後；同一刻的多筆先取失敗（model_ok False → None → True），
    寧可保守少算通過，也不讓同秒的成功把失敗蓋掉；最後以內容排序讓結果固定。"""
    t = record_time(p)
    return (t is None, t or _TIME_FLOOR, _OK_ORDER.get(p.get("model_ok"), 1),
            json.dumps(p, sort_keys=True, ensure_ascii=False, default=str))


def sample_work_key(p):
    """工作包識別鍵：(專案, work_id)。缺少專案的舊紀錄獨立於有專案的紀錄；斷路器佔位符 __unscoped__ 不視為具名工作包。"""
    wid = p.get("work_id")
    if not wid or wid == UNSCOPED_REVIEW_WORK_ID:
        return None
    return (p.get("project"), wid)


def is_output_version(p):
    """這筆紀錄有沒有產出一版：跳過（verdict=skipped）又沒有缺陷證據（model_ok 是 None，例如撞額度沒做出東西）的重派
    不算新版，不能拿來切斷前一版的審查（第三輪複審 P2）。其他判不清的（未驗證、基礎設施問題）照樣當新版，
    寧可少配審查也不把新版的審查算給舊版。"""
    return not (p.get("verdict") == "skipped" and p.get("model_ok") is None)


def linked_cross_reviews(projected, pol=None, exclude_trial=None):
    """以 (專案, work_id) 連結實地 reviewer／judge 的被審物結論：
    工作包 → [(審查者家族, subject_pass, 審查時間)]。另在 None 鍵下記每個工作包的產出版本：
    工作包 → (排好的產出時間, 有沒有讀不懂時間的產出)，只算真的有產出的非審查紀錄（is_output_version），
    讓呼叫端只把審查配給它審的那一版（2026-12-01 PR #30 複審 P1：審查時間早於產出、或之後又有新一版產出，都不算）。
    是不是跨家由呼叫端對照被審那筆的家族判斷（同家或實驗審查不算真缺陷證據）。"""
    out, versions, bad = {}, {}, set()
    for p in projected:
        key = sample_work_key(p)
        if key is None or p.get("origin") != "field":
            continue
        if p.get("role") in ("reviewer", "judge"):
            if p.get("subject_pass") is not None and (exclude_trial is None or p.get("effort_trial") != exclude_trial):
                out.setdefault(key, []).append((record_family(p, pol), p["subject_pass"], record_time(p)))
        elif is_output_version(p):
            t = record_time(p)
            if t is None:
                bad.add(key)
            else:
                versions.setdefault(key, []).append(t)
    out[None] = {k: (sorted(versions.get(k, ())), k in bad) for k in set(versions) | bad}
    return out


def reviews_of_version(p, reviews):
    """p 這一版產出的審查結論清單 [(家族, subject_pass)]：審查時間在 p 之後、早於同工作包的下一版。
    版本界線判不清就一律不配（寧可少算已審，也不把別版的審查算進來；2026-12-01 PR #30 第三輪複審 P1，log 只記到秒）：
    p 或審查沒有可讀的時間、同工作包有讀不懂時間的產出、有別的產出跟 p 同一秒；審查跟 p 同一秒時，
    只有 p 是這個工作包的第一版才算（不然分不出審的是 p 還是前一版）。"""
    key = sample_work_key(p)
    start = record_time(p)
    if key is None or start is None:
        return []
    times, has_bad = (reviews.get(None) or {}).get(key, ((), False))
    if has_bad or sum(1 for v in times if v == start) > 1:
        return []
    has_prev = any(v < start for v in times)
    later = [v for v in times if v > start]
    end = later[0] if later else None
    return [(f, ok) for f, ok, t in reviews.get(key) or ()
            if t is not None and (t > start or (t == start and not has_prev)) and (end is None or t < end)]


def defect_evidence(rows, reviews, pol=None):
    """跨家審查確認的真缺陷：每筆被審物看 review_findings（審查確認的 P0／P1 數）或審這一版的實地跨家審查
    （reviews_of_version）；回 (已審筆數, 有真缺陷的筆數)。"""
    reviewed, defects = 0, 0
    for p in rows:
        rf = p.get("review_findings")
        fam = record_family(p, pol)
        linked = [ok for f, ok in reviews_of_version(p, reviews) if f != fam]
        if rf is None and not linked:
            continue
        reviewed += 1
        if (isinstance(rf, int) and not isinstance(rf, bool) and rf > 0) or False in linked:
            defects += 1
    return reviewed, defects


def effort_trial_stats(name, tr, projected, pol=None):
    """降檔閘的兩臂對照：只算帶 effort_trial 標記的實地紀錄（避免挑選偏差），臂看派出去的 thinking。
    每個 work_id 只算一次（同一個工作包重複記、或兩臂都記到同一個 work_id 時，取最早那筆的臂）。
    指標：一次通過率＋Wilson、跨家審查確認的真缺陷率（已審樣本：有 review_findings，或同 work_id 的實地、不同家
    審查者紀錄；同家或 origin 不是 field 的審查不算）、升級次數、中位耗時。
    判定照已定案門檻：真缺陷率 Wilson 區間要重疊（沒重疊就不建議，低檔較低也一樣，要放寬先改門檻）。
    達標只印「建議降檔，等你拍板」，絕不自動改個人層 effort_overrides。"""
    arm, base = tr.get("arm"), tr.get("baseline")
    tagged = [p for p in projected if p.get("effort_trial") == name and p.get("origin", "field") == "field"
              and p.get("verdict") != "skipped" and p.get("class") == tr.get("class")
              and p.get("thinking") in (arm, base) and p.get("model_ok") is not None]
    tagged.sort(key=sample_order_key)
    seen_work, seen_raw, unique, dropped = set(), set(), [], dict.fromkeys((arm, base), 0)
    for p in tagged:
        wid = sample_work_key(p)
        if wid:
            if wid in seen_work:
                dropped[p["thinking"]] += 1
                continue
            seen_work.add(wid)
        else:
            rkey = json.dumps(p, sort_keys=True, ensure_ascii=False, default=str)
            if rkey in seen_raw:
                dropped[p["thinking"]] += 1
                continue
            seen_raw.add(rkey)
        unique.append(p)
    reviews = linked_cross_reviews(projected, pol, exclude_trial=name)

    def arm_stats(th):
        rows = [p for p in unique if p.get("thinking") == th]
        n = len(rows)
        fp = sum(1 for p in rows if p.get("first_pass") is True)
        reviewed, defects = defect_evidence(rows, reviews, pol)
        return {"thinking": th, "n": n, "first_pass": fp, "first_pass_rate": (fp / n) if n else None,
                "wilson_ci": wilson_ci(fp, n), "reviewed_n": reviewed, "defects": defects,
                "defect_rate": (defects / reviewed) if reviewed else None,
                "defect_wilson_ci": wilson_ci(defects, reviewed), "duplicates_dropped": dropped[th],
                "escalations": sum(_safe_int(p.get("escalations"), 0) for p in rows),
                "median_duration_sec": _median(p.get("duration_sec") for p in rows)}

    a, b = arm_stats(arm), arm_stats(base)
    need, need_rev = tr.get("min_samples", 20), tr.get("min_reviewed", 10)
    max_gap, min_speed = tr.get("max_gap_pp", 10), tr.get("min_speedup_pct", 30)
    gap = None
    if a["first_pass_rate"] is not None and b["first_pass_rate"] is not None:
        gap = round((b["first_pass_rate"] - a["first_pass_rate"]) * 100, 1)
    speedup = None
    if a["median_duration_sec"] is not None and b["median_duration_sec"]:
        speedup = round((b["median_duration_sec"] - a["median_duration_sec"]) / b["median_duration_sec"] * 100, 1)
    recommend = False
    if a["n"] < need or b["n"] < need:
        verdict = f"樣本不足：{arm} 有 {a['n']} 筆、{base} 有 {b['n']} 筆，各要 {need} 筆"
    elif gap >= max_gap:
        verdict = f"維持 {base}：{arm} 一次通過率低 {gap} 個百分點（門檻 {max_gap}）"
    elif a["reviewed_n"] < need_rev or b["reviewed_n"] < need_rev:
        verdict = (f"審查樣本不足：{arm} 已審 {a['reviewed_n']} 筆、{base} 已審 {b['reviewed_n']} 筆，各要 {need_rev} 筆"
                   "（--review-findings 或同 --work 的審查者 --subject-pass）")
    elif a["defect_wilson_ci"][0] > b["defect_wilson_ci"][1]:
        verdict = (f"維持 {base}：{arm} 的真缺陷率顯著較高（Wilson 區間 {a['defect_wilson_ci']} 對 "
                   f"{b['defect_wilson_ci']}，沒有重疊）")
    elif a["defect_wilson_ci"][1] < b["defect_wilson_ci"][0]:
        verdict = (f"暫不建議：真缺陷率 Wilson 區間沒有重疊（{arm} {a['defect_wilson_ci']} 對 {base} {b['defect_wilson_ci']}）；"
                   f"已定案門檻要求區間重疊，{arm} 較低也先不判，要接受請先改門檻")
    elif speedup is None:
        verdict = "缺耗時：兩臂都要記 --duration-sec 才能判斷快多少"
    elif speedup < min_speed:
        verdict = f"維持 {base}：{arm} 中位耗時只快 {speedup}%（門檻 {min_speed}%）"
    else:
        recommend = True
        verdict = (f"建議降檔，等你拍板：{arm} 一次通過率差 {gap} 個百分點（門檻 {max_gap}）、"
                   f"真缺陷率 Wilson 區間重疊、中位耗時快 {speedup}%；要改請自己調個人層 effort_overrides，這裡不自動改")
    return [{"kind": "effort", "class": tr.get("class"), "levels": list(tr.get("levels") or []),
             "arm": a, "baseline": b, "gap_pp": gap, "speedup_pct": speedup,
             "verdict": verdict, "recommend": recommend, "revert": False, "promote": False,
             "raw_trial_rate": a["first_pass_rate"], "wilson_ci": a["wilson_ci"]}]


def brief_block_trial_stats(name, tr, projected, pol=None):
    """深化區塊試行（kind: brief_block，如 ambitious-brief）的兩臂對照：
    實驗臂（control=False，注入外部證偽判準段）對上對照臂（control=True，不注入），只算帶 trial==name 的實地可評樣本。
    退役／轉正門檻（Stage 2 裁決 P1-D1 / D 軸）：兩臂各 >= min_samples（20）、已審各 >= min_reviewed（10）；
    實驗臂真缺陷率 Wilson 95% 區間上界 < 對照臂下界才建議轉正；若實驗臂中位耗時增幅 >= max_duration_overhead_pct（30%）
    且真缺陷率無顯著改善，或達標後 Wilson 區間重疊／實驗臂較高則建議退役。"""
    allowed_tasks = set(tr.get("tasks") or [])
    tagged = [p for p in projected if p.get("trial") == name and p.get("origin", "field") == "field"
              and p.get("verdict") != "skipped" and p.get("role", "author") == "author"
              and (not allowed_tasks or p.get("task") in allowed_tasks) and p.get("model_ok") is not None]
    tagged.sort(key=sample_order_key)
    seen_work, unique, dropped = set(), [], {"block": 0, "control": 0}
    for p in tagged:
        arm_k = "control" if p.get("control") else "block"
        wid = sample_work_key(p)
        if not wid or wid in seen_work:
            dropped[arm_k] += 1
            continue
        seen_work.add(wid)
        unique.append(p)
    reviews = linked_cross_reviews(projected, pol)

    def arm_stats(is_ctrl):
        rows = [p for p in unique if bool(p.get("control")) is is_ctrl]
        n = len(rows)
        fp = sum(1 for p in rows if p.get("first_pass") is True)
        reviewed, defects = defect_evidence(rows, reviews, pol)
        lbl = "control" if is_ctrl else "block"
        return {"arm": lbl, "n": n, "first_pass": fp, "first_pass_rate": (fp / n) if n else None,
                "wilson_ci": wilson_ci(fp, n), "reviewed_n": reviewed, "defects": defects,
                "defect_rate": (defects / reviewed) if reviewed else None,
                "defect_wilson_ci": wilson_ci(defects, reviewed), "duplicates_dropped": dropped[lbl],
                "median_duration_sec": _median(p.get("duration_sec") for p in rows)}

    a, b = arm_stats(False), arm_stats(True)
    need, need_rev = tr.get("min_samples", 20), tr.get("min_reviewed", 10)
    max_ov = tr.get("max_duration_overhead_pct", 30)
    overhead = None
    if a["median_duration_sec"] is not None and b["median_duration_sec"]:
        overhead = round((a["median_duration_sec"] - b["median_duration_sec"]) / b["median_duration_sec"] * 100, 1)
    promote, revert = False, False
    if a["n"] < need or b["n"] < need:
        verdict = f"樣本不足：注入臂有 {a['n']} 筆、對照臂有 {b['n']} 筆，各要 {need} 筆"
    elif a["reviewed_n"] < need_rev or b["reviewed_n"] < need_rev:
        verdict = f"審查樣本不足：注入臂已審 {a['reviewed_n']} 筆、對照臂已審 {b['reviewed_n']} 筆，各要 {need_rev} 筆"
    elif a["defect_wilson_ci"][1] < b["defect_wilson_ci"][0]:
        promote = True
        verdict = (f"達轉正門檻，等你拍板：注入臂真缺陷率 Wilson 95% 區間 {a['defect_wilson_ci']} "
                   f"整段低於對照臂 {b['defect_wilson_ci']}（耗時增幅 {overhead if overhead is not None else '未知'}%）")
    elif overhead is not None and overhead >= max_ov:
        revert = True
        verdict = (f"建議退役，等你拍板：注入臂中位耗時增加 {overhead}%（門檻 {max_ov}%）"
                   f"且真缺陷率未顯著優於對照臂（{a['defect_wilson_ci']} 對 {b['defect_wilson_ci']}）")
    else:
        revert = True
        verdict = (f"建議退役，等你拍板：真缺陷率 Wilson 95% 區間重疊或未改善（注入臂 {a['defect_wilson_ci']} "
                   f"對 對照臂 {b['defect_wilson_ci']}），未達轉正門檻")
    return [{"kind": "brief_block", "tasks": list(tr.get("tasks") or []), "arm": a, "baseline": b,
             "overhead_pct": overhead, "verdict": verdict, "promote": promote, "revert": revert,
             "raw_trial_rate": a["first_pass_rate"], "wilson_ci": a["wilson_ci"]}]


def dedupe_samples(rows, by_work=True):
    """試行樣本去重（2026-12-01 PR #30 複審 P1：同一筆紀錄重放 20 次不能湊滿門檻）：照 sample_order_key 排
    （解析後的時間，同一刻先取失敗），by_work 時每個 (專案, work_id) 只留最早一筆；沒有 work_id 的只去掉內容完全相同的重複紀錄。"""
    seen, out = set(), []
    for p in sorted(rows, key=sample_order_key):
        wk = sample_work_key(p) if by_work else None
        key = ("w", wk) if wk else ("r", json.dumps(p, sort_keys=True, ensure_ascii=False, default=str))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def trial_sample_ok(pol, name, r, check_model=True):
    """require_tag 的試行（gpt-shadow）只收這種紀錄：帶這個試行標記（brief → pending → log 帶入，或 log --trial）、
    那一級有同類別、同檔位、標這個試行而且接這個任務的路由選項、角色跟路由角色一樣（verify 是 reviewer，其他是 author）、
    實際模型（judged_model）就是這個類別的模型。試行外的紀錄（沒標記、檔位或角色不對、中途換模型）一律不算。
    check_model=False 給額度統計用：撞額度後換手、judged_model 改掉的派送仍算，但路由、檔位、角色照樣要對得上。"""
    if r.get("trial") != name:
        return False
    lv = (pol.get("levels") or {}).get(r.get("level")) or {}
    th = r.get("judged_thinking") or r.get("thinking")
    if not check_model:
        th = r.get("thinking") or th
    if not any(o.get("trial") == name and o.get("class") == r.get("class") and o.get("thinking") == th
               and (not o.get("tasks") or r.get("task") in o["tasks"]) for o in lv.get("route") or []):
        return False
    if r.get("role") != ("reviewer" if r.get("task") == "verify" else "author"):
        return False
    if not check_model:
        return True
    model = ((pol.get("model_classes") or {}).get(r.get("class")) or {}).get("model")
    return (r.get("judged_model") or r.get("model")) == model


def stats(pol, rows, annotations=None):
    """雙視圖統計：保留舊版依 (level, class) 的原始 table 相容舊呼叫端，
    並新增依 (level, judged_model, judged_thinking) 的去噪 clean_table、infra_summary、verify_summary、attribution_counts；
    trials 改以去噪 model_ok（origin=='field' 且 model_ok is not None）判定，並附 raw_trial_rate 與 wilson_ci。"""
    judged = [r for r in rows if r.get("verdict") != "skipped"]
    groups = {}
    for r in judged:
        groups.setdefault((r.get("level"), r.get("class")), []).append(r)
    table = [{"level": lv, "class": c, "n": len(g), "first_pass_rate": rate(g),
              "escalated": sum(1 for r in g if r.get("escalations"))} for (lv, c), g in sorted(groups.items(), key=str)]

    legacy_counts = {}
    for r in rows:
        lk = legacy_record_fingerprint(r)
        if lk and lk != "|||":
            legacy_counts[lk] = legacy_counts.get(lk, 0) + 1
    ambiguous_legacy = {k for k, c in legacy_counts.items() if c > 1}
    projected = [project_record(r, annotations=annotations, pol=pol, ambiguous_legacy_keys=ambiguous_legacy) for r in rows]

    # 1. 去噪模型良率表：依 (level, judged_model, judged_thinking) 分組，只計 origin == "field" 且 model_ok is not None
    clean_field = [p for p in projected if p.get("origin") == "field" and p.get("model_ok") is not None]
    c_groups = {}
    for p in clean_field:
        key = (p.get("level"), p.get("judged_model") or p.get("model"), p.get("judged_thinking") or p.get("thinking"))
        c_groups.setdefault(key, []).append(p)
    clean_table = []
    for (lv, jm, jt), g in sorted(c_groups.items(), key=lambda kv: tuple(str(x or "") for x in kv[0])):
        n = len(g)
        ok_n = sum(1 for p in g if p.get("model_ok") is True)
        ci = wilson_ci(ok_n, n)
        durs = [float(p["duration_sec"]) for p in g if isinstance(p.get("duration_sec"), (int, float))]
        clean_table.append({
            "level": lv,
            "model": jm,
            "judged_model": jm,
            "thinking": jt,
            "judged_thinking": jt,
            "n": n,
            "ok": ok_n,
            "model_ok_rate": ok_n / n if n else None,
            "wilson_ci": ci,
            "low_sample": n < 20,
            "ceiling_warn": bool(n >= 20 and ci[0] > 0.85),
            "median_duration_sec": round(statistics.median(durs), 1) if durs else None,
        })

    # 2. 基礎設施損耗彙總：依 (instance, channel) 分組
    i_groups = {}
    for p in projected:
        ikey = (p.get("instance") or "unknown", p.get("channel") or "unknown")
        i_groups.setdefault(ikey, []).append(p)
    infra_summary = []
    for (inst, ch), g in sorted(i_groups.items(), key=str):
        ic = sum(1 for p in g if p.get("infra_issue") is not None)
        by_issue = {}
        for p in g:
            iss = p.get("infra_issue")
            if iss:
                by_issue[iss] = by_issue.get(iss, 0) + 1
        infra_summary.append({
            "instance": inst,
            "channel": ch,
            "total": len(g),
            "infra_count": ic,
            "infra_rate": round(ic / len(g), 4) if g else 0.0,
            "issues": by_issue,
        })

    # 3. 審查抓蟲率統計
    rev_rows = [p for p in projected if p.get("origin") == "field" and p.get("role") == "reviewer"]
    rev_eval = [p for p in rev_rows if p.get("subject_pass") is not None]
    rev_caught = sum(1 for p in rev_eval if p.get("subject_pass") is False)
    verify_summary = {
        "reviewer_total": len(rev_rows),
        "evaluated_n": len(rev_eval),
        "caught_n": rev_caught,
        "catch_rate": round(rev_caught / len(rev_eval), 4) if rev_eval else None,
        "wilson_ci": wilson_ci(rev_caught, len(rev_eval)) if rev_eval else [0.0, 0.0],
        "reviewer_model_ok_n": sum(1 for p in rev_rows if p.get("model_ok") is True),
    }

    # 4. 歸因類別計數
    attribution_counts = {}
    for p in projected:
        attr = p.get("failure_attribution") or "clean_pass"
        attribution_counts[attr] = attribution_counts.get(attr, 0) + 1

    # 5. 試行判定：改以去噪 model_ok 為基準，附 raw_trial_rate 與 wilson_ci
    #    class 可以是清單（gpt-shadow）；group_by 再依類別、角色分開看；goal: promote 印轉正建議；kind: effort 是降檔閘
    trials = {}
    for name, tr in (pol.get("trials") or {}).items():
        if tr.get("kind") == "effort":
            trials[name] = effort_trial_stats(name, tr, projected, pol)
            continue
        if tr.get("kind") == "brief_block":
            trials[name] = brief_block_trial_stats(name, tr, projected, pol)
            continue
        tcls = trial_classes(tr)
        group_by = [g for g in (tr.get("group_by") or []) if g in TRIAL_GROUP_KEYS]
        promote = tr.get("goal") == "promote"
        label_all = "、".join(tcls)
        tagged_only = bool(tr.get("require_tag"))

        def in_trial(r, name=name, tagged_only=tagged_only):
            if tagged_only:
                return trial_sample_ok(pol, name, r)
            # 非 require_tag 試行（如 sonnet-trial）：一般程式碼審查者（role=reviewer 且非 verify）不混入作者／基準統計
            return not (r.get("role") == "reviewer" and r.get("task") != "verify")
        clean_mine = [p for p in clean_field if p.get("class") in tcls and in_trial(p)]
        raw_mine = [r for r in judged if r.get("class") in tcls and in_trial(r)]
        # 額度證據看這個試行標記、而且派送時路由、檔位、角色對得上的實地派送（撞額度後換手給別的類別、judged_model
        # 改掉的也算，所以不比對實際模型；試行外檔位帶標記也不算，2026-12-01 PR #30 複審 P2）
        quota_rows = dedupe_samples([p for p in projected if p.get("origin") == "field" and p.get("class") in tcls
                                     and trial_sample_ok(pol, name, p, check_model=False)], by_work=False)
        reviews = linked_cross_reviews(projected, pol) if tagged_only else {}
        keys = sorted({(p.get("level"),) + tuple(p.get(g) for g in group_by) for p in (clean_mine or raw_mine)}, key=str)
        per = []
        for key in keys:
            lv, sub = key[0], dict(zip(group_by, key[1:]))

            def match(r, lv=lv, sub=sub):
                return r.get("level") == lv and all(r.get(g) == v for g, v in sub.items() if g != "class")

            def mine_cls(r, sub=sub):
                return "class" not in sub or r.get("class") == sub["class"]
            label = sub.get("class") or label_all
            # 樣本去重：每個 work_id 只算最早一筆、完全相同的重複紀錄只算一筆（require_tag 的試行與基準都套）
            a = [p for p in clean_mine if match(p) and mine_cls(p)]
            b = [p for p in clean_field if p.get("class") == tr["baseline"] and match(p) and (tagged_only or in_trial(p))]
            raw_a = [r for r in raw_mine if match(r) and mine_cls(r)]
            raw_b = [r for r in judged if r.get("class") == tr["baseline"] and match(r) and (tagged_only or in_trial(r))]
            if tagged_only:
                a, b, raw_a, raw_b = (dedupe_samples(x) for x in (a, b, raw_a, raw_b))
            ok_a = sum(1 for p in a if p.get("model_ok") is True)
            ok_b = sum(1 for p in b if p.get("model_ok") is True)
            ra = (ok_a / len(a)) if a else None
            rb = (ok_b / len(b)) if b else None
            ci_a = wilson_ci(ok_a, len(a))
            ci_b = wilson_ci(ok_b, len(b))
            gap = None if ra is None or rb is None else round((rb - ra) * 100, 1)
            evidence = {}
            if tagged_only:  # 轉正證據（實測報告第三層）：Wilson 區間之外，附跨家審查確認的真缺陷與額度問題
                rev_n, def_n = defect_evidence(a, reviews, pol)
                quota_n = sum(1 for p in quota_rows if match(p) and mine_cls(p) and p.get("infra_issue") in QUOTA_INFRA)
                evidence = {"reviewed_n": rev_n, "defects": def_n, "quota_issues": quota_n}
            promote_ok = False
            if len(a) < tr["min_samples"]:
                verdict = f"樣本不足：{label} 有 {len(a)} 筆，要 {tr['min_samples']} 筆"
            elif len(b) < tr.get("min_baseline", 1):
                verdict = f"基準不足：{tr['baseline']} 在這一組有 {len(b)} 筆，要 {tr.get('min_baseline', 1)} 筆（見 trials.{name}.note）"
            elif promote:
                if gap >= tr["max_gap_pp"]:
                    verdict = f"不轉正：{label} 比 {tr['baseline']} 低 {gap} 個百分點（門檻 {tr['max_gap_pp']}）"
                elif ci_a[1] < ci_b[0]:
                    verdict = f"不轉正：{label} 的 Wilson 95% 區間整段低於 {tr['baseline']}（{ci_a} 對 {ci_b}）"
                else:
                    promote_ok = True
                    verdict = (f"達轉正門檻，等你拍板：{label} 差距 {gap} 個百分點，低於門檻 {tr['max_gap_pp']}，"
                               f"Wilson 區間 {ci_a} 對 {ci_b}")
                    if evidence:
                        defect_s = (f"已審 {evidence['reviewed_n']} 筆、確認 {evidence['defects']} 筆" if evidence["reviewed_n"]
                                    else "還沒有跨家審查樣本（待補）")
                        verdict += f"；真缺陷：{defect_s}；額度或限速問題 {evidence['quota_issues']} 筆"
            elif gap >= tr["max_gap_pp"]:
                verdict = f"退回：{label} 比 {tr['baseline']} 低 {gap} 個百分點（門檻 {tr['max_gap_pp']}）"
            else:
                verdict = f"繼續試行：差距 {gap} 個百分點，低於門檻 {tr['max_gap_pp']}"
            per.append({
                "level": lv,
                **{f"group_{g}": v for g, v in sub.items()},
                "trial_n": len(a),
                "trial_rate": ra,
                "raw_trial_n": len(raw_a),
                "raw_trial_rate": rate(raw_a),
                "wilson_ci": ci_a,
                "baseline_n": len(b),
                "baseline_rate": rb,
                "raw_baseline_rate": rate(raw_b),
                "baseline_wilson_ci": ci_b,
                "gap_pp": gap,
                "verdict": verdict,
                "revert": verdict.startswith("退回"),
                "promote": promote_ok,
                **evidence,
            })
        trials[name] = per or [{
            "verdict": f"樣本不足：{label_all} 還沒有紀錄",
            "revert": False,
            "promote": False,
            "raw_trial_rate": None,
            "wilson_ci": [0.0, 0.0],
        }]

    return {
        "total": len(rows),
        "judged": len(judged),
        "clean_judged": len(clean_field),
        "table": table,
        "clean_table": clean_table,
        "infra_summary": infra_summary,
        "verify_summary": verify_summary,
        "attribution_counts": attribution_counts,
        "trials": trials,
    }


def backfill_audit(path, annotations=None, pol=None, limit=30, *, ann_bad_lines=0, ann_invalid_fields=0):
    """唯讀對帳：計算原 log.jsonl SHA-256 並執行讀取期投影，彙總歸因分布、舊指紋鍵碰撞警示與前 limit 筆真模型缺陷／複合缺陷。"""
    p = Path(path)
    before_sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    rows, bad = read_log(p)
    legacy_indices = {}
    for idx, r in enumerate(rows, 1):
        lk = legacy_record_fingerprint(r)
        if lk and lk != "|||":
            legacy_indices.setdefault(lk, []).append(idx)
    ambiguous_legacy = {k for k, idxs in legacy_indices.items() if len(idxs) > 1}
    annotation_collisions = [
        {"legacy_key": k, "indices": idxs, "in_annotations": bool(annotations and k in annotations)}
        for k, idxs in sorted(legacy_indices.items())
        if len(idxs) > 1
    ]
    attribution_counts = {}
    defects = []
    v1_count, v2_count, annotated_count = 0, 0, 0
    for idx, r in enumerate(rows, 1):
        if _safe_int(r.get("schema_version"), 0) >= 2:
            v2_count += 1
        else:
            v1_count += 1
        proj = project_record(r, annotations=annotations, pol=pol, ambiguous_legacy_keys=ambiguous_legacy)
        if "annotation" in (proj.get("inferred") or []):
            annotated_count += 1
        attr = proj.get("failure_attribution") or "clean_pass"
        attribution_counts[attr] = attribution_counts.get(attr, 0) + 1
        if proj.get("model_ok") is False or attr in ("model_defect", "compound_defect"):
            defects.append({
                "index": idx,
                "fingerprint": record_fingerprint(r),
                "ts": proj.get("ts"),
                "task": proj.get("task"),
                "level": proj.get("level"),
                "class": proj.get("class"),
                "judged_model": proj.get("judged_model"),
                "judged_thinking": proj.get("judged_thinking"),
                "verdict": proj.get("verdict"),
                "failure_attribution": attr,
                "defect_kind": proj.get("defect_kind"),
                "infra_issue": proj.get("infra_issue"),
                "scope": proj.get("scope"),
                "note": proj.get("note"),
            })
    after_sha = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    return {
        "log_path": str(p),
        "log_sha256": before_sha,
        "after_sha256": after_sha,
        "zero_mutation": before_sha == after_sha,
        "total": len(rows),
        "unreadable_lines": bad,
        "v1_count": v1_count,
        "v2_count": v2_count,
        "annotated_count": annotated_count,
        "annotation_bad_lines": ann_bad_lines,
        "annotation_invalid_fields": ann_invalid_fields,
        "annotation_collisions": annotation_collisions,
        "attribution_counts": attribution_counts,
        "defect_total": len(defects),
        "defects": defects[: max(0, int(limit))],
    }


# ---------- 本週 Claude 用量 ----------

def usage_path(state):
    return Path(state) / "dispatch" / "claude-usage.json"


def config_dir(override=None):
    """這個 Claude Code 用的設定資料夾：不同帳號常用不同的 CLAUDE_CONFIG_DIR，快照依它分開。"""
    raw = override or os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    p = Path(raw).expanduser()
    try:
        return str(p.resolve())
    except OSError:
        return str(p.absolute())


def _find_snap(doc, target):
    if target in doc:
        return doc[target]
    norm_t = os.path.normcase(str(Path(target)))
    best = None
    for k, v in doc.items():
        if (
            isinstance(v, dict)
            and os.path.normcase(str(Path(k))) == norm_t
            and (best is None or (v.get("recorded_at") or 0) > (best.get("recorded_at") or 0))
        ):
            best = v
    return best


def capture(state, payload, now=None, target_dir=None):
    """狀態列的 JSON 輸入 → 存下 rate_limits 的快照（依設定資料夾分開）。沒有 rate_limits 就不動。"""
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict) or not limits:
        return None
    snap = {k: limits[k] for k in ("five_hour", "seven_day") if isinstance(limits.get(k), dict)}
    if not snap:
        return None
    snap["recorded_at"] = int(now or time.time())
    snap["model"] = ((payload.get("model") or {}).get("id") if isinstance(payload.get("model"), dict) else None)
    key = config_dir(target_dir)
    norm_k = os.path.normcase(key)
    base = Path(state)
    path = usage_path(base)
    with file_lock.reentrant_file_lock(base / "locks" / "claude-usage.lock"):
        doc = {}
        if path.is_file():
            try:
                parsed = json.loads(retry(path.read_bytes).decode("utf-8-sig"))
                if isinstance(parsed, dict):
                    doc = parsed
            except (OSError, ValueError):
                doc = {}
        for old in [k for k in doc if k != key and os.path.normcase(str(Path(k))) == norm_k]:
            doc.pop(old, None)
        doc[key] = snap
        file_lock.atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return snap


def instance_usage(q, threshold):
    """account_pool.claude_quotas 的一列 → weekly_usage 同形狀的結果（給「這次要派的實例」判門檻）。"""
    if not q or q.get("weekly_used_pct") is None or q.get("over_threshold") is None:
        return {"status": "unknown", "pct": None, "over": None, "threshold": threshold, "instance": (q or {}).get("instance"),
                "source": (q or {}).get("source"), "why": (q or {}).get("why") or "沒有這個實例的額度快照"}
    pct = float(q["weekly_used_pct"])
    return {"status": q.get("status") or "ok", "pct": pct, "over": pct >= threshold, "threshold": threshold,
            "instance": q.get("instance"), "source": q.get("source"), "resets_at": q.get("weekly_resets_at"),
            "age_hours": q.get("age_hours"), "why": q.get("why")}


def weekly_usage(state, threshold, now=None, which=None, instance=None, quotas=None):
    """本週 Claude 用量：{status: ok|stale|unknown, pct, over, resets_at, age_hours, why}。
    unknown 時 over 是 None：不知道就不要假設已達門檻。
    給 instance 時對那個實例判定，來源跟 weekly-first 相同（account_pool.claude_quotas：狀態列快照、T3 快取、手動登記取最新）；
    quotas 沒給就現算。沒給 instance 才是舊行為：只看這個行程的 CLAUDE_CONFIG_DIR 的狀態列快照。"""
    if instance is not None:
        if quotas is None:
            import account_pool
            import accounts
            data, sdir, _, folder = context()
            pol_doc = effective_policy(policy(data), state or sdir)
            mine = effective_personal(folder, state=state or sdir, data=data, pol=pol_doc)
            rows = accounts.registry(accounts.t3_instances(), mine, accounts.load_terms(data), pol=pol_doc)
            quotas = account_pool.claude_quotas(state, rows, mine, threshold)
        return instance_usage(next((q for q in quotas if q.get("instance") == instance), None), threshold)
    now = now or time.time()
    path = usage_path(state)
    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        doc = {}
    snap = _find_snap(doc, config_dir(which))
    week = (snap or {}).get("seven_day") or {}
    if not snap or "used_percentage" not in week:
        return {"status": "unknown", "pct": None, "over": None, "threshold": threshold,
                "why": "沒有快照：Claude Code 的狀態列沒有接 dispatch.py statusline，或這個帳號不是訂閱制（rate_limits 只有 Pro、Max、Ultra）"}
    if week.get("resets_at") and week["resets_at"] <= now:
        return {"status": "unknown", "pct": None, "over": None, "threshold": threshold, "why": "快照的這一週已經重置，還沒有新的快照"}
    age = round((now - snap.get("recorded_at", now)) / 3600, 1)
    pct = float(week["used_percentage"])
    return {"status": "stale" if age > STALE_HOURS else "ok", "pct": pct, "over": pct >= threshold, "threshold": threshold,
            "resets_at": week.get("resets_at"), "age_hours": age,
            "why": f"快照是 {age} 小時前的，實際用量可能更高" if age > STALE_HOURS else None}


# ---------- 輸出 ----------

def quota_summary_text(quotas, threshold, native=None):
    """show 第 2 行：每個 Claude 實例本週用量對門檻（跟 weekly-first 同一個來源），加上這段對話自己（native）的狀態列快照。"""
    parts = []
    for q in quotas or []:
        if q.get("enabled") is False and not q.get("auto"):
            parts.append(f"{q['instance']} 已停用")
            continue
        u = instance_usage(q, threshold)
        if u["over"] is None:
            parts.append(f"{q['instance']} 未知")
        else:
            parts.append(f"{q['instance']} {u['pct']:.0f}%（{'已達' if u['over'] else '未達'}"
                         + ("，舊資料" if u["status"] == "stale" else "") + "）")
    if native and native.get("over") is not None:
        parts.append(f"native {native['pct']:.0f}%（{'已達' if native['over'] else '未達'}）")
    if not parts:
        return usage_text(native) if native else f"本週 Claude 用量：沒有任何實例的快照。不要假設已達 {threshold}%。"
    return f"本週 Claude 用量（門檻 {threshold}%，對這次要派的實例判定；未知不假設已達）：" + "、".join(parts)


def usage_text(u):
    if u["status"] == "unknown":
        return f"本週 Claude 用量：未知（{u['why']}）。不要假設已達 {u['threshold']}%。"
    return (f"本週 Claude 用量：{u['pct']:.0f}%（門檻 {u['threshold']}%，{'已達' if u['over'] else '未達'}）"
            + (f"；{u['why']}" if u["why"] else ""))


def channel_lines(pol):
    """管道一覽：每個管道印 use 的第一句。完整寫法（t3_cli 的指令、限制）在 dispatch-policy.md 的 channels。"""
    lines = ["\n管道（完整用法看 data/rules/dispatch-policy.md 的 channels）："]
    for name, ch in (pol.get("channels") or {}).items():
        use = " ".join(str((ch or {}).get("use", "")).split())
        lines.append(f"  {name}：{use.split('。')[0]}")
    return lines


def antigravity_lines(pol, mine=None):
    """派給 Antigravity 時用哪個管道（照使用者偏好 visibility）、任務說明要寫的四件事與驗收方式。"""
    t = pol.get("antigravity_turns") or {}
    if not t:
        return []
    lines = []
    if pol.get("visibility"):
        v = visibility(pol, mine)
        src = "profile 的 dispatch.md" if v["source"] == "profile" else "沒有設定，用政策的預設"
        lines.append(f"\n派給 Antigravity 的管道：偏好 {v['mode']}（{src}）：{v['desc']}；由上往下第一個成立的：")
        lines += [f"  {i}. {c.get('channel')}：{c.get('when', '')}" for i, c in enumerate(v["channels"], 1)]
        lines.append(f"  退路：{v['fallback']}")
    lines.append("\n派給 Antigravity（所有管道）：任務說明固定寫這四件事（證據與待驗證看 antigravity_turns）：")
    lines += [f"  {i}. {b}" for i, b in enumerate(t.get("brief") or [], 1)]
    verify = re.sub(r"(?<=[，。；：、（）])\s+", "", " ".join(str(t.get("verify", "")).split()))  # YAML 換行變成的空白
    lines.append("  驗收：" + verify.split("。")[0])
    lines.append("  以 sent nothing for 15 minutes 失敗時：先看交付檔與完成標記，不要直接重派")
    return lines


def _superseded_text(o):
    """被 fallback_for 主選項取代的備援：主選項只審特定家族時，寫明審其他家產出仍用它。"""
    if not o.get("superseded_for"):
        return f"已有 {o['superseded']}，不用這個備援"
    sb = (o.get("standby") or {}).get("instances") or []
    where = ("實例 " + "、".join(sb)) if sb else "沒有可自動派的實例"
    return f"審 {'、'.join(o['superseded_for'])} 產出時已有 {o['superseded']}；審其他家產出仍用這個備援：{where}"


def show_text(table, profile, has_personal, usage=None, pol=None, mine=None, accounts=None, pool_lines=None, burn=None):
    prefs = []
    if mine:
        if mine.get("thinking_preference"):
            prefs.append(f"thinking_preference: {mine['thinking_preference']}")
        if mine.get("on_exhausted"):
            prefs.append(f"on_exhausted: {mine['on_exhausted']}")
    pref_str = f"；{'，'.join(prefs)}" if prefs else ""
    if isinstance(mine, dict) and mine.get("_t3_live"):
        en_cnt = int(mine.get("_t3_enabled_count") or 0)
        if mine.get("_has_overrides"):
            mode_label = "個人實例：直讀 T3 即時實例（含例外覆寫）"
        elif en_cnt <= 1:
            mode_label = "單一帳號零設定（直讀 T3 即時實例，同供應商走 native，未同意實例預設 manual_only）"
        else:
            mode_label = (
                f"直讀 T3 即時實例（啟用 {en_cnt} 個帳號，預設皆 manual_only；"
                "訂閱填 default_tos_ack、API key 設 default_auto_api_key: true 或逐實例設 usage_scope 才啟用自動外派）"
            )
    else:
        mode_label = "個人實例：有" if has_personal else "沒有個人分派設定，只用原生子代理"
    lines = [f"profile：{profile}；{mode_label}{pref_str}"]
    if usage:
        lines.append(usage if isinstance(usage, str) else usage_text(usage))
    lines += burn_lines(burn)
    burn_drv = (burn or {}).get("author_driver") if (burn or {}).get("triggered") else None
    for level, lv in table.items():
        lines.append(f"\n{lv['name']}（{level}）：{'、'.join(lv['tasks']) or '—'}")
        route = [o for o in lv["options"] if o["kind"] == "route"]
        for o in lv["options"]:
            head = {"prework": "前置", "second_opinion": "第二意見"}.get(o["kind"]) or f"{route.index(o) + 1}."
            inst = (f"已過濾，跳過（{o['filtered']}）" if o.get("filtered") else
                    "單一供應商無跨家對象，跳過" if o.get("single_vendor_skip") else
                    _superseded_text(o) if o.get("superseded") else
                    f"選配，沒宣告，跳過（方案有 {o['model']} 的在 profile 的 dispatch.md 加 opt_in_classes: [{o['class']}]）"
                    if o.get("opt_in_missing") and o["skip"] and not o.get("blocked") else
                    ("沒有可自動派的實例，跳過" if o.get("blocked") else "沒有實例，跳過") if o["skip"] else
                    "實例：" + "、".join(o["instances"])
                    + (f"（未實測：{'、'.join(o['unverified'])}，派前小量探測；撞 model_forbidden 記 log --error 後自動退下一個）"
                       if o.get("unverified") else ""))
            if (burn_drv and o["kind"] == "second_opinion" and not o["skip"]
                    and (pol or {}).get("model_classes", {}).get(o["class"], {}).get("driver") != burn_drv):
                vn = VENDOR_NAMES.get(burn_drv, burn_drv)
                inst += f"；額度到期改判：{vn} 快到期的額度只用在作者或附加工作（上方「額度到期改判」），審 {vn} 產出仍走跨家"
            extra = (f"；條件：{o['when']}" if o["when"] else "") + (f"；只接：{'、'.join(o['tasks'])}" if o["tasks"] else "")
            detail = o.get("role") or o.get("note") or ""
            role = f"；{detail}" if detail else ""
            th_note = f"（{o['thinking_why']}）" if o.get("thinking_why") else ""
            lines.append(f"  {head} {o['class']}（{o['model']}）{o['thinking_name']} {o['thinking']}{th_note}{options_text(o)}；"
                         f"{inst}{extra}{role}")
            for b in o.get("blocked") or []:
                lines.append(f"     不派 {b['instance']}：{b['why']}")
            if o["pending"]:
                lines.append(f"     {o['pending'].strip()}")
    lines += effort_trial_lines(pol, mine)
    if accounts:
        lines += accounts
    if pool_lines:
        lines += pool_lines
    if pol:
        lines += channel_lines(pol) + antigravity_lines(pol, mine)
    return "\n".join(lines)


def account_lines(rows, filtered, hints=()):
    """名冊摘要：哪些帳號只給手動、哪些有問題，以及被過濾的模型（帳號池第一階段）。"""
    lines = ["\n帳號（accounts.py scan 看完整原因）："]
    auto = [r["id"] for r in rows if r["auto"][0]]
    manual = [r["id"] for r in rows if r["usage_scope"] == "manual_only" and r["in_t3"]]
    lines.append(f"  可自動派：{'、'.join(auto) or '無'}")
    if manual:
        lines.append(f"  只給手動（manual_only）：{'、'.join(manual)}")
    for r in rows:
        if not r["auto"][0] and r["usage_scope"] != "manual_only":
            lines.append(f"  不派 {r['id']}：{r['auto'][1]}")
    if filtered:
        lines.append(f"  已過濾的模型：{'、'.join(filtered)}")
    for h in hints:
        lines.append(f"  提醒（不過濾）：{h}")
    return lines


def stats_text(s, mode="both"):
    lines = [f"委派紀錄 {s['total']} 筆，有驗收的 {s['judged']} 筆（去噪實地可評 {s.get('clean_judged', 0)} 筆）"]
    if mode in ("both", "raw"):
        if mode == "both":
            lines.append("\n原始一次通過率（依級別 / 初始類別，含基礎設施雜訊）：")
        for r in s["table"]:
            pct = "—" if r["first_pass_rate"] is None else f"{r['first_pass_rate'] * 100:.1f}%"
            lines.append(f"  {r['level']} / {r['class']}：{r['n']} 筆，一次通過 {pct}，升級 {r['escalated']} 筆")
    if mode in ("both", "clean"):
        lines.append("\n去噪模型良率（origin=field，依 level / model / thinking 分組，附 Wilson 95% CI）：")
        for r in s.get("clean_table") or []:
            lo, hi = r["wilson_ci"]
            pct = "—" if r["model_ok_rate"] is None else f"{r['model_ok_rate'] * 100:.1f}%"
            tags = []
            if r.get("low_sample"):
                tags.append("n<20 樣本偏少，請看區間")
            if r.get("ceiling_warn"):
                tags.append("觸頂警示 CI下限>85%")
            dur = f"，中位耗時 {r['median_duration_sec']:.1f}s" if r.get("median_duration_sec") is not None else ""
            tag_s = f"［{'；'.join(tags)}］" if tags else ""
            lines.append(
                f"  {r['level']} / {r['model']} ({r['thinking']})：{r['ok']}/{r['n']} 通過（{pct}，"
                f"95% CI [{lo * 100:.1f}%, {hi * 100:.1f}%]{dur}）{tag_s}"
            )
        infra_rows = [x for x in (s.get("infra_summary") or []) if x.get("infra_count")]
        lines.append("\n基礎設施損耗率（依 instance / channel）：")
        if not infra_rows:
            lines.append("  無基礎設施損耗紀錄")
        for x in infra_rows:
            detail = "、".join(f"{k}:{v}" for k, v in sorted((x.get("issues") or {}).items()))
            lines.append(
                f"  {x['instance']} / {x['channel']}：{x['infra_count']}/{x['total']}"
                f"（{x['infra_rate'] * 100:.1f}%；{detail}）"
            )
        vs = s.get("verify_summary") or {}
        if vs.get("reviewer_total"):
            cpct = "—" if vs.get("catch_rate") is None else f"{vs['catch_rate'] * 100:.1f}%"
            vlo, vhi = vs.get("wilson_ci") or [0.0, 0.0]
            lines.append(
                f"\n審查抓蟲率（reviewer）：共 {vs['reviewer_total']} 筆，已評被審物 {vs['evaluated_n']} 筆，"
                f"抓出真問題 {vs['caught_n']} 筆（{cpct}，95% CI [{vlo * 100:.1f}%, {vhi * 100:.1f}%]）"
            )
    def pct_ci(rate_v, ci):
        if rate_v is None:
            return "—"
        return f"{rate_v * 100:.1f}%（95% CI [{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%]）"

    for name, per in s["trials"].items():
        for p in per:
            if p.get("kind") == "effort":
                lv = "、".join(p.get("levels") or [])
                lines.append(f"降檔閘 {name}（{p.get('class')}，{lv}；{p['arm']['thinking']} 對 {p['baseline']['thinking']}）：")
                for tag, a in (("試", p["arm"]), ("基準", p["baseline"])):
                    med = "—" if a["median_duration_sec"] is None else f"{a['median_duration_sec']:.1f}s"
                    lines.append(f"  {tag} {a['thinking']}：{a['n']} 筆，一次通過 {pct_ci(a['first_pass_rate'], a['wilson_ci'])}；"
                                 f"已審 {a['reviewed_n']} 筆，真缺陷 {a['defects']} 筆 {pct_ci(a['defect_rate'], a['defect_wilson_ci'])}；"
                                 f"升級 {a['escalations']} 次；中位耗時 {med}")
                lines.append(f"  判定：{p['verdict']}")
                continue
            if p.get("kind") == "brief_block":
                tks = "、".join(p.get("tasks") or [])
                lines.append(f"深化區塊試行 {name}（{tks}）：")
                for tag, a in (("注入臂", p["arm"]), ("對照臂", p["baseline"])):
                    med = "—" if a["median_duration_sec"] is None else f"{a['median_duration_sec']:.1f}s"
                    lines.append(f"  {tag}：{a['n']} 筆，一次通過 {pct_ci(a['first_pass_rate'], a['wilson_ci'])}；"
                                 f"已審 {a['reviewed_n']} 筆，真缺陷 {a['defects']} 筆 {pct_ci(a['defect_rate'], a['defect_wilson_ci'])}；"
                                 f"中位耗時 {med}")
                lines.append(f"  判定：{p['verdict']}")
                continue
            extra = ""
            if p.get("trial_rate") is not None and p.get("wilson_ci"):
                lo, hi = p["wilson_ci"]
                raw_s = f"，原始 {p['raw_trial_rate'] * 100:.1f}%" if p.get("raw_trial_rate") is not None else ""
                extra = f"（去噪 {p['trial_rate'] * 100:.1f}%，95% CI [{lo * 100:.1f}%, {hi * 100:.1f}%]{raw_s}）"
            grp = "、".join(str(p[k]) for k in ("level", "group_class", "group_role") if p.get(k))
            lines.append(f"試行 {name}{'（' + grp + '）' if grp else ''}：{p['verdict']}{extra}")
    return "\n".join(lines)


def backfill_audit_text(rep):
    lines = [
        f"唯讀回溯對帳：{rep['log_path']}",
        f"  log_sha256：{rep['log_sha256'] or '（檔案不存在）'}（零寫改驗證：{'通過' if rep['zero_mutation'] else '失敗'}）",
        f"  總筆數：{rep['total']}（v1 舊紀錄 {rep['v1_count']} 筆、v2 新紀錄 {rep['v2_count']} 筆、覆寫命中 {rep['annotated_count']} 筆、壞行 {rep['unreadable_lines']}）",
        "\n歸因分布：",
    ]
    for k, v in sorted((rep.get("attribution_counts") or {}).items(), key=lambda kv: (-kv[1], kv[0])):
        pct = (v / rep["total"] * 100) if rep["total"] else 0.0
        lines.append(f"  {k}：{v} 筆（{pct:.1f}%）")
    cols = rep.get("annotation_collisions") or []
    active_cols = [c for c in cols if c.get("in_annotations")]
    if active_cols:
        lines.append(f"\n警告：annotations.jsonl 有 {len(active_cols)} 組模糊舊鍵發生碰撞（已拒用，請改用含 #雜湊 的主指紋鍵）：")
        for c in active_cols[:10]:
            lines.append(f"  {c['legacy_key']} -> 列 {c['indices']}")
    if rep.get("annotation_bad_lines") or rep.get("annotation_invalid_fields"):
        lines.append(
            f"\n警告：annotations.jsonl 壞行 {rep.get('annotation_bad_lines', 0)}、型別無效欄位 {rep.get('annotation_invalid_fields', 0)}（已跳過）"
        )
    lines.append(f"\n真模型缺陷／複合缺陷清單（共 {rep['defect_total']} 筆，顯示前 {len(rep['defects'])} 筆）：")
    for d in rep.get("defects") or []:
        lines.append(
            f"  #{d['index']} [{d['failure_attribution']}/{d['defect_kind']}] {d['level']} / {d['judged_model']} ({d['judged_thinking']}) "
            f"task={d['task']} verdict={d['verdict']}：{(d.get('note') or '')[:120]}"
        )
    return "\n".join(lines)


# ---------- agy 管道：從任何 agent 無頭派給 Antigravity 的模型 ----------
# 2026-11-16 用 agy 1.5.9 實測：
# - 思考程度要寫在模型代號後面（gemini-4-hydrogen-xhigh），或用 --effort；只寫 gemini-4-hydrogen 會落到 medium。
#   log 會印 resolved to "gemini-4-hydrogen-xhigh"，思考 token 三次是 high 約 900 到 1150、xhigh 約 1850 到 3330。
# - 權限：無頭模式沒辦法核准，agy 的安全監控把不認得的指令送審時就自動拒絕，時好時壞（一次 3 分鐘的調研中途被拒）；
#   --mode accept-edits 一律拒絕終端機指令；--settings 的允許規則讓指令落進沙盒，uv 跑不起來。
#   --dangerously-skip-permissions 連測 3 次都穩定，所以用它，並在任務說明前面加硬性限制（AGY_GUARD），結果一律由主控驗收。
# - agy 終端機的 PATH 只有系統路徑（沒有使用者路徑），uv、gh 這類要給絕對路徑。
AGY_GUARD = ("【硬性限制，優先於下面的任務說明】不 git commit、不 git push、不刪檔或清空資料夾、不改 git 設定、"
             "不寄信或發訊息、不安裝軟體、不改系統或安全設定；只改任務說明允許的檔案。做不到就停下來回報。\n\n")
# 收尾規定（dispatch-policy.md 的 antigravity_turns.brief）：2026-11-18 Antigravity 實例在 T3 寫完回報後回合一直不結束，
# 15 分鐘後被判失敗；同一次也因為在前景跑伺服器撞到工具逾時。完成標記固定寫在交付檔旁邊，主控才查得到。
AGY_FINISH = ("【收尾規定，優先於下面的任務說明】1. 交付物先寫成檔案：任務說明有指定位置就寫在那裡，沒指定就寫進 {result}。"
              "2. 全部做完後，最後一個動作是建立完成標記檔 {done}（內容寫交付檔的路徑），寫完才送出最後回覆。"
              "3. 最後回覆不超過 10 行，附上交付檔路徑。"
              "4. 伺服器、watcher 這類不會自己結束的程式一律背景啟動，不要在前景跑。"
              "這兩個檔一律允許寫。\n\n")


def agy_prefix(result_file):
    """固定加在任務說明前面的硬性限制與收尾規定。"""
    return AGY_GUARD + AGY_FINISH.format(result=result_file, done=f"{result_file}.done")


def agy_result_path(folder=None):
    """沒指定 --result-file 時的交付檔：暫存資料夾的 omnikit-agy 底下，每次一個新檔名。"""
    folder = Path(folder or tempfile.gettempdir()) / "omnikit-agy"
    return folder / f"result-{int(time.time() * 1000)}-{os.getpid()}.md"


def agy_marks(result_file):
    """跑完之後交付檔與完成標記在不在；沒有標記不直接判失敗，提醒主控先看檔再判斷。"""
    result = Path(result_file)
    done = Path(f"{result}.done")
    out = {"result_file": str(result), "result_exists": result.exists(), "done_marker": done.exists()}
    if not out["done_marker"]:
        out["warnings"] = [f"沒有完成標記檔 {done}：先看交付檔與它改的檔，再判斷做完了沒有"]
    return out

def agy_model(pol, cls, thinking, mine=None):
    """模型類別加思考程度 → agy 的模型代號；不合政策（含個人層 forbid_thinking）就停。"""
    c = (pol.get("model_classes") or {}).get(cls)
    if c is None:
        raise SystemExit(f"模型類別不存在：{cls}")
    if c.get("driver") != "antigravity":
        raise SystemExit(f"{cls} 不是 Antigravity 的類別，不能走 agy（{c.get('driver')}）")
    if thinking not in THINKING:
        raise SystemExit(f"思考程度要寫明（{THINKING} 之一）：{thinking}")
    if THINKING.index(thinking) > THINKING.index(c.get("max_thinking", "max")):
        raise SystemExit(f"{cls} 的思考程度最高 {c['max_thinking']}，寫了 {thinking}")
    if thinking in forbidden_thinking(pol, cls, mine):
        raise SystemExit(f"{cls} 禁用思考程度 {thinking}（共用層或個人層 forbid_thinking）")
    return f"{c['model']}-{thinking}"


def agy_path_note():
    """agy 終端機看不到使用者 PATH：把這台常用工具的絕對路徑附在任務說明後面。"""
    found = {n: shutil.which(n) for n in ("uv", "gh", "git", "node")}
    found = {n: p for n, p in found.items() if p}
    if not found:
        return ""
    return ("\n\n（執行環境備註：你的終端機 PATH 只有系統路徑，這些指令請用絕對路徑："
            + "；".join(f"{n} = {p}" for n, p in found.items()) + "）")


AGY_INLINE_MAX = 4000  # 超過就寫成檔案，參數只放指標


def agy_command(exe, brief, model, timeout_s, result_file, log_file=None, spill_dir=None, custom_agent=None):
    """長說明寫成檔案、參數只放「讀這個檔照做」：2026-11-16 評審時，約 1.7 萬字的說明放在參數裡，
    有兩份每次都讓呼叫端在 1 秒內靜默結束（結束碼 0、沒有任何輸出），改成檔案指標就正常。
    硬性限制與收尾規定（agy_prefix）一律留在參數裡、放在最前面。
    2026-12-02 防呆、12-07 更正理由：官方 11-27 確認自訂 `--agent` 扣額高於預設 Agent、11-30 撤回加價並改尋其他防濫用機制
    （antigravity-cli#1890；「4 倍」僅為社群實測），機制未定前照樣一律禁止傳入自訂 agent。"""
    if custom_agent:
        raise SystemExit("禁止傳入 Antigravity 自訂 --agent（官方曾對其加價扣額，11-30 撤回但防濫用機制未定）：一律使用預設通用 Agent ＋ 按需 Skill／規則")
    if len(brief) > AGY_INLINE_MAX:
        folder = Path(spill_dir or tempfile.gettempdir()) / "omnikit-agy"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"brief-{int(time.time() * 1000)}-{os.getpid()}.md"
        path.write_text(brief, encoding="utf-8")
        brief = f"完整的任務說明在這個檔案：{path}\n先讀它，完全照裡面的指示做；最後的回覆格式也照它寫的。"
    if len(brief) > AGY_MAX_BRIEF:
        raise SystemExit(f"任務說明 {len(brief)} 字元，超過 {AGY_MAX_BRIEF}")
    cmd = [exe, "-p", agy_prefix(result_file) + brief, "--model", model, "--output-format", "json", "--print-timeout", f"{timeout_s}s",
           "--dangerously-skip-permissions"]
    return cmd + (["--log-file", str(log_file)] if log_file else [])


def agy_result(raw):
    """agy --output-format json 的輸出（前後可能夾著 jetski: 說明）→ 摘要；ok 要成功、沒有被拒的動作、有回覆。"""
    i = raw.find('{"conversation_id"')
    if i < 0:
        return {"ok": False, "error": "看不到 agy 的 JSON 結果", "raw": raw[-2000:]}
    try:
        j, _ = json.JSONDecoder().raw_decode(raw[i:])
    except ValueError as e:
        return {"ok": False, "error": f"agy 的 JSON 讀不懂：{e}", "raw": raw[-2000:]}
    denied = j.get("denied_actions") or []
    resp = (j.get("response") or "").strip()
    problems = ([] if j.get("status") == "SUCCESS" else [f"status 是 {j.get('status')}"]) \
        + ([f"被拒的動作：{', '.join(d.get('display_name') or d.get('action', '?') for d in denied)}"] if denied else []) \
        + ([] if resp else ["沒有回覆"])
    u = j.get("usage") or {}
    return {"ok": not problems, "problems": problems, "conversation_id": j.get("conversation_id"),
            "duration_seconds": j.get("duration_seconds"), "thinking_tokens": u.get("thinking_tokens"),
            "total_tokens": u.get("total_tokens"), "response": resp}


def run_agy(pol, args, mine=None):
    exe = shutil.which("agy")
    if not exe:
        raise SystemExit("找不到 agy（Antigravity CLI）；這台沒裝就走 delegate_task 或原生子代理")
    model = agy_model(pol, args.cls, args.thinking, mine)
    brief = Path(args.brief_file).read_text(encoding="utf-8-sig") if args.brief_file else args.brief
    if not brief:
        raise SystemExit("要給 --brief 或 --brief-file")
    result = Path(args.result_file).resolve() if args.result_file else agy_result_path()
    result.parent.mkdir(parents=True, exist_ok=True)
    cmd = agy_command(
        exe, brief + agy_path_note(), model, args.timeout, result, args.log_file,
        custom_agent=getattr(args, "custom_agent", None),
    )
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, cwd=args.cwd, capture_output=True, timeout=args.timeout + 120, check=False)
    except subprocess.TimeoutExpired as exc:
        raw_out = ((exc.stdout or b"") + (exc.stderr or b"")).decode("utf-8", "replace")
        out = {"ok": False, "error": f"agy 執行逾時（超過 {args.timeout + 120} 秒）", "raw": raw_out[-2000:],
               "model": model, "elapsed_seconds": round(time.monotonic() - t0), "exit_code": 124}
        out.update(agy_marks(result))
        out["headless_note"] = "這次走無頭模式，T3 看不到；偏好是 visible 的使用者，回報要寫明原因（T3 沒在跑、使用者同意）"
        return out
    except OSError as exc:
        out = {"ok": False, "error": f"agy 啟動失敗：{exc}", "raw": "",
               "model": model, "elapsed_seconds": round(time.monotonic() - t0), "exit_code": 127}
        out.update(agy_marks(result))
        out["headless_note"] = "這次走無頭模式，T3 看不到；偏好是 visible 的使用者，回報要寫明原因（T3 沒在跑、使用者同意）"
        return out
    out = agy_result((r.stdout + r.stderr).decode("utf-8", "replace"))
    out.update({"model": model, "elapsed_seconds": round(time.monotonic() - t0), "exit_code": r.returncode})
    out.update(agy_marks(result))
    out["headless_note"] = "這次走無頭模式，T3 看不到；偏好是 visible 的使用者，回報要寫明原因（T3 沒在跑、使用者同意）"
    return out


# ---------- brief：單步選路（Code Mode） ----------
# show 把整張分派表（約 14 KB）印進對話；多數時候 agent 只需要「這個任務類型現在該派給誰」。
# brief 用跟 show 同一份 resolved() 與 burn_decision() 的結果，只挑這一級第 1 個能派的主路由與最多 1 個備援，
# 純文字輸出硬上限 BRIEF_MAX_BYTES。預設唯讀、不寫任何檔；--track 才寫一筆 pending，給 log --from-brief 帶欄位與算耗時。

BRIEF_MAX_BYTES = 1500
# 重構類任務（--desc 含這些字）附 fix 清單提示：AI 重構常把 corner case 修補當冗餘刪掉（數字黑魔法影片 5 對照報告 5.4 節）
REFACTOR_KEYWORDS_RE = re.compile(r"重構|重寫|refactor|rewrite", re.IGNORECASE)
REFACTOR_CHECKLIST_HINT = ('重構檢核（寫進任務說明）：動手前先跑 git log --format="%h %s" -- <要改的檔>，'
                           "挑出 fix／修 類 commit 當逐條檢核表，重構完逐條確認那些修補還在")
BRIEF_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
PENDING_TTL_DAYS = 7
PENDING_FIELDS = ("ts", "task", "level", "class", "model", "thinking", "channel", "instance")
T3_CHANNELS = ("delegate_task", "t3_thread_launch", "t3_cli")
# 派給 Antigravity 的四條收尾規定（政策 antigravity_turns.brief 的精簡版；selftest 會核對條數一致）
AGY_FINISH_SHORT = (
    "交付物先寫成檔案（路徑寫進任務說明）",
    "最後一個動作寫完成標記 <交付檔>.done，寫完才回覆",
    "最後回覆 <= 10 行，附交付檔路徑",
    "伺服器、watcher 一律背景啟動",
)
MAX_REVIEW_ROUNDS_DEFAULT = 3
DEFAULT_REVIEW_PROMPT_RULE = "只列出你會因此阻擋合併的真實缺陷，每項必附 file:line、錯誤原因與可執行的失敗重現證明"
DEFAULT_FALSIFIABLE_GATE = ("外部證偽判準（寫進任務說明，verify 首項驗收）：動手前明列 1 條鐵律不變量（禁改既有測試考卷）"
                            "與 1 條獨立於主觀感覺的可執行 Pass/Fail 外部驗證指令")
FALSIFIABLE_GATE_TASKS = ("architecture", "design-decision", "synthesis", "hard-bug", "acceptance-loop")


def falsifiable_gate_for(pol, task, *, is_review=False):
    """對 architecture／design-decision／synthesis／higher（hard-bug、acceptance-loop）的非審查任務回傳外部證偽判準段（常駐規則 +0 B）。"""
    if is_review or task == "verify":
        return None
    for tr in ((pol or {}).get("trials") or {}).values():
        if isinstance(tr, dict) and tr.get("kind") == "brief_block" and task in (tr.get("tasks") or []):
            bt = " ".join(str(tr.get("block_text") or "").split())
            return bt or DEFAULT_FALSIFIABLE_GATE
    if task in FALSIFIABLE_GATE_TASKS or ((pol or {}).get("tasks") or {}).get(task, {}).get("level") in ("architecture", "higher"):
        return DEFAULT_FALSIFIABLE_GATE
    return None


def review_prompt_rule_for(pol):
    """跨家審查與獨立驗收（verify）強制套用之 Anthropic 精簡阻斷級缺陷審查句。"""
    rcb = (pol or {}).get("review_circuit_breaker") or {}
    txt = " ".join(str(rcb.get("prompt_rule") or "").split())
    return txt or DEFAULT_REVIEW_PROMPT_RULE


def _resolve_brief_project_dir(state, project, cwd=None):
    """解析 brief --project 對應的目標專案目錄，避免跨專案分派時誤掃當前工作區（例如 OmniKit）產生假考卷警示。"""
    cur = Path(cwd) if cwd is not None else Path.cwd()
    want = str(project or "").strip()
    if not want:
        return cur
    cur_name = project_name(cur)
    if want.casefold() == str(cur_name or "").casefold():
        return cur
    try:
        import mem_gate
        for entry in mem_gate.registered_projects(Path(state)):
            if str(entry.get("project_id") or "").casefold() == want.casefold():
                root = Path(str(entry.get("root") or ""))
                if root.is_dir():
                    return root
    except Exception:  # noqa: BLE001
        return None
    return None


def test_tampering_alert_for(project_dir=None):
    """派發審查時自動呼叫 wiring_audit.scan_test_tampering_ast 檢查當前分支是否有刪減或改寫既有測試斷言。"""
    try:
        import wiring_audit
        pdir = Path(project_dir) if project_dir else Path.cwd()
        rc_b, _ = wiring_audit._run_git(pdir, ["rev-parse", "--verify", "-q", "origin/main"])
        hits = wiring_audit.scan_test_tampering_ast(pdir, base_ref="origin/main" if rc_b == 0 else None)
    except Exception:  # noqa: BLE001
        return None
    if not hits:
        return None
    first = hits[0]
    return (
        f"考卷變動警示（寫進審查說明）：偵測到既有測試斷言變動 {len(hits)} 處"
        f"（首處 {first['file']}::{first['test']}），請審查者嚴審是否偷改考卷"
    )


UNSCOPED_REVIEW_WORK_ID = "__unscoped__"
_BREAKER_LOCK = threading.Lock()
_INFLIGHT_REVIEWS: dict[tuple[str, str, int | None, str | None], int] = {}
_MEMORY_TRACKED_REVIEWS: dict[int, list[dict]] = {}


@contextlib.contextmanager
def _file_breaker_lock(state: Path, timeout_sec: float = 30.0, *, create: bool = True):
    """跨行程排他檔案鎖（序列化 brief 審查斷路器檢查、write_pending 與 log 結案寫入／刪 pending 的原子性）；
    create=False 用於純唯讀查詢（鎖檔不存在時零建檔放行；鎖檔已存在但開啟失敗或搶鎖逾時一律 fail-closed 拒絕放行）。"""
    pdir = Path(state) / "dispatch"
    lock_file = pdir / ".breaker.lock"
    fh = None
    locked = False
    missing_ok = False
    try:
        if create:
            pdir.mkdir(parents=True, exist_ok=True)
            fh = open(lock_file, "a+b")  # noqa: SIM115  yield 期間維持檔案鎖開啟，finally 解鎖並關閉
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
        else:
            fh = open(lock_file, "r+b")  # noqa: SIM115  同上
    except FileNotFoundError:
        if not create:
            missing_ok = True
        else:
            raise SystemExit(f"【審查斷路器】無法開啟跨程序鎖定檔：{lock_file}")
    except OSError as exc:
        if fh is not None:
            with contextlib.suppress(OSError):
                fh.close()
        raise SystemExit(f"【審查斷路器】無法開啟跨程序鎖定檔：{exc}")
    if missing_ok:
        yield
        return
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + max(0.2, float(timeout_sec))
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SystemExit("【審查斷路器】取得跨程序鎖定檔逾時，為防併發競態已拒絕放行，請稍後重試")
                    time.sleep(0.02)
        else:
            import fcntl
            deadline = time.monotonic() + max(0.2, float(timeout_sec))
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SystemExit("【審查斷路器】取得跨程序鎖定檔逾時，為防併發競態已拒絕放行，請稍後重試")
                    time.sleep(0.02)
        yield
    finally:
        if fh is not None:
            if locked:
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                fh.close()


def _norm_project_key(project) -> str:
    raw = str(project or "").strip()
    if not raw or raw.casefold() == "_default_proj":
        return "_default_proj"
    return raw.casefold()


def _matches_project(rec: dict, target_proj: str) -> bool:
    raw_proj = str(rec.get("project") or "").strip()
    t_key = _norm_project_key(target_proj)
    if t_key == "_default_proj":
        return (not raw_proj) or (raw_proj.casefold() == "_default_proj")
    return raw_proj.casefold() == t_key


def _is_unscoped_work_id(work_id) -> bool:
    wid = str(work_id or "").strip()
    return (not wid) or (wid.casefold() == UNSCOPED_REVIEW_WORK_ID.casefold())


def _review_pr(work_id, pr=None):
    """相容舊工作包 pr53-fix、PR-53、PR #53，不把日期或一般數字當 PR。"""
    if pr is not None:
        match = re.fullmatch(r"#?([0-9]{1,12})", str(pr).strip())
    else:
        match = re.match(r"(?i)^pr[ #_-]*([0-9]{1,12})(?![0-9a-z])", str(work_id or "").strip())
    if not match:
        return None
    return int(match[1]) or None


def _review_branch(branch):
    return str(branch or "").strip().removeprefix("refs/heads/") or None


def _review_scope(args, project):
    """只在本專案的工作分支自動綁定，主幹、detached HEAD 和跨專案用明示值。"""
    pr = _review_pr(args.work, args.pr)
    if args.pr is not None and (not pr or _review_pr(args.work) not in (None, pr)):
        raise SystemExit("--pr 須為正整數且與 --work 中的 PR 編號一致")
    branch = _review_branch(args.branch)
    if args.branch is not None and not branch:
        raise SystemExit("--branch 不可為空")
    if not branch and _norm_project_key(project) == _norm_project_key(project_name()):
        try:
            r = subprocess.run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                               capture_output=True, text=True, encoding="utf-8", timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
            raise SystemExit("無法辨識審查分支，請明示 --branch") from exc
        if r.returncode == 0 and r.stdout.strip() not in {"main", "master", "trunk"}:
            branch = _review_branch(r.stdout)
    return {k: v for k, v in (("pr", pr), ("branch", branch)) if v is not None}


def _collect_project_review_counts(pol, rows=(), pendings=(), *, project=None, work_id=None,
                                   pr=None, branch=None) -> dict[str, int]:
    """彙總單一專案下各具名 work_id（以及斷路器上線後顯式標記為 __unscoped__ 之未指定工作包）已完成或進行中之實質審查輪數。
    - 嚴格隔離專案：缺 project 的歷史紀錄不跨專案計入具名專案；具名專案名採 casefold 正規化（防 Windows 大小寫繞過）。
    - 不回溯納管歷史上 work_id 為空的舊審查紀錄（僅計入具名 work_id、字面 __unscoped__ 與進行中 pending）。"""
    target_proj = _norm_project_key(project)
    counts: dict[str, int] = {}
    target_pr = _review_pr(work_id, pr)
    target_branch = _review_branch(branch)
    target_work = UNSCOPED_REVIEW_WORK_ID if _is_unscoped_work_id(work_id) else str(work_id).strip()
    reviews = []

    def add(wid, record, n=1, *, committed=True):
        raw_pr = record.get("pr") if record.get("pr") is not None else record.get("pr_number")
        number = _review_pr(wid, raw_pr)
        ref = _review_branch(record.get("branch"))
        counts[wid] = counts.get(wid, 0) + n
        reviews.append((wid, number, ref, n, committed))

    for raw in rows or ():
        if not isinstance(raw, dict):
            continue
        p = project_record(raw, pol=pol)
        if p.get("origin", "field") != "field":
            continue
        if p.get("role") not in ("reviewer", "judge"):
            continue
        if p.get("verdict") == "skipped":
            continue
        if p.get("infra_issue") is not None and p.get("subject_pass") is None and p.get("model_ok") is None:
            continue
        if not _matches_project(p, target_proj):
            continue
        r_wid = str(p.get("work_id") or "").strip()
        if not r_wid:
            continue  # 歷史斷路器上線前無 work_id 之舊紀錄不歸入 __unscoped__，避免誤攔新任務
        if r_wid.casefold() == UNSCOPED_REVIEW_WORK_ID.casefold():
            r_wid = UNSCOPED_REVIEW_WORK_ID
        add(r_wid, p)
    seen_bids: set[str] = set()
    for pd in pendings or ():
        if not isinstance(pd, dict):
            continue
        bid = str(pd.get("brief_id") or "").strip()
        if bid:
            if bid in seen_bids:
                continue
            seen_bids.add(bid)
        if pd.get("role") in ("reviewer", "judge") or pd.get("target") == "review" or pd.get("task") == "verify":
            if not _matches_project(pd, target_proj):
                continue
            raw_wid = str(pd.get("work_id") or "").strip()
            r_wid = UNSCOPED_REVIEW_WORK_ID if _is_unscoped_work_id(raw_wid) else raw_wid
            add(r_wid, pd, committed=False)
    for (inf_proj, inf_wid, inf_pr, inf_branch), n_inf in _INFLIGHT_REVIEWS.items():
        if _norm_project_key(inf_proj) == target_proj and n_inf > 0:
            norm_wid = UNSCOPED_REVIEW_WORK_ID if _is_unscoped_work_id(inf_wid) else inf_wid
            add(norm_wid, {"pr": inf_pr, "branch": inf_branch}, n_inf, committed=False)
    # 先用分支與具名工作包串起開 PR 前的紀錄。已知 PR 是邊界，不能經重用分支把多張 PR 相加。
    def aliases(wid, ref):
        if wid != UNSCOPED_REVIEW_WORK_ID:
            yield ("work", wid)
        if ref:
            yield ("branch", ref)

    before = {}
    numbered = {}
    work_committed: dict[str, list[tuple[int, int, str | None]]] = {}
    branch_committed: dict[str, list[tuple[int, int]]] = {}
    for idx, (wid, number, ref, _, committed) in enumerate(reviews):
        if number:
            numbered.setdefault(number, set()).add(idx)
            if committed:
                if wid != UNSCOPED_REVIEW_WORK_ID:
                    work_committed.setdefault(wid, []).append((idx, number, ref))
                if ref:
                    branch_committed.setdefault(ref, []).append((idx, number))
        else:
            for key in aliases(wid, ref):
                before.setdefault(key, set()).add(idx)

    # 僅以已完成（非 pending）之具名 work_id 紀錄建立排他歸屬，且保留先前已在原分支認領的 PR，避免跨 PR 重用倒扣輪數。
    owners_by_idx: dict[int, set[int]] = {}
    for idx, (wid, number, ref, _, _) in enumerate(reviews):
        if number:
            continue
        hits = work_committed.get(wid)
        if not hits:
            continue
        owners = {num for _, num, _ in hits}
        if ref:
            b_hits = branch_committed.get(ref, ())
            first_after = min((j for j, _, _ in hits if j > idx), default=None)
            if first_after is not None:
                owners.update(num for j, num in b_hits if idx < j < first_after)
            if not any(hr in (None, ref) for _, _, hr in hits):
                owners.update(num for j, num in b_hits if j < idx)
        owners_by_idx[idx] = owners

    def expand(indices, keys=(), *, pr=None):
        seen = set(indices)
        todo = list(keys)
        for idx in indices:
            wid, _, ref, _, _ = reviews[idx]
            todo.extend(aliases(wid, ref))
        linked = set()
        while todo:
            key = todo.pop()
            if key in linked:
                continue
            linked.add(key)
            for idx in before.get(key, ()):
                if idx not in seen:
                    owners = owners_by_idx.get(idx)
                    # 已明確歸屬其他 PR 的開 PR 前紀錄，不得經重用分支跨 PR 吸納。
                    if owners and (pr is None or pr not in owners):
                        continue
                    seen.add(idx)
                    wid, _, ref, _, _ = reviews[idx]
                    todo.extend(aliases(wid, ref))
        return seen, linked

    def total(indices):
        return sum(reviews[i][3] for i in indices)

    requested = set(aliases(target_work, target_branch))
    initial, _ = expand((), requested, pr=target_pr)
    matched = max(counts.get(target_work, 0), total(initial))
    for number, indices in numbered.items():
        group, linked = expand(indices, pr=number)
        if number == target_pr or (not target_pr and requested & linked):
            # 無 PR 時取各可能 PR 的最大值，避免不同 PR 的 2+1 輪誤判為 3 輪。
            init_for_pr = initial if number == target_pr else expand((), requested, pr=number)[0]
            matched = max(matched, total(group | init_for_pr))
        if target_work == UNSCOPED_REVIEW_WORK_ID:
            key = f"PR #{number}"
            counts[key] = max(counts.get(key, 0), total(group))
    if target_work == UNSCOPED_REVIEW_WORK_ID:
        remaining = set(before)
        while remaining:
            key = remaining.pop()
            group, linked = expand((), [key], pr=None)
            remaining.difference_update(linked)
            if group:
                label = key[1] if key[0] == "work" else f"分支 {key[1]}"
                counts[label] = max(counts.get(label, 0), total(group))
    if matched:
        counts[target_work] = matched
    return counts


def count_work_reviews(pol, rows=(), pendings=(), work_id=None, *, project=None, pr=None, branch=None):
    """計算專案內工作包、PR 或分支已完成或進行中的實質審查輪數：
    排除撞額度、逾時或 skipped 等未產出審查結論的基礎設施失敗，避免冤枉扣減 3 輪配額。"""
    eff_wid = UNSCOPED_REVIEW_WORK_ID if _is_unscoped_work_id(work_id) else str(work_id or "").strip()
    counts = _collect_project_review_counts(pol, rows, pendings, project=project, work_id=work_id, pr=pr, branch=branch)
    return counts.get(eff_wid, 0)


def enforce_review_circuit_breaker(pol, rows=(), pendings=(), *, task, author_class=None,
                                   work_id=None, project=None, force_reason=None, pr=None, branch=None):
    """跨家審查硬上限斷路器（預設 3 輪）：第 4 次派發審查直接硬攔截停機交由使用者拍板；
    同時封鎖『同專案已有工作包滿額時省略 --work 或傳保留哨兵 __unscoped__ 偷渡繞過』與未帶 --work 連刷超過上限。"""
    is_rev = bool(author_class) or task == "verify"
    if not is_rev:
        return None
    rcb = (pol or {}).get("review_circuit_breaker") or {}
    max_rounds = int(rcb.get("max_rounds") or MAX_REVIEW_ROUNDS_DEFAULT)
    reason_clean = str(force_reason or "").strip()
    counts = _collect_project_review_counts(pol, rows, pendings, project=project, work_id=work_id, pr=pr, branch=branch)
    wid_clean = str(work_id or "").strip()
    unscoped = _is_unscoped_work_id(wid_clean)

    if unscoped:
        exhausted = sorted((k, v) for k, v in counts.items() if k != UNSCOPED_REVIEW_WORK_ID and v >= max_rounds)
        if exhausted and not reason_clean:
            ex_w, ex_n = exhausted[0]
            raise SystemExit(
                f"【審查斷路器防繞過】專案「{project or '目前專案'}」已有達上限之審查工作包（{ex_w}：{ex_n}/{max_rounds} 輪），"
                "禁止省略 --work 或傳入內部保留字 __unscoped__ 繞過 3 輪斷路器！同一個 PR 或工作包的後續審查要沿用原本的 work_id，不能換名或省略；"
                "請立即停下並以【等你決定】交由使用者拍板（是否屬於另一個工作包也由使用者判定；"
                "僅在使用者明確特批加審時，才可傳入 --force-review \"<使用者授權理由>\" 放行）。"
            )
        eff_wid = UNSCOPED_REVIEW_WORK_ID
        display_wid = "未指定--work"
    else:
        eff_wid = wid_clean
        display_wid = wid_clean

    done_n = counts.get(eff_wid, 0)
    number = _review_pr(work_id, pr)
    if number:
        display_wid += f"（PR #{number}）"
    elif branch:
        display_wid += f"（分支 {branch}）"
    if done_n < max_rounds:
        return {"rounds_used": done_n, "max_rounds": max_rounds, "next_round": done_n + 1,
                "forced_by": None, "effective_work_id": eff_wid}
    if not reason_clean:
        fam_rule = str(rcb.get("final_round_auto_merge") or "").strip()
        auto_merge_clause = (
            f"若 R{max_rounds} 末輪修正已通過原審查者所有失敗重現腳本＋全倉測試＋CI 全綠"
            "且無架構／安全變更（回執須寫明未觸及 baseline／hooks／fs_guard／權限設定之依據），"
            "請依個人規則直接合併並於完工回執註記（無需加審）；"
            "若仍有雙方分歧、修不過或涉架構／安全變更，請立即停下並以【等你決定】彙整現況與殘留爭議交由使用者拍板"
            if fam_rule
            else "請立即停下並以【等你決定】彙整現況與殘留爭議交由使用者拍板"
        )
        if unscoped:
            raise SystemExit(
                f"【審查斷路器觸發】專案「{project or '目前專案'}」未指定 --work 的審查已累計 {done_n} 輪（硬上限 {max_rounds} 輪）："
                f"若屬不同工作包請顯式加上 --work <工作包ID>；若屬同一工作包禁止自動派發第 {done_n + 1} 輪，{auto_merge_clause}"
                "（僅特批時可傳 --force-review \"<理由>\"）。"
            )
        raise SystemExit(
            f"【審查斷路器觸發】工作包「{display_wid}」已累計 {done_n} 輪審查（硬上限 {max_rounds} 輪）："
            f"禁止自動派發第 {done_n + 1} 輪審查！{auto_merge_clause}"
            "（僅在使用者明確特批加審時，才可傳入 --force-review \"<使用者授權理由>\" 放行）。"
        )
    return {"rounds_used": done_n, "max_rounds": max_rounds, "next_round": done_n + 1,
            "forced_by": reason_clean, "effective_work_id": eff_wid}


def _trial_ts_sort_key(r):
    dt = record_time(r)
    return (1, dt.timestamp(), "") if dt is not None else (0, 0.0, str(r.get("ts") or ""))


def brief_block_assignments(pol, mine, rows=(), pendings=(), work_id=None, *, project=None):
    """個人層 brief_trials 啟用的深化區塊配對試行：{名稱: {control: bool, why: str}}。
    同工作包沿用同一臂；無紀錄從注入臂（control=False）開始。"""
    out = {}
    work_key = sample_work_key({"project": project, "work_id": work_id})
    for name in active_brief_trials(pol, mine):
        tagged = [r for r in list(rows) + list(pendings)
                  if isinstance(r, dict) and (r.get("trial") == name or r.get("brief_trial") == name)]
        tagged.sort(key=_trial_ts_sort_key)
        prev = next((r for r in reversed(tagged) if work_key and sample_work_key(r) == work_key), None)
        if prev:
            ctrl = bool(prev.get("control") or prev.get("brief_control"))
            out[name] = {"control": ctrl, "why": f"同工作包 {work_id} 沿用{'對照臂' if ctrl else '注入臂'}"}
            continue
        seen, counts = set(), {False: 0, True: 0}
        for r in tagged:
            ctrl = bool(r.get("control") or r.get("brief_control"))
            key = sample_work_key(r) or id(r)
            if (ctrl, key) in seen:
                continue
            seen.add((ctrl, key))
            counts[ctrl] += 1
        if not tagged:
            ctrl, why = False, "尚無紀錄，從注入臂開始"
        elif counts[False] != counts[True]:
            ctrl = counts[True] < counts[False]
            why = f"{'對照臂' if ctrl else '注入臂'}工作包較少（注入 {counts[False]}、對照 {counts[True]}）"
        else:
            last_ctrl = bool(tagged[-1].get("control") or tagged[-1].get("brief_control"))
            ctrl = not last_ctrl
            why = f"兩臂一樣多（各 {counts[False]}），與最近一次相反"
        out[name] = {"control": ctrl, "why": why}
    return out


def _gemini_limits(pol, selection, pending):
    """同帳同桶的未結案工作一併預留，別的供應商和第三方桶分開。"""
    import account_pool

    active = {}
    for row in pending:
        model = row.get("model") or (pol["model_classes"].get(row.get("class")) or {}).get("model")
        if str(model or "").startswith("gemini-"):
            active.setdefault(row.get("instance"), []).append(row.get("level"))
    limits = {}
    for level in pol["levels"]:
        limits[level] = {}
        for c in selection.get("candidates", ()):
            iid = c["instance"]
            item = account_pool.gemini_budget(c.get("bucket_status"), level, active.get(iid, ()))
            item["expiring"] = c.get("expiring_soon", False)
            if not c["fresh"]:
                item["band"] = 3
                item["text"] += "，快照待更新"
            limits[level][iid] = item
    return limits


def profile_notice(profiles):
    if profiles is None:
        return "無法核對 T3 名冊與本機設定目錄，請勿判定所有帳號額度耗盡。"
    if profiles:
        return ("T3 未登記的本機設定目錄（不派工，登入、額度與授權待核對）：" +
                "、".join(f"{iid} ({'/'.join(sources)})" for iid, sources in profiles.items()))
    return ""


def _profile_notice_short(profiles):
    if profiles is None:
        return profile_notice(None)
    if profiles:
        return f"T3 未登記的本機設定目錄共 {len(profiles)} 個（不派工，完整清單見 --json）"
    return ""


def live_view(pol, mine, data, state, agent="claude", forced_burn=()):
    """show 與 brief 共用的即時分派資料：帳號名冊、額度、依策略排好的實例、分派表與第二意見改判。只讀不寫。"""
    import account_pool
    import accounts  # 帳號名冊與模型過濾；accounts 也 import 這支，所以在這裡才載入
    if mine is None:
        mine = effective_personal(None, state=state, data=data, pol=pol)
    pdoc = account_pool.load_dispatch_state(state)
    rows, judge, model_note = accounts.annotate(pol, mine, data, state, pool_doc=pdoc)
    filtered, hints = accounts.filtered_summary(pol, mine, state, accounts.rates_index())
    profiles = accounts.unregistered_profiles()
    if notice := profile_notice(profiles):
        hints = [*hints, notice]
    th = pol["usage_signal"]["claude_weekly_threshold_pct"]
    c_quotas = account_pool.claude_quotas(state, rows, mine, th)
    c_sel = account_pool.select_claude_instance(rows, mine, c_quotas, pdoc)
    # Codex（GPT）：只讀 T3 快取的 usageLimits.windows；GPT 第二意見的 usage_gate 用 codex_weekly_threshold_pct
    x_th = pol["usage_signal"].get("codex_weekly_threshold_pct", th)
    x_quotas = account_pool.codex_quotas(state, rows, mine, x_th, state_doc=pdoc)
    x_sel = account_pool.select_claude_instance(rows, mine, x_quotas, pdoc, driver="codex")
    pends = list_pending(state)
    pend_map = account_pool._gemini_pending_levels(pol, pending=pends)
    # Antigravity（N06）：同類別多個實例時依該類別的額度桶排 weekly-first（快到期先燒、冷卻與見底跳過、舊快取排後）
    a_sel, orders = {}, {"codex": x_sel.get("ordered")}
    if any(r.get("driver") == "antigravity" for r in rows):
        shared_agy = account_pool.deskcat_agy_snapshot()
        for cname, spec in (pol.get("model_classes") or {}).items():
            if spec.get("driver") != "antigravity":
                continue
            bkt = account_pool.bucket_of("antigravity", spec.get("model"))
            if bkt not in account_pool.AGY_QUOTA_BUCKETS:
                continue
            if bkt not in a_sel:
                a_sel[bkt] = account_pool.select_agy_instances(
                    rows, mine, pdoc, bucket=bkt, shared=shared_agy,
                    pending_by_instance=pend_map if bkt == "gemini" else None,
                )
            orders[cname] = a_sel[bkt]["ordered"]
    plan = account_pool.failover_plan(pol, mine, rows, pdoc, c_quotas, pending=pends)
    alerts = account_pool.pending_alerts(pdoc, rows)
    u = weekly_usage(state, th)  # 這段對話自己（native）的狀態列快照
    per_inst = {q["instance"]: instance_usage(q, th) for q in c_quotas}
    per_inst.update({q["instance"]: instance_usage(q, x_th) for q in x_quotas})
    if u.get("over") is not None:
        per_inst["native"] = u
    verified = verified_pairs(state)
    depleted = account_pool.depleted_instances(c_sel, x_sel)  # 5 小時或每週額度已見底：主路由與審查都不派
    limits = _gemini_limits(pol, a_sel["gemini"], pends) if "gemini" in a_sel else {}
    table = resolved(pol, mine, agent, judge, model_note, claude_order=c_sel.get("ordered"),
                     verified=verified, usage=per_inst, orders=orders, depleted=depleted, gemini_limits=limits)
    sob = pol.get("second_opinion_burn") or {}
    cands = account_pool.burn_candidates(rows, mine, c_quotas + x_quotas, pdoc, within_hours=sob.get("within_hours"),
                                         min_remaining_pct=sob.get("min_weekly_remaining_pct", 20), forced=list(forced_burn or []))

    def extra_judge(iid, model):
        if model.startswith("gemini-"):
            reason = limits.get("medium", {}).get(iid, {}).get("blocked")
            if reason:
                return False, reason
        return judge(iid, model)

    if cands.get("antigravity"):
        # 僅保留該實例在到期桶實際至少有一個可派模型的候選（涵蓋登記、排除、T3 模型白名單與雙視窗／待結預留）。
        classes = pol.get("model_classes") or {}
        inst_map = (mine or {}).get("instances") or {}

        def _agy_bucket_usable(iid, bucket):
            spec = inst_map.get(iid) or {}
            for cname in spec.get("classes") or ():
                cspec = classes.get(cname) or {}
                model = cspec.get("model") if cspec.get("driver") == "antigravity" else None
                if not model:
                    continue
                if bucket is not None:
                    m_bkt = account_pool.bucket_of("antigravity", model)
                    if m_bkt != bucket and not (bucket in ("argon", "carbon") and m_bkt == "gemini"):
                        continue
                if model_note and model_note(model):
                    continue
                if extra_judge(iid, model)[0]:
                    return True
            return False

        kept = [c for c in cands["antigravity"] if _agy_bucket_usable(c["instance"], c.get("bucket"))]
        if kept:
            cands["antigravity"] = kept
        else:
            cands.pop("antigravity", None)

    burn = burn_decision(pol, mine, cands, agent, extra_judge, model_note, verified, depleted=depleted)
    manual = manual_candidates(rows, pdoc)
    return {"unregistered_profiles": profiles, "rows": rows, "filtered": filtered, "hints": hints, "threshold": th, "claude_quotas": c_quotas, "manual": manual,
            "claude_selection": c_sel, "codex_quotas": x_quotas, "codex_selection": x_sel, "codex_threshold": x_th,
            "agy_selection": a_sel,
            "failover": plan, "alerts": alerts, "usage": u, "usage_by_instance": per_inst, "depleted": depleted,
            "table": table, "burn": burn}


def model_family(pol, cls):
    """審查要換「不同家的模型」：看模型代號是哪一家（antigravity-opus 跑的是 Claude 的模型，算 Claude；GPT 算 codex）。"""
    return class_family(pol["model_classes"][cls])


def brief_channels(pol, mine, driver, instance):
    """建議管道，依序：原生子代理就是 native；Antigravity 的模型照使用者的 visibility；指定 T3 實例的走 T3 的三個管道。"""
    if instance == "native":
        return ["native"]
    if driver == "antigravity" and pol.get("visibility"):
        chans = [c.get("channel") for c in visibility(pol, mine)["channels"] if c.get("channel") in CHANNELS]
        if chans:
            return chans
    return list(T3_CHANNELS)


def _brief_option(pol, mine, o):
    drv = pol["model_classes"][o["class"]]["driver"]
    insts = list(o.get("instances") or [])
    chans = brief_channels(pol, mine, drv, insts[0] if insts else None)
    return {"kind": o.get("kind"), "class": o["class"], "model": o["model"], "driver": drv,
            "quota": (o.get("quota") or {}).get(insts[0]) if insts else None,
            "thinking_name": o["thinking_name"], "thinking": o["thinking"],
            "options": dispatch_options(pol["model_classes"][o["class"]], mine, insts),
            "instance": insts[0] if insts else None, "instances": insts, "unverified": list(o.get("unverified") or []),
            "channel": chans[0], "channels": chans, "when": o.get("when"), "note": o.get("role") or o.get("note"),
            "trial": o.get("trial") if o.get("kind") == "route" else None}


def _skip_reason(o):
    if o.get("filtered"):
        return f"已過濾：{o['filtered']}"
    if o.get("single_vendor_skip"):
        return "單一供應商無跨家對象，跳過"
    if o.get("superseded"):
        return f"已有 {o['superseded']}"
    if o.get("blocked"):
        return str(o["blocked"][0].get("why") or "不能自動派")
    if o.get("opt_in_missing"):
        return "選配沒宣告"
    return "沒有實例"


def resolve_author_class(pol, author_class):
    """--author-class 可以寫類別或家族名（claude、gemini、codex；gpt 是 codex 的別名）：家族名對到該家第一個
    非選配類別（claude → claude-opus、gemini → gemini-carbon、codex → codex-sol）。不認得就回 None。"""
    classes = pol["model_classes"]
    if author_class in classes:
        return author_class
    fam = FAMILY_ALIASES.get(str(author_class or "").lower())
    if not fam:
        return None
    picks = [c for c, spec in classes.items() if class_family(spec) == fam]
    return next((c for c in picks if not classes[c].get("opt_in")), picks[0] if picks else None)


# 手動帳號提示暫停的 driver：2026-11-30「Q1 到 Q5 決定落地規格」11-30 追加第 3 點「Gemini 手動帳號『推薦＋點頭』暫不實作」
# （主控查到同機多個消費版帳號的風險、Google 看不到使用者有沒有點頭，已收回建議，等使用者重新拍板）。
# 帳號登記照留（profile 的 instances 不動），只是 brief 不把它們列進 review.manual；使用者重新拍板後把這裡清空。
MANUAL_HINT_PAUSED_DRIVERS = ("antigravity",)


def manual_candidates(rows, state_doc=None, now=None):
    """可手動派的帳號（brief 找不到能自動派的跨家審查者時提示用）：profile 有登記、本人名下、只給手動、T3 裡有而且沒停用、
    沒被狀態檔擋住。沒登記或擁有人未確認的不列（例如擁有人未確認的 GPT 帳號）；Gemini（antigravity）手動帳號
    照 11-30 追加決定暫停推薦（MANUAL_HINT_PAUSED_DRIVERS）。回 [{instance, driver, account}]。"""
    import account_pool
    out = []
    for r in rows or []:
        if (r.get("usage_scope") != "manual_only" or not r.get("registered") or r.get("owner") not in (None, "self")
                or r.get("in_t3") is not True or r.get("enabled") is False or r.get("driver") in MANUAL_HINT_PAUSED_DRIVERS):
            continue
        if state_doc is not None and account_pool.is_blocked(state_doc, r["id"], driver=r.get("driver"), now=now)[0]:
            continue
        forb = sorted((((state_doc or {}).get("accounts") or {}).get(r["id"]) or {}).get("forbidden_models") or {})
        out.append({"instance": r["id"], "driver": r.get("driver"),
                    "account": r.get("account") or r.get("label") or r["id"],
                    "forbidden_models": forb})
    return out


def effort_assignments(pol, mine, rows=(), pendings=(), work_id=None, *, project=None):
    """降檔閘（個人層 effort_trials 有啟用的才算）這次要用哪一臂：{名稱: {thinking, why}}。
    以工作包為單位交替：同專案的同一個 --work 沿用上次那一臂；否則看帶標記的紀錄＋還沒記 log 的 pending，
    哪一臂的工作包少就派哪一臂；一樣多就跟最近一次相反；都沒有就從低檔（arm）開始。"""
    out = {}
    work_key = sample_work_key({"project": project, "work_id": work_id})
    for name, tr in active_effort_trials(pol, mine).items():
        arms = (tr["arm"], tr["baseline"])
        tagged = [r for r in list(rows) + list(pendings)
                  if isinstance(r, dict) and r.get("effort_trial") == name and r.get("thinking") in arms]
        tagged.sort(key=_trial_ts_sort_key)
        prev = next((r for r in reversed(tagged) if work_key and sample_work_key(r) == work_key), None)
        if prev:
            out[name] = {"thinking": prev["thinking"], "why": f"同一個工作包 {work_id} 沿用上次的 {prev['thinking']}"}
            continue
        seen, counts = set(), dict.fromkeys(arms, 0)
        for r in tagged:
            key = sample_work_key(r) or id(r)
            if (r["thinking"], key) in seen:
                continue
            seen.add((r["thinking"], key))
            counts[r["thinking"]] += 1
        if not tagged:
            th, why = tr["arm"], "還沒有紀錄，從低檔開始"
        elif counts[arms[0]] != counts[arms[1]]:
            th = min(arms, key=lambda a: counts[a])
            why = f"{th} 的工作包較少（{arms[0]} {counts[arms[0]]}、{arms[1]} {counts[arms[1]]}）"
        else:
            last = tagged[-1]["thinking"]
            th = arms[1] if last == arms[0] else arms[0]
            why = f"兩臂一樣多（各 {counts[arms[0]]}），跟最近一次（{last}）相反"
        out[name] = {"thinking": th, "why": why}
    return out


def _apply_effort(pol, mine, opt, level, assign):
    """主路由或備援是降檔閘的類別與級別時，思考程度換成這次分到的那一臂，並標上閘的名字。
    任一臂被個人層 forbid_thinking 禁用（check 會報錯）時整個閘暫停：沿用合規路由的檔位、不標閘名，附 effort_conflict 提示。"""
    if not opt or opt.get("kind") != "route":
        return opt
    for name, tr in active_effort_trials(pol, mine).items():
        if name in (assign or {}) and opt["class"] == tr.get("class") and level in (tr.get("levels") or []):
            bad = [t for t in (tr["arm"], tr["baseline"]) if t in forbidden_thinking(pol, opt["class"], mine)]
            if bad:
                return {**opt, "effort_conflict": (f"降檔閘 {name} 暫停：{'、'.join(bad)} 被你的 forbid_thinking 禁用，"
                                                   f"這次沿用合規路由 {opt['thinking']}；改 effort_trials 或 forbid_thinking 其一")}
            a = assign[name]
            return {**opt, "thinking": a["thinking"], "effort_trial": name, "effort_why": a["why"],
                    "effort_arms": (tr["arm"], tr["baseline"])}
    return opt


def effective_policy(pol, state=None):
    """唯讀套用已簽核 compiled-plan.json（status in accepted/bootstrap）；無檔或毀損時原樣回傳 pol，絕不寫檔。"""
    if state is None:
        return pol
    cpath = Path(state) / "dispatch" / "compiled-plan.json"
    if not cpath.is_file():
        return pol
    try:
        plan_doc = json.loads(cpath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return pol
    if not isinstance(plan_doc, dict) or plan_doc.get("status") not in ("accepted", "bootstrap"):
        return pol
    routes_map = plan_doc.get("routes_by_level")
    reviews_map = plan_doc.get("reviews_by_level")
    if not isinstance(routes_map, dict) and not isinstance(reviews_map, dict):
        return pol
    eff = dict(pol)
    eff_classes = dict(pol.get("model_classes") or {})
    # 若計畫包含環境新發現的 auto:<slug> 類別，動態補齊類別定義供 resolved() 解析
    for duty_info in (plan_doc.get("duties") or {}).values():
        if not isinstance(duty_info, dict):
            continue
        for c in duty_info.get("candidates") or []:
            cname = c.get("class")
            if isinstance(cname, str) and cname.startswith("auto:") and cname not in eff_classes and c.get("driver") and c.get("model"):
                auto_entry = {
                    "driver": c["driver"],
                    "model": c["model"],
                    "default_thinking": c.get("thinking") or "high",
                    "max_thinking": "xhigh",
                }
                req_opts = REQUIRED_CLASS_OPTIONS.get(c["driver"])
                if req_opts:
                    auto_entry["options"] = dict(req_opts)
                opt_parent = opt_in_parent_class(pol, str(c["model"]))
                if opt_parent:
                    auto_entry["opt_in"] = True
                    auto_entry["opt_in_family"] = opt_parent
                eff_classes[cname] = auto_entry
    eff["model_classes"] = eff_classes
    if isinstance(plan_doc.get("model_tiers"), dict):
        eff["_model_tiers"] = dict(plan_doc["model_tiers"])
    eff_levels = {}
    for lv_name, lv in (pol.get("levels") or {}).items():
        lv_cp = dict(lv)
        if isinstance(routes_map, dict) and isinstance(routes_map.get(lv_name), list):
            valid_routes = [o for o in routes_map[lv_name] if isinstance(o, dict) and o.get("class") in eff_classes]
            if valid_routes:
                lv_cp["route"] = valid_routes
        if isinstance(reviews_map, dict) and isinstance(reviews_map.get(lv_name), list):
            raw_revs = reviews_map[lv_name]
            valid_revs = [o for o in raw_revs if isinstance(o, dict) and o.get("class") in eff_classes]
            # P2-4：原計畫非空卻全因類別改名被篩空時，保留靜態 second_opinion 免靜默關閉審查
            if valid_revs or not raw_revs:
                if not raw_revs:
                    lv_cp["unfilled_reviews"] = lv_cp.get("second_opinion") or []
                lv_cp["second_opinion"] = valid_revs
        eff_levels[lv_name] = lv_cp
    eff["levels"] = eff_levels
    return eff


def account_audit(live, options, picked, floor=None):
    """沿用同一次選路快照與適用選項，逐帳列出兩個視窗和排除原因，不重新探測。"""
    import account_pool

    quotas = {q["instance"]: q for key in ("codex_quotas", "claude_quotas") for q in live.get(key, ())}
    now = datetime.now(UTC)
    agy = {(c["instance"], bucket): c.get("bucket_status") or {}
           for bucket, selection in live.get("agy_selection", {}).items()
           for c in selection.get("candidates", ())}

    def window(q, key):
        reset = account_pool.parse_ts(q.get(key + "_resets_at"))
        pct = q.get(key + "_remaining_pct")
        if (q.get(key + "_reset_passed") or (reset and reset <= now)
                or q.get("status") in ("stale", "reset_passed", "expired") or q.get("stale")):
            pct = None
        value = "未知" if pct is None else f"{pct:g}%"
        return value + (" 重置 " + reset.astimezone().isoformat(timespec="minutes") if reset else " 重置未知")

    result = []
    for row in live.get("rows", ()):
        iid = row["id"]
        driver = row["driver"]
        # 編譯計畫的 auto: 類別可能只在阻斷清單留下實例對應。
        relevant = [o for o in options if o["class"] in row["classes"] or iid in o.get("instances", ())
                    or any(b["instance"] == iid for b in o.get("blocked", ()))]
        if driver == "antigravity":
            buckets = {account_pool.bucket_of(driver, o["model"]) for o in relevant}
            if not buckets:
                buckets = {"3p" if c == "antigravity-opus" else "gemini" for c in row["classes"]} or {"gemini"}
        else:
            buckets = {driver}
        for bucket in sorted(buckets):
            q = agy.get((iid, bucket), {}) if driver == "antigravity" else quotas.get(iid, {})
            reasons = []
            if iid == picked.get("instance") and any(o["class"] == picked.get("class") for o in relevant
                    if driver != "antigravity" or account_pool.bucket_of(driver, o["model"]) == bucket):
                reasons.append(f"{picked['class']} 已選")
            elif row.get("in_t3") is False and iid != "claudeAgent":
                reasons.append("T3 未連接或實例已移除")
            elif row.get("enabled") is False:
                reasons.append("T3 已停用")
            elif driver == "antigravity" and row.get("owner") != "self":
                reasons.append("未登記本人持有 owner: self")
            elif not row["auto"][0]:
                reasons.append(row["auto"][1])
            else:
                for o in relevant:
                    if driver == "antigravity" and account_pool.bucket_of(driver, o["model"]) != bucket:
                        continue
                    why = next((b["why"] for b in o.get("blocked", ()) if b["instance"] == iid), None)
                    if not why and floor:
                        reasons.append(floor["headline"])
                        continue
                    if not why and o["skip"]:
                        why = _skip_reason(o)
                    elif not why and iid in o["instances"]:
                        why = "候選"
                    if why:
                        reasons.append(f"{o['class']} {why}")
            if not reasons:
                allowed = "、".join(row["classes"]) or "無"
                reasons.append(f"無符合本次任務及授權的模型（登記類別 {allowed}）")
            result.append({"instance": iid, "classes": row["classes"], "reason": "、".join(dict.fromkeys(reasons)),
                           "weekly": window(q, "weekly"), "five_hour": window(q, "five_hour"),
                           "bucket": "Gemini" if bucket == "gemini" else bucket})
    return result


def audit_message(text, rows, extra="", extra_short=""):
    detail = account_audit_text(rows) if rows else ""
    hint = f"已核對 {len(rows)} 筆額度，完整原因與重置時間見 --json（不加 --track）" if rows else ""
    short = extra_short or extra
    candidates = []
    if detail and extra:
        candidates.append(f"{detail}\n{extra}")
    if detail and short and short != extra:
        candidates.append(f"{detail}\n{short}")
    if hint and extra:
        candidates.append(f"{hint}\n{extra}")
    if hint and short and short != extra:
        candidates.append(f"{hint}\n{short}")
    if detail:
        candidates.append(detail)
    if extra:
        candidates.append(extra)
    if short and short != extra:
        candidates.append(short)
    if hint:
        candidates.append(hint)
    for suffix in candidates:
        full = f"{text}\n{suffix}"
        if len(full.encode("utf-8")) <= BRIEF_MAX_BYTES:
            return full
    return text


def account_audit_text(rows):
    return "\n".join(f"{r['instance']} [{r['bucket']}] 週{r['weekly']}、5h {r['five_hour']}，{r['reason']}"
                     for r in rows)


def brief_pick(pol, mine, table, burn, task, author_class=None, manual=None, effort=None, brief_blocks=None,
               override_floor=False, data=None, state=None, audit_options=None):
    """從 resolved() 的分派表挑這個任務類型要用的：第 1 個沒跳過、接這個任務的主路由（route），加最多 1 個備援；
    有前置（prework）就附第一個能派的；給了作者類別就附審查選項（第一個不同家模型的第二意見；額度到期改判只附成
    burn_extra 附加工作提示，不當審查，最後再過 cross_family_review_guard 驗作者家族）。
    author_class 可以寫家族名（claude、gemini、codex／gpt）。manual：manual_candidates 的結果，找不到能自動派的跨家審查者時
    改印可手動派的帳號（要使用者同意）。effort：effort_assignments 的結果（降檔閘有啟用才有），套到主路由與備援。"""
    tasks, classes = pol["tasks"], pol["model_classes"]
    if task not in tasks:
        raise SystemExit(f"任務類型不存在：{task}，可選：{'、'.join(tasks)}")
    if author_class:
        resolved_cls = resolve_author_class(pol, author_class)
        if not resolved_cls:
            raise SystemExit(f"模型類別不存在：{author_class}，可選：{'、'.join(classes)}，或家族名 claude、gemini、codex（gpt）")
        author_class = resolved_cls
    level = tasks[task]["level"]
    lv = table[level]

    def takes(o):
        return not o.get("tasks") or task in o["tasks"]

    routes = [o for o in lv["options"] if o["kind"] == "route" and takes(o)]
    if audit_options is not None and not author_class:
        audit_options.extend(routes)
    usable = [o for o in routes if not o["skip"]]
    primary = _apply_effort(pol, mine, _brief_option(pol, mine, usable[0]) if usable else None, level, effort)
    backup = _apply_effort(pol, mine, _brief_option(pol, mine, usable[1]) if len(usable) > 1 else None, level, effort)
    first = routes.index(usable[0]) if usable else len(routes)
    # 已跳過只列這個人有的那幾家（有實例或被擋下的實例）；沒有的家族（例如只訂 GPT 的人的 Claude、Gemini）不列，免得看起來能派
    have = {classes[o["class"]]["driver"] for lvx in table.values() for o in lvx["options"]
            if o.get("instances") or o.get("blocked")}
    have |= {classes[o["class"]]["driver"] for lvx in table.values() for o in lvx["options"] if "native" in (o.get("instances") or [])}
    skipped = [{"class": o["class"], "why": _skip_reason(o)} for o in routes[:first] if classes[o["class"]]["driver"] in have]
    pre = next((o for o in lv["options"] if o["kind"] == "prework" and takes(o) and not o["skip"]), None)
    review = None
    if author_class:
        has_second_opinion = any(o["kind"] == "second_opinion" and takes(o) for o in lv["options"])
        if not has_second_opinion and any(takes(o) for o in pol["levels"][level].get("unfilled_reviews", [])):
            review = {"source": "none", "author_class": author_class,
                      "why": "編譯計畫沒有符合本級條件的審查候選"}
        elif not has_second_opinion:
            review = {"source": "none", "author_class": author_class,
                      "policy_missing": True, "why": "這一級政策沒有設第二意見審查"}
        else:
            swap = next((s for s in (burn or {}).get("swaps") or []
                         if (burn or {}).get("triggered") and s.get("author_class") == author_class), None)
            # 單一可自動派帳號時無法滿足「不同帳號」：依政策維持跨家第二意見，不吞掉跨家審查者
            if swap:
                author_drv = classes[author_class]["driver"]
                mine_insts = (mine or {}).get("instances") or {}
                same_drv_auto = [k for k, v in mine_insts.items()
                                 if isinstance(v, dict) and v.get("driver") == author_drv
                                 and v.get("classes") and v.get("usage_scope") != "manual_only"]
                if mine_insts and len(same_drv_auto) <= 1:
                    swap = None
            fam, author_model = model_family(pol, author_class), classes[author_class]["model"]

            def _family_ok(o):
                """不同家、不同模型、接這個任務；選項寫了 author_families 的只審那幾家的產出；編譯計畫另強制 tier 門檻。"""
                if o["kind"] != "second_opinion" or not takes(o):
                    return False
                if model_family(pol, o["class"]) == fam or o["model"] == author_model:
                    return False
                if o.get("author_families") and fam not in o["author_families"]:
                    return False
                # 政策明訂 gemini-pro（Neon）僅作審 Claude Opus 的備援，不得降級審 Claude Fable
                if author_class == "claude-fable" and o["class"] == "gemini-pro":
                    return False
                # P1-3：來自編譯器計畫的審查選項帶 tier 欄位時，強制守住 reviewer_code <= T3 與 reviewer_arch <= author_tier
                if o.get("tier") is not None:
                    import routing_compiler
                    rev_duty = o.get("duty") or (duty_for(task, author_class=author_class) if task in TASK_DUTY_MAP else None)
                    if rev_duty == "reviewer_code" and not routing_compiler.tier_meets_floor(o["tier"], "T3"):
                        return False
                    if rev_duty == "reviewer_arch":
                        author_tier = (pol.get("_model_tiers") or {}).get(author_class)
                        if not routing_compiler.check_reviewer_arch_eligible(o["tier"], author_tier):
                            return False
                return True

            def _standby(o, *, audit=False):
                """主選項只審特定家族（例如 Fable 只審 Gemini）而作者不在其中時，被它取代的備援（Opus xhigh）照樣能用。"""
                sb = o.get("standby") or {}
                if (o.get("superseded") and o.get("superseded_for") and fam not in o["superseded_for"]
                        and (sb.get("instances") or (audit and sb))):
                    return {**o, "instances": list(sb.get("instances") or []), "unverified": list(sb.get("unverified") or []),
                            "blocked": list(sb.get("blocked") or []), "skip": not sb.get("instances"),
                            "superseded": None}
                return None

            def _cross_eligible(o):
                return _family_ok(o) and (not o["skip"] or _standby(o) is not None)

            if audit_options is not None:
                audit_options.extend((_standby(o, audit=True) if o["skip"] else None) or o
                                     for o in lv["options"] if _family_ok(o))
            cross = next((o for o in lv["options"] if _cross_eligible(o)), None)
            if cross is not None and cross["skip"]:
                cross = _standby(cross)
            # 寫的與審的必須不同家（data/rules/dispatch.md）：額度到期改判（swap）一律不當審查，
            # 審查只取跨家人選；改判只在有跨家審查時附成「附加工作」提示（2026-12-03 修正）
            if cross:
                review = {"source": "cross_vendor", "author_class": author_class, **_brief_option(pol, mine, cross)}
                if swap:
                    review["burn_extra"] = {
                        "class": swap["class"], "model": swap["model"], "thinking_name": swap["thinking_name"],
                        "thinking": swap["thinking"], "options": dispatch_options(classes[swap["class"]], mine, swap["instances"]),
                        "instances": list(swap["instances"]), "unverified": list(swap.get("unverified") or []),
                        "why": BURN_EXTRA_WHY}
            else:
                review = {"source": "none", "author_class": author_class,
                          "why": "這一級沒有能自動派的對等不同家審查者：不自動做跨家審查，也不讓同一個模型審自己"}
                if swap:
                    review["why"] += "；額度到期的同家改判不能取代跨家審查"
                # 可手動派的跨家帳號（要使用者同意）：照政策第二意見的順序，跳過已被過濾（exclude_models／淘汰）的選項，
                # 並避開該手動帳號本身禁用（forbidden_models）的模型；若某選項在同供應商已回報 model_forbidden，優先選後面未被禁的正式選項
                def _opt_model_forbidden(opt):
                    return any("model_forbidden" in str(b.get("why") or "") for b in (opt.get("blocked") or []))

                manual_cands = []
                for o in lv["options"]:
                    if o.get("filtered") or not _family_ok(o):
                        continue
                    drv = classes[o["class"]]["driver"]
                    m_norm = str(o.get("model") or "").strip().lower()
                    insts = [m["instance"] for m in (manual or [])
                             if m.get("driver") == drv and m_norm not in {str(x).lower() for x in (m.get("forbidden_models") or ())}]
                    if insts:
                        manual_cands.append((o, insts))
                picked_manual = None
                if manual_cands:
                    first_drv = classes[manual_cands[0][0]["class"]]["driver"]
                    same_drv_cands = [(o, insts) for o, insts in manual_cands if classes[o["class"]]["driver"] == first_drv]
                    picked_manual = next(((o, insts) for o, insts in same_drv_cands if not _opt_model_forbidden(o)),
                                         same_drv_cands[0])
                if picked_manual is not None:
                    o, insts = picked_manual
                    review["manual"] = {"class": o["class"], "model": o["model"], "thinking_name": o["thinking_name"],
                                        "thinking": o["thinking"], "options": dispatch_options(classes[o["class"]], mine, insts),
                                        "instances": insts}
                # 同家降級（照 second_opinion_burn.same_vendor）：只在沒有其他家可自動派時提示，標明不是跨家審查
                configured = {(sp or {}).get("driver") for sp in ((mine or {}).get("instances") or {}).values()
                              if (sp or {}).get("classes") and (sp or {}).get("usage_scope") != "manual_only"}
                configured |= {classes[o["class"]]["driver"] for o in lv["options"] if "native" in (o.get("instances") or [])}
                sv = ((pol.get("second_opinion_burn") or {}).get("same_vendor") or {}).get(author_class) or {}
                rc, rinst = next(((key, list(o["instances"])) for key in preferred_classes(pol, sv.get("class"))
                                   for lvx in table.values() for o in lvx["options"]
                                   if o["class"] == key and o.get("instances")), (None, []))
                if rinst and len(configured) <= 1:  # 對照的審查者這個人沒有就不提示（不出現沒有的家族或模型）
                    review["same_vendor"] = {"class": rc, "model": classes[rc]["model"],
                                             "thinking_name": thinking_option(classes[rc]["driver"]),
                                             "thinking": sv.get("thinking"), "options": dispatch_options(classes[rc], mine, rinst),
                                             "instances": rinst}
    review = cross_family_review_guard(pol, author_class, review)
    active_duty = duty_for(task, author_class=author_class) if task in TASK_DUTY_MAP else None
    if review is not None and active_duty:
        review["duty"] = active_duty
    prework = _brief_option(pol, mine, pre) if pre else None
    picked = [x for x in (primary, backup, prework, review) if x and x.get("driver")]
    is_rev = bool(author_class) or task == "verify"
    gate_text = falsifiable_gate_for(pol, task, is_review=is_rev)
    bt_name, bt_ctrl, bt_why = None, False, None
    if not is_rev and brief_blocks:
        for tname, tinfo in brief_blocks.items():
            tr_spec = ((pol or {}).get("trials") or {}).get(tname) or {}
            if task in (tr_spec.get("tasks") or []):
                bt_name = tname
                bt_ctrl = bool(tinfo.get("control"))
                bt_why = tinfo.get("why")
                if bt_ctrl:
                    gate_text = None
                break
    rev_rule = review_prompt_rule_for(pol) if (task == "verify" or (review and review.get("class"))) else None
    out = {"task": task, "level": level, "level_name": lv.get("name", level), "duty": active_duty,
           "primary": primary, "backup": backup,
           "prework": prework, "review": review, "skipped": skipped,
           "effort_trial": (primary or {}).get("effort_trial"),
           "falsifiable_gate": gate_text,
           "review_prompt_rule": rev_rule,
           "antigravity_finish": list(AGY_FINISH_SHORT) if any(x["driver"] == "antigravity" for x in picked) else None}
    if bt_name:
        out.update({"brief_trial": bt_name, "brief_control": bt_ctrl, "brief_trial_why": bt_why})
    usable_opts = [_apply_effort(pol, mine, _brief_option(pol, mine, u), level, effort) for u in usable]
    import routing_compiler
    return routing_compiler.evaluate_floor_gate(
        pol, out, data=data, state=state, usable_routes=usable_opts, override_floor=override_floor,
    )


def _runner():
    """保留 skill 或直接執行的入口，用絕對路徑讓 log 樣板在外部專案也能執行。"""
    invoked = Path(sys.argv[0])
    entry = invoked if invoked.name == "run.py" else Path(__file__)
    return f"uv run {shlex.quote(entry.resolve().as_posix())}"


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _brief_line(head, o, channels=True):
    inst = _clip(o["instance"] or "—", 40)
    more = [_clip(i, 24) for i in o["instances"][1:3]]
    inst += f"（另有 {'、'.join(more)}）" if more else ""
    inst += "（未實測，先小量探測）" if o["instance"] in (o.get("unverified") or []) else ""
    line = f"{head}：{o['class']}（{o['model']}）{o['thinking_name']} {o['thinking']}{options_text(o)}；實例 {inst}"
    if o.get("quota"):
        line += f"（{o['quota']['text']}）"
    return line + (f"；管道 {' > '.join(o['channels'])}" if channels else "")


def refactor_checklist(desc):
    """任務說明含「重構／重寫／refactor／rewrite」就回 fix 清單提示文字，否則 None；只給提示，不跑 git。"""
    return REFACTOR_CHECKLIST_HINT if desc and REFACTOR_KEYWORDS_RE.search(desc) else None


def brief_text(b, runner="uv run scripts/run.py", limit=BRIEF_MAX_BYTES):
    """brief 的純文字輸出，UTF-8 不超過 limit bytes（pinned 高風險硬停首行優先於極小 limit 永不截斷）。log 指令整行保留，放不下就提示改用 --track。"""
    p, verdict = b.get("primary"), "--verdict <pass|fail|partial|skipped>"
    rows = []  # (優先序, 文字)：0 是必要，數字越小越先保留；輸出照加入的順序
    command_rows, pinned_rows = set(), set()
    track_hint = ""

    def add(text, rank=0, *, command=False, pinned=False):
        if command:
            command_rows.add(len(rows))
        if pinned:
            pinned_rows.add(len(rows))
        rows.append((rank, text))

    fb = b.get("floor_blocked")
    if isinstance(fb, dict) and fb.get("headline"):
        add(fb["headline"], 0, pinned=True)
    add(f"brief：{b['task']} → {b['level_name']}（{b['level']}）；profile {b.get('profile') or '—'}")
    if b.get("floor_override"):
        add(b["floor_override"], 0)
    elif b.get("floor_warning"):
        add(b["floor_warning"], 1)
    if p:
        add(_brief_line("主路由", p))
        if p.get("when"):
            add(f"  條件：{_clip(p['when'], 70)}", 1)
    else:
        add("主路由：這一級沒有能派的選項；跑 show 看每個選項跳過的原因，不要自己派給清單外的模型")
    if b.get("backup"):
        add(_brief_line("備援", b["backup"]))
        if b["backup"].get("when"):
            add(f"  條件：{_clip(b['backup']['when'], 70)}", 2)
    r = b.get("review")
    if r:
        extra_r = ""
        if r.get("why"):
            extra_r = f"；{r['why']}"
        elif r.get("note") and "備援" in str(r["note"]):
            extra_r = f"；{_clip(r['note'], 48)}"
        add(_brief_line(f"審查（作者 {r['author_class']}）", r) + extra_r
            if r.get("class") else f"審查（作者 {r['author_class']}）：{r['why']}")
        m = r.get("manual")
        if m:
            add(f"  可手動派（手動帳號，要使用者同意）：{m['class']}（{m['model']}）{m['thinking_name']} {m['thinking']}"
                f"{options_text(m)}；帳號 {'、'.join(_clip(i, 24) for i in m['instances'][:3])}")
        sv = r.get("same_vendor")
        if sv:
            where = "、".join(_clip(i, 24) for i in sv["instances"][:2]) or "沒有能派的實例"
            add(f"  同家降級（只有一家，不算跨家審查，優先用跟作者不同的帳號）：{sv['class']}（{sv['model']}）"
                f"{sv['thinking_name']} {sv['thinking']}{options_text(sv)}；實例 {where}")
        be = r.get("burn_extra")
        if be:  # 額度到期改判只當附加工作：不算審查、不取代上面的跨家審查，放不下先裁
            add(f"  附加工作（額度快到期，不算審查）：{be['class']}（{be['model']}）{be['thinking_name']} {be['thinking']}"
                f"{options_text(be)}；實例 {'、'.join(_clip(i, 24) for i in be['instances'][:2])}", 5)
        if b.get("single_vendor_high_risk_gate"):
            add(b["single_vendor_high_risk_gate"], 1)
    if p and p.get("effort_trial"):
        add(f"降檔閘 {p['effort_trial']}：這次是 {p['thinking']} 臂（{_clip(p.get('effort_why'), 40)}）；"
            f"兩臂 {' 對 '.join(p.get('effort_arms') or ())}，同一個工作包不換臂")
    elif p and p.get("effort_conflict"):
        add(_clip(p["effort_conflict"], 120))
    if b.get("prework"):
        add(_brief_line("前置（可選，不下結論）", b["prework"], channels=False), 3)
    if b.get("skipped"):
        add("已跳過：" + "、".join(f"{s['class']}（{_clip(s['why'], 30)}）" for s in b["skipped"][:3]), 4)
    if b.get("antigravity_finish"):
        add("Antigravity 收尾（寫進任務說明）：" + "；".join(f"{i}. {t}" for i, t in enumerate(b["antigravity_finish"], 1)))
    if b.get("falsifiable_gate"):
        add(b["falsifiable_gate"], 2)
    if b.get("brief_trial"):
        arm_lbl = "對照臂（不注入外部證偽判準）" if b.get("brief_control") else "注入臂"
        add(f"深化區塊試行 {b['brief_trial']}：{arm_lbl}（{_clip(b.get('brief_trial_why'), 36)}）", 2)
    if b.get("review_prompt_rule"):
        wk_hint = "" if b.get("work_id") else "（建議帶 --work <工作包ID> 啟用 3 輪審查斷路器）"
        add(f"審查模板（寫進任務說明）{wk_hint}：{b['review_prompt_rule']}", 1)
    if b.get("test_tampering_alert"):
        add(b["test_tampering_alert"], 1)
    rb = b.get("review_breaker")
    if isinstance(rb, dict) and rb.get("forced_by"):
        add(f"審查斷路器特批放行（第 {rb['next_round']}/{rb['max_rounds']} 輪）：{_clip(rb['forced_by'], 48)}")
    elif isinstance(rb, dict) and rb.get("rounds_used") is not None:
        w_lbl = b.get("work_id") or "未指定--work"
        add(f"審查輪次（{w_lbl}）：第 {rb['next_round']}/{rb['max_rounds']} 輪（上限 {rb['max_rounds']} 輪）", 2)
    if b.get("refactor_checklist"):
        add(b["refactor_checklist"])
    is_review_target = bool(r and (r.get("class") or b.get("task") == "verify" or b.get("level") == "verify"))
    active = (r if r.get("class") else None) if is_review_target else p
    if active:
        tag = "（審查路由）" if is_review_target else ""
        add(f"任務說明寫明：級別 {b['level']}、{active['thinking_name']} {active['thinking']}{options_text(active)}{tag}、"
            "時間或回合上限（超過主控 task_cancel）；結果由主控驗收")
        if b.get("brief_id"):
            kind_tag = "［審查］" if is_review_target else ""
            add(f"brief_id：{b['brief_id']}（已記 pending{kind_tag}；收完結果用下面這行記，欄位與耗時自動帶入）")
            add(f"log：{runner} log --from-brief {b['brief_id']} {verdict}", command=True)
        else:
            log_args = (("--work", b.get("work_id")), ("--project", b.get("project")))
            # Windows PowerShell 5.1 傳原生 argv 時，會吃掉含空白且以反斜線結尾的參數之結束引號。
            if any(re.search(r"""['"‘’“”\x00-\x1f]""", value)
                   or (value.endswith("\\") and any(ch.isspace() for ch in value))
                   for _, value in log_args if value):
                track_hint = "工作 ID 或專案名稱無法可靠貼入指令。"
            work_args = "".join(f" {flag}{'=' if value.startswith(('-', '@')) else ' '}{shlex.quote(value)}"
                                for flag, value in log_args if value)
            where = "" if active["channel"] == "native" else f" --channel {active['channel']} --instance {active['instance']}"
            role_flag = " --role reviewer" if (is_review_target and b["task"] != "verify") else ""
            et = f" --effort-trial {active['effort_trial']}" if active.get("effort_trial") else ""
            has_work_for_bt = bool(str(b.get("work_id") or "").strip())
            eff_tr_name = active.get("trial") or (b.get("brief_trial") if (not is_review_target and has_work_for_bt) else None)
            tr = f" --trial {eff_tr_name}" if eff_tr_name else ""
            ctrl_flag = " --control" if (not is_review_target and has_work_for_bt and b.get("brief_trial") and b.get("brief_control") and not active.get("trial")) else ""
            add(f"log：{runner} log --task {b['task']} --class {active['class']} --thinking {active['thinking']}{where}{role_flag}"
                f"{et}{tr}{ctrl_flag}{work_args} {verdict}", command=True)
        # 備援帶試行標記時另印改用備援的記法（2026-12-01 PR #30 複審 P2：不然改用 GPT 備援的紀錄會掉 --trial）
        bk = None if is_review_target else b.get("backup")
        if bk and (bk.get("trial") or bk.get("effort_trial")):
            if b.get("brief_id"):
                # 追蹤模式：其他欄位與試行標記由 pending 的 backup 帶入，只要指定備援類別（第三輪複審 P2：短到不會被裁掉）
                add(f"改用備援時 log：{runner} log --from-brief {b['brief_id']} --class {bk['class']} {verdict}", command=True)
            else:
                where = "" if bk["channel"] == "native" else f" --channel {bk['channel']} --instance {bk['instance']}"
                role_flag = " --role reviewer" if b["task"] == "verify" else ""
                et = f" --effort-trial {bk['effort_trial']}" if bk.get("effort_trial") else ""
                tr = f" --trial {bk['trial']}" if bk.get("trial") else ""
                add(f"改用備援時 log：{runner} log --task {b['task']} --class {bk['class']} --thinking {bk['thinking']}"
                    f"{where}{role_flag}{et}{tr}{work_args} {verdict}", command=True)

    def render(keep):
        return "\n".join(text for i, (_, text) in enumerate(rows) if i in keep)

    keep = {i for i, (rank, _) in enumerate(rows) if rank == 0}
    for i in sorted((i for i, (rank, _) in enumerate(rows) if rank), key=lambda i: rows[i][0]):
        if len(render(keep | {i}).encode("utf-8")) <= limit:
            keep.add(i)
    # 必要行本身超過上限時先裁說明，log 指令不能裁到一半。
    over = len(render(keep).encode("utf-8")) - limit
    original = rows.copy()
    if over > 0:
        prose = sorted(keep - command_rows - pinned_rows, key=lambda i: -len(rows[i][1].encode("utf-8")))
        for i in prose:
            if over <= 0:
                break
            rank, s = rows[i]
            target = max(24, len(s.encode("utf-8")) - over - 3)
            while len(s.encode("utf-8")) > target and len(s) > 1:
                s = s[:-1]
            over -= len(rows[i][1].encode("utf-8")) - len((s + "…").encode("utf-8"))
            rows[i] = (rank, s + "…")
    text = render(keep)
    if not track_hint and len(text.encode("utf-8")) <= limit:
        return text

    # 完整指令放不下時，恢復原說明文字並優先保留提示（若已落盤 brief_id，優先保留傳入 runner 或 _runner() 絕對路徑之短指令）。
    rows = original
    if b.get("brief_id"):
        bid = b["brief_id"]
        verdict_tpl = "--verdict <pass|fail|partial|skipped>"
        short_cmd = f"收尾 log：{runner} log --from-brief {bid} {verdict_tpl}"
        if len(short_cmd.encode("utf-8")) > max(0, limit - 48):
            abs_cmd = f"收尾 log：{_runner()} log --from-brief {bid} {verdict_tpl}"
            short_cmd = abs_cmd if len(abs_cmd.encode("utf-8")) <= limit else f"log --from-brief {bid} {verdict_tpl}"[:limit]
        budget = max(0, limit - len(short_cmd.encode("utf-8")) - 1)
        body = render(keep - command_rows)
        if track_hint:
            body = "\n".join(filter(None, (track_hint, body)))
        trimmed_body = body.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
        return f"{trimmed_body}\n{short_cmd}" if trimmed_body else short_cmd.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    if command_rows:
        reason = track_hint or "log 指令超出顯示上限。"
        retry = "要記錄主路由，請移除 --author-class 並加上 --track。" if r is not None and not is_review_target else "請用相同參數加上 --track。"
        track_hint = reason + retry
    if pinned_rows:
        pin_txt = render(pinned_rows)
        rest_txt = "\n".join(filter(None, (track_hint, render(keep - command_rows - pinned_rows))))
        rem_b = max(0, limit - len(pin_txt.encode("utf-8")) - 1)
        tail = rest_txt.encode("utf-8")[:rem_b].decode("utf-8", errors="ignore").rstrip()
        return f"{pin_txt}\n{tail}" if tail else pin_txt
    text = "\n".join(filter(None, (track_hint, render(keep - command_rows))))
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def pending_dir(state):
    return Path(state) / "dispatch" / "pending"


def _prune_stale_pending(pdir, now):
    """順手清理超過 PENDING_TTL_DAYS 天的未結案 pending 孤檔，避免目錄長期堆積。"""
    cutoff = now.timestamp() - PENDING_TTL_DAYS * 86400
    try:
        for stale in pdir.glob("*.json"):
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def write_pending(state, b, now=None):
    """brief --track：把這次選路記成一筆 pending，回 (brief_id, 檔案路徑)。
    若帶了 --author-class（b['review'] 非空），追蹤的是審查路由（含 role='reviewer'）；無可派審查者則明確報錯。"""
    now = now or datetime.now(UTC)
    r = b.get("review")
    if r is not None:
        if not r.get("class"):
            raise SystemExit("這一級沒有可派的審查者，沒有東西可以追蹤（--track）；不做跨家審查，也不讓同一個模型審自己")
        picked = r
        role = "reviewer"
        route_target = "review"
    else:
        if isinstance(b.get("floor_blocked"), dict) and b["floor_blocked"].get("headline"):
            raise SystemExit(b["floor_blocked"]["headline"])
        picked = b.get("primary")
        if not picked:
            raise SystemExit("這一級沒有可派的主路由，沒有東西可以追蹤（--track）；跑 show 看每個選項跳過的原因")
        role = "reviewer" if b["task"] == "verify" else None
        route_target = "primary"
    brief_id = f"b{now.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"
    doc = {"brief_id": brief_id, "ts": now.isoformat(timespec="seconds"), "task": b["task"], "level": b["level"],
           "target": route_target, "class": picked["class"], "model": picked["model"], "thinking": picked["thinking"],
           "channel": picked["channel"], "instance": picked["instance"]}
    if b.get("origin") == "probe":
        doc["origin"] = "probe"
    if role:
        doc["role"] = role
        doc.update(b.get("review_scope", {}))
    if picked.get("effort_trial"):
        doc["effort_trial"] = picked["effort_trial"]
    if picked.get("trial"):
        doc["trial"] = picked["trial"]
    elif route_target == "primary" and b.get("brief_trial") and str(b.get("work_id") or "").strip():
        doc["trial"] = b["brief_trial"]
        doc["brief_trial"] = b["brief_trial"]
        if b.get("brief_control"):
            doc["control"] = True
            doc["brief_control"] = True
    if b.get("work_id"):
        doc["work_id"] = b["work_id"]
    elif role == "reviewer":
        doc["work_id"] = UNSCOPED_REVIEW_WORK_ID
    if b.get("project"):
        doc["project"] = b["project"]
    bk = b.get("backup") if route_target == "primary" else None
    if bk and bk.get("class"):  # 改用備援時 log --from-brief 對得上備援才沿用它的試行標記（PR #30 複審 P2）
        doc["backup"] = {k: bk[k] for k in ("class", "model", "thinking", "channel", "instance", "trial", "effort_trial")
                         if bk.get(k)}
    pdir = pending_dir(state)
    pdir.mkdir(parents=True, exist_ok=True)
    _prune_stale_pending(pdir, now)
    path = pdir / f"{brief_id}.json"
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return brief_id, path


_ORIG_WRITE_PENDING = write_pending


def list_pending(state, now=None):
    """還沒記 log 的 pending（降檔閘與斷路器用）；過期超過 PENDING_TTL_DAYS 天的孤檔與讀不懂的略過（唯讀不刪檔）。"""
    out = []
    cutoff = (now or datetime.now(UTC)).timestamp() - PENDING_TTL_DAYS * 86400
    try:
        files = sorted(pending_dir(state).glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            if f.stat().st_mtime < cutoff:
                continue
            doc = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


def read_pending(state, brief_id):
    """log --from-brief：讀 pending 檔，回 (內容, 路徑)；id 不合法、檔案不在或壞了就停，不寫半筆。"""
    if not BRIEF_ID_RE.match(str(brief_id or "")):
        raise SystemExit(f"brief_id 只能是英數、底線與連字號：{brief_id}")
    path = pending_dir(state) / f"{brief_id}.json"
    if not path.is_file():
        raise SystemExit(f"找不到這筆 brief 的 pending 檔：{path}（brief 要加 --track 才會記；已經記過 log 的會被清掉）")
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"pending 檔讀不懂：{path}（{e}）") from e
    if not isinstance(doc, dict):
        raise SystemExit(f"pending 檔不是 JSON 物件：{path}")
    return doc, path


def apply_pending(args, pending, pol=None, now=None, *, mine=None):
    """把 pending 的欄位補進沒顯式給的 log 參數；沒給 --duration-sec 就用現在減 brief 的時間。直接改 args。
    覆寫保護：
    - 顯式傳 --channel native 且沒給 --instance 時，instance 固定為 native，不沿用 pending 的外部實例；
    - 顯式傳 --class 且其 driver 與 pending 不同時，不沿用舊 driver 的 thinking、channel 與 instance。"""
    explicit_cls = getattr(args, "cls", None)
    explicit_channel = getattr(args, "channel", None)
    explicit_inst = getattr(args, "instance", None)
    # 顯式改用 brief 印的備援（--class 等於 pending 的 backup.class）：備援的欄位與試行標記取代主路由的（PR #30 複審 P2）
    bk = pending.get("backup") if isinstance(pending.get("backup"), dict) else None
    if bk and explicit_cls and explicit_cls != pending.get("class") and explicit_cls == bk.get("class"):
        has_bk_trial = isinstance(bk.get("trial"), str) and bool(bk.get("trial"))
        has_brief_trial = isinstance(pending.get("brief_trial"), str) and bool(pending.get("brief_trial"))
        drop_keys = {"effort_trial", "trial", "control", "brief_control"} if has_bk_trial else (
            {"effort_trial"} if has_brief_trial else {"effort_trial", "trial"}
        )
        merged = {**{k: v for k, v in pending.items() if k not in drop_keys},
                  **{k: bk[k] for k in ("class", "model", "thinking", "channel", "instance", "trial", "effort_trial")
                     if isinstance(bk.get(k), str) and bk[k]}}
        if has_brief_trial and not has_bk_trial:
            merged["trial"] = pending["brief_trial"]
        pending = merged
    if pending.get("origin") == "probe":
        args.origin = "probe"
    pending_cls = pending.get("class")
    driver_changed = False
    classes = (pol or {}).get("model_classes") or {}
    if (
        pol
        and explicit_cls
        and pending_cls
        and explicit_cls != pending_cls
        and explicit_cls in classes
        and pending_cls in classes
    ):
        driver_changed = classes[explicit_cls].get("driver") != classes[pending_cls].get("driver")

    if getattr(args, "task", None) is None and isinstance(pending.get("task"), str) and pending["task"]:
        args.task = pending["task"]
    if getattr(args, "role", None) is None and isinstance(pending.get("role"), str) and pending["role"]:
        args.role = pending["role"]
    if explicit_cls is None and isinstance(pending_cls, str) and pending_cls:
        args.cls = pending_cls
    if not driver_changed:
        if getattr(args, "thinking", None) is None and isinstance(pending.get("thinking"), str) and pending["thinking"]:
            cand_th = pending["thinking"]
            eff_cls = getattr(args, "cls", None)
            if eff_cls and eff_cls in classes and cand_th in THINKING:
                max_th = classes[eff_cls].get("max_thinking", "max")
                if max_th in THINKING and THINKING.index(cand_th) > THINKING.index(max_th):
                    cand_th = max_th
            args.thinking = cand_th
        if explicit_channel is None and isinstance(pending.get("channel"), str) and pending["channel"]:
            args.channel = pending["channel"]
        if explicit_inst is None and explicit_channel != "native" and isinstance(pending.get("instance"), str) and pending["instance"]:
            args.instance = pending["instance"]
    if getattr(args, "channel", None) == "native" and explicit_inst is None:
        args.instance = "native"
    elif explicit_channel is None and explicit_inst and explicit_inst != "native" and getattr(args, "channel", None) in (None, "native"):
        # 呼叫方顯式指定外部實例（例如 claudeAgent）但沒給 --channel：不沿用 pending 的 native 造成矛盾紀錄
        drv = ((pol or {}).get("model_classes") or {}).get(getattr(args, "cls", None), {}).get("driver")
        ext_chans = [c for c in brief_channels(pol or {}, mine, drv, explicit_inst) if c != "native"]
        args.channel = ext_chans[0] if ext_chans else T3_CHANNELS[0]
    if getattr(args, "work", None) is None and isinstance(pending.get("work_id"), str) and pending["work_id"]:
        args.work = pending["work_id"]
    if getattr(args, "project", None) is None and isinstance(pending.get("project"), str) and pending["project"]:
        args.project = pending["project"]
    raw_pending_pr = pending.get("pr") if pending.get("pr") is not None else pending.get("pr_number")
    norm_pr = _review_pr(None, raw_pending_pr)
    norm_branch = _review_branch(pending.get("branch"))
    args.review_scope = {k: v for k, v in (("pr", norm_pr), ("branch", norm_branch)) if v is not None}
    if (args.review_scope or pending.get("role") in ("reviewer", "judge")
            or pending.get("target") == "review" or pending.get("task") == "verify"):
        bound_pr = _review_pr(pending.get("work_id"), norm_pr)
        bound = {"work": pending.get("work_id"), "project": pending.get("project"),
                 "role": pending.get("role") or "reviewer", "origin": pending.get("origin") or "field",
                 "pr": bound_pr, "branch": norm_branch}
        normalize = {"pr": lambda v: _review_pr(None, v), "branch": _review_branch,
                     "project": _norm_project_key, "work": str.strip}
        for key, original in bound.items():
            value = getattr(args, key, None)
            norm = normalize.get(key, str)
            # 僅無 scope 之舊版 pending 允許補填缺漏的 work／project；含 pr／branch 或已綁定欄位一律不可改寫。
            allow_fill = key == "project" or (key == "work" and not args.review_scope)
            if value is not None and (
                (original is not None and norm(value) != norm(original))
                or (original is None and not allow_fill)
            ):
                raise SystemExit(f"--from-brief 不可改寫審查綁定 --{key}")
            if original is not None:
                setattr(args, key, original)
        if bound["work"] is None and getattr(args, "work", None) is not None:
            inferred_pr = _review_pr(args.work)
            if inferred_pr is not None and inferred_pr != bound_pr:
                raise SystemExit("--from-brief 不可改寫審查綁定 --work")
    # 降檔閘：類別與思考程度都跟 brief 分到的一樣才沿用標記；改了就不算這一臂（免得錯記污染對照）
    if (getattr(args, "effort_trial", None) is None and isinstance(pending.get("effort_trial"), str)
            and getattr(args, "cls", None) == pending_cls and getattr(args, "thinking", None) == pending.get("thinking")):
        args.effort_trial = pending["effort_trial"]
    # 試行標記（gpt-shadow 或 brief_block 如 ambitious-brief）：模型試行要求類別與檔位不變；brief_block 要求任務類型不變
    if getattr(args, "trial", None) is None and isinstance(pending.get("trial"), str):
        p_tr_spec = ((pol or {}).get("trials") or {}).get(pending["trial"]) if pol else None
        if isinstance(p_tr_spec, dict) and p_tr_spec.get("kind") == "brief_block":
            if getattr(args, "task", None) == pending.get("task"):
                args.trial = pending["trial"]
                if pending.get("control") and not getattr(args, "control", False):
                    args.control = True
        elif getattr(args, "cls", None) == pending_cls and getattr(args, "thinking", None) == pending.get("thinking"):
            args.trial = pending["trial"]
    if getattr(args, "duration_sec", None) is None:
        try:
            started = datetime.fromisoformat(str(pending.get("ts")))
        except ValueError:
            return args
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        cur_now = now or datetime.now(UTC)
        if cur_now.tzinfo is None:
            cur_now = cur_now.replace(tzinfo=UTC)
        else:
            cur_now = cur_now.astimezone(UTC)
        args.duration_sec = max(0.0, round((cur_now - started).total_seconds(), 1))
    return args


# ---------- 主程式 ----------

def context(*, allow_default_fallback=False):
    """這台的 data、state、選的 profile 與它的資料夾。
    在 git worktree 內開發時，被 .gitignore 忽略的個人 profile（data/profiles/<name>）只存在主 repo；
    若當前 data/ 找不到，查 state/config.json 登記的絕對路徑主 repo。
    若仍找不到，僅限明確允許的唯讀統計指令（allow_default_fallback=True）附警告退回 default；
    其餘指令維持 profiles.resolve 行為直接失敗，不悄悄換成 default。"""
    data, state = profiles.DATA, profiles.STATE
    chosen_name = profiles.chosen(state)
    if chosen_name and profiles.folder(data, state, chosen_name) is None:
        cfg_file = Path(state) / "config.json"
        if cfg_file.is_file():
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
                raw_repo = cfg.get("repo") if isinstance(cfg, dict) else None
                if isinstance(raw_repo, str) and raw_repo.strip():
                    cfg_repo = Path(raw_repo.strip())
                    if cfg_repo.is_absolute():
                        cand = cfg_repo / "data" / "profiles" / chosen_name
                        if (cand / "AGENTS.md").is_file():
                            return data, state, chosen_name, cand
            except (OSError, ValueError, TypeError):
                pass
        if allow_default_fallback:
            print(
                f"警告：找不到已選 profile「{chosen_name}」，唯讀統計暫以 default 執行",
                file=sys.stderr,
            )
            return data, state, profiles.DEFAULT, profiles.folder(data, state, profiles.DEFAULT)
    name, _ = profiles.resolve(data, state)
    return data, state, name, profiles.folder(data, state, name)


def main(argv=None):
    ap = argparse.ArgumentParser(description="子任務分派：政策、委派紀錄、試行比較、本週 Claude 用量")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("show")
    p.add_argument("--agent", choices=list(AGENT_DRIVER), default="claude")
    p.add_argument("--json", action="store_true")
    p.add_argument("--burn", action="append", default=[], metavar="實例",
                   help="使用者明說要燒的實例（可重複）：當成快到期，第二意見照 second_opinion_burn 改判")
    p = sub.add_parser("brief", help="單步選路：只印這個任務類型該用的主路由、最多 1 個備援與 log 樣板（<= 1,500 bytes）")
    p.add_argument("--probe", nargs=2, metavar=("實例", "類別"), help="僅探測已登記的模型，須附 --catalog")
    p.add_argument("--catalog", help="T3 orchestrator_capabilities 的 JSON 檔")
    p.add_argument("--task", required=True, help="任務類型（共用層 tasks 的 key）")
    p.add_argument("--agent", choices=list(AGENT_DRIVER), default="claude")
    p.add_argument("--author-class", help="被審物的作者類別或家族名（claude、gemini、codex／gpt）：加印對應的跨家審查選項（審查者一律跟作者不同家）")
    p.add_argument("--work", default=None, help="工作包 ID：降檔閘同一個工作包沿用同一臂；--track 時寫進 pending、log 自動帶入")
    p.add_argument("--pr", help="被審 PR 編號，同專案同 PR 共用審查輪次")
    p.add_argument("--branch", help="被審分支，未指定時取本專案目前工作分支")
    p.add_argument("--project", help="專案名稱，預設取目前 repo；從其他專案分派時可指定")
    p.add_argument("--burn", action="append", default=[], metavar="實例",
                   help="使用者明說要燒的實例（可重複），同 show --burn")
    p.add_argument("--track", action="store_true",
                   help="把這次選路寫到 ~/.omnikit/dispatch/pending/<brief_id>.json，之後用 log --from-brief 帶入欄位並自動算耗時；沒加就不寫任何檔")
    p.add_argument("--desc", default="",
                   help="任務說明（一句話即可）：含「重構／重寫／refactor／rewrite」時加印 fix commit 檢核表提示")
    p.add_argument("--force-review", default=None, metavar="理由",
                   help="跨家審查超過 3 輪硬斷路器後，僅在使用者明確特批加審時傳入授權理由放行")
    p.add_argument("--override-floor", action="store_true",
                   help="高風險職務未達能力下限時，經使用者明確拍板覆寫放行")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("roster", help="比對 T3 目錄、個人登記、探測與路由")
    p.add_argument("--catalog", required=True, help="T3 orchestrator_capabilities 的 JSON 檔")
    p.add_argument("--check", action="store_true", help="登記失效或目錄不完整時回傳 1")
    sub.add_parser("check")
    p = p_log = sub.add_parser("log")
    # --task、--class、--thinking 沒有 --from-brief 時必填；改在載入 pending 之後檢查（見下面 log 分支）
    p.add_argument("--task")
    p.add_argument("--class", dest="cls")
    p.add_argument("--thinking")
    p.add_argument("--from-brief", metavar="brief_id",
                   help="brief --track 印的 brief_id：沒顯式給的 --task、--class、--thinking、--channel、--instance、"
                        "--project、--work 由 pending 檔帶入，"
                        "沒給 --duration-sec 就用時間差算；寫入成功後刪掉 pending 檔（--dry-run 不刪）")
    p.add_argument("--verdict", required=True)
    p.add_argument("--first-pass", choices=["yes", "no"])
    p.add_argument("--retries", type=int, default=0)
    p.add_argument("--retries-infra", type=int, default=None, help="基礎設施重跑次數")
    p.add_argument("--retries-quality", type=int, default=None, help="模型品質重跑次數")
    p.add_argument("--escalations", type=int, default=0)
    p.add_argument("--final-class")
    p.add_argument("--origin", choices=ORIGINS, default=None, help="紀錄來源：field（預設）| eval | probe")
    p.add_argument("--role", choices=ROLES, default=None, help="角色：author | reviewer | prework | judge")
    p.add_argument("--infra", choices=INFRA_ISSUES, default=None, help="基礎設施問題分類")
    p.add_argument("--scope", choices=SCOPES, default=None, help="執行範圍：complete | capped_by_caller | truncated_by_model")
    p.add_argument("--scope-capped", action="store_true", help="快捷旗標：等同 --scope capped_by_caller（如 12 組上限封頂）")
    p.add_argument("--unverified", action="store_true", help="交付完成但尚未完成實質驗收（model_ok=None）")
    p.add_argument("--subject-pass", choices=["yes", "no", "na"], default=None, help="被審物是否通過（僅 reviewer/judge 有效）")
    p.add_argument("--model-ok", choices=["yes", "no", "na"], default=None, help="模型本身表現是否合格（no 必填 --defect）")
    p.add_argument("--defect", choices=DEFECT_KINDS, default=None, help="模型缺陷分類")
    p.add_argument("--duration-sec", type=float, default=None, help="本次委派耗時（秒）")
    p.add_argument("--work", default=None, help="同一工作包／對照實驗叢集 ID")
    p.add_argument("--pr", help="直接記帳的被審 PR 編號")
    p.add_argument("--branch", help="直接記帳的被審分支")
    p.add_argument("--effort-trial", default=None, help="降檔閘名稱（共用層 trials 裡 kind: effort 的）：brief 印了哪一臂就帶這個")
    p.add_argument("--review-findings", type=int, default=None, help="跨家審查確認的 P0／P1 數（降檔閘的真缺陷指標，選填）")
    p.add_argument("--trial", default=None,
                   help="試行名稱（brief 的 log 樣板印了才帶，例如 gpt-shadow）：stats 的試行判定只算帶這個標記的紀錄")
    p.add_argument("--eval-ref-json", default=None, help="關聯盲評／評測 JSON 物件字串")
    p.add_argument("--channel", choices=CHANNELS, default=None, help="沒給就是 native（有 --from-brief 時用 pending 檔的）")
    p.add_argument("--instance")
    p.add_argument("--level")
    p.add_argument("--project")
    p.add_argument("--control", action="store_true")
    p.add_argument("--error", help="錯誤種類（rate_limit、quota_exhausted、auth_expired、validation_required、tos_banned、hard_forbidden、model_forbidden、timeout_15min、other）")
    p.add_argument("--error-text", help="錯誤原文：自動分類並遮罩疑似 token")
    p.add_argument("--resets-at", help="額度重置時間（ISO8601 或 unix timestamp），寫進 pool-state.json")
    p.add_argument("--error-url", help="本人驗證或申訴連結（https://），寫進 pool-state.json")
    p.add_argument("--note")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("stats")
    p.add_argument("--mode", choices=STATS_MODES, default="both", help="顯示視圖：both（預設）| raw | clean")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("backfill-audit", help="唯讀對帳 log.jsonl 投影結果與原檔 SHA-256 零寫改驗證")
    p.add_argument("--limit", type=int, default=30, help="列出模型缺陷清單筆數上限（預設 30）")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("usage")
    p.add_argument("--all", action="store_true", help="列出全部 Claude 設定目錄與 Antigravity 帳號的額度視圖")
    p.add_argument("--refresh-agy", action="store_true", help="舊參數，與 --all 相同，唯讀額度快照")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("statusline")
    p.add_argument("--dir", help="這個 Claude Code 的設定目錄（沒給就看 CLAUDE_CONFIG_DIR 或 ~/.claude）")
    p.add_argument("--then", help="原本的狀態列指令：收到的 JSON 照樣轉給它，印它的輸出")
    p = sub.add_parser("agy", help="用 agy 無頭派給 Antigravity 的模型（visibility: headless 的管道；T3 看不到過程）")
    p.add_argument("--class", dest="cls", required=True)
    p.add_argument("--thinking", required=True)
    p.add_argument("--brief")
    p.add_argument("--brief-file")
    p.add_argument("--cwd", help="agy 的工作資料夾（預設目前資料夾）")
    p.add_argument("--timeout", type=int, default=1800, help="秒")
    p.add_argument("--result-file", help="任務說明沒指定交付位置時寫在這裡，完成標記是它加 .done（預設在暫存資料夾）")
    p.add_argument("--log-file")
    p.add_argument("--custom-agent", dest="custom_agent", default=None, help="已禁用：Antigravity 自訂 --agent（官方曾加價扣額、11-30 撤回，防濫用機制未定），傳入即拒絕執行")
    p_iv3 = sub.add_parser("import-v3", help="將現行 v3 路由與各級審查清單原樣轉存為 compiled-plan.json（薄轉呼叫 routing_compiler）")
    p_iv3.add_argument("--json", action="store_true")
    p_pl = sub.add_parser("plan", help="產出分工變更提案至 pending-plan.json（薄轉呼叫 routing_compiler）")
    p_pl.add_argument("--json", action="store_true")
    p_ap = sub.add_parser("apply", help="簽核套用 pending-plan.json 並備份舊版（薄轉呼叫 routing_compiler）")
    p_ap.add_argument("--force", action="store_true")
    p_ap.add_argument("--json", action="store_true")
    p_rb = sub.add_parser("rollback", help="從 plan-history 還原已簽核分工計畫（薄轉呼叫 routing_compiler）")
    p_rb.add_argument("--version", help="指定 plan-history 內的備份檔名")
    p_rb.add_argument("--json", action="store_true")
    p_df = sub.add_parser("diff", help="每週差異提醒（薄轉呼叫 routing_compiler digest）")
    p_df.add_argument("--days", type=int, default=7)
    p_df.add_argument("--json", action="store_true")
    p_rec = sub.add_parser("recommend", help="按需抓榜單並針對新模型產出路由修改建議 diff（點頭才套用，薄轉呼叫 routing_compiler）")
    p_rec.add_argument("--fetch", action="store_true", help="按需連線抓取最新榜單寫入本機私有快取 benchmarks.json")
    p_rec.add_argument("--no-fetch", action="store_true", help="只用本機既有快取與先驗表，不連網")
    p_rec.add_argument("--benchmarks-file", help="指定離線外部基準 JSON 檔匯入")
    p_rec.add_argument("--agy-cli", action="store_true", help="一併按需執行 agy models 檢查純 CLI Antigravity 模型")
    p_rec.add_argument("--dry-run", action="store_true", help="僅預覽建議與 diff，不寫入 pending-plan.json")
    p_rec.add_argument("--json", action="store_true")
    p_rf = sub.add_parser("refresh-benchmarks", help="按需更新本機私有基準快取 benchmarks.json（每週自動排程預設關閉）")
    p_rf.add_argument("--scheduled", action="store_true", help="排程自動觸發模式（預設關閉，未顯式啟用 weekly_benchmark_refresh 即跳過）")
    p_rf.add_argument("--benchmarks-file", help="指定離線外部基準 JSON 檔匯入")
    p_rf.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd in ("import-v3", "plan", "apply", "rollback", "diff", "recommend", "refresh-benchmarks"):
        import routing_compiler
        rc_argv = ["digest" if args.cmd == "diff" else args.cmd]
        if getattr(args, "version", None):
            rc_argv += ["--version", args.version]
        if args.cmd == "diff":
            rc_argv += ["--days", str(args.days)]
        if getattr(args, "force", False):
            rc_argv.append("--force")
        if getattr(args, "fetch", False):
            rc_argv.append("--fetch")
        if getattr(args, "no_fetch", False):
            rc_argv.append("--no-fetch")
        if getattr(args, "benchmarks_file", None):
            rc_argv += ["--benchmarks-file", args.benchmarks_file]
        if getattr(args, "agy_cli", False):
            rc_argv.append("--agy-cli")
        if getattr(args, "dry_run", False):
            rc_argv.append("--dry-run")
        if getattr(args, "scheduled", False):
            rc_argv.append("--scheduled")
        if getattr(args, "json", False):
            rc_argv.append("--json")
        return routing_compiler.main(rc_argv)
    if args.cmd == "statusline":  # 狀態列：任何錯誤都安靜，不能干擾畫面
        raw = sys.stdin.buffer.read()
        snap = None
        try:
            snap = capture(profiles.STATE, json.loads(raw.decode("utf-8") or "{}"), target_dir=args.dir)
        except Exception:  # noqa: BLE001, S110  狀態列任何錯誤都安靜結束
            pass
        if args.then:
            try:
                # Claude Code 在 Windows 上用 Git Bash 跑狀態列指令；優先找 Git Bash，避開未裝發行版的 System32\bash.exe（WSL stub）
                git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
                bash = (str(git_bash) if git_bash.is_file() else shutil.which("bash")) if os.name == "nt" else None
                r = subprocess.run([bash, "-c", args.then] if bash else args.then, shell=not bash, input=raw, capture_output=True, timeout=15, check=False)
                sys.stdout.buffer.write(r.stdout)
            except Exception:  # noqa: BLE001, S110  狀態列任何錯誤都安靜結束
                pass
        elif snap and "seven_day" in snap:
            print(f"Claude 本週 {float(snap['seven_day'].get('used_percentage', 0)):.0f}%")
        return 0
    data, state, name, folder = context(allow_default_fallback=args.cmd in ("stats", "backfill-audit"))
    pol = policy(data)
    eff_pol = effective_policy(pol, state)
    personal_parse_errs = []
    try:
        raw_personal = personal(folder)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        raw_personal = None
        personal_parse_errs.append(f"{Path(folder) / 'dispatch.md'}：解析失敗（{exc}）")
    if args.cmd == "check":
        import accounts
        is_live_mode = (
            (isinstance(raw_personal, dict) and raw_personal.get("instances_source") == "t3_live")
            or (raw_personal is None and not personal_parse_errs)
        )
        t3_chk = accounts.t3_instances() if is_live_mode else {}
        known_drv_map = dict(t3_chk) if isinstance(t3_chk, dict) else {}
        if isinstance(raw_personal, dict) and isinstance(raw_personal.get("instances"), dict):
            for k_id, k_sp in raw_personal["instances"].items():
                if isinstance(k_sp, dict) and k_sp.get("driver"):
                    known_drv_map.setdefault(str(k_id), {"driver": k_sp["driver"]})
        pol_for_chk = {**pol, "model_classes": dict(eff_pol.get("model_classes") or {})}
        errors = list(personal_parse_errs)
        if raw_personal is not None or not personal_parse_errs:
            errors += check(pol_for_chk, raw_personal, t3=known_drv_map)
        ov_only, ov_errs = load_overrides_with_errors(folder, state)
        errors += ov_errs
        if ov_only is not None:
            base_errs = set(check(pol_for_chk))
            errors += [e for e in check(pol_for_chk, ov_only, t3=known_drv_map) if e not in base_errs]
        print("\n".join(errors) if errors else f"分派政策沒有問題（profile：{name}）")
        return 1 if errors else 0
    mine = effective_personal(folder, state=state, data=data, pol=eff_pol, base_mine=raw_personal)
    for w_err in (mine or {}).get("_override_errors") or ():
        print(f"提醒：{w_err}（已 fail-closed 略過壞覆寫檔）", file=sys.stderr)
    if args.cmd == "roster" or (args.cmd == "brief" and (args.probe or args.catalog)):
        import model_roster
        if personal_parse_errs or (mine or {}).get("_override_errors"):
            ap.error("個人設定有誤，請先執行 check")
        return model_roster.run(args, eff_pol, mine or {}, data, state)
    if args.cmd == "brief":
        project = args.project or project_name()
        is_rev_req = bool(args.author_class) or args.task == "verify"
        review_scope = _review_scope(args, project) if is_rev_req else {}
        need_hist = bool(
            is_rev_req
            or active_effort_trials(eff_pol, mine)
            or active_brief_trials(eff_pol, mine)
        )
        reserved_slot = None
        # 沒有 Gemini 自動帳號時，普通派工維持只寫 pending 的契約。
        has_gemini_pool = any(
            isinstance(sp, dict) and sp.get("driver") == "antigravity"
            and is_auto_eligible_scope(sp.get("usage_scope"))
            and any(str(k).startswith("gemini-") for k in (sp.get("classes") or ()))
            for sp in ((mine or {}).get("instances") or {}).values()
        )
        if args.track and (is_rev_req or has_gemini_pool) and write_pending is _ORIG_WRITE_PENDING:
            lock_ctx = _file_breaker_lock(state, create=True)
        elif is_rev_req:
            lock_ctx = _file_breaker_lock(state, create=False)
        else:
            lock_ctx = contextlib.nullcontext()
        with lock_ctx:
            # 在同一把鎖內讀取待結工作與新增預留，避免並行 brief 重複使用餘額。
            live = live_view(eff_pol, mine, data, state, args.agent, args.burn)
            if args.track and is_rev_req:
                with _BREAKER_LOCK:
                    disk_pends = list(list_pending(state))
                    hist_rows = read_log(log_path(state))[0]
                    mem_pends = list(_MEMORY_TRACKED_REVIEWS.get(id(hist_rows), ()))
                    pend_rows = disk_pends + mem_pends
                    breaker = enforce_review_circuit_breaker(
                        eff_pol, hist_rows, pend_rows, task=args.task, author_class=args.author_class,
                        work_id=args.work, project=project, force_reason=args.force_review, **review_scope,
                    )
                    eff_w = (breaker or {}).get("effective_work_id") or (
                        UNSCOPED_REVIEW_WORK_ID if _is_unscoped_work_id(args.work) else str(args.work or "").strip()
                    )
                    reserved_slot = (_norm_project_key(project), eff_w, review_scope.get("pr"), review_scope.get("branch"))
                    _INFLIGHT_REVIEWS[reserved_slot] = _INFLIGHT_REVIEWS.get(reserved_slot, 0) + 1
            else:
                with _BREAKER_LOCK:
                    disk_pends = list(list_pending(state)) if need_hist else []
                    hist_rows = read_log(log_path(state))[0] if need_hist else ()
                    mem_pends = list(_MEMORY_TRACKED_REVIEWS.get(id(hist_rows), ())) if need_hist else []
                    pend_rows = (disk_pends + mem_pends) if need_hist else ()
                    breaker = enforce_review_circuit_breaker(
                        eff_pol, hist_rows, pend_rows, task=args.task, author_class=args.author_class,
                        work_id=args.work, project=project, force_reason=args.force_review, **review_scope,
                    )
            try:
                effort = None
                if active_effort_trials(eff_pol, mine):  # 降檔閘沒啟用就不讀紀錄，brief 行為跟原本一樣
                    effort = effort_assignments(eff_pol, mine, hist_rows, pend_rows, args.work, project=project)
                bblocks = None
                if active_brief_trials(eff_pol, mine):
                    bblocks = brief_block_assignments(eff_pol, mine, hist_rows, pend_rows, args.work, project=project)
                audit_options = []
                b = brief_pick(eff_pol, mine, live["table"], live["burn"], args.task, args.author_class,
                               manual=live.get("manual"), effort=effort, brief_blocks=bblocks,
                               override_floor=args.override_floor, data=data, state=state, audit_options=audit_options)
                if "unregistered_profiles" in live:
                    b["unregistered_profiles"] = live["unregistered_profiles"]
                target_pdir = _resolve_brief_project_dir(state, project) if is_rev_req else None
                tamper_alert = test_tampering_alert_for(target_pdir) if (is_rev_req and target_pdir is not None) else None
                b.update({"profile": name, "agent": args.agent, "brief_id": None, "pending_file": None,
                          "refactor_checklist": refactor_checklist(args.desc), "work_id": args.work, "project": project,
                          "review_breaker": breaker, "review_scope": review_scope, "test_tampering_alert": tamper_alert})
                picked = (b.get("review") if args.author_class else b.get("primary")) or {}
                no_policy = picked.get("policy_missing")
                floor = None if args.author_class else b.get("floor_blocked")
                b["account_audit"] = [] if no_policy else account_audit(live, audit_options, picked, floor)
                unreg = b.get("unregistered_profiles", {})
                prof_notice = "" if no_policy else profile_notice(unreg)
                prof_short = "" if no_policy else _profile_notice_short(unreg)
                if args.track:
                    try:
                        b["brief_id"], path = write_pending(state, b)
                    except SystemExit as exc:
                        if picked.get("class") or no_policy or (not b["account_audit"] and not prof_notice):
                            raise
                        raise SystemExit(audit_message(str(exc), b["account_audit"], prof_notice, prof_short)) from None
                    b["pending_file"] = str(path)
                    if is_rev_req and path is not None and not Path(path).is_file():
                        with _BREAKER_LOCK:
                            bucket = _MEMORY_TRACKED_REVIEWS.setdefault(id(hist_rows), [])
                            bucket.append({
                                "brief_id": b["brief_id"],
                                "role": "reviewer",
                                "target": "review",
                                "task": args.task,
                                "project": project,
                                **review_scope,
                                "work_id": (breaker or {}).get("effective_work_id") or args.work,
                            })
                            if len(_MEMORY_TRACKED_REVIEWS) > 32:
                                _MEMORY_TRACKED_REVIEWS.pop(next(iter(_MEMORY_TRACKED_REVIEWS)), None)
            finally:
                if reserved_slot is not None:
                    with _BREAKER_LOCK:
                        rem = _INFLIGHT_REVIEWS.get(reserved_slot, 0) - 1
                        if rem <= 0:
                            _INFLIGHT_REVIEWS.pop(reserved_slot, None)
                        else:
                            _INFLIGHT_REVIEWS[reserved_slot] = rem
        text = brief_text(b, runner=_runner())
        if not picked.get("class") and not no_policy and (b["account_audit"] or prof_notice):
            text = audit_message(text, b["account_audit"], prof_notice, prof_short)
        b["text_bytes"] = len(text.encode("utf-8"))
        print(json.dumps(b, ensure_ascii=False, indent=2) if args.json else text)
        return 0
    if args.cmd == "show":
        import account_pool
        live = live_view(eff_pol, mine, data, state, args.agent, args.burn)
        rows, filtered, hints, th = live["rows"], live["filtered"], live["hints"], live["threshold"]
        c_quotas, c_sel, plan, alerts = live["claude_quotas"], live["claude_selection"], live["failover"], live["alerts"]
        u, per_inst, table, burn = live["usage"], live["usage_by_instance"], live["table"], live["burn"]
        plines = []
        if c_sel.get("chosen"):
            plines.append(f"  Claude 實例推薦（工作包邊界挑，同一條不中途換）：{c_sel['chosen']}（{c_sel['reason']}）")
        x_sel = live.get("codex_selection") or {}
        if x_sel.get("chosen"):
            plines.append(f"  Codex 實例推薦（同上，weekly-first）：{x_sel['chosen']}（{x_sel['reason']}）")
        plines.append("")
        plines += account_pool.failover_text(plan).splitlines()
        if alerts:
            plines.append("\n帳號警示：")
            plines += [f"  [{a['severity']}] {a['message']}" for a in alerts]
        print(json.dumps({"usage": u, "usage_by_instance": per_inst, "second_opinion_burn": burn,
                          "claude_quotas": c_quotas, "claude_selection": c_sel,
                          "codex_quotas": live.get("codex_quotas"), "codex_selection": x_sel,
                          "levels": table, "channels": pol.get("channels"), "accounts": rows,
                          "filtered_models": filtered, "model_hints": hints,
                          "unregistered_profiles": live.get("unregistered_profiles"), "failover": plan,
                          "alerts": alerts, "visibility": visibility(pol, mine),
                          "thinking_preference": (mine or {}).get("thinking_preference"),
                          "on_exhausted": (mine or {}).get("on_exhausted")}, ensure_ascii=False, indent=2)
              if args.json else show_text(table, name, mine is not None, quota_summary_text(c_quotas, th, u), pol, mine,
                                          account_lines(rows, filtered, hints), plines, burn))
        return 0
    if args.cmd == "log":
        log_lock = contextlib.nullcontext() if args.dry_run else _file_breaker_lock(state)
        with log_lock:
            pending_file = None
            if args.from_brief:
                pending, pending_file = read_pending(state, args.from_brief)
                apply_pending(args, pending, pol=pol, mine=mine)
            elif args.task == "verify" or args.role in ("reviewer", "judge"):
                args.review_scope = _review_scope(args, args.project or project_name())
            missing = [flag for flag, key in (("--task", "task"), ("--class", "cls"), ("--thinking", "thinking"))
                       if not getattr(args, key, None)]
            if missing:  # 這三個原本是 argparse 的 required；有 --from-brief 時可以由 pending 補，所以改在這裡檢查
                p_log.error(f"缺少必填參數：{'、'.join(missing)}"
                            + ("（pending 檔也沒有這些欄位）" if args.from_brief else "（或用 --from-brief <brief_id> 由 brief --track 的紀錄帶入）"))
            rec = make_record(pol, args, rules_version(data), name, project_name(), mine=mine)
            if not args.dry_run:
                append(log_path(state), rec)
                if pending_file is not None:
                    pending_file.unlink(missing_ok=True)  # 記完就清掉這筆 brief 的暫存；與 append 處於同一把跨程序鎖內
        pool_msg = None
        if not args.dry_run and rec.get("instance") and rec["instance"] != "native":
            import account_pool
            drv = pol["model_classes"][rec["class"]]["driver"]
            if rec.get("error_kind"):
                c_info = account_pool.classify_error(args.error_text, model=rec["model"]) if args.error_text else {}
                _, pool_msg = account_pool.record_error(
                    state, rec["instance"], rec["error_kind"], driver=drv, model=rec["model"],
                    resets_at=args.resets_at or c_info.get("resets_at"),
                    url=args.error_url or c_info.get("url"),
                    reason=rec.get("note") or c_info.get("summary") or "",
                )
            elif rec.get("verdict") == "pass":
                _, pool_msg = account_pool.record_ok(state, rec["instance"], driver=drv, model=rec["model"])
        print(json.dumps(rec, ensure_ascii=False))
        print("（預覽，沒有寫入）" if args.dry_run else f"已記到 {log_path(state)}")
        if looks_like_noise_project(rec.get("project")):
            print(
                f"提醒：project 名稱「{rec['project']}」看起來像日期、hash 或 skill 子目錄，請確認是否應帶 --project <專案名>",
                file=sys.stderr,
            )
        if pool_msg:
            print(f"帳號池狀態：{pool_msg}")
        return 0
    if args.cmd == "stats":
        rows, bad = read_log(log_path(state))
        anns = read_annotations(state)
        s = stats(pol, rows, annotations=anns)
        s["unreadable_lines"] = bad
        print(json.dumps(s, ensure_ascii=False, indent=2) if args.json else stats_text(s, mode=args.mode) + (f"\n讀不懂的行：{bad}" if bad else ""))
        return 0
    if args.cmd == "backfill-audit":
        anns, ann_bad, ann_inv = read_annotations_detailed(state)
        rep = backfill_audit(
            log_path(state), annotations=anns, pol=pol, limit=args.limit,
            ann_bad_lines=ann_bad, ann_invalid_fields=ann_inv,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json else backfill_audit_text(rep))
        return 0
    if args.cmd == "agy":
        out = run_agy(pol, args, mine)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 1
    if args.cmd == "usage":
        if args.all or args.refresh_agy:
            import account_pool
            import accounts
            rows = accounts.registry(accounts.t3_instances(), mine, accounts.load_terms(data), pol=eff_pol)
            view = account_pool.quota_view_data(state, eff_pol, mine, rows)
            print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else account_pool.usage_view_text(view))
            return 0
        u = weekly_usage(state, pol["usage_signal"]["claude_weekly_threshold_pct"])
        print(json.dumps(u, ensure_ascii=False) if args.json else usage_text(u))
        return 0
    ap.print_help()
    return 2


# ---------- 自我測試 ----------

def selftest():
    failures = []

    def ok(label, cond):
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            failures.append(label)

    def fails(fn):
        try:
            fn()
        except SystemExit:
            return True
        return False

    pol = policy(profiles.DATA)
    sample = personal(SAMPLE_PROFILE)
    ok("repo 裡的共用層與假的樣本個人層（testdata/profile-sample）通過檢查", check(pol, sample) == [])
    with tempfile.TemporaryDirectory() as tmp:
        dup = Path(tmp) / "d.md"
        dup.write_text("```yaml\na:\n  note: 1\n  note: 2\n```\n", encoding="utf-8")
        try:
            block(dup)
            caught = False
        except ValueError as e:
            caught = "note" in str(e)
    ok("政策 yaml 同一層重複的鍵會報錯，不會悄悄只留後面那個", caught)
    t3 = (pol.get("channels") or {}).get("t3_cli") or {}
    ok("共用層有 t3_cli 管道：寫明在 PowerShell 呼叫 t3 thread start、--provider 用實例 key、沒有 settle 子指令",
       "t3 thread start" in t3.get("how", "") and "PowerShell" in t3.get("how", "") and "--provider" in t3.get("how", "")
       and "settle" in t3.get("settle", "") and set(pol["channels"]) == set(CHANNELS))
    mcp = (pol.get("channels") or {}).get("t3_thread_launch") or {}
    ok("t3_thread_launch 管道寫明 T3 外怎麼接 MCP、思考程度用 modelSelection.options、settle 後回讀 settled",
       "claude mcp login t3" in mcp.get("how", "") and "modelSelection.options" in mcp.get("thinking", "")
       and "settled" in mcp.get("settle", ""))
    shown = show_text(resolved(pol, sample, "claude"), "sample", True, None, pol, sample)
    ok("show 的輸出列出每個管道，包含 t3_cli", all(f"  {c}：" in shown for c in CHANNELS))
    vr = visibility(pol, sample)
    ok("sample 的 visibility 是 visible（profile 設定）：show 依序印 delegate_task、t3_thread_launch、t3_cli 與退路",
       vr["mode"] == "visible" and vr["source"] == "profile"
       and [c["channel"] for c in vr["channels"]] == ["delegate_task", "t3_thread_launch", "t3_cli"]
       and "偏好 visible（profile 的 dispatch.md）" in shown and "1. delegate_task：" in shown and "退路：" in shown)
    vh = visibility(pol, {"instances": {}, "visibility": "headless"})
    hs = show_text(resolved(pol, sample, "claude"), "x", True, None, pol, {"visibility": "headless"})
    ok("visibility: headless 的使用者：管道是 agy_cli，show 印偏好 headless",
       [c["channel"] for c in vh["channels"]] == ["agy_cli"] and "偏好 headless" in hs and "1. agy_cli：" in hs)
    vd = visibility(pol, {"instances": {}})
    ok("沒寫 visibility：用政策的預設，source 是 default", vd["mode"] == pol["visibility"]["default"] and vd["source"] == "default")
    ok("個人層 visibility 寫錯會報錯", any("個人層 visibility" in e for e in check(pol, {"visibility": "both"})))
    bad_vis = json.loads(json.dumps(pol))
    bad_vis["visibility"]["modes"]["visible"]["channels"].insert(0, {"channel": "agy_cli"})
    bad_vis["visibility"]["default"] = "maybe"
    errs_vis = check(bad_vis)
    ok("政策的 visible 放進 agy_cli、預設值寫錯都會報錯",
       any("visible.channels 不能有 agy_cli" in e for e in errs_vis) and any("visibility.default" in e for e in errs_vis))
    drift = json.loads(json.dumps(pol))
    drift["channels"].pop("t3_cli")
    drift["channels"]["t3_typo"] = {"use": "x"}
    ok("政策的管道和 CHANNELS 對不上會報錯（log --channel 才不會收不存在的管道）",
       any("t3_cli" in e and "t3_typo" in e for e in check(drift)))
    ok("每一級、每個選項都寫明思考程度（不靠預設值）",
       all(o.get("thinking") in THINKING for lv in pol["levels"] for o in options(pol, lv)))

    bad = json.loads(json.dumps(pol))
    bad["model_classes"][bad["levels"]["medium"]["route"][0]["class"]]["forbid_thinking"] = ["low"]  # 共用層的禁用機制仍要能擋
    bad["levels"]["medium"]["route"][0]["thinking"] = "low"
    for opt in bad["levels"]["high"]["route"]:
        if opt["class"] in ("gemini-carbon", "antigravity-opus"):
            opt["thinking"] = "xhigh"
            break
    bad["levels"]["higher"]["route"][0].pop("thinking")
    bad["tasks"]["docs"]["level"] = "nope"
    bad["escalation"].append({"from": {"class": "claude-fable", "thinking": "high"}, "to": {"class": "claude-opus", "thinking": "xhigh"}, "why": "測試無 once 循環"})
    errs = check(bad, {"instances": {"x": {"driver": "antigravity", "classes": ["claude-opus", "nope"]}}})
    ok("檢查抓得到：禁用的 low、超過上限、沒寫思考程度、不存在的級別、實例對錯供應商、不存在的類別、升級循環",
       any("禁用" in e for e in errs) and any("最高 high" in e for e in errs) and any("不要靠預設值" in e for e in errs)
       and any("tasks.docs" in e for e in errs) and any("要用 claudeAgent 的實例" in e for e in errs)
       and any("類別不存在：nope" in e for e in errs) and any("循環" in e for e in errs))

    t = resolved(pol, sample, "claude")
    med = t["medium"]["options"]
    # 2026-11-25 定案：讀檔／雜務（docs、readonly）用 Hydrogen xhigh 或 Opus medium；多檔／UI 用 Neon xhigh 或 Opus high；Sonnet 留作試行退路
    ok("sample：中級 docs/readonly 首選 Hydrogen xhigh，多檔／UI 首選 Neon xhigh，選項名稱為 thought_level；Claude 維持政策 effort 不被 max_available 拉到 max",
       med[0]["class"] == "gemini-fast" and med[0]["model"] == "gemini-4-hydrogen"
       and med[0]["thinking"] == "xhigh" and med[0]["instances"] == ["antigravity_main"]
       and med[0]["thinking_name"] == "thought_level" and med[0]["tasks"] == ["docs", "readonly"]
       and med[1]["class"] == "gemini-pro" and med[1]["model"] == "gemini-4-neon"
       and med[1]["thinking"] == "xhigh" and med[1]["thinking_name"] == "thought_level"
       and any(o["class"] == "claude-opus" and o["thinking"] == "medium" and o["tasks"] == ["docs", "readonly"] for o in med)
       and any(o["class"] == "claude-opus" and o["thinking"] == "high" and o["tasks"] == ["ui-small", "code-small"] for o in med)
       and [o for o in med if model_family(pol, o["class"]) != "codex"][-1]["class"] == "claude-sonnet"
       and all(o["skip"] and not o["instances"] for o in med if model_family(pol, o["class"]) == "codex"))
    ov_t = resolved(pol, {**sample, "effort_overrides": {"claude-opus": "medium"}}, "claude")
    ok("個人層 effort_overrides 可覆寫特定類別／級別的思考程度，不合法覆寫會被 check 擋下",
       [o for o in ov_t["verify"]["options"] if o["class"] == "claude-opus"][0]["thinking"] == "medium"  # noqa: RUF015
       and [o for o in ov_t["verify"]["options"] if o["class"] == "claude-opus"][0]["thinking_why"] == "effort_overrides: claude-opus"  # noqa: RUF015
       and any("effort_overrides" in e for e in check(pol, {"effort_overrides": {"gemini-pro": "low"}, "forbid_thinking": {"gemini": ["low"]}})))
    lv_t = resolved(pol, {**sample, "effort_overrides": {"high.claude-opus": "xhigh"}}, "claude")
    ok("effort_overrides 的「級別.模型類別」鍵只覆寫該級別，check 接受合法鍵、擋下不存在的級別與越過上限",
       all(o["thinking"] == "xhigh" for o in lv_t["high"]["options"] if o["class"] == "claude-opus")
       and any(o["class"] == "claude-opus" and o["thinking"] == "medium" for o in lv_t["medium"]["options"])
       and not any("effort_overrides" in e for e in check(pol, {"effort_overrides": {"high.claude-opus": "xhigh"}}))
       and any("effort_overrides" in e for e in check(pol, {"effort_overrides": {"nope.claude-opus": "xhigh"}}))
       and any("effort_overrides" in e for e in check(pol, {"effort_overrides": {"high.gemini-carbon": "xhigh"}})))
    econ = resolved(pol, {**sample, "thinking_preference": "economy"}, "claude")
    ok("thinking_preference: economy 降一般任務一檔（Neon/Hydrogen xhigh→high、Sonnet medium→low），但絕不把 Gemini 降到禁用的 medium／low",
       [o for o in econ["medium"]["options"] if o["class"] == "gemini-pro"][0]["thinking"] == "high"  # noqa: RUF015
       and [o for o in econ["medium"]["options"] if o["class"] == "gemini-fast"][0]["thinking"] == "high"  # noqa: RUF015
       and [o for o in econ["medium"]["options"] if o["class"] == "claude-sonnet"][0]["thinking"] == "low")  # noqa: RUF015
    ok("個人層 thinking_preference、on_exhausted、account_strategy、notify 寫錯會報錯",
       len(check(pol, {"thinking_preference": "ultra", "on_exhausted": "spin", "account_strategy": "rng", "notify": "sms"})) == 4)
    ord_t = resolved(pol, sample, "claude", claude_order=["claudeAgent_2", "claudeAgent_claude_b", "claudeAgent"])
    ok("claude_order 依額度策略排實例順序，native 仍排第一",
       [o for o in ord_t["high"]["options"] if o["class"] == "claude-opus"][0]["instances"]  # noqa: RUF015
       == ["native", "claudeAgent_2", "claudeAgent_claude_b", "claudeAgent"])
    tj = resolved(pol, sample, "claude", lambda i, m: (i != "claudeAgent_2", "測試：停用"),
                  lambda m: "測試：過濾" if m == "gemini-4-hydrogen" else "")
    son = [o for o in tj["medium"]["options"] if o["class"] == "claude-sonnet"][0]  # noqa: RUF015
    fl = [o for o in tj["medium"]["options"] if o["class"] == "gemini-fast"][0]  # noqa: RUF015
    ok("judge 不能派的實例移到 blocked 附原因；被過濾的模型整個選項跳過",
       "claudeAgent_2" not in son["instances"] and son["blocked"] == [{"instance": "claudeAgent_2", "why": "測試：停用"}]
       and fl["skip"] and fl["filtered"] == "測試：過濾"
       and "已過濾，跳過（測試：過濾）" in show_text(tj, "sample", True) and "不派 claudeAgent_2：測試：停用" in show_text(tj, "sample", True))
    ok("Claude 類別在 Claude 底下原生子代理排第一",
       [o for o in t["high"]["options"] if o["class"] == "claude-fable"][0]["instances"][0] == "native"  # noqa: RUF015
       and [o for o in t["high"]["options"] if o["class"] == "claude-opus"][0]["instances"][0] == "native")  # noqa: RUF015
    high_routes = [o["class"] for o in t["high"]["options"] if o["kind"] == "route"]
    ok("sample：high 含 synthesis／major-change 且首選 Fable 5.2 high 與 Carbon high；verify／higher 維持 Opus xhigh；雙向對等跨家審查齊備",
       "synthesis" in t["high"]["tasks"] and "major-change" in t["high"]["tasks"]
       and high_routes[:2] == ["claude-fable", "gemini-carbon"]
       and all(t[lv]["options"][0]["kind"] == "prework" and t[lv]["options"][0]["class"] == "gemini-pro" for lv in ("high", "higher"))
       and all(
           any(o["kind"] == "second_opinion" and o["class"] == "gemini-carbon" and o["thinking"] == "high" for o in t[lv]["options"])
           and any(o["kind"] == "second_opinion" and o["class"] == "claude-fable" and o["thinking"] == "high" for o in t[lv]["options"])
           for lv in ("high", "higher", "verify", "architecture")
       )
       and [o for o in t["higher"]["options"] if o["kind"] == "route"][0]["class"] == "claude-opus"  # noqa: RUF015
       and [o for o in t["higher"]["options"] if o["kind"] == "route"][0]["thinking"] == "xhigh"  # noqa: RUF015
       and t["verify"]["options"][0]["class"] == "claude-opus" and t["verify"]["options"][0]["thinking"] == "xhigh"
       and t["architecture"]["options"][0]["class"] == "claude-fable" and t["architecture"]["options"][0]["thinking"] == "high")
    bare = resolved(pol, None, "claude")
    ok("沒有個人層（同事只有 Claude）：Gemini 與 Antigravity 選項、以及所有跨家第二意見全部跳過（不自己審自己），Claude 原生主路由可用",
       all(o["skip"] for lv in bare.values() for o in lv["options"] if not o["class"].startswith("claude-"))
       and all(o["skip"] for lv in bare.values() for o in lv["options"] if o["kind"] == "second_opinion")
       and any(o["class"] == "claude-sonnet" and o["thinking"] == "medium" and not o["skip"] for o in bare["medium"]["options"])
       and "有 Fable 才升 Fable 5.2 high" in show_text(t, "sample", True))

    def pick(table, lv, cls, kind="route", nth=0):
        return [o for o in table[lv]["options"] if o["class"] == cls and o["kind"] == kind][nth]
    bare_show = show_text(bare, "default", False)
    ok("Fable 是選配：沒宣告的同事 high 與 architecture 的 Fable 跳過並提示 opt_in_classes，改走 Opus（high 用 Opus high、architecture 用 Opus xhigh 備援）",
       pick(bare, "high", "claude-fable")["skip"] and pick(bare, "high", "claude-fable")["opt_in_missing"]
       and pick(bare, "high", "claude-opus")["instances"] == ["native"] and pick(bare, "high", "claude-opus")["thinking"] == "high"
       and pick(bare, "architecture", "claude-fable")["skip"]
       and pick(bare, "architecture", "claude-opus")["instances"] == ["native"]
       and pick(bare, "architecture", "claude-opus")["thinking"] == "xhigh"
       and all(any(not o["skip"] and o["kind"] == "route" for o in lv["options"]) for lv in bare.values())
       and "選配，沒宣告，跳過" in bare_show and "opt_in_classes: [claude-fable]" in bare_show)
    ok("sample 的實例宣告了 claude-fable：Fable 照用，標 fallback_for 的 Opus 備援自動跳過",
       pick(t, "architecture", "claude-fable")["instances"][0] == "native"
       and pick(t, "architecture", "claude-opus")["superseded"] == "claude-fable"
       and pick(t, "architecture", "claude-opus")["skip"]
       and "已有 claude-fable，不用這個備援" in show_text(t, "sample", True))
    opt = resolved(pol, {"opt_in_classes": ["claude-fable"]}, "claude")
    ok("只寫 opt_in_classes: [claude-fable]（沒有任何 T3 實例）也能啟用 Fable 的原生子代理",
       pick(opt, "high", "claude-fable")["instances"] == ["native"] and pick(opt, "architecture", "claude-opus")["skip"])
    gem = {"instances": {"ag": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro"]}}}
    gt = resolved(pol, gem, "claude")
    ok("有 Gemini 沒 Fable：審 Gemini 產出的第二意見由 Opus xhigh 備援接手，Fable 那行跳過",
       pick(gt, "verify", "claude-fable", "second_opinion")["skip"]
       and pick(gt, "verify", "claude-opus", "second_opinion")["instances"] == ["native"]
       and pick(gt, "verify", "claude-opus", "second_opinion")["thinking"] == "xhigh"
       and pick(gt, "verify", "gemini-carbon", "second_opinion")["instances"] == ["ag"])
    gone = resolved(pol, sample, "claude", None, lambda m: "測試：淘汰" if m == pol["model_classes"]["claude-fable"]["model"] else "")
    ok("宣告了 Fable 但它被淘汰過濾：Opus 備援不跳過，architecture 仍派得出去",
       pick(gone, "architecture", "claude-fable")["skip"]
       and not pick(gone, "architecture", "claude-opus")["skip"] and pick(gone, "architecture", "claude-opus")["superseded"] is None)
    gem_only = {"instances": {"ag": {"driver": "antigravity", "classes": ["gemini-carbon"]},
                              "cl": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]}}}
    blk = resolved(pol, gem_only, "antigravity", lambda i, m: (not (i == "cl" and m == pol["model_classes"]["claude-fable"]["model"]), "測試：擋 Fable"))
    ok("Fable 的實例都被 judge 擋下：Opus 備援接手（不因為登記過 Fable 就整個跳過）",
       pick(blk, "architecture", "claude-opus")["superseded"] is None and pick(blk, "architecture", "claude-opus")["instances"] == ["cl"])
    manual = {"instances": {"ag": {"driver": "antigravity", "usage_scope": "manual_only", "classes": ["gemini-carbon"]},
                            "ag2": {"driver": "antigravity"}}}
    ok("只給手動或沒寫 classes 的實例不算第二家：Claude 的第二意見照樣跳過，不會只剩派不出去的那行",
       all(o["skip"] and o["single_vendor_skip"] for o in resolved(pol, manual, "claude")["verify"]["options"]
           if o["kind"] == "second_opinion" and o["class"].startswith("claude")))
    bad_fb = json.loads(json.dumps(pol))
    bad_fb["levels"]["architecture"]["route"][1]["fallback_for"] = "nope"
    bad_fb["model_classes"]["claude-fable"]["opt_in"] = "yes"
    errs_fb = check(bad_fb, {"opt_in_classes": ["claude-opus", "ghost"]})
    ok("檢查抓得到：fallback_for 指到不存在的類別、opt_in 不是布林、opt_in_classes 寫了非選配或不存在的類別",
       any("fallback_for" in e for e in errs_fb) and any("opt_in 要是" in e for e in errs_fb)
       and any("不是選配類別" in e for e in errs_fb) and any("類別不存在：ghost" in e for e in errs_fb))

    ok("agy：類別加思考程度寫進模型代號（Neon xhigh、Hydrogen xhigh、Carbon high、Antigravity 的 Opus high）",
       agy_model(pol, "gemini-pro", "xhigh") == "gemini-4-neon-xhigh"
       and agy_model(pol, "gemini-fast", "xhigh") == "gemini-4-hydrogen-xhigh"
       and agy_model(pol, "gemini-carbon", "high") == "gemini-4-carbon-high"
       and agy_model(pol, "antigravity-opus", "high") == "claude-opus-5-6-high"
       and pol["model_classes"]["claude-opus"]["model"] == "claude-opus-5-6")
    legacy_ag = {"model_classes": {"antigravity-opus": {"driver": "antigravity", "model": "claude-opus-5-5"}}}
    ok("agy：舊政策仍可解析原本的 Opus 代號",
       agy_model(legacy_ag, "antigravity-opus", "high") == "claude-opus-5-5-high")
    ok("agy：不合政策的不派（Claude Code 的類別、禁用的 low、超過 Carbon 上限 xhigh、沒寫思考程度）",
       fails(lambda: agy_model(pol, "claude-opus", "high")) and fails(lambda: agy_model(pol, "gemini-pro", "low", sample))
       and fails(lambda: agy_model(pol, "gemini-carbon", "xhigh")) and fails(lambda: agy_model(pol, "gemini-pro", None)))
    # 2026-11-29：共用層不再禁用 Gemini 的 low、medium，由個人層 forbid_thinking 自選
    no_forbid = {k: v for k, v in sample.items() if k != "forbid_thinking"}
    ok("個人層 forbid_thinking：沒宣告的人選 Gemini medium 不被擋（check、agy、effort_overrides），有宣告的被擋",
       agy_model(pol, "gemini-pro", "medium", no_forbid) == "gemini-4-neon-medium"
       and agy_model(pol, "gemini-pro", "medium") == "gemini-4-neon-medium"
       and not check(pol, {"effort_overrides": {"gemini-fast": "medium"}})
       and fails(lambda: agy_model(pol, "gemini-pro", "medium", sample))
       and any("禁用 medium" in e for e in check(pol, {**sample, "effort_overrides": {"gemini-fast": "medium"}}))
       and forbidden_thinking(pol, "gemini-carbon", sample) == {"low", "medium"}
       and forbidden_thinking(pol, "claude-opus", sample) == set())
    ok("個人層 forbid_thinking 寫錯會被 check 擋下（不是對照表、鍵不是類別或家族鍵 gemini、codex、值不是檔位）",
       any("forbid_thinking" in e for e in check(pol, {"forbid_thinking": ["low"]}))
       and any("forbid_thinking 的鍵" in e for e in check(pol, {"forbid_thinking": {"nope": ["low"]}}))
       and any("forbid_thinking.gemini" in e for e in check(pol, {"forbid_thinking": {"gemini": ["huge"]}}))
       and not check(pol, {"forbid_thinking": {"codex": ["low"], "gemini": ["ultra"]}})
       and forbidden_thinking(pol, "codex-astra", {"forbid_thinking": {"codex": ["low"]}}) == {"low"}
       and forbidden_thinking(pol, "claude-opus", {"forbid_thinking": {"codex": ["low"]}}) == set())
    econ_nf = resolved(pol, {**no_forbid, "thinking_preference": "economy"}, "claude")
    econ_f = resolved(pol, {**sample, "thinking_preference": "economy", "effort_overrides": {"medium.gemini-carbon": "medium"}}, "claude")
    ok("show／brief 的檔位照個人層禁用：被禁用的檔位往上改到沒禁用的，沒宣告的照常",
       next(o for o in econ_nf["medium"]["options"] if o["class"] == "gemini-pro")["thinking"] == "high"
       and all(o["thinking"] not in ("low", "medium") for lv in econ_f.values() for o in lv["options"]
               if o["class"].startswith("gemini-"))
       and effective_thinking(pol, "gemini-pro", "medium", "medium", "route", {"forbid_thinking": {"gemini": ["low", "medium"]}})
       == ("high", "個人層 forbid_thinking 禁用 medium，改用 high")
       and effective_thinking(pol, "gemini-pro", "medium", "medium", "route", {})[0] == "medium")
    cmd = agy_command("agy", "任務", "gemini-4-hydrogen-high", 600, "r.md", "x.log")
    ok("agy：指令帶模型代號、JSON 輸出、逾時、log 與略過權限；任務說明前面加硬性限制與收尾規定；不帶 --mode（accept-edits 會擋掉終端機指令）",
       cmd[:2] == ["agy", "-p"] and cmd[2] == agy_prefix("r.md") + "任務" and cmd[2].startswith(AGY_GUARD)
       and "gemini-4-hydrogen-high" in cmd and "json" in cmd
       and "600s" in cmd and "--dangerously-skip-permissions" in cmd and "--mode" not in cmd and cmd[-1] == "x.log")
    finish = agy_prefix("C:/t/result-1.md")
    ok("agy：收尾規定四件事都在（交付檔路徑、最後寫完成標記 .done、回覆 10 行內、伺服器背景啟動），而且跟政策的 brief 一樣是四條",
       "C:/t/result-1.md" in finish and "C:/t/result-1.md.done" in finish and "最後一個動作" in finish
       and "10 行" in finish and "背景啟動" in finish and "前景" in finish
       and len(pol["antigravity_turns"]["brief"]) == 4 and all(f"{i}. " in finish for i in range(1, 5)))
    with tempfile.TemporaryDirectory() as tmp:
        long_cmd = agy_command("agy", "長說明" * 3000, "m", 1, "r.md", spill_dir=tmp)
        spilled = list((Path(tmp) / "omnikit-agy").glob("brief-*.md"))
        ok("agy：長說明寫成檔案，參數只放指標、硬性限制與收尾規定（長參數曾讓呼叫端靜默結束）",
           len(long_cmd[2]) < AGY_INLINE_MAX + len(agy_prefix("r.md")) and long_cmd[2].startswith(agy_prefix("r.md"))
           and len(spilled) == 1 and spilled[0].read_text(encoding="utf-8") == "長說明" * 3000
           and str(spilled[0]) in long_cmd[2])
        res = agy_result_path(tmp)
        res.parent.mkdir(parents=True, exist_ok=True)
        before = agy_marks(res)
        res.write_text("報告", encoding="utf-8")
        Path(f"{res}.done").write_text(str(res), encoding="utf-8")
        after = agy_marks(res)
        ok("agy：預設交付檔在暫存的 omnikit-agy；跑完回報交付檔與完成標記在不在，沒標記只提醒、不改 ok",
           res.parent == Path(tmp) / "omnikit-agy" and res.name.startswith("result-")
           and not before["done_marker"] and not before["result_exists"] and before["warnings"]
           and after["done_marker"] and after["result_exists"] and "warnings" not in after and "ok" not in after)
    turns = pol.get("antigravity_turns") or {}
    ok("政策的 antigravity_turns：驗收寫明 t3_thread_wait 短逾時、t3_thread_interrupt、settle，t3_cli 沒有中斷子指令；"
       "15 分鐘失敗先看交付檔；三項待驗證",
       all(k in turns.get("verify", "") for k in ("t3_thread_wait", "60 秒", "t3_thread_interrupt", "settle", "t3 thread show"))
       and "完成標記" in turns.get("failed_15min", "") and "重派" in turns.get("failed_15min", "")
       and sum("待驗證" in p for p in turns.get("pending") or []) == 3)
    shown_turns = show_text(resolved(pol, sample, "claude"), "sample", True, None, pol)
    ok("show 的輸出印出派給 Antigravity 的四件事與驗收方式",
       all(b in shown_turns for b in turns.get("brief") or ["?"]) and "t3_thread_interrupt" in shown_turns)
    no_turns = json.loads(json.dumps(pol))
    no_turns.pop("antigravity_turns")
    three = json.loads(json.dumps(pol))
    three["antigravity_turns"]["brief"] = three["antigravity_turns"]["brief"][:3]
    ok("檢查抓得到：少了 antigravity_turns、brief 不是四件事",
       any("antigravity_turns" in e for e in check(no_turns)) and any("四件事" in e for e in check(three)))
    good = agy_result('{"conversation_id":"c1","status":"SUCCESS","response":"完成\\n","duration_seconds":14.2,'
                      '"usage":{"thinking_tokens":358,"total_tokens":23514}}')
    denied = agy_result('{"conversation_id":"c2","status":"SUCCESS","response":"","denied_actions":[{"action":"command",'
                        '"display_name":"Bash"}]}jetski: no output produced')
    ok("agy：成功、有回覆才算 ok；終端機指令被拒或沒回覆不算；讀不到 JSON 照實說",
       good["ok"] and good["thinking_tokens"] == 358 and good["response"] == "完成"
       and not denied["ok"] and any("Bash" in p for p in denied["problems"]) and any("沒有回覆" in p for p in denied["problems"])
       and not agy_result("jetski: crashed")["ok"])

    ns = argparse.Namespace
    base = {
        "task": "docs", "cls": "claude-sonnet", "thinking": "medium", "verdict": "pass",
        "first_pass": None, "retries": 0, "escalations": 0, "final_class": None,
        "channel": "native", "instance": None, "level": None, "project": None,
        "control": False, "note": None,
    }
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    rec = make_record(pol, ns(**base), "2026-11-14-1", "sample", "OmniKit", now)
    need = ["ts", "project", "task", "level", "instance", "model", "thinking", "first_pass", "retries", "escalations", "verdict", "rules_version"]
    ok("紀錄有必填欄位；級別從任務類型推；沒寫 first-pass 時，一次就過才算",
       all(k in rec for k in need) and rec["level"] == "medium" and rec["first_pass"] is True
       and rec["model"] == "claude-sonnet-5-5" and rec["instance"] == "native")
    t3rec = make_record(pol, ns(**{**base, "cls": "gemini-fast", "thinking": "xhigh", "channel": "t3_cli",
                                   "instance": "antigravity_main"}), "v", "sample", "p", now)
    p_log = argparse.ArgumentParser(exit_on_error=False)
    p_log.add_argument("--channel", choices=CHANNELS)
    ok("log 收 t3_cli 管道，實例照寫（antigravity_main）",
       t3rec["channel"] == "t3_cli" and t3rec["instance"] == "antigravity_main"
       and p_log.parse_args(["--channel", "t3_cli"]).channel == "t3_cli")
    esc = make_record(pol, ns(**{**base, "verdict": "pass", "escalations": 1, "final_class": "claude-opus"}), "v", "sample", "p", now)
    ok("Sonnet 驗收不過、改 Opus 重跑：記成一行，class 是一開始派的 Sonnet，first_pass 是 false",
       esc["class"] == "claude-sonnet" and esc["final_class"] == "claude-opus" and esc["first_pass"] is False)
    erec = make_record(pol, ns(**{**base, "verdict": "fail", "error": None,
                                  "error_text": "HTTP 429 weekly quota exhausted Bearer tok-secret-999999"}), "v", "sample", "p", now)
    ok("log --error-text 自動分類錯誤並寫進 error_kind，note 遮罩 token",
       erec["error_kind"] == "quota_exhausted" and "tok-secret" not in (erec["note"] or "") and "[REDACTED]" in (erec["note"] or ""))
    ok("不合政策的不寫：任務類型、類別、思考程度（含超過類別上限）、結論寫錯，或有升級卻沒寫最後的類別",
       fails(lambda: make_record(pol, ns(**{**base, "task": "x"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "cls": "x"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "thinking": "huge"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "cls": "antigravity-opus", "thinking": "xhigh"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "verdict": "ok"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "escalations": 1}), "v", "r", "p")))
    ok("Schema v2：欄位與政策 log.fields 完全一致；源頭防呆擋下無 --defect 的 --model-ok no 與無歸因的 reviewer fail；品質升級不誤扣接手模型",
       tuple(rec.keys()) == LOG_FIELDS and rec["schema_version"] == 2 and rec["model_ok"] is True
       and esc["judged_model"] == "claude-sonnet-5-5" and esc["model_ok"] is False
       and erec["infra_issue"] == "quota" and erec["model_ok"] is None
       and fails(lambda: make_record(pol, ns(**{**base, "model_ok": "no"}), "v", "r", "p"))
       and fails(lambda: make_record(pol, ns(**{**base, "task": "verify", "cls": "claude-opus", "thinking": "xhigh", "verdict": "fail"}), "v", "r", "p"))
       and make_record(pol, ns(**{**base, "task": "verify", "cls": "claude-opus", "thinking": "xhigh", "verdict": "pass", "subject_pass": "no"}), "v", "r", "p")["model_ok"] is True)
    ci_9 = wilson_ci(9, 9)
    compound_v1 = project_record({
        "ts": "2026-11-15T00:00:00+00:00", "task": "readonly", "level": "medium", "class": "gemini-pro",
        "model": "gemini-4-hydrogen", "thinking": "high", "verdict": "partial", "first_pass": False, "retries": 1,
        "escalations": 0, "final_class": "gemini-pro", "error_kind": None,
        "note": "兩輪都因 15 分鐘無輸出被 T3 停掉；事後發現漏掉官方 cuda-gpu 變體，結論不可靠",
    }, pol=pol)
    ok("Schema v2 回溯與 Wilson CI：9/9 下限約 0.701，複合缺陷覆寫保護（逾時＋漏掉官方）強制標 model_ok=False 與 compound_defect",
       0.700 <= ci_9[0] <= 0.702 and ci_9[1] == 1.0
       and compound_v1["model_ok"] is False and compound_v1["failure_attribution"] == "compound_defect"
       and compound_v1["judged_model"] == "gemini-4-hydrogen")
    bad_fields = json.loads(json.dumps(pol))
    bad_fields["log"]["fields"] = ["ts", "final_model"]
    ok("政策檢查抓得到 log.fields 與 make_record 欄位漂移（如舊版誤寫 final_model）",
       any("log.fields" in e and "final_model" in e for e in check(bad_fields)))

    def rows(cls, n, passed, level="medium"):
        return [{"level": level, "class": cls, "first_pass": i < passed, "verdict": "pass" if i < passed else "fail",
                 "escalations": 0 if i < passed else 1} for i in range(n)]

    tr = dict(pol["trials"]["sonnet-trial"])
    p2 = {**pol, "trials": {"sonnet-trial": {**tr, "min_baseline": 5}}}
    s = stats(p2, rows("claude-sonnet", 19, 10) + rows("claude-opus", 10, 9))
    ok("試行：Sonnet 不到 20 筆時不判定", s["trials"]["sonnet-trial"][0]["verdict"].startswith("樣本不足"))
    s = stats(p2, rows("claude-sonnet", 20, 14) + rows("claude-opus", 10, 9))
    ok("試行：20 筆、70% 對 90%（低 20 個百分點）→ 退回 Opus",
       s["trials"]["sonnet-trial"][0]["revert"] and s["trials"]["sonnet-trial"][0]["gap_pp"] == 20.0)
    s = stats(p2, rows("claude-sonnet", 20, 17) + rows("claude-opus", 10, 9))
    ok("試行：85% 對 90%（低 5 個百分點）→ 繼續試行", not s["trials"]["sonnet-trial"][0]["revert"]
       and s["trials"]["sonnet-trial"][0]["verdict"].startswith("繼續"))
    s = stats(p2, rows("claude-sonnet", 20, 17) + rows("claude-opus", 3, 3) + rows("claude-opus", 10, 10, level="high"))
    ok("試行：只比同一級；Opus 在中級不夠基準數量時照實說基準不足",
       s["trials"]["sonnet-trial"][0]["verdict"].startswith("基準不足"))
    s = stats(p2, rows("claude-sonnet", 20, 20) + [{"level": "medium", "class": "claude-sonnet", "verdict": "skipped"}])
    ok("沒驗收的（skipped）不算進通過率", s["judged"] == 20 and s["table"][0]["first_pass_rate"] == 1.0)

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        path = log_path(state)
        append(path, rec)
        append(path, esc)
        path.open("a", encoding="utf-8").write("壞掉的一行\n")
        got, broken = read_log(path)
        ok("紀錄是一行一筆的 JSONL，讀不懂的行跳過並計數", len(got) == 2 and broken == 1 and got[1]["final_class"] == "claude-opus")

        th = pol["usage_signal"]["claude_weekly_threshold_pct"]
        ok("沒有快照：用量未知，over 是 None（不假設已達 80%）", weekly_usage(state, th)["over"] is None)
        t0 = 1_800_000_000
        os.environ["CLAUDE_CONFIG_DIR"] = str(state / "acct-a")
        capture(state, {"model": {"id": "claude-opus-5-5"}, "rate_limits": {
            "seven_day": {"used_percentage": 83.5, "resets_at": t0 + 86400}, "five_hour": {"used_percentage": 10, "resets_at": t0 + 3600}}}, now=t0)
        u = weekly_usage(state, th, now=t0 + 60)
        ok("狀態列快照：83.5% → 已達 80%", u["status"] == "ok" and u["over"] is True and u["pct"] == 83.5)
        ok("快照依帳號的設定資料夾分開：別的帳號查不到", weekly_usage(state, th, now=t0 + 60, which=str(state / "acct-b"))["status"] == "unknown")
        ok("快照超過 12 小時標 stale；這一週重置之後變未知",
           weekly_usage(state, th, now=t0 + 13 * 3600)["status"] == "stale"
           and weekly_usage(state, th, now=t0 + 86400 + 1)["status"] == "unknown")
        ok("沒有 rate_limits（API key 計費、還沒第一個回應）不覆蓋舊快照",
           capture(state, {"model": {}}) is None and weekly_usage(state, th, now=t0 + 60)["pct"] == 83.5)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

        doc = Path(tmp) / "x.md"
        doc.write_text("# 說明\n\n```yaml\na: 1\n```\n", encoding="utf-8")
        ok("Markdown 裡的 yaml 區塊讀得到；檔案不存在回 None", block(doc) == {"a": 1} and block(Path(tmp) / "nope.md") is None)
        rules = Path(tmp) / "split" / "rules"
        rules.mkdir(parents=True)
        (rules / "dispatch.md").write_text("# 只有原則\n\n- 不為了品質而派\n", encoding="utf-8")
        ok("常駐的 dispatch.md 只有原則、沒有 yaml：當成沒有共用層，不報錯", policy(rules.parent) is None)
        (rules / "dispatch-policy.md").write_text("# 完整政策\n\n```yaml\nb: 2\n```\n", encoding="utf-8")
        ok("完整政策讀 dispatch-policy.md", policy(rules.parent) == {"b": 2} and policy_path(rules.parent).name == "dispatch-policy.md")
        (rules / "dispatch-policy.md").unlink()
        (rules / "dispatch.md").write_text("```yaml\nc: 3\n```\n", encoding="utf-8")
        ok("舊版把 yaml 放在 dispatch.md 的還讀得到", policy(rules.parent) == {"c": 3})

        # KIT-X-06：worktree 裡用 --git-common-dir 仍回到主 repo 名；日期／hash／skill 目錄名觸發提醒
        # 名稱壓短（P／w）並加 core.longpaths=true，避免 Windows CI 超長暫存路徑下 git worktree 撞內部 $GIT_DIR 上限
        main_repo = Path(tmp) / "P"
        wt_dir = Path(tmp) / "w"
        main_repo.mkdir()
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
        subprocess.run(["git", "-C", str(main_repo), "-c", "core.longpaths=true", "init", "-q"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(main_repo), "config", "core.longpaths", "true"], check=True, env=git_env)
        (main_repo / "a.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(main_repo), "-c", "core.longpaths=true", "add", "a.txt"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(main_repo), "-c", "core.longpaths=true", "commit", "-q", "-m", "init"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(main_repo), "-c", "core.longpaths=true", "worktree", "add", "-q", "-b", "wt", str(wt_dir)], check=True, env=git_env)
        ok("project_name 在 git worktree 內取回主 repo 名，不被 worktree 目錄名污染",
           project_name(main_repo) == "P" and project_name(wt_dir) == "P")
        ok("looks_like_noise_project 偵測日期、hash 與 skill 子目錄名，正常專案名不誤判",
           looks_like_noise_project("2026-11-23-lineport-145f3fe3")
           and looks_like_noise_project("2026-11-24-claude-mem-f7ebcde3")
           and looks_like_noise_project("omnikit-dispatch")
           and not looks_like_noise_project("OmniKit")
           and not looks_like_noise_project("LinePort"))

    # ---- brief：單步選路（Code Mode）----
    st = resolved(pol, sample, "claude")
    briefs = {task: brief_pick(pol, sample, st, None, task) for task in pol["tasks"]}

    def first_route(table, task):
        lv = table[pol["tasks"][task]["level"]]
        return next((o for o in lv["options"] if o["kind"] == "route" and not o["skip"]
                     and (not o.get("tasks") or task in o["tasks"])), None)

    ok("brief：每個任務類型挑到的主路由，就是 show 那一級第一個沒跳過、接這個任務的 route（類別、模型、思考程度、第一個實例都一樣）",
       all((b["primary"]["class"], b["primary"]["model"], b["primary"]["thinking"], b["primary"]["instance"])
           == (first_route(st, task)["class"], first_route(st, task)["model"], first_route(st, task)["thinking"],
               first_route(st, task)["instances"][0]) for task, b in briefs.items()))
    sizes = {task: len(brief_text({**b, "profile": "sample"}).encode("utf-8")) for task, b in briefs.items()}
    ok(f"brief：每個任務類型的純文字輸出都不超過 {BRIEF_MAX_BYTES} bytes（實測最大 {max(sizes.values())}）",
       max(sizes.values()) <= BRIEF_MAX_BYTES)
    full = brief_pick(pol, sample, st, None, "accounting", "claude-fable")
    full.update({"profile": "sample", "brief_id": "b20261129-080000-abcdef"})
    full_text = brief_text(full)
    ok("brief：帶作者類別時附不同家的審查選項；選到 Antigravity 就附四條收尾規定；有 brief_id 時 log 樣板改用 --from-brief",
       full["review"]["source"] == "cross_vendor" and model_family(pol, full["review"]["class"]) == "gemini"
       and full["antigravity_finish"] == list(AGY_FINISH_SHORT)
       and len(AGY_FINISH_SHORT) == len(pol["antigravity_turns"]["brief"]) == 4
       and all(f"{i}. " in full_text for i in range(1, 5))
       and "log --from-brief b20261129-080000-abcdef --verdict" in full_text
       and len(full_text.encode("utf-8")) <= BRIEF_MAX_BYTES)
    long_names = json.loads(json.dumps(full))
    for key in ("primary", "backup", "review"):
        long_names[key]["instances"] = [f"antigravity_{'x' * 300}_{n}" for n in range(3)]
        long_names[key]["instance"] = long_names[key]["instances"][0]
    ok("brief：實例名長到必要行就超過上限時也從尾端裁到上限以內，不會悄悄超限",
       len(brief_text(long_names).encode("utf-8")) <= BRIEF_MAX_BYTES)
    ok("brief：antigravity-opus 跑的是 Claude 的模型，審它的要換 Gemini；作者是 Gemini 就換 Claude",
       model_family(pol, "antigravity-opus") == "claude"
       and model_family(pol, brief_pick(pol, sample, st, None, "synthesis", "antigravity-opus")["review"]["class"]) == "gemini"
       and model_family(pol, brief_pick(pol, sample, st, None, "synthesis", "gemini-carbon")["review"]["class"]) == "claude")
    bare_b = brief_pick(pol, None, resolved(pol, None, "claude"), None, "synthesis", "claude-opus")
    ok("brief：只有 Claude 的同事拿到原生子代理的 Opus high，審查寫明沒有不同家審查者，不附 Antigravity 收尾",
       bare_b["primary"]["class"] == "claude-opus" and bare_b["primary"]["channel"] == "native"
       and bare_b["review"]["source"] == "none" and bare_b["antigravity_finish"] is None)
    ok("brief：不存在的任務類型或作者類別直接停",
       fails(lambda: brief_pick(pol, sample, st, None, "nope")) and fails(lambda: brief_pick(pol, sample, st, None, "docs", "nope")))
    with tempfile.TemporaryDirectory() as tmp:
        t_brief = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
        tracked = brief_pick(pol, sample, st, None, "docs")
        bid, pfile = write_pending(tmp, tracked, now=t_brief)
        pend, pfile2 = read_pending(tmp, bid)
        ns = argparse.Namespace(task=None, cls=None, thinking=None, channel=None, instance=None, duration_sec=None)
        apply_pending(ns, pend, now=datetime(2026, 11, 29, 8, 2, 5, tzinfo=UTC))
        explicit = argparse.Namespace(task="readonly", cls=None, thinking="high", channel=None, instance=None, duration_sec=9.0)
        apply_pending(explicit, pend, now=datetime(2026, 11, 29, 9, 0, tzinfo=UTC))
        ok("brief：任務說明那行要求寫明時間或回合上限（背景失控上限，超過由主控 task_cancel）",
           "時間或回合上限" in brief_text(tracked))
        ok("brief --track 的 pending 檔有八個欄位；log --from-brief 補上沒給的欄位並用時間差算耗時，顯式給的不覆寫",
           pfile == pfile2 and pfile.parent == pending_dir(tmp) and BRIEF_ID_RE.match(bid) and all(k in pend for k in PENDING_FIELDS)
           and (ns.task, ns.cls, ns.thinking, ns.channel, ns.instance)
           == ("docs", tracked["primary"]["class"], tracked["primary"]["thinking"], tracked["primary"]["channel"], tracked["primary"]["instance"])
           and ns.duration_sec == 125.0
           and (explicit.task, explicit.thinking, explicit.duration_sec) == ("readonly", "high", 9.0)
           and explicit.cls == tracked["primary"]["class"])
        ok("log --from-brief：id 不合法（含路徑字元）或 pending 檔不存在都直接停",
           fails(lambda: read_pending(tmp, "../x")) and fails(lambda: read_pending(tmp, "b-nope")))
    ok("log 的 --task、--class、--thinking 缺任何一個，make_record 仍明確擋下",
       fails(lambda: make_record(pol, argparse.Namespace(task="docs", cls=None, thinking="medium", verdict="pass"),
                                 "v", "p", "x")))

    # 2026-11-30 Q5：GPT 接線與降檔閘（完整情境在 tests/test_dispatch_gpt_effort.py）
    gpt_mine = {"instances": {"cx": {"driver": "codex", "classes": ["codex-sol", "codex-astra"]},
                              "ag": {"driver": "antigravity", "classes": ["gemini-carbon"]}}, "effort_trials": ["effort-opus-high-vs-xhigh"]}
    g_t = resolved(pol, gpt_mine, "claude", judge=lambda i, m: (m != "gemini-4-carbon", "測試冷卻"))
    g_b = brief_pick(pol, gpt_mine, g_t, None, "synthesis", "claude-opus")
    ok("GPT：Carbon 冷卻時審 Claude 產出改派 codex-sol high，顯式帶 reasoningEffort 與 serviceTier: default；作者寫 gpt 換家審",
       check(pol, gpt_mine) == [] and (g_b["review"]["class"], g_b["review"]["thinking"]) == ("codex-sol", "high")
       and "reasoningEffort high、serviceTier: default" in brief_text({**g_b, "profile": "t"})
       and model_family(pol, brief_pick(pol, gpt_mine, g_t, None, "synthesis", "gpt")["review"]["class"]) == "claude")
    ok("GPT：沒有 GPT 實例的人，所有 GPT 選項都跳過",
       all(o["skip"] for lv in resolved(pol, sample, "claude").values() for o in lv["options"] if model_family(pol, o["class"]) == "codex"))

    def e_rows(th, n_pass, dur):
        return [{"schema_version": 2, "origin": "field", "verdict": "pass", "class": "claude-opus", "level": "high", "role": "author",
                 "thinking": th, "first_pass": i < n_pass, "model_ok": i < n_pass, "duration_sec": dur, "work_id": f"{th}{i}",
                 "effort_trial": "effort-opus-high-vs-xhigh", "review_findings": (1 if i == 0 else 0) if i < 12 else None}
                for i in range(20)]
    e_ok = stats(pol, e_rows("high", 18, 100.0) + e_rows("xhigh", 19, 200.0))["trials"]["effort-opus-high-vs-xhigh"][0]
    e_gap = stats(pol, e_rows("high", 14, 100.0) + e_rows("xhigh", 19, 200.0))["trials"]["effort-opus-high-vs-xhigh"][0]
    ok("降檔閘：兩臂各 20 筆、差 5 個百分點、缺陷率重疊、快 50% → 建議降檔等你拍板；差 25 個百分點 → 維持 xhigh；沒啟用不套",
       e_ok["recommend"] and e_ok["verdict"].startswith("建議降檔，等你拍板")
       and not e_gap["recommend"] and e_gap["verdict"].startswith("維持 xhigh")
       and effort_assignments(pol, sample) == {} and effort_assignments(pol, gpt_mine)["effort-opus-high-vs-xhigh"]["thinking"] == "high")

    # Wave 1 B1：3 輪跨家審查硬斷路器、外部證偽判準段注入、20 筆配對試行統計與 Antigravity 禁自訂 --agent 防呆
    rev_hist = [
        {"schema_version": 2, "origin": "field", "project": "Demo", "work_id": "pr-99", "role": "reviewer", "verdict": "fail", "subject_pass": False, "model_ok": True},
        {"schema_version": 2, "origin": "field", "project": "Demo", "work_id": "pr-99", "role": "reviewer", "verdict": "fail", "infra_issue": "quota_exhausted"},  # 撞額度不扣輪次
        {"schema_version": 2, "origin": "field", "project": "Demo", "work_id": "pr-99", "role": "reviewer", "verdict": "fail", "subject_pass": False, "model_ok": True},
    ]
    rev_pend = [{"project": "Demo", "work_id": "pr-99", "role": "reviewer", "target": "review"}]
    ok("跨家審查 3 輪硬斷路器：撞額度不扣輪次、滿 3 輪後第 4 次硬攔截停機，--force-review 顯式特批才放行",
       count_work_reviews(pol, rev_hist, (), "pr-99", project="Demo") == 2
       and count_work_reviews(pol, rev_hist, rev_pend, "pr-99", project="Demo") == 3
       and fails(lambda: enforce_review_circuit_breaker(pol, rev_hist, rev_pend, task="major-change", author_class="claude-opus", work_id="pr-99", project="Demo"))
       and enforce_review_circuit_breaker(pol, rev_hist, rev_pend, task="major-change", author_class="claude-opus", work_id="pr-99", project="Demo", force_reason="使用者特批驗證")["next_round"] == 4)
    arch_b = brief_pick(pol, sample, st, None, "architecture")
    doc_b = brief_pick(pol, sample, st, None, "docs")
    ok("外部證偽判準段：architecture/design-decision/higher 自動注入、一般 docs 不注入，且加考卷警示仍 <= 1500B",
       bool(arch_b.get("falsifiable_gate")) and doc_b.get("falsifiable_gate") is None
       and len(brief_text({**g_b, "profile": "t", "test_tampering_alert": "考卷變動警示（寫進審查說明）：測試斷言變動 1 處"}).encode("utf-8")) <= BRIEF_MAX_BYTES)
    ok("Antigravity 禁自訂 --agent：傳入 custom_agent 直接硬攔截",
       fails(lambda: agy_command("agy", "hi", "gemini-4-neon-high", 60, Path("r.md"), custom_agent="custom-bot")))

    # 2026-12-03 回歸（work_id review-family-guard-1203）：寫的與審的必須不同家。額度到期改判（burn）以前會把
    # 審查換成作者同家（claude-sonnet 被 claude-opus 審、gemini-fast 被 gemini-carbon 審）；改判只能當附加工作。
    fam_mine = {"visibility": "visible", "instances": {
        "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet", "claude-fable"]},
        "cl_b": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet", "claude-fable"]},
        "ag_main": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"]},
        "ag_b": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"]}}}
    fam_t = resolved(pol, fam_mine, "claude")
    fam_cases = []
    for drv in ("claudeAgent", "antigravity"):
        auto = [k for k, v in fam_mine["instances"].items() if v["driver"] == drv]
        fam_burn = burn_decision(pol, fam_mine, {drv: [{"instance": k, "why": "測試"} for k in auto]})
        for sw in fam_burn["swaps"]:
            fb = brief_pick(pol, fam_mine, fam_t, fam_burn, "major-change", sw["author_class"])
            fam_cases.append((fam_burn["triggered"], sw, fb))
    ok("額度到期改判不換掉跨家審查：Claude 與 Gemini 作者的審查類別都跟作者不同家，改判只附成 burn_extra 附加工作",
       {model_family(pol, sw["author_class"]) for _, sw, _ in fam_cases} == {"claude", "gemini"}
       and all(trig and fb["review"]["source"] == "cross_vendor" and fb["review"].get("class")
               and model_family(pol, fb["review"]["class"]) != model_family(pol, sw["author_class"])
               and model_family(pol, sw["class"]) == model_family(pol, sw["author_class"])
               and fb["review"]["burn_extra"]["class"] == sw["class"]
               and len(brief_text({**fb, "profile": "t"}).encode("utf-8")) <= BRIEF_MAX_BYTES
               for trig, sw, fb in fam_cases))
    no_gem = resolved(pol, fam_mine, "claude", judge=lambda i, m: (not m.startswith("gemini-"), "測試冷卻"))
    c_burn = burn_decision(pol, fam_mine, {"claudeAgent": [{"instance": "cl_a", "why": "測試"}]})
    no_cross = brief_pick(pol, fam_mine, no_gem, c_burn, "major-change", "claude-sonnet")["review"]
    ok("沒有跨家人選時不拿同家改判頂替：審查 source none、不附審查類別，並印出原因",
       c_burn["triggered"] and no_cross["source"] == "none" and not no_cross.get("class") and "burn_extra" not in no_cross
       and "額度到期的同家改判不能取代跨家審查" in no_cross["why"] and "不讓同一個模型審自己" in no_cross["why"])
    same_fam = cross_family_review_guard(pol, "claude-fable", {"source": "burn", "author_class": "claude-fable",
                                                               "class": "claude-opus", "model": "claude-opus-5-5"})
    cross_ok = {"source": "cross_vendor", "author_class": "claude-fable", "class": "gemini-carbon"}
    ok("審查家族閘：同家審查者一律撤成 source none 並寫明原因；跨家審查者原樣放行",
       same_fam["source"] == "none" and not same_fam.get("class") and "同家" in same_fam["why"]
       and cross_family_review_guard(pol, "claude-fable", cross_ok) is cross_ok
       and cross_family_review_guard(pol, "antigravity-opus", {**cross_ok, "class": "claude-opus"})["source"] == "none")

    def exit_text(fn):
        try:
            fn()
        except SystemExit as e:
            return str(e)
        return ""

    bypass_msg = exit_text(lambda: enforce_review_circuit_breaker(pol, rev_hist, rev_pend, task="major-change",
                                                                  author_class="claude-opus", project="Demo"))
    ok("審查斷路器防繞過的提示不引導換名：要求同一 PR 沿用原本的 work_id，交使用者拍板",
       bypass_msg.startswith("【審查斷路器防繞過】") and "新工作包ID" not in bypass_msg
       and "沿用原本的 work_id" in bypass_msg and "【等你決定】" in bypass_msg)
    full_msg = exit_text(lambda: enforce_review_circuit_breaker(pol, rev_hist, rev_pend, task="major-change",
                                                                author_class="claude-opus", work_id="pr-99", project="Demo"))
    ok("審查斷路器出口分流：明列 R3 末輪修正全綠直接合併出口，與分歧／架構安全停機【等你決定】出口",
       full_msg.startswith("【審查斷路器觸發】") and "直接合併" in full_msg and "架構／安全變更" in full_msg
       and "【等你決定】" in full_msg and bool((pol.get("review_circuit_breaker") or {}).get("final_round_auto_merge")))

    print(f"\n{'全部通過' if not failures else f'{len(failures)} 項失敗'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")  # 錯誤訊息是中文：不設的話在 Windows 主控台會變亂碼
    sys.exit(main())
