# 安裝說明

[← 回到首頁](../README.md) · [使用指南](usage.md) · [子任務分派](dispatch.md) · [運作方式](architecture.md) · [維護名冊](maintainer.md)

- [直接安裝（不用 fork、不用 GitHub 帳號）](#直接安裝不用-fork不用-github-帳號)
- [Fork 一份自己維護（開發模式 `-Dev`）](#fork-一份自己維護開發模式--dev)
- [只想裝預設的 plugin](#只想裝預設的-plugin)
- [安裝會改動哪些地方](#安裝會改動哪些地方)
- [標準安裝與開發模式（`-Dev`）](#標準安裝與開發模式-dev)
- [移除](#移除)
- [疑難排解](#疑難排解)

## 直接安裝（不用 fork、不用 GitHub 帳號）

**需要：** Windows 11、[Git](https://git-scm.com/download/win) 與至少一個支援的助手。Node.js LTS 僅用於選配的瀏覽器 MCP。

1. **選版本。** v1.1.0 包含免問核准與非互動安裝的修正。從 v1.0.0 升級時，請重新檢視 Chrome DevTools MCP 的免問核准設定。升級無法還原舊版已經改寫的空白與排版，請保留安裝前的備份。
2. **新安裝。** 依[繁中快速開始](../README.zh-TW.md#快速開始)執行完整的 PowerShell 區塊。在空目錄取得 v1.1.0，預覽和安裝都指定相同標籤。請保留安裝目錄，並先了解[安裝會改動哪些地方](#安裝會改動哪些地方)。

3. **完成個人化與控制台檢查。** 安裝完成後會自動初始化本機 `NOW.md` 狀態板並按需開啟本機控制台（預設 `http://127.0.0.1:3780/`，三頁：環境設定、健康診斷、記憶瀏覽；預設不常駐、不開機自啟，無頭環境可加 `-NoBrowser` / `-NoLaunch`）。想依工作習慣建立個人規則，可在對話輸入 `/ok 設定`（見 `engine/skills/omnikit-setup/SKILL.md`）。

4. **確認接上了。** 在控制台切到「健康診斷」分頁查看檢查結果（等同 `doctor.py`，含記憶來回讀寫測試），或開一個新的對話問「OmniKit 規則版本與 profile 是什麼？」確認規則已生效。細節見[使用指南](usage.md#確認接上了)。

### 升級至 v1.1.0

在原本的標準安裝來源目錄執行。先備份三家助手的設定，確認 `git status --short` 沒有輸出。若有本機變更或標籤衝突，先停下核對。請助手代為更新時，先確認使用者同意切換版本。

```powershell
& {
    git fetch --no-tags origin tag v1.1.0
    if ($LASTEXITCODE -ne 0) { throw "無法取得 v1.1.0，請檢查遠端與標籤。" }
    git checkout --detach refs/tags/v1.1.0
    if ($LASTEXITCODE -ne 0) { throw "無法切換至 v1.1.0。" }
    powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Tag v1.1.0 -WhatIf
    if ($LASTEXITCODE -ne 0) { throw "請先處理預覽中列出的錯誤。" }
}
```

確認預覽成功、變更符合預期後，在同一目錄執行 `powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Tag v1.1.0`。安裝成功後，再依上方第 4 步檢查。

## Fork 一份自己維護（開發模式 `-Dev`）

想換成自己的名冊、看板與 marketplace，就 fork 一份。fork 會帶著原作者已經實測整理好的 36 張精選工具卡，可以直接當起點。另外需要 GitHub 帳號。

1. **Fork 並開啟看板。** 按 repo 頁右上角的 **Fork**，接著在你的 fork 上：
   - **Actions** 分頁：fork 的 workflow 預設是關的，按 **I understand my workflows, go ahead and enable them**。
   - **Settings → Pages**：**Source** 選 **GitHub Actions**。

2. **Clone 你的 fork。**

   ```powershell
   git clone https://github.com/<你的帳號>/OmniKit.git
   cd OmniKit
   ```

3. **認識 profile。** agent 讀到的規則分兩層：
   - `data/rules/baseline.md` 是安全底線，所有人都套用：刪除、對外發送、付款前先確認，不碰金鑰。
   - profile 是個人層：`AGENTS.md` 寫語言、語氣、哪些事可以直接做；`scenarios.yaml` 寫評估工具用的真實情境，沒寫的槽位用模組檔（`data/modules/`）的範本。訪談產生的 profile 存在 repo 外的 `~/.omnikit/profiles/<名稱>/`；repo 裡的 `data/profiles/<名稱>/` 放 `default` 與維護者手寫、要跟著 repo 的 profile。兩邊同名時，repo 外的優先。

   不用先改檔案：先用 `default` 安裝（繁體中文、下載安裝前先問），裝好之後用[訪談](usage.md#建立自己的-profile)產生你自己的 profile（存在 repo 外的 `~/.omnikit/profiles/`，不進公開 repo）。想手寫也行：複製 `data/profiles/default` 成 `~/.omnikit/profiles/<你的名字>` 再改。

4. **安裝。** 加上 `-Dev`（開發模式，指定一次就會記住）：直連本地工作區、commit 前驗證名冊與掃金鑰，commit 或 pull 後自動同步。已經有自己的 profile，就加上 `-ProfileName <名稱>`，一樣指定一次就會記住。

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Dev -WhatIf
   powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Dev
   ```

   偵測到這是 fork 時，會自動把 `data/omnikit.yaml` 的 `repo`、`owner`、`marketplace` 改成你的、看板用的 `profile` 改回 `default`，並重新產生 marketplace 清單，避免跟原作者的撞名。

5. **推上去並開啟看板。** 若你自己的 fork 還沒開 `main` 分支保護，可直接推上預設分支；若已開分支保護（建議做法，見[維護名冊的發版與合併流程](maintainer.md#發版與合併流程分支保護prtag)），改開分支推 PR 等 CI 綠燈後再合併。進 `main` 之後，到 Actions 的「部署看板」手動觸發一次（`workflow_dispatch`），就會部署到 `https://<你的帳號>.github.io/OmniKit/`。

   ```powershell
   git checkout -b chore/init-fork
   git commit -am "chore: 改成自己的 OmniKit"
   git push -u origin chore/init-fork
   # 用 gh pr create 開 PR，等 CI 全綠後合併進 main
   ```

6. **確認接上了，再建立自己的 profile。** 跟上面直接安裝的第 3、4 步一樣。

之後跟上原作者的更新，見[維護名冊的跟上原作者的更新](maintainer.md#跟上原作者的更新)。

## 只想裝預設的 plugin

不用 fork，也不會動到你的其他設定。先把 OmniKit 加成 marketplace：

| | 指令 |
|---|---|
| Claude Code | `/plugin marketplace add b40609/OmniKit` |
| Codex | `codex plugin marketplace add b40609/OmniKit` |

再裝想要的 plugin，例如 frontend-design：

| | 指令 |
|---|---|
| Claude Code | `/plugin install frontend-design@omnikit-b40609` |
| Codex | `codex plugin add frontend-design@omnikit-b40609` |

目前收錄哪些，看[槽位看板](https://b40609.github.io/OmniKit/)的「安裝預設的 plugin」。

### 首頁工具建議與每週重查

這是開發分支的新功能，v1.1.0 標籤尚未包含。進入本機面板（`/ok 面板`，Codex 用 `$ok 面板`）就能看建議。沒有登記專案也能用。在「參考專案」切換掃到的資料夾，只改變建議的依據，不會把專案登記進開發地圖。

| 首頁判斷 | 可以怎麼做 |
|---|---|
| 保留 | 依有日期的名冊決策保留預設，或只在需要時使用。 |
| 建議停用 | 查看拒絕、退役或改為按需的原因與替代方案。只有你按下「停用」才改動。 |
| 還沒比過 | 「比較」會用 omnikit-eval 核對同用途卡片，耗用零模型額度。若要正式盲評，先看預算再另外同意。 |
| 已停用、僅快取 | 外掛開關已關，或只找到以前下載的檔案。快取無法證明啟用狀態。 |
| 試用 | 助手相容，專案有需求，可以拿一個具體任務試用。 |
| 先不裝 | 仍要核對現有工具、試用已到期或缺啟動條件。例如已登記 Chrome DevTools MCP，仍須有 Node.js 和套件入口。 |

面板比對所有工具卡的用途與本機助手、專案檔名、技能目錄、外掛開關、MCP 登記和命令列入口。專案線索、別名與按需配對見 [tool-selection.yaml](../data/tool-selection.yaml)。同一用途的多項工具都會列出。名稱只能提示比較，不代表使用頻率或實際成效。

推薦列的「停用」只翻轉可唯一定位的 Claude 或 Codex 外掛開關，保留檔案與安裝。按「復原」會核對設定檔指紋，原樣還原開關。如果有多個同名設定、共用檔案或中途手動修改，請在助手設定中逐一確認。個人資料夾只記錄復原所需的指紋。

開頁或按「重新檢查」可看當下結果。每個專案首次成功時建立比較基準，滿七天才換新。面板開著會到期重查，已有背景巡檢時每小時檢查最後選取的專案是否到期。都沒開就等下次開頁補查，不建立系統排程或開機自啟。

首次使用隨附名冊。每週重查預設會讀取官方 GitHub 倉庫 `b40609/OmniKit` 的 `main/data/tools` 清單與異動卡片。只向 GitHub 公開 API 與原始檔站台請求公開路徑，不上傳本機清單、專案名稱或路徑。可在面板按「關閉名冊更新」保留本機週檢。這項功能只更新建議，不下載執行碼、不更動安裝版本，也不自動啟用工具。

核對 Git 檔案雜湊、名冊格式、用途與決策日期後，才整批更新本機快取。連線或驗證失敗時顯示沿用的名冊與日期。「本週變化」列出與上次週檢不同的結論或依據。設定讀取不完整時保留上次基準。`~/.omnikit/cockpit/recommendations.json` 保存最近 32 個專案的比對摘要，專案路徑及名冊外的本機技能名稱不以明文保存。

### 啟停精選套件

完整安裝 OmniKit 時，`install.ps1` 會預先初始化免金鑰精選工具（寫入 `~/.omnikit/kit.yaml` 並從本機鎖定版本目錄 `~/.omnikit/current` 掛載對應外掛與內建 MCP），之後隨時可執行 `uv run engine/scripts/kit.py toggle <工具代號> --tier resident|disabled` 開啟或停用外掛與 MCP（外部命令列工具則記錄偏好並提供安裝指令）。若你只想單獨從遠端裝某一個 plugin 而不裝整套 OmniKit，可照上方表格指令手動安裝；用自己的 fork 時：

- 把指令裡的 `b40609/OmniKit` 換成你的 fork。
- `@` 後面的 marketplace 名稱換成你 `data/omnikit.yaml` 的 `marketplace`，例如 `omnikit-<你的帳號小寫>`。
- 先 push 到 GitHub，marketplace 才讀得到最新的清單。

## 安裝會改動哪些地方

| 位置 | 做什麼 |
|---|---|
| `%LOCALAPPDATA%\Programs\` | 安裝固定版本的 uv、gh 與 gitleaks；比對 SHA256，不改 PATH。這台已經有就沿用 |
| `data/omnikit.yaml` | 僅開發模式（`-Dev`）且為 fork 時，改成你的 `repo`、`owner`、`marketplace`，`profile` 改回 `default`；標準安裝不改此檔以免髒工作樹影響升級 |
| `~/.claude/CLAUDE.md` | 在開頭加一段受管區塊，import `data/rules/baseline.md` 與你選的 profile 的 `AGENTS.md`（訪談產生的在 `~/.omnikit/profiles`，其他在 `data/profiles`）；路徑有空白時用 `\ ` 跳脫，不然 Claude Code 讀到空白就斷掉。其他內容不動 |
| `~/.codex/AGENTS.md` | 在開頭加一段受管區塊，放底線與 profile 接在一起的內容；原本的規則留在區塊外，照常生效，也先備份成 `AGENTS.md.pre-omnikit`。舊版整份換掉的，同步時換成只有區塊（規則內容一樣）；區塊被拿掉的話，同步時不加回去 |
| `~/.gemini/AGENTS.md`、`~/.gemini/GEMINI.md` | Antigravity 的規則：拆成 `AGENTS.md`（共用層）與 `GEMINI.md`（個人層）兩份受管區塊，強制檢查單檔 <= 24,000 bytes 避免靜默截斷；原本的內容留在區塊外，先備份成 `.pre-omnikit`。原地改寫，避免硬連結斷裂 |
| `~/.claude/skills`、`~/.codex/skills` | `engine/skills` 的每個 skill 用 Directory Junction 連結至 `~/.omnikit/current/engine/skills`（加 `--dev` 則直連工作區），零檔案複製與零雜湊帳本 |
| `~/.gemini/config/skills.json` | Antigravity 的（App、IDE、CLI 與 T3 Code 實例共用）：原生參照實體 skills 路徑，T3 自動同步至全部實例 |
| `~/.omnikit/claude-marketplace`、`~/.codex/config.toml`、`~/.gemini/config/plugins/omnikit/` | 無帳本掛載 `data/mcp/servers.yaml` 的 MCP server 與護欄 hooks：Claude 安裝本地薄 plugin `omnikit@omnikit-local`；Codex 用 `codex mcp` CLI 與 `config.toml` 掛載兩級確定性護欄（PreToolUse）與提醒／記憶 hooks；Antigravity 與各 T3 實例放置三檔薄 plugin 宣告（不動頂層 `mcp_config.json`，保留 T3 自動標題生成） |
| `~/.omnikit/`（Windows 是 `%USERPROFILE%\.omnikit`；可用環境變數 `OMNIKIT_STATE_DIR` 改位置） | 不放 `%LOCALAPPDATA%`：從 Claude 桌面版這類 MSIX 封裝的 app 裡跑時，那裡新建的檔會被轉存成另一份；舊版留在 `%LOCALAPPDATA%\omnikit` 與轉存副本的，安裝、同步時會合併過來（原檔備份在 `legacy\`）。`current/` 是保護工作區免受穿透刪除的乾淨 git clone；`profiles/<名稱>/` 是訪談產生的 profile（個人資料，不在 repo 裡；移除時也不刪）；`profile.json` 記這台選的 profile；`edition.json` 記這台是標準安裝還是開發模式（`-Dev`）；`consent.json` 記你同意了哪些工具免問；`config.json` 記啟用的 agent 與明確列舉的額外設定目錄 |
| 舊版的 skillshare | 以前用 skillshare 接的電腦，重跑 `install.ps1` 會改由 OmniKit 接手，並拿掉 skillshare 設定裡 OmniKit 的部分；skillshare 本身不刪 |
| npm 全域套件 | 安裝 `data/mcp/packages.txt` 指定的固定版本 |
| `~/.claude/settings.json` | 把 `data/harness/claude-allow.txt` 中經你同意的規則補進 `permissions.allow`，並將 `data/harness/claude-deny.txt` 的安全拒絕底線（機密檔讀取與禁止 `--no-verify`）補進 `permissions.deny`（現行＋墓碑清單管理，只增不刪使用者自訂規則；可於 `~/.omnikit/claude-deny-optout.txt` 逐條退出），同時設定 `statusLine`。hooks 優先透過本地薄 plugin `omnikit@omnikit-local` 提供（找不到 `claude` CLI 時才退回 `settings.json` hooks 備案） |
| 其他設定目錄 | 多帳號或啟動器另外指定的設定目錄（`CLAUDE_CONFIG_DIR`、`CODEX_HOME`、T3 Code 每個實例的 homePath、以及 `config.json` 明確列舉的額外目錄，`engine/scripts/homes.py` 找）：規則區塊、MCP、skills、權限規則與 hook 都跟預設目錄一樣寫。Claude 的其他設定目錄另外無帳本同步你自己裝在 `~/.claude` 的東西：`~/.claude/skills` 的第三方 skill 用 Directory Junction 連過去（`.bak-*` 這類備份、`.` 開頭的、無 `SKILL.md` 的系統目錄不連），`~/.claude/settings.json` 啟用中的第三方 plugin 用官方的 `claude plugin marketplace add` 與 `claude plugin install`（`CLAUDE_CONFIG_DIR` 指到那個目錄）裝進去，停用的不裝；設定檔其他欄位與金鑰不碰。之後在 `~/.claude` 新裝的，重跑 `uv run engine/scripts/sync.py sync`（只同步 plugin：`--plugins`）就補上 |
| T3 Code Antigravity 實例 | T3 Code 0.1.11 起原生同步 `~/.gemini` 的規則與 `skills.json`；OmniKit 會在每個實例補上 `config/plugins/omnikit/` 薄 plugin（確定性護欄與 MCP），並自動清理早期版本遺留的 `~/.omnikit/acp/` 轉接程式與 `binaryPath` 設定 |
| 這個 repo | 開發模式（`-Dev`）：`core.hooksPath` 指到 `.githooks`，commit 前掃金鑰、驗證名冊；commit 或 pull 動到規則、profile、skills、MCP、權限、提醒 hook 時自動同步。標準安裝不設 git hook |
| `~/.omnikit/install-record.json` | 安裝紀錄：記下這台原本沒有、由 OmniKit 裝上的工具、npm 套件與權限規則，移除時只動這些 |

加上 `-Fresh` 會把 `~/.claude/CLAUDE.md` 受管區塊以外的舊規則移除（先備份成 `CLAUDE.md.pre-omnikit`），適合想讓 OmniKit 的規則完全取代舊規則的人。

## 標準安裝與開發模式（`-Dev`）

OmniKit 對外只有一套產品：規則、skills、MCP、控制面板與免問授權機制完全一致。一般使用直接執行 `install.ps1` 即可；僅在開發 OmniKit 本身或 fork 自建名冊時加上 `-Dev`（舊參數 `-Edition colleague|maintainer` 仍保留向後相容）：

| | 標準安裝（預設） | 開發模式（`-Dev`） |
|---|---|---|
| 版本來源 | 鎖定穩定發行 tag 與 `~/.omnikit/current` 乾淨副本，升級時先切到指定版本，再用同一個 `-Tag` 預覽與安裝 | 直接連結本地開發工作區（`dev_link`），追蹤目前工作分支、改動即時生效 |
| git hook | 不設；`git pull` 或 `fetch` 不會自動改本機設定 | 啟用 `.githooks`（commit 前掃金鑰與驗證名冊；commit 或 pull 後自動同步；worktree 中不同步） |
| 免問核准 | 統一由本人同意紀錄（`consent.json`）或控制面板工作台開關決定（`uv run engine/scripts/sync.py approvals`） | 同左（統一走個人同意／面板開關，不再依模式自動繞過同意） |
| Repo 維護 | 不改動 repo 內檔案，保持工作區乾淨 | 檢查 repo git 身分；fork 時自動更新 `data/omnikit.yaml` 與 marketplace 清單 |

看這台目前的安裝模式：`uv run engine/scripts/edition.py`。

## 移除

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\uninstall.ps1
```

會先列出要做的事，確認後才動手：

- 三個 agent 的規則、skills、MCP，以及權限、git hook 還原成安裝前的樣子，安裝前的備份會放回原位；只拿掉 OmniKit 的，其他的不碰。
- 只移除安裝紀錄裡、由 OmniKit 裝上的工具與 npm 套件；安裝前就有的都保留。
- 加 `-KeepTools` 只還原設定、保留工具；加 `-Yes` 不詢問直接移除。
- repo 資料夾與訪談產生的 profile（`~/.omnikit/profiles`）不會刪，重新安裝就能接著用；不需要的話自己刪掉即可。

## 疑難排解

<details>
<summary><b>安裝跑到一半出錯怎麼辦？</b></summary>

`install.ps1` 可以重複執行，修好原因後再跑一次就好。找不到 npm 時會略過 MCP 套件並提示，裝好 Node.js LTS 再重跑。

</details>

<details>
<summary><b>支援 macOS 或 Linux 嗎？</b></summary>

`install.ps1` 與 git hooks 目前只支援 Windows（PowerShell 5.1 或 7）。[只裝預設的 plugin](#只想裝預設的-plugin) 不受作業系統限制。

</details>

<details>
<summary><b>為什麼不用 skillshare 了？</b></summary>

以前規則、skills 與 MCP 是靠 [skillshare](https://github.com/runkids/skillshare) 同步。公司電腦的防毒（例如 Trend Micro 的「新出現的程式」偵測）會擋下從網路下載、很少人用或剛發布的程式：執行前跳通知要你按允許，要剛好盯著畫面才按得到，錯過就擋下。git hook 與 agent 在背景同步時常沒人看畫面，同步就失敗，放行之後也可能又被擋。

OmniKit 只支援 Claude Code、Codex 與 Antigravity 三個 agent，所以改由自己的無帳本同步腳本（`engine/scripts/sync.py`）直接接，用的是 uv 與 Python，不再需要另外放行。以前用 skillshare 接的電腦，重跑一次 `install.ps1` 就會改由 OmniKit 接手；skillshare 本身留著，不需要的話可以自己移除。

</details>
