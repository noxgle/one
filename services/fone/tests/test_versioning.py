"""Wersjonowanie FONE vs ONE (T051).

Reguły, które test pilnuje:
  * `/health` raportuje wersję FONE, a single-source tej wersji to `fone/__init__.py`
    (ten sam wartości używają OpenAPI i `/metrics`),
  * wersja `one` (pin kompatybilności `ONE_AGENT_VERSION`) jest raportowana
    osobno — w `/metrics` (`fone_build_info`, `fone_one_version_gate_state`),
    nigdy jako wersja serwisu,
  * zmiana tylko w `pyproject.toml` FONE albo tylko w `one/config.py` nie może
    przejść bez świadomej decyzji: spójność FONE↔pyproject i pin↔`one/config.py`
    jest sprawdzana wprost.

Bez sieci i bez providerów.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import fone
import fone.main as main_module
from fone.version_gate import reset_version_gate

_FONE_ROOT = Path(__file__).resolve().parents[1]
_PYPROJECT = _FONE_ROOT / "pyproject.toml"
_DOCKERFILE = _FONE_ROOT / "Dockerfile"


def _monorepo_root() -> Path | None:
    for candidate in (_FONE_ROOT, *_FONE_ROOT.parents):
        if (candidate / "one" / "config.py").is_file():
            return candidate
    return None


def test_health_reports_the_fone_version() -> None:
    """`/health` mówi o fone, nie o `one` (liveness nie zna procesu `one`)."""
    client = main_module.app
    payload = client.openapi()
    assert payload["info"]["version"] == fone.__version__
    schema = main_module.HealthResponse()
    assert schema.version == fone.__version__


def test_fone_version_is_dynamically_sourced_from_package() -> None:
    config = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    project = config["project"]
    assert "version" not in project, "pyproject.toml must not duplicate fone.__version__"
    assert "version" in project["dynamic"]
    setuptools_dynamic = config["tool"]["setuptools"]["dynamic"]
    assert setuptools_dynamic["version"] == {"attr": "fone.__version__"}
    assert re.match(r"^\d+\.\d+\.\d+$", fone.__version__), fone.__version__


def test_release_workflows_have_disjoint_package_tag_triggers() -> None:
    root = _monorepo_root()
    if root is None:
        pytest.skip("release workflows are not present in the FONE-only image")
    one_workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
    fone_workflow = (root / ".github/workflows/fone-release.yml").read_text(encoding="utf-8")
    assert '- "v*"' in one_workflow
    assert '- "fone-v*"' not in one_workflow
    assert '- "fone-v*"' in fone_workflow
    assert '- "v*"' not in fone_workflow
    assert "pypa/gh-action-pypi-publish@release/v1" in one_workflow
    assert "pypa/gh-action-pypi-publish@release/v1" in fone_workflow
    assert "environment:\n      name: pypi-fone" in fone_workflow
    assert "one-agent==" not in fone_workflow


def test_metrics_report_fone_and_one_versions_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wersja FONE i wersja `one` (pin) to dwie różne próbki /metrics."""
    monkeypatch.setenv("FONE_ONE_VERSION", "0.1.178")
    monkeypatch.delenv("FONE_TEST_TOKEN", raising=False)
    reset_version_gate()
    try:
        lines = main_module._startup_metrics()
    finally:
        reset_version_gate()

    text = "\n".join(lines)
    info = next(line for line in lines if line.startswith("fone_build_info"))
    assert f'fone_version="{fone.__version__}"' in info
    assert 'one_expected_version="0.1.178"' in info
    # Wersja `one` nie jest wersją serwisu: osobna próbka i osobna etykieta.
    assert "one_expected_version" in text
    assert 'fone_one_version_gate_state{state="unchecked"} 1' in text


def test_version_gate_state_follows_the_gate_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FONE_ONE_VERSION", raising=False)
    reset_version_gate()
    lines = main_module._startup_metrics()
    assert any('fone_one_version_gate_state{state="disabled"} 1' in line for line in lines)
    assert any('one_expected_version="unset"' in line for line in lines)


def test_one_agent_is_not_a_fone_dependency() -> None:
    """FONE nie może zacząć zależeć od `one-agent`: ONE jest procesem na $PATH."""
    config = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    project = config.get("project", {})
    requirements: list[str] = list(project.get("dependencies", ()))
    for extra in (project.get("optional-dependencies") or {}).values():
        requirements.extend(extra)
    names = {re.split(r"[<>=!~;\[\s]", r, 1)[0].strip().lower() for r in requirements}
    assert "one-agent" not in names, f"pyproject FONE nie może instalować one-agent: {sorted(names)}"

    # W buildu obrazu `one-agent` jest lokalnym katalogiem, nie pinnem PyPI.
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    assert not re.search(r"one-agent==", dockerfile), (
        "Dockerfile FONE nie może instalować one-agent z PyPI"
    )


def test_one_and_fone_versions_have_independent_sources() -> None:
    """Independent release trains may share a version; source wiring must remain separate."""
    root = _monorepo_root()
    if root is None:
        pytest.skip("brak źródła ONE w tym środowisku (obraz Docker)")
    one_version = re.search(
        r'^VERSION\s*=\s*"([0-9.]+)"',
        (root / "one" / "config.py").read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert one_version
    one_config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" in one_config["project"]["dynamic"]
    assert one_config["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "one.config.VERSION"
    }
    fone_config = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    assert "version" not in fone_config["project"]
    assert "version" in fone_config["project"]["dynamic"]
    assert fone_config["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "fone.__version__"
    }
    pinned = re.findall(
        r"^ARG\s+ONE_AGENT_VERSION=(\S+)\s*$",
        _DOCKERFILE.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert pinned == [one_version.group(1)]
