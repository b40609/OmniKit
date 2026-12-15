# 派工原則

隨時要守的幾條在常駐的 `data/rules/dispatch.md`；下面是派工當下才需要的原則。

## 什麼時候派、誰來派

- **什麼時候派**：省稀缺的額度、平行、把很長的輸出隔在主對話外、要一個沒看過過程的審查者。派出去不會讓答案更好；範圍清楚的小修改留在主線做。
- **誰來派**：結果要回到同一個決定的（前置苦工、調研、審查），由主控派。彼此獨立的工作包，各開一條對話。
- 帳號設定在個人 profile 的 `dispatch.md`（不常駐載入）；沒有那份就只用目前這個 agent 的原生子代理。
- **重大架構決策走兩階段防迎合盲審**：Stage 1 不看既有提案，先把零錨定的獨立設計寫入磁碟；Stage 2 才讀提案正面對決並列出改判條件（協定在 `dispatch-policy.md` 的 `blind_review`）。
- **任務標唯讀時**，「唯讀」指交付物以外的檔案前後雜湊不變：跑測試必包在 `fs_guard run`（`uv run engine/scripts/fs_guard.py run --watch <根目錄…> --allow <交付檔> -- <指令>`，含被 `.gitignore` 的資料夾與專案宣告的家目錄路徑）裡；依任務需求選最小必要 `--watch` 範圍，監看整個 Git 倉庫時 `fs_guard` 會預設區分 T3 背景檢查點（`.git/refs/t3/`、`.git/t3-checkpoint-indexes/` 與同倉庫無其他 `.git` 異常時伴隨純新增之標準鬆散物件）並繼續保護 `.git/HEAD`、`index`、`config`、`hooks`、`refs/heads` 與工作檔，**嚴禁以 `--allow ".git/*"` 放行整個 `.git`**。有允許清單外的變動就停下回報，不能宣稱沒改檔。

## 派之後

- 結果由主控驗收（讀改檔、跑測試與考卷檢核），不只看回覆。收完記 `run.py log`（或 `--from-brief`）；驗收不過照升級表處理並記錄。
- 獨立審查／調研子線完成報告落盤後（非 FAIL／卡住／【等你決定】）可同步 `NOW.md` 並自 `settle`，【agent 可直接做】的零風險項直接推進。
- 盲審與工具評測子對話必須隔離跨對話記憶注入（中性目錄、停用記憶 hook 或排除本專案觀察注入），做法見 `channels.md`「記憶隔離」。
- 派給 Antigravity 的子任務照個人 `dispatch.md` 的 `visibility`（沒寫用政策預設，`brief` 會印管道）；一律用預設通用 Agent 加按需 Skill／規則。
- 主控不在 T3 裡也能派給 T3：優先用 T3 MCP（`t3_thread_launch`），或呼叫本機 CLI `t3 thread start`（PowerShell 打 `t3`；Git Bash 打 `t3.cmd`）指定帳號實例與模型。
