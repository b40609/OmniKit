"""Wave 2 B2：omnikit-mem 記憶核心、盲審 G1–G7 隔離矩陣、雙時序、跨三家 9 組配對與 LongMemEval 中文題庫測試。"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claim_check
import done_check
import mem
import mem_gate
import mem_hook
import sync
import t3_watch
import transcript_parser


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux CI 的 pytest tmp_path 位於 /tmp 下；將測試的 _temp_roots 隔離至 tmp_path/sys_temp，不放寬生產 G3 規則。"""
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _setup_demo_env(tmp_path: Path, project_id: str = "DemoProj", domain: str = "personal"):
    home = tmp_path / "home"
    state = tmp_path / "state"
    proj_root = tmp_path / "repos" / project_id
    (home / ".t3" / "scratch").mkdir(parents=True)
    (home / ".t3" / "worktrees" / project_id).mkdir(parents=True)
    proj_root.mkdir(parents=True)
    (proj_root / ".git").mkdir()
    (proj_root / ".git" / "worktrees").mkdir()
    (state / "cockpit").mkdir(parents=True)
    (state / "status" / project_id).mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": project_id, "path": str(proj_root), "domain": domain}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    res = mem.decide(
        state,
        project_id,
        title="採用中文 bigram 分詞",
        why="SQLite FTS5 trigram 搜 2 字中文會 0 命中",
        revisit_when="語料超過 50000 筆再評估切換",
        domain=domain,
        valid_from="2026-12-01",
    )
    assert res["ok"] is True
    return home, state, proj_root, res["id"]


def _make_linked_worktree(main_repo: Path, wt_dir: Path, name: str) -> Path:
    wt_dir.mkdir(parents=True, exist_ok=True)
    meta_dir = main_repo / ".git" / "worktrees" / name
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_dir / ".git").write_text(f"gitdir: {meta_dir.as_posix()}\n", encoding="utf-8")
    return wt_dir


def test_mem_py_physical_line_budget() -> None:
    lines = (SCRIPTS / "mem.py").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 900, f"mem.py 實體行數 {len(lines)} 超過 900 行硬上限"


