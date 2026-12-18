"""Handshake protokołu RPC ONE (T043) — ocena, logowanie i raportowanie.

ONE udostępnia addytywną komendę ``get_protocol_info`` (T043), która zgłasza
``protocolVersion``, ``minProtocolVersion``, ``maxProtocolVersion``,
``oneVersion`` oraz ``capabilities`` (komendy rozpoznawane przez dany build).
Ten moduł ocenia taką odpowiedź i zapamiętuje werdykt dla loga, ``/status`` i
``/metrics``.

Polityka (decyzja użytkownika dla T043, dopełnienie ADR-M03/T042):

* werdykt **nigdy nie blokuje workera** — nawet ``unsupported`` ani ``mismatch``
  nie zmieniają stanu procesu ani decyzji o spawnie,
* brama wersji ``--version`` (``fone/version_gate.py``) pozostaje bez zmian i
  wciąż decyduje o starcie workera,
* brak odpowiedzi, timeout i nieznana komenda to ``unsupported``: FONE działa
  dalej z klientem ONE, który nie zna handshake'u — dokładnie tak, jak działał
  przed T043,
* ``protocolVersion`` dotyczy ramki JSON-lines, a nie wydania aplikacji:
  ``oneVersion`` jest raportowane osobno i nigdy nie jest porównywane z
  wersją protokołu.

Oczekiwana wersja protokołu FONE jest tu jedynym źródłem prawdy dla strony
FONE; test ``tests/test_rpc_contract.py::test_fone_supported_protocol_version_matches_one_source``
pilnuje, żeby obie strony monorepo nie rozjechały się bez świadomej decyzji.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

from fone.redact import redact

logger = logging.getLogger(__name__)

#: Wersja protokołu RPC, którą FONE mówi (oczekiwanie wobec strony ONE).
#: Zmienia się wyłącznie przy niekompatybilnej zmianie ramki lub zbioru komend.
FONE_SUPPORTED_PROTOCOL_VERSION = 1

#: Komendy, których FONE realnie wysyła (katalog T005) i których obecności
#: wymaga od strony ONE, żeby werdykt był ``ok``.
FONE_REQUIRED_COMMANDS: frozenset[str] = frozenset(
    {
        "prompt",
        "wait_for_idle",
        "get_last_assistant_text",
        "get_state",
        "get_messages",
        "get_pending_questions",
        "steer",
        "follow_up",
        "abort",
    }
)

#: Stan werdyktu raportowany w ``/status`` i w ``fone_one_protocol_state``.
STATE_UNKNOWN = "unknown"
STATE_OK = "ok"
STATE_MISMATCH = "mismatch"
STATE_UNSUPPORTED = "unsupported"

#: Ile razy FONE loguje ten sam niedopasowany werdykt. Powtórki restartów
#: workera nie mogą zalać loga, ale jednorazowy alert musi być słyszalny.
_LOG_REPEAT_LIMIT = 3

#: Odpowiedzi RPC bez `data` albo z `data` innym niż obiekt.
_NO_DATA = "no response data"
_BAD_DATA = "response data is not an object"


@dataclass(frozen=True)
class ProtocolHandshakeVerdict:
    """Wynik jednej oceny odpowiedzi `get_protocol_info`."""

    state: str
    error: str | None = None
    one_protocol_version: int | None = None
    min_protocol_version: int | None = None
    max_protocol_version: int | None = None
    one_version: str | None = None
    capability_count: int | None = None
    missing_commands: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """DTO dla ``/status``: bez pełnej listy capabilities i bez surowych ramek."""
        return {
            "state": self.state,
            "foneProtocolVersion": FONE_SUPPORTED_PROTOCOL_VERSION,
            "oneProtocolVersion": self.one_protocol_version,
            "minProtocolVersion": self.min_protocol_version,
            "maxProtocolVersion": self.max_protocol_version,
            "oneVersion": self.one_version,
            "capabilityCount": self.capability_count,
            "missingCommands": list(self.missing_commands),
            "error": redact(self.error) if self.error else None,
        }


#: Werdykt, gdy handshake jeszcze nie biegł (albo most nie zapytał).
UNKNOWN_VERDICT = ProtocolHandshakeVerdict(state=STATE_UNKNOWN)

_lock = threading.Lock()
#: Ostatni zapamiętany werdykt per proces FONE (brama wersji ma analogiczny
#: `_LAST_FAILURE`; tutaj nie ma żadnego subprocessu do ponawiania).
_last_verdict: ProtocolHandshakeVerdict = UNKNOWN_VERDICT
#: Licznicy stanów w ramach życia procesu (restart procesu zeruje licznik).
_state_counts: dict[str, int] = {
    STATE_OK: 0,
    STATE_MISMATCH: 0,
    STATE_UNSUPPORTED: 0,
    STATE_UNKNOWN: 0,
}
#: Ile razy dany niedopasowany werdykt został zalogowany (anty-spam restartów).
_logged: dict[tuple[Any, ...], int] = {}


def _coerce_int(value: Any) -> int | None:
    """Zwróć int z wartości JSON, odrzucając bool i wartości nieprzyzwoite."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _capability_set(data: dict[str, Any]) -> tuple[set[str] | None, str | None]:
    """Zwróć zbiór capabilities albo powód, dla którego nie da się go użyć."""
    capabilities = data.get("capabilities")
    if capabilities is None:
        return None, "response has no capabilities field"
    if not isinstance(capabilities, list) or not all(
        isinstance(item, str) and item for item in capabilities
    ):
        return None, "capabilities is not a list of non-empty strings"
    return set(capabilities), None


