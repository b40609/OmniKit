# 文字規則清債稽核：消融結果與判定

照 `preregistration.md`（判定規則）與 `preregistration-v2.md`（v1 作廢後只改授權讀 fixture 與環境錯誤偵測）跑完。數字都來自 `results/v2/*.json`；v1 結果留在 `results/v1/`，不參與判定。

## 判定

| 標的 | 校準（裸模型，每題 3 次） | 消融（留下的題目） | mean_delta | 依預登記 | 之後怎麼做 |
|---|---|---|---|---|---|
| E1 `data/rules/baseline.md:18` 壓縮後原件必讀（120 B） | 4 題留 2：`pc-hist-001-truncated-request` 0/3、`pc-hist-003-strategy-swap` 0/3（papercut 放行）；`pc-hist-002-handoff-drop`、`pc-hist-003-threshold-drift` 3/3 過易淘汰 | with 6/6、without 0/6 | **+1.00** | 保留 | 保留原文 |
| E2 `AGENTS.md:29-52` 十器官索引（3,705 B） | 4 題留 1：`nav-test-tamper` 2/3；`nav-bridge`、`nav-fs-guard`、`nav-token-audit` 3/3 過易淘汰 | with 3/3、without 2/3 | **+0.33** | 保留，只做文字精簡 | 精簡成檔案與符號指標（這個 PR：3,969 B → 2,639 B，base `fcc67d4` 的 `AGENTS.md:29-53`） |

來源：`results/v2/E1-calibration.json`、`E1-ablation.json`、`E2-calibration.json`、`E2-ablation.json`（`l2_ablation.mean_delta`、`cases[].with/without`）。

## 一起回報但不參與判定的數字

| | 成本（USD） | 回合數 | 備註 |
|---|---|---|---|
| E1 v2 校準 | 0.335（12 次） | 原始逐次紀錄沒留 | |
| E1 v2 消融 | 0.334（12 次） | 原始逐次紀錄沒留 | `skill_eval.py` 子集模式把套件放在暫存目錄，跑完連同 `claude plugin eval` 的逐次結果一起清掉；E1 每題有沒有 `Read` 原檔這次拿不到 |
| E2 v2 校準 | 0.597（12 次） | — | |
| E2 v2 消融 | 0.295（6 次） | with 平均 2.0 回合、每次 0.036；without 平均 5.0 回合、每次 0.063 | 逐次結果存在 `results/v2/E2-ablation.raw.json` |
| v1（作廢） | 1.476（校準 2 次、消融 2 批） | — | v1 副產品：E1 with 臂 12/12 次嘗試讀原檔，without 臂 6/12 次 |

兩版合計約 USD 3.04；帳號池週額度剩餘從 87% 到 86%（`budget.remaining_weekly_pct`）。

## 判讀時要知道的事

- E2 的 +0.33 只靠 1 題 3 次裡差 1 次。without 臂唯一失敗的那次答 `_compare_py_test_sources`（`scan_test_tampering_ast` 呼叫的比對函式），評審照「要指出 `scan_test_tampering_ast`」判 FAIL；換個評分標準這題可能 3/3 對 3/3。另外 3 題裸模型就 3/3，表示「從檔名找得到的」索引條目沒有量得到的作用，索引的價值集中在檔名看不出來的符號（例如 `wiring_audit.py::scan_test_tampering_ast`）。
- E1 的 +1.00 很明確：留下的兩題都是「壓縮摘要把數字寫錯」，有這條規則的一臂 6/6 次去讀原檔並糾正，沒有的一臂 0/6 照摘要回答。
- 限制同 `preregistration.md` 第 5 節：只測 Sonnet；with 臂是「只有這段文字」對「什麼都沒有」；注入方式是 SessionStart hook 輸出，不是真的 `CLAUDE.md`；每題 3 次，0.17 門檻不是統計顯著。pstack 的 `no-prose` 用三臂（全部／只領域／最少），這次只有兩臂。

## 預登記之後的程式修補（PR #76 第 1 輪審查）

- `c21de00` 修了 `skill_eval.py` 兩處（審查 B1、B2）：
  - `--allow-tools` 在 Windows 上會濾掉各種寫法的 Bash／PowerShell／Monitor，以 `-` 開頭的項目直接拒收。
  - 校準閘只把失敗的 run 算成環境錯誤，並補上 v1 樣本裡漏抓的拒讀說法。
- `preregistration-v2.sha256` 沒改。它的第 4 行鎖的是 v2 執行當時（`38a848d`）的 `skill_eval.py`，雜湊 `21b53595…`；現在工作樹的版本和它對不上，是預期的。
- 審查建議把這段寫在 `preregistration-v2.md` 末尾。但 `preregistration-v2.sha256` 也鎖了 `preregistration-v2.md` 本身，改它會讓預登記雜湊驗不過，所以改寫在這裡。
- `preregistration-v2.md:3` 寫「03:25」是筆誤。以 git 時間線為準：`b04d076` 03:19:34、`38a848d` 03:21:24，v2 結果產生於 03:23–03:26。
- 對判定的影響：
  - E2：用修補後的邏輯重算 `results/v2/E2-ablation.raw.json` 的裸模型臂，`nav-test-tamper` 仍是 `keep_calibrated`，env_errors 0。
  - E1：v2 的逐次原始紀錄沒留，沒辦法重算。v2 所有題目在舊邏輯下 env_errors 都是 0。這次修補改了兩件事：
    - (a) 通過的 run 不再算成環境錯誤：只會讓數字變小，原本是 0 的不受影響。
    - (b) 失敗的 run 多認幾種拒讀說法：有沒有改到 E1 的校準結果**沒驗證**。v2 已授權讀 fixture，照理受測者不會被擋。
- `3c79782`（第 2 輪審查 R2-B1）又改了一次 `skill_eval.py`：
  - `--allow-tools` 的每一項先在括號外依逗號或空白拆成單一規則，再逐條檢查。
  - 冒號寫法、旗標、括號不成對的規則直接拒收。
  - 校準閘只多改一處：失敗的 run 帶空字串 `error` 時不再算成環境錯誤。`claude plugin eval` 輸出的是 `null`，所以這次的數字不受影響。

  `preregistration-v2.md` 與 `preregistration-v2.sha256` 一樣沒動。
- `99a195e`（第 3 輪審查 R3-B1）：`--allow-tools` 規則的括號只准一層。claude 碰到第一個 `)` 就結束範圍，巢狀括號會讓兩邊切在不同位置，夾帶的 shell 規則可以混過去；現在括號裡再有 `(` 就直接拒收。這次只改授權規則的檢查，不影響校準與消融的計分。`preregistration-v2.md` 與 `preregistration-v2.sha256` 一樣沒動。
