# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""自動盤點（autoscan.py）的對話紀錄統計：串流讀三家 CLI 與 T3 的對話紀錄，只產出計數（實驗中，Q25）。

只輸出名稱與次數：專案只記資料夾名稱、改過的檔案只記副檔名、工具與 skill 只記名稱。對話原文、檔案內容、
指令內容只在記憶體裡逐行解析，從不寫出、也不回傳。所有字串之後還會在 autoscan.py 過一次 privacy_rules 去敏。

紀錄位置（2026-12-08 依這台實機檔案確認；格式都不是官方公開文件，標「待驗證」，壞掉的行直接略過）：
- Claude Code：<設定目錄>/projects/<編碼後的路徑>/<session>.jsonl（只讀最上層；子代理在 <session>/subagents/，不算場數）
- Codex：<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-*.jsonl 與 archived_sessions/*.jsonl（子代理的 rollout 不算場數）
- Antigravity：~/.gemini/<antigravity|antigravity-cli|…>/brain/<id>/.system_generated/logs/transcript.jsonl；
  T3 跑的 Antigravity 在 ~/.t3/userdata/providers/antigravity/<實例雜湊>/<…>/brain/<id>/…/transcript.jsonl
- T3 的 Claude 與 Codex 對話寫在各自 CLI 的設定目錄（T3 實例的 homePath），不另讀 T3 的 statev2.sqlite。

時間窗以檔案的最後修改時間判斷（「近 N 天有活動的對話」），先用 stat 篩掉舊檔，不開啟。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True  # 掃描器零寫入：連 __pycache__ 都不留
sys.path.insert(0, str(Path(__file__).resolve().parent))
import anti_rot  # 壓縮偵測與使用者提示清洗（三家共用的既有規則）

FRONTEND_EXTS = frozenset({".css", ".scss", ".sass", ".less", ".styl", ".html", ".htm", ".vue", ".jsx", ".tsx",
                           ".svelte", ".astro"})
CLAUDE_WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
                      "NotebookEdit": "notebook_path"}
AGY_WRITE_TOOLS = {"write_file": "Path", "edit_file": "Path", "write_to_file": "TargetFile",
                   "replace_file_content": "TargetFile", "multi_replace_file_content": "TargetFile"}
CLAUDE_SKIP_PREFIXES = (b'{"type":"api-request', b'{"type":"file-history', b'{"type":"queue-operation',
                        b'{"type":"bridge-session', b'{"type":"atis-latch', b'{"type":"last-prompt',
                        b'{"type":"custom-title', b'{"type":"agent-name', b'{"type":"cost-state')
SKILL_PATH_RE = re.compile(r"skills[\\/]+([A-Za-z0-9][\w.\-]{0,60})[\\/]+SKILL\.md", re.IGNORECASE)
SLASH_RE = re.compile(r"<command-name>/?([A-Za-z0-9][\w:.\-]{0,60})</command-name>")
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.MULTILINE)
ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/)")
AGY_CWD_RE = re.compile(r"working directory:\s*([^\r\n<]+)", re.IGNORECASE)
AGY_WS_RE = re.compile(r"<workspace_folders>\s*([^\r\n<]+)", re.IGNORECASE)
STRIP_BLOCKS_RE = re.compile(
    r"<system-reminder>[\s\S]*?</system-reminder>|<pasted_content[^>]*>[\s\S]*?</pasted_content>"
    r"|<local-command-std(?:out|err)>[\s\S]*?</local-command-std(?:out|err)>|<command-[a-z]+>[\s\S]*?</command-[a-z]+>"
    r"|```[\s\S]*?(?:```|$)|<[A-Za-z_][\w\-]*(?:\s[^>]*)?>|</[A-Za-z_][\w\-]*>", re.IGNORECASE)
URL_PATH_RE = re.compile(r"https?://\S+|[A-Za-z]:[\\/]\S*|(?<!\w)/[\w.\-/]+")
# 繁簡各取常見字（只拿來判斷這段中文偏哪一邊，不求完整）
TRAD_CHARS = frozenset("這個們為會說對來時麼後檔設處開關還與從無嗎讓請測試機腳資寫讀點題實現環報裝確認問頁選項當過樣應該發據幫給頭變動進錯誤經東種間長號碼數網線電腦統計結構類別準備執輸條業務啟閉記憶體檢狀態單雙並標籤預擇顯隱傳圖視鍵盤語簡繁歷紀錄專帳審驗證畫劃須層級範圍舊刪複製貼載換見頁員邊裡麗產醫藥價買賣場熱氣溫")
SIMP_CHARS = frozenset("这个们为会说对来时么后档设处开关还与从无吗让请测试机脚资写读点题实现环报装确认问页选项当过样应该发据帮给头变动进错误经东种间长号码数网线电脑统计结构类别准备执输条业务启闭记忆体检状态单双并标签预择显隐传图视键盘语简繁历纪录专帐审验证画划须层级范围旧删复制贴载换见页员边里丽产医药价买卖场热气温")
SIMP_ONLY = SIMP_CHARS - TRAD_CHARS
TRAD_ONLY = TRAD_CHARS - SIMP_CHARS
LANG_CODES = frozenset({"zh-Hant", "zh-Hans", "zh", "en", "ja", "ko", "unknown"})  # lang_weights／dominant_lang 只會產生這幾個
NO_EXT, OTHER_EXT = "（無副檔名）", "（其他）"


@dataclass
class Session:
    provider: str
    mtime: float
    project: str = ""
    via_t3: bool = False
    lang: Counter = field(default_factory=Counter)
    exts: Counter = field(default_factory=Counter)
    tools: Counter = field(default_factory=Counter)
    skills: Counter = field(default_factory=Counter)
    slash: Counter = field(default_factory=Counter)
    models: Counter = field(default_factory=Counter)
    modes: set = field(default_factory=set)
    compactions: int = 0
    user_turns: int = 0
    automated: bool = False  # 程式化啟動（Claude Agent SDK 自己的程式、codex exec），不算使用者親自開的對話


# ---------- 小工具 ----------

def ext_of(path) -> str:
    """副檔名（小寫）；沒有副檔名記「（無副檔名）」。只看最後一段，不保留任何路徑。"""
    if not isinstance(path, str) or not path.strip():
        return ""
    name = re.split(r"[\\/]", path.strip().strip("\"'"))[-1]
    if "." not in name.strip("."):
        return NO_EXT
    ext = "." + name.rsplit(".", 1)[-1].lower()
    return ext if re.fullmatch(r"\.[a-z0-9_+\-]{1,12}", ext) else OTHER_EXT


def project_of(cwd, home: Path | None = None) -> str:
    """工作資料夾 → 專案資料夾名稱（只回最後一段）。T3／Codex／Claude 的 worktree 對回原專案名。"""
    if not isinstance(cwd, str) or not cwd.strip():
        return ""
    raw = cwd.strip().strip("\"'").rstrip("\\/")
    parts = [p for p in re.split(r"[\\/]+", raw) if p]
    if not parts:
        return ""
    low = [p.lower() for p in parts]
    for i, p in enumerate(low[:-1]):
        if p == ".t3" and i + 2 < len(low) and low[i + 1] == "worktrees":
            return parts[i + 2]
        if p == ".t3" and i + 1 < len(low) and low[i + 1] in ("scratch", "userdata"):
            return "（T3 暫存）"
        if p == ".codex" and i + 3 < len(low) and low[i + 1] == "worktrees":
            return parts[i + 3]
        if p in (".claude", ".codex") and i + 1 < len(low) and low[i + 1] == "worktrees" and i > 0:
            return parts[i - 1]
    if home is not None:
        try:
            if os.path.normcase(os.path.normpath(raw)) == os.path.normcase(os.path.normpath(str(home))):
                return "（家目錄）"
        except (TypeError, ValueError):
            pass
    if len(parts) <= 3 and low[0].endswith(":") and len(parts) >= 2 and low[1] == "users":
        return "（家目錄）"
    if len(parts) == 2 and low[0] in ("home", "users"):
        return "（家目錄）"
    return parts[-1]


_ROOT_CACHE: dict = {}


def repo_root_name(path: str, home: Path | None = None) -> str:
    """由檔案的絕對路徑往上找最近一層有 .git 的資料夾，回它的名稱（只 stat，不開檔；最多往上 8 層）。
    Antigravity 在 T3 裡的紀錄沒有工作資料夾欄位，只好從讀寫過的檔案路徑推。"""
    if not isinstance(path, str) or not ABS_PATH_RE.match(path.strip()):
        return ""
    p = Path(path.strip())
    if any(x.lower() in ("worktrees", "scratch") for x in p.parts):
        return project_of(str(p.parent), home)  # project_of 會把 worktree 對回原專案名
    for anc in list(p.parents)[:8]:
        key = os.path.normcase(str(anc))
        if key not in _ROOT_CACHE:
            try:
                _ROOT_CACHE[key] = (anc / ".git").exists()
            except OSError:
                _ROOT_CACHE[key] = False
        if _ROOT_CACHE[key]:
            return project_of(str(anc), home)
    return ""


def clean_prompt(text) -> str:
    if not isinstance(text, str) or not text:
        return ""
    s = anti_rot.clean_user_prompt(text)
    s = STRIP_BLOCKS_RE.sub(" ", s)
    return URL_PATH_RE.sub(" ", s)


def lang_weights(text: str) -> Counter:
    """一段使用者文字的語言權重：中日韓一字算 1，拉丁字母每 4 個算 1（約一個英文字）。"""
    c = Counter()
    han = kana = hangul = latin = trad = simp = 0
    for ch in text:
        o = ord(ch)
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            han += 1
            if ch in TRAD_ONLY:
                trad += 1
            elif ch in SIMP_ONLY:
                simp += 1
        elif 0x3040 <= o <= 0x30FF:
            kana += 1
        elif 0xAC00 <= o <= 0xD7AF:
            hangul += 1
        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            latin += 1
    if kana and kana * 10 >= han:
        c["ja"] += han + kana
    elif hangul:
        c["ko"] += hangul
        c["zh-Hant" if trad >= simp and trad else "zh-Hans" if simp else "zh"] += han
    elif han:
        c["zh-Hant" if trad > simp else "zh-Hans" if simp > trad else "zh"] += han
    if latin:
        c["en"] += latin / 4
    return c


def dominant_lang(weights: Counter) -> str:
    if not weights:
        return "unknown"
    zh = sum(v for k, v in weights.items() if k.startswith("zh"))
    if zh and zh >= max((v for k, v in weights.items() if not k.startswith("zh")), default=0):
        variants = {k: v for k, v in weights.items() if k.startswith("zh")}
        if variants.get("zh-Hant", 0) or variants.get("zh-Hans", 0):
            return "zh-Hant" if variants.get("zh-Hant", 0) >= variants.get("zh-Hans", 0) else "zh-Hans"
        return "zh"
    return max(weights.items(), key=lambda kv: kv[1])[0]


def _skills_in(text, sess: Session):
    if isinstance(text, str) and "SKILL" in text:
        for m in SKILL_PATH_RE.finditer(text):
            sess.skills[m.group(1)] += 1


# 存放登入憑證或金鑰的檔案：掃描器一律不開（檔名或任一層資料夾名命中就算）
SENSITIVE_NAME_RE = re.compile(
    r"(?i)(?:^\.env(?:\..*)?$|\.env$|credential|token|secret|oauth|api[_-]?key|passw|\.pem$|\.key$|\.p12$|\.pfx$"
    r"|^id_(?:rsa|ed25519|ecdsa|dsa)|^auth(?:[._-]|$)|^\.claude\.json$|^google_accounts\.json$|^cap_sid$"
    r"|^statev2\.sqlite|^\.netrc$|^\.npmrc$|^\.pypirc$|^\.git-credentials$)")
SENSITIVE_DIRS = frozenset({"secrets", "clerk", ".ssh", ".gnupg", "mcp-oauth-locks", "auth"})


class SensitivePathError(PermissionError):
    """呼叫端要開的是憑證或金鑰檔：拒絕，訊息不含路徑。"""


def is_sensitive(path) -> bool:
    p = Path(path)
    if SENSITIVE_NAME_RE.search(p.name):
        return True
    return any(part.lower() in SENSITIVE_DIRS for part in p.parts[:-1])


def guarded_open(path, mode="rb"):
    """掃描器唯一的開檔入口：只准讀，憑證／金鑰檔一律拒絕。
    看得到的路徑與解析連結（symlink、junction）後的實際路徑都要過 is_sensitive；開的是解析後的那個檔，
    免得「名字看起來無害、實際指向憑證檔」的連結繞過檢查。"""
    if any(ch in mode for ch in "wax+"):
        raise PermissionError("autoscan 只讀")
    if is_sensitive(path):
        raise SensitivePathError("拒絕開啟憑證或金鑰檔")
    try:
        real = os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        raise FileNotFoundError("找不到檔案或無法解析實際路徑") from None
    if is_sensitive(real):
        raise SensitivePathError("拒絕開啟憑證或金鑰檔（連結指向）")
    return open(real, mode)


def guarded_read_text(path, max_bytes=4 * 1024 * 1024) -> str:
    """經 guarded_open 讀整個小檔成文字（utf-8-sig）。找不到丟 FileNotFoundError、太大或憑證檔丟 PermissionError；
    給 homes.discover 與 privacy_rules.redactor 當 reader，讓它們讀設定檔與私有清單也走同一道守門。"""
    with guarded_open(path, "rb") as f:
        raw = f.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise PermissionError("檔案太大，不讀")
    return raw.decode("utf-8-sig", errors="replace")


def _iter_json_lines(path: Path, skip=()):
    """逐行讀（二進位，串流），每行 json.loads；壞行略過。回傳 (物件, 該行位元組數)。"""
    with guarded_open(path, "rb") as f:
        for raw in f:
            if skip and raw.startswith(skip):
                yield None, len(raw)
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                yield None, len(raw)
                continue
            yield (obj if isinstance(obj, dict) else None), len(raw)


# ---------- 三家解析 ----------

def parse_claude(path: Path, mtime: float, home: Path | None = None) -> Session | None:
    s = Session("claude-code", mtime)
    state: dict = {}
    for o, _ in _iter_json_lines(path, CLAUDE_SKIP_PREFIXES):
        if o is None:
            continue
        if o.get("isSidechain") is True and not s.user_turns:
            return None  # 子代理的紀錄不算一場對話
        t = o.get("type")
        if not s.project and isinstance(o.get("cwd"), str):
            s.project = project_of(o["cwd"], home)
        ep = o.get("entrypoint")
        if ep == "t3-code":
            s.via_t3 = True
        elif isinstance(ep, str) and ep.startswith("sdk"):
            s.automated = True
        pm = o.get("permissionMode")
        if isinstance(pm, str) and pm:
            s.modes.add(pm)
        s.compactions += anti_rot._detect_entry_compaction(o, state)
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        if t == "assistant":
            model = o.get("requestedModel") or msg.get("model")
            if isinstance(model, str) and model and not model.startswith("<"):
                s.models[model] += 1
            for b in msg.get("content") or []:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                name = b.get("name")
                if not isinstance(name, str) or not name:
                    continue
                s.tools[name] += 1
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if name == "Skill" and isinstance(inp.get("skill"), str):
                    s.skills[inp["skill"].split(":")[-1]] += 1
                elif name in CLAUDE_WRITE_TOOLS:
                    e = ext_of(inp.get(CLAUDE_WRITE_TOOLS[name]))
                    if e:
                        s.exts[e] += 1
                elif name == "Read":
                    _skills_in(inp.get("file_path"), s)
        elif t == "user" and not o.get("isMeta") and not o.get("isCompactSummary"):
            content = msg.get("content")
            if isinstance(content, list):
                if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
                # 文字區塊的 text 可能是 null 或其他型別（不完整的紀錄）：只收字串，其餘略過
                content = "\n".join(b["text"] for b in content
                                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
            if not isinstance(content, str) or not content.strip():
                continue
            for m in SLASH_RE.finditer(content):
                s.slash[m.group(1)] += 1
            text = clean_prompt(content)
            if text.strip():
                s.user_turns += 1
                s.lang.update(lang_weights(text))
    return s if (s.user_turns or s.tools) else None


def _codex_mode(p: dict) -> str | None:
    ap = p.get("approval_policy")
    if isinstance(ap, dict):
        ap = next(iter(ap.keys()), "custom") if ap else "custom"
    sb = p.get("sandbox_policy")
    sb = sb.get("type") or sb.get("mode") if isinstance(sb, dict) else sb
    if not ap and not sb:
        return None
    return f"{ap or '?'}/{sb or '?'}"


def parse_codex(path: Path, mtime: float, home: Path | None = None) -> Session | None:
    s = Session("codex", mtime)
    state: dict = {}
    fallback_user: list[str] = []
    saw_event_user = False
    for o, _ in _iter_json_lines(path):
        if o is None:
            continue
        t = o.get("type")
        p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
        pt = p.get("type")
        s.compactions += anti_rot._detect_entry_compaction(o, state)
        if t == "session_meta":
            src = p.get("source")
            orig = str(p.get("originator") or "").lower()
            if (isinstance(src, dict) and "subagent" in src) or "subagent" in orig or p.get("thread_source") == "subagent":
                return None
            if "t3" in orig:
                s.via_t3 = True
            elif orig == "codex_exec" or src == "exec":
                s.automated = True
            if not s.project:
                s.project = project_of(p.get("cwd"), home)
        elif t == "turn_context":
            if isinstance(p.get("model"), str) and p["model"]:
                s.models[p["model"]] += 1
            mode = _codex_mode(p)
            if mode:
                s.modes.add(mode)
            if not s.project:
                s.project = project_of(p.get("cwd"), home)
        elif t == "event_msg":
            if pt == "user_message" and isinstance(p.get("message"), str):
                saw_event_user = True
                text = clean_prompt(p["message"])
                if text.strip():
                    s.user_turns += 1
                    s.lang.update(lang_weights(text))
            elif pt == "item_completed" and isinstance(p.get("item"), dict):
                it = p["item"]
                kind = it.get("type")
                if kind == "CommandExecution":
                    s.tools["shell"] += 1
                    cmd = it.get("command")
                    _skills_in(cmd if isinstance(cmd, str) else json.dumps(cmd, ensure_ascii=False), s)
                elif kind == "McpToolCall":
                    srv, tool = it.get("server"), it.get("tool")
                    if isinstance(srv, str) and isinstance(tool, str):
                        s.tools[f"mcp__{srv}__{tool}"] += 1
                elif kind == "FileChange":
                    s.tools["apply_patch"] += 1
                    ch = it.get("changes")
                    paths = ch.keys() if isinstance(ch, dict) else (
                        [c.get("path") for c in ch if isinstance(c, dict)] if isinstance(ch, list) else [])
                    for fp in paths:
                        e = ext_of(fp)
                        if e:
                            s.exts[e] += 1
                elif kind in ("WebSearch", "ImageView", "ImageGeneration"):
                    s.tools[{"WebSearch": "web_search", "ImageView": "view_image",
                             "ImageGeneration": "image_generation"}[kind]] += 1
        elif t == "response_item":
            if pt in ("function_call", "custom_tool_call"):
                name = p.get("name")
                arg = p.get("input") if pt == "custom_tool_call" else p.get("arguments")
                if isinstance(name, str) and name and name != "exec":
                    s.tools[name] += 1
                if isinstance(arg, str):
                    _skills_in(arg, s)
                    if name == "apply_patch":
                        for m in PATCH_FILE_RE.finditer(arg):
                            e = ext_of(m.group(1) or m.group(2))
                            if e:
                                s.exts[e] += 1
            elif pt == "local_shell_call":
                s.tools["shell"] += 1
            elif pt == "message" and p.get("role") == "user":
                raw = anti_rot._extract_codex_user_blocks_text(p.get("content"))
                if raw:
                    fallback_user.append(raw)
    if not saw_event_user:
        for raw in fallback_user:
            text = clean_prompt(raw)
            if text.strip():
                s.user_turns += 1
                s.lang.update(lang_weights(text))
    return s if (s.user_turns or s.tools) else None


def parse_antigravity(path: Path, mtime: float, home: Path | None = None, via_t3: bool = False) -> Session | None:
    s = Session("antigravity", mtime, via_t3=via_t3)
    state: dict = {}
    guesses = 0
    for o, _ in _iter_json_lines(path):
        if o is None:
            continue
        t = o.get("type")
        s.compactions += anti_rot._detect_entry_compaction(o, state)
        if t == "USER_INPUT":
            raw = o.get("content")
            if not isinstance(raw, str):
                continue
            if not s.project:
                m = AGY_CWD_RE.search(raw) or AGY_WS_RE.search(raw)
                if m:
                    s.project = project_of(m.group(1).strip(), home)
            inner = re.findall(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", raw)
            text = clean_prompt("\n".join(inner) if inner else raw)
            if text.strip():
                s.user_turns += 1
                s.lang.update(lang_weights(text))
        elif t == "PLANNER_RESPONSE":
            model = o.get("model")
            if isinstance(model, str) and model:
                s.models[model] += 1
            for tc in o.get("tool_calls") or []:
                if not isinstance(tc, dict) or not isinstance(tc.get("name"), str):
                    continue
                name = tc["name"]
                s.tools[name] += 1
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if name in AGY_WRITE_TOOLS:
                    e = ext_of(args.get(AGY_WRITE_TOOLS[name]))
                    if e:
                        s.exts[e] += 1
                if not s.project and guesses < 20:
                    fp = args.get("Path") or args.get(AGY_WRITE_TOOLS.get(name, "Path"))
                    if isinstance(fp, str) and fp:
                        guesses += 1
                        s.project = repo_root_name(fp, home)
                _skills_in(args.get("Path") or args.get("AbsolutePath") or args.get("CommandLine"), s)
    return s if (s.user_turns or s.tools) else None


# ---------- 找檔 ----------

def _glob_recent(root: Path, pattern: str, cutoff: float):
    try:
        if not root.is_dir():
            return
        # 排序：Linux 列目錄不照字母排，同分項目（副檔名、skill、語言）的先後與報告前幾名會跟著檔案系統變
        for p in sorted(root.glob(pattern)):
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime >= cutoff and st.st_size > 0:
                yield p, st
    except OSError:
        return


def transcript_files(sources: dict, cutoff: float):
    """sources：{"claude-code": [設定目錄…], "codex": […], "antigravity": [(資料夾, via_t3)…]}。
    回傳 [(provider, 路徑, stat, via_t3)]，以實際路徑去重（T3 的 Codex 影子目錄是連結）。"""
    seen, out = set(), []

    def add(provider, p, st, via_t3=False):
        try:
            key = os.path.normcase(os.path.realpath(p))
        except (OSError, ValueError):
            key = os.path.normcase(str(p))
        if key in seen:
            return
        seen.add(key)
        out.append((provider, p, st, via_t3))

    for d in sources.get("claude-code", []):
        for p, st in _glob_recent(Path(d) / "projects", "*/*.jsonl", cutoff):
            add("claude-code", p, st)
    for d in sources.get("codex", []):
        for pat in ("sessions/*/*/*/*.jsonl", "archived_sessions/*.jsonl"):
            for p, st in _glob_recent(Path(d), pat, cutoff):
                add("codex", p, st)
    for d, via_t3 in sources.get("antigravity", []):
        for pat in ("*/brain/*/.system_generated/logs/transcript.jsonl",
                    "brain/*/.system_generated/logs/transcript.jsonl"):
            for p, st in _glob_recent(Path(d), pat, cutoff):
                add("antigravity", p, st, via_t3)
    return out


