# 帳號池、額度與整張分派表（show）

`SKILL.md` 平常只用 `brief`；這份是要看整張分派表、帳號為什麼不派、額度從哪來、怎麼接手與怎麼評測新模型時才讀。指令路徑都相對於 `omnikit-dispatch` 這個 skill 的資料夾（`scripts/run.py`）；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

## 整張分派表

```
uv run scripts/run.py show
```

印出套上你的實例之後，每一級依序可以用的選項，開頭附本週 Claude 用量。由上往下挑第一個「有實例、額度沒用完、條件成立」的。Fable 5.2 這類選配類別（政策標 `opt_in: true`）只有 profile 的 `dispatch.md` 宣告過（`opt_in_classes: [claude-fable]`，或寫進實例的 `classes`）才會出現；沒宣告的人自動改走標了 `fallback_for` 的 Opus 備援，不要自己派給方案裡沒有的模型。用量是「未知」時不要假設已達 80%。開子對話或派子代理時，在任務說明寫明級別與思考程度（Claude 寫 `effort`，Gemini／Antigravity 寫 `thought_level`，GPT／Codex 寫 `reasoningEffort` 並帶本次 `brief` 的 `serviceTier`；show 會在思考程度後面印出要帶的選項）。

## 帳號清單直讀 T3 即時實例與單帳號零設定（Q20）

- **單一帳號零設定**：沒有個人 `<profile>/dispatch.md` 時，純終端機（Claude Code／Codex／Antigravity CLI）或 T3 單一帳號使用者直接開箱可用（三家同供應商皆直接走 `native` 原生子代理；T3 內未經顯式同意之訂閱與 API key 實例預設皆維持 `manual_only`，不會未經同意自動外派或動用按量計費），無需手寫帳號表；擁有 2 個以上帳號才建議設定完整分派。
- **直讀 T3 即時啟用實例＋輕量例外覆寫**：沒有手寫 `<profile>/dispatch.md`（或顯式寫 `instances_source: t3_live`）時，分派與帳號池直接讀 T3 `settings.json` 目前啟用（`enabled != false`）的實例，並在取得使用者顯式派工同意後從 `~/.t3/caches/<實例>.json` 白名單模型清單自動推導可用 `classes`。訂閱實例需填 `default_tos_ack`（Antigravity 另須 `owner: self`），API key 按量計費實例需顯式設 `default_auto_api_key: true`（或逐實例設 `usage_scope: auto_dispatch`／`auto_api_key: true`），只需在本機 `~/.omnikit/dispatch/overrides.yaml`（或 `<profile>/dispatch-overrides.yaml`）寫例外欄位：
  ```yaml
  default_owner: self
  default_tos_ack: "2026-12-09 已閱讀三家條款並同意自動分派"
  default_auto_api_key: false  # API key 按量計費實例預設維持 manual_only，顯式設 true 才納入自動派工
  instance_overrides:
    cl_temp:
      access_ends: "2026-12-10T23:59:00+08:00"  # 到期前 48h 自動優先消耗，到期後自動拒用
    cl_backup:
      usage_scope: manual_only
  ```
- **向下相容**：任何既有手寫 `<profile>/dispatch.md`（包含手寫完整 `instances`、僅寫偏好無 `instances` 鍵、或 `instances: {}`）預設一律維持手寫模式（僅於顯式加入 `instances_source: t3_live` 時才切換 T3 直讀），不會把未登記或未列 `classes` 的手動／API key 備用帳號自動升級為自動派工。

## 帳號與模型：哪些能自動派、哪些被過濾（帳號池第一、二階段）

`run.py show` 的「帳號」段、額度用完接手順序與每個選項底下的「不派 <實例>：原因」來自 `engine/scripts/accounts.py` 與 `engine/scripts/account_pool.py`：T3 的實例清單、profile 的 `usage_scope`、`owner`、`tos_ack`、`thinking_preference`、`on_exhausted`，對照共用層規約表 `data/rules/provider-terms.md`（各家條款原文與查證日）與本機狀態檔 `~/.omnikit/dispatch/pool-state.json`。沒列在「可自動派」或正在冷卻／異常的帳號不要派；要改由使用者在 profile 決定，不要自己填 `tos_ack`。

