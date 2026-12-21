# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit v3 分層套件清單（Core vs Personal Pack，純標準函式庫零內部相依葉節點）。

定義核心層（Core）與個人擴充包（Personal Pack）的單一真源邊界：
- 個人擴充包分為三個內聚單元（其中 dispatch_pool 為不可拆半的原子單元）：
  1. dispatch_pool（原子）：dispatch、accounts、account_pool、routing_compiler、model_roster、pool_setup
  2. t3_multi_instance：t3_privacy、t3_watch、codex_app_paths
  3. personal_workflow：papercut、warroom_hook（anti_rot 屬 Core 選配，在 Core-only 模式下由 Hook 層停用）
- 所有既有腳本仍保留於 engine/scripts/ 維持 CLI 與 Windows 路徑 100% 相容；
  透過 OMNIKIT_CORE_ONLY=1 可在不刪檔的前提下完整關閉個人擴充包。

用法：
  python3 engine/scripts/packs_manifest.py [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CORE_ONLY_ENV = "OMNIKIT_CORE_ONLY"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

PERSONAL_PACK_UNITS: dict[str, tuple[str, ...]] = {
    "dispatch_pool": (
        "dispatch",
        "accounts",
        "account_pool",
        "routing_compiler",
        "model_roster",
        "pool_setup",
    ),
    "t3_multi_instance": (
        "t3_privacy",
        "t3_watch",
        "codex_app_paths",
    ),
    "personal_workflow": (
        "papercut",
        "warroom_hook",
    ),
}

PERSONAL_PACK_MODULES: frozenset[str] = frozenset(
    mod for mods in PERSONAL_PACK_UNITS.values() for mod in mods
)


def is_core_only(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    raw = env.get(CORE_ONLY_ENV)
    if raw is None:
        for k, v in env.items():
            if str(k).upper() == CORE_ONLY_ENV:
                raw = v
                break
    return str(raw or "").strip().lower() in _TRUTHY


def is_personal_module(module_name: str) -> bool:
    return module_name.split(".")[0] in PERSONAL_PACK_MODULES


def unit_for_module(module_name: str) -> str | None:
    stem = module_name.split(".")[0]
    for unit, mods in PERSONAL_PACK_UNITS.items():
        if stem in mods:
            return unit
    return None


def _strip_yaml_comment(text: str) -> str:
    """移除未在引號內的 YAML 行尾註解（` #...`）。"""
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or text[idx - 1].isspace()):
            return text[:idx].rstrip()
    return text.rstrip()


def _parse_yaml_scalar(raw: str) -> str:
    val = _strip_yaml_comment(raw).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_pack_yaml_units(pack_yaml: Path) -> dict[str, tuple[str, ...]]:
    """純標準函式庫解析 packs/personal/pack.yaml 的 units.<name>.modules 清單，維持零外部相依。"""
    units: dict[str, list[str]] = {}
    in_units = False
    current_unit: str | None = None
    in_modules = False
    unit_indent: int | None = None
    modules_indent: int | None = None

    for raw_line in pack_yaml.read_text(encoding="utf-8-sig").splitlines():
        leading = raw_line[: len(raw_line) - len(raw_line.lstrip())]
        if "	" in leading:
            raise ValueError(f"Tab indentation not allowed in {pack_yaml}: {raw_line!r}")
        cleaned = _strip_yaml_comment(raw_line).strip()
        if not cleaned:
            continue
        indent = len(leading)
        if indent == 0:
            in_units = cleaned == "units:"
            current_unit = None
            in_modules = False
            unit_indent = None
            modules_indent = None
            continue
        if not in_units:
            continue
        if unit_indent is None or indent == unit_indent:
            if not cleaned.endswith(":"):
                raise ValueError(f"Invalid unit header in {pack_yaml}: {raw_line!r}")
            unit_indent = indent
            current_unit = cleaned[:-1].strip()
            if current_unit in units:
                raise ValueError(f"Duplicate unit {current_unit!r} in {pack_yaml}")
            units[current_unit] = []
            in_modules = False
            modules_indent = None
        elif current_unit is not None and (modules_indent is None or indent <= modules_indent) and not cleaned.startswith("- "):
            if cleaned.startswith("modules:"):
                rest = cleaned[len("modules:") :].strip()
                if rest:
                    raise ValueError(f"Flow-style modules list not supported in {pack_yaml}: {raw_line!r}")
                in_modules = True
                modules_indent = indent
            else:
                in_modules = False
        elif in_modules and current_unit is not None and modules_indent is not None and indent >= modules_indent:
            if not cleaned.startswith("- "):
                raise ValueError(f"Expected list item under modules in {pack_yaml}: {raw_line!r}")
            item = _parse_yaml_scalar(cleaned[2:])
            if item:
                units[current_unit].append(item)
    return {k: tuple(v) for k, v in units.items()}


def pack_summary(
    scripts_dir: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    sdir = Path(__file__).resolve().parent if scripts_dir is None else Path(scripts_dir)
    if not sdir.is_dir():
        raise FileNotFoundError(f"scripts_dir not found: {sdir}")
    core_files: list[str] = []
    personal_files: list[str] = []
    core_loc = 0
    personal_loc = 0
    for py_file in sorted(sdir.glob("*.py")):
        loc = len(py_file.read_text(encoding="utf-8-sig").splitlines())
        if py_file.stem in PERSONAL_PACK_MODULES:
            personal_files.append(py_file.stem)
            personal_loc += loc
        else:
            core_files.append(py_file.stem)
            core_loc += loc
    missing = sorted(PERSONAL_PACK_MODULES - set(personal_files))
    return {
        "mode": "core-only" if is_core_only(environ) else "full",
        "core": {"module_count": len(core_files), "loc": core_loc, "modules": core_files},
        "personal_pack": {
            "module_count": len(personal_files),
            "loc": personal_loc,
            "missing_modules": missing,
            "units": {k: list(v) for k, v in PERSONAL_PACK_UNITS.items()},
        },
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="檢視 OmniKit v3 Core 與 Personal Pack 分層統計")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式輸出")
    args = parser.parse_args(argv)
    summary = pack_summary()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        c = summary["core"]
        p = summary["personal_pack"]
        print(
            f"OmniKit 分層狀態（mode={summary['mode']}）："
            f"Core {c['module_count']} 支（{c['loc']:,} 行）｜"
            f"Personal Pack {p['module_count']} 支（{p['loc']:,} 行，{len(p['units'])} 個內聚單元）"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
