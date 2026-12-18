"""fone — serwis HTTP/SSE przed agentem `one` w trybie RPC.

Wersja FONE jest źródłem prawdy tutaj: `pyproject.toml`, OpenAPI (`/openapi.json`)
i `/health` czytają tę samą wartość. Wersja `one` (osobny pakiet `one-agent`,
osobne wersjonowanie) NIE jest tu zapisana — raportuje ją `/metrics`
(`fone_build_info`) oraz brama wersji `fone/version_gate.py`.
"""
from __future__ import annotations

#: Wersja serwisu fone (SemVer). Zmiana wymaga wpisu w `CHANGELOG.md`.
__version__ = "1.0.2"

__all__ = ["__version__"]
