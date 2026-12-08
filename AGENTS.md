# OmniKit — AI Coding Agent 專案工程底線（AGENTS.md）

本檔為所有進入 OmniKit 倉庫工作的 AI Coding Agent（Claude Code、Codex、Antigravity、T3 Code）必讀之單一真源工程底線；同目錄 `CLAUDE.md` 以 `@AGENTS.md` 單行橋接引入本檔，嚴禁雙份獨立維護。

## 1. 改碼後必跑確定性驗證閘門（Sensors）

任何修改 `engine/`、`scripts/`、`data/` 或 `tests/` 後，提交與宣告完工前必須依範圍執行下列指令並確認全綠：

| 修改範圍 | 必跑確定性指令 | 通過標準 |
|---|---|---|
| 全倉單元測試（Windows 防系統 Temp 權限衝突） | `uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"` | `0 failed`，嚴禁新增無條件 skip，不在工作區殘留未追蹤暫存目錄 |
| 名冊、常駐預算棘輪、補丁旁註與 Skill Linter | `uv run engine/scripts/validate.py` | `exit 0`；硬規則 `SKL-001`–`SKL-009` 與 `data/rules/budget.yaml` 0 錯誤 |
| 入口接線、文件符號防漂移與 AST 考卷保護鎖 | `uv run engine/scripts/wiring_audit.py --check-tests` 及 `uv run engine/scripts/wiring_audit.py --selftest` | 0 項斷頭接線或假綠燈異常；既有 `tests/` 考卷斷言無未授權刪減或放寬 |
| 工具卡或模組變更（`data/tools/*.yaml`、`data/modules/`） | `uv run engine/scripts/build.py` 後再跑 `uv run engine/scripts/build.py --check` | 同步更新 `.claude-plugin/marketplace.json` 與 `.agents/plugins/marketplace.json` |
| 無帳本同步、健檢與工作台變更 | `uv run engine/scripts/sync.py --selftest`、`uv run engine/scripts/doctor.py --selftest`、`uv run engine/scripts/kit.py --selftest` | 全部自測通過；隔離測試必經 `engine/scripts/homes.py::isolated_environ` 確保真家目錄零變動 |
| 分派、審查斷路器與帳號池變更 | `uv run engine/scripts/dispatch.py --selftest`、`uv run engine/scripts/accounts.py --selftest`、`uv run engine/scripts/account_pool.py --selftest` | 全部自測通過；`brief` 輸出硬卡 `<= 1,500 bytes` |
| 技能前置查證或護欄變更 | `uv run engine/skills/ambitious/scripts/prep.py --selftest`、`uv run engine/scripts/done_check.py --selftest`、`uv run engine/scripts/anti_rot.py --selftest`、`uv run engine/scripts/thread_triage.py --selftest` | 全部自測通過；唯讀連線絕不寫鎖外部資料庫 |
| Python 靜態檢查 | `uv run --with ruff ruff check <修改的 .py 檔>` | `0 error`（禁止為湊綠燈放寬 lint 設定） |

快速驗收指令組（提交 PR 前一鍵串跑）：

```powershell
uv run engine/scripts/validate.py
uv run engine/scripts/build.py --check
uv run engine/scripts/wiring_audit.py --check-tests --base origin/main
uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"
```

## 2. 十器官單一事實來源索引（Single Source of Truth）

1. **全域與專案雙層規則編譯**：
   - 來源：`data/rules/baseline.md`、`data/rules/dispatch.md`、`data/rules/budget.yaml`、`data/rules/patches.yaml`。
   - 編譯器：`engine/scripts/profiles.py`（Antigravity 單檔硬上限 `24,000 bytes`，Codex 上限 `32 KiB`；修改常駐規則文字時須同步遞增 `baseline.md` 規則版本）。
2. **無帳本跨三家同步與啟動預算治理**：
   - `engine/scripts/sync.py`：Skills 目錄連結、薄外掛、MCP 與 `sync_project_bridges` 跨專案 `@AGENTS.md` 橋接對帳。
   - `engine/scripts/doctor.py`：端到端健檢、`check_startup_token_audit` 三家真實開局總 Token 審計與 T3 狀態巡檢。
   - `engine/scripts/homes.py`：多帳號設定目錄探索與沙盒隔離。
3. **確定性護欄 Hooks 與考卷鎖**：
   - `engine/scripts/harness_hooks.py`（PreToolUse 攔截 `--no-verify` 與機密讀取、Antigravity 壓縮探針與 Stop 守衛）、`engine/scripts/anti_rot.py`（防上下文壓縮失真錨點帳本、六大復原核對、跨專案勾稽與紅綠燈水位表）、`engine/scripts/thread_triage.py`（USD 0 離線高風險對話漏斗探針）。
   - `engine/scripts/claim_check.py`（擋未查證之「做不到」）、`engine/scripts/done_check.py`（Stop 完工回執閘門）。
   - `engine/scripts/fs_guard.py`（唯讀任務前後 SHA-256 雜湊守衛）、`engine/scripts/wiring_audit.py::scan_test_tampering_ast`（AST 考卷斷言保護）。
4. **多帳號分派、降檔閘與 3 輪審查斷路器**：
   - `data/rules/dispatch-policy.md`、`engine/scripts/dispatch.py`（日常選路一律走 `<= 1,500 B` 之 `brief`，同一 `work_id` 跨家審查硬上限 3 輪）。
   - `engine/scripts/accounts.py`、`engine/scripts/account_pool.py`（只讀 T3 快取 `usageLimits`，硬過濾已到期／已從 T3 移除之孤兒實例，絕不讀取或搬移 OAuth Token）。
