# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""完工宣稱 Stop 閘（Claude Code 的 Stop 與 SubagentStop、Codex 的 Stop、Antigravity 的 Stop）。

為什麼要有：「做不到」有 claim_check.py 擋，「做完了」卻沒有任何機制；規則只寫「沒測過就不能說通過」，
長對話裡會衰減。這支把「做完了」當成要附可重查證據的主張，在 agent 收尾那一刻做純機械檢查，不讀語意。

收尾用「已驗／結果／未驗」三行。讀舊紀錄時仍接受表格。已驗寫層級和指令，結果寫輸出或證據位置。
【完成待收尾】或本回合寫出 .done 時查回執、未驗範圍、證據路徑與新鮮度，只有靜態驗證則提示。
可確認唯讀的回合跳過。完工標籤或落盤的 .done 優先於進度標籤。一般文字只沿用假綠燈與決策驗收提示。
Stop 的 git、假綠燈與考卷檢查只查本對話在 cwd 內寫過的檔案；無對話紀錄只查明確回執。
獨立 --check 沒有對話範圍，檢查指定工作樹。「只在這台」略過未推送檢查。

模式（環境變數 OMNIKIT_DONE_CHECK，未設時讀 ~/.omnikit/kit.yaml 的 done_check，預設為 log）：
- log（預設，12-11 結算前維持記錄模式）：只把命中寫進 ~/.omnikit/harness/tripwire-hits.jsonl（格式同 claim_check.py，多記 mode 與 event），
  不擋、不印任何東西。
- block：有缺口就擋一次（Claude Code／Codex 印 decision: block，Antigravity 印 decision: continue）。
- off（或 0、false、no）：整個關掉。tripwire 紀錄另外可用 OMNIKIT_TRIPWIRE_LOG=off 關掉（同 claim_check.py）。
stop_hook_active（Antigravity 是 continuationActive）為真一定放行，擋一次就好，不會無限迴圈。
任何錯誤都安靜結束（exit 0）；git 每個指令有逾時，逾時就跳過。檢查壞掉不能卡住對話。

限制：回執內容仍是做事者填的，可以填假的。這道閘擋的是「完全沒附」與「機器查得到的不一致」，不是造假。
Antigravity 的 Stop 輸入沒有最後一則回覆，從 transcriptPath 找最後一筆 MODEL 的 PLANNER_RESPONSE（照本機紀錄的格式，
不是官方文件寫的契約）。任意 shell 腳本改檔與同一檔案內的多人變動無法可靠歸屬。

註冊：claude_allow.py 的 HOOKS（Stop、SubagentStop；薄 plugin 與 settings.json 備案都從這裡產生）、
codex_hooks.py（Stop）、sync.py 的 Antigravity 薄 plugin（Stop）。

用法：uv run engine/scripts/done_check.py                      從 stdin 讀 hook 輸入（hook 用）
      uv run engine/scripts/done_check.py --check <檔案> [--cwd <資料夾>]  檢查一段文字（- 是 stdin），印出判斷
      uv run engine/scripts/done_check.py --selftest
      uv run engine/scripts/done_check.py --replay [--limit N] [--since 2026-11-28] [--json]
                                            回放 ~/.claude*/projects 與 CLAUDE_CONFIG_DIR 的對話紀錄，算擋下模式的攔截率
"""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claim_check import last_message, read_jsonl
from transcript_parser import _agy_arg, _epoch, _parse_ts, normalize

OFF = ("0", "off", "false", "no")
GIT_TIMEOUT = 4  # 每個 git 指令的逾時（秒）；hook 本身的逾時在註冊時設 15 秒
SLACK = 2.0  # 檔案修改時間的容許誤差（秒）
TAIL = 4 * 1024 * 1024  # 找這一回合的工具呼叫只讀對話紀錄最後這麼多位元組
MAX_READ = 512 * 1024  # 交付檔最多讀這麼多字

LABEL = "【完成待收尾】"
LABEL_LINE = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|[-*+][ \t]+)?(?:\*\*)?【完成待收尾】")
NON_DONE_LABEL_LINE = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|[-*+][ \t]+)?(?:\*\*)?【(?:進行中|等你決定|卡住)】")
FENCE = re.compile(r"```[\s\S]*?(?:```|$)")
SCOPE_WORDS = r"(?:沒驗的範圍|沒有驗的範圍|未驗證的範圍|未驗的範圍)"
SCOPE = re.compile(r"(?m)^[ \t>*\-]*(?:#{1,6}[ \t]+)?(?:\*\*)?" + SCOPE_WORDS + r"(?:\*\*)?[ \t]*[:：]"
                   r"[ \t]*(?:\*\*)?[ \t]*(\S.*)?$")
# 整行只有「沒驗的範圍」：標題（## 沒驗的範圍）、粗體不加冒號（**沒驗的範圍**），內容寫在下面幾行（改法 3.4）
SCOPE_HEAD = re.compile(r"(?m)^[ \t>]*(?:#{1,6}[ \t]+)?(?:\*\*)?" + SCOPE_WORDS + r"(?:\*\*)?[ \t]*[:：]?[ \t]*(?:\*\*)?[ \t]*$")
# 「沒驗的範圍」下一行的條列：- 項目、1. 項目、1、項目、（1）項目
SCOPE_LIST_ITEM = re.compile(r"^[ \t>]*(?:[-*+•][ \t]+|\d{1,3}(?:[.)][ \t]+|、[ \t]*)|[（(]\d{1,3}[)）][ \t]*)(\S.*)$")
SCOPE_NONE_LINE = re.compile(r"^[ \t>]*(?:無|沒有|none|n/?a)[ \t。.]*$", re.IGNORECASE)  # 換行後只寫「無」
LOCAL_ONLY = re.compile(r"只在這台")
NEGATIONS = ("不是", "並非", "不", "非", "沒有", "未必")  # 「不是只在這台」「不只在這台」不算宣告
FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
STATIC = re.compile(r"靜態|static|lint|typecheck|型別檢查", re.IGNORECASE)
NOT_STATIC = re.compile(r"單元|unit|整合|integration|實跑|觀察|端到端|e2e|截圖|人工|手動|manual", re.IGNORECASE)
RUNTIME_PROOF = re.compile(r"整合|integration|實跑|觀察|端到端|e2e|瀏覽器|browser|webkit|playwright|截圖|人工|手動|manual", re.IGNORECASE)
CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".html", ".css", ".ps1", ".sh"}
# 改法 4 的「修改過檔案」不限程式碼；只有文件、紀錄與 .done 這類寫了也不算改到東西
DOC_EXTS = {".md", ".markdown", ".mdx", ".txt", ".rst", ".log", ".done"}
DONE_CLAIM_TEXT = re.compile(r"(?:已完成|已經完成|修好了|已經幫你.*修好|全部通過|測試全過|改好了|done\b|all tests pass)", re.IGNORECASE)
FAKE_GREEN_LINE_RE = re.compile(
    r"(?:\b(?:it|test|describe)\.skip\s*\(\s*(?:['\"`]|(?P<empty_skip>\)))|\b(?:xit|xdescribe|xtest)\s*\("
    r"|\b(?:it|test|describe)\.only\s*\(|\b(?:it|test)\.todo\s*\("
    r"|@pytest\.mark\.skip\b(?!if)|@unittest\.skip\s*\()"
)
CI_SWALLOW_LINE_RE = re.compile(r"(?:\|\|\s*true\b|^\s*continue-on-error\s*:\s*true\b)")
TEST_FILE_NAME_RE = re.compile(r"(?:^test_|_test\.py$|\.(?:test|spec)\.[A-Za-z0-9]+$)", re.IGNORECASE)
SHELL_WRITE_RE = re.compile(r"(?:>|\b(?:touch|cp|mv|tee|Set-Content|Out-File|Add-Content|New-Item|Copy-Item|Move-Item)\b)", re.IGNORECASE)
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
GIT_COMMIT_CMD_RE = re.compile(r"\bgit\b[^\n;&|]*\b(?:commit|merge|cherry-pick|revert|am)\b")

PATH_EXT = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,7}$")
LINE_SUFFIX = re.compile(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$")
NOT_PATHS = {"node.js", "vue.js", "next.js", "nuxt.js", "three.js", "chart.js", "d3.js", "express.js", "socket.io",
             "asp.net", "vite.js"}
# shell 指令裡的 *.done：先找引號包住的（路徑可以有空白），其餘照沒有空白的一段找（done_in_cmd，線性時間）
DONE_QUOTED = re.compile(r""""([^"\r\n]+\.done)"|'([^'\r\n]+\.done)'""")
CMD_TOKEN = re.compile(r"""[^\s"'`<>|;&()]+""")
DONE_END = re.compile(r"\.done(?![\w.\-])")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
# Antigravity 的寫檔工具與放路徑的參數（2026-11-28 查本機 804 份紀錄的 PLANNER_RESPONSE.tool_calls[]）
AGY_WRITE_TOOLS = {"write_file": "Path", "edit_file": "Path", "write_to_file": "TargetFile",
                   "replace_file_content": "TargetFile", "multi_replace_file_content": "TargetFile"}
