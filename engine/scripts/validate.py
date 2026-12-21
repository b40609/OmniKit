# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""驗證 OmniKit 名冊：data/omnikit.yaml、data/modules/、data/tools/*.yaml、data/profiles/ 與 data/mcp/servers.yaml。

槽位寫在模組裡（data/modules/<層>/<id>.yaml）。層有三種：foundation 是 agent 自己怎麼運作，
capability 是 agent 碰得到什麼，domain 是一種業務要交付的成果。新增一種業務就是新增一個模組檔。

除了 JSON Schema，還檢查跨檔規則：檔名等於 id、id 不重複、模組放對資料夾、requires 指向能力模組、
槽位存在、每個槽位最多一個預設、槽位答案指到的工具卡存在而且對得上、replaces 指向存在的工具；
規則有安全底線，profile 有 default、每個 profile 都有 AGENTS.md，情境指向存在的槽位。

讀出的名冊裡，槽位情境是套上 profile 之後的：這台用 profiles.py 選過的 profile 優先，
沒有就用 data/omnikit.yaml 的 profile；那個 profile 沒寫的槽位沿用模組檔裡的範本。

repo 外的 profile（~/.omnikit/profiles，訪談產生的）只檢查這台在用的那一個：其他的跟名冊無關，
pre-commit 與 CI 也不該因為這台的個人檔案失敗。看板用的 profile（omnikit.yaml）一定要在 repo 裡。

私有模組放在 repo 外的 ~/.omnikit/modules/<層>/<id>.yaml，格式跟公開的模組檔一樣，只在這台生效，
不會被 commit。只有給這台看的腳本（建議、找候選）才讀它（check 的 private=True）；看板與評估紀錄會寫進 repo，
所以預設不讀。有問題的私有模組不載入、列出原因，不算名冊的錯。

用法：uv run engine/scripts/validate.py [--data <資料目錄>] [--strict-skills]
      --strict-skills：Skill Linter 的軟警告也算失敗（預設只提醒；硬規則 SKL-001 到 SKL-009 一律阻斷）
