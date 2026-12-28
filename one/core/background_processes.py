"""Tracked background processes for the shell tool (Issue #100).

The agent may start a long-running process when the task requires one: a
development server, a test server, a local database, a file watcher.  Such a
process is allowed only while the runtime owns its lifecycle - the PID and
process group, the log file, the startup status, and the cleanup path.  This
module is that owner.

It is deliberately not a process supervisor.  It starts one command in its own
process session, records what it started, reports the startup status, and
terminates exactly the process groups it started - never a process it did not
start.  Liveness and termination are decided for the group rather than for its
leader, because a leader can exit first and leave children inside the group that
ONE still has to stop.  Tracked groups do not outlive the session that started
them: they are terminated on session abort and at the session boundary.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import atexit
import os
import secrets
import signal
import time
import weakref
from dataclasses import dataclass, field
from typing import Any

#: Hard cap on the process groups one session may hold at the same time.  A
#: session that hit the cap must stop something before starting more; the
#: runtime never silently drops a tracked process to make room.
MAX_TRACKED_PROCESSES = 16

#: Exited records kept for inspection before they are evicted.  The records are
#: small metadata, not output, so a bounded history is cheap.
MAX_RETAINED_EXITED = 12

#: SIGTERM window before SIGKILL when the runtime terminates a process group.
DEFAULT_TERM_GRACE_SEC = 2.0

#: Bounded wait used to catch a service that fails immediately (bad command,
#: busy port, missing binary) so the launch result reports the failure and the
#: log tail instead of claiming a service is running.
DEFAULT_STARTUP_PROBE_SEC = 0.25

#: Directory name under the agent state directory for background logs.
PROCESS_LOG_DIR_NAME = "processes"

STATUS_RUNNING = "running"
STATUS_EXITED = "exited"
STATUS_TERMINATED = "terminated"
STATUS_UNKNOWN = "unknown"


@dataclass
class ManagedProcess:
    """One process group the runtime started and therefore owns."""

    process_id: str
    pid: int
    pgid: int
    command: str
    cwd: str
    log_path: str
    started_at: float
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    terminated_at: float | None = None
    exit_observed_at: float | None = None
    leader_returncode: int | None = None
    #: Liveness is decided for the whole group, never for the leader alone.
    #: `sh -c 'sleep 60 & exit 0'` leaves the child inside the same group after
    #: the leader is gone, and that child is still a process ONE started.
    group_alive: bool = True

    def refresh(self) -> str:
        """Re-read the group's liveness and reap the leader when the loop can.

        Whether the runtime still owns something to terminate is a property of
        the process group, not of the leader's exit code.  Only a group with no
        remaining members counts as exited.
        """
        if self.process is not None:
            try:
                code = self.process.returncode
                if code is None:
                    code = self.process.poll()
                if code is not None:
                    self.leader_returncode = code
            except Exception:
                pass
        self.group_alive = _group_alive(self.pgid)
        if not self.group_alive and self.exit_observed_at is None:
            self._mark_exit(self.leader_returncode)
        return self.status

    @property
    def status(self) -> str:
        if self.group_alive:
            # Still ours to terminate, even when the leader already exited.
            return STATUS_RUNNING
        if self.terminated_at is not None:
            return STATUS_TERMINATED
        if self.exit_observed_at is not None:
            return STATUS_EXITED
        return STATUS_UNKNOWN

    @property
    def alive(self) -> bool:
        return self.group_alive

    @property
    def returncode(self) -> int | None:
        if self.leader_returncode is not None:
            return self.leader_returncode
        if self.process is not None:
            return self.process.returncode
        return None

    def _mark_exit(self, code: int | None) -> None:
        if self.exit_observed_at is None:
            self.exit_observed_at = time.time()
        if self.terminated_at is not None:
            return
        if code is not None and code < 0 and abs(code) in (signal.SIGTERM, signal.SIGKILL):
            # Terminated by a path outside the registry (for example a manual
            # `kill <pid>`); the runtime still owns the record.
            self.terminated_at = self.exit_observed_at

    def snapshot(self) -> dict[str, Any]:
        return {
            "processId": self.process_id,
            "pid": self.pid,
            "pgid": self.pgid,
            "command": self.command,
            "cwd": self.cwd,
            "logPath": self.log_path,
            "status": self.refresh(),
            "groupAlive": self.group_alive,
            "exitCode": self.returncode,
            "startedAt": self.started_at,
            "endedAt": self.exit_observed_at,
            "terminatedByRuntime": self.terminated_at is not None,
        }


class BackgroundProcessRegistry:
    """Session-scoped owner of the background process groups it started."""

    def __init__(
        self,
        *,
        log_dir: str,
        term_grace_sec: float = DEFAULT_TERM_GRACE_SEC,
        startup_probe_sec: float = DEFAULT_STARTUP_PROBE_SEC,
    ) -> None:
        self.log_dir = log_dir
        self.term_grace_sec = max(0.05, float(term_grace_sec))
        self.startup_probe_sec = max(0.0, float(startup_probe_sec))
        self._processes: dict[str, ManagedProcess] = {}
        self._closed = False
        _register_live_registry(self)

    # ------------------------------------------------------------------ start

    async def start(self, command: str, cwd: str) -> dict[str, Any]:
        """Launch *command* as a tracked process group and report its lifecycle."""
        command = (command or "").strip()
        if not command:
            return _failure("background launch requires a command", "BackgroundCommandMissing")
        if self._closed:
            return _failure(
                "background processes are not available after the session was disposed",
                "BackgroundRegistryClosed",
            )
        self._evict_retired()
        if len(self._processes) >= MAX_TRACKED_PROCESSES:
            return _failure(
                f"Too many tracked background processes ({MAX_TRACKED_PROCESSES}). "
                "Stop one with the reported PID before starting another.",
                "BackgroundLimitExceeded",
            )

        process_id = f"bp-{secrets.token_hex(3)}"
        log_path = os.path.join(self.log_dir, f"{process_id}.log")
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            log_file = open(log_path, "ab")
        except OSError as exc:
            return _failure(f"cannot open the background log file: {exc}", "BackgroundLogError")

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=cwd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            log_file.close()
            return _failure(f"could not start the background command: {exc}", "BackgroundStartError")
        finally:
            # The child holds its own descriptor; keeping the parent copy open
            # would only hold the file and hide an early close error.
            try:
                log_file.close()
            except OSError:
                pass

        entry = ManagedProcess(
            process_id=process_id,
            pid=proc.pid,
            pgid=_group_id(proc.pid),
            command=command,
            cwd=cwd,
            log_path=log_path,
            started_at=time.time(),
            process=proc,
        )
        self._processes[process_id] = entry

        try:
            status = await self._probe_startup(entry)
        except asyncio.CancelledError:
            # The group already exists and the launch result never reached the
            # agent.  A cancelled call must not leave a live group that nothing
            # reports any more, so this path stops it before propagating.
            await self._stop_quietly(entry)
            raise
        if status == STATUS_RUNNING:
            # The leader may have exited while the probe ran; only the group may
            # be reported as running, and the group is still owned here.
            status = entry.refresh()
        log_tail = _read_log_tail(log_path)
        text = _launch_text(entry, status, log_tail)
        payload: dict[str, Any] = {
            "ok": True,
            "background": True,
            "processId": process_id,
            "pid": entry.pid,
            "pgid": entry.pgid,
            "logPath": log_path,
            "command": command,
            "cwd": cwd,
            "status": status,
            "alive": status == STATUS_RUNNING,
            "groupAlive": entry.group_alive,
            "stopCommand": f"kill -TERM -{entry.pgid}",
            "exitCode": entry.returncode,
            "startedAt": entry.started_at,
            "output": log_tail,
            "timedOut": False,
            "cancelled": False,
            "truncated": False,
            "fullscreen": False,
            "fullOutputPath": log_path,
            "content": [{"type": "text", "text": text}],
            "details": {
                "processId": process_id,
                "pid": entry.pid,
                "pgid": entry.pgid,
                "logPath": log_path,
                "status": status,
                "groupAlive": entry.group_alive,
                "stopCommand": f"kill -TERM -{entry.pgid}",
                "truncation": None,
                "fullscreen": False,
                "fullOutputPath": log_path,
            },
            "error": None,
            "errorType": None,
        }
        if status == STATUS_EXITED:
            payload["ok"] = False
            payload["error"] = "The background command exited immediately; see the log path"
            payload["errorType"] = "BackgroundExitedImmediately"
        return payload

    async def _probe_startup(self, entry: ManagedProcess) -> str:
        """Wait briefly so an instant failure is reported as a failure."""
        deadline = time.monotonic() + self.startup_probe_sec
        status = entry.refresh()
        while status == STATUS_RUNNING and time.monotonic() < deadline:
            await asyncio.sleep(min(0.05, max(0.0, deadline - time.monotonic())) or 0.05)
            status = entry.refresh()
        return status

    # ----------------------------------------------------------------- status

    def status(self, process_id: str | None = None) -> list[dict[str, Any]]:
        """Snapshots of tracked processes, newest first."""
        entries = list(self._processes.values())
        if process_id is not None:
            entry = self._processes.get(process_id)
            entries = [entry] if entry is not None else []
        snapshots = [entry.snapshot() for entry in entries]
        snapshots.sort(key=lambda item: item["startedAt"], reverse=True)
        return snapshots

    # -------------------------------------------------------------- terminate

    async def terminate(self, process_id: str, *, reason: str = "stop") -> dict[str, Any]:
        """Terminate one tracked process group.  Never touches other groups."""
        entry = self._processes.get(process_id)
        if entry is None:
            return {
                "ok": False,
                "error": f"Unknown background process id: {process_id}",
                "errorType": "BackgroundProcessNotFound",
            }
        entry.refresh()
        if not entry.group_alive:
            # Nothing to signal: every member of the group is gone.  This is the
            # already-exited path, and it is reported from the group, not from
            # the leader's return code.
            return {"ok": True, "status": entry.status, "snapshot": entry.snapshot(), "reason": reason}

        _signal_group(entry.pgid, signal.SIGTERM)
        await self._wait_for_group(entry, self.term_grace_sec)
        escalated = False
        if entry.group_alive:
            # A member survived SIGTERM (a trapped or ignored signal): escalate
            # for the whole group, not only for the leader.
            escalated = True
            _signal_group(entry.pgid, signal.SIGKILL)
            if entry.process is not None:
                try:
                    entry.process.kill()
                except Exception:
                    pass
            await self._wait_for_group(entry, 1.0)
        entry.terminated_at = time.time()
        entry.refresh()
        result: dict[str, Any] = {
            "ok": not entry.group_alive,
            "status": entry.status,
            "snapshot": entry.snapshot(),
            "reason": reason,
            "escalatedToSigkill": escalated,
        }
        if entry.group_alive:
            result["error"] = (
                "The tracked process group is still running after SIGTERM and SIGKILL. "
                "ONE keeps the record because it still owns that group."
            )
            result["errorType"] = "BackgroundProcessStillRunning"
        return result

    async def terminate_all(
        self,
        *,
        reason: str = "session boundary",
        close_registry: bool = True,
    ) -> dict[str, Any]:
        """Terminate every group this registry started.  Idempotent and bounded.

        ``close_registry=False`` is the session-abort shape: everything that was
        started is stopped, but the still-open session may launch again.
        """
        if close_registry:
            self._closed = True
        terminated: list[dict[str, Any]] = []
        already: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for process_id in list(self._processes):
            result = await self.terminate(process_id, reason=reason)
            if not result.get("ok"):
                failed.append({"processId": process_id, "error": result.get("error")})
            elif result.get("status") == STATUS_TERMINATED:
                terminated.append(result.get("snapshot") or {})
            else:
                already.append(result.get("snapshot") or {})
        # A group that survived both signals stays recorded: dropping it would
        # lose the ownership that the next cleanup boundary still needs.
        survivors = {pid: entry for pid, entry in self._processes.items() if entry.group_alive}
        self._processes.clear()
        self._processes.update(survivors)
        if close_registry and not survivors:
            _unregister_live_registry(self)
        return {
            "ok": not failed,
            "terminated": terminated,
            "alreadyExited": already,
            "failed": failed,
            "reason": reason,
        }

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def tracked_count(self) -> int:
        return len(self._processes)

    # ---------------------------------------------------------------- internal

    async def _stop_quietly(self, entry: ManagedProcess) -> None:
        """Stop a group that was started but never reported, then drop its record."""
        entry.terminated_at = time.time()
        _signal_group(entry.pgid, signal.SIGKILL)
        if entry.process is not None:
            try:
                entry.process.kill()
            except Exception:
                pass
        try:
            await self._wait_for_group(entry, self.term_grace_sec)
        except asyncio.CancelledError:
            # Cleanup keeps going even while the calling task is being cancelled.
            pass
        self._processes.pop(entry.process_id, None)

    async def _wait_for_group(self, entry: ManagedProcess, timeout: float) -> None:
        """Bounded wait for the whole group to disappear, not only the leader."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            entry.refresh()
            if not entry.group_alive:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.05, remaining))

    def _evict_retired(self) -> None:
        """Drop the oldest exited records so the bookkeeping stays bounded."""
        exited = [
            entry
            for entry in self._processes.values()
            if entry.refresh() in (STATUS_EXITED, STATUS_TERMINATED)
        ]
        if len(exited) <= MAX_RETAINED_EXITED:
            return
        exited.sort(key=lambda entry: entry.exit_observed_at or entry.started_at)
        for entry in exited[: len(exited) - MAX_RETAINED_EXITED]:
            self._processes.pop(entry.process_id, None)


