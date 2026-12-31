#!/usr/bin/env python3
"""Package a TODO and submit it to a remote onejob Docker host over SSH."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILES = ("auth.json", "models.json", "settings.json")
PROVIDER_ENV_ALLOWLIST = (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY", "DEEPSEEK_API_KEY",
    "XAI_API_KEY", "COHERE_API_KEY", "PERPLEXITY_API_KEY", "TOGETHER_API_KEY",
    "FIREWORKS_API_KEY", "CEREBRAS_API_KEY", "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN", "AWS_REGION", "OLLAMA_API_KEY", "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL", "OLLAMA_BASE_URL", "LLAMA_CPP_BASE_URL", "STRATA_BASE_URL",
)
HEADER_KEYS = {"repo", "base", "pull_request", "title", "one_source", "one_version", "one_ref"}


def _agent_dir() -> Path:
    override = os.environ.get("ONE_CODING_AGENT_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "one"
    primary = Path.home() / ".config" / "one"
    legacy = Path.home() / ".one" / "agent"
    return primary if primary.exists() else legacy


def _parse_task(path: Path) -> tuple[dict[str, str], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read task file {path}: {exc}") from exc
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("TODO must start with YAML frontmatter delimited by --- lines")
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as exc:
        raise ValueError("TODO frontmatter is missing its closing --- line") from exc

    metadata: dict[str, str] = {}
    for number, line in enumerate(lines[1:end], start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"\s*([a-z_]+)\s*:\s*(.*?)\s*", line)
        if not match:
            raise ValueError(f"invalid frontmatter line {number}: use simple key: value scalars")
        key, value = match.groups()
        if key not in HEADER_KEYS:
            raise ValueError(f"unsupported TODO metadata key: {key}")
        if key in metadata:
            raise ValueError(f"duplicate TODO metadata key: {key}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if "\n" in value or "\r" in value:
            raise ValueError(f"metadata value for {key} must be a single line")
        metadata[key] = value

    prompt = "\n".join(lines[end + 1:]).strip()
    if not prompt:
        raise ValueError("TODO prompt is empty")
    metadata.setdefault("pull_request", "true")
    metadata.setdefault("one_source", "pypi")
    metadata.setdefault("one_version", _local_one_version())
    metadata.setdefault("one_ref", "main")
    metadata.setdefault("base", "main")
    _validate_metadata(metadata)
    return metadata, prompt + "\n"


def _local_one_version() -> str:
    if not shutil.which("one"):
        return "latest"
    try:
        result = subprocess.run(["one", "--version"], capture_output=True, text=True, timeout=5, check=True)
        version = result.stdout.strip()
        return version if re.fullmatch(r"[0-9]+(?:\.[0-9A-Za-z+-]+){1,3}", version) else "latest"
    except (OSError, subprocess.SubprocessError):
        return "latest"


def _validate_metadata(metadata: dict[str, str]) -> None:
    repo = metadata.get("repo", "")
    parsed = urlparse(repo)
    match = re.fullmatch(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", parsed.path)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or not match:
        raise ValueError("repo must be an HTTPS GitHub URL like https://github.com/owner/repository")
    if parsed.query or parsed.fragment:
        raise ValueError("repo URL must not contain a query or fragment")
    base = metadata.get("base", "")
    segments = base.split("/")
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", base)
        or ".." in base
        or "@{" in base
        or any(not part or part.startswith(".") or part.endswith(".") or part.endswith(".lock") for part in segments)
    ):
        raise ValueError("base must be a valid Git branch name")
    if metadata.get("pull_request", "true").lower() not in {"true", "false"}:
        raise ValueError("pull_request must be true or false")
    if metadata.get("one_source", "pypi").lower() not in {"pypi", "github", "ghcr"}:
        raise ValueError("one_source must be pypi, github, or ghcr")
    if metadata.get("one_source", "pypi").lower() == "ghcr" and metadata.get("one_version", "latest") == "latest":
        raise ValueError("one_version must be an explicit GHCR tag when one_source is ghcr")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,80}", metadata.get("one_version", "latest")):
        raise ValueError("one_version contains unsupported characters")
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", metadata.get("one_ref", "main")):
        raise ValueError("one_ref contains unsupported characters")
    title = metadata.get("title", "")
    if len(title) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in title):
        raise ValueError("title must be a single line of at most 200 printable characters")


def _github_token(required: bool) -> str | None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token and shutil.which("gh"):
        try:
            result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=True)
            token = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            token = None
    if token:
        return token.strip()
    if required:
        raise ValueError(
            "GitHub publishing needs GH_TOKEN/GITHUB_TOKEN or `gh auth login`; "
            "use a fine-grained token with Contents and Pull requests read/write"
        )
    return None


def _write_file(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _bundle(metadata: dict[str, str], prompt: str, token: str | None, job_id: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix="onejob-submit-") as temp_name:
        root = Path(temp_name)
        (root / "config").mkdir(mode=0o700)
        (root / "scripts").mkdir(mode=0o700)
        (root / "workspace").mkdir(mode=0o700)
        _write_file(root / "TODO.txt", prompt)
        _write_file(root / "metadata.json", json.dumps({**metadata, "job_id": job_id, "branch": f"onejob/{job_id}"}, ensure_ascii=False))
        config_dir = _agent_dir()
        for name in CONFIG_FILES:
            source = config_dir / name
            if source.is_file() and not source.is_symlink():
                shutil.copyfile(source, root / "config" / name)
                os.chmod(root / "config" / name, 0o600)
        provider_env = {key: os.environ[key] for key in PROVIDER_ENV_ALLOWLIST if os.environ.get(key)}
        if provider_env:
            _write_file(root / "config" / "provider-env.json", json.dumps(provider_env, ensure_ascii=False))
        for name in ("Dockerfile", "remote_runner.sh", "worker.py", "git.py"):
            source = SCRIPT_DIR / name
            if not source.is_file():
                raise ValueError(f"skill resource is missing: {source}")
            destination = root / "scripts" / name
            shutil.copyfile(source, destination)
            os.chmod(destination, 0o700 if name.endswith(".sh") else 0o600)
        if token:
            _write_file(root / "github-token", token)

        env_lines = {
            "JOB_ID": job_id,
            "ONE_SOURCE": metadata["one_source"].lower(),
            "ONE_VERSION": metadata["one_version"],
            "ONE_REF": metadata["one_ref"],
            "REPO": metadata["repo"],
            "BASE": metadata["base"],
            "PULL_REQUEST": metadata["pull_request"].lower(),
            "PR_TITLE": metadata.get("title", ""),
        }
        _write_file(root / "job.env", "".join(f"{key}={shlex.quote(value)}\n" for key, value in env_lines.items()))

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.add(path, arcname=str(path.relative_to(root)), recursive=False)
        return buffer.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_file", type=Path, help="TODO file with task prompt and repository metadata")
    parser.add_argument("server", help="SSH destination, e.g. user@host or an SSH config alias")
    args = parser.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", args.server):
        parser.error("server must be a simple SSH destination (user@host or SSH config alias)")
    if not shutil.which("ssh"):
        parser.error("ssh is required on the local host")

    try:
        metadata, prompt = _parse_task(args.task_file.expanduser().resolve())
        publish = metadata["pull_request"].lower() == "true"
        token = _github_token(publish)
        job_id = uuid.uuid4().hex[:12]
        archive = _bundle(metadata, prompt, token, job_id)
        remote_command = f"""set -eu
