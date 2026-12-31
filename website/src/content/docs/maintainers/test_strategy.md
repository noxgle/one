---
title: Test strategy and change-aware selection
---

ONE keeps the full test suite as the regression backstop, but it does not have
to run after every small edit. This page documents the two validation stages, the
change-aware selector, the marker tiers, the CI layout, and the measured durations.

## Two validation stages

1. **Stage 1 — while editing**, after an edit or a completed subtask: `ruff check .`
   plus the tests related to the changed files — `scripts/test-changed.sh --base
   origin/main`, one focused test, or one focused component suite. A documentation-only
   change needs no Python test run. The selector prints the files it detected, the rules
   it applied, the selected tests, and a `stage 1` line, so a fast run is never mistaken
   for the gate below.
2. **Stage 2 — once**, before a PR is opened or marked ready for review:
   `.venv/bin/python -m pytest -q`, plus `scripts/test.sh fone` and
   `scripts/test.sh fone-rpc` when the change touches `services/fone/**`,
   `one/core/**` or `one/modes/rpc_mode.py`, then `ruff check .` and
   `git diff --check`, and the packaging, Docker or docs checks the area requires.
3. **CI stays authoritative** in both cases: the complete suite runs on the
   Linux/Python 3.12 baseline for every PR, and the full OS/Python matrix runs nightly
   and before a release. A stage-1 run never replaces that gate.

`scripts/test.sh quick` is a `-m smoke` baseline only; it is not validation of a
specific change, and it never replaces stage 2.

Do not delete or weaken a test because it is slow. Optimize a test only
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
- maps golden artifacts under `tests/snapshots/` onto the test modules that render
  or read them (`tests/snapshots/tui/**` → the TUI golden, stream, transcript and
  rendering modules; `tests/snapshots/rpc/**` → the RPC snapshot and RPC-mode
  modules). They are outputs of specific tests, not shared infrastructure, so they
  no longer trigger the full suite — which every version bump used to pay, because
  the three TUI goldens render the version string. A committed snapshot file that no
  rule covers still falls back, with a reason that says so, and
  `tests/test_test_changed.py` fails if a committed golden is neither mapped nor
  deliberately listed as unmapped;
- names the exact reader of every golden. A directory rule can only say which family
  of tests a snapshot belongs to; `tests/snapshots/tui/new.txt` satisfies one, selects
  the right modules, and is still compared by nobody. `GOLDEN_READERS` maps each
  committed golden to the module that asserts it, the selector unions those readers
  with the family rule, and `golden_reader_gaps()` reads the reader module's own
  source to confirm it references the file. An orphan golden, an empty or missing
  reader entry, a reader that never names the golden, and a manifest entry for a
  golden that is no longer committed are all reported gaps; the one golden nothing
  reads today is declared in `UNREFERENCED_SNAPSHOTS` on purpose;
- treats documentation-only changes as needing no Python tests;
- prints the detected files, applied rules, selected tests, and any fallback
  reason, so a reviewer can audit the choice.

The wall-clock budget follows the selection: `--timeout` defaults to
`DEFAULT_TIMEOUT_SECONDS` (900 s) for a mapped selection and
`FULL_SUITE_TIMEOUT_SECONDS` (1800 s) when the selection *is* the full suite,
because a full-suite fallback measured 686 s on a CI Python 3.13 runner and the
previous single 900 s default left under four minutes of margin — a slower runner
turned a green change into exit 124 instead of a test result. An explicit
`--timeout` always wins and is never widened for the caller; the effective budget
is printed as a `time budget:` line before anything runs. The `test-changed` job
ceiling in `.github/workflows/ci.yml` must stay above the larger budget so the
selector is the layer that reports the timeout.

`--dry-run` (alias `--list`) prints the selection and the pytest command without
executing it.

When a selector result is uncertain, choose the wider set — never the narrower
one. `scripts/test.sh quick` is a `-m smoke` baseline only; it is not validation
of a specific change.

### `scripts/test.sh` suites

The suites (`quick`, `slow`, `mcp`, `tui`, `providers`, `tools`, `auth`, `extensions`,
`cli`, `rpc`, `core`, `sessions`, `presets`, `compaction`, `runs`, `doctor`,
`fone`, `fone-rpc`, `failed`/`last`, `full`/`all`) are hand-maintained file
lists. They are not a complete dependency graph; a test missing from a suite
must be named explicitly or covered by the full run. `scripts/test.sh --help`
lists the current set. The only exemption is a module whose whole file carries the
`slow` marker: the `slow` tier and the full run cover it. A module in neither
category is a coverage gap, and `tests/test_test_suites.py` fails when that happens.