5. **狀態板與跨專案記憶橋接**：
   - `engine/scripts/status.py`（本機優先 `NOW.md` 與交接管理）。
   - `engine/scripts/omnikit_mem.py`（PATH 指令 `omnikit-mem`：三步檢索 `mem_search.py`、踩坑與收尾摘要 `mem_notes.py`；真相是 `<status>/<專案>/{pitfalls,summaries}` 文字檔，`index.sqlite` 可重建、`episodic.sqlite` 只增不刪）。
   - `engine/skills/ambitious/scripts/prep.py`（同時檢索 `omnikeep.db` 活卡、`internalized_ledger.jsonl` 已消化／已淘汰帳本與 `<status>/<專案>/{decisions,specs,reports}`）。
6. **分級調研與競品巡檢**：`engine/skills/omnikit-research/scripts/sweep.py`、`engine/scripts/competitor_watch.py`。
7. **工具評測、決定帳與自進化**：`engine/scripts/dispositions.py`、`engine/scripts/routing_compiler.py`、`engine/skills/omnikit-eval/`。
8. **對話生命週期與戰情快照**：`engine/scripts/kit.py`（`~/.omnikit/kit.yaml` 排他鎖寫入與 `kit.py next`）、`engine/cockpit/collector.py` 與 `engine/cockpit/threads_gov.py`（單一計算源產出 `snapshot.json` 與主線 sidecar 保護）、`engine/cockpit/previews.py`（單埠 `:3780` 沙盒預覽畫廊與 `scripts/cockpit.py preview` CLI 閉環）。
9. **前端工程底線與真機驗收**：`engine/skills/omnikit-mobile-web/`、`engine/skills/omnikit-verify/`、`engine/scripts/cleanroom_e2e.py`（Chromium + WebKit 雙視口 0 錯誤門檻）。
10. **內建按需與純手動斜線技能**：`engine/skills/`（設 `disable-model-invocation: true` 之純手動技能如 `ok`、`omnikit`、`ambitious`，須同步配置 `agents/openai.yaml` 的 `allow_implicit_invocation: false` 以維持三家 0 常駐描述開銷；純手動技能的 description 只給真人在 `/` 選單看，寫一句白話、<= 60 字；`/omnikit` 與 `/ok` 共用 `engine/skills/ok/SKILL.md` 一份選單，`omnikit` 只轉發；不帶 `omnikit-` 前綴的新技能要加進 `sync.py` 的 `STANDALONE_OMNIKIT_SKILLS`）。

## 3. 考卷保護區與反假綠燈鐵律（不可妥協）

1. **禁止考生偷改考卷**：
   - 實作分支嚴禁為了讓測試轉綠而刪減、註解或放寬 `tests/` 與各腳本 `--selftest` 內的既有斷言（例如刪除 `test_*`、減少斷言數、偷改期望常數值、將 `==` 放寬為 `in`／`>=`／`!=`／truthiness、把具體例外放寬為 `Exception`、或換成 `assert True`）。
   - `engine/scripts/wiring_audit.py --check-tests` 會以 AST 比對基準分支與當前分支的測試斷言多重集差集並強制阻斷揭露；因功能正式退役而需移除或更新舊測試時，必須在 commit 訊息明寫 `tests-removed: <具體理由>`。
2. **禁止假綠燈與吞錯**：嚴禁新增無條件 `@pytest.mark.skip`、`@unittest.skip`、`test.skip('...')`、`.only`，或在 GitHub Actions workflow 加 `|| true` / `continue-on-error: true`。
3. **保護既有對照實驗基準**：`engine/scripts/done_check.py` 在結算日前維持預設 `log` 模式，未經明確指示不得更改其既有攔截主判定條件以免污染歷史回放分母（新增提醒一律放入 `Result.hints`）。

## 4. 安全、隱私與分支工作流紅線

- **零遞迴刪除與零覆寫手寫規則**：`engine/scripts/sync.py` 與 `engine/scripts/doctor.py` 原始碼嚴禁呼叫遞迴刪除函式（由 `doctor.py` 靜態守門）；`sync_project_bridges` 僅在目標專案具備 `AGENTS.md` 且完全不存在 `CLAUDE.md` 時以排他模式新建 `@AGENTS.md`，絕不覆寫任何既有手寫 `CLAUDE.md`。
- **公開倉庫零私密字串**：本倉庫為公開開源專案，程式碼、測試樣本、文件與 commit 訊息嚴禁出現個人帳號實例名、真實信箱、內部機器名、API key 或 token（提交與 CI 皆跑 `gitleaks` 與 `engine/scripts/privacy_rules.py` 掃描；測試一律使用 `ag_main`、`cl_a`、`example` 等假代號）。
- **隔離分支與 PR 門檻**：`main` 分支受保護，嚴禁直接推送 `main` 或使用 `git commit --no-verify`；所有程式碼修改一律於獨立 git worktree 分支進行，經跨家對等唯讀審查（同一 `work_id` 硬上限 `<= 3` 輪）與 GitHub Actions CI 全綠後合併。
- **Antigravity 額度與條款防呆**：派送 Antigravity 任務一律使用預設通用 Agent，嚴禁建立或傳入自訂 `--agent`（官方 2026-11-27 確認其扣額高於預設 Agent、11-30 撤回加價並改尋其他防濫用機制，見 antigravity-cli#1890；「4 倍」僅為社群實測）；未登記 `owner: self` 之實例一律拒用。
