# 七條路：工具或方案要怎麼接進來

找到候選工具，或要提方案時，不要只在「直接用／Fork 改薄／自寫」三條路之間挑一條。照下面七條路在同一張表並排比較。

七條路由上往下排，越往下要長期維護的程式越多。選了下面的路，就要寫明上面幾條為什麼不行。

## 七條路

| 代號 | 名稱 | 一句定義 | 什麼時候用 | 維護成本 | 退出成本 |
|---|---|---|---|---|---|
| R0 | 不做、延後、沿用既有 | 不新增依賴；需求先擱著，或用手上的東西滿足 | 收益不明、既有物勉強夠用 | 0 | 0 |
| R1 | 原樣用加設定（含釘版） | 不改程式碼，只調設定與參數 | 預設行為接近需求。很多「它做不到」其實只是「預設值不是我要的」 | 低，只追版本 | 低 |
| R2 | 官方擴充點 | 走上游正式的 plugin、hook、skill、MCP、subclass、API，不碰上游原始碼 | 上游有穩定、有文件的擴充介面，改動落得進去 | 低到中 | 低到中 |
| R3 | 薄轉接層 | 自己這側包一層 adapter，把外部工具的語意翻成自己的 | 預期日後會換掉，或同一個依賴在很多地方被呼叫 | 中 | 最低 |
| R4 | 回饋上游加暫時補丁 | 改動先送上游 PR；等合併期間用補丁頂著 | 改動對上游也有用，而且上游活躍 | 合併前要追，合併後趨近 0 | 0 |
| R5 | 複製進來自己擁有 | 把外部原始碼複製進自己的 repo，從此自己維護；整包分家的 hard fork 是極端版 | 只用到一小段，或一定要深度改 | 中到最高（看範圍） | 中到高 |
| R6 | 參考設計自寫 | 只借設計與模式，自己從頭寫；clean-room 是因授權問題而做的嚴格版 | 核心差異化，或現成工具都有不能接受的缺口 | 高 | 看自己的設計 |

可以組合，例如「R2 加 R3」，在比較表裡寫成一列。

R4 的補丁每一條都要附上游 PR 連結，或寫明什麼條件成立就拿掉（退場條件）。很多 hard fork 一開始沒打算分家，是 fork 沒人追上游、慢慢漂移成的。

## 兩道門檻（不過就淘汰，不進比較）

- **G1 授權相容**：不相容的只剩 R0 或嚴格的 clean-room。
- **G2 供應鏈可信**：確認是真的上游（不是個人 fork 或仿冒名）、還有人維護，也看遞移依賴。

## 五條比較軸（每條路逐項填）

1. **核心差異化**：這是不是讓我們跟別人不一樣的地方？是核心就往 R5、R6 走；是公用設施就停在 R0 到 R3。
2. **改動落點**：需要的改動能不能落在設定或擴充點內？要改多少？
3. **上游健康**：上游活不活躍？收不收 PR？
4. **長期擁有成本**：誰維護？多久同步一次？補丁有幾條？
5. **退出成本**：日後換掉或回到上游要付出多少？退出成本高的路，搭配 R3 包一層。

星數不是判斷軸，它只代表熱門。「跟既有自製物重疊」也不是拒絕理由：新的更好就升級或取代。

## 比較表範本

| 路 | G1 | G2 | 核心差異化 | 改動落點 | 上游健康 | 長期擁有成本 | 退出成本 | 結論 |
|---|---|---|---|---|---|---|---|---|
| R0 |  |  |  |  |  |  |  |  |
| R1 |  |  |  |  |  |  |  |  |
| … |  |  |  |  |  |  |  |  |

不適用的路寫一句為什麼不適用，不要整列省略。

## 用語提醒

Thoughtworks Technology Radar 的 Adopt／Trial／Assess／Hold，以及 OmniKit 名冊卡片的 `status`，講的都是「成熟度或信心夠不夠」。七條路講的是「要怎麼接進來」。兩件事分開寫，不要混用。

雜訊基準的由來：2026-11-13 試跑（`data/evals/2026-11-13-web-sources-WR1.md`），挑戰者的工具 6 次只被叫用 1 次，評審卻判它 4 勝 1 負，表示同一個設定每次跑出來的差異就足以分出勝負；因此第 2 層一律混入現任自己跟自己比的組當雜訊基準。

## 一手出處

- 修補順序由好到壞：[Brave patching](https://github.com/brave/brave-core/blob/master/docs/patching_and_chromium_src.md)；補丁要寫存在理由：[Electron patches](https://github.com/electron/electron/blob/main/docs/development/patches.md)
- 先設定、再擴充、很少需要 fork：[Kubernetes extend](https://kubernetes.io/docs/concepts/extend-kubernetes/)；out-of-tree 是 false economy：[Linux kernel](https://docs.kernel.org/process/1.Intro.html)
- 依賴的檢查、抽象、隔離與小量複製：[Russ Cox, Our Software Dependency Problem](https://research.swtch.com/deps)；必要性與供應鏈：[OpenSSF Concise Guide](https://best.openssf.org/Concise-Guide-for-Evaluating-Open-Source-Software)
- 轉接層：[Azure Anti-corruption Layer](https://learn.microsoft.com/en-us/azure/architecture/patterns/anti-corruption-layer)；複製進來自己擁有：[shadcn/ui](https://ui.shadcn.com/docs)
- hard fork 多由 fork 漂移而成：[Zhou, Vasilescu, Kästner, ICSE 2020](https://www.cs.cmu.edu/~shuruiz/paper/icse20-hardfork.pdf)
- 核心與公用設施：[Fowler, UtilityVsStrategicDichotomy](https://martinfowler.com/bliki/UtilityVsStrategicDichotomy.html)；長期擁有成本：[Brooker, Do I want to own this?](https://brooker.co.za/blog/2024/03/04/mousetrap/)；退出成本：[GDS Service Standard 11](https://www.gov.uk/service-manual/service-standard/point-11-choose-the-right-tools-and-technology)
