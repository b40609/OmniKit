# OmniKit 進階設定與私有模組手冊

本檔為 `omnikit-setup` 的延伸細則（原 `SKILL.md` 第 4b 節、第 5 節與補註外移），僅於使用者於新手導覽後選擇進入進階設定，或需要新增私有領域模組時讀取。

## 常見補充說明（有才講）

- 評估工具那行選「先不要」：輸出會有「不裝 omnikit-eval」，評估工具的 skill 已經拿掉；之後想用，重跑 `/omnikit-setup` 把那行改成「要」就會裝回來。
- 輸出提到某個 agent 的規則「沒有覆蓋」或「沒有加回去」：那是使用者自己改過的檔案，這次沒動；要接上就在 repo 根目錄重跑 `install.ps1`。
- 使用者問 profile 存在哪、怎麼手動改：存在這台的 `profiles_dir`（`~/.omnikit/profiles/<名稱>/`），在 repo 外，不會被 commit 或上傳；直接改那裡的 `AGENTS.md`，再在 repo 根目錄跑 `uv run engine/scripts/profiles.py` 重新接上（Claude Code 直接讀這份；Codex 與 Antigravity 讀的是接在一起的副本）；換別的 profile 跑 `uv run engine/scripts/profiles.py --set <名稱>`。三家指令對照看 `docs/cli-features.md`；新電腦該裝什麼看 `docs/starter.md`。

## 4b. 套用之後：四項進階設定

新手導覽最後使用者說要，再逐項問這幾項（說不要就結束，之後用 `/omnikit-setup`、Codex 用 `$omnikit-setup` 或 `/ok 設定` 可以再來）。每一項都是改使用者的設定檔：先講會改哪個檔、改成什麼，同意才改；不要的就跳過。改之前備份原檔。細節與各家的對應見 `docs/cli-features.md`。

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
2. **回覆要不要精簡？**（語言那行選精簡的才問）
   - Claude Code：在 `~/.claude/settings.json` 設 `"outputStyle": "Concise"`（先講結果，不寫開場與回顧；工作一樣仔細）。
   - Codex：在 `~/.codex/config.toml` 設 `model_verbosity = "low"`。
3. **要不要設自動壓縮的門檻？**
   - 說明：對話越長，每一回合重送的越多。設門檻會在超過時自動把前面換成摘要，省用量，代價是細節會少一些。
   - Claude Code：在 `~/.claude/settings.json` 設 `"autoCompactWindow": 400000`（維護者這台 7 天紀錄的模擬：最多省約兩成；沒設的話 1M 的模型要到約 967k 才壓縮）。
   - Codex：設定鍵是 `model_auto_compact_token_limit`，該設多少沒有資料，先不設，告訴使用者有這個選項。
4. **T3 隱私（選配）**：`engine/scripts/t3_privacy.py apply [--yes]`

另外提醒一句（不用改設定）：每個專案的規則檔寫上「做完要跑的檢查指令」，agent 才有辦法自己驗證；需求或驗收標準還沒想清楚時，直接用內建 `/plan`（Antigravity 亦可用 `/grill-me`）先對焦再動手。

## 5. 名冊沒有的領域（私有模組）

使用者的工作不在領域那行的選項裡，或直接說「幫我加一個領域」時做。不用重新設定。私有模組存在 repo 外的 `omnikit.modules_dir`（`~/.omnikit/modules/`），只在這台生效，不會被 commit；放進去就啟用，給建議與找候選時會看，公開的看板不會。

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
