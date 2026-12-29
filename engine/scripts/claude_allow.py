# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""管理 Claude Code settings.json 的 permissions.allow／permissions.deny（現行＋墓碑清單）與 statusLine，並支援備案 hook 註冊。

2026-11-25 無帳本升級（Fable Stage 2 洞 3 修補）、2026-11-29 補入原生 permissions.deny 雙層安全底線：
- 權限清單擁有權改由 repo 內的現行清單（data/harness/claude-allow.txt、claude-deny.txt）與下架墓碑清單
  （data/harness/claude-allow-retired.txt、claude-deny-retired.txt）決定，不依賴本機雜湊帳本即可安全新增與下架權限。
- permissions.allow（免問放行）仍須使用者逐項同意；permissions.deny（機密檔讀取與禁止 `--no-verify` 底線）屬純防護規則，無條件寫入（可透過 `~/.omnikit/claude-deny-optout.txt` 逐條退出）且絕不覆蓋或誤刪使用者自訂規則。
- 第一次改動某個 settings.json 之前，自動留存一份 settings.json.bak-omnikit 備份。
- 預設搭配 Claude 薄 plugin（--plugin-hooks）：hooks 交由 plugin 的 hooks/hooks.json 提供，
  本腳本自動清掉舊版留在 settings.json hooks 陣列裡的重複 OmniKit hook，只寫 permissions.allow／deny 與 statusLine；
  未傳 --plugin-hooks 時保留直接寫入 hooks 陣列的備案相容性。

用法：uv run engine/scripts/claude_allow.py [--settings <settings.json>] [--record <install-record.json>]
      [--state <資料夾>] [--plugin-hooks] [--uninstall] [--selftest]