AGY_SHELL_TOOLS = {"run_command"}

RECEIPT_FORMAT = ("- 已驗：<驗證層級與實際執行指令／觀察>\n"
                  "- 結果：<關鍵實際輸出與通過數，可附證據路徑>\n"
                  "- 未驗：<未驗範圍；沒有就寫「無」>")
RECEIPT_LINE = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*)?(已驗|結果|未驗)(?:\*\*)?\s*[:：]\s*(?:\*\*)?(.*)$")
STATIC_HINT = ("只有靜態檢查（lint、typecheck 這類），"
               "標籤應降為【等你決定】，並在回覆寫明「只有靜態檢查」，或補上單元、整合或實跑觀察的驗證。")


@dataclass
class Row:
    item: str
    level: str
    evidence: str

    @property
    def static(self) -> bool:
        return bool(STATIC.search(self.level)) and not NOT_STATIC.search(self.level)

    @property
    def has_runtime(self) -> bool:
        return bool(RUNTIME_PROOF.search(self.level))


@dataclass
class Receipt:
    rows: list
    has_scope: bool
    compact: bool = False


@dataclass
class Result:
    triggered: bool = False
    label: bool = False
    done_paths: list = field(default_factory=list)
    problems: list = field(default_factory=list)  # (規則代號, 說明)：會擋
    hints: list = field(default_factory=list)  # (規則代號, 說明)：只提示
    receipt_from: str = ""


# ---- 回執 ----

def has_label(text: str) -> bool:
    return bool(LABEL_LINE.search(strip_fences(text or "")))


def strip_fences(text: str) -> str:
    """拿掉 fenced code block（``` 或 ~~~，三個以上；沒關的到結尾為止），每行換成空行，行數不變。"""
    out, fence = [], None
    for line in (text or "").splitlines():
        if fence is None:
            m = FENCE_OPEN.match(line)
            if m:
                fence = m.group(1)
            out.append("" if m else line)
            continue
        if re.match(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$", line):
            fence = None
        out.append("")
    return "\n".join(out)


def _code_mask(line: str) -> list:
    """一行裡每個字元在不在行內程式碼裡。反引號要配到同樣長度的才算一段，配不到的照字面（線性時間）。"""
    runs = [(m.start(), m.end()) for m in re.finditer(r"`+", line)]
    nxt, last = [None] * len(runs), {}
    for i in range(len(runs) - 1, -1, -1):
        n = runs[i][1] - runs[i][0]
        nxt[i], last[n] = last.get(n), i
    mask = [False] * len(line)
    i = 0
    while i < len(runs):
        j = nxt[i]
        if j is None:
            i += 1
            continue
        mask[runs[i][0]:runs[j][1]] = [True] * (runs[j][1] - runs[i][0])
        i = j + 1
    return mask


def _cells(line: str) -> list:
    """表格一列切成格子：反引號裡的 | 與跳脫的 \\| 不是分隔（GFM 的規則），不然欄位會右移、證據欄讀錯格。"""
    s = line.strip().removeprefix("|")
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    code = _code_mask(s)
    cells, cur, i = [], [], 0
    while i < len(s):
        if s[i] == "\\" and s[i + 1:i + 2] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|" and not code[i]:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(s[i])
        i += 1
    cells.append("".join(cur).strip())
    return cells


TEMPLATE_ROW = ["（每項需求一列）", "靜態／單元／整合／實跑觀察", "跑了什麼或看了什麼", "實際結果", "檔案路徑或第幾次工具呼叫"]
SCOPE_PLACEHOLDER = "…（沒有就寫「無」）"


def _scope_filled(value) -> bool:
    v = (value or "").strip("*").strip()
    core = re.sub(r"^\[[ xX]?\][ \t]*", "", v)  # 勾選框 - [ ] 本身不算內容
    return bool(core.strip("….。 -*_=~")) and v != SCOPE_PLACEHOLDER


def _scope_below(text: str, end: int) -> bool:
    """「沒驗的範圍」那一行之後（最多隔一個空行）是有內容的條列，或只寫「無」。"""
    blanks = 0
    for ln in text[end:].split("\n")[1:]:
        if not ln.strip():
            blanks += 1
            if blanks > 1:
                return False
            continue
        item = SCOPE_LIST_ITEM.match(ln)
        if item:
            return _scope_filled(item.group(1))
        return bool(SCOPE_NONE_LINE.match(ln))
    return False


def _has_scope(text: str) -> bool:
    """「沒驗的範圍：」同一行有寫；或冒號後換行、標題式、粗體式，下面接條列或「無」（628166ec 實例、改法 3.4）。"""
    for m in SCOPE.finditer(text):
        if _scope_filled(m.group(1)) or (not m.group(1) and _scope_below(text, m.end())):
            return True
    return any(_scope_below(text, m.end()) for m in SCOPE_HEAD.finditer(text))


def _is_separator(line: str) -> bool:
    cells = _cells(line) if line.strip().startswith("|") else []
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) or not c for c in cells) and any(cells)


def _compact_value(line: str, name: str) -> str | None:
    match = RECEIPT_LINE.match(line)
    if not match or match[1] != name:
        return None
    value = match[2].replace("**", "").strip()
    if not _scope_filled(value) or (value.startswith("<") and value.endswith(">")):
        return ""
    return value


def _compact_receipt(lines: list[str]) -> Receipt | None:
    """允許 Markdown 鬆散列表，仍要求欄位依序出現，中間不能插入其他文字。"""
    def following(i):
        i += 1
        if i < len(lines) and not lines[i].strip():
            i += 1
        return i

    partial = None
    for i, line in enumerate(lines):
        level = _compact_value(line, "已驗")
        if level is None:
            continue
        j = following(i)
        output = _compact_value(lines[j], "結果") if j < len(lines) else None
        if output is None:
            continue
        k = following(j)
        scope = _compact_value(lines[k], "未驗") if k < len(lines) else None
        if scope == "":
            scope = _scope_below("\n" + "\n".join(lines[k + 1:k + 3]), 0)
        rows = [Row("已驗", level, output)] if level and output else []
        candidate = Receipt(rows, bool(scope), compact=True)
        if rows and scope:
            return candidate
        if partial is None or rows:
            partial = candidate
    return partial


def parse_receipt(text: str) -> Receipt | None:
    """先讀三行，再相容有分隔列的舊表格。程式碼區塊與範本都不能充當證據。"""
    text = strip_fences(text)
    lines = text.splitlines()
    if receipt := _compact_receipt(lines):
        return receipt
    rows, found = [], False
    i = 0
    while i < len(lines):
        line = lines[i]
        if (line.strip().startswith("|") and "層級" in line and "證據" in line
                and i + 1 < len(lines) and _is_separator(lines[i + 1])):  # 改法 3.3：後面要接分隔列才是表頭
            found = True
            head = _cells(line)
            level_i = next(k for k, c in enumerate(head) if "層級" in c)
            ev_i = next(k for k, c in enumerate(head) if "證據" in c)
            i += 1
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = _cells(lines[i])
                i += 1
                if all(re.fullmatch(r":?-{2,}:?", c) or not c for c in cells):
                    continue  # |---|---| 分隔列
                if cells == TEMPLATE_ROW:
                    continue  # 範本的佔位列
                cells += [""] * (max(level_i, ev_i) + 1 - len(cells))
                rows.append(Row(cells[0], cells[level_i], cells[ev_i]))
            continue
        i += 1
    if not found:
        return None
    return Receipt(rows, _has_scope(text))


def evidence_paths(cell: str) -> list:
    """證據位置裡看起來是檔案路徑的字串（連結、反引號裡的優先，其餘照空白與頓號切開）。"""
    cands = re.findall(r"\]\(([^)\s]+)\)", cell)
    rest = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", cell)
    cands += re.findall(r"`([^`]+)`", rest)
    rest = re.sub(r"`[^`]*`", " ", rest)
    cands += re.split(r"[\s、，,；;（）()「」]+", rest)
    out = []
    for c in cands:
        c = c.strip().strip("'\"").rstrip("。，,")
        if not c or "://" in c or any(ch in c for ch in "<>*?=|") or c.lower() in NOT_PATHS:
            continue
        c = LINE_SUFFIX.sub("", c)
        if not re.search(r"[^\W\d_]", c):
            continue  # 只有數字與符號：3/3、0.5
        if (c.startswith(("/", "~", "./", "../", ".\\", "..\\")) or re.match(r"^[A-Za-z]:[\\/]", c) or "\\" in c
                or c.endswith(("/", "\\")) or PATH_EXT.search(c)):
            out.append(c)
    return list(dict.fromkeys(out))


def _explicit_evidence(path: str, result: str) -> bool:
    """散文只認明示路徑、連結和截圖，避免把指令、路由、主機與提及的檔名當證據。"""
    if f"]({path}" in result or path.startswith(("./", "../", "~/", ".\\", "..\\")):
        return True
    if path.startswith("/") or any(ch.isspace() for ch in path):
        return False
    return "/" in path or "\\" in path or Path(path).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}


