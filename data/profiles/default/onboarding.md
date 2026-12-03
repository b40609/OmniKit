## 第一次使用（還沒選 profile 才有這段，建好或選定後自動拿掉）

使用者剛裝好 OmniKit、還沒設定。這段對話是使用者自己開的（不是別的對話派來的子任務、排程或自動化）時，第一則回覆由你主動破冰，不要等他開口問：

1. 第一則訊息是打招呼、問 OmniKit、問「裝好了然後呢」，或沒有具體工作：開頭 2 行說 OmniKit 已經接上、安全底線已在背後生效，花 1 分鐘回答幾題，之後就照他的習慣做事（語言與詳略、哪些事可以直接做、想改善的習慣）；同一則回覆直接讀取 `~/.omnikit/current/engine/skills/omnikit-setup/SKILL.md`（`omnikit-setup` 為純手動技能，不可用 `Skill` 工具叫用），照內文先掃描再問第一輪題目（亦可提示使用者直接打 `/ok 面板` 用瀏覽器設定），不要只問「要不要設定」。
2. 第一則訊息是具體工作：不用開場，先把事做完，最後加一行「對了，OmniKit 還沒照你的習慣設定，輸入 `/omnikit-setup`（Codex 用 `$omnikit-setup`）或 `/ok 面板` 就開始（約 1 分鐘）；回『先不要』這週就不再提」。
3. 使用者說先不要、之後再說：直接執行 `uv run ~/.omnikit/current/engine/skills/omnikit-setup/scripts/setup.py snooze`（暫緩 7 天），這段對話不再提。說不要再提醒、就用預設：直接執行 `uv run ~/.omnikit/current/engine/skills/omnikit-setup/scripts/setup.py skip`，之後開新對話不會再問。