JOB_DIR=\"$HOME/.onejob/jobs/{job_id}\"
REPORT_DIR=\"$HOME/.onejob/reports\"
mkdir -p \"$JOB_DIR\" \"$JOB_DIR/config\" \"$JOB_DIR/scripts\" \"$JOB_DIR/workspace\" \"$JOB_DIR/report\" \"$JOB_DIR/patches\" \"$REPORT_DIR\"
chmod 700 \"$HOME/.onejob\" \"$HOME/.onejob/jobs\" \"$REPORT_DIR\" 2>/dev/null || true
tar -xzf - -C \"$JOB_DIR\"
chmod -R go-rwx \"$JOB_DIR\"
nohup bash \"$JOB_DIR/scripts/remote_runner.sh\" \"$JOB_DIR\" \"$REPORT_DIR\" > \"$JOB_DIR/runner.log\" 2>&1 < /dev/null &
printf 'JOB_ID={job_id}\\nREPORT=%s/{job_id}.txt\\n' \"$REPORT_DIR\"
"""
        command = ["ssh", "-T", args.server, "bash -lc " + shlex.quote(remote_command)]
        result = subprocess.run(command, input=archive, capture_output=True, timeout=60)
        if result.returncode:
            details = result.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"remote submission failed (ssh exit {result.returncode}): {details or 'no SSH error output'}")
        print(result.stdout.decode("utf-8", errors="replace").strip())
        print("The job is detached; this command did not wait for completion.")
        return 0
    except (ValueError, OSError, RuntimeError, tarfile.TarError) as exc:
        print(f"onejob: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