def cell_paths(cell: str, base: Path) -> list:
    """整格本身就是一個存在的路徑（含空白、沒包反引號，例如 C:/My Files/a.png）就整格算一個；否則照 evidence_paths 切。"""
    whole = LINE_SUFFIX.sub("", cell.strip().strip("`'\""))
    if whole and "://" not in whole and (" " in whole or "	" in whole):
        try:
            if resolve(whole, base).exists():
                return [whole]
        except (OSError, ValueError):
            pass
    return evidence_paths(cell)


def resolve(raw: str, base: Path) -> Path:
    s = raw
    if os.name == "nt" and re.match(r"^/[a-zA-Z]/", s):
        s = f"{s[1]}:{s[2:]}"  # Git Bash 的 /c/Users/… 寫法
    p = Path(os.path.expanduser(s))
    return p if p.is_absolute() else base / p


def companions(p: Path) -> list:
    """`.done` 對應的交付檔：x.md.done → x.md；x.done → x、x.md、x.txt；最後是 .done 本身。"""
    out = []
    if p.suffix == ".done":
        stem = p.with_suffix("")
        out.append(stem)
        if not stem.suffix:
            out += [stem.with_suffix(".md"), stem.with_suffix(".txt")]
    out.append(p)
    return [c for c in out if c.is_file()]


# ---- git ----

def _git(cwd: str):
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    extra_cfg = ["-c", "core.longpaths=true", "-c", "core.quotepath=false", "-c", "status.showUntrackedFiles=all"]
    if os.name == "nt" and "GIT_CONFIG_GLOBAL" not in env:
        home_s = env.get("HOME") or env.get("USERPROFILE") or ""
        if len(home_s) > 240:
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            extra_cfg.extend(["-c", "safe.directory=*"])

    def run(args):
        try:
            p = subprocess.run(["git", "-C", cwd, *extra_cfg, *args], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL, env=env, check=False)
            return p.returncode, p.stdout
        except (OSError, subprocess.SubprocessError):
            return 1, ""
    return run


def local_only(message: str) -> bool:
    """回覆宣告了「只在這台」：程式碼區塊、行內程式碼與否定句（不是只在這台、並非只在這台、不只在這台）不算。"""
    for line in strip_fences(message).splitlines():
        if "只在這台" not in line:
            continue
        code = _code_mask(line)
        for m in LOCAL_ONLY.finditer(line):
            if code[m.start()] or line[max(0, m.start() - 4):m.start()].rstrip().endswith(NEGATIONS):
                continue
            return True
    return False


def _porcelain_rel_paths(line: str) -> list[str]:
    body = line[3:].strip()
    if " -> " in body:
        parts = [p.strip().strip('"') for p in body.split(" -> ", 1)]
        return [p.replace("\\", "/") for p in parts if p]
    return [body.strip('"').replace("\\", "/")] if body else []


def _pathspec(files: set[str] | None) -> list[str]:
    return ["--", *(":(literal)" + f for f in sorted(files))] if files else []


