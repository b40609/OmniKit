# 2026-12-12｜額度有限時的分工與模型異動

【建議】先省重複派工，再調思考檔。預設「節用」，有明確失敗證據才加算力。審查和驗收先留額度。若沒有合格的另一家，保留工作成果並明列缺口，禁止以自審結案。

【實查】已更新正式 Astra 路由、先驗分級、個人登記、Fast 期限守衛、名冊比對、支配性決策與外部主控評估流程。三檔、前端選單、額度自動調檔及更嚴格的風險下限仍是設計案。原有任務順序與其他使用者可用的 Claude 類別保留。入口見 `engine/skills/omnikit-eval/SKILL.md:8`、`engine/skills/omnikit-dispatch/references/accounts.md:53-78`、`engine/scripts/model_roster.py:70-130`。

## 1. 先分清楚三種證據

- 【實查】12 月 12 日台北時間，取 T3 `orchestrator_capabilities` 的供應商、可否派工、模型 ID、選項及省略數，與本機個人登記、能力矩陣交叉核對。下表是去識別的目錄快照，限分派池支援的三種 driver。T3 外主控另見第 2 節。自動、手動、停用、新增未登記分開列。廣告清單只表示介面列出，`registered` 也不保證此刻仍有額度。比對邏輯見 `engine/scripts/model_roster.py:18-123`。
- 【實查】表中的重置時間為需求書提供的 12 月 12 日下午撞牆紀錄，皆屬 Antigravity 的 Claude & GPT 桶，時區 UTC+8。90–140 小時是當次剩餘等待時間。五小時窗與週窗要各自核對，Gemini 和第三方分桶，原生 Codex 另計。見 `engine/scripts/account_pool.py:183-190,650,1024-1027`。
- 【實查】H、N、C 為 Gemini 4 Hydrogen、Neon、Carbon。基本組為 H、N、C、Opus 5.5。擴充組再加 Sonnet 5.5 及 `gemini-pro-orchestrator`、其 `-neon` 與 `-argon` 變體。Codex 組為 GPT-6.2 Sol、6.2 Astra、6.3 Astra。下表各列均據同一份 T3 快照及個人層 `dispatch.md:48,59-85`，不公開帳號、實例 ID 或憑證。破折號表示沒有該筆撞牆紀錄。

| 實例代號 | 廣告 | 有效登記與處置 | 第三方重置 |
|---|---|---|---|
| Codex A | Codex 組 | 6.2 Sol 保留，6.3 Astra 正式，6.2 Astra 僅備援 | — |
| Codex B | Codex 組 | 手動，維持空清單 | — |
| Claude | Fable 5.2、Opus 5.5、Sonnet 5.5 | 已停用，空清單，不試派 | — |
| AG 預設 | 無 | 已停用，不試派 | — |
| AG A | 基本組 | H | 12/16 09:23 |
| AG B | 基本組 | H | 12/16 17:23 |
| AG C | 基本組 | H | 12/17 17:23 |
| AG D | 基本組 | N、C，移出未廣告的 Orchestrator | — |
| AG E | 基本組 | 手動，維持空清單 | — |
| AG F | 擴充組 | H | 12/17 15:36 |
| AG G | 擴充組 | 未登記，保持不派 | 12/17 15:57 |
| AG H | 僅 H | H，移出未廣告的 N、C | 12/18 10:15 |

【實查】用舊登記重播，2 個實例有 3 個缺項。修正後 `roster --check` 回傳 0，12 個實例、`issues=[]`。這次建議的最小調整已落在私有 profile。除了表中 AG D、H 兩處縮減，Codex A 改為 `classes: [codex-sol, codex-astra63, codex-astra]` 並設 `codex_priority_until: "2026-12-31T00:00:00+08:00"`，`exclude_models` 加入 `claude-fable-5-2`、`claude-opus-5-5`、`claude-sonnet-5-5`，同時排除 AG 第三方同名模型。保留手動範圍、原有 `tos_ack` 和歷史紀錄。個人檔由主工作區解析，不進公開 PR。見 私有 `dispatch.md:47-48,60`、`engine/scripts/accounts.py:991-1004`。

