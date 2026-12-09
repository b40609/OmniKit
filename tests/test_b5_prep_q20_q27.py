"""階段 B #5 前置（Q20／Q27）隔離自動化測試：
1. 無個人 dispatch.md 單帳號零設定（純 CLI 與 T3 單一帳號開箱即用，多帳號才建議完整分派）；
2. 直讀 T3 即時啟用實例＋輕量例外覆寫（overrides.yaml / dispatch-overrides.yaml）＋到期日標註（access_ends）；
3. 對既有手寫完整 dispatch.md（多席位含手動備用帳號與 SAMPLE_PROFILE）零回歸；
4. 每週自動抓榜單預設關閉（refresh-benchmarks --scheduled 零連網零寫檔）；
5. 三家純 CLI 本機模型清單探索（Claude *-cc.json、Codex models_cache.json、按需 agy models）；
6. 按需抓榜單（AIHOT gzip + ETag 304 + 過濾「评测数量还不够」）與新模型建議閉環：
   - 無評分新模型明寫「尚無評分，先不改路由」且不產 pending、不改設定；
   - 有評分新模型產出 diff 至 pending-plan.json，使用者點頭 apply 前絕不自動修改現行路由檔。
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "engine" / "scripts"
DATA_DIR = ROOT / "data"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import account_pool
import accounts
import dispatch
import homes
import pool_setup
import profiles
import routing_compiler


def _dir_digest(target: Path) -> tuple[bool, list[tuple[str, int, int]]]:
    """記錄真家目錄關鍵頂層檔案（不含進行中對話隨時變動的歷史目錄）狀態供測試前後比對。"""
    if not target.exists():
        return False, []
    snap: list[tuple[str, int, int]] = []
    for name in ("config.json", "kit.yaml", "settings.json"):
        p = target / name
        if p.is_file():
            st = p.stat()
            snap.append((name, st.st_size, st.st_mtime_ns))
    disp = target / "dispatch"
    if disp.is_dir():
        for name in ("compiled-plan.json", "pending-plan.json", "benchmarks.json", "overrides.yaml"):
            p = disp / name
            if p.is_file():
                st = p.stat()
                snap.append((f"dispatch/{name}", st.st_size, st.st_mtime_ns))
    return True, snap


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, dict[str, str]]:
    """以 homes.isolated_environ 建立完全隔離之假家目錄與 state，並驗證真家目錄設定檔零變動。"""
    real_omnikit = homes.HOME / ".omnikit"
    real_t3_ud = homes.HOME / ".t3" / "userdata"
    before_ok = _dir_digest(real_omnikit)
    before_t3 = _dir_digest(real_t3_ud)

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_state = fake_home / ".omnikit"
    fake_state.mkdir(parents=True, exist_ok=True)

    iso_env = homes.isolated_environ(fake_home, base={})
    iso_env["OMNIKIT_STATE_DIR"] = str(fake_state)
    iso_env["OMNIKIT_HOME"] = str(ROOT)

    for key in list(homes.CONFIG_ENV_VARS) + ["USERPROFILE", "HOME", "OMNIKIT_WEEKLY_BENCHMARKS", "ARTIFICIAL_ANALYSIS_API_KEY"]:
        monkeypatch.delenv(key, raising=False)
    for k, v in iso_env.items():
        monkeypatch.setenv(k, v)

    monkeypatch.setattr(profiles, "STATE", fake_state)
    monkeypatch.setattr(profiles, "DATA", DATA_DIR)

    yield fake_home, fake_state, iso_env

    assert _dir_digest(real_omnikit) == before_ok, "真家目錄 ~/.omnikit 分派設定檔不得有任何變動"
    assert _dir_digest(real_t3_ud) == before_t3, "真家目錄 ~/.t3/userdata 設定檔不得有任何變動"


def _write_t3_env(
    fake_home: Path,
    instances: dict[str, dict[str, Any]],
    caches: dict[str, list[str]] | None = None,
) -> Path:
    ud = fake_home / ".t3" / "userdata"
    ud.mkdir(parents=True, exist_ok=True)
    (ud / "settings.json").write_text(
        json.dumps({"providerInstances": instances}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if caches:
        cdir = fake_home / ".t3" / "caches"
        cdir.mkdir(parents=True, exist_ok=True)
        for iid, model_ids in caches.items():
            (cdir / f"{iid}.json").write_text(
                json.dumps(
                    {
                        "checkedAt": "2026-12-09T00:00:00Z",
                        "models": [{"id": mid, "label": mid, "options": []} for mid in model_ids],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
    return ud


# ---------- 1. Q20：無個人 dispatch.md 單帳號零設定 ----------

def test_q20_single_account_zero_config_pure_cli_and_single_t3(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)

    # (a) 純終端機無 T3、無 dispatch.md：三家 agent 單帳號皆走 native 開箱可用，且 brief <= 1,500 bytes
    mine_none = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert mine_none is None

    for agent_name, expected_driver in (("claude", "claudeAgent"), ("codex", "codex"), ("antigravity", "antigravity")):
        rc = dispatch.main(["brief", "--task", "code-small", "--agent", agent_name, "--json"])
        assert rc == 0
        out_doc = json.loads(capsys.readouterr().out)
        assert out_doc["primary"] is not None, f"{agent_name} 單帳號零設定必須有可用主路由"
        assert out_doc["primary"]["instance"] == "native"
        assert out_doc["primary"]["driver"] == expected_driver
        assert out_doc["text_bytes"] <= 1500

    # (b) T3 僅啟用單一帳號（cx_main／cx_api）：未顯式同意時訂閱與 API key 實例預設皆維持 manual_only（B1 計費同意邊界）；
    #     同家單帳號仍走 native 零設定可用；顯式開啟 default_auto_api_key: true 後 API key 實例才升為 auto_dispatch；
    #     且單帳號下 pool_setup 建議 zero_config
    _write_t3_env(
        fake_home,
        {"cx_main": {"driver": "codex", "enabled": True, "label": "Codex Primary"}},
        {"cx_main": ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra"]},
    )
    mine_single = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert mine_single is not None
    assert mine_single["_t3_live"] is True
    assert mine_single["_t3_enabled_count"] == 1
    assert mine_single["instances"]["cx_main"]["usage_scope"] == "manual_only"

    rc_cx = dispatch.main(["brief", "--task", "code-small", "--agent", "codex", "--json"])
    assert rc_cx == 0
    out_cx = json.loads(capsys.readouterr().out)
    assert out_cx["primary"]["instance"] == "native"

    _write_t3_env(
        fake_home,
        {"cx_api": {"driver": "codex", "enabled": True, "config": {"authMethod": "api-key"}}},
        {"cx_api": ["gpt-6.2-astra", "gpt-6.2-sol"]},
    )
    mine_api_unconsented = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert mine_api_unconsented["instances"]["cx_api"]["usage_scope"] == "manual_only", "未經顯式同意之 API key 實例預設必須維持 manual_only"
    assert mine_api_unconsented["instances"]["cx_api"]["classes"] == []

    disc_single = pool_setup.discover_pool(home=fake_home, state=fake_state, data=DATA_DIR, environ=iso_env)
    rec_single = pool_setup.recommend(disc_single)
    assert rec_single["dispatch_mode"]["recommended"] == "zero_config"
    assert rec_single["weekly_benchmark_refresh"]["recommended"] is False

    # 顯式在 overrides.yaml 同意 default_auto_api_key: true 後，API key 實例才升為 auto_dispatch
    ov_api = fake_state / "dispatch" / "overrides.yaml"
    ov_api.parent.mkdir(parents=True, exist_ok=True)
    ov_api.write_text("default_auto_api_key: true\n", encoding="utf-8")
    mine_api = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert mine_api["instances"]["cx_api"]["usage_scope"] == "auto_dispatch"
    assert "codex-sol" in mine_api["instances"]["cx_api"]["classes"]


# ---------- 2. Q20：T3 即時啟用實例直讀＋到期日標註＋例外覆寫 ----------

def test_q20_t3_live_instances_overrides_and_access_ends(
    sandbox_env: tuple[Path, Path, dict[str, str]],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)
    terms = accounts.load_terms(DATA_DIR)

    cdir_temp = fake_home / ".claude-temp"
    cdir_manual = fake_home / ".claude-manual"
    cdir_temp.mkdir(parents=True)
    cdir_manual.mkdir(parents=True)

    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cl_temp": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cdir_temp)}},
            "cl_manual": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cdir_manual)}},
            "ag_main": {"driver": "antigravity", "enabled": True},
            "ag_off": {"driver": "antigravity", "enabled": False},
            "cx_main": {"driver": "codex", "enabled": True},
        },
        {
            "claudeAgent": ["claude-opus-5-5", "claude-sonnet-5-5"],
            "cl_temp": ["claude-opus-5-5", "claude-sonnet-5-5"],
            "cl_manual": ["claude-opus-5-5"],
            "ag_main": ["gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"],
            "cx_main": ["gpt-6.2-astra", "gpt-6.2-sol"],
        },
    )

    # 多帳號環境下，pool_setup 建議啟用 t3_live_with_overrides
    rec_multi = pool_setup.recommend(pool_setup.discover_pool(home=fake_home, state=fake_state, data=DATA_DIR, environ=iso_env))
    assert rec_multi["dispatch_mode"]["recommended"] == "t3_live_with_overrides"

    # 僅寫輕量例外覆寫檔 overrides.yaml（無 dispatch.md）
    ov_path = fake_state / "dispatch" / "overrides.yaml"
    ov_path.parent.mkdir(parents=True, exist_ok=True)
    ov_path.write_text(
        "default_owner: self\n"
        'default_tos_ack: "2026-12-09 已閱三家規約並同意自動分派"\n'
        "instance_overrides:\n"
        "  cl_temp:\n"
        '    access_ends: "2026-12-10T00:00:00+00:00"\n'
        "  cl_manual:\n"
        "    usage_scope: manual_only\n",
        encoding="utf-8",
    )
    assert dispatch.check(pol, dispatch.load_overrides(None, fake_state)) == []

    mine = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert mine is not None and mine["_t3_live"] is True
    assert "ag_off" not in mine["instances"], "T3 停用且未寫覆寫的實例不應進入自動派工名冊"
    assert mine["instances"]["cl_manual"]["usage_scope"] == "manual_only"
    assert mine["instances"]["ag_main"]["usage_scope"] == "auto_dispatch"
    assert "gemini-carbon" in mine["instances"]["ag_main"]["classes"]

    # (a) 到期前 12 小時（< 48h）：cl_temp 自動可派，且 weekly-first 優先燒快到期席位
    t_before = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    t3_map = accounts.t3_instances(homes.t3_userdata_dir(fake_home, iso_env))
    rows_before = accounts.registry(t3_map, mine, terms, now=t_before)
    by_before = accounts.by_id(rows_before)
    assert by_before["cl_temp"]["auto"][0] is True
    assert by_before["claudeAgent"]["auto"][0] is True
    assert by_before["cl_manual"]["auto"][0] is False

    quotas = [
        {
            "instance": "claudeAgent",
            "status": "ok",
            "weekly_used_pct": 10.0,
            "weekly_remaining_pct": 90.0,
            "weekly_resets_at": "2026-12-14T00:00:00+00:00",
        },
        {
            "instance": "cl_temp",
            "status": "ok",
            "weekly_used_pct": 30.0,
            "weekly_remaining_pct": 70.0,
            "weekly_resets_at": "2026-12-14T00:00:00+00:00",
        },
    ]
    sel = account_pool.select_claude_instance(rows_before, mine, quotas, {}, now=t_before)
    assert sel["chosen"] == "cl_temp", f"距 access_ends 不到 48h 的席位應最優先消耗：{sel}"

    # (b) 超過 access_ends 後：自動 fail-closed 拒用 cl_temp，切回 claudeAgent
    t_after = datetime(2026, 12, 10, 0, 1, tzinfo=UTC)
    rows_after = accounts.registry(t3_map, mine, terms, now=t_after)
    by_after = accounts.by_id(rows_after)
    assert by_after["cl_temp"]["auto"][0] is False
    assert "訂閱已到期" in by_after["cl_temp"]["auto"][1]
    sel_after = account_pool.select_claude_instance(rows_after, mine, quotas, {}, now=t_after)
    assert sel_after["chosen"] == "claudeAgent"

    # (c) T3 settings.json 動態停用 cx_main，無需手改設定檔即刻生效
    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cx_main": {"driver": "codex", "enabled": False},
        },
    )
    mine_updated = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert "cx_main" not in mine_updated["instances"]


# ---------- 3. Q20 相容性：對既有手寫完整 dispatch.md（多席位個人 profile）零回歸 ----------

def test_q20_legacy_full_dispatch_md_zero_regression(
    sandbox_env: tuple[Path, Path, dict[str, str]],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)
    terms = accounts.load_terms(DATA_DIR)

    # SAMPLE_PROFILE 完全不變
    sample_raw = dispatch.personal(dispatch.SAMPLE_PROFILE)
    sample_eff = dispatch.effective_personal(dispatch.SAMPLE_PROFILE, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert sample_eff == sample_raw

    # 模擬既有個人 profile 手寫 dispatch.md（含 Fable opt_in、到期副席位、以及未列 classes 的純手動備用帳號）
    cdir_sub = fake_home / ".claude-seat2"
    cdir_sub.mkdir(parents=True)
    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cl_seat2": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cdir_sub)}},
            "ag_main": {"driver": "antigravity", "enabled": True},
            "ag_unlisted_extra": {"driver": "antigravity", "enabled": True},
            "cx_shared_manual": {"driver": "codex", "enabled": True},
        },
    )
    prof_dir = fake_state / "profiles" / "legacy_sim"
    prof_dir.mkdir(parents=True)
    (prof_dir / "AGENTS.md").write_text("# legacy\n", encoding="utf-8")
    (prof_dir / "dispatch.md").write_text(
        "```yaml\n"
        "visibility: visible\n"
        "thinking_preference: max_available\n"
        "opt_in_classes: [claude-fable]\n"
        "forbid_thinking:\n"
        "  gemini: [low, medium]\n"
        "instances:\n"
        "  claudeAgent:\n"
        "    driver: claudeAgent\n"
        "    owner: self\n"
        '    tos_ack: "2026-12-01 ok"\n'
        "    classes: [claude-fable, claude-opus, claude-sonnet]\n"
        "  cl_seat2:\n"
        "    driver: claudeAgent\n"
        "    owner: self\n"
        f'    config_dir: "{cdir_sub.as_posix()}"\n'
        '    tos_ack: "2026-12-01 ok"\n'
        '    access_ends: "2026-12-09T23:59:00+08:00"\n'
        "    classes: [claude-opus, claude-sonnet]\n"
        "  ag_main:\n"
        "    driver: antigravity\n"
        "    owner: self\n"
        '    tos_ack: "2026-12-01 ok"\n'
        "    classes: [gemini-carbon, gemini-pro, gemini-fast, gemini-orchestrator]\n"
        "  cx_shared_manual:\n"
        "    driver: codex\n"
        "    usage_scope: manual_only\n"
        "```\n",
        encoding="utf-8",
    )

    eff = dispatch.effective_personal(prof_dir, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert eff is not None and not eff.get("_t3_live")
    assert "ag_unlisted_extra" not in eff["instances"], "手寫 dispatch.md 模式下，未登記的 T3 實例絕不可被擅自升為自動派工"
    rows = accounts.registry(
        accounts.t3_instances(homes.t3_userdata_dir(fake_home, iso_env)),
        eff,
        terms,
        now=datetime(2026, 12, 9, 8, 0, tzinfo=UTC),
    )
    by_map = accounts.by_id(rows)
    assert by_map["ag_unlisted_extra"]["auto"][0] is False
    assert by_map["cx_shared_manual"]["auto"][0] is False
    assert by_map["claudeAgent"]["auto"][0] is True
    assert by_map["cl_seat2"]["auto"][0] is True
    assert by_map["ag_main"]["auto"][0] is True


# ---------- 4. Q27：每週自動抓榜單預設關閉 ----------

def test_q27_weekly_scheduled_benchmark_refresh_disabled_by_default(
    sandbox_env: tuple[Path, Path, dict[str, str]],
) -> None:
    _fake_home, fake_state, iso_env = sandbox_env
    t0 = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    called = 0

    def _boom_fetcher() -> dict[str, Any]:
        nonlocal called
        called += 1
        raise AssertionError("預設關閉時排程絕不可觸發連網 fetcher")

    assert routing_compiler.is_weekly_benchmark_enabled({}, fake_state, environ=iso_env) is False
    res_default = routing_compiler.refresh_benchmarks_on_demand(
        fake_state, mine={}, scheduled=True, fetcher=_boom_fetcher, environ=iso_env, now=t0,
    )
    assert res_default["skipped_scheduled"] is True
    assert res_default["refreshed"] is False
    assert called == 0
    assert not routing_compiler.benchmarks_path(fake_state).exists()

    # 使用者顯式開啟 weekly_benchmark_refresh: true 後，排程才允許執行
    def _ok_fetcher() -> dict[str, Any]:
        nonlocal called
        called += 1
        return {
            "aihot.news/coding": {
                "checked": "2026-12-09",
                "axis": "coding",
                "entries": [{"model": "gpt-6-2-astra", "score": 96.0}, {"model": "gpt-6-luna", "score": 60.0}],
            }
        }

    res_opt_in = routing_compiler.refresh_benchmarks_on_demand(
        fake_state,
        mine={"weekly_benchmark_refresh": True},
        scheduled=True,
        fetcher=_ok_fetcher,
        environ=iso_env,
        now=t0,
    )
    assert res_opt_in["skipped_scheduled"] is False
    assert res_opt_in["refreshed"] is True
    assert called == 1
    assert routing_compiler.benchmarks_path(fake_state).is_file()


# ---------- 5. Q27：三家純 CLI 本機模型清單探索 ----------

def test_q27_three_cli_local_model_discovery(
    sandbox_env: tuple[Path, Path, dict[str, str]],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)

    # 1. Claude Code CLI 離線快取：<home>/.claude/cache/model-catalog/*-cc.json
    cc_cat = fake_home / ".claude" / "cache" / "model-catalog"
    cc_cat.mkdir(parents=True)
    (cc_cat / "20261209-cc.json").write_text(
        json.dumps({
            "catalog": {
                "config": {
                    "models": [
                        {"id": "claude-opus-5-5"},
                        {"id": "claude-sonnet-5-5"},
                        {"id": "claude-nextgen-6-0"},
                    ]
                },
                "state": {"model": "claude-opus-5-5"},
            }
        }),
        encoding="utf-8",
    )

    # 2. Codex CLI 離線快取：<home>/.codex/models_cache.json
    cx_dir = fake_home / ".codex"
    cx_dir.mkdir(parents=True)
    (cx_dir / "models_cache.json").write_text(
        json.dumps({
            "fetched_at": "2026-12-09T00:00:00Z",
            "models": [
                {"slug": "gpt-6.2-sol", "display_name": "GPT 6.2 Sol", "supported_reasoning_levels": [{"effort": "high"}]},
                {"slug": "gpt-6.5-nova", "display_name": "GPT 6.5 Nova", "supported_reasoning_levels": [{"effort": "high"}, {"effort": "xhigh"}]},
            ],
        }),
        encoding="utf-8",
    )

    # 預設 include_agy_cli=False：零外部行程讀出 Claude 與 Codex 純 CLI 模型清單
    inv_offline = accounts.discover_env_models(home=fake_home, state=fake_state, data=DATA_DIR, pol=pol, environ=iso_env)
    assert inv_offline["has_t3"] is False
    claude_mids = {m["id"] for m in inv_offline["instances"]["claudeAgent"]["models"]}
    codex_mids = {m["id"] for m in inv_offline["instances"]["codex"]["models"]}
    assert "claude-nextgen-6-0" in claude_mids
    assert "gpt-6.5-nova" in codex_mids
    assert "antigravity" not in inv_offline["instances"]

    # 3. Antigravity CLI 按需 `agy models` 解析與失敗降級
    sample_agy_stdout = (
        "Available models:\n"
        "  gemini-4-neon-high            Gemini 4 Neon (High)\n"
        "  gemini-4-neon-xhigh           Gemini 4 Neon (Extra High)\n"
        "  gemini-4.5-hyper-high         Gemini 4.5 Hyper (High)\n"
        "  gemini-4.5-hyper-xhigh        Gemini 4.5 Hyper (Extra High)"
    )
    inv_with_agy = accounts.discover_env_models(
        home=fake_home, state=fake_state, data=DATA_DIR, pol=pol, environ=iso_env,
        include_agy_cli=True, agy_runner=lambda: sample_agy_stdout,
    )
    agy_models = {m["id"]: m for m in inv_with_agy["instances"]["antigravity"]["models"]}
    assert "gemini-4.5-hyper" in agy_models
    hyper_opts = agy_models["gemini-4.5-hyper"]["options"]
    assert hyper_opts and set(hyper_opts[0]["values"]) == {"high", "xhigh"}

    # 離線或執行失敗時優雅降級記入 errors，不拋例外中斷
    inv_agy_err = accounts.discover_env_models(
        home=fake_home, state=fake_state, data=DATA_DIR, pol=pol, environ=iso_env,
        include_agy_cli=True, agy_runner=lambda: (_ for _ in ()).throw(OSError("offline")),
    )
    assert any("antigravity_cli" in e for e in inv_agy_err["errors"])


# ---------- 6. Q27：AIHOT gzip + ETag 304 + 新模型建議與點頭才套用閉環 ----------

class _FakeGzipResp:
    def __init__(self, body_text: str, etag: str = '"etag-v1"') -> None:
        self._gz = gzip.compress(body_text.encode("utf-8"))
        self.headers = {"Content-Encoding": "gzip", "ETag": etag}

    def read(self) -> bytes:
        return self._gz

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_q27_aihot_gzip_etag_and_on_demand_recommend_apply_loop(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)

    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cx_main": {"driver": "codex", "enabled": True},
        },
        {
            "claudeAgent": ["claude-opus-5-5", "claude-sonnet-5-5"],
            "cx_main": ["gpt-6.2-sol", "gpt-6.5-nova", "claude-unrated-preview"],
        },
    )
    ov_path = fake_state / "dispatch" / "overrides.yaml"
    ov_path.parent.mkdir(parents=True, exist_ok=True)
    ov_path.write_text(
        'default_owner: self\ndefault_tos_ack: "2026-12-09 ok"\n',
        encoding="utf-8",
    )
    ov_sha_before = hashlib.sha256(ov_path.read_bytes()).hexdigest()
    policy_sha_before = hashlib.sha256(dispatch.policy_path(DATA_DIR).read_bytes()).hexdigest()

    md_body = (
        "# AIHOT 模型榜\n"
        "更新：2026-12-09\n"
        "| 排名 | 模型 | 厂商 | 综合评分 | 发布时间 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 1 | [GPT 6.5 Nova](https://aihot.news/leaderboard/gpt-6-5-nova) | OpenAI | 99.1 | 2026-12 |\n"
        "| 2 | [Peer B](https://aihot.news/leaderboard/peer-b) | Lab | 86.0 | 2026-11 |\n"
        "| 3 | [Peer C](https://aihot.news/leaderboard/peer-c) | Lab | 78.0 | 2026-10 |\n"
        "| 4 | [Peer D](https://aihot.news/leaderboard/peer-d) | Lab | 70.0 | 2026-09 |\n"
        "| 5 | [Peer E](https://aihot.news/leaderboard/peer-e) | Lab | 62.0 | 2026-08 |\n"
        "| 6 | [Peer F](https://aihot.news/leaderboard/peer-f) | Lab | 52.0 | 2026-07 |\n"
        "| 7 | [Peer G](https://aihot.news/leaderboard/peer-g) | Lab | 41.0 | 2026-06 |\n"
        "| - | [Claude Unrated](https://aihot.news/leaderboard/claude-unrated-preview) | Anthropic | 93.0 | 2026-12 · 评测数量还不够 |"
    )

    seen_headers: list[dict[str, str]] = []
    call_round = 0

    def _fake_opener(req: urllib.request.Request, timeout: float = 10.0) -> _FakeGzipResp:
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_headers.append(hdrs)
        assert hdrs.get("accept-encoding") == "gzip", "AIHOT 強制要求 Accept-Encoding: gzip"
        if call_round >= 1 and hdrs.get("if-none-match") == '"etag-v1"':
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, io.BytesIO(b""))
        return _FakeGzipResp(md_body, etag='"etag-v1"')

    # 驗證 gzip 解壓與第二輪 If-None-Match -> HTTP 304 快取命中
    src_r1 = routing_compiler.fetch_aihot_benchmarks(state=fake_state, opener=_fake_opener, now=t0)
    assert len(src_r1) == 3
    call_round = 1
    src_r2 = routing_compiler.fetch_aihot_benchmarks(state=fake_state, opener=_fake_opener, now=t0)
    assert src_r2 == src_r1
    assert any(h.get("if-none-match") == '"etag-v1"' for h in seen_headers[3:])

    # 情境 A：僅有無評分新模型（含 AIHOT 標註「评测数量还不够」）-> 明寫「尚無評分，先不改路由」且零提案、零改檔
    _write_t3_env(
        fake_home,
        {"cx_main": {"driver": "codex", "enabled": True}},
        {"cx_main": ["gpt-6.2-sol", "claude-unrated-preview", "totally-unknown-x1"]},
    )
    mine_a = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    rec_no_score = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_a,
        fetcher=lambda: src_r1, home=fake_home, environ=iso_env, now=t0,
    )
    txt_no_score = routing_compiler.recommend_text(rec_no_score)
    assert "claude-unrated-preview：尚無評分，先不改路由" in txt_no_score
    assert "totally-unknown-x1：尚無評分，先不改路由" in txt_no_score
    assert rec_no_score["has_pending"] is False
    assert rec_no_score["diffs"] == []
    assert not routing_compiler.pending_plan_path(fake_state).exists()
    assert not routing_compiler.compiled_plan_path(fake_state).exists()

    # 情境 B：有高分新模型（gpt-6.5-nova）＋無評分新模型並存，同時串接 autoscan unknown_to_routing
    autoscan_file = fake_state / "autoscan" / "scan.json"
    autoscan_file.parent.mkdir(parents=True, exist_ok=True)
    autoscan_file.write_text(
        json.dumps({"models": {"unknown_to_routing": ["gpt-6.5-nova", "totally-unknown-x1"]}}),
        encoding="utf-8",
    )
    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cx_main": {"driver": "codex", "enabled": True},
        },
        {
            "claudeAgent": ["claude-opus-5-5", "claude-sonnet-5-5"],
            "cx_main": ["gpt-6.2-sol", "gpt-6.5-nova"],
        },
    )
    mine_b = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)

    # 先測 --dry-run：不寫 pending-plan.json、不改 compiled-plan.json
    rec_dry = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_b,
        fetcher=lambda: src_r1, dry_run=True, home=fake_home, environ=iso_env, now=t0,
    )
    assert rec_dry["has_recommendations"] is True
    assert rec_dry["has_pending"] is False
    assert not routing_compiler.pending_plan_path(fake_state).exists()
    assert not routing_compiler.compiled_plan_path(fake_state).exists()

    # 正式跑 recommend：寫入待簽核 pending-plan.json，但在使用者點頭 apply 前絕不修改現行路由與設定檔
    rec_live = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_b,
        fetcher=lambda: src_r1, dry_run=False, home=fake_home, environ=iso_env, now=t0,
    )
    txt_live = routing_compiler.recommend_text(rec_live)
    assert "totally-unknown-x1：尚無評分，先不改路由" in txt_live
    assert "auto:gpt-6.5-nova" in txt_live
    assert rec_live["has_pending"] is True
    assert routing_compiler.pending_plan_path(fake_state).is_file()
    assert not routing_compiler.compiled_plan_path(fake_state).exists(), "點頭 apply 前絕不自動寫入 compiled-plan.json"
    assert hashlib.sha256(ov_path.read_bytes()).hexdigest() == ov_sha_before
    assert hashlib.sha256(dispatch.policy_path(DATA_DIR).read_bytes()).hexdigest() == policy_sha_before

    # 使用者點頭執行 apply 後：compiled-plan.json 生效，且無評分模型絕不混入，dispatch.py brief 可直接使用新計畫
    ap_res = routing_compiler.apply(fake_state, now=t0 + timedelta(seconds=10))
    assert ap_res["applied"] is True
    assert routing_compiler.compiled_plan_path(fake_state).is_file()
    assert not routing_compiler.pending_plan_path(fake_state).exists()

    rc_brief = dispatch.main(["brief", "--task", "code-small", "--agent", "codex", "--json"])
    assert rc_brief == 0
    brief_after = json.loads(capsys.readouterr().out)
    assert brief_after["primary"]["class"] == "auto:gpt-6.5-nova"
    assert brief_after["primary"]["instance"] == "cx_main"
    assert brief_after["text_bytes"] <= 1500


# ---------- 7. R1 B1：僅寫偏好或 instances: {} 之手寫 dispatch.md 不切 T3 直讀，且壞覆寫 fail-closed ----------

def test_r1_b1_pref_only_or_empty_instances_dispatch_md_and_malformed_overrides(
    sandbox_env: tuple[Path, Path, dict[str, str]],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)
    terms = accounts.load_terms(DATA_DIR)

    cdir_api = fake_home / ".claude-api"
    cdir_api.mkdir(parents=True)
    _write_t3_env(
        fake_home,
        {
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cl_api": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cdir_api), "env": {"ANTHROPIC_API_KEY": "dummy"}}},
            "cx_api": {"driver": "codex", "enabled": True, "config": {"env": {"OPENAI_API_KEY": "dummy"}}},
        },
    )

    # (a) 只寫偏好、無 instances 鍵的手寫 dispatch.md -> 維持手寫模式，T3 內 API key 實例維持 manual_only
    pref_prof = fake_state / "profiles" / "pref_only"
    pref_prof.mkdir(parents=True)
    (pref_prof / "AGENTS.md").write_text("# pref_only\n", encoding="utf-8")
    (pref_prof / "dispatch.md").write_text(
        "```yaml\nthinking_preference: balanced\nvisibility: visible\n```\n",
        encoding="utf-8",
    )
    eff_pref = dispatch.effective_personal(pref_prof, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert eff_pref is not None and not eff_pref.get("_t3_live")
    by_pref = accounts.by_id(accounts.registry(accounts.t3_instances(homes.t3_userdata_dir(fake_home, iso_env)), eff_pref, terms))
    assert by_pref["cl_api"]["usage_scope"] == "manual_only" and by_pref["cl_api"]["auto"][0] is False
    assert by_pref["cx_api"]["usage_scope"] == "manual_only" and by_pref["cx_api"]["auto"][0] is False

    # (b) 寫了 instances: {} 的手寫 dispatch.md -> 同樣維持手寫模式，不偷切 T3 直讀
    empty_prof = fake_state / "profiles" / "empty_insts"
    empty_prof.mkdir(parents=True)
    (empty_prof / "AGENTS.md").write_text("# empty\n", encoding="utf-8")
    (empty_prof / "dispatch.md").write_text(
        "```yaml\nthinking_preference: economy\ninstances: {}\n```\n",
        encoding="utf-8",
    )
    eff_empty = dispatch.effective_personal(empty_prof, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert eff_empty is not None and not eff_empty.get("_t3_live")

    # (c) 顯式宣告 instances_source: t3_live 時才切換 T3 直讀
    optin_live_prof = fake_state / "profiles" / "explicit_live"
    optin_live_prof.mkdir(parents=True)
    (optin_live_prof / "AGENTS.md").write_text("# live\n", encoding="utf-8")
    (optin_live_prof / "dispatch.md").write_text(
        "```yaml\ninstances_source: t3_live\ndefault_auto_api_key: true\n```\n",
        encoding="utf-8",
    )
    eff_live = dispatch.effective_personal(optin_live_prof, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert eff_live is not None and eff_live.get("_t3_live") is True
    assert eff_live["instances"]["cx_api"]["usage_scope"] == "auto_dispatch"

    # (d) 壞 overrides.yaml 與非字串 tos_ack／非清單 classes：執行期 fail-closed 不崩潰，check 回報錯誤
    ov_f = fake_state / "dispatch" / "overrides.yaml"
    ov_f.parent.mkdir(parents=True, exist_ok=True)
    for bad_yaml in (
        "instance_overrides: [unclosed\n",
        "- a\n- b\n",
        "default_tos_ack: true\ninstance_overrides:\n  claudeAgent:\n    classes: 5\n",
        "default_tos_ack: [a]\ninstance_overrides:\n  cx_api:\n    classes: codex-sol\n",
        "default_tos_ack: ok\ninstance_overrides:\n  claudeAgent:\n    access_ends: garbage\n",
    ):
        ov_f.write_text(bad_yaml, encoding="utf-8")
        m_bad = dispatch.effective_personal(None, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
        rows_bad = accounts.by_id(accounts.registry(accounts.t3_instances(homes.t3_userdata_dir(fake_home, iso_env)), m_bad, terms))
        assert rows_bad["claudeAgent"]["auto"][0] is False
        assert rows_bad["cl_api"]["auto"][0] is False
        assert rows_bad["cx_api"]["auto"][0] is False
        ov_parsed, ov_errs = dispatch.load_overrides_with_errors(None, fake_state)
        chk_errs = list(ov_errs) + (dispatch.check(pol, ov_parsed) if ov_parsed is not None else [])
        assert chk_errs, f"壞覆寫必須被 check 攔下：{bad_yaml!r}"


# ---------- 8. R1 B2：純 CLI 舊代型號過濾與 opt_in 家族繼承（claude-fable-*） ----------

def test_r1_b2_pure_cli_legacy_filtering_and_opt_in_family_inheritance(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)

    # 純 CLI 無 T3：Claude 與 Codex 本機快取同時混有舊型號與 Fable 後繼 claude-fable-6
    cc_cat = fake_home / ".claude" / "cache" / "model-catalog"
    cc_cat.mkdir(parents=True)
    (cc_cat / "20261209-cc.json").write_text(
        json.dumps({
            "catalog": {
                "config": {
                    "models": [
                        {"id": m} for m in (
                            "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2",
                            "claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5-20251001",
                            "claude-haiku-5-5", "claude-fable-6",
                        )
                    ]
                }
            }
        }),
        encoding="utf-8",
    )
    cx_dir = fake_home / ".codex"
    cx_dir.mkdir(parents=True)
    (cx_dir / "models_cache.json").write_text(
        json.dumps({
            "fetched_at": "2026-12-09T00:00:00Z",
            "models": [
                {"slug": m} for m in (
                    "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna",
                    "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.6-sol",
                )
            ],
        }),
        encoding="utf-8",
    )

    fake_sources = {
        ax_key: {
            "checked": "2026-12-09",
            "axis": ax_name,
            "entries": [
                {"model": "claude-fable-6", "score": 98.0},
                {"model": "claude-fable-5-2", "score": 96.0},
                {"model": "claude-opus-5-5", "score": 94.0},
                {"model": "gpt-6-2-astra", "score": 92.0},
                {"model": "gpt-6-1-sol", "score": 90.0},
                {"model": "gpt-6-astra", "score": 89.0},
                {"model": "claude-haiku-5-5", "score": 80.0},
                {"model": "claude-opus-5", "score": 78.0},
                {"model": "gpt-6-sol", "score": 76.0},
                {"model": "claude-sonnet-5", "score": 65.0},
                {"model": "gpt-6-luna", "score": 45.0},
                {"model": "peer-tail", "score": 35.0},
            ],
        }
        for ax_key, ax_name in (("aihot.news/coding", "coding"), ("aihot.news/reasoning", "reasoning"), ("aihot.news/overall", "review"))
    }

    # (a) 未宣告 opt_in_classes：舊型號與 claude-fable-6 皆不進提案，輸出明確標出「舊型號」與「選配家族」
    rec_unopted = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, None,
        fetcher=lambda: fake_sources, home=fake_home, environ=iso_env, now=t0,
    )
    for old_m in ("claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5-20251001", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.6-sol"):
        assert old_m not in rec_unopted["unknown_models"], f"舊型號不得進入新模型提案：{old_m}"
    assert "claude-fable-6" not in rec_unopted["unknown_models"], "未宣告 opt_in_classes 時選配家族後繼不得進入提案"
    assert rec_unopted["diffs"] == []
    txt_unopted = routing_compiler.recommend_text(rec_unopted)
    assert "舊型號已排除" in txt_unopted
    assert "選配家族未啟用" in txt_unopted and "claude-fable-6" in txt_unopted

    # 即使手動存在含 auto:claude-fable-6 的已簽核計畫，未宣告 opt_in_classes 時 instances_for 絕不給 native
    forced_plan = routing_compiler.import_v3(DATA_DIR, None, pol, None, now=t0, write=False)
    forced_plan["duties"] = {
        "builder": {"candidates": [{"class": "auto:claude-fable-6", "model": "claude-fable-6", "driver": "claudeAgent", "thinking": "high"}]}
    }
    forced_plan["routes_by_level"]["medium"].insert(0, {"class": "auto:claude-fable-6", "thinking": "high", "duty": "builder"})
    cpath = routing_compiler.compiled_plan_path(fake_state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(forced_plan, ensure_ascii=False), encoding="utf-8")

    eff_pol = dispatch.effective_policy(pol, fake_state)
    assert dispatch.opted_in(eff_pol, None, "auto:claude-fable-6") is False
    assert dispatch.instances_for(eff_pol, None, "auto:claude-fable-6", agent="claude") == []
    rc_b = dispatch.main(["brief", "--task", "code-small", "--agent", "claude", "--json"])
    assert rc_b == 0
    doc_b = json.loads(capsys.readouterr().out)
    assert doc_b["primary"]["class"] == "claude-opus", f"未宣告 opt_in 絕不可原生派送 auto:claude-fable-6：{doc_b['primary']}"
    cpath.unlink()

    # (b) 顯式宣告 opt_in_classes: [claude-fable] 後：claude-fable-6 可進入提案，且 diff 明確標出［選配家族：claude-fable］
    mine_opted = {"opt_in_classes": ["claude-fable"]}
    rec_opted = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_opted,
        fetcher=lambda: fake_sources, dry_run=True, home=fake_home, environ=iso_env, now=t0,
    )
    assert "claude-fable-6" in rec_opted["unknown_models"]
    assert rec_opted["has_recommendations"] is True
    assert "選配家族：claude-fable" in rec_opted["diff_text"]
    assert rec_opted["apply_command"] is None


# ---------- 9. R2-B1：無效／空白／未知／混合 classes 與不可雜湊 opt_in_classes 一致 fail-closed ----------

def test_r2_b1_invalid_blank_unknown_mixed_classes_and_unhashable_opt_in_fail_closed(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    terms = accounts.load_terms(DATA_DIR)

    cdir_api = fake_home / ".claude-api"
    cdir_api.mkdir(parents=True)
    t3_ud = _write_t3_env(
        fake_home,
        {
            "codex": {"driver": "codex", "enabled": True},
            "cx_api": {"driver": "codex", "enabled": True, "config": {"env": {"OPENAI_API_KEY": "dummy"}}},
            "claudeAgent": {"driver": "claudeAgent", "enabled": True},
            "cl_api": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cdir_api), "env": {"ANTHROPIC_API_KEY": "dummy"}}},
        },
    )

    live_prof = fake_state / "profiles" / "r2_live"
    live_prof.mkdir(parents=True)
    (live_prof / "AGENTS.md").write_text("# r2_live\n", encoding="utf-8")
    (live_prof / "dispatch.md").write_text("```yaml\ninstances_source: t3_live\n```\n", encoding="utf-8")
    monkeypatch.setattr(dispatch, "context", lambda **_kw: (DATA_DIR, fake_state, "r2_live", live_prof))

    # 寫入合成已簽核路由含 auto:gpt-6.10-sol，驗證 auto:<slug> 同 driver 兜底絕不落到無效 classes 的 cx_api
    plan = routing_compiler.import_v3(DATA_DIR, None, pol, None, write=False)
    placement = {"class": "auto:gpt-6.10-sol", "model": "gpt-6.10-sol", "driver": "codex", "thinking": "high"}
    plan["duties"] = {"builder": {"candidates": [placement]}}
    plan["routes_by_level"]["medium"].insert(0, {**placement, "duty": "builder"})
    cpath = routing_compiler.compiled_plan_path(fake_state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    ov_f = fake_state / "dispatch" / "overrides.yaml"
    for invalid_ov in (
        'instance_overrides:\n  cx_api:\n    classes: [""]\n',
        "instance_overrides:\n  cx_api:\n    classes: [not-a-class]\n",
        "instance_overrides:\n  cx_api:\n    classes: [codex-sol, 5]\n",
        "instance_overrides:\n  cx_api:\n    classes: [claude-opus]\n",
    ):
        ov_f.write_text(invalid_ov, encoding="utf-8")
        eff_pol = dispatch.effective_policy(pol, fake_state)
        mine_bad = dispatch.effective_personal(
            live_prof, state=fake_state, data=DATA_DIR, pol=eff_pol, home=fake_home, environ=iso_env,
        )
        assert mine_bad is not None
        assert mine_bad["instances"]["cx_api"]["usage_scope"] == "manual_only"
        assert mine_bad["instances"]["cx_api"]["classes"] == []

        rows_bad = accounts.by_id(accounts.registry(accounts.t3_instances(t3_ud), mine_bad, terms, pol=eff_pol))
        assert rows_bad["cx_api"]["usage_scope"] == "manual_only"
        assert rows_bad["cx_api"]["auto"][0] is False

        assert "cx_api" not in dispatch.instances_for(eff_pol, mine_bad, "codex-sol", agent="codex")
        assert "cx_api" not in dispatch.instances_for(eff_pol, mine_bad, "auto:gpt-6.10-sol", agent="codex")

        rc_b = dispatch.main(["brief", "--task", "code-small", "--agent", "codex", "--project", "example", "--json"])
        assert rc_b == 0
        doc_b = json.loads(capsys.readouterr().out)
        assert doc_b["primary"]["instance"] != "cx_api"

        # 直接將含無效 classes 之手寫 mine 傳入 accounts.registry 亦須一致 fail-closed
        raw_ov_doc, _ = dispatch.load_overrides_with_errors(live_prof, fake_state)
        assert raw_ov_doc is not None
        direct_mine = {"instances": {"cx_api": {"driver": "codex", **raw_ov_doc["instance_overrides"]["cx_api"]}}}
        direct_rows = accounts.by_id(accounts.registry(accounts.t3_instances(t3_ud), direct_mine, terms, pol=eff_pol))
        assert direct_rows["cx_api"]["usage_scope"] == "manual_only"
        assert direct_rows["cx_api"]["auto"][0] is False

        if "claude-opus" not in invalid_ov:
            rc_chk = dispatch.main(["check"])
            capsys.readouterr()
            assert rc_chk == 1

    # 正向控制：填寫合法 classes: [codex-sol] 時 cx_api 正常升為 auto_dispatch 並接手 auto:gpt-6.10-sol
    ov_f.write_text("instance_overrides:\n  cx_api:\n    classes: [codex-sol]\n", encoding="utf-8")
    eff_pol = dispatch.effective_policy(pol, fake_state)
    mine_ok = dispatch.effective_personal(
        live_prof, state=fake_state, data=DATA_DIR, pol=eff_pol, home=fake_home, environ=iso_env,
    )
    assert mine_ok is not None
    rows_ok = accounts.by_id(accounts.registry(accounts.t3_instances(t3_ud), mine_ok, terms, pol=eff_pol))
    assert rows_ok["cx_api"]["usage_scope"] == "auto_dispatch" and rows_ok["cx_api"]["auto"][0] is True
    assert dispatch.main(["check"]) == 0
    capsys.readouterr()
    assert dispatch.instances_for(eff_pol, mine_ok, "auto:gpt-6.10-sol", agent="codex") == ["cx_api"]

    # 不可雜湊 opt_in_classes / effort_trials / brief_trials：check 回 1、執行期與探索／推薦皆不拋 TypeError
    ov_f.write_text(
        "opt_in_classes:\n  - [claude-fable]\neffort_trials:\n  - [bad]\nbrief_trials:\n  - [bad]\n",
        encoding="utf-8",
    )
    rc_unhash = dispatch.main(["check"])
    out_unhash = capsys.readouterr().out
    assert rc_unhash == 1 and "opt_in_classes" in out_unhash
    mine_unhash = dispatch.effective_personal(
        live_prof, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env,
    )
    assert dispatch.opted_in(pol, mine_unhash, "claude-fable") is False
    inv_unhash = accounts.discover_env_models(home=fake_home, state=fake_state, data=DATA_DIR, mine=mine_unhash, pol=pol, environ=iso_env)
    assert isinstance(inv_unhash.get("instances"), dict)
    rec_unhash = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_unhash, fetch=False, dry_run=True, home=fake_home, environ=iso_env,
    )
    assert rec_unhash["has_pending"] is False
    cpath.unlink(missing_ok=True)


# ---------- 10. R2-B2：manual_only 與跨帳號選配標記隔離（不擴散至個人層、recommend、native 或其他帳號） ----------

def test_r2_b2_manual_only_and_cross_account_opt_in_isolation(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    cc_cat = fake_home / ".claude" / "cache" / "model-catalog"
    cc_cat.mkdir(parents=True)
    (cc_cat / "r2-cc.json").write_text(
        json.dumps({"catalog": {"config": {"models": [{"id": m} for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-6")]}}}),
        encoding="utf-8",
    )
    cx_dir = fake_home / ".codex"
    cx_dir.mkdir(parents=True)
    (cx_dir / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}),
        encoding="utf-8",
    )

    fable_sources = {
        ax_key: {
            "checked": "2026-12-09",
            "axis": ax_name,
            "entries": [
                {"model": "claude-fable-6", "score": 99.9},
                {"model": "claude-fable-5-2", "score": 96.0},
                {"model": "claude-opus-5-5", "score": 94.0},
                {"model": "gpt-6-2-sol", "score": 88.0},
                {"model": "peer-tail", "score": 40.0},
            ],
        }
        for ax_key, ax_name in (("aihot.news/coding", "coding"), ("aihot.news/reasoning", "reasoning"), ("aihot.news/overall", "review"))
    }

    prof_dir = fake_state / "profiles" / "r2_fable"
    prof_dir.mkdir(parents=True)
    (prof_dir / "AGENTS.md").write_text("# r2_fable\n", encoding="utf-8")
    monkeypatch.setattr(dispatch, "context", lambda **_kw: (DATA_DIR, fake_state, "r2_fable", prof_dir))

    # (a) 手動實例 cl_manual 掛著 claude-fable，自動實例 claudeAgent 僅掛 claude-opus（無 opt_in_classes）
    (prof_dir / "dispatch.md").write_text(
        "```yaml\n"
        "instances:\n"
        "  claudeAgent:\n"
        "    driver: claudeAgent\n"
        "    classes: [claude-opus]\n"
        "    usage_scope: auto_dispatch\n"
        "    tos_ack: example\n"
        "  cl_manual:\n"
        "    driver: claudeAgent\n"
        "    classes: [claude-fable]\n"
        "    usage_scope: manual_only\n"
        "```\n",
        encoding="utf-8",
    )
    mine_manual = dispatch.effective_personal(prof_dir, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    assert dispatch.opted_in(pol, mine_manual, "claude-fable") is False
    assert accounts.is_unopted_opt_in_model(pol, mine_manual, "claude-fable-6") == (True, "claude-fable")

    rec_manual = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_manual, fetcher=lambda: fable_sources, home=fake_home, environ=iso_env, now=t0,
    )
    assert "claude-fable-6" not in rec_manual["unknown_models"]
    assert rec_manual["has_pending"] is False
    assert any(x["model"] == "claude-fable-6" for x in rec_manual["excluded_opt_in_models"])

    # 即使強制寫入含 auto:claude-fable-6 的已簽核計畫，也不得派給 native 或未授權 Fable 的 claudeAgent
    forced = routing_compiler.import_v3(DATA_DIR, None, pol, None, now=t0, write=False)
    pl_f6 = {"class": "auto:claude-fable-6", "model": "claude-fable-6", "driver": "claudeAgent", "thinking": "high"}
    forced["duties"] = {"builder": {"candidates": [pl_f6]}}
    forced["routes_by_level"]["medium"].insert(0, {**pl_f6, "duty": "builder"})
    cpath = routing_compiler.compiled_plan_path(fake_state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(forced, ensure_ascii=False), encoding="utf-8")

    ep_manual = dispatch.effective_policy(pol, fake_state)
    assert dispatch.opted_in(ep_manual, mine_manual, "auto:claude-fable-6") is False
    assert dispatch.instances_for(ep_manual, mine_manual, "auto:claude-fable-6", agent="claude") == []
    assert dispatch.instances_for(ep_manual, mine_manual, "auto:claude-fable-6", agent="codex") == []
    for ag in ("claude", "codex"):
        assert dispatch.main(["brief", "--task", "code-small", "--agent", ag, "--project", "example", "--json"]) == 0
        b_doc = json.loads(capsys.readouterr().out)
        assert b_doc["primary"]["class"] != "auto:claude-fable-6"

    # (b) 跨自動帳號隔離：主 claudeAgent 僅 [claude-opus]，副 cl_max 具 [claude-opus, claude-fable]（無全域 opt_in_classes）
    alt_cdir = fake_home / ".claude-max"
    alt_cdir.mkdir(parents=True)
    mine_two_auto = {
        "instances": {
            "claudeAgent": {"driver": "claudeAgent", "classes": ["claude-opus"], "usage_scope": "auto_dispatch", "tos_ack": "example"},
            "cl_max": {"driver": "claudeAgent", "config_dir": str(alt_cdir), "classes": ["claude-opus", "claude-fable"], "usage_scope": "auto_dispatch", "tos_ack": "example"},
        }
    }
    assert dispatch.instances_for(ep_manual, mine_two_auto, "auto:claude-fable-6", agent="claude") == ["cl_max"]
    assert dispatch.instances_for(ep_manual, mine_two_auto, "auto:claude-fable-6", agent="codex") == ["cl_max"]
    cpath.unlink(missing_ok=True)

    # (c) 正向控制：顯式宣告 opt_in_classes: [claude-fable] 時，recommend -> apply -> brief 全鏈路啟用
    (prof_dir / "dispatch.md").write_text(
        "```yaml\n"
        "opt_in_classes: [claude-fable]\n"
        "instances:\n"
        "  claudeAgent:\n"
        "    driver: claudeAgent\n"
        "    classes: [claude-opus]\n"
        "    usage_scope: auto_dispatch\n"
        "    tos_ack: example\n"
        "```\n",
        encoding="utf-8",
    )
    mine_explicit = dispatch.effective_personal(prof_dir, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    rec_explicit = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_explicit, fetcher=lambda: fable_sources, home=fake_home, environ=iso_env, now=t0,
    )
    assert "claude-fable-6" in rec_explicit["unknown_models"]
    assert rec_explicit["has_pending"] is True
    routing_compiler.apply(fake_state, now=t0)
    ep_explicit = dispatch.effective_policy(pol, fake_state)
    assert dispatch.opted_in(ep_explicit, mine_explicit, "auto:claude-fable-6") is True
    assert dispatch.instances_for(ep_explicit, mine_explicit, "auto:claude-fable-6", agent="claude") == ["native", "claudeAgent"]
    assert dispatch.instances_for(ep_explicit, mine_explicit, "auto:claude-fable-6", agent="codex") == ["claudeAgent"]


# ---------- 11. R2-B3：純 CLI 無尾綴數字版本過濾與遭拒（denied）後繼排除保護 ----------

def test_r2_b3_pure_cli_unflavored_numeric_versions_and_denied_successor_isolation(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 12, 30, tzinfo=UTC)

    # (a) 無尾綴版本解析與比較（gpt-6.2 vs gpt-6.10，含日期後綴）
    assert accounts.parse_model_series_version("gpt-6.2") == ("gpt", (6, 2, 0, 0))
    assert accounts.parse_model_series_version("gpt-6.10") == ("gpt", (6, 10, 0, 0))
    assert accounts.parse_model_series_version("gpt-6-2") == ("gpt", (6, 2, 0, 0))
    assert accounts.parse_model_series_version("gpt-6-10") == ("gpt", (6, 10, 0, 0))
    assert accounts.parse_model_series_version("gpt-6.2-20261201") == ("gpt", (6, 2, 0, 0))
    assert accounts.parse_model_series_version("gpt-6.2-sol-20261201") == ("gpt-sol", (6, 2, 0, 0))
    assert accounts.parse_model_series_version("gpt-oss-120b") is None

    cc_cat = fake_home / ".claude" / "cache" / "model-catalog"
    cc_cat.mkdir(parents=True)
    (cc_cat / "ver-cc.json").write_text(
        json.dumps({"catalog": {"config": {"models": [{"id": m} for m in ("claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-4-20260101")]}}}),
        encoding="utf-8",
    )
    cx_dir = fake_home / ".codex"
    cx_dir.mkdir(parents=True)
    (cx_dir / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": m} for m in ("gpt-6.2", "gpt-6.10", "gpt-6.2-sol", "gpt-6.10-sol", "gpt-6.2-sol-20261201", "gpt-6-sol")]}),
        encoding="utf-8",
    )

    ver_sources = {
        ax_key: {
            "checked": "2026-12-09",
            "axis": ax_name,
            "entries": [
                {"model": "gpt-6-10-sol", "score": 98.9},
                {"model": "gpt-6-10", "score": 98.8},
                {"model": "gpt-6-2", "score": 98.7},
                {"model": "claude-opus-5-5", "score": 94.0},
                {"model": "peer-tail", "score": 40.0},
            ],
        }
        for ax_key, ax_name in (("aihot.news/coding", "coding"), ("aihot.news/reasoning", "reasoning"), ("aihot.news/overall", "review"))
    }
    rec_ver = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, None, fetcher=lambda: ver_sources, dry_run=True, home=fake_home, environ=iso_env, now=t0,
    )
    assert "gpt-6.2" not in rec_ver["unknown_models"], "無尾綴舊版 gpt-6.2 必須被 gpt-6.10 排除"
    assert "gpt-6.2-sol-20261201" not in rec_ver["unknown_models"]
    assert "claude-sonnet-5-4-20260101" not in rec_ver["unknown_models"]
    assert "gpt-6.10" in rec_ver["unknown_models"]
    assert "gpt-6.10-sol" in rec_ver["unknown_models"]
    assert all("gpt-6.2:" not in str(a) for d in rec_ver["diffs"] for a in d.get("after", []))

    # (b) 僅可用（非 denied）之後繼型號能觸發舊版排除
    inv_base = {
        "instances": {
            "codex": {
                "driver": "codex",
                "primary_driver": True,
                "models": [{"id": "gpt-6.10-sol", "probe_status": "listed", "filter_status": "keep"}],
            }
        }
    }
    r_base = routing_compiler.recommend_routing(DATA_DIR, fake_state, pol, None, inventory=inv_base, fetch=False, dry_run=True, now=t0)
    assert r_base["unknown_models"] == ["gpt-6.10-sol"]

    inv_denied = {
        "instances": {
            "codex": {
                "driver": "codex",
                "primary_driver": True,
                "models": [
                    {"id": "gpt-6.10-sol", "probe_status": "listed", "filter_status": "keep"},
                    {"id": "gpt-6.11-sol", "probe_status": "denied", "filter_status": "keep"},
                ],
            }
        }
    }
    r_denied = routing_compiler.recommend_routing(DATA_DIR, fake_state, pol, None, inventory=inv_denied, fetch=False, dry_run=True, now=t0)
    assert r_denied["unknown_models"] == r_base["unknown_models"] == ["gpt-6.10-sol"]

    # 同時驗證 capabilities.json 標為 denied 時，discover_env_models 亦不會拿 denied 的 gpt-6.11-sol 誤殺 gpt-6.10-sol
    (cx_dir / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-6.2-sol"}, {"slug": "gpt-6.10-sol"}, {"slug": "gpt-6.11-sol"}]}),
        encoding="utf-8",
    )
    accounts.record(fake_state, [{"instance": "codex", "model": "gpt-6.11-sol", "ok": False, "note": "403 forbidden"}])
    inv_disc = accounts.discover_env_models(home=fake_home, state=fake_state, data=DATA_DIR, pol=pol, environ=iso_env, now=t0)
    by_mid = {m["id"]: m for m in inv_disc["instances"]["codex"]["models"]}
    assert by_mid["gpt-6.11-sol"]["probe_status"] == "denied"
    assert by_mid["gpt-6.10-sol"]["filter_status"] == "keep"

    # 正向控制：當後繼 gpt-6.11-sol 為可用（listed）時，gpt-6.10-sol 才會被排除
    inv_usable_succ = {
        "instances": {
            "codex": {
                "driver": "codex",
                "primary_driver": True,
                "models": [
                    {"id": "gpt-6.10-sol", "probe_status": "listed", "filter_status": "keep"},
                    {"id": "gpt-6.11-sol", "probe_status": "listed", "filter_status": "keep"},
                ],
            }
        }
    }
    r_usable_succ = routing_compiler.recommend_routing(DATA_DIR, fake_state, pol, None, inventory=inv_usable_succ, fetch=False, dry_run=True, now=t0)
    assert r_usable_succ["unknown_models"] == ["gpt-6.11-sol"]


# ---------- 12. R3-B1：未登錄或跨供應商 auto:<slug>／跨供應商已知類別不得授予 API key 自動派工 ----------

def test_r3_b1_unregistered_and_cross_vendor_auto_classes_fail_closed(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    terms = accounts.load_terms(DATA_DIR)

    t3_ud = _write_t3_env(
        fake_home,
        {
            "cx_api": {"driver": "codex", "enabled": True, "config": {"env": {"OPENAI_API_KEY": "dummy"}}},
        },
    )
    live_prof = fake_state / "profiles" / "r3_live"
    live_prof.mkdir(parents=True)
    (live_prof / "AGENTS.md").write_text("# r3_live\n", encoding="utf-8")
    (live_prof / "dispatch.md").write_text("```yaml\ninstances_source: t3_live\n```\n", encoding="utf-8")
    monkeypatch.setattr(dispatch, "context", lambda **_kw: (DATA_DIR, fake_state, "r3_live", live_prof))

    plan = routing_compiler.import_v3(DATA_DIR, None, pol, None, write=False)
    pl_gpt = {"class": "auto:gpt-6.10-sol", "model": "gpt-6.10-sol", "driver": "codex", "thinking": "high"}
    pl_fab = {"class": "auto:claude-fable-6", "model": "claude-fable-6", "driver": "claudeAgent", "thinking": "high"}
    plan["duties"] = {"builder": {"candidates": [pl_gpt, pl_fab]}}
    plan["routes_by_level"]["medium"].insert(0, {**pl_gpt, "duty": "builder"})
    cpath = routing_compiler.compiled_plan_path(fake_state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    ov_f = fake_state / "dispatch" / "overrides.yaml"
    for bad_cls in ("auto:example-unregistered", "auto:claude-fable-6", "claude-fable", "auto:"):
        ov_f.write_text(f"instance_overrides:\n  cx_api:\n    classes: [{bad_cls}]\n", encoding="utf-8")
        assert dispatch.main(["check"]) == 1, f"{bad_cls} 填在 Codex cx_api 必須被 check 攔下"
        capsys.readouterr()

        ep = dispatch.effective_policy(pol, fake_state)
        mine_bad = dispatch.effective_personal(live_prof, state=fake_state, data=DATA_DIR, pol=ep, home=fake_home, environ=iso_env)
        assert mine_bad is not None
        row = accounts.by_id(accounts.registry(accounts.t3_instances(t3_ud), mine_bad, terms, pol=ep))["cx_api"]
        assert row["usage_scope"] == "manual_only" and row["auto"][0] is False
        assert dispatch.instances_for(ep, mine_bad, "auto:gpt-6.10-sol", agent="claude") == []
        assert dispatch.main(["brief", "--task", "code-small", "--agent", "claude", "--project", "example", "--json"]) == 0
        b_doc = json.loads(capsys.readouterr().out)
        assert b_doc["primary"]["instance"] != "cx_api"

    # 正向對照：已核准登錄於 compiled-plan.json 且同供應商的 auto:gpt-6.10-sol（或 codex-sol）check == 0 且可派工
    for ok_cls in ("codex-sol", "auto:gpt-6.10-sol"):
        ov_f.write_text(f"instance_overrides:\n  cx_api:\n    classes: [{ok_cls}]\n", encoding="utf-8")
        assert dispatch.main(["check"]) == 0, capsys.readouterr().out
        capsys.readouterr()
        ep = dispatch.effective_policy(pol, fake_state)
        mine_ok = dispatch.effective_personal(live_prof, state=fake_state, data=DATA_DIR, pol=ep, home=fake_home, environ=iso_env)
        row_ok = accounts.by_id(accounts.registry(accounts.t3_instances(t3_ud), mine_ok, terms, pol=ep))["cx_api"]
        assert row_ok["usage_scope"] == "auto_dispatch" and row_ok["auto"][0] is True
        assert dispatch.instances_for(ep, mine_ok, "auto:gpt-6.10-sol", agent="claude") == ["cx_api"]
    cpath.unlink(missing_ok=True)


# ---------- 13. R3-B2：自訂實例 ID 之副帳號選配 Fable 不得擴散至 Claude native ----------

def test_r3_b2_custom_id_secondary_account_opt_in_does_not_leak_to_native(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home, fake_state, iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)

    cc_cat = fake_home / ".claude" / "cache" / "model-catalog"
    cc_cat.mkdir(parents=True)
    (cc_cat / "r3-cc.json").write_text(
        json.dumps({"catalog": {"config": {"models": [{"id": m} for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-6")]}}}),
        encoding="utf-8",
    )
    dir_main = fake_home / "cl_main_dir"
    dir_fable = fake_home / "cl_fable_dir"
    dir_main.mkdir(parents=True)
    dir_fable.mkdir(parents=True)

    fable_sources = {
        ax_key: {
            "checked": "2026-12-09",
            "axis": ax_name,
            "entries": [
                {"model": "claude-fable-6", "score": 99.9},
                {"model": "claude-opus-5-5", "score": 94.0},
                {"model": "peer-tail", "score": 40.0},
            ],
        }
        for ax_key, ax_name in (("aihot.news/coding", "coding"), ("aihot.news/reasoning", "reasoning"), ("aihot.news/overall", "review"))
    }

    prof_dir = fake_state / "profiles" / "r3_b2"
    prof_dir.mkdir(parents=True)
    (prof_dir / "AGENTS.md").write_text("# r3_b2\n", encoding="utf-8")
    monkeypatch.setattr(dispatch, "context", lambda **_kw: (DATA_DIR, fake_state, "r3_b2", prof_dir))

    # 自訂實例 ID：cl_main 僅 [claude-opus]、cl_fable 具 [claude-fable]，個人層省略 opt_in_classes
    (prof_dir / "dispatch.md").write_text(
        "```yaml\n"
        "instances:\n"
        f"  cl_main: {{driver: claudeAgent, classes: [claude-opus], usage_scope: auto_dispatch, tos_ack: example, config_dir: '{dir_main.as_posix()}'}}\n"
        f"  cl_fable: {{driver: claudeAgent, classes: [claude-fable], usage_scope: auto_dispatch, tos_ack: example, config_dir: '{dir_fable.as_posix()}'}}\n"
        "```\n",
        encoding="utf-8",
    )
    mine_ren = dispatch.effective_personal(prof_dir, state=fake_state, data=DATA_DIR, pol=pol, home=fake_home, environ=iso_env)
    rec = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, mine_ren, fetcher=lambda: fable_sources, home=fake_home, environ=iso_env, now=t0,
    )
    assert rec["has_pending"] is True
    routing_compiler.apply(fake_state, now=t0)

    ep = dispatch.effective_policy(pol, fake_state)
    mine_ren = dispatch.effective_personal(prof_dir, state=fake_state, data=DATA_DIR, pol=ep, home=fake_home, environ=iso_env)
    for cls_k in ("claude-fable", "auto:claude-fable-6"):
        assert dispatch.opted_in(ep, mine_ren, cls_k) is True
        assert dispatch.instances_for(ep, mine_ren, cls_k, agent="claude") == ["cl_fable"]
        assert dispatch.instances_for(ep, mine_ren, cls_k, agent="codex") == ["cl_fable"]
    assert dispatch.main(["brief", "--task", "code-small", "--agent", "claude", "--project", "example", "--json"]) == 0
    b_ren = json.loads(capsys.readouterr().out)
    assert b_ren["primary"]["class"] == "auto:claude-fable-6"
    assert b_ren["primary"]["instance"] == "cl_fable"


# ---------- 14. R3-B3：filtered／excluded 後繼不汰換可用型號、舊 autoscan 不復活遭拒型號與 YYYY-MM-DD 日期尾綴 ----------

def test_r3_b3_filtered_or_excluded_successors_and_stale_autoscan_denied_isolation(
    sandbox_env: tuple[Path, Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, fake_state, _iso_env = sandbox_env
    monkeypatch.setattr(homes, "HOME", fake_home)
    pol = dispatch.policy(DATA_DIR)
    t0 = datetime(2026, 12, 9, 13, 30, tzinfo=UTC)

    assert accounts.parse_model_series_version("gpt-6.10-2026-12-01") == ("gpt", (6, 10, 0, 0))
    assert accounts.parse_model_series_version("gpt-6.10-sol-2026-12-01") == ("gpt-sol", (6, 10, 0, 0))

    stable, succ = "gpt-6.10-sol", "gpt-6.11-sol"

    # (a) filter_status == "filtered" 的後繼不得汰換可用 stable
    inv_filt = {
        "instances": {
            "codex": {
                "driver": "codex",
                "primary_driver": True,
                "models": [
                    {"id": stable, "probe_status": "listed", "filter_status": "keep"},
                    {"id": succ, "probe_status": "listed", "filter_status": "filtered"},
                ],
            }
        }
    }
    r_filt = routing_compiler.recommend_routing(DATA_DIR, fake_state, pol, {}, inventory=inv_filt, fetch=False, dry_run=True, now=t0)
    assert r_filt["unknown_models"] == [stable] and r_filt["excluded_legacy_models"] == []

    # (b) 曾納入 compiled-plan.json 但現已列入 exclude_models 的後繼（known_excluded）不得汰換可用 stable
    plan = routing_compiler.import_v3(DATA_DIR, None, pol, None, now=t0, write=False)
    pl_succ = {"class": f"auto:{succ}", "model": succ, "driver": "codex", "thinking": "high"}
    plan["duties"] = {"builder": {"candidates": [pl_succ]}}
    plan["routes_by_level"]["medium"].insert(0, {**pl_succ, "duty": "builder"})
    cpath = routing_compiler.compiled_plan_path(fake_state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    r_kexc = routing_compiler.recommend_routing(
        DATA_DIR, fake_state, pol, {"exclude_models": [succ]}, inventory=inv_filt, fetch=False, dry_run=True, now=t0,
    )
    assert r_kexc["unknown_models"] == [stable] and r_kexc["excluded_legacy_models"] == []
    cpath.unlink(missing_ok=True)

    # (c) 舊 autoscan/scan.json 殘留 unknown_to_routing 含遭拒後繼時，不得將 denied 型號復活列回 unknown_models
    ascan_p = fake_state / "autoscan" / "scan.json"
    ascan_p.parent.mkdir(parents=True, exist_ok=True)
    ascan_p.write_text(json.dumps({"models": {"unknown_to_routing": [succ]}}), encoding="utf-8")
    inv_den = {
        "instances": {
            "codex": {
                "driver": "codex",
                "primary_driver": True,
                "models": [
                    {"id": stable, "probe_status": "listed", "filter_status": "keep"},
                    {"id": succ, "probe_status": "denied", "filter_status": "keep"},
                ],
            }
        }
    }
    r_ascan = routing_compiler.recommend_routing(DATA_DIR, fake_state, pol, {}, inventory=inv_den, fetch=False, dry_run=True, now=t0)
    assert r_ascan["unknown_models"] == [stable] and r_ascan["excluded_legacy_models"] == []
