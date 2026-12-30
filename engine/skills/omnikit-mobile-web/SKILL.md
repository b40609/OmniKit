---
name: omnikit-mobile-web
description: 改前端（CSS、Vue、React、HTML）、手機版網頁、獨立 PWA 或包成桌面 App 的 WebApp（Tauri、Electron、WebView2）時必讀的工程底線與交付前 WebKit 行動端巡檢規範。非前端工作不觸發。Mobile Safari/WebKit and WebApp engineering baseline.
---

# 行動端與 WebApp 工程底線

## 動工前先核對設計

先讀專案規則、`DESIGN.md` 或已定案規格。小修及已有明確定案的工作直接沿用，不重問。新設計或改版仍需選擇時，先做 2–3 版靜態 HTML，透過下方畫廊供使用者挑選或混搭，再依定案改產品程式碼。記下選項、版本與 `decision.decided_at`，動工前及交付前重讀原決定，遇改選立即停下。

## 交付證據

- 對照定案核對主色色碼、字型與字級、間距基準、圓角半徑、陰影或外框數值，不符即修。外部參考只取參數，不複製品牌或受保護資產。
- 在桌機與手機（390×844）實際點擊主按鈕，核對回饋、捲動、鍵盤與彈窗遮擋。逐張檢查同版關鍵狀態截圖有無裁切或溢位，附尺寸、瀏覽器及檔案路徑。仍須跑下方 WebKit 巡檢。
- 核對交付頁可從正常入口到達，附實際執行版本的 commit SHA、服務埠與新版是否已生效。未部署或未驗項逐項註明。

## 版面與觸控底線

- **高度**：不用 `100vh`，改 `100dvh` 或外層殼 `fixed inset-0`。不用 `background-attachment: fixed`。
- **渲染與捲動效能**：捲動卡片不掛 `content-visibility: auto`；觸控裝置（`@media (hover: none)`）不在大量圖卡上掛 CSS `filter` 動畫。
- **全頁垂直捲動區**：帶 `overscroll-behavior: contain; touch-action: pan-y; -webkit-overflow-scrolling: touch`。
- **觸控手勢**：`@touchstart` 一律 `.passive`（JS 用 `{ passive: true }`）；水平滑動手勢要 `dx >= 12px` 且 `|dx| > |dy| * 1.5` 才攔截。
- **防止 iOS 自動放大**：手機（`< 768px`）的輸入框字級在 `@layer` 之外強制 `>= 16px`，避免 `.text-sm` 之類蓋掉後 iOS 自動放大。
- **iOS 獨立 PWA 狀態列**：不用 `black-translucent`；頂部統一吃 `--safe-top`，在 `@supports (-webkit-touch-callout: none)` 加 `@media (display-mode: standalone)` 裡補純色緩衝，避開 iOS 26／27 的系統漸層模糊帶。

## 互動保護

關鍵資訊不可只靠 hover。成功提示不放操作，關鍵失敗用可關閉的警示。表單彈窗或抽屜不可點遮罩直接關閉。可撤銷操作不重複確認，高風險操作遵守確認規則，按鈕寫明具體動作。

## 交付前驗證與確定性工具

- **行動端實機／WebKit 巡檢**：交付前跑真的 Playwright `webkit` 行動端巡檢（例如 `playwright-cli --browser=webkit --device="iPhone 15"`），確認三項指標：
  1. 橫向溢位 = 0
  2. 捲動往前不鎖死
  3. 輸入框字級 `>= 16px`
  沒跑就照安全底線〈誠實回報〉寫明沒跑。
- **確定性檢查優先**：能寫成規則的用確定性工具擋（stylelint 禁用值、ast-grep 規則、axe-core 開 `wcag22aa` 並補 44×44px 觸控目標檢查），不要只靠文字提醒；工具卡在 `data/tools/`，槽位 `static-guardrails`、`mobile-web-verify`。
- **現代 Web 標準互補（按需）**：寫新互動元件（`<dialog>`、Popover、CSS、表單、無障礙、PWA）或重構舊前端時，可按需執行 `npx modern-web-guidance@1.0.2 legacy-scan .` 或 `search "<主題>"`（需 Node >= 22，`data/tools/modern-web-guidance.yaml`）查 Chrome／Edge／Firefox／MDN 官方最新寫法，再套用本檔 WebKit 行動端底線。
- **實測導向效能工程與自動化閘門（按需）**：進行首屏減重、切頁零閃白、動畫幀率、SWR／HTTP 快取優化，或落地自動化效能回歸閘門（`perf:gate`）時，先讀 [references/perf-engineering.md](references/perf-engineering.md)。

## 待挑選多版樣品與靜態交付物（Cockpit 預覽畫廊）

- **禁止自開臨時 HTTP 伺服器**：產出多版 UI 改版樣品、前後對比頁或靜態 HTML 報告供使用者挑選時，直接輸出到專案內 `.omnikit/previews/<pack>/` 或 `outputs/<pack>/`（每版一子資料夾內含 `index.html`，或平鋪 HTML），不要另起臨時埠或手寫啟動腳本。
- **CLI 閉環**（透過 `"$HOME/.omnikit/current/scripts/cockpit.py"` 執行；`uv` 不在 PATH 時用 `%LOCALAPPDATA%\Programs\uv\uv.exe`）：
  1. 掃描產出清單：`uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" preview init "<pack 目錄>" --title "<標題>" --viewport phone|desktop [--baseline <基準版 id>] [--allow-google-fonts]`
  2. 確認掛載狀態：`uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" preview list --pending`
  3. 同步等使用者在 Cockpit 拍板：`uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" preview wait <project> <pack> --json`（收到拍板印 JSON 退出 0，逾時退出 124）；事後讀取用 `preview decision <project> <pack> --json`。
  4. 僅在允許結案且已驗收時標記結案，整頓暫停期間禁止自動結案：`uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" preview resolve <project> <pack> --expected-decided-at "<decided_at>"`（必填處理前讀到的 `decision.decided_at`，可另加 `--expected-rev <rev>`；若因使用者改選遭拒，立即停下重讀最新決策，不得改帶新時間戳強行結案）；重產新版再挑則重跑 `preview init` 或 `preview reopen <project> <pack>`。
- **沙盒與離線邊界**：Cockpit 單埠 `:3780` 以 `CSP: sandbox`（無 `allow-same-origin`、`connect-src 'none'`）託管預覽，預設純離線零外連；同包相對路徑 JS／CSS／圖片／SVG 皆正常載入，僅在樣品確實需載入 Google Fonts 時才加 `--allow-google-fonts`。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| `playwright-cli` 或 WebKit 瀏覽器未安裝 | 改用專案內 Playwright Python／Node 腳本驗證，若仍缺 WebKit 引擎於完工回執誠實標註未驗項 |
| 本機 Node < 22 導致 `modern-web-guidance` 無法執行 | 直接改查 MDN 與本檔行動端底線，不強升全域 Node 版本 |
| `preview list` 看不到剛建立的預覽包 | 用 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" register --name <名稱> --path <專案目錄>` 登記本機路徑（寫入 `~/.omnikit/cockpit/config.json`）；放在 `outputs/<pack>/` 的目錄須先跑 `preview init` 產生 `omnikit.preview.json` 才會收錄 |