def test_blind_isolation_g1_to_g7_matrix(tmp_path: Path) -> None:
    home, state, proj_root, _ = _setup_demo_env(tmp_path)

    # 1. 真實 linked worktree 在 ~/.t3/scratch/wt-omnikit-stage2 → G3 強制 0 byte
    wt_scratch = _make_linked_worktree(proj_root, home / ".t3" / "scratch" / "wt-omnikit-stage2", "wt-scratch")
    assert mem_hook.handle_start(json.dumps({"cwd": str(wt_scratch)}), env={}, state_dir=state, home=home) == ""

    # 2. 大寫版 scratch 路徑（Windows 大小寫無關）→ G3 0 byte
    upper_scratch = str(wt_scratch).upper()
    assert mem_hook.handle_start(json.dumps({"cwd": upper_scratch}), env={}, state_dir=state, home=home) == ""

    # 3. scratch 底下指向主專案的 junction（resolve 後雖為主 repo，但原始 cwd 落於 scratch）→ G3 0 byte
    junc = home / ".t3" / "scratch" / "link-to-proj"
    try:
        sync.make_dir_link(proj_root, junc)
        assert mem_hook.handle_start(json.dumps({"cwd": str(junc)}), env={}, state_dir=state, home=home) == ""
    finally:
        if sync.is_link(junc):
            sync.remove_dir_link(junc)

    # 4. ~/.t3/worktrees/DemoProj/blind-review-x → G6 0 byte
    wt_blind = _make_linked_worktree(proj_root, home / ".t3" / "worktrees" / "DemoProj" / "blind-review-x", "wt-blind")
    assert mem_hook.handle_start(json.dumps({"cwd": str(wt_blind)}), env={}, state_dir=state, home=home) == ""

    # 5. ~/.t3/worktrees/DemoProj/feat-x → G5 放行且必有輸出
    wt_feat = _make_linked_worktree(proj_root, home / ".t3" / "worktrees" / "DemoProj" / "feat-x", "wt-feat")
    out_feat = mem_hook.handle_start(json.dumps({"cwd": str(wt_feat)}), env={}, state_dir=state, home=home)
    assert out_feat != ""
    assert "⟦omnikit-mem hv1 DemoProj⟧" in json.loads(out_feat)["hookSpecificOutput"]["additionalContext"]

    # 6. 專案根目錄內含 omnikit-eval 子路徑 → G4 放行且必有輸出（G6 不得誤殺專案內路徑）
    eval_sub = proj_root / "engine" / "skills" / "omnikit-eval"
    eval_sub.mkdir(parents=True)
    out_eval = mem_hook.handle_start(json.dumps({"cwd": str(eval_sub)}), env={}, state_dir=state, home=home)
    assert out_eval != ""
    assert "採用中文 bigram 分詞" in json.loads(out_eval)["hookSpecificOutput"]["additionalContext"]

    # 7. G3 系統暫存根目錄攔截（含註冊於 sys_temp 下之專案路徑）
    temp_proj = tmp_path / "sys_temp" / "temp_proj"
    temp_proj.mkdir(parents=True)
    assert mem_hook.handle_start(json.dumps({"cwd": str(temp_proj)}), env={}, state_dir=state, home=home) == ""

    # 8. G1 環境變數與 G2 子代理／compact／缺 cwd 全數 0 byte
    for env_override in (
        {"OMNIKIT_MEM": "off"},
        {"OMNIKIT_MEM": "0"},
        {"OMNIKIT_WARROOM_HOOK": "false"},
        {"OMNIKIT_BLIND": "1"},
        {"OMNIKIT_EVAL_ISOLATED": "true"},
    ):
        assert mem_hook.handle_start(json.dumps({"cwd": str(proj_root)}), env=env_override, state_dir=state, home=home) == ""
    assert mem.recall(state, "DemoProj", "中文", env={"OMNIKIT_BLIND": "1"})["results"] == []
    assert mem_hook.handle_start(json.dumps({"cwd": str(proj_root), "agent_id": "sub-1"}), env={}, state_dir=state, home=home) == ""
    assert mem_hook.handle_start(json.dumps({"cwd": str(proj_root), "source": "compact"}), env={}, state_dir=state, home=home) == ""
    assert mem_hook.handle_start(json.dumps({}), env={}, state_dir=state, home=home) == ""


def test_hot_header_r2_inplace_edit_and_determinism(tmp_path: Path) -> None:
    home, state, proj_root, did = _setup_demo_env(tmp_path)
    d1_digest = mem.compute_source_digest(state, "DemoProj", "personal")
    hot_a = mem.read_hot_header_readonly(state, "DemoProj", "personal")
    hot_b = mem.read_hot_header_readonly(state, "DemoProj", "personal")
    assert hashlib.sha256(hot_a.encode()).hexdigest() == hashlib.sha256(hot_b.encode()).hexdigest()
    assert len(hot_a.encode("utf-8")) <= 1000
    assert not re.search(r"\d{1,2}:\d{2}", hot_a)

    # 必修 1 回歸：中文緊連時分（如「早上9:30開會」「下午3:15再看」）亦必完全剝除，契約正則 \d{1,2}:\d{2} 0 命中
    res_cjk_time = mem.decide(
        state,
        "DemoProj",
        title="每天早上9:30開會同步進度",
        why="確保中文相連時間不殘留於凍結熱頭",
        revisit_when="下午3:15再看會議效率",
        domain="personal",
        valid_from="2026-12-02",
    )
    assert res_cjk_time["ok"] is True
    hot_cjk = mem.render_hot_header(state, "DemoProj", "personal")
    assert not re.search(r"\d{1,2}:\d{2}", hot_cjk), f"熱頭殘留時間字樣：{hot_cjk}"
    assert "9:30" not in hot_cjk and "3:15" not in hot_cjk
    # 撤回剛加的測試決策以不影響後續 R2 驗證原決策 did
    assert mem.retract(state, "DemoProj", res_cjk_time["id"])["ok"] is True
    d1_digest = mem.compute_source_digest(state, "DemoProj", "personal")

    # 驗證 hook 呼叫 Claude 與 Antigravity 皆 <= 1400 B
    claude_json = mem_hook.handle_start(json.dumps({"cwd": str(proj_root)}), env={}, state_dir=state, home=home)
    agy_json = mem_hook.handle_start(
        json.dumps({"hookEventName": "SessionStart", "cwd": str(proj_root)}), env={}, state_dir=state, home=home
    )
    assert 0 < len(claude_json.encode("utf-8")) <= 1400
    assert 0 < len(agy_json.encode("utf-8")) <= 1400
    assert "injectSteps" in json.loads(agy_json)

    # R2 重現：原地修改決策檔為 superseded，不跑 mem.py decide，驗證 digest 立刻改變且 hook 絕不寫檔
    dec_file = next((state / "status" / "DemoProj" / "decisions").rglob(f"{did}.md"))
    before_files = sorted(p.name for p in mem.mem_dir(state, "DemoProj").iterdir())
    time.sleep(0.02)
    raw = dec_file.read_text(encoding="utf-8")
    dec_file.write_text(raw.replace("status: active", "status: superseded"), encoding="utf-8")
    d2_digest = mem.compute_source_digest(state, "DemoProj", "personal")
    assert d2_digest != d1_digest
    assert mem_hook.handle_start(json.dumps({"cwd": str(proj_root)}), env={}, state_dir=state, home=home) == ""
    after_files = sorted(p.name for p in mem.mem_dir(state, "DemoProj").iterdir())
    assert after_files == before_files, "Hook 過程中嚴禁寫入任何快取檔"


