---
name: omnikit-setup
description: 純手動斜線技能（/omnikit-setup、$omnikit-setup、/ok 設定）：用簡短訪談建立或重新設定使用者自己的 OmniKit profile，並接上 Claude Code、Codex 與 Antigravity；也替名冊沒有的工作加私有領域模組。零開局常駐描述開銷。Manual slash skill for OmniKit profile setup interview.
disable-model-invocation: true
---

# OmniKit 設定訪談

目標：依這台電腦和使用者的需求，產生他自己的 profile，並接上這台接好的 agent（Claude Code、Codex、Antigravity）。profile 存在 repo 外的 `~/.omnikit/profiles/<名稱>/`（掃描結果的 `omnikit.profiles_dir`），不會被 commit 或 push，在 repo 裡跑 `git status` 也看不到。下面的指令路徑都相對於這個 skill 的資料夾；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

原則：

- **優先推薦本機網頁控制面板（最直覺、免打字）**：先用 2 行告訴使用者可以隨時開啟本機控制面板（執行 `uv run ~/.omnikit/current/scripts/cockpit.py open` 或說 `/ok 面板`），在瀏覽器一頁勾選目標套餐、全部 9 項習慣與精選工作台工具，按一鍵套用即可完成！若使用者想直接在目前對話裡完成設定，或環境無法開瀏覽器，就照下面精簡訪談幫他做完。
- 對話訪談最多 5 題，選擇題為主。掃描查得到的不問，只請使用者確認。
- 你只負責問問題、把答案寫成 JSON；規則檔與情境檔一律由 `setup.py`（背後同步更新 `~/.omnikit/kit.yaml` 單一事實來源）產生，不要自己寫或改 profile 資料夾裡的檔案，也不要在 repo 的 `data/profiles/` 建檔。
- 寫入之前一定先給使用者看預覽，取得同意。
- 不讀、不印金鑰；掃描結果只有名稱與版本。

## 1. 掃描

```
uv run scripts/setup.py scan --project <使用者現在的專案資料夾>
```

`--project` 只用來預選第 1 題的領域：只看資料夾裡的檔名，不讀內容。使用者沒有開專案就不加。

用 3 到 5 行告訴使用者看到什麼：

- 裝了哪些 agent。OmniKit 接的是 Claude Code、Codex 與 Antigravity（`omnikit_supported`）；已經接上的列在 `omnikit.connected_agents`。有裝、但不在 `connected_agents` 裡的，提醒在 repo 根目錄重跑 `install.ps1` 接上；其他 agent 不在支援範圍，這次不處理。
- 目前的 profile（`omnikit.profile`）；`profile_chosen` 是 false 表示還在用預設的 default（下載、安裝前會先問）。
- `omnikit.previous_answers` 不是 null：那是上次訪談的答案。下面每一題的預設就照它帶入，使用者只改想改的。
- `omnikit.legacy_profiles` 不是空的：舊版把這些 profile 存在 repo 裡（`data/profiles/<名稱>/`），`git status` 看得到。開始訪談前先說明新版改存在 `profiles_dir`、不會被 commit，問「要搬過去嗎？搬好、確認內容一樣之後，會刪掉 repo 裡的舊檔」。同意才跑 `uv run scripts/setup.py migrate --yes`，把輸出照實回報；不同意就不搬，舊的照常可以用，但重新訪談時不能沿用同一個名稱。

## 2. 訪談

Claude Code 用 AskUserQuestion（一次最多 4 題）；Codex 一次列出編號問題，讓使用者用編號回答。

第一輪，選擇題：

