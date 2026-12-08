# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""自動盤點的建議報告（實驗中，Q25）：把 autoscan.py 的統計用固定規則轉成一頁「建議配置」，不呼叫模型。

- 每一行建議都附依據，依據是統計裡的數字。
- 推不出來的才列成問題，每題 2 到 4 個選項，第一個是建議選項並說明原因。
- 近 60 天沒有任何對話（新電腦）或關掉歷史掃描：直接給精簡開箱的預設（Q1、Q23），問題數為 0。
- 報告只是建議，這支程式不套用任何設定。

門檻都寫成下面的常數，改門檻就是改這裡（測試照常數算）。
"""
from __future__ import annotations

CORE_SKILLS = (("omnikit-setup", "安裝設定"), ("omnikit-handoff", "狀態板與交接"), ("omnikit-mem", "記憶"),
               ("omnikit-verify", "驗收"), ("omnikit-research", "調研"))
MOBILE_WEB_MIN_SESSIONS = 3      # 近 30 天改過前端檔案的場數 >= 這個就建議開手機網頁 skill；1 到這個減 1 之間問使用者
DISPATCH_MIN_FAMILIES = 2        # 偵測到幾家以上帳號就建議開派工（Q23）
LANG_MAJORITY = 0.70             # 某語言佔有使用者文字的場數比例 >= 這個才直接建議
MODE_MAJORITY = 0.60             # 權限模式歸類後最多的一類佔比 >= 這個才直接建議
RESIDENT_TARGET = 5000           # 常駐規則目標（Q19：5 KB）
LOW_DISK_GB = 10
LOCAL_MODEL_MIN_RAM_GB = 32
LOCAL_MODEL_MIN_VRAM_GB = 8
UNKNOWN_MODELS_SHOWN = 5

LANG_LABEL = {"zh-Hant": "繁體中文", "zh-Hans": "簡體中文", "zh": "中文", "en": "英文", "ja": "日文", "ko": "韓文"}
LANG_SETTING = {"zh-Hant": "zh-TW", "zh": "zh-TW", "en": "en"}
FAMILY_LABEL = {"claude-code": "Anthropic（Claude Code）", "codex": "OpenAI（Codex）", "antigravity": "Google（Antigravity）"}
DRIVER_FAMILY = {"claudeAgent": "claude-code", "codex": "codex", "antigravity": "antigravity"}
DRIVER_LABEL = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
MIXED_MODE_SUFFIX = ":（混合）"   # autoscan_history.session_mode：同一場中途換過權限模式
AUTONOMY_LABEL = {"hands-off": "大多放手（hands-off）", "balanced": "專案內直接做（balanced）", "cautious": "每步先問（cautious）"}
# 認得的權限模式（白名單）：不在這裡的一律不歸類、不進已知分母，免得把沒看過的嚴格模式當成較寬的一類
CLAUDE_MODES = {"bypassPermissions": "hands-off", "dontAsk": "hands-off", "acceptEdits": "balanced", "auto": "balanced",
                "default": "cautious", "plan": "cautious"}
CODEX_APPROVALS = frozenset({"untrusted", "on-failure", "on-request", "never"})
CODEX_SANDBOXES = frozenset({"read-only", "workspace-write", "danger-full-access"})
_CLAUDE_MODES_LOWER = {k.lower(): v for k, v in CLAUDE_MODES.items()}
FRONTEND_EXTS = (".css", ".scss", ".sass", ".less", ".styl", ".html", ".htm", ".vue", ".jsx", ".tsx", ".svelte", ".astro")
PLACEHOLDER_PROJECTS = {"（未知）", "（T3 暫存）", "（家目錄）"}


def n(x) -> str:
    return f"{int(x):,}"


def pct(a, b) -> str:
    return f"{round(100 * a / b)}%" if b else "0%"


def mode_bucket(label: str) -> str | None:
    """「provider:模式」→ 自主程度三類；未知回 None。對應 omnikit-setup 第 4 題的 autonomy。
    Codex 的模式是「approval/sandbox」：兩段都要在白名單裡才歸類；缺欄（?）或不認得的值（例如 granular、
    日後新增的模式）回 None，不猜成任何一類。"""
    prov, _, mode = label.partition(":")
    mode = mode.lower()
    if not mode or mode.startswith("（"):
        return None
    if prov == "claude-code":
        return _CLAUDE_MODES_LOWER.get(mode)
    if prov == "codex":
        approval, _, sandbox = mode.partition("/")
        if approval not in CODEX_APPROVALS or sandbox not in CODEX_SANDBOXES:
            return None
        if sandbox == "read-only" or approval == "untrusted":
            return "cautious"
        return "hands-off" if sandbox == "danger-full-access" else "balanced"
    return None


def _win(scan, key):
    h = scan.get("history") or {}
    if not h.get("enabled"):
        return None
    wins = h.get("windows") or {}
    days = (scan.get("options") or {}).get("recent_days" if key == "recent" else "days")
    return wins.get(f"{days}d")


def build(scan: dict) -> dict:
    recs, questions = [], []
    acct = scan.get("accounts") or {}
    t3 = scan.get("t3") or {}
    rules = scan.get("rules") or {}
    system = scan.get("system") or {}
    models = scan.get("models") or {}
    w60, w30 = _win(scan, "all"), _win(scan, "recent")
    days = (scan.get("options") or {}).get("days", 60)
    rdays = (scan.get("options") or {}).get("recent_days", 30)
    sessions60 = (w60 or {}).get("sessions", 0)
    fresh = w60 is None or sessions60 == 0
    hist_off = not (scan.get("history") or {}).get("enabled")
    w30 = w30 or {}

    def rec(text, basis, key):
        recs.append({"id": key, "text": text, "basis": basis})

    # 1. 指向停用／不存在實例（最該先修）。實例只用代號指認（統計裡沒有使用者自取的實例原名）
    total_inst = acct.get("instances_total", 0)
    drivers = {x.get("id"): x.get("driver") for x in t3.get("instances") or [] if isinstance(x, dict)}
    for i in scan.get("issues") or []:
        state = "已停用" if i.get("problem") == "disabled" else "不存在"
        model = f"（模型 {i['model']}）" if i.get("model") else ""
        drv = DRIVER_LABEL.get(drivers.get(i["instance"]))
        basis = (f"T3 的 {n(total_inst)} 個實例裡，{drv + ' ' if drv else ''}實例 {i['instance']} 的 enabled=false"
                 if i.get("problem") == "disabled" else
                 f"T3 的 {n(total_inst)} 個實例裡找不到 {i['instance']}")
        rec(f"修正：{i['where']}指向{state}的{' ' + drv + ' ' if drv else ''}實例 {i['instance']}{model}，改成啟用中的實例"
            "（代號是實例名稱的雜湊，原名只在 T3 設定裡）", basis, "fix-selection")

    # 2. 精簡開箱核心 5 個 skill（Q1、Q23）
    names = "、".join(f"{label}（{sid}）" for sid, label in CORE_SKILLS)
    if fresh:
        why = "已關閉歷史掃描（--no-history）" if hist_off else f"近 {days} 天對話 0 場（新電腦）"
        rec(f"精簡開箱：常駐規則 <= 5 KB、跨三家安全護欄、狀態板與記憶底座，加上核心 5 個 skill：{names}；"
            "進階功能之後在面板按需勾選，不常駐、不開機自啟",
            f"{why}，照精簡開箱預設（Q1、Q23）", "core")
    else:
        used = (w30.get("skills") or {})
        parts = [f"{sid} {n(used.get(sid, 0))} 次" for sid, _ in CORE_SKILLS]
        rec(f"開啟精簡開箱核心 5 個 skill：{names}",
            f"近 {rdays} 天用量：{'、'.join(parts)}（沒用過的照 Q23 預設保留）", "core")

    # 3. 手機網頁 skill
    fe = w30.get("frontend_sessions", 0)
    if fresh:
        rec("手機網頁 skill（omnikit-mobile-web）先不開，用到前端再開", f"近 {rdays} 天改過前端檔案 0 場", "mobile-web")
    elif fe >= MOBILE_WEB_MIN_SESSIONS:
        exts = (w30.get("edited_file_types") or {}).get("sessions") or {}
        top = sorted(((e, c) for e, c in exts.items() if e in FRONTEND_EXTS), key=lambda kv: -kv[1])[:4]
        detail = "，".join(f"{e} {n(c)} 場" for e, c in top)
        rec("開啟手機網頁 skill（omnikit-mobile-web）",
            f"近 {rdays} 天有 {n(fe)} 場改過前端檔案（{detail}），門檻 {MOBILE_WEB_MIN_SESSIONS} 場", "mobile-web")
    elif fe == 0:
        rec("手機網頁 skill（omnikit-mobile-web）先不開", f"近 {rdays} 天改過前端檔案 0 場", "mobile-web")
    else:
        questions.append({"id": "mobile-web",
                          "text": f"近 {rdays} 天只有 {fe} 場改過前端檔案（門檻 {MOBILE_WEB_MIN_SESSIONS} 場），要開手機網頁 skill 嗎？",
                          "options": [{"label": "先不開，用到前端再開（建議）", "why": f"{fe} 場低於門檻，常駐越少越省 token"},
                                      {"label": "現在就開", "why": "接下來會常做前端或手機版"}]})

    # 4. 派工 skill（兩家以上帳號）
    fams = acct.get("families") or []
    by_driver = t3.get("by_driver") or {}
    fam_parts = []
    for fam in fams:
        en = sum((by_driver.get(d) or {}).get("enabled", 0) for d, f in DRIVER_FAMILY.items() if f == fam)
        cli = len(((scan.get("agents") or {}).get(fam) or {}).get("config_dirs") or [])
        bits = ([f"T3 啟用實例 {en} 個"] if en else []) + ([f"CLI 設定目錄 {cli} 個"] if cli else [])
        fam_parts.append(f"{FAMILY_LABEL.get(fam, fam)}：{'、'.join(bits) or '有安裝'}")
    if len(fams) >= DISPATCH_MIN_FAMILIES:
        rec("開啟派工 skill（omnikit-dispatch），讓重要結果換另一家審查",
            f"這台有 {len(fams)} 家帳號（{'；'.join(fam_parts)}），門檻 {DISPATCH_MIN_FAMILIES} 家（Q23）", "dispatch")
    else:
        rec("派工 skill（omnikit-dispatch）先不開，單一帳號零設定",
            f"只偵測到 {len(fams)} 家帳號{('（' + '；'.join(fam_parts) + '）') if fam_parts else ''}", "dispatch")

    # 5. 常駐規則
    mx, agent = rules.get("max_total_bytes", 0), rules.get("max_agent")
    if mx > RESIDENT_TARGET:
        a = (rules.get("agents") or {}).get(agent) or {}
        biggest = max(a.get("config_dirs") or [{}], key=lambda r: r.get("total_bytes", 0))
        files = "、".join(f"{f['name']} {n(f['bytes'])} B" for f in biggest.get("files") or [])
        rec("常駐規則瘦身到 5 KB 以內：只留隨時要守的，做某件事才需要的搬進對應 skill（Q19）",
            f"{FAMILY_LABEL.get(agent, agent)} 開場常駐 {n(mx)} B（{files}），超過 {n(RESIDENT_TARGET)} B 目標 {n(mx - RESIDENT_TARGET)} B",
            "resident-rules")
    else:
        rec("常駐規則維持在 5 KB 以內", f"三家裡最大的開場常駐 {n(mx)} B，目標 {n(RESIDENT_TARGET)} B", "resident-rules")

    # 6. 語言
    locale = system.get("locale")
    langs = {k: v for k, v in ((w30.get("languages") or {}).get("sessions") or {}).items() if k != "unknown"}
    total_l = sum(langs.values())
    if fresh or not total_l:
        setting = "zh-TW" if str(locale or "").lower().startswith("zh") else ("en" if locale else "zh-TW")
        rec(f"回覆語言設成 {setting}，回覆精簡",
            f"近 {rdays} 天有使用者文字的對話 0 場；系統語系 {locale or '讀不到（照預設）'}", "language")
    else:
        top, cnt = max(langs.items(), key=lambda kv: kv[1])
        if cnt / total_l >= LANG_MAJORITY and top in LANG_SETTING:
            rec(f"回覆語言設成 {LANG_SETTING[top]}（{LANG_LABEL.get(top, top)}），回覆精簡",
                f"近 {rdays} 天有使用者文字的 {n(total_l)} 場中，{n(cnt)} 場以{LANG_LABEL.get(top, top)}為主（{pct(cnt, total_l)}）",
                "language")
        else:
            # 選項只給 profile 收得下的值（answers.schema.json 的 language 只有 zh-TW、en）：簡中、日文、韓文推不出設定值，
            # 改成題目問，不建議一個預覽會擋下的值
            opts, seen = [], set()
            for k, v in sorted(langs.items(), key=lambda kv: -kv[1]):
                code = LANG_SETTING.get(k)
                if code and code not in seen and len(opts) < 3:
                    seen.add(code)
                    opts.append({"label": f"{LANG_LABEL.get(k, k)}（{code}）",
                                 "why": f"近 {rdays} 天 {n(v)} 場（{pct(v, total_l)}）" + ("，場數最多" if k == top else "")})
            for code, label, why in (("zh-TW", "繁體中文（zh-TW）", "回覆語言目前只有 zh-TW、en 兩種"),
                                     ("en", "英文（en）", "程式碼與錯誤訊息多為英文")):
                if len(opts) < 2 and code not in seen:
                    seen.add(code)
                    opts.append({"label": label, "why": why})
            # 建議項：場數最多的語言收得下就是它；收不下時中文（簡中）建議 zh-TW，其他語言建議 en
            nearest = LANG_SETTING.get(top) or ("zh-TW" if str(top).startswith("zh") else "en")
            opts.sort(key=lambda o: f"（{nearest}）" not in o["label"])
            opts[0]["label"] += "（建議）"
            if top in LANG_SETTING:
                text = f"近 {rdays} 天的對話語言沒有一種超過 {round(LANG_MAJORITY * 100)}%，回覆要用哪種語言？"
            else:
                text = (f"近 {rdays} 天的對話以{LANG_LABEL.get(top, top)}為主（{pct(cnt, total_l)}），"
                        f"但回覆語言目前只能設 zh-TW 或 en，要用哪個？")
            questions.append({"id": "language", "text": text, "options": opts})

    # 7. 自主程度（權限模式）
    buckets = {}
    for label, cnt in (w30.get("permission_modes") or {}).items():
        b = mode_bucket(label)
        if b:
            buckets.setdefault(b, [0, []])
            buckets[b][0] += cnt
            buckets[b][1].append(f"{label} {n(cnt)}")
    known = sum(v[0] for v in buckets.values())
    # 每場只算一次；中途換過模式的場次不拿來推（尤其不拿來推更寬的權限），只在依據裡交代
    mixed = sum(c for label, c in (w30.get("permission_modes") or {}).items() if label.endswith(MIXED_MODE_SUFFIX))
    preset = ((scan.get("agents") or {}).get("antigravity") or {}).get("permission_preset")
    agy_note = (f"；另有 {n(mixed)} 場中途換過權限模式，不計入" if mixed else "") + (
        f"；Antigravity 全域權限預設 {preset}" if preset else "")
    if fresh or not known:
        rec(f"agent 自主程度設成{AUTONOMY_LABEL['balanced']}：下載安裝、改專案以外的才先問",
            f"近 {rdays} 天已知權限模式的對話 0 場，照預設{agy_note}", "autonomy")
    else:
        best, (cnt, detail) = max(buckets.items(), key=lambda kv: kv[1][0])
        if cnt / known >= MODE_MAJORITY:
            rec(f"agent 自主程度設成{AUTONOMY_LABEL[best]}",
                f"近 {rdays} 天已知權限模式的 {n(known)} 場中，{n(cnt)} 場屬這一類（{pct(cnt, known)}：{'、'.join(detail[:4])}）{agy_note}",
                "autonomy")
        else:
            ranked = sorted(buckets.items(), key=lambda kv: -kv[1][0])
            opts = [{"label": AUTONOMY_LABEL[b] + ("（建議）" if i == 0 else ""),
                     "why": f"近 {rdays} 天 {n(v[0])} 場（{pct(v[0], known)}）" + ("，最常用" if i == 0 else "")}
                    for i, (b, v) in enumerate(ranked[:3])]
            if len(opts) < 2:
                opts.append({"label": AUTONOMY_LABEL["balanced"], "why": "OmniKit 預設"})
            questions.append({"id": "autonomy",
                              "text": f"近 {rdays} 天各種權限模式都沒超過 {round(MODE_MAJORITY * 100)}%，agent 可以自己做到哪？",
                              "options": opts})

    # 8. 上下文壓縮
    comp = w30.get("compactions") or {}
    s30 = w30.get("sessions", 0)
    if comp.get("sessions"):
        rec("保留長對話交接提醒（omnikit-handoff 已在核心），一件事開一條對話，預警到了就交接",
            f"近 {rdays} 天 {n(s30)} 場中有 {n(comp['sessions'])} 場發生上下文壓縮（{pct(comp['sessions'], s30)}），"
            f"共 {n(comp.get('total', 0))} 次，單場最多 {n(comp.get('max_in_one_session', 0))} 次", "compaction")

    # 9. 主要專案
    projects = [(k, v) for k, v in (w30.get("projects") or {}).items() if k not in PLACEHOLDER_PROJECTS]
    if projects:
        p, c = max(projects, key=lambda kv: kv[1])
        rec(f"主要專案記為 {p}（之後評估工具時當考題情境）", f"近 {rdays} 天 {n(c)} 場在 {p}，場數最多", "main-project")

    # 10. 路由表不認得的模型（Q27）
    unknown = models.get("unknown_to_routing") or []
    if unknown:
        shown = "、".join(unknown[:UNKNOWN_MODELS_SHOWN]) + (" 等" if len(unknown) > UNKNOWN_MODELS_SHOWN else "")
        rec(f"路由表不認得的模型先不改路由（尚無評分）：{shown}",
            f"可用模型 {n(len(models.get('available') or []))} 個，其中 {n(len(unknown))} 個不在分派政策的 model_classes", "new-models")

    # 11. 執行環境與硬體
    rt = system.get("runtimes") or {}
    missing = [x for x in ("git", "uv") if x not in rt]
    if missing:
        rec(f"先安裝 {'、'.join(missing)}（OmniKit 的腳本靠它們跑）", f"PATH 上找不到 {'、'.join(missing)}（找到 {n(len(rt))} 個執行環境）", "runtimes")
    if fe and "node" not in rt:
        rec("安裝 Node.js（前端驗收要用）", f"近 {rdays} 天 {n(fe)} 場改過前端檔案，PATH 上找不到 node", "runtimes")
    disk = system.get("disk") or {}
    if disk.get("free_gb") is not None and disk["free_gb"] < LOW_DISK_GB:
        rec("先清出磁碟空間（對話紀錄與 worktree 會越來越大）", f"家目錄所在磁碟剩 {disk['free_gb']} GB，低於 {LOW_DISK_GB} GB", "disk")
    ram = system.get("memory_gb") or 0
    vram = max([g.get("vram_gb") or 0 for g in system.get("gpus") or []] or [0])
    if ram >= LOCAL_MODEL_MIN_RAM_GB and vram >= LOCAL_MODEL_MIN_VRAM_GB:
        rec("本機模型提煉（記憶選配 2）硬體上可行，預設仍不開",
            f"記憶體 {ram} GB（門檻 {LOCAL_MODEL_MIN_RAM_GB}）、顯示卡記憶體 {vram} GB（門檻 {LOCAL_MODEL_MIN_VRAM_GB}）", "local-model")

    return {"fresh": fresh, "recommendations": recs, "questions": questions}


def _summary_lines(scan):
    out = []
    w30 = _win(scan, "recent")
    rdays = (scan.get("options") or {}).get("recent_days", 30)
    if w30:
        prov = "、".join(f"{FAMILY_LABEL.get(k, k)} {n(v)}" for k, v in (w30.get("by_provider") or {}).items())
        auto = sum((w30.get("automated_sessions_excluded") or {}).values())
        out.append(f"- 近 {rdays} 天對話 {n(w30.get('sessions', 0))} 場（{prov or '無'}；經 T3 開的 {n(w30.get('via_t3', 0))} 場；"
                   f"另有程式化啟動 {n(auto)} 場未計入）")
        exts = list(((w30.get("edited_file_types") or {}).get("edits") or {}).items())[:6]
        if exts:
            out.append("- 改最多的檔案類型：" + "、".join(f"{e} {n(c)} 次" for e, c in exts))
        tools = list((w30.get("tools") or {}).items())[:6]
        if tools:
            out.append("- 用最多的工具：" + "、".join(f"{t} {n(c)} 次" for t, c in tools))
        skills = list((w30.get("skills") or {}).items())[:6]
        if skills:
            out.append("- 用最多的 skill：" + "、".join(f"{s} {n(c)} 次" for s, c in skills))
    sysi = scan.get("system") or {}
    osd = sysi.get("os") or {}
    gpus = "、".join(g.get("name", "?") for g in sysi.get("gpus") or []) or "未知"
    disk = sysi.get("disk") or {}
    out.append(f"- 電腦：{osd.get('system', '?')} {osd.get('release', '')}、記憶體 {sysi.get('memory_gb') or '?'} GB、"
               f"顯示卡 {gpus}、磁碟剩 {disk.get('free_gb', '?')} GB")
    t3 = scan.get("t3") or {}
    if t3.get("installed"):
        acct = scan.get("accounts") or {}
        out.append(f"- T3 實例 {n(acct.get('instances_total', 0))} 個（啟用 {n(acct.get('instances_enabled', 0))}）")
    h = scan.get("history") or {}
    if h.get("enabled"):
        r = h.get("read") or {}
        skipped = "".join(f"，{n(r[k])} 個{label}略過" for k, label in (("unreadable", "讀不到"), ("format_errors", "格式不對"))
                          if r.get(k))
        out.append(f"- 這次讀了 {n(r.get('files', 0))} 個紀錄檔、{r.get('bytes', 0) / 1e6:,.1f} MB，花 {r.get('seconds', 0)} 秒{skipped}")
    return out


def render(scan: dict) -> str:
    b = build(scan)
    lines = ["# OmniKit 建議配置（自動盤點，實驗中）", "",
             f"- 產生時間：{scan.get('generated_at', '?')}（只在本機統計，不上傳、不呼叫模型）",
             "- 這頁只是建議，不會自動套用。回「照建議」，或說「改第 N 行」。", ""]
    if b["fresh"]:
        lines += ["> 沒有可用的對話紀錄，直接給精簡開箱的預設，不用回答問題。", ""]
    lines += ["## 建議", "", "| # | 建議 | 依據 |", "|---|---|---|"]
    for i, r in enumerate(b["recommendations"], 1):
        lines.append(f"| {i} | {r['text']} | {r['basis']} |")
    lines += [""]
    if b["questions"]:
        lines += ["## 推不出來、需要你選的", ""]
        for i, q in enumerate(b["questions"], 1):
            lines.append(f"{i}. {q['text']}")
            for j, o in enumerate(q["options"]):
                lines.append(f"   - {chr(65 + j)}. {o['label']}：{o['why']}")
        lines += [""]
    else:
        lines += ["問題：0 題。", ""]
    lines += ["## 統計摘要", "", *_summary_lines(scan), ""]
    unv = scan.get("unverified") or []
    if unv:
        lines += ["## 待驗證", "", *[f"- {u}" for u in unv], ""]
    return "\n".join(lines)
