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
