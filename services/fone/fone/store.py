"""Magazyn trwały SQLite dla sesji, jobów i transkryptów (Faza 4).

Założenia:
- Każda operacja otwiera własne połączenie (bez współdzielonego ``Connection``
  między wątkami); WAL pozwala na równoległy odczyt i zapis.
- Migracje to pliki ``fone/migrations/<wersja>_<nazwa>.sql``. Runner stosuje
  je rosnąco, atomowo (``BEGIN IMMEDIATE`` + wpis w ``schema_version``),
  z ponownym sprawdzeniem wersji wewnątrz transakcji (bezpieczny równoległy
  start dwóch procesów).
- Instrukcje w pliku migracji są rozdzielane przez ``sqlite3.complete_statement``;
  nie umieszczaj średników wewnątrz literałów/triggerów.
- ``PRAGMA journal_mode=WAL``, ``busy_timeout``, ``foreign_keys=ON``
  i ``synchronous=NORMAL`` ustawiane są na każdym połączeniu.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .jobs import TERMINAL_JOB_STATUSES, Job, JobStatus
from .sessions import SessionInfo, SessionState

logger = logging.getLogger(__name__)

#: Domyślny limit rozmiaru transkryptu zapisywanego na job (5 MB).
DEFAULT_MAX_TRANSCRIPT_BYTES = 5 * 1024 * 1024

#: Nazwa pliku migracji: ``001_initial.sql``.
_MIGRATION_RE = re.compile(r"^(?P<version>\d+)_(?P<name>[A-Za-z0-9_.-]+)\.sql$")

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
)
"""


class StoreError(Exception):
    """Bazowy błąd magazynu SQLite."""


class MigrationError(StoreError):
    """Nieprawidłowy zestaw migracji lub błąd ich zastosowania."""


def _load_statements(path: Path) -> list[str]:
    """Wczytaj plik migracji i rozbij go na pojedyncze instrukcje SQL.

    Raises:
        MigrationError: Plik jest pusty albo zawiera niedomkniętą instrukcję.
    """
    sql = path.read_text(encoding="utf-8")
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""

    remainder = [
        line.strip()
        for line in buffer.splitlines()
        if line.strip() and not line.strip().startswith("--")
    ]
    if remainder:
        raise MigrationError(f"Unterminated SQL statement in {path.name}")
    if not statements:
        raise MigrationError(f"Migration contains no statements: {path.name}")
    return statements


