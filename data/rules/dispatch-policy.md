# OmniKit 分派政策（完整版，要派的時候才讀）

這份不會載入每段對話。常駐的規則是 `data/rules/dispatch.md`（幾行原則）；這裡是任務類型、級別、模型類別、思考程度、管道、升級與兩階段盲審協定的完整政策。日常派工請優先跑 `omnikit-dispatch` skill 的 `run.py brief --task <類型>`（`<= 1,500 bytes` 單步選路），需要看整張表、跳過原因或額度明細時才跑 `run.py show`；要看管道與實測備註再讀這份原文。

你有哪些帳號、供應商實例，寫在自己 profile 的 `dispatch.md`（個人層，由 `dispatch.py` 讀取，不常駐塞進對話規則）；沒有那份就只用目前這個 agent 的原生子代理。下面的 YAML 是給 agent 與 `engine/scripts/dispatch.py` 共用的唯一來源，改了要更新 `data/rules/baseline.md` 的規則版本。

怎麼用：
1. 照 `tasks` 判斷任務類型，得到級別；在 `levels.<級別>.route` 由上往下挑第一個「你有實例、額度沒用完、`when` 成立（沒寫就算成立）、`tasks` 有列就要包含這個任務」的選項。
2. 思考程度照選項寫明（Claude 叫 `effort`，Antigravity 叫 `thought_level`），不要沿用主線的設定，也不要靠預設值。
3. 每個委派子任務的說明都要寫明最長時間或回合上限（見 `runaway_guard`），超過由主控 `task_cancel`。照 `channels` 選管道；派給 Antigravity 的模型時，管道照你的偏好 `visibility`（個人層 `dispatch.md` 的 `visibility`，沒寫用這裡的 `visibility.default`）；開子對話或派子代理時，在任務說明寫明級別與思考程度。派給 Antigravity 的模型時，任務說明還要照 `antigravity_turns.brief` 寫明交付檔與完成標記，驗收照 `antigravity_turns.verify`。
   - 唯讀審查與驗收（`second_opinion`、`verify`、`readonly`）的任務說明加一行：跑任何指令前後用 fs_guard 比對（`uv run engine/scripts/fs_guard.py run --watch <根目錄…> --allow <交付檔的絕對路徑> -- <指令>`，根目錄含被 .gitignore 的資料夾與專案宣告的家目錄路徑；`--allow` 不含萬用字元時是字面路徑，寫絕對路徑或相對於根目錄的路徑，不會放行子資料夾裡的同名檔），允許清單外有變動就停下回報，不能宣稱沒改檔。
4. 重大架構盲審（`architecture`）與工具評測子對話，嚴格遵守 `blind_review` 協定並**隔離跨對話記憶注入**。
5. 子任務結果收回、驗收完、要 settle 之前，記一行委派紀錄（`run.py log`）；一次委派一行，重跑與升級記在同一行。獨立審查／調研子線若已獲授權寫入狀態倉且產出完成態報告落盤（非 FAIL／卡住／【等你決定】），可自動同步結論回對應專案 `NOW.md` 並自 `settle`（主控仍須驗收並補記 `run.py log`）；凡標示「【agent 可直接做】」且零風險的項目應直接收尾或接續委派推進。
6. 驗收不過照 `escalation` 升級，升級也要記。
7. 專案規則對模型分工或驗收另有規定時，照專案規則。

