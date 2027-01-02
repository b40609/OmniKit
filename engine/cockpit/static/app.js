// OmniKit 開發地圖 × 控制台（D-20261215-02 / D-20261215-04）：
// :3780 預設首頁為 CatOS v2 煙燻玻璃開發地圖（純唯讀 GET /api/devmap），
// 既有三頁（環境設定、健康診斷、記憶瀏覽）收進頂欄「更多」並保留 URL hash 直達。
"use strict";

const LEGACY_TABS = ["settings", "health", "memory"];
const ALL_VIEWS = ["devmap", ...LEGACY_TABS];
const KINDS = [["decision", "決策"], ["pitfall", "踩坑"], ["summary", "收尾摘要"]];
const STATUS_LABEL = { active: "現役", superseded: "已取代", proposed: "待確認", retracted: "已撤回", forgotten: "已忘掉" };

const state = {
  token: null,
  writable: false,
  view: "devmap",
  loaded: {},
  memProject: "",
  memKind: "pitfall",
  memView: null,
  memSearch: null,
  armed: "",
  armedBtn: null,
  // 開發地圖狀態
  devmap: null,
  detailCache: {},
  detailSeq: 0,
  loadingDetail: false,
  activeProject: "",
  surface: "explore",
  persp: "daily",
  selected: "spine",
  simDecided: false,
  hillFilter: "all",
  density: window.innerWidth <= 640 ? "compact" : "detail",
};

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
// 單引號安全跳脫：在 PowerShell 與 POSIX Shell 中皆抑制 $()、`` 與變數展開，防貼上指令注入
function psQuote(v, maxLen = 160) {
  const clean = String(v ?? "").replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maxLen);
  return `'${clean.replace(/'/g, "''")}'`;
}
function buildDeferCommand(pid, text) {
  return `uv run engine/scripts/inbox.py considered-add --project ${psQuote(pid, 80)} --text ${psQuote(text, 160)} --reason '暫緩'`;
}
function localTime(value) {
  const date = new Date(value);
  return value && Number.isFinite(+date) ? date.toLocaleString("zh-TW", { hour12: false }) : "尚無紀錄";
}
function safeThreadUrl(v) {
  const s = String(v || "").trim();
  return /^(?:t3-thread|t3):\/\/|^https:\/\/app\.t3\.codes\/|^http:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\//i.test(s) ? s : "";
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
  clearTimeout(toastTimer);
  el.className = `notice notice-${kind}`;
  if (kind === "err") {
    el.setAttribute("role", "alert");
    el.innerHTML = `<div class="row-between wrap"><span>${esc(msg)}</span><button type="button" class="v2-mini-btn" id="toast-close">關閉</button></div>`;
    el.hidden = false;
    return;
  }
  el.setAttribute("role", "status");
  el.textContent = msg;
  el.hidden = false;
  toastTimer = setTimeout(() => { el.hidden = true; }, 2500);
}

async function copyText(text, label = "已複製") {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    toast(label);
  } catch (_e) {
    toast("瀏覽器未授權剪貼簿，請手動複製", "info");
  }
}

function closePopover() {
  const pop = $("#more-popover");
  const btn = $("#more-btn");
  if (pop && !pop.hidden) {
    pop.hidden = true;
    btn.setAttribute("aria-expanded", "false");
  }
}

// ---------- 視圖路由（首頁開發地圖 ＋ 更多三頁直達） ----------
function setView(view) {
  if (!ALL_VIEWS.includes(view)) view = "devmap";
  disarm();
  closePopover();
  state.view = view;
  const isDevmap = view === "devmap";
  $("#view-devmap").hidden = !isDevmap;
  for (const t of LEGACY_TABS) $(`#tab-${t}`).hidden = t !== view;

  // 開發地圖專屬頂欄控制項在切到三頁時收起以保持乾淨
  $("#devmap-proj-wrap").hidden = !isDevmap;
  $("#surface-seg").hidden = !isDevmap;
  $("#density-btn").hidden = !isDevmap;
  $("#devmap-refresh").hidden = !isDevmap;

  document.querySelectorAll("[data-tab], [data-view]").forEach((b) => {
    const target = b.dataset.tab || b.dataset.view;
    if (target === view) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });

  const wantedHash = isDevmap ? "#devmap" : `#${view}`;
  if (location.hash !== wantedHash && (location.hash || !isDevmap)) {
    history.replaceState(null, "", wantedHash);
  }
  $("#main-scroll").scrollTop = 0;
  clearTimeout(settingsTimer);

  if (isDevmap) {
    if (!state.loaded.devmap) {
      state.loaded.devmap = true;
      loadDevmap();
      if (state.writable) loadAdvice();
    } else {
      requestAnimationFrame(renderWires);
    }
  } else if (view === "settings" || !state.loaded[view]) {
    state.loaded[view] = true;
    ({ settings: loadSettings, health: loadHealth, memory: loadMemoryProjects })[view]();
  }
}

// 本機工具建議與開發地圖分開載入。只有本機面板能建立週檢紀錄。
let adviceTimer;
let adviceDue = Infinity;
let adviceLoading = false;
let adviceProject;
const adviceLabels = { cached: "僅快取", disable: "建議停用", compare: "還沒比過", inactive: "已停用", keep: "保留", try: "試用", skip: "先不裝" };
// 只在完整建議實際可見後記住摘要，避免保存本機工具名稱。
let adviceObserver;
const adviceBody = $("#advice-body");
document.addEventListener("visibilitychange", () => {
  if (document.hidden) adviceObserver?.disconnect();
  else adviceObserver?.observe(adviceBody);
});
async function showAdvice(panel, rows) {
  try {
    const key = "omnikit.advice.seen";
    const items = rows.map(({ id, name, action, reason, evidence }) =>
      JSON.stringify([id, name, action, reason, evidence])).sort();
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(items)));
    const signature = Array.from(new Uint8Array(digest)).join(".");
    panel.open = localStorage.getItem(key) !== signature;
    if (!panel.open) return;
    adviceObserver = new IntersectionObserver(([entry], observer) => {
      if (observer !== adviceObserver || !entry.isIntersecting) return;
      if (document.hidden || !panel.open || !adviceBody.getClientRects().length) return;
      observer.disconnect();
      adviceObserver = null;
      try { localStorage.setItem(key, signature); } catch { /* 保持展開 */ }
    });
    if (!document.hidden) adviceObserver.observe(adviceBody);
  } catch {
    panel.open = true;
  }
}
function trialRow(t) {
  const btn = (op, label) => `<button type="button" class="v2-mini-btn" data-advice-op="trial-${op}" data-id="${esc(t.key)}">${label}</button>`;
  const ready = t.status === "ready";
  const due = t.status === "due";
  const state = ready ? "用途重複" : due ? "試停到期" : t.status === "kept" ? "繼續停用" : "試停中";
  const actions = ready ? btn("start", "試停兩週") : btn("restore", "復原") +
    (due ? btn("keep", "繼續停") + btn("extend", "再試兩週") : "");
  return `<div class="advice-row"><span>${state}</span><strong>${esc(t.id)}</strong>
    <span>${esc(t.agent)} · 由 ${esc(t.keeper)} 接手。${esc(t.loss)}
    ${ready ? (t.blocked ? "" : "已核對雙方全文，本機掃描未見引用。") : "開始 " + esc(t.started)}
    ${due ? "<strong>少了它有沒有差？</strong>" : t.due ? "回顧 " + esc(t.due) : ""}
    ${t.blocked ? esc(t.blocked) : actions + " 重新載入技能或開新對話後生效。"}</span></div>`;
}

function renderPriorities(body, report) {
  const byId = new Map(report.sets.map(r => [r.id, r]));
  const ordered = report.top.map(id => byId.get(id));
  const cost = n => n == null ? "未能估算" : "約 " + n + " token";
  const entry = r => {
    const details = r.skills.filter(s => s.state === "開著").map(s =>
      esc(s.name + " · " + s.chars + " 字 · " + cost(s.tokens))).join("<br>");
    return `<div class="advice-row">
      <span>${esc(r.action)}</span><strong>${esc(r.id)}</strong>
      <span>${esc([r.states.join("／"), r.group, r.reason].filter(Boolean).join(" · "))}
      ${r.action === "留著" ? "" : "<br>" + esc(r.usage)}
      <span class="advice-cost">
      ${details ? `<details><summary>每次開場 ${cost(r.tokens)}</summary>${details}</details>` : ""}
      ${r.compare_id ? `<button type="button" class="v2-mini-btn" data-advice-op="compare" data-id="${esc(r.compare_id)}">比較（0 額度）</button>` : ""}
      </span>
      ${r.can_disable ? `<br>名冊依據 · ${esc(r.catalog_reason)} <button type="button" class="v2-mini-btn" data-advice-op="disable" data-id="${esc(r.id)}">依名冊手動停用</button>`
        : r.action === "建議停用" ? "請在助手設定手動關閉，保留檔案。" : ""}
      </span></div>`;
  };
  body.insertAdjacentHTML("afterbegin", `
    ${(report.trials || []).map(trialRow).join("")}
    <strong>優先處理 ${ordered.length} 套</strong>
    ${report.partial ? "部分設定讀取失敗，暫不建議停用。" : ""}
    <div>只在本機統計最近 30／90 天的呼叫次數與最後日期，不保存或上傳對話。自動載入可能沒有紀錄。
      <button type="button" class="v2-mini-btn" data-advice-op="counts" data-count="${report.consent ? "no" : "yes"}">${report.consent ? "清除本次統計" : "同意讀取紀錄，只統計這一次"}</button></div>
    <div>描述成本取單一設定目錄最高估值。用途相近只代表值得比較。</div>
    ${ordered.map(entry).join("")}
    <details><summary>其餘 ${report.sets.length - ordered.length} 套 · 暫存殘留 ${report.residue.length} 項</summary>
      ${report.sets.filter(r => !report.top.includes(r.id)).map(entry).join("")}
      ${esc(report.residue.join("、"))}</details>`);
}

