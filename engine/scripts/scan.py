# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 掃描：列出這台電腦的 agent 環境，給 omnikit-setup 訪談用。輸出 JSON。

只看存在與否、名稱與版本：不輸出金鑰、token、環境變數的值，規則檔只算行數、不輸出內容，
MCP 只列名稱。版本號是執行各工具的 --version 拿到的；agent 本身不執行，只看設定目錄與 PATH。

另外列出名冊的領域（訪談第 1 題的選項），並依線索預選：專案資料夾裡的檔名（只看檔名，不讀內容）、
上次訪談寫的背景、上次選過的領域。預選只是建議，使用者可以改。

用法：
  uv run engine/scripts/scan.py [--project <專案資料夾>]
  uv run engine/scripts/scan.py --selftest
"""
import argparse
import fnmatch
import getpass
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import profiles  # 這台選的 profile
import validate  # 讀模組檔

# OmniKit 接得上的 agent（sync.py 會設定的）；其他的只回報有沒有裝
SUPPORTED = {"claude-code", "codex", "antigravity"}

# id、名稱、設定目錄（相對家目錄，任一個存在就算）、指令（任一個在 PATH 上就算）
AGENTS = [
    ("claude-code", "Claude Code", (".claude",), ("claude",)),
    ("codex", "Codex", (".codex",), ("codex",)),
    ("antigravity", "Antigravity", (".gemini/config", ".gemini/antigravity"), ("agy", "antigravity")),
    ("gemini-cli", "Gemini CLI", (".gemini",), ("gemini",)),
    ("copilot-cli", "GitHub Copilot CLI", (".copilot",), ("copilot",)),
    ("cursor", "Cursor", (".cursor",), ("cursor",)),
    ("windsurf", "Windsurf", (".codeium/windsurf",), ("windsurf",)),
    ("opencode", "OpenCode", (".config/opencode",), ("opencode",)),
    ("kiro", "Kiro", (".kiro",), ("kiro",)),
]

# 各 agent 的全域規則檔（相對家目錄）；Antigravity 與 Gemini CLI 共用 GEMINI.md
RULES = {"claude-code": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "antigravity": ".gemini/GEMINI.md",
         "gemini-cli": ".gemini/GEMINI.md"}

# 各 agent 讀的全域 skills 資料夾（相對家目錄）。Antigravity 不讀 ~/.agents/skills（.agents/skills 只在專案資料夾裡有效）：
# App、IDE 與 CLI 共用 ~/.gemini/config/skills，IDE 另外讀舊的 ~/.gemini/antigravity/skills，CLI 另外讀
# ~/.gemini/antigravity-cli/skills 與 ~/.gemini/skills（https://antigravity.google/docs/skills.md，2026-11-17）
SKILLS = {"claude-code": [".claude/skills"], "codex": [".agents/skills", ".codex/skills"],
          "antigravity": [".gemini/config/skills", ".gemini/antigravity/skills", ".gemini/antigravity-cli/skills",
                          ".gemini/skills"]}

TOOLS = ["git", "node", "uv", "gh", "pwsh"]
# install.ps1 會裝在 %LOCALAPPDATA%\Programs\<tool> 且不改 PATH 的 CLI 工具（不對 IDE/GUI 名稱走此退路）
PROGRAMS_FALLBACK_TOOLS = {"uv", "gh", "gitleaks"}

GENERIC_USERS = {"user", "admin", "administrator", "owner", "pc", "default"}


def run_version(path, *args):
    """執行指令拿版本，回傳（第一行輸出, 錯誤）。"""
    try:
        r = subprocess.run([str(path), *(args or ("--version",))], check=False, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e).rstrip("。")
    if r.returncode != 0:
        return None, f"exit {r.returncode}"
    lines = (r.stdout or r.stderr).strip().splitlines()
    return (lines[0].strip()[:100] if lines else ""), None


def git_user_name(which=shutil.which, run=run_version):
    git = which("git")
    if not git:
        return None
    name, _ = run(git, "config", "--global", "user.name")
    return name or None


def slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:30].strip("-")


def suggest_name(git_name, login, taken):
    """profile 名稱建議：git 的名字或登入帳號轉成小寫英數；太通用或撞到現有的就不建議。"""
    for raw in (git_name, login):
        s = slug(raw)
        if s and s not in GENERIC_USERS and s not in taken and profiles.NAME.match(s):
            return s
    return None


def names_in(folder):
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))


def _win_json_path(raw):
    """Antigravity skills.json 在 Windows 會寫成 /C:/Users/...，轉回本機 Path。"""
    s = str(raw or "").strip()
    if len(s) >= 4 and s[0] == "/" and s[1].isalpha() and s[2:4] == ":/":
        s = s[1:]
    return Path(s)


def antigravity_skills_from_manifest(home, *, strict=False):
    """讀取 ~/.gemini/config/skills.json 原生參照的 skill 目錄（扣除 exclude）。"""
    manifest = home / ".gemini" / "config" / "skills.json"
    if not manifest.is_file():
        return []
    try:
        doc = json.loads(manifest.read_bytes().decode("utf-8-sig"))
        if not isinstance(doc, dict) or not isinstance(doc.get("entries", []), list):
            raise TypeError("skills.json 格式不符")
    except (OSError, ValueError, TypeError):
        if strict:
            raise
        return []
    found = set()
    entries_raw = doc.get("entries") if isinstance(doc, dict) else None
    for entry in entries_raw if isinstance(entries_raw, list) else []:
        raw_p = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(raw_p, str) or not raw_p.strip():
            if strict:
                raise ValueError("skills.json 缺少目錄")
            continue
        raw_excl = entry.get("exclude")
        excluded = {x for x in raw_excl if isinstance(x, str)} if isinstance(raw_excl, list) else set()
        for name in names_in(_win_json_path(raw_p)):
            if name not in excluded:
                found.add(name)
    return sorted(found)


def _claude_plugin_mcp_names(home, state=None):
    """讀取 ~/.claude/settings.json 已啟用本地目錄型 marketplace（含 OmniKit 的 omnikit-local）薄 plugin 的 plugins/<name>/.mcp.json；非目錄型或內嵌 plugin.json 的第三方 marketplace 不在此範圍。"""
    settings_path = home / ".claude" / "settings.json"
    if not settings_path.is_file():
        return []
    try:
        settings = json.loads(settings_path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(settings, dict):
        return []
    enabled = settings.get("enabledPlugins") or {}
    mkts = settings.get("extraKnownMarketplaces") or {}
    if not isinstance(enabled, dict):
        return []
    servers = set()
    for key, is_on in enabled.items():
        if not is_on or "@" not in str(key):
            continue
        plugin_name, mkt_name = str(key).split("@", 1)
        mkt_dir = None
        mkt_entry = mkts.get(mkt_name) if isinstance(mkts, dict) else None
        if isinstance(mkt_entry, dict):
            src = mkt_entry.get("source")
            if isinstance(src, dict) and src.get("path"):
                mkt_dir = Path(str(src["path"]))
        if mkt_dir is None and mkt_name == "omnikit-local" and state is not None:
            mkt_dir = state / "claude-marketplace"
        if mkt_dir is None:
            continue
        mcp_file = mkt_dir / "plugins" / plugin_name / ".mcp.json"
        if mcp_file.is_file():
            try:
                doc = json.loads(mcp_file.read_bytes().decode("utf-8-sig"))
                if isinstance(doc, dict) and isinstance(doc.get("mcpServers"), dict):
                    servers.update(doc["mcpServers"].keys())
            except (OSError, ValueError):
                pass
    return sorted(servers)


def json_mcp_names(path):
    """缺檔代表未登記。格式不符（含 null）須保留週檢基準。"""
    if not path.exists():
        return set()
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
        raise TypeError("MCP 設定格式不符")
    return set(doc.get("mcpServers", {}))


def _antigravity_plugin_mcp_names(home):
    """讀取 ~/.gemini/config/plugins/*/mcp_config.json 薄 plugin 的 MCP server 名稱。"""
    plugins_dir = home / ".gemini" / "config" / "plugins"
    if not plugins_dir.is_dir():
        return []
    servers = set()
    for child in plugins_dir.iterdir():
        mcp_file = child / "mcp_config.json"
        if child.is_dir() and mcp_file.is_file():
            servers.update(json_mcp_names(mcp_file))
    return sorted(servers)


def mcp_names(agent, home, state=None):
    """只回傳 MCP server 名稱（含薄 plugin 掛載）；頂層設定檔壞了回傳錯誤說明，不丟例外。"""
    try:
        if agent == "claude-code":
            path = home / ".claude.json"
            top = json_mcp_names(path)
            return sorted(top | set(_claude_plugin_mcp_names(home, state)))
        if agent == "codex":
            path = home / ".codex" / "config.toml"
            return sorted(tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {})) if path.exists() else []
        if agent == "antigravity":
            path = home / ".gemini" / "config" / "mcp_config.json"
            top = json_mcp_names(path)
            return sorted(top | set(_antigravity_plugin_mcp_names(home)))
        if agent == "gemini-cli":
            path = home / ".gemini" / "settings.json"
            return sorted(json_mcp_names(path))
    except (OSError, ValueError, TypeError, AttributeError):
        return {"error": "讀不到或格式不對"}
    return None


def _is_isolated_home(home):
    try:
        return os.path.normcase(str(Path(home).resolve())) != os.path.normcase(str(Path.home().resolve()))
    except OSError:
        return False


def resolve_tool_path(tool, which, home, *, allow_host_localappdata=None):
    """先找 PATH，找不到時僅對 install.ps1 本機安裝的 CLI 工具補查 %LOCALAPPDATA%/Programs/<tool>。"""
    found = which(tool)
    if found:
        return found
    stem = Path(tool).stem.lower()
    if stem not in PROGRAMS_FALLBACK_TOOLS:
        return None
    if allow_host_localappdata is None:
        allow_host_localappdata = (which is shutil.which) and not _is_isolated_home(home)
    exe_names = (f"{stem}.exe", stem) if os.name == "nt" else (stem, f"{stem}.exe")
    base_dirs = [Path(home) / "AppData" / "Local" / "Programs" / stem]
    if allow_host_localappdata and os.environ.get("LOCALAPPDATA"):
        local_prog = Path(os.environ["LOCALAPPDATA"]) / "Programs" / stem
        if local_prog not in base_dirs:
            base_dirs.insert(0, local_prog)
    for d in base_dirs:
        for exe in exe_names:
            cand = d / exe
            if cand.is_file():
                return str(cand)
    return None


def rules_info(path):
    if not path.is_file():
        return {"path": str(path), "exists": False}
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    return {
        "path": str(path),
        "exists": True,
        "lines": len(text.splitlines()),
        "omnikit": "omnikit:rules:begin" in text or "由 OmniKit 產生" in text,
    }


SKIP_DIRS = {"node_modules", "__pycache__", "venv", "dist", "build", "target"}
MAX_NAMES = 5000  # 專案很大時只看前面這麼多個檔名


def project_names(project):
    """專案資料夾裡的檔名：最上層與往下兩層，略過 . 開頭與套件資料夾。只回檔名，不讀內容。"""
    names = []
    if not project or not Path(project).is_dir():
        return names
    root = Path(project)
    for folder, dirs, files in os.walk(root):
        depth = len(Path(folder).relative_to(root).parts)
        dirs[:] = [] if depth >= 2 else [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        names += files
        if len(names) >= MAX_NAMES:
            break
    return names[:MAX_NAMES]


def domain_options(data, project=None, previous=None):
    """訪談第 1 題的選項：名冊的每個領域，加上預選的依據。上次選過的照舊；沒選過才看專案的檔名與背景的關鍵字。"""
    previous = previous or {}
    before = previous.get("domains") or []
    names = [n.lower() for n in project_names(project)]
    text = str(previous.get("background") or "").lower()
    out = []
    for m in validate.load_modules(data)[1]:
        if m["kind"] != "domain":
            continue
        signals = m.get("signals") or {}
        why = ["上次選過"] if m["id"] in before else []
        if not before:
            hits = [p for p in signals.get("files", []) if any(fnmatch.fnmatch(n, p.lower()) for n in names)]
            words = [k for k in signals.get("keywords", []) if k.lower() in text]
            why += [f"專案裡有 {'、'.join(hits[:3])}"] if hits else []
            why += [f"上次寫的背景提到「{'、'.join(words[:3])}」"] if words else []
        out.append({"id": m["id"], "name": m["name"], "summary": m["summary"], "suggested": bool(why), "why": why})
    return out


def omnikit_state(data, state, tracked=None):
    available = profiles.available(data, state)
    chosen = profiles.chosen(state)
    current = chosen if chosen in available else profiles.DEFAULT
    connected = []
    for fname in ("config.json", "agents.json"):
        p = state / fname
        if p.is_file():
            try:
                connected = json.loads(p.read_text(encoding="utf-8-sig")).get("agents", [])
                break
            except (OSError, ValueError, AttributeError):
                pass
    return {
        "root": str(data.parent),
        "profile": current,
        "profile_chosen": chosen is not None,
        "profiles": available,
        # 訪談產生的 profile 存在這裡（repo 外，FR-38）
        "profiles_dir": str(state / "profiles"),
        # 舊版存在 repo 裡的 profile：訪談前先問使用者要不要搬到 repo 外（profiles.py --migrate）
        "legacy_profiles": profiles.legacy(data, tracked),
        "connected_agents": connected,
        "answers_file": str(state / "setup-answers.json"),
        "previous_answers": profiles.answers(data, state, current),
    }


def agent_evidence(home, folders, commands, which):
    evidence = [f"~/{f}" for f in folders if (home / f).is_dir()]
    evidence += [f"{c} 在 PATH 上" for c in commands if which(c)]
    return evidence


def scan(home, data, state, which=shutil.which, run=run_version, login=None, git_name=None, tracked=None, project=None):
    agents = []
    for agent_id, name, folders, commands in AGENTS:
        evidence = agent_evidence(home, folders, commands, which)
        entry = {"id": agent_id, "name": name, "found": bool(evidence), "evidence": evidence,
                 "omnikit_supported": agent_id in SUPPORTED}
        if evidence:
            if agent_id in RULES:
                entry["rules"] = rules_info(home / RULES[agent_id])
            if agent_id in SKILLS:
                skill_set = {n for d in SKILLS[agent_id] for n in names_in(home / d)}
                if agent_id == "antigravity":
                    skill_set.update(antigravity_skills_from_manifest(home))
                entry["skills"] = sorted(skill_set)
            mcp = mcp_names(agent_id, home, state=state)
            if mcp is not None:
                entry["mcp"] = mcp
        agents.append(entry)

    tools = {}
    for tool in TOOLS:
        path = resolve_tool_path(tool, which, home)
        version, error = run(path) if path else (None, None)
        tools[tool] = {"found": bool(path), "version": version, **({"error": error} if error else {})}

    omnikit = omnikit_state(data, state, tracked)
    # 訪談第 1 題的選項與預選；project 是使用者現在的專案資料夾（沒給就只看上次的答案）
    omnikit["domains"] = domain_options(data, project, omnikit["previous_answers"])
    # 這台的私有模組（repo 外）：一律啟用，不在第 1 題的選項裡
    loaded, skipped = validate.private_modules(data, state)
    omnikit["modules_dir"] = str(state / "modules")
    omnikit["private_modules"] = [{"id": m["id"], "kind": m["kind"], "name": m["name"], "summary": m["summary"]} for m in loaded]
    omnikit["private_skipped"] = skipped
    account_pool = None
    try:
        import pool_setup
        disc = pool_setup.discover_pool(home=home, state=state, data=data, which=which)
        account_pool = {"discovered": disc, "recommendations": pool_setup.recommend(disc)}
    except Exception:  # noqa: BLE001  掃描不因可選的帳號池區塊中斷
        account_pool = None
    return {
        "os": {"system": platform.system(), "release": platform.release(), "version": platform.version()},
        "suggested_profile": suggest_name(git_name, login or getpass.getuser(), set(omnikit["profiles"])),
        "omnikit": omnikit,
        "agents": agents,
        "tools": tools,
        "account_pool": account_pool,
    }


def selftest():
    failures = []

    def check(label, ok):
        print(f"{'通過' if ok else '失敗'}：{label}")
        if not ok:
            failures.append(label)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        home, data, state = tmp / "home", tmp / "repo" / "data", tmp / "state"

        def write(path, text):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        write(home / ".claude" / "CLAUDE.md", "<!-- omnikit:rules:begin -->\n@x\n<!-- omnikit:rules:end -->\n# 我的\n")
        (home / ".claude" / "skills" / "caveman").mkdir(parents=True)
        (home / ".claude" / "skills" / ".hidden").mkdir(parents=True)
        write(home / ".claude.json", json.dumps({"mcpServers": {"m1": {"env": {"TOKEN": "s3cret-claude"}}}}))
        write(home / ".codex" / "config.toml",
              '[mcp_servers.m2]\ncommand = "x"\n[mcp_servers.m2.env]\nKEY = "s3cret-codex"\n')
        (home / ".agents" / "skills" / "okx").mkdir(parents=True)
        (home / ".gemini" / "config" / "skills" / "search-first").mkdir(parents=True)
        (home / ".gemini" / "antigravity-cli" / "skills" / "cli-only").mkdir(parents=True)
        write(home / ".gemini" / "config" / "mcp_config.json", '﻿{"mcpServers": {"m3": {"command": "x"}}}')
        write(home / ".gemini" / "GEMINI.md", "# 共用的規則\n")
        write(home / ".gemini" / "settings.json", "{壞掉的 JSON")
        write(data / "profiles" / "default" / "AGENTS.md", "# default\n")
        write(data / "profiles" / "ryan" / "AGENTS.md", "# ryan\n")
        write(data / "profiles" / "ryan" / "answers.json", '{"name": "ryan"}')

        paths = {"git": "/bin/git", "claude": "/bin/claude", "node": "/bin/node"}

        def fake_run(path, *args):
            return ("v22.0.0", None) if "node" in str(path) else ("git version 2.50", None)

        result = scan(home, data, state, which=paths.get, run=fake_run, login="user", git_name="Demo User")
        text = json.dumps(result, ensure_ascii=False)
        by_id = {a["id"]: a for a in result["agents"]}

        check("找到 Claude Code（設定目錄與 PATH）", by_id["claude-code"]["evidence"] == ["~/.claude", "claude 在 PATH 上"])
        check("找到 Codex、Antigravity 與 Gemini CLI",
              by_id["codex"]["found"] and by_id["antigravity"]["found"] and by_id["gemini-cli"]["found"])
        check("沒裝的 agent 標成沒找到", not by_id["cursor"]["found"] and "skills" not in by_id["cursor"])
        check("標出 OmniKit 接得上的 agent：Claude Code、Codex、Antigravity",
              all(by_id[a]["omnikit_supported"] for a in ("claude-code", "codex", "antigravity"))
              and not by_id["gemini-cli"]["omnikit_supported"])
        check("Antigravity：skills 不含 ~/.agents/skills（它不讀），含 CLI 的 antigravity-cli/skills；"
              "MCP 讀 config/mcp_config.json（有 BOM 也讀得到）",
              by_id["antigravity"]["skills"] == ["cli-only", "search-first"] and by_id["antigravity"]["mcp"] == ["m3"]
              and by_id["antigravity"]["rules"]["exists"])
        check("規則檔只回報行數與 OmniKit 標記",
              by_id["claude-code"]["rules"]["lines"] == 4 and by_id["claude-code"]["rules"]["omnikit"])
        check("skills 只列名稱，略過 . 開頭", by_id["claude-code"]["skills"] == ["caveman"]
              and by_id["codex"]["skills"] == ["okx"])
        check("MCP 只列名稱", by_id["claude-code"]["mcp"] == ["m1"] and by_id["codex"]["mcp"] == ["m2"])
        check("設定檔壞掉時回報錯誤，不中斷", by_id["gemini-cli"]["mcp"] == {"error": "讀不到或格式不對"})
        check("不輸出金鑰的值", "s3cret" not in text)
        check("工具版本", result["tools"]["node"]["version"] == "v22.0.0" and not result["tools"]["uv"]["found"])
        check("不再檢查 skillshare", "skillshare" not in result["tools"])
        check("建議的 profile 名稱來自 git 名字", result["suggested_profile"] == "demo-user")
        check("沒選過 profile：目前是 default", result["omnikit"]["profile"] == "default"
              and not result["omnikit"]["profile_chosen"] and result["omnikit"]["profiles"] == ["default", "ryan"])
        check("中文名字與通用帳號不建議", suggest_name("鄭逸民", "user", set()) is None)
        check("撞到現有 profile 就改用登入帳號", suggest_name("Ryan", "alice", {"ryan"}) == "alice")

        write(state / "profile.json", '{"profile": "ryan"}')
        write(state / "config.json", '{"agents": ["claude-code", "antigravity"]}')
        again = scan(home, data, state, which=paths.get, run=fake_run, login="user", git_name=None)
        check("選過 profile：帶出上次的訪談答案", again["omnikit"]["profile"] == "ryan"
              and again["omnikit"]["previous_answers"] == {"name": "ryan"})
        check("列出已經接上的 agent", again["omnikit"]["connected_agents"] == ["claude-code", "antigravity"])
        check("舊版存在 repo 裡的訪談 profile（有 answers.json、沒進版本控制）：列出來，訪談前問要不要搬",
              again["omnikit"]["legacy_profiles"] == ["ryan"]
              and scan(home, data, state, which=paths.get, run=fake_run, login="user",
                       tracked={"default", "ryan"})["omnikit"]["legacy_profiles"] == [])

        # 訪談產生的 profile 存在 repo 外（FR-38）
        write(state / "profiles" / "alice" / "AGENTS.md", "# alice\n")
        write(state / "profiles" / "alice" / "answers.json", '{"name": "alice", "evaluate_tools": false}')
        write(state / "profile.json", '{"profile": "alice"}')
        local = scan(home, data, state, which=paths.get, run=fake_run, login="alice", git_name=None, tracked=set())
        check("repo 外的 profile：列在可選的裡，選了它就帶出它的答案",
              local["omnikit"]["profiles"] == ["alice", "default", "ryan"] and local["omnikit"]["profile"] == "alice"
              and local["omnikit"]["previous_answers"] == {"name": "alice", "evaluate_tools": False}
              and local["omnikit"]["profiles_dir"] == str(state / "profiles"))
        check("建議的名稱不撞 repo 外已經有的", local["suggested_profile"] is None)

        # 訪談第 1 題：領域的選項與預選
        write(data / "modules" / "domain" / "dev.yaml", "id: dev\nkind: domain\nname: 軟體開發\nsummary: 寫程式\n"
              "signals:\n  files: ['package.json', '*.csproj']\n  keywords: [前端, API]\n"
              "slots:\n  - id: s1\n    name: 槽位\n    focus: watch\n    scenarios:\n      - {id: A1, text: 情境}\n")
        write(data / "modules" / "domain" / "data.yaml", "id: data\nkind: domain\nname: 數據分析\nsummary: 分析資料\n"
              "signals:\n  files: ['*.ipynb']\n  keywords: [量測]\n"
              "slots:\n  - id: s2\n    name: 槽位\n    focus: watch\n    scenarios:\n      - {id: B1, text: 情境}\n")
        write(data / "modules" / "foundation" / "ops.yaml", "id: ops\nkind: foundation\nname: 基礎\nsummary: 每個人都有\n"
              "slots:\n  - id: s3\n    name: 槽位\n    focus: watch\n    scenarios:\n      - {id: C1, text: 情境}\n")
        project = tmp / "proj"
        write(project / "web" / "package.json", "{}")
        write(project / "node_modules" / "x" / "notes.ipynb", "秘密內容")
        write(project / "a" / "b" / "c" / "deep.ipynb", "{}")
        options = {d["id"]: d for d in domain_options(data, project)}
        check("領域選項：只列領域模組，附名稱與一句說明", list(options) == ["data", "dev"] and options["dev"]["name"] == "軟體開發")
        check("預選：專案裡有對得上的檔名就預選並寫出依據；套件資料夾與太深的不看",
              options["dev"]["suggested"] and options["dev"]["why"] == ["專案裡有 package.json"] and not options["data"]["suggested"])
        check("預選：上次寫的背景有關鍵字也算", domain_options(data, None, {"background": "量測資料處理"})[0]["why"] == ["上次寫的背景提到「量測」"])
        again = {d["id"]: d for d in domain_options(data, project, {"domains": ["data"], "background": "前端"})}
        check("預選：上次選過領域就照上次的，不再用檔名或背景猜", again["data"]["why"] == ["上次選過"] and not again["dev"]["suggested"])
        check("沒給專案資料夾、也沒有上次的答案：照樣列出，都不預選", not any(d["suggested"] for d in domain_options(data)))
        check("掃描結果帶領域選項，而且不讀檔案內容", [d["id"] for d in scan(home, data, state, which=paths.get, run=fake_run, login="u",
              project=project)["omnikit"]["domains"]] == ["data", "dev"] and "秘密內容" not in json.dumps(options, ensure_ascii=False))

        # 這台的私有模組：列出來給訪談用，不放進第 1 題的選項
        write(state / "modules" / "domain" / "mine.yaml", "id: mine\nkind: domain\nname: 我的領域\nsummary: 只有我在做\n"
              "slots:\n  - id: mine-one\n    name: 槽位\n    focus: active\n    scenarios:\n      - {id: M1, text: 情境}\n")
        write(state / "modules" / "domain" / "bad.yaml", "id: bad\n")
        seen = scan(home, data, state, which=paths.get, run=fake_run, login="u")["omnikit"]
        check("掃描結果帶這台的私有模組與沒載入的，第 1 題的選項不變",
              seen["private_modules"] == [{"id": "mine", "kind": "domain", "name": "我的領域", "summary": "只有我在做"}]
              and [Path(i["file"]).name for i in seen["private_skipped"]] == ["bad.yaml"]
              and seen["modules_dir"] == str(state / "modules") and [d["id"] for d in seen["domains"]] == ["data", "dev"])

        # 新版薄 plugin（Claude / Antigravity）、skills.json 原生參照與 %LOCALAPPDATA%/Programs 工具退路
        ext_skills = tmp / "ext-skills"
        (ext_skills / "ok").mkdir(parents=True)
        (ext_skills / "omnikit-eval").mkdir(parents=True)
        posix_ext = ext_skills.as_posix()
        if not posix_ext.startswith("/"):
            posix_ext = "/" + posix_ext
        write(home / ".gemini" / "config" / "skills.json",
              json.dumps({"entries": [{"path": posix_ext, "exclude": ["omnikit-eval"]}]}))
        write(home / ".gemini" / "config" / "plugins" / "omnikit" / "mcp_config.json",
              json.dumps({"mcpServers": {"chrome_devtools": {"env": {"SECRET": "s3cret-agy"}}}}))
        write(home / ".claude" / "settings.json",
              json.dumps({"enabledPlugins": {"omnikit@omnikit-local": True}}))
        write(state / "claude-marketplace" / "plugins" / "omnikit" / ".mcp.json",
              json.dumps({"mcpServers": {"chrome_devtools": {"env": {"SECRET": "s3cret-mkt"}}}}))
        uv_bin = "uv.exe" if os.name == "nt" else "uv"
        write(home / "AppData" / "Local" / "Programs" / "uv" / uv_bin, "fake-uv")
        thin_res = scan(home, data, state, which=paths.get,
                        run=lambda p, *a: ("uv 0.13.7", None) if "uv" in Path(p).name else fake_run(p, *a),
                        login="u")
        thin_by_id = {a["id"]: a for a in thin_res["agents"]}
        check("薄 plugin 與 skills.json：正確識別 Antigravity 原生參照技能（扣除 exclude）與兩端薄 plugin MCP，且不洩漏金鑰",
              "ok" in thin_by_id["antigravity"]["skills"]
              and "omnikit-eval" not in thin_by_id["antigravity"]["skills"]
              and "chrome_devtools" in thin_by_id["antigravity"]["mcp"]
              and "chrome_devtools" in thin_by_id["claude-code"]["mcp"]
              and "s3cret-" not in json.dumps(thin_res, ensure_ascii=False))
        check("本機 Programs 退路：PATH 尚未重載時仍能抓到 install.ps1 裝在 AppData/Local/Programs 的 uv",
              thin_res["tools"]["uv"]["found"] is True and thin_res["tools"]["uv"]["version"] == "uv 0.13.7")
        agy_gui = "Antigravity.exe" if os.name == "nt" else "antigravity"
        write(home / "AppData" / "Local" / "Programs" / "antigravity" / agy_gui, "fake-gui")
        check("Programs 退路邊界：不誤撿非 CLI 工具（如 GUI Antigravity.exe），且明確隔離時不查主機 LOCALAPPDATA",
              resolve_tool_path("antigravity", lambda _n: None, home) is None
              and resolve_tool_path("gitleaks", lambda _n: None, home, allow_host_localappdata=False) is None)

    print(f"\n{'全部通過' if not failures else f'{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="列出這台電腦的 agent 環境（JSON）")
    parser.add_argument("--project", type=Path, help="使用者現在的專案資料夾：依裡面的檔名預選領域（只看檔名）")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    result = scan(Path.home(), profiles.DATA, profiles.STATE, git_name=git_user_name(), project=args.project)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
