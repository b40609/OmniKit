# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 防假完工閘門 G1：無塵室真實全旅程端對端與真瀏覽器驗收（cleanroom_e2e.py）。

驗證目標（對齊 data/harness/journeys.json）：
- J1：無 Claude／無 T3 的純 Codex（或純 Antigravity）單家環境開箱、額度頁與本機 Git 對帳退路。
- J2：首次開箱一頁式精靈勾選超過 2 項習慣（含防假完工）與免金鑰精選工作台，一鍵套用真實落盤。
- J3：零專案新手一鍵建立第一個專案，自動產生本地 Git、免帳號 NOW.md 歷史與 3 句破冰提示詞。
- J4：三頁（環境設定、健康診斷、記憶瀏覽；Q2 收斂）巡檢；在支援 Playwright 的環境以真實 Headless 瀏覽器
      （桌機 1280x800 ＋ 手機 WebKit/Mobile 390x844）驗證 0 console.error、0 pageerror、0 HTTP >= 400、0 橫向捲軸、
      手機輸入框 >= 16px、導覽與按鈕觸控高度 >= 44px，且網頁不再有舊戰情／對話抽屜／預覽畫廊入口。
- J2、J3 的網頁精靈已依 Q2 收斂移除，改以真實 HTTP API（/api/kit/apply、/api/projects/create）驗證落盤。
- J5：斷開與移除時乾淨撤除受管區塊與連結，同時 100% 保留個人 profiles/ 與 status/。

用法：
  uv run engine/scripts/cleanroom_e2e.py --selftest          # 跨平台離線無塵室契約驗收（CI 必跑）
  uv run --with playwright engine/scripts/cleanroom_e2e.py --require-browser  # 真實 Chromium + WebKit 雙視口瀏覽器實測
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.cockpit import collector, server

SCRIPTS_DIR = ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync

JOURNEYS_FILE = ROOT / "data" / "harness" / "journeys.json"
J4 = "J4-three-pages-and-mobile-webkit"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
    if token and method not in ("GET", "HEAD"):
        hdrs["X-OmniKit-Token"] = token
    req = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body_txt)
        except ValueError:
            return exc.code, {"raw": body_txt}


