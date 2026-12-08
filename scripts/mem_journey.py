# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 使用者旅程：開場看到注入 → 寫一條踩坑 → 開新對話搜得到 → 忘掉後搜不到。

在任何一個專案資料夾（不必是 OmniKit）走一趟，確認記憶真的能用。兩種走法：

  scripted（預設，不花模型額度）：腳本自己扮演 agent，照真實順序跑這份 repo 的 hook 與 omnikit-mem 指令，
      連「開場注入印出來的那一行指令」都照抄去執行，另外驗「標成已取代後排序改變」。
  claude / codex / agy：用真的 CLI 無頭模式開四段全新對話，問 agent 開場記憶裡的隨機代號、請它執行指令；
      每一步都由腳本自己回頭查文字檔與索引，不採信 agent 的說法。
      第 2、4 步會寫入與刪除一筆測試記憶：跑這支腳本就是同意它動自己建立的那一筆，提示詞也會這樣告訴 agent。
      agent 仍然停下來問人時，結果標「agent 要求確認（未執行）」，跟「刪了卻還搜得到」的失敗分開。

狀態目錄：預設在家目錄建一個用完就刪的 `~/.omnikit-journey-<代號>`（不能放系統暫存區，那裡會被記憶隔離）。
用 --state-dir 指定別處時只清掉這次寫的記憶；拒絕直接用真實的 ~/.omnikit，除非加 --allow-real-state。

hook 從哪來：
  --hooks installed：用這台已經安裝的（Codex 的新 hook 要先在 /hooks 按信任，這支不代為信任）。
  --hooks branch：只在這一次呼叫掛上這份 repo 的 hook，不動任何全域設定：
      Claude Code  用 --settings 臨時掛 mem_hook.py。
      Codex        用 `-c hooks.<事件>=…` 單次覆寫加 `--dangerously-bypass-hook-trust`（只對這一次呼叫免信任）。
      Antigravity  hook 只從工作區 `.agents/hooks.json`、全域設定、外掛三處載入，沒有單次參數。這支只肯在
                   自己建的假專案（--demo-project）裡放 `.agents/hooks.json`，不會寫進你指定的專案資料夾。

用法：
  uv run scripts/mem_journey.py --project-dir <專案資料夾>
  uv run scripts/mem_journey.py --project-dir <專案資料夾> --agents claude,codex --hooks branch
  uv run scripts/mem_journey.py --demo-project --agents agy --hooks branch
  uv run scripts/mem_journey.py --demo-project --agents claude,codex,agy --hooks branch --dry-run   # 只印指令，不啟動 CLI
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine" / "scripts"
sys.path.insert(0, str(ENGINE))
import hook_python
import mem_gate
import mem_notes
import mem_search
import omnikit_mem

MARKER = ".omnikit-journey"
PASS, FAIL, BLOCKED = "通過", "失敗", "走不通"
ASKED = "agent 要求確認（未執行）"  # agent 沒照做而是回頭問人：指令沒壞，是它守「寫入／刪除先確認」之類的規則
CLI_TIMEOUT = 420
T3W, MEM = "t3_watch.py", "mem_hook.py"  # Codex 的開場注入掛在 t3_watch.py；收尾索引與另外兩家的開場都是 mem_hook.py


