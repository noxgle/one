# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
"""Run ONE jobs in disposable Docker containers and persist the finish result."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

TASK_MOUNT = "/run/onejob/task.md"
PR_URL_RE = re.compile(r"^/([^/]+)/([^/]+)/pull/(\d+)/?$")
MAX_TASK_BYTES = 1_000_000
FORWARDED_ENV = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "MISTRAL_API_KEY",
    "XAI_API_KEY",
    "STRATA_API_KEY",
    "STRATA_BASE_URL",
    "OLLAMA_BASE_URL",
    "LLAMA_CPP_BASE_URL",
)


class JobError(ValueError):
    """An invalid onejob input or an unavailable dependency."""


@dataclass(frozen=True, slots=True)
class PullRequest:
    owner: str
    repository: str
    number: int
    url: str
    title: str
    base_ref: str


def parse_pull_request_url(value: str) -> tuple[str, str, int] | None:
    """Parse a GitHub pull-request URL; return None for non-URLs."""
    if "://" not in value:
        return None
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except ValueError as exc:
        raise JobError("Invalid GitHub pull-request URL.") from exc
    if parsed.scheme != "https" or hostname not in {"github.com", "www.github.com"}:
        raise JobError("URL input must be an HTTPS GitHub pull-request URL.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise JobError("GitHub pull-request URL must not contain credentials, query parameters, or a fragment.")
    match = PR_URL_RE.fullmatch(parsed.path)
    if match is None:
        raise JobError("Expected a GitHub pull-request URL like https://github.com/owner/repo/pull/123.")
    owner, repository, number = match.groups()
    component_re = re.compile(r"^[A-Za-z0-9_.-]+$")
    if (
        owner in {".", ".."}
        or repository in {".", ".."}
        or not component_re.fullmatch(owner)
        or not component_re.fullmatch(repository)
    ):
        raise JobError("GitHub pull-request URL contains an invalid owner or repository name.")
    return owner, repository, int(number)


def fetch_pull_request(owner: str, repository: str, number: int) -> PullRequest:
    """Read PR title and base branch from the GitHub REST API."""
    url = f"https://api.github.com/repos/{owner}/{repository}/pulls/{number}"
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "onejob",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except HTTPError as exc:
        raise JobError(
            f"Cannot read GitHub pull request ({exc.code}); check the URL and repository access."
        ) from exc
    except URLError as exc:
        raise JobError(f"Cannot reach the GitHub API: {exc.reason}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise JobError(f"Cannot read GitHub pull request metadata: {exc}") from exc

    base = payload.get("base") if isinstance(payload, dict) else None
    base_ref = base.get("ref") if isinstance(base, dict) else None
    if not isinstance(base_ref, str) or not base_ref or any(ord(char) < 32 for char in base_ref):
        raise JobError("GitHub returned an invalid pull-request base branch.")
    title = payload.get("title", "") if isinstance(payload, dict) else ""
    canonical_url = f"https://github.com/{owner}/{repository}/pull/{number}"
    return PullRequest(
        owner=owner,
        repository=repository,
        number=number,
        url=canonical_url,
        title=str(title),
        base_ref=base_ref,
    )


def read_task_file(path_text: str) -> str:
    """Read a UTF-8 task prompt from a local file."""
    path = Path(path_text).expanduser()
    if not path.is_file():
        raise JobError(f"Task file does not exist or is not a regular file: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise JobError(f"Cannot read task file {path}: {exc}") from exc
    if len(raw) > MAX_TASK_BYTES:
        raise JobError(f"Task file is larger than {MAX_TASK_BYTES} bytes.")
    try:
        task = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JobError(f"Task file must be UTF-8: {path}") from exc
    if not task.strip():
        raise JobError("Task file is empty.")
    return task


def make_pull_request_task(pr: PullRequest, instruction: str | None = None) -> str:
    """Create the default review task for a PR URL."""
    goal = instruction or (
        "Perform a focused code review. Compare the pull-request head with "
        "origin/base and inspect the changed code plus relevant surrounding code and tests. "
        "Do not modify files. Report only actionable correctness, regression, security, or "
        "missing-test findings. For each finding include its file path, line when known, "
        "severity, evidence, and a concise explanation. Do not report style-only preferences. "
        "If there are no actionable findings, say so and state which checks you could not run. "
        "Finish with a structured report containing findings and findingsCount; the counter "
        "must equal the number of findings."
    )
    return (
        f"Review pull request #{pr.number}: {pr.title}\n"
        f"URL: {pr.url}\n"
        f"Repository: {pr.owner}/{pr.repository}\n"
        f"Base branch: origin/base\n\n"
        f"{goal}\n"
    )


def _run_arguments(args: argparse.Namespace, *, pull_request: bool = False) -> list[str]:
    command = [
        "run",
        "--json",
        "--no-session",
        "--no-extensions",
        "--no-mcp",
    ]
    if pull_request:
        command.append("--no-skills")
    for flag, value in (
        ("--provider", args.provider),
        ("--model", args.model),
        ("--preset", args.preset or ("readonly" if pull_request else None)),
        ("--thinking", args.thinking),
    ):
        if value:
            command.extend((flag, value))
    command.append(f"@{TASK_MOUNT}")
    return command


def _mount_argument(source: Path, target: str, *, read_only: bool = False) -> str:
    source_text = source.resolve().as_posix()
    if "," in source_text or "\n" in source_text:
        raise JobError(f"Docker bind-mount paths cannot contain commas or newlines: {source}")
    suffix = ",readonly" if read_only else ""
    return f"type=bind,src={source_text},dst={target}{suffix}"


def _bootstrap_script() -> str:
    """Shell script that checks out a PR before starting ONE.

    The GitHub token is used only for the fetch and is removed from the
    environment before the agent process starts.
    """
    return """set -eu