"""
import argparse
import ast
import itertools
import json
import math
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from datetime import date as dt_date
from pathlib import Path

import dispositions  # 同目錄的 dispositions.py：工具決定帳的處置對照
import extension_probes
import omnikit_version  # 同目錄的 omnikit_version.py：單一版本號來源
import profiles  # 同目錄的 profiles.py：這台選的 profile
import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "engine" / "schema"


class Loader(yaml.SafeLoader):
    """日期維持字串，交給 schema 的 pattern 檢查。"""


Loader.yaml_implicit_resolvers = {
    key: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def show(path):
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def load_yaml(path):
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=Loader)


def validator(name):
    return Draft202012Validator(json.loads((SCHEMA / name).read_text(encoding="utf-8")))


def explain(error):
    """oneOf 失敗時只會說「都不符合」；改報 source 類型對得上的那一種格式錯在哪。"""
    if not error.context:
        return [error]
    branches = {}
    for sub in error.context:
        branches.setdefault(sub.relative_schema_path[0], []).append(sub)
    matched = [
        subs for subs in branches.values()
        if not any(s.validator == "const" and list(s.relative_path) == ["source"] for s in subs)
    ]
    return matched[0] if len(matched) == 1 else [best_match(error.context)]


def schema_errors(check, doc, path):
    return [
        f"{show(path)}: {'/'.join(map(str, e.absolute_path)) or '(整份)'}: {e.message}"
        for error in check.iter_errors(doc)
        for e in explain(error)
    ]


# 模組的三層，也是看板與攤平槽位的順序：先看要交付什麼（領域），再看用到什麼（能力），最後是 agent 自己的運作（基礎）
KINDS = ("domain", "capability", "foundation")

# Golden Path 四環名冊對應（Adopt / Trial / Assess / Hold）
RING_OF_STATUS = {
    "default": "adopt",
    "trial": "trial",
    "on_demand": "trial",
    "assess": "assess",
    "pending": "assess",
    "rejected": "hold",
    "retired": "hold",
}


def load_modules(data):
    """讀 data/modules/<層>/<id>.yaml，回傳（問題清單, 模組清單）。模組照層、再照 id 排；每個模組多一個 path。"""
    root = data / "modules"
    if not root.is_dir():
        return [f"{show(root)}: 找不到模組資料夾"], []
    errors, modules = [], []
    check_module = validator("module.schema.json")
    for extra in sorted(p for p in root.iterdir() if p.name not in KINDS):
        errors.append(f"{show(extra)}: 模組只能放在 {'、'.join(KINDS)} 這三個資料夾裡")
    for kind in KINDS:
        for path in sorted((root / kind).glob("*.yaml")):
            doc = load_yaml(path)
            found = schema_errors(check_module, doc, path)
            errors += found
            if found:
                continue
            if doc["id"] != path.stem:
                errors.append(f"{show(path)}: id「{doc['id']}」跟檔名不同")
            if doc["kind"] != kind:
                errors.append(f"{show(path)}: kind 是「{doc['kind']}」，卻放在 {kind} 資料夾")
            if kind != "domain" and ("requires" in doc or "signals" in doc):
                errors.append(f"{show(path)}: requires 與 signals 只有領域模組（domain）能用")
            if kind != "foundation" and "maintainer_only" in doc:
                errors.append(f"{show(path)}: maintainer_only 只有基礎模組（foundation）能用")
            modules.append({**doc, "path": path})
    ids = [m["id"] for m in modules]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        errors.append(f"{show(root)}: 模組 id 重複：{dup}")
    kinds = {m["id"]: m["kind"] for m in modules}
    for m in modules:
        for need in m.get("requires", []):
            if kinds.get(need) != "capability":
                errors.append(f"{show(m['path'])}: requires 的「{need}」不是能力模組（capability）")
    return errors, modules


# 私有模組只能是領域或能力；基礎模組是每個人都有的，只放在公開名冊
PRIVATE_KINDS = ("capability", "domain")


def module_problems(doc, known_modules, known_slots, known_scenarios, kind=None, stem=None):
    """一個私有模組檔的問題（空的就是可以載入）。known_* 是已經在名冊裡的：{模組 id: 層}、槽位 id、{情境 id: 槽位}。
    kind 與 stem 是它所在的資料夾與檔名，草稿還沒有檔案時不給。"""
    found = [f"{'/'.join(map(str, e.absolute_path)) or '(整份)'}: {e.message}"
             for error in validator("module.schema.json").iter_errors(doc) for e in explain(error)]
    if found:
        return found
    out = []
    if stem is not None and doc["id"] != stem:
        out.append(f"id「{doc['id']}」跟檔名不同")
    if doc["kind"] not in PRIVATE_KINDS:
        out.append(f"私有模組只能是 {'、'.join(PRIVATE_KINDS)}，不能是 {doc['kind']}")
    elif kind is not None and doc["kind"] != kind:
        out.append(f"kind 是「{doc['kind']}」，卻放在 {kind} 資料夾")
    if doc["kind"] != "domain" and ("requires" in doc or "signals" in doc):
        out.append("requires 與 signals 只有領域模組（domain）能用")
    if "maintainer_only" in doc:
        out.append("maintainer_only 只有公開名冊的基礎模組能用")
    if doc["id"] in known_modules:
        out.append(f"模組 id「{doc['id']}」名冊裡已經有了，換一個 id")
    for need in doc.get("requires", []):
        if known_modules.get(need) != "capability":
            out.append(f"requires 的「{need}」不是能力模組（capability）")
    slot_ids = [s["id"] for s in doc["slots"]]
    for sid in sorted(set(slot_ids)):
        if slot_ids.count(sid) > 1:
            out.append(f"槽位 id 重複：{sid}")
        if sid in known_slots:
            out.append(f"槽位 id「{sid}」名冊裡已經有了，換一個 id")
    owner = {}
    for s in doc["slots"]:
        for sc in s["scenarios"]:
            if sc["id"] in known_scenarios:
                out.append(f"情境 id「{sc['id']}」已經是槽位「{known_scenarios[sc['id']]}」的")
            elif owner.get(sc["id"], s["id"]) != s["id"]:
                out.append(f"情境 id「{sc['id']}」同時用在槽位「{owner[sc['id']]}」與「{s['id']}」")
            owner.setdefault(sc["id"], s["id"])
        for agent, answer in (s.get("answers") or {}).items():
            if answer["verdict"] == "tool":
                out.append(f"槽位「{s['id']}」（{agent}）: 私有模組的答案不能指向工具卡（卡片在公開名冊裡，不會列私有的槽位）；"
                           f"先寫 unknown 或 native")
    return out


def load_private(state, modules, slots, scenarios):
    """讀 state/modules/<層>/<id>.yaml，回傳（載入的模組, 沒載入的 [{file, problems}]）。
    一個一個檢查：有問題的不載入，其他的照常；跟公開名冊撞 id 的一律是私有的讓。先讀能力、再讀領域，領域才 requires 得到私有的能力。"""
    root = state / "modules"
    if not root.is_dir():
        return [], []
    known_modules = {m["id"]: m["kind"] for m in modules}
    known_slots = {s["id"] for s in slots}
    known_scenarios = dict(scenarios)
    loaded, skipped = [], []
    for extra in sorted(p for p in root.iterdir() if p.name not in PRIVATE_KINDS):
        skipped.append({"file": str(extra), "problems": [f"私有模組只能放在 {'、'.join(PRIVATE_KINDS)} 這兩個資料夾裡"]})
    for kind in PRIVATE_KINDS:
        for path in sorted((root / kind).glob("*.yaml")):
            try:
                doc = load_yaml(path)
                problems = module_problems(doc, known_modules, known_slots, known_scenarios, kind, path.stem)
            except (OSError, UnicodeError, yaml.YAMLError) as e:
                problems = [f"讀不懂這個檔：{str(e).splitlines()[0]}"]
            if problems:
                skipped.append({"file": str(path), "problems": problems})
                continue
            known_modules[doc["id"]] = doc["kind"]
            for s in doc["slots"]:
                known_slots.add(s["id"])
                known_scenarios.update({sc["id"]: s["id"] for sc in s["scenarios"]})
            loaded.append({**doc, "path": path, "private": True})
    # 跟公開的一樣照 KINDS 的順序排：領域在前
    loaded.sort(key=lambda m: (KINDS.index(m["kind"]), m["id"]))
    return loaded, skipped


def private_modules(data, state):
    """只要知道這台有哪些私有模組時用（掃描）：對照公開的模組檔，不看工具卡與 profile。回傳同 load_private。"""
    modules = load_modules(data)[1]
    slots = flatten(modules)
    scenarios = {sc["id"]: s["id"] for s in slots for sc in s.get("scenarios") or [] if isinstance(sc, dict) and "id" in sc}
    return load_private(state, modules, slots, scenarios)


def flatten(modules):
    """把模組攤平成槽位清單；每個槽位記下它屬於哪個模組、哪一層。"""
    return [{**s, "module": m["id"], "kind": m["kind"], **({"private": True} if m.get("private") else {})}
            for m in modules for s in m["slots"] if isinstance(s, dict)]


def template_slots(data):
    """模組檔裡原本的槽位（還沒套 profile 的情境），給產生 profile 的腳本用。"""
    return flatten(load_modules(data)[1])


def profile_domains(folder, modules=None):
    """profile 啟用的領域（domains.yaml）：回傳（問題清單, 模組 id 清單）；沒有這個檔回 None，表示全部模組都看。
    給了 modules 就一併檢查 id 存在，而且是領域或能力模組。"""
    path = folder / "domains.yaml" if folder else None
    if path is None or not path.exists():
        return [], None
    doc = load_yaml(path)
    errors = schema_errors(validator("domains.schema.json"), doc, path)
    if errors:
        return errors, None
    kinds = {m["id"]: m["kind"] for m in modules} if modules is not None else None
    for mid in doc["domains"] if kinds is not None else []:
        if mid not in kinds:
            errors.append(f"{show(path)}: 找不到模組「{mid}」")
        elif kinds[mid] == "foundation":
            errors.append(f"{show(path)}: 「{mid}」是基礎模組，每個人都有，不用列")
    return errors, doc["domains"]


def enabled_modules(modules, selected):
    """這個 profile 看哪些模組：基礎模組、選的領域與能力、領域帶入的能力。selected 是 None 就是全部。"""
    if selected is None:
        return [m["id"] for m in modules]
    pulled = {need for m in modules if m["id"] in selected for need in m.get("requires", [])}
    return [m["id"] for m in modules if m["kind"] == "foundation" or m["id"] in selected or m["id"] in pulled]


def check_patches(data: Path) -> list[str]:
    """檢查 data/rules/patches.yaml（若有）：確認每個補丁旁註指向的規則檔存在且欄位齊全。"""
    path = data / "rules" / "patches.yaml"
    if not path.is_file():
        return []
    try:
        doc = load_yaml(path)
    except yaml.YAMLError as e:
        return [f"{show(path)}: YAML 語法錯誤：{e}"]
    if not isinstance(doc, dict) or not isinstance(doc.get("patches"), list):
        return [f"{show(path)}: 必須包含 patches 陣列"]
    repo_base = data.parent if (data.parent / "engine").is_dir() else ROOT
    errors, seen = [], set()
    for i, item in enumerate(doc["patches"]):
        if not isinstance(item, dict):
            errors.append(f"{show(path)}: patches/{i}: 必須是物件")
            continue
        pid = item.get("id")
        if not isinstance(pid, str) or not pid:
            errors.append(f"{show(path)}: patches/{i}: 缺少 id")
        elif pid in seen:
            errors.append(f"{show(path)}: 補丁 id 重複：{pid}")
        else:
            seen.add(pid)
        for req in ("file", "section", "born_at", "why", "retire_check"):
            if not isinstance(item.get(req), str) or not item[req].strip():
                errors.append(f"{show(path)}: patches/{pid or i}: 缺少必填字串欄位 {req}")
        rel_f = item.get("file")
        if isinstance(rel_f, str) and rel_f.strip():
            target_f = (data / rel_f.removeprefix("data/")) if rel_f.startswith("data/") else (repo_base / rel_f)
            # 個人 profile 不進公開 repo（2026-11-27）：指向個人層、而這份 checkout 沒有那個 profile 時（CI、同事的 clone）
            # 跳過；這台有那個 profile 就照樣檢查
            parts = rel_f.split("/")
            personal = len(parts) >= 4 and parts[:2] == ["data", "profiles"] and parts[2] != "default"
            absent_personal = personal and not (data / "profiles" / parts[2]).is_dir()
            if not absent_personal and not target_f.is_file():
                errors.append(f"{show(path)}: patches/{pid or i}: 指向不存在的檔案「{rel_f}」")
        hk = item.get("has_hook")
        if hk is not None and (not isinstance(hk, str) or not (repo_base / hk).is_file()):
            errors.append(f"{show(path)}: patches/{pid or i}: has_hook 指向不存在的檔案「{hk}」")
    return errors


ENFORCER_KINDS = ("hook", "script", "test", "none")
_MD_RULE_HEADING_RE = re.compile(r"^\s*#{1,6}\s")


def _rule_clauses(md_path: Path) -> list[tuple[int, str]]:
    """常駐規則檔的條款單位：每個非空、非標題行（條列與段落）各算一條，回傳（行號, 文字）。"""
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(md_path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if line.strip() and not _MD_RULE_HEADING_RE.match(line):
            out.append((lineno, line))
    return out


def _symbol_defined(py_text: str, symbol: str) -> bool:
    """以 AST 靜態確認 Python 原始碼有定義該頂層函式、類別（含類別方法）或頂層常數（不被字串／註解誤導、不執行模組）。"""
    try:
        tree = ast.parse(py_text)
    except SyntaxError:
        return False
    cls_name, _, meth_name = symbol.partition(".")
    for node in tree.body:
        if not meth_name:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol:
                return True
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == symbol for t in node.targets
            ):
                return True
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == symbol:
                return True
            if isinstance(node, ast.ClassDef) and any(
                isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == symbol
                for sub in node.body
            ):
                return True
        elif (
            isinstance(node, ast.ClassDef)
            and node.name == cls_name
            and any(isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == meth_name for sub in node.body)
        ):
            return True
    return False


_HOOK_CMD_SCRIPT_RE = re.compile(r'"([^"]+?\.py)"|\'([^\']+?\.py)\'|([^\s"\']+?\.py)(?=\s|$)')


def _eval_hook_expr(node: ast.AST | None, env: dict[str, str]) -> str | None:
    """靜態求值 hook 註冊表內的路徑／檔名運算式（字串常數、變數參照、Path `/` 串接、hook_command 包裝）。"""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right = _eval_hook_expr(node.right, env)
        if not right:
            return None
        left = _eval_hook_expr(node.left, env)
        if not left:
            return right
        left_part = left.rstrip("/\\")
        right_part = right.lstrip("/\\")
        return f"{left_part}/{right_part}"
    if isinstance(node, ast.Call):
        fn_name = node.func.id if isinstance(node.func, ast.Name) else (
            node.func.attr if isinstance(node.func, ast.Attribute) else ""
        )
        if fn_name in ("agy_hook_command", "hook_command", "cmd_uv_command", "uv_command") and node.args:
            return _eval_hook_expr(node.args[-1] if fn_name.endswith("uv_command") else node.args[0], env)
    return None


def _collect_assign_env(stmts: list[ast.stmt], base_env: dict[str, str]) -> dict[str, str]:
    """順序收集區塊內 `NAME = <靜態字串／路徑>` 綁定。"""
    env = dict(base_env)
    for stmt in stmts:
        if isinstance(stmt, ast.Assign):
            val = _eval_hook_expr(stmt.value, env)
            if val:
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        env[tgt.id] = val
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            val = _eval_hook_expr(stmt.value, env)
            if val:
                env[stmt.target.id] = val
    return env


def _resolve_hook_ref(ref: str, reg_file: Path, repo_root: Path) -> set[Path]:
    """將註冊表解出的腳本參考或 command 字串正規化為 repo 內的實際檔案絕對路徑集合。"""
    s = ref.strip()
    if not s:
        return set()
    root_resolved = repo_root.resolve()
    out: set[Path] = set()
    if s.endswith(".py") and not any(ch in s for ch in (' ', '\t', '"', "'")):
        cand = (repo_root / s).resolve() if ("/" in s or "\\" in s) else (reg_file.parent / s).resolve()
        if cand.is_relative_to(root_resolved):
            out.add(cand)
        return out
    for m in _HOOK_CMD_SCRIPT_RE.finditer(s):
        tok = next((g for g in m.groups() if g), "")
        if not tok:
            continue
        p = Path(tok)
        if p.is_absolute():
            cand = p.resolve()
        elif "/" in tok or "\\" in tok:
            cand = (repo_root / tok).resolve()
        elif (reg_file.parent / tok).is_file():
            cand = (reg_file.parent / tok).resolve()
        else:
            cand = (repo_root / "engine" / "scripts" / tok).resolve()
        if cand.is_relative_to(root_resolved):
            out.add(cand)
    return out


def _dict_command_refs(tree_node: ast.AST, env: dict[str, str]) -> list[str]:
    """掃描 AST 內 `{"type": "command", "command": <expr>}` 結構並求值 command。"""
    refs: list[str] = []
    for sub in ast.walk(tree_node):
        if not isinstance(sub, ast.Dict):
            continue
        kv: dict[str, ast.AST] = {}
        for k, v in zip(sub.keys, sub.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str) and v is not None:
                kv[k.value] = v
        if "type" in kv and "command" in kv and _eval_hook_expr(kv["type"], env) == "command":
            cmd_val = _eval_hook_expr(kv["command"], env)
            if cmd_val:
                refs.append(cmd_val)
    return refs


def _registered_hook_targets(reg_file: Path, repo_root: Path) -> set[Path]:
    """從單一 hook 註冊來源（.json 或 .py）提取實際掛載的 hook 檔案路徑（註解與未掛載常數不算）。"""
    try:
        raw = reg_file.read_text(encoding="utf-8-sig")
    except OSError:
        return set()
    targets: set[Path] = set()
    if reg_file.suffix.lower() == ".json":
        try:
            jdoc = json.loads(raw)
        except ValueError:
            return set()
        stack: list = [jdoc]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if cur.get("type") == "command" and isinstance(cur.get("command"), str):
                    targets |= _resolve_hook_ref(cur["command"], reg_file, repo_root)
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        return targets

    if reg_file.suffix.lower() != ".py":
        return set()
    try:
        tree = ast.parse(raw, filename=str(reg_file))
    except SyntaxError:
        return set()

    imported_env: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module and not stmt.module.startswith("."):
            sib = reg_file.parent / f"{stmt.module.split('.')[0]}.py"
            if sib.is_file():
                try:
                    sib_tree = ast.parse(sib.read_text(encoding="utf-8-sig"), filename=str(sib))
                    sib_consts = _collect_assign_env(sib_tree.body, {})
                except (OSError, SyntaxError):
                    sib_consts = {}
                for alias in stmt.names:
                    if alias.name in sib_consts:
                        imported_env[alias.asname or alias.name] = sib_consts[alias.name]

    top_env = _collect_assign_env(tree.body, imported_env)
    refs: list[str] = []
    for stmt in tree.body:
        val_node: ast.AST | None = None
        names: list[str] = []
        if isinstance(stmt, ast.Assign):
            val_node = stmt.value
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            val_node = stmt.value
            names = [stmt.target.id]
        if "HOOKS" in names and isinstance(val_node, (ast.Tuple, ast.List)):
            for elt in val_node.elts:
                if isinstance(elt, (ast.Tuple, ast.List)) and len(elt.elts) >= 2:
                    ev = _eval_hook_expr(elt.elts[0], top_env)
                    sc = _eval_hook_expr(elt.elts[1], top_env)
                    if ev and sc:
                        refs.append(sc)
        if "EVENTS" in names and isinstance(val_node, ast.Dict):
            for k, v in zip(val_node.keys, val_node.values):
                ev = _eval_hook_expr(v, top_env)
                sc = _eval_hook_expr(k, top_env)
                if ev and sc:
                    refs.append(sc)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_env = _collect_assign_env(stmt.body, top_env)
            refs.extend(_dict_command_refs(stmt, fn_env))

    for ref in refs:
        targets |= _resolve_hook_ref(ref, reg_file, repo_root)
    return targets


def check_enforcement(data: Path) -> tuple[list[str], dict]:
    """共用常駐規則對執行者表（data/rules/enforcement.yaml，pstack P1／C2）確定性檢查：
    1. scope 涵蓋 profiles.SHARED_RULES；2. 每條規則恰被一列命中、每列 match 恰命中一條；
    3. hook／script／test 檔案（與 ::符號）真實存在，hook 必須出現在 hook_registries 的註冊來源；
    4. coverage none 只配單一 kind none 並寫 reason，full／partial 至少一個 hook 或 script；
    5. patch_id 存在於 patches.yaml，且該補丁 has_hook 列在 enforced_by。"""
    path = data / "rules" / "enforcement.yaml"
    is_canonical_repo = data.resolve() == (ROOT / "data").resolve()
    if not path.is_file():
        if is_canonical_repo:
            return [f"{show(path)}: 找不到共用常駐規則對執行者表（pstack C2）"], {}
        return [], {}
    try:
        doc = load_yaml(path)
    except (OSError, yaml.YAMLError) as e:
        return [f"{show(path)}: YAML 語法錯誤：{e}"], {}
    if not isinstance(doc, dict):
        return [f"{show(path)}: 頂層必須是 YAML 對應表"], {}
    errors = schema_errors(validator("enforcement.schema.json"), doc, path)
    if errors:
        return errors, {}

    repo_root = data.parent
    scope = [str(x) for x in doc["scope"]]
    for shared in profiles.SHARED_RULES:
        rel = f"data/rules/{shared}"
        if rel not in scope:
            errors.append(f"{show(path)}: scope 缺少共用常駐規則檔「{rel}」（profiles.SHARED_RULES）")

    registered_hook_targets: set[Path] = set()
    for reg in doc["hook_registries"]:
        reg_file = repo_root / str(reg)
        if not reg_file.is_file():
            errors.append(f"{show(path)}: hook_registries 指向不存在的檔案「{reg}」")
            continue
        registered_hook_targets |= _registered_hook_targets(reg_file, repo_root)

    patches_by_id: dict[str, dict] = {}
    patches_path = data / "rules" / "patches.yaml"
    if patches_path.is_file():
        try:
            pdoc = load_yaml(patches_path)
        except (OSError, yaml.YAMLError):
            pdoc = {}
        for item in (pdoc or {}).get("patches") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                patches_by_id[item["id"]] = item

    clauses_by_file: dict[str, list[tuple[int, str]]] = {}
    for rel in scope:
        md = repo_root / rel
        if not md.is_file():
            errors.append(f"{show(path)}: scope 指向不存在的規則檔「{rel}」")
            continue
        clauses_by_file[rel] = _rule_clauses(md)

    hits: dict[tuple[str, int], list[str]] = {}
    seen_ids: set[str] = set()
    seen_patch_ids: set[str] = set()
    kind_counts = Counter()
    coverage_counts = Counter()
    for row in doc["clauses"]:
        cid, rel, match, coverage = row["id"], row["file"], row["match"], row["coverage"]
        if cid in seen_ids:
            errors.append(f"{show(path)}: 條款 id 重複：{cid}")
        seen_ids.add(cid)
        coverage_counts[coverage] += 1
        if rel not in scope:
            errors.append(f"{show(path)}: {cid}: file「{rel}」不在 scope 內")
        else:
            matched = [ln for ln, text in clauses_by_file.get(rel, []) if match in text]
            if not matched:
                errors.append(f"{show(path)}: {cid}: match「{match}」在 {rel} 找不到對應條款（規則改寫後請同步本表）")
            elif len(matched) > 1:
                errors.append(f"{show(path)}: {cid}: match「{match}」在 {rel} 命中多條（第 {matched} 行），請改成唯一片語")
            else:
                hits.setdefault((rel, matched[0]), []).append(cid)

        enforcers = row["enforced_by"]
        kinds = [e["kind"] for e in enforcers]
        kind_counts.update(kinds)
        if coverage == "none":
            if kinds != ["none"]:
                errors.append(f"{show(path)}: {cid}: coverage none 只能配單一 kind: none")
            if not str(row.get("reason") or "").strip():
                errors.append(f"{show(path)}: {cid}: coverage none 必須寫 reason（為什麼只能靠文字）")
        else:
            if "none" in kinds:
                errors.append(f"{show(path)}: {cid}: coverage {coverage} 不可再列 kind: none")
            if not any(k in ("hook", "script") for k in kinds):
                errors.append(f"{show(path)}: {cid}: coverage {coverage} 至少要有一個 hook 或 script 執行者（test 只能佐證）")

        declared_hooks: set[str] = set()
        for ent in enforcers:
            kind, raw = ent["kind"], str(ent.get("path") or "").strip()
            if kind == "none":
                if raw:
                    errors.append(f"{show(path)}: {cid}: kind none 不可帶 path")
                continue
            if not raw:
                errors.append(f"{show(path)}: {cid}: kind {kind} 必須帶 path")
                continue
            rel_file, _, symbol = raw.partition("::")
            if kind == "hook":
                declared_hooks.add(rel_file)
            target = (repo_root / rel_file).resolve()
            if not target.is_relative_to(repo_root.resolve()):
                errors.append(f"{show(path)}: {cid}: {kind} 路徑「{rel_file}」穿出專案根目錄")
                continue
            if not target.is_file():
                errors.append(f"{show(path)}: {cid}: {kind} 指向不存在的檔案「{rel_file}」")
                continue
            if kind == "test" and not (rel_file.startswith("tests/") and Path(rel_file).name.startswith("test_")):
                errors.append(f"{show(path)}: {cid}: test 執行者必須是 tests/test_*.py（現為「{rel_file}」）")
            if symbol and (
                target.suffix != ".py" or not _symbol_defined(target.read_text(encoding="utf-8-sig"), symbol)
            ):
                errors.append(f"{show(path)}: {cid}: {rel_file} 找不到符號「{symbol}」")
            if kind == "hook" and target not in registered_hook_targets:
                errors.append(f"{show(path)}: {cid}: hook「{rel_file}」未出現在任何 hook_registries 註冊來源（沒註冊就不是 hook）")

        pid = row.get("patch_id")
        if pid is not None:
            seen_patch_ids.add(pid)
            patch = patches_by_id.get(pid)
            if patch is None:
                errors.append(f"{show(path)}: {cid}: patch_id「{pid}」不在 data/rules/patches.yaml")
            else:
                pfile = str(patch.get("file") or "").strip()
                if pfile != rel:
                    errors.append(
                        f"{show(path)}: {cid}: 補丁「{pid}」屬於「{pfile}」，不可綁到「{rel}」的條款"
                    )
                hk = patch.get("has_hook")
                if isinstance(hk, str) and hk.strip() and hk.strip() not in declared_hooks:
                    errors.append(f"{show(path)}: {cid}: 補丁「{pid}」has_hook 為 {hk}，但 enforced_by 未以 kind: hook 列出")

    for pid, patch in patches_by_id.items():
        pfile = str(patch.get("file") or "").strip()
        if pfile in scope and pid not in seen_patch_ids:
            errors.append(f"{show(path)}: data/rules/patches.yaml 的共用常駐規則補丁「{pid}」（{pfile}）未在任何條款列登記 patch_id")

    total_clauses = 0
    for rel, clauses in clauses_by_file.items():
        for lineno, text in clauses:
            total_clauses += 1
            owners = hits.get((rel, lineno), [])
            if not owners:
                errors.append(f"{show(path)}: {rel}:{lineno} 條款沒有對執行者列（新增規則要同步登記 enforced_by）：{text.strip()[:40]}")
            elif len(owners) > 1:
                errors.append(f"{show(path)}: {rel}:{lineno} 條款被多列重複登記：{'、'.join(owners)}")

    stats = {
        "clause_count": total_clauses,
        "row_count": len(doc["clauses"]),
        "coverage": dict(coverage_counts),
        "kinds": dict(kind_counts),
    }
    return errors, stats


def auto_skill_desc_bytes(skills_root: Path | None) -> tuple[int, int]:
    """統計未設 disable-model-invocation: true 的 SKILL.md 之 description 總 UTF-8 bytes 與個數。"""
    if skills_root is None or not skills_root.is_dir():
        return 0, 0
    total, count = 0, 0
    for sd in sorted(skills_root.iterdir()):
        sm = sd / "SKILL.md"
        if not sd.is_dir() or not sm.is_file():
            continue
        parts = sm.read_bytes().decode("utf-8-sig").split("---", 2)
        try:
            fm = yaml.safe_load(parts[1]) if len(parts) >= 3 else {}
        except yaml.YAMLError:
            continue
        if not isinstance(fm, dict) or fm.get("disable-model-invocation") is True:
            continue
        desc = str(fm.get("description") or "").strip()
        if desc:
            total += len(desc.encode("utf-8"))
            count += 1
    return total, count


def check_review_markers(data: Path) -> list[str]:
    """檢查規則檔中所有 review_on 標記格式與日期合法性，防止拼錯或跨行造成靜默失效。"""
    rule_paths = sorted((data / "rules").glob("*.md")) if (data / "rules").is_dir() else []
    if (data / "profiles").is_dir():
        rule_paths += sorted((data / "profiles").glob("*/*.md"))
    errors = []
    for p in rule_paths:
        if not p.is_file():
            continue
        raw = profiles.text(p)
        raw_occurrences = raw.count("review_on")
        if raw_occurrences == 0:
            continue
        parsed = profiles.scan_review_markers([p])
        if len(parsed) != raw_occurrences:
            errors.append(
                f"{show(p)}: 出現 {raw_occurrences} 次 review_on，但僅解析成功 {len(parsed)} 筆"
                "（格式須為單行 <!-- review_on: YYYY-MM-DD [reason: ...] -->）"
            )
        for m in parsed:
            try:
                dt_date.fromisoformat(m["date"])
            except ValueError:
                errors.append(f"{show(p)}:{m['line']}: review_on 日期不合法「{m['date']}」")
    return errors


def check_public_roster(data: Path) -> list[str]:
    """公開名冊只收實測定案的工具卡（2026-12-08 定案 Q4）：status 是 pending 的待評草稿要放私有庫 omnikit-lab 的
    data/tools/，自測完定案（default、trial、on_demand、assess、rejected、retired）才搬進來。治理檢查，執行期 check() 不擋。"""
    if not (data / "tools").is_dir():
        return []
    errors = []
    for p in sorted((data / "tools").glob("*.yaml")):
        try:
            doc = load_yaml(p)
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict) and doc.get("status") == "pending":
            errors.append(f"{show(p)}: 公開名冊不收 pending 的待評草稿（Q4），請搬到 omnikit-lab 的 data/tools/，"
                          "定案後再搬回（評估腳本設 OMNIKIT_LAB 就會讀 lab 的卡）")
    return errors


def check_baseline_eval_docs(data: Path) -> list[str]:
    """檢查工具卡的 baseline_eval.eval_doc 指向的評估文件真實存在（治理檢查，與執行期 check() 解耦以免臨時目錄缺 data/evals/ 誤殺）。"""
    if not (data / "tools").is_dir():
        return []
    repo_base = data.parent if (data.parent / "engine").is_dir() else ROOT
    errors = []
    for p in sorted((data / "tools").glob("*.yaml")):
        try:
            doc = load_yaml(p)
        except yaml.YAMLError:
            continue
        be = doc.get("baseline_eval") if isinstance(doc, dict) else None
        edoc = be.get("eval_doc") if isinstance(be, dict) else None
        if isinstance(edoc, str) and edoc.strip():
            target_doc = (data / edoc.removeprefix("data/")) if edoc.startswith("data/") else (repo_base / edoc)
            if not target_doc.is_file():
                errors.append(f"{show(p)}: baseline_eval.eval_doc 指向不存在的檔案「{edoc}」")
    return errors


SKILL_DESC_MAX_CHARS = 1024
SKILL_COMPAT_MAX_CHARS = 500
SKILL_BODY_MAX_LINES = 500
SKILL_NAME_MAX_CHARS = 64
SKILL_COLLISION_THRESHOLD = 0.45
SKILL_SPLIT_BYTES = 12_000       # 內文超過這麼大卻沒有 references/ 分流：軟警告
SKILL_CODE_BLOCK_MAX_LINES = 80  # 單一 fenced code block 超過這麼多行：軟警告
SKILL_EXEC_MIN_LINES = 60        # 超過這麼多行又含指令或 scripts/ 的算「執行型 Skill」
# 純手動技能（disable-model-invocation: true）的 description 不進模型常駐，只給真人在 / 選單看：超過這個字數就軟警告
MANUAL_SKILL_DESC_MAX_CHARS = 60
# engine/skills 底下判斷「殘留空殼」時不算內容的快取資料夾與系統雜檔
_SKILL_RESIDUE_CACHE_DIRS = frozenset({"__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache"})
_SKILL_RESIDUE_JUNK_FILES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
# frontmatter 欄位白名單：agentskills.io 規格六欄，加上 Claude Code 的 disable-model-invocation 與 argument-hint
# （argument-hint 是 Claude Code 官方欄位，既有的 ok、omnikit-watch 在用）
SKILL_ALLOWED_FIELDS = frozenset({
    "name", "description", "disable-model-invocation", "allowed-tools", "license", "compatibility", "metadata",
    "argument-hint",
})
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SKILL_SCAN_SUFFIXES = (".md", ".py", ".ps1", ".psm1", ".sh", ".bash",
                      ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
_SKILL_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "to", "for", "in", "on", "with", "use",
    "uses", "using", "used", "when", "this", "that", "is", "are", "be", "by",
    "from", "as", "it", "its", "into", "via", "at", "not", "skill", "skills",
    "omnikit", "agent", "使用", "時候", "以及", "一個", "進行", "相關", "透過",
})
_NEG_TRIGGER_RE = re.compile(
    r"(?:do\s+not\s+use|not\s+for|skip\s+when|use\s+only\s+when|only\s+when|不觸發|不適用|不要用|非.+?不|僅.+?用|只在.+?時使用)",
    re.IGNORECASE,
)
# SKL-001：Unicode Tag（U+E0020..U+E007E）與 BiDi 覆寫／隔離字元（U+202A..U+202E、U+2066..U+2069）
_SMUGGLE_RE = re.compile(
    "[" + chr(0xE0020) + "-" + chr(0xE007E) + chr(0x202A) + "-" + chr(0x202E) + chr(0x2066) + "-" + chr(0x2069) + "]")
# SKL-005：高置信度密鑰字樣（訊息只印種類與位置，不回印內容）
_SECRET_RES = (
    ("sk- 開頭的 API key", re.compile(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9]{20,})")),
    ("GitHub token（ghp_/github_pat_…）", re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("Google API key（AIza…）", re.compile(r"AIza[A-Za-z0-9_-]{30,}")),
    ("Google OAuth token（ya29.…）", re.compile(r"ya29\.[A-Za-z0-9._-]{20,}")),
    ("私鑰區塊（BEGIN … PRIVATE KEY）", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")),
)
# SKL-006：無上限模糊重試句，與同一段可接受的次數上限／退路字樣
_RETRY_RE = re.compile(
    r"try\s+again\s+if\s+it\s+fails|retry\s+until\s+(?:it\s+)?works|失敗就重試|重試直到成功", re.IGNORECASE)
_RETRY_BOUND_RE = re.compile(
    r"\d+\s*(?:次|回|輪|times?|attempts?|retries|tries)|最多|至多|上限|不超過|at\s+most|up\s+to|no\s+more\s+than|"
    r"\bmax(?:imum)?\b|退路|改用|改走|改派|否則|升級|停下|回報|fall\s?back|otherwise|escalat|give\s+up",
    re.IGNORECASE)
# SKL-007：fenced code 裡的前景睡眠輪詢迴圈（while／until … sleep、do { … Start-Sleep }、for (;;) … sleep）
_CODE_COMMENT_RE = re.compile(r"^\s*(?:#|//)")
_SLEEP_CALL = r"(?:\bStart-Sleep\b|\btime\.sleep\b|\bsleep\b\s*[\d$(.])"
_SLEEP_LOOP_RE = re.compile(
    rf"\b(?:while|until)\b[\s\S]*?{_SLEEP_CALL}|\bdo\s*\{{[\s\S]*?{_SLEEP_CALL}|\bfor\s*\(\s*;\s*;\s*\)[\s\S]*?{_SLEEP_CALL}",
    re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_SKILL_REF_RE = re.compile(r"(?<![\w/.~\\>-])(scripts|references|contracts)/([A-Za-z0-9_.-]+\.[A-Za-z0-9]+)")
# `uv run scripts/<檔>.py <子指令>`（skill 自己的腳本）與 `uv run …/engine/scripts/<檔>.py <子指令>`（repo 的腳本）
_UV_RUN_RE = re.compile(
    r"uv\s+run\s+(?:(?:--(?:with|with-editable|with-requirements|python|directory|project|env-file|from)|-[pC])\s+\S+\s+|--\S+\s+)*"
    r"(?P<prefix>\S*?engine/)?scripts/(?P<file>[A-Za-z0-9_.-]+\.py)"
    r"[ \t]+(?P<sub>[a-z][a-z0-9_-]*)(?![\w./\\=:<>*-])")
_CMD_VAR_NAMES = frozenset({"command", "cmd", "subcommand", "subcmd"})
_VERIFY_STEP_RE = re.compile(r"驗證|驗收|確認|檢查|核對|回讀|verify|validate|confirm|double-check", re.IGNORECASE)
_EXTERNAL_TOOL_RE = re.compile(
    r"mcp__|(?:呼叫|使用|接上|連線)\s*MCP\b|\bMCP\s+(?:tool|server|工具)|(?:^|[`\s])(?:gh|git|t3|agy|claude|codex|npx|npm|docker|curl)\s+[a-z-]",
    re.MULTILINE | re.IGNORECASE)
_RECOVERY_WORDS = r"錯誤恢復|錯誤處理|排障|疑難|失敗時|出錯時|退路|ECONNREFUSED|找不到|連不上|troubleshoot|error\s+recovery|recovery|fallback"
_RECOVERY_RE = re.compile(
    rf"^\s*(?:#{{1,6}}\s.*(?:{_RECOVERY_WORDS})|\|.*(?:{_RECOVERY_WORDS}).*\|)", re.IGNORECASE | re.MULTILINE)
_WEAK_WORD_RE = re.compile(r"可以考慮|也許|盡量|\bmaybe\b|\bconsider\b|\bif\s+possible\b", re.IGNORECASE)
_STRONG_WORD_RE = re.compile(
    r"必須|一律|不得|禁止|嚴禁|絕不|不要|不可|只能|務必|\bmust\b|\bnever\b|\balways\b|\brequired\b|\bdo\s+not\b|\bshall\b",
    re.IGNORECASE)


def _skill_tokens(text: str) -> list[str]:
    """抽取中英文混合詞元（英文單字＋中文雙字 bigram），純標準庫供 TF-IDF 碰撞偵測。"""
    low = (text or "").lower()
    toks = [w for w in re.findall(r"[a-z][a-z0-9_-]{2,}", low) if w not in _SKILL_STOPWORDS]
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg not in _SKILL_STOPWORDS:
                toks.append(bg)
    return toks


def skill_body_limit(data: Path) -> int | None:
    """data/rules/budget.yaml 的選填鍵 limits.skill_body_max_bytes（單份 SKILL.md 的 UTF-8 bytes 棘輪上限）。
    沒有這個檔、沒寫這個鍵或值不合法都回 None（值不合法由 check_budget 報錯）。"""
    path = data / "rules" / "budget.yaml"
    if not path.is_file():
        return None
    try:
        doc = load_yaml(path)
    except yaml.YAMLError:
        return None
    limits = doc.get("limits") if isinstance(doc, dict) else None
    val = limits.get("skill_body_max_bytes") if isinstance(limits, dict) else None
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None


def _split_fences(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, list[str]]]]:
    """Markdown → (fenced code 以外的行 [(行號, 文字)], fenced code 區塊 [(起始行號, 內文行)])。沒關的 fence 算到檔尾。"""
    prose, blocks = [], []
    fence, cur, start = None, [], 0
    for no, line in enumerate(text.splitlines(), 1):
        m = _FENCE_RE.match(line)
        if fence is None:
            if m and not (m.group(1)[0] == "`" and "`" in line[m.end():]):
                fence, cur, start = m.group(1), [], no
            else:
                prose.append((no, line))
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and line.strip() == m.group(1):
            blocks.append((start, cur))
            fence = None
        else:
            cur.append(line)
    if fence is not None:
        blocks.append((start, cur))
    return prose, blocks


def _paragraphs(prose: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """把 fenced code 以外的行併成段落 [(起始行號, 整段文字)]：空行或行號不連續（中間夾了 code block）就斷段。"""
    out, cur, start, prev = [], [], 0, None
    for no, line in prose:
        if not line.strip() or (prev is not None and no != prev + 1):
            if cur:
                out.append((start, "\n".join(cur)))
            cur = []
        if line.strip():
            if not cur:
                start = no
            cur.append(line)
        prev = no
    if cur:
        out.append((start, "\n".join(cur)))
    return out


def _is_cmd_expr(node: ast.AST) -> bool:
    """比較式左邊是不是「子指令」：command／cmd 變數、args.cmd，或 sys.argv[1]。"""
    if isinstance(node, ast.Name):
        return node.id in _CMD_VAR_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in _CMD_VAR_NAMES
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 1:
        v = node.value
        return (isinstance(v, ast.Name) and v.id == "argv") or (isinstance(v, ast.Attribute) and v.attr == "argv")
    return False


def _str_consts(node: ast.AST) -> list[str] | None:
    """Tuple／List／Set 字面值裡全是字串常數時回那些字串，否則 None。"""
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return None
    vals = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return vals if len(vals) == len(node.elts) else None


def script_subcommands(path: Path) -> tuple[set[str], bool, list[str]] | None:
    """用 ast 讀一支 Python 腳本定義的子指令：回傳 (子指令集合, 有沒有子指令機制, 轉發的模組名)；讀不懂回 None。
    認得：argparse 的 add_parser("x")（含 aliases 與 for name in ("a", "b") 迴圈）、
    command == "x"／args.cmd in ("a", "b")／sys.argv[1] == "x" 這類比較；
    轉發指 import 了某個模組又呼叫它的 main()（skill 的 run.py 把參數原樣交給 engine/scripts 的腳本）。"""
    try:
        tree = ast.parse(path.read_bytes().decode("utf-8-sig"))
    except (OSError, SyntaxError, UnicodeError, ValueError):
        return None
    nodes = list(ast.walk(tree))  # 只走一次語法樹：下面兩輪都掃這份清單
    loop_vals: dict[str, set[str]] = {}
    for node in nodes:
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            vals = _str_consts(node.iter)
            if vals:
                loop_vals.setdefault(node.target.id, set()).update(vals)
    cmds: set[str] = set()
    has = False
    dynamic = False
    imported: set[str] = set()
    main_calls: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "add_subparsers":
                has = True
            elif attr == "add_parser" and node.args:
                has = True
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    cmds.add(first.value)
                elif isinstance(first, ast.Name) and first.id in loop_vals:
                    cmds |= loop_vals[first.id]
                else:
                    dynamic = True  # 無法靜態完整列舉子指令，退回不核對以免誤殺
                for kw in node.keywords:
                    if kw.arg == "aliases":
                        vals = _str_consts(kw.value)
                        if vals is not None:
                            cmds.update(vals)
                        else:
                            dynamic = True
            elif attr == "main" and isinstance(node.func.value, ast.Name):
                main_calls.add(node.func.value.id)
        elif isinstance(node, ast.Compare) and _is_cmd_expr(node.left):
            for op, comp in zip(node.ops, node.comparators):
                if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    cmds.add(comp.value)
                    has = True
                elif isinstance(op, ast.In) and _str_consts(comp):
                    cmds.update(_str_consts(comp))
                    has = True
    if dynamic:
        cmds.clear()
    return cmds, has, sorted(imported & main_calls)


def resolve_subcommands(script: Path, engine_scripts: Path | None) -> set[str] | None:
    """一支腳本認得的子指令；它自己沒有子指令機制時，改看它轉發到的同資料夾或 engine/scripts 的 <模組>.py。
    兩邊都沒有子指令機制（腳本只收位置參數）、動態註冊無法靜態列舉、或讀不懂回 None，表示沒辦法核對。"""
    info = script_subcommands(script)
    if info is None:
        return None
    cmds, has, forwards = info
    if has:
        return cmds or None
    out: set[str] = set()
    found = False
    for mod in forwards:
        for folder in (script.parent, engine_scripts):
            target = folder / f"{mod}.py" if folder else None
            sub = script_subcommands(target) if target and target.is_file() else None
            if sub and sub[1]:
                if not sub[0]:
                    return None
                out |= sub[0]
                found = True
                break
    return out if found else None


def _lint_skill_refs(sd: Path, md: Path, text: str, prose: list[tuple[int, str]], skills_root: Path,
                     engine_scripts: Path | None, cache: dict) -> tuple[list[str], list[str]]:
    """SKL-004：本地相對連結、scripts/ references/ contracts/ 引用要真的存在、非空、不穿出 skills 根目錄；
    `uv run scripts/<檔>.py <子指令>` 的子指令要真的定義在腳本（或它轉發的 engine/scripts 腳本）裡；
    額外檢查 agentskills 引用深度 > 1（軟警告）。"""
    errors: list[str] = []
    warnings: list[str] = []
    root = skills_root.resolve()
    sd_res = sd.resolve()
    is_root_md = md.resolve() == (sd_res / "SKILL.md")
    where = show(md)

    def subs_of(script: Path):
        key = str(script)
        if key not in cache:
            cache[key] = resolve_subcommands(script, engine_scripts)
        return cache[key]

    for no, line in prose:
        for target in _MD_LINK_RE.findall(line):
            if re.match(r"(?:[a-z][a-z0-9+.-]*:|#|/|~|\\)", target, re.IGNORECASE) or re.search(r"[<>{}$*]", target):
                continue  # 網址、頁內錨點、絕對路徑與含佔位符的不查
            rel = target.split("#")[0].split("?")[0]
            if not rel:
                continue
            resolved = (md.parent / rel).resolve()
            if not resolved.is_relative_to(root):
                errors.append(f"{where}:{no}: [SKL-004] 相對連結穿出 skills 目錄（{target}）")
            elif not resolved.exists():
                errors.append(f"{where}:{no}: [SKL-004] 相對連結指向不存在的檔案（{target}）")
            elif resolved.is_file() and resolved.stat().st_size == 0:
                errors.append(f"{where}:{no}: [SKL-004] 相對連結指向空檔（{target}）")
            elif resolved.is_relative_to(sd_res):
                rel_parts = resolved.relative_to(sd_res).parts
                if (is_root_md and len(rel_parts) > 2) or (not is_root_md and resolved.suffix.lower() == ".md" and resolved != sd_res / "SKILL.md"):
                    warnings.append(f"{sd.name}: {md.name}:{no} 相對引用（{target}）深度超過 1 層（建議從 SKILL.md 直接一層引用）")
    seen = set()
    for no, line in enumerate(text.splitlines(), 1):
        for kind, fname in _SKILL_REF_RE.findall(line):
            ref = f"{kind}/{fname}"
            if ref in seen:
                continue
            seen.add(ref)
            target = sd / kind / fname
            resolved_ref = target.resolve()
            if not resolved_ref.is_relative_to(root):
                errors.append(f"{where}:{no}: [SKL-004] 引用的 {ref} 穿出 skills 目錄")
            elif not resolved_ref.is_file():
                errors.append(f"{where}:{no}: [SKL-004] 引用的 {ref} 不存在（斷頭引用）")
            elif resolved_ref.stat().st_size == 0:
                errors.append(f"{where}:{no}: [SKL-004] 引用的 {ref} 是空檔")
        for m in _UV_RUN_RE.finditer(line):
            if m.group("prefix"):
                script = engine_scripts / m.group("file") if engine_scripts else None
                label = f"engine/scripts/{m.group('file')}"
            else:
                script, label = sd / "scripts" / m.group("file"), f"scripts/{m.group('file')}"
            if script is None or not script.is_file():
                continue  # skill 自己的腳本不存在已由上面的引用檢查報過；repo 腳本在臨時目錄裡可能沒有
            known = subs_of(script)
            if known is not None and m.group("sub") not in known:
                errors.append(f"{where}:{no}: [SKL-004] {label} 沒有定義子指令「{m.group('sub')}」"
                              f"（ast 讀到的子指令：{'、'.join(sorted(known)) or '無'}）")
    return errors, warnings


def _is_reparse_point(path: Path) -> bool:
    """符號連結或 Windows junction（reparse point）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _skill_dir_has_content(top: Path) -> bool:
    """子樹裡有沒有真正的內容：一般檔案（快取資料夾裡的、系統雜檔不算）或任何連結都算有。讀不到就當有，不判成殘留。"""
    stack = [top]
    while stack:
        cur = stack.pop()
        try:
            children = list(cur.iterdir())
        except OSError:
            return True
        for ch in children:
            if _is_reparse_point(ch):
                return True
            if ch.is_dir():
                if ch.name not in _SKILL_RESIDUE_CACHE_DIRS:
                    stack.append(ch)
            elif ch.name.lower() not in _SKILL_RESIDUE_JUNK_FILES:
                return True
    return False