【實查】`show --agent claude` 同時回報 profile 排除與所有 Claude 實例停用。政策五級 medium、high、higher、verify、architecture 都有 Claude 主路由和第二意見引用，共 10 個位置。保留共用定義可讓仍有訂閱的使用者沿用。此 profile 不以缺 Fable 為由改派 Opus。驗證見 `data/rules/dispatch-policy.md:98-111,141-224`、`tests/test_model_roster.py:65-79`。

## 2. Astra 正式路由、Fast 期限與外部主控

【實查】兩個 Codex 的 6.3 都列出 low、medium、high、xhigh、max、ultra、persistent，預設 low，服務有 default、priority，預設 default。H、N 通過個人限制後可選 high 或 xhigh，C 只剩 high。三種 Orchestrator 在這份目錄沒有明列思考選項，不猜參數。依據為上表目錄選項、私有 `dispatch.md:15,23` 與 `data/rules/dispatch-policy.md:50-70`。

【實查】優惠裁決前一次無工具唯讀探測，Codex A 顯式送 `reasoningEffort=high`、`serviceTier=default`。T3 回報執行模型吻合，回覆 `OK gpt-6.3-astra 2026-12-09-1`，末段為子對話載入的規則版。牆鐘約 14 秒。已記入私有 `capabilities.json:299-306` 與 `log.jsonl:829`（`origin=probe`，分派紀錄規則版 2026-12-10-1）。再取探測單被擋下，未重複消耗。未試派手動帳號和停用模型。這一筆只驗證該選項組合可送達與回覆，無從據此量出內部思考量、品質或配額成本。