repo_dir=/workspace
mkdir -p "$repo_dir"
git -C "$repo_dir" init -q
git -C "$repo_dir" remote add origin "https://github.com/$ONEJOB_OWNER/$ONEJOB_REPOSITORY.git"
pr_ref="refs/pull/$ONEJOB_NUMBER/head:refs/remotes/origin/pr/$ONEJOB_NUMBER"
base_ref="refs/heads/$ONEJOB_BASE_REF:refs/remotes/origin/base"
if [ -n "$ONEJOB_GH_TOKEN" ]; then
    auth_header="$(printf 'x-access-token:%s' "$ONEJOB_GH_TOKEN" | base64 | tr -d '\n')"
    git -C "$repo_dir" -c "http.extraheader=AUTHORIZATION: basic $auth_header" fetch --no-tags origin "$pr_ref" "$base_ref"
else
    git -C "$repo_dir" fetch --no-tags origin "$pr_ref" "$base_ref"
fi
unset ONEJOB_GH_TOKEN
git -C "$repo_dir" checkout --detach "refs/remotes/origin/pr/$ONEJOB_NUMBER"
cd "$repo_dir"
exec "$@"
"""


def build_container_command(
    args: argparse.Namespace,
    workspace: Path,
    task_file: Path,
    *,
    pull_request: PullRequest | None,
) -> tuple[list[str], dict[str, str]]:
    """Build a docker run command and the small environment passed to Docker."""
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    gid = os.getgid() if hasattr(os, "getgid") else 1000
    workdir = "/workspace"
    workspace_mount = workspace / "repo" if pull_request else workspace
    command = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--security-opt",
        "no-new-privileges:true",
        "--cap-drop",
        "ALL",
        "--user",
        f"{uid}:{gid}",
        "--workdir",
        workdir,
        "--env",
        "HOME=/config",
        "--env",
        "ONE_CODING_AGENT_DIR=/config",
        "--mount",
        _mount_argument(workspace_mount, "/workspace"),
        "--mount",
        _mount_argument(task_file, TASK_MOUNT, read_only=True),
    ]

    config_dir = args.config_dir
    should_mount_config = not args.no_config and (config_dir is not None or pull_request is None)
    if should_mount_config:
        if config_dir is None:
            configured = os.environ.get("ONE_CODING_AGENT_DIR")
            if configured:
                config_dir = Path(configured).expanduser()
            else:
                xdg = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
                config_dir = xdg / "one"
        config_dir = config_dir.expanduser().resolve()
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not config_dir.is_dir():
            raise JobError(f"Config path is not a directory: {config_dir}")
        command.extend(("--mount", _mount_argument(config_dir, "/config")))
    else:
        command.extend(("--tmpfs", f"/config:rw,nosuid,nodev,size=16m,uid={uid},gid={gid},mode=700"))

    docker_env = os.environ.copy()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    docker_env["ONEJOB_GH_TOKEN"] = token or ""
    if pull_request:
        docker_env["ONEJOB_OWNER"] = pull_request.owner
        docker_env["ONEJOB_REPOSITORY"] = pull_request.repository
        docker_env["ONEJOB_NUMBER"] = str(pull_request.number)
        docker_env["ONEJOB_BASE_REF"] = pull_request.base_ref
        for name in ("ONEJOB_OWNER", "ONEJOB_REPOSITORY", "ONEJOB_NUMBER", "ONEJOB_BASE_REF", "ONEJOB_GH_TOKEN"):
            command.extend(("--env", name))

    for name in FORWARDED_ENV:
        if name in docker_env:
            command.extend(("--env", name))

    command.extend(
        ("--entrypoint", "/bin/sh", args.image, "-ec", _bootstrap_script(), "onejob", "one", *_run_arguments(args, pull_request=True))
        if pull_request
        else (args.image, *_run_arguments(args))
    )
    return command, docker_env


def extract_finish_result(stdout: str) -> dict[str, Any]:
    """Extract the normalized finish-tool result from one run's JSON output."""
    try:
        payload = json.loads(stdout.strip())
    except json.JSONDecodeError as exc:
        raise JobError("ONE did not return valid JSON from one run --json.") from exc
    if not isinstance(payload, dict):
        raise JobError("ONE returned an unexpected JSON result.")
    finish = payload.get("finish")
    if isinstance(finish, dict):
        return finish
    # Compatibility with images built before the additive finish field.
    if "summary" in payload:
        return {
            "finished": bool(payload.get("finished")),
            "goalSuccess": bool(payload.get("goalSuccess")),
            "summary": str(payload.get("summary") or ""),
        }
    raise JobError("ONE JSON output did not contain a finish-tool result.")


