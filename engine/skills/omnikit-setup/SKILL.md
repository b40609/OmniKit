---
name: omnikit-setup
description: 設定精靈：先在本機自動盤點，給一頁建議配置，你點頭才套用。
disable-model-invocation: true
---

# OmniKit 設定（自動盤點 → 建議配置 → 點頭才套用）

目標：依這台電腦與使用者的使用習慣產生他自己的 profile，接上這台的 agent（Claude Code、Codex、Antigravity）。profile 存在 repo 外的 `~/.omnikit/profiles/<名稱>/`（掃描結果的 `omnikit.profiles_dir`），不會被 commit。下面的指令路徑都相對於這個 skill 的資料夾；`uv` 不在 PATH 時用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

這次的參數：$ARGUMENTS（是 `盤點`、`scan` 或 `重新盤點` 時只做第 1、2 步，重新盤點並列出建議配置；使用者點頭要套用才做第 3 步）

原則：

- **先推論、少發問**：先跑本機盤點，把推得出來的直接寫成建議、每行附依據；使用者只要回「照建議」或「改第 N 行」。只問推不出來的事，每題附建議選項（第一個是建議）。沒有對話紀錄的新電腦直接給精簡開箱預設，0 題。
- **點頭才套用**：盤點與建議都不改任何設定；寫入前一定先給預覽，使用者同意才寫。
- 盤點只在本機統計：不上傳、不呼叫模型、不連網、不開金鑰與登入憑證檔，只輸出計數與名稱；你只讀統計與建議頁，不讀對話原文。
- 規則檔與情境檔一律由 `setup.py` 產生（背後同步 `~/.omnikit/kit.yaml`），不要自己寫 profile 資料夾裡的檔，也不要在 repo 的 `data/profiles/` 建檔。
- 想用瀏覽器勾選的，隨時可開本機控制面板：`uv run ~/.omnikit/current/scripts/cockpit.py open`（或 `/ok 面板`）。
- 自動盤點目前標「實驗中」：README 與功能清單不列，過 Q21 三關才改標穩定。

## 1. 盤點（自動，不提問）

先用一行告知（是告知不是提問，不用等回覆）：「接下來在本機統計這台的 agent 設定與近 60 天對話的統計：只在本機、不上傳、不呼叫模型、不開金鑰檔；不想掃對話紀錄就說一聲。」接著直接跑：

```
uv run scripts/setup.py autoscan scan
uv run scripts/setup.py autoscan report
uv run scripts/setup.py scan --project <使用者現在的專案資料夾>
```

- 使用者說不要掃對話紀錄，第一行加 `--no-history`。統計寫在 `~/.omnikit/autoscan/scan.json`，也是開場比對的基準：之後帳號或模型設定變了，開對話時會多一行提示請他跑 `/ok 盤點`（`OMNIKIT_AUTOSCAN_CHECK=off` 可關）。
- 第二行印出一頁「建議配置」：`## 建議` 表每行有編號與依據；`問題：N 題` 是推不出來、要問的事。
- 第三行是 profile 用的掃描（`--project` 只看檔名預選領域，沒開專案就不加）。看這幾項：
  - 裝了、但不在 `omnikit.connected_agents` 的 agent（OmniKit 只接 `omnikit_supported` 三家）：提醒在 repo 根目錄重跑 `install.ps1`。
  - `omnikit.previous_answers` 不是 null：上次的答案，下面各行的建議先沿用它，盤點結果不同才在依據註明。
  - `omnikit.legacy_profiles` 不是空的：舊版存在 repo 的 `data/profiles/<名稱>/`。先說明新版改存 `profiles_dir`、不會被 commit，問「要搬過去嗎？搬好、確認內容一樣後會刪掉 repo 裡的舊檔」；同意才跑 `uv run scripts/setup.py migrate --yes` 並照實回報，不同意就不搬（重新設定時不能沿用同名）。

## 2. 建議配置與預覽（一次確認）

把建議頁的 `## 建議` 表原樣列出，用接續的編號補上 profile 要的幾行（每行附依據）：

| 行 | 建議 | 依據 |
|---|---|---|
| 領域 `domains` | `omnikit.domains` 裡 `suggested` 為 true 的（講 `name`）；都沒有就 `software-dev` | 該領域的 `why`；都沒有寫「沒有專案檔可判斷，三家都以寫程式為主」 |
| 習慣 `pains` | `anti-fake-done`、`no-verification`、`guesses` | 預設推薦 |
| 名稱 `name` | `suggested_profile`（重設用上次名稱） | git 名字或登入名 |
| 評估工具 `evaluate_tools` | 先不要（false） | 精簡開箱的 5 個 skill 不含評估（Q23） |

**先問推不出來的，再寫答案**：建議頁 `問題` 段的題目，加上 `suggested_profile` 是 null 時的名稱，一起問完（Claude Code 用 AskUserQuestion，一次最多 4 題；Codex 列編號題）。選項照建議頁，第一個是建議。`問題：0 題` 且有建議名稱就不問。

語言、詳略與自主程度照建議頁那幾行或剛才的回答（`language` 只收 `zh-TW`／`en`；`verbosity`：`concise`／`detailed`；`autonomy`）。寫成答案 JSON 存到 `omnikit.answers_file`（格式見 `engine/schema/answers.schema.json`；`evaluate_tools` 為 false 時省略 `projects`），先跑預覽：

```
uv run scripts/setup.py profile --answers <answers_file>
```

一次給使用者看：建議表、預覽的 `AGENTS.md`、預覽最後的提醒（例如「套用時不裝 omnikit-eval」），說明這份會跟安全底線（`data/rules/baseline.md`）一起生效、底線不能放寬，然後問：「回『照建議』就建立並套用，或說『改第 N 行』。」

