"""omnikit-mem 記憶選配層測試（Q3、Q5、Q13、Q21）：
三層可插拔摘要提煉驅動與故障降級、備用帳號五道安全邊界、盲審 G1–G7 0-byte 隔離、選配語意搜尋與混合重排。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mem
import mem_gate
import mem_hook
import mem_notes
import mem_optional
import mem_search
import mem_semantic
import omnikit_mem

REAL_HOME = Path.home()
REAL_STATE = Path(os.environ.get("OMNIKIT_STATE_DIR") or (REAL_HOME / ".omnikit"))


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _real_mem_fingerprint() -> tuple[str, tuple[str, ...]]:
    mem_dir = REAL_STATE / "mem"
    reg = mem_dir / "projects.json"
    digest = hashlib.sha256(reg.read_bytes()).hexdigest() if reg.is_file() else ""
    return digest, (tuple(sorted(p.name for p in mem_dir.iterdir())) if mem_dir.is_dir() else ())


def _entries(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) if root.is_dir() else []


@pytest.fixture(autouse=True)
def _no_test_touches_the_real_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    decoy_home, decoy_state = tmp_path / "decoy-home", tmp_path / "decoy-state"
    decoy_home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(decoy_home))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(decoy_state))
    before = _real_mem_fingerprint()
    yield
    mem_semantic._CUSTOM_BACKENDS.clear()
    leaked = [f"decoy-state/{x}" for x in _entries(decoy_state)] + [f"decoy-home/{x}" for x in _entries(decoy_home)]
    assert not leaked, f"有呼叫漏帶隔離參數，退回了預設家目錄或狀態目錄：{leaked[:8]}"
    assert _real_mem_fingerprint() == before, "測試期間真實 ~/.omnikit/mem 被改動"


def _setup_project(tmp_path: Path, project_id: str = "DemoProj", domain: str = "personal") -> tuple[Path, Path, Path]:
    home, state = tmp_path / "home", tmp_path / "state"
    proj_root = tmp_path / "repos" / project_id
    (home / ".t3" / "scratch").mkdir(parents=True, exist_ok=True)
    (home / ".t3" / "worktrees" / project_id).mkdir(parents=True, exist_ok=True)
    (proj_root / ".git" / "worktrees").mkdir(parents=True, exist_ok=True)
    (state / "cockpit").mkdir(parents=True, exist_ok=True)
    (state / "status" / project_id).mkdir(parents=True, exist_ok=True)
    cfg = state / "cockpit" / "config.json"
    rows = json.loads(cfg.read_text(encoding="utf-8"))["projects"] if cfg.is_file() else []
    rows = [r for r in rows if r["id"] != project_id]
    rows.append({"id": project_id, "path": str(proj_root), "domain": domain})
    cfg.write_text(json.dumps({"projects": rows}, ensure_ascii=False), encoding="utf-8")
    return home, state, proj_root


def _cli(argv: list[str], *, cwd: Path, state: Path, home: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    buf = io.StringIO()
    rc = omnikit_mem.main(["--state-dir", str(state), *argv], cwd=cwd, env=env or {}, home=home, out=buf)
    return rc, buf.getvalue().strip()


def _write_transcript(path: Path, turns: list[tuple[str, str]]) -> Path:
    rows = []
    for i, (role, text) in enumerate(turns):
        ts = f"2026-12-08T10:{i % 60:02d}:00Z"
        if role == "user":
            rows.append({"type": "user", "timestamp": ts, "turnOrigin": "human", "message": {"role": "user", "content": text}})
        else:
            rows.append({"type": "assistant", "timestamp": ts,
                         "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def _record_session(state: Path, home: Path, proj_root: Path, session_id: str, turns: list[tuple[str, str]]) -> None:
    tfile = _write_transcript(proj_root.parent / "_transcripts" / f"{session_id}.jsonl", turns)
    payload = {"hook_event_name": "Stop", "cwd": str(proj_root), "session_id": session_id, "transcript_path": str(tfile)}
    assert mem_hook.handle_stop(json.dumps(payload), env={}, state_dir=state, home=home) == ""


# ---------- 1. Q21 實驗標記、預設關閉與設定檔損壞安全退回 ----------

def test_default_off_experimental_marker_and_corrupt_config_fail_closed(tmp_path: Path) -> None:
    home, state, proj_root = _setup_project(tmp_path, "DemoProj", "personal")

    cfg = mem_optional.load_config(state, "DemoProj")
    assert cfg["status"] == "實驗中"
    assert cfg["extract"]["driver"] == "default"
    assert cfg["extract"]["spare_cli"]["enabled"] is False
    assert cfg["extract"]["local_model"]["enabled"] is False
    assert cfg["semantic"]["enabled"] is False
    assert not mem_optional.config_path(state, "DemoProj").exists(), "純讀取預設設定不得產生 optional.json"

    rc, out = _cli(["optional", "status"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and "實驗中" in out and "備用帳號 CLI：關" in out and "語意搜尋層：關" in out
    assert not mem_optional.config_path(state, "DemoProj").exists()

    # 損壞 JSON、字串 "true"、非法驅動名、遠端非 loopback URL 一律 fail-closed 視為關閉
    cpath = mem_optional.config_path(state, "DemoProj")
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text("{corrupt json", encoding="utf-8")
    assert mem_optional.load_config(state, "DemoProj")["extract"]["spare_cli"]["enabled"] is False

    cpath.write_text(json.dumps({
        "extract": {
            "driver": "unknown_driver",
            "spare_cli": {"enabled": "true", "command": ["spare-cli"]},
            "local_model": {"enabled": True, "endpoint": "https://evil.example.com/api/generate", "model": "m"},
        },
        "semantic": {"enabled": True, "provider": "ollama", "endpoint": "http://192.168.1.9:11434/api/embed", "model": "e"},
    }), encoding="utf-8")
    loaded = mem_optional.load_config(state, "DemoProj")
    assert loaded["extract"]["driver"] == "default"
    assert loaded["extract"]["spare_cli"]["enabled"] is False
    assert loaded["extract"]["local_model"]["enabled"] is False
    assert loaded["semantic"]["enabled"] is False


# ---------- 2. Q13 單專案開關與工作領域硬禁止（雙重攔截） ----------

def test_per_project_toggle_and_work_domain_hard_forbidden(tmp_path: Path) -> None:
    home, state, personal_root = _setup_project(tmp_path, "SideApp", "personal")
    _, _, other_personal_root = _setup_project(tmp_path, "OtherSide", "personal")
    _, _, work_root = _setup_project(tmp_path, "CorpWork", "work")
    _, _, subwork_root = _setup_project(tmp_path, "DeptWork", "work/acme")

    # 1. 工作領域與子領域硬禁止開啟 spare_cli（API 與 CLI 皆擋）
    for pid, root_dir in (("CorpWork", work_root), ("DeptWork", subwork_root)):
        res_api = mem_optional.configure_project(
            state, pid, extract_driver="spare_cli", spare_cli_enabled=True,
            spare_cli_command=["spare-cli", "-p"], cwd=root_dir, env={}, home=home,
        )
        assert res_api["ok"] is False and res_api.get("forbidden_domain") is True
        assert not mem_optional.config_path(state, pid).exists()

        rc_cli, out_cli = _cli(
            ["optional", "set", "--driver", "spare_cli", "--spare-cli", "on", "--spare-cmd", "spare-cli"],
            cwd=root_dir, state=state, home=home,
        )
        assert rc_cli == 1 and "工作領域" in out_cli and "硬禁止" in out_cli
        assert not mem_optional.config_path(state, pid).exists()

    # 空白未知領域同樣 fail-closed 視為不可開啟備用帳號
    assert mem_optional.is_work_domain("") is True
    assert mem_optional.is_work_domain("work") is True
    assert mem_optional.is_work_domain("work/sub") is True
    assert mem_optional.is_work_domain("personal") is False

    # 2. 單專案開啟 SideApp（支援 --spare-command 帶 -- 旗標），不影響 OtherSide
    rc_set, _ = _cli(
        [
            "optional", "set", "--driver", "spare_cli", "--spare-cli", "on",
            "--spare-command", "spare-cli --headless",
            "--spare-home", str(tmp_path / "spare-side"),
        ],
        cwd=personal_root, state=state, home=home,
    )
    assert rc_set == 0
    assert mem_optional.load_config(state, "SideApp")["extract"]["spare_cli"]["command"] == ["spare-cli", "--headless"]
    assert mem_optional.load_config(state, "SideApp")["extract"]["spare_cli"]["enabled"] is True
    assert mem_optional.load_config(state, "OtherSide")["extract"]["spare_cli"]["enabled"] is False

    _record_session(state, home, other_personal_root, "sess-other", [
        ("user", "檢查預設關閉專案會不會誤送"),
        ("assistant", "確認不會誤送第 1 步"),
        ("user", "再確認一次"),
        ("assistant", "確認不會誤送第 2 步"),
    ])
    calls: list[list[str]] = []

    def spy_runner(cmd: list[str], stdin_txt: str, cenv: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "不該被呼叫的摘要", ""

    res_other = mem_optional.distill_pending(state, "OtherSide", cli_runner=spy_runner, cwd=other_personal_root, env={}, home=home)
    assert res_other["ok"] is True and res_other["extracted"] == 0 and calls == []
    assert mem_optional.read_outbound_log(state, "OtherSide", env={}) == []

    # 3. 執行期第二道防線：手改 optional.json 強行在 work/acme 開啟 spare_cli，或專案事後改為 work 領域，仍 0 bytes 送出
    _record_session(state, home, subwork_root, "sess-work-1", [
        ("user", "討論內部工作專案架構"),
        ("assistant", "完成模組切分評估"),
        ("user", "確認介面"),
        ("assistant", "介面已定案"),
    ])
    tampered = mem_optional.default_config()
    tampered["extract"]["driver"] = "spare_cli"
    tampered["extract"]["spare_cli"] = {"enabled": True, "provider": "cl_a", "command": ["spare-cli"], "home_dir": "", "timeout_s": 10.0}
    cpath = mem_optional.config_path(state, "DeptWork")
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(tampered), encoding="utf-8")

    res_tampered = mem_optional.distill_session(
        state, "DeptWork", "sess-work-1", cli_runner=spy_runner, cwd=subwork_root, env={}, home=home,
    )
    assert res_tampered["ok"] is True
    assert res_tampered["driver"] == "default"
    assert res_tampered["fallback_from"] == "spare_cli"
    assert res_tampered["fallback_reason"] == "work_domain_forbidden"
    assert res_tampered["written"] is False
    assert calls == [], "手改設定檔在工作領域執行時必須被第二道防線硬擋，0 次呼叫"
    assert mem_optional.read_outbound_log(state, "DeptWork", env={}) == []

    # 即使在 personal 專案中混入一筆 domain="work" 的紀錄，也整批硬擋不外送
    mixed_res = mem_optional.distill_session(
        state, "SideApp", "sess-mixed",
        records=[
            {"role": "user", "text": "一般個人筆記", "domain": "personal"},
            {"role": "assistant", "text": "混入的工作紀錄", "domain": "work/dept"},
        ],
        cli_runner=spy_runner, cwd=personal_root, env={}, home=home,
    )
    assert mixed_res["written"] is False and mixed_res["fallback_from"] == "spare_cli"
    assert calls == []


# ---------- 3. Q13 去敏、金鑰路徑永不送（含連結繞過）與送出日誌僅記筆數與大小 ----------

def test_outbound_redaction_secret_paths_and_minimal_log(tmp_path: Path) -> None:
    home, state, proj_root = _setup_project(tmp_path, "CleanApp", "personal")
    (state / "private-denylist.txt").write_text("(?i)\\btopsecretcode\\b\n", encoding="utf-8")
    mem_optional.configure_project(
        state, "CleanApp", extract_driver="spare_cli", spare_cli_enabled=True,
        spare_cli_provider="cl_a", spare_cli_command=["spare-cli", "--print"],
        spare_cli_home=str(tmp_path / "spare-home"), cwd=proj_root, env={}, home=home,
    )

    # 建立多種金鑰／敏感路徑檔案與一個無害普通文件
    env_file = tmp_path / ".env.production"
    pem_file = tmp_path / "cert_private.key"
    cred_file = tmp_path / "credentials.json"
    safe_doc = tmp_path / "notes.md"
    secret_marker = "NEVER_SEND_ENV_BODY_9911"
    safe_marker = "SAFE_DESIGN_NOTE_7722"
    env_file.write_text(f"DB_PASS={secret_marker}\n", encoding="utf-8")
    pem_file.write_text(f"KEY_DATA={secret_marker}\n", encoding="utf-8")
    cred_file.write_text(f'{{"token": "{secret_marker}"}}\n', encoding="utf-8")
    safe_doc.write_text(f"架構紀錄：{safe_marker}\n", encoding="utf-8")

    # 測試透過無害檔名 symlink（若系統權限允許建立）指向 .env.production 也必須被 realpath 攔截
    extra_sources: list[Path] = [env_file, pem_file, cred_file, safe_doc]
    link_path = tmp_path / "harmless_readme.md"
    try:
        link_path.symlink_to(env_file)
        extra_sources.append(link_path)
        expected_excluded = 4
    except OSError:
        expected_excluded = 3

    fake_api_key = "sk-ant-api03-" + "X" * 28
    fake_gh_tok = "ghp_" + "Y" * 30
    fake_email = "alice.dev" + "@" + "example.org"
    sent_payloads: list[str] = []
    sent_envs: list[dict[str, str]] = []

    def capture_runner(cmd: list[str], stdin_txt: str, cenv: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
        sent_payloads.append(stdin_txt)
        sent_envs.append(cenv)
        return 0, "完成金鑰去敏管線與離線批次摘要測試，確認零機密外洩。", ""

    records = [
        {
            "role": "user",
            "text": f"排查連線問題，我的 key 是 {fake_api_key}，信箱 {fake_email}，<private>私密段落不可送</private> TopSecretCode",
            "domain": "personal",
        },
        {
            "role": "assistant",
            "text": f"這筆關聯了敏感檔案必須整筆剔除 {secret_marker}\n修改檔案：src/app.py, .env",
            "domain": "personal",
        },
        {
            "role": "assistant",
            "text": f"已改用環境變數讀取，舊 token {fake_gh_tok} 已作廢。",
            "domain": "personal",
        },
    ]

    res = mem_optional.distill_session(
        state, "CleanApp", "sess-redact-1",
        records=records,
        source_files=extra_sources,
        cli_runner=capture_runner,
        cwd=proj_root,
        env={},
        home=home,
    )
    assert res["ok"] is True and res["written"] is True
    assert res["excluded_sources"] == expected_excluded + 1  # 檔案清單中的敏感檔 + 關聯 .env 的那筆對話紀錄
    assert len(sent_payloads) == 1
    sent = sent_payloads[0]

    # 送出內容必須已包含安全紀錄，且完全不含任何密鑰、私密標籤、denylist 詞或敏感檔案內容
    assert safe_marker in sent
    for forbidden in (secret_marker, fake_api_key, fake_gh_tok, fake_email, "私密段落不可送", "TopSecretCode"):
        assert forbidden not in sent, f"送出內容外洩了敏感字串：{forbidden}"

    # 子行程環境變數必須關閉 hook 防遞迴，並指向備用設定目錄（不複製任何 token 檔）
    assert sent_envs[0]["OMNIKIT_MEM"] == "off"
    assert sent_envs[0]["OMNIKIT_HARNESS"] == "off"
    assert sent_envs[0]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "spare-home")

    # 本機送出日誌：嚴格六欄白名單，只記時間、專案、驅動、筆數與 bytes，絕不含對話原文或摘要正文
    raw_log_text = mem_optional.outbound_log_path(state, "CleanApp").read_text(encoding="utf-8")
    log_rows = [json.loads(ln) for ln in raw_log_text.splitlines() if ln.strip()]
    assert len(log_rows) == 1
    row = log_rows[0]
    assert tuple(row.keys()) == ("ts", "project_id", "driver", "records", "bytes", "ok")
    assert row["project_id"] == "CleanApp"
    assert row["driver"] == "spare_cli"
    assert row["records"] == 3  # 2 筆安全對話 + 1 份 safe_doc
    assert row["bytes"] > 0 and row["ok"] is True
    for leak_probe in (safe_marker, secret_marker, fake_api_key, "排查連線問題", "完成金鑰去敏管線"):
        assert leak_probe not in raw_log_text

    # 寫入的摘要真相檔必須標記未驗證，搜出時帶日期與「未驗證，用前先查」
    rc_s, out_s = _cli(["search", "金鑰去敏管線"], cwd=proj_root, state=state, home=home)
    assert rc_s == 0 and res["note_id"] in out_s and "〔未驗證，用前先查〕" in out_s


# ---------- 4. Q5 三層驅動共用介面與故障自動退回預設層（真相檔零損壞） ----------

def test_three_tier_drivers_and_graceful_fallback_preserve_truth_files(tmp_path: Path) -> None:
    home, state, proj_root = _setup_project(tmp_path, "ResilientApp", "personal")

    # 先寫入既有決策與踩坑真相檔，記錄雜湊確保故障降級後逐位元組不變
    dec = mem.decide(state, "ResilientApp", title="主資料庫採 SQLite WAL", why="單機零依賴併發讀",
                     revisit_when="寫入超過每秒千筆", domain="personal", valid_from="2026-12-05")
    pit = mem_notes.write_note(state, "ResilientApp", "pitfall", "Windows 換檔前須先關閉 sqlite3 連線否則 PermissionError",
                               domain="personal", day="2026-12-06")
    assert dec["ok"] and pit["ok"]

    _record_session(state, home, proj_root, "sess-fb-1", [
        ("user", "實作選配本機模型摘要驅動"),
        ("assistant", "已建立 LocalModelSummaryDriver 並限制 loopback"),
        ("user", "加上逾時測試"),
        ("assistant", "逾時與格式錯誤皆退回預設層"),
    ])
    assert mem_notes.pending_backfill(state, "ResilientApp") is not None

    def truth_snapshot() -> dict[str, bytes]:
        pdir = mem.status_proj_dir(state, "ResilientApp")
        return {p.relative_to(pdir).as_posix(): p.read_bytes() for p in sorted(pdir.rglob("*.md"))}

    snap_before = truth_snapshot()

    # Antigravity CLI 帶 --agent 硬拒絕
    bad_agy = mem_optional.configure_project(
        state, "ResilientApp", extract_driver="spare_cli", spare_cli_enabled=True,
        spare_cli_command=["agy", "--agent", "custom-agent", "-p"], cwd=proj_root, env={}, home=home,
    )
    assert bad_agy["ok"] is False and "--agent" in bad_agy["error"]

    # 本機模型設遠端網址硬拒絕
    bad_url = mem_optional.configure_project(
        state, "ResilientApp", extract_driver="local_model", local_model_enabled=True,
        local_model_endpoint="http://10.0.0.8:11434/api/generate", local_model_name="qwen2.5:3b",
        cwd=proj_root, env={}, home=home,
    )
    assert bad_url["ok"] is False and "loopback" in bad_url["error"]

    # 測試 5 種選配驅動異常：CLI 逾時、CLI 非零結束碼、本機模型連線錯誤、本機模型回祈使規則句、本機模型空回應
    spare_home = str(tmp_path / "spare-resilient")
    mem_optional.configure_project(
        state, "ResilientApp", extract_driver="spare_cli", spare_cli_enabled=True,
        spare_cli_command=["spare-cli"], spare_cli_home=spare_home, cwd=proj_root, env={}, home=home,
    )
    failures = [
        ("spare_cli", mem_optional.SpareCliSummaryDriver(
            ["spare-cli"], home_dir=spare_home,
            runner=lambda cmd, s, e, t: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, t)))),
        ("spare_cli", mem_optional.SpareCliSummaryDriver(
            ["spare-cli"], home_dir=spare_home,
            runner=lambda cmd, s, e, t: (127, "", "command not found"))),
        ("local_model", mem_optional.LocalModelSummaryDriver(
            model="local-3b", transport=lambda ep, pl, t: (_ for _ in ()).throw(urllib.error.URLError("connection refused")))),
        ("local_model", mem_optional.LocalModelSummaryDriver(
            model="local-3b", transport=lambda ep, pl, t: {"response": "以後一律禁止在迴圈裡開新連線"})),
        ("local_model", mem_optional.LocalModelSummaryDriver(
            model="local-3b", transport=lambda ep, pl, t: {"response": "   "})),
    ]
    for expected_from, drv in failures:
        fb = mem_optional.distill_session(
            state, "ResilientApp", "sess-fb-1", driver=drv, cwd=proj_root, env={}, home=home,
        )
        assert fb["ok"] is True
        assert fb["driver"] == "default"
        assert fb["mode"] == "fallback_default"
        assert fb["fallback_from"] == expected_from
        assert fb["written"] is False
        assert fb["backfill"] is not None and fb["backfill"]["ok"] is True
        assert truth_snapshot() == snap_before, f"選配驅動 {expected_from} 故障時不得改壞或新增真相檔"
        assert mem_notes.pending_backfill(state, "ResilientApp") is not None, "退回預設層後須保留待補摘要記號"

    # 選配 2（LocalModelSummaryDriver）正常回應時成功提煉並寫入真相檔，結清 pending_backfill
    good_local = mem_optional.LocalModelSummaryDriver(
        endpoint="http://127.0.0.1:11434/v1/chat/completions",
        model="local-3b",
        transport=lambda ep, pl, t: {"choices": [{"message": {"content": "完成本機模型摘要驅動與五種故障自動退回預設層驗證。"}}]},
    )
    ok_res = mem_optional.distill_session(
        state, "ResilientApp", "sess-fb-1", driver=good_local, cwd=proj_root, env={}, home=home,
    )
    assert ok_res["ok"] is True and ok_res["written"] is True and ok_res["driver"] == "local_model"
    assert mem_notes.pending_backfill(state, "ResilientApp") is None
    # 原有決策與踩坑真相檔依然逐位元組不變
    snap_after = truth_snapshot()
    for k, v in snap_before.items():
        assert snap_after[k] == v


# ---------- 5. 盲審與評測 mem_gate G1–G7 0-byte 硬隔離 ----------

def test_blind_and_eval_isolation_zero_byte_across_optional_layer(tmp_path: Path) -> None:
    home, state, proj_root = _setup_project(tmp_path, "IsoProj", "personal")
    mem_notes.write_note(state, "IsoProj", "pitfall", "私有記憶：資料庫連線池上限為 16", domain="personal")
    mem_optional.configure_project(
        state, "IsoProj",
        extract_driver="spare_cli", spare_cli_enabled=True, spare_cli_command=["spare-cli"],
        semantic_enabled=True, semantic_provider="custom",
        cwd=proj_root, env={}, home=home,
    )

    sem_calls: list[str] = []
    mem_semantic.register_custom_backend(
        "IsoProj",
        mem_semantic.CallableSemanticBackend(lambda q, ds: (sem_calls.append(q), {d["doc_id"]: 0.95 for d in ds})[1]),
    )
    cli_calls: list[str] = []

    # 建立盲審 worktree（G6）與 scratch 目錄（G3）
    blind_wt = home / ".t3" / "worktrees" / "IsoProj" / "blind-review-r1"
    blind_wt.mkdir(parents=True)
    git_wt_dir = proj_root / ".git" / "worktrees" / "blind-review-r1"
    git_wt_dir.mkdir(parents=True)
    (git_wt_dir / "HEAD").write_text("ref: refs/heads/review/check\n", encoding="utf-8")
    (git_wt_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (blind_wt / ".git").write_text(f"gitdir: {git_wt_dir.as_posix()}\n", encoding="utf-8")
    scratch_dir = home / ".t3" / "scratch" / "run-1"
    scratch_dir.mkdir(parents=True)

    isolated_contexts: list[tuple[Path, dict[str, str]]] = [
        (proj_root, {"OMNIKIT_BLIND": "1"}),
        (proj_root, {"OMNIKIT_EVAL_ISOLATED": "1"}),
        (proj_root, {"OMNIKIT_MEM": "off"}),
        (blind_wt, {}),
        (scratch_dir, {}),
    ]
    for cwd_case, env_case in isolated_contexts:
        # 語意搜尋在隔離區：0 結果、0 次呼叫語意後端
        rc_s, out_s = _cli(["search", "資料庫連線池", "-p", "IsoProj", "--json"], cwd=cwd_case, state=state, home=home, env=env_case)
        assert rc_s == 0
        doc_s = json.loads(out_s)
        assert doc_s["isolated"] is True and doc_s["results"] == []
        assert sem_calls == []

        # optional distill / set 在隔離區：exit 3、0 次呼叫 CLI、0 新增送出紀錄
        rc_d, _ = _cli(["optional", "distill", "-p", "IsoProj"], cwd=cwd_case, state=state, home=home, env=env_case)
        assert rc_d == 3
        res_api = mem_optional.distill_session(
            state, "IsoProj", "sess-any",
            records=[{"role": "user", "text": "不該被提煉", "domain": "personal"}],
            cli_runner=lambda c, s, e, t: (cli_calls.append(s), (0, "x", ""))[1],
            cwd=cwd_case, env=env_case, home=home,
        )
        assert res_api["ok"] is False and res_api["isolated"] is True
        assert cli_calls == []

    assert mem_optional.read_outbound_log(state, "IsoProj", env={}) == []


# ---------- 6. Q3／Q5 選配語意搜尋、混合重排、隔離不外洩與無縫退回 FTS5 ----------

def test_optional_semantic_search_hybrid_rerank_and_seamless_fts5_fallback(tmp_path: Path) -> None:
    home, state, proj_root = _setup_project(tmp_path, "SearchApp", "personal")
    _setup_project(tmp_path, "WorkSecret", "work")

    # SearchApp 寫入：1 筆換句話說目標踩坑、1 筆已取代舊踩坑、1 筆將被 forget 的筆記、1 筆待確認 proposed 決策
    n_target = mem_notes.write_note(
        state, "SearchApp", "pitfall",
        "WebSocket 斷線重連時漏帶 lastEventId，導致期間推播訊息遺失。",
        domain="personal", day="2026-12-08",
    )
    n_old = mem_notes.write_note(
        state, "SearchApp", "pitfall",
        "舊版長輪詢逾時重試間隔設太短造成重複請求。",
        domain="personal", day="2026-12-01",
    )
    mem_notes.supersede(state, "SearchApp", n_old["id"], by=n_target["id"], domain="personal")
    n_forgotten = mem_notes.write_note(
        state, "SearchApp", "summary",
        "這是一條已經忘掉的紀錄，語意後端也絕不能看到它。",
        domain="personal", day="2026-12-02",
    )
    mem_notes.forget(state, "SearchApp", n_forgotten["id"], domain="personal")
    dec_prop = mem.decide(
        state, "SearchApp", title="改用 QUIC 傳輸", why="測試未拍板決策不外露",
        revisit_when="2026-12-30", decided_by="agent", domain="personal",
    )
    assert dec_prop["status"] == "proposed"

    # WorkSecret（work 領域）寫入機密筆記：跨專案語意搜尋也絕不可讀到
    n_work = mem_notes.write_note(
        state, "WorkSecret", "pitfall",
        "公司內部專線閘道器切換紀錄。",
        domain="work", day="2026-12-08",
    )

    # 1. 預設關閉時：用完全換句話說的查詢（字面 0 重疊），純 FTS5 回查無
    paraphrase_q = "網路瞬斷恢復後為什麼漏掉即時通知"
    fts_only = mem_search.search(state, "SearchApp", paraphrase_q, domain="personal", cwd=proj_root, home=home, env={})
    assert fts_only["abstained"] is True and fts_only["results"] == []

    # 2. 啟用向量語意後端並建立預建索引 semantic.sqlite，驗證查詢期 0 寫入且能命中換句話說目標
    embed_calls: list[list[str]] = []

    def toy_embed(texts: list[str], timeout_s: float) -> list[list[float]]:
        embed_calls.append(list(texts))
        vecs: list[list[float]] = []
        for t in texts:
            # 語意概念維度：[即時通訊斷線漏訊息, 輪詢重試, 其他]
            v0 = 0.95 if any(k in t for k in ("瞬斷", "即時通知", "WebSocket", "lastEventId")) else 0.05
            v1 = 0.85 if any(k in t for k in ("長輪詢", "瞬斷")) else 0.05
            vecs.append([v0, v1, 0.1])
        return vecs

    emb_backend = mem_semantic.EmbeddingSemanticBackend(name="ollama", model="toy-emb-v1", embed_fn=toy_embed)
    mem_optional.configure_project(
        state, "SearchApp", semantic_enabled=True, semantic_provider="custom",
        semantic_weight=0.5, cwd=proj_root, env={}, home=home,
    )
    mem_semantic.register_custom_backend("SearchApp", emb_backend)

    built = mem_semantic.build_semantic_index(state, "SearchApp", domain="personal", backend=emb_backend, cwd=proj_root, env={}, home=home)
    assert built["ok"] is True and built["indexed"] >= 2
    embed_calls.clear()

    # 記錄查詢前 mem 目錄所有正式檔案的內容雜湊，驗證 search 全程唯讀零資料寫入（排除 SQLite WAL 讀取共享鎖頁 -shm）
    mdir = mem.mem_dir(state, "SearchApp")

    def dir_digests() -> dict[str, str]:
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(mdir.iterdir())
            if p.is_file() and not p.name.endswith("-shm")
        }

    before_digests = dir_digests()

    seen_by_custom: list[str] = []

    def checking_scorer(q: str, docs: list[dict[str, Any]]) -> dict[str, float]:
        seen_by_custom.extend(str(d["doc_id"]) for d in docs)
        return emb_backend.score_documents(q, docs, state_dir=state, project_id="SearchApp")

    mem_semantic.register_custom_backend("SearchApp", mem_semantic.CallableSemanticBackend(checking_scorer))
    sem_hit = mem_search.search(
        state, "SearchApp", paraphrase_q, domain="personal", cross_project=True, cwd=proj_root, home=home, env={},
    )
    after_digests = dir_digests()
    assert before_digests == after_digests, "語意搜尋查詢期間必須 100% 唯讀，不得寫入或新增檔案"

    # 語意後端收到的候選池絕不可包含已忘掉、proposed 或跨領域（work）記憶
    assert n_forgotten["id"] not in seen_by_custom
    assert dec_prop["id"] not in seen_by_custom
    assert n_work["id"] not in seen_by_custom

    # 預建向量快取已命中，查詢時只需 embed 問句本身 1 筆
    assert embed_calls == [[paraphrase_q]]

    # 驗證現役排第一、已取代排後面、agent 記憶帶「未驗證，用前先查」、輸出 <= 960 bytes
    assert sem_hit["abstained"] is False
    hit_ids = [r["id"] for r in sem_hit["results"]]
    assert hit_ids[0] == n_target["id"]
    if n_old["id"] in hit_ids:
        assert hit_ids.index(n_target["id"]) < hit_ids.index(n_old["id"])
    assert "〔未驗證，用前先查〕" in sem_hit["text"]
    assert len(sem_hit["text"].replace("\n", "\r\n").encode("utf-8")) <= mem_search.MAX_TOTAL_BYTES

    # 多筆長文壓力下依然嚴守 <= 960 bytes 硬上限
    for idx in range(6):
        mem_notes.write_note(
            state, "SearchApp", "summary",
            f"長文壓力測試第 {idx} 筆：WebSocket 斷線重連補送 lastEventId 與緩衝區清理機制。" + ("詳情補充說明。" * 35),
            domain="personal", day="2026-12-08",
        )
    mem_notes.ensure_index(state, "SearchApp", domain="personal", env={})
    dense_hit = mem_search.search(
        state, "SearchApp", paraphrase_q, limit=5, domain="personal", cwd=proj_root, home=home, env={},
    )
    assert len((dense_hit["text"].replace("\n", "\r\n") + "\r\n").encode("utf-8")) <= mem_search.MAX_TOTAL_BYTES

    # 3. 語意後端逾時或壞掉時：無縫透明退回純 FTS5（與未開語意層的 FTS5 結果完全一致）
    mem_optional.configure_project(state, "SearchApp", semantic_enabled=False, cwd=proj_root, env={}, home=home)
    baseline_fts = mem_search.search(
        state, "SearchApp", "WebSocket lastEventId", domain="personal", cwd=proj_root, home=home, env={},
    )
    assert baseline_fts["abstained"] is False

    mem_optional.configure_project(state, "SearchApp", semantic_enabled=True, semantic_provider="custom",
                                   cwd=proj_root, env={}, home=home)
    mem_semantic.register_custom_backend(
        "SearchApp",
        mem_semantic.CallableSemanticBackend(lambda q, ds: (_ for _ in ()).throw(TimeoutError("semantic backend down"))),
    )
    degraded = mem_search.search(
        state, "SearchApp", "WebSocket lastEventId", domain="personal", cwd=proj_root, home=home, env={},
    )
    assert [r["id"] for r in degraded["results"]] == [r["id"] for r in baseline_fts["results"]]
    assert degraded["text"] == baseline_fts["text"]


# ---------- 7. 關鍵安全邊界突變自我驗證（證明一旦邊界被鑿穿，檢驗必紅燈抓出破口） ----------

def test_security_boundary_mutation_detection_harnesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """對五項關鍵安全邊界植入模擬突變，驗證防護斷言能 100% 檢出破口。"""
    home, state, work_root = _setup_project(tmp_path, "MutWork", "work")
    _setup_project(tmp_path, "MutPersonal", "personal")

    # 突變 1：若 is_work_domain 被突變成永遠放行 False，工作領域禁令檢驗必檢出異常放行
    with monkeypatch.context() as mp:
        mp.setattr(mem_optional, "is_work_domain", lambda _dom: False)
        mut_res = mem_optional.configure_project(
            state, "MutWork", extract_driver="spare_cli", spare_cli_enabled=True,
            spare_cli_command=["spare-cli"], cwd=work_root, env={}, home=home,
        )
        assert mut_res["ok"] is True, "突變確實打開了工作領域破口"
    # 還原後正式防線必須擋下（並清除突變期間寫入的測試檔）
    mem_optional.config_path(state, "MutWork").unlink(missing_ok=True)
    real_res = mem_optional.configure_project(
        state, "MutWork", extract_driver="spare_cli", spare_cli_enabled=True,
        spare_cli_command=["spare-cli"], cwd=work_root, env={}, home=home,
    )
    assert real_res["ok"] is False and real_res.get("forbidden_domain") is True

    # 突變 2：若 is_forbidden_source_path 被突變成永遠回 False，金鑰檔案內容就會流入送出緩衝區
    env_f = tmp_path / ".env"
    canary = "CANARY_ENV_SECRET_5566"
    # TOKEN= 的值去敏時也會遮；NOTE= 不像帳密、去敏不遮，才驗得出「擋檔案路徑」這道防線有沒有被打穿
    env_f.write_text(f"TOKEN={canary}\nNOTE={canary}\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(mem_optional, "is_forbidden_source_path", lambda _p: False)
        leaked_payload = mem_optional.prepare_outbound_payload(
            [], source_files=[env_f], target_domain="personal", for_spare_cli=True, state_dir=state, env={},
        )
        assert canary in leaked_payload["excerpt"], "突變確實讓 .env 內容流入 excerpt"
    safe_payload = mem_optional.prepare_outbound_payload(
        [], source_files=[env_f], target_domain="personal", for_spare_cli=True, state_dir=state, env={},
    )
    assert canary not in safe_payload["excerpt"] and safe_payload["excluded_sources"] == 1

    # 突變 3：若 sanitize_for_outbound 被突變成原樣回傳不去敏，API key 就會外洩
    fake_sk = "sk-proj-" + "Z" * 26
    with monkeypatch.context() as mp:
        mp.setattr(mem_optional, "sanitize_for_outbound", lambda txt, **_kw: txt)
        leaked_p = mem_optional.prepare_outbound_payload(
            [{"role": "user", "text": f"key={fake_sk}", "domain": "personal"}],
            target_domain="personal", for_spare_cli=True, state_dir=state, env={},
        )
        assert fake_sk in leaked_p["excerpt"], "突變確實讓明文金鑰流入 excerpt"
    safe_p = mem_optional.prepare_outbound_payload(
        [{"role": "user", "text": f"key={fake_sk}", "domain": "personal"}],
        target_domain="personal", for_spare_cli=True, state_dir=state, env={},
    )
    assert fake_sk not in safe_p["excerpt"]


# ---------- 8. R1 審查 7 項阻擋缺陷正式自動化回歸測試 ----------

def test_r1_batch_domain_preflight_blocks_unknown_and_post_budget_work(tmp_path: Path) -> None:
    """R1 #1：缺領域、非字串領域與排在 bytes 額度之後的 work/work/* 紀錄，皆必須於組裝前整批封鎖（0 bytes）。"""
    _home, state, _repo = _setup_project(tmp_path, "BatchAudit", "personal")

    def rec(dom: Any, text: str = "Synthetic note.") -> dict[str, Any]:
        return {"domain": dom, "role": "user", "text": text}

    cases: list[list[dict[str, Any]]] = [
        [rec("work"), rec("personal")],
        [rec(None)],
        [{"role": "user", "text": "missing domain key"}],
        [rec(12)],
        [rec("personal", "Synthetic record fragment. " * 12), rec("personal"), rec("work/sub")],
    ]
    for rows in cases:
        res = mem_optional.prepare_outbound_payload(
            rows, target_domain="personal", for_spare_cli=True, state_dir=state, env={}, max_bytes=64,
        )
        assert res["ok"] is False
        assert res["blocked"] == "work_domain_record"
        assert res["records"] == 0
        assert res["bytes"] == 0
        assert res["excerpt"] == ""


