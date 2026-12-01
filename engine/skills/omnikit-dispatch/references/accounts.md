# 帳號池、額度與整張分派表（show）

`SKILL.md` 平常只用 `brief`；這份是要看整張分派表、帳號為什麼不派、額度從哪來、怎麼接手與怎麼評測新模型時才讀。指令路徑都相對於 `omnikit-dispatch` 這個 skill 的資料夾（`scripts/run.py`）；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

## 整張分派表

```
uv run scripts/run.py show
```

印出套上你的實例之後，每一級依序可以用的選項，開頭附本週 Claude 用量。由上往下挑第一個「有實例、額度沒用完、條件成立」的。Fable 5.2 這類選配類別（政策標 `opt_in: true`）只有 profile 的 `dispatch.md` 宣告過（`opt_in_classes: [claude-fable]`，或寫進實例的 `classes`）才會出現；沒宣告的人自動改走標了 `fallback_for` 的 Opus 備援，不要自己派給方案裡沒有的模型。用量是「未知」時不要假設已達 80%。開子對話或派子代理時，在任務說明寫明級別與思考程度（Claude 寫 `effort`，Gemini／Antigravity 寫 `thought_level`，GPT／Codex 寫 `reasoningEffort` 並一律帶 `serviceTier: default`；show 會在思考程度後面印出要帶的選項）。

## 帳號與模型：哪些能自動派、哪些被過濾（帳號池第一、二階段）

`run.py show` 的「帳號」段、額度用完接手順序與每個選項底下的「不派 <實例>：原因」來自 `engine/scripts/accounts.py` 與 `engine/scripts/account_pool.py`：T3 的實例清單、profile 的 `usage_scope`、`owner`、`tos_ack`、`thinking_preference`、`on_exhausted`，對照共用層規約表 `data/rules/provider-terms.md`（各家條款原文與查證日）與本機狀態檔 `~/.omnikit/dispatch/pool-state.json`。沒列在「可自動派」或正在冷卻／異常的帳號不要派；要改由使用者在 profile 決定，不要自己填 `tos_ack`。

- 模型淘汰過濾：profile 的 `exclude_models`、原廠下架日已過、同帳號同額度桶已有更強模型且這個供應商沒有角色使用（例如 Antigravity 裡的 Sonnet 5.5 被同桶的 Opus 5.5 壓過）、後繼已是你分工裡的模型而且帳號就有、沒有角色使用而且已有後繼，這幾種在 show 標「已過濾」，不派也不探測；`include_models` 可以撈回。轉售平台寫的後繼只顯示「提醒（不過濾）」。
- 狀態與接手（`engine/scripts/account_pool.py`）：
  - `status`：看所有帳號的六維正交狀態（`paused`、`auth_expired`、`validation_required`、`tos_banned`、`hard_forbidden`、`forbidden_models`、`cooldowns`）與未解決警示。
  - `usage --refresh-agy`（或 `run.py usage --all --refresh-agy`）：看全部 Claude 設定目錄的狀態列快照，並用 `agy -p /usage --output-format json` 刷新本機 `agy` 帳號的各桶剩餘與重置時間。
  - Antigravity 額度來源（2026-11-26 起）：每個實例讀 T3 Code 供應商快取 `~/.t3/caches/<實例 id>.json` 的 `usageLimits`（T3 已替每個帳號查好，只讀額度數字，不讀 auth 欄位）；`agy -p /usage` 只看得到 CLI 登入的那一個帳號，查詢時間比 T3 快取新時才用它。重置時間已過的窗口顯示「已重置」，不再算用完。
  - Claude 額度來源（2026-11-24 起）：狀態列快照、T3 Code 供應商快取 `~/.t3/caches/<實例 id>.json` 的 `usageLimits`（在 T3 裡跑 Claude 不會觸發狀態列，靠它；只讀額度數字，不讀 auth 欄位），都沒有時用 `uv run engine/scripts/account_pool.py set-claude-quota --instance <id> --weekly-used 72 --weekly-resets-at <ISO>`（或 `--weekday wed --hour-utc 21`）手動登記。三者取最新的。
  - Codex（GPT）額度來源（2026-11-30 起）：讀 T3 供應商快取 `~/.t3/caches/<實例 id>.json` 的 `usageLimits.windows`（`kind: session` 當 5 小時窗、`kind: weekly` 當週窗；只讀 windows 的數字與時間，不讀 auth 欄位）。週用量 >= `usage_signal.codex_weekly_threshold_pct`（80%）時，掛 `usage_gate` 的 GPT 審查選項自動跳過；多個 Codex 實例也照 `weekly-first` 排序（黏著狀態跟 Claude 分開記）。沒有窗口的實例（例如分享來的帳號）顯示「未知」。
  - 選號 `weekly-first`：距每週重置不到 48 小時、還沒用完的帳號最優先（快過期的額度先燒完，壓過 5 分鐘防震盪）；其次才照最快重置、剩餘額度與防震盪挑。
  - `failover [--purpose cross_review_claude|cross_review_gemini]`：依 `on_exhausted` 與即時狀態印出接手順序（跨家審查時自動跳過換回與作者同一家的步驟）。
  - `select-claude [--persist]`：依策略（預設 `weekly-first`＋5 分鐘冷卻＋5 個百分點防震盪）在工作包邊界挑 Claude 實例。
  - `record-error`／`record-ok`／`pause`／`unpause`／`clear`／`alerts`：記錯誤或成功、手動暫停、清除狀態、檢視或發送通知（`validation_required`、`auth_expired`、`tos_banned` 也會由 `session_nudge.py` 在主線第一回合顯示一行提醒）。
