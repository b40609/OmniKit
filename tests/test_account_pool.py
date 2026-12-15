"""account_pool.py 通知委託與多管道向下相容測試（W3）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool

FAKE_TG_TOKEN = "123456789:" + "POOL_NOTIFY_TEST_" + "000003"


def test_account_pool_send_notification_modes_and_compatibility() -> None:
    alerts = [{"message": "備用帳號剩餘 5%"}, {"message": "主帳號額度接近上限"}]

    # none / hook / 空告警維持不外送
    assert account_pool.send_notification([], "desktop")["sent"] is False
    assert account_pool.send_notification(alerts, "none")["sent"] is False
    assert account_pool.send_notification(alerts, "hook")["sent"] is False
    assert account_pool.send_notification(alerts, "unknown")["sent"] is False

    # desktop Toast
    scripts: list[str] = []
    r_desk = account_pool.send_notification(alerts, "desktop", env={}, runner=lambda s: (scripts.append(s) or True))
    assert r_desk == {"sent": True, "mode": "desktop", "reason": None}
    assert "OmniKit 帳號警示" in scripts[0] and "備用帳號剩餘 5%" in scripts[0]

    # webhook HTTPS 放行、非 HTTPS 外網阻擋
    hooks: list[tuple[str, dict]] = []
    r_wh = account_pool.send_notification(
        alerts,
        "webhook",
        env={"OMNIKIT_NOTIFY_WEBHOOK_URL": "https://example.test/hook"},
        poster=lambda u, b: (hooks.append((u, json.loads(b.decode("utf-8")))) or True),
    )
    assert r_wh["sent"] is True and hooks[0][1]["count"] == 2
    r_bad = account_pool.send_notification(
        alerts,
        "webhook",
        env={"OMNIKIT_NOTIFY_WEBHOOK_URL": "http://insecure.example.test/hook"},
        poster=lambda _u, _b: True,
    )
    assert r_bad["sent"] is False

    # telegram 管道（W3 新增整合）
    tg_calls: list[tuple[str, dict]] = []
    r_tg = account_pool.send_notification(
        alerts,
        "telegram",
        env={"OMNIKIT_TELEGRAM_BOT_TOKEN": FAKE_TG_TOKEN, "OMNIKIT_TELEGRAM_CHAT_ID": "445566"},
        poster=lambda u, b: (tg_calls.append((u, json.loads(b.decode("utf-8")))) or True),
    )
    assert r_tg == {"sent": True, "mode": "telegram", "reason": None}
    assert tg_calls[0][0].endswith("/sendMessage")
    assert tg_calls[0][1]["chat_id"] == "445566"
    assert "備用帳號剩餘 5%" in tg_calls[0][1]["text"]

    # OMNIKIT_NO_NOTIFY 靜默
    r_no = account_pool.send_notification(alerts, "desktop", env={"OMNIKIT_NO_NOTIFY": "1"}, runner=lambda _s: True)
    assert r_no["sent"] is False
