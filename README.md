<div align="center">

**English** | [繁體中文](README.zh-TW.md)

# OmniKit

**One declarative configuration, deterministic guardrail, and cross-session memory layer for OpenAI Codex, Claude Code, and Antigravity.**

[![CI](https://github.com/b40609/OmniKit/actions/workflows/validate.yml/badge.svg)](https://github.com/b40609/OmniKit/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/b40609/OmniKit?color=2456d6)](https://github.com/b40609/OmniKit/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-2456d6.svg)](LICENSE)
[![Python 3.11–3.14](https://img.shields.io/badge/Python-3.11--3.14-3776ab.svg)](engine/scripts/sync.py)
[![Platform: Windows 11](https://img.shields.io/badge/Platform-Windows%2011-26251e.svg)](docs/install.md)
[![Agents: Codex · Claude Code · Antigravity](https://img.shields.io/badge/Agents-Codex%20%C2%B7%20Claude%20Code%20%C2%B7%20Antigravity-2456d6.svg)](#cross-agent-compatibility-matrix)

[Quickstart for Codex](#openai-codex-integration--quickstart) · [Why OmniKit](#why-omnikit-matters-for-the-coding-agent-ecosystem) · [Compatibility Matrix](#cross-agent-compatibility-matrix) · [Security & Testing](#security-testing--maintenance) · [Slot Board](https://b40609.github.io/OmniKit/)

</div>

---

**OmniKit** solves configuration drift, prompt bloat, and probabilistic safety decay across coding agents. Write your safety baseline, skills, MCP servers, and deterministic hooks once, then reconcile them without a state ledger across **OpenAI Codex**, **Claude Code**, and **Antigravity**—with first-class **Windows 11** support (PowerShell 5.1 & 7), zero GitHub account requirement, dry-run previews (`-WhatIf`), and one-command clean uninstall.

Prompt-only rules decay in long sessions, and maintaining separate rule files, skills, MCP configs, and hooks across Codex and other agents quickly diverges. OmniKit compiles a tight always-on rule budget (~5 KB), enforces two-tier deterministic `PreToolUse` / `Stop` / `PreCompact` hooks directly in `~/.codex/config.toml` (and Claude Code / Antigravity thin plugins), and ships an on-demand local cockpit (`127.0.0.1:3780`) plus local Git `NOW.md` handoff.

## Why OmniKit Matters for the Coding-Agent Ecosystem

- **~5 KB Byte-Budget Ratchet (`data/rules/budget.yaml`)**: Always-on rules and auto-triggered skill descriptions are hard-capped in CI (`<= 5,800 B` for Codex `~/.codex/AGENTS.md` managed block vs. the 32 KiB platform cap; `<= 2,800 B` combined for 6 auto-triggered skills). All 7 manual skills declare `allow_implicit_invocation: false` in `agents/openai.yaml` (Codex) and `disable-model-invocation: true` (Claude Code / Antigravity) for **0 B startup context overhead**.
- **Two-Tier Deterministic Security Guardrails (`engine/scripts/harness_hooks.py`, `engine/scripts/codex_hooks.py`)**:
  - **Tier 1 (Hard Deny)**: Blocks reading/writing secret files (`.env`, `.env.local`, `*.pem`, `*.key`, `id_rsa`, `cookies*.txt`, etc., while permitting `.env.example`/`.template`), blocks hook/verification bypasses (`git commit/push --no-verify`, `HUSKY=0`, `SKIP=...`, `core.hooksPath` overrides), blocks bulk linter/gate disabling (`>= 3` ignore/skip additions in one edit), and blocks test-runner pipe false-greens (`pytest | tail` without `pipefail`/`PIPESTATUS`).
  - **Tier 2 (9 Destructive Command Classes)**: Gates file/directory wipes, `git reset --hard`, `git push -f` / `--force-with-lease`, `git clean -f`, DB `DROP` / `TRUNCATE` / unguarded `DELETE FROM` / `ALTER TABLE`, and forced branch deletion. On **Codex**, where `PreToolUse` `ask` is parsed but not enforced as an interactive prompt, OmniKit deterministically returns `deny` and requires explicit user approval via a trailing `# omnikit:user-confirmed` comment.
- **Anti-Fake-Completion & Real-Browser Verification (`engine/scripts/done_check.py`, `engine/skills/omnikit-verify/SKILL.md`)**: Tracks `.skip` / `xit` / `@pytest.mark.skip` fake-green tests and unverified completion claims (default `log` mode; toggleable to `block` in Cockpit), paired with real-browser 0-error checks via Chrome DevTools MCP and an AST test-tampering lock (`engine/scripts/wiring_audit.py --check-tests`).
- **Development preview** (after v1.1.0) — The local Cockpit compares project needs with existing tools on first use. It [rechecks every seven days](docs/install.md#首頁工具建議與每週重查) while active and catches up on the next visit. Weekly checks can refresh public tool decisions from GitHub. You can turn off updates. Disabling or restoring a supported plugin takes an explicit click.
- **On-Demand Local Cockpit (`http://127.0.0.1:3780/`)**: Launches on demand (`uv run --python '>=3.11,<3.15' scripts/cockpit.py open` or `$ok 面板`) with zero background daemon or login autostart by default. Provides three focused views—**Environment Settings**, **Health Diagnostics** (cross-agent reconciliation + memory round-trip checks), and **Memory Browser**—hardened with loopback binding, `SO_EXCLUSIVEADDRUSE`, Host allowlisting, and `X-OmniKit-Token` + `Origin` / `Sec-Fetch-Site` CSRF checks.
- **Zero-Account `NOW.md` Handoff & Cross-Session Memory (`engine/scripts/status.py`, `engine/scripts/omnikit_mem.py`)**: Initializes a local Git state repo at `~/.omnikit/status` with a `<= 6 KB` `NOW.md` status board per project, plus a zero-dependency bilingual bigram FTS5 memory store (`search` -> `context` -> `get`) with `<= 1,000 B` session-start injection and 0-byte blind-review isolation.
- **Vetted Tool Registry & Dual Plugin Marketplaces (`data/tools/`, `.agents/plugins/marketplace.json`)**: Maintains **36 vetted tool cards** across **26 slots** in **12 modules** (browsable on the [Slot Board](https://b40609.github.io/OmniKit/)), generating synchronized marketplaces for both **OpenAI Codex** and **Claude Code** from a single source of truth.

## OpenAI Codex Integration & Quickstart

> **Upgrading from v1.0.0?** Review the automatic approval setting for Chrome DevTools MCP. The old installer could enable it without explicit consent or stop at a non-interactive prompt. v1.1.0 includes the [consent fix](https://github.com/b40609/OmniKit/pull/132) and [installer fixes](https://github.com/b40609/OmniKit/pull/141).

### Prerequisites

- **Windows 11** (PowerShell 5.1 or PowerShell 7) and [Git](https://git-scm.com/download/win)
- At least one supported agent installed: **OpenAI Codex**, **Claude Code**, or **Antigravity**
- Optional: [Node.js LTS](https://nodejs.org/) for the browser verification MCP (`chrome-devtools-mcp`)
- **No GitHub account required.** `install.ps1` pins and SHA256-verifies `uv`, `gh`, and `gitleaks` into `%LOCALAPPDATA%\Programs\` (reusing existing binaries and leaving your `PATH` untouched). The installer uses `uv` to select or download Python 3.11–3.14.

### 1. Install v1.1.0 (Windows 11 PowerShell)

For a **new installation**, use an empty destination. The commands below check out the v1.1.0 tag and use it for both preview and installation. Keep the checkout in place. For an existing installation, follow the upgrade instructions below.

You don't need to install uv first. On a clean machine, the antivirus check may show “待驗證” (pending) during preview. Installation downloads uv, verifies its SHA256 and runs `uv --version` before connecting any agents. Missing npm only skips the optional browser package.

```powershell
& {
    git clone --single-branch --branch v1.1.0 https://github.com/b40609/OmniKit.git "$env:USERPROFILE\OmniKit"
    if ($LASTEXITCODE -ne 0) { throw "Clone failed. Use an empty destination." }
    Set-Location -LiteralPath "$env:USERPROFILE\OmniKit" -ErrorAction Stop
    git checkout --detach refs/tags/v1.1.0
    if ($LASTEXITCODE -ne 0) { throw "Could not check out tag v1.1.0." }

    powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Tag v1.1.0 -WhatIf
    if ($LASTEXITCODE -ne 0) { throw "Resolve the preflight errors before installing." }
    powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\install.ps1 -Tag v1.1.0
    if ($LASTEXITCODE -ne 0) { throw "Installation failed. Check the output above." }
}
```

If antivirus blocks uv, keep protection enabled. Ask IT for an approved [uv installation](https://docs.astral.sh/uv/getting-started/installation/) and confirm `uv --version` in a new PowerShell window. After resolving a preview or uv error, return to the same checkout and repeat only the preview and install commands with their exit checks. Do not fetch tags between preview and installation.

**Upgrade an existing standard installation** from its original checkout. Back up your agent settings and check that `git status --short` is empty. Run `git fetch --no-tags origin tag v1.1.0`, then `git checkout --detach refs/tags/v1.1.0`. Stop if either fails. Run the two `powershell` commands above in order, reviewing the preview before applying. Upgrading cannot restore formatting already lost in v1.0.0.

### 2. Enable Hooks in Codex & Verify

1. **Review the OmniKit hooks in Codex.** Open `/hooks` in Codex CLI or **Settings → Hooks** in Codex desktop. Check the commands for `PreToolUse`, `SessionStart`, `PreCompact`, and `Stop` before trusting them. Codex may ask again when an upgrade changes a command or its path.
2. **Run diagnostics & read-only reconciliation**:
   ```powershell
   $uv = (Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
   if (!$uv) { $uv = "$env:LOCALAPPDATA\Programs\uv\uv.exe" }
   & $uv run --python '>=3.11,<3.15' engine/scripts/sync.py sync --check   # Read-only drift check (exits non-zero on drift)
   & $uv run --python '>=3.11,<3.15' engine/scripts/doctor.py              # End-to-end health, startup token audit & hook check
   & $uv run --python '>=3.11,<3.15' scripts/cockpit.py open               # Open on-demand local Cockpit at http://127.0.0.1:3780/
   ```
3. **Use the 4 day-to-day entry points** (use `$` in Codex, `/` in Claude Code & Antigravity):
   - `$omnikit` (or `$ok`): unified command menu
   - `$ambitious <topic>`: deep architectural breakdown (`audit` for repo health, `sweep` for cleanup)
   - `$ok 驗收` (`omnikit-verify`): real-runtime & browser verification before claiming done
   - `$ok 交接` (`omnikit-handoff`): clean cross-session handoff via `NOW.md`

### Alternative: Codex Plugin Marketplace or Standalone Skills (Cross-Platform)

If you are on macOS/Linux or only want individual plugins/skills without full Windows sync:

```bash
# Add OmniKit as a Codex plugin marketplace (.agents/plugins/marketplace.json)
codex plugin marketplace add b40609/OmniKit
codex plugin add frontend-design@omnikit-b40609

# Or install individual OmniKit skills directly (also indexed on Skills Directory)
npx -y skills add b40609/OmniKit --skill omnikit-setup --agent codex
npx -y skills add b40609/OmniKit --skill omnikit-mem --agent codex
npx -y skills add b40609/OmniKit --skill ambitious --agent codex
```

### Safe Config Handling & Clean Uninstall

- **Non-destructive**: Existing rules in `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`, and `~/.gemini/{AGENTS,GEMINI}.md` stay outside OmniKit's managed block, with automatic `.pre-omnikit` backups on first connect. Manual edits inside managed blocks are preserved rather than overwritten.
- **Removal** — Run this from the checkout you installed. If installation stopped partway through, keep the checkout and installation record until cleanup finishes. Upgrading from a version that already rewrote your files cannot recover the original whitespace or encoding without a pre-install copy.
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File engine\scripts\uninstall.ps1
  ```

## Cross-Agent Compatibility Matrix

Every capability below is verified directly against `engine/scripts/sync.py`, `engine/scripts/codex_hooks.py`, `engine/scripts/harness_hooks.py`, and `engine/scripts/homes.py`.

| Capability | OpenAI Codex | Claude Code | Antigravity |
|---|---|---|---|
| **Managed Rules Sync** | Managed block in `~/.codex/AGENTS.md` (`<= 5,800 B` CI ratchet; `.pre-omnikit` backup) | Managed `@import` block in `~/.claude/CLAUDE.md` | Split `~/.gemini/AGENTS.md` (shared) + `GEMINI.md` (personal), each `<= 24,000 B` |
| **Skills Sync** | Directory Junctions in `~/.codex/skills` | Directory Junctions in `~/.claude/skills` (+ 3rd-party mirror across profiles) | Native path references in `~/.gemini/config/skills.json` |
| **0 B Manual Skill Gating** | `agents/openai.yaml` (`allow_implicit_invocation: false`) on all 7 manual skills | `disable-model-invocation: true` in `SKILL.md` frontmatter | `disable-model-invocation: true` in `SKILL.md` frontmatter |
| **MCP Reconciliation** | `codex mcp` CLI + TOML-verified `default_tools_approval_mode` (consent-gated) | Local thin plugin `omnikit@omnikit-local` (`.mcp.json`) | Thin plugin `config/plugins/omnikit/mcp_config.json` (leaves top-level MCP untouched) |
| **Two-Tier Deterministic Hooks** | Hooks in `~/.codex/config.toml` (`PreToolUse`, `SessionStart`, `PreCompact`, `Stop`; Tier 2 hard-denies pending `# omnikit:user-confirmed`) | Thin plugin hooks (`PreToolUse`, `PostToolUse` Ruff, `PreCompact`, `Stop`, `SubagentStop`; Tier 2 triggers native `ask`) + `permissions.deny` | Thin plugin `hooks.json` (`PreToolUse`, `PostToolUse`, `Stop`; camelCase protocol adapter; Tier 2 hard-denies pending confirmation) |
| **Multi-Account / Instance Discovery** | `CODEX_HOME` + T3 Code instance discovery (`homes.py`) | `CLAUDE_CONFIG_DIR` + T3 Code instances (`homes.py`) | `~/.gemini` + all T3 Code instances (`homes.py`) |
| **Plugin Marketplace** | `.agents/plugins/marketplace.json` (`codex plugin marketplace add b40609/OmniKit`) | `.claude-plugin/marketplace.json` (`/plugin marketplace add b40609/OmniKit`) | Local thin plugin per instance |

## Security, Testing & Maintenance

OmniKit is built and maintained with deterministic CI gates rather than ad-hoc scripts:

- **Automated CI on Every Push & PR ([`.github/workflows/validate.yml`](.github/workflows/validate.yml))**:
  - **`validate` job (Ubuntu)**: Schema & budget-ratchet validation (`engine/scripts/validate.py`), marketplace consistency (`engine/scripts/build.py --check`), AST test-tampering protection (`engine/scripts/wiring_audit.py --check-tests`), **73 offline `--selftest` scripts** (covering hooks, TOML/JSON patching, memory isolation, sync, dispatch, and eval pipelines), and **2,411 `pytest` tests** across `tests/`.
  - **`windows` job (PowerShell 5.1 & PowerShell 7 matrix)**: Re-runs the full validation suite plus `preflight.ps1 -SelfTest`, `install.ps1 -SelfTest`, and `install.ps1 -WhatIf` inside long paths containing spaces and CJK characters under simulated `cp950`.
  - **`secrets` job**: Runs pinned, SHA256-verified `gitleaks v8.30.1` against full Git history, checks privacy rules (`.github/gitleaks-tree.toml` + `engine/scripts/privacy_rules.py`), and executes real UTF-16 & commit-message secret-leak E2E regressions.
- **Release & Feature Discipline**: Semantic releases (`v0.1.0` through `v1.1.0`), protected `main` branch with PR workflow, cross-model review with a 3-round circuit breaker (`data/rules/dispatch.md`), and a CI-enforced feature maturity manifest (`data/features.yaml`) that strictly isolates stable features from default-off experimental work.
- **Local Verification Commands** (run before every commit/PR):
  ```powershell
  uv run --python '>=3.11,<3.15' engine/scripts/validate.py
  uv run --python '>=3.11,<3.15' engine/scripts/build.py --check
  uv run --python '>=3.11,<3.15' engine/scripts/wiring_audit.py --check-tests --base origin/main
  uv run --python '>=3.11,<3.15' --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"
  ```

### Governance & Documentation

- **Security Policy**: [SECURITY.md](SECURITY.md) — threat model, deterministic guardrail architecture, Cockpit security boundary, and vulnerability reporting
- **Contributing Guide**: [CONTRIBUTING.md](CONTRIBUTING.md) — PR workflow, mandatory verification gates, test-protection lock, and privacy rules
- **Engineering Baseline**: [AGENTS.md](AGENTS.md) — single source of truth index for contributors and coding agents
- **Detailed Guides (Traditional Chinese)**: [README.zh-TW.md](README.zh-TW.md) · [Install](docs/install.md) · [Usage](docs/usage.md) · [Dispatch](docs/dispatch.md) · [Architecture](docs/architecture.md) · [Maintainer](docs/maintainer.md) · [CLI Feature Comparison](docs/cli-features.md) · [New Machine Starter](docs/starter.md)

## Credits & License

Built on [uv](https://github.com/astral-sh/uv), [gitleaks](https://github.com/gitleaks/gitleaks), [GitHub CLI](https://github.com/cli/cli), and [Floorplan](https://github.com/haydenschmitty/floorplan). Released under the [MIT License](LICENSE).