def test_hot_header_trims_whole_lines_never_mid_entry(tmp_path: Path) -> None:
    _, state, _, _ = _setup_demo_env(tmp_path)
    for idx in range(6):
        res = mem.decide(
            state,
            "DemoProj",
            title=f"長標題決策項目編號{idx}：" + ("架構邊界與同步規範驗證" * 4),
            why="確保超過 1000 bytes 時從尾端整條裁切不斷半條",
            revisit_when="規格升級為 v2 或測試需求變更時重新審視",
            domain="personal",
            valid_from=f"2026-12-0{min(idx + 2, 9)}",
        )
        assert res["ok"] is True
    hot = mem.render_hot_header(state, "DemoProj", "personal")
    assert len(hot.encode("utf-8")) <= 1000
    assert hot.startswith("⟦omnikit-mem hv1 DemoProj⟧")
    assert hot.endswith("⟦/omnikit-mem⟧")
    for ln in hot.splitlines():
        if ln.startswith("- D-"):
            assert ln.endswith("）")


def test_four_layer_redaction_and_exclusions(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "private-denylist.txt").write_text("my_corp_secret_token\n", encoding="utf-8")
    fake_sk = "sk-" + "proj-" + "abcdefghijklmnop123456"
    fake_gh = "ghp_" + "1234567890abcdefghij" + "1234567890abcdef"
    fake_goog = "AIza" + "SyDummyKeyValue1234567890abcd"
    fake_jwt = "eyJhbGci" + "OiJIUzI1NiJ9.payload.sig"
    fake_hex = "01234567" * 4
    sample = (
        "保留正文 <private>機密段</private> "
        "憑證 https://alice:pass1234@example.com/repo "
        f"openai {fake_sk} "
        f"gh {fake_gh} "
        f"google {fake_goog} "
        f"auth Bearer {fake_jwt} "
        "kv api_key=supersecret9988 "
        f"hex {fake_hex} "
        "priv my_corp_secret_token "
        "⟦omnikit-mem hv1 DemoProj⟧\n不應回寫\n⟦/omnikit-mem⟧"
    )
    cleaned = mem.redact(sample, state_dir=state, env={})
    for leaked in (
        "機密段", "pass1234", "sk-" + "proj-", "ghp_" + "1234", "AIza" + "Sy",
        "eyJhbGci", "supersecret9988", fake_hex[:16], "my_corp_secret_token", "不應回寫",
    ):
        assert leaked not in cleaned
    assert "保留正文" in cleaned
    assert mem.is_excluded_path("C:/Users/example/.omnikit/harness/papercuts/p1.md") is True
    assert mem.is_excluded_path("C:/Users/example/.omnikit/harness/tripwire-hits.jsonl") is True
    assert mem.is_excluded_path("C:/repo/.env") is True


