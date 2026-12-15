# Contributing to OmniKit

Thank you for your interest in contributing to **OmniKit**! This guide covers our branch workflow, deterministic verification gates, testing standards, and privacy rules.

## Workflow

1. **Branch from `main`**: `main` is branch-protected. Create a focused feature or fix branch (or isolated Git worktree) for each change.
2. **Follow Conventional Commits**: Use standard prefixes (`feat(scope):`, `fix(scope):`, `docs(scope):`, `chore(scope):`, `test(scope):`, `perf(scope):`). Never pass `--no-verify` when committing or pushing.
3. **Keep PRs Scoped**: Separate refactors, feature additions, and tool-registry updates where practical. Refer to [AGENTS.md](AGENTS.md) for the single-source-of-truth file index.

## Mandatory Local Verification Gates

Before opening a pull request or marking work complete after modifying `engine/`, `scripts/`, `data/`, or `tests/`, run all checks below and ensure they pass with zero errors:

```powershell
# 1. Schema, feature manifest (Q21), and ~5 KB byte-budget ratchet validation
uv run engine/scripts/validate.py

# 2. Verify generated Codex & Claude Code plugin marketplaces match the registry
uv run engine/scripts/build.py --check

# 3. AST test-tampering protection lock
uv run engine/scripts/wiring_audit.py --check-tests --base origin/main

# 4. Unit & integration test suite (use --basetemp on Windows to avoid Temp permission conflicts)
uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"

# 5. Lint all modified Python files (0 errors required)
uv run --with ruff ruff check <modified_files.py>
```

If you modified a script under `engine/scripts/`, `engine/cockpit/`, or `scripts/` that supports `--selftest`, also run its self-test directly:

```powershell
uv run engine/scripts/<modified_script>.py --selftest
```

CI (`.github/workflows/validate.yml`) runs all 73 `--selftest` scripts, `build.py --check`, `pytest`, Windows PowerShell 5.1 & 7 matrix tests (including long/spaced/CJK paths under simulated `cp950`), and `gitleaks` secret/privacy scans.

## Testing & Guardrail Rules

- **Test Protection Lock**: Do not delete, comment out, or weaken existing assertions in `tests/` or `--selftest` blocks to make checks pass. `engine/scripts/wiring_audit.py --check-tests` compares test ASTs against the base branch and blocks CI on tampering. If a feature is intentionally retired and its tests must be removed or narrowed, document the reason in the commit message with `tests-removed: <concrete reason>`.
- **Home Directory Isolation**: Any test touching agent config paths (`~/.codex`, `~/.claude`, `~/.gemini`, `~/.omnikit`) must isolate the environment via `engine/scripts/homes.py::isolated_environ` so the contributor's real home directory is never modified.
- **No Uncommitted Temp Artifacts**: Do not leave `.pytest_cache` or scratch directories in the working tree.

## Feature Maturity Policy (`data/features.yaml`)

- Every user-facing capability is declared as `stable` or `experimental` in `data/features.yaml`.
- Experimental features must remain **default-off** (`default_enabled: false`), stay within the CI cap (`<= 2` active experimental features), and must not be documented as stable features in `README.md` (enforced by `engine/scripts/validate.py`).

## Public Repository Privacy Rules

This is a public repository. Never commit:
- API keys, tokens, private keys, or passwords
- Personal emails, personal account instance names, employer/private project identifiers, or Tailscale hostnames (use `*.example.ts.net` for docs/tests)
- Personal profiles under `data/profiles/` (only `data/profiles/default/` is tracked; personal profiles belong in `~/.omnikit/profiles/`)

In tests and fixtures, always use synthetic placeholders such as `ag_main`, `cl_a`, and `example`.

## Reporting Security Issues

Please report security vulnerabilities privately via [SECURITY.md](SECURITY.md) rather than opening a public issue or PR.
