## Summary

<!-- Briefly explain what this PR changes and why. Link any related issue(s). -->

-

## Scope & Impact

- **Affected agents**: <!-- e.g., OpenAI Codex / Claude Code / Antigravity / CI & Docs -->
- **Feature status (`data/features.yaml`)**: <!-- Stable / Experimental (default-off) / Docs & Governance only -->

## Verification

<!-- Paste the exact commands run and summarize their actual results. -->

- [ ] `uv run engine/scripts/validate.py`
- [ ] `uv run engine/scripts/build.py --check`
- [ ] `uv run engine/scripts/wiring_audit.py --check-tests --base origin/main`
- [ ] `uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q -p no:cacheprovider --basetemp "$env:TEMP\pytest-omnikit"`
- [ ] `uv run --with ruff ruff check <modified .py files>` (if Python files changed)
- [ ] Modified script `--selftest` (if applicable)

## Security & Hygiene Checklist

- [ ] No secrets, tokens, personal emails, internal hostnames, or personal profiles introduced (`gitleaks` / `privacy_rules.py` clean)
- [ ] No `--no-verify` used; no existing test assertions weakened or removed without `tests-removed: <reason>`
- [ ] No experimental features promoted into stable `README.md` sections
- [ ] Tests touching user config paths use isolated environments (`homes.py::isolated_environ`)
