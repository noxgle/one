"""Private, disk-backed display journal for the main TUI transcript.

The journal is a presentation sidecar only.  It never enters provider context,
never replaces the durable session JSONL, and stores only sanitized, bounded
display text (never raw tool arguments, evidence payloads, or credentials).

The shape mirrors ``SubagentHistory``: append-only blocks with monotonic IDs,
bounded pages returned with a stable cursor, and an open block for streamed
assistant/thinking text so deltas extend one block instead of rebuilding a
buffer.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any

from one.core.persistence import ensure_private_file
from one.core.provider_login import _redact_credentials
from one.tools.common import sanitize_display_text

MAX_LINE_CHARS = 2048
MAX_BLOCK_CHARS = 64 * 1024
PAGE_MAX_ROWS = 200
PAGE_MAX_BYTES = 16 * 1024
MAX_LINKS_PER_BLOCK = 32

_BLOCK_KINDS = frozenset(
    {
        "user",
        "assistant",
        "thinking",
        "tool",
        "tool_result",
        "status",
        "compaction",
        "bash",
        "custom",
    }
)


def _encode_cursor(block_id: int, row_index: int) -> str:
    return f"{int(block_id)}:{int(row_index)}"


def _decode_cursor(cursor: Any) -> tuple[int, int]:
    if not isinstance(cursor, str) or ":" not in cursor:
        raise ValueError("Invalid transcript cursor")
    left, _, right = cursor.partition(":")
    try:
        block_id = int(left)
        row_index = int(right)
    except ValueError as error:
        raise ValueError("Invalid transcript cursor") from error
    if block_id < 1 or row_index < 0:
        raise ValueError("Invalid transcript cursor")
    return block_id, row_index


class TranscriptJournal:
    """Bounded-memory SQLite journal of sanitized display blocks."""

    def __init__(self, session_file: str | None = None) -> None:
        self._closed = False
        self._temporary = None if session_file else tempfile.TemporaryDirectory(prefix="one-transcript-")
        self.path = (
            Path(session_file + ".transcript")
            if session_file
            else Path(self._temporary.name) / "transcript"
        )
        if self.path.is_symlink():
            raise ValueError("Invalid transcript journal sidecar")
        self._lock = threading.RLock()
        ensure_private_file(self.path)
        self.path.touch(mode=0o600, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        ensure_private_file(self.path)
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self._db.close()
            self._closed = True
            raise ValueError("Unsupported transcript journal version")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0,
                body TEXT NOT NULL,
                meta TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS rows (
                block_id INTEGER NOT NULL,
                row_index INTEGER NOT NULL,
                text TEXT NOT NULL,
                PRIMARY KEY (block_id, row_index)
            );
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT OR IGNORE INTO state(key, value) VALUES ('revision', '0');
            PRAGMA user_version=1;
            """
        )
        self._db.commit()
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass
        self.durable = session_file is not None

    @staticmethod
    def safe(value: Any) -> str:
        return _redact_credentials(sanitize_display_text(str(value or "")))

    @staticmethod
    def _normalize_kind(kind: str) -> str:
        normalized = str(kind or "").strip().lower()
        if normalized not in _BLOCK_KINDS:
            raise ValueError(f"Invalid transcript block kind: {kind!r}")
        return normalized

    @staticmethod
    def _normalize_meta(meta: Any) -> dict[str, Any]:
        if not isinstance(meta, dict):
            return {}
        allowed = {"links", "role", "tool", "status", "evidenceId", "agentSessionId", "label"}
        clean: dict[str, Any] = {}
        for key, value in meta.items():
            if key not in allowed:
                continue
            if key == "links":
                links: list[dict[str, str]] = []
                if isinstance(value, list):
                    for item in value[:MAX_LINKS_PER_BLOCK]:
                        if not isinstance(item, dict):
                            continue
                        row = item.get("row", 0)
                        if not isinstance(row, int) or isinstance(row, bool) or row < 0:
                            row = 0
                        token = TranscriptJournal.safe(item.get("token", ""))[:256]
                        label = TranscriptJournal.safe(item.get("label", "[view]"))[:64]
                        action = TranscriptJournal.safe(item.get("action", ""))[:64]
                        target = TranscriptJournal.safe(item.get("target", ""))[:512]
                        if not token or not action:
                            continue
                        links.append(
                            {
                                "row": row,
                                "token": token,
                                "label": label or "[view]",
                                "action": action,
                                "target": target,
                            }
                        )
                clean["links"] = links
            elif isinstance(value, (str, int, float, bool)) or value is None:
                clean[key] = TranscriptJournal.safe(value)[:512] if isinstance(value, str) else value
        return clean

    def _bump_revision(self) -> int:
        row = self._db.execute("SELECT value FROM state WHERE key='revision'").fetchone()
        revision = int(row[0]) + 1 if row else 1
        self._db.execute(
            "INSERT INTO state(key, value) VALUES ('revision', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(revision),),
        )
        return revision

    def revision(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT value FROM state WHERE key='revision'").fetchone()
            return int(row[0]) if row else 0

    def block_text(self, block_id: int) -> str:
        with self._lock:
            row = self._db.execute("SELECT body FROM blocks WHERE id=?", (block_id,)).fetchone()
            return str(row[0]) if row else ""

    def block_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM blocks").fetchone()[0])

    def state_get(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM state WHERE key=?", (str(key),)).fetchone()
            return str(row[0]) if row else None

    def state_set(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)),
            )

    def last_row(self, block_id: int) -> int:
        """Return the final row index currently stored for a block."""
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(MAX(row_index), 0) FROM rows WHERE block_id=?", (block_id,)
            ).fetchone()
            return int(row[0]) if row else 0

    @staticmethod
    def _truncate_bytes(text: str, limit: int) -> str:
        encoded = text.encode("utf-8")
        if len(encoded) <= limit:
            return text
        return encoded[:limit].decode("utf-8", "ignore")

    @staticmethod
    def _split_body(body: str) -> list[str]:
        if body == "":
            return []
        rows: list[str] = []
        for line in body.split("\n"):
            if len(line) <= MAX_LINE_CHARS:
                rows.append(line)
                continue
            for start in range(0, len(line), MAX_LINE_CHARS):
                rows.append(line[start : start + MAX_LINE_CHARS])
        return rows or [""]

    def _rebuild_rows(self, block_id: int, body: str) -> None:
        self._db.execute("DELETE FROM rows WHERE block_id=?", (block_id,))
        rows = self._split_body(body)
        self._db.executemany(
            "INSERT INTO rows(block_id, row_index, text) VALUES (?,?,?)",
            [(block_id, index, text) for index, text in enumerate(rows)],
        )

    def _append_rows(self, block_id: int, old_body: str, new_body: str) -> None:
        """Append only rows that the new delta added or extended."""
        old_rows = self._split_body(old_body)
        new_rows = self._split_body(new_body)
        if not old_rows:
            self._db.executemany(
                "INSERT OR REPLACE INTO rows(block_id, row_index, text) VALUES (?,?,?)",
                [(block_id, index, text) for index, text in enumerate(new_rows)],
            )
            return
        # The last old row may have grown; earlier rows are immutable because
        # _split_body boundaries depend only on preceding characters.
        changed_index = len(old_rows) - 1
        if changed_index < len(new_rows) and new_rows[changed_index] != old_rows[changed_index]:
            self._db.execute(
                "INSERT OR REPLACE INTO rows(block_id, row_index, text) VALUES (?,?,?)",
                (block_id, changed_index, new_rows[changed_index]),
            )
        for index in range(len(old_rows), len(new_rows)):
            self._db.execute(
                "INSERT OR REPLACE INTO rows(block_id, row_index, text) VALUES (?,?,?)",
                (block_id, index, new_rows[index]),
            )

    def open_block(self, kind: str, text: str = "", meta: dict[str, Any] | None = None) -> int:
        kind = self._normalize_kind(kind)
        body = self._truncate_bytes(self.safe(text), MAX_BLOCK_CHARS)
        meta_json = json.dumps(self._normalize_meta(meta), ensure_ascii=False, separators=(",", ":"))
        with self._lock, self._db:
            revision = self._bump_revision()
            cursor = self._db.execute(
                "INSERT INTO blocks(kind, state, revision, body, meta) VALUES (?,?,?,?,?)",
                (kind, "open", revision, body, meta_json),
            )
            block_id = int(cursor.lastrowid)
            self._rebuild_rows(block_id, body)
            return block_id

    def append_block(self, kind: str, text: str, meta: dict[str, Any] | None = None) -> int:
        block_id = self.open_block(kind, text, meta)
        self.close_block(block_id)
        return block_id

    def append_delta(self, block_id: int, delta: str, meta: dict[str, Any] | None = None) -> None:
        clean = self.safe(delta)
        if not clean and meta is None:
            return
        with self._lock, self._db:
            row = self._db.execute("SELECT state, body, meta FROM blocks WHERE id=?", (block_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown transcript block")
            if row[0] != "open":
                raise ValueError("Transcript block is closed")
            old_body = row[1]
            body = old_body + clean
            truncated = len(body.encode("utf-8")) > MAX_BLOCK_CHARS
            if truncated:
                marker = "\n[display truncated]"
                room = max(0, MAX_BLOCK_CHARS - len(marker.encode("utf-8")))
                body = body.encode("utf-8")[:room].decode("utf-8", "ignore") + marker
            merged_meta = self._normalize_meta(json.loads(row[2] or "{}"))
            if meta:
                merged_meta.update(self._normalize_meta(meta))
            revision = self._bump_revision()
            self._db.execute(
                "UPDATE blocks SET body=?, meta=?, revision=? WHERE id=?",
                (body, json.dumps(merged_meta, ensure_ascii=False, separators=(",", ":")), revision, block_id),
            )
            if truncated:
                self._rebuild_rows(block_id, body)
            else:
                self._append_rows(block_id, old_body, body)

    def update_meta(self, block_id: int, meta: dict[str, Any]) -> None:
        with self._lock, self._db:
            row = self._db.execute("SELECT meta FROM blocks WHERE id=?", (block_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown transcript block")
            merged = self._normalize_meta(json.loads(row[0] or "{}"))
            incoming = self._normalize_meta(meta)
            old_links = merged.get("links", [])
            new_links = incoming.pop("links", None)
            merged.update(incoming)
            if new_links is not None:
                combined = list(old_links)
                seen = {(link.get("row"), link.get("token"), link.get("action"), link.get("target")) for link in old_links}
                for link in new_links:
                    key = (link.get("row"), link.get("token"), link.get("action"), link.get("target"))
                    if key not in seen:
                        combined.append(link)
                        seen.add(key)
                merged["links"] = combined[:MAX_LINKS_PER_BLOCK]
            revision = self._bump_revision()
            self._db.execute(
                "UPDATE blocks SET meta=?, revision=? WHERE id=?",
                (json.dumps(merged, ensure_ascii=False, separators=(",", ":")), revision, block_id),
            )

    def set_body(self, block_id: int, text: str, meta: dict[str, Any] | None = None) -> None:
        body = self._truncate_bytes(self.safe(text), MAX_BLOCK_CHARS)
        with self._lock, self._db:
            row = self._db.execute("SELECT meta FROM blocks WHERE id=?", (block_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown transcript block")
            merged = self._normalize_meta(json.loads(row[0] or "{}"))
            if meta:
                incoming = self._normalize_meta(meta)
                new_links = incoming.pop("links", None)
                merged.update(incoming)
                if new_links is not None:
                    merged["links"] = new_links
            revision = self._bump_revision()
            self._db.execute(
                "UPDATE blocks SET body=?, meta=?, revision=? WHERE id=?",
                (body, json.dumps(merged, ensure_ascii=False, separators=(",", ":")), revision, block_id),
            )
            self._rebuild_rows(block_id, body)

    def close_block(self, block_id: int) -> None:
        with self._lock, self._db:
            revision = self._bump_revision()
            self._db.execute("UPDATE blocks SET state='complete', revision=? WHERE id=?", (revision, block_id))

    def delete_block(self, block_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM rows WHERE block_id=?", (block_id,))
            self._db.execute("DELETE FROM blocks WHERE id=?", (block_id,))
            self._bump_revision()

    def delete_open_blocks(self, kind: str | None = None) -> int:
        with self._lock, self._db:
            if kind is None:
                rows = self._db.execute("SELECT id FROM blocks WHERE state='open'").fetchall()
            else:
                rows = self._db.execute("SELECT id FROM blocks WHERE state='open' AND kind=?", (kind,)).fetchall()
            ids = [int(row[0]) for row in rows]
            for block_id in ids:
                self._db.execute("DELETE FROM rows WHERE block_id=?", (block_id,))
                self._db.execute("DELETE FROM blocks WHERE id=?", (block_id,))
            if ids:
                self._bump_revision()
            return len(ids)

    def clear(self) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM rows")
            self._db.execute("DELETE FROM blocks")
            self._bump_revision()

    def _row_dto(self, block_id: int, kind: str, row_index: int, text: str, meta: dict[str, Any]) -> dict[str, Any]:
        links = [
            {
                "token": item.get("token", ""),
                "label": item.get("label", "[view]"),
                "action": item.get("action", ""),
                "target": item.get("target", ""),
            }
            for item in meta.get("links", [])
            if isinstance(item, dict) and item.get("row") == row_index
        ]
        return {
            "id": f"b{block_id}:{row_index}",
            "blockId": block_id,
            "row": row_index,
            "kind": kind,
            "text": text,
            "links": links,
        }

    def _fetch_rows(
        self,
        *,
        before: tuple[int, int] | None = None,
        after: tuple[int, int] | None = None,
        limit: int = 80,
        width: int | None = None,  # noqa: ARG002 - rows are width-independent logical lines
    ) -> dict[str, Any]:
        """Return one bounded page of rows in ascending display order.

        ``prevCursor``/``nextCursor`` always point at the first/last returned
        row so the caller can fetch older rows with ``page_before(prevCursor)``
        and newer rows with ``page_after(nextCursor)`` regardless of which
        direction produced the page.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= PAGE_MAX_ROWS:
            raise ValueError("Invalid transcript page limit")
        with self._lock:
            revision = self.revision()
            if before is not None:
                query = (
                    "SELECT block_id, row_index, text FROM rows "
                    "WHERE (block_id < ?) OR (block_id = ? AND row_index < ?) "
                    "ORDER BY block_id DESC, row_index DESC LIMIT ?"
                )
                params: tuple[Any, ...] = (before[0], before[0], before[1], limit + 1)
                direction = "before"
            elif after is not None:
                query = (
                    "SELECT block_id, row_index, text FROM rows "
                    "WHERE (block_id > ?) OR (block_id = ? AND row_index > ?) "
                    "ORDER BY block_id ASC, row_index ASC LIMIT ?"
                )
                params = (after[0], after[0], after[1], limit + 1)
                direction = "after"
            else:
                query = (
                    "SELECT block_id, row_index, text FROM rows "
                    "ORDER BY block_id DESC, row_index DESC LIMIT ?"
                )
                params = (limit + 1,)
                direction = "tail"
            fetched = self._db.execute(query, params).fetchall()
            has_more = len(fetched) > limit
            fetched = fetched[:limit]
            block_ids = sorted({int(row[0]) for row in fetched})
            blocks: dict[int, tuple[str, dict[str, Any]]] = {}
            if block_ids:
                placeholders = ",".join("?" for _ in block_ids)
                blocks = {
                    int(row[0]): (str(row[1]), json.loads(row[2] or "{}"))
                    for row in self._db.execute(
                        f"SELECT id, kind, meta FROM blocks WHERE id IN ({placeholders})", block_ids
                    ).fetchall()
                }
            rows: list[dict[str, Any]] = []
            used = 0
            for block_id, row_index, text in fetched:
                kind, meta = blocks.get(int(block_id), ("status", {}))
                dto = self._row_dto(int(block_id), kind, int(row_index), str(text), meta)
                size = len(json.dumps(dto, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if rows and used + size > PAGE_MAX_BYTES:
                    has_more = True
                    break
                rows.append(dto)
                used += size
            if direction in {"before", "tail"}:
                rows.reverse()
            if direction == "before":
                has_more_before = has_more
                has_more_after = bool(rows) and self._has_rows_after(rows[-1], limit=1)
            elif direction == "after":
                has_more_after = has_more
                has_more_before = bool(rows) and self._has_rows_before(rows[0], limit=1)
            else:
                has_more_before = bool(rows) and self._has_rows_before(rows[0], limit=1)
                has_more_after = False
            return {
                "revision": revision,
                "rows": rows,
                "prevCursor": _encode_cursor(rows[0]["blockId"], rows[0]["row"]) if rows else None,
                "nextCursor": _encode_cursor(rows[-1]["blockId"], rows[-1]["row"]) if rows else None,
                "hasMoreBefore": bool(has_more_before),
                "hasMoreAfter": bool(has_more_after),
            }

    def _has_rows_before(self, row: dict[str, Any], limit: int = 1) -> bool:
        found = self._db.execute(
            "SELECT 1 FROM rows WHERE (block_id < ?) OR (block_id = ? AND row_index < ?) LIMIT ?",
            (row["blockId"], row["blockId"], row["row"], limit),
        ).fetchone()
        return found is not None

    def _has_rows_after(self, row: dict[str, Any], limit: int = 1) -> bool:
        found = self._db.execute(
            "SELECT 1 FROM rows WHERE (block_id > ?) OR (block_id = ? AND row_index > ?) LIMIT ?",
            (row["blockId"], row["blockId"], row["row"], limit),
        ).fetchone()
        return found is not None

    def tail_page(self, limit: int = 80, width: int | None = None, cursor: str | None = None) -> dict[str, Any]:
        """Return the newest rows, optionally only after a known cursor.

        The cursor lets the TUI poll for deltas without repaging history it
        already holds; an unknown/stale cursor falls back to the normal tail.
        """
        page = self._fetch_rows(limit=limit, width=width)
        if not isinstance(cursor, str) or not cursor:
            return page
        try:
            decoded = _decode_cursor(cursor)
        except ValueError:
            return page
        rows = [row for row in page["rows"] if (int(row["blockId"]), int(row["row"])) >= decoded]
        if rows:
            page["rows"] = rows
            page["prevCursor"] = _encode_cursor(rows[0]["blockId"], rows[0]["row"])
        return page

    def page_before(self, cursor: str, limit: int = 80, width: int | None = None) -> dict[str, Any]:
        return self._fetch_rows(before=_decode_cursor(cursor), limit=limit, width=width)

    def page_after(self, cursor: str, limit: int = 80, width: int | None = None) -> dict[str, Any]:
        return self._fetch_rows(after=_decode_cursor(cursor), limit=limit, width=width)

    def row_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM rows").fetchone()[0])

    def __del__(self) -> None:
        if hasattr(self, "_db") and not self._closed:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._db.close()
        if self._temporary is not None:
            self._temporary.cleanup()
