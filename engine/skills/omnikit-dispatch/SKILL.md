---
name: omnikit-dispatch
description: 明確要求派子任務、子代理或開子對話（delegate_task、從 Claude Code／Codex 開 T3 對話或 t3 thread）、記委派紀錄，或查分派統計、Sonnet 試行、本週 Claude 用量時使用；只問要不要開線、單檔小改或純討論不觸發。
---

# 子任務分派與委派紀錄

指令相對於本 skill 目錄（`uv` 不在 PATH 用 `%LOCALAPPDATA%\Programs\uv\uv.exe`）；完整政策按需查 `data/rules/dispatch-policy.md`。

## 1. 先切分：討論 vs 執行

- **只問「值不值得開線／要不要派」**：只分析利弊與建議，**零開線、零寫檔、不跑 `brief --track`**，答完即停。
- **單檔小改**：留主線處理，不另開線。
- **明確要求派工／開線**：先照第 2 節跑 `brief --track` 過 3 輪斷路器與追蹤紀錄；若使用者已指定型態、帳號、模型、思考程度或速度，就**照指定開一次並回讀核對**；已有相符對話先查進度、**不重複開線**；遇額度、權限或冷卻限制立即停下回報，**禁止自行換人或降級**。
- 派工原則（唯讀 `fs_guard`、盲審、無個人設定、子線 settle）見 `references/principles.md`；帳號池與外部主控評估見 `references/accounts.md`（首次派工、唯讀或盲審先讀）。

## 2. 派之前：跑 `brief` 與斷路器

```
uv run scripts/run.py brief --task <任務類型> --track [--author-class <類別或家族>] [--work <工作包>] [--project <專案>] [--pr <編號>] [--branch <分支>] [--desc "<說明>"]
```

- **每次實際派工（含指定路由）都先跑 `brief --task <任務類型> --track`**（勿先讀整張 `show`）；未指定路由照主路由派，條件不符才用備援，不自派 `brief` 未列模型；已指定條件若無法滿足即停下回報。僅純討論（第 1 節）才不跑 `brief`。
- **異家審查與 3 輪硬斷路器**：帶 `--author-class`（類別或家族名）與 `--work <工作包>`，同一工作包硬上限 3 輪（第 4 輪硬停交使用者拍板）；無異家不自審，手動帳號先問，印「同家降級」須寫明非跨家。
- 審查附被審分支與已有的 PR，換名或推版沿用原工作包。
- **顯式檔位與檢核**：原樣附 `--desc` 檢核表與外部證偽判準，顯式寫級別與思考程度（`effort`／`thought_level`／`reasoningEffort`＋當次 `serviceTier`）；`max`／`ultra`／`persistent` 僅使用者指定時用。
- **隔離與門檻**：盲審與評測必隔離記憶（`references/channels.md`）；新開 L1+ 調研／新閘門／新規則必寫可量結果與量法，寫不出不派；個人層啟用試行時照樣板帶旗標，勿自改設定。

## 3. 管道與 Antigravity 收尾

- 管道依 `brief` 順序挑首個可用：`native` → `delegate_task`（T3 內）→ `t3_thread_launch`（T3 外接 MCP）→ `t3_cli`（無 MCP）；`agy_cli` 僅偏好無頭或 T3 未開時用並寫明「T3 看不到」。不在 T3 也能開 T3 對話，不說沒辦法派。
- 派 Antigravity 一律用預設通用 Agent（**禁傳自訂 `--agent`**），原樣附四條收尾規定，驗收先查交付檔與 `.done` 標記，不空等 15 分鐘（細節見 `references/channels.md`）。

## 4. 收尾記帳、用量與帳號池

```
uv run scripts/run.py log --from-brief <brief_id> --verdict <pass|fail|partial|skipped>
uv run scripts/run.py log --task <類型> --class <類別> --thinking <程度> --verdict <結論> [--channel <管道> --instance <實例>]
```

- 寫入 `~/.omnikit/dispatch/log.jsonl`（不進 repo）。審查抓真問題記 `--verdict pass --subject-pass no`；環境／額度錯記 `--error`；調研滿組數記 `--verdict pass --scope-capped`；`--note` 禁專案細節或金鑰（全部旗標與統計見 `references/log.md`）。
- 按需查詢跑 `uv run scripts/run.py show`、`stats`、`backfill-audit`、`usage [--all]`、`roster --catalog <檔> --check`（見 `references/accounts.md`、`references/log.md`）；不把廣告變授權、不派未授權或冷卻帳號、不代填 `tos_ack`。

## 錯誤恢復

| 狀況 | 怎麼辦 |
|---|---|
| brief 無可用選項 | 跑 `show` 看跳過原因；不自派清單外模型，停下回報 |
| 撞額度、`model_forbidden` 或要驗證 | `log --error` 記下後重跑 1 次 brief 取下一個；無備援即停下回報 |
| `t3 (ECONNREFUSED)` 或無 `mcp__t3__*` | 改走 `t3_cli`，請使用者打 `/mcp` 選 t3 按 Reconnect |
| Git Bash 找不到 `t3` | PowerShell 打 `t3`、Git Bash 打 `t3.cmd`；仍無跑 `omnikit-capabilities` |
| Antigravity 報「sent nothing for 15 minutes」 | 先查交付檔與 `.done`；都在即驗收結案，不在才 send 續跑，不重複開線 |
| `log --from-brief` 找不到 pending | 未加 `--track` 或已記過：改用完整 `--task --class --thinking` |
| 驗收不過 | 照 `show` 順序升級，同一行記 `--escalations` 與 `--final-class` |
