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
   wciąż decyduje o starcie workera; kolejność startu workera to
   brama wersji → spawn → ping liveness (`get_state`) → handshake,
* brak odpowiedzi, timeout i nieznana komenda to ``unsupported``: FONE działa
  dalej z klientem ONE, który nie zna handshake'u — dokładnie tak, jak działał
  przed T043,
* ``protocolVersion`` dotyczy ramki JSON-lines, a nie wydania aplikacji:
  ``oneVersion`` jest raportowane osobno i nigdy nie jest porównywane z
  wersją protokołu,
* ``protocol_handshake=false`` (``FONE_PROTOCOL_HANDSHAKE``) wyłącza odpytywanie:
  werdykt ``disabled`` jest meldowany bez żadnego RPC, a ``not_queried`` to stan
  przed pierwszym odpytaniem (np. legacy most RPC, który nigdy nie pyta),
* ``_last_verdict`` opisuje **ostatniego ocenionego workera** (stan procesowy),
  a ``fone_protocol_handshake_total{state=...}`` sumuje wszystkie oceny w życiu
  procesu — ``mismatch`` pozostaje widoczny w licznikach nawet wtedy, gdy
  ostatni worker był ``ok``. ``fone_protocol_handshake_age_seconds`` melduje, jak
  świeży jest zapamiętany werdykt.

Oczekiwana wersja protokołu FONE jest tu jedynym źródłem prawdy dla strony
FONE; test
``tests/test_protocol_handshake.py::test_fone_supported_protocol_version_matches_one_source``
pilnuje, żeby obie strony monorepo nie rozjechały się bez świadomej decyzji.

