# 改 sweep.py 之後：召回基準

為什麼：2026-12-07 實機翻車（L1 跑滿 9 組，GitHub 關鍵字 6 組 0 筆、萬星龍頭被擠出前 5 名）之後，改管道、排序或輸出都要用同一份題組前後各量一次，用數字證明沒退化。

`scripts/recall_bench.json` 三題固定關鍵字與龍頭清單（龍頭在跑舊版之前定案、星數用 gh api 實測）：量化交易引擎（翻車真題）、架構圖／diagram-as-code 工具、LLM 評測框架。指標：GitHub 關鍵字 0 筆組數（出錯的組另計）、龍頭 recall（精簡清單、任何印出、原始列，以及**同量**：每組只看印出順序前 10 個＋related 前 10 名）、印出的 repo 與論文數、實戰派／官方網域命中、限速事件（每組每管道最多 1 次，退避後重試成功也算）與耗時；run 的 JSON 記 sweep.py 的 sha256。

```
uv run scripts/recall_bench.py run --sweep <舊版 sweep.py> --label A --out <暫存資料夾>
uv run scripts/recall_bench.py run --sweep scripts/sweep.py --label B --out <暫存資料夾>
uv run scripts/recall_bench.py compare <暫存資料夾>/A.json <暫存資料夾>/B.json --out <成績單.md>
uv run scripts/recall_bench.py history <帳本.json>...
```

- 兩版不要同時跑（共用 GitHub 每分鐘 30 次的 REST 搜尋限額）；`--pace` 預設組間停 25 秒。
- 舊版用另一個 checkout 或 `git show <commit>:engine/skills/omnikit-research/scripts/sweep.py > 暫存檔`，路徑指過去。
- 沒退化才合併：三題龍頭 recall（精簡清單）不下降、GitHub 關鍵字 0 筆組數不上升、限速次數不暴增。同量 recall 下降的題目要在報告寫明原因（新版印得多，只看精簡清單會偏向新版；2026-12-07 R1 審查）。
- 成績單另列「channels 印出位元組」：召回升高不能只靠無限加量；印出量比上一版多超過一倍，要在報告寫明換到了什麼。
- 外部服務（Exa、HN、GitHub 排名）每次結果會浮動，差距在 1 到 2 個龍頭以內的不算數，重跑一次再判斷。
