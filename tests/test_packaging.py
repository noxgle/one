"""Packaging contract: the `one-agent` wheel never contains FONE (T012).

`services/fone/` is a separate package with its own `pyproject.toml`, tests and
image. The root build backend discovers packages with ``include = ["one*"]``,
which would match a top-level ``fone`` package if FONE code ever leaked into the
root import path or if the filter were widened. This test builds the wheel from
the repository root and asserts the artifact ships only ``one/...`` modules.

Marked ``slow`` because it runs a real ``python -m build``. It is the gate for
``pyproject.toml``/``MANIFEST.in`` changes and for any move of FONE files.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.slow


def _build_wheel(dist_dir: Path) -> Path:
    """Build only the wheel into ``dist_dir`` and return its path.

    Same command as the CI ``build`` job (isolated build backend), so the
    assertion covers the artifact CI publishes. Requires the ``build`` package
    (``pip install -e '.[release]'``); skipped with a clear reason when absent.
    """
    pytest.importorskip("build", reason="wheel build test needs the `release` extra")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--outdir",
            str(dist_dir),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
        cwd=str(REPO_ROOT),
        env={**__import__("os").environ, "ONE_CODING_AGENT_DIR": str(dist_dir / "state")},
    )
    if result.returncode != 0:
        pytest.fail(
            "wheel build failed (the isolated build backend may need network "
            f"access to resolve setuptools):\n{result.stdout}\n{result.stderr}"
        )

    wheels = sorted(path.name for path in dist_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected exactly one wheel, got: {wheels}"
    return dist_dir / wheels[0]


def _wheel_entries(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        return archive.namelist()


def _dist_info_prefix(entries: list[str]) -> str:
    """Return the single `*.dist-info` directory present in the wheel."""
    prefixes = {
        entry.split("/", 1)[0] for entry in entries if ".dist-info/" in entry
    }
    assert len(prefixes) == 1, f"expected one dist-info dir, got: {sorted(prefixes)}"
    return prefixes.pop()


def test_one_agent_wheel_contains_no_fone_modules(tmp_path: Path) -> None:
    """The wheel ships `one/...` only: no `fone/`, no `services/fone/`."""
    entries = _wheel_entries(_build_wheel(tmp_path))

    top_level = {entry.split("/", 1)[0] for entry in entries}
    assert "one" in top_level, f"unexpected top-level dirs: {sorted(top_level)}"

    offenders = [
        entry
        for entry in entries
        if entry.startswith("fone/")
        or entry.startswith("fone.")
        or entry.startswith("services/")
        or "services/fone" in entry
        or Path(entry).name == "fone"
    ]
    assert not offenders, f"FONE leaked into the one-agent wheel: {offenders[:20]}"

    foreign_modules = [
        entry for entry in entries if entry.endswith(".py") and not entry.startswith("one/")
    ]
    assert not foreign_modules, f"modules outside the `one` package: {foreign_modules[:20]}"


def test_wheel_record_and_top_level_stay_one_only(tmp_path: Path) -> None:
    """`top_level.txt` names `one`; RECORD has no FONE paths (pip install guard)."""
    wheel = _build_wheel(tmp_path)
    entries = _wheel_entries(wheel)
    dist_info = _dist_info_prefix(entries)
    with zipfile.ZipFile(wheel) as archive:
        top_level = archive.read(f"{dist_info}/top_level.txt").decode()
        record = archive.read(f"{dist_info}/RECORD").decode()

    assert top_level.split() == ["one"], f"unexpected top_level.txt: {top_level!r}"
    assert "fone" not in record, "RECORD references FONE paths"


def test_wheel_version_matches_one_config_version(tmp_path: Path) -> None:
    """Version stays single-sourced in `one/config.py:VERSION` (release contract)."""
    sys.path.insert(0, str(REPO_ROOT))
    try:
        from one.config import VERSION
    finally:
        sys.path.pop(0)

    wheel = _build_wheel(tmp_path)
    match = re.match(r"^one_agent-(.+)-py3-none-any\.whl$", wheel.name)
    assert match, f"unexpected wheel name: {wheel.name}"
    assert match.group(1) == VERSION, (
        f"wheel version {match.group(1)} != one/config.py VERSION {VERSION}"
    )


def test_root_package_discovery_selects_one_only() -> None:
    """The root build config resolves to `one*` packages and never to `fone`.

    `services/fone/fone` is a real package inside this repository, so the guard
    is the build filter, not the absence of the code. If the filter widens, FONE
    would ship inside `one-agent`.
    """
    config = REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    find = data["tool"]["setuptools"]["packages"]["find"]
    assert find["where"] == ["."]
    assert find["include"] == ["one*"], f"root include filter changed: {find['include']}"

    pytest.importorskip("setuptools", reason="discovery check needs setuptools installed")
    from setuptools.config.pyprojecttoml import read_configuration

    packages = read_configuration(str(config))["tool"]["setuptools"]["packages"]
    assert isinstance(packages, list), "root packages must resolve to an explicit list"

    names = sorted(packages)
    assert "one" in names, f"`one` itself must stay packaged: {names}"
    assert not [n for n in names if n == "fone" or n.startswith("fone.")], (
        f"root discovery matched FONE: {names}"
    )


def test_fone_package_metadata_is_separate_from_one_agent() -> None:
    """`services/fone/pyproject.toml` declares `fone` and does not depend on it."""
    data = tomllib.loads((REPO_ROOT / "services" / "fone" / "pyproject.toml").read_text())
    project = data["project"]
    assert project["name"] == "fone"

    deps = json.dumps(project.get("dependencies", []) + list(project.get("optional-dependencies", {}).values()))
    assert "one-agent" not in deps, (
        "FONE must not declare one-agent as a dependency; it runs `one` as a "
        "subprocess and verifies the version at worker startup"
    )