"""
import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delegation_gate
import edition
import hook_python
import profiles
import statedir
from file_lock import atomic_write_bytes
from fsretry import flaky, retry

ROOT = Path(__file__).resolve().parents[2]
RECORD = statedir.STATE / "install-record.json"
NUDGE = "session_nudge.py"
WATCH = "home_watch.py"
CLAIM = "claim_check.py"
T3W = "t3_watch.py"
WARROOM = "warroom_hook.py"
MEM = "mem_hook.py"
MEMC = "mem_compact_hook.py"  # 只給 Codex 用：codex_hooks 一支腳本對一個事件，壓縮前另用這支轉進 mem_hook
ANTIROT = "anti_rot.py"
HARNESS = "harness_hooks.py"
DELEGATION = "delegation_gate.py"
OUTPUT_BUDGET = "output_budget.py"  # 只給 Codex 用：codex_hooks 一支腳本對一個事件，Claude／Antigravity 由 harness_hooks.py Stop 呼叫
DONE = "done_check.py"
HOOKS = (("Stop", NUDGE, 10), ("SessionStart", WATCH, 15), ("Stop", CLAIM, 10), ("SessionStart", T3W, 30),
         ("SessionStart", WARROOM, 10), ("SessionStart", MEM, 10), ("Stop", MEM, 10),
         ("PreCompact", ANTIROT, 10), ("SessionStart", ANTIROT, 10),
         ("PreCompact", MEM, 10), ("PostCompact", MEM, 10),  # 壓縮前原文保底；壓縮後把 compact_summary 存成摘要（2.1.76 起）
         ("PreToolUse", HARNESS, 10), ("PreToolUse", DELEGATION, 10), ("PostToolUse", HARNESS, 20), ("Stop", HARNESS, 30),
         ("Stop", DONE, 15), ("SubagentStop", DONE, 15))
MATCHERS = {("PreToolUse", HARNESS): "Bash|PowerShell|Read|Grep|Edit|Write|MultiEdit",
            ("PreToolUse", DELEGATION): delegation_gate.MATCHER,
            ("PostToolUse", HARNESS): "Edit|Write|MultiEdit",
            ("SessionStart", ANTIROT): "compact"}
HOOK_NAMES = {NUDGE: "開新對話提醒", WATCH: "設定目錄檢查", CLAIM: "說做不到查證", T3W: "T3 MCP 斷線防護",
              WARROOM: "戰情台前 3 名", MEM: "跨對話記憶熱頭與增量索引", MEMC: "跨對話記憶壓縮前保底",
              ANTIROT: "防壓縮失真錨點與復原核對",
              DELEGATION: "新派工護欄", HARNESS: "確定性護欄", OUTPUT_BUDGET: "輸出預算守衛", DONE: "完工宣稱檢查"}
SCRIPTS = list(dict.fromkeys(script for _, script, _ in HOOKS))
# 這些事件的 hook 直接用直譯器跑（exec form，見 hook_python.py）；SessionStart 照舊走 uv run：
# home_watch 要在直譯器被移除時還能跑起來，在背景重跑 sync 修好其他 hook
DIRECT_EVENTS = frozenset({"PreToolUse", "PostToolUse", "Stop", "SubagentStop", "PreCompact", "PostCompact"})
# home_watch 不注入開局 additionalContext 且自啟 detached sync --background；設為 async: true 免除開對話阻塞 ~500 ms
# （依 Claude Code hooks 文件，async hook 的 systemMessage 延後於下輪交模型而非即時畫面，過程紀錄於 home_watch.log）
ASYNC_HOOKS = frozenset({("SessionStart", WATCH)})
STATUSLINE_SCRIPT = "dispatch.py"
DEFAULT_OUTPUT_STYLE = "Concise"
GRANT = "uv run engine/scripts/sync.py approvals --grant <名稱>"
LATEST = "Claude 的權限規則、hook 與狀態列已是最新。"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def ensure_first_backup(path: Path) -> None:
    """第一次改動既有 settings.json 之前，保留一份 settings.json.bak-omnikit。"""
    bak = path.with_name(path.name + ".bak-omnikit")
    if path.exists() and not bak.exists():
        retry(shutil.copyfile, path, bak)


def _is_link_path(path: Path) -> bool:
    """偵測路徑是否為符號連結或 Windows reparse point（含目錄 junction）。"""
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def _has_link_in_path(path: Path, stop_at: Path | None = None) -> bool:
    """檢查 path 本身及其所有祖先目錄（若詞法位於 stop_at 之下則停在 stop_at 不含 stop_at）
    是否為符號連結或 Windows reparse point（含 NTFS junction）。呼叫 _is_link_path 保持測試相容。"""
    p = Path(os.path.abspath(str(path)))
    stop_norm: str | None = None
    if stop_at is not None:
        sp = Path(os.path.abspath(str(stop_at)))
        sp_str = os.path.normcase(str(sp)).rstrip("\\/")
        p_str = os.path.normcase(str(p)).rstrip("\\/")
        if p_str == sp_str or p_str.startswith(sp_str + os.sep):
            stop_norm = sp_str
    cur = p
    while True:
        cur_norm = os.path.normcase(str(cur)).rstrip("\\/")
        if stop_norm is not None and cur_norm == stop_norm:
            break
        if _is_link_path(cur):
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def cleanup_settings_backup(settings_path: Path) -> list[str]:
    """對齊 profiles.py 的 .pre-omnikit 規則清理 settings.json.bak-omnikit：
    僅在兩者皆為一般檔案且路徑與祖先皆非連結、且位元組完全相同時刪除備份；
    不同、讀不到、是連結或原設定檔不存在，皆保留備份並印出提示。"""
    bak = settings_path.with_name(settings_path.name + ".bak-omnikit")
    if not os.path.lexists(bak):
        return []
    if _has_link_in_path(bak) or (os.path.lexists(settings_path) and _has_link_in_path(settings_path)):
        return [f"  安裝前的備份還在：{bak}（偵測到連結，未自動刪除，需要的話自己處理）"]
    if not os.path.lexists(settings_path):
        return [f"  安裝前的備份還在：{bak}（原設定檔不存在，未自動刪除，需要的話自己還原）"]
    try:
        st_s = os.lstat(settings_path)
        st_b = os.lstat(bak)
        if not (stat.S_ISREG(st_s.st_mode) and stat.S_ISREG(st_b.st_mode)):
            return [f"  安裝前的備份還在：{bak}（無法比對內容，未自動刪除，需要的話自己合併回去）"]
        same = retry(settings_path.read_bytes) == retry(bak.read_bytes)
    except OSError:
        return [f"  安裝前的備份還在：{bak}（無法讀取比對，未自動刪除，需要的話自己合併回去）"]
    if same:
        try:
            retry(bak.unlink)
            return []
        except OSError:
            return [f"  安裝前的備份還在：{bak}（無法自動刪除，需要的話自己刪除）"]
    return [f"  安裝前的備份還在：{bak}，需要的話自己合併回去"]


def save(path: Path, data: dict, *, backup: bool = True) -> None:
    existing = retry(path.read_bytes) if path.exists() else b""
    newline = "\r\n" if b"\r\n" in existing else "\n"
    has_bom = existing.startswith(b"\xef\xbb\xbf")
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    raw = rendered.replace("\n", newline).encode("utf-8-sig" if has_bom else "utf-8")
    if existing == raw and path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup:
        ensure_first_backup(path)
    tmp = path.with_name(path.name + ".omnikit-tmp")
    try:
        retry(tmp.write_bytes, raw)
        retry(os.replace, tmp, path)
    except OSError:
        retry(path.write_text, rendered, encoding="utf-8-sig" if has_bom else "utf-8", newline=newline)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_lines(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    return [s for s in (line.strip() for line in lines) if s and not s.startswith("#")]


def rules(repo: Path = ROOT) -> list[str]:
    return _read_lines(repo / "data" / "harness" / "claude-allow.txt")


def retired_rules(repo: Path = ROOT) -> list[str]:
    return _read_lines(repo / "data" / "harness" / "claude-allow-retired.txt")


def deny_rules(repo: Path = ROOT) -> list[str]:
    return _read_lines(repo / "data" / "harness" / "claude-deny.txt")


def retired_deny_rules(repo: Path = ROOT) -> list[str]:
    return _read_lines(repo / "data" / "harness" / "claude-deny-retired.txt")


def optout_deny_rules(state: Path | None = None) -> list[str]:
    """使用者明確選擇退出的 deny 規則清單（~/.omnikit/claude-deny-optout.txt）。"""
    base = state if state is not None else statedir.STATE
    return _read_lines(base / "claude-deny-optout.txt")


def is_ours(hook: dict, script: str) -> bool:
    args = hook.get("args")
    return script in hook.get("command", "") or (isinstance(args, list) and any(script in str(a) for a in args))


def is_nudge(hook: dict) -> bool:
    return is_ours(hook, NUDGE)


def hook_command(script: str, scripts_root: Path | None = None) -> str:
    uv = Path(os.environ.get("UV") or shutil.which("uv") or "uv").as_posix()
    sroot = scripts_root or (ROOT / "engine" / "scripts")
    return hook_python.uv_command(uv, (sroot / script).as_posix())


def hook_entry(event: str, script: str, timeout: int, scripts_root: Path | None = None,
               exec_form: bool | None = None) -> dict:
    """Claude Code 的一個 hook 項目。能直接跑就用 exec form（直譯器絕對路徑＋args，不經 shell、不經 uv run），
    否則照舊 `uv run --script`。exec_form=None 時看這台 claude 的版本（2.1.139 起支援）。"""
    sroot = scripts_root or (ROOT / "engine" / "scripts")
    path = sroot / script
    is_async = (event, script) in ASYNC_HOOKS
    if event in DIRECT_EVENTS:
        if exec_form is None:
            exec_form = hook_python.claude_exec_ok()
        py = hook_python.python_for(path) if exec_form else None
        if py:
            ent = hook_python.claude_entry(py, path.as_posix(), timeout)
            if is_async:
                ent["async"] = True
            return ent
    ent: dict = {"type": "command", "command": hook_command(script, scripts_root=scripts_root), "timeout": timeout}
    if is_async:
        ent["async"] = True
    return ent


def same_hook(a: dict, b: dict) -> bool:
    return (a.get("command") == b.get("command")
            and (a.get("args") or None) == (b.get("args") or None)
            and bool(a.get("async")) == bool(b.get("async")))


def nudge_command() -> str:
    return hook_command(NUDGE)


def is_ours_statusline(sl) -> bool:
    if not isinstance(sl, dict):
        return False
    cmd = sl.get("command", "")
    return isinstance(cmd, str) and STATUSLINE_SCRIPT in cmd and "statusline" in cmd


def statusline_command(settings_path: Path, then: str | None = None, scripts_root: Path | None = None) -> str:
    uv = Path(os.environ.get("UV") or shutil.which("uv") or "uv").as_posix()
    sroot = scripts_root or (ROOT / "engine" / "scripts")
    script = (sroot / STATUSLINE_SCRIPT).as_posix()
    cfg_dir = settings_path.parent.as_posix()
    cmd = f'"{uv}" run --quiet --script "{script}" statusline --dir "{cfg_dir}"'
    if then:
        escaped = then.replace("\\", "\\\\").replace('"', '\\"')
        cmd += f' --then "{escaped}"'
    return cmd


def add_statusline(settings: dict, settings_path: Path, entry: dict | None = None,
                   scripts_root: Path | None = None, wrap_existing: bool = True) -> bool:
    cur = settings.get("statusLine")
    entry = entry if isinstance(entry, dict) else {}
    rec = entry.get("claude_statusline") if isinstance(entry.get("claude_statusline"), dict) else None
    if cur is None:
        cmd = statusline_command(settings_path, scripts_root=scripts_root)
        settings["statusLine"] = {"type": "command", "command": cmd}
        entry["claude_statusline"] = {"had_prev": False}
        return True
    if is_ours_statusline(cur):
        prev_cmd = ((rec or {}).get("prev") or {}).get("command") if (rec or {}).get("had_prev") else None
        if prev_cmd is None and '--then "' in cur.get("command", ""):
            return False
        want = statusline_command(settings_path, prev_cmd, scripts_root=scripts_root)
        if cur.get("command") == want and rec is not None:
            return False
        cur["command"] = want
        if rec is None:
            entry["claude_statusline"] = {"had_prev": False}
        return True
    if wrap_existing and isinstance(cur, dict) and cur.get("type") == "command" and isinstance(cur.get("command"), str) and cur["command"].strip():
        prev = dict(cur)
        entry["claude_statusline"] = {"had_prev": True, "prev": prev}
        settings["statusLine"] = {**prev, "command": statusline_command(settings_path, prev["command"], scripts_root=scripts_root)}
        return True
    return False


def remove_statusline(settings: dict, entry: dict | None = None) -> bool:
    cur = settings.get("statusLine")
    if not is_ours_statusline(cur):
        return False
    rec = entry.get("claude_statusline") if isinstance(entry, dict) else None
    if isinstance(rec, dict) and rec.get("had_prev") and isinstance(rec.get("prev"), dict):
        settings["statusLine"] = dict(rec["prev"])
    else:
        settings.pop("statusLine", None)
    return True


def _unwrap_scalar_str(raw: object) -> str | None:
    if isinstance(raw, list) and len(raw) == 1:
        raw = raw[0]
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _unwrap_dict(raw: object) -> dict | None:
    if isinstance(raw, list) and len(raw) == 1:
        raw = raw[0]
    return raw if isinstance(raw, dict) else None


def sync_output_style(settings: dict, entry: dict, wanted: str | None) -> tuple[bool, str]:
    """對帳 Claude Code settings.json 的頂層 outputStyle（官方區分大小寫，如 'Concise'）。
    嚴格精準擁有權：
    - 使用者原本就已顯式設定其他值（或事後手改離開 OmniKit 記錄值）時，絕不覆蓋並釋放擁有權；
    - 使用者原本就自己設了同名值且未經 OmniKit 記錄時，不搶佔擁有權（卸載時不誤刪）；
    - wanted 為 None（開關關閉）時，僅在現值等於 OmniKit 記錄值才安全移除。"""
    target = wanted.strip() if isinstance(wanted, str) and wanted.strip() else None
    prev_managed = _unwrap_scalar_str(entry.get("claude_output_style")) if isinstance(entry, dict) else None
    has_key = "outputStyle" in settings
    cur_raw = settings.get("outputStyle")
    cur_empty = (not has_key) or cur_raw is None or (isinstance(cur_raw, str) and not cur_raw.strip())
    cur = cur_raw.strip() if isinstance(cur_raw, str) and cur_raw.strip() else None

    if target is not None:
        if cur_empty:
            settings["outputStyle"] = target
            entry["claude_output_style"] = target
            return True, "added"
        if cur == target:
            if prev_managed == target:
                entry["claude_output_style"] = target
            else:
                entry.pop("claude_output_style", None)
            return False, "unchanged"
        if prev_managed is not None and cur == prev_managed:
            settings["outputStyle"] = target
            entry["claude_output_style"] = target
            return True, "updated"
        entry.pop("claude_output_style", None)
        return False, "preserved_user"

    if prev_managed is not None and cur == prev_managed:
        settings.pop("outputStyle", None)
        entry.pop("claude_output_style", None)
        return True, "removed"
    entry.pop("claude_output_style", None)
    return False, "unchanged"


def remove_output_style(settings: dict, entry: dict | None = None) -> bool:
    """卸載時僅移除由 OmniKit 寫入且未被使用者修改的 outputStyle。"""
    if not isinstance(entry, dict):
        return False
    prev_managed = _unwrap_scalar_str(entry.get("claude_output_style"))
    if not prev_managed:
        return False
    cur_raw = settings.get("outputStyle")
    if isinstance(cur_raw, str) and cur_raw.strip() == prev_managed:
        settings.pop("outputStyle", None)
        return True
    return False


def _extra_entry_for_path(extra: dict, path: Path) -> dict:
    norm = os.path.normcase(str(path))
    for k, v in extra.items():
        if os.path.normcase(str(k)) == norm:
            unwrapped = _unwrap_dict(v)
            if unwrapped is not None:
                extra[k] = unwrapped
                return unwrapped
    return extra.setdefault(str(path), {})


def apply_output_styles(
    settings_paths: list[Path],
    record_path: Path | None,
    wanted: str | None,
    *,
    check_only: bool = False,
    primary_included: bool = True,
) -> list[str]:
    """同步多個 Claude 設定目錄的 settings.json outputStyle（check_only=True 時純唯讀比對，零寫入）。"""
    if not settings_paths:
        return []
    try:
        record = load(record_path) if record_path else {}
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        return [f"警告：{record_path} 暫時無法讀取（{exc}），略過同步 Claude outputStyle 以避免覆蓋既有紀錄"]
    if not isinstance(record, dict):
        return [f"警告：{record_path} 頂層非 JSON 物件，略過同步 Claude outputStyle 以避免覆蓋既有紀錄"]
    before = json.dumps(record, sort_keys=True)
    extra = _unwrap_dict(record.get("claude_extra"))
    if extra is not None:
        record["claude_extra"] = extra
    elif len(settings_paths) > 1 or not primary_included:
        extra = {}
        record["claude_extra"] = extra

    diffs: list[str] = []
    try:
        for idx, spath in enumerate(settings_paths):
            is_primary = primary_included and idx == 0
            if _has_link_in_path(spath):
                diffs.append(f"警告：{spath} 或其上層目錄為符號連結／junction，略過同步 outputStyle 以避免跨出邊界")
                continue
            if not spath.exists() and (not wanted or not spath.parent.is_dir()):
                if not wanted and not check_only:
                    if is_primary:
                        record.pop("claude_output_style", None)
                    elif isinstance(extra, dict):
                        norm = os.path.normcase(str(spath))
                        for k, v in list(extra.items()):
                            if os.path.normcase(str(k)) == norm:
                                unwrapped = _unwrap_dict(v)
                                if unwrapped is not None:
                                    unwrapped.pop("claude_output_style", None)
                                    extra[k] = unwrapped
                continue
            if is_primary:
                entry = record
            else:
                assert isinstance(extra, dict)
                entry = _extra_entry_for_path(extra, spath)
            try:
                settings = load(spath)
            except ValueError:
                diffs.append(f"警告：{spath} 不是合法 JSON，略過同步 outputStyle")
                continue
            except (OSError, UnicodeDecodeError) as exc:
                diffs.append(f"警告：{spath} 無法讀取（{exc}），略過同步 outputStyle")
                continue
            if not isinstance(settings, dict):
                diffs.append(f"警告：{spath} 頂層非 JSON 物件，略過同步 outputStyle")
                continue
            sim_settings = dict(settings)
            sim_entry = dict(entry)
            changed, action = sync_output_style(sim_settings, sim_entry, wanted)
            if not changed:
                if not check_only:
                    entry.clear()
                    entry.update(sim_entry)
                continue
            if not check_only:
                try:
                    save(spath, sim_settings, backup=entry.get("claude_original_sha256", True) is not None)
                except OSError as exc:
                    diffs.append(f"警告：{spath} 無法寫入 outputStyle（{exc}），已略過")
                    continue
                entry.clear()
                entry.update(sim_entry)
            if action in ("added", "updated"):
                diffs.append(f"設定 Claude outputStyle={sim_settings['outputStyle']}：{spath}")
            elif action == "removed":
                diffs.append(f"移除 OmniKit 設定的 Claude outputStyle：{spath}")
    finally:
        if not check_only:
            if "claude_extra" in record and isinstance(record["claude_extra"], dict):
                record["claude_extra"] = {p: e for p, e in record["claude_extra"].items() if e}
                if not record["claude_extra"]:
                    del record["claude_extra"]
            if record_path and json.dumps(record, sort_keys=True) != before:
                save(record_path, record, backup=False)
    return diffs


def add_hook(settings: dict, event: str, script: str, timeout: int, scripts_root: Path | None = None,
             exec_form: bool | None = None) -> bool:
    want = hook_entry(event, script, timeout, scripts_root=scripts_root, exec_form=exec_form)
    groups = settings.setdefault("hooks", {}).setdefault(event, [])
    ours = [h for group in groups for h in group.get("hooks", []) if is_ours(h, script)]
    if ours and all(same_hook(h, want) for h in ours):
        return False
    for h in ours:
        h["command"] = want["command"]
        if "args" in want:
            h["args"] = list(want["args"])
        else:
            h.pop("args", None)
        if want.get("async"):
            h["async"] = True
        else:
            h.pop("async", None)
    if not ours:
        group = {"hooks": [dict(want)]}
        if MATCHERS.get((event, script)):
            group = {"matcher": MATCHERS[(event, script)], **group}
        groups.append(group)
    return True


def add_hooks(settings: dict, scripts_root: Path | None = None, exec_form: bool | None = None) -> bool:
    changed = False
    for event, script, timeout in HOOKS:
        changed = add_hook(settings, event, script, timeout, scripts_root=scripts_root, exec_form=exec_form) or changed
    return changed


def remove_hooks(settings: dict, scripts=SCRIPTS) -> bool:
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in dict.fromkeys(e for e, _, _ in HOOKS if e in hooks):
        groups = hooks[event]
        kept = [{**g, "hooks": [h for h in g.get("hooks", []) if not any(is_ours(h, s) for s in scripts)]}
                for g in groups]
        kept = [g for g in kept if g["hooks"]]
        if kept == groups:
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if changed and not hooks:
        del settings["hooks"]
    return changed


def _drop_perm(settings: dict, key: str, drop: set) -> None:
    perms = settings.get("permissions")
    if not isinstance(perms, dict) or key not in perms:
        return
    cur = perms.get(key) or []
    if not isinstance(cur, list):
        return
    perms[key] = [r for r in cur if r not in drop]
    if not perms[key]:
        del perms[key]
    if not perms:
        del settings["permissions"]


def drop_allow(settings: dict, drop: set) -> None:
    _drop_perm(settings, "allow", drop)


def drop_deny(settings: dict, drop: set) -> None:
    _drop_perm(settings, "deny", drop)


def extra_entries(record: dict) -> dict:
    extra = _unwrap_dict(record.get("claude_extra"))
    if not isinstance(extra, dict):
        return {}
    out = {}
    for k, v in extra.items():
        unwrapped = _unwrap_dict(v)
        if unwrapped is not None:
            out[k] = unwrapped
    return out


def _restore_settings_bytes(path: Path, settings: dict, entry: dict) -> bool:
    """只採用這次安裝前的原檔，移除受管欄位後有任何內容變動就保留使用者的新設定。"""
    backup = path.with_name(path.name + ".bak-omnikit")
    if (
        not entry.get("claude_original_sha256")
        or _has_link_in_path(path)
        or _has_link_in_path(backup)
        or not backup.is_file()
    ):
        return False
    try:
        raw = retry(backup.read_bytes)
        if hashlib.sha256(raw).hexdigest() != entry["claude_original_sha256"]:
            return False
        # Python 的 True == 1，須區分 JSON 的型別。
        original = json.loads(raw)
        # 移除最後一條受管規則時會一併刪掉容器。比對前只補回原本就空的欄位。
        candidate = dict(settings)
        for section in ("hooks", "permissions"):
            if isinstance(original.get(section), dict) and isinstance(candidate.get(section, {}), dict):
                values = dict(candidate.get(section, {}))
                for key, value in original[section].items():
                    if value == []:
                        values.setdefault(key, [])
                if values or not original[section]:
                    candidate[section] = values
        if json.dumps(original, sort_keys=True) != json.dumps(candidate, sort_keys=True):
            return False
    except (OSError, ValueError):
        return False
    current = retry(path.read_bytes)
    if current != raw:
        if settings and json.loads(current) != settings:
            return False
        atomic_write_bytes(path, raw)
    return True


_MODERN_RECORD_KEYS = ("claude_original_sha256", "claude_deny", "claude_statusline", "claude_output_style")
_LEGACY_MANAGED_KEYS = ("claude_allow", "claude_deny", "claude_hooks", "claude_statusline", "claude_output_style")


def _preexisting_allow_from_backup(settings_path: Path) -> set[str]:
    """若安裝前備份存在且非連結，回傳原檔原本就已存在的 permissions.allow，避免退回舊清單時誤刪。"""
    bak = settings_path.with_name(settings_path.name + ".bak-omnikit")
    if not os.path.lexists(bak) or _has_link_in_path(bak) or not bak.is_file():
        return set()
    try:
        doc = load(bak)
        perms = doc.get("permissions") if isinstance(doc, dict) else None
        allow = perms.get("allow") if isinstance(perms, dict) else None
        return {r for r in allow if isinstance(r, str)} if isinstance(allow, list) else set()
    except (OSError, ValueError, UnicodeDecodeError):
        return set()


def uninstall_one(settings_path: Path, entry: dict | None = None, repo: Path = ROOT) -> list:
    if _has_link_in_path(settings_path):
        out = [f"略過 {settings_path}：路徑或其上層目錄為符號連結／junction，避免跨出邊界"]
        if not _has_link_in_path(settings_path.parent):
            out.extend(cleanup_settings_backup(settings_path))
        return out
    has_entry = isinstance(entry, dict) and bool(entry)
    entry = entry if isinstance(entry, dict) else {}
    # v1.0.0 起只要納管過就會寫入 claude_deny（即使是 []）或 statusline/output_style/original_sha256，
    # 且只有在實際新增 allow 時才記 claude_allow；若已含現代鍵卻無 claude_allow，代表未加過 allow，絕不盲刪既有權限。
    if any(k in entry for k in _MODERN_RECORD_KEYS):
        legacy_rules: list[str] = []
    else:
        preexisting = _preexisting_allow_from_backup(settings_path)
        legacy_rules = [r for r in (rules(repo) + retired_rules(repo)) if r not in preexisting]
    ours = set(entry.get("claude_allow") or legacy_rules)
    # 安全拒絕規則精準擁有權：只移除 OmniKit 自己曾寫入並記錄於 claude_deny 的項目；
    # 若為空陣列（代表使用者安裝前自己就有同名規則）或從未記錄此目錄（entry is None），絕不盲刪使用者自訂防護。
    has_deny_rec = "claude_deny" in entry
    raw_rec_deny = entry.get("claude_deny")
    ours_deny = set(raw_rec_deny) if has_deny_rec and isinstance(raw_rec_deny, list) else set()
    try:
        settings = load(settings_path)
    except (ValueError, OSError, UnicodeDecodeError):
        msg = (f"{settings_path} 不是合法的 JSON 或無法讀取，沒有動；"
               f"請自己拿掉 {', '.join(sorted(ours | ours_deny))} 與 hooks 裡的 {'、'.join(SCRIPTS)}")
        bak = settings_path.with_name(settings_path.name + ".bak-omnikit")
        out = [msg]
        if os.path.lexists(bak):
            out.append(f"  安裝前的備份還在：{bak}（原設定檔無法讀取，未自動刪除，需要的話自己合併回去）")
        return out
    perms = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
    allow = perms.get("allow") if isinstance(perms.get("allow"), list) else []
    deny = perms.get("deny") if isinstance(perms.get("deny"), list) else []
    removed = [r for r in allow if r in ours]
    removed_deny = [r for r in deny if r in ours_deny]
    scripts_to_rm = entry.get("claude_hooks") or SCRIPTS
    hook_removed = remove_hooks(settings, scripts_to_rm) if ("claude_hooks" in entry or not has_entry) else False
    sl_removed = remove_statusline(settings, entry) if ("claude_statusline" in entry or not has_entry) else False
    style_removed = remove_output_style(settings, entry)
    lines = []
    if not has_deny_rec and deny:
        known = set(deny_rules(repo) + retired_deny_rules(repo))
        if any(r in known for r in deny):
            lines.append(f"保留未記錄目錄的 permissions.deny（{settings_path}），避免誤刪自訂安全規則；如須移除請手動檢視")
    if not (removed or removed_deny or hook_removed or sl_removed or style_removed):
        lines.extend(cleanup_settings_backup(settings_path))
        return lines
    if removed:
        drop_allow(settings, ours)
    if removed_deny:
        drop_deny(settings, ours_deny)
    if settings:
        save(settings_path, settings, backup=False)
    elif settings_path.exists():
        # 使用者原有的空物件也要保留。
        restored = _restore_settings_bytes(settings_path, settings, entry)
        if not restored:
            settings_path.unlink()
    if settings:
        _restore_settings_bytes(settings_path, settings, entry)
    if removed:
        lines.append(f"已移除 Claude 的權限規則（{settings_path}）：{', '.join(removed)}")
    if removed_deny:
        lines.append(f"已移除 Claude 的安全拒絕規則（{settings_path}）：{', '.join(removed_deny)}")
    if hook_removed:
        lines.append(f"已移除 OmniKit 的 hook（{settings_path}）")
    if sl_removed:
        lines.append(f"已還原或移除 OmniKit 的狀態列設定（{settings_path}）")
    if style_removed:
        lines.append(f"已移除 OmniKit 設定的 Claude outputStyle（{settings_path}）")
    lines.extend(cleanup_settings_backup(settings_path))
    return lines


def uninstall(settings_path: Path, record: dict, extra_paths=(), repo: Path = ROOT) -> int:
    lines = uninstall_one(settings_path, record, repo=repo)
    seen = {os.path.normcase(str(settings_path))}
    for path, entry in extra_entries(record).items():
        seen.add(os.path.normcase(str(path)))
        lines += uninstall_one(Path(path), entry, repo=repo)
    for p in extra_paths:
        if os.path.normcase(str(p)) not in seen:
            lines += uninstall_one(Path(p), None, repo=repo)
    for line in lines or ["沒有要移除的 Claude 權限規則或 hook。"]:
        print(line)
    return 0


def apply_one(settings_path: Path, entry: dict, listed: list, wanted: list, retired: list = (),
              plugin_hooks: bool = False, scripts_root: Path | None = None,
              deny_wanted: list = (), deny_retired: list = (), deny_optout: set = frozenset()):
    """套用現行權限（allow＋deny）＋墓碑移除＋狀態列；plugin_hooks=True 時移除舊版 settings.json 內的重複 OmniKit hooks。"""
    settings = load(settings_path)
    if not isinstance(settings, dict):
        raise TypeError(f"{settings_path} 頂層非 JSON 物件")
    if "claude_original_sha256" not in entry:
        # 舊版已接管的目錄以首次備份為準。移除仍須通過內容、型別與雜湊三項比對。
        original = settings_path
        backup = settings_path.with_name(settings_path.name + ".bak-omnikit")
        if any(key in entry for key in _LEGACY_MANAGED_KEYS) and backup.is_file() and not _has_link_in_path(backup):
            original = backup
        entry["claude_original_sha256"] = (
            hashlib.sha256(retry(original.read_bytes)).hexdigest()
            if original.is_file() and not _has_link_in_path(original) else None
        )
    perms = settings.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
    allow = list(perms.get("allow")) if isinstance(perms.get("allow"), list) else []
    added = [r for r in wanted if r not in allow]
    recorded = entry.setdefault("claude_allow", [])
    retired_set = set(retired)
    withdrawn = [
        r for r in allow
        if (r in retired_set) or (r in listed and r not in wanted and r in recorded)
    ]
    if added:
        if not isinstance(settings.get("permissions"), dict):
            settings["permissions"] = {}
        p = settings["permissions"]
        if not isinstance(p.get("allow"), list):
            p["allow"] = []
        p["allow"].extend(added)
    if withdrawn:
        drop_allow(settings, set(withdrawn))

    deny = list(perms.get("deny")) if isinstance(perms.get("deny"), list) else []
    deny_retired_set = set(deny_retired)
    deny_optout_set = set(deny_optout)
    deny_recorded = list(entry.get("claude_deny")) if isinstance(entry.get("claude_deny"), list) else []
    deny_recorded_set = set(deny_recorded)
    deny_added = [r for r in deny_wanted if r not in deny and r not in deny_retired_set and r not in deny_optout_set]
    # 墓碑與 opt-out 清理只動 OmniKit 曾自己寫入的條目，絕不誤刪使用者安裝前就自己寫的同名 deny
    deny_withdrawn = [r for r in deny if r in deny_recorded_set and (r in deny_retired_set or r in deny_optout_set)]
    if deny_added:
        if not isinstance(settings.get("permissions"), dict):
            settings["permissions"] = {}
        p = settings["permissions"]
        if not isinstance(p.get("deny"), list):
            p["deny"] = []
        p["deny"].extend(deny_added)
    if deny_withdrawn:
        drop_deny(settings, set(deny_withdrawn))

    if plugin_hooks:
        hooked = remove_hooks(settings, SCRIPTS)
        entry.pop("claude_hooks", None)
    else:
        hooked = add_hooks(settings, scripts_root=scripts_root)
        if hooked:
            entry["claude_hooks"] = SCRIPTS
    statuslined = add_statusline(
        settings, settings_path, entry, scripts_root=scripts_root, wrap_existing=not plugin_hooks
    )
    if added or withdrawn or deny_added or deny_withdrawn or hooked or statuslined:
        save(settings_path, settings, backup=entry["claude_original_sha256"] is not None)
    recorded.extend(r for r in added if r not in recorded)
    entry["claude_allow"] = [r for r in recorded if r not in withdrawn]
    if not entry["claude_allow"]:
        del entry["claude_allow"]
    # 永遠保留 claude_deny 鍵（即使是 []），以區分「OmniKit 已納管但一條未加」與「從未納管的目錄」
    deny_recorded.extend(r for r in deny_added if r not in deny_recorded)
    entry["claude_deny"] = [r for r in deny_recorded if r not in deny_withdrawn]
    return added, withdrawn, deny_added, deny_withdrawn, hooked, statuslined


def apply(settings_path: Path | None, record_path: Path | None, state: Path, repo: Path = ROOT, git=edition.hooks_path,
          extra_settings=(), plugin_hooks: bool | set[str] = False, scripts_root: Path | None = None) -> list:
    try:
        record = load(record_path) if record_path else {}
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        return [f"警告：{record_path} 暫時無法讀取或非合法 JSON（{exc}），略過同步 Claude 權限與 hook"]
    if not isinstance(record, dict):
        return [f"警告：{record_path} 頂層非 JSON 物件，略過同步 Claude 權限與 hook"]
    before = json.dumps(record, sort_keys=True)
    if "claude_extra" in record:
        unwrapped_extra = _unwrap_dict(record.get("claude_extra"))
        if unwrapped_extra is not None:
            record["claude_extra"] = unwrapped_extra
        else:
            record.pop("claude_extra", None)
    allowed = edition.approver(state, repo, git)
    listed = rules(repo)
    retired = retired_rules(repo)
    wanted = [r for r in listed if r not in retired and allowed(edition.tool_of(r))]
    deny_retired = retired_deny_rules(repo)
    deny_optout = set(optout_deny_rules(state))
    deny_wanted = [r for r in deny_rules(repo) if r not in set(deny_retired) and r not in deny_optout]

    lines = []
    pending = list(dict.fromkeys(edition.tool_of(r) for r in listed if r not in wanted and r not in retired
                                 and edition.decided(state, edition.tool_of(r)) is None))
    if pending:
        lines.append(f"免問核准：{'、'.join(pending)} 還沒問過你，Claude Code 的權限規則沒有加；要同意就執行 {GRANT}")
    targets = [(settings_path, record, "")] if settings_path is not None else []
    if extra_settings:
        extra = _unwrap_dict(record.get("claude_extra"))
        if extra is None:
            extra = {}
        record["claude_extra"] = extra
        targets += [(Path(p), _extra_entry_for_path(extra, Path(p)), f"（{Path(p).parent}）") for p in extra_settings]
    changed = []
    for path, entry, where in targets:
        use_plug = (
            os.path.normcase(str(path.parent.resolve())) in plugin_hooks
            if isinstance(plugin_hooks, set)
            else bool(plugin_hooks)
        )
        try:
            added, withdrawn, deny_added, deny_withdrawn, hooked, statuslined = apply_one(
                path, entry, listed, wanted, retired=retired, plugin_hooks=use_plug, scripts_root=scripts_root,
                deny_wanted=deny_wanted, deny_retired=deny_retired, deny_optout=deny_optout,
            )
        except (ValueError, TypeError, OSError, UnicodeDecodeError) as exc:
            changed.append(f"警告：{path} 無法讀取或非合法 JSON（{exc}），略過同步 Claude 權限與 hook")
            continue
        if withdrawn:
            changed.append(f"已拿掉沒有同意或已下架的 Claude 權限規則{where}：{', '.join(withdrawn)}")
        if added:
            changed.append(f"已加入 Claude 的權限規則{where}：{', '.join(added)}")
        if deny_withdrawn:
            changed.append(f"已拿掉已下架的 Claude 安全拒絕規則{where}：{', '.join(deny_withdrawn)}")
        if deny_added:
            changed.append(f"已加入 Claude 的安全拒絕底線（permissions.deny，{len(deny_added)} 條）{where}")
        if hooked:
            if use_plug:
                changed.append(f"已清理 settings.json 舊版重複 hook（改由薄 plugin 提供）{where}")
            else:
                changed.append(f"已註冊 OmniKit 的 hook（Stop 開新對話提醒與說做不到查證、SessionStart 設定目錄檢查、T3 MCP 斷線防護與戰情台前 3 名、PreToolUse／PostToolUse／Stop 確定性護欄、Stop／SubagentStop 完工宣稱檢查）{where}")
        if statuslined:
            changed.append(f"已接上 OmniKit 狀態列額度快照（dispatch.py statusline）{where}")
    if "claude_extra" in record and isinstance(record["claude_extra"], dict):
        record["claude_extra"] = {p: e for p, e in record["claude_extra"].items() if e}
        if not record["claude_extra"]:
            del record["claude_extra"]
    if record_path and json.dumps(record, sort_keys=True) != before:
        save(record_path, record, backup=False)
    if not changed:
        return [LATEST, *lines]
    return [*[c for c in changed if not c.startswith("已註冊")], *lines, *[c for c in changed if c.startswith("已註冊")]]


def selftest() -> int:
    failures = []

    def check(label, ok):
        print(f"{'通過' if ok else '失敗'}：{label}")
        if not ok:
            failures.append(label)

    os.environ.setdefault("UV", sys.executable)
    no_git = lambda _repo: ""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        repo, state = tmp / "repo", tmp / "state"
        settings, record = tmp / "home" / ".claude" / "settings.json", state / "install-record.json"
        (repo / "data" / "harness").mkdir(parents=True)
        (repo / "data" / "harness" / "claude-allow.txt").write_text(
            "# 註解\nmcp__chrome_devtools\nmcp__other__click\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-allow-retired.txt").write_text(
            "# 墓碑\nmcp__legacy_old\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny.txt").write_text(
            "# 底線\nRead(.env)\nBash(git commit --no-verify*)\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny-retired.txt").write_text(
            "# 墓碑\nRead(.old_secret)\n", encoding="utf-8")
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({
            "model": "x",
            "permissions": {
                "allow": ["Bash(ls)", "mcp__legacy_old"],
                "deny": ["Bash(custom-danger)", "Read(.old_secret)"],
            },
        }), encoding="utf-8")

        def run(**kw):
            return apply(settings, record, state, repo, no_git, **kw)

        with flaky(os, "replace", times=2, match=lambda _s, d, *_: Path(d) == settings) as st:
            lines = run()
        allow = load(settings)["permissions"]["allow"]
        deny = load(settings)["permissions"]["deny"]
        check("settings.json 首次修改先留 .bak-omnikit 備份，防毒鎖檔時重試成功",
              (settings.parent / "settings.json.bak-omnikit").is_file() and st.calls == 3)
        check("墓碑清單裡的舊權限自動移除，使用者自己的 Bash(ls) 保留；還沒問過的先不加",
              allow == ["Bash(ls)"] and any("還沒問過你" in line and "chrome_devtools、other" in line for line in lines))
        check("安全拒絕底線寫入且不誤刪使用者安裝前自訂的同名墓碑（A4）",
              deny == ["Bash(custom-danger)", "Read(.old_secret)", "Read(.env)", "Bash(git commit --no-verify*)"]
              and load(record).get("claude_deny") == ["Read(.env)", "Bash(git commit --no-verify*)"])
        # opt-out 退出機制（B1）：使用者把 Read(.env) 加入 claude-deny-optout.txt，下次 apply 撤回 OmniKit 加的那條且不再加回
        (state / "claude-deny-optout.txt").write_text("Read(.env)\n", encoding="utf-8")
        run()
        check("退出機制（claude-deny-optout.txt）：撤回 OmniKit 加的規則且不重寫",
              "Read(.env)" not in load(settings)["permissions"]["deny"]
              and "Bash(git commit --no-verify*)" in load(settings)["permissions"]["deny"])
        (state / "claude-deny-optout.txt").unlink()
        run()
        check("取消退出後重新補回規則", "Read(.env)" in load(settings)["permissions"]["deny"])
        check("未同意免問時：hook 照樣註冊，其他設定不動",
              any(is_nudge(h) for g in load(settings)["hooks"]["Stop"] for h in g["hooks"])
              and load(settings)["model"] == "x")

        edition.record(state, "chrome_devtools", True)
        edition.record(state, "other", False)
        run()
        check("同意 chrome_devtools：只加它", load(settings)["permissions"]["allow"] == ["Bash(ls)", "mcp__chrome_devtools"])
        check("重跑：已是最新", run()[0] == LATEST)

        # plugin_hooks 模式：清掉 settings.json 裡的重複 OmniKit hooks，保留使用者自己的 hook
        doc_m = load(settings)
        doc_m["hooks"]["SessionStart"].insert(0, {"hooks": [{"type": "command", "command": "mine.sh"}]})
        save(settings, doc_m)
        run(plugin_hooks=True)
        after_p = load(settings)
        check("plugin_hooks 模式：移除 settings.json 內 OmniKit hooks，保留使用者自訂 mine.sh",
              list(after_p["hooks"].keys()) == ["SessionStart"]
              and [h["command"] for g in after_p["hooks"]["SessionStart"] for h in g["hooks"]] == ["mine.sh"])

        edition.set_edition(state, "dev")
        edition.record(state, "other", True)
        extra_dir = tmp / "home" / ".claude-b" / "settings.json"
        extra_dir.parent.mkdir(parents=True, exist_ok=True)
        extra_dir.write_text(json.dumps({"permissions": {"allow": ["Bash(git status)"], "deny": ["Bash(my-deny)"]},
                                   "statusLine": {"type": "command", "command": "my-status.sh"}}), encoding="utf-8")
        record2 = state / "record2.json"
        apply(settings, record2, state, repo, no_git, extra_settings=[extra_dir])
        check("已授權之其他設定目錄：allow／deny 規則、hook 與串接 statusLine 皆寫入",
              load(extra_dir)["permissions"]["allow"] == ["Bash(git status)", "mcp__chrome_devtools", "mcp__other__click"]
              and load(extra_dir)["permissions"]["deny"] == ["Bash(my-deny)", "Read(.env)", "Bash(git commit --no-verify*)"]
              and is_ours_statusline(load(extra_dir)["statusLine"]))
        uninstall(settings, load(record2), repo=repo)
        check("移除後使用者 allow／deny 與原 statusLine 完整還原",
              load(extra_dir) == {"permissions": {"allow": ["Bash(git status)"], "deny": ["Bash(my-deny)"]},
                            "statusLine": {"type": "command", "command": "my-status.sh"}})

        # A1：使用者安裝前就已經自己寫好全部同名 deny -> apply 保留空陣列 claude_deny: [] -> uninstall 零誤刪
        pre = tmp / "home" / ".claude-pre" / "settings.json"
        pre.parent.mkdir(parents=True, exist_ok=True)
        pre.write_text(json.dumps({"permissions": {"deny": ["Read(.env)", "Bash(git commit --no-verify*)"]}}), encoding="utf-8")
        rec_pre = state / "rec_pre.json"
        apply(pre, rec_pre, state, repo, no_git)
        check("A1 原本已有全部同名 deny 時記錄 claude_deny: []", load(rec_pre).get("claude_deny") == [])
        uninstall(pre, load(rec_pre), repo=repo)
        check("A1 移除時完整保留使用者原本的同名 deny",
              load(pre).get("permissions", {}).get("deny") == ["Read(.env)", "Bash(git commit --no-verify*)"])

        # A2：從未被 OmniKit 納管過的額外目錄 -> uninstall 絕不刪使用者自訂 deny
        untracked = tmp / "home" / ".claude-untracked" / "settings.json"
        untracked.parent.mkdir(parents=True, exist_ok=True)
        untracked.write_text(json.dumps({"permissions": {"deny": ["Read(.env)", "Bash(mine)"]}}), encoding="utf-8")
        uninstall(settings, {}, extra_paths=[untracked], repo=repo)
        check("A2 未納管目錄於 uninstall 時不誤刪使用者 deny",
              load(untracked).get("permissions", {}).get("deny") == ["Read(.env)", "Bash(mine)"])

        # A5／N2：permissions.deny 為 null 或 permissions 本身為 null 不拋例外
        null_s = tmp / "home" / ".claude-null" / "settings.json"
        null_s.parent.mkdir(parents=True, exist_ok=True)
        null_s.write_text(json.dumps({"permissions": {"allow": None, "deny": None}}), encoding="utf-8")
        apply(null_s, state / "rec_null.json", state, repo, no_git)
        check("A5 permissions.deny 為 null 時正常寫入不拋例外",
              load(null_s)["permissions"]["deny"] == ["Read(.env)", "Bash(git commit --no-verify*)"])
        null_p = tmp / "home" / ".claude-nullp" / "settings.json"
        null_p.parent.mkdir(parents=True, exist_ok=True)
        null_p.write_text(json.dumps({"permissions": None}), encoding="utf-8")
        apply(null_p, state / "rec_nullp.json", state, repo, no_git)
        check("N2 permissions 本身為 null 時正常寫入不拋 AttributeError",
              load(null_p)["permissions"]["deny"] == ["Read(.env)", "Bash(git commit --no-verify*)"])

        # N7：OmniKit 記錄過的規則移入墓碑後正向移除，使用者自訂保留
        (repo / "data" / "harness" / "claude-deny.txt").write_text("Read(.env)\n", encoding="utf-8")
        (repo / "data" / "harness" / "claude-deny-retired.txt").write_text(
            "Read(.old_secret)\nBash(git commit --no-verify*)\n", encoding="utf-8")
        apply(null_p, state / "rec_nullp.json", state, repo, no_git)
        check("N7 OmniKit 曾寫入之規則進入墓碑後自動清除且更新 claude_deny 紀錄",
              load(null_p)["permissions"]["deny"] == ["Read(.env)"]
              and load(state / "rec_nullp.json")["claude_deny"] == ["Read(.env)"])

    print(f"\n{'全部通過' if not failures else f'{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", type=Path, default=None)
    parser.add_argument("--record", type=Path, default=RECORD)
    parser.add_argument("--state", type=Path, default=RECORD.parent)
    parser.add_argument("--plugin-hooks", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    extra = () if args.settings else [h / "settings.json" for h in profiles.claude_homes()]
    if args.uninstall:
        return uninstall(args.settings or Path.home() / ".claude" / "settings.json", load(args.record), extra_paths=extra)
    for line in apply(args.settings or Path.home() / ".claude" / "settings.json", args.record, args.state,
                      extra_settings=extra, plugin_hooks=args.plugin_hooks):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