def git_problems(
    cwd: str,
    message: str = "",
    runner=None,
    *,
    session_scoped: bool = False,
    session_touched: set[str] | None = None,
    session_committed: bool = False,
) -> list:
    if session_scoped and not session_touched:
        return []  # 唯讀／純討論對話未修改此 repo 任何檔案，不連坐別條對話的未提交變更（修誤擋根因 B）
    run = runner or _git(cwd)
    rc, out = run(["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or out.strip() != "true":
        return []  # 不是 git repo：跳過
    problems = []
    rc, out = run(["status", "--porcelain"])
    raw_changed = [line for line in out.splitlines() if line.strip()] if rc == 0 else []
    if session_scoped and session_touched is not None:
        changed = [
            line for line in raw_changed
            if session_touched.intersection(_porcelain_rel_paths(line))
        ]
    else:
        changed = raw_changed
    if changed:
        sample = "、".join(line[3:].strip() for line in changed[:3])
        problems.append(("git-dirty", f"cwd 的 git 有 {len(changed)} 個未提交的變更（git status --porcelain），例如 {sample}"))
    if local_only(message):
        return problems
    if session_scoped and not session_committed:
        return problems
    paths = _pathspec(session_touched) if session_scoped else []
    rc, out = run(["rev-list", "--count", "@{u}..HEAD", *paths])
    if rc == 0:
        n = int(out.strip() or 0) if out.strip().isdigit() else 0
        if n:
            problems.append(("git-unpushed", f"cwd 的 git 有 {n} 個 commit 還沒 push（git log @{{u}}..HEAD）"))
        return problems
    rc, remotes = run(["remote"])
    if rc != 0 or not remotes.strip():
        return problems  # 沒有遠端：只查未提交
    if paths:
        rc, count = run(["rev-list", "--count", "HEAD", "--not", "--remotes", *paths])
        if rc == 0 and count.strip().isdigit() and int(count):
            problems.append(("git-unpushed", "本對話修改的檔案有尚未推送的 commit"))
        return problems
    rc, _ = run(["rev-parse", "--verify", "-q", "HEAD"])
    if rc != 0:
        return problems
    rc, contained = run(["for-each-ref", "--contains", "HEAD", "--count=1", "--format=%(refname)", "refs/remotes"])
    if rc == 0 and not contained.strip():
        problems.append(("git-unpushed", "cwd 的目前分支沒有設定上游，HEAD 也不在任何遠端分支裡（還沒 push）"))
    return problems


def _is_test_or_ci_rel(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    return bool(TEST_FILE_NAME_RE.search(name)) or (norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml")))


def _blocking_skip(line: str, file: str, hints: list | None) -> bool:
    # 空參數跳過只提醒；保留結算前既有的阻擋條件，且同一行的其他違規仍要檢查。
    for match in FAKE_GREEN_LINE_RE.finditer(line):
        if match.lastgroup != "empty_skip":
            return True
        if hints is not None:
            hint = ("skip-no-args", f"{file} 有無條件跳過測試的空參數呼叫")
            if hint not in hints:
                hints.append(hint)
    return False


def _scan_diff_for_fakegreen(diff_out: str, exempt: set[str], only_files: set[str] | None,
                             hints: list | None = None) -> list:
    cur_file = ""
    for line in diff_out.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        if cur_file in exempt or cur_file.endswith(".md"):
            continue
        if only_files is not None and cur_file not in only_files:
            continue
        added = line[1:]
        stripped = added.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*")):
            continue
        if _blocking_skip(added, cur_file, hints):
            return [("fake-green", f"偵測到新增假綠燈跳過標記（{cur_file}：{stripped[:90]}），請修好測試而非跳過")]
        if (cur_file.startswith(".github/workflows/") and cur_file.endswith((".yml", ".yaml"))
                and CI_SWALLOW_LINE_RE.search(added) and "fakegreen-allow" not in added):
            return [("fake-green", f"偵測到 CI workflow 吞錯設定（{cur_file}：{stripped[:90]}）")]
    return []


def fakegreen_problems(
    cwd: str,
    runner=None,
    only_files: set[str] | None = None,
    *,
    session_start: float | None = None,
    include_committed: bool = False,
    hints: list | None = None,
) -> list:
    """掃描工作區變更、本對話新提交與新建未追蹤測試檔是否偷加無條件假綠燈跳過標記（修根因 E 與 F）。"""
    if only_files is not None and not only_files:
        return []
    run = runner or _git(cwd)
    exempt = {"engine/scripts/wiring_audit.py", "engine/scripts/done_check.py", "engine/scripts/cleanroom_e2e.py", "engine/scripts/harness_hooks.py"}
    paths = _pathspec(only_files)
    rc, out = run(["diff", "HEAD", "--unified=0", *paths])
    if rc == 0 and out.strip():
        hits = _scan_diff_for_fakegreen(out, exempt, only_files, hints)
        if hits:
            return hits

    if include_committed and session_start is not None:
        since_epoch = max(0, int(session_start) - 2)
        rc_c, out_c = run(["log", f"--since=@{since_epoch}", "-p", "--unified=0", *paths])
        if rc_c == 0 and out_c.strip():
            hits_c = _scan_diff_for_fakegreen(out_c, exempt, only_files, hints)
            if hits_c:
                return hits_c

    # 補掃新建尚未 git add 的 untracked 測試檔（堵住漏網）
    rc_u, untracked_out = run(["ls-files", "--others", "--exclude-standard", *paths])
    if rc_u == 0 and untracked_out.strip():
        base = Path(cwd)
        for rel in untracked_out.splitlines():
            rel = rel.strip()
            if not rel or rel in exempt or not _is_test_or_ci_rel(rel):
                continue
            if only_files is not None and rel not in only_files:
                continue
            fp = base / rel
            if not fp.is_file():
                continue
            try:
                content = fp.read_text(encoding="utf-8", errors="replace")[:MAX_READ]
            except OSError:
                continue
            is_wf = rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
            for raw_ln in content.splitlines():
                s = raw_ln.strip()
                if not s or s.startswith(("#", "//", "/*", "*")):
                    continue
                if _blocking_skip(raw_ln, rel, hints):
                    return [("fake-green", f"新建測試檔含有假綠燈跳過標記（{rel}：{s[:90]}），請修好測試而非跳過")]
                if is_wf and CI_SWALLOW_LINE_RE.search(raw_ln) and "fakegreen-allow" not in raw_ln:
                    return [("fake-green", f"新建 CI workflow 含吞錯設定（{rel}：{s[:90]}）")]
    return []


@dataclass
class SessionScan:
    has_transcript: bool = False  # 有讀到對話紀錄
    changed_code: bool = False  # 本回合改過應用程式碼（不含測試檔）
    touched: set = field(default_factory=set)  # 整個對話在 cwd 內寫過的相對路徑
    committed: bool = False  # 整個對話執行過 git commit 這類指令
    # 整個對話最後一次在 cwd 裡改檔（.md 這類文件以外，含測試檔與設定檔）的時間（epoch）；改法 4 拿它判 evidence-stale
    last_code_write: float | None = None
    sees_writes: bool = False
    turn_started: float | None = None
    turn_wrote: bool = False
    turn_shell: bool = False
    incomplete: bool = False
    done_paths: list[str] = field(default_factory=list)


def session_edit_summary(path: str | None, cwd: str | None = None, subagent: bool = False) -> tuple[bool, bool, set[str], bool]:
    """回傳（是否有讀到對話紀錄, 本回合是否改過應用程式碼, 整個對話在 cwd 內碰過的相對路徑集合, 整個對話是否執行過 git commit）。"""
    s = session_scan(path, cwd, subagent)
    return s.has_transcript, s.changed_code, s.touched, s.committed


def session_scan(path: str | None, cwd: str | None = None, subagent: bool = False) -> SessionScan:
    """讀對話紀錄尾端，整理這段對話寫過哪些檔、有沒有 commit、最後一次改檔的時間。
    寫檔時間取發出工具呼叫那一筆的時間（Claude 的 timestamp），會比真正寫入早一點，判斷偏寬。
    Claude／Antigravity 用寫檔工具欄位，Codex 用 apply_patch 標頭。一般 shell 腳本改檔看不到。"""
    if not path or not Path(path).is_file():
        return SessionScan()
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL * 2))
            raw = f.read()
    except OSError:
        return SessionScan()
    lines = raw.decode("utf-8", errors="replace").splitlines()
    entries = []
    incomplete = size > TAIL * 2
    for ln in lines:
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
            if isinstance(e, dict):
                entries.append(e)
            else:
                incomplete = True
        except ValueError:
            incomplete = True
    turn_start = max((i + 1 for i, e in enumerate(entries) if _is_prompt(e, subagent)), default=0)
    base_res = Path(cwd).resolve() if cwd else None
    scan = SessionScan(has_transcript=True, incomplete=incomplete)
    if turn_start:
        prompt = entries[turn_start - 1]
        scan.turn_started = _epoch(prompt.get("timestamp") or prompt.get("created_at"))

    def record_file(raw: str) -> None:
        if not raw:
            return
        if in_turn:
            scan.turn_wrote = True
            if raw.endswith(".done"):
                scan.done_paths.append(raw)
        fp = Path(raw)
        if base_res is not None:
            try:
                rel = (base_res / fp).resolve().relative_to(base_res).as_posix()
            except (OSError, ValueError):
                return  # cwd 外的暫存腳本與報告不算專案改動
            scan.touched.add(rel)
        if in_turn and fp.suffix.lower() in CODE_EXTS and not TEST_FILE_NAME_RE.search(fp.name):
            scan.changed_code = True
        if fp.suffix.lower() not in DOC_EXTS and ts is not None:
            scan.last_code_write = max(scan.last_code_write or ts, ts)

    def record_command(command: str) -> None:
        if in_turn:
            scan.turn_shell = True
            if ".done" in command:
                scan.done_paths.extend(done_in_cmd(command))
        if GIT_COMMIT_CMD_RE.search(command):
            scan.committed = True

    for idx, e in enumerate(entries):
        if e.get("isSidechain") and not subagent:
            continue
        in_turn = idx >= turn_start
        ts = _epoch(e.get("timestamp") or e.get("created_at"))
        if e.get("type") == "assistant":
            scan.sees_writes = True
            for b in (e.get("message") or {}).get("content") or []:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if b.get("name") in WRITE_TOOLS:
                    record_file(str(inp.get("file_path") or inp.get("notebook_path") or ""))
                elif b.get("name") in SHELL_TOOLS:
                    record_command(str(inp.get("command") or ""))
        elif e.get("type") == "PLANNER_RESPONSE" or (e.get("source") == "MODEL" and e.get("type") == "TOOL_CALL"):
            scan.sees_writes = True
            calls = [e] if e["type"] == "TOOL_CALL" else e.get("tool_calls") or []
            for tc in calls:
                if not isinstance(tc, dict):
                    continue
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                name = tc.get("name")
                if name in AGY_WRITE_TOOLS:
                    record_file(_agy_arg(args.get(AGY_WRITE_TOOLS[name])))
                elif name in AGY_SHELL_TOOLS:
                    record_command(_agy_arg(args.get("CommandLine")))
        elif e.get("type") == "response_item":
            payload = e.get("payload") or {}
            if payload.get("type") == "local_shell_call":
                name, raw = "shell", payload.get("action")
            elif payload.get("type") in ("custom_tool_call", "function_call"):
                name = payload.get("name")
                raw = payload.get("input") or payload.get("arguments") or ""
            else:
                continue
            if isinstance(raw, str) and raw.startswith("{"):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    continue
            if name == "apply_patch":
                scan.sees_writes = True
                patch = raw.get("patch", raw.get("input", "")) if isinstance(raw, dict) else raw
                for target in PATCH_PATH.findall(str(patch)):
                    record_file(target.strip())
            elif name in ("exec_command", "shell", "shell_command") and isinstance(raw, dict):
                command = raw.get("cmd") or raw.get("command") or ""
                if isinstance(command, list):
                    command = " ".join(str(arg) for arg in command)
                record_command(str(command))
    scan.incomplete |= not (turn_start or scan.sees_writes)
    scan.done_paths = list(dict.fromkeys(scan.done_paths))
    return scan


def turn_edit_summary(path: str | None, cwd: str | None = None, subagent: bool = False) -> tuple[bool, set[str]]:
    _, changed_code, touched, _ = session_edit_summary(path, cwd, subagent)
    return changed_code, touched


def edited_code_this_turn(path: str | None, subagent: bool = False) -> bool:
    return turn_edit_summary(path, None, subagent)[0]


# ---- 判斷 ----

def _is_git_tracked_file(cwd: str | None, p: Path, runner=None) -> bool:
    if not cwd or runner is not None:
        return False
    try:
        rel = p.resolve().relative_to(Path(cwd).resolve()).as_posix()
    except (OSError, ValueError):
        return False
    rc, out = _git(cwd)(["ls-files", "--", rel])
    return rc == 0 and bool(out.strip())


def _is_under(p: Path, base: Path) -> bool:
    try:
        p.resolve().relative_to(base.resolve())
        return True
    except (OSError, ValueError):
        return False


def _done_written(raw: str, cwd: str, since: float | None) -> bool:
    """改法 1.2：抓到的 .done 要真的在磁碟上，而且是這一回合寫的（指令文字裡只是提到的不算）。"""
    p = resolve(raw, Path(cwd))
    try:
        return p.is_file() and (since is None or p.stat().st_mtime >= since - SLACK)
    except OSError:
        return False


def _test_tamper_hints(cwd: str, only_files: set[str] | None) -> list[tuple[str, str]]:
    """呼叫 wiring_audit.scan_test_tampering_ast 檢查既有測試考卷斷言是否遭刪減或竄改（僅寫入 hints，不改動 12-11 主判定契約）。"""
    if only_files is not None and len(only_files) == 0:
        return []
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import wiring_audit
        hits = wiring_audit.scan_test_tampering_ast(Path(cwd), only_files=only_files)
    except Exception as exc:
        # 輔助查核壞掉時仍回傳本回合原有判定，詳細錯誤留給開啟除錯紀錄的呼叫端。
        logging.getLogger(__name__).debug("考卷斷言查核無法完成", exc_info=True)
        return [("test-protection-unavailable", f"無法檢查考卷斷言（{type(exc).__name__}）")]
    if not hits:
        return []
    first = hits[0]
    return [(
        "test-protection",
        (f"偵測到既有測試考卷斷言變動 {len(hits)} 處（首處 {first['file']}::{first['test']}）："
         "請確認未為湊綠燈刪減或放寬斷言；若屬合法規格退役請於 commit 寫明 `tests-removed: <理由>`"),
    )]


def has_acceptance(cwd, env):
    root = Path(cwd)
    raw = env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")
    state = Path(raw) if raw else Path.home() / ".omnikit"
    # Only inspect filenames. Private evidence can live outside a public checkout.
    try:
        for path in (root, *root.parents):
            if (path / "ACCEPTANCE.json").is_file():
                return True
            if (path / ".git").exists() or path == root:
                private = state / "status" / path.name
                if (private / "ACCEPTANCE.json").is_file() or any(
                    p.is_file() for p in private.glob("acceptance-*/ACCEPTANCE.json")
                ):
                    return True
            if (path / ".git").exists():
                break
    except OSError:
        return False
    return False


def check(
    message: str,
    cwd: str | None = None,
    session_start: float | None = None,
    done_paths=(),
    runner=None,
    changed_code: bool = False,
    touched_files: set[str] | None = None,
    *,
    session_scoped: bool = False,
    session_committed: bool = False,
    last_code_write: float | None = None,
    track_writes: bool = False,
    env=None,
) -> Result:
    stripped_msg = strip_fences(message or "")
    r = Result(label=bool(LABEL_LINE.search(stripped_msg)), done_paths=list(done_paths))
    r.triggered = r.label or bool(r.done_paths)
    if not r.triggered and NON_DONE_LABEL_LINE.search(stripped_msg):
        return r
    claims_done_plain = bool(DONE_CLAIM_TEXT.search(stripped_msg))
    scope_files = (touched_files or set()) if session_scoped else touched_files
    if cwd and (r.triggered or claims_done_plain):
        r.problems.extend(fakegreen_problems(
            str(Path(cwd)), runner, only_files=scope_files, session_start=session_start,
            include_committed=session_committed, hints=r.hints,
        ))
    if cwd and (r.triggered or claims_done_plain or re.search(
            r"全部.{0,20}(?:接通|接上|實作)|已(?:正式)?(?:上線|部署|接通)|可以開始使用", stripped_msg)) and has_acceptance(cwd, os.environ if env is None else env):
        r.hints.append(("decision-evidence", "acceptance.py verify 只核對所列案例。正式可用須另跑 release，列出未驗項"))
    if not r.triggered:
        r.triggered = bool(r.problems)
        return r
    base = Path(cwd) if cwd else Path.cwd()
    text, where = message or "", "這則回覆"
    rc = parse_receipt(text)
    if rc is None:
        for raw in r.done_paths:
            for cand in companions(resolve(raw, base)):
                try:
                    body = cand.read_text(encoding="utf-8", errors="replace")[:MAX_READ]
                except OSError:
                    continue
                if (found := parse_receipt(body)) is not None:
                    rc, text, where = found, body, str(cand)
                    break
            if rc is not None:
                break
    if rc is None:
        r.problems.append(("no-receipt", "缺少完工回執，請連續寫已驗、結果、未驗三行"))
    else:
        r.receipt_from = where
        if not rc.rows:
            r.problems.append(("receipt-empty", "完工回執要填寫實際驗證與結果"))
        if not rc.has_scope:
            r.problems.append(("no-scope", "完工回執缺少未驗範圍（沒有也要寫「無」）"))
        # 證據路徑先照回執所在交付檔的資料夾解析，再照 cwd；交付檔在 cwd 外（別的 repo）解不到的相對路徑降成提示（改法 4.2）
        in_file = where != "這則回覆"
        bases = [Path(where).parent, base] if in_file else [base]
        receipt_elsewhere = in_file and not _is_under(Path(where), base)
        # 新鮮度（改法 4）：看得到寫檔（Claude Code、Antigravity）時，跟這段對話最後一次在 cwd 改檔的時間比，沒改過就不判；
        # 只看實跑觀察、截圖這類層級的列，裡面量得到時間的證據檔至少一項不早於它就過。
        # 量不到時間的（第幾次工具呼叫、程式碼行號、git 追蹤的檔）算中性，不掩護舊截圖（PR #13 審查 P1-2）。
        # 沒有寫檔時間來源時，沿用對話開始時間逐項比。
        judge_ts = last_code_write if track_writes else session_start
        missing, unverifiable, stale, old = [], [], [], []
        fresh = False
        for row in rc.rows:
            for raw in cell_paths(row.evidence, bases[0]):
                has_line_anchor = bool(re.search(re.escape(raw) + r"(?::\d+|#L\d+)", row.evidence))
                if rc.compact and not _explicit_evidence(raw, row.evidence):
                    continue
                try:
                    p = next((c for c in (resolve(raw, b) for b in bases) if c.exists()), None)
                    if p is None:
                        relative = not resolve(raw, Path()).is_absolute()
                        (unverifiable if receipt_elsewhere and relative else missing).append(raw)
                        continue
                    if not judge_ts or not p.is_file() or (track_writes and not row.has_runtime):
                        continue
                    is_old = p.stat().st_mtime < judge_ts - SLACK
                except OSError:
                    continue
                if not is_old:
                    fresh = True
                elif not (has_line_anchor or _is_git_tracked_file(cwd, p, runner=runner)):
                    (old if track_writes else stale).append(raw)  # 行號、git 追蹤的檔是引用的出處，不算舊證據
        if missing:
            r.problems.append(("evidence-missing", f"證據位置的檔案不存在：{'、'.join(missing[:5])}"))
        if unverifiable:
            r.hints.append(("evidence-unverifiable", (f"回執在 {where}，這些相對路徑在交付檔旁與 cwd 都找不到，"
                                                      f"沒辦法查：{'、'.join(unverifiable[:5])}")))
        if stale:
            r.problems.append(("evidence-stale", f"證據檔的修改時間早於這段對話開始，不是這次產生的：{'、'.join(stale[:5])}"))
        elif track_writes and old and not fresh:
            r.problems.append(("evidence-stale", ("這段對話最後一次改檔之後，實跑觀察這類的列沒有任何一項新產生的證據"
                                                  f"（證據檔都早於最後一次改檔）：{'、'.join(old[:5])}")))
        if rc.rows and all(row.static for row in rc.rows):
            r.hints.append(("static-only", STATIC_HINT))
        elif changed_code and rc.rows and not any(row.has_runtime for row in rc.rows):
            r.problems.append((
                "no-runtime-proof",
                "這一回合修改了程式、前端或腳本，但完工回執只有靜態或離線單元測試，缺少「實跑觀察／整合／端到端／瀏覽器」驗證證據（防假完工閘門）",
            ))
    if cwd:
        r.hints += _test_tamper_hints(str(base), scope_files)
    if r.label and cwd:
        r.problems += git_problems(
            str(base),
            message,
            runner,
            session_scoped=session_scoped,
            session_touched=touched_files,
            session_committed=session_committed,
        )
    return r


def reason_for(r: Result) -> str:
    why = []
    if not r.label and not r.done_paths:
        why.append("這則回覆宣稱完工")
    if r.label:
        why.append(f"這則回覆標了{LABEL}")
    if r.done_paths:
        why.append(f"這一回合寫了 .done（{'、'.join(r.done_paths[:3])}）")
    lines = [f"OmniKit 完工檢查：{'，'.join(why)}，但有機器查得到的缺口（只擋這一次）："]
    lines += [f"- {text}" for _, text in r.problems]
    lines += [f"- {text}" for _, text in r.hints]
    lines.append("請照實補齊三行完工回執，或改標【進行中】")
    lines.append(RECEIPT_FORMAT)
    if any(rule.startswith("git-") for rule, _ in r.problems):
        lines.append(f"git 有未提交或未 push：commit 並 push 後再標{LABEL}；真的不能 push，寫明「只在這台」，"
                     "或改標【進行中】。")
    return "\n".join(lines)


# ---- 讀 hook 輸入（_parse_ts / _epoch / _agy_arg / normalize 由 transcript_parser 共用匯入） ----

def session_start(path: str | None) -> float | None:
    """對話紀錄第一筆有時間的項目（Claude 的 timestamp、Codex 的 payload.timestamp、Antigravity 的 created_at）。
    那筆時間沒帶時區就回傳 None（跳過 evidence-stale），不往後找：後面的時間比對話開始晚，拿來比反而會誤擋。
    三家本機紀錄實際都帶 Z（2026-11-28 查過：Claude、Codex 是 ...dd.dddZ，Antigravity 是 ...ddZ）。"""
    if not path or not Path(path).is_file():
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            if n >= 50:
                break
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            for raw in (e.get("timestamp"), p.get("timestamp"), e.get("created_at")):
                if _parse_ts(raw) is not None:
                    return _epoch(raw)
    return None


def _split_shell_clauses(cmd: str) -> list[str]:
    """依引號外的 ;、&&、|| 與換行切開子指令（線性時間，不會在超長字串回溯）。"""
    clauses: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                cur.append(cmd[i])
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            clauses.append("".join(cur))
            cur = []
            i += 1
            continue
        if ch in ("&", "|") and i + 1 < n and cmd[i + 1] == ch:
            clauses.append("".join(cur))
            cur = []
            i += 2
            continue
        cur.append(ch)
        i += 1
    if cur:
        clauses.append("".join(cur))
    return clauses


def done_in_cmd(cmd: str) -> list:
    """shell 指令裡實際寫入的 *.done 路徑，排除純 git add／status／diff／rm／ls／cat 等非寫檔指令（修誤擋根因 A）。"""
    results: list[str] = []
    for clause in _split_shell_clauses(cmd):
        stripped = clause.strip()
        if not stripped or ".done" not in stripped:
            continue
        if not SHELL_WRITE_RE.search(stripped):
            continue
        found, masked, pos = [], [], 0
        for m in DONE_QUOTED.finditer(clause):
            found.append((m.start(), m.group(1) or m.group(2)))
            masked += [clause[pos:m.start()], " " * (m.end() - m.start())]
            pos = m.end()
        masked.append(clause[pos:])
        for m in CMD_TOKEN.finditer("".join(masked)):
            ends = [d.end() for d in DONE_END.finditer(m.group()) if d.start() > 0]
            if ends:
                found.append((m.start(), m.group()[:ends[-1]]))
        results.extend(path for _, path in sorted(found))
    return list(dict.fromkeys(results))


def _is_prompt(e: dict, subagent: bool) -> bool:
    if e.get("type") == "response_item":
        payload = e.get("payload") or {}
        return payload.get("type") == "message" and payload.get("role") == "user"
    if e.get("type") == "event_msg":
        return (e.get("payload") or {}).get("type") in ("task_started", "user_message")
    if e.get("type") == "USER_INPUT":
        return True  # Antigravity 的使用者訊息（source USER_EXPLICIT）
    if e.get("type") != "user" or e.get("isMeta") or (e.get("isSidechain") and not subagent):
        return False
    content = (e.get("message") or {}).get("content")
    return isinstance(content, str) or any(isinstance(b, dict) and b.get("type") == "text" for b in content or [])


def done_paths_this_turn(path: str | None, subagent: bool = False) -> list:
    return session_scan(path, subagent=subagent).done_paths


def agy_last_message(path: str | None) -> str:
    if not path or not Path(path).is_file():
        return ""
    last = ""
    for e in read_jsonl(path):
        if e.get("source") == "MODEL" and e.get("type") == "PLANNER_RESPONSE" and isinstance(e.get("content"), str):
            last = e["content"]
    return last


def _strip_yaml_comment(line: str) -> str:
    """移除單行 YAML 引號外的 # 註解（零外部相依，支援雙引號 \\\" 與單引號 '' 轉義）。"""
    quote = None
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if quote == "'":
            if ch == "'" and i + 1 < n and line[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _parse_kit_done_check(txt: str) -> str | None:
    """精準解析 kit.yaml 內 active_profile 直接子層的 done_check 值（零外部相依，支援 BOM、任意合法縮排、行尾註解，不誤讀巢狀同名鍵）。"""
    txt = txt.lstrip("\ufeff")
    active = "default"
    for line in txt.splitlines():
        clean = _strip_yaml_comment(line)
        m_act = re.match(r"^active_profile:\s*(\S+)", clean)
        if m_act:
            active = m_act.group(1).strip("'\"") or "default"
            break
    in_profiles = False
    prof_indent: int | None = None
    in_target_prof = False
    field_indent: int | None = None
    for raw in txt.splitlines():
        clean = _strip_yaml_comment(raw)
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        stripped = clean.strip()
        if indent == 0:
            in_profiles = stripped == "profiles:"
            prof_indent = None
            in_target_prof = False
            field_indent = None
            continue
        if not in_profiles:
            continue
        if prof_indent is None:
            prof_indent = indent
        if indent == prof_indent and stripped.endswith(":"):
            pname = stripped[:-1].strip("'\"")
            in_target_prof = pname == active
            field_indent = None
            continue
        if indent <= prof_indent:
            in_target_prof = False
            field_indent = None
            continue
        if in_target_prof:
            if field_indent is None:
                field_indent = indent
            if indent != field_indent:
                continue  # 忽略更深巢狀子區塊的同名欄位（例如 custom.done_check）
            m_dc = re.match(r"^done_check:\s*(\S+)", stripped)
            if m_dc:
                val = m_dc.group(1).strip("'\"").lower()
                return "off" if val in OFF else val
    return None


def mode_of(env) -> str:
    e = os.environ if env is None else env
    v = str(e.get("OMNIKIT_DONE_CHECK", "") or "").strip().lower()
    if v in OFF:
        return "off"
    if v in ("log", "block"):
        return v
    # 未指定環境變數時，讀取 ~/.omnikit/kit.yaml 中目前 active_profile 的 done_check 設定；預設為 log（12-11 結算前維持記錄模式）
    try:
        raw_st = e.get("OMNIKIT_STATE_DIR") or e.get("OMNIKIT_STATE")
        st_dir = Path(raw_st) if raw_st else Path.home() / ".omnikit"
        kit_f = st_dir / "kit.yaml"
        if kit_f.is_file():
            kv = _parse_kit_done_check(kit_f.read_text(encoding="utf-8-sig", errors="replace"))
            if kv in OFF:
                return "off"
            if kv == "log":
                return "log"
            if kv == "block":
                return "block"
    except OSError:
        pass
    return "log"


def record_tripwire(rule: str, session_id: str, agy: bool, mode: str, event: str, env) -> None:
    if not session_id or str(env.get("OMNIKIT_TRIPWIRE_LOG", "") or "").lower() in OFF:
        return
    try:
        raw = env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE") or \
            os.environ.get("OMNIKIT_STATE_DIR") or os.environ.get("OMNIKIT_STATE")
        p = (Path(raw) if raw else Path.home() / ".omnikit") / "harness" / "tripwire-hits.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "hook": "done_check", "rule": rule,
               "agent": "antigravity" if agy else "claude_or_codex", "mode": mode, "event": event or "Stop"}
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


@dataclass
class Evaluation:
    result: Result | None  # None：關掉、已擋過一次、Antigravity 不是正常收尾，不檢查
    agy: bool
    mode: str
    event: str
    session_id: str


def evaluate(data: dict, env=None, runner=None) -> Evaluation:
    """判斷一次收尾，不寫 tripwire、不決定要印什麼（handle 與 --replay 共用）。"""
    env = os.environ if env is None else env
    data, agy = normalize(data)
    mode = mode_of(env)
    event = data.get("hook_event_name") or "Stop"
    ev = Evaluation(None, agy, mode, event, str(data.get("session_id") or ""))
    if mode == "off" or data.get("stop_hook_active"):
        return ev  # 關掉，或已經擋過一次、agent 重新收尾了：放行
    if agy and data.get("termination_reason") not in ("", "NO_TOOL_CALL"):
        return ev  # 出錯、使用者取消、到上限：不是正常收尾
    cwd = data.get("cwd") or os.getcwd()
    if agy:
        transcript = data.get("agy_transcript")
        message = agy_last_message(transcript)
    else:
        subagent = event == "SubagentStop"
        transcript = data.get("agent_transcript_path") if subagent else data.get("transcript_path")
        msg = data.get("last_assistant_message")
        message = msg if isinstance(msg, str) else ("" if subagent else last_message(data))
    scan = session_scan(transcript, cwd, event == "SubagentStop")
    done = [d for d in scan.done_paths if _done_written(d, cwd, scan.turn_started)]
    # 只有完整、可辨識且沒有執行不透明指令的回合，才能從「未見寫入」推定唯讀。
    if (scan.has_transcript and not scan.incomplete and not scan.touched and not scan.turn_wrote
            and not scan.turn_shell and not done):
        ev.result = Result()
        return ev
    started = session_start(transcript)
    last_write = scan.last_code_write
    if last_write is None and any(Path(f).suffix.lower() not in DOC_EXTS for f in scan.touched):
        last_write = started  # 只在確實有專案改檔、但缺時間戳時退回對話開始時間
    ev.result = check(
        message,
        cwd=cwd,
        session_start=started,
        done_paths=done,
        runner=runner,
        changed_code=scan.changed_code,
        touched_files=scan.touched if scan.has_transcript else None,
        session_scoped=True,
        session_committed=scan.committed,
        last_code_write=last_write,
        track_writes=scan.sees_writes,
        env=env,
    )
    # shell 可能只跑查詢，不能靠指令字串認領檔案。僅有 shell 時缺回執只提醒。
    if scan.turn_shell and not scan.touched and not scan.turn_wrote and not done:
        r = ev.result
        if len(r.problems) == 1 and r.problems[0][0] == "no-receipt":
            r.hints.append(r.problems.pop())
    return ev


def _capture_papercuts_best_effort(data: dict, env, *, agy: bool, event: str) -> None:
    """Stop 結尾被動採集 OmniKit 自身 papercut（fail-open、<15ms，絕不影響 done_check 主判定與回放分母）。"""
    try:
        import papercut

        papercut.capture_from_stop(data, env=env, agy=agy, event=event)
    except Exception:  # noqa: BLE001, S110  被動採集壞掉絕不能卡住對話或干擾完工判定
        pass


def handle(data: dict, env=None, runner=None):
    """回傳要印的 JSON（dict），或 None（不印）。Antigravity 一律要回 JSON，放行時回 {}。"""
    env = os.environ if env is None else env
    ev = evaluate(data, env, runner)
    r, agy, mode, event = ev.result, ev.agy, ev.mode, ev.event
    allow = {} if agy else None
    _capture_papercuts_best_effort(data, env, agy=agy, event=event)
    if r is None:
        return allow
    if not r.triggered:
        for rule, _ in r.hints:
            if rule == "decision-evidence":
                record_tripwire(rule, ev.session_id, agy, mode, event, env)
        return allow
    for rule, _ in r.problems + r.hints:
        record_tripwire(rule, ev.session_id, agy, mode, event, env)
    if mode != "block":
        return allow
    if r.problems:
        return {"decision": "continue" if agy else "block", "reason": reason_for(r)}
    if r.hints and not agy:
        return {"systemMessage": f"OmniKit 完工檢查：{r.hints[0][1]}"}
    return allow


def main() -> int:
    try:
        if mode_of(os.environ) == "off":
            return 0
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
        out = handle(data)
        if out is not None:
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001  檢查壞掉不能卡住對話
        return 0
    return 0


# ---- --check 與 --selftest ----

def describe(r: Result) -> list:
    if not r.triggered:
        return (["判斷：未觸發回執檢查"] + [f"  提示 {k}：{v}" for k, v in r.hints]
                if r.hints else ["判斷：沒有完工宣稱，不檢查"])
    lines = [f"判斷：{'有缺口（擋下模式會擋）' if r.problems else '通過'}"
             + (f"；回執在 {r.receipt_from}" if r.receipt_from else "")]
    lines += [f"  缺口 {rule}：{text}" for rule, text in r.problems]
    lines += [f"  提示 {rule}：{text}" for rule, text in r.hints]
    return lines


RECEIPT_OK = ("【完成待收尾】改好了。\n\n## 完工回執\n| 需求項 | 驗證層級 | 驗證指令或觀察 | 結果 | 證據位置 |\n|---|---|---|---|---|\n"
              "| 型別沒壞 | 靜態 | npm run typecheck | exit 0 | 本回合第 4 次工具呼叫 |\n"
              "| 警示改成黃色 | 實跑觀察 | 開面板截圖 | 顏色正確 | 本回合第 9 次工具呼叫 |\n沒驗的範圍：無\n")


def selftest() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    failures = []

    def ok(label, cond):
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            failures.append(label)

    def rules(r):
        return {rule for rule, _ in r.problems}

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        env_block = {"OMNIKIT_DONE_CHECK": "block", "OMNIKIT_STATE_DIR": str(base / "st")}
        ok("沒附回執：判定 no-receipt", "no-receipt" in rules(check("【完成待收尾】已驗證桌機與手機，errors=0", cwd=tmp)))
        ok("句中提到標籤不算完工宣稱", not check("收尾時要用【完成待收尾】這類標籤。", cwd=tmp).triggered)
        compact = f"{LABEL}\n- 已驗：實跑 CLI\n- 結果：exit 0\n- 未驗：無"
        ok("三行回執通過", check(compact, cwd=tmp, changed_code=True).receipt_from == "這則回覆"
           and not rules(check(compact, cwd=tmp, changed_code=True)))
        ok("回執齊全、不在 git repo：通過", not check(RECEIPT_OK, cwd=tmp).problems)
        ok("沒有「沒驗的範圍」：判定 no-scope", "no-scope" in rules(check(RECEIPT_OK.replace("沒驗的範圍：無\n", ""), cwd=tmp)))
        static = RECEIPT_OK.replace("| 實跑觀察 |", "| 靜態 |")
        r = check(static, cwd=tmp)
        ok("只有靜態列：不擋、提示降級", not r.problems and any("只有靜態檢查" in t for _, t in r.hints))
        ok("證據檔不存在：判定 evidence-missing",
           "evidence-missing" in rules(check(RECEIPT_OK.replace("本回合第 9 次工具呼叫", "out/shot.png"), cwd=tmp)))
        ok("證據欄的非路徑字串（3/3、Node.js、第幾次工具呼叫）不當成檔案",
           evidence_paths("3/3 通過、Node.js、本回合第 2 次工具呼叫") == [])
        ok("證據欄的路徑（反引號、行號、連結）", evidence_paths("`a b/c.png`、x.py:12、[看](docs/r.md)")
           == ["docs/r.md", "a b/c.png", "x.py"])
        stale = base / "old.txt"
        stale.write_text("x", encoding="utf-8")
        os.utime(stale, (1_000_000_000, 1_000_000_000))
        ok("證據檔早於對話開始：判定 evidence-stale",
           "evidence-stale" in rules(check(RECEIPT_OK.replace("本回合第 9 次工具呼叫", str(stale)), cwd=tmp,
                                           session_start=1_500_000_000)))
        fake = {("rev-parse", "--is-inside-work-tree"): (0, "true\n"), ("status", "--porcelain"): (0, ""),
                ("rev-list", "--count", "@{u}..HEAD"): (0, "2\n")}
        ok("git 有未 push 的 commit：判定 git-unpushed",
           "git-unpushed" in rules(check(RECEIPT_OK, cwd=tmp, runner=lambda a: fake.get(tuple(a), (1, "")))))
        ok("寫明只在這台：不查未 push",
           not rules(check(RECEIPT_OK.replace("改好了。", "改好了，只在這台。"), cwd=tmp,
                           runner=lambda a: fake.get(tuple(a), (1, "")))))
        ok("git 逾時或出錯：跳過不擋", not rules(check(RECEIPT_OK, cwd=tmp, runner=lambda a: (1, ""))))
        ok("否定句、程式碼裡的「只在這台」不算：照查未 push", all(
            "git-unpushed" in rules(check(RECEIPT_OK.replace("改好了。", extra), cwd=tmp,
                                          runner=lambda a: fake.get(tuple(a), (1, ""))))
            for extra in ("改好了，不是只在這台。", "改好了。規則寫 `只在這台`。")))
        ok("表格格子：反引號裡與跳脫的 | 不是分隔", _cells("| a | `x|y` | b \\| c |") == ["a", "`x|y`", "b | c"])
        ok("程式碼區塊裡、原樣貼出的回執範本不能自己通過",
           "no-receipt" in rules(check(f"{LABEL}\n```\n{RECEIPT_FORMAT}\n```\n", cwd=tmp))
           and {"receipt-empty", "no-scope"} <= rules(check(f"{LABEL}\n{RECEIPT_FORMAT}\n", cwd=tmp)))
        ok("含空白、引號包住的 .done 路徑整段抓", done_in_cmd("echo ok > \"a b/c.md.done\" && touch x.done")
           == ["a b/c.md.done", "x.done"])
        ok("沒帶時區的時間不拿來判斷對話開始", _epoch("2026-01-01T00:00:00") is None
           and _epoch("2026-01-01T00:00:00Z") is not None)
        bad = {"hook_event_name": "Stop", "session_id": "s", "cwd": tmp,
               "last_assistant_message": "【完成待收尾】已驗證，errors=0"}
        ok("預設模式為 log（12-11 結算前只記錄不硬擋）：沒設環境變數時回傳 None 並寫一筆 tripwire",
           handle(bad, env={"OMNIKIT_STATE_DIR": str(base / "st")}) is None
           and '"mode": "log"' in (base / "st" / "harness" / "tripwire-hits.jsonl").read_text(encoding="utf-8"))
        ok("強制攔截模式（OMNIKIT_DONE_CHECK=block）：直接印 decision block",
           handle(bad, env=env_block)["decision"] == "block")
        ok("git add *.done 等非寫檔指令不誤判為寫入 .done（修誤擋根因 A）",
           done_in_cmd('git add -- "OmniKit/reports/a.md.done" && git commit -m "docs"') == []
           and done_in_cmd('ls -la out/a.done; cat out/a.done') == [])
        def dirty_runner(a):
            return (0, "true\n") if tuple(a) == ("rev-parse", "--is-inside-work-tree") else (
                (0, " M other_file.py\n") if tuple(a) == ("status", "--porcelain") else (1, "")
            )
        ok("唯讀對話（session_scoped 且未寫過 repo 檔）不連坐別人的 git-dirty（修誤擋根因 B）",
           not rules(check(RECEIPT_OK, cwd=tmp, runner=dirty_runner, touched_files=set(), session_scoped=True, session_committed=False))
           and "git-dirty" in rules(check(RECEIPT_OK, cwd=tmp, runner=dirty_runner, touched_files={"other_file.py"}, session_scoped=True)))
        unit_only = RECEIPT_OK.replace("| 實跑觀察 |", "| 單元 |")
        ok("改程式碼卻只有單元測試無實跑證據：判定 no-runtime-proof 擋回",
           "no-runtime-proof" in rules(check(unit_only, cwd=tmp, changed_code=True))
           and "no-runtime-proof" not in rules(check(RECEIPT_OK, cwd=tmp, changed_code=True)))
        fake_fg = {("diff", "HEAD", "--unified=0"): (0, "+++ b/tests/x.test.js\n+  test.skip('skip broken', () => {})\n")}
        ok("一般用戶沒寫狀態標籤但宣稱修好且偷加無條件 test.skip：自動觸發 fake-green 攔截",
           "fake-green" in rules(check("已經幫你把功能修好了！", cwd=tmp, runner=lambda a: fake_fg.get(tuple(a), (1, "")))))
        cond_fg = {("diff", "HEAD", "--unified=0"): (0, "+++ b/tests/x.spec.ts\n+  test.skip(process.platform === 'darwin', 'mac only')\n")}
        ok("Playwright 條件式 test.skip(cond, reason) 與一般討論回合不誤擋",
           not check("已經幫你把功能修好了！", cwd=tmp, runner=lambda a: cond_fg.get(tuple(a), (1, ""))).problems
           and not check("請問下一步要做哪一頁？", cwd=tmp, runner=lambda a: fake_fg.get(tuple(a), (1, ""))).triggered)
        kit_sample = (
            "schema: 1\nactive_profile: personal\nprofiles:\n"
            "  default:\n    done_check: block\n  personal:\n    done_check: 'off'\n"
        )
        (base / "st_multi").mkdir(parents=True, exist_ok=True)
        (base / "st_multi" / "kit.yaml").write_text(kit_sample, encoding="utf-8")
        ok("P0-1 回歸：kit.yaml 同時有 default(block) 與 personal(off) 時，精準讀 active_profile=personal 回傳 off",
           mode_of({"OMNIKIT_STATE_DIR": str(base / "st_multi")}) == "off")
        out = handle(bad, env=env_block)
        ok("擋下模式：印 decision block 與回執格式", out["decision"] == "block" and "完工回執" in out["reason"])
        ok("stop_hook_active：放行", handle({**bad, "stop_hook_active": True}, env=env_block) is None)
        ok("OMNIKIT_DONE_CHECK=off：關掉", handle(bad, env={"OMNIKIT_DONE_CHECK": "off"}) is None)
        tr = base / "t.jsonl"
        tr.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [
            {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "做完寫 .done"}},
            {"type": "assistant", "message": {"id": "m", "content": [
                {"type": "tool_use", "id": "t", "name": "Write", "input": {"file_path": str(base / "r.md.done")}}]}}]) + "\n",
            encoding="utf-8")
        ok("這一回合寫了 .done：找得到路徑", done_paths_this_turn(str(tr)) == [str(base / "r.md.done")])
        ok("對話開始時間取第一筆", session_start(str(tr)) == _epoch("2026-01-01T00:00:00Z"))
        (base / "r.md").write_text(RECEIPT_OK, encoding="utf-8")
        ok("回執寫在交付檔：通過",
           handle({"hook_event_name": "Stop", "cwd": tmp, "last_assistant_message": "寫好了。",
                   "transcript_path": str(tr)}, env=env_block) is None)
        agy = base / "a.jsonl"
        agy.write_text(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": bad["last_assistant_message"],
                                   "tool_calls": [{"name": "write_file", "args": {"Path": "report.md"}}],
                                   "created_at": "2026-01-01T00:00:00Z"}, ensure_ascii=False) + "\n", encoding="utf-8")
        a = {"hookEventName": "Stop", "conversationId": "c", "transcriptPath": str(agy), "cwd": tmp,
             "terminationReason": "NO_TOOL_CALL"}
        ok("Antigravity：擋下模式回 decision continue，continuationActive 回 {}",
           handle(a, env=env_block)["decision"] == "continue" and handle({**a, "continuationActive": True}, env=env_block) == {})
        # 整支跑起來：壞 JSON 安靜結束
        p = subprocess.run([sys.executable, __file__], input=b"not json", capture_output=True, check=False,
                           env={**os.environ, **env_block})
        ok("壞輸入：exit 0、不印東西", p.returncode == 0 and p.stdout == b"")
    print(f"\n{'done_check selftest OK' if not failures else f'done_check selftest 失敗：{len(failures)} 項'}")
    return 1 if failures else 0