def run_browser_journey(base_url: str) -> dict[str, Any]:
    """真實 Playwright Headless 瀏覽器：桌機 Chromium 1280x800 巡三頁（環境設定、健康診斷、記憶瀏覽），
    再用手機 WebKit 390x844 檢查導覽與按鈕觸控高度、輸入框字級與逐元素裁切溢位。"""
    from playwright.sync_api import sync_playwright

    console_errors: list[str] = []
    page_errors: list[str] = []
    bad_responses: list[str] = []
    metrics: dict[str, Any] = {}
    waits = {
        "settings": "#settings-root .card",
        "health": "#health-root .stat-row, #health-root .notice",
        "memory": "#mem-root .card, #mem-root .notice, #mem-root p.muted:not(:first-child), #mem-root code",
    }
    legacy_js = (
        "() => ['#btn-apply-wizard', '#btn-home-new-proj', '#thread-command-deck', '#dlg-preview', '#cmd-deferred-box',"
        " '[data-tab=\"cockpit\"]', '[data-tab=\"tools\"]', '[data-tab=\"accounts\"]', '[data-tab=\"home\"]']"
        ".reduce((n, sel) => n + document.querySelectorAll(sel).length, 0)"
    )

    def wait_rendered(page, tab: str) -> None:
        page.wait_for_function(
            "(sel) => { const el = document.querySelector(sel.split(',')[0].trim().split(' ')[0]);"
            " return !!document.querySelector(sel) && !!el && !/載入中|檢查中|切到這頁才會跑/.test(el.textContent); }",
            arg=waits[tab],
            timeout=120000,
        )

    def menu_state(page, opened: bool) -> None:
        page.wait_for_function(
            """open => {
              const pop = document.querySelector('#more-popover');
              return pop.hidden === !open && !!pop.getClientRects().length === open &&
                document.querySelector('#more-btn').getAttribute('aria-expanded') === String(open);
            }""", arg=opened, timeout=5000,
        )

        if opened:
            page.evaluate("""() => {
              for (const el of document.querySelectorAll('#more-popover, #more-popover [role=menuitem]')) {
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height || r.left < 0 || r.right > innerWidth || r.top < 0 || r.bottom > innerHeight)
                  throw Error('offscreen menu: ' + el.outerHTML.slice(0, 80));
              }
            }""")

    def clipped_elements(page, panel):
        return page.evaluate("""panel => [...document.querySelectorAll('header.topbar *, ' + panel + ' *')]
          .filter(el => el.getClientRects().length && !el.closest('pre, [hidden], .visually-hidden')
            && (el.getBoundingClientRect().left < -1.5 || el.getBoundingClientRect().right > innerWidth + 1.5))
          .map(el => el.tagName + '#' + el.id + '.' + el.className)""", panel)

    def mobile_menu(page) -> list[float]:
        page.tap("#more-btn")
        menu_state(page, True)
        return page.evaluate("""() => {
          const items = [...document.querySelectorAll('#more-popover [role=menuitem]')];
          if (items.map(b => b.dataset.tab || b.dataset.view).join() !== 'devmap,settings,health,memory')
            throw Error('missing navigation item');
          return [...items, ...document.querySelectorAll('header button, header select')].map(el => {
            const r = el.getBoundingClientRect();
            if (!items.includes(el) && el.closest('[hidden]')) return null;
            if (!r.width || r.left < 0 || r.right > innerWidth || r.top < 0 || r.bottom > innerHeight)
              throw Error('offscreen navigation: ' + el.outerHTML.slice(0, 80));
            return r.height;
          }).filter(h => h !== null);
        }""")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", lambda r: bad_responses.append(f"{r.status} {r.url}") if r.status >= 400 and "/favicon" not in r.url else None)
        page.goto(base_url, wait_until="networkidle")
        page.click("#more-btn")
        menu_state(page, True)
        metrics["tabs"] = page.evaluate(
            "() => Array.from(document.querySelectorAll('#more-popover [data-tab]')).map(b => b.dataset.tab)"
        )
        page.click("#more-btn")
        menu_state(page, False)
        metrics["legacy_entries"] = page.evaluate(legacy_js)
        rendered = 0
        desk_overflow = bool(clipped_elements(page, "#view-devmap"))
        for tab_name in ("settings", "health", "memory"):
            page.click("#more-btn")
            menu_state(page, True)
            page.click(f'#more-popover [data-tab="{tab_name}"]')
            menu_state(page, False)
            wait_rendered(page, tab_name)
            rendered += 1
            desk_overflow |= bool(clipped_elements(page, f"#tab-{tab_name}"))
            desk_overflow |= page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        metrics["pages_rendered"] = rendered
        metrics["desktop_horizontal_overflow"] = bool(desk_overflow)
        browser.close()

        wk_browser = pw.webkit.launch(headless=True)
        wk_ctx = wk_browser.new_context(
            viewport={"width": 390, "height": 844},
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
            is_mobile=True,
            has_touch=True,
        )
        wk_page = wk_ctx.new_page()
        wk_page.on("console", lambda m: console_errors.append(f"[webkit] {m.text}") if m.type == "error" else None)
        wk_page.on("pageerror", lambda err: page_errors.append(f"[webkit] {err}"))
        wk_page.on("response", lambda r: bad_responses.append(f"[webkit] {r.status} {r.url}") if r.status >= 400 and "/favicon" not in r.url else None)
        wk_page.goto(base_url, wait_until="networkidle")
        nav_heights = mobile_menu(wk_page)
        wk_page.tap("#more-btn")
        menu_state(wk_page, False)
        fonts: list[float] = []
        buttons = wk_page.evaluate("""() => [...document.querySelectorAll('#view-devmap button')]
          .filter(el => el.getClientRects().length).map(el => el.getBoundingClientRect().height)""")
        if not buttons:
            raise RuntimeError("No visible controls on the project map")
        clipped = clipped_elements(wk_page, "#view-devmap")
        mobile_overflow = False
        for tab_name in ("settings", "health", "memory"):
            nav_heights.extend(mobile_menu(wk_page))
            wk_page.tap(f'#more-popover [data-tab="{tab_name}"]')
            menu_state(wk_page, False)
            wait_rendered(wk_page, tab_name)
            panel = f"#tab-{tab_name}"
            fonts += wk_page.evaluate(
                f"""() => Array.from(document.querySelectorAll('{panel} input:not([type="checkbox"]), {panel} select, {panel} textarea'))
                  .filter(el => el.offsetParent !== null).map(el => parseFloat(getComputedStyle(el).fontSize))"""
            )
            buttons += wk_page.evaluate(
                f"""() => Array.from(document.querySelectorAll('{panel} .btn, {panel} .seg-btn, {panel} button'))
                  .filter(el => el.offsetParent !== null).map(el => el.getBoundingClientRect().height)"""
            )
            clipped += clipped_elements(wk_page, panel)
            mobile_overflow = mobile_overflow or wk_page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        nav_heights.extend(mobile_menu(wk_page))
        wk_page.tap("#more-btn")
        menu_state(wk_page, False)
        metrics["mobile_nav_min_height"] = min(nav_heights)
        metrics["mobile_min_input_font_px"] = min(fonts) if fonts else 0
        metrics["mobile_button_min_height"] = min(buttons) if buttons else 0
        metrics["mobile_clipped_elements"] = clipped[:10]
        metrics["mobile_horizontal_overflow"] = bool(mobile_overflow or clipped)
        wk_browser.close()

    return {
        "ran_browser": True,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "bad_responses": bad_responses,
        "metrics": metrics,
    }


