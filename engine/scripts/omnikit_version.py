"""OmniKit 單一版本號來源（純標準庫、零外部相依）。

全倉版本常數（Cockpit SERVER_VERSION、無帳本同步薄外掛 PLUGIN_BASE_VERSION、
data/omnikit.yaml 與 build.py 生成之雙邊 marketplace.json）統一對齊本檔，並由 validate.py 強制守門。
"""
from __future__ import annotations

import re
from pathlib import Path

OMNIKIT_VERSION = "1.0.0"
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_YAML_VER_LINE_RE = re.compile(r"(?m)^version:\s*['\"]?([0-9]+\.[0-9]+\.[0-9]+)['\"]?\s*(?:#.*)?$")


def read_yaml_version(data_dir: Path) -> str | None:
    """不依賴 pyyaml 讀取 data/omnikit.yaml 的 version 欄位；檔案不存在或未填時回傳 None。"""
    cfg = data_dir / "omnikit.yaml"
    if not cfg.is_file():
        return None
    try:
        m = _YAML_VER_LINE_RE.search(cfg.read_text(encoding="utf-8-sig"))
    except OSError:
        return None
    return m.group(1) if m else None