def evaluate_protocol_info(result: Any) -> ProtocolHandshakeVerdict:
    """Oceń ramkę odpowiedzi `get_protocol_info` (bez blokowania czegokolwiek).

    Akceptuje pełną ramkę RPC (``{"success": ..., "data": ...}``) albo już
    rozwinięty `data`. Porażka protokołu (``success=false`` — tak starszy ONE
    odpowiada na nieznaną komendę) jest werdyktem ``unsupported``, nie błędem.
    """
    if not isinstance(result, dict):
        return ProtocolHandshakeVerdict(state=STATE_UNSUPPORTED, error=_NO_DATA)

    if result.get("success") is False:
        error = result.get("error")
        return ProtocolHandshakeVerdict(
            state=STATE_UNSUPPORTED,
            error=str(error) if error else "one rejected get_protocol_info",
        )

    data = result.get("data")
    if data is None:
        data = result
    if not isinstance(data, dict):
        return ProtocolHandshakeVerdict(state=STATE_UNSUPPORTED, error=_BAD_DATA)

    version = _coerce_int(data.get("protocolVersion"))
    if version is None:
        return ProtocolHandshakeVerdict(
            state=STATE_MISMATCH, error="response has no integer protocolVersion"
        )
    low = _coerce_int(data.get("minProtocolVersion"))
    high = _coerce_int(data.get("maxProtocolVersion"))

    capabilities, capability_error = _capability_set(data)
    if capabilities is None:
        return ProtocolHandshakeVerdict(
            state=STATE_MISMATCH,
            one_protocol_version=version,
            min_protocol_version=low,
            max_protocol_version=high,
            error=capability_error,
        )

    one_version = data.get("oneVersion")
    if not isinstance(one_version, str) or not one_version:
        # `oneVersion` jest informacyjne: jego brak nie zmienia ramki, ale
        # zgłaszamy to jako niedopasowanie, żeby monitoring nie milczał.
        one_version = None

    if FONE_SUPPORTED_PROTOCOL_VERSION < (low if low is not None else version) or (
        high is not None and FONE_SUPPORTED_PROTOCOL_VERSION > high
    ):
        return ProtocolHandshakeVerdict(
            state=STATE_MISMATCH,
            error=(
                f"one speaks protocol {low}..{high}, FONE speaks "
                f"{FONE_SUPPORTED_PROTOCOL_VERSION}"
            ),
            one_protocol_version=version,
            min_protocol_version=low,
            max_protocol_version=high,
            one_version=one_version,
            capability_count=len(capabilities),
        )

    missing = tuple(sorted(FONE_REQUIRED_COMMANDS - capabilities))
    if "get_protocol_info" not in capabilities:
        missing = missing + ("get_protocol_info",)
    if missing:
        return ProtocolHandshakeVerdict(
            state=STATE_MISMATCH,
            error=(
                "one does not advertise required commands: " + ", ".join(missing)
            ),
            one_protocol_version=version,
            min_protocol_version=low,
            max_protocol_version=high,
            one_version=one_version,
            capability_count=len(capabilities),
            missing_commands=missing,
        )

    return ProtocolHandshakeVerdict(
        state=STATE_OK,
        one_protocol_version=version,
        min_protocol_version=low,
        max_protocol_version=high,
        one_version=one_version,
        capability_count=len(capabilities),
    )