def _has_reparse_ancestor(path: Path) -> bool:
    """檢查 path 本身或其任何上層祖先是否為 symlink／Windows junction，防止穿過上層連結誤判或誤刪外部目錄。"""
    return any(_is_reparse_point(p) for p in (path, *path.parents))


def skill_dir_residue(skills_root: Path | None) -> tuple[list[str], list[str]]:
    """engine/skills 底下沒有 SKILL.md 的子資料夾，分兩種回傳 (殘留空殼, 缺 SKILL.md 的半成品)：
    - 殘留空殼：整棵子樹沒有任何檔案（快取資料夾不算）。git 不追蹤空資料夾，退役 skill 的檔案被刪掉後，
      資料夾若當下被別的程式佔用（例如 agent 透過 skills 連結監看），Windows 上 rmdir 失敗、git 不報錯就留下空殼。
      不影響功能（sync 只連有 SKILL.md 的），但會讓人以為還有這些 skill，交給 doctor --prune-empty-skill-dirs 清。
    - 半成品：有其他檔案卻沒有 SKILL.md。sync 與三家 agent 都會靜默略過，等於這個 skill 沒裝，算硬錯誤 SKL-009。
    隱藏資料夾（. 開頭）與快取資料夾本身不算 skill，不列。"""
    if skills_root is None or _has_reparse_ancestor(skills_root) or not skills_root.is_dir():
        return [], []
    residue: list[str] = []
    broken: list[str] = []
    for sd in sorted(skills_root.iterdir(), key=lambda p: p.name):
        if sd.name.startswith(".") or sd.name in _SKILL_RESIDUE_CACHE_DIRS or not sd.is_dir():
            continue
        if (sd / "SKILL.md").is_file():
            continue
        (broken if _is_reparse_point(sd) or _skill_dir_has_content(sd) else residue).append(sd.name)
    return residue, broken


