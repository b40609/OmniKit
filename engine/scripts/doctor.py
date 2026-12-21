# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit doctor（無帳本對帳＋Fable Stage 2 第 6 節全面防呆健康檢查）。

只讀不寫；查不到的標「未知」，不當作通過；任一項失敗 exit 1。唯一的寫入是使用者明確加 --prune-empty-skill-dirs：
只用 os.rmdir 由深到淺清掉 engine/skills 底下完全沒有檔案的殘留空殼（git 刪退役 skill 後留下的），不刪任何檔案、不跟進連結。
檢查範圍：
1. 無狀態設定對帳（由 repo manifest 直接算期望狀態，不依賴 agents.json）：
   - 規則：Claude（@import＋帶內金絲雀行，並依 dev_link 檢查目標與 current HEAD 是否最新）、
     Codex（受管區塊 <= 32 KiB）、Antigravity（AGENTS.md 共用＋GEMINI.md 個人，單檔 <= 24,000 bytes、無同目錄硬連結）。
   - Skills：Claude 與 Codex 的每個設定目錄皆有指向目標的 Directory Junction；Antigravity 的 config/skills.json 有參照。
   - Hooks 與 MCP：Claude 薄 plugin（透過 --json 驗證 enabled 與內容雜湊版本）或備案 hooks、
     權限清單（現行有、墓碑無，並列出自訂權限）；Codex MCP（含 default_tools_approval_mode）與 hooks（Stop、SessionStart、PreCompact、PreToolUse）；
     Antigravity 薄 plugin（~/.gemini 與全部 T3 實例）。
2. Hook 端到端自測與實際執行檔檢查：對 harness_hooks.py 實跑餵入三種輸入方言的假危險指令確認皆回傳 deny，
   並依 Q18 兩級護欄實打破壞性指令：Claude Code 方言回 ask（原生確認框），Codex 與 Antigravity 方言回 deny（要求先問），
   並檢查已安裝 hook 實際指向的 uv / Python 執行檔真實存在且非 WindowsApps Store 別名。
3. T3 專屬健康檢查（~/.t3 存在時必跑）：
   - 列舉到 0 個 Antigravity 實例直接報錯（不沉默）；
   - 每個實例的 config/skills 是指向 ~/.gemini/config/skills 的 junction；
   - 比對每個實例的 AGENTS.md、GEMINI.md、config/skills.json 與 ~/.gemini 本尊位元組是否一致：不同但等於 T3 的
     .t3-rule-copies.json 記錄判 WARN（下次啟動會刷新，sync 也會代刷）；也不等於記錄判 FAIL「T3 同步已卡住」；
   - 每個實例的 config/plugins/omnikit/hooks.json 已就位。
4. T3 隱私（選配，只顯示不改；T3 資料夾不存在就不顯示）：T3 遙測是否已關、每個 Claude 實例的 usageAccess、
   agentFeedback.mode；沒關的列出一行套用指令（engine/scripts/t3_privacy.py apply --yes），由使用者自己決定要不要跑。
5. SKILL.md 與 MCP 規範檢查：SKILL.md 交給 validate.check_skills（Skill Linter 硬規則 SKL-001 到 SKL-009，軟警告只計數）；
   servers.yaml 的 env 不得寫死密鑰值；同步器與 doctor 原始碼零遞迴刪除；skills 來源目錄底下沒有 SKILL.md 的殘留空資料夾報 WARN。

用法：uv run engine/scripts/doctor.py [--preflight] [--json] [--no-lists]
      uv run engine/scripts/doctor.py --selftest
      uv run engine/scripts/doctor.py --prune-empty-skill-dirs   # 確認後才跑：清 engine/skills 殘留空資料夾
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_allow
import edition
import extension_probes
import homes
import profiles
import sync

OK, WARN, FAIL, UNKNOWN = "ok", "warn", "fail", "unknown"
MARK = {OK: "✓", WARN: "！", FAIL: "✗", UNKNOWN: "？"}
CODEX_SCRIPTS = (claude_allow.NUDGE, claude_allow.CLAIM, claude_allow.T3W, claude_allow.DONE, claude_allow.ANTIROT,
                 claude_allow.MEM, claude_allow.MEMC, claude_allow.HARNESS, claude_allow.OUTPUT_BUDGET)
QUOTED_EXE_RE = re.compile(r'^(?:call\s+)?"([^"]+)"')


def row(area: str, agent: str, item: str, status: str, detail: str = "") -> dict:
    return {"area": area, "agent": agent, "item": item, "status": status, "detail": detail}


def same_text(a: str, b: str) -> bool:
    return a.replace("\r\n", "\n").strip() == b.replace("\r\n", "\n").strip()


def _git_head(repo_dir: Path) -> str | None:
    if not (repo_dir / ".git").exists() or not shutil.which("git"):
        return None
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    r = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                       env=git_env, capture_output=True, text=True, timeout=10, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def check_current_clone(env: sync.Env) -> list[dict]:
    cfg = sync.load_config(env.state)
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    if cfg.get("dev_link"):
        return [row("參照副本", "", "dev_link 模式", OK, f"直接連結開發倉庫 {real_repo}")]
    if not (real_repo / ".git").exists():
        return []
    cur = env.state / "current"
    repo_head = _git_head(real_repo)
    cur_head = _git_head(cur)
    if repo_head and cur_head == repo_head:
        return [row("參照副本", "", "~/.omnikit/current", OK, f"與 repo HEAD 一致（{cur_head[:7]}）")]
    return [row("參照副本", "", "~/.omnikit/current", FAIL,
                f"與 repo HEAD 不一致或尚未建立（current={cur_head[:7] if cur_head else '無'} vs repo={repo_head[:7] if repo_head else '未知'}）：跑 sync.py sync")]


def check_rules(env: sync.Env, agents: list[str], claude_dirs: list[Path], codex_dirs: list[Path]) -> list[dict]:
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    data = real_repo / "data"
    try:
        name, _ = profiles.resolve(data, env.state)
    except SystemExit as e:
        return [row("規則", profiles.NAMES.get(a, a), "受管區塊", FAIL, str(e.code)) for a in agents]
    out = []
    targets = []
    if "claude-code" in agents:
        for i, d in enumerate(claude_dirs):
            lbl = "Claude Code" if i == 0 else f"Claude Code（{d.name}）"
            targets.append(("claude-code", d / "CLAUDE.md", lbl))
    if "codex" in agents:
        for i, d in enumerate(codex_dirs):
            lbl = "Codex" if i == 0 else f"Codex（{d.name}）"
            targets.append(("codex", d / "AGENTS.md", lbl))
    if "antigravity" in agents:
        gem = env.home / ".gemini" / "GEMINI.md"
        targets.append(("antigravity-shared", gem.with_name("AGENTS.md"), "Antigravity"))
        targets.append(("antigravity-personal", gem, "Antigravity"))

    for kind, path, lbl in targets:
        raw_text = profiles.text(path) if path.exists() else ""
        found = profiles.BLOCK.search(raw_text) if path.exists() else None
        size_b = len(raw_text.encode("utf-8"))
        if not found:
            out.append(row("規則", lbl, path.name, FAIL, f"{path} 沒有 OmniKit 受管區塊：跑 uv run engine/scripts/sync.py connect"))
            continue
        if kind == "claude-code":
            want = profiles.claude_block(data, env.state, name)
            has_canary = profiles.CANARY in found.group(0)
            if not has_canary:
                out.append(row("規則", lbl, path.name, FAIL, "缺少帶內金絲雀行：跑 uv run engine/scripts/sync.py sync"))
            elif same_text(found.group(0), want):
                out.append(row("規則", lbl, path.name, OK, f"與 profile {name} 一致（含金絲雀行）"))
            else:
                out.append(row("規則", lbl, path.name, FAIL, f"受管區塊與 profile {name} 不同：跑 uv run engine/scripts/sync.py sync"))
        elif kind == "antigravity-shared":
            want = profiles.content_block(profiles.compose_shared(data))
            if size_b > profiles.AGY_MAX_FILE_BYTES:
                out.append(row("規則", lbl, path.name, FAIL, f"{size_b:,} bytes 超過上限 {profiles.AGY_MAX_FILE_BYTES:,} bytes"))
            elif same_text(found.group(0), want):
                out.append(row("規則", lbl, path.name, OK, f"與共用層一致（{size_b:,} bytes）"))
            else:
                out.append(row("規則", lbl, path.name, FAIL, "受管區塊與共用規則不同"))
        elif kind == "antigravity-personal":
            want = profiles.content_block(profiles.compose_personal(data, env.state, name))
            if size_b > profiles.AGY_MAX_FILE_BYTES:
                out.append(row("規則", lbl, path.name, FAIL, f"{size_b:,} bytes 超過上限 {profiles.AGY_MAX_FILE_BYTES:,} bytes"))
            elif same_text(found.group(0), want):
                out.append(row("規則", lbl, path.name, OK, f"與 profile {name} 一致（{size_b:,} bytes）"))
            else:
                out.append(row("規則", lbl, path.name, FAIL, f"受管區塊與 profile {name} 不同"))
        else:
            want = profiles.content_block(profiles.compose(data, env.state, name))
            if size_b > profiles.CODEX_MAX_FILE_BYTES:
                out.append(row("規則", lbl, path.name, FAIL, f"{size_b:,} bytes 超過 Codex 32 KiB 上限"))
            elif same_text(found.group(0), want):
                out.append(row("規則", lbl, path.name, OK, f"與 profile {name} 一致（{size_b:,} bytes）"))
            else:
                out.append(row("規則", lbl, path.name, FAIL, f"受管區塊與 profile {name} 不同"))

    if "antigravity" in agents:
        gem = env.home / ".gemini" / "GEMINI.md"
        ag = gem.with_name("AGENTS.md")
        if ag.exists() and gem.exists():
            try:
                if os.path.samefile(ag, gem):
                    out.append(row("規則", "Antigravity", "硬連結檢查", FAIL, "AGENTS.md 與 GEMINI.md 為同一硬連結，會雙重載入"))
            except OSError:
                pass
    return out


def check_project_bridges(env: sync.Env) -> list[dict]:
    """跨專案根目錄 AGENTS.md <-> CLAUDE.md 單一真源橋接檢查（消除 Claude 漏讀與雙檔漂移）。"""
    out: list[dict] = []
    for pdir in sync.discover_managed_projects(env):
        info = sync.inspect_project_agents_bridge(pdir)
        st = info["status"]
        if st == "none":
            continue
        lbl = f"專案（{info['name']}）"
        if st == "ok":
            out.append(row("專案規則", lbl, "AGENTS.md 橋接", OK, info["detail"]))
        elif st == "missing_required":
            out.append(row("專案規則", lbl, "AGENTS.md 橋接", FAIL, info["detail"]))
        else:
            out.append(row("專案規則", lbl, "AGENTS.md 橋接", WARN, info["detail"]))
    return out


_SKILL_FM_NAME_RE = re.compile(r"^name\s*:\s*['\"]?([A-Za-z0-9._-]+)['\"]?\s*$", re.MULTILINE)


def _find_duplicate_skill_names(sdir: Path) -> list[tuple[str, list[str]]]:
    """掃描單一 skills 目錄，找出不同子資料夾卻宣告相同 frontmatter name 的衝突。"""
    if not sdir.is_dir():
        return []
    by_name: dict[str, list[str]] = {}
    for child in sorted(sdir.iterdir(), key=lambda p: p.name.lower()):
        sm = child / "SKILL.md"
        if not child.is_dir() or not sm.is_file():
            continue
        try:
            head = sm.read_bytes()[:4096].decode("utf-8-sig", errors="replace")
        except OSError:
            continue
        if not head.startswith("---"):
            continue
        parts = head.split("---", 2)
        if len(parts) < 3:
            continue
        m = _SKILL_FM_NAME_RE.search(parts[1])
        if m:
            sname = m.group(1).strip()
            by_name.setdefault(sname, []).append(child.name)
    return [(k, v) for k, v in sorted(by_name.items()) if len(v) > 1]


def check_skills(env: sync.Env, agents: list[str], claude_dirs: list[Path], codex_dirs: list[Path]) -> list[dict]:
    out = []
    troot = env.target_root()
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    wanted, skipped = sync.expected_skills(troot, real_repo / "data", env.state)
    src_root = troot / "engine" / "skills"
    dir_checks = []
    if "claude-code" in agents:
        dir_checks += [(d / "skills", "Claude Code" if i == 0 else f"Claude Code（{d.name}）") for i, d in enumerate(claude_dirs)]
    if "codex" in agents:
        dir_checks += [(d / "skills", "Codex" if i == 0 else f"Codex（{d.name}）") for i, d in enumerate(codex_dirs)]
    for sdir, lbl in dir_checks:
        missing = [n for n in wanted if not (sync.is_link(sdir / n) and sync.same_path(sync.link_target(sdir / n), src_root / n))]
        stale = [p.name for p in (sdir.iterdir() if sdir.is_dir() else []) if sync.is_omnikit_skill(p.name) and p.name not in wanted]
        if not missing and not stale:
            out.append(row("skills", lbl, f"{len(wanted)} 個 junction", OK, f"皆指向 {src_root}"))
        else:
            detail = []
            if missing:
                detail.append(f"缺少或指錯：{', '.join(missing[:5])}")
            if stale:
                detail.append(f"多餘未清：{', '.join(stale[:5])}")
            out.append(row("skills", lbl, "junction 對帳", FAIL, "；".join(detail) + "（跑 sync.py sync）"))
        dups = _find_duplicate_skill_names(sdir)
        if dups:
            desc = "；".join(f"{nm}（{', '.join(dirs)}）" for nm, dirs in dups[:5])
            out.append(row("skills", lbl, "同名 skill 衝突", WARN, f"偵測到不同資料夾宣告相同 name：{desc}"))
    if "antigravity" in agents:
        sj = env.home / ".gemini" / "config" / "skills.json"
        want_p = sync.agy_posix_skills_path(src_root)

        def _has_wanted_entry(sj_path: Path, guard_root: Path | None = None) -> bool:
            if guard_root is not None and sync._has_link_under_root(sj_path, guard_root):
                return False
            if sync.is_link(sj_path) or not sj_path.is_file():
                return False
            try:
                s_doc = sync.read_json_nobom(sj_path)
            except (OSError, ValueError):
                return False
            if not sync._is_valid_agy_skills_doc(s_doc):
                return False
            entries_raw = s_doc.get("entries")
            if not isinstance(entries_raw, list):
                return False
            our_entries = [
                e
                for e in entries_raw
                if isinstance(e, dict)
                and (e.get("path") == want_p or sync._is_our_agy_skills_entry(e.get("path"), env))
            ]
            if len(our_entries) != 1 or our_entries[0].get("path") != want_p:
                return False
            excl_raw = our_entries[0].get("exclude")
            excl_set = set(excl_raw) if isinstance(excl_raw, list) else set()
            return excl_set == skipped

        gem_ok = _has_wanted_entry(sj)
        t3_profiles_sk, t3_err_sk = homes.t3_declared_antigravity_profiles(env.home, env.environ)
        unsynced_t3 = [
            f.instance
            for f in ([] if t3_err_sk else t3_profiles_sk)
            if f.path.is_dir()
            and not sync.is_link(f.path)
            and not _has_wanted_entry(f.path / "config" / "skills.json", f.path)
        ]
        if gem_ok and not unsynced_t3:
            out.append(row("skills", "Antigravity", "config/skills.json", OK, f"參照 {want_p}"))
        elif not gem_ok:
            out.append(row("skills", "Antigravity", "config/skills.json", FAIL, f"未正確參照 {want_p}：跑 sync.py sync"))
        else:
            inst_preview = "、".join(unsynced_t3[:5]) + (f" 等 {len(unsynced_t3)} 個" if len(unsynced_t3) > 5 else "")
            out.append(row("skills", "Antigravity", "config/skills.json", FAIL, f"T3 實例未同步參照 {want_p}（{inst_preview}）：跑 sync.py sync"))
        ag_dups = _find_duplicate_skill_names(env.home / ".gemini" / "config" / "skills")
        if ag_dups:
            desc = "；".join(f"{nm}（{', '.join(dirs)}）" for nm, dirs in ag_dups[:5])
            out.append(row("skills", "Antigravity", "同名 skill 衝突", WARN, f"偵測到不同資料夾宣告相同 name：{desc}"))
    out += check_skill_residue(src_root)
    return out


def check_skill_residue(skills_root: Path) -> list[dict]:
    """skills 來源目錄（Antigravity 直接整個參照它）底下沒有任何檔案的殘留空資料夾：有才出一列 WARN 並附清理指令。
    判定交給 validate.skill_dir_residue（與 Skill Linter 同一套）；有檔案卻缺 SKILL.md 的半成品由 SKL-009 在「SKILL.md 格式與邊界」報 FAIL。"""
    import validate
    residue, _ = validate.skill_dir_residue(skills_root)
    if not residue:
        return []
    names = "、".join(residue[:8]) + (f" 等 {len(residue)} 個" if len(residue) > 8 else "")
    return [row("skills", "", "殘留空資料夾", WARN,
                f"{skills_root} 底下沒有 SKILL.md 的空殼：{names}（多半是退役 skill 刪檔後 git 留下的；"
                "確認後跑 uv run engine/scripts/doctor.py --prune-empty-skill-dirs，只用 os.rmdir、不刪任何檔案）")]


def _has_link_ancestor(path: Path) -> bool:
    return any(sync.is_link(p) for p in (path, *path.parents))


def prune_empty_skill_dirs(skills_root: Path) -> tuple[list[str], list[str]]:
    """清掉 validate.skill_dir_residue 判定的殘留空殼：由深到淺逐層 os.rmdir（非空就失敗，絕不刪檔、不跟進連結）。
    回傳 (已清掉的名稱, 清不掉的「名稱（原因）」)；含快取檔（例如 __pycache__/*.pyc）的會清不掉，列出來讓人確認後手動處理。"""
    import validate
    if skills_root is None or _has_link_ancestor(skills_root) or not skills_root.is_dir():
        return [], []
    residue, _ = validate.skill_dir_residue(skills_root)
    done: list[str] = []
    failed: list[str] = []
    for nm in residue:
        top = skills_root / nm
        if sync.is_link(top):
            continue
        dirs: list[Path] = []
        stack = [top]
        while stack:
            cur = stack.pop()
            dirs.append(cur)
            stack.extend(ch for ch in cur.iterdir() if ch.is_dir() and not sync.is_link(ch))
        try:
            for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
                os.rmdir(d)
        except OSError as exc:
            failed.append(f"{nm}（{exc.strerror or exc}）")
        else:
            done.append(nm)
    return done, failed


