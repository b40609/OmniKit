---
name: omnikit-watch
description: 收藏巡檢：把 OmniKeep 新收錄或指定 GitHub 專案，對照你的專案給處置建議。
argument-hint: "[--since-last | --days 7 | --batch-auto | <github-url-or-owner/repo> [專案名]]"
disable-model-invocation: true
---

# /omnikit-watch：外部競品與 OmniKeep 收錄意圖對齊巡檢

> 通用設計：任何安裝 OmniKit＋OmniKeep 的使用者皆可開箱使用。腳本自動掃描 `~/.omnikit/status/*/NOW.md`（與 `~/.omnikit/local-status/*/NOW.md`）動態合成 `watch_persona`（各專案未完路徑、不滿意待改、進行中卡點、待決事項與定了不做），亦可透過 `~/.omnikit/watch.yaml` 自訂專案與 DB 路徑。

## 觸發方式（純手動斜線入口，零開局常駐描述開銷）

- **斜線指令**：`/omnikit-watch`（Claude Code、Antigravity）或 `$omnikit-watch`（Codex），支援 `--days 7`、`--batch-auto`（無人值守排程用）或 `<github-url> [專案名]`。
- **顯式委派／選單**：排程提示詞或使用者直接點名呼叫本技能時由代理讀取 `SKILL.md` 執行。

## 執行步驟

### 1. 跑確定性前置引擎（唯讀、零靜默隱藏）

腳本位置：`engine/scripts/competitor_watch.py`（核心漏斗 `engine/scripts/competitor_watch.py::build_scan_packet`；非 OmniKit 目錄先從 `~/.omnikit/config.json` 讀 `repo` 路徑）。

- **增量巡檢（手動預設，先不推水位線）**：
  ```
  uv run <OmniKit>/engine/scripts/competitor_watch.py scan --since-last --no-gh
  ```
  - 固定回看 N 天改用 `--days 7`（若已有較舊的增量游標且期間尚有未交付項目，固定回看不會推進共用游標，須改用 `--since-last` 續讀）；無人值守排程加 `--batch-auto --mark-seen`（單段直出 Stage 1 清單＋Top 3 雙軌深挖，僅在輸出成功後推進本批水位線與同時間戳已交付 ID；若 `has_more` 為真表示尚有剩餘筆數，須續跑 `--since-last`）。
- **單一專案即時對決**（參數含 GitHub URL 或 `owner/repo`）：
  ```
  uv run <OmniKit>/engine/scripts/competitor_watch.py target "<url-or-owner/repo>" --project "<可選專案名>" --note "<使用者提問>"
  ```

單一目標用 `target` 後直接回答指定問題，核對一手來源與適用限制。問是否採用時沿用下方雙軌判準。不掃收藏、不等選號、不推進水位線。以下兩階段只適用於批次巡檢。

### 2. Stage 1：全量對焦看板（手動批次才停下確認）

1. 實讀 `watch_persona` 與本次 `Stage 1：全量收錄對焦清單` 的**每一筆**（含低訊號項、合集影片展開之 `sub_tools`、以及留言附帶的 `followup_urls`），禁止只看單行標題就替使用者判死刑。
2. 輸出一張精簡編號表：`編號 | ID | 真正講什麼（方法／工具一句話） | 備註或關注角度 | AI 猜你想看的角度與對應專案`。
3. 手動批次尚未指定要深挖哪些項目時才問：
   > 「這批共 N 筆，我建議優先深挖 #A（看 XX 方法）、#B（拆 YY 源碼）……。請回編號＋想看的角度（例：`3 看分類接續、7 只看 modern-web-guidance`），或回『照建議』直接開挖。」
4. **Stage 1 嚴禁推進水位線（不可加 `--mark-seen`）**。

### 3. Stage 2：精準雙軌深挖（方法解構與工具判定分離，禁敷衍）

針對使用者點選（或 `--batch-auto` 建議）的每一筆，**必須同時完成兩軌，缺一不可**：

1. **軌 A：方法與解決方案解構（必寫，禁止跳過）**：
   - 若該筆附有 `followup_urls`（作者留言長文、技術部落格、Gist），**必須追讀一手原文**，禁止只轉述短影音或二手摘要。
   - 清楚拆解：**解決什麼痛點 -> 核心機制與步驟 -> 原作者實測踩坑與關鍵取捨 -> 就算不裝這套工具，方法能怎麼借鏡進我方哪個專案（附 `file:line`）**。
2. **軌 B：工具／規格判定（一手源碼＋四要素）**：
   - 以 `gh api` 核對實測星數、授權（G1）、供應鏈（G2）、最新 release、最後 push 與查證日期；檢視關鍵原始碼並對照我方專案實際檔案（`file:line`）。
   - **至少 1 條反例／適用邊界**（含 Windows 環境實況或為何現任較好，嚴禁迎合）。
   - **可檢驗的改判條件**：寫明未來出現什麼客觀事實才重審。
   - **五選一處置**（必擇一，禁留 `pending`）：`adopt_or_integrate`、`steal_pattern`、`replace_or_retire`、`watch_with_trigger`、`dismiss_with_evidence`。
3. **手動批次結案後才推進水位線（用 Stage 1 的 `max_item_updated_at` 與完整 `--mark-seen-ids`，不吃掉互動期間的新收錄）**：確認分析已完整交付使用者後，直接執行 Stage 1 附帶的精確推進指令（必帶原批同時間戳 ID 清單，清單過長時可改 `--mark-seen-ids-file <檔>`）：
   ```
   uv run <OmniKit>/engine/scripts/competitor_watch.py scan --since-last --mark-seen-at "<Stage 1 max_item_updated_at>" --mark-seen-ids "<id1,id2,...>" --no-gh
   ```

### 4. 重大改向升級規則

若結論涉及推翻某專案核心架構或入口設計，只提出建議與風險，**不直接改碼**，改觸發 OmniKit 兩階段防迎合盲審（開在 `No project` 隔離記憶）與跨家對等審查。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| 找不到 `omnikeep.db` | 請使用者以 `--db`、環境變數 `OMNIKEEP_DB` 或 `~/.omnikit/watch.yaml` 指定路徑 |
| `gh api` 限流或未登入 | 加上 `--no-gh` 完成 Stage 1，並註明一手星數「待驗證」 |
| `followup_urls` 遇 403／反爬 | 改用 `web-unblock` 或搜尋官方原文，失敗則誠實標明僅讀到社群轉錄 |
| SQLite 資料庫暫時鎖定 | 稍候重試一次（上限 2 次），仍失敗即停下回報不強制解鎖 |
