# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""omnikit-dispatch 的入口：找到 OmniKit repo，再交給 engine/scripts/dispatch.py。

用法（路徑相對於這個 skill 的資料夾）：
  uv run scripts/run.py brief --task <類型> [--author-class <類別>] [--desc <說明>] [--track]   單步選路：這個任務該用的主路由、最多 1 個備援與 log 樣板
                                             （<= 1,500 bytes；預設不寫檔，--track 才記 pending 給 log --from-brief 用）
  uv run scripts/run.py show                 套上這台 profile 之後的整張分派表，開頭附本週 Claude 用量（要看全貌或跳過原因時才用）
  uv run scripts/run.py log --task ... --class ... --thinking ... --verdict ...   記一行委派紀錄（Schema v2）
  uv run scripts/run.py log --from-brief <brief_id> --verdict ...                 照 brief --track 的紀錄帶入欄位並自動算耗時
  （t3_cli 管道不經過這個腳本：在 PowerShell 直接跑 t3 thread start，見 SKILL.md）
  uv run scripts/run.py stats [--mode both|raw|clean]   去噪模型良率（Wilson 95% CI）、原始通過率與試行判定
  uv run scripts/run.py backfill-audit [--json]         唯讀對帳舊紀錄回溯投影與原 log 零寫改雜湊驗證
  uv run scripts/run.py usage                本週 Claude 用量（狀態列快照）
"""
import json
import os
import sys
from pathlib import Path


def repo_root():
    """找 OmniKit repo：優先看 OMNIKIT_HOME；次看連結解析（若落在 ~/.omnikit/current 則優先轉回 config.json 的開發 repo）；
    最後看 ~/.omnikit/config.json。"""
    env = os.environ.get("OMNIKIT_HOME")
    if env and (Path(env) / "data" / "omnikit.yaml").exists():
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data" / "omnikit.yaml").exists():
            if parent.name == "current" and (parent.parent / "config.json").is_file():
                try:
                    cfg_repo = Path(json.loads((parent.parent / "config.json").read_text(encoding="utf-8-sig"))["repo"])
                    if (cfg_repo / "data" / "omnikit.yaml").exists():
                        return cfg_repo
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            return parent
    state = Path(os.environ.get("OMNIKIT_STATE_DIR") or (Path.home() / ".omnikit"))
    for candidate_fn in (
        lambda: Path(json.loads((state / "config.json").read_text(encoding="utf-8-sig"))["repo"]),
        lambda: state / "current",
    ):
        try:
            cand = candidate_fn()
            if (cand / "data" / "omnikit.yaml").exists():
                return cand
        except (OSError, ValueError, KeyError, TypeError):
            pass
    sys.exit("找不到 OmniKit repo：請把環境變數 OMNIKIT_HOME 設成 repo 根目錄")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(repo_root() / "engine" / "scripts"))
    import dispatch
    # 參數原樣轉給 dispatch.main：brief、show、log、stats、backfill-audit、usage、agy 等子指令都在那邊定義
    return dispatch.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
