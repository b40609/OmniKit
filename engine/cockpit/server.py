"""OmniKit 本機控制面板（Control Panel / Cockpit）私有 HTTP + PWA 伺服器。

範圍（D-20261214-01 / D-20261215-02 / D-20261215-04）：
- `:3780` 預設首頁為開發地圖（`GET /api/devmap` 純唯讀投影），既有三頁——環境設定、健康診斷、記憶瀏覽（Q16：看、搜、忘、標成已取代）收進頂欄「更多」並保留 URL hash 直達。
- 跨專案戰情、對話暫緩與預覽畫廊保留後端 API 給 T3 DeskCat（`:8765`）與 CLI；serve 預設依持久化設定啟動輕量背景巡檢（環境設定可零終端機切換開機常駐與背景巡檢，CLI 可用 `--no-runtime-poller` 單次停用）。

安全邊界：
- 預設只綁定 127.0.0.1:3780，在 Windows 強制啟用 SO_EXCLUSIVEADDRUSE 防雙進程搶同埠（P0-1），埠被佔用時支援自動順移 3780..3789。
- 所有 API 回傳 no-store 與安全標頭；日誌自動剝離 URL query 防止任何參數外洩至 server.err.log（P1-1）。
- Host 白名單：只接受 127.0.0.1、localhost、::1，以及這台的 Tailscale MagicDNS 名稱。其他 Host 一律 403，擋 DNS rebinding。
- 經 Tailscale 進來的（Host 不是本機名稱，或帶 Tailscale-User-Login、X-Forwarded-For 這類反代標頭）只能讀：
  POST、PATCH 一律 403；寫入、套用工作台與對帳只在這台電腦上開本機網址時可做。
- 本機寫入要帶 X-OmniKit-Token（前端從同源 GET /api/session 取得；跨站 Fetch 由 Sec-Fetch-Site 擋下），
  且若有 Origin 標頭，其 host 與 port 都必須與目前伺服器完全一致。

監控者自保（控制平面 L1）：
- serve 啟動時帶起背景巡檢執行緒（RuntimePoller，預設 60 秒一輪）：掃各專案的探針，原子寫入
  ~/.omnikit/cockpit/snapshot.json（運行態三軸）與自己的心跳 poller-heartbeat.json（給 scripts/cockpit.py watchdog-tick 看）。
- GET /api/runtime 經 Tailscale 也能看；POST /api/runtime/refresh 與 POST /api/projects/<id>/probes 跟其他寫入一樣只限本機。
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import (
    collector,
    devmap,
    memory_view,
    previews,
    probes,
    recommendations,
    reconciler,
    threads_gov,
)

SCRIPTS_DIR = collector.ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import omnikit_version

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAP_FILE = collector.ROOT / "engine" / "site" / "map.html"
MAX_BODY_BYTES = 128 * 1024  # 128 KB 支援匯入設定包，防畸形大封包
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def state_dir_id(state_dir: Path) -> str:
    """回傳狀態目錄正規化路徑的穩定短雜湊（16 位 hex），供健康探針辨識面板歸屬且不外洩本機路徑。"""
    norm = os.path.normcase(os.path.realpath(str(state_dir)))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
FORWARD_HEADERS = (
    "Tailscale-User-Login",
    "Tailscale-User-Name",
    "Tailscale-Headers-Info",
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "Forwarded",
)
TOKEN_HEADER = "X-OmniKit-Token"
HOSTS_ENV = "OMNIKIT_COCKPIT_HOSTS"
def _source_build(root: Path) -> str:
    """以實際載入版本的本機原始碼辨識常駐行程，亦支援無 .git 的安裝。"""
    digest = hashlib.sha256()
    for pattern in ("scripts/cockpit.py", "engine/cockpit/*.py", "engine/scripts/*.py"):
        for path in sorted(root.glob(pattern)):
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


SERVER_VERSION = f"{omnikit_version.OMNIKIT_VERSION}+{_source_build(collector.ROOT)}"
QUERY_IN_REQ_RE = re.compile(r'(\"[A-Z]+\s+[^\s?\"]+)\?[^\s\"]*(\s+HTTP/[^\"]+\")')

HABIT_CATALOG = [
    {"id": "anti-fake-done", "label": "防假完工（真跑實測＋瀏覽器 0 錯誤才准報完工）", "recommended": True},
    {"id": "no-verification", "label": "改完必須附上真實測試或執行輸出", "recommended": True},
    {"id": "guesses", "label": "不確定時先查證（程式碼／文件／上網），禁止瞎猜", "recommended": True},
    {"id": "too-long", "label": "回覆精簡扼要，能一句講完不寫長篇", "recommended": False},
    {"id": "scope-creep", "label": "嚴守需求邊界，不順手亂改無關程式碼", "recommended": True},
    {"id": "breaks-existing", "label": "修改前先確認呼叫端與既有測試不被改壞", "recommended": False},
    {"id": "manual-steps", "label": "能自動完成的步驟自己做完，別丟回給我手動跑", "recommended": True},
    {"id": "english-drift", "label": "全程維持指定語言，不夾雜英文段落或簡體詞", "recommended": False},
    {"id": "no-plan", "label": "跨多檔或需求模糊時，先列簡短步驟對焦再動手", "recommended": False},
]


def host_name(value: str | None) -> str:
    """Host 標頭去掉連接埠與結尾的點、轉小寫；IPv6 的中括號拿掉。"""
    v = str(value or "").strip().lower()
    if v.startswith("["):
        v = v[1:].split("]", 1)[0]
    elif v.count(":") == 1:
        v = v.split(":", 1)[0]
    return v.rstrip(".")


def _origin_matches_server(origin: str, server_port: int) -> bool:
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    if host_name(parsed.netloc) not in LOCAL_HOSTS:
        return False
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return port == server_port


def strip_log_query(text: str) -> str:
    """剝除 HTTP 請求紀錄列中的 ?query 參數，防止敏感參數落入日誌檔。"""
    return QUERY_IN_REQ_RE.sub(r"\1\2", text)


def _tailscale_exe() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    default = Path(os.environ.get("ProgramFiles") or "C:/Program Files") / "Tailscale" / "tailscale.exe"
    return str(default) if default.is_file() else None


def tailnet_hosts(
    environ: dict[str, str] | None = None,
    run: Callable[..., Any] = subprocess.run,
    exe: str | None = None,
) -> set[str]:
    """這台的 Tailscale MagicDNS 名稱：環境變數 OMNIKIT_COCKPIT_HOSTS（逗號分隔）加上 tailscale status --json 的
    Self.DNSName。沒裝 Tailscale、查不到或逾時都只回環境變數的（只剩本機名稱能進來）。"""
    environ = os.environ if environ is None else environ
    hosts = {host_name(h) for h in str(environ.get(HOSTS_ENV) or "").split(",") if h.strip()}
    exe = exe or _tailscale_exe()
    if exe:
        try:
            r = run(
                [exe, "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            name = (json.loads(r.stdout or "{}").get("Self") or {}).get("DNSName") if r.returncode == 0 else None
            if isinstance(name, str) and name.strip():
                hosts.add(host_name(name))
        except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
            pass
    return {h for h in hosts if h}


def _collect_tripwire_summary(state_dir: Path) -> dict[str, Any]:
    hits_file = state_dir / "harness" / "tripwire-hits.jsonl"
    if not hits_file.is_file():
        return {"recent_30d": 0, "blocked_30d": 0, "logged_30d": 0, "total": 0, "by_rule": {}, "recent_events": []}
    cutoff = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    by_rule: dict[str, int] = {}
    recent_30d = 0
    blocked_30d = 0
    logged_30d = 0
    total = 0
    events: list[dict[str, str]] = []
    try:
        lines = hits_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"recent_30d": 0, "blocked_30d": 0, "logged_30d": 0, "total": 0, "by_rule": {}, "recent_events": []}
    for ln in lines:
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        hook = str(d.get("hook") or "guard")
        rule = str(d.get("rule") or "unknown")
        ts = str(d.get("ts") or "")
        mode = str(d.get("mode") or d.get("action") or "block").lower()
        key = f"{hook}:{rule}"
        by_rule[key] = by_rule.get(key, 0) + 1
        total += 1
        if ts >= cutoff:
            recent_30d += 1
            if mode == "log":
                logged_30d += 1
            else:
                blocked_30d += 1
        events.append({
            "ts": ts,
            "hook": hook,
            "rule": rule,
            "agent": str(d.get("agent") or ""),
            "action": mode,
        })
    return {
        "recent_30d": recent_30d,
        "blocked_30d": blocked_30d,
        "logged_30d": logged_30d,
        "total": total,
        "by_rule": dict(sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))[:8]),
        "recent_events": list(reversed(events[-5:])),
    }


def _autostart_installed(state_dir: Path, appdata: Path | None = None) -> bool:
    if os.name == "nt":
        appdata = appdata or Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        lnk = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "OmniKit Cockpit 自動啟動.lnk"
        return lnk.is_file()
    return (state_dir / "cockpit" / "autostart-cockpit.ps1").is_file()


MIME_MAP = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """禁用 SO_REUSEADDR 並在 Windows 啟用 SO_EXCLUSIVEADDRUSE，根絕雙進程同綁 3780 的幽靈 403 問題（P0-1）。"""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class RuntimePoller(threading.Thread):
    """背景巡檢：每隔一段時間掃一輪探針，寫 snapshot.json 與自己的心跳。

    這條線自己也可能死掉或卡住，所以它每成功一輪才更新 poller-heartbeat.json：
    心跳過期由外面的看門狗（scripts/cockpit.py watchdog-tick）發現並重啟面板，前端也會因為 generated_at 不動而亮橫幅。
    """

    def __init__(self, app: CockpitApp, *, interval: float | None = None) -> None:
        super().__init__(name="omnikit-cockpit-poller", daemon=True)
        self.app = app
        self.interval = interval
        self._halt = threading.Event()
        self._next_review = 0.0
        self.rounds = 0
        self.errors = 0
        self.last_error: str | None = None
        self.last_ok_at: str | None = None

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        while not self._halt.is_set():
            started = time.monotonic()
            wait_s = self.interval or probes.DEFAULT_POLL_S
            try:
                runtime = self.app.poll_once()
                self.rounds += 1
                self.last_ok_at = runtime.get("generated_at")
                self.last_error = None
                wait_s = self.interval or float(runtime.get("poll_interval_s") or wait_s)
            except Exception as exc:  # noqa: BLE001  這一輪失敗就不寫心跳，下一輪再試；執行緒不能死
                self.errors += 1
                self.last_error = collector.sanitize(f"{type(exc).__name__}: {exc}", 200)
                sys.stderr.write(f"[cockpit-poller] 這一輪巡檢失敗：{traceback.format_exc()}\n")
            # 與運行態心跳分開，名冊失敗不可拖垮既有巡檢。
            if time.monotonic() >= self._next_review:
                self._next_review = time.monotonic() + 3600
                try:
                    self.app.review_tools(background=True)
                except Exception as exc:  # noqa: BLE001
                    sys.stderr.write(f"[cockpit] 工具週檢未完成，下輪重試（{type(exc).__name__}）\n")
            # 專案多或離線時，慢輪次也留出休息時間，避免連續重掃。
            self._halt.wait(max(0.2, wait_s / 4, wait_s - (time.monotonic() - started)))


class CockpitApp:
    """可注入 state_dir、home_dir、t3_runner、reconcile_runner 與 cache 的控制面板應用狀態。"""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        data_dir: Path | None = None,
        home_dir: Path | None = None,
        default_repo_root: Path | None = collector.ROOT,
        t3_runner: Callable[[Path], list[dict[str, Any]] | None] | None = None,
        reconcile_runner: Callable[..., dict[str, Any]] | None = None,
        cli_runner: Callable[..., tuple[int, str, str]] | None = None,
        cache_ttl: float = 15.0,
        allowed_hosts: set[str] | None = None,
        token: str | None = None,
        probe_system: probes.System | None = None,
        home_watch_popen: Callable[..., Any] | None = None,
        mem_env: dict[str, str] | None = None,
        notify_runner: Callable[[str], bool] | None = None,
        notify_poster: Callable[[str, bytes], bool] | None = None,
        notify_env: dict[str, str] | None = None,
    ):
        self.state_dir = state_dir if state_dir is not None else collector.default_state_dir()
        self.data_dir = data_dir if data_dir is not None else (collector.ROOT / "data")
        self._roster_fetch = recommendations.public_roster.download if home_dir is None else None
        self.home_dir = home_dir if home_dir is not None else Path.home()
        self.repo_root = self.data_dir.parent if (self.data_dir.parent / "engine").is_dir() else collector.ROOT
        self.default_repo_root = default_repo_root
        self.t3_runner = t3_runner
        self.cli_runner = cli_runner
        self.home_watch_popen = home_watch_popen
        self._mem_env = dict(mem_env) if mem_env is not None else None
        self.notify_runner = notify_runner
        self.notify_poster = notify_poster
        self._notify_env = dict(notify_env) if notify_env is not None else None
        self._last_home_watch: str | None = None
        self._last_snapshot_doc: dict[str, Any] | None = None
        self._doorbell_last: dict[str, Any] = {
            "channels": ["desktop", "telegram"],
            "last_sent_count": 0,
            "last_deduped_count": 0,
            "last_silenced": False,
            "last_error": None,
        }
        self.cache_ttl = cache_ttl
        found = tailnet_hosts() if allowed_hosts is None else allowed_hosts
        self.remote_hosts = {host_name(h) for h in found} - LOCAL_HOSTS
        self.token = token or secrets.token_urlsafe(32)
        self.preview_secret = previews.load_or_create_preview_secret(self.state_dir, fallback_token=self.token)
        self.instance = secrets.token_hex(8)
        self.version = SERVER_VERSION
        self._lock = threading.Lock()
        self._mutate_lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        # 只在這個面板程序保留上次完整結果，避免把本機工具名稱寫到週檢檔。
        self._last_advice: dict[str, dict[str, Any]] = {}
        self._preview_pack_cache: dict[tuple[str, str], tuple[float, Path, str, dict[str, Any]]] = {}
        # 運行態三軸：背景巡檢（start_runtime_poller，只有 serve 會開）或第一次有人來問時掃
        self.probe_system = probe_system or probes.System()
        self.wake = probes.WakeDetector()
        self.poller: RuntimePoller | None = None
        self._scan_lock = threading.Lock()
        self._overview_lock = threading.Lock()
        self._runtime: dict[str, Any] | None = None
        self._runtime_at = 0.0
        self._runtime_signature: tuple | None = None
        self._runtime_persisted = False
        self._overview_persisted = False
        self._snapshot_error: str | None = None
        self.reconciler = reconciler.ReconcileManager(
            state_dir=self.state_dir,
            on_done=lambda: self.invalidate("overview", "bootstrap"),
            runner=reconcile_runner,
        )

    def mem_env(self) -> dict[str, str]:
        """記憶頁用的環境變數（盲審／評測旗標照讀）；測試可注入。"""
        return dict(self._mem_env) if self._mem_env is not None else dict(os.environ)

    def invalidate(self, *keys: str) -> None:
        with self._lock:
            if not keys:
                self._cache.clear()
                self._preview_pack_cache.clear()
                self._overview_persisted = False
            else:
                for k in keys:
                    self._cache.pop(k, None)
                    if k in ("devmap", "overview"):
                        for ck in [c for c in self._cache if c.startswith("devmap:")]:
                            self._cache.pop(ck, None)
                if "overview" in keys:
                    self._overview_persisted = False
                if "overview" in keys or "previews" in keys:
                    self._preview_pack_cache.clear()

    def _is_isolated_home(self) -> bool:
        return os.path.normcase(str(self.home_dir.resolve())) != os.path.normcase(str(Path.home().resolve()))

    def startup_appdata(self) -> Path | None:
        """顯式注入的測試家目錄必須同時隔離 Startup 捷徑與工作排程。"""
        return self.home_dir / "AppData" / "Roaming" if self._is_isolated_home() else None

    def _scoped_which(self, name: str) -> str | None:
        iso = self._is_isolated_home()
        import scan as scan_mod  # type: ignore

        # 顯式隔離家目錄只能查自己的 Programs 退路，不可借用宿主 PATH。
        which = (lambda _: None) if iso else shutil.which
        return scan_mod.resolve_tool_path(name, which, self.home_dir, allow_host_localappdata=not iso)

    def _make_sync_env(self):
        import sync as sync_mod  # type: ignore

        if (
            self.cli_runner is None
            and self.home_dir == Path.home()
            and self.state_dir == collector.default_state_dir()
            and self.repo_root == collector.ROOT
        ):
            return sync_mod.real_env()
        import homes as homes_mod  # type: ignore

        # 拿掉 CLAUDE_CONFIG_DIR 等指向真設定資料夾的變數，不然隔離同步會寫回使用者真的設定
        iso_env = {**homes_mod.isolated_environ(self.home_dir), "OMNIKIT_STATE_DIR": str(self.state_dir)}
        return sync_mod.Env(
            home=self.home_dir,
            repo=self.repo_root,
            state=self.state_dir,
            which=self._scoped_which,
            runner=self.cli_runner,
            environ=iso_env,
        )

    # ---------- 運行態三軸 ----------

    @staticmethod
    def _signature(runtime: dict[str, Any]) -> tuple:
        """各服務三軸狀態的指紋：有變才讓總覽的快取失效（球權分流要跟著變），只是時間往前走不算變。"""
        return tuple(sorted(
            (pid, svc["id"], svc["level"], svc["alive"]["state"], svc["sync"]["state"], svc["fresh"]["state"], bool(svc.get("acknowledged")))
            for pid, proj in (runtime.get("projects") or {}).items() for svc in proj.get("services") or []
        ))

    def refresh_runtime(self, *, force: bool = False, tick: bool = False, persist: bool = True) -> dict[str, Any]:
        """掃一輪所有專案的探針，更新記憶體裡的運行態，並在非唯讀模式寫進 snapshot.json。

        tick 只有背景巡檢那條線傳 True（推進休眠喚醒偵測）；force 是使用者按「立即重掃」，連排程查詢的快取也不用；
        persist=False 供 Tailscale 遠端唯讀連線冷啟動查詢使用，確保遠端 GET 零磁碟寫入。
        """
        with self._scan_lock:
            cfg = collector.load_config(self.state_dir)
            interval = probes.poll_interval(cfg)
            wake_left = self.wake.tick(interval) if tick else self.wake.remaining()
            runtime = probes.scan_all(
                self.state_dir,
                cfg=cfg,
                home=self.home_dir,
                system=self.probe_system,
                wake_grace_remaining_s=wake_left,
                default_repo_root=self.default_repo_root,
                force=force,
            )
            runtime["poll_interval_s"] = interval
            runtime["last_wake_at"] = self.wake.last_wake_at
            signature = self._signature(runtime)
            with self._lock:
                if signature != self._runtime_signature:
                    self._cache.pop("overview", None)
                    self._overview_persisted = False
                self._runtime = runtime
                self._runtime_at = time.monotonic()
                self._runtime_signature = signature
                self._runtime_persisted = False
            if persist:
                try:
                    collector.write_snapshot(self.state_dir, runtime=runtime)
                    self._snapshot_error = None
                    with self._lock:
                        self._runtime_persisted = True
                except OSError as exc:
                    self._snapshot_error = collector.sanitize(exc, 200)
            return runtime

    def current_runtime(self, *, persist: bool = True) -> dict[str, Any]:
        """最新的運行態。有背景巡檢時直接用它掃好的（不替它遮掩卡住）；沒有（測試、還沒掃完第一輪）就當場掃。"""
        with self._lock:
            runtime, made, persisted = self._runtime, self._runtime_at, self._runtime_persisted
        polling = self.poller is not None and self.poller.is_alive()
        if runtime is None or (not polling and (time.monotonic() - made) >= self.cache_ttl):
            runtime = self.refresh_runtime(persist=persist)
        elif persist and not persisted:
            try:
                collector.write_snapshot(self.state_dir, runtime=runtime)
                self._snapshot_error = None
                with self._lock:
                    self._runtime_persisted = True
            except OSError as exc:
                self._snapshot_error = collector.sanitize(exc, 200)
        return runtime

    def _check_home_watch(self) -> str | None:
        """偵測新加入的 T3 Antigravity／Codex／Claude 實例，背景補接薄 plugin 與規則。

        隔離家目錄（測試）下未注入 home_watch_popen 一律跳過；測試端只應注入假的 popen 攔截呼叫，切勿傳真實 subprocess.Popen。
        """
        iso = self._is_isolated_home()
        if iso and self.home_watch_popen is None:
            return None
        try:
            import home_watch as hw  # type: ignore

            env = {} if iso else os.environ
            msg = hw.check(
                state=self.state_dir,
                home=self.home_dir,
                environ=env,
                popen=self.home_watch_popen or subprocess.Popen,
            )
            if msg:
                self._last_home_watch = collector.sanitize(msg, 200)
                self.invalidate("doctor", "accounts", "overview", "bootstrap")
            return msg
        except Exception:  # noqa: BLE001  自動補接失敗不得拖垮背景巡檢與心跳
            return None

    def _dispatch_doorbell(self, prev_snap: dict[str, Any] | None, curr_snap: dict[str, Any] | None) -> dict[str, Any] | None:
        """W3 出口 1：比對前後兩次快照跳變，於背景巡檢送出 24h 去重門鈴通知（失敗絕不阻斷心跳）。"""
        # 隔離測試家目錄：只開有注入替身的管道，也不讀宿主環境變數，防測試彈真桌面或用真憑證打外網。
        iso = self._is_isolated_home()
        if iso and self.notify_runner is None and self.notify_poster is None:
            return None
        try:
            import kit as kit_mod  # type: ignore
            import notify as notify_mod  # type: ignore

            srv_cfg = (kit_mod.load(self.state_dir).get("machine") or {}).get("server") or {}
            raw_ch = srv_cfg.get("doorbell_channels")
            channels = (
                notify_mod.normalize_channels(raw_ch)
                if isinstance(raw_ch, list)
                else list(notify_mod.DEFAULT_DOORBELL_CHANNELS)
            )
            if iso:
                channels = [c for c in channels if (self.notify_runner if c == "desktop" else self.notify_poster) is not None]
            port = int(srv_cfg.get("port") or 3780)
            if self._notify_env is not None:
                eff_env = dict(self._notify_env)
            else:
                eff_env = dict(self._mem_env or {}) if iso else self.mem_env()
            res = notify_mod.process_snapshot_doorbell(
                self.state_dir,
                prev_snap,
                curr_snap,
                channels=channels,
                dashboard_base=f"http://127.0.0.1:{port}",
                env=eff_env,
                runner=self.notify_runner,
                poster=self.notify_poster,
            )
            self._doorbell_last = {
                "channels": list(res.get("channels") or channels),
                "last_sent_count": int(res.get("sent") or 0),
                "last_deduped_count": int(res.get("deduped") or 0),
                "last_silenced": bool(res.get("silenced")),
                "last_error": None,
            }
            return res
        except Exception as exc:  # noqa: BLE001  門鈴推播失敗絕不得拖垮背景巡檢或阻斷心跳
            self._doorbell_last = {
                **self._doorbell_last,
                "last_error": collector.sanitize(exc, 200),
            }
            return None

    def poll_once(self) -> dict[str, Any]:
        """背景巡檢的一輪：掃描、發布完整 2.1 里程碑快照、觸發狀態跳變門鈴、補接新 T3 帳號，並更新自己的心跳。"""
        # 即使沒開網頁也要推進 W1 欄位與開發地圖快照；每輪只發布一份完整快照，失敗不續心跳。
        prev_snap: dict[str, Any] | None = None
        curr_snap: dict[str, Any] | None = None
        with self._overview_lock:
            prev_snap = self._last_snapshot_doc if self._last_snapshot_doc is not None else collector.read_snapshot(self.state_dir)
            runtime = self.refresh_runtime(tick=True, persist=False)
            data = collector.collect_overview(
                self.state_dir,
                default_repo_root=self.default_repo_root,
                t3_runner=self.t3_runner,
                runtime=runtime,
                home=self.home_dir,
                now=collector.parse_timestamp(runtime["generated_at"]),
                tag_budget_s=1.0,
            )
            self._publish_overview(data, runtime)
            curr_snap = collector.read_snapshot(self.state_dir)
            if curr_snap is not None:
                self._last_snapshot_doc = curr_snap
        self._dispatch_doorbell(prev_snap, curr_snap)
        self._check_home_watch()
        self._write_poller_heartbeat(runtime)
        return runtime

    def _publish_overview(self, data: dict[str, Any], runtime: dict[str, Any]) -> None:
        try:
            collector.write_snapshot(self.state_dir, data, runtime=runtime)
        except OSError as exc:
            self._snapshot_error = collector.sanitize(exc, 200)
            raise
        self._snapshot_error = None
        with self._lock:
            if self._runtime is runtime:
                self._runtime_persisted = self._overview_persisted = True
                self._cache["overview"] = (time.monotonic(), data)
            for ck in [c for c in self._cache if c.startswith("devmap:")]:
                self._cache.pop(ck, None)

    def poller_heartbeat_path(self) -> Path:
        return collector.cockpit_dir(self.state_dir) / "poller-heartbeat.json"

    def _write_poller_heartbeat(self, runtime: dict[str, Any]) -> None:
        interval = float(runtime.get("poll_interval_s") or probes.DEFAULT_POLL_S)
        extra: dict[str, Any] = {
            "host": socket.gethostname(),
            "build": self.version,
            "progress": {"items_out": int(runtime["summary"]["services"]), "errors_last_run": int(self.poller.errors if self.poller else 0)},
        }
        if self._last_home_watch:
            extra["last_home_watch"] = self._last_home_watch
        _state, started, _note = probes.stale_check.process_info(os.getpid())
        if started is not None:
            extra.update(pid=os.getpid(), pid_start_ts=started.isoformat(timespec="seconds"))
        probes.stale_check.write_self_heartbeat(
            self.poller_heartbeat_path(), datetime.now(UTC), interval, max(60.0, interval), [], name="cockpit-poller", extra=extra,
        )

    def start_runtime_poller(self, *, interval: float | None = None) -> RuntimePoller:
        if self.poller is None or not self.poller.is_alive():
            self.poller = RuntimePoller(self, interval=interval)
            self.poller.start()
        return self.poller

    def stop_runtime_poller(self) -> None:
        if self.poller is not None:
            self.poller.stop()

    def configure_poller(self, enabled: bool) -> None:
        """持久化巡檢偏好，讓當前服務與 watchdog 同步切換，避免重複啟動。"""
        import kit

        with self._mutate_lock:
            if self.poller and self.poller._halt.is_set() and self.poller.is_alive():
                raise ValueError("上一輪巡檢正在結束，請稍後再試")
            path = collector.cockpit_dir(self.state_dir) / "server.json"
            info = json.loads(collector.read_utf8(path)) if path.is_file() else {}
            if info and info.get("instance") != self.instance:
                raise ValueError("控制台已更換，請重新載入")
            kit.patch(self.state_dir, machine_patch={"server": {"runtime_poller": enabled}}, mirror_profile=False)
            if info:
                info["poller"] = enabled
                collector.write_utf8_atomic(path, json.dumps(info, ensure_ascii=False, indent=2) + "\n")
            if enabled:
                self.start_runtime_poller()
            else:
                self.stop_runtime_poller()
                if self.poller:
                    self.poller.join(timeout=1)
            self.invalidate("bootstrap")

    def poller_status(self) -> dict[str, Any]:
        """監控者自己的狀態：背景巡檢有沒有在跑、它的心跳由 stale_check 判定是不是新鮮。"""
        out: dict[str, Any] = {
            "running": bool(self.poller and self.poller.is_alive() and not self.poller._halt.is_set()),
            "stopping": bool(self.poller and self.poller.is_alive() and self.poller._halt.is_set()),
            "rounds": self.poller.rounds if self.poller else 0,
            "errors": self.poller.errors if self.poller else 0,
            "last_error": self.poller.last_error if self.poller else None,
            "snapshot_error": self._snapshot_error,
            "heartbeat": None,
            "doorbell": dict(self._doorbell_last),
        }
        path = self.poller_heartbeat_path()
        if path.is_file():
            res = probes.stale_check.check_file(path, datetime.now(UTC), {})
            top = next((msg for lvl, msg in res["reasons"] if lvl == res["verdict"]), "") or next((m for _l, m in res["reasons"]), "")
            out["heartbeat"] = {
                "verdict": res["verdict"],
                "last_success_ts": (res.get("facts") or {}).get("last_success_ts"),
                "reason": collector.sanitize(top, 200),
            }
        return out

    def watchdog_status(self) -> dict[str, Any]:
        """看門狗（工作排程器每 10 分鐘跑一次 watchdog-tick）留下的紀錄；沒裝或還沒跑過就是空的。"""
        base = collector.cockpit_dir(self.state_dir)
        out: dict[str, Any] = {"installed": False, "task_name": None, "last_tick_at": None, "last_action": None,
                               "restarts_last_hour": 0, "breaker_open": False}
        for name, keys in (("watchdog-task.json", ("task_name", "installed_at")),
                           ("watchdog-state.json", ("last_tick_at", "last_action", "last_reason", "breaker_open", "last_restart_at"))):
            try:
                doc = json.loads(collector.read_utf8(base / name)) if (base / name).is_file() else None
            except (OSError, ValueError):
                doc = None
            if not isinstance(doc, dict):
                continue
            if name == "watchdog-task.json":
                out["installed"] = True
            for key in keys:
                if key in doc:
                    out[key] = doc[key]
            if name == "watchdog-state.json":
                cutoff = datetime.now(UTC) - timedelta(hours=1)
                stamps = [collector.parse_timestamp(str(t)) for t in doc.get("restarts") or [] if isinstance(t, str)]
                out["restarts_last_hour"] = sum(1 for t in stamps if t is not None and t >= cutoff)
        return out

    def runtime_payload(self, *, read_only: bool = False) -> dict[str, Any]:
        # server_time：前端拿它當時間基準判斷快照有沒有過期，手機時鐘不準也不會誤報
        return {
            **self.current_runtime(persist=not read_only),
            "poller": self.poller_status(),
            "watchdog": self.watchdog_status(),
            "server_time": datetime.now(UTC).isoformat(timespec="seconds"),
        }

    def _project_entry(self, project_id: str) -> tuple[str, Path | None]:
        pid = collector.validate_project_id(project_id)
        cfg = collector.load_config(self.state_dir)
        for entry in collector.discover_projects(self.state_dir, cfg, default_repo_root=self.default_repo_root):
            if str(entry["id"]).lower() == pid.lower():
                root = Path(str(entry["path"])) if entry.get("path") else None
                return str(entry["id"]), root if root is not None and root.is_dir() else None
        raise FileNotFoundError(f"找不到專案：{pid}")

    def describe_probes(self, project_id: str) -> dict[str, Any]:
        pid, root = self._project_entry(project_id)
        return probes.describe_layers(self.state_dir, pid, root)

    def update_probes(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """改某個專案的個人疊層探針設定（只寫 ~/.omnikit/cockpit/config.json），改完馬上重掃一輪。"""
        pid, root = self._project_entry(project_id)
        with self._mutate_lock:
            res = probes.apply_probe_op(self.state_dir, pid, body, project_root=root, home=self.home_dir)
        runtime = self.refresh_runtime(force=True)
        self.invalidate("overview")
        by_id = {str(k).lower(): v for k, v in runtime["projects"].items()}
        return {**res, "layers": probes.describe_layers(self.state_dir, pid, root), "runtime": by_id.get(pid.lower())}

    def get_overview(self, *, force_sync: bool = False, read_only: bool = False) -> dict[str, Any]:
        with self._overview_lock:
            return self._get_overview(force_sync=force_sync, read_only=read_only)

    def _get_overview(self, *, force_sync: bool, read_only: bool, require_write: bool = False) -> dict[str, Any]:
        if read_only:
            force_sync = False
        now_m = time.monotonic()
        data = None
        need_persist_cached = False
        if not force_sync:
            with self._lock:
                cached = self._cache.get("overview")
                if cached and (now_m - cached[0]) < self.cache_ttl:
                    data = cached[1]
                    need_persist_cached = (not read_only) and (not self._overview_persisted)
        if data is not None and not need_persist_cached:
            return {**data, "reconcile": self.reconciler.snapshot()}
        runtime = self.current_runtime(persist=False)
        if data is None:
            data = collector.collect_overview(
                self.state_dir,
                sync=force_sync,
                default_repo_root=self.default_repo_root,
                t3_runner=self.t3_runner,
                runtime=runtime,
                home=self.home_dir,
            )
        if read_only:
            with self._lock:
                self._cache["overview"] = (time.monotonic(), data)
                self._overview_persisted = False
        else:
            try:
                self._publish_overview(data, runtime)
            except OSError:
                if require_write:
                    raise
        return {**data, "reconcile": self.reconciler.snapshot()}

    def get_snapshot(self) -> dict[str, Any]:
        """唯讀讀取磁碟 ~/.omnikit/cockpit/snapshot.json（零重算，保留原始 contract_version 與 b2 狀態）。"""
        snap_path = collector.cockpit_dir(self.state_dir) / "snapshot.json"
        if not snap_path.is_file():
            return {
                "exists": False,
                "corrupted": False,
                "schema_version": None,
                "contract_version": None,
                "writer": None,
                "b2": None,
            }
        doc = collector.read_snapshot(self.state_dir)
        if not doc:
            return {
                "exists": True,
                "corrupted": True,
                "schema_version": None,
                "contract_version": None,
                "writer": None,
                "b2": None,
            }
        return {**doc, "exists": True, "corrupted": False}

    def refresh_snapshot(self) -> dict[str, Any]:
        """強制透過既有採集器重寫一次 snapshot.json 並回讀磁碟快照。"""
        with self._overview_lock:
            self.invalidate("overview")
            self._get_overview(force_sync=False, read_only=False, require_write=True)
            return self.get_snapshot()

    def get_devmap(
        self,
        *,
        project_id: str | None = None,
        read_only: bool = False,
        refresh: bool = False,
        scan_worktrees: bool = True,
        include_breadth: bool = True,
    ) -> dict[str, Any]:
        """純唯讀輸出開發地圖投影（直接調用 devmap.py，絕不寫磁碟、嚴守盲審隔離與遠端唯讀）。"""
        pid_clean = collector.validate_project_id(project_id) if project_id else None
        if read_only:
            refresh = False
        ckey = f"devmap:{(pid_clean or '').casefold()}:wt={int(scan_worktrees)}:br={int(include_breadth)}"
        now_m = time.monotonic()
        if not refresh and self.cache_ttl > 0:
            with self._lock:
                cached = self._cache.get(ckey)
                if cached and (now_m - cached[0]) < max(20.0, self.cache_ttl):
                    return {**cached[1], "read_only": read_only}

        snap: dict[str, Any] | None = None
        snap_source = "live"
        if not refresh:
            disk_snap = collector.read_snapshot(self.state_dir)
            if isinstance(disk_snap, dict) and isinstance(disk_snap.get("projects"), list) and disk_snap["projects"]:
                snap = disk_snap
                snap_source = "disk"
        if snap is None:
            # 純記憶體組裝快照，絕不寫入 snapshot.json，確保 GET /api/devmap 100% 零磁碟寫入
            snap = collector.collect_overview(
                self.state_dir,
                sync=False,
                default_repo_root=self.default_repo_root,
                t3_runner=self.t3_runner,
                home=self.home_dir,
            )

        data = devmap.build_devmap(
            snap,
            state_dir=self.state_dir,
            env=self.mem_env(),
            home=self.home_dir,
            project_filter=pid_clean,
            scan_worktrees=scan_worktrees,
            include_breadth=include_breadth,
        )
        if pid_clean and not data["projects"]:
            raise FileNotFoundError(f"找不到專案：{pid_clean}")

        data["snapshot_source"] = snap_source
        data["snapshot_generated_at"] = str(snap.get("generated_at") or "") or None
        if self.cache_ttl > 0:
            with self._lock:
                self._cache[ckey] = (time.monotonic(), data)
        return {**data, "read_only": read_only}

    def apply_devmap_action(self, body: dict[str, Any]) -> dict[str, Any]:
        """本機開發地圖極小寫入動作（擱置寫回 inbox considered；駁回 AI 草稿寫回 devmap-branches.jsonl）。"""
        import inbox as inbox_mod  # type: ignore
        import mem as mem_mod  # type: ignore
        import mem_notes as mem_notes_mod  # type: ignore
        import omnikit_mem as omnikit_mem_mod  # type: ignore

        env = self.mem_env()
        if mem_notes_mod.isolated(env):
            raise memory_view.MemoryDenied("目前處於盲審／記憶隔離模式，禁止寫入開發地圖紀錄")

        for field in ("project_id", "action", "text", "reason", "revisit_when", "branch_id"):
            val = body.get(field)
            if val is not None and not isinstance(val, str):
                raise ValueError(f"{field} 欄位必須是字串")

        raw_pid = str(body.get("project_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        if action not in ("defer", "reject"):
            raise ValueError("action 僅支援 defer 或 reject")

        pid = collector.validate_project_id(raw_pid)
        # 確認為已知專案（已登記或存在狀態目錄），防任意建立目錄
        cfg = collector.load_config(self.state_dir)
        known = collector.discover_projects(self.state_dir, cfg, default_repo_root=self.default_repo_root)
        matched_entry = next((e for e in known if str(e.get("id") or "").casefold() == pid.casefold()), None)
        status_root = (self.state_dir / "status").resolve()
        proj_status_dir = (self.state_dir / "status" / (str(matched_entry["id"]) if matched_entry else pid)).resolve()
        if status_root not in proj_status_dir.parents:
            raise ValueError("不合法的專案路徑")
        if matched_entry is None and not proj_status_dir.is_dir():
            raise FileNotFoundError(f"找不到專案：{pid}")

        canon_pid = str(matched_entry["id"]) if matched_entry else pid
        proj_path = str((matched_entry or {}).get("path") or "").strip()
        if proj_path and omnikit_mem_mod.isolation_reason(proj_path, state_dir=self.state_dir, env=env, home=self.home_dir):
            raise memory_view.MemoryDenied("該專案位於記憶隔離區，禁止寫入開發地圖紀錄")

        text = str(body.get("text") or "").strip()
        reason = str(body.get("reason") or "").strip()
        revisit = str(body.get("revisit_when") or "").strip() or "待下次檢視"
        branch_id = str(body.get("branch_id") or "").strip()

        if action == "reject" and branch_id:
            existing = devmap.load_ai_branches(self.state_dir, canon_pid, env=env)
            target = next((b for b in existing if b["id"] == branch_id), None)
            if target is None:
                raise FileNotFoundError(f"找不到 AI 草稿分支：{branch_id}")
            bfile = self.state_dir / "status" / canon_pid / "devmap-branches.jsonl"
            if bfile.is_symlink() or status_root not in bfile.resolve().parents:
                raise ValueError("不合法的分支草稿路徑")
            record = {
                "id": target["id"],
                "title": target["title"],
                "why": mem_mod.redact(reason or target.get("why") or "使用者已駁回", state_dir=self.state_dir, env=env)[:180],
                "kind": target["kind"],
                "depends_on": target.get("depends_on") or [],
                "state": "rejected",
                "created_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            }
            with self._mutate_lock:
                bfile.parent.mkdir(parents=True, exist_ok=True)
                with bfile.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.invalidate("devmap")
            return {"ok": True, "action": "reject", "project_id": canon_pid, "branch_id": target["id"], "state": "rejected"}

        if not text:
            raise ValueError("缺少項目描述（text）")
        if len(text) > 200:
            text = text[:199].rstrip() + "…"
        note_reason = reason or ("使用者於開發地圖標記不要" if action == "reject" else "於開發地圖暫時擱置")
        if action == "reject" and not note_reason.startswith("已駁回"):
            note_reason = f"已駁回：{note_reason}"
        with self._mutate_lock:
            res = inbox_mod.record_considered(
                self.state_dir,
                canon_pid,
                [{"text": text, "reason": note_reason, "revisit_when": revisit}],
                provider="cockpit",
                session_id="devmap-ui",
                env=env,
            )
        if not res.get("ok"):
            raise ValueError(str(res.get("error") or "寫入擱置紀錄失敗"))
        self.invalidate("devmap")
        return {
            "ok": True,
            "action": action,
            "project_id": canon_pid,
            "added": int(res.get("added") or 0),
        }

    def get_tools(self, *, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if not force:
            with self._lock:
                cached = self._cache.get("tools")
                if cached and (now_m - cached[0]) < max(30.0, self.cache_ttl):
                    return cached[1]
        data = collector.collect_tools_overlay(self.state_dir, data_dir=self.data_dir)
        with self._lock:
            self._cache["tools"] = (time.monotonic(), data)
        return data

    def get_accounts(self, *, refresh_agy: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if not refresh_agy:
            with self._lock:
                cached = self._cache.get("accounts")
                if cached and (now_m - cached[0]) < max(20.0, self.cache_ttl):
                    return cached[1]
        data = collector.collect_accounts(self.state_dir, refresh_agy=refresh_agy, home=self.home_dir)
        with self._lock:
            self._cache["accounts"] = (time.monotonic(), data)
        return data

    def review_tools(self, *, project=None, background=False, compare_id=None):
        import mem_notes

        if mem_notes.isolated(self.mem_env()):
            if background:
                return None
            raise memory_view.MemoryDenied("隔離模式暫停個人化推薦")
        if project is not None and not isinstance(project, str):
            raise ValueError("專案代號必須是字串")
        return recommendations.review(self.home_dir, self.state_dir, self.data_dir, self._scoped_which,
                                      project=project, background=background, include_gui=True,
                                      last_good=self._last_advice, fetch=self._roster_fetch, compare_id=compare_id)

    def _trial_projects(self):
        return [path for _, path in recommendations._projects(self.home_dir, self.state_dir).values()]

    def panel_advice(self, body):
        import skill_trials
        import tool_priorities

        result = dict(self.review_tools(project=body.get("project")))
        import yaml

        policy = None if self.data_dir == collector.ROOT / "data" else self.data_dir / "tool-purposes.yaml"
        try:
            priorities = tool_priorities.inspect_tools(self.home_dir, consent=body.get("count_calls") is True,
                                                       policy_path=policy)
        except (yaml.YAMLError, ValueError, OSError, AttributeError, TypeError, KeyError, IndexError, RecursionError):
            result.update(partial=True, warning="工具用途資料無法讀取，僅顯示名冊建議，暫不建議停用。")
            result["rows"] = [r for r in result["rows"] if r["action"] != "disable" and "建議停用" not in r["reason"]]
            result["changes"] = []
            return result
        priorities["trials"] = skill_trials.listing(self.home_dir, self.state_dir, projects=self._trial_projects())
        result["priorities"] = priorities
        # Keep catalog trials and undo controls separate from local suite decisions.
        local = {r["id"] for r in priorities["sets"]}
        controls = {r["name"]: r for r in result["rows"]}
        for suite in priorities["sets"]:
            row = controls.get(suite["id"])
            if not row or result["partial"] or priorities["partial"]:
                continue
            if suite["action"] == tool_priorities.COMPARE and (row.get("unrated") or row["action"] == "compare"):
                suite["compare_id"] = row["id"]
            # Manual catalog control is independent of negative usage evidence.
            if row.get("toggle") == "disable":
                suite["catalog_reason"] = row["reason"]
                suite["can_disable"] = True
        for key in ("rows", "registered"):
            result[key] = [r for r in result.get(key, [])
                           if r.get("toggle") == "undo" or
                           (r["action"] not in ("disable", "inactive", "cached")
                            and r["id"] not in local and not r["id"].startswith("local/"))]
        result["changes"] = [c for c in result["changes"] if "建議停用" not in c]
        return result

    def panel_action(self, body):
        if str(body.get("op")).startswith("trial-"):
            import mem_notes
            import skill_trials

            if mem_notes.isolated(self.mem_env()):
                raise memory_view.MemoryDenied("隔離模式暫停試停操作")
            return skill_trials.change(self.home_dir, self.state_dir, body.get("id"), body["op"][6:],
                                       projects=self._trial_projects())

        if body.get("op") == "disable":
            if body.get("intent") != "catalog":
                raise ValueError("請確認名冊依據後手動停用。")
            report = self.panel_advice({"project": body.get("project")}).get("priorities", {})
            if not any(r["id"] == body.get("id") and r.get("can_disable") for r in report.get("sets", [])):
                raise ValueError("停用依據已更動，請重新檢查。")
        return self.advice_action(body)

    def advice_action(self, body):
        import kit

        op, tid, project = body.get("op"), body.get("id"), body.get("project")
        if op == "updates":
            import mem_notes

            if mem_notes.isolated(self.mem_env()):
                raise memory_view.MemoryDenied("隔離模式暫停個人化推薦")
            recommendations.public_roster.set_enabled(self.state_dir, body.get("enabled"))
            return {"ok": True}
        if not isinstance(tid, str) or op not in ("compare", "disable", "undo"):
            raise ValueError("請指定有效操作")
        result = self.review_tools(project=project, compare_id=tid if op == "compare" else None)
        if result["partial"]:
            raise ValueError("盤點不完整，請先重新檢查。")
        if op == "compare":
            return {"comparison": result["comparison"]}
        if not any(row["id"] == tid and row.get("toggle") == op for row in result["rows"]):
            raise ValueError("建議已變更，請重新檢查。")
        return kit.apply_tool_toggle(tid, "disabled" if op == "disable" else "undo",
                                     state=self.state_dir, home=self.home_dir, advice_only=True)

    def get_bootstrap(self, *, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if not force:
            with self._lock:
                cached = self._cache.get("bootstrap")
                if cached and (now_m - cached[0]) < max(10.0, self.cache_ttl):
                    return cached[1]

        import kit as kit_mod  # type: ignore
        import profiles as profiles_mod  # type: ignore
        import scan as scan_mod  # type: ignore
        import status as status_mod  # type: ignore

        candidates = collector.scan_candidate_projects(self.home_dir, self.state_dir)
        cfg = collector.load_config(self.state_dir)
        sample_project_dir: Path | None = None
        if cfg.get("projects"):
            first_p = cfg["projects"][0]
            if isinstance(first_p, dict) and first_p.get("path"):
                sample_project_dir = Path(str(first_p["path"]))
        elif candidates:
            sample_project_dir = Path(candidates[0]["path"])

        sample_files = scan_mod.project_names(sample_project_dir) if sample_project_dir and sample_project_dir.is_dir() else []
        if not hasattr(self, "_git_user_cache"):
            if self._is_isolated_home():
                self._git_user_cache = None
            else:
                _, g_out, _ = collector._run_cmd(["git", "config", "--global", "user.name"], timeout=3)
                self._git_user_cache = g_out.strip() or None
        # 控制面板首頁只需快速檢查 PATH 是否存在，不逐一啟動 pwsh/node/gh --version 子行程，根除冷啟動 Windows 15s 逾時
        scan_res = scan_mod.scan(
            self.home_dir,
            self.data_dir,
            self.state_dir,
            which=self._scoped_which,
            run=lambda _path, *_a: ("", None),
            git_name=self._git_user_cache,
            project=sample_project_dir,
        )
        supported_agents = [a for a in (scan_res.get("agents") or []) if a.get("omnikit_supported")]
        installed_agent_ids = [str(a["id"]) for a in supported_agents if a.get("found")]
        catalog = kit_mod.build_workbench_catalog(self.state_dir, self.data_dir, project_files=sample_files,
                                                  available_agents=set(installed_agent_ids))
        drifts = kit_mod.detect_drift(self.state_dir, self.home_dir)
        active_prof = catalog["active_profile"]
        prof_dir = profiles_mod.folder(self.data_dir, self.state_dir, active_prof)
        prev_answers = profiles_mod.answers(self.data_dir, self.state_dir, active_prof)
        is_handwritten = bool(
            active_prof != "default"
            and prof_dir is not None
            and (not (prof_dir / "answers.json").is_file() or (self.data_dir / "profiles" / active_prof / "AGENTS.md").is_file())
        )
        status_mode = status_mod.detect_mode(status_mod.status_dir(self.state_dir))
        tripwire = _collect_tripwire_summary(self.state_dir)

        codex_only = installed_agent_ids == ["codex"]
        ok_prefix = "$ok" if codex_only else "/ok"
        ok_agent_label = "Codex" if codex_only else "三端通用（Codex 輸入 $ok）"
        shortcuts = [
            {
                "agent": ok_agent_label,
                "cmd": f"{ok_prefix} 面板",
                "desc": f"隨時一鍵開啟本機控制面板網頁（直接輸入 {ok_prefix} 或 {ok_prefix[0]}omnikit 看全部功能選單）",
            },
            {
                "agent": ok_agent_label,
                "cmd": f"{ok_prefix} 驗收",
                "desc": "防假完工實體驗收：自動檢查斷線參考、假綠燈跳過測試，並真開服務與瀏覽器確認 0 錯誤",
            },
            {
                "agent": ok_agent_label,
                "cmd": f"{ok_prefix[0]}ambitious",
                "desc": "卡關或大題目，從四個角度調研，推薦解法並附依據；接 audit 替專案做四維度唯讀體檢",
            },
            {
                "agent": "Claude / Codex / AGY",
                "cmd": "/plan（AGY 亦可用 /grill-me）",
                "desc": "動手寫程式前先互動釐清需求邊界與實作計畫，避免做白工",
            },
        ]
        if "claude-code" in installed_agent_ids:
            shortcuts.insert(
                3,
                {
                    "agent": "Claude Code",
                    "cmd": "/claude-automation-recommender",
                    "desc": "依目前程式碼倉庫結構，自動推薦適合的 hooks、subagents 與自動化流程（claude-code-setup）",
                },
            )
        data = {
            "version": self.version,
            "active_profile": active_prof,
            "is_handwritten_profile": is_handwritten,
            "onboarding_completed": catalog["onboarding_completed"],
            "rev": catalog["rev"],
            "done_check": catalog["done_check"],
            "ok_prefix": ok_prefix,
            "installed_agents": installed_agent_ids,
            "suggested_profile": scan_res.get("suggested_profile") or "personal",
            "previous_answers": prev_answers or {
                "language": "zh-TW",
                "verbosity": "concise",
                "autonomy": "balanced",
                "domains": [d["id"] for d in (scan_res.get("omnikit", {}).get("domains") or []) if d.get("suggested")] or ["software-dev"],
                "pains": [h["id"] for h in HABIT_CATALOG if h["recommended"]],
                "evaluate_tools": False,
            },
            "habits_catalog": HABIT_CATALOG,
            "domains": scan_res.get("omnikit", {}).get("domains") or [],
            "agents": supported_agents,
            "cli_tools": scan_res.get("tools") or {},
            "workbench": catalog,
            "drifts": drifts,
            "candidate_projects": candidates,
            "registered_projects_count": len(cfg.get("projects") or []),
            "status_repo": status_mode,
            "tripwire": tripwire,
            "autostart_enabled": _autostart_installed(self.state_dir, self.startup_appdata()),
            "cli_shortcuts": shortcuts,
        }
        with self._lock:
            self._cache["bootstrap"] = (time.monotonic(), data)
        return data

    def preview_kit(self, body: dict[str, Any]) -> dict[str, Any]:
        import kit as kit_mod  # type: ignore

        cur_cat = kit_mod.build_workbench_catalog(self.state_dir, self.data_dir)
        tools_in = body.get("tools")
        if isinstance(tools_in, dict):
            enabled_ids = [tid for tid, tier in tools_in.items() if tier in ("resident", "on_demand")]
        elif isinstance(tools_in, list):
            enabled_ids = [str(tid) for tid in tools_in]
        else:
            enabled_ids = [it["id"] for it in cur_cat["items"] if it["enabled"]]
        budget = kit_mod.compute_context_budget(enabled_ids)
        cur_enabled = {it["id"] for it in cur_cat["items"] if it["enabled"]}
        new_enabled = set(enabled_ids)
        return {
            "ok": True,
            "budget": budget,
            "added_tools": sorted(new_enabled - cur_enabled),
            "removed_tools": sorted(cur_enabled - new_enabled),
            "enabled_count": len(new_enabled),
        }

    def apply_kit(self, body: dict[str, Any]) -> dict[str, Any]:
        import kit as kit_mod  # type: ignore
        import profile_new as pnew_mod  # type: ignore
        import profiles as profiles_mod  # type: ignore
        import status as status_mod  # type: ignore
        import sync as sync_mod  # type: ignore

        kdoc = kit_mod.load(self.state_dir)
        cur_profile = str(kdoc.get("active_profile") or "default")
        expected_rev = body.get("expected_rev")
        if expected_rev is not None:
            expected_rev = int(expected_rev)
            cur_rev = int(kdoc.get("rev") or 0)
            if expected_rev != cur_rev:
                raise kit_mod.RevConflictError(
                    f"設定已被其他視窗或指令更新（目前 rev={cur_rev}，送出 rev={expected_rev}），請重新整理後再套用"
                )

        answers_in = body.get("answers")
        target_profile = str(body.get("profile_name") or cur_profile).strip() or cur_profile
        profile_notes: list[str] = []

        if isinstance(answers_in, dict) and answers_in:
            req_name = str(answers_in.get("name") or target_profile).strip().lower()
            if not req_name or req_name == "default":
                req_name = "personal"
            prof_dir = profiles_mod.folder(self.data_dir, self.state_dir, req_name)
            in_repo_handwritten = (self.data_dir / "profiles" / req_name / "AGENTS.md").is_file()
            local_handwritten = bool(prof_dir and prof_dir.exists() and not (prof_dir / "answers.json").is_file())
            if in_repo_handwritten or local_handwritten:
                target_profile = req_name
                profile_notes.append(f"目前使用手寫規則檔「{req_name}」，保留原 AGENTS.md 不覆蓋；工作台與護欄設定已更新。")
            else:
                existing_ans = profiles_mod.answers(self.data_dir, self.state_dir, req_name) or {}
                eval_flag = (
                    bool(answers_in["evaluate_tools"])
                    if "evaluate_tools" in answers_in and answers_in["evaluate_tools"] is not None
                    else bool(existing_ans.get("evaluate_tools", False))
                )
                payload = {
                    "name": req_name,
                    "language": str(answers_in.get("language") or existing_ans.get("language") or "zh-TW"),
                    "verbosity": str(answers_in.get("verbosity") or existing_ans.get("verbosity") or "concise"),
                    "autonomy": str(answers_in.get("autonomy") or existing_ans.get("autonomy") or "balanced"),
                    "domains": list(answers_in.get("domains") or existing_ans.get("domains") or ["software-dev"]),
                    "pains": list(answers_in.get("pains") if "pains" in answers_in else (existing_ans.get("pains") or ["anti-fake-done", "no-verification"])),
                    "evaluate_tools": eval_flag,
                }
                if payload["verbosity"] == "detailed" and "too-long" in payload["pains"]:
                    payload["pains"] = [p for p in payload["pains"] if p != "too-long"]
                bg_val = answers_in.get("background") if "background" in answers_in else existing_ans.get("background")
                if bg_val:
                    payload["background"] = str(bg_val).strip()
                if payload["evaluate_tools"]:
                    has_explicit_projs = "projects" in answers_in
                    projs = answers_in.get("projects") if has_explicit_projs else existing_ans.get("projects")
                    is_legacy_placeholder = (
                        not has_explicit_projs
                        and isinstance(projs, dict)
                        and str(projs.get("main") or "").strip() == "我的主要專案"
                        and str(projs.get("frontend") or "").strip() in ("", "前端介面")
                    )
                    if isinstance(projs, dict) and projs.get("main") and not is_legacy_placeholder:
                        payload["projects"] = projs

                with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
                    json.dump(payload, tf, ensure_ascii=False)
                    tmp_ans = Path(tf.name)
                buf = io.StringIO()
                try:
                    with self._mutate_lock, contextlib.redirect_stdout(buf):
                        rc = pnew_mod.run(tmp_ans, self.data_dir, state=self.state_dir, write=True, apply=False, force=True)
                finally:
                    tmp_ans.unlink(missing_ok=True)
                if rc != 0:
                    raise ValueError(buf.getvalue().strip() or "個人規則產生失敗")
                target_profile = req_name
                profile_notes.append(f"已更新個人設定檔「{target_profile}」")

        prev_cat = kit_mod.build_workbench_catalog(self.state_dir, self.data_dir)
        prev_tiers = {it["id"]: it["tier"] for it in prev_cat["items"]}
        first_onboarding = not bool(kdoc.get("onboarding_completed"))

        tools_patch: dict[str, dict[str, str]] = {}
        changed_toggles: dict[str, str] = {}
        tools_in = body.get("tools")
        if isinstance(tools_in, dict):
            for tid, tier in tools_in.items():
                st = str(tier)
                if st in ("resident", "on_demand", "disabled"):
                    tools_patch[str(tid)] = {"tier": st}
                    if prev_tiers.get(str(tid)) != st or (first_onboarding and st != "disabled"):
                        changed_toggles[str(tid)] = st
        elif isinstance(tools_in, list):
            wanted_set = {str(x) for x in tools_in}
            for item in prev_cat["items"]:
                tid = item["id"]
                st = "resident" if tid in wanted_set else "disabled"
                tools_patch[tid] = {"tier": st}
                if prev_tiers.get(tid) != st or (first_onboarding and st != "disabled"):
                    changed_toggles[tid] = st

        warnings: list[str] = []
        for tid in list(tools_patch.keys()):
            st = tools_patch[tid]["tier"]
            req_env = kit_mod.NEEDS_API_KEY.get(tid)
            if st != "disabled" and req_env and not os.environ.get(req_env, "").strip():
                tools_patch[tid] = {"tier": "disabled"}
                if prev_tiers.get(tid) in ("disabled", None):
                    changed_toggles.pop(tid, None)
                else:
                    changed_toggles[tid] = "disabled"
                warnings.append(f"尚未設定環境變數 {req_env}，{tid} 維持停用狀態")

        prof_patch: dict[str, Any] = {}
        if tools_patch:
            prof_patch["tools"] = tools_patch
        if body.get("done_check") in ("block", "log", "off"):
            prof_patch["done_check"] = str(body["done_check"])
        if isinstance(body.get("preset"), list):
            prof_patch["preset"] = [str(x) for x in body["preset"]]

        updated_doc = kit_mod.patch(
            self.state_dir,
            active_profile=target_profile,
            onboarding_completed=True,
            profile_patch=prof_patch or None,
            expected_rev=expected_rev,
        )

        actions: list[str] = list(profile_notes)
        for tid, st in changed_toggles.items():
            try:
                res_t = kit_mod.apply_tool_toggle(
                    tid,
                    st,
                    state=self.state_dir,
                    home=self.home_dir,
                    repo_root=self.repo_root,
                    runner=self.cli_runner,
                )
                actions.extend(res_t.get("actions") or [])
                warnings.extend(res_t.get("warnings") or [])
                if res_t.get("deferred") and res_t.get("message"):
                    warnings.append(str(res_t["message"]))
            except FileNotFoundError:
                continue

        # 同步三家 Agent 規則、skills、hooks、MCP（保護已標記 adopted / snoozed 的外部手改規則）
        env = self._make_sync_env()
        detected_agents = sync_mod.detect_agents(env)
        is_iso = os.path.normcase(str(self.home_dir.resolve())) != os.path.normcase(str(Path.home().resolve()))
        if detected_agents or (self.state_dir / "config.json").is_file():
            try:
                buf_s = io.StringIO()
                with self._mutate_lock, contextlib.redirect_stdout(buf_s), contextlib.redirect_stderr(buf_s):
                    sync_mod.run_sync(
                        env,
                        profile=target_profile,
                        dev=True if (is_iso and self.cli_runner is not None) else None,
                        take_over=True,
                        respect_drift=True,
                    )
                actions.append("已同步本機 Agent 規則、核心技能、防假完工護欄與 MCP 設定")
            except SystemExit as exc:
                if exc.code not in (0, None):
                    warnings.append(f"Agent 同步提示：{exc.code}")

        status_mod.init_status(self.state_dir)
        preserved = kit_mod.drifted_rule_keys(self.state_dir, self.home_dir)
        kit_mod.record_applied_snapshot(self.state_dir, self.home_dir, preserve_keys=preserved)
        self.invalidate()
        return {
            "ok": True,
            "active_profile": target_profile,
            "rev": kit_mod.load(self.state_dir).get("rev", updated_doc.get("rev", 1)),
            "actions": actions,
            "warnings": warnings,
            "bootstrap": self.get_bootstrap(force=True),
        }

    def get_doctor(self) -> dict[str, Any]:
        import doctor as doctor_mod  # type: ignore

        env = self._make_sync_env()
        rows = doctor_mod.collect(env, lists=False, pre=False)
        counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "warn", "fail", "unknown")}
        return {"ok": counts["fail"] == 0, "counts": counts, "rows": rows}

    def fix_doctor(self, *, force_overwrite: bool = False) -> dict[str, Any]:
        import kit as kit_mod  # type: ignore
        import status as status_mod  # type: ignore
        import sync as sync_mod  # type: ignore

        env = self._make_sync_env()
        kdoc = kit_mod.load(self.state_dir)
        prof = str(kdoc.get("active_profile") or "default")
        preserved = set() if force_overwrite else kit_mod.drifted_rule_keys(self.state_dir, self.home_dir)
        buf = io.StringIO()
        with self._mutate_lock, contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            sync_mod.run_sync(env, profile=prof, take_over=True, respect_drift=not force_overwrite)
        status_mod.init_status(self.state_dir)
        kit_mod.record_applied_snapshot(
            self.state_dir,
            self.home_dir,
            preserve_keys=preserved,
            reset_adopted=force_overwrite,
        )
        self.invalidate()
        doc_after = self.get_doctor()
        return {
            "ok": doc_after["ok"],
            "preserved_drift_count": len(preserved),
            "log": buf.getvalue().strip(),
            "doctor": doc_after,
        }

    def _resolve_local_project(self, project_id: str) -> tuple[dict[str, Any], Path]:
        cfg = collector.load_config(self.state_dir)
        entries = collector.discover_projects(self.state_dir, cfg, default_repo_root=self.default_repo_root)
        target = next((e for e in entries if str(e.get("id") or "").lower() == project_id.lower()), None)
        if target is None:
            raise FileNotFoundError(f"找不到專案：{project_id}")
        raw_path = str(target.get("path") or "").strip()
        p = Path(raw_path) if raw_path else None
        if p is None or not p.is_dir():
            raise FileNotFoundError(f"專案尚未設定本機目錄或目錄不存在：{project_id}")
        return target, p

    def _resolve_preview_pack_cached(self, project_id: str, pack_id: str) -> tuple[Path, str, dict[str, Any]]:
        """5 秒 TTL 預覽路由快取（P2-6）：同頁載入 50 個子資源無須重複掃描所有專案與 NOW.md。"""
        ckey = (project_id.lower(), pack_id)
        now_m = time.monotonic()
        with self._lock:
            hit = self._preview_pack_cache.get(ckey)
            if hit is not None and now_m < hit[0]:
                return hit[1], hit[2], hit[3]
        entry, proj_root = self._resolve_local_project(project_id)
        canon_pid = str(entry["id"])
        pack = previews.find_pack(proj_root, canon_pid, pack_id)
        if pack is None:
            raise FileNotFoundError(f"找不到預覽包：{canon_pid}/{pack_id}")
        ttl = min(5.0, max(0.0, float(self.cache_ttl)))
        if ttl > 0:
            with self._lock:
                self._preview_pack_cache[ckey] = (now_m + ttl, proj_root, canon_pid, pack)
        return proj_root, canon_pid, pack

    def overview_with_preview_caps(self, ov: dict[str, Any]) -> dict[str, Any]:
        """僅於 HTTP API 回應時為各專案預覽 URL 動態注入 capability（絕不寫進磁碟 snapshot.json）。"""
        projects_out = []
        for p in ov.get("projects") or []:
            np = dict(p)
            if isinstance(p.get("previews"), dict):
                np["previews"] = previews.attach_capabilities(p["previews"], self.preview_secret)
            projects_out.append(np)
        return {**ov, "projects": projects_out}

    def get_project_previews(self, project_id: str) -> dict[str, Any]:
        entry, proj_root = self._resolve_local_project(project_id)
        raw = previews.discover_project_previews(proj_root, str(entry["id"]))
        return previews.attach_capabilities(previews.public_preview_summary(raw), self.preview_secret)

    def save_preview_decision(self, project_id: str, pack_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        entry, proj_root = self._resolve_local_project(project_id)
        res = previews.save_preview_decision(
            proj_root,
            str(entry["id"]),
            str(entry.get("name") or entry["id"]),
            pack_id,
            payload,
        )
        self.invalidate("overview", "previews")
        return res

    def open_preview_windows(self, payload: dict[str, Any], *, server_port: int) -> dict[str, Any]:
        pid = str(payload.get("project_id") or "").strip()
        pack_id = str(payload.get("pack_id") or "").strip()
        if not pid or not pack_id:
            raise ValueError("缺少 project_id 或 pack_id")
        entry, proj_root = self._resolve_local_project(pid)
        canon_pid = str(entry["id"])
        cap = previews.preview_capability(self.preview_secret, canon_pid, pack_id)
        item_ids = payload.get("item_ids") if isinstance(payload.get("item_ids"), list) else None
        layout = str(payload.get("layout") or "phone_row").strip()
        dry_run = bool(payload.get("dry_run", False))
        return previews.open_chrome_windows(
            proj_root,
            canon_pid,
            pack_id,
            server_port=server_port,
            capability=cap,
            item_ids=item_ids,
            layout=layout,
            dry_run=dry_run,
        )

    def enqueue_reconcile(self, project_id: str) -> dict[str, Any]:
        ov = self.get_overview(force_sync=False)
        target = next((p for p in ov["projects"] if p["id"].lower() == project_id.lower()), None)
        if target is None:
            raise FileNotFoundError(f"找不到專案：{project_id}")
        job = self.reconciler.enqueue(target, t3_base_url=ov["settings"].get("t3_base_url") or "")
        return {"ok": True, "job": job, "reconcile": self.reconciler.snapshot()}

    def enqueue_reconcile_all(self, *, only_stale: bool = True, confirm_all: bool = False) -> dict[str, Any]:
        if not only_stale and not confirm_all:
            raise ValueError("全部重新對帳會替每個本機專案各開一條對話：要帶 confirm_all=true 才會排入")
        ov = self.get_overview(force_sync=False)
        t3_base = ov["settings"].get("t3_base_url") or ""
        queued: list[dict[str, Any]] = []
        skipped: list[str] = []
        for p in ov["projects"]:
            if only_stale and not p.get("stale"):
                continue
            if p.get("remote_only") or not p.get("local_available"):
                skipped.append(p["id"])
                continue
            queued.append(self.reconciler.enqueue(p, t3_base_url=t3_base))
        return {"ok": True, "queued": queued, "skipped": skipped, "reconcile": self.reconciler.snapshot()}


def _make_handler(app: CockpitApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self) -> None:
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def log_message(self, format: str, *args: Any) -> None:
            msg = strip_log_query(format % args)
            sys.stderr.write(f"[cockpit] {self.address_string()} - {msg}\n")

        def _drain_body(self) -> None:
            """拒絕 POST/PATCH 請求前排空小尺寸請求內文並標記關閉連線，防止 Windows HTTP/1.1 發出 TCP RST (WinError 10053)。"""
            self.close_connection = True
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if 0 < length <= MAX_BODY_BYTES:
                    self.rfile.read(length)
            except (OSError, ValueError):
                pass

        def _send_bytes(self, status: int, body: bytes, content_type: str, *, cache_control: str = "no-store") -> None:
            if status >= 400:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _access(self) -> tuple[str | None, bool]:
            """回傳（拒絕原因或 None, 是不是遠端／非本機迴路連線）。"""
            host = host_name(self.headers.get("Host"))
            if host not in LOCAL_HOSTS and host not in app.remote_hosts:
                return "Host 不在白名單（只接受本機與這台的 Tailscale 名稱）", True
            client_ip = str((self.client_address[0] if self.client_address else "") or "").strip().lower()
            is_loopback = client_ip in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
            remote = (not is_loopback) or (host not in LOCAL_HOSTS) or any(self.headers.get(h) for h in FORWARD_HEADERS)
            return None, remote

        def _send_preview_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            headers: dict[str, str],
            head_only: bool = False,
        ) -> None:
            if status >= 400:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for hk, hv in headers.items():
                self.send_header(hk, hv)
            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            """覆寫預設錯誤回應（P2-4）：確保已解析出 /previews/** 路徑之錯誤（如 TRACE 501、431）帶最嚴格 sandbox CSP。"""
            raw_p = str(getattr(self, "path", "") or "")
            try:
                p_only = urlparse(raw_p).path if raw_p else ""
            except ValueError:
                p_only = ""
            if p_only == "/previews" or p_only.startswith("/previews/"):
                self._send_preview_error(int(code), str(message or "不支援或無效的預覽請求"))
                return
            super().send_error(code, message, explain)

        def _send_preview_error(self, status: int, message: str, *, head_only: bool = False) -> None:
            err_headers = previews.build_preview_headers(is_document=True)
            body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
            self._send_preview_bytes(status, body, "application/json; charset=utf-8", headers=err_headers, head_only=head_only)

        def _is_preview_referer(self) -> bool:
            ref = str(self.headers.get("Referer") or "").strip()
            if not ref:
                return False
            try:
                rpath = urlparse(ref).path
            except ValueError:
                return True
            return rpath == "/previews" or rpath.startswith("/previews/")

        def _handle_preview_request(self, *, head_only: bool = False) -> None:
            why, remote = self._access()
            if why:
                self._send_preview_error(HTTPStatus.FORBIDDEN, why, head_only=head_only)
                return
            raw_host = str(self.headers.get("Host") or "").strip()
            if not raw_host or not re.fullmatch(r"[A-Za-z0-9._:\[\]-]{1,255}", raw_host):
                self._send_preview_error(HTTPStatus.FORBIDDEN, "無效的 Host 標頭", head_only=head_only)
                return

            parsed = urlparse(self.path)
            raw_path = parsed.path
            # 格式：/previews/<cap>/<project_id>/<pack_id>/<rel_path...>（P1-2 capability 防跨站讀取資產與探測）
            if not raw_path.startswith("/previews/"):
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return
            rest = raw_path[len("/previews/"):]
            parts = rest.split("/", 3)
            if len(parts) < 3 or not parts[0] or not parts[1] or not parts[2]:
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return

            raw_cap, raw_pid, raw_pack = parts[0], parts[1], parts[2]
            raw_rel = parts[3] if len(parts) == 4 else ""
            if not previews.CAPABILITY_RE.match(raw_cap):
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return
            if "\\" in raw_pid or "\\" in raw_pack or "%5c" in raw_pid.lower() or "%5c" in raw_pack.lower():
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return
            pid = unquote(raw_pid)
            pack_id = unquote(raw_pack)
            if not previews.PACK_ID_RE.match(pack_id):
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return

            # 先驗證 capability（未通過前一律統一回 404，絕不洩漏專案或預覽包是否存在）
            expected_cap = previews.preview_capability(app.preview_secret, pid, pack_id)
            if not hmac.compare_digest(raw_cap, expected_cap):
                self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                return

            try:
                proj_root, canon_pid, pack = app._resolve_preview_pack_cached(pid, pack_id)
                # 二次以正規專案代號確認 capability（防大小寫或別名漂移）
                canon_cap = previews.preview_capability(app.preview_secret, canon_pid, pack_id)
                if not hmac.compare_digest(raw_cap, canon_cap):
                    self._send_preview_error(HTTPStatus.NOT_FOUND, "找不到預覽資源", head_only=head_only)
                    return
                target, mime, is_doc = previews.safe_resolve_preview_file(proj_root, Path(pack["pack_root"]), raw_rel)
                xfp = str(self.headers.get("X-Forwarded-Proto") or "").strip().lower()
                # P2-3 修補：僅於實際 HTTPS 反代（X-Forwarded-Proto: https 或 Tailscale Serve 標頭）時用 https
                is_https = remote and (
                    xfp == "https"
                    or bool(self.headers.get("Tailscale-User-Login"))
                    or bool(self.headers.get("Tailscale-Headers-Info"))
                )
                scheme = "https" if is_https else "http"
                cockpit_origin = f"{scheme}://{raw_host}"
                pack_url_prefix = f"{cockpit_origin}/previews/{canon_cap}/{quote(canon_pid, safe='')}/{quote(pack_id, safe='')}/"
                hdrs = previews.build_preview_headers(
                    is_document=is_doc,
                    is_svg=(mime == "image/svg+xml"),
                    pack_url_prefix=pack_url_prefix,
                    cockpit_origin=cockpit_origin,
                    allow_google_fonts=bool(pack.get("allow_google_fonts", False)),
                    req_origin=str(self.headers.get("Origin") or ""),
                    sec_fetch_dest=str(self.headers.get("Sec-Fetch-Dest") or ""),
                )
                body = target.read_bytes()
                self._send_preview_bytes(HTTPStatus.OK, body, mime, headers=hdrs, head_only=head_only)
            except previews.PreviewSecurityError as exc:
                self._send_preview_error(exc.status, collector.sanitize(exc), head_only=head_only)
            except previews.PreviewTooLargeError as exc:
                self._send_preview_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, collector.sanitize(exc), head_only=head_only)
            except FileNotFoundError as exc:
                self._send_preview_error(HTTPStatus.NOT_FOUND, collector.sanitize(exc), head_only=head_only)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[cockpit-preview-error] {self.path}: {traceback.format_exc()}\n")
                self._send_preview_error(HTTPStatus.INTERNAL_SERVER_ERROR, collector.sanitize(exc), head_only=head_only)

        def _guard_read(self) -> bool:
            why, _ = self._access()
            if not why and urlparse(self.path).path.startswith("/api/"):
                sfs = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sfs and sfs not in ("same-origin", "none"):
                    why = "跨站請求不得讀取控制面板 API"
                origin = str(self.headers.get("Origin") or "").strip().lower()
                if not why and origin == "null":
                    why = "沙盒隔離來源不得讀取控制面板 API"
                if not why and self._is_preview_referer():
                    why = "預覽沙盒頁面不得存取控制面板 API"
            if why:
                self._drain_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"error": why})
                return False
            return True

        def _guard_write(self) -> bool:
            """寫入只限這台電腦本機開的同源頁面：Host 白名單、非反代、Sec-Fetch-Site 同源、Origin 含埠號完全吻合、帶對 token。"""
            why, remote = self._access()
            if not why and remote:
                why = f"經 Tailscale 開啟時只能看：寫入與設定請在這台電腦上開 http://127.0.0.1:{self.server.server_address[1]}"
            sfs = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if not why and sfs and sfs not in ("same-origin", "none"):
                why = "跨站請求已被阻擋（Sec-Fetch-Site 非 same-origin）"
            origin = self.headers.get("Origin")
            if not why and origin is not None and (
                str(origin).strip().lower() == "null" or not _origin_matches_server(origin, self.server.server_address[1])
            ):
                why = "來源（Origin）主機或連接埠與目前控制面板不一致"
            if not why and self._is_preview_referer():
                why = "預覽沙盒頁面不得發起寫入操作"
            if not why and not hmac.compare_digest(str(self.headers.get(TOKEN_HEADER) or ""), app.token):
                why = f"缺少或錯誤的 {TOKEN_HEADER}：請重新整理頁面再試"
            if why:
                self._drain_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"error": why})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise ValueError("請求標頭必須是 Content-Type: application/json")
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError as exc:
                raise ValueError("無效的 Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("請求內文大小超過上限")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError("無效的 JSON 內容") from exc
            if not isinstance(obj, dict):
                raise TypeError("JSON 根節點必須是物件")
            return obj

        def _serve_static(self, rel_path: str) -> None:
            if rel_path == "map.html":
                if MAP_FILE.is_file():
                    self._send_bytes(HTTPStatus.OK, MAP_FILE.read_bytes(), "text/html; charset=utf-8", cache_control="no-cache")
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "尚未產出架構地圖 map.html"})
                return

            clean = rel_path.lstrip("/") or "index.html"
            if clean == "index":
                clean = "index.html"
            base = STATIC_DIR.resolve()
            target = (base / clean).resolve()
            if base not in target.parents and target != base:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "禁止存取路徑"})
                return
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到靜態資源"})
                return
            mime = MIME_MAP.get(target.suffix.lower()) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            cache = "no-cache" if target.suffix.lower() in (".html", ".js", ".css", ".webmanifest") else "public, max-age=3600"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), mime, cache_control=cache)

        def do_HEAD(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/previews" or path.startswith("/previews/"):
                self._handle_preview_request(head_only=True)
                return
            if not self._guard_read():
                return
            if path == "/api/health":
                self._send_bytes(HTTPStatus.OK, b"", "application/json; charset=utf-8")
                return
            if path.startswith("/api/"):
                self._send_bytes(HTTPStatus.NOT_FOUND, b"", "application/json; charset=utf-8")
                return
            clean = path.lstrip("/") or "index.html"
            if clean == "index":
                clean = "index.html"
            base = STATIC_DIR.resolve()
            target = (base / clean).resolve()
            if (base in target.parents or target == base) and target.is_file():
                mime = MIME_MAP.get(target.suffix.lower()) or "application/octet-stream"
                self._send_bytes(HTTPStatus.OK, b"", mime)
                return
            self._send_bytes(HTTPStatus.NOT_FOUND, b"", "text/plain; charset=utf-8")

        def do_PUT(self) -> None:
            parsed = urlparse(self.path)
            self._drain_body()
            if parsed.path == "/previews" or parsed.path.startswith("/previews/"):
                self._send_preview_error(HTTPStatus.METHOD_NOT_ALLOWED, "預覽路由僅允許唯讀 GET/HEAD")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支援的 HTTP 方法"})

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            self._drain_body()
            if parsed.path == "/previews" or parsed.path.startswith("/previews/"):
                self._send_preview_error(HTTPStatus.METHOD_NOT_ALLOWED, "預覽路由僅允許唯讀 GET/HEAD")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支援的 HTTP 方法"})

        def do_OPTIONS(self) -> None:
            parsed = urlparse(self.path)
            self._drain_body()
            if parsed.path == "/previews" or parsed.path.startswith("/previews/"):
                self._send_preview_error(HTTPStatus.METHOD_NOT_ALLOWED, "預覽路由僅允許唯讀 GET/HEAD")
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支援的 HTTP 方法"})

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/previews" or path.startswith("/previews/"):
                self._handle_preview_request(head_only=False)
                return

            if not self._guard_read():
                return
            _, is_remote = self._access()
            try:
                if path == "/api/session":
                    sfs = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                    sfm = str(self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
                    if sfs and sfs not in ("same-origin", "none"):
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "跨站請求不得讀取工作階段憑證"})
                        return
                    if sfm == "navigate":
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "禁止透過頁面導覽直接讀取工作階段憑證"})
                        return
                    origin = self.headers.get("Origin")
                    if origin and (str(origin).strip().lower() == "null" or not _origin_matches_server(origin, self.server.server_address[1])):
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "跨來源請求不得讀取工作階段憑證"})
                        return
                    if self._is_preview_referer():
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "預覽沙盒頁面不得讀取工作階段憑證"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "writable": not is_remote,
                            "mode": "remote" if is_remote else "local",
                            "token": None if is_remote else app.token,
                        },
                    )
                    return

                if path == "/api/health":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "service": "omnikit-cockpit",
                            "version": app.version,
                            "instance": app.instance,
                            "state_id": state_dir_id(app.state_dir),
                            "map_available": MAP_FILE.is_file(),
                        },
                    )
                    return

                if path == "/api/bootstrap":
                    force = (not is_remote) and (qs.get("refresh", ["0"])[0] in ("1", "true", "yes"))
                    self._send_json(HTTPStatus.OK, app.get_bootstrap(force=force))
                    return

                if path == "/api/overview":
                    sync = (not is_remote) and (qs.get("sync", ["0"])[0] in ("1", "true", "yes"))
                    self._send_json(
                        HTTPStatus.OK,
                        app.overview_with_preview_caps(app.get_overview(force_sync=sync, read_only=is_remote)),
                    )
                    return

                if path == "/api/snapshot":
                    self._send_json(HTTPStatus.OK, app.get_snapshot())
                    return

                if path == "/api/devmap":
                    pid_q = (qs.get("project", [""])[0] or "").strip() or None
                    wt_flag = qs.get("worktrees", ["1"])[0].strip().lower() not in ("0", "false", "no")
                    br_flag = qs.get("breadth", ["1"])[0].strip().lower() not in ("0", "false", "no")
                    refresh = (not is_remote) and (qs.get("refresh", ["0"])[0].strip().lower() in ("1", "true", "yes"))
                    self._send_json(
                        HTTPStatus.OK,
                        app.get_devmap(
                            project_id=pid_q,
                            read_only=is_remote,
                            refresh=refresh,
                            scan_worktrees=wt_flag,
                            include_breadth=br_flag,
                        ),
                    )
                    return

                if path == "/api/runtime":
                    self._send_json(HTTPStatus.OK, app.runtime_payload(read_only=is_remote))
                    return

                if path == "/api/reconcile/status":
                    self._send_json(HTTPStatus.OK, app.reconciler.snapshot())
                    return

                if path == "/api/tools":
                    force = (not is_remote) and (qs.get("refresh", ["0"])[0] in ("1", "true", "yes"))
                    self._send_json(HTTPStatus.OK, app.get_tools(force=force))
                    return

                if path == "/api/accounts":
                    refresh = (not is_remote) and (qs.get("refresh", ["0"])[0] in ("1", "true", "yes"))
                    self._send_json(HTTPStatus.OK, app.get_accounts(refresh_agy=refresh))
                    return

                if path == "/api/doctor":
                    self._send_json(HTTPStatus.OK, app.get_doctor())
                    return

                if path == "/api/memory":
                    self._send_json(HTTPStatus.OK, memory_view.list_projects(app.state_dir, env=app.mem_env(), home=app.home_dir))
                    return

                if path.startswith("/api/memory/"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 3:
                        self._send_json(
                            HTTPStatus.OK,
                            memory_view.project_view(app.state_dir, unquote(parts[2]), env=app.mem_env(), home=app.home_dir),
                        )
                        return
                    if len(parts) == 4 and parts[3] == "search":
                        self._send_json(
                            HTTPStatus.OK,
                            memory_view.search(
                                app.state_dir, unquote(parts[2]), qs.get("q", [""])[0], env=app.mem_env(), home=app.home_dir
                            ),
                        )
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點"})
                    return

                if path == "/api/kit/bundle":
                    import kit as kit_mod  # type: ignore

                    self._send_json(HTTPStatus.OK, kit_mod.export_bundle(app.state_dir))
                    return

                if path.startswith("/api/projects/"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4:
                        pid = unquote(parts[2])
                        if parts[3] == "now":
                            target = collector.safe_status_now_path(app.state_dir, pid)
                            if not target.is_file():
                                self._send_json(HTTPStatus.OK, {"project_id": pid, "exists": False, "content": ""})
                            else:
                                self._send_json(
                                    HTTPStatus.OK,
                                    {"project_id": pid, "exists": True, "path": str(target), "content": collector.read_utf8(target)},
                                )
                            return
                        if parts[3] == "history":
                            import status as status_mod  # type: ignore

                            limit = int(qs.get("limit", ["12"])[0])
                            self._send_json(HTTPStatus.OK, status_mod.project_history(pid, state=app.state_dir, limit=limit))
                            return
                        if parts[3] == "probes":
                            self._send_json(HTTPStatus.OK, app.describe_probes(pid))
                            return
                        if parts[3] == "previews":
                            self._send_json(HTTPStatus.OK, app.get_project_previews(pid))
                            return

                if not path.startswith("/api/"):
                    self._serve_static(path.lstrip("/"))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點"})
            except previews.PreviewSecurityError as exc:
                self._send_json(exc.status, {"error": collector.sanitize(exc)})
            except memory_view.MemoryDenied as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": collector.sanitize(exc)})
            except (ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": collector.sanitize(exc)})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": collector.sanitize(exc)})
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[cockpit-error] GET {self.path}: {traceback.format_exc()}\n")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": collector.sanitize(exc)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/previews" or path.startswith("/previews/"):
                self._drain_body()
                self._send_preview_error(HTTPStatus.METHOD_NOT_ALLOWED, "預覽路由僅允許唯讀 GET/HEAD")
                return
            if not self._guard_write():
                return
            try:
                import kit as kit_mod  # type: ignore

                body = self._read_json_body()

                if path == "/api/recommendations/action":
                    self._send_json(HTTPStatus.OK, app.panel_action(body))
                    return

                if path == "/api/recommendations":
                    self._send_json(HTTPStatus.OK, app.panel_advice(body))
                    return

                if path == "/api/kit/preview":
                    self._send_json(HTTPStatus.OK, app.preview_kit(body))
                    return

                if path == "/api/kit/apply":
                    try:
                        res = app.apply_kit(body)
                        self._send_json(HTTPStatus.OK, res)
                    except kit_mod.RevConflictError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"error": collector.sanitize(exc), "code": "rev_conflict"})
                    return

                if path == "/api/kit/drift":
                    did = str(body.get("id") or "")
                    action = str(body.get("action") or "")
                    res = kit_mod.resolve_drift(did, action, state=app.state_dir, home=app.home_dir, repo_root=app.repo_root)
                    app.invalidate("bootstrap", "tools")
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/kit/import":
                    import profiles as profiles_mod  # type: ignore

                    bundle = body.get("bundle") if isinstance(body.get("bundle"), dict) else body
                    if not isinstance(bundle, dict) or not isinstance(bundle.get("tools"), dict):
                        raise ValueError("設定包格式不正確（必須包含 tools 欄位）")
                    clean_tools: dict[str, str] = {}
                    skipped_tools: list[str] = []
                    for tid, spec in bundle["tools"].items():
                        tid_s = str(tid).strip()
                        if not profiles_mod.NAME.match(tid_s) or not (app.data_dir / "tools" / f"{tid_s}.yaml").is_file():
                            skipped_tools.append(tid_s)
                            continue
                        tier = spec.get("tier") if isinstance(spec, dict) else spec
                        if str(tier) in ("resident", "on_demand", "disabled"):
                            clean_tools[tid_s] = str(tier)
                    res = app.apply_kit({
                        "tools": clean_tools,
                        "done_check": bundle.get("done_check") if bundle.get("done_check") in ("block", "log", "off") else None,
                        "preset": bundle.get("preset") if isinstance(bundle.get("preset"), list) else None,
                    })
                    if skipped_tools:
                        res["warnings"] = [*(res.get("warnings") or []), f"已略過不在名冊內的工具代號：{', '.join(skipped_tools[:8])}"]
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/tools/toggle":
                    tid = str(body.get("tool_id") or "").strip()
                    tier = str(body.get("tier") or "").strip()
                    res = kit_mod.apply_tool_toggle(
                        tid,
                        tier,
                        state=app.state_dir,
                        home=app.home_dir,
                        repo_root=app.repo_root,
                        runner=app.cli_runner,
                    )
                    if tid == "chrome-devtools-mcp" and res.get("ok"):
                        env = app._make_sync_env()
                        import sync as sync_mod  # type: ignore

                        if sync_mod.detect_agents(env) or (app.state_dir / "config.json").is_file():
                            with app._mutate_lock, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                                sync_mod.run_sync(
                                    env,
                                    do_rules=False,
                                    do_skills=False,
                                    do_mcp=True,
                                    do_user_plugins=False,
                                    take_over=True,
                                    respect_drift=True,
                                )
                    app.invalidate("bootstrap", "tools")
                    cat = kit_mod.build_workbench_catalog(app.state_dir, app.data_dir)
                    self._send_json(HTTPStatus.OK, {**res, "budget": cat["budget"], "workbench": cat})
                    return

                if path == "/api/runtime/refresh":
                    app.refresh_runtime(force=True)
                    self._send_json(HTTPStatus.OK, app.runtime_payload())
                    return

                if path == "/api/snapshot/refresh":
                    self._send_json(HTTPStatus.OK, app.refresh_snapshot())
                    return

                if path == "/api/doctor/fix":
                    self._send_json(HTTPStatus.OK, app.fix_doctor(force_overwrite=bool(body.get("force_overwrite", False))))
                    return

                if path == "/api/reconcile-all":
                    only_stale = bool(body.get("only_stale", True))
                    res = app.enqueue_reconcile_all(only_stale=only_stale, confirm_all=body.get("confirm_all") is True)
                    self._send_json(HTTPStatus.ACCEPTED, res)
                    return

                if path == "/api/projects/register":
                    res = collector.register_project(
                        app.state_dir,
                        name=str(body.get("name") or ""),
                        path=body.get("path"),
                        project_id=body.get("id"),
                        parked=body.get("parked"),
                        remove=bool(body.get("remove", False)),
                    )
                    if not body.get("remove") and body.get("ensure_now"):
                        import status as status_mod  # type: ignore

                        status_mod.project_now_path(res["id"], state=app.state_dir, project_path=str(body.get("path") or ""), ensure=True)
                    app.invalidate("overview", "bootstrap")
                    self._send_json(HTTPStatus.OK, {"ok": True, "project": res})
                    return

                if path == "/api/projects/create":
                    parent_raw = str(body.get("parent_dir") or "").strip()
                    pdir = Path(parent_raw) if parent_raw else collector._default_desktop_dir(app.home_dir)
                    ok_pref = str(app.get_bootstrap().get("ok_prefix") or "/ok")
                    res = collector.create_starter_project(
                        app.state_dir,
                        name=str(body.get("name") or ""),
                        parent_dir=pdir,
                        ok_prefix=ok_pref,
                    )
                    app.invalidate("overview", "bootstrap")
                    self._send_json(HTTPStatus.CREATED, res)
                    return

                if path == "/api/projects/import":
                    import status as status_mod  # type: ignore

                    items = body.get("projects")
                    if not isinstance(items, list) or not items:
                        raise ValueError("請提供至少一個要匯入的專案")
                    imported = []
                    for it in items[:20]:
                        if not isinstance(it, dict) or not it.get("path"):
                            continue
                        reg = collector.register_project(
                            app.state_dir,
                            name=str(it.get("name") or Path(str(it["path"])).name),
                            path=str(it["path"]),
                            project_id=it.get("id"),
                        )
                        status_mod.project_now_path(reg["id"], state=app.state_dir, project_path=str(it["path"]), ensure=True)
                        imported.append(reg)
                    app.invalidate("overview", "bootstrap")
                    self._send_json(HTTPStatus.OK, {"ok": True, "imported": imported})
                    return

                if path in ("/api/autostart", "/api/runtime/poller"):
                    enable = body.get("enabled")
                    if not isinstance(enable, bool):
                        raise ValueError("enabled 必須是布林值")
                    if path == "/api/runtime/poller":
                        app.configure_poller(enable)
                        self._send_json(HTTPStatus.OK, {"ok": True, "poller": app.poller_status()})
                        return
                    cockpit_top = collector.ROOT / "scripts" / "cockpit.py"
                    import importlib.util

                    spec = importlib.util.spec_from_file_location("_omnikit_cockpit_cli", cockpit_top)
                    if spec is None or spec.loader is None:
                        raise RuntimeError("載入啟動管理模組失敗")
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    with app._mutate_lock:
                        res = mod.manage_autostart(
                            app.state_dir,
                            action="install" if enable else "uninstall",
                            repo_root=app.repo_root,
                            appdata=app.startup_appdata(),
                            port=self.server.server_address[1],
                            start_now=False,
                        )
                        kit_mod.patch(
                            app.state_dir,
                            machine_patch={
                                "server": {
                                    "autostart": res["installed"],
                                    "port": self.server.server_address[1],
                                    "mode": "autostart" if res["installed"] else "on_demand",
                                }
                            },
                            mirror_profile=False,
                        )
                        app.invalidate("bootstrap")
                    self._send_json(HTTPStatus.OK, {"ok": True, "autostart": res})
                    return

                if path == "/api/server/stop":
                    srv = self.server
                    threading.Thread(target=lambda: (time.sleep(0.15), srv.shutdown()), daemon=True).start()
                    self._send_json(HTTPStatus.OK, {"ok": True, "stopping": True})
                    return

                if path == "/api/previews/open-windows":
                    res = app.open_preview_windows(body, server_port=self.server.server_address[1])
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/devmap/action":
                    self._send_json(HTTPStatus.OK, app.apply_devmap_action(body))
                    return

                if path.startswith("/api/memory/"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4 and parts[3] in ("forget", "supersede"):
                        pid = unquote(parts[2])
                        doc_id = body.get("doc_id", "")
                        by = body.get("by", "")
                        if not isinstance(doc_id, str) or not isinstance(by, str):
                            raise ValueError("doc_id 與 by 欄位必須是字串")
                        if parts[3] == "forget":
                            res = memory_view.forget(app.state_dir, pid, doc_id, env=app.mem_env(), home=app.home_dir)
                        else:
                            res = memory_view.supersede(app.state_dir, pid, doc_id, by=by, env=app.mem_env(), home=app.home_dir)
                        self._send_json(HTTPStatus.OK, res)
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點"})
                    return

                if path == "/api/threads/defer":
                    if not isinstance(body.get("deferred"), bool):
                        raise ValueError("deferred 欄位必須為布林值")
                    res = threads_gov.set_thread_deferred(
                        app.state_dir,
                        str(body.get("thread_id") or ""),
                        deferred=body["deferred"],
                        project_id=str(body.get("project_id") or ""),
                        title=str(body.get("title") or ""),
                        note=str(body.get("note") or ""),
                    )
                    app.invalidate("overview")
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) == 6 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "previews" and parts[5] == "decision":
                    pid = unquote(parts[2])
                    pack_id = unquote(parts[4])
                    res = app.save_preview_decision(pid, pack_id, body)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects":
                    pid = unquote(parts[2])
                    if parts[3] == "reconcile":
                        res = app.enqueue_reconcile(pid)
                        self._send_json(HTTPStatus.ACCEPTED, res)
                        return
                    if parts[3] == "probes":
                        self._send_json(HTTPStatus.OK, app.update_probes(pid, body))
                        return
                    if parts[3] == "critiques":
                        res = collector.add_critique(
                            app.state_dir,
                            pid,
                            text=str(body.get("text") or ""),
                            symptom=str(body.get("symptom") or ""),
                            pain=str(body.get("pain") or ""),
                            criteria=str(body.get("criteria") or ""),
                            project_path=str(body.get("project_path") or ""),
                        )
                        app.invalidate("overview")
                        self._send_json(HTTPStatus.CREATED, res)
                        return
                    if parts[3] == "restore":
                        import status as status_mod  # type: ignore

                        rev = str(body.get("rev") or "")
                        res = status_mod.restore_project_now(pid, rev, state=app.state_dir)
                        app.invalidate("overview")
                        self._send_json(HTTPStatus.OK, res)
                        return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點"})
            except previews.PreviewSecurityError as exc:
                self._send_json(exc.status, {"error": collector.sanitize(exc)})
            except memory_view.MemoryDenied as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": collector.sanitize(exc)})
            except (ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": collector.sanitize(exc)})
            except threads_gov.SidecarReadError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": collector.sanitize(exc)})
            except FileExistsError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": collector.sanitize(exc)})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": collector.sanitize(exc)})
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[cockpit-error] POST {self.path}: {traceback.format_exc()}\n")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": collector.sanitize(exc)})

        def do_PATCH(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/previews" or path.startswith("/previews/"):
                self._drain_body()
                self._send_preview_error(HTTPStatus.METHOD_NOT_ALLOWED, "預覽路由僅允許唯讀 GET/HEAD")
                return
            if not self._guard_write():
                return
            try:
                body = self._read_json_body()

                if path == "/api/settings":
                    updated = collector.update_settings(app.state_dir, body)
                    if body.get("done_check") in ("block", "log", "off"):
                        import kit as kit_mod  # type: ignore

                        kit_mod.patch(app.state_dir, profile_patch={"done_check": str(body["done_check"])})
                    app.invalidate("overview", "bootstrap")
                    self._send_json(HTTPStatus.OK, {"ok": True, "settings": updated})
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) == 5 and parts[0] == "api" and parts[1] == "projects" and parts[3] == "critiques":
                    pid = unquote(parts[2])
                    idx = int(parts[4])
                    done_val = body.get("done")
                    res = collector.toggle_critique(
                        app.state_dir,
                        pid,
                        idx,
                        done=None if done_val is None else bool(done_val),
                    )
                    app.invalidate("overview")
                    self._send_json(HTTPStatus.OK, res)
                    return

                if len(parts) == 3 and parts[0] == "api" and parts[1] == "projects":
                    pid = unquote(parts[2])
                    res = collector.register_project(
                        app.state_dir,
                        name=str(body.get("name") or pid),
                        path=body.get("path"),
                        project_id=pid,
                        parked=body.get("parked"),
                    )
                    app.invalidate("overview", "bootstrap")
                    self._send_json(HTTPStatus.OK, {"ok": True, "project": res})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點"})
            except (ValueError, TypeError, IndexError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": collector.sanitize(exc)})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": collector.sanitize(exc)})
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[cockpit-error] PATCH {self.path}: {traceback.format_exc()}\n")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": collector.sanitize(exc)})

    return Handler


def bind_server(
    host: str = "127.0.0.1",
    preferred_port: int = 3780,
    *,
    app: CockpitApp | None = None,
    strict_port: bool = False,
) -> ExclusiveHTTPServer:
    instance = app if app is not None else CockpitApp()
    handler = _make_handler(instance)
    if strict_port or preferred_port == 0:
        srv = ExclusiveHTTPServer((host, preferred_port), handler)
        srv.cockpit_app = instance  # type: ignore[attr-defined]
        return srv

    last_exc: OSError | None = None
    for candidate in range(preferred_port, preferred_port + 10):
        try:
            srv = ExclusiveHTTPServer((host, candidate), handler)
            srv.cockpit_app = instance  # type: ignore[attr-defined]
            return srv
        except OSError as exc:
            last_exc = exc
            continue
    raise OSError(f"無法綁定連接埠 {preferred_port}..{preferred_port + 9}：{last_exc}")


def create_server(
    host: str = "127.0.0.1",
    port: int = 3780,
    app: CockpitApp | None = None,
) -> ExclusiveHTTPServer:
    return bind_server(host, port, app=app, strict_port=True)