| # | 問題 | 選項 → 答案欄位 |
|---|---|---|
| 1 | 你用 agent 做哪幾種工作？（可複選） | 掃描結果 `omnikit.domains` 的每個領域，講 `name` 與 `summary` → `domains`（填領域的 `id`） |
| 2 | 最希望 AI 遵守哪些習慣？（自由複選，不限數量！） | 防假完工真機實測 `anti-fake-done`（預設推薦）、改完附上真實測試輸出 `no-verification`（預設推薦）、不確定先查證不瞎猜 `guesses`（預設推薦）、只改需求範圍不亂動其他地方 `scope-creep`、能自動做的別丟回手動 `manual-steps`、修改前確認不改壞舊功能 `breaks-existing`、回覆太長要精簡 `too-long`、全程維持指定語言 `english-drift`、跨多檔先列步驟對焦 `no-plan` → `pains` |
| 3 | 回覆的語言與詳略？ | 繁中精簡、繁中詳細、English concise、English detailed → `language`（`zh-TW`／`en`）與 `verbosity`（`concise`／`detailed`） |
| 4 | agent 可以自己做到哪？ | 每步先問 `cautious`：改檔案、執行指令前先列計畫等你同意；專案內直接做 `balanced`（建議）：下載安裝、改專案以外的才先問；大多放手 `hands-off`：下載安裝也直接做，只有安全底線列的才問 → `autonomy` |

第二輪（選填）：

| # | 問題 | 答案欄位 |
|---|---|---|
| 5 | 要不要用 OmniKit 評估外部新工具？（選「先不要」就不裝 `omnikit-eval`；選「要」若有現成專案請給名稱當考題，新機尚無專案可省略） | 要 → `evaluate_tools: true`（有專案加 `projects.main`）；先不要（預設） → `evaluate_tools: false` |

補充：

- 第 1 題決定給建議時看哪些槽位：只看選的領域、其帶入的能力（瀏覽器、Office 檔等）與基礎模組。
  - `suggested` 為 true 的領域先勾起並講明 `why`（如「專案裡有 package.json」），使用者可改。
  - 領域超過 4 個，AskUserQuestion 放不下時改列編號清單，請使用者回編號或說「照建議」。
  - 選超過 3 個時提醒：選越多建議越多。都不符合時先選最接近的（或都不選），把實際工作寫進 `background`，建好後問要不要照第 5 節加私有領域。
  - `omnikit.private_modules` 一律啟用，講一句「另外有你自己加的：…」即可；`private_skipped` 非空時照實講哪個檔沒載入與原因。
- 第 2 題勾超過 5 項時提醒：重疊語意會自動合併，建議聚焦最常踩雷的 3～5 項遵循率最高。「回覆太長」與「詳細」矛盾，請擇一。
- profile 名稱用 `suggested_profile`（重設時用上次名稱），預覽時確認；限小寫英數與 `-`，不能叫 `default`。專案名稱不可含 `<`、`>`。

## 3. 預覽

把答案寫成 JSON，存到掃描結果的 `omnikit.answers_file`。例如：

```json
{
  "name": "alice",
  "language": "zh-TW",
  "verbosity": "concise",
  "autonomy": "balanced",
  "domains": ["software-dev", "data-science"],
  "pains": ["scope-creep"],
  "background": "產線設備資料蒐集與分析，Python 與 PLC",
  "projects": {"main": "產線監控系統", "frontend": "監控儀表板"},
  "evaluate_tools": true
}
```

`evaluate_tools` 為 false 或新機尚無專案時省略 `projects`（沿用範本情境）；無 `background` 也省略。格式見 `engine/schema/answers.schema.json`。

```
uv run scripts/setup.py profile --answers <answers_file>
```

把預覽裡的 `AGENTS.md` 原樣給使用者看，並說明：

- 這份會跟安全底線（`data/rules/baseline.md`：刪除、對外發送、付款前先確認，不碰金鑰；push 要不要先問，依授權程度寫在 profile）一起生效，底線不能放寬。
- 有 `scenarios.yaml` 的話，評估工具時會用這些情境當考題。
- `domains.yaml` 是第 1 題選的領域；之後想改，重新訪談，或直接改這個檔。
- 預覽最後有「套用時不裝 omnikit-eval」（第 5 題選了先不要）：照實告訴使用者，評估新工具不會有。

問「照這樣建立嗎？」。要改就回到對應的題目，改完重新預覽。

腳本的回應：

