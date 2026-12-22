# OmniKit — AI Coding Agent 專案工程底線（AGENTS.md）

## 1. 改碼後必跑確定性驗證閘門

改 `engine/`、`scripts/`、`data/` 或 `tests/` 後，提交與宣告完工前跑下面這組並確認全綠，改到哪支腳本再加跑它的 `--selftest`。CI（`.github/workflows/validate.yml`）會跑全部 selftest、`build.py --check`、隱私掃描與 PR 的考卷保護鎖，紅燈不合併。

```powershell
uv run engine/scripts/validate.py
uv run engine/scripts/build.py --check
uv run engine/scripts/wiring_audit.py --check-tests --base origin/main
uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"
uv run --with ruff ruff check <修改的 .py 檔>
```

- pytest 要帶 `--basetemp`（Windows 系統 Temp 權限衝突），跑完不在工作區留未追蹤暫存目錄。
- ruff 不在 CI：要 `0 error`，不為湊綠燈放寬 lint 設定。
- 寫隔離測試一律經 `engine/scripts/homes.py::isolated_environ`，真家目錄零變動；唯讀連線外部資料庫絕不寫鎖。

## 2. 單一事實來源索引

1. 規則編譯：
   - 來源：`data/rules/baseline.md`、`data/rules/dispatch.md`、`data/rules/budget.yaml`、`data/rules/patches.yaml`。
   - 編譯器：`engine/scripts/profiles.py`。
2. 跨三家同步與啟動預算：
   - `engine/scripts/sync.py`：技能連結、薄外掛、MCP、`sync_project_bridges` 跨專案 `@AGENTS.md` 橋接。
   - `engine/scripts/doctor.py`：健檢、`check_startup_token_audit` 開局 Token 審計。
   - `engine/scripts/homes.py`：多帳號設定目錄與沙盒隔離。
3. 確定性護欄與考卷鎖：
   - `engine/scripts/harness_hooks.py`：擋 `--no-verify` 與機密讀取、Stop 守衛。
   - `engine/scripts/anti_rot.py`：壓縮防失真錨點；`engine/scripts/cred_redact.py`：交接與記憶摘要共用的帳密遮罩；`engine/scripts/thread_triage.py`：高風險對話探針。
   - `engine/scripts/claim_check.py`：擋未查證的「做不到」。
   - `engine/scripts/done_check.py`：完工回執。
   - `engine/scripts/fs_guard.py`：唯讀任務雜湊守衛。
   - `engine/scripts/wiring_audit.py::scan_test_tampering_ast`：考卷斷言保護。
4. 分派與帳號：
   - `data/rules/dispatch-policy.md`、`engine/scripts/dispatch.py`：`brief` 選路、3 輪審查斷路器。
   - `engine/scripts/accounts.py`、`engine/scripts/account_pool.py`：只讀 T3 快取 `usageLimits`，不碰 OAuth Token。
5. 狀態板與記憶：
   - `engine/scripts/status.py`：`NOW.md` 與交接。
   - `engine/scripts/omnikit_mem.py`（`omnikit-mem`）：`mem_search.py` 檢索、`mem_notes.py` 踩坑與收尾摘要；真相是 `<status>/<專案>/{pitfalls,summaries}` 文字檔，`index.sqlite` 可重建、`episodic.sqlite` 只增不刪。
   - `engine/skills/ambitious/scripts/prep.py`：OmniKeep 活卡、已消化帳本與 decisions／specs／reports 檢索。
6. 調研與競品巡檢：`engine/skills/omnikit-research/scripts/sweep.py`、`engine/scripts/competitor_watch.py`。
7. 工具評測與決定帳：`engine/scripts/dispositions.py`、`engine/scripts/routing_compiler.py`、`engine/skills/omnikit-eval/`。
8. 對話生命週期與控制面板（Cockpit）：
   - `engine/scripts/kit.py`：工作台與個人設定狀態。
   - `engine/cockpit/server.py`、`engine/cockpit/memory_view.py`、`engine/cockpit/static/`：`:3780` 按需啟動三頁本機控制台（環境設定、健康診斷、記憶瀏覽；不開機自啟），CLI 為 `scripts/cockpit.py`。
   - `engine/cockpit/collector.py`、`engine/cockpit/threads_gov.py`、`engine/cockpit/previews.py`：後端戰情 `snapshot.json`、對話暫緩與沙盒預覽畫廊 API 相容層（供 `t3-deskcat` `:8765` 與 `scripts/cockpit.py preview` CLI 呼叫）。
9. 前端與真機驗收：`engine/skills/omnikit-mobile-web/`、`engine/skills/omnikit-verify/`、`engine/scripts/cleanroom_e2e.py`。
10. 內建技能：`engine/skills/`（純手動技能的開關與 `openai.yaml`、描述長度、`/ok` 與 `/omnikit` 共用選單、`sync.py` 的獨立技能名單都由 validate 與測試把關）。

## 3. 考卷保護區（不可妥協）

- 不為了讓測試轉綠而刪減、註解或放寬 `tests/` 與各腳本 `--selftest` 的既有斷言；`wiring_audit.py --check-tests` 會以 AST 比對並阻斷（CI 對 PR 會跑）。功能正式退役要移除或改舊測試，commit 訊息寫 `tests-removed: <具體理由>`。
- `engine/scripts/done_check.py` 結算日前維持預設 `log` 模式，未經明確指示不改既有攔截主判定條件（免得污染歷史回放分母）；新提醒放 `Result.hints`。

## 4. 安全、隱私與分支工作流

- 公開倉庫：程式碼、測試樣本、文件與 commit 訊息不放個人帳號實例名、真實信箱、內部機器名或金鑰（pre-commit 與 CI 跑 gitleaks 與 `engine/scripts/privacy_rules.py`）；測試一律用 `ag_main`、`cl_a`、`example` 這類假代號。
- 改碼走獨立 worktree 分支與 PR（`main` 有分支保護），commit 不加 `--no-verify`，跨家審查與合併照 `data/rules/dispatch.md`。
- 派 Antigravity 一律用預設通用 Agent，嚴禁建立或傳入自訂 `--agent`；未登記 `owner: self` 的實例一律拒用。
