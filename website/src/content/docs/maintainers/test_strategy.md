---
title: Test strategy and change-aware selection
---

ONE keeps the full test suite as the regression backstop, but it does not have
to run after every small edit. This page documents the three validation levels,
the change-aware selector, the CI layout, and the known constraints.

## Three validation levels

1. **Fast feedback after an edit** — `ruff check .` plus the tests directly
   related to the changed files, selected with `scripts/test-changed.sh`.
2. **Before finishing a task** — component and contract tests for the touched
   area and its dependencies (providers, tools, agent loop, modes, sessions, MCP,
   presets, compaction, runs). The selector picks these automatically.
3. **Full verification** — `.venv/bin/python -m pytest -q`, `ruff check .`, and
   `git diff --check`. Required before merge (CI baseline), nightly on the full
   matrix, and before a release.

Do not delete or weaken a test merely because it is slow. Optimize a test only
when its contract stays intact.

## Change-aware selection

```bash
scripts/test-changed.sh --base origin/main
scripts/test-changed.sh --base origin/main --dry-run
```

The wrapper runs `scripts/test_changed.py`, which:

- diffs the working tree and untracked files against the merge-base of `--base`
  (default: `origin/main`, then `main`), so committed and uncommitted work is
  included;
- maps changed paths to test modules with explicit per-component rules that can
  span components (for example, agent-loop changes pull in event-contract
  tests);
- merges and de-duplicates selections for multi-area changes;
- falls back to the **full suite** when a path is not mapped, when test
  infrastructure/CI/packaging/project configuration changed, or when a rule
  resolves to no existing test;
- treats documentation-only changes as needing no Python tests;
- prints the detected files, applied rules, selected tests, and any fallback
  reason, so a reviewer can audit the choice.

`--dry-run` (alias `--list`) prints the selection and the pytest command without
executing it.

When a selector result is uncertain, choose the wider set — never the narrower
one. `scripts/test.sh quick` is a `-m smoke` baseline only; it is not validation
of a specific change.

### `scripts/test.sh` suites

The suites (`quick`, `mcp`, `tui`, `providers`, `tools`, `auth`, `extensions`,
`cli`, `rpc`, `core`, `sessions`, `presets`, `compaction`, `runs`, `doctor`,
`fone`, `fone-rpc`, `failed`/`last`, `full`/`all`) are hand-maintained file
lists. They are not a complete dependency graph; a test missing from a suite
must be named explicitly or covered by the full run. `scripts/test.sh --help`
lists the current set.

`fone` and `fone-rpc` are different from every other suite: they run the
`services/fone` package in **its own virtualenv**
(`services/fone/.venv/bin/python`, overridable with `FONE_PYTHON`) and with the
FONE pytest configuration, from `services/fone` as the working directory. The
root suite never collects FONE tests and the FONE suite never imports `one`;
the two packages are only connected through the RPC process boundary. Without a
FONE venv these two suites exit with code 2 rather than silently passing.

## Markers

- `smoke` — fast local baseline (`scripts/test.sh quick`).
- `slow` — intentionally long runtime; a candidate for explicit long-running
  suites.
- `snapshot` — golden-file rendering regression tests.

Markers describe the nature and cost of a test, not a way to silently drop
coverage from CI.

## CI layout (`.github/workflows/ci.yml`)

- `lint` — `ruff check .`.
- `test-base` — the **complete suite** on Ubuntu / Python 3.12 with
  `--durations=30`. This is the required pre-merge gate.
- `test-changed` — pull requests only: the remaining OS/Python combinations
  (macOS 3.12/3.13, Ubuntu 3.13) run the change-selected tests. A selector
  fallback means the full suite runs there too.
- `test-full-matrix` — nightly schedule: the complete suite on Ubuntu/macOS and
  Python 3.12/3.13 with per-environment `--durations=30` reports.