def check_skills(
    skills_root: Path | None,
    *,
    body_max_bytes: int | None = None,
    require_codex_manual_policy: bool = False,
) -> tuple[list[str], list[str]]:
    """Skill Code Smell Linter：純標準庫（加既有的 pyyaml）、零 LLM、毫秒級，檢核 engine/skills/*/ 的 SKILL.md 與附屬檔。

    回傳 (hard_errors, soft_warnings)。硬規則（進 check_governance 阻斷 CI）：
    - SKL-001：frontmatter YAML 合法且為對應表、欄位在白名單內、無 UTF-8 BOM；
      SKILL_SCAN_SUFFIXES 涵蓋的技能文字和腳本不得有 Unicode Tag 或 BiDi 覆寫字元。
    - SKL-002：name 等於資料夾名、<= 64 字元、符合 ^[a-z0-9]+(-[a-z0-9]+)*$。
    - SKL-003：description 非空且 <= 1,024 字元；SKILL.md <= 500 行。
    - SKL-004：.md 引用的本地相對連結與 scripts/、references/、contracts/ 檔案真實存在、非空、不穿出 skills 根目錄；
      `uv run scripts/<檔>.py <子指令>` 的子指令用 ast 核對確實有定義。
    - SKL-005：不得出現高置信度密鑰字樣。
    - SKL-006：fenced code 以外的內文不得有無上限模糊重試句（同段寫明次數上限或退路才放行）。
    - SKL-007：fenced code 不得有前景睡眠輪詢迴圈。
    - SKL-008：給了 body_max_bytes（budget.yaml 選填鍵 skill_body_max_bytes）時，每份 SKILL.md 的 UTF-8 bytes 不得超過。
    - SKL-009：skills 根目錄底下有檔案卻沒有 SKILL.md 的資料夾（sync 與三家 agent 都會靜默略過）。
    軟警告（不阻斷 CI；validate.py --strict-skills 才轉成失敗）：缺負面觸發詞、兩個自動觸發技能的描述 TF-IDF 餘弦相似度 >= 0.45、
    純手動技能 description 超過 MANUAL_SKILL_DESC_MAX_CHARS 字（只給真人在 / 選單看，要一句白話）、
    engine/skills 底下沒有任何檔案的殘留空資料夾、
    執行型 Skill 缺驗證步驟、呼叫外部 CLI／MCP 缺結構化錯誤恢復、內文過大未分流或 code block 過長、弱模糊詞多於強約束詞。
    """
    if skills_root is None or not skills_root.is_dir():
        return [], []
    errors: list[str] = []
    warnings: list[str] = []
    docs: list[tuple[str, list[str]]] = []
    engine_scripts = skills_root.parent / "scripts"
    engine_scripts = engine_scripts if engine_scripts.is_dir() else None
    sub_cache: dict = {}

    residue, broken = skill_dir_residue(skills_root)
    for nm in broken:
        errors.append(f"{show(skills_root / nm)}: [SKL-009] 資料夾裡有檔案卻沒有 SKILL.md（sync 與三家 agent 都會靜默略過，"
                      "等於沒裝）：補回 SKILL.md，或把整個資料夾移出 engine/skills")
    for nm in residue:
        warnings.append(f"{nm}: engine/skills 底下的殘留空資料夾（沒有任何檔案，多半是退役 skill 刪檔後 git 留下的空殼）："
                        "確認後跑 uv run engine/scripts/doctor.py --prune-empty-skill-dirs 清掉")

    for sd in sorted(skills_root.iterdir()):
        sm = sd / "SKILL.md"
        if not sd.is_dir() or not sm.is_file():
            continue
        where = show(sm)

        # 整個技能目錄：隱字走私（SKL-001）、密鑰字樣（SKL-005）；.md 另查引用（SKL-004）、重試句（SKL-006）、睡眠輪詢（SKL-007）
        for f in sorted(p for p in sd.rglob("*") if p.is_file() and p.suffix.lower() in SKILL_SCAN_SUFFIXES):
            try:
                text = f.read_bytes().decode("utf-8-sig")
            except UnicodeDecodeError:
                errors.append(f"{show(f)}: [SKL-001] 不是合法的 UTF-8")
                continue
            for no, line in enumerate(text.splitlines(), 1):
                bad = _SMUGGLE_RE.search(line)
                if bad:
                    errors.append(f"{show(f)}:{no}: [SKL-001] 含隱形走私字元 U+{ord(bad.group()):04X}（Unicode Tag 或 BiDi 覆寫）")
                    break
            for label, rx in _SECRET_RES:
                hit = rx.search(text)
                if hit:
                    no = text.count("\n", 0, hit.start()) + 1
                    errors.append(f"{show(f)}:{no}: [SKL-005] 疑似寫死密鑰：{label}（改用環境變數參照）")
            if f.suffix.lower() != ".md":
                continue
            prose, blocks = _split_fences(text)
            ref_errs, ref_warns = _lint_skill_refs(sd, f, text, prose, skills_root, engine_scripts, sub_cache)
            errors += ref_errs
            warnings += ref_warns
            for no, para in _paragraphs(prose):
                hit = _RETRY_RE.search(para)
                if hit and not _RETRY_BOUND_RE.search(para):
                    errors.append(f"{show(f)}:{no}: [SKL-006] 無上限重試句「{hit.group()}」：同一段要寫明次數上限或退路")
            for start, lines in blocks:
                code_body = "\n".join(ln for ln in lines if not _CODE_COMMENT_RE.match(ln))
                if _SLEEP_LOOP_RE.search(code_body):
                    errors.append(f"{show(f)}:{start}: [SKL-007] code block 有前景睡眠輪詢迴圈：改背景執行加完成通知，或用工具內建的等待")
                if f == sm and len(lines) > SKILL_CODE_BLOCK_MAX_LINES:
                    warnings.append(f"{sd.name}: 第 {start} 行的 code block 有 {len(lines)} 行，超過 {SKILL_CODE_BLOCK_MAX_LINES} 行"
                                    "（建議外移 references/ 或 scripts/）")

        raw_bytes = sm.read_bytes()
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            errors.append(f"{where}: [SKL-001] 含 UTF-8 BOM")
        try:
            raw = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue  # 上面已報 SKL-001
        if body_max_bytes is not None and len(raw_bytes) > body_max_bytes:
            errors.append(f"{where}: [SKL-008] {len(raw_bytes):,} bytes 超過棘輪上限 {body_max_bytes:,} bytes"
                          "（請把長參考分流到 references/，或於同一 commit 顯式調高 data/rules/budget.yaml 的 skill_body_max_bytes）")
        line_count = len(raw.splitlines())
        if line_count > SKILL_BODY_MAX_LINES:
            errors.append(f"{where}: [SKL-003] 總行數 {line_count} 超過上限 {SKILL_BODY_MAX_LINES} 行（請將長參考分流至 references/）")
        parts = raw.split("---", 2)
        if len(parts) < 3 or parts[0].strip():
            errors.append(f"{where}: [SKL-001] 缺少 YAML frontmatter（--- ... ---）")
            continue
        try:
            fm = yaml.safe_load(parts[1])
        except yaml.YAMLError as exc:
            errors.append(f"{where}: [SKL-001] frontmatter YAML 語法錯誤：{str(exc).splitlines()[0]}")
            continue
        if not isinstance(fm, dict):
            errors.append(f"{where}: [SKL-001] frontmatter 必須為對應表")
            continue
        extra = sorted(str(k) for k in fm if k not in SKILL_ALLOWED_FIELDS)
        if extra:
            errors.append(f"{where}: [SKL-001] frontmatter 有白名單外的欄位：{'、'.join(extra)}"
                          f"（允許：{'、'.join(sorted(SKILL_ALLOWED_FIELDS))}）")
        name = str(fm.get("name") or "").strip()
        if name != sd.name:
            errors.append(f"{where}: [SKL-002] frontmatter name「{name}」與資料夾名「{sd.name}」不符")
        if len(name) > SKILL_NAME_MAX_CHARS:
            errors.append(f"{where}: [SKL-002] name 長度 {len(name)} 超過上限 {SKILL_NAME_MAX_CHARS}")
        if name and not SKILL_NAME_RE.match(name):
            errors.append(f"{where}: [SKL-002] name「{name}」只能用小寫英數與單一連字號（^[a-z0-9]+(-[a-z0-9]+)*$）")
        desc = str(fm.get("description") or "").strip()
        if not desc:
            errors.append(f"{where}: [SKL-003] description 不可為空")
            continue
        if len(desc) > SKILL_DESC_MAX_CHARS:
            errors.append(f"{where}: [SKL-003] description 長度 {len(desc)} 字元超過上限 {SKILL_DESC_MAX_CHARS}")
        # agentskills 規格補強（4 點）：compatibility、metadata、allowed-tools（軟）、引用深度（已在 _lint_skill_refs 處理）
        if "compatibility" in fm:
            compat = fm.get("compatibility")
            if not isinstance(compat, str) or not (1 <= len(compat.strip()) <= SKILL_COMPAT_MAX_CHARS):
                errors.append(
                    f"{where}: [SKL-001] compatibility 必須為 1 到 {SKILL_COMPAT_MAX_CHARS} 字元的非空字串"
                )
        if "metadata" in fm:
            meta_v = fm.get("metadata")
            if (not isinstance(meta_v, dict)
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in meta_v.items())):
                errors.append(f"{where}: [SKL-001] metadata 必須為字串對字串對應表（string-to-string map）")
        if "allowed-tools" in fm and not isinstance(fm.get("allowed-tools"), str):
            warnings.append(f"{sd.name}: allowed-tools 建議為空白分隔字串（目前為 {type(fm.get('allowed-tools')).__name__}）")

        openai_cfg = sd / "agents" / "openai.yaml"
        is_manual_only = fm.get("disable-model-invocation") is True
        if openai_cfg.is_file():
            try:
                odoc = yaml.safe_load(openai_cfg.read_bytes().decode("utf-8-sig"))
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                errors.append(f"{show(openai_cfg)}: [SKL-001] openai.yaml 語法錯誤：{str(exc).splitlines()[0]}")
                odoc = None
            if odoc is not None:
                if not isinstance(odoc, dict):
                    errors.append(f"{show(openai_cfg)}: [SKL-001] openai.yaml 頂層必須為對應表")
                elif is_manual_only:
                    pol_obj = odoc.get("policy")
                    if not isinstance(pol_obj, dict) or pol_obj.get("allow_implicit_invocation") is not False:
                        errors.append(
                            f"{show(openai_cfg)}: [SKL-003] 純手動技能（disable-model-invocation: true）的 "
                            "agents/openai.yaml 必須設定 policy.allow_implicit_invocation: false，防止 Codex 常駐載入"
                        )
        elif is_manual_only and require_codex_manual_policy:
            errors.append(
                f"{where}: [SKL-003] 設了 disable-model-invocation: true 的純手動技能必須同時提供 "
                "agents/openai.yaml（policy.allow_implicit_invocation: false），防止 Codex 開場隱式載入描述"
            )

        # ---- 軟警告 ----
        if fm.get("disable-model-invocation") is not True and not _NEG_TRIGGER_RE.search(desc):
            warnings.append(f"{sd.name}: description 未含負面觸發界線（建議補「不觸發／不適用」降低誤路由）")
        if is_manual_only and len(desc) > MANUAL_SKILL_DESC_MAX_CHARS:
            warnings.append(f"{sd.name}: 純手動技能的 description 有 {len(desc)} 字，超過 {MANUAL_SKILL_DESC_MAX_CHARS} 字"
                            "（只給真人在 / 下拉選單看：改成一句白話，細節與術語留在內文）")
        body = parts[2]
        _, body_blocks = _split_fences(body)
        has_cmd = bool(body_blocks) or "scripts/" in body
        if line_count > SKILL_EXEC_MIN_LINES and has_cmd and not _VERIFY_STEP_RE.search(body):
            warnings.append(f"{sd.name}: 執行型 Skill（{line_count} 行、含指令）沒有寫驗證／確認步驟")
        if _EXTERNAL_TOOL_RE.search(body) and not _RECOVERY_RE.search(body):
            warnings.append(f"{sd.name}: 呼叫外部 CLI／MCP 卻沒有結構化的錯誤恢復或退路（建議加一節「錯誤恢復」表）")
        refs = sd / "references"
        if len(raw_bytes) > SKILL_SPLIT_BYTES and not (refs.is_dir() and any(p.is_file() for p in refs.rglob("*"))):
            warnings.append(f"{sd.name}: SKILL.md {len(raw_bytes):,} bytes 超過 {SKILL_SPLIT_BYTES:,} bytes 卻沒有分流到 references/")
        weak, strong = len(_WEAK_WORD_RE.findall(body)), len(_STRONG_WORD_RE.findall(body))
        if weak > strong:
            warnings.append(f"{sd.name}: 弱模糊詞 {weak} 個多於強約束詞 {strong} 個（該做的寫成明確指令）")
        # 描述碰撞只影響模型自動選 skill：純手動技能由人點名呼叫（例如 /ok 與 /omnikit 是同一個入口），不列入比對
        toks = _skill_tokens(f"{sd.name} {desc}") if not is_manual_only else []
        if toks:
            docs.append((sd.name, toks))

    if len(docs) >= 2:
        n_docs = len(docs)
        df: Counter[str] = Counter()
        for _, toks in docs:
            for t in set(toks):
                df[t] += 1
        vecs: dict[str, dict[str, float]] = {}
        norms: dict[str, float] = {}
        for name, toks in docs:
            tf = Counter(toks)
            vec = {t: (c / len(toks)) * (math.log((n_docs + 1) / (df[t] + 1)) + 1.0) for t, c in tf.items()}
            norm = math.sqrt(sum(v * v for v in vec.values()))
            vecs[name] = vec
            norms[name] = norm
        for (a, _), (b, _) in itertools.combinations(docs, 2):
            if norms[a] == 0.0 or norms[b] == 0.0:
                continue
            dot = sum(v * vecs[b].get(k, 0.0) for k, v in vecs[a].items())
            sim = dot / (norms[a] * norms[b])
            if sim >= SKILL_COLLISION_THRESHOLD:
                warnings.append(f"技能描述疑似碰撞：{a} <-> {b}（TF-IDF 餘弦相似度 {sim:.2f} >= {SKILL_COLLISION_THRESHOLD}）")

    return errors, warnings


