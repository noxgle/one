---
name: onejob
description: "Run a TODO prompt as a fire-and-forget ONE job on a remote Docker host; keep a text report and optionally publish a GitHub pull request."
compatibility: "Python 3.12+ and SSH on the client; Docker Engine and Bash on the remote host."
metadata:
  author: "noxgle"
  version: "0.1.0"
---

# onejob — remote, one-shot ONE jobs

Use this skill when the user asks to execute a repository task remotely and does
not want to keep the current ONE session open while it runs. The remote runner is
independent of this conversation: a job may run for hours or days.

## Invocation

The user supplies a task file and an SSH destination:

```bash
python3 <this-skill-directory>/scripts/submit.py TODO user@server
```

The skill directory is the parent directory of the `SKILL.md` file. Do not copy
the task prompt into a shell command; pass the path to the submit script.

The task file begins with simple YAML frontmatter and then contains the complete
prompt. The metadata is limited to scalar values:

```text
---
repo: https://github.com/owner/project
base: main
pull_request: true
title: "Implement the requested change"
one_source: ghcr
one_version: 0.1.195
---

Implement the task described here. Run the relevant tests and commit the
intended changes on the job branch. Do not push or create a pull request; the
remote publisher does that after ONE exits successfully.
```

`repo` and `base` identify the repository and target branch. `pull_request`
defaults to `true`; it can be set to `false` for a run that should not publish.
`one_source` is `pypi` (default), `github`, or `ghcr`. `one_version` pins a PyPI
version or GHCR tag; for `github`, `one_ref` selects a branch, tag, or commit.
When omitted, the client uses its installed `one --version` when available,
otherwise `latest` for PyPI and `main` for GitHub source. `title` is optional.
For a private repository, provide a token with repository Contents read/write;
public repositories can be cloned without a token when PR publishing is disabled.

## What the submitter does

1. Reads only `auth.json`, `models.json`, and `settings.json` from the local ONE
   configuration directory (`ONE_CODING_AGENT_DIR`, then XDG, then
   `~/.config/one`). It does not copy sessions, extensions, skills, or MCP state.
2. Gets a GitHub token from `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token` when
   PR publishing is enabled. The token must have `Contents: Read and write` and
   `Pull requests: Read and write` on the target repository.
3. Transfers the task, selected config files, and runner to the host over SSH.
   The host starts a detached supervisor and immediately returns a Job ID.
4. The supervisor clones the repo, creates `onejob/<job-id>`, starts an isolated
   ONE container, and waits independently of the SSH connection.
5. On successful completion, a token-free helper exports committed changes as
   patch files. A separate trusted publisher applies those patches to a fresh clone,
   pushes the job branch, and opens the PR. The token is never mounted into the
   container running the prompt, and the publisher never sees the worker's mutable
   `.git` directory or Git configuration.
6. The supervisor writes `~/.onejob/reports/<job-id>.txt`, removes the worker
   container, temporary config, task, workspace, token, and job staging directory.
   Per-job images built from PyPI/GitHub are removed. A shared GHCR image may stay
   cached so another job using the same tag is not disrupted.

The report is intentionally stored outside the temporary job directory. The
submit command does not poll for completion. To read a finished report later:

```bash
ssh user@server 'cat ~/.onejob/reports/<job-id>.txt'
```

## Security and operational boundaries

- Use SSH keys or an SSH agent. The submitter streams the bundle over SSH; it
  does not accept an SSH password on the command line.
- The model-provider credentials in `auth.json` are available to the worker
  because ONE needs them. A prompt or repository can therefore access those
  credentials through the running agent. Use this only for trusted tasks and
  repositories, and prefer provider keys with limited quotas/permissions.
- The GitHub write token is kept outside the worker container. It is still stored
  on the remote host with mode `0600` for the duration of the job and is deleted
  by the supervisor after publishing. A host administrator can read it.
- The worker drops Linux capabilities, uses `no-new-privileges`, runs as the SSH
  user's UID/GID, and receives no Docker socket or GitHub token. Docker is not a
  complete security boundary against a malicious kernel exploit or host setup.
- The remote supervisor survives SSH logout, but not a remote host reboot or
  Docker daemon outage. Check the report for the terminal outcome.
- `one run --json` is used as the completion contract. A failed or unsuccessful
  run does not publish a PR. The agent must commit the intended changes locally;
  the publisher refuses to push a dirty worktree.

Inspect this skill and its scripts before enabling it for untrusted projects.

Documentation: https://one.noxgle.com/docs/guides/remote-onejob/
