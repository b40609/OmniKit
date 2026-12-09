# 起手清單：新電腦要設什麼、裝什麼、不用裝什麼

更新：2026-12-09（unslop、taste-skill 依 11-27 試用到期的消融改列第 3 節）；2026-11-18（加第 6 節「出現這些症狀再加」）。規則：**實測過的才進「值得裝」與「不用裝」**；沒測過的放最後一欄，不下結論。所以這份很短，短是故意的。

官方對 Claude Code 的說法是「your first plain prompt in a fresh session already does the right thing, without any setup on your part」。外面的「必裝清單」調研看了 6 份，沒有一份附整體成效的實測；交集最大的是三個習慣（短的規則檔、先規劃再動手、讓 agent 自己跑測試驗證），不是工具。

## 1. 人人都要的設定（不是工具）

| 設定 | 為什麼 | 怎麼設 |
|---|---|---|
| 安全底線與語言 | 刪除、對外發送、付款前先問；回覆用你要的語言 | 裝 OmniKit 後輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 面板` |
| 每個專案的規則檔寫「做完要跑的檢查」 | agent 有辦法自己驗證，才不會說做完其實沒有 | 專案的 `CLAUDE.md` 或 `AGENTS.md` 寫上測試、型別檢查、lint 的指令 |
| 規則檔保持短 | 每一行每次都佔注意力；只寫它從程式碼看不出來的事 | Claude Code 可以用 `/doctor` 檢查 |
| 不能有例外的規則改成 hook 或權限設定 | 只用講的不保證 | Claude Code 的 hook 與權限規則；Codex 設定檔的 hooks |
| 精簡的輸出風格 | 回覆先講結果，比較好讀（省不了多少額度） | Claude Code：`"outputStyle": "Concise"`；Codex：`model_verbosity = "low"` |
| 自動壓縮的門檻 | 同一件事做很久時，用量不會越滾越大 | Claude Code：`"autoCompactWindow": 400000`（一台電腦 7 天紀錄的模擬：最多省約兩成）；Codex：`model_auto_compact_token_limit`，數值沒有資料 |
| 換任務就清掉對話 | 每次請求都重送整段對話；這是最大的省法，而且不花成本 | 習慣，不是設定：`/clear` 或開新對話 |

## 2. 實測過，值得裝

| 工具 | 什麼情況值得 | 實測 | 狀態 |
|---|---|---|---|
| Exa（搜尋） | 做調研、要找齊同類工具時。它找到網頁搜尋與 GitHub 都漏掉的 | `data/evals/2026-11-16-product-research-P2.md` | 試用到 2026-11-30 |
| 瀏覽器工具（Codex、或 Claude Code 的非互動模式） | Codex 內建的瀏覽器在非互動模式不能用 | `data/evals/2026-11-04-browser-u1.md` | 預設 |
| T3 Code（多家模型的桌面應用） | 同一介面管理 Claude、Codex、Antigravity 多帳號與跨家子對話 | `data/evals/2026-11-09-session-management-s1.md` | 預設 |

## 3. 實測過，不用裝（內建就夠）

| 用途 | 結果 | 實測 |
|---|---|---|
| 瀏覽器操作（Claude Code 互動使用） | 內建拿滿分 | `data/evals/2026-11-04-browser-u1.md` |
| 找一手來源、抓網頁 | 裝了 firecrawl，6 次只被叫用 1 次 | `data/evals/2026-11-13-web-sources-WR1.md` |
| 程式碼理解（找呼叫者、影響範圍） | 內建兩題都不輸；graphify、Floorplan 裝著 6 次都沒被叫用 | `data/evals/2026-11-16-code-understanding-C1C2.md` |
| 工具介面的前端設計（unslop） | 試用到期的消融：雙評審綜合 7.00，低於裸模型 7.63，不轉正 | `data/evals/2026-11-27-trial-expiry.md` |
| 行銷頁的設計（taste-skill） | 試用到期的消融：雙評審綜合 5.75，低於裸模型 8.13，不轉正 | `data/evals/2026-11-27-trial-expiry.md` |
| 精簡回覆（caveman 的回覆風格） | 內建的 Concise 做同一件事。caveman 自己的數字：比一句「Answer concisely.」只再短 3%；回覆文字只佔用量的一小部分 | 用的是 caveman 公開的數字與一台電腦的用量組成，不是 OmniKit 的對照實測 |
| 情境問法百科（原 `omnikit-ask`） | 三次實測（外部 41 題、多輪 26 段、真實對話 10 題）與沒裝皆打平；需求模糊改用內建 `/plan` 或 `/grill-me` | `docs/reviews/2026-11-25-ask-sota-reeval.md` |

實測的範圍都很小（一兩個情境、中型的專案）。你的情況差很多時，結論可能不同。

## 4. 有人在用，還沒測

不下結論。要進第 2 或第 3 欄，各做一次有它與沒它的實測。

| 工具 | 現況 |
|---|---|
| claude-mem（跨對話記憶） | 維護者在用，hook 自動執行；它帶的二十幾個 skill 從沒被叫用、每回合都佔 context。有沒有幫助沒測過。想先省掉那些 skill 的 context：在設定檔用 `skillOverrides` 讓它們只在點名時載入，不用移除 plugin（官方 features-overview；這台還沒做） |
| caveman 的「先壓縮 log 與測試輸出再給 agent 讀」 | 省的是輸入，作者自測整段對話少 33.2% |
| superpowers、mattpocock/skills 的 grill-me | 外面的清單最常推薦的兩個（Antigravity 已內建 `/grill-me`） |
| 型別語言的 code intelligence plugin | 官方推薦：用「跳到定義」取代搜尋加讀檔 |

官方的另一個建議：能用 CLI 的就不要裝 MCP（`gh`、`aws`、`gcloud` 這類），agent 可以直接跑指令。

## 5. 已經被官方功能取代的

裝著這些的話，可以停用（先停用，不要刪；有問題再打開）。

| 原本用的 | 現在用官方的 |
|---|---|
| OmniKit 的週報與建議 | `/doctor`、`/skill-doctor`、`/usage`、`/insights` |
| 精簡回覆的 skill | Concise 輸出風格 |
| 為舊模型寫的提示詞補丁（要它一步一步想、叫它不要偷懶、全大寫強調） | 不需要；想得多深用 `/effort` |

## 6. 出現這些症狀再加

不用一開始就全設好。官方的建議是等症狀出現再加，大部分團隊大約照這個順序（`code.claude.com/docs/en/features-overview` 的「Build your setup over time」，2026-11-18 讀；下表是我翻的）：

| 出現什麼症狀 | 加什麼 |
|---|---|
| 同一個慣例或指令，它錯了兩次 | 寫進規則檔（`CLAUDE.md`、`AGENTS.md`） |
| 一直叫它短一點、多解釋、或用同一種格式回 | 設輸出風格 |
| 開工時一直打同一段提示 | 存成要點名才用的 skill |
| 同一份多步驟流程第三次貼進對話 | 做成 skill |
| 一直從瀏覽器複製它看不到的資料 | 把那個系統接成 MCP（能用 CLI 的先用 CLI） |
| 它要讀很多檔案才找到某個函式在哪 | 裝那個語言的 code intelligence plugin |
| 支線任務的輸出塞滿對話、之後不會再看 | 交給子代理 |
| 想每次都自動發生、不用開口 | 寫 hook |
| 第二個 repo 要同一套設定 | 包成 plugin |

同一張表也用來判斷「已經有的要不要改」：同一個錯誤一再出現、或審查時一再留同一句意見，就改規則檔，不要只在對話裡糾正一次；一直手動調整的流程，就是 skill 該改版了。各家的指令對照與「什麼情況用哪個」在 `docs/cli-features.md`。