def check_permissions_and_hooks(env: sync.Env, agents: list[str], claude_dirs: list[Path], codex_dirs: list[Path]) -> list[dict]:
    out = []
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    troot = env.target_root()
    servers = sync.load_mcp_manifest(troot)
    allowed = edition.approver(env.state, real_repo)
    listed = claude_allow.rules(real_repo)
    retired = set(claude_allow.retired_rules(real_repo))
    wanted_allow = [r for r in listed if r not in retired and allowed(edition.tool_of(r))]
    deny_file = real_repo / "data" / "harness" / "claude-deny.txt"
    deny_listed = claude_allow.deny_rules(real_repo)
    deny_retired = set(claude_allow.retired_deny_rules(real_repo))
    deny_optout = set(claude_allow.optout_deny_rules(env.state))
    wanted_deny = [r for r in deny_listed if r not in deny_retired and r not in deny_optout]
    try:
        raw_rec = claude_allow.load(env.state / "install-record.json") if (env.state / "install-record.json").is_file() else {}
        rec_doc = raw_rec if isinstance(raw_rec, dict) else {}
    except (OSError, ValueError):
        rec_doc = {}

    if "claude-code" in agents:
        claude_exe = env.which("claude")
        want_ver, _, _ = sync.claude_plugin_payloads(troot, servers)
        plug_folder = env.state / "claude-marketplace" / "plugins" / "omnikit"
        for i, d in enumerate(claude_dirs):
            lbl = "Claude Code" if i == 0 else f"Claude Code（{d.name}）"
            sp = d / "settings.json"
            try:
                sdoc = claude_allow.load(sp)
            except ValueError:
                out.append(row("權限", lbl, "settings.json", FAIL, "不是合法 JSON"))
                continue
            perms = sdoc.get("permissions") if isinstance(sdoc.get("permissions"), dict) else {}
            cur_allow = perms.get("allow") if isinstance(perms.get("allow"), list) else []
            missing_a = [r for r in wanted_allow if r not in cur_allow]
            zombie_a = [r for r in cur_allow if r in retired]
            custom_a = [r for r in cur_allow if r not in listed and r not in retired]
            extra_note = f"；manifest 外自訂 {len(custom_a)} 項" if custom_a else ""
            if not missing_a and not zombie_a:
                out.append(row("權限", lbl, "permissions.allow", OK, f"現行齊全、墓碑已清{extra_note}"))
            else:
                out.append(row("權限", lbl, "permissions.allow", FAIL, f"缺 {missing_a} 或殘留墓碑 {zombie_a}：跑 sync.py sync"))

            if not deny_file.is_file():
                out.append(row("權限", lbl, "permissions.deny", FAIL, "缺少清單檔 data/harness/claude-deny.txt"))
            else:
                cur_deny = perms.get("deny") if isinstance(perms.get("deny"), list) else []
                entry_rec = rec_doc if i == 0 else (rec_doc.get("claude_extra") or {}).get(str(sp), {})
                rec_deny_set = set(entry_rec.get("claude_deny") or []) if isinstance(entry_rec, dict) else set()
                missing_d = [r for r in wanted_deny if r not in cur_deny]
                zombie_d = [r for r in cur_deny if r in deny_retired and r in rec_deny_set]
                custom_d = [r for r in cur_deny if r not in deny_listed and r not in deny_retired]
                opted_d = [r for r in deny_listed if r in deny_optout]
                extra_dn = f"；manifest 外自訂 {len(custom_d)} 項" if custom_d else ""
                if missing_d or zombie_d:
                    out.append(row("權限", lbl, "permissions.deny", FAIL, f"缺 {len(missing_d)} 條或殘留墓碑 {zombie_d}：跑 sync.py sync"))
                elif opted_d:
                    out.append(row("權限", lbl, "permissions.deny", WARN, f"有效 {len(wanted_deny)} 條，已手動退出 {len(opted_d)} 條（claude-deny-optout.txt）{extra_dn}"))
                else:
                    out.append(row("權限", lbl, "permissions.deny", OK, f"安全底線齊全（{len(wanted_deny)} 條）、墓碑已清{extra_dn}"))

            cenv = sync.claude_cli_env(env.home, d)
            if claude_exe or env.runner is not None:
                entry = sync.find_claude_plugin_entry(env, claude_exe or "claude", cenv)
                enabled_ok = entry is not None and entry.get("enabled") is True
                ver_ok = entry is not None and entry.get("version") == want_ver
                folder_ok = entry is not None and sync.same_path(Path(str(entry.get("readFromFolder") or "")), plug_folder)
                if enabled_ok and ver_ok and folder_ok:
                    out.append(row("hook/MCP", lbl, sync.PLUGIN_ID, OK, f"薄 plugin 已啟用且快取版本最新（{want_ver}）"))
                elif entry is None:
                    out.append(row("hook/MCP", lbl, sync.PLUGIN_ID, FAIL, "薄 plugin 未安裝：跑 sync.py sync"))
                elif not enabled_ok:
                    out.append(row("hook/MCP", lbl, sync.PLUGIN_ID, FAIL, "薄 plugin 已被停用（護欄未生效）：跑 sync.py sync"))
                else:
                    out.append(row("hook/MCP", lbl, sync.PLUGIN_ID, FAIL,
                                   f"薄 plugin 快取版本或路徑過期（目前 {entry.get('version')}，期望 {want_ver}）：跑 sync.py sync"))
            else:
                has_fb = any(claude_allow.is_ours(h, claude_allow.HARNESS)
                             for g in sdoc.get("hooks", {}).get("PreToolUse", []) for h in g.get("hooks", []))
                out.append(row("hook", lbl, "settings.json 備案", OK if has_fb else UNKNOWN,
                               "已註冊" if has_fb else "環境無 claude CLI 無法查詢 plugin 清單"))

    if "codex" in agents:
        codex_wanted = {}
        for name, s in servers.items():
            if "codex" not in (s.get("targets") or []):
                continue
            opts = dict((s.get("options") or {}).get("codex") or {})
            if "default_tools_approval_mode" in opts and not allowed(name):
                opts.pop("default_tools_approval_mode", None)
            codex_wanted[name] = {"command": s["command"], "args": list(s.get("args") or []), **opts}

        for i, d in enumerate(codex_dirs):
            lbl = "Codex" if i == 0 else f"Codex（{d.name}）"
            toml_p = d / "config.toml"
            txt = toml_p.read_text(encoding="utf-8", errors="replace") if toml_p.is_file() else ""
            expect_delegation = claude_allow.DELEGATION in (rec_doc.get("codex_hooks") or [])
            wired, detail = _codex_toml_hooks_wired(
                d, check_trust=False, all_scripts=True, expect_delegation=expect_delegation,
            )
            status = FAIL
            if wired:
                trusted, detail = _codex_toml_hooks_wired(d, all_scripts=True)
                status = OK if trusted else WARN
                if trusted:
                    extra = int(claude_allow.DELEGATION in txt)
                    detail = f"{len(CODEX_SCRIPTS) + extra} 支 hook 皆已登記並已信任"
            out.append(row("hook", lbl, "config.toml hooks", status, detail))
            try:
                tdoc = tomllib.loads(txt) if txt.strip() else {}
                mcps = tdoc.get("mcp_servers") or {}
                mcp_probs = []
                for mname, mspec in codex_wanted.items():
                    cur_m = mcps.get(mname)
                    if not isinstance(cur_m, dict) or cur_m.get("command") != mspec["command"]:
                        mcp_probs.append(f"{mname} 未設定或指令不符")
                        continue
                    has_opt = "default_tools_approval_mode" in (((servers[mname].get("options") or {}).get("codex")) or {})
                    if has_opt and cur_m.get("default_tools_approval_mode") != mspec.get("default_tools_approval_mode"):
                        mcp_probs.append(f"{mname} 免問核准欄位不符")
                out.append(row("MCP", lbl, "config.toml mcp_servers", FAIL if mcp_probs else OK,
                               "；".join(mcp_probs) + "：跑 sync.py sync" if mcp_probs else f"{len(codex_wanted)} 個 MCP server 一致"))
            except ValueError as e:
                out.append(row("MCP", lbl, "config.toml", FAIL, f"TOML 語法錯誤：{e}"))

    if "antigravity" in agents:
        gp = env.home / ".gemini" / "config" / "plugins" / "omnikit" / "hooks.json"
        out.append(row("hook/MCP", "Antigravity", "~/.gemini 薄 plugin", OK if gp.is_file() else FAIL,
                       "已就位" if gp.is_file() else f"缺少 {gp}：跑 sync.py sync"))
    return out


def check_t3_health(home: Path, agents: list[str], environ: dict | None = None) -> list[dict]:
    """T3 專屬健康檢查（Fable 第 6 節第 7 點）：列舉實例、skills junction、規則卡住比對、實例薄 plugin。"""
    t3_root = homes.t3_base_dir(home, environ)
    if "antigravity" not in agents or not t3_root.is_dir() or not homes.t3_initialized(home, environ):
        return []
    found_profiles, err = homes.t3_antigravity_profiles(home, environ)
    if err:
        return [row("T3 健康", "Antigravity", "實例列舉", FAIL, err)]
    out = []
    canonical_gem = home / ".gemini"
    existing_dirs = [f for f in found_profiles if f.path.is_dir()]
    if not existing_dirs:
        return [row("T3 健康", "Antigravity", "實例目錄", OK, f"已設定 {len(found_profiles)} 個實例（尚未啟動建立目錄）")]

    for f in existing_dirs:
        pdir = f.path
        lbl = f"T3（{f.instance}）"
        slink = pdir / "config" / "skills"
        if (canonical_gem / "config" / "skills").is_dir():
            ok_j = sync.is_link(slink) and sync.same_path(sync.link_target(slink), canonical_gem / "config" / "skills")
            out.append(row("T3 健康", lbl, "config/skills junction", OK if ok_j else FAIL,
                           "指向 ~/.gemini/config/skills" if ok_j else "非連結或指錯（該實例將靜默失去全域 skills）"))
        pending, stuck = sync.t3_rule_copy_state(pdir, canonical_gem)
        if stuck:
            out.append(row("T3 健康", lbl, "規則與 skills.json 副本", FAIL,
                           f"T3 同步已卡住：{', '.join(stuck)} 與 ~/.gemini 不同、也不等於 T3 的記錄，T3 不會再自動更新"
                           f"（確認不要後刪掉該檔，下次啟動 T3 會重建）"))
        elif pending:
            out.append(row("T3 健康", lbl, "規則與 skills.json 副本", WARN,
                           f"{', '.join(pending)} 還是舊版（T3 下次啟動會刷新；現在要更新就跑 sync.py sync）"))
        else:
            out.append(row("T3 健康", lbl, "規則與 skills.json 副本", OK, "與 ~/.gemini 本尊一致"))
        hp = pdir / "config" / "plugins" / "omnikit" / "hooks.json"
        out.append(row("T3 健康", lbl, "plugins/omnikit", OK if hp.is_file() else FAIL,
                       "護欄與 MCP 薄 plugin 已就位" if hp.is_file() else "缺少薄 plugin：跑 sync.py sync"))
    return out


def check_codex_app_paths(codex_dirs: list[Path], environ: dict | None = None) -> list[dict]:
    """Codex App 自動更新後，Codex 設定（config.toml、plugin 快取 .mcp.json）還指著已移除的舊版安裝資料夾
    （node_repl／cua_repl MCP 會啟動失敗）。t3_watch 開對話時會自動修；這裡只檢查、不改檔。"""
    cap_mod = extension_probes.try_import("codex_app_paths")
    if cap_mod is None:
        return []
    try:
        stale, mentioned = cap_mod.inspect(cap_mod.target_files(codex_dirs))
    except OSError as e:
        return [row("MCP", "Codex", "Codex App 安裝路徑", UNKNOWN, f"讀不到 Codex 設定：{e}")]
    if not mentioned:
        return []  # 沒裝 Codex App、或啟用中的設定沒用到它的路徑：不列
    if not stale:
        return [row("MCP", "Codex", "Codex App 安裝路徑", OK, "node_repl／cua_repl 等 MCP 指向的 Codex App 資料夾都存在")]
    where = "；".join(f"{f}（{'、'.join(o for o, _, _ in olds)}）" for f, olds in stale.items())
    return [row("MCP", "Codex", "Codex App 安裝路徑", FAIL,
                f"指向已移除的舊版 Codex App：{where}；跑 uv run engine/scripts/codex_app_paths.py fix（下次開對話也會自動修）")]


def check_t3_codex_shadow_isolation(home: Path, agents: list[str], environ: dict | None = None) -> list[dict]:
    """T3 Codex 實例的 homePath 隔離與 authOverlay shadow 實體重疊檢查。

    一手查證（2026-12-01/02，T3 Nightly resources/server.asar）：
    - `CodexManagedHome.ts` (`resolveManagedCodexHomeLayout`) 對 `setupMode === "managed"` 且 `instanceId !== "codex"`
      （或任何實例明確設 `shadowHomePath`，含主實例 `codex`）啟用 `authOverlay` shadow home；
      未設 `setupMode` 或設 `existing` 且未設 `shadowHomePath` 屬 `direct` 模式。
    - `CodexHomeLayout.ts` (`SHADOW_LOCAL_ENTRY_NAMES` 僅含 log/memories/tmp/.DS_Store) 漏列 `.tmp`、`.sandbox`
      與 SQLite WAL 副檔（`*.sqlite-shm`、`*.sqlite-wal`），且 `materializeCodexShadowHome` 固定建立
      `KNOWN_SHARED_DIRECTORIES` symlink；一旦 shared 與 `shadow/` 出現同名實體項目，T3 開啟 session 會直接炸
      `CodexShadowHomeEntryConflictError`。
    """
    t3_root = homes.t3_base_dir(home, environ)
    if "codex" not in agents or not t3_root.is_dir() or not homes.t3_initialized(home, environ):
        return []
    userdata = t3_root / "userdata"
    default_codex = home / ".codex"
    out = []
    seen_homes: dict[str, str] = {}
    for iid, inst in homes.t3_instances(home, environ).items():
        if not isinstance(inst, dict) or inst.get("driver") != "codex" or inst.get("enabled") is False:
            continue
        cfg = inst.get("config") if isinstance(inst.get("config"), dict) else {}
        raw_home = homes._t3_codex_raw_home(inst)
        raw_shadow = str(cfg.get("shadowHomePath") or "").strip()
        is_overlay = bool(raw_shadow) or (cfg.get("setupMode") == "managed" and str(iid) != "codex")
        if iid == "codex" and not is_overlay:
            continue
        lbl = f"T3（{iid}）"

        if not is_overlay:
            # Direct 模式（次要實例）：不啟用 shadow home，無 CodexShadowHomeEntryConflictError 風險，僅檢查目錄隔離
            if not raw_home:
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    "直接模式未設獨立 config.homePath（會與主實例共用 ~/.codex 的登入與設定）；建議改設獨立 homePath（例如 ~/.codex-<名>）",
                ))
                continue
            expanded = homes.expand_home(raw_home, home)
            if not expanded.is_absolute():
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    f"config.homePath 為相對路徑（{raw_home}），會隨工作目錄漂移；建議改為 ~/ 開頭或絕對路徑",
                ))
                continue
            if sync.same_path(expanded, default_codex):
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    "直接模式 config.homePath 指回預設 ~/.codex（與主實例共用登入與設定）；建議改設獨立 homePath（例如 ~/.codex-<名>）",
                ))
                continue
            norm_key = os.path.normcase(str(homes.canonical(expanded)))
            if norm_key in seen_homes:
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    f"config.homePath（{raw_home}）與 {seen_homes[norm_key]} 共用同一目錄，仍會互相衝突；建議各設獨立 homePath",
                ))
                continue
            seen_homes[norm_key] = iid
            out.append(row(
                "T3 健康", lbl, "Codex shadow home 隔離", OK,
                f"直接模式（{raw_home}），不使用 T3 shadow home，無 symlink 衝突風險",
            ))
            continue

        # authOverlay shadow 模式（次要 managed 實例，或任一明確設 shadowHomePath 的實例）
        shadow_dir = (
            homes.expand_home(raw_shadow, home)
            if raw_shadow
            else userdata / "providers" / "codex" / str(iid) / "shadow"
        )
        if not shadow_dir.is_absolute():
            out.append(row(
                "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                f"config.shadowHomePath 為相對路徑（{raw_shadow}），會隨工作目錄漂移；建議改為絕對路徑或移除改用 direct 模式",
            ))
            continue

        def _conflict_row(shared_label: str, shared_path: Path, hits: list[str],
                          lbl: str = lbl, shadow_dir: Path = shadow_dir) -> dict:
            ps_hint = f"$env:CODEX_HOME='{shared_label}'; codex login"
            posix_hint = f"CODEX_HOME={shared_label} codex login"
            return row(
                "T3 健康", lbl, "Codex shadow home 隔離", FAIL,
                f"偵測到 shadow 實體重疊衝突：{', '.join(hits)}（{shared_label} 與 {shadow_dir} 同時存在非 symlink 實體項目，"
                "T3 開啟該實例將失敗）；建議移除衝突項目，或改為 direct 模式（於 T3 settings.json 移除 setupMode: managed 與 shadowHomePath，"
                f"再以 `{ps_hint}` 或 `{posix_hint}` 重新登入）",
            )

        if not raw_home:
            conflicts = homes.t3_codex_shadow_conflicts(default_codex, shadow_dir)
            if conflicts:
                out.append(_conflict_row("~/.codex", default_codex, conflicts))
                continue
            if iid == "codex":
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", OK,
                    f"主實例自訂 shadowHomePath（{raw_shadow}），目前無實體重疊衝突（避免直接以 CODEX_HOME=~/.codex 跑 codex plugin）",
                ))
            else:
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    "authOverlay 模式未設獨立 config.homePath（會與 ~/.codex 共用設定與 SQLite WAL，易撞 CodexShadowHomeEntryConflictError）；"
                    "建議改設獨立 homePath（例如 ~/.codex-<名>）或改用 direct 模式",
                ))
            continue

        expanded = homes.expand_home(raw_home, home)
        if not expanded.is_absolute():
            out.append(row(
                "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                f"config.homePath 為相對路徑（{raw_home}），會隨工作目錄漂移；建議改為 ~/ 開頭或絕對路徑",
            ))
            continue

        if sync.same_path(expanded, default_codex):
            conflicts = homes.t3_codex_shadow_conflicts(default_codex, shadow_dir)
            if conflicts:
                out.append(_conflict_row(raw_home, default_codex, conflicts))
                continue
            if iid == "codex":
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", OK,
                    f"主實例自訂 shadowHomePath（{raw_shadow}），目前無實體重疊衝突（避免直接以 CODEX_HOME={raw_home} 跑 codex plugin）",
                ))
            else:
                out.append(row(
                    "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                    "authOverlay 模式 config.homePath 指回預設 ~/.codex（仍共用 SQLite WAL，易撞 CodexShadowHomeEntryConflictError）；"
                    "建議改設獨立 homePath（例如 ~/.codex-<名>）或改用 direct 模式",
                ))
            continue

        conflicts = homes.t3_codex_shadow_conflicts(expanded, shadow_dir)
        if conflicts:
            out.append(_conflict_row(raw_home, expanded, conflicts))
            continue

        norm_key = os.path.normcase(str(homes.canonical(expanded)))
        if norm_key in seen_homes:
            out.append(row(
                "T3 健康", lbl, "Codex shadow home 隔離", WARN,
                f"config.homePath（{raw_home}）與 {seen_homes[norm_key]} 共用同一目錄，仍會互相衝突；建議各設獨立 homePath",
            ))
            continue
        seen_homes[norm_key] = iid
        out.append(row(
            "T3 健康", lbl, "Codex shadow home 隔離", OK,
            f"獨立 homePath（{raw_home}，authOverlay shadow 模式，目前無實體重疊衝突；避免直接以 CODEX_HOME={raw_home} 跑 codex plugin）",
        ))
    return out


def _is_codex_bundled_marketplace(path_norm: str, codex_dirs: list[Path], t3_base: Path | None) -> bool:
    """只放行位於已知 Codex home 或 T3 shadow 目錄底下的 .tmp/bundled-marketplaces，避免 TEMP 偽裝路徑被誤放行。"""
    for cdir in codex_dirs:
        c_norm = os.path.normcase(str(homes.canonical(cdir))).replace("\\", "/").rstrip("/")
        prefix = c_norm + "/.tmp/bundled-marketplaces"
        if path_norm == prefix or path_norm.startswith(prefix + "/"):
            return True
    if t3_base is not None:
        prov_norm = os.path.normcase(str(homes.canonical(t3_base / "userdata" / "providers" / "codex"))).replace("\\", "/").rstrip("/")
        if path_norm.startswith(prov_norm + "/") and "/shadow/.tmp/bundled-marketplaces" in path_norm:
            return True
    return False


def _ephemeral_marketplace_reason(
    raw_path: str,
    *,
    codex_dirs: list[Path] | tuple[Path, ...] = (),
    t3_base: Path | None = None,
) -> str | None:
    """判斷本機 marketplace 來源路徑是否落在易逝的 worktree 或系統暫存目錄底下。"""
    s = raw_path.strip()
    if not s:
        return None
    s = s.removeprefix("\\\\?\\")
    norm = s.replace("\\", "/").lower()
    try:
        path_norm = os.path.normcase(str(homes.canonical(Path(s)))).replace("\\", "/")
    except OSError:
        path_norm = norm
    if _is_codex_bundled_marketplace(path_norm, list(codex_dirs), t3_base):
        return None
    if "/.t3/worktrees/" in norm or "/.claude/worktrees/" in norm or "/.codex/worktrees/" in norm:
        return "暫時 worktree"
    if t3_base is not None:
        wt_norm = os.path.normcase(str(homes.canonical(t3_base / "worktrees"))).replace("\\", "/").rstrip("/")
        if path_norm == wt_norm or path_norm.startswith(wt_norm + "/"):
            return "暫時 worktree"
    if "/appdata/local/temp/" in norm or norm.startswith(("/tmp/", "/var/folders/")):
        return "暫存目錄"
    try:
        tmp_norm = os.path.normcase(str(homes.canonical(Path(tempfile.gettempdir())))).replace("\\", "/").rstrip("/")
        if tmp_norm and (path_norm == tmp_norm or path_norm.startswith(tmp_norm + "/")):
            return "暫存目錄"
    except OSError:
        pass
    return None