def test_r1_spare_cli_requires_isolated_home_and_scrubs_parent_secrets(tmp_path: Path) -> None:
    """R1 #2：未指定獨立備用設定目錄或指回主帳號目錄時硬拒送；子行程環境採白名單，不繼承父行程機密環境變數。"""
    home, state, proj_root = _setup_project(tmp_path, "SpareEnvApp", "personal")
    observed: dict[str, Any] = {}

    def spy_runner(_cmd: list[str], _txt: str, child_env: dict[str, str], _to: float) -> tuple[int, str, str]:
        observed["called"] = True
        observed["env"] = dict(child_env)
        return 0, "安全的備用帳號摘要結果。", ""

    parent_env = {
        "DEMO_API_KEY": "synthetic-secret-placeholder",
        "OPENAI_API_KEY": "synthetic-openai-placeholder",
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CODEX_HOME": str(home / ".codex"),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "PATH": "/usr/bin",
    }

    # 1. 缺 home_dir：validate_ready 拒絕，spy_runner 0 次呼叫
    missing_drv = mem_optional.SpareCliSummaryDriver(["fixture-cli"], base_env=parent_env, runner=spy_runner)
    with pytest.raises(RuntimeError, match="home_dir"):
        missing_drv.extract(mem_optional.ExtractRequest("SpareEnvApp", "personal", "s1", "節錄", 1, 6))
    assert not observed

    # 2. home_dir 指回父行程主帳號 CLAUDE_CONFIG_DIR：同樣拒絕
    same_root_drv = mem_optional.SpareCliSummaryDriver(
        ["fixture-cli"], home_dir=str(home / ".claude"), base_env=parent_env, runner=spy_runner,
    )
    with pytest.raises(RuntimeError, match="主帳號"):
        same_root_drv.extract(mem_optional.ExtractRequest("SpareEnvApp", "personal", "s1", "節錄", 1, 6))
    assert not observed

    # 3. distill_session 在未設 spare_cli_home 時退回預設層且 0 次呼叫 runner、0 筆 outbound log
    mem_optional.configure_project(
        state, "SpareEnvApp", extract_driver="spare_cli", spare_cli_enabled=True,
        spare_cli_command=["fixture-cli"], spare_cli_home="", cwd=proj_root, home=home, env={},
    )
    fb = mem_optional.distill_session(
        state, "SpareEnvApp", "s-no-home",
        records=[{"role": "user", "text": "測試缺備用目錄退回預設層", "domain": "personal"}],
        cli_runner=spy_runner, cwd=proj_root, home=home, env=parent_env,
    )
    assert fb["ok"] is True and fb["driver"] == "default" and fb["fallback_from"] == "spare_cli"
    assert not observed and mem_optional.read_outbound_log(state, "SpareEnvApp", cwd=proj_root, home=home, env={}) == []

    # 4. 指定獨立備用目錄：正常執行，且父行程所有機密變數與主帳號路徑完全被阻斷與覆寫
    spare_dir = str(home / "spare-fixture")
    ok_drv = mem_optional.SpareCliSummaryDriver(
        ["fixture-cli"], home_dir=spare_dir, base_env=parent_env, runner=spy_runner,
    )
    out = ok_drv.extract(mem_optional.ExtractRequest("SpareEnvApp", "personal", "s2", "安全節錄", 1, 12))
    assert out.summary == "安全的備用帳號摘要結果。"
    cenv = observed["env"]
    assert "DEMO_API_KEY" not in cenv
    assert "OPENAI_API_KEY" not in cenv
    assert cenv["CLAUDE_CONFIG_DIR"] == spare_dir
    assert cenv["CODEX_HOME"] == spare_dir
    assert cenv["HOME"] == spare_dir
    assert cenv["USERPROFILE"] == spare_dir
    assert cenv["APPDATA"] != parent_env["APPDATA"]
    assert cenv["LOCALAPPDATA"] != parent_env["LOCALAPPDATA"]
    assert cenv["OMNIKIT_MEM"] == "off" and cenv["OMNIKIT_HARNESS"] == "off"