def _skills_root_for(data: Path) -> Path | None:
    """從 data 目錄推得對應的 engine/skills（副本目錄亦適用）。"""
    cand = data.parent / "engine" / "skills"
    if cand.is_dir():
        return cand
    return ROOT / "engine" / "skills" if data.resolve() == (ROOT / "data").resolve() else None


ROUTING_ALLOWED_LICENSES = frozenset({"MIT", "Apache-2.0", "CC-BY-4.0", "CC0-1.0"})
ROUTING_VALID_TIERS = frozenset({"T1", "T2", "T3", "T4"})
ROUTING_FORBIDDEN_SCORE_KEYS = frozenset({"score", "scores", "metrics", "benchmark", "benchmarks", "elo", "rating"})
ROUTING_TOP_ALLOWED_KEYS = frozenset({
    "schema_version", "checked", "stale_days", "tier_order", "allowed_licenses", "aliases", "models",
})
_NUMERIC_STR_RE = re.compile(
    r"^\s*[+-]?(?:\d+(?:[.,]\d+)?%?|\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?)\s*$"
)
_BENCHMARK_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", ".ruff_cache"})


def _contains_numeric_score(val) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, str):
        return bool(_NUMERIC_STR_RE.match(val))
    if isinstance(val, dict):
        return any(_contains_numeric_score(v) for v in val.values())
    if isinstance(val, list):
        return any(_contains_numeric_score(v) for v in val)
    return False


def check_routing_priors(data: Path) -> list[str]:
    """G-01 授權白名單與私有基準檔機械守門：
    1. data/routing/model-priors.yaml 頂層僅允許白名單元資料鍵，禁止偷塞額外榜單或數值；
    2. 每一筆 models 必填 source/license/checked；
    3. 所有 kind: citation（不論授權）與非白名單授權一律禁止 tiers 與任何數值／小數分數；
    4. 白名單非 citation 條目僅允許離散序位 T1..T4 或 null，禁止連續數值分數；
    5. 嚴禁公開倉庫內出現本機私有快取 benchmarks.json。"""
    errors: list[str] = []
    priors_path = data / "routing" / "model-priors.yaml"
    if priors_path.is_file():
        try:
            doc = load_yaml(priors_path)
        except (OSError, yaml.YAMLError) as e:
            errors.append(f"{show(priors_path)}: YAML 無法解析：{e}")
            doc = None
        if isinstance(doc, dict):
            extra_top = sorted(set(doc.keys()) - ROUTING_TOP_ALLOWED_KEYS)
            if extra_top:
                errors.append(
                    f"{show(priors_path)}: 頂層含未授權鍵 {', '.join(extra_top)}（僅允許 {sorted(ROUTING_TOP_ALLOWED_KEYS)}）"
                )
            for top_k, top_v in doc.items():
                if top_k == "models":
                    continue
                if top_k in ("schema_version", "stale_days"):
                    if not isinstance(top_v, int) or isinstance(top_v, bool) or top_v <= 0:
                        errors.append(f"{show(priors_path)}: 頂層鍵 {top_k} 必須為正整數（禁止夾帶物件／清單／分數）")
                    continue
                if _contains_numeric_score(top_v):
                    errors.append(f"{show(priors_path)}: 頂層鍵 {top_k} 禁止夾帶任何數值分數")
            models = doc.get("models")
            if not isinstance(models, dict) or not models:
                errors.append(f"{show(priors_path)}: models 必須為非空對照表")
            else:
                for mid, entry in models.items():
                    if not isinstance(entry, dict):
                        errors.append(f"{show(priors_path)}: models.{mid} 必須是對照表")
                        continue
                    for req in ("source", "license", "checked"):
                        v = entry.get(req)
                        if not isinstance(v, str) or not v.strip():
                            errors.append(f"{show(priors_path)}: models.{mid} 缺少必填欄位 {req}")
                    chk = entry.get("checked")
                    if isinstance(chk, str) and chk.strip():
                        try:
                            dt_date.fromisoformat(chk.strip())
                        except ValueError:
                            errors.append(f"{show(priors_path)}: models.{mid}.checked 日期不合法「{chk}」")
                    lic = str(entry.get("license") or "").strip()
                    kind = str(entry.get("kind") or "prior").strip()
                    bad_keys = sorted(ROUTING_FORBIDDEN_SCORE_KEYS & set(entry.keys()))
                    if bad_keys:
                        errors.append(
                            f"{show(priors_path)}: models.{mid} 含禁止的原始數值分數鍵 {', '.join(bad_keys)}"
                        )
                    if kind == "citation" or lic not in ROUTING_ALLOWED_LICENSES:
                        if lic not in ROUTING_ALLOWED_LICENSES and kind != "citation":
                            errors.append(
                                f"{show(priors_path)}: models.{mid} 授權「{lic}」不在開放白名單 "
                                f"{sorted(ROUTING_ALLOWED_LICENSES)} 內，必須標記 kind: citation 且不得含分數"
                            )
                        if "tiers" in entry and entry["tiers"] is not None:
                            errors.append(
                                f"{show(priors_path)}: models.{mid}（citation 或非白名單授權）不得攜帶 tiers 欄位"
                            )
                        if _contains_numeric_score(entry):
                            errors.append(
                                f"{show(priors_path)}: models.{mid}（citation 或非白名單授權）不得攜帶任何數值分數"
                            )
                    else:
                        tiers = entry.get("tiers")
                        if not isinstance(tiers, dict) or not tiers:
                            errors.append(f"{show(priors_path)}: models.{mid} 缺少離散序位 tiers 對照表")
                        else:
                            for axis, tval in tiers.items():
                                if tval is not None and (not isinstance(tval, str) or tval not in ROUTING_VALID_TIERS):
                                    errors.append(
                                        f"{show(priors_path)}: models.{mid}.tiers.{axis} 僅允許 T1–T4 或 null，禁止連續數值：{tval!r}"
                                    )
                        if _contains_numeric_score({k: v for k, v in entry.items() if k != "schema_version"}):
                            errors.append(
                                f"{show(priors_path)}: models.{mid} 禁止於公開先驗表夾帶連續數值分數"
                            )
        elif doc is not None:
            errors.append(f"{show(priors_path)}: 頂層必須是 YAML 對照表")

    # 掃描公開倉庫嚴禁存在 benchmarks.json 私有快取檔
    scan_root = data.parent if (data.parent / "engine").is_dir() else data
    for cur, dirs, files in os.walk(scan_root):
        dirs[:] = [d for d in dirs if d not in _BENCHMARK_SKIP_DIRS]
        for fname in files:
            if fname.lower() == "benchmarks.json":
                found_p = Path(cur) / fname
                errors.append(
                    f"{show(found_p)}: 禁止將本機私有基準快取 benchmarks.json 提交進公開倉庫（應置於 ~/.omnikit/dispatch/）"
                )
    return errors


