---
name: omnikit
description: OmniKit 總選單：驗收、交接、破局、體檢、面板等，回編號就做（簡寫 /ok）。
argument-hint: "[驗收|交接|破局|體檢|瘦身|面板|預覽|調研|分派|設定|清點|診斷|卡關]"
disable-model-invocation: true
---

# OmniKit 選單（`/omnikit`）

`/omnikit`（Codex：`$omnikit`）與 `/ok`（Codex：`$ok`）是同一個入口。選單、路由與錯誤恢復只寫在 [../ok/SKILL.md](../ok/SKILL.md)，這裡不重抄，兩個入口才不會各長一份選單。

使用者這次的參數：$ARGUMENTS

1. 讀取同一層資料夾的 `../ok/SKILL.md`。所有 agent 一律直接讀檔，不可用 `Skill` 工具叫用 `ok`（它是純手動技能，Claude Code 的 `Skill` 工具會拒絕）。
2. 照那份檔案的規則做，把它內文的 `$ARGUMENTS` 換成上面這串參數；它寫「使用者已主動輸入 `/ok`」的地方，同樣適用於 `/omnikit`。

## 錯誤恢復

| 失敗情境 | 處理方式 |
|---|---|
| 讀不到 `../ok/SKILL.md`（例如只複製了這個資料夾） | 改讀 `~/.omnikit/current/engine/skills/ok/SKILL.md`；仍找不到就自己跑 `uv run --python '>=3.11,<3.15' "$HOME/.omnikit/current/engine/scripts/doctor.py"`，回報「OmniKit skills 沒同步完整」與它列出的失敗項，然後停下 |