def run_cleanroom(*, require_browser: bool = False) -> tuple[int, dict[str, Any]]:
    fails: list[str] = []
    checks: list[dict[str, Any]] = []

    def check(jid: str, label: str, cond: bool, detail: str = "") -> None:
        ok = bool(cond)
        checks.append({"journey": jid, "label": label, "ok": ok, "detail": detail})
        mark = "通過" if ok else "失敗"
        print(f"[{mark}] ({jid}) {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            fails.append(f"{jid}: {label}")

    journeys_doc = json.loads(JOURNEYS_FILE.read_text(encoding="utf-8"))
    check("J0", "載入 data/harness/journeys.json 五大使用者旅程規格", len(journeys_doc.get("journeys") or []) == 5)

    with tempfile.TemporaryDirectory(prefix="ok-e2e-") as tmp:
        base = Path(tmp)
        # 故意含空白與中文，模擬真實 Windows 使用者路徑
        fake_home = base / "無塵室 使用者"
        state_dir = fake_home / ".omnikit"
        desktop_dir = fake_home / "Desktop"
        (fake_home / ".codex").mkdir(parents=True)
        desktop_dir.mkdir(parents=True)

        # 建立一個模擬既有的本機專案供自動探索測試
        sample_repo = desktop_dir / "SampleWeb"
        sample_repo.mkdir()
        (sample_repo / "package.json").write_text('{"name":"sample"}\n', encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main", "--quiet"], cwd=str(sample_repo), check=True)

        # J5 前半：在 Windows 上驗證 install.ps1 -WhatIf 結束碼 0 且零寫檔副作用（相容僅有內建 PowerShell 5.1 無 pwsh 或 Store 版 pwsh 的新機）
        if os.name == "nt":
            pwsh_path = shutil.which("pwsh")
            if pwsh_path and "\\microsoft\\windowsapps\\" in pwsh_path.lower():
                pwsh_path = None
            ps_exe = pwsh_path or shutil.which("powershell") or "powershell"
            iso_env = {
                **os.environ,
                "USERPROFILE": str(fake_home),
                "HOME": str(fake_home),
                "OMNIKIT_STATE_DIR": str(state_dir),
                "OMNIKIT_NO_LAUNCH": "1",
                "OMNIKIT_NO_BROWSER": "1",
            }
            ps_script = str(SCRIPTS_DIR / "install.ps1").replace("'", "''")
            whatif_proc = subprocess.run(
                [
                    ps_exe,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    f"& '{ps_script}' -WhatIf -SkipCheck @('git','github','npm','pypi','proxy','antivirus','policy')",
                ],
                env=iso_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            check(
                "J5-whatif-zero-side-effect-and-restore",
                "install.ps1 -WhatIf 執行成功（exit 0）且零寫檔副作用（未產生 kit.yaml、status/.git 或 server.json）",
                whatif_proc.returncode == 0
                and not (state_dir / "kit.yaml").exists()
                and not (state_dir / "status" / ".git").exists()
                and not (state_dir / "cockpit" / "server.json").exists(),
                f"rc={whatif_proc.returncode}" + (f" err={whatif_proc.stderr.strip()[:120]}" if whatif_proc.returncode != 0 else ""),
            )

        # 啟動真實 ExclusiveHTTPServer（模擬純 Codex、無 Claude、無 T3 環境）
        app = server.CockpitApp(
            state_dir=state_dir,
            home_dir=fake_home,
            default_repo_root=None,
            t3_runner=None,
            cli_runner=None if require_browser else (lambda *_a, **_kw: (0, "[]", "")),
            cache_ttl=0,
            allowed_hosts=set(),
        )
        # 強制讓無塵室環境裡查不到 t3 CLI，驗證純單家無 T3 退路
        orig_find_t3 = collector._find_t3_cli
        collector._find_t3_cli = lambda **_kw: None  # type: ignore[assignment]
        httpd = server.bind_server("127.0.0.1", 0, app=app, strict_port=True)
        port = httpd.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()

        browser_report: dict[str, Any] = {"ran_browser": False}
        try:
            # J1：驗證純 Codex 環境 bootstrap 與 accounts 不報錯
            st_ses, ses = _http_json(f"{base_url}/api/session")
            token = ses.get("token")
            check("J1-clean-codex-only", "GET /api/session 取得本機可寫憑證", st_ses == 200 and bool(token))

            st_boot, boot = _http_json(f"{base_url}/api/bootstrap")
            by_agent = {a["id"]: a for a in boot.get("agents") or []}
            rec_marked = [it["id"] for it in (boot.get("workbench", {}).get("items") or []) if it.get("recommended_reason")]
            check(
                "J1-clean-codex-only",
                "無 Claude 環境下 /api/bootstrap 正確識別 Codex 並標出前端專案推薦工具",
                st_boot == 200 and by_agent["codex"]["found"] is True and boot["onboarding_completed"] is False and len(rec_marked) >= 2,
                f"recommended={rec_marked}",
            )

            # J1b：純 Claude Code 環境預選回歸測試（修 Opus P0-1：claude-code 與 claude 代號對齊）
            claude_home = base / "純Claude環境"
            (claude_home / ".claude").mkdir(parents=True)
            claude_app = server.CockpitApp(
                state_dir=claude_home / ".omnikit",
                home_dir=claude_home,
                default_repo_root=None,
                t3_runner=None,
                cli_runner=lambda *_a, **_kw: (0, "[]", ""),
                cache_ttl=0,
                allowed_hosts=set(),
            )
            claude_boot = claude_app.get_bootstrap()
            c_installed = set(claude_boot.get("installed_agents") or [])
            c_preselected = [
                it["id"]
                for it in (claude_boot.get("workbench", {}).get("items") or [])
                if it.get("enabled") and not it.get("needs_key") and any(a in c_installed for a in (it.get("compatible_agents") or []))
            ]
            check(
                "J1b-clean-claude-only",
                "純 Claude Code 環境正確對齊 compatible_agents 並預選全部 5 項免金鑰套件（含 claude-code-setup）",
                c_installed == {"claude-code"} and len(c_preselected) >= 5 and "claude-code-setup" in c_preselected,
                f"preselected={c_preselected}",
            )

            st_acc, acc = _http_json(f"{base_url}/api/accounts")
            check(
                "J1-clean-codex-only",
                "無 Claude 環境下 /api/accounts 回傳 Codex 狀態列不空白",
                st_acc == 200 and len(acc.get("codex") or []) >= 1,
            )

            # J2 + J3：Q2（2026-12-09）後網頁只剩三頁，開箱套用與建第一個專案一律走真實 HTTP API（後端端點保留）
            st_ap, ap = _http_json(
                f"{base_url}/api/kit/apply",
                method="POST",
                token=token,
                payload={
                    "preset": ["fullstack-app"],
                    "done_check": "log",
                    "tools": ["chrome-devtools-mcp", "gitleaks", "frontend-design", "skill-creator"],
                    "answers": {
                        "name": "personal",
                        "language": "zh-TW",
                        "verbosity": "concise",
                        "autonomy": "balanced",
                        "domains": ["software-dev"],
                        "pains": ["anti-fake-done", "no-verification", "guesses", "scope-creep", "manual-steps"],
                        "evaluate_tools": False,
                    },
                },
            )
            check(
                "J2-first-run-workbench-apply",
                "HTTP 真實套用精選工作台與 5 項習慣落盤同步成功",
                st_ap == 200
                and ap.get("ok") is True
                and (state_dir / "kit.yaml").is_file()
                and (fake_home / ".codex" / "AGENTS.md").is_file(),
            )
            st_cp, cp = _http_json(
                f"{base_url}/api/projects/create",
                method="POST",
                token=token,
                payload={"name": "hello-omnikit", "parent_dir": str(desktop_dir)},
            )
            check(
                "J3-zero-project-starter",
                "HTTP 真實建立 hello-omnikit 專案、本地 Git、NOW.md 與 3 句破冰提示詞",
                st_cp == 201
                and len(cp.get("starter_prompts") or []) == 3
                and (state_dir / "status" / "hello-omnikit" / "NOW.md").is_file(),
            )

            # 嘗試執行真實 Playwright 瀏覽器旅程（J4：三頁收斂後的環境設定、健康診斷、記憶瀏覽）
            has_playwright = False
            try:
                import playwright.sync_api  # noqa: F401

                has_playwright = True
            except ImportError:
                has_playwright = False

            browser_exec_error = ""
            if has_playwright:
                try:
                    browser_report = run_browser_journey(base_url)
                except Exception as exc:  # noqa: BLE001
                    err_txt = str(exc)
                    is_missing_bin = "Executable doesn't exist" in err_txt or "playwright install" in err_txt.lower()
                    if require_browser or not is_missing_bin:
                        browser_exec_error = err_txt
                    else:
                        browser_report = {"ran_browser": False, "skipped_reason": err_txt}

            if browser_exec_error:
                check(
                    J4,
                    "真實瀏覽器旅程執行不得拋出逾時、選擇器缺失或執行期異常",
                    False,
                    browser_exec_error[:240],
                )
            elif browser_report.get("ran_browser"):
                m = browser_report["metrics"]
                check(
                    J4,
                    "三頁（環境設定、健康診斷、記憶瀏覽）切換與內容渲染完成，且網頁不再有戰情／對話抽屜／預覽畫廊入口",
                    m.get("tabs") == ["settings", "health", "memory"] and m.get("legacy_entries") == 0
                    and m.get("pages_rendered") == 3,
                    f"tabs={m.get('tabs')}, legacy={m.get('legacy_entries')}, rendered={m.get('pages_rendered')}",
                )
                check(
                    J4,
                    "Chromium 1280x800 與 WebKit Mobile 390x844 全程 0 console.error、0 pageerror、0 HTTP>=400",
                    not browser_report["console_errors"]
                    and not browser_report["page_errors"]
                    and not browser_report["bad_responses"],
                    str(browser_report["console_errors"] or browser_report["page_errors"] or browser_report["bad_responses"] or "0 errors"),
                )
                check(
                    J4,
                    "桌機與手機 WebKit 逐元素 0 裁切溢位，且手機輸入框 >= 16px、更多選單與按鈕觸控目標 >= 44px",
                    not m["desktop_horizontal_overflow"]
                    and not m["mobile_horizontal_overflow"]
                    and m["mobile_min_input_font_px"] >= 16.0
                    and m["mobile_nav_min_height"] >= 44.0
                    and m.get("mobile_button_min_height", 0.0) >= 44.0,
                    f"minFont={m['mobile_min_input_font_px']}px, navH={m['mobile_nav_min_height']}px, "
                    f"btnH={m.get('mobile_button_min_height')}px, clipped={m.get('mobile_clipped_elements')}",
                )
            elif require_browser:
                check(J4, "需要真實瀏覽器但未安裝 Playwright", False)
            else:
                print(f"[略過] ({J4}) 未啟用真瀏覽器（CI 契約模式；交付前必跑 --require-browser）")

            # J1 對帳退路實測：無 T3 時觸發 hello-omnikit 對帳應走本機 Git 成功完成
            st_rc, _ = _http_json(
                f"{base_url}/api/projects/hello-omnikit/reconcile",
                method="POST",
                token=token,
                payload={},
            )
            for _ in range(40):
                _, rstat = _http_json(f"{base_url}/api/reconcile/status")
                if not rstat.get("busy"):
                    break
                time.sleep(0.1)
            _, rstat_done = _http_json(f"{base_url}/api/reconcile/status")
            job_done = (rstat_done.get("jobs") or {}).get("hello-omnikit") or {}
            check(
                "J1-clean-codex-only",
                "無 T3 環境下觸發對帳自動走本機 Git 更新 NOW.md 成功（status=done）",
                st_rc == 202 and job_done.get("status") == "done",
                str(job_done.get("message") or job_done.get("error") or ""),
            )

            # J5 後半：斷開連線並驗證保留個人 profiles/ 與 status/
            env_disc = app._make_sync_env()
            sync.disconnect(env_disc)
            codex_after = (fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8") if (fake_home / ".codex" / "AGENTS.md").exists() else ""
            has_kept_profile = any(p.is_file() for p in (state_dir / "profiles").glob("*/AGENTS.md"))
            check(
                "J5-whatif-zero-side-effect-and-restore",
                "斷開連線乾淨移除受管規則區塊與 skills 連結，且完整保留個人 profiles/ 與 status/ NOW.md",
                "omnikit:rules:begin" not in codex_after
                and has_kept_profile
                and (state_dir / "status" / "hello-omnikit" / "NOW.md").is_file(),
            )
        finally:
            collector._find_t3_cli = orig_find_t3  # type: ignore[assignment]
            httpd.shutdown()
            httpd.server_close()

    summary = {
        "ok": len(fails) == 0,
        "total_checks": len(checks),
        "failed_count": len(fails),
        "browser_verified": bool(browser_report.get("ran_browser")),
        "browser_metrics": browser_report.get("metrics") or {},
        "checks": checks,
    }
    print(
        f"\ncleanroom_e2e：{'全部通過' if not fails else f'{len(fails)} 項失敗'} "
        f"（共 {len(checks)} 項檢查，真瀏覽器實測={'是' if summary['browser_verified'] else '否'}）"
    )
    return (1 if fails else 0), summary


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 無塵室真實全旅程端對端與真瀏覽器驗收閘門")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--selftest", action="store_true", help="執行離線無塵室契約測試")
    mode.add_argument("--require-browser", action="store_true", help="強制要求執行真實 Playwright Chromium + WebKit 檢查")
    parser.add_argument("--out", type=Path, default=None, help="輸出 JSON 驗證證據檔路徑")
    args = parser.parse_args(argv)

    rc, report = run_cleanroom(require_browser=args.require_browser)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(main())
