# 規格範本

使用者要求可驗收的規格時，依需求調整下列範例。考卷檢查指令依專案調整。

````markdown
# <目標>

- **建議做法**：<核心機制與採用原因>
- **保留條件**：<必須維持的行為>
- **風險**：<何種證據會改變建議>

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
````
