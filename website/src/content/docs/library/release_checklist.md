---
title: "Release Checklist"
---

```
 ██████╗ ███╗   ██╗███████╗
██╔═══██╗████╗  ██║██╔════╝
██║   ██║██╔██╗ ██║█████╗
██║   ██║██║╚██╗██║██╔══╝
╚██████╔╝██║ ╚████║███████╗
 ╚═════╝ ╚═╝  ╚═══╝╚══════╝
```

[Full TUI logo artwork](https://github.com/noxgle/one/blob/main/one/assets/logo.txt)

Reproducible commands for verifying the `one-agent` package before publication.
Run from the repository root.

Steps 1–2 are the ordinary contributor gate; see
[Contributing to ONE](../handbook/development.md) for the full workflow and
`CONTRIBUTING.md` in the checkout. Steps 3–10 are maintainer release preparation
and must not be run as a substitute for the test gate on a feature branch.

## Prerequisites

```bash
# Activate the virtual environment (already created during setup)
source .venv/bin/activate
```

## 1. Full test suite

```bash
python -m pytest -q
```

## 2. Lint

```bash
python -m ruff check .
```

Also run `git diff --check` for whitespace errors in the staged diff.

## 3. Build packages

```bash
python -m build
```

Produces `dist/one-agent-*.tar.gz` and `dist/one-agent-*.whl`.

## 4. Twine check (wheel + sdist)

```bash
twine check dist/*
```

## 5. Dependency consistency

```bash
pip check
```

## 6. Fresh install outside checkout

```bash
# Install into a temporary venv from the built wheel
TMPDIR=$(mktemp -d)
python3 -m venv "$TMPDIR/test-env"
. "$TMPDIR/test-env/bin/activate"
python -m pip install --no-deps dist/one-agent-*.whl
# PYTHONPATH must NOT be set so the test resolves the installed package,
# not the source checkout.
env -u PYTHONPATH "$TMPDIR/test-env/bin/python" -c "import one; print(one.config.VERSION)"
env -u PYTHONPATH "$TMPDIR/test-env/bin/python" -c "from one.modes.print_mode import run_print_mode; print('import ok')"

# Same for the sdist (rebuild first, then install)
python -m build --sdist
env -u PYTHONPATH "$TMPDIR/test-env/bin/python" -m pip install --no-deps "$(ls dist/one-agent-*.tar.gz)"
env -u PYTHONPATH "$TMPDIR/test-env/bin/python" -c "import one; print(one.config.VERSION)"

rm -rf "$TMPDIR"
```

## 7. Archive allowlist inspection

```bash
# List all files in the wheel
unzip -l dist/one-agent-*.whl

# List all files in the sdist
tar tzf dist/one-agent-*.tar.gz
```

Verify archives exclude: `tests/`, `.one/`, `__pycache__/`, `.git/`, credentials,
and any private blobs. Wheels must not contain `*.egg-info/`; setuptools may
include only its generated `one_agent.egg-info/SOURCES.txt` manifest in the sdist.

## 8. Gitleaks — full-history scan

```bash
# Check the installed version's flag syntax first
gitleaks --help | grep -i redact || gitleaks version

# Full-history redacted scan (output redacted; secrets must never be printed)
gitleaks detect --source . --report-format json --report-path /tmp/gitleaks-report.json
# Inspect only finding types (not raw secrets):
jq '[.[].RuleID] | unique' /tmp/gitleaks-report.json
```

**Note:** Syntax (`--report-format`, `--report-path`) varies by gitleaks version.
Always check `gitleaks --help` for the exact flags on the installed version.

## 9. pip-audit — resolved-environment scan

```bash
# Scan the currently resolved environment.
pip-audit
# If a requirements file is introduced later, scan it explicitly with:
# pip-audit -r requirements.txt
```

## 10. License & fixture provenance

- Review all third-party licenses in `.venv/lib/python*/site-packages/*/LICENSE*`
- Verify test image fixtures (PNG/JPEG/WebP) are self-generated (see `_make_png`,
  `_make_jpeg` in test files) or have permissive licenses

## FONE release

FONE has its own version, changelog, distribution, and tag. Run from the
repository root; do not change or tag ONE unless it is also being released.

1. Review `services/fone/CHANGELOG.md` Unreleased entries; move only the
   release-ready entries to `## [X.Y.Z] — YYYY-MM-DD` and set
   `services/fone/fone/__init__.py:__version__` to that version.
2. Verify dynamic metadata and build checks:

   ```bash
   cd services/fone
   python -m build
   python -m twine check dist/*
   python -m pytest -q
   ruff check .
   cd ../..
   ```

3. Install ONE and FONE in their separate environments and run
   `scripts/test.sh fone-rpc` from the root; verify the same-commit Docker pin
   still equals `one/config.py:VERSION`.
4. Review the diff, then create and push `fone-vX.Y.Z`. The tag-triggered
   `.github/workflows/fone-release.yml` revalidates the version/changelog,
   tests, builds wheel + sdist, checks metadata and clean-install runtime version,
   and publishes through the `pypi-fone` Trusted Publishing environment.
5. Confirm the PyPI release and GitHub Release. If publication fails partway,
   do not reuse an uploaded filename; investigate the workflow and publish only
   missing artifacts through the authorized recovery path.

The first tag under this convention must be for the next actual FONE release;
do not retroactively tag an old release. Creating a tag publishes to PyPI, so it
requires explicit release authorization.

## Notes

- **Version rule:** ONE and FONE are independently versioned. Development changes
  go into the relevant `Unreleased` changelog; only release preparation bumps that
  package's version, as described in `AGENTS.md → Releases and user-visible changes`.
- **Secret/history scanning and GitHub security controls remain manual
  maintainer steps.** These are not automated in CI and must be run by an
  authorized maintainer with the necessary permissions.
- The `ONE_CODING_AGENT_DIR` environment variable must point to a scratch dir
  during tests (every CLI subprocess test uses a `tmp_path`-backed agent dir).
- CLI subprocess tests strip all inherited provider API keys via
  `_PROVIDER_KEY_NAMES` in `tests/test_image_cli_rpc.py`.