async function loadAdvice(project = adviceProject, countCalls = false) {
  if (!state.writable || adviceLoading) return;
  adviceLoading = true;
  adviceObserver?.disconnect();
  adviceObserver = null;
  clearTimeout(adviceTimer);
  const panel = $("#tool-advice");
  const picker = $("#advice-project");
  const button = $("#advice-refresh");
  const body = adviceBody;
  const warning = $("#advice-warning");
  panel.hidden = false;
  button.disabled = picker.disabled = true;
  button.textContent = "檢查中…";
  body.setAttribute("aria-busy", "true");
  try {
    const result = await api("/api/recommendations", { method: "POST", body: { project, count_calls: countCalls } });
    const { agents, projects, changes, compared, partial } = result;
    const rows = [...result.rows, ...(result.registered || [])].map(r =>
      r.unrated && r.action === "keep" ? { ...r, action: "compare" } : r);
    adviceProject = result.project || undefined;
    picker.replaceChildren(...projects.map(p => new Option(p.name, p.id, false, p.id === result.project)));
    $("#advice-picker").hidden = !projects.length;
    $("#advice-agents").textContent = (projects.length ? "" : "尚未找到專案 · ") +
      (agents.join("、") || "尚未找到助手");
    $("#advice-summary").textContent = Object.entries(adviceLabels)
      .filter(([key]) => rows.some(r => r.action === key))
      .map(([key, label]) => label + " " + rows.filter(r => r.action === key).length).join("　");
    const empty = agents.length ? "沒有適合加裝的工具，可切換參考專案再看。"
      : "請確認 Codex、Claude Code 或 Antigravity 已完成設定，再按「重新檢查」。";
    body.innerHTML = rows.length ? rows.map(r =>
      `<div class="advice-row" data-action="${esc(r.action)}">
        <span>${adviceLabels[r.action]}</span><strong>${esc(r.name)}</strong>
        <span>${esc([r.state, ...(r.purposes || []), r.reason].filter(Boolean).join(" · "))}
          ${partial ? "" : r.toggle ? `<button type="button" class="v2-mini-btn" data-advice-op="${esc(r.toggle)}" data-id="${esc(r.id)}">${r.toggle === "undo" ? "復原" : "停用"}</button>`
            : r.action === "compare" ? `<button type="button" class="v2-mini-btn" data-advice-op="compare" data-id="${esc(r.id)}">比較（0 額度）</button>` : ""}
        </span></div>`).join("") : `<p>${empty}</p>`;
    const priorities = result.priorities;
    if (priorities) {
      renderPriorities(body, priorities);
      $("#advice-summary").textContent = "優先處理 " + priorities.top.length + " 套　" + $("#advice-summary").textContent;
    }
    const day = value => new Date(value).toLocaleDateString("zh-TW");
    const summary = changes.length ? changes.map(c => esc(c)).join("<br>")
      : (compared ? "這週沒有需要調整的建議。" : "已記下本週結果，供下次比較。");
    warning.textContent = partial
      ? result.warning || "部分工具設定讀取失敗，這次不更新週檢紀錄。請檢查設定後重試。"
      : "";
    $("#advice-week").innerHTML = partial ? "" : `<strong>${compared ? "本週變化" : "每週重查"}</strong> ${summary}
         <div>上次 ${day(result.checked)}　下次 ${day(result.next)} · 面板未開時，下次開啟補查。只提供建議，不會安裝或移除工具。</div>`;
    if (!partial) {
      $("#advice-week").insertAdjacentHTML("beforeend",
        `<div>${esc(result.source)} · 每週只讀官方公開名冊，不傳本機清單。
          <button type="button" class="v2-mini-btn" data-advice-op="updates" data-enable="${!result.updates_enabled}">
          ${result.updates_enabled ? "關閉名冊更新" : "開啟名冊更新"}</button></div>`);
    }
    const trials = priorities?.trials || [];
    const dueTrials = trials.filter(t => t.status === "due");
    if (dueTrials.length) $("#advice-summary").prepend("試停到期 " + dueTrials.length + " 套　");
    if (!partial) {
      if (countCalls) panel.open = true;
      else await showAdvice(panel, rows.concat(priorities?.top.map(id => ({ id, action: "priority" })) || [],
        trials.map(t => ({ id: t.key, action: t.status, evidence: t.due, reason: t.blocked }))));
    }
    adviceDue = partial ? Date.now() + 3600000 : Date.parse(result.next);
    for (const t of trials) {
      if (t.status === "paused") adviceDue = Math.min(adviceDue, Date.parse(t.due + "T00:00:00"));
    }
  } catch (error) {
    if (adviceProject) picker.value = adviceProject;
    $("#advice-week").textContent = "";
    warning.textContent = "無法更新建議。" + error.message;
    adviceDue = Date.now() + 3600000;
  } finally {
    body.removeAttribute("aria-busy");
    button.disabled = picker.disabled = adviceLoading = false;
    button.textContent = "重新檢查";
    adviceTimer = setTimeout(() => loadAdvice(), Math.max(60000, adviceDue - Date.now()));
  }
}
$("#tool-advice").addEventListener("click", async e => {
  const button = e.target.closest("[data-advice-op]");
  if (!button || adviceLoading || button.disabled) return;
  const { adviceOp: op, id, enable } = button.dataset;
  if (op === "counts") return loadAdvice(adviceProject, button.dataset.count === "yes");
  button.disabled = true;
  try {
    const reply = await api("/api/recommendations/action", {
      method: "POST", body: { project: adviceProject, op, id, intent: op === "disable" ? "catalog" : undefined, enabled: enable === "true" }
    });
    if (op === "compare") {
      button.replaceWith(...reply.comparison.split("\n").flatMap(line => [document.createElement("br"), line]));
    } else {
      await loadAdvice();
    }
  } catch (error) {
    $("#advice-week").textContent = "操作未完成。" + error.message;
  } finally {
    button.disabled = false;
  }
});
$("#advice-project").addEventListener("change", e => loadAdvice(e.target.value));
$("#advice-refresh").addEventListener("click", () => loadAdvice($("#advice-project").value || undefined));
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() >= adviceDue) loadAdvice();
});

// ---------- 開發地圖：資料載入與純唯讀預演試算 ----------
function currentProjectMap() {
  if (!state.devmap || !state.devmap.projects) return null;
  return state.devmap.projects[state.activeProject] || null;
}

function pickInitialProject(dm) {
  const ids = Object.keys(dm.projects || {});
  if (!ids.length) return "";
  const qp = new URLSearchParams(location.search).get("project");
  if (qp) {
    const hit = ids.find((id) => id.toLowerCase() === qp.toLowerCase());
    if (hit) return hit;
  }
  if (state.activeProject && dm.projects[state.activeProject]) return state.activeProject;
  const fq = (dm.zoom0 && dm.zoom0.focus_queue) || [];
  if (fq.length && dm.projects[fq[0].project_id]) return fq[0].project_id;
  const okHit = ids.find((id) => id.toLowerCase() === "omnikit");
  return okHit || ids[0];
}

async function loadDevmap({ forceRefresh = false } = {}) {
  const summary = $("#focus-summary");
  summary.textContent = forceRefresh ? "正在重新整理開發地圖投影…" : "正在讀取本機唯讀開發地圖投影…";
  try {
    const q = new URLSearchParams({ worktrees: "0", breadth: "0" });
    if (forceRefresh && state.writable) q.set("refresh", "1");
    const dm = await api(`/api/devmap?${q.toString()}`);
    state.devmap = dm;
    if (forceRefresh) state.detailCache = {};
    state.activeProject = pickInitialProject(dm);
    syncDevmapUI();
    if (state.activeProject) {
      await loadProjectDetail(state.activeProject, { forceRefresh });
    }
  } catch (e) {
    summary.innerHTML = `<span class="v2-focus-stat warn">讀取開發地圖失敗：${esc(e.message)}</span>`;
    $("#inspector").innerHTML = `<div class="notice notice-err">無法取得 <code>/api/devmap</code>：${esc(e.message)}</div>`;
  }
}

async function loadProjectDetail(pid, { forceRefresh = false } = {}) {
  if (!pid || !state.devmap) return;
  const cached = state.detailCache[pid];
  if (!forceRefresh && cached) {
    state.devmap.projects[pid] = cached;
    syncDevmapUI();
    return;
  }
  const seq = ++state.detailSeq;
  state.loadingDetail = true;
  renderFooterMeta();
  try {
    const q = new URLSearchParams({ project: pid, worktrees: "1", breadth: "1" });
    if (forceRefresh && state.writable) q.set("refresh", "1");
    const res = await api(`/api/devmap?${q.toString()}`);
    if (seq !== state.detailSeq) return;
    const pmap = res && res.projects && res.projects[pid];
    if (pmap) {
      state.detailCache[pid] = pmap;
      state.devmap.projects[pid] = pmap;
      if (res.capabilities) {
        state.devmap.capabilities = { ...state.devmap.capabilities, ...res.capabilities };
      }
      if (res.generated_at) state.devmap.generated_at = res.generated_at;
    }
  } catch (e) {
    if (seq === state.detailSeq) toast(`補載 ${pid} 拓撲與廣度資料失敗：${e.message}`, "err");
  } finally {
    if (seq === state.detailSeq) {
      state.loadingDetail = false;
      syncDevmapUI();
    }
  }
}

