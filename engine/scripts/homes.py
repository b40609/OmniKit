# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""找出這台每個 agent 實際在用的設定目錄（明確清單制，不使用 ~/.claude* 萬用字元掃描）。

為什麼改用明確清單（2026-11-25 Fable Stage 2 洞 2 修補）：
萬用字元掃描（如 ~/.claude*）容易誤中其他工具的資料目錄（如 ~/.claude-mem）或設定檔（~/.claude.json）。
因此 Claude Code 與 Codex 的額外設定目錄只從三個確定性來源讀取：
1. 目前行程的環境變數：CLAUDE_CONFIG_DIR、CODEX_HOME
2. OmniKit 本機設定檔：~/.omnikit/config.json 的 claude_homes、codex_homes 陣列
3. T3 Code 設定檔（~/.t3/userdata/settings.json）明確宣告的 providerInstances config.homePath

T3 Code 的 Antigravity 實例：
每個實例的設定目錄為 ~/.t3/userdata/providers/antigravity/<sha256(實例 id)>。
同步器透過列舉 providers/antigravity/ 底下的實例目錄與 settings.json 宣告實例取聯集；
若 ~/.t3 存在且已初始化，卻列舉到 0 個 Antigravity 實例目錄，回報異常不沉默。

用法：uv run engine/scripts/homes.py          列出找到的設定目錄
      uv run engine/scripts/homes.py --selftest
