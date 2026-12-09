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
import functools
import json
import operator
import os
import re
import shutil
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
    ("test-skip-js", re.compile(r"\b(?:it|test|describe)\.skip\s*\(\s*['\"`]")),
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
    re.compile(r"^\s*(?:async\s+)?def\s+test_?\w*\s*\("),
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bself\.assert[A-Z]\w*\s*\("),
)
JS_TEST_ITEM_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![\w.$])(?:it|test)\s*\("),  # 排除 regex.test(…)、submit(…) 這類
    re.compile(r"(?<![\w.$])expect\s*\("),
)
PY_EXTS = (".py",)
JS_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
TESTS_REMOVED_RE = re.compile(r"(?im)^\s*tests-removed\s*:\s*(\S.*)$")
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


def _run_git(cwd: Path, args: list[str]) -> tuple[int, str]:
    git_exe = shutil.which("git")
    if not git_exe or not cwd.is_dir():
        return 1, ""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    extra_cfg = ["-c", "core.longpaths=true", "-c", "core.quotepath=off"]
    if os.name == "nt" and "GIT_CONFIG_GLOBAL" not in env:
        home_s = env.get("HOME") or env.get("USERPROFILE") or ""
        if len(home_s) > 240:
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            extra_cfg.extend(["-c", "safe.directory=*"])
    kw: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 8,
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([git_exe, "-C", str(cwd), *extra_cfg, *args], check=False, **kw)
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def collect_diff(project_dir: Path, *, staged_only: bool = False, base_ref: str | None = None) -> tuple[str, list[str]]:
    """收集要稽核的 git diff（--unified=0）：staged、工作區對 HEAD、基準分支提交差異，或 commit 後的 HEAD~1..HEAD。
    回傳 (diff 文字, 涵蓋的 commit 範圍)；commit 範圍給 `tests-removed:` 放行讀 commit 訊息用。"""
    chunks: list[str] = []
    ranges: list[str] = []
    if staged_only:
        rc, out = _run_git(project_dir, ["diff", "--cached", "--unified=0", "--", "."])
        if rc == 0 and out.strip():
            chunks.append(out)
        return "\n".join(chunks), ranges

    rc, out = _run_git(project_dir, ["diff", "HEAD", "--unified=0", "--", "."])
    if rc != 0:
        rc, out = _run_git(project_dir, ["diff", "--cached", "--unified=0", "--", "."])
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
        rc_r, out_r = _run_git(project_dir, ["diff", f"{resolved_base}...HEAD", "--unified=0", "--", "."])
        if rc_r == 0 and out_r.strip():
            chunks.append(out_r)
            ranges.append(f"{resolved_base}..HEAD")
    elif not chunks:
        rc_h, out_h = _run_git(project_dir, ["diff", "HEAD~1..HEAD", "--unified=0", "--", "."])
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


def tests_removed_allowance(project_dir: Path, ranges: list[str]) -> str | None:
    """`tests-removed: <理由>` 放行：先看環境變數 OMNIKIT_TESTS_REMOVED，再看掃描範圍內的 commit 訊息。回傳理由或 None。"""
    env_reason = os.environ.get(TESTS_REMOVED_ENV, "").strip()
    if env_reason:
        return env_reason
    for rng in ranges:
        rc, out = _run_git(project_dir, ["log", "--format=%B", rng])
        if rc == 0:
            m = TESTS_REMOVED_RE.search(out)
            if m:
                return m.group(1).strip()
    return None


def scan_removed_tests(
    project_dir: Path,
    *,
    diff_text: str | None = None,
    staged_only: bool = False,
    base_ref: str | None = None,
    allow_reason: str | None = None,
) -> list[dict[str, Any]]:
    """淨刪測試警告：同一檔案 diff 的刪除行（`-`，排除 `---`）比新增行多出的測試定義與斷言數 > 0 就列一則。
    只回警告，呼叫端不把它算進 problems；有 `tests-removed:` 放行理由就回空清單。"""
    ranges: list[str] = []
    if diff_text is None:
        diff_text, ranges = collect_diff(project_dir, staged_only=staged_only, base_ref=base_ref)
    if not diff_text.strip():
        return []
    if allow_reason is None:
        allow_reason = tests_removed_allowance(project_dir, ranges)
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