- 「答案有問題」：照訊息修正 JSON 再預覽，不要自己改規則檔。
- 「已經存在」：是使用者上次訪談建立的（`previous_answers.name` 相同），問要不要覆蓋，同意才加 `--force`，舊檔會備份成 `.bak`。
- 「手寫的 profile」或「repo 裡已經有 profile」：不能覆蓋，請使用者換一個名稱。
- 「repo 裡有舊版存的同名 profile」：回到第 1 步，問使用者要不要搬到 repo 外。

## 4. 建立並套用

```
uv run scripts/setup.py profile --answers <answers_file> --write --apply
```

（要覆蓋時再加 `--force`。）輸出出現「已套用 profile：…」就完成。接著給使用者一段**新手導覽**（15 行內條列）：

1. **背後已開的護欄**：安全底線（刪除／外發／付款先問、不碰金鑰）、確定性阻擋（Claude／Antigravity）與長對話／推送完交接提醒。
2. **省 Token 三件事（裝完立刻生效）**：① 一個資料夾當一間工作室、一件事開一條對話不跨題；② 收到 180k 預警立刻輸入 `/omnikit-handoff`（Codex 用 `$omnikit-handoff`）或 `/ok 交接` 換新對話；③ 雜務與讀檔交給分派輕模型，別全程開最高檔。
3. **現在就能試的 3 句話**：
   - 「跑一次健康檢查」（對應 `doctor.py`）或「幫這個資料夾建一份 `NOW.md`」；
   - 輸入 `/omnikit-handoff`（Codex 用 `$omnikit-handoff`）或 `/ok 交接`（把進度寫成交接檔換新對話）；
   - 第 5 題選「要」給「幫我評估 <GitHub 連結>」；否則依第 2 題給驗收試法（如「只改 X 其他別動」或打 `/plan`／`/grill-me` 先對焦）。總覽指令：Claude／Antigravity 打 `/ok`，Codex 打 `$ok`。
4. **下一步**：開新對話問「OmniKit 規則版本與 profile 是什麼？」確認生效，再問要不要做 4b 進階設定（多帳號分派、精簡回覆、自動壓縮）。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| `setup.py` 回「答案有問題」 | 照欄位提示修正暫存 JSON 後重跑預覽，禁止手改規則檔 |
| 偵測不到 `uv` | 改用 `%LOCALAPPDATA%\Programs\uv\uv.exe` 或先安裝 `uv` |
| 某 agent 規則「沒有覆蓋」 | 保留使用者手改檔，提示於 repo 根目錄重跑 `install.ps1` |

其他照實補一句（有才講）：

- 第 5 題選「先不要」：輸出會有「不裝 omnikit-eval」，評估工具的 skill 已經拿掉；之後想用，重新訪談選「要」就會裝回來。
- 輸出提到某個 agent 的規則「沒有覆蓋」或「沒有加回去」：那是使用者自己改過的檔案，這次沒動；要接上就在 repo 根目錄重跑 `install.ps1`。
- 使用者問 profile 存在哪、怎麼手動改：存在這台的 `profiles_dir`（`~/.omnikit/profiles/<名稱>/`），在 repo 外，不會被 commit 或上傳；直接改那裡的 `AGENTS.md`，再在 repo 根目錄跑 `uv run engine/scripts/profiles.py` 重新接上（Claude Code 直接讀這份；Codex 與 Antigravity 讀的是接在一起的副本）；換別的 profile 跑 `uv run engine/scripts/profiles.py --set <名稱>`。三家指令對照看 `docs/cli-features.md`；新電腦該裝什麼看 `docs/starter.md`。

## 先不要、不要再提醒

開場破冰或訪談途中使用者不想設定時做。不要每次開對話都問（業界最常被抱怨的做法），所以兩種都要記下來：

- **先不要、之後再說**：

  ```
  uv run scripts/setup.py snooze
  ```

  暫緩 7 天，這段期間開新對話不主動帶設定，到期自動恢復。回報：「好，這週先不提；之後想設定輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 設定`就好，不想再被問就回『不要再提醒』。」
- **不要再提醒、就用預設**：

  ```
  uv run scripts/setup.py skip
  ```

  選定 `default`（下載、安裝前會先問），之後開新對話不再主動帶設定。回報：「好，之後想照你的習慣設定，輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 設定`就好。」

