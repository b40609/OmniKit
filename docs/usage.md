# 使用指南

[← 回到首頁](../README.md) · [安裝說明](install.md) · [子任務分派](dispatch.md) · [運作方式](architecture.md) · [維護名冊](maintainer.md)

- [裝好之後會有什麼](#裝好之後會有什麼)
- [確認接上了](#確認接上了)
- [安裝前後差在哪](#安裝前後差在哪)
- [建立自己的 profile](#建立自己的-profile)
- [日常使用](#日常使用)：換 profile、簡短指令、評估新工具、診斷與小提示
- [常見問題](#常見問題)

## 每週比對工具建議

在原始碼根目錄執行 `uv run engine/scripts/tool_check.py`。可用 `--agent claude`、`--agent codex` 或 `--agent antigravity` 指定助手，用 `--slot browser`、`--slot code-understanding` 或 `--slot web-sources` 限定用途。省略助手會列出三家的建議，不代表三家都已安裝。

「用途」列出有本機評測文件的建議，標明測過的條件。指定用途卻缺證據時會顯示「暫不判斷」。「同名」列出工具卡的狀態和理由，名冊預設本身不代表實測勝出。退役也不會觸發移除。

預設檢查三家標準使用者目錄中含 SKILL.md 的第一層 Skill 資料夾，不讀其內容。加 `--include-mcp` 才會逐位元組掃過設定檔，擷取 JSON 頂層 `mcpServers` 的直屬鍵名，或 Codex 的 `[mcp_servers.名稱]` 表頭。掃描會經過設定值的位元組，但跳過值，不組成命令或憑證字串，也不把完整設定交給 JSON 或 TOML 解析器。這不是完整的設定語法檢查。行內表格、點號賦值、額外帳號、專案設定、外掛與 manifest 參照不在範圍內。略過連結與超過 2 MB 的設定檔。

同一個 Skill 在兩個目錄出現，會列兩筆「待核對」，可能只對到一張工具卡。MCP 別名也各自列出，命令欄位位置供核對，未確認欄位是否存在。第 2 版 JSON 的 `counts` 是逐筆數量，`observations` 保留各筆同名位置，`coverage.matched` 是不同工具卡數。未辨識項目只計數。名冊判定不代表已確認本機來源、版本、啟用狀態或授權。

若想下週比對，可在 PowerShell 把本次 JSON 留在私人目錄。檔案包含比對到的公開工具代號、建議與數量，請勿公開。以下由 PowerShell 儲存，已存在的檔案不會覆寫。

```powershell
$report = uv run engine/scripts/tool_check.py --agent codex --json
if ($LASTEXITCODE -eq 0) { $report | Out-File "$HOME/omnikit-week1.json" -Encoding utf8 -NoClobber }
```

下週可在含新版名冊的原始碼目錄執行，保持相同的助手、用途和 MCP 選項。舊版快照缺少來源資訊，請用新版另存第一份。比對會列出名冊版本、盤點數量、同名來源和建議變化。名冊版本來自用途與工具卡內容的摘要，與軟體版本分開。來源變化依據標準位置、鍵名及檔案識別碼、大小和修改時間的摘要。修改同檔的其他設定也可能提示變化。若中繼資料完全相同，無法辨識原地替換的命令。未再出現也可能是目錄無法讀取。

```powershell
Get-Content "$HOME/omnikit-week1.json" -Raw -Encoding utf8 | uv run engine/scripts/tool_check.py --agent codex --compare
```

這是兩次本機快照的比較。健檢不下載新版名冊、不建立排程、不送出資料，也不修改使用者設定。uv 本身可能下載 Python 或相依套件並寫入快取。

## 裝好之後會有什麼

**真人只要記這 4 個入口**（Claude Code、Antigravity 打 `/`，Codex 把 `/` 換成 `$`）：

| 你想做的 | 在對話輸入 |
|---|---|
| 不知道用哪個、看全部功能 | `/omnikit`（簡寫 `/ok`，兩個是同一個選單） |
| 卡關或大題目，想做到業界頂尖 | `/ambitious <題目>`（`/ambitious audit [範圍]` 四維度體檢、`/ambitious sweep <目錄>` 瘦身） |
| 做完了，先真機驗收再說完工 | `/ok 驗收` |
| 對話太長要換新對話，或接手別人的進度 | `/ok 交接` |

**背景自動、不用打指令**：安全底線、護欄 hook（擋讀 `.env`、`--no-verify` 等繞過捷徑）、完工宣稱檢查、開新對話提醒、跨對話記憶熱頭，以及你說「驗收」「調研」「派子任務」「做不到」「評估這個工具」「改手機版」時自動觸發的 6 個 skill。手動入口只在你打指令時才動，平常不佔開場 Context。

安裝完成後可按需開啟**本機網頁控制台**（獨立控制台預設在 `http://127.0.0.1:3780/`，收斂為環境設定、健康診斷、記憶瀏覽三個分頁，預設不常駐、不開機自啟；若搭配 DeskCat，整合指揮台入口在 `http://127.0.0.1:8765/cockpit.html`），同時為你電腦上的 Agent 接上 ~5 KB 精實安全底線與跨三家兩級確定性護欄、13 個內建 skill（6 個高頻／護欄自動觸發 skill：`omnikit-verify`、`omnikit-dispatch`、`omnikit-research`、`omnikit-capabilities`、`omnikit-eval`、`omnikit-mobile-web`，加上 7 個零常駐描述的純手動斜線入口：`/omnikit` 與 `/ok`（同一個總選單）、`/ambitious`、`/omnikit-handoff`、`/omnikit-setup`、`/omnikit-mem`、`/omnikit-watch`），以及免金鑰精選工作台套件。**已經開著的對話不會重讀規則，新開的對話立即生效。**

- **個人化與工作台管理**：在對話輸入 `/ok 設定` 建立個人 profile，或用 `uv run engine/scripts/kit.py` 調整精選工具開關（設定寫入單一事實來源 `~/.omnikit/kit.yaml` 並同步到已安裝的 Agent）；安裝即自動初始化免建 GitHub 帳號的本機 `NOW.md` 狀態板。
- **對話內指令**：隨時可在對話輸入 `/ok 面板`（或在任意目錄執行 `uv run ~/.omnikit/current/scripts/cockpit.py open`）按需打開本機控制台；功能做完準備收尾前，輸入 `/ok 驗收` 執行防假完工真機與真瀏覽器檢查。

設定完開新的對話試試看：

```text
/ok 面板
/ok 驗收
OmniKit 規則版本與 profile 是什麼？
/omnikit-handoff
用瀏覽器打開 http://localhost:3000，看 console 有沒有錯誤
```

需求還沒想清楚想先對焦，直接用內建 `/plan`（Antigravity 亦可用 `/grill-me`），三家內建指令對照見 [cli-features.md](cli-features.md)。

## 確認接上了

| 檢查 | Claude Code | Codex | Antigravity |
|---|---|---|---|
| 規則 | 問「OmniKit 規則版本與 profile 是什麼？」，版本跟 `data/rules/baseline.md` 開頭的「規則版本」一樣，profile 是你選的 | 同左 | 同左 |
| skill | 輸入 `/omnikit`（或 `/ok`）會列出 OmniKit 主選單；只打 `/omnikit` 先不按 Enter，自動完成清單也會列出 `omnikit-setup`、`omnikit-handoff` 等（訪談選了不評估新工具的，沒有 `omnikit-eval`） | 輸入 `$omnikit` 或 `$ok`，或用 `/skills` 列出來 | 輸入 `/omnikit` 或 `/ok` 會列出主選單；問「你可用的 skill 有哪些？」會列出這幾個 |
| MCP | 終端機跑 `uv run engine/scripts/doctor.py`（或 `claude plugin list` 確認 `omnikit@omnikit-local` 已啟用） | 終端機跑 `codex mcp list`，`chrome_devtools` 是 enabled | 終端機跑 `agy mcp list`，`chrome_devtools` 是 enabled |

終端機跑 `uv run engine/scripts/sync.py status`，可以看到這台接上了哪些 agent 與無帳本對帳狀態。

逐項檢查跑 `uv run engine/scripts/doctor.py`：規則區塊、skills、MCP、權限規則與 hook 都還在、跟寫入時一樣，這台每個 agent 設定目錄（多帳號、T3 Code 的實例）都接上了，並對護欄 hook 做三方言端到端自測；查不到的標「未知」，不算通過。加 `--preflight` 一併跑安裝前檢查。

## 安裝前後差在哪

| 項目 | 會有什麼不同 | 三個 agent 的差別 |
|---|---|---|
| 規則（`data/rules/baseline.md` + `data/rules/dispatch.md` + profile 的 `AGENTS.md`） | 安全底線與分派原則所有人都一樣；回覆用什麼語言、寫多詳細、哪些事可以直接做，照你選的 profile。`default` 是繁體中文、下載安裝前先問。完整分派政策在 `dispatch-policy.md`、個人帳號對應在 `dispatch.md`、行動端前端底線在 `omnikit-mobile-web` skill，都不常駐載入，需要時才讀 | Claude Code 直接 import 來源檔，改完開新 session 就生效；Codex 讀合併後的 `~/.codex/AGENTS.md` 受管區塊（<= 32 KiB）；Antigravity 拆成 `~/.gemini/AGENTS.md`（共用層）與 `~/.gemini/GEMINI.md`（個人層），單檔限制 <= 24,000 bytes 避免靜默截斷。改了 profile 跑 `uv run engine/scripts/profiles.py` 重新接上（開發模式 `-Dev` 下 commit 時由 git hook 自動同步） |
| `omnikit`／`ok` 總入口（純手動，0 B 常駐） | 同一個總選單的兩個名字：不知用哪個就打 `/omnikit`（簡寫 `/ok`；Codex 打 `$omnikit` 或 `$ok`），後面可直接講白話或選 1 到 12 號主選單。選單只寫在 `ok` 一份，`omnikit` 轉發過去，不會兩份漂移 | Claude Code 與 Antigravity 輸入 `/omnikit` 或 `/ok`（如 `/ok 交接`），Codex 輸入 `$omnikit` 或 `$ok` |
| `ambitious` skill（純手動，0 B 常駐） | 挖深做精、不堆肥（Felix Rieseberg 的 Deeper, not bigger）：從速度、高度、廣度、深度調研，先給首選、證據和驗證方式。只有明確要求時才查私人收藏；`sweep` 安全瘦身；`audit` 照 Speed／Altitude／Depth／Range 四維度唯讀體檢，每條發現附 `file:line`、P0／P1／P2 與可執行的證偽判準 | Claude Code 與 Antigravity 輸入 `/ambitious`、`/ok 破局`、`/ok 體檢`、`/ok 瘦身`，Codex 輸入 `$ambitious` 或 `$ok 破局` |
| `omnikit-setup` skill（純手動，0 B 常駐） | 建立或重新設定個人 profile 並接上三家 agent（掃描環境、最多 5 題訪談、預覽確認後套用）。見[建立自己的 profile](#建立自己的-profile) | 純手動斜線入口（零開局描述開銷）：Claude Code／Antigravity 輸入 `/omnikit-setup` 或 `/ok 設定`，Codex 輸入 `$omnikit-setup` 或 `$ok 設定`（亦可用 `/ok 面板` 瀏覽器設定） |
| `omnikit-handoff` skill（純手動，0 B 常駐） | 把做到一半的工作 commit、push，寫一份交接檔到狀態 repo，再開新對話接手；並維護專案 `NOW.md` 狀態板與 CI 確定性打勾 | 純手動斜線入口（零開局描述開銷）：Claude Code／Antigravity 輸入 `/omnikit-handoff` 或 `/ok 交接`，Codex 輸入 `$omnikit-handoff` 或 `$ok 交接` |
| `omnikit-dispatch` skill | 派子任務、開子對話時照分派政策選模型與思考程度，收完結果後記一行委派紀錄（存在這台，不上傳）；也能看 Sonnet 試行、GPT 影子試行與降檔閘的比較，以及本週 Claude／Codex 用量。見[子任務分派](dispatch.md) | 三邊說「委派紀錄」「分派統計」都會觸發；要手動叫，Claude Code 輸入 `/omnikit-dispatch` 或 `/ok 分派`，Codex 輸入 `$omnikit-dispatch` 或 `$ok 分派`。本週用量的快照只有 Claude Code 的狀態列存得到 |
| `omnikit-research` skill | 說「先查業界做法」「找同類工具」「比較方案」，agent 每個管道都查（網頁中英文、GitHub topic 與星數、fork 與競品、skill／MCP 目錄、Hacker News、Product Hunt），關鍵字從結果擴展，連續 3 組沒有新名字才停（長尾題目改看 ★1,000 以上的名字，標「長尾未飽和」；12 組還沒停先回報）；報告附查了哪些管道與關鍵字、第幾組停、哪裡查不到，星數與授權用 `gh api` 實測並寫日期。安全底線有一行要求調研照這個 skill 做 | 三邊說「找同類工具」「調研」都會觸發；要手動叫，Claude Code 輸入 `/omnikit-research` 或 `/ok 調研`，Codex 輸入 `$omnikit-research` 或 `$ok 調研`。GitHub 的管道要先 `gh auth login` |
| `omnikit-capabilities` skill | agent 要說「做不到」「沒有工具」「請你手動做」之前，先清點這台能用的 CLI（標出 Git Bash 找不到、只有 PowerShell 找得到的，例如只有 `t3.cmd` 的 T3）、各 agent 登記的 MCP server、本機 MCP 端點（開著沒、要不要登入、哪個 agent 還沒接），列出最省事的做法，再對照 `--help` 與最新官方文件。只看檔案、PATH 與本機連線，不印金鑰。安全底線的「說做不到之前」要求先照這個 skill 查完 | 三邊要說做不到、或使用者問「你能不能…」「有沒有辦法派給…」時觸發；要手動叫，Claude Code 輸入 `/omnikit-capabilities`，Codex 輸入 `$omnikit-capabilities`。也能直接跑 `uv run engine/scripts/capabilities.py` |
| `omnikit-eval` skill | 貼 GitHub 連結說「幫我評估」，agent 會查 GitHub 現況、對照槽位情境，寫成 `data/tools/` 裡的工具卡；「每週彙整」供維護名冊時整理評估漏斗用 | 三邊說「幫我評估」都會觸發；要手動叫，Claude Code 輸入 `/omnikit-eval` 或 `/ok 評估`，Codex 輸入 `$omnikit-eval` 或 `$ok 評估`。三邊皆透過無複製參照指向 `~/.omnikit/current/engine/skills`（開發模式 `-Dev` commit 時由 git hook 自動更新，標準安裝重跑 `install.ps1`） |
| `chrome_devtools` MCP | agent 能自己開瀏覽器：開網頁、截圖、看 console 與網路請求。每次用暫時的瀏覽器設定檔，碰不到你的登入狀態 | Claude Code 由薄 plugin 掛載並可加進免問清單，Codex 可設自動核准（統一由本人同意或控制面板開關決定），Antigravity 由薄 plugin 掛載並照它自己的權限設定 |
| 護欄與提醒 hooks | 包含確定性護欄（`harness_hooks.py`，兩級：讀金鑰檔、繞過 git hook、測試假綠燈直接擋；安全底線「先確認才做」的 9 類破壞性指令（刪檔、清空目錄、`git reset --hard`、`git push -f`、`git clean -f`、資料庫 DROP／TRUNCATE／改 schema、強制刪分支）在 Claude Code 跳原生確認框、在 Codex 與 Antigravity 擋下要求先問，使用者同意後指令尾端加 `# omnikit:user-confirmed` 重送；node_modules、__pycache__ 這類快取與暫存目錄的清理不擋（`dist`、`build` 可能放手寫腳本，照樣要點頭）；設 `OMNIKIT_DESTRUCTIVE_GUARD=off` 可只關第二級。hook 是煞車，不是沙箱）、開新對話提醒（`session_nudge.py`，含每日最多一則用法小提示）、說做不到查證（`claim_check.py`，未附查證擋回一次；設 `OMNIKIT_CLAIM_CHECK=off` 可暫關）、完工宣稱檢查（`done_check.py`，【完成待收尾】或寫 `.done` 時檢查完工回執、證據檔與 git 是否已 push；預設只記錄到 `tripwire-hits.jsonl`，設 `OMNIKIT_DONE_CHECK=block` 才擋、`off` 關掉）、設定目錄檢查（`home_watch.py`）與 T3 MCP 斷線防護（`t3_watch.py`） | Claude Code 透過本地薄 plugin `omnikit@omnikit-local` 掛載（所有 Claude 設定目錄皆接）；Codex 接開新對話提醒、說做不到查證、完工宣稱檢查、T3 MCP 斷線防護、防壓縮失真錨點與確定性護欄（PreToolUse，matcher 只收 `Bash` 與 `apply_patch`），寫進 `config.toml`（需在 `/hooks` 信任才會跑）；Antigravity 於薄 plugin `config/plugins/omnikit/hooks.json` 掛載確定性護欄與完工宣稱檢查 |
| git hooks（僅開發模式 `-Dev`） | 只作用在 OmniKit repo：commit 前掃金鑰、驗證名冊；commit 或 pull 動到規則、profile、MCP、權限時自動同步。標準安裝不設 | 跟 agent 無關 |

## 建立自己的 profile

還沒選過 profile 的電腦，開新對話時 agent 會主動引導；之後想重新設定，在新的 session 輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 面板`。`omnikit-setup` 會：

1. **掃描**：列出這台裝了哪些 agent、目前的規則、skills 與 MCP（只看名稱與版本，不讀金鑰）；另外依你現在的專案資料夾裡的檔名（只看檔名），預選第 1 題的領域。
2. **訪談**：最多 5 題，大多是選擇題：做哪幾種工作（領域，可複選）、最想改善的習慣、回覆的語言與詳略、agent 可以自己做到哪、要不要評估新工具（選要時補問主要專案）。
3. **預覽**：先給你看產生的規則，同意才寫入。
4. **建立並套用**：寫進 repo 外的 `~/.omnikit/profiles/<名稱>/`，接上這台接好的 agent，開新 session 生效；接著給一段新手導覽（背後已經在做的事、依你的答案挑的 3 句可以馬上試的話）。

| 你選的 | 規則裡寫成 |
|---|---|
| 做哪幾種工作（領域） | 不寫進規則，存成 `domains.yaml`，記錄你選的領域、它們帶入的能力（例如軟體開發會帶入瀏覽器），以及每個人都有的基礎模組。之後想改，重新訪談或直接改這個檔；刪掉這個檔就是不限領域 |
| agent 可以自己做到哪 | 每步先問：改檔案、執行指令前先列計畫等你同意。專案內直接做（建議）：下載安裝、改專案以外的才先問。大多放手：下載安裝也直接做 |
| 最想改善的習慣 | 例如「常改太多」變成「只改需求相關的地方，其他想改的先列出來問你」 |
| 要評估新工具 | 情境範本裡的 `<你的專案>` 換成你的專案，評估工具時拿來當考題 |
| 不評估新工具 | 不裝 `omnikit-eval`（評估工具與維護者的每週彙整都在這個 skill 裡）；已經裝了的會拿掉。之後改主意，重新訪談選「要」就會裝回來 |

規則檔與情境檔都由 `engine/scripts/profile_new.py` 依固定範本產生、驗證，agent 只負責問問題；寫入後可以直接改，改完跑 `uv run engine/scripts/profiles.py` 重新接上。重新訪談時會帶入上次的答案，舊檔先備份成 `.bak`；手寫的 profile 與 repo 裡已經有的名稱不會被覆蓋。安全底線不能從 profile 放寬。

profile 存在 repo 外的 `~/.omnikit/profiles/<名稱>/`（`AGENTS.md`、`scenarios.yaml`、`domains.yaml`，以及下次訪談預填用的 `answers.json`），不會被 commit、push 或上傳，在 repo 裡跑 `git status` 也看不到。舊版存在 repo 裡（`data/profiles/<名稱>/`）的，重跑 `install.ps1` 或執行 `/omnikit-setup`（Codex 用 `$omnikit-setup`）時會問你要不要搬過去；搬好、確認內容一樣才刪 repo 裡的舊檔，不同意就不動。

子任務要派給別的模型或帳號，另外在同一個資料夾放 `dispatch.md`，見[子任務分派](dispatch.md#設定自己的帳號對應)。

## 日常使用

### 換 profile

```powershell
uv run engine/scripts/profiles.py --show          # 這台現在用哪個
uv run engine/scripts/profiles.py --set <名稱>    # 換成這個 profile，接上的 agent 一起換
uv run engine/scripts/profiles.py --migrate       # 舊版存在 repo 裡的 profile 搬到 repo 外（先問你）
```

找 profile 時先找 repo 外的 `~/.omnikit/profiles/<名稱>`，再找 repo 裡的 `data/profiles/<名稱>`。換完開新的 session 才生效。skills 也會跟著同步：換到訪談選了不評估新工具的 profile，`omnikit-eval` 會拿掉，換回來再裝上。還沒選過的電腦會一直用 `default`，並在安裝與同步時提醒。想重新訪談、改掉原本的答案，輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 設定`就好。

### 總入口（`/omnikit` = `/ok`）

不想記完整 skill 名稱時，直接打總入口 `/omnikit` 或它的簡寫 `/ok`（Claude Code、Antigravity；Codex 用 `$omnikit`、`$ok`），後面可以直接講白話，或留空列出 1 到 12 號主選單（常用：驗收、交接、破局、體檢、面板；其他：調研、分派、瘦身、設定、清點、診斷、卡關）。兩個名字是同一份選單，下表的 `/ok` 都可以換成 `/omnikit`：

| 指令（Claude／Antigravity；Codex 改用 `$`） | 對應功能／skill |
|---|---|
| `/omnikit` 或 `/ok` | 列出 1 到 12 號主選單，回編號執行 |
| `/ok 面板`（或 `/ok panel`） | 按需啟動並開啟本機網頁控制面板（`scripts/cockpit.py open`，預設 `:3780`；搭配 DeskCat 時統一指揮台在 `:8765/cockpit.html`） |
| `/ok 驗收`（或 `/ok verify`） | `omnikit-verify`（防假完工：掃描假綠燈與斷頭引用，真開服務與瀏覽器確認 0 錯誤） |
| `/ok 交接`（或 `/ok handoff`） | `omnikit-handoff`（交接、接手與更新本機／遠端 `NOW.md`） |
| `/ok 調研`（或 `/ok research`） | `omnikit-research`（多管道飽和式調研） |
| `/ok 分派`（或 `/ok dispatch`） | `omnikit-dispatch`（子任務分派與委派紀錄） |
| `/ok 設定`（或 `/ok setup`） | `omnikit-setup`（開啟控制面板或對話建立個人 profile） |
| `/ok 清點`（或 `/ok capabilities`） | `omnikit-capabilities`（清點這台可用的 CLI、MCP 與本機端點） |
| `/ok 破局`（或 `/ok ambitious`） | `ambitious` 模式 A：卡關或大題目，從四個角度調研，推薦解法並附依據 |
| `/ok 體檢`（或 `/ok audit`） | `ambitious` 模式 C：替專案做 Speed／Altitude／Depth／Range 四維度唯讀體檢（`file:line` 證據、P0／P1／P2、可執行的證偽判準） |
| `/ok 瘦身`（或 `/ok sweep`） | `ambitious` 模式 B：找重複抽象與死碼，先遷後拆、考卷零刪減 |
| `/ok 診斷`（或 `/ok doctor`） | 跑 `doctor.py` 檢查 OmniKit 本身有沒有接好 |
| `/ok 卡關`（或 `/ok papercut`） | 記錄 OmniKit 自己的翻車，升級為回歸考題（`papercut.py`） |
| `/ok 記憶`、`/ok 巡檢` | `omnikit-mem`（查、寫、撤回跨對話定案）、`omnikit-watch`（OmniKeep 收藏對照巡檢） |
| `/ok 評估`（或 `/ok eval`） | `omnikit-eval`（評估新工具；選不評估時不裝） |
| `/ok <白話需求>` | 依語意對應最接近的一項，拿不準列主選單並提示 `/plan`、`/grill-me` |

跨對話記憶平常不用手動：開新對話會自動帶入「有效決策、一句上一場摘要、一行可用的指令」（1,000 bytes 以內）。指令是 `omnikit-mem`，任何資料夾都能跑（安裝時放到 PATH 上；沒放好時注入會改印 `uv run "<OmniKit>/engine/scripts/omnikit_mem.py"`）：

- 查，三步由省到多：`omnikit-mem search "<關鍵詞>"`（每筆一行，預設 3 筆）→ `context <ID>`（前後文）→ `get <ID>`（全文）。
- 記：`omnikit-mem pitfall "<根因或發現>"`、`omnikit-mem summary "<收尾一到三句>"`；agent 寫的都標「未驗證，用前先查」。決策只有使用者拍板才算（`decide … --user-said "<原話>"`）。
- 整理：`supersede <舊ID> --by <新ID>`（排到現役後面）、`forget <ID>`；`omnikit-mem doctor` 真的來回寫讀刪一次。
- 盲審、評測與暫存資料夾裡不讀也不寫；搜尋預設只搜當前專案。

完整手冊在純手動入口 `/omnikit-mem`（Codex 用 `$omnikit-mem`，零常駐描述預算）。

### 評估新工具

在 Claude Code、Codex 或 Antigravity 裡直接說（訪談選了評估新工具才有；「每週彙整」是維護者看評估額度與評估漏斗用的）：

```text
幫我評估 https://github.com/<owner>/<repo>
這個跟現在用的比一下
每週彙整
```

| 層 | 成本 | 做什麼 |
|---|---|---|
| 0 | 免費 | GitHub 現況、名冊比對、硬性門檻、安全掃描 |
| 1 | 便宜 | 讀 README，對照槽位情境寫卡片，狀態是「待評估」 |
| 2 | 實測 | 拿槽位情境實際跑一遍並評分，點名才跑；結論報告放在 `data/evals/` |

公開名冊只收實測定案的卡：狀態是「待評估」的草稿、評估漏斗與評測的執行產物放維護者的私有實驗庫 omnikit-lab（設 `OMNIKIT_LAB` 讓評估腳本讀寫它；沒設也能用，只看公開名冊）。

### 診斷、小提示與已停用項目

- **健康檢查**：`uv run engine/scripts/doctor.py` 全面檢查；`uv run engine/scripts/sync.py sync --check` 純唯讀對帳，有差異回傳 exit 1。細節見[運作方式的無帳本對帳](architecture.md#無帳本對帳與檢查)。
- **用法小提示**：主線對話第一回合結束時由 `session_nudge.py` 呼叫 `engine/scripts/tips.py`（內容在 `data/tips.json`）講一則官方功能小提示，一天最多一則、每則只講一次；Claude Code 第一次 `git push` 時若 `/insights` 超過 14 天沒跑會提醒一次。設環境變數 `OMNIKIT_NO_NOTIFY` 可關閉。
- **系統檢查與起步清單**：原週報、建議、替換、回流、訊號與對話掃描等舊腳本已於 `6359488` 移除，原問法庫 `omnikit-ask` 已於 `87bbb81` 退役刪除（改用各家內建 `/plan` 或 `/grill-me`）。檢查工具用量與使用習慣請改用官方 `/doctor`、`/usage`、`/insights`，三家內建功能對照見 [cli-features.md](cli-features.md)，新電腦該裝什麼看 [starter.md](starter.md)。

## 常見問題

<details>
<summary><b>裝好了，要去哪裡調整設定或開關工具？</b></summary>

隨時在對話輸入 `/ok 面板`，或在任意目錄執行 `uv run ~/.omnikit/current/scripts/cockpit.py open` 按需打開本機控制台，就能在網頁上調整完工回執攔截模式、執行健康診斷與瀏覽／搜尋／忘掉跨對話記憶；個人規則訪談可輸入 `/ok 設定`。修改後開新的對話即生效。

</details>

<details>
<summary><b>不想用某個預設工具怎麼辦？</b></summary>

執行 `uv run engine/scripts/kit.py toggle <工具代號> --tier disabled`，會自動對這台電腦的設定目錄停用該工具並記錄於 `~/.omnikit/kit.yaml`。

</details>

<details>
<summary><b>Antigravity 看不到 OmniKit 的 skill？</b></summary>

Antigravity 的全域 skill 不跟隨資料夾連結，因此 OmniKit 改透過 `~/.gemini/config/skills.json` 原生參照實體 skills 目錄（T3 Code 也會自動同步到所有 Antigravity 實例）。更新 OmniKit 後跑一次 `uv run engine/scripts/sync.py sync`（開發模式 `-Dev` 下 commit 或 pull 時 git hook 會自動跑，標準安裝重跑 `install.ps1`）就會補齊並清掉舊版複製品。

</details>
