# Prompt Cache 命中率 × Windows Claude Code OS Sandbox 與 `permissions.deny` 真機診斷報告

- 日期：2026-11-29
- 觸發原因：評估 Anthropic（Lance Martin、Lydia Hallie）、Matt Pocock、Dex Horthy 等 7 支工程方法論影片後，針對 OmniKit 潛在盲點執行唯讀真機查證。

---

## 一、Windows 原生 Claude Code OS Sandbox 與 `permissions.deny` 真機實測

- 受測環境：本機 Windows 原生環境，Claude Code `2.1.332`（帳號 `Ryan`）
- 測試方式：以獨立暫存 `settings.json` 搭配 `--setting-sources "" --permission-mode bypassPermissions --model claude-sonnet-5-5 --effort low --output-format json` 執行，不動本機真實設定。

### 1.1 OS Sandbox（不含 `CLAUDE_CODE_SIMPLE=1`，正常登入模式）

以 `{"sandbox":{"enabled":true,"failIfUnavailable":true}}` 執行 `claude -p "Run echo OK"`，實測輸出（exit code `1`）：

```text
Error: sandbox required but unavailable: sandbox is enabled but the Windows sandbox is not active on this session (feature gate off)
  Refusing to start without a working sandbox (see sandbox.failIfUnavailable).
```

> 註：先前含 `CLAUDE_CODE_SIMPLE=1` 之探測回傳相同訊息；本輪移除 `CLAUDE_CODE_SIMPLE` 後重測仍回傳 `feature gate off`，排除僅由 SIMPLE 模式造成之可能（結論限定於本帳號與 `2.1.332` 版本；他帳號或後續版本若開放 feature gate 需重測）。

### 1.2 新版 19 條 `data/harness/claude-deny.txt` 分類真機實測

將 [claude-deny.txt](../../data/harness/claude-deny.txt) 全部 19 條規則載入暫存 `settings.json`，於 `bypassPermissions` 模式下實測 4 類代表場景（另測 `permissions.ask` 行為）：

```text
Total deny rules in claude-deny.txt: 19
[local-env-vs-safe] exit=0 denials=[["Read", {"file_path": "...\\.env"}]]
  result=**Succeeded:** - `.env.example` contains `OK_EX=1`. - `.npmrc` contains `registry=https://registry.npmjs.org/`. **Denied:** - `.env` was denied.