- 模型淘汰過濾：profile 的 `exclude_models`、原廠下架日已過、同帳號同額度桶已有更強模型且這個供應商沒有角色使用（例如 Antigravity 裡的 Sonnet 5.5 被同桶的 Opus 5.6 壓過，只有 Opus 5.5 的舊帳號仍按 5.5 比對）、後繼已是你分工裡的模型而且帳號就有、沒有角色使用而且已有後繼，這幾種在 show 標「已過濾」，不派也不探測；`include_models` 可以撈回。轉售平台寫的後繼只顯示「提醒（不過濾）」。
- 狀態與接手（`engine/scripts/account_pool.py`）：
  - `status`：看所有帳號的六維正交狀態（`paused`、`auth_expired`、`validation_required`、`tos_banned`、`hard_forbidden`、`forbidden_models`、`cooldowns`）與未解決警示。
  - `usage`（或 `run.py usage --all`）：看全部 Claude 設定目錄的狀態列快照，以及 Codex 與 Antigravity 各帳號的額度。
  - Antigravity 優先讀 DeskCat 的 `quota_v1.json`。共用快照缺少該實例時，再讀既有的本機額度快取。要記錄新的官方額度，從本機 DeskCat 或戰情台按「查看官方額度」。舊旗標 `--refresh-agy` 只讀快照。`account_pool.py` 保留舊旗標的綁定檢查，多帳號可直接執行 `usage`。
  - Claude 額度來源（2026-11-24 起）：狀態列快照、T3 Code 供應商快取 `~/.t3/caches/<實例 id>.json` 的 `usageLimits`（在 T3 裡跑 Claude 不會觸發狀態列，靠它；只讀額度數字，不讀 auth 欄位），都沒有時用 `uv run engine/scripts/account_pool.py set-claude-quota --instance <id> --weekly-used 72 --weekly-resets-at <ISO>`（或 `--weekday wed --hour-utc 21`）手動登記。三者取最新的。
  - Codex（GPT）額度來源（2026-11-30 起）：讀 T3 供應商快取 `~/.t3/caches/<實例 id>.json` 的 `usageLimits.windows`（`kind: session` 當 5 小時窗、`kind: weekly` 當週窗；只讀 windows 的數字與時間，不讀 auth 欄位）。週用量 >= `usage_signal.codex_weekly_threshold_pct`（80%）時，掛 `usage_gate` 的 GPT 審查選項自動跳過；多個 Codex 實例也照 `weekly-first` 排序（黏著狀態跟 Claude 分開記）。沒有窗口的實例（例如分享來的帳號）顯示「未知」。
  - 選號 `weekly-first`：距每週重置不到 48 小時、還沒用完的帳號最優先（快過期的額度先燒完，壓過 5 分鐘防震盪）；其次才照最快重置、剩餘額度與防震盪挑。
  - `failover [--purpose cross_review_claude|cross_review_gemini]`：依 `on_exhausted` 與即時狀態印出接手順序（跨家審查時自動跳過換回與作者同一家的步驟）。
  - Gemini 自動選號先過授權與模型檢查。週與 5 小時各自扣掉同帳號 Gemini 待結任務的預留量，取較低者。剩餘 <= 5% 停派，> 5% 至 15% 僅保留給 high、higher、verify、architecture，> 15% 至 30% 優先讓給充足帳號，> 30% 正常。同一級先看待結工作量，再按重置時間排。已重置的舊數字不計，未知餘額排後，不能推斷尚有全額。
  - 預估值僅用於選路。重要任務每筆預留週 3、5 小時 9 個百分點，其他每筆預留週 1、5 小時 3 個百分點。低於本次預估用量不派。實際消耗以新快照為準。沒有合格人選時停下，禁止自行改帳號權限、降檔或自審。
  - `select-claude [--persist]`：依策略（預設 `weekly-first`＋5 分鐘冷卻＋5 個百分點防震盪）在工作包邊界挑 Claude 實例。
  - `record-error`／`record-ok`／`pause`／`unpause`／`clear`／`alerts`：記錯誤或成功、手動暫停、清除狀態、檢視或發送通知（`validation_required`、`auth_expired`、`tos_banned` 也會由 `session_nudge.py` 在主線第一回合顯示一行提醒）。
