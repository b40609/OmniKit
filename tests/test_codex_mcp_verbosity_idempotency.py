"""Regression tests for Codex config.toml top-level key vs. managed MCP block idempotency."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import sync


def test_set_codex_top_level_key_never_injects_inside_mcp_block():
    """model_verbosity must be inserted BEFORE # --- omnikit:mcp:begin --- so sync --check stays idempotent."""
    raw = (
        'model = "gpt-5.3-codex"\n\n'
        f"{sync.CODEX_MCP_BEGIN}\n"
        "[mcp_servers.chrome_devtools]\n"
        'command = "node"\n'
        'args = ["server.js"]\n'
        f"{sync.CODEX_MCP_END}\n"
    )
    updated = sync.set_codex_top_level_key_toml(raw, "model_verbosity", "low")
    m = sync.CODEX_MCP_BLOCK.search(updated)
    assert m is not None
    assert "model_verbosity" not in m.group(0)
    assert updated.index('model_verbosity = "low"') < updated.index(sync.CODEX_MCP_BEGIN)


def test_adapt_mcp_spec_for_platform_converts_windows_appdata_on_posix():
    """On macOS/Linux, Windows cmd /c node %APPDATA%/npm/node_modules/... must not leak into MCP configs."""
    win_spec = {
        "command": "cmd",
        "args": [
            "/c",
            "node",
            "%APPDATA%/npm/node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js",
            "--isolated",
        ],
        "targets": ["claude", "codex", "antigravity"],
    }
    win_out = sync.adapt_mcp_spec_for_platform(win_spec, is_windows=True)
    assert win_out["command"] == "cmd"

    posix_out = sync.adapt_mcp_spec_for_platform(win_spec, is_windows=False)
    assert posix_out["command"] != "cmd"
    assert not any("%APPDATA%" in str(a) for a in posix_out["args"])
    assert "--isolated" in posix_out["args"]


def test_existing_key_inside_mcp_block_does_not_duplicate():
    """舊版錯把 model_verbosity 插在 CODEX_MCP_BEGIN 之後時，重跑必須搬移且不可產生重複鍵。"""
    import tomllib
    src = (
        'model = "o3"\n\n'
        '# --- omnikit:mcp:begin ---\n'
        'model_verbosity = "high"\n\n'
        '[mcp_servers.chrome]\n'
        'command = "npx"\n'
        'args = ["-y", "chrome-devtools-mcp"]\n'
        '# --- omnikit:mcp:end ---\n'
    )
    out = sync.set_codex_top_level_key_toml(src, "model_verbosity", "low")
    assert tomllib.loads(out)["model_verbosity"] == "low"
    assert out.count("model_verbosity") == 1
    assert out.index("model_verbosity") < out.index("# --- omnikit:mcp:begin ---")
    assert sync.set_codex_top_level_key_toml(out, "model_verbosity", "low") == out


def test_adapt_mcp_spec_uses_pinned_version_from_packages_txt(monkeypatch):
    """POSIX 退回 npx -y 時應優先使用 data/mcp/packages.txt 的固定版本，且正確正規化 scoped 套件反斜線。"""
    monkeypatch.setattr(sync.shutil, "which", lambda _name: None)
    pins = sync._load_mcp_package_pins(ROOT)
    assert "chrome-devtools-mcp" in pins and "@" in pins["chrome-devtools-mcp"]
    spec = {
        "command": "cmd",
        "args": ["/c", "node", "%APPDATA%/npm/node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js", "--isolated"],
    }
    adapted = sync.adapt_mcp_spec_for_platform(spec, is_windows=False, pins=pins)
    assert adapted["command"] == "npx"
    assert adapted["args"] == ["-y", pins["chrome-devtools-mcp"], "--isolated"]

    scoped = {
        "command": "cmd.exe",
        "args": ["/c", "node", r"%APPDATA%\npm\node_modules\@modelcontextprotocol\server-filesystem\dist\index.js", "/tmp"],
    }
    adapted_scoped = sync.adapt_mcp_spec_for_platform(
        scoped,
        is_windows=False,
        pins={"@modelcontextprotocol/server-filesystem": "@modelcontextprotocol/server-filesystem@0.6.2"},
    )
    assert adapted_scoped == {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem@0.6.2", "/tmp"],
    }
