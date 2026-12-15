# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `1.0.x` (latest release tag) | Yes |
| `< 1.0.0` | No |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Use GitHub's private vulnerability reporting for this repository:

- **GitHub Security Advisories**: https://github.com/b40609/OmniKit/security/advisories/new

When reporting, please include:
1. The affected component (e.g., `engine/scripts/harness_hooks.py`, `engine/scripts/codex_hooks.py`, `engine/cockpit/server.py`, `engine/scripts/sync.py`, or `engine/scripts/install.ps1`).
2. A minimal reproduction case (exact command, hook payload, or HTTP request) and platform details (Windows 11 build, PowerShell version, agent CLI version).
3. Potential impact (e.g., guardrail bypass, secret exposure, path traversal, or unintended file deletion).

We aim to acknowledge reports within 72 hours and coordinate a fix and disclosure timeline with the reporter.

## Security Architecture & Attack-Surface Controls

OmniKit manages configuration and hook execution across coding agents (**OpenAI Codex**, **Claude Code**, and **Antigravity**) and exposes an on-demand local web console. The codebase enforces deterministic controls across four primary boundaries:

### 1. Deterministic Agent Tool-Call Guardrails
Implemented in `engine/scripts/harness_hooks.py` and registered across Codex (`engine/scripts/codex_hooks.py`), Claude Code, and Antigravity:
- **Tier 1 (Hard Deny)**:
  - Blocks reading/writing secret files (`.env`, `.env.local`, `*.pem`, `*.key`, `*.secret.key`, `cookies*.txt`, `id_rsa`, etc.) across file tools, shell commands, and Codex `apply_patch` while allowing template files (`.env.example`, `.env.sample`, `.env.template`).
  - Blocks verification/hook bypass flags and environment variables (`git commit/push --no-verify`/`-n`, `git -c core.hooksPath=...`, `HUSKY=0`, `SKIP=...`, `PREK_SKIP`, `GIT_CONFIG_PARAMETERS`).
  - Blocks bulk linter/gate tampering (`>= 3` ignore/disable/skip additions in one edit).
  - Blocks piped test-runner false-greens (`pytest`/`npm test`/`cargo test`/`go test` piped to filters without `pipefail`/`PIPESTATUS`).
  - Uses quote-aware shell segmentation and recursive unwrapping for nested `bash -c`, `pwsh -Command` / script blocks, and `cmd /c` invocations.
- **Tier 2 (9 Destructive Command Classes)**:
  - Gates file deletion, recursive directory wipes, `git reset --hard`, `git push -f`/`--force-with-lease`/`+refspec`, `git clean -f`, DB `DROP`, `TRUNCATE`/`DELETE FROM` without `WHERE`/`FLUSHALL`, schema `ALTER TABLE`, and forced branch deletion.
  - Triggers native `ask` approval on Claude Code; enforces hard `deny` on Codex and Antigravity (requiring explicit user approval and re-submission with a trailing unquoted `# omnikit:user-confirmed` comment).

### 2. Local Cockpit HTTP Server Boundary
Implemented in `engine/cockpit/server.py`:
- Binds exclusively to `127.0.0.1:3780` by default (with `SO_EXCLUSIVEADDRUSE` on Windows to prevent port hijacking).
- Enforces an explicit `Host` allowlist (`127.0.0.1`, `localhost`, `::1`, and optional local Tailscale MagicDNS host) to block DNS rebinding.
- Enforces read-only mode (`403` on `POST`/`PATCH`) for any non-local or proxied requests (`Tailscale-User-Login`, `X-Forwarded-For`, etc.).
- Requires a per-instance `X-OmniKit-Token` header plus matching `Origin` and `Sec-Fetch-Site` validation for local write endpoints.
- Sets `Cache-Control: no-store` on API responses and strips URL query strings from server logs.

### 3. Supply-Chain, Filesystem & Credential Hygiene
- **Pinned Binaries with SHA256 Verification**: `engine/scripts/install.ps1` verifies SHA256 checksums for pinned versions of `uv`, `gh`, and `gitleaks` before installation.
- **Zero Recursive Deletion**: `engine/scripts/sync.py` prohibits recursive directory deletion; Directory Junctions are removed only with `os.rmdir`, and clean installs run from `~/.omnikit/current` to prevent destructive traversal into user working trees.
- **Secret & Privacy Scanning in CI**: `.github/workflows/validate.yml` runs pinned, SHA256-verified `gitleaks v8.30.1` over full Git history, checks `.github/gitleaks-tree.toml` via `engine/scripts/privacy_rules.py`, and verifies UTF-16 and commit-message leak detection E2E.
- **No Plaintext Credentials**: Tools requiring API keys read from environment variables only; T3 Code account discovery reads cached quota metadata without touching OAuth tokens.

### 4. Known Boundaries & Threat Model Limitations
- Hooks fail open (`exit 0`) on unexpected internal errors to avoid bricking interactive agent sessions, logging sanitized error metadata to `<state_dir>/harness/hook-errors.jsonl` surfaced by `engine/scripts/doctor.py`.
- On OpenAI Codex, newly added or modified hooks in `~/.codex/config.toml` remain inactive until explicitly trusted by the user via `/hooks` (CLI) or Settings -> Hooks (desktop).
- `engine/scripts/done_check.py` verifies mechanical consistency (receipt structure, evidence file existence/freshness, `.skip` patterns, git dirty state); it does not semantically prove runtime correctness on its own.
