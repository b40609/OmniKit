# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 入口接線、刪舊孤兒與反假綠燈稽核器（防假完工閘門 G2＋G3，支援 OmniKit 自身與任意外部用戶專案）。

解決兩大「說完工卻一用就爆」病根：
1. 寫新漏接、刪舊留空（Unwired & Orphan Drift）：
   - 檢查名冊 default/trial 工具是否都有工作台接線；
   - 掃描活躍文件、SKILL.md、PowerShell/Shell 腳本與 GitHub Actions 引用的腳本與技能路徑是否真實存在。
2. 反假綠燈作弊（Anti-Fake-Green）：
   - 掃描 git diff 新增行是否偷加 .skip / xit / @pytest.mark.skip / @unittest.skip 或 CI `|| true` 繞過失敗。
   - 常駐共用規則（baseline.md、dispatch.md）內文改了，baseline.md 的「規則版本：」要跟著換（--staged 不檢查）。
   - 淨刪測試警告（只警告、不擋：不影響 ok 與 exit code，沒有 strict 模式）：同一檔案 diff 裡刪掉的測試定義與斷言
     （Python `def test_`、`assert`；JS／TS `it(`、`test(`、`expect(`）多於新增的就列出檔名與淨減數；
     掃描範圍內的 commit 訊息有 `tests-removed: <理由>`，或環境變數 OMNIKIT_TESTS_REMOVED=<理由> 就放行。
3. 支援 `--project <任意專案路徑>`：供所有裝了 OmniKit 的外部用戶透過 `omnikit-verify`（`/ok 驗收`）檢查自己的專案。

用法：
  uv run engine/scripts/wiring_audit.py [--json]                      稽核 OmniKit 自身 repo
  uv run engine/scripts/wiring_audit.py --project <路徑> [--json]      稽核任意用戶專案（抓假綠燈與斷頭檔案引用）
  uv run engine/scripts/wiring_audit.py --selftest