# --------------------------------------------------------------------- helpers


def _failure(message: str, error_type: str) -> dict[str, Any]:
    """A tracked launch never falls back to an untracked detached process."""
    return {
        "ok": False,
        "background": False,
        "output": message,
        "exitCode": None,
        "timedOut": False,
        "cancelled": False,
        "truncated": False,
        "fullscreen": False,
        "fullOutputPath": None,
        "content": [{"type": "text", "text": message}],
        "details": None,
        "error": message,
        "errorType": error_type,
    }


def _launch_text(entry: ManagedProcess, status: str, log_tail: str) -> str:
    lines = [
        f"Background process {entry.process_id}: {status}",
        f"PID {entry.pid} (process group {entry.pgid}), log: {entry.log_path}",
    ]
    if status == STATUS_RUNNING:
        lines.append(
            "Lifecycle: ONE terminates this process group on session abort and at the session "
            "boundary. Stop it yourself with the group signal "
            f"'kill -TERM -{entry.pgid}' - a plain 'kill {entry.pid}' reaches only the leader "
            f"and can leave workers of the same group running. Check it with "
            f"'kill -0 -{entry.pgid}' or by reading {entry.log_path}. Poll readiness with a "
            "deadline; never wait in an unbounded loop."
        )
    else:
        lines.append(
            "The command exited before the session boundary. Read the log path for the reason."
        )
    if log_tail:
        lines.append(f"Log tail:\n{log_tail}")
    return "\n".join(lines)


