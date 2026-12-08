# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 的壓縮事件入口（給 Codex 用的薄別名）。

Codex 的 hook 註冊（codex_hooks.py）一支腳本對一個事件，mem_hook.py 已經掛在 Stop，
所以壓縮前（PreCompact）另用這支轉進同一份邏輯：把原文增量索引完並記一次壓縮，不輸出、不擋壓縮。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem_hook

if __name__ == "__main__":
    sys.exit(mem_hook.main([*sys.argv[1:], "--compact"]))