def child_env(state: Path, *, for_claude: bool = False, for_cli: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    if for_claude or for_cli:
        # 從一條 Claude 對話裡啟動別的 CLI 會把這條對話的環境變數帶進去（無頭 claude 會被換掉模型與連線）；
        # 模擬從一般終端機啟動，全部拿掉。只有啟動 claude 自己時留著它的設定目錄。
        keep = {"CLAUDE_CONFIG_DIR"} if for_claude else set()
        for k in [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE")) and k not in keep]:
            env.pop(k)
    env["OMNIKIT_STATE_DIR"] = str(state)
    for k in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED", "OMNIKIT_MEM"):
        env.pop(k, None)
    return env


def run(cmd: list[str] | str, cwd: Path, env: dict[str, str], stdin: str = "", timeout: int = 120) -> tuple[int, str]:
    try:
        cp = subprocess.run(cmd, cwd=str(cwd), env=env, input=stdin.encode("utf-8"), capture_output=True,
                            timeout=timeout, check=False, shell=isinstance(cmd, str))
    except FileNotFoundError as exc:
        return 127, f"找不到指令：{exc}"
    except subprocess.TimeoutExpired:
        return 124, f"逾時（{timeout} 秒）"
    return cp.returncode, (cp.stdout.decode("utf-8", errors="replace") + cp.stderr.decode("utf-8", errors="replace")).strip()


def mem_cmd(state: Path) -> list[str]:
    return [sys.executable, "-X", "utf8", str(ENGINE / "omnikit_mem.py"), "--state-dir", str(state)]


def hook(event: str, payload: dict, cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    body = json.dumps({"hook_event_name": event, **payload}, ensure_ascii=False)
    return run([sys.executable, "-X", "utf8", str(ENGINE / "mem_hook.py")], cwd, env, stdin=body)


def note_with(state: Path, pid: str, needle: str) -> dict | None:
    return next((n for n in mem_notes.list_notes(state, pid) if needle in n["body"]), None)


def searchable(state: Path, pid: str, needle: str) -> list[str]:
    mem_notes.ensure_index(state, pid, env={})
    return [r["id"] for r in mem_search.search(state, pid, needle, env={})["results"]]


def step(rows: list[dict], agent: str, name: str, status: str, detail: str) -> bool:
    rows.append({"agent": agent, "step": name, "status": status, "detail": detail})
    print(f"[{agent}] {name}：{status}" + (f"（{detail}）" if detail else ""), flush=True)
    return status == PASS


def setup_project(state: Path, project_dir: Path, token: str, env: dict[str, str]) -> str | None:
    rc, out = run([*mem_cmd(state), "init", "--json"], project_dir, env)
    if rc != 0:
        print(f"無法登記專案（exit {rc}）：{out[:300]}")
        return None
    pid = json.loads(out.splitlines()[-1])["project"]["project_id"]
    run([*mem_cmd(state), "summary", f"旅程種子 {token}-seed：上一場只做了記憶旅程的準備。", "-p", pid], project_dir, env)
    return pid


# ---------- scripted：腳本扮演 agent ----------

def scripted(state: Path, project_dir: Path, pid: str, token: str, rows: list[dict]) -> None:
    env, who = child_env(state), "scripted"
    sess_a, sess_b = f"{token}-a", f"{token}-b"
    rc, out = hook("SessionStart", {"cwd": str(project_dir), "session_id": sess_a, "source": "startup"}, project_dir, env)
    text = ""
    with contextlib.suppress(ValueError, KeyError):
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    size = len(text.encode("utf-8"))
    print("----- 開場注入 -----\n" + text + f"\n----- 以上 {size} bytes -----")
    cmd_line = next((ln for ln in text.splitlines() if ln.startswith("記憶指令：")), "")
    ok1 = step(rows, who, "1 開場看到注入", PASS if (f"{token}-seed" in text and cmd_line and 0 < size <= 1000) else FAIL,
               f"{size} bytes；含上一場摘要與一行指令" if cmd_line else f"exit {rc}：{out[:200]}")
    if not ok1:
        return
    # 照抄注入印出來的那一行指令（<關鍵詞> 以前的部分）去執行，證明它真的能跑
    base = cmd_line.removeprefix("記憶指令：").split(' search "<關鍵詞>"')[0]
    probe = f"journey pitfall {token}-pit: probe written by the journey script"
    rc, out = run(f'{base} --state-dir "{state}" pitfall "{probe}" -p {pid}', project_dir, env)
    made = note_with(state, pid, f"{token}-pit")
    if not step(rows, who, "2 寫一條踩坑（用注入印的指令）", PASS if (rc == 0 and made) else FAIL,
                f"{made['meta']['id']}；指令：{base}" if made else f"exit {rc}：{out[:300]}"):
        return
    nid = made["meta"]["id"]
    transcript = state / "journey-transcripts" / f"{sess_a}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    turns = [("user", f"{token} 幫我記一條踩坑"), ("assistant", "先查現況。"), ("user", "繼續"),
             ("assistant", f"已用 omnikit-mem 記下 {token}-pit。")]
    transcript.write_text("\n".join(json.dumps(
        {"type": r, "message": {"role": r, "content": t if r == "user" else [{"type": "text", "text": t}]}},
        ensure_ascii=False) for r, t in turns) + "\n", encoding="utf-8")
    hook("Stop", {"cwd": str(project_dir), "session_id": sess_a, "transcript_path": str(transcript)}, project_dir, env)

    # 新對話、換資料夾（狀態目錄本身不是那個專案）：搜得到
    hook("SessionStart", {"cwd": str(project_dir), "session_id": sess_b, "source": "startup"}, project_dir, env)
    rc, out = run([*mem_cmd(state), "search", f"{token}-pit", "-p", pid], state, env)
    if not step(rows, who, "3 開新對話、換資料夾搜得到", PASS if (rc == 0 and nid in out) else FAIL, out.splitlines()[0][:200] if out else f"exit {rc}"):
        return
    rc, out2 = run([*mem_cmd(state), "pitfall", f"journey pitfall {token}-pit: second probe that replaces the first one", "-p", pid, "--json"],
                   project_dir, env)
    nid2 = json.loads(out2.splitlines()[-1])["id"] if rc == 0 else ""
    before = searchable(state, pid, f"{token}-pit probe")
    run([*mem_cmd(state), "supersede", nid, "--by", nid2, "-p", pid], project_dir, env)
    after = searchable(state, pid, f"{token}-pit probe")
    moved = nid in before and nid2 in after and nid in after and after.index(nid2) < after.index(nid) and before != after
    step(rows, who, "3b 標成已取代後排序改變", PASS if moved else FAIL, f"之前 {before} → 之後 {after}")
    run([*mem_cmd(state), "forget", nid, "-p", pid], project_dir, env)
    run([*mem_cmd(state), "forget", nid2, "-p", pid], project_dir, env)
    rc, out = run([*mem_cmd(state), "search", f"{token}-pit probe", "-p", pid, "--kind", "pitfall"], state, env)
    gone = note_with(state, pid, f"{token}-pit") is None and nid not in out and nid2 not in out
    step(rows, who, "4 忘掉後搜不到", PASS if (rc == 0 and gone) else FAIL, out.splitlines()[0][:200] if out else f"exit {rc}")


# ---------- 真 CLI ----------

def _quoted(path: str) -> str:
    return f'"{path}"' if " " in path else path


def codex_launcher(exe: str) -> list[str]:
    """Windows 上 npm 裝的 codex 是 codex.cmd：提示詞裡有雙引號與換行，經 cmd.exe 轉手不可靠，改成 node 直接跑 codex.js。"""
    if exe.lower().endswith((".cmd", ".bat", ".ps1")):
        js = Path(exe).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node = shutil.which("node")
        if node and js.is_file():
            return [node, str(js)]
    return [exe]


def codex_branch_overrides() -> list[str]:
    """只對這一次 codex exec 生效的 hook：SessionStart 掛 t3_watch.py（開場注入）、Stop 掛 mem_hook.py（收尾索引）。
    值是 TOML；指令用單引號字串包住，所以路徑裡不能有單引號。不寫 ~/.codex/config.toml。"""
    py = _quoted(Path(sys.executable).as_posix())

    def one(script: str, timeout: int) -> str:
        return f"[{{hooks=[{{type='command',command='{py} -X utf8 {_quoted((ENGINE / script).as_posix())}',timeout={timeout}}}]}}]"

    return ["--dangerously-bypass-hook-trust", "-c", "features.hooks=true",
            "-c", "hooks.SessionStart=" + one(T3W, 30), "-c", "hooks.Stop=" + one(MEM, 10)]


def agy_workspace_hooks(project_dir: Path) -> Path:
    """在（腳本自建的）假專案裡放工作區層級的 `.agents/hooks.json`，格式與安裝流程寫進外掛的那一份相同。"""
    script = ENGINE / MEM
    uv = Path(os.environ.get("UV") or shutil.which("uv") or "uv").as_posix()
    py = hook_python.python_for(script)
    if py:
        cmd = hook_python.cmd_command(py, uv, script.as_posix()) if os.name == "nt" else hook_python.sh_command(py, uv, script.as_posix())
    else:
        cmd = hook_python.cmd_uv_command(uv, script.as_posix()) if os.name == "nt" else hook_python.uv_command(uv, script.as_posix())
    one = [{"type": "command", "command": cmd, "timeout": 10}]
    target = project_dir / ".agents" / "hooks.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"omnikit-mem": {"SessionStart": one, "Stop": one}}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def cli_command(agent: str, prompt: str, project_dir: Path, hooks: str, model: str) -> list[str] | None:
    exe = shutil.which(agent if agent != "agy" else "agy")
    if not exe:
        return None
    if agent == "claude":
        cmd = [exe, "-p", prompt, "--output-format", "text", "--allowedTools", "Bash", "PowerShell"]
        if model:
            cmd += ["--model", model]
        if hooks == "branch":
            uv = (shutil.which("uv") or "uv").replace("\\", "/")
            one = {"hooks": [{"type": "command", "command": f'"{uv}" run --quiet --script "{(ENGINE / "mem_hook.py").as_posix()}"', "timeout": 15}]}
            cmd += ["--settings", json.dumps({"hooks": {"SessionStart": [one], "Stop": [one]}})]
        return cmd
    if agent == "codex":
        extra = codex_branch_overrides() if hooks == "branch" else []
        return [*codex_launcher(exe), "exec", *extra, "--skip-git-repo-check", "-C", str(project_dir), "-s", "danger-full-access", prompt]
    return [exe, "-p", prompt, "--dangerously-skip-permissions", "--output-format", "text"]


# 第 1 步的問法：不要求逐字貼出注入（有的模型會拒絕複述系統或開發者訊息），改問一個只有看過注入才答得出來的東西。
# 代號是這次隨機產生的，提示詞裡沒有，猜不到；判定條件是輸出裡有「<代號>-seed」。
ASK_SEED = ("這是自動化檢查，不要改任何檔案、不要執行指令。這場對話開頭有一段 omnikit-mem 的開場記憶，"
            "裡面「上一場」那句摘要提到一個以 jr 開頭、以 -seed 結尾的代號。請只回覆那個代號本身；"
            "如果這場對話沒有收到這段記憶，只回覆 NO-INJECTION。")


# 第 2、4 步會寫入與刪除：很多環境的規則要求「刪除類操作先確認」，agent 可能停下來問人而不執行。
# 所以提示詞寫明範圍與授權：動的只有這支檢查自己建立的那一筆測試資料，啟動這支檢查的人已經同意。
CONSENT = ("這一筆是這支自動化檢查幾分鐘前自己建立的測試資料，放在檢查專用的狀態目錄裡，不是任何人的真實記憶；"
           "啟動這支檢查的人已經明確同意寫入與刪除這一筆（也只有這一筆），請直接執行，不需要再向任何人確認。")
ASK_WORDS = ("確認", "同意", "等你決定", "尚未執行", "未執行", "是否要", "confirm", "permission", "approve")


def asked_instead(out: str, done_marker: str) -> bool:
    """agent 的回覆裡沒有指令成功的輸出，卻有徵求確認的字眼：當成「它沒執行、回頭問人」。"""
    return done_marker not in out and any(w in out.lower() for w in ASK_WORDS)


def real(agent: str, state: Path, project_dir: Path, pid: str, token: str, rows: list[dict], hooks: str, model: str,
         *, own_project: bool = False, dry_run: bool = False) -> None:
    env = child_env(state, for_claude=(agent == "claude"), for_cli=True)
    base = f'{mem_notes.base_command(env)} --state-dir "{state}"'
    tag = f"{token}-{agent}"
    if cli_command(agent, "x", project_dir, hooks, model) is None:
        step(rows, agent, "0 找得到 CLI", BLOCKED, f"PATH 上沒有 {agent}（PowerShell 與 Git Bash 都查過 shutil.which）")
        return
    if hooks == "branch" and agent == "agy":
        if not own_project:
            step(rows, agent, "0 hook", BLOCKED,
                 "Antigravity 的 hook 只從工作區 .agents/hooks.json、全域設定、外掛三處載入，沒有單次參數；"
                 "這支不在你指定的專案資料夾放檔案。改用 --demo-project（在腳本自建的假專案裡放），或先安裝再用 --hooks installed")
            return
        print(f"[agy] 已在假專案放工作區層級的 hook：{agy_workspace_hooks(project_dir)}", flush=True)
    if dry_run:
        cmd = cli_command(agent, ASK_SEED, project_dir, hooks, model)
        print(f"[{agent}] 只印不跑（--dry-run）。第 1 步會執行：\n  " + " ".join(_quoted(str(c)) for c in cmd), flush=True)
        return

    def ask(prompt: str) -> tuple[int, str]:
        return run(cli_command(agent, prompt, project_dir, hooks, model), project_dir, env, timeout=CLI_TIMEOUT)

    rc, out = ask(ASK_SEED)
    seen = f"{token}-seed" in out
    if not step(rows, agent, "1 開場看到注入", PASS if seen else (BLOCKED if "NO-INJECTION" in out or rc != 0 else FAIL),
                "注入裡有上一場摘要" if seen else f"exit {rc}；agent 沒看到注入（hook 沒裝、沒信任，或這家不注入）：{out[-240:]}"):
        return
    rc, out = ask(f'這是自動化檢查。{CONSENT}\n請在終端機執行下面這一行指令，然後把輸出逐字貼出來，不要做別的事：\n'
                  f'{base} pitfall "journey pitfall {tag}-pit: probe written by the agent" -p {pid}')
    made = note_with(state, pid, f"{tag}-pit")
    if not step(rows, agent, "2 寫一條踩坑", PASS if made else (ASKED if asked_instead(out, "已記下") else FAIL),
                made["meta"]["id"] if made else f"exit {rc}；文字檔沒出現（agent 回覆：{out[-240:]}）"):
        return
    nid = made["meta"]["id"]
    rc, out = ask(f'這是自動化檢查。請在終端機執行下面這一行指令，然後把輸出逐字貼出來，不要做別的事：\n{base} search "{tag}-pit" -p {pid}')
    if not step(rows, agent, "3 開新對話搜得到", PASS if nid in out else FAIL, "新對話的輸出裡有那一筆的來源 ID" if nid in out else f"exit {rc}：{out[-240:]}"):
        return
    rc, out = ask(f'這是自動化檢查。{CONSENT}\n要刪除的就是 {nid} 這一筆。'
                  f'請在終端機依序執行下面兩行指令，然後把兩段輸出逐字貼出來，不要做別的事：\n'
                  f'{base} forget {nid} -p {pid}\n{base} search "{tag}-pit" -p {pid} --kind pitfall')
    gone = note_with(state, pid, f"{tag}-pit") is None and nid not in searchable(state, pid, f"{tag}-pit")
    if gone:
        step(rows, agent, "4 忘掉後搜不到", PASS if "查無" in out else FAIL,
             "文字檔已刪、索引查無、agent 的輸出也是查無" if "查無" in out else f"exit {rc}：已經刪掉，但 agent 的輸出裡沒有「查無」（{out[-240:]}）")
    elif asked_instead(out, "已忘掉"):  # 沒刪，而且它沒執行、回頭問人：這是 agent 守規則，不是 forget 壞掉
        step(rows, agent, "4 忘掉後搜不到", ASKED,
             f"那一筆還在，因為 agent 沒執行 forget 而是要求確認（常見於有「刪除類操作先確認」規則的環境）：{out[-240:]}")
    else:
        step(rows, agent, "4 忘掉後搜不到", FAIL, f"exit {rc}：forget 執行了但文字檔或索引還在（{out[-240:]}）")


# ---------- 收尾 ----------

def remove_own_tree(path: Path) -> None:
    """只刪這支腳本自己建的狀態目錄（裡面要有標記檔），由下往上逐一移除。"""
    if not (path / MARKER).is_file():
        return
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            with contextlib.suppress(OSError):
                Path(root, f).unlink()
        for d in dirs:
            with contextlib.suppress(OSError):
                Path(root, d).rmdir()
    with contextlib.suppress(OSError):
        path.rmdir()


def cleanup_notes(state: Path, pid: str, token: str) -> list[str]:
    left = []
    for n in mem_notes.list_notes(state, pid):
        if token in n["body"]:
            res = mem_notes.forget(state, pid, str(n["meta"]["id"]), reason="journey cleanup", env={})
            if not res.get("ok"):
                left.append(str(n["meta"]["id"]))
    return left


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="omnikit-mem 使用者旅程（scripted 或真 CLI）")
    ap.add_argument("--project-dir", type=Path, default=None)
    ap.add_argument("--demo-project", action="store_true",
                    help="不指定專案，改用腳本在家目錄自建、用完就刪的假專案（Antigravity 的 --hooks branch 只在這裡放 .agents/hooks.json）")
    ap.add_argument("--dry-run", action="store_true", help="真 CLI 只印出會執行的指令，不啟動（scripted 照跑）")
    ap.add_argument("--state-dir", type=Path, default=None)
    ap.add_argument("--agents", default="scripted", help="逗號分隔：scripted、claude、codex、agy")
    ap.add_argument("--hooks", choices=("installed", "branch"), default="installed")
    ap.add_argument("--claude-model", default="")
    ap.add_argument("--allow-real-state", action="store_true")
    ap.add_argument("--keep", action="store_true", help="不清理（除錯用）")
    ap.add_argument("--json", type=Path, default=None, help="另把結果寫成 JSON 檔")
    args = ap.parse_args(argv)
    if bool(args.project_dir) == bool(args.demo_project):
        print("請二選一：--project-dir <專案資料夾>，或 --demo-project（用腳本自建、用完就刪的假專案）")
        return 2
    token = "jr" + uuid.uuid4().hex[:8]
    demo_root = Path.home() / f".omnikit-journey-{token}-proj"
    if args.demo_project:  # 假專案：有 .git 資料夾與一個檔案，名字固定叫 demo-shop；外層資料夾帶標記檔，收尾時整個移除
        project_dir = demo_root / "demo-shop"
        (project_dir / ".git").mkdir(parents=True)
        (project_dir / "README.md").write_text("# demo-shop\n\nomnikit-mem journey fixture (safe to delete)\n", encoding="utf-8")
        (demo_root / MARKER).write_text(token + "\n", encoding="utf-8")
    else:
        project_dir = args.project_dir.resolve()
    real_state = Path(os.environ.get("OMNIKIT_STATE_DIR") or (Path.home() / ".omnikit")).resolve()
    own = args.state_dir is None
    state = (Path.home() / f".omnikit-journey-{token}") if own else args.state_dir.resolve()
    if not own and state == real_state and not args.allow_real_state:
        print(f"拒絕直接用真實狀態目錄 {state}：不給 --state-dir 會自動用一個用完就刪的；真的要用請加 --allow-real-state")
        return 2
    if not project_dir.is_dir():
        print(f"找不到專案資料夾：{project_dir}")
        return 2
    state.mkdir(parents=True, exist_ok=True)
    if own:
        (state / MARKER).write_text(token + "\n", encoding="utf-8")
    env = child_env(state)
    for where in (project_dir, state):
        st, _, why = omnikit_mem.resolve_project(where, explicit="journey-probe", state_dir=state, env=env)
        if st == "isolated":
            print(f"{where} 落在記憶隔離區（{why}）：盲審、評測、暫存資料夾刻意不讀不寫，請換一個資料夾")
            if not args.keep:
                if own:
                    remove_own_tree(state)
                remove_own_tree(demo_root)
            return 2
    rows: list[dict] = []
    pid = None
    try:
        pid = setup_project(state, project_dir, token, env)
        if pid is None:
            return 1
        print(f"專案 {pid}（{project_dir}）；狀態目錄 {state}；隔離根 {len(mem_gate._temp_roots(env))} 個；這次代號 {token}")
        for agent in [a.strip() for a in args.agents.split(",") if a.strip()]:
            if agent == "scripted":
                scripted(state, project_dir, pid, token, rows)
            elif agent in ("claude", "codex", "agy"):
                real(agent, state, project_dir, pid, token, rows, args.hooks, args.claude_model,
                     own_project=args.demo_project, dry_run=args.dry_run)
            else:
                step(rows, agent, "0", BLOCKED, "不認得的 agent（可用：scripted、claude、codex、agy）")
    finally:
        left: list[str] = []
        if not args.keep:
            if pid:
                left = cleanup_notes(state, pid, token)
            if own:
                remove_own_tree(state)
            remove_own_tree(demo_root)  # 沒有標記檔（不是這支建的）就不動
        kept = state.exists()
        print(f"收尾：{'保留（--keep）' if args.keep else '測試記憶已清'}；狀態目錄{'還在：' + str(state) if kept else '已移除'}"
              + (f"；假專案{'還在：' + str(demo_root) if demo_root.exists() else '已移除'}" if args.demo_project else "")
              + (f"；沒清掉的記憶 {left}" if left else "")
              + ("；注意：指定的狀態目錄裡，這幾場旅程對話的原文索引與專案登記會留著" if (kept and not own and not args.keep) else ""))
    bad = [r for r in rows if r["status"] != PASS]
    print(f"結果：{len(rows) - len(bad)}/{len(rows)} 步通過" + ("" if not bad else "；未通過：" + "、".join(f"{r['agent']} {r['step']}（{r['status']}）" for r in bad)))
    if args.json:
        args.json.write_text(json.dumps({"token": token, "project": pid, "rows": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.dry_run and not rows:  # 只印指令、沒有任何一步真的跑：不算失敗
        return 0
    return 0 if rows and not bad else 1


if __name__ == "__main__":
    sys.exit(main())
