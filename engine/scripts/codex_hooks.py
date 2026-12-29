# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""在 Codex 的 ~/.codex/config.toml 註冊 OmniKit 的 hook：Stop 的開新對話提醒（session_nudge.py）、
說做不到查證（claim_check.py）、完工宣稱檢查（done_check.py）與跨對話記憶增量索引（mem_hook.py），
SessionStart 的 T3 MCP 斷線防護（t3_watch.py，順帶注入記憶開場），PreCompact 的防壓縮失真錨點（anti_rot.py）
與記憶壓縮前保底（mem_compact_hook.py），以及 PreToolUse 的確定性護欄（harness_hooks.py，matcher 只收 Bash 與
apply_patch：Q18 兩級護欄，Codex 的 PreToolUse 只認 deny，ask 會被判失敗並照樣執行，所以第二級在 Codex 一律 deny）。
每支各寫成一段 [[hooks.<事件>]]，可以分開加、分開拿掉。

寫進 config.toml 而不是 hooks.json：同一層兩種都有時 Codex 每次啟動都會警告，
而 config.toml 常已有別的工具寫的 [hooks]。Python 沒有保留格式的 TOML 寫入器（tomlkit 會重排表格），
所以用文字附加或刪掉一段，寫入前用 tomllib 比對：解析結果必須剛好是「原設定加上或拿掉這個 hook」，
否則不寫、直接失敗。

Codex 在 Windows 上用 `pwsh -NoProfile -Command <command>` 跑 hook，所以指令前面要加 PowerShell 的 `&`。
2026-11-29 起腳本只用標準函式庫時改用直譯器絕對路徑直接跑（見 hook_python.py）：Windows 寫成 pwsh 的
`if ([System.IO.File]::Exists(<直譯器>)) { & <直譯器> -S -P -c <啟動碼> <腳本> } else { & <uv> run … }`，其他平台寫成 sh 的 `if [ -x … ]`，
直譯器之後被移除也會自動退回 uv run，不會讓 hook 壞掉。
Codex 的新 hook 或改過的 hook 要使用者信任後才會執行（CLI 輸入 /hooks，桌面版在設定的 Hooks），
這裡不代為信任。安裝紀錄的 codex_hooks 記加了哪幾支；--uninstall 只移除紀錄裡有的。