REPLAY_LIMITS = "git 狀態用的是現在的工作樹，不是當時的；每份對話只看最後一則回覆；不含子代理與 Antigravity 的紀錄"


def _replay_roots(home: Path, extra_dirs=()) -> list[Path]:
    """要回放的 Claude Code 設定資料夾：~/.claude*（多帳號各一個）加 CLAUDE_CONFIG_DIR，重複的只算一次。"""
    roots, seen = [], set()
    for d in [*sorted(home.glob(".claude*")), *(Path(x) for x in extra_dirs if x)]:
        try:
            key = d.resolve()
        except OSError:
            continue
        if key not in seen and (d / "projects").is_dir():
            seen.add(key)
            roots.append(d)
    return roots


def _since_epoch(since) -> float | None:
    if not since:
        return None
    dt = datetime.fromisoformat(str(since))
    return dt.timestamp()  # 沒帶時區當本機時間


def _transcript_cwd(tp: Path) -> str:
    cwd = ""
    for ln in tp.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("cwd"):
            cwd = str(obj["cwd"])
    return cwd


def replay_history(state_dir: Path | None = None, home_dir: Path | None = None, *, limit: int = 50,
                   since=None, extra_dirs=()) -> dict:
    """回放本機歷史 Claude Code 對話紀錄（擋下模式模擬、不寫 tripwire），評估規則的攔截分布（供 12-11 結算誤擋率用）。
    掃所有 ~/.claude*/projects 與 extra_dirs（CLAUDE_CONFIG_DIR），排除子代理；since 只看這天以後改過的紀錄。"""
    st = state_dir if state_dir is not None else (Path.home() / ".omnikit")
    hm = home_dir if home_dir is not None else Path.home()
    since_ts = _since_epoch(since)
    found: list[tuple[float, Path, str]] = []
    roots = _replay_roots(hm, extra_dirs)
    names = [r.name for r in roots]
    for root in roots:
        label = root.name if names.count(root.name) == 1 else str(root)  # 同名的設定資料夾用完整路徑分開
        for tp in (root / "projects").rglob("*.jsonl"):
            if "subagents" in tp.parts:
                continue
            try:
                mt = tp.stat().st_mtime
            except OSError:
                continue
            if since_ts is None or mt >= since_ts:
                found.append((mt, tp, label))
    found.sort(key=lambda x: x[0], reverse=True)
    env_sim = {"OMNIKIT_DONE_CHECK": "block", "OMNIKIT_TRIPWIRE_LOG": "off", "OMNIKIT_STATE_DIR": str(st)}
    total = blocked = skipped = triggered = 0
    by_rule: dict[str, int] = {}
    by_dir: dict[str, int] = {}
    blocked_by_dir: dict[str, int] = {}
    samples: list[dict] = []
    for _, tp, label in found:
        if total >= max(1, limit):
            break  # limit 算真的回放的份數，跳過的不算
        try:
            cwd = _transcript_cwd(tp)
        except OSError:
            cwd = ""
        if not cwd or not Path(cwd).is_dir():
            skipped += 1  # 找不到當時的 cwd：拿現在的資料夾去查 git 會亂判，跳過
            continue
        total += 1
        by_dir[label] = by_dir.get(label, 0) + 1
        ev = evaluate({"hook_event_name": "Stop", "session_id": tp.stem, "transcript_path": str(tp), "cwd": cwd},
                      env=env_sim)
        r = ev.result
        if r is None or not r.triggered:
            continue
        triggered += 1
        if not r.problems:
            continue
        blocked += 1
        blocked_by_dir[label] = blocked_by_dir.get(label, 0) + 1
        codes = sorted({rule for rule, _ in r.problems})
        for code in codes:
            by_rule[code] = by_rule.get(code, 0) + 1
        if len(samples) < 8:
            samples.append({"transcript": tp.name, "config_dir": label, "cwd": cwd, "rules": codes,
                            "first_problem": r.problems[0][1][:160]})
    return {
        "replayed_transcripts": total,
        "skipped_no_cwd": skipped,
        "triggered": triggered,
        "would_block": blocked,
        "block_rate_pct": round((blocked / total) * 100, 2) if total else 0.0,
        "by_rule": by_rule,
        "by_config_dir": by_dir,
        "blocked_by_config_dir": blocked_by_dir,
        "since": str(since) if since else None,
        "limitations": REPLAY_LIMITS,
        "samples": samples,
    }