def test_admission_gate_12_positive_and_6_negative() -> None:
    positives = [
        ("採用 SQLite FTS5 bigram 分詞", "trigram 對 2 字中文 0 命中", "超過 50000 筆再評估"),
        ("snapshot 維持 schema v2 加 contract 2.1", "避免舊消費端無法讀取", "Wave 4 全面切換時檢視"),
        ("熱頭內容尋址檔名 hot.<digest>.txt", "NTFS 原地改檔不變目錄 mtime", "改為 daemon 常駐快取時檢視"),
        ("omnikit-mem 設為純手動觸發", "保住既有 9 個自動 Skill 預算", "budget 上限調升時檢視"),
        ("episodic.sqlite 與 index.sqlite 分家", "對話紀錄會過期清除不可重建", "三家支援永久本地儲存時檢視"),
        ("NOW.md 硬上限 6144 bytes", "實測 82 KB 嚴重膨脹難以掃讀", "改成多頁狀態檔時檢視"),
        ("OmniKeep 唯讀採 ?mode=ro 禁 immutable", "避免 WAL 讀到髒快照或寫鎖", "改用官方 API 時檢視"),
        ("盲審工作樹以 G1-G7 順序攔截", "避免 scratch worktree 外洩結論", "T3 內建盲審隔離 API 時檢視"),
        ("deja-vu 待實測達標後退役", "與 omnikit-mem 單槽位功能重疊", "需要回滾外部引擎時檢視"),
        ("done_check 在 2026-12-11 前凍結主判定", "避免污染線上對照組分母", "2026-12-11 結算後檢視"),
        ("specs 採單一 json omnikit-spec 區塊", "程式與人眼同看單一真相源", "改接外部 issue tracker 時檢視"),
        ("2026-12-15 前完成 Wave 3 Tauri 呈現殼", "已鎖定 2026-12-15 里程碑且與 B2 契約解耦", "2026-12-15 里程碑覆盤"),
    ]
    for title, why, rv in positives:
        st, _ = mem.check_admission(title, why, rv)
        assert st == "accept", f"正例應通過：{title}"

    negatives = [
        ("", "有理由", "有重審條件"),
        ("無理由項目", "", "有重審條件"),
        ("理由過長", "甲" * 201, "有重審條件"),
        ("無改判條件", "有理由", ""),
        ("以後一律不要用正規表達式", "怕出錯", "隨時"),
        ("Never use sqlite wal mode", "bad experience", "never"),
    ]
    for title, why, rv in negatives:
        st, _ = mem.check_admission(title, why, rv)
        assert st == "reject", f"反例應拒絕：{title}"

    rel_st, _ = mem.check_admission("下週切換新排程", "暫時先觀察穩定度", "下週再重檢")
    assert rel_st == "proposed"