`fone` and `fone-rpc` are different from every other suite: they run the
`services/fone` package in **its own virtualenv**
(`services/fone/.venv/bin/python`, overridable with `FONE_PYTHON`) and with the
FONE pytest configuration, from `services/fone` as the working directory. The
root suite never collects FONE tests and the FONE suite never imports `one`;
the two packages are only connected through the RPC process boundary. Without a
FONE venv these two suites exit with code 2 rather than silently passing.

## Markers and tiers

Declared in `pyproject.toml`:

- `smoke` — the fast, offline, subprocess-free baseline that `scripts/test.sh quick`
  runs. A `smoke` module may not spawn a subprocess, open a socket, import an HTTP
  client, or wait in real time; `tests/test_test_suites.py` enforces that by scanning
  the marked modules.
- `slow` — a test whose runtime is dominated by what the test is actually about: a
  configured deadline it must wait out, a real `python -m build`, real subprocess
  supervision, or a soak loop. `scripts/test.sh slow` runs that tier alone. Slow tests
  are never deselected from the full suite or from the CI baseline: the tier exists for
  targeted local work and honest duration reports, not to drop coverage.
- `snapshot` — golden-file rendering regression tests.

Assign a marker from a `--durations` report, never from a hunch, and never mark a test
`slow` merely because it happens to sit in a broad suite.

### Slow tier audit (2026-12-27)

| Module | Marked | Why it is deliberately expensive |
| --- | --- | --- |
| `tests/test_packaging.py` | whole module (5 tests) | builds a real wheel with `python -m build` |
| `tests/test_provider_timeout_regression.py` | `test_provider_timeout_emits_turn_end_and_resets_streaming`, `test_provider_timeout_setting_respected` | each waits out a configured ~10 s provider deadline |
| `tests/test_agent_steering.py` | `test_terminal_provider_timeout_keeps_steering_queue` | the same deadline contract through the agent loop |
| `tests/test_tui_sustained.py` | `test_sustained_80_tool_detached_workload_is_bounded` | deliberate 80-tool detached workload through the real TUI host |

`snapshot` currently marks `tests/test_tui_snapshots.py` (6 tests). `smoke` marks
`tests/test_settings.py` and `tests/test_sdk_smoke.py` (125 tests); widening that is a
follow-up, not a licence to mark anything fast as smoke.

## CI layout (`.github/workflows/ci.yml`)

- `lint` — `ruff check .`.
- `test-base` — the **complete suite** on Ubuntu / Python 3.12 with
  `--durations=30`. This is the required pre-merge gate.
- `test-changed` — pull requests only: the remaining OS/Python combinations
  (macOS 3.12/3.13, Ubuntu 3.13) run the change-selected tests. A selector
  fallback means the full suite runs there too. The step exports
  `PYTEST_ADDOPTS: --durations=30`, so a slow selection is visible in the log.
- `test-full-matrix` — nightly schedule: the complete suite on Ubuntu/macOS and
  Python 3.12/3.13 with per-environment `--durations=30` reports.
- `build` and `docker` — packaging and container smoke checks, which cover
  different risks and are not replaced by unit tests.

Every job of every workflow — `ci.yml`, `docs.yml`, `fone.yml`, `release.yml`
and `fone-release.yml` — declares `timeout-minutes`. A job with no ceiling runs
to GitHub's 6 h default and is then reported as `cancelled`: no test summary,
no per-step diagnostics, and `gh api … --jq '.steps[]'` returns nothing, while
the pull request still offers a merge based on the jobs that did pass. The
ceilings (lint 10, `test-base`/`test-changed` 45, `test-full-matrix` 60, build
25, docker 30, FONE 10/30/30/45) sit far above the measured runtimes, so they
only ever fire on a hung job. `test-changed`'s ceiling must stay larger than the
selector's own `--timeout` budget, otherwise GitHub cancels the job before the
selector can print its `completed:`/`not reached:` summary;
`tests/test_test_changed.py` asserts both rules from the workflow files.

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

