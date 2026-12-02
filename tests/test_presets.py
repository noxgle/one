"""Preset parser tests."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest

from one.core.presets import (
    PresetError,
    clear_preset_diagnostics,
    discover_presets,
    parse_preset,
    preset_diagnostics,
)


def test_packaged_presets_are_discoverable(tmp_path) -> None:
    presets = discover_presets(str(tmp_path))
    assert set(presets) == {"default", "readonly", "explore"}
    assert presets["readonly"].tools and "bash" not in presets["readonly"].tools
    assert all(preset.is_builtin for preset in presets.values())


def test_packaged_explore_is_a_bounded_local_worker(tmp_path) -> None:
    preset = discover_presets(str(tmp_path))["explore"]
    assert preset.tools == ("read", "read_image", "grep", "find", "ls", "evidence_read", "finish")
    assert preset.mcp_servers == ()
    assert preset.model is None
    assert len(preset.description) <= 160
    assert "file:line" in preset.description
    for instruction in ("one bounded assignment", "Search before reading", "Answer:", "Evidence:", "Gaps:"):
        assert instruction in preset.body


@pytest.mark.parametrize("header", ["thinking: true", "unknown: nope", "temperature: .nan"])
def test_preset_parser_rejects_unsafe_or_unknown_values(header: str) -> None:
    content = f"---\nversion: 1\nid: safe\nname: Safe\n{header}\n---\nrole"
    with pytest.raises(PresetError):
        parse_preset(content)


def test_preset_parser_rejects_duplicate_keys_and_sandboxes() -> None:
    with pytest.raises(PresetError, match="duplicate"):
        parse_preset("---\nversion: 1\nid: safe\nid: other\nname: Safe\n---\n")
    preset = parse_preset("---\nversion: 1\nid: safe\nname: Safe\nsandboxes: [future]\n---\nrole")
    assert preset.sandboxes == ("future",)


@pytest.mark.parametrize(("header", "expected"), [
    ("", None),
    ("mcp_servers: []", ()),
    ("mcp_servers: [alpha, beta]", ("alpha", "beta")),
])
def test_preset_mcp_servers(header: str, expected: tuple[str, ...] | None) -> None:
    preset = parse_preset(f"---\nversion: 1\nid: safe\nname: Safe\n{header}\n---\n")
    assert preset.mcp_servers == expected


@pytest.mark.parametrize("value", [
    "null", "true", "server", "{}", "[null]", "[true]", "[123]", "[[]]",
    "['']", "['   ']", "[' alpha']", "['alpha ']", "[alpha, alpha]",
])
def test_preset_rejects_invalid_mcp_servers(value: str) -> None:
    with pytest.raises(PresetError, match="mcp_servers"):
        parse_preset(f"---\nversion: 1\nid: safe\nname: Safe\nmcp_servers: {value}\n---\n")


@pytest.mark.parametrize("ident", ["default", "readonly", "explore"])
def test_user_collision_with_reserved_preset_is_reported_not_shadowed(tmp_path, ident: str) -> None:
    directory = tmp_path / "presets"
    directory.mkdir()
    (directory / f"{ident}.md").write_text(
        f"---\nversion: 1\nid: {ident}\nname: Override\nmcp_servers: []\n---\n", encoding="utf-8"
    )
    clear_preset_diagnostics()
    presets = discover_presets(str(tmp_path))
    # The packaged definition is retained; the user file never shadows it.
    assert presets[ident].is_builtin
    assert presets[ident].name != "Override"
    diagnostics = preset_diagnostics()
    assert any(item["id"] == ident and "reserved preset id" in item["error"] for item in diagnostics)


def test_malformed_user_preset_does_not_block_other_presets(tmp_path) -> None:
    directory = tmp_path / "presets"
    directory.mkdir()
    (directory / "broken.md").write_text("not a preset", encoding="utf-8")
    (directory / "review.md").write_text(
        "---\nversion: 1\nid: review\nname: Review\ntools: [read, finish]\n---\nReview.\n",
        encoding="utf-8",
    )
    clear_preset_diagnostics()
    presets = discover_presets(str(tmp_path))
    assert "review" in presets and not presets["review"].is_builtin
    assert "broken" not in presets
    assert any(item["id"] == "broken" for item in preset_diagnostics())


def test_multiple_user_presets_are_discovered_with_user_origin(tmp_path) -> None:
    directory = tmp_path / "presets"
    directory.mkdir()
    for ident in ("review", "research", "coding", "docs", "my-readonly"):
        (directory / f"{ident}.md").write_text(
            f"---\nversion: 1\nid: {ident}\nname: {ident.title()}\ntools: [read, finish]\n---\n{ident}\n",
            encoding="utf-8",
        )
    presets = discover_presets(str(tmp_path))
    for ident in ("review", "research", "coding", "docs", "my-readonly"):
        assert ident in presets
        assert presets[ident].origin == "user"
        assert not presets[ident].is_builtin
