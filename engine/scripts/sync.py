# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 無帳本同步器（Fable 5.2 修訂版 Option 6，取代舊 agents.py 與 .omnikit.json 雜湊帳本）。

核心設計與 S1–S6 實測定案：
1. 無狀態對帳：期望狀態完全由 repo manifest（data/rules、engine/skills、data/mcp/servers.yaml、
   data/harness/claude-allow*.txt）計算，不維護檔案雜湊帳本（agents.json / .omnikit.json）。
2. 零遞迴刪除：程式嚴禁呼叫遞迴刪除函式；移除 Directory Junction 一律使用 os.rmdir，移除薄宣告檔逐一 unlink 後 rmdir。
3. ~/.omnikit/current 乾淨本地 clone（S4 防穿透保護）：預設將當前 repo HEAD 同步至 ~/.omnikit/current，
   所有連結與路徑指向該乾淨副本（--dev 改指開發 repo，--no-dev 切回乾淨副本）。
4. 規則：交由 profiles.py（Claude @import 附帶內金絲雀行並依 dev_link 選來源；Codex 受管區塊 <= 32 KiB；
   Antigravity 拆 ~/.gemini/AGENTS.md 共用與 GEMINI.md 個人，單檔 <= 24,000 bytes，絕不碰 T3 實例副本）。
5. Skills（擁有權依 omnikit-*、STANDALONE_OMNIKIT_SKILLS（ok、omnikit、ambitious）與 6 個退役 ok-* 別名清單）：
   - Claude Code（~/.claude 與明確列舉的 claude_homes）：Directory Junction，並無帳本鏡像 ~/.claude 使用者自裝 skill
   - Codex（~/.codex/skills 與明確列舉的 codex_homes/skills，S2 實測確認）：Directory Junction
   - Antigravity：於 ~/.gemini 與各已建立的 T3 Antigravity 實例 config/skills.json 參照無前導斜線正斜線絕對路徑
     （Windows 為 "C:/..."、POSIX 為 "/..."；G-02 實機驗證 agy 1.5.32 對前導斜線 "/C:/..." 不載入）
6. Hooks 與 MCP：
   - Claude Code：本地 marketplace 薄 plugin（omnikit@omnikit-local，版本號帶內容雜湊）非互動安裝至各設定目錄，
     並鏡像同步 ~/.claude 啟用中的第三方 plugin；逐目錄搭配 claude_allow.py 寫入現行＋墓碑權限與 statusLine。
   - Codex：codex mcp add / remove CLI＋安全編輯 default_tools_approval_mode（經 tomllib 驗證）＋ codex_hooks.py。
   - Antigravity：於 ~/.gemini 與每個 T3 實例放置 config/plugins/omnikit/ 三檔薄宣告（指令加 call 前綴），
     不碰 config/hooks.json 與頂層 mcp_config.json。

用法：
  uv run engine/scripts/sync.py connect [--profile <名稱>] [--agents claude-code,codex,antigravity] [--dev|--no-dev]
  uv run engine/scripts/sync.py sync [--skills] [--mcp] [--plugins] [--check] [--dev|--no-dev]
  uv run engine/scripts/sync.py approvals [--ask] [--grant <名稱>] [--revoke <名稱>]
  uv run engine/scripts/sync.py disconnect
  uv run engine/scripts/sync.py status
  uv run engine/scripts/sync.py --selftest
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_allow
import codex_hooks
import edition
import homes
import hook_python
import omnikit_version
import profiles
import statedir
from file_lock import atomic_write_bytes
from fsretry import retry

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ("claude-code", "codex", "antigravity")
SHORT = {"claude-code": "claude", "codex": "codex", "antigravity": "antigravity"}
PLUGIN_BASE_VERSION = omnikit_version.OMNIKIT_VERSION
MARKETPLACE_NAME = "omnikit-local"
PLUGIN_ID = f"omnikit@{MARKETPLACE_NAME}"
LEGACY_MARKER = ".omnikit.json"
AGY_PLUGIN_FILES = ("plugin.json", "hooks.json", "mcp_config.json")
USER_SKILL_SKIP = re.compile(r"^\.|\.bak(?:[-_.]|$)|\.orig$|~$", re.IGNORECASE)
CODEX_MCP_BEGIN = "# --- omnikit:mcp:begin ---"
CODEX_MCP_END = "# --- omnikit:mcp:end ---"
CODEX_MCP_BLOCK = re.compile(re.escape(CODEX_MCP_BEGIN) + r".*?" + re.escape(CODEX_MCP_END) + r"\n?", re.DOTALL)


# 2026-11-27 退役之短別名固定清單：只清理這 6 個舊連結，絕不誤刪使用者自建的 ok-* skill
RETIRED_OK_ALIASES = frozenset({
    "ok-handoff",
    "ok-research",
    "ok-dispatch",
    "ok-setup",
    "ok-eval",
    "ok-ask",
})


# 不帶 omnikit- 前綴、但屬於 OmniKit 的 skill：ok 與 omnikit 是同一個總選單的兩個入口（omnikit 轉發到 ok），ambitious 是破局入口
STANDALONE_OMNIKIT_SKILLS = frozenset({"ok", "omnikit", "ambitious"})


def is_omnikit_skill(name: str) -> bool:
    return name in STANDALONE_OMNIKIT_SKILLS or name.startswith("omnikit-") or name in RETIRED_OK_ALIASES


def is_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def link_target(path: Path) -> Path | None:
    try:
        raw = os.readlink(path)
    except OSError:
        return None
    clean = raw.removeprefix("\\\\?\\")
    p = Path(clean)
    return p if p.is_absolute() else (path.parent / p).resolve()


def same_path(a: Path | None, b: Path | None) -> bool:
    if a is None or b is None:
        return False
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def is_inside_dir(path: Path, folder: Path) -> bool:
    try:
        a = os.path.normcase(str(path.resolve()))
        b = os.path.normcase(str(folder.resolve())).rstrip("\\/")
    except OSError:
        a = os.path.normcase(str(path))
        b = os.path.normcase(str(folder)).rstrip("\\/")
    return a == b or a.startswith(b + os.sep)


def make_dir_link(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(src.resolve()), str(dest))
    else:
        os.symlink(str(src.resolve()), str(dest), target_is_directory=True)


def remove_dir_link(path: Path) -> None:
    """移除目錄連結（Windows Junction 或 POSIX/Windows symlink），永不遞迴進目標。"""
    if os.name == "nt":
        try:
            retry(os.rmdir, path)
        except NotADirectoryError:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                retry(os.unlink, path)
            else:
                raise
    else:
        retry(os.unlink, path)


def _tree_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if p.is_file() and not any(part in ("__pycache__", LEGACY_MARKER) for part in rel.parts) and p.suffix != ".pyc":
            h.update(rel.as_posix().encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _can_remove_legacy_skill_copy(dest: Path, ref_src: Path | None) -> tuple[bool, list[Path]]:
    marker = dest / LEGACY_MARKER
    if is_link(dest) or not dest.is_dir() or is_link(marker) or not marker.is_file():
        return False, []
    try:
        all_items = list(dest.rglob("*"))
    except OSError:
        return False, []
    if any(is_link(p) for p in all_items):
        return False, []
    try:
        mdoc = json.loads(marker.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False, []
    recorded_hash = mdoc.get("hash") if isinstance(mdoc, dict) else None
    has_hash = isinstance(recorded_hash, str) and bool(recorded_hash.strip())
    files = [p for p in all_items if not p.is_dir()]
    if has_hash:
        if _tree_hash(dest) != recorded_hash and not (
            ref_src and ref_src.is_dir() and _tree_hash(dest) == _tree_hash(ref_src)
        ):
            return False, []  # 使用者手改過複製品內容：保留不動
        return True, files
    # 缺少可信雜湊時，必須逐檔比對來源目錄內容完全一致才允許刪除，否則視為可能含手改而保留（修 R2 P1-I）
    if ref_src is None or not ref_src.is_dir():
        return False, []
    for f in files:
        rel = f.relative_to(dest)
        if rel == Path(LEGACY_MARKER) or f.suffix == ".pyc" or "__pycache__" in rel.parts:
            continue
        src_f = ref_src / rel
        try:
            if is_link(src_f) or not src_f.is_file() or f.read_bytes() != src_f.read_bytes():
                return False, []
        except OSError:
            return False, []
    return True, files


def remove_legacy_skill_copy(dest: Path, ref_src: Path | None) -> bool:
    """安全清理舊版帶有 .omnikit.json 標記檔的實體 skill 複製品（驗證未經手改、逐一刪除已知檔案後 rmdir，零遞迴刪除）。"""
    ok_rm, files = _can_remove_legacy_skill_copy(dest, ref_src)
    if not ok_rm:
        return False
    for f in files:
        os.chmod(f, stat.S_IWRITE)
        retry(f.unlink)
    dirs = sorted([d for d in dest.rglob("*") if d.is_dir()], key=lambda p: len(p.parts), reverse=True)
    for d in [*dirs, dest]:
        os.chmod(d, stat.S_IWRITE)
        retry(os.rmdir, d)
    return True


def atomic_write_json(path: Path, doc: dict, *, preserve_encoding: bool = False) -> bool:
    newline = "\n"
    has_bom = False
    if preserve_encoding and path.is_file() and not is_link(path):
        try:
            existing = retry(path.read_bytes)
            newline = "\r\n" if b"\r\n" in existing else "\n"
            has_bom = existing.startswith(b"\xef\xbb\xbf")
        except OSError:
            pass
    rendered = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    raw = rendered.replace("\n", newline).encode("utf-8-sig" if has_bom else "utf-8")
    if path.exists() and retry(path.read_bytes) == raw:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".omnikit-tmp")
    try:
        retry(tmp.write_bytes, raw)
        retry(os.replace, tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def read_json_nobom(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def parse_json_output(text: str):
    for i, ch in enumerate(text or ""):
        if ch in "[{":
            try:
                return json.loads(text[i:])
            except ValueError:
                return None
    return None


def load_config(state: Path) -> dict:
    for fname in ("config.json", "agents.json"):
        p = state / fname
        if p.is_file():
            try:
                doc = read_json_nobom(p)
                if isinstance(doc, dict):
                    return doc
            except ValueError:
                pass
    return {}


def save_config(state: Path, cfg: dict) -> None:
    existing = load_config(state)
    merged = {**existing, **cfg}
    merged.pop("legacy_migrated", None)
    atomic_write_json(state / "config.json", merged)
    legacy = state / "agents.json"
    if legacy.exists():
        retry(legacy.unlink)


def resolve_real_repo(candidate: Path, state: Path) -> Path:
    """當腳本是從 ~/.omnikit/current 被 hook 觸發時，自動從 config.json 轉回真實開發 repo，絕不把 current 當成來源 repo。"""
    cur = state / "current"
    if is_inside_dir(candidate, cur):
        raw = load_config(state).get("repo")
        if isinstance(raw, str) and raw.strip():
            real_p = Path(raw)
            if not is_inside_dir(real_p, cur) and (real_p / "data" / "rules" / "baseline.md").is_file():
                return real_p
    return candidate


def _valid_current_clone(cur: Path) -> bool:
    """檢查 ~/.omnikit/current 是否為完整且可用的 git 執行副本，避免把殘留非 git 目錄當成有效目標。"""
    return (cur / ".git").is_dir() and (cur / "data" / "rules" / "baseline.md").is_file() and (cur / "engine" / "scripts").is_dir()


@dataclass
class Env:
    home: Path
    repo: Path
    state: Path
    which: object = shutil.which
    runner: object = None  # (cmd, environ) -> (rc, stdout, stderr)
    environ: dict | None = None

    @property
    def config_file(self) -> Path:
        return self.state / "config.json"

    def target_root(self, dev: bool | None = None) -> Path:
        cfg = load_config(self.state)
        use_dev = bool(cfg.get("dev_link")) if dev is None else dev
        cur = self.state / "current"
        if not use_dev and _valid_current_clone(cur):
            return cur
        return resolve_real_repo(self.repo, self.state)


def real_env() -> Env:
    st = statedir.STATE
    return Env(home=Path.home(), repo=resolve_real_repo(ROOT, st), state=st)


def detect_agents(env: Env) -> list[str]:
    found = []
    configured = {f.agent for f in homes.discover(env.home, env.environ) if f.writable and f.path.is_dir()}
    if (env.home / ".claude").is_dir() or env.which("claude") or "claude-code" in configured:
        found.append("claude-code")
    if (env.home / ".codex").is_dir() or env.which("codex") or "codex" in configured:
        found.append("codex")
    has_t3_agy = any(isinstance(i, dict) and i.get("driver") == "antigravity" for i in homes.t3_instances(env.home, env.environ).values())
    if (env.home / ".gemini" / "config").is_dir() or (env.home / ".gemini" / "antigravity").is_dir() or env.which("agy") or has_t3_agy:
        found.append("antigravity")
    return found


def active_agents(env: Env, override: list[str] | None = None) -> list[str]:
    if override is not None:
        return [a for a in override if a in AGENTS]
    cfg = load_config(env.state)
    if isinstance(cfg.get("agents"), list) and cfg["agents"]:
        return [a for a in cfg["agents"] if a in AGENTS]
    return detect_agents(env)


def ensure_current_clone(repo: Path, state: Path, dev: bool = False, check_only: bool = False) -> tuple[Path, list[str]]:
    """將 repo 的已 commit HEAD 同步至 ~/.omnikit/current，隔離保護工作區免受 Git Bash rm -rf <junc>/ 穿透刪除。"""
    real_repo = resolve_real_repo(repo, state)
    cur = state / "current"
    if check_only:
        if dev:
            return real_repo, []
        return (cur if _valid_current_clone(cur) else real_repo), []
    if not (real_repo / ".git").exists() or not shutil.which("git"):
        return real_repo, []
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if dev:
        # dev 模式仍順手更新已存在的 current（維持兩邊 HEAD 不脫節），但回傳 real_repo
        if (cur / ".git").is_dir() and not same_path(real_repo, cur):
            try:
                r1 = subprocess.run(["git", "-C", str(cur), "fetch", "--quiet", str(real_repo), "HEAD"],
                                    env=git_env, capture_output=True, timeout=30, check=False)
                if r1.returncode == 0:
                    subprocess.run(["git", "-C", str(cur), "-c", "core.longpaths=true", "reset", "--hard", "--quiet", "FETCH_HEAD"],
                                   env=git_env, capture_output=True, timeout=30, check=False)
            except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError):
                pass
        return real_repo, []
    if same_path(real_repo, cur):
        return cur, []
    state.mkdir(parents=True, exist_ok=True)
    if not (cur / ".git").is_dir():
        if cur.exists():
            return real_repo, [f"警告：{cur} 已存在但非 git 倉庫（S4 保護未啟用），暫時直接參照 {real_repo}"]
        try:
            r = subprocess.run(
                ["git", "-c", "core.longpaths=true", "clone", "--quiet", "--no-hardlinks", str(real_repo), str(cur)],
                env=git_env, capture_output=True, text=True, timeout=60, check=False,
            )
        except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError) as exc:
            return real_repo, [f"警告：建立 {cur} 失敗（{str(exc)[:120]}），暫時直接參照 {real_repo}"]
        if r.returncode != 0 or not _valid_current_clone(cur):
            detail = (r.stderr or "").strip()[:120] or "克隆結果缺少必要檔案（來源倉庫可能尚無提交）"
            return real_repo, [f"警告：建立 {cur} 失敗（{detail}），暫時直接參照 {real_repo}"]
        return cur, [f"已建立乾淨參照副本：{cur}"]
    try:
        r1 = subprocess.run(["git", "-C", str(cur), "fetch", "--quiet", str(real_repo), "HEAD"], env=git_env, capture_output=True, timeout=30, check=False)
        r2 = subprocess.run(["git", "-C", str(cur), "-c", "core.longpaths=true", "reset", "--hard", "--quiet", "FETCH_HEAD"],
                            env=git_env, capture_output=True, timeout=30, check=False) if r1.returncode == 0 else r1
    except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError) as exc:
        return real_repo, [f"警告：更新 {cur} 失敗（{str(exc)[:120]}），暫時直接參照 {real_repo}"]
    return (cur, []) if (r2.returncode == 0 and _valid_current_clone(cur)) else (real_repo, [f"警告：更新 {cur} 失敗，暫時直接參照 {real_repo}"])


def load_mcp_manifest_full(root: Path) -> tuple[dict[str, dict], set[str]]:
    path = root / "data" / "mcp" / "servers.yaml"
    if not path.is_file():
        return {}, set()
    doc = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    servers = doc.get("servers") or {}
    retired = {str(x) for x in (doc.get("retired") or []) if x}
    for name, spec in servers.items():
        env_map = spec.get("env")
        if isinstance(env_map, dict) and any(str(v).strip() for v in env_map.values() if v is not None):
            raise SystemExit(f"MCP server「{name}」在 servers.yaml 寫了 env 值（違反無密鑰規範，請改由 server 自行讀環境變數）")
    return servers, retired


def load_mcp_manifest(root: Path) -> dict[str, dict]:
    servers, _ = load_mcp_manifest_full(root)
    return servers


def expected_skills(root: Path, data: Path, state: Path) -> tuple[list[str], set[str]]:
    name, _ = profiles.resolve(data, state)
    skipped = set(profiles.skipped_skills(data, state, name))
    src = root / "engine" / "skills"
    if not src.is_dir():
        return [], skipped
    wanted = sorted(d.name for d in src.iterdir() if d.is_dir() and (d / "SKILL.md").is_file() and d.name not in skipped)
    return wanted, skipped


def _is_managed_skill_link(item: Path, src_root: Path, managed_roots: tuple[Path, ...] = ()) -> bool:
    """嚴格驗證目錄連結的目標位於已知受管技能來源目錄（src_root 或呼叫端明確傳入之 managed_roots）內；
    絕不憑路徑尾碼或檔案存在猜測歸屬，避免誤刪或覆蓋使用者自裝的同名第三方 skill 連結。"""
    tgt = link_target(item)
    if tgt is None:
        return False
    return any(is_inside_dir(tgt, root) for root in (src_root, *managed_roots))


def sync_dir_junctions(
    skills_dir: Path,
    src_root: Path,
    wanted: list[str],
    check_only: bool = False,
    *,
    managed_roots: tuple[Path, ...] = (),
    notes: list[str] | None = None,
) -> list[str]:
    """在 Claude 或 Codex 的 skills 目錄對帳 omnikit-*、ok、omnikit、ambitious 與已退役 ok-* 別名的 Directory Junctions。"""
    diffs = []
    wanted_set = set(wanted)

    def _record_skip(msg: str) -> None:
        if notes is not None:
            notes.append(msg)
        elif not check_only:
            diffs.append(msg)

    if skills_dir.is_dir():
        for item in sorted(skills_dir.iterdir()):
            nm = item.name
            if not is_omnikit_skill(nm) and not (item.is_dir() and not is_link(item) and (item / LEGACY_MARKER).is_file()):
                continue
            if nm not in wanted_set:
                if is_link(item):
                    if nm not in RETIRED_OK_ALIASES and not _is_managed_skill_link(item, src_root, managed_roots):
                        continue
                    diffs.append(f"移除多餘 skill：{item}")
                    if not check_only:
                        remove_dir_link(item)
                else:
                    diffs.append(f"移除多餘 skill：{item}")
                    if not check_only and not remove_legacy_skill_copy(item, src_root / nm):
                        _record_skip(f"保留含手改內容的舊複製品：{item}")
    for nm in wanted:
        src = src_root / nm
        dest = skills_dir / nm
        if is_link(dest) and same_path(link_target(dest), src):
            continue
        if is_link(dest) and not _is_managed_skill_link(dest, src_root, managed_roots):
            _record_skip(f"略過非 OmniKit 的同名連結：{dest}")
            continue
        if not is_link(dest) and dest.exists() and not _can_remove_legacy_skill_copy(dest, src)[0]:
            _record_skip(f"略過非 OmniKit 或已手改的實體目錄：{dest}")
            continue
        diffs.append(f"連結 skill：{dest} -> {src}")
        if not check_only:
            if is_link(dest):
                remove_dir_link(dest)
            elif dest.exists() and not remove_legacy_skill_copy(dest, src):
                _record_skip(f"略過非 OmniKit 或已手改的實體目錄：{dest}")
                continue
            make_dir_link(src, dest)
    return diffs


def discover_user_claude_skills(home: Path, repo: Path, state: Path) -> dict[str, Path]:
    """掃描 ~/.claude/skills 內使用者自己裝的第三方 skill（排除 OmniKit skill、備份檔與無 SKILL.md 的系統目錄）。"""
    src_dir = home / ".claude" / "skills"
    if not src_dir.is_dir():
        return {}
    our_roots = [repo / "engine" / "skills", state / "current" / "engine" / "skills"]
    found: dict[str, Path] = {}
    for p in sorted(src_dir.iterdir(), key=lambda x: x.name):
        if USER_SKILL_SKIP.search(p.name) or is_omnikit_skill(p.name):
            continue
        if not (p / "SKILL.md").is_file() or (not is_link(p) and (p / LEGACY_MARKER).is_file()):
            continue
        try:
            real_target = Path(os.path.realpath(p))
        except OSError:
            continue
        if any(is_inside_dir(real_target, r) for r in our_roots):
            continue
        found[p.name] = real_target
    return found


