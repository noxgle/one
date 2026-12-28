# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path

import pytest

from one.resources.resource_loader import DefaultResourceLoader, _build_header, _system_env, _user_privileges


def _mk_loader(tmp_path: Path, no_skills: bool = True, **kwargs):
    cwd = tmp_path / "proj"
    cwd.mkdir(parents=True, exist_ok=True)
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    return DefaultResourceLoader(cwd=str(cwd), agent_dir=str(agent_dir), settings_manager=None, no_skills=no_skills, **kwargs)


@pytest.mark.asyncio
async def test_system_prompt_includes_header_tools_and_project_context(tmp_path: Path):
    (tmp_path / "proj").mkdir(parents=True, exist_ok=True)
    (tmp_path / "proj" / "AGENTS.md").write_text("Project rules here.", encoding="utf-8")

    loader = _mk_loader(tmp_path)
    await loader.reload()
    prompt = loader.get_system_prompt(["read", "bash", "grep", "finish"])

    # Header with environment context.
    assert "Current date:" in prompt
    assert f"workspace={tmp_path / 'proj'}" in prompt
    assert "env=" in prompt
    assert "user_privileges=" in prompt

    # Adapted base prompt.
    assert "You are ONE an autonomous terminal agent." in prompt
    assert 'Return exactly ONE dict per response:' in prompt

    # Tools listed with arg schemas.
    assert "- read {path, offset?, limit?, progress_summary?}" in prompt
    assert "- bash {command, timeout?, background?, progress_summary?}" in prompt
    assert "- grep {pattern, path?, progress_summary?}" in prompt
    assert "- finish {summary, goal_success, report?}" in prompt

    # Project context still appended.
    assert "Project rules here." in prompt


@pytest.mark.asyncio
async def test_system_prompt_honors_custom_and_append(tmp_path: Path):
    loader = _mk_loader(tmp_path, system_prompt="CUSTOM SYSTEM", append_system_prompt="APPENDIX")
    await loader.reload()
    prompt = loader.get_system_prompt(["read"])

    assert "CUSTOM SYSTEM" in prompt
    assert "APPENDIX" in prompt
    assert "Current date:" in prompt  # header always present
    assert "workspace=" in prompt
    assert "env=" in prompt


@pytest.mark.asyncio
async def test_system_prompt_without_read_skips_skills(tmp_path: Path):
    skills_dir = tmp_path / "agent" / "skills" / "demo"
    skills_dir.mkdir(parents=True, exist_ok=True)
    (skills_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: A demo skill\n---\n\n## Demo skill\n",
        encoding="utf-8",
    )

    loader = _mk_loader(tmp_path, no_skills=False)
    await loader.reload()

    with_read = loader.get_system_prompt(["read", "bash"])
    assert "# Skills" in with_read
    assert "demo" in with_read

    without_read = loader.get_system_prompt(["bash", "finish"])
    assert "# Skills" not in without_read


def test_env_helpers_do_not_crash() -> None:
    header = _build_header("/tmp/some/workspace")
    assert "Current date:" in header
    assert "workspace=/tmp/some/workspace" in header
    assert isinstance(_system_env(), str) and _system_env()
    assert _user_privileges() in {"root", "user", "user(sudo)", "user(sudo nopasswd)"}


@pytest.mark.asyncio
async def test_system_prompt_includes_read_image_schema(tmp_path: Path):
    """The read_image tool schema should appear when included in the tools list."""
    loader = _mk_loader(tmp_path)
    await loader.reload()
    prompt = loader.get_system_prompt(["read", "read_image", "bash", "finish"])
    assert "read_image" in prompt
    assert "{path}" in prompt
    # read_image schema should appear in the tools list.
    assert "read_image {path}" in prompt


@pytest.mark.asyncio
async def test_system_prompt_skill_disambiguation_includes_syntax_warning(tmp_path: Path):
    """The system prompt must contain the /skill:<name> disambiguation text."""
    skill_dir = tmp_path / "agent" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: A demo\n---\n\n## Demo\n",
        encoding="utf-8",
    )

    loader = _mk_loader(tmp_path, no_skills=False)
    await loader.reload()

    prompt = loader.get_system_prompt(["read", "bash"])

    # Must mention the UI command syntax
    assert "/skill:<name>" in prompt
    # Must say it's a TUI/interactive UI command, not a file path
    assert "UI command" in prompt
    assert "TUI/interactive" in prompt
    # Must explicitly forbid passing it to read
    assert "MUST NEVER" in prompt or "must never" in prompt or "never" in prompt
    # Must mention filePath from metadata
    assert "filePath" in prompt
    # Must mention progressive disclosure
    assert "progressive" in prompt.lower()


@pytest.mark.asyncio
async def test_system_prompt_skill_disambiguation_lists_filepaths(tmp_path: Path):
    """Each skill in the system prompt must include its filePath."""
    skill_dir = tmp_path / "agent" / "skills" / "path-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: path-skill\ndescription: Has a path\n---\n\nBody\n",
        encoding="utf-8",
    )

    loader = _mk_loader(tmp_path, no_skills=False)
    await loader.reload()

    prompt = loader.get_system_prompt(["read"])
    skills_section = prompt
    assert "path-skill" in skills_section
    # The filePath should appear for each listed skill
    assert "SKILL.md" in skills_section
    # Verify filePath key appears near skill name
    assert "(filePath:" in skills_section