- 帳號或模型異動一律走下節。舊 `probe-plan` 仍可盤點既有模型，會略過政策的 `probe_classes`，不要照整批清單逐一試跑。
- `accounts.py scan` 看每個實例的完整原因；`accounts.py check` 檢查規約表欄位與是否超過 90 天沒重查。
- 分工編譯、簽核、動態升級鏈與每週差異（Routing v4，`engine/scripts/routing_compiler.py`）：
  - `import-v3`／`bootstrap`：既有使用者原樣轉存現行路由與各級審查清單至 `~/.omnikit/dispatch/compiled-plan.json`（升版當天零變化）；全新無設定使用者用 `bootstrap`。
  - `plan`／`apply [--force]`／`rollback [--version <檔>]`：僅於明確 `pins`、現任不可用或 Beta 後驗三條件（`n_raw >= 20`、`n_eff >= 8.0`、90% CI 不重疊）成立時寫入 `pending-plan.json`，簽核自動備份進 `plan-history/`，隨時可秒退。
  - `escalate --task <類型> --class <類別> --thinking <檔位>`：依職務動態產生單調升級鏈（同模型升一檔不碰 `max`/`ultra` → 同職務候選下一名 → 換家一次 → `stop`），適用含自動發現新模型（`auto:<slug>`）。
  - `digest [--days 7]`（或 `run.py diff`）：每週差異提醒（未驗證新模型、待簽核提案、舊試用檔相容判定、實地良率觸頂提醒、近 7 天撞額度與 `thinking_preference` 體檢、規約表時效與 `papercut` 回歸）。
  - `recommend [--no-fetch] [--agy-cli] [--dry-run]`（或 `run.py recommend`，Q27 按需榜單與新模型建議閉環）：每週自動抓榜單預設關閉（`refresh-benchmarks --scheduled` 未顯式設 `weekly_benchmark_refresh: true` 時零連網跳過）。當開場提示出現路由表不認得的新模型、或使用者主動下指令時，按需抓取 AIHOT 公開 Markdown 榜單（本機快取於 `~/.omnikit/dispatch/benchmarks.json`，嚴禁提交進公開倉）並結合環境清單（T3 快取、Claude `*-cc.json`、Codex `models_cache.json`、選配 `--agy-cli` 的 `agy models`）產出 diff 建議至 `pending-plan.json`；尚無評分（或樣本不足）的新模型明寫「尚無評分，先不改路由」，這是編譯器的計畫簽核路徑。下節的同職務支配性升級獨立套用，不等待這份計畫。

## 模型與帳號異動

口語入口「更新模型名冊，先盤點」預設不發請求做推論。「評估某模型上線」只有在證據不足且已授權時才補最小探測。使用者不用終端機。下列指令由代理在 repo 根目錄代跑，`run.py` 代表 `engine/skills/omnikit-dispatch/scripts/run.py`。

**每個決策點都先檢查支配性，全體使用者適用**。從發現、停派、換角到服務檔與回退，先排除未授權、停用、違反風險下限的選項。記錄現況與替代方案的價格、可用額度、速度、coding、reasoning、review、相容性、風險及其他實質差異，逐軸填 better／equal／worse、來源、日期及推估限制。每輪在本機工作包留存 `roster` 的 `upgrades` 摘要、適用範圍、理由及回退條件。不可把未知直接填成相等。

- `apply` 全項不輸且至少一項更好，在已授權範圍自動套用。新模型直接建立正式類別與 priors、補入有廣告的既有自有自動實例，於 `model_upgrades` 記錄後繼、比較及依據。保留舊版備援，直接跑第 6、7 步的預演和驗證。不得加探測、試行、簽核或選單當前置。已停用者直接停派。
- `collect_evidence` 缺證據先查來源，仍缺才走第 3–5 步。`keep` 平手、全面較差或可逆的小取捨，沿用現況或既定偏好。不要讓使用者代做查證。
- `ask` 確有好壞互換且影響大或不可逆，才附證據、影響、可回復性及建議詢問。既有明確裁決直接沿用。授權與安全底線仍有效，不可代開帳號或放寬審查。

**服務檔**。Codex 一律明傳本次 brief 的值。僅在已確認優惠的個人實例記錄含時區的 `codex_priority_until`（不含截止點）。這次使用者確認 Business Fast 到台北 2026-12-30 23:59 免額外消耗，記 `"2026-12-31T00:00:00+08:00"`。之前 priority，之後恢復 2 倍消耗故自動 default。其他帳號無證據用 default。派送、重試、跨期限或換帳號先重取 brief，勿沿用舊選項。