### Measured baselines (2026-12-27, Linux / Python 3.12, one process)

- Before this change: ONE full suite `4622 passed, 2 skipped in 1033.69 s (17:13)`.
- After this change and the optimization pass: ONE full suite
  `4634 passed, 2 skipped in 716.72 s (11:56)` — 317 s (31 %) faster with ten more
  tests, the same 4634-test collection minus the new ones, and no test removed.
  Marker tiers in that run: `smoke` 125 tests, `snapshot` 6, `slow` 9 (the tier alone
  takes 52.13 s via `scripts/test.sh slow`).
- FONE full unit suite (`scripts/test.sh fone`): `546 passed, 14 deselected in 29–38 s`.
  Its slowest test is 2.39 s (live RPC contract replay) and nothing else exceeds 0.8 s.
  The FONE side is not the runtime problem; the root suite is.
- Older baseline for comparison (2026-12-03): `3793 passed, 2 skipped in 779.83 s`.

### What the 2026-12-27 optimization pass changed

| Before | After | Cause and what was changed |
| --- | --- | --- |
| 33.48 s `test_model_catalog.py::test_all_bundled_output_limits_reach_initial_status` | 4.48–6.99 s | 676 `AgentSession` constructions replaced by one session whose model is re-applied per catalog entry with `registry.catalog.apply(...)`, which is exactly what the constructor and `set_model` do. All 676 per-model assertions stay; a `checked > 100` guard fails the test if the loop stops covering the package. |
| ~141 s in `tests/test_agent_tool_parsing.py` (four ~21.6 s and five ~10.8 s tests) | 3.46 s for the whole module | the scripted fake providers ran dry (`pop from empty list`), so every prompt sat through three auto-retry backoffs: 420 × `asyncio.sleep(0.025)` ≈ 10.5 s of pure waiting. Each scripted sequence now ends with a reply that carries no tool call. Payload, replay, and persistence assertions are unchanged. |
| ~62 s of CLI subprocess tests across `test_auth_and_cli.py` and `test_intake.py` | ~14 s | 16 copies of the same three-line environment setup became one `_cli_env()` helper that disables retry backoff in the scratch settings. The asserted contract (dispatch reached, failure reported, exit code) is unchanged; retry behavior is asserted in `test_agent_retry_abort.py` and `test_tui_retry.py`. `test_cli_package_and_config_commands` 12.19 s → 7.90 s, `test_cli_run_accepts_flags` 13.50 s → 1.72 s. |

One flaky host-state dependency surfaced during these runs and is worth knowing about:
`tests/test_tools.py::test_execute_bash_default_timeout` asserts that no leftover
`sleep 30` process exists by running a global `pgrep -f '[s]leep 30'`, so any unrelated
host process whose command line contains `sleep 30` (for example a monitoring loop
running `sleep 300`) makes the test fail. The test itself is correct and was not
changed; runs that watch the suite with shell sleeps must avoid that pattern.

### Still the slowest entries, in priority order

`test_tui_streaming.py::test_tui_evidence_overlay_pilot_click_pages_unicode_and_invalidates_stale_requests`
(27.78 s), `test_tui_sustained.py::test_sustained_80_tool_detached_workload_is_bounded`
(15.77 s, now `slow`), `test_tui_retry.py::test_tui_thinking_batches_preserve_output_and_retry_boundary`
(12.11 s), `test_rpc_mode.py::test_rpc_invoke_skill_success` (10.97 s),
`test_skills.py::test_invoke_skill_valid_returns_trust_warning_and_metadata` (10.82 s),
`test_spawn_subagent_errors.py::TestExceptionChild::test_error_is_sanitized_no_credentials`
(10.79 s), the three provider-deadline tests (10.05 s each, now `slow`),
`test_auth_and_cli.py::test_cli_package_and_config_commands` (7.90 s, twelve real CLI
subprocesses) and `test_model_catalog.py::test_all_bundled_output_limits_reach_initial_status`
(4.48 s). The three ~10.8 s skill/subagent entries look like the same accidental-wait
pattern as the replay tests above and are the next measured candidates. They are not
marked `slow`, because no deliberate deadline has been confirmed for them.

None of these are deletion candidates: the two ~10 s provider-deadline tests genuinely
assert a timeout contract and stay in the suite, now marked `slow`.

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