【實查】[OpenAI 型號頁](https://developers.openai.com/api/docs/models/gpt-6.3-astra)列固定檔到 max。[Persistent reasoning 說明](https://developers.openai.com/api/docs/guides/persistent-reasoning)將持續推理列為 Responses API beta，使用 24 小時期限與 clock，不同時設固定 effort。上述 API 語意與 T3 下拉選項要分開看。

【無法確認】T3 的 persistent、ultra 實際映射、計價與訂閱扣額沒有本次實測。不得把 persistent 當作 xhigh 的下一階。【建議】只接受使用者明確點名、可中止且有期限與預算的長任務。先在隔離環境用可提前完成的固定題，記錄實際選項、結束原因、取消結果與雙窗差值，無法限制或看不到扣額就維持關閉。此次未動用。

【實查】[OpenAI 發布公告](https://openai.com/index/introducing-gpt-6-3-astra/)（2026-12-12 查閱）說明 6.3 Astra 與 6.2 Astra API 同價，Plus、Pro、Business 訂閱用量為前代 3 倍，API 標準與 Fast 服務速度提升 25%。公告列出 Terminal-Bench、Vals Code Migration、綜合推理與多步任務結果。API 的增速不等於每個 T3 工作包都會加快 25%。

【使用者裁決與推估】同價、用量增加、速度與公開評測改善，現無已知劣勢。6.3 自動接替舊版主作業及審查位置，舊計畫也生效，6.2 Astra 僅於新版不可用時備援。coding 參考上述程式題，reasoning 參考綜合推理及多步任務，兩軸保守沿用前代 xhigh 的 T1。review 依前代同職務暫估 T1，信心較低，待同題缺陷召回與誤報校正。三軸是選路先驗，無本機 high 或 xhigh 品質實測。C 與 6.2 Astra 為全 T1，N 與 Sol 全 T2，H 全 T3。見 `data/routing/model-priors.yaml:59-78,99-124`、`data/rules/dispatch-policy.md:39-45,62-64`、`engine/scripts/dispatch.py:260-297`。

【使用者確認｜2026-12-12】此 ChatGPT Business 實例的 Fast 到台北 2026-12-30 23:59 整分鐘免額外扣額，之後為 2 倍。所有檔位明傳 `serviceTier`，截止點 `2026-12-31T00:00:00+08:00` 前用 `priority`，到點即改 `default`。沒有個別優惠依據的實例維持 default。來源是本人方案確認，未推廣到其他 Business 用戶。見 `engine/scripts/dispatch.py:299-323`、`tests/test_model_roster.py:183-198`。

【實查】同一工作包逐一預演 14 種 `brief --agent codex --task … --work … --json` 並帶回實際作者類別核對第二意見，未加追蹤、未派工。12 月 12 日傍晚共 9 類選到正式 6.3 Astra，0 類選到 6.2 Astra。12 類 Codex 主路由均為 priority，未實扣驗價。任務定義見 `data/rules/dispatch-policy.md:78-92`。

| 這次預演的任務 | 主路由 | 第二意見 |
|---|---|---|
| docs、readonly | H xhigh | none |
| ui-small、code-small | Sol high | none |
| synthesis、major-change、accounting、risk、orders、design-decision | 6.3 Astra high | none |
| hard-bug、acceptance-loop、architecture | 6.3 Astra xhigh | none |
| verify | Sol xhigh | none |

【實查】`none` 只表示該次沒有選出第二意見。文件不必強求第二意見。Codex 改碼則缺必要異家審查。當時唯一登記 N、C 的 AG D 由 `show --agent codex` 回報 Gemini Models 冷卻到 12/14 12:10。另以 Carbon 當帳務作者預演，審查者為 Sol xhigh，T2 低於 T1 作者。編譯器已有等級比較，但靜態候選仍會出現此落差，不能把選到人當作達標。見 `engine/scripts/routing_compiler.py:1461-1467`、`data/rules/dispatch-policy.md:163-188,202-224`。

### Omi（Muse）主控層

【使用者提供｜2026-12-12】Omi 在 T3 外編排工作，有自己的瀏覽器、記憶、排程、工具、跨裝置連線及訂閱用量。T3 目錄中 Muse Code 已停用，這不代表外部 Omi 停用。`roster.controller_evaluation.omi` 提供獨立評估範本，沒有新增 T3 實例、模型先驗、探測或路由席位。見 `data/rules/dispatch-policy.md:29-37`、`engine/scripts/model_roster.py:126-130`、`tests/test_model_roster.py:231-238`。

【使用者查證｜2026-12-12】以下保留當日 [BenchLeader Index](https://www.benchleader.com/leaderboards/quality) 與 [Artificial Analysis Intelligence Index（AA）](https://artificialanalysis.ai/models/muse-spark-1-3) 快照。檔位依榜單補列。破折號表示這次未提供該值。

| 裸模型與榜單檔位 | BenchLeader 指數 | 名次 | AA |
|---|---:|---:|---:|
| Muse Spark 1.3 max | 67.6 | #27 | 37.0 |
| Gemini 4 Hydrogen xhigh | 78.6 | #7 | 54.1 |
| Gemini 4 Neon xhigh | 83.1 | — | — |
| GPT-6.3 Astra max | 83.6 | — | — |

【實查｜2026-12-12】[Quality 總榜](https://www.benchleader.com/leaderboards/quality)同日顯示 Muse 67.5（#27），[分榜 Index 欄](https://www.benchleader.com/benchmarks/vals_legal_research)可見 67.6，兩筆均保留。其他三款指數與總榜相符。[AA 原頁](https://artificialanalysis.ai/models/muse-spark-1-3)顯示 Muse 37，BenchLeader 列出的 AA v5.0.1 為 [Muse 36.6](https://www.benchleader.com/models/muse-spark-1-3) 與 [Hydrogen 54.1](https://www.benchleader.com/models/gemini-4-hydrogen)。不同精度與快照分列，兩種指數不互相換算。

【判斷】以 Muse Spark 1.3 作參考，兩榜的裸模型能力都低於 Hydrogen。Omi 定位為主控、整合與追蹤層，深度推理交給通過能力與額度檢查的模型。公開榜單沒有測 Omi 的工具與記憶，也無法確認每次工作包的實際底模和檔位。不能用榜分抵扣審查或推估主控良率。

【建議】Omi 自辦查原始資料、去重、整理約束、拆工作包、追蹤依賴及核對交付證據。已有資料能驗收就不再派。程式實作、困難推理、異家審查、隔離驗收交給合格執行者，只傳必要資料。三檔共用這條邊界。Omi 收回結果查差異與測試，不能充當異家審查者或獨立驗收者。

【評估流程】按 `engine/skills/omnikit-dispatch/references/accounts.md:73-78`，在私有工作包用同一 `work_id` 連結主控與子任務。分別記自辦或轉派、準時追蹤、漏接、驗收是否首過、重工次數、重複派工次數及總耗時。主控另記訂閱桶、觀測窗、前後用量、重置時刻與可歸因差值。跨重置、共用干擾或無讀值填 null，同桶只計一次，子任務只連結既有紀錄。【無法確認】本次沒有 Omi 可歸因的訂閱差值。

【建議】以同類低風險工作比較自辦與轉派的合格率、每件合格成果耗時和各桶實扣，再走第 4 節的支配性檢查。超過 30 天、換版或品質異常就重查上述總榜和 AA 原頁，核對型號、檔位、指數版本與精度，追加查詢日期、來源、數值和前後差異。取不到可比資料則標過期，保留舊快照，不據以升級。

## 3. 三檔怎麼選

【建議】所有使用者遵循「不要問沒有選擇的問題」。新用戶直接從節用開始，無首次選擇、無升版或 Fast 優惠開關。只在要用額度換速度或品質時，才需要表達偏好。三檔只調整花多少上下文、是否加前置和何時提高思考檔。任務風險獨立判定，優先於檔位。省時與省額度偶爾相反，例如兩路併發較快卻同時耗兩桶，因此不另設含義不明的「高效率」檔。

| 選項 | 適用情境 | 派工邊界 |
|---|---|---|
| 節用（預設） | 日常修改、已知規格、額度吃緊 | 主線可直接完成就不另派。先查檔或跑確定性工具，只傳差異、驗收條件和必要上下文。 |
| 均衡 | 任務跨模組、需要比較設計 | 遇到具體資料缺口才加一次限範圍盤點，沿用其結果，不重讀整份歷史。 |
| 攻堅 | 已定位的難題、重現後仍卡住 | 允許一次獨立假說或反例搜尋及一次針對性重試。禁止為填滿預算加派，禁止自行進 max 以上。 |

【建議】使用者可說「這個工作包用均衡」、「這個專案預設節用」、「這次攻堅，最多多派一次」或「恢復預設」。由代理回述作用範圍、預估桶別、風險下限和降檔原因，代設並讀回。前端規劃在派工設定提供三選一、範圍、兩窗剩餘量、重置倒數、預覽和復原。一次性設定綁工作包，結案失效。優先序為當次、專案、個人、節用。持久化僅限明說的範圍，不更改授權。使用者全程不用終端機。此版可用口語觸發名冊評估，尚未提供檔位開關。

### 建議選路表

【建議】A 指 6.3 Astra（不可用才退 6.2 Astra），S 指 6.2 Sol，H、N、C 同上。每個格子都是允許派工時的目標，先過擁有權、可用性、額度及風險閘。Codex 依第 2 節的優惠期限選服務檔，Gemini 明傳 high 或 xhigh。升成高風險時直接套下一節，不依工作包名稱降低標準。

| 任務 | 節用 | 均衡 | 攻堅 | 必要附加角色 |
|---|---|---|---|---|
| docs、readonly | H high | H high | N high | 來源可追溯、抽查關鍵欄位，無寫碼不另審 |
| ui-small、code-small | S high | S high | A high | S 由 N high 審，A 由 C high 審 |
| synthesis | S high | A high | A xhigh | 若要定案，按決策風險追加異家反例 |
| design-decision | S high | A high | A xhigh | S 配 N high，A 配 C high。涉架構直接升級 |
| major-change | A high | A high | A xhigh | C high 審，觸及核心不變量另做獨立驗收 |
| hard-bug、acceptance-loop | A high | A xhigh | A xhigh | C high 審修改，重跑最小重現與回歸 |
| accounting、risk、orders、安全相關 | A high | A high | A xhigh | C high 審及獨立驗收，不得刪除任一關 |
| verify（高風險） | C high | C high | C high | 若作者為 C，換 A xhigh，另開乾淨上下文 |
| architecture | A xhigh | A xhigh | A xhigh | C high 兩階段盲審、隔離驗收與人工拍板 |

【建議】單帳號不增加額外付費服務。低風險唯讀缺 H 可改 S high，原定 S 的小改可換 N high、由 S high 審。只有一家時允許整理、實作草稿和測試，缺審標待審，不用另一個同家帳號抵數。選配已授權異家帳號才增加審查容量。此個人層的 Claude、Fable、第三方桶與無明確檔位的 Orchestrator 都不當自動備援。

### 高風險下限

【建議】在分類、產生候選、送出與結案四處重查。只要檔案或行為碰到金流、風控、下單、授權、敏感資料或不可逆架構，繼承最高風險，即使原名是 docs、code-small 或重試。三檔共同要求以下條件。

1. 作者對應能力 T1、思考至少 high，架構 A xhigh。審查者異家且 review T1，不低於作者。驗收者也須異於作者家族且 T1，另開隔離工作階段，不讀作者推論或審查結論，獨立從規格驗證。可與審查者同家，不能重用同一次輸出。任一未知、冷卻或無人可派則阻斷發布。
2. 帳務驗守恆、精度與重送冪等。風控驗界值、過期資料及依賴失敗時拒絕。下單只用 Mock 或獲准的 Demo 驗重送、部分成交、取消與對帳，禁止實盤。安全驗最小授權、越權拒絕、日誌去識別。架構先零提示獨立寫方案、封存，再看提案對證，另驗相容與回退。
3. 交付差異、反例、原始測試結果與可重跑步驟。任何未解重大缺陷、未驗關鍵條件、同家代審都不得標綠。同工作包全程最多三輪，含改名與重派，分歧、修不過、架構與安全交使用者拍板。延續 `data/rules/dispatch.md:5`、`data/rules/dispatch-policy.md:227-244`。

### 怎麼估額度

【估算】以一個無風險單次主作業為 1 單位，假設輸入與輸出合計 4,000 計入預算的 token。這是規劃用的等量假設。節用、均衡、攻堅的主作業各配 1、1.25、1.5 單位，盤點或反例 0、0.5、0.75，差異審查 0.5、0.5、0.75，攻堅另有一次最多 1 單位的局部重試。下表假設主作業及重試走 Codex、附加工作走 Gemini。每個格子依序顯示 Codex + Gemini，第三方一律 0。這些是相對於同一基準的 token 預算倍率，僅在每 token 扣額近似固定時可作桶內用量代理。

| 場景 | 節用 | 均衡（含盤點） | 攻堅（含反例，未重試） |
|---|---|---|---|
| 一般小改 | 1 + 0.5 = 1.5 倍 | 1.25 + 1 = 2.25 倍 | 1.5 + 1.5 = 3 倍 |
| 高風險，主作業至少 1.5、審查至少 1、獨立驗收 1 | 1.5 + 2 = 3.5 倍 | 1.5 + 2.5 = 4 倍 | 1.5 + 2.75 = 4.25 倍 |

【估算】不做選配盤點就扣掉對應單位，攻堅重試加至多 1 倍，架構盲審另加 1 單位獨立方案。小改節用相對含盤點的均衡少約三分之一。這是工作量情境，沒有假設 xhigh 或某模型固定貴幾倍。驗收證據放不下先分段，不裁掉必要測試。 表中只計被派工作，Omi 本身訂閱另按第 2 節分桶列報，未知不得當作零。

【無法確認】訂閱實扣受模型、快取、隱藏推理與共用帳號影響，桶之間沒有已知兌換率。【建議】以同類任務配對，記錄模型、檔位、輸入輸出、快取、兩窗前後值與重置時間、是否首過和返工。剔除跨重置、共用併發、延遲更新與量化精度不足樣本。每格至少 20 筆後報每個合格交付的中位數、P90 及樣本數，按桶各自校正。無可讀差值保留未知。

### 自動升降檔

【已實作】每份新派工單依實例與當下時間重算 Fast 期限。送出、重試、換實例或跨截止點先重取派工單。優惠只影響服務檔，不提高額度上限、不解除冷卻、不減審查。見 `engine/skills/omnikit-dispatch/references/accounts.md:63`、`engine/scripts/dispatch.py:299-323`。

【建議】每次派送前、重試前及族群切換後，以「實例 × 桶」讀五小時和週窗。取兩者較高已用百分比，連同各自重置時刻判斷。先扣除已承諾的審查與驗收預算。下列門檻是起始設定，非供應商規則。

| 觀測 | 動作 |
|---|---|
| 兩窗均低於 60%，資料在 15 分鐘內 | 可回到使用者上限。只有可重現的品質失敗、已有新證據且兩窗都有預算時，才升一檔重試一次。節用上限下只調整任務範圍。 |
| 任一窗 60% 至未滿 80% | 上限均衡，取消非必要併發。週窗距重置仍超過 72 小時就先限節用。 |
| 任一窗 80% 至未滿 95% | 限節用，停選配盤點、探索與探測。先保留高風險的異家審查與驗收。 |
| 任一窗達 95%、已拒絕或冷卻 | 暫停新一般派工。僅在未耗盡且已預留足額時做必要驗收。已拒絕或耗盡則該桶完全停派。 |
| 缺值、過期或來源衝突 | 只允許節用且先更新觀測，不將未知視為零用量。無法確認必要驗收有餘額就排隊。 |

【建議】若阻塞窗在 30 分鐘內重置，非急件等重置後刷新。兩窗皆阻塞取較晚者，時間已到仍須新觀測。降檔立即生效，解除限制須連續兩次相隔至少 5 分鐘，均低於原門檻 5 個百分點，每次只回一檔。容量錯誤不算品質失敗，不透過換帳號繞過限制。例：第三方 100%、Gemini 35% 時只封第三方。若 Gemini 週窗 35%、五小時 96%，也不能派一般 Gemini 工作。

【建議】保留異家審查、三輪上限、隔離、個人禁檔、額度分桶和明示 serviceTier。將個人層 `max_available` 改為上述任務設定後才可讓 H、N 常態 high，本次未代改該偏好。取消高級任務無條件前置，僅在有具體缺口時啟動。停止對無帳號者的 Claude 路由、盲目整批探測與以接近重置為理由消耗餘額。現況依據見私有 `dispatch.md:15,23`、`data/rules/dispatch-policy.md:155-196`。

## 4. 下次新增模型、下線或增減帳號

【實查】使用者說「更新模型名冊，列出異動和受影響任務」即可由代理依 `engine/skills/omnikit-eval/SKILL.md:8` 轉入 `engine/skills/omnikit-dispatch/references/accounts.md:53-78`。下列指令由代理執行，`run.py` 指分派技能的入口。目錄投影只留本機，工具不自行改寫登記或派送工作。

【預設原則】不要問沒有選擇的問題。發現異動、停派、分級、換角、服務檔和回退都先查授權及風險下限，再逐項比較價格、用量、速度、三軸能力、相容性、風險及其他實質差異。保存來源、日期、適用範圍與回退條件。見 `engine/scripts/dispatch.py:257-297`、`engine/scripts/model_roster.py:126-130`。

- `apply` 全項不輸且至少一項改善，代理直接更新並存證，跳過待補證據的隔離、試派與簽核，仍預演並驗證。
- `collect_evidence` 未知先由代理查證，不能直接當成相同或交給使用者猜。`keep` 持平、全面較差或小幅可逆的取捨，沿用現況或既定偏好。
- `ask` 只有真取捨且影響大或不可逆，才帶證據、影響、可回復性及建議提問。既有裁決不重問，授權與安全下限不變。

| 次序 | 代理動作與驗收 | 本次結果 |
|---|---|---|
| 1 發現 | 取完整 T3 目錄，執行 `run.py roster --catalog <目錄> --check`。0 無登記衝突，1 缺項或清單不全，2 格式錯誤。先確認未截斷 | 【實查】新型號、停用、手動、未登記、兩筆過時登記均分開辨識 |
| 2 決策 | 已停用或失去資格直接停派。支配方案直接落盤並預演，待補證據者才用 `probe_classes` 隔離。新增帳號先查授權 | 【實查】6.3 判定 apply，Claude 與第三方同型號排除 |
| 3 探測 | 僅待補證據且已授權自有實例才取 `run.py brief --task readonly --probe <實例> <類別> --catalog <目錄> --track`，按單實派一次。失敗分模型拒絕、額度、服務錯誤 | 【實查】先前 high 一次成功，輸出經 `accounts.py probe-record`、`log --from-brief … --origin probe` 存證，重跑被拒 |
| 4 分級 | 核對來源、授權、日期、題集及檔位。分軸同源百分位 >=85、>=60、>=30、其餘依序 T1–T4。多源取保守值，沿用前代須逐軸標依據與信心，無依據才留 null | 【推估】6.3 全 T1，review 信心較低 |
| 5 預演 | 用同一工作包對受影響角色跑一般及指定作者的 brief，核對缺人、同家、等級與額度。不得把高階選項存在當成已派成 | 【實查】五級均受影響，14 類已預演。9 類由 6.3 接替，缺合格審查者阻斷結案 |
| 6 落盤 | 代理更新資料和私有登記，核對授權未動，再跑 check、roster、測試與建置。失敗回退並留證 | 【實查】正式路由與個人登記已更新，主控列入獨立評估 |

【建議】能力驗證下一步使用去識別的同題配對樣本，固定上下文、工具權限、測試與時間。coding 看隱藏測試及返工，reasoning 看約束是否滿足，review 看已知缺陷召回與誤報。盲評隔離記憶，`origin=eval` 與探測、實務分帳。排除基礎設施錯誤後再看品質，僅非支配且有試驗價值的候選做低風險試行。統計換角提案適用編譯器的原始樣本 >= 20、有效樣本 >= 8、90% 區間不重疊。支配性升級不以累積這批樣本為前提。出現重大漏判或資格喪失，停派、還原原計畫並恢復探測隔離，保留紀錄。依據見 `engine/scripts/routing_compiler.py:9-13,261-275,1461-1467`。

### 為什麼沿用現有分派入口

【實查】[Anthropic 的代理設計經驗](https://www.anthropic.com/research/building-effective-agents)主張依需求增加複雜度。[LiteLLM 的路由原始碼](https://github.com/BerriAI/litellm/blob/main/litellm/router_strategy/lowest_tpm_rpm_v2.py#L702-L715)分別看請求量與 token 量。此處借用分開記帳的做法，沒有把 API 的速率限制換算成訂閱額度。採用路徑見 `engine/skills/omnikit-eval/references/adoption-paths.md:7-35`。

【建議】下表為本案工程判斷，以覆蓋需求、額外費用、隱私、維護、回退五項比較。選 R2 搭 R3，沿用 T3 目錄與既有記帳，只新增本機比對與探測入口，單帳號不需額外服務。

| 路徑 | 覆蓋 | 新費用 | 隱私 | 維護 | 回退 |
|---|---|---|---|---|---|
| R0 沿用 | 缺異動比對 | 無 | 本機 | 低 | 不變 |
| R1 只調設定 | 缺可重跑探測閘 | 無 | 本機 | 低 | 還原設定 |
| R2 官方介面 | 可發現，缺個人規則 | 依既有訂閱 | 最少欄位 | 低 | 停讀 |
| R3 本機轉接 | 補登記、探測和影響分析 | 無新增服務 | 目錄留本機 | 中 | 停用入口 |
| R4 上游補丁 | 仍須本機規則 | 維護成本 | 須抽離個資 | 中高 | 追版本 |
| R5 分支維護上游 | 可覆蓋 | 維運成本 | 增審核面 | 高 | 遷回上游 |
| R6 全套自寫 | 重做帳號池與記帳 | 開發成本 | 自管 | 高 | 遷回原資料 |

## 完工回執

| 需求項 | 驗證層級 | 驗證指令或觀察 | 結果 | 證據位置 |
|---|---|---|---|---|
| 名冊更新 | 實機 | `run.py check`、`roster --check` | 【實查】政策正常，12 實例、0 衝突，升級 apply，Omi outside_t3 | 第 1 節與本機目錄快照 |
| 核心流程 | 實派 | high/default，單次唯讀 | 【實查】通過，重複探測被拒 | 第 2 節私有紀錄行號 |
| 額度與隔離 | 自動測試 | `pytest tests/test_model_roster.py` | 【實查】17 passed | `tests/test_model_roster.py:42-241` |
| 主選與備援 | 模擬 | 兩個虛構實例，Carbon 作者，僅新舊 Astra 可審，切換優惠與模型可用性 | 【實查】有效期內 priority、期滿 default，兩檔都只在 6.3 不可用時選 6.2，探測單同樣依優惠切換 | `engine/scripts/dispatch.py:260-323,4209-4218`、`engine/scripts/model_roster.py:159-165` |
| 分派回歸 | 自動測試 | 名冊、GPT 思考、PR30 回歸及路由編譯器四檔 | 【實查】140 passed，含名冊 17 項 | 本機 `omnikit-63checked.log` |
| 正式選路 | 唯讀預演 | 14 類主路由與異家結果 | 【實查】9 類 Astra 6.3、12 類 priority，缺異家審查，未自審或合併 | 第 2 節 |
| 機械防假綠燈掃描 | 靜態 | `wiring_audit.py --project .` 與 `--check-tests --base origin/main` | 【實查】281 個檔案與 36 個考卷檔案，均 0 異常 | 本機工作樹稽核輸出 |
| 建置及腳本 | 靜態與自測 | validate、build --check、accounts、dispatch、routing_compiler、model_roster 的 --selftest、修改檔 Ruff | 【實查】全部 exit 0，Skill Linter 0 錯誤、0 警告 | 本機驗證輸出 |
| 回歸 | 完整 pytest | Windows、Python UTF-8、獨立 basetemp、停用 pytest 快取 | 【實查】2,300 passed，3 skipped，794.35 秒 | 本機測試紀錄 `omnikit-63final.log` |

【實查】前版工作階段繼承 `CODEX_THREAD_ID` 時，模擬 Claude 的測試仍辨識為 Codex。僅在完整回歸子程序排除這個變數，未改主機設定。本輪首次跑出 3 項技能檢查失敗，修正評估入口的引用與篇幅後重跑如上。Windows 跳過 2 個 sh 測試和 1 個目錄權限測試。依據見 `engine/scripts/homes.py:417-428`、`engine/scripts/t3_watch.py:318-339`、`tests/test_pre_v1_audit_bugfixes_20261209.py:687-728`、`tests/test_hook_python.py:132-147`、`tests/test_fs_guard.py:421-423`。

【無法確認】未實測 persistent、ultra、手動帳號、Claude 恢復後可用性或實際省額倍率、Fast 實扣或 Omi 底模與用量。尚無三檔實作、前端切換或正式品質樣本。本機驗證不代表遠端 CI 與跨家審查完成。