1. **取證**。從本回合 T3 `orchestrator_capabilities` 取得完整目錄。只把 `providers[]` 的 `providerInstanceId, driverKind, canRunChildTask, omittedModels, models[].id, models[].options[].{id,values}` 投影到本機暫存 JSON。不得收集憑證、完整設定、對話或上傳個人清單。截斷先補齊，勿把搜尋子集當全量。
2. **比對**。執行 `uv run run.py roster --catalog <目錄> --check`。0 表示登記無衝突，1 表示欠缺實例、類別、必要選項或清單不完整，2 表示格式或參數錯誤。讀取每個實例的 `status`、`advertised_only`、`unsupported_options`、`affected` 與各模型的分級和實測檔。新增、手動帳號及僅廣告的模型列明狀態，未知授權不加入。停用、消失或換 driver 先停派，核對完整目錄後才縮減該帳號登記。保留歷史紀錄，不探測停用帳號，不把暫時限流當下線。需要排除跨桶同型號時同查 `include_models` 與 `exclude_models`。
3. **僅待補證據者隔離**。在分支為新型號建立政策層 `probe_classes` 及 `model-priors.yaml` 別名，三軸未知填 null。只在已授權、本人、自動實例的 `probe_classes` 列候選，手動、備援、未登記或還沒授權的帳號停在盤點。禁止代填 `tos_ack`。跑 `uv run run.py check` 與第 2 步。若清單不完整或該目標失效，停止探測。
4. **驗證**。先看 `usage --all`，遇冷卻、停權或短窗吃緊先延後。跑 `uv run run.py brief --task readonly --probe <實例> <類別> --catalog <目錄> --track`。只照 JSON 的 primary 由 T3 `delegate_task` 指定 providerInstanceId、driverKind、model、options，送 prompt，限制一回合、60 秒、禁工具與再派工。只測明列的 high，Codex 有 serviceTier 就顯式帶本次探測單算出的值。不得猜測缺失選項或測高耗額模式。實際模型、回傳選項及規則版本逐一核對，缺證據列未確認。高檔通過與已拒絕的同一目標不重打。
5. **記帳**。將結果寫入本機 UTF-8 JSON 陣列，每筆有 `instance, model, ok, level, rules_version`，有量測再加 `seconds`。失敗附去識別的 `error_kind`，額度和服務錯誤分開。跑 `uv run engine/scripts/accounts.py probe-record --file <結果>` 與 `uv run run.py log --from-brief <id> --origin probe --verdict pass`（失敗改 fail 並加適當 `--infra`）。重跑第 2 步確認矩陣。探測只證實連通，不列為實務良率。
6. **分級與預演**。依授權可用且有日期、同檔的 coding、reasoning、review 證據，沿用編譯器同源百分位 85／60／30 分界，多來源取保守值。無可靠來源或可說明的先驗才留 null。若沿用前代需逐軸註明證據、假設與信心。先以隔離、同題、固定驗收的非生產樣本評估，另記 `origin=eval`。對每個受影響任務預演 `brief --task <類型> --work <原工作包> --json`，再帶 `--author-class <作者>` 檢查跨家和高風險下限。不要加 `--track`。缺獨立審查者就標阻斷，不能自審。
7. **落盤與回退**。對照前後差異，保留被排除的原因。證據補齊立即重判。支配性升級由派送層展開主選和備援，既有計畫亦適用。其他改動依上節的編譯器規則，連通測試不可當品質證據。跑 check、roster、修改腳本 selftest、validate、build --check、wiring_audit、pytest、ruff，另驗停用、未知與耗盡案例。失敗還原原登記、恢復隔離，已套用計畫走 rollback。交付去識別摘要，分列已驗與待驗。

### 外部主控怎麼評

`roster.controller_evaluation` 是工作包評估範本，有該主控參與才記。Omi（Muse）在 T3 外使用記憶、瀏覽器、工具、排程與跨裝置連線。自行做查證、去重、分解、狀態追蹤及核對驗收證據。深入推理、實作與獨立審驗按任務派出。T3 的 Muse Code 啟停與主控無關。主控不接受 `--probe`，不占異家審驗席位。

- 在私有工作包依 `work_id` 記主控直接做或轉派、查證依據、追蹤是否如期、重工、漏接、重複派工、耗時、最終驗收結果。主控訂閱另記桶、窗口、重置、前後用量及可歸因差值。跨重置、共用干擾或缺讀值記 null，不能記零。子任務只關聯分派紀錄，不重算。共用同一桶時只計一次實扣。
- 按同類低風險任務比較自辦與派工的合格率、每件合格成果分桶用量及耗時，通過前述決策閘再調整分工。模型版本改變、資料超過 30 天或有異常就重查報告第 2 節的 BenchLeader 總榜與 AA 同版本同檔位，保留新舊日期和差異。裸模型分數不能當主控績效。

## 本週 Claude／Codex 用量與多帳號額度視圖

```
uv run scripts/run.py usage [--all]
```

不帶參數時讀目前 Claude Code 設定目錄的狀態列快照；加 `--all` 列出全部 Claude 設定目錄（如 `~/.claude`、`~/.claude-work`）、Codex（GPT）帳號的 5 小時（session）與每週（weekly）用量，以及 Antigravity 帳號的額度與狀態。狀態列已由 `claude_allow.py` 自動串接到各 Claude 設定目錄（保留原本的狀態列）。
