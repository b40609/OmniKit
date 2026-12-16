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


def test_r1_review_regressions_staged_preservation_conflict_abort_and_guard_bypasses(tmp_path: Path) -> None:
    """PR #109 R1 回歸：H1 衝突禁推無未合併索引、H2 保護他案已暫存 STAGED 與工作檔 LOCAL、P2 訊息誠實、G1 一對一配對不碰撞、G2 rename 來源檢查、G3 BOM 處理、G4 NTFS junction 拒認。"""
    with _short_work_dir(tmp_path) as work_dir:
        def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "core.longpaths=true", "-c", "user.name=Demo", "-c", "user.email=demo@example.com", *args],
                cwd=str(cwd),
                env=env,
                encoding="utf-8",
                errors="replace",
                stderr=subprocess.STDOUT,
            ).rstrip()

        # H1 / H2 / P2：覆蓋 equal / clean / stash / untracked / same 五組情境
        for case in ("equal", "clean", "stash", "untracked", "same"):
            sub = work_dir / f"case_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            bare, peer = sub / "remote.git", sub / "peer"
            for rel, body in (
                ("A/NOW.md", "baseA\n"),
                ("B/NOW.md", "baseB\n"),
                ("B/delete.md", "old\n"),
                ("B/dirty.md", "old\n"),
            ):
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            _git(sub, env, "init", "--bare", "-q", "-b", "main", "remote.git")
            assert status_mod.bind_remote(os.path.relpath(bare, sdir), state=state, extra_env=env)["ok"] is True

            if case != "equal":
                _git(sub, env, "clone", "-q", "remote.git", "peer")
                remote_rel = {"stash": "B/NOW.md", "untracked": "B/draft.md", "same": "A/NOW.md"}.get(case, "peer.md")
                rf = peer / remote_rel
                rf.parent.mkdir(parents=True, exist_ok=True)
                rf.write_text("REMOTE\n", encoding="utf-8")
                _git(peer, env, "add", "-A")
                _git(peer, env, "commit", "-qm", "peer")
                _git(peer, env, "push", "-q")

            (sdir / "B" / "NOW.md").write_text("STAGED\n", encoding="utf-8")
            _git(sdir, env, "add", "B/NOW.md")
            (sdir / "B" / "NOW.md").write_text("LOCAL\n", encoding="utf-8")
            (sdir / "B" / "dirty.md").write_text("dirty\n", encoding="utf-8")
            (sdir / "B" / "delete.md").unlink()
            (sdir / "B" / "draft.md").write_text("DRAFT\n", encoding="utf-8")
            (sdir / "A" / "NOW.md").write_text("localA\n", encoding="utf-8")

            before_b = _git(sdir, env, "status", "--porcelain", "--", "B")
            assert _git(sdir, env, "show", ":B/NOW.md") == "STAGED"

            res = status_mod.save_status(state=state, rel_paths=["A/NOW.md"], message="test", push=True, extra_env=env)
            after_b = _git(sdir, env, "status", "--porcelain", "--", "B")
            unmerged = _git(sdir, env, "ls-files", "-u")
            stash_list = _git(sdir, env, "stash", "list")
            remote_a = _git(bare, env, "show", "main:A/NOW.md")

            assert unmerged == ""
            assert stash_list == ""
            assert not list((sdir / ".git").glob("rebase-*"))
            assert after_b == before_b
            assert _git(sdir, env, "show", ":B/NOW.md") == "STAGED"
            assert (sdir / "B" / "NOW.md").read_text(encoding="utf-8").strip() == "LOCAL"
            assert (sdir / "B" / "draft.md").read_text(encoding="utf-8").strip() == "DRAFT"
            assert not (sdir / "B" / "delete.md").exists()
            assert (sdir / "B" / "dirty.md").read_text(encoding="utf-8").strip() == "dirty"

            if case in ("equal", "clean"):
                assert res["ok"] is True and res["pushed"] is True and remote_a == "localA"
                if case == "clean":
                    assert (sdir / "peer.md").is_file()
            else:
                expected_remote_a = "REMOTE" if case == "same" else "baseA"
                assert res["ok"] is False and res["pushed"] is False and remote_a == expected_remote_a
                if case == "untracked":
                    assert "已保留於 git stash" not in res["note"]

        # G1 / G2 / G3 / G4：防丟守衛 4 類漏判回歸
        task = "- [ ] 備份資料庫到異地"
        prefix = "- [ ] 執行整合測試："
        link = "- [ ] [登入驗收流程](https://example.com) "
        header = "# Demo\n" + ("line\n" * 40)
        guard_cases = [
            ("G1-topic", f"{prefix}登入\n{prefix}結帳\n", f"{prefix}登入\n"),
            ("G1-link", f"{link}桌機版\n{link}手機版\n", f"{link}桌機版\n"),
            ("G1-count", f"{task}\n{task}\n", f"{task}\n"),
            ("G2", f"{header}{task}\n", header),
            ("G3", f"\ufeff{task}\n", "# empty\n"),
            ("G4", f"{task}\n", "# empty\n"),
        ]
        for label, old_txt, new_txt in guard_cases:
            sub = work_dir / f"guard_{label}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            now_f = sdir / "Demo" / "NOW.md"
            now_f.parent.mkdir(parents=True, exist_ok=True)
            now_f.write_bytes(old_txt.encode("utf-8"))
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True

            paths: list[str] | None = ["Demo/NOW.md"]
            if label == "G2":
                _git(sdir, env, "mv", "Demo/NOW.md", "Demo/notes.md")
                (now_f.parent / "notes.md").write_text(new_txt, encoding="utf-8")
                _git(sdir, env, "add", "Demo/notes.md")
                paths = None
            else:
                now_f.write_text(new_txt, encoding="utf-8")

            if label == "G4":
                ext_dir = sub / "other"
                ext_dir.mkdir(parents=True, exist_ok=True)
                (ext_dir / "a.md").write_text(f"{task}\n", encoding="utf-8")
                if os.name == "nt":
                    subprocess.run(
                        ["cmd", "/d", "/c", "mklink", "/J", str(now_f.parent / "archive"), str(ext_dir)],
                        cwd=str(sdir),
                        env=env,
                        check=True,
                        capture_output=True,
                    )
                else:
                    (now_f.parent / "archive").symlink_to(ext_dir, target_is_directory=True)

            r_guard = status_mod.save_status(state=state, rel_paths=paths, message=f"test-{label}", extra_env=env)
            assert r_guard["ok"] is False and r_guard["committed"] is False, (label, r_guard)


