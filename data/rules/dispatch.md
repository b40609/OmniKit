# OmniKit 規則：子任務分派（共用層）

所有人都套用。這裡只有原則；完整政策（任務類型、級別、模型、思考程度、管道、升級、審查斷路器與兩階段盲審）在 `data/rules/dispatch-policy.md`。日常派工一律優先跑 `omnikit-dispatch` skill 的 `run.py brief --task <類型>`（單步選路 `<= 1,500 bytes`，省去每次讀整張表）；需要看全部選項或額度明細才跑 `run.py show`。帳號設定在個人 profile 的 `dispatch.md`（不常駐載入）；沒有那份就只用目前這個 agent 的原生子代理。

- **什麼時候派**：省稀缺的額度、平行、把很長的輸出隔在主對話外、要一個沒看過過程的審查者。派出去不會讓答案更好；範圍清楚的小修改留在主線做。
- **誰來派**：結果要回到同一個決定的（前置苦工、調研、審查），由主控派。彼此獨立的工作包，各開一條對話。
- **寫的與審的不同家，硬上限 3 輪**：有第二家模型時，重要結果換一家最強同級模型唯讀審查（帶 `--author-class <作者> --work <ID>`）；同一工作包實質審查硬上限 **3 輪**（第 4 次由 `brief` 硬攔截停機交使用者拍板）。只有一家就不做跨家審查，也不讓同一個模型審自己。
- **重大架構兩階段防迎合盲審**：重大架構決策採用兩階段盲審（Stage 1 不看既有提案，先將零錨定獨立設計寫入磁碟；Stage 2 才讀提案正面對決並列出改判條件）。**盲審與工具評測子對話必須隔離跨對話記憶注入**（如中性目錄、停用記憶 hook 或排除本專案觀察注入），嚴防記憶系統提前洩漏前輪結論。
- **看不看得到過程與 Antigravity 防呆**：派給 Antigravity 的子任務照個人 `dispatch.md` 的 `visibility`（沒寫用政策預設，`brief` 會印管道）；**Antigravity 一律用預設通用 Agent ＋ 按需 Skill／規則，嚴禁建立或傳入自訂 `--agent`**（官方加價 11-30 已撤回，防濫用機制未定）。
- **派之前**：先跑 `run.py brief --task <類型> --track` 選級別、模型與思考程度（Claude 設 `effort`，Antigravity 設 `thought_level`，Codex 設 `reasoningEffort`），連同 `brief` 印出的收尾或證偽判準寫進任務說明；不要沿用主線設定或靠預設值。任務標唯讀時，「唯讀」指交付物以外的檔案前後雜湊不變，跑測試必包在 `fs_guard run`（`uv run engine/scripts/fs_guard.py run --watch <根目錄…> --allow <交付檔> -- <指令>`，含被 `.gitignore` 的資料夾與專案宣告的家目錄路徑）裡；有允許清單外的變動就停下回報，不能宣稱沒改檔。
- **派之後**：結果由主控驗收（讀它改的檔、跑測試與考卷檢核），不只看回覆。收完、settle 之前用 `run.py log`（或 `--from-brief`）記一行；驗收不過照升級表處理，升級也記。
- **不在 T3 裡也能派給 T3**：主控是 Claude Code、Codex 或 Antigravity 時，優先用 T3 MCP（`t3_thread_launch`），或呼叫本機 CLI `t3 thread start`（PowerShell 打 `t3`；Git Bash 打 `t3.cmd`）指定帳號實例與模型。
- 專案規則對模型分工或驗收另有規定時，照專案規則。
