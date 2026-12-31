# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
import stat
from argparse import Namespace
from pathlib import Path

import pytest

from one.job import (
    JobError,
    PullRequest,
    _run_arguments,
    build_container_command,
    extract_finish_result,
    make_pull_request_task,
    parse_pull_request_url,
    read_task_file,
    write_finish_result,
)


def test_parse_pull_request_url() -> None:
    assert parse_pull_request_url("https://github.com/noxgle/one/pull/42") == ("noxgle", "one", 42)
    assert parse_pull_request_url("https://github.com/noxgle/one/pull/42/") == ("noxgle", "one", 42)
    assert parse_pull_request_url("task.md") is None


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/noxgle/one/pull/42",
        "https://github.com/noxgle/one/issues/42",
        "https://github.com/noxgle/one/pull/42?diff=split",
        "https://example.com/noxgle/one/pull/42",
        "https://github.com/../one/pull/42",
        "https://[bad-url/noxgle/one/pull/42",
    ],
)
def test_parse_rejects_noncanonical_pull_request_urls(url: str) -> None:
    with pytest.raises(JobError):
        parse_pull_request_url(url)


def test_read_task_file(tmp_path: Path) -> None:
    task = tmp_path / "task.md"
    task.write_text("Update the documentation.", encoding="utf-8")
    assert read_task_file(str(task)) == "Update the documentation."


def test_read_task_file_rejects_empty_and_non_utf8_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty.md"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(JobError, match="empty"):
        read_task_file(str(empty))

    binary = tmp_path / "binary.md"
    binary.write_bytes(b"\xff")
    with pytest.raises(JobError, match="UTF-8"):
        read_task_file(str(binary))


def test_pr_task_contains_checkout_context_and_review_instruction() -> None:
    pr = PullRequest(
        owner="noxgle",
        repository="one",
        number=42,
        url="https://github.com/noxgle/one/pull/42",
        title="Add a job runner",
        base_ref="main",
    )
    task = make_pull_request_task(pr)
    assert "Review pull request #42" in task
    assert "origin/base" in task
    assert "Do not modify files" in task
    assert "findingsCount" in task


def test_run_arguments_use_headless_isolated_configuration() -> None:
    args = Namespace(provider="openai", model="gpt-4.1", preset="readonly", thinking="high")
    command = _run_arguments(args)
    assert command[:2] == ["run", "--json"]
    assert "--no-session" in command
    assert "--no-extensions" in command
    assert "--no-mcp" in command
    assert ["--provider", "openai"] == command[command.index("--provider"):command.index("--provider") + 2]
    assert command[-1] == "@ /run/onejob/task.md".replace("@ ", "@")


def test_pr_container_command_fetches_in_container_and_removes_token_before_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    args = Namespace(
        image="one-agent:local",
        config_dir=None,
        no_config=False,
        provider="openai",
        model="gpt-4.1",
        preset=None,
        thinking=None,
    )
    pr = PullRequest(
        owner="noxgle",
        repository="one",
        number=42,
        url="https://github.com/noxgle/one/pull/42",
        title="Add a job runner",
        base_ref="main",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    task_file = tmp_path / "task.md"
    task_file.write_text("review", encoding="utf-8")

    command, env = build_container_command(args, workspace, task_file, pull_request=pr)
    assert command[0:2] == ["docker", "run"]
    assert "--entrypoint" in command
    assert command[command.index("--preset") + 1] == "readonly"
    assert "--no-skills" in command
    assert not any(item.endswith(",dst=/config") for item in command)
    assert any(item.startswith("/config:rw") and "uid=" in item for item in command)
    assert any("repo" in item and item.endswith(",dst=/workspace") for item in command)
    assert "refs/pull/$ONEJOB_NUMBER/head" in command[command.index("-ec") + 1]
    assert "unset ONEJOB_GH_TOKEN" in command[command.index("-ec") + 1]
    assert command[command.index("-ec") + 2:command.index("-ec") + 4] == ["onejob", "one"]
    assert "ONEJOB_GH_TOKEN" in command
    assert env["ONEJOB_GH_TOKEN"] == ""
    assert command[-1] == "@ /run/onejob/task.md".replace("@ ", "@")


def test_extract_finish_result_preserves_structured_report() -> None:
    expected = {
        "finished": True,
        "goalSuccess": True,
        "summary": "Reviewed the change.",
        "report": {"findings": [], "findingsCount": 0},
    }
    encoded = json.dumps({"summary": "Reviewed the change.", "finish": expected})
    assert extract_finish_result(encoded) == expected


def test_extract_finish_result_supports_older_images() -> None:
    encoded = json.dumps({"summary": "done", "goalSuccess": True, "finished": True})
    assert extract_finish_result(encoded) == {
        "finished": True,
        "goalSuccess": True,
        "summary": "done",
    }


def test_extract_finish_result_rejects_non_json() -> None:
    with pytest.raises(JobError, match="valid JSON"):
        extract_finish_result("not-json")


def test_write_finish_result_is_private_json(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "result.json"
    result = {"finished": True, "goalSuccess": True, "summary": "done"}
    write_finish_result(path, result)
    assert json.loads(path.read_text(encoding="utf-8")) == result
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
