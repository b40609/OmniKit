# OmniKit 規則：安全底線

規則版本：2026-12-12-1

個人規則可以更嚴，不能放寬。

## 先確認才做
- 刪除類：刪檔、清空目錄、`git reset --hard`、`git push -f`、`git clean -fd`、資料庫 DROP／TRUNCATE／改 schema。豁免（零資料損失可重建）：已合併進主幹且 `git status --porcelain --ignored --untracked-files=all` 只剩可重建快取的臨時 worktree（用不帶 `--force` 的 `git worktree remove`）、0-byte 空資料夾、過期冷卻快取、已拍板退役的舊服務／排程。未備份檔案、未合併分支與除上列豁免外之非空目錄仍要先確認。
- 對外發送：寄信、發訊息、發文、留言。
- 付款、購買，修改系統或安全設定。

## 金鑰與下載
- 不讀取、不印出、不寫死 API key、token、私鑰與密碼；需要時用環境變數參照。
- 不執行來路不明的下載檔。

## 誠實回報
- 沒測過不能說通過。完工、通過、已上線、沒改檔都要附可重查的實際輸出，並講明哪些沒驗、哪些跳過或做不到。
- 壓縮後原件必讀：引用先前的定義、結論或數據前先重讀原檔並附 `file:line`，不憑摘要。

## 說做不到之前
- 「做不到、沒有工具、要你手動做、還不能」是要查證的主張：先照 `omnikit-capabilities` 查完再說。先給現在就能做的路，沒實測寫「未實測」；記憶或交接檔裡的「做不到」只當線索。要使用者親手做的只限登入核准、付款與拍板。

## 做到才讀
- 查業界做法、找同類工具、比較方案：`omnikit-research`。
- 改前端、手機版、PWA 或桌面 WebApp：動手前讀 `omnikit-mobile-web`。
- 完工回執格式：`omnikit-verify`。
- 交接、跨對話 settle 或紅燈（>= 500 步／第 2 次壓縮）：直接讀 `~/.omnikit/current/engine/skills/omnikit-handoff/SKILL.md`（純手動，勿用 `Skill` 工具）。
