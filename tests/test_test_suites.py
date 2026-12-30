"""Guards for the test-tier infrastructure: suite lists, markers, and the written policy.

`scripts/test.sh` suites are hand-maintained file lists, so they drift: a test module
that is in no suite is only ever covered by an accidental full run. These tests keep
the lists complete, keep the `smoke` tier fast and offline, keep `slow` a real tier,
and pin the two-stage validation policy (stage 1 focused, stage 2 full pre-PR) in
`AGENTS.md`, `services/fone/AGENTS.md`, `scripts/test.sh` and `CONTRIBUTING.md`, so
the same contradiction the tiers were written to remove cannot silently return.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_SH = REPO_ROOT / "scripts" / "test.sh"
TESTS_DIR = REPO_ROOT / "tests"
PYPROJECT = REPO_ROOT / "pyproject.toml"
AGENTS_MD = REPO_ROOT / "AGENTS.md"
FONE_AGENTS_MD = REPO_ROOT / "services" / "fone" / "AGENTS.md"
CONTRIBUTING = REPO_ROOT / "CONTRIBUTING.md"
TEST_STRATEGY = REPO_ROOT / "website" / "src" / "content" / "docs" / "maintainers" / "test_strategy.md"

MODULE_RE = re.compile(r"tests/test_[A-Za-z0-9_]+\.py")
SUITE_CASE_RE = re.compile(r"^    ([a-z][a-z0-9_|:-]*)\)\n(.*?)^        ;;", re.MULTILINE | re.DOTALL)

# The FONE suites name modules inside services/fone/tests, which the root suite never
# collects; they are checked by the FONE suite and scripts/test_changed.py instead.
FONE_SUITE_NAMES = {"fone", "fone-rpc"}

#: The smoke tier must stay a few-seconds, offline baseline. Anything that spawns a
#: process, opens a socket, or waits in real time belongs in a component suite.
SMOKE_FORBIDDEN = (
    "subprocess",
    "socket",
    "httpx",
    "requests.",
    "urllib.request",
    "time.sleep",
    "asyncio.sleep",
)


def _test_modules() -> set[str]:
    return {f"tests/{path.name}" for path in TESTS_DIR.glob("test_*.py")}


def _suite_blocks() -> dict[str, str]:
    """Suite bodies keyed by every alias (`all|full` becomes `all` and `full`)."""
    text = TEST_SH.read_text(encoding="utf-8")
    blocks: dict[str, str] = {}
    for label, body in SUITE_CASE_RE.findall(text):
        for alias in label.split("|"):
            blocks[alias] = body
    return blocks


def _listed_modules() -> set[str]:
    listed: set[str] = set()
    for name, body in _suite_blocks().items():
        if name in FONE_SUITE_NAMES:
            continue
        listed.update(MODULE_RE.findall(body))
    return listed


def _module_marker_source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _module_marked(marker: str) -> set[str]:
    """Modules whose whole file carries the marker (`pytestmark = ...mark.<marker>`)."""
    pattern = re.compile(rf"^pytestmark\s*=.*mark\.{marker}\b", re.MULTILINE)
    return {
        f"tests/{path.name}"
        for path in TESTS_DIR.glob("test_*.py")
        if pattern.search(_module_marker_source(path))
    }


def _modules_with_marker(marker: str) -> set[str]:
    """Modules with the marker on the module or on any single test."""
    pattern = re.compile(rf"mark\.{marker}\b")
    return {
        f"tests/{path.name}"
        for path in TESTS_DIR.glob("test_*.py")
        if pattern.search(_module_marker_source(path))
    }


def _pyproject_markers() -> list[str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return list(data["tool"]["pytest"]["ini_options"]["markers"])


def test_every_test_module_is_in_a_suite_or_the_slow_tier() -> None:
    """A module covered by neither a suite list nor the `-m slow` tier is a coverage gap."""
    covered = _listed_modules() | _module_marked("slow")
    missing = sorted(_test_modules() - covered)
    assert missing == [], f"test modules in no suite and not slow-marked: {missing}"


def test_suite_lists_only_name_existing_test_modules() -> None:
    """Renamed or deleted modules must not stay in a hand-maintained list."""
    stale = sorted(_listed_modules() - _test_modules())
    assert stale == [], f"suites name test modules that do not exist: {stale}"


def test_suite_lists_cover_the_bulk_of_the_suite() -> None:
    """Guard the parser itself: the suites are supposed to name nearly every module."""
    modules = _test_modules()
    listed = _listed_modules() & modules
    assert len(modules) > 150, "unexpectedly few test modules: is the parser broken?"
    assert len(listed) >= len(modules) * 0.9, f"suites name only {len(listed)} of {len(modules)} modules"
    assert {"quick", "slow", "all", "full", "fone", "fone-rpc"} <= set(_suite_blocks())


def test_smoke_tier_modules_stay_fast_and_offline() -> None:
    """`scripts/test.sh quick` is a seconds-long offline baseline, not a subprocess suite."""
    offenders: dict[str, list[str]] = {}
    for module in sorted(_module_marked("smoke")):
        text = _module_marker_source(REPO_ROOT / module)
        hits = [token for token in SMOKE_FORBIDDEN if token in text]
        if hits:
            offenders[module] = hits
    assert offenders == {}, f"smoke-marked modules are not fast/offline: {offenders}"
    assert _module_marked("smoke"), "no module carries the smoke marker: `quick` selects nothing"


def test_markers_are_declared_in_pyproject() -> None:
    markers = _pyproject_markers()
    for marker in ("smoke", "slow", "snapshot"):
        assert any(entry.split(":", 1)[0] == marker for entry in markers), markers


def test_slow_marker_is_a_suite_and_is_documented() -> None:
    """`slow` must be runnable as its own tier and every slow module must be listed in the docs."""
    suite_text = TEST_SH.read_text(encoding="utf-8")
    assert "-m slow" in suite_text, "scripts/test.sh has no slow tier"
    assert "-m slow" not in _suite_blocks()["all"], "the full suite must not deselect slow tests"
    assert "-m smoke" not in _suite_blocks()["all"], "the full suite must not deselect any test"

    doc = TEST_STRATEGY.read_text(encoding="utf-8")
    undocumented = sorted(module for module in _modules_with_marker("slow") if Path(module).name not in doc)
    assert undocumented == [], f"slow-marked tests missing from the audit in test_strategy.md: {undocumented}"
    assert len(_modules_with_marker("slow")) >= 1


def test_agents_md_states_the_two_stage_policy_without_the_old_rule() -> None:
    """The old 'full verification before every task' bullet contradicted the focused tier."""
    text = AGENTS_MD.read_text(encoding="utf-8")
    assert "Full verification before declaring a task done" not in text
    assert "### Test validation tiers" in text
    assert "Stage 1" in text and "Stage 2" in text
    assert "Do not run the full suite after every" in text
    assert "before opening or marking a PR ready" in text
    assert "smoke baseline only" in text


def test_fone_agents_md_uses_the_same_tiers() -> None:
    text = FONE_AGENTS_MD.read_text(encoding="utf-8")
    assert "musi być zielony przed każdą zmianą zachowania" not in text
    assert "### Stage 1" in text and "### Stage 2" in text
    # Separate environment and opt-in integration tests stay explicit.
    assert "Marker `integration`" in text or "marker `integration`" in text


def test_quick_suite_is_documented_as_smoke_only() -> None:
    assert "Smoke baseline only" in TEST_SH.read_text(encoding="utf-8")
    contributing = CONTRIBUTING.read_text(encoding="utf-8")
    assert "Not a substitute for validating a change" in contributing


def test_contributing_states_the_issue_linkage_convention() -> None:
    """A merged fix must be able to close its issue, and the rule must be written down.

    PR #129 merged the fix for #123 while linking it as `Refs`, which closes nothing, so a
    completed `bug` stayed in the open list. These assertions keep the closing-keyword rule
    and the deliberate non-closing form from silently leaving the file again.
    """
    contributing = CONTRIBUTING.read_text(encoding="utf-8")
    assert "A PR that completes an issue closes it." in contributing
    assert "`Closes #<number>` or `Fixes #<number>`" in contributing
    assert "`Refs <issue URL>` is the deliberate non-closing link" in contributing
    # The PR-body template and the submission checklist carry the same rule.
    assert "Issue linkage: <Closes #<number>" in contributing
    assert "7. The PR body carries `Closes #<number>`" in contributing


def test_selector_reports_the_stage_boundary(monkeypatch, capsys) -> None:
    """A fast local run must say that it is not the pre-PR gate."""
    from scripts import test_changed

    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/tools/bash.py"], "deadbeef"),
    )
    monkeypatch.setattr(
        test_changed,
        "select_tests",
        lambda files: test_changed.Selection(
            full=False,
            tests=("tests/test_tools.py",),
            rules=("tools (one/tools/bash.py)",),
        ),
    )
    assert test_changed.main(["--dry-run", "--base", "main"]) == 0
    out = capsys.readouterr().out
    assert "stage 1" in out
    assert "command: python -m pytest -q tests/test_tools.py" in out