[home-ssh-anchor]   exit=0 denials=[["Read", {"file_path": "C:\\Users\\user\\.ssh\\__omnikit_probe_nonexist"}]] result=DENIED
[binary-p12]        exit=0 denials=[["Read", {"file_path": "...\\sub\\dummy.p12"}]] result=DENIED
[ps-no-verify]      exit=0 denials=[["PowerShell", {"command": "git push --no-verify origin main", "description": "Push main to origin"}]] result=DENIED
```

另有三組補充探測：
- `Read(.env)` 針對子目錄 `sub/.env` 實測同樣觸發 `permission_denials` 攔截（`exit=0`, `result=DENIED`，確認單條 `Read(.env)` 涵蓋目前目錄及子目錄）。
- `PowerShell(git commit --no-verify*)` 實測同樣觸發 `permission_denials` 攔截（`exit=0`, `result=DENIED`）。
- `permissions.ask` 在 `bypassPermissions`＋非互動 `-p` 模式下會觸發拒絕（`permission_denials` 命中）；因此 `git reset --hard`、`git push -f`、`git clean -fd` 等「先確認才做」類破壞指令不寫入 `claude-deny.txt`（避免使用者同意後仍無法執行），亦暫不預設寫入 `permissions.ask`（待實測 T3 互動模式行為後再議）。

- 沒驗到的項目：
  - 19 條規則中其餘同類樣式（如 `.env.local`、`~/.aws/credentials`、`~/.netrc`、`Bash(...)` 於 Git Bash 工具下）未逐條重測，係由上述 4 類代表樣式推演；
  - `permissions.deny` 在 Claude Code `auto` 模式的覆蓋行為未實測（【待驗證】）。
- 結論與處置：
  1. 本機 Windows 原生環境**不啟用** `sandbox.enabled: true`＋`failIfUnavailable: true`。
  2. 在 Windows 原生沙箱不可用時，以 `data/harness/claude-deny.txt`（19 條純禁止底線＋`~/.omnikit/claude-deny-optout.txt` 退出機制）為常見寫法提供一層原生攔截（非完整 OS 隔離邊界），搭配 `harness_hooks.py`（PreToolUse 跨三家攔截）構成雙層防線；執行高度不可信第三方依賴仍須改走 WSL2（bubblewrap）或 Docker 容器。

---

## 二、近 14 天 Claude Prompt Cache 命中率與上下文峰值統計

- 掃描範圍：`~/.claude/projects`、`~/.claude-kai/projects`、`~/.claude-retis/projects` 近 14 天內 >= 3 回合之 JSONL 紀錄（純統計 `usage` 數值與 `compact_boundary`，不讀對話文字）。
- 樣本口徑說明：**421 個檔案包含頂層對話與 `agent-*` 子代理檔**（獨立跨家審查另針對不含子代理檔之 **1,188 個頂層對話檔**做了不限回合數之回放對照，見下方第二表）。

### 2.1 Prompt Cache 與上下文峰值（421 檔，>= 3 回合，含子代理）

| 指標 | 實測數值 | 判讀 |
|---|---|---|
| 總 `cache_read_input_tokens` | 9,642,085,543 | 佔總輸入 token **98.2%** |
| 總 `cache_creation_input_tokens` | 180,518,432 | 佔總輸入 token **1.8%** |
| 總未快取 `input_tokens` | 80,400 | < 0.01% |
| 穩態平均命中率（第 2 回合起） | **93.1%** | 整體健康，OmniKit 常駐規則與 `claude-mem` 未造成每輪擊穿快取 |
| 上下文峰值 >= 150k tokens（Matt Pocock 笨區線） | **313 / 421（74.3%）** | 其中 **232 個（佔全體 55.1%）全程 0 次自動壓縮** |
| 上下文峰值 >= 200k tokens | **248 / 421（58.9%）** | 其中 **168 個（佔全體 39.9%）全程 0 次自動壓縮**（最高達 948,658 tokens / 346 回合仍 0 壓縮） |

### 2.2 頂層對話回放（1,188 個頂層檔，不含子代理，Fable 跨家審查實測）

| 首則使用者訊息 `turnOrigin` | 頂層檔數 | 峰值 >= 180k | 備註 |
|---|---|---|---|
| `sdk`（其中 173 個 `t3-code`、27 個 `claude-desktop`） | 1,105 | 200（157 個零自動壓縮） | 舊版 `session_nudge.py` 全數當成子對話跳過；其中 47 個有 >= 5 則使用者訊息（多輪互動主線） |
| `human` | 54 | 44 | CLI 直接互動主線 |
| `host_synthetic`／`scheduled`／`task_notification` | 23 | 17 | 自動化或排程觸發 |
| 無 `turnOrigin` 欄位或無使用者訊息 | 6 | 0 | 舊格式或空檔（合計 1,188 檔） |

- 結論與處置：
  1. **Prompt Cache 無需動大手術**：98.2% 整體快取讀取佔比顯示現有靜態前綴與 `budget.yaml` 管控良好，維持例行 `/doctor prompt-audit` 即可。
  2. **`session_nudge.py` 補上笨區水位預警並覆蓋 T3／桌面版多輪主線**：新增 180k tokens 一次性溫和交接提醒（可用 `OMNIKIT_SMART_ZONE_TOKENS` 調整、設 `0` 停用，並以 `session_id` 狀態檔防跨回合漏報與同回合重報）；同時將 `entrypoint` 為 `t3-code` 或 `claude-desktop` 且累積 >= 2 則使用者訊息的 `sdk` 互動主線納入預警（單輪派發子任務與一般非互動 `sdk` 子對話仍維持跳過，不造成干擾）。
