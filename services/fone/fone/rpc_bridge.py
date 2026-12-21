"""RPC Bridge — most między FastAPI a `one --mode rpc` przez stdio."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from pathlib import Path
from typing import Any

from .metrics import rpc_responses_total, rpc_unparseable_total
from .models import PromptErrorEvent, RpcCommand, RpcResponse, SessionEvent, parse_rpc_line
from .redact import redact, redact_exception, redact_rpc_line

logger = logging.getLogger(__name__)


#: Ile ostatnich linii stderr procesu `one` most zachowuje dla diagnostyki
#: (awaria #58: operator widział tylko `Worker dead after N attempts`, a realna
#: przyczyna leżała wyłącznie w logu `DEBUG`).
STDERR_TAIL_LINES = 20

#: Limit długości jednej zachowanej linii — stderr bywa tracebackiem.
STDERR_TAIL_CHARS = 300


class ProcessDiedError(Exception):
    """Wyjątek podnoszony gdy proces `one --mode rpc` umiera."""

    def __init__(
        self,
        exit_code: int | None = None,
        stderr_tail: Sequence[str] | None = None,
    ) -> None:
        self.exit_code = exit_code
        #: Ostatnie zredagowane linie stderr procesu (najnowsza na końcu).
        #: Most podaje swój bufor, więc jest to widok uzupełniany na bieżąco:
        #: stderr czytany jest równolegle ze śmiercią procesu. Diagnostyka dla
        #: logu i komunikatu błędu, nie dane do parsowania.
        self.stderr_tail: Sequence[str] = stderr_tail if stderr_tail is not None else ()
        super().__init__(f"one process died (exit_code={exit_code})")

    def primary_cause(self) -> str | None:
        """Najnowsza zachowana linia stderr albo ``None``, gdy nic nie zapisano."""
        for line in reversed(self.stderr_tail):
            if line.strip():
                return line
        return None


def _consume_exception(fut: asyncio.Future) -> None:
    """Pochłoń nieodchwycony exception z future, żeby uniknąć „exception was never retrieved"."""
    if not fut.cancelled():
        fut.exception()


class TaskQueue:
    """Kolejka zadań z ograniczoną liczbą jednoczesnych zadań."""

    def __init__(self, max_concurrent: int = 1):
        self.max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker())
        logger.info("Task queue started (max_concurrent=%s)", self.max_concurrent)

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        logger.info("Task queue stopped.")

    async def enqueue(self, coro_func, *args, **kwargs) -> Any:
        """Zadaj zadanie do wykonania przez kolejkę.

        Zwraca wynik coroutine. Żądania są kolejowane FIFO,
        jeśli wszystkie sloty są zajęte, wywołanie czeka.
        """
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        await self._queue.put((coro_func, args, kwargs, future))
        return await future

    async def acquire_slot(self) -> None:
        """Zajmij slot w kolejce (bez dodawania do kolejki)."""
        await self._semaphore.acquire()

    def release_slot(self) -> None:
        """Zwolnij slot."""
        self._semaphore.release()

    async def _worker(self) -> None:
        while self._running:
            try:
                coro_func, args, kwargs, future = await asyncio.wait_for(
                    self._queue.get(), timeout=1.0
                )
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            try:
                await self._semaphore.acquire()
                try:
                    result = await coro_func(*args, **kwargs)
                    if not future.done():
                        future.set_result(result)
                except Exception as exc:
                    if not future.done():
                        future.set_exception(exc)
                finally:
                    self._semaphore.release()
            except asyncio.CancelledError:
                if not future.done():
                    future.cancel()
                break

    def queue_size(self) -> int:
        return self._queue.qsize()

    def active_count(self) -> int:
        return self.max_concurrent - self._semaphore._value