function computeSimulation(pmap) {
  const spine = (pmap && pmap.spine) || { nodes: [], edges: [], ready_frontier: [], cycles: [] };
  const frontierSet = new Set(spine.ready_frontier || []);
  const doneSet = new Set((spine.nodes || []).filter((n) => n.status === "done").map((n) => n.id));
  const simDone = new Set([...doneSet, ...frontierSet]);
  const unlocked = [];
  for (const n of spine.nodes || []) {
    if (simDone.has(n.id)) continue;
    if ((n.missing_depends || []).length) continue;
    const deps = n.depends_on || [];
    if (deps.length && deps.every((d) => simDone.has(d))) {
      unlocked.push(n.id);
    }
  }
  return {
    released: [...frontierSet],
    unlocked,
    completesSpec: (spine.nodes || []).length > 0 && simDone.size === (spine.nodes || []).length,
  };
}

function buildCapabilityModel(pmap) {
  const meta = pmap.meta || {};
  const hill = pmap.hill || { side: "uphill", x: 20, source: "lane_fallback", reason: "" };
  const spine = pmap.spine || { source: "none", active_spec_id: null, nodes: [], edges: [], ready_frontier: [], cycles: [] };
  const par = pmap.parallel || { threads: [], worktrees: [], stale_worktrees_count: 0, file_conflicts: [] };
  const depth = pmap.depth || { isolated: false, decisions: [], pitfalls: [], considered: [], floorplan: { available: false } };
  const br = pmap.breadth || { omnikeep_status: "unavailable", omnikeep_matches: [], ai_branches: [], ledger_stats: null };
  const rd = pmap.readiness || {
    external_check_needed: false, block_reasons: [], pending_decisions: [], open_critiques: [],
    frontier_checks: [], can_do_now: [], next_owner: null, next_text: "",
  };

  const detailReady = Boolean(state.detailCache[meta.id]);
  const doneCnt = (spine.nodes || []).filter((n) => n.status === "done").length;
  const totalCnt = (spine.nodes || []).length;
  const prs = (par.threads || []).reduce((acc, t) => acc + Number(t.open_pr_count || 0), 0);
  const sideLabel = hill.side === "downhill" ? "下坡執行" : "上坡探索";
  const hasBlock = rd.block_reasons.length > 0 || rd.pending_decisions.length > 0 || meta.lane === "blocked_on_me";

  // 01 狀態與進度（感知入口・左上）
  const statusNode = {
    id: "status",
    idx: "01",
    loc: "左上 · 感知入口",
    name: "狀態與進度",
    tone: hasBlock ? "warn" : (meta.stale ? "warn" : "ok"),
    stLabel: hasBlock ? "有待決" : (meta.stale ? "資料較舊" : "運作中"),
    rows: [
      { k: "山丘進度", v: `${sideLabel} x=${hill.x}${totalCnt ? ` · ${doneCnt}/${totalCnt}` : ""}`, cls: hill.side === "downhill" ? "up" : "gold", mono: true },
      { k: "對話與 PR", v: `${par.threads.length} 活躍對話 · ${prs} PR`, cls: rd.block_reasons.length ? "amber" : "", mono: false },
    ],
    spec: spine.active_spec_id || (spine.source === "now" ? "NOW.md 步驟" : "尚未建立規格"),
    source: hill.source || "snapshot",
    fact: hill.reason || "依既有快照唯讀投影",
    next: rd.block_reasons[0] || rd.pending_decisions[0] || rd.next_text || "目前無緊急阻塞訊號",
    desc: `專案「${meta.name || meta.id}」目前位於${sideLabel}區段（x=${hill.x}），由本機唯讀快照與狀態板直接投影，不消耗模型額度。`,
  };

  // 02 廣度與缺口（感知入口・左下）
  const matches = br.omnikeep_matches || [];
  const drafts = (br.ai_branches || []).filter((b) => b.state === "draft");
  const brIsolated = depth.isolated || br.omnikeep_status === "isolated";
  const brGap = !brIsolated && !matches.length && !drafts.length && (br.omnikeep_status !== "ok" || detailReady);
  const breadthNode = {
    id: "breadth",
    idx: "02",
    loc: "左下 · 廣度探索",
    name: "廣度與缺口",
    tone: brIsolated ? "gap" : (brGap ? "gap" : "ok"),
    stLabel: brIsolated ? "盲審隔離" : (state.loadingDetail && !detailReady ? "讀取中" : (brGap ? "待開拓" : `${matches.length + drafts.length} 線索`)),
    rows: [
      { k: "OmniKeep", v: brIsolated ? "盲審已隔離" : (br.omnikeep_status === "ok" ? `${matches.length} 筆配對` : (state.loadingDetail && !detailReady ? "載入中…" : "未接通")), cls: matches.length ? "gold" : "", mono: false },
      { k: "AI 草稿分支", v: brIsolated ? "已遮罩" : `${drafts.length} 筆待評估`, cls: drafts.length ? "up" : "", mono: false },
    ],
    spec: "devmap-branches.jsonl",
    source: br.omnikeep_status === "ok" ? "OmniKeep + 草稿" : "本機草稿檔",
    fact: br.ledger_stats ? `帳本已內化 ${br.ledger_stats.internalized} / 駁回 ${br.ledger_stats.dismissed}` : (brIsolated ? "盲審隔離啟用中" : "零模型自動觸發"),
    next: drafts.length ? `待評估：${drafts[0].title}` : (matches.length ? `靈感：${matches[0].title}` : "尚未建立廣度草稿，維持日常靜默"),
    desc: brIsolated
      ? "偵測到盲審或記憶隔離旗標，已自動遮罩私人 OmniKeep 與 AI 分支草稿，嚴守零外洩邊界。"
      : "集中呈現 OmniKeep 近期靈感配對與按需產生的 AI 長分支草稿；未接通時以虛線空地誠實標示。",
  };

  // 03 規格與前沿（決策中樞・中央）— 外部前提不明必標「待確認」絕不誤報可派工
  const frontierChecks = rd.frontier_checks || [];
  const hasCycle = (spine.cycles || []).length > 0;
  const needsConfirm = frontierChecks.some((fc) => fc.status === "needs_confirmation") || rd.external_check_needed;
  const firstFrontier = frontierChecks[0] || null;
  const sim = computeSimulation(pmap);

  // 沒有節點、或還有節點沒完成，都不能顯示「已全數通過」
  const allDone = totalCnt > 0 && doneCnt === totalCnt;
  let spineTone = allDone ? "ok" : "gap";
  let spineSt = allDone ? "已全數通過" : (totalCnt ? "尚未完成" : "尚無規格");
  let spineRow1 = allDone ? `全部 ${totalCnt} 項已完成` : (totalCnt ? `還有 ${totalCnt - doneCnt} 項未完成` : "尚無結構化節點");
  let spineRow1Cls = allDone ? "up" : "";
  let spineNext = totalCnt && !allDone ? "目前沒有可推進的前沿，請核對未完成項目" : "無待確認前沿";
  let spineDesc = "依據 Spec DAG 顯式依賴與波次推導，結合 NOW.md 待決項與 Worktree 衝突進行防誤放行核對。";

  if (hasCycle) {
    spineTone = "warn";
    spineSt = "環狀相依";
    spineRow1 = `偵測到 ${spine.cycles.length} 組循環依賴`;
    spineRow1Cls = "amber";
    spineNext = "須先解開循環依賴，禁止自動放行";
  } else if (state.simDecided && (frontierChecks.length || needsConfirm)) {
    spineTone = "sim";
    spineSt = "預演・未寫入";
    spineRow1 = sim.completesSpec
      ? `模擬放行 ${sim.released.join(" / ") || "目前前沿"} → 規格 100%`
      : `模擬放行 ${sim.released.join(" / ") || "前提"} → 解鎖 ${sim.unlocked.join(" / ") || "下階段"}`;
    spineRow1Cls = "gold";
    spineNext = "【未寫入預演】關閉開關即可還原真實狀態";
    spineDesc = "【預演試算（未寫入・0 Token）】假設目前待確認前提與前沿已拍板放行後的下游影響預覽；不會改動任何檔案。";
  } else if (needsConfirm) {
    spineTone = "warn";
    spineSt = "待確認";
    spineRow1 = firstFrontier ? `${firstFrontier.node_id}｜外部前提待確認` : `${rd.pending_decisions.length || rd.block_reasons.length} 項前提待確認`;
    spineRow1Cls = "amber";
    spineNext = (firstFrontier && firstFrontier.reasons[0]) || rd.pending_decisions[0] || rd.block_reasons[0] || "請先核對外部前提，切勿誤判可派工";
    spineDesc = "結構化相依欄位不足以證明外部定案與環境條件齊備；已鎖定為「待確認」防誤放行，右側同步列出現在就能先做的工作。";
  } else if (frontierChecks.length) {
    spineTone = "ok";
    spineSt = "相依已滿足";
    spineRow1 = `${frontierChecks.map((f) => f.node_id).slice(0, 2).join(" / ")} 就緒`;
    spineRow1Cls = "up";
    spineNext = `人工核對後可推進：${firstFrontier.title}`;
  }

  const spineNode = {
    id: "spine",
    idx: "03",
    loc: "中央 · 決策中樞",
    name: "規格與前沿",
    tone: spineTone,
    stLabel: spineSt,
    rows: [
      { k: "前沿核對", v: spineRow1, cls: spineRow1Cls, mono: false },
      { k: "規格進度", v: totalCnt ? `${doneCnt}/${totalCnt} 通過 · ${spine.source}` : "無規格節點", cls: doneCnt === totalCnt && totalCnt > 0 ? "up" : "", mono: true },
    ],
    spec: spine.active_spec_id || (spine.source === "now" ? "NOW.md 回退路徑" : "未立項"),
    source: `spine (${spine.source})`,
    fact: `節點 ${totalCnt} · 邊 ${(spine.edges || []).length} · 環 ${(spine.cycles || []).length}`,
    next: spineNext,
    desc: spineDesc,
  };

  // 04 平行開發（執行沉澱・右上）
  const conflicts = par.file_conflicts || [];
  const wts = par.worktrees || [];
  const wtStatus = par.worktree_scan_status || "ok";
  const wtWarn = wtStatus === "partial_error" || wtStatus === "error";
  const wtSkipped = wtStatus === "skipped";
  const canDoCnt = (rd.can_do_now || []).length;
  const parTone = conflicts.length || wtWarn ? "warn" : "ok";
  const parSt = conflicts.length
    ? `${conflicts.length} 同檔衝突`
    : (wtWarn ? "掃描異常" : ((state.loadingDetail && !detailReady) || wtSkipped ? "掃描中" : (canDoCnt ? `可先做 ${canDoCnt}` : "無衝突")));
  const parallelNode = {
    id: "parallel",
    idx: "04",
    loc: "右上 · 執行分流",
    name: "平行開發",
    tone: parTone,
    stLabel: parSt,
    rows: [
      { k: "Worktree", v: (!detailReady && state.loadingDetail) || wtSkipped ? "掃描本機 Worktree…" : (wtWarn ? `${wts.length} 活躍 · ${Number(par.worktree_scan_errors || 1)} 掃描失敗` : `${wts.length} 活躍 · ${conflicts.length} 衝突`), cls: conflicts.length || wtWarn ? "amber" : "up", mono: false },
      { k: "降噪摺疊", v: `已摺疊 ${Number(par.stale_worktrees_count || 0)} 舊審殘留`, cls: "", mono: false },
    ],
    spec: "devmap.py::parallel",
    source: `git worktree (${wtStatus}) + T3`,
    fact: `${par.threads.length} 對話 · ${wts.length} 活躍 WT（摺疊 ${Number(par.stale_worktrees_count || 0)}）`,
    next: conflicts.length
      ? `衝突檔：${conflicts[0].file}（${conflicts[0].worktrees.join(" / ")}）`
      : (wtWarn ? "部分 Worktree 狀態掃描失敗，衝突結果未完整核實" : (canDoCnt ? `可先推進：${rd.can_do_now[0].label}` : "無跨 Worktree 同檔衝突")),
    desc: conflicts.length
      ? `偵測到 ${conflicts.length} 個檔案同時在多個活躍 Worktree 有未提交修改，建議先對齊避免合併衝突。`
      : (wtWarn ? "部分 Worktree 執行唯讀 git status 失敗或逾時，已保守標記待確認，絕不假設零衝突。" : "即時盤點活躍 Worktree、未結案對話樹與同檔修改預警，並自動摺疊乾淨的歷史審查殘留目錄。"),
  };

  // 05 決策與記憶（執行沉澱・右下）
  const decCnt = (depth.decisions || []).length;
  const pitCnt = (depth.pitfalls || []).length;
  const conCnt = (depth.considered || []).length;
  const memoryNode = {
    id: "memory",
    idx: "05",
    loc: "右下 · 證據沉澱",
    name: "決策與記憶",
    tone: depth.isolated ? "gap" : "ok",
    stLabel: depth.isolated ? "盲審隔離" : `${decCnt} 定案`,
    rows: [
      { k: "決策 / 踩坑", v: depth.isolated ? "盲審已隔離" : `${decCnt} / ${pitCnt} 筆`, cls: decCnt ? "gold" : "", mono: true },
      { k: "已擱置項目", v: depth.isolated ? "已遮罩" : `${conCnt} 筆 · ${depth.floorplan && depth.floorplan.available ? "含架構圖" : "無架構圖"}`, cls: "", mono: false },
    ],
    spec: "omnikit-mem · considered",
    source: depth.isolated ? "isolated" : "status/<project>/{decisions,pitfalls}",
    fact: depth.isolated ? "零記憶注入與讀取" : `現役 ${decCnt} 決策 · ${pitCnt} 踩坑 · ${conCnt} 擱置`,
    next: depth.decisions && depth.decisions[0] ? `最新定案：${depth.decisions[0].title}` : "尚無現役結構化定案",
    desc: depth.isolated
      ? "盲審或隔離模式啟動中，本專案記憶已完全遮罩，不讀取任何歷史決策與踩坑。"
      : "所有開發地圖上的判斷都可回溯至現役決策、踩坑筆記與已擱置紀錄，也可直接切到「記憶瀏覽」檢視全文。",
  };

  const nodes = { status: statusNode, breadth: breadthNode, spine: spineNode, parallel: parallelNode, memory: memoryNode };
  const spineGapOrWarn = spineTone === "warn";
  const parWarn = conflicts.length > 0;

  const perspectives = {
    all: {
      title: "固定能力版圖（2C）",
      tone: spineGapOrWarn || parWarn ? "warn" : "ok",
      stLabel: "共 5 項",
      active: new Set(["status", "breadth", "spine", "parallel", "memory"]),
      edges: [
        { from: "status", to: "spine", label: hasBlock ? "待決訊號" : "狀態匯入", gap: false, warn: hasBlock },
        { from: "spine", to: "parallel", label: state.simDecided ? "預演放行" : (needsConfirm ? "待確認" : "放行"), gap: false, warn: needsConfirm && !state.simDecided },
        { from: "parallel", to: "memory", label: "證據沉澱", gap: false, warn: false },
        { from: "breadth", to: "spine", label: brGap ? "未接通" : "靈感匯入", gap: brGap, warn: brGap },
      ],
      mobileChain: ["狀態與進度", "→", `規格與前沿（${spineSt}）`, "→", "平行開發", "→", "決策與記憶"],
      desc: "五項能力座標固定（左感知入口、中決策中樞、右執行沉澱）建立空間記憶；點任意節點於下方查一手證據。",
      kv: [
        ["目前規格", spine.active_spec_id || spine.source, ""],
        ["前沿核對", spineSt, spineTone === "warn" ? "amber" : (spineTone === "sim" ? "gold" : "up")],
        ["Worktree 衝突", conflicts.length ? `${conflicts.length} 項衝突` : "0 同檔衝突", conflicts.length ? "amber" : "up"],
        ["可先推進", `${canDoCnt} 項無阻塞工作`, canDoCnt ? "up" : ""],
      ],
    },
    daily: {
      title: "日常拍板旅程",
      tone: spineGapOrWarn || parWarn ? "warn" : "ok",
      stLabel: needsConfirm ? "有待確認" : "已接通",
      active: new Set(["status", "spine", "parallel", "memory"]),
      edges: [
        { from: "status", to: "spine", label: "觸發", gap: false, warn: hasBlock },
        { from: "spine", to: "parallel", label: state.simDecided ? "預演放行" : (needsConfirm ? "待確認" : "放行"), gap: false, warn: needsConfirm && !state.simDecided },
        { from: "parallel", to: "memory", label: "沉澱", gap: false, warn: false },
      ],
      mobileChain: ["狀態與進度", "→", `規格與前沿（${spineSt}）`, "→", "平行開發", "→", "決策與記憶"],
      desc: "平常先看待決訊號與前沿核對；前提不明時鎖定「待確認」絕不誤派工，同時對照右側可先推進的平行分支。",
      kv: [
        ["前沿狀態", spineSt, spineTone === "warn" ? "amber" : "up"],
        ["待決定數", `${rd.pending_decisions.length} 件`, rd.pending_decisions.length ? "amber" : "up"],
        ["可並行項", `${canDoCnt} 項可先做`, canDoCnt ? "up" : ""],
        ["模型消耗", "0 Token（純本機唯讀）", ""],
      ],
    },
    spec: {
      title: "規格路徑與前沿（Spec DAG）",
      tone: spineGapOrWarn ? "warn" : "ok",
      stLabel: totalCnt ? `${doneCnt}/${totalCnt}` : "無規格",
      active: new Set(["status", "spine", "parallel"]),
      edges: [
        { from: "status", to: "spine", label: "進度對帳", gap: false, warn: false },
        { from: "spine", to: "parallel", label: state.simDecided ? "模擬解鎖" : (needsConfirm ? "前提待確認" : "前沿就緒"), gap: needsConfirm && !state.simDecided, warn: needsConfirm && !state.simDecided },
      ],
      mobileChain: ["狀態對帳", "→", `Spec 前沿（${spineSt}）`, needsConfirm && !state.simDecided ? "⇢ 待確認" : "→", "平行開發"],
      desc: "檢查 Spec DAG 顯式相依、環檢測與 Ready Frontier，同時套用外部前提核對規則防止僅依相依欄位誤報可開始。",
      kv: [
        ["結構來源", spine.source, ""],
        ["前沿節點", (spine.ready_frontier || []).join(", ") || "無", needsConfirm ? "amber" : "up"],
        ["循環依賴", `${(spine.cycles || []).length} 組`, hasCycle ? "amber" : "up"],
        ["外部核對", needsConfirm ? "須人工確認前提" : "未見阻塞條件", needsConfirm ? "amber" : "up"],
      ],
    },
    parallel: {
      title: "無須等我（現在就能先做）",
      tone: parWarn ? "warn" : "ok",
      stLabel: parWarn ? `${conflicts.length} 衝突` : `${canDoCnt} 項可先做`,
      active: new Set(["parallel", "memory", "status"]),
      edges: [
        { from: "parallel", to: "memory", label: "獨立沉澱", gap: parWarn, warn: parWarn },
      ],
      mobileChain: [`平行開發（${canDoCnt} 項可先做）`, "→", "決策與記憶", "｜", "狀態監看"],
      desc: "即使中央前沿尚未拍板，右側所有無同檔衝突的平行分支、活躍對話與記憶複核仍可立即推進。",
      kv: [
        ["現在可做", canDoCnt ? rd.can_do_now.map((x) => x.label).slice(0, 2).join(" · ") : "無獨立分支", canDoCnt ? "up" : ""],
        ["同檔衝突", conflicts.length ? `${conflicts.length} 檔衝突` : "0 同檔衝突", conflicts.length ? "amber" : "up"],
        ["舊審摺疊", `${Number(par.stale_worktrees_count || 0)} 個乾淨殘留`, ""],
        ["執行邊界", "純唯讀試算・不自動派工", ""],
      ],
    },
  };

  return { nodes, perspectives, sim, needsConfirm, canDoCnt, conflicts, doneCnt, totalCnt };
}

