"""評估 skill 各腳本共用：找到 OmniKit repo、讀名冊、輸出 JSON。"""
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
            if parent.name == "current":
                if (parent.parent / "config.json").is_file():
                    try:
                        cfg_repo = Path(json.loads((parent.parent / "config.json").read_text(encoding="utf-8-sig"))["repo"])
                        if (cfg_repo / "data" / "omnikit.yaml").exists():
                            return cfg_repo
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                sys.stderr.write(
                    f"警告：目前落在乾淨參照副本 {parent}（config.json 無有效 repo 欄位），請在開發倉庫執行 uv run engine/scripts/sync.py sync\n"
                )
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


ROOT = repo_root()
_ENGINE_SCRIPTS = ROOT / "engine" / "scripts"
if not _ENGINE_SCRIPTS.is_dir():
    _ENGINE_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(_ENGINE_SCRIPTS))
import validate  # 共用名冊的讀取與驗證


def lab_root():
    """omnikit-lab：私有實驗庫，放待評草稿（pending 卡）、評估漏斗與歷史評測產物（2026-12-08 定案 Q4、Q7）。
    環境變數 OMNIKIT_LAB 指到 lab 根目錄（底下要有 data/）才用；沒設或找不到回傳 None，只看公開名冊。"""
    env = os.environ.get("OMNIKIT_LAB")
    if env and (Path(env) / "data").is_dir():
        return Path(env)
    return None


LAB = lab_root()
# 評估漏斗（data/funnel）：有 lab 就讀寫 lab 的；沒有就是 repo 的（公開倉不 commit，新結果請搬去 lab）
FUNNEL = (LAB or ROOT) / "data" / "funnel"
# 待評草稿放哪：有 lab 就是 lab 的 data/tools（公開名冊的 validate.py 擋 pending 卡）
DRAFT_TOOLS = (LAB or ROOT) / "data" / "tools"


def lab_tools(known_slots):
    """lab 裡的工具卡：{id: 卡片}，每張多一個 lab: True。沒設 lab 就是空的。
    格式不對、id 跟檔名不同或列了名冊沒有的槽位的卡，印到 stderr 後略過。"""
    if LAB is None:
        return {}
    check_tool = validate.validator("tool.schema.json")
    out = {}
    for path in sorted((LAB / "data" / "tools").glob("*.yaml")):
        try:
            doc = validate.load_yaml(path)
        except Exception as e:  # noqa: BLE001 — 一張壞卡不該讓整份彙整停掉
            sys.stderr.write(f"略過 lab 卡（讀不懂）：{path.name}：{str(e).splitlines()[0]}\n")
            continue
        problems = [e.message for e in check_tool.iter_errors(doc)] if isinstance(doc, dict) else ["不是物件"]
        if not problems and doc["id"] != path.stem:
            problems.append(f"id「{doc['id']}」跟檔名不同")
        if not problems and (unknown := [s for s in doc["slots"] if s not in known_slots]):
            problems.append(f"名冊沒有這些槽位：{'、'.join(unknown)}")
        if problems:
            sys.stderr.write(f"略過 lab 卡：{path.name}：{'；'.join(problems)[:200]}\n")
            continue
        out[doc["id"]] = {**doc, "lab": True}
    return out


def roster():
    """公開名冊；設了 OMNIKIT_LAB 時再併入 lab 的卡（同 id 以公開名冊為準）。"""
    errors, data = validate.check(ROOT / "data")
    if errors:
        sys.exit("名冊驗證失敗，先修正：\n" + "\n".join(f"- {e}" for e in errors))
    for tid, card in lab_tools({s["id"] for s in data["slots"]}).items():
        data["tools"].setdefault(tid, card)
    return data


def card_summary(tool):
    keys = ("id", "name", "status", "slots", "url", "reason", "trigger_when", "decided_at", "trial_until", "notes")
    return {k: tool[k] for k in keys if k in tool}


def emit(doc):
    utf8_stdout()
    print(json.dumps(doc, ensure_ascii=False, indent=2))


def utf8_stdout():
    # 自我測試會把 stdout 換成 StringIO，它沒有 reconfigure
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def utf8_stdio():
    """確保 Windows 環境下 stdin/stdout/stderr 皆為 UTF-8，不因 cp950/cp1252 亂碼。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
