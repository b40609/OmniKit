---
name: omnikit-verify
description: 防假完工真機驗收：在宣告完成前抓出假綠燈（.skip、吞錯）、斷頭引用，並用無 Mock 真實執行與真瀏覽器（桌機＋手機寬度、0 console/network 錯誤）走完使用者旅程。使用者說「驗收」「真機測試」「防假完工」「檢查有沒有壞」或打 /ok 驗收 時使用；純討論不觸發，單獨驗收不修改專案。Verifies real end-to-end user journeys and blocks fake-green completion.
---

# 防假完工真機驗收（omnikit-verify）

為什麼要有這步：AI 寫完程式最常犯的錯是「只跑離線假資料單測全綠就說做好了，使用者一打開畫面或一跑安裝就壞」。

下面的腳本路徑在 `~/.omnikit/current/engine/scripts`（開發環境可用 repo 的 `engine/scripts`）；`uv` 不在 PATH 時用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

使用者只要求驗收時，唯讀檢查並回報結果，不改程式或測試。執行專案指令用 `fs_guard run`，有寫入風險的流程在隔離副本執行。出現未允許的變動立即停止並回報。

## 決策驗收（有 ACCEPTANCE.json 或交接指定清單時）

依[操作範例](references/acceptance.md)先核對交接原件。無提示首用只給目標，保留找不到、耗時及中斷。另由知情複核者對照定案與附件。手機自動化、真人首用、規格複核各自判定，不互相代替。遵守現有派工及資料授權。缺真人或外部來源時只報已測範圍。

交付前跑 `acceptance.py observe` 取得實測，再跑 `acceptance.py verify --baseline <交接指紋> --probe <已核對程式> --report proof.json`。附版本、決策編號、觀察值及未驗項。失敗不得宣稱通過。僅驗部分必列 `--only`。明確糾正用 `papercut.py log --correction-out` 建題，修正前後獨立重跑才結案。回執提醒不代替驗收。

verify 成功限本次案例。交接指定的私有清單同樣適用。聲稱全案正式可用前，依範例另跑 `acceptance.py release`。列出實際部署版本、正式來源、使用者端結果和缺口。只有隔離測試、HTTP 成功、部分操作或已部署時，分別回報這些事實，保留未驗決策。未取得正式觀察授權時不得送單或修改資料。

## 驗收四步（依序執行，不能跳步）

### 1. 機械掃雷（抓假綠燈作弊與斷頭引用）
對目前專案執行確定性稽核腳本：
```powershell
uv run ~/.omnikit/current/engine/scripts/wiring_audit.py --project "<目前專案絕對路徑>"
```
- `--selftest` 單獨執行掃描器自測。和專案稽核參數併用時會回傳 2。
- 用 `--project <路徑> --json` 核對 `scanned_files` 與 `scanned_by_extension`。衝突檢查掃工作樹中的 JS／TS（含模組與 JSX／TSX）、Python、PowerShell、Shell、Vue、Svelte、HTML、CSS、JSON 與 YAML。零檔、讀取失敗、缺目標或查到異常回傳 1。警告另列於 `warnings`。連結只列警告。`build`、`dist`、`target` 與 `.pytest_cache` 只掃 Git 已追蹤的檔案。
- Git 模式檢查差異新增行及未追蹤的測試檔和 GitHub workflow，辨識無條件 skip、獨佔測試及 CI 吞錯。非 Git 目錄仍能查衝突與根目錄 package.json 直接引用的腳本。`--staged` 只縮限 Git 差異；要強制檢查 Python 考卷斷言，加 `--check-tests`。發現異常時附重現方式與證據。任務包含修復時才動手，修後重新驗證，不放寬測試。
- 印出「淨刪 N 個測試定義或斷言」警告（不影響結束碼）時，逐檔確認是不是重構誤刪；確定是正當退役，就在 commit 訊息寫 `tests-removed: <理由>`（還沒 commit 時設環境變數 `OMNIKIT_TESTS_REMOVED=<理由>`）。

### 2. 真實無 Mock 啟動（Walking Skeleton）
- 空 catch／except、動態腳本路徑與 Mock 回應須透過失敗情境和實際執行核對。OmniKit 無塵室要驗證瀏覽器時單獨使用 `--require-browser`，並確認 JSON 的 `browser_verified` 為 true。
- **後端／API／CLI／安裝腳本**：在真實環境（或乾淨暫存目錄，不用 `-WhatIf` 乾跑代替）實際啟動服務或執行完整指令，確認結束碼為 0、健康檢查回應正常、無未捕獲例外。
- **刪舊功能時**：搜尋全專案文件、設定檔與 UI 是否還殘留舊名稱、舊參數或舊連結。

### 3. 前端與畫面真瀏覽器巡檢（有網頁／UI 時必跑）
使用已掛載的瀏覽器工具（如 `chrome_devtools` MCP 或 Playwright）實際打開剛啟動的本機網址，逐一確認：
1. **零隱藏報錯**：Console `error` 數量 = 0、Network 回應 `>= 400` 數量 = 0。
2. **真的點過一次核心流程**：以「第一次打開的新用戶」視角完成主要操作（不只看首頁 HTML 字串存在）。
3. **手機寬度不破版**：切到行動端寬度（如 `390x844` iPhone 15），確認橫向溢位 = 0、捲動正常、輸入框字級 `>= 16px`。

### 4. 獨立挑刺與附上完工回執
- 若環境支援子代理且屬於大改動，派一個**沒看過剛才寫碼過程的唯讀子代理**，只拿 `README.md` 與啟動好的畫面走一遍前 3 分鐘流程挑錯。
- 僅於**宣告完工／合併／發版**時於對話回覆貼 **3 行精簡驗證**（禁 5 欄 Markdown 大表；詳細清單與長報告改寫入檔案附連結，網址與路徑不包反引號；純討論或中間推進免貼）：

```markdown
- 已驗：<驗證層級與實際執行指令／觀察>
- 結果：<關鍵實際輸出與通過數>
- 未驗：<未驗範圍；沒有就寫「無」>
```
- 若專案啟用 `done_check.py` 強制攔截（`OMNIKIT_DONE_CHECK=block`）：有正式交付檔時，將標準回執表（表頭含「驗證層級」與「證據位置」＋「沒驗的範圍：」）寫於交付檔內並於對話附 `.done` 路徑，對話仍維持 3 行精簡驗證；若無 `.done` 交付檔，則直接提供 `done_check.py` 可解析之標準完工回執（維持既有主判定，避免觸發 `no-receipt`）。
- 主線對話收尾時，於末行附上精簡 **1 行進度座標**（`進度 M/N（<階段摘要>）｜下一步：【agent｜使用者】<唯一優先下一步>`），確保在手機與桌機一屏內看清全局進度。

## 前後端契約對帳（按需）

涉及前後端 API 串接、修改或恢復舊介面、SWR／ETag 304／指紋快取防吞告警，或核對門檻／指標與錯誤提示真實性時，先讀 [references/contract-reconciliation.md](references/contract-reconciliation.md)。

## 糾正結案後的選配檢查

使用者要把已驗證的糾正留下來時，依[專案檢查](references/project-checks.md)先列候選。每個案例都要本人確認才可產生測試，單獨驗收不得啟用。
