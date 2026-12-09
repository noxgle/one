"""Validation for generation sampling parameters (``top_p`` / ``top_k``).

These are deliberately separate from :mod:`one.core.temperature`:

* ``temperature`` is normalized to tenths inside ``0.0..1.2``;
* ``top_p`` is a probability mass in ``0.0..1.0`` and is **not** rounded, so
  common values such as ``0.95`` survive unchanged;
* ``top_k`` is a non-negative integer where ``0`` means "no filter" for the
  backends that accept it (llama.cpp, Ollama).

``None`` always means "not set" — the caller should fall back to the model
default. It never means "disabled".
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import math
from typing import Any

TOP_P_MIN = 0.0
TOP_P_MAX = 1.0
TOP_K_MIN = 0
# A defensive upper bound: no real backend accepts a truncation set larger than
# this, and it keeps a bogus config from producing an absurd payload.
TOP_K_MAX = 1_000_000

DEFAULT_TOP_P: float | None = None
DEFAULT_TOP_K: int | None = None

# Names accepted in ``models.json`` ``supportedParameters``.
SUPPORTED_SAMPLING_PARAMETERS: frozenset[str] = frozenset({"temperature", "top_p", "top_k"})


def normalize_top_p(value: Any) -> float:
    """Validate *value* as a nucleus-sampling probability.

    Accepts finite numbers in ``[0.0, 1.0]``. Strings are rejected on purpose:
    a silently coerced ``"0.5"`` hides a configuration mistake.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("top_p must be a number from 0.0 to 1.0")
    number = float(value)
    if not math.isfinite(number) or not TOP_P_MIN <= number <= TOP_P_MAX:
        raise ValueError("top_p must be between 0.0 and 1.0")
    # Canonicalize negative zero so payloads and persisted state stay stable.
    return 0.0 if number == 0 else number


def normalize_top_k(value: Any) -> int:
    """Validate *value* as a truncation-set size.

    ``0`` is accepted and means "no filter" for backends that support it.
    Floats, strings and booleans are rejected.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("top_k must be a whole number from 0 to 1000000")
    if not TOP_K_MIN <= value <= TOP_K_MAX:
        raise ValueError("top_k must be between 0 and 1000000")
    return value


def optional_top_p(value: Any) -> float | None:
    """Return a validated ``top_p`` or ``None`` when *value* is unset."""
    if value is None:
        return None
    return normalize_top_p(value)


def optional_top_k(value: Any) -> int | None:
    """Return a validated ``top_k`` or ``None`` when *value* is unset."""
    if value is None:
        return None
    return normalize_top_k(value)


def normalize_supported_parameters(value: Any) -> frozenset[str]:
    """Return the recognized capability names from a ``models.json`` list.

    Unknown names are dropped rather than rejected: a newer config may declare
    a parameter this build does not understand yet, and that must not make the
    whole model entry unusable.
    """
    if value is None:
        return frozenset()
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("supportedParameters must be a list of parameter names")
    names: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("supportedParameters entries must be strings")
        name = item.strip()
        if name in SUPPORTED_SAMPLING_PARAMETERS:
            names.add(name)
    return frozenset(names)
