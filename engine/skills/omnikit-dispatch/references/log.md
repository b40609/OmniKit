# 委派紀錄（log）全部旗標、統計與回溯對帳

`SKILL.md` 只列最常用的寫法；這份是全部旗標與欄位語意。指令路徑都相對於 `omnikit-dispatch` 這個 skill 的資料夾（`scripts/run.py`）；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

用 `brief --track` 拿到 `brief_id` 時，`log --from-brief <brief_id>` 會把沒顯式給的 `--task`、`--class`、`--thinking`、`--channel`、`--instance`
由 `~/.omnikit/dispatch/pending/<brief_id>.json` 帶入，沒給 `--duration-sec` 就用時間差算耗時；寫入成功後刪掉那個 pending 檔（`--dry-run` 不刪）。
沒給 `--from-brief` 時 `--task`、`--class`、`--thinking` 三個必填。

## 收完結果、settle 之前：記一行

一次委派一行（Schema v2，保留全部舊旗標向後相容）。重跑與升級記在同一行，`--class` 寫一開始派的類別，`--final-class` 寫最後過關的類別。

```
uv run scripts/run.py log --task <任務類型> --class <模型類別> --thinking <程度> --verdict <pass|fail|partial|skipped> \
  [--channel native|agy_cli|t3_cli|delegate_task|t3_thread_launch] [--instance <實例>] \
  [--retries N] [--retries-infra N] [--retries-quality N] [--escalations N] [--final-class <類別>] \
  [--origin field|eval|probe] [--role author|reviewer|prework|judge] [--infra <基礎設施問題>] \
  [--scope complete|capped_by_caller|truncated_by_model | --scope-capped] [--unverified] \
  [--subject-pass yes|no|na] [--model-ok yes|no|na] [--defect <缺陷類別>] \
  [--duration-sec <秒>] [--work <群組ID>] [--eval-ref-json <JSON>] [--effort-trial <降檔閘>] [--review-findings N] [--trial <試行>] \
  [--error <種類> | --error-text <原文>] [--resets-at <時間>] [--error-url <https://...>] [--control] [--note <一句話>]
```

- `--task`：共用層 `tasks` 的 key（docs、ui-small、readonly、code-small、synthesis、major-change、accounting、risk、orders、design-decision、hard-bug、acceptance-loop、verify、architecture）。級別與預設 `--role`（`verify` 為 `reviewer`，其餘 `author`）會自動帶出。
- `--verdict`：這次委派本身是否交出可用結果。`skipped` 是沒有驗收，或交付待查證加 `--unverified`（兩者 `model_ok` 皆為 `null`，不算進模型良率分母）。
- **審查者抓到真問題怎麼記（源頭防呆）**：當角色是 `reviewer`（例如 `verify`）且抓出被審物的真 bug 時，審查者本身是盡責成功的，請記 `--verdict pass --subject-pass no`（自動推導 `model_ok=true`）；若對 `reviewer` 記 `--verdict fail` 卻沒給 `--subject-pass` 也沒給 `--infra`/`--error`，腳本會直接擋下提示。
- **顯式標模型失敗必填缺陷**：傳 `--model-ok no` 時必須搭配 `--defect`（`wrong_fact`、`false_claim`、`missed_requirement`、`overreach`、`unfinished`、`low_quality`、`other`）。
- **基礎設施與範圍封頂去噪**：`--error`／`--error-text`（寫入 `log.jsonl` 並同步更新 `pool-state.json`）會自動映射 `--infra`（`quota`、`rate_limit`、`model_unavailable`、`auth`、`account_suspended`（`--error tos_banned` 對到這個）、`harness_timeout`、`harness_permission`、`harness_tooling`、`cancelled`），未通過且無模型缺陷時 `model_ok=null`；調研到 `omnikit-research` 的組數預算交卷記 `--verdict pass --scope-capped`（缺口寫在答案卡，不記 `partial`）；其他任務跑滿呼叫端指定的上限、交付不完整才記 `--verdict partial --scope-capped`（無缺陷時 `model_ok=true`）。
- `--origin`：預設 `field`（實地委派）；跑評測或模型探測請傳 `eval` 或 `probe`，避免污染實地良率。舊 `--control` 旗標保留向後相容（對照組標記）。
- `--instance`：用 delegate_task、t3_thread_launch 時寫 providerInstanceId，用 t3_cli 時寫 `--provider` 的值；原生子代理不用寫。
- `--effort-trial <名稱>`：這筆是降檔閘（共用層 `trials` 裡 `kind: effort` 的）其中一臂；類別、級別與 `--thinking` 要對得上那個閘的 `class`、`levels`、`arm`／`baseline`，對不上直接擋下。`brief --track` 有印就由 `--from-brief` 帶入（改了類別或思考程度就不帶）。
- `--review-findings N`：跨家審查確認的 P0／P1 數（選填）。降檔閘的真缺陷率看它，或同一個 `--work` 的實地（`--origin field`）、不同家審查者紀錄 `--subject-pass no`；同家或 `--origin eval` 的審查不算。降檔閘每個 `--work` 只算一次。
- `--trial <名稱>`：這筆是路由選項標的模型試行（例如 `gpt-shadow`）或深化區塊配對試行（`kind: brief_block`，例如 `ambitious-brief`，對照臂帶 `--control`）。brief 選到標 `trial` 的路由或啟用 `brief_trials` 時 log 樣板會印，`brief --track` 由 `--from-brief` 帶入（模型試行改了類別或思考程度就不帶；深化區塊試行維持同一任務類型即帶入）。`ambitious-brief` 兩臂各 >= 20 筆且已審 >= 10 筆時，注入臂真缺陷率 Wilson 95% 區間整段低於對照臂才建議轉正，否則或中位耗時增 >= 30% 無改善則建議退役。
- **跨家審查 3 輪硬斷路器（`--force-review`）**：`brief` 帶 `--author-class` 或 `--task verify` 時請一律傳 `--work <工作包或PR>`；同一 `(project, work_id)` 實質審查（排除 `skipped` 與未產出結論之額度／逾時基礎設施錯誤）達 3 輪後，第 4 次呼叫 `brief` 會直接硬攔截。若 R3 末輪修正已通過原審查者所有重現腳本＋全倉測試＋CI 全綠且無架構／安全變更，依個人合併規則直接合併並於回執註記（免加審第 4 輪）；若仍有雙方分歧、修不過或涉架構／安全變更，請停機以【等你決定】彙整殘留爭議交使用者拍板（僅使用者明確特批加審時才可傳 `brief ... --force-review "<使用者授權理由>"` 放行）。
- `--note`：一句話，不寫專案內容細節、不寫金鑰或 token。時間、專案名稱、規則版本、profile 自動帶；不確定先加 `--dry-run` 預覽。寫在本機 `~/.omnikit/dispatch/log.jsonl`，不進 repo、不上傳。

