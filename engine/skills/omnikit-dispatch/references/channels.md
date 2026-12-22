# 管道細節：T3 MCP、t3 thread CLI、agy 無頭模式與 Antigravity 收尾

`SKILL.md` 只留選路與記錄的主流程；這份是要實際開對話、第一次接 T3 MCP 或回合卡住時才讀的細節。指令路徑都相對於 `omnikit-dispatch` 這個 skill 的資料夾（`scripts/run.py`）；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。
完整政策原文在 repo 的 `data/rules/dispatch-policy.md`（`channels`、`visibility`、`antigravity_turns`）。

## 記憶隔離（重大架構盲審與工具評測）

重大架構盲審（`architecture`）與工具評測子對話必須隔離跨對話記憶注入：用 `t3_project_list` 查得「No project」（`~/.t3/scratch`）的 `projectId`，傳給 `create_threads` / `t3_thread_launch` 或 `t3 thread start <No-project-id>` 開立獨立 Scratch 對話並將證據直接放入訊息（主控不跨目錄寫檔），或指定無記憶外掛實例；勿僅靠任務首行文字標記（`claude-mem` 會經 `SessionStart` 與 `PreToolUse:Read` 雙通道注入）。

## Gemini 派工檔位與實跑核對

Gemini 在 `target.options.thought_level` 或 `modelSelection.options` 指定 `high` 或 `xhigh`。CLI 用 `--option thought_level=high` 或明確的模型尾碼，兩者並用時必須一致。收到 PreToolUse 的 `harness_hooks.py` 會拒絕缺漏、過低或矛盾的檔位。現行 Codex／Claude／Antigravity 的 matcher 未涵蓋 T3 MCP 派工事件，直接呼叫 `delegate_task` 仍須由主控檢查參數。

收件時逐次比對 `executedModel`。離線查核可將含 `thread` 和 `recentRuns` 的 T3 JSON 傳給 `uv run engine/scripts/thread_triage.py --t3-json - --include-subagents`。低於 high 與回合結束後缺乏檔位證據分開列示。只含對話標題和狀態的清單不足以證明實跑檔位。

## 派給 Antigravity 的模型：照使用者的 visibility 偏好選管道

選到的類別是 Antigravity 的（gemini-pro、gemini-fast、gemini-carbon、gemini-orchestrator、antigravity-opus）時，管道照使用者 profile `dispatch.md` 的 `visibility`（沒寫用 `dispatch-policy.md` 的 `visibility.default`）。`show` 會印出這個使用者的偏好、該用的管道順序與退路。

- **visible**：開成 T3 看得到的對話，使用者能看 prompt 與過程。由上往下：主控在 T3 裡用 `delegate_task`；T3 外接了 T3 MCP 用 `t3_thread_launch`；沒接或 MCP 斷線（`ECONNREFUSED`）用 `t3_cli`（`t3 thread start . - --provider <實例> --model <帶程度的代號> --title "<標題>" --json`，見下面「t3 thread CLI」）。T3 沒在跑才退到 agy_cli，回報寫明「這次走無頭模式，T3 看不到」與原因。
- **headless**：走 agy 無頭模式（agy_cli，下面這節），在背景跑、比較省事，只看結果。要指定 agy 沒登入的帳號實例，或這台沒有 agy 時，改用 visible 的管道。

### agy 無頭模式（agy_cli 管道）

```
uv run scripts/run.py agy --class gemini-pro --thinking high --brief-file <任務說明檔> [--cwd <工作資料夾>] [--timeout 1800] [--result-file <交付檔>]
```

- 思考程度由腳本寫進模型代號（`gemini-4-hydrogen-xhigh`），不合政策的（共用層或個人層 `forbid_thinking` 禁用的檔位、超過上限）直接擋下。
- 任務說明照常寫明級別、思考程度、完成條件與交付位置；要改檔就說只能改哪些檔。腳本會在後面附上 uv、gh 的絕對路徑（agy 的終端機看不到使用者 PATH）。
- 輸出是 JSON 摘要；`ok` 是 false（終端機指令被拒、沒回覆、逾時）就當這次沒完成，看 `problems`。
- 要跑很久的（調研、大範圍閱讀）用背景執行，完成再收。
- 腳本用略過權限模式跑（無頭模式不能核准指令），並在任務說明前面固定加硬性限制：不 commit、不 push、不刪檔、不對外發送、不安裝。所以要 commit 或 push 的，由主控自己做。
- 腳本也固定加下一節的收尾規定。任務說明沒指定交付位置時，它寫進 `--result-file`（預設在暫存資料夾的 `omnikit-agy`）；輸出的 `result_file`、`done_marker` 說明交付檔與完成標記在不在。沒有標記只會出 `warnings`，不改 `ok`。
- 結果一律由主控驗收（讀它改的檔、跑測試），不要只看它的回覆。
- 記紀錄時 `--channel agy_cli --instance <antigravity 實例>`。

