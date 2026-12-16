"""軌 2 回歸測試：NOW.md 未勾選 `- [ ]` 防丟守衛（PC-HIST-007）與 status.py save --push 單案隔離（H6）。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import homes
import status as status_mod


@contextmanager
def _short_work_dir(tmp_path: Path):
    """Windows CI 會將 pytest tmp_path 設超過 260 字元導致 git chdir 失敗；需要 git repo 時使用短暫存目錄。"""
    if os.name != "nt" or len(str(tmp_path)) <= 120:
        yield tmp_path
        return
    base = Path(os.environ.get("RUNNER_TEMP") or os.environ.get("SystemDrive", "C:") + "\\Windows\\Temp")
    if not base.is_dir() or len(str(base)) > 80:
        base = Path(tempfile.gettempdir())
    short = Path(tempfile.mkdtemp(prefix="okst2-", dir=str(base)))
    try:
        yield short
    finally:
        shutil.rmtree(short, ignore_errors=True)


def _iso_git_env(root: Path) -> tuple[Path, dict[str, str]]:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = homes.isolated_environ(home)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        env.pop(k, None)
    state = home / ".omnikit"
    return state, env


def test_now_guard_blocks_dropped_unchecked_and_allows_checked_archived_wontdo_or_reasoned(tmp_path: Path) -> None:
    """PC-HIST-007：未歸檔直接刪除 `- [ ]` 拒存；轉 `[x]`、歸檔至 archive/、移入定了不做、保留核心微調、或帶理由特批放行。"""
    with _short_work_dir(tmp_path) as work_dir:
        state, env = _iso_git_env(work_dir)
        p = status_mod.project_now_path("Demo", state=state, ensure=True, extra_env=env)
        now_f = Path(p["path"])

        v1 = (
            "# Demo 2026-12-16 10:00\n\n"
            "## 完工路徑\n\n"
            "- [ ] 完成跨平台整合端對端自動化驗證之資料庫遷移流程\n"
            "- [ ] 完成跨平台整合端對端自動化驗證之權限控管檢查\n\n"
            "## 不滿意待改\n\n"
            "- [ ] 舊版預覽缺版本號 -> 容易誤結案 -> 強制核對版本\n"
            "- [ ] 調查背景快取鎖定問題\n\n"
            "## 定了不做\n\n"
            "- 無\n"
        )
        now_f.write_text(v1, encoding="utf-8")
        r_v1 = status_mod.save_status(state=state, message="v1", rel_paths=["Demo/NOW.md"], extra_env=env)
        assert r_v1["ok"] is True and r_v1["committed"] is True

        # 1. 反例：刪掉前 16 字相同長句的「權限控管檢查」與「背景快取鎖定」-> 必拒存且精準列出 2 項（不因前 16 字碰撞漏抓）
        v_drop = (
            "# Demo 2026-12-16 10:05\n\n"
            "## 完工路徑\n\n"
            "- [ ] 完成跨平台整合端對端自動化驗證之資料庫遷移流程（進行中）\n\n"
            "## 不滿意待改\n\n"
            "- [x] 舊版預覽缺版本號 -> 容易誤結案 -> 強制核對版本（已合併）\n\n"
            "## 定了不做\n\n"
            "- 無\n"
        )
        now_f.write_text(v_drop, encoding="utf-8")
        r_block = status_mod.save_status(state=state, message="drop", rel_paths=["Demo/NOW.md"], extra_env=env)
        assert r_block["ok"] is False and r_block["committed"] is False
        dropped = r_block["dropped_unchecked"][0]["items"]
        assert len(dropped) == 2
        assert any("權限控管檢查" in x for x in dropped) and any("背景快取鎖定" in x for x in dropped)

        # 2. 帶 allow_drop_unchecked 但缺理由 -> 仍拒存
        r_no_reason = status_mod.save_status(
            state=state, message="drop no reason", rel_paths=["Demo/NOW.md"], allow_drop_unchecked=True, extra_env=env
        )
        assert r_no_reason["ok"] is False and r_no_reason["committed"] is False

        # 3. 正例：把「權限控管檢查」移進定了不做、把「背景快取鎖定」封存進 archive/NOW-20261216.md -> 放行且提示未提交歸檔檔
        arch_f = now_f.parent / "archive" / "NOW-20261216.md"
        arch_f.parent.mkdir(parents=True, exist_ok=True)
        arch_f.write_text("# 封存\n- [ ] 調查背景快取鎖定問題\n", encoding="utf-8")
        v_ok = v_drop.replace("## 定了不做\n\n- 無\n", "## 定了不做\n\n- 2026-12-16 完成跨平台整合端對端自動化驗證之權限控管檢查（改以新方案取代）\n")
        now_f.write_text(v_ok, encoding="utf-8")
        r_ok = status_mod.save_status(state=state, message="v2 ok", rel_paths=["Demo/NOW.md"], extra_env=env)
        assert r_ok["ok"] is True and r_ok["committed"] is True
        assert any("Demo/archive/" in w for w in r_ok.get("warnings") or [])

        # 4. 反例：直接刪掉整個 NOW.md（上一版仍有未勾選項目）-> 拒存
        now_f.unlink()
        r_unlink = status_mod.save_status(state=state, message="delete now", rel_paths=["Demo/NOW.md"], extra_env=env)
        assert r_unlink["ok"] is False and r_unlink["committed"] is False

        # 5. 正例：明確傳 allow_drop_unchecked + drop_reason 才放行
        r_allow = status_mod.save_status(
            state=state,
            message="drop with reason",
            rel_paths=["Demo/NOW.md"],
            allow_drop_unchecked=True,
            drop_reason="專案已結案退役",
            extra_env=env,
        )
        assert r_allow["ok"] is True and r_allow["committed"] is True
        assert any("專案已結案退役" in w for w in r_allow.get("warnings") or [])

        # 6. 中文專案代號一樣受防丟守衛保護
        p_zh = Path(status_mod.project_now_path("中文專案", state=state, ensure=True, extra_env=env)["path"])
        p_zh.write_text("# 中文專案\n\n## 完工路徑\n- [ ] 補齊離線備份驗證\n", encoding="utf-8")
        assert status_mod.save_status(state=state, message="zh v1", rel_paths=["中文專案/NOW.md"], extra_env=env)["ok"] is True
        p_zh.write_text("# 中文專案\n\n## 完工路徑\n- 無\n", encoding="utf-8")
        r_zh_drop = status_mod.save_status(state=state, message="zh drop", rel_paths=["中文專案/NOW.md"], extra_env=env)
        assert r_zh_drop["ok"] is False and r_zh_drop["committed"] is False

        # 7. 短條目（< 6 字）被刪時不得因另一條長句含該短詞而誤放行；但轉 [x] 加括號備註可正常放行
        p_short = Path(status_mod.project_now_path("ShortItem", state=state, ensure=True, extra_env=env)["path"])
        p_short.write_text("# ShortItem\n\n## 完工路徑\n- [ ] 補測試\n- [ ] 整理整合測試報告\n", encoding="utf-8")
        assert status_mod.save_status(state=state, message="short v1", rel_paths=["ShortItem/NOW.md"], extra_env=env)["ok"] is True
        p_short.write_text("# ShortItem\n\n## 完工路徑\n- [x] 整理整合補測試報告\n", encoding="utf-8")
        r_short_drop = status_mod.save_status(state=state, message="short drop", rel_paths=["ShortItem/NOW.md"], extra_env=env)
        assert r_short_drop["ok"] is False and r_short_drop["committed"] is False
        p_short.write_text("# ShortItem\n\n## 完工路徑\n- [x] 補測試（已完成）\n- [x] 整理整合測試報告\n", encoding="utf-8")
        r_short_ok = status_mod.save_status(state=state, message="short ok", rel_paths=["ShortItem/NOW.md"], extra_env=env)
        assert r_short_ok["ok"] is True and r_short_ok["committed"] is True


def test_save_push_isolated_with_dirty_other_project_behind_zero_ahead_and_conflict(tmp_path: Path) -> None:
    """H6：他案有未提交修改／未追蹤檔時，單案 save --path --push 在 behind=0 直接快轉推、behind>0 自動 autostash 整合、真衝突安全中止不丟他案修改。"""
    with _short_work_dir(tmp_path) as work_dir:
        state, env = _iso_git_env(work_dir)
        bare = work_dir / "remote.git"
        bare.mkdir()
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "--bare", "-b", "main", "--quiet", "."], cwd=str(bare), env=env, check=True)

        p_demo = Path(status_mod.project_now_path("Demo", state=state, ensure=True, extra_env=env)["path"])
        p_other = Path(status_mod.project_now_path("OtherProj", state=state, ensure=True, extra_env=env)["path"])
        sdir = status_mod.status_dir(state)
        rel_bare = os.path.relpath(bare, sdir)
        r_bind = status_mod.bind_remote(rel_bare, state=state, extra_env=env)
        assert r_bind["ok"] is True and r_bind["pushed"] is True

        # 製造他案未提交變更與未追蹤檔
        dirty_other_text = p_other.read_text(encoding="utf-8") + "\n- 他案未提交修改必須原樣保留\n"
        p_other.write_text(dirty_other_text, encoding="utf-8")
        untracked_other = p_other.parent / "draft.md"
        untracked_other.write_text("untracked note\n", encoding="utf-8")

        # 情境 A（behind == 0）：單案推送成功，他案未提交變更零變動且未進遠端 commit
        p_demo.write_text(p_demo.read_text(encoding="utf-8") + "\n- 本案更新 1\n", encoding="utf-8")
        r_push_a = status_mod.save_status(
            state=state, message="status(Demo): 更新 1", rel_paths=["Demo/NOW.md"], push=True, extra_env=env
        )
        assert r_push_a["ok"] is True and r_push_a["committed"] is True and r_push_a["pushed"] is True
        assert p_other.read_text(encoding="utf-8") == dirty_other_text
        assert untracked_other.read_text(encoding="utf-8") == "untracked note\n"
        remote_other = subprocess.check_output(
            ["git", "--git-dir=.", "show", "main:OtherProj/NOW.md"], cwd=str(bare), env=env
        ).decode("utf-8")
        assert "他案未提交修改" not in remote_other

        # 情境 B（behind == 1）：另一台機器推了 PeerProj/NOW.md 到遠端，本機在他案維持髒狀態下單案推送仍成功
        peer = work_dir / "peer_clone"
        subprocess.run(["git", "-c", "core.longpaths=true", "clone", "--quiet", str(bare), str(peer)], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "config", "user.name", "Peer"], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "config", "user.email", "peer@example.com"], env=env, check=True)
        (peer / "PeerProj").mkdir()
        (peer / "PeerProj" / "NOW.md").write_text("# PeerProj\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(peer), "add", "PeerProj/NOW.md"], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "commit", "-q", "-m", "peer update"], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "push", "-q", "origin", "main"], env=env, check=True)

        p_demo.write_text(p_demo.read_text(encoding="utf-8") + "\n- 本案更新 2\n", encoding="utf-8")
        r_push_b = status_mod.save_status(
            state=state, message="status(Demo): 更新 2", rel_paths=["Demo/NOW.md"], push=True, extra_env=env
        )
        assert r_push_b["ok"] is True and r_push_b["committed"] is True and r_push_b["pushed"] is True
        assert p_other.read_text(encoding="utf-8") == dirty_other_text
        assert untracked_other.read_text(encoding="utf-8") == "untracked note\n"
        assert (sdir / "PeerProj" / "NOW.md").is_file()

        # 情境 C（真衝突）：遠端改寫 Demo/NOW.md 同一處造成 rebase 衝突 -> 自動中止，本機 commit 與他案未提交修改均完好
        subprocess.run(["git", "-C", str(peer), "pull", "--quiet", "--rebase"], env=env, check=True)
        (peer / "Demo" / "NOW.md").write_text("# Demo 遠端衝突版本\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(peer), "add", "Demo/NOW.md"], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "commit", "-q", "-m", "remote conflict"], env=env, check=True)
        subprocess.run(["git", "-C", str(peer), "push", "-q", "origin", "main"], env=env, check=True)

        p_demo.write_text("# Demo 本機衝突版本\n", encoding="utf-8")
        r_conf = status_mod.save_status(
            state=state, message="status(Demo): 本機衝突", rel_paths=["Demo/NOW.md"], push=True, extra_env=env
        )
        assert r_conf["ok"] is False and r_conf["committed"] is True and r_conf["pushed"] is False
        assert p_other.read_text(encoding="utf-8") == dirty_other_text
        assert untracked_other.read_text(encoding="utf-8") == "untracked note\n"