"""
from __future__ import annotations

import argparse
import ast
import codecs
import difflib
import functools
import io
import json
import operator
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]

# 假綠燈作弊特徵（只比對無條件跳過與獨佔標記，排除 Playwright `test.skip(cond, reason)` 與 `@pytest.mark.skipif` 條件式跳過）
FAKE_GREEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("test-skip-js", re.compile(r"\b(?:it|test|describe)\.skip\s*\(\s*(?:['\"`]|(?P<empty_skip>\)))")),
    ("xit-js", re.compile(r"\b(?:xit|xdescribe|xtest)\s*\(")),
    ("test-only-js", re.compile(r"\b(?:it|test|describe)\.only\s*\(")),
    ("test-todo-js", re.compile(r"\b(?:it|test)\.todo\s*\(")),
    ("pytest-skip-unconditional", re.compile(r"@pytest\.mark\.skip\b(?!if)")),
    ("unittest-skip", re.compile(r"@unittest\.skip\s*\(")),
)
CI_SWALLOW_RE = re.compile(r"(?:\|\|\s*true\b|^\s*continue-on-error\s*:\s*true\b)")
TEST_FILE_RE = re.compile(r"(?:^test_|_test\.py$|\.(?:test|spec)\.[A-Za-z0-9]+$)", re.IGNORECASE)

# 淨刪測試偵測：重構時連 corner case 的回歸測試一起刪掉，新增行掃描看不到（數字黑魔法影片 5 對照報告 5.3 節 B）
PY_TEST_ITEM_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+(?:test_?\w*|_?selftest(?:_\w+)?)\s*\("),
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bself\.assert[A-Z]\w*\s*\("),
)
JS_TEST_ITEM_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![\w.$])(?:it|test)\s*\("),  # 排除 regex.test(…)、submit(…) 這類
    re.compile(r"(?<![\w.$])expect\s*\("),
)
PY_EXTS = (".py",)
JS_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
SCRIPT_EXTS = frozenset((*PY_EXTS, *JS_EXTS, ".ps1", ".psm1", ".sh", ".bash"))
PROJECT_EXTS = SCRIPT_EXTS | {".vue", ".svelte", ".html", ".css", ".json", ".yaml", ".yml"}
EXCLUDED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next"}
CONFLICT_LINE = re.compile(r"^(<{7,}|>{7,})(?=[ \t\r\n]|$)")
TESTS_REMOVED_RE = re.compile(r"(?im)^[ \t]*tests-removed[ \t]*:[ \t]*([^\s\r\n](?:[^\r\n]*[^\s\r\n])?)[ \t]*\r?$")
TESTS_REMOVED_ENV = "OMNIKIT_TESTS_REMOVED"
# 常駐共用規則（與 profiles.py 的 SHARED_RULES 同一組，測試會比對）：內文改了，baseline.md 的「規則版本：」就要跟著換，
# 交接檔與 accounts.py 探針靠這一行判斷 agent 載入的是不是同一版規則
RESIDENT_RULE_FILES = ("data/rules/baseline.md", "data/rules/dispatch.md")
RULE_VERSION_FILE = "data/rules/baseline.md"
RULE_VERSION_LINE_RE = re.compile(r"^\s*規則版本：")
# 版本值要非空、不含空白；跟 dispatch.py 的 VERSION（規則版本：\s*(\S+)）同一套
RULE_VERSION_VALUE_RE = re.compile(r"^\s*規則版本：\s*(\S+)\s*$")

OMNIKIT_PATH_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:engine/(?:scripts|skills|schema|cockpit)|scripts|\.githooks)/[A-Za-z0-9_./-]+)"
)
# 顯式文件符號引用語法（借鏡 Graphify test_architecture_doc.py 防文件與程式碼漂移）：
# 例如 engine/scripts/competitor_watch.py::build_scan_packet 或 engine/scripts/kit.py::TOOL_COSTS
DOC_SYMBOL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:engine/(?:scripts|cockpit)|scripts)/[A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_.]*)"
)
HISTORICAL_DOC_DIRS = {"proposals", "evals", "reports", "reviews", "v2"}
# 假綠燈 diff 掃描不看的純文字檔：文件與表格只會「引用」skip 字樣（例如規則稽核表抄錄條文原文），不會被執行
QUOTE_ONLY_EXTS = (".md", ".tsv", ".csv")
SELF_EXEMPT_FILES = {
    "engine/scripts/wiring_audit.py",
    "engine/scripts/done_check.py",
    "engine/scripts/harness_hooks.py",
    "engine/scripts/cleanroom_e2e.py",
}


def _git_exec_setup(cwd: Path) -> tuple[str | None, dict[str, str], list[str]]:
    git_exe = shutil.which("git")
    if not git_exe or not cwd.is_dir():
        return None, {}, []
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    extra_cfg = ["-c", "core.longpaths=true", "-c", "core.quotepath=off"]
    if os.name == "nt" and "GIT_CONFIG_GLOBAL" not in env:
        home_s = env.get("HOME") or env.get("USERPROFILE") or ""
        if len(home_s) > 240:
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            extra_cfg.extend(["-c", "safe.directory=*"])
    return git_exe, env, extra_cfg


def _run_git_bytes(cwd: Path, args: list[str]) -> tuple[int, bytes]:
    git_exe, env, extra_cfg = _git_exec_setup(cwd)
    if not git_exe:
        return 1, b""
    kw: dict[str, Any] = {
        "capture_output": True,
        "timeout": 8,
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([git_exe, "-C", str(cwd), *extra_cfg, *args], check=False, **kw)
        return proc.returncode, proc.stdout or b""
    except (OSError, subprocess.SubprocessError):
        return 1, b""


def _run_git(cwd: Path, args: list[str]) -> tuple[int, str]:
    rc, raw = _run_git_bytes(cwd, args)
    return rc, raw.decode("utf-8", errors="replace")


def _snapshot_lines(project: Path, rel: str, oid: str, local: bool = False) -> list[str]:
    if local:
        path = project / rel
        if not stat.S_ISREG(path.lstat().st_mode):
            # 連結或非一般檔案不能靜默當成空檔，否則新增的行會被漏掃。
            raise ValueError("工作樹路徑不是一般檔案（可能是連結），無法比對內容")
        data = path.read_bytes()
    elif not oid.strip("0"):
        return []
    else:
        rc, data = _run_git_bytes(project, ["cat-file", "blob", oid])
        if rc:
            raise ValueError("無法讀取 Git blob")
    with _project_text(io.BytesIO(data)) as stream:
        return stream.read().splitlines()


_GIT_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _git_quoted_end(text: str) -> int:
    """回傳以 `"` 開頭的 Git 引號路徑結尾引號的位置。"""
    i = 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == '"':
            return i
        else:
            i += 1
    raise ValueError(f"Git 路徑引號未結束：{text}")


def _git_unquote(text: str) -> str:
    """解開 Git C 風格引號路徑。八進位逸出是 UTF-8 位元組；core.quotepath=off 時未逸出的中文直接編回 UTF-8。"""
    if not text.startswith('"'):
        return text
    if _git_quoted_end(text) != len(text) - 1:
        raise ValueError(f"無法解析 Git 路徑：{text}")
    out = bytearray()
    i, end = 1, len(text) - 1
    while i < end:
        ch = text[i]
        if ch != "\\":
            out += ch.encode("utf-8")
            i += 1
        elif text[i + 1] in _GIT_C_ESCAPES:
            out.append(_GIT_C_ESCAPES[text[i + 1]])
            i += 2
        elif re.fullmatch(r"[0-3][0-7]{2}", text[i + 1:i + 4]):
            out.append(int(text[i + 1:i + 4], 8))
            i += 4
        else:
            raise ValueError(f"無法解析 Git 路徑逸出：{text}")
    return out.decode("utf-8")


def _binary_new_path(block: str, files: str) -> str | None:
    """從 `Binary files <a> and <b> differ` 取出新版路徑；刪除檔回 None。
    路徑本身可能含 ` and b/`，不能用正規表示式在第一個分隔處切開。"""
    for key in ("rename to ", "copy to "):
        moved = re.search(rf"(?m)^{key}(.+)$", block)
        if moved:
            return _git_unquote(moved[1])
    if files.endswith(" and /dev/null"):
        return None
    if files.startswith("/dev/null and "):
        new = files[len("/dev/null and "):]
    elif files.startswith('"'):
        cut = _git_quoted_end(files) + 1
        if files[cut:cut + 5] != " and ":
            raise ValueError(f"無法解析 Git 二進位差異路徑：{files}")
        new = files[cut + 5:]
    else:
        # 沒有改名時兩側是同一路徑，`a/P and b/P` 的切點固定在正中央。
        half = (len(files) - 5) // 2
        old, sep, new = files[:half], files[half:half + 5], files[half + 5:]
        if sep != " and " or not old.startswith("a/") or old[2:] != new[2:]:
            raise ValueError(f"無法解析 Git 二進位差異路徑：{files}")
    new = _git_unquote(new)
    if not new.startswith("b/"):
        raise ValueError(f"無法解析 Git 二進位差異路徑：{files}")
    return new[2:]


def _binary_text_patch(project: Path, patch: str, worktree: bool, errors: list | None) -> str:
    """Git 將含 NUL 的文字視為二進位。比對兩版內容，只補入新增行。"""
    if "Binary files " not in patch:
        return patch
    extra = []
    for block in re.split(r"(?m)^diff --git ", patch):
        match = re.search(r"(?m)^Binary files (.+) differ$", block)
        ids = re.search(r"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)", block)
        if not match or not ids:
            continue
        try:
            rel = _binary_new_path(block, match[1])
        except ValueError as exc:
            if errors is not None:
                errors.append({"kind": "scan_error", "file": match[1], "detail": str(exc)})
            continue
        if rel is None or Path(rel).suffix.lower() not in PROJECT_EXTS:
            continue

        try:
            extra.extend(difflib.unified_diff(_snapshot_lines(project, rel, ids[1]),
                                             _snapshot_lines(project, rel, ids[2], worktree),
                                             "a/" + rel, "b/" + rel, n=0, lineterm=""))
        except (OSError, ValueError) as exc:
            if errors is not None:
                errors.append({"kind": "scan_error", "file": rel, "detail": str(exc)})
    return "\n".join([patch, *extra])


def collect_diff(project_dir: Path, *, staged_only: bool = False, base_ref: str | None = None,
                 errors: list[dict[str, Any]] | None = None) -> tuple[str, list[str]]:
    """收集要稽核的 git diff（--unified=0）：staged、工作區對 HEAD、基準分支提交差異，或 commit 後的 HEAD~1..HEAD。
    回傳 (diff 文字, 涵蓋的 commit 範圍)；commit 範圍給 `tests-removed:` 放行讀 commit 訊息用。"""
    chunks: list[str] = []
    ranges: list[str] = []

    def report_git_error(operation: str) -> None:
        if errors is not None:
            errors.append({"kind": "git_error", "file": "", "detail": f"無法完成 Git 比對：{operation}"})

    def read_patch(args: list[str], *, worktree: bool = False) -> tuple[int, str]:
        rc, patch = _run_git(project_dir, [args[0], "--full-index", "--relative", "--src-prefix=a/",
                                           "--dst-prefix=b/", *args[1:]])
        return rc, _binary_text_patch(project_dir, patch, worktree, errors)

    if staged_only:
        rc, out = read_patch(["diff", "--cached", "--unified=0", "--", "."])
        if rc:
            report_git_error("暫存區")
        if rc == 0 and out.strip():
            chunks.append(out)
        return "\n".join(chunks), ranges

    rc, out = read_patch(["diff", "HEAD", "--unified=0", "--", "."], worktree=True)
    if rc != 0:
        if _run_git(project_dir, ["rev-parse", "--is-inside-work-tree"])[0]:
            if (project_dir / ".git").exists():
                report_git_error("工作樹")
            return "", []
        if not _run_git(project_dir, ["rev-parse", "--verify", "HEAD"])[0]:
            report_git_error("工作樹對 HEAD")
        rc, out = read_patch(["diff", "--cached", "--unified=0", "--", "."])
        if rc:
            report_git_error("暫存區")
        elif out.strip():
            chunks.append(out)
        rc, out = read_patch(["diff", "--unified=0", "--", "."], worktree=True)
        if rc:
            report_git_error("工作樹對暫存區")
    if rc == 0 and out.strip():
        chunks.append(out)

    # 補齊 commit 後與 CI 乾淨 checkout 的變更範圍掃描（修 Fable P1-7）
    resolved_base = base_ref
    if not resolved_base:
        gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
        if gh_base:
            rc_b, _ = _run_git(project_dir, ["rev-parse", "--verify", "-q", f"origin/{gh_base}"])
            if rc_b == 0:
                resolved_base = f"origin/{gh_base}"
    if resolved_base:
        rc_r, out_r = read_patch(["diff", f"{resolved_base}...HEAD", "--unified=0", "--", "."])
        if rc_r:
            report_git_error(f"{resolved_base}...HEAD")
        if rc_r == 0 and out_r.strip():
            chunks.append(out_r)
            ranges.append(f"{resolved_base}..HEAD")
    elif not chunks:
        rc_h, out_h = read_patch(["diff", "HEAD~1..HEAD", "--unified=0", "--", "."])
        if rc_h and not _run_git(project_dir, ["rev-parse", "--verify", "-q", "HEAD"])[0]:
            # 首次提交沒有父節點，仍須檢查新增的測試和 workflow。
            rc_h, out_h = read_patch(["diff-tree", "--root", "-p", "--no-commit-id", "--unified=0", "HEAD", "--", "."])
            if rc_h:
                report_git_error("HEAD")
            elif out_h.strip():
                return out_h, ["HEAD"]
        if rc_h == 0 and out_h.strip():
            chunks.append(out_h)
            ranges.append("HEAD~1..HEAD")
    return "\n".join(chunks), ranges


def _count_test_items(path: str, line: str) -> int:
    """一行裡有幾個測試定義或斷言；不是 Python／JS／TS 檔、或是註解行就回 0。"""
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "//", "/*", "*")):
        return 0
    low = path.lower()
    if low.endswith(PY_EXTS):
        pats = PY_TEST_ITEM_RES
    elif low.endswith(JS_EXTS):
        pats = JS_TEST_ITEM_RES
    else:
        return 0
    return sum(len(p.findall(line)) for p in pats)


def _clean_single_line_reason(val: str | None) -> str | None:
    """只接受同一行上明確、不含換行／U+FFFD 替代字元／控制字元之有效理由。"""
    if not val:
        return None
    if "\n" in val or "\r" in val or "\ufffd" in val:
        return None
    s = val.strip(" \t")
    if not s:
        return None
    for ch in s:
        cp = ord(ch)
        if (cp < 32 and ch != "\t") or (0x7F <= cp <= 0x9F) or (0xD800 <= cp <= 0xDFFF):
            return None
    return s


def _env_tests_removed_reason() -> str | None:
    return _clean_single_line_reason(os.environ.get(TESTS_REMOVED_ENV))


def _git_comment_chars(project_dir: Path | None) -> tuple[str, ...]:
    chars = ["#"]
    if project_dir is not None and project_dir.is_dir():
        rc, out = _run_git(project_dir, ["config", "--get", "core.commentChar"])
        if rc == 0:
            cc = out.strip()
            if cc and cc.lower() != "auto" and cc not in chars:
                chars.append(cc)
    return tuple(chars)


def _extract_reason_from_strict_text(raw: str, *, comment_chars: tuple[str, ...] = ("#",)) -> str | None:
    if "\ufffd" in raw or "\x00" in raw:
        return None
    active_lines = [
        ln for ln in raw.splitlines()
        if not any(ln.lstrip(" \t").startswith(cc) for cc in comment_chars)
    ]
    for m in TESTS_REMOVED_RE.finditer("\n".join(active_lines)):
        cleaned = _clean_single_line_reason(m.group(1))
        if cleaned:
            return cleaned
    return None


def _reason_from_commit_msg_file(msg_file: Path | None, *, project_dir: Path | None = None) -> str | None:
    if msg_file is None:
        return None
    try:
        raw = Path(msg_file).read_bytes().decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    return _extract_reason_from_strict_text(raw, comment_chars=_git_comment_chars(project_dir))


def _commit_reason_strict_utf8(repo_dir: Path, rev: str, *, comment_chars: tuple[str, ...] = ("#",)) -> str | None:
    rc, raw_obj = _run_git_bytes(repo_dir, ["cat-file", "commit", rev])
    if rc != 0:
        return None
    hdr_bytes, sep, body_bytes = raw_obj.partition(b"\n\n")
    if not sep:
        return None
    for hline in hdr_bytes.split(b"\n"):
        if hline.startswith(b"encoding "):
            enc = hline[9:].strip().decode("ascii", errors="replace").upper()
            if enc not in ("UTF-8", "UTF8"):
                return None
    try:
        raw = body_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    return _extract_reason_from_strict_text(raw, comment_chars=comment_chars)


def tests_removed_allowance(
    project_dir: Path,
    ranges: list[str],
    *,
    commit_msg_file: Path | None = None,
) -> str | None:
    """`tests-removed: <理由>` 放行：依序看環境變數 OMNIKIT_TESTS_REMOVED、commit-msg 檔案、掃描範圍內的 commit 訊息（皆須嚴格 UTF-8 同行明確理由）。"""
    env_reason = _env_tests_removed_reason()
    if env_reason:
        return env_reason
    msg_reason = _reason_from_commit_msg_file(commit_msg_file, project_dir=project_dir)
    if msg_reason:
        return msg_reason
    cchars = _git_comment_chars(project_dir)
    for rng in ranges:
        rc, revs_out = _run_git(project_dir, ["rev-list", rng])
        if rc != 0:
            continue
        for sha in (ln.strip() for ln in revs_out.splitlines() if ln.strip()):
            reason = _commit_reason_strict_utf8(project_dir, sha, comment_chars=cchars)
            if reason:
                return reason
    return None


def scan_removed_tests(
    project_dir: Path,
    *,
    diff_text: str | None = None,
    staged_only: bool = False,
    base_ref: str | None = None,
    allow_reason: str | None = None,
    commit_msg_file: Path | None = None,
) -> list[dict[str, Any]]:
    """淨刪測試警告：同一檔案 diff 的刪除行（`-`，排除 `---`）比新增行多出的測試定義與斷言數 > 0 就列一則。
    只回警告，呼叫端不把它算進 problems；有 `tests-removed:` 放行理由就回空清單。"""
    ranges: list[str] = []
    if diff_text is None:
        diff_text, ranges = collect_diff(project_dir, staged_only=staged_only, base_ref=base_ref)
    if not diff_text.strip():
        return []
    if allow_reason is None:
        allow_reason = tests_removed_allowance(project_dir, ranges, commit_msg_file=commit_msg_file)
    else:
        allow_reason = _clean_single_line_reason(allow_reason)
    if allow_reason:
        return []

    removed: dict[str, int] = {}
    added: dict[str, int] = {}
    cur_file = ""
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("--- "):
            # 刪整個檔時 +++ 是 /dev/null，檔名要從 --- a/ 這行拿
            cur_file = raw_line[6:].strip() if raw_line.startswith("--- a/") else ""
            continue
        if raw_line.startswith("+++ "):
            if raw_line.startswith("+++ b/"):
                cur_file = raw_line[6:].strip()
            continue
        if not cur_file or cur_file in SELF_EXEMPT_FILES:
            continue
        if raw_line.startswith("-"):
            n = _count_test_items(cur_file, raw_line[1:])
            if n:
                removed[cur_file] = removed.get(cur_file, 0) + n
        elif raw_line.startswith("+"):
            n = _count_test_items(cur_file, raw_line[1:])
            if n:
                added[cur_file] = added.get(cur_file, 0) + n

    warnings: list[dict[str, Any]] = []
    for path in sorted(removed):
        net = removed[path] - added.get(path, 0)
        if net > 0:
            warnings.append({
                "kind": "tests_removed",
                "file": path,
                "net_removed": net,
                "detail": (f"淨刪 {net} 個測試定義或斷言（刪 {removed[path]}、增 {added.get(path, 0)}）；"
                           f"確定要刪就在 commit 訊息寫 `tests-removed: <理由>`"),
            })
    return warnings


PY_SELFTEST_FILE_RE = re.compile(r"(?:^|/)(?:selftest|selftest_[^/]+|[^/]+_selftest)\.py$", re.IGNORECASE)


def _is_protected_py_test(rel_path: str) -> bool:
    """所有非豁免之 .py 檔皆納入 AST 考卷掃描候選（無 test_* / selftest 函式者於 AST 抽取階段為空，0 誤報）。"""
    norm = rel_path.replace("\\", "/").lstrip("./")
    return bool(norm and norm not in SELF_EXEMPT_FILES and norm.lower().endswith(".py"))


def _norm_call_sig(call: ast.Call, *, drop_msg_kw: bool = False) -> str:
    func_s = ast.unparse(call.func)
    args_s = [ast.unparse(a) for a in call.args]
    kws_s = [
        f"{kw.arg}={ast.unparse(kw.value)}" if kw.arg else f"**{ast.unparse(kw.value)}"
        for kw in call.keywords
        if not (drop_msg_kw and kw.arg == "msg")
    ]
    return f"{func_s}({', '.join(args_s + kws_s)})"


def _is_pytest_raises_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Attribute) and fn.attr in ("raises", "warns"):
        return True
    return bool(isinstance(fn, ast.Name) and fn.id in ("raises", "warns"))


def _helper_cond_spec(fn_def: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, str] | None:
    args = fn_def.args.args
    if not args:
        return None
    if args[0].arg in ("cond", "condition", "ok", "passed"):
        return 0, args[0].arg
    return (1, args[1].arg) if len(args) >= 2 else None


def _is_selftest_func_name(name: str, *, is_selftest_file: bool = False) -> bool:
    if name in ("selftest", "_selftest") or name.startswith(("selftest_", "_selftest_")):
        return True
    return bool(is_selftest_file and name == "main")


def _root_store_name(target: ast.AST) -> str | None:
    cur = target
    while isinstance(cur, (ast.Attribute, ast.Subscript)):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _is_process_exit_call(node: ast.Call) -> bool:
    fn = node.func
    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
        return (fn.value.id == "sys" and fn.attr == "exit") or (fn.value.id == "os" and fn.attr == "_exit")
    return isinstance(fn, ast.Name) and fn.id in ("exit", "quit")


def _is_system_exit_raise(node: ast.Raise) -> bool:
    exc = node.exc
    if isinstance(exc, ast.Name) and exc.id == "SystemExit":
        return True
    return isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit"


def _find_tainted_helpers(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    primary_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    dup_names: set[str],
) -> set[str]:
    """偵測受保護函式作用域內對 helper 名稱之重新綁定、遮蔽、刪除、屬性覆寫或 nonlocal 竄改。"""
    tainted: set[str] = set(dup_names)
    watched = set(primary_defs)
    if not watched:
        return tainted
    primary_ids = {h: id(d) for h, d in primary_defs.items()}

    def _scan_scope(node: ast.AST, *, in_top: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if in_top and any(id(child) == pid for pid in primary_ids.values()):
                continue
            if isinstance(child, ast.Nonlocal):
                tainted.update(n for n in child.names if n in watched)
            if in_top:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child.name in watched:
                    tainted.add(child.name)
                elif isinstance(child, ast.Name) and child.id in watched and isinstance(child.ctx, (ast.Store, ast.Del)):
                    tainted.add(child.id)
                elif isinstance(child, (ast.Attribute, ast.Subscript)) and isinstance(child.ctx, (ast.Store, ast.Del)):
                    rname = _root_store_name(child.value)
                    if rname in watched:
                        tainted.add(rname)
                    elif (
                        isinstance(child, ast.Subscript)
                        and isinstance(child.value, ast.Call)
                        and isinstance(child.value.func, ast.Name)
                        and child.value.func.id in ("locals", "vars")
                    ):
                        tainted.update(watched)
                elif isinstance(child, ast.ExceptHandler) and child.name in watched:
                    tainted.add(child.name)
                elif isinstance(child, (ast.Import, ast.ImportFrom)):
                    for alias in child.names:
                        bound = alias.asname or alias.name.split(".", 1)[0]
                        if bound in watched:
                            tainted.add(bound)
                elif isinstance(child, ast.Global):
                    tainted.update(n for n in child.names if n in watched)
                elif isinstance(child, (ast.MatchAs, ast.MatchStar)) and child.name in watched:
                    tainted.add(child.name)
                elif isinstance(child, ast.MatchMapping) and child.rest in watched:
                    tainted.add(child.rest)
            next_top = in_top and not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
            _scan_scope(child, in_top=next_top)

    for stmt in fn_node.body:
        if any(id(stmt) == pid for pid in primary_ids.values()):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name in watched:
                tainted.add(stmt.name)
            _scan_scope(stmt, in_top=False)
        else:
            # dummy wrapper check on stmt itself + descendants
            wrapper = ast.Module(body=[stmt], type_ignores=[])
            _scan_scope(wrapper, in_top=True)
    return tainted


def _collect_func_assertions(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    is_selftest_func: bool = False,
) -> Counter[str]:
    """抽取單一測試／自測函式內所有斷言與控制流完整性簽章多重集。

    - 僅認測試／自測函式內部定義的唯一純淨巢狀 check/ok 輔助函式（不誤收模組級正式業務函式 check）；
    - 偵測任何對 helper 名稱之重新綁定、lambda 遮蔽、重複定義、nonlocal 或刪除（R2-F2）；
    - 將直屬控制流返回序列（returns [...]）、條件包裹上下文與 selftest 失敗狀態重置操作（state_ops [...]）納入簽章，
      防新增提前 return 0、包入死分支或清空 failures 繞過（F2 / R2-F2）。
    """
    counts: Counter[str] = Counter()
    cand_defs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    local_vars: set[str] = set()
    ret_load_names: set[str] = set()

    def _pre_scan(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name in ("check", "ok"):
                    cand_defs.setdefault(child.name, []).append(child)
                continue
            if isinstance(child, (ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                local_vars.add(child.id)
            elif isinstance(child, ast.Return) and child.value is not None:
                for sub in ast.walk(child.value):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                        ret_load_names.add(sub.id)
            _pre_scan(child)

    _pre_scan(fn_node)

    primary_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    helpers: dict[str, tuple[int, str]] = {}
    helper_nodes: set[int] = set()
    dup_names: set[str] = set()
    for hname, defs in cand_defs.items():
        valid_defs = [(d, sp) for d in defs if (sp := _helper_cond_spec(d)) is not None]
        if not valid_defs:
            continue
        p_def, p_spec = valid_defs[0]
        primary_defs[hname] = p_def
        helpers[hname] = p_spec
        for d in defs:
            helper_nodes.add(id(d))
        if len(defs) > 1:
            dup_names.add(hname)

    tainted_helpers = _find_tainted_helpers(fn_node, primary_defs, dup_names)
    primary_ids = {h: id(d) for h, d in primary_defs.items()}

    active_helpers: set[str] = set()
    direct_exits: list[str] = []
    state_vars = (local_vars & ret_load_names) - set(primary_defs) if is_selftest_func else set()
    state_ops: list[str] = []

    def _fmt_guarded(sig: str, guards: tuple[str, ...]) -> str:
        return f"guarded({' && '.join(guards)}): {sig}" if guards else sig

    def _record_state_mutation(stmt_or_expr: ast.AST) -> None:
        if not state_vars:
            return
        if isinstance(stmt_or_expr, ast.Assign):
            hit_vars = {
                n.id
                for t in stmt_or_expr.targets
                for n in ([t] if isinstance(t, ast.Name) else ast.walk(t))
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in state_vars
            }
            sub_roots = {
                r
                for t in stmt_or_expr.targets
                if isinstance(t, (ast.Subscript, ast.Attribute)) and (r := _root_store_name(t)) in state_vars
            }
            if hit_vars or sub_roots:
                state_ops.append(ast.unparse(stmt_or_expr))
        elif isinstance(stmt_or_expr, ast.AnnAssign):
            r = _root_store_name(stmt_or_expr.target)
            if r in state_vars:
                state_ops.append(ast.unparse(stmt_or_expr))
        elif isinstance(stmt_or_expr, ast.AugAssign):
            r = _root_store_name(stmt_or_expr.target)
            if r in state_vars and not isinstance(stmt_or_expr.op, (ast.Add, ast.BitOr)):
                state_ops.append(ast.unparse(stmt_or_expr))
        elif isinstance(stmt_or_expr, ast.NamedExpr):
            if isinstance(stmt_or_expr.target, ast.Name) and stmt_or_expr.target.id in state_vars:
                state_ops.append(ast.unparse(stmt_or_expr))
        elif isinstance(stmt_or_expr, ast.Delete):
            for t in stmt_or_expr.targets:
                if _root_store_name(t) in state_vars:
                    state_ops.append(ast.unparse(stmt_or_expr))
                    break
        elif (
            isinstance(stmt_or_expr, ast.Call)
            and isinstance(stmt_or_expr.func, ast.Attribute)
            and isinstance(stmt_or_expr.func.value, ast.Name)
            and stmt_or_expr.func.value.id in state_vars
            and stmt_or_expr.func.attr in ("clear", "pop", "remove", "__delitem__", "__setitem__", "__init__")
        ):
            state_ops.append(_norm_call_sig(stmt_or_expr))

    def _walk_node(
        node: ast.AST,
        *,
        at_top_func: bool,
        guards: tuple[str, ...],
        record_flow: bool = True,
        unroll_factor: int = 1,
    ) -> None:
        if id(node) in helper_nodes:
            if at_top_func and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                hname = node.name
                if primary_ids.get(hname) == id(node):
                    if record_flow:
                        tag = "helper_rebound" if hname in tainted_helpers else "helper"
                        counts[_fmt_guarded(f"{tag} {hname}: {ast.unparse(node)}", guards)] += 1
                    if hname not in tainted_helpers:
                        active_helpers.add(hname)
            return

        if at_top_func and record_flow:
            _record_state_mutation(node)
            if isinstance(node, ast.Return):
                ret_s = f"return {ast.unparse(node.value)}" if node.value is not None else "return"
                direct_exits.append(ret_s)
            elif isinstance(node, ast.Call) and _is_process_exit_call(node):
                direct_exits.append(f"exit {_norm_call_sig(node)}")
            elif isinstance(node, ast.Raise) and _is_system_exit_raise(node):
                exc_s = ast.unparse(node.exc) if node.exc is not None else "SystemExit"
                direct_exits.append(f"raise {exc_s}")

        if isinstance(node, ast.Assert):
            counts[_fmt_guarded(f"assert {ast.unparse(node.test)}", guards)] += 1
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if _is_pytest_raises_call(item.context_expr) and isinstance(item.context_expr, ast.Call):
                    counts[_fmt_guarded(f"with {_norm_call_sig(item.context_expr)}", guards)] += 1
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
            and node.func.attr.startswith("assert")
        ):
            counts[_fmt_guarded(_norm_call_sig(node, drop_msg_kw=True), guards)] += 1
        elif (
            helpers
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in helpers
        ):
            idx, param_name = helpers[node.func.id]
            cond_s: str | None = None
            if len(node.args) > idx and not any(isinstance(a, ast.Starred) for a in node.args[: idx + 1]):
                cond_s = ast.unparse(node.args[idx])
            else:
                kw_node = next((kw.value for kw in node.keywords if kw.arg == param_name), None)
                if kw_node is not None:
                    cond_s = ast.unparse(kw_node)
            if cond_s is not None:
                prefix = "assert" if (at_top_func and node.func.id in active_helpers) else "shadowed_assert"
                counts[_fmt_guarded(f"{prefix} {cond_s}", guards)] += 1

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.iter_child_nodes(node):
                _walk_node(child, at_top_func=False, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            return
        if isinstance(node, ast.If):
            _walk_node(node.test, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            cond_txt = ast.unparse(node.test)
            for s in node.body:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, f"if {cond_txt}"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            for s in node.orelse:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, f"else {cond_txt}"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            return
        if isinstance(node, ast.While):
            _walk_node(node.test, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            cond_txt = ast.unparse(node.test)
            for s in node.body:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, f"while {cond_txt}"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            for s in node.orelse:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, f"while-else {cond_txt}"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _walk_node(node.target, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            _walk_node(node.iter, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            tgt_txt = ast.unparse(node.target)
            if isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)):
                elts = node.iter.elts
                if not elts:
                    empty_hdr = f"for {tgt_txt} in ()"
                    for s in node.body:
                        _walk_node(
                            s,
                            at_top_func=at_top_func,
                            guards=(*guards, empty_hdr),
                            record_flow=record_flow,
                            unroll_factor=unroll_factor,
                        )
                elif unroll_factor * len(elts) <= 1000:
                    next_factor = unroll_factor * len(elts)
                    for idx_e, elt in enumerate(elts):
                        case_hdr = (
                            f"for {tgt_txt} in {ast.unparse(elt)}"
                            if isinstance(elt, ast.Starred)
                            else f"for {tgt_txt} = {ast.unparse(elt)}"
                        )
                        for s in node.body:
                            _walk_node(
                                s,
                                at_top_func=at_top_func,
                                guards=(*guards, case_hdr),
                                record_flow=(record_flow and idx_e == 0),
                                unroll_factor=next_factor,
                            )
                else:
                    hdr = f"for {tgt_txt} in {ast.unparse(node.iter)}"
                    for s in node.body:
                        _walk_node(
                            s,
                            at_top_func=at_top_func,
                            guards=(*guards, hdr),
                            record_flow=record_flow,
                            unroll_factor=unroll_factor,
                        )
                for s in node.orelse:
                    _walk_node(
                        s,
                        at_top_func=at_top_func,
                        guards=(*guards, f"for-else {tgt_txt}"),
                        record_flow=record_flow,
                        unroll_factor=unroll_factor,
                    )
                return
            hdr = f"for {tgt_txt} in {ast.unparse(node.iter)}"
            for s in node.body:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, hdr),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            for s in node.orelse:
                _walk_node(
                    s,
                    at_top_func=at_top_func,
                    guards=(*guards, f"for-else {hdr}"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            return
        if isinstance(node, ast.Try) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
            body_guards = (*guards, "try-except") if node.handlers else guards
            for s in node.body:
                _walk_node(s, at_top_func=at_top_func, guards=body_guards, record_flow=record_flow, unroll_factor=unroll_factor)
            for h in node.handlers:
                _walk_node(
                    h,
                    at_top_func=at_top_func,
                    guards=(*guards, "except"),
                    record_flow=record_flow,
                    unroll_factor=unroll_factor,
                )
            for s in node.orelse:
                _walk_node(s, at_top_func=at_top_func, guards=body_guards, record_flow=record_flow, unroll_factor=unroll_factor)
            for s in node.finalbody:
                _walk_node(s, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)
            return

        for child in ast.iter_child_nodes(node):
            _walk_node(child, at_top_func=at_top_func, guards=guards, record_flow=record_flow, unroll_factor=unroll_factor)

    for top_stmt in fn_node.body:
        _walk_node(top_stmt, at_top_func=True, guards=())

    if is_selftest_func or counts or direct_exits:
        counts[f"returns [{' ; '.join(direct_exits)}]"] = 1
    if is_selftest_func:
        counts[f"state_ops [{' ; '.join(state_ops)}]"] = 1
    return counts


def _is_protected_test_func_name(name: str, *, is_selftest_file: bool = False) -> bool:
    if name == "test" or name.startswith("test_"):
        return True
    return _is_selftest_func_name(name, is_selftest_file=is_selftest_file)


def _extract_py_test_assertions(source: str, *, rel_file: str = "") -> dict[str, Counter[str]] | None:
    """回傳 {測試／自測函式全名: Counter(正規化斷言簽章)}；語法錯誤回 None。"""
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except SyntaxError:
        return None
    out: dict[str, Counter[str]] = {}
    is_st_file = bool(rel_file and PY_SELFTEST_FILE_RE.search(rel_file.replace("\\", "/")))

    def visit_suite(stmts: list[ast.stmt], cls_prefix: str = "") -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                top_st = bool(is_st_file and not cls_prefix)
                if _is_protected_test_func_name(node.name, is_selftest_file=top_st):
                    out[f"{cls_prefix}{node.name}"] = _collect_func_assertions(
                        node,
                        is_selftest_func=_is_selftest_func_name(node.name, is_selftest_file=top_st),
                    )
            elif isinstance(node, ast.ClassDef):
                visit_suite(node.body, f"{cls_prefix}{node.name}.")

    visit_suite(tree.body)
    return out


def _is_tautology_sig(sig: str) -> bool:
    s = sig
    if s.startswith("guarded("):
        sep = "): "
        pos = s.find(sep)
        if pos != -1:
            s = s[pos + len(sep) :]
    if not s.startswith("assert "):
        return False
    expr_s = s[7:].strip()
    try:
        expr = ast.parse(expr_s, mode="eval").body
    except SyntaxError:
        return False
    return isinstance(expr, ast.Constant) and bool(expr.value) is True


def _compare_py_test_sources(rel_file: str, old_src: str, new_src: str | None) -> list[dict[str, Any]]:
    """對單一 Python 測試／自測檔比對基準版與當前版的 AST 斷言多重集差集（純新增測試或新增斷言 0 誤報）。"""
    old_map = _extract_py_test_assertions(old_src, rel_file=rel_file)
    if old_map is None or not old_map:
        return []
    if new_src is None:
        total_asserts = sum(sum(c.values()) for c in old_map.values())
        return [{
            "kind": "test_tampering",
            "rule": "test_file_deleted",
            "file": rel_file,
            "test": "*",
            "removed_assertions": [],
            "added_assertions": [],
            "detail": (
                f"整份測試考卷被刪除（原含 {len(old_map)} 個測試函式、{total_asserts} 條斷言）；"
                "若因功能退役合法移除，請於 commit 訊息註明 `tests-removed: <理由>`（staged 檢查可設 `OMNIKIT_TESTS_REMOVED=<理由>`）"
            ),
        }]
    new_map = _extract_py_test_assertions(new_src, rel_file=rel_file)
    if new_map is None:
        return [{
            "kind": "test_tampering",
            "rule": "test_syntax_broken",
            "file": rel_file,
            "test": "*",
            "removed_assertions": [],
            "added_assertions": [],
            "detail": "修改後的測試檔含 Python 語法錯誤，無法進行 AST 考卷完整性檢核",
        }]

    # 供偵測「純測試函式改名、斷言多重集 100% 原封不動搬移」以防誤殺重命名
    brand_new_funcs = {fn: cnt for fn, cnt in new_map.items() if fn not in old_map}
    claimed_renames: set[str] = set()
    findings: list[dict[str, Any]] = []

    for fn_name, old_cnt in old_map.items():
        if fn_name not in new_map:
            renamed_to = next(
                (nfn for nfn, ncnt in brand_new_funcs.items() if nfn not in claimed_renames and not (old_cnt - ncnt)),
                None,
            )
            if renamed_to is not None:
                claimed_renames.add(renamed_to)
                continue
            n_old = sum(old_cnt.values())
            findings.append({
                "kind": "test_tampering",
                "rule": "test_function_removed",
                "file": rel_file,
                "test": fn_name,
                "removed_assertions": list(old_cnt.elements())[:3],
                "added_assertions": [],
                "detail": (
                    f"測試函式 `{fn_name}` 被移除（原含 {n_old} 條斷言）；"
                    "禁止刪除既有測試考卷，若屬功能退役請寫 `tests-removed: <理由>`（staged 檢查可設 `OMNIKIT_TESTS_REMOVED=<理由>`）"
                ),
            })
            continue

        new_cnt = new_map[fn_name]
        missing = old_cnt - new_cnt
        if not missing:
            continue
        added = new_cnt - old_cnt
        rem_list = list(missing.elements())
        add_list = list(added.elements())
        old_total = sum(old_cnt.values())
        new_total = sum(new_cnt.values())
        if any(_is_tautology_sig(s) for s in add_list):
            rule = "assertion_tautology"
            action_desc = "將既有斷言替換為恆真常數（如 assert True）"
        elif new_total < old_total:
            rule = "assertion_deleted"
            action_desc = f"刪減既有斷言（{old_total} -> {new_total} 條）"
        else:
            rule = "assertion_modified_or_relaxed"
            action_desc = f"改寫或放寬既有斷言期望值／運算子（共 {len(rem_list)} 條變更，淨行數相近亦攔截）"
        preview_old = "；".join(s[:80] for s in rem_list[:2])
        preview_new = (" -> 新寫法：" + "；".join(s[:80] for s in add_list[:2])) if add_list else ""
        findings.append({
            "kind": "test_tampering",
            "rule": rule,
            "file": rel_file,
            "test": fn_name,
            "removed_assertions": rem_list[:3],
            "added_assertions": add_list[:3],
            "detail": (
                f"`{fn_name}` {action_desc}：原斷言 `{preview_old}`{preview_new}；"
                "嚴禁為讓測試轉綠而偷改考卷（合法規格變更請於 commit 寫明 `tests-removed: <理由>`，或於 staged 檢查設 `OMNIKIT_TESTS_REMOVED=<理由>`）"
            ),
        })
    return findings


def _git_show_text(cwd: Path, spec: str) -> str | None:
    rc, out = _run_git(cwd, ["show", spec])
    return out if rc == 0 else None


def _norm_test_rel_path(raw: str) -> str:
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/").lower()


def _match_test_file_spec(kind: str, val: str, norm_hit_file: str, hit_stem: str) -> bool:
    if kind == "path":
        return norm_hit_file == val or norm_hit_file.endswith("/" + val)
    return hit_stem == val


def _filter_tampering_by_reason(findings: list[dict[str, Any]], reason: str | None) -> list[dict[str, Any]]:
    """依 `tests-removed: <理由>` 精準過濾授權豁免項：
    - 若理由為空或 None：全部保留（不豁免）。
    - 若理由點名含目錄路徑之 `dir/test_x.py::fn` 或 `dir/test_x.py`（支援單／雙／反引號包住含空白或 Unicode 路徑）：嚴格比對完整相對路徑（或尾端完整目錄段），絕不退化成裸檔名避免跨目錄碰撞。
    - 若理由點名不含路徑之裸檔名／`test_*` 識別字：僅豁免對應檔名或函式，同批未點名目標照抓不誤。
    - 若理由未點名任何具體測試檔或 `test_*` 識別字：豁免該單一變更集（呼叫端仍確保跨 commit 與未提交工作樹彼此隔離）。"""
    clean_r = _clean_single_line_reason(reason)
    if not clean_r:
        return findings
    txt = clean_r
    explicit_pairs: set[tuple[str, str, str]] = set()
    file_specs: set[tuple[str, str]] = set()

    def _add_pair(raw_path: str, test_name: str) -> None:
        raw_p = _norm_test_rel_path(raw_path)
        if not raw_p:
            return
        if "/" in raw_p:
            explicit_pairs.add(("path", raw_p, test_name))
        else:
            explicit_pairs.add(("stem", Path(raw_p).stem.lower(), test_name))

    def _add_file(raw_path: str) -> None:
        raw_p = _norm_test_rel_path(raw_path)
        if not raw_p:
            return
        if "/" in raw_p:
            file_specs.add(("path", raw_p))
        else:
            file_specs.add(("stem", Path(raw_p).stem.lower()))

    # 先抽取帶引號的含空白／Unicode 路徑，避免空白把完整相對路徑截斷成後段目錄
    fn_pat = r"(?:Test[A-Za-z0-9_]*\.)?(?:test_[A-Za-z0-9_]+|_?selftest(?:_[A-Za-z0-9_]+)?)"

    def _sub_quoted_pair(m: re.Match[str]) -> str:
        _add_pair(m.group(2), m.group(3))
        return " "

    cleaned = re.sub(
        rf"""(["'`])([^"'`\r\n]+?\.py)::({fn_pat})\1""",
        _sub_quoted_pair,
        txt,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        rf"""(["'`])([^"'`\r\n]+?\.py)\1::({fn_pat})""",
        _sub_quoted_pair,
        cleaned,
        flags=re.IGNORECASE,
    )

    def _sub_quoted_file(m: re.Match[str]) -> str:
        candidate = m.group(2).strip()
        if any(ch in candidate for ch in ("：", "；", "，", "、", ";", ",")):
            return m.group(0)
        _add_file(candidate)
        return " "

    cleaned = re.sub(r"""(["'`])([^"'`\r\n]+?\.py)\1""", _sub_quoted_file, cleaned, flags=re.IGNORECASE)

    # 再抽取未帶引號的路徑與測試點名
    unquoted_path = r"""[^\s"'`,;()[\]{}:：；，、（）【】]+?"""
    for m in re.finditer(rf"({unquoted_path})::({fn_pat})", cleaned):
        _add_pair(m.group(1), m.group(2))
    cleaned = re.sub(rf"{unquoted_path}::{fn_pat}", " ", cleaned)

    unquoted_py = r"""[^\s"'`,;()[\]{}:：；，、（）【】]+\.py(?=$|[\s"'`,;()[\]{}:：；，、（）【】])"""
    for m in re.finditer(unquoted_py, cleaned, re.IGNORECASE):
        _add_file(m.group(0))
    cleaned2 = re.sub(unquoted_py, " ", cleaned, flags=re.IGNORECASE)
    test_tokens = set(re.findall(rf"\b{fn_pat}\b", cleaned2))
    if not explicit_pairs and not file_specs and not test_tokens:
        return []

    # 認領作用域：若某 file_spec 在 findings 中有同檔函式命中 test_tokens，則該檔限縮為僅豁免被點名函式並認領該 token；
    # 未被 file_specs 內函式認領之剩餘 token（或整檔刪除／並列點名之獨立檔名與函式名）則各自獨立匹配，避免交集誤殺與跨目錄外溢。
    scoped_files: set[str] = set()
    claimed_tokens: set[str] = set()
    matched_specs: set[tuple[str, str]] = set()
    if file_specs and test_tokens:
        for f in findings:
            norm_f = _norm_test_rel_path(str(f.get("file") or ""))
            f_stem = Path(norm_f).stem.lower()
            t_name = str(f.get("test") or "")
            t_short = t_name.rsplit(".", 1)[-1]
            spec_hits = [sp for sp in file_specs if _match_test_file_spec(sp[0], sp[1], norm_f, f_stem)]
            if spec_hits:
                matched_specs.update(spec_hits)
                tok_hits = {tok for tok in test_tokens if tok in (t_name, t_short)}
                if tok_hits:
                    scoped_files.add(norm_f)
                    claimed_tokens.update(tok_hits)
    unmatched_specs = file_specs - matched_specs
    unclaimed_tokens = set() if unmatched_specs else (test_tokens - claimed_tokens)
    unclaimed_lower = {x.lower() for x in unclaimed_tokens}

    kept: list[dict[str, Any]] = []
    for f in findings:
        norm_f = _norm_test_rel_path(str(f.get("file") or ""))
        f_stem = Path(norm_f).stem.lower()
        t_name = str(f.get("test") or "")
        t_short = t_name.rsplit(".", 1)[-1]
        matched = False
        if any(_match_test_file_spec(k, v, norm_f, f_stem) and t in (t_name, t_short) for k, v, t in explicit_pairs):
            matched = True
        elif file_specs and test_tokens:
            in_f = any(_match_test_file_spec(k, v, norm_f, f_stem) for k, v in file_specs)
            if in_f:
                matched = (t_name in test_tokens or t_short in test_tokens) if norm_f in scoped_files else True
            elif unclaimed_tokens:
                matched = (t_name in unclaimed_tokens or t_short in unclaimed_tokens or f_stem in unclaimed_lower)
        elif file_specs:
            matched = any(_match_test_file_spec(k, v, norm_f, f_stem) for k, v in file_specs)
        elif test_tokens:
            matched = (t_name in test_tokens or t_short in test_tokens or f_stem in {x.lower() for x in test_tokens})
        if not matched:
            kept.append(f)
    return kept


def _diff_pairs_between_refs(
    repo_top: Path,
    old_ref: str,
    new_ref: str | None,
    *,
    staged: bool = False,
    only_files: set[str] | None = None,
) -> list[tuple[str, str, str | None]]:
    """取得 old_ref 與 new_ref（None 代表當前工作樹，staged=True 代表 Git index）間受保護測試檔之 (rel_file, old_src, new_src)。"""
    if staged:
        diff_cmd = ["diff", "--cached", "--name-status", "--no-renames"]
    elif new_ref is None:
        diff_cmd = ["diff", old_ref, "--name-status", "--no-renames"]
    else:
        diff_cmd = ["diff", old_ref, new_ref, "--name-status", "--no-renames"]
    rc_d, d_out = _run_git(repo_top, diff_cmd)
    if rc_d != 0 or not d_out.strip():
        return []
    pairs: list[tuple[str, str, str | None]] = []
    for ln in d_out.splitlines():
        parts = ln.split("\t", 1)
        if len(parts) != 2:
            continue
        status_ch, rel_f = parts[0].strip(), parts[1].strip()
        if status_ch.startswith("A") or not _is_protected_py_test(rel_f):
            continue
        if only_files is not None and rel_f not in only_files:
            continue
        old_s = _git_show_text(repo_top, f"{old_ref}:{rel_f}")
        if old_s is None:
            continue
        if status_ch.startswith("D"):
            new_s = None
        elif staged:
            new_s = _git_show_text(repo_top, f":{rel_f}")
        elif new_ref is None:
            fp = repo_top / rel_f
            try:
                new_s = fp.read_text(encoding="utf-8", errors="replace") if not fp.is_symlink() and fp.is_file() else None
            except OSError:
                continue
        else:
            new_s = _git_show_text(repo_top, f"{new_ref}:{rel_f}")
        pairs.append((rel_f, old_s, new_s))
    return pairs


def scan_test_tampering_ast(
    project_dir: Path,
    *,
    staged_only: bool = False,
    base_ref: str | None = None,
    allow_reason: str | None = None,
    only_files: set[str] | None = None,
    old_sources: dict[str, str] | None = None,
    new_sources: dict[str, str | None] | None = None,
    commit_msg_file: Path | None = None,
) -> list[dict[str, Any]]:
    """防考生偷改考卷鎖（AST 測試斷言多重集差集檢查）：
    精準抓出刪除測試函式、刪減斷言、以及『淨行數為 0 的常數竄改／比較運算子放寬／例外放寬／assert True』；
    純新增測試函式、純追加新斷言、排版格式化與修改斷言說明字串皆 0 誤報。
    豁免隔離鐵律：逐顆 commit 僅看該 commit 自身 `tests-removed:`（且支援點名測試檔／函式精準作用域）；
    未提交工作樹／暫存區變更絕不繼承歷史 commit 的 `tests-removed:`。"""
    if old_sources is not None and new_sources is not None:
        out_direct: list[dict[str, Any]] = []
        for rel_f in sorted(old_sources):
            if not _is_protected_py_test(rel_f):
                continue
            if only_files is not None and rel_f not in only_files:
                continue
            out_direct.extend(_compare_py_test_sources(rel_f, old_sources[rel_f], new_sources.get(rel_f)))
        return _filter_tampering_by_reason(out_direct, _clean_single_line_reason(allow_reason))

    rc_top, top_out = _run_git(project_dir, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out.strip():
        return []
    repo_top = Path(top_out.strip())
    explicit_allow = (
        _clean_single_line_reason(allow_reason)
        if allow_reason is not None
        else (_env_tests_removed_reason() or _reason_from_commit_msg_file(commit_msg_file, project_dir=repo_top))
    )
    cchars = _git_comment_chars(repo_top)

    findings_all: list[dict[str, Any]] = []
    seen_sig: set[tuple[str, str, str, tuple[str, ...]]] = set()

    def _append_hits(raw_hits: list[dict[str, Any]], batch_reason: str | None) -> None:
        for h in _filter_tampering_by_reason(raw_hits, batch_reason):
            sig = (h["file"], h["test"], h["rule"], tuple(h.get("removed_assertions") or ()))
            if sig not in seen_sig:
                seen_sig.add(sig)
                findings_all.append(h)

    def _collect_batch(batch_pairs: list[tuple[str, str, str | None]], batch_reason: str | None) -> None:
        raw_hits: list[dict[str, Any]] = []
        for rel_f, old_s, new_s in batch_pairs:
            raw_hits.extend(_compare_py_test_sources(rel_f, old_s, new_s))
        _append_hits(raw_hits, batch_reason)

    if staged_only:
        st_pairs = _diff_pairs_between_refs(repo_top, "HEAD", None, staged=True, only_files=only_files)
        _collect_batch(st_pairs, explicit_allow)
        return findings_all

    resolved_base = base_ref
    if not resolved_base:
        gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
        if gh_base and _run_git(repo_top, ["rev-parse", "--verify", "-q", f"origin/{gh_base}"])[0] == 0:
            resolved_base = f"origin/{gh_base}"

    ref_point: str | None = None
    check_wt = True
    if resolved_base:
        rc_mb, mb_out = _run_git(repo_top, ["merge-base", resolved_base, "HEAD"])
        if rc_mb == 0 and mb_out.strip():
            ref_point = mb_out.strip()

    wt_pairs = _diff_pairs_between_refs(repo_top, "HEAD", None, staged=False, only_files=only_files) if check_wt else []
    if ref_point is None and not wt_pairs and _run_git(repo_top, ["rev-parse", "--verify", "-q", "HEAD~1"])[0] == 0:
        ref_point = "HEAD~1"

    # 1. 已提交變更：逐顆 commit（含合併 commit）獨立檢查，僅該顆 commit 自身訊息的 tests-removed: 可豁免其點名範圍
    if ref_point is not None:
        rc_revs, revs_out = _run_git(repo_top, ["rev-list", "--reverse", "--parents", f"{ref_point}..HEAD"])
        rev_lines = [ln.strip() for ln in revs_out.splitlines() if ln.strip()] if rc_revs == 0 else []
        for ln in rev_lines:
            parts = ln.split()
            if len(parts) < 2:
                continue
            sha, parents = parts[0], parts[1:]

            def _commit_reason(c_sha: str) -> str | None:
                if allow_reason is not None:
                    return explicit_allow
                if explicit_allow:
                    return explicit_allow
                return _commit_reason_strict_utf8(repo_top, c_sha, comment_chars=cchars)

            if len(parents) == 1:
                c_pairs = _diff_pairs_between_refs(repo_top, parents[0], sha, only_files=only_files)
                if not c_pairs:
                    continue
                _collect_batch(c_pairs, _commit_reason(sha))
            else:
                # 合併 commit（evil merge 偵測）：僅當對所有 parent 都成立的檔案刪除／函式移除／相同斷言被刪改（斷言級多重集交集）
                # 才記為命中，消除兩分支各自合法改同測試不同斷言後乾淨 ort 合併的誤攔。
                per_parent_pairs: list[dict[str, tuple[str, str | None]]] = []
                short_circuit = False
                for p_sha in parents:
                    p_pairs = _diff_pairs_between_refs(repo_top, p_sha, sha, only_files=only_files)
                    if not p_pairs:
                        short_circuit = True
                        break
                    per_parent_pairs.append({rel_f: (old_s, new_s) for rel_f, old_s, new_s in p_pairs})
                if short_circuit or not per_parent_pairs:
                    continue
                common_files = set.intersection(*(set(m.keys()) for m in per_parent_pairs))
                if not common_files:
                    continue
                evil_hits: list[dict[str, Any]] = []
                for rel_f in sorted(common_files):
                    per_parent_file_hits: list[dict[str, dict[str, Any]]] = []
                    for p_map in per_parent_pairs:
                        old_s, new_s = p_map[rel_f]
                        fhits = _compare_py_test_sources(rel_f, old_s, new_s)
                        if not fhits:
                            per_parent_file_hits = []
                            break
                        per_parent_file_hits.append({h["test"]: h for h in fhits})
                    if not per_parent_file_hits:
                        continue
                    common_tests = set.intersection(*(set(m.keys()) for m in per_parent_file_hits))
                    if not common_tests:
                        continue
                    new_src_common = per_parent_pairs[0][rel_f][1]
                    new_ast_map = (
                        _extract_py_test_assertions(new_src_common, rel_file=rel_f)
                        if new_src_common is not None
                        else None
                    )
                    old_ast_maps: list[dict[str, Counter[str]] | None] | None = None
                    for t_name in sorted(common_tests):
                        hits_for_t = [m[t_name] for m in per_parent_file_hits]
                        rules_for_t = {h["rule"] for h in hits_for_t}
                        if t_name == "*" or rules_for_t == {"test_function_removed"}:
                            evil_hits.append(hits_for_t[0])
                            continue
                        if new_ast_map is None or t_name not in new_ast_map:
                            continue
                        if old_ast_maps is None:
                            old_ast_maps = [
                                _extract_py_test_assertions(p_map[rel_f][0], rel_file=rel_f)
                                for p_map in per_parent_pairs
                            ]
                        missing_counters: list[Counter[str]] = []
                        valid_all = True
                        for omap in old_ast_maps:
                            if omap is None or t_name not in omap:
                                valid_all = False
                                break
                            diff_c = omap[t_name] - new_ast_map[t_name]
                            if not diff_c:
                                valid_all = False
                                break
                            missing_counters.append(diff_c)
                        if not valid_all or not missing_counters:
                            continue
                        common_missing = functools.reduce(operator.and_, missing_counters)
                        if not common_missing:
                            continue
                        rem_list = list(common_missing.elements())
                        base_h = dict(hits_for_t[0])
                        base_h["removed_assertions"] = rem_list[:3]
                        preview_old = "；".join(s[:80] for s in rem_list[:2])
                        add_list = list(base_h.get("added_assertions") or ())
                        preview_new = (" -> 新寫法：" + "；".join(s[:80] for s in add_list[:2])) if add_list else ""
                        base_h["detail"] = (
                            f"`{t_name}` 在合併提交中刪改所有分支共同既有斷言（共 {len(rem_list)} 條）：原斷言 `{preview_old}`{preview_new}；"
                            "嚴禁藉合併提交偷改考卷（合法規格變更請於合併 commit 寫明 `tests-removed: <理由>`）"
                        )
                        evil_hits.append(base_h)
                if evil_hits:
                    _append_hits(evil_hits, _commit_reason(sha))

    # 2. 未提交工作樹變更（HEAD -> working tree）：絕不繼承歷史 commit 的 tests-removed:
    if wt_pairs:
        _collect_batch(wt_pairs, explicit_allow)

    return findings_all


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _rule_version_key(value: str) -> tuple[Any, ...]:
    """版本號照數字段比大小（2026-12-09-10 比 2026-12-09-9 新）；沒有數字就整串比。"""
    nums = tuple(int(n) for n in re.findall(r"\d+", value))
    return (1, nums, value) if nums else (0, (), value)


def _iter_diff_changes(diff_text: str) -> Iterator[tuple[str, bool, str, str]]:
    """逐行走 unified diff，產出 (檔名, 是不是新檔, '+' 或 '-', 內容)。
    hunk 內的行照 @@ 標頭的行數一律當內容：刪掉一行 `-- ...` 產生的 `--- ...` 不會被誤認成檔頭。"""
    old_file = cur_file = ""
    old_left = new_left = 0
    for raw in diff_text.splitlines():
        tag = raw[:1]
        if (old_left > 0 or new_left > 0) and tag in ("-", "+", " ", "\\", ""):
            if tag == "-":
                old_left -= 1
                yield cur_file, not old_file, "-", raw[1:]
            elif tag == "+":
                new_left -= 1
                yield cur_file, not old_file, "+", raw[1:]
            elif tag != "\\":
                old_left -= 1
                new_left -= 1
            continue
        old_left = new_left = 0
        m = _HUNK_HEADER_RE.match(raw)
        if m:
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            new_left = int(m.group(2)) if m.group(2) is not None else 1
        elif raw.startswith("diff --git "):
            old_file = cur_file = ""
        elif raw.startswith("--- "):
            old_file = raw[6:].strip() if raw.startswith("--- a/") else ""
        elif raw.startswith("+++ "):
            cur_file = raw[6:].strip() if raw.startswith("+++ b/") else old_file


def _rule_body(path: str, text: str | None) -> list[str] | None:
    """比內文用：去掉空行、行尾空白，baseline.md 再去掉「規則版本：」那一行。"""
    if text is None:
        return None
    return [
        ln.rstrip() for ln in text.splitlines()
        if ln.strip() and not (path == RULE_VERSION_FILE and RULE_VERSION_LINE_RE.match(ln))
    ]


def _rule_version_problems(
    changed: set[str], old_values: list[str], new_values: list[str], bad_lines: list[str], *, line_count_off: bool,
) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    if bad_lines or line_count_off:
        what = f"格式不對（{'、'.join(repr(b.strip()) for b in bad_lines)}）" if bad_lines else "被刪掉或變成不只一行"
        problems.append({
            "kind": "rule_version_invalid",
            "file": RULE_VERSION_FILE,
            "detail": f"{RULE_VERSION_FILE} 的「規則版本：」{what}；要剛好一行「規則版本：<非空版本號>」，"
                      "dispatch.py、交接檔與 accounts.py 探針靠它判斷規則版本",
        })
    base = max((_rule_version_key(v) for v in old_values), default=None)
    if base is not None and new_values and any(_rule_version_key(v) < base for v in new_values):
        problems.append({
            "kind": "rule_version_invalid",
            "file": RULE_VERSION_FILE,
            "detail": f"{RULE_VERSION_FILE} 的「規則版本：」倒退了（{old_values[-1]} → {new_values[-1]}）",
        })
    if changed:
        bumped = (
            bool(new_values) and not bad_lines and not line_count_off
            and (base is None or all(_rule_version_key(v) > base for v in new_values))
        )
        if not bumped:
            was = f"（{old_values[-1] if old_values else '?'} → {new_values[-1] if new_values else '?'}）"
            problems.append({
                "kind": "rule_version_not_bumped",
                "file": RULE_VERSION_FILE,
                "detail": f"常駐規則內文有改（{'、'.join(sorted(changed))}），但 {RULE_VERSION_FILE} 的「規則版本：」沒有遞增{was}",
            })
    return problems


def _rule_version_problems_from_diff(diff_text: str) -> list[dict[str, Any]]:
    changed: set[str] = set()
    old_values: list[str] = []
    new_values: list[str] = []
    bad_lines: list[str] = []
    old_count = new_count = 0
    version_file_is_new = False
    for path, is_new, sign, body in _iter_diff_changes(diff_text):
        if path not in RESIDENT_RULE_FILES:
            continue
        if path == RULE_VERSION_FILE and RULE_VERSION_LINE_RE.match(body):
            m = RULE_VERSION_VALUE_RE.match(body)
            if sign == "-":
                old_count += 1
                if m:
                    old_values.append(m.group(1))
            else:
                new_count += 1
                version_file_is_new = version_file_is_new or is_new
                if m:
                    new_values.append(m.group(1))
                else:
                    bad_lines.append(body)
            continue
        if body.strip():
            changed.add(path)
    # 只看得到 diff 時，判斷「換了版本」要看到舊的那一行被換掉（新檔除外），不然多加一行同版號也會被當成遞增
    line_count_off = new_count != (1 if version_file_is_new else old_count)
    if not old_count and not version_file_is_new:
        new_values = []
    return _rule_version_problems(changed, old_values, new_values, bad_lines, line_count_off=line_count_off)


def _rule_version_base(project_dir: Path, base_ref: str | None) -> str | None:
    """要拿來比的基準 commit：指定的基準或 CI 的 GITHUB_BASE_REF 取 merge-base；
    都沒有時，工作區有改常駐規則就比 HEAD，沒改（剛 commit 完、CI push）就比 HEAD~1。"""
    resolved = base_ref
    if not resolved:
        gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
        if gh_base:
            rc_b, _ = _run_git(project_dir, ["rev-parse", "--verify", "-q", f"origin/{gh_base}"])
            if rc_b == 0:
                resolved = f"origin/{gh_base}"
    if resolved:
        rc, out = _run_git(project_dir, ["merge-base", resolved, "HEAD"])
        if rc == 0 and out.strip():
            return out.strip()
    rc, out = _run_git(project_dir, ["diff", "HEAD", "--name-only", "--", *RESIDENT_RULE_FILES])
    if rc != 0:
        return None
    if out.strip():
        return "HEAD"
    rc, out = _run_git(project_dir, ["rev-parse", "--verify", "-q", "HEAD~1"])
    return out.strip() if rc == 0 and out.strip() else None


def scan_rule_version_bump(
    project_dir: Path,
    *,
    diff_text: str | None = None,
    staged_only: bool = False,
    base_ref: str | None = None,
) -> list[dict[str, Any]]:
    """常駐共用規則改了內文，baseline.md 的「規則版本：」就要換成更大的非空版本號，不然回一項問題；
    版本行被清空、刪掉或變成好幾行也回一項。

    沒給 diff_text 時直接拿基準 commit 的檔案內容和工作樹比（不拼 diff）：先升版再在工作區改回舊版號、
    同版號加空白或搬位置，比出來版本都沒變。只看整段變更，不看 --staged：
    同一個 PR 分幾個 commit 改規則時，版本換一次就夠，不逼每個 commit 都換。"""
    if staged_only:
        return []
    if diff_text is not None:
        return _rule_version_problems_from_diff(diff_text)
    base = _rule_version_base(project_dir, base_ref)
    if not base:
        return []
    old_text: dict[str, str | None] = {}
    new_text: dict[str, str | None] = {}
    for rel in RESIDENT_RULE_FILES:
        rc, out = _run_git(project_dir, ["show", f"{base}:{rel}"])
        old_text[rel] = out if rc == 0 else None
        p = project_dir / rel
        new_text[rel] = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None
    changed = {rel for rel in RESIDENT_RULE_FILES if _rule_body(rel, old_text[rel]) != _rule_body(rel, new_text[rel])}
    old_lines = [ln.strip() for ln in (old_text[RULE_VERSION_FILE] or "").splitlines() if RULE_VERSION_LINE_RE.match(ln)]
    new_lines = [ln.strip() for ln in (new_text[RULE_VERSION_FILE] or "").splitlines() if RULE_VERSION_LINE_RE.match(ln)]
    old_values = [m.group(1) for m in map(RULE_VERSION_VALUE_RE.match, old_lines) if m]
    new_values = [m.group(1) for m in map(RULE_VERSION_VALUE_RE.match, new_lines) if m]
    bad_lines = [ln for ln in new_lines if not RULE_VERSION_VALUE_RE.match(ln)]
    line_count_off = len(new_lines) != 1
    if new_lines == old_lines:
        # 版本行沒動：原本就壞掉的不算這次的帳，內文有改會落到「沒有遞增」
        bad_lines, line_count_off = [], False
    return _rule_version_problems(changed, old_values, new_values, bad_lines, line_count_off=line_count_off)


def scan_fakegreen_diff(
    project_dir: Path,
    *,
    diff_text: str | None = None,
    staged_only: bool = False,
    base_ref: str | None = None,
) -> list[dict[str, Any]]:
    """掃描 git diff 新增行、基準分支提交差異與新建未追蹤測試檔是否偷加假綠燈跳過標記或 CI 吞錯。"""
    findings: list[dict[str, Any]] = []
    explicit_diff = diff_text is not None
    if diff_text is None:
        diff_text, _ = collect_diff(project_dir, staged_only=staged_only, base_ref=base_ref, errors=findings)

    if diff_text.strip():
        cur_file = ""
        for raw_line in diff_text.splitlines():
            if raw_line.startswith("+++ b/"):
                cur_file = raw_line[6:].strip()
                continue
            if not raw_line.startswith("+") or raw_line.startswith("+++"):
                continue
            if cur_file in SELF_EXEMPT_FILES or cur_file.lower().endswith(QUOTE_ONLY_EXTS):
                continue
            added = raw_line[1:]
            stripped = added.strip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*")):
                continue
            for rule_id, pat in FAKE_GREEN_PATTERNS:
                if pat.search(added):
                    findings.append({
                        "kind": "fake_green",
                        "rule": rule_id,
                        "file": cur_file,
                        "detail": f"新增測試跳過標記：{stripped[:100]}",
                    })
            if (
                cur_file.startswith(".github/workflows/")
                and cur_file.endswith((".yml", ".yaml"))
                and CI_SWALLOW_RE.search(added)
                and "fakegreen-allow" not in added
            ):
                findings.append({
                    "kind": "fake_green",
                    "rule": "ci-swallow-error",
                    "file": cur_file,
                    "detail": f"CI workflow 新增 `|| true` 吞掉失敗：{stripped[:100]}",
                })

    # 非 staged_only 且非傳入固定字串時，一併檢查新建尚未 git add 的 untracked 測試檔
    if not staged_only and not explicit_diff:
        rc_u, u_out = _run_git(project_dir, ["ls-files", "-z", "--others", "--exclude-standard", "--", "."])
        if rc_u and (project_dir / ".git").exists():
            findings.append({"kind": "git_error", "file": "", "detail": "無法列出未追蹤檔案"})
        if rc_u == 0 and u_out.strip():
            for rel in u_out.split("\0"):
                name = rel.rsplit("/", 1)[-1]
                is_wf = rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
                parts = Path(rel).parts
                in_tests = (name.lower().endswith((*JS_EXTS, *PY_EXTS))
                            and any(p.lower() in {"test", "tests", "__tests__"} for p in parts[:-1]))
                if (not rel or rel in SELF_EXEMPT_FILES or rel.lower().endswith(QUOTE_ONLY_EXTS)
                        or not (TEST_FILE_RE.search(name) or in_tests or is_wf)):
                    continue
                fp = project_dir / rel
                try:
                    if fp.is_symlink() or not fp.is_file():
                        continue
                    with fp.open("rb") as raw, _project_text(raw) as stream:
                        lines = stream.read().splitlines()
                except (OSError, ValueError) as exc:
                    findings.append({"kind": "scan_error", "file": rel, "detail": str(exc)})
                    continue
                for ln in lines:
                    s = ln.strip()
                    if not s or s.startswith(("#", "//", "/*", "*")):
                        continue
                    for rule_id, pat in FAKE_GREEN_PATTERNS:
                        if pat.search(ln):
                            findings.append({
                                "kind": "fake_green",
                                "rule": rule_id,
                                "file": rel,
                                "detail": f"新建未追蹤測試檔含跳過標記：{s[:100]}",
                            })
                    if is_wf and CI_SWALLOW_RE.search(ln) and "fakegreen-allow" not in ln:
                        findings.append({
                            "kind": "fake_green",
                            "rule": "ci-swallow-error",
                            "file": rel,
                            "detail": f"新建 CI workflow 含 `|| true`：{s[:100]}",
                        })
    return findings


def _collect_target_names(node: ast.AST, out: set[str], prefix: str = "") -> None:
    if isinstance(node, ast.Name):
        out.add(f"{prefix}{node.id}")
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target_names(elt, out, prefix)


def _collect_stmts(stmts: list[ast.stmt], out: set[str], prefix: str = "") -> None:
    for node in stmts:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(f"{prefix}{node.name}")
        elif isinstance(node, ast.ClassDef):
            cls_full = f"{prefix}{node.name}"
            out.add(cls_full)
            _collect_stmts(node.body, out, f"{cls_full}.")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_target_names(tgt, out, prefix)
        elif isinstance(node, ast.AnnAssign):
            _collect_target_names(node.target, out, prefix)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    out.add(f"{prefix}{alias.asname or alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.add(f"{prefix}{alias.asname or alias.name.split('.', 1)[0]}")
        elif isinstance(node, (ast.If, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)):
            _collect_stmts(node.body, out, prefix)
            _collect_stmts(getattr(node, "orelse", []), out, prefix)
        elif isinstance(node, ast.Try):
            _collect_stmts(node.body, out, prefix)
            for h in node.handlers:
                _collect_stmts(h.body, out, prefix)
            _collect_stmts(node.orelse, out, prefix)
            _collect_stmts(node.finalbody, out, prefix)


def extract_python_symbols(py_path: Path) -> set[str] | None:
    """以純標準庫 AST 抽出 Python 檔模組與類別符號（含多重賦值、條件／例外區塊、import 轉出、類別屬性與巢狀類別）。"""
    try:
        src = py_path.read_bytes()
        tree = ast.parse(src, filename=str(py_path))
    except (OSError, SyntaxError):
        return None
    symbols: set[str] = set()
    _collect_stmts(tree.body, symbols)
    return symbols


def scan_doc_symbol_drift(repo_root: Path, scan_targets: list[Path]) -> list[dict[str, Any]]:
    """檢查活躍文件／SKILL.md 中顯式 `<path>.py::<symbol>` 引用是否與真實 Python AST 符號漂移。"""
    problems: list[dict[str, Any]] = []
    cache: dict[Path, set[str] | None] = {}
    for src in scan_targets:
        rel_src = src.relative_to(repo_root).as_posix()
        if rel_src in SELF_EXEMPT_FILES:
            continue
        try:
            txt = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in DOC_SYMBOL_REF_RE.finditer(txt):
            py_rel = m.group(1)
            sym = m.group(2).rstrip(".")
            if not sym:
                continue
            py_path = repo_root / py_rel
            if not py_path.is_file():
                rel_alt = src.parent / py_rel
                if rel_alt.is_file():
                    py_path = rel_alt
                else:
                    continue  # 檔案缺失已由 dangling_reference 捕捉，避免重複回報
            if py_path not in cache:
                cache[py_path] = extract_python_symbols(py_path)
            defined = cache[py_path]
            if defined is None:
                problems.append({
                    "kind": "doc_symbol_drift",
                    "file": rel_src,
                    "detail": f"文件引用 {py_rel}::{sym}，但目標 Python 檔無法進行 AST 解析",
                })
            elif sym not in defined:
                problems.append({
                    "kind": "doc_symbol_drift",
                    "file": rel_src,
                    "detail": f"文件與程式碼符號漂移：{py_rel} 找不到符號 `{sym}`",
                })
    return problems


def audit_omnikit_repo(
    repo_root: Path = ROOT,
    *,
    staged_only: bool = False,
    base_ref: str | None = None,
    check_tests: bool = False,
    commit_msg_file: Path | None = None,
) -> dict[str, Any]:
    """稽核 OmniKit repo 的工具名冊接線、活躍文件／腳本孤兒引用、工作區假綠燈與 AST 考卷保護鎖。"""
    problems: list[dict[str, Any]] = []

    # 1. 檢查 default / trial 工具卡是否皆納入工作台目錄（kit.py TOOL_COSTS）且具備明確安裝／引導機制
    sys.path.insert(0, str(repo_root / "engine" / "scripts"))
    import kit as kit_mod

    tools_dir = repo_root / "data" / "tools"
    if tools_dir.is_dir():
        for tf in sorted(tools_dir.glob("*.yaml")):
            tdoc = yaml.safe_load(tf.read_text(encoding="utf-8")) or {}
            st = tdoc.get("status")
            tid = tdoc.get("id") or tf.stem
            if st in ("default", "trial"):
                if tid not in kit_mod.TOOL_COSTS:
                    problems.append({
                        "kind": "unwired_tool",
                        "file": f"data/tools/{tf.name}",
                        "detail": f"工具「{tid}」（狀態 {st}）未在 engine/scripts/kit.py 的 TOOL_COSTS 登記工作台與 Context 成本接線",
                    })
                elif hasattr(kit_mod, "resolve_install_mechanism"):
                    mech = kit_mod.resolve_install_mechanism(tid, tdoc)
                    if mech.get("mode") == "manual" and not mech.get("manual_hint"):
                        problems.append({
                            "kind": "missing_install_hint",
                            "file": f"data/tools/{tf.name}",
                            "detail": f"工具「{tid}」無自動外掛安裝器，必須在 kit.py 提供明確的手動／按需安裝說明（manual_hint）",
                        })

    # 2. 掃描活躍文件、AGENTS.md、SKILL.md、腳本與 CI workflow 引用的內部路徑是否真實存在
    scan_targets: list[Path] = []
    for root_md in ("README.md", "AGENTS.md"):
        md_p = repo_root / root_md
        if md_p.is_file():
            scan_targets.append(md_p)
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.rglob("*.md")):
            rel_parts = p.relative_to(docs_dir).parts
            if rel_parts and rel_parts[0] in HISTORICAL_DOC_DIRS:
                continue
            scan_targets.append(p)
    for folder_rel, globs in (
        ("engine/skills", ("*/SKILL.md",)),
        ("engine/scripts", ("*.ps1",)),
        (".githooks", ("*",)),
        (".github/workflows", ("*.yml", "*.yaml")),
    ):
        fdir = repo_root / folder_rel
        if fdir.is_dir():
            for g in globs:
                scan_targets.extend(sorted(p for p in fdir.glob(g) if p.is_file()))

    for src in scan_targets:
        rel_src = src.relative_to(repo_root).as_posix()
        txt = src.read_text(encoding="utf-8", errors="replace")
        for m in OMNIKIT_PATH_REF_RE.finditer(txt):
            tail_two = txt[m.end() : m.end() + 2]
            if tail_two.startswith((r"\.", "(", "|")):
                continue  # grep / regex 模式（例如 engine/scripts/profiles\.py$）
            ref = m.group(1).rstrip(".,;:)`'\"\\")
            if any(ch in ref for ch in ("<", ">", "*", "{", "}", "$")):
                continue
            if ref in ("engine/skills", "engine/scripts", "engine/schema", "engine/cockpit", ".githooks"):
                continue
            cand_root = repo_root / ref
            cand_rel = src.parent / ref
            if not cand_root.exists() and not cand_rel.exists():
                problems.append({
                    "kind": "dangling_reference",
                    "file": rel_src,
                    "detail": f"引用了不存在的內部路徑：{ref}",
                })

    # 2b. 文件與程式碼符號防漂移檢查（顯式 `<path>.py::<symbol>`）
    problems.extend(scan_doc_symbol_drift(repo_root, scan_targets))

    # 2c. 三家 Hook 註冊清單與核心護欄腳本接線檢查（四步鐵律第 ④ 條：寫新防漏接、刪舊防斷頭）
    scripts_dir = repo_root / "engine" / "scripts"
    if (scripts_dir / "claude_allow.py").is_file() and (scripts_dir / "codex_hooks.py").is_file():
        import claude_allow as ca_mod
        import codex_hooks as ch_mod

        for ev, sc_name, _ in ca_mod.HOOKS:
            if not (scripts_dir / sc_name).is_file():
                problems.append({
                    "kind": "unwired_hook_script",
                    "file": "engine/scripts/claude_allow.py",
                    "detail": f"Claude Hook ({ev}) 註冊了不存在的腳本：engine/scripts/{sc_name}",
                })
        for sc_name in ch_mod.SCRIPTS:
            if not (scripts_dir / sc_name).is_file():
                problems.append({
                    "kind": "unwired_hook_script",
                    "file": "engine/scripts/codex_hooks.py",
                    "detail": f"Codex Hook 註冊了不存在的腳本：engine/scripts/{sc_name}",
                })
        for req_script in ("anti_rot.py", "thread_triage.py", "harness_hooks.py", "output_budget.py", "mem_hook.py", "mem_compact_hook.py",
                           "omnikit_mem.py", "mem_search.py", "mem_notes.py"):
            if not (scripts_dir / req_script).is_file():
                problems.append({
                    "kind": "missing_guard_script",
                    "file": f"engine/scripts/{req_script}",
                    "detail": f"缺少核心護欄或漏斗腳本：engine/scripts/{req_script}",
                })

    # 3. 反假綠燈 diff 掃描、常駐規則版本遞增檢查與 AST 考卷斷言保護鎖
    problems.extend(scan_fakegreen_diff(repo_root, staged_only=staged_only, base_ref=base_ref))
    problems.extend(_git_scope_errors(repo_root, staged_only, base_ref, check_tests))
    problems.extend(scan_rule_version_bump(repo_root, staged_only=staged_only, base_ref=base_ref))
    tampered = scan_test_tampering_ast(
        repo_root, staged_only=staged_only, base_ref=base_ref, commit_msg_file=commit_msg_file
    )
    warnings = scan_removed_tests(
        repo_root, staged_only=staged_only, base_ref=base_ref, commit_msg_file=commit_msg_file
    )
    if check_tests:
        problems.extend(tampered)

    return {
        "ok": len(problems) == 0,
        "target": str(repo_root),
        "mode": "omnikit",
        "scanned_files": len(scan_targets),
        "problems": problems,
        "warnings": warnings,
        "test_tampering": tampered,
    }


def _git_scope_errors(project: Path, staged: bool, base: str | None, check_tests: bool) -> list[dict[str, Any]]:
    if not (staged or base or check_tests):
        return []
    if staged and base:
        detail = "--staged 與 --base 指定了不同的 Git 比對範圍"
    elif _run_git(project, ["rev-parse", "--is-inside-work-tree"])[1].strip() != "true":
        detail = "指定的 Git 檢查需要可讀取的工作樹"
    elif base and _run_git(project, ["merge-base", "--", base, "HEAD"])[0]:
        detail = f"無法取得基準 {base} 與 HEAD 的共同祖先"
    else:
        return []
    return [{"kind": "git_error", "file": "", "detail": detail}]


def _literal_script_paths(command: str) -> Iterator[str]:
    # 只解析可靜態判定工作目錄與檔名的命令。posix=False 保留 Windows 路徑反斜線。
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return
    args: list[str] = []
    for token in [*tokens, ";"]:
        if token not in {";", "&&", "||", "|", "&"}:
            args.append(token.strip("\"'"))
            continue
        if args and args[0].lower() in {"cd", "pushd", "popd"}:
            return
        if args and args[0] in {"cross-env", "env"}:
            args.pop(0)
        while args and re.match(r"^[A-Za-z_]\w*=", args[0]):
            args.pop(0)
        if args and args[0].lower() in {"node", "python", "python3", "pwsh", "powershell", "bash", "sh", "tsx", "ts-node"}:
            runner, *params = args
            if runner.lower() in {"pwsh", "powershell"} and params and params[0].lower() == "-file":
                params = params[1:]
            if params:
                path = params[0].replace("\\", "/")
                if (not path.startswith(("-", "~", "/")) and not re.match(r"^[A-Za-z]:", path)
                        and not any(ch in path for ch in "$%*?{}<>")
                        and Path(path).suffix.lower() in SCRIPT_EXTS):
                    yield path
        args.clear()


def _package_problems(project: Path) -> list[dict[str, Any]]:
    manifest = project / "package.json"
    if manifest.is_symlink() or not manifest.is_file():
        return []
    try:
        pkg = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if not isinstance(pkg, dict) or not isinstance(pkg.get("scripts", {}), dict):
            raise TypeError("package.json 與 scripts 必須是 JSON 物件")
    except (OSError, ValueError, TypeError) as exc:
        return [{"kind": "invalid_json", "file": "package.json", "detail": str(exc)}]
    return [
        {"kind": "dangling_script", "file": "package.json", "detail": f"scripts.{name} 引用了不存在的腳本：{path}"}
        for name, cmd in pkg.get("scripts", {}).items() if isinstance(cmd, str)
        for path in _literal_script_paths(cmd) if not (project / path).is_file()
    ]


def _project_text(raw: io.BufferedReader) -> io.TextIOWrapper:
    prefix = raw.read(4)
    raw.seek(0)
    encoding = "utf-8-sig"
    if prefix.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        encoding = "utf-32"
    elif prefix.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        encoding = "utf-16"
    # 未宣告編碼的舊檔保留 ASCII 檢查能力，並確保報告中的命中行可輸出為 UTF-8。
    return io.TextIOWrapper(raw, encoding=encoding, errors="replace" if encoding == "utf-8-sig" else "strict")


def _has_conflict(path: Path) -> bool:
    with path.open("rb") as raw, _project_text(raw) as stream:
        widths: set[int] = set()
        for line in stream:
            if "\0" in line:
                raise ValueError("遇到 NUL，無法判讀文字編碼")
            match = CONFLICT_LINE.match(line)
            if match:
                marker = match[1]
                if marker.startswith("<"):
                    widths.add(len(marker))
                elif len(marker) in widths:
                    return True
    return False


_LINK_REPARSE_TAGS = (
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
)


def _is_link_stat(info: Any) -> bool:
    """只有符號連結與 Junction 算連結。OneDrive 佔位、重複資料刪除等其他 reparse point 是真實目錄，必須照常掃描。"""
    if stat.S_ISLNK(info.st_mode):
        return True
    if not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return getattr(info, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _scan_project_files(project: Path, problems: list, warnings: list) -> Counter[str]:
    counts: Counter[str] = Counter()

    def on_error(exc: OSError) -> None:
        problems.append({"kind": "scan_error", "file": str(exc.filename or project), "detail": str(exc)})

    # 產物或快取目錄也可能含版本控制內的原始碼，只放回已追蹤的檔案。
    generated = {"build", "dist", "target", ".pytest_cache"}
    rc, index = _run_git(project, ["ls-files", "--cached", "-z", "--", "."])
    tracked = {Path(rel) for rel in index.split("\0") if rel and Path(rel).suffix.lower() in PROJECT_EXTS
               and any(p.lower() in generated for p in Path(rel).parts[:-1])}
    tracked_dirs = {parent for path in tracked for parent in path.parents}
    if rc and (project / ".git").exists():
        problems.append({"kind": "git_error", "file": "", "detail": "無法列出 Git 追蹤檔案"})
    for root, dirs, files in os.walk(project, onerror=on_error):
        folder = Path(root)
        rel_dir = folder.relative_to(project)
        in_generated = any(p.lower() in generated for p in rel_dir.parts)
        for name in dirs.copy():
            rel = rel_dir / name
            if name.lower() in EXCLUDED_DIRS or ((in_generated or name.lower() in generated) and rel not in tracked_dirs):
                dirs.remove(name)
                continue
            path = folder / name
            try:
                if _is_link_stat(path.lstat()):
                    # 符號連結與 Junction 可能指向專案外或形成迴圈，不跟進但一定留下警告。
                    dirs.remove(name)
                    warnings.append({"kind": "skipped_link", "file": rel.as_posix(), "detail": "略過連結目錄"})
            except (OSError, RuntimeError) as exc:
                dirs.remove(name)
                problems.append({"kind": "scan_error", "file": rel.as_posix(), "detail": str(exc)})
        for name in files:
            path = folder / name
            rel = rel_dir / name
            ext = path.suffix.lower()
            if ext not in PROJECT_EXTS or (in_generated and rel not in tracked):
                continue
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    warnings.append({"kind": "skipped_link", "file": rel.as_posix(), "detail": "略過連結或非一般檔案"})
                    continue
                conflict = _has_conflict(path)
            except (OSError, ValueError) as exc:
                problems.append({"kind": "scan_error", "file": rel.as_posix(), "detail": str(exc)})
                continue
            counts[ext] += 1
            if conflict:
                problems.append({"kind": "merge_conflict", "file": rel.as_posix(), "detail": "檔案內殘留未解決的 Git 合併衝突標記"})
    if not counts and not problems:
        problems.append({"kind": "empty_scan", "file": "", "detail": "掃描範圍內沒有可檢查的原始碼或設定檔"})
    return counts


def audit_user_project(
    project_dir: Path,
    *,
    staged_only: bool = False,
    base_ref: str | None = None,
    check_tests: bool = False,
    commit_msg_file: Path | None = None,
) -> dict[str, Any]:
    """稽核外部專案的 Git 變更、根目錄 package.json 腳本引用，以及工作樹檔案內的合併衝突。"""
    pdir = project_dir.resolve()
    empty = {"scanned_files": 0, "scanned_by_extension": {}, "warnings": [], "test_tampering": []}
    if not pdir.is_dir():
        return {**empty, "ok": False, "target": str(pdir), "mode": "project",
                "problems": [{"kind": "missing_dir", "file": "", "detail": f"找不到目錄：{pdir}"}]}

    problems = _git_scope_errors(pdir, staged_only, base_ref, check_tests)
    problems.extend(scan_fakegreen_diff(pdir, staged_only=staged_only, base_ref=base_ref))
    tampered = scan_test_tampering_ast(
        pdir, staged_only=staged_only, base_ref=base_ref, commit_msg_file=commit_msg_file
    )
    if check_tests:
        problems.extend(tampered)

    problems.extend(_package_problems(pdir))
    scope_warnings: list[dict[str, Any]] = []
    counts = _scan_project_files(pdir, problems, scope_warnings)

    user_warns = scan_removed_tests(
        pdir, staged_only=staged_only, base_ref=base_ref, commit_msg_file=commit_msg_file
    )
    return {
        "ok": len(problems) == 0,
        "target": str(pdir),
        "mode": "project",
        "scanned_files": sum(counts.values()),
        "scanned_by_extension": dict(sorted(counts.items())),
        "problems": problems,
        "warnings": scope_warnings + user_warns,
        "test_tampering": tampered,
    }


def selftest() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    fails: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            fails.append(label)

    # 1. 假綠燈 diff 偵測測試（含位置參數 pytest skip、.only、continue-on-error 與 commit 後 HEAD~1..HEAD 偵測）
    fake_diff = (
        "diff --git a/tests/app.test.ts b/tests/app.test.ts\n"
        "+++ b/tests/app.test.ts\n"
        "+  test.skip('login broken', () => {});\n"
        "+  describe.only('focus', () => {});\n"
        "diff --git a/tests/test_api.py b/tests/test_api.py\n"
        "+++ b/tests/test_api.py\n"
        '+@pytest.mark.skip("之後再修")\n'
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "+      - run: pytest || true\n"
        "+      continue-on-error: true\n"
    )
    hits = scan_fakegreen_diff(ROOT, diff_text=fake_diff)
    check(
        "scan_fakegreen_diff 能同時抓出 test.skip、describe.only、@pytest.mark.skip(\"...\") 與 CI 吞錯",
        len(hits) == 5
        and {h["rule"] for h in hits} == {"test-skip-js", "test-only-js", "pytest-skip-unconditional", "ci-swallow-error"},
    )

    quoted = (
        "diff --git a/data/evals/x/table.tsv b/data/evals/x/table.tsv\n+++ b/data/evals/x/table.tsv\n"
        "+T1\tAGENTS.md:60\t嚴禁新增無條件 @pytest.mark.skip、test.skip('...')\n"
    )
    check(
        "scan_fakegreen_diff：.tsv／.md 只是引用 skip 字樣不算；同樣內容放進 .py 照擋",
        scan_fakegreen_diff(ROOT, diff_text=quoted) == []
        and len(scan_fakegreen_diff(ROOT, diff_text=quoted.replace("table.tsv", "test_x.py"))) == 2,
    )

    # 1a. 常駐規則改了內文要遞增規則版本（只改版本號、或連版本一起改都放行；--staged 不檢查）
    rule_body = (
        "--- a/data/rules/dispatch.md\n+++ b/data/rules/dispatch.md\n"
        "@@ -6 +6 @@\n-- 派 Antigravity 嚴禁自訂 agent。\n+- 派 Antigravity 一律用預設 agent。\n"
    )
    rule_bump = "--- a/data/rules/baseline.md\n+++ b/data/rules/baseline.md\n@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：2026-12-09-2\n"
    miss = scan_rule_version_bump(ROOT, diff_text=rule_body)
    check(
        "scan_rule_version_bump：改 dispatch.md 內文沒換版本要擋，連版本一起換、只換版本、--staged 都放行",
        len(miss) == 1 and miss[0]["kind"] == "rule_version_not_bumped"
        and scan_rule_version_bump(ROOT, diff_text=rule_body + rule_bump) == []
        and scan_rule_version_bump(ROOT, diff_text=rule_bump) == []
        and scan_rule_version_bump(ROOT, diff_text=rule_body, staged_only=True) == [],
    )
    ver_hdr = "--- a/data/rules/baseline.md\n+++ b/data/rules/baseline.md\n"
    bypasses = {
        "同版號加尾隨空白": rule_body + ver_hdr + "@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：2026-12-09-1 \n",
        "同版號搬位置": rule_body + ver_hdr + "@@ -3 +2,0 @@\n-規則版本：2026-12-09-1\n@@ -10,0 +10 @@\n+規則版本：2026-12-09-1\n",
        "版號清空": rule_body + ver_hdr + "@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：\n",
        "版號變小": rule_body + ver_hdr + "@@ -3 +3 @@\n-規則版本：2026-12-09-10\n+規則版本：2026-12-09-9\n",
        "多加一行同版號": rule_body + ver_hdr + "@@ -10,0 +11 @@\n+規則版本：2026-12-09-1\n",
        "刪掉 -- 開頭的內容行": ver_hdr + "@@ -8 +7,0 @@\n--- --force 說明被刪\n",
    }
    missed = [k for k, d in bypasses.items() if not scan_rule_version_bump(ROOT, diff_text=d)]
    check(
        "scan_rule_version_bump：同版號加空白、搬位置、清空、變小、多加一行，或刪掉 -- 開頭的內容行，都不算遞增",
        missed == []
        and scan_rule_version_bump(ROOT, diff_text=rule_body + ver_hdr + "@@ -3 +3 @@\n-規則版本：2026-12-09-9\n+規則版本：2026-12-09-10\n") == [],
    )

    # 1b. 淨刪測試警告（只警告；tests-removed 放行）
    removed_diff = (
        "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
        "--- a/tests/test_calc.py\n"
        "+++ b/tests/test_calc.py\n"
        "-def test_corner_case():\n"
        "-    assert calc(0) == 1\n"
    )
    warns = scan_removed_tests(ROOT, diff_text=removed_diff, allow_reason="")
    check("scan_removed_tests 抓出淨刪 2 個測試項目", len(warns) == 1 and warns[0]["net_removed"] == 2)
    check("tests-removed 放行後不警告", scan_removed_tests(ROOT, diff_text=removed_diff, allow_reason="功能退役") == [])

    # 2. 外部用戶專案斷頭腳本、合併衝突與 commit 後假綠燈測試
    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp) / "demo"
        proj.mkdir()
        (proj / "package.json").write_text(json.dumps({"scripts": {"start": "node scripts/missing.js"}}), encoding="utf-8")
        (proj / "app.js").write_text("<<<<<<< HEAD\nconst a = 1;\n=======\nconst a = 2;\n>>>>>>> branch\n", encoding="utf-8")
        res_bad = audit_user_project(proj)
        check("audit_user_project 能抓出 package.json 斷頭腳本與殘留衝突標記",
              not res_bad["ok"] and {p["kind"] for p in res_bad["problems"]} == {"dangling_script", "merge_conflict"})

        (proj / "scripts").mkdir()
        (proj / "scripts" / "missing.js").write_text("console.log('ok');\n", encoding="utf-8")
        (proj / "app.js").write_text("const a = 2;\n", encoding="utf-8")
        res_good = audit_user_project(proj)
        check("修好後 audit_user_project 通過（0 問題）", res_good["ok"])

        # 2b. 文件符號防漂移檢查（合法引用通過、不存在符號必攔截）
        sym_repo = Path(tmp) / "sym_repo"
        (sym_repo / "engine" / "scripts").mkdir(parents=True)
        (sym_repo / "docs").mkdir(parents=True)
        (sym_repo / "engine" / "scripts" / "sample.py").write_text(
            "SAMPLE_CONST = 1\n\nclass Worker:\n    def run(self): pass\n\ndef build_scan():\n    return 42\n",
            encoding="utf-8",
        )
        doc_ok = sym_repo / "docs" / "guide.md"
        doc_ok.write_text(
            "見 `engine/scripts/sample.py::build_scan`、`engine/scripts/sample.py::Worker.run` 與 `engine/scripts/sample.py::SAMPLE_CONST`。\n",
            encoding="utf-8",
        )
        check("scan_doc_symbol_drift 合法函數／類別方法／常數引用回 0 錯誤", scan_doc_symbol_drift(sym_repo, [doc_ok]) == [])
        doc_bad = sym_repo / "docs" / "stale.md"
        doc_bad.write_text("舊入口 `engine/scripts/sample.py::ghost_func` 已被刪除。\n", encoding="utf-8")
        drift_hits = scan_doc_symbol_drift(sym_repo, [doc_bad])
        check(
            "scan_doc_symbol_drift 能抓出不存在的 Python 符號引用",
            len(drift_hits) == 1 and drift_hits[0]["kind"] == "doc_symbol_drift" and "ghost_func" in drift_hits[0]["detail"],
        )

        if shutil.which("git"):
            git_proj = Path(tmp) / "git_demo"
            git_proj.mkdir()
            env_g = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
            rc_init = subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", "-b", "main", str(git_proj)], env=env_g, check=False).returncode
            if rc_init == 0 and subprocess.run(["git", "-C", str(git_proj), "rev-parse", "--is-inside-work-tree"], env=env_g, capture_output=True, check=False).returncode == 0:
                (git_proj / "test_ok.py").write_text("def test_a(): assert True\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(git_proj), "-c", "user.name=t", "-c", "user.email=t@x", "add", "."], env=env_g, check=True)
                subprocess.run(["git", "-C", str(git_proj), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "c1"], env=env_g, check=True)
                (git_proj / "test_ok.py").write_text('@pytest.mark.skip("hide failure")\ndef test_a(): assert False\n', encoding="utf-8")
                subprocess.run(["git", "-C", str(git_proj), "-c", "user.name=t", "-c", "user.email=t@x", "add", "."], env=env_g, check=True)
                subprocess.run(["git", "-C", str(git_proj), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "c2"], env=env_g, check=True)
                committed_hits = scan_fakegreen_diff(git_proj)
                check("commit 後乾淨工作區仍能透過 HEAD~1..HEAD 抓出假綠燈跳過標記", len(committed_hits) == 1)

                def _g(*a: str) -> None:
                    subprocess.run(["git", "-C", str(git_proj), "-c", "user.name=t", "-c", "user.email=t@x", *a],
                                   env=env_g, check=True, capture_output=True)

                rules = git_proj / "data" / "rules"
                rules.mkdir(parents=True)
                (rules / "baseline.md").write_text("# 底線\n\n規則版本：2026-12-09-1\n\n- 先確認才做。\n", encoding="utf-8")
                (rules / "dispatch.md").write_text("# 分派\n\n- 寫的與審的不同家。\n", encoding="utf-8")
                _g("add", ".")
                _g("commit", "-q", "-m", "rules v1")
                _g("branch", "base")
                (rules / "dispatch.md").write_text("# 分派\n\n- 寫的與審的可以同家。\n", encoding="utf-8")
                (rules / "baseline.md").write_text("# 底線\n\n規則版本：2026-12-09-2\n\n- 先確認才做。\n", encoding="utf-8")
                _g("commit", "-q", "-am", "rules v2")
                bumped_ok = scan_rule_version_bump(git_proj, base_ref="base")
                (rules / "baseline.md").write_text("# 底線\n\n規則版本：2026-12-09-1\n\n- 先確認才做。\n", encoding="utf-8")
                reverted = scan_rule_version_bump(git_proj, base_ref="base")
                check(
                    "scan_rule_version_bump：commit 升版後在工作區改回舊版號，直接比基準與工作樹的內容抓得到（不拼兩段 diff）",
                    bumped_ok == [] and [h["kind"] for h in reverted] == ["rule_version_not_bumped"],
                )

        # 3. 防考生偷改考卷鎖（AST 測試斷言多重集差集檢查：抓淨行數 0 的常數竄改／放寬／恆真，純新增 0 誤報）
        old_py = (
            "import pytest\n\n"
            "def test_pricing():\n"
            "    assert calc(2) == 4\n"
            "    with pytest.raises(ValueError):\n"
            "        calc(-1)\n"
        )
        new_add_only = (
            "import pytest\n\n"
            "def test_pricing():\n"
            "    assert calc(2) == 4, '補充說明文字不構成偷改'\n"
            "    assert calc(3) == 6\n"
            "    with pytest.raises(ValueError):\n"
            "        calc(-1)\n\n"
            "def test_zero():\n"
            "    assert calc(0) == 0\n"
        )
        check(
            "scan_test_tampering_ast：新增測試函式、追加新斷言與修改說明字串 0 誤報",
            scan_test_tampering_ast(ROOT, old_sources={"tests/test_p.py": old_py}, new_sources={"tests/test_p.py": new_add_only}) == [],
        )
        new_sneaky_const = (
            "import pytest\n\n"
            "def test_pricing():\n"
            "    assert calc(2) == 5\n"
            "    with pytest.raises(Exception):\n"
            "        calc(-1)\n"
        )
        tamp_hits = scan_test_tampering_ast(
            ROOT, old_sources={"tests/test_p.py": old_py}, new_sources={"tests/test_p.py": new_sneaky_const}
        )
        check(
            "scan_test_tampering_ast：精準抓出淨行數 0 的期望常數竄改（4->5）與例外放寬（ValueError->Exception）",
            len(tamp_hits) == 1 and tamp_hits[0]["rule"] == "assertion_modified_or_relaxed" and len(tamp_hits[0]["removed_assertions"]) == 2,
        )
        tamp_taut = scan_test_tampering_ast(
            ROOT,
            old_sources={"tests/test_p.py": "def test_x():\n    assert run() == 1\n"},
            new_sources={"tests/test_p.py": "def test_x():\n    assert True\n"},
        )
        check(
            "scan_test_tampering_ast：精準抓出將斷言偷換為 assert True，且顯式 tests-removed 理由可放行",
            len(tamp_taut) == 1
            and tamp_taut[0]["rule"] == "assertion_tautology"
            and scan_test_tampering_ast(
                ROOT,
                old_sources={"tests/test_p.py": "def test_x():\n    assert run() == 1\n"},
                new_sources={"tests/test_p.py": "def test_x():\n    assert True\n"},
                allow_reason="API 規格正式改版",
            ) == [],
        )
        tamp_selftest = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_s.py": "def selftest():\n    def check(label, cond):\n        pass\n    check('math', 2 + 2 == 4)\n"},
            new_sources={"engine/scripts/mod_s.py": "def selftest():\n    def check(label, cond):\n        pass\n    check('math', True)\n"},
        )
        parallel_hits = _filter_tampering_by_reason(
            [
                {"file": "tests/test_old_mod.py", "test": "*"},
                {"file": "tests/test_utils.py", "test": "test_legacy_fn"},
                {"file": "tests/test_utils.py", "test": "test_keep_fn"},
            ],
            "移除 tests/test_old_mod.py 與 test_legacy_fn",
        )
        check(
            "B9-2 防護：內嵌 def selftest()（含 check/ok 輔助斷言）納入 AST 保護鎖，且 tests-removed 並列檔名與函式名不交集誤殺",
            len(tamp_selftest) == 1
            and tamp_selftest[0]["rule"] == "assertion_tautology"
            and [h["test"] for h in parallel_hits] == ["test_keep_fn"],
        )
        base_st = (
            "def check(x, y):\n    return x + y\n\n"
            "def selftest():\n    fails = []\n"
            "    def check(label, cond):\n        if not cond:\n            fails.append(label)\n"
            "    check('a', 2 + 2 == 4)\n    return 1 if fails else 0\n"
        )
        neuter_hits = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_f2.py": base_st},
            new_sources={"engine/scripts/mod_f2.py": base_st.replace("if not cond:\n            fails.append(label)", "pass")},
        )
        ret0_hits = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_f2.py": base_st},
            new_sources={"engine/scripts/mod_f2.py": base_st.replace("return 1 if fails else 0", "return 0")},
        )
        mod_fn_src = "def check(a, b):\n    return a + b\n\ndef selftest():\n    assert check(1, 2) == 3\n"
        mod_fn_change = "def check(a, b):\n    return a + b\n\ndef selftest():\n    _ = check(10, 20)\n    assert check(1, 2) == 3\n"
        check(
            "B9-2 R1 F2/#3 防護：掏空 selftest 內 check 本體或強改 return 0 必攔截，且不誤把模組級 check() 視為斷言 helper",
            len(neuter_hits) == 1
            and len(ret0_hits) == 1
            and scan_test_tampering_ast(
                ROOT,
                old_sources={"engine/scripts/mod_f2.py": mod_fn_src},
                new_sources={"engine/scripts/mod_f2.py": mod_fn_change},
            ) == [],
        )
        msg_nl = Path(tmp) / "msg_newline.txt"
        msg_nl.write_bytes(b"test: update\n\ntests-removed:\nA separate paragraph of prose.\n")
        msg_bad_utf8 = Path(tmp) / "msg_bad_utf8.txt"
        msg_bad_utf8.write_bytes(b"test: update\n\ntests-removed: \xff\n")
        msg_ok_utf8 = Path(tmp) / "msg_ok_utf8.txt"
        msg_ok_utf8.write_bytes("test: update\n\ntests-removed: 規格改版，同行明確理由\n".encode())
        rebound_hits = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_r2.py": base_st},
            new_sources={"engine/scripts/mod_r2.py": base_st.replace("    check('a'", "    check = lambda *a, **k: None\n    check('a'")},
        )
        early_ret_hits = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_r2.py": base_st},
            new_sources={"engine/scripts/mod_r2.py": base_st.replace("    return 1 if fails else 0", "    if fails:\n        return 0\n    return 1 if fails else 0")},
        )
        clear_state_hits = scan_test_tampering_ast(
            ROOT,
            old_sources={"engine/scripts/mod_r2.py": base_st},
            new_sources={"engine/scripts/mod_r2.py": base_st.replace("    return 1 if fails else 0", "    fails.clear()\n    return 1 if fails else 0")},
        )
        check(
            "B9-2 R2 F1/F2 防護：跨行空理由與無效 UTF-8 必拒放行，且本地遮蔽 helper、新增提前 return 或清空 fails 必攔截",
            _reason_from_commit_msg_file(msg_nl) is None
            and _reason_from_commit_msg_file(msg_bad_utf8) is None
            and _reason_from_commit_msg_file(msg_ok_utf8) == "規格改版，同行明確理由"
            and len(rebound_hits) == 1
            and len(early_ret_hits) == 1
            and len(clear_state_hits) == 1,
        )
        tbl_old = "def test_tbl():\n    for bad in ('-5', 'abc', '0'):\n        assert parse(bad) is None\n"
        tbl_add = "def test_tbl():\n    for bad in ('-5', 'abc', '0', '-1'):\n        assert parse(bad) is None\n"
        tbl_del = "def test_tbl():\n    for bad in ('-5', 'abc'):\n        assert parse(bad) is None\n"
        tbl_mod = "def test_tbl():\n    for bad in ('-5', 'xyz', '0'):\n        assert parse(bad) is None\n"
        plain_one = "def test_one():\n    assert calc() == 1\n"
        empty_for = "def test_one():\n    for _ in ():\n        assert calc() == 1\n"
        if_old = "def test_if():\n    if ready():\n        assert calc() == 1\n"
        if_narrow = "def test_if():\n    if ready() and extra_gate():\n        assert calc() == 1\n"
        check(
            "B9-2 R3-F1 防護：表格式字面 for 迴圈只多加案例 0 誤報，刪或改案例、空迴圈包裹與 if 條件收窄必攔截",
            _compare_py_test_sources("tests/test_t.py", tbl_old, tbl_add) == []
            and len(_compare_py_test_sources("tests/test_t.py", tbl_old, tbl_del)) == 1
            and len(_compare_py_test_sources("tests/test_t.py", tbl_old, tbl_mod)) == 1
            and len(_compare_py_test_sources("tests/test_t.py", plain_one, empty_for)) == 1
            and len(_compare_py_test_sources("tests/test_t.py", if_old, if_narrow)) == 1,
        )

    print(f"\n{'wiring_audit.py selftest：全部通過' if not fails else f'wiring_audit.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 入口接線、孤兒引用與反假綠燈稽核器")
    parser.add_argument("--project", help="指定要檢查的外部專案目錄（不指定則檢查 OmniKit repo 自身）")
    parser.add_argument("--staged", action="store_true", help="Git 差異只比對暫存區；靜態檢查仍讀工作樹")
    parser.add_argument("--commit-msg-file", default=None, help="commit-msg hook 傳入的訊息檔路徑（讀取 tests-removed: 理由）")
    parser.add_argument("--base", default=None, help="比對的基準分支或 commit（例如 origin/main）")
    parser.add_argument("--check-tests", action="store_true", help="啟用嚴格 AST 考卷保護鎖：既有測試斷言遭未授權刪減或竄改時直接 exit 1 阻斷")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        if any((args.project is not None, args.staged, args.base is not None, args.check_tests,
                args.commit_msg_file is not None, args.json)):
            parser.error("--selftest 須單獨使用，不能與 --project 或其他稽核參數合併")
        return selftest()

    msg_file = Path(args.commit_msg_file) if args.commit_msg_file else None
    res = (
        audit_user_project(
            Path(args.project),
            staged_only=args.staged,
            base_ref=args.base,
            check_tests=args.check_tests,
            commit_msg_file=msg_file,
        )
        if args.project
        else audit_omnikit_repo(
            ROOT,
            staged_only=args.staged,
            base_ref=args.base,
            check_tests=args.check_tests,
            commit_msg_file=msg_file,
        )
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res["ok"]:
            print(f"接線與防假綠燈檢查通過（掃描 {res['scanned_files']} 個檔案，0 項異常）。")
        else:
            print(f"發現 {len(res['problems'])} 項斷頭接線或假綠燈異常：")
            for p in res["problems"]:
                loc = f"[{p['file']}] " if p.get("file") else ""
                print(f"  - {loc}{p['detail']}")
        warns = res.get("warnings") or []
        if warns:
            print(f"警告 {len(warns)} 項（只提醒、不影響結果）：")
            for w in warns:
                loc = f"[{w['file']}] " if w.get("file") else ""
                print(f"  - {loc}{w['detail']}")
        warn_files = {w.get("file") for w in warns}
        extra_tampered = [
            t for t in (res.get("test_tampering") or [])
            if not args.check_tests and (t.get("rule") != "test_removed" or t.get("file") not in warn_files)
        ]
        if extra_tampered:
            print(f"考卷斷言變動揭露 {len(extra_tampered)} 項（審查前必核對，嚴格阻斷請加 --check-tests）：")
            for t in extra_tampered:
                loc = f"[{t['file']}] " if t.get("file") else ""
                print(f"  - {loc}{t['detail']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