範例：Sonnet 做的文件驗收不過，改 Opus（同一級 effort）重跑後過關：

```
uv run scripts/run.py log --task docs --class claude-sonnet --thinking medium --verdict pass --escalations 1 --final-class claude-opus
```

## 看統計與唯讀回溯對帳

```
uv run scripts/run.py stats [--mode both|raw|clean] [--json]
uv run scripts/run.py backfill-audit [--limit 30] [--json]
```

- `stats`：預設 `both` 並列兩套視圖——去噪模型良率（只計 `origin=field` 且 `model_ok` 非空，改依 `level / judged_model / judged_thinking` 分組，附 Wilson 95% 信賴區間、`n < 20` 樣本提醒、觸頂警示與中位耗時）、基礎設施損耗率（依 `instance / channel`）、審查抓蟲率（`reviewer` 的 `subject_pass=false` 比率），以及原始一次通過率與試行判定（改以去噪 `model_ok` 為基準並並列原始率）。GPT 影子試行 `gpt-shadow` 只算帶 `--trial gpt-shadow` 而且級別、類別、檔位、角色對得上路由的紀錄，依級別、類別、角色分組，每組各 >= 20 筆、差距低於門檻且 Wilson 區間沒有整段低於基準才印「達轉正門檻，等你拍板」，並附跨家審查確認的真缺陷與額度問題筆數。降檔閘印兩臂對照（一次通過率、已審樣本的真缺陷率、升級次數、中位耗時，各附 Wilson 95% 區間；每個 `--work` 只算一次），兩臂各 >= 20 筆、差距 < 10 個百分點、真缺陷率 Wilson 區間重疊、中位耗時快 30% 以上才印「建議降檔，等你拍板」。試行的文字為統計建議，先依 `accounts.md` 檢查支配性與授權，勿把「等你拍板」直接送給使用者。
- `backfill-audit`：絕不改寫 `log.jsonl`，以讀取期投影 `project_record`（含複合缺陷覆寫保護與可選 `~/.omnikit/dispatch/annotations.jsonl` 覆寫）對帳全部紀錄，印出 `log_sha256` 零寫改證明、歸因分布表與前 30 筆真模型缺陷／複合缺陷清單。
