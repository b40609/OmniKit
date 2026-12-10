"""WP-C：harness_hooks 依事件延遲匯入的回歸測試。

hook 每次都是新行程，模組匯入成本每次都付。這裡鎖住三件事：
1. 匯入時與常用放行路徑（PreToolUse 的 Bash、Read、Grep）不載入冷路徑標準庫（pathlib、threading、datetime…）；
2. 延遲替身（Path、模組層正規式、context manager）與原本的物件行為一致；
3. account_pool 信任比對改用 os.path 後，與 pathlib 版的結果相同。
"""
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import harness_hooks as hh

COLD = ("pathlib", "threading", "datetime", "fnmatch", "contextlib", "glob")


def _loaded_after(code: str) -> list[str]:
    """用 hook 實際的 -S -P 旗標起新直譯器，回傳執行 code 之後已載入的冷路徑模組。"""
    probe = (f"import sys;sys.path.insert(0,{str(SCRIPTS)!r});import harness_hooks as h;{code};"
             f"print(__import__('json').dumps(sorted(m for m in {COLD + ('shlex',)!r} if m in sys.modules)))")
    r = subprocess.run([sys.executable, "-S", "-P", "-c", probe], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "OMNIKIT_TRIPWIRE_LOG": "off"}, check=True)
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_import_does_not_load_cold_stdlib():
    assert _loaded_after("pass") == []


@pytest.mark.parametrize("tool,inp", [
    ("Read", {"file_path": "README.md"}),
    ("Grep", {"pattern": "def main", "path": "."}),
])
def test_read_grep_allow_path_stays_lean(tool, inp):
    code = (f"h.handle({{'hook_event_name':'PreToolUse','tool_name':{tool!r},'tool_input':{inp!r},"
            f"'cwd':{str(ROOT)!r},'session_id':'wpc'}},env={{'OMNIKIT_TRIPWIRE_LOG':'off'}})")
    assert _loaded_after(code) == []


def test_bash_allow_path_skips_pathlib():
    code = (f"h.handle({{'hook_event_name':'PreToolUse','tool_name':'Bash','tool_input':{{'command':'git status'}},"
            f"'cwd':{str(ROOT)!r},'session_id':'wpc'}},env={{'OMNIKIT_TRIPWIRE_LOG':'off'}})")
    loaded = _loaded_after(code)
    assert "threading" not in loaded and "datetime" not in loaded
    if sys.version_info >= (3, 13):  # 3.11／3.12 的 account_pool 比對照舊走 pathlib
        assert "pathlib" not in loaded


def test_lazy_patterns_match_eager_compile():
    lazies = {k: v for k, v in vars(hh).items() if isinstance(v, hh._LazyPattern)}
    lazies.update({f"stop:{k}": rx for k, rx in hh._STOP_SECRET_OUTPUT_RES})
    lazies.update({f"sql:{k}": rx for k, rx in hh._SQL_RULES})
    assert len(lazies) >= 50
    for name, lazy in lazies.items():
        eager = re.compile(*lazy._lazy_args)
        assert (lazy.pattern, lazy.flags) == (eager.pattern, eager.flags), name
        for sample in ("git commit --no-verify", ".env", "rm -rf build", "DROP TABLE x;", "sk-" + "a" * 24, ""):
            assert bool(lazy.search(sample)) == bool(eager.search(sample)), (name, sample)


def test_lazy_pattern_supports_all_pattern_methods():
    lazy = hh._lazy_re(r"(?P<w>a+)b")
    assert lazy.fullmatch("aab").group("w") == "aa"
    assert lazy.sub("x", "aab-ab") == "x-x" and lazy.subn("x", "ab")[1] == 1
    assert lazy.findall("ab aab") == ["a", "aa"] and [m.start() for m in lazy.finditer("ab-ab")] == [0, 3]
    assert lazy.split("1ab2") == ["1", "a", "2"] and lazy.groups == 1 and "w" in lazy.groupindex
    with pytest.raises(AttributeError):
        lazy.__nonexistent__  # noqa: B018


def test_lazy_path_resolves_to_real_pathlib():
    assert isinstance(hh.state_dir(), Path)
    assert hh.Path is Path


def test_lazy_contextmanager_and_lock_types(tmp_path):
    f = tmp_path / "harness" / "stop-guard-x.json"
    with hh._stop_guard_lock(f):
        assert f.with_suffix(".lock").exists()
    assert not f.with_suffix(".lock").exists()
    assert hh._stop_guard_lock.__wrapped__.__name__ == "_stop_guard_lock"
    assert type(hh._STOP_LOCK_GUARD) is type(threading.Lock())


@pytest.mark.parametrize("raw,sub", [
    ("engine/scripts/account_pool.py", ""), ("./engine//scripts/./account_pool.py", ""),
    ("account_pool.py", "engine/scripts"), ("../scripts/account_pool.py", "engine/scripts"),
    ("ENGINE/Scripts/Account_Pool.py", ""), ("git", ""), ("engine/scripts/account_pool.pyc", ""),
])
def test_account_pool_trust_matches_pathlib(raw, sub):
    cwd = str(ROOT / sub) if sub else str(ROOT)
    own = (SCRIPTS / "account_pool.py").resolve()
    p = Path(raw)
    if not p.is_absolute():
        p = Path(cwd) / p
    expected = os.path.normcase(str(p.resolve())) == os.path.normcase(str(own))
    assert hh._is_trusted_account_pool(raw, cwd=cwd) is expected
    assert hh._is_trusted_account_pool(str(own), cwd=None) is True