def test_bitemporal_supersedes_retract_forget_and_domain_isolation(tmp_path: Path) -> None:
    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    p1 = tmp_path / "repos" / "Alpha"
    p2 = tmp_path / "repos" / "Beta"
    p3 = tmp_path / "repos" / "Acme_Work"
    for p in (p1, p2, p3):
        p.mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [
            {"id": "Alpha", "path": str(p1), "domain": "personal"},
            {"id": "Beta", "path": str(p2), "domain": "personal"},
            {"id": "Acme_Work", "path": str(p3), "domain": "work/acme"},
        ]}),
        encoding="utf-8",
    )

    d1 = mem.decide(
        state, "Alpha", title="報表引擎採用舊版渲染器", why="初期快速驗證", revisit_when="效能不足",
        domain="personal", valid_from="2026-01-10",
    )
    # 調整 D1 recorded_at 為 2026-01-10 以測試 known-as-of
    d1_path = Path(d1["path"])
    d1_path.write_text(d1_path.read_text("utf-8").replace(f"recorded_at: {mem.date.today().isoformat()}", "recorded_at: 2026-01-10"), encoding="utf-8")

    d2 = mem.decide(
        state, "Alpha", title="報表引擎升級為新版管線", why="舊版渲染器延遲過高", revisit_when="新引擎穩定後",
        domain="personal", valid_from="2026-06-15", supersedes=[d1["id"]],
    )
    assert d2["ok"] is True and len(d2["superseded"]) == 1
    assert mem.lint_decisions(state, "Alpha") == []

    # 預設查詢舊詞「舊版渲染器」自動導向新定案 D2
    cur_hits = mem.recall(state, "Alpha", "舊版渲染器", domain="personal")["results"]
    assert any(r["doc_id"] == d2["id"] for r in cur_hits)
    assert all(r["doc_id"] != d1["id"] for r in cur_hits)

    # 雙時序：--as-of 2026-03-01 查回 D1；--known-as-of 2026-01-05 查無
    past_hits = mem.recall(state, "Alpha", "舊版渲染器", domain="personal", as_of="2026-03-01")["results"]
    assert any(r["doc_id"] == d1["id"] for r in past_hits)
    early_hits = mem.recall(state, "Alpha", "舊版渲染器", domain="personal", known_as_of="2026-01-05")["results"]
    assert early_hits == []

    # retract 後預設不回傳
    d3 = mem.decide(state, "Alpha", title="暫定實驗快取", why="測試撤回流程", revisit_when="測完撤回", domain="personal")
    assert mem.retract(state, "Alpha", d3["id"], reason="實測無效")["ok"] is True
    assert all(r["doc_id"] != d3["id"] for r in mem.recall(state, "Alpha", "實驗快取", domain="personal")["results"])

    # forget 後立即剔除，且刪 index.sqlite 重建後仍不復生
    mem.forget_doc(state, "Alpha", d2["id"], reason="使用者要求遺忘")
    assert all(r["doc_id"] != d2["id"] for r in mem.recall(state, "Alpha", "新版管線", domain="personal")["results"])
    (mem.mem_dir(state, "Alpha") / "index.sqlite").unlink()
    mem.rebuild_index(state, "Alpha", domain="personal")
    assert all(r["doc_id"] != d2["id"] for r in mem.recall(state, "Alpha", "新版管線", domain="personal")["results"])

    # 跨 domain 硬隔離 vs 同 domain cross_project
    mem.decide(state, "Beta", title="個人備忘錄共用腳本", why="跨個人專案共用", revisit_when="架構重整", domain="personal")
    mem.decide(state, "Acme_Work", title="商務機密演算法定案", why="僅限工作域使用", revisit_when="計畫結案", domain="work/acme")
    cross_personal = mem.recall(state, "Alpha", "共用腳本", domain="personal", cross_project=True)["results"]
    assert any(r["project_id"] == "Beta" for r in cross_personal)
    cross_leak = mem.recall(state, "Alpha", "商務機密演算法", domain="personal", cross_project=True)["results"]
    assert cross_leak == [], "work/acme 決策絕不可跨 domain 外洩至 personal"


def test_episodic_watermark_truncation_and_feedback_loop_exclusion(tmp_path: Path) -> None:
    home, state, proj_root, _ = _setup_demo_env(tmp_path)
    tfile = tmp_path / "session-1.jsonl"
    lines = [
        json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "text": "注入噪音金絲雀991"}}),
        json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "text": "AGY注入噪音992"}),
        json.dumps({"type": "assistant", "timestamp": "2026-12-02T05:00:00Z", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "⟦omnikit-mem hv1 DemoProj⟧\n哨兵注入993\n⟦/omnikit-mem⟧\n真實對話記錄：完成脈衝壓測驗證。"}
        ]}}),
    ]
    tfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

    r1 = mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    assert r1["ok"] and r1["added"] == 1
    # 重複呼叫無變更跳過
    r_dup = mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    assert r_dup["skipped"] is True and r_dup["added"] == 0
    # 注入噪音不可入庫，真實正文可搜到
    for noise in ("注入噪音金絲雀991", "AGY注入噪音992", "哨兵注入993"):
        assert mem.recall(state, "DemoProj", noise, domain="personal")["results"] == []
    assert mem.recall(state, "DemoProj", "脈衝壓測", domain="personal")["results"]

    # 截斷變短 → 已收錄的舊原文一則都不刪（對話原文是保底資料，只有明確 forget 才刪）；新內容從頭收錄、另起一代編號，不蓋掉舊的
    time.sleep(0.02)
    tfile.write_text(
        json.dumps({"type": "assistant", "timestamp": "2026-12-02T06:00:00Z", "message": {"role": "assistant", "content": "截斷後的新紀錄：改用熱備援"}}) + "\n",
        encoding="utf-8",
    )
    r2 = mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    assert r2["ok"] and r2["added"] == 1
    assert [h["doc_id"] for h in mem.recall(state, "DemoProj", "脈衝壓測", domain="personal")["results"]] == ["ep:claude:s1:0:0"]
    assert mem.recall(state, "DemoProj", "熱備援", domain="personal")["results"]
    assert [h["doc_id"] for h in mem.recall(state, "DemoProj", "熱備援", domain="personal")["results"]] == ["ep:claude:s1:r1.0:0"]
    # 截短後再接著寫：只收新增的那一段，沿用同一代編號，前兩則都還在
    time.sleep(0.02)
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": "2026-12-02T07:00:00Z",
                             "message": {"role": "assistant", "content": "接著寫的第三則：切換演練完成"}}) + "\n")
    r3 = mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    assert r3["ok"] and r3["added"] == 1
    third = [h["doc_id"] for h in mem.recall(state, "DemoProj", "切換演練", domain="personal")["results"] if h["kind"] == "episodic"]
    assert len(third) == 1 and third[0].startswith("ep:claude:s1:r1.") and third[0] != "ep:claude:s1:r1.0:0"
    assert mem.recall(state, "DemoProj", "脈衝壓測", domain="personal")["results"]
    assert mem.recall(state, "DemoProj", "熱備援", domain="personal")["results"]

    # Antigravity Stop 一律輸出空字串（防 continuation）
    agy_stop_out = mem_hook.handle_stop(
        json.dumps({"hookEventName": "Stop", "cwd": str(proj_root), "transcriptPath": str(tfile)}),
        env={}, state_dir=state, home=home,
    )
    assert agy_stop_out == ""

    # 確認 claim_check / done_check 共用原語仍可正常解析
    assert claim_check.read_jsonl is transcript_parser.read_jsonl
    assert done_check.normalize is transcript_parser.normalize