def sync_user_claude_skills(home: Path, claude_dirs: list[Path], repo: Path, state: Path, check_only: bool = False) -> list[str]:
    """無帳本鏡像 ~/.claude/skills 的使用者自裝 skill 至其他 Claude 設定目錄（如 .claude-b、.claude-c）。"""
    if not (home / ".claude").is_dir():
        return []
    extras = [d for d in claude_dirs if not same_path(d, home / ".claude")]
    if not extras:
        return []
    wanted = discover_user_claude_skills(home, repo, state)
    primary_skills = home / ".claude" / "skills"
    diffs = []
    for cdir in extras:
        sdir = cdir / "skills"
        if sdir.is_dir():
            for item in sorted(sdir.iterdir(), key=lambda x: x.name):
                if is_omnikit_skill(item.name) or item.name in wanted or not is_link(item):
                    continue
                tgt = link_target(item)
                # 目標已刪除（dangling junction）或曾連向 ~/.claude/skills 但來源已移除：安全移除連結
                if tgt is not None and (not tgt.exists() or is_inside_dir(tgt, primary_skills)):
                    diffs.append(f"移除已下架鏡像 skill 連結：{item}")
                    if not check_only:
                        remove_dir_link(item)
        for name, real_src in wanted.items():
            dest = sdir / name
            if dest.exists() or is_link(dest):
                try:
                    if same_path(Path(os.path.realpath(dest)), real_src):
                        continue
                except OSError:
                    pass
                if not is_link(dest):
                    continue  # 該帳號自己獨立放的實體同名 skill：不動
                tgt = link_target(dest)
                if tgt is not None and tgt.exists() and not is_inside_dir(tgt, primary_skills):
                    continue  # 該帳號自己連去別處的有效連結：不動
                diffs.append(f"更新鏡像 skill 連結：{dest} -> {real_src}")
                if not check_only:
                    remove_dir_link(dest)
                    make_dir_link(real_src, dest)
            else:
                diffs.append(f"鏡像 ~/.claude 使用者 skill：{dest} -> {real_src}")
                if not check_only:
                    make_dir_link(real_src, dest)
    return diffs


def unmirror_user_claude_skills(home: Path, claude_dirs: list[Path], repo: Path, state: Path) -> list[str]:
    extras = [d for d in claude_dirs if not same_path(d, home / ".claude")]
    if not extras:
        return []
    wanted = discover_user_claude_skills(home, repo, state)
    primary_skills = home / ".claude" / "skills"
    lines = []
    for cdir in extras:
        sdir = cdir / "skills"
        if not sdir.is_dir() or homes.has_link_in_path(sdir, stop_at=cdir):
            continue
        removed = []
        for item in sorted(sdir.iterdir(), key=lambda x: x.name):
            if is_omnikit_skill(item.name) or not is_link(item):
                continue
            tgt = link_target(item)
            same_as_user = False
            if item.name in wanted:
                try:
                    same_as_user = same_path(Path(os.path.realpath(item)), wanted[item.name])
                except OSError:
                    same_as_user = True
            if same_as_user or (tgt is not None and (not tgt.exists() or is_inside_dir(tgt, primary_skills))):
                remove_dir_link(item)
                removed.append(item.name)
        if removed:
            lines.append(f"已從 {sdir} 移除鏡像自 ~/.claude 的 skill 連結：{'、'.join(removed)}")
    return lines


