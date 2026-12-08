---
name: omnikit-mem
description: 跨對話記憶：查、記踩坑與收尾摘要、標已取代、忘掉（開新對話會自動帶入）。
argument-hint: "[search <詞> | context <id> | get <id> | pitfall <文> | summary <文> | supersede <id> | forget <id> | doctor]"
disable-model-invocation: true
---

# OmniKit 跨對話記憶操作手冊（`/omnikit-mem`）

純手動斜線入口。日常不用開這份：開新對話時 hook 會注入「有效決策、一句上一場摘要、一行可用的指令」（1,000 bytes 以內），照那一行指令查就好。

指令是 `omnikit-mem`，任何資料夾都能跑（安裝時放到 PATH 上）。PATH 沒設好時改用 `uv run "<OmniKit>/engine/scripts/omnikit_mem.py"`，開場注入印的就是這台當下能用的那一種。專案由目前資料夾判斷，也可以加 `-p <專案代號>`。

## 查：三步，由省到多

```powershell
omnikit-mem search "<關鍵詞>"        # 第一步：每筆一行（來源 ID｜日期｜類型｜節錄），預設 3 筆、整份 960 bytes 以內
omnikit-mem context <ID> -q "<詞>"   # 第二步：那一筆的前後文（對話回同一場前後幾則）
omnikit-mem get <ID>                 # 第三步：全文
```

- 關鍵詞用當時會出現的字眼（檔名、指令、錯誤訊息、專有名詞）；換句話說的問法命中率低，查無就換詞再查一次。
- 回「查無符合的記憶」代表字面上幾乎沒交集，不要硬湊答案。
- 標 `〔未驗證，用前先查〕` 的是 agent 自己寫的，引用前先對原始檔或實際狀態查證；標 `［已取代→X］` 的看 X。
- 預設只搜當前專案；`--cross-project` 也只跨同一個領域（工作與個人永不互通）。

## 寫：agent 只能寫兩種

```powershell
omnikit-mem pitfall "<根因或發現：現象、原因、怎麼解>"     # 找到根因、踩到坑之後
omnikit-mem summary "<一到三句：做了什麼、結論、沒做完的>"  # 收尾或交接時
```

- 兩種都是文字檔（`~/.omnikit/status/<專案>/pitfalls|summaries/YYYY/*.md`），資料庫只是可重建的索引。
- 只記發生過的事；「以後一律…」這類規則寫進 `AGENTS.md`，這裡不收。
- 開場提醒「上一場沒寫收尾摘要」時：跑它印的 `backfill` 指令，照節錄補一句；不想補就 `backfill --skip`。
- **決策只有使用者拍板才算**：`omnikit-mem decide --title … --why … --revisit-when … --user-said "<使用者原話>"`。沒有原話只會存成待確認（proposed），不進開場注入、搜尋也不回，也不能讓舊決策失效。

## 整理

```powershell
omnikit-mem supersede <舊ID> --by <新ID>   # 標成已取代：之後排在現役後面（--undo 還原）
omnikit-mem forget <ID>                    # 忘掉：踩坑與摘要刪文字檔，對話紀錄從索引剔除且重建不復生
omnikit-mem list [--kind pitfall|summary|decision]
omnikit-mem hot                            # 看下一場開場會注入什麼
omnikit-mem reindex [--all]                # 重建索引（--all：每個已登記的專案）
omnikit-mem doctor                         # 來回測試：寫一條、換資料夾搜出來、忘掉，印一行結果
```

決策的撤回與格式檢查沿用舊入口（要在 OmniKit 資料夾跑）：`uv run engine/scripts/mem.py retract|lint|doctor --project <專案代號>`。

## 選配層（實驗中，預設關閉）

不進 `README.md`，須過 Q21 三關才改標穩定；任一選配後端不可用或出錯時自動退回預設層（FTS5 與當下 agent 自寫保底）。

```powershell
omnikit-mem optional status                  # 查看本專案選配驅動與語意搜尋狀態
omnikit-mem optional distill                 # 閒置時整批提煉未寫摘要的對話（工作領域硬禁止開啟備用帳號）
omnikit-mem optional outbound-log            # 本機送出紀錄（只記時間、專案、驅動、筆數與 bytes，不存原文）
omnikit-mem optional disable                 # 一鍵關閉本專案全部選配功能，退回預設層
```

## 驗證確認

寫入或整理後：`omnikit-mem search "<剛寫的關鍵詞>"` 找得到（或忘掉後找不到）；`omnikit-mem doctor` 印「記憶來回測試：通過」。

## 錯誤恢復

| 狀況 | 處置 |
|---|---|
| 回「無法判斷專案」 | 資料夾不在任何專案裡：加 `-p <專案代號>`，或在專案根目錄跑 `omnikit-mem init` |
| 回「記憶已隔離」 | 盲審、評測或暫存資料夾刻意不讀不寫（`mem_gate.py` G1、G3、G6）；不要繞過 |
| 索引壞掉或查不到剛改的文字檔 | `omnikit-mem reindex`（只重建 `index.sqlite`，對話原文 `episodic.sqlite` 不動） |
| 找不到 `omnikit-mem` 指令 | 重跑 `uv run engine/scripts/sync.py sync`；或直接用 `uv run "<OmniKit>/engine/scripts/omnikit_mem.py"` |
