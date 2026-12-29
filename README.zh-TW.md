<div align="center">

[English](README.md) | **繁體中文**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/hero-dark.svg">
  <img alt="OmniKit：Coding agent 的共用設定層。安全底線、技能、MCP 與護欄寫一次，同步到 Claude Code、Codex 與 Antigravity。" src=".github/assets/hero-light.svg">
</picture>

<br>

[![檢查](https://github.com/b40609/OmniKit/actions/workflows/validate.yml/badge.svg)](https://github.com/b40609/OmniKit/actions/workflows/validate.yml)
[![授權 MIT](https://img.shields.io/badge/%E6%8E%88%E6%AC%8A-MIT-2456d6)](LICENSE)
[![平台 Windows 11](https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-Windows%2011-26251e)](docs/install.md#疑難排解)
[![支援 Claude Code、Codex、Antigravity](https://img.shields.io/badge/agent-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20Antigravity-2456d6)](#一份設定三個-agent)

[快速開始](#快速開始) · [裝好之後](#裝好之後) · [功能](#功能) · [文件](#文件) · [常見問題](#常見問題) · [線上槽位看板](https://b40609.github.io/OmniKit/)

</div>

## 先看哪些工具值得留

不用先安裝 OmniKit。在含這支腳本的原始碼目錄用 [uv](https://docs.astral.sh/uv/) 執行。v1.0.0 尚未包含此入口，uv 首次可能下載相依套件。

```powershell
uv run engine/scripts/tool_check.py --agent codex
```

換成 `--agent claude --slot browser` 看同一用途的不同結果。[瀏覽器實測](data/evals/2026-11-04-browser-u1.md)中，Claude 桌面版用內建瀏覽器就拿到 4/4。Codex 非互動模式下，Chrome DevTools MCP 用預設權限是 0/4，額外授權後才達 4/4。健檢不會改動權限。

預設逐筆列出同名 Skill 所在的標準目錄。加 `--include-mcp` 才串流掃描 MCP 伺服器鍵名，跳過設定值，僅提示命令欄位的位置。同名工具身分仍待核對。健檢不讀對話、不執行受測工具，也不自動更新。[每週比對工具建議](docs/usage.md#每週比對工具建議)

<br>

同時用 Claude Code、Codex 與 Antigravity，同一套規矩就得寫三遍：哪些事要先問、金鑰不能碰、改完沒真跑實測就說「好了」結果一開就爆。plugin、skill、MCP 每週都有新的，裝到後來也說不清哪個真的有用、吃了多少開場 Context。

OmniKit 把這些收成一套**精實常駐規則（~5 KB）＋ 跨三家確定性護欄 ＋ 跨對話記憶與三頁按需控制台**，一次同步到三個 agent。目前專注支援 **Windows 11**：不蓋掉你原本的規則，免建 GitHub 帳號就能用本機 `NOW.md` 專案狀態板與跨對話記憶，不想用了一行指令乾淨還原。

## 快速開始

> **完整安裝前請先確認版本**
>
> v1.0.0 安裝時可能在使用者未明確同意的情況下，記錄 Chrome DevTools MCP 的免問核准。只想看推薦可直接執行上方健檢。完整安裝建議等到含[同意紀錄修正](https://github.com/b40609/OmniKit/pull/132)的版本發布後再進行。

**需要：** Windows 11、[Git](https://git-scm.com/download/win)，以及 Claude Code、Codex、Antigravity 至少一個（裝 [Node.js LTS](https://nodejs.org/) 可啟用瀏覽器自動實測 MCP；沒裝也能先用規則、技能與控制面板）。**不需要 GitHub 帳號。**

最省事的做法是直接跟 Claude Code、Codex 或 Antigravity 說：

```text
幫我安裝 OmniKit：https://github.com/b40609/OmniKit
```

> **給 agent：** 照[安裝說明](docs/install.md#直接安裝不用-fork不用-github-帳號)執行 `install.ps1`（若本機已有舊 OmniKit 目錄，先 `git fetch --tags --force` 並 `git checkout <最新 tag>` 再執行，勿沿用過期副本）。裝完可按需開啟本機控制台（`http://127.0.0.1:3780/`，含環境設定、健康診斷、記憶瀏覽三頁），或讀 `engine/skills/omnikit-setup/SKILL.md` 在對話內完成個人化設定。

想自己來，在 PowerShell 跑（預設鎖定最新穩定發行 tag，不受開發分支變動影響；也可加上 `-Tag <版本>` 指定版本）：

```powershell
git clone https://github.com/b40609/OmniKit.git "$env:USERPROFILE\OmniKit"
cd "$env:USERPROFILE\OmniKit"
powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -WhatIf   # 只列出會改哪裡，什麼都不寫
powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1
```

裝完預設只啟用精實核心（常駐規則壓在 ~5 KB 預算棘輪內、跨三家兩級確定性護欄、跨對話記憶預設層與高頻按需 skill），不常駐、不開機自啟。需要檢視狀態或調整模式時，隨時可打開**本機控制台**（`http://127.0.0.1:3780/`：環境設定、健康診斷、記憶瀏覽三頁），或在對話輸入 `/ok 設定` 建立個人 profile。

| 你在意的 | OmniKit 怎麼做 |
|---|---|
| 原本的設定會不會被蓋掉 | 規則只加一段受管區塊，第一次接上先備份；若你外部手動改過受管區塊，背景同步自動保留不覆寫 |
| 裝了什麼、吃多少額度看得到嗎 | 常駐規則與自動觸發 skill 描述受 ~5 KB 位元組預算棘輪與 `doctor.py` 開局審計把關；`-WhatIf` 預覽零寫入副作用 |
| AI 老是只跑假測試就說完工怎麼辦 | 內建防假完工護欄（`done_check` 預設記錄、可在控制台切換擋下 `.skip` 假綠燈與無實測宣稱）＋ `/ok 驗收` 真機瀏覽器驗收 |
| 不想用了怎麼辦 | `engine\scripts\uninstall.ps1` 停止面板並只拿掉 OmniKit 加的東西，備份放回原位 |

之後要更新到新發行版：`git fetch --tags --force; git checkout <版本>`，再跑 `install.ps1 -Tag <版本> -WhatIf` 預覽、`install.ps1 -Tag <版本>` 套用。fork 一份自己維護與每一處改動的完整清單，見[安裝說明](docs/install.md)。

## 裝好之後

**只要記這 4 個**（Codex 把 `/` 換成 `$`）：

| 你想做的 | 在對話輸入 |
|---|---|
| 不知道用哪個、看全部功能 | `/omnikit`（簡寫 `/ok`，兩個一樣） |
| 卡關或大題目，想做到業界頂尖 | `/ambitious <題目>`（`/ambitious audit` 替專案體檢、`/ambitious sweep <目錄>` 瘦身） |
| 做完了，先真機驗收再說完工 | `/ok 驗收` |
| 對話太長要換新對話，或接手別人的進度 | `/ok 交接` |

其他都在背景自動跑，不用打指令：安全底線、擋讀 `.env` 與 `--no-verify` 的護欄、完工宣稱檢查、開新對話提醒、跨對話記憶，以及你說「驗收」「調研」「派子任務」等話時自動觸發的 6 個 skill。

安裝完成會自動開啟本機控制面板（隨時可在對話打 `/ok 面板` 或執行 `uv run ~/.omnikit/current/scripts/cockpit.py open` 叫出來，預設按需啟動不常駐吃資源），並在對話裡提供 `/omnikit`（簡寫 `/ok`）總入口：

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/session-dark.svg">
  <img alt="示意：輸入 /omnikit（簡寫 /ok）列出驗收、交接、破局、體檢、面板等常用功能；要 agent 讀 .env 或跳過驗證時，OmniKit 護欄直接擋下。" src=".github/assets/session-light.svg">
</picture>

## 功能

<table>
<tr>
<td width="50%" valign="top">

### 按需三頁控制台與跨對話記憶

預設按需啟動、不常駐、不開機自啟：瀏覽器三頁集中管理「環境設定」（規則版本、完工回執模式）、「健康診斷」（一鍵對帳三家設定與記憶來回測試）與「記憶瀏覽」（看、搜、忘掉與標記取代決策／踩坑／收尾摘要，並顯示上一場實際開場注入）。

</td>
<td width="50%" valign="top">

### 防假完工護欄與 `/ok 驗收`

根治「AI 寫一堆 Mock 單測全綠就宣稱完工，真人一打開就白屏報錯」：`done_check` 追蹤偷加 `.skip` 的假綠燈與無實測證據的完工宣稱（預設記錄模式，控制台可隨時切換擋下或關閉）；搭配 `/ok 驗收`（`omnikit-verify`）自動掃描斷頭引用、真開服務與桌機／手機寬度瀏覽器確認 0 錯誤。

</td>
</tr>
<tr>
<td valign="top">

### 零帳號本機 `NOW.md` 專案狀態板

不用先去開 GitHub 私人 repo：安裝即自動在 `~/.omnikit/status` 建立本機 Git 狀態庫，以 6 KB 上限的精實 `NOW.md` 記錄每個專案的完工進度、現行結論、不滿意待改與下一步，搭配 `/ok 交接` 跨對話無縫接棒；日後想跨機同步再綁遠端即可。

</td>
<td valign="top">

### 一份設定，三個 agent（直讀 T3 實例）

規則、skills、MCP 與護欄寫一次，同步到 Claude Code、Codex 與 Antigravity（純單家或單一帳號環境零設定開箱即用；多帳號直讀 T3 Code 目前啟用的實例與快取額度，支援最多 3 輪異家審查與按需模型榜單修改建議）。

</td>
</tr>
<tr>
<td valign="top">

### 安全底線與跨三家確定性護欄

刪檔、`git push -f`、對外發送、付款之前先問你；金鑰不讀、不印、不寫死（需 API Key 的工具只讀環境變數，絕不明文落盤）。Claude Code、Codex 與 Antigravity 三家皆掛載兩級確定性護欄 hook：硬擋偷讀 `.env` 等機密檔與 `--no-verify`，並對 9 類破壞性指令要求使用者確認。

</td>
<td valign="top">

### 36 張實測工具名冊與 ~5 KB 預算棘輪

公開名冊只收實測定案的精選工具卡（目前 36 張，分在 26 個槽位；待評草稿與歷史評測產物移至私有實驗庫），附信任徽章與選用理由，線上可看[槽位看板](https://b40609.github.io/OmniKit/)。常駐規則壓在 ~5 KB 位元組預算棘輪內，超過即擋 CI，確保開場 Context 永遠精實。

</td>
</tr>
</table>

## 文件

| 文件 | 內容 |
|---|---|
| [安裝說明](docs/install.md) | 直接安裝、fork 自己維護、只裝預設 plugin、安裝會改動哪些地方、標準安裝與開發模式（`-Dev`）、移除 |
| [使用指南](docs/usage.md) | 真人只要記的 4 個入口、確認接上了、安裝前後差在哪、建立 profile、`/omnikit`（`/ok`）總入口、評估新工具、診斷 |
| [子任務分派](docs/dispatch.md) | 每一級用什麼模型、設定自己的帳號、選配模型 Fable 5.2、委派紀錄 |
| [運作方式](docs/architecture.md) | 設計原則、資料怎麼流、無帳本對帳、互動架構地圖、目錄結構 |
| [維護名冊](docs/maintainer.md) | 槽位看板、新增一種業務、改名冊、更新門面圖、跟上原作者的更新 |
| [三家內建功能對照](docs/cli-features.md) | Claude Code、Codex、Antigravity 內建指令一覽 |
| [新電腦起步清單](docs/starter.md) | 新電腦該裝哪些東西 |

## 常見問題

<details>
<summary><b>會不會蓋掉我原本的設定？</b></summary>

不會直接蓋掉。`~/.claude/CLAUDE.md`、`~/.gemini/AGENTS.md` 與 `~/.gemini/GEMINI.md` 只加一段受管區塊，原本的內容留在區塊外；`~/.codex/AGENTS.md` 第一次接上時會先備份；MCP 與權限都是合併寫入，同名但不是 OmniKit 的 skill 也不碰。只有加上 `-Fresh` 才會移除 CLAUDE.md 的其他內容，而且也會先備份。完整清單見[安裝會改動哪些地方](docs/install.md#安裝會改動哪些地方)。

</details>

<details>
<summary><b>我沒有 Fable 5.2，也沒有 Gemini，能用嗎？</b></summary>

可以。分派政策只會派給你方案裡有的模型：只有 Claude 時，各級用 Opus（effort medium 到 xhigh）與 Sonnet，跨家審查自動跳過，不會同一個模型自己審自己。方案有 Fable 5.2 的，在 profile 的 `dispatch.md` 寫一行 `opt_in_classes: [claude-fable]` 才會啟用。見[子任務分派](docs/dispatch.md)。

</details>

<details>
<summary><b>裝好了，要去哪裡調整設定或開關工具？</b></summary>

隨時可在對話輸入 `/ok 面板`，或在任意資料夾執行 `uv run ~/.omnikit/current/scripts/cockpit.py open` 按需開啟本機控制台（`http://127.0.0.1:3780/`，檢視環境設定、健康診斷與跨對話記憶）；建立或調整個人 profile 可輸入 `/ok 設定`，啟停工具可執行 `uv run engine/scripts/kit.py toggle <工具代號> --tier resident|disabled`。改完後新開的 Agent 對話即生效。

</details>

<details>
<summary><b>支援 macOS 或 Linux 嗎？</b></summary>

OmniKit v1.0 目前專注支援 **Windows 11**（PowerShell 5.1 或 7）。[只裝預設的 plugin](docs/install.md#只想裝預設的-plugin) 不受作業系統限制。

</details>

更多問題見[安裝說明的疑難排解](docs/install.md#疑難排解)與[使用指南的常見問題](docs/usage.md#常見問題)。遇到問題請開 [Issue](https://github.com/b40609/OmniKit/issues)。

## 致謝與授權

OmniKit 建立在 [uv](https://github.com/astral-sh/uv)、[gitleaks](https://github.com/gitleaks/gitleaks)、[GitHub CLI](https://github.com/cli/cli) 與 [Floorplan](https://github.com/haydenschmitty/floorplan) 之上；門面圖的字體是 [Geist](https://github.com/vercel/geist-font) 與 [Noto Sans TC](https://github.com/notofonts/noto-cjk)（SIL OFL）。以 [MIT](LICENSE) 授權釋出。