function renderFocusBar(dm) {
  const counts = (dm.zoom0 && dm.zoom0.counts) || {};
  const fq = (dm.zoom0 && dm.zoom0.focus_queue) || [];
  const caps = dm.capabilities || {};
  const sum = $("#focus-summary");
  sum.innerHTML = `
    <span class="v2-focus-stat v2-num">${Number(counts.total || 0)}</span> 專案
    <span>·</span>
    <span class="v2-focus-stat ${counts.blocked ? "warn" : ""} v2-num">${Number(counts.blocked || 0)}</span> 阻塞待決
    <span>·</span>
    <span class="v2-num">${Number(counts.active_threads || 0)}</span> 活躍對話
    <span>·</span>
    <span class="v2-num">${Number(counts.open_prs || 0)}</span> 開放 PR
    ${caps.memory_isolated ? '<span class="v2-tag amber">盲審隔離中</span>' : ""}
  `;

  const chips = $("#focus-chips");
  if (!fq.length) {
    chips.innerHTML = '<span class="v2-sub-note">今日無緊急阻塞專案</span>';
    return;
  }
  chips.innerHTML = fq.slice(0, 5).map((item) => {
    const active = item.project_id === state.activeProject;
    const prog = item.done != null && item.total ? ` ${item.done}/${item.total}` : "";
    const url = safeThreadUrl(item.primary_t3_url);
    const linkHtml = url ? `<a class="v2-thread-link" href="${esc(url)}" aria-label="開啟 ${esc(item.name || item.project_id)} 主線對話">開啟 ↗</a>` : "";
    return `<span class="v2-focus-item"><button type="button" class="v2-chip is-warn${active ? " is-active" : ""}" data-pick-project="${esc(item.project_id)}" title="${esc(item.summary || "")}"><i></i><span>${esc(item.name || item.project_id)}</span><span class="v2-num">${esc(prog)}</span></button>${linkHtml}</span>`;
  }).join("");
}

