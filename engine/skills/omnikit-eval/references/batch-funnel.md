# 批次評估漏斗與每週彙整（維護者手冊）

本檔為 `omnikit-eval` 的維護者批次作業參考（自 `SKILL.md` 外移，保留完整步驟與指令）。

## 批次評估漏斗（`data/funnel/`）

一次處理整個名冊時用這些腳本，結果存於 `data/funnel/`（格式見 `contracts/`），每支皆有 `--selftest`：

1. **第 0 層**：`uv run scripts/batch0.py`。0 token；用 `gh` 登入或 `GITHUB_TOKEN`。只淘汰封存、確認惡意或高風險、授權不允許散布（有 plugin 來源的卡）、跟 agent 不相容；其他只標冷卻期、爆紅、停滯、未知。每週記一次星數快照。
   - 沒有 url 的卡：比對不明確的寫進 `data/funnel/candidates.yaml`，請使用者勾選（`chosen` 填 owner/repo 或 none）；有建議的可加 `--accept-suggested`，選好後 `--apply` 寫回卡片，再跑 validate。
   - 確認惡意、高風險、不相容：使用者確認後記在 `data/funnel/decisions.yaml`，附證據與日期。
2. **第 1 層**：`uv run scripts/layer1.py run [--max N]`。便宜模型（預設 Claude Haiku，無可用工具）讀 README，記槽位與情境、可查證的主張、內建功能涵蓋、相似群組。`layer1.py clusters` 每群建議代表。
3. **第 1b 層證據卡（2026-11-15 停用）**：27／28 個工具皆為最低等級，對排序無作用（`docs/reviews/2026-11-10-project-review.md` 第 5 節）。`evidence.py` 保留但不再跑。
4. **第 1c 層煙霧測試**：`uv run scripts/smoke.py env` 先確認隔離環境；`context` 不花 token 量每回合 context；`run` 真實非互動執行（隔離資料夾先跑 `smoke.py login`）；會執行程式（腳本、hook、MCP）的工具預設用假家目錄（`--no-fake-home` 關閉）；有 hook、MCP 或可執行程式者，先程式碼審查再用 `sandbox` 於 Windows Sandbox 測試。
5. **第 2 層待測清單**：手寫於 `data/funnel/layer2-todo.md`，測完刪除並將結果寫入 `data/evals/`；`digest.py` 會列出待測項。自動排程（`schedule.py`）自 2026-11-15 停用。

便宜模型與煙霧測試僅用於排除與排序；換不換工具只看第 2 層實測。

## 每週彙整

```
uv run scripts/digest.py [--since YYYY-MM-DD]
```

列出快到期的試用、改判日到期的卡、pending 超過 14 天的總數與最舊 10 張、近期新工具、本週深度評估次數與評估漏斗進度。個人週報與本機使用率統計已退役；使用者個人用量改用官方 `/doctor` 與 `/insights`。
