#!/usr/bin/env python3
"""Trusted repository preparation and GitHub publishing; never run in the ONE worker."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

META = Path(os.environ.get("ONEJOB_META_FILE", "/tmp/onejob-metadata.json"))
WORKSPACE = Path("/workspace")
PATCHES = Path(os.environ.get("ONEJOB_PATCH_DIR", "/tmp/onejob-patches"))
TOKEN_FILE = Path(os.environ.get("ONEJOB_TOKEN_FILE", "/tmp/onejob-github-token"))
REPORT = Path(os.environ.get("ONEJOB_REPORT_PATH", f"/tmp/onejob-reports/{os.environ.get('ONEJOB_ID', 'unknown')}.txt"))
ASKPASS = Path("/tmp/onejob-askpass.sh")


def _metadata() -> dict[str, Any]:
    return json.loads(META.read_text(encoding="utf-8"))


def _repo_parts(repo_url: str) -> tuple[str, str]:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(repo_url)
    parts = [unquote(part) for part in parsed.path.strip("/").removesuffix(".git").split("/")]
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or len(parts) != 2 or not all(parts):
        raise ValueError("unsupported GitHub repository URL")
    return parts[0], parts[1]


def _token() -> str | None:
    if not TOKEN_FILE.is_file():
        return None
    return TOKEN_FILE.read_text(encoding="utf-8").strip() or None


def _git_env(token: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    if token:
        ASKPASS.write_text(
            "#!/bin/sh\ncase \"$1\" in *Username*) printf '%s\\n' 'x-access-token' ;; *) cat /tmp/onejob-github-token ;; esac\n",
            encoding="utf-8",
        )
        os.chmod(ASKPASS, 0o700)
        env["GIT_ASKPASS"] = str(ASKPASS)
    return env


def _run_git(args: list[str], token: str | None = None, *, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=_git_env(token), capture_output=True, text=True, check=False
    )
    if result.returncode:
        # Never include an authorization header or token in a propagated error.
        detail = result.stderr.strip()[-1500:]
        if token:
            detail = detail.replace(token, "[REDACTED]")
        raise RuntimeError(detail or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _repo_url(meta: dict[str, Any]) -> str:
    owner, repo = _repo_parts(str(meta["repo"]))
    return f"https://github.com/{owner}/{repo}.git"


def prepare() -> int:
    """Clone the base branch and create the isolated job branch, before the worker starts."""
    meta = _metadata()
    token = _token()
    if any(WORKSPACE.iterdir()):
        raise RuntimeError("workspace is not empty")
    _run_git(["clone", "--branch", str(meta["base"]), "--single-branch", _repo_url(meta), str(WORKSPACE)], token)
    _run_git(["config", "user.name", "ONE Job"], cwd=WORKSPACE)
    _run_git(["config", "user.email", "onejob@noxgle.com"], cwd=WORKSPACE)
    _run_git(["switch", "-c", str(meta["branch"])], cwd=WORKSPACE)
    return 0


def export_patches() -> int:
    """Export committed changes as patch files without loading any GitHub secret."""
    meta = _metadata()
    status = _run_git(["status", "--porcelain", "--untracked-files=all"], cwd=WORKSPACE)
    if status:
        _append_report([
            "GitHub publication: skipped",
            "Reason: worker left uncommitted changes; publisher will not stage files automatically.",
        ])
        return 1
    branch = _run_git(["branch", "--show-current"], cwd=WORKSPACE)
    if branch != str(meta["branch"]):
        raise RuntimeError("worker changed the job branch; refusing to export patches")
    base_ref = f"origin/{meta['base']}"
    count = int(_run_git(["rev-list", "--count", f"{base_ref}..HEAD"], cwd=WORKSPACE) or "0")
    if count == 0:
        _append_report(["GitHub publication: no PR created", "Reason: no commits were made on the job branch."])
        return 0
    PATCHES.mkdir(parents=True, exist_ok=True)
    if any(PATCHES.iterdir()):
        raise RuntimeError("patch output directory is not empty")
    _run_git([
        "format-patch", "--binary", "--full-index", "--no-signature",
        "--output-directory", str(PATCHES), f"{base_ref}..HEAD",
    ], cwd=WORKPACE)
    if not any(PATCHES.glob("*.patch")):
        raise RuntimeError("git created no patch files for the committed job changes")
    return 0


def _append_report(lines: list[str]) -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with REPORT.open("a", encoding="utf-8") as handle:
        handle.write("\n" + "\n".join(lines) + "\n")
    os.chmod(REPORT, 0o600)


def _api(token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "onejob-remote-publisher",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # GitHub's error body can echo request data; keep only a bounded status message.
        raise RuntimeError(f"GitHub API returned HTTP {exc.code}") from exc
    return json.loads(raw) if raw else {}


def publish() -> int:
    """Apply untrusted patch files to a fresh clone, then push and open the PR.

    Crucially, the publisher never mounts the worker's .git directory or its
    mutable Git config. A compromised workspace therefore cannot inject a Git
    credential helper, hook, or other config into this token-bearing container.
    """
    meta = _metadata()
    token = _token()
    if not token:
        raise RuntimeError("GitHub token was not provided")
    patch_files = sorted(PATCHES.glob("*.patch"))
    if not patch_files:
        _append_report(["GitHub publication: no PR created", "Reason: no committed patch files were produced."])
        return 0

    owner, repo = _repo_parts(str(meta["repo"]))
    branch = str(meta["branch"])
    base = str(meta["base"])
    publish_workspace = Path("/tmp/onejob-publisher-repo")
    if publish_workspace.exists():
        shutil.rmtree(publish_workspace)

    try:
        clone_url = _repo_url(meta)
        _run_git(["clone", "--branch", base, "--single-branch", clone_url, str(publish_workspace)], token)
        _run_git(["config", "user.name", "ONE Job"], cwd=publish_workspace)
        _run_git(["config", "user.email", "onejob@noxgle.com"], cwd=publish_workspace)
        _run_git(["switch", "-c", branch], cwd=publish_workspace)
        for patch in patch_files:
            _run_git([
                "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                "am", "--3way", str(patch),
            ], cwd=publish_workspace)

        _run_git([
            "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
            "push", "--set-upstream", clone_url, f"HEAT:refs/heads/{branch}",
        ], token, cwd=publish_workspace)
        head = _run_git(["rev-parse", "HEAD"], cwd=publish_workspace)

        repo_path = f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
        owner_head = f"{owner}:{branch}"
        existing = _api(token, "GET", f"{repo_path}/pulls?state=open&head={urllib.parse.quote(owner_head, safe=':')}")
        if existing:
            pr = existing[0]
        else:
            report_text = REPORT.read_text(encoding="utf-8") if REPORT.exists() else ""
            summary_line = next(
                (line[len("Summary: "):] for line in report_text.splitlines() if line.startswith("Summary: ")),
                "Automated ONE job result.",
            )
            title = str(meta.get("title") or f"ONE job: {branch}")[:200]
            body = (
                f"Automated by ONE job `{meta['job_id']}`.\n\n"
                f"## Summary\n\n{summary_line}\n\n"
                f["Remote report: `~/.onejob/reports/{meta['job_id']}.txt`\n"
            )
            pr = _api(token, "POST", f"{repo_path}/pulls", {
                "title": title, "head": branch, "base": base, "body": body, "maintainer_can_modify": True,
            })
        _append_report([
            "GitHub publication: succeeded",
            f"Branch: {branch}",
            f"Commit: {head}",
            f"Pull request: {pr.get('html_url', '(URL unavailable)')}",
        ])
        return 0
    finally:
        if publish_workspace.exists():
            shutil.rmtree(publish_workspace, ignore_errors=True)


def main() -> int:
    commands = {"prepare": prepare, "export": export_patches, "publish": publish}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print("usage: git.py prepare|export|publish", file=sys.stderr)
        return 2
    try:
        return commands[sys.argv[1]]()
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        if sys.argv[1] == "publish":
            try:
                _append_report(["GitHub publication: failed", f"Error: {type(exc).__name__}: {exc}"])
            except OSError:
                pass
        print(f"onejob git integration: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