function renderProjectSelector(dm) {
  const sel = $("#devmap-project");
  const ids = Object.keys(dm.projects || {});
  if (!ids.length) {
    sel.innerHTML = '<option value="">尚無專案</option>';
    sel.disabled = true;
    return;
  }
  sel.disabled = false;
  const fqSet = new Set(((dm.zoom0 && dm.zoom0.focus_queue) || []).map((f) => f.project_id));
  sel.innerHTML = ids.map((id) => {
    const p = dm.projects[id];
    const tag = fqSet.has(id) ? "・待決" : "";
    return `<option value="${esc(id)}">${esc((p.meta && p.meta.name) || id)}${tag}</option>`;
  }).join("");
  sel.value = state.activeProject;
}

function renderHillPanel(dm) {
  const panel = $("#hill-panel");
  const hills = (dm.zoom0 && dm.zoom0.hill_chart) || [];
  if (state.surface !== "explore" || hills.length <= 1) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  document.querySelectorAll("[data-hill-filter]").forEach((b) => {
    b.dataset.active = String(b.dataset.hillFilter === state.hillFilter);
  });
  const isDeferred = (h) => h.block_tier === "stale_pending" || h.block_tier === "active_deferred";
  const isBlocked = (h) => h.lane === "blocked_on_me" || h.block_tier === "urgent_blocked";

  let mainRows = hills;
  let deferredRows = [];
  if (state.hillFilter === "all") {
    mainRows = hills.filter((h) => !isDeferred(h) || isBlocked(h));
    deferredRows = hills.filter((h) => isDeferred(h) && !isBlocked(h));
  } else if (state.hillFilter === "blocked") {
    mainRows = hills.filter((h) => isBlocked(h));
  } else if (state.hillFilter === "pending") {
    mainRows = hills.filter((h) => isDeferred(h));
  } else if (state.hillFilter === "active") {
    mainRows = hills.filter((h) => !isBlocked(h) && !isDeferred(h));
  }

  const renderCard = (h) => {
    const active = h.project_id === state.activeProject;
    const isUp = h.side === "uphill";
    const pctNum = h.pct != null ? Math.max(0, Math.min(100, Number(h.pct))) : null;
    const prog = h.done != null && h.total ? `${h.done}/${h.total}${pctNum != null ? ` (${pctNum}%)` : ""}` : "—";
    const badgeCls = isBlocked(h) ? "amber" : (isUp ? "" : "up");
    return `
      <button type="button" class="v2-hill-row${active ? " is-active" : ""}" data-pick-project="${esc(h.project_id)}">
        <div class="v2-item-top">
          <span class="v2-item-title">${esc(h.name || h.project_id)}</span>
          <span class="v2-tag ${badgeCls}">${isUp ? "上坡" : "下坡"} ${esc(prog)}</span>
        </div>
        <div class="v2-hill-bar" aria-hidden="true">
          <span class="v2-hill-dot${isUp ? " is-uphill" : ""}" style="left:${Math.max(5, Math.min(95, Number(h.x || 50)))}%"></span>
        </div>
        <div class="v2-item-sub">${esc(h.reason || "")}</div>
      </button>`;
  };

  $("#hill-count").textContent = `${mainRows.length}${deferredRows.length ? ` (+${deferredRows.length} 擱置)` : ""} / ${hills.length} 專案`;
  $("#hill-list").innerHTML = mainRows.length
    ? mainRows.map(renderCard).join("")
    : '<div class="v2-item"><span class="v2-item-sub">此篩選條件目前沒有專案。</span></div>';

  const fold = $("#hill-deferred-wrap");
  if (deferredRows.length) {
    fold.hidden = false;
    $("#hill-deferred-summary").textContent = `陳年擱置／暫緩（${deferredRows.length} 專案，點擊展開）`;
    $("#hill-deferred-list").innerHTML = deferredRows.map(renderCard).join("");
  } else {
    fold.hidden = true;
    $("#hill-deferred-list").innerHTML = "";
  }
}

function renderNodes(model) {
  const p = model.perspectives[state.persp];
  const focusKeep = new Set(["status", "spine", "parallel"]);
  Object.keys(model.nodes).forEach((id) => {
    const el = document.getElementById(`node-${id}`);
    if (!el) return;
    const d = model.nodes[id];
    const inP = state.persp === "all" || p.active.has(id);
    const inF = state.surface !== "focus" || focusKeep.has(id);

    el.className = "v2-node"
      + (d.tone === "warn" ? " is-warn" : "")
      + (d.tone === "gap" ? " is-gap" : "")
      + (state.selected === id ? " is-selected" : "")
      + (!inP ? " is-dim" : "")
      + (inP && !inF ? " is-hidden-focus" : "");

    el.innerHTML = `
      <div class="v2-node-top">
        <span class="v2-node-id">
          <span class="v2-idx">${esc(d.idx)}</span>
          <span class="v2-node-name">${esc(d.name)}</span>
        </span>
        <span class="v2-status" data-tone="${esc(d.tone)}"><i></i>${esc(d.stLabel)}</span>
      </div>
      <div class="v2-rows">
        ${d.rows.map((r) => `
          <div class="v2-row">
            <span class="v2-rk">${esc(r.k)}</span>
            <span class="v2-rv ${r.cls} ${r.mono ? "v2-num" : ""}">${esc(r.v)}</span>
          </div>`).join("")}
      </div>`;
  });
}

function renderMobileFlow(model) {
  const el = $("#mobile-flow");
  const chain = model.perspectives[state.persp].mobileChain || [];
  el.innerHTML = chain.map((t) => {
    if (t === "→") return '<span class="mf-a">→</span>';
    if (t.includes("待確認") || t.includes("斷點") || t.includes("衝突") || t.includes("尚未")) return `<span class="mf-g">${esc(t)}</span>`;
    if (t === "｜") return '<span style="opacity:.28">｜</span>';
    return `<span class="mf-n">${esc(t)}</span>`;
  }).join("");
}

