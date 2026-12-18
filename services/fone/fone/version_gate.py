"""Startowa brama wersji procesu `one` (T042, ADR-M03).

FONE uruchamia ONE jako osobny proces (``one --mode rpc``) znaleziony na ``$PATH``.
Protokół RPC nie ma handshake'u wersji (brak ``protocolVersion`` w
``one/modes/rpc_mode.py``), więc FONE weryfikuje zgodność addytywnie — zanim
uruchomi workera:

1. ``<ten sam executable co spawn> --version`` jest uruchamiany w krótkim,
   limitowanym czasowo subprocessie,
2. wersja jest porównywana z oczekiwaną (``FONE_ONE_VERSION``),
3. przy niezgodności worker **nie** spawnuje procesu, log zawiera jeden czytelny,
   zredagowany komunikat, a ``/ready`` melduje ``process_pool: false``.

Żadna zmiana protokołu RPC ani publicznych odpowiedzi ``/v1/*`` nie jest tu
potrzebna. Gdy ``FONE_ONE_VERSION`` jest puste, brama jest wyłączona, żaden
dodatkowy subprocess nie powstaje, a zachowanie jest identyczne jak przed migracją.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fone.redact import redact

logger = logging.getLogger(__name__)

#: Nazwa zmiennej środowiskowej z oczekiwaną wersją procesu `one`.
ENV_ONE_VERSION = "FONE_ONE_VERSION"

#: Domyślna komenda spawnu processu `one` (bez weryfikacji wersji).
DEFAULT_RPC_COMMAND: tuple[str, ...] = ("one", "--mode", "rpc")

#: Limit czasu probe `--version` w sekundach.
VERSION_PROBE_TIMEOUT = 10.0

_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
_VERSION_IN_TEXT = re.compile(r"\b(\d+\.\d+\.\d+)\b")


class OneVersionError(ValueError):
    """Wersja `one` jest niedostępna albo spoza oczekiwanego zakresu.

    Wyjątek jest celowo prosty: trafia do loga jako jedna linia i do ``reasons``
    endpointu /ready, bez tracebacku z głębi aplikacji.
    """


def parse_expected_version(raw: str | None) -> str | None:
    """Zwróć oczekiwaną wersję albo ``None``, gdy brama jest wyłączona.

    ``None`` i pusty string oznaczają brak bramy (kompatybilność w przód).
    Wartość niepełna (nie ``x.y.z``) jest odrzucana — milcząca brama z literówką
    w konfiguracji byłaby gorsza niż jawny błąd.

    Raises:
        OneVersionError: ``raw`` nie jest pełnym ``x.y.z``.
    """
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if not _SEMVER.match(value):
        raise OneVersionError(
            f"expected one version {value!r} is not a full x.y.z version "
            "(set FONE_ONE_VERSION to e.g. 0.1.178, or leave it empty to disable the gate)"
        )
    return value


def extract_version(text: str | None) -> str | None:
    """Wyciągnij pierwszą wersję ``x.y.z`` z tekstu CLI.

    Wyciągany jest wyłącznie wzorzec wersji, nigdy surowy tekst CLI — output
    narzędzia trzeciego nie trafia do logów ani odpowiedzi API.
    """
    match = _VERSION_IN_TEXT.search(text or "")
    return match.group(1) if match else None


def version_command_for(rpc_command: Sequence[str] | None) -> list[str]:
    """Komenda probe wersji dla danej komendy spawnu.

    Używa TEJ SAMEJ pozycji executables co spawn procesu RPC, więc testy z
    podstawionym CLI sprawdzają realną ścieżkę, a produkcyjnie jest to po prostu
    ``one --version``. Argumenty RPC (``--mode rpc``, ``--session <path>``) nie
    wchodzą do probe.

    Wyjątek: spawn przez interpreter Pythona (``python fake_one.py --scenario happy``).
    ``python --version`` zgłasza wersję interpretera, nie agenta, więc probe pyta
    ten sam interpreter + ten sam skrypt z ``--version``. Bez tego rozróżnienia
    brama porównywałaby wersję Pythona z wersją `one-agent` i blokowałaby start.
    """
    cmd = list(rpc_command) if rpc_command else list(DEFAULT_RPC_COMMAND)
    executable = cmd[0] or DEFAULT_RPC_COMMAND[0]
    if len(cmd) >= 2 and _is_python_launcher(executable) and cmd[1].endswith(".py"):
        return [cmd[0], cmd[1], "--version"]
    return [executable, "--version"]


def _is_python_launcher(executable: str) -> bool:
    """Czy pozycja executables to interpreter Pythona (a nie binarka `one`)."""
    name = Path(executable).name.lower()
    return name in {"python", "python3"} or executable == sys.executable


def probe_one_version(
    command: Sequence[str] | None = None,
    *,
    timeout: float = VERSION_PROBE_TIMEOUT,
) -> str | None:
    """Uruchom ``<one> --version`` i zwróć wersję, albo ``None`` gdy CLI brak.

    Nie podnosi wyjątku przy braku pliku, błędnym exit code ani przekroczeniu
    czasu: rozróżnienie "brak `one`" od "zła wersja" jest częścią komunikatu.
    """
    cmd = list(command) if command is not None else version_command_for(None)
    if shutil.which(cmd[0]) is None:
        return None
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return extract_version(f"{proc.stdout}\n{proc.stderr}")


@dataclass(frozen=True)
class VersionGateVerdict:
    """Wynik jednej oceny bramy wersji."""

    enabled: bool
    expected: str | None
    actual: str | None
    error: str | None
    checked: bool = True

    @property
    def ok(self) -> bool:
        return self.error is None

    def as_dict(self) -> dict[str, Any]:
        """DTO do /status i /ready: bez ścieżek i bez surowych wartości z env."""
        return {
            "enabled": self.enabled,
            "expected": self.expected,
            "actual": self.actual,
            "ok": self.ok,
            "checked": self.checked,
            "error": redact(self.error) if self.error else None,
        }


#: Werdykt bramy wyłączonej (bez probe, bez subprocessu).
DISABLED_VERDICT = VersionGateVerdict(
    enabled=False, expected=None, actual=None, error=None, checked=False
)


class OneVersionGate:
    """Brama wersji z jednym memoizowanym probe na (wersja oczekiwana, executable).

    Workerów jest wielu (po jednym na sesję), a probe jest subprocessem, więc
    ocena jest memoizowana i współdzielona. Nieudany werdykt pozostaje
    zapamiętany: worker nie spawnuje procesu, a /ready zgłasza tę samą przyczynę.
    """

    def __init__(
        self,
        expected: str | None,
        *,
        rpc_command: Sequence[str] | None = None,
        timeout: float = VERSION_PROBE_TIMEOUT,
    ) -> None:
        self.expected = expected
        self.rpc_command = list(rpc_command) if rpc_command else list(DEFAULT_RPC_COMMAND)
        self.timeout = timeout
        #: Zapamiętany werdykt; ``None`` dopóki ocena nie biegła.
        self._verdict: VersionGateVerdict | None = None

    @property
    def version_command(self) -> list[str]:
        """Komenda faktycznie użyta do probe wersji."""
        return version_command_for(self.rpc_command)

    def verify(self) -> VersionGateVerdict:
        """Zwróć (memoizowany) werdykt bramy.

        Raises:
            OneVersionError: brama włączona i wersja niedostępna albo niezgodna.
        """
        if self.expected is None:
            return DISABLED_VERDICT

        verdict = self._verdict
        if verdict is not None:
            if verdict.error is not None:
                raise OneVersionError(verdict.error)
            return verdict

        actual = probe_one_version(self.version_command, timeout=self.timeout)
        probe = " ".join(self.version_command)
        if actual is None:
            error = (
                f"cannot verify the `one` process version: `{probe}` is unavailable "
                f"(expected {self.expected}); install one-agent from this repository "
                "or set FONE_ONE_VERSION to '' to disable the version gate"
            )
        elif actual != self.expected:
            error = (
                f"one version mismatch: the process reports {actual}, FONE expects "
                f"{self.expected}. Align FONE_ONE_VERSION with the one-agent version "
                "built from this commit (see services/fone/Dockerfile and "
                "tests/test_one_version.py)."
            )
        else:
            error = None

        verdict = VersionGateVerdict(
            enabled=True, expected=self.expected, actual=actual, error=error
        )
        self._verdict = verdict
        if error is not None:
            global _LAST_FAILURE
            _LAST_FAILURE = verdict
            raise OneVersionError(error)
        return verdict

    @property
    def verdict(self) -> VersionGateVerdict | None:
        """Zapamiętany werdykt (``None`` gdy ocena jeszcze nie biegła)."""
        return self._verdict

    def blocked_verdict(self) -> VersionGateVerdict | None:
        """Werdykt blokujący start workera albo ``None``, gdy brama nie blokuje.

        NIE uruchamia probe — korzysta wyłącznie z zapamiętanej oceny. Brama
        włączona, ale jeszcze nie oceniona (żaden worker nie startował), nie blokuje.
        """
        verdict = self._verdict
        if verdict is not None and verdict.error is not None:
            return verdict
        return None


#: Bramy per (wersja oczekiwana, executable spawnu).
_GATES: dict[tuple[str | None, str], OneVersionGate] = {}

#: Ostatni zapamiętany nieudany werdykt (dla /ready bez ponownego probe).
_LAST_FAILURE: VersionGateVerdict | None = None


def expected_version_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    """Oczekiwana wersja z ``FONE_ONE_VERSION`` (``None`` = brama wyłączona).

    Niepoprawny format podnosi ``OneVersionError`` — wywołujący zamienia go na
    błąd startu aplikacji.
    """
    env = os.environ if environ is None else environ
    return parse_expected_version(env.get(ENV_ONE_VERSION, ""))


def get_version_gate(
    rpc_command: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = VERSION_PROBE_TIMEOUT,
) -> OneVersionGate:
    """Brama dla bieżącej wartości ``FONE_ONE_VERSION`` i komendy spawnu.

    Inna oczekiwana wersja albo inny executable spawnu buduje nową bramę;
    identyczna para współdzieli memoizowany werdykt (jeden probe na proces FONE).
    """
    expected = expected_version_from_env(environ)
    cmd = list(rpc_command) if rpc_command else list(DEFAULT_RPC_COMMAND)
    key = (expected, cmd[0])
    gate = _GATES.get(key)
    if gate is None:
        gate = OneVersionGate(expected, rpc_command=cmd, timeout=timeout)
        _GATES[key] = gate
    return gate


def last_version_failure() -> VersionGateVerdict | None:
    """Ostatni nieudany werdykt bez uruchamiania probe (dla /ready i /status)."""
    return _LAST_FAILURE


def version_gate_status(
    rpc_command: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Stan bramy do /status: bez subprocessu, bez ścieżek, zredagowany."""
    gate = get_version_gate(rpc_command, environ=environ)
    verdict = gate.verdict
    if verdict is not None:
        return verdict.as_dict()
    return VersionGateVerdict(
        enabled=gate.expected is not None,
        expected=gate.expected,
        actual=None,
        error=None,
        checked=False,
    ).as_dict()


def reset_version_gate() -> None:
    """Porzuć bramy i zapamiętane werdykty (testy / zmiana konfiguracji)."""
    global _LAST_FAILURE
    _GATES.clear()
    _LAST_FAILURE = None


def log_version_gate_failure(verdict: VersionGateVerdict, *, scope: str = "worker") -> None:
    """Zaloguj odmowę startu jako jeden czytelny, zredagowany komunikat."""
    logger.error(
        "%s not started — one version gate: %s",
        scope,
        redact(verdict.error or "unknown version gate failure"),
    )
