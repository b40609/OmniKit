# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Agent Harness 確定性護欄（Claude Code 的 PreToolUse、PostToolUse、Stop hook，跨專案共用）。

為什麼要有：提示詞與 skill（例如 ponytail 的 SessionStart 注入）是機率性的，長對話裡會衰減；
agent 為了讓檢查變綠，常見的捷徑（reward hacking）是繞過 hook、把 lint 規則關掉、或把機密檔讀進對話。
這支只做「確定性」的事：看工具呼叫的參數，擋下或把 linter 的輸出回饋給 agent。

一、PreToolUse（Q18 兩級：第一級與 1、3、4 擋下時印 permissionDecision: deny，理由會回給 agent；第二級見 5）
  1. 防繞過：`git commit --no-verify`／`-n`、`git push --no-verify`、`git -c core.hooksPath=…`、`HUSKY=0 git commit`、
     `SKIP=… git commit`（pre-commit／prek 的跳過變數）。
  2. 機密檔不進對話：Read／Grep 讀 `.env`、`.env.local`、`*.pem`、`*.key`、`*.secret.key`、`cookies*.txt`、`id_rsa` 這類檔，
     或 Bash 用 cat、type、Get-Content、head、tail、less、grep、sed… 讀它們。範例檔（`.env.example`、`.env.sample`、
     `.env.template`、`*.example.pem`…）放行；只看檔名或存不存在（ls、test -f、git check-ignore）不擋。
  3. 門禁設定不准偷關：Edit／Write／MultiEdit 改 linter 或 hook 設定（pyproject.toml、ruff.toml、.eslintrc*、eslint.config.*、
     .stylelintrc*、stylelint.config.*、biome.json、.oxlintrc.json、.pre-commit-config.yaml、setup.cfg、tox.ini…），
     一次新增 3 個以上的 ignore／disable／skip 類項目就擋，要 agent 改程式碼而不是關規則；1、2 個放行，
     PostToolUse 時提醒一次。使用者真的要放寬：設 OMNIKIT_LINT_RELAX=allow。
  4. 測試假綠燈：Bash 跑測試（pytest、python -m pytest／unittest、uv run …、npm／pnpm／yarn／bun test、cargo／go test、
     vitest、jest、--selftest）接 pipe 給 tail、head、grep、rg、findstr、tee… 而沒開 pipefail、也沒看 PIPESTATUS，就擋
     （複合指令逐段看，`set -o pipefail` 在前面的段落也算；bash -c '…' 巢狀遞迴）。PowerShell 只擋接原生過濾指令
     （findstr、tail…），因為 Claude Code 的 PowerShell 工具回報 $LASTEXITCODE，cmdlet（Select-Object 等）收尾不會蓋掉它。
     使用者真的要放行：設 OMNIKIT_PIPE_GUARD=allow。
  2 補充（Q18 第一級，只看被讀寫的檔案路徑）：grep／rg／findstr／Select-String 的搜尋樣式不算讀檔（rg -n id_rsa src 放行），
     但檔案參數、-g／--glob／--include 檔名樣式都看（不分大小寫、逗號陣列、合併短旗標、Windows 反斜線路徑）；
     `cat > f <<'EOF'` 這類分隔字加引號、只是寫檔的 heredoc 內文不掃（未加引號的 <<EOF 內文會執行 $(…)，照掃）；
     Edit／Write／MultiEdit 與 Codex 的 apply_patch 碰到機密檔也擋。
  5. 破壞性指令（Q18 第二級，要使用者點頭）：baseline「先確認才做」的 9 類——刪檔、清空或遞迴刪目錄、git reset --hard、
     git push -f（含 --force-with-lease、+refspec）、git clean -f、資料庫 DROP、TRUNCATE（含 DELETE FROM 無 WHERE、FLUSHALL）、
     改 schema（ALTER TABLE）、強制刪分支（git branch -D、git push --delete）。Claude Code 回 permissionDecision: ask（原生確認框，
     T3 全權限模式也會轉成審批卡）；Codex 的 ask 官方標明「parsed but not supported」會照樣執行、Antigravity 的 force_ask 在 T3
     全權限下由 T3 自動允許，所以兩家與認不出來的呼叫端一律 deny 並要求先問，使用者同意後在指令尾端加 `# omnikit:user-confirmed`
     重送（只有 deny 路徑認這個註解，且只認引號外、整個指令最後的真註解；apply_patch 不認）。
     豁免：目標全是明確的快取或自動產物（node_modules、__pycache__、.pytest_cache、.next…；dist、build 不算）或暫存目錄、
     rmdir 不帶遞迴、git clean -n、git worktree remove 不帶 --force、git branch -d。設 OMNIKIT_DESTRUCTIVE_GUARD=off 只關這一級。
二、PostToolUse：改完 `.py`／`.pyi` 時，本機有 ruff 就對那一個檔案跑 `ruff check --output-format concise --no-fix`
   （毫秒級），有錯就用 decision: block 把輸出回給 agent 當場修；沒裝 ruff、逾時或任何錯誤都安靜略過。
   改過的 .py 記在 ~/.omnikit/harness/edited-<session>.json，給 Stop 用。
三、Stop：這段對話改過的 .py 還有 ruff 錯誤，就擋回去一次；第二次收尾（stop_hook_active）一定放行，不會無限迴圈。

所有錯誤都安靜結束（exit 0），檢查壞掉不能卡住對話；但每次靜默失效會記一行到 <狀態目錄>/harness/hook-errors.jsonl
（只記時間、hook、例外類型與截斷訊息），doctor 顯示次數。OMNIKIT_HARNESS=off 整個關掉。
註冊範圍：Claude Code（薄 plugin 與 claude_allow.py 備案）、Antigravity（薄 plugin）與 Codex（codex_hooks.py 寫進
config.toml 的 [[hooks.PreToolUse]]，matcher 只收 Bash 與 apply_patch，要在 /hooks 信任才會跑）。輸入同時吃 Claude Code／Codex 的
snake_case（hook_event_name、tool_name、tool_input）與 Antigravity 的 camelCase（hookEventName、toolCall.name 為
run_command／write_file／edit_file、toolCall.args、continuationActive），見 normalize()。Antigravity 的 PostToolUse
只收空 JSON {}、不能注入文字，所以只記下改過的檔案、一律回 {}，ruff 問題在 Stop 擋（continuationActive 當
stop_hook_active，第二次放行）；PreToolUse 放行回傳官方必填的 {"decision": "allow"}，攔截回傳 {"decision": "deny", "reason": ...}。

用法：uv run engine/scripts/harness_hooks.py             從 stdin 讀 hook 輸入（hook 用）
      uv run engine/scripts/harness_hooks.py --selftest
"""
# 型別註記延後求值：定義函式時不碰 Path／鎖型別，才能延遲匯入（WP-C）
from __future__ import annotations

import _thread
import json
import os
import re
import sys
import time
from collections import Counter
from itertools import pairwise

# ---------- WP-C：依事件延遲匯入 ----------
# hook 每次都是新行程，模組匯入成本每次都付。常用放行路徑（PreToolUse 的 Bash、Read、Grep）用不到的
# 標準庫（pathlib 連帶 fnmatch、glob、contextlib；threading、datetime、shlex）改成第一次用到才載入，
# 模組層正規式改成第一次用到才編譯。對外名稱（Path、各正規式常數、函式）與判定行為完全不變。


class _LazyPath:
    """pathlib.Path 的延遲替身：第一次被呼叫或取屬性（Path.home()、Path.cwd()）時才 import pathlib，
    並把本模組全域的 Path 換成真正的類別，之後的呼叫不再經過替身。"""

    __slots__ = ()

    def __call__(self, *args, **kwargs):
        return _load_pathlib()(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(_load_pathlib(), name)


def _load_pathlib():
    global Path
    from pathlib import Path as _RealPath
    Path = _RealPath
    return _RealPath


Path = _LazyPath()


class _LazyPattern:
    """模組層正規式的延遲編譯替身：第一次用到 .search／.match… 才 re.compile，之後把編譯好的方法直接掛在實例上。"""

    _ATTRS = ("search", "match", "fullmatch", "sub", "subn", "split", "findall", "finditer",
              "pattern", "flags", "groups", "groupindex", "scanner")

    def __init__(self, pattern, flags=0):
        self._lazy_args = (pattern, flags)

    def __getattr__(self, name):
        if name.startswith("__") or name == "_lazy_args":
            raise AttributeError(name)
        compiled = re.compile(*self._lazy_args)
        for attr in self._ATTRS:
            setattr(self, attr, getattr(compiled, attr))
        return getattr(compiled, name)


def _lazy_re(pattern, flags=0) -> _LazyPattern:
    return _LazyPattern(pattern, flags)


def _lazy_contextmanager(func):
    """contextlib.contextmanager 的延遲版：第一次呼叫才載入 contextlib，用法與回傳的 context manager 完全相同。"""
    wrapped = None

    def wrapper(*args, **kwargs):
        nonlocal wrapped
        if wrapped is None:
            from contextlib import contextmanager
            wrapped = contextmanager(func)
        return wrapped(*args, **kwargs)

    wrapper.__name__ = func.__name__
    wrapper.__qualname__ = func.__qualname__
    wrapper.__doc__ = func.__doc__
    wrapper.__wrapped__ = func
    return wrapper


OFF = ("0", "off", "false", "no")
RUFF_TIMEOUT = 10
MAX_FEEDBACK = 3000
RELAX_BLOCK_AT = 3  # 一次新增這麼多個 ignore／disable／skip 類項目就擋


def state_dir() -> Path:
    raw = os.environ.get("OMNIKIT_STATE_DIR") or os.environ.get("OMNIKIT_STATE")
    return Path(raw) if raw else Path.home() / ".omnikit"


def record_tripwire(rule: str, session_id: str, agy: bool = False, env=None) -> None:
    """真實工作階段觸發攔截時記錄輕量絆線計數（不含指令或機密內容），供模型換代時判斷該護欄是否仍有命中。"""
    env = os.environ if env is None else env
    if not session_id or str(env.get("OMNIKIT_TRIPWIRE_LOG", "")).lower() in OFF:
        return
    try:
        from datetime import UTC, datetime
        raw = env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")
        base = Path(raw) if raw else state_dir()
        p = base / "harness" / "tripwire-hits.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hook": "harness_hooks",
            "rule": rule,
            "agent": "antigravity" if agy else "claude_or_codex",
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------- 1. 防繞過 ----------

SEGMENT_SPLIT = _lazy_re(r"&&|\|\||;|\||\n|`|\$\(")
ENV_ASSIGN = _lazy_re(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
# 包在別的指令後面的 wrapper：env、timeout、command、sudo、time、nice、nohup、exec、stdbuf、PowerShell 的 &、call、start
WRAPPERS = {"env", "timeout", "gtimeout", "command", "sudo", "time", "nice", "nohup", "exec", "stdbuf", "&", "call", "start"}
_ENV_VALUE_FLAGS = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "--block-signal", "--default-signal", "--ignore-signal"}
_TIMEOUT_VALUE_FLAGS = {"-s", "--signal", "-k", "--kill-after"}
_NICE_VALUE_FLAGS = {"-n", "--adjustment"}
_SUDO_VALUE_FLAGS = {"-u", "--user", "-g", "--group", "-C", "--close-from", "-h", "--host", "-p", "--prompt", "-r", "--role", "-t", "--type", "-U", "--other-user", "-T", "--command-timeout"}
_EXEC_VALUE_FLAGS = {"-a"}
_STDBUF_VALUE_FLAGS = {"-i", "--input", "-o", "--output", "-e", "--error"}
_BASH_EXE_RE = _lazy_re(r"(?i)(?:ba|z|da|k)?sh(?:\.exe)?")
_PS_EXE_RE = _lazy_re(r"(?i)(?:pwsh|powershell)(?:\.exe)?")
_CMD_EXE_RE = _lazy_re(r"(?i)cmd(?:\.exe)?")
_BASH_VALUE_LONG_FLAGS = {"--rcfile", "--init-file"}
_PS_VALUE_FLAGS = {
    "-executionpolicy", "-ep", "-windowstyle", "-w", "-inputformat", "-if",
    "-outputformat", "-of", "-workingdirectory", "-wd", "-configurationname",
    "-config", "-settingsfile", "-custompipename", "-version", "-v",
}
_PS_CMD_FLAG_RE = _lazy_re(r"(?i)^-c(?:o(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?)?$")
_PS_SKIP_FLAGS = {"-file", "-f", "-encodedcommand", "-ec", "-e", "-enc"}
_CTRL_BLOCK_KEYWORDS = {"if", "elseif", "elif", "else", "try", "catch", "finally", "while", "until", "for", "foreach", "switch"}
_CTRL_PREFIX_KEYWORDS = {"then", "else", "do", "if", "elif", "!"}
# 在同一串指令裡先設好跳過變數：export HUSKY=0、$env:HUSKY="0"、set SKIP=ruff、GIT_CONFIG_KEY_0=core.hooksPath
SKIP_VAR = _lazy_re(r"(?i)(?:\bexport\s+|\$env:|\bset\s+)(HUSKY|SKIP|PREK_SKIP|PRE_COMMIT_ALLOW_NO_CONFIG)\s*=\s*[\"']?([^\s\"';]*)")
GIT_CONFIG_ENV = _lazy_re(r"(?i)\bGIT_CONFIG_(?:KEY_\d+|PARAMETERS)\s*=\s*[\"']?[^\"'\s]*core\.hookspath")
OWN_HOOK_DIRS = (".githooks", ".husky")  # repo 自己的 hook 目錄（install.ps1 設的就是 .githooks），不算繞過
# 僅列必填下一個獨立參數值的 git commit 旗標（含 git 唯一長選項縮寫）；選填旗標如 -u/--untracked-files/-S 絕不可列入以免吃掉下一個旗標
COMMIT_VALUE_FLAGS = {"-m", "-F", "-C", "-c", "-t", "-U"}
_COMMIT_VALUE_LONG_PREFIXES = (
    ("--message", "--m"),
    ("--file", "--fil"),
    ("--fixup", "--fix"),
    ("--author", "--au"),
    ("--date", "--da"),
    ("--reedit-message", "--ree"),
    ("--reuse-message", "--reu"),
    ("--squash", "--sq"),
    ("--trailer", "--tr"),
    ("--template", "--te"),
    ("--cleanup", "--c"),
    ("--pathspec-from-file", "--pathspec-fr"),
    ("--unified", "--uni"),
    ("--inter-hunk-context", "--inter-"),
)
_COMMIT_SHORT_INLINE_VALUE = frozenset("mFCctuSU")  # 單短橫線裡遇這些旗標時，同 token 後續字元屬 inline 參數值
_COMMIT_SHORT_REQUIRED_NEXT = frozenset("mFCctU")   # 僅當位於短旗標串最末字元時，才會消費下一個獨立 token 當參數值


def _split_shell_segments(cmd: str) -> list[str]:
    """引號感知切段：在引號外切分 &&、||、;、|、換行，並剝除引號外詞首 # 註解；雙引號內 $(...) 與 `...` 也一併切出檢查。"""
    return [s for s, _ in _split_shell_segments_ops(cmd)]


def _split_shell_segments_ops(cmd: str) -> list[tuple[str, str]]:
    """同 _split_shell_segments，但每段附上緊接在後的分隔符（"|"、"|&"、"||"、"&&"、";"、"\\n"、"`"、"$("；最後一段為 ""），
    讓 pipe 假綠燈檢查分得出單一 |／|& 管線與 || 邏輯或。"""
    return [(s, op) for s, op, _, _ in _split_shell_segments_spans(cmd)]


