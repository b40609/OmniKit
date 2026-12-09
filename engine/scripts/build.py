# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""由名冊產生兩邊的 plugin marketplace 清單與槽位看板。

- .claude-plugin/marketplace.json、.agents/plugins/marketplace.json：commit 進 repo，不要手改
- 看板：單一 HTML，寫到 --site 指定的目錄（預設 _site/，不進 repo），由 GitHub Actions 部署
- 架構地圖：engine/site/map.html 是在本機用 Floorplan 匯出的互動地圖，原樣複製成 map.html

只有狀態是 default、而且卡片寫了該 agent 的 plugin 來源的工具，才會進 marketplace。
名冊驗證不過就不產生。

用法：uv run engine/scripts/build.py [--site <目錄>] [--marketplace-only] [--check]
  --marketplace-only  只產生 marketplace 清單（git hook 用）
  --check             只檢查 marketplace 清單是不是最新，不寫檔（CI 用）
"""
import argparse
import html
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import validate

ROOT = validate.ROOT
SITE_SRC = ROOT / "engine" / "site"
MAP = SITE_SRC / "map.html"
MARKETPLACES = {
    "claude": ROOT / ".claude-plugin" / "marketplace.json",
    "codex": ROOT / ".agents" / "plugins" / "marketplace.json",
}

STATUS = {
    "default": "預設",
    "trial": "試用",
    "on_demand": "按需備案",
    "assess": "觀察",
    "pending": "待評估",
    "rejected": "拒絕",
    "retired": "退役",
}
RING_LABELS = {
    "adopt": "Adopt · 預設",
    "trial": "Trial · 試用與備案",
    "assess": "Assess · 觀察與待評",
    "hold": "Hold · 拒絕與退役",
}
FOCUS = {"active": "主動找", "watch": "有新工具才看", "frozen": "凍結"}
# 模組的三層：領域是要交付的成果，能力是 agent 碰得到什麼，基礎是 agent 自己怎麼運作
LAYER = {"domain": "領域", "capability": "能力", "foundation": "基礎"}
KIND = {
    "skill": "skill", "plugin": "plugin", "mcp": "MCP", "cli": "CLI", "app": "獨立程式",
    "service": "線上服務", "library": "程式庫", "native": "原生功能", "collection": "skill 合集", "rules": "規則包",
}
AGENT = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
# 卡片在槽位裡的排列：Golden Path 四環由內往外（Adopt -> Trial -> Assess -> Hold），待評估放最後
ORDER = {"default": 0, "trial": 1, "on_demand": 2, "assess": 3, "rejected": 4, "retired": 5, "pending": 6}
# 內嵌的 favicon，省掉一個請求，也不會 404
FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='8' fill='%231d5c47'/%3E"
    "%3Ccircle cx='16' cy='16' r='7' fill='none' stroke='white' stroke-width='3'/%3E%3C/svg%3E"
)


def esc(text):
    return html.escape(str(text), quote=True)


def plugin_name(tool):
    return tool["plugin"].get("name", tool["id"])


def default_plugins(roster, agent):
    return [t for t in roster["tools"].values() if t["status"] == "default" and agent in t.get("plugin", {})]


def slot_label(roster, tool):
    names = {s["id"]: s["name"] for s in roster["slots"]}
    return "、".join(names[s] for s in tool["slots"])


def marketplaces(roster):
    cfg = roster["config"]
    ver_meta = {"metadata": {"version": str(cfg["version"])}} if cfg.get("version") else {}
    claude = {
        "name": cfg["marketplace"],
        "description": cfg["tagline"],
        "owner": {"name": cfg["owner"], "url": f"https://github.com/{cfg['owner']}"},
        **ver_meta,
        "plugins": [],
    }
    for t in default_plugins(roster, "claude"):
        entry = {
            "name": plugin_name(t),
            "source": t["plugin"]["claude"],
            "description": f"{t['name']}：OmniKit「{slot_label(roster, t)}」槽位的預設。",
            "category": slot_label(roster, t),
        }
        if t.get("url"):
            entry["homepage"] = t["url"]
        claude["plugins"].append(entry)

    codex = {
        "name": cfg["marketplace"],
        "interface": {"displayName": f"OmniKit · {cfg['owner']}"},
        **ver_meta,
        "plugins": [
            {
                "name": plugin_name(t),
                "source": t["plugin"]["codex"],
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": slot_label(roster, t),
            }
            for t in default_plugins(roster, "codex")
        ],
    }
    return {"claude": claude, "codex": codex}


def dump(doc):
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


# ---- 看板 ----

def install_lines(tool, cfg):
    if tool["status"] != "default" or not tool.get("plugin"):
        return ""
    name = f"{plugin_name(tool)}@{cfg['marketplace']}"
    lines = []
    if "claude" in tool["plugin"]:
        lines.append(f"<span>Claude Code</span><code>/plugin install {esc(name)}</code>")
    if "codex" in tool["plugin"]:
        lines.append(f"<span>Codex</span><code>codex plugin add {esc(name)}</code>")
    return f'<details><summary>安裝指令</summary><div class="install">{"".join(lines)}</div></details>'


def card(tool, roster):
    cfg = roster["config"]
    status = tool["status"]
    text = [tool["id"], tool["name"], KIND.get(tool.get("kind"), ""), tool.get("reason", ""), tool.get("trigger_when", ""), tool.get("notes", ""),
            *tool.get("sources", []), slot_label(roster, tool) if tool["slots"] else ""]
    title = f'<a href="{esc(tool["url"])}">{esc(tool["name"])}</a>' if tool.get("url") else esc(tool["name"])
    meta = " · ".join(x for x in [KIND.get(tool.get("kind"), ""), "、".join(AGENT[a] for a in tool.get("works_with", []))] if x)
    parts = [
        f'<article class="card st-{status}" data-id="{tool["id"]}" data-status="{status}" data-search="{esc(" ".join(text).lower())}">',
        f'<div class="card-top"><h3>{title}</h3><span class="badge st-{status}">{STATUS[status]}</span></div>',
    ]
    if meta:
        parts.append(f'<p class="card-meta">{esc(meta)}</p>')
    if tool.get("reason"):
        parts.append(f'<p class="reason"><time datetime="{tool["decided_at"]}">{tool["decided_at"]}</time>{esc(tool["reason"])}</p>')
    if tool.get("trigger_when"):
        parts.append(f'<p class="trigger">觸發條件：{esc(tool["trigger_when"])}</p>')
    if tool.get("trial_until"):
        until = tool["trial_until"]
        parts.append(f'<p class="trial">試用到 <time datetime="{until}">{until}</time>（<span class="left" data-until="{until}">到期日</span>）</p>')
    parts.append(install_lines(tool, cfg))
    if tool.get("notes"):
        parts.append(f'<details><summary>備註</summary><p>{esc(tool["notes"])}</p></details>')
    source_text = "來源：" + "、".join(tool["sources"]) if tool.get("sources") else ""
    parts.append(
        f'<div class="card-foot"><span>{esc(source_text)}</span>'
        f'<a href="https://github.com/{cfg["repo"]}/blob/HEAD/data/tools/{tool["id"]}.yaml">原始資料</a></div>'
    )
    parts.append("</article>")
    return "".join(parts)


def ordered(tools):
    return sorted(tools, key=lambda t: (ORDER[t["status"]], t["name"].lower()))


VERDICT = {"native": "內建的就夠", "tool": "建議裝", "none": "沒有好選擇", "unknown": "還沒實測"}


def answers_block(slot, roster):
    """這件工作在每個 agent 上的答案：內建的就夠、建議裝哪張卡、沒有好選擇，或還沒實測（先記內建功能是什麼）。"""
    rows = []
    for agent, a in (slot.get("answers") or {}).items():
        label = VERDICT[a["verdict"]]
        if a["verdict"] == "tool":
            label += f" {(roster['tools'].get(a['tool']) or {}).get('name', a['tool'])}"
        text = a.get("reason", "")
        if a["verdict"] == "unknown" and text:
            text = f"內建功能：{text}"
        proof = ""
        if a.get("evidence"):
            url = a["evidence"] if a["evidence"].startswith("https://") else f"https://github.com/{roster['config']['repo']}/blob/HEAD/{a['evidence']}"
            proof = f' <a href="{esc(url)}">紀錄</a>'
        rows.append(f'<li><b>{esc(AGENT.get(agent, agent))}</b><span class="verdict v-{a["verdict"]}">{esc(label)}</span>'
                    f'<span>{esc(text)}{proof}</span></li>')
    return f'<ul class="answers" aria-label="各 agent 的答案">{"".join(rows)}</ul>' if rows else ""


def slot_section(slot, tools, roster):
    answers = slot.get("answers") or {}
    search = " ".join([slot["id"], slot["name"], *(s["text"] for s in slot["scenarios"]),
                       *(a.get("reason", "") for a in answers.values())]).lower()
    scenarios = "".join(f'<li><b>{esc(s["id"])}</b><span>{esc(s["text"])}</span></li>' for s in slot["scenarios"])
    cards = "".join(card(t, roster) for t in ordered(tools))
    if not cards:
        cards = '<p class="slot-note">還沒有工具卡。</p>'
    return (
        f'<section class="slot" id="slot-{slot["id"]}" data-focus="{slot["focus"]}" data-search="{esc(search)}">'
        f'<header class="slot-head"><h3>{esc(slot["name"])}</h3>'
        f'<span class="focus f-{slot["focus"]}">{FOCUS[slot["focus"]]}</span>'
        f'<code class="slot-id">{slot["id"]}</code></header>'
        f'<ul class="scenarios">{scenarios}</ul>{answers_block(slot, roster)}<div class="cards">{cards}</div></section>'
    )


def module_section(module, roster):
    """一個模組一區：層、名稱、一句說明，底下是它的槽位。"""
    tools = roster["tools"].values()
    slots = "".join(
        slot_section(slot, [t for t in tools if slot["id"] in t["slots"]], roster)
        for slot in roster["slots"] if slot["module"] == module["id"]
    )
    names = {m["id"]: m["name"] for m in roster["modules"]}
    notes = []
    if module.get("maintainer_only"):
        notes.append("維護名冊的人才啟用")
    if module.get("requires"):
        notes.append("會帶入：" + "、".join(names[r] for r in module["requires"]))
    note = f'<p class="module-note">{esc("；".join(notes))}</p>' if notes else ""
    return (
        f'<section class="module" id="module-{module["id"]}" data-kind="{module["kind"]}">'
        f'<header class="module-head"><span class="layer">{LAYER[module["kind"]]}</span>'
        f'<h2>{esc(module["name"])}</h2><code class="slot-id">{module["id"]}</code>'
        f'<p class="module-summary">{esc(module["summary"])}</p>{note}</header>{slots}</section>'
    )


def unassigned_section(tools, roster):
    if not tools:
        return ""
    cards = "".join(card(t, roster) for t in ordered(tools))
    return (
        '<section class="slot" id="unassigned" data-search="零件庫 未分配">'
        '<header class="slot-head"><h2>零件庫與未分配</h2></header>'
        '<p class="slot-note">還沒放進槽位的工具：大型 skill 合集當零件庫，從裡面挑單一 skill 放進槽位；另外是還不確定用途的。</p>'
        f'<div class="cards">{cards}</div></section>'
    )


def highlights(roster):
    tools = roster["tools"].values()
    trials = sorted((t for t in tools if t["status"] == "trial"), key=lambda t: t["trial_until"])
    if trials:
        items = "".join(
            f'<li><time datetime="{t["trial_until"]}">{t["trial_until"]}</time>'
            f'<span class="what">{esc(t["name"])}</span>'
            f'<span class="why">{esc(slot_label(roster, t))} · <span class="left" data-until="{t["trial_until"]}">到期日</span></span></li>'
            for t in trials
        )
        trial_html = f'<ul class="list">{items}</ul>'
    else:
        trial_html = '<p class="empty">目前沒有試用中的工具。</p>'

    # 內建功能的卡（例如官方的評測指令）不是在第三方工具之間做的決定，不放進時間線
    decided = sorted(
        (t for t in tools if t.get("decided_at") and t.get("kind") != "native"),
        key=lambda t: (t["decided_at"], t["name"].lower()),
        reverse=True,
    )[:6]
    items = "".join(
        f'<li><time datetime="{t["decided_at"]}">{t["decided_at"]}</time>'
        f'<span class="what">{esc(t["name"])}<span class="badge st-{t["status"]}">{STATUS[t["status"]]}</span></span>'
        f'<span class="why">{esc(t.get("reason") or t.get("trigger_when") or "")}</span></li>'
        for t in decided
    )
    return (
        '<section class="highlights" aria-label="重點"><div class="stack">'
        f'{new_models_panel(roster["config"])}'
        f'<div class="panel"><h2>試用中</h2>{trial_html}</div>'
        f'{install_panel(roster)}{eval_panel(roster["config"])}</div>'
        f'<div class="panel"><h2>最近的決定</h2><ul class="list">{items}</ul></div></section>'
    )


def new_models_panel(cfg):
    doc_url = f"https://github.com/{cfg['repo']}/blob/HEAD/data/evals/2026-11-19-model-roles-research.md"
    return (
        '<div class="panel" id="new-models"><h2>新模型提醒</h2>'
        '<p class="panel-note">每週比對 T3 可用模型清單、Models.dev 與淘汰公告，發現新模型或舊模型消失時同步送到三個出口（只提建議、不靜默換模型；預定 2026-12-01 解凍後自動更新）：</p>'
        '<ul class="list">'
        '<li><time>出口 1</time><span class="what">看板首頁置頂「新模型」</span><span class="why">即此區塊，每次部署更新最新模型差異與建議角色。</span></li>'
        '<li><time>出口 2</time><span class="what">專案 NOW.md「等 Ryan 決定」</span><span class="why">列出新舊模型異動與建議順位，待拍板後才改分派政策。</span></li>'
        '<li><time>出口 3</time><span class="what">T3 排程任務對話</span><span class="why">發現異動即開新對話，手機同步收到通知。</span></li>'
        '</ul>'
        f'<p class="panel-note" style="margin-top:10px">設計定案見 <a href="{esc(doc_url)}">模型角色化調研與方案 B</a>。</p></div>'
    )


def install_panel(roster):
    cfg = roster["config"]
    agents_of = {}
    for agent in MARKETPLACES:
        for t in default_plugins(roster, agent):
            agents_of.setdefault(plugin_name(t), []).append(AGENT[agent])
    if not agents_of:
        return ""
    plugins = "、".join(f"{esc(name)}（{'、'.join(agents)}）" for name, agents in sorted(agents_of.items()))
    return (
        '<div class="panel"><h2>安裝預設的 plugin</h2>'
        '<p class="panel-note">先把 OmniKit 加成 marketplace，再到各工具卡展開「安裝指令」。</p>'
        '<dl class="steps">'
        f'<dt>Claude Code</dt><dd><code>/plugin marketplace add {esc(cfg["repo"])}</code></dd>'
        f'<dt>Codex</dt><dd><code>codex plugin marketplace add {esc(cfg["repo"])}</code></dd></dl>'
        f'<p class="panel-note">目前收錄：{plugins}</p></div>'
    )


def eval_panel(cfg):
    items = []
    for path in sorted((ROOT / "data" / "evals").glob("*.md"), reverse=True):
        if not path.name[:1].isdigit():  # 只列「日期-名稱.md」的評估報告，README 這類說明檔不列
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        title = next((line[2:].strip() for line in lines if line.startswith("# ")), path.stem)
        url = f"https://github.com/{cfg['repo']}/blob/HEAD/data/evals/{path.name}"
        items.append(f'<li><a href="{esc(url)}">{esc(title)}</a></li>')
    if not items:
        return ""
    return f'<div class="panel evals"><h2>評估紀錄</h2><ul class="list">{"".join(items)}</ul></div>'


def toolbar(roster):
    counts = Counter(t["status"] for t in roster["tools"].values())
    focus_counts = Counter(s["focus"] for s in roster["slots"])
    status_chips = "".join(
        f'<button type="button" class="chip st-{k}" data-value="{k}" aria-pressed="true">'
        f'<span class="dot"></span>{v}<span class="n">{counts.get(k, 0)}</span></button>'
        for k, v in STATUS.items()
    )
    focus_chips = "".join(
        f'<button type="button" class="chip f-{k}" data-value="{k}" aria-pressed="true">'
        f'<span class="dot"></span>{v}<span class="n">{focus_counts.get(k, 0)}</span></button>'
        for k, v in FOCUS.items()
    )
    return (
        '<div class="toolbar"><div class="wrap">'
        '<input id="q" class="search" type="search" placeholder="搜尋工具、理由、備註（按 / 開始）" aria-label="搜尋工具">'
        f'<div class="chips" role="group" aria-label="依狀態篩選" data-group="status">{status_chips}</div>'
        f'<div class="chips" role="group" aria-label="依槽位重點篩選" data-group="focus">{focus_chips}</div>'
        '<p class="count" id="count" aria-live="polite"></p></div></div>'
    )


def build_info():
    sha = os.environ.get("GITHUB_SHA", "")
    if not sha:
        result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=False, capture_output=True, text=True)
        sha = result.stdout.strip()
    return sha[:7], datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def page(roster):
    cfg = roster["config"]
    tools = roster["tools"].values()
    counts = Counter(t["status"] for t in tools)
    ring_counts = Counter(t.get("ring") or validate.RING_OF_STATUS.get(t["status"], "assess") for t in tools)
    ring_stats = "".join(
        f'<li><b>{ring_counts.get(rk, 0)}</b>{rv}</li>' for rk, rv in RING_LABELS.items()
    )
    stats = "".join(
        f'<li class="st-{k}"><b>{counts.get(k, 0)}</b>{v}</li>' for k, v in STATUS.items()
    )
    sections = "".join(module_section(module, roster) for module in roster["modules"])
    sections += unassigned_section([t for t in tools if not t["slots"]], roster)
    sha, built = build_info()
    repo_url = f"https://github.com/{cfg['repo']}"
    css = (SITE_SRC / "style.css").read_text(encoding="utf-8")
    js = (SITE_SRC / "app.js").read_text(encoding="utf-8")
    return f"""<!doctype html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(cfg["title"])}</title>
