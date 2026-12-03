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

（手動編輯 profile 位置、未安裝 `omnikit-eval` 補裝與其他細節說明見 [references/advanced.md](references/advanced.md)。）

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

## 4b. 進階設定與 5. 新增私有模組（按需展開）

下列兩項細節已外移至 [references/advanced.md](references/advanced.md)，僅於使用者於新手導覽後選擇進階設定，或說「幫我加一個領域」時再讀：

- **4b 四項進階設定**：多帳號池與模型分派（`uv run scripts/setup.py pool recommend`／`pool render --answers <json> [--write]`）、精簡回覆設定、自動壓縮門檻與 T3 隱私設定。
- **5 私有領域模組**：新增本機專屬模組（`uv run scripts/setup.py module --draft <草稿檔> [--write]`、`--list`），僅存於 repo 外 `~/.omnikit/modules/`。
