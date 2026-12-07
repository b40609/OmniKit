// OmniKit 本機控制面板：首頁開箱精靈與總覽、專案狀態板、精選工作台商店、Agent 健康檢查與額度、設定
(() => {
  const state = {
    activeTab: "home",
    filter: "all",
    search: "",
    selectedId: null,
    mobileDetail: false,
    bootstrap: null,
    overview: null,
    tools: null,
    accounts: null,
    doctor: null,
    workbenchView: "curated",
    toolStatuses: new Set(["default", "trial", "on_demand"]),
    toolSearch: "",
    triFormOpen: new Set(),
    mapLoaded: false,
    forceSetupWizard: false,
    setupDraft: null,
    session: { writable: true, token: null, mode: "local" },
    pollTimer: null,
    wasBusy: false,
    // 運行態三軸
    inspectedId: null,
    runtime: null,
    rtClock: null,
    rtFails: 0,
    rtSig: null,
    rtOpen: null,
    rtTimer: null,
    rtPolling: false,
    rtDeferred: false,
    probeFormOpen: new Set(),
    probeDraft: {},
    probeLayers: {},
    probeLayersLoading: new Set(),
    // Wave 3-A：唯讀消費 snapshot.json v2.1 b2 命名空間
    snapshot: null,
    snapshotLoading: false,
    b2InboxFilter: "all",
    b2InboxExpanded: false,
    b2AccountsExpanded: false,
    // 跨專案對話指揮台
    deferredDeckOpen: false,
    // 跨專案待挑選樣品與靜態預覽
    previewDraft: {},
    previewArchivedOpen: new Set(),
    previewDlg: {
      open: false,
      pid: null,
      packId: null,
      mode: "single",
      viewport: "desktop",
      activeId: null,
      compareIds: [],
    },
  };

  const LANE_ORDER = ["blocked_on_me", "ready_to_settle", "active", "parked"];
  const LANE_NAMES = {
    blocked_on_me: "等你處理",
    ready_to_settle: "待收尾",
    active: "執行中",
    parked: "已停泊",
  };

  function formatHabitHint(n) {
    return n > 5 ? `已勾選 ${n} 項（重疊語意會自動合併精簡；建議聚焦最常踩雷的 3～5 項，遵循率最高）` : "";
  }
  const SLOPE_LABEL = { uphill: "上坡探索中", downhill: "下坡純執行" };
  const STATUS_LABELS = {
    default: "預設",
    trial: "試用",
    on_demand: "按需",
    assess: "觀察",
    pending: "待評估",
    rejected: "拒絕",
    retired: "退役",
  };
  const STATUS_ORDER = ["default", "trial", "on_demand", "assess", "pending", "rejected", "retired"];
  const LAYER_LABELS = {
    L1: "L1 核心防護與真機瀏覽器（強烈建議常駐）",
    L2: "L2 開箱精選技能與自動化（免金鑰即裝即用）",
    L3: "L3 進階專業工作流與選配整合",
    L4: "L4 試用評估中（定期檢視去留）",
  };
  const AGENT_DISPLAY = {
    "claude-code": "Claude Code",
    claude: "Claude",
    codex: "Codex",
    antigravity: "Antigravity",
  };
  const PROFILE_TEXT = {
    thinking_preference: { max_available: "用能開的最高程度", high: "high", xhigh: "xhigh", default: "依任務分級" },
    visibility: { visible: "開在 T3 看得到的對話", headless: "無頭執行，只看結果" },
    on_exhausted: {
      prompt_manual_switch: "停下來，讓你換帳號",
      fallback_paid_api: "改走付費 API 備援",
      fail_closed: "直接停，等額度重置",
    },
  };

  const svg = (d, size = 16) =>
    `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const ICON = {
    sync: svg(`<path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/>`),
    ext: svg(`<path d="M7 17 17 7"/><path d="M8 7h9v9"/>`),
    back: svg(`<path d="m15 18-6-6 6-6"/>`, 18),
    chev: svg(`<path d="m9 18 6-6-6-6"/>`),
    alert: svg(`<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/>`),
    file: svg(`<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/><path d="M9 13h6M9 17h4"/>`),
    copy: svg(`<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>`),
    shield: svg(`<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><path d="m9 12 2 2 4-4"/>`),
    pause: svg(`<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>`),
    play: svg(`<path d="m7 4 13 8-13 8Z"/>`),
    check: svg(`<path d="M20 6 9 17l-5-5"/>`, 14),
    stepDone: svg(`<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>`),
    stepNow: svg(`<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3" fill="currentColor" stroke="none"/>`),
    stepTodo: svg(`<circle cx="12" cy="12" r="9"/>`),
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function safeUrl(raw) {
    const s = String(raw || "").trim();
    return /^https?:\/\//i.test(s) ? s : "";
  }

  function safePreviewUrl(raw) {
    const s = String(raw || "").trim();
    if (!s.startsWith("/previews/") || /[\r\n\0]/.test(s) || s.startsWith("//")) return "";
    return s;
  }

  const stripOwnerTag = (text) => String(text || "").replace(/^\s*【[^】]{1,16}】\s*/, "");

  function formatShortAge(isoStr) {
    if (!isoStr) return "";
    const ts = Date.parse(isoStr);
    if (!Number.isFinite(ts)) return "";
    const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diffSec < 60) return "剛才";
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin} 分前`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr} 小時前`;
    const diffDay = Math.floor(diffHr / 24);
    return `${diffDay} 天前`;
  }

  function renderThreadCommandDeck(ov) {
    const projects = ov?.projects || [];
    const buckets = { attention: [], running: [], settle: [], deferred: [] };
    const statusText = {
      waiting: "等你回覆",
      failed: "執行失敗",
      interrupted: "已中斷",
      running: "工作中",
      starting: "啟動中",
      preparing: "準備中",
      queued: "排隊中",
      completed: "已完成",
      idle: "待收尾",
      deferred: "稍後處理",
    };

    let t3Available = false;
    for (const p of projects) {
      if (p.t3?.available) t3Available = true;
      for (const th of (p.t3?.threads || [])) {
        const st = String(th.status || "idle").toLowerCase();
        const tag = String(th.status_tag || "");
        const manualDeferred = Boolean(th.manual_deferred);
        const isSnoozed = Boolean(th.snoozed);
        const snoozedUntil = th.snoozed_until ? String(th.snoozed_until).slice(0, 10) : "";
        const item = {
          projectId: p.id,
          projectName: p.name || p.id,
          threadId: String(th.thread_id || ""),
          title: th.title || "未命名對話",
          status: st,
          statusLabel: tag || statusText[st] || st,
          updatedAt: th.updated_at || "",
          overloaded: Boolean(th.overloaded),
          isSubagent: Boolean(th.is_subagent),
          manualDeferred,
          snoozed: isSnoozed,
          snoozedUntil,
          deferredLabel: manualDeferred ? "手動暫緩" : (snoozedUntil ? `T3 延後至 ${snoozedUntil}` : "T3 延後中"),
          link: safeUrl(th.link),
        };
        // 優先採用後端計算好的 bucket，避免無末句標籤的 completed 頂層對話與後端分流不一致；舊快照缺 bucket 時才回退
        const bkt = String(th.bucket || "").toLowerCase();
        if (bkt === "deferred") {
          buckets.deferred.push(item);
        } else if (bkt === "needs_me" || bkt === "failed") {
          buckets.attention.push(item);
        } else if (bkt === "running" || bkt === "in_progress") {
          buckets.running.push(item);
        } else if (bkt === "harvestable") {
          if (!th.is_mainline) buckets.settle.push(item);
        } else if (bkt === "idle") {
          // 後端明確歸為 idle（例如主線或已讀末句但無標籤之頂層對話），不放進可收尾
        } else if (st === "running" || st === "starting" || st === "preparing" || st === "queued") {
          buckets.running.push(item);
        } else if (manualDeferred || th.deferred || isSnoozed) {
          buckets.deferred.push(item);
        } else if (tag === "【等你決定】" || tag === "【卡住】") {
          buckets.attention.push(item);
        } else if (tag === "【進行中】") {
          buckets.running.push(item);
        } else if (tag === "【完成待收尾】") {
          if (!th.is_mainline) buckets.settle.push(item);
        } else if (st === "waiting" || st === "failed" || st === "interrupted") {
          buckets.attention.push(item);
        } else if (!th.is_mainline && (st === "completed" || (st === "idle" && item.isSubagent))) {
          buckets.settle.push(item);
        }
      }
    }

    const byUrgency = (a, b) => {
      const rank = (s) => (s === "failed" || s === "interrupted" ? 2 : s === "waiting" ? 1 : 0);
      const rDiff = rank(b.status) - rank(a.status);
      if (rDiff !== 0) return rDiff;
      return String(b.updatedAt).localeCompare(String(a.updatedAt));
    };
    const byTime = (a, b) => String(b.updatedAt).localeCompare(String(a.updatedAt));
    buckets.attention.sort(byUrgency);
    buckets.running.sort(byTime);
    buckets.settle.sort(byTime);
    buckets.deferred.sort(byTime);

    const totalActive = buckets.attention.length + buckets.running.length + buckets.settle.length;
    const totalDeferred = buckets.deferred.length;
    if (!totalActive && !totalDeferred) {
      return `
        <section class="panel-card cmd-deck-panel" id="thread-command-deck" aria-label="跨專案對話指揮台">
          <div class="cmd-deck-empty">
            <div>
              <h2>跨專案對話指揮台</h2>
              <p class="muted-sm">${t3Available ? "目前跨專案沒有待回覆、進行中、待收尾或稍後處理的 T3 對話。" : "尚未偵測到作用中的 T3 對話；在專案開啟 T3 後將自動彙整至此。"}</p>
            </div>
            <button type="button" class="btn btn-sm" data-goto-tab="cockpit">前往專案狀態板</button>
          </div>
        </section>`;
    }

    const cols = [
      { key: "attention", title: "等你回覆／異常", dot: "is-warn", items: buckets.attention, empty: "目前無卡關或待回覆對話", canDefer: true },
      { key: "running", title: "工作中", dot: "is-live", items: buckets.running, empty: "目前無執行中的背景對話", canDefer: false },
      { key: "settle", title: "可收尾", dot: "is-done", items: buckets.settle, empty: "目前無待結案對話", canDefer: true },
    ];

    const colHtml = cols.map((col) => {
      const shown = col.items.slice(0, 5);
      const overflow = col.items.length - shown.length;
      const rows = shown.length
        ? shown.map((it) => {
            const age = formatShortAge(it.updatedAt);
            const stCls = (it.status === "failed" || it.status === "interrupted") ? "is-danger" : "";
            const deferBtn = (col.canDefer && it.threadId)
              ? `<button type="button" class="btn btn-sm btn-quiet cmd-defer-btn" data-write-only data-defer-thread="${esc(it.threadId)}" data-defer-next="1" data-defer-project="${esc(it.projectId)}" data-defer-title="${esc(it.title)}" title="移到稍後處理（不封存，隨時可叫出）">暫緩</button>`
              : "";
            const openAction = it.link
              ? `<a class="btn btn-sm cmd-open-btn" href="${esc(it.link)}" target="_blank" rel="noopener">開啟 ${ICON.ext}</a>`
              : `<button type="button" class="btn btn-sm cmd-open-btn" data-goto-project="${esc(it.projectId)}">檢視</button>`;
            return `
              <div class="cmd-thread-row">
                <div class="cmd-thread-main">
                  <div class="cmd-thread-top">
                    <button type="button" class="cmd-proj-chip" data-goto-project="${esc(it.projectId)}">${esc(it.projectName)}</button>
                    <span class="cmd-thread-meta ${stCls}">${esc(it.statusLabel)}${age ? ` · ${esc(age)}` : ""}${it.overloaded ? " · 紀錄較長" : ""}</span>
                  </div>
                  <div class="cmd-thread-title" title="${esc(it.title)}">${esc(it.title)}</div>
                </div>
                <div class="cmd-thread-actions">${deferBtn}${openAction}</div>
              </div>`;
          }).join("")
        : `<p class="cmd-col-empty">${esc(col.empty)}</p>`;

      return `
        <div class="cmd-col" data-cmd-col="${col.key}">
          <div class="cmd-col-head">
            <span class="cmd-col-title"><span class="cmd-dot ${col.dot}" aria-hidden="true"></span>${esc(col.title)}</span>
            <span class="cmd-col-count num">${col.items.length}</span>
          </div>
          <div class="cmd-col-list">${rows}</div>
          ${overflow > 0 ? `<button type="button" class="btn btn-sm btn-quiet cmd-more-btn" data-goto-tab="cockpit">還有 ${overflow} 條，到專案狀態板檢視</button>` : ""}
        </div>`;
    }).join("");

    const deferredOpen = (typeof state !== "undefined" && Boolean(state.deferredDeckOpen)) || totalActive === 0;
    const deferredHtml = totalDeferred
      ? `
        <details class="cmd-deferred-box" id="cmd-deferred-box"${deferredOpen ? " open" : ""}>
          <summary class="cmd-deferred-summary">
            <span class="cmd-col-title"><span class="cmd-dot is-deferred" aria-hidden="true"></span>稍後處理（暫緩）</span>
            <span class="cmd-deferred-hint">不封存、不觸發收尾提醒，有空點「開啟」直接叫出對話</span>
            <span class="cmd-col-count num">${totalDeferred}</span>
          </summary>
          <div class="cmd-deferred-list">
            ${buckets.deferred.map((it) => {
              const age = formatShortAge(it.updatedAt);
              const resumeBtn = (it.manualDeferred && it.threadId)
                ? `<button type="button" class="btn btn-sm btn-quiet cmd-defer-btn" data-write-only data-defer-thread="${esc(it.threadId)}" data-defer-next="0" data-defer-project="${esc(it.projectId)}" data-defer-title="${esc(it.title)}">移回</button>`
                : "";
              const openAction = it.link
                ? `<a class="btn btn-sm cmd-open-btn" href="${esc(it.link)}" target="_blank" rel="noopener">開啟 ${ICON.ext}</a>`
                : `<button type="button" class="btn btn-sm cmd-open-btn" data-goto-project="${esc(it.projectId)}">檢視</button>`;
              return `
                <div class="cmd-thread-row is-deferred">
                  <div class="cmd-thread-main">
                    <div class="cmd-thread-top">
                      <button type="button" class="cmd-proj-chip" data-goto-project="${esc(it.projectId)}">${esc(it.projectName)}</button>
                      <span class="cmd-thread-meta">${esc(it.deferredLabel)}${age ? ` · ${esc(age)}` : ""}</span>
                    </div>
                    <div class="cmd-thread-title" title="${esc(it.title)}">${esc(it.title)}</div>
                  </div>
                  <div class="cmd-thread-actions">${resumeBtn}${openAction}</div>
                </div>`;
            }).join("")}
          </div>
        </details>`
      : "";

    const summaryBtnText = totalDeferred
      ? `專案狀態板（${totalActive} 活躍 · ${totalDeferred} 暫緩）`
      : `專案狀態板（${totalActive} 條活躍）`;

    return `
      <section class="panel-card cmd-deck-panel" id="thread-command-deck" aria-label="跨專案對話指揮台">
        <div class="panel-head cmd-deck-head">
          <div>
            <h2>跨專案對話指揮台</h2>
            <p>跨專案集中檢視待回覆、執行中、待收尾與稍後處理的 T3 對話，點擊直跳對應會話</p>
          </div>
          <button type="button" class="btn btn-sm" data-goto-tab="cockpit">${summaryBtnText}</button>
        </div>
        <div class="cmd-deck-grid">${colHtml}</div>
        ${deferredHtml}
      </section>`;
  }

  // ---------- Wave 3-A：snapshot.json v2.1 b2 契約消費（嚴守 §5 W4 缺版不偽造 0 筆） ----------
  const B2_UPGRADE_NOTICE = "未計算（請升級或重啟採集器）";
  const B2_BRIDGE_LABELS = {
    synced: { text: "已同步（@AGENTS.md）", cls: "tag-accent" },
    missing_claude_bridge: { text: "缺 CLAUDE.md 橋接", cls: "tag-warn" },
    legacy_claude_only: { text: "僅有舊 CLAUDE.md", cls: "tag-warn" },
    dual_drift: { text: "雙檔漂移", cls: "tag-danger" },
    none: { text: "無專案規則", cls: "" },
  };
  const B2_MANAGED_BLOCK_LABELS = {
    ok: "定案區塊正常",
    missing: "缺定案區塊",
    duplicate: "定案區塊重複",
  };
  const B2_PROVIDER_LABELS = {
    claude: "Claude",
    codex: "Codex",
    agy: "Antigravity",
  };
  const B2_DECISION_LABELS = {
    approve_l2: "待實測 L2",
    adopted: "已採用",
    on_demand: "按需備案",
    rejected: "已否決",
    defer: "暫緩",
  };

  function parseContractVersion(raw) {
    if (raw == null) return { supported: false, version: null, major: 0, minor: 0 };
    const text = String(raw).trim();
    const m = text.match(/^(\d+)\.(\d+)(?:\.\d+)?$/);
    if (!m) return { supported: false, version: text || null, major: 0, minor: 0 };
    const major = Number(m[1]);
    const minor = Number(m[2]);
    return { supported: major > 2 || (major === 2 && minor >= 1), version: text, major, minor };
  }

  function resolveB2Contract(snap) {
    if (!snap) return { state: "loading", version: null, notice: "", detail: "" };
    if (snap.load_error) {
      return {
        state: "downgraded",
        version: null,
        notice: B2_UPGRADE_NOTICE,
        detail: `讀取快照 API 失敗：${String(snap.load_error)}`,
      };
    }
    if (snap.corrupted) {
      return {
        state: "downgraded",
        version: null,
        notice: B2_UPGRADE_NOTICE,
        detail: "本機 snapshot.json 內容損毀或格式無效",
      };
    }
    if (snap.exists === false) {
      return {
        state: "downgraded",
        version: null,
        notice: B2_UPGRADE_NOTICE,
        detail: "本機尚未產生 snapshot.json",
      };
    }
    const ver = parseContractVersion(snap.contract_version);
    if (!ver.supported || !snap.b2 || typeof snap.b2 !== "object") {
      return {
        state: "downgraded",
        version: ver.version,
        notice: B2_UPGRADE_NOTICE,
        detail: ver.version ? `目前快照為契約 v${ver.version}（需要 >= 2.1）` : "快照缺少 contract_version 欄位",
      };
    }
    return {
      state: "ok",
      version: ver.version,
      generatedAt: snap.b2.generated_at || snap.generated_at || null,
      writer: snap.writer && typeof snap.writer === "object" ? snap.writer : null,
      b2: snap.b2,
    };
  }

  function lookupB2Project(b2, projectId) {
    const map = b2?.projects;
    if (!map || typeof map !== "object") return null;
    const key = String(projectId || "").toLowerCase();
    if (Object.prototype.hasOwnProperty.call(map, key)) return map[key];
    for (const [k, v] of Object.entries(map)) {
      if (String(k).toLowerCase() === key) return v;
    }
    return null;
  }

  function renderB2RefreshBtn(label = "重新採集快照") {
    if (!state.session.writable) return "";
    return `<button type="button" class="btn btn-sm" data-b2-refresh data-write-only ${state.snapshotLoading ? "disabled" : ""}>${ICON.sync}${state.snapshotLoading ? "採集中…" : esc(label)}</button>`;
  }

  function renderB2StatusNotice(sec) {
    if (!sec || typeof sec !== "object") {
      return `<div class="b2-state-msg is-warn"><span class="tag tag-warn">未計算</span><span>${esc(B2_UPGRADE_NOTICE)}</span></div>`;
    }
    const st = String(sec.status || "unavailable");
    const isErr = st === "error";
    const badge = isErr ? "採集失敗" : "不可用";
    const reason = sec.reason ? String(sec.reason) : "未提供原因";
    return `<div class="b2-state-msg ${isErr ? "is-danger" : "is-warn"}"><span class="tag ${isErr ? "tag-danger" : "tag-warn"}">${badge}</span><span>${esc(reason)}</span></div>`;
  }

  function renderB2ProjectBadges(projectId) {
    const res = resolveB2Contract(state.snapshot);
    if (res.state !== "ok") return [];
    const bp = lookupB2Project(res.b2, projectId);
    if (!bp) return [];
    const badges = [];
    const sp = bp.specs;
    if (sp?.status === "ok" && Number(sp.items_total) > 0) {
      const done = Number(sp.items_passed) || 0;
      const tot = Number(sp.items_total) || 0;
      badges.push(`<span class="num ${done >= tot ? "f-ok" : ""}">規格 ${done}/${tot}</span>`);
    }
    const nw = bp.now;
    if (nw?.status === "ok" && nw.over) {
      badges.push(`<span class="f-warn">NOW 超標</span>`);
    }
    const rb = bp.rules_bridge;
    if (rb?.status === "ok" && ["dual_drift", "missing_claude_bridge", "legacy_claude_only"].includes(rb.state)) {
      badges.push(`<span class="f-warn">${rb.state === "dual_drift" ? "規則漂移" : "規則待橋接"}</span>`);
    }
    const cs = bp.considered;
    if (cs?.status === "ok" && Number(cs.open) > 0) {
      badges.push(`<span class="num">未做待決 ${Number(cs.open)}</span>`);
    }
    return badges;
  }

  function renderB2ProjectSection(p) {
    const res = resolveB2Contract(state.snapshot);
    const metaTag = res.state === "ok"
      ? `<span class="sec-aside num">snapshot v${esc(res.version)}${res.writer?.code_rev ? ` · ${esc(res.writer.code_rev)}` : ""}</span>`
      : `<span class="sec-aside">snapshot v2.1</span>`;

    if (res.state === "loading") {
      return `
        <section class="insp-section b2-section" id="b2-project-section" aria-label="專案規格、記憶與規則健康">
          <div class="sec-head"><h3 class="sec-title">規格、記憶與規則健康</h3>${metaTag}</div>
          <p class="empty-muted">正在讀取 snapshot.json…</p>
        </section>`;
    }

    if (res.state === "downgraded") {
      return `
        <section class="insp-section b2-section" id="b2-project-section" data-b2-state="downgraded" aria-label="專案規格、記憶與規則健康">
          <div class="sec-head"><h3 class="sec-title">規格、記憶與規則健康</h3>${renderB2RefreshBtn()}</div>
          <div class="b2-downgrade-box" role="status">
            <div class="b2-downgrade-main">
              ${ICON.alert}
              <div>
                <div class="b2-downgrade-title">${esc(res.notice)}</div>
                <div class="b2-downgrade-sub">${esc(res.detail)}；為避免誤判，不顯示 0 筆佔位值。</div>
              </div>
            </div>
          </div>
        </section>`;
    }

    const bp = lookupB2Project(res.b2, p.id);
    if (!bp) {
      return `
        <section class="insp-section b2-section" id="b2-project-section" data-b2-state="missing-project" aria-label="專案規格、記憶與規則健康">
          <div class="sec-head"><h3 class="sec-title">規格、記憶與規則健康</h3>${metaTag}</div>
          <div class="b2-downgrade-box" role="status">
            <div class="b2-downgrade-main">
              ${ICON.alert}
              <div>
                <div class="b2-downgrade-title">此專案尚未出現在目前快照的 b2 索引中</div>
                <div class="b2-downgrade-sub">點選「重新採集快照」或對帳後更新；為避免誤判，不偽造 0 筆。</div>
              </div>
            </div>
            ${renderB2RefreshBtn()}
          </div>
        </section>`;
    }

    // 1. 規格驗收（specs）
    const sp = bp.specs;
    let specsBody = "";
    if (sp?.status !== "ok") {
      specsBody = renderB2StatusNotice(sp);
    } else {
      const totItems = Number(sp.items_total) || 0;
      const passItems = Number(sp.items_passed) || 0;
      const pct = typeof sp.overall_pct === "number" && Number.isFinite(sp.overall_pct) ? Math.max(0, Math.min(100, Math.round(sp.overall_pct))) : null;
      const specList = Array.isArray(sp.specs) ? sp.specs : [];
      const nextAcs = specList.filter((x) => x.next_ac).map((x) => `${x.id}：${x.next_ac}`);
      const subParts = [`${Number(sp.total_specs) || 0} 份規格`];
      if (Number(sp.legacy_specs) > 0) subParts.push(`舊格式 ${Number(sp.legacy_specs)}`);
      if (Number(sp.invalid_specs) > 0) subParts.push(`格式異常 ${Number(sp.invalid_specs)}`);
      const detailsHtml = specList.length
        ? `<details class="b2-details">
            <summary>${ICON.chev}檢視 ${specList.length} 份規格明細</summary>
            <ul class="b2-mini-list">${specList.map((s) => {
              const sTag = s.status === "ok"
                ? `<span class="tag ${s.pct === 100 ? "tag-accent" : ""}">${Number(s.passed) || 0}/${Number(s.total) || 0}${s.pct != null ? ` (${s.pct}%)` : ""}</span>`
                : `<span class="tag ${s.status === "invalid" ? "tag-danger" : "tag-warn"}">${s.status === "invalid" ? "格式異常" : "舊格式"}</span>`;
              return `<li><span class="b2-mini-title mono">${esc(s.id)}</span>${sTag}${s.next_ac ? `<span class="b2-mini-sub">下一項：${esc(s.next_ac)}</span>` : ""}</li>`;
            }).join("")}</ul>
          </details>`
        : "";
      specsBody = `
        <div class="b2-cell-val num">${totItems > 0 ? `${passItems} / ${totItems} 項（${pct ?? 0}%）` : (Number(sp.total_specs) > 0 ? "尚無結構化驗收項" : "尚無規格檔")}</div>
        ${totItems > 0 ? `<div class="b2-bar"><i class="${pct === 100 ? "is-ok" : ""}" style="width:${pct ?? 0}%"></i></div>` : ""}
        <div class="b2-cell-sub">${esc(subParts.join(" · "))}${nextAcs.length ? ` · 下一項 ${esc(nextAcs[0])}` : ""}</div>
        ${detailsHtml}`;
    }

    // 2. NOW.md 體積（now）
    const nw = bp.now;
    let nowBody = "";
    if (nw?.status !== "ok") {
      nowBody = renderB2StatusNotice(nw);
    } else {
      const bytes = Number(nw.bytes) || 0;
      const limit = Number(nw.limit) > 0 ? Number(nw.limit) : 6144;
      const pct = Math.min(100, Math.round((bytes / limit) * 100));
      const over = Boolean(nw.over);
      const mbText = B2_MANAGED_BLOCK_LABELS[nw.managed_block] || String(nw.managed_block || "未知");
      const mbWarn = nw.managed_block && nw.managed_block !== "ok";
      const overDiff = over ? `（超過 +${(bytes - limit).toLocaleString()} B，建議冷熱歸檔）` : "";
      nowBody = `
        <div class="b2-cell-val num ${over ? "is-danger" : ""}">${bytes.toLocaleString()} / ${limit.toLocaleString()} B</div>
        <div class="b2-bar"><i class="${over ? "is-danger" : pct >= 85 ? "is-warn" : "is-ok"}" style="width:${pct}%"></i></div>
        <div class="b2-cell-sub"><span class="${mbWarn ? "is-warn" : ""}">${esc(mbText)}</span> · 已歸檔 ${Number(nw.archive_count) || 0} 份${esc(overDiff)}</div>`;
    }

    // 3. 跨對話定案與記憶核心（mem）
    const mm = bp.mem;
    let memBody = "";
    if (mm?.status !== "ok") {
      memBody = renderB2StatusNotice(mm);
    } else {
      const active = Number(mm.decisions_active) || 0;
      const proposed = Number(mm.decisions_proposed) || 0;
      const lintErr = Number(mm.lint_errors) || 0;
      const hotB = Number(mm.hot_bytes) || 0;
      const idxText = !mm.index_present ? "索引未建立" : (mm.index_stale ? "索引需重建" : "FTS5 索引就緒");
      memBody = `
        <div class="b2-cell-val num">${active} 筆生效定案${proposed > 0 ? ` · ${proposed} 筆提案` : ""}</div>
        <div class="b2-cell-sub">
          <span class="${lintErr > 0 ? "is-danger" : ""}">Lint 錯誤 ${lintErr}</span>
          · 熱頭 <span class="num">${hotB.toLocaleString()} B</span>
          · <span class="${mm.index_stale ? "is-warn" : ""}">${idxText}</span>
        </div>`;
    }

    // 4. 規則橋接（rules_bridge）
    const rb = bp.rules_bridge;
    let bridgeBody = "";
    if (rb?.status !== "ok") {
      bridgeBody = renderB2StatusNotice(rb);
    } else {
      const info = B2_BRIDGE_LABELS[rb.state] || { text: String(rb.state || "未知"), cls: "" };
      const agB = typeof rb.agents_bytes === "number" ? `${rb.agents_bytes.toLocaleString()} B` : "無";
      const clB = typeof rb.claude_bytes === "number" ? `${rb.claude_bytes.toLocaleString()} B` : "無";
      bridgeBody = `
        <div class="b2-cell-val"><span class="tag ${info.cls}">${esc(info.text)}</span></div>
        <div class="b2-cell-sub num">AGENTS.md ${esc(agB)} · CLAUDE.md ${esc(clB)}</div>`;
    }

    // 5. 考慮過沒做收件匣（considered）
    const cs = bp.considered;
    let consideredBody = "";
    if (cs?.status !== "ok") {
      consideredBody = renderB2StatusNotice(cs);
    } else {
      const openCount = Number(cs.open) || 0;
      const items = Array.isArray(cs.items) ? cs.items : [];
      const openItems = items.filter((it) => it.state === "open");
      const listHtml = openItems.length
        ? `<ul class="b2-considered-list">${openItems.slice(0, 5).map((it) => `
            <li>
              <div class="b2-cons-top">
                <span class="b2-cons-text">${esc(it.text)}</span>
                <span class="b2-cons-meta num">${esc(it.date || "")}${it.provider ? ` · ${esc(it.provider)}` : ""}</span>
              </div>
              ${it.reason || it.revisit_when ? `<div class="b2-cons-sub">${it.reason ? `原因：${esc(it.reason)}` : ""}${it.reason && it.revisit_when ? " · " : ""}${it.revisit_when ? `重審：${esc(it.revisit_when)}` : ""}</div>` : ""}
            </li>`).join("")}</ul>
          ${openItems.length > 5 ? `<div class="b2-cell-sub">其餘 ${openItems.length - 5} 筆保留於本機收件匣</div>` : ""}`
        : `<div class="b2-cell-sub">目前沒有未決的「考慮過沒做」條目</div>`;
      consideredBody = `
        <div class="b2-cell-val num">${openCount} 筆待決${items.length > openCount ? `（總計 ${items.length} 筆）` : ""}</div>
        ${listHtml}`;
    }

    return `
      <section class="insp-section b2-section" id="b2-project-section" data-b2-state="ok" aria-label="專案規格、記憶與規則健康">
        <div class="sec-head">
          <h3 class="sec-title">規格、記憶與規則健康</h3>
          <div class="b2-head-right">${metaTag}${renderB2RefreshBtn("刷新快照")}</div>
        </div>
        <div class="b2-grid">
          <div class="b2-cell" data-b2-cell="specs">
            <div class="b2-cell-label">規格驗收（Specs）</div>
            ${specsBody}
          </div>
          <div class="b2-cell" data-b2-cell="now">
            <div class="b2-cell-label">狀態板體積（NOW.md）</div>
            ${nowBody}
          </div>
          <div class="b2-cell" data-b2-cell="mem">
            <div class="b2-cell-label">跨對話定案（omnikit-mem）</div>
            ${memBody}
          </div>
          <div class="b2-cell" data-b2-cell="rules_bridge">
            <div class="b2-cell-label">規則橋接（AGENTS.md）</div>
            ${bridgeBody}
          </div>
          <div class="b2-cell b2-cell-wide" data-b2-cell="considered">
            <div class="b2-cell-label">考慮過沒做收件匣（Considered）</div>
            ${consideredBody}
          </div>
        </div>
      </section>`;
  }

  function renderB2HomeDeck() {
    const res = resolveB2Contract(state.snapshot);

    if (res.state === "loading") {
      return `
        <section class="panel-card b2-home-panel" id="b2-home-deck" aria-label="收件匣與多帳號額度快照">
          <div class="panel-head">
            <div>
              <h2>收件匣與多帳號額度快照（v2.1）</h2>
              <p>正在讀取 ~/.omnikit/cockpit/snapshot.json…</p>
            </div>
          </div>
        </section>`;
    }

    if (res.state === "downgraded") {
      return `
        <section class="panel-card b2-home-panel" id="b2-home-deck" data-b2-state="downgraded" aria-label="收件匣與多帳號額度快照">
          <div class="panel-head">
            <div>
              <h2>收件匣與多帳號額度快照（v2.1）</h2>
              <p>${esc(res.notice)}</p>
            </div>
            ${renderB2RefreshBtn()}
          </div>
          <div class="b2-downgrade-box" role="status">
            <div class="b2-downgrade-main">
              ${ICON.alert}
              <div>
                <div class="b2-downgrade-title">${esc(res.notice)}</div>
                <div class="b2-downgrade-sub">${esc(res.detail)}；依契約 W4 原則，降版或缺失時絕不偽造 0 筆待辦或 0 個帳號。</div>
              </div>
            </div>
          </div>
        </section>`;
    }

    const b2 = res.b2;
    const ageTxt = formatShortAge(res.generatedAt);
    const snapMeta = `snapshot v${res.version}${res.writer?.code_rev ? ` · ${res.writer.code_rev}` : ""}${ageTxt ? ` · ${ageTxt}` : ""}`;

    // 左欄：OmniKeep 雙向待辦收件匣
    const inbox = b2.omnikeep_inbox;
    let inboxInner = "";
    if (!inbox || inbox.status !== "ok") {
      inboxInner = renderB2StatusNotice(inbox);
    } else {
      const liveTotal = Number(inbox.live_total) || 0;
      const keptTotal = Number(inbox.kept_total) || 0;
      const mustTotal = Number(inbox.must_total) || 0;
      const ledgerTotal = Number(inbox.ledger_total) || 0;
      const ledgerBad = Number(inbox.ledger_bad_lines) || 0;
      const disp = inbox.ledger_by_disposition || {};
      const byDec = inbox.by_decision || {};
      const approveCount = Number(byDec.approve_l2) || 0;

      const allItems = Array.isArray(inbox.items) ? inbox.items : [];
      const isPriorityItem = (it) => {
        const lenses = Array.isArray(it.lenses) ? it.lenses : [];
        return Boolean(it.kept) || lenses.includes("must") || it.decision === "approve_l2";
      };
      const priorityCount = allItems.filter(isPriorityItem).length;
      const l2VisibleCount = allItems.filter((it) => it.decision === "approve_l2").length;
      const filtered = allItems.filter((it) => {
        if (state.b2InboxFilter === "priority") return isPriorityItem(it);
        if (state.b2InboxFilter === "approve_l2") return it.decision === "approve_l2";
        return true;
      });
      const cap = state.b2InboxExpanded ? 30 : 8;
      const shown = filtered.slice(0, cap);

      const rowsHtml = shown.length
        ? `<div class="b2-inbox-list">${shown.map((it) => {
            const url = safeUrl(it.url);
            const lenses = Array.isArray(it.lenses) ? it.lenses : [];
            const tags = [];
            if (it.kept) tags.push(`<span class="tag tag-accent">kept</span>`);
            if (lenses.includes("must")) tags.push(`<span class="tag tag-warn">lens:must</span>`);
            for (const ln of lenses) {
              if (ln !== "must") tags.push(`<span class="tag">lens:${esc(ln)}</span>`);
            }
            if (it.decision) {
              const dLabel = B2_DECISION_LABELS[it.decision] || it.decision;
              const dCls = it.decision === "approve_l2" ? "tag-accent" : it.decision === "rejected" ? "tag-danger" : "";
              tags.push(`<span class="tag ${dCls}">${esc(dLabel)}</span>`);
            }
            if (it.target_project) tags.push(`<span class="tag">${esc(it.target_project)}</span>`);
            const titleEl = url
              ? `<a class="b2-inbox-link" href="${esc(url)}" target="_blank" rel="noopener">${esc(it.title || it.item_id)} ${ICON.ext}</a>`
              : `<span class="b2-inbox-title">${esc(it.title || it.item_id)}</span>`;
            return `
              <div class="b2-inbox-row">
                <div class="b2-inbox-main">
                  ${titleEl}
                  ${it.trigger_when ? `<div class="b2-inbox-sub">觸發條件：${esc(it.trigger_when)}</div>` : ""}
                </div>
                ${tags.length ? `<div class="b2-inbox-tags">${tags.join("")}</div>` : ""}
              </div>`;
          }).join("")}</div>`
        : `<p class="empty-muted">此篩選條件下沒有待辦項目。</p>`;

      const expandBtn = filtered.length > 8
        ? `<button type="button" class="btn btn-sm btn-quiet b2-more-btn" data-b2-inbox-toggle>${state.b2InboxExpanded ? "收合清單" : `展開其餘 ${Math.min(filtered.length, 30) - shown.length} 筆（共 ${filtered.length} 筆）`}</button>`
        : "";

      inboxInner = `
        <div class="b2-kpi-row">
          <div class="b2-kpi"><span class="b2-kpi-l">活卡</span><span class="b2-kpi-v num">${liveTotal}</span></div>
          <div class="b2-kpi"><span class="b2-kpi-l">已留存</span><span class="b2-kpi-v num">${keptTotal}</span></div>
          <div class="b2-kpi"><span class="b2-kpi-l">必看</span><span class="b2-kpi-v num ${mustTotal > 0 ? "is-warn" : ""}">${mustTotal}</span></div>
          <div class="b2-kpi"><span class="b2-kpi-l">帳本已消化</span><span class="b2-kpi-v num">${ledgerTotal}</span></div>
        </div>
        <div class="b2-subline num">
          帳本明細：已內化 ${Number(disp.internalized) || 0} · 已略過 ${Number(disp.dismissed) || 0}${approveCount > 0 ? ` · 待實測 L2 ${approveCount}` : ""}${ledgerBad > 0 ? ` · <span class="is-danger">壞行 ${ledgerBad}</span>` : ""}
        </div>
        <div class="seg-filters b2-filter-row" role="group" aria-label="篩選 OmniKeep 收件匣">
          <button type="button" class="seg-btn ${state.b2InboxFilter === "all" ? "is-active" : ""}" data-b2-inbox-filter="all" aria-pressed="${state.b2InboxFilter === "all"}">全部 <span class="num">${allItems.length}</span></button>
          <button type="button" class="seg-btn ${state.b2InboxFilter === "priority" ? "is-active" : ""}" data-b2-inbox-filter="priority" aria-pressed="${state.b2InboxFilter === "priority"}">必看／留存 <span class="num">${priorityCount}</span></button>
          <button type="button" class="seg-btn ${state.b2InboxFilter === "approve_l2" ? "is-active" : ""}" data-b2-inbox-filter="approve_l2" aria-pressed="${state.b2InboxFilter === "approve_l2"}">待實測 L2 <span class="num">${l2VisibleCount}</span></button>
        </div>
        ${rowsHtml}
        ${expandBtn}`;
    }

    // 右欄：多帳號額度快照條
    const acct = b2.accounts_summary;
    let acctInner = "";
    if (!acct || acct.status !== "ok") {
      acctInner = renderB2StatusNotice(acct);
    } else {
      const list = Array.isArray(acct.accounts) ? acct.accounts : [];
      if (!list.length) {
        acctInner = `<p class="empty-muted">尚未登記任何帳號實例。</p>`;
      } else {
        // 優先呈現有實際百分比的帳號，其餘依 provider 與名稱排序
        const sorted = [...list].sort((a, b) => {
          const aKnown = typeof a.used_pct === "number" && Number.isFinite(a.used_pct) ? 0 : 1;
          const bKnown = typeof b.used_pct === "number" && Number.isFinite(b.used_pct) ? 0 : 1;
          if (aKnown !== bKnown) return aKnown - bKnown;
          const pOrder = { claude: 0, codex: 1, agy: 2 };
          const pa = pOrder[a.provider] ?? 9;
          const pb = pOrder[b.provider] ?? 9;
          if (pa !== pb) return pa - pb;
          return String(a.instance || "").localeCompare(String(b.instance || ""));
        });
        const shown = state.b2AccountsExpanded ? sorted : sorted.slice(0, 8);
        const knownCount = list.filter((a) => typeof a.used_pct === "number" && Number.isFinite(a.used_pct)).length;
        const rowsHtml = shown.map((a) => {
          const hasPct = typeof a.used_pct === "number" && Number.isFinite(a.used_pct);
          const pct = hasPct ? Math.max(0, Math.min(100, Math.round(a.used_pct * 10) / 10)) : null;
          const barCls = !hasPct ? "is-unknown" : pct >= 90 ? "is-danger" : pct >= 75 ? "is-warn" : "is-ok";
          const rst = fmtWhen(a.resets_at);
          const prov = B2_PROVIDER_LABELS[a.provider] || String(a.provider || "");
          return `
            <div class="b2-acct-row">
              <div class="b2-acct-head">
                <span class="b2-acct-id"><b>${esc(a.instance)}</b> <span class="tag">${esc(prov)}</span></span>
                <span class="b2-acct-val num ${barCls}">${hasPct ? `已用 ${pct}%` : "未知"}</span>
              </div>
              <div class="b2-bar"><i class="${barCls}" style="width:${hasPct ? pct : 0}%"></i></div>
              ${rst ? `<div class="b2-acct-sub">${esc(rst)} 重置</div>` : ""}
            </div>`;
        }).join("");
        const moreBtn = sorted.length > 8
          ? `<button type="button" class="btn btn-sm btn-quiet b2-more-btn" data-b2-acct-toggle>${state.b2AccountsExpanded ? "收合帳號清單" : `展開全部 ${sorted.length} 個帳號`}</button>`
          : "";
        acctInner = `
          <div class="b2-subline num">共 ${list.length} 個帳號實例 · ${knownCount} 個有即時已用百分比（其餘標示未知）</div>
          <div class="b2-acct-list">${rowsHtml}</div>
          ${moreBtn}`;
      }
    }

    return `
      <div class="home-two-col b2-home-grid" id="b2-home-deck" data-b2-state="ok">
        <section class="panel-card b2-home-card" id="b2-inbox-card" aria-label="OmniKeep 雙向收件匣">
          <div class="panel-head">
            <div>
              <h2>OmniKeep 雙向收件匣</h2>
              <p>${esc(snapMeta)}</p>
            </div>
            ${renderB2RefreshBtn("刷新快照")}
          </div>
          ${inboxInner}
        </section>

        <section class="panel-card b2-home-card" id="b2-accounts-card" aria-label="多帳號額度快照條">
          <div class="panel-head">
            <div>
              <h2>多帳號額度快照條</h2>
              <p>唯讀消費 snapshot.json b2.accounts_summary</p>
            </div>
            <button type="button" class="btn btn-sm" data-goto-tab="accounts">完整額度頁</button>
          </div>
          ${acctInner}
        </section>
      </div>`;
  }

  function renderB2AccountsNotice() {
    const res = resolveB2Contract(state.snapshot);
    if (res.state === "downgraded") {
      return `
        <div class="alert-strip" id="b2-accounts-notice" style="margin:0 0 16px;">
          <div class="alert-strip-msg">${ICON.alert}<span><b>snapshot.json v2.1</b>：${esc(res.notice)}（${esc(res.detail)}）</span></div>
          ${renderB2RefreshBtn()}
        </div>`;
    }
    if (res.state === "ok") {
      const acct = res.b2?.accounts_summary;
      if (!acct || acct.status !== "ok") {
        const st = acct ? String(acct.status || "unavailable") : "unavailable";
        const rsn = acct?.reason ? String(acct.reason) : B2_UPGRADE_NOTICE;
        return `
          <div class="alert-strip" id="b2-accounts-notice" style="margin:0 0 16px;">
            <div class="alert-strip-msg">${ICON.alert}<span><b>snapshot.json accounts_summary</b>（${esc(st)}）：${esc(rsn)}</span></div>
            ${renderB2RefreshBtn()}
          </div>`;
      }
    }
    return "";
  }

  async function loadSnapshot(silent = false) {
    try {
      state.snapshot = await api("/api/snapshot", { cache: "no-store" });
      if (state.bootstrap && state.bootstrap.onboarding_completed && !state.forceSetupWizard) renderHome();
      if (state.overview) {
        renderList();
        renderInspector();
      }
      if (state.accounts) renderAccounts();
      return true;
    } catch (err) {
      if (!state.snapshot) {
        state.snapshot = { exists: false, load_error: err.message || "無法連線" };
        if (state.bootstrap && state.bootstrap.onboarding_completed && !state.forceSetupWizard) renderHome();
        if (state.overview) {
          renderList();
          renderInspector();
        }
        if (state.accounts) renderAccounts();
      }
      if (!silent) showToast(`讀取快照失敗：${err.message}`);
      return false;
    }
  }

  async function refreshSnapshot() {
    if (state.snapshotLoading) return;
    state.snapshotLoading = true;
    if (state.bootstrap && state.bootstrap.onboarding_completed && !state.forceSetupWizard) renderHome();
    if (state.overview) renderInspector();
    if (state.accounts) renderAccounts();
    try {
      state.snapshot = await api("/api/snapshot/refresh", { method: "POST", body: "{}" });
      showToast("已重新採集並更新 snapshot.json");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.snapshotLoading = false;
      if (state.bootstrap && state.bootstrap.onboarding_completed && !state.forceSetupWizard) renderHome();
      if (state.overview) {
        renderList();
        renderInspector();
      }
      if (state.accounts) renderAccounts();
    }
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("#toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.hidden = true;
    }, 3000);
  }

  const READONLY_MSG = "經 Tailscale 開啟時為唯讀檢視；請在這台電腦本機開啟面板進行變更";

  async function api(url, opts = {}) {
    const method = (opts.method || "GET").toUpperCase();
    const write = method !== "GET" && method !== "HEAD";
    if (write && !state.session.writable) throw new Error(READONLY_MSG);
    const headers = {};
    if (opts.body) headers["Content-Type"] = "application/json";
    if (write && state.session.token) headers["X-OmniKit-Token"] = state.session.token;
    const res = await fetch(url, { ...opts, headers });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `請求失敗（${res.status}）`);
    return data;
  }

  async function copyText(text, label = "") {
    try {
      if (navigator.clipboard && window.isSecureContext) {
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
      showToast(`已複製${label}`);
    } catch {
      showToast("複製失敗，請手動選取");
    }
  }

  function initTheme() {
    try {
      const saved = localStorage.getItem("omnikit-theme");
      if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
    } catch {
      // 私密瀏覽讀不到時跟隨系統
    }
  }

  function toggleTheme() {
    const cur = document.documentElement.dataset.theme;
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const isDarkNow = cur ? cur === "dark" : prefersDark;
    const next = isDarkNow ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("omnikit-theme", next);
    } catch {
      // ignore
    }
  }

  // ---------- 分頁切換 ----------
  function switchTab(tab) {
    state.activeTab = tab;
    for (const btn of $$("[data-tab]")) {
      if (btn.dataset.tab === tab) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    }
    for (const sec of $$(".tab-panel")) sec.hidden = sec.id !== `tab-${tab}`;
    syncDetailChrome();
    if (tab === "tools") {
      renderWorkbenchTab();
      if (state.workbenchView === "catalog" && !state.tools) loadTools(false);
    }
    if (tab === "accounts") {
      if (!state.doctor) loadDoctor(false);
      void loadAccounts(false);
    }
    if (tab === "settings") {
      renderSettingsPage();
    }
  }

  function setMobileDetail(open) {
    state.mobileDetail = Boolean(open);
    $("#tab-cockpit").classList.toggle("mobile-detail", state.mobileDetail);
    syncDetailChrome();
    if (state.mobileDetail) $("#main-scroll").scrollTop = 0;
  }

  function syncDetailChrome() {
    document.body.classList.toggle("in-detail", state.activeTab === "cockpit" && state.mobileDetail);
  }

  // ---------- 預算與草稿計算 ----------
  function normalizeAgentKey(raw) {
    const k = String(raw || "").trim().toLowerCase();
    if (k === "claude" || k === "claude-code") return "claude-code";
    if (k === "agy" || k === "antigravity") return "antigravity";
    return k;
  }

  function filterCompatibleTools(toolIds, boot) {
    const installed = (boot?.installed_agents || []).map(normalizeAgentKey).filter(Boolean);
    if (!installed.length) return new Set(toolIds);
    const byId = new Map((boot?.workbench?.items || []).map((it) => [it.id, it]));
    const out = new Set();
    for (const tid of toolIds) {
      const item = byId.get(tid);
      if (!item) continue;
      if (item.needs_key) continue;
      const works = (item.compatible_agents || item.works_with || []).map(normalizeAgentKey).filter(Boolean);
      if (!works.length || works.some((w) => installed.includes(w))) {
        out.add(tid);
      }
    }
    return out;
  }

  function initSetupDraft(boot) {
    if (!boot) return;
    const prev = boot.previous_answers || {};
    const items = boot.workbench?.items || [];
    const baseEnabled = items.filter((i) => i.enabled).map((i) => i.id);
    const enabledTools = boot.onboarding_completed
      ? new Set(baseEnabled)
      : filterCompatibleTools(baseEnabled, boot);
    const defaultProfName = boot.is_handwritten_profile
      ? `${boot.active_profile}-panel`
      : (boot.active_profile !== "default" ? boot.active_profile : (boot.suggested_profile || "personal"));
    state.setupDraft = {
      profileName: defaultProfName,
      preset: "fullstack-app",
      doneCheck: boot.done_check || "log",
      language: prev.language || "zh-TW",
      verbosity: prev.verbosity || "concise",
      autonomy: prev.autonomy || "balanced",
      domains: new Set(prev.domains?.length ? prev.domains : ["software-dev"]),
      pains: new Set(prev.pains?.length ? prev.pains : ["anti-fake-done", "no-verification", "guesses", "scope-creep", "manual-steps"]),
      evaluateTools: Boolean(prev.evaluate_tools),
      background: prev.background || "",
      projects: prev.projects || null,
      tools: enabledTools,
      importCandidates: new Set((boot.candidate_projects || []).slice(0, 3).map((c) => c.path)),
    };
  }

  function computeDraftBudget(enabledSet) {
    const items = state.bootstrap?.workbench?.items || [];
    const totals = { "claude-code": 1970, codex: 1970, antigravity: 1970 };
    for (const it of items) {
      if (!enabledSet.has(it.id)) continue;
      const c = it.context_cost || {};
      totals["claude-code"] += Number(c["claude-code"] || 0);
      totals.codex += Number(c.codex || 0);
      totals.antigravity += Number(c.antigravity || 0);
    }
    const out = {};
    for (const [k, tok] of Object.entries(totals)) {
      const pct = Math.round((tok / 200000) * 1000) / 10;
      const level = tok >= 20000 ? "danger" : tok >= 10000 ? "warn" : "ok";
      out[k] = { tokens: tok, percent_of_200k: pct, level };
    }
    return out;
  }

  function renderBudgetHtml(budget, title = "開場常駐 Context 預算估算（以 200k 視窗為基準，建議控制在 5% 內）") {
    if (!budget) return "";
    const cells = ["claude-code", "codex", "antigravity"].map((ag) => {
      const b = budget[ag] || { tokens: 0, percent_of_200k: 0, level: "ok" };
      const barPct = Math.min(100, Math.max(2, b.percent_of_200k * 5));
      const lvlCls = b.level === "danger" ? "is-danger" : b.level === "warn" ? "is-warn" : "";
      const note = b.level === "danger" ? "偏高，建議關閉不常用常駐工具" : b.level === "warn" ? "接近 5% 提醒線" : "精簡健康";
      return `
        <div class="budget-cell ${lvlCls}">
          <div class="budget-top"><b>${esc(AGENT_DISPLAY[ag] || ag)}</b><span class="num">${b.tokens.toLocaleString()} tokens (${b.percent_of_200k}%)</span></div>
          <div class="budget-bar"><i style="width:${barPct}%"></i></div>
          <div class="budget-sub">${note}</div>
        </div>`;
    });
    return `
      <div class="budget-head">
        <h3>${esc(title)}</h3>
        <span class="muted-sm">按需讀取的技能不占開場額度</span>
      </div>
      <div class="budget-grid">${cells.join("")}</div>`;
  }

  // ---------- 漂移橫幅 ----------
  function renderDrifts() {
    const el = $("#drift-banner");
    const drifts = state.bootstrap?.drifts || [];
    if (!drifts.length || !state.session.writable) {
      el.hidden = true;
      el.innerHTML = "";
      return;
    }
    el.hidden = false;
    el.innerHTML = drifts.map((d) => `
      <div class="drift-item">
        <div class="drift-msg"><i></i><span><b>偵測到外部修改</b>：${esc(d.title)}</span></div>
        <div class="drift-actions">
          <button type="button" class="btn btn-sm" data-drift-id="${esc(d.id)}" data-drift-act="adopt">採用外部修改</button>
          <button type="button" class="btn btn-sm" data-drift-id="${esc(d.id)}" data-drift-act="restore">還原面板設定</button>
          <button type="button" class="btn btn-sm btn-quiet" data-drift-id="${esc(d.id)}" data-drift-act="snooze">暫緩 7 天</button>
        </div>
      </div>`).join("");
  }

  // ---------- 首頁渲染（開箱精靈 vs 日常總覽） ----------
  function renderHome() {
    const root = $("#home-root");
    const boot = state.bootstrap;
    if (!boot) return;
    renderDrifts();

    const showWizard = !boot.onboarding_completed || state.forceSetupWizard;
    if (showWizard) {
      if (!state.setupDraft) initSetupDraft(boot);
      const d = state.setupDraft;
      const draftBudget = computeDraftBudget(d.tools);
      const agentsHtml = (boot.agents || []).map((a) => `
        <span class="agent-pill ${a.found ? "is-found" : ""}">
          <i></i>${esc(a.name)} · ${a.found ? "已偵測就緒" : "尚未安裝（可略過）"}
        </span>`).join("");

      const presetsHtml = (boot.workbench?.presets || []).map((p) => `
        <button type="button" class="preset-card ${d.preset === p.id ? "is-selected" : ""}" data-pick-preset="${esc(p.id)}">
          <span class="preset-card-title"><span>${esc(p.name)}</span>${d.preset === p.id ? `<span class="tag tag-accent">已選</span>` : ""}</span>
          <span class="preset-card-sub">${esc(p.summary)}</span>
        </button>`).join("");

      const habitsHtml = (boot.habits_catalog || []).map((h) => {
        const checked = d.pains.has(h.id);
        return `
          <label class="habit-item ${checked ? "is-checked" : ""}">
            <input type="checkbox" data-wizard-habit="${esc(h.id)}" ${checked ? "checked" : ""}>
            <span>${esc(h.label)}</span>
          </label>`;
      }).join("");
      const wizHabitHint = formatHabitHint(d.pains.size);

      const quickTools = (boot.workbench?.items || []).filter((it) => it.layer === "L1" || it.layer === "L2" || it.status === "default");
      const quickToolsHtml = quickTools.map((it) => {
        const on = d.tools.has(it.id);
        const lockedKey = it.needs_key ? `（需環境變數 ${it.needs_key}）` : "";
        const modeTag = it.install_badge || (it.install_mode === "manual" ? "記錄偏好" : "一鍵啟停");
        return `
          <div class="quick-tool-row ${on ? "is-on" : ""}">
            <div class="qt-main">
              <div class="qt-title">
                <span>${esc(it.name)}</span>
                <span class="tag">${esc(modeTag)}</span>
                ${it.recommended_reason ? `<span class="tag tag-accent">推薦</span>` : ""}
              </div>
              <div class="qt-desc">${esc(it.summary)}${esc(lockedKey)}</div>
            </div>
            <button type="button" role="switch" aria-checked="${on}" aria-label="切換 ${esc(it.name)}" class="switch-btn" data-wizard-tool="${esc(it.id)}"></button>
          </div>`;
      }).join("");

      const cands = boot.candidate_projects || [];
      const candBlock = cands.length
        ? `<div class="panel-card">
            <div class="panel-head">
              <div>
                <h2>順手納管這台電腦上的專案（選填）</h2>
                <p>勾選後會自動建立本機狀態板（NOW.md），完全不需要先建 GitHub 私人儲存庫</p>
              </div>
            </div>
            <div class="cand-list">
              ${cands.slice(0, 6).map((c) => `
                <label class="cand-row">
                  <span><b>${esc(c.name)}</b> <span class="cand-path">${esc(c.path)}</span></span>
                  <input type="checkbox" data-wizard-cand="${esc(c.path)}" data-cand-name="${esc(c.name)}" ${d.importCandidates.has(c.path) ? "checked" : ""} style="width:18px;height:18px;accent-color:var(--accent);">
                </label>`).join("")}
            </div>
          </div>`
        : `<div class="panel-card">
            <div class="panel-head">
              <div>
                <h2>還沒建立任何專案也沒問題</h2>
                <p>先按下方套用工作台，接著就能在首頁一鍵建立你的第一個專案資料夾與破冰提示詞</p>
              </div>
            </div>
          </div>`;

      root.innerHTML = `
        <div class="page-head">
          <div>
            <h1>歡迎使用 OmniKit 本機工作台</h1>
            <p class="page-sub">預設已幫你勾好免金鑰精選工具與防假完工護欄，確認後按下方按鈕一次裝到好</p>
          </div>
          ${boot.onboarding_completed ? `<button type="button" class="btn btn-sm" id="btn-cancel-wizard">返回日常總覽</button>` : ""}
        </div>

        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>1. 本機偵測到的 AI Agent</h2>
              <p>已安裝的 Agent 會自動同步同一份安全底線、個人習慣、核心技能與精選工具</p>
            </div>
          </div>
          <div class="agent-pills">${agentsHtml}</div>
        </div>

        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>2. 你主要想用 AI 做什麼？（點選套用推薦組合）</h2>
              <p>隨時可在「工作台」分頁單獨開關任何工具</p>
            </div>
          </div>
          <div class="preset-grid">${presetsHtml}</div>
        </div>

        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>3. 你希望 AI 遵守哪些習慣？（自由複選，不限數量）</h2>
              <p>已預設勾選「防假完工」與核心工程紀律，徹底終結「只跑假測試就說改好了，一開就壞」</p>
            </div>
          </div>
          <div class="habit-grid">${habitsHtml}</div>
          <div id="wiz-habit-hint" class="muted-sm" style="margin-top:8px;${wizHabitHint ? "" : "display:none;"}">${esc(wizHabitHint)}</div>
          <div class="inline-options">
            <label class="opt-group">
              <span>回覆語言與詳略</span>
              <select id="wiz-lang-verb" class="select-field">
                <option value="zh-TW:concise" ${d.language === "zh-TW" && d.verbosity === "concise" ? "selected" : ""}>繁體中文 · 精簡扼要（推薦）</option>
                <option value="zh-TW:detailed" ${d.language === "zh-TW" && d.verbosity === "detailed" ? "selected" : ""}>繁體中文 · 完整說明理由</option>
                <option value="en:concise" ${d.language === "en" && d.verbosity === "concise" ? "selected" : ""}>English · Concise</option>
                <option value="en:detailed" ${d.language === "en" && d.verbosity === "detailed" ? "selected" : ""}>English · Detailed</option>
              </select>
            </label>
            <label class="opt-group">
              <span>Agent 自動執行程度</span>
              <select id="wiz-autonomy" class="select-field">
                <option value="balanced" ${d.autonomy === "balanced" ? "selected" : ""}>專案內直接改，安裝套件先問（推薦）</option>
                <option value="hands-off" ${d.autonomy === "hands-off" ? "selected" : ""}>大多放手自動做（僅危險紅線先問）</option>
                <option value="cautious" ${d.autonomy === "cautious" ? "selected" : ""}>每步先列計畫等我同意</option>
              </select>
            </label>
            <label class="opt-group">
              <span>完工檢查護欄（done_check）</span>
              <select id="wiz-done-check" class="select-field">
                <option value="log" ${d.doneCheck === "log" ? "selected" : ""}>僅記錄，不阻斷對話（推薦預設）</option>
                <option value="block" ${d.doneCheck === "block" ? "selected" : ""}>強制攔截未驗證收尾</option>
                <option value="off" ${d.doneCheck === "off" ? "selected" : ""}>關閉檢查</option>
              </select>
            </label>
            <label class="opt-group">
              <span>${boot.is_handwritten_profile ? "另存新設定檔代號（保留原手寫 AGENTS.md）" : "個人設定檔代號（小寫英數）"}</span>
              <input id="wiz-prof-name" type="text" class="composer-input" value="${esc(d.profileName)}" style="min-height:38px;">
            </label>
          </div>
        </div>

        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>4. 精選免金鑰工作台套件</h2>
              <p>勾選後自動同步至支援的 Agent（需外部 API Key 的工具預設不勾選，不卡安裝）</p>
            </div>
          </div>
          <div class="budget-panel" id="wiz-budget-box" style="margin-bottom:16px;">
            ${renderBudgetHtml(draftBudget)}
          </div>
          <div class="quick-tool-list">${quickToolsHtml}</div>
        </div>

        ${candBlock}

        <div class="panel-card" style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;" data-write-only>
          <div>
            <b style="font-size:15px;">準備就緒</b>
            <div class="muted-sm">所有設定存在本機 ~/.omnikit，不會污染專案 git status，隨時可一鍵修改或還原</div>
          </div>
          <button type="button" class="btn btn-lg btn-accent" id="btn-apply-wizard">一鍵套用工作台與個人設定</button>
        </div>
      `;
      return;
    }

    // 日常控制總覽
    const ov = state.overview;
    const enabledCount = (boot.workbench?.items || []).filter((i) => i.enabled).length;
    const foundAgents = (boot.agents || []).filter((a) => a.found);
    const blockedCount = ov?.summary?.blocked_on_me ?? 0;
    const projTotal = ov?.summary?.total ?? 0;
    const dcLabel = boot.done_check === "block" ? "強制攔截中" : boot.done_check === "log" ? "僅記錄" : "已關閉";
    const trip30 = boot.tripwire?.recent_30d ?? 0;
    const statusModeTxt = boot.status_repo?.mode === "remote" ? "已綁定遠端同步庫" : "本機免帳號版本庫";
    const cands = boot.candidate_projects || [];

    const shortcutsHtml = (boot.cli_shortcuts || []).map((s) => `
      <div class="prompt-copy-row">
        <div class="prompt-copy-main">
          <div class="prompt-copy-cmd">${esc(s.cmd)} <span class="tag">${esc(s.agent)}</span></div>
          <div class="prompt-copy-desc">${esc(s.desc)}</div>
        </div>
        <button type="button" class="btn btn-sm" data-copy-raw="${esc(s.cmd)}">${ICON.copy}複製</button>
      </div>`).join("");

    const candSection = cands.length
      ? `<div class="cand-list">
          ${cands.slice(0, 5).map((c) => `
            <div class="cand-row">
              <div><b>${esc(c.name)}</b><div class="cand-path">${esc(c.path)}</div></div>
              <button type="button" class="btn btn-sm" data-import-one="${esc(c.path)}" data-import-name="${esc(c.name)}" data-write-only>匯入狀態板</button>
            </div>`).join("")}
        </div>`
      : `<p class="empty-muted">目前常見開發目錄沒有尚未納管的專案。你可以隨時建立一個全新的練習或正式專案。</p>`;

    root.innerHTML = `
      <div class="page-head">
        <div>
          <h1>本機控制面板總覽</h1>
          <p class="page-sub">目前設定檔：<b>${esc(boot.active_profile)}</b> · 狀態板：${esc(statusModeTxt)} · 已接上 ${foundAgents.map((a) => esc(a.name)).join("、") || "尚無 Agent"}</p>
        </div>
        <div class="head-btn-row" data-write-only>
          <button type="button" class="btn btn-sm" id="btn-reopen-wizard">快速設定精靈</button>
          <button type="button" class="btn btn-sm btn-primary" id="btn-home-new-proj">${projTotal > 0 ? "建立新專案" : "建立第一個新專案"}</button>
        </div>
      </div>

      <div id="runtime-strip">${runtimeStripHtml()}</div>

      <div class="stat-strip">
        <button type="button" class="stat-box" data-goto-tab="cockpit">
          <span class="stat-label">專案狀態板（NOW.md）</span>
          <span class="stat-value">${projTotal} 個專案</span>
          <span class="stat-note">${blockedCount > 0 ? `有 ${blockedCount} 個卡在你身上等你拍板` : "目前無阻塞項目，點此檢視進度"}</span>
        </button>
        <button type="button" class="stat-box" data-goto-tab="tools">
          <span class="stat-label">精選工作台套件</span>
          <span class="stat-value">已啟用 ${enabledCount} 項</span>
          <span class="stat-note">Claude 開場約 ${(boot.workbench?.budget?.["claude-code"]?.percent_of_200k ?? 1.1)}% · 點此管理</span>
        </button>
        <button type="button" class="stat-box" data-goto-tab="settings">
          <span class="stat-label">防假完工護欄（done_check）</span>
          <span class="stat-value">${esc(dcLabel)}</span>
          <span class="stat-note">近 30 天擋下 ${boot.tripwire?.blocked_30d ?? 0} 次 · 記錄 ${boot.tripwire?.logged_30d ?? trip30} 次</span>
        </button>
        <button type="button" class="stat-box" data-goto-tab="accounts">
          <span class="stat-label">本機 Agent 與額度</span>
          <span class="stat-value">${foundAgents.length} 家已就緒</span>
          <span class="stat-note">點此查看健康檢查（Doctor）與剩餘額度</span>
        </button>
      </div>

      ${renderThreadCommandDeck(ov)}

      ${renderB2HomeDeck()}

      <div class="home-two-col">
        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>對話中隨時可用的快捷指令</h2>
              <p>複製貼進 Claude Code、Codex 或 Antigravity 即可觸發</p>
            </div>
          </div>
          <div class="prompt-copy-list">${shortcutsHtml}</div>
        </div>

        <div class="panel-card">
          <div class="panel-head">
            <div>
              <h2>快速開始新專案或匯入資料夾</h2>
              <p>免設定 GitHub 私人 repo，所有進度與歷史自動保存在本機</p>
            </div>
            <button type="button" class="btn btn-sm btn-primary" id="btn-card-starter" data-write-only>建立新專案</button>
          </div>
          ${candSection}
        </div>
      </div>
    `;
  }

  // ---------- 自動對帳輪詢 ----------
  function staleLocalCount() {
    return (state.overview?.projects || []).filter((p) => p.stale && p.local_available).length;
  }

  function syncPolling(reconcile) {
    const busy = Boolean(reconcile?.busy);
    const banner = $("#reconcile-banner");
    const bannerText = $("#reconcile-banner-text");
    const allBtn = $("#btn-reconcile-all");
    const allLabel = $("#reconcile-all-label");
    const stale = staleLocalCount();

    if (busy) {
      const running = reconcile.running_project;
      const runJob = running ? reconcile.jobs?.[running] : null;
      const rest = Math.max(0, (reconcile.active_count || 1) - 1);
      banner.hidden = false;
      bannerText.innerHTML = runJob
        ? `<b>更新狀態板中</b> ${esc(runJob.project_name)}${rest ? `，後面還有 ${rest} 個` : ""}`
        : `<b>更新狀態板中</b> 還有 ${reconcile.active_count} 個專案`;
      allLabel.textContent = "對帳中";
      allBtn.disabled = true;
      allBtn.classList.remove("btn-primary");
      if (!state.pollTimer) state.pollTimer = setInterval(pollReconcile, 3000);
    } else {
      banner.hidden = true;
      allBtn.disabled = false;
      allLabel.textContent = stale > 0 ? `對帳 ${stale}` : "對帳";
      allBtn.classList.toggle("btn-primary", stale > 0);
      if (state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
      }
      if (state.wasBusy) showToast("狀態板已更新完成");
    }
    state.wasBusy = busy;
  }

  async function pollReconcile() {
    try {
      const rec = await api("/api/reconcile/status");
      if (state.overview) {
        const prevRunning = state.overview.reconcile?.running_project;
        const prevActive = state.overview.reconcile?.active_count || 0;
        state.overview.reconcile = rec;
        if (rec.active_count !== prevActive || rec.running_project !== prevRunning || !rec.busy) {
          await loadOverview(false, true);
          return;
        }
        syncPolling(rec);
        renderInspector();
      }
    } catch {
      // 下一輪重試
    }
  }

  async function triggerReconcile(projectId) {
    try {
      const res = await api(`/api/projects/${encodeURIComponent(projectId)}/reconcile`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      if (state.overview) state.overview.reconcile = res.reconcile;
      showToast(`已開始更新 ${projectId} 狀態板`);
      syncPolling(res.reconcile);
      renderList();
      renderInspector();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function triggerReconcileAll() {
    const stale = staleLocalCount();
    let confirmAll = false;
    if (stale === 0) {
      const local = (state.overview?.projects || []).filter((p) => p.local_available && !p.remote_only).length;
      if (local === 0) {
        showToast("沒有需要對帳的本機專案");
        return;
      }
      confirmAll = window.confirm(`目前沒有過期的專案。要把全部 ${local} 個本機專案重新對帳更新嗎？`);
      if (!confirmAll) return;
    }
    try {
      const res = await api("/api/reconcile-all", {
        method: "POST",
        body: JSON.stringify(stale > 0 ? { only_stale: true } : { only_stale: false, confirm_all: confirmAll }),
      });
      if (state.overview) state.overview.reconcile = res.reconcile;
      const n = res.queued?.length || 0;
      showToast(n === 0 ? "沒有需要對帳的本機專案" : `已排入 ${n} 個專案依序更新`);
      syncPolling(res.reconcile);
      renderList();
      renderInspector();
    } catch (err) {
      showToast(err.message);
    }
  }

  // ---------- 載入 Bootstrap 與 Overview ----------
  async function loadBootstrap(force = false) {
    try {
      state.bootstrap = await api(`/api/bootstrap${force ? "?refresh=1" : ""}`);
      renderHome();
      if (state.activeTab === "tools") renderWorkbenchTab();
      if (state.activeTab === "settings") renderSettingsPage();
    } catch (err) {
      $("#home-root").innerHTML = `<div class="empty-inline">讀取環境資訊失敗：${esc(err.message)}</div>`;
    }
  }

  async function loadOverview(sync = false, silent = false) {
    const syncBtn = $("#btn-sync");
    if (!silent && syncBtn) syncBtn.disabled = true;
    try {
      const data = await api(`/api/overview${sync ? "?sync=1" : ""}`);
      state.overview = data;
      if (!state.selectedId || !data.projects.some((p) => p.id === state.selectedId)) {
        state.selectedId = data.projects[0]?.id || null;
      }
      renderOverview();
      if (state.bootstrap && state.bootstrap.onboarding_completed && !state.forceSetupWizard) renderHome();
      if (sync || !state.snapshot || state.snapshot.exists === false) void loadSnapshot(true);
      if (sync) showToast(data.sync?.synced ? "已同步狀態板並重新整理" : "已重新掃描本機專案");
      return true;
    } catch (err) {
      // 背景靜默重讀失敗時保留畫面上的舊資料（由「控制平面失聯或快照過期」橫幅示警），不把清單洗成錯誤訊息
      if (!silent || !state.overview) {
        $("#project-list").innerHTML = `<div class="empty-inline">讀取失敗：${esc(err.message)}</div>`;
      }
      if (!silent) showToast(err.message);
      return false;
    } finally {
      if (syncBtn) syncBtn.disabled = false;
    }
  }

  // ---------- 專案清單與詳情 ----------
  function filteredProjects() {
    const ov = state.overview;
    if (!ov) return [];
    const term = state.search.trim().toLowerCase();
    return ov.projects.filter((p) => {
      if (state.filter === "stale" && !p.stale) return false;
      if (state.filter !== "all" && state.filter !== "stale" && p.lane !== state.filter) return false;
      if (!term) return true;
      const hay = [
        p.name,
        p.id,
        ...(p.now.conclusions || []),
        ...(p.now.decisions || []),
        ...(p.now.critiques || []).map((c) => c.text),
        p.now.next_action?.text || "",
        p.git?.branch || "",
        p.git?.last_subject || "",
        ...((p.previews?.packs || []).map((pk) => `${pk.title} ${pk.summary} ${pk.question || ""}`)),
      ].join(" ").toLowerCase();
      return hay.includes(term);
    });
  }

  function projectPreviewLine(p) {
    const openCrit = (p.now.critiques || []).find((c) => !c.done);
    if (openCrit) return `待改：${openCrit.pain || openCrit.text}`;
    const pendPack = (p.previews?.packs || []).find((pk) => pk.status === "pending");
    if (pendPack) return `待挑選樣品：${pendPack.title}（${pendPack.item_count} 項）`;
    if (p.now.next_action?.text) return stripOwnerTag(p.now.next_action.text);
    if (p.now.conclusions?.[0]) return p.now.conclusions[0];
    if (p.git?.last_subject) return `${p.git.last_hash} ${p.git.last_subject}`;
    return p.stale ? "尚未建立 NOW.md，點一下對帳即可自動產生" : "沒有待辦項目";
  }

  function projectRightTag(p, job) {
    if (job && (job.status === "running" || job.status === "queued")) {
      return { text: job.status === "running" ? "對帳中" : "排隊中", cls: "t-accent" };
    }
    const rtBad = (state.runtime ? rtProject(p.id)?.services?.filter((s) => s.level === "bad" && !s.acknowledged).length : p.runtime_counts?.bad) || 0;
    if (rtBad > 0) return { text: `${rtBad} 個服務異常`, cls: "t-danger" };
    const pendPv = p.previews?.pending_count || 0;
    if (pendPv > 0) return { text: `待選 ${pendPv} 組`, cls: "t-warn" };
    if (p.open_critiques_count > 0) return { text: `待改 ${p.open_critiques_count}`, cls: "t-warn" };
    const behind = p.git?.commits_since_now || 0;
    if (behind > 0) return { text: `落後 ${behind} 個 commit`, cls: "t-warn" };
    if (p.stale) return { text: p.now.exists ? "需更新" : "缺 NOW.md", cls: "t-warn" };
    const prog = p.now.progress;
    if (prog?.total) return { text: `${prog.done}/${prog.total}`, cls: "" };
    return { text: "", cls: "" };
  }

  function renderList() {
    const list = filteredProjects();
    const root = $("#project-list");
    const jobs = state.overview?.reconcile?.jobs || {};

    if (!list.length) {
      root.innerHTML = `<div class="empty-inline">沒有符合條件的專案</div>`;
      return;
    }

    const byLane = Object.fromEntries(LANE_ORDER.map((l) => [l, []]));
    for (const p of list) byLane[p.lane]?.push(p);

    const html = [];
    for (const lane of LANE_ORDER) {
      const items = byLane[lane];
      if (!items.length) continue;
      html.push(`<div class="list-group-head"><span>${LANE_NAMES[lane]}</span><span class="num">${items.length}</span></div>`);
      for (const p of items) {
        const tag = projectRightTag(p, jobs[p.id]);
        const foot = [];
        if (p.git?.available) {
          foot.push(`<span class="f-branch">${esc(p.git.branch)}</span>`);
          if (p.git.dirty_count > 0) foot.push(`<span class="f-warn">未提交 ${p.git.dirty_count}</span>`);
        } else if (p.local_available) {
          foot.push("<span>本機資料夾</span>");
        } else if (p.remote_only) {
          foot.push("<span>遠端</span>");
        }
        if (p.t3?.unsettled_count > 0) foot.push(`<span>${p.t3.unsettled_count} 條對話</span>`);
        if (p.t3?.overloaded_count > 0) foot.push(`<span>${p.t3.overloaded_count} 條紀錄較長</span>`);
        for (const b of renderB2ProjectBadges(p.id)) foot.push(b);
        foot.push(`<span>${esc(p.last_activity_age)}</span>`);

        html.push(`
          <button type="button" class="proj-row ${p.id === state.selectedId ? "is-selected" : ""}" data-select-project="${esc(p.id)}">
            <span class="ball ball-${esc(p.lane)}" aria-hidden="true"></span>
            <span class="row-body">
              <span class="row-top">
                <span class="row-title">${esc(p.name)}</span>
                ${tag.text ? `<span class="row-tag ${tag.cls}">${esc(tag.text)}</span>` : ""}
              </span>
              <span class="row-preview">${esc(projectPreviewLine(p))}</span>
              <span class="row-foot">${foot.join("")}</span>
            </span>
          </button>
        `);
      }
    }
    root.innerHTML = html.join("");
  }

  function decisionHtml(text) {
    const m = String(text).match(/^([^：:]{2,60})[：:]\s*([\s\S]+)$/);
    return m ? `<b>${esc(m[1])}</b>：${esc(m[2])}` : esc(text);
  }

  // ---------- 跨專案待挑選樣品與靜態預覽畫廊 ----------
  const PV_KIND_LABEL = {
    variants: "多版樣品",
    "before-after": "前後對比",
    report: "互動報告",
    "screenshot-check": "截圖驗收",
  };
  const PV_STATUS_LABEL = {
    pending: "待你挑選",
    decided: "已拍板",
    resolved: "已處理",
    archived: "已歸檔",
  };
  const PV_ACTION_LABEL = {
    use: "採用選定版本",
    mix: "混搭以下版本優點",
    regenerate: "依備註再產一批",
    reject: "全部退回重設計",
    acknowledge: "確認已閱報告／驗收",
  };

  function pvKey(pid, packId) {
    return `${pid}::${packId}`;
  }

  function findPreviewPack(pid, packId) {
    const p = state.overview?.projects?.find((x) => x.id === pid);
    const pack = p?.previews?.packs?.find((x) => x.id === packId);
    return p && pack ? { project: p, pack } : null;
  }

  function getPreviewDraft(pid, pack) {
    const key = pvKey(pid, pack.id);
    if (!state.previewDraft[key]) {
      const dec = pack.decision || {};
      const defaultAct = pack.kind === "report" ? "acknowledge" : "use";
      state.previewDraft[key] = {
        picked: new Set(dec.picked_ids || []),
        rejected: new Set(dec.rejected_ids || []),
        itemNotes: { ...(dec.item_notes || {}) },
        note: String(dec.note || ""),
        action: PV_ACTION_LABEL[dec.action] ? dec.action : defaultAct,
        group: "all",
        hideRejected: false,
      };
    }
    return state.previewDraft[key];
  }

  function buildPreviewCopyPrompt(project, pack, draft) {
    const labels = Object.fromEntries((pack.items || []).map((it) => [it.id, it.label]));
    const picked = [...draft.picked];
    const rejected = [...draft.rejected];
    const lines = [
      `【OmniKit 預覽拍板】專案「${project.name}」／預覽包「${pack.title}」（\`${pack.rel_dir}\`）`,
      `- 決定：${PV_ACTION_LABEL[draft.action] || draft.action}（\`${draft.action}\`）`,
    ];
    if (picked.length) {
      lines.push(`- 選中版本：${picked.map((i) => `${labels[i] || i} (\`${i}\`)`).join("、")}`);
    }
    if (rejected.length) {
      lines.push(`- 淘汰排除：${rejected.map((i) => `\`${i}\``).join("、")}`);
    }
    const noteEntries = Object.entries(draft.itemNotes || {}).filter(([, v]) => String(v || "").trim());
    if (noteEntries.length) {
      lines.push("- 分版短評：");
      for (const [iid, txt] of noteEntries) {
        lines.push(`  - ${labels[iid] || iid} (\`${iid}\`): ${String(txt).trim()}`);
      }
    }
    if (String(draft.note || "").trim()) {
      lines.push(`- 總體備註：${String(draft.note).trim()}`);
    }
    lines.push(`- 決策檔：\`${pack.rel_dir}/omnikit.preview.decision.json\``);
    return lines.join("\n");
  }

  function renderPreviewPackCard(p, pack) {
    const draft = getPreviewDraft(p.id, pack);
    const items = pack.items || [];
    const groups = [...new Set(items.map((it) => it.group).filter(Boolean))];
    const visibleItems = items.filter((it) => {
      if (draft.group !== "all" && it.group !== draft.group) return false;
      if (draft.hideRejected && draft.rejected.has(it.id)) return false;
      return true;
    });
    const isPending = pack.status === "pending";
    const statusCls = isPending ? "is-pending" : pack.status === "decided" || pack.status === "resolved" ? "is-decided" : "";
    const pickedCount = draft.picked.size;
    const rejectedCount = draft.rejected.size;
    const isWritable = Boolean(state.session.writable);

    const groupBar = groups.length
      ? `<div class="seg-filters pv-seg" role="group" aria-label="樣品分組">
          <button type="button" class="seg-btn ${draft.group === "all" ? "is-active" : ""}" data-pv-group="${esc(p.id)}" data-pack="${esc(pack.id)}" data-val="all" aria-pressed="${draft.group === "all"}">全部 (${items.length})</button>
          ${groups.map((g) => `<button type="button" class="seg-btn ${draft.group === g ? "is-active" : ""}" data-pv-group="${esc(p.id)}" data-pack="${esc(pack.id)}" data-val="${esc(g)}" aria-pressed="${draft.group === g}">${esc(g)}</button>`).join("")}
        </div>`
      : "";

    const cardsHtml = visibleItems.map((it) => {
      const picked = draft.picked.has(it.id);
      const rejected = draft.rejected.has(it.id);
      const noteVal = draft.itemNotes[it.id] || "";
      const simHint = it.similar_to?.length ? `<span class="pv-pill is-sim" title="與 ${esc(it.similar_to.join(", "))} 多項特徵重疊">近似 ${esc(it.similar_to[0])}</span>` : "";
      const safeU = safePreviewUrl(it.url);
      return `
        <article class="pv-card ${picked ? "is-picked" : ""} ${rejected ? "is-rejected" : ""}">
          <div class="pv-card-top">
            <div>
              <div class="pv-card-title">${esc(it.label)}</div>
              <div class="pv-card-meta">
                ${it.is_baseline ? `<span class="pv-pill is-baseline">現行基準</span>` : ""}
                ${it.group ? `<span class="pv-pill">${esc(it.group)}</span>` : ""}
                ${simHint}
              </div>
            </div>
            <div class="pv-toolbar-group">
              <button type="button" class="btn btn-sm ${picked ? "btn-primary" : ""}" data-pv-pick="${esc(p.id)}" data-pack="${esc(pack.id)}" data-item="${esc(it.id)}" aria-pressed="${picked}" title="勾選為候選版本">${picked ? "★ 已選" : "☆ 候選"}</button>
              <button type="button" class="btn btn-sm btn-quiet" data-pv-reject="${esc(p.id)}" data-pack="${esc(pack.id)}" data-item="${esc(it.id)}" aria-pressed="${rejected}" title="${rejected ? "取消淘汰" : "淘汰此版"}">${rejected ? "復原" : "✕"}</button>
            </div>
          </div>
          ${it.desc ? `<p class="pv-card-desc">${esc(it.desc)}</p>` : ""}
          <div class="pv-card-actions">
            ${safeU ? `<button type="button" class="btn btn-sm" data-pv-open-dlg="${esc(p.id)}" data-pack="${esc(pack.id)}" data-item="${esc(it.id)}" data-mode="single">預覽</button>` : ""}
            ${safeU ? `<button type="button" class="btn btn-sm" data-pv-popup="${esc(safeU)}" data-vp="phone" data-title="${esc(it.id)}">手機窗</button>` : ""}
            ${safeU ? `<button type="button" class="btn btn-sm" data-pv-popup="${esc(safeU)}" data-vp="desktop" data-title="${esc(it.id)}">桌機窗</button>` : ""}
          </div>
          <input type="text" class="pv-card-note" data-pv-item-note="${esc(p.id)}" data-pack="${esc(pack.id)}" data-item="${esc(it.id)}" value="${esc(noteVal)}" placeholder="這版單獨短評（例：喜歡底部導覽列）">
        </article>`;
    }).join("");

    const decidedBanner = pack.decision && !isPending
      ? `<div class="pv-decided-summary">
          <span>上次拍板：<b>${esc(PV_ACTION_LABEL[pack.decision.action] || pack.decision.action)}</b>${pack.decision.picked_ids?.length ? ` · 選定 ${esc(pack.decision.picked_ids.join("、"))}` : ""}${pack.decision.note ? ` · ${esc(pack.decision.note)}` : ""}</span>
          <div class="pv-toolbar-group">
            <button type="button" class="btn btn-sm" data-pv-copy="${esc(p.id)}" data-pack="${esc(pack.id)}">${ICON.copy}複製拍板指令</button>
            ${isWritable ? `<button type="button" class="btn btn-sm btn-quiet" data-pv-quick-act="${esc(p.id)}" data-pack="${esc(pack.id)}" data-act="reopen">重新打開待選</button>` : ""}
            ${isWritable && pack.status !== "archived" ? `<button type="button" class="btn btn-sm btn-quiet" data-pv-quick-act="${esc(p.id)}" data-pack="${esc(pack.id)}" data-act="archive">歸檔</button>` : ""}
          </div>
        </div>`
      : "";

    const actionOptions = Object.entries(PV_ACTION_LABEL)
      .map(([k, lbl]) => `<option value="${k}" ${draft.action === k ? "selected" : ""}>${esc(lbl)}</option>`)
      .join("");

    return `
      <div class="pv-pack ${isPending ? "is-pending" : ""}" data-pv-pack-root="${esc(pack.id)}">
        <div class="pv-pack-head">
          <div>
            <div class="pv-pack-title-row">
              <h4 class="pv-pack-title">${esc(pack.title)}</h4>
              <span class="pv-pill ${statusCls}">${esc(PV_STATUS_LABEL[pack.status] || pack.status)}</span>
              <span class="pv-pill">${esc(PV_KIND_LABEL[pack.kind] || pack.kind)}</span>
              <span class="pv-pill">${items.length} 項</span>
              ${pickedCount ? `<span class="pv-pill is-decided">已選 ${pickedCount}</span>` : ""}
              ${rejectedCount ? `<span class="pv-pill">已淘汰 ${rejectedCount}</span>` : ""}
            </div>
            ${pack.summary ? `<p class="pv-pack-sub">${esc(pack.summary)} · <code>${esc(pack.rel_dir)}</code></p>` : `<p class="pv-pack-sub"><code>${esc(pack.rel_dir)}</code></p>`}
            ${pack.question ? `<p class="pv-question">${esc(pack.question)}</p>` : ""}
          </div>
          <div class="pv-toolbar-group">
            ${items.length >= 2 ? `<button type="button" class="btn btn-sm" data-pv-open-dlg="${esc(p.id)}" data-pack="${esc(pack.id)}" data-mode="compare">同頁雙欄並排</button>` : ""}
            ${isWritable && items.length >= 1 ? `<button type="button" class="btn btn-sm" data-pv-chrome="${esc(p.id)}" data-pack="${esc(pack.id)}" data-layout="phone_row" data-write-only title="用本機 Chrome 獨立視窗並排開啟（免彈窗攔截）">Chrome 手機列${pickedCount ? ` (${pickedCount})` : ""}</button>` : ""}
            ${isWritable && items.length >= 1 ? `<button type="button" class="btn btn-sm" data-pv-chrome="${esc(p.id)}" data-pack="${esc(pack.id)}" data-layout="side_by_side" data-write-only title="用本機 Chrome 雙欄獨立視窗並排開啟">Chrome 雙欄</button>` : ""}
            ${safePreviewUrl(pack.index_url) ? `<a class="btn btn-sm btn-quiet" href="${esc(safePreviewUrl(pack.index_url))}" target="_blank" rel="noopener noreferrer">原啟動頁 ${ICON.ext}</a>` : ""}
          </div>
        </div>

        <div class="pv-toolbar">
          ${groupBar || `<span class="muted-sm">先點「預覽」或「Chrome 手機列」比對，再勾選候選與留備註拍板</span>`}
          <div class="pv-toolbar-group">
            ${rejectedCount ? `<button type="button" class="btn btn-sm btn-quiet" data-pv-hide-rej="${esc(p.id)}" data-pack="${esc(pack.id)}">${draft.hideRejected ? `顯示已淘汰 (${rejectedCount})` : `隱藏已淘汰 (${rejectedCount})`}</button>` : ""}
          </div>
        </div>

        <div class="pv-grid">${cardsHtml || `<div class="empty-muted">此篩選條件下沒有項目</div>`}</div>

        ${decidedBanner}

        <div class="pv-decision-bar">
          <div class="pv-decision-row">
            <select class="pv-action-select" aria-label="拍板動作" data-pv-action="${esc(p.id)}" data-pack="${esc(pack.id)}">${actionOptions}</select>
            <input type="text" class="pv-note-input" data-pv-note="${esc(p.id)}" data-pack="${esc(pack.id)}" value="${esc(draft.note)}" placeholder="總體拍板／混搭備註（例：主採 OKX 版，卡片間距改採 Neon-3）">
            ${isWritable
              ? `<button type="button" class="btn btn-sm btn-primary" data-pv-submit="${esc(p.id)}" data-pack="${esc(pack.id)}">儲存拍板並複製指令</button>`
              : `<button type="button" class="btn btn-sm btn-primary" data-pv-copy="${esc(p.id)}" data-pack="${esc(pack.id)}">${ICON.copy}複製拍板回覆（唯讀模式）</button>`}
          </div>
        </div>
      </div>`;
  }

  function renderPreviewsSection(p) {
    const packs = p.previews?.packs || [];
    if (!packs.length) return "";
    const pendingPacks = packs.filter((pk) => pk.status === "pending");
    const otherPacks = packs.filter((pk) => pk.status !== "pending");
    const aside = pendingPacks.length
      ? `<span class="sec-aside is-you"><span class="ball ball-blocked_on_me"></span>${pendingPacks.length} 組待你挑選</span>`
      : `<span class="sec-aside">${packs.length} 組紀錄</span>`;
    return `
      <section class="insp-section" id="previews-section">
        <div class="sec-head"><h3 class="sec-title">待挑選樣品與靜態預覽</h3>${aside}</div>
        ${pendingPacks.map((pk) => renderPreviewPackCard(p, pk)).join("")}
        ${otherPacks.length ? `
          <details class="pv-archived-details" data-pv-archived="${esc(p.id)}" ${state.previewArchivedOpen.has(p.id) ? "open" : ""}>
            <summary>${ICON.chev}已拍板／歸檔預覽包（${otherPacks.length} 組）</summary>
            ${otherPacks.map((pk) => renderPreviewPackCard(p, pk)).join("")}
          </details>` : ""}
      </section>`;
  }

  function openPreviewDialog(pid, packId, opts = {}) {
    const found = findPreviewPack(pid, packId);
    if (!found) return;
    const { pack } = found;
    const items = pack.items || [];
    if (!items.length) return;
    const draft = getPreviewDraft(pid, pack);
    const mode = opts.mode === "compare" && items.length >= 2 ? "compare" : "single";
    const vp = opts.viewport || (pack.default_viewport === "phone" ? "phone" : "desktop");
    const activeId = opts.itemId && items.some((x) => x.id === opts.itemId) ? opts.itemId : items[0].id;
    let compareIds = [...draft.picked].filter((id) => items.some((x) => x.id === id)).slice(0, 2);
    if (compareIds.length < 2) {
      for (const it of items) {
        if (!compareIds.includes(it.id)) compareIds.push(it.id);
        if (compareIds.length >= 2) break;
      }
    }
    state.previewDlg = { open: true, pid, packId, mode, viewport: vp, activeId, compareIds };
    renderPreviewDialog();
    const dlg = $("#dlg-preview");
    if (dlg && !dlg.open) dlg.showModal();
  }

  function renderPreviewDialog() {
    const d = state.previewDlg;
    if (!d.open) return;
    const found = findPreviewPack(d.pid, d.packId);
    if (!found) return;
    const { project, pack } = found;
    const items = pack.items || [];
    const draft = getPreviewDraft(d.pid, pack);
    const activeItem = items.find((x) => x.id === d.activeId) || items[0];

    $("#pv-dlg-title").textContent = `${project.name} · ${pack.title}`;
    $("#pv-dlg-sub").textContent = d.mode === "compare" ? "同頁雙欄對比（沙盒隔離）" : `${activeItem?.label || ""}（沙盒隔離）`;
    const extBtn = $("#pv-dlg-ext");
    const extUrl = safePreviewUrl(activeItem?.url);
    if (extBtn) {
      extBtn.href = extUrl || "#";
      extBtn.hidden = !extUrl;
    }

    for (const b of $$("#pv-mode-switch [data-pv-mode]")) {
      const on = b.dataset.pvMode === d.mode;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", String(on));
      if (b.dataset.pvMode === "compare") b.disabled = items.length < 2;
    }
    for (const b of $$("#pv-vp-switch [data-pv-vp]")) {
      const on = b.dataset.pvVp === d.viewport;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", String(on));
    }

    $("#pv-dlg-chips").innerHTML = items.map((it, idx) => {
      const isAct = d.mode === "single" ? it.id === d.activeId : d.compareIds.includes(it.id);
      const cls = [
        "pv-chip",
        isAct ? "is-active" : "",
        draft.picked.has(it.id) ? "is-picked" : "",
        draft.rejected.has(it.id) ? "is-rejected" : "",
      ].filter(Boolean).join(" ");
      return `<button type="button" class="${cls}" data-pv-dlg-chip="${esc(it.id)}">${idx < 9 ? `<span class="num">${idx + 1}</span>` : ""}${esc(it.label)}${it.is_baseline ? " · 基準" : ""}</button>`;
    }).join("");

    const vpCls = d.viewport === "phone" ? "vp-phone" : d.viewport === "mobile" ? "vp-mobile" : "";
    const paneHtml = (item, slotIdx) => {
      const safeU = safePreviewUrl(item?.url);
      const optsHtml = items.map((x) => `<option value="${esc(x.id)}" ${x.id === item?.id ? "selected" : ""}>${esc(x.label)}${x.is_baseline ? "（基準）" : ""}</option>`).join("");
      return `
        <div class="pv-pane ${vpCls}" data-pv-pane-wrap="${slotIdx}" data-item-id="${esc(item?.id || "")}">
          <div class="pv-pane-bar">
            ${d.mode === "compare"
              ? `<select class="pv-pane-select" aria-label="第 ${slotIdx + 1} 欄版本" data-pv-pane-slot="${slotIdx}">${optsHtml}</select>`
              : `<strong data-pv-pane-title="${slotIdx}">${esc(item?.label || "")}</strong>`}
            <div class="pv-toolbar-group">
              <button type="button" class="btn btn-sm ${draft.picked.has(item.id) ? "btn-primary" : ""}" data-pv-dlg-pick="${esc(item.id)}">${draft.picked.has(item.id) ? "★ 已選" : "☆ 候選"}</button>
              <button type="button" class="btn btn-sm btn-quiet" data-pv-dlg-rej="${esc(item.id)}">${draft.rejected.has(item.id) ? "復原" : "淘汰"}</button>
            </div>
          </div>
          <iframe class="pv-frame" title="${esc(item?.label || "樣品預覽")}" sandbox="allow-scripts allow-forms allow-modals" src="${esc(safeU)}"></iframe>
        </div>`;
    };

    const stage = $("#pv-dlg-stage");
    const desiredSlots = d.mode === "compare"
      ? [
          items.find((x) => x.id === d.compareIds[0]) || items[0],
          items.find((x) => x.id === d.compareIds[1]) || items[1] || items[0],
        ]
      : activeItem ? [activeItem] : [];
    const curPanes = $$("[data-pv-pane-wrap]", stage);
    const sameStructure = stage.dataset.pvMode === d.mode && curPanes.length === desiredSlots.length;

    // P2-7 修補：勾選／淘汰／切換寬度或只換單欄時不重建其他 iframe，完整保留捲動位置與互動狀態
    if (sameStructure) {
      desiredSlots.forEach((slotItem, idx) => {
        const wrap = curPanes[idx];
        wrap.classList.toggle("vp-phone", d.viewport === "phone");
        wrap.classList.toggle("vp-mobile", d.viewport === "mobile");
        const pickBtn = wrap.querySelector("[data-pv-dlg-pick]");
        const rejBtn = wrap.querySelector("[data-pv-dlg-rej]");
        if (pickBtn) {
          pickBtn.dataset.pvDlgPick = slotItem.id;
          const isPk = draft.picked.has(slotItem.id);
          pickBtn.classList.toggle("btn-primary", isPk);
          pickBtn.textContent = isPk ? "★ 已選" : "☆ 候選";
        }
        if (rejBtn) {
          rejBtn.dataset.pvDlgRej = slotItem.id;
          rejBtn.textContent = draft.rejected.has(slotItem.id) ? "復原" : "淘汰";
        }
        const sel = wrap.querySelector("[data-pv-pane-slot]");
        if (sel && sel.value !== slotItem.id) sel.value = slotItem.id;
        const ttl = wrap.querySelector("[data-pv-pane-title]");
        if (ttl) ttl.textContent = slotItem.label || "";
        if (wrap.dataset.itemId !== slotItem.id) {
          wrap.dataset.itemId = slotItem.id;
          const fr = wrap.querySelector("iframe.pv-frame");
          const safeU = safePreviewUrl(slotItem.url);
          if (fr) {
            fr.title = slotItem.label || "樣品預覽";
            fr.src = safeU;
          }
        }
      });
    } else {
      stage.dataset.pvMode = d.mode;
      stage.innerHTML = desiredSlots.map((it, idx) => paneHtml(it, idx)).join("");
    }

    const focusItem = d.mode === "compare" ? (desiredSlots[1] || desiredSlots[0]) : activeItem;
    $("#pv-dlg-foot-actions").innerHTML = focusItem
      ? `<button type="button" class="btn btn-sm" data-pv-popup="${esc(safePreviewUrl(focusItem.url))}" data-vp="phone" data-title="${esc(focusItem.id)}">開手機獨立窗</button>
         <button type="button" class="btn btn-sm" data-pv-popup="${esc(safePreviewUrl(focusItem.url))}" data-vp="desktop" data-title="${esc(focusItem.id)}">開桌機獨立窗</button>`
      : "";
  }

  function renderInspector() {
    const ov = state.overview;
    const root = $("#inspector-root");
    if (!ov) return;

    const p = ov.projects.find((x) => x.id === state.selectedId) || filteredProjects()[0];
    state.inspectedId = p?.id || null;
    if (!p) {
      root.innerHTML = `<div class="empty-inline">目前沒有專案，點擊左上角「建立新專案」即可開始</div>`;
      return;
    }
    ensureProbeLayers(p.id);

    const job = ov.reconcile?.jobs?.[p.id];
    const isBusy = job && (job.status === "running" || job.status === "queued");
    const prog = p.now.progress || {};
    const hasSteps = prog.total != null && prog.total > 0;
    const slope = SLOPE_LABEL[prog.slope];
    const triOpen = state.triFormOpen.has(p.id);

    let alertBanner = "";
    const jobThreadUrl = safeUrl(job?.thread_url);
    if (isBusy) {
      alertBanner = `
        <div class="alert-strip is-running">
          <div class="alert-strip-msg"><span class="live-dot"></span><span>${esc(job.message)}</span></div>
          ${jobThreadUrl ? `<a class="btn btn-sm" href="${esc(jobThreadUrl)}" target="_blank" rel="noopener">看過程 ${ICON.ext}</a>` : ""}
        </div>`;
    } else if (job && job.status === "error") {
      alertBanner = `
        <div class="alert-strip">
          <div class="alert-strip-msg">${ICON.alert}<span>${esc(job.message)}</span></div>
          <button type="button" class="btn btn-sm" data-reconcile="${esc(p.id)}">重試對帳</button>
        </div>`;
    } else if (p.stale || p.t3?.overloaded_count > 0) {
      const msgs = [...(p.stale_reasons || [])];
      if (p.t3?.overloaded_count > 0) msgs.push(`${p.t3.overloaded_count} 條對話各累積至少 ${ov.settings.overload_items} 筆紀錄。可在本頁查看結論與下一步`);
      alertBanner = `
        <div class="alert-strip">
          <div class="alert-strip-msg">${ICON.alert}<span>${esc(msgs.join("；"))}</span></div>
        </div>`;
    }

    const meta = [];
    if (p.git?.available) {
      meta.push(`<span class="m-branch">${esc(p.git.branch)}${p.git.last_hash ? ` · ${esc(p.git.last_hash)}` : ""}</span>`);
      if (p.git.dirty_count > 0) meta.push(`<span class="m-warn">未提交 ${p.git.dirty_count} 檔</span>`);
      if (p.git.ahead > 0) meta.push(`<span class="m-warn">未推 ${p.git.ahead} 個 commit</span>`);
    } else if (p.local_available) {
      meta.push("<span>本機資料夾（尚未初始化 Git）</span>");
    } else {
      meta.push("<span>遠端專案，這台沒有目錄</span>");
    }
    if (p.t3?.unsettled_count > 0) meta.push(`<span>${p.t3.unsettled_count} 條對話未結案</span>`);
    meta.push(`<span>${esc(p.last_activity_age)}活躍</span>`);

    const reconcileBtn = (extra = "") => p.local_available
      ? `<button type="button" class="btn btn-sm ${p.stale && !isBusy ? "btn-primary" : ""} ${extra}" data-reconcile="${esc(p.id)}" ${isBusy ? "disabled" : ""}>${ICON.sync}${isBusy ? "更新中" : "更新狀態板"}</button>`
      : "";
    const safePrimaryT3 = safeUrl(p.primary_t3_url);
    const mainUrl = safeUrl(p.mainline?.link);
    const destination = {
      mainline: "繼續專案主線", mainline_now_md: "繼續專案主線", waiting_thread: "回覆待決對話",
      latest_thread: "開啟最近對話", t3_home: "開啟 T3 首頁",
    }[p.primary_t3_reason] || "開啟 T3";
    const mainLink = mainUrl && mainUrl !== safePrimaryT3
      ? `<a class="btn btn-sm" href="${esc(mainUrl)}" target="_blank" rel="noopener">繼續專案主線 ${ICON.ext}</a>` : "";
    const t3Link = safePrimaryT3
      ? `<a class="btn btn-sm" href="${esc(safePrimaryT3)}" target="_blank" rel="noopener">${destination} ${ICON.ext}</a>`
      : "";

    const nxt = p.now.next_action;
    const owner = nxt?.owner === "user"
      ? `<span class="sec-aside is-you"><span class="ball ball-blocked_on_me"></span>輪到你</span>`
      : nxt?.owner === "agent"
        ? `<span class="sec-aside"><span class="ball ball-active"></span>Agent 可以直接做</span>`
        : "";
    const decisions = p.now.decisions || [];
    const decisionsHtml = decisions.length
      ? `<div class="decisions">
          <h4 class="decisions-title">要你拍板（${decisions.length}）</h4>
          <ol class="decision-list">${decisions.map((d) => `<li>${decisionHtml(d)}</li>`).join("")}</ol>
        </div>`
      : "";

    const steps = prog.steps || [];
    const doneSteps = steps.filter((s) => s.done);
    const todoSteps = steps.filter((s) => !s.done);
    const segs = hasSteps
      ? `<div class="seg-meter" aria-hidden="true">${Array.from({ length: prog.total }, (_, i) =>
          `<i class="${i < prog.done ? "is-done" : i === prog.done ? "is-current" : ""}"></i>`).join("")}</div>`
      : "";
    const stepsHtml = steps.length
      ? `${doneSteps.length ? `
          <details class="steps-done">
            <summary>${ICON.chev}已完成 ${doneSteps.length} 步</summary>
            <ol class="step-list">${doneSteps.map((s) => `<li class="is-done clampable"><span class="step-mark">${ICON.stepDone}</span><span>${esc(s.text)}</span></li>`).join("")}</ol>
          </details>` : ""}
        <ol class="step-list">${todoSteps.map((s, i) => `<li class="${i === 0 ? "is-current" : "clampable"}"><span class="step-mark">${i === 0 ? ICON.stepNow : ICON.stepTodo}</span><span>${esc(s.text)}</span></li>`).join("")}</ol>`
      : `<p class="empty-muted">${esc(prog.summary || "尚未拆解步驟，點擊「更新狀態板」自動整理")}</p>`;

    const critiques = p.now.critiques || [];
    const critiquesHtml = critiques.length
      ? `<ul class="critique-list">${critiques.map((c) => {
          const isTri = c.symptom || c.pain || c.criteria;
          const body = isTri
            ? `<div class="tri-stack">
                ${c.symptom ? `<div><b>現況</b>${esc(c.symptom)}</div>` : ""}
                ${c.pain ? `<div><b>不滿</b>${esc(c.pain)}</div>` : ""}
                ${c.criteria ? `<div><b>過關</b>${esc(c.criteria)}</div>` : ""}
              </div>`
            : esc(c.text);
          return `<li class="critique-row ${c.done ? "is-done" : ""}">
            <button type="button" class="check-hit" data-toggle-critique="${esc(p.id)}" data-idx="${c.index}" data-done="${c.done ? "1" : "0"}" aria-label="${c.done ? "重開這一項" : "勾掉這一項"}">
              <span class="check-box">${c.done ? ICON.check : ""}</span>
            </button>
            <div class="critique-text">${body}</div>
          </li>`;
        }).join("")}</ul>`
      : `<p class="empty-muted" style="margin-bottom:12px;">沒有未收斂的不滿意項目</p>`;

    const threads = p.t3?.threads || [];
    const deferredCount = Number(p.t3?.deferred_count || 0);
    const threadsSection = p.t3?.available
      ? `<section class="insp-section">
          <div class="sec-head"><h3 class="sec-title">T3 未結案對話</h3><span class="sec-aside">${p.t3?.unsettled_count || 0} 條${deferredCount ? `（含 ${deferredCount} 條暫緩）` : ""}</span></div>
          ${threads.length ? `<div class="thread-table">${threads.map((t) => {
            const safeTLink = safeUrl(t.link);
            const isManualDef = Boolean(t.manual_deferred);
            const isDef = Boolean(t.deferred || isManualDef || t.snoozed);
            const isRunning = String(t.bucket || "") === "running";
            const defTag = isDef
              ? ` <span class="tag">${isManualDef ? "稍後處理" : "T3 延後中"}</span>`
              : "";
            const deferBtn = (t.thread_id && !isRunning)
              ? `<button type="button" class="btn btn-sm btn-quiet" data-write-only data-defer-thread="${esc(t.thread_id)}" data-defer-next="${isManualDef ? "0" : "1"}" data-defer-project="${esc(p.id)}" data-defer-title="${esc(t.title || "")}">${isManualDef ? "移回" : "暫緩"}</button>`
              : "";
            return `
            <div class="thread-item${isDef ? " is-deferred" : ""}">
              <div class="thread-main">
                <div class="thread-name">${t.is_mainline ? "主線 · " : ""}${esc(t.title)}${defTag}</div>
                <div class="thread-sub">${esc(t.status)} · <span class="${t.overloaded ? "is-over" : ""}">${t.item_count} 項${t.overloaded ? "，紀錄較長" : ""}</span>${t.model ? ` · ${esc(t.model)}` : ""}</div>
              </div>
              <div class="thread-actions">
                ${deferBtn}
                ${safeTLink ? `<a class="btn btn-sm" href="${esc(safeTLink)}" target="_blank" rel="noopener">開啟 ${ICON.ext}</a>` : ""}
              </div>
            </div>`;
          }).join("")}</div>` : `<p class="empty-muted">沒有未結案的對話</p>`}
        </section>`
      : "";

    const okPrefix = state.bootstrap?.ok_prefix || "/ok";
    const verifyPrompt = `${okPrefix} 驗收 請針對專案「${p.name}」（${p.path || p.id}）執行防假完工真機驗收：檢查斷線引用與假綠燈，並實際啟動服務與瀏覽器確認桌機與手機寬度 0 錯誤。`;

    root.innerHTML = `
      <div class="detail-bar">
        <button type="button" class="btn btn-quiet" id="btn-mobile-back">${ICON.back}專案清單</button>
        <div class="detail-bar-actions">${mainLink}${t3Link}${reconcileBtn()}</div>
      </div>

      <header class="insp-header">
        <div class="insp-status">
          <span class="ball ball-${esc(p.lane)}" aria-hidden="true"></span>
          <span>${esc(LANE_NAMES[p.lane] || p.lane)}</span>
          ${slope ? `<span class="sep">·</span><span>${slope}</span>` : ""}
          ${p.remote_only ? `<span class="sep">·</span><span>遠端專案</span>` : ""}
        </div>
        <h2 class="insp-title">${esc(p.name)}</h2>
        <div class="insp-meta">${meta.join("")}</div>
        <div class="insp-actions">
          <span class="desk-only actions-contents">${mainLink}${t3Link}${reconcileBtn()}</span>
          <button type="button" class="btn btn-sm" data-view-now="${esc(p.id)}">${ICON.file}NOW.md 與歷史</button>
          <button type="button" class="btn btn-sm" data-copy-next="${esc(p.id)}">${ICON.copy}複製下一步</button>
          <button type="button" class="btn btn-sm" data-copy-raw="${esc(verifyPrompt)}">${ICON.shield}複製驗收指令</button>
          <button type="button" class="btn btn-sm btn-quiet" data-park="${esc(p.id)}" data-parked="${p.manual_parked ? "1" : "0"}">${p.manual_parked ? `${ICON.play}移回` : `${ICON.pause}停泊`}</button>
        </div>
      </header>

      ${alertBanner}

      <section class="insp-section">
        <div class="sec-head"><h3 class="sec-title">下一步</h3>${owner}</div>
        <p class="next-lead">${nxt ? esc(stripOwnerTag(nxt.text)) : "尚未填寫下一步，點一下「更新狀態板」即可從本機 Git 狀態補上"}</p>
        ${decisionsHtml}
      </section>

      ${renderPreviewsSection(p)}

      <section class="insp-section rt-section" id="rt-section">${runtimeSectionHtml(p)}</section>

      <section class="insp-section two-col">
        <div>
          <div class="sec-head"><h3 class="sec-title">進度</h3>${hasSteps ? `<span class="sec-aside">${prog.done}/${prog.total}</span>` : ""}</div>
          ${segs}
          ${stepsHtml}
        </div>
        <div>
          <div class="sec-head"><h3 class="sec-title">現行結論</h3></div>
          ${p.now.conclusions?.length
            ? `<ul class="plain-list">${p.now.conclusions.slice(0, 3).map((c) => `<li class="clampable"><span>${esc(c)}</span></li>`).join("")}</ul>`
            : `<p class="empty-muted">尚未整理結論</p>`}
          ${p.git?.last_subject ? `<p class="commit-line">最新 commit <code>${esc(p.git.last_hash)}</code> ${esc(p.git.last_subject)}</p>` : ""}
        </div>
      </section>

      ${renderB2ProjectSection(p)}

      <section class="insp-section">
        <div class="sec-head"><h3 class="sec-title">不滿意待改（寫入本機 NOW.md）</h3><span class="sec-aside">${p.open_critiques_count} 項未收斂</span></div>
        ${critiquesHtml}
        <form class="critique-composer" data-add-critique="${esc(p.id)}" data-path="${esc(p.path || "")}" data-write-only>
          ${triOpen ? `
            <div class="tri-inputs">
              <input class="composer-input" name="symptom" placeholder="現況：現在長怎樣">
              <input class="composer-input" name="pain" placeholder="不滿：哪裡不滿意" required>
              <input class="composer-input" name="criteria" placeholder="過關：改成怎樣算過">
            </div>
            <div class="composer-row">
              <button type="submit" class="btn btn-sm">記下</button>
              <button type="button" class="btn btn-sm btn-quiet" data-toggle-tri="${esc(p.id)}">改回一行</button>
            </div>
          ` : `
            <div class="composer-row">
              <input class="composer-input" name="text" placeholder="記一條不滿意待改，Enter 寫入 NOW.md" required>
              <button type="submit" class="btn btn-sm">記下</button>
              <button type="button" class="btn btn-sm btn-quiet" data-toggle-tri="${esc(p.id)}">分三欄</button>
            </div>
          `}
        </form>
      </section>

      ${threadsSection}
    `;
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    const s = ov.summary;
    $("#sync-meta").textContent = `${ov.generated_local} 更新`;
    $("#kpi-total").textContent = s.total;
    $("#kpi-blocked").textContent = s.blocked_on_me;
    $("#kpi-settle").textContent = s.ready_to_settle;
    $("#kpi-active").textContent = s.active;
    $("#kpi-stale").textContent = s.stale;
    syncPolling(ov.reconcile);
    renderList();
    renderInspector();
  }

  // ---------- 分頁 3：工作台（精選開關 ＋ 完整名冊） ----------
  function renderWorkbenchTab() {
    const wb = state.bootstrap?.workbench;
    const budgetBox = $("#workbench-budget-bar");
    const curatedRoot = $("#workbench-curated-root");
    const catalogRoot = $("#workbench-catalog-root");

    if (budgetBox && wb) {
      budgetBox.innerHTML = renderBudgetHtml(wb.budget);
    }

    const isCurated = state.workbenchView === "curated";
    curatedRoot.hidden = !isCurated;
    catalogRoot.hidden = isCurated;

    if (!isCurated) return;
    if (!wb || !wb.items) {
      curatedRoot.innerHTML = `<div class="empty-inline">正在載入精選工作台…</div>`;
      return;
    }

    const byLayer = { L1: [], L2: [], L3: [], L4: [] };
    for (const it of wb.items) {
      (byLayer[it.layer] || byLayer.L3).push(it);
    }

    const sections = Object.entries(LAYER_LABELS).map(([layer, label]) => {
      const items = byLayer[layer] || [];
      if (!items.length) return "";
      const cards = items.map((it) => {
        const works = (it.works_with || []).map((w) => AGENT_DISPLAY[w] || w).join(" · ");
        const cCost = it.context_cost?.["claude-code"] || 0;
        const costTag = cCost > 0 ? `開場 ~${cCost} tok` : "按需載入 0 tok";
        const safeItUrl = safeUrl(it.url);
        const nameEl = safeItUrl
          ? `<a class="tool-name" href="${esc(safeItUrl)}" target="_blank" rel="noopener">${esc(it.name)}${ICON.ext}</a>`
          : `<span class="tool-name">${esc(it.name)}</span>`;
        const installBadge = it.install_badge || (it.install_mode === "manual" ? "記錄偏好（需手動裝）" : "一鍵啟停");
        const manualBlock = it.install_mode === "manual" && it.manual_hint
          ? `<div class="tool-desc" style="margin-top:6px;"><b>安裝方式</b>　<code class="mono">${esc(it.manual_hint)}</code></div>`
          : "";
        return `
          <article class="tool-card ${it.enabled ? "is-enabled" : ""}">
            <div class="tool-head">
              <div>
                ${nameEl}
                <div style="margin-top:4px;display:flex;flex-wrap:wrap;gap:4px;">
                  <span class="tag ${it.enabled ? "tag-accent" : ""}">${esc(it.trust?.label || "實測精選")}</span>
                  <span class="tag tag-outline">${esc(installBadge)}</span>
                  ${it.recommended_reason ? `<span class="tag tag-outline" title="${esc(it.recommended_reason)}">專案推薦</span>` : ""}
                  ${it.needs_key ? `<span class="tag tag-warn">需 ${esc(it.needs_key)}</span>` : ""}
                </div>
              </div>
              <button type="button" role="switch" aria-checked="${it.enabled}" aria-label="啟用或停用 ${esc(it.name)}" class="switch-btn" data-toggle-tool="${esc(it.id)}" data-cur-enabled="${it.enabled ? "1" : "0"}" ${!state.session.writable ? "disabled" : ""}></button>
            </div>
            ${it.summary ? `<p class="tool-desc">${esc(it.summary)}</p>` : ""}
            ${it.trigger_when ? `<p class="tool-desc"><b>使用時機</b>　${esc(it.trigger_when)}</p>` : ""}
            ${manualBlock}
            <div class="tool-tags">
              <span>支援：${esc(works)}</span>
              <span>·</span>
              <span class="num">${esc(costTag)}</span>
              ${it.slot_names?.length ? `<span>· ${esc(it.slot_names[0])}</span>` : ""}
            </div>
          </article>`;
      }).join("");
      return `
        <section class="slot-group">
          <div class="slot-head"><h2 class="slot-name">${esc(label)}</h2><span class="muted-sm">${items.length} 個套件</span></div>
          <div class="tool-grid">${cards}</div>
        </section>`;
    }).filter(Boolean);

    curatedRoot.innerHTML = sections.join("");
  }

  async function toggleWorkbenchTool(toolId, currentlyEnabled, btnEl) {
    const nextTier = currentlyEnabled ? "disabled" : "resident";
    if (btnEl) btnEl.disabled = true;
    try {
      const res = await api("/api/tools/toggle", {
        method: "POST",
        body: JSON.stringify({ tool_id: toolId, tier: nextTier }),
      });
      if (!res.ok) {
        showToast(res.message || (res.warnings || [])[0] || "切換失敗，請檢查環境設定");
      } else {
        if (state.bootstrap && res.workbench) {
          state.bootstrap.workbench = res.workbench;
          state.bootstrap.rev = res.workbench.rev;
        }
        const warnTxt = (res.warnings || [])[0];
        if (warnTxt) {
          showToast(`已更新設定（${warnTxt}）`);
        } else if (res.install_mode === "manual") {
          showToast(currentlyEnabled ? `已停用 ${toolId} 偏好記錄` : `已記錄 ${toolId} 偏好（請依卡片指令手動安裝）`);
        } else {
          showToast(currentlyEnabled ? `已停用 ${toolId}` : `已啟用 ${toolId}`);
        }
      }
      renderWorkbenchTab();
      renderHome();
    } catch (err) {
      showToast(err.message);
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  async function loadTools(refresh = false) {
    $("#tools-grid").innerHTML = `<div class="empty-inline">讀取完整評估名冊中…</div>`;
    try {
      state.tools = await api(`/api/tools${refresh ? "?refresh=1" : ""}`);
      renderToolsCatalog();
    } catch (err) {
      $("#tools-grid").innerHTML = `<div class="empty-inline">讀取失敗：${esc(err.message)}</div>`;
    }
  }

  function profileValue(key, val) {
    const text = PROFILE_TEXT[key]?.[val];
    return text ? `<span title="${esc(val)}">${esc(text)}</span>` : `<span class="mono">${esc(val || "未設定")}</span>`;
  }

  function statusTag(t) {
    const label = STATUS_LABELS[t.status] || t.status;
    if (t.status === "default") return `<span class="tag tag-strong">${label}</span>`;
    if (t.status === "trial") {
      const until = t.trial_until ? ` 到 ${esc(t.trial_until.slice(5))}` : "";
      return `<span class="tag tag-outline">${label}${until}</span>`;
    }
    return `<span class="tag">${esc(label)}</span>`;
  }

  function toolCard(t, slotName) {
    const otherSlots = (t.slot_names || []).filter((n) => n !== slotName);
    const meta = [t.kind, (t.works_with || []).map((w) => AGENT_DISPLAY[w] || w).join("、"), otherSlots.length ? `也用在 ${otherSlots.join("、")}` : ""].filter(Boolean);
    const safeTUrl = safeUrl(t.url);
    const name = safeTUrl
      ? `<a class="tool-name" href="${esc(safeTUrl)}" target="_blank" rel="noopener">${esc(t.name)}${ICON.ext}</a>`
      : `<span class="tool-name">${esc(t.name)}</span>`;
    return `
      <article class="tool-card">
        <div class="tool-head">${name}${statusTag(t)}</div>
        ${t.summary ? `<p class="tool-desc">${esc(t.summary)}</p>` : ""}
        ${t.trigger_when ? `<p class="tool-desc"><b>什麼時候用</b>　${esc(t.trigger_when)}</p>` : ""}
        ${meta.length ? `<div class="tool-tags">${meta.map(esc).join(" · ")}</div>` : ""}
      </article>`;
  }

  function renderToolsCatalog() {
    const data = state.tools;
    if (!data || !data.available) {
      $("#profile-overlay-body").innerHTML = `<div><dt>個人設定</dt><dd>${esc(data?.error || "讀不到名冊")}</dd></div>`;
      $("#tools-grid").innerHTML = "";
      return;
    }
    const pf = data.profile;
    const excludes = (pf.exclude_models || []).length
      ? `<span class="mono">${pf.exclude_models.map(esc).join("、")}</span>`
      : "沒有";
    $("#profile-overlay-body").innerHTML = `
      <div><dt>個人設定</dt><dd>${esc(pf.name)}</dd></div>
      <div><dt>思考程度</dt><dd>${profileValue("thinking_preference", pf.thinking_preference)}</dd></div>
      <div><dt>子任務</dt><dd>${profileValue("visibility", pf.visibility)}</dd></div>
      <div><dt>額度用完時</dt><dd>${profileValue("on_exhausted", pf.on_exhausted)}</dd></div>
      <div><dt>不用的模型</dt><dd>${excludes}</dd></div>
    `;

    const term = state.toolSearch.trim().toLowerCase();
    const groups = new Map();
    const shownIds = new Set();
    for (const t of data.tools || []) {
      const hay = [t.id, t.name, t.summary, t.trigger_when, ...(t.slot_names || [])].join(" ").toLowerCase();
      if (term && !hay.includes(term)) continue;
      const inFilter = state.toolStatuses.has(t.status);
      if (inFilter) shownIds.add(t.id);
      for (const slot of t.slot_names?.length ? t.slot_names : ["未分類槽位"]) {
        if (!groups.has(slot)) groups.set(slot, { shown: [], others: [] });
        groups.get(slot)[inFilter ? "shown" : "others"].push(t);
      }
    }

    $("#tools-count").textContent = `${shownIds.size} / ${data.counts.total} 個`;
    const rank = (t) => STATUS_ORDER.indexOf(t.status);
    const slots = [...groups.entries()]
      .filter(([, g]) => g.shown.length)
      .sort((a, b) => Math.min(...a[1].shown.map(rank)) - Math.min(...b[1].shown.map(rank)) || a[0].localeCompare(b[0], "zh-Hant"));

    if (!slots.length) {
      $("#tools-grid").innerHTML = `<div class="empty-inline">沒有符合條件的工具</div>`;
      return;
    }
    $("#tools-grid").innerHTML = slots.map(([slot, g]) => {
      const others = g.others.sort((a, b) => rank(a) - rank(b));
      const othersText = others.length
        ? `<p class="slot-others">同槽位候選：${others.slice(0, 6).map((t) => `${esc(t.name)}（${STATUS_LABELS[t.status] || esc(t.status)}）`).join("、")}${others.length > 6 ? ` 等 ${others.length} 個` : ""}</p>`
        : "";
      return `
        <section class="slot-group">
          <div class="slot-head"><h2 class="slot-name">${esc(slot)}</h2><span class="muted-sm">${g.shown.length + g.others.length} 個工具</span></div>
          ${othersText}
          <div class="tool-grid">${g.shown.sort((a, b) => rank(a) - rank(b)).map((t) => toolCard(t, slot)).join("")}</div>
        </section>`;
    }).join("");
  }

  // ---------- 分頁 4：Agent 健康檢查 Doctor 與額度 ----------
  async function loadDoctor(showMsg = false) {
    const panel = $("#doctor-panel");
    const btn = $("#btn-run-doctor");
    if (btn) btn.disabled = true;
    panel.innerHTML = `<div class="empty-inline" style="padding:12px;">正在檢查三家 Agent 規則、技能連結、MCP 與護欄健康度…</div>`;
    try {
      try {
        state.doctor = await api("/api/doctor");
      } catch {
        panel.textContent = "暫時未取得結果，正在重新檢查…";
        await new Promise((resolve) => setTimeout(resolve, 1000));
        state.doctor = await api("/api/doctor");
      }
      renderDoctor();
      if (showMsg) showToast("已完成健康檢查");
    } catch (err) {
      panel.innerHTML = `<div class="empty-inline">這次未取得檢查結果。請按「執行健康檢查」重試。<details><summary>查看錯誤原因</summary>${esc(err.message)}</details></div>`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function fixDoctor() {
    const hasDrifts = (state.bootstrap?.drifts || []).length > 0;
    if (hasDrifts) {
      if (!window.confirm("目前有偵測到外部手改的規則區塊。按「確定」將修復遺失的技能連結、外掛與 MCP，並自動保護保留你的手改區塊不被覆寫。要繼續嗎？")) {
        return;
      }
    }
    const btn = $("#btn-fix-doctor");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "修復同步中…";
    }
    try {
      const res = await api("/api/doctor/fix", { method: "POST", body: JSON.stringify({ force_overwrite: false }) });
      state.doctor = res.doctor;
      renderDoctor();
      await loadBootstrap(true);
      showToast(res.ok ? "已完成同步修復（手改區塊已保護保留）" : "已執行同步，請查看剩餘提醒項目");
    } catch (err) {
      showToast(err.message);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "一鍵修復同步";
      }
    }
  }

  function renderDoctor() {
    const panel = $("#doctor-panel");
    const doc = state.doctor;
    if (!doc) return;
    const c = doc.counts || { ok: 0, warn: 0, fail: 0, unknown: 0 };
    const problems = (doc.rows || []).filter((r) => r.status !== "ok");
    const markSym = { ok: "✓", warn: "！", fail: "✗", unknown: "？" };

    const problemRows = problems.map((r) => `
      <div class="doc-row">
        <span class="doc-mark st-${esc(r.status)}">${markSym[r.status] || "？"}</span>
        <span class="doc-area">${esc(r.agent ? `${r.area} · ${r.agent}` : r.area)}</span>
        <span class="doc-detail"><b>${esc(r.item)}</b>${r.detail ? ` — ${esc(r.detail)}` : ""}</span>
      </div>`).join("");

    const okRows = (doc.rows || []).filter((r) => r.status === "ok").map((r) => `
      <div class="doc-row">
        <span class="doc-mark st-ok">✓</span>
        <span class="doc-area">${esc(r.agent ? `${r.area} · ${r.agent}` : r.area)}</span>
        <span class="doc-detail">${esc(r.item)}${r.detail ? `（${esc(r.detail)}）` : ""}</span>
      </div>`).join("");

    panel.innerHTML = `
      <div class="panel-head" style="margin-bottom:8px;">
        <div>
          <h2>健康檢查結果（Doctor）</h2>
          <p>通過 ${c.ok} 項 · 提醒 ${c.warn} 項 · 失敗 ${c.fail} 項${c.unknown ? ` · 未知 ${c.unknown} 項` : ""}</p>
        </div>
        <span class="tag ${c.fail > 0 ? "tag-danger" : c.warn > 0 ? "tag-warn" : "tag-accent"}">
          ${c.fail > 0 ? "有項目需修復" : c.warn > 0 ? "運作中（含提醒）" : "全部健康"}
        </span>
      </div>
      ${problems.length ? `<div class="doc-list">${problemRows}</div>` : ""}
      <details class="steps-done" style="margin-top:10px;margin-bottom:0;">
        <summary>${ICON.chev}檢視全部 ${c.ok} 項通過明細</summary>
        <div class="doc-list">${okRows}</div>
      </details>
    `;
  }

  async function loadAccounts(refresh = false) {
    const btn = $("#btn-refresh-agy");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "讀取中…";
    }
    try {
      state.accounts = await api(`/api/accounts${refresh ? "?refresh=1" : ""}`);
      renderAccounts();
      if (refresh) showToast("已重新讀取帳號額度");
    } catch (err) {
      $("#accounts-root").innerHTML = `<div class="empty-inline">讀取失敗：${esc(err.message)}</div>`;
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "重新讀取額度";
      }
    }
  }

  const pad2 = (n) => String(n).padStart(2, "0");
  function fmtWhen(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const now = new Date();
    const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const diff = Math.round((day(d) - day(now)) / 86400000);
    const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    if (diff === 0) return `今天 ${hm}`;
    if (diff === 1) return `明天 ${hm}`;
    return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hm}`;
  }
  function fmtAge(hours) {
    if (hours == null) return "";
    if (hours < 1) return "剛更新";
    if (hours < 48) return `${Math.round(hours)} 小時前更新`;
    return `${Math.round(hours / 24)} 天前更新`;
  }

  function meter(label, rem, resetIso, passed) {
    if (passed) {
      return `<div class="meter is-reset"><div class="meter-label">${label}</div><div class="meter-val">已回滿</div><div class="meter-bar"><i style="width:100%"></i></div><div class="meter-sub">重置時間已過</div></div>`;
    }
    if (rem == null) {
      return `<div class="meter is-unknown"><div class="meter-label">${label}</div><div class="meter-val">未知</div><div class="meter-bar"><i style="width:0"></i></div><div class="meter-sub">&nbsp;</div></div>`;
    }
    const val = Math.max(0, Math.min(100, Math.round(Number(rem))));
    const cls = val <= 0 ? "is-empty" : val <= 20 ? "is-low" : "";
    const when = fmtWhen(resetIso);
    return `<div class="meter ${cls}"><div class="meter-label">${label}</div><div class="meter-val">${val}%</div><div class="meter-bar"><i style="width:${val}%"></i></div><div class="meter-sub">${when ? `${when} 回滿` : "&nbsp;"}</div></div>`;
  }

  const passedAt = (iso) => {
    const d = iso ? new Date(iso) : null;
    return Boolean(d && !Number.isNaN(d.getTime()) && d.getTime() <= Date.now());
  };

  function openDeskCatConnect(instance, viewQuota = false) {
    const dialog = $("#deskcat-connect-dialog");
    const frame = $("#deskcat-connect-frame");
    const port = Number(state.accounts?.deskcat_web_port);
    if (!state.session.writable || !/^[a-zA-Z0-9_-]{1,120}$/.test(instance) ||
        !Number.isInteger(port) || port < 1024 || port > 65535) return;
    const url = new URL("http://127.0.0.1:" + port + "/panel.html");
    url.searchParams.set("connect-agy", "ag:" + instance);
    url.searchParams.set("embed-agy", "1");
    if (viewQuota) url.searchParams.set("view-agy", "1");
    frame.src = url.href;
    dialog.showModal();
  }

  function renderAccounts() {
    const data = state.accounts;
    if (!data) return;

    const codexRows = (data.codex || []).map((x) => {
      const tags = [
        x.cli_installed ? "CLI 已安裝" : "未偵測到 codex CLI",
        x.logged_in ? "已登入" : "尚未登入",
        x.rules_connected ? "規則已接上" : "規則未接上",
      ];
      return `
        <div class="acct-row">
          <div>
            <div class="acct-name"><span>${esc(x.label)}</span>${x.hooks_trusted ? `<span class="tag tag-accent">Hooks 已信任</span>` : `<span class="tag tag-warn">待執行 /hooks 信任</span>`}</div>
            <div class="acct-sub">${tags.map(esc).join(" · ")}</div>
          </div>
          <div class="acct-sub" style="font-size:13px;color:var(--text-2);">${esc(x.quota_note)}</div>
        </div>`;
    }).join("");

    if (!data.available) {
      $("#accounts-alerts").innerHTML = renderB2AccountsNotice();
      $("#accounts-root").innerHTML = `
        <section class="acct-group">
          <div class="acct-group-head"><h2>Codex</h2><span class="muted-sm">${(data.codex || []).length} 個設定目錄</span></div>
          <div class="acct-table">${codexRows || `<div class="empty-inline">這台尚未安裝 Codex</div>`}</div>
        </section>
        <div class="empty-inline">${esc(data.error || "這台目前使用單一帳號（尚未設定多帳號輪替紀錄）")}</div>`;
      return;
    }

    const alerts = data.alerts || [];
    $("#accounts-alerts").innerHTML = renderB2AccountsNotice() + alerts.map((a) => `
      <div class="alert-strip" style="margin:0 0 16px;"><div class="alert-strip-msg">${ICON.alert}<span>${esc(typeof a === "string" ? a : (a.message || a.text || JSON.stringify(a)))}</span></div></div>`).join("");

    const sel = data.claude_selection || {};
    const chosen = sel.chosen || "";
    const chosenRow = (data.claude || []).find((c) => c.instance === chosen);
    const reco = chosenRow
      ? `<div class="acct-reco">
          <div>
            <p class="acct-reco-title">下一個工作包建議使用 Claude · ${esc(chosenRow.account || chosenRow.instance)}</p>
            ${sel.reason ? `<p class="acct-reco-why">${esc(String(sel.reason).replace(/^策略\s*[\w-]+：/, ""))}</p>` : ""}
          </div>
        </div>`
      : "";

    const srcName = { statusline: "Claude Code 狀態列", t3_cache: "T3", manual: "手動登記" };
    const claudeRows = (data.claude || []).map((c) => {
      const sub = [c.source ? `來自 ${esc(srcName[c.source] || c.source)}` : "尚無用量快照", fmtAge(c.age_hours)].filter(Boolean);
      if (c.status === "stale") sub.push(`<span class="is-warn">資料較舊</span>`);
      return `
        <div class="acct-row">
          <div>
            <div class="acct-name"><span>${esc(c.account || c.instance)}</span>${c.instance === chosen ? `<span class="tag tag-accent">建議</span>` : ""}</div>
            <div class="acct-sub" title="${esc(c.instance)}">${sub.join(" · ")}</div>
          </div>
          <div class="meters" style="--cols:2">
            ${meter("5 小時", c.five_hour_remaining_pct, c.five_hour_resets_at, passedAt(c.five_hour_resets_at))}
            ${meter("本週", c.weekly_remaining_pct, c.weekly_resets_at, passedAt(c.weekly_resets_at))}
          </div>
        </div>`;
    }).join("");

    const mayConnect = state.session.writable && ["127.0.0.1", "localhost"].includes(location.hostname) && data.deskcat_web_port;
    const agyRows = (data.antigravity || []).map((a) => {
      const b = a.buckets || {};
      const g = b.gemini || {};
      const t = b["3p"] || {};
      const tWeekly = t.weekly_remaining_pct != null || t.weekly_reset_passed;
      const sub = [a.auto ? "自動派工" : "手動"];
      if (a.quota_source) sub.push(`來自 ${a.quota_source === "deskcat" ? "DeskCat 共用快照" : a.quota_source === "t3_cache" ? "T3" : "agy CLI"}`);
      if (a.quota_age_hours != null) sub.push(a.quota_stale || a.quota_age_hours > 2 ? `<span class="is-warn">${fmtAge(a.quota_age_hours)}</span>` : fmtAge(a.quota_age_hours));
      if (a.blocked) sub.push(`<span class="is-alert">${esc(a.blocked_reason)}</span>`);
      else if (!a.quota_source && a.quota_error) sub.push(`<span class="is-warn">${esc(a.quota_error)}</span>`);
      return `
        <div class="acct-row ${a.blocked ? "is-blocked" : ""}">
          <div>
            <div class="acct-name"><span>${esc(a.account || a.instance)}</span>
              ${a.agy_connected ? `<span class="tag tag-accent">已連結</span>` : ""}
              ${mayConnect ? `<button class="btn btn-sm" type="button" data-agy-connect="${esc(a.instance)}" data-agy-action="${a.agy_connected ? "view" : "connect"}">${a.agy_connected ? "查看官方額度" : "連結 Google"}</button>` : ""}
            </div>
            <div class="acct-sub" title="${esc(a.instance)}">${sub.join(" · ")}</div>
          </div>
          <div class="meters" style="--cols:3">
            ${meter("Gemini 5h", g.five_hour_remaining_pct, g.five_hour_resets_at, a.quota_source !== "deskcat" && g.five_hour_reset_passed)}
            ${meter("Gemini 週", g.weekly_remaining_pct, g.weekly_resets_at, a.quota_source !== "deskcat" && g.weekly_reset_passed)}
            ${tWeekly
              ? meter("Claude/GPT 週", t.weekly_remaining_pct, t.weekly_resets_at, a.quota_source !== "deskcat" && t.weekly_reset_passed)
              : meter("Claude/GPT 5h", t.five_hour_remaining_pct, t.five_hour_resets_at, a.quota_source !== "deskcat" && t.five_hour_reset_passed)}
          </div>
        </div>`;
    }).join("");

    $("#accounts-root").innerHTML = `
      ${reco}
      <section class="acct-group">
        <div class="acct-group-head"><h2>Codex</h2><span class="muted-sm">${(data.codex || []).length} 個設定目錄</span></div>
        <div class="acct-table">${codexRows || `<div class="empty-inline">這台尚未安裝 Codex</div>`}</div>
      </section>
      <section class="acct-group">
        <div class="acct-group-head"><h2>Claude Code</h2><span class="muted-sm">${(data.claude || []).length} 個帳號</span></div>
        <div class="acct-table">${claudeRows || `<div class="empty-inline">這台尚未設定 Claude 帳號</div>`}</div>
      </section>
      <section class="acct-group">
        <div class="acct-group-head"><h2>Antigravity</h2><span class="muted-sm">${(data.antigravity || []).length} 個帳號</span></div>
        <div class="acct-table">${agyRows || `<div class="empty-inline">這台尚未設定 Antigravity 帳號</div>`}</div>
      </section>
    `;
  }

  // ---------- 分頁 5：設定頁 ----------
  function renderSettingsPage() {
    const root = $("#settings-page-root");
    const boot = state.bootstrap;
    const ovSet = state.overview?.settings || {};
    if (!boot) return;

    const prev = boot.previous_answers || {};
    const curPains = new Set(prev.pains || ["anti-fake-done", "no-verification"]);
    const habitsHtml = (boot.habits_catalog || []).map((h) => `
      <label class="habit-item ${curPains.has(h.id) ? "is-checked" : ""}">
        <input type="checkbox" name="pain" value="${esc(h.id)}" ${curPains.has(h.id) ? "checked" : ""}>
        <span>${esc(h.label)}</span>
      </label>`).join("");

    const trip = boot.tripwire || { recent_30d: 0, total: 0, recent_events: [] };
    const eventsHtml = (trip.recent_events || []).length
      ? `<div class="doc-list" style="margin-top:12px;">${trip.recent_events.map((ev) => `
          <div class="doc-row">
            <span class="doc-mark st-warn">攔</span>
            <span class="doc-area mono">${esc(ev.hook)}:${esc(ev.rule)}</span>
            <span class="doc-detail">${esc(ev.agent || "agent")} · ${esc(ev.ts)}</span>
          </div>`).join("")}</div>`
      : `<p class="empty-muted" style="margin-top:8px;">近期尚無攔截事件紀錄。</p>`;

    root.innerHTML = `
      <div class="page-head">
        <div>
          <h1>偏好設定與護欄控制</h1>
          <p class="page-sub">單一事實來源：~/.omnikit/kit.yaml（rev ${boot.rev}）</p>
        </div>
        <button type="button" class="btn btn-sm" id="btn-page-theme">切換深淺色</button>
      </div>

      <form id="form-guard-and-panel" class="panel-card">
        <div class="panel-head">
          <div>
            <h2>防假完工護欄（Anti-Fake-Done Gate）</h2>
            <p>當 AI 偷加 .skip 跳過失敗測試、或改完程式畫面卻沒附上真實執行／瀏覽器驗證就宣稱完成時，自動攔截打回重做</p>
          </div>
          <span class="tag tag-accent">近 30 天攔截 ${trip.recent_30d} 次（累計 ${trip.total} 次）</span>
        </div>
        <div class="field-row">
          <div class="field">
            <label for="set-done-check">完工檢查攔截強度</label>
            <select id="set-done-check" class="select-field">
              <option value="block" ${boot.done_check === "block" ? "selected" : ""}>強制攔截（推薦：抓到假綠燈或無實測證據立即擋回）</option>
              <option value="log" ${boot.done_check === "log" ? "selected" : ""}>僅記錄到日誌，不阻擋回覆</option>
              <option value="off" ${boot.done_check === "off" ? "selected" : ""}>暫時關閉</option>
            </select>
          </div>
          <div class="field">
            <label for="set-t3-url">T3 Code 遠端網址（選填，Tailscale 手機跳轉用）</label>
            <input id="set-t3-url" type="url" value="${esc(ovSet.t3_base_url || "")}" placeholder="https://pc.example.ts.net:2388">
          </div>
        </div>
        <div class="field-row">
          <div class="field">
            <label for="set-parked-days">專案幾天沒動自動歸入停泊</label>
            <input id="set-parked-days" type="number" min="1" max="60" value="${ovSet.parked_days ?? 3}">
          </div>
          <div class="field">
            <label for="set-overload">單條對話累積幾筆時提示紀錄較長</label>
            <input id="set-overload" type="number" min="100" max="10000" step="100" value="${ovSet.overload_items ?? 1000}">
          </div>
        </div>
        <label class="check-row">
          <input id="set-auto-commit" type="checkbox" ${ovSet.auto_commit_status !== false ? "checked" : ""}>
          <span>修改 NOW.md 時自動寫入本機 Git 版本歷史（可隨時還原舊版）</span>
        </label>
        <label class="check-row">
          <input id="set-auto-push" type="checkbox" ${ovSet.auto_push_status ? "checked" : ""}>
          <span>若 ~/.omnikit/status 有綁定遠端私人儲存庫，儲存後順便推送</span>
        </label>
        ${eventsHtml}
        <div class="modal-foot" data-write-only>
          <button type="submit" class="btn btn-primary">儲存護欄與面板設定</button>
        </div>
      </form>

      <form id="form-profile-habits" class="panel-card">
        <div class="panel-head">
          <div>
            <h2>個人 AI 溝通與工程習慣（Profile：${esc(boot.active_profile)}）</h2>
            <p>${boot.is_handwritten_profile
              ? `目前使用手寫規則檔「${esc(boot.active_profile)}」；勾選並儲存時會自動另存為下方新設定檔並切換，原手寫 AGENTS.md 完整保留不被覆蓋。`
              : "可依需求自由複選，儲存後立即同步到這台所有已安裝的 Agent"}</p>
          </div>
        </div>
        <div class="habit-grid">${habitsHtml}</div>
        <div id="set-habit-hint" class="muted-sm" style="margin-top:8px;${curPains.size > 5 ? "" : "display:none;"}">${esc(formatHabitHint(curPains.size))}</div>
        <div class="inline-options">
          <label class="opt-group">
            <span>回覆語言與詳略</span>
            <select id="set-lang-verb" class="select-field">
              <option value="zh-TW:concise" ${(prev.language || "zh-TW") === "zh-TW" && (prev.verbosity || "concise") === "concise" ? "selected" : ""}>繁體中文 · 精簡扼要</option>
              <option value="zh-TW:detailed" ${(prev.language || "zh-TW") === "zh-TW" && prev.verbosity === "detailed" ? "selected" : ""}>繁體中文 · 完整說明</option>
              <option value="en:concise" ${prev.language === "en" && (prev.verbosity || "concise") === "concise" ? "selected" : ""}>English · Concise</option>
              <option value="en:detailed" ${prev.language === "en" && prev.verbosity === "detailed" ? "selected" : ""}>English · Detailed</option>
            </select>
          </label>
          <label class="opt-group">
            <span>Agent 自動執行程度</span>
            <select id="set-autonomy" class="select-field">
              <option value="balanced" ${(prev.autonomy || "balanced") === "balanced" ? "selected" : ""}>專案內直接改，安裝先問</option>
              <option value="hands-off" ${prev.autonomy === "hands-off" ? "selected" : ""}>大多放手自動做</option>
              <option value="cautious" ${prev.autonomy === "cautious" ? "selected" : ""}>每步先列計畫等我同意</option>
            </select>
          </label>
          ${boot.is_handwritten_profile ? `
            <label class="opt-group">
              <span>另存新設定檔代號（小寫英數）</span>
              <input id="set-new-prof-name" type="text" class="composer-input" value="${esc(`${boot.active_profile}-panel`)}" required style="min-height:38px;">
            </label>
          ` : ""}
        </div>
        <div class="modal-foot" data-write-only>
          <button type="submit" class="btn btn-primary">${boot.is_handwritten_profile ? "另存新設定檔並同步習慣規則" : "儲存並同步習慣規則"}</button>
        </div>
      </form>

      <div class="panel-card" data-write-only>
        <div class="panel-head">
          <div>
            <h2>背景服務與按需啟動控制</h2>
            <p>預設採「需要時啟動、用完即關」零常駐負擔；若你想用手機透過 Tailscale 隨時查看進度，可開啟登入自動啟動</p>
          </div>
        </div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;">
          <label style="display:flex;align-items:center;gap:12px;cursor:pointer;">
            <button type="button" role="switch" aria-checked="${Boolean(boot.autostart_enabled)}" class="switch-btn" id="btn-toggle-autostart"></button>
            <span>Windows 登入時自動在背景啟動控制面板（無黑窗）</span>
          </label>
          <button type="button" class="btn btn-sm btn-danger" id="btn-stop-server">停止本機面板伺服器</button>
        </div>
      </div>

      <details class="panel-card" id="adv-map-details">
        <summary style="cursor:pointer;font-weight:600;display:flex;align-items:center;justify-content:space-between;">
          <span>進階檢視：OmniKit 系統架構地圖（map.html）</span>
          <a class="btn btn-sm" href="/map.html" target="_blank" rel="noopener">新分頁開啟 ${ICON.ext}</a>
        </summary>
        <div class="map-frame-wrap">
          <iframe id="map-iframe" title="OmniKit 架構地圖" loading="lazy"></iframe>
        </div>
      </details>
    `;

    const det = $("#adv-map-details");
    if (det) {
      det.addEventListener("toggle", () => {
        if (det.open && !state.mapLoaded) {
          $("#map-iframe").src = "/map.html";
          state.mapLoaded = true;
        }
      });
    }
  }

  // ---------- NOW.md 檢視與歷史還原 ----------
  async function openNowDialog(pid) {
    try {
      const [nowRes, histRes] = await Promise.all([
        api(`/api/projects/${encodeURIComponent(pid)}/now`),
        api(`/api/projects/${encodeURIComponent(pid)}/history`),
      ]);
      $("#dlg-now-title").textContent = `${pid} · NOW.md`;
      $("#dlg-now-path").textContent = nowRes.path || "尚未建立";
      $("#dlg-now-body").textContent = nowRes.exists ? nowRes.content : "尚未建立 NOW.md，點一下「更新狀態板」即可自動產生";

      const entries = histRes.entries || [];
      const histBox = $("#dlg-now-history");
      if (!entries.length) {
        histBox.innerHTML = `<span class="muted-sm">尚無歷史版本紀錄</span>`;
      } else {
        histBox.innerHTML = `
          <div style="font-size:13px;font-weight:600;">本機版本歷史（${entries.length} 筆）</div>
          <div class="history-list">
            ${entries.map((e) => `
              <div class="history-row">
                <span><code>${esc(e.rev)}</code> · ${esc(e.summary)} <span class="muted-sm">(${esc(fmtWhen(e.at))})</span></span>
                ${state.session.writable ? `<button type="button" class="btn btn-sm" data-restore-pid="${esc(pid)}" data-restore-rev="${esc(e.rev)}">還原此版</button>` : ""}
              </div>`).join("")}
          </div>`;
      }
      $("#dlg-now").showModal();
    } catch (err) {
      showToast(err.message);
    }
  }

  // ---------- 運行態三軸（活著嗎｜版本對嗎｜資料新嗎） ----------
  // 三件事分開看、不混成一顆燈：行程活著不等於有產出（空心綠 vs 實心綠），有產出也不等於跑的是最新的碼（漂移）。
  const RT_POLL_MS = 30000;
  const RT_FROZEN_MS = 5 * 60 * 1000;
  const RT_AXES = [["alive", "活著嗎"], ["sync", "版本對嗎"], ["fresh", "資料新嗎"]];
  const PROBE_KINDS = [
    ["tcp", "連接埠有沒有在聽"],
    ["http", "健康檢查網址"],
    ["process", "行程在不在"],
    ["artifact", "產出檔有沒有更新"],
    ["sqlite", "SQLite 資料有沒有進來"],
    ["heartbeat", "心跳檔"],
    ["win_task", "Windows 工作排程"],
  ];

  // 用伺服器的時間當基準：手機經 Tailscale 看的時候，手機時鐘不準也不會誤判快照過期
  function rtNowMs() {
    const c = state.rtClock;
    return c ? c.serverMs + (Date.now() - c.localMs) : Date.now();
  }

  function rtAgo(iso) {
    const t = Date.parse(iso || "");
    if (!Number.isFinite(t)) return "";
    const sec = Math.max(0, Math.round((rtNowMs() - t) / 1000));
    if (sec < 60) return "不到 1 分鐘前";
    if (sec < 3600) return `${Math.floor(sec / 60)} 分鐘前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小時前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }

  function rtLocal(iso, withDate = true) {
    const d = new Date(iso || "");
    if (Number.isNaN(d.getTime())) return "";
    const p2 = (n) => String(n).padStart(2, "0");
    const hm = `${p2(d.getHours())}:${p2(d.getMinutes())}`;
    return withDate ? `${p2(d.getMonth() + 1)}/${p2(d.getDate())} ${hm}:${p2(d.getSeconds())}` : hm;
  }

  const RT_ISO_RE = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})/g;

  // 引擎給的說明裡夾著 UTC 的 ISO 時間戳：換成這台裝置的當地時間再顯示
  function rtHuman(text) {
    return String(text ?? "").replace(RT_ISO_RE, (m) => rtLocal(m) || m);
  }

  function rtFactValue(val) {
    const s = String(val ?? "");
    const whole = s.match(RT_ISO_RE);
    if (whole && whole[0] === s && Number.isFinite(Date.parse(s))) return `${rtLocal(s)}（${rtAgo(s)}）`;
    return rtHuman(s);
  }

  function rtProject(pid) {
    const projects = state.runtime?.projects || {};
    const key = Object.keys(projects).find((k) => k.toLowerCase() === String(pid).toLowerCase());
    if (key) return projects[key];
    return state.runtime ? null : state.overview?.projects?.find((p) => p.id === pid)?.runtime || null;
  }

  function rtAxisView(axis, a) {
    const s = a?.state || "NO_DATA";
    if (axis === "alive") {
      if (s === "UP") {
        return a.proof_level === "output_verified"
          ? { dot: "rt-solid", text: "在跑，已證實有產出" }
          : { dot: "rt-hollow", text: "在跑，只證實活著" };
      }
      if (s === "DEGRADED") return { dot: "rt-amber", text: "部分異常" };
      if (s === "DOWN") return { dot: "rt-red", text: "沒在跑" };
      if (s === "PAUSED") return { dot: "rt-gray", text: "暫停中" };
      return { dot: "rt-gray", text: "沒有存活證據" };
    }
    if (axis === "sync") {
      if (s === "SYNCED") return { dot: "rt-solid", text: "跟最新的碼一致" };
      if (s === "DRIFT") return { dot: "rt-amber", text: "版本漂移，要重啟或重建" };
      if (s === "DIRTY") return { dot: "rt-gray", text: "有未提交的改動" };
      if (s === "NO_DATA") return { dot: "rt-gray", text: "無法比對" };
      return { dot: "rt-gray", text: "不適用" };
    }
    if (s === "FRESH") return { dot: "rt-solid", text: "資料是新的" };
    if (s === "STALE") return { dot: "rt-red", text: "資料沒更新" };
    if (s === "DOWN") return { dot: "rt-red", text: "讀不到產出" };
    if (s === "PAUSED") return { dot: "rt-gray", text: "暫停中" };
    return { dot: "rt-gray", text: "沒有產出證據" };
  }

  // 出事的是哪一軸：存活優先，其次資料，最後版本
  function rtBadAxis(svc) {
    if (!svc) return "alive";
    if (["DOWN", "DEGRADED"].includes(svc.alive?.state)) return "alive";
    if (["DOWN", "STALE"].includes(svc.fresh?.state)) return "fresh";
    return "sync";
  }

  // 例外列的說明用白話寫，後面接引擎給的事實；STALE、DRIFT 這類代號留在點開後的詳情裡
  function rtAlertText(a) {
    const svc = (rtProject(a.project_id)?.services || []).find((s) => s.id === a.service_id);
    if (!svc) return a.text || "";
    const parts = [];
    if (["DOWN", "DEGRADED"].includes(svc.alive?.state)) parts.push("alive");
    if (["DOWN", "STALE"].includes(svc.fresh?.state)) parts.push("fresh");
    if (svc.sync?.state === "DRIFT") parts.push("sync");
    if (!parts.length) return a.text || "";
    const lead = parts.map((axis) => rtAxisView(axis, svc[axis]).text).join("、");
    const why = rtHuman(svc[parts[0]]?.reason || "");
    return why ? `${lead}：${why}` : lead;
  }

  // 首屏頂部：全部正常只有一行；有異常才展開例外列（平常安靜，出事才說話）
  function runtimeStripHtml() {
    const rt = state.runtime;
    if (!rt) return "";
    // 摘要的數字一律轉成數值再放進 HTML（不直接信任 JSON 的型別）
    const raw = rt.summary || {};
    const s = { oldest_evidence_at: raw.oldest_evidence_at };
    for (const k of ["services", "ok", "warn", "bad", "idle", "output_verified", "liveness_only"]) s[k] = Math.max(0, Math.trunc(Number(raw[k]) || 0));
    const expired = document.body.classList.contains("is-stale");
    const expiredTag = expired ? `<span class="tag tag-danger">可能已過期</span>` : "";
    if (!s.services) {
      return `<div class="rt-strip"><div class="rt-strip-line"><i class="rt-dot rt-gray" aria-hidden="true"></i>
        <span class="rt-muted">還沒有納管任何服務。到「專案」詳情加一個探針，就能看到它活著嗎、版本對嗎、資料新嗎</span></div></div>`;
    }
    const notes = [];
    if (s.oldest_evidence_at) notes.push(`最舊證據 ${rtAgo(s.oldest_evidence_at)}`);
    if (s.liveness_only) notes.push(`${s.liveness_only} 個只證實活著`);
    if (s.idle) notes.push(`${s.idle} 個暫停或無資料`);
    if (rt.wake_grace_active) notes.push(`剛從休眠醒來，緩衝 ${Math.max(0, Math.round(Number(rt.wake_grace_remaining_s) || 0))} 秒`);
    const troubled = (s.bad || 0) + (s.warn || 0);
    if (!troubled) {
      const dot = !s.ok ? "rt-gray" : s.output_verified ? "rt-solid" : "rt-hollow";
      const lead = s.ok ? `${s.ok} 個服務正常` : "沒有異常";
      return `<div class="rt-strip is-quiet"><div class="rt-strip-line"><i class="rt-dot ${dot}" aria-hidden="true"></i>
        <span><b>${lead}</b>${notes.length ? `，${esc(notes.join(" · "))}` : ""}</span>${expiredTag}</div></div>`;
    }
    const lead = [s.bad ? `${s.bad} 個服務異常` : "", s.warn ? `${s.warn} 個要留意` : ""].filter(Boolean).join("、");
    const alerts = rt.alerts || [];
    const rows = alerts.slice(0, 6).map((a) => `
      <button type="button" class="rt-alert-row" data-rt-goto="${esc(a.project_id)}" data-rt-svc="${esc(a.service_id)}">
        <i class="rt-dot ${a.level === "bad" ? "rt-red" : "rt-amber"}" aria-hidden="true"></i>
        <span class="rt-alert-name">${esc(a.project_name)} › ${esc(a.service_name)}</span>
        ${a.acknowledged ? `<span class="tag">已確認</span>` : ""}
        <span class="rt-alert-text">${esc(rtAlertText(a))}</span>
        ${ICON.chev}
      </button>`).join("");
    return `<div class="rt-strip">
      <div class="rt-strip-line"><i class="rt-dot ${s.bad ? "rt-red" : "rt-amber"}" aria-hidden="true"></i>
        <span><b>${lead}</b>，${s.ok} 個正常${notes.length ? ` · ${esc(notes.join(" · "))}` : ""}</span>${expiredTag}</div>
      ${rows}
      ${alerts.length > 6 ? `<div class="rt-strip-more">還有 ${alerts.length - 6} 個，到「專案」看全部</div>` : ""}
    </div>`;
  }

  function rtDetailHtml(svc, axis) {
    const a = svc[axis] || {};
    const code = axis === "alive" && a.proof_level ? `${a.state} · ${a.proof_level}` : a.state;
    const facts = (a.facts || []).map((f) => `<dt>${esc(f.label)}</dt><dd>${esc(rtFactValue(f.value))}</dd>`).join("");
    const probeRows = (svc.probes || []).map((pr) => `
      <li>
        <span class="rt-probe-label">${esc(pr.label)}</span>
        <span class="rt-probe-sum">${esc(rtHuman(pr.summary))}</span>
        <span class="rt-probe-meta">${esc(rtLocal(pr.checked_at))}（${esc(rtAgo(pr.checked_at))}）· 耗時 ${Number(pr.duration_ms) || 0} ms</span>
      </li>`).join("");
    return `<div class="rt-detail">
      <p class="rt-reason"><code>${esc(code)}</code>${esc(rtHuman(a.reason || ""))}</p>
      ${facts ? `<dl class="rt-facts">${facts}</dl>` : ""}
      ${(a.sources || []).length ? `<p class="rt-src">證據來源：${esc(a.sources.join("、"))}</p>` : ""}
      <div class="rt-sub">這個服務的探針（證據時間與耗時）</div>
      <ul class="rt-probes">${probeRows}</ul>
      ${svc.fingerprint ? `<p class="rt-src">異常指紋 <code>${esc(svc.fingerprint)}</code></p>` : ""}
    </div>`;
  }

  function probeFieldsHtml(kind, d) {
    const field = (name, label, attrs, hint = "") => `
      <div class="field">
        <label for="rt-f-${name}">${label}</label>
        <input id="rt-f-${name}" name="${name}" value="${esc(d[name] || "")}" ${attrs} autocomplete="off">
        ${hint ? `<span class="field-hint">${hint}</span>` : ""}
      </div>`;
    if (kind === "tcp") return field("port", "連接埠", `type="number" inputmode="numeric" min="1" max="65535" placeholder="例如 8000" required`, "只看這台電腦（127.0.0.1）有沒有行程在聽這個埠");
    if (kind === "http") {
      return field("url", "網址", `type="url" placeholder="http://127.0.0.1:8000/health" required`, "只能填本機網址（127.0.0.1 或 localhost）")
        + field("version_path", "版本欄位（選填）", `type="text" placeholder="例如 commit 或 build.sha"`, "回應 JSON 裡放 commit SHA 的欄位，用來比對跑的是不是最新的碼");
    }
    if (kind === "process") return field("match", "命令列裡的特徵字串", `type="text" placeholder="例如 bot.py" minlength="3" maxlength="200" required`, "只比對有沒有這段字，命令列本身不會顯示或儲存");
    if (kind === "artifact") {
      return field("glob", "檔案路徑（可用 * 萬用字元）", `type="text" placeholder="例如 out/*.csv" required`, "相對路徑從專案目錄算起")
        + field("max_age_min", "多久內要更新（分鐘，選填）", `type="number" inputmode="numeric" min="1" placeholder="例如 1440"`);
    }
    if (kind === "sqlite") {
      return field("sqlite_path", "資料庫檔路徑", `type="text" placeholder="例如 data/app.db" required`, "一律唯讀開啟，不會寫入資料庫")
        + `<div class="field-row">${field("table", "資料表", `type="text" placeholder="例如 ticks_1m" pattern="[A-Za-z_][A-Za-z0-9_]*" required`)}${field("ts_col", "時間欄", `type="text" placeholder="例如 ts" pattern="[A-Za-z_][A-Za-z0-9_]*" required`)}</div>`
        + field("max_age_days", "幾天內要有新資料（選填）", `type="number" inputmode="decimal" min="0" step="any" placeholder="例如 3"`);
    }
    if (kind === "heartbeat") {
      return field("path", "心跳檔路徑", `type="text" placeholder="例如 state/heartbeat.json" required`, "符合 OmniKit 心跳規格的 JSON 檔")
        + field("period_s", "你期望多久更新一次（秒，選填）", `type="number" inputmode="numeric" min="1" placeholder="例如 300"`, "填了就照你的期望判定，不管檔案自己說多久");
    }
    return field("task", "工作排程的名稱", `type="text" placeholder="例如 \\MyTasks\\Daily Report" required`, "排程說成功不等於有產出，建議再加一個產出檔探針");
  }

  function probeFormHtml(p, serviceNames) {
    const d = state.probeDraft[p.id] || (state.probeDraft[p.id] = { kind: "tcp" });
    const kind = d.kind || "tcp";
    return `
      <form class="rt-form" data-rt-probe-form="${esc(p.id)}" data-write-only>
        <div class="field-row">
          <div class="field">
            <label for="rt-f-service">服務名稱</label>
            <input id="rt-f-service" name="service" value="${esc(d.service || "")}" type="text" list="rt-service-names" placeholder="例如 報價 API" maxlength="60" required autocomplete="off">
            <datalist id="rt-service-names">${serviceNames.map((n) => `<option value="${esc(n)}"></option>`).join("")}</datalist>
            <span class="field-hint">填既有的服務名稱，就是替它多加一種證據</span>
          </div>
          <div class="field">
            <label for="rt-f-kind">要看什麼</label>
            <select id="rt-f-kind" name="kind">${PROBE_KINDS.map(([k, label]) => `<option value="${k}" ${k === kind ? "selected" : ""}>${label}</option>`).join("")}</select>
          </div>
        </div>
        <div id="rt-kind-fields">${probeFieldsHtml(kind, d)}</div>
        <p class="field-hint">存在這台電腦的個人設定，不會改動專案裡的任何檔案；每分鐘自動巡一次。</p>
        <div class="composer-row">
          <button type="submit" class="btn btn-sm btn-primary">加入探針</button>
          <button type="button" class="btn btn-sm btn-quiet" data-rt-form-toggle>取消</button>
        </div>
      </form>`;
  }

  function runtimeSectionHtml(p) {
    const proj = rtProject(p.id);
    const services = proj?.services || [];
    const checked = state.runtime?.generated_at;
    const layers = state.probeLayers[p.id];
    const formOpen = state.probeFormOpen.has(p.id);
    const liveIds = new Set(services.map((s) => s.id.toLowerCase()));
    const known = new Map();
    for (const s of [...(layers?.project_services || []), ...(layers?.personal_services || [])]) {
      known.set(s.id.toLowerCase(), { id: s.id, name: s.name || known.get(s.id.toLowerCase())?.name || s.id });
    }
    const disabled = [...known.values()].filter((s) => !liveIds.has(s.id.toLowerCase()));

    const cards = services.map((svc) => {
      const open = state.rtOpen && state.rtOpen.pid === p.id && state.rtOpen.sid === svc.id ? state.rtOpen.axis : null;
      const axes = RT_AXES.map(([axis, q]) => {
        const v = rtAxisView(axis, svc[axis]);
        return `<button type="button" class="rt-axis" data-rt-axis="${axis}" data-rt-svc="${esc(svc.id)}" aria-expanded="${open === axis}">
          <span class="rt-axis-q">${q}</span>
          <span class="rt-axis-v"><i class="rt-dot ${v.dot}" aria-hidden="true"></i><span>${v.text}</span></span>
        </button>`;
      }).join("");
      return `<div class="rt-svc" data-level="${esc(svc.level)}" data-svc="${esc(svc.id)}">
        <div class="rt-svc-head">
          <span class="rt-svc-name">${esc(svc.name)}</span>
          ${svc.source && svc.source !== "personal" ? `<span class="tag">專案共用設定</span>` : ""}
          ${svc.acknowledged ? `<span class="tag">已確認</span>` : ""}
          ${svc.active === false ? `<span class="tag">非運作時段</span>` : ""}
          <button type="button" class="btn btn-sm btn-quiet rt-svc-off" data-rt-enable="${esc(svc.id)}" data-enabled="0" data-name="${esc(svc.name)}" data-write-only>停用巡檢</button>
        </div>
        <div class="rt-axes">${axes}</div>
        ${open ? rtDetailHtml(svc, open) : ""}
      </div>`;
    }).join("");

    const errors = (proj?.config_errors || []).map((e) => `<li>${esc(rtHuman(e))}</li>`).join("");
    const disabledHtml = disabled.length
      ? `<div class="rt-disabled">${disabled.map((s) => `
          <div class="rt-disabled-row"><span>已停用：${esc(s.name)}</span>
            <button type="button" class="btn btn-sm btn-quiet" data-rt-enable="${esc(s.id)}" data-enabled="1" data-name="${esc(s.name)}" data-write-only>重新啟用</button>
          </div>`).join("")}</div>`
      : "";
    const empty = services.length
      ? ""
      : `<p class="empty-muted">這個專案還沒有納管任何服務。加一個探針（連接埠、健康檢查網址、產出檔、心跳檔…），面板每分鐘幫你看它活著嗎、版本對嗎、資料新嗎。${p.local_available ? "" : "這台沒有專案目錄，路徑類的探針要填絕對路徑。"}</p>`;
    const names = [...new Set([...services.map((s) => s.name), ...disabled.map((s) => s.name)])];

    return `
      <div class="sec-head rt-head">
        <h3 class="sec-title">運行態（活著嗎｜版本對嗎｜資料新嗎）</h3>
        <span class="sec-aside">
          ${checked && services.length ? `<span>${esc(rtAgo(checked))}檢查</span>` : ""}
          ${services.length ? `<button type="button" class="btn btn-sm btn-quiet" data-rt-refresh data-write-only>立即重掃</button>` : ""}
        </span>
      </div>
      ${empty}
      ${cards}
      ${errors ? `<ul class="rt-errors">${errors}</ul>` : ""}
      ${disabledHtml}
      ${formOpen
        ? probeFormHtml(p, names)
        : `<div class="rt-add" data-write-only><button type="button" class="btn btn-sm" data-rt-form-toggle>加探針</button></div>`}
    `;
  }

  function rtTyping() {
    const el = document.activeElement;
    return Boolean(el && ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) && el.closest("#inspector-root"));
  }

  function inspectedProject() {
    return state.overview?.projects?.find((x) => x.id === state.inspectedId) || null;
  }

  function renderRuntimeSection(force = false) {
    const sec = $("#rt-section");
    const p = inspectedProject();
    if (!sec || !p) return;
    if (!force && rtTyping()) {
      state.rtDeferred = true;   // 正在打字：先不重畫，免得把輸入中的內容洗掉
      return;
    }
    state.rtDeferred = false;
    const html = runtimeSectionHtml(p);
    if (sec._rtHtml === html) return;   // 內容沒變就不重畫，鍵盤焦點與展開狀態才不會被洗掉
    sec._rtHtml = html;
    sec.innerHTML = html;
  }

  function renderRuntimeViews() {
    const strip = $("#runtime-strip");
    if (strip) {
      const html = runtimeStripHtml();
      if (strip._rtHtml !== html) {
        strip._rtHtml = html;
        strip.innerHTML = html;
      }
    }
    renderRuntimeSection();
  }

  // 防陳舊綠燈：連續 2 輪拉不到，或快照的 generated_at 超過 5 分鐘沒動，頂部亮紅色橫幅，燈號全部降成半透明
  function updateStaleBanner() {
    const el = $("#stale-banner");
    if (!el) return;
    const rt = state.runtime;
    const made = Date.parse(rt?.generated_at || "");
    const frozenMs = Number.isFinite(made) ? rtNowMs() - made : 0;
    let msg = "";
    if (state.rtFails >= 2) {
      msg = `連續 ${state.rtFails} 次連不上面板${rt ? `，畫面上的燈號停在 ${rtLocal(rt.generated_at, false)}` : ""}，不代表現況`;
    } else if (frozenMs > RT_FROZEN_MS) {
      msg = `快照停在 ${rtLocal(rt.generated_at, false)}（${rtAgo(rt.generated_at)}），背景巡檢可能卡住了；畫面上的燈號不代表現況`;
    }
    const stale = Boolean(msg);
    el.hidden = !stale;
    $("#stale-banner-detail").textContent = msg;
    if (document.body.classList.contains("is-stale") !== stale) {
      document.body.classList.toggle("is-stale", stale);
      renderRuntimeViews();
    }
  }

  function rtSignature(rt) {
    const out = [];
    for (const [pid, proj] of Object.entries(rt?.projects || {})) {
      for (const s of proj.services || []) out.push(`${pid}|${s.id}|${s.level}|${s.acknowledged ? 1 : 0}`);
    }
    return out.sort().join(";");
  }

  function rtAccept(data) {
    state.runtime = data;
    const serverMs = Date.parse(data.server_time || "");
    state.rtClock = { serverMs: Number.isFinite(serverMs) ? serverMs : Date.now(), localMs: Date.now() };
  }

  async function pollRuntime(initial = false) {
    if (state.rtPolling) return;
    state.rtPolling = true;
    let ok = true;
    try {
      rtAccept(await api("/api/runtime", { cache: "no-store" }));
      const sig = rtSignature(state.runtime);
      if (initial || state.rtSig === null) {
        state.rtSig = sig;
      } else if (sig !== state.rtSig && !rtTyping()) {
        // 有服務的狀態變了：連專案的球權分流一起重讀（這一輪拉總覽失敗也算一次失聯）
        ok = await loadOverview(false, true);
        if (ok) state.rtSig = sig;
      }
    } catch {
      ok = false;
    } finally {
      state.rtPolling = false;
    }
    state.rtFails = ok ? 0 : state.rtFails + 1;
    renderRuntimeViews();
    updateStaleBanner();
  }

  function startRuntimePolling() {
    if (state.rtTimer) return;
    pollRuntime(true);
    state.rtTimer = setInterval(() => pollRuntime(false), RT_POLL_MS);
    setInterval(updateStaleBanner, 15000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") pollRuntime(false);
    });
  }

  async function ensureProbeLayers(pid, force = false) {
    if (!force && (state.probeLayers[pid] || state.probeLayersLoading.has(pid))) return;
    state.probeLayersLoading.add(pid);
    try {
      state.probeLayers[pid] = await api(`/api/projects/${encodeURIComponent(pid)}/probes`);
      if (state.inspectedId === pid) renderRuntimeSection();
    } catch {
      // 讀不到設定層只影響「已停用」清單，不擋三軸顯示
    } finally {
      state.probeLayersLoading.delete(pid);
    }
  }

  async function probeWrite(pid, payload, okMsg) {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/probes`, { method: "POST", body: JSON.stringify(payload) });
    if (res.layers) state.probeLayers[pid] = res.layers;
    try {
      rtAccept(await api("/api/runtime"));
      state.rtSig = rtSignature(state.runtime);
    } catch {
      // 下一輪巡檢會補上
    }
    showToast(okMsg);
    await loadOverview(false, true);
    renderRuntimeViews();
    updateStaleBanner();
    return res;
  }

  function buildProbePayload(pid, fd) {
    const txt = (k) => String(fd.get(k) || "").trim();
    const num = (k) => (txt(k) === "" ? undefined : Number(txt(k)));
    const kind = txt("kind");
    let probe;
    if (kind === "tcp") probe = { type: "tcp", port: num("port") };
    else if (kind === "http") {
      probe = { type: "http", url: txt("url") };
      if (txt("version_path")) probe.version_json_path = txt("version_path");
    } else if (kind === "process") probe = { type: "process", match: txt("match") };
    else if (kind === "artifact") {
      probe = { type: "artifact", glob: txt("glob") };
      if (num("max_age_min") !== undefined) probe.max_age_s = num("max_age_min") * 60;
    } else if (kind === "sqlite") {
      probe = { type: "artifact", sqlite_path: txt("sqlite_path"), table: txt("table"), ts_col: txt("ts_col") };
      if (num("max_age_days") !== undefined) probe.max_age_days = num("max_age_days");
    } else if (kind === "heartbeat") {
      probe = { type: "heartbeat", path: txt("path") };
      if (num("period_s") !== undefined) probe.override_period_s = num("period_s");
    } else probe = { type: "win_task", name: txt("task") };

    const name = txt("service");
    const layers = state.probeLayers[pid];
    const candidates = [...(rtProject(pid)?.services || []), ...(layers?.project_services || []), ...(layers?.personal_services || [])];
    const hit = candidates.find((s) => String(s.name || "").toLowerCase() === name.toLowerCase() || String(s.id).toLowerCase() === name.toLowerCase());
    return { op: "add_probe", service: hit ? { id: hit.id } : { name }, probe };
  }

  function bindRuntimeEvents() {
    $("#home-root").addEventListener("click", (e) => {
      const row = e.target.closest("[data-rt-goto]");
      if (!row) return;
      const pid = row.dataset.rtGoto;
      const svc = (rtProject(pid)?.services || []).find((s) => s.id === row.dataset.rtSvc);
      const axis = rtBadAxis(svc);
      state.selectedId = pid;
      state.rtOpen = { pid, sid: row.dataset.rtSvc, axis };
      switchTab("cockpit");
      setMobileDetail(true);
      renderList();
      renderInspector();
      $("#rt-section")?.scrollIntoView({ block: "start" });
    });

    const insp = $("#inspector-root");
    insp.addEventListener("click", async (e) => {
      const pid = state.inspectedId;
      if (!pid) return;
      const axisBtn = e.target.closest("[data-rt-axis]");
      if (axisBtn) {
        const next = { pid, sid: axisBtn.dataset.rtSvc, axis: axisBtn.dataset.rtAxis };
        const cur = state.rtOpen;
        state.rtOpen = cur && cur.pid === next.pid && cur.sid === next.sid && cur.axis === next.axis ? null : next;
        renderRuntimeSection(true);
        return;
      }
      if (e.target.closest("[data-rt-form-toggle]")) {
        if (state.probeFormOpen.has(pid)) state.probeFormOpen.delete(pid);
        else state.probeFormOpen.add(pid);
        renderRuntimeSection(true);
        if (state.probeFormOpen.has(pid)) $("#rt-f-service")?.focus();
        return;
      }
      const refreshBtn = e.target.closest("[data-rt-refresh]");
      if (refreshBtn) {
        refreshBtn.disabled = true;
        try {
          rtAccept(await api("/api/runtime/refresh", { method: "POST", body: "{}" }));
          state.rtFails = 0;
          state.rtSig = rtSignature(state.runtime);
          await loadOverview(false, true);
          showToast(`已重新檢查 ${state.runtime.summary?.services ?? 0} 個服務`);
        } catch (err) {
          showToast(err.message);
        }
        renderRuntimeViews();
        updateStaleBanner();
        return;
      }
      const enBtn = e.target.closest("[data-rt-enable]");
      if (enBtn) {
        const enabled = enBtn.dataset.enabled === "1";
        enBtn.disabled = true;
        try {
          await probeWrite(pid, { op: "set_enabled", service_id: enBtn.dataset.rtEnable, enabled },
            enabled ? `已重新啟用「${enBtn.dataset.name}」的巡檢` : `已停用「${enBtn.dataset.name}」的巡檢，可在下方重新啟用`);
        } catch (err) {
          showToast(err.message);
          enBtn.disabled = false;
        }
      }
    });

    insp.addEventListener("input", (e) => {
      const form = e.target.closest("[data-rt-probe-form]");
      if (!form || !e.target.name) return;
      const draft = state.probeDraft[form.dataset.rtProbeForm] || (state.probeDraft[form.dataset.rtProbeForm] = { kind: "tcp" });
      draft[e.target.name] = e.target.value;
      if (e.target.name === "kind") {
        const box = $("#rt-kind-fields", form);
        if (box) box.innerHTML = probeFieldsHtml(draft.kind, draft);
      }
    });

    insp.addEventListener("submit", async (e) => {
      const form = e.target.closest("[data-rt-probe-form]");
      if (!form) return;
      e.preventDefault();
      const pid = form.dataset.rtProbeForm;
      const btn = $('button[type="submit"]', form);
      btn.disabled = true;
      try {
        const payload = buildProbePayload(pid, new FormData(form));
        const label = String(new FormData(form).get("service") || "").trim();
        state.probeDraft[pid] = { kind: payload.probe.type === "artifact" && payload.probe.sqlite_path ? "sqlite" : payload.probe.type };
        state.probeFormOpen.delete(pid);
        try {
          await probeWrite(pid, payload, `已替「${label}」加上探針，馬上檢查了一次`);
        } catch (err) {
          state.probeFormOpen.add(pid);
          state.probeDraft[pid] = Object.fromEntries(new FormData(form).entries());
          throw err;
        }
        renderRuntimeSection(true);
      } catch (err) {
        showToast(err.message);
        btn.disabled = false;
      }
    });

    insp.addEventListener("focusout", () => {
      if (!state.rtDeferred) return;
      setTimeout(() => {
        if (state.rtDeferred && !rtTyping()) renderRuntimeSection();
      }, 0);
    });
  }

  // ---------- 事件綁定 ----------
  function bindEvents() {
    for (const btn of $$("[data-tab]")) btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    $("#btn-theme").addEventListener("click", toggleTheme);
    $("#btn-sync").addEventListener("click", () => {
      loadOverview(true);
      loadBootstrap(true);
    });
    $("#btn-reconcile-all").addEventListener("click", triggerReconcileAll);
    $("#btn-refresh-tools").addEventListener("click", () => {
      loadBootstrap(true);
      if (state.workbenchView === "catalog") loadTools(true);
    });
    $("#btn-run-doctor").addEventListener("click", () => loadDoctor(true));
    $("#btn-fix-doctor").addEventListener("click", fixDoctor);
    $("#btn-refresh-agy").addEventListener("click", () => loadAccounts(true));
    $("#accounts-alerts").addEventListener("click", (e) => {
      if (e.target.closest("[data-b2-refresh]")) void refreshSnapshot();
    });
    $("#accounts-root").addEventListener("click", (event) => {
      const button = event.target.closest("[data-agy-connect]");
      if (button) openDeskCatConnect(button.dataset.agyConnect, button.dataset.agyAction === "view");
    });
    const connectDialog = $("#deskcat-connect-dialog");
    const connectFrame = $("#deskcat-connect-frame");
    $("#deskcat-connect-close").addEventListener("click", () => connectDialog.close());
    connectDialog.addEventListener("close", () => { connectFrame.removeAttribute("src"); });
    window.addEventListener("message", (event) => {
      if (!connectDialog.open || event.source !== connectFrame.contentWindow ||
          !connectFrame.getAttribute("src") || event.origin !== new URL(connectFrame.src).origin) return;
      if (event.data?.type === "deskcat-agy-ready") connectFrame.contentWindow.postMessage({ type: "deskcat-agy-start" }, event.origin);
      if (event.data?.type === "deskcat-agy-close") connectDialog.close();
      if (event.data?.type === "deskcat-agy-connected") void loadAccounts(true);
    });


    // 匯出／匯入設定包
    $("#btn-export-bundle").addEventListener("click", async () => {
      try {
        const bundle = await api("/api/kit/bundle");
        await copyText(JSON.stringify(bundle, null, 2), "工作台設定包 JSON");
      } catch (err) {
        showToast(err.message);
      }
    });
    $("#btn-import-bundle").addEventListener("click", () => {
      $("#form-bundle").reset();
      $("#dlg-bundle").showModal();
    });
    $("#form-bundle").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const parsed = JSON.parse($("#inp-bundle-json").value.trim());
        await api("/api/kit/import", { method: "POST", body: JSON.stringify({ bundle: parsed }) });
        $("#dlg-bundle").close();
        showToast("已套用工作台設定包");
        await loadBootstrap(true);
      } catch (err) {
        showToast(`匯入失敗：${err.message}`);
      }
    });

    // 工作台雙視圖切換與即時開關
    $("#tools-view-switch").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-wview]");
      if (!btn) return;
      state.workbenchView = btn.dataset.wview;
      for (const b of $$("#tools-view-switch [data-wview]")) {
        const on = b === btn;
        b.classList.toggle("is-active", on);
        b.setAttribute("aria-pressed", String(on));
      }
      renderWorkbenchTab();
      if (state.workbenchView === "catalog" && !state.tools) loadTools(false);
    });

    $("#workbench-curated-root").addEventListener("click", (e) => {
      const sw = e.target.closest("[data-toggle-tool]");
      if (!sw) return;
      toggleWorkbenchTool(sw.dataset.toggleTool, sw.dataset.curEnabled === "1", sw);
    });

    // 漂移橫幅動作
    $("#drift-banner").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-drift-id]");
      if (!btn) return;
      btn.disabled = true;
      try {
        await api("/api/kit/drift", {
          method: "POST",
          body: JSON.stringify({ id: btn.dataset.driftId, action: btn.dataset.driftAct }),
        });
        showToast("已處理外部設定變更");
        await loadBootstrap(true);
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    async function handleThreadDeferClick(btn) {
      const tid = btn.dataset.deferThread;
      if (!tid) return;
      const nextDeferred = btn.dataset.deferNext === "1";
      btn.disabled = true;
      try {
        await api("/api/threads/defer", {
          method: "POST",
          body: JSON.stringify({
            thread_id: tid,
            deferred: nextDeferred,
            project_id: btn.dataset.deferProject || "",
            title: btn.dataset.deferTitle || "",
          }),
        });
        if (nextDeferred) state.deferredDeckOpen = true;
        showToast(nextDeferred ? "已移至「稍後處理」，隨時可點開啟叫出" : "已移回對話清單");
        await loadOverview(false, true);
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    }

    // 首頁互動（精靈與總覽）
    $("#home-root").addEventListener("toggle", (e) => {
      if (e.target && e.target.id === "cmd-deferred-box") {
        state.deferredDeckOpen = Boolean(e.target.open);
      }
    }, true);
    $("#home-root").addEventListener("click", async (e) => {
      const deferBtn = e.target.closest("[data-defer-thread]");
      if (deferBtn) {
        await handleThreadDeferClick(deferBtn);
        return;
      }
      if (e.target.closest("[data-b2-refresh]")) {
        void refreshSnapshot();
        return;
      }
      const inboxFilt = e.target.closest("[data-b2-inbox-filter]");
      if (inboxFilt) {
        state.b2InboxFilter = inboxFilt.dataset.b2InboxFilter || "all";
        state.b2InboxExpanded = false;
        renderHome();
        return;
      }
      if (e.target.closest("[data-b2-inbox-toggle]")) {
        state.b2InboxExpanded = !state.b2InboxExpanded;
        renderHome();
        return;
      }
      if (e.target.closest("[data-b2-acct-toggle]")) {
        state.b2AccountsExpanded = !state.b2AccountsExpanded;
        renderHome();
        return;
      }
      const gotoProj = e.target.closest("[data-goto-project]");
      if (gotoProj) {
        state.selectedId = gotoProj.dataset.gotoProject;
        switchTab("cockpit");
        renderList();
        renderInspector();
        if (window.innerWidth < 920) setMobileDetail(true);
        return;
      }
      const gotoBtn = e.target.closest("[data-goto-tab]");
      if (gotoBtn) {
        switchTab(gotoBtn.dataset.gotoTab);
        return;
      }
      const copyRaw = e.target.closest("[data-copy-raw]");
      if (copyRaw) {
        copyText(copyRaw.dataset.copyRaw, "指令");
        return;
      }
      if (e.target.closest("#btn-reopen-wizard")) {
        state.forceSetupWizard = true;
        initSetupDraft(state.bootstrap);
        renderHome();
        return;
      }
      if (e.target.closest("#btn-cancel-wizard")) {
        state.forceSetupWizard = false;
        renderHome();
        return;
      }
      if (e.target.closest("#btn-home-new-proj") || e.target.closest("#btn-card-starter")) {
        openStarterModal();
        return;
      }

      const impBtn = e.target.closest("[data-import-one]");
      if (impBtn) {
        impBtn.disabled = true;
        try {
          await api("/api/projects/import", {
            method: "POST",
            body: JSON.stringify({ projects: [{ name: impBtn.dataset.importName, path: impBtn.dataset.importOne }] }),
          });
          showToast(`已匯入專案 ${impBtn.dataset.importName}`);
          await Promise.all([loadBootstrap(true), loadOverview(false, true)]);
        } catch (err) {
          showToast(err.message);
        } finally {
          impBtn.disabled = false;
        }
        return;
      }

      const presetBtn = e.target.closest("[data-pick-preset]");
      if (presetBtn && state.setupDraft) {
        const pid = presetBtn.dataset.pickPreset;
        const pObj = (state.bootstrap?.workbench?.presets || []).find((x) => x.id === pid);
        if (pObj) {
          state.setupDraft.preset = pid;
          state.setupDraft.domains = new Set(pObj.domains || ["software-dev"]);
          state.setupDraft.tools = filterCompatibleTools(pObj.tools || [], state.bootstrap);
          renderHome();
        }
        return;
      }

      const wizTool = e.target.closest("[data-wizard-tool]");
      if (wizTool && state.setupDraft) {
        const tid = wizTool.dataset.wizardTool;
        if (state.setupDraft.tools.has(tid)) state.setupDraft.tools.delete(tid);
        else state.setupDraft.tools.add(tid);
        renderHome();
        return;
      }

      const applyWiz = e.target.closest("#btn-apply-wizard");
      if (applyWiz && state.setupDraft) {
        applyWiz.disabled = true;
        applyWiz.textContent = "正在套用工作台與規則…";
        try {
          const d = state.setupDraft;
          const lv = ($("#wiz-lang-verb")?.value || "zh-TW:concise").split(":");
          const autonomy = $("#wiz-autonomy")?.value || "balanced";
          const wizDoneCheck = $("#wiz-done-check")?.value || d.doneCheck || "log";
          const profName = ($("#wiz-prof-name")?.value || d.profileName || "personal").trim().toLowerCase();

          const ansPayload = {
            name: profName,
            language: lv[0],
            verbosity: lv[1],
            autonomy,
            domains: [...d.domains],
            pains: [...d.pains],
            evaluate_tools: Boolean(d.evaluateTools),
          };
          if (d.background) ansPayload.background = d.background;
          if (d.projects) ansPayload.projects = d.projects;

          const res = await api("/api/kit/apply", {
            method: "POST",
            body: JSON.stringify({
              expected_rev: state.bootstrap?.rev,
              preset: [d.preset],
              done_check: wizDoneCheck,
              tools: [...d.tools],
              answers: ansPayload,
            }),
          });
          if (res.rev && state.bootstrap) state.bootstrap.rev = res.rev;

          const candChecks = $$("[data-wizard-cand]:checked", $("#home-root"));
          if (candChecks.length) {
            const toImp = candChecks.map((c) => ({ path: c.dataset.wizardCand, name: c.dataset.candName }));
            await api("/api/projects/import", { method: "POST", body: JSON.stringify({ projects: toImp }) });
          }

          state.forceSetupWizard = false;
          state.bootstrap = res.bootstrap || (await api("/api/bootstrap?refresh=1"));
          await loadOverview(false, true);
          renderHome();
          showToast("已成功套用精選工作台與個人設定！");
        } catch (err) {
          showToast(err.message);
          applyWiz.disabled = false;
          applyWiz.textContent = "一鍵套用工作台與個人設定";
        }
      }
    });

    $("#home-root").addEventListener("change", (e) => {
      if (!state.setupDraft) return;
      const hab = e.target.closest("[data-wizard-habit]");
      if (hab) {
        if (hab.checked) state.setupDraft.pains.add(hab.dataset.wizardHabit);
        else state.setupDraft.pains.delete(hab.dataset.wizardHabit);
        hab.closest(".habit-item")?.classList.toggle("is-checked", hab.checked);
        const hintEl = $("#wiz-habit-hint");
        if (hintEl) {
          const msg = formatHabitHint(state.setupDraft.pains.size);
          hintEl.textContent = msg;
          hintEl.style.display = msg ? "" : "none";
        }
        return;
      }
      const cand = e.target.closest("[data-wizard-cand]");
      if (cand) {
        if (cand.checked) state.setupDraft.importCandidates.add(cand.dataset.wizardCand);
        else state.setupDraft.importCandidates.delete(cand.dataset.wizardCand);
      }
      if (e.target.id === "wiz-lang-verb") {
        const [l, v] = e.target.value.split(":");
        state.setupDraft.language = l;
        state.setupDraft.verbosity = v;
      }
      if (e.target.id === "wiz-autonomy") state.setupDraft.autonomy = e.target.value;
      if (e.target.id === "wiz-done-check") state.setupDraft.doneCheck = e.target.value;
      if (e.target.id === "wiz-prof-name") state.setupDraft.profileName = e.target.value;
    });

    // 設定頁互動
    $("#settings-page-root").addEventListener("change", (e) => {
      if (e.target.matches('input[name="pain"]')) {
        e.target.closest(".habit-item")?.classList.toggle("is-checked", e.target.checked);
        const hintEl = $("#set-habit-hint");
        if (hintEl) {
          const msg = formatHabitHint($$('#form-profile-habits input[name="pain"]:checked').length);
          hintEl.textContent = msg;
          hintEl.style.display = msg ? "" : "none";
        }
      }
    });

    $("#settings-page-root").addEventListener("click", async (e) => {
      if (e.target.closest("#btn-page-theme")) {
        toggleTheme();
        return;
      }
      const autoSw = e.target.closest("#btn-toggle-autostart");
      if (autoSw) {
        const cur = autoSw.getAttribute("aria-checked") === "true";
        autoSw.disabled = true;
        try {
          await api("/api/autostart", { method: "POST", body: JSON.stringify({ enabled: !cur }) });
          await loadBootstrap(true);
          showToast(!cur ? "已開啟登入背景自動啟動" : "已關閉登入自動啟動");
        } catch (err) {
          showToast(err.message);
        } finally {
          autoSw.disabled = false;
        }
        return;
      }
      const stopBtn = e.target.closest("#btn-stop-server");
      if (stopBtn) {
        if (!window.confirm("確定要停止本機控制面板伺服器嗎？（隨時可執行 uv run scripts/cockpit.py open 或 /ok 面板 重新啟動）")) return;
        try {
          await api("/api/server/stop", { method: "POST", body: JSON.stringify({}) });
          showToast("本機面板伺服器已停止，可關閉此分頁");
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    $("#settings-page-root").addEventListener("submit", async (e) => {
      if (e.target.id === "form-guard-and-panel") {
        e.preventDefault();
        try {
          await api("/api/settings", {
            method: "PATCH",
            body: JSON.stringify({
              done_check: $("#set-done-check").value,
              t3_base_url: $("#set-t3-url").value.trim(),
              parked_days: Number($("#set-parked-days").value || 3),
              overload_items: Number($("#set-overload").value || 1000),
              auto_commit_status: $("#set-auto-commit").checked,
              auto_push_status: $("#set-auto-push").checked,
            }),
          });
          showToast("護欄與面板設定已儲存");
          await Promise.all([loadBootstrap(true), loadOverview(false, true)]);
        } catch (err) {
          showToast(err.message);
        }
      } else if (e.target.id === "form-profile-habits") {
        e.preventDefault();
        const pains = $$('input[name="pain"]:checked', e.target).map((x) => x.value);
        const [lang, verb] = ($("#set-lang-verb")?.value || "zh-TW:concise").split(":");
        const autonomy = $("#set-autonomy")?.value || "balanced";
        const prev = state.bootstrap?.previous_answers || {};
        const customProf = $("#set-new-prof-name")?.value.trim().toLowerCase();
        const targetProf = customProf || (state.bootstrap?.active_profile === "default" ? "personal" : state.bootstrap?.active_profile);
        try {
          await api("/api/kit/apply", {
            method: "POST",
            body: JSON.stringify({
              expected_rev: state.bootstrap?.rev,
              answers: {
                name: targetProf,
                language: lang,
                verbosity: verb,
                autonomy,
                domains: prev.domains || ["software-dev"],
                pains,
                evaluate_tools: Boolean(prev.evaluate_tools),
                projects: prev.projects,
                background: prev.background,
              },
            }),
          });
          showToast("個人習慣規則已儲存並同步至所有 Agent");
          await loadBootstrap(true);
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    // 專案分頁互動
    $("#kpi-strip").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-filter]");
      if (!btn) return;
      state.filter = btn.dataset.filter;
      for (const p of $$("#kpi-strip [data-filter]")) {
        const on = p === btn;
        p.classList.toggle("is-active", on);
        p.setAttribute("aria-pressed", String(on));
      }
      renderList();
      const vis = filteredProjects();
      if (vis.length && !vis.some((x) => x.id === state.selectedId)) {
        state.selectedId = vis[0].id;
        renderList();
        renderInspector();
      }
    });

    $("#project-search").addEventListener("input", (e) => {
      state.search = e.target.value;
      renderList();
    });

    $("#project-list").addEventListener("click", (e) => {
      const row = e.target.closest("[data-select-project]");
      if (!row) return;
      state.selectedId = row.dataset.selectProject;
      renderList();
      renderInspector();
      if (window.innerWidth < 920) setMobileDetail(true);
    });

    $("#inspector-root").addEventListener("click", async (e) => {
      if (e.target.closest("#btn-mobile-back")) {
        setMobileDetail(false);
        return;
      }
      const clamp = e.target.closest(".clampable");
      if (clamp && !e.target.closest("a, button")) {
        clamp.classList.toggle("is-open");
        return;
      }
      const recBtn = e.target.closest("[data-reconcile]");
      if (recBtn) {
        triggerReconcile(recBtn.dataset.reconcile);
        return;
      }
      if (e.target.closest("[data-b2-refresh]")) {
        void refreshSnapshot();
        return;
      }
      const copyNext = e.target.closest("[data-copy-next]");
      if (copyNext) {
        const p = state.overview?.projects.find((x) => x.id === copyNext.dataset.copyNext);
        if (p) copyText(p.commands.next_prompt, ` ${p.name} 的下一步提示詞`);
        return;
      }
      const copyRaw = e.target.closest("[data-copy-raw]");
      if (copyRaw) {
        copyText(copyRaw.dataset.copyRaw, "驗收指令");
        return;
      }
      const viewNow = e.target.closest("[data-view-now]");
      if (viewNow) {
        openNowDialog(viewNow.dataset.viewNow);
        return;
      }
      const triBtn = e.target.closest("[data-toggle-tri]");
      if (triBtn) {
        const pid = triBtn.dataset.toggleTri;
        if (state.triFormOpen.has(pid)) state.triFormOpen.delete(pid);
        else state.triFormOpen.add(pid);
        renderInspector();
        return;
      }
      const togBtn = e.target.closest("[data-toggle-critique]");
      if (togBtn) {
        const pid = togBtn.dataset.toggleCritique;
        const idx = Number(togBtn.dataset.idx);
        const curDone = togBtn.dataset.done === "1";
        togBtn.disabled = true;
        try {
          await api(`/api/projects/${encodeURIComponent(pid)}/critiques/${idx}`, {
            method: "PATCH",
            body: JSON.stringify({ done: !curDone }),
          });
          showToast(curDone ? "已重開待改項目" : "已勾銷待改項目");
          await loadOverview(false, true);
        } catch (err) {
          showToast(err.message);
        } finally {
          togBtn.disabled = false;
        }
        return;
      }
      const deferBtn = e.target.closest("[data-defer-thread]");
      if (deferBtn) {
        await handleThreadDeferClick(deferBtn);
        return;
      }
      const parkBtn = e.target.closest("[data-park]");
      if (parkBtn) {
        const pid = parkBtn.dataset.park;
        const curParked = parkBtn.dataset.parked === "1";
        try {
          await api(`/api/projects/${encodeURIComponent(pid)}`, {
            method: "PATCH",
            body: JSON.stringify({ parked: !curParked }),
          });
          showToast(curParked ? `已把 ${pid} 移回執行清單` : `已停泊 ${pid}`);
          await loadOverview(false, true);
        } catch (err) {
          showToast(err.message);
        }
        return;
      }

      // 跨專案預覽畫廊互動事件
      const pvGroupBtn = e.target.closest("[data-pv-group]");
      if (pvGroupBtn) {
        const found = findPreviewPack(pvGroupBtn.dataset.pvGroup, pvGroupBtn.dataset.pack);
        if (found) {
          getPreviewDraft(found.project.id, found.pack).group = pvGroupBtn.dataset.val || "all";
          renderInspector();
        }
        return;
      }
      const pvHideRej = e.target.closest("[data-pv-hide-rej]");
      if (pvHideRej) {
        const found = findPreviewPack(pvHideRej.dataset.pvHideRej, pvHideRej.dataset.pack);
        if (found) {
          const dr = getPreviewDraft(found.project.id, found.pack);
          dr.hideRejected = !dr.hideRejected;
          renderInspector();
        }
        return;
      }
      const pvPick = e.target.closest("[data-pv-pick]");
      if (pvPick) {
        const found = findPreviewPack(pvPick.dataset.pvPick, pvPick.dataset.pack);
        if (found) {
          const dr = getPreviewDraft(found.project.id, found.pack);
          const iid = pvPick.dataset.item;
          if (dr.picked.has(iid)) dr.picked.delete(iid);
          else { dr.picked.add(iid); dr.rejected.delete(iid); }
          renderInspector();
        }
        return;
      }
      const pvRej = e.target.closest("[data-pv-reject]");
      if (pvRej) {
        const found = findPreviewPack(pvRej.dataset.pvReject, pvRej.dataset.pack);
        if (found) {
          const dr = getPreviewDraft(found.project.id, found.pack);
          const iid = pvRej.dataset.item;
          if (dr.rejected.has(iid)) dr.rejected.delete(iid);
          else { dr.rejected.add(iid); dr.picked.delete(iid); }
          renderInspector();
        }
        return;
      }
      const pvOpenDlg = e.target.closest("[data-pv-open-dlg]");
      if (pvOpenDlg) {
        openPreviewDialog(pvOpenDlg.dataset.pvOpenDlg, pvOpenDlg.dataset.pack, {
          itemId: pvOpenDlg.dataset.item || null,
          mode: pvOpenDlg.dataset.mode || "single",
        });
        return;
      }
      const pvPopup = e.target.closest("[data-pv-popup]");
      if (pvPopup) {
        const u = safePreviewUrl(pvPopup.dataset.pvPopup);
        if (u) {
          const isPhone = pvPopup.dataset.vp === "phone";
          const feat = isPhone ? "popup=yes,noopener,width=418,height=890" : "popup=yes,noopener,width=1360,height=860";
          window.open(u, `omnikit_pv_${pvPopup.dataset.title || "win"}`, feat);
        }
        return;
      }
      const pvChrome = e.target.closest("[data-pv-chrome]");
      if (pvChrome) {
        const found = findPreviewPack(pvChrome.dataset.pvChrome, pvChrome.dataset.pack);
        if (!found) return;
        const dr = getPreviewDraft(found.project.id, found.pack);
        const picked = [...dr.picked];
        const fallback = (found.pack.items || []).filter((it) => !dr.rejected.has(it.id)).map((it) => it.id);
        const itemIds = (picked.length ? picked : fallback).slice(0, 10);
        pvChrome.disabled = true;
        try {
          const res = await api("/api/previews/open-windows", {
            method: "POST",
            body: JSON.stringify({
              project_id: found.project.id,
              pack_id: found.pack.id,
              item_ids: itemIds,
              layout: pvChrome.dataset.layout || "phone_row",
            }),
          });
          showToast(`已開啟 ${res.opened} 個 Chrome 獨立視窗`);
        } catch (err) {
          showToast(err.message);
        } finally {
          pvChrome.disabled = false;
        }
        return;
      }
      const pvCopy = e.target.closest("[data-pv-copy]");
      if (pvCopy) {
        const found = findPreviewPack(pvCopy.dataset.pvCopy, pvCopy.dataset.pack);
        if (found) {
          const dr = getPreviewDraft(found.project.id, found.pack);
          copyText(buildPreviewCopyPrompt(found.project, found.pack, dr), "拍板指令");
        }
        return;
      }
      const pvQuick = e.target.closest("[data-pv-quick-act]");
      if (pvQuick) {
        const found = findPreviewPack(pvQuick.dataset.pvQuickAct, pvQuick.dataset.pack);
        if (!found) return;
        const dr = getPreviewDraft(found.project.id, found.pack);
        pvQuick.disabled = true;
        try {
          await api(`/api/projects/${encodeURIComponent(found.project.id)}/previews/${encodeURIComponent(found.pack.id)}/decision`, {
            method: "POST",
            body: JSON.stringify({
              action: pvQuick.dataset.act,
              picked_ids: [...dr.picked],
              rejected_ids: [...dr.rejected],
              item_notes: dr.itemNotes,
              note: dr.note,
            }),
          });
          showToast(pvQuick.dataset.act === "reopen" ? "已重新打開為待挑選" : "已歸檔預覽包");
          await loadOverview(false, true);
        } catch (err) {
          showToast(err.message);
        } finally {
          pvQuick.disabled = false;
        }
        return;
      }
      const pvSubmit = e.target.closest("[data-pv-submit]");
      if (pvSubmit) {
        const found = findPreviewPack(pvSubmit.dataset.pvSubmit, pvSubmit.dataset.pack);
        if (!found) return;
        const dr = getPreviewDraft(found.project.id, found.pack);
        pvSubmit.disabled = true;
        try {
          const res = await api(`/api/projects/${encodeURIComponent(found.project.id)}/previews/${encodeURIComponent(found.pack.id)}/decision`, {
            method: "POST",
            body: JSON.stringify({
              action: dr.action,
              picked_ids: [...dr.picked],
              rejected_ids: [...dr.rejected],
              item_notes: dr.itemNotes,
              note: dr.note,
            }),
          });
          if (res.copy_prompt) {
            await copyText(res.copy_prompt, "拍板結果已存檔並複製指令");
          } else {
            showToast("拍板結果已存檔");
          }
          await loadOverview(false, true);
        } catch (err) {
          showToast(err.message);
        } finally {
          pvSubmit.disabled = false;
        }
      }
    });

    $("#inspector-root").addEventListener("input", (e) => {
      const itemInp = e.target.closest("[data-pv-item-note]");
      if (itemInp) {
        const found = findPreviewPack(itemInp.dataset.pvItemNote, itemInp.dataset.pack);
        if (found) getPreviewDraft(found.project.id, found.pack).itemNotes[itemInp.dataset.item] = itemInp.value;
        return;
      }
      const noteInp = e.target.closest("[data-pv-note]");
      if (noteInp) {
        const found = findPreviewPack(noteInp.dataset.pvNote, noteInp.dataset.pack);
        if (found) getPreviewDraft(found.project.id, found.pack).note = noteInp.value;
      }
    });

    $("#inspector-root").addEventListener("change", (e) => {
      const actSel = e.target.closest("[data-pv-action]");
      if (actSel) {
        const found = findPreviewPack(actSel.dataset.pvAction, actSel.dataset.pack);
        if (found) getPreviewDraft(found.project.id, found.pack).action = actSel.value;
      }
    });

    $("#inspector-root").addEventListener("toggle", (e) => {
      const det = e.target;
      if (det && det.matches && det.matches("[data-pv-archived]")) {
        const pid = det.dataset.pvArchived;
        if (det.open) state.previewArchivedOpen.add(pid);
        else state.previewArchivedOpen.delete(pid);
      }
    }, true);

    // 全寬內嵌預覽與同頁雙欄並排抽屜事件
    const pvDlg = $("#dlg-preview");
    if (pvDlg) {
      $("#pv-dlg-close")?.addEventListener("click", () => {
        state.previewDlg.open = false;
        pvDlg.close();
      });
      pvDlg.addEventListener("close", () => {
        state.previewDlg.open = false;
        const stg = $("#pv-dlg-stage");
        if (stg) {
          delete stg.dataset.pvMode;
          stg.innerHTML = "";
        }
        renderInspector();
      });
      pvDlg.addEventListener("click", (e) => {
        const mBtn = e.target.closest("[data-pv-mode]");
        if (mBtn && !mBtn.disabled) {
          state.previewDlg.mode = mBtn.dataset.pvMode;
          renderPreviewDialog();
          return;
        }
        const vBtn = e.target.closest("[data-pv-vp]");
        if (vBtn) {
          state.previewDlg.viewport = vBtn.dataset.pvVp;
          renderPreviewDialog();
          return;
        }
        const chip = e.target.closest("[data-pv-dlg-chip]");
        if (chip) {
          const iid = chip.dataset.pvDlgChip;
          if (state.previewDlg.mode === "compare") {
            const cur = state.previewDlg.compareIds;
            if (!cur.includes(iid)) state.previewDlg.compareIds = [cur[0] || iid, iid];
          } else {
            state.previewDlg.activeId = iid;
          }
          renderPreviewDialog();
          return;
        }
        const pkBtn = e.target.closest("[data-pv-dlg-pick]");
        if (pkBtn) {
          const found = findPreviewPack(state.previewDlg.pid, state.previewDlg.packId);
          if (found) {
            const dr = getPreviewDraft(found.project.id, found.pack);
            const iid = pkBtn.dataset.pvDlgPick;
            if (dr.picked.has(iid)) dr.picked.delete(iid);
            else { dr.picked.add(iid); dr.rejected.delete(iid); }
            renderPreviewDialog();
          }
          return;
        }
        const rjBtn = e.target.closest("[data-pv-dlg-rej]");
        if (rjBtn) {
          const found = findPreviewPack(state.previewDlg.pid, state.previewDlg.packId);
          if (found) {
            const dr = getPreviewDraft(found.project.id, found.pack);
            const iid = rjBtn.dataset.pvDlgRej;
            if (dr.rejected.has(iid)) dr.rejected.delete(iid);
            else { dr.rejected.add(iid); dr.picked.delete(iid); }
            renderPreviewDialog();
          }
          return;
        }
        const pop = e.target.closest("[data-pv-popup]");
        if (pop) {
          const u = safePreviewUrl(pop.dataset.pvPopup);
          if (u) {
            const isPhone = pop.dataset.vp === "phone";
            const feat = isPhone ? "popup=yes,noopener,width=418,height=890" : "popup=yes,noopener,width=1360,height=860";
            window.open(u, `omnikit_pv_${pop.dataset.title || "win"}`, feat);
          }
        }
      });
      pvDlg.addEventListener("change", (e) => {
        const sel = e.target.closest("[data-pv-pane-slot]");
        if (sel) {
          const slot = Number(sel.dataset.pvPaneSlot);
          state.previewDlg.compareIds[slot] = sel.value;
          renderPreviewDialog();
        }
      });
    }

    $("#inspector-root").addEventListener("submit", async (e) => {
      const form = e.target.closest("[data-add-critique]");
      if (!form) return;
      e.preventDefault();
      const pid = form.dataset.addCritique;
      const fd = new FormData(form);
      const payload = {
        text: String(fd.get("text") || "").trim(),
        symptom: String(fd.get("symptom") || "").trim(),
        pain: String(fd.get("pain") || "").trim(),
        criteria: String(fd.get("criteria") || "").trim(),
        project_path: form.dataset.path || "",
      };
      if (!payload.text && !payload.pain && !payload.symptom && !payload.criteria) return;
      try {
        await api(`/api/projects/${encodeURIComponent(pid)}/critiques`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        form.reset();
        state.triFormOpen.delete(pid);
        showToast(`已寫入 ${pid} 的 NOW.md`);
        await loadOverview(false, true);
      } catch (err) {
        showToast(err.message);
      }
    });

    // NOW.md 歷史還原按鈕
    $("#dlg-now-history").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-restore-pid]");
      if (!btn) return;
      const pid = btn.dataset.restorePid;
      const rev = btn.dataset.restoreRev;
      btn.disabled = true;
      try {
        await api(`/api/projects/${encodeURIComponent(pid)}/restore`, {
          method: "POST",
          body: JSON.stringify({ rev }),
        });
        showToast(`已還原至版本 ${rev}`);
        await openNowDialog(pid);
        await loadOverview(false, true);
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $("#tools-search").addEventListener("input", (e) => {
      state.toolSearch = e.target.value;
      renderToolsCatalog();
    });
    $("#tools-status-chips").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-st]");
      if (!chip) return;
      const st = chip.dataset.st;
      const next = !state.toolStatuses.has(st);
      if (next) state.toolStatuses.add(st);
      else state.toolStatuses.delete(st);
      chip.classList.toggle("is-active", next);
      chip.setAttribute("aria-pressed", String(next));
      renderToolsCatalog();
    });

    for (const closeBtn of $$("[data-close]")) {
      closeBtn.addEventListener("click", () => closeBtn.closest("dialog")?.close());
    }

    // 新增與登記專案對話框
    function openStarterModal() {
      $("#form-starter").reset();
      $("#starter-result-box").hidden = true;
      $("#starter-result-box").innerHTML = "";
      $("#btn-starter-submit").hidden = false;
      $("#dlg-starter").showModal();
    }

    $("#btn-add-project").addEventListener("click", openStarterModal);
    $("#btn-new-starter-proj").addEventListener("click", openStarterModal);
    $("#btn-open-register-proj").addEventListener("click", () => {
      $("#form-project").reset();
      $("#dlg-project").showModal();
    });

    $("#form-project").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const name = String(fd.get("name") || "").trim();
      const customId = String(fd.get("id") || "").trim();
      const path = String(fd.get("path") || "").trim();
      const ensureNow = $("#inp-proj-ensure-now").checked;
      if (!name) return;
      try {
        const regRes = await api("/api/projects/register", {
          method: "POST",
          body: JSON.stringify({ name, id: customId || undefined, path, ensure_now: ensureNow }),
        });
        $("#dlg-project").close();
        showToast(`已登記專案 ${name}`);
        await Promise.all([loadOverview(false, true), loadBootstrap(true)]);
        state.selectedId = regRes.project?.id || customId || name;
        renderList();
        renderInspector();
        switchTab("cockpit");
      } catch (err) {
        showToast(err.message);
      }
    });

    $("#form-starter").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("#btn-starter-submit");
      btn.disabled = true;
      try {
        const name = $("#inp-starter-name").value.trim();
        const parentDir = $("#inp-starter-parent").value.trim();
        const res = await api("/api/projects/create", {
          method: "POST",
          body: JSON.stringify({ name, parent_dir: parentDir }),
        });
        await Promise.all([loadOverview(false, true), loadBootstrap(true)]);
        state.selectedId = res.project?.id || name;
        btn.hidden = true;
        const box = $("#starter-result-box");
        box.hidden = false;
        box.innerHTML = `
          <div class="panel-card" style="padding:14px;background:var(--bg);">
            <div style="font-weight:600;color:var(--accent);margin-bottom:6px;">✓ 已建立專案資料夾與本機 NOW.md！</div>
            <div class="cand-path" style="margin-bottom:10px;">路徑：${esc(res.project?.path || "")}</div>
            <div style="font-size:12px;font-weight:600;margin-bottom:6px;">複製任一句貼給 AI 即可馬上開工：</div>
            <div class="prompt-copy-list">
              ${(res.starter_prompts || []).map((pr) => `
                <div class="prompt-copy-row" style="background:var(--surface);">
                  <div class="prompt-copy-desc" style="color:var(--text);">${esc(pr)}</div>
                  <button type="button" class="btn btn-sm" data-copy-starter="${esc(pr)}">複製</button>
                </div>`).join("")}
            </div>
          </div>`;
        showToast(`已建立新專案 ${name}`);
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $("#starter-result-box").addEventListener("click", (e) => {
      const b = e.target.closest("[data-copy-starter]");
      if (b) copyText(b.dataset.copyStarter, "破冰提示詞");
    });

    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (state.previewDlg.open && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "")) {
        const found = findPreviewPack(state.previewDlg.pid, state.previewDlg.packId);
        const items = found?.pack?.items || [];
        if (items.length) {
          // P2-8 修補：雙欄模式快捷鍵操作右側對照欄（compareIds[1]），單頁模式操作 activeId
          const isCompare = state.previewDlg.mode === "compare";
          const targetId = isCompare ? (state.previewDlg.compareIds[1] || items[0].id) : state.previewDlg.activeId;
          const curIdx = Math.max(0, items.findIndex((x) => x.id === targetId));
          const setTarget = (nid) => {
            if (isCompare) state.previewDlg.compareIds[1] = nid;
            else state.previewDlg.activeId = nid;
          };
          if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
            e.preventDefault();
            const delta = e.key === "ArrowRight" ? 1 : -1;
            const next = items[(curIdx + delta + items.length) % items.length];
            setTarget(next.id);
            renderPreviewDialog();
            return;
          }
          if (e.key >= "1" && e.key <= "9") {
            const target = items[Number(e.key) - 1];
            if (target) {
              e.preventDefault();
              setTarget(target.id);
              renderPreviewDialog();
              return;
            }
          }
          if (e.key === " ") {
            e.preventDefault();
            const dr = getPreviewDraft(found.project.id, found.pack);
            const iid = items[curIdx].id;
            if (dr.picked.has(iid)) dr.picked.delete(iid);
            else { dr.picked.add(iid); dr.rejected.delete(iid); }
            renderPreviewDialog();
            return;
          }
          if (e.key === "x" || e.key === "X") {
            e.preventDefault();
            const dr = getPreviewDraft(found.project.id, found.pack);
            const iid = items[curIdx].id;
            if (dr.rejected.has(iid)) dr.rejected.delete(iid);
            else { dr.rejected.add(iid); dr.picked.delete(iid); }
            renderPreviewDialog();
            return;
          }
        }
      }
      if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "")) {
        e.preventDefault();
        if (state.activeTab === "tools") $("#tools-search")?.focus();
        else if (state.activeTab === "cockpit") $("#project-search")?.focus();
      }
    });
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  async function loadSession() {
    try {
      const res = await fetch("/api/session", { cache: "no-store" });
      const s = await res.json();
      state.session = { writable: Boolean(s.writable), token: s.token || null, mode: s.mode || "local" };
    } catch {
      // 維持預設
    }
    document.body.classList.toggle("is-readonly", !state.session.writable);
    const banner = $("#readonly-banner");
    if (banner) banner.hidden = state.session.writable;
  }

  initTheme();
  bindEvents();
  bindRuntimeEvents();
  loadSession().finally(() => {
    loadBootstrap(false);
    loadOverview(false);
    loadSnapshot(true);
    startRuntimePolling();
  });
})();