兩個都會重新接上規則，開新對話才生效；這段對話照樣不再提。

## 4b. 套用之後：四項設定

新手導覽最後使用者說要，再逐項問這幾項（說不要就結束，之後隨時可輸入 `/omnikit-setup`、Codex 用 `$omnikit-setup` 或 `/ok 設定`再來）。每一項都是改使用者的設定檔：先講會改哪個檔、改成什麼，同意才改；不要的就跳過。改之前備份原檔。細節與各家的對應見 `docs/cli-features.md`。

1. **帳號池與多模型分派設定（4 到 5 題）**
   - 掃描結果的 `account_pool`（或跑 `uv run scripts/setup.py pool recommend`）已經列出這台偵測到的 T3 實例、多個 `CLAUDE_CONFIG_DIR`／`CODEX_HOME`、環境變數裡有沒有 API 金鑰／雲端專案（只看有沒有，絕不讀值），以及每一項設定的**建議值與原因**。使用者的選擇永遠優先。
   - 只有單一供應商單一帳號、且不想跨家分派：不用寫 `dispatch.md`，只用原生子代理。
   - 一律問一句方案有沒有 Claude Fable 5.2：它是選配類別，有的才在答案檔寫 `opt_in_classes: [claude-fable]`（單帳號也要寫這一行），沒有的不用寫，Fable 的選項自動改走 Opus 備援。
   - 多帳號或想跨供應商派工時，把偵測結果與每格建議呈現給使用者，問 4 到 5 題：
     1. **各實例的方案與用途（`usage_scope`）**：新帳號預設 `manual_only`（只給手動）。要改成 `auto_dispatch` 或 `fallback_only`，先確認 `owner` 是本人（`self`），對照規約表 `data/rules/provider-terms.md` 告知風險，需知情同意者由使用者明確同意後填入 `tos_ack`（agent 不得代填，規約 `forbidden` 一律禁止）。
     2. **思考程度偏好（`thinking_preference`）**：`max_available`（每個模型最高檔）／`balanced`（定案、審查、前置苦工高檔）／`economy`（只有定案與審查高檔）／`custom`。附建議器原因。
     3. **額度用完怎麼辦（`on_exhausted`）**：`prompt_manual_switch`（停下來列各帳號剩餘與重置時間）／`fail_closed`（絕不花付費 API）／`fallback_paid_api`（改走 API 金鑰或 Vertex）。附建議器原因。
     4. **派工可見度（`visibility`）與通知（`notify`）**：`visible`（開在 T3 看得到過程）或 `headless`（agy 無頭模式）；通知選 `hook`（對話第一回合提醒）／`desktop`（Windows 系統通知）／`webhook`（手機推播，網址走環境變數 `OMNIKIT_NOTIFY_WEBHOOK_URL`）／`none`。
     5. **選帳號策略（`account_strategy`，同家多帳號才問）**：`weekly-first`（優先消耗最快重置週額度，搭配 5 分鐘冷卻＋5pp 防震盪）／`least-used`／`sticky`／`priority`。
   - 把答案存成暫存 JSON，跑預覽並給使用者確認：
     ```
     uv run scripts/setup.py pool render --answers <答案.json>
     ```
     同意後加 `--write`（已存在需 `--force`，舊檔先備份成 `dispatch.md.bak`），寫進 repo 外的 `~/.omnikit/profiles/<名稱>/dispatch.md`；再跑 `uv run engine/scripts/profiles.py`、`uv run engine/scripts/dispatch.py show` 確認結果，並依需要照 `omnikit-dispatch` 的 `accounts.py probe-plan` 探測新帳號模型。
2. **回覆要不要精簡？**（第 3 題選精簡的才問）
   - Claude Code：在 `~/.claude/settings.json` 設 `"outputStyle": "Concise"`（先講結果，不寫開場與回顧；工作一樣仔細）。
   - Codex：在 `~/.codex/config.toml` 設 `model_verbosity = "low"`。
