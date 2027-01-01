# 將已結案的糾正保留成專案測試

只支援已在本機和 CI 執行 tests 目錄 unittest 或 pytest 的 Python 專案。先在範例副本驗證。沒有既有測試入口時先停下，不自行安裝掛鉤或改 CI。構想參考 cursor/plugins 6806285 的 correct，程式獨立撰寫。

依 同目錄 acceptance.md 的驗收流程完成 papercut 的修正前後驗證與 resolve。專案根目錄需有 ACCEPTANCE.json、原件與可單獨接收案例清單的觀察程式。只用可公開的範例輸入、欄位和期望值。不要把私有清單複製進其他專案。

在範例專案根目錄執行，將 SCRIPT 換成 OmniKit 的 engine/scripts/project_checks.py 絕對路徑，STATE 換成該次糾正的狀態目錄。

    python SCRIPT plan --state STATE --probe measure.py
    python SCRIPT enable --state STATE --probe measure.py --confirm pair
    python -m unittest discover -s tests
    python SCRIPT disable --confirm pair

plan 不寫檔，按出錯位置、實測類型和預期欄位分組，列出曾重開次數。只選本版、同一決策、舊版失敗新版通過且已結案的本人糾正。尚在重開的項目要重新驗證。相同欄位只是候選，需逐條核對根因。

先確認目前目錄、案例、輸入與觀察程式內容，取得逐項同意才執行 enable。它會先單跑一次，再以獨立檔案加入 tests。原有測試不覆寫。新測試只需 Python 標準庫、專案輸入和指紋固定的觀察程式，無需私有狀態。暫存目錄不能隔離惡意程式，僅可使用已審閱的觀察程式。用專案原命令確認實際收集，將測試和觀察程式一起納入專案後 CI 才會跑。disable 將該檔改為 .disabled 保留，不影響其他檢查。

### 重播歷史案例

在含完整 Git 歷史的 OmniKit 工作區將 OMNIKIT_REPLAY_131 設為 1，執行 pytest tests/test_project_checks.py。額外案例從 #131 的固定提交和父提交讀出 anti_rot.py，在隔離 Git 範例專案驗證短值與跨行兩種漏遮。輸入均為合成字串，不需要任何外部專案。