## 派給 Antigravity 的回合怎麼收尾（所有管道）

agy_cli、t3_cli、`t3_thread_launch`，主控在 T3 裡用 delegate_task 也一樣。原因：2026-11-18 歷史事件中 Antigravity 實例在 T3 寫完回報後，回合一直不結束，15 分鐘後 T3 印「Antigravity sent nothing for 15 minutes」把對話標成 failed。上游 T3 把這個逾時寫死成 15 分鐘，也不會偵測回合完成。同一次還因為在前景跑伺服器撞到 600 秒工具逾時。證據與出處在 `dispatch-policy.md` 的 `antigravity_turns`。

- **任務說明固定寫四件事**（agy_cli 由腳本自動加，其他管道由主控寫進說明）：
  1. 交付物先寫成檔案，路徑由你在說明裡指定。
  2. 最後一個動作是寫完成標記檔（交付檔路徑加 `.done`，例如 `report.md.done`），寫完才送出最後回覆。
  3. 最後回覆不超過 10 行，附上交付檔路徑。
  4. 伺服器、watcher 這類不會自己結束的程式一律背景啟動，不要在前景跑。
- **驗收**：
  - 有 T3 MCP：用 `t3_thread_wait` 搭配短逾時（約 60 秒）輪詢。看到完成標記，而且 1 到 2 分鐘沒有新活動，就呼叫 `t3_thread_interrupt` 中斷回合，再用 `t3_thread_organize` 帶 `action: "settle"` 結案。不用空等 15 分鐘。
  - 只有 t3_cli：t3 v0.1.10 的 `thread` 只有 list、start、send、show，沒有中斷子指令（2026-11-18 查 `--help`）。Antigravity 的長任務不加 `--wait`（回合卡住時會跟著等到逾時，推論，未實測），改用 `t3 thread show <id> --json` 看狀態並檢查完成標記；標記在就去驗收，回報裡列出對話 id 與標題，請使用者在 T3 停止並結案。
- **以「sent nothing for 15 minutes」失敗收場時**：先檢查交付檔和完成標記，不要直接重派。東西都在就當作完成，照常驗收並結案；不在就用 send 請它接著做。
- **使用者自己在 T3 開的對話**：看到回報檔已經出現、對話卻還顯示 working，跟他說直接按停止。
- 【待驗證】`t3_thread_interrupt` 能不能立刻收掉這種卡住的回合；中斷會不會把最後那則回覆一起吃掉；agy CLI 的無頭模式會不會有同樣的問題。下次實際發生時測。

## 不在 T3 裡也能開 T3 對話（T3 MCP 優先，t3_cli 是退路）

主控是 Claude Code、Codex 或 Antigravity 時，也能開 T3 對話、指定 T3 上的帳號實例與模型（例如 `antigravity_main` 加 `gemini-4-hydrogen-xhigh`），讓那條對話出現在 T3 側邊欄。**不要回答「這裡沒有 T3 工具，沒辦法派」**。有兩條路：

1. **T3 MCP（`t3_thread_launch` 管道，優先）**：能設思考程度、能自己結案。工具清單裡有 `t3_thread_launch` 就用它；沒有就先跑 `omnikit-capabilities` 看這個 agent 登記、授權了沒。
2. **`t3 thread` CLI（`t3_cli` 管道）**：這個 agent 還沒授權 T3 MCP 時用。不用登入，`t3 v0.1.12` 起支援 `--option id=value`，但目前沒有 settle 子指令。

### T3 MCP

- 接法（2026-11-18 用 Claude Code 實測通過）：`claude mcp add --scope user --transport http t3 http://127.0.0.1:3773/mcp`，再 `claude mcp login t3`。
  - login 要在互動式終端機跑：Bash 工具會回 `this isn't an interactive terminal`，請使用者在終端機分頁跑。
  - 核准頁要 Sign-in code 時，用 `t3 auth pairing create --ttl 10m` 產生，要用預設 scope；只給 orchestration 兩個 scope 的碼不能核准 Full access。
  - 瀏覽器跳到 localhost callback 連不上時，把完整網址貼回終端機的「paste the redirect URL」。
  - 核准一次有效 30 天；每個 `CLAUDE_CONFIG_DIR`、`CODEX_HOME` 都要各做一次。
  - Codex：`codex mcp add t3 --url http://127.0.0.1:3773/mcp` 再 `codex mcp login t3`（2026-11-19 實測 codex-cli 0.168.0：`add` 會寫進 `~/.codex/config.toml` 的 `[mcp_servers.t3]`，並偵測到 OAuth、直接印出授權網址等瀏覽器回呼；沒有核准時 `codex mcp list` 顯示 Not logged in。登入核准後能不能叫用 T3 工具【待驗證】）。