function renderWires() {
  const pmap = currentProjectMap();
  if (!pmap || state.view !== "devmap") return;
  const stage = $("#stage");
  const svg = $("#wire-svg");
  if (!stage || !svg) return;
  const sr = stage.getBoundingClientRect();
  if (sr.width <= 0 || window.innerWidth <= 640) {
    svg.innerHTML = "";
    return;
  }

  const nodeIds = ["status", "breadth", "spine", "parallel", "memory"];
  const rects = {};
  for (const id of nodeIds) {
    const el = document.getElementById(`node-${id}`);
    if (!el) return;
    const r = el.getBoundingClientRect();
    rects[id] = {
      l: r.left - sr.left,
      r: r.right - sr.left,
      t: r.top - sr.top,
      b: r.bottom - sr.top,
      cx: (r.left + r.right) / 2 - sr.left,
      cy: (r.top + r.bottom) / 2 - sr.top,
    };
  }

  function geom(fromId, toId) {
    const a = rects[fromId];
    const b = rects[toId];
    if (Math.abs(a.cx - b.cx) < 24) {
      return { d: `M ${a.cx} ${a.b} L ${a.cx} ${b.t}`, p1: [a.cx, a.b], p2: [a.cx, b.t], lx: a.cx, ly: (a.b + b.t) / 2 };
    }
    const ltr = a.cx < b.cx;
    const x1 = ltr ? a.r : a.l;
    const x2 = ltr ? b.l : b.r;
    let y1 = a.cy;
    let y2 = b.cy;
    if (toId === "spine") y2 = fromId === "status" ? b.cy - 10 : b.cy + 10;
    if (fromId === "spine") y1 = (toId === "status" || toId === "parallel") ? a.cy - 10 : a.cy + 10;
    const midX = (x1 + x2) / 2;
    const d = `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`;
    return { d, p1: [x1, y1], p2: [x2, y2], lx: midX, ly: (y1 + y2) / 2 };
  }

  const model = buildCapabilityModel(pmap);
  const chipFill = "rgba(11, 14, 20, 0.88)";
  const basePairs = [["status", "spine", false], ["spine", "parallel", false], ["parallel", "memory", false], ["breadth", "spine", true]];
  let out = basePairs.map(([f, t, isGap]) => {
    const g = geom(f, t);
    return `<path d="${g.d}" fill="none" stroke="rgba(255,255,255,0.12)" stroke-width="1.15" ${isGap ? 'stroke-dasharray="4 4"' : ""}/>`;
  }).join("");

  const activeEdges = model.perspectives[state.persp].edges.filter((e) => state.surface !== "focus" || e.from === "spine" || e.to === "spine");
  out += activeEdges.map((e) => {
    const g = geom(e.from, e.to);
    const isAmber = e.gap || e.warn;
    const col = isAmber ? "#df9452" : "#d4b272";
    const txtCol = isAmber ? "#f0b16b" : "#ebd29e";
    const dash = e.gap ? 'stroke-dasharray="4 4"' : "";
    const w = Math.max(40, e.label.length * 10.5 + 14);
    const sheen = !e.gap
      ? `<path d="${g.d}" fill="none" stroke="${isAmber ? "rgba(223,148,82,0.22)" : "rgba(212,178,114,0.22)"}" stroke-width="4.2" stroke-linecap="round"/>`
      : "";
    return `
      <g>
        ${sheen}
        <path d="${g.d}" fill="none" stroke="${col}" stroke-width="1.55" stroke-linecap="round" ${dash}/>
        <circle cx="${g.p1[0]}" cy="${g.p1[1]}" r="2.5" fill="${chipFill}" stroke="${col}" stroke-width="1.35"/>
        <circle cx="${g.p2[0]}" cy="${g.p2[1]}" r="2.7" fill="${col}"/>
        <rect x="${g.lx - w / 2}" y="${g.ly - 9}" width="${w}" height="18" rx="6" fill="${chipFill}" stroke="${col}" stroke-opacity="0.48" stroke-width="0.9"/>
        <text x="${g.lx}" y="${g.ly + 3.4}" text-anchor="middle" font-family="IBM Plex Sans,PingFang TC,Microsoft JhengHei,sans-serif" font-size="10" font-weight="500" fill="${txtCol}">${esc(e.label)}</text>
      </g>`;
  }).join("");

  svg.setAttribute("viewBox", `0 0 ${sr.width} ${sr.height}`);
  svg.innerHTML = out;
}

