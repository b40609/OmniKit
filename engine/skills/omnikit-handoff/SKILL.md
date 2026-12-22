---
name: omnikit-handoff
description: 交接：把做到一半的工作交給新對話或照交接檔接手，並更新狀態板 NOW.md。
disable-model-invocation: true
---

# 交接與接手

狀態板 `NOW.md` 與交接檔預設直接存在這台電腦本機的 `~/.omnikit/status/`（零帳號、免先建立 GitHub 私人 repo，內建自動保留本機版本歷史）。若使用者已經把 `~/.omnikit/status` 綁定遠端私人狀態庫，`status.py` 會自動識別並同步，用法完全相同。

- 找到 OmniKit 的 `status.py`：在 OmniKit repo 內為 `engine/scripts/status.py`，在其他專案對話中為 `~/.omnikit/current/engine/scripts/status.py`（`uv` 不在 PATH 時用 `%LOCALAPPDATA%\Programs\uv\uv.exe`）。
- 專案代號：優先取專案的 GitHub repo 名稱，沒有遠端時取專案資料夾名稱（支援中文、英數字、點、底線、連字號）。
- 狀態板路徑：`uv run ~/.omnikit/current/engine/scripts/status.py path <專案代號> --project-path "<專案路徑>" --ensure`
- 綁定遠端私人同步庫（使用者主動要求跨電腦同步時才用）：`uv run ~/.omnikit/current/engine/scripts/status.py bind-remote <遠端私人儲存庫網址>`
- 交接檔路徑：`~/.omnikit/status/<專案代號>/handoffs/<YYYY-MM-DD-HHmm>-<主題>.md`
- 嚴禁寫入金鑰、token、密碼；**嚴禁自行設定使用者的全域 git 身分，也嚴禁自行建立遠端 GitHub repo**（需要跨電腦同步時，請使用者在 OmniKit 本機控制面板設定）。

## 狀態板 NOW.md

每個專案在 `~/.omnikit/status/<專案代號>/NOW.md` 有一份狀態板，只放現況，細節連到交接檔或報告：

- 開頭：更新時間（ISO 或 `YYYY-MM-DD HH:mm`）、主線對話（名稱與 id）、專案路徑與分支。
- 完工路徑（對應「做到哪／完成度」）：放在開頭之後。這一階段做到完工還剩哪幾步，每步寫完成條件（要能驗證：測試、實際輸出、筆數）、目前進度與卡在誰身上，第一句寫「還有 N 步，完成 M 步」，並標出目前坡度（`上坡`：還在探索做法或有未知風險；`下坡`：做法已定只剩執行驗證）。下一步就是第一個沒完成的。清單外的事不放這裡。**若專案已接 GitHub Actions CI，把任一步從 `- [ ]` 改成 `- [x]` 之前，必須先用確定性腳本查證該 commit 的 CI 結論**（見規則第 6 點），不可直接手改打勾。
- 目前結論（對應「目前結論」）：最新生效的 1 到 3 條拍板定案，新決定直接覆蓋舊決定；詳細過程連到交接檔或報告。
- 不滿意待改（對應「我不滿意還要怎麼改」）：用核取方塊列出尚未收斂的驗收差距，每條寫「`- [ ] 現況 -> 不滿意點 -> 過關標準`」（手機端或控制面板可先隨手記一句大白話，進對話時搭配 `/plan` 或 `/grill-me` 對焦補齊）；驗證通過才改成 `- [x]`。
- 進行中的線：一行一條，附對話連結或交接檔路徑；工作包開始時寫明完成條件。每條對話開頭講清楚它做完工路徑的哪一步；清單外的想法記收件匣，急件記「插單紀錄」，修完就停、不順手延伸。
- 等使用者決定的事：僅限紅燈必問事項（綠燈可逆步驟直接執行並附 1 步撤回口，不列選項）；每件寫成「標題＋最多三行說明＋編號選項＋推薦與理由」，讓使用者回一個編號就能拍板；不要只寫「要不要做 X」。
- 定了不做：使用者否決過的提案，一行一條，寫日期、不做的事、使用者原話或理由，有改判條件就附上。agent 之後遇到同一個提案直接引用這條回答，不再重提；改判條件成立才重新提出。
- 下一步（對應「下一步」）：第一條放目前唯一沒有被擋住的最優先動作，每項標【agent 可直接做】或【等使用者】。

規則：

1. 主線開工先執行 `uv run ~/.omnikit/current/engine/scripts/status.py sync`，再讀 `<專案代號>/NOW.md`（沒有就用 `status.py path <專案代號> --project-path "<專案路徑>" --ensure` 建立首份）。
2. 每條對話（主線與子對話）收尾前更新它：做完的拿掉或改寫，新的決定與下一步補上，改更新時間。子對話寫不到狀態目錄時，把要改的內容寫進最終回報，由主線更新。
3. 寫完 `NOW.md` 後執行 `uv run ~/.omnikit/current/engine/scripts/status.py save -m "status(<專案代號>): 更新進度" --path "<專案代號>/NOW.md"`（若個人規則要求同步遠端再加 `--push`）。若專案程式碼 repo 本身已開啟 `main` 分支保護（例如 OmniKit），程式碼一律開分支推上遠端並開 PR，等 CI 全綠再合併。
4. 使用者回答了「等決定」的事，就把那一項移到進行中或下一步，不要留著；否決的移到「定了不做」。
5. **主線收尾 1 行進度座標（T3 對話內當下路標）**：主線每輪收尾與交接回覆末行附上精簡單行座標（10 秒可讀，不依賴面板或 Hook `systemMessage` 顯示）：
   - `進度 M/N（<當前階段摘要>）｜下一步：【agent｜使用者】<唯一優先下一步>`
