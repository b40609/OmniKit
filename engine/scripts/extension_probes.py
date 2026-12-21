# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""可選外掛探針註冊表（零內部相依、純標準函式庫）。

讓 doctor.py／validate.py 等 Core 模組透過統一介面載入與執行個人／T3／多帳號擴充探針：
- 預設模式：照原順序執行所有已註冊探針，行為 100% 相容。
- Core-only 模式（OMNIKIT_CORE_ONLY=1，支援大小寫不敏感查詢）或目標擴充模組本身不存在：乾淨略過。
- 目標模組內部發生遞移相依缺席（transitive ModuleNotFoundError）或任何執行期例外：絕不靜默吞錯假綠燈，明確拋出或回報 unknown 列。
"""
from __future__ import annotations

import importlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

CORE_ONLY_ENV = "OMNIKIT_CORE_ONLY"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_core_only(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    raw = env.get(CORE_ONLY_ENV)
    if raw is None:
        # Windows 環境變數不分大小寫；傳入普通 dict 時也維持一致
        for k, v in env.items():
            if str(k).upper() == CORE_ONLY_ENV:
                raw = v
                break
    return str(raw or "").strip().lower() in _TRUTHY


def try_import(module_name: str) -> Any | None:
    """安全載入可選擴充模組：僅在目標模組本身或其父套件缺席時回傳 None；內部遞移缺依或語法錯照常拋出。"""
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing and (missing == module_name or module_name.startswith(f"{missing}.")):
            return None
        raise


def try_import_optional(module_name: str, *, environ: Mapping[str, str] | None = None) -> Any | None:
    """統一的可選擴充包入口：在 OMNIKIT_CORE_ONLY=1 時直接跳過（零匯入成本）；否則委派 try_import。"""
    if is_core_only(environ):
        return None
    return try_import(module_name)


@dataclass(frozen=True)
class ProbeSpec:
    name: str
    group: str
    fn: Callable[[dict[str, Any]], list[dict[str, Any]]]


class ProbeRegistry:
    """依註冊順序管理可選外掛探針；重複註冊同名探針時原地替換以維持順序穩定。"""

    def __init__(self) -> None:
        self._probes: list[ProbeSpec] = []

    def register(
        self,
        name: str,
        fn: Callable[[dict[str, Any]], list[dict[str, Any]]],
        *,
        group: str = "extension",
    ) -> None:
        spec = ProbeSpec(name=name, group=group, fn=fn)
        for i, existing in enumerate(self._probes):
            if existing.name == name:
                self._probes[i] = spec
                return
        self._probes.append(spec)

    def names(self) -> list[str]:
        return [p.name for p in self._probes]

    def run_all(
        self,
        ctx: dict[str, Any],
        *,
        environ: Mapping[str, str] | None = None,
        error_row: Callable[[str, BaseException], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if is_core_only(environ):
            return []
        rows: list[dict[str, Any]] = []
        for spec in self._probes:
            try:
                out = spec.fn(dict(ctx))
                if out:
                    rows.extend(out)
            except Exception as exc:  # noqa: BLE001  單一外掛異常（含遞移 ModuleNotFoundError）不得靜默假綠燈，須回報 unknown
                if error_row is not None:
                    rows.append(error_row(spec.name, exc))
                else:
                    rows.append(
                        {
                            "area": "擴充探針",
                            "agent": "",
                            "item": spec.name,
                            "status": "unknown",
                            "detail": f"外掛探針執行異常（{type(exc).__name__}）：{str(exc)[:160]}",
                        }
                    )
        return rows