- 新帳號或新模型要探測時：用 T3 MCP 的 `orchestrator_capabilities`（`search` 帶實例 id）存成 JSON，跑 `uv run engine/scripts/accounts.py probe-plan --catalog <檔>` 照印出的步驟做（一個實例一條對話、輪流換模型、最後 settle），結果寫成 JSON 交給 `accounts.py probe-record --file <檔>`。
- `accounts.py scan` 看每個實例的完整原因；`accounts.py check` 檢查規約表欄位與是否超過 90 天沒重查。
- 評測、試用與每週差異（帳號池第三階段，`engine/scripts/model_eval.py`）：
  - `suite`／`smoke-plan --model <id> --levels high,xhigh`／`smoke-grade --file <答案 JSON>`：8 題確定性自動批改煙霧題組（`data/evals/model-smoke-suite.yaml`，Python 題受限隔離子行程跑測資、JSON 題精準比對，不靠 LLM 評審）。
  - `compare --model <id> --a high --b xhigh`：同題配對比較兩種思考程度的通過率與耗時。
  - `trials --sync`／`trial-set`：從能力矩陣自動抓新模型進試用狀態檔 `~/.omnikit/dispatch/trials.json`。
  - `diff`：每週差異提醒（待測新模型、滿 20 筆委派紀錄的試用模型升級／下架建議、近 7 天撞額度與 `thinking_preference` 體檢、規約表時效）。

## 本週 Claude／Codex 用量與多帳號額度視圖

```
uv run scripts/run.py usage [--all] [--refresh-agy]
```

不帶參數時讀目前 Claude Code 設定目錄的狀態列快照；加 `--all` 列出全部 Claude 設定目錄（如 `~/.claude`、`~/.claude-work` 等多帳號目錄）、Codex（GPT）帳號的 5 小時（session）與每週（weekly）用量，以及 Antigravity 帳號的額度與狀態（Codex 與 Antigravity 每個帳號讀 T3 快取），加 `--refresh-agy` 會呼叫 `agy -p /usage --output-format json` 刷新本機 `agy` 帳號的各桶額度。狀態列已由 `claude_allow.py` 自動串接到各 Claude 設定目錄（保留原本的狀態列）。
