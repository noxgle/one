"""Wspólny rozpoznawacz dyspozycji `one --mode rpc` (testy T043).

Dwa miejsca monorepo muszą pytać o to samo: `one/modes/rpc_mode.py` (strona
ONE) i `services/fone` (strona FONE, `fone/protocol_handshake.py`). Oba czytają
źródło `run_rpc_mode` i wyliczają zbiór komend, które dispatcher realnie
rozpoznaje. Ten helper jest jeden, żeby oba testy nie dryfowały od siebie —
reguła rozpoznawania mieszka tu, a nie w dwóch kopiach regexów.

Reguła: gałęzie `ctype == "<nazwa>"` oraz `ctype in {"<nazwa>", ...}`, plus
finalne odrzucenie `Unknown command`. Zbiór jest nazw komend, nie nazw zmiennych.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import re
from collections.abc import Iterable

#: Wzorce rozpoznawania komend w łańcuchu dyspozycji `run_rpc_mode`.
_SINGLE_COMMAND_RE = re.compile(r'ctype\s*==\s*"([A-Za-z0-9_]+)"')
_GROUP_COMMAND_RE = re.compile(r'ctype\s+in\s*\{([^}]*)\}')
_IN_SET_NAME_RE = re.compile(r'"([A-Za-z0-9_]+)"')

#: Marka, że dispatcher nadal odrzuca nieznane komendy (brak cichego akceptu).
UNKNOWN_COMMAND_MARKER = "Unknown command"


def recognized_rpc_commands(source: str) -> set[str]:
    """Zwróć nazwy komend rozpoznawanych przez łańcuch dyspozycji w `source`."""
    recognized = set(_SINGLE_COMMAND_RE.findall(source))
    for group in _GROUP_COMMAND_RE.findall(source):
        recognized.update(_IN_SET_NAME_RE.findall(group))
    return recognized


def unknown_command_rejection(source: str) -> bool:
    """Czy dispatcher nadal kończy się jawnym odrzuceniem nieznanej komendy."""
    return UNKNOWN_COMMAND_MARKER in source


def assert_recognizer_is_not_empty(recognized: Iterable[str]) -> None:
    """Zbiór pusty oznacza, że sam rozpoznawacz się zepsuł — to nie jest 'brak komend'."""
    if not set(recognized):
        raise AssertionError(
            "no RPC commands found in the dispatch chain — the recognizer itself broke "
            "(check recognized_rpc_commands regexes against one/modes/rpc_mode.py)"
        )
