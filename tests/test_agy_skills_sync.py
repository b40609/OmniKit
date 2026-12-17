from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))

import doctor
import edition
import homes
import sync


def _seed_repo(repo: Path) -> None:
    (repo / "data" / "rules").mkdir(parents=True)
    (repo / "data" / "rules" / "baseline.md").write_text("# 安全底線\n", encoding="utf-8")
    (repo / "data" / "profiles" / "default").mkdir(parents=True)
    (repo / "data" / "profiles" / "default" / "AGENTS.md").write_text("# default\n", encoding="utf-8")
    (repo / "data" / "harness").mkdir(parents=True)
    (repo / "data" / "harness" / "claude-allow.txt").write_text("", encoding="utf-8")
    (repo / "data" / "harness" / "claude-allow-retired.txt").write_text("", encoding="utf-8")
    (repo / "data" / "mcp").mkdir(parents=True)
    (repo / "data" / "mcp" / "servers.yaml").write_text("servers: {}\n", encoding="utf-8")
    (repo / "data" / "omnikit.yaml").write_text("marketplace: omnikit-b40609\n", encoding="utf-8")

    auto_sd = repo / "engine" / "skills" / "omnikit-handoff"
    auto_sd.mkdir(parents=True)
    (auto_sd / "SKILL.md").write_text("---\nname: omnikit-handoff\ndescription: auto skill\n---\n", encoding="utf-8")

    manual_sd = repo / "engine" / "skills" / "omnikit-setup"
    manual_sd.mkdir(parents=True)
    (manual_sd / "SKILL.md").write_text(
        "---\nname: omnikit-setup\ndescription: manual skill\ndisable-model-invocation: true\n---\n",
        encoding="utf-8",
    )


def test_agy_skills_path_no_leading_drive_slash_and_migrates_legacy(tmp_path: Path) -> None:
    home, repo, state = tmp_path / "home", tmp_path / "repo", tmp_path / "state"
    (home / ".gemini" / "config").mkdir(parents=True)
    _seed_repo(repo)
    edition.set_edition(state, "dev")
    (state / "config.json").write_text(json.dumps({"dev_link": True, "profile": "default"}), encoding="utf-8")

    skills_dir = repo / "engine" / "skills"
    want_path = sync.agy_posix_skills_path(skills_dir)
    if os.name == "nt":
        assert not want_path.startswith("/"), f"Windows 下不可帶前導斜線：{want_path}"
        assert want_path[1:3] == ":/"
    else:
        assert want_path.startswith("/")

    # 預先寫入舊版帶前導斜線的 /C:/... 壞路徑與使用者自訂項目，驗證無損遷移不留殘影
    legacy_path = ("/" + want_path) if not want_path.startswith("/") else want_path
    sj = home / ".gemini" / "config" / "skills.json"
    sj.write_text(
        json.dumps({"entries": [{"path": "~/my-team-skills"}, {"path": legacy_path}]}),
        encoding="utf-8",
    )

    iso_env = homes.isolated_environ(home)
    env = sync.Env(home=home, repo=repo, state=state, which=lambda _: None, environ=iso_env)
    diffs = sync.sync_antigravity_skills(env, skills_dir, {"omnikit-setup"})
    assert any("Antigravity skills.json" in d for d in diffs)

    doc = json.loads(sj.read_text(encoding="utf-8"))
    assert doc["entries"] == [
        {"path": "~/my-team-skills"},
        {"path": want_path, "exclude": ["omnikit-setup"]},
    ]