def _read_log_tail(path: str, max_bytes: int = 4096) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return ""
    if not data:
        return ""
    text = data.decode("utf-8", errors="ignore")
    from one.tools.common import strip_ansi

    return strip_ansi(text)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _group_alive(pgid: int) -> bool:
    """Is any member of the process group *pgid* still alive?

    ``killpg(pgid, 0)`` is the probe: signal 0 sends nothing, succeeds while the
    group has at least one member, and raises ``ProcessLookupError`` once the
    group is empty.  Liveness has to be asked of the group because the leader can
    exit first and leave children ONE still has to terminate.
    """
    if pgid <= 0:
        return False
    killpg = getattr(os, "killpg", None)
    if callable(killpg):
        try:
            killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    # No killpg on this platform: the recorded group id is the leader pid.
    return _pid_alive(pgid)


def _group_id(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        return pid


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    """Signal the process group rooted at *pgid*; unrelated groups are untouched."""
    if pgid <= 0:
        return
    killpg = getattr(os, "killpg", None)
    if callable(killpg):
        try:
            killpg(pgid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        os.kill(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


# ------------------------------------------------------------- process-exit net

_LIVE_REGISTRIES: weakref.WeakSet[BackgroundProcessRegistry] = weakref.WeakSet()
_ATEXIT_REGISTERED = False


def _register_live_registry(registry: BackgroundProcessRegistry) -> None:
    global _ATEXIT_REGISTERED
    _LIVE_REGISTRIES.add(registry)
    if not _ATEXIT_REGISTERED:
        atexit.register(_terminate_all_registrations)
        _ATEXIT_REGISTERED = True


def _unregister_live_registry(registry: BackgroundProcessRegistry) -> None:
    _LIVE_REGISTRIES.discard(registry)


def _terminate_all_registrations() -> None:
    """Last-resort cleanup: a tracked group must not outlive the agent process."""
    for registry in list(_LIVE_REGISTRIES):
        for entry in list(registry._processes.values()):
            if entry.refresh() == STATUS_RUNNING and entry.group_alive:
                _signal_group(entry.pgid, signal.SIGKILL)
                if entry.process is not None:
                    try:
                        entry.process.kill()
                    except Exception:
                        pass
        registry._processes.clear()
    _LIVE_REGISTRIES.clear()


def process_log_dir(agent_dir: str | None, storage_dir: str | None, session_id: str) -> str:
    """Where the logs of one session's tracked processes live.

    Persistent sessions keep their logs under the agent state directory so the
    paths reported to the model survive the run.  Transient sessions keep them
    in their own temporary storage directory, which the session already removes
    on dispose.
    """
    if storage_dir:
        return os.path.join(storage_dir, PROCESS_LOG_DIR_NAME)
    base = agent_dir or os.path.expanduser(os.path.join("~", ".config", "one"))
    return os.path.join(base, PROCESS_LOG_DIR_NAME, session_id or "session")