def test_r2_review_regressions_literal_pathspecs_pre_unmerged_renames_wontdo_and_proj_junction(tmp_path: Path) -> None:
    """PR #109 R2 五項 P1 回歸：中括號字面路徑不誤傷他案、暫存前先擋未合併索引、遠端改名拆增刪、定了不做勾選項不重複計數、專案層 junction 拒讀拒存。"""
    with _short_work_dir(tmp_path) as work_dir:
        def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "core.longpaths=true", "-c", "user.name=Demo", "-c", "user.email=demo@example.com", *args],
                cwd=str(cwd),
                env=env,
                encoding="utf-8",
                errors="replace",
                stderr=subprocess.STDOUT,
            ).rstrip()

        # 1. 定了不做勾選項不雙計 + 專案層 junction 拒存且不讀外部大檔
        task = "- [ ] 備份資料庫到異地"
        done_wont = "## 定了不做\n- [x] 備份資料庫到異地"
        for case in ("double", "prior-wont", "project-junction", "project-large"):
            sub = work_dir / f"r2_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            now_f = sdir / "Demo" / "NOW.md"
            now_f.parent.mkdir(parents=True, exist_ok=True)
            extra_old = {"double": f"\n{task}", "prior-wont": f"\n{done_wont}"}.get(case, "")
            now_f.write_text(f"{task}{extra_old}\n", encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            if case.startswith("project-"):
                other = sub / "other"
                now_f.parent.rename(other)
                if os.name == "nt":
                    subprocess.run(
                        ["cmd", "/d", "/c", "mklink", "/J", str(now_f.parent), str(other)],
                        cwd=str(sdir),
                        env=env,
                        capture_output=True,
                        check=True,
                    )
                else:
                    now_f.parent.symlink_to(other, target_is_directory=True)
                assert status_mod._safe_rel_in_sdir(sdir, "Demo/NOW.md") is None
                (other / "NOW.md").write_text(("X" * 7000 if case == "project-large" else "# empty") + "\n", encoding="utf-8")
            else:
                now_f.write_text(f"{done_wont}\n", encoding="utf-8")
            r = status_mod.save_status(state=state, rel_paths=["Demo/NOW.md"], message=f"r2-{case}", extra_env=env)
            assert r["ok"] is False and r["committed"] is False and "oversize" not in r, (case, r)

        # 2. 暫存前先檢查未合併索引（merge / stash-pop）
        for case in ("merge", "stash-pop"):
            sub = work_dir / f"r2_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            bare = sub / "remote.git"
            for rel, body in (("A/NOW.md", "baseA\n"), ("B/NOW.md", "baseB\n")):
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            _git(sub, env, "init", "--bare", "-q", "-b", "main", "remote.git")
            assert status_mod.bind_remote(os.path.relpath(bare, sdir), state=state, extra_env=env)["ok"] is True
            b = sdir / "B" / "NOW.md"
            if case == "merge":
                _git(sdir, env, "checkout", "-qb", "side")
                b.write_text("side\n", encoding="utf-8")
                _git(sdir, env, "commit", "-qam", "side")
                _git(sdir, env, "checkout", "-q", "main")
            else:
                b.write_text("side\n", encoding="utf-8")
                _git(sdir, env, "stash", "push", "-q")
            b.write_text("ours\n", encoding="utf-8")
            _git(sdir, env, "commit", "-qam", "ours")
            try:
                _git(sdir, env, "merge", "side") if case == "merge" else _git(sdir, env, "stash", "pop")
            except subprocess.CalledProcessError:
                pass
            unmerged_before = _git(sdir, env, "ls-files", "-u")
            assert unmerged_before and "<<<<<<<" in b.read_text(encoding="utf-8")
            r = status_mod.save_status(
                state=state, rel_paths=None if case == "merge" else ["B/NOW.md"], message="test", push=True, extra_env=env
            )
            assert r["ok"] is False and r["committed"] is False and r["pushed"] is False, (case, r)
            assert _git(sdir, env, "ls-files", "-u") == unmerged_before

        # 3. 遠端中括號檔名（glob / globdel）與遠端改名（renameB / rename）
        for case in ("glob", "globdel", "renameB", "rename"):
            sub = work_dir / f"r2_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            bare, peer = sub / "remote.git", sub / "peer"
            init_files = [("A/NOW.md", "baseA\n"), ("B/NOW.md", "baseB\n"), ("C/old.md", "unique\n")]
            if case == "globdel":
                init_files.append(("B/[N]OW.md", "match\n"))
            for rel, body in init_files:
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            _git(sub, env, "init", "--bare", "-q", "-b", "main", "remote.git")
            assert status_mod.bind_remote(os.path.relpath(bare, sdir), state=state, extra_env=env)["ok"] is True
            _git(sub, env, "clone", "-q", "remote.git", "peer")
            if case == "glob":
                (peer / "B" / "[N]OW.md").write_text("REMOTE\n", encoding="utf-8")
            elif case == "globdel":
                (peer / "B" / "[N]OW.md").unlink()
            elif case == "renameB":
                _git(peer, env, "mv", "B/NOW.md", "B/notes.md")
            elif case == "rename":
                _git(peer, env, "mv", "C/old.md", "C/new.md")
            _git(peer, env, "add", "-A")
            _git(peer, env, "commit", "-qm", "peer")
            _git(peer, env, "push", "-q")
            remote0 = _git(bare, env, "rev-parse", "main")

            b = sdir / "B" / "NOW.md"
            b.write_text("STAGED\n", encoding="utf-8")
            _git(sdir, env, "add", "B/NOW.md")
            b.write_text("LOCAL\n", encoding="utf-8")
            (sdir / "A" / "NOW.md").write_text("localA\n", encoding="utf-8")

            r = status_mod.save_status(state=state, rel_paths=["A/NOW.md"], message="test", push=True, extra_env=env)
            assert _git(sdir, env, "show", ":B/NOW.md") == "STAGED", (case, r)
            assert b.read_text(encoding="utf-8").strip() == "LOCAL", (case, r)
            if case == "renameB":
                assert r["ok"] is False and r["pushed"] is False and _git(bare, env, "rev-parse", "main") == remote0
            else:
                assert r["ok"] is True and r["pushed"] is True
                if case == "rename":
                    assert not (sdir / "C" / "old.md").exists()
                    assert (sdir / "C" / "new.md").is_file()
                    assert _git(sdir, env, "status", "--porcelain", "--", "C") == ""


def test_r3_review_regressions_junction_all_files_ignored_draft_typechange_and_concurrent_edit(
    tmp_path: Path, monkeypatch
) -> None:
    """PR #109 R3 末輪四項 P1 回歸：接合點對非 NOW.md 之 glob／all／sync 全攔、變基期間並發修改不覆寫、被忽略草稿不覆寫、遠端檔案類型變更 T 乾淨同步。"""
    with _short_work_dir(tmp_path) as work_dir:
        def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "core.longpaths=true", "-c", "user.name=Demo", "-c", "user.email=demo@example.com", *args],
                cwd=str(cwd),
                env=env,
                encoding="utf-8",
                errors="replace",
                stderr=subprocess.STDOUT,
            ).rstrip()

        # P1-1：接合點對 glob / all / literal / sync 四組情境均絕不將外部檔案推送或覆寫
        for case in ("glob", "all", "literal", "sync"):
            sub = work_dir / f"r3a_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            bare, peer = sub / "remote.git", sub / "peer"
            for rel, body in (("A/NOW.md", "baseA\n"), ("Demo/NOW.md", "base\n"), ("Demo/notes.md", "base\n")):
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            _git(sub, env, "init", "--bare", "-q", "-b", "main", "remote.git")
            assert status_mod.bind_remote(os.path.relpath(bare, sdir), state=state, extra_env=env)["ok"] is True

            other = sub / "other"
            (sdir / "Demo").rename(other)
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(sdir / "Demo"), str(other)],
                    cwd=str(sdir),
                    env=env,
                    capture_output=True,
                    check=True,
                )
            else:
                (sdir / "Demo").symlink_to(other, target_is_directory=True)
            ext = other / "notes.md"
            if case == "sync":
                _git(sub, env, "clone", "-q", "remote.git", "peer")
                (peer / "Demo" / "notes.md").write_text("REMOTE\n", encoding="utf-8")
                _git(peer, env, "commit", "-qam", "peer")
                _git(peer, env, "push", "-q")
                (sdir / "A" / "NOW.md").write_text("localA\n", encoding="utf-8")
                (sdir / "B").mkdir(parents=True, exist_ok=True)
                (sdir / "B" / "draft.md").write_text("dirty\n", encoding="utf-8")
            else:
                ext.write_text("OUTSIDE\n", encoding="utf-8")
            paths = {"glob": ["Demo/*.md"], "all": None, "literal": ["Demo/notes.md"], "sync": ["A/NOW.md"]}[case]
            before_bytes = ext.read_bytes()
            r = status_mod.save_status(state=state, rel_paths=paths, message="test", push=True, extra_env=env)
            assert r["ok"] is False and r["pushed"] is False, (case, r)
            assert _git(bare, env, "show", "main:Demo/notes.md") != "OUTSIDE"
            assert ext.read_bytes() == before_bytes

        # P1-2 / P1-3 / P1-4：被忽略草稿、遠端型別變更 T、變基期間外部並發編輯
        for case in ("ignored", "type", "edit"):
            sub = work_dir / f"r3b_{case}"
            state, env = _iso_git_env(sub)
            sdir = status_mod.status_dir(state)
            bare, peer = sub / "remote.git", sub / "peer"
            p = "C/old.md"
            for rel, body in (("A/NOW.md", "baseA\n"), ("B/NOW.md", "baseB\n"), (p, "old\n"), ("C/new.md", "target\n")):
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            assert status_mod.init_status(state=state, extra_env=env)["ok"] is True
            _git(sub, env, "init", "--bare", "-q", "-b", "main", "remote.git")
            assert status_mod.bind_remote(os.path.relpath(bare, sdir), state=state, extra_env=env)["ok"] is True
            _git(sub, env, "clone", "-q", "remote.git", "peer")

            if case == "ignored":
                excl_f = sdir / ".git" / "info" / "exclude"
                excl_f.parent.mkdir(parents=True, exist_ok=True)
                excl_f.write_bytes(b"B/draft.md\n")
                (sdir / "B" / "draft.md").write_bytes(b"DRAFT\n")
                (peer / "B" / "draft.md").write_bytes(b"REMOTE\n")
            if case == "edit":
                (peer / p).write_text("REMOTE\n", encoding="utf-8")
            if case == "type":
                link_f = sub / "link-text"
                link_f.write_bytes(b"new.md")
                oid = _git(peer, env, "hash-object", "-w", str(link_f))
                _git(peer, env, "update-index", "--add", "--cacheinfo", f"120000,{oid},{p}")
            else:
                _git(peer, env, "add", "-A")
            _git(peer, env, "commit", "-qm", "peer")
            _git(peer, env, "push", "-q")

            b = sdir / "B" / "NOW.md"
            b.write_text("STAGED\n", encoding="utf-8")
            _git(sdir, env, "add", "B/NOW.md")
            b.write_text("LOCAL\n", encoding="utf-8")
            (sdir / "A" / "NOW.md").write_text("localA\n", encoding="utf-8")

            real_run_git = status_mod._run_git

            def _wrap_run_git(repo, args, _real=real_run_git, _case=case, _sdir=sdir, _env=env, _p=p, **kw):
                res_g = _real(repo, args, **kw)
                if _case == "edit" and args[:2] == ["worktree", "add"] and res_g[0] == 0:
                    (_sdir / _p).write_bytes(b"DURING REBASE\n")
                    _git(_sdir, _env, "add", _p)
                    (_sdir / _p).write_bytes(b"LOCAL DIRTY\n")
                return res_g

            monkeypatch.setattr(status_mod, "_run_git", _wrap_run_git)
            r = status_mod.save_status(state=state, rel_paths=["A/NOW.md"], message="test", push=True, extra_env=env)
            monkeypatch.setattr(status_mod, "_run_git", real_run_git)

            assert _git(sdir, env, "show", ":B/NOW.md") == "STAGED"
            assert b.read_text(encoding="utf-8").strip() == "LOCAL"
            assert _git(sdir, env, "worktree", "list", "--porcelain").count("worktree ") == 1
            if case == "ignored":
                assert r["ok"] is False and r["pushed"] is False
                assert (sdir / "B" / "draft.md").read_bytes() == b"DRAFT\n"
            elif case == "edit":
                assert r["ok"] is False and r["pushed"] is False
                assert _git(sdir, env, "show", f":{p}") == "DURING REBASE"
                assert (sdir / p).read_bytes() == b"LOCAL DIRTY\n"
            elif case == "type":
                assert r["ok"] is True and r["pushed"] is True
                assert _git(sdir, env, "status", "--porcelain", "--", "C") == ""
                assert "120000" in _git(sdir, env, "ls-files", "--stage", p)
                assert "120000" in _git(bare, env, "ls-tree", "main", p)