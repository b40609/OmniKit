# OmniKit Personal Pack（個人擴充包）

本目錄宣告 OmniKit v3 的 **個人擴充包（Personal Pack）** 模組邊界，與核心層（Core：規則同步、確定性護欄、記憶層與基礎健檢）清楚隔離。

## 內聚單元

1. **`dispatch_pool`（原子單元）**：`dispatch`、`accounts`、`account_pool`、`routing_compiler`、`model_roster`、`pool_setup`。四向環狀依賴必須整組啟用或停用，不得拆半。
2. **`t3_multi_instance`**：`t3_privacy`、`t3_watch`、`codex_app_paths`。服務 Windows 本機多實例與 T3 shadow 目錄檢查。
3. **`personal_workflow`**：`papercut`、`warroom_hook`（`anti_rot` 屬 Core 選配，由 `OMNIKIT_CORE_ONLY=1` 於 Hook 層停用）。

## 切換純核心模式（Core-only）

所有腳本檔案維持原位（`engine/scripts/`），確保既有 CLI 指令與 Windows Junction 路徑 100% 相容。設定環境變數即可整包停用個人擴充：

```bash
OMNIKIT_CORE_ONLY=1 python3 engine/scripts/doctor.py
OMNIKIT_CORE_ONLY=1 python3 engine/scripts/packs_manifest.py
```
