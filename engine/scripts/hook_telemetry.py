# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Hook 靜默失效遙測底層模組（零內部相依、純標準函式庫、熱路徑零 pathlib 匯入）。

供 harness_hooks、anti_rot、claim_check 共用，打破彼此之間的環狀匯入。
"""
from __future__ import annotations

import json
import os
import re

HOOK_ERRORS_FILE = "hook-errors.jsonl"
HOOK_ERRORS_MAX_BYTES = 512 * 1024  # 記錄檔超過就不再追加（doctor 照樣讀得到），避免壞掉時無限長大
HOOK_ERROR_MSG_MAX = 160
_LONG_TOKEN_RE: re.Pattern[str] | None = None


def hook_errors_path(env=None):
    from pathlib import Path

    env = os.environ if env is None else env
    raw = env.get("OMNIKIT_STATE_DIR") or env.get("OMNIKIT_STATE")
    return (Path(raw) if raw else Path.home() / ".omnikit") / "harness" / HOOK_ERRORS_FILE


def record_hook_error(hook: str, exc: BaseException, env=None) -> None:
    """hook 照樣 fail-open 回 0，但把這次靜默失效記一行（ts、hook、例外類型、截斷到 160 字的訊息），給 doctor 計數。
    不記 stdin、指令或使用者訊息；訊息裡 24 字以上的長字串（可能是 token）一律遮掉。記錄本身失敗也安靜略過。"""
    global _LONG_TOKEN_RE
    try:
        p = hook_errors_path(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size > HOOK_ERRORS_MAX_BYTES:
            return
        from datetime import UTC, datetime

        if _LONG_TOKEN_RE is None:
            _LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-+/=.]{24,}")
        msg = _LONG_TOKEN_RE.sub("<redacted>", " ".join(str(exc).split()))[:HOOK_ERROR_MSG_MAX]
        row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hook": hook,
            "exc_type": type(exc).__name__,
            "msg": msg,
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  記錄失敗也不能卡住對話
        return