- `build` and `docker` — packaging and container smoke checks, which cover
  different risks and are not replaced by unit tests.

### FONE path-based CI (`.github/workflows/fone.yml`)

`services/fone` has a separate workflow that runs only for paths that can move
the ONE–FONE boundary: `one/core/**`, `one/modes/rpc_mode.py`, `one/config.py`,
the packaging/image files (`pyproject.toml`, `.dockerignore`,
`services/fone/Dockerfile*`, `services/fone/compose.yml`) and `services/fone/**`.

- `fone-unit` — the whole FONE unit suite with `scripts/test.sh fone`.
- `fone-rpc-contract` — `scripts/test.sh fone-rpc`: the frozen RPC fixtures, the
  command catalog, and the rule that the `ONE_AGENT_VERSION` pin equals
  `one/config.py:VERSION`. `one-agent` is installed from the checkout so the
  live RPC replay is not skipped.
- `fone-image` — `docker build -f services/fone/Dockerfile -t fone:ci .` from the
  repository root plus `services/fone/scripts/docker_smoke.sh`, gated by a
  `changes` job that uses `fone_image_trigger_paths()` from `scripts/test_changed.py`.
  The same helper defines the selector rule, so CI and the selector cannot
  disagree about what the image boundary is.

FONE `integration`-marked tests stay opt-in (they need a reachable model
backend) and are never a required gate:
`FONE_TEST_LLAMA_URL=... bash services/fone/scripts/docker_integration.sh`.
A pull request touching only `website/**`, `landing_page/**`, or ONE areas
outside the list above runs no FONE job.

The former duplicate `tests/test_cross_platform_smoke.py` job was removed: the
file is already part of the full suite, and the macOS/Python 3.13 matrix entry
still exercises it through the selector.

## Duration reports

The full runs use `--durations=30` (with `-p no:cacheprovider`) so each
environment reports its 30 slowest tests. Review these to separate genuinely
expensive tests from tests that wait unnecessarily, spawn subprocesses, or repeat
fixture setup. Do not change a test only to lower a measured duration.

### Observed local baseline

On Linux / Python 3.12 (2026-12-03) the complete suite was
`3793 passed, 2 skipped in 779.83 s`. The 30 slowest entries were dominated by:

- real subprocess/CLI dispatch and TUI pilot tests (`test_tui_streaming`,
  `test_auth_and_cli`, `test_intake`, `test_rpc_mode`, `test_skills`), which do
  real work rather than idle;
- deliberate timeout tests (`test_provider_timeout_regression`,
  `test_agent_steering`) that must wait out a configured deadline;
- multi-adapter persistence tests (`test_agent_tool_parsing`) replaying native
  call/result pairs.

These are candidates for careful fixture/subprocess reduction, not for deletion
or weakened assertions. The two ~10 s timeout tests genuinely assert a timeout
contract; they remain in the suite.

## xdist (experimental, not default)

`pytest-xdist` is not installed or enabled by default. Tests share
`ONE_CODING_AGENT_DIR`, temporary files, ports, and subprocesses; running them in
parallel without per-worker state isolation risks flaky failures. To evaluate it:

1. Measure the current sequential time and CPU/RAM use.
2. Give every worker its own state directory (for example, derive it from the
   xdist worker id) and audit ports, subprocesses, and order-dependent tests.
3. Run `python -m pytest -q -n auto --durations=30` on Linux and compare time and
   stability against the sequential run, repeatedly.
4. Enable it only after isolation is proven and the gain is measurable.

Until then, `-n auto` must not become a default command.

## Timeout regression tests

`tests/test_provider_timeout_regression.py` uses idle windows far wider than the
simulated fragment gaps (for example, a 0.4 s window with 0.15 s gaps and a
stream longer than one window). A test that only barely races the deadline is
flaky under runner load; the contract — fragments extend the idle window and
emit progress, and a genuinely stalled stream still times out — is preserved by
separate tests.