def test_now_managed_block_byte_exact_and_guards(tmp_path: Path) -> None:
    _, state, _, _ = _setup_demo_env(tmp_path)
    now_f = state / "status" / "DemoProj" / "NOW.md"
    prefix = "# DemoProj 目前狀態\n- 專案路徑：C:/repos/DemoProj\n\n## 定案\n"
    suffix = "\n## 下一步\n- [ ] 【agent 可直接做】測試保留區塊\n"
    now_f.write_text(prefix + mem.NOW_BEGIN + "\n舊內容\n" + mem.NOW_END + suffix, encoding="utf-8")

    res = mem.render_now_managed(state, "DemoProj")
    assert res["ok"] is True
    updated = now_f.read_text(encoding="utf-8")
    assert updated.startswith(prefix + mem.NOW_BEGIN)
    assert updated.endswith(mem.NOW_END + suffix)
    assert "採用中文 bigram 分詞" in updated

    # 缺標記拒絕寫入且原檔不動
    bad_text = "# 無標記 NOW.md\n原樣內容\n"
    now_f.write_text(bad_text, encoding="utf-8")
    assert mem.render_now_managed(state, "DemoProj")["ok"] is False
    assert now_f.read_text(encoding="utf-8") == bad_text

    # 重複標記拒絕寫入
    dup_text = f"{mem.NOW_BEGIN}\n{mem.NOW_BEGIN}\n{mem.NOW_END}\n"
    now_f.write_text(dup_text, encoding="utf-8")
    assert mem.render_now_managed(state, "DemoProj")["ok"] is False
    assert now_f.read_text(encoding="utf-8") == dup_text


