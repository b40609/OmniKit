"""Lens 3 第二批 P0 回歸測試：status.py 長度硬閘／封存／還原保護（ST-01..05）與單一檔案鎖／原子寫入接線（K-01..04, P-08, A-04, D-09）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool
import accounts
import dispatch
import file_lock
import kit
import mem
import status as status_mod


def _isolated_git_env(root: Path) -> dict[str, str]:
    empty_cfg = root / "empty.gitconfig"
    if not empty_cfg.is_file():
        empty_cfg.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(empty_cfg),
    }
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        env.pop(k, None)
    return env


@contextmanager
def _short_work_dir(tmp_path: Path):
    """Windows CI 會將 pytest tmp_path 設超過 260 字元導致 git chdir 失敗；需要 git repo 時使用短暫存目錄。"""
    if os.name != "nt" or len(str(tmp_path)) <= 120:
        yield tmp_path
        return
    base = Path(os.environ.get("RUNNER_TEMP") or os.environ.get("SystemDrive", "C:") + "\\Windows\\Temp")
    if not base.is_dir() or len(str(base)) > 80:
        base = Path(tempfile.gettempdir())
    short = Path(tempfile.mkdtemp(prefix="okst-", dir=str(base)))
    try:
        yield short
    finally:
        shutil.rmtree(short, ignore_errors=True)


# ---------- file_lock.py 單一跨平台鎖與原子寫入原語 ----------


def test_file_lock_reentrant_and_thread_exclusion(tmp_path: Path) -> None:
    lk = tmp_path / "locks" / "unit.lock"
    in_cs = 0
    max_in_cs = 0
    guard = threading.Lock()
    errs: list[str] = []

    def worker() -> None:
        nonlocal in_cs, max_in_cs
        try:
            for _ in range(10):
                with (
                    file_lock.reentrant_file_lock(lk, timeout=5.0),
                    file_lock.reentrant_file_lock(lk, timeout=0.1),
                ):
                    with guard:
                        in_cs += 1
                        max_in_cs = max(max_in_cs, in_cs)
                    time.sleep(0.002)
                    with guard:
                        in_cs -= 1
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs
    assert max_in_cs == 1


def test_file_lock_cross_process_exclusion(tmp_path: Path) -> None:
    lk = tmp_path / "locks" / "cross.lock"
    ready = tmp_path / "child.ready"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS / "file_lock.py"), "--hold-lock", str(lk), str(ready), "0.8"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 4.0
        while not ready.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.is_file()

        with pytest.raises(TimeoutError), file_lock.reentrant_file_lock(lk, timeout=0.12):
            pass

        proc.wait(timeout=5)
        with file_lock.reentrant_file_lock(lk, timeout=2.0):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


# ---------- ST-01：status.py 6,144 B 硬閘防繞過 ----------


def test_st01_save_blocks_oversize_untracked_cjk_and_glob(tmp_path: Path) -> None:
    with _short_work_dir(tmp_path) as root:
        env = _isolated_git_env(root)
        st = root / "state"
        status_mod.init_status(st, extra_env=env)
        sdir = status_mod.status_dir(st)
        status_mod._run_git(sdir, ["config", "--local", "core.quotepath", "true"], extra_env=env)

        # (A) 全新未追蹤純英文專案目錄（6,145 B）不帶 rel_paths
        p_en = sdir / "NewProj" / "NOW.md"
        p_en.parent.mkdir(parents=True)
        head_en = b"# NewProj\n"
        p_en.write_bytes(head_en + b"a" * (status_mod.NOW_MAX_BYTES + 1 - len(head_en)))
        assert p_en.stat().st_size == status_mod.NOW_MAX_BYTES + 1

        res_en = status_mod.save_status(state=st, message="oversize untracked en", extra_env=env)
        assert res_en["ok"] is False
        assert res_en["committed"] is False

        # (B) 萬用字元 pathspec 亦不可繞過
        res_glob = status_mod.save_status(state=st, message="oversize glob", rel_paths=["New*"], extra_env=env)
        assert res_glob["ok"] is False
        assert res_glob["committed"] is False
        p_en.unlink()

        # (C) 已追蹤中文專案代號（core.quotepath=true 下曾因八進位跳脫繞過）
        status_mod.project_now_path("測試專案", state=st, ensure=True, extra_env=env)
        p_zh = sdir / "測試專案" / "NOW.md"
        head_zh = "# 測試專案\n".encode()
        p_zh.write_bytes(head_zh + b"x" * (status_mod.NOW_MAX_BYTES + 1 - len(head_zh)))
        assert p_zh.stat().st_size == status_mod.NOW_MAX_BYTES + 1

        res_zh = status_mod.save_status(state=st, message="oversize tracked cjk", extra_env=env)
        assert res_zh["ok"] is False
        assert res_zh["committed"] is False

        # (D) 未追蹤中文專案代號（6,145 B）
        p_zh_new = sdir / "新中文專案" / "NOW.md"
        p_zh_new.parent.mkdir(parents=True)
        p_zh_new.write_bytes(head_zh + b"y" * (status_mod.NOW_MAX_BYTES + 1 - len(head_zh)))
        res_zh_new = status_mod.save_status(state=st, message="oversize untracked cjk", extra_env=env)
        assert res_zh_new["ok"] is False
        assert res_zh_new["committed"] is False


# ---------- ST-02 & ST-03：archive_project_now 熱板保真與防清空 ----------


def test_st02_archive_small_now_preserves_active_lines_manual_conclusions_and_unboxed_critiques(tmp_path: Path) -> None:
    st = tmp_path / "state"
    now_f = status_mod.status_dir(st) / "Demo" / "NOW.md"
    now_f.parent.mkdir(parents=True)
    sample_small = (
        "# Demo 狀態板\n- 更新時間：2026-12-04 12:00\n- 專案路徑：C:/dev/Demo\n\n"
        "## 完工路徑\n- [ ] Step 1\n\n"
        "## 目前結論\n- 重要定案 X：絕不可改 API schema\n\n"
        "## 不滿意待改\n- [x] 已修妥舊問題\n- 手寫未加勾選框的嚴重缺陷 Y\n\n"
        "## 進行中的線\n"
        "- 線 1：登入重構（進行中）\n"
        "- 線 2：效能調優（進行中）\n"
        "- 線 3：安全審計（進行中）\n"
        "- 線 4：關鍵金流遷移（進行中）\n\n"
        "## 等使用者決定的事\n- 無\n\n"
        "## 下一步\n- 【agent 可直接做】繼續實作\n"
    )
    now_f.write_text(sample_small, encoding="utf-8")

    res = status_mod.archive_project_now("Demo", state=st)
    assert res["ok"] is True
    after = now_f.read_text(encoding="utf-8")
    assert "線 1" in after and "線 4" in after
    assert "重要定案 X" in after
    assert "嚴重缺陷 Y" in after
    assert "已修妥舊問題" not in after
    assert mem.NOW_BEGIN in after and mem.NOW_END in after


def test_st03_archive_tight_budget_keeps_active_line_and_oversize_roadmap_fails_closed(tmp_path: Path) -> None:
    st = tmp_path / "state"
    now_f = status_mod.status_dir(st) / "Demo" / "NOW.md"
    now_f.parent.mkdir(parents=True)

    # 完工路徑約 5.4 KB 時，絕不可將唯一進行中任務清空（act_n >= 1）
    roadmap_tight = "\n".join(f"- [ ] 里程碑步驟 {i:02d}：" + ("測" * 35) for i in range(41))
    sample_tight = (
        "# Demo 狀態板\n- 更新時間：2026-12-04 12:00\n\n"
        f"## 完工路徑\n{roadmap_tight}\n\n"
        "## 進行中的線\n- 正在跑的關鍵主線任務 Z（進行中）：" + ("追蹤" * 30) + "\n\n"
        "## 下一步\n- 繼續\n"
    )
    now_f.write_text(sample_tight, encoding="utf-8")
    res_tight = status_mod.archive_project_now("Demo", state=st)
    after_tight = now_f.read_text(encoding="utf-8")
    assert res_tight["ok"] is True
    assert res_tight["after_bytes"] <= status_mod.NOW_MAX_BYTES
    assert "關鍵主線任務 Z" in after_tight

    # 當完工路徑本身已超過 6,144 B，誠實回傳 ok=False 且不覆寫原檔
    roadmap_impossible = "\n".join(f"- [ ] 超長里程碑 {i:02d}：" + ("長" * 40) for i in range(55))
    sample_impossible = (
        "# Demo 狀態板\n\n"
        f"## 完工路徑\n{roadmap_impossible}\n\n"
        "## 進行中的線\n- 唯一進行中任務 W\n"
    )
    now_f.write_text(sample_impossible, encoding="utf-8")
    res_imp = status_mod.archive_project_now("Demo", state=st)
    assert res_imp["ok"] is False
    assert now_f.read_text(encoding="utf-8") == sample_impossible


# ---------- ST-04：restore_project_now 還原超標舊版拒絕並回滾 ----------


def test_st04_restore_oversize_revision_rolls_back_and_returns_false(tmp_path: Path) -> None:
    with _short_work_dir(tmp_path) as root:
        env = _isolated_git_env(root)
        st = root / "state"
        status_mod.init_status(st, extra_env=env)
        sdir = status_mod.status_dir(st)
        now_f = sdir / "Demo" / "NOW.md"
        now_f.parent.mkdir(parents=True)

        oversize_v1 = "# Demo\n" + ("B" * 6500) + "\n"
        now_f.write_text(oversize_v1, encoding="utf-8")
        r_v1 = status_mod.save_status(
            state=st,
            message="v1特批超標",
            rel_paths=["Demo/NOW.md"],
            allow_oversize=True,
            oversize_reason="歷史例外",
            extra_env=env,
        )
        assert r_v1["ok"] is True
        rev_v1 = status_mod.project_history("Demo", state=st, extra_env=env)["entries"][0]["rev"]

        v2_small = "# Demo\n乾淨小版內容\n"
        now_f.write_text(v2_small, encoding="utf-8")
        r_v2 = status_mod.save_status(state=st, message="v2小版", rel_paths=["Demo/NOW.md"], extra_env=env)
        assert r_v2["ok"] is True

        r_rest = status_mod.restore_project_now("Demo", rev_v1, state=st, extra_env=env)
        assert r_rest["ok"] is False
        assert r_rest["save"]["ok"] is False
        assert r_rest["save"]["committed"] is False
        assert now_f.read_text(encoding="utf-8") == v2_small
        rc_cli = status_mod.main(["--state-dir", str(st), "restore", "Demo", "--rev", rev_v1])
        assert rc_cli == 1


def test_st04_restore_commit_hook_failure_cleans_worktree_and_index(tmp_path: Path) -> None:
    for had_prev in (True, False):
        with _short_work_dir(tmp_path / f"case_{had_prev}") as root:
            root.mkdir(parents=True, exist_ok=True)
            env = _isolated_git_env(root)
            st = root / "state"
            status_mod.init_status(st, extra_env=env)
            sdir = status_mod.status_dir(st)
            now_f = sdir / "Base" / "NOW.md"
            now_f.parent.mkdir(parents=True)

            v1 = "# Base\n第一版內容\n"
            now_f.write_text(v1, encoding="utf-8")
            assert status_mod.save_status(state=st, message="v1", extra_env=env)["ok"] is True
            rev_v1 = status_mod.project_history("Base", state=st, extra_env=env)["entries"][0]["rev"]

            v2 = "# Base\n第二版內容\n"
            now_f.write_text(v2, encoding="utf-8")
            assert status_mod.save_status(state=st, message="v2", extra_env=env)["ok"] is True
            if not had_prev:
                status_mod._run_git(sdir, ["rm", "-q", "Base/NOW.md"], extra_env=env)
                status_mod._run_git(sdir, ["commit", "-qm", "rm base"], extra_env=env)

            hook = sdir / ".git" / "hooks" / "pre-commit"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)

            res = status_mod.restore_project_now("Base", rev_v1, state=st, extra_env=env)
            assert res["ok"] is False
            if had_prev:
                assert now_f.read_text(encoding="utf-8") == v2
            else:
                assert not now_f.exists()
            _, porcelain, _ = status_mod._run_git(sdir, ["status", "--porcelain"], extra_env=env)
            assert porcelain.strip() == ""


def test_st02_st03_archive_high_pressure_critiques_and_conclusion_order(tmp_path: Path) -> None:
    st = tmp_path / "state"
    sdir = status_mod.status_dir(st)

    # (1) 受管區前後手寫結論順序保真，且單邊損毀 BEGIN 不吞手寫行
    p_order = sdir / "OrderProj" / "NOW.md"
    p_order.parent.mkdir(parents=True)
    p_order.write_text(
        f"# OrderProj\n\n## 目前結論\n\n- 手寫前甲\n{mem.NOW_BEGIN}\n- D-1 受管\n{mem.NOW_END}\n- 手寫後乙\n",
        encoding="utf-8",
    )
    r_ord = status_mod.archive_project_now("OrderProj", state=st)
    out_ord = p_order.read_text(encoding="utf-8")
    assert r_ord["ok"] is True
    assert out_ord.index("手寫前甲") < out_ord.index(mem.NOW_BEGIN)
    assert out_ord.index("手寫後乙") > out_ord.index(mem.NOW_END)

    p_half = sdir / "HalfProj" / "NOW.md"
    p_half.parent.mkdir(parents=True)
    p_half.write_text(f"# HalfProj\n\n## 目前結論\n\n{mem.NOW_BEGIN}\n- 單邊標記後手寫結論\n", encoding="utf-8")
    r_half = status_mod.archive_project_now("HalfProj", state=st)
    assert r_half["ok"] is True
    assert "單邊標記後手寫結論" in p_half.read_text(encoding="utf-8")

    # (2) 30 條無勾選框待改 × 310 B + 40 條進行中 + 30 條結論（約 48 KB）高壓下壓回 <= 6,144 B 且保底留第 1 條待改
    acts = "".join(f"- 進行中 {i} " + ("長" * 200) + "\n" for i in range(40))
    crit = "".join(f"- 手寫待改 {i} " + ("改" * 100) + "\n" for i in range(30))
    concl = "".join(f"- 結論 {i} " + ("結" * 150) + "\n" for i in range(30))
    p_hp = sdir / "HighPressure" / "NOW.md"
    p_hp.parent.mkdir(parents=True)
    p_hp.write_text(
        f"# HighPressure\n\n## 不滿意待改\n\n{crit}\n## 進行中的線\n\n{acts}\n## 目前結論\n\n{concl}",
        encoding="utf-8",
    )
    r_hp = status_mod.archive_project_now("HighPressure", state=st)
    out_hp = p_hp.read_text(encoding="utf-8")
    assert r_hp["ok"] is True
    assert r_hp["after_bytes"] <= status_mod.NOW_MAX_BYTES
    assert "手寫待改 0" in out_hp
    assert "進行中 0" in out_hp


def test_r2_archive_preserves_decisions_and_next_actions_on_moderate_and_extreme_pressure(tmp_path: Path) -> None:
    from engine.cockpit import collector

    st = tmp_path / "state"
    sdir = status_mod.status_dir(st)

    # (1) 輕度超標（約 8 KB，壓力來自進行中的線）：短決定與下一步必須逐條原文保留且 owner 保真（R2-1）
    acts = "".join(f"- 進行中 {i} " + ("長" * 60) + "\n" for i in range(40))
    dec = "- 決定甲：要不要上線 A？建議上\n- 決定乙：選 B 還是 C？建議 B\n- 決定丙：預算上限\n"
    nxt = "- 【agent 可直接做】下一步一\n- 【等使用者】下一步二\n- 下一步三\n"
    p_mod = sdir / "ModProj" / "NOW.md"
    p_mod.parent.mkdir(parents=True)
    p_mod.write_text(
        f"# ModProj\n\n## 進行中的線\n\n{acts}\n## 等使用者決定的事\n\n{dec}\n## 下一步\n\n{nxt}",
        encoding="utf-8",
    )
    r_mod = status_mod.archive_project_now("ModProj", state=st)
    out_mod = p_mod.read_text(encoding="utf-8")
    assert r_mod["ok"] is True and r_mod["after_bytes"] <= status_mod.NOW_MAX_BYTES
    for item in ("決定甲", "決定乙", "決定丙", "下一步一", "下一步二", "下一步三"):
        assert item in out_mod
    parsed_mod = collector.parse_now_md(out_mod)
    assert len(parsed_mod["decisions"]) == 3
    assert [a["owner"] for a in parsed_mod["next_actions"]] == ["agent", "user", "unassigned"]

    # (2) 決定 30 條＋下一步 30 條極端高壓（> 30 KB）：壓回 <= 6,144 B 且各保底保留第 1 條原文
    dec_heavy = "".join(f"- 決定 {i} " + ("決" * 100) + "\n" for i in range(30))
    nxt_heavy = "".join(f"- 下一步 {i} " + ("下" * 100) + "\n" for i in range(30))
    p_ext = sdir / "ExtProj" / "NOW.md"
    p_ext.parent.mkdir(parents=True)
    p_ext.write_text(
        f"# ExtProj\n\n## 進行中的線\n\n{acts}\n## 等使用者決定的事\n\n{dec_heavy}\n## 下一步\n\n{nxt_heavy}",
        encoding="utf-8",
    )
    r_ext = status_mod.archive_project_now("ExtProj", state=st)
    out_ext = p_ext.read_text(encoding="utf-8")
    assert r_ext["ok"] is True and r_ext["after_bytes"] <= status_mod.NOW_MAX_BYTES
    assert "決定 0" in out_ext and "下一步 0" in out_ext

    # (3) 受管標記與前綴文字寫在同一行時，不重複產出雙 BEGIN（R2-2）
    p_inline = sdir / "InlineProj" / "NOW.md"
    p_inline.parent.mkdir(parents=True)
    p_inline.write_text(
        f"# InlineProj\n\n## 目前結論\n\n- 手寫甲\n- 前綴文字 {mem.NOW_BEGIN}\n- D-1 受管\n{mem.NOW_END}\n- 手寫乙\n",
        encoding="utf-8",
    )
    r_in = status_mod.archive_project_now("InlineProj", state=st)
    out_in = p_inline.read_text(encoding="utf-8")
    assert r_in["ok"] is True
    assert out_in.count(mem.NOW_BEGIN) == 1 and out_in.count(mem.NOW_END) == 1
    assert out_in.count("D-1 受管") == 1


# ---------- ST-05 & K-01..04：kit_lock / status_lock 與 kit.py 邊界 ----------


def test_st05_k01_concurrent_first_lock_acquisition_zero_errors(tmp_path: Path) -> None:
    for name, lock_fn in (("kit_lock", kit.kit_lock), ("status_lock", status_mod.status_lock)):
        st_sub = tmp_path / f"race_{name}"
        barrier = threading.Barrier(8)
        errs: list[str] = []

        def grab(
            b: threading.Barrier = barrier,
            fn=lock_fn,
            sub: Path = st_sub,
            err_list: list[str] = errs,
        ) -> None:
            try:
                b.wait(timeout=5)
                with fn(sub):
                    time.sleep(0.003)
            except Exception as exc:  # noqa: BLE001
                err_list.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=grab) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errs, f"{name} 併發首次搶鎖失敗：{errs}"


def test_k02_cli_repo_root_honored_in_show_check_and_toggle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / "data" / "tools").mkdir(parents=True)
    (fake_repo / "data" / "modules").mkdir(parents=True)
    (fake_repo / "data" / "omnikit.yaml").write_text("marketplace: fake-mkt\n", encoding="utf-8")
    (fake_repo / "data" / "tools" / "custom-only-in-fake.yaml").write_text(
        "id: custom-only-in-fake\nname: CustomFake\nkind: cli\nslots: []\nstatus: on_demand\n"
        "trigger_when: 測試情境\ndecided_at: '2026-12-05'\nreason: 測試用途\nadded: '2026-12-05'\n",
        encoding="utf-8",
    )
    st = tmp_path / "state"

    rc_tg = kit.main([
        "--state-dir", str(st), "--repo-root", str(fake_repo),
        "toggle", "custom-only-in-fake", "--tier", "resident", "--json",
    ])
    out_tg = json.loads(capsys.readouterr().out)
    assert rc_tg == 0 and out_tg["ok"] is True

    rc_show = kit.main(["--state-dir", str(st), "--repo-root", str(fake_repo), "show", "--json"])
    out_show = json.loads(capsys.readouterr().out)
    assert rc_show == 0
    assert any(it["id"] == "custom-only-in-fake" and it["enabled"] is True for it in out_show["items"])

    rc_chk = kit.main(["--state-dir", str(st), "--repo-root", str(fake_repo), "check", "--json"])
    out_chk = json.loads(capsys.readouterr().out)
    assert rc_chk == 0 and out_chk["ok"] is True


def test_k03_detect_drift_tolerates_non_string_snoozed(tmp_path: Path) -> None:
    st = tmp_path / "state"
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    kit.patch(st, active_profile="alice", onboarding_completed=True)
    (st / "profile.json").write_text(json.dumps({"profile": "bob"}), encoding="utf-8")

    for bad_snoozed in ({"profile:active": None}, {"profile:active": 12345}, []):
        kit.save_applied(st, {"files": {}, "profile": "alice", "snoozed": bad_snoozed, "adopted": []})
        drifts = kit.detect_drift(st, home)
        assert any(d["id"] == "profile:active" for d in drifts)


def test_k04_sync_profile_choice_preserves_concurrent_onboarding_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = tmp_path / "state"
    kit.patch(st, active_profile="default", onboarding_completed=False)
    orig_patch = kit.patch

    def racing_patch(*args, **kwargs):
        orig_patch(st, onboarding_completed=True)
        return orig_patch(*args, **kwargs)

    monkeypatch.setattr(kit, "patch", racing_patch)
    kit.sync_profile_choice(st, "default")
    assert kit.load(st)["onboarding_completed"] is True


# ---------- P-08：account_pool._StateLock 無過期鎖 unlink TOCTOU ----------


def test_p08_statelock_stale_file_no_unlink_toctou_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_p = tmp_path / "race.lock"
    lock_p.write_text("99999", encoding="utf-8")
    old_ts = time.time() - 300
    os.utime(lock_p, (old_ts, old_ts))

    unlinked: list[str] = []
    orig_unlink = Path.unlink

    def spy_unlink(self: Path, *args, **kwargs):
        if self.name == "race.lock":
            unlinked.append(str(self))
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", spy_unlink)
    in_cs = 0
    max_in_cs = 0
    guard = threading.Lock()
    barrier = threading.Barrier(4)

    def holder() -> None:
        nonlocal in_cs, max_in_cs
        barrier.wait(timeout=5)
        with account_pool._StateLock(lock_p):
            with guard:
                in_cs += 1
                max_in_cs = max(max_in_cs, in_cs)
            time.sleep(0.02)
            with guard:
                in_cs -= 1

    threads = [threading.Thread(target=holder) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert max_in_cs == 1
    assert unlinked == []


# ---------- A-04 & D-09：accounts.record 與 dispatch.capture 併發與型別防護 ----------


def test_a04_accounts_record_concurrent_8_threads_preserves_all(tmp_path: Path) -> None:
    st = tmp_path / "state"
    errs: list[str] = []

    def worker(idx: int) -> None:
        for n in range(10):
            try:
                accounts.record(st, [{"instance": f"inst_{idx}", "model": f"m_{n}", "ok": True}])
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs
    mat = accounts.load_matrix(st)
    assert set(mat.keys()) == {f"inst_{i}" for i in range(8)}
    for i in range(8):
        assert len(mat[f"inst_{i}"]["models"]) == 10
    leftovers = [p.name for p in accounts.matrix_path(st).parent.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []


def test_d09_dispatch_capture_nondict_json_and_8_threads_concurrency(tmp_path: Path) -> None:
    st = tmp_path / "state"
    up = dispatch.usage_path(st)
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_text("[]", encoding="utf-8")

    snap0 = dispatch.capture(
        st,
        {"rate_limits": {"seven_day": {"used_percentage": 50, "resets_at": 2_000_000_000}}},
        now=1_800_000_000,
        target_dir=str(tmp_path / "acct-init"),
    )
    assert snap0 is not None
    assert isinstance(json.loads(up.read_text(encoding="utf-8")), dict)

    up.unlink()
    errs: list[str] = []

    def worker(idx: int) -> None:
        for n in range(10):
            try:
                dispatch.capture(
                    st,
                    {"rate_limits": {"seven_day": {"used_percentage": n, "resets_at": 2_000_000_000}}},
                    now=1_800_000_000 + n,
                    target_dir=str(tmp_path / f"acct-{idx}"),
                )
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs
    final_doc = json.loads(up.read_text(encoding="utf-8"))
    assert len(final_doc) == 8
    leftovers = [p.name for p in up.parent.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []
