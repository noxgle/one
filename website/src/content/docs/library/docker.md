---
title: "Running ONE with Docker"
---

Build the local image with Docker and the Docker Compose plugin. Run these
commands from the repository root. The image runs the `one` CLI by default;
without arguments ONE normally starts its TUI, so use an interactive terminal.

**Linux**, from the repository root:

```bash
mkdir -p docker-data/workspace
install -d -m 700 docker-data/config
[ -e .env ] || (umask 077; cp .env.example .env)
export ONE_UID="$(id -u)" ONE_GID="$(id -g)"
docker compose build
docker compose run --rm one
docker compose run --rm -T one --version
docker compose run --rm -T one doctor --check
docker compose run --rm -T one run "Analyze the current workspace" --provider openai --model gpt-4o-mini
```

Configure the provider key in `.env` or in ONE before running a task. Do not
overwrite an existing `.env` containing your configuration.

The directories must exist before Compose starts: bind mount creation by the
Docker daemon is disabled. The selected UID/GID (default `1000:1000`) must be
able to write both directories. Match them to their host owner or grant suitable
permissions; on systems with user namespace remapping, host ownership may need
additional adjustment. Set `ONE_UID` and `ONE_GID` in the environment or `.env`
for subsequent commands too.

The workspace is mounted at `/workspace`, the working directory. Files created
or edited there persist on the host. Configuration and sessions persist under
`/config`; this directory can contain credentials and other sensitive data.
`HOME` is `/config`, so other tools may also store data there. Back it up and
restrict host access accordingly; do not commit it or `.env`.

Set `ONE_CONFIG_DIR` and `ONE_WORKSPACE_DIR` in `.env` to existing host
paths. Relative paths are resolved from the Compose project directory; use
forward slashes in Windows paths, for example `C:/Users/alice/one-workspace`.
ONE writes `settings.json`, `auth.json`, `models.json`, sessions, MCP and
extension state directly under `/config` using its normal state layout. Project
`.one` files, if used, live in the workspace. Rebuilding or removing the
container does not remove bind-mounted data; back up both directories separately.

## Requirements and installation

Linux needs Docker Engine and the Compose V2 plugin: follow the official
[Engine installation guide](https://docs.docker.com/engine/install/) for your
distribution and [Compose plugin guide](https://docs.docker.com/compose/install/linux/).
On Windows 11 install [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/),
enable its WSL 2 backend, and start Docker Desktop. Windows 10 also requires a
Docker Desktop version and WSL 2 backend supported by that Windows build;
consult Docker's current system requirements. This image runs Linux containers,
not native Windows containers. Windows and ARM64 have not been validated here.
Use a terminal with interactive TTY support for the TUI. On Windows, files in the
WSL filesystem generally perform better than Windows filesystem mounts; Docker
Desktop must be permitted to access the chosen host paths.

**Windows PowerShell**, from the repository root, after starting Docker Desktop
with the WSL2 backend (no host shell script required):

```powershell
New-Item -ItemType Directory -Force docker-data/config, docker-data/workspace
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose build
docker compose run --rm one
docker compose run --rm -T one --version
docker compose run --rm -T one doctor --check
docker compose run --rm -T one run "Analyze the current workspace" --provider openai --model gpt-4o-mini
```

Edit `.env` for custom paths and provider keys. Compose reads it for substitution;
changing it does not modify existing data. Linux users should set UID/GID to the
host directory owner as shown above. Windows/WSL bind mount ownership and chmod
semantics depend on Docker Desktop and the filesystem; test write access instead
of assuming Linux ownership behavior. If access fails, create the directories as
the intended host user and adjust their ownership or ACLs; never use `chmod 777`.
Rootless Docker or user namespace remapping can require different mappings.


## Automated jobs with onejob

Install ONE from this checkout, then build the image (or let onejob build it with `--build`):

```bash
.venv/bin/pip install -e .
onejob tasks/refactor.md --build --provider openai --model gpt-4.1
onejob https://github.com/owner/repo/pull/123 --provider openai --model gpt-4.1
```

A local input file is a UTF-8 task prompt; its contents are sent to ONE, not
executed as a shell script. A GitHub pull-request URL checks out the PR head
and its base branch inside the container, then performs a focused code review
by default. Use `--instruction "..."` to replace the default review instruction.
The PR checkout uses a temporary host directory unless `--workspace DIR` is
provided; with an explicit workspace it is created under `DIR/repo`.

The result is printed as JSON and saved to `onejob-result.json` by default.
Use `--output PATH` to choose another file. The output contains `finished`,
`goalSuccess`, `summary`, and the optional structured `report` from `finish`.
The output file is written atomically with owner-only permissions.

For local task files, the runner mounts the configured ONE directory at
`/config` by default so provider/model settings and credentials remain
available. For pull-request jobs, `/config` is ephemeral by default so the
agent does not inherit your normal local credentials or session data; pass both
`--provider` and `--model`, or explicitly select a dedicated `--config-dir DIR`.
`--no-config` also forces an ephemeral configuration. Provider API-key
environment variables are forwarded when present. For private GitHub
repositories, set `GH_TOKEN` or `GITHUB_TOKEN` with read access; it is used only
for the checkout and removed before the agent starts. The PR checkout directory
alone is mounted as the workspace; sibling files in the host workspace are not
exposed to the container.

ONE extensions, MCP servers and skills are disabled for these jobs. Pull-request
jobs use the `readonly` preset by default, which withholds shell and write tools;
pass `--preset` explicitly to choose a different capability policy. This is an
application-level restriction, not an OS sandbox. Network access is enabled for
model providers and GitHub. Docker with a non-root UID is not a complete
OS/network sandbox: do not mount the Docker socket or credentials the job does
not need. Use a dedicated workspace and configuration directory for untrusted
PRs.
## Direct Docker and updates

On Linux, after creating both directories, a direct invocation is:

```bash
docker build -t one-agent:local .
docker run --rm -it --init --user "$(id -u):$(id -g)" \
  -e HOME=/config -e ONE_CODING_AGENT_DIR=/config \
  -v "$(pwd)/docker-data/config:/config" \
  -v "$(pwd)/docker-data/workspace:/workspace" one-agent:local
```

Pass CLI arguments after the image name; use `-i` without `-t` for headless
runs and pass provider variables with `-e`. Windows PowerShell can use
`${PWD}/docker-data/config:/config` and `${PWD}/docker-data/workspace:/workspace`
with `--mount` or `-v`; use Docker Desktop-accessible absolute paths. To update,
fetch the desired source revision and run `docker compose build` again, then
start a new container. Do not delete the host directories: image rebuilds and
`docker compose down` do not remove these bind mounts.

## Credentials and CLI

Copy `.env.example` to `.env` and supply only the provider keys you need, or
export them in your shell. Compose passes `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` to the container. Treat `.env` as a
secret. ONE can also save credentials via the TUI; these persist in the config
mount. Local Ollama does not require an API key.

Arguments after the service name are passed to `one`, not to a shell:

```bash
docker compose run --rm -T one --version
docker compose run --rm -T one --help
docker compose run --rm -T one doctor --check
docker compose run --rm -T one run "summarize the files in this workspace" --provider openai --model gpt-4o-mini
docker compose run --rm one --no-extensions --no-mcp
```

`-T` disables the pseudo-TTY for headless use. `run` is a CLI subcommand;
`--mode` accepts `tui`, `text`, `json`, and `rpc`, not `cli`. For a shell,
explicitly override the entrypoint: `docker compose run --rm --entrypoint bash
one`. Exit the TUI normally to end a one-off container. `--rm` removes the
container, not its bind-mounted data.

## Host Ollama

ONE's local `ollama` provider defaults to `http://localhost:11434/v1`. Inside a
container, `localhost` refers to that container, not the host. Point ONE at an
address reachable from the container and use a model installed in Ollama. For
example, on Docker Desktop, if Ollama is listening on an interface reachable
from containers:

```bash
docker compose run --rm one --provider ollama --model YOUR_MODEL --ollama-url http://host.docker.internal:11434/v1
```

On Linux Docker Engine, `host.docker.internal` may need an explicit mapping.
Add `extra_hosts: ["host.docker.internal:host-gateway"]` to the `one` service
in a local Compose override file, or use another host address reachable from
the container.

Alternatively configure `OLLAMA_BASE_URL` in the container environment (for
example with `docker compose run -e OLLAMA_BASE_URL=...`); Compose does not
forward it automatically. Include `/v1`: ONE uses Ollama's OpenAI-compatible
chat completions endpoint. `--ollama-url` overrides that environment value.
Ollama must listen beyond host loopback for bridge-network access; exposing it
to a network can allow others to use it, so restrict access appropriately. No
Ollama server or model is bundled in this image.

## Security

ONE can execute commands and modify files available to the container, including
the writable workspace and config mounts. Extensions and MCP servers execute
with the agent's permissions; `--no-extensions --no-mcp` disables them for
untrusted projects. A container and non-root UID are not a complete sandbox:
avoid mounting sensitive directories, the Docker socket, or credentials that
are not needed. Network access and provider costs remain possible.

## Image releases and maintenance

The container release workflow publishes `ghcr.io/noxgle/one` on version tags
only after the package release succeeds and Docker smoke tests pass. Until the
first successful workflow run, build locally; do not assume a tag already exists.
Published tags are the full version (`0.1.x`), Git commit (`sha-...`), and `latest`.
Only Linux amd64 is enabled; ARM64 and Windows are not validated. GHCR package
visibility must be configured by a repository administrator for anonymous pulls.
To use a published version directly, replace `one-agent:local` in the direct
Docker command above with `ghcr.io/noxgle/one:VERSION`. Keep the same mounts,
UID/GID, and provider environment. Pin a version or digest instead of `latest`
when repeatable deployments matter.

The Dockerfile pins the Python image's multi-platform index digest and uses
`docker/constraints.txt` for all Python runtime dependencies. PyPI installation
outside Docker is not constrained by this file. Debian apt repositories and
build tools are not frozen, so this is not a bit-for-bit reproducible build.
For updates, review a new Python image digest with `docker buildx imagetools
inspect python:3.12-slim`. Regenerate constraints in a disposable Python 3.12
container by installing this package without the old constraints and running
`python -m pip freeze --exclude one-agent`. Review the full dependency diff,
then run `scripts/test-docker.sh` and the test suite before accepting updates.
The release workflow attaches SBOM/provenance and scans the candidate image;
HIGH/CRITICAL findings block publication and require an update, not a silent bypass.

Use `docker compose run --rm one` for the interactive application. There is no
automatic restart policy: `docker compose up` is not the recommended TUI workflow.
An arbitrary numeric UID may lack an `/etc/passwd` entry, which some external
programs require even though ONE's configured HOME works. Test such integrations
with your chosen UID; do not switch to root just to hide permission problems.