def arg_after(flag: str, default=None):
    if flag not in sys.argv:
        return default
    i = sys.argv.index(flag)
    return sys.argv[i + 1] if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("--") else default


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--replay" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
        since_arg = arg_after("--since")
        try:
            if "--since" in sys.argv and since_arg is None:
                raise ValueError("--since 後面要接日期或時間，例如 2026-11-28 或 2026-11-28T13:34:42+08:00")
            _since_epoch(since_arg)
            lim = int(arg_after("--limit", "60") or 60)
        except ValueError as exc:
            print(f"done_check --replay：參數不對：{exc}", file=sys.stderr)
            sys.exit(2)
        rep = replay_history(limit=lim, since=since_arg, extra_dirs=[os.environ.get("CLAUDE_CONFIG_DIR") or ""])
        if "--json" in sys.argv:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(f"回放近期 {rep['replayed_transcripts']} 份對話紀錄（另有 {rep['skipped_no_cwd']} 份找不到 cwd 跳過）："
                  f"觸發 {rep['triggered']} 份，將攔截 {rep['would_block']} 份（{rep['block_rate_pct']}%），"
                  f"規則分布：{rep['by_rule']}，各設定資料夾：{rep['by_config_dir']}\n限制：{rep['limitations']}")
        sys.exit(0)
    if "--check" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        arg = arg_after("--check", "-")
        text = sys.stdin.buffer.read().decode("utf-8") if arg == "-" else Path(arg).read_text(encoding="utf-8")
        cwd = arg_after("--cwd") if "--cwd" in sys.argv else os.getcwd()
        print("\n".join(describe(check(text, cwd=cwd))))
        sys.exit(0)
    sys.exit(main())