- **改第 N 行**：照下面的選項改答案 JSON，重跑預覽再問一次。
  - 領域：`omnikit.domains` 的 `id`（可複選；超過 3 個提醒建議會變多；都不符合就選最接近的，把實際工作寫進 `background`，建好後可加私有領域）。`omnikit.private_modules` 一律啟用；`private_skipped` 非空要照實講哪個檔沒載入與原因。
  - 習慣（不限數量）：`anti-fake-done` 防假完工、`no-verification` 附真實測試輸出、`guesses` 先查證、`scope-creep` 只改需求範圍、`manual-steps` 能自動做別丟回手動、`breaks-existing` 不改壞舊功能、`too-long` 回覆精簡、`english-drift` 維持指定語言、`no-plan` 跨多檔先列步驟。超過 5 項提醒聚焦 3～5 項；`too-long` 與 `detailed` 矛盾要擇一。
  - 自主程度：`cautious` 改檔案、執行指令前先問；`balanced` 下載安裝、改專案以外的才先問；`hands-off` 只有安全底線列的才問。
  - 評估工具：要 → `evaluate_tools: true`，有專案就加 `projects.main`。名稱限小寫英數與 `-`、不能叫 `default`；專案名稱不可含 `<`、`>`。
- **建議頁裡不屬於 profile 的行**（修正 T3 預設模型、派工、手機網頁、常駐規則瘦身、本機模型等）是待辦建議，「照建議」不會自動改：逐項講要改哪個檔、改成什麼，同意才做；派工走進階設定第 1 項，常駐瘦身走 `/ok 瘦身`。OmniKit 自己的 skill 目前全部接上（只有 omnikit-eval 看 `evaluate_tools`），「只開 5 個」還沒有開關，手機網頁、派工那兩行先當使用說明。

腳本的回應：「答案有問題」照訊息修 JSON 再預覽，不要自己改規則檔；「已經存在」且是上次建立的（`previous_answers.name` 相同）問要不要覆蓋，同意才加 `--force`（舊檔備份成 `.bak`）；「手寫的 profile」或「repo 裡已經有 profile」不能覆蓋，請換名稱；「repo 裡有舊版存的同名 profile」回第 1 步問要不要搬。

## 3. 建立並套用（使用者回「照建議」或同意預覽後）

```
uv run scripts/setup.py profile --answers <answers_file> --write --apply
```

（要覆蓋時再加 `--force`。）輸出出現「已套用 profile：…」就完成。接著給**新手導覽**（15 行內）：

1. **背後已開的護欄**：安全底線（刪除／外發／付款先問、不碰金鑰）、確定性阻擋（Claude／Antigravity）與長對話／推送完交接提醒。
2. **省 Token 三件事**：① 一個資料夾當一間工作室、一件事開一條對話；② 收到 180k 預警就輸入 `/omnikit-handoff`（Codex 用 `$omnikit-handoff`）或 `/ok 交接`；③ 雜務與讀檔交給分派輕模型。
3. **現在就能試的 3 句話**：「跑一次健康檢查」或「幫這個資料夾建一份 `NOW.md`」；`/ok 交接`；評估工具選了要就試「幫我評估 <GitHub 連結>」，否則依習慣那行給驗收試法（如「只改 X 其他別動」或先 `/plan` 對焦）。總覽：Claude／Antigravity 打 `/ok`，Codex 打 `$ok`。
4. **下一步**：開新對話問「OmniKit 規則版本與 profile 是什麼？」確認生效；帳號或模型換了之後打 `/ok 盤點` 重新產生建議；再問要不要做進階設定。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| `setup.py` 回「答案有問題」 | 照欄位提示修正暫存 JSON 後重跑預覽，禁止手改規則檔 |
| `autoscan scan` 失敗或讀不到統計 | 照實回報錯誤，改加 `--no-history` 重跑一次；還是失敗就退回下面各行的預設建議，照常預覽 |
| 偵測不到 `uv` | 改用 `%LOCALAPPDATA%\Programs\uv\uv.exe` 或先安裝 `uv` |
| 某 agent 規則「沒有覆蓋」 | 保留使用者手改檔，提示於 repo 根目錄重跑 `install.ps1` |

（手動編輯 profile、補裝 `omnikit-eval` 與其他細節見 [references/advanced.md](references/advanced.md)。）

## 先不要、不要再提醒

使用者不想設定時做；不要每次開對話都問，兩種都要記下來：

- **先不要、之後再說**：跑 `uv run scripts/setup.py snooze`（暫緩 7 天，到期自動恢復）。回報：「好，這週先不提；之後想設定輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 設定`，不想再被問就回『不要再提醒』。」
- **不要再提醒、就用預設**：跑 `uv run scripts/setup.py skip`（選定 `default`，下載、安裝前會先問）。回報：「好，之後想照你的習慣設定，輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 設定`就好。」

兩個都會重新接上規則，開新對話才生效；這段對話照樣不再提。

## 進階設定（4b）與新增私有模組（5）

只在新手導覽後使用者要進階設定，或說「幫我加一個領域」時，讀 [references/advanced.md](references/advanced.md)：

- **4b**：多帳號池與模型分派（`uv run scripts/setup.py pool recommend`／`pool render --answers <json> [--write]`）、精簡回覆、自動壓縮門檻、T3 隱私。
- **5**：私有領域模組（`uv run scripts/setup.py module --draft <草稿檔> [--write]`、`--list`），只存在 repo 外 `~/.omnikit/modules/`。
