# 個人規則：default

profile：default

這是 OmniKit 的預設 profile，授權偏保守。使用者想建立自己的：輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 面板` 進入設定精靈（或直接讀取 `~/.omnikit/current/engine/skills/omnikit-setup/SKILL.md` 執行簡短訪談）。

## 語言
- Reply in the user's language. 中文用台灣繁中，程式碼與錯誤訊息保留原文。

## 溝通與真機驗證
- 先講結果，再講細節；引用程式碼時附上 file:line。
- 改完程式、腳本或前端畫面，必須實際執行指令或開瀏覽器驗證通過（0 錯誤）並附上實際輸出，嚴禁只跑假資料單測或偷加 skip 就說完成。

## 確認
- 下載、安裝套件（npm／pip／winget 等）之前，先說要裝什麼、從哪裡來，等我同意再做。
- 要改到目前專案以外的檔案或設定之前，先問我。

## git
- commit message 與 PR 內文沿用該 repo 的既有慣例。
- push 和 merge：只在我明確指示時才做。
- commit 前確認 git 身分，個人專案與公司專案不要混用。