class SQLiteStore:
    """Wersjonowany magazyn SQLite w katalogu danych aplikacji."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        db_name: str = "fone.db",
        migrations_dir: Path | str | None = None,
        busy_timeout: float = 5.0,
    ) -> None:
        """Utwórz opis magazynu (bez otwierania połączenia).

        Args:
            data_dir: Katalog danych; tworzony, jeśli nie istnieje.
            db_name: Nazwa pliku bazy (bez ścieżek).
            migrations_dir: Opcjonalny katalog migracji (domyślnie
                ``fone/migrations``).
            busy_timeout: Czas oczekiwania na zwolnienie blokady (sekundy).
        """
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        if not db_name or Path(db_name).name != db_name:
            raise ValueError("db_name musi być prostą nazwą pliku")
        self._db_path = self._data_dir / db_name
        self._migrations_dir = (
            Path(migrations_dir)
            if migrations_dir is not None
            else Path(__file__).resolve().parent / "migrations"
        )
        self._busy_timeout = max(0.0, float(busy_timeout))

    @property
    def data_dir(self) -> Path:
        """Katalog danych."""
        return self._data_dir

    @property
    def db_path(self) -> Path:
        """Ścieżka pliku bazy."""
        return self._db_path

    @property
    def migrations_dir(self) -> Path:
        """Katalog z plikami migracji."""
        return self._migrations_dir

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Otwórz połączenie z ustawionymi PRAGMA i zamknij po użyciu."""
        conn = sqlite3.connect(
            self._db_path,
            timeout=self._busy_timeout,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout * 1000)}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
        finally:
            conn.close()

    def discover_migrations(self) -> list[tuple[int, Path]]:
        """Zwróć dostępne migracje jako ``[(wersja, ścieżka), ...]``.

        Raises:
            MigrationError: Brak katalogu, zła nazwa pliku albo duplikat wersji.
        """
        if not self._migrations_dir.is_dir():
            raise MigrationError(
                f"Migration directory not found: {self._migrations_dir}"
            )

        migrations: list[tuple[int, Path]] = []
        seen: set[int] = set()
        for path in sorted(self._migrations_dir.glob("*.sql")):
            match = _MIGRATION_RE.match(path.name)
            if match is None:
                raise MigrationError(f"Invalid migration filename: {path.name}")
            version = int(match.group("version"))
            if version <= 0:
                raise MigrationError(f"Invalid migration version: {path.name}")
            if version in seen:
                raise MigrationError(f"Duplicate migration version: {version}")
            seen.add(version)
            migrations.append((version, path))
        migrations.sort(key=lambda item: item[0])
        return migrations

    def schema_version(self) -> int:
        """Zwróć aktualną wersję schematu (0 dla pustej bazy)."""
        with self.connection() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'schema_version'"
            ).fetchone()
            if exists is None:
                return 0
            return self._read_version(conn)

    def migrate(self) -> int:
        """Zastosuj oczekujące migracje i zwróć wersję końcową."""
        migrations = self.discover_migrations()
        with self.connection() as conn:
            conn.execute(_SCHEMA_VERSION_DDL)
            for version, path in migrations:
                self._apply_migration(conn, version, path)
            return self._read_version(conn)

    def integrity_check(self) -> str:
        """Uruchom ``PRAGMA integrity_check`` (``ok`` = baza spójna)."""
        with self.connection() as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return str(row[0]) if row is not None else "unknown"

    def ping(self) -> None:
        """Sprawdź, czy baza jest czytelna i zapisywalna.

        ``BEGIN IMMEDIATE`` bierze lock zapisu, więc wykrywa także plik
        tylko do odczytu (``attempt to write a readonly database``) bez
        modyfikowania danych — transakcja jest wycofywana.

        Raises:
            sqlite3.Error: Baza jest niedostępna, uszkodzona albo read-only.
        """
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.execute("ROLLBACK")

    @staticmethod
    def _read_version(conn: sqlite3.Connection) -> int:
        """Odczytaj maksymalną zastosowaną wersję."""
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS version FROM schema_version"
        ).fetchone()
        return int(row["version"]) if row is not None else 0

    def _apply_migration(
        self,
        conn: sqlite3.Connection,
        version: int,
        path: Path,
    ) -> bool:
        """Zastosuj jedną migrację w transakcji.

        Returns:
            True, gdy migracja została zastosowana; False, gdy inny proces
            zdążył ją wcześniej wdrożyć.
        """
        statements = _load_statements(path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if version <= self._read_version(conn):
                conn.execute("COMMIT")
                return False
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (version, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        logger.info("Applied migration %s (v%d)", path.name, version)
        return True


# ── Session store na SQLite ───────────────────────────────────────────────


def _upsert_session(conn: sqlite3.Connection, info: SessionInfo) -> None:
    """Zapisz metadane sesji (upsert); ``created_at`` pozostaje bez zmian."""
    conn.execute(
        """
        INSERT INTO sessions (
            id, name, cwd, session_path, state, created_at, last_used_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            cwd = excluded.cwd,
            session_path = excluded.session_path,
            state = excluded.state,
            last_used_at = excluded.last_used_at
        """,
        (
            info.session_id,
            info.name,
            str(info.cwd),
            info.session_path,
            info.state.value,
            info.created_at,
            info.last_used_at,
        ),
    )


def _row_to_session(row: sqlite3.Row) -> SessionInfo:
    """Zbuduj ``SessionInfo`` z wiersza DB.

    Nieznany stan traktujemy jako ``EVICTED`` — po restarcie nie istnieje
    proces, więc bezpieczniej jest wymusić leniwe wznowienie.
    """
    try:
        state = SessionState(row["state"])
    except ValueError:
        logger.warning("Nieznany stan sesji w DB: %s", row["state"])
        state = SessionState.EVICTED

    return SessionInfo(
        session_id=row["id"],
        name=row["name"],
        cwd=Path(row["cwd"]),
        session_path=row["session_path"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        state=state,
    )


class SQLiteSessionStore:
    """Trwały ``SessionStore`` oparty o tabelę ``sessions``.

    Rejestr sesji używa go jako backendu, więc każda zmiana metadanych
    (utworzenie, ``touch``, zmiana stanu, ``session_path``) jest od razu
    zapisywana. ``delete()`` usuwa wiersz sesji; powiązane joby i eventy
    znikają przez ``ON DELETE CASCADE``.

    Args:
        store: Bazowy magazyn SQLite (ścieżka DB + migracje).
    """

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    @property
    def store(self) -> SQLiteStore:
        """Bazowy magazyn SQLite."""
        return self._store

    def save(self, info: SessionInfo) -> None:
        """Zapisz (upsert) metadane sesji."""
        with self._store.connection() as conn:
            _upsert_session(conn, info)

    def get(self, session_id: str) -> SessionInfo | None:
        """Zwróć metadane sesji albo ``None``, gdy nie istnieje."""
        with self._store.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return _row_to_session(row) if row is not None else None

    def list(self) -> list[SessionInfo]:
        """Zwróć wszystkie sesje posortowane rosnąco po ``created_at``."""
        with self._store.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY created_at"
            ).fetchall()
        return [_row_to_session(row) for row in rows]

    def delete(self, session_id: str) -> bool:
        """Usuń sesję (kaskadowo joby i eventy); zwróć czy istniała."""
        with self._store.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM sessions WHERE id = ?", (session_id,)
            )
            deleted = cursor.rowcount > 0
        return deleted

    def recover(self) -> int:
        """Oznacz wszystkie zapisane sesje jako ``EVICTED``; zwróć ich liczbę.

        Wywoływane przy starcie aplikacji. Żaden proces ``one`` nie jest
        uruchamiany — sesje z ``session_path`` zostaną wznowione leniwie
        przy pierwszym żądaniu.
        """
        with self._store.connection() as conn:
            conn.execute(
                "UPDATE sessions SET state = ? WHERE state <> ?",
                (SessionState.EVICTED.value, SessionState.EVICTED.value),
            )
            row = conn.execute("SELECT COUNT(*) AS total FROM sessions").fetchone()
        return int(row["total"]) if row is not None else 0


# ── Job store na SQLite ───────────────────────────────────────────────────


@dataclass
class _TranscriptBuffer:
    """Bufor eventów joba i liczniki potrzebne do zapisu transkryptu."""

    lines: list[tuple[str, int]] = field(default_factory=list)
    events_count: int = 0
    last_seq: int = 0
    stored_bytes: int = 0
    truncated: bool = False
    last_flush: float = field(default_factory=time.monotonic)

    @property
    def buffered_bytes(self) -> int:
        """Rozmiar eventów czekających w buforze (bajty UTF-8)."""
        return sum(size for _, size in self.lines)


class SQLiteJobStore:
    """Trwały ``JobStore``: metadane jobów + przyrostowy transkrypt eventów.

    Eventy są buforowane i zapisywane partiami (co ``flush_every`` eventów
    albo co ``flush_interval`` sekund), żeby nie commitować po każdym
    zdarzeniu. Po przekroczeniu ``max_transcript_bytes`` dalsze eventy nie
    są zapisywane — rośnie tylko ``events_count``, a ``transcript_truncated``
    oznacza obcięcie. ``save()`` zawsze dopisuje bufor przed aktualizacją
    wiersza joba, więc stan jest spójny po restarcie.

    Args:
        store: Bazowy magazyn SQLite (ścieżka DB + migracje).
        session_provider: Opcjonalny resolver metadanych sesji; pozwala
            zachować FK ``jobs.session_id`` bez pełnej persystencji rejestru.
        max_transcript_bytes: Limit bajtów transkryptu na job.
        flush_every: Minimalna liczba eventów w buforze wymuszająca zapis.
        flush_interval: Maksymalny wiek bufora w sekundach (sprawdzany przy
            kolejnym evencie; brak eventów = brak zapisu).
    """

    def __init__(
        self,
        store: SQLiteStore,
        *,
        session_provider: Callable[[str], SessionInfo | None] | None = None,
        max_transcript_bytes: int = DEFAULT_MAX_TRANSCRIPT_BYTES,
        flush_every: int = 25,
        flush_interval: float = 1.0,
    ) -> None:
        self._store = store
        self._session_provider = session_provider
        self._max_transcript_bytes = max(0, int(max_transcript_bytes))
        self._flush_every = max(1, int(flush_every))
        self._flush_interval = max(0.0, float(flush_interval))
        self._states: dict[str, _TranscriptBuffer] = {}

    @property
    def store(self) -> SQLiteStore:
        """Bazowy magazyn SQLite."""
        return self._store

    # ── JobStore: metadane ──────────────────────────────────────────────

    def save(self, job: Job) -> None:
        """Zapisz (upsert) metadane joba i dopisz bufor transkryptu."""
        self.flush_events(job.job_id)
        state = self._states.get(job.job_id)
        events_count = max(job.events_count, state.events_count if state else 0)
        truncated = job.transcript_truncated or (state.truncated if state else False)

        with self._store.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_session(conn, job.session_id)
                conn.execute(
                    """
                    INSERT INTO jobs (
                        id, session_id, status, message, attachments_json,
                        result_text, error_code, error_msg, question,
                        created_at, started_at, finished_at, idempotency_key,
                        events_count, transcript_truncated, one_run_id, graph_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        session_id = excluded.session_id,
                        status = excluded.status,
                        message = excluded.message,
                        attachments_json = excluded.attachments_json,
                        result_text = excluded.result_text,
                        error_code = excluded.error_code,
                        error_msg = excluded.error_msg,
                        question = excluded.question,
                        started_at = excluded.started_at,
                        finished_at = excluded.finished_at,
                        idempotency_key = excluded.idempotency_key,
                        events_count = excluded.events_count,
                        transcript_truncated = excluded.transcript_truncated,
                        one_run_id = COALESCE(jobs.one_run_id, excluded.one_run_id),
                        graph_id = COALESCE(jobs.graph_id, excluded.graph_id)
                    """,
                    (
                        job.job_id,
                        job.session_id,
                        job.status.value,
                        job.message,
                        json.dumps(job.attachments, ensure_ascii=False),
                        job.result_text,
                        job.error_code,
                        job.error_message,
                        job.question,
                        job.created_at,
                        job.started_at,
                        job.finished_at,
                        job.idempotency_key,
                        events_count,
                        int(truncated),
                        job.one_run_id,
                        job.graph_id,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        if job.status in TERMINAL_JOB_STATUSES:
            self._states.pop(job.job_id, None)

    def get(self, job_id: str) -> Job | None:
        """Zwróć job bez transkryptu (leniwe ładowanie przez ``get_events``)."""
        with self._store.connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list(
        self,
        session_id: str | None = None,
        status: JobStatus | None = None,
        limit: int | None = None,
    ) -> list[Job]:
        """Zwróć joby (bez transkryptów) filtrowane i posortowane malejąco."""
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)

        query = "SELECT * FROM jobs"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        with self._store.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_job(row) for row in rows]

    def get_by_idempotency_key(self, key: str) -> Job | None:
        """Znajdź job po kluczu idempotencji (bez transkryptu)."""
        with self._store.connection() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def release_expired_idempotency_keys(self, cutoff: float) -> int:
        """Zwolnij klucze jobów utworzonych przed ``cutoff``; zwróć liczbę."""
        with self._store.connection() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET idempotency_key = NULL "
                "WHERE idempotency_key IS NOT NULL AND created_at < ?",
                (cutoff,),
            )
            released = cursor.rowcount
        if released:
            logger.info("Released %d expired idempotency key(s)", released)
        return released

    def get_events(self, job_id: str) -> list[dict[str, Any]]:
        """Wczytaj zapisany transkrypt joba (posortowany po ``seq``)."""
        with self._store.connection() as conn:
            rows = conn.execute(
                "SELECT event_json FROM job_events WHERE job_id = ? ORDER BY seq",
                (job_id,),
            ).fetchall()

        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                events.append(json.loads(row["event_json"]))
            except (TypeError, json.JSONDecodeError):
                logger.warning("%s: pominięto uszkodzony event w DB", job_id)
        return events

    # ── JobStore: transkrypt przyrostowy ────────────────────────────────

    def append_events(self, job_id: str, events: list[dict[str, Any]]) -> bool:
        """Dopisz eventy do bufora transkryptu; zwróć stan obcięcia.

        Zapis do SQLite następuje po zebraniu ``flush_every`` eventów,
        po ``flush_interval`` sekundach albo natychmiast po przekroczeniu
        limitu bajtów. Zwracane ``True`` oznacza, że transkrypt joba jest
        (lub właśnie został) obcięty.
        """
        if not events:
            return self._states.get(job_id, _TranscriptBuffer()).truncated

        now = time.monotonic()
        state = self._states.get(job_id)
        if state is None:
            with self._store.connection() as conn:
                state = self._load_state(conn, job_id)
            self._states[job_id] = state

        was_truncated = state.truncated
        for event in events:
            line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            size = len(line.encode("utf-8"))
            state.events_count += 1
            if state.truncated:
                continue
            if state.stored_bytes + state.buffered_bytes + size > self._max_transcript_bytes:
                state.truncated = True
                continue
            state.lines.append((line, size))

        should_flush = bool(state.lines) and (
            len(state.lines) >= self._flush_every
            or now - state.last_flush >= self._flush_interval
        )
        # Świeże obcięcie zapisujemy od razu; po nim licznik odświeżamy
        # co najwyżej raz na flush_interval (nawet gdy bufor jest pusty).
        if state.truncated and (
            not was_truncated or now - state.last_flush >= self._flush_interval
        ):
            should_flush = True

        if should_flush:
            self._flush(job_id, state)
        return state.truncated

    def flush_events(self, job_id: str) -> None:
        """Zapisz wszystkie eventy z bufora wskazanego joba."""
        state = self._states.get(job_id)
        if state is not None:
            self._flush(job_id, state)

    def interrupt_active(self, *, now: float | None = None) -> int:
        """Oznacz ``queued``/``running`` jako ``interrupted``; zwróć liczbę.

        Wywoływane przy starcie aplikacji (recovery). Częściowy transkrypt
        pozostaje w ``job_events``.
        """
        finished_at = time.time() if now is None else now
        with self._store.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE jobs
                   SET status = ?,
                       error_code = COALESCE(error_code, ?),
                       error_msg = COALESCE(error_msg, ?),
                       finished_at = COALESCE(finished_at, ?)
                 WHERE status IN (?, ?)
                """,
                (
                    JobStatus.INTERRUPTED.value,
                    "interrupted",
                    "Service restarted before job completion",
                    finished_at,
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                ),
            )
            count = cursor.rowcount
        if count:
            logger.info("Marked %d active job(s) as interrupted", count)
        return count

    # ── Internal ────────────────────────────────────────────────────────

    def _load_state(
        self, conn: sqlite3.Connection, job_id: str
    ) -> _TranscriptBuffer:
        """Odtwórz liczniki transkryptu z DB (przy pierwszym evencie)."""
        job_row = conn.execute(
            "SELECT events_count, transcript_truncated FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if job_row is None:
            raise StoreError(f"Job not found in store: {job_id}")

        # The Python limit is in UTF-8 bytes, so measure bytes rather than
        # Unicode characters (SQLite ``LENGTH(TEXT)`` counts characters).
        event_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last_seq, "
            "COALESCE(SUM(LENGTH(CAST(event_json AS BLOB))), 0) AS stored_bytes "
            "FROM job_events WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return _TranscriptBuffer(
            events_count=int(job_row["events_count"]),
            last_seq=int(event_row["last_seq"]),
            stored_bytes=int(event_row["stored_bytes"]),
            truncated=bool(job_row["transcript_truncated"]),
        )

    def _flush(self, job_id: str, state: _TranscriptBuffer) -> None:
        """Zapisz bufor i zaktualizuj licznik/flagę w wierszu joba."""
        if not state.lines and not state.truncated:
            return

        with self._store.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for line, size in state.lines:
                    state.last_seq += 1
                    state.stored_bytes += size
                    conn.execute(
                        "INSERT INTO job_events(job_id, seq, event_json) "
                        "VALUES (?, ?, ?)",
                        (job_id, state.last_seq, line),
                    )
                # Truncation stops persisting events but the counter must keep
                # counting everything the job produced: never move it backwards.
                conn.execute(
                    "UPDATE jobs SET events_count = MAX(events_count, ?), "
                    "transcript_truncated = ? WHERE id = ?",
                    (state.events_count, int(state.truncated), job_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        state.lines.clear()
        state.last_flush = time.monotonic()

    def _ensure_session(self, conn: sqlite3.Connection, session_id: str) -> None:
        """Zapisz metadane sesji, jeśli resolver je udostępnia."""
        if self._session_provider is None:
            return
        info = self._session_provider(session_id)
        if info is None:
            return
        _upsert_session(conn, info)

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        """Zbuduj ``Job`` z wiersza DB (transkrypt ładowany osobno)."""
        try:
            attachments = json.loads(row["attachments_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            attachments = []
        try:
            status = JobStatus(row["status"])
        except ValueError:
            logger.warning("Nieznany status joba w DB: %s", row["status"])
            status = JobStatus.FAILED

        return Job(
            session_id=row["session_id"],
            message=row["message"],
            attachments=attachments if isinstance(attachments, list) else [],
            job_id=row["id"],
            status=status,
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            result_text=row["result_text"],
            error_code=row["error_code"],
            error_message=row["error_msg"],
            question=row["question"],
            events_count=int(row["events_count"]),
            transcript_truncated=bool(row["transcript_truncated"]),
            idempotency_key=row["idempotency_key"],
            one_run_id=row["one_run_id"] if "one_run_id" in row.keys() else None,
            graph_id=row["graph_id"] if "graph_id" in row.keys() else None,
            transcript=[],
            transcript_loaded=False,
        )
