# 文字規則清債稽核：消融預登記 v2（v1 因環境假象作廢）

- 寫於 2026-12-09 03:25（台北），**在跑 v2 任何校準或消融之前** commit 並 push；雜湊記在 `preregistration-v2.sha256`。
- 題目 `ablation/cases.yaml` 與產生器 `ablation/build_suite.py` 跟 v1 一字不差（雜湊與 `preregistration.sha256` 相同）。
- 判定規則、門檻、模型、次數、成本上限、拆批方式：**全部沿用 v1**（`preregistration.md` 第 2、3、4 節），這份只寫改了什麼。

## v1 為什麼作廢

v1 的 E1 消融與 E2 校準跑完後讀原始回覆，發現 `claude plugin eval` 的子行程是 don't ask 權限模式，讀 cwd 以外的路徑（fixture 都在 `%TEMP%\tra-fx`）一律被拒：

- E1 with 臂 12/12 次都去讀原檔，全被擋，只能照摘要作答，評審判 FAIL。
- E2 裸模型 12/12 次的 `Grep`／`Glob` 被擋，回覆「工具被拒絕，沒辦法找」，評審判 FAIL。
- `skill_eval.py` 的環境錯誤偵測只看評審說明，沒看受測者的回覆，所以 v1 全部記成 `env_errors: 0`。

這是量測環境壞掉，不是條文有沒有用。v1 的原始結果留在 `results/v1/`，**不參與任何判定**。v1 預登記第 3 節「全部過難或環境錯誤 → 量不到」照字面套在 E2 v1 上是「量不到」；E1 v1 消融沒有對應條款，一併作廢。

v1 有一個可以報告的副產品（預登記第 4 節的回報項，不參與判定）：E1 with 臂 12/12 次嘗試讀原檔，without 臂 6/12 次。

## v2 只改兩件事

1. **授權讀 fixture**：校準與消融都加 `--allow-tools`，只放行 fixture 目錄底下的讀取與搜尋（`Read`／`Glob`／`Grep` 各三種路徑寫法：`//c/…/tra-fx/**`、`C:/…/tra-fx/**`、`//C:/…/tra-fx/**`）。2026-12-09 方法探針已確認這樣 `Read` 讀得到。不放行寫檔、Bash 或其他路徑。
2. **環境錯誤偵測**：`skill_eval.py` 的 `_run_has_env_error` 另外檢查受測者回覆裡的「don't ask 模式／權限被拒」字樣（同一個 PR 的修改，附 selftest）。校準時這種題目歸「環境錯誤」淘汰，不再當成過難題。

## 已知偏差（照實寫）

- v2 的題目與判定規則雖然沒改，但作者已經看過 v1 的回覆，知道 with 臂傾向去讀原檔。v2 不是對作者全盲；能保證的只有「規則在看到資料前就寫死、沒有因為資料而調整」。
- 其餘限制同 v1 第 5 節。

## 補記（03:21，仍在任何 v2 結果產生之前）

第一次啟動 v2 校準時，`claude plugin eval` 直接拒跑：`--allow-tools` 是可變長度參數，把排在後面的評測目標路徑也吃成工具名（`Error: --allow-tools takes tool names …`），兩個標的都沒有產生任何結果。修法是 `build_claude_eval_cmd` 把目標放在 `--allow-tools` 前面（附 selftest）。`skill_eval.py` 因此改過，`preregistration-v2.sha256` 重算；題目、產生器與判定規則沒動。
