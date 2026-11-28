# `mattpocock/skills`（`main @ bbadaa63`）分層評估紀錄（2026-11-29）

- 對象：`https://github.com/mattpocock/skills`（實測與釘選 commit：`main @ bbadaa631c37af594e5a05c9cefacd9956136b18`，`.claude-plugin/plugin.json` 版號 `1.3.2`；註：GitHub release tag `v1.3.2` 為 2026-10-29 之 `d1478fcb`，本次評估對象為 2026-11-27 最新 `main`）
- 所屬槽位：`dev-workflow`（現任 `default`：`bmad`）、`review`（現任 `default`：無單一外部套件，搭配內建 `omnikit-verify`）
- 判定：**Trial（兩週試用至 `2026-12-13`，保留 `bmad` 預設；子卡 `mattpocock-grill-me`／`mattpocock-to-spec` 轉 `on_demand`）**
- 流程備註：本案於完成第 0 層掃描＋第 1 層 6 檔原文審查後，經使用者於 2026-11-29 明確回覆「全部照建議執行」核准直接進兩週試用（未先跑完整第 2 層兩組對照盲評）；正式升級 `default` 前仍須於 `2026-12-13` 檢討實戰成效並比對 `bmad`。

---

## 1. 第 0 層實測數據與靜態安全掃描

執行指令：`uv run engine/skills/omnikit-eval/scripts/layer0.py https://github.com/mattpocock/skills --scan`

- **GitHub 現況**：★334,662、forks 28,158、授權 `MIT`、非封存、最後推送 `2026-11-27T17:07:54Z`、最新 release tag `v1.3.2`（`d1478fcb`）。
- **Cisco `skill-scanner` 靜態掃描（全 repo 39 個 skill）**：
  - 37 個 `INFO`（包含所有精選目標：`grill-with-docs`、`domain-modeling`、`improve-codebase-architecture`、`pr`、`retro`、`to-spec`、`to-tickets`、`code-review`、`implement-spec`、`grill-me`）。
  - 1 個 `LOW`（`skills/engineering/wizard`）。
  - 1 個 `HIGH`（`skills/engineering/implement`，規則 `ACTIVE_REMOTE_ACQUIRE_EXECUTE`）。
- **可執行碼指標**：9 檔（repo 維護腳本、測試範本、`git-guardrails-claude-code` shell 腳本），不含惡意下載或自動執行 hook。
- **CJK 檔案**：0 個（`has_cjk: false`）。
- **開場 Context 成本實算（`.claude-plugin/plugin.json` 所含 27 個 skill）**：
  - 16 個帶 `disable-model-invocation: true`（按需呼叫）；
  - **11 個未帶該旗標會載入開場**（`diagnosing-bugs`、`tdd`、`prototype`、`research`、`domain-modeling`、`codebase-design`、`code-review`、`pr`、`wizard`、`grilling`、`writing-for-agents`），frontmatter 合計 2,676 字元（約 **670 tokens**，填入 Claude Code `TOOL_COSTS` 與 `context_cost`）；
  - 全 27 個 frontmatter 合計 5,515 字元（約 **1,380 tokens**；因 Codex／Antigravity 是否識別 `disable-model-invocation`【待驗證】，保守填入 1,380 tokens）。

> 免責句：靜態掃描召回率約 8%（廠商自測），中文自然語言指令無法偵測；通過不代表安全。

---

## 2. 第 1 層人工原文語意安全審查（6 個核心檔）

逐一讀取 commit `bbadaa631c37af594e5a05c9cefacd9956136b18` 之 6 份 `SKILL.md` 原文（注意：若透過官方 plugin 安裝全部 27 個 skill，其餘 21 個檔尚未逐行人工審查，建議優先以 `npx skills@latest add mattpocock/skills` 只勾選以下已審技能）：

| 檔案 | `disable-model-invocation` | 審查結論 | 備註 |
|---|---|---|---|
| `skills/engineering/implement/SKILL.md`（17 行） | `true` | **HIGH 為確定性誤判（安全）** | 第 9 行原文為 `If the user passes a ticket reference, fetch it from the issue tracker and state its title before starting.`，僅為讀取工單標題之正常流程，無遠端程式碼下載執行 |
| `skills/engineering/grill-with-docs/SKILL.md`（7 行） | `true` | 乾淨 | 呼叫 `grilling` 與 `domain-modeling` |
| `skills/engineering/domain-modeling/SKILL.md`（74 行） | 無（會載入開場） | 乾淨 | 延遲建立 `GLOSSARY.md` 與三條件節制型 `docs/adr/`，不涉任何外部傳輸 |
| `skills/engineering/improve-codebase-architecture/SKILL.md`（71 行） | `true` | 乾淨（留意 CDN） | 輸出獨立 HTML 視覺報告到 OS temp 目錄（不污染 repo），報告載入 Tailwind／Mermaid CDN 僅供本機檢視 |
| `skills/engineering/pr/SKILL.md`（170 行） | 無（會載入開場） | 乾淨 | 源自 Dex Horthy `show-me` 思路，規範 PR 視覺摘要、Before/After 執行證據與 **Merge Danger（One-way / Two-way Door × Blast Radius）** |
| `skills/engineering/retro/SKILL.md`（44 行） | `true` | 乾淨 | 明確規定機械性違規優先建確定性 Lint／Hook／CI，與 OmniKit 四層歸宿高度一致 |

---

## 3. 與現任工具之分工邊界

- **對 `bmad`（`dev-workflow` 現任 default）**：`bmad` 偏完整多角色重流程；`mattpocock-skills` 採鬆耦合、可單獨呼叫的輕量技能（`grill-with-docs` → `to-spec` → `to-tickets`），試用期兩者並存，不提早取代。
- **對 `omnikit-verify`／`done_check.py`**：OmniKit 強在**反向背壓（Back Pressure：防假綠燈、真機驗收）**；`mattpocock-skills` 補齊**正向推進（Forward Pressure：`GLOSSARY.md`、ADR、深模組架構防腐）**與 **PR Merge Danger 風險分級**，兩者互補不重疊。
- **不採用的子技能**：`git-guardrails-claude-code`（與 OmniKit `harness_hooks.py`＋`claude-deny.txt` 重疊）、`handoff`/`claude-handoff`（與 `omnikit-handoff` + `NOW.md` 重疊）。

---

## 4. 兩週試用期滿（2026-12-13）決策規則

1. 實際在 OmniKit／OmniKeep 及其他日常開發專案中各試用至少 2 次精選技能（`grill-with-docs`、`improve-codebase-architecture`、`pr`、`retro`）。
2. 若能明確減少命名漂移、抓出真實淺模組債並提升 PR 審查效率，且無干擾現有規則：於 `2026-12-13` 補跑第 2 層對照決定是否升 `default`；否則退回 `on_demand`。