PARSERS = {"claude-code": parse_claude, "codex": parse_codex}


def collect(sources: dict, *, now: float | None = None, days: int = 60, home: Path | None = None):
    """回傳 (sessions, read_stats)。read_stats 只有檔數、位元組、秒數、讀不到的檔數。"""
    now = time.time() if now is None else now
    t0 = time.perf_counter()
    files = transcript_files(sources, now - days * 86400)
    sessions, nbytes, errors, bad_format = [], 0, 0, 0
    for provider, p, st, via_t3 in files:
        try:
            if provider == "antigravity":
                s = parse_antigravity(p, st.st_mtime, home, via_t3)
            else:
                s = PARSERS[provider](p, st.st_mtime, home)
            nbytes += st.st_size
        except (OSError, UnicodeError, RecursionError):  # 含 SensitivePathError（PermissionError 子類）
            errors += 1
            continue
        except (TypeError, ValueError, AttributeError, KeyError, IndexError):
            # 格式不是預期的那一場：這場不計、照實計數（read.format_errors），其他對話照常統計，不中止整次掃描
            bad_format += 1
            continue
        if s is not None:
            sessions.append(s)
    return sessions, {"files": len(files), "bytes": nbytes, "unreadable": errors, "format_errors": bad_format,
                      "seconds": round(time.perf_counter() - t0, 2)}