3. **要不要設自動壓縮的門檻？**
   - 說明：對話越長，每一回合重送的越多。設門檻會在超過時自動把前面換成摘要，省用量，代價是細節會少一些。
   - Claude Code：在 `~/.claude/settings.json` 設 `"autoCompactWindow": 400000`（維護者這台 7 天紀錄的模擬：最多省約兩成；沒設的話 1M 的模型要到約 967k 才壓縮）。
   - Codex：設定鍵是 `model_auto_compact_token_limit`，該設多少沒有資料，先不設，告訴使用者有這個選項。

4. T3 隱私（選配）：`engine/scripts/t3_privacy.py apply [--yes]`

另外提醒一句（不用改設定）：每個專案的規則檔寫上「做完要跑的檢查指令」，agent 才有辦法自己驗證；需求或驗收標準還沒想清楚時，直接用內建 `/plan`（Antigravity 亦可用 `/grill-me`）先對焦再動手。

## 5. 名冊沒有的領域（私有模組）

使用者的工作不在第 1 題的領域裡，或直接說「幫我加一個領域」時做。不用重新訪談。私有模組存在 repo 外的 `omnikit.modules_dir`（`~/.omnikit/modules/`），只在這台生效，不會被 commit；放進去就啟用，給建議與找候選時會看，公開的看板不會。

1. 請使用者用幾句話講這份工作：平常要交出什麼成果、用到哪些檔案或軟體。不夠具體就追問一次，不要自己編。
2. 草擬一個模組，存成 JSON 放在暫存資料夾（不要放進 repo）：

   ```json
   {
     "id": "events",
     "name": "活動與研討會籌辦",
     "summary": "研討會與工作坊的議程、報名名單與會後整理",
     "requires": ["office-docs"],
     "signals": {"keywords": ["研討會", "議程"]},
     "slots": [
       {"id": "event-agenda", "name": "排議程與聯絡講者",
        "scenarios": ["依講者可以的時段排出兩天的議程表，衝堂的標出來，並草擬給每位講者的確認信。"],
        "search": ["event agenda planning", "calendar scheduling"]}
     ]
   }
   ```

   - 一個槽位是一件要交付的工作，用動作加成果命名，不是工具類別。2 到 6 個；超過就拆成兩個模組。
   - `scenarios` 每個槽位至少一句，寫成可以實測的任務：給什麼、要交出什麼、怎樣算對。寫一句文字就好，編號由腳本給。
   - `search` 是找候選用的關鍵字，會送到 GitHub、官方 MCP Registry 與 skills.sh：用通用的英文說法（工具的類別、檔案格式、動作），**不要寫單位、客戶、專案或人的名稱**。
   - `requires` 只能填能力模組的 `id`（repo 的 `data/modules/capability/`），用得到才填。
   - `id` 用小寫英數與 `-`，不能跟名冊已經有的模組或槽位重複。任職單位專屬的內容可以寫在 `name`、`summary`、`scenarios`（這些不會送出去）。
   - 不要寫 `answers`：還沒有人實測過，答案就是還不知道。
3. 預覽，把輸出的模組內容給使用者看，問「照這樣加嗎？」：

   ```
   uv run scripts/setup.py module --draft <草稿檔>
   ```

   - 「草稿有問題」：照訊息修正 JSON 再預覽。
   - 「已經存在」：是這台之前加的同名模組。問使用者要不要覆蓋，同意才在下一步加 `--force`，舊檔會備份成 `.bak`。
4. 同意後寫入：

   ```
   uv run scripts/setup.py module --draft <草稿檔> --write
   ```

   輸出「已經啟用」就完成。告訴使用者：
   - 這些槽位還沒有答案；要找工具時，貼候選的 GitHub 連結說「幫我評估」（`omnikit-eval`）。
   - 想改就直接改那個檔，想停用就刪掉它（檔案位置在輸出裡）；不要替使用者刪。
   - 覺得別人也用得到，可以把檔案放進 repo 的 `data/modules/` 提成公版；提之前把單位專屬的內容拿掉。

想看這台有哪些私有模組、哪個沒載入：`uv run scripts/setup.py module --list`。