PY_PROTECTED_TEST_RE = re.compile(r"(?:^|/)(?:tests/.+\.py|test_[^/]+\.py|[^/]+_test\.py)$", re.IGNORECASE)


def _is_protected_py_test(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm or norm in SELF_EXEMPT_FILES or not norm.lower().endswith(".py"):
        return False
    return bool(PY_PROTECTED_TEST_RE.search(norm))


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


def _collect_func_assertions(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> Counter[str]:
    """抽取單一測試函式內所有斷言的正規化 AST 結構簽章多重集（忽略註解、空白排版與 assert 說明字串）。"""
    counts: Counter[str] = Counter()
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Assert):
            counts[f"assert {ast.unparse(sub.test)}"] += 1
        elif isinstance(sub, (ast.With, ast.AsyncWith)):
            for item in sub.items:
                if _is_pytest_raises_call(item.context_expr) and isinstance(item.context_expr, ast.Call):
                    counts[f"with {_norm_call_sig(item.context_expr)}"] += 1
        elif (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and isinstance(sub.func.value, ast.Name)
            and sub.func.value.id == "self"
            and sub.func.attr.startswith("assert")
        ):
            counts[_norm_call_sig(sub, drop_msg_kw=True)] += 1
    return counts


def _extract_py_test_assertions(source: str) -> dict[str, Counter[str]] | None:
    """回傳 {測試函式全名: Counter(正規化斷言簽章)}；語法錯誤回 None。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    out: dict[str, Counter[str]] = {}

    def visit_suite(stmts: list[ast.stmt], cls_prefix: str = "") -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "test" or node.name.startswith("test_"):
                    out[f"{cls_prefix}{node.name}"] = _collect_func_assertions(node)
            elif isinstance(node, ast.ClassDef):
                visit_suite(node.body, f"{cls_prefix}{node.name}.")

    visit_suite(tree.body)
    return out


def _is_tautology_sig(sig: str) -> bool:
    if not sig.startswith("assert "):
        return False
    expr_s = sig[7:].strip()
    try:
        expr = ast.parse(expr_s, mode="eval").body
    except SyntaxError:
        return False
    return isinstance(expr, ast.Constant) and bool(expr.value) is True


def _compare_py_test_sources(rel_file: str, old_src: str, new_src: str | None) -> list[dict[str, Any]]:
    """對單一 Python 測試檔比對基準版與當前版的 AST 斷言多重集差集（純新增測試或新增斷言 0 誤報）。"""
    old_map = _extract_py_test_assertions(old_src)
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
                "若因功能退役合法移除，請於 commit 訊息註明 `tests-removed: <理由>`"
            ),
        }]
    new_map = _extract_py_test_assertions(new_src)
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
                    "禁止刪除既有測試考卷，若屬功能退役請寫 `tests-removed: <理由>`"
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
                "嚴禁為讓測試轉綠而偷改考卷（合法規格變更請於 commit 寫明 `tests-removed: <理由>`）"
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
    if not reason or not reason.strip():
        return findings
    txt = reason.strip()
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
    def _sub_quoted_pair(m: re.Match[str]) -> str:
        _add_pair(m.group(2), m.group(3))
        return " "

    cleaned = re.sub(
        r"""(["'`])([^"'`\r\n]+?\.py)::((?:Test[A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]+)\1""",
        _sub_quoted_pair,
        txt,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"""(["'`])([^"'`\r\n]+?\.py)\1::((?:Test[A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]+)""",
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
    for m in re.finditer(rf"({unquoted_path})::((?:Test[A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]+)", cleaned):
        _add_pair(m.group(1), m.group(2))
    cleaned = re.sub(rf"{unquoted_path}::(?:Test[A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]+", " ", cleaned)

    unquoted_py = r"""[^\s"'`,;()[\]{}:：；，、（）【】]+\.py(?=$|[\s"'`,;()[\]{}:：；，、（）【】])"""
    for m in re.finditer(unquoted_py, cleaned, re.IGNORECASE):
        _add_file(m.group(0))
    cleaned2 = re.sub(unquoted_py, " ", cleaned, flags=re.IGNORECASE)
    test_tokens = set(re.findall(r"\b(?:Test[A-Za-z0-9_]*\.)?test_[A-Za-z0-9_]+\b", cleaned2))
    if not explicit_pairs and not file_specs and not test_tokens:
        return []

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
            matched = any(_match_test_file_spec(k, v, norm_f, f_stem) for k, v in file_specs) and (
                t_name in test_tokens or t_short in test_tokens
            )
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
                new_s = fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else None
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
        return _filter_tampering_by_reason(out_direct, allow_reason)

    rc_top, top_out = _run_git(project_dir, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out.strip():
        return []
    repo_top = Path(top_out.strip())
    explicit_allow = allow_reason if allow_reason is not None else os.environ.get(TESTS_REMOVED_ENV, "").strip()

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
        _collect_batch(st_pairs, explicit_allow if allow_reason is not None or explicit_allow else None)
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
                    return allow_reason
                if explicit_allow:
                    return explicit_allow
                rc_msg, msg_out = _run_git(repo_top, ["log", "-1", "--format=%B", c_sha])
                m = TESTS_REMOVED_RE.search(msg_out) if rc_msg == 0 else None
                return m.group(1).strip() if m else None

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
                    new_ast_map = _extract_py_test_assertions(new_src_common) if new_src_common is not None else None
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
                            old_ast_maps = [_extract_py_test_assertions(p_map[rel_f][0]) for p_map in per_parent_pairs]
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
        wt_reason = allow_reason if allow_reason is not None else (explicit_allow or None)
        _collect_batch(wt_pairs, wt_reason)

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
        diff_text, _ = collect_diff(project_dir, staged_only=staged_only, base_ref=base_ref)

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
        rc_top, top_out = _run_git(project_dir, ["rev-parse", "--show-toplevel"])
        repo_top = Path(top_out.strip()) if rc_top == 0 and top_out.strip() else project_dir
        rc_u, u_out = _run_git(project_dir, ["ls-files", "--others", "--exclude-standard"])
        if rc_u == 0 and u_out.strip():
            for rel in u_out.splitlines():
                rel = rel.strip()
                name = rel.rsplit("/", 1)[-1]
                is_wf = rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
                if (not rel or rel in SELF_EXEMPT_FILES or rel.lower().endswith(QUOTE_ONLY_EXTS)
                        or not (TEST_FILE_RE.search(name) or is_wf)):
                    continue
                fp = (project_dir / rel) if (project_dir / rel).is_file() else (repo_top / rel)
                if not fp.is_file():
                    continue
                try:
                    lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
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
        src = py_path.read_text(encoding="utf-8", errors="replace")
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
        for req_script in ("anti_rot.py", "thread_triage.py", "harness_hooks.py", "mem_hook.py", "mem_compact_hook.py",
                           "omnikit_mem.py", "mem_search.py", "mem_notes.py"):
            if not (scripts_dir / req_script).is_file():
                problems.append({
                    "kind": "missing_guard_script",
                    "file": f"engine/scripts/{req_script}",
                    "detail": f"缺少核心護欄或漏斗腳本：engine/scripts/{req_script}",
                })

    # 3. 反假綠燈 diff 掃描與 AST 考卷斷言保護鎖
    problems.extend(scan_fakegreen_diff(repo_root, staged_only=staged_only, base_ref=base_ref))
    problems.extend(scan_rule_version_bump(repo_root, staged_only=staged_only, base_ref=base_ref))
    tampered = scan_test_tampering_ast(repo_root, staged_only=staged_only, base_ref=base_ref)
    warnings = scan_removed_tests(repo_root, staged_only=staged_only, base_ref=base_ref)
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


def audit_user_project(
    project_dir: Path,
    *,
    staged_only: bool = False,
    base_ref: str | None = None,
    check_tests: bool = False,
) -> dict[str, Any]:
    """稽核任意外部用戶專案：抓假綠燈作弊、package.json / workflow 斷頭腳本引用、未提交衝突標記與 AST 考卷保護鎖。"""
    pdir = project_dir.resolve()
    if not pdir.is_dir():
        return {"ok": False, "target": str(pdir), "mode": "project", "problems": [{"kind": "missing_dir", "file": "", "detail": f"找不到目錄：{pdir}"}]}

    problems: list[dict[str, Any]] = []
    problems.extend(scan_fakegreen_diff(pdir, staged_only=staged_only, base_ref=base_ref))
    tampered = scan_test_tampering_ast(pdir, staged_only=staged_only, base_ref=base_ref)
    if check_tests:
        problems.extend(tampered)

    # 1. 檢查 package.json 裡的本地檔案引用（如 node scripts/xxx.js）是否存在
    pkg_json = pdir / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            for sname, scmd in (pkg.get("scripts") or {}).items():
                if not isinstance(scmd, str):
                    continue
                for m in re.finditer(r"(?:node|python|pwsh|bash|sh|tsx|ts-node)\s+([./A-Za-z0-9_-]+\.(?:js|mjs|cjs|ts|py|ps1|sh))", scmd):
                    rel_f = m.group(1)
                    if not (pdir / rel_f).is_file():
                        problems.append({
                            "kind": "dangling_script",
                            "file": "package.json",
                            "detail": f"scripts.{sname} 引用了不存在的腳本：{rel_f}",
                        })
        except (OSError, ValueError):
            problems.append({"kind": "invalid_json", "file": "package.json", "detail": "package.json 不是合法的 JSON"})

    # 2. 掃描常見原始碼是否有殘留 Git 合併衝突標記 `<<<<<<< `
    skip_dirs = {".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__", ".next", "target"}
    checked = 0
    for root_s, dirs, files in os.walk(pdir):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fn in files:
            if not fn.endswith((".py", ".js", ".ts", ".tsx", ".jsx", ".vue", ".html", ".css", ".json", ".yaml", ".yml")):
                continue
            fp = Path(root_s) / fn
            checked += 1
            if checked > 1500:
                break
            try:
                content = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if re.search(r"(?m)^<<<<<<<\s", content) and re.search(r"(?m)^>>>>>>>\s", content):
                problems.append({
                    "kind": "merge_conflict",
                    "file": fp.relative_to(pdir).as_posix(),
                    "detail": "檔案內殘留未解決的 Git 合併衝突標記（<<<<<<<）",
                })
        if checked > 1500:
            break

    user_warns = scan_removed_tests(pdir, staged_only=staged_only, base_ref=base_ref)
    return {
        "ok": len(problems) == 0,
        "target": str(pdir),
        "mode": "project",
        "scanned_files": checked,
        "problems": problems,
        "warnings": user_warns,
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

    print(f"\n{'wiring_audit.py selftest：全部通過' if not fails else f'wiring_audit.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 入口接線、孤兒引用與反假綠燈稽核器")
    parser.add_argument("--project", help="指定要檢查的外部專案目錄（不指定則檢查 OmniKit repo 自身）")
    parser.add_argument("--staged", action="store_true", help="只掃描 git staged 變更（pre-commit hook 用）")
    parser.add_argument("--base", default=None, help="比對的基準分支或 commit（例如 origin/main）")
    parser.add_argument("--check-tests", action="store_true", help="啟用嚴格 AST 考卷保護鎖：既有測試斷言遭未授權刪減或竄改時直接 exit 1 阻斷")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    res = (
        audit_user_project(Path(args.project), staged_only=args.staged, base_ref=args.base, check_tests=args.check_tests)
        if args.project
        else audit_omnikit_repo(ROOT, staged_only=args.staged, base_ref=args.base, check_tests=args.check_tests)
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