"""
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()
AGENTS = ("claude-code", "codex", "antigravity")
DEFAULTS = {"claude-code": ".claude", "codex": ".codex", "antigravity": ".gemini"}
ENV_VARS = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
# 指向使用者真設定／狀態資料夾的環境變數：換成隔離家目錄時一律拿掉，免得寫回真設定或穿透父狀態目錄
CONFIG_ENV_VARS = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "T3CODE_HOME",
    "OMNIKIT_STATE_DIR",
    "OMNIKIT_STATE",
    "OMNIKIT_AUTOSCAN_HOME",
)
T3_DRIVERS = {"claudeAgent": "claude-code", "codex": "codex", "antigravity": "antigravity"}
T3_DEFAULT_ANTIGRAVITY = "antigravity"
# T3 Code CodexHomeLayout.ts 一手實證（2026-12-01/02，server.asar）：
# SHADOW_LOCAL_ENTRY_NAMES 僅排除 log/memories/tmp/.DS_Store（漏列 .tmp、.sandbox、*.sqlite*），
# materializeCodexShadowHome 亦固定確保 KNOWN_SHARED_DIRECTORIES 皆為 symlink；
# 只要 sharedHomePath 頂層項目或 KNOWN_SHARED_DIRECTORIES 與 shadow/ 的同名實體檔／目錄重疊，就會炸 CodexShadowHomeEntryConflictError。
T3_CODEX_KNOWN_SHARED_DIRS = frozenset({
    "sessions", "archived_sessions", "sqlite", "shell_snapshots",
    "worktrees", "skills", "plugins", "cache", "logs",
    "mcp-oauth-locks", "thread-writer-locks",
})
T3_CODEX_SHADOW_LOCAL = frozenset({"log", "memories", "tmp", ".DS_Store"})
T3_CODEX_PRIVATE_ENTRIES = frozenset({"auth.json", "auth.lock", "models_cache.json"})
T3_CODEX_REPLACEABLE_ENTRIES = frozenset({"mcp-oauth-locks", "thread-writer-locks", ".sqlite-maintenance.lock"})
T3_CODEX_MODELS_CACHE_RE = re.compile(r"^models_cache\.[^.]+\.json$")


@dataclass(frozen=True)
class Found:
    agent: str
    path: Path
    source: str
    writable: bool = True
    instance: str | None = None

    @property
    def key(self):
        return key(self.agent, self.path)


def key(agent, path):
    return f"{agent}@{path}"


def expand_home(value, home):
    value = value.strip()
    if value == "~" or value.startswith(("~/", "~\\")):
        return home / value[2:] if len(value) > 1 else home
    return Path(os.path.expandvars(value))


def canonical(path):
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def state_dir_for(home, environ=None):
    environ = os.environ if environ is None else environ
    override = environ.get("OMNIKIT_STATE_DIR", "").strip()
    if override and home == HOME:
        return Path(override)
    return home / ".omnikit"


def _read_text(path):
    return Path(path).read_text(encoding="utf-8-sig")


def from_omnikit_config(home, environ=None, reader=None):
    """讀取 ~/.omnikit/config.json 明確列出的 claude_homes 與 codex_homes。
    reader：選用的讀檔函式（路徑 -> 文字，失敗丟 OSError）；自動盤點傳自己的守門讀檔，預設直接讀。"""
    cfg_path = state_dir_for(home, environ) / "config.json"
    try:
        doc = json.loads((reader or _read_text)(cfg_path))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict):
        return []
    out = []
    for field_name, agent in (("claude_homes", "claude-code"), ("codex_homes", "codex")):
        items = doc.get(field_name)
        if not isinstance(items, list):
            continue
        for raw in items:
            if isinstance(raw, str) and raw.strip():
                p = expand_home(raw, home)
                out.append(Found(agent, p, f"~/.omnikit/config.json 的 {field_name}"))
    return out


def t3_base_dir(home, environ=None):
    """回傳 T3 Code 根目錄：預設 ~/.t3，若顯式提供 T3CODE_HOME（或真家目錄環境已設）則優先採用。"""
    if environ is None:
        environ = os.environ if is_real_home(home) else {}
    override = str(environ.get("T3CODE_HOME") or "").strip()
    if override:
        return expand_home(override, home)
    return home / ".t3"


def t3_userdata_dir(home, environ=None):
    return t3_base_dir(home, environ) / "userdata"


def t3_initialized(home, environ=None):
    userdata = t3_userdata_dir(home, environ)
    return (
        (userdata / "settings.json").is_file()
        or (userdata / "environment-id").is_file()
        or (userdata / "providers" / "antigravity").is_dir()
    )


def t3_instances(home, environ=None, reader=None):
    """讀取 T3 Code 的 providerInstances，並補上預設 antigravity 實例。reader 同 from_omnikit_config。"""
    userdata = t3_userdata_dir(home, environ)
    try:
        doc = json.loads((reader or _read_text)(userdata / "settings.json"))
    except FileNotFoundError:
        if not t3_initialized(home, environ):
            return {}
        doc = {}
    except (OSError, ValueError):
        return {}
    instances = doc.get("providerInstances", {}) if isinstance(doc, dict) else None
    if instances is None and isinstance(doc, dict):
        instances = {}
    if not isinstance(instances, dict):
        return {}
    if T3_DEFAULT_ANTIGRAVITY in instances:
        return instances
    return {**instances, T3_DEFAULT_ANTIGRAVITY: {"driver": "antigravity"}}


def t3_antigravity_dir(home, iid, environ=None):
    return t3_userdata_dir(home, environ) / "providers" / "antigravity" / hashlib.sha256(str(iid).encode("utf-8")).hexdigest()


def _t3_codex_raw_home(inst):
    """依 T3 CodexHomeLayout 解析實例宣告的 homePath（僅非 managed 模式且未設 homePath 時才退回 environment.CODEX_HOME）。"""
    cfg = inst.get("config") if isinstance(inst.get("config"), dict) else {}
    raw_home = str(cfg.get("homePath") or "").strip()
    if raw_home:
        return raw_home
    if cfg.get("setupMode") == "managed":
        return ""
    env_cfg = inst.get("environment") if isinstance(inst.get("environment"), dict) else {}
    return str(env_cfg.get("CODEX_HOME") or "").strip()


def t3_codex_shadow_overlays(home, environ=None):
    """列舉啟用中且處於 T3 authOverlay shadow 模式的 Codex 實例：(instance_id, shared_home, shadow_home)。

    依 T3 CodexManagedHome.ts 與 CodexHomeLayout.ts：
    - setupMode == 'managed' 且 instanceId != 'codex' 一律強制啟用 authOverlay shadow home；
    - 或 config.shadowHomePath 非空時（含主實例 codex）亦啟用 authOverlay。
    - 其餘（例如移除 setupMode 或 setupMode == 'existing' 且未設 shadowHomePath）屬 direct 模式，不走 shadow。
    """
    out = []
    t3_root = t3_base_dir(home, environ)
    if not t3_root.is_dir() or not t3_initialized(home, environ):
        return out
    userdata = t3_root / "userdata"
    for iid, inst in t3_instances(home, environ).items():
        if not isinstance(inst, dict) or inst.get("driver") != "codex" or inst.get("enabled") is False:
            continue
        cfg = inst.get("config") if isinstance(inst.get("config"), dict) else {}
        raw_shadow = str(cfg.get("shadowHomePath") or "").strip()
        is_managed_overlay = cfg.get("setupMode") == "managed" and str(iid) != "codex"
        if not (raw_shadow or is_managed_overlay):
            continue
        raw_home = _t3_codex_raw_home(inst)
        if raw_home:
            expanded_home = expand_home(raw_home, home)
            if not expanded_home.is_absolute():
                continue
            shared = canonical(expanded_home)
        else:
            shared = canonical(home / ".codex")
        if raw_shadow:
            expanded_shadow = expand_home(raw_shadow, home)
            if not expanded_shadow.is_absolute():
                continue
            shadow = canonical(expanded_shadow)
        else:
            shadow = canonical(userdata / "providers" / "codex" / str(iid) / "shadow")
        out.append((str(iid), shared, shadow))
    return out


def t3_codex_shadow_shared_keys(home, *, exclude_default=True, environ=None):
    """回傳處於 T3 authOverlay 模式的 sharedHomePath 正規化索引：{normcase_path: [(iid, shadow_path), ...]}。

    預設 exclude_default=True 排除 ~/.codex 主目錄（主帳號本身就會讀寫 ~/.codex，真正須防外部 CLI
    寫出 .tmp 撞死 shadow 的是獨立的次要 sharedHomePath，例如 ~/.codex-b）。
    """
    default_key = os.path.normcase(str(canonical(home / ".codex")))
    mapping = {}
    for iid, shared, shadow in t3_codex_shadow_overlays(home, environ):
        k = os.path.normcase(str(shared))
        if exclude_default and k == default_key:
            continue
        mapping.setdefault(k, []).append((iid, shadow))
    return mapping


def _is_t3_codex_private_entry(name):
    return name in T3_CODEX_PRIVATE_ENTRIES or bool(T3_CODEX_MODELS_CACHE_RE.match(name))


def _is_symlink_or_junction(path):
    try:
        os.readlink(path)
        return True
    except (OSError, ValueError):
        return False


def is_link_or_reparse(path):
    """偵測單一路徑節點是否為符號連結或 Windows reparse point（含 NTFS directory junction）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(
        stat.S_ISLNK(st.st_mode)
        or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def has_link_in_path(path, stop_at=None):
    """檢查 path 本身及其祖先目錄（若詞法位於 stop_at 之下則停在 stop_at 不含 stop_at，否則至根目錄）
    是否含符號連結或 Windows reparse point（NTFS junction）。不經 resolve()，避免穿過連結後漏檢。"""
    p = Path(os.path.abspath(str(path)))
    stop_norm = None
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
        if is_link_or_reparse(cur):
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def t3_codex_top_entries(path):
    """回傳 Codex home 目前的頂層項目名稱集合（找不到或無法讀取回傳空集合）。"""
    if not path.is_dir():
        return set()
    try:
        return {p.name for p in path.iterdir()}
    except OSError:
        return set()


def t3_codex_unexpected_shadow_entries(before, after):
    """比對在 T3 authOverlay shadow 共用目錄執行 CLI 前後新增的頂層項目，回傳可能觸發 shadow 衝突的非安全項目。"""
    added = set(after) - set(before)
    return sorted(
        name for name in added
        if name != "config.toml"
        and name not in T3_CODEX_SHADOW_LOCAL
        and name not in T3_CODEX_REPLACEABLE_ENTRIES
        and not _is_t3_codex_private_entry(name)
    )


def t3_codex_shadow_conflicts(shared, shadow):
    """對照 T3 CodexHomeLayout.ts materializeCodexShadowHome，找出 shared 與 shadow 間會觸發
    CodexShadowHomeEntryConflictError 的實體重疊頂層項目（含 .tmp、.sandbox、*.sqlite-shm
    以及 KNOWN_SHARED_DIRECTORIES 在 shadow 中以非 symlink 實體存在的情況）。"""
    if not shadow.is_dir():
        return []
    candidate_names = set(T3_CODEX_KNOWN_SHARED_DIRS)
    if shared.is_dir():
        try:
            candidate_names.update(p.name for p in shared.iterdir())
        except OSError:
            pass
    conflicts = []
    for name in candidate_names:
        if (
            name in T3_CODEX_SHADOW_LOCAL
            or name in T3_CODEX_REPLACEABLE_ENTRIES
            or _is_t3_codex_private_entry(name)
        ):
            continue
        shadow_item = shadow / name
        if os.path.lexists(shadow_item) and not _is_symlink_or_junction(shadow_item):
            conflicts.append(name)
    return sorted(conflicts)


def t3_declared_antigravity_profiles(home, environ=None, reader=None):
    """僅回傳於 T3 settings.json（含內建預設 antigravity）明確宣告之 Antigravity 實例，排除未宣告目錄與備份資料夾。"""
    t3_root = t3_base_dir(home, environ)
    if not t3_root.is_dir() or not t3_initialized(home, environ):
        return [], None
    out = []
    for iid, inst in t3_instances(home, environ, reader).items():
        if isinstance(inst, dict) and inst.get("driver") == "antigravity":
            d = t3_antigravity_dir(home, iid, environ)
            out.append(Found("antigravity", d, f"T3 Code 的 {iid} 實例", False, str(iid)))
    if not out:
        return [], f"偵測到 {t3_root}，但列舉不到任何已宣告的 Antigravity 實例（T3 設定損毀或未啟用）"
    return out, None


def t3_antigravity_profiles(home, environ=None, reader=None):
    """列舉 T3 的 Antigravity 實例目錄：結合 providers/antigravity/<sha256> 實體目錄與 settings.json 宣告。
    回傳 (實例 Found 串列, 錯誤訊息或 None)。若 ~/.t3 已初始化但列舉出 0 個實例則回傳錯誤不沉默。"""
    t3_root = t3_base_dir(home, environ)
    if not t3_root.is_dir() or not t3_initialized(home, environ):
        return [], None
    prov_root = t3_root / "userdata" / "providers" / "antigravity"
    by_hash = {}
    for iid, inst in t3_instances(home, environ, reader).items():
        if isinstance(inst, dict) and inst.get("driver") == "antigravity":
            d = t3_antigravity_dir(home, iid, environ)
            by_hash[d.name.lower()] = (str(iid), d, f"T3 Code 的 {iid} 實例")
    out = []
    seen = set()
    if prov_root.is_dir():
        for child in sorted(prov_root.iterdir()):
            if not child.is_dir():
                continue
            k = child.name.lower()
            if k in by_hash:
                seen.add(k)
                iid, _, src = by_hash[k]
                out.append(Found("antigravity", child, src, False, iid))
            elif re.fullmatch(r"[0-9a-f]{64}", k):
                seen.add(k)
                out.append(Found("antigravity", child, f"T3 Code 實例目錄 {child.name[:12]}", False, child.name))
    for k, (iid, d, src) in by_hash.items():
        if k not in seen:
            out.append(Found("antigravity", d, src, False, iid))
    if not out:
        return [], f"偵測到 {t3_root}，但列舉不到任何 Antigravity 實例（T3 設定損毀或內部目錄版面已變更）"
    return out, None


def from_t3(home, environ=None, reader=None):
    out = []
    for iid, inst in t3_instances(home, environ, reader).items():
        if not isinstance(inst, dict) or inst.get("driver") not in T3_DRIVERS:
            continue
        agent = T3_DRIVERS[inst["driver"]]
        if agent == "antigravity":
            continue
        config = inst.get("config") if isinstance(inst.get("config"), dict) else {}
        if isinstance(config.get("homePath"), str) and config["homePath"].strip():
            out.append(Found(agent, expand_home(config["homePath"], home), f"T3 Code 的 {iid} 實例"))
    agy_found, _ = t3_antigravity_profiles(home, environ, reader)
    out.extend(agy_found)
    return out


LAUNCHERS = (from_omnikit_config, from_t3)


def is_real_home(home):
    """home 是不是這台使用者真的家目錄（匯入時的或目前的 Path.home()）。"""
    name = os.path.normcase(str(canonical(Path(home))))
    return name in {os.path.normcase(str(canonical(HOME))), os.path.normcase(str(canonical(Path.home())))}


def _pick_uv_dir(candidates):
    existing = []
    for cand in candidates:
        if cand.is_dir():
            existing.append(cand)
            try:
                if any(cand.iterdir()):
                    return cand
            except OSError:
                continue
    return existing[0] if existing else None


def _pin_uv_dirs(env):
    """重導 HOME／LOCALAPPDATA／APPDATA 前先釘住宿主既有的 uv 快取與 Python 安裝路徑，確保隔離環境離線跑 uv 不重抓。"""
    if not str(env.get("UV_CACHE_DIR") or "").strip():
        cache_candidates = []
        if env.get("LOCALAPPDATA"):
            cache_candidates.append(Path(env["LOCALAPPDATA"]) / "uv" / "cache")
        if env.get("XDG_CACHE_HOME"):
            cache_candidates.append(Path(env["XDG_CACHE_HOME"]) / "uv")
        if env.get("HOME"):
            orig_h = Path(env["HOME"])
            cache_candidates.extend([orig_h / ".cache" / "uv", orig_h / "Library" / "Caches" / "uv"])
        picked_cache = _pick_uv_dir(cache_candidates)
        if picked_cache is not None:
            env["UV_CACHE_DIR"] = str(picked_cache)
    if not str(env.get("UV_PYTHON_INSTALL_DIR") or "").strip():
        py_candidates = []
        if env.get("APPDATA"):
            orig_ra = Path(env["APPDATA"])
            py_candidates.extend([orig_ra / "uv" / "python", orig_ra / "uv" / "data" / "python"])
        if env.get("LOCALAPPDATA"):
            orig_la = Path(env["LOCALAPPDATA"])
            py_candidates.extend([orig_la / "uv" / "python", orig_la / "uv" / "data" / "python"])
        if env.get("XDG_DATA_HOME"):
            py_candidates.append(Path(env["XDG_DATA_HOME"]) / "uv" / "python")
        if env.get("HOME"):
            py_candidates.append(Path(env["HOME"]) / ".local" / "share" / "uv" / "python")
        picked_py = _pick_uv_dir(py_candidates)
        if picked_py is not None:
            env["UV_PYTHON_INSTALL_DIR"] = str(picked_py)
    if not str(env.get("UV_PYTHON") or "").strip():
        exe = getattr(sys, "executable", "") or ""
        ver = sys.version_info[:2]
        exe_low = exe.replace("/", "\\").lower()
        if (
            exe
            and (3, 11) <= ver <= (3, 14)
            and "\\microsoft\\windowsapps\\" not in exe_low
            and "\\temp\\" not in exe_low
            and "/tmp/" not in exe.replace("\\", "/").lower()
            and Path(exe).is_file()
        ):
            env["UV_PYTHON"] = exe


def isolated_environ(home, base=None):
    """給隔離家目錄跑同步或外部 CLI 的環境：家目錄與 AppData 換成 home 底下，拿掉指向真設定／狀態資料夾的變數。"""
    env = dict(os.environ if base is None else base)
    _pin_uv_dirs(env)
    # 切換家目錄不能沿用父工作階段，否則 Claude 與 Codex 的 SessionStart 可能重複注入。
    for var in (*CONFIG_ENV_VARS, "CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(var, None)
    home_path = Path(home)
    env["USERPROFILE"] = str(home_path)
    env["HOME"] = str(home_path)
    env["LOCALAPPDATA"] = str(home_path / "AppData" / "Local")
    env["APPDATA"] = str(home_path / "AppData" / "Roaming")
    return env


def discover(home=HOME, environ=None, reader=None):
    """預設目錄以外、由明確清單宣告的設定目錄（絕不掃描 ~/.claude-mem 等工具目錄）。
    沒給 environ 時才讀這個行程的環境變數，而且只在 home 是真家目錄時讀：隔離家目錄不得沿用真環境指的設定資料夾。
    reader：選用的讀檔函式，傳給讀設定檔的 launcher（自動盤點用它讓每次開檔都經過憑證檔守門）。"""
    if environ is None:
        environ = os.environ if is_real_home(home) else {}
    found =[Found(agent, expand_home(environ[var], home), f"環境變數 {var}")
             for agent, var in ENV_VARS.items() if environ.get(var, "").strip()]
    for launcher in LAUNCHERS:
        found += launcher(home, environ) if reader is None else launcher(home, environ, reader=reader)
    seen = {os.path.normcase(str(canonical(home / d))) for d in DEFAULTS.values()}
    # 明確防禦：永遠排除 ~/.claude-mem 與非目錄檔案
    blocked = {os.path.normcase(str(canonical(home / ".claude-mem")))}
    out = []
    for f in found:
        path = canonical(f.path)
        name = os.path.normcase(str(path))
        if name in seen or name in blocked or path.is_file():
            continue
        if path.is_dir() or f.instance:
            seen.add(name)
            out.append(Found(f.agent, path, f.source, f.writable, f.instance))
    return out


def extra(agent, home=HOME, environ=None, found=None):
    found = discover(home, environ) if found is None else found
    return [f.path for f in found if f.agent == agent and f.writable]


def selftest():
    fails = []

    def check(name, ok):
        print(("ok   " if ok else "FAIL ") + name)
        if not ok:
            fails.append(name)

    with tempfile.TemporaryDirectory() as t:
        h = Path(t)
        for d in (".claude", ".codex", ".gemini", ".claude-b", ".claude-c", ".claude-unlisted", ".claude-mem",
                  ".codex-work", "envclaude", ".omnikit"):
            (h / d).mkdir(parents=True)
        for f in (".claude-unlisted/.claude.json", ".claude-mem/settings.json", ".claude.json"):
            (h / f).write_text("{}", encoding="utf-8")
        (h / ".omnikit" / "config.json").write_text(
            json.dumps({"claude_homes": ["~/.claude-mem"], "codex_homes": ["~/.codex-work"]}), encoding="utf-8"
        )
        t3 = h / ".t3" / "userdata" / "settings.json"
        t3.parent.mkdir(parents=True)
        t3.write_text(json.dumps({"providerInstances": {
            "claudeAgent": {"driver": "claudeAgent"},
            "cl_b": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-b"}},
            "cl_c": {"driver": "claudeAgent", "config": {"homePath": str(h / ".claude-c")}},
            "same": {"driver": "claudeAgent", "config": {"homePath": "~/.claude"}},
            "gone": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-gone"}},
            "agy": {"driver": "antigravity"},
        }}), encoding="utf-8")
        agy = h / ".t3" / "userdata" / "providers" / "antigravity" / hashlib.sha256(b"agy").hexdigest()
        agy.mkdir(parents=True)
        found = discover(h, {"CLAUDE_CONFIG_DIR": str(h / "envclaude"), "CODEX_HOME": str(h / ".codex")})
        names = [(f.agent, f.path.name, f.writable) for f in found]
        agy0 = hashlib.sha256(b"antigravity").hexdigest()
        check("明確清單制：未宣告的 .claude-unlisted 與工具目錄 .claude-mem 絕不誤入",
              names == [
                  ("claude-code", "envclaude", True),
                  ("codex", ".codex-work", True),
                  ("claude-code", ".claude-b", True),
                  ("claude-code", ".claude-c", True),
                  ("antigravity", agy.name, False),
                  ("antigravity", agy0, False),
              ])
        check("T3 Antigravity 實例列舉正常且無錯誤", t3_antigravity_profiles(h)[1] is None)

        # T3 Codex authOverlay shadow 偵測與實體重疊衝突檢查
        (h / ".codex-b" / ".tmp").mkdir(parents=True)
        (h / ".codex-b" / "tmp").mkdir(parents=True)
        (h / ".codex-b" / "skills").mkdir(parents=True)
        (h / ".codex-b" / "goals_1.sqlite-shm").write_text("shm", encoding="utf-8")
        (h / ".codex-b" / "auth.json").write_text("{}", encoding="utf-8")
        (h / ".codex-b" / "models_cache.oai.json").write_text("{}", encoding="utf-8")
        (h / ".codex-b" / "mcp-oauth-locks").mkdir(parents=True)
        (h / ".codex-direct" / ".tmp").mkdir(parents=True)
        b_shadow = h / ".t3" / "userdata" / "providers" / "codex" / "codex_b" / "shadow"
        (b_shadow / ".tmp").mkdir(parents=True)
        (b_shadow / "tmp").mkdir(parents=True)
        (b_shadow / "plugins").mkdir(parents=True)  # KNOWN_SHARED_DIRECTORIES 即使 shared 尚未建立也要抓出衝突
        (b_shadow / "goals_1.sqlite-shm").write_text("shm", encoding="utf-8")
        (b_shadow / "auth.json").write_text("{}", encoding="utf-8")
        (b_shadow / "models_cache.oai.json").write_text("{}", encoding="utf-8")
        (b_shadow / "mcp-oauth-locks").mkdir(parents=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(h / ".codex-b" / "skills"), str(b_shadow / "skills"))
        else:
            os.symlink(h / ".codex-b" / "skills", b_shadow / "skills")
        main_shadow = h / ".codex-main-shadow"
        (main_shadow / "logs").mkdir(parents=True)
        t3.write_text(json.dumps({"providerInstances": {
            "codex": {"driver": "codex", "enabled": True, "config": {"shadowHomePath": "~/.codex-main-shadow"}},
            "codex_b": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-b"}},
            "codex_managed_env": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed"}, "environment": {"CODEX_HOME": "~/.codex-env-ignored"}},
            "codex_shadow_env": {"driver": "codex", "enabled": True, "config": {"shadowHomePath": "~/.codex-env-shadow"}, "environment": {"CODEX_HOME": "~/.codex-env"}},
            "codex_direct": {"driver": "codex", "enabled": True, "config": {"homePath": "~/.codex-direct"}},
            "codex_off": {"driver": "codex", "enabled": False, "config": {"setupMode": "managed", "homePath": "~/.codex-off"}},
        }}), encoding="utf-8")
        overlays = t3_codex_shadow_overlays(h)
        overlay_map = {iid: shared for iid, shared, _ in overlays}
        shared_keys = t3_codex_shadow_shared_keys(h)
        b_key = os.path.normcase(str(canonical(h / ".codex-b")))
        env_key = os.path.normcase(str(canonical(h / ".codex-env")))
        ignored_env_key = os.path.normcase(str(canonical(h / ".codex-env-ignored")))
        direct_key = os.path.normcase(str(canonical(h / ".codex-direct")))
        conflicts = t3_codex_shadow_conflicts(h / ".codex-b", b_shadow)
        main_conflicts = t3_codex_shadow_conflicts(h / ".codex", main_shadow)
        check("T3 Codex authOverlay 收錄 managed／shadowHomePath（managed 忽略 environment.CODEX_HOME，非 managed 才取用），排除 direct 與停用實例",
              set(overlay_map) == {"codex", "codex_b", "codex_managed_env", "codex_shadow_env"}
              and overlay_map["codex_managed_env"] == canonical(h / ".codex")
              and overlay_map["codex_shadow_env"] == canonical(h / ".codex-env")
              and b_key in shared_keys and env_key in shared_keys
              and ignored_env_key not in shared_keys and direct_key not in shared_keys)
        check("T3 Codex shadow 衝突精準抓出 .tmp、*.sqlite-shm 與 KNOWN_SHARED_DIRECTORIES，放行 junction／tmp／private／replaceable",
              conflicts == [".tmp", "goals_1.sqlite-shm", "plugins"]
              and main_conflicts == ["logs"])
        check("T3 Codex unexpected shadow entries 濾除 config.toml 與安全集，精準抓出新增 .tmp",
              t3_codex_unexpected_shadow_entries({"AGENTS.md"}, {"AGENTS.md", "config.toml", "tmp", "auth.json", "mcp-oauth-locks"}) == []
              and t3_codex_unexpected_shadow_entries({"AGENTS.md"}, {"AGENTS.md", "config.toml", ".tmp"}) == [".tmp"])
        check("has_link_in_path：能偵測父層目錄連結，正常實體路徑不誤報",
              has_link_in_path(b_shadow / "skills" / "nested.txt", stop_at=h)
              and not has_link_in_path(h / ".codex-b" / "skills" / "nested.txt", stop_at=h))

        t3.write_text("{壞掉", encoding="utf-8")
        agy.rmdir()
        (h / ".t3" / "userdata" / "providers" / "antigravity").rmdir()
        _, err = t3_antigravity_profiles(h)
        check("~/.t3 存在但設定損毀導致列舉 0 個實例時明確回傳錯誤不沉默", err is not None)

        # B9-3 防護：isolated_environ 完整隔離 OMNIKIT_STATE_DIR / OMNIKIT_STATE / OMNIKIT_AUTOSCAN_HOME / LOCALAPPDATA / APPDATA
        import statedir
        fake_host_la = h / "fake_host_la"
        (fake_host_la / "omnikit").mkdir(parents=True)
        (fake_host_la / "omnikit" / "host.json").write_text('{"host": true}\n', encoding="utf-8")
        (fake_host_la / "uv" / "cache").mkdir(parents=True)
        fake_host_ra = h / "fake_host_ra"
        (fake_host_ra / "uv" / "data" / "python").mkdir(parents=True)
        sb_sub = h / "iso_sb"
        sb_sub.mkdir()
        iso = isolated_environ(sb_sub, base={
            "USERPROFILE": str(h / "real_h"),
            "HOME": str(h / "real_h"),
            "CLAUDE_CONFIG_DIR": str(h / "real_c"),
            "CODEX_HOME": str(h / "real_x"),
            "CODEX_THREAD_ID": "example",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "T3CODE_HOME": str(h / "real_t3"),
            "OMNIKIT_STATE_DIR": str(h / "parent_state"),
            "OMNIKIT_STATE": str(h / "parent_state_legacy"),
            "OMNIKIT_AUTOSCAN_HOME": str(h / "real_h"),
            "LOCALAPPDATA": str(fake_host_la),
            "APPDATA": str(fake_host_ra),
            "PATH": "/usr/bin",
            "UV_CUSTOM_FLAG": "keep_me",
        })
        check("隔離家目錄不繼承父工作階段",
              not {"CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"}.intersection(iso))
        statedir.migrate(sb_sub / ".omnikit", environ=iso)
        check("B9-3 防護：isolated_environ 清除狀態／設定覆寫並隔離 AppData（保留 PATH 與 UV_*），statedir.migrate 不搬走宿主 omnikit",
              not (set(CONFIG_ENV_VARS) & set(iso))
              and iso["LOCALAPPDATA"] == str(sb_sub / "AppData" / "Local")
              and iso["APPDATA"] == str(sb_sub / "AppData" / "Roaming")
              and iso["PATH"] == "/usr/bin"
              and iso["UV_CUSTOM_FLAG"] == "keep_me"
              and iso["UV_CACHE_DIR"] == str(fake_host_la / "uv" / "cache")
              and iso["UV_PYTHON_INSTALL_DIR"] == str(fake_host_ra / "uv" / "data" / "python")
              and statedir.state_dir(iso) == sb_sub / ".omnikit"
              and (fake_host_la / "omnikit" / "host.json").is_file())
    print("homes selftest", "FAIL" if fails else "OK")
    return 1 if fails else 0


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return selftest()
    found = discover()
    if not found:
        print("只有預設的設定目錄（~/.claude、~/.codex、~/.gemini）")
    for f in found:
        note = "" if f.writable else "（T3 Antigravity 實例目錄）"
        print(f"{f.agent}\t{f.path}\t{f.source}{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