用法：uv run engine/scripts/codex_hooks.py [--config <config.toml>] [--record <install-record.json>] [--uninstall]
"""
import argparse
import copy
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

import delegation_gate
import homes
import hook_python
from claude_allow import (
    ANTIROT,
    CLAIM,
    DELEGATION,
    DONE,
    HARNESS,
    HOOK_NAMES,
    MEM,
    MEMC,
    NUDGE,
    OUTPUT_BUDGET,
    RECORD,
    ROOT,
    T3W,
    is_ours,
    load,
    save,
)
from fsretry import flaky, retry  # 防毒短暫鎖住檔案時等一下再試（FR-34）

SCRIPTS = (NUDGE, CLAIM, T3W, DONE, ANTIROT, MEM, MEMC, HARNESS, OUTPUT_BUDGET)  # OmniKit 在 Codex 註冊的 hook，照這個順序寫（新的加在後面，舊設定不用重排）
EVENTS = {NUDGE: "Stop", CLAIM: "Stop", T3W: "SessionStart", DONE: "Stop", ANTIROT: "PreCompact", MEM: "Stop", MEMC: "PreCompact",
          HARNESS: "PreToolUse", OUTPUT_BUDGET: "Stop"}
TIMEOUTS = {NUDGE: 10, CLAIM: 10, T3W: 30, DONE: 15, ANTIROT: 10, MEM: 10, MEMC: 10, HARNESS: 10, OUTPUT_BUDGET: 10}
# Codex 的 matcher 是對 tool_name 的 regex：Bash 涵蓋 shell 與 unified exec（exec_command），apply_patch 是改檔／刪檔
# 額外的派工群組獨立安裝和移除，不改舊有九支的 matcher 與信任索引。
ALL_EVENTS = {**EVENTS, DELEGATION: "PreToolUse"}
ALL_TIMEOUTS = {**TIMEOUTS, DELEGATION: 10}
MATCHERS = {HARNESS: "^(?:Bash|apply_patch)$", DELEGATION: delegation_gate.MATCHER}
MARKS = {script: f"# OmniKit：{HOOK_NAMES[script]}（install.ps1 加入、uninstall.ps1 移除）" for script in (*SCRIPTS, DELEGATION)}
MARK = MARKS[NUDGE]


def command_line(script: str):
    return re.compile(r"^command\s*=.*" + re.escape(script) + r".*$", re.MULTILINE)


COMMAND_LINE = command_line(NUDGE)
HEADER = re.compile(r"^\s*\[")
def group_line(event: str):
    return re.compile(r"^\s*\[\[\s*hooks\." + event + r"\s*\]\]\s*$")


GROUP = group_line("Stop")
PARTS = re.compile(r'"([^"]+)" run --quiet --script "([^"]+)"')
# 2026-12 以前退回 uv run 時寫成 `& [ ! -f … ] || …`：sh 語法前面加了 pwsh 的 &，兩種 shell 都是語法錯誤，hook 不會執行
_BROKEN_PREFIX = "& [ "
_PWSH_UV = re.compile(r"; & '((?:[^']|'')+)' run --quiet --script ")
_PWSH_SCRIPT = re.compile(r"^'((?:[^']|'')+)'|^\"([^\"]+)\"")
_SCRIPT_MARKER = "run --quiet --script "


def script_of(command: str) -> str | None:
    """hook 指令裡的腳本路徑：舊的 uv run 寫法，以及直譯器寫法（pwsh、sh）退回 uv run 的那段。"""
    if m := PARTS.search(command):
        return m[2]
    _, sep, rest = command.partition(_SCRIPT_MARKER)
    if not sep:
        return None
    if command.removeprefix("& ").startswith(("if ([System.IO.File]::Exists(", "if (-not [System.IO.File]::Exists(")):
        m = _PWSH_SCRIPT.match(rest)
        if not m:
            return None
        return m[1].replace("''", "'") if m[1] is not None else m[2]
    lex = shlex.shlex(rest, posix=True, punctuation_chars=";")
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        tok = lex.get_token()
    except ValueError:
        return None
    return None if not tok or tok == ";" else tok


def still_valid(old: str, new: str) -> bool:
    """舊指令的 uv 還在、腳本路徑也一樣就不改：指令一變，Codex 就要使用者重新信任。
    git hook 與 install.ps1 可能跑到不同支 uv，不能每次都換成當下這支。
    直譯器寫法同理：腳本一樣、舊指令的直譯器還在就不改（指令裡本來就會退回 uv run）；
    從 uv run 換成直譯器寫法則要改（只改這一次，之後直譯器還在就不再動）。
    兩種 shell 都跑不起來的舊退回寫法一律要改，留著等於沒有護欄。"""
    if old.startswith(_BROKEN_PREFIX):
        return False
    o_script, n_script = script_of(old), script_of(new)
    if not o_script or o_script != n_script:
        return False
    old_py, new_py = hook_python.direct_python(old), hook_python.direct_python(new)
    if old_py:
        return Path(old_py).exists()
    if new_py:
        return False
    if m := _PWSH_UV.search(old):
        return Path(m[1].replace("''", "'")).exists()
    o = PARTS.search(old)
    return bool(o) and Path(o[1]).exists()


def codex_command(script: str, scripts_root: Path | None = None, *, header_root: Path | None = None) -> str:
    """Codex 的 hook 指令：能直接跑就用直譯器（指令內先檢查、不在就退回 uv run），否則用這個平台的 shell 寫法跑 uv run。"""
    path = (scripts_root or (ROOT / "engine" / "scripts")) / script
    py = hook_python.python_for((header_root / script) if header_root is not None else path)
    uv = Path(os.environ.get("UV") or shutil.which("uv") or "uv").as_posix()
    if not py:
        make_uv = hook_python.pwsh_uv_command if os.name == "nt" else hook_python.uv_command
        return make_uv(uv, path.as_posix())
    make = hook_python.pwsh_command if os.name == "nt" else hook_python.sh_command
    return make(py, uv, path.as_posix())


def toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # JSON 字串的跳脫寫法也是合法的 TOML basic string


def event_groups(doc: dict, event: str) -> list:
    return doc.get("hooks", {}).get(event, [])


def stop_groups(doc: dict) -> list:
    return event_groups(doc, "Stop")


def without(doc: dict, script: str = NUDGE) -> dict:
    """預期的移除結果：拿掉這支 hook，變空的 group、事件、hooks 一併拿掉。"""
    doc = copy.deepcopy(doc)
    event = ALL_EVENTS[script]
    groups = [{**g, "hooks": [h for h in g.get("hooks", []) if not is_ours(h, script)]}
              for g in event_groups(doc, event)]
    groups = [g for g in groups if g["hooks"]]
    if groups:
        doc["hooks"][event] = groups
    elif event in doc.get("hooks", {}):
        del doc["hooks"][event]
        if not doc["hooks"]:
            del doc["hooks"]
    return doc


def checked(new: str, expected: dict) -> str:
    if tomllib.loads(new) != expected:
        raise ValueError("改完的 config.toml 解析結果跟預期不同")
    return new


def add(text: str, command: str, script: str = NUDGE) -> str | None:
    """回傳改好的內容；已是最新就回傳 None。uv 不見了或 repo 換位置時，只換掉 command 那一行。"""
    doc = tomllib.loads(text)
    event, timeout = ALL_EVENTS[script], ALL_TIMEOUTS[script]
    ours = [h for g in event_groups(doc, event) for h in g.get("hooks", []) if is_ours(h, script)]
    if ours and all(h.get("command") == command or still_valid(h.get("command", ""), command) for h in ours):
        return None
    expected = copy.deepcopy(doc)
    if ours:
        for g in event_groups(expected, event):
            for h in g.get("hooks", []):
                if is_ours(h, script):
                    h["command"] = command
        return checked(command_line(script).sub(lambda _: f"command = {toml_str(command)}", text), expected)
    group: dict = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
    matcher_line = ""
    if script in MATCHERS:
        group = {"matcher": MATCHERS[script], **group}
        matcher_line = f"matcher = {toml_str(MATCHERS[script])}\n"
    expected.setdefault("hooks", {}).setdefault(event, []).append(group)
    block = (f'{MARKS[script]}\n[[hooks.{event}]]\n{matcher_line}\n[[hooks.{event}.hooks]]\ntype = "command"\n'
             f'command = {toml_str(command)}\ntimeout = {timeout}\n')
    return checked((text.rstrip("\n") + "\n\n" if text.strip() else "") + block, expected)


def remove(text: str, script: str = NUDGE) -> str | None:
    """拿掉這支 hook 所在的 [[hooks.<事件>.hooks]] 表；group 因此變空就連 [[hooks.<事件>]] 標頭一起拿掉。"""
    doc = tomllib.loads(text)
    group = group_line(ALL_EVENTS[script])
    if not any(is_ours(h, script) for g in event_groups(doc, ALL_EVENTS[script]) for h in g.get("hooks", [])):
        return None
    expected = without(doc, script)
    lines = text.split("\n")
    pattern = command_line(script)
    cmd = next((i for i, line in enumerate(lines) if pattern.match(line)), None)
    if cmd is None:
        raise ValueError(f"找不到 {script} 的 command 那一行")
    start = max(i for i in range(cmd) if HEADER.match(lines[i]))
    end = next((i for i in range(cmd + 1, len(lines)) if HEADER.match(lines[i])), len(lines))
    while end - 1 > cmd and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1  # 後面的空行與下一個表上方的註解留給下一個表
    # 候選：連同最近的 [[hooks.Stop]] 標頭（與上方的 OmniKit 註解）一起拿掉；或只拿掉 hooks 表
    # group 標頭到下一個表頭之間的鍵（matcher 等）是這個 group 自己的，一起拿掉；Codex 信任時寫的 [hooks.state."…"]
    # 就算插在 matcher 與 [[hooks.PreToolUse.hooks]] 中間也不受影響（R1 D6）
    def own_keys(g: int) -> set[int]:
        nxt = next((i for i in range(g + 1, len(lines)) if HEADER.match(lines[i])), len(lines))
        while nxt - 1 > g and (not lines[nxt - 1].strip() or lines[nxt - 1].lstrip().startswith("#")):
            nxt -= 1  # 下一個表上方的空行與註解留給它
        return set(range(g + 1, nxt))

    drops = [set(range(start, end)) | {g} | ({g - 1} if g and lines[g - 1] == MARKS[script] else set()) | own_keys(g)
             for g in range(start - 1, -1, -1) if group.match(lines[g])]
    drops.append(set(range(start, end)))
    for drop in drops:
        for i in sorted(drop):  # 每段拿掉的行，連同前面的空行一起拿掉
            while i - 1 >= 0 and i - 1 not in drop and not lines[i - 1].strip():
                i -= 1
                drop.add(i)
        new = "\n".join(line for i, line in enumerate(lines) if i not in drop)
        new = new.rstrip("\n") + "\n" if new.strip() else ""
        try:
            return checked(new, expected)
        except (ValueError, tomllib.TOMLDecodeError):
            continue
    raise ValueError(f"找不到能安全拿掉 {script} 的寫法")


def read(path: Path) -> tuple[str, str]:
    raw = path.read_bytes().decode("utf-8-sig") if path.exists() else ""
    return raw.replace("\r\n", "\n"), ("\r\n" if "\r\n" in raw else "\n")


def write(path: Path, text: str, newline: str, *, bom: bool | None = None) -> None:
    if bom is None:
        has_bom = False
        if path.is_file() and not homes.is_link_or_reparse(path):
            try:
                has_bom = retry(path.read_bytes).startswith(b"\xef\xbb\xbf")
            except OSError:
                has_bom = False
    else:
        has_bom = bool(bom)
    clean = text.lstrip("\ufeff")
    payload = clean.replace("\n", newline).encode("utf-8-sig" if has_bom else "utf-8")
    retry(path.write_bytes, payload)


def selftest() -> int:
    cmd = '& "C:/uv.exe" run --quiet --script "C:/OmniKit/engine/scripts/session_nudge.py"'
    base = 'model = "x"\n\n[[hooks.Interrupt]]\n\n[[hooks.Interrupt.hooks]]\ntype = "command"\ncommand = "bun"\n'
    ours = add(base, cmd)
    assert add(ours, cmd) is None and remove(ours) == base  # 重跑不重複，移除後還原
    assert remove(add("", cmd)) == "" and remove(base) is None
    # Codex 信任時寫的 hooks.state 插在中間或後面：只拿掉我們的，其他留著
    trust = '[hooks.state."k"]\ntrusted_hash = "sha256:1"\n'
    mid = remove(ours.replace("[[hooks.Stop]]\n", "[[hooks.Stop]]\n\n" + trust))
    assert tomllib.loads(mid) == tomllib.loads(base + "\n" + trust)
    assert remove(ours + "\n# 別的工具\n" + trust) == base + "\n# 別的工具\n" + trust
    # 舊的 uv 不見了：只改 command 那一行；舊的 uv 還在就不改
    moved = add(ours, cmd.replace("C:/uv.exe", "D:/uv.exe"))
    assert sum(a != b for a, b in zip(ours.split("\n"), moved.split("\n"))) == 1
    alive = add(base, cmd.replace("C:/uv.exe", Path(sys.executable).as_posix()))
    assert add(alive, cmd) is None and add(alive, cmd.replace("C:/OmniKit", "D:/OmniKit")) is not None
    # 原本就有別人的 Stop hook：各自保留
    other = base + '\n[[hooks.Stop]]\n\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "other"\n'
    assert len(stop_groups(tomllib.loads(add(other, cmd)))) == 2 and remove(add(other, cmd)) == other
    shared = remove(ours + '\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "extra"\n')
    assert stop_groups(tomllib.loads(shared)) == [{"hooks": [{"type": "command", "command": "extra"}]}]
    # inline 陣列寫法無法安全附加：失敗，不寫
    try:
        add('hooks.Stop = [{ hooks = [{ type = "command", command = "x" }] }]\n', cmd)
        raise AssertionError("inline 寫法應該失敗")
    except tomllib.TOMLDecodeError:
        pass
    # 兩支 OmniKit hook（提醒與說做不到查證）各一段：分開加、分開拿掉，順序不影響
    claim = cmd.replace(NUDGE, CLAIM)
    both = add(ours, claim, CLAIM)
    assert MARKS[CLAIM] in both and add(both, claim, CLAIM) is None and add(both, cmd) is None
    assert len(stop_groups(tomllib.loads(both))) == 2
    assert remove(both, CLAIM) == ours and remove(remove(both), CLAIM) == base
    only_claim = remove(both)
    assert MARK not in only_claim and MARKS[CLAIM] in only_claim
    assert [h["command"] for g in stop_groups(tomllib.loads(only_claim)) for h in g["hooks"]] == [claim]
    assert remove(base, CLAIM) is None
    # SessionStart 的 T3 MCP 斷線防護：寫成 [[hooks.SessionStart]]、timeout 30，跟 Stop 的分開加、分開拿掉
    t3w = cmd.replace(NUDGE, T3W)
    three = add(both, t3w, T3W)
    assert "[[hooks.SessionStart]]" in three and add(three, t3w, T3W) is None
    assert [h["timeout"] for g in event_groups(tomllib.loads(three), "SessionStart") for h in g["hooks"]] == [30]
    assert len(stop_groups(tomllib.loads(three))) == 2 and remove(three, T3W) == both
    assert remove(remove(remove(three), CLAIM), T3W) == base
    # Stop 的完工宣稱檢查：第三段 Stop，timeout 15，跟其他 hook 分開加、分開拿掉
    done = cmd.replace(NUDGE, DONE)
    four = add(three, done, DONE)
    assert MARKS[DONE] in four and add(four, done, DONE) is None and len(stop_groups(tomllib.loads(four))) == 3
    assert [h["timeout"] for g in stop_groups(tomllib.loads(four)) for h in g["hooks"] if DONE in h["command"]] == [15]
    assert remove(four, DONE) == three and remove(remove(remove(remove(four, DONE)), CLAIM), T3W) == base
    # PreCompact 的防壓縮失真錨點落盤：獨立 [[hooks.PreCompact]]、timeout 10，分開加與移除
    antirot = cmd.replace(NUDGE, ANTIROT)
    five = add(four, antirot, ANTIROT)
    assert "[[hooks.PreCompact]]" in five and MARKS[ANTIROT] in five and add(five, antirot, ANTIROT) is None
    assert [h["timeout"] for g in event_groups(tomllib.loads(five), "PreCompact") for h in g["hooks"]] == [10]
    assert remove(five, ANTIROT) == four
    # 跨對話記憶：Stop 的增量索引（mem_hook.py）與 PreCompact 的壓縮前保底（mem_compact_hook.py）各一段；
    # 兩支檔名互不為子字串，加與移除都不會動到對方，也不會動到同事件的其他 hook
    mem_cmd, memc_cmd = cmd.replace(NUDGE, MEM), cmd.replace(NUDGE, MEMC)
    six = add(five, mem_cmd, MEM)
    assert MARKS[MEM] in six and add(six, mem_cmd, MEM) is None and len(stop_groups(tomllib.loads(six))) == 4
    seven = add(six, memc_cmd, MEMC)
    assert MARKS[MEMC] in seven and add(seven, memc_cmd, MEMC) is None and add(seven, mem_cmd, MEM) is None
    assert [h["command"] for g in event_groups(tomllib.loads(seven), "PreCompact") for h in g["hooks"]] == [antirot, memc_cmd]
    assert remove(seven, MEMC) == six and remove(six, MEM) == five
    assert [h["command"] for g in event_groups(tomllib.loads(remove(seven, MEM)), "PreCompact") for h in g["hooks"]] == [antirot, memc_cmd]
    assert MEM not in MEMC and MEMC not in MEM and set(SCRIPTS) == set(EVENTS) == set(TIMEOUTS)
    # PreToolUse 的確定性護欄（Q18）：獨立 [[hooks.PreToolUse]]、matcher 只收 Bash 與 apply_patch、timeout 10，分開加與移除
    harness = cmd.replace(NUDGE, HARNESS)
    guarded = add(five, harness, HARNESS)
    pre = event_groups(tomllib.loads(guarded), "PreToolUse")
    assert "[[hooks.PreToolUse]]" in guarded and MARKS[HARNESS] in guarded and add(guarded, harness, HARNESS) is None
    assert [g.get("matcher") for g in pre] == ["^(?:Bash|apply_patch)$"]
    assert [h["timeout"] for g in pre for h in g["hooks"]] == [10]
    assert remove(guarded, HARNESS) == five and remove(add(base, harness, HARNESS), HARNESS) == base
    assert remove(add(seven, harness, HARNESS), HARNESS) == seven and remove(add(seven, harness, HARNESS), MEMC) == add(six, harness, HARNESS)
    # 信任紀錄插在 matcher 與 [[hooks.PreToolUse.hooks]] 中間：matcher 是 group 自己的鍵，跟著拿掉，信任紀錄留著（R1 D6）
    matcher_line = f"matcher = {toml_str(MATCHERS[HARNESS])}\n"
    wedged = add(base, harness, HARNESS).replace(matcher_line, matcher_line + "\n" + trust)
    assert tomllib.loads(remove(wedged, HARNESS)) == tomllib.loads(base + "\n" + trust)
    # 使用者自己的 PreToolUse group（帶自己的 matcher）留著：只拿掉我們的
    theirs = '\n[[hooks.PreToolUse]]\nmatcher = "^Bash$"\n\n[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "their-guard"\n'
    mixed = add(base + theirs, harness, HARNESS)
    assert len(event_groups(tomllib.loads(mixed), "PreToolUse")) == 2 and remove(mixed, HARNESS) == base + theirs
    # 防毒短暫鎖住 config.toml（FR-34）：等一下再試，寫進去的內容與換行照原本的
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config.toml"
        with flaky(Path, "write_bytes", times=2, match=lambda p, *_: p == config) as st:
            write(config, ours, "\r\n")
        assert st.calls == 3 and st.waits == [0.25, 0.5] and read(config) == (ours, "\r\n")
        # 帶 UTF-8 BOM 的 config.toml：讀取時剝離 BOM 以利 tomllib 解析，寫回時自動保留原本 BOM 與 CRLF
        bom_cfg = Path(tmp) / "bom-config.toml"
        bom_orig = b'\xef\xbb\xbf# custom\r\nmodel = "x"\r\n'
        bom_cfg.write_bytes(bom_orig)
        bom_txt, bom_nl = read(bom_cfg)
        assert not bom_txt.startswith("\ufeff") and bom_nl == "\r\n"
        bom_added = add(bom_txt, cmd)
        assert bom_added is not None
        write(bom_cfg, bom_added, bom_nl)
        assert bom_cfg.read_bytes().startswith(b"\xef\xbb\xbf") and b"\r\n" in bom_cfg.read_bytes()
        bom_removed = remove(read(bom_cfg)[0])
        assert bom_removed is not None
        write(bom_cfg, bom_removed, bom_nl)
        assert bom_cfg.read_bytes() == bom_orig
    print("codex_hooks selftest OK")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return selftest()
    parser = argparse.ArgumentParser()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    parser.add_argument("--config", type=Path, default=home / "config.toml")
    parser.add_argument("--record", type=Path, default=RECORD)
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--include-delegation", action="store_true", help="一併安裝獨立的新派工護欄")
    args = parser.parse_args()

    try:
        return apply(args)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        print(f"沒有改動 {args.config}：{e}。請手動處理 [[hooks.Stop]]、[[hooks.SessionStart]]、[[hooks.PreCompact]]、[[hooks.PreToolUse]] 裡的 {'、'.join(SCRIPTS)}。", file=sys.stderr)
        return 1


def plan(text: str, scripts, scripts_root: Path | None = None, *,
         header_root: Path | None = None,
         script_roots: dict[str, Path] | None = None) -> tuple[str, list[tuple[str, str | None, str]]]:
    """算出要寫的內容與變動清單 [(腳本, 舊的腳本路徑或 None, 新的腳本路徑)]，不寫檔；預覽與實際套用共用這一份。"""
    changes = []
    for script in scripts:
        root = script_roots.get(script, scripts_root) if script_roots else scripts_root
        command = codex_command(script, root, header_root=header_root)
        new = add(text, command, script)
        if new is None:
            continue
        old = next((h.get("command", "") for g in event_groups(tomllib.loads(text), ALL_EVENTS[script])
                    for h in g.get("hooks", []) if is_ours(h, script)), None)
        changes.append((script, None if old is None else script_of(old) or old, script_of(command) or command))
        text = new
    return text, changes


def describe(changes, config: Path) -> list[str]:
    """變動清單的說明，一支一行；指令一變 Codex 就要重新信任，所以連腳本路徑一起印。"""
    lines = []
    for script, old, new in changes:
        if old is None:
            what = f"新增 Codex hook（{HOOK_NAMES[script]}）：{new}"
        elif old == new:
            what = f"更新 Codex hook 指令（{HOOK_NAMES[script]}，腳本路徑不變）：{new}"
        else:
            what = f"變更 Codex hook 路徑（{HOOK_NAMES[script]}）：{old} -> {new}"
        lines.append(f"{what} @ {config}（要在 Codex 重新信任）")
    return lines


def names(scripts) -> str:
    return "、".join(HOOK_NAMES[s] for s in scripts)


def apply(args: argparse.Namespace, *, keep_empty: bool = False) -> int:
    if args.uninstall and homes.has_link_in_path(args.config):
        print(f"略過移除 Codex hook：{args.config} 或其上層目錄為符號連結／junction，避免跨出邊界。")
        return 0
    record = load(args.record)
    text, newline = read(args.config)
    if args.uninstall:
        recorded = record.get("codex_hooks") or []
        # 舊版的紀錄只有提醒 hook；認不得的內容也當成提醒 hook
        wanted = [s for s in (*SCRIPTS, DELEGATION) if s in recorded] or ([NUDGE] if recorded else [])
        removed = []
        for script in wanted:
            # 各目錄共用安裝紀錄。沒寫入此腳本的設定檔（例如安裝時因語法錯誤略過）不必解析。
            if script not in text:
                continue
            new = remove(text, script)
            if new is not None:
                text = new
                removed.append(script)
        if not removed:
            print("沒有要移除的 Codex hook。")
            return 0
        if text or keep_empty:
            write(args.config, text, newline)
        else:
            args.config.unlink()  # 裝之前沒有這個檔，只剩 OmniKit 加的那段
        print(f"已移除 Codex 的 hook：{names(removed)}")
        return 0

    if not args.config.parent.exists():
        print("沒有 Codex 的設定資料夾，略過 Codex 的 hook。")
        return 0
    scripts = (*SCRIPTS, DELEGATION) if getattr(args, "include_delegation", False) else SCRIPTS
    text, changes = plan(text, scripts, getattr(args, "scripts_root", None),
                         script_roots=getattr(args, "script_roots", None))
    added = [script for script, _, _ in changes]
    if not added:
        print("Codex 的 OmniKit hook 已是最新。")
        return 0
    write(args.config, text, newline)
    record["codex_hooks"] = list(dict.fromkeys([*(record.get("codex_hooks") or []), *added]))
    save(args.record, record, backup=False)
    print(f"已註冊或更新 Codex 的 hook：{names(added)}。Codex 要信任後才會執行：CLI 輸入 /hooks，桌面版到設定的 Hooks。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