# ---------- 彙整 ----------

def _top(counter: Counter, n: int) -> tuple[dict, int]:
    items = counter.most_common()
    head = {k: (round(v, 1) if isinstance(v, float) else v) for k, v in items[:n]}
    return head, int(sum(v for _, v in items[n:]))


MIXED_MODE = "（混合）"
UNKNOWN_MODE = "（未知）"


def session_mode(s: Session) -> str:
    """每場對話只歸一種權限模式：整場只出現一種就是那一種；中途換過（例如先放手、最後改回預設）記「（混合）」，
    不拆成多場、也不拿來推更寬的權限；完全沒紀錄記「（未知）」。"""
    if len(s.modes) == 1:
        return next(iter(s.modes))
    return MIXED_MODE if s.modes else UNKNOWN_MODE


def summarize(sessions, *, days: int, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    in_win = [s for s in sessions if s.mtime >= now - days * 86400]
    win = [s for s in in_win if not s.automated]
    automated = Counter(s.provider for s in in_win if s.automated)
    by_provider, projects, lang_sessions, lang_weight = Counter(), Counter(), Counter(), Counter()
    exts, ext_sessions, tools, skills, slash, modes, models = (Counter() for _ in range(7))
    comp_total = comp_sessions = comp_max = frontend = via_t3 = 0
    for s in win:
        by_provider[s.provider] += 1
        projects[s.project or "（未知）"] += 1
        lang_sessions[dominant_lang(s.lang)] += 1
        lang_weight.update(s.lang)
        exts.update(s.exts)
        # 每場每種只算 1 次；用排序過的鍵（不是 set）：set 的迭代順序跟著每個行程的雜湊種子變，
        # 同分項目的先後（most_common 的截斷、報告的前幾名）會跟著變
        ext_sessions.update(sorted(s.exts))
        if FRONTEND_EXTS & set(s.exts):
            frontend += 1
        tools.update(s.tools)
        skills.update(s.skills)
        slash.update(s.slash)
        modes[f"{s.provider}:{session_mode(s)}"] += 1
        models.update(sorted(s.models))
        via_t3 += 1 if s.via_t3 else 0
        if s.compactions:
            comp_total += s.compactions
            comp_sessions += 1
            comp_max = max(comp_max, s.compactions)
    total_w = sum(lang_weight.values()) or 1
    proj_top, proj_rest = _top(projects, 30)
    tool_top, tool_rest = _top(tools, 60)
    ext_top, ext_rest = _top(exts, 40)
    return {
        "days": days,
        "sessions": len(win),
        "by_provider": dict(by_provider),
        "automated_sessions_excluded": dict(automated),
        "via_t3": via_t3,
        "projects": proj_top,
        "projects_other_sessions": proj_rest,
        "languages": {"sessions": dict(lang_sessions.most_common()),
                      "share": {k: round(v / total_w, 3) for k, v in lang_weight.most_common()}},
        "edited_file_types": {"edits": ext_top, "edits_other": ext_rest,
                              "sessions": dict(ext_sessions.most_common(40))},
        "frontend_sessions": frontend,
        "tools": tool_top,
        "tools_other_calls": tool_rest,
        "skills": dict(skills.most_common(40)),
        "slash_commands": dict(slash.most_common(30)),
        "compactions": {"total": comp_total, "sessions": comp_sessions, "max_in_one_session": comp_max},
        "permission_modes": dict(modes.most_common()),
        "models_used_sessions": dict(models.most_common(30)),
    }