Zbiór stanów (``HANDSHAKE_STATES``) i nazw próbek (``HANDSHAKE_METRIC_NAMES``)
jest kontraktem dokumentacji: ``docs/RPC_USAGE.md`` i oba CHANGELOG-i muszą
wymieniać dokładnie te nazwy — pilnują tego
``test_documented_handshake_states_match_the_module`` oraz
``test_documented_metric_names_match_the_module`` (review T043).
"""

from __future__ import annotations

import logging
import threading
import time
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

#: Opcjonalne komendy grafu (Task DAG / execution tree). Brak tych capabilities
#: nie jest błędem: starsze buildy ONE nadal obsługują standardowe endpointy,
#: a endpointy grafowe zwracają jawny status ``feature_unavailable``.
FONE_OPTIONAL_GRAPH_COMMANDS: frozenset[str] = frozenset(
    {
        "get_task_graph",
        "get_task_graph_page",
        "cancel_task",
        "resume_task",
        "run_tree_page",
        "run_history_page",
    }
)

#: Opcjonalne komendy polityki subagentów i mediacji pytań (sekcja 19).
#: FONE jest tylko adapterem: nie ma własnej kopii polityki ani kolejki pytań.
FONE_OPTIONAL_POLICY_COMMANDS: frozenset[str] = frozenset(
    {
        "get_subagent_policy",
        "set_subagent_policy",
        "get_pending_parent_inputs",
        "answer_parent_input",
    }
)

#: Opcjonalne komendy approval (istnieją w protokole RPC, ale starsze ONE może
#: ich nie deklarować; FONE nie może wtedy udawać, że kolejka jest pusta).
FONE_OPTIONAL_APPROVAL_COMMANDS: frozenset[str] = frozenset(
    {
        "get_pending_approvals",
        "approval_resolve",
    }
)

#: Stan werdyktu raportowany w ``/status`` i w ``fone_one_protocol_state``.
#: ``not_queried`` = handshake jeszcze nie biegł, ``disabled`` = odpytywanie
#: wyłączone konfiguracją. Pełny zbiór jest opisany w ``docs/RPC_USAGE.md``.
STATE_NOT_QUERIED = "not_queried"
STATE_DISABLED = "disabled"
STATE_OK = "ok"
STATE_MISMATCH = "mismatch"
STATE_UNSUPPORTED = "unsupported"

#: Pełny zbiór stanów meldowanych w ``/status.protocol`` i w etykietach metryk.
HANDSHAKE_STATES: tuple[str, ...] = (
    STATE_OK,
    STATE_MISMATCH,
    STATE_UNSUPPORTED,
    STATE_NOT_QUERIED,
    STATE_DISABLED,
)

#: Próbki Prometheusa meldowane przez ``protocol_handshake_metric_lines()``.
#: Muszą się zgadzać z listą w ``docs/RPC_USAGE.md`` i w obu CHANGELOG-ach.
HANDSHAKE_METRIC_NAMES: tuple[str, ...] = (
    "fone_protocol_handshake_info",
    "fone_one_protocol_state",
    "fone_protocol_handshake_total",
    "fone_one_protocol_version",
    "fone_protocol_handshake_age_seconds",
)

#: Ile razy FONE loguje ten sam niedopasowany werdykt. Powtórki restartów
#: workera nie mogą zalać loga, ale jednorazowy alert musi być słyszalny.
_LOG_REPEAT_LIMIT = 3

#: Ile różnych komunikatów niedopasowania FONE pamięta. Klucz zawiera treść z
#: procesu `one`, więc bez limitu słownik rósłby bez góry (review T043).
_LOGGED_KEY_LIMIT = 64

#: Treść błędu z procesu `one` jest zgłoszeniowa: skracamy ją przed logiem,
#: DTO ``/status`` i kluczem antyspamowym (wzorzec: ``fone/rpc_bridge.py``).
_MAX_ERROR_CHARS = 200

#: Werdykt meldowany, gdy odpytywanie jest wyłączone konfiguracją (bez RPC).
DISABLED_ERROR = "handshake disabled by configuration (protocol_handshake=false)"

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
    graph_capabilities: tuple[str, ...] = ()
    graph_available: bool | None = None
    policy_capabilities: tuple[str, ...] = ()
    policy_available: bool | None = None
    approval_capabilities: tuple[str, ...] = ()
    approval_available: bool | None = None
    #: Pełny zbiór capabilities ostatniej odpowiedzi (tylko w pamięci procesu;
    #: nigdy nie trafia do DTO ``/status``). Pozwala workerowi sprawdzić dowolną
    #: opcjonalną komendę bez zgadywania z listy grafowej.
    advertised_commands: tuple[str, ...] = ()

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
            "graphAvailable": (
                self.graph_available if self.graph_available is not None
                else (bool(self.graph_capabilities) if self.state == STATE_OK else None)
            ),
            "policyAvailable": (
                self.policy_available if self.policy_available is not None
                else (bool(self.policy_capabilities) if self.state == STATE_OK else None)
            ),
            "approvalAvailable": (
                self.approval_available if self.approval_available is not None
                else (bool(self.approval_capabilities) if self.state == STATE_OK else None)
            ),
            "error": redact(self.error)[:_MAX_ERROR_CHARS] if self.error else None,
        }


#: Werdykt, gdy handshake jeszcze nie biegł (albo most nigdy nie zapytał).
NOT_QUERIED_VERDICT = ProtocolHandshakeVerdict(state=STATE_NOT_QUERIED)

_lock = threading.Lock()
#: Ostatni zapamiętany werdykt per proces FONE (brama wersji ma analogiczny
#: `_LAST_FAILURE`; tutaj nie ma żadnego subprocessu do ponawiania).
_last_verdict: ProtocolHandshakeVerdict = NOT_QUERIED_VERDICT
#: Mono token czasu ostatniej oceny (``None`` = nigdy nie odpytano).
_last_recorded_mono: float | None = None
#: Licznicy stanów w ramach życia procesu (restart procesu zeruje licznik).
_state_counts: dict[str, int] = {state: 0 for state in HANDSHAKE_STATES}
#: Ile razy FONE logował dany niedopasowany werdykt (anty-spam restartów).
_logged: dict[tuple[Any, ...], int] = {}


def _coerce_int(value: Any) -> int | None:
    """Zwróć int z wartości JSON, odrzucając bool i wartości nieprzyzwoite."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _clip(text: str) -> str:
    """Zskróć treść pochodzącą z procesu `one` do rozsądnej długości."""
    return text[:_MAX_ERROR_CHARS]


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
    """Oceń odpowiedź `get_protocol_info` (bez blokowania czegokolwiek).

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
            error=_clip(str(error)) if error else "one rejected get_protocol_info",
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

    # Zakres bez min/max degeneruje do samej `protocolVersion`: build zgłaszający
    # obcą wersję bez pól zakresu NIE może dostać werdyktu `ok` (review T043).
    graph_caps = tuple(sorted(capabilities & FONE_OPTIONAL_GRAPH_COMMANDS))
    policy_caps = tuple(sorted(capabilities & FONE_OPTIONAL_POLICY_COMMANDS))
    approval_caps = tuple(sorted(capabilities & FONE_OPTIONAL_APPROVAL_COMMANDS))
    one_low = low if low is not None else version
    one_high = high if high is not None else version
    if not (one_low <= FONE_SUPPORTED_PROTOCOL_VERSION <= one_high):
        return ProtocolHandshakeVerdict(
            state=STATE_MISMATCH,
            error=(
                f"one speaks protocol {one_low}..{one_high}, FONE speaks "
                f"{FONE_SUPPORTED_PROTOCOL_VERSION}"
            ),
            one_protocol_version=version,
            min_protocol_version=low,
            max_protocol_version=high,
            one_version=one_version,
            capability_count=len(capabilities),
            graph_capabilities=graph_caps,
            policy_capabilities=policy_caps,
            approval_capabilities=approval_caps,
            advertised_commands=tuple(sorted(capabilities)),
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
            graph_capabilities=graph_caps,
            policy_capabilities=policy_caps,
            approval_capabilities=approval_caps,
            advertised_commands=tuple(sorted(capabilities)),
        )

    return ProtocolHandshakeVerdict(
        state=STATE_OK,
        one_protocol_version=version,
        min_protocol_version=low,
        max_protocol_version=high,
        one_version=one_version,
        capability_count=len(capabilities),
        graph_capabilities=graph_caps,
        policy_capabilities=policy_caps,
        approval_capabilities=approval_caps,
        advertised_commands=tuple(sorted(capabilities)),
    )


def _record_verdict(verdict: ProtocolHandshakeVerdict) -> bool:
    """Zapamiętaj werdykt i zdecyduj, czy należy go zalogować (pod `_lock`)."""
    with _lock:
        global _last_verdict, _last_recorded_mono
        _last_verdict = verdict
        _last_recorded_mono = time.monotonic()
        _state_counts[verdict.state] = _state_counts.get(verdict.state, 0) + 1
        key = (verdict.state, _clip(verdict.error or ""), verdict.one_protocol_version)
        seen = _logged.get(key, 0)
        should_log = seen < _LOG_REPEAT_LIMIT
        if should_log:
            _logged[key] = seen + 1
        if len(_logged) > _LOGGED_KEY_LIMIT:
            # Klucz zawiera treść z procesu `one`: bez góry rósłby bez końca.
            # Usuwanie w kolejności FIFO zachowuje limity dla najnowszych werdyktów
            # (czyszczenie słownika zerowałoby anty-spam przy każdym przekroczeniu).
            for stale_key in list(_logged)[: len(_logged) - _LOGGED_KEY_LIMIT]:
                _logged.pop(stale_key, None)
    return should_log


def record_protocol_handshake(result: Any) -> ProtocolHandshakeVerdict:
    """Oceń odpowiedź, zapamiętaj werdykt i zaloguj go (best-effort).

    Zwraca werdykt; wywołujący (worker) nie może go użyć do blokady — to
    celowa granica kontraktu T043.
    """
    verdict = evaluate_protocol_info(result)
    should_log = _record_verdict(verdict)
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
                redact(verdict.error or "unknown protocol mismatch")[:_MAX_ERROR_CHARS],
            )
        else:
            logger.warning(
                "rpc protocol handshake unavailable (worker NOT blocked, one "
                "build may predate get_protocol_info): %s",
                redact(verdict.error or "no usable response")[:_MAX_ERROR_CHARS],
            )
    return verdict


def record_protocol_handshake_disabled() -> ProtocolHandshakeVerdict:
    """Zamelduj werdykt ``disabled`` bez żadnego RPC (odpytywanie wyłączone).

    FONE nadal działa: konfiguracja wyłącznie pomija handshake, nic więcej.
    """
    verdict = ProtocolHandshakeVerdict(state=STATE_DISABLED, error=DISABLED_ERROR)
    should_log = _record_verdict(verdict)
    if should_log:
        logger.info(
            "rpc protocol handshake disabled by configuration (no get_protocol_info "
            "query, worker NOT blocked)"
        )
    return verdict


def last_protocol_handshake() -> ProtocolHandshakeVerdict:
    """Ostatni zapamiętany werdykt bez żadnego RPC (dla /status i /metrics)."""
    return _last_verdict


def optional_policy_capabilities() -> tuple[str, ...]:
    """Zwróć opcjonalne komendy polityki/mediacji z ostatniego handshake'u."""
    return _last_verdict.policy_capabilities