<meta name="description" content="{esc(cfg["tagline"])}">
<link rel="icon" href="{FAVICON}">
<style>
{css}</style>
</head>
<body>
<header class="masthead"><div class="wrap">
<h1>{esc(cfg["title"])}</h1>
<p class="tagline">{esc(cfg["tagline"])}</p>
<ul class="stats"><li><b>{len(roster["modules"])}</b>個模組</li><li><b>{len(roster["slots"])}</b>個槽位</li><li><b>{len(tools)}</b>張工具卡</li>{ring_stats}</ul>
<ul class="stats" style="margin-top:8px">{stats}</ul>
<p class="meta">由 <a href="{repo_url}">{esc(cfg["repo"])}</a> 的名冊自動產生 · 更新於 {built}{f"（{sha}）" if sha else ""}</p>
</div></header>
<main>
<div class="wrap">{highlights(roster)}</div>
{toolbar(roster)}
<div class="wrap">{sections}<p class="empty-state" id="empty" hidden>沒有符合的工具。換個關鍵字，或把上面的篩選打開。</p></div>
</main>
<footer><div class="wrap">
<p>每個槽位只留一個預設；新工具用真實情境評估，換或不換都把理由寫回名冊。</p>
{'<p>想知道 OmniKit 每個部分在做什麼：打開<a href="map.html">互動架構地圖</a>。</p>' if MAP.exists() else ''}
<p>想用同一套方法管理自己的設定：fork <a href="{repo_url}">{esc(cfg["repo"])}</a>，換掉 data/ 裡的資料即可。</p>
</div></footer>
<script>
{js}</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="產生 marketplace 清單與槽位看板")
    parser.add_argument("--site", type=Path, default=ROOT / "_site", help="看板輸出目錄，預設 _site/")
    parser.add_argument("--marketplace-only", action="store_true", help="只產生 marketplace 清單")
    parser.add_argument("--check", action="store_true", help="只檢查 marketplace 清單是不是最新")
    args = parser.parse_args()

    errors, roster = validate.check(ROOT / "data")
    if errors:
        print(f"名冊驗證失敗，共 {len(errors)} 個問題，不產生：")
        for e in errors:
            print(f"- {e}")
        return 1

    outputs = {agent: dump(doc) for agent, doc in marketplaces(roster).items()}
    if args.check:
        stale = [
            validate.show(path) for agent, path in MARKETPLACES.items()
            if not path.exists() or path.read_text(encoding="utf-8") != outputs[agent]
        ]
        if stale:
            print("marketplace 清單不是最新，請執行 uv run engine/scripts/build.py：" + "、".join(stale))
            return 1
        print("marketplace 清單是最新的。")
        return 0

    for agent, path in MARKETPLACES.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(outputs[agent], encoding="utf-8", newline="\n")
    summary = "、".join(f"{AGENT[a]} {len(json.loads(outputs[a])['plugins'])} 個" for a in MARKETPLACES)
    print(f"已產生 marketplace 清單：{summary} plugin。")

    if not args.marketplace_only:
        args.site.mkdir(parents=True, exist_ok=True)
        (args.site / "index.html").write_text(page(roster), encoding="utf-8", newline="\n")
        # Pages 不必用 Jekyll 處理
        (args.site / ".nojekyll").write_text("", encoding="utf-8")
        print(f"已產生看板：{validate.show(args.site / 'index.html')}")
        if MAP.exists():
            shutil.copyfile(MAP, args.site / "map.html")
            print(f"已複製架構地圖：{validate.show(args.site / 'map.html')}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
