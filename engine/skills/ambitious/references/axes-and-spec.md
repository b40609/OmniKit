# Move 37 五正交結構軸與結構化規格範本

本檔供 `/ambitious` 的 Step 2（Move 37 候選搜尋與淘汰）與 Step 4（落地 `specs/S-*.md` 鎖定清單）參照。

## 一、Move 37 五大正交結構搜尋軸（Orthogonal Axes）

在提出「走法 3（Move 37）」之前，禁止拿高先驗罐頭答案改名充數。必須先沿以下 5 個正交結構軸各推演 1 個具體候選，再套用三道淘汰法則只留唯一最強勝出者：

1. **綁定時機與生命週期前移（Binding Time & Phase Shift）**
   - 將執行期（Runtime）的昂貴檢查、協調或推理，前移至寫入期、編譯期、提交期（AST Linter／Git Hook）或匯入期一次性解決；或反過來改為事後確定性對帳。
2. **表徵與執行載體置換（Representation & Substrate Swap）**
   - 更換資料結構、檔案契約或載體，讓原本棘手的同步／並發問題自然消失（例如：把雙常駐本地 HTTP 伺服器換成單一帶版本號之原子 `snapshot.json` 檔案契約；把自由文字待辦換成結構化布林欄位）。
3. **控制流與主導權反轉（Agency & Control-Flow Inversion）**
   - 反轉誰發起、誰持有狀態或資料流向（Pull 改 Push、輪詢改事件喚醒、全量常駐注入改按需 Progressive Disclosure、模型口頭自評改外部確定性腳本裁決）。
4. **契約與邊界消解（Contract & Boundary Dissolution）**
   - 檢討上游產品假設或模組邊界，直接砍掉產生複雜度的需求源頭，而非寫更多膠水程式碼繞過它。
5. **跨領域不對稱機制移植（Cross-Domain Mechanism Transplant）**
   - 從其他成熟工程領域借用經實戰驗證的硬機制：量化交易風控斷路器（模型只提案、硬算術握 100% 否決權）、會計複式簿記與不可變分類帳、編譯器單一橋接檔 AST 封鎖、形式化屬性測試與差分重播（Differential Shadow Replay）。

### 三道殘酷淘汰法則（Adversarial Kill Rules）
- **陳腔濫調淘汰（Cliché Kill）**：凡落在 Step 1 列出的「高先驗罐頭答案」、泛泛喊「再加一個 AI Agent 審查」、或無實質降熵的流行詞重寫（微服務、事件溯源），一律淘汰。
- **槓桿不足淘汰（Leverage Kill）**：若無法比「走法 1（直球）」帶來階躍式收益（例如直接消滅一整類故障、砍掉一整個子系統、或成本／延遲／維護量下降一個數量級），一律淘汰。
- **無法實證淘汰（Grounding Kill）**：凡無法在 5–30 分鐘內用具體指令或最小原型證偽、或借用術語卻對不上真實檔案與資料結構者，一律淘汰。

---

## 二、Donald Campbell 競爭反證檢核要點

每條走法附帶的死因與驗證必須遵守 **Traces over talk（只信造不了假的執行痕跡）**：
1. 假設這條走法上線 3 個月後徹底失敗，最真實的第一死因是什麼？（例如：快取失效、跨行程鎖死結、企業防毒誤殺無簽章執行檔、模型順手刪改自由文字清單）。
2. 哪一個 **5 分鐘內可跑完的最便宜實驗** 能當場證偽這個死因？（例如：拆二進位檔查字串、寫 20 行臨時隔離腳本壓測、查 SQLite 真實分布）。

---

## 三、Step 4 結構化規格檔範本（`specs/S-<YYYYMMDD>-<slug>.md`）

AI 模型對自由格式 Markdown 筆記容易順手合併或提前宣告完成，但對結構化 `passes: false` 契約欄位不敢擅自竄改。使用者拍板選號後，若需分步施工或派工，一律按此格式寫入狀態庫或專案 `specs/`：

```markdown
# S-YYYYMMDD-<slug>：<規格標題>

- **拍板日期**：YYYY-MM-DD
- **選定走法**：走法 <1|2|3>（<一句話核心機制>）
- **鐵律不變量（Hard Invariant）**：<絕不可破壞的既有行為與受保護的測試檔路徑>
- **外部客觀裁判（External Check）**：`<確定性驗證指令與過關數值>`
- **誠實物理地板（Honest Floor）**：<若遇平台或物理極限，須附上何種實測證據停損回報>

## 鎖定驗收清單（嚴禁模型擅自刪除、合併或改寫條件；僅在實測通過附證據後將 passes 改為 true）

```json
[
  {
    "id": "AC-1",
    "description": "具體可驗證的單一交付條件",
    "verify_cmd": "uv run ...",
    "passes": false,
    "evidence": ""
  },
  {
    "id": "AC-2",
    "description": "既有測試考卷零刪減且全綠通過",
    "verify_cmd": "uv run engine/scripts/wiring_audit.py --check-tests",
    "passes": false,
    "evidence": ""
  }
]
```
```