def test_cross_three_agents_9_pairs_and_t3_watch_codex_attach(tmp_path: Path) -> None:
    home, state, proj_root, _ = _setup_demo_env(tmp_path)
    writers = ("claude", "codex", "agy")
    written_ids: dict[str, str] = {}
    for w in writers:
        res = mem.decide(
            state,
            "DemoProj",
            title=f"由 {w} 寫入的跨家定案標記{w.upper()}",
            why=f"驗證 {w} 寫入後三家都能讀取",
            revisit_when="跨家測試完成後保留驗證",
            domain="personal",
            valid_from="2026-12-02",
        )
        assert res["ok"] is True
        written_ids[w] = res["id"]

    # 3 寫 × 3 讀 = 9 組配對驗證
    for w in writers:
        # 1. Claude reader
        c_out = mem_hook.handle_start(json.dumps({"cwd": str(proj_root)}), env={}, state_dir=state, home=home)
        assert written_ids[w] in json.loads(c_out)["hookSpecificOutput"]["additionalContext"]
        # 2. Antigravity reader
        a_out = mem_hook.handle_start(
            json.dumps({"hookEventName": "SessionStart", "cwd": str(proj_root)}), env={}, state_dir=state, home=home
        )
        assert written_ids[w] in json.loads(a_out)["injectSteps"][0]["systemMessage"]["systemMessage"]
        # 3. Codex reader（經 t3_watch 附掛函式，非 Claude 環境必帶熱頭；CLAUDECODE=1 時避免重複注入）
        codex_ctx = t3_watch._mem_hot_for_codex(
            json.dumps({"cwd": str(proj_root)}), env={"OMNIKIT_STATE_DIR": str(state)}, state_dir=state, home=home
        )
        assert written_ids[w] in codex_ctx
        claude_skip = t3_watch._mem_hot_for_codex(
            json.dumps({"cwd": str(proj_root)}), env={"OMNIKIT_STATE_DIR": str(state), "CLAUDECODE": "1"}, state_dir=state, home=home
        )
        assert claude_skip == ""
        # 加上 recall 語義查詢 3×3
        rec = mem.recall(state, "DemoProj", f"定案標記{w.upper()}", domain="personal")["results"]
        assert any(r["doc_id"] == written_ids[w] for r in rec)


