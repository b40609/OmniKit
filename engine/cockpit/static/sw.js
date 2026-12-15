// OmniKit 個人控制面板 Service Worker（v10，開發地圖首頁＋常駐巡檢開關＋更多三頁）：API 永遠直連，靜態外殼以去 query 網址當快取鍵（防網址參數殘留快取）
const CACHE_NAME = "omnikit-cockpit-v10";
const SHELL_ASSETS = ["/", "/style.css", "/app.js", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.pathname.startsWith("/api/") || url.pathname.startsWith("/previews/")) {
    return;
  }
  const cleanKey = url.origin + url.pathname;
  event.respondWith(
    fetch(event.request)
      .then((resp) => {
        if (resp.ok && url.origin === self.location.origin && SHELL_ASSETS.includes(url.pathname)) {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(cleanKey, copy)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(cleanKey))
  );
});