- 在外部 agent 用 `t3_thread_launch`，不要用 `delegate_task`（會回錯）。
- 斷線（2026-11-21 查證）：看到 `t3 (ECONNREFUSED)` 或工具清單沒有 `mcp__t3__*`，代表這段對話開的時候 T3 在重啟、更新或沒開，不是沒裝。agent 不能自己重撥：請使用者在本對話打 `/mcp` 選 t3 按 Reconnect，同時改走 `t3_cli`，不要回答派不了。SessionStart hook `t3_watch.py` 會在連不上時叫起 T3 並留提醒。
- 思考程度：`modelSelection.options` 是陣列，例如 `[{id: "thought_level", value: "xhigh"}]`。claudeAgent 系列的 id 是 `effort`（low、medium、high、xhigh、max、ultrathink），antigravity 是 `thought_level`（low、medium、high、xhigh；Carbon 最高 high；個人層 `forbid_thinking` 禁用的檔位不要用），codex（GPT）是 `reasoningEffort`（low 到 ultra；Luna 沒有 ultra；max、ultra 只在使用者明確指定時用），顯式傳 `serviceTier`，值取本次 brief 的 options。換實例、排隊、重試均重取 brief，禁止沿用過期 priority；值以 `orchestrator_capabilities` 查到的為準（2026-11-25 實查 7 個 Antigravity 實例皆列出 Neon、Hydrogen、Carbon）。
- 結案：`t3_thread_organize` 帶 `action: "settle"` 與 `threadId`，再用 `t3_thread_read` 回讀確認 `settled: true`。
- 記紀錄時 `--channel t3_thread_launch --instance <實例>`。

### t3 thread CLI

- PowerShell 打 `t3`；Git Bash 要打 `t3.cmd`。`%USERPROFILE%\.t3\bin` 只有 `t3.cmd`，Bash 只會自動補 `.exe`，所以 Bash 的 `command -v t3` 找不到，不代表沒裝。先 `t3 --version` 確認；找不到就跑 `omnikit-capabilities` 的清點。
- 開對話（`.` 是目前 repo；也可以填 project id 或那個專案裡的路徑）：

  ```
  t3 thread start . "<任務說明>" --provider <實例> --model <模型代號> --title "<標題>" --json --wait
  ```

  - `--provider` 是 profile `dispatch.md` 裡 `instances` 的 key，要和 `--model` 一起給。
  - 任務說明很長時訊息填 `-`，從 stdin 讀：`Get-Content brief.md -Raw | t3 thread start . - --provider ... --model ...`。
  - 要獨立 worktree：加 `--worktree <分支或 commit>`，可再加 `--branch <新分支名>`。
  - `--wait` 等它做完並印回覆；結束碼 1 是執行失敗、2 是對話在等人回答（用 `send` 回它）。不加 `--wait` 就只印對話 id，適合長任務。
- 之後：`t3 thread show <id> --json` 看狀態與最新訊息；`t3 thread send <id> "<訊息>" --wait` 追問；`t3 thread list --json` 列出對話。
- 限制（t3 v0.1.12）：已支援 `--option id=value`（例如 `--option thought_level=xhigh`、`--option effort=high`；GPT 是 `--option reasoningEffort=high --option serviceTier=<brief 給的值>`，可重複帶兩個選項【待驗證】），Antigravity 也可把程度寫進代號（`gemini-4-hydrogen-xhigh`）；目前沒有 settle 子指令，主控有 T3 MCP 就用 `t3_thread_organize` 結案，沒有就在回報裡列出對話 id 與標題，請使用者在 T3 結案。
- 記紀錄時 `--channel t3_cli --instance <實例>`。

### 和其他管道的分工

同供應商、不用指定帳號 → 原生子代理；Antigravity 的模型 → 照使用者的 `visibility`（visible：主控本身在 T3 裡用 delegate_task，T3 外接了 T3 MCP 用 `t3_thread_launch`，沒接用 `t3_cli`；headless：agy_cli）；要指定 T3 的帳號實例一律走 T3 的管道。結果一律由主控驗收。