MAX_EXPERIMENTAL_FEATURES = 2
REQUIRED_PROMOTION_GATES = (
    "clean_home_install",
    "non_omnikit_project",
    "cross_family_no_mock_verify",
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# CommonMark 圍欄：最多 0..3 格空白縮排，開啟為 3 個以上同字元（` 或 ~），反引號圍欄的 info string 不可再含反引號；
# 關閉圍欄須同字元、長度 >= 開啟長度，且後面只能接空白（CommonMark §4.5；WP-G 觀察 7）。
_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*$")
_INLINE_MD_MARKUP_RE = re.compile(r"[*_~`]+")
_EXP_TAG_RE = re.compile(r"實驗中|\bexperimental\b", re.IGNORECASE)
_DEFAULT_OFF_TAG_RE = re.compile(r"預設關(?:閉)?|\bdefault[- ]off\b", re.IGNORECASE)
# 否定前綴緊貼在標記前（可隔空白或引號）即視為反義（如「非預設關閉」「不再是實驗中」「not default-off」），不給免責豁免（WP-G 觀察 2）。
_NEGATION_PREFIX_RE = re.compile(
    r"(?:非|不是|不再是|不再|不|並非|未|沒有|沒|無|毋須|"
    r"\bnot|\bno\s+longer|\bisn't|\baren't|\bnever|\bnon)"
    r"[\s\-「『\"'`（(]*$",
    re.IGNORECASE,
)
# 實驗功能 entrypoint 的檔名自動納入 README 禁用詞時略過的通用檔名（避免 SKILL.md、server.py 這類通用名誤殺）（WP-G 觀察 1）。
_GENERIC_ENTRYPOINT_STEMS = frozenset(
    {"skill", "readme", "index", "__init__", "__main__", "main", "server", "app", "cli", "config", "utils", "run"}
)
_EXPERIMENTAL_STATUS = "實驗中"


def _top_level_status_const(py_path: Path, source: str | None = None) -> str | None:
    """靜態讀取 Python 檔頂層 STATUS = '...' 常數（不執行模組）。"""
    try:
        raw = py_path.read_text(encoding="utf-8-sig") if source is None else source
        tree = ast.parse(raw, filename=str(py_path))
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "STATUS"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    return node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "STATUS"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    return None


def _term_hits_line(term: str, line: str) -> bool:
    """乾淨匹配實驗功能禁用詞：純 ASCII 英數代號走識別字邊界防子字串誤殺，含中文／空白／斜線詞組走大小寫無關匹配。"""
    t = term.strip()
    if not t:
        return False
    if t.isascii() and re.fullmatch(r"[A-Za-z0-9_-]+", t):
        return bool(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(t)}(?![A-Za-z0-9_-])", line, re.IGNORECASE))
    return t.lower() in line.lower()


def _has_affirmative_tag(tag_re: re.Pattern, text: str) -> bool:
    """text 內至少有一處 tag_re 命中且前面沒有緊貼否定前綴（「非預設關閉」「not **default-off**」都不算）。"""
    plain = _INLINE_MD_MARKUP_RE.sub("", text)
    for m in tag_re.finditer(plain):
        if not _NEGATION_PREFIX_RE.search(plain[max(0, m.start() - 24):m.start()]):
            return True
    return False


def _is_experimental_disclaimer(text: str) -> bool:
    """同時肯定標註「實驗中」與「預設關閉」才算免責邊界說明；任一標記被否定即不豁免。"""
    return _has_affirmative_tag(_EXP_TAG_RE, text) and _has_affirmative_tag(_DEFAULT_OFF_TAG_RE, text)


def _entrypoint_terms(feat: dict) -> list[str]:
    """實驗功能 entrypoint 的檔名（含副檔名）與主檔名，自動成為 README 禁用詞（如 autoscan_hook.py、autoscan_hook）。"""
    out: list[str] = []
    for ep in feat.get("entrypoints") or []:
        if not isinstance(ep, str) or not ep.strip():
            continue
        name = Path(ep.strip()).name
        stem = Path(name).stem
        if len(stem) < 4 or stem.lower() in _GENERIC_ENTRYPOINT_STEMS:
            continue
        out.extend([name, stem])
    return out


def _readme_forbidden_terms(feat: dict) -> list[str]:
    """單一功能的 README 禁用詞：功能 id、readme_forbidden_terms 與 entrypoint 檔名（去重保序）。"""
    raw = [str(feat.get("id") or ""), *(str(x).strip() for x in (feat.get("readme_forbidden_terms") or []))]
    raw += _entrypoint_terms(feat)
    return [t for t in dict.fromkeys(raw) if t.strip()]


def _fence_transition(line: str, fence: tuple[str, int] | None) -> tuple[bool, tuple[str, int] | None]:
    """依 CommonMark 判斷此行是否為圍欄開／關行，回傳（是否為圍欄行, 新圍欄狀態）。"""
    m = _FENCE_LINE_RE.match(line)
    if not m:
        return False, fence
    marker, rest = m.group(1), m.group(2)
    if fence is None:
        if marker[0] == "`" and "`" in rest:
            return False, None  # 反引號圍欄的 info string 不可含反引號：這行只是行內程式碼，不是圍欄
        return True, (marker[0], len(marker))
    ch, length = fence
    if marker[0] == ch and len(marker) >= length and not rest.strip(" \t"):
        return True, None
    return False, fence


def _check_readme_no_experimental(rm_file: Path, exp_features: list[dict]) -> list[str]:
    """核對 README.md 穩定功能段落未混入 experimental 功能宣稱。
    僅在章節標題或非標題單行同時明確標註「實驗中」與「預設關閉」時視為合理邊界說明，不誤殺；其餘穩定段落一律阻斷。"""
    try:
        raw = rm_file.read_text(encoding="utf-8")
    except OSError as e:
        return [f"{show(rm_file)}: 無法讀取 README：{e}"]
    cleaned = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), raw)
    errors: list[str] = []
    fence: tuple[str, int] | None = None
    heading_allows_exp = False
    feat_terms = [(str(feat["id"]), _readme_forbidden_terms(feat)) for feat in exp_features]
    for lineno, line in enumerate(cleaned.splitlines(), 1):
        is_fence_line, fence = _fence_transition(line, fence)
        if is_fence_line:
            continue
        in_fence = fence is not None
        is_heading = False
        if not in_fence:
            m_head = _MD_HEADING_RE.match(line)
            if m_head:
                is_heading = True
                heading_allows_exp = _is_experimental_disclaimer(m_head.group(1))
        if heading_allows_exp:
            continue
        if not is_heading and not in_fence and _is_experimental_disclaimer(line):
            continue
        for fid, terms in feat_terms:
            for term in terms:
                if _term_hits_line(term, line):
                    errors.append(
                        f"{show(rm_file)}:{lineno}: 穩定功能段落不可混入實驗中功能「{fid}」宣稱（命中「{term}」）"
                    )
                    break
    return errors


def _verify_experimental_runtime_default_off(path_label: str, repo_root: Path, exp_ids: set[str]) -> list[str]:
    """於全新隔離暫存目錄實證已知 experimental 功能確實為預設關閉（零觸碰真家目錄）。"""
    scripts_dir = repo_root / "engine" / "scripts"
    if not scripts_dir.is_dir():
        return []
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ok-q21-") as tmp:
        base = Path(tmp)
        empty_home = base / "home"
        empty_state = empty_home / ".omnikit"
        empty_proj = base / "proj"
        for d in (empty_home, empty_state, empty_proj):
            d.mkdir(parents=True, exist_ok=True)
        if "mem_optional" in exp_ids and (scripts_dir / "mem_optional.py").is_file():
            import mem_optional

            cfg = mem_optional.load_config(empty_state, "Q21DefaultOffProbe")
            ext = cfg.get("extract") if isinstance(cfg, dict) else {}
            sem = cfg.get("semantic") if isinstance(cfg, dict) else {}
            is_off = (
                isinstance(ext, dict)
                and ext.get("driver") == "default"
                and not (ext.get("spare_cli") or {}).get("enabled")
                and not (ext.get("local_model") or {}).get("enabled")
                and isinstance(sem, dict)
                and not sem.get("enabled")
            )
            if not is_off:
                errors.append(f"{path_label}: 實驗功能「mem_optional」在空狀態目錄下未保持預設全關：{cfg!r}")
        if "autoscan" in exp_ids and (scripts_dir / "autoscan_hook.py").is_file():
            import autoscan_hook

            iso_env = {
                "PATH": "",
                "USERPROFILE": str(empty_home),
                "HOME": str(empty_home),
                "OMNIKIT_STATE_DIR": str(empty_state),
                "OMNIKIT_AUTOSCAN_HOME": str(empty_home),
            }
            checker_calls: list[tuple] = []

            def _spy_checker(*args):
                checker_calls.append(args)
                return "Q21 探針：基線存在時應走到比對", "probe"

            # 探針 cwd 採不在暫存／scratch／worktrees 隔離根下的合成路徑，完全不替換行程共用的 mem_gate._temp_roots（執行緒安全）
            probe_cwd = str(Path(empty_home.anchor or "/") / "omnikit-q21-probe-workspace" / "Proj")
            notice = autoscan_hook.hint({"cwd": probe_cwd}, env=iso_env, home=empty_home, checker=_spy_checker)
            has_default_off_err = False
            if notice is not None or (empty_state / "autoscan" / "scan.json").exists():
                errors.append(f"{path_label}: 實驗功能「autoscan」在全新家目錄下未保持預設關閉（輸出={notice!r}）")
                has_default_off_err = True
            if checker_calls:
                errors.append(f"{path_label}: 實驗功能「autoscan」在全新家目錄下仍呼叫比對器（未掃描過應 0 工作）")
                has_default_off_err = True
            if not has_default_off_err:
                probe_base = empty_state / "autoscan" / "scan.json"
                probe_base.parent.mkdir(parents=True, exist_ok=True)
                probe_base.write_text('{"fingerprint":{}}', encoding="utf-8")
                contrast = autoscan_hook.hint(
                    {"cwd": probe_cwd}, env=iso_env, home=empty_home, checker=_spy_checker
                )
                if contrast is None or len(checker_calls) != 1:
                    errors.append(
                        f"{path_label}: 實驗功能「autoscan」預設關閉探針空跑（寫入基線對照組後仍未觸發比對：輸出={contrast!r}、呼叫={len(checker_calls)}）"
                    )
    return errors