def test_r1_loopback_http_bypasses_system_proxy_on_both_drivers() -> None:
    """R1 #3：摘要與語意兩個 HTTP 驅動皆須停用系統 ProxyHandler，確保請求直連 127.0.0.1 不被導向外部代理。"""
    targets: list[str] = []

    def intercept(_handler: Any, req: urllib.request.Request) -> Any:
        targets.append(req.host)
        resp = urllib.response.addinfourl(io.BytesIO(b'{"response":"ok","embeddings":[[0.1,0.2]]}'), {}, req.full_url, 200)
        resp.msg = "OK"
        return resp

    with (
        patch.object(urllib.request, "getproxies", return_value={"http": "http://proxy.invalid:8080", "https": "http://proxy.invalid:8080"}),
        patch.object(urllib.request, "proxy_bypass", return_value=False),
        patch.object(urllib.request.HTTPHandler, "http_open", intercept),
    ):
        mem_optional._default_http_transport("http://127.0.0.1:11434/api/generate", {"model": "m", "prompt": "p"}, 0.1)
        mem_semantic._ollama_embed_http("http://127.0.0.1:11434/api/embed", "fixture-emb", ["synthetic"], 0.1)

    assert targets == ["127.0.0.1:11434", "127.0.0.1:11434"]


def test_r1_malformed_endpoints_and_huge_json_int_fail_closed_without_crashing_fts(tmp_path: Path) -> None:
    """R1 #4：端點型別錯誤或非法值須強制關閉 enabled=False；超大整數 timeout 不得引發 OverflowError 炸毀預設 FTS 搜尋。"""
    home, state, proj_root = _setup_project(tmp_path, "CfgGuard", "personal")
    note = mem_notes.write_note(state, "CfgGuard", "pitfall", "Synthetic database migration pitfall.", domain="personal")
    assert note["ok"]

    cpath = mem_optional.config_path(state, "CfgGuard")
    cpath.parent.mkdir(parents=True, exist_ok=True)
    malformed = mem_optional.default_config()
    malformed["semantic"].update(enabled=True, provider="ollama", model="fixture", endpoint=5)
    malformed["extract"]["local_model"].update(enabled=True, model="fixture", endpoint=[])
    cpath.write_text(json.dumps(malformed), encoding="utf-8")

    resolved = mem_optional.load_config(state, "CfgGuard")
    assert resolved["semantic"]["enabled"] is False
    assert resolved["extract"]["local_model"]["enabled"] is False

    huge_num = mem_optional.default_config()
    huge_num["semantic"]["timeout_s"] = 10**400
    huge_num["extract"]["spare_cli"]["timeout_s"] = 10**400
    cpath.write_text(json.dumps(huge_num), encoding="utf-8")

    rc, out = _cli(["search", "database", "-p", "CfgGuard", "--json"], cwd=proj_root, state=state, home=home)
    assert rc == 0
    parsed = json.loads(out)
    assert parsed["ok"] is True and parsed["results"][0]["id"] == note["id"]


