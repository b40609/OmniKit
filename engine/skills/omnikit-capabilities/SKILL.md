---
name: omnikit-capabilities
description: 回答「做不到」「沒有工具」「沒辦法」「請你手動做」「還不能」前先用：清點本機 CLI（含 Git Bash 漏 .cmd 僅 PowerShell 找得到者）、各 agent MCP 與本機端點，對照 --help 與官方文件。問「你能不能 X」「有無辦法派給 Y」「有無工具做 Z」也用；一般改碼不觸發。Inventories local CLIs/MCP before claiming impossible.
---

# 能力清點：說做不到之前

「做不到、沒有工具、沒辦法、要你手動做、還不能」是要查證的主張，跟「不確定」一樣要先查，語氣再確定也一樣（安全底線的「說做不到之前」）。常見的錯是只看自己的工具清單、只在一種 shell 找指令、拿訓練資料當新工具的現況。常駐規則只留一句，完整檢查清單在這裡。下面的指令路徑都相對於這個 skill 的資料夾；`uv` 不在 PATH 時，用 `%LOCALAPPDATA%\Programs\uv\uv.exe`。

## 1. 清點這台有什麼

```
uv run scripts/run.py                 指令、各 agent 的 MCP、本機端點、建議
uv run scripts/run.py --cmd <名稱>    多找特定指令（可重複），例如 --cmd ffmpeg
uv run scripts/run.py --versions      加印每個指令的版本
```

它會標出容易誤判的情況：Git Bash 只會自動補 `.exe`，所以只有 `.cmd` 的指令（例如 `t3.cmd`）在 Bash 打 `t3` 找不到；在 PowerShell 跑或打完整檔名就好。還有裝好之後才加進 PATH、舊的行程看不到的指令，以及開著但還沒接進某個 agent 的本機 MCP 端點。它只看檔案、PATH 與本機連線，不印金鑰。

## 2. 問工具自己

對要用的指令跑 `--help`，子指令也跑（例如 `t3 thread start --help`）。清單沒列到的指令，用 `--cmd` 再找，或在 PowerShell 跑 `Get-Command <名稱>`、在 Bash 跑 `command -v <名稱>`，兩邊都找過才算找不到。

## 3. 查最新的官方文件或原始碼

新工具、新功能常比模型的訓練資料新，以官方文件為準，不以記憶為準：該工具的官方文件、repo 的 `docs/`、CHANGELOG、release notes，必要時讀原始碼（GitHub 用 `gh api` 或 `gh search code`）。同一件事常有 CLI、MCP、API 好幾種接法；自己的工具清單裡沒有，不代表其他接法也沒有。

## 看到 `t3 (ECONNREFUSED)`：T3 當時在重啟，不是沒裝

`/mcp` 或啟動訊息顯示 `t3 (ECONNREFUSED)`、`failed`，或工具清單少了 `mcp__t3__*`，多半是這段對話開的時候 T3 Code 正在重啟、更新或沒開（t3 MCP 跑在 T3 桌面程式裡，`http://127.0.0.1:3773/mcp`）。user scope 的 MCP server agent 不能自己重撥（`reconnect_session_connector` 會回 not a connector），一斷整段對話都沒有 T3 工具。處理順序：

1. 請使用者在這段對話打 `/mcp`，選 t3 按 Reconnect（這是非他不可的一步，一次講清楚）。
2. 同時改走 `t3 thread` CLI（`t3_cli` 管道；PowerShell 打 `t3`，Git Bash 打 `t3.cmd`）。CLI 每次都重新連線，T3 起來了就能用。不要回答「派不了」。

OmniKit 的 SessionStart hook（`engine/scripts/t3_watch.py`）會在開對話時檢查埠：連不上就把 T3 叫起來，並在 context 留一段同樣的提醒。

## 4. 回答

- 有路就直接做。要使用者動手的只有非他不可的步驟（帳號登入核准、付款、需要他拍板的決定，以及安全底線列的項目），而且一次講清楚。
- 先寫最省事、現在就能做的路（附指令），限制與沒實測的部分放後面。能做但還沒實測，寫「可以這樣做（未實測）」，不要寫成「還不能」。
- 查完還是做不到，寫明查了什麼（清點結果、跑過的 `--help`、文件網址）、卡在哪一步、還有什麼替代做法。
- 只是要先確認的事（安全底線「先確認才做」列的），問完由你做，不要變成請使用者手動做。
- 記憶、交接檔或舊回報裡的「做不到」只當線索，照上面重查過才沿用；要寫進去時附查證日期與查了什麼，不然下一個對話會連查都不查就停下來。
