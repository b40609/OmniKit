"""Phase 2 單元測試：Skill Code Smell Linter（validate.check_skills 的 SKL-001 到 SKL-008 與軟警告、--strict-skills、
doctor 整併）與 omnikit-dispatch 的單步選路（dispatch.py brief、log --from-brief、SKILL.md 瘦身）。

嚴守 PR #14 隔離鐵律：所有狀態讀寫都導到 pytest 的 tmp_path。真家目錄的檢查分兩種：
- 受管設定檔（.claude*、.codex、.t3 底下的規則與設定檔）前後內容雜湊不變；
  不比整棵樹，因為這台正在跑的 Claude Code 與 T3 對話會持續往裡面寫對話紀錄，跟這份測試無關。
- 這份測試產生的 brief_id 與紀錄標記，沒有出現在真的 ~/.omnikit/dispatch（這一項不受其他行程影響）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import dispatch
import doctor
import homes
import profiles
import validate

REAL_HOME = Path.home()  # 匯入當下的真家目錄；之後 fixture 才把環境變數導到 tmp
REAL_STATE = Path(os.environ.get("OMNIKIT_STATE_DIR") or REAL_HOME / ".omnikit")
POL = dispatch.policy(ROOT / "data")
SAMPLE = dispatch.personal(dispatch.SAMPLE_PROFILE)
SKILLS = ROOT / "engine" / "skills"
TEST_MARK = f"pytest-brief-{uuid.uuid4().hex}"
CREATED_BRIEF_IDS: set[str] = set()
WATCHED_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", "settings.json", "config.toml", "userdata/settings.json")


def _home_fingerprint() -> dict[str, str]:
    """真家目錄裡 OmniKit 會碰的規則與設定檔 → 內容雜湊。"""
    out = {}
    dirs = [*sorted(REAL_HOME.glob(".claude*")), REAL_HOME / ".codex", REAL_HOME / ".t3"]
    for d in dirs:
        if not d.is_dir():
            continue
        for name in WATCHED_FILES:
            f = d / name
            try:
                if f.is_file():
                    out[str(f)] = hashlib.sha256(f.read_bytes()).hexdigest()
            except OSError:
                continue
    return out


@pytest.fixture(scope="module", autouse=True)
def real_home_untouched():
    before = _home_fingerprint()
    yield
    assert _home_fingerprint() == before, "真家目錄的 .claude*／.codex／.t3 設定檔被改了"
    real_pending = REAL_STATE / "dispatch" / "pending"
    leaked = [i for i in CREATED_BRIEF_IDS if (real_pending / f"{i}.json").exists()]
    assert not leaked, f"測試的 pending 檔寫進了真的狀態資料夾：{leaked}"
    real_log = REAL_STATE / "dispatch" / "log.jsonl"
    if real_log.is_file():
        assert TEST_MARK not in real_log.read_text(encoding="utf-8", errors="replace"), "測試的委派紀錄寫進了真的 log.jsonl"


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 profiles.STATE、homes.HOME 與家目錄環境變數都導到 tmp_path，杜絕讀寫真的 ~/.omnikit、~/.claude*、~/.t3。"""
    fake_home = tmp_path / "fake_home"
    fake_state = fake_home / ".omnikit"
    fake_state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(fake_state))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    for var in ("T3CODE_HOME", "CODEX_HOME", "GEMINI_CLI_HOME", "OMNIKIT_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(profiles, "STATE", fake_state)
    monkeypatch.setattr(homes, "HOME", fake_home)
    return fake_state


def use_sample_profile(state: Path) -> None:
    """在假的狀態資料夾裡選用樣本個人層（3 個 Claude 實例、1 個 Antigravity 實例，名字都是假的）。"""
    dst = state / "profiles" / "sample"
    shutil.copytree(dispatch.SAMPLE_PROFILE, dst)
    (state / "profile.json").write_text(json.dumps({"profile": "sample"}), encoding="utf-8")


def tree(root: Path) -> dict[str, int]:
    return {p.relative_to(root).as_posix(): p.stat().st_size for p in sorted(root.rglob("*")) if p.is_file()}


# ---------- Skill Linter：建假 skill 的小工具 ----------

GOOD_DESC = "示範用的技能，整理測試資料；非測試情境不觸發。"


def mk_skill(root: Path, name: str = "demo-skill", *, body: str = "# 示範\n\n一律照步驟做，做完要確認結果。\n",
             desc: str | None = GOOD_DESC, fm_name: str | None = None, extra_fm: str = "", bom: bool = False) -> Path:
    sd = root / name
    sd.mkdir(parents=True, exist_ok=True)
    fm = f"name: {fm_name if fm_name is not None else name}\n"
    if desc is not None:
        fm += f"description: {desc}\n"
    text = f"---\n{fm}{extra_fm}---\n{body}"
    (sd / "SKILL.md").write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return sd


@pytest.fixture
def sroot(tmp_path: Path) -> Path:
    root = tmp_path / "repo" / "engine" / "skills"
    root.mkdir(parents=True)
    return root


def errs_of(root: Path, **kw) -> list[str]:
    return validate.check_skills(root, **kw)[0]


def warns_of(root: Path, **kw) -> list[str]:
    return validate.check_skills(root, **kw)[1]


def has(errors: list[str], code: str, *needles: str) -> bool:
    return any(f"[{code}]" in e and all(n in e for n in needles) for e in errors)


# ---------- SKL-001：frontmatter、BOM、隱字走私 ----------

def test_clean_skill_has_no_errors(sroot: Path):
    mk_skill(sroot, extra_fm='argument-hint: "[x]"\nlicense: MIT\nallowed-tools: Read\ncompatibility: any\nmetadata:\n  a: b\n')
    assert errs_of(sroot) == []


def test_skl001_frontmatter_must_be_valid_whitelisted_dict(sroot: Path):
    mk_skill(sroot, "bad-key", extra_fm="hooks: nope\nmodel: opus\n")
    mk_skill(sroot, "bad-yaml", extra_fm="broken: [1, 2\n")
    (sroot / "not-dict").mkdir()
    (sroot / "not-dict" / "SKILL.md").write_text("---\n- a\n- b\n---\n# x\n", encoding="utf-8")
    (sroot / "no-fm").mkdir()
    (sroot / "no-fm" / "SKILL.md").write_text("# 沒有 frontmatter\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-001", "bad-key", "白名單", "hooks", "model")
    assert has(errors, "SKL-001", "bad-yaml", "YAML 語法錯誤")
    assert has(errors, "SKL-001", "not-dict", "對應表")
    assert has(errors, "SKL-001", "no-fm", "缺少 YAML frontmatter")


def test_skl001_bom_is_rejected(sroot: Path):
    mk_skill(sroot, "with-bom", bom=True)
    mk_skill(sroot, "no-bom")
    errors = errs_of(sroot)
    assert has(errors, "SKL-001", "with-bom", "BOM")
    assert not any("no-bom" in e for e in errors)


@pytest.mark.parametrize(("codepoint", "rel"), [
    (0x202E, "SKILL.md"),            # BiDi 覆寫
    (0x2066, "references/note.md"),  # BiDi 隔離
    (0xE0041, "scripts/tool.py"),    # Unicode Tag
    (0xE007E, "scripts/setup.ps1"),
    (0x202A, "scripts/run.sh"),
])
def test_skl001_unicode_smuggling_in_scanned_files(sroot: Path, codepoint: int, rel: str):
    sd = mk_skill(sroot)
    target = sd / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    base = target.read_text(encoding="utf-8") if target.exists() else "# 內容\n"
    target.write_text(base + "看起來正常" + chr(codepoint) + "的一行\n", encoding="utf-8")
    assert has(errs_of(sroot), "SKL-001", "隱形走私字元", f"U+{codepoint:04X}")


def test_skl001_smuggling_ignored_outside_scanned_suffixes(sroot: Path):
    sd = mk_skill(sroot)
    (sd / "notes.txt").write_text("x" + chr(0x202E) + "y\n", encoding="utf-8")
    (sd / "scripts").mkdir()
    (sd / "scripts" / "ok.py").write_text("# 一般的中文註解與 emoji 都不算走私\n", encoding="utf-8")
    assert errs_of(sroot) == []


# ---------- SKL-002：name ----------

def test_skl002_name_rules(sroot: Path):
    mk_skill(sroot, "real-folder", fm_name="other-name")
    mk_skill(sroot, "Bad_Name")
    long_name = "a" * 65
    mk_skill(sroot, long_name)
    mk_skill(sroot, "double--dash")
    mk_skill(sroot, "a" * 64)
    errors = errs_of(sroot)
    assert has(errors, "SKL-002", "other-name", "real-folder", "不符")
    assert has(errors, "SKL-002", "Bad_Name", "小寫英數")
    assert has(errors, "SKL-002", "double--dash", "小寫英數")
    assert has(errors, "SKL-002", "長度 65")
    assert not any("長度 64" in e for e in errors)


# ---------- SKL-003：description 與行數 ----------

def test_skl003_description_and_line_limits(sroot: Path):
    mk_skill(sroot, "no-desc", desc=None)
    mk_skill(sroot, "blank-desc", desc='"   "')
    mk_skill(sroot, "long-desc", desc="字" * 1025)
    mk_skill(sroot, "edge-desc", desc="字" * 1024)
    mk_skill(sroot, "long-body", body="一行\n" * 497)   # frontmatter 4 行 + 497 = 501 行
    mk_skill(sroot, "edge-body", body="一行\n" * 496)   # 剛好 500 行
    errors = errs_of(sroot)
    assert has(errors, "SKL-003", "no-desc", "不可為空")
    assert has(errors, "SKL-003", "blank-desc", "不可為空")
    assert has(errors, "SKL-003", "long-desc", "1025")
    assert has(errors, "SKL-003", "long-body", "501")
    assert not any("edge-desc" in e or "edge-body" in e for e in errors)


# ---------- SKL-004：引用完整性與 ast 子指令核對 ----------

def test_skl004_broken_and_empty_references(sroot: Path):
    sd = mk_skill(sroot, body=(
        "# 示範\n\n細節看 `references/missing.md` 與 `references/empty.md`，格式看 `contracts/out.schema.json`，"
        "腳本是 `scripts/nope.py`。\n\n存在的：`references/ok.md`、`scripts/tool.py`。\n"
        "別的地方的不算：`engine/scripts/validate.py`、`~/.omnikit/current/scripts/cockpit.py`、`other-skill/scripts/x.py`。\n"))
    (sd / "references").mkdir()
    (sd / "references" / "empty.md").write_bytes(b"")
    (sd / "references" / "ok.md").write_text("# 有內容\n", encoding="utf-8")
    (sd / "scripts").mkdir()
    (sd / "scripts" / "tool.py").write_text("print('ok')\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-004", "references/missing.md", "不存在")
    assert has(errors, "SKL-004", "references/empty.md", "空檔")
    assert has(errors, "SKL-004", "contracts/out.schema.json", "不存在")
    assert has(errors, "SKL-004", "scripts/nope.py", "不存在")
    assert len(errors) == 4, errors


def test_skl004_relative_links(sroot: Path):
    sd = mk_skill(sroot, body=(
        "# 示範\n\n[穿出](../../outside.md)、[不在](docs/none.md)、[好的](references/ok.md#節)、"
        "[網址](https://example.com/a.md)、[錨點](#節)、[佔位](<路徑>/x.md)\n\n"
        "```\n[code 裡的範例不查](docs/also-none.md)\n```\n"))
    (sd / "references").mkdir()
    (sd / "references" / "ok.md").write_text("# 節\n", encoding="utf-8")
    (sroot.parent / "outside.md").write_text("x\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-004", "穿出 skills 目錄", "../../outside.md")
    assert has(errors, "SKL-004", "不存在", "docs/none.md")
    assert len(errors) == 2, errors


ARGPARSE_TOOL = """import argparse

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("real")
    for name in ("seal", "serve"):
        sub.add_parser(name)
    sub.add_parser("long-name", aliases=["ln"])
    return ap.parse_args()
"""


def test_skl004_ast_catches_fake_subcommand(sroot: Path):
    sd = mk_skill(sroot, body=(
        "# 示範\n\n```\nuv run scripts/tool.py real --flag\nuv run scripts/tool.py seal <資料夾>\n"
        "uv run scripts/tool.py ln\nuv run scripts/tool.py fake --flag\n```\n\n"
        "也可以跑 `uv run scripts/tool.py ghost`，或 `uv run scripts/tool.py --help`、`uv run scripts/tool.py <位置參數>`。\n"))
    (sd / "scripts").mkdir()
    (sd / "scripts" / "tool.py").write_text(ARGPARSE_TOOL, encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-004", "scripts/tool.py", "子指令「fake」")
    assert has(errors, "SKL-004", "scripts/tool.py", "子指令「ghost」")
    assert len(errors) == 2, errors
    assert "real" in errors[0] and "serve" in errors[0]  # 訊息列出 ast 真的讀到的子指令


def test_skl004_ast_follows_forwarding_to_engine_scripts(sroot: Path):
    engine_scripts = sroot.parent / "scripts"
    engine_scripts.mkdir()
    (engine_scripts / "enginemod.py").write_text(
        "import argparse\n\ndef main(argv=None):\n    ap = argparse.ArgumentParser()\n    sub = ap.add_subparsers(dest='cmd')\n"
        "    sub.add_parser('alpha')\n    sub.add_parser('beta')\n    return ap.parse_args(argv)\n", encoding="utf-8")
    sd = mk_skill(sroot, body=(
        "# 示範\n\n```\nuv run scripts/run.py alpha\nuv run scripts/run.py gamma\n"
        "uv run engine/scripts/enginemod.py beta\nuv run ~/.omnikit/current/engine/scripts/enginemod.py delta\n```\n"))
    (sd / "scripts").mkdir()
    (sd / "scripts" / "run.py").write_text(
        "import sys\n\ndef main():\n    import enginemod\n    return enginemod.main(sys.argv[1:])\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-004", "scripts/run.py", "子指令「gamma」")
    assert has(errors, "SKL-004", "engine/scripts/enginemod.py", "子指令「delta」")
    assert len(errors) == 2, errors


def test_skl004_ast_handles_compare_dispatch_and_positional_scripts(sroot: Path):
    sd = mk_skill(sroot, body=(
        "# 示範\n\n```\nuv run scripts/setup.py scan --project x\nuv run scripts/setup.py pool recommend\n"
        "uv run scripts/setup.py bogus\nuv run scripts/peers.py some-slot\n```\n"))
    (sd / "scripts").mkdir()
    (sd / "scripts" / "setup.py").write_text(
        "import sys\n\ndef main():\n    command = sys.argv[1] if len(sys.argv) > 1 else None\n"
        "    if command == 'scan':\n        return 0\n    if command in ('pool', 'module'):\n        return 0\n    return 2\n",
        encoding="utf-8")
    # 只收位置參數、沒有子指令機制的腳本：沒辦法核對，不報錯
    (sd / "scripts" / "peers.py").write_text("import sys\n\nslot = sys.argv[1]\nprint(slot)\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert has(errors, "SKL-004", "scripts/setup.py", "子指令「bogus」")
    assert len(errors) == 1, errors


# ---------- SKL-005：密鑰字樣（測試字串一律用拼的，檔案裡不出現完整樣式） ----------

FAKE_SECRETS = {
    "sk": "sk-" + "a1B2c3D4" * 3,
    "sk_ant": "sk-" + "ant-api03-" + "AbCd1234_-" * 3,
    "sk_proj": "sk-" + "proj-" + "XyZ98765_-" * 3,
    "ghp": "ghp" + "_" + "aB3dE6gH9" * 4,
    "gh_pat": "github_pat" + "_" + "11ABCDEFG_" + "xY9z" * 12,
    "google": "AI" + "za" + "x" * 35,
    "oauth": "ya29" + "." + "A0b" * 10,
    "pem": "-----BEGIN " + "RSA PRIVATE KEY" + "-----",
}


@pytest.mark.parametrize("kind", sorted(FAKE_SECRETS))
def test_skl005_secret_patterns_blocked_without_echo(sroot: Path, kind: str):
    secret = FAKE_SECRETS[kind]
    sd = mk_skill(sroot, body=f"# 示範\n\n把金鑰設成 {secret} 就能用。\n")
    (sd / "scripts").mkdir()
    (sd / "scripts" / "tool.py").write_text(f"KEY = '{secret}'\n", encoding="utf-8")
    errors = errs_of(sroot)
    hits = [e for e in errors if "[SKL-005]" in e]
    assert len(hits) == 2 and any("SKILL.md" in e for e in hits) and any("tool.py" in e for e in hits)
    assert not any(secret in e for e in errors), "錯誤訊息不能回印密鑰"


def test_skl005_placeholders_and_env_refs_are_fine(sroot: Path):
    mk_skill(sroot, body="# 示範\n\n金鑰用環境變數 `OPENAI_API_KEY`，格式像 `sk-<你的金鑰>` 或 sk-short；不要寫死。\n")
    assert errs_of(sroot) == []


# ---------- SKL-006：無上限重試句 ----------

@pytest.mark.parametrize("sentence", [
    "指令失敗就重試。",
    "一直重試直到成功。",
    "Just try again if it fails.",
    "Retry until it works.",
    "retry until works",
])
def test_skl006_unbounded_retry_blocked(sroot: Path, sentence: str):
    mk_skill(sroot, body=f"# 示範\n\n{sentence}\n\n另一段寫了最多 3 次也不算（不同段）。\n")
    assert has(errs_of(sroot), "SKL-006", "無上限重試句")


@pytest.mark.parametrize("paragraph", [
    "指令失敗就重試，最多 3 次，還不行就停下回報。",
    "一直重試直到成功，上限 5 回。",
    "Try again if it fails, at most 2 times.",
    "Retry until it works; otherwise fall back to the CLI.",
    "失敗就重試一次，\n再失敗就改用 t3_cli。",
])
def test_skl006_bounded_retry_allowed(sroot: Path, paragraph: str):
    mk_skill(sroot, body=f"# 示範\n\n{paragraph}\n")
    assert errs_of(sroot) == []


def test_skl006_ignores_fenced_code(sroot: Path):
    mk_skill(sroot, body="# 示範\n\n```\n# 失敗就重試\nretry until it works\n```\n")
    assert errs_of(sroot) == []


# ---------- SKL-007：前景睡眠輪詢迴圈 ----------

@pytest.mark.parametrize("code", [
    "while true; do\n  curl -s http://127.0.0.1:3000/health && break\n  sleep 5\ndone",
    "while ! test -f done.flag; do sleep 2; done",
    "until [ -f out.md.done ]; do\n  sleep 10\ndone",
    "while ($true) {\n  if (Test-Path out.done) { break }\n  Start-Sleep -Seconds 5\n}",
    "do {\n  Start-Sleep 3\n} while (-not (Test-Path x))",
    "while not done():\n    time.sleep(1)",
])
def test_skl007_foreground_sleep_loop_blocked(sroot: Path, code: str):
    mk_skill(sroot, body=f"# 示範\n\n```\n{code}\n```\n")
    assert has(errs_of(sroot), "SKL-007", "睡眠輪詢")


def test_skl007_plain_sleep_or_prose_is_fine(sroot: Path):
    mk_skill(sroot, body=(
        "# 示範\n\n不要寫 while 迴圈配 sleep 5 輪詢（這句在內文，不是 code）。\n\n"
        "```\nsleep 5\nuv run scripts/x.py --wait\n```\n\n~~~\nfor f in *.md; do echo $f; done\n~~~\n"))
    assert [e for e in errs_of(sroot) if "SKL-007" in e] == []


# ---------- SKL-008：內文體積棘輪（budget.yaml 選填鍵） ----------

BUDGET_BASE = ("limits:\n  antigravity_shared_max_bytes: 6000\n  antigravity_personal_max_bytes: 8000\n"
               "  codex_combined_max_bytes: 14000\n  auto_skill_desc_max_bytes: 4400\n")


def mk_data(tmp_path: Path, budget: str | None) -> Path:
    data = tmp_path / "repo" / "data"
    (data / "rules").mkdir(parents=True)
    (data / "profiles" / "default").mkdir(parents=True)
    (data / "rules" / "baseline.md").write_text("# 底線\n", encoding="utf-8")
    (data / "profiles" / "default" / "AGENTS.md").write_text("# default\n", encoding="utf-8")
    if budget is not None:
        (data / "rules" / "budget.yaml").write_text(budget, encoding="utf-8")
    return data


def test_skl008_body_bytes_ratchet(sroot: Path, tmp_path: Path):
    sd = mk_skill(sroot, body="# 示範\n\n" + "一律照做。\n" * 40)
    size = (sd / "SKILL.md").stat().st_size
    assert errs_of(sroot) == []                                # 沒給上限就不檢查
    assert errs_of(sroot, body_max_bytes=size) == []           # 剛好等於上限
    assert has(errs_of(sroot, body_max_bytes=size - 1), "SKL-008", f"{size:,}", f"{size - 1:,}")

    # 舊的 budget.yaml 沒有這個鍵：照舊通過，不強制
    data = mk_data(tmp_path, BUDGET_BASE)
    assert validate.skill_body_limit(data) is None
    assert validate.check_budget(data, sroot)[0] == []
    assert not any("SKL-008" in e for e in validate.check_governance(data, sroot))
    # 設了而且超過：check_governance（CI 阻斷）會報
    (data / "rules" / "budget.yaml").write_text(BUDGET_BASE + f"  skill_body_max_bytes: {size - 1}\n", encoding="utf-8")
    assert validate.skill_body_limit(data) == size - 1
    b_errs, stats = validate.check_budget(data, sroot)
    assert b_errs == [] and stats["max_skill_body_bytes"] == size
    assert any("[SKL-008]" in e for e in validate.check_governance(data, sroot))
    # 值不合法：check_budget 報錯，不當成沒設（含顯式 null）
    for bad in ("-5", "abc", "true", "0", "null"):
        (data / "rules" / "budget.yaml").write_text(BUDGET_BASE + f"  skill_body_max_bytes: {bad}\n", encoding="utf-8")
        assert any("skill_body_max_bytes" in e for e in validate.check_budget(data, sroot)[0]), bad
        assert validate.skill_body_limit(data) is None


def test_review_fixes_skl004_skl007_governance_and_soft_warnings(sroot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """跨家審查 P2-1..P2-4 邊界補強：動態 subparsers、uv run --with、文字引用穿出、註解含 until、inline fence、副本目錄、假警報收斂。"""
    sd = mk_skill(sroot, "edge-skill", body=(
        "# 邊界\n\n"
        "```inline``` 不是 fence，後面的 [斷頭](references/missing.md) 要被抓到。\n\n"
        "```\n# Wait until server is ready\n// check while running\necho ok\nsleep 1\n```\n\n"
        "```\nuv run scripts/dyn.py run\nuv run --with pyyaml scripts/stat.py ghost\n```\n"))
    (sd / "scripts").mkdir()
    (sd / "scripts" / "dyn.py").write_text(
        "import argparse\nHANDLERS = {'run': 1}\ndef main():\n    ap = argparse.ArgumentParser()\n"
        "    sub = ap.add_subparsers()\n    for k in HANDLERS:\n        sub.add_parser(k)\n", encoding="utf-8")
    (sd / "scripts" / "stat.py").write_text(
        "import argparse\ndef main():\n    ap = argparse.ArgumentParser()\n"
        "    sub = ap.add_subparsers()\n    sub.add_parser('real')\n", encoding="utf-8")
    errors = errs_of(sroot)
    assert not any("dyn.py" in e for e in errors), errors
    assert has(errors, "SKL-004", "scripts/stat.py", "子指令「ghost」")
    assert has(errors, "SKL-004", "references/missing.md")
    assert not any("[SKL-007]" in e for e in errors), errors

    # 文字引用 symlink 穿出 skills 目錄（以 resolve mock 確保任何作業系統無須 symlink 權限也能穩定測到）
    sd2 = mk_skill(sroot, "sym-skill", body="# 測試\n\n參考 `references/escaped.md`。\n")
    (sd2 / "references").mkdir()
    esc = sd2 / "references" / "escaped.md"
    esc.write_text("# x\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# out\n", encoding="utf-8")
    real_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside if self == esc else real_resolve(self, *a, **kw))
    assert has(errs_of(sroot), "SKL-004", "references/escaped.md", "穿出 skills 目錄")
    monkeypatch.undo()

    # 副本 repo 跑 check_governance(data) 會自動找 data.parent/engine/skills，不靜默跳過
    data = mk_data(tmp_path, BUDGET_BASE)
    assert any("[SKL-004]" in e for e in validate.check_governance(data))

    # P2-4：disable-model-invocation: true 免檢負面觸發、選單純提 MCP 不誤報、標題含 ECONNREFUSED 算結構化恢復
    clean_root = tmp_path / "clean" / "engine" / "skills"
    clean_root.mkdir(parents=True)
    mk_skill(clean_root, "manual-menu", desc="只在明確輸入 /menu 時使用；單純回覆好不要用。",
             extra_fm="disable-model-invocation: true\n",
             body="# 選單\n\n7. 清點：檢查 CLI、MCP 與端點。一律確認結果。\n")
    mk_skill(clean_root, "cap-tool", desc="清點 CLI 與 MCP；不要用在一般聊天。",
             body="# 清點\n\n用 `t3 thread list` 檢查，一律確認。\n\n## 看到 t3 (ECONNREFUSED)：重啟中\n\n改走 t3_cli。\n")
    assert warns_of(clean_root) == []


# ---------- 軟警告與 --strict-skills ----------

def test_soft_warnings_each_kind(sroot: Path):
    mk_skill(sroot, "no-neg", desc="整理收件匣的小工具。")
    mk_skill(sroot, "exec-no-verify", body="# 跑\n\n```\nuv run x\n```\n" + "照做就好。\n" * 70)
    mk_skill(sroot, "cli-no-recovery", body="# 跑\n\n用 `gh pr list` 與 mcp__t3__thread 查，一律照做並確認結果。\n")
    mk_skill(sroot, "cli-with-recovery",
             body="# 跑\n\n用 `gh pr list` 查，一律照做並確認結果。\n\n## 錯誤恢復\n\n| 狀況 | 怎麼辦 |\n|---|---|\n| 失敗 | 停下回報 |\n")
    mk_skill(sroot, "big-no-refs", body="# 大\n\n" + "一律照做並確認。\n" * 600)
    big = mk_skill(sroot, "big-with-refs", body="# 大\n\n" + "一律照做並確認。\n" * 600 + "\n細節在 `references/more.md`。\n")
    (big / "references").mkdir()
    (big / "references" / "more.md").write_text("# 更多\n", encoding="utf-8")
    mk_skill(sroot, "long-code", body="# 長\n\n一律確認。\n\n```\n" + "echo line\n" * 81 + "```\n")
    mk_skill(sroot, "weak-words", body="# 弱\n\n也許可以考慮先看一下，盡量 maybe consider 一下，if possible 再確認。\n")
    errors, warnings = validate.check_skills(sroot)
    assert [e for e in errors if "SKL-003" not in e] == []  # big-* 超過 500 行是另一條硬規則，這裡只看軟警告

    def warned(name: str, needle: str) -> bool:
        return any(w.startswith(f"{name}:") and needle in w for w in warnings)

    assert warned("no-neg", "負面觸發")
    assert warned("exec-no-verify", "驗證／確認步驟")
    assert warned("cli-no-recovery", "錯誤恢復")
    assert not warned("cli-with-recovery", "錯誤恢復")
    assert warned("big-no-refs", "沒有分流到 references/")
    assert not warned("big-with-refs", "沒有分流到 references/")
    assert warned("long-code", "code block 有 81 行")
    assert warned("weak-words", "弱模糊詞")
    assert not warned("cli-with-recovery", "弱模糊詞") and not warned("cli-with-recovery", "負面觸發")


def test_tfidf_collision_warning_kept(sroot: Path):
    mk_skill(sroot, "skill-a", desc="檢查前端版面溢位與行動端巡檢工具，非前端不觸發。")
    mk_skill(sroot, "skill-b", desc="檢查前端版面溢位與行動端巡檢工具，非前端不觸發。")
    assert any("skill-a <-> skill-b" in w for w in warns_of(sroot))


def test_strict_skills_flag_turns_warnings_into_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    real_check = validate.check_skills

    def with_warning(root, **kw):
        errors, _ = real_check(root, **kw)
        return errors, ["demo: 假的軟警告"]

    def no_warning(root, **kw):
        return real_check(root, **kw)[0], []

    monkeypatch.setattr(validate, "check_skills", with_warning)
    monkeypatch.setattr(sys, "argv", ["validate.py"])
    assert validate.main() == 0                     # 預設：軟警告只提醒
    assert "假的軟警告" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["validate.py", "--strict-skills"])
    assert validate.main() == 1                     # 嚴格：軟警告算失敗
    assert "--strict-skills 視為失敗" in capsys.readouterr().out
    monkeypatch.setattr(validate, "check_skills", no_warning)
    assert validate.main() == 0                     # 嚴格但沒有警告：通過


# ---------- doctor 整併：改呼叫 validate.check_skills ----------

def test_doctor_reuses_linter_fail_on_hard_only(tmp_path: Path, sroot: Path):
    repo = sroot.parent.parent
    mk_data(tmp_path, None)
    mk_skill(sroot, "warn-only", desc="整理收件匣的小工具。")  # 只有軟警告（缺負面觸發）

    def skill_row():
        return next(r for r in doctor.check_repo_invariants(repo) if r["item"] == "SKILL.md 格式與邊界")

    ok_row = skill_row()
    assert ok_row["status"] == doctor.OK and "軟警告 1 則" in ok_row["detail"]
    mk_skill(sroot, "broken", body="# 壞\n\n看 `references/missing.md`。\n", bom=True)
    bad_row = skill_row()
    assert bad_row["status"] == doctor.FAIL
    assert "[SKL-001]" in bad_row["detail"] and "[SKL-004]" in bad_row["detail"]
    assert not hasattr(doctor, "REL_LINK_RE"), "doctor 不該再留一套自己的 SKILL.md 檢查"


# ---------- 真的 repo：13 個 Skill 0 ERROR、omnikit-dispatch 瘦身 ----------

def test_real_skills_pass_all_hard_rules():
    names = sorted(p.name for p in SKILLS.iterdir() if (p / "SKILL.md").is_file())
    assert len(names) == 13 and "ambitious" in names and "omnikit-mem" in names and "omnikit" in names, names
    limit = validate.skill_body_limit(ROOT / "data")
    assert isinstance(limit, int) and limit > 0, "budget.yaml 要有 skill_body_max_bytes"
    errors, _ = validate.check_skills(SKILLS, body_max_bytes=limit)
    assert errors == []
    assert max((SKILLS / n / "SKILL.md").stat().st_size for n in names) <= limit
    b_errs, stats = validate.check_budget(ROOT / "data", SKILLS)
    assert b_errs == []
    assert stats["auto_skill_desc_bytes"] <= stats["limits"]["auto_skill_desc_max_bytes"]


def test_dispatch_skill_is_slim_with_progressive_disclosure():
    sd = SKILLS / "omnikit-dispatch"
    raw = (sd / "SKILL.md").read_bytes()
    assert len(raw) < 8500, len(raw)
    text = raw.decode("utf-8")
    channels = sd / "references" / "channels.md"
    assert channels.is_file() and channels.stat().st_size > 2000
    assert "references/channels.md" in text
    assert "uv run scripts/run.py brief --task" in text and text.index("run.py brief") < text.index("run.py show")
    assert "## 錯誤恢復" in text and "| 狀況 | 怎麼辦 |" in text
    assert "log --from-brief" in text
    # 外移不是刪除：首次接 T3 MCP、Codex 設定與 agy 無頭模式的細節都還在 references
    moved = channels.read_text(encoding="utf-8")
    for needle in ("claude mcp login t3", "codex mcp add t3", "t3 auth pairing create", "run.py agy --class", "sent nothing for 15 minutes"):
        assert needle in moved, needle
    # 描述保留核心觸發詞，並補上負面觸發界線
    desc = validate.yaml.safe_load(text.split("---", 2)[1])["description"]
    for word in ("子任務", "子代理", "子對話", "delegate_task", "T3 對話", "t3 thread", "委派紀錄", "分派統計", "Sonnet 試行",
                 "本週 Claude 用量", "Claude Code", "Codex"):
        assert word in desc, word
    assert "不觸發" in desc
    assert not any(w.startswith("omnikit-dispatch:") for w in validate.check_skills(SKILLS)[1])


def test_skill_run_py_forwards_brief():
    known = validate.resolve_subcommands(SKILLS / "omnikit-dispatch" / "scripts" / "run.py", SCRIPTS)
    assert known is not None and {"brief", "show", "log", "stats", "backfill-audit", "usage", "agy"} <= known


# ---------- dispatch.py brief ----------

def run_main(capsys: pytest.CaptureFixture, *argv: str) -> str:
    capsys.readouterr()
    assert dispatch.main(list(argv)) == 0
    return capsys.readouterr().out


def first_route(levels: dict, task: str) -> dict | None:
    """show --json 的那一級裡，第一個沒跳過、接這個任務的主路由（route）。"""
    lv = levels[POL["tasks"][task]["level"]]
    return next((o for o in lv["options"] if o["kind"] == "route" and not o["skip"]
                 and (not o.get("tasks") or task in o["tasks"])), None)


@pytest.mark.parametrize("profile", ["default", "sample"])
def test_brief_cli_matches_show_and_stays_small_and_readonly(isolated_state: Path, capsys: pytest.CaptureFixture, profile: str):
    if profile == "sample":
        use_sample_profile(isolated_state)
    levels = json.loads(run_main(capsys, "show", "--json"))["levels"]
    before = tree(isolated_state)
    seen_levels = set()
    for task, spec in POL["tasks"].items():
        seen_levels.add(spec["level"])
        expect = first_route(levels, task)
        assert expect is not None, task
        text = run_main(capsys, "brief", "--task", task).rstrip("\n")
        assert len(text.encode("utf-8")) <= 1500, (task, len(text.encode("utf-8")))
        got = json.loads(run_main(capsys, "brief", "--task", task, "--json"))
        p = got["primary"]
        assert (p["class"], p["model"], p["thinking"], p["thinking_name"], p["instance"]) == (
            expect["class"], expect["model"], expect["thinking"], expect["thinking_name"], expect["instances"][0]), task
        assert got["level"] == spec["level"] and got["text_bytes"] <= 1500 and got["brief_id"] is None
        assert f"--task {task} --class {p['class']} --thinking {p['thinking']}" in text and "--verdict <pass|fail|partial|skipped>" in text
    assert seen_levels == set(POL["levels"])            # 每一種級別都測到
    assert tree(isolated_state) == before               # 預設純唯讀：狀態資料夾沒有任何檔案變動
    assert not dispatch.pending_dir(isolated_state).exists()


def test_brief_text_cap_holds_for_every_task_author_and_tracking():
    table = dispatch.resolved(POL, SAMPLE, "claude")
    worst = 0
    for task in POL["tasks"]:
        for author in [None, *POL["model_classes"]]:
            b = dispatch.brief_pick(POL, SAMPLE, table, None, task, author)
            for bid in (None, "b20261129-080000-abcdef"):
                text = dispatch.brief_text({**b, "profile": "sample", "brief_id": bid})
                worst = max(worst, len(text.encode("utf-8")))
                assert "主路由：" in text and "log：" in text
    assert worst <= dispatch.BRIEF_MAX_BYTES, worst


def test_brief_antigravity_primary_gets_four_finish_rules_and_review_is_cross_vendor():
    table = dispatch.resolved(POL, SAMPLE, "claude")
    b = dispatch.brief_pick(POL, SAMPLE, table, None, "docs", "gemini-fast")
    p = b["primary"]
    assert (p["class"], p["driver"], p["instance"]) == ("gemini-fast", "antigravity", "antigravity_main")
    assert p["channels"] == ["delegate_task", "t3_thread_launch", "t3_cli"] and p["channel"] == "delegate_task"
    assert b["backup"]["class"] == "gemini-pro"          # 最多 1 個備援：下一個接 docs 的主路由
    assert b["antigravity_finish"] and len(b["antigravity_finish"]) == 4
    text = dispatch.brief_text({**b, "profile": "sample"})
    assert "Antigravity 收尾" in text and all(f"{i}. " in text for i in (1, 2, 3, 4))
    assert "--channel delegate_task --instance antigravity_main" in text
    assert b["review"]["source"] == "none"                # 中級沒有第二意見：不讓同一個模型審自己

    high = dispatch.brief_pick(POL, SAMPLE, table, None, "synthesis", "claude-fable")
    assert high["primary"]["class"] == "gemini-pro" and high["primary"]["thinking"] == "xhigh"
    assert high["backup"]["class"] == "claude-fable" and high["backup"]["channel"] == "native"
    assert high["review"]["source"] == "cross_vendor" and high["review"]["class"] == "gemini-pro"
    assert high["prework"]["class"] == "gemini-pro"
    rev = dispatch.brief_pick(POL, SAMPLE, table, None, "synthesis", "gemini-carbon")["review"]
    assert rev["class"] == "claude-fable" and dispatch.model_family(POL, rev["class"]) == "claude"
    # headless 偏好的人：Antigravity 的建議管道是 agy_cli
    headless = {**SAMPLE, "visibility": "headless"}
    hb = dispatch.brief_pick(POL, headless, dispatch.resolved(POL, headless, "claude"), None, "docs")
    assert hb["primary"]["channels"] == ["agy_cli"]


def test_brief_review_uses_burn_swap_when_quota_is_expiring():
    table = dispatch.resolved(POL, SAMPLE, "claude")
    burn = {"triggered": True, "author_driver": "claudeAgent", "swaps": [{
        "author_class": "claude-fable", "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "xhigh",
        "thinking_name": "effort", "instances": ["claudeAgent_claude_b", "claudeAgent_2"], "unverified": []}]}
    rev = dispatch.brief_pick(POL, SAMPLE, table, burn, "synthesis", "claude-fable")["review"]
    # 2026-12-03：寫的與審的必須不同家；改判只附成附加工作（burn_extra），審查維持跨家 gemini-pro
    assert (rev["source"], rev["class"], rev["thinking"], rev["instance"]) == ("cross_vendor", "gemini-pro", "xhigh", "antigravity_main")
    assert rev["channels"] == ["delegate_task", "t3_thread_launch", "t3_cli"] and "不取代跨家審查" in rev["burn_extra"]["why"]
    assert (rev["burn_extra"]["class"], rev["burn_extra"]["thinking"], rev["burn_extra"]["instances"][0]) == (
        "claude-opus", "xhigh", "claudeAgent_claude_b")
    # 改判只套用在對照表列出的作者類別；其他作者照原本的跨家審查
    other = dispatch.brief_pick(POL, SAMPLE, table, burn, "synthesis", "claude-opus")["review"]
    assert other["source"] == "cross_vendor" and other["class"] == "gemini-pro"


def test_brief_rejects_unknown_task_and_author(capsys: pytest.CaptureFixture):
    with pytest.raises(SystemExit):
        dispatch.main(["brief", "--task", "nope"])
    with pytest.raises(SystemExit):
        dispatch.main(["brief", "--task", "docs", "--author-class", "nope"])
    capsys.readouterr()


# ---------- brief --track 與 log --from-brief ----------

def track(capsys: pytest.CaptureFixture, state: Path, task: str = "docs", *options: str) -> tuple[dict, Path]:
    got = json.loads(run_main(capsys, "brief", "--task", task, "--track", "--json", *options))
    CREATED_BRIEF_IDS.add(got["brief_id"])
    path = dispatch.pending_dir(state) / f"{got['brief_id']}.json"
    assert Path(got["pending_file"]) == path and path.is_file()
    return got, path


def log_record(capsys: pytest.CaptureFixture, *argv: str) -> dict:
    out = run_main(capsys, "log", *argv, "--project", "OmniKit", "--note", TEST_MARK)
    return json.loads(out.splitlines()[0])


def test_track_writes_pending_and_text_shows_from_brief_template(isolated_state: Path, capsys: pytest.CaptureFixture):
    got, path = track(capsys, isolated_state)
    doc = json.loads(path.read_text(encoding="utf-8"))
    p = got["primary"]
    assert {k: doc[k] for k in ("task", "level", "class", "model", "thinking", "channel", "instance")} == {
        "task": "docs", "level": "medium", "class": p["class"], "model": p["model"], "thinking": p["thinking"],
        "channel": p["channel"], "instance": p["instance"]}
    assert set(dispatch.PENDING_FIELDS) <= set(doc) and datetime.fromisoformat(doc["ts"]).tzinfo is not None
    assert sorted(tree(isolated_state)) == [f"dispatch/pending/{got['brief_id']}.json"]   # 只多這一個檔

    text = run_main(capsys, "brief", "--task", "docs", "--track")
    bid = next(line.split("：", 1)[1].split("（")[0] for line in text.splitlines() if line.startswith("brief_id："))
    CREATED_BRIEF_IDS.add(bid)
    assert dispatch.BRIEF_ID_RE.match(bid) and (dispatch.pending_dir(isolated_state) / f"{bid}.json").is_file()
    assert f"log --from-brief {bid} --verdict <pass|fail|partial|skipped>" in text
    assert len(text.rstrip("\n").encode("utf-8")) <= 1500


def test_log_from_brief_fills_fields_computes_duration_and_cleans_up(isolated_state: Path, capsys: pytest.CaptureFixture):
    got, path = track(capsys, isolated_state)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["ts"] = (datetime.now(UTC) - timedelta(seconds=90)).isoformat(timespec="seconds")   # 假裝 90 秒前跑的 brief
    path.write_text(json.dumps(doc), encoding="utf-8")
    log_file = dispatch.log_path(isolated_state)

    # --dry-run：欄位照樣帶入、耗時照算，但不寫紀錄、不刪 pending
    dry = log_record(capsys, "--from-brief", got["brief_id"], "--verdict", "pass", "--dry-run")
    assert (dry["task"], dry["class"], dry["thinking"], dry["channel"], dry["instance"]) == (
        doc["task"], doc["class"], doc["thinking"], doc["channel"], doc["instance"])
    assert 89 <= dry["duration_sec"] <= 120
    assert path.is_file() and not log_file.exists()

    # 真的寫入：log.jsonl 多一行，pending 檔自動刪掉
    rec = log_record(capsys, "--from-brief", got["brief_id"], "--verdict", "pass")
    assert 89 <= rec["duration_sec"] <= 120 and rec["level"] == "medium" and rec["verdict"] == "pass"
    rows = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1 and rows[0]["task"] == "docs" and rows[0]["class"] == doc["class"] and rows[0]["note"] == TEST_MARK
    assert not path.exists()
    # 同一個 id 再記一次：pending 已經清掉，明確報錯，不會重複寫
    with pytest.raises(SystemExit):
        dispatch.main(["log", "--from-brief", got["brief_id"], "--verdict", "pass"])
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 1
    capsys.readouterr()


def test_log_from_brief_explicit_flags_win(isolated_state: Path, capsys: pytest.CaptureFixture):
    got, path = track(capsys, isolated_state, "docs", "--project", "Source Project", "--work", "w1")
    assert got["project"] == "Source Project"
    pending = json.loads(path.read_text(encoding="utf-8"))
    assert (pending["project"], pending["work_id"]) == ("Source Project", "w1")
    args = ("log", "--from-brief", got["brief_id"], "--verdict", "pass", "--dry-run")
    default = json.loads(run_main(capsys, *args).splitlines()[0])
    assert (default["project"], default["work_id"]) == ("Source Project", "w1")
    out = run_main(capsys, *args, "--task", "readonly", "--thinking", "high", "--duration-sec", "5",
                   "--project", "Override Project")
    rec = json.loads(out.splitlines()[0])
    assert (rec["task"], rec["thinking"], rec["duration_sec"]) == ("readonly", "high", 5.0)
    assert rec["class"] == got["primary"]["class"]     # 沒顯式給的仍由 pending 帶入
    assert rec["project"] == "Override Project"
    assert path.is_file()


def test_log_from_brief_carries_channel_and_instance(isolated_state: Path, capsys: pytest.CaptureFixture):
    bid = "b20261129-080000-c0ffee"
    CREATED_BRIEF_IDS.add(bid)
    pdir = dispatch.pending_dir(isolated_state)
    pdir.mkdir(parents=True)
    started = (datetime.now(UTC) - timedelta(seconds=30)).isoformat(timespec="seconds")
    (pdir / f"{bid}.json").write_text(json.dumps({
        "brief_id": bid, "ts": started, "task": "ui-small", "level": "medium", "class": "gemini-pro",
        "model": "gemini-4-neon", "thinking": "xhigh", "channel": "t3_cli", "instance": "antigravity_main"}), encoding="utf-8")
    rec = log_record(capsys, "--from-brief", bid, "--verdict", "pass", "--dry-run")
    assert (rec["task"], rec["class"], rec["thinking"], rec["channel"], rec["instance"]) == (
        "ui-small", "gemini-pro", "xhigh", "t3_cli", "antigravity_main")
    assert 29 <= rec["duration_sec"] <= 120
    over = log_record(capsys, "--from-brief", bid, "--verdict", "pass", "--dry-run", "--channel", "delegate_task", "--instance", "other")
    assert (over["channel"], over["instance"]) == ("delegate_task", "other")


def test_log_still_requires_task_class_thinking_without_from_brief(isolated_state: Path, capsys: pytest.CaptureFixture):
    for argv in (["log", "--verdict", "pass"],
                 ["log", "--verdict", "pass", "--task", "docs"],
                 ["log", "--verdict", "pass", "--task", "docs", "--class", "claude-opus"]):
        with pytest.raises(SystemExit) as exc:
            dispatch.main(argv)
        assert exc.value.code == 2
        assert "缺少必填參數" in capsys.readouterr().err
    # 三個都給就跟以前一樣能記；沒給 --channel 仍是 native
    rec = log_record(capsys, "--task", "docs", "--class", "claude-opus", "--thinking", "medium", "--verdict", "pass", "--dry-run")
    assert (rec["channel"], rec["instance"], rec["duration_sec"]) == ("native", "native", None)
    assert not dispatch.log_path(isolated_state).exists()


def test_log_from_brief_rejects_bad_or_missing_id(isolated_state: Path, capsys: pytest.CaptureFixture):
    outside = isolated_state / "dispatch" / "secret.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text(json.dumps({"task": "docs", "class": "claude-opus", "thinking": "medium"}), encoding="utf-8")
    for bad in ("../secret", "..\\secret", "a/b", "b-does-not-exist", "", "b-ok\n"):
        with pytest.raises(SystemExit):
            dispatch.main(["log", "--from-brief", bad, "--verdict", "pass", "--dry-run"])
    broken = dispatch.pending_dir(isolated_state)
    broken.mkdir(parents=True, exist_ok=True)
    (broken / "b-broken.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit):
        dispatch.main(["log", "--from-brief", "b-broken", "--verdict", "pass", "--dry-run"])
    capsys.readouterr()
    assert not dispatch.log_path(isolated_state).exists()


def test_review_fixes_brief_track_review_and_override_guards(isolated_state: Path, capsys: pytest.CaptureFixture):
    """跨家審查 P1-1 + P2-5：--author-class --track 寫審查路由、覆寫 --channel native／跨 driver 不殘留舊實例、7 天孤檔清理、極長實例保護。"""
    use_sample_profile(isolated_state)
    # 1. brief --task verify --author-class gemini-pro --track 應追蹤跨家審查路由 claude-fable，而非同模型主路由 gemini-pro
    got_v = json.loads(run_main(capsys, "brief", "--task", "verify", "--author-class", "gemini-pro", "--track", "--json"))
    CREATED_BRIEF_IDS.add(got_v["brief_id"])
    assert got_v["primary"]["class"] == "gemini-pro" and got_v["review"]["class"] == "claude-fable"
    pfile_v = Path(got_v["pending_file"])
    doc_v = json.loads(pfile_v.read_text(encoding="utf-8"))
    assert (doc_v["target"], doc_v["class"], doc_v["role"], doc_v["channel"], doc_v["instance"]) == (
        "review", "claude-fable", "reviewer", "native", "native")
    # 並同步驗證 --task verify --author-class claude-fable --track 追蹤跨家審查路由 gemini-pro（antigravity_main）
    got = json.loads(run_main(capsys, "brief", "--task", "verify", "--author-class", "claude-fable", "--track", "--json"))
    CREATED_BRIEF_IDS.add(got["brief_id"])
    assert got["primary"]["class"] == "gemini-pro" and got["review"]["class"] == "gemini-pro"
    pfile = Path(got["pending_file"])
    doc = json.loads(pfile.read_text(encoding="utf-8"))
    assert (doc["target"], doc["class"], doc["role"], doc["channel"], doc["instance"]) == (
        "review", "gemini-pro", "reviewer", "delegate_task", "antigravity_main")
    rec = log_record(capsys, "--from-brief", got["brief_id"], "--verdict", "pass", "--subject-pass", "no", "--dry-run")
    assert (rec["class"], rec["model"], rec["role"], rec["channel"], rec["instance"], rec["subject_pass"], rec["model_ok"]) == (
        "gemini-pro", "gemini-4-neon", "reviewer", "delegate_task", "antigravity_main", False, True)

    # 2. 非 verify 任務（如 synthesis）帶 --author-class --track 也記為 reviewer；無可派審查者加 --track 明確報錯不寫 pending
    syn = json.loads(run_main(capsys, "brief", "--task", "synthesis", "--author-class", "claude-fable", "--track", "--json"))
    CREATED_BRIEF_IDS.add(syn["brief_id"])
    syn_rec = log_record(capsys, "--from-brief", syn["brief_id"], "--verdict", "pass", "--subject-pass", "no", "--dry-run")
    assert (syn_rec["task"], syn_rec["role"], syn_rec["class"], syn_rec["instance"]) == (
        "synthesis", "reviewer", "gemini-pro", "antigravity_main")
    with pytest.raises(SystemExit):
        dispatch.main(["brief", "--task", "docs", "--author-class", "gemini-fast", "--track"])
    capsys.readouterr()

    # 3. 手動覆寫 --channel native 省略 --instance 不殘留外部實例；跨 driver 改 --class 不殘留舊 driver 的實例與管道
    docs_got, _ = track(capsys, isolated_state, task="docs")
    assert docs_got["primary"]["instance"] == "antigravity_main"
    ov_native = log_record(capsys, "--from-brief", docs_got["brief_id"], "--verdict", "pass", "--dry-run",
                           "--class", "claude-opus", "--thinking", "medium", "--channel", "native")
    assert (ov_native["class"], ov_native["channel"], ov_native["instance"]) == ("claude-opus", "native", "native")
    ov_cross = log_record(capsys, "--from-brief", docs_got["brief_id"], "--verdict", "pass", "--dry-run",
                          "--class", "claude-opus", "--thinking", "medium")
    assert (ov_cross["class"], ov_cross["channel"], ov_cross["instance"]) == ("claude-opus", "native", "native")

    # 4. 超過 7 天的舊 pending 孤檔在下次 write_pending 時自動清理
    old = dispatch.pending_dir(isolated_state) / "b20260101-000000-000000.json"
    old.write_text("{}\n", encoding="utf-8")
    old_ts = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    os.utime(old, (old_ts, old_ts))
    _, fresh = track(capsys, isolated_state, task="docs")
    assert not old.exists() and fresh.is_file()

    # 5. 極長實例名不切壞尾端 log 樣板與 Antigravity 四條收尾規定
    long_b = json.loads(json.dumps(got))
    for k in ("primary", "backup", "review"):
        if long_b.get(k):
            long_b[k]["instances"] = [f"antigravity_{'x' * 300}_{i}" for i in range(3)]
            long_b[k]["instance"] = long_b[k]["instances"][0]
    rendered = dispatch.brief_text(long_b)
    assert len(rendered.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    assert f"log --from-brief {got['brief_id']} --verdict <pass|fail|partial|skipped>" in rendered
    assert "4. 伺服器、watcher 一律背景啟動" in rendered


def test_review_fixes_brief_pick_burn_and_peer_review_policy():
    """跨家審查 P1-3：中級 burn 不誤派審查、單帳號 burn 維持跨家、Carbon 冷卻不降級用 Neon 審 Fable、備援註記保留。"""
    table = dispatch.resolved(POL, SAMPLE, "claude")
    burn_all = {"triggered": True, "author_driver": "claudeAgent", "swaps": [
        {"author_class": "claude-opus", "class": "claude-fable", "model": "claude-fable-5-2", "thinking": "high",
         "thinking_name": "effort", "instances": ["claude_only", "native"], "unverified": []},
        {"author_class": "claude-fable", "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "xhigh",
         "thinking_name": "effort", "instances": ["claude_only", "native"], "unverified": []},
    ]}
    # 1. 中級任務（docs）無 second_opinion，即使 burn=True 也不應誤派審查
    med_rev = dispatch.brief_pick(POL, SAMPLE, table, burn_all, "docs", "claude-opus")["review"]
    assert med_rev["source"] == "none"

    # 2. 個人層僅 1 個 Claude 實例時觸發 burn，不得吞掉唯一合法的跨家選項 gemini-carbon
    single_claude = {
        "instances": {
            "claude_only": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]},
            "ag_main": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro"]},
        },
        "visibility": "visible",
    }
    st_single = dispatch.resolved(POL, single_claude, "claude")
    single_rev = dispatch.brief_pick(POL, single_claude, st_single, burn_all, "synthesis", "claude-fable")["review"]
    assert single_rev["source"] == "cross_vendor" and single_rev["class"] == "gemini-pro"

    # 3. 正常時 Fable 與 Opus 的跨家審查均優先 Neon xhigh；Neon 不可用時退回 Carbon high 且 brief_text 保留「備援」註記
    fable_norm = dispatch.brief_pick(POL, SAMPLE, table, None, "synthesis", "claude-fable")["review"]
    assert (fable_norm["source"], fable_norm["class"], fable_norm["thinking"]) == ("cross_vendor", "gemini-pro", "xhigh")
    no_neon = dispatch.resolved(POL, SAMPLE, "claude",
                                judge=lambda i, m: (m != "gemini-4-neon", "單模型不可用"))
    fable_rev = dispatch.brief_pick(POL, SAMPLE, no_neon, None, "synthesis", "claude-fable")["review"]
    assert (fable_rev["source"], fable_rev["class"], fable_rev["thinking"]) == ("cross_vendor", "gemini-carbon", "high")
    opus_b = dispatch.brief_pick(POL, SAMPLE, no_neon, None, "synthesis", "claude-opus")
    assert opus_b["review"]["source"] == "cross_vendor" and opus_b["review"]["class"] == "gemini-carbon"
    assert "備援" in dispatch.brief_text({**opus_b, "profile": "sample"})

    # 4. 無 Fable 時審 Gemini 由 Opus xhigh 備援接手，brief_text 保留「備援」註記
    gem_no_fable = {"instances": {"ag": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro"]}}}
    gnf_b = dispatch.brief_pick(POL, gem_no_fable, dispatch.resolved(POL, gem_no_fable, "claude"),
                                None, "synthesis", "gemini-carbon")
    assert gnf_b["review"]["class"] == "claude-opus" and gnf_b["review"]["thinking"] == "xhigh"
    assert "備援" in dispatch.brief_text({**gnf_b, "profile": "test"})