def optional_graph_capabilities() -> tuple[str, ...]:
    """Zwróć opcjonalne komendy grafowe zadeklarowane przez ostatni handshake."""
    return _last_verdict.graph_capabilities


def advertised_capabilities() -> tuple[str, ...]:
    """Zwróć wszystkie komendy zadeklarowane w ostatnim ``get_protocol_info``."""
    return _last_verdict.advertised_commands


def protocol_handshake_age_seconds() -> float | None:
    """Wiek zapamiętanego werdyktu w sekundach albo ``None`` gdy nie biegł."""
    recorded = _last_recorded_mono
    if recorded is None:
        return None
    return max(0.0, time.monotonic() - recorded)


def protocol_handshake_status() -> dict[str, Any]:
    """Stan handshake'u do /status: wyłącznie z zapamiętanego werdyktu."""
    return _last_verdict.as_dict()


def protocol_handshake_metric_lines() -> list[str]:
    """Próbki Prometheusa dla handshake'u (poza OpenAPI, jak reszta /metrics).

    Stałe FONE są etykietami próbki ``fone_protocol_handshake_info``;
    ``fone_one_protocol_state`` melduje stan strony ONE (ostatniej oceny), a
    ``fone_protocol_handshake_total`` sumuje wszystkie oceny w życiu procesu,
    więc niedopasowanie nie znika po udanym resecie workera.
    ``fone_one_protocol_version`` i ``fone_protocol_handshake_age_seconds``
    istnieją tylko wtedy, gdy handshake realnie biegł.
    """
    verdict = _last_verdict
    lines = [
        "# HELP fone_protocol_handshake_info Wersja protokołu RPC deklarowana przez fone.",
        "# TYPE fone_protocol_handshake_info gauge",
        f'fone_protocol_handshake_info{{fone_protocol_version="{FONE_SUPPORTED_PROTOCOL_VERSION}"}} 1',
        "# HELP fone_one_protocol_state Stan handshake'u protokołu strony one: ok|mismatch|unsupported|not_queried|disabled.",
        "# TYPE fone_one_protocol_state gauge",
        f'fone_one_protocol_state{{state="{verdict.state}"}} 1',
        "# HELP fone_protocol_handshake_total Liczba ocen odpowiedzi get_protocol_info (życie procesu).",
        "# TYPE fone_protocol_handshake_total counter",
    ]
    for state in HANDSHAKE_STATES:
        lines.append(f'fone_protocol_handshake_total{{state="{state}"}} {_state_counts.get(state, 0)}')
    if verdict.one_protocol_version is not None:
        lines.extend(
            [
                "# HELP fone_one_protocol_version Wersja protokołu RPC zgłoszona przez one.",
                "# TYPE fone_one_protocol_version gauge",
                f"fone_one_protocol_version {verdict.one_protocol_version}",
            ]
        )
    age = protocol_handshake_age_seconds()
    if age is not None:
        lines.extend(
            [
                "# HELP fone_protocol_handshake_age_seconds Czas od ostatniej oceny get_protocol_info.",
                "# TYPE fone_protocol_handshake_age_seconds gauge",
                f"fone_protocol_handshake_age_seconds {round(age, 3)}",
            ]
        )
    return lines


def reset_protocol_handshake() -> None:
    """Porzuć zapamiętany werdykt, liczniki i ślad czasu (testy / zmiana konfiguracji)."""
    global _last_verdict, _last_recorded_mono
    with _lock:
        _last_verdict = NOT_QUERIED_VERDICT
        _last_recorded_mono = None
        for state in _state_counts:
            _state_counts[state] = 0
        _logged.clear()