function renderInspectorDetails(pmap, model, nodeId) {
  const pid = (pmap.meta && pmap.meta.id) || state.activeProject;
  const spine = pmap.spine || {};
  const par = pmap.parallel || {};
  const depth = pmap.depth || {};
  const br = pmap.breadth || {};
  const rd = pmap.readiness || {};

  if (nodeId === "spine" || !nodeId) {
    const checkMap = Object.fromEntries((rd.frontier_checks || []).map((fc) => [fc.node_id, fc]));
    const simReleased = new Set(model.sim.released || []);
    const simUnlocked = new Set(model.sim.unlocked || []);

    const dagHtml = (spine.nodes || []).length
      ? (spine.nodes || []).map((n) => {
          const fc = checkMap[n.id];
          let tagCls = "";
          let tagTxt = n.status;
          let itemCls = "";
          if (n.status === "done") {
            tagCls = "up";
            tagTxt = "已通過";
          } else if (state.simDecided && simReleased.has(n.id)) {
            tagCls = "gold";
            tagTxt = "預演放行・未寫入";
            itemCls = " is-sim";
          } else if (state.simDecided && simUnlocked.has(n.id)) {
            tagCls = "gold";
            tagTxt = "預演解鎖・未寫入";
            itemCls = " is-sim";
          } else if (fc && fc.status === "needs_confirmation") {
            tagCls = "amber";
            tagTxt = "待確認";
            itemCls = " is-warn";
          } else if (n.status === "ready") {
            tagCls = "up";
            tagTxt = "相依已滿足";
          } else {
            tagCls = "";
            tagTxt = (n.missing_depends || []).length ? "缺少依賴" : "受阻";
          }
          const depsTxt = (n.depends_on || []).length ? `相依：${n.depends_on.join(", ")}` : "起點節點";
          const warnReason = fc && fc.reasons && fc.reasons.length
            ? `<div class="v2-item-sub" style="color:var(--v2-amber-bright)">外部前提待確認：${esc(fc.reasons.join("；"))}</div>`
            : "";
          const evTxt = n.evidence ? `<div class="v2-item-sub">證據：${esc(n.evidence)}</div>` : "";
          const seed = `針對 ${pid} 處理規格項 ${n.id}「${n.title}」：請先逐一核實外部前提與現有測試，確認無誤後開獨立 worktree 執行。`;
          const deferCmd = buildDeferCommand(pid, `${n.id} ${n.title}`);
          const actBar = n.status !== "done" ? `
            <div class="v2-item-actions">
              <button type="button" class="v2-mini-btn gold" data-copy="${esc(seed)}" data-copy-label="已複製啟動種子（未寫入）">複製啟動種子</button>
              <button type="button" class="v2-mini-btn" data-write-only data-devmap-defer="${esc(n.id)}" data-defer-text="${esc(`${n.id}：${n.title}`)}">擱置</button>
              <button type="button" class="v2-mini-btn readonly-only" data-copy="${esc(deferCmd)}" data-copy-label="已複製擱置短指令">複製擱置指令</button>
            </div>` : "";
          return `
            <div class="v2-item${itemCls}">
              <div class="v2-item-top">
                <span class="v2-item-title"><span class="v2-num">${esc(n.id)}</span> · ${esc(n.title)}</span>
                <span class="v2-tag ${tagCls}">${esc(tagTxt)}</span>
              </div>
              <div class="v2-item-sub">${esc(depsTxt)}${(n.missing_depends || []).length ? ` · 未知依賴：${esc(n.missing_depends.join(", "))}` : ""}</div>
              ${warnReason}${evTxt}${actBar}
            </div>`;
        }).join("")
      : '<div class="v2-item"><span class="v2-item-sub">目前沒有結構化規格節點。</span></div>';

    const canDoHtml = (rd.can_do_now || []).length
      ? (rd.can_do_now || []).map((c) => `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(c.label)}</span>
              <span class="v2-tag up">現在可先做</span>
            </div>
            <div class="v2-item-sub">${esc(c.detail)}</div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">目前無其他已登記且無衝突的獨立平行工作。</span></div>';

    const pendList = [...(rd.pending_decisions || []), ...(rd.block_reasons || [])];
    const pendHtml = pendList.length
      ? pendList.slice(0, 5).map((p) => `<div class="v2-item is-warn"><span class="v2-item-sub" style="color:var(--v2-amber-bright)">${esc(p)}</span></div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">目前未偵測到待決項或阻塞訊號。</span></div>';

    return `
      <div class="v2-detail-grid">
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>Spec DAG 與前沿核對</span><span class="v2-num">${esc(spine.active_spec_id || spine.source || "")}</span></div>
          <div class="v2-list">${dagHtml}</div>
        </div>
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>不卡前提、現在就能先做</span><span class="v2-num">${(rd.can_do_now || []).length}</span></div>
          <div class="v2-list">${canDoHtml}</div>
          <div class="v2-detail-head" style="margin-top:4px"><span>待確認前提與阻塞訊號</span><span class="v2-num">${pendList.length}</span></div>
          <div class="v2-list">${pendHtml}</div>
        </div>
      </div>`;
  }

  if (nodeId === "parallel") {
    const conflicts = par.file_conflicts || [];
    const wts = par.worktrees || [];
    const threads = par.threads || [];
    const confHtml = conflicts.length
      ? conflicts.map((cf) => `
          <div class="v2-item is-warn">
            <div class="v2-item-top">
              <span class="v2-item-title v2-num">${esc(cf.file)}</span>
              <span class="v2-tag amber">同檔衝突</span>
            </div>
            <div class="v2-item-sub">牽涉 Worktree：${esc((cf.worktrees || []).join(" · "))}</div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">跨 Worktree 0 個同檔未提交衝突。</span></div>';

    const wtHtml = wts.length
      ? wts.slice(0, 8).map((w) => `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title v2-num">${esc(w.branch || (w.detached ? "detached HEAD" : w.path))}</span>
              <span class="v2-tag ${w.dirty_count ? "amber" : "up"}">${w.dirty_count ? `${w.dirty_count} 變更` : "乾淨"}</span>
            </div>
            <div class="v2-item-sub v2-num">${esc(w.head || "")}${w.changed_files && w.changed_files.length ? ` · ${esc(w.changed_files.slice(0, 3).join(", "))}` : ""}</div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">尚無活躍 Worktree（或正在補載）。</span></div>';

    const thHtml = threads.length
      ? threads.map((t) => {
          const url = safeThreadUrl(t.link);
          const openHtml = url ? `<a class="v2-thread-link" href="${esc(url)}" aria-label="開啟 ${esc(t.title || t.thread_id)}">開啟 ↗</a>` : "";
          return `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(t.title || t.thread_id)}</span>
              <span class="v2-item-right">${openHtml}<span class="v2-tag ${t.is_mainline ? "gold" : ""}">${esc(t.is_mainline ? "主線" : (t.status || "對話"))}</span></span>
            </div>
            <div class="v2-item-sub">${esc(t.model || "")}${t.open_pr_count ? ` · 開放 PR ${t.open_pr_count}` : ""}${t.status_tag ? ` · ${esc(t.status_tag)}` : ""}</div>
          </div>`;
        }).join("")
      : '<div class="v2-item"><span class="v2-item-sub">此專案目前無未結案 T3 對話。</span></div>';

    return `
      <div class="v2-detail-grid">
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>同檔衝突預警</span><span class="v2-num">${conflicts.length}</span></div>
          <div class="v2-list">${confHtml}</div>
          <div class="v2-detail-head" style="margin-top:4px"><span>活躍 Worktree（已摺疊 ${Number(par.stale_worktrees_count || 0)} 舊審）</span><span class="v2-num">${wts.length}</span></div>
          <div class="v2-list">${wtHtml}</div>
        </div>
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>未結案 T3 對話拓撲</span><span class="v2-num">${threads.length}</span></div>
          <div class="v2-list">${thHtml}</div>
        </div>
      </div>`;
  }

  if (nodeId === "memory") {
    if (depth.isolated) {
      return '<div class="v2-detail-grid"><div class="v2-detail-col is-full"><div class="v2-item is-warn"><span class="v2-item-sub">目前處於盲審／記憶隔離模式，所有決策、踩坑與擱置紀錄均已遮罩。</span></div></div></div>';
    }
    const decHtml = (depth.decisions || []).length
      ? (depth.decisions || []).slice(0, 6).map((d) => `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(d.title)}</span>
              <span class="v2-tag gold">${esc(d.date || "")}</span>
            </div>
            <div class="v2-item-sub">${d.revisit_when ? `改判條件：${esc(d.revisit_when)}` : esc(d.id)}</div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">尚無現役決策紀錄。</span></div>';

    const pitHtml = (depth.pitfalls || []).length
      ? (depth.pitfalls || []).slice(0, 5).map((p) => `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(p.title)}</span>
              <span class="v2-tag amber">${esc(p.date || "")}</span>
            </div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">尚無現役踩坑筆記。</span></div>';

    const conHtml = (depth.considered || []).length
      ? (depth.considered || []).slice(0, 5).map((c) => `
          <div class="v2-item">
            <div class="v2-item-title">${esc(c.text)}</div>
            <div class="v2-item-sub">${esc(c.reason || "已擱置")}${c.revisit_when ? ` · 重審：${esc(c.revisit_when)}` : ""}</div>
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">尚無擱置紀錄。</span></div>';

    return `
      <div class="v2-detail-grid">
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>現役決策依據</span><button type="button" class="v2-mini-btn" data-tab="memory">開記憶瀏覽</button></div>
          <div class="v2-list">${decHtml}</div>
        </div>
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>近期踩坑與已擱置</span><span class="v2-num">${(depth.pitfalls || []).length} / ${(depth.considered || []).length}</span></div>
          <div class="v2-list">${pitHtml}${conHtml}</div>
        </div>
      </div>`;
  }

  if (nodeId === "breadth") {
    if (depth.isolated || br.omnikeep_status === "isolated") {
      return '<div class="v2-detail-grid"><div class="v2-detail-col is-full"><div class="v2-item is-warn"><span class="v2-item-sub">盲審隔離模式已遮罩 OmniKeep 廣度靈感與 AI 草稿分支。</span></div></div></div>';
    }
    const matches = br.omnikeep_matches || [];
    const branches = br.ai_branches || [];
    const mHtml = matches.length
      ? matches.map((m) => `
          <div class="v2-item">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(m.title)}</span>
              <span class="v2-tag gold">score ${Number(m.score || 0)}</span>
            </div>
            <div class="v2-item-sub">${esc((m.lenses || []).join(" · ") || (m.repos || []).join(", ") || m.id)}</div>
            <div class="v2-item-actions">
              <button type="button" class="v2-mini-btn gold" data-copy="${esc(m.prompt_seed || m.title)}" data-copy-label="已複製探索種子">複製啟動種子</button>
              <button type="button" class="v2-mini-btn" data-write-only data-devmap-defer="${esc(m.id)}" data-defer-text="${esc(m.title)}">擱置</button>
              <button type="button" class="v2-mini-btn readonly-only" data-copy="${esc(buildDeferCommand(pid, m.title))}" data-copy-label="已複製擱置短指令">複製擱置指令</button>
            </div>
          </div>`).join("")
      : `<div class="v2-item"><span class="v2-item-sub">${br.omnikeep_status === "ok" ? "近 7 日尚無配對靈感。" : "本機未接通 OmniKeep（公開核心優雅降級）。"}</span></div>`;

    const bHtml = branches.length
      ? branches.map((b) => `
          <div class="v2-item${b.state === "rejected" ? "" : " is-sim"}">
            <div class="v2-item-top">
              <span class="v2-item-title">${esc(b.title)}</span>
              <span class="v2-tag ${b.state === "draft" ? "gold" : ""}">${esc(b.state)}</span>
            </div>
            <div class="v2-item-sub">${esc(b.why || "無備註")}</div>
            ${b.state === "draft" ? `
              <div class="v2-item-actions">
                <button type="button" class="v2-mini-btn gold" data-copy="${esc(b.prompt_seed || b.title)}" data-copy-label="已複製分支種子">複製啟動種子</button>
                <button type="button" class="v2-mini-btn" data-write-only data-devmap-defer="${esc(b.id)}" data-defer-text="${esc(b.title)}">擱置</button>
                <button type="button" class="v2-mini-btn danger" data-write-only data-devmap-reject-branch="${esc(b.id)}" data-reject-title="${esc(b.title)}">不要</button>
                <button type="button" class="v2-mini-btn readonly-only" data-copy="${esc(`請在 ${pid} 駁回 AI 分支草稿 ${b.id}（${b.title}）`)}" data-copy-label="已複製駁回短指令">複製駁回指令</button>
              </div>` : ""}
          </div>`).join("")
      : '<div class="v2-item"><span class="v2-item-sub">尚未建立 AI 長分支草稿（按需觸發，日常零模型消耗）。</span></div>';

    return `
      <div class="v2-detail-grid">
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>OmniKeep 廣度配對</span><span class="v2-num">${matches.length}</span></div>
          <div class="v2-list">${mHtml}</div>
        </div>
        <div class="v2-detail-col">
          <div class="v2-detail-head"><span>AI 長分支草稿</span><span class="v2-num">${branches.length}</span></div>
          <div class="v2-list">${bHtml}</div>
        </div>
      </div>`;
  }

  // status 節點細節
  const crits = rd.open_critiques || [];
  const decs = rd.pending_decisions || [];
  return `
    <div class="v2-detail-grid">
      <div class="v2-detail-col">
        <div class="v2-detail-head"><span>待使用者決定</span><span class="v2-num">${decs.length}</span></div>
        <div class="v2-list">
          ${decs.length ? decs.map((d) => `<div class="v2-item is-warn"><span class="v2-item-sub" style="color:var(--v2-amber-bright)">${esc(d)}</span></div>`).join("") : '<div class="v2-item"><span class="v2-item-sub">目前無待使用者決定事項。</span></div>'}
        </div>
      </div>
      <div class="v2-detail-col">
        <div class="v2-detail-head"><span>不滿意待改</span><span class="v2-num">${crits.length}</span></div>
        <div class="v2-list">
          ${crits.length ? crits.map((c) => `<div class="v2-item"><span class="v2-item-sub">${esc(c)}</span></div>`).join("") : '<div class="v2-item"><span class="v2-item-sub">目前無未關閉的不滿意待改項目。</span></div>'}
        </div>
      </div>
    </div>`;
}

function renderInspector(pmap, model) {
  const el = $("#inspector");
  let topHtml = "";
  if (state.selected && model.nodes[state.selected]) {
    const d = model.nodes[state.selected];
    topHtml = `
      <div class="v2-ins-summary">
        <div class="v2-ins-left">
          <div class="v2-ins-top">
            <span class="v2-idx">${esc(d.idx)}</span>
            <span class="v2-ins-title">${esc(d.name)}</span>
            <span class="v2-status" data-tone="${esc(d.tone)}"><i></i>${esc(d.stLabel)}</span>
            <span class="v2-ins-loc">${esc(d.loc)}</span>
          </div>
          <div class="v2-ins-desc">${esc(d.desc)}</div>
        </div>
        <div class="v2-ins-right">
          <div class="v2-kv"><span class="v2-kv-k">對應規格</span><span class="v2-kv-v v2-num">${esc(d.spec)}</span></div>
          <div class="v2-kv"><span class="v2-kv-k">一手來源</span><span class="v2-kv-v v2-num">${esc(d.source)}</span></div>
          <div class="v2-kv"><span class="v2-kv-k">已驗證事實</span><span class="v2-kv-v up">${esc(d.fact)}</span></div>
          <div class="v2-kv"><span class="v2-kv-k">下一步 / 阻塞</span><span class="v2-kv-v ${d.tone === "warn" ? "amber" : (d.tone === "sim" ? "gold" : "up")}">${esc(d.next)}</span></div>
        </div>
      </div>`;
  } else {
    const p = model.perspectives[state.persp];
    topHtml = `
      <div class="v2-ins-summary">
        <div class="v2-ins-left">
          <div class="v2-ins-top">
            <span class="v2-ins-title">${esc(p.title)}</span>
            <span class="v2-status" data-tone="${esc(p.tone)}"><i></i>${esc(p.stLabel)}</span>
          </div>
          <div class="v2-ins-desc">${esc(p.desc)}</div>
        </div>
        <div class="v2-ins-right">
          ${p.kv.map(([k, v, cls]) => `<div class="v2-kv"><span class="v2-kv-k">${esc(k)}</span><span class="v2-kv-v ${cls}">${esc(v)}</span></div>`).join("")}
        </div>
      </div>`;
  }
  el.innerHTML = topHtml + renderInspectorDetails(pmap, model, state.selected);
}

function renderFooterMeta() {
  const el = $("#devmap-foot-meta");
  if (!el) return;
  const dm = state.devmap || {};
  const snapTs = dm.snapshot_generated_at ? dm.snapshot_generated_at.slice(0, 19).replace("T", " ") : "";
  const genTs = dm.generated_at ? dm.generated_at.slice(11, 19) + " UTC" : "";
  let extra = "";
  if (state.loadingDetail) {
    extra = " · 補載 Worktree 與廣度中…";
  } else if (snapTs) {
    extra = ` · 快照 ${snapTs}`;
  } else if (genTs) {
    extra = ` · ${genTs}`;
  }
  el.innerHTML = `本機唯讀投影 · <span class="v2-num">0</span> Token${esc(extra)}`;
}

function syncDevmapUI() {
  disarm();
  const root = $("#app-root");
  root.dataset.surface = state.surface;
  root.dataset.density = state.density;

  document.querySelectorAll("[data-surface-btn]").forEach((b) => {
    b.dataset.active = String(b.dataset.surfaceBtn === state.surface);
  });
  document.querySelectorAll("[data-p]").forEach((b) => {
    b.dataset.active = String(b.dataset.p === state.persp);
  });
  const dBtn = $("#density-btn");
  dBtn.setAttribute("aria-pressed", String(state.density === "compact"));
  dBtn.textContent = state.density === "compact" ? "詳情" : "精簡";

  $("#sim-btn").setAttribute("aria-pressed", String(state.simDecided));
  $("#sim-banner").hidden = !state.simDecided;

  const dm = state.devmap;
  if (!dm) return;
  renderFocusBar(dm);
  renderProjectSelector(dm);
  renderHillPanel(dm);

  const pmap = currentProjectMap();
  $("#stage").hidden = !pmap;
  $("#map-board").hidden = !pmap;
  $("#focus-bar").hidden = !pmap;
  $("#view-devmap").classList.toggle("no-project", !pmap);
  document.body.classList.toggle("empty-map", !pmap);
  if (!pmap) {
    $("#head-meta").textContent = "尚無登記專案";
    $("#board-title").textContent = "能力版圖";
    $("#inspector").innerHTML = '<div class="v2-ins-desc">工具建議不需登記。若要使用開發地圖，請在 OmniKit 資料夾執行 <code>uv run scripts/cockpit.py register --name 專案名稱 --path 專案資料夾</code>，再按「重整」。</div>';
    return;
  }

  const model = buildCapabilityModel(pmap);
  const meta = pmap.meta || {};
  $("#head-meta").textContent = meta.git_head || `${meta.id} · ${pmap.hill.side === "downhill" ? "下坡" : "上坡"}`;
  $("#board-title").textContent = `${meta.name || meta.id} · 能力版圖`;

  const midCnt = $("#lane-mid-cnt");
  midCnt.textContent = state.simDecided ? "預演中" : (model.needsConfirm ? "待確認" : "已對帳");
  midCnt.dataset.warn = String(model.needsConfirm && !state.simDecided);

  $("#cnt-daily").textContent = model.needsConfirm ? "待確認" : "4";
  $("#cnt-daily").dataset.warn = String(model.needsConfirm);
  $("#cnt-spec").textContent = model.totalCnt ? `${model.doneCnt}/${model.totalCnt}` : "0";
  $("#cnt-spec").dataset.warn = String(model.needsConfirm);
  $("#cnt-parallel").textContent = model.conflicts.length ? `${model.conflicts.length} 衝突` : String(model.canDoCnt);
  $("#cnt-parallel").dataset.warn = String(model.conflicts.length > 0);

  if (pmap.depth && !pmap.depth.isolated) {
    $("#more-mem-meta").textContent = `${(pmap.depth.decisions || []).length} / ${(pmap.depth.pitfalls || []).length}`;
  } else if (pmap.depth && pmap.depth.isolated) {
    $("#more-mem-meta").textContent = "已隔離";
  }

  if (state.simDecided) {
    const rel = model.sim.released.length ? model.sim.released.join(" / ") : "目前待確認前提";
    const nxt = model.sim.completesSpec ? "本規格達成 100% 並進入下階段" : (model.sim.unlocked.length ? `解鎖 ${model.sim.unlocked.join(" / ")}` : "銜接平行開發線");
    $("#sim-banner-text").textContent = `預演試算（未寫入・0 Token）：若「${rel}」定案放行，將${nxt}。此為純畫面預演，未寫入任何檔案。`;
  }

  renderNodes(model);
  renderMobileFlow(model);
  renderInspector(pmap, model);
  renderFooterMeta();
  requestAnimationFrame(renderWires);
}

// ---------- 環境設定（收進更多） ----------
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
    if (state.view === "settings" && poller.stopping) settingsTimer = setTimeout(() => loadSettings(true), 2000);
  } catch (e) {
    root.innerHTML = `<div class="notice notice-err">讀取設定失敗：${esc(e.message)}</div>`;
  }
}

// ---------- 健康診斷（收進更多） ----------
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

// ---------- 記憶瀏覽（收進更多） ----------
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
    const prefer = projects.find((p) => p.id.toLowerCase() === (state.activeProject || "").toLowerCase());
    state.memProject = prefer ? prefer.id : projects[0].id;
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

// ---------- 全域互動事件委派 ----------
document.addEventListener("click", async (ev) => {
  const moreBtn = $("#more-btn");
  const pop = $("#more-popover");
  if (ev.target.closest("#more-btn")) {
    ev.stopPropagation();
    const open = pop.hidden;
    pop.hidden = !open;
    moreBtn.setAttribute("aria-expanded", String(open));
    return;
  }
  if (!ev.target.closest("#more-popover")) {
    closePopover();
  }

  const t = ev.target.closest("button");
  if (!t) return;

  if (t.id === "toast-close") { $("#toast").hidden = true; return; }
  if (t.dataset.view) { setView(t.dataset.view); return; }
  if (t.dataset.tab) { setView(t.dataset.tab); return; }

  try {
    if (t.dataset.surfaceBtn) {
      state.surface = t.dataset.surfaceBtn;
      if (state.surface === "focus") {
        state.persp = "daily";
        state.selected = "spine";
      }
      syncDevmapUI();
    } else if (t.id === "density-btn") {
      state.density = state.density === "compact" ? "detail" : "compact";
      syncDevmapUI();
    } else if (t.id === "devmap-refresh") {
      await loadDevmap({ forceRefresh: true });
      toast("已重新載入開發地圖");
    } else if (t.dataset.p) {
      state.persp = t.dataset.p;
      state.selected = null;
      syncDevmapUI();
    } else if (t.id === "sim-btn") {
      state.simDecided = !state.simDecided;
      state.selected = "spine";
      syncDevmapUI();
    } else if (t.id === "sim-reset") {
      state.simDecided = false;
      syncDevmapUI();
    } else if (t.dataset.node) {
      state.selected = state.selected === t.dataset.node ? null : t.dataset.node;
      syncDevmapUI();
    } else if (t.dataset.pickProject) {
      const pid = t.dataset.pickProject;
      if (pid && state.devmap && state.devmap.projects[pid]) {
        state.activeProject = pid;
        state.simDecided = false;
        syncDevmapUI();
        await loadProjectDetail(pid);
      }
    } else if (t.dataset.copy) {
      await copyText(t.dataset.copy, t.dataset.copyLabel || "已複製");
    } else if (t.dataset.devmapDefer) {
      const key = `defer:${t.dataset.devmapDefer}`;
      if (state.armed !== key) { arm(t, key, "再按一次確認擱置"); return; }
      disarm();
      await api("/api/devmap/action", {
        method: "POST",
        body: { project_id: state.activeProject, action: "defer", text: t.dataset.deferText || t.dataset.devmapDefer },
      });
      toast("已寫入擱置紀錄（considered）");
      delete state.detailCache[state.activeProject];
      await loadProjectDetail(state.activeProject, { forceRefresh: true });
    } else if (t.dataset.devmapRejectBranch) {
      const bid = t.dataset.devmapRejectBranch;
      const key = `reject:${bid}`;
      if (state.armed !== key) { arm(t, key, "再按一次確認不要"); return; }
      disarm();
      await api("/api/devmap/action", {
        method: "POST",
        body: { project_id: state.activeProject, action: "reject", branch_id: bid, text: t.dataset.rejectTitle || bid },
      });
      toast("已標記該草稿分支為駁回");
      delete state.detailCache[state.activeProject];
      await loadProjectDetail(state.activeProject, { forceRefresh: true });
    } else if (t.dataset.hillFilter) {
      state.hillFilter = t.dataset.hillFilter;
      if (state.devmap) renderHillPanel(state.devmap);
    } else if (t.dataset.doneCheck) {
      await api("/api/settings", { method: "PATCH", body: { done_check: t.dataset.doneCheck } });
      toast("已更新完工回執模式");
      state.loaded.settings = false; loadSettings();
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
    } else if (t.id === "mem-search-clear") { $("#mem-q").value = ""; state.memSearch = null; renderMemory(); }
  } catch (e) {
    toast(e.message, "err");
  }
});

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") closePopover();
});

$("#devmap-project").addEventListener("change", async (ev) => {
  const pid = ev.target.value;
  if (!pid || !state.devmap || !state.devmap.projects[pid]) return;
  state.activeProject = pid;
  state.simDecided = false;
  syncDevmapUI();
  await loadProjectDetail(pid);
});

$("#mem-project").addEventListener("change", (ev) => { state.memProject = ev.target.value; state.memSearch = null; loadMemory(); });
$("#mem-search-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const q = $("#mem-q").value.trim();
  if (!q) { state.memSearch = null; renderMemory(); return; }
  try { await runSearch(q); } catch (e) { toast(e.message, "err"); }
});

if (typeof ResizeObserver !== "undefined") {
  new ResizeObserver(() => renderWires()).observe($("#stage"));
}
window.addEventListener("resize", () => renderWires());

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
  const initial = (location.hash || "").replace("#", "") || "devmap";
  setView(ALL_VIEWS.includes(initial) ? initial : "devmap");
}
window.addEventListener("hashchange", () => {
  const target = (location.hash || "").replace("#", "") || "devmap";
  setView(ALL_VIEWS.includes(target) ? target : "devmap");
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
boot();