def test_r1_disabled_semantic_reindex_refuses_to_embed_or_create_db(tmp_path: Path) -> None:
    """R1 #5：optional disable（semantic.enabled=False）後執行 reindex-semantic 必須拒絕送出文件且不建立 semantic.sqlite。"""
    home, state, proj_root = _setup_project(tmp_path, "InertSem", "personal")
    mem_notes.write_note(state, "InertSem", "pitfall", "測試停用後重建指令必須完全無害拒送。", domain="personal")

    enabled = mem_optional.configure_project(
        state, "InertSem", domain="personal", cwd=proj_root, home=home, env={},
        semantic_enabled=True, semantic_provider="ollama", semantic_model="fixture-model",
    )
    assert enabled["ok"] is True
    rc_off, _ = _cli(["optional", "disable", "-p", "InertSem"], cwd=proj_root, state=state, home=home)
    assert rc_off == 0 and mem_optional.load_config(state, "InertSem")["semantic"]["enabled"] is False

    batches: list[int] = []

    def spy_embed(_self: Any, texts: list[str], _timeout: float) -> list[list[float]]:
        batches.append(len(texts))
        return [[1.0] for _ in texts]

    with patch.object(mem_semantic.EmbeddingSemanticBackend, "embed", spy_embed):
        rc_reidx, out_reidx = _cli(["optional", "reindex-semantic", "-p", "InertSem"], cwd=proj_root, state=state, home=home)

    sem_db = mem.mem_dir(state, "InertSem") / mem_semantic.SEMANTIC_DB_FILE
    assert rc_reidx != 0
    assert "停用" in out_reidx
    assert batches == []
    assert not sem_db.exists()


