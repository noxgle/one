---
title: "The FONE service (services/fone)"
---

`services/fone` is a companion HTTP/SSE service for ONE. It is a **separate Python
package** in this repository with its own `pyproject.toml`, virtualenv, pytest
configuration, changelog, and versioning. Installing or running ONE does not
install or require it, and the `one-agent` package never depends on it.

## The process boundary

FONE exposes ONE as an asynchronous job API and talks to it over the RPC mode:

- ONE runs as a **child process** (`one --mode rpc`), found on `$PATH`, one process
  per FONE session;
- the transport is **JSON-lines over stdio** — FONE writes one command object per
  line and reads one event object per line, correlating responses by `id`;
- FONE does **not** import `one` and does not import `fone` from ONE; the only shared
  contract is the RPC frame shape.

```
HTTP/SSE client ──> FONE (FastAPI, SQLite) ──stdio JSON-lines──> one --mode rpc
                     sessions, jobs, queue,        per-session worker process,
                     attachments, auth, metrics    ONE_CODING_AGENT_DIR=<data>/one-home
```

Because the boundary is a process boundary, a change in `one/modes/rpc_mode.py` or in
the agent loop can break FONE without breaking any ONE test. That is why the
repository has frozen RPC fixtures and a dedicated CI path — see
[test strategy](../maintainers/test_strategy.md).

## Version boundary

Two versions exist and they are independent:

| What | Source of truth | Reported by |
|---|---|---|
| FONE version (`fone` package) | `services/fone/fone/__init__.py:__version__` | `GET /health`, `/openapi.json` |
| ONE version (`one-agent`) | `one/config.py:VERSION` | `one --version` |
| Compatibility pin | `ONE_AGENT_VERSION` in `services/fone/Dockerfile` / `compose.yml` (must equal `VERSION`) | build assert, `fone_build_info` metric |
| Worker version gate | `FONE_ONE_VERSION` env (image default = the pin) | `fone_one_version_gate_state`, `/ready` |
| RPC protocol handshake | `get_protocol_info` on the RPC pipe (`protocolVersion`, `capabilities`) | `fone_one_protocol_state`, `/status.protocol` |

When `FONE_ONE_VERSION` is set, FONE verifies the exact application release
before spawning a worker by running `<spawned executable> --version` in a short,
time-limited subprocess. On a mismatch the worker does not spawn, the log carries
one redacted line, and `/ready` reports `process_pool: false`. An empty
`FONE_ONE_VERSION` disables this app-version gate for independently managed
installations. The RPC protocol handshake is separate and diagnostic-only; the
exact app-version gate is the only start-blocking compatibility check.

The RPC framing itself is reported by the `get_protocol_info` command
(`protocolVersion`, `minProtocolVersion`/`maxProtocolVersion`, `oneVersion`,
`capabilities` — see [Automation with RPC](../guides/automation-rpc.md)). FONE
asks it once per worker, best effort, and records the verdict (`ok`, `mismatch`,
`unsupported`, `not_queried`, `disabled`) in the log, `GET /status.protocol` and
`/metrics`. A mismatch or an absent command never blocks a worker, `/ready`, or
`/v1/*`: the framing version only bumps on a breaking change, so a handshake
disagreement is a signal for operators, not a startup failure. `FONE_PROTOCOL_HANDSHAKE=false`
skips the query entirely (verdict `disabled`, no RPC at all) and `FONE_PROTOCOL_TIMEOUT`
bounds the whole handshake, including writing the command.

Changing only FONE tests, refactors, or comments does **not** bump the ONE version;
changing ONE requires updating the pin together with `one/config.py:VERSION`.

## Independent FONE releases

The `fone` distribution is released independently from `one-agent`:

- its only package-version source is `fone.__version__`; setuptools reads it
  dynamically for wheel and sdist metadata;
- release tags are `fone-vX.Y.Z` (ONE retains `vX.Y.Z`), and the dedicated
  `.github/workflows/fone-release.yml` runs only for FONE tags;
- release preparation archives that version's entries from
  `services/fone/CHANGELOG.md`, checks the tag and built metadata, runs the FONE
  unit and ONE–FONE RPC contract suites, then publishes `fone` through its own
  PyPI Trusted Publishing environment;
- FONE release automation never publishes `one-agent` and does not add it as a
  Python dependency. A FONE-only change therefore does not require an ONE bump.

The repository's root
[release checklist](./release_checklist.md#fone-release) gives the operator steps.

## Building and running

The FONE image installs `one-agent` from **this repository**, from the same commit,
so the build context is the repository root:

```bash
# from the repository root
docker build -f services/fone/Dockerfile -t fone:local .
docker compose -f services/fone/compose.yml up -d --build
curl -sf http://127.0.0.1:8080/health
```

Locally, FONE has its own virtualenv:

```bash
cd services/fone
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
ONE_CODING_AGENT_DIR="$PWD/data/one-home" ./.venv/bin/python -m fone.main
```

`ONE_CODING_AGENT_DIR` must point at the state directory FONE gives its workers
(`<FONE_DATA_DIR>/one-home`); do not point it at your personal `~/.config/one`.

## Testing FONE from the repository

```bash
scripts/test.sh fone        # whole FONE unit suite, FONE venv
scripts/test.sh fone-rpc    # RPC contract + version-pin consistency
```

Both run in `services/fone` with `services/fone/.venv/bin/python` (override with
`FONE_PYTHON`) and exit with code 2 if the FONE venv is missing instead of passing
silently. The root suite never collects FONE tests, and the selector knows this:
`scripts/test-changed.sh --base origin/main` reports a `fone` suite requirement for
`services/fone/**` changes and a `contract` requirement for `one/core/**` changes.

FONE `integration`-marked tests stay opt-in and are never a required gate; they need
a reachable model backend:

```bash
FONE_TEST_LLAMA_URL=http://host:8089 bash services/fone/scripts/docker_integration.sh
```

## Where FONE documentation lives

Service documentation stays with the service, in `services/fone/`: `README.md`,
`AGENTS.md`, `docs/DEPLOY.md`, `docs/RUNBOOK.md`, `docs/RPC_USAGE.md` (RPC command and
event inventory plus the version gate), `docs/MIGRATION_BASELINE.md` (the "before"
baseline of the migration), and `TODO.md` (the FONE product backlog and ADRs). This
portal page is the only ONE-side description of the service.