def record_protocol_handshake(result: Any) -> ProtocolHandshakeVerdict:
    """Oceń odpowiedź, zapamiętaj werdykt i zaloguj go (best-effort).

    Zwraca werdykt; wywołujący (worker) nie może go użyć do blokady — to
    celowa granica kontraktu T043.
    """
    verdict = evaluate_protocol_info(result)
    with _lock:
        global _last_verdict
        _last_verdict = verdict
        _state_counts[verdict.state] = _state_counts.get(verdict.state, 0) + 1
        key = (verdict.state, verdict.error, verdict.one_protocol_version)
        seen = _logged.get(key, 0)
        should_log = seen < _LOG_REPEAT_LIMIT
        if should_log:
            _logged[key] = seen + 1
    if should_log:
        if verdict.state == STATE_OK:
            logger.info(
                "rpc protocol handshake ok: one protocol %s (range %s..%s), "
                "%d capabilities, one version %s",
                verdict.one_protocol_version,
                verdict.min_protocol_version
                if verdict.min_protocol_version is not None
                else verdict.one_protocol_version,
                verdict.max_protocol_version
                if verdict.max_protocol_version is not None
                else verdict.one_protocol_version,
                verdict.capability_count,
                verdict.one_version or "unreported",
            )
        elif verdict.state == STATE_MISMATCH:
            logger.warning(
                "rpc protocol handshake mismatch (worker NOT blocked): %s",
                redact(verdict.error or "unknown protocol mismatch"),
            )
        else:
            logger.warning(
                "rpc protocol handshake unavailable (worker NOT blocked, one "
                "build may predate get_protocol_info): %s",
                redact(verdict.error or "no usable response"),
            )
    return verdict


def last_protocol_handshake() -> ProtocolHandshakeVerdict:
    """Ostatni zapamiętany werdykt bez żadnego RPC (dla /status i /metrics)."""
    return _last_verdict


def protocol_handshake_status() -> dict[str, Any]:
    """Stan handshake'u do /status: wyłącznie z zapamiętanego werdyktu."""
    return _last_verdict.as_dict()


def protocol_handshake_metric_lines() -> list[str]:
    """Próbki Prometheusa dla handshake'u (poza OpenAPI, jak reszta /metrics).

    Stałe FONE są etykietami jednej próbki ``fone_protocol_handshake_info``;
    ``fone_one_protocol_state`` melduje stan strony ONE, a licznik sumuje
    oceny w ramach życia procesu. ``unknown`` jest raportowane wyłącznie w
    gauge stanu — osobna próbka informacyjna istnieje tylko gdy handshake
    realnie biegł.
    """
    verdict = _last_verdict
    lines = [
        "# HELP fone_protocol_handshake_info Wersja protokołu RPC deklarowana przez fone.",
        "# TYPE fone_protocol_handshake_info gauge",
        f'fone_protocol_handshake_info{{fone_protocol_version="{FONE_SUPPORTED_PROTOCOL_VERSION}"}} 1',
        "# HELP fone_one_protocol_state Stan handshake'u protokołu strony one: ok|mismatch|unsupported|unknown.",
        "# TYPE fone_one_protocol_state gauge",
        f'fone_one_protocol_state{{state="{verdict.state}"}} 1',
        "# HELP fone_protocol_handshake_total Liczba ocen odpowiedzi get_protocol_info.",
        "# TYPE fone_protocol_handshake_total counter",
    ]
    for state in (STATE_OK, STATE_MISMATCH, STATE_UNSUPPORTED, STATE_UNKNOWN):
        lines.append(f'fone_protocol_handshake_total{{state="{state}"}} {_state_counts.get(state, 0)}')
    if verdict.state != STATE_UNKNOWN:
        lines.extend(
            [
                "# HELP fone_one_protocol_version Wersja protokołu RPC zgłoszona przez one.",
                "# TYPE fone_one_protocol_version gauge",
                f'fone_one_protocol_version {verdict.one_protocol_version or 0}',
            ]
        )
    return lines


def reset_protocol_handshake() -> None:
    """Porzuć zapamiętany werdykt i liczniki (testy / zmiana konfiguracji)."""
    global _last_verdict
    with _lock:
        _last_verdict = UNKNOWN_VERDICT
        for state in _state_counts:
            _state_counts[state] = 0
        _logged.clear()
