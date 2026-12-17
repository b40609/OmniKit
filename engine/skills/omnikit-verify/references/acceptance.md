# 手動驗收範例

在專案外保留私有清單、讀取紀錄及原件。先逐條對照原始提案和最後回覆。公開專案只放合成資料。下例以專案內合成檔示範，並假設 `$scripts` 指向開發版 engine/scripts。

```json
{
  "sources": ["design.md", "example.html"],
  "inputs": ["app.js"],
  "probeSha256": "<已審閱 measure.py 的小寫 SHA-256>",
  "decisions": [{
    "id": "D1", "intent": "避免重複建立", "decision": "相同請求只存一次",
    "source": "design.md:1", "references": ["design.md", "example.html"],
    "status": "待驗證", "cases": {"retry": {"kind": "state", "expect": {"count": 1}}}
  }]
}
```

每項用獨立編號，狀態限已定案、已實作、待驗證、已驗證、延後實作。延後附 reason。改選新增一列並填 `"replaces":["D1"]`，保留舊原件。狀態本身不能證明通過。已定案及延後項不可宣告驗畢。把所有受測相依檔列入 inputs，漏列的檔案不會出現在實測副本。原件用非敏感相對路徑，拒絕隱藏檔和連結。

```powershell
uv run "$(Join-Path $scripts acceptance.py)" resume
$pin = "<交接留下的 baseline>"
uv run "$(Join-Path $scripts acceptance.py)" resume --baseline $pin --review read.json
uv run "$(Join-Path $scripts acceptance.py)" observe --baseline $pin --review read.json --probe measure.py --only D1 | Set-Content -Encoding utf8 proof.json
uv run "$(Join-Path $scripts acceptance.py)" verify --baseline $pin --report proof.json --probe measure.py --only D1
```

read.json 每個原件都須有摘要和所讀版本，例如
```json
{"baseline":"<交接指紋>","read":{"design.md":{"sha256":"<指紋>","notes":"第二次操作仍是一筆"},"example.html":{"sha256":"<指紋>","notes":"送出中重試的範例"}}}
```

觀察程式由操作者另外指定，先確認可信、無外部副作用。以隔離家目錄執行，仍有主機權限，這不是安全沙盒。從 stdin 取得 JSON 案例編號陣列，工作目錄只有受測副本。實際操作後將穩定的觀察值輸出到 stdout，如 `{"retry":{"kind":"state","observed":{"count":2}}}`。verify 會再量一次，實測不符回傳 1，資料或重跑錯誤回傳 2。不要讓程式讀預期答案。visual 量畫面，journey 走操作，api 查回應，state 查最後儲存結果。需要多層時分開出題。靜態文案和截圖不能證明操作。

真人證據另加在 proof.json 的 observations。human 除 kind 和 observed 外要有 firstUse 與 unassisted 皆 true、participant 代號及 notes。spec 要有 reviewer 代號、對應原件行號 source 和 notes。先封存首用紀錄再提供規格，兩者不可共用受測人。工具只核對紀錄一致性，無法證明真人身分或是否真正讀懂原件。驗收時另核原始紀錄，不用自動化代填。

本人明確糾正才跑 `papercut.py log --surface script:example --summary "重複建立" --repro "同請求連送兩次" --correction-out cases`。把回傳的 PC 編號加入對應案例的 correction，審閱後固定新基準。observe 另傳 `--before <失敗版完整SHA> --commit <修補版完整SHA>`，須為同一 Git 歷史的祖先與目前 HEAD，兩版均需有列出的檔案，工作檔須逐位元組等於修補版。每次重跑同一觀察程式，舊版要失敗、新版要通過。最後用 `papercut.py resolve <PC編號> --commit <修補版完整SHA> --manifest ACCEPTANCE.json --baseline <指紋> --probe measure.py --report proof.json`，範圍含該糾正所有有效決策。手動產題只產生骨架，仍需對應可重跑的測試。