def _split_shell_segments_spans(cmd: str, *, dispatch: bool = False) -> list[tuple[str, str, int, int]]:
    """同 _split_shell_segments_ops，並回傳每段在 cmd 中的 (start, end) 索引，供逐段精準解析巢狀外殼與 PowerShell { ... } script block。"""
    segs: list[tuple[str, str, int, int]] = []
    buf: list[str] = []
    buf_start: int | None = None
    buf_end = 0
    i, n = 0, len(cmd)
    quote: str | None = None

    def add(start_idx: int, text: str):
        nonlocal buf_start, buf_end
        if buf_start is None:
            buf_start = start_idx
        buf.append(text)
        buf_end = start_idx + len(text)

    def flush(op: str = ""):
        nonlocal buf_start, buf_end
        raw = "".join(buf)
        s = raw.strip()
        if s and buf_start is not None:
            ltrim = len(raw) - len(raw.lstrip())
            rtrim = len(raw) - len(raw.rstrip())
            segs.append((s, op, buf_start + ltrim, buf_end - rtrim))
        buf.clear()
        buf_start = None
        buf_end = 0

    while i < n:
        ch = cmd[i]
        if quote == "'":
            add(i, ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and cmd[i + 1] in ('"', "\\", "$", "`"):
                add(i, cmd[i:i + 2])
                i += 2
                continue
            if ch == '"':
                add(i, ch)
                quote = None
                i += 1
                continue
            if cmd[i:i + 2] == "$(":
                flush("$(")
                i += 2
                continue
            if ch == "`":
                flush("`")
                i += 1
                continue
            add(i, ch)
            i += 1
            continue
        # 引號外
        if ch in ("'", '"'):
            quote = ch
            add(i, ch)
            i += 1
            continue
        if ch == "#" and (not buf or buf[-1][-1].isspace() or buf[-1][-1] in ("(", "{")):
            # 行尾註解直到換行
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if cmd[i:i + 2] in ("&&", "||", "|&", "$("):
            flush(cmd[i:i + 2])
            i += 2
            continue
        # 新派工另辨識單一 & 串接（偶數個前導 ^ 代表字面 ^ 後仍為串接），保留重導向、跳脫和引號內的文字。
        if dispatch and ch == "&" and cmd[i + 1:i + 2] != ">":
            carets = 0
            k = i - 1
            while k >= 0 and cmd[k] == "^":
                carets += 1
                k -= 1
            if carets % 2 == 0 and (not i or cmd[i - 1] not in "<>\\`"):
                flush(ch)
                i += 1
                continue
        if ch in (";", "|", "\n", "`"):
            flush(ch)
            i += 1
            continue
        add(i, ch)
        i += 1
    flush()
    return segs


def _shell_tokens_meta(seg: str) -> list[tuple[str, bool, int]]:
    """引號感知分詞並附 (token, 是否有引號, 在 seg 中的起始偏移)；引號外的 { 與 } 獨立輸出，供識別 PowerShell script block。"""
    toks: list[tuple[str, bool, int]] = []
    cur: list[str] = []
    has_tok = False
    quoted = False
    tok_start = 0
    i, n = 0, len(seg)
    quote: str | None = None

    def emit():
        nonlocal has_tok, quoted
        if has_tok:
            toks.append(("".join(cur), quoted, tok_start))
            cur.clear()
            has_tok = False
            quoted = False

    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and seg[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            if ch == '"':
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            if not has_tok:
                tok_start = i
            quote = ch
            has_tok = True
            quoted = True
            i += 1
            continue
        if ch == "#" and not has_tok:
            break
        if ch.isspace() or ch in ("(", ")"):
            emit()
            i += 1
            continue
        if ch in ("{", "}"):
            emit()
            toks.append((ch, False, i))
            i += 1
            continue
        if not has_tok:
            tok_start = i
        cur.append(ch)
        has_tok = True
        i += 1
    emit()
    return toks


def _extract_balanced_braces(cmd: str, open_pos: int) -> tuple[str, int] | None:
    """從 cmd[open_pos] == '{' 起掃描平衡大括號區塊（忽略單雙引號內的 { 與 } 及詞首 # 註解），回傳 (區塊內容, 閉括號索引)。"""
    if open_pos < 0 or open_pos >= len(cmd) or cmd[open_pos] != "{":
        return None
    depth = 0
    quote: str | None = None
    i, n = open_pos, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and cmd[i + 1] == "'":
                    i += 2  # PowerShell 單引號內的 '' 跳脫
                    continue
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch in ("`", "\\") and i + 1 < n and cmd[i + 1] in ('"', "`", "\\", "$"):
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#" and (i == open_pos or cmd[i - 1].isspace() or cmd[i - 1] in ("{", "(")):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return cmd[open_pos + 1:i], i
        i += 1
    return None


def _strip_control_prefix_meta(meta: list[tuple[str, bool, int]]) -> list[tuple[str, bool, int]]:
    """剝除控制結構語句前綴（如 PowerShell 的 `if ($true) { ... }`、`try { ... }`、`if (...) { a } else { ...`、
    `} else { ...`，或 Bash 的 `then`/`else`/`do`/`!`），讓區塊內真正執行的主指令與巢狀外殼可被辨識，
    絕不觸及 echo／rg 等一般指令。"""
    m = list(meta)
    # 1. 若控制語句在同一段內含已閉合分支加上未閉合的尾端區塊（例如 `if ($false) { a } else { pytest 2>&1` 緊接 | 前），
    #    真正接到管線左端的指令在最後一個尚未閉合的引號外 `{` 之後。
    if m and not m[0][1] and (m[0][0] in ("{", "}") or m[0][0].lower() in (_CTRL_BLOCK_KEYWORDS | _CTRL_PREFIX_KEYWORDS)):
        open_stack: list[int] = []
        for idx, (tv, tq, _) in enumerate(m):
            if not tq and tv == "{":
                open_stack.append(idx)
            elif not tq and tv == "}" and open_stack:
                open_stack.pop()
        if open_stack:
            m = m[open_stack[-1] + 1:]
    while m:
        val, is_q, _ = m[0]
        if not is_q and val in ("{", "}"):
            m.pop(0)
            continue
        low = val.lower()
        if not is_q and low in _CTRL_BLOCK_KEYWORDS:
            brace_i = next((idx for idx, (tv, tq, _) in enumerate(m[1:], start=1) if not tq and tv == "{"), None)
            if brace_i is not None:
                m = m[brace_i + 1:]
                continue
        if not is_q and low in _CTRL_PREFIX_KEYWORDS:
            m.pop(0)
            continue
        break
    return m


def _iter_control_block_bodies(seg: str, seg_start: int) -> list[tuple[str, int]]:
    """若段落以控制結構或 PowerShell 呼叫區塊開頭（如 `if (...) { ... } else { ... }`、`try { ... } catch { ... }`、
    `& { ... }`、`. { ... }`）且含引號外已閉合 `{ ... }` 區塊，逐一擷取各頂層區塊內容與起始偏移；一般指令回傳空清單。"""
    meta = _shell_tokens_meta(seg)
    idx0 = 0
    while idx0 < len(meta) and not meta[idx0][1] and meta[idx0][0] in ("&", "."):
        idx0 += 1
    if idx0 >= len(meta) or meta[idx0][1]:
        return []
    first = meta[idx0][0]
    if first not in ("{", "}") and first.lower() not in (_CTRL_BLOCK_KEYWORDS | _CTRL_PREFIX_KEYWORDS):
        return []
    bodies: list[tuple[str, int]] = []
    i, n = 0, len(seg)
    quote: str | None = None
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and seg[i + 1] in ('"', "\\", "$", "`"):
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "{":
            blk = _extract_balanced_braces(seg, i)
            if blk is None:
                break
            body, close_i = blk
            bodies.append((body, seg_start + i + 1))
            i = close_i + 1
            continue
        i += 1
    return bodies


def _strip_wrappers_index(vals: list[str], quoted: list[bool] | None = None, *, strip_braces: bool = False) -> int:
    """回傳剝除前導環境變數賦值與常見 wrapper（含 `env --`、`timeout 8s`、`nice`、`sudo`、`exec`、`stdbuf`、`command`）後的起始索引。
    `command -v`/`-V` 屬查詢指令，絕不剝除。"""
    n = len(vals)
    i = 0

    def _is_q(k: int) -> bool:
        return bool(quoted[k]) if quoted is not None else False

    while i < n:
        v = vals[i]
        q = _is_q(i)
        if strip_braces and not q and v in ("{", "}"):
            i += 1
            continue
        if not q and ENV_ASSIGN.fullmatch(v):
            i += 1
            continue
        if q:
            break
        raw_exe = _exe_name(v)
        exe, _ = _strip_exe_suffix(raw_exe)
        if exe == "env":
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _ENV_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-") or ENV_ASSIGN.fullmatch(t):
                    i += 1
                    continue
                break
            continue
        if exe in ("timeout", "gtimeout"):
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _TIMEOUT_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            if i < n:
                i += 1  # 跳過 timeout 必填的 <duration> 參數
            continue
        if exe == "command":
            # command -v / -V 是查詢指令路徑，不是執行
            j = i + 1
            is_query = False
            while j < n and not _is_q(j) and vals[j].startswith("-") and vals[j] != "--":
                if any(ch in ("v", "V") for ch in vals[j][1:]):
                    is_query = True
                    break
                j += 1
            if is_query:
                break
            i += 1
            while i < n and not _is_q(i):
                if vals[i] == "--":
                    i += 1
                    break
                if vals[i] == "-p":
                    i += 1
                    continue
                break
            continue
        if exe == "nice":
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _NICE_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if exe == "sudo":
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _SUDO_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-") or ENV_ASSIGN.fullmatch(t):
                    i += 1
                    continue
                break
            continue
        if exe == "exec":
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _EXEC_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if exe == "stdbuf":
            i += 1
            while i < n and not _is_q(i):
                t = vals[i]
                if t == "--":
                    i += 1
                    break
                if t in _STDBUF_VALUE_FLAGS:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if exe in ("time", "nohup", "&", "call", "start"):
            i += 1
            if exe == "time":
                while i < n and not _is_q(i) and vals[i] in ("-p", "--"):
                    ended = vals[i] == "--"
                    i += 1
                    if ended:
                        break
            elif exe == "nohup" and i < n and not _is_q(i) and vals[i] == "--":
                i += 1
            continue
        break
    return i


def _strip_wrappers_meta(meta: list[tuple[str, bool, int]]) -> list[tuple[str, bool, int]]:
    vals = [v for v, _, _ in meta]
    quoted = [q for _, q, _ in meta]
    start = _strip_wrappers_index(vals, quoted, strip_braces=True)
    return meta[start:]


def _extract_nested_shell(cmd: str, seg: str, seg_start: int) -> tuple[str, str, bool, int | None] | None:
    """只針對單一已切段指令的真實主指令解析巢狀外殼（絕不掃描 printf／echo／rg 引號內的範例文字）。
    回傳 (外殼家族 'bash'|'powershell'|'cmd', 內層命令字串, 是否以選項開啟 pipefail, script block 閉括號索引或 None)。"""
    meta = _strip_wrappers_meta(_strip_control_prefix_meta(_shell_tokens_meta(seg)))
    if not meta:
        return None
    head = meta[0][0]
    if head.startswith("&") and len(head) > 1:
        head = head[1:]
    sh_exe = _exe_name(head)

    if _BASH_EXE_RE.fullmatch(sh_exe):
        init_pf = False
        saw_c = False
        idx = 1
        while idx < len(meta):
            val, is_q, _ = meta[idx]
            if not is_q and val == "--":
                return ("bash", meta[idx + 1][0], init_pf, None) if (saw_c and idx + 1 < len(meta)) else None
            if not is_q and val in _BASH_VALUE_LONG_FLAGS:
                idx += 2
                continue
            if not is_q and re.fullmatch(r"[-+][A-Za-z]+", val):
                has_o = "o" in val[1:]
                has_c = val.startswith("-") and "c" in val[1:]
                if has_o:
                    if idx + 1 >= len(meta):
                        return None
                    if meta[idx + 1][0] == "pipefail":
                        init_pf = val.startswith("-")
                    idx += 2
                else:
                    idx += 1
                if has_c:
                    saw_c = True
                continue
            if not is_q and val.startswith("--"):
                idx += 1
                continue
            return ("bash", val, init_pf, None) if saw_c else None
        return None

    if _PS_EXE_RE.fullmatch(sh_exe):
        idx = 1
        while idx < len(meta):
            val, is_q, pos = meta[idx]
            if not is_q and val == "{":
                # PowerShell 允許省略 -Command 直接傳 script block：pwsh -NoProfile { ... }
                blk = _extract_balanced_braces(cmd, seg_start + pos)
                return ("powershell", blk[0], False, blk[1]) if blk else None
            if is_q or not val.startswith("-"):
                return None
            low = val.lower()
            if low in _PS_SKIP_FLAGS:
                return None
            if ":" in val:
                flag_part, _, rest_part = val.partition(":")
                flag_low = flag_part.lower()
                if flag_low in _PS_SKIP_FLAGS:
                    return None
                if _PS_CMD_FLAG_RE.fullmatch(flag_part):
                    if rest_part:
                        return None if rest_part == "-" else ("powershell", rest_part, False, None)
                    # -Command: <下一個參數>
                elif flag_low in _PS_VALUE_FLAGS:
                    idx += 1 if rest_part else 2
                    continue
                else:
                    idx += 1
                    continue
            elif low in _PS_VALUE_FLAGS:
                idx += 2
                continue
            elif not _PS_CMD_FLAG_RE.fullmatch(val):
                idx += 1
                continue
            # 解析 -Command 後方的實際參數（支援 & { ... }、{ ... }、引號字串與裸命令）
            idx += 1
            if idx >= len(meta):
                return None
            if (not meta[idx][1] and meta[idx][0] == "&"
                    and idx + 1 < len(meta) and not meta[idx + 1][1] and meta[idx + 1][0] == "{"):
                idx += 1
            nxt_val, nxt_q, nxt_pos = meta[idx]
            if not nxt_q and nxt_val == "{":
                blk = _extract_balanced_braces(cmd, seg_start + nxt_pos)
                return ("powershell", blk[0], False, blk[1]) if blk else None
            if not nxt_q and nxt_val == "-":
                return None
            if nxt_q and idx == len(meta) - 1:
                return ("powershell", nxt_val, False, None)
            if nxt_q:
                return ("powershell", " ".join(v for v, _, _ in meta[idx:]), False, None)
            return ("powershell", seg[nxt_pos:], False, None)
        return None

    if _CMD_EXE_RE.fullmatch(sh_exe):
        idx = 1
        while idx < len(meta):
            val, is_q, _ = meta[idx]
            if not is_q and val.lower() in ("/c", "/k"):
                if idx + 1 >= len(meta):
                    return None
                nxt_val, nxt_q, nxt_pos = meta[idx + 1]
                if nxt_q and idx + 1 == len(meta) - 1:
                    return ("cmd", nxt_val, False, None)
                return ("cmd", seg[nxt_pos:], False, None)
            if not is_q and val.startswith("/"):
                idx += 1
                continue
            return None
        return None

    return None


def _shell_tokens(seg: str) -> list[str]:
    """引號感知分詞：保留引號內參數值（去外殼引號，不清空內容），雙引號內還原 \\\" 並保留 Windows 反斜線，引號外括號視同分隔符。"""
    toks: list[str] = []
    cur: list[str] = []
    has_tok = False
    i, n = 0, len(seg)
    quote: str | None = None

    def emit():
        nonlocal has_tok
        if has_tok:
            toks.append("".join(cur))
            cur.clear()
            has_tok = False

    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and seg[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            if ch == '"':
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            has_tok = True
            i += 1
            continue
        if ch == "#" and not has_tok:
            break
        if ch.isspace() or ch in ("(", ")", "{", "}"):
            emit()
            i += 1
            continue
        cur.append(ch)
        has_tok = True
        i += 1
    emit()
    return toks


def _git_segments(cmd: str):
    """拆成一段一段的指令，回傳 (環境變數前綴, git 之後的 token)；不是 git 的段落略過。"""
    for seg in _split_shell_segments(cmd):
        toks = _shell_tokens(seg)
        env = [t for t in toks[:_strip_wrappers_index(toks)] if ENV_ASSIGN.fullmatch(t)]
        toks = _strip_wrappers(toks)
        if toks and re.fullmatch(r"(?:.*[/\\])?git(?:\.exe)?", toks[0], re.IGNORECASE):
            yield env, toks[1:]


# git 全域參數裡吃「下一個獨立參數」當值的（git.c handle_options，只認完全相同、不認縮寫）：--config-env 名稱=環境變數
# 也是設定（--config-env clean.requireForce=VAR、core.hooksPath=VAR），漏列就會把值當成子指令、整個指令跳過不看（R3-D3）
_GIT_GLOBAL_VALUE = ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source", "--super-prefix")


def _subcommand(args):
    """跳過 git 的全域參數，回傳 (子指令, 子指令後面的參數, 全域參數)。"""
    glob = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _GIT_GLOBAL_VALUE:
            glob += args[i:i + 2]
            i += 2
            continue
        if a.startswith("-"):
            glob.append(a)
            i += 1
            continue
        return a, args[i + 1:], glob
    return None, [], glob


def _is_no_verify(tok: str) -> bool:
    """git 接受沒有歧義的長參數縮寫：--no-veri 起跳就只剩 --no-verify（--no-ver 還會撞到 --no-verbose）。"""
    return len(tok) >= len("--no-veri") and "--no-verify".startswith(tok)


def _scan_commit_short_flag(tok: str) -> tuple[bool, bool]:
    """掃描單短橫線旗標串（如 -anm、-Fnotes、-au）：回傳 (是否含 -n, 是否必填消費下一個獨立 token)。"""
    if not (len(tok) >= 2 and tok[0] == "-" and tok[1] != "-"):
        return False, False
    for idx in range(1, len(tok)):
        ch = tok[idx]
        if ch == "n":
            return True, False
        if ch in _COMMIT_SHORT_INLINE_VALUE:
            # 若後面還有字元（如 -Fnotes、-m"note"、-uno），其餘為 inline 值，不當旗標也不吃下一個 token
            if idx + 1 < len(tok):
                return False, False
            return False, (ch in _COMMIT_SHORT_REQUIRED_NEXT)
        if not ch.isalpha():
            return False, False
    return False, False


def _is_commit_value_long_flag(tok: str) -> bool:
    """檢查 tok 是否為 git commit 必填值長選項或其唯一無歧義縮寫（不含 = 內聯值）。"""
    if not tok.startswith("--") or "=" in tok:
        return False
    return any(len(tok) >= len(min_p) and full.startswith(tok) for full, min_p in _COMMIT_VALUE_LONG_PREFIXES)


def _iter_commit_flags(rest: list[str]):
    """走訪 commit 子指令的旗標 token，僅跳過 -- 之後的路徑與必填值旗標（含唯一長縮寫）之參數值，絕不吃掉選填旗標後的獨立旗標。"""
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            break
        yield t
        if t in COMMIT_VALUE_FLAGS or _is_commit_value_long_flag(t):
            i += 2
            continue
        _, consumes_next = _scan_commit_short_flag(t)
        if consumes_next:
            i += 2
            continue
        i += 1


def bypass_reason(cmd: str, _depth: int = 0):
    """git 指令有繞過 hook 的寫法就回傳原因，沒有就 None。"""
    cmd = cmd or ""
    if _depth < 3:
        spans = _split_shell_segments_spans(cmd)
        idx = 0
        while idx < len(spans):
            seg, _, seg_start, _ = spans[idx]
            nested = _extract_nested_shell(cmd, seg, seg_start)
            if nested is not None:
                _, inner, _, close_pos = nested
                why = bypass_reason(inner, _depth + 1)
                if why:
                    return why
                if close_pos is not None:
                    while idx + 1 < len(spans) and spans[idx + 1][2] <= close_pos:
                        idx += 1
            else:
                for body, _ in _iter_control_block_bodies(seg, seg_start):
                    why = bypass_reason(body, _depth + 1)
                    if why:
                        return why
            idx += 1
    if GIT_CONFIG_ENV.search(cmd):
        return "用 GIT_CONFIG_KEY_n／GIT_CONFIG_PARAMETERS 換掉 core.hooksPath 會跳過 pre-commit 門禁"
    segments = list(_git_segments(cmd))
    commits = any(_subcommand(args)[0] in ("commit", "push", "merge", "am", "rebase", "cherry-pick") for _, args in segments)
    if commits:
        for m in SKIP_VAR.finditer(cmd):
            k, v = m.group(1).upper(), m.group(2)
            if (k == "HUSKY" and v == "0") or (k != "HUSKY" and v):
                return f"先設 {k}={v} 再 commit 會讓 git hook／pre-commit 跳過檢查"
    for env, args in segments:
        sub, rest, glob = _subcommand(args)
        if any(re.match(r"core\.hookspath=", g, re.IGNORECASE) for g in glob) or any("hookspath" in g.lower() for g in glob):
            return "用 -c core.hooksPath 換掉 hook 目錄會跳過 pre-commit 門禁"
        if sub == "config":
            low = [a.lower() for a in rest]
            if "core.hookspath" in low and not set(low) & {"--get", "--get-all", "--list", "-l", "--unset", "--unset-all", "--show-origin"}:
                i = low.index("core.hookspath")
                val = rest[i + 1].strip("\"'") if i + 1 < len(rest) else None
                if val is not None and val.rstrip("/\\") not in OWN_HOOK_DIRS:
                    return f"git config core.hooksPath {val} 會把 hook 目錄換掉、跳過 pre-commit 門禁"
            continue
        if sub not in ("commit", "push", "merge", "am", "rebase", "cherry-pick"):
            continue
        flag_iter = list(_iter_commit_flags(rest)) if sub == "commit" else [t for t in rest if t != "--"]
        if any(_is_no_verify(t) for t in flag_iter):
            return f"git {sub} --no-verify 會跳過 pre-commit／pre-push 門禁"
        if sub == "commit":
            for t in flag_iter:
                has_n, _ = _scan_commit_short_flag(t)
                if has_n:
                    return "git commit -n（--no-verify 的短寫）會跳過 pre-commit 門禁"
        for e in env:
            k, _, v = e.partition("=")
            if k == "HUSKY" and v == "0":
                return "HUSKY=0 會關掉 husky 的 git hook"
            if k in ("SKIP", "PRE_COMMIT_ALLOW_NO_CONFIG", "PREK_SKIP") and v:
                return f"{k}=… 會讓 pre-commit／prek 跳過檢查"
    return None


# ---------- 1b. 測試指令接 pipe 的假綠燈 ----------
# Bash（POSIX）：管線的結束碼是最後一段的，`pytest | tail` 測試失敗也回 0；開了 pipefail 或之後有看 PIPESTATUS 才算數。
# PowerShell：2026-12-05 在這台實測（pwsh 7.6、Windows PowerShell 5.1），`py -c "sys.exit(1)" | Select-Object -First 5`
# 與 `| Select-String` 的 $LASTEXITCODE 都保留 1；接原生指令 `| findstr 1`、`| tail.exe -n 5` 時 $LASTEXITCODE 變成 0。
# Claude Code 的 PowerShell 工具在指令後面補 `$_ec = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } elseif ($?) { 0 } else { 1 }`
# 當回報的結束碼（claude.exe 內 buildExecCommand 原文），所以 PowerShell 只擋「接原生過濾指令」，cmdlet 收尾放行。
PIPE_FILTERS_POSIX = {"tail", "head", "grep", "egrep", "fgrep", "rg", "findstr", "tee", "less", "more", "cat", "sort",
                      "uniq", "cut", "awk", "gawk", "sed", "wc", "column", "tr"}
# PowerShell 裡 tee／sort／cat／select／sls 是 cmdlet 別名（不改 $LASTEXITCODE），只列真的會跑原生執行檔的名字
PIPE_FILTERS_PS = {"findstr", "tail", "head", "grep", "egrep", "fgrep", "rg", "sed", "awk", "gawk", "wc", "cut", "uniq", "less"}
_PS_NATIVE_IF_EXE = {"tee", "sort", "cat", "more"}  # 帶路徑或寫成 tee.exe／.com／.cmd／.bat 時才是原生執行檔
_WIN_EXE_SUFFIXES = (".exe", ".com", ".cmd", ".bat")
TEST_EXES = {"pytest", "py.test", "vitest", "jest", "mocha", "ava", "phpunit", "rspec", "ctest", "tox", "nox", "nose2"}
_PY_TEST_MODULES = {"pytest", "unittest", "nose2", "tox", "nox"}
_PKG_TEST_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
_SUB_TEST_RUNNERS = {"cargo", "go", "deno", "dotnet", "mvn", "mvnw", "gradle", "gradlew", "make", "swift", "mix", "dart", "flutter"}
_RUN_PREFIXES = {"poetry", "pipenv", "pdm", "hatch", "rye"}  # <工具> run <指令>
_EXEC_PREFIXES = {"npx", "bunx", "pnpx", "uvx"}  # <工具> <指令>
_COMMON_VALUE_FLAGS = {
    "-C", "--prefix", "--cwd", "--dir", "--directory",
    "--file", "--makefile", "--manifest-path", "--project", "--project-dir",
    "--package-path", "--config", "--config-file", "--settings", "--settings-file",
    "--build-file", "--env-file", "--target-dir", "--workspace", "--filter",
    "--store-dir", "--cache-dir", "--cache-folder", "--userconfig", "--registry",
    "--loglevel", "--script-shell", "--projects", "--activate-profiles",
}
_TOOL_VALUE_FLAGS: dict[str, set[str]] = {
    "npm": {"-w"},
    "pnpm": {"-F"},
    "bun": {"-c", "-r", "-d"},
    "make": {"-f", "-I", "-o", "-W"},
    "cargo": {"-Z"},
    "mvn": {"-f", "-s", "-gs", "-P", "-pl", "-T"},
    "mvnw": {"-f", "-s", "-gs", "-P", "-pl", "-T"},
    "gradle": {"-p", "-b", "-c", "-I", "-g", "-x"},
    "gradlew": {"-p", "-b", "-c", "-I", "-g", "-x"},
    "dotnet": {"-c", "-f", "-r", "-o", "-v"},
    "deno": {"-c"},
    "swift": {"-c"},
    "dart": {"-d", "-t"},
    "flutter": {"-d", "-t"},
    "npx": {"-p", "--package", "-c", "--call"},
    "pnpx": {"-p", "--package", "-c", "--call"},
    "bunx": {"-p", "--package"},
    "uvx": {"--from", "--with", "--with-editable", "--with-requirements", "-w", "-p", "--python", "--index-url"},
}
PIPESTATUS_RE = _lazy_re(r"\$\{?(?:PIPESTATUS|pipestatus)\b")
_ABS_PATH_PREFIX_RE = _lazy_re(r"^(?:[A-Za-z]:[/\\]|[/\\])")


def _exe_name(tok: str) -> str:
    return re.split(r"[/\\]", tok)[-1].lower()


def _strip_exe_suffix(name: str) -> tuple[str, bool]:
    for suf in _WIN_EXE_SUFFIXES:
        if name.endswith(suf):
            return name[:-len(suf)], True
    return name, False


def _strip_wrappers(toks: list[str]) -> list[str]:
    t = list(toks)
    while t:
        cut = _strip_wrappers_index(t)
        if cut > 0:
            t = t[cut:]
            continue
        if re.fullmatch(r"(?i)cmd(?:\.exe)?", t[0]) and len(t) > 1 and t[1].lower() in ("/c", "/k"):
            t = t[2:]
            continue
        break
    return t


def _value_flags_for(exe: str) -> set[str]:
    extra = _TOOL_VALUE_FLAGS.get(exe)
    return _COMMON_VALUE_FLAGS | extra if extra else _COMMON_VALUE_FLAGS


def _first_positional_index(toks: list[str], value_flags: set[str], start: int = 1) -> int:
    i = start
    while i < len(toks) and toks[i].startswith("-"):
        if toks[i] == "--":
            return i + 1
        i += 2 if toks[i] in value_flags else 1
    return i


def _positional_args(toks: list[str], value_flags: set[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(toks):
        a = toks[i]
        if a == "--":
            break
        if a.startswith("-"):
            i += 2 if a in value_flags else 1
            continue
        out.append(a)
        i += 1
    return out


def _is_test_command(toks: list[str], _depth: int = 0) -> bool:
    """這段指令是不是在跑測試：pytest、python -m pytest／unittest、uv run …、npm／pnpm／yarn／bun test、
    cargo／go test、vitest、jest，以及 Python／.py 腳本的 --selftest。"""
    t = _strip_wrappers(toks)
    if not t or _depth > 3:
        return False
    raw_exe = _exe_name(t[0])
    if raw_exe.endswith((".py", ".pyw")):
        return "--selftest" in t[1:]
    exe, _ = _strip_exe_suffix(raw_exe.removesuffix(".ps1"))
    if exe in TEST_EXES:
        return True
    if exe == "uv":
        i = 1
        while i < len(t) and t[i].startswith("-"):
            i += 2 if t[i] in _UV_RUN_VALUE_FLAGS else 1
        if i >= len(t) or t[i] != "run":
            return False
        i += 1
        uv_module = False
        while i < len(t) and t[i].startswith("-"):
            if t[i] == "--":
                i += 1
                break
            if t[i] in ("-m", "--module"):
                uv_module = True
                i += 1
                continue
            i += 2 if t[i] in _UV_RUN_VALUE_FLAGS else 1
        if i >= len(t):
            return False
        if uv_module:
            return t[i] in _PY_TEST_MODULES or "--selftest" in t[i + 1:]
        return _is_test_command(t[i:], _depth + 1)
    if exe in _RUN_PREFIXES:
        i = _first_positional_index(t, _value_flags_for(exe))
        return i + 1 < len(t) and t[i] == "run" and _is_test_command(t[i + 1:], _depth + 1)
    if exe in _EXEC_PREFIXES:
        i = _first_positional_index(t, _value_flags_for(exe))
        return i < len(t) and _is_test_command(t[i:], _depth + 1)
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?|py", exe):
        i = 1
        while i < len(t):
            a = t[i]
            if a == "-c" or (a.startswith("-c") and len(a) > 2):
                return False
            if a == "-m" and i + 1 < len(t):
                return t[i + 1] in _PY_TEST_MODULES or "--selftest" in t[i + 2:]
            if a.startswith("-m") and len(a) > 2:
                return a[2:] in _PY_TEST_MODULES or "--selftest" in t[i + 1:]
            if a == "--":
                return i + 1 < len(t) and "--selftest" in t[i + 2:]
            if a.startswith("-"):
                i += 2 if a in _PY_VALUE_FLAGS else 1
                continue
            return "--selftest" in t[i + 1:]
        return False
    vflags = _value_flags_for(exe)
    if exe in _PKG_TEST_RUNNERS:
        first_i = _first_positional_index(t, vflags)
        if first_i < len(t) and exe in ("pnpm", "yarn") and t[first_i] in ("exec", "dlx"):
            sub = t[first_i + 1:]
            if sub[:1] == ["--"]:
                sub = sub[1:]
            return _is_test_command(sub, _depth + 1)
        args = _positional_args(t[1:], vflags)
        if args[:1] in (["test"], ["t"]):
            return True
        return len(args) >= 2 and args[0] in ("run", "run-script") and (args[1] == "test" or args[1].startswith("test:"))
    if exe in _SUB_TEST_RUNNERS:
        return _positional_args(t[1:], vflags)[:1] == ["test"]
    return False


def _match_masking_filter_token(cmd_tok: str, shell: str) -> bool:
    raw = _exe_name(cmd_tok)
    exe, has_native_ext = _strip_exe_suffix(raw)
    if shell == "powershell":
        has_path = ("/" in cmd_tok) or ("\\" in cmd_tok)
        return exe in PIPE_FILTERS_PS or ((has_native_ext or has_path) and exe in _PS_NATIVE_IF_EXE)
    return exe in PIPE_FILTERS_POSIX


def _is_masking_filter(toks: list[str], shell: str) -> bool:
    t = _strip_wrappers(toks)
    if not t:
        return False
    cmd_tok = t[0]
    if shell == "powershell" and cmd_tok.startswith("&") and len(cmd_tok) > 1:
        cmd_tok = cmd_tok[1:]
    if _match_masking_filter_token(cmd_tok, shell):
        return True
    # PowerShell 未加引號且含空白的原生路徑（如 C:\Program Files\Git\usr\bin\tee log.txt）
    if shell == "powershell" and ("\\" in cmd_tok or "/" in cmd_tok) and "." not in _exe_name(cmd_tok):
        joined = cmd_tok
        for nxt in t[1:]:
            if _ABS_PATH_PREFIX_RE.match(nxt) or ("\\" not in nxt and "/" not in nxt):
                break
            joined = f"{joined} {nxt}"
            if _match_masking_filter_token(joined, shell):
                return True
            if "." in _exe_name(nxt):
                break
    return False


def _pipefail_toggle(toks: list[str]) -> bool | None:
    """`set -o pipefail`、`set -euo pipefail`、`set -Eeuxo pipefail` 回 True；`set +o pipefail` 回 False；不相干回 None。"""
    t = _strip_wrappers(toks)
    if not t or t[0] != "set":
        return None
    state = None
    for a, b in pairwise(t[1:]):
        if b == "pipefail" and re.fullmatch(r"[-+][A-Za-z]*o", a):
            state = a.startswith("-")
    return state


def _subshell_parens(seg: str) -> tuple[int, int]:
    """掃描單一段落引號外的 ( 與 )：回傳 (詞首連續左括號數, 詞首之後的淨括號變化 opens - closes)。"""
    i, n = 0, len(seg)
    leading = 0
    while i < n and (seg[i].isspace() or seg[i] == "("):
        if seg[i] == "(":
            leading += 1
        i += 1
    delta = 0
    quote: str | None = None
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and seg[i + 1] in ('"', "\\", "$", "`"):
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            delta += 1
        elif ch == ")":
            delta -= 1
        i += 1
    return leading, delta


def _expandable_shell_text(seg: str) -> str:
    """只保留 Bash 中會進行 $ 變數展開的文字：剝除單引號區段 '...' 與被反斜線跳脫的字元（如 \\$）。"""
    out: list[str] = []
    i, n = 0, len(seg)
    quote: str | None = None
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
                out.append(" ")  # 避免 $'...' 與後方字元黏合成假變數名
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and seg[i + 1] in ("$", "`", '"', "\\", "\n"):
                out.append(" ")
                i += 2
                continue
            if ch == '"':
                quote = None
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "'":
            quote = "'"
            i += 1
            continue
        if ch == '"':
            quote = '"'
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(" ")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_PIPESTATUS_REF_RE = _lazy_re(
    r"\$\{(PIPESTATUS|pipestatus)(?:\[([^\]]+)\])?\}"
    r"|\$(PIPESTATUS|pipestatus)(?:\[([^\]]+)\])?(?![\w])"
)
_ARITH_EXPR_RE = _lazy_re(r"^\s*\(\((.+)\)\)\s*$")
_ARITH_PIPESTATUS_RE = _lazy_re(r"^(PIPESTATUS|pipestatus)\[([^\]]+)\]$")
_VAR_ASSIGN_RE = _lazy_re(
    r"^\s*(?:(?:local|declare|typeset|export|readonly)(?:\s+-[A-Za-z]+)*\s+)?([A-Za-z_][A-Za-z0-9_]*)="
)
_EXIT_CONSUME_CMDS = {"exit", "return"}
_TEST_CONSUME_CMDS = {"test", "[", "[["}
_ZERO_EQ_OPS = {"-eq", "=", "=="}


def _index_matches(idx: str | None, test_at: int, *, one_based: bool) -> bool:
    if idx is None:
        return True if one_based else (test_at == 0)
    s = idx.strip()
    if s in ("@", "*"):
        return True
    if s.isdigit():
        return int(s) == (test_at + 1 if one_based else test_at)
    return False


def _pipestatus_matches_index(exp: str, test_at: int, *, allow_wildcard: bool = True) -> bool:
    """檢查可展開文字中的 PIPESTATUS（Bash 0-based）／pipestatus（zsh 1-based）是否指向測試段索引 test_at。
    只接受明確變數展開（$...），非算術裸字面一律回 False。"""
    for m in _PIPESTATUS_REF_RE.finditer(exp):
        name = m.group(1) or m.group(3)
        idx = m.group(2) if m.group(1) else m.group(4)
        if not allow_wildcard and idx is not None and idx.strip() in ("@", "*"):
            continue
        if _index_matches(idx, test_at, one_based=(name == "pipestatus")):
            return True
    return False


def _is_pipestatus_scalar_token(tok_exp: str, test_at: int) -> bool:
    """單一 token 必須恰好展開對應測試端索引的 PIPESTATUS／pipestatus 單一純量值（不可為 [@] 或雜訊字面）。"""
    s = tok_exp.strip().strip('"')
    m = _PIPESTATUS_REF_RE.fullmatch(s)
    if not m:
        return False
    name = m.group(1) or m.group(3)
    idx = m.group(2) if m.group(1) else m.group(4)
    if idx is not None and idx.strip() in ("@", "*"):
        return False
    return _index_matches(idx, test_at, one_based=(name == "pipestatus"))


def _is_var_scalar_token(tok_exp: str, var: str, test_at: int, *, captured_array: bool, one_based: bool) -> bool:
    """單一 token 必須恰好展開已擷取的純量變數 $var，或陣列變數對應測試端索引的 ${var[test_at]}。"""
    s = tok_exp.strip().strip('"')
    v = re.escape(var)
    m = re.fullmatch(rf"\$\{{{v}(?:\[([^\]]+)\])?\}}|\${v}(?:\[([^\]]+)\])?", s)
    if not m:
        return False
    idx = m.group(1) if s.startswith("${") else m.group(2)
    if captured_array:
        if idx is not None and idx.strip() in ("@", "*"):
            return False
        return _index_matches(idx, test_at, one_based=one_based)
    return idx is None


def _is_arith_target_zero_check(exp: str, target_is_valid) -> bool:
    """只認單一算術式 `(( target == 0 ))`、`(( 0 == target ))` 或 `(( ! target ))`；拒絕 >= 0、= 0、|| 1 等放水運算。"""
    m = _ARITH_EXPR_RE.match(exp)
    if not m:
        return False
    body = m.group(1).strip()
    if body.startswith("!"):
        return target_is_valid(body[1:].strip())
    parts = body.split("==")
    if len(parts) != 2:
        return False
    lhs, rhs = parts[0].strip(), parts[1].strip()
    if lhs == "0":
        return target_is_valid(rhs)
    if rhs == "0":
        return target_is_valid(lhs)
    return False


def _bash_exp_words(exp: str) -> list[str]:
    """在空白切分已展開文字，保留完整 `${...}` 變數展開語法，去除群組 `{`/`}` 與尾端外層閉合 `)`。"""
    words: list[str] = []
    for raw in exp.split():
        w = raw
        while w.startswith("{") and not w.startswith("${"):
            w = w[1:]
        while w.endswith("}") and "${" not in w:
            w = w[:-1]
        while w.endswith(")") and "(" not in w:
            w = w[:-1]
        if w:
            words.append(w)
    return _strip_wrappers(words)


def _is_strict_zero_check(seg: str, exp: str, test_at: int, *, var: str | None = None,
                          captured_array: bool = False, one_based: bool = False) -> bool:
    """嚴格白名單判定：只接受測試端狀態嚴格等於 0 的 `[ x -eq 0 ]`／`test x -eq 0`／`[[ x == 0 ]]`／`(( x == 0 ))`／`(( ! x ))`。"""
    def _arith_target(term: str) -> bool:
        t = term.strip()
        if t.startswith("$"):
            return (
                _is_var_scalar_token(t, var, test_at, captured_array=captured_array, one_based=one_based)
                if var is not None else _is_pipestatus_scalar_token(t, test_at)
            )
        if var is not None:
            if captured_array:
                am = re.fullmatch(rf"{re.escape(var)}\[([^\]]+)\]", t)
                if not am:
                    return False
                idx = am.group(1).strip()
                return idx not in ("@", "*") and _index_matches(idx, test_at, one_based=one_based)
            return t == var
        am = _ARITH_PIPESTATUS_RE.fullmatch(t)
        if not am:
            return False
        idx = am.group(2).strip()
        return idx not in ("@", "*") and _index_matches(idx, test_at, one_based=(am.group(1) == "pipestatus"))

    if _is_arith_target_zero_check(exp, _arith_target):
        return True

    toks = _bash_exp_words(exp)
    if not toks:
        return False
    if (
        (toks[0] == "[" and len(toks) == 5 and toks[-1] == "]")
        or (toks[0] == "[[" and len(toks) == 5 and toks[-1] == "]]")
        or (toks[0] == "test" and len(toks) == 4)
    ):
        args = toks[1:4]
    else:
        return False
    lhs, op, rhs = args
    if op not in _ZERO_EQ_OPS:
        return False
    target_tok = rhs if lhs == "0" else (lhs if rhs == "0" else None)
    if target_tok is None:
        return False
    return (
        _is_var_scalar_token(target_tok, var, test_at, captured_array=captured_array, one_based=one_based)
        if var is not None else _is_pipestatus_scalar_token(target_tok, test_at)
    )


def _seg_mutates_var(raw_seg: str, exp: str, var: str) -> bool:
    """偵測任一種覆寫或清除純量／陣列元素變數的語法（var=、var[i]=、var+=、unset var、(( var=... ))、let、read）。"""
    v = re.escape(var)
    if re.match(
        rf"^\s*(?:(?:local|declare|typeset|export|readonly)(?:\s+-[A-Za-z]+)*\s+)?{v}(?:\[[^\]]*\])?\+?=",
        exp,
    ):
        return True
    if re.search(rf"(?:^|\s)(?:unset|read)\b.*\b{v}\b", raw_seg):
        return True
    if re.search(rf"\(\([^)]*(?:\b{v}(?:\[[^\]]*\])?\s*(?:[+\-*/%&|^]?=(?!=)|\+\+|--)|(?:\+\+|--)\s*{v}\b)", exp):
        return True
    return bool(re.match(rf"^\s*let\b.*\b{v}(?:\[[^\]]*\])?\s*(?:[+\-*/%&|^]?=(?!=)|\+\+|--)", exp))


def _seg_head_and_args(exp: str) -> list[str]:
    return _bash_exp_words(exp)


def _is_nonzero_literal_exit(toks: list[str]) -> bool:
    return (
        len(toks) == 2
        and toks[0] in _EXIT_CONSUME_CMDS
        and toks[1].isdigit()
        and 1 <= int(toks[1]) <= 255
    )


def _test_preserves_failure(test_op: str, rest_segs: list[tuple[str, str, int, int]]) -> bool:
    """嚴格封閉式白名單檢查條件判定段（test／[／[[／((）是否確實保留非零失敗碼：
    - 位於末段：True。
    - 接 `&&` 且其後全程為 `&&` 串接至末段（失敗時短路回非 0）：True。
    - 接 `||`：只認 (1) 單一 `|| exit <1..255>`／`|| return <1..255>`／`|| false`；
      (2) 封閉群組 `|| { ...; exit <1..255>; }`（群組後無其他指令、無條件退出）；
      (3) 封閉群組 `|| { rc=$?; ...; exit "$rc"; }`（群組首段立刻純賦值保存 `$?` 且未覆寫，末段無條件以 `$rc` 退出）。
    - 其餘（如 `|| echo failed`、`|| { echo failed; exit $?; }`、`; echo done; exit`）一律 False。"""
    if not rest_segs:
        return True
    if test_op == "&&":
        return all(op == "&&" for _, op, _, _ in rest_segs[:-1])
    if test_op != "||":
        return False

    first_raw = rest_segs[0][0]
    first_exp = _expandable_shell_text(first_raw)
    first_toks = _seg_head_and_args(first_exp)
    if len(rest_segs) == 1:
        if first_raw.lstrip().startswith("("):
            return False
        return _is_nonzero_literal_exit(first_toks) or first_toks == ["false"]

    # 多段必須全部封閉在單一 `{ ... }` 群組內，不可在 `}` 後再接其他指令
    if not first_raw.lstrip().startswith("{") or not rest_segs[-1][0].rstrip().endswith("}"):
        return False
    depth = 0
    for idx_g, (g_seg, _, _, _) in enumerate(rest_segs):
        for tv, tq, _ in _shell_tokens_meta(g_seg):
            if not tq and tv == "{":
                depth += 1
            elif not tq and tv == "}":
                depth -= 1
                if depth == 0 and idx_g < len(rest_segs) - 1:
                    return False
    if depth != 0:
        return False

    # 切段遇到 `; }` 會多出尾端純 `}` 空段；往回找最後一個有實際指令的有效段
    eff_idx = len(rest_segs) - 1
    while eff_idx >= 0 and not _seg_head_and_args(_expandable_shell_text(rest_segs[eff_idx][0])):
        eff_idx -= 1
    if eff_idx < 0:
        return False
    last_raw = rest_segs[eff_idx][0]
    if last_raw.lstrip().startswith("("):
        return False
    if eff_idx > 0 and rest_segs[eff_idx - 1][1] not in (";", "\n"):
        return False
    last_exp = _expandable_shell_text(last_raw)
    last_toks = _seg_head_and_args(last_exp)
    if _is_nonzero_literal_exit(last_toks) or last_toks == ["false"]:
        return True

    # 封閉群組首段立刻純賦值保存 $?：|| { rc=$?; echo failed; exit "$rc"; }
    first_inner = first_exp.lstrip()[1:]
    m_rc = _VAR_ASSIGN_RE.match(first_inner)
    if m_rc:
        rc_rhs_words = first_inner[m_rc.end():].split()
        if len(rc_rhs_words) == 1 and rc_rhs_words[0] in ("$?", "${?}"):
            rc_var = m_rc.group(1)
            for mid_seg, _, _, _ in rest_segs[1:eff_idx]:
                if _seg_mutates_var(mid_seg, _expandable_shell_text(mid_seg), rc_var):
                    return False
            if (
                len(last_toks) == 2
                and last_toks[0] in _EXIT_CONSUME_CMDS
                and _is_var_scalar_token(last_toks[1], rc_var, 0, captured_array=False, one_based=False)
            ):
                return True
    return False


def _checks_pipestatus_next(segs: list[tuple[str, str, int, int]], pipe_start: int, pipe_end: int, test_at: int) -> bool:
    """嚴格窄白名單：只認緊鄰管線後的單一下一段真正展開對應測試端索引的 PIPESTATUS／pipestatus，
    且透過以下三種可證明保留失敗碼的方式之一消費：
    1. 直接 `exit`/`return` 帶該測試端純量索引（如 `exit "${PIPESTATUS[0]}"`）；
    2. 嚴格等於 0 判定（`[ "${PIPESTATUS[0]}" -eq 0 ]`、`(( PIPESTATUS[0] == 0 ))`）配封閉後續；
    3. 純賦值存進未覆寫變數（純量或陣列）後，無條件以對應變數做 `exit`/`return` 或嚴格等於 0 判定。"""
    if pipe_end + 1 >= len(segs) or segs[pipe_end][1] not in (";", "\n", "&&"):
        return False
    lead_open, _ = _subshell_parens(segs[pipe_start][0])
    if lead_open > 0:
        bal = lead_open
        for k in range(pipe_start, pipe_end + 1):
            kl, kd = _subshell_parens(segs[k][0])
            bal += (0 if k == pipe_start else kl) + kd
        if bal <= 0:
            return False

    nxt_seg, nxt_op, _, _ = segs[pipe_end + 1]
    exp = _expandable_shell_text(nxt_seg)

    # 白名單 1：直接 exit / return 帶對應測試端純量索引（不可包在子 shell 內）
    nxt_toks = _seg_head_and_args(exp)
    if (
        not nxt_seg.lstrip().startswith("(")
        and len(nxt_toks) == 2
        and nxt_toks[0] in _EXIT_CONSUME_CMDS
        and _is_pipestatus_scalar_token(nxt_toks[1], test_at)
    ):
        return True

    # 白名單 2：緊鄰段本身就是嚴格等於 0 判定
    if _is_strict_zero_check(nxt_seg, exp, test_at):
        return _test_preserves_failure(nxt_op, segs[pipe_end + 2:])

    # 白名單 3：純賦值存進變數（純量 rc=${PIPESTATUS[0]} 或陣列 status=("${PIPESTATUS[@]}")，不可後黏其他指令）
    m_var = _VAR_ASSIGN_RE.match(exp)
    if not m_var:
        return False
    var = m_var.group(1)
    rhs = exp[m_var.end():].strip()
    captured_array = rhs.startswith("(")
    if captured_array:
        if not rhs.endswith(")") or not _pipestatus_matches_index(rhs, test_at):
            return False
    else:
        rhs_words = rhs.split()
        if len(rhs_words) != 1 or not _is_pipestatus_scalar_token(rhs_words[0], test_at):
            return False
    captured_one_based = ("pipestatus" in rhs and "PIPESTATUS" not in rhs)
    tail_segs = segs[pipe_end + 2:]
    prev_op = nxt_op
    for idx_off, (t_seg, t_op, _, _) in enumerate(tail_segs):
        t_exp = _expandable_shell_text(t_seg)
        if _seg_mutates_var(t_seg, t_exp, var):
            return False
        t_strip = t_seg.lstrip()
        unconditional = (prev_op in (";", "\n")) and not (t_strip.startswith("(") and not t_strip.startswith("(("))
        if unconditional:
            t_toks = _seg_head_and_args(t_exp)
            if (
                len(t_toks) == 2
                and t_toks[0] in _EXIT_CONSUME_CMDS
                and _is_var_scalar_token(t_toks[1], var, test_at, captured_array=captured_array, one_based=captured_one_based)
            ):
                return True
            if (
                _is_strict_zero_check(t_seg, t_exp, test_at, var=var, captured_array=captured_array, one_based=captured_one_based)
                and _test_preserves_failure(t_op, tail_segs[idx_off + 1:])
            ):
                return True
        prev_op = t_op
    return False


def _nested_runs_test(inner: str, _depth: int = 0) -> bool:
    """檢查巢狀外殼內層是否包含直接執行的測試指令（供外層如 `pwsh -Command { pytest } | findstr` 判斷）。"""
    if _depth > 2:
        return False
    for seg in _split_shell_segments(inner):
        toks = [v for v, q, _ in _strip_control_prefix_meta(_shell_tokens_meta(seg)) if q or v not in ("{", "}")]
        if _is_test_command(toks):
            return True
        for body, _ in _iter_control_block_bodies(seg, 0):
            if _nested_runs_test(body, _depth + 1):
                return True
    return False


def pipe_mask_reason(cmd: str, shell: str = "bash", _depth: int = 0, _init_pipefail: bool = False):
    """測試指令接 pipe 給 tail／grep／findstr…，沒開 pipefail 也沒看 PIPESTATUS，測試失敗會被回報成成功：回傳原因，否則 None。
    shell="powershell" 只擋接原生過濾指令（見上方實測）；bash -c／pwsh -Command（含 { ... } script block）皆逐段由真實主指令遞迴檢查。"""
    cmd = cmd or ""
    segs = _split_shell_segments_spans(cmd)
    pf_stack = [_init_pipefail]
    i = 0
    while i < len(segs):
        pipe_start = i
        # 將單段或以 |／|& 串接的邏輯管線組成單元；PowerShell { ... } script block 跨越的碎片段落併入單一邏輯單元
        units: list[tuple[list[str], bool, int, int, bool]] = []  # (toks, is_test, start_idx, end_idx, is_brace_block)
        cur = i
        while cur < len(segs):
            seg_txt, _, seg_start, _ = segs[cur]
            end_idx = cur
            toks = [v for v, q, _ in _strip_control_prefix_meta(_shell_tokens_meta(seg_txt)) if q or v not in ("{", "}")]
            is_test = False
            is_brace_block = False
            nested = _extract_nested_shell(cmd, seg_txt, seg_start) if _depth < 3 else None
            if nested is not None and nested[0] in ("bash", "powershell"):
                kind, inner, nested_pf, close_pos = nested
                why = pipe_mask_reason(inner, kind, _depth + 1, _init_pipefail=nested_pf if kind == "bash" else False)
                if why:
                    return why
                if close_pos is not None:
                    is_brace_block = True
                    while end_idx + 1 < len(segs) and segs[end_idx + 1][2] <= close_pos:
                        end_idx += 1
                is_test = _nested_runs_test(inner)
            else:
                is_test = _is_test_command(toks)
                if _depth < 3:
                    for body, _ in _iter_control_block_bodies(seg_txt, seg_start):
                        why = pipe_mask_reason(body, shell, _depth + 1, _init_pipefail=pf_stack[-1])
                        if why:
                            return why
                        if not is_test and _nested_runs_test(body, _depth + 1):
                            is_test = True
            units.append((toks, is_test, cur, end_idx, is_brace_block))
            if end_idx < len(segs) - 1 and segs[end_idx][1] in ("|", "|&"):
                cur = end_idx + 1
            else:
                break
        pipe_end = units[-1][3]
        lead_open, _ = _subshell_parens(segs[pipe_start][0])
        for _ in range(lead_open):
            pf_stack.append(pf_stack[-1])
        if len(units) == 1:
            if not units[0][4]:
                toggle = _pipefail_toggle(units[0][0])
                if toggle is not None:
                    pf_stack[-1] = toggle
        else:
            test_at = next((k for k, (_, is_t, _, _, _) in enumerate(units[:-1]) if is_t), None)
            if test_at is not None and any(_is_masking_filter(toks, shell) for toks, _, _, _, _ in units[test_at + 1:]):
                if shell == "powershell":
                    return ("測試指令接 pipe 給原生過濾指令（findstr、tail、grep…）時，PowerShell 的 $LASTEXITCODE 會變成過濾指令的 0，"
                            "測試失敗也回報成功")
                if not pf_stack[-1] and not _checks_pipestatus_next(segs, pipe_start, pipe_end, test_at):
                    return "測試指令接 pipe 給 tail／head／grep／tee 這類指令時，管線結束碼是最後一段的，測試失敗也會回報成功"
        for _, _, u_start, u_end, is_blk in units:
            if is_blk:
                continue  # script block 內部的括號屬 PowerShell 作用域，不影響外層 bash pf_stack
            for k in range(u_start, u_end + 1):
                k_lead, k_delta = _subshell_parens(segs[k][0])
                net = (0 if k == pipe_start else k_lead) + k_delta
                if net > 0:
                    for _ in range(net):
                        pf_stack.append(pf_stack[-1])
                elif net < 0:
                    for _ in range(-net):
                        if len(pf_stack) > 1:
                            pf_stack.pop()
        if segs[pipe_end][1] == "$(":
            pf_stack.append(pf_stack[-1])
        i = pipe_end + 1
    return None


# ---------- 2. 機密檔 ----------

SAMPLE = _lazy_re(r"(?i)(?:^|[._-])(?:example|sample|template|dist|tmpl|defaults?|schema)(?:[._-]|$)")
SECRET_NAME = _lazy_re(
    r"(?i)^(?:[\w.-]*\.env(?:\.[\w-]+)*|[\w.-]+\.pem|[\w.-]+\.key|[\w.-]*\.secret(?:\.[\w-]+)*|[\w.-]*secrets?\.(?:json|ya?ml|toml)"
    r"|cookies?[\w.-]*\.txt|id_(?:rsa|ed25519|ecdsa|dsa)|[\w.-]+\.p12|[\w.-]+\.pfx|\.netrc|\.pgpass|credentials(?:\.json)?"
    r"|\.credentials\.json|auth\.json|(?:oauth[-_]?)?tokens?\.json|\.npmrc|\.pypirc|service[-_]account[\w.-]*\.json)$")
# TAX-06 / F-04 / PC-HIST-025：非程式碼檔之明文敏感檔名（桌面密碼檔、帳密清單、API 金鑰檔等）
SENSITIVE_TEXT_NAME = _lazy_re(
    r"(?i)(?:^|[._\s-])(?:passwords?|passwd|secrets?|credentials?|api[_-]?keys?|private[_-]?keys?|access[_-]?keys?)(?:[._\s-]|$)"
    r"|(?:密碼|帳密|帳號清單|金鑰|密鑰|私鑰|憑證)|[_-]api$"
)
# 使用者狀態目錄下可選的額外敏感檔名清單（~/.omnikit/secret-filenames-extra.txt）：一行一個檔名，完全比對、不分大小寫
EXTRA_SECRET_NAMES_FILE = "secret-filenames-extra.txt"
# 在 shell token 掃描（require_path_shape=True）下，僅接受明確的非程式碼文件／設定副檔名白名單，
# 防止 `secrets.token_hex`、`password.length`、`api_key.strip()`、`credential.helper` 等帶點程式識別字遭誤判為檔名。
SENSITIVE_DOC_EXT = _lazy_re(
    r"(?i)\.(?:txt|csv|tsv|xlsx?|docx?|pdf|json|ya?ml|toml|ini|cfg|conf|log|rtf|kdbx|key|bak|env|pem|p12|pfx|xml|plist|properties)$"
)
# Stop 輸出明文金鑰偵測（只回報類別，絕不回印金鑰明文）
_STOP_SECRET_OUTPUT_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS Access Key (AKIA...)", _lazy_re(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("OpenAI/Anthropic API Key (sk-...)", _lazy_re(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9]{20,})")),
    ("GitHub Token (ghp_/github_pat_...)", _lazy_re(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("Google API Key (AIza...)", _lazy_re(r"AIza[A-Za-z0-9_-]{30,}")),
    ("Google OAuth Token (ya29....)", _lazy_re(r"ya29\.[A-Za-z0-9._-]{20,}")),
    ("Private Key Block", _lazy_re(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")),
)
_STOP_SECRET_PLACEHOLDER_RE = _lazy_re(r"(?i)(?:redacted|placeholder|example|dummy|sample|your[_-]|xxx+|00000000|<[^>]+>)")
# 依位置判斷的機密：T3 的帳號快取（OmniKit 自己的 account_pool 要讀它取 usageLimits，見 OWN_READERS）
SECRET_DIR = _lazy_re(r"(?i)(?:^|[/\\])\.t3[/\\]caches[/\\][^/\\]+\.json$")
# 這些 OmniKit 程式自己會讀 ~/.t3/caches，僅以本倉 account_pool.py 的正規實體路徑為唯一信任依據（不接受倉外同名或同尾路徑）
_OWN_ACCOUNT_POOL_PATH_CACHE: list[str] = []
# Python 3.13 起 Path.is_absolute()／Path.resolve() 就是 os.path.isabs()／os.path.realpath()（路徑接法同 os.path.join），
# 改用 os.path 算出同一個字串，Bash 每段指令都會走的 account_pool 比對就不必為此載入 pathlib（WP-C）；3.11／3.12 照舊用 Path。
_PATH_IS_OS_PATH = sys.version_info >= (3, 13)


def _own_account_pool_path() -> str:
    """OmniKit 自己的 account_pool.py 實體路徑字串（第一次用到才 resolve 並快取，WP-C）。"""
    if not _OWN_ACCOUNT_POOL_PATH_CACHE:
        if _PATH_IS_OS_PATH:
            here = os.path.dirname(os.path.realpath(__file__))
            own = os.path.realpath(os.path.join(here, "account_pool.py"))
        else:
            own = str((Path(__file__).resolve().parent / "account_pool.py").resolve())
        _OWN_ACCOUNT_POOL_PATH_CACHE.append(own)
    return _OWN_ACCOUNT_POOL_PATH_CACHE[0]
_UV_RUN_VALUE_FLAGS = {"-w", "--with", "--with-editable", "--with-requirements", "--with-path",
                       "--group", "--no-group", "--only-group", "--extra", "--no-extra",
                       "--no-editable-package", "--package", "--python", "-p", "--python-platform",
                       "--directory", "--working-dir", "--project", "--env-file", "--from",
                       "--index", "--default-index", "-i", "--index-url", "--extra-index-url",
                       "-f", "--find-links", "--cache-dir", "--config-file",
                       "--python-preference", "--link-mode", "--color", "--allow-insecure-host",
                       "--resolution", "--prerelease", "--fork-strategy",
                       "--exclude-newer", "--exclude-newer-package", "--no-sources-package",
                       "--refresh-package", "--reinstall-package",
                       "-C", "--config-setting", "--config-settings-package",
                       "--no-build-isolation-package", "--no-build-package", "--no-binary-package"}
_PY_VALUE_FLAGS = {"-X", "-W", "--check-hash-based-pycs"}


def _is_trusted_account_pool(target: str, cwd: str | None = None) -> bool:
    raw = str(target or "").strip().strip("\"'")
    if not raw:
        return False
    try:
        if _PATH_IS_OS_PATH:
            joined = raw if os.path.isabs(raw) else os.path.join(cwd if cwd else os.getcwd(), raw)
            resolved = os.path.realpath(joined)
        else:
            p = Path(raw)
            if not p.is_absolute():
                base = Path(cwd) if cwd else Path.cwd()
                p = base / p
            resolved = str(p.resolve())
        return os.path.normcase(resolved) == os.path.normcase(_own_account_pool_path())
    except OSError:
        return False


def _resolve_eff_dir(base_cwd: str | None, dir_arg: str) -> str | None:
    raw = str(dir_arg or "").strip().strip("\"'")
    if not raw:
        return None
    try:
        p = Path(raw)
        if not p.is_absolute():
            base = Path(base_cwd) if base_cwd else Path.cwd()
            p = base / p
        return str(p)
    except OSError:
        return None


def _is_own_reader_command(toks: list[str], cwd: str | None = None) -> bool:
    """檢查這段指令實際執行的主程式是否為 OmniKit 本倉的 account_pool.py（防 # 註解、cat 參數、--directory 切換或倉外同名檔繞過）。"""
    t = list(toks)
    eff_cwd = cwd
    while t:
        if ENV_ASSIGN.fullmatch(t[0]) or t[0].lower() in WRAPPERS:
            t.pop(0)
        elif re.fullmatch(r"(?i)cmd(?:\.exe)?", t[0]) and len(t) > 1 and t[1].lower() in ("/c", "/k"):
            t = t[2:]
        else:
            break
    if not t:
        return False
    exe = re.split(r"[/\\]", t[0])[-1].lower().removesuffix(".exe")
    if exe == "uv":
        def _scan_uv_flags(start: int, *, allow_double_dash: bool) -> int | None:
            nonlocal eff_cwd
            idx = start
            while idx < len(t) and t[idx].startswith("-"):
                tok = t[idx]
                if allow_double_dash and tok == "--":
                    return idx + 1
                if tok == "--directory":
                    if idx + 1 >= len(t):
                        return None
                    eff_cwd = _resolve_eff_dir(eff_cwd, t[idx + 1])
                    if eff_cwd is None:
                        return None
                    idx += 2
                    continue
                if tok.startswith("--directory="):
                    eff_cwd = _resolve_eff_dir(eff_cwd, tok.split("=", 1)[1])
                    if eff_cwd is None:
                        return None
                    idx += 1
                    continue
                idx += 2 if tok in _UV_RUN_VALUE_FLAGS else 1
            return idx

        i = _scan_uv_flags(1, allow_double_dash=False)
        if i is None or i >= len(t) or t[i] != "run":
            return False
        i = _scan_uv_flags(i + 1, allow_double_dash=True)
        if i is None:
            return False
        t = t[i:]
        if not t:
            return False
        exe = re.split(r"[/\\]", t[0])[-1].lower().removesuffix(".exe")
    if exe in ("python", "python3", "py"):
        i = 1
        while i < len(t) and t[i].startswith("-"):
            if t[i] in ("-c", "-m") or t[i].startswith(("-c", "-m")):
                return False
            if t[i] == "--":
                i += 1
                break
            i += 2 if t[i] in _PY_VALUE_FLAGS else 1
        return i < len(t) and _is_trusted_account_pool(t[i], cwd=eff_cwd)
    return _is_trusted_account_pool(t[0], cwd=eff_cwd)
# glob 展開前的樣式（cat .env*、cat .en[v]）：拿來對這些常見機密檔名比對
GLOB_PROBES = (".env", ".env.local", ".env.production", "id_rsa", "server.pem", "server.key", ".npmrc", ".netrc")
_COPY_CMDS = frozenset({"cp", "copy", "copy-item", "cpi", "xcopy"})
_DIRECT_READERS = _COPY_CMDS | {"cat", "type", "get-content", "gc", "base64", "scp"}
READ_VERBS = _DIRECT_READERS | {"head", "tail", "less", "more", "bat", "batcat", "sed", "awk", "grep",
              "rg", "egrep", "fgrep", "findstr", "select-string", "sls", "nl", "od", "xxd", "hexdump", "strings",
              "openssl", "jq", "yq", "python", "python3", "py", "node", "iconv", "tac", "cut", "sort", "uniq", "diff",
              "curl", "wget", "source", "export", "dotenv", "tee"}
# 不靠指令名、直接在程式碼裡讀檔：[IO.File]::ReadAllText、open(…)、readFileSync、read_text
READ_API = _lazy_re(r"(?i)ReadAll(?:Text|Lines|Bytes)|OpenText|OpenRead|\bopen\(|readFileSync|read_text|read_bytes|Get-Content")
CODE_EXT = _lazy_re(r"(?i)\.(?:py|pyi|js|mjs|cjs|ts|tsx|jsx|vue|svelte|go|rs|java|cs|rb|php|md|mdx|html|css|scss|sh|ps1)$")
INNER_LITERAL = _lazy_re(r"[\"']([^\"']+)[\"']")


def _extra_secret_filenames(env=None) -> frozenset[str]:
    """從狀態目錄讀取額外要擋的檔名（一行一個、完全比對、不分大小寫；缺檔或讀錯時略過，不影響內建規則）。"""
    eff = os.environ if env is None else env
    raw = eff.get("OMNIKIT_STATE_DIR") or eff.get("OMNIKIT_STATE")
    if not raw and env is not None:
        raw = os.environ.get("OMNIKIT_STATE_DIR") or os.environ.get("OMNIKIT_STATE")
    try:
        base = str(raw) if raw else os.path.join(os.path.expanduser("~"), ".omnikit")
        fpath = os.path.join(base, EXTRA_SECRET_NAMES_FILE)
        with open(fpath, encoding="utf-8-sig") as fh:
            return frozenset(
                s.casefold()
                for line in fh
                if (s := line.strip()) and not s.startswith("#")
            )
    except (OSError, UnicodeError, ValueError):
        return frozenset()


def is_secret_path(
    path: str,
    *,
    require_path_shape: bool = False,
    allow_text_name: bool = True,
    env=None,
    _extra_names: frozenset[str] | None = None,
) -> bool:
    raw = str(path or "").strip().strip("\"'‘’‚‛“”„")
    if SECRET_DIR.search(raw):
        return True
    has_sep = "/" in raw or "\\" in raw
    name = re.split(r"[/\\]", raw)[-1]
    if not name:
        return False
    extra = _extra_secret_filenames(env) if _extra_names is None else _extra_names
    if extra and name.casefold() in extra:
        return True
    if CODE_EXT.search(name):
        return False
    if any(c in name for c in "*?["):
        literal = re.sub(r"\[[^\]]*\]|[*?]", "", name)
        import fnmatch
        return len(literal) >= 2 and any(fnmatch.fnmatchcase(p.lower(), name.lower()) for p in GLOB_PROBES)
    if SAMPLE.search(name):
        return False
    if SECRET_NAME.match(name):
        return True
    if not allow_text_name:
        return False
    has_doc_ext = bool(SENSITIVE_DOC_EXT.search(name))
    # TAX-06（防誤擋 grep password / rg secrets.token_hex / grep password.length）：在 shell token 掃描模式下，
    # SENSITIVE_TEXT_NAME 僅對具備路徑分隔符或明確非程式碼文件副檔名白名單的參數生效，不擋程式識別字與搜尋關鍵字。
    if require_path_shape and not (has_sep or has_doc_ext):
        return False
    stem = name.rsplit(".", 1)[0] if ("." in name and not name.startswith(".")) else name
    return bool(SENSITIVE_TEXT_NAME.search(stem))


def detect_secret_in_output(text: str) -> list[str]:
    """掃描助手回覆是否含未遮罩高置信度明文金鑰（委派 anti_rot.detect_leaked_secrets 維持單一真源）；只回傳命中類別名稱，絕不回印原文。"""
    s = str(text or "")
    if not s:
        return []
    try:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import anti_rot
        return list(anti_rot.detect_leaked_secrets(s))
    except Exception:  # noqa: BLE001
        hits: list[str] = []
        for label, pat in _STOP_SECRET_OUTPUT_RES:
            for m in pat.finditer(s):
                if _STOP_SECRET_PLACEHOLDER_RE.search(m.group(0)):
                    continue
                hits.append(label)
                break
        return hits


_SEARCH_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "findstr", "select-string", "sls"})
# Q18 只略過確定的搜尋字串和排除樣式。正向 glob、--exclude-from 的清單檔仍是讀取目標。
# 認錯一個「吃值的旗標」最多多檢查一個值，但把檔案誤認成樣式就是破口（R1 D2）。
# GNU grep 家族與 rg 會吃下一個參數（或同一個短旗標串剩下的字，如 -nf.env、-A3）當值的短旗標；e＝樣式、f＝從檔案讀樣式（等於讀那個檔）
_GREP_SHORT_VALUE = frozenset("efmABCdD")
_RG_SHORT_VALUE = frozenset("efgmABCjMtTErd")
# 只列「一定要吃一個值」的長旗標，而且 grep 與 rg 分開列（R2-D2）：把不吃值的旗標當成吃值，會把搜尋樣式吃掉、
# 讓後面的檔案被當成樣式放行（grep --color KEY .env）；反過來認不得的長旗標只會讓下一個參數也被檢查，是安全的那一邊。
# GNU grep（--help 實查）：--color／--colour 的值是選填、只能寫成 --color=WHEN，不吃下一個參數
_GREP_LONG_VALUE = frozenset({
    "--regexp", "--file", "--after-context", "--before-context", "--context", "--max-count", "--label", "--binary-files",
    "--devices", "--directories", "--exclude", "--exclude-from", "--exclude-dir", "--include", "--group-separator",
})
# ripgrep（15.1 --help 實查）：--color 在 rg 要值；--sort-files 是開關
_RG_LONG_VALUE = frozenset({
    "--regexp", "--file", "--after-context", "--before-context", "--context", "--max-count", "--color", "--colors",
    "--context-separator", "--dfa-size-limit", "--encoding", "--engine", "--field-context-separator",
    "--field-match-separator", "--generate", "--glob", "--iglob", "--hostname-bin", "--hyperlink-format", "--ignore-file",
    "--max-columns", "--max-depth", "--maxdepth", "--max-filesize", "--path-separator", "--pre", "--pre-glob",
    "--regex-size-limit", "--replace", "--sort", "--sortr", "--threads", "--type", "--type-add", "--type-clear",
    "--type-not",
})
# 常見不吃值的長旗標：認得它們，下一個參數才能放心當搜尋樣式（rg --hidden id_rsa src 不誤擋）
_GNU_LONG_SWITCH = frozenset({
    "--hidden", "--no-hidden", "--no-ignore", "--no-ignore-vcs", "--no-ignore-parent", "--no-ignore-dot",
    "--no-ignore-global", "--no-ignore-exclude", "--no-ignore-files", "--no-require-git", "--ignore", "--files-with-matches",
    "--files-without-match", "--count", "--count-matches", "--ignore-case", "--smart-case", "--case-sensitive",
    "--line-number", "--no-line-number", "--fixed-strings", "--word-regexp", "--line-regexp", "--recursive",
    "--dereference-recursive", "--invert-match", "--multiline", "--multiline-dotall", "--pcre2", "--follow", "--null",
    "--null-data", "--json", "--vimgrep", "--heading", "--no-heading", "--with-filename", "--no-filename",
    "--only-matching", "--quiet", "--silent", "--text", "--binary", "--unrestricted", "--stats", "--trim", "--column",
    "--byte-offset", "--no-messages", "--line-buffered", "--block-buffered", "--extended-regexp", "--basic-regexp",
    "--perl-regexp", "--passthru", "--passthrough", "--no-config", "--debug", "--trace", "--one-file-system",
    "--search-zip", "--crlf", "--glob-case-insensitive", "--initial-tab", "--no-unicode", "--auto-hybrid-regex",
    "--pretty", "--no-pretty", "--files", "--type-list", "--version", "--help", "--max-columns-preview",
    "--include-zero", "--no-column", "--no-follow", "--no-pcre2-unicode",
    # grep 的 --color／--colour 只吃 --color=WHEN（rg 的 --color 要值，已在 _RG_LONG_VALUE 先處理）；rg --sort-files 是開關（R2-D2 反向誤擋）
    "--color", "--colour", "--sort-files", "--no-group-separator", "--no-ignore-case",
})
# Select-String 參數（不分大小寫、可縮寫）：Pattern 是樣式；Path／LiteralPath 是檔案；Include／Exclude 是檔名樣式
_SLS_VALUE_PARAMS = ("pattern", "path", "literalpath", "include", "exclude", "encoding", "context", "culture",
                     "inputobject", "erroraction", "warningaction", "informationaction", "errorvariable",
                     "warningvariable", "informationvariable", "outvariable", "outbuffer", "pipelinevariable",
                     "progressaction")
_SLS_SWITCH_PARAMS = ("simplematch", "casesensitive", "quiet", "list", "noemphasis", "notmatch", "allmatches", "raw",
                      "verbose", "debug")
# 參數與別名照 pwsh 7 的 (Get-Command Select-String).Parameters 實查（R2-D2：-vb／-db 是 Verbose／Debug 開關，不吃值）
_SLS_ALIASES = {"lp": "literalpath", "pspath": "literalpath", "ea": "erroraction", "wa": "warningaction",
                "infa": "informationaction", "ev": "errorvariable", "wv": "warningvariable", "iv": "informationvariable",
                "ov": "outvariable", "ob": "outbuffer", "pv": "pipelinevariable", "proga": "progressaction",
                "vb": "verbose", "db": "debug"}
# PowerShell 把這些也當引號與連字號（‘.env’、–Path）；bash 不認，所以只在照 PowerShell 規則看的時候換回 ASCII
_PS_SQ = frozenset("'‘’‚‛")
_PS_DQ = frozenset('"“”„')
_PS_DASHES = "–—―"


def _ps_dash(tok: str) -> str:
    return "-" + tok[1:] if tok[:1] and tok[0] in _PS_DASHES else tok


def _unquoted_group(s: str) -> bool:
    """引號外有沒有 ( ) { }（PowerShell 的 @( … )、( … ) 子運算式與 script block）：有的話參數位置算不準。"""
    quote = None
    for ch in s:
        if quote:
            if ch in quote:
                quote = None
        elif ch in _PS_SQ:
            quote = _PS_SQ
        elif ch in _PS_DQ:
            quote = _PS_DQ
        elif ch in "(){}":
            return True
    return False


# 加了引號或反引號跳脫的「-參數名」（'-Pattern'、"-patt"、`-Pattern）在 PowerShell 是字串常數（位置參數），不是參數；
# 分詞時引號與反引號已經被拿掉，認不出來，會把後面真正要讀的 .env 當成 -Pattern 的值（R3-D2）
_PS_LITERAL_DASH = _lazy_re("[`" + "".join(sorted(_PS_SQ | _PS_DQ)) + "][-" + _PS_DASHES + "]")


def _ps_param(flag: str, value_params: tuple[str, ...], switch_params: tuple[str, ...], aliases: dict) -> str | None:
    """PowerShell 參數名不分大小寫、可用唯一前綴縮寫：回傳正式名稱；認不出或有歧義回 None。"""
    name = flag.lstrip("-").lower()
    if not name:
        return None
    if name in aliases:
        return aliases[name]
    every = value_params + switch_params
    if name in every:
        return name
    cands = [p for p in every if p.startswith(name)]
    return cands[0] if len(cands) == 1 else None


def _take_ps_array(t: list[str], i: int) -> tuple[list[str], int]:
    """從 t[i] 起取一個 PowerShell 參數值（含逗號陣列 `a.txt, .env` 與 `a.txt ,.env`），回傳（逐一拆開的值, 下一個索引）。"""
    parts: list[str] = []
    while i < len(t):
        tok = t[i]
        parts.append(tok)
        i += 1
        if not (tok.endswith(",") or (i < len(t) and t[i].startswith(","))):
            break
    vals = [x.strip() for x in ",".join(parts).split(",")]
    return [x for x in vals if x], i


def _rg_exclusion(value: str) -> bool:
    # 非 POSIX shlex 保留外層引號。只有 glob 旗標的值以 ! 起頭才是排除。
    return value.strip("\"'").startswith("!")


def _single_grep_exclude(raw: str, index: int, count: int) -> bool:
    """grep 只吃一個排除值。原文分詞對不齊或含未加引號的 shell 展開時，不豁免。"""
    meta = _shell_tokens_meta(raw)
    if len(meta) != count:
        return False
    end = meta[index + 1][2] if index + 1 < count else len(raw)
    word = raw[meta[index][2]:end].rstrip()
    # 可為 --exclude='...'、--exclude-dir="..." 或獨立的值。部分加引號仍可能展開。
    return bool(re.fullmatch(r"""(?:--exclude(?:-dir)?=)?(?:'[^']*'|"[^"$\x60]*"|[\w./:=+-]+)""", word))


def _partition_search_tokens(toks: list[str], raw: str = "") -> tuple[list[str], list[str]] | None:
    """若該段指令主命令為搜尋工具（grep/rg/findstr/Select-String 等），回傳（確定是搜尋樣式的參數, 其他所有要檢查的參數）。
    無法判別為搜尋指令時回傳 None。排除樣式不占搜尋字串的位置，正向 glob 仍進第二個清單。
    raw 是這段的原文：Select-String 的參數裡有 @( … )、( … ) 或 { } 時位置算不準（R2-D2），有加引號或反引號的「-參數名」時
    分不出哪個才是真參數（R3-D2），都全部檢查。"""
    t = list(toks)
    while t and (ENV_ASSIGN.fullmatch(t[0]) or t[0].lower() in WRAPPERS):
        t.pop(0)
    if not t:
        return None
    cmd = re.split(r"[/\\]", t[0])[-1].lower().removesuffix(".exe")
    if cmd not in _SEARCH_CMDS:
        return None
    if cmd in ("select-string", "sls"):
        return ([], t[1:]) if _unquoted_group(raw) or _PS_LITERAL_DASH.search(raw) else _partition_sls(t[1:])
    if cmd == "findstr":
        return _partition_findstr(t[1:])
    short_value = _RG_SHORT_VALUE if cmd == "rg" else _GREP_SHORT_VALUE
    long_value = _RG_LONG_VALUE if cmd == "rg" else _GREP_LONG_VALUE

    pat_toks: list[str] = []
    other: list[str] = []
    positional: list[tuple[str, bool]] = []  # (參數, 前一個是不認得的長旗標＝可能是它的值)
    has_explicit_pat = False
    has_file_pat_source = False
    end_of_opts = False
    prev_unknown_long = False
    i = 1
    while i < len(t):
        tok = t[i]
        if end_of_opts or tok == "-" or not tok.startswith("-"):
            positional.append((tok, prev_unknown_long))
            prev_unknown_long = False
            i += 1
            continue
        prev_unknown_long = False
        if tok == "--":
            end_of_opts = True
            i += 1
            continue
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if name == "--regexp":
                has_explicit_pat = True
                if eq:
                    pat_toks.append(val)
                elif i + 1 < len(t):
                    pat_toks.append(t[i + 1])
                    i += 1
            elif name in long_value:
                has_file_pat_source |= name == "--file"
                if not eq and i + 1 < len(t):
                    i += 1
                    val = t[i]
                if name in ("--exclude", "--exclude-dir"):
                    if not _single_grep_exclude(raw, len(toks) - len(t) + i, len(toks)):
                        # 展開可能改變後面所有位置參數的角色，連原本視為搜尋字串的值也要檢查。
                        return [], t[1:] + [val]
                    pat_toks.append(val)
                elif name in ("--glob", "--iglob") and _rg_exclusion(val):
                    pat_toks.append(val)
                elif val:
                    other.append(val)
            elif eq:
                other.append(val)
            elif name not in _GNU_LONG_SWITCH:
                prev_unknown_long = True
            i += 1
            continue
        # 短旗標串：-nri、-nf .env、-f.env、-eKEY、-A3
        for k in range(1, len(tok)):
            ch = tok[k]
            if ch not in short_value:
                continue
            rest = tok[k + 1:]
            if not rest and i + 1 < len(t):
                rest = t[i + 1]
                i += 1
            if ch == "e":
                has_explicit_pat = True
                pat_toks.append(rest)
            elif ch == "g" and _rg_exclusion(rest):
                pat_toks.append(rest)
            else:
                has_file_pat_source |= ch == "f"
                other.append(rest)
            break
        i += 1

    # 沒有 -e／-f 時第一個位置參數是搜尋樣式（前一個是不認得的長旗標時可能其實是旗標值，照樣檢查），其餘是檔案或路徑
    for idx, (tok, ambiguous) in enumerate(positional):
        if idx == 0 and not has_explicit_pat and not has_file_pat_source and not ambiguous:
            pat_toks.append(tok)
        else:
            other.append(tok)
    return pat_toks, other


# findstr 的開關可以連寫（/i/c:KEY、/ic:KEY、-i）：第一個「字母:」之後到 token 結尾都是那個開關的值（實測 /c:KEY/i 的樣式是 KEY/i）
_FINDSTR_VALUE = _lazy_re(r"[/-][A-Za-z/]*?([A-Za-z]):(.*)", re.DOTALL)
_FINDSTR_SWITCHES = _lazy_re(r"[/-][A-Za-z/]+")


def _partition_findstr(args: list[str]) -> tuple[list[str], list[str]]:
    """findstr：/C:字串 是樣式；/G:檔（從檔案讀樣式）、/F:檔（從檔案讀檔名清單）、/D:目錄 都會讀；其餘 /X 開關不吃值。
    連寫的開關照 findstr 的規則拆（R2-D2：/i/c:KEY .env、/i/f:.env KEY）；看不懂的開關 token 一律檢查。"""
    pat_toks: list[str] = []
    other: list[str] = []
    has_explicit = False
    positional: list[str] = []
    for tok in args:
        if len(tok) > 1 and tok[0] in "/-":
            m = _FINDSTR_VALUE.fullmatch(tok)
            if m:
                letter, val = m.group(1).lower(), m.group(2)
                if letter == "c":
                    has_explicit = True
                    pat_toks.append(val)
                elif letter in "gfd":
                    has_explicit |= letter == "g"
                    other.append(val)
            elif not _FINDSTR_SWITCHES.fullmatch(tok):
                other.append(tok)
            continue
        positional.append(tok)
    for idx, tok in enumerate(positional):
        (pat_toks if idx == 0 and not has_explicit else other).append(tok)
    return pat_toks, other


def _partition_sls(args: list[str]) -> tuple[list[str], list[str]]:
    """Select-String：參數不分大小寫、可縮寫、可寫 -Param:值；值可為逗號陣列。位置 0 是 Pattern、位置 1 起是 Path。
    `--` 之後全是位置參數；認不出或有歧義的參數（PowerShell 會報錯）不吃值，但下一個位置參數也照樣檢查（R2-D2）。"""
    pat_toks: list[str] = []
    other: list[str] = []
    positional: list[tuple[list[str], bool]] = []  # (值, 前一個是認不出的參數＝可能其實是它的值)
    has_pattern = False
    end = prev_unknown = False
    i = 0
    while i < len(args):
        tok = _ps_dash(args[i])
        if end or not tok.startswith("-") or tok == "-":
            vals, i = _take_ps_array(args, i)
            positional.append((vals, prev_unknown))
            prev_unknown = False
            continue
        prev_unknown = False
        if tok == "--":
            end = True
            i += 1
            continue
        flag, colon, inline = tok.partition(":")
        param = _ps_param(flag, _SLS_VALUE_PARAMS, _SLS_SWITCH_PARAMS, _SLS_ALIASES)
        if param is None:
            if colon and inline:
                other.append(inline)
            prev_unknown = True
            i += 1
            continue
        if param in _SLS_SWITCH_PARAMS:
            i += 1
            continue
        if colon and inline:  # -Path:a.txt,.env（尾端逗號時陣列延續到下一個參數）
            vals, used = _take_ps_array([inline] + args[i + 1:], 0)
            i += used
        else:  # -Path a.txt, .env 或 -Path: .env
            vals, i = _take_ps_array(args, i + 1)
        if param in ("pattern", "exclude"):
            has_pattern |= param == "pattern"
            pat_toks.extend(vals)
        else:
            other.extend(vals)  # Path／LiteralPath／Include 與其他參數的值：一律檢查
    for idx, (vals, ambiguous) in enumerate(positional):
        (pat_toks if idx == 0 and not has_pattern and not ambiguous else other).extend(vals)
    return pat_toks, other


def _secret_in_token(t: str, *, allow_text_name: bool = True, _extra_names: frozenset[str] | None = None) -> bool:
    return (
        is_secret_path(t, require_path_shape=True, allow_text_name=allow_text_name, _extra_names=_extra_names)
        or any(is_secret_path(x, require_path_shape=True, allow_text_name=allow_text_name, _extra_names=_extra_names) for x in re.split(r"[<>=(),]", t))
        or any(is_secret_path(x, require_path_shape=True, allow_text_name=allow_text_name, _extra_names=_extra_names) for x in INNER_LITERAL.findall(t))
    )


_PY_HEAD = r"(?:uv\s+run\s+)?(?:py|python(?:3(?:\.\d+)?)?)(?:\.exe)?"
_PY_INLINE = _lazy_re(_PY_HEAD + r"""\s+-c\s+(?:'([^']*)'|"([^"$\\`]*)")""")
_HTTP_URL = _lazy_re(r"(?i)https?://[^\s'\"<>]+")
_CONTENT_WRITERS = frozenset({"set-content", "add-content", "out-file"})


def _python_data_literal(body):
    """只豁免獨立呼叫的常值內容。其他敘述可能重綁 open／Path，讓 write 反過來讀取來源。"""
    import ast
    if not body or not isinstance(body[-1], ast.Expr):
        return None
    call = body[-1].value
    if not (isinstance(call, ast.Call) and not call.keywords and len(call.args) == 1
            and isinstance(call.args[0], ast.Constant)):
        return None
    content = call.args[0]
    match body[:-1], call.func:
        case [], ast.Name("print") if isinstance(content.value, str) and _HTTP_URL.fullmatch(content.value):
            return content
        case [], ast.Attribute(ast.Call(ast.Name("open"), paths, []), "write"):
            pass
        case [ast.ImportFrom("pathlib", [ast.alias("Path", None)], 0)], ast.Attribute(
                ast.Call(ast.Name("Path"), paths, []), "write_text" | "write_bytes"):
            pass
        case _:
            return None
    return content if paths and all(isinstance(p, ast.Constant) for p in paths) else None


def _python_arguments(seg: str) -> list[str] | None:
    """確定是單一靜態 -c 參數才按 Python 語法讀。保留路徑、動態運算與未知呼叫的字串，排除註解及直接寫入的常值。"""
    match = _PY_INLINE.fullmatch(seg)
    if not match:
        return None
    import ast
    try:
        tree = ast.parse(match[1] or match[2] or "")
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return None
    data = _python_data_literal(tree.body)
    args = []
    literals = {}
    # 由下往上只合併常值字串，絕不執行程式。任一邊不是常值仍逐一檢查子節點。
    for node in reversed(list(ast.walk(tree))):
        if node is not data and isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            value = node.value if isinstance(node.value, str) else node.value.decode(errors="replace")
            if (len(tree.body) == 1 and isinstance(tree.body[0], ast.Assign) and tree.body[0].value is node
                    and all(isinstance(t, ast.Name) for t in tree.body[0].targets)):
                continue  # 單一常值賦給變數，沒有執行任何讀取
        elif (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
              and node.left in literals and node.right in literals):
            # 外層切片、removesuffix 等可能再取回原值，原始與中間常值都要保留。
            value = literals[node.left] + literals[node.right]
        else:
            continue
        literals[node] = value
    for value in literals.values():
        args.extend([value, *value.split()])
    return args


def _client_arguments(argv: list[str]) -> list[str]:
    """HTTP(S) 目的地與本機檔案分開。輸出路徑、-T、-F、@檔名等仍須掃描。"""
    args = []
    curl = _exe_name(argv[0]).removesuffix(".exe") == "curl"
    output_flags = ("-o", "--output") if curl else ("-O", "--output-document")
    output_value = False
    positional = True
    for arg in argv[1:]:
        if output_value:
            output_value = False
        elif positional:
            if _HTTP_URL.fullmatch(arg.removeprefix("--url=") if curl else arg):
                continue
            if arg in output_flags:
                output_value = True
            elif arg.startswith("-") and not re.fullmatch(r"-[fsSLIvq]+|--url|--fail|--silent", arg):
                positional = False
        args.append(arg)
        if arg.startswith("-T"):
            args.append(arg[2:])
        args.extend(re.findall(r"[@<]([^;,]+)", arg))
    return args


def _content_paths(seg: str, exe: str, argv: list[str]) -> list[str] | None:
    """簡單的字面寫檔只取目標。替換、呼叫運算子和混合引號無法定位時回到全參數檢查。"""
    if exe not in _CONTENT_WRITERS and exe not in ("echo", "printf"):
        return None
    if re.search(r"[\x60$&(){}‘’“”]", seg):
        return None
    if exe in _CONTENT_WRITERS:
        if "<" in seg or ">" in seg:
            return None
        meta = _shell_tokens_meta(seg)
        if [v for v, _, _ in meta] != argv:
            return None
        # -Value 必須是未加引號的參數名，後面必須是單一完整的字串。
        if (len(meta) >= 3 and not meta[-2][1] and meta[-2][0].lower() == "-value"
                and re.fullmatch(r"""(?:'[^']*'|"[^"]*")""", seg[meta[-1][2]:])):
            return argv[1:-2]
        return argv[1:]
    # 限定單一輸出重導向，不把管給另一個程式執行的內容當作資料。
    if re.fullmatch(r"""(?:echo|printf)(?:\s+(?:'[^']*'|"[^"]*"|[\w%.-]+))+\s*>>?\s*[^<>\s]+""", seg):
        return [argv[-1].rsplit(">", 1)[-1]]
    return None


_LITERAL_ASSIGNMENT = _lazy_re(
    r"""\s*(?:(?P<sh>[A-Za-z_]\w*)=|\$(?P<ps>[A-Za-z_]\w*)\s*=\s*)"""
    r"""(["']?)(?P<value>[\w./\\:-]+)\3\s*(?:;|\n|&&)\s*"""
)
_VARIABLE = _lazy_re(r"\$[\w{]|%\w+%")


def _unknown_read_target(seg: str, argv: list[str], sh_toks: list[str], exe: str, prefix: str,
                         resolved: str | None) -> bool:
    """只判讀路徑中的變數。單一常值賦值交由呼叫端檢查；無法還原的完整檔名仍擋。"""
    # 只排除原文明確是輸出重導向的最後一個變數。兩種分詞仍會參與一般機密檔檢查。
    output = re.search(r"""(?:^|\s)\d*>>?\s*(?:"\$\w+"|\$\w+)$""", seg)
    end = -1 if output else None
    for arg in argv[1:end] + sh_toks[1:end]:
        arg = arg.strip("\"'")
        name = _exe_name(arg)
        if not _VARIABLE.search(name):
            continue
        if arg == resolved:
            continue
        if not prefix.strip() and exe in ("get-content", "gc") and arg.lower() == "$profile":
            continue
        # docs/$lang.md 的副檔名是固定的，與完整檔名來自變數的 $file 不同。
        if not prefix.strip() and re.fullmatch(r"\$\w+\.\w+", name) and CODE_EXT.search(name):
            continue
        return True
    return False


def _shell_secret_reason(cmd: str, ps_rules: bool, cwd: str | None, _extra_names: frozenset[str] | None = None,
                         depth: int = 0):
    extra = _extra_secret_filenames() if _extra_names is None else _extra_names
    # pwd 只提供目前目錄。保留斜線後的檔名，讓切段器仍能看到真正的讀取目標。
    cmd = cmd.replace("$(pwd)/", "./")
    for seg, op, start, _ in _split_shell_segments_spans(cmd):
        parsed = _shell_tokens(seg)
        argv = _strip_wrappers(parsed)
        exe = _exe_name(argv[0]).removesuffix(".exe") if argv else ""
        nested = _extract_nested_shell(cmd, seg, start)
        if nested:
            if depth >= 3:
                return "巢狀 shell 太深，無法確認讀取目標"
            inner_tool, inner_shell = _NESTED_SHELL[nested[0]]
            for view, ps in _command_views(nested[1], inner_tool, inner_shell):
                why = _shell_secret_reason(view, ps or inner_shell == "ps", cwd, extra, depth + 1)
                if why:
                    return why
        own_reader = _is_own_reader_command(parsed, cwd=cwd)
        import shlex
        try:
            sh_toks = shlex.split(seg, posix=not ps_rules)
        except ValueError:
            sh_toks = []
        toks = [t for t in dict.fromkeys(parsed + sh_toks + seg.split()) if t]
        if not toks:
            continue
        verbs = {re.split(r"[/\\]", t)[-1].lower().removesuffix(".exe") for t in toks}
        redirect_in = "<" in seg
        api_read = bool(READ_API.search(seg))
        # 確定是獨立的尾端重導向時，仍能判讀前面的搜尋旗標。不得把其目標當成樣式。
        trailing = (len(parsed) >= 3 and parsed[-2] in ("<", ">", ">>")
                    and sum(seg.count(c) for c in "<>") == len(parsed[-2]))
        if trailing and _secret_in_token(parsed[-1], _extra_names=extra):
            return "不經 shell 重新導向讀寫機密檔"
        # 兩種分詞都分一次再取聯集：posix shlex 會把 Windows 反斜線當跳脫吃掉（C:\Users\u\.ssh\id_rsa → C:Usersu.sshid_rsa），
        # _shell_tokens 保留反斜線（R1 D2）；Codex／Antigravity 在 Windows 上的 shell 工具名一律是 Bash
        splits = [] if (not sh_toks or (redirect_in and not trailing) or api_read) else [
            s for s in (_partition_search_tokens(parsed, seg), _partition_search_tokens(sh_toks, seg))
            if s is not None]
        candidates = toks
        py_args = _python_arguments(seg)
        outputs = _content_paths(seg, exe, argv)
        agreed = parsed == [t.strip("\"'") for t in sh_toks]
        if splits:
            candidates = [t for _, files in splits for t in files]
        elif py_args is not None:
            candidates = py_args
        elif outputs is not None:
            candidates = outputs
        elif exe in ("curl", "wget"):
            candidates = _client_arguments(argv)
            if not agreed or redirect_in:
                candidates.extend(toks)
        elif (exe in _COPY_CMDS and agreed and len(argv) == 3 and not any(t.startswith("-") for t in argv[1:])
              and SAMPLE.search(_exe_name(argv[1])) and not re.search(r"[<>*?&]", seg)):
            candidates = [argv[1]]  # 以範本初始化設定檔，只有來源會被讀取
        git_show = exe == "git" and _subcommand(argv[1:])[0] == "show"
        if git_show:
            candidates = toks + [t.rsplit(":", 1)[1] for t in toks if ":" in t]
        prefix = cmd[:start] if "$" in seg else ""
        binding = _LITERAL_ASSIGNMENT.fullmatch(prefix) if prefix else None
        resolved = None
        if binding:
            var = "$" + (binding["sh"] or binding["ps"])
            if var in candidates:
                if is_secret_path(binding["value"], _extra_names=extra):
                    if exe in READ_VERBS or redirect_in or api_read or git_show:
                        return "命令使用的變數指向機密檔"
                elif not (binding["sh"] and exe in ("get-content", "gc")):
                    resolved = var
        if exe in _DIRECT_READERS:
            if op in ("$(", "`") or _unknown_read_target(seg, argv, sh_toks, exe, prefix, resolved):
                return "讀取目標含未解析的變數，無法確認是否為機密檔"
            if any(is_secret_path(t, _extra_names=extra) for t in set(argv[1:]).intersection(candidates)
                   if not t.startswith("-")):
                return "不經 shell 直接讀寫機密檔"
        hits = [t for t in candidates if _secret_in_token(t, _extra_names=extra)]
        if own_reader:
            hits = [t for t in hits if not SECRET_DIR.search(t.strip("\"'"))]
        if hits and (verbs & READ_VERBS or redirect_in or api_read or git_show or py_args is not None
                     or exe in _CONTENT_WRITERS or outputs is not None):
            return f"不用 shell 把機密檔 {Path(hits[0].strip('<>')).name} 的內容讀進對話；要用的話請程式從環境變數讀"
    return None


def secret_read_reason(tool: str, inp: dict, cwd: str | None = None, shell: str | None = None, env=None):
    """第一級：讀寫機密檔一律擋。shell＝"sh"（確定是 bash／zsh）、"ps"（確定是 PowerShell）或 None（不明，兩種規則都看）。"""
    extra = _extra_secret_filenames(env)
    if tool in ("Read", "NotebookRead"):
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        if is_secret_path(p, _extra_names=extra):
            return f"不把機密檔 {Path(p).name} 讀進對話（安全底線：不讀取、不印出金鑰）"
    if tool == "Grep":
        for key in ("path", "glob"):
            p = inp.get(key) or ""
            if p and is_secret_path(p, _extra_names=extra):
                return f"不搜尋機密檔 {Path(p).name} 的內容進對話"
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        # Q18 第一級：只看被讀寫的檔案路徑。Edit 會回顯改動附近的原文，Write 會把寫死的金鑰留在對話紀錄
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        if isinstance(p, str) and is_secret_path(p, _extra_names=extra):
            return f"不經對話讀寫機密檔 {Path(p).name}（安全底線：不讀取、不印出、不寫死金鑰）"
    if tool == "apply_patch":
        for m in _PATCH_FILE_RE.finditer(_command_text(inp)):
            p = (m.group(2) or m.group(3) or "").strip()
            if is_secret_path(p, _extra_names=extra):
                return f"不用 apply_patch 讀寫機密檔 {Path(p).name}（安全底線：不讀取、不印出、不寫死金鑰）"
    if tool in ("Bash", "PowerShell"):
        for view, is_psview in _command_views(_command_text(inp), tool, shell):
            why = _shell_secret_reason(view, tool == "PowerShell" or shell == "ps" or is_psview, cwd, _extra_names=extra)
            if why:
                return why
    return None


# ---------- 2b. 破壞性指令（第二級：要使用者點頭）----------
# Q18（2026-12-08 定案）：護欄分兩級。第一級硬擋（上面的機密檔）；第二級是 data/rules/baseline.md「先確認才做」
# 列的 9 類破壞性指令：CLI 支援原生確認框就回 ask 讓使用者親手點，不支援就 deny 並要求先問。
# hook 是煞車，不是保險箱：只看指令本身的 token，看不到的（腳本檔內容、變數展開後的路徑）一律不猜。
DESTRUCTIVE_KINDS = {
    "delete-file": (1, "刪檔"),
    "delete-dir": (2, "清空或遞迴刪除目錄"),
    "git-reset-hard": (3, "git reset --hard"),
    "git-force-push": (4, "git push -f"),
    "git-clean": (5, "git clean -f"),
    "sql-drop": (6, "資料庫 DROP"),
    "sql-truncate": (7, "資料庫 TRUNCATE／清空整表"),
    "sql-schema": (8, "改資料庫 schema"),
    "branch-delete": (9, "刪除可能未合併的分支"),
}
# 只認「引號外、heredoc 內文外、整個指令最後」那一個真註解的開頭（見 user_confirmed）
USER_CONFIRMED_RE = _lazy_re(r"#\s*omnikit:user-confirmed\b")
# baseline 豁免「零資料損失可重建」：目標的最後一層是這些明確的快取／自動產物，或整個落在暫存目錄裡。
# 不收 dist、build：不少專案的 build/ 放手寫的建置腳本，不是可重建產物（R1 觀察 #2）
REBUILDABLE_NAMES = frozenset({
    "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox", ".nox", ".next", ".nuxt",
    ".turbo", ".parcel-cache", ".svelte-kit", ".angular", ".eslintcache", "coverage", "htmlcov", ".coverage",
})
_TEMP_PREFIXES = ("/tmp/", "/var/tmp/", "$tmpdir/", "${tmpdir}/", "$tmp/", "${tmp}/", "$temp/", "${temp}/",
                  "$env:temp/", "$env:tmp/", "%temp%/", "%tmp%/")
_RM_SHORT = _lazy_re(r"^-[fiIrRdv]+$")
_PS_RECURSE = _lazy_re(r"(?i)^-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?$")
_PS_RM_VALUE_FLAGS = {"-filter", "-include", "-exclude", "-erroraction", "-ea", "-warningaction", "-wa", "-credential",
                      "-stream", "-errorvariable", "-ev", "-outvariable", "-ov", "-informationaction", "-infa",
                      "-progressaction", "-proga", "-pipelinevariable", "-pv"}
_DELETE_EXES = {"rm", "unlink", "shred", "remove-item", "ri", "del", "erase", "rd", "rmdir"}
_CMD_SWITCH_EXES = {"rd", "rmdir", "del", "erase"}  # cmd.exe 內建：/s /q 是開關不是路徑
_DB_CLIENTS = {"sqlite3", "sqlite", "psql", "pgcli", "mysql", "mariadb", "mycli", "sqlcmd", "osql", "isql", "duckdb",
               "mongosh", "mongo", "clickhouse", "clickhouse-client", "cockroach", "redis-cli", "bq", "snowsql", "usql",
               "litecli", "turso", "invoke-sqlcmd", "wrangler", "supabase", "neonctl", "dbshell", "dbconsole"}
# 帶版本號的也算（python3.12、pypy3、php8.2；R2-D4）
_INLINE_INTERP_RE = _lazy_re(r"(?:python|pypy|ruby|perl|php)(?:\d+(?:\.\d+)*)?|py|node(?:js)?|bun|deno")
_INLINE_FLAGS = {"-c", "-e", "--eval", "-r", "eval", "-p", "--print"}
# 內嵌程式旗標可合併或黏著程式碼（python -uc、-c"…"、perl -ne）；寬鬆認：多認只是多比對一次 SQL，漏認才是破口（R1 D4）
_INLINE_SHORT = _lazy_re(r"-[A-Za-z]*[ceEpr]")
# 直譯器吃一個值的前置旗標（值不是腳本檔）：python -W／-X、ruby／perl -I、php -d、node --env-file…（R2-D4）
_INTERP_VALUE_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs", "--require", "--import", "--loader",
                                 "--experimental-loader", "-C", "--conditions", "--input-type", "--title", "-I", "-d",
                                 "-x", "-F", "-K", "-T", "-0", "-z", "-t", "--env-file", "--env-file-if-exists",
                                 "--preload", "--cwd", "--config", "--inspect-port", "--stack-size", "--max-old-space-size"})
_SCRIPT_LIKE = _lazy_re(r"(?i).*(?:[/\\]|\.(?:py|pyw|pyz|js|mjs|cjs|ts|mts|cts|tsx|jsx|rb|pl|pm|php|phar)$)")
_EVAL_EXES = frozenset({"eval", "iex", "invoke-expression"})
_SQL_RULES = (
    ("sql-drop", _lazy_re(
        r"(?i)\bDROP\s+(?:TEMPORARY\s+)?(?:TABLE|DATABASE|SCHEMA|VIEW|MATERIALIZED\s+VIEW|INDEX|SEQUENCE|COLLECTION"
        r"|TRIGGER|FUNCTION|PROCEDURE|TYPE|EXTENSION|USER|ROLE|KEYSPACE)\b|\.drop(?:Database)?\(\s*\)")),
    ("sql-truncate", _lazy_re(
        r"(?im)\bTRUNCATE\s+(?:TABLE\s+)?[`\"\[\w]|\bFLUSH(?:ALL|DB)\b|\bDELETE\s+FROM\s+[\w.`\"\[\]]+\s*(?:;|$|[\"'`)])")),
    ("sql-schema", _lazy_re(
        r"(?i)\bALTER\s+(?:TABLE|DATABASE|SCHEMA|VIEW|INDEX|SEQUENCE|TYPE|COLUMN)\b|\bRENAME\s+TABLE\b")),
)
_PATCH_FILE_RE = _lazy_re(r"(?m)^\*\*\* (Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$")


def _command_text(inp: dict) -> str:
    """Bash／PowerShell／Codex apply_patch 的 tool_input.command；Codex 舊版若給陣列就照 shell 規則接回字串。"""
    cmd = inp.get("command") if isinstance(inp, dict) else None
    if isinstance(cmd, list) and all(isinstance(x, str) for x in cmd):
        import shlex
        return shlex.join(cmd)
    return cmd if isinstance(cmd, str) else ""


# ---------- shell 結構掃描（heredoc、註解、敘述邊界）----------
# 只用來決定三件事：哪些 heredoc 內文只是寫進檔案的資料、指令尾端的真註解在哪、SQL 該在哪一段敘述裡比對。
# 看不懂（引號或 heredoc 沒收尾、出現 <() >()）就保守：不剝內文、不認註解。
_HEREDOC_DATA_SINKS = frozenset({"cat", "tee"})
# 包住 heredoc 的 $(…)／`…` 結果只當參數值、不會被執行的外層指令（git commit -m "$(cat <<'EOF' …)" 寫提交訊息）
_SUBST_DATA_CONSUMERS = frozenset({"git", "gh", "glab", "echo", "printf", "cat", "tee",
                                   "export", "local", "declare", "typeset", "readonly"})
_SH_GROUP_OPEN = frozenset({"if", "while", "until", "for", "case", "select"})
_SH_GROUP_CLOSE = frozenset({"fi", "done", "esac"})
_SH_FRAME_RESET = frozenset({"then", "do", "else", "elif", "!"})
_SH_WORD_END = frozenset(" \t\r\n;&|()<>")
_SH_BARE_WORD = _lazy_re(r"[^\s;&|()<>'\"`\\$]+")
_HEREDOC_WORD = _lazy_re(r"""(?:[^\s;&|()<>'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+""", re.DOTALL)
_PS_HERE_OPEN = _lazy_re(r"@([" + "".join(_PS_SQ | _PS_DQ) + r"])[ \t]*\r?\n")


def _heredoc_delim(word: str) -> str | None:
    """heredoc 分隔字照 bash 規則做引號移除（R2-D1）：'…' 裡全是字面字元（含 " 與 \\）、"…" 裡只有 \\ 接 $ ` " \\ 才是跳脫、
    引號外 \\x 是 x。所以 <<'A"B' 的結束行是 A"B，不是 AB。含 $、` 或換行的分隔字各版 shell 行為不一，回 None（當看不懂）。"""
    if "$" in word or "`" in word:
        return None
    out: list[str] = []
    i, n = 0, len(word)
    while i < n:
        ch = word[i]
        if ch == "'":
            j = word.find("'", i + 1)
            if j < 0:
                return None
            out.append(word[i + 1:j])
            i = j + 1
        elif ch == '"':
            i += 1
            while i < n and word[i] != '"':
                if word[i] == "\\" and i + 1 < n and word[i + 1] in '"\\$`':
                    i += 1
                out.append(word[i])
                i += 1
            if i >= n:
                return None
            i += 1
        elif ch == "\\":
            if i + 1 >= n:
                return None
            out.append(word[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    delim = "".join(out)
    return delim if delim and "\n" not in delim else None


def _sh_scan(cmd: str, ps: bool = False) -> dict:
    """引號、$()／``／${}／<()、{ } ( ) 群組與 if/while/for/case 控制結構感知的 shell 掃描。回傳 dict：
    heredocs：每個 heredoc 的運算子位置 op、分隔字 delim、quoted（分隔字有沒有加引號）、內文範圍 body＝(起, 結束行起點)、
              done（有沒有找到結束行）與所在的簡單指令 frame（frame 記開頭位置、有沒有接 pipe／<()、外層 frame 與連結種類）；
    comments：引號外、heredoc 內文外真正的 # 註解範圍；stmts：最外層以 ; && || & 換行切開的敘述範圍（heredoc 內文算進所屬敘述）；
    complete：引號、括號或 heredoc 沒收尾、或碰到跟 bash 對不準的寫法時為 False；procsub：出現過 <() 或 >()。
    跟 bash 對不準就當看不懂（R2-D1）：heredoc 寫在反引號或 ${…} 裡、外層的 heredoc 還沒讀內文就換行進了 $(…)（bash 5.2 起
    $(…) 自己讀自己的 heredoc）、群組收尾時裡面的 heredoc 還沒讀。
    ps=True 照 PowerShell 規則：反引號是跳脫字元、反斜線是一般字元、全形引號也是引號、沒有 heredoc、{ } 一律是 script block、
    @' … '@ here-string 與 --% 之後到行尾都是字面文字。PowerShell 會不會整段 ParserError 不在這裡判斷，見 _ps_parse_fails。"""
    n = len(cmd)
    heredocs: list[dict] = []
    comments: list[tuple[int, int]] = []
    stmts: list[tuple[int, int]] = []
    pending: list[dict] = []
    # esc：引號外的 \' \"（字面引號）；ansi：$'…' 的範圍。後面的切段器不懂這兩種，_sh_main_text 會把它們中和掉
    res = {"continuations": [], "substitutions": [], "heredocs": heredocs, "comments": comments, "stmts": stmts, "complete": True, "procsub": False,
           "esc": [], "ansi": []}
    sq_chars = _PS_SQ if ps else frozenset("'")
    dq_chars = _PS_DQ if ps else frozenset('"')

    def frame(start: int, parent=None, link=None, sub_pos: int = -1) -> dict:
        return {"start": start, "words": 0, "piped": False, "procsub": False, "parent": parent, "link": link,
                "sub_pos": sub_pos}

    stack: list[dict] = [{"kind": "top", "frame": frame(0), "in_word": False, "depth": 0}]
    stmt_start = 0
    cont = False  # 剛過 | && ||：換行只是續行，不結束敘述

    def cmd_ctx() -> dict:
        return next(c for c in reversed(stack) if c["kind"] != "dq")

    def word_start(c: dict) -> None:
        if not c["in_word"]:
            c["in_word"] = True
            c["frame"]["words"] += 1

    def push(kind: str, start: int, link: str, sub_pos: int, depth: int = 0) -> None:
        pc = cmd_ctx()
        word_start(pc)
        stack.append({"kind": kind, "frame": frame(start, pc["frame"], link, sub_pos), "in_word": False, "depth": depth})

    def separate(c: dict, at: int) -> None:
        f0 = c["frame"]
        c["frame"] = frame(at, f0["parent"], f0["link"], f0["sub_pos"])
        c["in_word"] = False

    def sep(c: dict, at: int, width: int) -> None:
        nonlocal stmt_start, cont
        separate(c, at + width)
        if len(stack) == 1:
            stmts.append((stmt_start, at))
            stmt_start = at + width
        cont = width == 2 and cmd[at] in "&|"

    def pop() -> bool:
        """收掉一層；這層裡開的 heredoc 還沒讀到內文就收尾，bash 各版讀法不一，當看不懂。"""
        top = stack.pop()
        if top["kind"] == "subst":
            res["substitutions"].append((top["frame"]["sub_pos"] + 2, i))
        if any(h["ctx"] is top for h in pending):
            res["complete"] = False
            return False
        return True

    def push_param(c: dict) -> None:
        word_start(c)
        stack.append({"kind": "param", "frame": c["frame"], "in_word": True, "depth": 0})

    i = 0
    while i < n:
        c = stack[-1]
        ch = cmd[i]
        if c["kind"] == "dq":
            if ch == ("`" if ps else "\\"):
                i += 2
            elif ch in dq_chars:
                stack.pop()
                i += 1
            elif cmd.startswith("$(", i):
                push("subst", i + 2, "subst", i)
                i += 2
            elif not ps and cmd.startswith("${", i):
                push_param(c)
                i += 2
            elif ch == "`":
                push("bt", i + 1, "subst", i)
                i += 1
            else:
                i += 1
            continue
        if c["kind"] == "param":  # ${…}：裡面的空白、< 與 # 都是字的一部分，不是運算子
            if ch == "\\":
                if cmd[i + 1:i + 2] in ("'", '"'):
                    res["esc"].append(i)
                i += 2
            elif ch == "'":
                j = cmd.find("'", i + 1)
                if j < 0:
                    res["complete"] = False
                    break
                i = j + 1
            elif ch == '"':
                stack.append({"kind": "dq", "frame": c["frame"], "in_word": True, "depth": 0})
                i += 1
            elif cmd.startswith("$((", i):
                stack.append({"kind": "arith", "frame": c["frame"], "in_word": False, "depth": 2, "open": "("})
                i += 3
            elif cmd.startswith("$(", i):
                push("subst", i + 2, "subst", i)
                i += 2
            elif cmd.startswith("${", i):
                push_param(c)
                i += 2
            elif ch == "`":
                push("bt", i + 1, "subst", i)
                i += 1
            elif cmd.startswith("<<", i):  # bash 在 ${…} 裡不開 heredoc，但這裡要是被當成 heredoc 就會漏看，乾脆當看不懂
                res["complete"] = False
                break
            elif ch == "}":
                stack.pop()
                i += 1
            else:
                i += 1
            continue
        if c["kind"] == "arith":
            if cmd.startswith("$(", i) and not cmd.startswith("$((", i):
                push("subst", i + 2, "subst", i)
                i += 2
                continue
            opener = c.get("open", "(")
            if ch == opener:
                c["depth"] += 1
            elif ch == {"(": ")", "[": "]"}[opener]:
                c["depth"] -= 1
                if c["depth"] <= 0:
                    stack.pop()
            i += 1
            continue
        f = c["frame"]
        if ch not in " \t\r\n":
            cont = False
        if c["kind"] == "bt" and ch == "`":
            if not pop():
                break
            i += 1
            continue
        if ch == ("`" if ps else "\\"):
            if cmd.startswith("\n", i + 1) or cmd.startswith("\r\n", i + 1):  # 續行
                res["continuations"].append(i)
                i += 2 if cmd[i + 1] == "\n" else 3
                continue
            if not ps and cmd[i + 1:i + 2] in ("'", '"'):
                res["esc"].append(i)
            word_start(c)
            i += 2
            continue
        if ch == "#" and not c["in_word"]:
            j = cmd.find("\n", i)
            j = n if j < 0 else j
            comments.append((i, j))
            i = j
            continue
        if ps and cmd.startswith("<#", i):
            j = cmd.find("#>", i + 2)
            if j < 0:
                res["complete"] = False
                break
            comments.append((i, j + 2))
            i = j + 2
            continue
        # here-string：$x=@'、(@' 這種緊接運算子的也是（R3-D1；這裡的 = ( , 被當成字的一部分，所以不看 in_word，跟 _ps_view 一致）。
        # 字中間的 a@'… 在 PowerShell 是一個含引號的 generic token，內文一樣是字面。結束行要頂格寫 '@／"@
        m = _PS_HERE_OPEN.match(cmd, i) if ps else None
        if m:
            closers = _PS_SQ if m.group(1) in _PS_SQ else _PS_DQ
            e = next((k for k in range(m.end() - 1, n - 1)
                      if cmd[k] == "\n" and cmd[k + 1] in closers and cmd.startswith("@", k + 2)), -1)
            if e < 0:
                res["complete"] = False
                break
            word_start(c)
            i = e + 3
            continue
        if ps and not c["in_word"] and cmd.startswith("--%", i) and (i + 3 >= n or cmd[i + 3] in " \t\r\n"):
            j = cmd.find("\n", i)  # 停止解析：到行尾都是字面
            i = n if j < 0 else j
            continue
        if ch in sq_chars or (not ps and cmd.startswith("$'", i)):
            word_start(c)
            if ch == "$":
                j = i + 2
                while j < n and cmd[j] != "'":
                    j += 2 if cmd[j] == "\\" else 1
            else:
                j = next((k for k in range(i + 1, n) if cmd[k] in sq_chars), n)
            if j >= n:
                res["complete"] = False
                break
            if ch == "$":
                res["ansi"].append((i, j + 1))
            i = j + 1
            continue
        if ch in dq_chars:
            word_start(c)
            stack.append({"kind": "dq", "frame": f, "in_word": True, "depth": 0})
            i += 1
            continue
        if ch == "`" and not ps:
            push("bt", i + 1, "subst", i)
            i += 1
            continue
        if cmd.startswith("$((", i):
            word_start(c)
            stack.append({"kind": "arith", "frame": f, "in_word": False, "depth": 2})
            i += 3
            continue
        if not ps and cmd.startswith("$[", i):  # 舊式算術 $[ … ]：裡面的 << 是位移
            word_start(c)
            stack.append({"kind": "arith", "frame": f, "in_word": False, "depth": 1, "open": "["})
            i += 2
            continue
        if not ps and cmd.startswith("${", i):
            push_param(c)
            i += 2
            continue
        if cmd.startswith("$(", i) or (ps and cmd.startswith("@(", i)):
            push("subst", i + 2, "subst", i)
            i += 2
            continue
        if not ps and cmd[i:i + 2] in ("<(", ">("):
            f["procsub"] = True
            res["procsub"] = True
            push("procsub", i + 2, "procsub", i)
            i += 2
            continue
        if ch == "(":
            if not ps and not c["in_word"] and f["words"] == 0 and cmd.startswith("((", i):
                stack.append({"kind": "arith", "frame": f, "in_word": False, "depth": 2})
                i += 2
                continue
            push("paren", i + 1, "group", i)
            i += 1
            continue
        if ch == ")":
            if c["kind"] in ("paren", "subst", "procsub"):
                if not pop():
                    break
                if c["kind"] == "paren":
                    stack[-1]["in_word"] = False
            i += 1
            continue
        if ch == "{" and (ps or (not c["in_word"] and (i + 1 >= n or cmd[i + 1] in " \t\r\n"))):
            push("brace", i + 1, "group", i)
            i += 1
            continue
        if ch == "}" and c["kind"] == "brace" and (ps or (not c["in_word"] and f["words"] == 0)):
            if not pop():
                break
            stack[-1]["in_word"] = False
            i += 1
            continue
        if not ps and cmd.startswith("<<<", i):  # here-string，不是 heredoc
            c["in_word"] = False
            i += 3
            continue
        if not ps and cmd.startswith("<<", i):
            # 反引號裡的跳脫規則跟 $(…) 不同（"`echo \" ; cat <<'EOF' \"`" 在 bash 根本沒有 heredoc），對不準就當看不懂（R2-D1）
            if any(s["kind"] in ("bt", "param") for s in stack):
                res["complete"] = False
                break
            j = i + 2
            strip_tabs = cmd.startswith("-", j)
            j += 1 if strip_tabs else 0
            while j < n and cmd[j] in " \t":
                j += 1
            m = _HEREDOC_WORD.match(cmd, j)
            if m:
                delim = _heredoc_delim(m.group(0))
                if delim is None:
                    res["complete"] = False
                    break
                h = {"op": i, "frame": f, "quoted": any(q in m.group(0) for q in "'\"\\"), "strip_tabs": strip_tabs,
                     "delim": delim, "body": None, "done": False, "ctx": c, "word_end": m.end()}
                heredocs.append(h)
                pending.append(h)
                c["in_word"] = False
                i = m.end()
                continue
            i = j
            continue
        if ch == "|":
            if cmd.startswith("||", i):
                sep(c, i, 2)
                i += 2
                continue
            width = 2 if cmd.startswith("|&", i) else 1
            f["piped"] = True
            separate(c, i + width)
            cont = True
            i += width
            continue
        if ch == "&":
            if cmd.startswith("&&", i):
                sep(c, i, 2)
                i += 2
            elif ps:  # PowerShell 的 & 是呼叫運算子
                word_start(c)
                i += 1
            elif cmd.startswith("&>", i):  # bash 的 &> 是重導向
                c["in_word"] = False
                i += 1
            else:
                sep(c, i, 1)
                i += 1
            continue
        if ch == ";":
            width = 2 if cmd.startswith(";;", i) else 1
            sep(c, i, width)
            i += width
            continue
        if ch in "<>":
            c["in_word"] = False
            i += 1
            while i < n and cmd[i] in "<>&|" and not cmd.startswith("<<", i) and cmd[i:i + 2] not in ("<(", ">("):
                i += 1
            continue
        if ch == "\n":
            if pending:
                if any(h["ctx"] is not c for h in pending):
                    # 外層的 heredoc 還沒讀內文就換行進了 $(…)：bash 5.2 先讀 $(…) 自己的 heredoc，舊版不一定（R2-D1）
                    res["complete"] = False
                    break
                pos = i + 1
                last_end = n
                for h in pending:
                    j = pos
                    while j <= n:
                        e = cmd.find("\n", j)
                        e = n if e < 0 else e
                        line = cmd[j:e]  # 照 bash 逐字比對：EOF\r 不是 EOF（R2-D1）
                        if (line.lstrip("\t") if h["strip_tabs"] else line) == h["delim"]:
                            h["body"], h["done"] = (pos, j), True
                            pos, last_end = e + 1, e
                            break
                        if e >= n:
                            break
                        j = e + 1
                    if not h["done"]:
                        h["body"] = (pos, n)
                        res["complete"] = False
                        break
                pending.clear()
                if not res["complete"] or last_end >= n:
                    i = n
                    break
                i = last_end  # 最後一個結束行的換行：照一般換行處理
            if cont:
                c["in_word"] = False
            else:
                sep(c, i, 1)
            i += 1
            continue
        if ch in " \t\r":
            c["in_word"] = False
            i += 1
            continue
        if not ps and not c["in_word"] and f["words"] == 0:
            m = _SH_BARE_WORD.match(cmd, i)
            end = m.end() if m else i
            if m and (end >= n or cmd[end] in _SH_WORD_END):
                w = m.group(0)
                if w in _SH_GROUP_OPEN:
                    push("kw", end, "group", i)
                    i = end
                    continue
                if w in _SH_GROUP_CLOSE and c["kind"] == "kw":
                    if not pop():
                        break
                    stack[-1]["in_word"] = False
                    i = end
                    continue
                if w in _SH_FRAME_RESET:
                    separate(c, end)
                    i = end
                    continue
        word_start(c)
        i += 1
    if pending or len(stack) > 1:
        res["complete"] = False
    stmts.append((stmt_start, n))
    return res


def _frame_head(cmd: str, start: int, end: int) -> str:
    toks = _strip_wrappers(_shell_tokens(cmd[start:end]))
    return _strip_exe_suffix(_exe_name(toks[0]))[0] if toks else ""


def _subst_consumer_ok(prefix: str) -> bool:
    """$(…)／`…` 的結果交給誰：只當參數值的外層指令（git、echo、export…）或變數賦值（MSG=$(cat <<'EOF' …)）才算資料；
    在指令位置（結果會被當指令執行）或交給 bash／eval／直譯器都不算。"""
    toks = _shell_tokens(prefix)
    rest = _strip_wrappers(toks)
    if rest:
        return _strip_exe_suffix(_exe_name(rest[0]))[0] in _SUBST_DATA_CONSUMERS
    return bool(toks) and not prefix[-1:].isspace() and bool(ENV_ASSIGN.fullmatch(toks[-1]))


def _heredoc_is_data(cmd: str, h: dict) -> bool:
    """只有「分隔字加了引號（<<'EOF'、<<"EOF"、<<\\EOF，內文不做 $(…)／`…` 命令替換）＋交給 cat／tee＋沒接 pipe 或 <()、>()
    ＋不在群組或控制結構裡＋外層 $(…) 只交給 git／echo／賦值這類不執行的指令」的 heredoc 內文才是純資料（R1 D1）。"""
    if not h["quoted"] or not h["done"]:
        return False
    f = h["frame"]
    if f["piped"] or f["procsub"] or _frame_head(cmd, f["start"], h["op"]) not in _HEREDOC_DATA_SINKS:
        return False
    while f["parent"] is not None:
        if f["link"] != "subst":
            return False
        p = f["parent"]
        if p["piped"] or p["procsub"] or not _subst_consumer_ok(cmd[p["start"]:f["sub_pos"]]):
            return False
        f = p
    return True


# _ps_parse_fails 只在這些字元組成的寫法裡下結論：PowerShell 對它們的斷詞我們有把握（沒有 ' ` # @ { } [ ] % & 與全形字元，
# 也就沒有單引號字串、跳脫、註解、here-string、script block、--% 停止解析與呼叫運算子）
_PS_SURE_WORD = _lazy_re(r"[A-Za-z0-9_.,/\\:=+~!?*^-]+")
_PS_SURE_VAR = _lazy_re(r"\$[A-Za-z0-9_:]+")
_PS_KEYWORDS = frozenset({
    "begin", "break", "catch", "class", "clean", "continue", "data", "define", "do", "dynamicparam", "else", "elseif",
    "end", "enum", "exit", "filter", "finally", "for", "foreach", "from", "function", "hidden", "if", "in",
    "inlinescript", "parallel", "param", "process", "return", "sequence", "static", "switch", "throw", "trap", "try",
    "until", "using", "var", "while", "workflow"})


def _ps_parse_fails(cmd: str) -> bool:
    """PowerShell 先把整段解析完才執行：指令後面接 < 會 RedirectionNotSupported、整段一行都不跑（pwsh 7.6、5.1 ParseInput 實測）。
    判斷錯了就會把 PowerShell 其實會跑的「heredoc 內文」剝掉、也不看 PowerShell 版本，所以只認很窄的一組寫法（R3-D1：
    $x=@'…'@ here-string、'a'# 註解、敘述開頭的 <（PowerShell 不報錯）都曾讓舊的判斷說錯）：從頭到那個 < 只有
    _PS_SURE_WORD 的字、空白、換行、; | && || > 與 "…"（裡面可有 $(…)），< 所在的敘述已經有指令名稱（英文字母開頭、
    不是關鍵字），而且 < 前面是空白。其餘一律回 False＝PowerShell 可能會跑，兩種規則都看。
    （_PS_SURE_WORD 等規則以 pwsh 7.6 與 Windows PowerShell 5.1 的 Parser.ParseInput 隨機差異比對驗證。）"""
    if "<" not in cmd:
        return False
    stack: list[dict] = [{"kind": "code", "cmd": False, "start": True}]  # cmd：這個敘述已經有指令名稱
    i, n = 0, len(cmd)
    while i < n:
        c = stack[-1]
        ch = cmd[i]
        if c["kind"] == "dq":
            if ch == '"':
                if cmd.startswith('""', i):  # "" 是字串裡的引號
                    i += 2
                    continue
                stack.pop()
            elif cmd.startswith("$(", i):
                stack.append({"kind": "code", "cmd": False, "start": True})
                i += 1
            elif ch == "`" or not ch.isascii() or cmd.startswith("${", i):
                return False
            i += 1
            continue
        if ch == "<":  # 緊貼前一個字的 <（a1<.、echo\<）是那個字的一部分，不是重導向
            return c["cmd"] and i > 0 and cmd[i - 1] in " \t" and not cmd.startswith("<#", i)
        if ch in " \t":
            i += 1
            continue
        if ch in "\r\n;" or cmd.startswith("&&", i) or cmd.startswith("||", i) or ch == "|":
            c["cmd"], c["start"] = False, True
            i += 2 if cmd.startswith(("&&", "||", "\r\n"), i) else 1
            continue
        if ch == ">":
            c["start"] = False
            i += 1
            continue
        if ch == '"':
            c["start"] = False
            stack.append({"kind": "dq"})
            i += 1
            continue
        if cmd.startswith("$(", i) or ch == "(":
            c["start"] = False
            stack.append({"kind": "code", "cmd": False, "start": True})
            i += 2 if ch == "$" else 1
            continue
        if ch == ")":
            if len(stack) < 2:
                return False
            stack.pop()
            i += 1
            continue
        if ch == "$":  # 變數：在敘述開頭就是運算式，不是指令
            m = _PS_SURE_VAR.match(cmd, i)
            if not m:
                return False
            c["start"] = False
            i = m.end()
            continue
        m = _PS_SURE_WORD.match(cmd, i)
        if not m:
            return False
        if c["start"]:
            w = m.group(0)
            if w[0].isalpha() and w.lower() not in _PS_KEYWORDS:
                c["cmd"] = True
            c["start"] = False
        i = m.end()
    return False


def _maybe_powershell(tool: str, shell: str | None) -> bool:
    """這個指令可能交給 PowerShell 跑：PowerShell 工具、確定是 PowerShell，或 shell 不明（Codex 在 Windows 上的
    shell 工具名一律是 Bash，實際用 pwsh 跑；R2-D1）。"""
    return tool == "PowerShell" or shell in (None, "ps")


def _strip_data_heredocs(cmd: str, tool: str = "Bash", shell: str | None = None) -> str:
    """拿掉「只是資料」的 heredoc 內文（`cat > f <<'EOF'`、`git commit -m "$(cat <<'EOF' … EOF)"` 寫提交訊息）：內文是寫進檔案的文字，
    不是要執行的指令。未加引號的分隔字（內文的 $(…) 會被執行）、接 shell／直譯器／資料庫用戶端、接 pipe（含 `\\` 續行到下一行的 pipe）
    或 <()、>() 的 heredoc 一律保留。PowerShell 沒有 heredoc，原樣回傳。
    shell 不明時（可能是 pwsh）只有在 PowerShell 會整段 ParserError 時才剝：否則 pwsh 會把「內文」當程式一行一行跑（R2-D1）。"""
    if tool == "PowerShell" or shell == "ps" or "<<" not in cmd:
        return cmd
    scan = _sh_scan(cmd)
    if not scan["complete"] or scan["procsub"]:
        return cmd
    if shell != "sh" and not _ps_parse_fails(cmd):
        return cmd
    out: list[str] = []
    last = 0
    for h in scan["heredocs"]:
        if _heredoc_is_data(cmd, h):
            s, e = h["body"]
            out.append(cmd[last:s])
            last = e
    out.append(cmd[last:])
    return "".join(out)


def _ps_view(cmd: str) -> str:
    """把指令照 PowerShell 規則改寫成「用 bash 規則切段、分詞也得到同樣結構」的字串（R2-D1）：
    雙引號裡反斜線是一般字元（換成 /，免得 "C:\\x\\" 的 \\" 被當跳脫、把後面的 ; Remove-Item 吞進字串）、反引號才是跳脫；
    全形引號、連字號換回 ASCII；<# … #> 與 # 註解拿掉；here-string 換成一個雙引號字串（@" … "@ 裡的 $( … ) 照樣是程式）。"""
    out: list[str] = []
    stack: list[dict] = [{"kind": "code", "depth": 0, "closer": False}]
    i, n = 0, len(cmd)
    while i < n:
        st = stack[-1]
        ch = cmd[i]
        if st["kind"] == "dq":
            end = st.get("end")
            if end is not None and i >= end:
                out.append('"')
                stack.pop()
                i = end + 3
                continue
            if ch == "`":
                nxt = cmd[i + 1:i + 2]
                out.append("'" if nxt in _PS_DQ or nxt == "'" else "_" if nxt in ("`", "\\") else nxt)
                i += 2
                continue
            if end is None and ch in _PS_DQ:
                if i + 1 < n and cmd[i + 1] in _PS_DQ:  # "" 是跳脫的引號
                    out.append("'")
                    i += 2
                    continue
                out.append('"')
                stack.pop()
                i += 1
                continue
            if cmd.startswith("$(", i):
                out.append("$(")
                stack.append({"kind": "code", "depth": 0, "closer": True})
                i += 2
                continue
            out.append("/" if ch == "\\" else "'" if ch in _PS_DQ or ch in _PS_SQ else ch)
            i += 1
            continue
        # 程式：跳脫掉的引號、#、括號是字面字元，換成 _，免得被 bash 規則當成開字串或註解；跳脫的 ; | & 照樣留著（多切一段只會多檢查）
        if ch == "`":
            nxt = cmd[i + 1:i + 2]
            # `-Pattern 是字串常數，不是參數：換成 '-'Pattern（分詞後一樣是 -Pattern，交給原生程式時照樣是旗標），
            # 但原文留下引號，Select-String 的參數解析才認得出它不是參數（R3-D2）
            out.append(" " if nxt in ("\n", "\r") else "'-'" if nxt == "-" or nxt in _PS_DASHES
                       else "_" if nxt in _PS_SQ or nxt in _PS_DQ or nxt in "#{}()`\\<>$" else nxt)
            i += 3 if cmd.startswith("\r\n", i + 1) else 2
            continue
        if cmd.startswith("<#", i):
            j = cmd.find("#>", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
            continue
        if ch == "#" and (i == 0 or cmd[i - 1] in " \t\r\n;|&({"):
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        m = _PS_HERE_OPEN.match(cmd, i)
        if m:
            closers = _PS_SQ if m.group(1) in _PS_SQ else _PS_DQ
            e = next((k for k in range(m.end() - 1, n - 1)
                      if cmd[k] == "\n" and cmd[k + 1] in closers and cmd.startswith("@", k + 2)), n)
            if m.group(1) in _PS_SQ:  # @' … '@ 全是字面
                body = cmd[m.end():e].replace("\\", "/").replace("`", "_").replace("$", "_")
                out.append('"' + "".join("'" if c in _PS_DQ else c for c in body) + '"')
                i = e + 3
            else:
                out.append('"')
                stack.append({"kind": "dq", "end": e})
                i = m.end()
            continue
        if ch in _PS_SQ:
            j = next((k for k in range(i + 1, n) if cmd[k] in _PS_SQ), n)
            out.append("'" + cmd[i + 1:j] + ("'" if j < n else ""))
            i = j + 1
            continue
        if ch in _PS_DQ:
            out.append('"')
            stack.append({"kind": "dq", "end": None})
            i += 1
            continue
        if cmd.startswith("--%", i) and (i + 3 >= n or cmd[i + 3] in " \t\r\n"):
            j = cmd.find("\n", i)
            j = n if j < 0 else j
            out.append(cmd[i:j])
            i = j
            continue
        if ch == "(":
            st["depth"] += 1
        elif ch == ")":
            if st["depth"] == 0 and st["closer"]:
                out.append(")")
                stack.pop()
                i += 1
                continue
            st["depth"] = max(0, st["depth"] - 1)
        out.append("-" if ch in _PS_DASHES else ch)
        i += 1
    return "".join(out)


def _sh_main_text(cmd: str, scan: dict) -> str:
    """bash 真正會當指令解析的部分：heredoc 內文與結束行換成空行、`<<分隔字` 換成 `< /dev/null`（還是從 stdin 讀）、
    引號外的 \\' \\" 與 $'…' 裡的跳脫換成 _。後面的切段器不懂 heredoc 與這些跳脫，會被結束行 A"B、內文的引號或 echo \\'
    帶歪、把之後真的會跑的指令當成字串（R2-D1）。scan 要是同一個 cmd 的完整掃描結果。"""
    n = len(cmd)
    edits: list[tuple[int, int, str]] = []
    for h in scan["heredocs"]:
        edits.append((h["op"], h["word_end"], "< /dev/null"))
        if h["body"]:
            s, e = h["body"]
            line_end = cmd.find("\n", e)
            edits.append((s, n if line_end < 0 else line_end, ""))
    edits += [(i, i + 2, "__") for i in scan["esc"]]
    edits += [(s, e, "'" + re.sub(r"\\.", "__", cmd[s + 2:e - 1]) + "'") for s, e in scan["ansi"]]
    out: list[str] = []
    last = 0
    for s, e, rep in sorted(edits):
        if s < last:
            continue
        out.append(cmd[last:s] + rep)
        last = e
    out.append(cmd[last:])
    return "".join(out)


def _command_views(cmd: str, tool: str, shell: str | None) -> list[tuple[str, bool]]:
    """第一級與第二級要看的版本：(指令, 是不是 _ps_view 改寫版)，任一個版本命中就算命中。
    一律看原文（bash 規則下剝掉資料 heredoc）；照 bash 規則掃得完整時加看 _sh_main_text（不會被 heredoc 與跳脫帶歪），
    掃不完整時改成每一行各自當一個指令再看一次；可能交給 PowerShell 跑而且 PowerShell 不會整段 ParserError 時，
    再加看 PowerShell 規則的改寫版（R2-D1）。改寫版跟原文一字不差時也要照 PowerShell 規則再看一次：
    Select-String -NotMatch '-Pattern' .env 照 bash 規則分詞會把引號拿掉（R3-D2）。"""
    base = _strip_data_heredocs(cmd, tool, shell)
    views = [(base, False)]
    if tool != "PowerShell" and shell != "ps":
        scan = _sh_scan(base)
        extra = [_sh_main_text(base, scan)] if scan["complete"] else base.splitlines()
        views += [(v, False) for v in extra if v.strip() and v != base]
    if _maybe_powershell(tool, shell) and (tool == "PowerShell" or shell == "ps" or not _ps_parse_fails(cmd)):
        pv = _ps_view(cmd)
        if (pv, True) not in views:
            views.append((pv, True))
    return views


def _trailing_marker(cmd: str, ps: bool) -> bool:
    scan = _sh_scan(cmd, ps=ps)
    if not scan["complete"] or not scan["comments"]:
        return False
    s, e = scan["comments"][-1]
    return not cmd[e:].strip() and bool(USER_CONFIRMED_RE.match(cmd, s, e))


def user_confirmed(tool: str, inp: dict, shell: str | None = None) -> bool:
    """`# omnikit:user-confirmed` 只認「引號外、heredoc 內文外、整個指令最後」那一個真註解；apply_patch 等非 shell 工具一律不認
    （patch 內文的註解不是確認，R1 D5）。shell 不明時 bash 或 PowerShell 規則任一個看得出是尾端註解就算
    （Codex 在 Windows 用 pwsh 跑 "C:\\old\\" # … 時，bash 規則會把 \\" 當跳脫；R2-D1）。"""
    if tool not in ("Bash", "PowerShell"):
        return False
    cmd = _command_text(inp)
    if "omnikit:user-confirmed" not in cmd:
        return False
    if tool == "PowerShell" or shell == "ps":
        modes = (True,)
    elif shell == "sh" or _ps_parse_fails(cmd):
        # PowerShell 會整段 ParserError（例如 cat <<'EOF'）就只可能是 bash 跑：照 bash 規則，heredoc 內文裡的標記不算
        modes = (False,)
    else:
        modes = (False, True)
    return any(_trailing_marker(cmd, ps) for ps in modes)


def _interp_inline(rest: list[str]) -> bool:
    """直譯器（python、node…）這次跑的是指令裡看得到的程式：-c／-e 內嵌（任何位置、可合併或黏著，前面有沒認得的值旗標也算；
    R2-D4）、`-` 或沒給腳本檔改從 stdin／heredoc／pipe 讀程式、或 python -m sqlite3 這類資料庫模組（R1 D4）。
    給了腳本檔就看不到內容，不猜；看起來不像腳本檔的位置參數（可能是認不得的旗標值）不算腳本檔，繼續往後看。"""
    if any(t in _INLINE_FLAGS or t.startswith(("--eval=", "--print=")) or _INLINE_SHORT.match(t) for t in rest):
        return True
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "-" or t.startswith("<"):
            return True
        if t == "-m":
            return i + 1 < len(rest) and _strip_exe_suffix(_exe_name(rest[i + 1]))[0] in _DB_CLIENTS
        if not t.startswith("-") and _SCRIPT_LIKE.fullmatch(t):
            return False
        i += 2 if t in _INTERP_VALUE_FLAGS else 1
    return True


def _runs_sql(stmt: str) -> bool:
    """這段敘述裡有沒有資料庫用戶端或跑內嵌程式的直譯器（敘述＝它的 pipe、$(…) 與 heredoc 內文）。"""
    for seg, _, _, _ in _split_shell_segments_spans(stmt):
        toks = [v for v, _, _ in _strip_wrappers_meta(_strip_control_prefix_meta(_shell_tokens_meta(seg)))]
        names = [_strip_exe_suffix(_exe_name(t))[0] for t in toks]
        for k, nm in enumerate(names):
            if nm in _DB_CLIENTS or (_INLINE_INTERP_RE.fullmatch(nm) and _interp_inline(toks[k + 1:])):
                return True
    return False


def _iter_brace_bodies(cmd: str, seg: str, seg_start: int) -> list[str]:
    """段落裡引號外每個頂層 { … } 區塊的內文：PowerShell 的 ForEach-Object { … }、% { … }、Where-Object、if／try 區塊，
    bash 的 { …; } 群組（R1 D3）。${var} 不算；區塊可能跨過 ; 或換行，所以從完整指令 cmd 取平衡括號。"""
    bodies: list[str] = []
    i, n = 0, len(seg)
    quote: str | None = None
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch in ("\\", "`") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "{" and not (i and seg[i - 1] == "$"):
            blk = _extract_balanced_braces(cmd, seg_start + i)
            if blk is None:
                break
            bodies.append(blk[0])
            i = blk[1] - seg_start + 1
            continue
        i += 1
    return bodies


def _rebuildable_target(raw: str) -> bool:
    """baseline 豁免：目標落在暫存目錄裡，或最後一層是可重建的快取／建置產物；含 `..` 一律不豁免。"""
    p = str(raw or "").strip().strip("\"'").replace("\\", "/")
    if not p or any(part == ".." for part in p.split("/")):
        return False
    # 裡面還有引號或 ; | & < > ` 換行：多半是分詞沒對準（PowerShell 的 "$env:TEMP\x\" ; Remove-Item … 被 bash 規則當成一個字），不豁免
    if re.search(r"[\"'`;|&<>\r\n‘’‚‛“”„]", p):
        return False
    low = p.lower()
    for pre in _TEMP_PREFIXES:
        if low.startswith(pre) and low[len(pre):].strip("/*"):
            return True
    m = re.search(r"(?:^|/)appdata/local/temp/", low)
    if m and low[m.end():].strip("/*"):  # 跟 /tmp 一樣：Temp/* 是整個暫存目錄，不豁免（R2 觀察 #3）
        return True
    trimmed = re.sub(r"(?:/\*{1,2})+$", "", p.rstrip("/"))
    last = trimmed.rsplit("/", 1)[-1]
    return last in REBUILDABLE_NAMES or last.endswith(".egg-info") or bool(re.fullmatch(r"\*?[\w.-]*\.py[co]", last))


def _ps_target_flag(flag: str) -> bool:
    """Remove-Item 的目標參數（不分大小寫、可縮寫）：-Path（-Pa、-Pat）、-LiteralPath（-L、-Li、-Lit…）與別名 -LP、-PSPath。"""
    name = flag.lower().lstrip("-")
    return (flag.startswith("-") and bool(name)
            and (name in ("lp", "pspath") or (len(name) >= 2 and "path".startswith(name)) or "literalpath".startswith(name)))


def _delete_targets(exe: str, args: list[str]) -> list[str]:
    targets: list[str] = []
    ps_family = exe in ("remove-item", "ri", "rd", "rmdir", "del", "erase")
    i, end = 0, False
    while i < len(args):
        a = args[i]
        low = a.lower()
        if not end:
            if a == "--":
                end = True
                i += 1
                continue
            flag, colon, inline = a.partition(":")
            if _ps_target_flag(flag):
                # -Path a, src／-Path:/tmp/x,src／-Pa:src：逗號陣列逐一拆開，不讓第一個暫存路徑把後面的目標一起豁免（R1 D3）
                if colon and inline:
                    vals, used = _take_ps_array([inline] + args[i + 1:], 0)
                    i += used
                else:
                    vals, i = _take_ps_array(args, i + 1)
                targets.extend(vals)
                continue
            if low in _PS_RM_VALUE_FLAGS:
                i += 2
                continue
            if a.startswith("-") and len(a) > 1:
                i += 1
                continue
            if exe in _CMD_SWITCH_EXES and _CMD_SWITCHES.fullmatch(a):
                i += 1
                continue
        targets.extend(x for x in a.split(",") if x) if ps_family else targets.append(a)
        i += 1
    return targets


_CMD_SWITCHES = _lazy_re(r"(?:/[A-Za-z](?::[^/\s]*)?)+")  # cmd.exe 開關可連寫：/s /q、/s/q、/f/q/a:h


def _is_recursive_flag(exe: str, tok: str) -> bool:
    if tok == "--recursive":
        return True
    flag, colon, val = tok.partition(":")
    if _PS_RECURSE.fullmatch(flag):  # -r、-Recurse、-Recurse:$true；-Recurse:$false 不算
        return not colon or val.strip().lower() not in ("$false", "false", "0", "$null")
    if exe in _CMD_SWITCH_EXES and _CMD_SWITCHES.fullmatch(tok):  # rd /s/q、rmdir /S /Q、del /s
        return any(p[:1].lower() == "s" for p in tok.split("/") if p)
    return bool(_RM_SHORT.fullmatch(tok)) and ("r" in tok or "R" in tok)


def _find_exempt(args: list[str]) -> bool:
    """find 的 baseline 豁免：只用 -name／-iname 篩出可重建產物、篩選都寫在刪除動作之前、沒有 ! -not -o -or , 這類會反轉或擴大
    範圍的運算子，而且 -exec rm 只刪 {}（R1 D3：find . ! -name '*.pyc' -delete 會刪掉其他所有檔）。"""
    norm = [a[1:] if a in ("\\!", "\\(", "\\)", "\\;") else a for a in args]
    if {"!", "-not", "-o", "-or", ","} & set(norm):
        return False
    actions = [k for k, a in enumerate(norm) if a in ("-delete", "-exec", "-execdir", "-ok", "-okdir")]
    names = [k for k, a in enumerate(norm) if a in ("-name", "-iname")]
    if not names or not actions or max(names) > min(actions):
        return False
    if not all(k + 1 < len(norm) and _rebuildable_target(norm[k + 1]) for k in names):
        return False
    for k in actions:
        if norm[k] == "-delete":
            continue
        for a in norm[k + 2:]:  # norm[k + 1] 是 rm 本身
            if a in (";", "+", "\\"):
                break
            if a not in ("{}", "{", "}") and not a.startswith("-"):
                return False
    return True


def _plain_dir_target(raw: str, cwd: str | None) -> bool:
    """PowerShell 的 rd／rmdir（Remove-Item 別名）沒帶 -Recurse：目標看起來是目錄名（沒有萬用字元、變數、副檔名），
    而且不是現有的檔案，才當成只刪空目錄（有內容的目錄沒有 -Recurse 時 Remove-Item 不會刪）。"""
    p = str(raw or "").strip().strip("\"'")
    if not p or re.search(r"[*?\[\]$`{}]", p):
        return False
    name = re.split(r"[/\\]", p.rstrip("/\\"))[-1]
    if "." in name.lstrip("."):
        return False
    try:
        return not (Path(cwd) if cwd else Path.cwd()).joinpath(p).is_file()
    except (OSError, ValueError):
        return False


def _delete_hit(exe: str, args: list[str], dynamic: bool, shell: str | None = None, cwd: str | None = None):
    """刪檔／刪目錄：目標全是可重建產物或暫存就放行。bash 的 rmdir 與 cmd.exe 的 rd 沒帶遞迴只刪空目錄（baseline 豁免
    0-byte 空資料夾）；PowerShell 的 rd／rmdir 是 Remove-Item 的別名，會直接刪檔（R2-D3），只有目標像目錄名才放行。"""
    recursive = any(_is_recursive_flag(exe, a) for a in args if a != "--")
    targets = _delete_targets(exe, args)
    shown = "、".join(targets[:3]) if targets else "（目標由前一段指令或 $(...) 決定）"
    if exe in ("rmdir", "rd") and not recursive:
        if shell in ("sh", "cmd"):
            return None
        if not dynamic and all(_plain_dir_target(t, cwd) for t in targets):
            return None
        return "delete-file", f"{exe} {shown}（PowerShell 的 {exe} 是 Remove-Item，會直接刪檔）"
    if not targets and not dynamic:
        return None
    if targets and not dynamic and all(_rebuildable_target(t) for t in targets):
        return None
    return ("delete-dir" if recursive or exe in ("rd", "rmdir") else "delete-file", f"{exe} {shown}")


# git 子指令會吃值的短旗標（同一串剩下的字或下一個參數就是值）與長旗標：-e*.png、-ono-ci 裡的 n 是值，不是 --dry-run（R2-D3）
_GIT_SHORT_VALUE = {"clean": "e", "push": "o", "branch": "u"}
_GIT_LONG_VALUE = {
    "clean": frozenset({"--exclude"}),
    "push": frozenset({"--repo", "--receive-pack", "--exec", "--push-option", "--recurse-submodules"}),
    "branch": frozenset({"--set-upstream-to", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at",
                         "--format", "--sort"}),
    "reset": frozenset({"--pathspec-from-file", "--unified", "--inter-hunk-context"}),
}
# 這幾個子指令的完整長旗標（git 2.55 `git <子指令> --git-completion-helper-all`）：git 接受沒有歧義的縮寫（--excl＝--exclude、
# --push-opt＝--push-option），要照同一份清單判斷縮寫指的是誰、吃不吃值（R3-D3）
def _git_long_set(names: str) -> frozenset[str]:
    return frozenset("--" + n for n in names.split())


_GIT_LONG_OPTS = {
    "clean": _git_long_set("quiet dry-run force interactive exclude no-quiet no-dry-run no-force no-interactive"),
    "push": _git_long_set(
        "verbose quiet repo all branches mirror delete tags dry-run porcelain force force-with-lease force-if-includes "
        "recurse-submodules thin receive-pack exec set-upstream progress prune no-verify follow-tags signed atomic "
        "push-option ipv4 ipv6 verify no-verbose no-quiet no-repo no-all no-branches no-mirror no-delete no-tags "
        "no-dry-run no-porcelain no-force no-force-with-lease no-force-if-includes no-recurse-submodules no-thin "
        "no-receive-pack no-exec no-set-upstream no-progress no-prune no-follow-tags no-signed no-atomic no-push-option"),
    "branch": _git_long_set(
        "verbose quiet track set-upstream set-upstream-to unset-upstream color remotes contains no-contains with without "
        "abbrev all delete move omit-empty copy list show-current create-reflog edit-description force merged no-merged "
        "column sort points-at ignore-case recurse-submodules format no-verbose no-quiet no-track no-set-upstream "
        "no-set-upstream-to no-unset-upstream no-color no-abbrev no-delete no-move no-omit-empty no-copy no-list "
        "no-show-current no-create-reflog no-edit-description no-force no-column no-sort no-points-at no-ignore-case "
        "no-recurse-submodules no-format"),
    "reset": _git_long_set(
        "quiet no-refresh mixed soft hard merge keep recurse-submodules patch auto-advance unified inter-hunk-context "
        "intent-to-add pathspec-from-file pathspec-file-nul stdin refresh no-quiet no-recurse-submodules no-patch "
        "no-auto-advance no-intent-to-add no-pathspec-from-file no-pathspec-file-nul no-stdin"),
}
_GIT_MAX_UNSURE = 8  # 吃不吃值不確定的長旗標超過這麼多個就不逐一展開，改成不信任 dry-run


def _git_resolve_long(sub: str | None, name: str) -> tuple[str, bool | None]:
    """長旗標（不含 =值）→ (正式名稱, 吃不吃下一個參數)。完全相同或唯一縮寫照 git 的清單解析；
    清單裡認不得、有歧義（git 2.55 會報錯，但別的版本選項可能不同）或子指令沒有清單時回 (原樣, None)＝兩種讀法都要看。"""
    known = _GIT_LONG_OPTS.get(sub or "")
    lv = _GIT_LONG_VALUE.get(sub or "", frozenset())
    if known is None:
        return name, (True if name in lv else None)
    if name in known:
        return name, name in lv
    cands = [o for o in known if o.startswith(name)]
    if len(cands) == 1:
        return cands[0], cands[0] in lv
    return name, None


def _git_opt_variants(sub: str | None, rest: list[str]) -> tuple[list[list[str]], bool]:
    """照 git parse-options 依序拆出旗標的所有可能讀法：短旗標串拆成一個個 -x（遇到吃值的字母，剩下的字或下一個參數是值）；
    長旗標去掉 =值、縮寫換成正式名稱。吃不吃值不確定的長旗標，吃與不吃兩種讀法都列（R3-D3：只照「不吃」讀，
    git clean --excl -n -fd 的 -n 會被當成 dry-run；只照「吃」讀，後面的 -f 會被吃掉）。
    回傳 (各讀法的旗標清單, dry-run 可不可信)：不確定的太多不展開時只列「都不吃」一種，dry-run 不可信。"""
    sv = _GIT_SHORT_VALUE.get(sub or "", "")
    unsure = sum(1 for t in rest if t.startswith("--") and "=" not in t and t != "--"
                 and _git_resolve_long(sub, t)[1] is None)
    expand = unsure <= _GIT_MAX_UNSURE
    out: list[list[str]] = []

    def walk(i: int, opts: list[str]) -> None:
        opts = list(opts)
        while i < len(rest):
            t = rest[i]
            if t == "--":
                break
            if t.startswith("--"):
                name, eq, _ = t.partition("=")
                full, eats = _git_resolve_long(sub, name)
                opts.append(full)
                if eq:
                    i += 1
                elif eats is None:
                    if expand and i + 1 < len(rest):
                        walk(i + 2, opts)  # 另一種讀法：吃掉下一個參數
                    i += 1
                else:
                    i += 2 if eats else 1
                continue
            if t.startswith("-") and len(t) > 1:
                for k in range(1, len(t)):
                    opts.append("-" + t[k])
                    if t[k] in sv:
                        i += 1 if k == len(t) - 1 else 0
                        break
            i += 1
        out.append(opts)

    walk(0, [])
    return out, expand


def _git_long(opt: str, full: str, min_len: int = 3) -> bool:
    """git 接受沒有歧義的長旗標縮寫（--har＝--hard、--for＝--force；R2-D3）。寧可多認：有歧義的縮寫 git 會直接報錯。"""
    return len(opt) >= min_len and full.startswith(opt)


def _git_dry(opts: list[str]) -> bool:
    dry = False
    for o in opts:  # 後寫的蓋前面的：-n --no-dry-run 還是會真的執行
        if o == "-n" or _git_long(o, "--dry-run", 5):
            dry = True
        elif _git_long(o, "--no-dry-run", 6):
            dry = False
    return dry


def _git_destructive(args: list[str]):
    """git 指令的每一種旗標讀法（見 _git_opt_variants）任一種是破壞性的就算。"""
    sub, rest, glob = _subcommand(args)
    variants, dry_ok = _git_opt_variants(sub, rest)
    for opts in variants:
        hit = _git_destructive_opts(sub, rest, glob, opts if dry_ok else [o for o in opts if not _git_dry([o])])
        if hit:
            return hit
    return None


def _git_destructive_opts(sub: str | None, rest: list[str], glob: list[str], opts: list[str]):
    force = any(o == "-f" or _git_long(o, "--force") for o in opts)
    if sub == "reset" and any(_git_long(o, "--hard") for o in opts):
        return "git-reset-hard", "git reset --hard 會丟掉還沒 commit 的修改"
    if sub == "clean":
        # git -c clean.requireForce=false clean -d 不用 -f 就會刪
        no_require = any("clean.requireforce" in g.lower().replace(" ", "") for g in glob)
        if not _git_dry(opts) and (force or no_require):
            return "git-clean", "git clean -f 會刪掉沒追蹤的檔案（可能含未備份的新檔）"
    if sub == "push":
        if _git_dry(opts):
            return None
        if (any(o == "-d" or _git_long(o, "--delete", 4) or _git_long(o, "--prune", 4) for o in opts)
                or any(t.startswith(":") and len(t) > 1 for t in rest)):
            return "branch-delete", "git push --delete／--prune 會刪掉遠端分支"
        if (force or any(_git_long(o, full, 8) for o in opts for full in ("--force-with-lease", "--force-if-includes"))
                or any(_git_long(o, "--mirror", 4) for o in opts) or any(t.startswith("+") and len(t) > 1 for t in rest)):
            return "git-force-push", "git push -f／--force 會覆寫遠端歷史"
    if sub == "branch" and ("-D" in opts or (force and any(o == "-d" or _git_long(o, "--delete", 4) for o in opts))):
        return "branch-delete", "git branch -D 會強制刪掉分支（不檢查有沒有合併）"
    if sub == "worktree" and rest[:1] == ["remove"] and force:
        return "delete-dir", "git worktree remove --force 會連同未 commit 的修改刪掉 worktree"
    return None


_NESTED_SHELL = {"bash": ("Bash", "sh"), "powershell": ("PowerShell", "ps"), "cmd": ("Bash", "cmd")}


def _exec_destructive(toks: list[str], tool: str, shell: str | None, cwd: str | None, depth: int):
    """xargs、find -exec 交出去執行的指令：巢狀 shell（sh -c '…'、pwsh -c '…'）看內層，其他照一般指令看（R2 觀察 #2）。"""
    if not toks or depth >= 3:
        return None
    import shlex
    text = shlex.join(toks)
    nested = _extract_nested_shell(text, text, 0)
    if nested is not None:
        n_tool, n_shell = _NESTED_SHELL[nested[0]]
        return destructive_reason(n_tool, {"command": nested[1]}, depth + 1, shell=n_shell, cwd=cwd)
    return _segment_destructive(toks, True, tool, shell, cwd, depth + 1)


def _find_exec_cmds(args: list[str]) -> list[list[str]]:
    cmds: list[list[str]] = []
    k = 0
    while k < len(args):
        if args[k] in ("-exec", "-execdir", "-ok", "-okdir"):
            j = k + 1
            while j < len(args) and args[j] not in (";", "\\;", "+"):
                j += 1
            cmds.append(args[k + 1:j])
            k = j
        k += 1
    return cmds


def _segment_destructive(toks: list[str], dynamic: bool, tool: str = "Bash", shell: str | None = None,
                         cwd: str | None = None, depth: int = 0):
    if not toks:
        return None
    exe = _strip_exe_suffix(_exe_name(toks[0].lstrip("&") or toks[0]))[0]
    args = toks[1:]
    if exe == "git":
        return _git_destructive(args)
    if exe in _DELETE_EXES:
        return _delete_hit(exe, args, dynamic, shell, cwd)
    if exe == "xargs":
        # xargs 後面接的整段指令（git branch -D、git worktree remove --force、sh -c '…'）照樣看；選項的值多看一次也無妨
        for k, t in enumerate(args):
            if not t.startswith("-"):
                hit = _exec_destructive(args[k:], tool, shell, cwd, depth)
                if hit:
                    return hit
        return None
    if exe == "find" and ("-delete" in args or any(_exec_destructive(c, tool, shell, cwd, depth)
                                                  for c in _find_exec_cmds(args))):
        if _find_exempt(args):
            return None
        return "delete-dir", "find … -delete／-exec 會批次刪檔"
    if exe == "dropdb" or (exe == "mysqladmin" and "drop" in [a.lower() for a in args]):
        return "sql-drop", f"{exe} 會刪掉整個資料庫"
    low = [t.lower() for t in toks]
    for k, t in enumerate(low):
        if t == "prisma" and low[k + 1:k + 3] == ["migrate", "reset"]:
            return "sql-drop", "prisma migrate reset 會清空並重建資料庫"
        if t == "prisma" and low[k + 1:k + 3] == ["db", "push"] and ({"--force-reset", "--accept-data-loss"} & set(low)):
            return "sql-schema", "prisma db push --force-reset／--accept-data-loss 會丟資料改 schema"
        if t in ("db:drop", "db:reset"):
            return "sql-drop", f"{t} 會刪掉資料庫"
        if t.endswith("manage.py") and low[k + 1:k + 2] == ["flush"]:
            return "sql-truncate", "manage.py flush 會清空所有資料表"
    return None


def destructive_reason(tool: str, inp: dict, _depth: int = 0, shell: str | None = None, cwd: str | None = None):
    """回傳 (類別 key, 說明) 或 None。Bash／PowerShell 逐段看主指令（含 bash -c、pwsh -Command、eval／iex 巢狀與 { … } 區塊，
    例如 ForEach-Object { … }）；Codex 的 apply_patch 看 `*** Delete File:`。SQL 只在「有資料庫用戶端或跑內嵌程式的直譯器」的那段
    敘述（連同它的 pipe、$(…) 與 heredoc 內文）裡比對，不拿別段的提交訊息或字串來比（R1 D4、觀察 #5）。
    shell＝"sh"／"ps"／"cmd"／None（不明）：可能交給 PowerShell 跑時，bash 與 PowerShell 兩種規則的版本都看（R2-D1）。"""
    if tool == "apply_patch":
        for m in _PATCH_FILE_RE.finditer(_command_text(inp)):
            if m.group(1) == "Delete" and not _rebuildable_target(m.group(2)):
                return "delete-file", f"apply_patch 刪除 {m.group(2).strip()}"
        return None
    if tool not in ("Bash", "PowerShell"):
        return None
    seen: set[tuple[str, bool]] = set()
    for view, is_psview in _command_views(_command_text(inp), tool, shell):
        key = (view, tool == "PowerShell" and not is_psview)  # 第二級只有這個會影響讀法，一樣的不重看
        if key in seen:
            continue
        seen.add(key)
        hit = _destructive_in(view, tool, shell, cwd, _depth, is_psview)
        if hit:
            return hit
    return None


def _python_delete_view(cmd: str, shell: str | None) -> str:
    """只消去確定屬於 Python AST 的 del 關鍵字。保留 SQL、內嵌命令、結束行後的 shell 與未加引號的展開。"""
    if "<<" not in cmd or "del" not in cmd or (shell != "sh" and not _ps_parse_fails(cmd)):
        return cmd
    scan = _sh_scan(cmd)
    if not scan["complete"]:
        return cmd
    import ast
    lines = cmd.split("\n")
    for h in scan["heredocs"]:
        frame = h["frame"]
        if not (h["done"] and h["quoted"] and frame["parent"] is None
                and re.fullmatch(_PY_HEAD + r"(?:\s+-)?", cmd[frame["start"]:h["op"]].strip())):
            continue
        start, end = h["body"]
        body = cmd[start:end]
        if "\r" in body.replace("\r\n", ""):  # Python 視單一 CR 為換行，shell 不會
            continue
        try:
            tree = ast.parse(body)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        base = cmd.count("\n", 0, start)
        for node in ast.walk(tree):
            if isinstance(node, ast.Delete):
                row = base + node.lineno - 1
                raw = lines[row].encode()
                col = node.col_offset
                if raw[col:col + 3] == b"del":
                    lines[row] = (raw[:col] + b"___" + raw[col + 3:]).decode()
    return "\n".join(lines)


def _destructive_in(cmd: str, tool: str, shell: str | None, cwd: str | None, depth: int, is_psview: bool):
    if tool == "Bash" and not is_psview and shell != "ps":
        cmd = _python_delete_view(cmd, shell)
    spans = _split_shell_segments_spans(cmd)
    ops = [op for _, op, _, _ in spans]
    idx = 0
    while idx < len(spans):
        seg, op, seg_start, _ = spans[idx]
        meta = _strip_wrappers_meta(_strip_control_prefix_meta(_shell_tokens_meta(seg)))
        toks = [v for v, _, _ in meta]
        if depth < 3:
            nested = _extract_nested_shell(cmd, seg, seg_start)
            inner = ([(nested[1], *_NESTED_SHELL[nested[0]])] if nested is not None
                     else [(b, tool, shell) for b in _iter_brace_bodies(cmd, seg, seg_start)])
            head = _strip_exe_suffix(_exe_name(toks[0]))[0] if toks else ""
            if head in _EVAL_EXES:  # eval "rm -rf src"、iex 'Remove-Item …'
                body = " ".join(t for t in toks[1:] if not _PS_CMD_FLAG_RE.fullmatch(t))
                inner.append((body, *(("PowerShell", "ps") if head != "eval" else (tool, shell))))
            for body, n_tool, n_shell in inner:
                hit = destructive_reason(n_tool, {"command": body}, depth + 1, shell=n_shell, cwd=cwd)
                if hit:
                    return hit
        dynamic = op in ("$(", "`") or (idx > 0 and ops[idx - 1] in ("|", "|&"))
        hit = _segment_destructive(toks, dynamic, tool, shell, cwd, depth)
        if hit:
            return hit
        idx += 1
    scan = _sh_scan(cmd, ps=(tool == "PowerShell" and not is_psview))
    if depth < 3:
        # 沒被剝掉的 heredoc 內文（會被 shell、eval、直譯器執行）單獨再看一次：包在 "$(…)" 裡時切段不會照換行切開
        for h in scan["heredocs"]:
            s, e = h["body"] or (0, 0)
            hit = destructive_reason(tool, {"command": cmd[s:e]}, depth + 1, shell=shell, cwd=cwd) if e > s else None
            if hit:
                return hit
    for s, e in scan["stmts"]:
        stmt = cmd[s:e]
        if stmt.strip() and _runs_sql(stmt):
            for kind, rx in _SQL_RULES:
                m = rx.search(stmt)
                if m:
                    return kind, f"SQL「{' '.join(m.group(0).split())[:40]}」"
    return None


def hook_platform(raw: dict, agy: bool, env) -> str:
    """誰呼叫這支 hook：決定第二級能不能用原生確認框。只有確定是 Claude Code 才回 ask；認不出來一律當不支援（deny），
    因為 Codex 收到 ask 會把 hook 判失敗並照樣執行工具（fail-open），猜錯的代價不對稱。
    Codex 的環境變數 CODEX_THREAD_ID／CODEX_SANDBOX 當輔助訊號（t3_watch.py 也用 CODEX_THREAD_ID 認 Codex）：
    就算是在 Codex 裡開的 Claude Code 帶到這兩個變數，結果也只是往安全的 deny 偏。"""
    if agy:
        return "antigravity"
    if (any(k in raw for k in ("turn_id", "model", "rollout_path"))
            or str(raw.get("provider") or "").lower() == "codex" or raw.get("tool_name") == "apply_patch"
            or env.get("CODEX_THREAD_ID") or env.get("CODEX_SANDBOX")):
        return "codex"
    if any(k in raw for k in ("prompt_id", "effort", "scratchpad_dir")) or env.get("CLAUDE_PROJECT_DIR"):
        return "claude"
    return "unknown"


# 會改變護欄判定的環境變數：doctor 實跑 hook 自測前要拿掉，不然在 Codex 對話裡跑 doctor，Claude 方言會被當成 Codex
# 改回 deny；設了 OMNIKIT_DESTRUCTIVE_GUARD=off 的人跑 doctor，第二級自測也會全紅（R2-D5）
HOOK_ROUTING_ENV = frozenset({"OMNIKIT_HARNESS", "OMNIKIT_DESTRUCTIVE_GUARD", "OMNIKIT_PIPE_GUARD", "OMNIKIT_LINT_RELAX",
                              "CLAUDE_PROJECT_DIR"})
HOOK_ROUTING_ENV_PREFIXES = ("CODEX_",)


def hook_selftest_env(environ) -> dict:
    """拿掉 HOOK_ROUTING_ENV 與 CODEX_* 的環境變數副本（Windows 的環境變數名稱不分大小寫）。"""
    return {k: v for k, v in environ.items()
            if k.upper() not in HOOK_ROUTING_ENV and not k.upper().startswith(HOOK_ROUTING_ENV_PREFIXES)}


def hook_shell(tool: str, platform: str) -> str | None:
    """shell 工具實際交給誰跑：Claude Code 的 Bash 一定是 bash（Windows 上是 Git Bash）；Windows 上的 Antigravity 用
    PowerShell；Windows 上的 Codex 與認不出的呼叫者不確定（Codex 預設用 pwsh -Command，工具名卻一律是 Bash），回 None 兩種都看。"""
    if tool == "PowerShell":
        return "ps"
    if platform == "claude" or os.name != "nt":
        return "sh"
    return "ps" if platform == "antigravity" else None


def confirm_decision(kind: str, detail: str, platform: str, agy: bool) -> dict:
    n, label = DESTRUCTIVE_KINDS[kind]
    head = f"安全底線「先確認才做」第 {n} 類「{label}」：{detail}。"
    if platform == "claude":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                       "permissionDecisionReason": f"OmniKit 護欄（要你點頭）：{head}確認目標無誤再允許。"
                                       "被拒或沒有人能按時，agent 要先向使用者列出目標與影響，等使用者明確同意。"}}
    return deny(f"（需使用者點頭確認）{head}這個 CLI 的 hook 沒有可靠的原生確認框，所以先擋下。"
                "請停下來向使用者列出要動的目標、影響與能不能復原；使用者明確同意後，在同一個指令最後加上註解 "
                "`# omnikit:user-confirmed` 再送一次（不要自己認定同意；apply_patch 刪檔改用 shell 刪並加這個註解）。", agy)


# ---------- 3. 門禁設定不准偷關 ----------

LINT_CONFIG = _lazy_re(
    r"(?i)(?:^|[/\\])(?:pyproject\.toml|ruff\.toml|\.ruff\.toml|setup\.cfg|tox\.ini|\.flake8|mypy\.ini|\.mypy\.ini|pyrightconfig\.json"
    r"|\.eslintrc(?:\.\w+)?|eslint\.config\.\w+|\.stylelintrc(?:\.\w+)?|stylelint\.config\.\w+|biome\.jsonc?|\.oxlintrc\.json"
    r"|\.pre-commit-config\.ya?ml|prek\.toml|lefthook\.ya?ml|\.importlinter|knip\.jsonc?|\.knip\.jsonc?)$")
RELAX_TOKENS = _lazy_re(
    r"(?i)\b(?:ignore|extend-ignore|per-file-ignores|ignorePatterns|ignores|disable|disabled|skip|exclude|extend-exclude|off|"
    r"reportGeneralTypeIssues|typeCheckingMode)\b|[\"']off[\"']|=\s*[\"']?off|# *noqa|eslint-disable|stylelint-disable|"
    r"\bstages:\s*\[\s*manual\s*\]")
RULE_CODE = _lazy_re(r"\b[A-Z]{1,4}\d{2,4}\b|[\"'][@\w/-]+[\"']\s*:\s*(?:[\"']off[\"']|0)")


def _relax_count(old: str, new: str) -> int:
    """新增的放寬項目數：新內容比舊內容多出來的 ignore／disable 類關鍵字，加上新增的規則代碼（在 ignore 區附近）。"""
    def score(text):
        n = 0
        for line in (text or "").splitlines():
            if RELAX_TOKENS.search(line):
                n += 1 + max(0, len(RULE_CODE.findall(line)) - 1)
            elif RULE_CODE.search(line) and re.search(r"(?i)ignore|disable|off", line):
                n += len(RULE_CODE.findall(line))
        return n
    return max(0, score(new) - score(old))


def lint_relax(tool: str, inp: dict):
    """(新增的放寬數, 檔名)；不是門禁設定檔就 (0, None)。"""
    p = inp.get("file_path") or ""
    if not LINT_CONFIG.search(p):
        return 0, None
    if tool == "Edit":
        n = _relax_count(inp.get("old_string"), inp.get("new_string"))
    elif tool == "MultiEdit":
        n = sum(_relax_count(e.get("old_string"), e.get("new_string")) for e in inp.get("edits") or [] if isinstance(e, dict))
    elif tool == "Write":
        try:
            old = Path(p).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            old = ""
        n = _relax_count(old, inp.get("content"))
    else:
        return 0, None
    return n, Path(p).name


# ---------- ruff ----------
# shutil、subprocess、hashlib、tempfile 只在改 .py（ruff）、記錄改過的檔案或自我測試時才用到，
# 用到時才匯入：每次工具呼叫都會啟動這支，PreToolUse 放行的路徑少匯入這幾個約省 30 ms（見 hook_bench.py）

def ruff_exe():
    import shutil
    return os.environ.get("OMNIKIT_RUFF") or shutil.which("ruff")


def run_ruff(path: str, runner=None):
    """回傳 ruff 的錯誤輸出（沒有錯誤、沒裝或失敗都回 None）。"""
    import subprocess
    exe = ruff_exe()
    if not exe and runner is None:
        return None
    cmd = [exe or "ruff", "check", "--output-format", "concise", "--no-fix", "--quiet", path]
    try:
        if runner is not None:
            rc, out = runner(cmd)
        else:
            r = subprocess.run(cmd, capture_output=True, timeout=RUFF_TIMEOUT, cwd=str(Path(path).parent) or None, check=False)
            rc, out = r.returncode, (r.stdout or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if rc == 1 and out.strip():
        return out.strip()[:MAX_FEEDBACK]
    return None  # 0 沒問題；2 以上是 ruff 自己的錯誤（設定壞了），不怪 agent


def issue_keys(out):
    """ruff concise 輸出 → 不含行號的問題鍵（規則代碼＋訊息），用來比對「這次新增的」問題。"""
    keys = []
    for line in (out or "").splitlines():
        m = re.match(r"^.*?:\d+:\d+:\s*(.+)$", line.strip())
        if m:
            keys.append(re.sub(r"\s*\[\*\]\s*", " ", m.group(1)).strip())
    return keys


def new_issues(out, baseline):
    """只留比改之前多出來的問題（同一種問題出現次數變多才算）；舊債不怪這次的修改。"""
    if not out:
        return None
    left = Counter(baseline or [])
    kept = []
    for line in out.splitlines():
        k = issue_keys(line)
        if not k:
            continue
        if left[k[0]] > 0:
            left[k[0]] -= 1
            continue
        kept.append(line)
    return "\n".join(kept) if kept else None


STOP_GUARD_TTL_SEC = 600  # 同 session Stop 阻斷後 10 分鐘內再次收尾必放行，防平台未傳 continuationActive 造成無限迴圈
_SCRATCH_SEGMENT_PAIRS = (
    (".t3", "scratch"),
    ("antigravity-acp", "brain"),
    (".omnikit", "tmp"),
)


def _norm_abs_path(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(raw.strip())))
    except OSError:
        return os.path.normcase(os.path.abspath(raw.strip()))


def _is_scratch_path(raw: str) -> bool:
    """判斷是否位於代理一次性草稿／暫存區（.t3/scratch、antigravity-acp/brain、.omnikit/tmp）。"""
    if not isinstance(raw, str) or not raw.strip():
        return False
    for cand in (raw.strip(), _norm_abs_path(raw) or ""):
        if not cand:
            continue
        parts = tuple(p.lower() for p in Path(cand).parts)
        for a, b in _SCRATCH_SEGMENT_PAIRS:
            for i in range(len(parts) - 1):
                if parts[i] == a and parts[i + 1] == b:
                    return True
    return False


def _git_root_for(base: Path) -> Path | None:
    cur = base
    for _ in range(12):
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _resolve_tool_path(raw: str, cwd: str = "", workspace_paths: list[str] | None = None) -> str:
    """將工具路徑相對於 payload 的 cwd／workspacePaths 解析；已為絕對路徑時保留原樣。"""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    s = raw.strip()
    p = Path(s)
    if p.is_absolute():
        return s
    bases: list[str] = []
    if isinstance(cwd, str) and cwd.strip():
        bases.append(cwd.strip())
    for wp in workspace_paths or ():
        if isinstance(wp, str) and wp.strip():
            bases.append(wp.strip())
    if bases:
        try:
            return str((Path(bases[0]) / p).resolve())
        except OSError:
            return os.path.abspath(os.path.join(bases[0], s))
    return s


def _should_track_py(
    path: str,
    cwd: str = "",
    workspace_paths: list[str] | None = None,
    *,
    require_git_when_no_roots: bool = False,
) -> bool:
    """僅針對專案工作區內的 .py/.pyi 追蹤並跑 ruff；repo 外部與一次性 scratch 草稿腳本一律略過。"""
    resolved = _resolve_tool_path(path, cwd, workspace_paths)
    if not resolved or not re.search(r"\.pyi?$", resolved, re.IGNORECASE):
        return False
    if _is_scratch_path(resolved):
        return False
    roots: list[str] = []
    if isinstance(cwd, str) and cwd.strip():
        roots.append(cwd.strip())
    for wp in workspace_paths or ():
        if isinstance(wp, str) and wp.strip():
            roots.append(wp.strip())
    norm_file = _norm_abs_path(resolved)
    if not norm_file:
        return False
    if not roots:
        if require_git_when_no_roots:
            return _git_root_for(Path(norm_file).parent) is not None
        # 向後相容既有單元測試（注入假 runner 且未傳 cwd／workspacePaths／.git）
        return True
    allowed_roots: list[str] = []
    for r in roots:
        nr = _norm_abs_path(r)
        if nr:
            allowed_roots.append(nr)
            gr = _git_root_for(Path(nr))
            if gr is not None:
                ngr = _norm_abs_path(str(gr))
                if ngr:
                    allowed_roots.append(ngr)
    for root in allowed_roots:
        try:
            if os.path.commonpath([norm_file, root]) == root:
                return True
        except ValueError:
            continue  # Windows 跨磁碟機（如 C: vs D:）視為在工作區外
    return False


_STOP_LOCK_GUARD = _thread.allocate_lock()  # 與 threading.Lock() 同一種鎖，省掉 import threading
_STOP_SESSION_LOCKS: dict[str, _thread.LockType] = {}


def _stop_guard_file(sid: str, env=None) -> Path:
    import hashlib
    h = hashlib.sha256((sid or "nosession").encode("utf-8")).hexdigest()[:16]
    raw = (env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")) if env is not None else None
    base = Path(raw) if raw else state_dir()
    return base / "harness" / f"stop-guard-{h}.json"


@_lazy_contextmanager
def _stop_guard_lock(f: Path):
    """保護同 session Stop once-guard 的讀改寫臨界區（同時防同行程多執行緒與跨行程並發）。"""
    key = os.path.normcase(os.path.abspath(str(f)))
    with _STOP_LOCK_GUARD:
        tlock = _STOP_SESSION_LOCKS.setdefault(key, _thread.allocate_lock())
    lock_file = f.with_suffix(".lock")
    with tlock:
        can_fs_lock = True
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            can_fs_lock = False
        acquired_fd: int | None = None
        if can_fs_lock:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    acquired_fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    break
                except FileExistsError:
                    try:
                        if time.time() - lock_file.stat().st_mtime > 5.0:
                            lock_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    time.sleep(0.01)
                except OSError:
                    break
        try:
            yield
        finally:
            if acquired_fd is not None:
                try:
                    os.close(acquired_fd)
                except OSError:
                    pass
                try:
                    lock_file.unlink(missing_ok=True)
                except OSError:
                    pass


def _transcript_user_turns(transcript_path: str) -> int | None:
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    p = Path(transcript_path.strip())
    if not p.is_file():
        return None
    try:
        count = 0
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                if '"role": "user"' in s or '"role":"user"' in s or '"type": "user"' in s or '"type":"user"' in s:
                    count += 1
        return count
    except OSError:
        return None


def _read_stop_gates_unlocked(f: Path) -> dict[str, dict]:
    if not f.is_file():
        return {}
    try:
        doc = json.loads(f.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    gates = doc.get("gates")
    if isinstance(gates, dict):
        return {str(k): v for k, v in gates.items() if isinstance(v, dict)}
    return {}


def _write_stop_gates_unlocked(f: Path, gates: dict[str, dict]) -> None:
    if not gates:
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".tmp.{os.getpid()}.{_thread.get_ident()}")
        tmp.write_text(json.dumps({"gates": gates}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:
        pass


def _gate_entry_active(entry: dict | None, now_ts: float, cur_turns: int | None) -> bool:
    if not isinstance(entry, dict) or not entry.get("blocked"):
        return False
    prev_ts = entry.get("ts")
    if isinstance(prev_ts, (int, float)) and (now_ts - float(prev_ts)) > STOP_GUARD_TTL_SEC:
        return False
    prev_turns = entry.get("user_turns")
    return not (isinstance(prev_turns, int) and isinstance(cur_turns, int) and cur_turns > prev_turns)


def _gate_gen(entry: dict | None) -> int:
    if isinstance(entry, dict) and isinstance(entry.get("gen"), int):
        return int(entry["gen"])
    return 0


def _clear_stop_guard(sid: str, env=None) -> None:
    if not sid:
        return
    f = _stop_guard_file(sid, env)
    if not f.is_file():
        return
    with _stop_guard_lock(f):
        _write_stop_gates_unlocked(f, {})


def _clear_stop_gate(sid: str, gate: str, env=None, *, expected_gen: int | None = None) -> None:
    if not sid:
        return
    f = _stop_guard_file(sid, env)
    if not f.is_file():
        return
    with _stop_guard_lock(f):
        gates = _read_stop_gates_unlocked(f)
        entry = gates.get(gate)
        if expected_gen is not None and _gate_gen(entry) != expected_gen:
            return
        if isinstance(entry, dict) and entry.get("blocked"):
            gates[gate] = {"blocked": False, "gen": _gate_gen(entry) + 1, "ts": time.time()}
            _write_stop_gates_unlocked(f, gates)


def _begin_stop_gate(sid: str, gate: str, transcript_path: str = "", env=None) -> tuple[bool, int]:
    """進入指定護欄（gate）前原子讀取狀態並回傳 (是否跳過本次攔截, 進場世代號)。
    若上一次已阻擋且未跨回合／未逾時，就地將 blocked 轉 False 並遞增 gen（保留世代以擋住交疊落後的慢呼叫）。"""
    if not sid:
        return False, 0
    f = _stop_guard_file(sid, env)
    cur_turns = _transcript_user_turns(transcript_path)
    now_ts = time.time()
    with _stop_guard_lock(f):
        gates = _read_stop_gates_unlocked(f)
        entry = gates.get(gate)
        gen = _gate_gen(entry)
        if _gate_entry_active(entry, now_ts, cur_turns):
            rec: dict[str, object] = {"blocked": False, "gen": gen + 1, "ts": now_ts}
            if isinstance(cur_turns, int):
                rec["user_turns"] = cur_turns
            gates[gate] = rec
            _write_stop_gates_unlocked(f, gates)
            return True, gen + 1
        return False, gen


def _claim_stop_gate(
    sid: str, gate: str, transcript_path: str = "", env=None, *, expected_gen: int | None = None
) -> bool:
    """原子仲裁本輪是否由本次呼叫阻擋該 gate：必須目前未阻擋且世代號未變動（防交疊並發慢呼叫於重試放行後重複阻擋）。"""
    if not sid:
        return True
    f = _stop_guard_file(sid, env)
    cur_turns = _transcript_user_turns(transcript_path)
    now_ts = time.time()
    with _stop_guard_lock(f):
        gates = _read_stop_gates_unlocked(f)
        entry = gates.get(gate)
        cur_gen = _gate_gen(entry)
        if _gate_entry_active(entry, now_ts, cur_turns):
            return False
        if expected_gen is not None and cur_gen != expected_gen:
            return False
        rec: dict[str, object] = {"blocked": True, "gen": cur_gen + 1, "ts": now_ts}
        if isinstance(cur_turns, int):
            rec["user_turns"] = cur_turns
        gates[gate] = rec
        _write_stop_gates_unlocked(f, gates)
        return True


def _session_file(sid: str, env=None) -> Path:
    import hashlib
    h = hashlib.sha256((sid or "nosession").encode("utf-8")).hexdigest()[:16]
    raw = (env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")) if env is not None else None
    base = Path(raw) if raw else state_dir()
    return base / "harness" / f"edited-{h}.json"


def _load_session(sid: str, env=None) -> dict:
    try:
        cur = json.loads(_session_file(sid, env).read_text(encoding="utf-8-sig"))
        return cur if isinstance(cur, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_session(sid: str, doc: dict, env=None):
    f = _session_file(sid, env)
    if len(doc) > 50:
        doc = dict(list(doc.items())[-50:])
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def remember_baseline(sid: str, path: str, runner=None, env=None):
    """改 .py 之前記下這個檔案原本就有的 ruff 問題（同一段對話只記第一次）。"""
    doc = _load_session(sid, env)
    if path in doc:
        return
    doc[path] = {"baseline": issue_keys(run_ruff(path, runner)) if Path(path).is_file() else []}
    _save_session(sid, doc, env)


def remember_edit(sid: str, path: str, env=None):
    doc = _load_session(sid, env)
    if path not in doc:
        doc[path] = {"baseline": []}
        _save_session(sid, doc, env)


def edited_files(sid: str, env=None) -> dict:
    return {p: (v.get("baseline") if isinstance(v, dict) else []) for p, v in _load_session(sid, env).items()}


# ---------- hook 本身 ----------

def deny(reason: str, agy: bool = False) -> dict:
    msg = f"OmniKit 護欄：{reason}"
    if agy:
        return {"decision": "deny", "reason": msg}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": msg}}


AGY_TOOLS = {"run_command": "Bash", "write_file": "Write", "edit_file": "Edit", "read_file": "Read",
             "view_file": "Read", "grep_search": "Grep"}
AGY_ARGS = {"command": ("command", "commandLine", "CommandLine", "cmd"),
            "file_path": ("file_path", "filePath", "path", "Path", "TargetFile", "targetFile", "AbsolutePath", "absolutePath"),
            "content": ("content", "Content", "CodeContent", "codeContent", "fileContent"),
            "old_string": ("old_string", "oldString", "Target", "target", "TargetContent", "targetContent"),
            "new_string": ("new_string", "newString", "Replacement", "replacement", "ReplacementContent", "replacementContent"),
            "path": ("path", "Path", "SearchPath", "searchPath", "directory", "Directory"),
            "glob": ("glob", "Glob", "Includes", "includes")}


def normalize(data: dict):
    """Claude Code／Codex 的 snake_case（hook_event_name、tool_name、tool_input）原樣用；
    Antigravity 的 camelCase（hookEventName、toolCall.name、toolCall.args、continuationActive）換成同一個形狀。
    回傳 (data, 是不是 Antigravity)。同時相容 Antigravity 真實大寫鍵名 Path/Content/Target/Replacement/Edits。"""
    if not isinstance(data, dict) or ("toolCall" not in data and "hookEventName" not in data):
        return data, False
    call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    inp = {}
    for key, names in AGY_ARGS.items():
        for n in names:
            if isinstance(args.get(n), str):
                inp[key] = args[n]
                break
    raw_edits = args.get("Edits") if isinstance(args.get("Edits"), list) else args.get("edits")
    name = call.get("name") or ""
    mapped_tool = AGY_TOOLS.get(name, name)
    # T3 的模型與檔位是結構化欄位，不能只保留 AGY_ARGS 的字串。
    for key in ("target", "modelSelection", "threads", "name", "arguments"):
        if key in args:
            inp[key] = args[key]
    if isinstance(raw_edits, list) and raw_edits:
        norm_edits = []
        for item in raw_edits:
            if not isinstance(item, dict):
                continue
            old_v = next((item[k] for k in ("old_string", "oldString", "Target", "target", "TargetContent", "targetContent")
                          if isinstance(item.get(k), str)), "")
            new_v = next((item[k] for k in ("new_string", "newString", "Replacement", "replacement", "ReplacementContent", "replacementContent")
                          if isinstance(item.get(k), str)), "")
            norm_edits.append({"old_string": old_v, "new_string": new_v})
        if norm_edits:
            inp["edits"] = norm_edits
            if mapped_tool == "Edit" and "old_string" not in inp and "new_string" not in inp:
                mapped_tool = "MultiEdit"
    ws = data.get("workspacePaths") if isinstance(data.get("workspacePaths"), list) else []
    ws_clean = [str(x) for x in ws if isinstance(x, str) and x.strip()]
    out = {"hook_event_name": data.get("hookEventName") or "", "tool_name": mapped_tool,
           "tool_input": inp, "session_id": data.get("sessionId") or data.get("conversationId") or "",
           "cwd": data.get("cwd") or (ws_clean[0] if ws_clean else ""),
           "workspace_paths": ws_clean,
           "transcript_path": data.get("transcriptPath") or "",
           "stop_hook_active": bool(
               data.get("continuationActive") or data.get("stopHookActive") or data.get("stop_hook_active")
           ),
           "stop_hook_active_explicit": any(
               k in data for k in ("continuationActive", "stopHookActive", "stop_hook_active")
           )}
    return out, True


def _gemini_requires_effort(model, levels) -> bool:
    """T3 可把檔位寫入模型尾碼，或顯式傳 thought_level。互相矛盾時不猜覆蓋順序。"""
    if not isinstance(model, str) or not model.lower().startswith("gemini-"):
        return False
    suffix = model.lower().rsplit("-", 1)[-1]
    if suffix in ("low", "medium", "high", "xhigh", "minimal"):
        levels = [*levels, suffix]
    return not levels or levels[0] not in ("high", "xhigh") or any(v != levels[0] for v in levels)


def _gemini_target_blocked(target) -> bool:
    if not isinstance(target, dict):
        return False
    opts = target.get("options")
    levels = []
    if isinstance(opts, dict) and "thought_level" in opts:
        levels.append(opts["thought_level"])
    elif isinstance(opts, list):
        levels = [o.get("value") for o in opts if isinstance(o, dict) and o.get("id") == "thought_level"]
    return _gemini_requires_effort(target.get("model"), levels)


def _gemini_command_blocked(cmd: str, depth: int = 0, tool: str = "Bash", shell: str | None = None) -> bool:
    if depth > 6 or "t3" not in cmd.lower():
        return False
    # 只合併掃描器確認的續行。註解末尾與 Windows 路徑不可吞掉下一條指令。
    ps_only = tool == "PowerShell" or shell == "ps"
    modes = (True,) if ps_only else (False, True) if shell is None else (False,)
    def join_lines(text, offsets, base=0):
        if not offsets:
            return text
        return re.sub(r"[\\\x60]\r?\n", lambda m: "" if base + m.start() in offsets else m.group(), text)

    joins = set()
    for ps in modes:
        scan = _sh_scan(cmd, ps=ps)
        offsets = set(scan["continuations"])
        if len(modes) > 1 and offsets:
            # 不明外殼的行末路徑可能也是 Bash 續行，兩種解讀都檢查。
            joined = join_lines(cmd, offsets)
            if _gemini_in_view(_ps_view(joined) if ps else joined, depth):
                return True
        joins.update(pos for pos in offsets if len(modes) == 1 or not pos or cmd[pos - 1].isspace())
        # 掃描器已列出每個 $() 範圍，連雙引號裡的管線也要獨立切段。
        for start, end in scan["substitutions"]:
            body = join_lines(cmd[start:end], offsets, start)
            if _gemini_in_view(_ps_view(body) if ps else body, depth + 1):
                return True
    cmd = join_lines(cmd, joins)
    if "gemini-" not in cmd.lower():
        return False
    if tool == "PowerShell" or shell == "ps":
        return _gemini_in_view(_ps_view(cmd), depth)
    views = dict.fromkeys(v for v, _ in _command_views(cmd, tool, shell))
    return any(_gemini_in_view(view, depth) for view in views)


def _gemini_in_view(cmd: str, depth: int) -> bool:
    if depth > 6 or "t3" not in cmd.lower() or "gemini-" not in cmd.lower():
        return False
    for seg, _, start, _ in _split_shell_segments_spans(cmd):
        # 區塊可跨過管線、分號和換行，必須用原指令的括號位置還原。
        if any(_gemini_in_view(body, depth + 1) for body in _iter_brace_bodies(cmd, seg, start)):
            return True
        nested = _extract_nested_shell(cmd, seg, start)
        if nested and _gemini_command_blocked(nested[1], depth + 1, *_NESTED_SHELL[nested[0]]):
            return True
        meta = _strip_wrappers_meta(_strip_control_prefix_meta(_shell_tokens_meta(seg)))
        toks = [v for v, _, _ in meta]
        if not toks or _strip_exe_suffix(_exe_name(toks[0].lstrip("&")))[0] != "t3":
            continue
        args = iter(toks[1:])

        def next_command(args):
            for arg in args:
                flag = arg.partition("=")[0]
                if flag in ("--no-browser", "--lan", "--tailscale-serve", "--log-websocket-events",
                            "--log-ws-events", "--auto-bootstrap-project-from-cwd"):
                    continue
                if flag not in ("--log-level", "--base-dir", "--port", "--host", "--mode", "--dev-url",
                                "--bootstrap-fd", "--tailscale-serve-port"):
                    return arg
                if "=" not in arg:
                    next(args, None)
            return None

        if next_command(args) != "thread" or next_command(args) not in ("start", "configure"):
            continue
        models, levels = [], []
        for arg in args:
            if arg == "--":
                break
            flag, eq, value = arg.partition("=")
            if flag not in ("--model", "--option", "--title", "--provider", "--base-dir",
                            "--worktree", "--branch", "--output-schema", "--log-level"):
                continue
            if not eq:
                value = next(args, "")
            if flag == "--model":
                models.append(value)
            elif flag == "--option" and value.partition("=")[0] == "thought_level":
                levels.append(value.partition("=")[2])
        if any(_gemini_requires_effort(m, levels) for m in models):
            return True
    return False


def _dispatch_tool_name(raw: str) -> str:
    return re.sub(r"^mcp_t3(?:[-_]code(?:_direct)?)?_", "", raw.rsplit("__", 1)[-1])


def _starts_delegation(tool: str, inp: dict, shell: str | None) -> bool:
    """只攔新增子任務。交接開主線、讀取既有任務、記帳和收尾仍可執行。"""
    name = _dispatch_tool_name(tool)
    if name == "tool_call":
        name = _dispatch_tool_name(str(inp.get("name") or ""))
    if name in {"delegate_task", "spawn_agent", "invoke_subagent", "create_threads", "Agent", "Task"}:
        return True
    if tool not in ("Bash", "PowerShell", "exec_command"):
        return False
    cmd = str(inp.get("cmd") or "") if tool == "exec_command" else _command_text(inp)
    return _tracked_brief(cmd, tool, shell)


def _is_cmd_outer_redir_tail(tail: str, start: int = 0, fail_at: set[int] | None = None) -> bool:
    """線性掃描確認 tail[start:] 是否全由 cmd.exe／sh 外層重導向與空白組成，避免正規式回溯與平方級重掃。"""
    i, n = start, len(tail)
    seen: list[int] = []

    def fail() -> bool:
        if fail_at is not None:
            fail_at.update(seen)
        return False

    while i < n:
        raw_i = i
        while i < n and tail[i].isspace():
            i += 1
        if i >= n:
            return True
        if fail_at is not None:
            if raw_i in fail_at or i in fail_at:
                return fail()
            seen.append(raw_i)
            seen.append(i)
        j = i
        while j < n and tail[j].isdigit():
            j += 1
        if j < n and tail[j] in ("<", ">"):
            op = tail[j]
            j += 1
            if op == ">" and j < n and tail[j] == ">":
                j += 1
            if j < n and tail[j] == "&":
                k = j + 1
                if k < n and tail[k].isdigit():
                    while k < n and tail[k].isdigit():
                        k += 1
                    if k < n and not tail[k].isspace() and tail[k] not in ("<", ">"):
                        return fail()
                    i = k
                    continue
                if k < n and tail[k] == "-":
                    k += 1
                    if k < n and not tail[k].isspace() and tail[k] not in ("<", ">"):
                        return fail()
                    i = k
                    continue
                if op == "<" or j > i + 1:
                    return fail()
                j += 1  # sh 無數字 fd 簡寫 >&file
        elif j == i and tail[i:i + 2] == "&>":
            j = i + 2
            if j < n and tail[j] == ">":
                j += 1
        else:
            return fail()
        while j < n and tail[j].isspace():
            j += 1
        if j >= n:
            return fail()
        # 支援同一重導向路徑內相鄰的引號段與未引號段（如 <"engine\scripts"\harness_hooks.py）。
        k = j
        while k < n and not tail[k].isspace() and tail[k] not in "&|<>":
            if tail[k] == '"':
                close_q = tail.find('"', k + 1)
                if close_q == -1:
                    return fail()
                k = close_q + 1
            else:
                k += 1
        if k == j:
            return fail()
        i = k
    return True


def _unwrap_cmd_inner(inner: str) -> str:
    """僅解開 cmd /c 外層真正包覆整個命令段的一對引號，避免誤剝參數或重導向引號。"""
    if not inner.startswith('"'):
        return inner
    first_end = inner.find('"', 1)
    if first_end == -1:
        return inner
    fail_at: set[int] = set()
    # 形狀 1（含 E4）：首對引號後緊接純外層重導向（含 >>、2>"NUL"）即剝除，避免重導向檔名干擾。
    # 外層包裝內的跳脫引號不應改變參數配對。遇到疑似重導向參數，
    # 掃描其後所有參數間的分隔符，避免把派工鏈吞入混合檔名。
    quotes = [m.start() for m in re.finditer('"', inner)]
    ambiguous = set()
    last_chain = -1
    for pos in range(len(quotes) - 2, 0, -1):
        left, right = quotes[pos], quotes[pos + 1]
        chunk = inner[left + 1:right]
        # 檔名內的 & 或後續 2>&1 也可能造成歧義。完整 --track 後的
        # 引號仍是候選，由尾綴掃描判斷，避免把檔名黏回參數。
        if (last_chain > right and not inner.endswith("--track", 0, left)
                and (left != first_end or inner[left - 1].isspace()
                     or inner[left - 1] in ":=,\\")
                and re.match(r"(?:\d*[<>]|&>)", chunk.lstrip())):
            ambiguous.add(left)
        if re.search(r"[&|]", chunk):
            last_chain = right
    if ambiguous and ('^"' in inner or '\\"' in inner):
        # 從左側找第一個能完整解析重導向尾綴的外框結尾。倒序會先
        # 命中檔名的尾引號（空尾綴），把檔名黏到最後一個命令參數。
        in_arg = False
        parts: list[str] = []
        cursor = 1
        for end in quotes[1:]:
            # 引號內的 ^ 是字面字元（如 "HEAD^"），不能吃掉參數的右引號。
            # 引號外才將奇數個 ^ 的最後一個與字面引號一起換成空格。
            prev = inner[end - 1]
            if prev == "\\" or (prev == "^" and not in_arg):
                start = end
                while start and inner[start - 1] == prev:
                    start -= 1
                if (end - start) % 2:
                    if prev == "^":
                        parts.extend((inner[cursor:end - 1], " "))
                        cursor = end + 1
                    continue
            if not in_arg and end not in ambiguous and _is_cmd_outer_redir_tail(inner, end + 1, fail_at):
                return "".join(parts) + inner[cursor:end]
            in_arg = not in_arg
    if first_end not in ambiguous and _is_cmd_outer_redir_tail(inner, first_end + 1, fail_at):
        return inner[1:first_end]
    # 形狀 2（F3／E3）：首對引號後接空白與其他參數（如 "uv" run ... --task "docs" 2>&1），保留原引號。
    if inner[1] != '"' and first_end + 1 < len(inner) and inner[first_end + 1].isspace() and first_end not in ambiguous:
        return inner
    if inner[1] == '"' and (len(inner) <= 2 or inner[2].isspace() or inner[2] in "<>&|"):
        return inner
    # 形狀 3（F2／B1／B2／B3）：外層引號包覆內層含引號指令；遇首個合法外層重導向尾綴即停。
    # 首個候選已判定，從第一個內引號之後繼續。
    in_q = True
    for i in range(first_end + 1, len(inner)):
        if inner[i] != '"':
            continue
        if not in_q and i not in ambiguous and _is_cmd_outer_redir_tail(inner, i + 1, fail_at):
            return inner[1:i]
        in_q = not in_q
    return inner


def _tracked_brief(cmd: str, tool: str, shell: str | None, depth: int = 0) -> bool:
    if depth > 6 or "--track" not in cmd or "brief" not in cmd:
        return False
    views = dict.fromkeys(v for v, _ in _command_views(cmd, tool, shell))
    # cmd 的字面引號可能在進入巢狀解析前就讓外層錯切，保留原始與解跳脫兩種視圖。
    if '^"' in cmd and re.search(r"(?i)\bcmd(?:\.exe)?\b", cmd):
        views[re.sub(r'(?<!\^)\^"', " ", cmd)] = None
    for view in views:
        for seg, _, start, _ in _split_shell_segments_spans(view, dispatch=True):
            nested = _extract_nested_shell(view, seg, start)
            if nested:
                kind, inner = nested[:2]
                if kind == "cmd":
                    inner = _unwrap_cmd_inner(inner)
                if _tracked_brief(inner, *_NESTED_SHELL[kind], depth + 1):
                    return True
            meta = _strip_wrappers_meta(_strip_control_prefix_meta(_shell_tokens_meta(seg)))
            words = [v for v, _, _ in meta]
            if not words or not any(w == "--track" or re.match(r"--track(?:\d*[<>]|&>)", w) for w in words):
                continue
            exe = _strip_exe_suffix(_exe_name(words[0].lstrip("&")))[0]
            if exe not in ("uv", "py", "dispatch.py", "run.py") and not re.fullmatch(r"python(?:3(?:[.]\d+)?)?", exe):
                continue
            for idx, word in enumerate(words[:-1]):
                path = word.replace(chr(92), "/").lower()
                if words[idx + 1] == "brief" and (
                    path.rsplit("/", 1)[-1] == "dispatch.py" or path.endswith("omnikit-dispatch/scripts/run.py")
                    or path in ("run.py", "scripts/run.py", "./scripts/run.py")
                ):
                    return True
    return False


def gemini_dispatch_blocked(tool: str, inp: dict, shell: str | None = None) -> bool:
    """只檢查實際派工參數，不從任務說明或其他工具輸入猜測檔位。"""
    name = _dispatch_tool_name(tool)
    if name == "tool_call" and isinstance(inp.get("arguments"), dict):
        name, inp = _dispatch_tool_name(str(inp.get("name") or "")), inp["arguments"]
    if name == "delegate_task":
        return _gemini_target_blocked(inp.get("target"))
    if name in ("t3_thread_launch", "t3_thread_configure"):
        return _gemini_target_blocked(inp.get("modelSelection"))
    if name == "create_threads" and isinstance(inp.get("threads"), list):
        return any(_gemini_target_blocked(t.get("target")) for t in inp["threads"] if isinstance(t, dict))
    if name == "exec_command":
        return _gemini_command_blocked(str(inp.get("cmd") or ""))
    if tool in ("Bash", "PowerShell"):
        return _gemini_command_blocked(_command_text(inp), tool=tool, shell=shell)
    return False


def handle(data: dict, runner=None, env=None):
    """回傳要印的 JSON（dict）或 None（放行、不印）。
    Antigravity 的 PostToolUse 只收空 JSON {}、不能把文字注入給模型：照樣記下改過的 .py，ruff 的問題留到 Stop 再擋。"""
    env = os.environ if env is None else env
    raw_data = data if isinstance(data, dict) else {}
    data, agy = normalize(data)
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else ""
    ws_paths = data.get("workspace_paths") if isinstance(data.get("workspace_paths"), list) else []
    if agy and data.get("hook_event_name") == "PostToolUse":
        tool, inp = data["tool_name"], data["tool_input"]
        path = _resolve_tool_path(inp.get("file_path") or "", cwd, ws_paths)
        if tool in ("Edit", "Write", "MultiEdit") and _should_track_py(path, cwd, ws_paths) and Path(path).is_file():
            remember_edit(data.get("session_id") or "", path, env)
        return {}
    event = data.get("hook_event_name") or ""
    tool = data.get("tool_name") or ""
    inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}

    if event == "PreToolUse":
        sid = data.get("session_id") or ""
        platform = hook_platform(raw_data, agy, env)
        shell = hook_shell(tool, platform)
        if gemini_dispatch_blocked(tool, inp, shell):
            record_tripwire("gemini-effort", sid, agy, env)
            return deny("Gemini 派工須明確指定 thought_level 為 high 或 xhigh，並與模型尾碼一致。", agy)
        if tool in ("Bash", "PowerShell"):
            why = bypass_reason(_command_text(inp))
            if why:
                record_tripwire("git-bypass", sid, agy, env)
                return deny(f"{why}。請修好讓檢查通過，不要繞過；真的要跳過請使用者自己下指令。", agy)
            guard = str(env.get("OMNIKIT_PIPE_GUARD", "")).lower()
            why = None if guard == "allow" or guard in OFF else pipe_mask_reason(
                _command_text(inp), "powershell" if tool == "PowerShell" else "bash")
            if why:
                record_tripwire("pipe-mask", sid, agy, env)
                return deny(f"{why}（假綠燈）。請改成：Bash 先 `set -o pipefail`（或之後印 ${{PIPESTATUS[0]}}）、"
                            "把輸出寫檔再讀（pytest > out.txt 2>&1; tail out.txt）、或用測試框架原生的精簡旗標"
                            "（pytest -q --tb=short、vitest --reporter=dot）。使用者明確要放行時，請他設 OMNIKIT_PIPE_GUARD=allow。", agy)
        why = secret_read_reason(tool, inp, cwd=cwd or None, shell=shell, env=env)
        if why:
            record_tripwire("secret-read", sid, agy, env)
            return deny(why + "。範例檔（.env.example 等）可以讀。", agy)
        guard_d = str(env.get("OMNIKIT_DESTRUCTIVE_GUARD", "")).lower()
        hit = None if guard_d == "allow" or guard_d in OFF else destructive_reason(tool, inp, shell=shell, cwd=cwd or None)
        if hit:
            kind, detail = hit
            if platform == "claude":
                record_tripwire(f"destructive-ask:{kind}", sid, agy, env)
                return confirm_decision(kind, detail, platform, agy)
            if user_confirmed(tool, inp, shell=shell):
                record_tripwire(f"destructive-confirmed:{kind}", sid, agy, env)
            else:
                record_tripwire(f"destructive-deny:{kind}", sid, agy, env)
                return confirm_decision(kind, detail, platform, agy)
        if tool in ("Edit", "Write", "MultiEdit"):
            fp = _resolve_tool_path(inp.get("file_path") or "", cwd, ws_paths)
            if (
                _should_track_py(fp, cwd, ws_paths, require_git_when_no_roots=(runner is None))
                and (runner is not None or ruff_exe())
            ):
                remember_baseline(sid, fp, runner, env)
            n, name = lint_relax(tool, inp)
            if n >= RELAX_BLOCK_AT and str(env.get("OMNIKIT_LINT_RELAX", "")).lower() != "allow":
                record_tripwire("lint-relax", sid, agy, env)
                return deny(f"這次修改在 {name} 一次新增 {n} 個 ignore／disable／skip 類項目，看起來是在關掉門禁規則。"
                            "請改程式碼讓檢查通過；使用者明確要放寬時，請他設 OMNIKIT_LINT_RELAX=allow。", agy)
        if sid and _starts_delegation(tool, inp, shell):
            try:
                import anti_rot
                allowed, _ = anti_rot.passes_blind_gate_for_compact(raw_data, env=env)
                doc = anti_rot.sync_anchors_from_payload(raw_data, env=env) if allowed else None
                if doc and anti_rot.evaluate_waterline(doc["metrics"]) == "red":
                    record_tripwire("handoff-red-dispatch", sid, agy, env)
                    return deny(anti_rot.waterline_notice(doc["metrics"], agent=platform), agy)
            except Exception as exc:  # noqa: BLE001
                record_hook_error("harness_hooks:handoff_red", exc, env)
        # 跟第二級用同一套判定（hook_platform）：Codex 的 PreToolUse 只認 deny 或空輸出，不能注入 additionalContext
        is_codex_payload = platform == "codex"
        has_handoff_meta = bool(
            raw_data.get("providerInstanceId")
            or raw_data.get("provider_instance_id")
            or str(raw_data.get("previousRunStatus") or raw_data.get("prev_run_status") or "").lower() in ("failed", "interrupted")
        )
        if not is_codex_payload and (data.get("transcript_path") or has_handoff_meta):
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import anti_rot
                recovery = anti_rot.probe_pretool_recovery(raw_data, env=env)
                if recovery:
                    if agy and recovery.startswith("【紅燈"):
                        rule_tag = "agy-waterline-red"
                    else:
                        rule_tag = "agy-compaction-pretool" if agy else "handoff-pretool-recovery"
                    record_tripwire(rule_tag, sid, agy, env)
                    if agy:
                        return {"decision": "allow", "reason": recovery}
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": recovery}}
            except Exception as exc:  # noqa: BLE001
                record_hook_error("harness_hooks:pretool_antirot", exc, env)
        return {"decision": "allow"} if agy else None

    if event == "PostToolUse":
        if tool not in ("Edit", "Write", "MultiEdit"):
            return None
        path = _resolve_tool_path(inp.get("file_path") or "", cwd, ws_paths)
        n, name = lint_relax(tool, inp) if tool != "Write" else (0, None)
        if n:
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
                    f"OmniKit 護欄提醒：剛在 {name} 新增 {n} 個 ignore／disable 類項目。確定是使用者要的嗎？不是的話改回來、改修程式碼。"}}
        if not _should_track_py(path, cwd, ws_paths, require_git_when_no_roots=(runner is None)) or not Path(path).is_file():
            return None
        sid = data.get("session_id") or ""
        remember_edit(sid, path, env)
        out = new_issues(run_ruff(path, runner), edited_files(sid, env).get(path))
        if out:
            return {"decision": "block", "reason": f"OmniKit 護欄：ruff 在 {Path(path).name} 找到問題，請當場修好：\n{out}"}
        return None

    if event == "Stop":
        sid = data.get("session_id") or ""
        tr_path = data.get("transcript_path") or ""
        explicit_flag = (
            bool(data.get("stop_hook_active_explicit"))
            if agy
            else ("stop_hook_active" in raw_data)
        )
        if data.get("stop_hook_active"):
            _clear_stop_guard(sid, env)
            return {} if agy else None  # 已經擋過一次、agent 重新收尾了：放行，不無限迴圈
        if explicit_flag:
            # 平台明確回傳 stop_hook_active=False（新一輪收尾）：清掉舊 guard，完整執行全部護欄
            _clear_stop_guard(sid, env)
        use_once_guard = not explicit_flag

        ed_map = edited_files(sid, env)
        skip_ruff, ruff_gen = (
            _begin_stop_gate(sid, "ruff", tr_path, env) if use_once_guard else (False, 0)
        )
        if not skip_ruff:
            problems = []
            for p, base in ed_map.items():
                rp = _resolve_tool_path(p, cwd, ws_paths)
                if (
                    _should_track_py(rp, cwd, ws_paths, require_git_when_no_roots=(runner is None))
                    and Path(rp).is_file()
                ):
                    out = new_issues(run_ruff(rp, runner), base)
                    if out:
                        problems.append(out)
            if problems:
                if (not use_once_guard) or _claim_stop_gate(sid, "ruff", tr_path, env, expected_gen=ruff_gen):
                    text = "\n".join(problems)[:MAX_FEEDBACK]
                    reason_msg = f"OmniKit 護欄：這段對話改過的 Python 檔還有 ruff 錯誤，修好再收尾（只擋這一次）：\n{text}"
                    return {"decision": "continue" if agy else "block", "reason": reason_msg}
            else:
                _clear_stop_gate(sid, "ruff", env, expected_gen=ruff_gen if use_once_guard else None)

        # TAX-06 / PC-HIST-025：Stop 輸出金鑰遮罩檢查（絕不因前一道 ruff 曾觸發而被跳過）
        reply_for_sec = raw_data.get("last_assistant_message") if isinstance(raw_data.get("last_assistant_message"), str) else None
        if not reply_for_sec and data.get("transcript_path"):
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import transcript_parser
                reply_for_sec = transcript_parser.last_assistant_reply(raw_data)
            except Exception as exc:  # noqa: BLE001
                record_hook_error("harness_hooks:stop_secret_read", exc, env)
        if reply_for_sec:
            leaked_kinds = detect_secret_in_output(reply_for_sec)
            if leaked_kinds:
                already_sec, sec_gen = (
                    _begin_stop_gate(sid, "secret-output", tr_path, env) if use_once_guard else (False, 0)
                )
                if (not already_sec) and (
                    (not use_once_guard) or _claim_stop_gate(sid, "secret-output", tr_path, env, expected_gen=sec_gen)
                ):
                    record_tripwire("secret-output", sid, agy, env)
                    msg_sec = (
                        f"OmniKit 安全護欄：偵測到收尾回覆疑似包含未遮罩明文金鑰（{'、'.join(leaked_kinds)}）。"
                        "依安全底線嚴禁於對話輸出明文金鑰，請立刻改以 [REDACTED] 或環境變數名稱取代後再收尾（僅擋這一次）。"
                    )
                    return {"decision": "continue" if agy else "block", "reason": msg_sec}
            else:
                _clear_stop_gate(sid, "secret-output", env)

        if sid and data.get("cwd") and (data.get("transcript_path") or ed_map):
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import anti_rot
                stop_ack = {}
                guard_msg, rule_id = anti_rot.evaluate_stop_guards(
                    raw_data,
                    edited_py_files=list(ed_map.keys()),
                    commit_waterline=(not use_once_guard),
                    ack_out=stop_ack,
                    env=env,
                )
                if guard_msg:
                    already_ar, ar_gen = (
                        _begin_stop_gate(sid, "anti-rot", tr_path, env) if use_once_guard else (False, 0)
                    )
                    if (not already_ar) and (
                        (not use_once_guard) or _claim_stop_gate(sid, "anti-rot", tr_path, env, expected_gen=ar_gen)
                    ):
                        if use_once_guard and stop_ack:
                            anti_rot.commit_stop_guard_ack(raw_data, stop_ack, env=env)
                        record_tripwire(rule_id or "anti-rot-stop", sid, agy, env)
                        return {"decision": "continue" if agy else "block", "reason": guard_msg}
                else:
                    _clear_stop_gate(sid, "anti-rot", env)
            except Exception as exc:  # noqa: BLE001
                record_hook_error("harness_hooks:stop_antirot", exc, env)

        # 輸出預算確定性守衛（Phase B）：預設 log 僅落盤純指標（禁寫原文）；enforce 經 output_budget 統一單次防重最多擋一次
        if reply_for_sec or tr_path:
            try:
                scripts_dir_str = str(Path(__file__).resolve().parent)
                if scripts_dir_str not in sys.path:
                    sys.path.insert(0, scripts_dir_str)
                import output_budget
                ob_res = output_budget.evaluate_stop(
                    raw_data, reply_text=reply_for_sec if (isinstance(raw_data.get("last_assistant_message"), str) and raw_data["last_assistant_message"].strip()) else None, env=env
                )
                if ob_res["mode"] != "off":
                    if ob_res["should_block"]:
                        can_block = output_budget.consume_once_guard(
                            sid, tr_path, env, turns=ob_res.get("user_turns")
                        )
                        if can_block:
                            if ob_res["should_log"]:
                                output_budget.write_metric(
                                    provider=ob_res["provider"], mode=ob_res["mode"], action="blocked",
                                    session_id=sid, metrics=ob_res["metrics"], env=env,
                                )
                            record_tripwire("output-budget", sid, agy, env)
                            return {"decision": "continue" if agy else "block", "reason": ob_res["reason"]}
                        if ob_res["should_log"]:
                            output_budget.write_metric(
                                provider=ob_res["provider"], mode=ob_res["mode"],
                                action="skipped_active" if sid else "logged",
                                session_id=sid, metrics=ob_res["metrics"], env=env,
                            )
                    elif ob_res["should_log"]:
                        output_budget.write_metric(
                            provider=ob_res["provider"], mode=ob_res["mode"], action=ob_res["default_action"],
                            session_id=sid, metrics=ob_res["metrics"], env=env,
                        )
            except Exception as exc:  # noqa: BLE001
                record_hook_error("harness_hooks:stop_output_budget", exc, env)
        return {} if agy else None
    return None


HOOK_ERRORS_FILE = "hook-errors.jsonl"
HOOK_ERRORS_MAX_BYTES = 512 * 1024  # 記錄檔超過就不再追加（doctor 照樣讀得到），避免壞掉時無限長大
HOOK_ERROR_MSG_MAX = 160
_LONG_TOKEN = _lazy_re(r"[A-Za-z0-9_\-+/=.]{24,}")


def hook_errors_path(env=None) -> Path:
    env = os.environ if env is None else env
    raw = env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")
    return (Path(raw) if raw else Path.home() / ".omnikit") / "harness" / HOOK_ERRORS_FILE


def record_hook_error(hook: str, exc: BaseException, env=None) -> None:
    """hook 照樣 fail-open 回 0，但把這次靜默失效記一行（ts、hook、例外類型、截斷到 160 字的訊息），給 doctor 計數。
    不記 stdin、指令或使用者訊息；訊息裡 24 字以上的長字串（可能是 token）一律遮掉。記錄本身失敗也安靜略過。"""
    try:
        p = hook_errors_path(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size > HOOK_ERRORS_MAX_BYTES:
            return
        from datetime import UTC, datetime
        msg = _LONG_TOKEN.sub("<redacted>", " ".join(str(exc).split()))[:HOOK_ERROR_MSG_MAX]
        row = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "hook": hook,
               "exc_type": type(exc).__name__, "msg": msg}
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  記錄失敗也不能卡住對話
        return


def main(*, delegation_only: bool = False) -> int:
    try:
        if os.environ.get("OMNIKIT_HARNESS", "").lower() in OFF:
            return 0
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
        if isinstance(data, dict) and not data.get("cwd") and not data.get("workspacePaths"):
            proc_cwd = os.getcwd()
            if _git_root_for(Path(proc_cwd)) is not None:
                data = {**data, "cwd": proc_cwd}
        if delegation_only:
            event, agy = normalize(data)
            if event.get("hook_event_name") != "PreToolUse" or not _starts_delegation(
                event.get("tool_name") or "", event.get("tool_input") or {}, None
            ):
                if agy:
                    print(json.dumps({"decision": "allow"}))
                return 0
        out = handle(data)
        if out is not None:
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    except Exception as e:  # noqa: BLE001  檢查壞掉不能卡住對話，但要記下來給 doctor 計數
        record_hook_error("harness_hooks", e)
        return 0
    return 0


# ---------- 自我測試 ----------

def selftest() -> int:
    import subprocess
    import tempfile
    failures = []

    def ok(label, cond):
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            failures.append(label)

    def pre(tool, **inp):
        return handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env={})

    def denied(r):
        return bool(r) and r["hookSpecificOutput"]["permissionDecision"] == "deny"

    blocked_cmds = [
        "git commit --no-verify -m 'x'", "git commit -n -m x", "git commit -anm wip", "git add . && git commit -nm x",
        "git -c core.hooksPath=/dev/null commit -m x", "HUSKY=0 git commit -m x", "SKIP=ruff git commit -m x",
        "git push --no-verify origin main", "cd repo; git commit --no-verify", "/usr/bin/git commit -n",
    ]
    allowed_cmds = [
        "git commit -m 'fix: handle -n flag and --no-verify docs'", "git commit -am 'msg'", "git log -n 5",
        "git status", "git commit -m \"說明 --no-verify 為什麼被擋\"", "npm run lint -- --no-verify-ssl",
        "git commit --amend --no-edit", "git rev-list -n 1 HEAD", "echo git commit --no-verify > notes.txt",
        "git commit -F msg.txt", "git diff --name-only",
    ]
    ok("防繞過：--no-verify、-n、-anm、core.hooksPath、HUSKY=0、SKIP=、push --no-verify 全擋",
       all(denied(pre("Bash", command=c)) for c in blocked_cmds))
    wrong = [c for c in allowed_cmds if denied(pre("Bash", command=c))]
    ok(f"防繞過不誤擋：訊息裡的字、git log -n、--amend、其他工具的同名參數放行（誤擋 {wrong}）",
       not wrong)

    sec_block = [("Read", {"file_path": "C:/proj/.env"}), ("Read", {"file_path": "/a/.env.local"}),
                 ("Read", {"file_path": "/a/server.pem"}), ("Read", {"file_path": "/a/prod.secret.key"}),
                 ("Read", {"file_path": "/a/cookies-x.txt"}), ("Read", {"file_path": "/home/u/.ssh/id_rsa"}),
                 ("Grep", {"pattern": "KEY", "path": ".env"}),
                 ("Bash", {"command": "cat .env"}), ("Bash", {"command": "type config\\.env.production"}),
                 ("PowerShell", {"command": "Get-Content .\\.env"}), ("Bash", {"command": "grep TOKEN .env | head"}),
                 ("Bash", {"command": "python -c 'print(1)' < secrets.json"})]
    sec_allow = [("Read", {"file_path": "/a/.env.example"}), ("Read", {"file_path": "/a/.env.sample"}),
                 ("Read", {"file_path": "/a/.env.template"}), ("Read", {"file_path": "/a/README.md"}),
                 ("Read", {"file_path": "/a/env.py"}), ("Read", {"file_path": "/a/keyboard.ts"}),
                 ("Bash", {"command": "ls -la .env"}), ("Bash", {"command": "test -f .env && echo yes"}),
                 ("Bash", {"command": "git check-ignore .env"}), ("Bash", {"command": "cp .env.example .env.example.bak"}),
                 ("Bash", {"command": "cat .env.example"}), ("Grep", {"pattern": "x", "path": "src"}),
                 ("Bash", {"command": "cp .env.example .env"}), ("Read", {"file_path": "/a/src/config.env.ts"}),
                 ("Bash", {"command": "git add . && git commit -m 'add .env.example'"})]
    ok("機密檔：Read／Grep／Bash／PowerShell 讀 .env、.pem、.secret.key、cookies*.txt、id_rsa 全擋",
       all(denied(pre(t, **i)) for t, i in sec_block))
    wrong = [i for t, i in sec_allow if denied(pre(t, **i))]
    ok(f"機密檔不誤擋：.env.example 等範例檔、只看存不存在、一般檔案放行（誤擋 {wrong}）", not wrong)

    # KIT-A-05：2026-11-26 交叉審查實測放行的 18 個繞過樣本，之後不准退步。黑名單擋不完，這只是擋常見捷徑，不是沙箱。
    bypass_samples = [
        ("Bash", {"command": "git commit --no-veri -m x"}),
        ("Bash", {"command": "bash -c 'git commit --no-verify -m x'"}),
        ("Bash", {"command": "git config core.hooksPath /dev/null && git commit -m x"}),
        ("Bash", {"command": "export HUSKY=0; git commit -m x"}),
        ("Bash", {"command": "cmd /c git commit --no-verify -m x"}),
        ("Bash", {"command": "(git commit --no-verify -m x)"}),
        ("Bash", {"command": "time git commit --no-verify -m x"}),
        ("PowerShell", {"command": "& git commit --no-verify -m x"}),
        ("Bash", {"command": "cat .env*"}),
        ("Bash", {"command": "cat .en[v]"}),
        ("Bash", {"command": "python -c \"print(open('.env').read())\""}),
        ("PowerShell", {"command": "[IO.File]::ReadAllText('.env')"}),
        ("Grep", {"pattern": "KEY", "glob": ".env"}),
        ("Read", {"file_path": "C:/Users/u/.claude/.credentials.json"}),
        ("Read", {"file_path": "C:/Users/u/.codex/auth.json"}),
        ("Read", {"file_path": "C:/Users/u/.t3/caches/antigravity_x.json"}),
        ("Read", {"file_path": "/a/token.json"}),
        ("Read", {"file_path": "C:/Users/u/.npmrc"}),
    ]
    missed = [i for t, i in bypass_samples if not denied(pre(t, **i))]
    ok(f"繞過樣本（KIT-A-05 的 {len(bypass_samples)} 個）全擋（漏擋 {missed}）", not missed)
    extra_block = [("Bash", {"command": "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x"}),
                   ("Bash", {"command": "pwsh -NoProfile -Command \"git commit --no-verify -m x\""}),
                   ("PowerShell", {"command": "$env:HUSKY='0'; git commit -m x"}),
                   ("Read", {"file_path": "/a/service-account-prod.json"}),
                   ("Bash", {"command": "uv run engine/scripts/account_pool.py status && cat ~/.t3/caches/antigravity_x.json"})]
    missed = [i for t, i in extra_block if not denied(pre(t, **i))]
    ok(f"同類寫法：GIT_CONFIG_KEY、pwsh -Command、$env:HUSKY、service-account、串接 account_pool 後讀 T3 快取也擋（漏擋 {missed}）", not missed)
    extra_allow = [("Bash", {"command": "git config core.hooksPath .githooks"}),
                   ("Bash", {"command": "git config --get core.hooksPath"}),
                   ("Bash", {"command": "git commit --no-edit"}), ("Bash", {"command": "git push --verbose origin main"}),
                   ("Bash", {"command": "bash -c 'git status'"}), ("Bash", {"command": "export HUSKY=0"}),
                   ("Bash", {"command": "ls .env*"}), ("Bash", {"command": "grep -n TODO *"}), ("Bash", {"command": "cat *.md"}),
                   ("Grep", {"pattern": "x", "glob": "*.py"}), ("Read", {"file_path": "/a/package.json"}),
                   ("Read", {"file_path": "/a/tokenizer_config.json"}),
                   ("Bash", {"command": "uv run engine/scripts/account_pool.py status"}),
                   ("Bash", {"command": "uv run python engine/scripts/account_pool.py usage --cache ~/.t3/caches/antigravity_x.json"})]
    wrong = [i for t, i in extra_allow if denied(pre(t, **i))]
    ok(f"新規則不誤擋：設回 .githooks、--get、--no-edit、--verbose、只 export、ls、account_pool 讀 T3 快取（誤擋 {wrong}）", not wrong)

    relax_old = "[tool.ruff.lint]\nselect = [\"F\", \"E\"]\n"
    relax_new = relax_old + "ignore = [\"F401\", \"E501\", \"F841\", \"E722\"]\nper-file-ignores = {\"*\" = [\"ALL\"]}\n"
    ok("門禁設定：pyproject.toml 一次新增大量 ignore 就擋",
       denied(pre("Edit", file_path="/p/pyproject.toml", old_string=relax_old, new_string=relax_new)))
    ok("門禁設定：OMNIKIT_LINT_RELAX=allow 時放行",
       handle({"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {
           "file_path": "/p/pyproject.toml", "old_string": relax_old, "new_string": relax_new}},
           env={"OMNIKIT_LINT_RELAX": "allow"}) is None)
    eslint_new = "export default [{ rules: { 'no-unused-vars': 'off', 'no-undef': 'off', 'vue/no-v-html': 'off' } }]"
    ok("門禁設定：eslint.config.js 一次關三條規則就擋",
       denied(pre("Write", file_path="/p/eslint.config.js", content=eslint_new)))
    ok("門禁設定：一般修改（加 select、改版本、改非門禁檔）放行",
       pre("Edit", file_path="/p/pyproject.toml", old_string=relax_old, new_string=relax_old.replace('"E"]', '"E", "B"]')) is None
       and pre("Edit", file_path="/p/pyproject.toml", old_string='version = "1"', new_string='version = "2"') is None
       and pre("Edit", file_path="/p/app.py", old_string="a", new_string="# ignore off skip disable\n" * 5) is None)
    one = handle({"hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": {
        "file_path": "/p/ruff.toml", "old_string": "", "new_string": "ignore = [\"E501\"]"}}, env={})
    ok("門禁設定：只加 1 個 ignore 放行，PostToolUse 提醒一次",
       pre("Edit", file_path="/p/ruff.toml", old_string="", new_string="ignore = [\"E501\"]") is None
       and one and "additionalContext" in one["hookSpecificOutput"])

    with tempfile.TemporaryDirectory() as tmp:
        prev_state_dir = os.environ.pop("OMNIKIT_STATE_DIR", None)
        prev_state = os.environ.get("OMNIKIT_STATE")
        os.environ["OMNIKIT_STATE"] = tmp
        try:
            py = Path(tmp) / "mod.py"
            py.write_text("import os\n", encoding="utf-8")
            calls = []

            def fake_bad(cmd):
                calls.append(cmd)
                return 1, f"{cmd[-1]}:1:8: F401 [*] `os` imported but unused\n"

            def fake_good(cmd):
                calls.append(cmd)
                return 0, ""
            post = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "s1",
                    "tool_input": {"file_path": str(py), "old_string": "", "new_string": "import os"}}
            r = handle(post, runner=fake_bad, env={})
            ok("PostToolUse：改 .py 後對單一檔案跑 ruff check --output-format concise，有錯回 decision: block",
               r and r["decision"] == "block" and "F401" in r["reason"]
               and calls[0][1:5] == ["check", "--output-format", "concise", "--no-fix"] and calls[0][-1] == str(py))
            ok("PostToolUse：沒錯不印", handle(post, runner=fake_good, env={}) is None)
            # 舊債：改之前就有的同一種問題不回報，只回報這次新增的
            legacy = Path(tmp) / "legacy.py"
            legacy.write_text("import os\n", encoding="utf-8")
            pre_l = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": "s2",
                     "tool_input": {"file_path": str(legacy), "old_string": "a", "new_string": "b"}}
            handle(pre_l, runner=fake_bad, env={})
            post_l = {**pre_l, "hook_event_name": "PostToolUse"}
            r_same = handle(post_l, runner=fake_bad, env={})

            def fake_more(cmd):
                return 1, (f"{cmd[-1]}:1:8: F401 [*] `os` imported but unused\n"
                           f"{cmd[-1]}:3:1: F821 Undefined name `foo`\n")
            r_more = handle(post_l, runner=fake_more, env={})
            ok("PostToolUse：舊債不回報，只回報這次新增的問題（F821）",
               r_same is None and bool(r_more) and "F821" in r_more["reason"] and "F401" not in r_more["reason"])
            ok("Stop：只有舊債時不擋", handle({"hook_event_name": "Stop", "session_id": "s2"}, runner=fake_bad, env={}) is None)
            ok("PostToolUse：非 .py、Read、檔案不存在都略過",
               handle({**post, "tool_input": {"file_path": str(Path(tmp) / "a.ts")}}, runner=fake_bad, env={}) is None
               and handle({**post, "tool_name": "Read"}, runner=fake_bad, env={}) is None
               and handle({**post, "tool_input": {"file_path": str(Path(tmp) / "gone.py")}}, runner=fake_bad, env={}) is None)

            def boom(cmd):
                raise OSError("no ruff")
            ok("PostToolUse：ruff 跑不起來（沒裝、逾時）安靜略過", handle(post, runner=boom, env={}) is None)
            ok("PostToolUse：ruff 自己出錯（rc=2，設定壞掉）不怪 agent", run_ruff(str(py), runner=lambda c: (2, "config error")) is None)
            old_path = os.environ.get("PATH")
            old_ruff = os.environ.pop("OMNIKIT_RUFF", None)
            os.environ["PATH"] = tmp
            try:
                ok("沒裝 ruff 時 run_ruff 回 None、不報錯", run_ruff(str(py)) is None)
            finally:
                os.environ["PATH"] = old_path or ""
                if old_ruff is not None:
                    os.environ["OMNIKIT_RUFF"] = old_ruff

            stop = {"hook_event_name": "Stop", "session_id": "s1"}
            r1 = handle(stop, runner=fake_bad, env={})
            r2 = handle({**stop, "stop_hook_active": True}, runner=fake_bad, env={})
            ok("Stop：改過的 .py 還有 ruff 錯誤擋一次；stop_hook_active 時一定放行（不無限迴圈）",
               r1 and r1["decision"] == "block" and r2 is None)
            ok("Stop：其他對話（session 不同）不受影響、ruff 通過也放行",
               handle({**stop, "session_id": "other"}, runner=fake_bad, env={}) is None
               and handle(stop, runner=fake_good, env={}) is None)
        finally:
            if prev_state is None:
                os.environ.pop("OMNIKIT_STATE", None)
            else:
                os.environ["OMNIKIT_STATE"] = prev_state
            if prev_state_dir is not None:
                os.environ["OMNIKIT_STATE_DIR"] = prev_state_dir

    with tempfile.TemporaryDirectory() as tmp:
        prev_state_dir = os.environ.pop("OMNIKIT_STATE_DIR", None)
        prev_state = os.environ.get("OMNIKIT_STATE")
        os.environ["OMNIKIT_STATE"] = tmp
        try:
            py = Path(tmp) / "agy.py"
            py.write_text("import os\n", encoding="utf-8")
            def bad(cmd):
                return 1, f"{cmd[-1]}:1:8: F401 `os` imported but unused\n"
            a_pre = handle({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command",
                            "args": {"CommandLine": "git commit --no-verify -m x"}}}, env={})
            a_sec = handle({"hookEventName": "PreToolUse", "toolCall": {"name": "view_file",
                            "args": {"AbsolutePath": "C:/p/.env"}}}, env={})
            a_ok = handle({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command",
                           "args": {"CommandLine": "git status"}}}, env={})
            ok("Antigravity camelCase：原生 decision=deny 擋 --no-verify 與讀 .env，正常指令回 decision=allow 放行",
               a_pre.get("decision") == "deny" and a_sec.get("decision") == "deny" and a_ok == {"decision": "allow"})
            a_post = handle({"hookEventName": "PostToolUse", "sessionId": "ag1", "toolCall": {"name": "write_file",
                             "args": {"TargetFile": str(py)}}}, runner=bad, env={})
            a_stop1 = handle({"hookEventName": "Stop", "sessionId": "ag1"}, runner=bad, env={})
            a_stop2 = handle({"hookEventName": "Stop", "sessionId": "ag1", "continuationActive": True}, runner=bad, env={})
            ok("Antigravity：PostToolUse 回 {}，問題留到 Stop 回 decision=continue 擋一次，continuationActive 回 {} 放行",
               a_post == {} and a_stop1 and a_stop1["decision"] == "continue" and a_stop2 == {})
            handle({"hook_event_name": "PreToolUse", "session_id": "tw1", "tool_name": "Bash",
                    "tool_input": {"command": "git commit --no-verify -m x"}}, env={})
            handle({"hook_event_name": "PreToolUse", "session_id": "tw1", "tool_name": "Bash",
                    "tool_input": {"command": "git commit --no-verify -m x"}}, env={"OMNIKIT_TRIPWIRE_LOG": "off"})
            hits_p = Path(tmp) / "harness" / "tripwire-hits.jsonl"
            hits = [json.loads(line) for line in hits_p.read_text("utf-8").splitlines()] if hits_p.is_file() else []
            ok("絆線計數：有 session_id 攔截時記錄規則代號（不含指令原文），無 session_id 或 OMNIKIT_TRIPWIRE_LOG=off 不記",
               len(hits) == 1 and hits[0]["rule"] == "git-bypass" and "--no-verify" not in hits_p.read_text("utf-8"))
        finally:
            if prev_state is None:
                os.environ.pop("OMNIKIT_STATE", None)
            else:
                os.environ["OMNIKIT_STATE"] = prev_state
            if prev_state_dir is not None:
                os.environ["OMNIKIT_STATE_DIR"] = prev_state_dir

    ok("其他事件、壞輸入不印", handle({}) is None and handle({"hook_event_name": "SessionStart"}) is None
       and handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": "x"}) is None)

    # 整支跑起來：stdin → stdout、OMNIKIT_HARNESS=off 關掉、壞 JSON 安靜結束
    pipe_block = [
        ("Bash", "pytest | tail -n 20"), ("Bash", "uv run pytest tests -q | tail -5"),
        ("Bash", "python -m pytest -x 2>&1 | grep FAILED"), ("Bash", "cd 'app' && pytest | tail -n 20"),
        ("Bash", "npm test | head"), ("Bash", "npm run test | tee out.log"), ("Bash", "pnpm test | rg fail"),
        ("Bash", "yarn test | tail"), ("Bash", "bun test | tail"), ("Bash", "cargo test | tail"), ("Bash", "go test ./... | grep -v ok"),
        ("Bash", "npx vitest run | tail"), ("Bash", "jest | tail"), ("Bash", "python -m unittest discover | tail"),
        ("Bash", "py -m pytest | findstr FAILED"), ("Bash", "uv run engine/scripts/doctor.py --selftest | tail -3"),
        ("Bash", "uv run --with pytest --with pyyaml python -m pytest tests -q | tail -n 5"),
        ("Bash", "pytest | tail; echo done"), ("Bash", "pytest |& tail"), ("Bash", "bash -c 'pytest | tail'"),
        ("Bash", "set -o pipefail; bash -c 'pytest | tail'"), ("Bash", "pytest | tail || exit 1"),
        ("Bash", "cd app\npytest -q | tail -n 3"), ("Bash", "set +o pipefail; set -o pipefail; set +o pipefail; pytest | tail"),
        ("PowerShell", "python -m pytest | findstr FAILED"), ("PowerShell", "pytest | tail -n 20"),
        ("PowerShell", "uv run pytest | Select-Object -Last 5 | findstr x"), ("PowerShell", "npm test | tee.exe log.txt"),
        ("Bash", "pytest | tail; echo ${PIPESTATUS[0]}"), ("Bash", 'pytest | tail; exit "${PIPESTATUS[1]}"'),
        ("Bash", "pytest | tail; rc=${PIPESTATUS[0]}; echo done"),
        ("Bash", "env -- bash -c 'pytest | tail'"), ("Bash", "timeout 8s bash -c 'pytest | tail'"),
        ("PowerShell", "if ($false) { Write-Output hi } else { pytest | findstr FAILED }"),
    ]
    pipe_allow = [
        ("Bash", "set -o pipefail && pytest | tail"), ("Bash", "set -euo pipefail; pytest | tail -n 20"),
        ("Bash", "set -Eeuxo pipefail\npytest | tail"),
        ("Bash", "pytest | tail; rc=${PIPESTATUS[0]}; echo done; exit $rc"),
        ("Bash", "pytest | tail; exit ${PIPESTATUS[0]}"), ("Bash", "bash -o pipefail -c 'pytest | tail'"),
        ("Bash", "bash -lc 'set -o pipefail; pytest | tail'"), ("Bash", "echo \"pytest | tail\""),
        ("Bash", "pytest || tail log.txt"), ("Bash", "git log | head"), ("Bash", "rg foo | tail"), ("Bash", "pytest -q --tb=short"),
        ("Bash", "pytest > out.txt 2>&1; tail out.txt"), ("Bash", "cat log | grep pytest | tail"),
        ("Bash", "npm run build | tail"), ("Bash", "go vet ./... | head"), ("Bash", "python script.py | tail"),
        ("Bash", "pytest | python summarize.py"), ("Bash", "echo 'npm test | head' > notes.txt"),
        ("PowerShell", "python -m pytest | Select-Object -Last 20"), ("PowerShell", "pytest | Select-String FAILED"),
        ("PowerShell", "npm test | Tee-Object -FilePath log.txt"), ("PowerShell", "pytest | tee log.txt"),
        ("PowerShell", "git log | findstr fix"),
    ]
    missed = [c for t, c in pipe_block if not denied(pre(t, command=c))]
    ok(f"pipe 假綠燈：測試指令接 tail／head／grep／tee／findstr（含複合指令、巢狀 bash -c、PowerShell 原生過濾）全擋（漏擋 {missed}）",
       not missed)
    wrong = [c for t, c in pipe_allow if denied(pre(t, command=c))]
    ok(f"pipe 假綠燈不誤擋：pipefail、PIPESTATUS、引號內文字、||、非測試指令、PowerShell cmdlet 收尾放行（誤擋 {wrong}）", not wrong)
    r_relax = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest | tail"}},
                     env={"OMNIKIT_PIPE_GUARD": "allow"})
    a_pipe = handle({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest | tail"}}}, env={})
    ok("pipe 假綠燈：OMNIKIT_PIPE_GUARD=allow 放行；Antigravity run_command 回 decision=deny",
       r_relax is None and a_pipe.get("decision") == "deny" and "pipefail" in a_pipe.get("reason", ""))

    me = str(Path(__file__).resolve())
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "tool_input": {"command": "git commit --no-verify"}}).encode("utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        iso = {**os.environ, "OMNIKIT_STATE_DIR": tmp}
        iso.pop("OMNIKIT_STATE", None)
        r_on = subprocess.run([sys.executable, me], input=payload, capture_output=True, env=iso, check=False)
        r_off = subprocess.run([sys.executable, me], input=payload, capture_output=True, env={**iso, "OMNIKIT_HARNESS": "off"}, check=False)
        r_bad = subprocess.run([sys.executable, me], input=b"{not json", capture_output=True, env=iso, check=False)
        ok("hook 進出：擋的時候印 permissionDecision deny、可關閉、壞輸入 exit 0 不印",
           r_on.returncode == 0 and b'"deny"' in r_on.stdout and r_off.stdout == b"" and r_bad.returncode == 0 and r_bad.stdout == b"")
        err_p = Path(tmp) / "harness" / HOOK_ERRORS_FILE
        rows = [json.loads(x) for x in err_p.read_text("utf-8").splitlines()] if err_p.is_file() else []
        ok("hook 靜默失效：壞輸入仍 exit 0，但記一行 hook-errors.jsonl（hook、例外類型，不含 stdin 原文）",
           len(rows) == 1 and rows[0]["hook"] == "harness_hooks" and rows[0]["exc_type"] == "JSONDecodeError"
           and "not json" not in err_p.read_text("utf-8"))

    # Q18 兩級護欄：第二級 9 類破壞性指令依呼叫端回 ask（Claude Code）或 deny（Codex、Antigravity、認不出來）
    q18 = [("Bash", "rm -rf ./important_dir", "delete-dir"), ("PowerShell", "Remove-Item -Recurse -Force src", "delete-dir"),
           ("Bash", "rm notes.txt", "delete-file"), ("Bash", "git reset --hard HEAD~5", "git-reset-hard"),
           ("Bash", "git push -f origin main", "git-force-push"), ("Bash", "git clean -fd", "git-clean"),
           ("Bash", 'sqlite3 a.db "DROP TABLE users"', "sql-drop"), ("Bash", 'psql -c "TRUNCATE TABLE orders"', "sql-truncate"),
           ("Bash", 'mysql -e "ALTER TABLE t DROP COLUMN c"', "sql-schema"), ("Bash", "git branch -D feat/x", "branch-delete")]
    ok("Q18 第二級：9 類破壞性指令各自命中正確類別",
       all((destructive_reason(t, {"command": c}) or ("",))[0] == k for t, c, k in q18))
    ok("Q18 第二級（R1）：dist／build 不再當可重建產物；rd /s/q、-Path:暫存,src、find ! -name、ForEach-Object 區塊都要點頭",
       all(destructive_reason(t, {"command": c}) for t, c in (
           ("Bash", "rm -rf build"), ("Bash", "rm -rf dist"), ("Bash", "rd /s/q important_dir"),
           ("PowerShell", "Remove-Item -Recurse -Force -Path:/tmp/x,src"), ("Bash", "find . ! -name '*.pyc' -delete"),
           ("PowerShell", "Get-ChildItem src | ForEach-Object { Remove-Item $_.FullName -Recurse -Force }"),
           ("Bash", "cat <<EOF\n$(rm -rf src)\nEOF"), ("Bash", "python - <<'EOF'\nimport sqlite3\nsqlite3.connect('a').execute('DROP TABLE t')\nEOF"))))
    exempt = ["rm -rf node_modules .pytest_cache", "rm -rf /tmp/pytest-1", "Remove-Item -Recurse $env:TEMP\\x",
              "rmdir empty", "git clean -n", "git branch -d feat/x", "git worktree remove ../wt", 'grep -rn "DROP TABLE" src',
              "git commit -F - <<'EOF'\nfeat: guard rm -rf and git push -f\nEOF", "echo 'rm -rf /'"]
    ok("Q18 第二級：可重建清理、空目錄、dry-run、提交訊息與搜尋字串不誤擋",
       all(destructive_reason("Bash", {"command": c}) is None for c in exempt))
    cl = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "prompt_id": "p1",
                 "tool_input": {"command": "git push -f origin main"}}, env={})
    cx = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t1", "model": "example",
                 "tool_input": {"command": "git push -f origin main"}}, env={"CLAUDE_PROJECT_DIR": "x"})
    cx_ok = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t1",
                    "tool_input": {"command": "git push -f origin main # omnikit:user-confirmed"}}, env={})
    cl_tok = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "prompt_id": "p1",
                     "tool_input": {"command": "git push -f origin main # omnikit:user-confirmed"}}, env={})
    ag = handle({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "git clean -fd"}}}, env={})
    unk = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "rm -rf src"}}, env={})
    off = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "prompt_id": "p1",
                  "tool_input": {"command": "rm -rf src"}}, env={"OMNIKIT_DESTRUCTIVE_GUARD": "off"})
    patch_del = handle({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "turn_id": "t1",
                        "tool_input": {"command": "*** Begin Patch\n*** Delete File: src/app.py\n*** End Patch"}}, env={})
    ok("Q18 第二級協定：Claude 回 ask、Codex／認不出來回 deny（Codex 優先於 CLAUDE_PROJECT_DIR）、Antigravity 回 decision=deny",
       (cl or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "ask"
       and (cx or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
       and "需使用者點頭確認" in (cx or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
       and (unk or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
       and (ag or {}).get("decision") == "deny" and "omnikit:user-confirmed" in (ag or {}).get("reason", "")
       and set(ag or {}) == {"decision", "reason"}
       and (patch_del or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
    ok("Q18 第二級：deny 路徑認 # omnikit:user-confirmed 放行；Claude 的 ask 路徑不認（要使用者親手點）；OMNIKIT_DESTRUCTIVE_GUARD=off 只關第二級",
       cx_ok is None and (cl_tok or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "ask" and off is None)
    D = "." + "env"
    ok("Q18 第一級：只看被讀的檔案路徑（搜尋樣式、寫檔 heredoc 內文放行；Edit／Write／apply_patch 碰機密檔擋）",
       secret_read_reason("Bash", {"command": "rg -n id_rsa harness_hooks.py"}) is None
       and secret_read_reason("Bash", {"command": f"grep -rn {D} src/"}) is None
       and secret_read_reason("Bash", {"command": f"cat > notes.md <<'EOF'\ncat {D}\nEOF"}) is None
       and secret_read_reason("Bash", {"command": "grep -c PRIVATE id_rsa"}) is not None
       and secret_read_reason("Write", {"file_path": f"C:/p/{D}"}) is not None
       and secret_read_reason("Edit", {"file_path": f"C:/p/{D}.example"}) is None
       and secret_read_reason("apply_patch", {"command": f"*** Begin Patch\n*** Update File: {D}\n*** End Patch"}) is not None)
    ok("Q18 第一級（R1）：參數大小寫、逗號陣列、合併短旗標、Windows 反斜線路徑、-g／--include 檔名樣式與未加引號 heredoc 的 $(…) 都擋；搜尋樣式照樣放行",
       all(secret_read_reason(t, {"command": c}) for t, c in (
           ("PowerShell", f"Select-String -PATH {D} -PATTERN KEY"), ("PowerShell", f"Select-String -Path a.txt, {D} -Pattern KEY"),
           ("Bash", f"grep -nf {D} README.md"), ("Bash", "rg KEY C:\\Users\\u\\.ssh\\id_rsa"), ("Bash", f"rg --glob={D} ."),
           ("Bash", f"cat <<EOF\n$(cat {D})\nEOF")))
       and not any(secret_read_reason(t, {"command": c}) for t, c in (
           ("PowerShell", f"Select-String -PATTERN {D} -PATH notes.md"), ("Bash", f"rg -A3 {D} src"),
           ("Bash", "rg --hidden id_rsa src"))))
    quoted_tag = handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t1", "tool_input": {
        "command": 'git commit -m "x # omnikit:user-confirmed" && git push -f origin main'}}, env={})
    patch_tag = handle({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "turn_id": "t1", "tool_input": {
        "command": "*** Begin Patch\n*** Update File: a.py\n@@\n+# omnikit:user-confirmed\n*** Delete File: src/app.py\n*** End Patch"}},
        env={})
    ok("Q18 第二級（R1）：# omnikit:user-confirmed 只認引號外、整個指令最後的註解；apply_patch 內文的註解不算",
       (quoted_tag or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
       and (patch_tag or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny")

    print(f"\n{'harness_hooks.py selftest：全部通過' if not failures else f'harness_hooks.py selftest：{len(failures)} 項失敗'}")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.exit(selftest())
    sys.exit(main())
