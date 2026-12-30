---
name: ok
description: OmniKit 總選單：驗收、交接、破局、體檢、面板等，回編號就做（同 /omnikit）。
argument-hint: "[驗收|交接|破局|體檢|瘦身|面板|預覽|調研|分派|設定|清點|診斷|卡關]"
disable-model-invocation: true
---

# OmniKit 選單（`/ok` 與 `/omnikit` 共用）

使用者打的是 `/ok` 或 `/omnikit`（Claude Code、Antigravity），或 `$ok`、`$omnikit`（Codex），後面的字是參數：$ARGUMENTS

`/omnikit` 是 `/ok` 的完整名稱，兩個入口共用這一份選單（`../omnikit/SKILL.md` 只負責轉發到這裡）。要改選單、路由或錯誤恢復，只改這一份。

依參數的第一個詞決定做什麼。比對時不分大小寫，中英文都算。

| 第一個詞 | 做什麼 |
|---|---|
| （沒有參數） | 列出下面的「主選單」，請使用者回一個編號 |
| `verify`、`驗收`、`真機` | 照 `omnikit-verify` 做防假完工真機實測，後面的字一併交給它 |
| `handoff`、`交接`、`接手` | 照 `omnikit-handoff` 做，後面的字一併交給它 |
| `ambitious`、`破局`、`深挖` | 照 `ambitious` 的模式 A（四個角度調研與推薦），後面的字當題目 |
| `audit`、`體檢` | 照 `ambitious` 的模式 C（等同 `/ambitious audit <後面的字>`）：四維度唯讀體檢，後面的字當範圍 |
| `sweep`、`瘦身`、`降熵` | 照 `ambitious` 的模式 B（等同 `/ambitious sweep <後面的字>`） |
| `panel`、`open`、`面板`、`控制台` | 執行 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" open`（Windows 若找不到 uv，將開頭的 `uv` 改為 `& "$env:LOCALAPPDATA\Programs\uv\uv.exe"`）打開本機控制面板並回報網址 |
| `preview`、`預覽`、`樣品` | 執行 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/scripts/cockpit.py" preview list --pending` 列出待挑選預覽包；若附資料夾路徑則照 `omnikit-mobile-web` 預覽畫廊段落執行 `preview init`，再依上列 `panel` 步驟開啟面板 |
| `research`、`調研` | 照 `omnikit-research` 做 |
| `dispatch`、`分派` | 照 `omnikit-dispatch` 做 |
| `setup`、`設定` | 照 `omnikit-setup` 做（或直接打開本機控制面板修改） |
| `scan`、`盤點`、`掃描` | （實驗中，不列在主選單）照 `omnikit-setup` 做，交給它的字是 `盤點` 加後面的條件：本機自動盤點、列出一頁建議配置，使用者點頭才套用；開場出現「OmniKit 自動盤點」提示時用這個 |
| `capabilities`、`清點`、`能力` | 照 `omnikit-capabilities` 做 |
| `doctor`、`診斷` | 執行 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/engine/scripts/doctor.py"` 檢查 OmniKit 本身有沒有接好，只摘要失敗與警告項和它給的修法 |
| `papercut`、`卡關`、`報修` | 執行 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/engine/scripts/papercut.py" log --surface <skill:.../script:...> --summary "<摘要>"` 記錄 OmniKit 真實翻車（無參數則跑 `summary` 列待處置與回歸項） |
| `triage`、`漏斗`、`長對話` | 執行 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/engine/scripts/thread_triage.py" --scan-local` 離線篩出本機超長／已壓縮／異常中斷的高風險對話與建議分批審計清單（附 `--t3-json <檔案>` 則改讀 T3 清單） |
| `mem`、`記憶`、`定案` | 照 `omnikit-mem` 做 |
| `watch`、`巡檢` | 照 `omnikit-watch` 做 |
| `eval`、`評估` | 照 `omnikit-eval` 做（若有安裝） |
| 其他任何字 | 依語意對應上表最接近的一項；拿不準就列主選單，並提醒：若需求還沒想清楚，可直接用內建 `/plan`（Antigravity 亦可用 `/grill-me`）讓 agent 先訪談對焦 |

「照某個 skill 做」：完整保留後續題目與限制（例如只驗收、指定網址）。若目標為純手動技能（`disable-model-invocation: true`，含 `ambitious`、`omnikit-handoff`、`omnikit-setup`、`omnikit-watch`、`omnikit-mem`），**所有 agent（含 Claude Code）一律直接讀取同一層資料夾裡的 `../<skill 名稱>/SKILL.md` 執行，不可用 `Skill` 工具叫用**（使用者已主動輸入 `/ok` 或 `/omnikit`，即為明確授權；Claude Code 的 `Skill` 工具會因 `disable-model-invocation: true` 拒絕）；其餘自動觸發技能於 Claude Code 可用 `Skill` 工具叫用，其他 agent 讀 `../<skill 名稱>/SKILL.md`。讀檔執行時，把該檔內文的 `$ARGUMENTS` 換成上表說要交給它的字（`ambitious` 的體檢、瘦身要在前面補上 `audit`、`sweep`）。

## 主選單

原樣列出，不要加說明：

```
常用
1. 驗收：完工前真機實測，抓假綠燈與斷頭接線
2. 交接：把做到一半的工作交給新對話，或照交接檔接手
3. 破局：卡關或大題目，從四個角度調研，推薦解法並附依據
4. 體檢：替專案做四維度唯讀體檢，附證據與 P0／P1／P2
5. 面板：打開本機控制面板（勾選工作台、看專案進度與額度）
其他
6. 調研：查業界做法、找同類工具、比較方案
7. 分派：派子任務給別的模型或帳號
8. 瘦身：找重複抽象與死碼，安全刪減（不動考卷）
9. 設定：調整個人習慣與工作台套件
10. 清點：檢查這台電腦可用的 CLI、MCP 與端點
11. 診斷：檢查 OmniKit 本身有沒有接好
12. 卡關：記錄 OmniKit 自己的翻車，變成回歸考題
```

使用者回 1 到 12 就照對應項目做；破局沿用最近的需求，沒有題目才問。體檢預設目前專案，瘦身範圍不明才問。選單只列編號與名稱，不要先解釋每一項；使用者要的是少打字。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| `Skill` 工具因 `disable-model-invocation: true` 拒絕叫用純手動技能 | 改直接讀取同層目錄的 `../<skill 名稱>/SKILL.md` 執行（使用者已主動輸入 `/ok` 或 `/omnikit`） |
| 執行面板、`doctor.py` 或 `papercut.py` 腳本時找不到 `uv` | 改用 `%LOCALAPPDATA%\Programs\uv\uv.exe` 執行 |
| 同層找不到目標 skill 的 `SKILL.md`（例如 profile 選了不裝 `omnikit-eval`） | 回報該功能這台沒裝與原因，列主選單讓使用者改選，不要自己臆測流程 |
