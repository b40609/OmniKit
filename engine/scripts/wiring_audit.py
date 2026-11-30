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
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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

OMNIKIT_PATH_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:engine/(?:scripts|skills|schema|cockpit)|scripts|\.githooks)/[A-Za-z0-9_./-]+)"
)
# 顯式文件符號引用語法（借鏡 Graphify test_architecture_doc.py 防文件與程式碼漂移）：
# 例如 engine/scripts/competitor_watch.py::build_scan_packet 或 engine/scripts/kit.py::TOOL_COSTS
DOC_SYMBOL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:engine/(?:scripts|cockpit)|scripts)/[A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_.]*)"
)
HISTORICAL_DOC_DIRS = {"proposals", "evals", "reports", "reviews", "v2"}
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
        proc = subprocess.run([git_exe, "-C", str(cwd), "-c", "core.longpaths=true", *args], check=False, **kw)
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
            if cur_file in SELF_EXEMPT_FILES or cur_file.endswith(".md"):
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
            if cur_file.startswith(".github/workflows/") and cur_file.endswith((".yml", ".yaml")):
                if CI_SWALLOW_RE.search(added) and "fakegreen-allow" not in added:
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
                if not rel or rel in SELF_EXEMPT_FILES or not (TEST_FILE_RE.search(name) or is_wf):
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


def audit_omnikit_repo(repo_root: Path = ROOT, *, staged_only: bool = False, base_ref: str | None = None) -> dict[str, Any]:
    """稽核 OmniKit repo 的工具名冊接線、活躍文件／腳本孤兒引用與工作區假綠燈。"""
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

    # 2. 掃描活躍文件、SKILL.md、腳本與 CI workflow 引用的內部路徑是否真實存在
    scan_targets: list[Path] = []
    readme = repo_root / "README.md"
    if readme.is_file():
        scan_targets.append(readme)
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

    # 3. 反假綠燈 diff 掃描
    problems.extend(scan_fakegreen_diff(repo_root, staged_only=staged_only, base_ref=base_ref))

    return {
        "ok": len(problems) == 0,
        "target": str(repo_root),
        "mode": "omnikit",
        "scanned_files": len(scan_targets),
        "problems": problems,
        "warnings": scan_removed_tests(repo_root, staged_only=staged_only, base_ref=base_ref),
    }


def audit_user_project(project_dir: Path, *, staged_only: bool = False, base_ref: str | None = None) -> dict[str, Any]:
    """稽核任意外部用戶專案：抓假綠燈作弊、package.json / workflow 斷頭腳本引用與未提交衝突標記。"""
    pdir = project_dir.resolve()
    if not pdir.is_dir():
        return {"ok": False, "target": str(pdir), "mode": "project", "problems": [{"kind": "missing_dir", "file": "", "detail": f"找不到目錄：{pdir}"}]}

    problems: list[dict[str, Any]] = []
    problems.extend(scan_fakegreen_diff(pdir, staged_only=staged_only, base_ref=base_ref))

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

    return {
        "ok": len(problems) == 0,
        "target": str(pdir),
        "mode": "project",
        "scanned_files": checked,
        "problems": problems,
        "warnings": scan_removed_tests(pdir, staged_only=staged_only, base_ref=base_ref),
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

    print(f"\n{'wiring_audit.py selftest：全部通過' if not fails else f'wiring_audit.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 入口接線、孤兒引用與反假綠燈稽核器")
    parser.add_argument("--project", help="指定要檢查的外部專案目錄（不指定則檢查 OmniKit repo 自身）")
    parser.add_argument("--staged", action="store_true", help="只掃描 git staged 變更（pre-commit hook 用）")
    parser.add_argument("--base", default=None, help="比對的基準分支或 commit（例如 origin/main）")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    res = (
        audit_user_project(Path(args.project), staged_only=args.staged, base_ref=args.base)
        if args.project
        else audit_omnikit_repo(ROOT, staged_only=args.staged, base_ref=args.base)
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
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