def _scan_experimental_status_files(repo_root: Path, roots: tuple[str, ...] = ("engine", "scripts")) -> list[Path]:
    """反向掃描 repo 內頂層宣告 STATUS = '實驗中' 的 .py 檔（WP-G 觀察 3；略過快取與測試夾具目錄）。"""
    found: list[Path] = []
    skip_dirs = {"__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
    for rel in roots:
        base = repo_root / rel
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            if any(part in skip_dirs for part in py.relative_to(repo_root).parts):
                continue
            try:
                text = py.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            if "STATUS" not in text:
                continue
            if _top_level_status_const(py, text) == _EXPERIMENTAL_STATUS:
                found.append(py)
    return found


def check_features(
    data: Path,
    *,
    readme_path: Path | None = None,
    verify_runtime_default_off: bool = True,
) -> tuple[list[str], dict]:
    """Q21 單一權威功能清單與防半成品三條確定性檢查（data/features.yaml）：
    1. 每項功能標註 stable 或 experimental，明載升級 stable 三關條件；
    2. experimental 同時總數硬上限 <= 2（超過直接紅燈）；
    3. experimental 必為預設關閉（default_enabled: false ＋ 程式碼／空目錄實證），且不混入 README.md 穩定功能段落。"""
    path = data / "features.yaml"
    is_canonical_repo = data.resolve() == (ROOT / "data").resolve()
    if not path.is_file():
        if is_canonical_repo:
            return [f"{show(path)}: 找不到單一權威功能清單（Q21）"], {}
        return [], {}
    try:
        doc = load_yaml(path)
    except (OSError, yaml.YAMLError) as e:
        return [f"{show(path)}: YAML 語法錯誤：{e}"], {}
    if not isinstance(doc, dict):
        return [f"{show(path)}: 頂層必須是 YAML 對應表"], {}

    errors = schema_errors(validator("features.schema.json"), doc, path)
    upd = doc.get("updated_at")
    if isinstance(upd, str):
        try:
            dt_date.fromisoformat(upd)
        except ValueError:
            errors.append(f"{show(path)}: updated_at 日期不合法「{upd}」")

    policy = doc.get("policy") if isinstance(doc.get("policy"), dict) else {}
    max_exp = policy.get("max_experimental")
    if not isinstance(max_exp, int) or isinstance(max_exp, bool) or not (0 <= max_exp <= MAX_EXPERIMENTAL_FEATURES):
        errors.append(
            f"{show(path)}: policy.max_experimental 必須為 0..{MAX_EXPERIMENTAL_FEATURES} 的整數（Q21 硬上限 <= {MAX_EXPERIMENTAL_FEATURES}）"
        )
        eff_cap = MAX_EXPERIMENTAL_FEATURES
    else:
        eff_cap = min(MAX_EXPERIMENTAL_FEATURES, max_exp)

    if policy.get("experimental_requires_default_off") is not True:
        errors.append(f"{show(path)}: policy.experimental_requires_default_off 必須為 true")
    if policy.get("experimental_excluded_from_readme") is not True:
        errors.append(f"{show(path)}: policy.experimental_excluded_from_readme 必須為 true")

    gates_raw = policy.get("promotion_gates") if isinstance(policy.get("promotion_gates"), list) else []
    gate_ids = [
        str(g.get("id")).strip()
        for g in gates_raw
        if isinstance(g, dict) and isinstance(g.get("id"), str) and str(g.get("summary") or "").strip()
    ]
    missing_gates = [g for g in REQUIRED_PROMOTION_GATES if g not in gate_ids]
    if missing_gates:
        errors.append(f"{show(path)}: policy.promotion_gates 缺少 Q21 必備升級關卡：{', '.join(missing_gates)}")

    features = doc.get("features") if isinstance(doc.get("features"), list) else []
    if not features:
        errors.append(f"{show(path)}: features 清單不可為空")
        return errors, {}

    repo_root = data.parent
    check_files = is_canonical_repo or (repo_root / "engine").is_dir()
    seen_ids: set[str] = set()
    stable_ids: list[str] = []
    exp_features: list[dict] = []

    for idx, feat in enumerate(features):
        if not isinstance(feat, dict):
            errors.append(f"{show(path)}: features[{idx}] 必須為對應表")
            continue
        fid = str(feat.get("id") or "").strip()
        fstatus = str(feat.get("status") or "").strip()
        if not fid:
            continue
        if fid in seen_ids:
            errors.append(f"{show(path)}: 功能 id 重複：{fid}")
        seen_ids.add(fid)

        eps = feat.get("entrypoints") if isinstance(feat.get("entrypoints"), list) else []
        py_statuses: list[tuple[str, str]] = []
        has_py_ep = False
        for ep in eps:
            if not isinstance(ep, str) or not ep.strip():
                continue
            ep_file = (repo_root / ep).resolve()
            if not ep_file.is_relative_to(repo_root.resolve()):
                errors.append(f"{show(path)}: 功能「{fid}」的 entrypoint「{ep}」穿出專案根目錄")
                continue
            if check_files and not ep_file.is_file():
                errors.append(f"{show(path)}: 功能「{fid}」的 entrypoint「{ep}」不存在")
                continue
            if ep_file.is_file() and ep_file.suffix == ".py":
                has_py_ep = True
                st_const = _top_level_status_const(ep_file)
                if st_const is not None:
                    py_statuses.append((ep, st_const))

        if fstatus == "experimental":
            exp_features.append(feat)
            if feat.get("default_enabled") is not False:
                errors.append(f"{show(path)}: 實驗中功能「{fid}」必須預設關閉（default_enabled: false）")
            terms = feat.get("readme_forbidden_terms")
            if (
                not isinstance(terms, list)
                or not terms
                or any(not isinstance(t, str) or len(t.strip()) < 2 for t in terms)
            ):
                errors.append(
                    f"{show(path)}: 實驗中功能「{fid}」必須提供非空 readme_forbidden_terms（每項至少 2 字元）"
                )
            for ep, st_const in py_statuses:
                if st_const != "實驗中":
                    errors.append(
                        f"{show(path)}: 實驗中功能「{fid}」的 {ep} 頂層 STATUS 為「{st_const}」，應為「實驗中」"
                    )
            if check_files and has_py_ep and not py_statuses:
                errors.append(
                    f"{show(path)}: 實驗中功能「{fid}」的 Python entrypoints 至少須有一檔宣告頂層 STATUS = '實驗中'"
                )
        elif fstatus == "stable":
            stable_ids.append(fid)
            for ep, st_const in py_statuses:
                if st_const == "實驗中":
                    errors.append(
                        f"{show(path)}: 穩定功能「{fid}」的 {ep} 頂層仍殘留 STATUS = '實驗中'，升級時請一併更新"
                    )

    if check_files:
        exp_ep_files = {
            (repo_root / ep).resolve()
            for f in exp_features
            for ep in (f.get("entrypoints") if isinstance(f.get("entrypoints"), list) else [])
            if isinstance(ep, str) and ep.strip()
        }
        for py in _scan_experimental_status_files(repo_root):
            if py.resolve() not in exp_ep_files:
                rel = py.relative_to(repo_root).as_posix()
                errors.append(
                    f"{show(path)}: {rel} 頂層宣告 STATUS = '實驗中'，但未登記為任何 experimental 功能的 entrypoint（漏登 features.yaml）"
                )

    if len(exp_features) > eff_cap:
        exp_names = "、".join(str(f.get("id")) for f in exp_features)
        errors.append(
            f"{show(path)}: 實驗中（experimental）功能共 {len(exp_features)} 項（{exp_names}），"
            f"超過 Q21 硬上限 {eff_cap} 項（須先將既有實驗功能過三關升為 stable 或移除，才可新增）"
        )

    if verify_runtime_default_off and exp_features:
        errors += _verify_experimental_runtime_default_off(
            show(path), repo_root, {str(f["id"]) for f in exp_features}
        )

    rm_file = readme_path if readme_path is not None else (repo_root / "README.md")
    if is_canonical_repo and not rm_file.is_file():
        errors.append(f"{show(rm_file)}: 找不到 README.md，無法核對 Q21 實驗功能未混入穩定段落")
    elif rm_file.is_file() and exp_features:
        errors += _check_readme_no_experimental(rm_file, exp_features)

    stats = {
        "stable_count": len(stable_ids),
        "experimental_count": len(exp_features),
        "max_experimental": eff_cap,
        "experimental_ids": [str(f["id"]) for f in exp_features],
    }
    return errors, stats


def check_version_alignment(data: Path) -> list[str]:
    """單一版本來源收斂守門：確保 data/omnikit.yaml、omnikit_version.OMNIKIT_VERSION、
    sync.PLUGIN_BASE_VERSION 與 engine.cockpit.server.SERVER_VERSION 基底版本一致。"""
    is_canonical_repo = data.resolve() == (ROOT / "data").resolve()
    cfg_path = data / "omnikit.yaml"
    yaml_ver = omnikit_version.read_yaml_version(data)
    errors: list[str] = []
    if is_canonical_repo and not yaml_ver:
        errors.append(f"{show(cfg_path)}: 缺少合法語意版本欄位 version（格式 X.Y.Z）")
        return errors
    if yaml_ver is not None and yaml_ver != omnikit_version.OMNIKIT_VERSION:
        errors.append(
            f"{show(cfg_path)}: version「{yaml_ver}」與 omnikit_version.OMNIKIT_VERSION「{omnikit_version.OMNIKIT_VERSION}」不一致"
        )
    if is_canonical_repo:
        import sync

        if sync.PLUGIN_BASE_VERSION != omnikit_version.OMNIKIT_VERSION:
            errors.append(
                f"engine/scripts/sync.py: PLUGIN_BASE_VERSION「{sync.PLUGIN_BASE_VERSION}」"
                f"與單一來源「{omnikit_version.OMNIKIT_VERSION}」不一致"
            )
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from engine.cockpit import server as cockpit_server

        srv_base = str(cockpit_server.SERVER_VERSION).split("+", 1)[0]
        if srv_base != omnikit_version.OMNIKIT_VERSION:
            errors.append(
                f"engine/cockpit/server.py: SERVER_VERSION 基底「{srv_base}」"
                f"與單一來源「{omnikit_version.OMNIKIT_VERSION}」不一致"
            )
    return errors


def check_governance(data: Path, skills_root: Path | None = None) -> list[str]:
    """Commit 與 CI 治理檢查（patches.yaml、enforcement.yaml 規則對執行者表、review_on 標記語法、eval_doc 參照、model-priors 授權白名單、Q21 功能清單、單一版本號對齊、常駐預算棘輪、Skill Linter 硬規則 SKL-001 到 SKL-009），與執行期 check() 解耦。"""
    if skills_root is None:
        skills_root = _skills_root_for(data)
    skill_errors, _ = check_skills(
        skills_root,
        body_max_bytes=skill_body_limit(data),
        require_codex_manual_policy=True,
    )
    return (
        check_patches(data)
        + check_enforcement(data)[0]
        + check_review_markers(data)
        + check_public_roster(data)
        + check_baseline_eval_docs(data)
        + check_routing_priors(data)
        + check_features(data)[0]
        + check_version_alignment(data)
        + check_budget(data, skills_root)[0]
        + skill_errors
    )


def check_budget(data: Path, skills_root: Path | None = None) -> tuple[list[str], dict]:
    """常駐規則與自動觸發 Skill 描述預算棘輪（data/rules/budget.yaml 存在時才強制檢查）。
    回傳 (錯誤清單, 實測統計 dict)。"""
    path = data / "rules" / "budget.yaml"
    if not path.is_file():
        return [], {}
    try:
        doc = load_yaml(path)
    except yaml.YAMLError as e:
        return [f"{show(path)}: YAML 語法錯誤：{e}"], {}
    limits = (doc or {}).get("limits") if isinstance(doc, dict) else None
    req_keys = ("antigravity_shared_max_bytes", "antigravity_personal_max_bytes",
                "codex_combined_max_bytes", "auto_skill_desc_max_bytes")
    if not isinstance(limits, dict) or any(not isinstance(limits.get(k), int) or limits[k] <= 0 for k in req_keys):
        return [f"{show(path)}: limits 必須包含正整數欄位：{', '.join(req_keys)}"], {}

    errors = []
    # 選填鍵（舊檔沒有不算錯，但顯式寫 null 或非正整數會報錯）：單份 SKILL.md 的 UTF-8 bytes 棘輪上限，由 check_skills 的 SKL-008 執行
    if "skill_body_max_bytes" in limits:
        body_limit = limits["skill_body_max_bytes"]
        if not isinstance(body_limit, int) or isinstance(body_limit, bool) or body_limit <= 0:
            errors.append(f"{show(path)}: 選填鍵 skill_body_max_bytes 要是正整數")
    if limits["antigravity_shared_max_bytes"] > profiles.AGY_MAX_FILE_BYTES:
        errors.append(f"{show(path)}: antigravity_shared_max_bytes 不可超過平台硬上限 {profiles.AGY_MAX_FILE_BYTES}")
    if limits["antigravity_personal_max_bytes"] > profiles.AGY_MAX_FILE_BYTES:
        errors.append(f"{show(path)}: antigravity_personal_max_bytes 不可超過平台硬上限 {profiles.AGY_MAX_FILE_BYTES}")
    if limits["codex_combined_max_bytes"] > profiles.CODEX_MAX_FILE_BYTES:
        errors.append(f"{show(path)}: codex_combined_max_bytes 不可超過平台硬上限 {profiles.CODEX_MAX_FILE_BYTES}")

    shared_b = len(profiles.content_block(profiles.compose_shared(data)).encode("utf-8")) if (data / "rules" / "baseline.md").is_file() else 0
    if shared_b > limits["antigravity_shared_max_bytes"]:
        errors.append(
            f"{show(path)}: 共用常駐規則 {shared_b:,} bytes 超過棘輪上限 {limits['antigravity_shared_max_bytes']:,} bytes"
            "（請先刪減舊規則，或於同一 commit 顯式調高 data/rules/budget.yaml）"
        )
    max_personal, max_codex = 0, 0
    prof_root = data / "profiles"
    for pdir in sorted(prof_root.iterdir()) if prof_root.is_dir() else []:
        if not pdir.is_dir() or not (pdir / "AGENTS.md").is_file():
            continue
        pb = len(profiles.content_block(profiles.compose_personal(data, None, pdir.name)).encode("utf-8"))
        cb = len(profiles.content_block(profiles.compose(data, None, pdir.name)).encode("utf-8"))
        max_personal = max(max_personal, pb)
        max_codex = max(max_codex, cb)
        if pb > limits["antigravity_personal_max_bytes"]:
            errors.append(
                f"{show(path)}: profile「{pdir.name}」個人常駐規則 {pb:,} bytes 超過棘輪上限 {limits['antigravity_personal_max_bytes']:,} bytes"
                "（請先刪減舊規則，或於同一 commit 顯式調高 data/rules/budget.yaml）"
            )
        if cb > limits["codex_combined_max_bytes"]:
            errors.append(
                f"{show(path)}: profile「{pdir.name}」Codex 合併常駐規則 {cb:,} bytes 超過棘輪上限 {limits['codex_combined_max_bytes']:,} bytes"
                "（請先刪減舊規則，或於同一 commit 顯式調高 data/rules/budget.yaml）"
            )
    desc_b, desc_n = auto_skill_desc_bytes(skills_root)
    if skills_root is not None and desc_b > limits["auto_skill_desc_max_bytes"]:
        errors.append(
            f"{show(path)}: {desc_n} 個自動觸發 Skill 的 description 合計 {desc_b:,} bytes，超過棘輪上限 {limits['auto_skill_desc_max_bytes']:,} bytes"
            "（請精簡描述，或於同一 commit 顯式調高 data/rules/budget.yaml）"
        )
    body_sizes = ([(sd / "SKILL.md").stat().st_size for sd in sorted(skills_root.iterdir())
                   if sd.is_dir() and (sd / "SKILL.md").is_file()]
                  if skills_root is not None and skills_root.is_dir() else [])
    stats = {
        "max_skill_body_bytes": max(body_sizes, default=0),
        "shared_bytes": shared_b,
        "max_personal_bytes": max_personal,
        "max_codex_bytes": max_codex,
        "auto_skill_desc_bytes": desc_b,
        "auto_skill_count": desc_n,
        "limits": limits,
    }
    return errors, stats


def governance_status(data: Path, tools: dict | None = None, today: str | None = None) -> dict:
    """回傳不阻斷 CI 的自我迭代治理狀態：{unverified_defaults, expired_trials, due_reviews, upcoming_trials, upcoming_reviews}。"""
    today = today or dt_date.today().isoformat()
    if tools is None:
        tools = {}
        if (data / "tools").is_dir():
            for p in sorted((data / "tools").glob("*.yaml")):
                try:
                    tools[p.stem] = load_yaml(p)
                except yaml.YAMLError:
                    continue
    unverified_defaults = sorted(
        tid for tid, doc in tools.items()
        if isinstance(doc, dict) and doc.get("status") == "default" and not doc.get("baseline_eval")
    )
    expired_trials, upcoming_trials = [], []
    for tid, doc in sorted(tools.items()):
        if not isinstance(doc, dict) or doc.get("status") != "trial":
            continue
        until = str(doc.get("trial_until") or "")
        if not until:
            continue
        if until <= today:
            expired_trials.append((tid, until))
        else:
            upcoming_trials.append((tid, until))

    rule_paths = sorted((data / "rules").glob("*.md")) if (data / "rules").is_dir() else []
    if (data / "profiles").is_dir():
        rule_paths += sorted((data / "profiles").glob("*/*.md"))
    due_reviews, upcoming_reviews = [], []
    for m in profiles.scan_review_markers(rule_paths):
        entry = (f"{show(m['file'])}:{m['line']}", m["date"], m["reason"])
        if m["date"] <= today:
            due_reviews.append(entry)
        else:
            upcoming_reviews.append(entry)
    return {
        "unverified_defaults": unverified_defaults,
        "expired_trials": expired_trials,
        "upcoming_trials": upcoming_trials,
        "due_reviews": due_reviews,
        "upcoming_reviews": upcoming_reviews,
    }


def check_dispatch(data, d=None):
    """子任務分派：共用層 data/rules/dispatch-policy.md，加上 profile 的 dispatch.md（有才檢查）。沒有共用層不算錯。"""
    dispatch = extension_probes.try_import("dispatch")
    if dispatch is None:
        policy_file = Path(data) / "rules" / "dispatch-policy.md"
        if extension_probes.is_core_only() or not policy_file.is_file():
            return []
        return [f"{show(policy_file)}: 找不到 dispatch.py 模組，無法驗證分派政策（若為 Core-only 模式請設 OMNIKIT_CORE_ONLY=1）"]
    try:
        pol = dispatch.policy(data)
        if pol is None:
            return []
        mine = dispatch.personal(d) if d is not None else None
    except (ValueError, yaml.YAMLError) as e:
        return [f"分派政策讀不懂：{e}"]
    where = show(d / "dispatch.md") if mine is not None else show(dispatch.policy_path(data))
    return [f"{where}: {e}" for e in dispatch.check(pol, mine if d is not None else None)
            if d is None or e.startswith("個人層")]


def check_profile(d, slot_ids, check_scenarios, modules=None):
    """一個 profile 資料夾：回傳（問題清單, {槽位: 情境}）；沒有 AGENTS.md 就不是 profile，情境是 None。"""
    if not (d / "AGENTS.md").is_file():
        return [f"{show(d)}: 少了 AGENTS.md（個人規則）"], None
    domain_errors, _ = profile_domains(d, modules)
    path = d / "scenarios.yaml"
    if not path.exists():
        return domain_errors, {}
    doc = load_yaml(path)
    errors = domain_errors + schema_errors(check_scenarios, doc, path)
    if errors:
        return errors, {}
    for slot, items in doc["scenarios"].items():
        if slot not in slot_ids:
            errors.append(f"{show(path)}: 找不到槽位「{slot}」")
        ids = [s["id"] for s in items]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            errors.append(f"{show(path)}: 槽位「{slot}」的情境 id 重複：{dup}")
    return errors, doc["scenarios"]


def check_profiles(data, slot_ids, state=None, wanted=None, modules=None):
    """回傳（問題清單, {profile 名稱: {槽位: 情境}}, repo 裡的 profile 名稱）。
    repo 裡的全部檢查；repo 外的只檢查這台在用的（wanted，沒給就是選過的），同名時它優先。"""
    errors, found = [], {}
    baseline = data / "rules" / "baseline.md"
    if not baseline.is_file():
        errors.append(f"{show(baseline)}: 找不到安全底線")
    errors += check_dispatch(data)
    root = data / "profiles"
    dirs = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    if profiles.DEFAULT not in [p.name for p in dirs]:
        errors.append(f"{show(root)}: 少了 {profiles.DEFAULT} profile（這台沒選 profile 時用它）")
    check_scenarios = validator("scenarios.schema.json")
    for d in dirs:
        if not profiles.NAME.match(d.name):
            errors.append(f"{show(d)}: profile 名稱只能用小寫英數與 -")
            continue
        bad, scenarios = check_profile(d, slot_ids, check_scenarios, modules)
        errors += bad + (check_dispatch(data, d) if (d / "dispatch.md").is_file() else [])
        if scenarios is not None:
            found[d.name] = scenarios
    in_repo = set(found)
    name = wanted or (profiles.chosen(state) if state is not None else None)
    local = state / "profiles" / name if state is not None and name and profiles.NAME.match(name) else None
    if local and (local / "AGENTS.md").is_file():
        bad, scenarios = check_profile(local, slot_ids, check_scenarios, modules)
        errors += bad + (check_dispatch(data, local) if (local / "dispatch.md").is_file() else [])
        found[name] = scenarios
    return errors, found, in_repo


def check(data, profile=None, state=None, private=False):
    """回傳（問題清單, 名冊）；名冊含 config、套上 profile 情境的 slots、依 id 排序的 tools、profile 名稱
    與它的資料夾（profile_dir）。state 是 ~/.omnikit（自我測試換成暫存資料夾）。
    private=True 才把這台的私有模組（state/modules）接在公開名冊後面，名冊多一個 private：{dir, loaded, skipped}。
    私有模組一律啟用（放進去就是要用，刪掉檔案就停用）；它的問題不算名冊的錯，只列在 skipped。
    會把結果寫進 repo 或公開看板的腳本不要開 private。"""
    state = profiles.STATE if state is None else state
    errors = []

    config_path = data / "omnikit.yaml"
    config = load_yaml(config_path) if config_path.exists() else None
    if config is None:
        errors.append(f"{show(config_path)}: 找不到公開設定檔")
    else:
        errors += schema_errors(validator("omnikit.schema.json"), config, config_path)

    mcp_path = data / "mcp" / "servers.yaml"
    if mcp_path.exists():
        errors += schema_errors(validator("mcp.schema.json"), load_yaml(mcp_path), mcp_path)

    module_errors, modules = load_modules(data)
    errors += module_errors
    modules_path = data / "modules"
    slots = flatten(modules)
    slot_ids = [s.get("id") for s in slots]
    # 槽位 id 跨模組也不能重複：工具卡、情境檔與評估紀錄都只記槽位 id
    for dup in sorted({i for i in slot_ids if slot_ids.count(i) > 1}):
        where = "、".join(s["module"] for s in slots if s.get("id") == dup)
        errors.append(f"{show(modules_path)}: 槽位 id 重複：{dup}（在模組 {where}）")
    # 情境 id 跨槽位也不能重複：評估紀錄與第 1 層結果只記情境 id，重複就分不出是哪個槽位
    owner = {}
    for s in slots:
        for sc in s.get("scenarios") or []:
            sid = sc.get("id") if isinstance(sc, dict) else None
            if sid in owner and owner[sid] != s.get("id"):
                errors.append(f"{show(modules_path)}: 情境 id「{sid}」同時用在槽位「{owner[sid]}」與「{s.get('id')}」")
            owner.setdefault(sid, s.get("id"))

    check_tool = validator("tool.schema.json")
    tools = {}
    for path in sorted((data / "tools").glob("*.yaml")):
        doc = load_yaml(path)
        found = schema_errors(check_tool, doc, path)
        errors += found
        if found:
            continue
        if doc["id"] != path.stem:
            errors.append(f"{show(path)}: id「{doc['id']}」跟檔名不同")
        tools[doc["id"]] = doc

    defaults = {}
    disposition_warnings: list[str] = []
    for tool_id, doc in tools.items():
        path = data / "tools" / f"{tool_id}.yaml"
        for slot in doc["slots"]:
            if slot not in slot_ids:
                errors.append(f"{show(path)}: 找不到槽位「{slot}」")
            if doc["status"] == "default":
                defaults.setdefault(slot, []).append(tool_id)
        if doc.get("ring") and doc["ring"] != RING_OF_STATUS.get(doc["status"]):
            errors.append(
                f"{show(path)}: ring「{doc['ring']}」與 status「{doc['status']}」所屬四環（{RING_OF_STATUS.get(doc['status'])}）不一致"
            )
        if doc.get("replaces") and doc["replaces"] not in tools:
            errors.append(f"{show(path)}: replaces 指向不存在的工具「{doc['replaces']}」")
        # 工具決定帳（Q4）：不存在的日期（例如 2026-02-30）是錯誤；處置與 status 對不上只提醒、不擋 CI
        # （dispositions.apply() 套用時仍硬擋），提醒印在 main() 的提醒區
        errors += [f"{show(path)}: {p}" for p in dispositions.date_problems(doc)]
        disposition_warnings += [f"{show(path)}: {p}" for p in dispositions.status_problems(doc)]
    for slot, ids in sorted(defaults.items()):
        if len(ids) > 1:
            errors.append(f"槽位「{slot}」有 {len(ids)} 個預設：{'、'.join(ids)}；一個槽位只能留一個")
    # 槽位在每個 agent 上的答案：建議裝的那張卡要存在、放在這個槽位，而且支援那個 agent
    for s in slots:
        for agent, answer in (s.get("answers") or {}).items():
            if answer.get("verdict") != "tool":
                continue
            where = f"模組「{s['module']}」的槽位「{s['id']}」（{agent}）"
            card = tools.get(answer["tool"])
            if card is None:
                errors.append(f"{where}: 答案指向不存在的工具「{answer['tool']}」")
            elif s["id"] not in card["slots"]:
                errors.append(f"{where}: 工具「{answer['tool']}」的卡片沒有列這個槽位")
            elif card.get("works_with") and agent not in card["works_with"]:
                errors.append(f"{where}: 工具「{answer['tool']}」的卡片沒有寫支援 {agent}")

    found_errors, found, in_repo = check_profiles(data, slot_ids, state, profile, modules)
    errors += found_errors
    for pname, scen in found.items():
        for slot, items in scen.items():
            for sc in items or []:
                sid = sc.get("id") if isinstance(sc, dict) else None
                if owner.get(sid) not in (None, slot):
                    errors.append(f"data/profiles/{pname}/scenarios.yaml: 槽位「{slot}」的情境 id「{sid}」已經是槽位「{owner[sid]}」的")
    board = (config or {}).get("profile") if isinstance(config, dict) else None
    if board and board not in in_repo:
        errors.append(f"{show(config_path)}: 找不到 profile「{board}」（data/profiles/{board}/AGENTS.md）")
    chosen = profiles.chosen(state)
    name = profile or (chosen if chosen in found else None) or board
    overlay = found.get(name) or {}
    slots = [{**s, "scenarios": overlay.get(s.get("id"), s.get("scenarios"))} for s in slots]
    where = profiles.folder(data, state, name) if name else None

    # 這個 profile 啟用的領域（問題已經在 check_profiles 報過）：domains 是 None 表示沒選過，全部模組都看
    _, selected = profile_domains(where, modules)
    enabled = enabled_modules(modules, selected)
    extra = {}
    if private:
        # 情境 id 也不能撞到這個 profile 自己寫的情境
        taken = {**owner, **{sc["id"]: slot for slot, items in overlay.items() for sc in items or [] if isinstance(sc, dict)}}
        loaded, skipped = load_private(state, modules, slots, taken)
        slots = slots + flatten(loaded)
        # 私有模組一律啟用，連同它 requires 的能力模組
        enabled = list(dict.fromkeys(enabled + [i for m in loaded for i in (m["id"], *m.get("requires", []))]))
        modules = modules + loaded
        extra = {"private": {"dir": str(state / "modules"), "loaded": [m["id"] for m in loaded], "skipped": skipped}}
    summary = [{**{k: v for k, v in m.items() if k not in ("slots", "path")},
                "slots": [s["id"] for s in m["slots"] if isinstance(s, dict)]} for m in modules]
    return errors, {"config": config, "modules": summary, "slots": slots, "tools": tools, "profile": name,
                    "profile_dir": str(where) if where else None,
                    "domains": selected, "enabled": enabled, "disposition_warnings": disposition_warnings, **extra}


def main():
    parser = argparse.ArgumentParser(description="驗證 OmniKit 名冊")
    parser.add_argument("--data", type=Path, default=ROOT / "data", help="資料目錄，預設是 repo 的 data/")
    parser.add_argument("--strict-skills", action="store_true",
                        help="Skill Linter 的軟警告也算失敗（結束碼 1）；預設只提醒、不阻斷")
    opts = parser.parse_args()
    data = opts.data.resolve()
    errors, roster = check(data, private=True)
    errors += check_governance(data)
    if errors:
        print(f"名冊驗證失敗，共 {len(errors)} 個問題：")
        for e in errors:
            print(f"- {e}")
        return 1
    tool_count = len(list((data / "tools").glob("*.yaml")))
    mine = roster["private"]
    public = [m for m in roster["modules"] if not m.get("private")]
    ring_counts = {"adopt": 0, "trial": 0, "assess": 0, "hold": 0}
    for t in roster["tools"].values():
        r = t.get("ring") or RING_OF_STATUS.get(t["status"], "assess")
        ring_counts[r] = ring_counts.get(r, 0) + 1
    ring_summary = (
        f"Adopt {ring_counts['adopt']} / Trial {ring_counts['trial']} / "
        f"Assess {ring_counts['assess']} / Hold {ring_counts['hold']}"
    )
    print(f"名冊驗證通過：{len(public)} 個模組、{len([s for s in roster['slots'] if not s.get('private')])} 個槽位、"
          f"{tool_count} 張工具卡（{ring_summary}），情境用 profile：{roster['profile'] or '（範本）'}。")
    gov = governance_status(data, roster["tools"])
    if gov["expired_trials"]:
        print("提醒（試用已過期，請結算）：" + "、".join(f"{t}（{d}）" for t, d in gov["expired_trials"]))
    if gov["due_reviews"]:
        print("提醒（規則到期需檢討）：" + "；".join(f"{loc}（{d} {why}）".strip() for loc, d, why in gov["due_reviews"]))
    if gov["unverified_defaults"]:
        print("提醒（尚未登記裸模型／基準對照 baseline_eval 的 default 卡）：" + "、".join(gov["unverified_defaults"]))
    # 工具決定帳（Q4）：處置／status 不一致、拖太久的 pending 與到期的改判日只提醒、不擋
    if roster["disposition_warnings"]:
        print(f"提醒（處置與 status 對不上：{len(roster['disposition_warnings'])} 張；"
              "用 engine/scripts/dispositions.py apply <id> <處置> --reason <理由> --write 重新套用）：")
        for w in roster["disposition_warnings"]:
            print(f"  - {w}")
    today = dt_date.today()
    stale = dispositions.stale_pending(roster["tools"].values(), today)
    if stale:
        print(f"提醒（pending 超過 {dispositions.PENDING_STALE_DAYS} 天：{len(stale)} 張，最舊 {stale[0]['age']} 天；"
              "跑 engine/skills/omnikit-eval/scripts/digest.py 看最舊 10 張並勾處置）")
    due = dispositions.due_rechecks(roster["tools"].values(), today)
    if due:
        print(f"提醒（改判日到期：{len(due)} 張）：" + "、".join(f"{r['id']}（{r['recheck_on']}）" for r in due))
    skills_dir = _skills_root_for(data)
    _, skill_warnings = check_skills(skills_dir, body_max_bytes=skill_body_limit(data))
    if skills_dir is not None:
        _, b_stats = check_budget(data, skills_dir)
        lim = b_stats.get("limits") or {}
        if lim:
            body_cap = lim.get("skill_body_max_bytes")
            print(f"常駐預算：共用 {b_stats['shared_bytes']:,}/{lim['antigravity_shared_max_bytes']:,} B、"
                  f"個人 {b_stats['max_personal_bytes']:,}/{lim['antigravity_personal_max_bytes']:,} B、"
                  f"Codex {b_stats['max_codex_bytes']:,}/{lim['codex_combined_max_bytes']:,} B、"
                  f"自動 Skill 描述 {b_stats['auto_skill_desc_bytes']:,}/{lim['auto_skill_desc_max_bytes']:,} B"
                  f"（{b_stats['auto_skill_count']} 個）；最大 SKILL.md {b_stats['max_skill_body_bytes']:,}"
                  + (f"/{body_cap:,} B。" if body_cap else " B（沒設 skill_body_max_bytes）。"))
        n_skills = sum(1 for sd in skills_dir.iterdir() if (sd / "SKILL.md").is_file())
        print(f"Skill Linter：{n_skills} 個 Skill、硬錯誤 0、軟警告 {len(skill_warnings)}。")
    _, e_stats = check_enforcement(data)
    if e_stats:
        cov = e_stats["coverage"]
        print(
            f"規則對執行者表：共用常駐 {e_stats['clause_count']} 條全數登記（full {cov.get('full', 0)}、"
            f"partial {cov.get('partial', 0)}、none {cov.get('none', 0)}）。"
        )
    _, f_stats = check_features(data, verify_runtime_default_off=False)
    if f_stats:
        exp_list = f"（{'、'.join(f_stats['experimental_ids'])}）" if f_stats["experimental_ids"] else ""
        print(
            f"功能清單（Q21）：穩定 {f_stats['stable_count']} 項、"
            f"實驗中 {f_stats['experimental_count']}/{f_stats['max_experimental']} 項{exp_list}（預設關閉、未混入 README）。"
        )
    if skill_warnings:
        print(f"提醒（Skill Linter 軟警告，共 {len(skill_warnings)} 則{'；--strict-skills 視為失敗' if opts.strict_skills else ''}）：")
        for w in skill_warnings:
            print(f"  - {w}")
    # 私有模組只在這台生效：有問題只提醒，不算驗證失敗（pre-commit 不該因為個人檔案擋下來）
    if mine["loaded"]:
        print(f"這台另外有 {len(mine['loaded'])} 個私有模組：{'、'.join(mine['loaded'])}（{mine['dir']}）。")
    for item in mine["skipped"]:
        print(f"私有模組沒載入：{item['file']}")
        for p in item["problems"]:
            print(f"- {p}")
    return 1 if opts.strict_skills and skill_warnings else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
