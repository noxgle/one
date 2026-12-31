---
title: "Remote fire-and-forget jobs with onejob"
---

The packaged `onejob` skill lets ONE submit a repository task to a remote Linux
host and return immediately. The remote host runs the task in a disposable Docker
container, writes a text report when the run finishes, and can publish a GitHub
Pull Request.

## Requirements

- Local client: Python 3.12+ and OpenSSH (`ssh`).
- Remote host: Linux, Bash, Docker Engine, and permission to use the Docker daemon.
- GitHub publishing: a fine-grained personal access token or equivalent token
  with `Contents: Read and write` and `Pull requests: Read and write` on the
  target repository. A public repository can be cloned without a token when PR
  publishing is disabled.
- A configured ONE provider on the local host. The submitter copies the required
  local ONE provider configuration to the remote job.

The remote supervisor survives SSH logout. It is not a reboot-persistent queue:
a server reboot or Docker daemon outage can interrupt a running job.

## Task file

The `TODO` text file contains the entire task prompt plus a small YAML-style
frontmatter block describing the repository and job options:

```text
---
repo: https://github.com/owner/repository
base: main
pull_request: true
title: "Implement the requested change"
one_source: ghcr
one_version: 0.1.195
---

Implement the requested change. Run the relevant tests, review the diff, and
commit all intended changes on the current job branch. Do not push to GitHub;
the separate publisher handles that after the run succeeds.
```

Supported frontmatter fields:

| Field | Default | Description |
|---|---|---|
| `repo` | required | HTTPS GitHub repository URL |
| `base` | `main` | Target branch for the Pull Request |
| `pull_request` | `true` | Publish a branch and create/update a PR after success |
| `title` | generated | Optional one-line PR title |
| `one_source` | `pypi` | Install ONE from `pypi`, `github`, or `ghcr` |
| `one_version` | local ONE version or `latest` | PyPI version or GHCR tag; GHCR requires an explicit tag |
| `one_ref` | `main` | Git ref when `one_source: github` |

Only simple single-line scalar metadata is supported; put the full natural-language
instructions after the closing `---` line. The agent should commit its intended
changes on the job branch and leave a clean worktree. The publisher does not
blindly stage uncommitted files, because that could accidentally include secrets
or generated data.

## Submit a job

The skill invokes the packaged submitter with the task file and SSH destination:

```bash
python3 ~/.config/one/skills/onejob/scripts/submit.py TODO user@worker-host
```

The local command transfers the task, selected ONE configuration, model-provider
environment variables, and helper scripts over SSH. It returns a unique Job ID
and the remote report path after the detached supervisor has been started. It
does not poll for the report or hold the local conversation open.

Later, read the report with:

```bash
ssh user@worker-host 'cat ~/.onejob/reports/<job-id>.txt'
```

The report includes the ONE finish status and, when publication succeeds, the
branch, commit SHA, and Pull Request URL. A job that fails or reports an
unsuccessful goal does not publish a PR.

## Runtime and cleanup

The remote supervisor prepares the repository and creates a branch named
`onejob/<job-id>`. It starts ONE in a one-shot Docker container and waits for the
container independently of the SSH connection. Once ONE finishes, a separate
publisher pushes the branch and creates a Pull Request. The final report is
promoted to `~/.onejob/reports/`; then the supervisor removes the container,
workspace, task copy, temporary configuration, token file, and job staging
folder. Per-job images built from PyPI or GitHub source are removed. A shared
GHCR image may remain cached so simultaneous or later jobs are not disrupted.

The GitHub token is mounted only into trusted repository/publishing helper
containers. It is not mounted into the container executing the prompt. After the
worker exits, a token-free helper exports committed patches. The publisher applies
those patch files to a fresh clone; it never mounts the worker's mutable `.git`
directory, Git configuration, or hooks into the token-bearing container.

Only `auth.json`, `models.json`, and `settings.json` are copied from the local
ONE configuration directory; sessions, MCP servers, extensions, and skills are
not copied. The selected provider environment variables are copied separately.
The report directory is isolated per job while the worker is running, so one job
cannot read reports from previous jobs through its report mount.

Model-provider credentials are available to the worker because ONE needs them
to call its model. A prompt or repository can therefore access those credentials
through the running agent. Use this only for trusted tasks and repositories, and
prefer provider keys with limited quotas and permissions. Docker hardening reduces
exposure but does not make the container a complete security boundary.