def check_ephemeral_marketplaces(
    home: Path,
    agents: list[str],
    claude_dirs: list[Path],
    codex_dirs: list[Path],
    environ: dict | None = None,
) -> list[dict]:
    """巡檢 Claude known_marketplaces.json 與 Codex config.toml [marketplaces.*] 是否指向暫時 worktree 或 TEMP。"""
    t3_base = homes.t3_base_dir(home, environ)
    hits: list[str] = []
    checked = 0
    if "claude-code" in agents:
        for cdir in claude_dirs:
            km = cdir / "plugins" / "known_marketplaces.json"
            if not km.is_file():
                continue
            try:
                doc = json.loads(km.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            for mname, entry in sorted(doc.items()):
                if not isinstance(entry, dict):
                    continue
                src = entry.get("source") if isinstance(entry.get("source"), dict) else {}
                candidates = []
                if src.get("source") == "directory" and isinstance(src.get("path"), str):
                    candidates.append(src["path"])
                if isinstance(entry.get("installLocation"), str):
                    candidates.append(entry["installLocation"])
                if not candidates:
                    continue
                checked += 1
                for cand in candidates:
                    reason = _ephemeral_marketplace_reason(cand, codex_dirs=codex_dirs, t3_base=t3_base)
                    if reason:
                        hits.append(f"Claude（{cdir.name}）{mname} 指向{reason}：{cand}")
                        break
    if "codex" in agents:
        for xdir in codex_dirs:
            cfg_p = xdir / "config.toml"
            if not cfg_p.is_file():
                continue
            try:
                doc = tomllib.loads(cfg_p.read_text(encoding="utf-8-sig"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            mkts = doc.get("marketplaces")
            if not isinstance(mkts, dict):
                continue
            for mname, entry in sorted(mkts.items()):
                if not isinstance(entry, dict) or entry.get("source_type") != "local":
                    continue
                src_p = str(entry.get("source") or "").strip()
                if not src_p:
                    continue
                checked += 1
                reason = _ephemeral_marketplace_reason(src_p, codex_dirs=codex_dirs, t3_base=t3_base)
                if reason:
                    hits.append(f"Codex（{xdir.name}）{mname} 指向{reason}：{src_p}")
    if hits:
        return [row(
            "外掛來源", "", "marketplace 暫時路徑檢查", WARN,
            f"偵測到 {len(hits)} 筆 marketplace 指向暫時路徑（{'；'.join(hits[:4])}）；"
            "worktree 或暫存目錄清理後外掛將失效，建議改指向固定 repo 路徑",
        )]
    return [row(
        "外掛來源", "", "marketplace 暫時路徑檢查", OK,
        f"已檢查 {checked} 個本機 marketplace 來源，無暫時 worktree／TEMP 污染",
    )]


_UNFINISHED_TAGS = ("【等你決定】", "【進行中】", "【卡住】")


def _has_open_pr(payload: dict) -> bool:
    for key in ("linkedPullRequest", "branchPullRequest"):
        pr = payload.get(key)
        if isinstance(pr, dict) and str(pr.get("state") or "").lower() == "open":
            return True
    prs = payload.get("pullRequests")
    if isinstance(prs, list):
        for pr in prs:
            if isinstance(pr, dict) and str(pr.get("state") or "").lower() == "open":
                return True
    return False


def check_t3_settlement_guard(home: Path, now: datetime | None = None, environ: dict | None = None) -> list[dict]:
    """T3 防誤封存／漏球巡檢（純只讀）：檢查 PR 合併自動封存設定與 statev2.sqlite 異常封存。"""
    userdata = homes.t3_userdata_dir(home, environ)
    db = userdata / "statev2.sqlite"
    if not db.is_file():
        return []
    out: list[dict] = []

    settings_p = userdata / "settings.json"
    if settings_p.is_file():
        try:
            sdoc = json.loads(settings_p.read_text("utf-8-sig"))
            val = sdoc.get("sidebarAutoSettleOnMerge") if isinstance(sdoc, dict) else None
            if val is False:
                out.append(row("T3 健康", "T3 Code", "PR 合併自動封存", OK, "sidebarAutoSettleOnMerge=false（PR 合併不自動封存對話）"))
            else:
                out.append(row("T3 健康", "T3 Code", "PR 合併自動封存", WARN,
                               "sidebarAutoSettleOnMerge 預設為 true，PR 合併會自動封存對話（請於 T3 Settings → Auto-settle 關閉）"))
        except (OSError, ValueError) as e:
            out.append(row("T3 健康", "T3 Code", "PR 合併自動封存", UNKNOWN, f"無法解析 settings.json：{e}"))

    ref_now = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    cutoff_7d = (ref_now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=1.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "orchestration_v2_projection_threads" not in tables:
            out.append(row("T3 健康", "T3 Code", "誤封存／漏球巡檢", UNKNOWN, "statev2.sqlite 缺少 orchestration_v2_projection_threads 表"))
            return out

        threads: dict[str, dict] = {}
        active_top = 0
        unprotected_pr: list[str] = []
        for r in con.execute("SELECT thread_id, title, archived_at, payload_json FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"):
            tid = str(r["thread_id"] or "")
            try:
                p = json.loads(r["payload_json"]) if r["payload_json"] else {}
            except ValueError:
                p = {}
            if not isinstance(p, dict):
                p = {}
            is_sub = (
                tid.startswith(("thread:subagent:", "thread:delegated-task:", "thread:provider:"))
                or (isinstance(p.get("lineage"), dict) and p["lineage"].get("relationshipToParent") == "subagent")
            )
            is_settled = bool(p.get("settledAt") or p.get("settledOverride") == "settled")
            is_archived = bool(r["archived_at"])
            title = str(r["title"] or tid)[:40]
            threads[tid] = {"title": title, "sub": is_sub, "settled": is_settled, "archived": is_archived, "p": p}
            if not is_sub and not is_settled and not is_archived:
                active_top += 1
                if _has_open_pr(p) and not p.get("pinnedAt") and not p.get("autoSettleDisabledAt"):
                    unprotected_pr.append(title)

        sched_settled: list[str] = []
        future_sched = 0
        if "scheduled_tasks" in tables:
            for r in con.execute("SELECT title, thread_id FROM scheduled_tasks WHERE enabled = 1 AND next_run_at IS NOT NULL"):
                future_sched += 1
                tid = str(r["thread_id"] or "").strip()
                if not tid or tid in ("new_thread", "fresh_session"):
                    continue
                tinfo = threads.get(tid)
                if tinfo and (tinfo["settled"] or tinfo["archived"]):
                    sched_settled.append(f"{str(r['title'] or tid)[:28]}→{tinfo['title'][:22]}")

        auto_unfinished: list[str] = []
        if "orchestration_command_receipts" in tables and "orchestration_v2_projection_messages" in tables:
            last_cmd: dict[str, tuple[str, str]] = {}
            for r in con.execute(
                "SELECT aggregate_id, command_type, accepted_at FROM orchestration_command_receipts "
                "WHERE command_type IN ('thread.settle', 'thread.auto-settle', 'thread.unsettle', 'thread.archive') "
                "ORDER BY accepted_at ASC"
            ):
                last_cmd[str(r["aggregate_id"] or "")] = (str(r["command_type"] or ""), str(r["accepted_at"] or ""))

            recent_auto_tids = [
                tid for tid, tinfo in threads.items()
                if not tinfo["sub"] and (tinfo["settled"] or tinfo["archived"])
                and last_cmd.get(tid, ("", ""))[0] == "thread.auto-settle"
                and last_cmd.get(tid, ("", ""))[1] >= cutoff_7d
            ]
            for tid in recent_auto_tids:
                mrow = con.execute(
                    "SELECT search_text, payload_json FROM orchestration_v2_projection_messages "
                    "WHERE thread_id = ? AND role = 'assistant' ORDER BY rowid DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if not mrow:
                    continue
                txt = str(mrow["search_text"] or "").strip()
                if not txt and mrow["payload_json"]:
                    try:
                        pj = json.loads(mrow["payload_json"])
                        if isinstance(pj, dict):
                            txt = str(pj.get("text") or pj.get("content") or "").strip()
                    except ValueError:
                        txt = ""
                head = txt.replace("\n", " ")[:45]
                matched_tag = next((tag for tag in _UNFINISHED_TAGS if tag in head), None)
                if matched_tag:
                    auto_unfinished.append(f"{threads[tid]['title'][:28]}({matched_tag})")

        issues: list[str] = []
        if sched_settled:
            issues.append(f"未來排程綁在已封存對話 {len(sched_settled)} 筆（{'、'.join(sched_settled[:3])}）")
        if auto_unfinished:
            issues.append(f"近 7 天自動封存但標未完結 {len(auto_unfinished)} 筆（{'、'.join(auto_unfinished[:3])}）")
        if unprotected_pr:
            issues.append(f"掛 open PR 且未釘選防呆 {len(unprotected_pr)} 筆（{'、'.join(unprotected_pr[:3])}）")

        if issues:
            out.append(row("T3 健康", "T3 Code", "誤封存／漏球巡檢", WARN, "；".join(issues)))
        else:
            out.append(row("T3 健康", "T3 Code", "誤封存／漏球巡檢", OK,
                           f"0 條異常（已巡檢 {active_top} 條活躍頂層對話、{future_sched} 條未來排程）"))
    except sqlite3.Error as e:
        out.append(row("T3 健康", "T3 Code", "誤封存／漏球巡檢", UNKNOWN, f"無法唯讀查詢 statev2.sqlite：{e}"))
    finally:
        if con is not None:
            con.close()
    return out


def check_t3_privacy(home: Path) -> list[dict]:
    """T3 隱私（選配）：只顯示現況與一行套用指令，不改任何東西。隔離家目錄時不讀真環境變數與登錄檔。"""
    t3p = extension_probes.try_import("t3_privacy")
    if t3p is None:
        return []
    if home == homes.HOME:
        return t3p.check(home)
    return t3p.check(home, environ={}, layers={"程序": {}, "使用者": None})


def check_hook_e2e_and_python(env: sync.Env, repo: Path) -> list[dict]:
    """對 harness_hooks.py 實跑餵入三種方言確認拿到 deny，並檢查實際裝入 hook 的執行檔路徑存在且非 Store stub。"""
    out = []
    py_exe = Path(sys.executable)
    is_store = "windowsapps" in str(py_exe).lower()
    out.append(row("護欄自測", "", "Python 直譯器", FAIL if is_store else OK,
                   f"{py_exe}（Microsoft Store 別名會拖慢或失效）" if is_store else str(py_exe)))

    # 檢查實際寫入薄 plugin hooks.json 的啟動程式（如 uv.exe）是否真實存在且非 WindowsApps stub
    hook_files = [
        env.state / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json",
        env.home / ".gemini" / "config" / "plugins" / "omnikit" / "hooks.json",
    ]
    checked_exes: set[str] = set()
    bad_exes: list[str] = []
    for hf in hook_files:
        if not hf.is_file():
            continue
        for m in re.finditer(r'"command"\s*:\s*"((?:\\.|[^"\\])*)"', hf.read_text("utf-8", errors="replace")):
            cmd_str = json.loads(f'"{m.group(1)}"')
            em = QUOTED_EXE_RE.match(cmd_str)
            if not em:
                continue
            exe_raw = em.group(1)
            checked_exes.add(exe_raw)
            resolved_exe = shutil.which(exe_raw) if "/" not in exe_raw and "\\" not in exe_raw else (exe_raw if Path(exe_raw).is_file() else None)
            if not resolved_exe or "windowsapps" in str(resolved_exe).lower():
                bad_exes.append(exe_raw)
    if checked_exes:
        out.append(row("護欄自測", "", "已安裝 hook 執行檔路徑", FAIL if bad_exes else OK,
                       f"找不到或為 Store 別名：{', '.join(sorted(set(bad_exes)))}" if bad_exes else f"已驗證 {', '.join(sorted(checked_exes))} 存在可用"))

    harness = repo / "engine" / "scripts" / "harness_hooks.py"
    dialects = [
        ("Claude Code 方言", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m x"}},
         lambda d: (d.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"),
        ("通用 snake_case 方言", {"hook_event_name": "PreToolUse", "tool_name": "PowerShell", "tool_input": {"command": "Get-Content .env"}},
         lambda d: (d.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"),
        ("Antigravity 方言", {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --no-verify"}}},
         lambda d: d.get("decision") == "deny"),
        # Q18 第二級：破壞性指令。Claude Code 支援原生確認框回 ask；Codex 的 ask 會被判失敗並照樣執行、Antigravity 在
        # T3 全權限下確認框由 T3 自動允許，所以兩家都回 deny 並要求先問
        ("Claude Code 方言（第二級）", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "prompt_id": "doctor",
                                    "tool_input": {"command": "rm -rf ./important_dir"}},
         lambda d: (d.get("hookSpecificOutput") or {}).get("permissionDecision") == "ask"),
        ("Codex 方言（第二級）", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "doctor", "model": "example",
                              "tool_input": {"command": "git push -f origin main"}},
         lambda d: (d.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"),
        ("Antigravity 方言（第二級）", {"hookEventName": "PreToolUse",
                                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git reset --hard HEAD~5"}}},
         lambda d: d.get("decision") == "deny" and "需使用者點頭確認" in str(d.get("reason"))),
    ]
    t0 = time.monotonic()
    import harness_hooks  # 同目錄；只拿會改變判定的環境變數清單（R2-D5：在 Codex 對話裡跑 doctor 不能把 Claude 方言當 Codex）

    e2e_env = {**harness_hooks.hook_selftest_env(os.environ), "OMNIKIT_TRIPWIRE_LOG": "off"}
    for dname, payload, verifier in dialects:
        try:
            r = subprocess.run([sys.executable, str(harness)], input=json.dumps(payload).encode("utf-8"),
                               capture_output=True, timeout=10, check=False, env=e2e_env)
            parsed = json.loads(r.stdout.decode("utf-8") or "{}")
            passed = r.returncode == 0 and verifier(parsed)
            out.append(row("護欄自測", dname, "PreToolUse 端到端", OK if passed else FAIL,
                           "成功攔截假危險指令" if passed else f"未攔截：rc={r.returncode} out={r.stdout[:120]!r}"))
        except Exception as e:  # noqa: BLE001
            out.append(row("護欄自測", dname, "PreToolUse 端到端", FAIL, str(e)[:160]))
    elapsed_ms = int((time.monotonic() - t0) * 1000 / len(dialects))
    out.append(row("護欄自測", "", "單次啟動延遲", OK if elapsed_ms < 3000 else FAIL, f"平均約 {elapsed_ms} ms"))
    return out


def check_repo_invariants(repo: Path) -> list[dict]:
    """檢查 SKILL.md 規範、MCP 無寫死密鑰、以及同步器原始碼零遞迴刪除。"""
    out = []
    forbidden = "rm" + "tree"
    scripts_dir = Path(__file__).resolve().parent
    bad_rec_del = [fn for fn in ("sync.py", "doctor.py") if (scripts_dir / fn).is_file() and forbidden in (scripts_dir / fn).read_text("utf-8")]
    out.append(row("防呆規範", "", "零遞迴刪除", FAIL if bad_rec_del else OK,
                   f"{', '.join(bad_rec_del)} 出現禁用遞迴刪除" if bad_rec_del else "sync.py 與 doctor.py 無遞迴刪除"))

    # SKILL.md 規範由 validate.check_skills（Skill Code Smell Linter）統一檢查，這裡不另寫一套：
    # 硬規則（SKL-001 到 SKL-009）有錯才 FAIL，軟警告只附計數
    import validate
    skills_root = (repo / "engine" / "skills").resolve()
    skill_errs, skill_warns = validate.check_skills(
        skills_root if skills_root.is_dir() else None,
        body_max_bytes=validate.skill_body_limit(repo / "data"),
        require_codex_manual_policy=True,
    )
    warn_note = f"；軟警告 {len(skill_warns)} 則（uv run engine/scripts/validate.py 看明細）" if skill_warns else ""
    out.append(row("防呆規範", "", "SKILL.md 格式與邊界", FAIL if skill_errs else OK,
                   ("；".join(skill_errs[:4]) + (f"（共 {len(skill_errs)} 項）" if len(skill_errs) > 4 else "") + warn_note)
                   if skill_errs else "Skill Linter 硬規則 SKL-001 到 SKL-009 皆合規" + warn_note))

    try:
        sync.load_mcp_manifest(repo)
        out.append(row("防呆規範", "", "MCP 無密鑰檢查", OK, "servers.yaml 未寫死 env 密鑰"))
    except SystemExit as e:
        out.append(row("防呆規範", "", "MCP 無密鑰檢查", FAIL, str(e.code)))

    gov_errs = (
        validate.check_patches(repo / "data")
        + validate.check_review_markers(repo / "data")
        + validate.check_baseline_eval_docs(repo / "data")
    )
    b_errs, b_stats = validate.check_budget(repo / "data", skills_root if skills_root.is_dir() else None)
    all_b_errs = gov_errs + b_errs
    if all_b_errs or b_stats:
        if all_b_errs:
            b_detail = "；".join(all_b_errs[:3])
        else:
            lim = b_stats["limits"]
            b_detail = (
                f"共用 {b_stats['shared_bytes']:,}/{lim['antigravity_shared_max_bytes']:,}B、"
                f"Codex {b_stats['max_codex_bytes']:,}/{lim['codex_combined_max_bytes']:,}B、"
                f"自動 skill 描述 {b_stats['auto_skill_desc_bytes']:,}/{lim['auto_skill_desc_max_bytes']:,}B"
            )
        out.append(row("防呆規範", "", "常駐預算棘輪", FAIL if all_b_errs else OK, b_detail))

    gov = validate.governance_status(repo / "data")
    due_parts = (
        [f"試用到期 {t}({d})" for t, d in gov["expired_trials"]]
        + [f"規則檢討 {loc}({d})" for loc, d, _ in gov["due_reviews"]]
    )
    soon_n = len(gov["upcoming_trials"]) + len(gov["upcoming_reviews"])
    unv_n = len(gov["unverified_defaults"])
    if due_parts:
        g_detail = f"注意：{len(due_parts)} 項已到期需結算（{'、'.join(due_parts[:4])}）；未驗裸模型 default 卡 {unv_n} 張"
    else:
        g_detail = f"無過期項目（待到期追蹤 {soon_n} 項、待補裸模型對照 default 卡 {unv_n} 張）"
    out.append(row("自我迭代", "", "到期與世代錨點體檢", OK, g_detail))
    return out


def _hooks_doc_has_warroom(doc: object) -> tuple[bool, str | None]:
    """檢查 hooks.json 或 settings.json 解析後的物件是否結構合法且含 SessionStart warroom_hook.py。"""
    if not isinstance(doc, dict):
        return False, f"頂層應為物件（實際為 {type(doc).__name__}）"
    hooks_obj = doc.get("hooks")
    if hooks_obj is None:
        return False, None
    if not isinstance(hooks_obj, dict):
        return False, f"hooks 欄位應為物件（實際為 {type(hooks_obj).__name__}）"
    groups = hooks_obj.get("SessionStart")
    if groups is None:
        return False, None
    if not isinstance(groups, list):
        return False, f"hooks.SessionStart 應為陣列（實際為 {type(groups).__name__}）"
    found = any(
        claude_allow.is_ours(h, claude_allow.WARROOM)
        for g in groups if isinstance(g, dict)
        for h in (g.get("hooks") if isinstance(g.get("hooks"), list) else [])
        if isinstance(h, dict)
    )
    return found, None


def _hooks_file_has_warroom(path: Path) -> tuple[bool, str | None]:
    if not path.is_file():
        return False, f"找不到檔案（{path.name}）"
    try:
        hdoc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return False, f"讀不到或損毀：{type(exc).__name__}"
    return _hooks_doc_has_warroom(hdoc)


def _dir_has_enabled_plugin_disk(cdir: Path) -> bool:
    """離線檢查單一 Claude 設定目錄是否已啟用 omnikit@omnikit-local。
    enabledPlugins 明確設為 False 時視為停用，絕不因 installed_plugins.json 殘留登錄而誤判啟用。"""
    sp = cdir / "settings.json"
    if sp.is_file():
        try:
            sdoc = claude_allow.load(sp)
        except (OSError, ValueError):
            sdoc = {}
        ep = sdoc.get("enabledPlugins") if isinstance(sdoc, dict) else None
        if isinstance(ep, dict) and sync.PLUGIN_ID in ep:
            return ep.get(sync.PLUGIN_ID) is True
    inst = cdir / "plugins" / "installed_plugins.json"
    if inst.is_file():
        try:
            idoc = json.loads(inst.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            idoc = {}
        if isinstance(idoc, dict):
            plugs = idoc.get("plugins")
            if isinstance(plugs, dict) and sync.PLUGIN_ID in plugs:
                return True
            if isinstance(plugs, list) and any(isinstance(p, dict) and p.get("id") == sync.PLUGIN_ID for p in plugs):
                return True
    return False


def _warroom_hook_installed(state: Path, *, env: sync.Env | None = None,
                            claude_dirs: list[Path] | None = None) -> tuple[bool, str]:
    """驗證 warroom_hook.py 是否已實際安裝並啟用於 Claude 設定目錄（薄 plugin 或 settings.json 備案），
    不會只看到 marketplace 來源檔存在就判通過，也不因畸形 hooks.json（如 {\"hooks\": [1]}）拋錯；
    若某目錄已配置有效的 settings.json 備案 hook，不因損壞的 plugin hooks.json 而誤提前判失敗。"""
    plug_folder = state / "claude-marketplace" / "plugins" / "omnikit"
    plug_hooks = plug_folder / "hooks" / "hooks.json"
    src_ok = False
    src_err: str | None = None
    if plug_hooks.is_file():
        src_ok, src_err = _hooks_file_has_warroom(plug_hooks)

    dirs = list(claude_dirs or [])
    if not dirs:
        if src_err:
            return False, f"薄 plugin hooks.json 結構錯誤或損毀：{src_err}"
        if src_ok:
            return False, "僅有 marketplace 來源 hooks.json，尚未驗證任何 Claude 設定目錄是否安裝啟用：跑 uv run engine/scripts/sync.py sync"
        return False, "尚未安裝到薄 plugin 或 Claude 設定目錄：跑 uv run engine/scripts/sync.py sync"

    can_query_cli = env is not None and bool(env.which("claude") or env.runner is not None)
    claude_exe = (env.which("claude") or "claude") if env is not None else "claude"
    missing_dirs: list[str] = []
    plugin_errs: list[str] = []
    modes: set[str] = set()
    for d in dirs:
        installed_here = False
        if can_query_cli and env is not None:
            cenv = sync.claude_cli_env(env.home, d)
            entry = sync.find_claude_plugin_entry(env, claude_exe, cenv)
            if entry is not None and entry.get("enabled") is True:
                read_dir = Path(str(entry.get("readFromFolder") or ""))
                cand_hooks = read_dir / "hooks" / "hooks.json" if str(read_dir) else plug_hooks
                ok_here, err_here = _hooks_file_has_warroom(cand_hooks)
                if err_here:
                    plugin_errs.append(f"{d.name} 薄 plugin hooks.json 異常：{err_here}")
                elif ok_here:
                    installed_here = True
                    modes.add("薄 plugin")
        elif src_ok and _dir_has_enabled_plugin_disk(d):
            installed_here = True
            modes.add("薄 plugin")
        elif src_err and _dir_has_enabled_plugin_disk(d):
            plugin_errs.append(f"{d.name} 薄 plugin hooks.json 結構錯誤或損毀：{src_err}")

        if not installed_here:
            sp = d / "settings.json"
            if sp.is_file():
                try:
                    sdoc = claude_allow.load(sp)
                except (OSError, ValueError):
                    sdoc = {}
                fb_ok, _fb_err = _hooks_doc_has_warroom(sdoc)
                if fb_ok:
                    installed_here = True
                    modes.add("settings.json 備案")
        if not installed_here:
            missing_dirs.append(d.name or str(d))

    if missing_dirs:
        if plugin_errs:
            return False, "；".join(plugin_errs)
        if src_err:
            return False, f"薄 plugin hooks.json 結構錯誤或損毀：{src_err}"
        return False, f"Claude 設定目錄（{'、'.join(missing_dirs)}）尚未安裝啟用 warroom_hook.py：跑 uv run engine/scripts/sync.py sync"
    return True, f"已實際安裝並啟用（{'＋'.join(sorted(modes))}）；Codex 暫不接，避免要求重新信任 hooks"


def _git_head_short(repo_dir: Path | None) -> str:
    if repo_dir is None or not repo_dir.is_dir():
        return "unknown"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    rev = (proc.stdout or "").strip()
    return rev if proc.returncode == 0 and rev else "unknown"


def _ver_tuple(raw: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", str(raw or ""))]
    return tuple(nums) if nums else (0,)


def check_warroom(state: Path, now: datetime | None = None, *, env: sync.Env | None = None,
                  claude_dirs: list[Path] | None = None, head_rev: str | None = None,
                  environ: dict[str, str] | None = None) -> list[dict]:
    """M1 第 0 層入口：驗證 warroom_hook.py 的定義與實際安裝狀態、snapshot.json 結構與 schema v2、掉 pin 主線。"""
    out = []
    wired = any(script == claude_allow.WARROOM and event == "SessionStart" for event, script, _ in claude_allow.HOOKS)
    if not wired:
        out.append(row("戰情台", "claude", "SessionStart 戰情台前 3 名（warroom_hook.py）", FAIL,
                       "claude_allow.HOOKS 沒有 warroom_hook.py"))
    else:
        _wh_mod = extension_probes.try_import("warroom_hook")
        inst_ok, inst_detail = _warroom_hook_installed(state, env=env, claude_dirs=claude_dirs)
        if _wh_mod is None:
            if not inst_ok:
                return []
            out.append(row("戰情台", "claude", "SessionStart 戰情台前 3 名（warroom_hook.py）",
                           WARN, f"warroom_hook 模組缺席但 hook 仍已安裝（{inst_detail}）"))
            return out
        if inst_ok:
            eff_env = os.environ if environ is None else environ
            file_on = _wh_mod.is_enabled(state, env={})
            eff_on = _wh_mod.is_enabled(state, env=eff_env)
            if not file_on and not eff_on:
                inst_detail = f"{inst_detail}（已於 kit.yaml 設為關閉，開場靜默）"
            elif not file_on and eff_on:
                inst_detail = f"{inst_detail}（kit.yaml 設為關閉，但目前受環境變數 OMNIKIT_WARROOM_HOOK 覆寫為啟用）"
            elif file_on and not eff_on:
                inst_detail = f"{inst_detail}（目前受環境變數設為關閉，開場靜默）"
        out.append(row("戰情台", "claude", "SessionStart 戰情台前 3 名（warroom_hook.py）",
                       OK if inst_ok else WARN, inst_detail))
    snap = state / "cockpit" / "snapshot.json"
    if not snap.is_file():
        out.append(row("戰情台", "", "snapshot.json", OK, "還沒有快照（戰情台 hook 保持靜默）；要看就跑 uv run engine/scripts/kit.py next --refresh"))
        return out
    try:
        doc = json.loads(snap.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        out.append(row("戰情台", "", "snapshot.json", WARN, f"讀不到或損毀：{type(exc).__name__}"))
        return out
    if not isinstance(doc, dict):
        out.append(row("戰情台", "", "snapshot.json", WARN, f"結構錯誤：頂層應為物件，實際為 {type(doc).__name__}"))
        return out
    ver = doc.get("schema_version")
    made = None
    try:
        raw_ts = doc.get("overview_generated_at") or doc.get("generated_at")
        made = datetime.fromisoformat(str(raw_ts)) if raw_ts else None
    except (TypeError, ValueError):
        made = None
    ref = now or datetime.now(UTC)
    age_h = (ref - made).total_seconds() / 3600.0 if made and made.tzinfo else None
    if ver != 2:
        out.append(row("戰情台", "", "snapshot.json schema", WARN, f"schema_version={ver}：重跑 collector.py --write-snapshot 升到 v2"))
    elif age_h is None or age_h > 24:
        out.append(row("戰情台", "", "snapshot.json", WARN, "總覽超過 24 小時沒更新：SessionStart 戰情台會保持靜默"))
    else:
        drift_rows = [r for r in doc.get("pin_drift") or [] if isinstance(r, dict)]
        drift = len(drift_rows)
        drift_names = "、".join(str(r.get("title") or r.get("project_name") or r.get("thread_id") or "名稱未知") for r in drift_rows)
        queue = Counter(r.get("kind") for r in doc.get("attention_queue") or [] if isinstance(r, dict))
        cv = str(doc.get("contract_version") or "")
        out.append(row("戰情台", "", "snapshot.json", OK if not drift else WARN,
                       "schema v2" + (f" / contract {cv}" if cv else "") + f"、{age_h:.1f} 小時前；"
                       f"待處理 {queue['needs_me']}、可收尾 {queue['harvestable']}、異常 {queue['sick']} 筆（見總覽戰情佇列）"
                       + (f"；掉 pin 主線 {drift} 條：{drift_names}（請核對釘選狀態）" if drift else "")))
        if _ver_tuple(cv) < (2, 1):
            out.append(row("戰情台", "", "snapshot.json 契約版本", WARN,
                           f"contract_version={cv or '缺失'}（< 2.1）：重跑 collector.py --write-snapshot 升級 B2 契約"))
        writer = doc.get("writer")
        writer_rev = str(writer.get("code_rev") or "").strip() if isinstance(writer, dict) else ""
        cur_rev = head_rev if head_rev is not None else (
            _git_head_short(sync.resolve_real_repo(env.repo, env.state)) if env is not None else "unknown"
        )
        if cur_rev != "unknown" and writer_rev and writer_rev != "unknown" and writer_rev != cur_rev:
            out.append(row("戰情台", "", "cockpit server 版本對帳", WARN,
                           f"server 跑的是舊碼（writer.code_rev={writer_rev} != HEAD {cur_rev}）："
                           "請重啟 cockpit server 並重跑 collector.py --write-snapshot"))
    return out


def check_mem_roundtrip(env: sync.Env, environ=None, runner=None) -> list[dict]:
    """記憶真的來回一次（Q17）：寫一條測試記憶、換資料夾搜出來、忘掉、確認搜不到；跑完不留測試資料。"""
    import omnikit_mem

    e = dict(os.environ if environ is None else environ)
    try:
        res = omnikit_mem.roundtrip(env.state, runner=runner, env=e, home=env.home)
    except Exception as exc:  # noqa: BLE001
        return [row("記憶核心", "", "寫入→換資料夾搜尋→忘掉 來回測試", FAIL, f"執行失敗：{exc}")]
    detail = str(res.get("line") or "").removeprefix("記憶來回測試：")
    status_v = WARN if res.get("skipped") else (OK if res.get("ok") else FAIL)
    return [row("記憶核心", "", "寫入→換資料夾搜尋→忘掉 來回測試", status_v, detail)]


_CODEX_MATCHER_EVENTS = frozenset({
    "pre_tool_use",
    "permission_request",
    "post_tool_use",
    "session_start",
    "session_end",
    "subagent_start",
    "subagent_stop",
    "pre_compact",
    "post_compact",
})
_CODEX_CTX_LIMIT_EVENTS = frozenset({
    "pre_tool_use",
    "post_tool_use",
    "session_start",
    "user_prompt_submit",
    "subagent_start",
})
_CODEX_DEFAULT_TIMEOUT_SEC = 600
_CODEX_DEFAULT_CTX_LIMIT = 2500


def _codex_effective_command(handler: dict) -> str:
    """依 openai/codex discovery.rs 選出本平台實際執行的命令（Windows 優先 commandWindows／command_windows）。"""
    cmd = handler.get("command") if isinstance(handler.get("command"), str) else ""
    if os.name == "nt":
        win_cmd = handler.get("commandWindows") if "commandWindows" in handler else handler.get("command_windows")
        if isinstance(win_cmd, str):
            return win_cmd
    return cmd


def _codex_normalize_timeout(ev_label: str, raw_timeout: object) -> int:
    val = int(raw_timeout) if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) else None
    if ev_label in ("session_end", "interrupt"):
        return max(1, min(3, 1 if val is None else val))
    return max(1, _CODEX_DEFAULT_TIMEOUT_SEC if val is None else val)


def _codex_hook_hash(ev_label: str, group: dict, handler: dict) -> str:
    """依 openai/codex rust-v0.174.0 discovery.rs::hook_hash 與 fingerprint.rs::version_for_toml 計算正規化指紋（sha256:...）。"""
    htype = str(handler.get("type") or "command")
    h_norm: dict[str, object] = {}
    if htype == "command":
        h_norm["type"] = "command"
        h_norm["command"] = _codex_effective_command(handler)
        h_norm["timeout"] = _codex_normalize_timeout(ev_label, handler.get("timeout"))
        h_norm["async"] = bool(handler.get("async", False))
        if isinstance(handler.get("statusMessage"), str):
            h_norm["statusMessage"] = handler["statusMessage"]
        if handler.get("onFailure") is not None:
            h_norm["onFailure"] = handler["onFailure"]
        acl = handler.get("additionalContextLimit")
        if (
            ev_label in _CODEX_CTX_LIMIT_EVENTS
            and isinstance(acl, int)
            and not isinstance(acl, bool)
            and acl != _CODEX_DEFAULT_CTX_LIMIT
        ):
            h_norm["additionalContextLimit"] = acl
    else:
        for k, v in handler.items():
            if v is not None:
                h_norm[k] = v
        h_norm["timeout"] = _codex_normalize_timeout(ev_label, handler.get("timeout"))
    obj: dict[str, object] = {"event_name": ev_label, "hooks": [h_norm]}
    matcher = group.get("matcher")
    if ev_label in _CODEX_MATCHER_EVENTS and isinstance(matcher, str):
        obj["matcher"] = matcher
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _codex_state_for_handler(
    hook_state: dict, toml_p: Path, ev_label: str, gi: int, hi: int
) -> dict | None:
    """從 [hooks.state] 精準比對 Codex 0.174.0 完整字串 key（區分大小寫與路徑分隔符，拒收別名與短 ID）。"""
    accepted = {str(toml_p)}
    try:
        accepted.add(str(toml_p.resolve()))
    except OSError:
        pass
    suffix = f":{ev_label}:{gi}:{hi}"
    for key, val in hook_state.items():
        if not isinstance(val, dict):
            continue
        ks = str(key)
        if not ks.endswith(suffix):
            continue
        src = ks[: -len(suffix)]
        if src in accepted:
            return val
    return None


def _codex_toml_hooks_wired(
    codex_dir: Path, *, check_trust: bool = True, all_scripts: bool = False, expect_delegation: bool = False,
) -> tuple[bool, str]:
    """真實讀取 Codex config.toml，核對 [features].hooks、記憶或全套掛載、enabled 與 trusted_hash。"""
    toml_p = codex_dir / "config.toml"
    if not toml_p.is_file():
        return False, f"{codex_dir.name}/config.toml 不存在"
    try:
        raw = toml_p.read_text(encoding="utf-8-sig", errors="replace")
        tdoc = tomllib.loads(raw) if raw.strip() else {}
    except (OSError, ValueError) as exc:
        return False, f"{codex_dir.name}/config.toml 解析失敗（{exc}）"
    features = tdoc.get("features") if isinstance(tdoc.get("features"), dict) else {}
    if features.get("hooks") is False:
        return False, f"{codex_dir.name}/config.toml 的 [features].hooks=false"
    hooks_tbl = tdoc.get("hooks") if isinstance(tdoc.get("hooks"), dict) else {}

    def _find_handlers(ev_name: str, script_name: str) -> list[tuple[int, int, dict, dict]]:
        matches: list[tuple[int, int, dict, dict]] = []
        groups = hooks_tbl.get(ev_name)
        if not isinstance(groups, list):
            return matches
        for gi, g in enumerate(groups):
            if not isinstance(g, dict):
                continue
            entries = g.get("hooks") if isinstance(g.get("hooks"), list) else []
            for hi, h in enumerate(entries):
                if not isinstance(h, dict):
                    continue
                eff_cmd = _codex_effective_command(h)
                if re.search(r"(?<![\w.-])" + re.escape(script_name) + r"(?![\w.-])", eff_cmd):
                    matches.append((gi, hi, g, h))
        return matches

    required = (
        ("SessionStart", "session_start", "t3_watch.py"),
        ("Stop", "stop", "session_nudge.py"),
    )
    if all_scripts:
        required = tuple(
            (event, re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower(), script)
            for script, event in sync.codex_hooks.ALL_EVENTS.items()
            if script in CODEX_SCRIPTS or expect_delegation or _find_handlers(event, script)
        )
    missing: list[str] = []
    found_map: dict[str, tuple[str, list[tuple[int, int, dict, dict]]]] = {}
    for ev_name, ev_label, script_name in required:
        hits = _find_handlers(ev_name, script_name)
        if hits:
            if len(hits) != 1:
                return False, f"{ev_name}:{script_name} 重複掛載"
            gi, hi, group, handler = hits[0]
            state = hooks_tbl.get("state")
            entry = _codex_state_for_handler(state, toml_p, ev_label, gi, hi) if isinstance(state, dict) else None
            if entry and entry.get("enabled") is False:
                return False, f"{ev_name}:{script_name} 已停用"
            if (handler.get("type") != "command"
                    or handler.get("async", False) is not False
                    or (ev_label in _CODEX_MATCHER_EVENTS
                        and group.get("matcher") != sync.codex_hooks.MATCHERS.get(script_name))):
                return False, f"{ev_name}:{script_name} 類型、同步執行或 matcher 不符"
        if not hits:
            missing.append(f"{ev_name}:{script_name}")
        else:
            found_map[f"{ev_name}:{script_name}"] = (ev_label, hits)
    if missing:
        return False, f"{codex_dir.name}/config.toml 缺少 {', '.join(missing)}"

    if check_trust:
        hook_state = hooks_tbl.get("state") if isinstance(hooks_tbl.get("state"), dict) else {}
        untrusted: list[str] = []
        for label, (ev_label, hits) in found_map.items():
            trusted_one = False
            for gi, hi, g, h in hits:
                st = _codex_state_for_handler(hook_state, toml_p, ev_label, gi, hi)
                if st is None or st.get("enabled") is False:
                    continue
                th = str(st.get("trusted_hash") or "").strip()
                if th and th == _codex_hook_hash(ev_label, g, h):
                    trusted_one = True
                    break
            if not trusted_one:
                untrusted.append(label)
        if untrusted:
            return False, f"{codex_dir.name} hooks 尚未信任、已停用或指紋不符（{', '.join(untrusted)}；請於 Codex 執行 /hooks 信任）"
    return True, ""


def _hooks_doc_has_mem_both(doc: object) -> tuple[bool, list[str]]:
    """檢查 settings.json 或 hooks.json 是否同時於 SessionStart 與 Stop 掛載 mem_hook.py。"""
    if not isinstance(doc, dict):
        return False, ["SessionStart", "Stop"]
    hooks_obj = doc.get("hooks")
    if not isinstance(hooks_obj, dict):
        return False, ["SessionStart", "Stop"]
    missing: list[str] = []
    for ev in ("SessionStart", "Stop"):
        groups = hooks_obj.get(ev)
        ok_ev = isinstance(groups, list) and any(
            claude_allow.is_ours(h, claude_allow.MEM)
            for g in groups
            if isinstance(g, dict)
            for h in (g.get("hooks") if isinstance(g.get("hooks"), list) else [])
            if isinstance(h, dict)
        )
        if not ok_ev:
            missing.append(ev)
    return not missing, missing


def _claude_active_plugin_hooks_path(env: sync.Env, cdir: Path, *, allow_cli: bool = False) -> Path | None:
    """定位 Claude 設定目錄中 omnikit@omnikit-local 作用中的實際 hooks.json 檔案。
    若 installed_plugins.json 已明確登記作用中版本，絕不回退到 cache 內舊版目錄替代。"""
    if allow_cli:
        claude_exe = env.which("claude") or "claude"
        entry = sync.find_claude_plugin_entry(env, claude_exe, sync.claude_cli_env(env.home, cdir))
        if isinstance(entry, dict) and entry.get("enabled") is True:
            rdf = str(entry.get("readFromFolder") or "").strip()
            if rdf:
                hp = Path(rdf) / "hooks" / "hooks.json"
                if hp.is_file():
                    return hp
    inst_p = cdir / "plugins" / "installed_plugins.json"
    if inst_p.is_file():
        try:
            idoc = json.loads(inst_p.read_text("utf-8-sig", errors="replace"))
        except (OSError, ValueError):
            idoc = None
        if isinstance(idoc, dict):
            plugs = idoc.get("plugins")
            entries: list[dict] = []
            if isinstance(plugs, dict):
                val = plugs.get(sync.PLUGIN_ID)
                if isinstance(val, list):
                    entries = [x for x in val if isinstance(x, dict)]
                elif isinstance(val, dict):
                    entries = [val]
            elif isinstance(plugs, list):
                entries = [x for x in plugs if isinstance(x, dict) and x.get("id") == sync.PLUGIN_ID]
            if entries:
                for ent in entries:
                    ip = str(ent.get("installPath") or ent.get("readFromFolder") or "").strip()
                    if ip:
                        hp = Path(ip) / "hooks" / "hooks.json"
                        if hp.is_file():
                            return hp
                return None  # 作用中版本已由 installed_plugins.json 指定但缺 hooks.json，不可拿舊 cache 混充
    cache_root = cdir / "plugins" / "cache" / "omnikit-local" / "omnikit"
    if cache_root.is_dir():
        hook_files = sorted(cache_root.glob("*/hooks/hooks.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if hook_files:
            return hook_files[0]
    return None


def check_mem_health(env: sync.Env, agents: list[str], claude_dirs: list[Path], codex_dirs: list[Path]) -> list[dict]:
    """記憶引擎健康檢查：三家 mem_hook 接線、盲審 0-byte 可重跑金絲雀、NOW.md 長度閘與 decisions lint。"""
    import mem as mem_mod
    import mem_hook as mem_hook_mod
    import status as status_mod

    out: list[dict] = []
    # 1. 三家 hook 接線檢查（實際讀取設定檔，不只看常數或原始碼）
    missing_wire: list[str] = []
    if "claude-code" in agents:
        has_ss = any(ev == "SessionStart" and sc == claude_allow.MEM for ev, sc, _ in claude_allow.HOOKS)
        has_st = any(ev == "Stop" and sc == claude_allow.MEM for ev, sc, _ in claude_allow.HOOKS)
        if not (has_ss and has_st):
            missing_wire.append("Claude（claude_allow.HOOKS 缺 mem_hook.py）")
        else:
            c_targets = claude_dirs or [env.home / ".claude"]
            for cdir in c_targets:
                sp = cdir / "settings.json"
                sdoc = None
                if sp.is_file():
                    try:
                        sdoc = claude_allow.load(sp)
                    except (OSError, ValueError):
                        missing_wire.append(f"Claude({cdir.name}) settings.json 無法讀取")
                        continue
                    if isinstance(sdoc, dict) and sdoc.get("disableAllHooks") is True:
                        missing_wire.append(f"Claude({cdir.name}) settings.json 已設 disableAllHooks=true（全部 hooks 已停用）")
                        continue
                fb_ok, fb_missing = _hooks_doc_has_mem_both(sdoc) if sdoc is not None else (False, ["SessionStart", "Stop"])
                ep = sdoc.get("enabledPlugins") if isinstance(sdoc, dict) else {}
                plug_disabled_explicitly = isinstance(ep, dict) and ep.get(sync.PLUGIN_ID) is False
                plug_on = isinstance(ep, dict) and ep.get(sync.PLUGIN_ID) is True
                plug_ok = False
                plug_err: str | None = None
                if plug_on or (not plug_disabled_explicitly and env.runner is not None):
                    hp = _claude_active_plugin_hooks_path(env, cdir, allow_cli=(env.runner is not None))
                    if hp is None:
                        if plug_on:
                            plug_err = f"Claude({cdir.name}) 已啟用薄 plugin 但找不到實際安裝的 hooks.json"
                    else:
                        try:
                            hdoc = json.loads(hp.read_text("utf-8-sig", errors="replace"))
                            p_ok, p_miss = _hooks_doc_has_mem_both(hdoc)
                            if p_ok:
                                plug_ok = True
                            else:
                                plug_err = f"Claude({cdir.name}) 薄 plugin hooks.json 缺少 {', '.join(f'{e}:mem_hook.py' for e in p_miss)}"
                        except (OSError, ValueError):
                            plug_err = f"Claude({cdir.name}) 薄 plugin hooks.json 無法讀取"
                if plug_ok or fb_ok:
                    continue
                if plug_err:
                    missing_wire.append(plug_err)
                elif sdoc is None:
                    missing_wire.append(f"Claude({cdir.name}) 缺少 settings.json 與薄 plugin 安裝檔")
                else:
                    missing_wire.append(f"Claude({cdir.name}) settings.json 缺少 {', '.join(f'{e}:mem_hook.py' for e in fb_missing)}")
    if "antigravity" in agents:
        gp = env.home / ".gemini" / "config" / "plugins" / "omnikit" / "hooks.json"
        if not gp.is_file() or "mem_hook.py" not in gp.read_text("utf-8", errors="replace"):
            missing_wire.append("Antigravity（薄 plugin 缺 mem_hook.py）")
    if "codex" in agents:
        real_repo = sync.resolve_real_repo(env.repo, env.state)
        tw = real_repo / "engine" / "scripts" / "t3_watch.py"
        sn = real_repo / "engine" / "scripts" / "session_nudge.py"
        if (tw.is_file() and "mem_hook" not in tw.read_text("utf-8", errors="replace")) or (
            sn.is_file() and "capture_considered_from_hook" not in sn.read_text("utf-8", errors="replace")
        ):
            missing_wire.append("Codex（t3_watch/session_nudge 未掛記憶或 considered 捕捉）")
        else:
            x_targets = codex_dirs or [env.home / ".codex"]
            for xdir in x_targets:
                ok_x, why_x = _codex_toml_hooks_wired(xdir)
                if not ok_x:
                    missing_wire.append(f"Codex（{why_x}）")
    out.append(row("記憶核心", "", "三家 Hook 接線", OK if not missing_wire else WARN,
                   "Claude / Codex / Antigravity 接線完整" if not missing_wire else "；".join(missing_wire)))

    # 2. 盲審 0-byte 金絲雀（純記憶體／隔離查詢，絕不寫檔）
    try:
        c_scratch = mem_hook_mod.render_context(
            {"cwd": str(env.home / ".t3" / "scratch" / "wt-omnikit-canary")},
            state_dir=env.state, home=env.home, env={},
        )
        c_off = mem_hook_mod.render_context(
            {"cwd": str(env.repo)},
            state_dir=env.state, home=env.home, env={"OMNIKIT_MEM": "off"},
        )
        c_recall = mem_mod.recall(env.state, "OmniKit", "決策", env={"OMNIKIT_BLIND": "1"})
        canary_ok = (c_scratch == "" and c_off == "" and c_recall.get("results") == [])
        canary_detail = "scratch / OMNIKIT_MEM=off / OMNIKIT_BLIND=1 皆為 0 bytes" if canary_ok else (
            f"偵測到盲審外洩（scratch={len(c_scratch)}B, off={len(c_off)}B, recall={len(c_recall.get('results') or [])}）"
        )
        out.append(row("記憶核心", "", "盲審 0-byte 隔離金絲雀", OK if canary_ok else FAIL, canary_detail))
    except Exception as exc:  # noqa: BLE001
        out.append(row("記憶核心", "", "盲審 0-byte 隔離金絲雀", FAIL, f"金絲雀執行失敗：{exc}"))

    # 3. 活躍專案 NOW.md 長度閘與 decisions lint
    status_root = env.state / "status"
    over_now: list[str] = []
    lint_bad: list[str] = []
    checked_projs = 0
    if status_root.is_dir():
        for pdir in sorted(status_root.iterdir(), key=lambda p: p.name.lower()):
            if not pdir.is_dir() or pdir.name.startswith("."):
                continue
            now_f = pdir / "NOW.md"
            dec_d = pdir / "decisions"
            if not now_f.is_file() and not dec_d.is_dir():
                continue
            checked_projs += 1
            if now_f.is_file():
                sz = now_f.stat().st_size
                if sz > status_mod.NOW_MAX_BYTES:
                    over_now.append(f"{pdir.name}({sz:,}B > {status_mod.NOW_MAX_BYTES:,}B)")
            if dec_d.is_dir():
                errs = mem_mod.lint_decisions(env.state, pdir.name)
                if errs:
                    lint_bad.append(f"{pdir.name}({len(errs)} 項)")
    if over_now:
        out.append(row("記憶核心", "", "NOW.md 長度閘（<= 6 KB）", WARN,
                       f"超標：{'、'.join(over_now[:5])}（跑 uv run engine/scripts/status.py now-archive --project <專案>）"))
    else:
        out.append(row("記憶核心", "", "NOW.md 長度閘（<= 6 KB）", OK,
                       f"已檢 {checked_projs} 個專案皆 <= 6,144 B" if checked_projs else "尚無專案狀態檔"))
    if lint_bad:
        out.append(row("記憶核心", "", "決策檔 lint", WARN, f"格式異常：{'、'.join(lint_bad[:5])}"))
    else:
        out.append(row("記憶核心", "", "決策檔 lint", OK, "0 錯誤"))
    return out


_GITHUB_SLUG_RE = re.compile(
    r"(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def _github_slug_from_url(url: str) -> str | None:
    m = _GITHUB_SLUG_RE.match(str(url or "").strip())
    return m.group(1) if m else None


def _hooks_path_matches(repo: Path, cur_hp: str) -> bool:
    """比對 core.hooksPath（支援 .githooks、./.githooks、.githooks/ 與等價絕對路徑）是否指向 repo/.githooks。"""
    raw = str(cur_hp or "").strip()
    if not raw:
        return False
    expected = (repo / ".githooks").resolve()
    cand = Path(raw)
    resolved = cand.resolve() if cand.is_absolute() else (repo / cand).resolve()
    return os.path.normcase(str(resolved)) == os.path.normcase(str(expected))


def check_repo_git_security(
    repo: Path,
    *,
    run=subprocess.run,
    check_remote: bool = True,
    is_dev: bool | None = None,
) -> list[dict]:
    """F-03 / PC-HIST-026：檢查開發模式下本機 `.githooks` 之 `core.hooksPath` 啟用狀態與遠端 GitHub `main` 分支保護。"""
    out: list[dict] = []
    if not (repo / ".git").exists():
        return out

    dev_mode = True if is_dev is None else bool(is_dev)
    githooks_dir = repo / ".githooks"
    if githooks_dir.is_dir():
        hooks_cnt = sum(1 for p in githooks_dir.iterdir() if p.is_file())
        try:
            r = run(
                ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
            )
            cur_hp = (r.stdout or "").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            out.append(row("安全護欄", "", "本機 git core.hooksPath", UNKNOWN, f"查詢失敗：{exc}"))
            cur_hp = None
        if cur_hp is not None:
            if _hooks_path_matches(repo, cur_hp):
                out.append(row("安全護欄", "", "本機 git core.hooksPath", OK, f"{cur_hp}（已啟用 {hooks_cnt} 支本機安全鉤子）"))
            elif not dev_mode:
                out.append(row(
                    "安全護欄", "", "本機 git core.hooksPath", OK,
                    "標準安裝不設 git hook，已跳過（僅開發模式需啟用 .githooks）",
                ))
            else:
                cur_lbl = cur_hp or "（空值，未啟用）"
                out.append(row(
                    "安全護欄", "", "本機 git core.hooksPath", FAIL,
                    f"目前為 {cur_lbl}，.githooks/ 內 {hooks_cnt} 支金鑰／隱私／考卷鎖鉤子未生效；"
                    "確認後執行 git config core.hooksPath .githooks 或 uv run engine/scripts/doctor.py --fix-git-hooks",
                ))

    if not check_remote:
        return out

    slug: str | None = None
    try:
        r_url = run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
        if r_url.returncode == 0:
            slug = _github_slug_from_url(r_url.stdout or "")
    except (OSError, subprocess.SubprocessError):
        slug = None
    if not slug:
        return out

    try:
        r_bp = run(
            ["gh", "api", f"repos/{slug}/branches/main/protection"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        out.append(row("安全護欄", "GitHub", "遠端 main 分支保護", OK, f"{slug}（離線或無 gh CLI，已跳過）"))
        return out

    combined = f"{r_bp.stdout or ''}\n{r_bp.stderr or ''}"
    if r_bp.returncode == 0:
        try:
            bp = json.loads(r_bp.stdout or "{}")
            ctxs = ((bp.get("required_status_checks") or {}).get("contexts") or []) if isinstance(bp, dict) else []
            enf = bool((bp.get("enforce_admins") or {}).get("enabled")) if isinstance(bp, dict) else False
            out.append(row(
                "安全護欄", "GitHub", "遠端 main 分支保護", OK,
                f"{slug} main 已受保護（required checks={len(ctxs)} 項、enforce_admins={enf}）",
            ))
        except ValueError:
            out.append(row("安全護欄", "GitHub", "遠端 main 分支保護", OK, f"{slug} main 已受保護"))
    elif "branch not protected" in combined.lower():
        out.append(row(
            "安全護欄", "GitHub", "遠端 main 分支保護", WARN,
            f"{slug} main 未啟用分支保護（GitHub API 回 404 / Branch not protected）；請確認後以 gh api 開啟保護與 required checks",
        ))
    else:
        out.append(row("安全護欄", "GitHub", "遠端 main 分支保護", OK, f"{slug}（離線／未登入或權限限制，已跳過）"))
    return out


def fix_git_hooks_path(repo: Path, *, run=subprocess.run, state: Path | None = None) -> tuple[bool, str]:
    """顯式修復開發模式本機 repo 的 core.hooksPath 為 `.githooks`（僅於使用者下 --fix-git-hooks 時執行）。"""
    if state is not None and not edition.is_dev(state=state, repo=repo):
        return False, (
            "目前為標準安裝（standard），為避免覆寫或誤切為開發模式，拒絕自動設定 core.hooksPath；"
            "若確為開發機，請先執行 uv run engine/scripts/edition.py --set dev 後再重跑 --fix-git-hooks"
        )
    if not (repo / ".git").exists() or not (repo / ".githooks").is_dir():
        return False, f"{repo} 缺少 .git 或 .githooks 目錄"
    r = run(
        ["git", "-C", str(repo), "config", "core.hooksPath", ".githooks"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
    )
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or f"exit {r.returncode}").strip()
    return True, f"{repo} 已設定 core.hooksPath = .githooks"


def check_anti_rot_health(env: sync.Env, agents: list[str]) -> list[dict]:
    """Anti-Rot Harness v1 健康檢查：三家防壓縮失真 Hook 接線與盲審壓縮復原 0-byte 隔離金絲雀。"""
    anti_rot_mod = extension_probes.try_import("anti_rot")
    if anti_rot_mod is None:
        return []

    out: list[dict] = []
    missing: list[str] = []
    if "claude-code" in agents:
        has_pc = any(ev == "PreCompact" and sc == claude_allow.ANTIROT for ev, sc, _ in claude_allow.HOOKS)
        has_sc = (
            any(ev == "SessionStart" and sc == claude_allow.ANTIROT for ev, sc, _ in claude_allow.HOOKS)
            and claude_allow.MATCHERS.get(("SessionStart", claude_allow.ANTIROT)) == "compact"
        )
        if not (has_pc and has_sc):
            missing.append("Claude（claude_allow.HOOKS 缺 PreCompact 或 SessionStart[compact]）")
    if "codex" in agents:
        if claude_allow.ANTIROT not in CODEX_SCRIPTS:
            missing.append("Codex（CODEX_SCRIPTS 缺 anti_rot.py）")
        real_repo = sync.resolve_real_repo(env.repo, env.state)
        tw = real_repo / "engine" / "scripts" / "t3_watch.py"
        if tw.is_file() and "render_compact_recovery" not in tw.read_text("utf-8", errors="replace"):
            missing.append("Codex（t3_watch 未附掛 compact 復原注入）")
    if "antigravity" in agents:
        gp = env.home / ".gemini" / "config" / "plugins" / "omnikit" / "hooks.json"
        if not gp.is_file() or "harness_hooks.py" not in gp.read_text("utf-8", errors="replace"):
            missing.append("Antigravity（薄 plugin 缺 harness_hooks.py）")
    out.append(row("防壓縮失真", "", "三家 Anti-Rot 接線", OK if not missing else FAIL,
                   "PreCompact / SessionStart(compact) / Antigravity 探針接線完整" if not missing else "；".join(missing)))

    c_scratch = anti_rot_mod.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "canary-blind",
         "cwd": str(env.home / ".t3" / "scratch" / "wt-blind-canary")},
        env={}, state_dir=env.state, home=env.home,
    )
    c_env_blind = anti_rot_mod.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "canary-blind",
         "cwd": str(env.repo)},
        env={"OMNIKIT_BLIND": "1"}, state_dir=env.state, home=env.home,
    )
    iso_ok = (c_scratch == "" and c_env_blind == "")
    out.append(row("防壓縮失真", "", "壓縮復原盲審 0-byte 金絲雀", OK if iso_ok else FAIL,
                   "scratch / OMNIKIT_BLIND=1 於 compact 皆為 0 bytes" if iso_ok else "偵測到盲審目錄壓縮復原外洩"))

    import inspect

    stop_src = ""
    try:
        stop_src = inspect.getsource(anti_rot_mod.evaluate_stop_guards)
    except OSError:
        stop_src = ""
    tax04_fn = getattr(anti_rot_mod, "run_tax04_claim_audit", None)
    tax04_wired = callable(tax04_fn) and ("run_tax04_claim_audit" in stop_src)
    tax04_probe_ok = False
    if tax04_wired:
        try:
            probe_res = tax04_fn("【完成待收尾】已通過。")
            tax04_probe_ok = isinstance(probe_res, dict) and bool(probe_res.get("done_triggered"))
        except Exception:  # noqa: BLE001
            tax04_probe_ok = False
    out.append(row(
        "防壓縮失真", "", "TAX-04 宣稱／完工聯防（done_check＋claim_check）",
        OK if (tax04_wired and tax04_probe_ok) else WARN,
        "anti_rot.evaluate_stop_guards 已接線 run_tax04_claim_audit 並通過唯讀金絲雀"
        if (tax04_wired and tax04_probe_ok)
        else "TAX-04 尚未完整接進 Stop 入口或金絲雀未通過",
    ))
    return out


def check_tripwire_stats(state: Path) -> list[dict]:
    """彙總 ~/.omnikit/harness/tripwire-hits.jsonl 的護欄絆線命中紀錄（含近 30 天與累計，對話內不跨目錄讀檔）。"""
    from datetime import UTC, datetime, timedelta
    hits_file = state / "harness" / "tripwire-hits.jsonl"
    if not hits_file.is_file():
        return [row("自我迭代", "", "護欄絆線命中計數", OK, "尚無攔截紀錄（檔案將於首次真實攔截時自動建立）")]
    cutoff = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts: dict[str, int] = {}
    recent = 0
    total = 0
    for line in hits_file.read_text("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            if not isinstance(d, dict):
                continue
            key = f"{d.get('hook', '?')}:{d.get('rule', '?')}"
            counts[key] = counts.get(key, 0) + 1
            total += 1
            if str(d.get("ts") or "") >= cutoff:
                recent += 1
        except ValueError:
            continue
    top = "、".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5])
    detail = f"近 30 天 {recent} 次／累計 {total} 次（{top}）" if total else "累計 0 次"
    return [row("自我迭代", "", "護欄絆線命中計數", OK, detail)]


def check_hook_errors(state: Path, now: datetime | None = None) -> list[dict]:
    """彙總 <狀態目錄>/harness/hook-errors.jsonl：harness_hooks／claim_check 例外時照樣 fail-open 回 0，但每次記一行。
    近 30 天 0 次是 OK；有就 WARN，列各 hook 次數與最近一次的例外類型（純唯讀）。"""
    item = "hook 靜默失效計數"
    p = state / "harness" / "hook-errors.jsonl"
    try:
        if not p.is_file():
            return [row("自我迭代", "", item, OK, "0 次（harness_hooks、claim_check 沒有吞掉的例外）")]
        raw_text = p.read_text("utf-8", errors="replace")
    except OSError as e:
        return [row("自我迭代", "", item, WARN, f"無法讀取記錄檔 {p}（{type(e).__name__}: {e}）")]
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts: dict[str, int] = {}
    total = 0
    last: dict = {}
    for line in raw_text.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        total += 1
        if str(d.get("ts") or "") < cutoff:
            continue
        hook = str(d.get("hook") or "?")
        counts[hook] = counts.get(hook, 0) + 1
        if str(d.get("ts") or "") >= str(last.get("ts") or ""):
            last = d
    recent = sum(counts.values())
    if not recent:
        return [row("自我迭代", "", item, OK, f"近 30 天 0 次（累計 {total} 次）")]
    per = "、".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    detail = (f"近 30 天 {recent} 次／累計 {total} 次（{per}）；最近一次 {last.get('hook', '?')} "
              f"{last.get('exc_type', '?')}（{last.get('ts', '?')}）：{str(last.get('msg') or '')[:80]}；記錄檔 {p}")
    return [row("自我迭代", "", item, WARN, detail)]


def check_papercuts(state: Path) -> list[dict]:
    """彙總 ~/.omnikit/harness/papercuts-state.json 的真實翻車與回歸重開狀態（純唯讀）。"""
    papercut = extension_probes.try_import("papercut")
    if papercut is None:
        return []

    st_file = papercut.state_path(state)
    if not st_file.is_file():
        return [row("自我迭代", "", "真實翻車題庫（papercut）", OK, "尚無紀錄（可透過 /ok 卡關或 Stop 自動採集）")]
    s = papercut.summarize(state, readonly=True)
    reopened = int(s.get("regression_reopened") or 0)
    ready = int(s.get("ready_for_triage") or 0)
    total = int(s.get("total") or 0)
    if reopened > 0:
        first = next((t["id"] for t in s.get("top_actionable") or [] if t.get("status") == "regression_reopened"), "")
        return [row("自我迭代", "", "真實翻車題庫（papercut）", WARN,
                    f"回歸重開 {reopened} 筆（如 {first}）、待處置 {ready} 筆／累計 {total} 筆（跑 papercut.py list 檢視）")]
    if s.get("sunset_warning"):
        return [row("自我迭代", "", "真實翻車題庫（papercut）", WARN,
                    f"已累積 {total} 筆逾 {papercut.SUNSET_DAYS} 天仍 0 轉化，依 Sunset Clause 建議檢討或拆除被動採集")]
    detail = f"待處置 {ready} 筆／已轉化 {s.get('converted_count', 0)} 筆／累計 {total} 筆"
    return [row("自我迭代", "", "真實翻車題庫（papercut）", OK, detail)]


HEAVY_EAGER_MCPS = {"rea": 6000}


def _est_tokens_str(text: str) -> int:
    if not text:
        return 0
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_n = len(text) - ascii_n
    return max(1, ascii_n // 4 + int(non_ascii_n * 0.65))


def _skill_real_key(sm: Path) -> str:
    """以實際檔案身分（st_dev/st_ino，退回 realpath）識別 SKILL.md，正確去重 Windows junction／symlink 別名。"""
    try:
        st = sm.stat()
        if st.st_ino:
            return f"ino:{st.st_dev}:{st.st_ino}"
    except OSError:
        pass
    try:
        return os.path.normcase(os.path.realpath(str(sm)))
    except OSError:
        return os.path.normcase(str(sm))


def _scan_skill_dir_frontmatter(
    sdir: Path, *, dialect: str, exclude_real: set[str] | None = None
) -> tuple[int, int, int, int]:
    """掃描單一 skills 目錄下會被隱式載入開場的技能描述：(總 bytes, 估算 tok, OmniKit 內建數, 外部未納管數)。"""
    import yaml as _yaml
    if not sdir.is_dir():
        return 0, 0, 0, 0
    local_seen: set[str] = set()
    total_b, total_tok, ok_cnt, ext_cnt = 0, 0, 0, 0
    for child in sorted(sdir.iterdir(), key=lambda p: p.name.lower()):
        sm = child / "SKILL.md"
        if not (child.is_dir() or sync.is_link(child)) or not sm.is_file():
            continue
        real_key = _skill_real_key(sm)
        if (exclude_real is not None and real_key in exclude_real) or real_key in local_seen:
            continue
        local_seen.add(real_key)
        try:
            raw = sm.read_bytes().decode("utf-8-sig", errors="replace")
        except OSError:
            continue
        parts = raw.split("---", 2)
        fm = {}
        if len(parts) >= 3:
            try:
                loaded = _yaml.safe_load(parts[1])
                if isinstance(loaded, dict):
                    fm = loaded
            except _yaml.YAMLError:
                fm = {}
        if dialect in ("claude", "antigravity") and fm.get("disable-model-invocation") is True:
            continue
        if dialect == "codex":
            if fm.get("disable-model-invocation") is True:
                o_cfg = child / "agents" / "openai.yaml"
                if o_cfg.is_file():
                    try:
                        od = _yaml.safe_load(o_cfg.read_bytes().decode("utf-8-sig", errors="replace"))
                        if isinstance(od, dict) and isinstance(od.get("policy"), dict) and od["policy"].get("allow_implicit_invocation") is False:
                            continue
                    except _yaml.YAMLError:
                        pass
            else:
                o_cfg = child / "agents" / "openai.yaml"
                if o_cfg.is_file():
                    try:
                        od = _yaml.safe_load(o_cfg.read_bytes().decode("utf-8-sig", errors="replace"))
                        if isinstance(od, dict) and isinstance(od.get("policy"), dict) and od["policy"].get("allow_implicit_invocation") is False:
                            continue
                    except _yaml.YAMLError:
                        pass
        name = str(fm.get("name") or child.name).strip()
        desc = str(fm.get("description") or "").strip()
        entry = f"{name}: {desc}"
        total_b += len(entry.encode("utf-8"))
        total_tok += _est_tokens_str(entry)
        if sync.is_omnikit_skill(child.name):
            ok_cnt += 1
        else:
            ext_cnt += 1
    return total_b, total_tok, ok_cnt, ext_cnt


def _expand_claude_md_bytes(claude_md: Path) -> tuple[int, int]:
    """展開 CLAUDE.md 與其單行 @path 引入之常駐規則總 bytes 與估算 tokens。"""
    if not claude_md.is_file():
        return 0, 0
    try:
        raw = claude_md.read_text("utf-8-sig", errors="replace")
    except OSError:
        return 0, 0
    chunks = [raw]
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("@") and len(s) > 1 and " " not in s:
            ref_s = s[1:]
            cand = homes.expand_home(ref_s, claude_md.parent.parent) if ref_s.startswith("~") else (claude_md.parent / ref_s)
            if Path(cand).is_file():
                try:
                    chunks.append(Path(cand).read_text("utf-8-sig", errors="replace"))
                except OSError:
                    pass
    joined = "\n".join(chunks)
    return len(joined.encode("utf-8")), _est_tokens_str(joined)


_THINKING_OPTION_IDS = frozenset({"thought_level", "effort", "reasoningEffort", "reasoning_effort", "variant"})
_THINKING_MODEL_PREFIXES = ("gemini-", "claude-", "gpt-", "o1", "o3", "o4")
_THINKING_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max|ultra)$", re.IGNORECASE)


def _parse_agy_posix_path(raw: str) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", s):
        s = s[1:]
    return Path(s)


def _scan_gemini_skills_all(gem_dir: Path, *, seen_real: set[str] | None = None) -> tuple[int, int, int, int]:
    """掃描 ~/.gemini 下所有生效 skills 來源（config/skills、config/skills.json、~/.gemini/skills），去重統計。"""
    import yaml as _yaml

    seen = set() if seen_real is None else seen_real
    roots: list[tuple[Path, set[str]]] = []
    if (gem_dir / "config" / "skills").is_dir():
        roots.append((gem_dir / "config" / "skills", set()))
    sj = gem_dir / "config" / "skills.json"
    if sj.is_file():
        try:
            sdoc = json.loads(sj.read_text("utf-8-sig", errors="replace"))
            if isinstance(sdoc, dict) and isinstance(sdoc.get("entries"), list):
                for entry in sdoc["entries"]:
                    if not isinstance(entry, dict):
                        continue
                    raw_p = entry.get("path")
                    if not isinstance(raw_p, str):
                        continue
                    p = _parse_agy_posix_path(raw_p)
                    if p is not None and p.is_dir():
                        raw_excl = entry.get("exclude")
                        excl = {x for x in raw_excl if isinstance(x, str)} if isinstance(raw_excl, list) else set()
                        roots.append((p, excl))
        except (OSError, ValueError):
            pass
    if (gem_dir / "skills").is_dir():
        roots.append((gem_dir / "skills", set()))

    total_b, total_tok, ok_cnt, ext_cnt = 0, 0, 0, 0
    for sdir, excl in roots:
        for child in sorted(sdir.iterdir(), key=lambda p: p.name.lower()):
            if child.name in excl:
                continue
            sm = child / "SKILL.md"
            if not (child.is_dir() or sync.is_link(child)) or not sm.is_file():
                continue
            key = _skill_real_key(sm)
            if key in seen:
                continue
            seen.add(key)
            try:
                raw = sm.read_bytes().decode("utf-8-sig", errors="replace")
            except OSError:
                continue
            parts = raw.split("---", 2)
            fm = {}
            if len(parts) >= 3:
                try:
                    loaded = _yaml.safe_load(parts[1])
                    if isinstance(loaded, dict):
                        fm = loaded
                except _yaml.YAMLError:
                    fm = {}
            if fm.get("disable-model-invocation") is True:
                continue
            name = str(fm.get("name") or child.name).strip()
            desc = str(fm.get("description") or "").strip()
            entry_s = f"{name}: {desc}"
            total_b += len(entry_s.encode("utf-8"))
            total_tok += _est_tokens_str(entry_s)
            if sync.is_omnikit_skill(child.name):
                ok_cnt += 1
            else:
                ext_cnt += 1
    return total_b, total_tok, ok_cnt, ext_cnt


def _scan_gemini_enabled_mcps(gem_dir: Path) -> list[str]:
    """讀取 ~/.gemini 實際啟用的 MCP 伺服器清單（antigravity/mcp_config.json、plugins/*/mcp_config.json、settings.json）。"""
    enabled: set[str] = set()
    candidates: list[Path] = [
        gem_dir / "antigravity" / "mcp_config.json",
        gem_dir / "settings.json",
    ]
    pdir = gem_dir / "config" / "plugins"
    if pdir.is_dir():
        for sub in sorted(pdir.iterdir(), key=lambda p: p.name.lower()):
            if not sub.is_dir():
                continue
            for fn in ("mcp_config.json", "mcp.json", ".mcp.json"):
                fp = sub / fn
                if fp.is_file():
                    candidates.append(fp)
    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            doc = json.loads(cfg.read_text("utf-8-sig", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        ms = doc.get("mcpServers")
        if not isinstance(ms, dict):
            continue
        for mname, mspec in ms.items():
            if not isinstance(mspec, dict):
                continue
            if mspec.get("enabled") is False or mspec.get("disabled") is True:
                continue
            enabled.add(str(mname))
    return sorted(enabled)


def _selection_has_thinking(sel: dict) -> bool:
    model = str(sel.get("model") or "").strip()
    if _THINKING_SUFFIX_RE.search(model):
        return True
    for k in _THINKING_OPTION_IDS:
        val = sel.get(k)
        if isinstance(val, str) and val.strip():
            return True
    opts = sel.get("options")
    if isinstance(opts, list):
        for item in opts:
            if isinstance(item, dict) and str(item.get("id") or "") in _THINKING_OPTION_IDS:
                val = item.get("value")
                if isinstance(val, str) and val.strip():
                    return True
    elif isinstance(opts, dict):
        for k, val in opts.items():
            if str(k) in _THINKING_OPTION_IDS and isinstance(val, str) and val.strip():
                return True
    return False


def check_t3_model_selections(t3_doc: dict) -> list[dict]:
    """檢核 ~/.t3/userdata/settings.json 的預設／備援／專案模型選擇：指向已停用或不存在實例，或漏設思考程度，一律報 FAIL。"""
    if not isinstance(t3_doc, dict) or not t3_doc:
        return []
    raw_insts = t3_doc.get("providerInstances")
    has_registry = isinstance(raw_insts, (dict, list))
    inst_enabled: dict[str, bool] = {}
    driver_enabled: dict[str, list[bool]] = {}
    if isinstance(raw_insts, dict):
        for iid, spec in raw_insts.items():
            if isinstance(spec, dict):
                en = spec.get("enabled") is not False
                inst_enabled[str(iid)] = en
                drv = str(spec.get("driver") or "").strip()
                if drv:
                    driver_enabled.setdefault(drv, []).append(en)
    elif isinstance(raw_insts, list):
        for spec in raw_insts:
            if isinstance(spec, dict) and spec.get("id"):
                en = spec.get("enabled") is not False
                inst_enabled[str(spec["id"])] = en
                drv = str(spec.get("driver") or "").strip()
                if drv:
                    driver_enabled.setdefault(drv, []).append(en)

    selections: list[tuple[str, dict]] = []
    for key, val in t3_doc.items():
        if isinstance(val, dict) and key.lower().endswith("modelselection"):
            selections.append((key, val))
    proj_ov = t3_doc.get("projectSettingsOverrides")
    if isinstance(proj_ov, dict):
        for pid, cfg in proj_ov.items():
            if not isinstance(cfg, dict):
                continue
            for skey, sval in cfg.items():
                if isinstance(sval, dict) and skey.lower().endswith("modelselection"):
                    selections.append((f"projectSettingsOverrides[{pid}].{skey}", sval))

    if not selections:
        return []

    problems: list[str] = []
    for label, sel in selections:
        explicit_iid = str(sel.get("instanceId") or sel.get("providerInstanceId") or "").strip()
        provider_val = str(sel.get("provider") or "").strip()
        iid = explicit_iid or provider_val
        model = str(sel.get("model") or "").strip()
        if iid and has_registry:
            if iid in inst_enabled:
                if not inst_enabled[iid]:
                    problems.append(f"{label} 指向已停用實例 {iid}")
            elif not explicit_iid and provider_val in driver_enabled:
                if not any(driver_enabled[provider_val]):
                    problems.append(f"{label} 指向已全數停用的供應商 {provider_val}")
            else:
                problems.append(f"{label} 指向不存在的實例 {iid}")
        if model and model.lower().startswith(_THINKING_MODEL_PREFIXES) and not _selection_has_thinking(sel):
            problems.append(f"{label}（{model}）漏設思考程度")

    if problems:
        return [row("T3 健康", "T3 Code", "預設與備援模型選擇", FAIL, "；".join(problems))]
    return [row("T3 健康", "T3 Code", "預設與備援模型選擇", OK, f"已驗 {len(selections)} 項預設／備援／專案模型，皆指向啟用實例且已設思考程度")]


def check_startup_token_audit(
    env: sync.Env,
    agents: list[str],
    claude_dirs: list[Path],
    codex_dirs: list[Path],
    environ: dict | None = None,
) -> list[dict]:
    """Wave 1 B1：打破『只秤自己便當盒』盲區——全機三家真實開局總 Token 審計（含外部 Skills、Eager MCP、Plugins、孤兒過期帳號與廢棄 worktrees）。"""
    out: list[dict] = []
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    t3_root = homes.t3_userdata_dir(env.home, environ)
    t3_settings = t3_root / "settings.json"
    t3_doc: dict = {}
    if t3_settings.is_file():
        try:
            loaded = json.loads(t3_settings.read_text("utf-8-sig", errors="replace"))
            if isinstance(loaded, dict):
                t3_doc = loaded
        except (OSError, ValueError):
            t3_doc = {}

    # T3 Eager MCP 盤點（如 rea 常駐 50+ 工具 Schema）
    t3_mcps = t3_doc.get("mcpServers") if isinstance(t3_doc.get("mcpServers"), dict) else {}
    enabled_heavy_mcps: list[tuple[str, int]] = []
    enabled_t3_mcp_names: list[str] = []
    for mname, mspec in sorted(t3_mcps.items()):
        if not isinstance(mspec, dict) or mspec.get("enabled") is False:
            continue
        enabled_t3_mcp_names.append(mname)
        if mname in HEAVY_EAGER_MCPS:
            enabled_heavy_mcps.append((mname, HEAVY_EAGER_MCPS[mname]))

    # 專案根目錄常駐規則負載（Claude 展開專案 CLAUDE.md 的 @import；Codex 與 Antigravity 讀取專案 AGENTS.md）
    proj_c_rb, proj_c_rtok = _expand_claude_md_bytes(real_repo / "CLAUDE.md")
    proj_ag_md = real_repo / "AGENTS.md"
    proj_ag_txt = profiles.text(proj_ag_md) if proj_ag_md.is_file() else ""
    proj_ag_rb, proj_ag_rtok = len(proj_ag_txt.encode("utf-8")), _est_tokens_str(proj_ag_txt)

    # 1. Claude Code 真實開局總預算
    if "claude-code" in agents and claude_dirs:
        cdir = claude_dirs[0]
        g_c_rb, g_c_rtok = _expand_claude_md_bytes(cdir / "CLAUDE.md")
        rb, rtok = g_c_rb + proj_c_rb, g_c_rtok + proj_c_rtok
        sb, stok, ok_n, ext_n = _scan_skill_dir_frontmatter(cdir / "skills", dialect="claude")
        ext_plugins: list[str] = []
        sp = cdir / "settings.json"
        if sp.is_file():
            try:
                sdoc = claude_allow.load(sp)
                ep = sdoc.get("enabledPlugins") if isinstance(sdoc, dict) else None
                if isinstance(ep, dict):
                    ext_plugins = sorted(k for k, v in ep.items() if v is True and k != sync.PLUGIN_ID)
            except (OSError, ValueError):
                pass
        total_tok = rtok + stok
        c_detail = (
            f"估算 ~{total_tok:,} tok（規則展開 {rb:,} B / ~{rtok:,} tok［全域 {g_c_rtok:,}＋專案 {proj_c_rtok:,}］；"
            f"開場 Skills {ok_n + ext_n} 個［內建 {ok_n}、外部 {ext_n}］{sb:,} B / ~{stok:,} tok；"
            f"外部啟用外掛 {len(ext_plugins)} 個）"
        )
        out.append(row("開局預算審計", "Claude Code", "真實開局常駐總量", OK, c_detail))

    # 2. Codex 真實開局總預算
    if "codex" in agents and codex_dirs:
        xdir = codex_dirs[0]
        ag_md = xdir / "AGENTS.md"
        x_txt = profiles.text(ag_md) if ag_md.is_file() else ""
        g_x_rb, g_x_rtok = len(x_txt.encode("utf-8")), _est_tokens_str(x_txt)
        x_rb, x_rtok = g_x_rb + proj_ag_rb, g_x_rtok + proj_ag_rtok
        sb1, stok1, ok1, ext1 = _scan_skill_dir_frontmatter(xdir / "skills", dialect="codex")
        sb2, stok2, ok2, ext2 = _scan_skill_dir_frontmatter(env.home / ".agents" / "skills", dialect="codex")
        mcp_cnt = 0
        ctoml = xdir / "config.toml"
        if ctoml.is_file():
            try:
                tdoc = tomllib.loads(ctoml.read_text("utf-8-sig", errors="replace"))
                ms = tdoc.get("mcp_servers")
                if isinstance(ms, dict):
                    mcp_cnt = sum(1 for v in ms.values() if isinstance(v, dict) and v.get("enabled", True) is not False)
            except (OSError, ValueError):
                pass
        x_total = x_rtok + stok1 + stok2
        x_detail = (
            f"估算 ~{x_total:,} tok（規則 {x_rb:,} B / ~{x_rtok:,} tok［全域 {g_x_rtok:,}＋專案 {proj_ag_rtok:,}］；"
            f"開場 Skills {ok1 + ok2 + ext1 + ext2} 個［內建 {ok1 + ok2}、外部 {ext1 + ext2}］"
            f"{sb1 + sb2:,} B / ~{stok1 + stok2:,} tok；啟用 MCP {mcp_cnt} 個）"
        )
        out.append(row("開局預算審計", "Codex", "真實開局常駐總量", OK, x_detail))

    # 3. Antigravity（含 ~/.gemini/config/skills.json、~/.gemini MCP、T3 實例獨立外部 config/skills 與重型 Eager MCP）真實開局總預算
    if "antigravity" in agents:
        gem_dir = env.home / ".gemini"
        g_ag = profiles.text(gem_dir / "AGENTS.md") if (gem_dir / "AGENTS.md").is_file() else ""
        g_pe = profiles.text(gem_dir / "GEMINI.md") if (gem_dir / "GEMINI.md").is_file() else ""
        g_g_rb = len((g_ag + g_pe).encode("utf-8"))
        g_g_rtok = _est_tokens_str(g_ag + g_pe)
        g_rb, g_rtok = g_g_rb + proj_ag_rb, g_g_rtok + proj_ag_rtok
        seen_gem_skills: set[str] = set()
        g_sb, g_stok, g_ok_n, g_ext_n = _scan_gemini_skills_all(gem_dir, seen_real=seen_gem_skills)
        # 補掃 T3 Antigravity 實例獨立目錄下未連結到 ~/.gemini 的外部 config/skills（取最大實例代表最差開局）
        max_inst_ext_b, max_inst_ext_tok, max_inst_ext_n = 0, 0, 0
        prov_root = t3_root / "providers" / "antigravity"
        if prov_root.is_dir():
            gem_skills_res = None
            try:
                if (gem_dir / "config" / "skills").exists():
                    gem_skills_res = os.path.normcase(str((gem_dir / "config" / "skills").resolve()))
            except OSError:
                gem_skills_res = None
            for sub in sorted(prov_root.iterdir(), key=lambda p: p.name.lower()):
                cand_sk = sub / "config" / "skills"
                if not cand_sk.is_dir():
                    continue
                try:
                    if gem_skills_res and os.path.normcase(str(cand_sk.resolve())) == gem_skills_res:
                        continue
                except OSError:
                    pass
                ib, itok, _iok, iext = _scan_skill_dir_frontmatter(
                    cand_sk, dialect="antigravity", exclude_real=seen_gem_skills
                )
                if itok > max_inst_ext_tok:
                    max_inst_ext_b, max_inst_ext_tok, max_inst_ext_n = ib, itok, iext
        gem_mcps = _scan_gemini_enabled_mcps(gem_dir)
        all_ag_mcps = sorted(set(enabled_t3_mcp_names) | set(gem_mcps))
        ag_heavy_mcps = list(enabled_heavy_mcps)
        seen_heavy = {n for n, _ in ag_heavy_mcps}
        for gm in gem_mcps:
            if gm in HEAVY_EAGER_MCPS and gm not in seen_heavy:
                ag_heavy_mcps.append((gm, HEAVY_EAGER_MCPS[gm]))
                seen_heavy.add(gm)
        heavy_tok = sum(t for _, t in ag_heavy_mcps)
        ag_total = g_rtok + g_stok + max_inst_ext_tok + heavy_tok
        heavy_note = (
            f"；警告：啟用重型 Eager MCP（{'、'.join(f'{n} ~{t:,} tok' for n, t in ag_heavy_mcps)}），建議於 T3 停用改按需載入"
            if ag_heavy_mcps else f"；啟用 MCP {len(all_ag_mcps)} 個（T3 {len(enabled_t3_mcp_names)}、Gemini {len(gem_mcps)}）"
        )
        ag_detail = (
            f"估算 ~{ag_total:,} tok（規則 {g_rb:,} B / ~{g_rtok:,} tok［全域 {g_g_rtok:,}＋專案 {proj_ag_rtok:,}］；"
            f"開場 Skills {g_ok_n + g_ext_n + max_inst_ext_n} 個［內建 {g_ok_n}、外部 {g_ext_n + max_inst_ext_n}］"
            f"{g_sb + max_inst_ext_b:,} B / ~{g_stok + max_inst_ext_tok:,} tok{heavy_note}）"
        )
        out.append(row("開局預算審計", "Antigravity", "真實開局常駐總量", WARN if ag_heavy_mcps else OK, ag_detail))

    # 3.5 T3 預設／備援／專案覆寫模型選擇健康檢查（指向停用實例或漏思考程度一律 FAIL）
    if t3_doc:
        out.extend(check_t3_model_selections(t3_doc))

    # 4. 殭屍／孤兒帳號殘留與廢棄 .claude/worktrees 磁碟膨脹檢查
    bloat_notes: list[str] = []
    has_t3_cfg = t3_settings.is_file()
    live_insts = homes.t3_instances(env.home, environ) if has_t3_cfg else None
    valid_t3_ids = (set(live_insts or {}) | {"antigravity", "claudeAgent", "codex"}) if has_t3_cfg else set()
    if t3_doc and has_t3_cfg:
        prefs = t3_doc.get("providerModelPreferences") if isinstance(t3_doc.get("providerModelPreferences"), dict) else {}
        orphan_prefs = sorted(k for k in prefs if k not in valid_t3_ids)
        if orphan_prefs:
            bloat_notes.append(f"T3 settings.json providerModelPreferences 含目前名冊未列的偏好鍵：{'、'.join(orphan_prefs[:4])}")
        favs = t3_doc.get("favorites") if isinstance(t3_doc.get("favorites"), list) else []
        orphan_favs = sorted({
            str(f.get("providerInstanceId") or f.get("provider") or "")
            for f in favs if isinstance(f, dict)
            and (f.get("providerInstanceId") or f.get("provider"))
            and str(f.get("providerInstanceId") or f.get("provider")) not in valid_t3_ids
        })
        if orphan_favs:
            bloat_notes.append(f"T3 settings.json favorites 含目前名冊未列的偏好鍵：{'、'.join(orphan_favs[:4])}")
        pool_f = env.state / "dispatch" / "pool-state.json"
        if pool_f.is_file():
            try:
                pdoc = json.loads(pool_f.read_text("utf-8-sig", errors="replace"))
                paccts = pdoc.get("accounts") if isinstance(pdoc, dict) and isinstance(pdoc.get("accounts"), dict) else {}
                orphan_pool = sorted(k for k in paccts if k not in valid_t3_ids)
                if orphan_pool:
                    bloat_notes.append(f"pool-state.json 殘留已不在 T3 之實例：{'、'.join(orphan_pool[:4])}")
            except (OSError, ValueError):
                pass
    import yaml as _yaml_mod
    _acc_mod = extension_probes.try_import("accounts")
    _disp_mod = extension_probes.try_import("dispatch")
    if _acc_mod is not None and _disp_mod is not None:
        try:
            pname, _ = profiles.resolve(real_repo / "data", env.state)
            pfolder = profiles.folder(real_repo / "data", env.state, pname)
            mine_d = _disp_mod.personal(pfolder) if pfolder else None
            if mine_d:
                reg_rows = _acc_mod.registry(live_insts, mine_d, _acc_mod.load_terms(real_repo / "data"))
                bad_insts = [
                    r["id"] for r in reg_rows
                    if r["registered"] and (
                        (r["in_t3"] is False and r["id"] != "claudeAgent")
                        or any("訂閱已到期" in p for p in r["problems"])
                        or "訂閱已到期" in str((r.get("auto") or (None, ""))[1])
                    )
                ]
                if bad_insts:
                    bloat_notes.append(f"profile({pname})/dispatch.md 含已過期或不在 T3 之殭屍實例：{'、'.join(bad_insts[:4])}")
                probe_hint, cache_errs = _acc_mod.unverified_probe_hint(
                    env.state, real_repo / "data", home=env.home, mine=mine_d, environ=environ, t3=live_insts,
                )
                bloat_notes.extend(cache_errs[:3])
                if probe_hint:
                    out.append(row("開局預算審計", "", "環境模型發現與探測提示", OK, probe_hint))
        except (OSError, ValueError, KeyError, AttributeError, TypeError, _yaml_mod.YAMLError, SystemExit):
            pass

    claude_wt_dir = real_repo / ".claude" / "worktrees"
    if claude_wt_dir.is_dir():
        wt_subs = [p for p in sorted(claude_wt_dir.iterdir()) if p.is_dir()]
        if wt_subs:
            bloat_notes.append(f"{claude_wt_dir} 有 {len(wt_subs)} 個工作目錄：{'、'.join(p.name for p in wt_subs[:4])}；請對照 git worktree list 及執行中工作核對用途")

    if bloat_notes:
        out.append(row("開局預算審計", "", "帳號設定與工作目錄對帳", WARN, "；".join(bloat_notes)))
    else:
        out.append(row("開局預算審計", "", "帳號設定與工作目錄對帳", OK, "無過期孤兒帳號殘留，亦無廢棄 .claude/worktrees 堆積"))
    return out


def preflight(run=subprocess.run) -> list[dict]:
    script = Path(__file__).with_name("preflight.ps1")
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        return [row("安裝前", "", "preflight.ps1", UNKNOWN, "找不到 PowerShell")]
    try:
        r = run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Json"], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=180, stdin=subprocess.DEVNULL)
        text = r.stdout or ""
        items = json.loads(text[text.index("["):])
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        return [row("安裝前", "", "preflight.ps1", UNKNOWN, str(e)[:200])]
    return [row("安裝前", "", i["name"], OK if i["ok"] else FAIL) for i in items]


T3_EXTENSION_PROBES = extension_probes.ProbeRegistry()
T3_EXTENSION_PROBES.register("t3_health", lambda c: check_t3_health(c["env"].home, c["agents"], c["environ"]), group="t3")
T3_EXTENSION_PROBES.register(
    "t3_codex_shadow_isolation",
    lambda c: check_t3_codex_shadow_isolation(c["env"].home, c["agents"], c["environ"]),
    group="t3",
)
T3_EXTENSION_PROBES.register(
    "codex_app_paths",
    lambda c: check_codex_app_paths(c["codex_dirs"], c["environ"]) if "codex" in c["agents"] else [],
    group="t3",
)
T3_EXTENSION_PROBES.register(
    "t3_settlement_guard",
    lambda c: check_t3_settlement_guard(c["env"].home, environ=c["environ"]),
    group="t3",
)
T3_EXTENSION_PROBES.register("t3_privacy", lambda c: check_t3_privacy(c["env"].home), group="t3")

EXTENSION_PROBES = extension_probes.ProbeRegistry()
EXTENSION_PROBES.register("papercuts", lambda c: check_papercuts(c["env"].state), group="personal")
EXTENSION_PROBES.register(
    "warroom",
    lambda c: check_warroom(c["env"].state, env=c["env"], claude_dirs=c["claude_dirs"], environ=c["environ"]),
    group="personal",
)
EXTENSION_PROBES.register("anti_rot_health", lambda c: check_anti_rot_health(c["env"], c["agents"]), group="personal")


def collect(env: sync.Env, lists: bool = True, pre: bool = False, run=subprocess.run, environ: dict | None = None) -> list[dict]:
    import statedir
    environ = (None if env.home == homes.HOME else {}) if environ is None else environ
    state_rows = [row("狀態", "", item, OK if ok else FAIL, detail) for ok, item, detail in statedir.report(env.state, environ)]
    cfg = sync.load_config(env.state)
    agents = sync.active_agents(env)
    has_any_block = any(
        p.is_file() and profiles.BLOCK.search(profiles.text(p))
        for p in (env.home / ".claude" / "CLAUDE.md", env.home / ".codex" / "AGENTS.md", env.home / ".gemini" / "GEMINI.md")
    )
    if not cfg.get("agents") and not has_any_block:
        legacy = any(r["status"] == FAIL for r in state_rows)
        return [row("記錄", "", "連線狀態", FAIL,
                    "舊位置的狀態還沒合併過來：跑 uv run engine/scripts/sync.py sync" if legacy
                    else "這台還沒接上 OmniKit：跑 install.ps1 或 uv run engine/scripts/sync.py connect")] + state_rows

    found = homes.discover(env.home, environ)
    claude_dirs = [env.home / ".claude", *[f.path for f in found if f.agent == "claude-code" and f.writable]]
    codex_dirs = [env.home / ".codex", *[f.path for f in found if f.agent == "codex" and f.writable]]

    rows = []
    rows += check_current_clone(env)
    rows += check_rules(env, agents, claude_dirs, codex_dirs)
    rows += check_project_bridges(env)
    rows += check_skills(env, agents, claude_dirs, codex_dirs)
    rows += check_permissions_and_hooks(env, agents, claude_dirs, codex_dirs)
    probe_ctx = {
        "env": env,
        "agents": agents,
        "claude_dirs": claude_dirs,
        "codex_dirs": codex_dirs,
        "environ": environ,
    }
    rows += T3_EXTENSION_PROBES.run_all(
        probe_ctx,
        environ=environ,
        error_row=lambda name, exc: row("擴充探針", "", name, UNKNOWN, f"探針異常（{type(exc).__name__}）：{str(exc)[:160]}"),
    )
    rows += check_ephemeral_marketplaces(env.home, agents, claude_dirs, codex_dirs, environ)
    rows += check_hook_e2e_and_python(env, sync.ROOT)
    real_repo = sync.resolve_real_repo(env.repo, env.state)
    rows += check_repo_invariants(real_repo)
    rows += check_repo_git_security(
        real_repo,
        run=run,
        check_remote=(env.home == homes.HOME),
        is_dev=edition.is_dev(state=env.state, repo=real_repo),
    )
    rows += check_startup_token_audit(env, agents, claude_dirs, codex_dirs, environ)
    rows += check_tripwire_stats(env.state)
    rows += check_hook_errors(env.state)
    rows += check_mem_health(env, agents, claude_dirs, codex_dirs)
    rows += check_mem_roundtrip(env, environ)
    rows += EXTENSION_PROBES.run_all(
        probe_ctx,
        environ=environ,
        error_row=lambda name, exc: row("擴充探針", "", name, UNKNOWN, f"探針異常（{type(exc).__name__}）：{str(exc)[:160]}"),
    )
    rows += state_rows
    if pre:
        rows += preflight(run)
    return rows


def report(rows: list[dict]) -> list[str]:
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (OK, WARN, FAIL, UNKNOWN)}
    lines = [(f"# OmniKit doctor：通過 {counts[OK]}、警告 {counts[WARN]}、失敗 {counts[FAIL]}、未知 {counts[UNKNOWN]}"
              "（警告與未知都不算通過）"), ""]
    for r in rows:
        who = f"{r['agent']}／" if r["agent"] else ""
        lines.append(f"{MARK[r['status']]} {r['area']}：{who}{r['item']}" + (f"（{r['detail']}）" if r["detail"] else ""))
    return lines


def selftest() -> int:
    checks = []

    def check(name: str, ok: bool) -> None:
        checks.append((name, bool(ok)))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        home, repo, state = base / "home", base / "repo", base / "state"
        for d in (home / ".claude", home / ".codex", home / ".gemini" / "config" / "skills"):
            d.mkdir(parents=True)
        (repo / "data" / "rules").mkdir(parents=True)
        (repo / "data" / "rules" / "baseline.md").write_text("# 底線\n不碰金鑰\n", encoding="utf-8")
        (repo / "data" / "profiles" / "default").mkdir(parents=True)
        (repo / "data" / "profiles" / "default" / "AGENTS.md").write_text("# default\n保守\n", encoding="utf-8")
        (repo / "data" / "harness").mkdir(parents=True)
        (repo / "data" / "harness" / "claude-allow.txt").write_text("mcp__devtools\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-allow-retired.txt").write_text("mcp__retired\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny.txt").write_text("Read(.env)\nBash(git commit --no-verify*)\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny-retired.txt").write_text("Read(.legacy_secret)\n", encoding="utf-8")
        for sname in ("omnikit-alpha", "ok-alpha"):
            sd = repo / "engine" / "skills" / sname
            sd.mkdir(parents=True)
            (sd / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: {sname} desc\n---\n", encoding="utf-8")
        (repo / "data" / "mcp").mkdir(parents=True)
        (repo / "data" / "mcp" / "servers.yaml").write_text(
            "servers:\n  devtools:\n    command: cmd\n    args: [/c, echo, x]\n    targets: [claude, codex, antigravity]\n",
            encoding="utf-8",
        )
        t3_s = home / ".t3" / "userdata" / "settings.json"
        t3_s.parent.mkdir(parents=True)
        t3_s.write_text(json.dumps({"providerInstances": {"antigravity": {"driver": "antigravity"}}}), encoding="utf-8")
        inst_d = homes.t3_antigravity_dir(home, "antigravity")
        (inst_d / "config").mkdir(parents=True)
        sync.make_dir_link(home / ".gemini" / "config" / "skills", inst_d / "config" / "skills")

        edition.set_edition(state, "dev")
        edition.record(state, "devtools", True)
        plugin_enabled = [True]

        def fake_runner(cmd, env_map):
            if cmd[0] == "claude":
                if cmd[1:4] == ["plugin", "list", "--json"]:
                    pjson = state / "claude-marketplace" / "plugins" / "omnikit" / ".claude-plugin" / "plugin.json"
                    if not pjson.is_file():
                        return 0, "[]", ""
                    ver = json.loads(pjson.read_text("utf-8"))["version"]
                    return 0, json.dumps([
                        {"id": "other@builtin", "enabled": True, "version": "1.0.0"},
                        {"id": sync.PLUGIN_ID, "enabled": plugin_enabled[0], "version": ver,
                         "readFromFolder": str(state / "claude-marketplace" / "plugins" / "omnikit")},
                    ]), ""
                return 0, '{"outcome":"ok"}', ""
            if cmd[0] == "codex":
                ch = env_map.get("CODEX_HOME") or str(home / ".codex")
                if cmd[1:3] == ["mcp", "list"]:
                    return 0, json.dumps([{"name": "devtools", "enabled": True, "transport": {"command": "cmd", "args": ["/c", "echo", "x"]}}]), ""
                if cmd[1:3] == ["mcp", "add"]:
                    toml_p = Path(ch) / "config.toml"
                    prev = toml_p.read_text("utf-8") if toml_p.is_file() else ""
                    if "[mcp_servers.devtools]" not in prev:
                        toml_p.write_text(prev + '\n[mcp_servers.devtools]\ncommand = "cmd"\nargs = ["/c", "echo", "x"]\n', encoding="utf-8")
            return 0, '{"outcome":"ok"}', ""

        env = sync.Env(home=home, repo=repo, state=state, which=lambda n: sys.executable if n == "uv" else (n if n in ("claude", "codex", "agy") else None),
                       runner=fake_runner, environ={})
        os.environ["UV"] = sys.executable
        sync.run_sync(env, profile="default", agents_override=["claude-code", "codex", "antigravity"], take_over=True)
        # 補齊 fake runner 的 codex config.toml MCP 表格（因 fake list 一開始就回傳已存在）
        ctoml = home / ".codex" / "config.toml"
        ctoml.write_text(ctoml.read_text("utf-8") + '\n[mcp_servers.devtools]\ncommand = "cmd"\nargs = ["/c", "echo", "x"]\n', encoding="utf-8")

        # 測試沙盒沒有 Codex 互動介面，依假設定中的實際事件與索引建立信任樣本。
        sample = ctoml.read_text("utf-8")
        for event, groups in tomllib.loads(sample)["hooks"].items():
            if event == "state":
                continue
            label = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
            for gi, group in enumerate(groups):
                for hi, handler in enumerate(group["hooks"]):
                    key = json.dumps(f"{ctoml}:{label}:{gi}:{hi}")
                    digest = _codex_hook_hash(label, group, handler)
                    sample += f'\n[hooks.state.{key}]\ntrusted_hash = "{digest}"\n'
        ctoml.write_text(sample, encoding="utf-8")

        rows = collect(env, lists=False, environ={})
        check("無帳本同步完成後 doctor 全部項目通過（含三方言 hook 端到端自測、實際執行檔與 T3 健康檢查）",
              all(r["status"] == OK for r in rows))

        # B2 驗證：即使內建其他 plugin 為 enabled，只要 omnikit@omnikit-local 被停用，doctor 立即抓出 FAIL
        plugin_enabled[0] = False
        rows_disabled = collect(env, lists=False, environ={})
        check("B2 防護：薄 plugin 被停用時（即使其他內建 plugin enabled），doctor 精準判為 FAIL",
              any(r["item"] == sync.PLUGIN_ID and r["status"] == FAIL for r in rows_disabled))
        plugin_enabled[0] = True

        # T3 實例的規則副本（KIT-B-04、KIT-X-02：驗狀態，不只驗訊息文字）。T3 每次啟動實例時，只有副本等於
        # 它上次記在 .t3-rule-copies.json 的內容才會刷新；不等於就當作實例自己改過，之後永遠不再更新
        def t3_row(rows):
            return next(r for r in rows if r["area"] == "T3 健康" and r["item"] == "規則與 skills.json 副本")

        gem_agents = (home / ".gemini" / "AGENTS.md").read_text(encoding="utf-8")
        (inst_d / "AGENTS.md").write_bytes("舊版規則\n".encode())
        (inst_d / ".t3-rule-copies.json").write_text(json.dumps({"AGENTS.md": "舊版規則\n"}), encoding="utf-8")
        r_pending = t3_row(collect(env, lists=False, environ={}))
        check("T3 副本是舊版但 T3 認得（等於記錄）：判 WARN（下次啟動會刷新），不是通過",
              r_pending["status"] == WARN and "AGENTS.md" in r_pending["detail"])
        check("摘要行把警告數出來", any(line.startswith("# OmniKit doctor：") and "警告 1" in line
                                       for line in report([r_pending])))
        sync.refresh_t3_rule_copies(home)
        check("sync 照 T3 的規則刷新認得的舊副本並更新記錄，doctor 回到通過",
              (inst_d / "AGENTS.md").read_text(encoding="utf-8") == gem_agents
              and json.loads((inst_d / ".t3-rule-copies.json").read_text(encoding="utf-8"))["AGENTS.md"] == gem_agents
              and t3_row(collect(env, lists=False, environ={}))["status"] == OK)
        (inst_d / "AGENTS.md").write_text("手改過\n", encoding="utf-8")
        rows_stuck = collect(env, lists=False, environ={})
        check("T3 副本被改過（不等於記錄）：判 FAIL，T3 不會再自動更新",
              t3_row(rows_stuck)["status"] == FAIL and "T3 同步已卡住" in t3_row(rows_stuck)["detail"])
        sync.refresh_t3_rule_copies(home)
        check("sync 不覆蓋被改過的副本（由使用者決定）", (inst_d / "AGENTS.md").read_text(encoding="utf-8") == "手改過\n")
        (inst_d / "AGENTS.md").unlink()
        (inst_d / ".t3-rule-copies.json").unlink()

        # 模擬刪除 Codex skill junction 與塞回墓碑權限 -> doctor 抓出 FAIL
        sync.remove_dir_link(home / ".codex" / "skills" / "omnikit-alpha")
        s_doc = claude_allow.load(home / ".claude" / "settings.json")
        s_doc["permissions"]["allow"].append("mcp__retired")
        claude_allow.save(home / ".claude" / "settings.json", s_doc)
        rows_bad = collect(env, lists=False, environ={})
        st_bad = {(r["area"], r["agent"]): r["status"] for r in rows_bad if r["status"] == FAIL}
        check("skill junction 遺失與墓碑權限殘留皆被 doctor 判為 FAIL",
              ("skills", "Codex") in st_bad and ("權限", "Claude Code") in st_bad)

        # P1-5：精準驗證 permissions.deny 缺條 FAIL、opt-out WARN、sync 恢復 OK、缺檔 FAIL
        def deny_row(rows_list):
            return next(r for r in rows_list if r["agent"] == "Claude Code" and r["item"] == "permissions.deny")

        s_doc = claude_allow.load(home / ".claude" / "settings.json")
        s_doc["permissions"]["deny"] = [r for r in s_doc["permissions"]["deny"] if r != "Read(.env)"]
        claude_allow.save(home / ".claude" / "settings.json", s_doc)
        check("permissions.deny 缺少規則時精準判為 FAIL", deny_row(collect(env, lists=False, environ={}))["status"] == FAIL)
        (state / "claude-deny-optout.txt").write_text("Read(.env)\n", encoding="utf-8")
        check("permissions.deny 使用者明確退出（opt-out）判 WARN 不判 FAIL",
              deny_row(collect(env, lists=False, environ={}))["status"] == WARN)
        (state / "claude-deny-optout.txt").unlink()
        sync.run_sync(env, profile="default", agents_override=["claude-code"], take_over=True)
        check("重新 sync 後 permissions.deny 恢復 OK", deny_row(collect(env, lists=False, environ={}))["status"] == OK)
        deny_backup = (repo / "data" / "harness" / "claude-deny.txt").read_text(encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny.txt").unlink()
        check("claude-deny.txt 缺檔時 doctor 判為 FAIL 不靜默綠燈",
              deny_row(collect(env, lists=False, environ={}))["status"] == FAIL)
        (repo / "data" / "harness" / "claude-deny.txt").write_text(deny_backup, encoding="utf-8")

        # 未接上的全新環境 -> 提示 install.ps1；若有舊狀態未合併 -> 提示 sync.py sync
        empty = sync.Env(home=base / "nohome", repo=repo, state=base / "nostate", environ={})
        check("未接上環境直接提示 install.ps1", collect(empty, lists=False, environ={})[0]["status"] == FAIL)
        local = base / "AppData" / "Local"
        (local / "Packages" / "Claude_x" / "LocalCache" / "Local" / "omnikit").mkdir(parents=True)
        (local / "Packages" / "Claude_x" / "LocalCache" / "Local" / "omnikit" / "install-record.json").write_text("{}", encoding="utf-8")
        first = collect(empty, lists=False, environ={"LOCALAPPDATA": str(local)})
        check("舊位置有未合併狀態時判 FAIL 並提示合併", first[0]["status"] == FAIL and "sync.py sync" in first[0]["detail"])

        # 預算棘輪測試：寫入過低的 budget.yaml 時 doctor 必須判 FAIL
        (repo / "data" / "rules" / "budget.yaml").write_text(
            "schema_version: 1\nupdated_at: '2026-11-26'\nlimits:\n"
            "  antigravity_shared_max_bytes: 10\n  antigravity_personal_max_bytes: 1000\n"
            "  codex_combined_max_bytes: 1000\n  auto_skill_desc_max_bytes: 1000\n",
            encoding="utf-8",
        )
        rows_over = collect(env, lists=False, environ={})
        check("常駐預算棘輪超標時 doctor 精準判為 FAIL",
              any(r["item"] == "常駐預算棘輪" and r["status"] == FAIL for r in rows_over))

        # T3 隱私（選配）：沒有 T3 資料夾不顯示；有的話列出 usageAccess 與一行套用指令，不改檔
        check("沒有 T3 資料夾時不顯示 T3 隱私列", check_t3_privacy(base / "home-without-t3") == [])
        t3s = home / ".t3" / "userdata" / "settings.json"
        t3s.parent.mkdir(parents=True, exist_ok=True)
        t3_text = '{\n  "providerInstances": {\n    "claudeAgent": {\n      "driver": "claudeAgent",\n      "usageAccess": "allowed"\n    }\n  }\n}\n'
        t3s.write_text(t3_text, encoding="utf-8")
        priv = [r for r in check_t3_privacy(home) if r["area"] == "T3 隱私"]
        check("有 T3 資料夾時列出 usageAccess 現況與套用指令（選配未套用不算警告）、且不改 settings.json",
              any("usageAccess" in r["item"] and r["status"] == OK and r["applied"] is False
                  and "t3_privacy.py apply --yes" in r["detail"] for r in priv)
              and t3s.read_text(encoding="utf-8") == t3_text)

        # T3 Codex shadow home 隔離與實體重疊檢查（含主實例明確設 shadowHomePath、overlay 未設 homePath 衝突判 FAIL、direct 不誤報 shadow error）
        (home / ".codex" / ".tmp").mkdir(parents=True, exist_ok=True)
        (home / ".codex-conflict" / ".tmp").mkdir(parents=True)
        (home / ".codex-conflict" / "tmp").mkdir(parents=True)
        conflict_shadow = home / ".t3" / "userdata" / "providers" / "codex" / "codex_conflict" / "shadow"
        (conflict_shadow / ".tmp").mkdir(parents=True)
        (conflict_shadow / "tmp").mkdir(parents=True)
        shared_conflict_shadow = home / ".t3" / "userdata" / "providers" / "codex" / "codex_shared_hit" / "shadow"
        (shared_conflict_shadow / ".tmp").mkdir(parents=True)
        main_custom_shadow = home / ".codex-main-shadow"
        (main_custom_shadow / "plugins").mkdir(parents=True)
        (home / ".codex-anne" / "tmp").mkdir(parents=True)
        anne_shadow = home / ".t3" / "userdata" / "providers" / "codex" / "codex_isolated" / "shadow"
        (anne_shadow / "tmp").mkdir(parents=True)
        t3s.write_text(json.dumps({"providerInstances": {
            "codex": {"driver": "codex", "enabled": True, "config": {"shadowHomePath": "~/.codex-main-shadow"}},
            "codex_shared": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}},
            "codex_shared_hit": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}},
            "codex_isolated": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-anne"}},
            "codex_direct": {"driver": "codex", "enabled": True, "config": {"homePath": "~/.codex-direct"}},
            "codex_direct_shared": {"driver": "codex", "enabled": True, "config": {}},
            "codex_conflict": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-conflict"}},
            "codex_dup": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-anne"}},
            "codex_rel": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": ".codex-rel"}},
            "codex_off": {"driver": "codex", "enabled": False, "config": {"setupMode": "managed"}},
        }}), encoding="utf-8")
        # Codex App 自動更新後設定裡的舊安裝路徑（codex_app_paths.py）：沒提到不列、資料夾在判 OK、被移除判 FAIL 附修復指令
        wa = base / "pf" / "WindowsApps"
        old_pkg = "OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0"
        cx = base / "cxapp" / ".codex"
        cx.mkdir(parents=True)
        (cx / "config.toml").write_text("[mcp_servers.t3]\nurl = \"http://127.0.0.1:3773/mcp\"\n", encoding="utf-8")
        cx_env = {"ProgramW6432": str(base / "pf")}
        none_rows = check_codex_app_paths([cx], cx_env)
        (cx / "config.toml").write_text(f"[mcp_servers.node_repl]\ncommand = '{wa / old_pkg / 'node_repl.exe'}'\n", encoding="utf-8")
        stale_rows = check_codex_app_paths([cx], cx_env)
        (wa / old_pkg).mkdir(parents=True)
        fresh_rows = check_codex_app_paths([cx], cx_env)
        check("Codex App 安裝路徑：沒提到不列、被移除判 FAIL 附 fix 指令、資料夾在判 OK",
              none_rows == []
              and [r["status"] for r in stale_rows] == [FAIL] and "codex_app_paths.py fix" in stale_rows[0]["detail"]
              and [r["status"] for r in fresh_rows] == [OK])
        (wa / old_pkg).rmdir()
        # PR #54 審查 #6：只裝 CLI、plugin 停用，只剩舊快取提到已移除的安裝路徑：不誤報
        (cx / "config.toml").write_text('[plugins."unified-computer-use@openai-bundled"]\nenabled = false\n', encoding="utf-8")
        cached = cx / "plugins" / "cache" / "openai-bundled" / "unified-computer-use" / "1.0.0" / ".mcp.json"
        cached.parent.mkdir(parents=True)
        cached.write_text(json.dumps({"mcpServers": {"cua_repl": {"command": str(wa / old_pkg / "node_repl.exe")}}}),
                          encoding="utf-8")
        disabled_rows = check_codex_app_paths([cx], cx_env)
        # 審查 #7：設定檔暫時被鎖（PermissionError）：略過該檔，doctor 不中止
        (cx / "config.toml").write_text('[plugins."unified-computer-use@openai-bundled"]\nenabled = true\n', encoding="utf-8")
        real_rb = Path.read_bytes

        def locked(self):
            if self.name == ".mcp.json":
                raise PermissionError(13, "locked")
            return real_rb(self)
        Path.read_bytes = locked
        try:
            locked_rows = check_codex_app_paths([cx], cx_env)
        finally:
            Path.read_bytes = real_rb
        enabled_rows = check_codex_app_paths([cx], cx_env)
        check("Codex App 安裝路徑：停用 plugin 的舊快取不誤報、檔案被鎖不中止、啟用後照常判 FAIL",
              disabled_rows == [] and locked_rows == [] and [r["status"] for r in enabled_rows] == [FAIL])

        iso_rows = {r["agent"]: r for r in check_t3_codex_shadow_isolation(home, ["codex"])}
        check("T3 Codex 隔離與衝突檢查：主實例 shadowHomePath 與無 homePath overlay 衝突判 FAIL、direct 不誤報 shadow 錯誤、無衝突判 OK",
              set(iso_rows) == {
                  "T3（codex）", "T3（codex_shared）", "T3（codex_shared_hit）", "T3（codex_isolated）",
                  "T3（codex_direct）", "T3（codex_direct_shared）", "T3（codex_conflict）", "T3（codex_dup）", "T3（codex_rel）",
              }
              and iso_rows["T3（codex）"]["status"] == FAIL
              and "plugins" in iso_rows["T3（codex）"]["detail"]
              and iso_rows["T3（codex_shared）"]["status"] == WARN
              and iso_rows["T3（codex_shared_hit）"]["status"] == FAIL
              and ".tmp" in iso_rows["T3（codex_shared_hit）"]["detail"]
              and iso_rows["T3（codex_isolated）"]["status"] == OK
              and iso_rows["T3（codex_direct）"]["status"] == OK
              and "直接模式" in iso_rows["T3（codex_direct）"]["detail"]
              and iso_rows["T3（codex_direct_shared）"]["status"] == WARN
              and "CodexShadowHomeEntryConflictError" not in iso_rows["T3（codex_direct_shared）"]["detail"]
              and iso_rows["T3（codex_conflict）"]["status"] == FAIL
              and "shadowHomePath" in iso_rows["T3（codex_conflict）"]["detail"]
              and "codex login" in iso_rows["T3（codex_conflict）"]["detail"]
              and iso_rows["T3（codex_dup）"]["status"] == WARN
              and iso_rows["T3（codex_rel）"]["status"] == WARN)

        # marketplace 暫時路徑巡檢：抓出 .t3/worktrees、.codex/worktrees、TEMP 與 TEMP 下偽裝 bundled-marketplaces，
        # 放行正常固定 repo 與真正 codex_dir/.tmp/bundled-marketplaces
        km_dir = home / ".claude" / "plugins"
        km_dir.mkdir(parents=True, exist_ok=True)
        real_bundled = home / ".codex" / ".tmp" / "bundled-marketplaces" / "openai-bundled"
        fake_bundled_in_temp = base / "fake-place" / ".tmp" / "bundled-marketplaces" / "spoof"
        (km_dir / "known_marketplaces.json").write_text(json.dumps({
            "omnikit-b40609": {
                "source": {"source": "directory", "path": r"C:\Users\user\.t3\worktrees\OmniKit\t3-abc"},
                "installLocation": r"C:\Users\user\.t3\worktrees\OmniKit\t3-abc",
            },
        }), encoding="utf-8")
        (home / ".codex" / "config.toml").write_text(
            '[marketplaces.openai-bundled]\nsource_type = "local"\n'
            f'source = {json.dumps(str(real_bundled))}\n\n'
            '[marketplaces.spoof-bundled]\nsource_type = "local"\n'
            f'source = {json.dumps(str(fake_bundled_in_temp))}\n\n'
            '[marketplaces.codex-wt]\nsource_type = "local"\n'
            'source = "C:\\\\Users\\\\user\\\\.codex\\\\worktrees\\\\wt-1"\n',
            encoding="utf-8",
        )
        ep_bad = check_ephemeral_marketplaces(home, ["claude-code", "codex"], [home / ".claude"], [home / ".codex"])
        (km_dir / "known_marketplaces.json").write_text(json.dumps({
            "omnikit-b40609": {
                "source": {"source": "directory", "path": r"C:\Users\user\Desktop\OmniKit"},
                "installLocation": r"C:\Users\user\Desktop\OmniKit",
            },
        }), encoding="utf-8")
        (home / ".codex" / "config.toml").write_text(
            '[marketplaces.openai-bundled]\nsource_type = "local"\n'
            f'source = {json.dumps(str(real_bundled))}\n\n'
            '[marketplaces.omnikit-b40609]\nsource_type = "local"\n'
            "source = 'C:\\Users\\user\\Desktop\\OmniKit'\n",
            encoding="utf-8",
        )
        ep_ok = check_ephemeral_marketplaces(home, ["claude-code", "codex"], [home / ".claude"], [home / ".codex"])
        check("marketplace 暫時路徑檢查：worktree／TEMP 與偽裝 bundled 判 WARN，固定路徑與真實 codex_dir/.tmp/bundled-marketplaces 判 OK",
              len(ep_bad) == 1 and ep_bad[0]["status"] == WARN
              and "omnikit-b40609" in ep_bad[0]["detail"]
              and "spoof-bundled" in ep_bad[0]["detail"]
              and "codex-wt" in ep_bad[0]["detail"]
              and "openai-bundled" not in ep_bad[0]["detail"]
              and len(ep_ok) == 1 and ep_ok[0]["status"] == OK)

        # 戰情台（M1）：空 Claude 目錄即使有來源檔仍判 WARN、畸形 hooks.json 不拋錯、實際啟用後判 OK；
        # 沒快照 OK、v2 新快照 OK、掉 pin／舊 schema／非物件 JSON 判 WARN
        wstate = base / "warroom-state"
        w_cdir = base / "warroom-claude"
        w_cdir.mkdir(parents=True)
        w_none = check_warroom(wstate, claude_dirs=[w_cdir])
        sync.build_claude_marketplace(wstate, repo, {})
        w_src_only = check_warroom(wstate, claude_dirs=[w_cdir])
        plug_hooks = wstate / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json"
        orig_hooks_txt = plug_hooks.read_text(encoding="utf-8")
        plug_hooks.write_text('{"hooks": [1]}', encoding="utf-8")
        w_bad_hooks = check_warroom(wstate, claude_dirs=[w_cdir])
        plug_hooks.write_text(orig_hooks_txt, encoding="utf-8")
        (w_cdir / "settings.json").write_text(json.dumps({"enabledPlugins": {sync.PLUGIN_ID: True}}), encoding="utf-8")
        (wstate / "cockpit").mkdir(parents=True)
        w_now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        snap = {"schema_version": 2, "overview_generated_at": "2026-12-01T08:00:00+00:00", "attention_queue": [{}], "pin_drift": []}
        (wstate / "cockpit" / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        w_ok = check_warroom(wstate, now=w_now, claude_dirs=[w_cdir])
        (wstate / "cockpit" / "snapshot.json").write_text(json.dumps({**snap, "pin_drift": [{"thread_id": "m"}]}), encoding="utf-8")
        w_drift = check_warroom(wstate, now=w_now, claude_dirs=[w_cdir])
        (wstate / "cockpit" / "snapshot.json").write_text(json.dumps({**snap, "schema_version": 1}), encoding="utf-8")
        w_v1 = check_warroom(wstate, now=w_now, claude_dirs=[w_cdir])
        (wstate / "cockpit" / "snapshot.json").write_text("[]", encoding="utf-8")
        w_list = check_warroom(wstate, now=w_now, claude_dirs=[w_cdir])
        check("戰情台：warroom_hook 驗實際安裝（未裝／僅來源檔／畸形 hooks.json 皆 WARN，啟用後 OK）；快照各態正確",
              w_none[0]["status"] == WARN and w_none[1]["status"] == OK
              and w_src_only[0]["status"] == WARN and w_bad_hooks[0]["status"] == WARN
              and w_ok[0]["status"] == OK and w_ok[1]["status"] == OK
              and w_drift[1]["status"] == WARN and "掉 pin" in w_drift[1]["detail"]
              and w_v1[1]["status"] == WARN and w_list[1]["status"] == WARN and "結構錯誤" in w_list[1]["detail"])

        # Wave 1 B1：全機三家真實開局 Token 審計（重型 Eager MCP rea、孤兒帳號鍵與廢棄 .claude/worktrees 告警）
        t3s.write_text(json.dumps({
            "providerInstances": {"antigravity": {"driver": "antigravity"}},
            "providerModelPreferences": {"claudeAgent_gone_old": {"claude-opus-5-5": True}},
            "mcpServers": {"rea": {"enabled": True, "command": "node", "args": ["rea.mjs", "mcp"]}},
        }), encoding="utf-8")
        (repo / ".claude" / "worktrees" / "stale-wt-1").mkdir(parents=True)
        audit_rows = check_startup_token_audit(
            env, ["claude-code", "codex", "antigravity"], [home / ".claude"], [home / ".codex"], {}
        )
        ag_audit = next(r for r in audit_rows if r["agent"] == "Antigravity")
        bloat_audit = next(r for r in audit_rows if r["item"] == "帳號設定與工作目錄對帳")
        check("三家真實開局 Token 審計：抓出重型 Eager MCP（rea）、孤兒偏好鍵與廢棄 .claude/worktrees 並判 WARN",
              ag_audit["status"] == WARN and "rea" in ag_audit["detail"]
              and bloat_audit["status"] == WARN
              and "claudeAgent_gone_old" in bloat_audit["detail"]
              and "worktrees" in bloat_audit["detail"])

        # hook 靜默失效計數：沒有記錄檔 OK；harness_hooks／claim_check 真的吞掉例外後判 WARN 並列各 hook 次數與最近例外類型
        he_state = base / "hook-errors-state"
        he_none = check_hook_errors(he_state)
        he_env = {**os.environ, "OMNIKIT_STATE_DIR": str(he_state)}
        he_env.pop("OMNIKIT_STATE", None)
        he_env.pop("OMNIKIT_CLAIM_CHECK", None)
        he_env.pop("OMNIKIT_HARNESS", None)
        for script in ("harness_hooks.py", "claim_check.py"):
            subprocess.run([sys.executable, str(Path(__file__).resolve().parent / script)], input=b"{broken",
                           capture_output=True, env=he_env, timeout=60, check=False)
        he_rows = check_hook_errors(he_state)
        check("hook 靜默失效：無記錄 OK；harness_hooks 與 claim_check 吞掉例外後 doctor 判 WARN 並顯示各 hook 次數",
              he_none[0]["status"] == OK and he_rows[0]["status"] == WARN
              and "harness_hooks=1" in he_rows[0]["detail"] and "claim_check=1" in he_rows[0]["detail"]
              and "JSONDecodeError" in he_rows[0]["detail"])

        # F-03 / PC-HIST-026：core.hooksPath 未設 FAIL → 設 .githooks 後 OK；分支保護 404 WARN / 200 OK / 離線跳過 OK
        git_r = base / "git-sec-repo"
        (git_r / ".git").mkdir(parents=True)
        (git_r / ".githooks").mkdir(parents=True)
        (git_r / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
        hp_val = [""]
        bp_mode = ["404"]

        def fake_git_run(cmd, **_kw):
            class _R:
                def __init__(self, rc, out="", err=""):
                    self.returncode, self.stdout, self.stderr = rc, out, err
            if cmd[:1] == ["git"] and "core.hooksPath" in cmd:
                if "--get" in cmd:
                    return _R(0 if hp_val[0] else 1, hp_val[0] + ("\n" if hp_val[0] else ""))
                hp_val[0] = cmd[-1]
                return _R(0)
            if cmd[:1] == ["git"] and "get-url" in cmd:
                return _R(0, "https://github.com/example/OmniKit.git\n")
            if cmd[:1] == ["gh"]:
                if bp_mode[0] == "404":
                    return _R(1, '{"message":"Branch not protected","status":"404"}', "gh: Branch not protected (HTTP 404)")
                if bp_mode[0] == "200":
                    return _R(0, json.dumps({"enforce_admins": {"enabled": True}, "required_status_checks": {"contexts": ["名冊", "金鑰外洩"]}}))
                raise OSError("gh not found")
            return _R(0)

        sec_bad = check_repo_git_security(git_r, run=fake_git_run, check_remote=True, is_dev=True)
        sec_std = check_repo_git_security(git_r, run=fake_git_run, check_remote=False, is_dev=False)
        std_state = base / "std-edition-state"
        std_state.mkdir(parents=True, exist_ok=True)
        std_fix_ok, _ = fix_git_hooks_path(git_r, run=fake_git_run, state=std_state)
        hp_val[0] = "./.githooks"
        sec_dot = check_repo_git_security(git_r, run=fake_git_run, check_remote=False, is_dev=True)
        hp_val[0] = str((git_r / ".githooks").resolve())
        sec_abs = check_repo_git_security(git_r, run=fake_git_run, check_remote=False, is_dev=True)
        hp_val[0] = ""
        fix_ok, _ = fix_git_hooks_path(git_r, run=fake_git_run)
        bp_mode[0] = "200"
        sec_ok = check_repo_git_security(git_r, run=fake_git_run, check_remote=True, is_dev=True)
        bp_mode[0] = "offline"
        sec_off = check_repo_git_security(git_r, run=fake_git_run, check_remote=True, is_dev=True)
        check("F-03 本機 core.hooksPath 與遠端分支保護：標準安裝跳過不紅、等價路徑 OK、開發未設 FAIL、修復與保護 OK、離線跳過 OK",
              sec_std[0]["status"] == OK and not std_fix_ok
              and sec_dot[0]["status"] == OK and sec_abs[0]["status"] == OK
              and sec_bad[0]["status"] == FAIL and sec_bad[1]["status"] == WARN
              and fix_ok and sec_ok[0]["status"] == OK and sec_ok[1]["status"] == OK
              and sec_off[1]["status"] == OK and "跳過" in sec_off[1]["detail"])

    failed = [n for n, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'✓' if ok else '✗'} {name}")
    print(f"doctor 自我測試：{len(checks) - len(failed)}/{len(checks)} 通過")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniKit doctor：無帳本對帳與端到端健康檢查")
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--no-lists", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--prune-empty-skill-dirs", action="store_true",
                        help="清掉 engine/skills 底下沒有任何檔案的殘留空資料夾（只用 os.rmdir，不刪任何檔案）")
    parser.add_argument("--fix-git-hooks", action="store_true",
                        help="將本機 OmniKit repo 的 git config core.hooksPath 設為 .githooks")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.selftest:
        return selftest()
    env = sync.real_env()
    if args.fix_git_hooks:
        ok_f, msg_f = fix_git_hooks_path(sync.resolve_real_repo(env.repo, env.state), state=env.state)
        print(msg_f)
        return 0 if ok_f else 1
    if args.prune_empty_skill_dirs:
        roots: list[Path] = []
        for cand in (env.target_root() / "engine" / "skills", sync.resolve_real_repo(env.repo, env.state) / "engine" / "skills"):
            if cand.is_dir() and not _has_link_ancestor(cand) and not any(sync.same_path(cand, r) for r in roots):
                roots.append(cand)
        rc = 0
        for sroot in roots:
            done, failed = prune_empty_skill_dirs(sroot)
            print(f"{sroot}：清掉 {len(done)} 個殘留空資料夾" + (f"（{'、'.join(done)}）" if done else ""))
            if failed:
                rc = 1
                print(f"{sroot}：清不掉 {len(failed)} 個（裡面還有快取或被佔用，確認後手動處理）：{'、'.join(failed)}")
        return rc
    rows = collect(env, lists=not args.no_lists, pre=args.preflight)
    print(json.dumps(rows, ensure_ascii=False, indent=1) if args.json else "\n".join(report(rows)))
    return 1 if any(r["status"] == FAIL for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