6. **完工路徑打勾前必查 CI（確定性門檻）**：已接 GitHub CI 的專案要把「完工路徑」步驟從 `- [ ]` 改成 `- [x]` 時，一律執行：
   ```
   uv run ~/.omnikit/current/engine/scripts/now_tick.py tick --now <NOW.md 路徑> --match "<步驟關鍵字>" --commit <sha> --project-dir <專案路徑>
   ```

## 什麼時候該交接、什麼時候能 settle

- **紅燈水位**：對話達 `>= 500` 步或第 2 次上下文壓縮，完成眼前收尾就照下面「交接」切新對話，不開新的大工作包。壓縮後引用先前的定義、結論或數據前，先重讀原檔並附 `file:line`（安全底線「壓縮後原件必讀」）。
- settle 前逐條讀最後回覆，核對最新執行狀態、排隊工作及未來排程。現任主線、仍在跑或排隊、綁未來排程的對話保留。狀態查不清也先保留。
- 失敗、卡住、【等你決定】或【進行中】是當時的標記。確認後續成果涵蓋原任務並記下證據，或將所有未完項完整交給現任主線後，直接 settle 舊線並回讀 settled=true。舊主線須確認新主線已接手。
- 子線報告落盤並同步專案 NOW.md。交接要寫原對話與接手入口、已定案事項、下一步、期限及需本人決定的問題，確認接手處可讀。只分組不算交接。無人接手就保留並說明如何繼續，誤封存時把未完項補回 NOW.md。

## 交接

1. 工作的修改先 commit（有遠端的專案一併上傳工作分支，未完成用 `wip:` 前綴；純本機專案寫明「只在這台」）。
2. 先跑 `status.py sync`，在 `~/.omnikit/status/<專案代號>/handoffs/` 寫入交接檔（記下目標、已完成、進行中、下三步、規則版本與分支），同時更新 `NOW.md`（進行中的線改連到新交接檔），再跑 `status.py save -m "handoff(<專案代號>): <主題>"`（有設遠端同步者加 `--push`）。
3. Claude 桌面版：直接開新對話接手，簡報裡寫交接檔路徑。其他介面：給使用者一句可以貼進新對話的起始 prompt：「讀 <交接檔路徑> 接著做」。
4. 收尾記憶：`omnikit-mem summary "<一到三句：做了什麼、結論、沒做完的>"`；這場找到的根因各記一條 `omnikit-mem pitfall "<根因>"`。下一場開場會自動帶入這句摘要（盲審與評測對話不寫）。

## 決策繼承（有 ACCEPTANCE.json 或交接指向私有清單時）

- 分列隔離測試範圍、正式部署版本、`acceptance.py release` 結果與未驗決策。換版後重驗。未做正式觀察、只跑 verify 或只跑子集，均保留正式可用性待驗。

- 交接前逐條保留目的、定案、原件行號、附件、取代關係、狀態與實測範圍。記下清單位置、受測目錄、baseline、version 與未驗項。首次用 `uv run engine/scripts/acceptance.py resume` 盤點，`compared=false` 不能當成歷史核對。
- 接手、換模型或壓縮後先重讀原件及附件，另寫本次讀取紀錄，跑 `uv run engine/scripts/acceptance.py resume --baseline <交接指紋> --review read.json`。核對 active、retired 及改選，缺件或指紋異動先查原決定，不用重算新指紋掩蓋差異。只讓明確改選的子項失效。既有定案不重問。
- 私有清單加 `--manifest <清單> --project <受測目錄>`。詳見 [格式與驗收範例](../omnikit-verify/references/acceptance.md)。不啟用背景工作。

## 接手

1. 先跑 `status.py sync`（專案有遠端也同步專案 repo），讀 `~/.omnikit/status/<專案代號>/NOW.md`。
2. 讀交接檔。沒給路徑就看 `NOW.md` 連到哪一份；沒有 `NOW.md` 就到 `<專案代號>/handoffs/` 拿檔名排序最後的一份。
3. 比對交接檔的規則版本與自己載入的是否一致；不一致先講。
4. 「接手紀錄」已經有別的對話時，先問使用者再接。
5. 確認分支與「下三步」，回報看到的狀態再開工。
6. 開工後第一次儲存時，在交接檔的「接手紀錄」加一行（時間、裝置、介面、對話 id），並用 `status.py save` 記錄。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| `status.py sync` 或 `--push` 遇遠端衝突／離線 | 先備份目前修改後檢查 `git -C ~/.omnikit/status status`，改以純本機 `status.py save`（不加 `--push`）落盤並於回報寫明「只在這台」，待連線恢復再 `status.py save --push` 補推 |
| `NOW.md` 超過 6,144 B 被寫入閘攔截 | 執行 `uv run ~/.omnikit/current/engine/scripts/status.py now-archive --project <專案>` 無損冷熱歸檔至 `archive/NOW-YYYYMMDD.md`，再重試儲存 |
| `now_tick.py tick` 因 CI 紅燈／進行中／查無紀錄拒絕打勾 | 不得手動改成 `- [x]`；可加 `--mark-unverified` 維持 `- [ ]` 並標註 CI 狀態，待 CI 全綠後重跑 `now_tick.py tick` |
| 找不到指定交接檔或 `uv` 不在 PATH | 改用 `%LOCALAPPDATA%\Programs\uv\uv.exe` 執行 `status.py path <專案> --ensure`；未指定檔名時讀取 `<專案>/handoffs/` 排序最新一份 |