def test_agy_skills_syncs_all_t3_instances_and_doctor_detects_missing_or_stale(tmp_path: Path) -> None:
    home, repo, state = tmp_path / "home", tmp_path / "repo", tmp_path / "state"
    (home / ".gemini" / "config").mkdir(parents=True)
    _seed_repo(repo)
    edition.set_edition(state, "dev")
    (state / "config.json").write_text(json.dumps({"dev_link": True, "profile": "default"}), encoding="utf-8")

    t3_settings = home / ".t3" / "userdata" / "settings.json"
    t3_settings.parent.mkdir(parents=True)
    t3_settings.write_text(
        json.dumps(
            {
                "providerInstances": {
                    "ag_alpha": {"driver": "antigravity"},
                    "ag_beta": {"driver": "antigravity"},
                    "ag_corrupt": {"driver": "antigravity"},
                }
            }
        ),
        encoding="utf-8",
    )
    iso_env = homes.isolated_environ(home)
    dir_alpha = homes.t3_antigravity_dir(home, "ag_alpha", iso_env)
    dir_beta = homes.t3_antigravity_dir(home, "ag_beta", iso_env)
    dir_corrupt = homes.t3_antigravity_dir(home, "ag_corrupt", iso_env)
    for d in (dir_alpha, dir_beta, dir_corrupt):
        (d / "config").mkdir(parents=True)

    skills_dir = repo / "engine" / "skills"
    want_path = sync.agy_posix_skills_path(skills_dir)
    legacy_path = ("/" + want_path) if not want_path.startswith("/") else (want_path + "/")

    # ~/.gemini 已是新版，但 ag_alpha 缺 skills.json、ag_beta 停在舊版且無 .t3-rule-copies.json 的 skills 鍵、ag_corrupt 為壞檔
    (home / ".gemini" / "config" / "skills.json").write_text(
        json.dumps({"entries": [{"path": want_path}]}),
        encoding="utf-8",
    )
    old_beta_raw = json.dumps({"entries": [{"path": legacy_path}]})
    (dir_beta / "config" / "skills.json").write_text(old_beta_raw, encoding="utf-8")
    (dir_beta / sync.T3_RULE_RECORD).write_text(json.dumps({"AGENTS.md": "# a\n"}), encoding="utf-8")
    (dir_corrupt / "config" / "skills.json").write_text("{corrupt-json", encoding="utf-8")

    # 1. 新版 T3 未把 config/skills.json 寫入 .t3-rule-copies.json 時，僅差舊 OmniKit 參照應判為 pending 而非 stuck
    pending_b, stuck_b = sync.t3_rule_copy_state(dir_beta, home / ".gemini")
    assert pending_b == ["config/skills.json"] and stuck_b == []

    # 2. doctor.check_skills 必須抓出 T3 實例缺檔／過期，不可因 ~/.gemini 正確就假亮綠燈
    env = sync.Env(home=home, repo=repo, state=state, which=lambda _: None, environ=iso_env)
    rows_before = doctor.check_skills(env, ["antigravity"], [], [])
    ag_sk_row = next(r for r in rows_before if r["agent"] == "Antigravity" and r["item"] == "config/skills.json")
    assert ag_sk_row["status"] == doctor.FAIL
    assert "ag_alpha" in ag_sk_row["detail"] and "ag_beta" in ag_sk_row["detail"]

    # 3. 給 ag_alpha 舊版 .t3-rule-copies.json 含 config/skills.json 鍵，驗證同步後會一併刷新該記錄鍵
    (dir_alpha / sync.T3_RULE_RECORD).write_text(
        json.dumps({"AGENTS.md": "# a\n", "config/skills.json": old_beta_raw}),
        encoding="utf-8",
    )
    diffs = sync.sync_antigravity_skills(env, skills_dir, set())
    assert any("警告" in d for d in diffs)
    assert (dir_corrupt / "config" / "skills.json").read_text(encoding="utf-8") == "{corrupt-json"
    assert json.loads((dir_alpha / "config" / "skills.json").read_text(encoding="utf-8")) == {
        "entries": [{"path": want_path}]
    }
    assert json.loads((dir_beta / "config" / "skills.json").read_text(encoding="utf-8")) == {
        "entries": [{"path": want_path}]
    }
    alpha_rec = json.loads((dir_alpha / sync.T3_RULE_RECORD).read_text(encoding="utf-8"))
    assert alpha_rec["config/skills.json"] == (dir_alpha / "config" / "skills.json").read_text(encoding="utf-8")

    # 修好壞檔後再同步，doctor 轉為 OK，check_only 回 0 差異
    (dir_corrupt / "config" / "skills.json").write_text(
        json.dumps({"entries": [{"path": "~/keep-custom"}]}),
        encoding="utf-8",
    )
    sync.sync_antigravity_skills(env, skills_dir, set())
    assert sync.sync_antigravity_skills(env, skills_dir, set(), check_only=True) == []
    rows_after = doctor.check_skills(env, ["antigravity"], [], [])
    ag_sk_ok = next(r for r in rows_after if r["agent"] == "Antigravity" and r["item"] == "config/skills.json")
    assert ag_sk_ok["status"] == doctor.OK

    # 4. disconnect 乾淨移除各實例 OmniKit 參照，並保留使用者自訂 ~/keep-custom
    sync.disconnect(env)
    assert not (home / ".gemini" / "config" / "skills.json").exists()
    assert not (dir_alpha / "config" / "skills.json").exists()
    assert not (dir_beta / "config" / "skills.json").exists()
    assert json.loads((dir_corrupt / "config" / "skills.json").read_text(encoding="utf-8")) == {
        "entries": [{"path": "~/keep-custom"}]
    }