def _norm_agy_skills_entry_path(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if len(s) >= 4 and s[0] == "/" and s[1].isalpha() and s[2:4] == ":/":
        s = s[1:]
    return s.rstrip("/").lower()


def agy_posix_skills_path(src_root: Path) -> str:
    """回傳 Antigravity config/skills.json 可載入的正斜線絕對路徑（Windows 為 C:/... 無前導斜線；POSIX 為 /...）。"""
    return src_root.resolve().as_posix()


def _agy_skills_local_path(raw: str) -> Path | None:
    s = raw.strip().replace("\\", "/")
    if not s:
        return None
    if len(s) >= 4 and s[0] == "/" and s[1].isalpha() and s[2:4] == ":/":
        s = s[1:]
    try:
        return Path(s)
    except (TypeError, ValueError):
        return None


def _has_link_under_root(target: Path, root: Path) -> bool:
    """檢查從 root 到 target 的每一層路徑是否含 symlink／junction，防止中間目錄連結（如 config junction）穿透改刪外部檔案。"""
    cur = root
    if os.path.lexists(cur) and is_link(cur):
        return True
    try:
        rel_parts = target.relative_to(root).parts
    except ValueError:
        return os.path.lexists(target) and is_link(target)
    for part in rel_parts:
        cur = cur / part
        if os.path.lexists(cur) and is_link(cur):
            return True
    return False


def _is_valid_agy_skills_doc(doc: object) -> bool:
    if not isinstance(doc, dict):
        return False
    if "entries" not in doc:
        return True
    entries = doc["entries"]
    if not isinstance(entries, list):
        return False
    for e in entries:
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not e["path"].strip():
            return False
        if (
            "exclude" in e
            and e["exclude"] is not None
            and (not isinstance(e["exclude"], list) or not all(isinstance(x, str) for x in e["exclude"]))
        ):
            return False
    return True


def _is_valid_agy_skills_doc_bytes(raw: bytes) -> bool:
    if not raw.strip():
        return False
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return False
    return _is_valid_agy_skills_doc(doc)


def _looks_like_omnikit_skills_checkout(raw_path: str) -> bool:
    norm = _norm_agy_skills_entry_path(raw_path)
    if not norm.endswith("/engine/skills"):
        return False
    local_p = _agy_skills_local_path(raw_path)
    if local_p is None:
        return False
    try:
        return (
            local_p.is_dir()
            and (local_p.parent.parent / "data" / "omnikit.yaml").is_file()
            and (local_p.parent.parent / "data" / "rules" / "baseline.md").is_file()
            and any((local_p / s / "SKILL.md").is_file() for s in ("omnikit-handoff", "ok", "omnikit"))
        )
    except OSError:
        return False


def _known_agy_skills_norms_for_home(home: Path | None) -> set[str]:
    if home is None:
        return set()
    norms = {_norm_agy_skills_entry_path(agy_posix_skills_path(home / ".omnikit" / "current" / "engine" / "skills"))}
    raw_home_repo = load_config(home / ".omnikit").get("repo")
    if isinstance(raw_home_repo, str) and raw_home_repo.strip():
        norms.add(_norm_agy_skills_entry_path(agy_posix_skills_path(Path(raw_home_repo) / "engine" / "skills")))
    return norms


def _is_our_agy_skills_entry(entry_path: object, env: Env, managed_roots: tuple[Path, ...] = ()) -> bool:
    """嚴格僅以本次 env 明確受管的根目錄集合判定，不使用無條件路徑尾碼或磁碟猜測（修 R2 P1-J）。"""
    if not isinstance(entry_path, str) or not entry_path.strip():
        return False
    candidates = {
        _norm_agy_skills_entry_path(agy_posix_skills_path(env.repo / "engine" / "skills")),
        _norm_agy_skills_entry_path(agy_posix_skills_path(env.state / "current" / "engine" / "skills")),
        *_known_agy_skills_norms_for_home(env.home),
        *(_norm_agy_skills_entry_path(agy_posix_skills_path(r)) for r in managed_roots),
    }
    raw_cfg_repo = load_config(env.state).get("repo")
    if isinstance(raw_cfg_repo, str) and raw_cfg_repo.strip():
        candidates.add(_norm_agy_skills_entry_path(agy_posix_skills_path(Path(raw_cfg_repo) / "engine" / "skills")))
    return _norm_agy_skills_entry_path(entry_path) in candidates


def _sync_single_agy_skills_file(
    sj: Path,
    label: str,
    want_path: str,
    want_entry: dict,
    env: Env,
    *,
    check_only: bool,
    managed_roots: tuple[Path, ...] = (),
    guard_root: Path | None = None,
) -> tuple[list[str], bool]:
    diffs: list[str] = []
    if guard_root is not None and _has_link_under_root(sj, guard_root):
        diffs.append(f"警告：{sj} 路徑含目錄連結或符號連結，略過更新以避免跨出實例邊界")
        return diffs, False
    if os.path.lexists(sj) and (is_link(sj) or sj.is_dir()):
        diffs.append(f"警告：{sj} 為目錄或連結，略過更新以避免覆寫")
        return diffs, False
    doc: dict = {}
    has_valid_file = False
    if sj.is_file():
        raw_sj = sj.read_bytes()
        if raw_sj.strip():
            try:
                loaded = json.loads(raw_sj.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                diffs.append(f"警告：{sj} JSON 損毀或格式錯誤（{exc}），略過更新以避免覆寫")
                return diffs, False
            if not isinstance(loaded, dict):
                diffs.append(f"警告：{sj} 頂層非 JSON 物件，略過更新以避免覆寫")
                return diffs, False
            if not _is_valid_agy_skills_doc(loaded):
                diffs.append(f"警告：{sj} entries 結構或成員欄位型別異常，略過更新以避免覆寫")
                return diffs, False
            doc = loaded
            has_valid_file = True
    entries = list(doc.get("entries") or [])
    kept = [
        e
        for e in entries
        if not (isinstance(e, dict) and _is_our_agy_skills_entry(e.get("path"), env, managed_roots))
    ]
    new_doc = {**doc, "entries": [*kept, want_entry]}
    if new_doc != doc or not has_valid_file:
        diffs.append(f"更新 {label}：{want_path}")
        if not check_only:
            atomic_write_json(sj, new_doc, preserve_encoding=True)
    return diffs, True


def _is_unmodified_t3_skills_copy(pdir: Path) -> bool:
    """實例 config/skills.json 是否存在、無中間層連結穿透，且位元組仍完全等於 .t3-rule-copies.json 舊紀錄。"""
    rec_p = pdir / T3_RULE_RECORD
    inst_sj = pdir / "config" / "skills.json"
    if _has_link_under_root(inst_sj, pdir) or is_link(rec_p):
        return False
    if not (rec_p.is_file() and inst_sj.is_file()):
        return False
    try:
        record = read_json_nobom(rec_p)
        if not isinstance(record, dict):
            return False
        rec_val = record.get("config/skills.json")
        return isinstance(rec_val, str) and rec_val.encode("utf-8") == inst_sj.read_bytes()
    except (OSError, ValueError):
        return False


def _sync_t3_record_skills_entry(pdir: Path, canonical_sj: Path) -> None:
    """若舊版 T3 .t3-rule-copies.json 曾記錄 config/skills.json 且實例檔已與 ~/.gemini 語意對齊，同步更新記錄防假 stuck。"""
    rec_p = pdir / T3_RULE_RECORD
    inst_sj = pdir / "config" / "skills.json"
    if not (rec_p.is_file() and inst_sj.is_file() and canonical_sj.is_file()):
        return
    try:
        inst_b = inst_sj.read_bytes()
        can_b = canonical_sj.read_bytes()
        if not (_is_valid_agy_skills_doc_bytes(inst_b) and _is_valid_agy_skills_doc_bytes(can_b)):
            return
        if inst_b != can_b and json.loads(inst_b.decode("utf-8-sig")) != json.loads(can_b.decode("utf-8-sig")):
            return
        record = read_json_nobom(rec_p)
        if not isinstance(record, dict) or "config/skills.json" not in record:
            return
        decoded = inst_b.decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return
    if record.get("config/skills.json") == decoded:
        return
    record["config/skills.json"] = decoded
    rec_tmp = pdir / (T3_RULE_RECORD + ".omnikit-tmp")
    retry(rec_tmp.write_bytes, json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    retry(os.replace, rec_tmp, rec_p)


def sync_antigravity_skills(
    env: Env,
    src_root: Path,
    skipped: set[str],
    check_only: bool = False,
    *,
    managed_roots: tuple[Path, ...] = (),
) -> list[str]:
    """透過 ~/.gemini 與各已宣告且已建立的 T3 實例 config/skills.json 原生參照實體 skills 目錄，並清理舊版複製品。"""
    diffs = []
    want_path = agy_posix_skills_path(src_root)
    want_entry = {"path": want_path, **({"exclude": sorted(skipped)} if skipped else {})}
    canonical_sj = env.home / ".gemini" / "config" / "skills.json"
    c_diffs, c_ok = _sync_single_agy_skills_file(
        canonical_sj,
        "Antigravity skills.json",
        want_path,
        want_entry,
        env,
        check_only=check_only,
        managed_roots=managed_roots,
    )
    diffs.extend(c_diffs)

    t3_profiles, t3_err = homes.t3_declared_antigravity_profiles(env.home, env.environ)
    t3_targets = [] if t3_err else [f for f in t3_profiles if f.path.is_dir() and not is_link(f.path)]
    legacy_dirs: list[Path] = [env.home / ".gemini" / "config" / "skills"] if c_ok else []
    for f in t3_targets:
        inst_sj = f.path / "config" / "skills.json"
        if _has_link_under_root(inst_sj, f.path):
            diffs.append(f"警告：{inst_sj} 路徑含目錄連結或符號連結，略過更新以避免跨出實例邊界")
            continue
        if c_ok and _is_unmodified_t3_skills_copy(f.path):
            # 實例仍完全等於 .t3-rule-copies.json 舊紀錄且本尊有效：優先隨本尊刷新，避免先局部改寫導致誤判 stuck（修 R1 P2-D / R3 P1-L）
            i_ok = True
            if check_only:
                if c_diffs or (canonical_sj.is_file() and inst_sj.read_bytes() != canonical_sj.read_bytes()):
                    diffs.append(f"更新 T3（{f.instance}）skills.json：{want_path}")
            elif canonical_sj.is_file():
                can_b = canonical_sj.read_bytes()
                if not _is_valid_agy_skills_doc_bytes(can_b):
                    i_ok = False
                else:
                    if inst_sj.read_bytes() != can_b:
                        diffs.append(f"更新 T3（{f.instance}）skills.json：{want_path}")
                        tmp = inst_sj.with_name(inst_sj.name + ".omnikit-tmp")
                        retry(tmp.write_bytes, can_b)
                        retry(os.replace, tmp, inst_sj)
                    _sync_t3_record_skills_entry(f.path, canonical_sj)
        else:
            i_diffs, i_ok = _sync_single_agy_skills_file(
                inst_sj,
                f"T3（{f.instance}）skills.json",
                want_path,
                want_entry,
                env,
                check_only=check_only,
                managed_roots=managed_roots,
                guard_root=f.path,
            )
            diffs.extend(i_diffs)
            if not check_only and c_ok and i_ok:
                _sync_t3_record_skills_entry(f.path, canonical_sj)
        # 僅在本尊與該實例皆有效且無連結穿透時才清理該實例舊版複製品（修 R2 P1-H / R3 P1-L / R3 P1-M）
        if c_ok and i_ok:
            cand_legacy = f.path / "config" / "skills"
            if cand_legacy.is_dir() and not _has_link_under_root(cand_legacy, f.path):
                legacy_dirs.append(cand_legacy)

    for legacy_dir in legacy_dirs:
        if not legacy_dir.is_dir():
            continue
        for item in sorted(legacy_dir.iterdir()):
            if is_link(item) and is_omnikit_skill(item.name):
                if item.name not in RETIRED_OK_ALIASES and not _is_managed_skill_link(item, src_root, managed_roots):
                    continue
                diffs.append(f"清理舊連結：{item}")
                if not check_only:
                    remove_dir_link(item)
            elif item.is_dir() and (item / LEGACY_MARKER).is_file():
                if not _can_remove_legacy_skill_copy(item, src_root / item.name)[0]:
                    continue
                diffs.append(f"清理舊版 Antigravity skill 複製品：{item}")
                if not check_only:
                    remove_legacy_skill_copy(item, src_root / item.name)
    return diffs


def claude_cli_env(home: Path, cdir: Path) -> dict[str, str | None]:
    """~/.claude 必須徹底移除環境變數 CLAUDE_CONFIG_DIR（設空字串會被 Claude CLI 當成空目錄）；其他目錄明確指過去。"""
    return {"CLAUDE_CONFIG_DIR": None if same_path(cdir, home / ".claude") else str(cdir)}


def _run_cli(env: Env, cmd: list[str], extra_env: dict[str, str | None] | None = None, timeout: int = 120) -> tuple[int, str, str]:
    merged_env = dict(env.environ if env.environ is not None else os.environ)
    if not same_path(env.home, Path.home()):
        merged_env["USERPROFILE"] = str(env.home)
        merged_env["HOME"] = str(env.home)
    for k, v in (extra_env or {}).items():
        if v is None:
            merged_env.pop(k, None)
        else:
            merged_env[k] = v
    if env.runner is not None:
        return env.runner(cmd, merged_env)
    try:
        r = subprocess.run(cmd, env=merged_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        out_s = (exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")).strip()
        err_s = (exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")).strip()
        return 124, out_s, err_s or f"command timed out after {timeout}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _normalize_cmd_exe_case(cmd_str: str) -> str:
    """正規化簽章內指令開頭執行檔路徑大小寫（避免 Windows 上 uv.exe 與 uv.EXE 算出不同薄 plugin 雜湊造成面板假紅燈，修 M-P1-4）。"""
    if os.name != "nt" or not cmd_str:
        return cmd_str
    s = cmd_str.lstrip()
    if s.startswith('"'):
        end_q = s.find('"', 1)
        if end_q > 1:
            return f'"{os.path.normcase(s[1:end_q])}"{s[end_q + 1:]}'
    parts = s.split(" ", 1)
    head = os.path.normcase(parts[0])
    return f"{head} {parts[1]}" if len(parts) > 1 else head


def claude_plugin_payloads(target_root: Path, servers: dict[str, dict],
                           exec_form: bool | None = None) -> tuple[str, dict, dict]:
    """回傳（帶內容雜湊的 SemVer 版本號, hooks 物件, mcpServers 物件），確保指令或路徑變動時更新 Claude 快取。
    exec_form=None 時看這台 claude 的版本決定 hook 要不要直接用直譯器跑（見 hook_python.py）。"""
    scripts_root = target_root / "engine" / "scripts"
    hooks_obj: dict[str, list] = {}
    sig_hooks: dict[str, list] = {}
    for event, script, timeout in claude_allow.HOOKS:
        entry = claude_allow.hook_entry(event, script, timeout, scripts_root=scripts_root, exec_form=exec_form)
        sig_entry = dict(entry)
        if "args" in entry:  # exec form：直譯器路徑大小寫在 Windows 不影響
            sig_entry["command"] = os.path.normcase(entry["command"]) if os.name == "nt" else entry["command"]
        else:
            sig_entry["command"] = _normalize_cmd_exe_case(entry["command"])
        group: dict = {"hooks": [entry]}
        sig_group: dict = {"hooks": [sig_entry]}
        if claude_allow.MATCHERS.get((event, script)):
            m_val = claude_allow.MATCHERS[(event, script)]
            group = {"matcher": m_val, **group}
            sig_group = {"matcher": m_val, **sig_group}
        hooks_obj.setdefault(event, []).append(group)
        sig_hooks.setdefault(event, []).append(sig_group)
    mcp_servers = {
        name: {"type": "stdio", "command": s["command"], "args": list(s.get("args") or []),
               **({"env": dict(s["env"])} if s.get("env") else {})}
        for name, s in servers.items() if "claude" in (s.get("targets") or [])
    }
    sig_mcp = {
        name: {**spec, "command": os.path.normcase(str(spec["command"])) if os.name == "nt" else spec["command"]}
        for name, spec in mcp_servers.items()
    }
    raw_sig = json.dumps({"hooks": sig_hooks, "mcp": sig_mcp}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ver = f"{PLUGIN_BASE_VERSION}-{hashlib.sha256(raw_sig).hexdigest()[:8]}"
    return ver, hooks_obj, mcp_servers


def build_claude_marketplace(state: Path, target_root: Path, servers: dict[str, dict]) -> tuple[Path, str]:
    """在 ~/.omnikit/claude-marketplace 寫入薄 plugin（只含 hooks 與 MCP，不含 skills）。"""
    mp = state / "claude-marketplace"
    plug = mp / "plugins" / "omnikit"
    ver, hooks_obj, mcp_servers = claude_plugin_payloads(target_root, servers)
    atomic_write_json(mp / ".claude-plugin" / "marketplace.json", {
        "name": MARKETPLACE_NAME,
        "description": "OmniKit local thin plugin marketplace (hooks and MCP)",
        "owner": {"name": "OmniKit"},
        "plugins": [{"name": "omnikit", "source": "./plugins/omnikit",
                     "description": "OmniKit deterministic hooks and MCP bundle", "version": ver}],
    })
    atomic_write_json(plug / ".claude-plugin" / "plugin.json", {
        "name": "omnikit",
        "version": ver,
        "description": "OmniKit deterministic hooks and MCP bundle",
        "author": {"name": "OmniKit"},
    })
    atomic_write_json(plug / "hooks" / "hooks.json", {"hooks": hooks_obj})
    atomic_write_json(plug / ".mcp.json", {"mcpServers": mcp_servers})
    return mp, ver


def find_claude_plugin_entry(env: Env, exe: str, cenv: dict[str, str | None]) -> dict | None:
    rc, out, _ = _run_cli(env, [exe, "plugin", "list", "--json"], cenv)
    if rc != 0:
        return None
    items = parse_json_output(out)
    if not isinstance(items, list):
        return None
    return next((i for i in items if isinstance(i, dict) and i.get("id") == PLUGIN_ID), None)


def _claude_marketplace_args(source: dict) -> list[str] | None:
    kind, ref = source.get("source"), source.get("ref")
    if kind == "github" and source.get("repo"):
        arg = f"https://github.com/{source['repo']}.git" if ref else source["repo"]
    elif kind in ("git", "url") and source.get("url"):
        arg = source["url"]
    elif kind in ("directory", "file") and source.get("path"):
        arg, ref = source["path"], None
    else:
        return None
    args = ["plugin", "marketplace", "add", arg + (f"#{ref}" if ref else ""), "--scope", "user"]
    if isinstance(source.get("sparsePaths"), list) and source["sparsePaths"]:
        args += ["--sparse", *source["sparsePaths"]]
    return args


def sync_user_claude_plugins(env: Env, claude_dirs: list[Path], check_only: bool = False) -> list[str]:
    """將 ~/.claude 啟用中的第三方 plugin（排除 omnikit@omnikit-local）鏡像補齊至其他 Claude 設定目錄。"""
    if not (env.home / ".claude").is_dir():
        return []
    extras = [d for d in claude_dirs if not same_path(d, env.home / ".claude")]
    if not extras:
        return []
    primary = env.home / ".claude"
    try:
        sdoc = read_json_nobom(primary / "settings.json")
    except ValueError:
        sdoc = {}
    enabled_map = sdoc.get("enabledPlugins") or {}
    wanted = sorted(p for p, on in enabled_map.items() if on is True and isinstance(p, str) and "@" in p and p != PLUGIN_ID) if isinstance(enabled_map, dict) else []
    if not wanted:
        return []
    claude_exe = env.which("claude")
    if not claude_exe and env.runner is None:
        return [f"提示：找不到 claude 指令，略過鏡像 ~/.claude 的 {len(wanted)} 個第三方 plugin"]

    sources: dict[str, dict] = {}
    extra_m = sdoc.get("extraKnownMarketplaces") or {}
    try:
        known_m = read_json_nobom(primary / "plugins" / "known_marketplaces.json")
    except ValueError:
        known_m = {}
    for mdoc in (extra_m if isinstance(extra_m, dict) else {}, known_m if isinstance(known_m, dict) else {}):
        for mname, entry in mdoc.items():
            if isinstance(entry, dict) and isinstance(entry.get("source"), dict):
                sources[mname] = entry["source"]

    exe = claude_exe or "claude"
    diffs = []
    for cdir in extras:
        cenv = claude_cli_env(env.home, cdir)
        rc_l, out_l, _ = _run_cli(env, [exe, "plugin", "list", "--json"], cenv)
        items = parse_json_output(out_l) if rc_l == 0 else None
        if not isinstance(items, list):
            continue
        installed = {i["id"]: bool(i.get("enabled")) for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)}
        missing = [pid for pid in wanted if pid not in installed]
        if not missing:
            continue
        rc_m, out_m, _ = _run_cli(env, [exe, "plugin", "marketplace", "list", "--json"], cenv)
        markets = {m.get("name") for m in (parse_json_output(out_m) or []) if isinstance(m, dict)} if rc_m == 0 else set()
        for pid in missing:
            diffs.append(f"鏡像 ~/.claude 第三方 plugin：{pid} -> {cdir}")
            if check_only:
                continue
            mkt = pid.rsplit("@", 1)[1]
            if mkt not in markets:
                m_args = _claude_marketplace_args(sources.get(mkt) or {})
                if m_args is None:
                    diffs.append(f"警告：{cdir} 找不到 marketplace {mkt} 來源，略過 {pid}")
                    continue
                rc_a, _, err_a = _run_cli(env, [exe, *m_args], cenv, timeout=300)
                if rc_a != 0:
                    diffs.append(f"警告：{cdir} 新增 marketplace {mkt} 失敗（{err_a[:140]}）")
                    continue
                markets.add(mkt)
            rc_i, _, err_i = _run_cli(env, [exe, "plugin", "install", pid, "--scope", "user"], cenv, timeout=300)
            if rc_i != 0:
                diffs.append(f"警告：{cdir} 安裝第三方 plugin {pid} 失敗（{err_i[:140]}）")
    return diffs


def _same_mcp_command(entry, spec, *, agent: str | None = None):
    """同名不代表同一個 MCP：除 command 與 args 外，若帶有自訂 env 或其他未宣告欄位，一律視為使用者自訂而保留。"""
    if not isinstance(entry, dict) or not isinstance(spec, dict):
        return False
    if entry.get("command") != spec.get("command"):
        return False
    raw_args = entry.get("args", [])
    if not isinstance(raw_args, list) or raw_args != list(spec.get("args") or []):
        return False
    spec_env = dict(spec.get("env") or {})
    if "env" in entry:
        if not isinstance(entry["env"], dict) or entry["env"] != spec_env:
            return False
    elif spec_env:
        return False
    codex_opts = dict((spec.get("options") or {}).get("codex") or {})
    for k, v in entry.items():
        if k in ("command", "args", "env"):
            continue
        if k == "type" and agent in (None, "claude") and v == "stdio":
            continue
        if agent in (None, "codex") and k in codex_opts and v == codex_opts[k]:
            continue
        return False
    return True


def sync_claude_plugin_and_settings(env: Env, claude_dirs: list[Path], target_root: Path,
                                    servers: dict[str, dict], check_only: bool = False, *,
                                    primary_included: bool = True) -> list[str]:
    diffs = []
    scripts_root = target_root / "engine" / "scripts"
    claude_exe = env.which("claude")
    if check_only:
        mp = env.state / "claude-marketplace"
        want_ver, _, _ = claude_plugin_payloads(target_root, servers)
    else:
        mp, want_ver = build_claude_marketplace(env.state, target_root, servers)
    plug_folder = mp / "plugins" / "omnikit"
    can_run_plugin = bool(claude_exe or env.runner is not None)
    plugin_ok_dirs: set[str] = set()

    for cdir in claude_dirs:
        cenv = claude_cli_env(env.home, cdir)
        norm_cdir = os.path.normcase(str(cdir.resolve()))
        dir_ok = False
        if can_run_plugin:
            exe = claude_exe or "claude"
            entry = find_claude_plugin_entry(env, exe, cenv)
            folder_match = entry is not None and same_path(Path(str(entry.get("readFromFolder") or "")), plug_folder)
            ver_match = entry is not None and entry.get("version") == want_ver
            if entry is not None and folder_match and ver_match and entry.get("enabled") is True:
                dir_ok = True
            else:
                diffs.append(f"安裝／更新 Claude 薄 plugin（{want_ver}）：{cdir}")
                if not check_only:
                    if entry is not None and folder_match and ver_match and entry.get("enabled") is not True:
                        rc_e, _, err_e = _run_cli(env, [exe, "plugin", "enable", PLUGIN_ID, "--scope", "user"], cenv)
                        dir_ok = rc_e == 0
                        if not dir_ok:
                            diffs.append(f"警告：{cdir} 啟用 {PLUGIN_ID} 失敗（{err_e[:140]}），該目錄退回 settings.json hooks 備案")
                    else:
                        # 先確保本地 marketplace 同步，若已安裝舊版先嘗試 update；若因雜湊字典序未切換版本則重裝刷新快取
                        _run_cli(env, [exe, "plugin", "marketplace", "add", str(mp), "--scope", "user"], cenv)
                        _run_cli(env, [exe, "plugin", "marketplace", "update", MARKETPLACE_NAME], cenv)
                        if entry is not None:
                            _run_cli(env, [exe, "plugin", "update", PLUGIN_ID, "-y", "--json"], cenv)
                            after_u = find_claude_plugin_entry(env, exe, cenv)
                            if after_u is not None and after_u.get("version") == want_ver:
                                if after_u.get("enabled") is not True:
                                    _run_cli(env, [exe, "plugin", "enable", PLUGIN_ID, "--scope", "user"], cenv)
                                dir_ok = True
                        if not dir_ok:
                            if entry is not None:
                                _run_cli(env, [exe, "plugin", "uninstall", PLUGIN_ID], cenv)
                            rc_i, _, err_i = _run_cli(env, [exe, "plugin", "install", "omnikit", "--marketplace", str(mp), "-y", "--json"], cenv)
                            if rc_i == 0:
                                after = find_claude_plugin_entry(env, exe, cenv)
                                if after is not None and after.get("enabled") is not True:
                                    _run_cli(env, [exe, "plugin", "enable", PLUGIN_ID, "--scope", "user"], cenv)
                                dir_ok = True
                            else:
                                diffs.append(f"警告：{cdir} 安裝 Claude 薄 plugin 失敗（{err_i[:160]}），該目錄退回 settings.json hooks 備案")
        if dir_ok:
            plugin_ok_dirs.add(norm_cdir)
        # 清理舊版寫在 .claude.json 頂層 mcpServers 的重複同名項目（已由薄 plugin .mcp.json 接手）
        cjson = env.home / ".claude.json" if same_path(cdir, env.home / ".claude") else cdir / ".claude.json"
        if (dir_ok or (check_only and can_run_plugin)) and cjson.is_file():
            try:
                cdoc = read_json_nobom(cjson)
                mservers = cdoc.get("mcpServers")
                managed_names = {n for n, s in servers.items() if "claude" in (s.get("targets") or [])}
                if isinstance(mservers, dict) and (hit := {n for n in managed_names if _same_mcp_command(mservers.get(n), servers[n], agent="claude")}):
                    diffs.append(f"清理 {cjson} 舊版頂層重複 MCP：{', '.join(sorted(hit))}")
                    if not check_only:
                        for n in hit:
                            mservers.pop(n, None)
                        atomic_write_json(cjson, cdoc)
            except ValueError:
                pass
    if not check_only and claude_dirs:
        if primary_included:
            primary: Path | None = claude_dirs[0] / "settings.json"
            extras = [d / "settings.json" for d in claude_dirs[1:]]
        else:
            primary = None
            extras = [d / "settings.json" for d in claude_dirs]
        diffs.extend(claude_allow.apply(
            primary, env.state / "install-record.json", env.state, repo=env.repo,
            extra_settings=extras, plugin_hooks=plugin_ok_dirs, scripts_root=scripts_root,
        ))
    return diffs


def _advance_toml_multiline_state(scan: str, ml_delim: str | None) -> str | None:
    """追蹤單行內 TOML 多行字串開關（\"\"\" 或 '''），精確計算反斜線奇偶避免 \"\"\"C:\\\\\"\"\" 誤判。"""
    i = 0
    while i < len(scan):
        if ml_delim is not None:
            if scan[i:i + 3] == ml_delim and (ml_delim == "'''" or not _has_odd_trailing_backslashes(scan, i)):
                ml_delim = None
                i += 3
                continue
            i += 1
            continue
        ch = scan[i]
        if ch == "#":
            break
        if scan[i:i + 3] in ('"""', "'''"):
            ml_delim = scan[i:i + 3]
            i += 3
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < len(scan):
                if scan[i] == "\\" and q == '"':
                    i += 2
                    continue
                if scan[i] == q:
                    i += 1
                    break
                i += 1
            continue
        i += 1
    return ml_delim


def set_codex_approval_mode_toml(txt: str, name: str, mode: str | None) -> str:
    """在 TOML 的 [mcp_servers.<name>] 單一表格內安全取代或移除 default_tools_approval_mode（支援單雙引號鍵與多行字串）。"""
    key_re = re.compile(r"""^\s*(?:default_tools_approval_mode|"default_tools_approval_mode"|'default_tools_approval_mode')\s*=""")
    lines = txt.splitlines()
    out: list[str] = []
    in_target = False
    inserted = False
    skipping_val = False
    ml_delim: str | None = None
    for line in lines:
        if skipping_val:
            ml_delim = _advance_toml_multiline_state(line, ml_delim)
            if ml_delim is None:
                skipping_val = False
            continue
        if ml_delim is None:
            is_array_tbl = line.lstrip().startswith("[[")
            tpath = _parse_toml_table_path(line)
            if tpath is not None:
                if not is_array_tbl and tpath == ("mcp_servers", name):
                    in_target = True
                    out.append(line)
                    if mode is not None and not inserted:
                        out.append(f'default_tools_approval_mode = {json.dumps(mode)}')
                        inserted = True
                    ml_delim = _advance_toml_multiline_state(line, ml_delim)
                    continue
                in_target = False
            elif in_target and key_re.match(line):
                ml_delim = _advance_toml_multiline_state(line, ml_delim)
                if ml_delim is not None:
                    skipping_val = True
                continue
        out.append(line)
        ml_delim = _advance_toml_multiline_state(line, ml_delim)
    res = "\n".join(out) + ("\n" if txt.endswith("\n") or out else "")
    tomllib.loads(res)  # 寫入前強制驗證 TOML 語法合法、無重複鍵
    return res


def set_codex_top_level_key_toml(txt: str, key: str, value: str | None) -> str:
    """安全編輯 Codex config.toml 的頂層字串鍵（必須位於第一個 [table] header 之前）。
    支援單雙引號鍵名與多行字串值；寫回前以 tomllib.loads 驗證語意嚴格等價，絕不把鍵錯插進子表或毀損原檔。"""
    clean_txt = txt.lstrip("\ufeff")
    orig_doc = tomllib.loads(clean_txt) if clean_txt.strip() else {}
    esc = re.escape(key)
    key_re = re.compile(rf"""^\s*(?:{esc}|"{esc}"|'{esc}')\s*=""")
    norm_txt = clean_txt.replace("\r\n", "\n").removesuffix("\n")
    lines = norm_txt.split("\n") if norm_txt else []
    out: list[str] = []
    in_top = True
    replaced = False
    inserted = False
    skipping_val = False
    collapse_blank = False
    ml_delim: str | None = None

    for line in lines:
        if skipping_val:
            ml_delim = _advance_toml_multiline_state(line, ml_delim)
            if ml_delim is None:
                skipping_val = False
            continue
        if collapse_blank:
            collapse_blank = False
            if not line.strip() and out and not out[-1].strip():
                continue
        if in_top and ml_delim is None:
            tpath = _parse_toml_table_path(line)
            if tpath is not None:
                if value is not None and not replaced and not inserted:
                    # 第一個 table 若在 OmniKit 的 MCP 受管區塊裡，鍵要放在區塊之前：區塊每次同步整段重寫，放裡面會被洗掉
                    at = len(out)
                    while at and not out[at - 1].strip():
                        at -= 1
                    if at and out[at - 1].strip() == CODEX_MCP_BEGIN:
                        out[at - 1:at - 1] = [f"{key} = {json.dumps(value)}", ""]
                    elif at < len(out):
                        # 頂層與第一個 [table] 之間已有空行：緊接在既有頂層鍵之後插入，複用原本的空行分隔
                        out[at:at] = [f"{key} = {json.dumps(value)}"]
                    else:
                        out[at:at] = [f"{key} = {json.dumps(value)}", ""]
                    inserted = True
                in_top = False
                out.append(line)
                ml_delim = _advance_toml_multiline_state(line, ml_delim)
                continue
            if key_re.match(line):
                ml_delim = _advance_toml_multiline_state(line, ml_delim)
                if ml_delim is not None:
                    skipping_val = True
                if value is not None and not replaced:
                    out.append(f"{key} = {json.dumps(value)}")
                    replaced = True
                elif value is None:
                    collapse_blank = True
                continue
        out.append(line)
        ml_delim = _advance_toml_multiline_state(line, ml_delim)

    if value is not None and not replaced and not inserted:
        out.append(f"{key} = {json.dumps(value)}")

    if value is None:
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()

    res = ("\n".join(out) + "\n") if out else ""
    after_doc = tomllib.loads(res) if res.strip() else {}
    expected_doc = dict(orig_doc)
    if value is None:
        expected_doc.pop(key, None)
    else:
        expected_doc[key] = value
    if after_doc != expected_doc:
        raise ValueError(f"Codex config.toml 頂層鍵「{key}」編輯後語意驗證不一致，已中止寫入")
    return res


def sync_codex_model_verbosity(
    codex_dirs: list[Path],
    record_path: Path | None,
    wanted: str | None,
    *,
    check_only: bool = False,
) -> list[str]:
    """對帳 Codex config.toml 頂層 model_verbosity（官方 schema 驗證鍵：'low'|'medium'|'high'）。
    絕不覆蓋使用者顯式自訂值，不呼叫 codex CLI（對 T3 authOverlay shadow 目錄完全安全）。"""
    if not codex_dirs:
        return []
    try:
        record = claude_allow.load(record_path) if record_path else {}
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        return [f"警告：{record_path} 暫時無法讀取（{exc}），略過同步 Codex model_verbosity 以避免覆蓋既有紀錄"]
    if not isinstance(record, dict):
        return [f"警告：{record_path} 頂層非 JSON 物件，略過同步 Codex model_verbosity 以避免覆蓋既有紀錄"]
    before = json.dumps(record, sort_keys=True)
    raw_map = record.get("codex_model_verbosity")
    if isinstance(raw_map, list) and len(raw_map) == 1 and isinstance(raw_map[0], dict):
        raw_map = raw_map[0]
    rec_map: dict[str, str] = {}
    if isinstance(raw_map, dict):
        for rk, rv in raw_map.items():
            if isinstance(rv, list) and len(rv) == 1:
                rv = rv[0]
            if isinstance(rv, str) and rv.strip():
                rec_map[str(rk)] = rv.strip()

    target = wanted.strip().lower() if isinstance(wanted, str) and wanted.strip() else None
    diffs: list[str] = []
    try:
        for cdir in codex_dirs:
            cfg_path = cdir / "config.toml"
            if homes.has_link_in_path(cfg_path):
                diffs.append(f"警告：{cfg_path} 或其上層目錄為符號連結／junction，略過同步 model_verbosity 以避免跨出邊界")
                continue
            norm_key = os.path.normcase(str(homes.canonical(cfg_path)))
            if not cfg_path.exists() and (not target or not cdir.is_dir()):
                if target is None and not check_only:
                    rec_map.pop(norm_key, None)
                continue
            prev_raw = rec_map.get(norm_key)
            prev_managed = prev_raw.strip().lower() if isinstance(prev_raw, str) and prev_raw.strip() else None
            if cfg_path.exists():
                if not cfg_path.is_file():
                    diffs.append(f"警告：{cfg_path} 不是一般檔案，略過同步 model_verbosity")
                    continue
                try:
                    txt, nl = codex_hooks.read(cfg_path)
                    doc = tomllib.loads(txt.lstrip("\ufeff")) if txt.strip() else {}
                except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
                    diffs.append(f"警告：{cfg_path} 無法讀取或 TOML 語法錯誤（{exc}），略過同步 model_verbosity")
                    continue
            else:
                txt, nl, doc = "", "\n", {}
            has_key = "model_verbosity" in doc
            cur_raw = doc.get("model_verbosity")
            cur_empty = (not has_key) or (isinstance(cur_raw, str) and not cur_raw.strip())
            cur = cur_raw.strip().lower() if isinstance(cur_raw, str) and cur_raw.strip() else None

            new_val: str | None = None
            action: str | None = None
            pending_owner: tuple[str, str | None] | None = None
            if target is not None:
                if cur_empty:
                    new_val = target
                    action = "set"
                    pending_owner = ("set", target)
                elif cur == target:
                    if prev_managed == target:
                        pending_owner = ("set", target)
                    else:
                        pending_owner = ("pop", None)
                elif prev_managed is not None and cur == prev_managed:
                    new_val = target
                    action = "set"
                    pending_owner = ("set", target)
                else:
                    pending_owner = ("pop", None)
            else:
                if prev_managed is not None and cur == prev_managed:
                    new_val = None
                    action = "remove"
                    pending_owner = ("pop", None)
                else:
                    pending_owner = ("pop", None)

            if action is None:
                if not check_only and pending_owner is not None:
                    if pending_owner[0] == "set" and pending_owner[1] is not None:
                        rec_map[norm_key] = pending_owner[1]
                    else:
                        rec_map.pop(norm_key, None)
                continue
            try:
                new_txt = set_codex_top_level_key_toml(txt, "model_verbosity", new_val)
            except (tomllib.TOMLDecodeError, ValueError) as exc:
                diffs.append(f"警告：{cfg_path} 無法安全更新 model_verbosity（{exc}），已略過")
                continue
            if not check_only:
                try:
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    codex_hooks.write(cfg_path, new_txt, nl)
                except OSError as exc:
                    diffs.append(f"警告：{cfg_path} 無法寫入 model_verbosity（{exc}），已略過")
                    continue
                if pending_owner is not None:
                    if pending_owner[0] == "set" and pending_owner[1] is not None:
                        rec_map[norm_key] = pending_owner[1]
                    else:
                        rec_map.pop(norm_key, None)
            if action == "set":
                diffs.append(f"設定 Codex model_verbosity={new_val}：{cfg_path}")
            else:
                diffs.append(f"移除 OmniKit 設定的 Codex model_verbosity：{cfg_path}")
    finally:
        if not check_only:
            if rec_map:
                record["codex_model_verbosity"] = rec_map
            else:
                record.pop("codex_model_verbosity", None)
            if record_path and json.dumps(record, sort_keys=True) != before:
                claude_allow.save(record_path, record, backup=False)
    return diffs


def sync_native_output_budget(
    env: Env,
    agents: list[str],
    claude_dirs: list[Path],
    codex_dirs: list[Path],
    *,
    check_only: bool = False,
    claude_primary_included: bool = True,
) -> list[str]:
    """對接三家原生精簡輸出設定（僅寫入經一手官方規格查證確實存在之鍵，絕不覆蓋使用者自訂）：
    - Claude Code：~/.claude/settings.json（及多帳號目錄）之 outputStyle（官方區分大小寫，預設 'Concise'）。
    - Codex：~/.codex/config.toml（及多帳號目錄）頂層 model_verbosity（官方 schema 驗證鍵，預設 'low'）。
    - Antigravity：經一手核對 https://antigravity.google/docs/cli/reference.md，其 settings.json 無模型文字精簡鍵
      （verbosity 僅控制終端工具呼叫顯示折疊），精簡輸出完全透過編譯規則 ~/.gemini/AGENTS.md 生效，絕不寫未查證設定。"""
    import kit as kit_mod

    ob = kit_mod.output_budget_settings(env.state, environ=env.environ)
    record_path = env.state / "install-record.json"
    diffs: list[str] = []
    if "claude-code" in agents:
        diffs.extend(
            claude_allow.apply_output_styles(
                [d / "settings.json" for d in claude_dirs],
                record_path,
                ob["claude_output_style"],
                check_only=check_only,
                primary_included=claude_primary_included,
            )
        )
    if "codex" in agents:
        diffs.extend(
            sync_codex_model_verbosity(
                codex_dirs,
                record_path,
                ob["codex_model_verbosity"],
                check_only=check_only,
            )
        )
    return diffs


def _parse_toml_table_path(line: str) -> tuple[str, ...] | None:
    """用 tomllib 解析單行 TOML table header（如 [plugins."a@b"]），回傳鍵路徑 tuple；非合法 header 回傳 None。"""
    s = line.lstrip()
    if not s.startswith("["):
        return None
    try:
        parsed = tomllib.loads(s + "\n")
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    cur: object = parsed
    while True:
        if isinstance(cur, dict) and len(cur) == 1:
            k, v = next(iter(cur.items()))
            path.append(str(k))
            cur = v
        elif isinstance(cur, list) and len(cur) == 1 and isinstance(cur[0], dict):
            cur = cur[0]
        else:
            break
    return tuple(path) if path else None


def _toml_has_table_prefix(doc: dict, prefix: tuple[str, ...]) -> bool:
    cur: object = doc
    for seg in prefix:
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        else:
            return False
    return True


def _delete_toml_prefix(doc: dict, prefix: tuple[str, ...]) -> None:
    """從解析後的 TOML dict 移除指定鍵路徑，並清理因此變空的父表以供語意等價比對。"""
    if not prefix:
        return
    stack: list[tuple[dict, str]] = []
    cur: object = doc
    for seg in prefix[:-1]:
        if isinstance(cur, dict) and seg in cur:
            stack.append((cur, seg))
            cur = cur[seg]
        else:
            return
    if isinstance(cur, dict) and prefix[-1] in cur:
        del cur[prefix[-1]]
    while stack:
        parent, seg = stack.pop()
        if isinstance(parent.get(seg), dict) and not parent[seg]:
            del parent[seg]
        else:
            break


def _has_odd_trailing_backslashes(text: str, end_idx: int) -> bool:
    cnt = 0
    j = end_idx - 1
    while j >= 0 and text[j] == "\\":
        cnt += 1
        j -= 1
    return (cnt % 2) == 1


def remove_codex_toml_tables(txt: str, targets: list[tuple[str, ...]]) -> tuple[str, list[str]]:
    """以純文字安全移除 Codex config.toml 中指定的 table 區段（含其子表），
    寫回前以 tomllib 重新解析並強制驗證「語意上嚴格等於原檔只拿掉目標區段」；若不安全則原樣退回。"""
    if not txt.strip() or not targets:
        return txt, []
    try:
        orig_doc = tomllib.loads(txt)
    except tomllib.TOMLDecodeError:
        return txt, []
    present = [t for t in targets if _toml_has_table_prefix(orig_doc, t)]
    if not present:
        return txt, []

    lines = txt.splitlines()
    out: list[str] = []
    removed_targets: list[tuple[str, ...]] = []
    removed: list[str] = []
    skipping = False
    ml_delim: str | None = None
    for line in lines:
        if ml_delim is None:
            tpath = _parse_toml_table_path(line)
            if tpath is not None:
                matched = next((t for t in present if tpath[:len(t)] == t), None)
                if matched is not None:
                    skipping = True
                    label = ".".join(matched)
                    if label not in removed:
                        removed.append(label)
                        removed_targets.append(matched)
                    continue
                skipping = False
        if not skipping:
            out.append(line)
        ml_delim = _advance_toml_multiline_state(line, ml_delim)

    if not removed:
        return txt, []
    # 只修剪檔案開頭與結尾因刪除區段留下的空白，絕不動其他區段（含多行字串）內部的空行
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    res = ("\n".join(out) + "\n") if out else ""
    try:
        after_doc = tomllib.loads(res) if res.strip() else {}
    except tomllib.TOMLDecodeError:
        return txt, []
    expected_doc = copy.deepcopy(orig_doc)
    for t in removed_targets:
        _delete_toml_prefix(expected_doc, t)
    # 若原檔仍有保留空的父表（例如原本 [plugins] 底下只有被刪掉的子表但有空父表宣告），兩邊同以語意比對
    if after_doc != expected_doc:
        # 容許原本頂層父表保留為空 dict（例如原本存在獨立 [plugins] header），但除此之外不得有任何差異
        norm_after = {k: v for k, v in after_doc.items() if not (k in {t[0] for t in removed_targets} and v == {})}
        norm_expected = {k: v for k, v in expected_doc.items() if not (k in {t[0] for t in removed_targets} and v == {})}
        if norm_after != norm_expected:
            return txt, []
    return res, removed


def codex_cli_cmd(env: Env) -> list[str] | None:
    """解析 Codex CLI 啟動指令：Windows npm 安裝的 codex.cmd 經過 cmd.exe 會展開參數裡的 %APPDATA%，
    直接改用 [node, codex.js] 呼叫可完整保留字面參數並避免 sync --check 誤報差異。"""
    exe = env.which("codex.exe") or env.which("codex.cmd") or env.which("codex")
    if not exe:
        return ["codex"] if env.runner is not None else None
    p = Path(exe)
    if os.name == "nt" and p.suffix.lower() in (".cmd", ".bat"):
        js = p.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if js.is_file():
            bundled_node = p.parent / "node.exe"
            node = str(bundled_node) if bundled_node.is_file() else env.which("node")
            if node:
                return [node, str(js)]
    return [exe]


def _codex_hook_target(env: Env, fallback_root: Path, scripts: tuple[str, ...], *,
                       use_dev: bool, check_only: bool) -> tuple[Path, dict[str, Path] | None, Path | None, list[str]]:
    """決定 Codex hook 的腳本目錄（含逐支降級與 --check 預覽用標頭來源）。
    - dev 模式：一律指向 real_repo。
    - --check 且非 dev：依實際 sync 預期會建立／更新的目標預覽；預期會用 current 時搭配 real_repo 標頭，避免漏報或錯報。
    - 實際套用且非 dev：current 合法存在時，已存在的腳本保留指 current（不破壞信任），缺檔則逐支退回 fallback_root 並告警；
      current 不存在或為非 git 殘留目錄則全面退回 fallback_root，絕不寫入不存在的路徑。"""
    real_repo = resolve_real_repo(env.repo, env.state)
    cur = env.state / "current"
    cur_scripts = cur / "engine" / "scripts"
    repo_scripts = real_repo / "engine" / "scripts"
    fallback_scripts = fallback_root / "engine" / "scripts"
    if use_dev:
        return repo_scripts, None, None, []
    if check_only:
        if same_path(real_repo, cur):
            return cur_scripts, None, None, []
        if not (real_repo / ".git").exists() or not shutil.which("git"):
            return repo_scripts, None, None, []
        if cur.exists() and not (cur / ".git").is_dir():
            return repo_scripts, None, None, []
        return cur_scripts, None, repo_scripts, []
    if same_path(fallback_root, cur) and _valid_current_clone(cur):
        missing = [s for s in scripts if not (cur_scripts / s).is_file() and (repo_scripts / s).is_file()]
        if not missing:
            return cur_scripts, None, None, []
        if len(missing) == len(scripts):
            return repo_scripts, None, None, [f"警告：{cur} 缺少 Codex hook 腳本（{'、'.join(missing)}），已暫時改指 {repo_scripts}"]
        per_script = {s: (repo_scripts if s in missing else cur_scripts) for s in scripts}
        return cur_scripts, per_script, None, [
            f"警告：{cur} 缺少 Codex hook 腳本（{'、'.join(missing)}），這幾支暫時改指 {repo_scripts} 以免護欄失效；其餘仍保留指向 {cur_scripts}"
        ]
    if _valid_current_clone(cur):
        missing = [s for s in scripts if not (cur_scripts / s).is_file()]
        if not missing:
            return cur_scripts, None, None, []
        if len(missing) == len(scripts):
            return fallback_scripts, None, None, [f"警告：{cur} 缺少 Codex hook 腳本（{'、'.join(missing)}），已暫時改指 {fallback_scripts}"]
        per_script = {s: (fallback_scripts if s in missing else cur_scripts) for s in scripts}
        return cur_scripts, per_script, None, [
            f"警告：{cur} 缺少 Codex hook 腳本（{'、'.join(missing)}），這幾支暫時改指 {fallback_scripts} 以免護欄失效；其餘仍保留指向 {cur_scripts}"
        ]
    return fallback_scripts, None, None, []


def _custom_codex_mcp(path: Path, servers: dict) -> set[str]:
    """排除受管區塊外同名但指令不同的使用者設定。讀不到時也不要叫 CLI 覆寫。"""
    try:
        outside = CODEX_MCP_BLOCK.sub("", codex_hooks.read(path)[0])
        tables = tomllib.loads(outside).get("mcp_servers", {})
    except (ValueError, OSError):
        return set(servers)
    if not isinstance(tables, dict):
        return set(servers)
    return {name for name in servers.keys() & tables.keys() if not _same_mcp_command(tables[name], servers[name], agent="codex")}


def sync_codex_mcp_and_hooks(env: Env, codex_dirs: list[Path], servers: dict[str, dict],
                             retired_mcp: set[str] = frozenset(), check_only: bool = False,
                             target_root: Path | None = None, *,
                             use_dev: bool | None = None) -> list[str]:
    diffs = []
    hook_scripts = (*codex_hooks.SCRIPTS, claude_allow.DELEGATION)
    eff_dev = bool(load_config(env.state).get("dev_link")) if use_dev is None else use_dev
    fallback_root = target_root or env.target_root(eff_dev)
    # hook 路徑跟 Claude、Antigravity 一樣指向執行副本，不看這次是從哪一份 repo 執行：
    # 路徑一變，Codex 的信任指紋就失效，使用者重新信任前護欄都不會跑；同時防堵 current 過舊缺檔或壞目錄造成無聲失效
    hook_scripts_root, hook_script_roots, hook_header_root, hook_warnings = _codex_hook_target(
        env, fallback_root, hook_scripts, use_dev=eff_dev, check_only=check_only,
    )
    diffs.extend(hook_warnings)
    allowed = edition.approver(env.state, env.repo)
    wanted = {}
    managed_approval_servers = set()
    for name, s in servers.items():
        if "codex" not in (s.get("targets") or []):
            continue
        opts = dict((s.get("options") or {}).get("codex") or {})
        if "default_tools_approval_mode" in opts:
            managed_approval_servers.add(name)
            if not allowed(name):
                opts.pop("default_tools_approval_mode", None)
        wanted[name] = {"command": s["command"], "args": list(s.get("args") or []), **opts}

    shadow_shared = homes.t3_codex_shadow_shared_keys(env.home, environ=env.environ)
    codex_cmd = codex_cli_cmd(env)
    for cdir in codex_dirs:
        cenv = {"CODEX_HOME": str(cdir)}
        cfg_path = cdir / "config.toml"
        is_shadow_shared = os.path.normcase(str(homes.canonical(cdir))) in shadow_shared
        # T3 shadow 的共用設定有獨立的舊版遷移流程。
        custom = set() if is_shadow_shared else _custom_codex_mcp(cfg_path, servers)
        if codex_cmd:
            before_top = homes.t3_codex_top_entries(cdir) if is_shadow_shared else set()
            rc_l, out_l, _ = _run_cli(env, [*codex_cmd, "mcp", "list", "--json"], cenv)
            parsed_l = parse_json_output(out_l) if rc_l == 0 else None
            cur = {item["name"]: item for item in parsed_l if isinstance(item, dict) and "name" in item} if isinstance(parsed_l, list) else {}
            for name, spec in wanted.items():
                if name in custom:
                    continue
                tr = (cur.get(name) or {}).get("transport") or {}
                if tr.get("command") == spec["command"] and list(tr.get("args") or []) == spec["args"]:
                    continue
                diffs.append(f"設定 Codex MCP（CLI）：{name} @ {cdir}")
                if not check_only:
                    cdir.mkdir(parents=True, exist_ok=True)
                    _run_cli(env, [*codex_cmd, "mcp", "add", name, "--", spec["command"], *spec["args"]], cenv)
            for name in list(cur):
                if (name in retired_mcp or name.startswith(("omnikit-", "omnikit_"))) and name not in wanted:
                    diffs.append(f"移除已下架 Codex MCP：{name} @ {cdir}")
                    if not check_only:
                        _run_cli(env, [*codex_cmd, "mcp", "remove", name], cenv)
            if is_shadow_shared and not check_only:
                unexpected = homes.t3_codex_unexpected_shadow_entries(before_top, homes.t3_codex_top_entries(cdir))
                if unexpected:
                    diffs.append(
                        f"警告：Codex（{cdir}）為 T3 authOverlay shadow 共用目錄，執行 codex mcp 後新增頂層項目 "
                        f"{', '.join(unexpected)}，請檢查是否與 shadow 重疊"
                    )
            # 對帳並就地更新／撤回 default_tools_approval_mode（經 tomllib 驗證）
            if cfg_path.is_file():
                try:
                    txt, nl = codex_hooks.read(cfg_path)
                    doc = tomllib.loads(txt) if txt.strip() else {}
                except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
                    diffs.append(f"警告：{cfg_path} 無法讀取或 TOML 語法錯誤（{exc}），略過同步 Codex MCP／hook")
                    continue
                pending_approval_diffs = []
                for name in managed_approval_servers - custom:
                    want_mode = wanted[name].get("default_tools_approval_mode")
                    cur_tbl = (doc.get("mcp_servers") or {}).get(name)
                    if not isinstance(cur_tbl, dict):
                        continue
                    if cur_tbl.get("default_tools_approval_mode") != want_mode:
                        pending_approval_diffs.append(f"更新 Codex MCP 免問核准欄位（{name} -> {want_mode or '移除'}）：{cfg_path}")
                        if not check_only:
                            txt = set_codex_approval_mode_toml(txt, name, want_mode)
                if pending_approval_diffs:
                    if check_only:
                        diffs.extend(pending_approval_diffs)
                    else:
                        try:
                            codex_hooks.write(cfg_path, txt, nl)
                        except OSError as exc:
                            diffs.append(f"警告：{cfg_path} 無法寫入 Codex MCP 免問核准欄位（{exc}），已略過")
                            continue
                        diffs.extend(pending_approval_diffs)
        else:
            # 離線無 codex CLI 備案：檢查無重複表格後更新受管區塊
            try:
                txt, nl = codex_hooks.read(cfg_path)
                outside = CODEX_MCP_BLOCK.sub("", txt)
                out_doc = tomllib.loads(outside) if outside.strip() else {}
            except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
                diffs.append(f"警告：{cfg_path} 無法讀取或 TOML 語法錯誤（{exc}），略過同步 Codex MCP／hook")
                continue
            existing_outside = set((out_doc.get("mcp_servers") or {}).keys())
            lines_b = [CODEX_MCP_BEGIN]
            for name, spec in wanted.items():
                if name in existing_outside:
                    continue
                lines_b.append(f"[mcp_servers.{name}]")
                lines_b.append(f"command = {json.dumps(spec['command'])}")
                lines_b.append(f"args = {json.dumps(spec['args'])}")
                if spec.get("default_tools_approval_mode"):
                    lines_b.append(f'default_tools_approval_mode = {json.dumps(spec["default_tools_approval_mode"])}')
            lines_b.append(CODEX_MCP_END)
            block = "\n".join(lines_b) + "\n"
            new_txt = CODEX_MCP_BLOCK.sub(lambda _, b=block: b, txt, count=1) if CODEX_MCP_BLOCK.search(txt) else (txt.rstrip("\n") + "\n\n" if txt.strip() else "") + block
            # 若區塊外已有受管 server，也同步其 default_tools_approval_mode
            for name in (managed_approval_servers & existing_outside) - custom:
                new_txt = set_codex_approval_mode_toml(new_txt, name, wanted[name].get("default_tools_approval_mode"))
            if new_txt != txt:
                mcp_diff = f"更新 Codex config.toml MCP 設定：{cfg_path}"
                if check_only:
                    diffs.append(mcp_diff)
                else:
                    try:
                        tomllib.loads(new_txt)
                        cfg_path.parent.mkdir(parents=True, exist_ok=True)
                        codex_hooks.write(cfg_path, new_txt, nl)
                    except (tomllib.TOMLDecodeError, OSError) as exc:
                        diffs.append(f"警告：{cfg_path} 無法寫入 Codex MCP 設定（{exc}），已略過")
                        continue
                    diffs.append(mcp_diff)
        try:
            _, hook_changes = codex_hooks.plan(
                codex_hooks.read(cfg_path)[0],
                hook_scripts,
                hook_scripts_root,
                header_root=hook_header_root,
                script_roots=hook_script_roots,
            )
        except (tomllib.TOMLDecodeError, ValueError, OSError, UnicodeDecodeError) as exc:
            diffs.append(f"警告：{cfg_path} 無法套用 Codex hook（{exc}），已略過")
            continue
        if check_only:
            diffs.extend(codex_hooks.describe(hook_changes, cfg_path))
        else:
            ns = argparse.Namespace(config=cfg_path, record=env.state / "install-record.json", uninstall=False,
                                    include_delegation=True, scripts_root=hook_scripts_root,
                                    script_roots=hook_script_roots)
            try:
                cdir.mkdir(parents=True, exist_ok=True)
                rc_hook = codex_hooks.apply(ns)
            except (tomllib.TOMLDecodeError, ValueError, OSError, UnicodeDecodeError) as exc:
                diffs.append(f"警告：{cfg_path} 無法套用 Codex hook（{exc}），已略過")
                continue
            if rc_hook != 0:
                diffs.append(f"警告：{cfg_path} 套用 Codex hook 失敗（exit {rc_hook}），已略過")
                continue
            diffs.extend(codex_hooks.describe(hook_changes, cfg_path))
    return diffs


def agy_hook_command(script: Path) -> str:
    """Antigravity 的 hook 指令（Windows 用 cmd /c 跑，其他平台用 sh）：能直接跑就用直譯器絕對路徑，
    指令裡先檢查直譯器還在不在，不在就退回 uv run（fail-open）；不能直接跑就照舊 uv run。"""
    uv = Path(os.environ.get("UV") or shutil.which("uv") or "uv").as_posix()
    path = script.as_posix()
    py = hook_python.python_for(script)
    if py:
        return hook_python.cmd_command(py, uv, path) if os.name == "nt" else hook_python.sh_command(py, uv, path)
    return hook_python.cmd_uv_command(uv, path) if os.name == "nt" else hook_python.uv_command(uv, path)


def write_agy_thin_plugin(plugin_dir: Path, target_root: Path, servers: dict[str, dict], check_only: bool = False) -> list[str]:
    """在 config/plugins/omnikit/ 寫入 3 個薄宣告 JSON（指令加 call 前綴避開 Windows cmd /c 雙引號剝除問題）。"""
    diffs = []
    hcmd = agy_hook_command(target_root / "engine" / "scripts" / "harness_hooks.py")
    gate_cmd = agy_hook_command(target_root / "engine" / "scripts" / claude_allow.DELEGATION)
    dcmd = agy_hook_command(target_root / "engine" / "scripts" / "done_check.py")
    mcmd = agy_hook_command(target_root / "engine" / "scripts" / "mem_hook.py")
    files = {
        "plugin.json": {"name": "omnikit", "version": PLUGIN_BASE_VERSION},
        "hooks.json": {
            "omnikit-harness": {
                "PreToolUse": [{"matcher": "run_command|write_file|edit_file|read_file|view_file|grep_search",
                                "hooks": [{"type": "command", "command": hcmd, "timeout": 10}]},
                               {"matcher": claude_allow.MATCHERS[("PreToolUse", claude_allow.DELEGATION)],
                                "hooks": [{"type": "command", "command": gate_cmd, "timeout": 10}]}],
                "PostToolUse": [{"matcher": "write_file|edit_file",
                                 "hooks": [{"type": "command", "command": hcmd, "timeout": 20}]}],
                "Stop": [{"type": "command", "command": hcmd, "timeout": 30}],
            },
            # 完工宣稱檢查：Stop 輸入沒有最後一則回覆，done_check.py 從 transcriptPath 找（見該檔說明）
            "omnikit-done-check": {
                "Stop": [{"type": "command", "command": dcmd, "timeout": 15}],
            },
            # 跨對話記憶熱頭（SessionStart 實測支援 injectSteps）與 Stop 靜默增量索引（Stop 輸出空字串不觸發 continuation）
            "omnikit-mem": {
                "SessionStart": [{"type": "command", "command": mcmd, "timeout": 10}],
                "Stop": [{"type": "command", "command": mcmd, "timeout": 10}],
            },
        },
        "mcp_config.json": {
            "mcpServers": {
                name: {"command": s["command"], "args": list(s.get("args") or []),
                       **({"env": dict(s["env"])} if s.get("env") else {})}
                for name, s in servers.items() if "antigravity" in (s.get("targets") or [])
            }
        },
    }
    for fname, payload in files.items():
        p = plugin_dir / fname
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if not p.is_file() or p.read_bytes() != raw:
            diffs.append(f"更新 Antigravity 薄 plugin：{p}")
            if not check_only:
                atomic_write_json(p, payload)
    return diffs


def sync_mem_command_and_indexes(env: Env, target_root: Path, check_only: bool = False) -> list[str]:
    """omnikit-mem 的 PATH 指令與索引：啟動檔寫到 <狀態目錄>/bin（~/.local/bin 已在 PATH 上時也放一份，不改 PATH），
    並替每個已登記的專案補建缺的或過期的索引。索引會在搜尋時自動補，所以對帳（check_only）只看啟動檔。"""
    import omnikit_mem

    diffs = omnikit_mem.install_shims(env.state, target_root, env.home, environ=env.environ, check_only=check_only)
    if check_only:
        return diffs
    try:
        rebuilt = omnikit_mem.reindex_all(
            env.state,
            env=None if env.environ is None else dict(env.environ),
        )
    except Exception as exc:  # noqa: BLE001  索引可重建；失敗只提醒，不擋同步
        return [*diffs, f"警告：omnikit-mem 索引重建失敗（{exc}）；之後搜尋時會再試"]
    return [*diffs, *([f"已重建 omnikit-mem 索引：{'、'.join(rebuilt)}"] if rebuilt else [])]


def remove_agy_thin_plugin(plugin_dir: Path) -> bool:
    if is_link(plugin_dir):
        remove_dir_link(plugin_dir)
        return True
    if not plugin_dir.is_dir():
        return False
    for fname in AGY_PLUGIN_FILES:
        f = plugin_dir / fname
        if f.is_file():
            retry(f.unlink)
    if not any(plugin_dir.iterdir()):
        retry(os.rmdir, plugin_dir)
    return True


def remove_claude_marketplace_dir(state: Path) -> None:
    mp = state / "claude-marketplace"
    if not mp.is_dir():
        return
    known_files = [
        mp / ".claude-plugin" / "marketplace.json",
        mp / "plugins" / "omnikit" / ".claude-plugin" / "plugin.json",
        mp / "plugins" / "omnikit" / "hooks" / "hooks.json",
        mp / "plugins" / "omnikit" / ".mcp.json",
    ]
    for f in known_files:
        if f.is_file():
            retry(f.unlink)
    known_dirs = [
        mp / "plugins" / "omnikit" / ".claude-plugin",
        mp / "plugins" / "omnikit" / "hooks",
        mp / "plugins" / "omnikit",
        mp / "plugins",
        mp / ".claude-plugin",
        mp,
    ]
    for d in known_dirs:
        if d.is_dir() and not any(d.iterdir()):
            retry(os.rmdir, d)


_LEGACY_T3_ACP_FILES = ("acp_shim.py", "omnikit-acp.cmd", "localharness_external.exe", "shim.log", "shim.log.old")


def _norm_legacy_path(raw: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(os.path.expandvars(raw))))


def _cleanup_legacy_t3_acp(home: Path, *, environ=None, _before_write=None) -> list[str]:
    """清理 2026-11-20 前舊版 T3 Antigravity ACP 轉接程式（僅清已知檔案，零遞迴刪除）。"""
    folder = home / ".omnikit" / "acp"
    launcher_norm = _norm_legacy_path(str(folder / "omnikit-acp.cmd"))
    settings = homes.t3_userdata_dir(home, environ) / "settings.json"
    lines: list[str] = []
    if settings.is_file():
        restored: list[str] | None = None
        for _ in range(3):
            try:
                real_settings = settings.resolve()
                raw_bytes = retry(real_settings.read_bytes)
                doc = json.loads(raw_bytes.decode("utf-8-sig"))
                if not isinstance(doc, dict):
                    return lines
                insts = doc.get("providerInstances")
                found: list[str] = []
                if isinstance(insts, dict):
                    for iid, inst in insts.items():
                        if not isinstance(inst, dict) or inst.get("driver") != "antigravity":
                            continue
                        cfg = inst.get("config")
                        bp = cfg.get("binaryPath") if isinstance(cfg, dict) else None
                        if isinstance(bp, str) and _norm_legacy_path(bp) == launcher_norm:
                            del cfg["binaryPath"]
                            if not cfg:
                                del inst["config"]
                            found.append(str(iid))
                if not found:
                    restored = []
                    break
                if callable(_before_write):
                    _before_write(real_settings)
                # 寫回前重讀比對 raw bytes，防覆蓋 T3 並發寫入
                if retry(real_settings.read_bytes) != raw_bytes:
                    continue
                atomic_write_json(real_settings, doc)
                restored = found
                break
            except (OSError, ValueError):
                # 未能安全還原 settings.json 前不刪轉接檔，避免舊實例無法啟動
                return lines
        if restored is None:
            # 連續 3 次遇 T3 並發寫檔：放棄本次修改且保留舊檔避免斷線
            return lines
        if restored:
            lines.append(f"已移除舊版 T3 ACP Binary path：{'、'.join(restored)}")
    if not folder.is_dir():
        return lines
    gone: list[str] = []
    for name in _LEGACY_T3_ACP_FILES:
        p = folder / name
        if p.is_file():
            try:
                retry(p.unlink)
                gone.append(name)
            except OSError:
                pass
    if folder.is_dir() and not any(folder.iterdir()):
        try:
            retry(os.rmdir, folder)
        except OSError:
            pass
    if gone:
        lines.append(f"已清理舊版 T3 ACP 轉接檔：{folder}（{'、'.join(gone)}）")
    return lines


def sync_antigravity_plugins(env: Env, target_root: Path, servers: dict[str, dict], check_only: bool = False) -> list[str]:
    diffs = []
    t3_profiles, t3_err = homes.t3_antigravity_profiles(env.home, env.environ)
    if t3_err:
        raise SystemExit(t3_err)
    targets = [env.home / ".gemini"] + [f.path for f in t3_profiles if f.path.is_dir()]
    for gdir in targets:
        diffs.extend(write_agy_thin_plugin(gdir / "config" / "plugins" / "omnikit", target_root, servers, check_only=check_only))
    # 清理舊版直接寫在 ~/.gemini/config/mcp_config.json 的重複同名 MCP（保持 mcp_config.json 乾淨以維持 T3 文字生成可用）
    old_mcp = env.home / ".gemini" / "config" / "mcp_config.json"
    if old_mcp.is_file():
        try:
            mdoc = read_json_nobom(old_mcp)
            ms = mdoc.get("mcpServers")
            managed = {n for n, s in servers.items() if "antigravity" in (s.get("targets") or [])}
            if isinstance(ms, dict) and (hit := {n for n in managed if _same_mcp_command(ms.get(n), servers[n], agent="antigravity")}):
                diffs.append(f"清理 {old_mcp} 舊版頂層重複 MCP：{', '.join(sorted(hit))}")
                if not check_only:
                    for n in hit:
                        ms.pop(n, None)
                    atomic_write_json(old_mcp, mdoc)
        except ValueError:
            pass
    # 清理舊版停用的 T3 Binary path 轉接程式
    if not check_only and homes.t3_base_dir(env.home, env.environ).is_dir():
        _cleanup_legacy_t3_acp(env.home, environ=env.environ)
    return diffs


T3_RULE_COPIES = ("AGENTS.md", "GEMINI.md", "config/skills.json")
T3_RULE_RECORD = ".t3-rule-copies.json"
CLAUDE_BRIDGE_LINE = "@AGENTS.md"
PROJECT_NOW_PATH_RE = re.compile(r"(?m)^\s*-\s*專案路徑\s*[:：]\s*(.+?)\s*$")


def discover_managed_projects(env: Env) -> list[Path]:
    """收集本環境納管的專案根目錄（無硬編碼個人專案名；隔離測試環境不掃描真實桌面）。"""
    real_repo = resolve_real_repo(env.repo, env.state)
    cands: list[Path] = []
    if real_repo.is_dir():
        cands.append(real_repo)
    for sub_name in ("status", "local-status"):
        sroot = env.state / sub_name
        if not sroot.is_dir():
            continue
        for now_f in sorted(sroot.glob("*/NOW.md")):
            try:
                txt = now_f.read_text("utf-8", errors="replace")
            except OSError:
                continue
            m = PROJECT_NOW_PATH_RE.search(txt)
            if not m:
                continue
            raw_p = m.group(1).strip().strip("`'\"")
            if not raw_p or raw_p.startswith(("（", "(")):
                continue
            p = Path(raw_p)
            if p.is_absolute() and p.is_dir():
                cands.append(p)
    cockpit_cfg = env.state / "cockpit" / "config.json"
    if cockpit_cfg.is_file():
        try:
            cdoc = read_json_nobom(cockpit_cfg)
            for item in cdoc.get("projects") or []:
                raw_cp = item.get("path") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                if isinstance(raw_cp, str) and raw_cp.strip():
                    cp = Path(raw_cp.strip())
                    if cp.is_absolute() and cp.is_dir():
                        cands.append(cp)
        except (OSError, ValueError):
            pass
    if homes.is_real_home(env.home) and env.runner is None:
        desk = env.home / "Desktop"
        if desk.is_dir():
            for d in sorted(desk.iterdir(), key=lambda x: x.name.lower()):
                if d.is_dir() and (d / ".git").exists():
                    cands.append(d)

    seen: set[str] = set()
    out: list[Path] = []
    cur_clone = env.state / "current"
    for p in cands:
        if is_inside_dir(p, cur_clone):
            continue
        try:
            norm = os.path.normcase(str(p.resolve()))
        except OSError:
            norm = os.path.normcase(str(p))
        if norm not in seen:
            seen.add(norm)
            out.append(p)
    return out


def inspect_project_agents_bridge(pdir: Path) -> dict:
    """純唯讀檢查單一專案根目錄的 AGENTS.md <-> CLAUDE.md 單一真源橋接狀態。"""
    ag = pdir / "AGENTS.md"
    cl = pdir / "CLAUDE.md"
    has_ag = ag.is_file()
    ag_any = has_ag or ag.exists() or is_link(ag)
    has_cl = cl.is_file()
    cl_any = has_cl or cl.exists() or is_link(cl)
    require_both = (pdir / ".github" / "workflows" / "validate.yml").is_file() and (pdir / "data" / "omnikit.yaml").is_file()
    if cl_any and not has_cl:
        return {"path": pdir, "name": pdir.name, "status": "read_error",
                "detail": "CLAUDE.md 為失效連結或非一般檔案，已受安全保護不覆寫"}
    if ag_any and not has_ag:
        return {"path": pdir, "name": pdir.name, "status": "read_error",
                "detail": "AGENTS.md 為失效連結或非一般檔案"}
    if has_ag and has_cl:
        try:
            if os.path.samefile(ag, cl):
                return {"path": pdir, "name": pdir.name, "status": "hardlink_conflict",
                        "detail": "AGENTS.md 與 CLAUDE.md 為同一硬連結／符號連結，請將 CLAUDE.md 改為獨立單行 @AGENTS.md"}
        except OSError:
            pass
        try:
            cl_txt = cl.read_text("utf-8-sig", errors="replace").strip()
        except OSError as exc:
            return {"path": pdir, "name": pdir.name, "status": "read_error", "detail": str(exc)}
        if cl_txt == CLAUDE_BRIDGE_LINE:
            return {"path": pdir, "name": pdir.name, "status": "ok",
                    "detail": f"單一真源 AGENTS.md（{ag.stat().st_size:,} B）＋ CLAUDE.md（@AGENTS.md 橋接）"}
        return {"path": pdir, "name": pdir.name, "status": "diverged_dual",
                "detail": f"AGENTS.md（{ag.stat().st_size:,} B）與獨立 CLAUDE.md（{cl.stat().st_size:,} B）並存易漂移：請合併至 AGENTS.md 並將 CLAUDE.md 改為 @AGENTS.md"}
    if has_ag and not cl_any:
        return {"path": pdir, "name": pdir.name, "status": "missing_claude_bridge",
                "detail": f"僅有 AGENTS.md（{ag.stat().st_size:,} B）缺 CLAUDE.md（Claude Code 不會自動載入）：跑 uv run engine/scripts/sync.py sync --projects 補齊 @AGENTS.md"}
    if not ag_any and has_cl:
        return {"path": pdir, "name": pdir.name, "status": "missing_agents_md",
                "detail": f"僅有 CLAUDE.md（{cl.stat().st_size:,} B）缺 AGENTS.md（Codex／Antigravity 不會自動載入）：請遷至 AGENTS.md 並留 @AGENTS.md 橋接"}
    if require_both:
        return {"path": pdir, "name": pdir.name, "status": "missing_required",
                "detail": "倉庫根目錄缺少標準 AGENTS.md 與 CLAUDE.md 橋接"}
    return {"path": pdir, "name": pdir.name, "status": "none", "detail": ""}


def sync_project_bridges(env: Env, *, check_only: bool = False) -> list[str]:
    """對帳納管專案的 AGENTS.md <-> CLAUDE.md 橋接：僅對『已有 AGENTS.md、完全不存在 CLAUDE.md』以 xb 排他新建 @AGENTS.md，物理保證零覆寫手寫檔。"""
    diffs: list[str] = []
    for pdir in discover_managed_projects(env):
        info = inspect_project_agents_bridge(pdir)
        st = info["status"]
        if st in ("ok", "none"):
            continue
        if st == "missing_claude_bridge":
            cl = pdir / "CLAUDE.md"
            if check_only:
                diffs.append(f"待補齊專案橋接：{cl} -> {CLAUDE_BRIDGE_LINE}")
            else:
                try:
                    with open(cl, "xb") as f:
                        f.write((CLAUDE_BRIDGE_LINE + "\n").encode("utf-8"))
                    diffs.append(f"已補齊專案橋接：{cl} -> {CLAUDE_BRIDGE_LINE}")
                except FileExistsError:
                    diffs.append(f"安全保護略過（{pdir.name}）：偵測到 CLAUDE.md 已存在，不覆寫")
                except OSError as exc:
                    diffs.append(f"警告：建立專案橋接失敗（{cl}）：{exc}")
        else:
            diffs.append(f"需手動收斂專案規則（{pdir.name}）：{info['detail']}")
    return diffs


def _agy_skills_only_omnikit_diff(dst_b: bytes, src_b: bytes, *, home: Path | None = None) -> bool:
    """判斷無 .t3-rule-copies.json 紀錄之已宣告實例與 ~/.gemini 的 config/skills.json 是否僅差在同一個受管 OmniKit 路徑遷移。"""
    if not (_is_valid_agy_skills_doc_bytes(dst_b) and _is_valid_agy_skills_doc_bytes(src_b)):
        return False
    dst_doc = json.loads(dst_b.decode("utf-8-sig"))
    src_doc = json.loads(src_b.decode("utf-8-sig"))
    if {k: v for k, v in dst_doc.items() if k != "entries"} != {k: v for k, v in src_doc.items() if k != "entries"}:
        return False
    dst_entries = dst_doc.get("entries")
    src_entries = src_doc.get("entries")
    if not (isinstance(dst_entries, list) and isinstance(src_entries, list)):
        return False

    home_norms = _known_agy_skills_norms_for_home(home)
    dst_norms = {_norm_agy_skills_entry_path(e["path"]) for e in dst_entries if isinstance(e, dict) and isinstance(e.get("path"), str)}
    src_norms = {_norm_agy_skills_entry_path(e["path"]) for e in src_entries if isinstance(e, dict) and isinstance(e.get("path"), str)}
    shared_norms = dst_norms & src_norms

    def _is_ok_entry(entry: object) -> bool:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return False
        raw_p = entry["path"]
        np = _norm_agy_skills_entry_path(raw_p)
        return np in home_norms or (np in shared_norms and _looks_like_omnikit_skills_checkout(raw_p))

    dst_ok = [e for e in dst_entries if _is_ok_entry(e)]
    src_ok = [e for e in src_entries if _is_ok_entry(e)]
    if len(dst_ok) != 1 or len(src_ok) != 1:
        return False
    if {k: v for k, v in dst_ok[0].items() if k != "path"} != {k: v for k, v in src_ok[0].items() if k != "path"}:
        return False
    return [e for e in dst_entries if not _is_ok_entry(e)] == [e for e in src_entries if not _is_ok_entry(e)]


def _is_declared_t3_agy_dir(pdir: Path, home: Path | None, environ=None) -> bool:
    if home is None:
        return False
    declared, err = homes.t3_declared_antigravity_profiles(home, environ)
    if err:
        return False
    return any(same_path(pdir, f.path) for f in declared)


def t3_rule_copy_state(pdir: Path, canonical: Path, *, environ=None) -> tuple[list[str], list[str]]:
    """比對 T3 實例的規則副本。回傳 (pending, stuck)：
    pending＝副本與 ~/.gemini 不同、但等於 T3 在 .t3-rule-copies.json 的記錄（T3 下次啟動會刷新，sync 也能代刷），
             或新版 T3 未記錄 config/skills.json 但已宣告實例與本尊僅差在同一個受管 OmniKit 路徑遷移；
    stuck＝副本與 ~/.gemini 不同、也不等於記錄（T3 視為實例自己改過，之後不會再自動更新）。"""
    try:
        record = read_json_nobom(pdir / T3_RULE_RECORD)
    except (OSError, ValueError):
        record = {}
    home_guess = canonical.parent if canonical.name == ".gemini" else None
    eff_env = environ if environ is not None else (
        homes.isolated_environ(home_guess) if home_guess is not None and not same_path(home_guess, Path.home()) else None
    )
    pending, stuck = [], []
    for rel in T3_RULE_COPIES:
        src_f, dst_f = canonical / rel, pdir / rel
        if not (src_f.is_file() and dst_f.is_file()):
            continue
        if rel == "config/skills.json" and (is_link(src_f) or _has_link_under_root(dst_f, pdir)):
            continue
        dst_b = dst_f.read_bytes()
        src_b = src_f.read_bytes()
        if src_b == dst_b:
            continue
        if rel == "config/skills.json" and not _is_valid_agy_skills_doc_bytes(src_b):
            # 本尊損毀或結構錯誤時，禁止將其刷進正常實例，亦不誤報實例被手改（修 R2 P1-H）
            continue
        rec = record.get(rel) if isinstance(record, dict) else None
        is_pending = (isinstance(rec, str) and rec.encode("utf-8") == dst_b) or (
            rel == "config/skills.json"
            and rec is None
            and _is_declared_t3_agy_dir(pdir, home_guess, eff_env)
            and _agy_skills_only_omnikit_diff(dst_b, src_b, home=home_guess)
        )
        (pending if is_pending else stuck).append(rel)
    return pending, stuck


def refresh_t3_rule_copies(home: Path, check_only: bool = False, environ=None) -> list[str]:
    """照 T3 自己的規則代刷實例副本：只刷「等於 T3 記錄」（或已宣告實例僅差受管 OmniKit 參照且無記錄）的舊副本；被改過的副本不碰。"""
    t3_profiles, t3_err = homes.t3_antigravity_profiles(home, environ)
    if t3_err:
        return [f"T3 實例列舉失敗，略過規則副本刷新：{t3_err}"]
    canonical = home / ".gemini"
    out = []
    for f in t3_profiles:
        pdir = f.path
        if not pdir.is_dir() or is_link(pdir):
            continue
        pending, stuck = t3_rule_copy_state(pdir, canonical, environ=environ)
        if stuck:
            out.append(f"T3（{f.instance}）的 {', '.join(stuck)} 被改過，T3 與 sync 都不會覆蓋：確認不要後刪掉該檔，下次啟動 T3 會重建")
        if not pending:
            continue
        if check_only:
            out.append(f"待刷新 T3（{f.instance}）規則副本：{', '.join(pending)}")
            continue
        had_record_file = (pdir / T3_RULE_RECORD).is_file()
        try:
            record = read_json_nobom(pdir / T3_RULE_RECORD)
        except (OSError, ValueError):
            record = {}
        if not isinstance(record, dict):
            record = {}
        record_changed = False
        refreshed_rels: list[str] = []
        for rel in pending:
            if rel == "config/skills.json" and (_has_link_under_root(pdir / rel, pdir) or (pdir / rel).is_dir()):
                continue
            raw = (canonical / rel).read_bytes()
            if rel == "config/skills.json" and not _is_valid_agy_skills_doc_bytes(raw):
                out.append(f"警告：{canonical / rel} JSON 損毀或結構異常，略過刷新 T3（{f.instance}）副本")
                continue
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                out.append(f"警告：{canonical / rel} 非合法 UTF-8（{exc}），略過刷新 T3（{f.instance}）副本以免損毀同步記錄")
                continue
            tmp = (pdir / rel).with_name((pdir / rel).name + ".omnikit-tmp")
            retry(tmp.write_bytes, raw)
            retry(os.replace, tmp, pdir / rel)
            # 新版 T3 不將 config/skills.json 寫入 .t3-rule-copies.json；若原本無該鍵，不可憑空新建整檔覆寫紀錄
            if (rel != "config/skills.json" or "config/skills.json" in record) and record.get(rel) != decoded:
                record[rel] = decoded
                record_changed = True
            refreshed_rels.append(rel)
        if refreshed_rels:
            if record_changed or (had_record_file and record):
                rec_tmp = pdir / (T3_RULE_RECORD + ".omnikit-tmp")
                retry(rec_tmp.write_bytes, json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                retry(os.replace, rec_tmp, pdir / T3_RULE_RECORD)
            out.append(f"已刷新 T3（{f.instance}）規則副本：{', '.join(refreshed_rels)}")
    return out


_JSON_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|[ \t\r\n]+|[{}\[\]:,]|[^\s"{}\[\]:,]+')


def _json_string_escape_plan(raw_token: str) -> dict[str, list] | None:
    """只記錄 JSON 字串內哪些字元位置原本使用 \\uXXXX（含大小寫）或 \\/，完全不儲存任何設定值或字元內容。"""
    inner = raw_token[1:-1]
    u_esc: list[list[int]] = []
    slashes: list[int] = []
    i = 0
    val_idx = 0
    n = len(inner)
    while i < n:
        if inner[i] == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt == "u" and i + 6 <= n:
                hx = inner[i + 2:i + 6]
                upper = 1 if any("A" <= c <= "F" for c in hx) else 0
                code = int(hx, 16)
                if 0xD800 <= code <= 0xDBFF and i + 12 <= n and inner[i + 6:i + 8] == "\\u":
                    hx2 = inner[i + 8:i + 12]
                    upper2 = 1 if any("A" <= c <= "F" for c in hx2) else 0
                    u_esc.append([val_idx, upper, upper2])
                    i += 12
                else:
                    u_esc.append([val_idx, upper])
                    i += 6
                val_idx += 1
                continue
            if nxt == "/":
                slashes.append(val_idx)
            i += 2
            val_idx += 1
            continue
        i += 1
        val_idx += 1
    out: dict[str, list] = {}
    if u_esc:
        out["u"] = u_esc
    if slashes:
        out["s"] = slashes
    return out or None


def _apply_json_string_escape_plan(token: str, plan: dict) -> str:
    val = json.loads(token)
    u_map = {item[0]: item[1:] for item in (plan.get("u") or []) if isinstance(item, list) and len(item) >= 2}
    s_set = set(plan.get("s") or [])
    parts = ['"']
    for idx, ch in enumerate(val):
        if idx in u_map:
            flags = u_map[idx]
            u16 = ch.encode("utf-16-be")
            for k in range(0, len(u16), 2):
                unit = (u16[k] << 8) | u16[k + 1]
                is_upper = flags[k // 2] if (k // 2) < len(flags) else flags[0]
                parts.append(f"\\u{unit:04X}" if is_upper else f"\\u{unit:04x}")
        elif idx in s_set and ch == "/":
            parts.append("\\/")
        else:
            parts.append(json.dumps(ch, ensure_ascii=False)[1:-1])
    parts.append('"')
    return "".join(parts)


def _remember_format(cfg: dict, path: Path) -> None:
    """只記空白、結構佔位與跳脫位置及原檔指紋，不另存設定值。重跑不可把安裝後格式當成原檔。"""
    key = os.path.normcase(str(path))
    formats = cfg.setdefault("original_formats", {})
    if not isinstance(formats, dict) or key in formats or is_link(path):
        return
    if not path.is_file():
        formats[key] = None
        return
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return
    if path.suffix == ".toml":
        layout = re.sub(r"[^\r\n]+", lambda m: str(len(m[0])), text)
        formats[key] = {"layout": layout, "bom": raw.startswith(b"\xef\xbb\xbf"), "sha256": hashlib.sha256(raw).hexdigest()}
        return
    if path.suffix == ".json":
        try:
            parsed = json.loads(text) if text.strip() else {}
        except (ValueError, TypeError):
            return
        tokens = _JSON_TOKEN_RE.findall(text)
        layout_parts: list[str] = []
        escapes: dict[str, dict] = {}
        str_idx = 0
        for tok in tokens:
            if tok[0] in " \t\r\n":
                layout_parts.append(tok)
            else:
                layout_parts.append("*")
                if tok.startswith('"'):
                    plan = _json_string_escape_plan(tok)
                    if plan:
                        escapes[str(str_idx)] = plan
                    str_idx += 1
        info: dict = {
            "layout": "".join(layout_parts),
            "json_tokens": True,
            "bom": raw.startswith(b"\xef\xbb\xbf"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "entries": bool(text.strip()) and isinstance(parsed, dict) and "entries" in parsed,
            "ascii": text.isascii(),
        }
        if escapes:
            info["escapes"] = escapes
        formats[key] = info


def _original_format(cfg: dict, path: Path) -> dict | None:
    formats = cfg.get("original_formats")
    info = formats.get(os.path.normcase(str(path))) if isinstance(formats, dict) else None
    return info if isinstance(info, dict) and isinstance(info.get("layout"), str) else None


def _restore_format(cfg: dict, path: Path) -> None:
    """只有能逐位元組重建原檔且解析後內容不變時才還原，尤其不能改掉字串值中的空白。"""
    info = _original_format(cfg, path)
    if not info or homes.has_link_in_path(path) or not path.is_file():
        return
    try:
        current = path.read_bytes()
        text = current.decode("utf-8-sig")
        if path.suffix == ".toml":
            compact = re.sub(r"[\r\n]+", "", text)
            parsed = tomllib.loads(text)
            pos = 0

            def fill(match):
                nonlocal pos
                start = pos
                pos += int(match[0])
                return compact[start:pos]

            original = re.sub(r"[0-9]+", fill, info["layout"])
            if pos != len(compact):
                return
        elif info.get("json_tokens"):
            parsed = json.loads(text)
            if parsed or info["layout"].strip():
                rendered = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                tokens = [t for t in _JSON_TOKEN_RE.findall(rendered) if t[0] not in " \t\r\n"]
            else:
                tokens = []
            escapes = info.get("escapes") if isinstance(info.get("escapes"), dict) else {}
            t_idx = 0
            s_idx = 0
            out_parts: list[str] = []
            for ch in info["layout"]:
                if ch == "*":
                    if t_idx >= len(tokens):
                        return
                    tok = tokens[t_idx]
                    t_idx += 1
                    if tok.startswith('"'):
                        plan = escapes.get(str(s_idx))
                        if isinstance(plan, dict):
                            tok = _apply_json_string_escape_plan(tok, plan)
                        s_idx += 1
                    out_parts.append(tok)
                else:
                    out_parts.append(ch)
            if t_idx != len(tokens):
                return
            original = "".join(out_parts)
        else:
            parsed = json.loads(text)
            # 相容舊版 layout 格式
            rendered = json.dumps(parsed, ensure_ascii=info.get("ascii", False))
            compact = re.sub(r"[ \t\r\n]+", "", rendered) if parsed or info["layout"].strip() else ""
            pos = 0

            def fill_legacy(match):
                nonlocal pos
                start = pos
                pos += int(match[0])
                return compact[start:pos]

            original = re.sub(r"[0-9]+", fill_legacy, info["layout"])
            if pos != len(compact):
                return
        raw = original.encode("utf-8-sig" if info.get("bom") else "utf-8")
        if raw == current or hashlib.sha256(raw).hexdigest() != info.get("sha256"):
            return
        restored = tomllib.loads(original) if path.suffix == ".toml" else json.loads(original.strip() or "{}")
        if restored != parsed:
            return
    except (ValueError, OSError):
        return
    if path.read_bytes() == current:
        atomic_write_bytes(path, raw)


def _agent_dirs(home: Path, default_name: str, found: list[homes.Found], agent: str) -> tuple[list[Path], bool]:
    """預設目錄存在或完全沒有額外目錄時才納入預設目錄；僅使用單一自訂 home（如只設 CODEX_HOME）時不憑空建立預設目錄。"""
    default_dir = home / default_name
    extras = [f.path for f in found if f.agent == agent and f.writable]
    if default_dir.is_dir() or not extras:
        return [default_dir, *extras], True
    return extras, False


def _legacy_connected_homes(env: Env) -> tuple[dict[str, list[Path]], dict[str, set[str]]]:
    """從 v1.0.0 既有狀態（state/applied.json 與 install-record.json）回溯曾接過的自訂設定目錄。
    僅接受無符號連結／junction 祖先的真實目錄；家目錄外的雜湊鍵另行回傳供移除時提醒。"""
    recovered: dict[str, list[Path]] = {"claude-code": [], "codex": []}
    unresolved_hashes: dict[str, set[str]] = {"claude-code": set(), "codex": set()}
    defaults = {
        "claude-code": os.path.normcase(str(homes.canonical(env.home / ".claude"))),
        "codex": os.path.normcase(str(homes.canonical(env.home / ".codex"))),
    }
    seen = {"claude-code": {defaults["claude-code"]}, "codex": {defaults["codex"]}}

    def _add(agent: str, cand: Path) -> None:
        if not cand.is_absolute() or homes.has_link_in_path(cand, stop_at=env.home):
            return
        if not cand.is_dir():
            return
        norm = os.path.normcase(str(homes.canonical(cand)))
        if norm in seen[agent]:
            return
        seen[agent].add(norm)
        recovered[agent].append(cand)

    applied_path = env.state / "state" / "applied.json"
    if applied_path.is_file() and not homes.has_link_in_path(applied_path, stop_at=env.state):
        try:
            app_doc = read_json_nobom(applied_path)
            files_map = app_doc.get("files") if isinstance(app_doc, dict) else None
            if isinstance(files_map, dict):
                for key in files_map:
                    if not isinstance(key, str):
                        continue
                    for agent, prefix in (("claude-code", "rule:claude-code:"), ("codex", "rule:codex:")):
                        if not key.startswith(prefix):
                            continue
                        tail = key[len(prefix):]
                        if not tail:
                            continue
                        if tail.startswith("@"):
                            unresolved_hashes[agent].add(key)
                            continue
                        rel_parts = Path(tail).parts
                        if Path(tail).is_absolute() or ".." in rel_parts:
                            continue
                        cand = env.home / Path(tail)
                        if is_inside_dir(cand, env.home):
                            _add(agent, cand)
        except (OSError, ValueError):
            pass

    rec_path = env.state / "install-record.json"
    if rec_path.is_file() and not homes.has_link_in_path(rec_path, stop_at=env.state):
        try:
            rec_doc = read_json_nobom(rec_path)
            if isinstance(rec_doc, dict):
                for raw_p in claude_allow.extra_entries(rec_doc):
                    _add("claude-code", Path(raw_p).parent)
                mv_map = rec_doc.get("codex_model_verbosity")
                if isinstance(mv_map, list) and len(mv_map) == 1 and isinstance(mv_map[0], dict):
                    mv_map = mv_map[0]
                if isinstance(mv_map, dict):
                    for raw_p in mv_map:
                        if isinstance(raw_p, str) and raw_p.strip():
                            _add("codex", Path(raw_p).parent)
        except (OSError, ValueError):
            pass

    return recovered, unresolved_hashes


def run_sync(env: Env, *, profile: str | None = None, agents_override: list[str] | None = None,
             take_over: bool = False, do_rules: bool = True, do_skills: bool = True,
             do_mcp: bool = True, do_user_plugins: bool = True, do_projects: bool = False,
             dev: bool | None = None, check_only: bool = False, background: bool = False,
             respect_drift: bool = False) -> tuple[int, list[str]]:
    real_repo = resolve_real_repo(env.repo, env.state)
    env = Env(home=env.home, repo=real_repo, state=env.state, which=env.which, runner=env.runner, environ=env.environ)
    cfg = load_config(env.state)
    prev_repo_raw = str(cfg.get("repo") or "").strip()
    agents = active_agents(env, agents_override)
    if not agents:
        raise SystemExit("找不到 Claude Code、Codex 或 Antigravity，請先安裝至少一個 agent")
    if dev is not None:
        cfg["dev_link"] = bool(dev)
    cfg["agents"] = agents
    if not is_inside_dir(real_repo, env.state / "current"):
        cfg["repo"] = str(real_repo.resolve())
    found = homes.discover(env.home, env.environ)
    claude_dirs, claude_has_default = _agent_dirs(env.home, ".claude", found, "claude-code")
    codex_dirs, codex_has_default = _agent_dirs(env.home, ".codex", found, "codex")
    if not check_only:
        # 升級自 v1.0.0 時，先在 applied.json 被覆寫前回溯舊版曾接過的自訂設定目錄，並寫入 connected_homes 供移除使用。
        legacy_homes, _ = _legacy_connected_homes(env)
        for agent, default_name, dirs in (
            ("claude-code", ".claude", claude_dirs),
            ("codex", ".codex", codex_dirs),
        ):
            non_default = [d for d in dirs if not same_path(d, env.home / default_name)] if agent in agents else []
            extra_legacy = legacy_homes.get(agent, [])
            if non_default or extra_legacy:
                previous = cfg.setdefault("connected_homes", {}).get(agent, [])
                cfg["connected_homes"][agent] = list(dict.fromkeys([
                    *previous,
                    *map(str, non_default),
                    *map(str, extra_legacy),
                ]))
        if "codex" in agents and (do_mcp or do_rules):
            for d in codex_dirs:
                _remember_format(cfg, d / "config.toml")
        if "antigravity" in agents and do_skills:
            _remember_format(cfg, env.home / ".gemini/config/skills.json")
        save_config(env.state, cfg)

    use_dev = bool(cfg.get("dev_link")) if dev is None else bool(dev)
    target_root, clone_notes = ensure_current_clone(real_repo, env.state, dev=use_dev, check_only=check_only)
    lines = list(clone_notes)
    diffs = []
    notes: list[str] = []

    if do_rules and not check_only:
        import kit as kit_mod

        protect = background or respect_drift
        drifted = kit_mod.drifted_rule_keys(env.state, env.home, environ=env.environ) if protect else set()
        rule_agents = list(agents)
        claude_extra_candidates = claude_dirs[1:] if claude_has_default else claude_dirs
        claude_extra_active: list[Path] = []
        for d in claude_extra_candidates:
            if protect and kit_mod.extra_rule_key("claude-code", d, env.home) in drifted:
                lines.append(f"同步保護：偵測到 Claude Code 額外規則區塊（{d / 'CLAUDE.md'}）有外部手改，已保留手改不覆寫")
            else:
                claude_extra_active.append(d)
        codex_extra_candidates = codex_dirs[1:] if codex_has_default else codex_dirs
        codex_extra_active: list[Path] = []
        for d in codex_extra_candidates:
            if protect and kit_mod.extra_rule_key("codex", d, env.home) in drifted:
                lines.append(f"同步保護：偵測到 Codex 額外規則區塊（{d / 'AGENTS.md'}）有外部手改，已保留手改不覆寫")
            else:
                codex_extra_active.append(d)

        claude_primary: Path | None = (env.home / ".claude" / "CLAUDE.md") if claude_has_default else None
        claude_extra_paths = [d / "CLAUDE.md" for d in claude_extra_active]
        codex_primary: Path | None = (env.home / ".codex" / "AGENTS.md") if codex_has_default else None
        codex_extra_paths = [d / "AGENTS.md" for d in codex_extra_active]

        if protect and drifted:
            if "rule:claude-code" in drifted and "claude-code" in rule_agents:
                lines.append("同步保護：偵測到 Claude Code 規則受管區塊有外部手改，已保留手改不覆寫")
                if claude_extra_paths:
                    claude_primary = None
                else:
                    rule_agents.remove("claude-code")
            if "rule:codex" in drifted and "codex" in rule_agents:
                lines.append("同步保護：偵測到 Codex 規則受管區塊有外部手改，已保留手改不覆寫")
                if codex_extra_paths:
                    codex_primary = None
                else:
                    rule_agents.remove("codex")
            if ("rule:antigravity-shared" in drifted or "rule:antigravity-personal" in drifted) and "antigravity" in rule_agents:
                rule_agents.remove("antigravity")
                lines.append("同步保護：偵測到 Antigravity 規則受管區塊有外部手改，已保留手改不覆寫")
        if rule_agents or profile:
            paths = {"claude-code": claude_primary,
                     "codex": codex_primary,
                     "antigravity": env.home / ".gemini" / "GEMINI.md"}
            lines.extend(profiles.apply(
                real_repo / "data", env.state, paths=paths, wanted=profile, agents=rule_agents, take_over=take_over,
                claude_extra=claude_extra_paths,
                codex_extra=codex_extra_paths,
                new_extra=[d / "AGENTS.md" for d in codex_extra_active if not (d / "AGENTS.md").exists()],
            ))
            # 背景同步與保護同步都必須刷新本次實際更新之非漂移目標指紋，防止下次產生假漂移（修盲審 P1-1、P1-2）
            kit_mod.record_applied_snapshot(
                env.state,
                env.home,
                preserve_keys=drifted,
                reset_adopted=not protect,
                environ=env.environ,
            )

    if do_skills:
        wanted_skills, skipped = expected_skills(target_root, real_repo / "data", env.state)
        src_skills = target_root / "engine" / "skills"
        managed_roots_list = [env.state / "current" / "engine" / "skills", real_repo / "engine" / "skills"]
        if prev_repo_raw:
            managed_roots_list.append(Path(prev_repo_raw) / "engine" / "skills")
        managed_skill_roots = tuple(managed_roots_list)
        if "claude-code" in agents:
            for d in claude_dirs:
                diffs.extend(sync_dir_junctions(d / "skills", src_skills, wanted_skills, check_only=check_only, managed_roots=managed_skill_roots, notes=notes))
            diffs.extend(sync_user_claude_skills(env.home, claude_dirs, real_repo, env.state, check_only=check_only))
        if "codex" in agents:
            for d in codex_dirs:
                diffs.extend(sync_dir_junctions(d / "skills", src_skills, wanted_skills, check_only=check_only, managed_roots=managed_skill_roots, notes=notes))
            # 清理舊版留在 ~/.agents/skills 的 OmniKit 複製品或連結
            old_agents_skills = env.home / ".agents" / "skills"
            if old_agents_skills.is_dir():
                diffs.extend(sync_dir_junctions(old_agents_skills, src_skills, [], check_only=check_only, managed_roots=managed_skill_roots, notes=notes))
        if "antigravity" in agents:
            diffs.extend(sync_antigravity_skills(env, src_skills, skipped, check_only=check_only, managed_roots=managed_skill_roots))

    if do_mcp:
        import kit as kit_mod

        servers, retired_mcp = load_mcp_manifest_full(target_root)
        kdoc_mcp = kit_mod.load(env.state)
        act_mcp = str(kdoc_mcp.get("active_profile") or "default")
        t_mcp = (((kdoc_mcp.get("profiles") or {}).get(act_mcp) or {}).get("tools") or {}).get("chrome-devtools-mcp")
        if isinstance(t_mcp, dict) and t_mcp.get("tier") == "disabled" and "chrome_devtools" in servers:
            servers = {k: v for k, v in servers.items() if k != "chrome_devtools"}
            retired_mcp = {*retired_mcp, "chrome_devtools"}
        if "claude-code" in agents:
            diffs.extend(sync_claude_plugin_and_settings(
                env, claude_dirs, target_root, servers, check_only=check_only, primary_included=claude_has_default,
            ))
            if do_user_plugins:
                diffs.extend(sync_user_claude_plugins(env, claude_dirs, check_only=check_only))
        if "codex" in agents:
            # 傳入 ensure_current_clone 的 target_root 與 use_dev，由 _codex_hook_target 統一處理：
            # 副本更新失敗但合法且腳本齊全時續指 current 不動信任；缺檔則逐支退回 fallback 並告警；
            # 非 git 殘留目錄全面退回；--check 則依預期目標搭配 real_repo 標頭預覽
            diffs.extend(sync_codex_mcp_and_hooks(env, codex_dirs, servers, retired_mcp=retired_mcp, check_only=check_only,
                                                  target_root=target_root, use_dev=use_dev))
        if "antigravity" in agents:
            diffs.extend(sync_antigravity_plugins(env, target_root, servers, check_only=check_only))
    elif do_user_plugins and "claude-code" in agents:
        diffs.extend(sync_user_claude_plugins(env, claude_dirs, check_only=check_only))

    if do_mcp:
        diffs.extend(sync_mem_command_and_indexes(env, target_root, check_only=check_only))

    if do_rules:
        diffs.extend(sync_native_output_budget(
            env, agents, claude_dirs, codex_dirs, check_only=check_only, claude_primary_included=claude_has_default,
        ))

    if "antigravity" in agents and homes.t3_base_dir(env.home, env.environ).is_dir():
        diffs.extend(refresh_t3_rule_copies(env.home, check_only=check_only, environ=env.environ))

    if do_projects and not background:
        diffs.extend(sync_project_bridges(env, check_only=check_only))

    if check_only:
        if diffs:
            return 1, [*diffs, *notes]
        return 0, ["無帳本對帳通過：所有設定皆與 manifest 一致。", *notes]
    body = [*diffs, *notes]
    return 0, [*lines, *(body or ["skills、hooks 與 MCP 已是最新。"])]


def _strip_codex_mcp_block(txt: str) -> str:
    """移除 CODEX_MCP_BLOCK 並收斂附加區塊時加上的分隔空行，避免安裝再移除留下多餘空行。"""
    m = CODEX_MCP_BLOCK.search(txt)
    if not m:
        return txt
    before = txt[:m.start()]
    after = txt[m.end():]
    if not before.strip() and not after.strip():
        return ""
    if not after.strip():
        return before.rstrip("\n") + "\n"
    if not before.strip():
        return after.lstrip("\n")
    return before.rstrip("\n") + "\n\n" + after.lstrip("\n")


def disconnect(env: Env) -> list[str]:
    lines = []
    cfg = load_config(env.state)
    found = homes.discover(env.home, env.environ)
    legacy_homes, unresolved_hashes = _legacy_connected_homes(env)

    def _safe_disconnect_dirs(agent: str, default_name: str) -> tuple[list[Path], bool]:
        default_dir = env.home / default_name
        candidates: list[Path] = []
        if default_dir.is_dir():
            candidates.append(default_dir)
        candidates.extend(f.path for f in found if f.agent == agent and f.writable)
        for raw in cfg.get("connected_homes", {}).get(agent, []):
            if isinstance(raw, str) and raw.strip():
                p = Path(raw)
                if p.is_absolute():
                    candidates.append(p)
        candidates.extend(legacy_homes.get(agent, []))
        out: list[Path] = []
        seen_norms: set[str] = set()
        has_default = False
        for p in candidates:
            if homes.has_link_in_path(p, stop_at=env.home):
                lines.append(f"警告：{p} 或其上層目錄為符號連結／junction，略過移除以避免跨出邊界")
                continue
            if not p.is_dir():
                continue
            norm = os.path.normcase(str(homes.canonical(p)))
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            out.append(p)
            if same_path(p, default_dir):
                has_default = True
        return out, has_default

    claude_dirs, claude_has_default = _safe_disconnect_dirs("claude-code", ".claude")
    codex_dirs, _ = _safe_disconnect_dirs("codex", ".codex")
    # 若 applied.json 留有無法反推路徑的家目錄外舊版雜湊鍵且未被已知目錄涵蓋，誠實提醒使用者
    if any(unresolved_hashes.values()):
        import kit as kit_mod

        known_keys = {
            *(kit_mod.extra_rule_key("claude-code", d, env.home) for d in claude_dirs),
            *(kit_mod.extra_rule_key("codex", d, env.home) for d in codex_dirs),
        }
        for agent, keys in unresolved_hashes.items():
            leftover = sorted(keys - known_keys)
            if leftover:
                var = homes.ENV_VARS.get(agent, "")
                lines.append(
                    f"提醒：舊版紀錄顯示曾接過家目錄外的 {agent} 設定目錄（無法反推路徑），"
                    f"若仍保留 OmniKit 設定，請在設有 {var} 的終端重跑移除"
                )
    src_skills = env.repo / "engine" / "skills"
    # 標準安裝的連結指向 state/current（不是 env.repo）；歷史 repo 與 current 都算自己的，才不會留下斷掉的連結
    managed_roots_list = [env.state / "current" / "engine" / "skills", src_skills]
    cfg_repo = str(cfg.get("repo") or "").strip()
    if cfg_repo:
        managed_roots_list.append(Path(cfg_repo) / "engine" / "skills")
    managed_skill_roots = tuple(managed_roots_list)

    lines.extend(unmirror_user_claude_skills(env.home, claude_dirs, env.repo, env.state))
    servers, retired_mcp = load_mcp_manifest_full(env.repo)
    # 取得工作台透過本機 marketplace 安裝的外掛清單，卸載時一併清乾淨（修 M-P1-13 / Opus P1-9）
    omnikit_cfg = yaml.safe_load((env.repo / "data" / "omnikit.yaml").read_text(encoding="utf-8-sig")) if (env.repo / "data" / "omnikit.yaml").is_file() else {}
    curated_mkt = str((omnikit_cfg or {}).get("marketplace") or "omnikit-b40609")
    curated_claude_plugins: list[str] = []
    curated_codex_plugins: list[str] = []
    tools_dir_d = env.repo / "data" / "tools"
    if tools_dir_d.is_dir():
        for tf in sorted(tools_dir_d.glob("*.yaml")):
            tdoc_d = yaml.safe_load(tf.read_text(encoding="utf-8-sig")) or {}
            pspec_d = tdoc_d.get("plugin") or {}
            if isinstance(pspec_d, dict) and pspec_d:
                pname_d = str(pspec_d.get("name") or tdoc_d.get("id") or tf.stem)
                pid_d = f"{pname_d}@{curated_mkt}"
                if "claude" in pspec_d:
                    curated_claude_plugins.append(pid_d)
                if "codex" in pspec_d:
                    curated_codex_plugins.append(pid_d)

    shadow_shared = homes.t3_codex_shadow_shared_keys(env.home, environ=env.environ)
    agents_dir = env.home / ".agents"
    extra_agents_dirs = [agents_dir] if agents_dir.is_dir() and not homes.has_link_in_path(agents_dir, stop_at=env.home) else []
    for d in [*claude_dirs, *codex_dirs, *extra_agents_dirs]:
        sdir = d / "skills"
        if sdir.is_dir() and not homes.has_link_in_path(sdir, stop_at=d):
            lines.extend(sync_dir_junctions(sdir, src_skills, [], check_only=False, managed_roots=managed_skill_roots))
        if d in claude_dirs and d != env.home / ".claude":
            lines.extend(profiles.disconnect_block(d / "CLAUDE.md"))
        if d in codex_dirs:
            lines.extend(profiles.disconnect_block(d / "AGENTS.md"))
            cfg_p = d / "config.toml"
            if cfg_p.is_file() and not homes.has_link_in_path(cfg_p, stop_at=d):
                txt, nl = codex_hooks.read(cfg_p)
                cleaned = _strip_codex_mcp_block(txt)
                if cleaned != txt:
                    codex_hooks.write(cfg_p, cleaned, nl)
            codex_cmd = codex_cli_cmd(env)
            is_shadow_shared = os.path.normcase(str(homes.canonical(d))) in shadow_shared
            if codex_cmd and d.is_dir():
                before_top = homes.t3_codex_top_entries(d) if is_shadow_shared else set()
                custom = set() if is_shadow_shared else _custom_codex_mcp(cfg_p, servers)
                for name in (set(servers) | retired_mcp) - custom:
                    _run_cli(env, [*codex_cmd, "mcp", "remove", name], {"CODEX_HOME": str(d)})
                if is_shadow_shared:
                    unexpected = homes.t3_codex_unexpected_shadow_entries(before_top, homes.t3_codex_top_entries(d))
                    if unexpected:
                        lines.append(
                            f"警告：Codex（{d.name}）為 T3 shadow 共用目錄，執行 codex mcp remove 後新增頂層項目："
                            f"{', '.join(unexpected)}（請檢查是否與 shadow 重疊）"
                        )
                else:
                    for cpid in curated_codex_plugins:
                        _run_cli(env, [*codex_cmd, "plugin", "remove", cpid], {"CODEX_HOME": str(d)})
                    _run_cli(env, [*codex_cmd, "plugin", "marketplace", "remove", curated_mkt], {"CODEX_HOME": str(d)})
            if is_shadow_shared and d.is_dir():
                # T3 authOverlay shadow 共用目錄不可跑 codex plugin CLI（會建立 .tmp 撞壞 shadow），
                # 改以純文字 TOML 安全移除 OmniKit 外掛與 marketplace 區段，並核對實際殘留不假報。
                removed_tbls: list[str] = []
                remaining_tbls: list[str] = []
                toml_err: str | None = None
                targets_s: list[tuple[str, ...]] = [("plugins", cpid) for cpid in curated_codex_plugins]
                targets_s.append(("marketplaces", curated_mkt))
                if cfg_p.is_file():
                    try:
                        txt_s, nl_s = codex_hooks.read(cfg_p)
                        new_txt_s, removed_tbls = remove_codex_toml_tables(txt_s, targets_s)
                        if removed_tbls and new_txt_s != txt_s:
                            codex_hooks.write(cfg_p, new_txt_s, nl_s)
                            lines.append(
                                f"已離線移除 Codex（{d.name}，T3 shadow 共用目錄）config.toml 區段："
                                f"{', '.join(removed_tbls)}（已略過 codex plugin CLI 避免建立 .tmp 衝突）"
                            )
                        after_txt_s = new_txt_s if removed_tbls else txt_s
                        after_doc_s = tomllib.loads(after_txt_s) if after_txt_s.strip() else {}
                        remaining_tbls = [".".join(t) for t in targets_s if _toml_has_table_prefix(after_doc_s, t)]
                    except (OSError, tomllib.TOMLDecodeError) as exc:
                        toml_err = str(exc)
                if toml_err:
                    lines.append(
                        f"警告：Codex（{d.name}，T3 shadow 共用目錄）無法解析 config.toml 離線清理外掛（{toml_err[:120]}），請手動檢查"
                    )
                elif remaining_tbls:
                    lines.append(
                        f"提醒：Codex（{d.name}，T3 shadow 共用目錄）config.toml 仍有無法安全自動移除的項目（例如 inline table）："
                        f"{', '.join(remaining_tbls)}（請手動編輯 {cfg_p} 移除）"
                    )
                cache_dir = d / "plugins" / "cache" / curated_mkt
                if cache_dir.exists():
                    lines.append(
                        f"提醒：Codex（{d.name}，T3 shadow 共用目錄）略過 codex plugin CLI，外掛快取目錄仍保留：{cache_dir}"
                        "（如需徹底清空請手動刪除該目錄，切勿以 CODEX_HOME 指向該目錄執行 codex plugin）"
                    )
                elif not removed_tbls and not remaining_tbls and not toml_err and (curated_codex_plugins or curated_mkt):
                    lines.append(
                        f"Codex（{d.name}，T3 shadow 共用目錄）已略過 codex plugin CLI（config.toml 與快取均無 {curated_mkt} 殘留）"
                    )

    claude_exe = env.which("claude")
    if claude_exe or env.runner is not None:
        exe = claude_exe or "claude"
        for cdir in claude_dirs:
            if not cdir.is_dir() and env.runner is None:
                continue
            cenv = claude_cli_env(env.home, cdir)
            _run_cli(env, [exe, "plugin", "uninstall", PLUGIN_ID], cenv)
            _run_cli(env, [exe, "plugin", "marketplace", "remove", MARKETPLACE_NAME], cenv)
            for cpid in curated_claude_plugins:
                _run_cli(env, [exe, "plugin", "uninstall", cpid, "--scope", "user"], cenv)
            _run_cli(env, [exe, "plugin", "marketplace", "remove", curated_mkt, "--scope", "user"], cenv)
    remove_claude_marketplace_dir(env.state)

    t3_decl_profiles, t3_decl_err = homes.t3_declared_antigravity_profiles(env.home, env.environ)
    t3_inst_dirs = [] if t3_decl_err else [f for f in t3_decl_profiles if f.path.is_dir() and not is_link(f.path)]
    sj_targets: list[tuple[Path, str, Path | None]] = [
        (env.home / ".gemini" / "config" / "skills.json", "Antigravity skills.json", None),
        *[(f.path / "config" / "skills.json", f"T3（{f.instance}）skills.json", f.path) for f in t3_inst_dirs],
    ]
    for sj, sj_label, inst_root in sj_targets:
        guard = inst_root if inst_root is not None else env.home
        if homes.has_link_in_path(sj, stop_at=guard):
            continue
        if is_link(sj) or not sj.is_file():
            continue
        raw_sj = sj.read_bytes()
        if not raw_sj.strip():
            if inst_root is None:
                retry(sj.unlink)
                lines.append(f"已移除空白的 {sj_label}")
            continue
        try:
            doc = json.loads(raw_sj.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            lines.append(f"警告：{sj} JSON 損毀（{exc}），略過清理")
            continue
        if not isinstance(doc, dict):
            lines.append(f"警告：{sj} 頂層非 JSON 物件，略過清理")
            continue
        if "entries" in doc and not isinstance(doc["entries"], list):
            lines.append(f"警告：{sj} entries 欄位非陣列，略過清理")
            continue
        orig_entries = doc.get("entries") or []
        kept = [
            e
            for e in orig_entries
            if not (isinstance(e, dict) and _is_our_agy_skills_entry(e.get("path"), env))
        ]
        if kept != orig_entries:
            was_synced_copy = inst_root is not None and _is_unmodified_t3_skills_copy(inst_root)
            has_other_keys = any(k != "entries" for k in doc)
            original = _original_format(cfg, sj)
            if kept or has_other_keys or original:
                cleaned_doc = {**doc, "entries": kept}
                if not kept and original and original.get("entries") is False:
                    cleaned_doc.pop("entries")
                atomic_write_json(sj, cleaned_doc, preserve_encoding=True)
                _restore_format(cfg, sj)
            else:
                retry(sj.unlink)
            if was_synced_copy and inst_root is not None and (inst_root / T3_RULE_RECORD).is_file():
                try:
                    rec = read_json_nobom(inst_root / T3_RULE_RECORD)
                    if isinstance(rec, dict) and "config/skills.json" in rec:
                        if sj.is_file():
                            rec["config/skills.json"] = sj.read_text("utf-8")
                        else:
                            rec.pop("config/skills.json", None)
                        rec_tmp = inst_root / (T3_RULE_RECORD + ".omnikit-tmp")
                        retry(rec_tmp.write_bytes, json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                        retry(os.replace, rec_tmp, inst_root / T3_RULE_RECORD)
                except (OSError, ValueError):
                    pass
            lines.append(f"已移除 {sj_label} 的 OmniKit 參照")

    t3_profiles, _ = homes.t3_antigravity_profiles(env.home, env.environ)
    for gdir in [env.home / ".gemini", *[f.path for f in t3_profiles if f.path.is_dir() and not is_link(f.path)]]:
        if homes.has_link_in_path(gdir, stop_at=env.home):
            continue
        plug_p = gdir / "config" / "plugins" / "omnikit"
        if not homes.has_link_in_path(plug_p.parent, stop_at=gdir) and remove_agy_thin_plugin(plug_p):
            lines.append(f"已移除 Antigravity 薄 plugin：{gdir}")
    lines.extend(profiles.disconnect_antigravity(env.home / ".gemini" / "GEMINI.md"))
    if homes.t3_base_dir(env.home, env.environ).is_dir():
        lines.extend(_cleanup_legacy_t3_acp(env.home, environ=env.environ))

    import omnikit_mem
    removed_shims = omnikit_mem.remove_shims(env.state)
    if removed_shims:
        lines.append(f"已移除 omnikit-mem 啟動檔：{'、'.join(removed_shims)}")

    lines.extend(
        claude_allow.apply_output_styles(
            [d / "settings.json" for d in claude_dirs],
            env.state / "install-record.json",
            None,
            check_only=False,
            primary_included=claude_has_default,
        )
    )
    lines.extend(
        sync_codex_model_verbosity(
            codex_dirs,
            env.state / "install-record.json",
            None,
            check_only=False,
        )
    )

    # 獨立的 codex_hooks.py --uninstall 只看到當下的 CODEX_HOME。
    # 在移除設定目錄清單前，對安裝所遍歷的每一份 config.toml 套用同一個移除程序。
    record = env.state / "install-record.json"
    for d in codex_dirs:
        path = d / "config.toml"
        if path.is_file() and not homes.has_link_in_path(path, stop_at=d):
            if record.is_file():
                ns = argparse.Namespace(config=path, record=record, uninstall=True)
                codex_hooks.apply(ns, keep_empty=_original_format(cfg, path) is not None)
            _restore_format(cfg, path)

    for fname in ("config.json", "agents.json"):
        p = env.state / fname
        if p.exists():
            retry(p.unlink)
    return lines or ["沒有要移除的 OmniKit 同步項目。"]


def undecided_approval_tools(env: Env) -> list[str]:
    servers = load_mcp_manifest(env.repo)
    tools = sorted({edition.tool_of(r) for r in claude_allow.rules(env.repo)}
                   | {n for n, s in servers.items() if ((s.get("options") or {}).get("codex") or {}).get("default_tools_approval_mode")})
    return [t for t in tools if edition.decided(env.state, t) is None]


def non_interactive_approval_note(env: Env) -> str | None:
    pending = undecided_approval_tools(env)
    if not pending:
        return None
    return (f"非互動環境略過免問核准詢問（待決定：{', '.join(pending)}）；"
            f"稍後可於控制面板工作台開關，或執行 {claude_allow.GRANT}")


def _stdin_is_interactive() -> bool:
    """判斷 stdin 是否真的連向可互動終端機。
    Windows 上 NUL（subprocess.DEVNULL）屬字元裝置，sys.stdin.isatty() 會誤回 True，
    因此額外呼叫 Win32 GetConsoleMode 確認確實連著主控台。"""
    stream = sys.stdin
    if stream is None or getattr(stream, "closed", False):
        return False
    try:
        if not stream.isatty():
            return False
    except (OSError, ValueError):
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(stream.fileno())
            mode = ctypes.c_uint32()
            return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
        except (AttributeError, OSError, ValueError):
            return False
    return True


def approvals_cmd(env: Env, ask_fn=None, grant=(), revoke=()) -> list[str]:
    servers = load_mcp_manifest(env.repo)
    tools = sorted({edition.tool_of(r) for r in claude_allow.rules(env.repo)}
                   | {n for n, s in servers.items() if ((s.get("options") or {}).get("codex") or {}).get("default_tools_approval_mode")})
    lines = []
    for name in grant:
        edition.record(env.state, name, True)
        lines.append(f"已同意免問核准：{name}")
    for name in revoke:
        edition.record(env.state, name, False)
        lines.append(f"已撤回免問核准：{name}")
    if ask_fn:
        for t in tools:
            if edition.decided(env.state, t) is None:
                try:
                    ans = ask_fn(t)
                except EOFError:
                    note = non_interactive_approval_note(env)
                    if note:
                        lines.append(note)
                    break
                edition.record(env.state, t, ans)
    if grant or revoke:
        _, slines = run_sync(env, do_rules=False, do_skills=False, do_mcp=True, do_user_plugins=False)
        lines.extend(slines)
    if not lines:
        ed, _ = edition.resolve(env.state, env.repo)
        lines.append(f"目前模式：{edition.LABELS.get(ed, ed)}（{ed}）；可管免問工具：{', '.join(tools) or '無'}")
    return lines


def status_cmd(env: Env, environ: dict | None = None) -> int:
    eff_environ = environ if environ is not None else env.environ
    found = homes.discover(env.home, eff_environ)
    legacy = [str(p) for _, p, _ in statedir.pending(env.state, eff_environ)]
    out = {
        "state": str(env.state),
        "repo": str(resolve_real_repo(env.repo, env.state)),
        "target_root": str(env.target_root()),
        "agents": active_agents(env),
        "homes": [f.key for f in found],
        "legacy": legacy,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def selftest() -> int:
    fails = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            fails.append(label)

    # 1. 靜態檢查：本檔原始碼嚴禁出現遞迴刪除函式名稱（用字串拼接檢查，避免自身誤中）
    forbidden = "rm" + "tree"
    me_src = Path(__file__).read_text(encoding="utf-8")
    check("零遞迴刪除：sync.py 原始碼完全不含遞迴刪除呼叫", forbidden not in me_src)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        home, repo, state = base / "home", base / "repo", base / "state"
        for d in (home / ".claude", home / ".claude-b", home / ".codex", home / ".codex-shadow", home / ".gemini" / "config"):
            d.mkdir(parents=True)
        # 放入使用者自己的檔案與 .claude-mem，驗證絕不誤觸 .claude-mem 且自訂 skill 會鏡像至 .claude-b
        (home / ".claude-mem").mkdir()
        (home / ".claude" / "skills" / "my-own-skill").mkdir(parents=True)
        (home / ".claude" / "skills" / "my-own-skill" / "SKILL.md").write_text("---\nname: my-own-skill\n---\n", encoding="utf-8")
        t3_s = home / ".t3" / "userdata" / "settings.json"
        t3_s.parent.mkdir(parents=True)
        t3_s.write_text(json.dumps({"providerInstances": {
            "cl_b": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-b"}},
            "codex_shadow": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-shadow"}},
            "antigravity_main": {"driver": "antigravity"},
        }}), encoding="utf-8")
        agy_inst = homes.t3_antigravity_dir(home, "antigravity_main")
        (agy_inst / "config").mkdir(parents=True)

        # 建立最小測試 repo
        (repo / "data" / "rules").mkdir(parents=True)
        (repo / "data" / "rules" / "baseline.md").write_text("# 安全底線\n", encoding="utf-8")
        (repo / "data" / "profiles" / "default").mkdir(parents=True)
        (repo / "data" / "profiles" / "default" / "AGENTS.md").write_text("# default\n", encoding="utf-8")
        (repo / "data" / "harness").mkdir(parents=True)
        (repo / "data" / "harness" / "claude-allow.txt").write_text("mcp__devtools\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-allow-retired.txt").write_text("mcp__retired_old\n", encoding="utf-8")
        for sname in ("omnikit-handoff", "ok", "omnikit-eval"):
            sd = repo / "engine" / "skills" / sname
            sd.mkdir(parents=True)
            (sd / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: test {sname}\n---\n", encoding="utf-8")
        (repo / "data" / "mcp").mkdir(parents=True)
        (repo / "data" / "mcp" / "servers.yaml").write_text(
            "servers:\n  devtools:\n    command: cmd\n    args: [/c, echo, hi]\n    targets: [claude, codex, antigravity]\n"
            "    options:\n      codex:\n        default_tools_approval_mode: approve\n"
            "retired:\n  - retired_old\n",
            encoding="utf-8",
        )
        (repo / "data" / "omnikit.yaml").write_text("marketplace: omnikit-b40609\n", encoding="utf-8")
        (repo / "data" / "tools").mkdir(parents=True)
        (repo / "data" / "tools" / "frontend-design.yaml").write_text(
            "id: frontend-design\nplugin:\n  name: frontend-design\n  codex: true\n",
            encoding="utf-8",
        )
        # 在 T3 shadow 共用目錄預先放入區塊外的過期 devtools、退役 retired_old、omnikit-legacy，以及 plugin/marketplace 與快取殘留
        (home / ".codex-shadow" / "config.toml").write_text(
            '[mcp_servers.devtools]\ncommand = "OLD"\nargs = ["stale"]\n\n'
            '[mcp_servers.retired_old]\ncommand = "old-bin"\nargs = []\n\n'
            '[mcp_servers.omnikit-legacy]\ncommand = "legacy-bin"\nargs = []\n\n'
            '[marketplaces.omnikit-b40609]\nsource_type = "local"\nsource = "C:\\\\repo"\n\n'
            '[plugins."frontend-design@omnikit-b40609"]\nenabled = true\n',
            encoding="utf-8",
        )
        (home / ".codex-shadow" / "plugins" / "cache" / "omnikit-b40609").mkdir(parents=True)
        edition.set_edition(state, "dev")
        edition.record(state, "devtools", True)

        cli_calls = []
        codex_cli_calls: list[tuple[str, list[str]]] = []
        installed_plugins: dict[str, dict] = {}
        codex_mcps: dict[str, dict] = {
            str(homes.canonical(home / ".codex-shadow")): {
                "devtools": {"command": "OLD", "args": ["stale"]},
                "retired_old": {"command": "old-bin", "args": []},
                "omnikit-legacy": {"command": "legacy-bin", "args": []},
            },
        }

        def fake_runner(cmd, env_map):
            has_ccd = "CLAUDE_CONFIG_DIR" in env_map
            ccd_val = env_map.get("CLAUDE_CONFIG_DIR")
            cli_calls.append((cmd[0], cmd[1:3], has_ccd, ccd_val))
            cdir = ccd_val if has_ccd else str(home / ".claude")
            if cmd[0] == "claude":
                if cmd[1:4] == ["plugin", "list", "--json"]:
                    items = [installed_plugins[cdir]] if cdir in installed_plugins else []
                    return 0, json.dumps(items), ""
                if cmd[1:3] == ["plugin", "install"]:
                    mp_idx = cmd.index("--marketplace") + 1
                    mp_dir = Path(cmd[mp_idx])
                    pjson = json.loads((mp_dir / "plugins" / "omnikit" / ".claude-plugin" / "plugin.json").read_text("utf-8"))
                    installed_plugins[cdir] = {
                        "id": PLUGIN_ID,
                        "version": pjson["version"],
                        "enabled": True,
                        "readFromFolder": str(mp_dir / "plugins" / "omnikit"),
                    }
                    return 0, '{"outcome":"ok"}', ""
                if cmd[1:3] == ["plugin", "enable"] and cdir in installed_plugins:
                    installed_plugins[cdir]["enabled"] = True
                    return 0, "", ""
                if cmd[1:3] == ["plugin", "uninstall"]:
                    installed_plugins.pop(cdir, None)
                    return 0, "", ""
            if cmd[0] == "codex":
                ch = str(homes.canonical(Path(env_map.get("CODEX_HOME") or str(home / ".codex"))))
                codex_cli_calls.append((os.path.normcase(ch), list(cmd[1:])))
                if cmd[1:3] == ["mcp", "list"]:
                    items = [{"name": k, "enabled": True, "transport": v} for k, v in codex_mcps.get(ch, {}).items()]
                    return 0, json.dumps(items), ""
                if cmd[1:3] == ["mcp", "add"]:
                    idx = cmd.index("--")
                    name = cmd[3]
                    codex_mcps.setdefault(ch, {})[name] = {"command": cmd[idx + 1], "args": cmd[idx + 2:]}
                    toml_p = Path(ch) / "config.toml"
                    prev = toml_p.read_text("utf-8") if toml_p.is_file() else ""
                    prev_clean, _ = remove_codex_toml_tables(prev, [("mcp_servers", name)])
                    toml_p.write_text(
                        prev_clean + f'\n[mcp_servers.{name}]\ncommand = {json.dumps(cmd[idx + 1])}\nargs = {json.dumps(cmd[idx + 2:])}\n',
                        encoding="utf-8",
                    )
                    return 0, "", ""
                if cmd[1:3] == ["mcp", "remove"]:
                    name = cmd[3]
                    codex_mcps.get(ch, {}).pop(name, None)
                    toml_p = Path(ch) / "config.toml"
                    if toml_p.is_file():
                        prev = toml_p.read_text("utf-8")
                        cleaned_m, _ = remove_codex_toml_tables(prev, [("mcp_servers", name)])
                        toml_p.write_text(cleaned_m, encoding="utf-8")
                    return 0, "", ""
            return 0, "", ""

        # 故意在父環境放 CLAUDE_CONFIG_DIR 指向 .claude-b，驗證 B1 對 ~/.claude 會移除該變數而非設空字串
        env = Env(home=home, repo=repo, state=state, which=lambda n: n if n in ("claude", "codex", "agy") else None,
                  runner=fake_runner, environ={"CLAUDE_CONFIG_DIR": str(home / ".claude-b")})
        # 先對 shadow 共用目錄跑 check_only，確認能抓出區塊外過期 devtools、retired_old、omnikit-legacy 三項差異
        pre_shadow_diffs = sync_codex_mcp_and_hooks(env, [home / ".codex-shadow"], *load_mcp_manifest_full(repo), check_only=True)
        rc, _ = run_sync(env, profile="default", agents_override=["claude-code", "codex", "antigravity"], take_over=True)
        check("connect 同步三家成功且未產生雜湊帳本 agents.json 或 .omnikit.json",
              rc == 0 and not (state / "agents.json").exists() and not list(home.rglob(LEGACY_MARKER)))
        check("B1 防護：父環境有 CLAUDE_CONFIG_DIR 時，對 ~/.claude 執行 CLI 會移除該環境變數（不設空字串）",
              any(c[0] == "claude" and c[2] is False for c in cli_calls)
              and not any(c[0] == "claude" and c[3] == "" for c in cli_calls))
        check("B8 鏡像：Claude 與 .claude-b 皆有 OmniKit junction，且 ~/.claude 自訂 skill 自動鏡像至 .claude-b、不碰 .claude-mem",
              is_link(home / ".claude" / "skills" / "omnikit-handoff")
              and is_link(home / ".claude-b" / "skills" / "ok")
              and is_link(home / ".claude-b" / "skills" / "my-own-skill")
              and not (home / ".claude-mem" / "CLAUDE.md").exists())
        codex_cfg = tomllib.loads((home / ".codex" / "config.toml").read_text("utf-8"))
        shadow_cfg = tomllib.loads((home / ".codex-shadow" / "config.toml").read_text("utf-8"))
        shadow_norm = os.path.normcase(str(homes.canonical(home / ".codex-shadow")))
        shadow_calls = [args for hnorm, args in codex_cli_calls if hnorm == shadow_norm]
        post_shadow_diffs = sync_codex_mcp_and_hooks(env, [home / ".codex-shadow"], *load_mcp_manifest_full(repo), check_only=True)
        check("B6 Codex：skills junction 與 MCP CLI 就位，且 default_tools_approval_mode 合法寫入 TOML",
              is_link(home / ".codex" / "skills" / "omnikit-handoff")
              and codex_cfg["mcp_servers"]["devtools"].get("default_tools_approval_mode") == "approve")
        check("T3 authOverlay shadow 共用目錄對帳不退步：codex mcp 更新過期 devtools 並清除 retired_old／omnikit-legacy，--check 零假綠燈且絕不呼叫 codex plugin",
              len(pre_shadow_diffs) >= 3
              and post_shadow_diffs == []
              and shadow_cfg["mcp_servers"]["devtools"].get("command") == "cmd"
              and shadow_cfg["mcp_servers"]["devtools"].get("default_tools_approval_mode") == "approve"
              and "retired_old" not in shadow_cfg.get("mcp_servers", {})
              and "omnikit-legacy" not in shadow_cfg.get("mcp_servers", {})
              and any(a[:1] == ["mcp"] for a in shadow_calls)
              and not any(a[:1] == ["plugin"] for a in shadow_calls))

        # 測試撤回與重開個人免問核准時，B6 能乾淨移除 default_tools_approval_mode 且不產生重複鍵
        approvals_cmd(env, revoke=["devtools"])
        codex_cfg_revoked = tomllib.loads((home / ".codex" / "config.toml").read_text("utf-8"))
        approvals_cmd(env, grant=["devtools"])
        codex_cfg_granted = tomllib.loads((home / ".codex" / "config.toml").read_text("utf-8"))
        check("B6 撤回與重開核准：default_tools_approval_mode 原地刪除與加回皆通過 tomllib 驗證",
              "default_tools_approval_mode" not in codex_cfg_revoked["mcp_servers"]["devtools"]
              and codex_cfg_granted["mcp_servers"]["devtools"].get("default_tools_approval_mode") == "approve")
        check("非互動免問核准提示：已決定過時不誤印待決定警告；未決定時明確列出待決定工具與面板提示",
              non_interactive_approval_note(env) is None
              and "devtools" in (non_interactive_approval_note(Env(home=home, repo=repo, state=Path(tmp) / "fresh-st", which=env.which, runner=fake_runner, environ={})) or ""))

        # B5 防護：模擬從 ~/.omnikit/current 觸發 sync，config.json["repo"] 不會被覆寫成 current
        cur_fake = state / "current"
        (cur_fake / "data" / "rules").mkdir(parents=True)
        (cur_fake / "data" / "rules" / "baseline.md").write_text("# 安全底線\n", encoding="utf-8")
        env_from_cur = Env(home=home, repo=cur_fake, state=state, which=env.which, runner=fake_runner, environ={})
        run_sync(env_from_cur, dev=True)
        check("B5 防護：從 ~/.omnikit/current 啟動 sync 時，config.json['repo'] 仍保持真實開發 repo",
              same_path(Path(load_config(state)["repo"]), repo))

        sj = read_json_nobom(home / ".gemini" / "config" / "skills.json")
        inst_sj = read_json_nobom(agy_inst / "config" / "skills.json") if (agy_inst / "config" / "skills.json").is_file() else {"entries": []}
        want_prefix_ok = (lambda p: not p.startswith("/")) if os.name == "nt" else (lambda p: p.startswith("/"))
        check("Antigravity skills.json 使用無前導斜線（Windows C:/...）正斜線路徑並同步至 T3 實例，且薄 plugin 三檔就位",
              any(e["path"].endswith("/engine/skills") and want_prefix_ok(e["path"]) for e in sj["entries"])
              and any(e["path"].endswith("/engine/skills") and want_prefix_ok(e["path"]) for e in inst_sj["entries"])
              and (home / ".gemini" / "config" / "plugins" / "omnikit" / "hooks.json").is_file()
              and (agy_inst / "config" / "plugins" / "omnikit" / "hooks.json").is_file()
              and (os.name != "nt" or "call " in (agy_inst / "config" / "plugins" / "omnikit" / "hooks.json").read_text("utf-8")))
        rc_chk, chk_lines = run_sync(env, check_only=True)
        check("--check 唯讀對帳模式：同步後 0 差異通過", rc_chk == 0 and "一致" in chk_lines[0])

        # P0-2 防護：使用者手動修改受管區塊後，--background 不覆寫手改並保留漂移；前景 sync 才還原
        claude_md_p = home / ".claude" / "CLAUDE.md"
        orig_md = claude_md_p.read_text("utf-8")
        claude_md_p.write_text(orig_md.replace("baseline.md", "baseline.md\n# hand-edit"), encoding="utf-8")
        _, bg_lines = run_sync(env, background=True)
        check("P0-2 防護：sync --background 遇到手改受管區塊時保留不覆寫",
              "# hand-edit" in claude_md_p.read_text("utf-8") and any("外部手改" in ln for ln in bg_lines))
        run_sync(env, background=False)
        check("前景 sync 重新同步並更新快照", "# hand-edit" not in claude_md_p.read_text("utf-8"))

        # MCP 密鑰阻擋測試
        (repo / "data" / "mcp" / "servers.yaml").write_text(
            "servers:\n  bad:\n    command: x\n    env:\n      API_KEY: secret123\n    targets: [claude]\n", encoding="utf-8"
        )
        blocked_secret = False
        try:
            load_mcp_manifest(repo)
        except SystemExit:
            blocked_secret = True
        check("servers.yaml 若寫死 env 密鑰值直接拒絕報錯", blocked_secret)
        (repo / "data" / "mcp" / "servers.yaml").write_text(
            "servers:\n  devtools:\n    command: cmd\n    args: [/c, echo, hi]\n    targets: [claude, codex, antigravity]\n",
            encoding="utf-8",
        )

        # disconnect 乾淨移除，.claude-b 鏡像連結移除且 ~/.claude 使用者自己的 skill 本尊完好無損
        codex_cli_calls.clear()
        disc_lines = disconnect(env)
        shadow_disc_calls = [args for hnorm, args in codex_cli_calls if hnorm == shadow_norm]
        shadow_after_disc = tomllib.loads((home / ".codex-shadow" / "config.toml").read_text("utf-8"))
        check("disconnect：移除所有 OmniKit 連結、鏡像連結與薄 plugin，~/.claude 使用者自訂 skill 本尊完好保留",
              not is_link(home / ".claude" / "skills" / "omnikit-handoff")
              and not is_link(home / ".claude-b" / "skills" / "my-own-skill")
              and not is_link(home / ".codex" / "skills" / "omnikit-handoff")
              and not (agy_inst / "config" / "plugins" / "omnikit").exists()
              and not (state / "claude-marketplace").exists()
              and (home / ".claude" / "skills" / "my-own-skill" / "SKILL.md").is_file())
        check("disconnect 對 T3 shadow 共用目錄照常跑 codex mcp remove、不跑 codex plugin、離線清除 config.toml 外掛／marketplace 並明確回報快取殘留",
              any(a[:2] == ["mcp", "remove"] for a in shadow_disc_calls)
              and not any(a[:1] == ["plugin"] for a in shadow_disc_calls)
              and "omnikit-b40609" not in shadow_after_disc.get("marketplaces", {})
              and "frontend-design@omnikit-b40609" not in shadow_after_disc.get("plugins", {})
              and "devtools" not in shadow_after_disc.get("mcp_servers", {})
              and any("已離線移除" in ln and ".codex-shadow" in ln for ln in disc_lines)
              and any("快取目錄仍保留" in ln and "omnikit-b40609" in ln for ln in disc_lines))

        # Windows npm shim：codex.cmd 應繞過 cmd.exe 直接改用 [node, codex.js]，避免 %APPDATA% 被展開
        if os.name == "nt":
            fake_npm = base / "fake-npm"
            fake_js = fake_npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            fake_js.parent.mkdir(parents=True)
            fake_js.write_text("// stub\n", encoding="utf-8")
            fake_cmd = fake_npm / "codex.cmd"
            fake_cmd.write_text("@echo off\n", encoding="utf-8")
            fake_node = fake_npm / "node.exe"
            fake_node.write_text("", encoding="utf-8")
            shim_env = Env(home=home, repo=repo, state=state,
                           which=lambda n: str(fake_cmd) if n == "codex.cmd" else (str(fake_node) if n == "node" else None))
            check("Windows codex.cmd 繞過 cmd.exe 改以 [node, codex.js] 執行，保留 %APPDATA% 字面值",
                  codex_cli_cmd(shim_env) == [str(fake_node), str(fake_js)])

        # 跨專案 AGENTS.md <-> CLAUDE.md 單一真源橋接自測（含自動補橋接與手寫檔零覆寫保護）
        proj_a = base / "proj_only_agents"
        proj_b = base / "proj_dual_diverged"
        for pd in (proj_a, proj_b):
            pd.mkdir()
            (pd / "AGENTS.md").write_text("# Project Guardrails\n", encoding="utf-8")
        (proj_b / "CLAUDE.md").write_text("# Separate hand-written rules\n", encoding="utf-8")
        (state / "status" / "ProjA").mkdir(parents=True)
        (state / "status" / "ProjA" / "NOW.md").write_text(f"# ProjA\n- 專案路徑：{proj_a}\n", encoding="utf-8")
        (state / "status" / "ProjB").mkdir(parents=True)
        (state / "status" / "ProjB" / "NOW.md").write_text(f"# ProjB\n- 專案路徑：{proj_b}\n", encoding="utf-8")
        b_env = Env(home=home, repo=repo, state=state, runner=fake_runner, environ={})
        b_diffs = sync_project_bridges(b_env, check_only=False)
        check("sync_project_bridges 自動為缺 CLAUDE.md 之專案補上 @AGENTS.md，且絕不覆寫手寫獨立 CLAUDE.md",
              (proj_a / "CLAUDE.md").read_text("utf-8").strip() == "@AGENTS.md"
              and inspect_project_agents_bridge(proj_a)["status"] == "ok"
              and (proj_b / "CLAUDE.md").read_text("utf-8") == "# Separate hand-written rules\n"
              and inspect_project_agents_bridge(proj_b)["status"] == "diverged_dual"
              and any("ProjB" in d or "proj_dual_diverged" in d for d in b_diffs))

        # B9-1 防護：real_env() 預設 environ=None 時，sync_mem_command_and_indexes 不得觸發 dict(None) TypeError
        none_env_state = base / "none_env_state"
        none_env_state.mkdir()
        none_env = Env(home=home, repo=repo, state=none_env_state, environ=None)
        mem_sync_lines = sync_mem_command_and_indexes(none_env, repo, check_only=False)
        check("B9-1 防護：Env(environ=None) 執行 sync_mem_command_and_indexes 不觸發 TypeError 且正常建立啟動檔",
              not any("警告：omnikit-mem 索引重建失敗" in ln for ln in mem_sync_lines)
              and (none_env_state / "bin" / ("omnikit-mem.cmd" if os.name == "nt" else "omnikit-mem")).is_file())

    print(f"\n{'sync.py selftest：全部通過' if not fails else f'sync.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="OmniKit 無帳本同步器（Claude Code、Codex、Antigravity）")
    parser.add_argument("--selftest", action="store_true")
    sub = parser.add_subparsers(dest="command")

    c = sub.add_parser("connect", help="首次接上或重設 agent（install.ps1 用）")
    c.add_argument("--profile", help="同時指定 profile")
    c.add_argument("--agents", help=f"逗號分隔：{','.join(AGENTS)}")
    c.add_argument("--ask", action="store_true", help="相容旗標")
    cg = c.add_mutually_exclusive_group()
    cg.add_argument("--dev", action="store_true", help="直接連結開發 repo（預設使用 ~/.omnikit/current 乾淨副本）")
    cg.add_argument("--no-dev", action="store_true", help="關閉 dev_link，切回 ~/.omnikit/current 乾淨副本")

    s = sub.add_parser("sync", help="依 repo manifest 無狀態對帳同步")
    s.add_argument("--skills", action="store_true")
    s.add_argument("--mcp", action="store_true")
    s.add_argument("--plugins", action="store_true")
    s.add_argument("--projects", action="store_true", help="對帳並為缺 CLAUDE.md 之納管專案補齊 @AGENTS.md 單行橋接")
    s.add_argument("--ask", action="store_true")
    s.add_argument("--check", action="store_true", help="純唯讀對帳模式（有差異 exit 1）")
    s.add_argument("--background", action="store_true", help="背景觸發模式：遇使用者外部手改受管區塊時保留不覆寫")
    sg = s.add_mutually_exclusive_group()
    sg.add_argument("--dev", action="store_true", help="直接連結開發 repo")
    sg.add_argument("--no-dev", action="store_true", help="關閉 dev_link，切回 ~/.omnikit/current 乾淨副本")

    a = sub.add_parser("approvals", help="免問核准同意或撤回")
    a.add_argument("--ask", action="store_true")
    a.add_argument("--grant", action="append", default=[], metavar="名稱")
    a.add_argument("--revoke", action="append", default=[], metavar="名稱")

    sub.add_parser("disconnect", help="移除所有 OmniKit 連結、薄 plugin 與受管區塊")
    sub.add_parser("status", help="印出目前狀態與設定目錄")

    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    env = real_env()
    if args.command == "status":
        return status_cmd(env)
    is_readonly_check = args.command == "sync" and args.check
    moved = statedir.migrate(env.state, environ=env.environ) if (args.command and not is_readonly_check) else statedir.Result(env.state)
    for line in moved.lines():
        print(line)
    if args.command in ("connect", "sync") and not is_readonly_check:
        edition.migrate_legacy_consent(env.state, resolve_real_repo(env.repo, env.state))

    def _dev_arg(ns) -> bool | None:
        if getattr(ns, "dev", False):
            return True
        if getattr(ns, "no_dev", False):
            return False
        return None

    if args.command == "connect":
        wanted_agents = args.agents.split(",") if args.agents else None
        if wanted_agents and (bad := [x for x in wanted_agents if x not in AGENTS]):
            parser.error(f"不認得的 agent：{'、'.join(bad)}")
        rc, lines = run_sync(env, profile=args.profile, agents_override=wanted_agents, take_over=True, dev=_dev_arg(args))
    elif args.command == "sync":
        selective = bool(args.skills or args.mcp or args.plugins or args.projects)
        every = not selective
        rc, lines = run_sync(
            env,
            do_rules=every,
            do_skills=bool(args.skills or every),
            do_mcp=bool(args.mcp or args.plugins or every),
            do_user_plugins=bool(args.plugins or every),
            do_projects=bool(args.projects),
            dev=_dev_arg(args),
            check_only=args.check,
            background=args.background,
        )
    elif args.command == "approvals":
        interactive = _stdin_is_interactive()
        ask_fn = (lambda t: input(f"同意 {t} 免問核准嗎？(y/N)：").strip().lower() in ("y", "yes")) if args.ask and interactive else None
        lines = approvals_cmd(env, ask_fn=ask_fn, grant=args.grant, revoke=args.revoke)
        if args.ask and not interactive:
            note = non_interactive_approval_note(env)
            if note:
                lines.append(note)
        rc = 0
    elif args.command == "disconnect":
        lines = disconnect(env)
        rc = 0
    else:
        parser.print_help()
        return 2

    for line in lines:
        print(line)
    return rc


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
