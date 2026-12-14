// D-20261214-01：總覽、環境設定、健康診斷、記憶瀏覽。背景採集由伺服器負責。
"use strict";

const TABS = ["overview", "settings", "health", "memory"];
const KINDS = [["decision", "決策"], ["pitfall", "踩坑"], ["summary", "收尾摘要"]];
const STATUS_LABEL = { active: "現役", superseded: "已取代", proposed: "待確認", retracted: "已撤回", forgotten: "已忘掉" };
const state = { token: null, writable: false, tab: "overview", loaded: {}, memProject: "", memKind: "pitfall", memView: null, memSearch: null, armed: "", armedBtn: null };

// 兩段確認：同時間只會有一顆按鈕在等第二下；換按鈕、換分頁或重繪時把上一顆的文字復原
function disarm() {
  const b = state.armedBtn;
  if (b && b.isConnected && b.dataset.label) {
    b.textContent = b.dataset.label;
    b.classList.remove("is-armed");
  }
  state.armed = "";
  state.armedBtn = null;
}
function arm(btn, key, text) {
  disarm();
  btn.dataset.label = btn.textContent;
  btn.textContent = text;
  btn.classList.add("is-armed");
  state.armed = key;
  state.armedBtn = btn;
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
const $ = (sel) => document.querySelector(sel);

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: { Accept: "application/json" }, credentials: "same-origin" };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  if (init.method !== "GET" && state.token) init.headers["X-OmniKit-Token"] = state.token;
  const resp = await fetch(path, init);
  let data = null;
  try { data = await resp.json(); } catch (_e) { data = null; }
  if (!resp.ok) throw new Error((data && data.error) || `HTTP ${resp.status}`);
  return data;
}