def test_longmemeval_6_categories_zh_top5_at_least_80pct(tmp_path: Path) -> None:
    """LongMemEval 6 類中文固定題庫（18 題，每類 3 題），硬門檻 Top-5 >= 80%。"""
    state = tmp_path / "state"
    (state / "status" / "Bench").mkdir(parents=True)

    # 1. 單會話事實（3 筆）
    f1 = mem.decide(state, "Bench", title="伺服器預設監聽埠鎖定 3780", why="避免與前端開發埠 3000 衝突", revisit_when="埠衝突時改動", domain="personal", valid_from="2026-10-01")["id"]
    f2 = mem.decide(state, "Bench", title="狀態倉庫位址固定於家目錄 .omnikit/status", why="三家工具共用單一狀態路徑", revisit_when="多機搬遷時改動", domain="personal", valid_from="2026-10-02")["id"]
    f3 = mem.decide(state, "Bench", title="日誌保留天數設定為 30 天自動輪替", why="控制磁碟膨脹在 50 MB 內", revisit_when="磁碟空間不足時改動", domain="personal", valid_from="2026-10-03")["id"]

    # 2. 多會話推理（跨決策與報告 3 筆）
    m1 = mem.decide(state, "Bench", title="Tauri 桌面外殼只消費唯讀 snapshot.json", why="呈現層與採集層完全解耦", revisit_when="Wave 4 改雙向 IPC", domain="personal", valid_from="2026-10-10")["id"]
    m2 = mem.decide(state, "Bench", title="長駐採集伺服器更新後必重啟校驗 code_rev", why="防止舊行程覆寫新欄位", revisit_when="改用無常駐單次呼叫", domain="personal", valid_from="2026-10-11")["id"]
    (state / "status" / "Bench" / "reports").mkdir(parents=True)
    (state / "status" / "Bench" / "reports" / "2026-10-12-cache-bench.md").write_text(
        "# 壓測報告\n\n實測冷啟動查詢延遲中位數為 18 毫秒，快取命中率 94%。\n", encoding="utf-8"
    )

    # 3. 知識更新／取代（3 組舊→新）
    u1_old = mem.decide(state, "Bench", title="快取層使用舊版記憶體字典", why="初期單程序簡化", revisit_when="多行程並發時升級", domain="personal", valid_from="2026-02-01")["id"]
    u1_new = mem.decide(state, "Bench", title="快取層改用內容尋址磁碟檔案", why="跨行程零鎖讀取與免失效", revisit_when="效能瓶頸時評估", domain="personal", valid_from="2026-11-01", supersedes=[u1_old])["id"]
    u2_old = mem.decide(state, "Bench", title="向量檢索引擎暫用重型本地模型", why="評估階段原型", revisit_when="安裝體積過大時替換", domain="personal", valid_from="2026-02-05")["id"]
    u2_new = mem.decide(state, "Bench", title="檢索核心零依賴採用 SQLite FTS5", why="免下載 876 MB 原生套件", revisit_when="語料破 50000 筆再加層", domain="personal", valid_from="2026-11-05", supersedes=[u2_old])["id"]
    u3_old = mem.decide(state, "Bench", title="摘要長度上限暫定 2000 位元組", why="寬鬆觀察期", revisit_when="開局預算吃緊時收斂", domain="personal", valid_from="2026-02-10")["id"]
    u3_new = mem.decide(state, "Bench", title="熱頭長度硬鎖 1000 位元組內", why="節省三家開局提示成本", revisit_when="模型窗口倍增時檢視", domain="personal", valid_from="2026-11-10", supersedes=[u3_old])["id"]

    # 4. 時序查詢（3 組，檢驗 --as-of 回溯舊版與新版）
    # 直接使用 u1/u2/u3 在 2026-05-01 的歷史快照

    # 5. 使用者偏好／工程原則（3 筆）
    p1 = mem.decide(state, "Bench", title="數值報告禁用 LaTeX 一律用純文字符號", why="終端機與純文字閱讀清晰", revisit_when="改用排版出版系統時檢視", domain="personal", valid_from="2026-11-15")["id"]
    p2 = mem.decide(state, "Bench", title="前端工具介面預設試用 impeccable 風格", why="避免做成花俏行銷頁", revisit_when="2026-12-11 試用期滿覆盤", domain="personal", valid_from="2026-11-16")["id"]
    p3 = mem.decide(state, "Bench", title="寫碼與審查必須交由不同廠商模型", why="打破同源盲區提升抓蟲率", revisit_when="單家模型壓倒領先時檢視", domain="personal", valid_from="2026-11-17")["id"]

    # 額外放一筆 work/acme 干擾記憶供棄答題驗證
    mem.decide(state, "Bench", title="商務光學量測機台校正參數", why="專屬實驗室設備", revisit_when="年度校正", domain="work/acme", valid_from="2026-11-18")
    mem.rebuild_index(state, "Bench", domain="personal")

    # 18 題評測：(類別, 查詢, as_of, 期望命中 doc_id 或 None 代表棄答不應誤中)
    suite: list[tuple[str, str, str | None, str | None]] = [
        ("single_fact", "預設監聽埠 3780", None, f1),
        ("single_fact", "狀態倉庫 路徑", None, f2),
        ("single_fact", "日誌 輪替 30 天", None, f3),
        ("multi_session", "Tauri 外殼 snapshot 解耦", None, m1),
        ("multi_session", "長駐伺服器 重啟 code_rev", None, m2),
        ("multi_session", "壓測報告 冷啟動 18 毫秒", None, "doc:reports/2026-10-12-cache-bench.md"),
        ("knowledge_update", "舊版記憶體字典 快取層", None, u1_new),
        ("knowledge_update", "重型本地模型 向量檢索", None, u2_new),
        ("knowledge_update", "2000 位元組 摘要長度", None, u3_new),
        ("temporal", "快取層 記憶體字典", "2026-05-01", u1_old),
        ("temporal", "向量檢索引擎 本地模型", "2026-05-01", u2_old),
        ("temporal", "摘要長度上限 2000", "2026-05-01", u3_old),
        ("preference", "LaTeX 純文字 數值報告", None, p1),
        ("preference", "工具介面 impeccable 行銷頁", None, p2),
        ("preference", "不同廠商 審查 盲區", None, p3),
        ("abstention", "火星殖民太空梭推進燃料", None, None),
        ("abstention", "量子密碼後量子簽章規範", None, None),
        ("abstention", "商務光學量測機台校正", None, None),  # 屬 work/acme 域，personal 必棄答
    ]

    hits = 0
    for cat, q, as_of, expected in suite:
        res = mem.recall(state, "Bench", q, domain="personal", as_of=as_of, limit=5)["results"]
        top5 = [r["doc_id"] for r in res[:5]]
        if expected is None:
            if not top5:
                hits += 1
        elif expected in top5:
            hits += 1
    rate = hits / len(suite)
    assert rate >= 0.80, f"LongMemEval 中文 6 類 18 題 Top-5 命中率 {hits}/{len(suite)} ({rate:.1%}) 低於 80% 門檻"