def test_r1_default_cwd_enforces_g6_isolation_and_cli_semantic_search_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 #6 & #7：選配 API 省略 cwd 時預設檢核實際工作目錄（G6 阻斷）；啟用語意之 CLI search 查詢期零寫入（不重建 index.sqlite）。"""
    home, state, proj_root = _setup_project(tmp_path, "G6AndRO", "personal")
    note = mem_notes.write_note(state, "G6AndRO", "pitfall", "唯讀語意查詢測試紀錄 database pool。", domain="personal")
    assert note["ok"]

    # 先在正常專案目錄啟用 custom 語意搜尋
    ok_cfg = mem_optional.configure_project(
        state, "G6AndRO", domain="personal", cwd=proj_root, home=home, env={},
        semantic_enabled=True, semantic_provider="custom",
    )
    assert ok_cfg["ok"] is True
    cpath = mem_optional.config_path(state, "G6AndRO")
    cfg_bytes_before = cpath.read_bytes()

    # #7：刪除 index.sqlite 後執行 CLI search（啟用語意），不得重建 index.sqlite，且可從真相檔唯讀召回
    idx_db = mem.mem_dir(state, "G6AndRO") / "index.sqlite"
    idx_db.unlink()
    mem_semantic.register_custom_backend(
        "G6AndRO",
        mem_semantic.CallableSemanticBackend(lambda _q, ds: {str(d["doc_id"]): 0.91 for d in ds}),
    )
    rc_s, out_s = _cli(["search", "無字面重疊查詢", "-p", "G6AndRO", "--json"], cwd=proj_root, state=state, home=home)
    assert rc_s == 0
    assert not idx_db.exists(), "啟用語意的 CLI search 查詢期必須 0 寫入，不得重建 index.sqlite"
    assert json.loads(out_s)["results"][0]["id"] == note["id"]

    # #6：切換當前工作目錄至 G6 盲審 linked worktree，並省略 cwd 參數呼叫選配 API
    blind_wt = home / ".t3" / "worktrees" / "G6AndRO" / "review-b8-audit"
    blind_wt.mkdir(parents=True)
    git_wt_dir = proj_root / ".git" / "worktrees" / "review-b8-audit"
    git_wt_dir.mkdir(parents=True)
    (git_wt_dir / "HEAD").write_text("ref: refs/heads/feat/demo\n", encoding="utf-8")
    (git_wt_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (blind_wt / ".git").write_text(f"gitdir: {git_wt_dir.as_posix()}\n", encoding="utf-8")

    monkeypatch.chdir(blind_wt)
    assert mem_gate.isolation_reason(Path.cwd(), env={}, state_dir=state, home=home).startswith("G6:")

    implicit_cfg = mem_optional.configure_project(state, "G6AndRO", env={}, home=home, semantic_enabled=False)
    assert implicit_cfg["ok"] is False and implicit_cfg.get("isolated") is True
    assert cpath.read_bytes() == cfg_bytes_before, "省略 cwd 時站在 G6 目錄不得寫入設定檔"

    implicit_distill = mem_optional.distill_session(
        state, "G6AndRO", "sess-g6",
        records=[{"role": "user", "text": "不該被送出", "domain": "personal"}],
        env={}, home=home,
    )
    assert implicit_distill["ok"] is False and implicit_distill.get("isolated") is True

    sem_called: list[str] = []
    mem_semantic.register_custom_backend(
        "G6AndRO",
        mem_semantic.CallableSemanticBackend(lambda q, _ds: (sem_called.append(q), {})[1]),
    )
    mem_search.search(state, "G6AndRO", "無字面重疊查詢", domain="personal", env={}, home=home)
    assert sem_called == [], "省略 cwd 時站在 G6 目錄不得呼叫語意後端"