let toastTimer = 0;
function toast(msg, kind = "ok") {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `notice notice-${kind}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

function setTab(tab) {
  if (!TABS.includes(tab)) tab = "overview";
  disarm();
  state.tab = tab;
  for (const t of TABS) $(`#tab-${t}`).hidden = t !== tab;
  document.querySelectorAll("[data-tab]").forEach((b) => {
    if (b.dataset.tab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  if (location.hash !== `#${tab}`) history.replaceState(null, "", `#${tab}`);
  $("#main-scroll").scrollTop = 0;
  clearTimeout(overviewTimer);
  clearTimeout(settingsTimer);
  if (tab === "overview") { loadOverview(); return; }
  if (tab === "settings" || !state.loaded[tab]) {
    state.loaded[tab] = true;
    ({ settings: loadSettings, health: loadHealth, memory: loadMemoryProjects })[tab]();
  }
}

// ---------- 總覽 ----------
const lanes = { blocked_on_me: "等你", ready_to_settle: "待收尾", active: "執行中", stale_pending: "擱置待決", parked: "停泊", stale: "過期" };
const owners = { user: "你", agent: "Agent", parked: "停泊", unassigned: "待分派" };
let overview, overviewTimer, filter = "";
const pending = (p) => ["stale_pending", "active_deferred"].includes(p.block_tier);
function localTime(value) {
  const date = new Date(value);
  return value && Number.isFinite(+date) ? date.toLocaleString("zh-TW", { hour12: false }) : "尚無紀錄";
}
function inboxRow(p, item = {}) {
  const url = [item.open_url, p.primary_t3_url, p.mainline?.link].find((v) =>
    /^(?:t3-thread|t3):\/\/|^https:\/\/app\.t3\.codes\/|^http:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\//i.test(v));
  const reason = pending(p) ? p.stale_block_reasons?.join("、") || "稍後再看" : item.reason || p.block_reasons?.join("、");
  return `<div class="row-between inbox-row">
    <div><strong>${esc(p.name)}</strong>${item.title && item.title !== p.name ? ` · ${esc(item.title)}` : ""}
    <div class="sub">${esc(reason)}</div></div>
    ${url ? `<a href="${esc(url)}" aria-label="開啟 ${esc(item.title || p.name)}">開啟 ↗</a>` : ""}
  </div>`;
}

function milestoneCard(p) {
  const m = p.milestone || {};
  const done = Number(m.milestones_done ?? m.done), total = Number(m.milestones_total ?? m.total);
  const pct = Math.max(0, Math.min(100, Number(m.pct ?? Math.round(done / total * 100))));
  const measured = total > 0 && Number.isFinite(done) && Number.isFinite(pct);
  const phase = m.current_phase || "尚未設定階段";
  return `<article class="card project">
    <div class="row-between wrap"><h3>${esc(p.name)}</h3>
      <span class="badge ${p.block_tier === "urgent_blocked" ? "badge-warn" : ""}">${esc(lanes[p.lane] || p.lane_label)}</span></div>
    <div class="row-between wrap"><strong>${esc(phase)}</strong>
      <span class="small">${measured ? `${done}/${total} (${pct}%)` : "尚無里程碑數量"}</span></div>
    ${measured ? `<progress aria-label="${esc(p.name)}進度" value="${pct}" max="100"></progress>` : ""}
    <dl><dt>下一步</dt><dd>${esc(m.next_milestone || "待確認")}</dd>
      <dt>球權</dt><dd>${esc(owners[m.ball_owner] || m.ball_owner || "待分派")}</dd>
      <dt>結論</dt><dd>${esc(p.now?.conclusions?.[0] || "尚無紀錄")}</dd></dl>
    ${p.stale ? `<div class="small stale">過期 · ${esc(p.stale_reasons?.join("、") || p.last_activity_age || "請確認近況")}</div>` : ""}
  </article>`;
}

function renderMilestones() {
  const projects = overview.projects.filter((p) => !filter || (filter === "stale" ? p.stale :
    filter === "stale_pending" ? pending(p) : p.lane === filter));
  document.querySelectorAll("[data-lane]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lane === filter)));
  $("#filter-reset").hidden = !filter;
  $("#milestone-heading").textContent = `專案里程碑 · ${filter ? lanes[filter] + " " : ""}${projects.length}`;
  $("#milestones").innerHTML = projects.map(milestoneCard).join("") || '<p class="muted">目前沒有符合的專案。</p>';
}

function renderOverview(data) {
  overview = data;
  const group = $("#overview-filters");
  if (!group.childElementCount) {
    group.innerHTML = Object.entries(lanes).map(([k, label]) =>
      `<button type="button" data-lane="${k}">${label}<strong></strong></button>`).join("");
  }
  for (const b of group.children) b.querySelector("strong").textContent = data.summary[b.dataset.lane] ?? 0;
  const urgent = data.projects.filter((p) => p.block_tier === "urgent_blocked");
  $("#urgent").innerHTML = urgent.map((p) => {
    const items = (data.attention_queue || []).filter((i) => i.kind === "needs_me" && i.project_id === p.id &&
      !p.stale_waiting_thread_ids?.includes(i.thread_id));
    return items.length ? items.map((i) => inboxRow(p, i)).join("") : inboxRow(p);
  }).join("") || '<p class="muted">目前沒有等你回覆的項目。</p>';
  const later = data.projects.filter(pending);
  $("#pending").hidden = !later.length;
  $("#pending summary").textContent = `擱置待決與暫緩 · ${later.length}`;
  $("#pending div").innerHTML = later.map((p) => inboxRow(p)).join("");
  renderMilestones();
  $("#overview-content").hidden = false;
  $("#overview-time").textContent = `更新於 ${localTime(data.overview_generated_at || data.generated_at)}`;
}

async function loadOverview(refresh = false) {
  const btn = $("#overview-refresh");
  if (btn.disabled) return;
  btn.disabled = true;
  clearTimeout(overviewTimer);
  try {
    const data = refresh ? await api("/api/snapshot/refresh", { method: "POST", body: {} }) :
      await api(overview ? "/api/snapshot" : "/api/overview");
    // 唯讀冷啟動可能比磁碟上的舊快照新，切回總覽時不要倒退。
    const last = overview?.overview_generated_at || overview?.generated_at;
    if (!refresh && last && Date.parse(data.overview_generated_at || data.generated_at) < Date.parse(last)) return;
    if (data.summary && Array.isArray(data.projects)) renderOverview(data);
    else if (!refresh) renderOverview(await api("/api/overview"));
    else throw new Error("快照未寫入");
  } catch (e) {
    $("#overview-time").textContent = `${overview ? "保留上次資料，" : ""}更新失敗：${e.message}`;
  } finally {
    btn.disabled = false;
    if (!document.hidden && state.tab === "overview") overviewTimer = setTimeout(loadOverview, 60000);
  }
}
document.addEventListener("visibilitychange", () => {
  clearTimeout(overviewTimer);
  if (!document.hidden && state.tab === "overview") loadOverview();
});

// ---------- 環境設定 ----------
let settingsTimer;
async function loadSettings(quiet = false) {
  clearTimeout(settingsTimer);
  const root = $("#settings-root");
  if (!quiet) root.innerHTML = '<p class="muted">載入中…</p>';
  try {
    const [b, runtime] = await Promise.all([api("/api/bootstrap"), api("/api/runtime")]);
    const { poller, watchdog } = runtime;
    const heartbeat = poller.heartbeat;
    const toggle = (id, label, on, detail) => `<div class="row-between service">
      <div><strong>${label}</strong> · ${on ? "已開啟" : "已關閉"}<div class="sub">${esc(detail)}</div></div>
      <button type="button" class="btn" data-write-only id="${id}-toggle" aria-label="${label}" role="switch"
        aria-checked="${on}" ${id === "poller" && poller.stopping ? "disabled" : ""}>${on ? "關閉" : "開啟"}</button>
    </div>`;
    const agents = (b.installed_agents || []).join("、") || "（未偵測到）";
    const drifts = (b.drifts || []).length;
    const dc = b.done_check || "log";
    root.innerHTML = `
      <div class="card">
        <h2>這台電腦</h2>
        <dl class="kv">
          <dt>OmniKit 版本</dt><dd><code>${esc(b.version)}</code></dd>
          <dt>使用中的個人規則</dt><dd>${esc(b.active_profile || "default")}${b.is_handwritten_profile ? "（手寫）" : ""}</dd>
          <dt>已安裝的 agent</dt><dd>${esc(agents)}</dd>
          <dt>設定漂移</dt><dd>${drifts ? `<span class="badge badge-warn">${drifts} 項</span>（到健康診斷看細節）` : '<span class="badge badge-ok">無</span>'}</dd>
        </dl>
      </div>
      <div class="card">
        <h2>完工回執檢查</h2>
        <p class="muted">收尾時要不要擋下沒附證據的「完成」。預設只記錄（log）。</p>
        <div class="seg" role="group" aria-label="完工回執模式" data-write-only>
          ${["log", "block", "off"].map((m) => `<button type="button" class="seg-btn" data-done-check="${m}" aria-pressed="${m === dc}">${({ log: "只記錄", block: "擋下", off: "關閉" })[m]}</button>`).join("")}
        </div>
        <p class="readonly-only muted">目前：${esc(dc)}</p>
      </div>
      <div class="card">
        <h2>常駐與巡檢</h2>
        ${toggle("autostart", "開機自動常駐", b.autostart_enabled,
          `登入後啟動控制台。每 10 分鐘檢查服務的看門狗${watchdog.installed ? "已安裝" : "未安裝"}${watchdog.breaker_open ? "，已暫停重啟" : ""}。`)}
        ${toggle("poller", "背景輕量巡檢", poller.running,
          poller.stopping ? "正在結束本輪巡檢…" : `每 ${runtime.poll_interval_s || 60} 秒更新總覽與心跳。${poller.running ? heartbeat?.verdict || "等待首次巡檢" : ""} · ${localTime(heartbeat?.last_success_ts)}`)}
        ${poller.last_error ? `<p class="notice notice-err break">${esc(poller.last_error)}</p>` : ""}
        <div class="btn-row" data-write-only>
          <button type="button" class="btn btn-danger" id="server-stop">關閉控制台</button>
        </div>
      </div>`;
    if (state.tab === "settings" && poller.stopping) settingsTimer = setTimeout(() => loadSettings(true), 2000);
  } catch (e) {
    root.innerHTML = `<div class="notice notice-err">讀取設定失敗：${esc(e.message)}</div>`;
  }
}

document.addEventListener("click", async (ev) => {
  const t = ev.target.closest("button");
  if (!t) return;
  if (t.dataset.tab) { setTab(t.dataset.tab); return; }
  try {
    if (t.dataset.doneCheck) {
      await api("/api/settings", { method: "PATCH", body: { done_check: t.dataset.doneCheck } });
      toast("已更新完工回執模式");
      state.loaded.settings = false; loadSettings();
    } else if (t.id === "overview-refresh") {
      await loadOverview(true);
    } else if (t.dataset.lane || t.id === "filter-reset") {
      filter = filter === t.dataset.lane ? "" : t.dataset.lane || "";
      renderMilestones();
    } else if (t.id === "autostart-toggle" || t.id === "poller-toggle") {
      const enabled = t.getAttribute("aria-checked") !== "true";
      const path = t.id === "autostart-toggle" ? "/api/autostart" : "/api/runtime/poller";
      t.disabled = true;
      try {
        const result = await api(path, { method: "POST", body: { enabled } });
        const wd = result.autostart?.watchdog;
        if (wd && (wd.error || wd.installed !== enabled)) toast(wd.error || wd.reason || "看門狗設定未同步", "err");
        else toast(`${t.getAttribute("aria-label")}已${enabled ? "開啟" : "關閉"}`);
      } finally {
        await loadSettings();
      }
    } else if (t.id === "server-stop") {
      if (state.armed !== "server-stop") { arm(t, "server-stop", "再按一次確認關閉"); return; }
      disarm();
      await api("/api/server/stop", { method: "POST", body: {} });
      toast("控制台已關閉，可直接關掉這個分頁", "info");
    } else if (t.id === "health-run") {
      loadHealth();
    } else if (t.dataset.memKind) {
      state.memKind = t.dataset.memKind; renderMemory();
    } else if (t.dataset.memForget) {
      await memAction(t, "forget", t.dataset.memForget);
    } else if (t.dataset.memSupersede) {
      await memAction(t, "supersede", t.dataset.memSupersede);
    } else if (t.id === "mem-search-clear") {
      $("#mem-q").value = ""; state.memSearch = null; renderMemory();
    }
  } catch (e) {
    toast(e.message, "err");
  }
});

// ---------- 健康診斷 ----------
async function loadHealth() {
  const root = $("#health-root");
  root.innerHTML = '<p class="muted">檢查中…（約數秒）</p>';
  try {
    const d = await api("/api/doctor");
    const c = d.counts || {};
    const rows = (d.rows || []).slice().sort((a, b) => ["fail", "warn", "unknown", "ok"].indexOf(a.status) - ["fail", "warn", "unknown", "ok"].indexOf(b.status));
    const label = { ok: "正常", warn: "注意", fail: "失敗", unknown: "未知" };
    root.innerHTML = `
      <div class="card">
        <div class="stat-row">
          ${["fail", "warn", "unknown", "ok"].map((s) => `<div class="stat stat-${s}"><b>${Number(c[s] || 0)}</b><span>${label[s]}</span></div>`).join("")}
        </div>
      </div>
      <div class="card list-card">
        ${rows.map((r) => `
          <div class="hrow">
            <span class="badge badge-${esc(r.status)}">${esc(label[r.status] || r.status)}</span>
            <div class="hrow-main">
              <div class="hrow-title">${esc(r.area)}${r.agent ? `｜${esc(r.agent)}` : ""}｜${esc(r.item)}</div>
              ${r.detail ? `<div class="muted small break">${esc(r.detail)}</div>` : ""}
            </div>
          </div>`).join("") || '<p class="muted">沒有檢查項目。</p>'}
      </div>`;
  } catch (e) {
    root.innerHTML = `<div class="notice notice-err">健檢失敗：${esc(e.message)}</div>`;
  }
}

// ---------- 記憶瀏覽 ----------
async function loadMemoryProjects() {
  const root = $("#mem-root");
  try {
    const d = await api("/api/memory");
    const sel = $("#mem-project");
    if (d.registry_corrupt) {
      sel.innerHTML = ""; sel.disabled = true;
      root.innerHTML = `<div class="notice notice-err">${esc(d.error || "專案名冊讀不懂")}：不猜領域，記憶頁不讀也不寫。修好名冊後重新整理。</div>`;
      return;
    }
    if (d.isolated) {
      sel.innerHTML = ""; sel.disabled = true;
      root.innerHTML = `<div class="notice notice-info">${esc(d.reason || "記憶已隔離")}</div>`;
      return;
    }
    const projects = d.projects || [];
    if (!projects.length) {
      sel.innerHTML = ""; sel.disabled = true;
      root.innerHTML = '<p class="muted">還沒有登記任何專案。在專案資料夾裡跑 <code>omnikit-mem init</code> 或寫第一條記憶就會出現。</p>';
      return;
    }
    sel.disabled = false;
    sel.innerHTML = projects.map((p) => `<option value="${esc(p.id)}">${esc(p.id)}（${esc(p.domain || "personal")}）${p.has_memory ? "" : "・尚無記憶"}</option>`).join("");
    state.memProject = projects[0].id;
    sel.value = state.memProject;
    await loadMemory();
  } catch (e) {
    root.innerHTML = `<div class="notice notice-err">讀取記憶失敗：${esc(e.message)}</div>`;
  }
}

async function loadMemory() {
  const root = $("#mem-root");
  if (!state.memProject) return;
  root.innerHTML = '<p class="muted">載入中…</p>';
  try {
    state.memView = await api(`/api/memory/${encodeURIComponent(state.memProject)}`);
    state.memSearch = null;
    renderMemory();
  } catch (e) {
    root.innerHTML = `<div class="notice notice-err">讀取記憶失敗：${esc(e.message)}</div>`;
  }
}

function memItem(r, { snippet = false } = {}) {
  const st = r.status || "active";
  const who = r.kind === "decision" ? (r.by === "user" ? "使用者拍板" : "agent 提案") : (r.by_label || (r.label ? "agent" : "使用者"));
  const actions = r.editable && st !== "superseded" ? `
      <div class="btn-row" data-write-only>
        <button type="button" class="btn btn-sm" data-mem-supersede="${esc(r.id)}">標成已取代</button>
        <button type="button" class="btn btn-sm btn-danger" data-mem-forget="${esc(r.id)}">忘掉</button>
      </div>` : (r.editable ? `
      <div class="btn-row" data-write-only>
        <button type="button" class="btn btn-sm btn-danger" data-mem-forget="${esc(r.id)}">忘掉</button>
      </div>` : "");
  return `
    <article class="mem-item${st === "superseded" ? " is-superseded" : ""}" data-mem-id="${esc(r.id)}">
      <div class="mem-meta">
        <span class="badge">${esc(r.kind_label || r.kind)}</span>
        <span class="badge badge-${st === "active" ? "ok" : "muted"}">${esc(STATUS_LABEL[st] || st)}</span>
        ${r.label ? `<span class="badge badge-warn">${esc(r.label)}</span>` : ""}
        <code class="mem-id">${esc(r.id)}</code>
      </div>
      ${r.title ? `<div class="mem-title">${esc(r.title)}</div>` : ""}
      <div class="mem-body break">${esc(snippet ? r.snippet : r.body)}</div>
      <dl class="mem-facts">
        <div><dt>日期</dt><dd>${esc(r.date || "—")}</dd></div>
        ${snippet ? "" : `<div><dt>對話</dt><dd><code>${esc(r.session ? r.session.slice(0, 12) : "—")}</code></dd></div>`}
        ${snippet ? "" : `<div><dt>誰寫的</dt><dd>${esc(who)}</dd></div>`}
        ${r.domain ? `<div><dt>領域</dt><dd>${esc(r.domain)}</dd></div>` : ""}
        ${r.superseded_by ? `<div><dt>取代者</dt><dd><code>${esc(r.superseded_by)}</code></dd></div>` : ""}
      </dl>
      ${actions}
    </article>`;
}

function renderMemory() {
  disarm();
  const v = state.memView;
  const root = $("#mem-root");
  if (!v) return;
  const counts = v.counts || {};
  const opt = v.optional || {};
  const ls = v.last_start || {};
  const list = (v.lists || {})[state.memKind] || [];
  const searchBlock = state.memSearch ? `
    <div class="card">
      <div class="row-between wrap"><h2>搜尋「${esc(state.memSearch.query)}」：${state.memSearch.results.length} 筆</h2>
        <button type="button" class="btn btn-sm" id="mem-search-clear">清除搜尋</button></div>
      <div class="mem-list" id="mem-search-results">
        ${state.memSearch.results.map((r) => memItem(r, { snippet: true })).join("") || (state.memSearch.indexReady ? '<p class="muted">查無符合的記憶（只搜這個專案、這個領域）。</p>' : `<p class="muted">這個專案的搜尋索引還沒建立（網頁查詢不寫檔）。在終端機跑 <code>omnikit-mem reindex -p ${esc(state.memProject)}</code> 後再搜。</p>`)}
      </div>
    </div>` : "";
  root.innerHTML = `
    ${searchBlock}
    <div class="card">
      <div class="seg" role="tablist" aria-label="記憶種類">
        ${KINDS.map(([k, label]) => `<button type="button" class="seg-btn" role="tab" data-mem-kind="${k}" aria-pressed="${k === state.memKind}">${label} <span class="count">${Number(counts[k] || 0)}</span></button>`).join("")}
      </div>
      <p class="muted small">領域：${esc(v.domain || "personal")}（只顯示這個領域寫下的記憶）${state.memKind === "decision" ? "｜決策唯讀：改要使用者拍板後跑 <code>omnikit-mem decide --supersedes</code>" : ""}</p>
      <div class="mem-list" id="mem-list">${list.map((r) => memItem(r)).join("") || '<p class="muted">這一類還沒有記憶。</p>'}</div>
    </div>
    <div class="card">
      <h2>上一場開場實際注入</h2>
      ${ls.recorded ? `<p class="muted small">${esc(ls.date)}｜${esc(ls.provider || "auto")}｜對話 <code>${esc((ls.session || "").slice(0, 12))}</code>｜${Number(ls.bytes)} bytes</p>
        <pre class="inject" id="mem-last-start">${esc(ls.text)}</pre>` : `<p class="muted" id="mem-last-start-empty">${ls.has_session ? "上一場沒有記錄到開場注入（該場開場沒有注入，或是本版之前的對話）。" : "還沒有任何一場對話的紀錄。"}</p>`}
      <details class="next-preview"${ls.recorded ? "" : " open"}>
        <summary>下一場開場會注入的內容（預覽，非上一場實錄，${Number(ls.next_preview_bytes || 0)} bytes）</summary>
        <pre class="inject">${esc(ls.next_preview || "（目前沒有可注入的內容）")}</pre>
      </details>
    </div>
    <div class="card">
      <h2>記憶選配層 <span class="badge badge-warn">${esc(opt.status || "實驗中")}</span> <span class="badge">${opt.enabled_any ? "已開啟部分功能" : "預設關閉"}</span></h2>
      <dl class="kv">
        <dt>摘要提煉驅動</dt><dd>${esc(opt.driver || "default")}</dd>
        <dt>備用帳號 CLI</dt><dd>${opt.spare_cli ? "開" : "關"}${opt.work_domain_spare_forbidden ? "（工作領域硬禁止）" : ""}</dd>
        <dt>本機模型</dt><dd>${opt.local_model ? "開" : "關"}</dd>
        <dt>語意搜尋</dt><dd>${opt.semantic ? `開（${esc(opt.semantic_provider)}）` : "關"}</dd>
      </dl>
      <p class="muted small">唯讀摘要；要改請在終端機跑 <code>omnikit-mem optional set …</code>。</p>
    </div>`;
}

async function memAction(btn, action, id) {
  const key = `${action}:${id}`;
  if (state.armed !== key) {
    arm(btn, key, action === "forget" ? "再按一次確認忘掉" : "再按一次確認取代");
    return;
  }
  disarm();
  const res = await api(`/api/memory/${encodeURIComponent(state.memProject)}/${action}`, { method: "POST", body: { doc_id: id } });
  toast(action === "forget" ? `已忘掉 ${res.doc_id}` : `${res.doc_id} 已標成已取代`);
  const q = state.memSearch ? state.memSearch.query : "";
  await loadMemory();
  if (q) await runSearch(q);
}

async function runSearch(q) {
  const res = await api(`/api/memory/${encodeURIComponent(state.memProject)}/search?q=${encodeURIComponent(q)}`);
  state.memSearch = { query: res.query, results: res.results || [], indexReady: res.index_ready !== false };
  renderMemory();
}

$("#mem-project").addEventListener("change", (ev) => { state.memProject = ev.target.value; state.memSearch = null; loadMemory(); });
$("#mem-search-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const q = $("#mem-q").value.trim();
  if (!q) { state.memSearch = null; renderMemory(); return; }
  try { await runSearch(q); } catch (e) { toast(e.message, "err"); }
});

// ---------- 啟動 ----------
async function boot() {
  try {
    const s = await api("/api/session");
    state.token = s.token || null;
    state.writable = !!s.writable;
  } catch (_e) {
    state.writable = false;
  }
  document.body.classList.toggle("is-readonly", !state.writable);
  $("#readonly-banner").hidden = state.writable;
  $("#mode-meta").textContent = state.writable ? "本機" : "唯讀";
  setTab((location.hash || "").replace("#", "") || "overview");
}
window.addEventListener("hashchange", () => setTab((location.hash || "").replace("#", "")));
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
boot();