class OneRPCBridge:
    """Zarządza procesem `one --mode rpc` i komunikacją JSON-lines."""

    def __init__(
        self,
        command_timeout: float = 120.0,
        max_concurrent_tasks: int = 1,
        accept_timeout: float = 10.0,
        text_fetch_timeout: float = 10.0,
        rpc_command: list[str] | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        log_tag: str | None = None,
    ) -> None:
        self.command_timeout = command_timeout
        self.accept_timeout = accept_timeout
        self.text_fetch_timeout = text_fetch_timeout
        self._rpc_command = rpc_command or ["one", "--mode", "rpc"]
        self.cwd = cwd
        self.env = env
        self.log_tag = log_tag
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._prompt_waiters: dict[str, asyncio.Future] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._events: deque[SessionEvent] = deque(maxlen=10000)
        self._event_listener: Callable[[dict[str, Any]], None] | None = None
        self.event_counters: dict[str, int] = {}
        self.unparseable_count: int = 0
        self.unmatched_responses: int = 0
        self._running = False
        self.exit_event: asyncio.Event = asyncio.Event()
        self.exit_code: int | None = None
        self.stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        #: Wyjątek z ostatniej śmierci procesu (z ogonem stderr) — dla nadzorcy.
        self.death_error: ProcessDiedError | None = None
        self.queue = TaskQueue(max_concurrent=max_concurrent_tasks)

    # --- Lifecycle ---

    def _tag(self) -> str:
        """Zwróć tag do logów."""
        if self.log_tag is not None:
            return f"one[session={self.log_tag}]"
        return "one"

    async def start(self) -> None:
        if self._running:
            return
        logger.info(
            "%s starting %s...", self._tag(), redact(" ".join(self._rpc_command))
        )
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if self.cwd is not None:
            kwargs["cwd"] = self.cwd
        if self.env is not None:
            kwargs["env"] = {**os.environ, **self.env}
        self._process = await asyncio.create_subprocess_exec(
            *self._rpc_command,
            **kwargs,
        )
        self._running = True
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())
        await self.queue.start()
        logger.info("%s started (pid=%s)", self._tag(), self._process.pid)

    async def stop(self) -> None:
        if not self._running:
            return
        logger.info("%s stopping...", self._tag())
        self._running = False

        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        for future in self._prompt_waiters.values():
            if not future.done():
                future.cancel()
        self._prompt_waiters.clear()
        for task in self._bg_tasks:
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass

        if self._stderr_task and not self._stderr_task.done():
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass

        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except TimeoutError:
                self._process.kill()
                await self._process.wait()

        # Ustaw exit_code i exit_event przed zniszczeniem referencji
        if self._process is not None:
            self.exit_code = self._process.returncode
        self.exit_event.set()
        self._process = None
        await self.queue.stop()
        logger.info("%s stopped.", self._tag())

    # --- Reader: routing ---

    def _route_line(self, line: str) -> None:
        """Routing rozsyłający sparsowane ramki do odpowiednich kolektorów."""
        try:
            frame = parse_rpc_line(line)
        except Exception as exc:
            self.unparseable_count += 1
            rpc_unparseable_total.inc()
            logger.warning(
                "%s: Failed to parse RPC line: %s — %s",
                self._tag(),
                redact(line[:200]),
                redact(exc),
            )
            return

        # ── RpcResponse ──
        if isinstance(frame, RpcResponse):
            rpc_responses_total.inc(
                command=frame.command or "unknown",
                success="true" if frame.success else "false",
            )
            if frame.id:
                fut = self._pending.pop(frame.id, None)
                if fut and not fut.done():
                    fut.set_result(frame)
                else:
                    self.unmatched_responses += 1
                    logger.debug("%s: Unmatched response: id=%s command=%s", self._tag(), frame.id, frame.command)
            else:
                self.unmatched_responses += 1
                logger.debug("%s: Unmatched response: id=null command=%s", self._tag(), frame.command)

        # ── PromptErrorEvent ──
        elif isinstance(frame, PromptErrorEvent):
            logger.warning(
                "%s: prompt_error requestId=%s: %s",
                self._tag(),
                frame.request_id,
                redact(frame.error),
            )
            if frame.request_id and frame.request_id in self._prompt_waiters:
                waiter = self._prompt_waiters.pop(frame.request_id)
                if not waiter.done():
                    waiter.set_result(frame)

        # ── SessionEvent ──
        elif isinstance(frame, SessionEvent):
            self._events.append(frame)
            self.event_counters[frame.type] = self.event_counters.get(frame.type, 0) + 1
            listener = self._event_listener
            if listener is not None:
                try:
                    listener(frame.model_dump(by_alias=True))
                except Exception as exc:
                    # Persystencja nie może zatrzymać czytania stdout; traceback
                    # redagujemy, bo event może zawierać treść promptu.
                    logger.warning(
                        "%s: event listener failed\n%s",
                        self._tag(),
                        redact_exception(exc),
                    )

    async def _read_stdout(self) -> None:
        if not self._process or not self._process.stdout:
            return

        try:
            while True:
                line_raw = await self._process.stdout.readline()
                if not line_raw:
                    break
                line = line_raw.decode("utf-8").strip()
                if not line:
                    continue
                self._route_line(line)

            logger.info("%s stdout closed.", self._tag())
            await self._on_process_death()
        except asyncio.CancelledError:
            logger.info("%s reader task cancelled.", self._tag())
            raise
        except Exception as exc:
            logger.error("%s reader error: %s", self._tag(), exc)
            await self._on_process_death()

    async def _read_stderr(self) -> None:
        if not self._process or not self._process.stderr:
            return

        try:
            while True:
                line_raw = await self._process.stderr.readline()
                if not line_raw:
                    break
                text = line_raw.decode("utf-8").strip()
                if text:
                    redacted = redact(text)
                    logger.debug("%s stderr: %s", self._tag(), redacted)
                    # Zachowaj ogon: death handler nie może zależeć od poziomu DEBUG.
                    self.stderr_tail.append(redacted[:STDERR_TAIL_CHARS])

            logger.info("%s stderr closed.", self._tag())
        except asyncio.CancelledError:
            logger.info("%s stderr reader task cancelled.", self._tag())
            raise
        except Exception as exc:
            logger.error("%s stderr reader error: %s", self._tag(), exc)

    # --- Process death handler ---

    async def _on_process_death(self) -> None:
        """Obsługa śmierci procesu `one` — ustawia exit_code i propaguje ProcessDiedError do oczekujących futures."""
        if not self._running or self.exit_event.is_set():
            return

        self._running = False

        # Ustal exit_code
        if self._process is not None and self._process.returncode is not None:
            code = self._process.returncode
        else:
            try:
                if self._process is not None:
                    code = await asyncio.wait_for(self._process.wait(), timeout=1.0)
                else:
                    code = None
            except (TimeoutError, Exception):
                code = None
        self.exit_code = code

        dead = ProcessDiedError(self.exit_code, stderr_tail=self.stderr_tail)
        self.death_error = dead

        # Rozwiąż wszystkie pending futures ProcessDiedError
        for key in list(self._pending):
            fut = self._pending.pop(key, None)
            if fut is not None and not fut.done():
                fut.set_exception(dead)
                fut.add_done_callback(_consume_exception)

        for key in list(self._prompt_waiters):
            fut = self._prompt_waiters.pop(key, None)
            if fut is not None and not fut.done():
                fut.set_exception(dead)
                fut.add_done_callback(_consume_exception)

        self.exit_event.set()

    # --- Core commands ---

    async def _write_line(self, line: str) -> None:
        """Bezpieczny zapis wiersza JSON do stdin procesu.

        Podnosi ProcessDiedError gdy proces nie istnieje / stdin jest uszkodzony.
        """
        if self._process is None or self._process.stdin is None:
            raise ProcessDiedError(self.exit_code)
        try:
            self._process.stdin.write(line.encode())
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, ConnectionError) as exc:
            raise ProcessDiedError(self.exit_code) from exc

    async def send_command(
        self,
        command: RpcCommand,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Wyślij komendę RPC i czekaj na odpowiedź.

        ``timeout`` pozwala nadpisać ``command_timeout`` dla konkretnej
        komendy — startupowy ping używa ``accept_timeout``.
        """
        if not self._running:
            raise RuntimeError("Bridge is not running. Call start() first.")

        wait_timeout = self.command_timeout if timeout is None else timeout
        loop = asyncio.get_event_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[command.id] = future

        line = command.to_json_line() + "\n"
        logger.debug("%s: Sending: %s", self._tag(), redact_rpc_line(line.rstrip()))
        await self._write_line(line)

        try:
            result = await asyncio.wait_for(future, timeout=wait_timeout)
            return result.model_dump(by_alias=True)
        except TimeoutError:
            self._pending.pop(command.id, None)
            raise TimeoutError(
                f"Timeout ({wait_timeout}s) waiting for response to {command.id}"
            )

    # --- Prompt with barrier pattern ---

    async def run_prompt(
        self,
        request_id: str,
        message: str,
        attachments: list[str] | None = None,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Wyślij prompt i czekaj na ukończenie (opcjonalny listener eventów).

        Args:
            on_event: Callback wywoływany dla każdego eventu sesji w trakcie
                tury. Wyjątki callbacku są logowane i nie przerywają odczytu.
        """
        self._event_listener = on_event
        try:
            return await self._run_prompt(request_id, message, attachments)
        except asyncio.CancelledError:
            # Anulowanie z zewnątrz (np. ``job_wallclock_max``) oznacza, że nikt
            # już nie czeka na turę — dobij ją best-effort, żeby proces `one`
            # nie pracował dalej bez odbiorcy.
            self.send_abort_nowait(request_id)
            raise
        finally:
            if self._event_listener is on_event:
                self._event_listener = None
            # Sprzątanie po anulowaniu: _run_prompt nie wykonuje wtedy swoich
            # ścieżek cleanup, a osierocone futures rosłyby z każdym timeoutem.
            self._pending.pop(request_id, None)
            self._pending.pop(f"{request_id}:barrier", None)
            self._pending.pop(f"{request_id}:text", None)
            self._prompt_waiters.pop(request_id, None)

    async def _run_prompt(
        self,
        request_id: str,
        message: str,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Właściwa implementacja promptu (akceptacja → eventy → bariera)."""
        if not self._running:
            raise RuntimeError("Bridge is not running. Call start() first.")

        # Wyczyść okno eventów i liczniki dla nowego promptu
        self._events.clear()
        self.event_counters.clear()

        # NAPRAWA 1: rejestracja WICZNA — future tworzony i rejestrowany
        # w _prompt_waiters OD RAZU, zanim wyślemy komendę. Jeśli prompt_error
        # dotrze wcześniej, resolver go rozwiąże.
        completion_future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._prompt_waiters[request_id] = completion_future

        accept_future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[request_id] = accept_future

        # Zbuduj komendę prompt
        prompt_cmd: dict[str, Any] = {
            "id": request_id,
            "type": "prompt",
            "message": message,
        }
        if attachments:
            prompt_cmd["attachments"] = attachments

        line = json.dumps(prompt_cmd) + "\n"
        logger.debug(
            "%s: Sending prompt: %s", self._tag(), redact_rpc_line(line.rstrip())
        )
        await self._write_line(line)

        # ── Czekaj na AKCEPTACJĘ ──
        try:
            accept: RpcResponse = await asyncio.wait_for(accept_future, timeout=self.accept_timeout)
        except TimeoutError:
            self._pending.pop(request_id, None)
            self._prompt_waiters.pop(request_id, None)
            self.send_abort_nowait(request_id)
            raise TimeoutError(f"Timeout waiting for prompt acceptance ({request_id})")
        except ProcessDiedError:
            # _write_line podniósł — wyczyść i propaguj
            self._pending.pop(request_id, None)
            self._prompt_waiters.pop(request_id, None)
            raise

        # Akceptacja odrzucona → natychmiast zwróć rejected
        # NAPRAWA 1: _prompt_waiters cleaned up here — future will never
        # be resolved by prompt_error on the rejection path.
        if not accept.success:
            self._prompt_waiters.pop(request_id, None)
            events_snapshot = list(self._events)
            return {
                "id": request_id,
                "status": "rejected",
                "error": accept.error,
                "result_text": None,
                "events": [e.model_dump(by_alias=True) for e in events_snapshot],
                "event_count": len(events_snapshot),
            }

        # ── BARIERA: czekaj na wait_for_idle ──
        # NAPRAWA 1: używamy tego samego completion_future (już w _prompt_waiters).
        barrier_id = f"{request_id}:barrier"
        self._pending[barrier_id] = completion_future

        barrier_cmd = {"id": barrier_id, "type": "wait_for_idle"}
        barrier_line = json.dumps(barrier_cmd) + "\n"
        logger.debug(
            "%s: Sending barrier: %s",
            self._tag(),
            redact_rpc_line(barrier_line.rstrip()),
        )
        await self._write_line(barrier_line)

        try:
            barrier_result = await asyncio.wait_for(completion_future, timeout=self.command_timeout)
        except TimeoutError:
            # Best-effort abort — proces `one` może wciąż pracować nad turą.
            self.send_abort_nowait(request_id)
            # Cleanup
            self._pending.pop(barrier_id, None)
            self._pending.pop(request_id, None)
            self._prompt_waiters.pop(request_id, None)
            raise TimeoutError(f"Timeout waiting for prompt completion ({request_id})")
        except ProcessDiedError:
            self._pending.pop(barrier_id, None)
            self._pending.pop(request_id, None)
            self._prompt_waiters.pop(request_id, None)
            raise

        # barrier_result może być RpcResponse lub PromptErrorEvent
        if isinstance(barrier_result, PromptErrorEvent):
            # Cleanup map
            self._pending.pop(barrier_id, None)
            self._prompt_waiters.pop(request_id, None)
            events_snapshot = list(self._events)
            return {
                "id": request_id,
                "status": "failed",
                "error": barrier_result.error,
                "result_text": None,
                "events": [e.model_dump(by_alias=True) for e in events_snapshot],
                "event_count": len(events_snapshot),
            }

        # RpcResponse → cleanup bariery + sprawdzamy success
        self._pending.pop(barrier_id, None)
        self._prompt_waiters.pop(request_id, None)

        events_snapshot = list(self._events)
        if barrier_result.success:
            status = "completed"
            error = None
            # Abort: realne `one` kończy turę turn_end{aborted:true},
            # a wait_for_idle wciąż odpowiada success.
            last_turn_end = next(
                (
                    e
                    for e in reversed(events_snapshot)
                    if getattr(e, "type", None) == "turn_end"
                ),
                None,
            )
            if last_turn_end is not None and getattr(
                last_turn_end, "aborted", False
            ):
                status = "aborted"
        else:
            status = "failed"
            error = barrier_result.error

        # ── result_text: próba get_last_assistant_text ──
        result_text: str | None = None
        text_cmd_id = f"{request_id}:text"
        try:
            text_future: asyncio.Future = asyncio.get_event_loop().create_future()
            self._pending[text_cmd_id] = text_future
            text_cmd = {"id": text_cmd_id, "type": "get_last_assistant_text"}
            text_line = json.dumps(text_cmd) + "\n"
            await self._write_line(text_line)

            text_resp: RpcResponse = await asyncio.wait_for(text_future, timeout=self.text_fetch_timeout)
            if isinstance(text_resp, RpcResponse) and text_resp.data and isinstance(text_resp.data, dict):
                result_text = text_resp.data.get("text")
        except Exception:
            pass
        finally:
            self._pending.pop(text_cmd_id, None)
        if result_text is None:
            result_text = _build_text_from_events(events_snapshot)

        return {
            "id": request_id,
            "status": status,
            "error": error,
            "result_text": result_text,
            "events": [e.model_dump(by_alias=True) for e in events_snapshot],
            "event_count": len(events_snapshot),
        }

    async def _write_abort(self, line: str) -> None:
        """Best-effort wysłanie abortu (asynchroniczne, nie rzuca wyjątków)."""
        try:
            if self._process and self._process.stdin:
                self._process.stdin.write(line.encode())
                await self._process.stdin.drain()
        except Exception as exc:
            logger.debug("Abort write failed: %s", redact(exc))

    def send_abort_nowait(self, request_id: str) -> None:
        """Wyślij ``abort`` bez czekania na odpowiedź (best-effort, nie rzuca).

        Używane na ścieżkach timeoutów: proces `one` mógł zamilknąć, więc
        czekanie na potwierdzenie abortu tylko opóźniłoby rozliczenie joba.
        Zapis jest serializowany przez ``_write_abort`` i wykonywany w tle.
        """
        if (
            not self._running
            or self._process is None
            or self._process.stdin is None
        ):
            return
        line = json.dumps({"id": request_id, "type": "abort"}) + "\n"
        try:
            task = asyncio.create_task(self._write_abort(line))
        except RuntimeError:
            # Brak działającej pętli zdarzeń — abort pozostaje best-effort.
            return
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def send_command_stream(self, command: RpcCommand) -> AsyncGenerator[str, None]:
        """Generator ASGI — buforowany replay zdarzeń przez SSE.

        WARIANT A: zdarzenia są odsyłane po zakończeniu pracy promptu.
        Zakończenie: event: complete z wynikowym dict.
        Przy błędzie (exception lub rejection): event: error.
        """
        if not self._running:
            raise RuntimeError("Bridge is not running. Call start() first.")

        try:
            result = await self.run_prompt(command.id, command.message or "")

            # Rejected → emituj error event zamiast complete
            if result.get("status") == "rejected":
                yield f"event: error\ndata: {json.dumps(result, ensure_ascii=False)}\n\n"
                return

            # Replay wszystkich eventów jako SSE
            for evt_dict in result.get("events", []):
                yield f"data: {json.dumps(evt_dict, ensure_ascii=False)}\n\n"

            yield f"event: complete\ndata: {json.dumps(result, ensure_ascii=False)}\n\n"
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'id': command.id, 'type': 'error', 'error': str(exc)})}\n\n"

    async def send_abort(self, session_id: str) -> dict[str, Any]:
        return await self.send_command(RpcCommand(id=session_id, type="abort"))

    # --- Helpers ---


def _build_text_from_events(events: list[SessionEvent]) -> str | None:
    """Sklej result_text z eventów message_update (text_delta)."""
    parts: list[str] = []
    for evt in events:
        if evt.type == "message_update":
            extra = getattr(evt, "__pydantic_extra__", None) or {}
            ame = extra.get("assistantMessageEvent") or {}
            if isinstance(ame, dict) and ame.get("type") == "text_delta":
                delta = ame.get("delta")
                if delta:
                    parts.append(delta)
    if parts:
        return "".join(parts)
    return None


class RpcBridgeManager:
    """Singleton zarządzający OneRPCBridge z cyklem życia FastAPI."""

    _instance: RpcBridgeManager | None = None

    def __init__(
        self,
        command_timeout: float = 120.0,
        max_concurrent_tasks: int = 1,
        accept_timeout: float = 10.0,
        text_fetch_timeout: float = 10.0,
    ) -> None:
        self.bridge = OneRPCBridge(
            command_timeout=command_timeout,
            max_concurrent_tasks=max_concurrent_tasks,
            accept_timeout=accept_timeout,
            text_fetch_timeout=text_fetch_timeout,
        )

    @classmethod
    def get_instance(
        cls,
        command_timeout: float = 120.0,
        max_concurrent_tasks: int = 1,
        accept_timeout: float = 10.0,
        text_fetch_timeout: float = 10.0,
    ) -> RpcBridgeManager:
        if cls._instance is None:
            cls._instance = cls(
                command_timeout=command_timeout,
                max_concurrent_tasks=max_concurrent_tasks,
                accept_timeout=accept_timeout,
                text_fetch_timeout=text_fetch_timeout,
            )
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        cls._instance = None

    async def on_startup(self) -> None:
        await self.bridge.start()

    async def on_shutdown(self) -> None:
        await self.bridge.stop()

    def status(self) -> dict[str, Any]:
        pid = self.bridge._process.pid if self.bridge._process else None
        return {
            "running": self.bridge._running,
            "pid": pid,
            "active_sessions": len(self.bridge._pending),
            "queue_size": self.bridge.queue.queue_size(),
            "active_tasks": self.bridge.queue.active_count(),
            "max_concurrent": self.bridge.queue.max_concurrent,
        }