def _make_single_t3_case(base: Path, name: str):
    h = base / name
    repo, state = h / "repo", h / "state"
    _seed_repo(repo)
    edition.set_edition(state, "dev")
    (state / "config.json").parent.mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"dev_link": True, "profile": "default"}), encoding="utf-8")
    t3_settings = h / ".t3" / "userdata" / "settings.json"
    t3_settings.parent.mkdir(parents=True, exist_ok=True)
    t3_settings.write_text(
        json.dumps({"providerInstances": {"ag_main": {"driver": "antigravity"}}}),
        encoding="utf-8",
    )
    iso_env = homes.isolated_environ(h)
    env = sync.Env(home=h, repo=repo, state=state, which=lambda _: None, environ=iso_env)
    p = homes.t3_antigravity_dir(h, "ag_main", iso_env)
    (p / "config").mkdir(parents=True, exist_ok=True)
    (h / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
    root = repo / "engine" / "skills"
    want = {"path": sync.agy_posix_skills_path(root)}
    can = h / ".gemini" / "config" / "skills.json"
    dst = p / "config" / "skills.json"
    rec = p / sync.T3_RULE_RECORD
    can.write_text(json.dumps({"entries": [want]}), encoding="utf-8")
    return h, p, env, can, dst, rec, want, root


def test_agy_skills_preserves_third_party_engine_skills_and_hand_edits(tmp_path: Path) -> None:
    # R1 P1-A：第三方 */engine/skills 路徑不得被誤判為 OmniKit，無紀錄實例自訂 exclude 不得被整檔覆寫或新建紀錄
    h_a, p_a, env_a, can_a, dst_a, rec_a, want_a, _ = _make_single_t3_case(tmp_path, "case_a")
    team = {"path": "C:/team/engine/skills"}
    can_a.write_text(json.dumps({"entries": [team, want_a]}), encoding="utf-8")
    dst_a.write_text(json.dumps({"entries": [{**team, "exclude": ["private"]}, want_a]}), encoding="utf-8")

    assert sync.t3_rule_copy_state(p_a, h_a / ".gemini") == ([], ["config/skills.json"])
    rc_a, _ = sync.run_sync(
        env_a, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_a == 0
    assert json.loads(dst_a.read_text(encoding="utf-8"))["entries"][0] == {
        "path": "C:/team/engine/skills",
        "exclude": ["private"],
    }
    assert not rec_a.exists()

    # R1 P1-B：實例已手改（stuck），disconnect 移除 OmniKit 後不可把手改內容寫入同步紀錄讓下次 refresh 覆寫
    h_b, p_b, env_b, can_b, dst_b, rec_b, want_b, _ = _make_single_t3_case(tmp_path, "case_b")
    can_b.write_text(json.dumps({"entries": [{"path": "~/shared"}, want_b]}), encoding="utf-8")
    dst_b.write_text(json.dumps({"entries": [{"path": "~/local"}, want_b]}), encoding="utf-8")
    rec_b.write_text(json.dumps({"config/skills.json": can_b.read_text(encoding="utf-8")}), encoding="utf-8")

    assert sync.t3_rule_copy_state(p_b, h_b / ".gemini") == ([], ["config/skills.json"])
    sync.disconnect(env_b)
    assert [e["path"] for e in json.loads(dst_b.read_text(encoding="utf-8"))["entries"]] == ["~/local"]
    assert sync.t3_rule_copy_state(p_b, h_b / ".gemini") == ([], ["config/skills.json"])
    sync.refresh_t3_rule_copies(h_b, environ=env_b.environ)
    assert [e["path"] for e in json.loads(dst_b.read_text(encoding="utf-8"))["entries"]] == ["~/local"]


def test_agy_skills_per_instance_legacy_guard_and_pending_refresh_order(tmp_path: Path) -> None:
    # R1 P1-C：實例 JSON 損毀遷移失敗時，不得刪除該實例原有的舊版 skill 複製品
    _, p_c, env_c, _, dst_c, _, _, root_c = _make_single_t3_case(tmp_path, "case_c")
    dst_c.write_bytes(b"{bad")
    legacy_c = p_c / "config" / "skills" / "omnikit-handoff"
    legacy_c.mkdir(parents=True, exist_ok=True)
    (legacy_c / "SKILL.md").write_bytes((root_c / "omnikit-handoff" / "SKILL.md").read_bytes())
    (legacy_c / sync.LEGACY_MARKER).write_text("{}", encoding="utf-8")
    (legacy_c / sync.LEGACY_MARKER).write_text(
        json.dumps({"hash": sync._tree_hash(legacy_c)}), encoding="utf-8"
    )

    rc_c, _ = sync.run_sync(
        env_c, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_c == 0
    assert dst_c.read_bytes() == b"{bad"
    assert (legacy_c / "SKILL.md").is_file()
    assert doctor.check_skills(env_c, ["antigravity"], [], [])[0]["status"] == doctor.FAIL

    # R1 P2-D：實例仍完全等於 .t3-rule-copies.json 舊紀錄時，run_sync 優先隨本尊刷新（含非 OmniKit 變更），不卡成 stuck
    h_d, p_d, env_d, can_d, dst_d, rec_d, want_d, _ = _make_single_t3_case(tmp_path, "case_d")
    legacy_want_p = ("/" + want_d["path"]) if not want_d["path"].startswith("/") else (want_d["path"] + "/")
    can_d.write_text(json.dumps({"entries": [{"path": "~/new"}, want_d]}), encoding="utf-8")
    dst_d.write_text(json.dumps({"entries": [{"path": "~/old"}, {"path": legacy_want_p}]}), encoding="utf-8")
    rec_d.write_text(json.dumps({"config/skills.json": dst_d.read_text(encoding="utf-8")}), encoding="utf-8")

    assert sync.t3_rule_copy_state(p_d, h_d / ".gemini") == (["config/skills.json"], [])
    rc_chk_d, _ = sync.run_sync(
        env_d,
        agents_override=["antigravity"],
        do_mcp=False,
        do_rules=False,
        do_user_plugins=False,
        check_only=True,
    )
    assert rc_chk_d == 1
    rc_d, _ = sync.run_sync(
        env_d, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_d == 0
    assert sync.t3_rule_copy_state(p_d, h_d / ".gemini") == ([], [])
    assert [e["path"] for e in json.loads(dst_d.read_text(encoding="utf-8"))["entries"]] == ["~/new", want_d["path"]]
    assert doctor.check_skills(env_d, ["antigravity"], [], [])[0]["status"] == doctor.OK


def test_agy_skills_malformed_schema_and_unmanaged_disconnect_safety(tmp_path: Path) -> None:
    import scan

    # R1 P1-E：entries 非陣列時略過更新與清理並警告，不得當空陣列清空原有內容
    _, _, env_e, _, dst_e, _, _, _ = _make_single_t3_case(tmp_path, "case_e")
    dst_e.write_text(json.dumps({"entries": {"path": "~/local"}}), encoding="utf-8")
    rc_e, notes_e = sync.run_sync(
        env_e, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_e == 0
    assert any("警告" in n for n in notes_e)
    assert json.loads(dst_e.read_text(encoding="utf-8"))["entries"] == {"path": "~/local"}
    dc_notes_e = sync.disconnect(env_e)
    assert any("警告" in n for n in dc_notes_e)
    assert json.loads(dst_e.read_text(encoding="utf-8"))["entries"] == {"path": "~/local"}

    # R1 P2-F：entries 或 exclude 欄位型別異常時，doctor 與 scan 皆不拋 TypeError，並回報 FAIL
    h_f, _, env_f, can_f, dst_f, _, want_f, _ = _make_single_t3_case(tmp_path, "case_f")
    for bad_entries in (1, [{**want_f, "exclude": [{}]}], [{**want_f, "exclude": 123}]):
        dst_f.write_text(json.dumps({"entries": bad_entries}), encoding="utf-8")
        assert doctor.check_skills(env_f, ["antigravity"], [], [])[0]["status"] == doctor.FAIL
        can_f.write_text(json.dumps({"entries": bad_entries}), encoding="utf-8")
        assert scan.antigravity_skills_from_manifest(h_f) in ([], ["omnikit-handoff", "omnikit-setup"])
        can_f.write_text(json.dumps({"entries": [want_f]}), encoding="utf-8")

    # R1 P1-G：未受管設定在 disconnect 時不得被刪除；含 inherits=False 或自訂頂層欄位時移除 OmniKit 後仍保留檔案
    _, _, env_g, _, dst_g, _, want_g, _ = _make_single_t3_case(tmp_path, "case_g")
    unmanaged_doc = {"entries": [], "inherits": False, "custom": True}
    dst_g.write_text(json.dumps(unmanaged_doc), encoding="utf-8")
    sync.disconnect(env_g)
    assert dst_g.is_file()
    assert json.loads(dst_g.read_text(encoding="utf-8")) == unmanaged_doc

    dst_g.write_text(json.dumps({"entries": [want_g], "inherits": False, "custom": True}), encoding="utf-8")
    sync.disconnect(env_g)
    assert dst_g.is_file()
    assert json.loads(dst_g.read_text(encoding="utf-8")) == unmanaged_doc


def test_agy_skills_corrupt_canonical_and_hashless_legacy_edit_protection(tmp_path: Path) -> None:
    # R2 P1-H / H2：本尊 JSON 損毀或 entries 為物件時，不得覆寫有效實例或刪除實例舊技能複製品
    for idx, bad_can_bytes in enumerate((b"{bad", json.dumps({"entries": {"path": "~/broken"}}).encode("utf-8"))):
        _, p_h, env_h, can_h, dst_h, rec_h, want_h, root_h = _make_single_t3_case(tmp_path, f"case_h_{idx}")
        valid_dst = json.dumps({"entries": [{"path": "~/valid"}, want_h]}).encode("utf-8")
        dst_h.write_bytes(valid_dst)
        rec_h.write_text(json.dumps({"config/skills.json": valid_dst.decode("utf-8")}), encoding="utf-8")
        can_h.write_bytes(bad_can_bytes)

        leg_d = p_h / "config" / "skills" / "omnikit-handoff"
        leg_d.mkdir(parents=True, exist_ok=True)
        (leg_d / "SKILL.md").write_bytes((root_h / "omnikit-handoff" / "SKILL.md").read_bytes())
        (leg_d / sync.LEGACY_MARKER).write_text("{}", encoding="utf-8")
        (leg_d / sync.LEGACY_MARKER).write_text(
            json.dumps({"hash": sync._tree_hash(leg_d)}), encoding="utf-8"
        )

        rc_h, _ = sync.run_sync(
            env_h, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
        )
        assert rc_h == 0
        assert dst_h.read_bytes() == valid_dst
        assert json.loads(rec_h.read_text(encoding="utf-8"))["config/skills.json"] == valid_dst.decode("utf-8")
        assert (leg_d / "SKILL.md").is_file()
        assert doctor.check_skills(env_h, ["antigravity"], [], [])[0]["status"] == doctor.FAIL

    # R2 P1-I：.omnikit.json 缺少雜湊且 SKILL.md 含實例手改內容時，必須保留不得誤刪，且 --check 不假報未清理
    _, p_i, env_i, _, _, _, _, root_i = _make_single_t3_case(tmp_path, "case_i")
    leg_i = p_i / "config" / "skills" / "omnikit-handoff"
    leg_i.mkdir(parents=True, exist_ok=True)
    (leg_i / sync.LEGACY_MARKER).write_text("{}", encoding="utf-8")
    edited_bytes = (root_i / "omnikit-handoff" / "SKILL.md").read_bytes() + b"\nlocal edits only\n"
    (leg_i / "SKILL.md").write_bytes(edited_bytes)

    rc_i, _ = sync.run_sync(
        env_i, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_i == 0
    assert (leg_i / "SKILL.md").is_file()
    assert (leg_i / "SKILL.md").read_bytes() == edited_bytes
    rc_i_chk, _ = sync.run_sync(
        env_i,
        agents_override=["antigravity"],
        do_mcp=False,
        do_rules=False,
        do_user_plugins=False,
        check_only=True,
    )
    assert rc_i_chk == 0


def test_agy_skills_unmanaged_suffix_and_non_instance_backup_isolation(tmp_path: Path) -> None:
    import hashlib

    # R2 P1-J：路徑尾碼恰為 /.omnikit/current/engine/skills（甚至內含獨立 fork 結構）但非本次受管根目錄時，必須完整保留
    h_j, p_j, env_j, _, dst_j, rec_j, want_j, _ = _make_single_t3_case(tmp_path, "case_j")
    team_dir = h_j / "team" / ".omnikit" / "current" / "engine" / "skills"
    (team_dir / "custom-skill").mkdir(parents=True)
    (team_dir / "custom-skill" / "SKILL.md").write_text("team skill\n", encoding="utf-8")
    _seed_repo(h_j / "team" / "other-fork")
    fork_dir = h_j / "team" / "other-fork" / "engine" / "skills"
    other_1 = {"path": team_dir.as_posix(), "exclude": ["custom-skill"]}
    other_2 = {"path": fork_dir.as_posix(), "exclude": ["omnikit-setup"]}
    dst_j.write_text(json.dumps({"entries": [other_1, other_2, want_j]}), encoding="utf-8")

    assert sync.t3_rule_copy_state(p_j, h_j / ".gemini") == ([], ["config/skills.json"])
    assert not rec_j.exists()
    rc_j, _ = sync.run_sync(
        env_j, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_j == 0
    after_entries_j = json.loads(dst_j.read_text(encoding="utf-8"))["entries"]
    assert other_1 in after_entries_j and other_2 in after_entries_j

    # R2 P1-K：providers/antigravity 下非宣告的備份目錄（無論一般名稱或 64-hex 未宣告目錄）均不受同步寫入或 disconnect 刪除影響
    _, p_k, env_k, _, _, _, want_k, _ = _make_single_t3_case(tmp_path, "case_k")
    legacy_want_k = ("/" + want_k["path"]) if not want_k["path"].startswith("/") else (want_k["path"] + "/")
    backup_named = p_k.parent / "backup-2026" / "config" / "skills.json"
    backup_hex = p_k.parent / hashlib.sha256(b"unlisted_backup").hexdigest() / "config" / "skills.json"
    for bp in (backup_named, backup_hex):
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_text(json.dumps({"entries": [{"path": legacy_want_k}]}), encoding="utf-8")
    init_named = backup_named.read_bytes()
    init_hex = backup_hex.read_bytes()

    rc_k, _ = sync.run_sync(
        env_k, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_k == 0
    assert backup_named.read_bytes() == init_named
    assert backup_hex.read_bytes() == init_hex
    assert doctor.check_skills(env_k, ["antigravity"], [], [])[0]["status"] == doctor.OK

    sync.disconnect(env_k)
    assert backup_named.is_file() and backup_named.read_bytes() == init_named
    assert backup_hex.is_file() and backup_hex.read_bytes() == init_hex


def test_agy_skills_member_validation_and_intermediate_config_junction_guard(tmp_path: Path) -> None:
    # R3 P1-L：本尊含異常第三方項目（如 exclude=123）時，提前刷新不得覆寫有效實例或刪舊技能，且 doctor 回報 FAIL
    _, p_l, env_l, can_l, dst_l, rec_l, want_l, root_l = _make_single_t3_case(tmp_path, "case_l")
    valid_l = json.dumps({"entries": [{"path": "~/valid"}, want_l]}).encode("utf-8")
    dst_l.write_bytes(valid_l)
    rec_l.write_text(json.dumps({"config/skills.json": valid_l.decode("utf-8")}), encoding="utf-8")
    can_l.write_text(json.dumps({"entries": [{"path": "~/team", "exclude": 123}, want_l]}), encoding="utf-8")

    leg_l = p_l / "config" / "skills" / "omnikit-handoff"
    leg_l.mkdir(parents=True, exist_ok=True)
    (leg_l / "SKILL.md").write_bytes((root_l / "omnikit-handoff" / "SKILL.md").read_bytes())
    (leg_l / sync.LEGACY_MARKER).write_text("{}", encoding="utf-8")
    (leg_l / sync.LEGACY_MARKER).write_text(
        json.dumps({"hash": sync._tree_hash(leg_l)}), encoding="utf-8"
    )

    rc_l, _ = sync.run_sync(
        env_l, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_l == 0
    assert dst_l.read_bytes() == valid_l
    assert json.loads(rec_l.read_text(encoding="utf-8"))["config/skills.json"] == valid_l.decode("utf-8")
    assert (leg_l / "SKILL.md").is_file()
    assert doctor.check_skills(env_l, ["antigravity"], [], [])[0]["status"] == doctor.FAIL

    # R3 P1-M：實例下層 config 為 junction 指向外部備份時，run_sync 與 disconnect 均不得穿透改寫或刪除外部備份
    h_m, p_m, env_m, _, _, _, want_m, _ = _make_single_t3_case(tmp_path, "case_m")
    backup_m = h_m / "backup-2026"
    (p_m / "config").rename(backup_m)
    sync.make_dir_link(backup_m, p_m / "config")
    outside_m = backup_m / "skills.json"
    legacy_want_m = ("/" + want_m["path"]) if not want_m["path"].startswith("/") else (want_m["path"] + "/")
    outside_m.write_text(json.dumps({"entries": [{"path": legacy_want_m}]}), encoding="utf-8")
    init_m = outside_m.read_bytes()

    rc_m, _ = sync.run_sync(
        env_m, agents_override=["antigravity"], do_mcp=False, do_rules=False, do_user_plugins=False
    )
    assert rc_m == 0
    assert outside_m.read_bytes() == init_m
    assert doctor.check_skills(env_m, ["antigravity"], [], [])[0]["status"] == doctor.FAIL

    sync.disconnect(env_m)
    assert outside_m.is_file() and outside_m.read_bytes() == init_m
