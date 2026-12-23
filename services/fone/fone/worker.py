"""SessionWorker — jeden proces `one` na sesję z nadzorem i restartem.

Izolacja cwd (jail)
-------------------
`SessionWorker` uruchamia proces `one` w określonym katalogu ``cwd``, co
stanowi izolację typu *best-effort* — system operacyjny nie wymusza
izolacji plików na poziomie procesu (brak kontenera/sandboksa).
W praktyce realną granicą izolacji jest środowisko konteneryzowane
(np. Docker, chroot, sandbox), a nie sama zmiana ``cwd``.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from enum import Enum
from pathlib import Path
from typing import Any

from fone.metrics import worker_restarts_total
from fone.models import RpcCommand
from fone.protocol_handshake import (
    FONE_OPTIONAL_APPROVAL_COMMANDS,
    FONE_OPTIONAL_GRAPH_COMMANDS,
    FONE_OPTIONAL_POLICY_COMMANDS,
    last_protocol_handshake,
    record_protocol_handshake,
    record_protocol_handshake_disabled,
)
from fone.redact import redact
from fone.rpc_bridge import OneRPCBridge, ProcessDiedError
from fone.sessions import SessionNotFoundError, SessionRegistry
from fone.version_gate import (
    OneVersionError,
    get_version_gate,
    last_version_failure,
    log_version_gate_failure,
)

logger = logging.getLogger(__name__)


# ── Enum ──────────────────────────────────────────────────────────────────


class WorkerState(str, Enum):
    """Stan cykla życia SessionWorker."""

    STOPPED = "stopped"
    STARTING = "starting"
    READY = "ready"
    BUSY = "busy"
    CRASHED = "crashed"
    DEAD = "dead"


# ── Exceptions ────────────────────────────────────────────────────────────


class JobInterruptedError(Exception):
    """Podnoszony gdy zadanie (prompt) zostaje przerwane przez crash procesu.

    Atrybuty:
        session_id: ID sesji, do której należało zadanie.
        job_id: ID zadania (request_id promptu).
        cause: Oryginalny wyjątek (zazwyczaj ProcessDiedError).
    """

    def __init__(self, session_id: str, job_id: str, cause: Exception) -> None:
        self.session_id = session_id
        self.job_id = job_id
        self.cause = cause
        super().__init__(
            f"Job interrupted: session={session_id} job={job_id} cause={cause}"
        )


class WorkerDeadError(Exception):
    """Podnoszony gdy wszystkie próby restartu procesu się nie powiodły.

    Atrybuty:
        session_id: ID sesji, dla której worker stał się martwy.
        attempts: Liczba podjętych prób restartu.
        cause: Ostatni uchwycony powód śmierci procesu (zwykle ``ProcessDiedError``)
            albo ``None``, gdy nadzorca nie zdążył go zapisać.
    """

    def __init__(
        self,
        session_id: str,
        attempts: int,
        cause: Exception | None = None,
    ) -> None:
        self.session_id = session_id
        self.attempts = attempts
        self.cause = cause
        super().__init__(
            f"Worker dead after {attempts} attempts: session={session_id}"
        )

    def stderr_tail(self) -> list[str]:
        """Ostatnie zredagowane linie stderr procesu (pusta lista, gdy brak).

        Most może nie żyć (nadzorca zastąpił go ``None``), więc powód jest
        przekazywany wyjątkiem, a nie referencją do bridge'a. Ogon ma szeroki
        typ (most podaje własny `deque`), więc zwracana jest kopia listy.
        """
        tail = getattr(self.cause, "stderr_tail", None)
        if isinstance(tail, str) or not isinstance(tail, Sequence):
            return []
        return [str(line) for line in tail]

    def primary_cause(self) -> str | None:
        """Najnowsza linia stderr z przyczyny zgonu procesu albo ``None``.

        Bez tej diagnostyki komunikat mówi wyłącznie o liczbie prób restartu, a
        nie o tym, dlaczego proces nie wstał (issue #58).
        """
        getter = getattr(self.cause, "primary_cause", None)
        if callable(getter):
            value = getter()
            return value if isinstance(value, str) else None
        return None


class GraphFeatureUnavailable(Exception):
    """Starszy build ONE nie deklaruje opcjonalnej komendy grafowej."""

    def __init__(self, command: str) -> None:
        self.command = command
        super().__init__(f"feature_unavailable: ONE does not advertise {command}")


class WorkerNotRunningError(Exception):
    """Komenda sterująca wymaga działającego procesu `one`."""

    def __init__(self, session_id: str) -> None:
        super().__init__(f"{session_id}: worker not running")
        self.session_id = session_id


class ControlCommandError(Exception):
    """Komenda sterująca zwróciła błąd protokołu (success=false)."""

    def __init__(self, command: str, message: str | None) -> None:
        super().__init__(f"{command}: {message}")
        self.command = command
        self.message = message


# ── SessionWorker ─────────────────────────────────────────────────────────


class SessionWorker:
    """Jednosesiowy worker — zarządza jednym procesem `one --mode rpc`.

    Parametry:
        session_id: Unikalny identyfikator sesji.
        cwd: Katalog roboczy procesu (jail best-effort).
        one_home_dir: Katalog domowy agenta `one` (ENV ONE_CODING_AGENT_DIR).
        command_timeout: Czas oczekiwania na odpowiedź komendy (sek.).
        accept_timeout: Czas oczekiwania na akceptację promptu (sek.).
        text_fetch_timeout: Czas pobrania tekstu asystenta (sek.).
        rpc_command: Lista poleceń uruchamiających proces RPC
                     (domyślnie ``["one", "--mode", "rpc"]``).
        resume_session_path: Absolutna ścieżka pliku sesji JSONL do wznawiania.
                             Gdy podana, spawn używa ``--session <path>``.
        max_restarts: Maksymalna liczba prób restartu przy crashu.
        restart_base_delay: Bazowe opóźnienie między restartami (sek.).
        restart_max_delay: Maksymalne opóźnienie między restartami (sek.).
        protocol_handshake: Odpytywać `get_protocol_info` przy starcie (T043).
                            ``False`` pomija handshake entirely (werdykt
                            ``disabled``, zero RPC).
        protocol_timeout: Deadline handshake'u w sekundach; ``None`` używa
                          ``accept_timeout``.
    """

    def __init__(
        self,
        session_id: str,
        cwd: Path,
        one_home_dir: Path,
        *,
        command_timeout: float = 120.0,
        accept_timeout: float = 10.0,
        text_fetch_timeout: float = 10.0,
        rpc_command: list[str] | None = None,
        resume_session_path: str | None = None,
        max_restarts: int = 5,
        restart_base_delay: float = 0.5,
        restart_max_delay: float = 8.0,
        protocol_handshake: bool = True,
        protocol_timeout: float | None = None,
    ) -> None:
        self._session_id = session_id
        self._cwd = cwd
        self._one_home_dir = one_home_dir
        self._command_timeout = command_timeout
        self._accept_timeout = accept_timeout
        self._text_fetch_timeout = text_fetch_timeout
        self._rpc_command = rpc_command or ["one", "--mode", "rpc"]
        self._session_path: str | None = resume_session_path
        self._one_session_id: str | None = None
        self._max_restarts = max_restarts
        self._restart_base_delay = restart_base_delay
        self._restart_max_delay = restart_max_delay
        self._protocol_handshake = bool(protocol_handshake)
        self._protocol_timeout = protocol_timeout

        self._state: WorkerState = WorkerState.STOPPED
        self._bridge: OneRPCBridge | None = None
        self._supervise_task: asyncio.Task[None] | None = None
        self._start_event: asyncio.Event = asyncio.Event()
        self._stopping: bool = False
        self._start_lock: asyncio.Lock = asyncio.Lock()
        self._lock: asyncio.Lock = asyncio.Lock()

        # restart_count: próby w BIEŻĄCEJ serii restartów (reset po udanym wyzdrowieniu)
        # total_restarts: kumulatywna liczba udanych restartów
        self._restart_count: int = 0
        self._total_restarts: int = 0
        #: Ostatni uchwycony powód zgonu procesu (diagnostyka dla WorkerDeadError).
        self._death_cause: Exception | None = None
        self._last_used: float | None = None

    # ── Properties ──────────────────────────────────────────────────────

    @property
    def state(self) -> WorkerState:
        """Bieżący stan workera."""
        return self._state

    @property
    def restart_count(self) -> int:
        """Próby w BIEŻĄCEJ serii restartów (reset do 0 po udanym wyzdrowieniu)."""
        return self._restart_count

    @property
    def total_restarts(self) -> int:
        """Kumulatywna liczba udanych restartów."""
        return self._total_restarts

    @property
    def pid(self) -> int | None:
        """PID bieżącego procesu `one` (None jeśli nieaktywny)."""
        if self._bridge and self._bridge._process:
            return self._bridge._process.pid
        return None

    @property
    def bridge(self) -> OneRPCBridge | None:
        """Bieżący most RPC (None jeśli worker jest zatrzymany)."""
        return self._bridge

    @property
    def session_path(self) -> str | None:
        """Ścieżka pliku sesji `one` (JSONL), przechwycona z `get_state`.

        Zwraca ``None`` gdy sesja nie została jeszcze przechwycona lub
        worker został uruchomiony bez ``resume_session_path``.
        """
        return self._session_path

    @property
    def one_session_id(self) -> str | None:
        """ID sesji ``sessionId`` zwrócone przez `get_state` realnego `one`.

        Zwraca ``None`` gdy ID nie zostało jeszcze przechwycone.
        """
        return self._one_session_id

    @property
    def session_id(self) -> str:
        """ID sesji tego workera."""
        return self._session_id

    @property
    def last_used_at(self) -> float | None:
        """Monotoniczny timestamp ostatniej aktywności (float z `time.monotonic()`).

        Zwraca ``None`` przed pierwszym startem workera.
        """
        return self._last_used

    # ── Session info ────────────────────────────────────────────────────

    def _refresh_session_info(self, result: dict[str, Any]) -> None:
        """Przechwyć sessionFile/sessionId z odpowiedzi get_state (best-effort).

        Aktualizuje tylko, gdy odpowiedź jest sukcesem i zawiera sensowne pola.
        """
        if not isinstance(result, dict) or not result.get("success"):
            return
        data = result.get("data")
        if not isinstance(data, dict):
            return
        session_file = data.get("sessionFile")
        if isinstance(session_file, str) and session_file:
            self._session_path = session_file
        session_id = data.get("sessionId")
        if isinstance(session_id, str) and session_id:
            self._one_session_id = session_id

    # ── Lifecycle ───────────────────────────────────────────────────────

    async def start(self) -> None:
        """Uruchom proces `one` i zainicjuj bridge.

        Tworzy katalogi ``cwd`` i ``one_home_dir``, spawnuje nowy
        OneRPCBridge, startuje go i wykonuje ping liveness komendą
        ``get_state`` (timeout: ``accept_timeout``).

        Przy zapisanej ``session_path`` spawn używa ``--session <path>``
        do wznawiania historii po stop/restarcie/crashu.

        Przy porażce pingu: stan CRASHED, nadzorca podejmie próby restartu.
        Metoda NIE rzuca wyjątku przy nieudanej pierwszej próbie.

        Anulowanie w trakcie startu (np. przez ``job_wallclock_max``) nie
        zostawia żywego procesu w stanie STOPPED — inaczej kolejny job
        spawnowałby drugi proces, a stary pozostałby osierocony.

        Brama wersji (``FONE_ONE_VERSION``, ADR-M03): gdy wcześniejsza ocena
        wykazała brak ``one`` albo niezgodną wersję, worker nie spawnuje procesu
        i pozostaje w stanie STOPPED. Brama wyłączona (pusta zmienna) albo
        jeszcze nieoceniona nic nie zmienia — zachowanie identyczne jak przed
        migracją.
        """
        # Resetuj _stopping — pozwala nadzorcy restartować po stop()+start()
        self._stopping = False

        # Brama wersji przed ciałem start(): ocena nie tworzy katalogów, procesu
        # ani zadania nadzoru (nadzorca asertuje istniejący bridge).
        try:
            get_version_gate(self._rpc_command).verify()
        except OneVersionError:
            verdict = last_version_failure()
            if verdict is not None:
                log_version_gate_failure(verdict, scope=self._session_id)
            return

        # Utwórz katalogi (best-effort)
        self._cwd.mkdir(parents=True, exist_ok=True)
        self._one_home_dir.mkdir(parents=True, exist_ok=True)

        try:
            await self._spawn_and_ping()
            self._state = WorkerState.READY
            self._start_event.set()
            self._touch()
        except asyncio.CancelledError:
            # Proces zdążył wystartować — bridge jest żywy i przyjmie
            # kolejny ping. Oznacz READY, żeby nie spawnować duplikatu.
            if self._bridge is not None and self._bridge._running:
                self._state = WorkerState.READY
                self._start_event.set()
                self._touch()
            raise
        except Exception as exc:
            self._record_death_cause(exc)
            # Cleanup częściowo wystartowanego bridge'a (best-effort)
            # — NIE usuwaj referencji: nadzorca potrzebuje exit_event
            if self._bridge is not None:
                try:
                    await self._bridge.stop()
                except Exception as exc:
                    logger.debug(
                        "%s: cleanup po nieudanym starcie: %s",
                        self._session_id,
                        exc,
                    )
            self._state = WorkerState.CRASHED
        finally:
            # Nadzorca zawsze uruchamiany — obsługuje restarty
            if (
                self._supervise_task is None
                or self._supervise_task.done()
            ):
                self._supervise_task = asyncio.create_task(
                    self._supervise()
                )

    async def _spawn_and_ping(self) -> None:
        """Spawnuj nowy OneRPCBridge, start i ping liveness.

        Tworzy nowy Most, uruchamia proces i weryfikuje dostępność
        komendą ``get_state`` z limitem ``accept_timeout``.

        Przy zapisanej ``session_path`` dodaje ``--session <path>``
        do komendy startowej (wznawianie historii).

        Podnosi wyjątek przy porażce — NIE zmienia stanu workera
        (nadzorca potrzebuje ``exit_event`` z starego bridge).
        """
        cmd = list(self._rpc_command)
        if self._session_path and "--session" not in cmd:
            if not Path(self._session_path).exists():
                logger.warning(
                    "%s: plik sesji do wznowienia nie istnieje: %s",
                    self._session_id,
                    self._session_path,
                )
            cmd += ["--session", self._session_path]
        self._bridge = OneRPCBridge(
            cwd=self._cwd,
            env={"ONE_CODING_AGENT_DIR": str(self._one_home_dir)},
            log_tag=self._session_id,
            command_timeout=self._command_timeout,
            accept_timeout=self._accept_timeout,
            text_fetch_timeout=self._text_fetch_timeout,
            rpc_command=cmd,
        )
        await self._bridge.start()
        await asyncio.wait_for(
            self._ping(timeout=self._accept_timeout),
            timeout=self._accept_timeout,
        )
        # Handshake protokołu (T043) dopiero po pingu liveness: most odpowiada,
        # więc odpowiedź ma sens, a jej brak nie może uniemożliwić startu.
        # `send_command` limituje tylko odpowiedź (czeka na future), a zapis do
        # stdin dzieje się przed tym limitem — stąd zewnętrzny `wait_for`
        # (review T043): handshake nie może przedłużyć startu ponad akceptowany
        # budżet, nawet gdy proces `one` zamilkł na stdin.
        await self._query_protocol_info_guarded()

    def _record_death_cause(self, exc: BaseException | None) -> None:
        """Zapamiętaj najnowszy powód zgonu procesu (diagnostyka dla DEAD).

        Priorytet ma obiekt, który niesie ogon stderr procesu: wyjątek z pingu
        (`ProcessDiedError`) albo `bridge.death_error`. Sam `WorkerDeadError`
        powstaje później, gdy nadzorca już zdążył ustawic `self._bridge = None`,
        więc powód musi być przekazany wyjątkiem, a nie referencją do mosta.
        """
        bridge_cause = getattr(self._bridge, "death_error", None)
        if exc is not None and getattr(exc, "stderr_tail", None):
            self._death_cause = exc
        elif bridge_cause is not None:
            self._death_cause = bridge_cause
        elif exc is not None:
            self._death_cause = exc

    def _dead_error(self) -> WorkerDeadError:
        """Zbuduj `WorkerDeadError` z najnowszym uchwyconym powodem zgonu."""
        return WorkerDeadError(
            self._session_id, self._restart_count, cause=self._death_cause
        )

    async def ensure_ready(self, timeout: float = 30.0) -> None:
        """Zapewnij, że worker jest gotowy (READY).

        STOPPED → start() → kontynuuj do kroku 3 (start mógł się nie udać).
        READY   → jeśli bridge._running → return; inaczej CRASHED → czekaj.
        DEAD    → WorkerDeadError.
        CRASHED/STARTING → odpytuje stan do timeoutu (pętla pollingowa 10 ms).
        """
        if self._state == WorkerState.READY:
            if self._bridge is not None and self._bridge._running:
                # Weryfikacja liveness: _running może być nieświeże tuż po
                # śmierci procesu (reader nie przetworzył jeszcze EOF).
                try:
                    await asyncio.wait_for(
                        self._ping(timeout=self._accept_timeout),
                        timeout=self._accept_timeout,
                    )
                    return
                except Exception as exc:
                    self._record_death_cause(exc)
                    logger.debug(
                        "%s: ping liveness nieudany w ensure_ready: %s",
                        self._session_id,
                        exc,
                    )
            # Most nie odpowiada → ustaw CRASHED i czekaj na nadzorcę
            self._state = WorkerState.CRASHED

        if self._state == WorkerState.STOPPED:
            async with self._start_lock:
                if self._state == WorkerState.STOPPED:
                    await self.start()
            # NIE wracaj od razu — start mógł się nie udać, kontynuuj

        if self._state == WorkerState.DEAD:
            raise self._dead_error()

        # CRASHED / STARTING → czekaj na przywrócenie gotowości.
        # Pętla pollingowa (10 ms) zamiast eventu: odporna na nieświeże
        # sygnały _start_event i lost-wakeup przy równoległych wołaniach.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._state == WorkerState.DEAD:
                raise self._dead_error()
            if (
                self._state == WorkerState.READY
                and self._bridge is not None
                and self._bridge._running
            ):
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.01, remaining))

        # Po wyczerpaniu czasu — końcowa weryfikacja
        if self._state == WorkerState.DEAD:
            raise self._dead_error()
        if (
            self._state == WorkerState.READY
            and self._bridge is not None
            and self._bridge._running
        ):
            return
        if (
            self._state == WorkerState.CRASHED
            and self._bridge is not None
            and self._bridge._running
        ):
            self._state = WorkerState.READY
            return
        raise TimeoutError(
            f"Timeout waiting for {self._session_id} to become READY"
        )

    async def ensure_control_ready(self, timeout: float = 30.0) -> None:
        """Zapewnij, że worker przyjmie komendę sterującą (READY lub BUSY).

        W przeciwieństwie do ``ensure_ready`` nie czeka na zakończenie
        aktywnej tury — ``BUSY`` jest poprawnym stanem dla steer/follow_up/
        abort. STOPPED startuje pod ``_start_lock`` (bez podwójnego spawnu),
        CRASHED/STARTING czeka na nadzorcę, DEAD zgłasza ``WorkerDeadError``.

        Raises:
            WorkerDeadError: Worker wyczerpał próby restartu.
            TimeoutError: Stan nie osiągnął READY/BUSY w podanym czasie.
        """
        if self._state in (WorkerState.READY, WorkerState.BUSY):
            return

        if self._state == WorkerState.STOPPED:
            async with self._start_lock:
                if self._state == WorkerState.STOPPED:
                    await self.start()

        if self._state in (WorkerState.READY, WorkerState.BUSY):
            return
        if self._state == WorkerState.DEAD:
            raise self._dead_error()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self._state in (WorkerState.READY, WorkerState.BUSY):
                return
            if self._state == WorkerState.DEAD:
                raise self._dead_error()
            await asyncio.sleep(0.01)
        raise TimeoutError(
            f"Timeout waiting for {self._session_id} to accept control commands"
        )

    # ── Prompt execution ────────────────────────────────────────────────

    async def run_prompt(
        self,
        request_id: str,
        message: str,
        attachments: list[str] | None = None,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_ready: Callable[[SessionWorker], None] | None = None,
    ) -> dict[str, Any]:
        """Wyślij prompt do workera i czekaj na wynik.

        Używa jednolitego locka workera do szeregowania komend.

        Args:
            on_event: Opcjonalny callback wywoływany synchronicznie dla
                każdego eventu sesji (przed zakończeniem tury). Służy do
                przyrostowego zapisu transkryptu.
            on_ready: Opcjonalny callback wywoływany po ``ensure_ready()``,
                zanim prompt trafi do procesu. Pozwala zapisać
                ``session_path`` jeszcze przed długą turą (recovery).
        """
        async with self._lock:
            await self.ensure_ready()

            if on_ready is not None:
                on_ready(self)

            self._state = WorkerState.BUSY
            try:
                assert self._bridge is not None
                result = await self._bridge.run_prompt(
                    request_id, message, attachments, on_event=on_event
                )
                return result
            except ProcessDiedError as exc:
                # Process zginął → JobInterruptedError
                raise JobInterruptedError(
                    self._session_id, request_id, cause=exc
                )
            finally:
                self._touch()
                # Wróć do READY, jeśli nie DEAD/CRASHED
                if self._state not in (
                    WorkerState.DEAD,
                    WorkerState.CRASHED,
                ):
                    self._state = WorkerState.READY

    # ── Raw command / state ─────────────────────────────────────────────

    async def send_command(self, command: RpcCommand) -> dict[str, Any]:
        """Wyślij surową komendę RPC przez bridge."""
        async with self._lock:
            await self.ensure_ready()
            assert self._bridge is not None
            result = await self._bridge.send_command(command)
            self._touch()
            return result

    # ── Task DAG / execution tree (opcjonalne capabilities, T021) ───────

    def supports_command(self, command: str) -> bool:
        """Czy ostatni handshake zgłosił opcjonalną komendę (graf lub polityka)."""
        verdict = last_protocol_handshake()
        if verdict.state == "disabled":
            # Handshake wyłączony: nie znamy capabilities, więc pozwalamy ONE
            # jawnie odpowiedzieć (albo odrzucić komendę) zamiast blokować.
            return True
        optional = (FONE_OPTIONAL_GRAPH_COMMANDS | FONE_OPTIONAL_POLICY_COMMANDS
                    | FONE_OPTIONAL_APPROVAL_COMMANDS)
        if command not in optional:
            return False
        return command in verdict.advertised_commands

    def supports_graph_command(self, command: str) -> bool:
        """Czy ostatni handshake zgłosił opcjonalną komendę grafową."""
        verdict = last_protocol_handshake()
        if verdict.state == "disabled":
            return True
        if command not in FONE_OPTIONAL_GRAPH_COMMANDS:
            return False
        return command in verdict.advertised_commands

    async def _graph_command(self, command: str, *, bypass_lock: bool = False,
                             **fields: Any) -> dict[str, Any]:
        """Wyślij komendę grafową; jawny błąd bez capability.

        ``feature_unavailable`` jest kontrolowanym wyjątkiem domenowym, nie
        cichym fallbackiem. Nie wykonuje RPC, gdy starszy ONE nie zgłosił
        komendy w capabilities.

        Domyślnie komenda przechodzi przez worker lock (spójna kolejność z
        promptem, np. snapshoty po zakończeniu joba). ``bypass_lock=True``
        (używane przez ``cancel_task``) wysyła ją bezpośrednio przez bridge,
        gdy trwa aktywny prompt — inaczej anulowanie taska czekałoby na koniec
        tury, którą ma przerwać.
        """
        if not self.supports_command(command):
            raise GraphFeatureUnavailable(command)
        cmd = RpcCommand(
            id=f"{self._session_id}:{command}:{uuid.uuid4().hex[:8]}",
            type=command,
            **fields,
        )
        if (bypass_lock and self._state == WorkerState.BUSY
                and self._bridge is not None and self._bridge._running):
            try:
                result = await self._bridge.send_command(cmd)
            except RuntimeError as exc:
                raise WorkerNotRunningError(self._session_id) from exc
            self._touch()
        else:
            result = await self.send_command(cmd)
        if not result.get("success"):
            raise ControlCommandError(command, result.get("error"))
        data = result.get("data")
        return data if isinstance(data, dict) else {"available": False}

    async def get_task_graph(self, graph_id: str | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if graph_id:
            fields["graphId"] = graph_id
        return await self._graph_command("get_task_graph", **fields)

    async def get_task_graph_page(self, graph_id: str | None = None, offset: int = 0,
                                  limit: int = 20, revision: int | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {"offset": offset, "limit": limit}
        if graph_id:
            fields["graphId"] = graph_id
        if revision is not None:
            fields["revision"] = revision
        return await self._graph_command("get_task_graph_page", **fields)

    async def cancel_task(self, graph_id: str, task_id: str) -> dict[str, Any]:
        return await self._graph_command(
            "cancel_task", bypass_lock=True, graphId=graph_id, taskId=task_id
        )

    async def resume_task(self, graph_id: str, task_id: str,
                          resume_id: str | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {"graphId": graph_id, "taskId": task_id}
        if resume_id:
            fields["resumeId"] = resume_id
        return await self._graph_command("resume_task", bypass_lock=True, **fields)

    async def run_history_page(self, run_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        return await self._graph_command("run_history_page", runId=run_id, offset=offset, limit=limit)

    async def run_tree_page(self, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        return await self._graph_command("run_tree_page", offset=offset, limit=limit)

    async def get_subagent_policy(self) -> dict[str, Any]:
        # Read-only and needed while a prompt runs: bypass the worker lock,
        # like approval state and policy updates.
        return await self._graph_command("get_subagent_policy", bypass_lock=True)

    async def set_subagent_policy(self, enabled: bool, *, scope: str = "global") -> dict[str, Any]:
        fields: dict[str, Any] = {"enabled": bool(enabled)}
        if scope != "global":
            fields["scope"] = scope
        return await self._graph_command("set_subagent_policy", bypass_lock=True, **fields)

    async def get_pending_parent_inputs(self) -> dict[str, Any]:
        return await self._graph_command("get_pending_parent_inputs", bypass_lock=True)

    async def answer_parent_input(self, request_id: str, answer: str = "", *,
                                  cancelled: bool = False,
                                  resolution: str = "answered") -> dict[str, Any]:
        fields: dict[str, Any] = {"requestId": request_id}
        if answer:
            fields["answer"] = answer
        if cancelled:
            fields["cancelled"] = True
        if resolution != "answered":
            fields["resolution"] = resolution
        # Like cancel_task, answering must reach ONE during an active prompt.
        return await self._graph_command(
            "answer_parent_input", bypass_lock=True, **fields
        )

    async def get_pending_approvals(self) -> dict[str, Any]:
        return await self._graph_command("get_pending_approvals", bypass_lock=True)

    async def resolve_approval(self, approval_id: str, approved: bool,
                               reason: str, epoch: int) -> dict[str, Any]:
        return await self._graph_command(
            "approval_resolve", bypass_lock=True,
            approvalId=approval_id, approved=bool(approved), reason=reason, epoch=epoch,
        )

    async def get_state(self) -> dict[str, Any]:
        """Zwróć stan workera jako słownik."""
        async with self._lock:
            await self.ensure_ready()
            assert self._bridge is not None
            cmd = RpcCommand(
                id=f"{self._session_id}:state", type="get_state"
            )
            result = await self._bridge.send_command(cmd)
            self._refresh_session_info(result)
            self._touch()
            return result

    # ── Sterowanie sesją (control passthrough) ──────────────────────────

    @staticmethod
    def _validate_control_text(command: str, message: Any) -> str:
        """Waliduj message sterujący: tylko niepusty tekst."""
        if not isinstance(message, str):
            raise TypeError(f"{command}: message musi być stringiem")
        if not message.strip():
            raise ValueError(f"{command}: message nie może być pusty")
        return message

    async def _send_control(self, command: str, message: str) -> dict[str, Any]:
        """Wyślij komendę sterującą z tekstem (bez worker-lock).

        Świadomie omija `_lock`: run_prompt trzyma go przez cały job, a
        sterowanie ma sens w trakcie. Zapis serializuje bridge `_write_line`.
        """
        bridge = self._bridge
        if bridge is None or not bridge._running:
            raise WorkerNotRunningError(self._session_id)
        cmd = RpcCommand(
            id=f"{self._session_id}:{command}:{uuid.uuid4().hex[:8]}",
            type=command,
            message=message,
        )
        try:
            result = await bridge.send_command(cmd)
        except RuntimeError as exc:
            # Wyścig z stop(): _running zmieniło się między guard a send.
            raise WorkerNotRunningError(self._session_id) from exc
        self._touch()
        if not result.get("success"):
            raise ControlCommandError(command, result.get("error"))
        return result

    async def abort(self) -> dict[str, Any]:
        """Przerwij bieżący job (bez worker-lock — musi działać w trakcie)."""
        bridge = self._bridge
        if bridge is None or not bridge._running:
            raise WorkerNotRunningError(self._session_id)
        try:
            result = await bridge.send_abort(
                f"{self._session_id}:abort:{uuid.uuid4().hex[:8]}"
            )
        except RuntimeError as exc:
            # Wyścig z stop(): _running zmieniło się między guard a send.
            raise WorkerNotRunningError(self._session_id) from exc
        self._touch()
        if not result.get("success"):
            raise ControlCommandError("abort", result.get("error"))
        return result

    def abort_nowait(self) -> None:
        """Wyślij abort bez czekania na odpowiedź (best-effort, nie rzuca).

        Używane w ścieżkach timeoutów, w których proces mógł zamilknąć —
        czekanie na potwierdzenie tylko opóźniłoby zwolnienie locka.
        """
        bridge = self._bridge
        if bridge is None:
            return
        bridge.send_abort_nowait(
            f"{self._session_id}:abort:{uuid.uuid4().hex[:8]}"
        )

    async def steer(self, message: str) -> dict[str, Any]:
        """Zakolejkuj komunikat sterujący (dostarczany w bieżącej turze).

        Text-only (bez załączników) — spójne z API; odrzucenie załączników
        jako 422 nastąpi w Fazie 3.
        """
        text = self._validate_control_text("steer", message)
        return await self._send_control("steer", text)

    async def follow_up(self, message: str) -> dict[str, Any]:
        """Zakolejkuj follow-up (dostarczany po bieżącej turze). Text-only."""
        text = self._validate_control_text("follow_up", message)
        return await self._send_control("follow_up", text)

    async def get_messages(self) -> list[dict[str, Any]]:
        """Zwróć pełną listę wiadomości sesji (`get_messages`)."""
        result = await self.send_command(
            RpcCommand(id=f"{self._session_id}:messages", type="get_messages")
        )
        if not result.get("success"):
            raise ControlCommandError("get_messages", result.get("error"))
        data = result.get("data")
        messages = (data or {}).get("messages") if isinstance(data, dict) else None
        return messages if isinstance(messages, list) else []

    async def get_pending_questions(self) -> list[Any]:
        """Zwróć pytania oczekujące na odpowiedź (`get_pending_questions`)."""
        result = await self.send_command(
            RpcCommand(
                id=f"{self._session_id}:questions",
                type="get_pending_questions",
            )
        )
        if not result.get("success"):
            raise ControlCommandError("get_pending_questions", result.get("error"))
        data = result.get("data")
        questions = (data or {}).get("questions") if isinstance(data, dict) else None
        return questions if isinstance(questions, list) else []

    async def _ping(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Wewnętrzny ping liveness — wysyła get_state przez bridge.

        Bez locka i bez ensure_ready. Przechwytuje sessionFile/sessionId
        z odpowiedzi i aktualizuje stan workera. Startup i weryfikacja
        gotowości przekazują ``accept_timeout``.
        """
        assert self._bridge is not None
        cmd = RpcCommand(id=f"{self._session_id}:ping", type="get_state")
        result = await self._bridge.send_command(cmd, timeout=timeout)
        self._refresh_session_info(result)
        return result

    async def _query_protocol_info_guarded(self) -> None:
        """Handshake z twardym limitem czasu i z obsługą wyłączenia (T043).

        ``protocol_handshake=false`` pomija odpytywanie entirely — meldowany jest
        werdykt ``disabled`` bez żadnego RPC. Pozostałe ścieżki mają deadline
        ``protocol_timeout`` (domyślnie ``accept_timeout``).
        """
        if not self._protocol_handshake:
            record_protocol_handshake_disabled()
            return
        timeout = self._protocol_timeout or self._accept_timeout
        try:
            await asyncio.wait_for(self._query_protocol_info(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            record_protocol_handshake(
                {"success": False, "error": f"handshake deadline {timeout}s exceeded"}
            )
            logger.warning(
                "%s: handshake protokołu nie zmieścił się w %ss (worker NOT blocked): %s",
                self._session_id,
                timeout,
                exc.__class__.__name__,
            )

    def _clear_pending_handshake(self, command_id: str) -> None:
        """Pozbądź się future'a handshake'u z kolejki korelacji mostu.

        `send_command` sprząta własny future przy wewnętrznym timeoutie, ale
        zewnętrzny deadline (`wait_for`) anuluje tylko oczekiwanie — bez tego
        future zostałby osierocony, a `one` odpowiedziałby na komendę, której
        nikt już nie odbiera (review T043). Duck-typing: podstawki testowe
        nie mają `_pending` i nie mogą się o niego potknąć.
        """
        pending = getattr(self._bridge, "_pending", None)
        if isinstance(pending, dict):
            pending.pop(command_id, None)

    async def _query_protocol_info(self) -> None:
        """Best-effort handshake protokołu (T043) — loguje i raportuje, nie blokuje.

        ``get_protocol_info`` jest addytywne (ONE odpowiada na nie nie znaną
        komendą jak na każdą inną), więc każdy wynik jest akceptowalny:
        ``success=false`` i brak ``data`` są oceniane przez
        ``fone/protocol_handshake.py`` i meldowane w logu, ``/status`` oraz
        ``/metrics``. Niedopasowanie protokołu NIE podnosi wyjątku i NIE zmienia
        stanu workera: nie zastępuje bramy wersji (ADR-M03).

        Wyjątek: śmierć procesu. ``ProcessDiedError`` jest propagowany, żeby
        ``start()``/nadzorca poszli ścieżką cleanupu (CRASHED + ``bridge.stop()``)
        zamiast oznaczyć READY na właśnie umarłym moście (review T043).
        """
        bridge = self._bridge
        if bridge is None:
            return
        cmd = RpcCommand(id=f"{self._session_id}:protocol", type="get_protocol_info")
        try:
            try:
                result = await bridge.send_command(
                    cmd, timeout=self._protocol_timeout or self._accept_timeout
                )
            finally:
                self._clear_pending_handshake(cmd.id)
        except asyncio.CancelledError:
            raise
        except ProcessDiedError as exc:
            record_protocol_handshake(
                {"success": False, "error": f"{exc.__class__.__name__}: {exc}"}
            )
            raise
        except Exception as exc:
            record_protocol_handshake(
                {"success": False, "error": f"{exc.__class__.__name__}: {exc}"}
            )
            return
        record_protocol_handshake(result)

    # ── Stop ────────────────────────────────────────────────────────────

    async def stop(self) -> None:
        """Zatrzymaj workera: anuluj nadzorcę, stopuj bridge, stan STOPPED."""
        self._stopping = True

        if self._supervise_task and not self._supervise_task.done():
            self._supervise_task.cancel()
            try:
                await self._supervise_task
            except asyncio.CancelledError:
                pass

        if self._bridge:
            await self._bridge.stop()

        self._state = WorkerState.STOPPED
        self._bridge = None

    async def evict_if_idle(self, idle_timeout: float) -> bool:
        """Zatrzymaj workera, jeśli jest bezczynny >= ``idle_timeout``.

        Zakłada _lock: check+stop są atomowe względem równoległych
        komend (run_prompt trzyma lock przez cały przebieg), więc metoda
        nie przerwie aktywnego joba ani nie wyścignie się z ensure_ready.

        Returns:
            True, gdy worker został zatrzymany; False w przeciwnym razie.
        """
        async with self._lock:
            if self._state != WorkerState.READY:
                return False
            if self._last_used is None:
                return False
            if time.monotonic() - self._last_used < idle_timeout:
                return False
            await self.stop()
            return True

    # ── Internal: lock ──────────────────────────────────────────────────

    def _touch(self) -> None:
        """Aktualizuj monotoniczny timestamp ostatniej aktywności."""
        self._last_used = time.monotonic()

    # ── Supervisor ──────────────────────────────────────────────────────

    async def _supervise(self) -> None:
        """Nadzorca procesu: czeka na exit_event i podejmuje restarty.

        Pętla:
        1. Czekaj na bridge.exit_event (proces umarł lub został stopnięty).
        2. Jeśli _stopping → return (nie restartuj przy graceful shutdown).
        3. Stan = CRASHED.
        4. Pętla attempt=1..max_restarts:
           a. Ekspansyjne opóźnienie (backoff).
           b. _spawn_and_ping().
           c. Sukces → READY, restart_count=0, total_restarts+=1,
              wróć do kroku 1.
           d. Porażka → self._bridge = None, dalej w pętli.
        5. Po wyczerpaniu → DEAD (restart_count == max_restarts).
        """
        assert self._bridge is not None

        while True:
            # Czekaj na śmierć procesu
            await self._bridge.exit_event.wait()

            # Resetuj event (na wypadek restartu z nowym bridge'em)
            self._bridge.exit_event.clear()

            # Resetuj _start_event, żeby ensure_ready() nie zwrócił
            # od razu przy starcie (event mógł być ustawiony przy
            # oryginalnym start()).
            self._start_event.clear()

            # Jeśli zatrzymujemy — nie restartuj
            if self._stopping:
                return

            # Proces zginął → CRASHED
            self._state = WorkerState.CRASHED
            # Powód zgonu z mosta (z ogonem stderr) — zanim nadzorca go rzuci.
            self._record_death_cause(None)

            # Próby restartu
            for attempt in range(1, self._max_restarts + 1):
                self._restart_count = attempt

                # Exponential backoff
                delay = min(
                    self._restart_base_delay * (2 ** (attempt - 1)),
                    self._restart_max_delay,
                )
                logger.info(
                    "%s: crash detected, restart attempt %d/%d "
                    "(backoff %.2fs)",
                    self._session_id,
                    attempt,
                    self._max_restarts,
                    delay,
                )
                await asyncio.sleep(delay)

                # Próba restartu — _spawn_and_ping
                try:
                    await self._spawn_and_ping()

                    # Sukces → READY
                    self._state = WorkerState.READY
                    self._restart_count = 0
                    self._total_restarts += 1
                    worker_restarts_total.inc()
                    self._start_event.set()
                    self._touch()

                    logger.info(
                        "%s: restarted successfully "
                        "(total_restarts=%d)",
                        self._session_id,
                        self._total_restarts,
                    )
                    # Wróć do czekania na exit_event
                    break

                except Exception as exc:
                    # Powód tej próby (ping lub śmierć procesu) zanim nadzorca utraci most.
                    self._record_death_cause(exc)
                    # Cleanup nieudanej próby restartu — zatrzymaj bridge
                    # (mogły powstać reader/stderr taski), NIE usuwaj
                    # referencji przed stop()
                    if self._bridge is not None:
                        try:
                            await self._bridge.stop()
                        except Exception as cleanup_exc:
                            logger.debug(
                                "%s: cleanup nieudanej próby restartu: %s",
                                self._session_id,
                                cleanup_exc,
                            )
                    self._bridge = None
                    logger.warning(
                        "%s: restart attempt %d failed: %s",
                        self._session_id,
                        attempt,
                        redact(exc),
                    )
                    # Dalej w pętli — następna próba

            else:
                # Wyczerpane wszystkie próby → DEAD
                self._state = WorkerState.DEAD
                self._restart_count = self._max_restarts
                self._start_event.set()
                # Log z realną przyczyną, nie tylko z liczbą prób: bez tego
                # operator widzi tylko komunikat o restartach (issue #58).
                cause = self._dead_error().primary_cause()
                logger.warning(
                    "%s: all %d restart attempts exhausted → DEAD%s",
                    self._session_id,
                    self._max_restarts,
                    f" (last process stderr: {cause})" if cause else "",
                )

                # Zakończ pętlę nadzorcy — worker jest martwy, bridge=None
                return


# ── IdleEvictor ────────────────────────────────────────────────────────────


class IdleEvictor:
    """Zatrzymuje workery bezczynne dłużej niż ``idle_timeout``.

    Args:
        workers_provider: Zwraca bieżącą sekwencję workerów do skanowania.
        registry: Opcjonalny rejestr sesji — wpis przejdzie w EVICTED
            z zapisanym ``session_path``.
        idle_timeout: Próg bezczynności w sekundach (default 900 = 15 min).
        interval: Odstęp między skanami w pętli ``run()`` (sekundy).
    """

    def __init__(
        self,
        workers_provider: Callable[[], Sequence[SessionWorker]],
        *,
        registry: SessionRegistry | None = None,
        idle_timeout: float = 900.0,
        interval: float = 30.0,
    ) -> None:
        self._workers_provider = workers_provider
        self._registry = registry
        self._idle_timeout = idle_timeout
        self._interval = interval
        self._task: asyncio.Task[None] | None = None

    @property
    def task(self) -> asyncio.Task[None] | None:
        """Task pętli ``run()`` lub None."""
        return self._task

    async def scan_once(self) -> list[str]:
        """Jeden przebieg skanowania. Zwraca ID sesji, które zostały evictowane.

        Evictuje atomowo przez evict_if_idle (lock) — check+stop są
        atomowe względem równoległych komend (run_prompt trzyma lock).
        Po stop(): sync rejestru (stan EVICTED + session_path), o ile wpis
        istnieje.
        """
        evicted: list[str] = []
        for worker in self._workers_provider():
            session_path = worker.session_path
            if not await worker.evict_if_idle(self._idle_timeout):
                continue
            if self._registry is not None:
                try:
                    self._registry.evict(worker.session_id, session_path)
                except SessionNotFoundError:
                    logger.debug(
                        "%s: brak wpisu w rejestrze — pomijam sync",
                        worker.session_id,
                    )
            logger.info(
                "%s: evicted po przekroczeniu idle_timeout", worker.session_id
            )
            evicted.append(worker.session_id)
        return evicted

    async def run(self) -> None:
        """Pętla skanowania co ``interval`` sekund (anulowalna)."""
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("IdleEvictor: błąd podczas skanu")

    def start(self) -> None:
        """Uruchom pętlę ``run()`` jako task (bez-op, jeśli już działa)."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        """Zatrzymaj pętlę i poczekaj na zakończenie taska."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
