# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""文字規則清債稽核：把給 agent 看的文字切成「條」，套上 classification.yaml 的判定，產出逐條分類表並檢查覆蓋率。

切條規則（以 base_sha 的檔案內容為準，行號都是 base 的行號）：
- Markdown：標題一行一條；清單項目連同縮排續行一條；表格每列一條（表頭加分隔列算一條）；fenced code 整塊一條；
  其餘連續非空行（段落）一條；YAML frontmatter 每個頂層鍵一條。
- YAML 檔與 Markdown 裡的 yaml 區塊：連續註解行一條、連續非註解行一條。
判定規則：classification.yaml 每個檔一串 {at, class, action, reason, guard, done}；一條的起始行落在 at 範圍內就套用，
後面的規則蓋前面的（先寫整檔預設，再寫逐條例外）；規則可加 kinds 只套某幾種條（例如 yaml-comment）。標題、表頭與 frontmatter 名稱類只被整檔預設蓋到時自動歸 0 類。
沒有對到任何一條起始行的規則算錯（防行號寫錯而默默沒套用）。

另外標兩件事（給人判讀，不參與判定）：
- locked：這條含有 tests/*.py 字串常數（>= 12 bytes、不是單一識別字）逐字出現的片語，刪改前要先確認不會打破考卷。

用法：
  uv run audit.py check      # 覆蓋率與統計（有沒覆蓋到的條就 exit 1）
  uv run audit.py render     # 寫 classification.tsv
  uv run audit.py --selftest
"""
from __future__ import annotations

import ast
import csv
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SPEC = HERE / "classification.yaml"
TSV = HERE / "classification.tsv"

CLASSES = {
    "0": "非條文（標題、表頭、frontmatter 名稱等結構）",
    "1": "重複了程式碼或他處已表達的事 → 刪",
    "2": "能機器強制 → 改成 lint／測試／hook 後刪",
    "3": "不可化約的判斷 → 精簡後保留",
}
ACTIONS = {"刪", "改護欄後刪", "已有護欄可刪", "精簡", "保留", "提案", "消融", "鎖定"}
# 只被整檔預設（at: "*"）蓋到時自動歸 0 類；有逐條規則點名就照規則
STRUCTURAL = {"heading", "table-header", "frontmatter:name", "frontmatter:argument-hint", "frontmatter:disable-model-invocation"}


@dataclass
class Clause:
    file: str
    start: int
    end: int
    kind: str
    text: str
    meta: dict = field(default_factory=dict)

    @property
    def nbytes(self) -> int:
        return len(self.text.encode("utf-8"))


def git_show(sha: str, path: str) -> str:
    out = subprocess.run(["git", "-C", str(REPO), "show", f"{sha}:{path}"], capture_output=True, check=True)
    return out.stdout.decode("utf-8")


LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+")


def segment_yaml_lines(lines: list[tuple[int, str]], file: str) -> list[Clause]:
    out: list[Clause] = []
    cur: list[tuple[int, str]] = []
    cur_kind = ""
    for no, ln in lines:
        if not ln.strip():
            if cur:
                out.append(Clause(file, cur[0][0], cur[-1][0], cur_kind, "\n".join(x for _, x in cur)))
                cur = []
            continue
        kind = "yaml-comment" if ln.lstrip().startswith("#") else "yaml"
        if cur and kind != cur_kind:
            out.append(Clause(file, cur[0][0], cur[-1][0], cur_kind, "\n".join(x for _, x in cur)))
            cur = []
        cur_kind = kind
        cur.append((no, ln))
    if cur:
        out.append(Clause(file, cur[0][0], cur[-1][0], cur_kind, "\n".join(x for _, x in cur)))
    return out


def segment_markdown(text: str, file: str) -> list[Clause]:
    lines = text.splitlines()
    out: list[Clause] = []
    i = 0
    n = len(lines)
    if lines and lines[0].strip() == "---":
        j = 1
        while j < n and lines[j].strip() != "---":
            j += 1
        k = 1
        while k < j:
            if lines[k].strip() and not lines[k].startswith((" ", "\t")):
                m = k + 1
                while m < j and (lines[m].startswith((" ", "\t")) or not lines[m].strip()):
                    m += 1
                key = lines[k].split(":", 1)[0].strip()
                out.append(Clause(file, k + 1, m, f"frontmatter:{key}", "\n".join(lines[k:m]).rstrip()))
                k = m
            else:
                k += 1
        i = j + 1
    while i < n:
        ln = lines[i]
        if not ln.strip():
            i += 1
            continue
        s = ln.lstrip()
        if s.startswith(("```", "~~~")):
            fence = s[:3]
            lang = s[3:].strip().lower()
            j = i + 1
            while j < n and not lines[j].lstrip().startswith(fence):
                j += 1
            if lang in ("yaml", "yml") and j - i > 12:
                out.extend(segment_yaml_lines([(x + 1, lines[x]) for x in range(i + 1, j)], file))
            else:
                out.append(Clause(file, i + 1, min(j, n - 1) + 1, "code", "\n".join(lines[i:j + 1])))
            i = j + 1
            continue
        if s.startswith("#"):
            out.append(Clause(file, i + 1, i + 1, "heading", ln))
            i += 1
            continue
        if s.startswith("|"):
            if i + 1 < n and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
                out.append(Clause(file, i + 1, i + 2, "table-header", "\n".join(lines[i:i + 2])))
                i += 2
            else:
                out.append(Clause(file, i + 1, i + 1, "table-row", ln))
                i += 1
            continue
        m = LIST_RE.match(ln)
        if m:
            indent = len(m.group(1))
            j = i + 1
            while j < n and lines[j].strip() and not LIST_RE.match(lines[j]) and not lines[j].lstrip().startswith(("```", "|", "#")) \
                    and (len(lines[j]) - len(lines[j].lstrip())) > indent:
                j += 1
            out.append(Clause(file, i + 1, j, "list-item", "\n".join(lines[i:j])))
            i = j
            continue
        j = i + 1
        while j < n and lines[j].strip() and not lines[j].lstrip().startswith(("```", "#", "|")) and not LIST_RE.match(lines[j]):
            j += 1
        out.append(Clause(file, i + 1, j, "paragraph", "\n".join(lines[i:j])))
        i = j
    return out


def segment(text: str, file: str) -> list[Clause]:
    if file.endswith((".yaml", ".yml")):
        return segment_yaml_lines(list(enumerate(text.splitlines(), 1)), file)
    return segment_markdown(text, file)


def test_strings(min_len: int = 6) -> set[str]:
    found: set[str] = set()
    for f in sorted((REPO / "tests").glob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value.strip()
                # 單一識別字（engine、scripts、SKL-001…）太常見，比對不出「鎖住這句話」；只收片語
                if len(s.encode("utf-8")) >= min_len * 2 and "\n" not in s and not re.fullmatch(r"[\w./:@\\-]+", s):
                    found.add(s)
    return found


def in_range(no: int, at) -> bool:
    if isinstance(at, int):
        return no == at
    if isinstance(at, str):
        if at == "*":
            return True
        lo, _, hi = at.partition("-")
        return int(lo) <= no <= int(hi or lo)
    return False


def load_spec() -> dict:
    return yaml.safe_load(SPEC.read_text(encoding="utf-8"))


def classify(spec: dict, with_locks: bool = True, reader=git_show) -> tuple[list[Clause], list[str]]:
    sha = spec["base_sha"]
    locks = test_strings() if with_locks else set()
    clauses: list[Clause] = []
    problems: list[str] = []
    for file, fspec in spec["files"].items():
        text = reader(sha, file)
        nlines = len(text.splitlines())
        rules = fspec.get("rules") or []
        for r in rules:
            if str(r.get("class")) not in CLASSES:
                problems.append(f"{file}: 規則 {r.get('at')} 的 class 不合法：{r.get('class')}")
            if r.get("action") not in ACTIONS:
                problems.append(f"{file}: 規則 {r.get('at')} 的 action 不合法：{r.get('action')}")
            at = r.get("at")
            hi = at if isinstance(at, int) else (int(str(at).partition("-")[2] or str(at).partition("-")[0]) if at != "*" else 0)
            if hi > nlines:
                problems.append(f"{file}: 規則 {at} 超出檔案行數 {nlines}")
        used: set[int] = set()
        for c in segment(text, file):
            hit = None
            for k, r in enumerate(rules):
                if in_range(c.start, r.get("at")) and (not r.get("kinds") or c.kind in r["kinds"]):
                    hit = r
                    used.add(k)
            if hit is None:
                problems.append(f"{file}:{c.start}-{c.end} 沒有被任何規則覆蓋（{c.kind}）")
                continue
            if hit.get("at") == "*" and c.kind in STRUCTURAL:
                hit = {"class": "0", "action": "保留", "reason": "結構（標題、表頭、frontmatter 名稱與開關），不是條文"}
            c.meta = {
                "tier": fspec.get("tier", ""),
                "class": str(hit["class"]),
                "action": hit["action"],
                "reason": hit.get("reason", "").strip(),
                "guard": (hit.get("guard") or "").strip(),
                "done": "已做" if hit.get("done") else "",
                "locked": "；".join(sorted(s for s in locks if s in c.text))[:200],
            }
            clauses.append(c)
        for k, r in enumerate(rules):
            if k not in used:
                problems.append(f"{file}: 規則 {r.get('at')} 沒有對到任何一條的起始行（行號寫錯？）")
    return clauses, problems


def render(clauses: list[Clause], path: Path = TSV) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["id", "位置", "種類", "bytes", "常駐層", "分類", "處置", "本 PR", "理由", "對應護欄", "考卷鎖定片語", "原文開頭"])
        for k, c in enumerate(clauses, 1):
            loc = f"{c.file}:{c.start}" if c.start == c.end else f"{c.file}:{c.start}-{c.end}"
            head = re.sub(r"\s+", " ", c.text)[:80]
            m = c.meta
            w.writerow([f"T{k:04d}", loc, c.kind, c.nbytes, m["tier"], m["class"], m["action"], m["done"], m["reason"], m["guard"], m["locked"], head])


def stats(clauses: list[Clause]) -> str:
    by: dict[tuple[str, str], list[int]] = {}
    for c in clauses:
        key = (c.meta["tier"], c.meta["class"])
        by.setdefault(key, [0, 0])
        by[key][0] += 1
        by[key][1] += c.nbytes
    rows = [f"{t or '-'}\t{k}\t{n}\t{b}" for (t, k), (n, b) in sorted(by.items())]
    acts: dict[str, list[int]] = {}
    for c in clauses:
        acts.setdefault(c.meta["action"], [0, 0])
        acts[c.meta["action"]][0] += 1
        acts[c.meta["action"]][1] += c.nbytes
    rows.append("處置\t條數\tbytes")
    rows += [f"{a}\t{n}\t{b}" for a, (n, b) in sorted(acts.items())]
    return "層\t分類\t條數\tbytes\n" + "\n".join(rows)


def selftest() -> int:
    ok = True

    def check(name: str, cond: bool) -> None:
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and cond

    md = "---\nname: x\ndescription: y\n  z\n---\n# T\n\n- a\n  續\n- b\n\n| h | i |\n|---|---|\n| 1 | 2 |\n\npara\nline2\n\n```sh\nls\n```\n"
    cs = segment_markdown(md, "x.md")
    kinds = [c.kind for c in cs]
    check("frontmatter 兩個鍵", kinds[:2] == ["frontmatter:name", "frontmatter:description"])
    check("標題、清單（含續行）、表頭、表列、段落、code", kinds[2:] == ["heading", "list-item", "list-item", "table-header", "table-row", "paragraph", "code"])
    check("清單續行併入同一條", cs[3].start == 8 and cs[3].end == 9)
    ys = segment_yaml_lines(list(enumerate("# a\n# b\nk: 1\nv: 2\n\n# c\n".splitlines(), 1)), "y.yaml")
    check("yaml 註解與資料分條", [c.kind for c in ys] == ["yaml-comment", "yaml", "yaml-comment"])
    check("in_range", in_range(5, "3-7") and in_range(5, 5) and not in_range(8, "3-7") and in_range(1, "*"))
    md2 = "# T\n\n- a\n\npara\n"
    spec = {"base_sha": "x", "files": {"x.md": {"rules": [{"at": "*", "class": 3, "action": "保留"},
            {"at": "*", "kinds": ["paragraph"], "class": 1, "action": "刪"}, {"at": 2, "class": 1, "action": "刪"}]}}}
    cl, probs = classify(spec, with_locks=False, reader=lambda sha, f: md2)
    check("kinds 只套指定種類、標題自動歸 0 類", [c.meta["class"] for c in cl] == ["0", "3", "1"])
    check("沒對到任何條的規則算錯", len(probs) == 1 and "沒有對到" in probs[0])
    print("audit selftest：" + ("全部通過" if ok else "有失敗"))
    return 0 if ok else 1


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "--selftest":
        return selftest()
    spec = load_spec()
    clauses, problems = classify(spec, with_locks=(cmd == "render"))
    for p in problems[:200]:
        print("問題：" + p)
    print(f"共 {len(clauses)} 條、{sum(c.nbytes for c in clauses):,} bytes；未覆蓋或規則錯誤 {len(problems)} 項")
    print(stats(clauses))
    if cmd == "render" and not problems:
        render(clauses)
        print(f"已寫 {TSV.name}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
