# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path

import pytest

from one.core.transcript_journal import (
    MAX_LINE_CHARS,
    PAGE_MAX_ROWS,
    TranscriptJournal,
)


def _all_rows(journal: TranscriptJournal) -> list[dict]:
    rows: list[dict] = []
    page = journal.tail_page(PAGE_MAX_ROWS)
    while True:
        rows = page["rows"] + rows
        if not page["hasMoreBefore"] or not page["rows"]:
            return rows
        page = journal.page_before(page["prevCursor"], PAGE_MAX_ROWS)


def test_open_block_accepts_deltas_and_close_freezes_it() -> None:
    journal = TranscriptJournal()
    block = journal.open_block("assistant", "hello")
    journal.append_delta(block, " world")
    journal.append_delta(block, "!")
    assert journal.tail_page()["rows"][-1]["text"] == "hello world!"
    journal.close_block(block)
    with pytest.raises(ValueError):
        journal.append_delta(block, "late")
    assert journal.tail_page()["rows"][-1]["text"] == "hello world!"
    journal.close()


def test_pages_are_bounded_cursor_stable_and_round_trip() -> None:
    journal = TranscriptJournal()
    for index in range(60):
        journal.append_block("user", "\n".join(f"line-{index}-{row}" for row in range(5)))
    tail = journal.tail_page(20)
    assert 0 < len(tail["rows"]) <= 20
    assert tail["hasMoreBefore"] is True
    assert tail["hasMoreAfter"] is False
    seen = [row["id"] for row in tail["rows"]]
    page = tail
    while page["hasMoreBefore"]:
        page = journal.page_before(page["prevCursor"], 20)
        assert 0 < len(page["rows"]) <= 20
        assert len(json.dumps(page).encode("utf-8")) < 17 * 1024
        seen = [row["id"] for row in page["rows"]] + seen
    assert len(seen) == len(set(seen)) == 300
    # Forward paging from the oldest page returns the next chunk in order.
    forward = journal.page_after(page["nextCursor"], 20)
    assert forward["rows"][0]["id"] == seen[20]
    assert forward["hasMoreAfter"] is True
    assert [row["id"] for row in forward["rows"]] == seen[20:40]
    with pytest.raises(ValueError):
        journal.page_before("bogus", 10)
    journal.close()


def test_live_open_block_extends_tail_and_forward_cursor_sees_new_rows() -> None:
    journal = TranscriptJournal()
    journal.append_block("user", "earlier")
    block = journal.open_block("assistant", "first")
    first = journal.tail_page(10)
    assert first["rows"][-1]["text"] == "first"
    tail_cursor = first["nextCursor"]
    # Growing the same row is visible through a fresh tail page.
    journal.append_delta(block, " second")
    refreshed = journal.tail_page(10)
    assert refreshed["rows"][-1]["text"] == "first second"
    assert refreshed["revision"] > first["revision"]
    # A newline creates a new row that a forward cursor returns.
    journal.append_delta(block, "\nnext line")
    newer = journal.page_after(tail_cursor, 10)
    assert newer["rows"]
    assert newer["rows"][-1]["kind"] == "assistant"
    assert newer["rows"][-1]["text"] == "next line"
    assert newer["hasMoreAfter"] is False
    journal.close()


def test_long_logical_line_is_split_deterministically() -> None:
    journal = TranscriptJournal()
    body = "x" * (MAX_LINE_CHARS * 2 + 5)
    journal.append_block("tool_result", body)
    rows = journal.tail_page(PAGE_MAX_ROWS)["rows"]
    assert all(len(row["text"]) <= MAX_LINE_CHARS for row in rows)
    assert "".join(row["text"] for row in rows) == body
    journal.close()


def test_sanitization_and_allowlisted_metadata() -> None:
    journal = TranscriptJournal()
    block = journal.open_block(
        "tool",
        "run \x1b[31mred\x1b[0m token=abc123",
        {"links": [{"row": 0, "token": "t1", "label": "[view]", "action": "open_evidence_link", "target": "ev:1"}],
         "args": {"command": "secret"}, "evidence": "raw-payload"},
    )
    row = journal.tail_page()["rows"][0]
    assert "\x1b" not in row["text"]
    assert "abc123" in row["text"] or "<REDACTED>" in row["text"]
    assert row["links"] and row["links"][0]["token"] == "t1"
    with pytest.raises(ValueError):
        journal.open_block("bogus", "x")
    journal.close()


def test_ephemeral_and_durable_sidecar_lifecycle(tmp_path: Path) -> None:
    ephemeral = TranscriptJournal()
    path = ephemeral.path
    ephemeral.append_block("status", "ephemeral")
    assert path.exists()
    ephemeral.close()
    assert not path.exists()

    session_file = str(tmp_path / "session.jsonl")
    durable = TranscriptJournal(session_file)
    durable.append_block("user", "persisted")
    assert durable.durable is True
    assert durable.path.stat().st_mode & 0o777 == 0o600
    durable.close()
    reopened = TranscriptJournal(session_file)
    assert reopened.tail_page()["rows"][0]["text"] == "persisted"
    reopened.close()


def test_symlink_sidecar_is_rejected(tmp_path: Path) -> None:
    session_file = tmp_path / "session.jsonl"
    target = tmp_path / "target"
    target.write_text("", encoding="utf-8")
    link = Path(str(session_file) + ".transcript")
    link.symlink_to(target)
    with pytest.raises(ValueError):
        TranscriptJournal(str(session_file))


def test_append_delta_updates_only_changed_rows_and_merges_links() -> None:
    journal = TranscriptJournal()
    block = journal.open_block("tool", "line0", {"tool": "read"})
    journal.append_delta(block, "\nline1")
    journal.append_delta(block, " more")
    removed = journal._db.execute("SELECT COUNT(*) FROM rows WHERE block_id=?", (block,)).fetchone()[0]
    assert removed == 2
    journal.update_meta(block, {"links": [{"row": 0, "token": "a", "action": "open_evidence_link", "target": "ev:1"}]})
    journal.update_meta(block, {"links": [{"row": 1, "token": "b", "action": "open_agent_link", "target": "agent:x"}]})
    rows = journal.tail_page()["rows"]
    assert any(row["links"] and row["links"][0]["token"] == "a" for row in rows)
    assert any(row["links"] and row["links"][0]["token"] == "b" for row in rows)
    journal.close()


def test_session_delete_removes_transcript_sidecar(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.create(str(tmp_path), str(tmp_path))
    manager._rewrite()
    sidecar = Path(str(manager.session_file) + ".transcript")
    sidecar.write_text("", encoding="utf-8")
    Path(str(sidecar) + "-wal").write_text("", encoding="utf-8")
    SessionManager.delete(manager.session_file, str(tmp_path))
    assert not sidecar.exists()
    assert not Path(str(sidecar) + "-wal").exists()
