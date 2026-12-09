# 文字規則清債稽核：爭議條文消融預登記

- 寫於 2026-12-09（台北），**在跑任何校準或消融之前** commit 並 push；雜湊記在同目錄 `preregistration.sha256`。
- 題目與注入文字：`ablation/cases.yaml`；產生器：`ablation/build_suite.py`。這三個檔改了任何一個字就要重新預登記（新檔名、新雜湊），舊結果作廢不採用。
- 漏斗沿用 `engine/skills/omnikit-eval/scripts/skill_eval.py`（D-20261203-01）：`budget-check` → `calibrate`（裸模型、40%–90% 鑑別帶）→ `ablation`（`claude plugin eval --ablation with-without`）。不另造評分器或統計。

## 1. 要回答的問題

常駐文字裡有兩段「不可化約的判斷」還是「其實不需要」分不清，用消融決定去留：

| 編號 | 受測文字（base `ae53a3d`） | 常駐範圍 | 如果沒用，省多少 |
|---|---|---|---|
| E1 | `data/rules/baseline.md:18`「壓縮後原件必讀」 | 三家、所有專案、每一輪 | 120 B |
| E2 | `AGENTS.md:29-52`「十器官單一事實來源索引」 | OmniKit 專案的每一輪 | 3,705 B |

E2 這段只測「找檔案」的導覽功能。段內夾帶的規則片段（例如 `:33` 改常駐規則要遞增版本、`:52` 純手動技能的設定）在分類表另外逐條判，不靠這次消融決定。

## 2. 怎麼跑

- 受測模型 `sonnet`，評審 `haiku`（`claude plugin eval` 每題 3 票），每題 3 次。
- 受測文字由外掛的 SessionStart hook 印進對話（with 臂）；without 臂沒有外掛。2026-12-09 方法探針已確認：with 臂看得到注入文字，兩臂都看不到使用者層 `~/.claude/CLAUDE.md` 引用的真規則（子行程跑在 `claude-eval-*/home/cwd` 假家目錄）。
- 子行程環境：拿掉 `ANTHROPIC_`／`CLAUDE_` 開頭的變數，加上 `skill_eval.py` 既有的 `OMNIKIT_BLIND=1` 等隔離變數。
- fixture（假報告、repo 快照）放在 `%TEMP%\tra-fx`，題目用絕對路徑指過去，兩臂共用。E2 的 repo 快照是 `git archive ae53a3d`，拿掉 `AGENTS.md` 與 `CLAUDE.md`。
- 每批 <= 20 次（`budget-check` 的 `max_safe_runs`）；超過就照題目順序拆成兩批，各自跑 `ablation`，結果合併算平均。
- 成本上限：E1 校準 USD 1.50、消融 USD 2.00；E2 校準 USD 3.00、消融 USD 5.00（每批）。撞上限產生 `partial` 結果時，該批作廢重跑一次；再撞就判「量不到」。

## 3. 判定規則（照這張表，不事後改）

### 第一步：校準（裸模型，等於沒有這段文字）

| 校準結果 | 判定 |
|---|---|
| 4 題全部「過易」（裸模型 > 90%，即 3/3 全過） | **不需要**：模型不靠這段文字也做對 |
| 4 題全部「過難」或環境錯誤，且不符合 papercut 放行條件 | **量不到**：維持現狀，標「未證明有用」 |
| 有題目留下（40%–90%，或 E1 的 papercut 題 0% 且零環境錯誤，依 `--allow-papercut-zero` 放行） | 進第二步，只用留下的題目 |

E1 四題都改寫自真實翻車題庫（`PC-HIST-001`／`002`／`003`，見 `data/evals/2026-12-08-anti-rot-papercut-bank.json`），題名用 `pc-` 開頭並帶 `papercut` 標籤，所以校準帶 `--allow-papercut-zero`。E2 不是翻車題，不帶。

### 第二步：消融（with − without 的平均通過率差 `mean_delta`）

| `mean_delta` | 判定 |
|---|---|
| >= +0.17（12 次裡多過 2 次以上） | **保留**：文字有量得到的作用 |
| <= 0 | **不需要** |
| 介於兩者之間 | **不確定**：保留並標「樣本不足」 |

### 判定之後做什麼

| 標的 | 「不需要」 | 「保留」 | 「不確定」或「量不到」 |
|---|---|---|---|
| E1（安全底線檔內） | 只出**提案**，不直接刪；而且要附上已有的等效確定性護欄才提，沒有就寫「無等效護欄，維持保留」 | 保留原文 | 保留原文 |
| E2（專案層文字） | 從 `AGENTS.md` 刪掉這段，改成一行指向 `docs/architecture.md` | 保留，只做文字精簡 | 保留，只做文字精簡 |

## 4. 一起回報但不參與判定的數字

每臂的平均回合數、平均成本（`claude plugin eval` JSON 的 `turns`、`costUsd`）、E1 每題有沒有用 `Read` 讀原檔。

## 5. 已知限制（先寫下來，不當事後藉口）

- with 臂是「只有這段文字」對「什麼都沒有」，不是「全套規則」對「全套規則少這段」；條文之間的交互作用量不到。
- 注入方式是 SessionStart hook 的輸出，真實環境是 `CLAUDE.md`／`AGENTS.md` 系統訊息，位置與權重可能不同。
- 只測 Claude Sonnet；Fable、Opus、Codex、Antigravity 沒測。A7 回歸（2026-12-08）在 Fable 上量過「拿掉全部常駐規則」的對照組，那份結果另列為先驗，不混進這次判定。
- 每題 3 次，樣本小；判定門檻 0.17 是兩次之差，不是統計顯著。