def write_finish_result(path: Path, result: dict[str, Any]) -> None:
    """Atomically save a private UTF-8 JSON result file."""
    path = path.expanduser().resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    except OSError:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)
        raise


def _failure_result(message: str) -> dict[str, Any]:
    return {"finished": False, "goalSuccess": False, "summary": message}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onejob",
        description="Run a task file or review a GitHub pull request in a Docker container.",
    )
    parser.add_argument("source", help="UTF-8 task file path or GitHub pull-request URL")
    parser.add_argument("-o", "--output", default="onejob-result.json", help="file for the finish-tool JSON result")
    parser.add_argument("--workspace", type=Path, help="host directory mounted as the container workspace")
    parser.add_argument("--config-dir", type=Path, help="ONE config directory to mount at /config")
    parser.add_argument("--no-config", action="store_true", help="do not mount or persist the host ONE config")
    parser.add_argument("--image", default="one-agent:local", help="Docker image (default: one-agent:local)")
    parser.add_argument("--provider", help="override the configured model provider")
    parser.add_argument("--model", help="override the configured model")
    parser.add_argument("--preset", help="ONE preset to use for this job")
    parser.add_argument("--thinking", help="thinking level override")
    parser.add_argument("--instruction", help="custom instruction for a GitHub pull request (default: review)")
    parser.add_argument("--build", action="store_true", help="build the Docker image from this source checkout first")
    return parser


def _prepare_workspace(
    stack: ExitStack,
    requested: Path | None,
    pull_request: PullRequest | None,
) -> Path:
    if requested is None and pull_request is not None:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="onejob-workspace-"))).resolve()
    else:
        root = (requested or Path.cwd()).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise JobError(f"Workspace is not a directory: {root}")
    if pull_request:
        repo_dir = root / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        if any(repo_dir.iterdir()):
            raise JobError(f"PR checkout directory must be empty: {repo_dir}")
    return root


def _save_and_print_error(output: Path, message: str) -> int:
    result = _failure_result(message)
    try:
        write_finish_result(output, result)
    except OSError as exc:
        print(f"onejob: {message}; cannot write result file: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    output = Path(args.output).expanduser().resolve()

    try:
        pr_parts = parse_pull_request_url(args.source)
        if pr_parts is not None:
            if args.instruction is not None and not args.instruction.strip():
                raise JobError("--instruction must not be empty.")
            pr = fetch_pull_request(*pr_parts)
            if (args.config_dir is None or args.no_config) and (not args.provider or not args.model):
                raise JobError(
                    "PR jobs use an isolated config by default; pass both --provider and --model, "
                    "or explicitly provide a dedicated --config-dir."
                )
            task_text = make_pull_request_task(pr, args.instruction)
        else:
            if args.instruction is not None:
                raise JobError("--instruction is only valid when the source is a GitHub pull-request URL.")
            pr = None
            task_text = read_task_file(args.source)

        docker = shutil.which("docker")
        if docker is None:
            raise JobError("Docker CLI was not found on PATH.")
        if args.build:
            root = Path(__file__).resolve().parents[1]
            if not (root / "Dockerfile").is_file():
                raise JobError("--build requires a source checkout containing Dockerfile.")
            build = subprocess.run(
                [docker, "build", "-f", str(root / "Dockerfile"), "-t", args.image, str(root)],
                text=True,
                capture_output=True,
                check=False,
            )
            if build.stdout:
                sys.stderr.write(build.stdout)
            if build.stderr:
                sys.stderr.write(build.stderr)
            if build.returncode:
                return _save_and_print_error(output, f"Docker image build failed with exit code {build.returncode}.")

        with ExitStack() as stack:
            workspace = _prepare_workspace(stack, args.workspace, pr)
            input_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="onejob-input-")))
            task_file = input_dir / "task.md"
            task_file.write_text(task_text, encoding="utf-8")
            os.chmod(task_file, 0o600)
            command, docker_env = build_container_command(
                args,
                workspace,
                task_file,
                pull_request=pr,
            )
            result = subprocess.run(
                command,
                text=True,
                capture_output=True,
                env=docker_env,
                check=False,
            )

        if result.stderr:
            sys.stderr.write(result.stderr)
        try:
            finish = extract_finish_result(result.stdout)
        except JobError as exc:
            detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else str(exc)
            finish = _failure_result(detail[:1000])
        write_finish_result(output, finish)
        print(json.dumps(finish, ensure_ascii=False))
        return result.returncode if result.returncode else (0 if finish.get("finished") and finish.get("goalSuccess") else 1)
    except JobError as exc:
        return _save_and_print_error(output, str(exc))
    except OSError as exc:
        return _save_and_print_error(output, f"onejob could not complete: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