```yaml
policy_version: 1

# 模型類別：個人層把它對到自己的供應商實例。思考程度選項 id：Claude（claudeAgent）叫 effort，Antigravity 叫 thought_level。
# 模型代號、預設值與上限取自 T3 orchestrator_capabilities 與實機探測（2026-11-25 實際查證）：
# - gemini-4-argon（後繼 gemini-4-carbon，且已併入 Gemini Models 桶）與 gemini-3.8-flash（後繼 gemini-4-hydrogen）已於 2026-11-25 移出類別；
#   舊模型淘汰過濾由 engine/scripts/accounts.py 依價格表資料驅動處理。
# - gemini-orchestrator 與 antigravity-opus 在 T3 目錄未列出，但 2026-11-25 經 T3 對 Antigravity 實例送代號實測皆正常回傳 OK。
# 選配類別（opt_in: true，2026-11-26 定案）：多數訂閱方案沒有 Fable 5.2，所以 claude-fable 不再自動算進原生子代理。
#   個人層 dispatch.md 寫 opt_in_classes: [claude-fable]，或在某個實例的 classes 列出它，才會出現；
#   沒宣告的人，含 Fable 的選項自動跳過，改走標了 fallback_for: claude-fable 的 Opus 備援（不會出現派不出去的級別）。
# 主控評估與派工名冊分開。下列是外部主控的評估範本，只有實際參與工作包才記帳。
# 不從 T3 Muse Code 的啟停判定 Omi 是否存在，也不在 model_classes、priors 或實例表虛設模型。
external_controllers:
  omi:
    name: Omi (Muse)
    scope: outside_t3
    direct: [clarify_scope, verify_sources, reuse_memory, schedule, coordinate_devices, dispatch, accept, follow_up]
    delegate: [bounded_implementation, independent_review, isolated_verification]
    cost_bucket: controller_subscription
    metrics: [accepted, rework, unnecessary_dispatches, elapsed_seconds, quota_delta]
probe_classes: {}
# 同一職務逐軸比較。apply 會展開所有 codex-astra 主路由及審查位為 codex-astra63 優先、原版 fallback_for。
# 不改用戶授權，不讓舊代試行標記進入新版。任何額外劣勢都須列入 comparison。
model_upgrades:
  codex-astra:
    successor: codex-astra63
    comparison: {price: equal, allowance: better, speed: better, coding: better, reasoning: equal, review: equal, compatibility: equal, risk: equal}
    evidence: "2026-12-12 使用者裁決與 OmniKit 先驗。review 為推估。docs/proposals/2026-12-12-quota-dispatch.md 第 2 節"
model_classes:
  claude-fable:        {model: claude-fable-5-2,            driver: claudeAgent, default_thinking: high,   max_thinking: max,  opt_in: true}
  claude-opus:         {model: claude-opus-5-5,             driver: claudeAgent, default_thinking: medium, max_thinking: max}
  claude-sonnet:       {model: claude-sonnet-5-5,           driver: claudeAgent, default_thinking: high,   max_thinking: max}
  gemini-carbon:       {model: gemini-4-carbon,             driver: antigravity, default_thinking: high,   max_thinking: high}
  gemini-pro:          {model: gemini-4-neon,               driver: antigravity, default_thinking: xhigh,  max_thinking: xhigh}
  gemini-fast:         {model: gemini-4-hydrogen,           driver: antigravity, default_thinking: xhigh,  max_thinking: xhigh}
  gemini-orchestrator: {model: gemini-pro-orchestrator-neon, driver: antigravity, default_thinking: xhigh, max_thinking: xhigh}
  antigravity-opus:    {model: claude-opus-5-5,             driver: antigravity, default_thinking: high,   max_thinking: high}
# GPT（Codex）類別（2026-11-30 Q5 選 1；依 2026-11-29 實測 40/40 格與 T3 實查）：driver codex，思考參數叫 reasoningEffort。
#   T3 預設依實例與型號而異（2026-12-12 兩個 6.3 Astra 均列 low、default），所以派 GPT 一律顯式帶
#   reasoningEffort 與 brief 算出的 serviceTier。類別預設 default。個人實例的 codex_priority_until 須含時區，截止點不含。
#   已確認 Business 優惠的實例到 2026-12-30 23:59 台北時間用 priority，次日 00:00 起自動 default。
#   僅在實例廣告對應選項時傳送，換實例或跨期限須重取 brief。persistent 僅接受點名，獨立於固定檔位。
#   max、ultra 不當任何路由預設（check 會擋），只在使用者明確指定時用；ultra 會自動拆子代理，耗額與耗時未實測。
#   舊代（gpt-6.1-sol、gpt-6-astra、gpt-6-sol、gpt-5.6-*）不進類別。6.3 Astra 是原 Astra 職務的正式主力，6.2 Astra 僅備援。Sol 保留原試行。
  codex-sol:           {model: gpt-6.2-sol,                 driver: codex,       default_thinking: medium, max_thinking: ultra, options: {serviceTier: default}}
  codex-astra63:       {model: gpt-6.3-astra, driver: codex, default_thinking: high, max_thinking: ultra, options: {serviceTier: default}, manual_modes: [persistent]}
  codex-astra:         {model: gpt-6.2-astra,               driver: codex,       default_thinking: low,    max_thinking: ultra, options: {serviceTier: default}}
  codex-terra:         {model: gpt-6.1-terra,               driver: codex,       default_thinking: low,    max_thinking: ultra, options: {serviceTier: default}}
  codex-luna:          {model: gpt-6-luna,                  driver: codex,       default_thinking: medium, max_thinking: max,   options: {serviceTier: default}}
# 共用政策定案（2026-11-18、2026-11-25；2026-11-29 改）：Gemini 路由選項的 thought_level 都寫 high 以上（Neon、Hydrogen、Orchestrator 開 xhigh；
#   Carbon 最高 high）。共用層不禁用 low、medium；個人層可用 forbid_thinking 自訂禁用檔位
#   （例如 forbid_thinking: {gemini: [low, medium], codex: [low]}，鍵是模型類別或家族鍵 gemini、codex），dispatch.py check、brief、show 與 run.py agy 會照個人層擋。
# 背景參考（未逐一附官方原始頁 URL 的第三方網搜數據一律標【待驗證】，分派規則只寫定案後的角色與檔位）：
# - Gemini 4 Hydrogen 對 3.8 Flash：Artificial Analysis 指數與寫程式工作階段勝出，low 表現退步（個人層禁用 low 的依據）【待驗證】。
# - Sonnet 5.5 對 Opus 5.5：SWE-Bench Pro 與 Terminal-Bench 差異依 harness 而定【待驗證】。
# - Anthropic Applied AI〈When to fold subagents into your main agent loop〉（Diane Sarkis，2026-10-22，原文讀過）：
#   單一 agent 加 skill 常比整組子代理好，成本與等待也較低；只在 context 塞到測得出變差、要平行且各要乾淨 context、
#   或需要零錨定審查時才拆。

# 任務類型 → 級別。紀錄的 task 欄位用這裡的 key。
tasks:
  docs:            {level: medium,       desc: 規格明確的文件、報表與整理}
  readonly:        {level: medium,       desc: 大範圍讀檔、唯讀檢查、盤點、查資料}
  ui-small:        {level: medium,       desc: 介面與多檔實作}
  code-small:      {level: medium,       desc: 規格明確的小修改與多檔實作}
  synthesis:       {level: high,         desc: 重要調研統整與方案定案}
  major-change:    {level: high,         desc: 跨模組重要改動與核心規則修改}
  accounting:      {level: high,         desc: 碰到帳務}
  risk:            {level: high,         desc: 碰到風控}
  orders:          {level: high,         desc: 碰到下單}
  design-decision: {level: high,         desc: 要做設計決策}
  hard-bug:        {level: higher,       desc: 難查的錯誤}
  acceptance-loop: {level: higher,       desc: 驗收一直不過}
  verify:          {level: verify,       desc: 獨立高風險驗收}
  architecture:    {level: architecture, desc: 重大架構決策與兩階段防迎合盲審}

# 分工與雙向對等跨家審查原則（2026-11-26 定案）：
# - 讀檔／雜務（docs、readonly）：Gemini 4 Hydrogen xhigh，或 Claude Opus effort medium。
# - 日常多檔／UI 實作（ui-small、code-small）：Gemini 4 Neon xhigh，或 Claude Opus effort high。
# - 重要統整、設計決策與核心／高風險改動（synthesis、major-change、design-decision、accounting、risk、orders）：
#   前置 Neon xhigh，定案首選 Claude Fable 5.2 effort high 或 Gemini 4 Carbon thought_level high（依主線供應商互補）；
#   沒有 Fable（選配沒宣告）或額度受限時由 Opus 5.5 high 接手。
# - 高風險獨立驗收（verify）與難題（higher）：Claude Opus effort xhigh（失敗或遇高風險架構／重要統整，有 Fable 才升 Fable 5.2 high；不預設 max）；verify 在無 Claude 時由 Gemini 4 Carbon high 接手備援，Codex Sol xhigh 為 GPT 可選備援。
# - 重大架構兩階段盲審（architecture）：Claude Fable 5.2 effort high（死結才升 xhigh）與 Gemini 4 Carbon high 對決；沒有 Fable 用 Opus 5.5 xhigh；
#   強制隔離跨對話記憶注入。
# - 雙向對等跨家審查（審查者不比作者弱）：Claude 產出 → Gemini 4 Carbon high 審；Gemini（Carbon／Neon）重要產出 → Claude Fable 5.2 high 審
#   （有 Fable 時不用 Opus 審 Carbon；沒有 Fable 才退回 Opus xhigh，回報註明審查者是備援）。
# - 只有一家模型（例如只有 Claude）：跨家第二意見全部跳過，不會出現同模型自己審自己。
# GPT：依 model_upgrades 展開主選與備援。6.3 Astra 不套 gpt-shadow，保留原有跨家順序。
#   輪到它代表前面都派不出去；只訂 GPT 的人照它派。審查：Claude 或 Gemini 產出 → GPT-6.2-Sol high（排在 Carbon 與 Claude 審查者之後、
#   Neon 備援之前；帳務、風控、下單與 architecture 用 Sol xhigh 或 Astra high）；GPT 產出 → Carbon high 或 Opus xhigh（現有項目，依作者家族自動排除同家）。
#   Fable 的第二意見寫 author_families: [gemini]，只審 Gemini 產出；GPT 產出不派 Fable，有 Fable 的人審 GPT 產出也照樣用
#   fallback_for: claude-fable 的 Opus xhigh（2026-12-01 PR #30 審查修正：fallback_for 的取代只套在主選項 author_families 列的家族）。
#   GPT 審查選項掛 usage_gate（本週用量 >= 80% 自動跳過，同 Fable）。沒有 GPT 實例的人，GPT 選項全部跳過，行為跟以前一樣。
# second_opinion 選項可寫 author_families（只審這些家族的產出），例如 Neon 只當審 Claude 的備援。
levels:
  # 共享目錄保留有訂閱者的 Claude 類別。停用實例不派，即使目錄仍列出模型。
  # 無 Claude 的 profile 以 classes: [] 及 exclude_models 排除 Fable、Opus、Sonnet，勿自動借用第三方桶。
  medium:
    name: 中
    route:
      - class: gemini-fast
        thinking: xhigh
        tasks: [docs, readonly]
        note: 大範圍讀檔、唯讀檢查與文件雜務預設用 Hydrogen xhigh
      - class: gemini-pro
        thinking: xhigh
        note: 多檔／UI 與中級實作預設用 Neon xhigh；Hydrogen 不可用時也接 docs／readonly
      - class: claude-opus
        thinking: medium
        tasks: [docs, readonly]
        note: 讀檔／雜務的 Claude 選項（Opus effort medium），或沒有 Gemini 實例時使用
      - class: claude-opus
        thinking: high
        tasks: [ui-small, code-small]
        note: 日常多檔／UI 實作的 Claude 選項（Opus effort high），或沒有 Gemini 實例時使用
      - class: claude-sonnet
        thinking: medium
        note: 退路：Sonnet 低優先退路（2026-11-27 拍板結案保留；沒有 Gemini 實例或省 Opus 額度時可選）
        trial: sonnet-trial
      - class: codex-sol
        thinking: medium
        tasks: [docs, readonly]
        trial: gpt-shadow
        note: GPT 可選備援（影子試行）：讀檔／雜務用 GPT-6.2-Sol medium；只訂 GPT 的人用它當主路由
      - class: codex-sol
        thinking: high
        tasks: [ui-small, code-small]
        trial: gpt-shadow
        note: GPT 可選備援（影子試行）：日常多檔／UI 用 GPT-6.2-Sol high
    second_opinion:
      - {class: gemini-pro, thinking: high, tasks: [ui-small, code-small], role: 一般程式跨家唯讀審查（reviewer_code：審 Claude／GPT 小改與 UI 改動用 Neon high，省 Carbon 額度）}
      - {class: gemini-carbon, thinking: high, tasks: [ui-small, code-small], role: 一般程式跨家唯讀審查備援（Neon 不可用時用 Carbon high）}
      - {class: claude-opus, thinking: high, tasks: [ui-small, code-small], role: 一般程式跨家唯讀審查（審 Gemini／GPT 小改與 UI 改動用 Opus high）}
      - {class: claude-sonnet, thinking: high, tasks: [ui-small, code-small], role: 一般程式跨家唯讀審查省額度備援（Sonnet high）}
      - {class: codex-sol, thinking: high, tasks: [ui-small, code-small], usage_gate: below_threshold, role: GPT 可選一般程式審查者（審 Claude 或 Gemini 小改與 UI 改動用 Sol high）}
      - {class: codex-astra, thinking: high, tasks: [ui-small, code-small], usage_gate: below_threshold, role: GPT 一般程式審查備援（Astra high，依 model_upgrades 選版；Sol 不可用時接手）}
  high:
    name: 高
    prework:
      - {class: gemini-pro, thinking: xhigh, role: 前置苦工：讀程式、收資料、重現、列候選與證據，不下結論、不改檔；交由主路由定案}
    route:
      - class: claude-fable
        thinking: high
        when: 這次要派的實例本週 Claude 用量未達 80%（未知視為未達，見 usage_signal）
        usage_gate: below_threshold
        note: 重要統整、設計決策與核心／高風險改動首選 Fable 5.2 high（選配：個人層宣告了 claude-fable 才會出現）
        pending: >-
          【待驗證】Fable 與 Opus 的週額度是否共池；達 80% 時由上往下自動改走下一順位
      - class: gemini-carbon
        thinking: high
        note: 對等雙強主路由（Carbon high，與 Claude 主線互補；單一自動派工實例忙碌時優先派 Claude 實例免排隊）
      - class: antigravity-opus
        thinking: high
        when: 本週 Claude 用量 >= 80%（見 usage_signal），而且任務是 accounting、risk 或 orders
        tasks: [accounting, risk, orders]
        note: 同帳號 Claude & GPT 桶的 Opus 額度備援，只用在這三類
      - class: claude-opus
        thinking: high
        when: 沒有可用的 Fable 5.2（選配沒宣告，或本週用量 >= 80%），也沒有可用的 Carbon 實例
        note: 沒有 Fable 的人高級就用這一項（Opus 5.5 high）；有 Fable 的人當額度備援
      - class: codex-astra
        thinking: high
        trial: gpt-shadow
        note: Astra high，依 model_upgrades 先派 6.3，無可用實例再用 6.2
    second_opinion:
      - {class: gemini-carbon, thinking: high, role: 跨家唯讀審查 Claude（Fable／Opus）的產出（Carbon high，審查者不比作者弱）}
      - {class: claude-fable, thinking: high, author_families: [gemini], role: 跨家唯讀審查 Gemini（Carbon／Neon）的重要產出（有 Fable 時用 Fable 5.2 high，不降級用 Opus 審 Carbon）}
      - {class: claude-opus, thinking: xhigh, fallback_for: claude-fable, role: 審 GPT 產出（有沒有 Fable 都用 Opus xhigh），以及沒有 Fable 時審 Gemini 重要產出的備援（回報註明審查者是備援）}
      - {class: codex-sol, thinking: high, tasks: [synthesis, major-change, design-decision], usage_gate: below_threshold, role: GPT 可選審查者：審 Claude 或 Gemini 產出（Sol high；Carbon 或 Claude 審查者不可用時接手）}
      - {class: codex-sol, thinking: xhigh, tasks: [accounting, risk, orders], usage_gate: below_threshold, role: GPT 可選審查者：帳務、風控、下單用 Sol xhigh}
      - {class: codex-astra, thinking: high, usage_gate: below_threshold, role: GPT 跨家審查備援（Astra high，依 model_upgrades 選版；Sol 不可用時接手）}
      - {class: gemini-pro, thinking: xhigh, author_families: [claude], role: Carbon 不可用時審 Claude Opus 產出的備援（Neon xhigh）}
  higher:
    name: 更高
    prework:
      - {class: gemini-pro, thinking: xhigh, role: 前置苦工：讀程式、重現錯誤、縮小範圍、列假設與證據，不改檔；交由主路由定案}
    route:
      - {class: claude-opus, thinking: xhigh, note: 維持 Opus 5.5 xhigh（不預設 max）；仍無法收斂或遇高風險架構／重要統整時，有 Fable 才升 Fable 5.2 high}
      - {class: codex-astra, thinking: xhigh, trial: gpt-shadow, note: 難題用 Astra xhigh，依 model_upgrades 選版}
    second_opinion:
      - {class: gemini-carbon, thinking: high, role: 跨家唯讀審查 Claude Opus 的修法（Carbon high）}
      - {class: claude-fable, thinking: high, author_families: [gemini], role: 跨家唯讀審查 Gemini 的修法（Fable 5.2 high）}
      - {class: claude-opus, thinking: xhigh, fallback_for: claude-fable, role: 審 GPT 修法（有沒有 Fable 都用 Opus xhigh），以及沒有 Fable 時審 Gemini 修法的備援}
      - {class: codex-sol, thinking: high, usage_gate: below_threshold, role: GPT 可選審查者：審 Claude 或 Gemini 的修法（Sol high）}
      - {class: codex-astra, thinking: high, usage_gate: below_threshold, role: GPT 難題審查備援（Astra high，依 model_upgrades 選版；Sol 不可用時接手）}
  verify:
    name: 獨立驗收
    route:
      - {class: claude-opus, thinking: xhigh, role: 高風險主驗收（維持 Opus 5.5 xhigh；失敗或審 Gemini Carbon／Neon 重要產出時，有 Fable 才升 Fable 5.2 high）}
      - {class: gemini-carbon, thinking: high, role: Gemini 備援主驗收（無 Claude 或 Claude 額度見底時用 Carbon high 獨立驗收，省 Codex 額度供跨家審查；只訂 Gemini 的人用它）}
      - {class: codex-sol, thinking: xhigh, trial: gpt-shadow, role: GPT 可選備援（影子試行）：獨立驗收用 GPT-6.2-Sol xhigh；只訂 GPT 的人用它}
    second_opinion:
      - {class: gemini-carbon, thinking: high, role: 跨家唯讀第二意見（作者是 Claude 時用 Carbon high）}
      - {class: claude-fable, thinking: high, author_families: [gemini], role: 跨家唯讀第二意見（作者是 Gemini Carbon／Neon、而且有 Fable 時用 Fable 5.2 high；日常中級才允許 Opus xhigh）}
      - {class: claude-opus, thinking: xhigh, fallback_for: claude-fable, role: 審 GPT 產出（有沒有 Fable 都用 Opus xhigh），以及沒有 Fable 時審 Gemini 產出的備援（回報註明審查者是備援）}
      - {class: codex-sol, thinking: high, usage_gate: below_threshold, role: GPT 可選第二意見：審 Claude 或 Gemini 產出（Sol high）}
      - {class: codex-astra, thinking: high, usage_gate: below_threshold, role: GPT 第二意見備援（Astra high，依 model_upgrades 選版；Sol 不可用時接手）}
  architecture:
    name: 重大架構盲審
    route:
      - {class: claude-fable, thinking: high, role: 兩階段防迎合盲審（Stage 1 零錨定獨立設計寫盤 → Stage 2 讀提案對決；強制隔離記憶注入；死結才 xhigh）}
      - {class: claude-opus, thinking: xhigh, fallback_for: claude-fable, role: 沒有 Fable 時的兩階段盲審（Opus 5.5 xhigh；協定與記憶隔離照 blind_review）}
      - {class: codex-astra, thinking: xhigh, trial: gpt-shadow, role: 兩階段盲審用 Astra xhigh（協定與記憶隔離照 blind_review）}
    second_opinion:
      - {class: gemini-carbon, thinking: high, role: 跨家架構盲審（作者或主審是 Claude 時用 Carbon high；強制隔離記憶注入）}
      - {class: claude-fable, thinking: high, author_families: [gemini], role: 跨家架構盲審（作者或主審是 Gemini 時用 Fable 5.2 high；強制隔離記憶注入）}
      - {class: claude-opus, thinking: xhigh, fallback_for: claude-fable, role: 作者或主審是 GPT 時的跨家架構盲審（有沒有 Fable 都用 Opus xhigh），以及沒有 Fable 時審 Gemini 的備援（強制隔離記憶注入）}
      - {class: codex-sol, thinking: xhigh, usage_gate: below_threshold, role: GPT 可選跨家架構盲審（Sol xhigh；強制隔離記憶注入）}
      - {class: codex-astra, thinking: high, usage_gate: below_threshold, role: GPT 跨家架構盲審備援（Astra high；強制隔離記憶注入）}

# 重大架構兩階段防迎合盲審協定（2026-11-25 定案）。
blind_review:
  stages:
    - Stage 1（零錨定獨立設計）：只提供問題邊界、限制條件與一手環境／原始碼證據，絕不提供既有提案、選項排名或前人結論；審查者必須先將獨立設計寫入磁碟檔案。
    - Stage 2（正面對決）：確認 Stage 1 檔案寫入磁碟後，才讀取待審提案，逐項對決優劣、潛在靜默漏洞與具體改判條件。
  memory_isolation: >-
    盲審與工具評測子對話必須隔離跨對話記憶注入。2026-11-26 實測確認 claude-mem 同時經 SessionStart 與 PreToolUse:Read
    雙通道注入觀察標題，任務首行標記無法攔截；派送盲審時應指定 T3 的「No project」
    （由 t3_project_list 查得對應 ~/.t3/scratch 之 projectId，傳入 create_threads / t3_thread_launch 或 t3 thread start <No-project-id>）
    建立獨立 Scratch 對話並將證據內容透過任務訊息傳入（S1 實測 SessionStart 視為無記憶新專案；Read 通道於 Scratch 下之行為【待驗證】），
    或指定未安裝記憶 plugin 之乾淨實例。

# 驗收不過時怎麼升級。每次升級都要記進紀錄的 escalations；同設定重跑記 retries。單調往上不循環。
escalation:
  - {from: gemini-fast, to: gemini-pro, thinking: xhigh, why: Hydrogen xhigh 驗收不過，先升 Neon xhigh 重跑}
  - {from: gemini-pro, to: claude-opus, thinking: high, why: Neon xhigh 驗收不過，改由 Opus high 定案重跑}
  - {from: claude-sonnet, to: claude-opus, thinking: same, why: Sonnet 試行的品質保護：驗收不過就用 Opus、同一級 effort 重跑}
  - {from: medium, to: higher, after_failures: 2, why: 中級任務驗收不過 2 次升到 higher（Opus xhigh）；high 級自己的主路由（Fable／Carbon，都沒有時 Opus high）照下面幾條升，不走這條}
  - {from: {class: claude-opus, thinking: high, levels: [high]}, to: {class: claude-fable, thinking: high}, when: 有可用的 Fable 5.2, why: high 級 Opus high 備援驗收不過時升到 Fable 5.2 high（中級 Opus high 不走這條，走失敗 2 次升 Opus xhigh）}
  - {from: {class: claude-opus, thinking: xhigh}, to: {class: claude-fable, thinking: high}, when: 有可用的 Fable 5.2, why: Opus xhigh 仍無法收斂或遇高風險架構／重要統整時升到 Fable 5.2 high（max 不預設，僅限使用者明確指定）}
  - {from: {class: gemini-carbon, thinking: high}, to: {class: claude-fable, thinking: high}, once: true, when: 有可用的 Fable 5.2, why: Carbon high 驗收不過時換家改由 Fable 5.2 high 定案（僅對調一次，不循環）}
  - {from: {class: gemini-carbon, thinking: high}, to: {class: claude-opus, thinking: xhigh}, once: true, when: 沒有可用的 Fable 5.2, why: 沒有 Fable 的人，Carbon high 驗收不過時換家改由 Opus xhigh 定案（僅一次；仍不過照 Opus xhigh 的終點停下）}
  - {from: {class: claude-fable, thinking: high}, to: {class: gemini-carbon, thinking: high}, once: true, when: 有 Gemini Carbon 實例且尚未跑過 Carbon, why: Fable 5.2 high 驗收不過時換家改由 Carbon high 定案（僅對調一次，不循環）}
  - {from: {class: claude-fable, thinking: high}, to: stop, after_peer: true, why: Fable 5.2 high 與 Carbon high 皆無法收斂（或無跨家實例）時為升級終點，停下來回報【等你決定】（使用者明確指定才開 xhigh／max）}
  - {from: {class: claude-opus, thinking: high, levels: [high]}, to: {class: claude-opus, thinking: xhigh}, when: 沒有可用的 Fable 5.2, why: 沒有 Fable 的人，high 級 Opus high 驗收不過時升到 Opus xhigh}
  - {from: {class: claude-opus, thinking: xhigh}, to: stop, when: 沒有可用的 Fable 5.2, why: 沒有 Fable 的人以 Opus xhigh 為升級終點，仍不過就停下來回報【等你決定】}
  # GPT（2026-11-30）：同家先升檔、再換 Astra，最後換家一次；單調往上，max／ultra 不在升級鏈裡（使用者明確指定才開）。
  - {from: codex-luna, to: codex-sol, thinking: high, why: Luna 驗收不過，升 Sol high 重跑}
  - {from: codex-terra, to: codex-sol, thinking: high, why: Terra 驗收不過（瀏覽器操作以外的題），升 Sol high 重跑}
  - {from: {class: codex-sol, thinking: medium}, to: {class: codex-sol, thinking: high}, why: Sol medium 驗收不過，升 Sol high 重跑}
  - {from: {class: codex-sol, thinking: high}, to: {class: codex-astra63, thinking: high}, why: Sol high 驗收不過，改由 Astra high 定案重跑}
  - {from: {class: codex-sol, thinking: high}, to: {class: codex-astra, thinking: high}, when: 6.3 不可用, why: Sol high 驗收不過，改由 Astra high 定案重跑}
  - {from: {class: codex-sol, thinking: xhigh}, to: {class: codex-astra63, thinking: xhigh}, why: Sol xhigh（驗收）不過，改由 Astra xhigh 重跑}
  - {from: {class: codex-sol, thinking: xhigh}, to: {class: codex-astra, thinking: xhigh}, when: 6.3 不可用, why: Sol xhigh（驗收）不過，改由 Astra xhigh 重跑}
  - {from: {class: codex-astra63, thinking: high}, to: {class: codex-astra63, thinking: xhigh}, why: Astra high 驗收不過，升 Astra xhigh}
  - {from: {class: codex-astra, thinking: high}, to: {class: codex-astra, thinking: xhigh}, why: Astra high 驗收不過，升 Astra xhigh}
  - {from: {class: codex-astra63, thinking: xhigh}, to: {class: claude-opus, thinking: xhigh}, once: true, when: 有 Claude 實例（原生子代理或 T3）, why: Astra xhigh 仍不過時換家改由 Opus xhigh 定案（僅一次；仍不過照 Opus xhigh 的終點停下）}
  - {from: {class: codex-astra, thinking: xhigh}, to: {class: claude-opus, thinking: xhigh}, once: true, when: 有 Claude 實例（原生子代理或 T3）, why: Astra xhigh 仍不過時換家改由 Opus xhigh 定案（僅一次；仍不過照 Opus xhigh 的終點停下）}
  - {from: {class: codex-astra63, thinking: xhigh}, to: stop, when: 沒有 Claude 實例, why: 只有 GPT 的人以 Astra xhigh 為升級終點，仍不過就停下來回報【等你決定】（max、ultra 只在使用者明確指定時開）}
  - {from: {class: codex-astra, thinking: xhigh}, to: stop, when: 沒有 Claude 實例, why: 只有 GPT 的人以 Astra xhigh 為升級終點，仍不過就停下來回報【等你決定】（max、ultra 只在使用者明確指定時開）}

# 管道。
channels:
  native:
    use: 同供應商、沒有特殊設定、前景執行（Claude 用 Agent 工具，model 與 effort 都寫明）
  t3_cli:
    use: >-
      不在 T3 裡、這個 agent 還沒授權 T3 的 MCP 時，用 T3 Code 的本機 t3 thread CLI 開 T3 對話。
      已經接上 T3 MCP 的，優先用 t3_thread_launch 管道（能自己結案）。使用者要指定 T3 上的帳號實例或模型（例如 antigravity_main 加 gemini-4-hydrogen-xhigh）、
      想在 T3 側邊欄看到那條對話、要開在獨立 worktree，或要派給 T3 才有的帳號實例時用它。不要因為這裡沒有 delegate_task、
      t3_thread_launch 這類 MCP 工具就回答「沒辦法派給 T3」。
    how: >-
      PowerShell 打 t3；Git Bash 要打 t3.cmd。%USERPROFILE%\.t3\bin 只有 t3.cmd，Bash 只會自動補 .exe，所以 Bash 的
      command -v t3 找不到，不代表沒裝（2026-11-18 查證：Git Bash 的 PATH 有這個資料夾，t3.cmd --version 跑得動）。
      找不到時先跑 omnikit-capabilities 的清點。
      開對話：t3 thread start <project id 或專案內路徑，. 是目前 repo> "<任務說明>" --provider <實例> --model <模型代號>
      [--option <id=value>] --title "<標題>" --json [--wait]；說明很長時訊息填 -，從 stdin 讀。--provider 的值就是個人層 instances 的 key，
      要和 --model 一起給；不給 --model 用專案預設模型。要獨立 worktree 加 --worktree <分支或 commit> [--branch <新分支名>]。
      --wait 等到做完並印出回覆：結束碼 1 是執行失敗、2 是對話在等人回答。
      其他：t3 thread show <id> --json 看狀態與最新訊息；t3 thread send <id> "<訊息>" --wait 追問；t3 thread list --json 列出對話。
    thinking: >-
      t3 v0.1.12（2026-11-25 查 --help 確認）已支援 --option id=value（Claude 用 --option effort=high；Antigravity 用 --option thought_level=xhigh）。
      Antigravity 的模型也可把程度寫進模型代號（gemini-4-hydrogen-xhigh）；Gemini 一定要明確帶程度（路由選項都是 high 以上；Carbon 最高 high；Neon、Hydrogen 最高 xhigh），
      不帶就不知道後端用哪一級。GPT（codex 實例）帶 --option reasoningEffort=high --option serviceTier=<brief 給的值>，兩個都要寫
      【待驗證：t3 CLI 對 codex 的 --option 寫法還沒實測；delegate_task 帶 options 已於 2026-11-29 實測通過】。
    settle: >-
      t3 CLI 目前沒有 settle 子指令。主控有 T3 MCP 就用 t3_thread_organize 結案（見 t3_thread_launch）；沒有就在回報裡
      列出對話 id 與標題，請使用者在 T3 結案。
    vs: >-
      和其他管道的分工：同供應商、不需要指定帳號、不用在 T3 看到的，用原生子代理（最省事、結果直接回主線）；
      派給 Antigravity 的模型照使用者偏好 visibility 選（見 visibility）：visible 依序用 delegate_task（主控在 T3 裡）、
      t3_thread_launch（T3 外、接了 T3 MCP）、t3_cli（沒接或 MCP 斷線）；headless 用 agy_cli。
      要指定 T3 上的帳號實例（例如 antigravity_main、claudeAgent_2…）一律走 T3 的三個管道（agy_cli 只有本機 agy 單一登入帳號）。
    note: >-
      2026-11-25 實測（t3 v0.1.12-nightly.20261125.5222）：t3 thread start . "Probe: reply with exact word OK only, do nothing else."
      --provider <antigravity 實例> --model gemini-pro-orchestrator-neon --wait --json 回傳 {"status":"completed","reply":"OK"}。
  delegate_task:
    use: 在 T3 裡跨供應商（Gemini／Antigravity）、要獨立 worktree、要指定別的帳號實例（providerInstanceId）
    thinking: >-
      思考程度：在 target.options 傳 {thought_level: "xhigh"}（Claude 傳 {effort: "high"}；GPT 傳 {reasoningEffort: "high", serviceTier: "<brief 給的值>"}，
      2026-11-29 實測 gpt-6.2-sol 帶這兩個選項回傳 OK），或直接寫帶程度的代號（gemini-4-hydrogen-xhigh）。
      T3 介面若對目錄外的代號（如 gemini-pro-orchestrator-neon、antigravity 的 claude-opus-5-5）標示未列出，後端仍正常轉送執行（2026-11-25 實測通過）。
    note: >-
      現行規則：delegate_task 不能指定別的專案。【待驗證】T3 的 delegate_task 參數裡有 target.projectId，
      實際能不能把子任務開在別的專案還沒實測，驗證前照現行規則。
  t3_thread_launch:
    use: >-
      T3 的 MCP 工具（t3_thread_launch、t3_thread_wait、t3_thread_read、t3_thread_organize）。T3 外的 Claude Code、Codex
      接上 T3 MCP 之後，要指定 T3 的帳號實例與模型、要設思考程度、要自己結案時優先用它，比 t3_cli 完整；
      跨專案的工作也用它，開在那個專案裡。外部 agent 呼叫 delegate_task 會回錯，要用 t3_thread_launch。
      斷線（2026-11-21 查證）：t3 MCP 跑在 T3 桌面程式裡，看到 t3 (ECONNREFUSED) 或工具清單沒有 mcp__t3__*，
      是這段對話開的時候 T3 在重啟、更新或沒開，不是沒裝。請使用者在本對話打 /mcp 選 t3 按 Reconnect；同時改走 t3_cli，
      不要回答派不了。SessionStart hook engine/scripts/t3_watch.py 連不上時會叫起 T3 並留提醒。
    how: >-
      接法（2026-11-18 在這台用 Claude Code 實測通過）：claude mcp add --scope user --transport http t3 http://127.0.0.1:3773/mcp，
      再 claude mcp login t3。login 要在互動式終端機跑（agent 的 Bash 工具會回 this isn't an interactive terminal，改用終端機分頁）。
      核准頁要 Sign-in code 時用 t3 auth pairing create --ttl 10m 產生，要用預設 scope（只給 orchestration 兩個 scope 的碼
      不能核准 Full access）。瀏覽器跳到 localhost callback 連不上時，把完整網址貼回終端機的 paste the redirect URL。
      核准一次有效 30 天；每個 CLAUDE_CONFIG_DIR（以及 Codex 的每個 CODEX_HOME）都要各做一次，要使用者核准。
      Codex 照上游 pingdotgg/t3code 的 docs/user/outside-agents.md 用 codex mcp add t3 --url http://127.0.0.1:3773/mcp
      再 codex mcp login t3【待驗證：Codex 登入後叫用工具還沒實測】。omnikit-capabilities 的清點會列出哪些 agent 已經登記、授權。
    thinking: >-
      t3_thread_launch 的 modelSelection.options 是陣列，例如 [{id: "thought_level", value: "xhigh"}]。id 依 provider 不同：
      claudeAgent 系列用 effort（low、medium、high、xhigh、max、ultrathink），antigravity 用 thought_level（low、medium、high、xhigh；
      Carbon 最高 high；個人層 forbid_thinking 禁用的檔位不要用），codex 用 reasoningEffort（low 到 ultra；Luna 沒有 ultra）並另加
      {id: "serviceTier", value: "<brief 給的值>"}；實際可用的值以 orchestrator_capabilities 查到的為準（2026-11-25 實查 7 個 Antigravity 實例皆列出 Neon、Hydrogen、Carbon）。
    settle: >-
      t3_thread_organize 帶 action settle 與 threadId，再用 t3_thread_read 回讀確認 settled 是 true（2026-11-18 實測）。
      獨立開出的審查／調研子線產出報告落盤後，自動將結論同步回對應專案 NOW.md 並自 settle（不留在側邊欄製造噪音），
      且凡標示「【agent 可直接做】」且零風險的項目應直接順手收掉或接續委派推進。
      跨對話 settle 前必讀目標最後回覆，嚴禁封存標有【等你決定】／【進行中】／【卡住】或綁定未來排程之對話（除非使用者明確點名清除）；
      若子任務因失敗／中斷／卡住遭 T3 自動封存，父對話必須把未完項落盤專案 NOW.md 或立即補派；常駐主線應釘選（pin）並在 T3 關閉 sidebarAutoSettleOnMerge 防 PR 合併誤封存。

  agy_cli:
    use: >-
      用 agy 無頭模式派給 Antigravity 的模型：在背景跑、比較省事，但 T3 看不到這條對話，使用者看不到 prompt 和過程。
      Google Antigravity 條款第 6 條（https://antigravity.google/terms）明文允許透過支援介面跨代理呼叫與 agy -p 無頭模式，
      但禁止把 harness 當成外部迴圈或推論後端的裸模型代理（原始轉送）。
      在此紅線之上，OmniKit 另設自訂護欄：只用於單次代理任務並要求交付檔與 .done 完成標記（antigravity_turns.brief 的四件事，
      屬 OmniKit 自訂要求、非 Google 條款原文）；迴圈評審、批次評測或批次摘要一律改走 Claude 或 GPT 官方管道（agy -p /usage 等官方斜線指令不受此限）。
      visibility 是 headless 的使用者預設用它；visible 的使用者只在 T3 沒在跑、或使用者同意時用（見 visibility.modes.visible.fallback），
      用了要在回報裡寫明「這次走無頭模式，T3 看不到」與原因。
      用 omnikit-dispatch skill 的 run.py agy --class <類別> --thinking <程度> --brief-file <任務說明>；
      思考程度寫進模型代號（gemini-4-hydrogen-xhigh），只寫 gemini-4-hydrogen 會落到 medium，跟路由選項寫的程度不符，一定要帶程度。
    note: >-
      2026-11-16 用 agy 1.5.9 實測：xhigh 確實生效（log 印 resolved to gemini-4-hydrogen-xhigh，思考 token 約 high 的 2 到 3 倍）；
      能改檔並自己跑測試；終端機 PATH 只有系統路徑，腳本會把 uv、gh 的絕對路徑附在任務說明後面；
      腳本用 --dangerously-skip-permissions，任務說明前面固定加硬性限制（不 commit、不 push、不刪檔、不對外發送、不安裝），
      以及 antigravity_turns.brief 的收尾規定（交付檔沒指定時寫進 --result-file，預設在暫存資料夾）；
      結果一律由主控讀檔、跑測試驗收。用的是本機 agy CLI 登入帳號。

# 使用者偏好：派給 Antigravity 的子任務要不要開在 T3 看得到的對話。
visibility:
  default: visible
  default_why: >-
    沒設定時用 visible：使用者看得到派出去的 prompt 與過程，比較容易發現說明寫錯；T3 沒在跑時會自動退到 headless，
    不會因此派不出去。想要省事、只看結果的，在 profile 寫 headless。
  modes:
    visible:
      desc: 開成 T3 看得到的對話，能看 prompt 與過程、中途追問或停止
      channels:
        - {channel: delegate_task, when: 主控在 T3 裡}
        - {channel: t3_thread_launch, when: 主控在 T3 外、接了 T3 MCP}
        - {channel: t3_cli, when: 主控在 T3 外、沒接 T3 MCP 或 MCP 斷線（ECONNREFUSED）；t3 thread start ... --provider <實例> --model <帶程度的代號> --title "<標題>"}
      fallback: >-
        T3 沒在跑（t3 thread list 連不上，叫起 T3 也起不來）時退到 agy_cli，回報裡寫明「這次走無頭模式，T3 看不到」與原因；
        這台沒有 agy 就停下來請使用者開 T3。要看 thinking_tokens 確認思考程度而改走 agy_cli 時，先問使用者。
    headless:
      desc: 走 agy 無頭模式，在背景跑、比較省事，只看結果；T3 看不到過程
      channels:
        - {channel: agy_cli, when: 這台有 agy（Antigravity CLI），而且用的是 agy 登入的那個帳號}
      fallback: >-
        要指定 agy 沒登入的帳號實例（例如 antigravity_2、antigravity_work），或這台沒有 agy 時，改用 visible 的三個管道。

# 派給 Antigravity 的回合怎麼收尾。所有管道都適用：agy_cli、t3_cli、t3_thread_launch，主控在 T3 裡用 delegate_task 也一樣。
antigravity_turns:
  why: >-
    2026-11-18 實測：Antigravity 的 T3 對話跑完最後一個指令、回報檔寫好後，ACP 程序可能讓 session/prompt 一直不結束；
    上游 pingdotgg/t3code PR #30377 在 AntigravityAdapterV2.ts 寫死 promptInactivityTimeout 15 分鐘，不能設定，
    15 分鐘無輸出後 T3 會印「Antigravity sent nothing for 15 minutes」並標成 failed。同一次也曾因前景跑伺服器撞到 600 秒工具逾時。
  brief:
    - 交付物先寫成檔案，路徑由主控在任務說明裡指定
    - 最後一個動作是寫完成標記檔（交付檔路徑加 .done，例如 report.md.done），寫完才送出最後回覆
    - 最後回覆不超過 10 行，附上交付檔路徑
    - 伺服器、watcher 這類不會自己結束的程式一律背景啟動，不要在前景跑
  verify: >-
    有 T3 MCP 時：用 t3_thread_wait 搭配短逾時（約 60 秒）輪詢；看到完成標記，而且 1 到 2 分鐘沒有新活動，就呼叫
    t3_thread_interrupt 中斷回合，再用 t3_thread_organize 帶 action settle 結案（照 t3_thread_launch 的 settle 回讀確認），
    不用空等 15 分鐘。只有 t3_cli 時：t3 thread 沒有中斷子指令；Antigravity 的長任務不加 --wait，改用 t3 thread show 看狀態並檢查完成標記，
    標記在就當作完成去驗收，回報裡列出對話 id 與標題，請使用者在 T3 停止並結案。agy_cli：run.py agy 會在任務說明前面自動加這四件事，
    輸出的 done_marker 說明標記檔在不在。
  failed_15min: >-
    對話以「sent nothing for 15 minutes」失敗收場時，先檢查交付檔和完成標記，不要直接重派：東西都在就當作完成、照常驗收並結案；
    不在就用 send（t3_thread_launch 的對話用 MCP，t3_cli 用 t3 thread send）請它接著做。Antigravity 主線出現這個橫幅時，
    同樣先看工作是否已完成，未完成再送「繼續」。
  main_thread: >-
    T3 server 原始碼把 Antigravity 的 promptInactivityTimeout 寫死成 "15 minutes"（Claude 與 Codex 皆無此限制，下次 T3 升版時重查）。
    主線不限制供應商；Antigravity 主線遇大型任務時採背景子對話或分階段回報節奏，避開單回合 15 分鐘無輸出逾時，遇到橫幅時先檢查完成狀態與交付物再續跑。
  user_in_t3: 使用者自己在 T3 開的對話：看到回報檔已經出現、對話卻還顯示 working，直接按停止。
  no_custom_agent: >-
    Antigravity 一律跑預設通用 Agent ＋ 按需 Skill／規則，嚴禁建立或傳入自訂 `--agent`（官方 2026-11-27 確認自訂 agent 扣額高於預設 Agent、
    2026-11-30 撤回加價並表示改尋其他防濫用機制（google-antigravity/antigravity-cli#1890）；「4 倍」只是社群實測、非官方公告。
    禁令照舊：計費與防濫用機制仍未定案）。
  pending:
    - 【待驗證】t3_thread_interrupt 能不能立刻收掉這種卡住的回合
    - 【待驗證】中斷會不會把最後那則回覆一起吃掉
    - 【待驗證】agy CLI 的無頭模式（agy_cli）會不會有同樣的問題

# 本週 Claude 用量（給 high 級的 80% 條件用）。
# 第二意見看額度到期（2026-11-26 定案）：跨家審查固定換另一家，會在作者那一家的額度快作廢時，反而去花另一家還很久才重置的額度。
# 兩個條件都成立才改判：
#   1. 作者那一家有可自動派的帳號距週重置不到 within_hours、而且週剩 >= min_weekly_remaining_pct；
#   2. 另一家（有可自動派實例的其他供應商）沒有符合同樣條件的帳號。
# 改判算出「同一家、不同模型、不同帳號」的人選：照 same_vendor 的對照（作者類別 → 人選類別與思考程度），
# 快到期的帳號排前面；人選不能用作者那個帳號，也不能跟作者同一個模型（同一個模型不審自己的原則不變）。
# 2026-12-03 修正：寫的與審的必須不同家（dispatch.md 硬規則），改判只能用在作者或附加工作，不能取代或覆蓋跨家審查；
# brief 的審查一律走跨家人選，改判只在已有跨家審查者時附成附加工作提示（burn_extra），最後再由家族閘撤下任何同家審查者。
# 沒有跨家人選時照「只有一家就不做跨家審查、不讓同一個模型審自己」處理，並印出原因。
# 使用者明說要燒某些帳號時（run.py show --burn <實例>），把那些帳號當成條件 1 成立，同樣套用。
# within_hours 對齊 weekly-first 的快過期門檻（account_pool.EXPIRING_SOON_SEC，測試會比對兩者一致）。
# 個人層實例可寫 access_ends（訂閱到期時刻，ISO 8601）：額度作廢時刻取週重置與 access_ends 較早的，weekly-first 與條件 1 都照這個算；過了就不再自動派、不再推薦。
second_opinion_burn:
  within_hours: 48
  min_weekly_remaining_pct: 20
  same_vendor:
    claude-fable:  {class: claude-opus,   thinking: xhigh}
    claude-opus:   {class: claude-fable,  thinking: high}
    claude-sonnet: {class: claude-opus,   thinking: xhigh}
    gemini-pro:    {class: gemini-carbon, thinking: high}
    gemini-fast:   {class: gemini-carbon, thinking: high}
    codex-sol:     {class: codex-astra,   thinking: high}
    codex-astra63: {class: codex-sol,     thinking: xhigh}
    codex-astra:   {class: codex-sol,     thinking: xhigh}

usage_signal:
  claude_weekly_threshold_pct: 80
  # GPT（Codex）實例的週門檻（2026-11-30）：來源是 T3 供應商快取 ~/.t3/caches/<實例>.json 的 usageLimits.windows
  # （kind session 是 5 小時窗、kind weekly 是週窗；只讀 windows，不讀 auth），掛 usage_gate 的選項與 weekly-first 都照它算。
  codex_weekly_threshold_pct: 80
  # 門檻對「這次要派的實例」判定（2026-11-26 修正）：來源與 weekly-first 相同（account_pool.claude_quotas：狀態列快照、
  # T3 供應商快取、手動登記取最新）；route 選項寫 usage_gate: below_threshold 的，已達門檻的實例移到不派並附原因。
  source: >-
    Claude Code 狀態列的 JSON 輸入有 rate_limits.seven_day.used_percentage（官方文件 code.claude.com/docs/en/statusline，
    只有 Pro、Max、Ultra 訂閱，而且要該對話第一個回應之後才有），加上 T3 供應商快取 ~/.t3/caches/<實例>.json 的 usageLimits。
  pending: >-
    claude_allow.py 會把 dispatch.py statusline --dir 接進 ~/.claude 及所有已宣告的多帳號 CLAUDE_CONFIG_DIR（如 ~/.claude-work 等；2026-11-23 多帳號實測通過）；
    T3 裡跑 Claude 則由 account_pool.py 讀取 ~/.t3/caches/<實例>.json 的 usageLimits（不讀 auth 欄位）。查不到（unknown）時不要假設已達 80%。
  # 額度係數（2026-11-29）：同樣的 token，不同管道吃 Claude 訂閱額度的倍數不同；估算額度時乘上係數，量法是「實耗 ÷ 估算」。
  # 出處：anthropics/claude-code#97074（open，claude -p 的 5 小時額度每 token 約 1.8 倍）、pingdotgg/t3code#24649（T3 改用 t3-code entrypoint）。
  # 上游修好（#97074 關閉且實測回到 1 倍）就把 sdk-cli 改回 1.0。
  quota_factors:
    t3-code: {channels: [delegate_task, t3_thread_launch, t3_cli], five_hour: 1.0, weekly: 1.0, note: T3 管道的 Claude 對話（v0.1.7 起 entrypoint t3-code）}
    sdk-cli: {channels: [claude -p], five_hour: 1.8, five_hour_observed: 1.6 到 3, weekly: 1.0, note: claude -p 無頭執行（entrypoint sdk-cli）}
  no_entrypoint_spoof: >-
    不要自己把 entrypoint（CLAUDE_CODE_ENTRYPOINT 等）改成 cli 來規避係數，那是冒充官方客戶端；需要 Claude 無頭執行又在意 5 小時額度時改走 T3 管道。

# Antigravity 停權即全停（2026-11-29 定案；2026-12-01 依新條款改寫理由、機制不變）：新條款寫明違規只停用 Antigravity 存取、
# 可申訴恢復，不影響 Google 主帳號；但停權當下不知道是哪一條觸發，原因未明前繼續改派別的帳號可能踩同一個雷而連坐，所以照樣全停。
account_suspension:
  match: This service has been disabled in this account for violation of Terms of Service
  scope: antigravity
  infra_issue: account_suspended
  action: >-
    任一 Antigravity 實例回這句（account_pool 分類成 tos_banned）時，立刻停止派給所有 Antigravity 實例，不自動改派下一個帳號；
    記委派紀錄 run.py log --error tos_banned（infra_issue 自動記 account_suspended，也可直接帶 --infra account_suspended），
    回報第一句標【等你決定】，由使用者決定要不要申訴、何時恢復。只停 Antigravity 存取（可申訴），不影響 Google 主帳號；
    Claude 與其他供應商照常派。

# 背景失控上限（2026-11-29 定案）：每個委派子任務都要有停損點，避免背景迴圈在沒人看的時候燒額度。
runaway_guard:
  brief: 任務說明寫明最長時間（例如「時間上限 3 小時」）或回合上限；沒寫就不要派
  enforce: 超過上限還在跑的，由主控 task_cancel（只有 t3_cli 時請使用者在 T3 停止），回報寫明做到哪、為什麼超時
  measure: 委派紀錄的 duration_sec 超過任務說明上限的筆數，就是失控子任務次數

# 跨家審查 3 輪硬斷路器與精簡審查模板（2026-12-02 定案，2026-12-08 補全綠自動放行出口）：
# 同一工作包（work_id）實質審查（排除撞額度或 skipped 未產出結論者）硬上限 3 輪；第 4 次派發審查直接由 dispatch.py brief 硬攔截。
# 出口分流：
#   - 停機交使用者拍板：雙方分歧、修不過、或涉及架構／安全變更（僅使用者明確特批時傳 --force-review "<理由>" 放行第 4 輪）。
#   - R3 末輪修正全綠直接合併：R3 審查後的末輪修正已通過原審查者所有失敗重現腳本＋全倉單元測試＋CI 全綠，且無架構／安全變更時，
#     依個人規則（如 merge 也直接做）直接合併並於完工回執註記，不再停機問合併、不加審第 4 輪。
review_circuit_breaker:
  max_rounds: 3
  prompt_rule: 只列出你會因此阻擋合併的真實缺陷，每項必附 file:line、錯誤原因與可執行的失敗重現證明
  final_round_auto_merge: >-
    R3 末輪修正已通過原審查者所有失敗重現腳本＋全倉測試＋CI 全綠，且無架構／安全變更 → 依個人合併規則直接合併並於回執註記（免加審第 4 輪）；
    若仍有雙方分歧、修不過或涉架構／安全變更，才停機以【等你決定】交使用者拍板

# Sonnet 低優先退路品質保護（2026-11-27 拍板結案保留，原 16 筆 medium 一次通過率 75.0% 未達退回門檻）。
trials:
  sonnet-trial:
    class: claude-sonnet
    baseline: claude-opus
    compare: 同一級任務的一次通過率（first_pass），以一開始派的模型分組
    min_samples: 20
    min_baseline: 10
    max_gap_pp: 10
    action: Sonnet 比 Opus 低 10 個百分點以上，就把 levels.medium 的 claude-sonnet 換回 claude-opus（同一級 effort）
    how: omnikit-dispatch skill 的 dispatch.py stats（repo 裡是 uv run engine/scripts/dispatch.py stats）
    note: >-
      2026-11-27 拍板 3A：到期直接結案並保留為 medium 第 5 順位低優先退路，維持統計門檻監控。
    control_every: 0
  # 舊版 GPT 影子試行（僅 Sol、6.2 Astra）：照 2026-11-29 實測報告第三層，
  # 每個準備轉正的角色（級別 × 角色 × 類別）累積 >= 20 筆實地可評樣本、附 Wilson 95% 區間才判定。stats 只印建議，不自動改路由。
  # require_tag（2026-12-01 PR #30 審查修正）：只算帶試行標記的紀錄（brief 選到標 trial: gpt-shadow 的路由時，log 樣板印 --trial，
  # brief --track 的 pending 也會帶到 log --from-brief），而且級別、類別、檔位、任務要對得上那個路由選項，角色要是路由角色
  # （verify 是 reviewer，其他是 author），實際模型沒換；試行外的紀錄一律不算。轉正建議另附跨家審查確認的真缺陷與額度問題筆數。
  gpt-shadow:
    class: [codex-sol, codex-astra]
    baseline: claude-opus
    group_by: [class, role]
    goal: promote
    require_tag: true
    compare: 同一級、同一角色的去噪 model_ok，以一開始派的模型分組，基準是同級同角色的 Opus
    min_samples: 20
    min_baseline: 10
    max_gap_pp: 10
    action: 差距低於 10 個百分點就印「達轉正門檻，等你拍板」；轉正（調前路由順位）由使用者決定，不自動改
    how: omnikit-dispatch skill 的 run.py stats（repo 裡是 uv run engine/scripts/dispatch.py stats）
    control_every: 0
  # 降檔閘（effort trial，2026-11-30 Q5）：同一模型兩個思考檔位的實戰對照。預設關閉，個人層 dispatch.md 寫
  # effort_trials: [<名稱>] 才啟用；啟用時 brief 以工作包為單位交替兩臂並印出這次是哪一臂，log 帶 --effort-trial。
  # 判定：兩臂各 >= min_samples 筆實地樣本（每個 --work 只算一次）、低檔一次通過率不比高檔低 max_gap_pp 個百分點以上、
  # 跨家審查確認的真缺陷率（--review-findings，或同 --work 的實地、不同家審查者 --subject-pass no；同家或 --origin eval 的審查不算；
  # 已審樣本各 >= min_reviewed）兩臂的 Wilson 區間要重疊（沒重疊就不建議，低檔較低也一樣，要放寬先改這裡的門檻）、
  # 低檔中位耗時快 min_speedup_pct% 以上 → stats 印「建議降檔，等你拍板」。絕不自動改個人層 effort_overrides。
  # 同一套機制適用所有模型；內建 Opus 與 Gemini Neon／Hydrogen 三組，其他照下面的範例格式加。
  effort-opus-high-vs-xhigh:
    kind: effort
    class: claude-opus
    levels: [high]
    arm: high
    baseline: xhigh
    min_samples: 20
    min_reviewed: 10
    max_gap_pp: 10
    min_speedup_pct: 30
    action: 達標時 stats 印「建議降檔，等你拍板」；改不改 effort_overrides 由使用者決定
  # Gemini Neon／Hydrogen 降檔閘（2026-12-07 體檢第 2 題定案：保留 xhigh、開實地對照）：medium 級主路由的 Neon（gemini-pro）
  # 與 Hydrogen（gemini-fast）各自以工作包交替 high／xhigh 兩臂，判定門檻同 Opus 那組；只在個人層 effort_trials 宣告才啟用。
  effort-neon-high-vs-xhigh:
    kind: effort
    class: gemini-pro
    levels: [medium]
    arm: high
    baseline: xhigh
    min_samples: 20
    min_reviewed: 10
    max_gap_pp: 10
    min_speedup_pct: 30
    action: 達標時 stats 印「建議降檔，等你拍板」；改不改 effort_overrides 由使用者決定
  effort-hydrogen-high-vs-xhigh:
    kind: effort
    class: gemini-fast
    levels: [medium]
    arm: high
    baseline: xhigh
    min_samples: 20
    min_reviewed: 10
    max_gap_pp: 10
    min_speedup_pct: 30
    action: 達標時 stats 印「建議降檔，等你拍板」；改不改 effort_overrides 由使用者決定
  # 範例（未內建；要用時照格式加進 trials 並在個人層 effort_trials 宣告）：
  #   effort-sol-medium-vs-high:     {kind: effort, class: codex-sol,   levels: [medium], arm: medium, baseline: high,  min_samples: 20, min_reviewed: 10, max_gap_pp: 10, min_speedup_pct: 30}
  # 外部證偽判準注入試行（2026-12-02 Wave 1 定案，對應 Stage 2 裁決 P1-D1 / P2-D2）：
  # 對高級別設計與難題派工（architecture、design-decision、synthesis、hard-bug、acceptance-loop）由 dispatch.py brief 自動注入外部證偽判準段
  # （常駐規則增量 0 bytes）；預先登記兩臂各 >= 20 筆配對試行退役門檻（實驗臂 --trial ambitious-brief 對照臂加 --control，個人層設
  # brief_trials: [ambitious-brief] 可按工作包 1:1 自動交替）。兩臂皆 >= 20 筆且已審 >= 10 筆時，實驗臂真缺陷率 Wilson 95% 區間上界
  # 低於對照臂下界才建議轉正；否則或耗時中位數增幅 >= 30% 且缺陷率無改善則建議退役。
  ambitious-brief:
    kind: brief_block
    tasks: [architecture, design-decision, synthesis, hard-bug, acceptance-loop]
    min_samples: 20
    min_reviewed: 10
    max_duration_overhead_pct: 30
    block_text: >-
      外部證偽判準（寫進任務說明，verify 首項驗收）：動手前明列 1 條鐵律不變量（禁改既有測試考卷）與 1 條獨立於主觀感覺的可執行 Pass/Fail 外部驗證指令
    action: 兩臂各 >= 20 筆且已審 >= 10 筆時，實驗臂真缺陷率 Wilson 95% 區間不重疊且較低才建議轉正；否則或耗時中位數增 >= 30% 無改善則建議退役

# 委派紀錄：每次委派結束時一行 JSONL（Schema v2，向後相容 v1 舊紀錄），存在本機，不進 repo。
# dispatch.py check 會強制比對這裡的 log.fields 與 make_record() 實際寫出的欄位集合。
# 2026-11-30 加 effort_trial（降檔閘名稱，沒參加是 null）與 review_findings（跨家審查確認的 P0／P1 數，沒填是 null）。
# 2026-12-01 加 trial（路由選項的試行標記，例如 gpt-shadow；brief 選到標 trial 的路由才帶，沒有是 null）。
log:
  path: '~/.omnikit/dispatch/log.jsonl'
  fields: [ts, project, task, level, channel, instance, class, model, thinking, first_pass, retries, escalations, final_class, verdict, error_kind, rules_version, profile, control, note, schema_version, origin, role, infra_issue, scope, unverified, subject_pass, model_ok, defect_kind, retries_infra, retries_quality, judged_model, judged_thinking, duration_sec, work_id, eval_ref, inferred, effort_trial, review_findings, trial]
```
