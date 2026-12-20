# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from one.core.session_manager import SESSION_NAME_MAX_CHARS, SessionManager, normalize_session_name


@pytest.mark.parametrize("existing", [False, True])
def test_v2_transaction_write_failure_preserves_session(tmp_path: Path, monkeypatch, existing: bool):
    from one.core import persistence

    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    if existing:
        sm.append_message({"role": "user", "content": "kept"})
    path = Path(sm.session_file)
    original = path.read_bytes() if existing else None
    entries = list(sm.get_entries())
    leaf = sm.get_leaf_id()
    context = sm.build_session_context()

    def fail_write(fd, data):
        os.write(fd, data[:10])
        raise OSError("injected write failure")

    monkeypatch.setattr(persistence, "_write_all", fail_write)
    with pytest.raises(OSError, match="injected write failure"):
        sm.append_compaction("summary", leaf or "root", 10, summary_schema="v2", transactional_v2=True)
    assert sm.get_entries() == entries
    assert sm.get_leaf_id() == leaf
    if leaf:
        assert sm.get_entry(leaf) == entries[-1]
    assert sm.build_session_context() == context
    if existing:
        assert path.read_bytes() == original
        reopened = SessionManager.open(str(path))
        assert reopened.get_entries() == entries
        assert reopened.get_leaf_id() == leaf
        assert reopened.build_session_context() == context
    else:
        assert not path.exists()


@pytest.mark.parametrize("persistent", [False, True])
def test_v2_transaction_commit_is_detached_and_reloadable(tmp_path: Path, persistent: bool):
    sm = (SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
          if persistent else SessionManager.in_memory(str(tmp_path)))
    kept = sm.append_message({"role": "user", "content": "kept"})
    details = {"nested": ["original"]}
    entry = sm.append_compaction("summary", kept, 10, details=details, summary_schema="v2",
                                 transactional_v2=True)
    assert isinstance(entry, dict)
    assert entry["id"] == sm.get_leaf_id()
    assert entry["timestamp"]
    assert entry["parentId"] == kept
    details["nested"].append("input mutation")
    entry["details"]["nested"].append("returned mutation")
    assert sm.get_entry(entry["id"])["details"] == {"nested": ["original"]}
    assert [m["content"] for m in sm.build_session_context()["messages"]] == ["summary", "kept"]
    if persistent:
        path = Path(sm.session_file)
        assert path.stat().st_mode & 0o777 == 0o600
        reopened = SessionManager.open(str(path))
        assert reopened.get_leaf_id() == entry["id"]
        assert reopened.get_entry(entry["id"]) == sm.get_entry(entry["id"])
        assert reopened.build_session_context() == sm.build_session_context()


def test_v2_transaction_requires_v2_schema(tmp_path: Path):
    sm = SessionManager.in_memory(str(tmp_path))
    with pytest.raises(ValueError, match="requires summary_schema"):
        sm.append_compaction("summary", "root", 10, transactional_v2=True)
    assert sm.get_entries() == []


def test_v2_transaction_preserves_unparsed_disk_content(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    kept = sm.append_message({"role": "user", "content": "kept"})
    path = Path(sm.session_file)
    original = path.read_bytes() + b"unknown data without newline"
    path.write_bytes(original)
    entry = sm.append_compaction("summary", kept, 10, summary_schema="v2", transactional_v2=True)
    assert isinstance(entry, dict)
    assert path.read_bytes().startswith(original + b"\n")
    assert SessionManager.open(str(path)).get_leaf_id() == entry["id"]


def test_session_append_and_context(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_model_change("openai", "gpt-4.1")
    sm.append_thinking_level_change("medium")
    sm.append_message({"role": "user", "content": "hello"})
    sm.append_message({"role": "assistant", "content": [{"type": "text", "text": "hi"}], "provider": "openai", "model": "gpt-4.1"})

    ctx = sm.build_session_context()
    assert ctx["thinkingLevel"] == "medium"
    assert ctx["model"]["provider"] == "openai"
    assert len(ctx["messages"]) == 2


def test_migrate_v1_to_v4(tmp_path: Path):
    session_file = tmp_path / "legacy.jsonl"
    lines = [
        json.dumps({"type": "session", "id": "s1", "timestamp": "2020-01-01T00:00:00Z", "cwd": str(tmp_path)}),
        json.dumps({"type": "message", "timestamp": "2020-01-01T00:00:01Z", "message": {"role": "hookMessage", "content": "x"}}),
    ]
    session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sm = SessionManager.open(str(session_file), str(tmp_path))
    entries = sm.get_entries()
    assert entries[0]["message"]["role"] == "custom"
    assert sm.get_header()["version"] == 4


def test_migrate_persists_upgrade_to_disk(tmp_path: Path):
    session_file = tmp_path / "legacy.jsonl"
    lines = [
        json.dumps({"type": "session", "id": "s1", "timestamp": "2020-01-01T00:00:00Z", "cwd": str(tmp_path)}),
        json.dumps({"type": "message", "timestamp": "2020-01-01T00:00:01Z", "message": {"role": "hookMessage", "content": "x"}}),
    ]
    session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    SessionManager.open(str(session_file), str(tmp_path))

    on_disk = [json.loads(x) for x in session_file.read_text(encoding="utf-8").splitlines()]
    assert on_disk[0]["version"] == 4
    assert on_disk[1]["message"]["role"] == "custom"
    # Re-opening an already-migrated file must stay at v4 and not re-migrate.
    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert sm.get_header()["version"] == 4


def test_migrate_v3_backfills_ids_and_normalizes_timestamps(tmp_path: Path):
    session_file = tmp_path / "v3.jsonl"
    lines = [
        json.dumps({"type": "session", "version": 3, "id": "s1", "timestamp": "2020-01-01T00:00:00Z", "cwd": str(tmp_path)}),
        json.dumps({"type": "message", "id": "m1", "parentId": None, "timestamp": 1577836800000, "message": {"role": "user", "content": "x"}}),
        json.dumps({"type": "message", "parentId": "m1", "timestamp": "2020-01-02T00:00:00Z", "message": {"role": "assistant", "content": "y"}}),
    ]
    session_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert sm.get_header()["version"] == 4
    entries = sm.get_entries()
    assert entries[0]["timestamp"].endswith("Z")  # int ms timestamp normalized
    assert entries[1]["id"]  # missing id backfilled
    assert entries[1]["parentId"] == "m1"


def _write_session(tmp_path: Path, name: str, entries: list[object]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(x) for x in entries) + "\n", encoding="utf-8")
    return path


def test_load_backfills_ids_on_version4_file_with_foreign_rows(tmp_path: Path):
    """Issue #58: a file that advertises version 4 must still be repaired.

    The id backfill used to be gated on the header version, so a version-4
    header plus rows appended by another writer crashed with ``KeyError: 'id'``
    in ``_reindex()`` and made the session permanently unresumable.
    """
    session_file = _write_session(
        tmp_path,
        "poisoned.jsonl",
        [
            {"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32.394217Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m-1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi", "timestamp": "2026-12-18T19:40:33Z"}},
            {"role": "assistant", "message": "ok"},  # no id/type/timestamp
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))

    entries = sm.get_entries()
    assert len(entries) == 2
    assert entries[1]["id"]
    assert entries[1]["parentId"] == entries[0]["id"]
    assert entries[1]["timestamp"].endswith("Z")
    # The appended row stays reachable from the leaf instead of crashing the load.
    assert [e["id"] for e in sm.get_branch()] == [entries[0]["id"], entries[1]["id"]]
    # It is not a well-formed message entry, so it never becomes provider context.
    assert [m["content"] for m in sm.build_session_context()["messages"]] == ["hi"]


def test_load_survives_message_entry_with_non_object_payload(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """Same malformed-row class one level deeper: the payload itself is wrong."""
    session_file = _write_session(
        tmp_path,
        "bad-payload.jsonl",
        [
            {"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi"}},
            {"type": "message", "id": "m2", "parentId": "m1", "timestamp": "2026-12-18T19:40:34Z", "message": "plain text"},
            {"type": "message", "id": "m3", "parentId": "m2", "timestamp": "2026-12-18T19:40:35Z"},
        ],
    )

    with caplog.at_level("WARNING"):
        sm = SessionManager.open(str(session_file), str(tmp_path))
        context = sm.build_session_context()

    assert len(sm.get_entries()) == 3
    assert [m["content"] for m in context["messages"]] == ["hi"]  # used to raise AttributeError/KeyError
    assert "non-object payload" in caplog.text


def test_load_repair_is_persisted_and_idempotent(tmp_path: Path):
    """The repair runs once; re-opening a repaired file must not churn it."""
    session_file = _write_session(
        tmp_path,
        "poisoned.jsonl",
        [
            {"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m-1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi"}},
            {"role": "assistant", "message": "ok"},
        ],
    )

    SessionManager.open(str(session_file), str(tmp_path))
    first = session_file.read_text(encoding="utf-8")
    rows = [json.loads(x) for x in first.splitlines()]
    assert rows[0]["version"] == 4
    assert rows[2]["id"] and rows[2]["parentId"] == rows[1]["id"] and rows[2]["timestamp"]

    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert session_file.read_text(encoding="utf-8") == first  # no second rewrite
    assert len(sm.get_entries()) == 2


def test_healthy_session_load_never_rewrites(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    sm.append_message({"role": "assistant", "content": "b"})
    path = Path(sm.session_file)
    before = path.read_text(encoding="utf-8")

    SessionManager.open(str(path), str(tmp_path / "sessions"))
    assert path.read_text(encoding="utf-8") == before


def test_load_backfills_missing_header_id(tmp_path: Path):
    session_file = _write_session(
        tmp_path,
        "no-header-id.jsonl",
        [
            {"type": "session", "version": 4, "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m1", "parentId": None, "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi"}},
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert sm.session_id  # used to raise KeyError: 'id'
    assert sm.get_header()["id"]
    assert len(sm.get_branch()) == 1


@pytest.mark.parametrize("bad_version", ["abc", None, True, 1.5, {"v": 4}])
def test_load_tolerates_unusable_declared_version(tmp_path: Path, bad_version: object):
    session_file = _write_session(
        tmp_path,
        f"bad-version-{type(bad_version).__name__}.jsonl",
        [
            {"type": "session", "version": bad_version, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi"}},
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert sm.get_header()["version"] == 4
    assert len(sm.get_branch()) == 1


def test_load_keeps_version_newer_than_current(tmp_path: Path):
    """A future-version file is loaded, not silently downgraded or rejected."""
    session_file = _write_session(
        tmp_path,
        "future.jsonl",
        [
            {"type": "session", "version": 99, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "hi"}},
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))
    assert sm.get_header()["version"] == 99
    assert len(sm.get_entries()) == 1


@pytest.mark.parametrize("row", ['"not-an-object"', '[1,2,3]', 'null', '42'])
def test_load_drops_non_object_rows_with_warning(tmp_path: Path, row: str, caplog: pytest.LogCaptureFixture):
    session_file = tmp_path / "scalar-rows.jsonl"
    rows = [
        json.dumps({"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)}),
        row,
        json.dumps({"type": "message", "id": "m1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
                    "message": {"role": "user", "content": "hi"}}),
    ]
    session_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        sm = SessionManager.open(str(session_file), str(tmp_path))

    assert len(sm.get_entries()) == 1  # used to raise TypeError: string indices
    assert "non-object row" in caplog.text


def test_reindex_never_duplicates_ids(tmp_path: Path):
    session_file = _write_session(
        tmp_path,
        "dup-ids.jsonl",
        [
            {"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "m1", "parentId": "s-1", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "a"}},
            {"type": "message", "id": "m1", "parentId": "m1", "timestamp": "2026-12-18T19:40:34Z",
             "message": {"role": "user", "content": "b"}},
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))
    entries = sm.get_entries()
    assert len({e["id"] for e in entries}) == 2
    assert [m["content"] for m in sm.build_session_context()["messages"]] == ["a", "b"]


def test_get_branch_terminates_on_parent_id_cycle(tmp_path: Path):
    """A cyclic parentId chain must not hang the session loader."""
    session_file = _write_session(
        tmp_path,
        "cycle.jsonl",
        [
            {"type": "session", "version": 4, "id": "s-1", "timestamp": "2026-12-18T19:40:32Z", "cwd": str(tmp_path)},
            {"type": "message", "id": "a", "parentId": "b", "timestamp": "2026-12-18T19:40:33Z",
             "message": {"role": "user", "content": "a"}},
            {"type": "message", "id": "b", "parentId": "a", "timestamp": "2026-12-18T19:40:34Z",
             "message": {"role": "assistant", "content": "b"}},
        ],
    )

    sm = SessionManager.open(str(session_file), str(tmp_path))
    branch = sm.get_branch()
    assert len(branch) == 2
    assert len({e["id"] for e in branch}) == len(branch)
    assert [m["content"] for m in sm.build_session_context()["messages"]] == ["a", "b"]


def test_branch_and_get_branch(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    fork_point = sm.get_leaf_id()
    assert fork_point is not None
    sm.append_message({"role": "assistant", "content": "b1"})
    sm.branch(fork_point)
    assert sm.get_leaf_id() == fork_point
    sm.append_message({"role": "assistant", "content": "b2"})

    branch = sm.get_branch()
    contents = [e["message"]["content"] for e in branch if e["type"] == "message"]
    assert contents == ["a", "b2"]

    tree = sm.get_tree()
    assert len(tree) == 1
    root = tree[0]
    assert root["entry"]["type"] == "message"
    # b1 and b2 both fork from message "a"
    assert len(root["children"]) == 2


def test_branch_with_summary_inserts_summary_message(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    point = sm.get_leaf_id()
    sm.branch_with_summary(point, "Custom branch summary")

    ctx = sm.build_session_context()
    custom = [m for m in ctx["messages"] if m.get("role") == "custom"]
    assert custom and custom[0]["customType"] == "branch_summary"
    assert custom[0]["content"] == "Custom branch summary"
    # Summary message is persisted as an entry (fidelity for replay).
    assert any(e.get("type") == "branch_summary" for e in sm.get_entries())


def test_reset_leaf(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    sm.append_message({"role": "assistant", "content": "b"})
    sm.reset_leaf()
    assert sm.get_leaf_id() is None
    assert sm.get_branch() == []


def test_create_branched_session_copies_only_branch(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    sm.append_message({"role": "assistant", "content": "b"})
    target = sm.get_leaf_id()
    assert target is not None
    old_id = sm.session_id
    # Create an alternate branch, then branch off the original tip.
    first = sm.get_entries()[0]["id"]
    sm.branch(first)
    sm.append_message({"role": "assistant", "content": "b2"})

    path = sm.create_branched_session(target)
    assert path is not None
    # The manager itself is converted into the branched session.
    assert sm.session_id != old_id
    opened = SessionManager.open(path, str(tmp_path / "sessions"))
    ctx = opened.build_session_context()
    assert [m.get("content") for m in ctx["messages"]] == ["a", "b"]
    assert opened.get_header().get("parentSession")
    assert opened.session_id == sm.session_id


def test_fork_from_copies_all_entries(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "a"})
    source_path = sm.session_file
    assert source_path is not None

    forked = SessionManager.fork_from(source_path, str(tmp_path / "other"))
    ctx = forked.build_session_context()
    assert ctx["messages"][0]["content"] == "a"
    assert forked.session_id != sm.session_id
    assert forked.get_header().get("parentSession") == str(Path(source_path).resolve())


def test_get_last_compaction(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    assert sm.get_last_compaction() is None
    first_kept = sm.get_entries()[0]["id"] if sm.get_entries() else "root"
    sm.append_compaction("S1", first_kept, tokens_before=10)
    sm.append_compaction("S2", first_kept, tokens_before=20)
    last = sm.get_last_compaction()
    assert last is not None
    assert last["summary"] == "S2"


def test_compaction_stats_persist_reasons_and_skips(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    first_kept = sm.get_entries()[0]["id"] if sm.get_entries() else "root"
    sm.append_compaction("manual", first_kept, tokens_before=10, reason="manual")
    sm.append_compaction("automatic", first_kept, tokens_before=20, reason="auto_preflight")
    sm.append_compaction("recovery", first_kept, tokens_before=30, reason="context_limit_retry")
    sm.append_compaction_skipped("auto")
    assert sm.session_file is not None

    reopened = SessionManager.open(sm.session_file, str(tmp_path / "sessions"))
    stats = reopened.get_compaction_stats()
    assert stats["completed"] == 3
    assert stats["skipped"] == 1
    assert stats["tokensBefore"] == 60
    assert stats["byReason"] == {"manual": 1, "automatic": 1, "recovery": 1}
    assert stats["last"]["reason"] == "context_limit_retry"
    assert stats["last"]["timestamp"]


def test_compaction_telemetry_sanitizes_and_aggregates_old_and_new_entries(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction("old summary", "root", 9)
    sm.append_compaction("new summary", "root", 10, tokens_after=8, tokens_kept=4,
                         strategy="local_separate", summary_schema="legacy", attempts=1, fallback=False,
                         duration_ms=20, usage={"inputTokens": 100, "cachedTokens": 25, "secret": "private"},
                         constraints={"extracted": 2, "prompt": "private"}, rehydrated={"files": 1, "path": "private"})
    sm.append_compaction("bad", "root", 3, tokens_after=True, duration_ms=float("nan"),
                         strategy="private", usage={"inputTokens": True, "cachedTokens": -1},
                         constraints={"extracted": float("inf")})
    last = sm.get_last_compaction()
    assert "tokensAfter" not in last and "durationMs" not in last and last["usage"] is None
    assert "private" not in str(last)
    # Historical extras may not have passed the writer's sanitizer.
    last.update({"strategy": {"private": 1}, "usage": {"inputTokens": True, "cachedTokens": float("inf")},
                 "constraints": {"extracted": -1, "path": "private"}, "rehydrated": {"files": True}})
    stats = sm.get_compaction_stats()
    assert stats["tokensBefore"] == 22 and stats["last"]["summary"] == "bad"
    assert stats["byStrategy"] == {"legacy": 2, "local_separate": 1}
    assert stats["cache"]["input"] == 100 and stats["cache"]["cacheRatio"] == .25
    assert stats["cache"]["requestsMissingUsage"] == 2
    assert stats["avgDurationMs"] == 20
    assert stats["constraints"] == {"extracted": 2} and stats["rehydrated"] == {"files": 1}
    assert "private" not in str(stats)


def test_get_message_entry_ids_aligned_with_interleaved_entries(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_model_change("openai", "gpt-4.1")
    sm.append_thinking_level_change("medium")
    for i in range(30):
        sm.append_message({"role": "user", "content": f"msg-{i}"})

    ids = sm.get_message_entry_ids()
    assert len(ids) == 30
    # The 3rd message maps to the 3rd message-producing entry, skipping
    # model_change/thinking_level_change entries that precede it.
    sm.append_compaction("S", ids[2], tokens_before=10)
    ctx = sm.build_session_context()
    contents = [m.get("content") for m in ctx["messages"] if m.get("role") != "custom"]
    assert contents == [f"msg-{i}" for i in range(2, 30)]


def test_compaction_context_reconstruction(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    for i in range(30):
        sm.append_message({"role": "user", "content": f"msg-{i}"})
    entries = sm.get_entries()
    first_kept = entries[10]["id"]
    sm.append_compaction("Summary of earlier messages", first_kept, tokens_before=100)
    sm.append_message({"role": "assistant", "content": "after"})

    ctx = sm.build_session_context()
    messages = ctx["messages"]
    summaries = [m for m in messages if m.get("customType") == "compaction_summary"]
    assert len(summaries) == 1
    assert summaries[0]["content"] == "Summary of earlier messages"
    contents = [m.get("content") for m in messages if m.get("role") != "custom"]
    assert "msg-0" not in contents and "msg-9" not in contents
    assert contents == [f"msg-{i}" for i in range(10, 30)] + ["after"]


def test_export_to_jsonl_round_trip(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "u1"})
    sm.append_message({"role": "assistant", "content": "a1"})
    out = sm.export_to_jsonl(str(tmp_path / "export.jsonl"))
    assert Path(out).exists()

    reopened = SessionManager.open(out, str(tmp_path))
    ctx = reopened.build_session_context()
    assert [m["content"] for m in ctx["messages"]] == ["u1", "a1"]


def test_session_names_normalize_validate_and_auto_name_once(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    assert sm.set_automatic_name_from_prompt("  first\n\tprompt\x00  ") is True
    assert sm.get_session_name() == "first prompt"
    assert sm.set_automatic_name_from_prompt("later prompt") is False
    assert sm.get_session_name() == "first prompt"

    sm.set_session_name("  renamed\n title  ")
    assert sm.get_session_name() == "renamed title"
    with pytest.raises(ValueError, match="cannot be empty"):
        sm.set_session_name("\x00 \t")
    with pytest.raises(ValueError, match="at most"):
        sm.set_session_name("x" * (SESSION_NAME_MAX_CHARS + 1))
    assert normalize_session_name("é" * (SESSION_NAME_MAX_CHARS + 3), truncate=True) == "é" * SESSION_NAME_MAX_CHARS


def test_delete_managed_session_removes_only_matching_sidecar(tmp_path: Path):
    directory = tmp_path / "sessions"
    first = SessionManager.create(str(tmp_path), str(directory))
    first.append_message({"role": "user", "content": "one"})
    second = SessionManager.create(str(tmp_path), str(directory))
    second.append_message({"role": "user", "content": "two"})
    assert first.session_file and second.session_file
    sidecar = Path(first.session_file + ".evidence")
    sidecar.write_text("evidence\n", encoding="utf-8")

    SessionManager.delete(first.session_file, str(directory))

    assert not Path(first.session_file).exists()
    assert not sidecar.exists()
    assert Path(second.session_file).exists()
    with pytest.raises(ValueError, match="outside"):
        SessionManager.delete(str(tmp_path / "outside.jsonl"), str(directory))


def test_provider_cache_stats_aggregates_reported_counters(tmp_path: Path):
    sm = SessionManager.in_memory(str(tmp_path))
    sm.append_timing(
        "provider_request", 10, "success", provider="chatgpt", purpose="response",
        inputTokens=1000, cachedTokens=800, outputTokens=50, reasoningTokens=20,
    )
    sm.append_timing(
        "provider_request", 12, "success", provider="chatgpt", purpose="response",
        inputTokens=500, cachedTokens=100, outputTokens=30, reasoningTokens=10,
    )
    stats = sm.get_provider_cache_stats()
    assert stats["requests"] == 2
    assert stats["requestsWithUsage"] == 2
    assert stats["requestsMissingUsage"] == 0
    assert stats["usageComplete"] is True
    assert (stats["input"], stats["cached"], stats["output"], stats["reasoning"]) == (1500, 900, 80, 30)
    assert stats["cacheRatio"] == 0.6
    assert stats["byProvider"]["chatgpt"]["requests"] == 2
    assert stats["byProvider"]["chatgpt"]["cacheRatio"] == 0.6
    assert stats["byPurpose"]["response"]["input"] == 1500


def test_provider_cache_stats_missing_usage_is_unknown_not_zero(tmp_path: Path):
    sm = SessionManager.in_memory(str(tmp_path))
    sm.append_timing("provider_request", 5, "error", provider="chatgpt", purpose="response")
    sm.append_timing(
        "provider_request", 8, "success", provider="chatgpt", purpose="response",
        inputTokens=100, cachedTokens=40, outputTokens=5,
    )
    stats = sm.get_provider_cache_stats()
    assert stats["requests"] == 2
    assert stats["requestsWithUsage"] == 1
    assert stats["requestsMissingUsage"] == 1
    assert stats["ratioRequests"] == 1
    assert stats["usageComplete"] is False
    assert stats["input"] == 100
    assert stats["cached"] == 40
    assert stats["output"] == 5
    assert stats["reasoning"] is None
    assert stats["cacheRatio"] == 0.4
    assert stats["byProvider"]["chatgpt"]["requests"] == 2


def test_provider_cache_stats_partial_counters_and_zero_values(tmp_path: Path):
    sm = SessionManager.in_memory(str(tmp_path))
    sm.append_timing(
        "provider_request", 3, "success", provider="openai", purpose="response",
        inputTokens=100, outputTokens=1,
    )
    partial = sm.get_provider_cache_stats()
    assert partial["requestsWithUsage"] == 1
    assert partial["usageComplete"] is False
    assert partial["input"] == 100
    assert partial["cached"] is None
    assert partial["cacheRatio"] is None

    sm2 = SessionManager.in_memory(str(tmp_path / "zero"))
    sm2.append_timing(
        "provider_request", 3, "success", provider="chatgpt", purpose="response",
        inputTokens=0, cachedTokens=0, outputTokens=0, reasoningTokens=0,
    )
    zero = sm2.get_provider_cache_stats()
    assert (zero["input"], zero["cached"], zero["output"], zero["reasoning"]) == (0, 0, 0, 0)
    assert zero["usageComplete"] is True
    assert zero["cacheRatio"] is None


def test_provider_cache_stats_groups_and_branch_reload(tmp_path: Path):
    directory = tmp_path / "sessions"
    sm = SessionManager(str(tmp_path), str(directory), None, True)
    root = sm.append_message({"role": "user", "content": "branch point"})
    sm.append_timing(
        "provider_request", 4, "success", provider="chatgpt", purpose="compaction",
        inputTokens=200, cachedTokens=100, outputTokens=10,
    )
    sm.append_timing(
        "provider_request", 6, "success", provider="anthropic", purpose="response",
        inputTokens=50, outputTokens=5,
    )
    path = sm.session_file
    assert path
    reloaded = SessionManager(str(tmp_path), str(directory), path, True)
    stats = reloaded.get_provider_cache_stats()
    assert stats["requests"] == 2
    assert stats["ratioRequests"] == 1
    assert stats["usageComplete"] is False
    assert stats["input"] == 250
    assert stats["cached"] == 100
    assert stats["cacheRatio"] == 0.5
    assert stats["byProvider"]["anthropic"]["requests"] == 1
    assert stats["byProvider"]["chatgpt"]["cached"] == 100
    assert stats["byPurpose"]["compaction"]["cacheRatio"] == 0.5

    # A sibling branch must not contribute to the active branch totals.
    reloaded.branch(root)
    reloaded.append_timing(
        "provider_request", 7, "success", provider="chatgpt", purpose="response",
        inputTokens=10, cachedTokens=10, outputTokens=1,
    )
    branched = reloaded.get_provider_cache_stats()
    assert branched["requests"] == 1
    assert branched["input"] == 10
    assert branched["cacheRatio"] == 1.0


def test_append_timing_accepts_only_non_negative_integer_counters(tmp_path: Path):
    sm = SessionManager.in_memory(str(tmp_path))
    sm.append_timing(
        "provider_request", 1, "success", provider="chatgpt",
        inputTokens=10, cachedTokens="20", outputTokens=True, reasoningTokens=-1,
    )
    entry = next(e for e in sm.get_entries() if e.get("scope") == "provider_request")
    assert entry["inputTokens"] == 10
    assert "cachedTokens" not in entry
    assert "outputTokens" not in entry
    assert "reasoningTokens" not in entry


def test_compaction_telemetry_disk_reload_and_fork(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "old"})
    kept = sm.append_message({"role": "user", "content": "kept"})
    sm.append_compaction("legacy", kept, 12)
    sm.append_compaction("checkpoint", kept, 10, summary_schema="v2", strategy="extractive",
                         fallback=True, constraints={"extracted": 3, "preserved": 2},
                         usage={"inputTokens": 8, "cachedTokens": 2}, tokens_after=4, duration_ms=5)
    sm.append_message({"role": "assistant", "content": "after"})
    path = sm.session_file
    assert path is not None
    reopened = SessionManager.open(path)
    forked = SessionManager.fork_from(path, str(tmp_path), str(tmp_path / "fork"))
    assert forked.session_file is not None
    forked = SessionManager.open(forked.session_file)
    for session in (reopened, forked):
        entries = [e for e in session.get_entries() if e.get("type") == "compaction"]
        assert len(entries) == 2 and "summarySchema" not in entries[0]
        assert entries[1]["summarySchema"] == "v2" and entries[1]["fallback"] is True
        stats = session.get_compaction_stats()
        assert stats["constraints"] == {"extracted": 3, "preserved": 2}
        assert stats["byStrategy"] == {"legacy": 1, "extractive": 1}
        assert stats["cache"]["requestsMissingUsage"] == 1
        assert [m["content"] for m in session.build_session_context()["messages"]] == [
            "checkpoint", "kept", "after"
        ]


def test_compaction_skipped_records_reason_and_budget(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_skipped("auto_preflight", skip_reason="oversized_exchange",
                                 tokens_before=99000, available_tokens=81000)
    sm.append_compaction_skipped("auto")
    assert sm.session_file is not None

    reopened = SessionManager.open(sm.session_file, str(tmp_path / "sessions"))
    stats = reopened.get_compaction_stats()
    assert stats["skipped"] == 2
    assert stats["skipReasons"] == {"oversized_exchange": 1, "unspecified": 1}
    assert stats["lastSkip"]["skipReason"] == "unspecified"
    assert stats["lastSkip"]["reason"] == "auto"
    # The first skip keeps its diagnostic numbers.
    first = next(e for e in reopened.get_entries() if e.get("type") == "compaction_skipped")
    assert (first["skipReason"], first["tokensBefore"], first["availableTokens"]) == (
        "oversized_exchange", 99000, 81000)


def test_compaction_skipped_rejects_invalid_metadata(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_skipped("auto", skip_reason="", tokens_before=-1, available_tokens=True)
    entry = next(e for e in sm.get_entries() if e.get("type") == "compaction_skipped")
    assert "skipReason" not in entry
    assert "tokensBefore" not in entry
    assert "availableTokens" not in entry


def test_compaction_stats_aggregate_elided_counts(tmp_path: Path):
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction("s1", "root", 10, summary_schema="v2", transactional_v2=True,
                         elided={"count": 3, "tokensReclaimed": 900})
    sm.append_compaction("s2", "root", 10, summary_schema="v2", transactional_v2=True,
                         elided={"count": 2, "tokensReclaimed": 100})
    stats = sm.get_compaction_stats()
    assert stats["elided"] == {"count": 5, "tokensReclaimed": 1000}


def test_zero_elision_is_not_persisted(tmp_path: Path):
    """A zero-gain elision must not write a misleading reduction record."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction("s", "root", 10, summary_schema="v2", transactional_v2=True,
                         elided={"count": 0, "tokensReclaimed": 0})
    entry = next(e for e in sm.get_entries() if e.get("type") == "compaction")
    assert "elided" not in entry

    sm.append_compaction("s2", "root", 10, summary_schema="v2", transactional_v2=True,
                         elided={"count": -1, "tokensReclaimed": 500})
    entries = [e for e in sm.get_entries() if e.get("type") == "compaction"]
    assert all("elided" not in e for e in entries)
    assert sm.get_compaction_stats()["elided"] == {}


def test_compaction_failure_reasons_keep_full_enum(tmp_path: Path):
    """T001: known failure reasons aggregate exactly; unknown ones collapse to
    ``other`` but keep the raw value; the legacy 'error/empty/no_model-only'
    flattening is gone."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_failed("auto", "timeout")
    sm.append_compaction_failed("auto", "provider_error")
    sm.append_compaction_failed("auto", "oversize")
    sm.append_compaction_failed("auto", "no_safe_reduction")
    sm.append_compaction_failed("auto", "mystery_reason")
    stats = sm.get_compaction_stats()
    assert stats["failureReasons"] == {
        "timeout": 1, "provider_error": 1, "oversize": 1,
        "no_safe_reduction": 1, "other": 1,
    }
    # Unknown raw value is preserved verbatim for diagnostics.
    raw = next(e for e in sm.get_entries()
               if e.get("type") == "compaction_failed" and e.get("failureReason") == "other")
    assert raw["failureReasonRaw"] == "mystery_reason"


def test_compaction_consecutive_failures_ignore_structural_refusals(tmp_path: Path):
    """T001: consecutiveFailures counts only paid model failures and resets on
    success; structural refusals do not inflate it."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_failed("auto", "timeout")
    sm.append_compaction_failed("auto", "provider_error")
    assert sm.get_compaction_stats()["consecutiveFailures"] == 2
    # Structural refusals are not paid attempts.
    sm.append_compaction_failed("auto", "no_safe_reduction")
    sm.append_compaction_failed("auto", "busy")
    assert sm.get_compaction_stats()["consecutiveFailures"] == 2
    # A success resets the streak.
    sm.append_compaction("s", "root", 10, summary_schema="v2", transactional_v2=True)
    stats = sm.get_compaction_stats()
    assert stats["consecutiveFailures"] == 0
    assert stats["sameInputFailureStreak"] == 0


def test_compaction_same_input_failure_streak_resets_on_fingerprint_change(tmp_path: Path):
    """T001: sameInputFailureStreak only grows for the same input fingerprint."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_failed("auto", "timeout")
    # Same fingerprint twice.
    sm._append({"type": "compaction_failed", "id": "f1", "parentId": sm._leaf_id,
                "timestamp": "2026-01-01T00:00:00Z", "reason": "auto",
                "failureReason": "timeout", "fingerprint": "fp-a"})
    sm._append({"type": "compaction_failed", "id": "f2", "parentId": sm._leaf_id,
                "timestamp": "2026-01-01T00:00:01Z", "reason": "auto",
                "failureReason": "timeout", "fingerprint": "fp-a"})
    stats = sm.get_compaction_stats()
    assert stats["sameInputFailureStreak"] == 2
    # A new fingerprint restarts the streak.
    sm._append({"type": "compaction_failed", "id": "f3", "parentId": sm._leaf_id,
                "timestamp": "2026-01-01T00:00:02Z", "reason": "auto",
                "failureReason": "timeout", "fingerprint": "fp-b"})
    stats = sm.get_compaction_stats()
    assert stats["sameInputFailureStreak"] == 1
    assert stats["lastFailure"]["tier"] is None


def test_compaction_failed_records_diagnostics_without_content(tmp_path: Path):
    """T002: failed/skipped records keep content-free timeline fields; no
    prompt/summary/raw/evidence ever reach the durable record."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_failed(
        "auto", "timeout", tier="L2", tokens_before=117929, tokens_after=None,
        available_tokens=114688, elapsed_ms=159000, count_source="estimate",
        effective_context_window=131072, min_output_tokens=4096,
        fingerprint="abc123",
    )
    sm.append_compaction_skipped("auto_preflight", skip_reason="no_safe_reduction",
                                 tokens_before=99000, available_tokens=81000,
                                 tier="L1", elapsed_ms=12, fingerprint="abc123")
    reopened = SessionManager.open(sm.session_file, str(tmp_path / "sessions"))
    stats = reopened.get_compaction_stats()
    last = stats["lastFailure"]
    assert last["tier"] == "L2"
    assert last["tokensBefore"] == 117929
    assert last["tokensAfter"] is None
    assert last["availableTokens"] == 114688
    assert last["elapsedMs"] == 159000
    assert last["countSource"] == "estimate"
    assert last["effectiveContextWindow"] == 131072
    assert last["minOutputTokens"] == 4096
    assert last["fingerprint"] == "abc123"
    assert stats["lastSkip"]["tier"] == "L1"
    assert stats["lastSkip"]["elapsedMs"] == 12
    serialized = json.dumps(stats)
    for forbidden in ("prompt", "summary\"", "evidence", "\"raw\""):
        assert forbidden not in serialized


def test_compaction_diagnostics_reject_malformed_values(tmp_path: Path):
    """T002: negatives/bools/wrong types are dropped, never persisted raw."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_compaction_failed("auto", "timeout", tier="", tokens_before=-5,
                                available_tokens=True, elapsed_ms=-1, count_source="bogus",
                                fingerprint=123)
    entry = next(e for e in sm.get_entries() if e.get("type") == "compaction_failed")
    for key in ("tier", "tokensBefore", "availableTokens", "elapsedMs", "countSource", "fingerprint"):
        assert key not in entry


def test_build_session_context_is_cached_and_invalidated(tmp_path: Path):
    """T032: repeated calls reuse the cache; appends and branch switches miss."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    sm.append_message({"role": "user", "content": "hello"})
    first = sm.build_session_context()
    second = sm.build_session_context()
    assert first == second
    stats = sm.get_context_cache_stats()
    assert stats["misses"] == 1 and stats["hits"] == 1
    # Mutating the returned dict must not corrupt the cache.
    second["messages"].append({"role": "user", "content": "tamper"})
    assert [m["content"] for m in sm.build_session_context()["messages"]] == ["hello"]
    # A new append invalidates.
    sm.append_message({"role": "assistant", "content": "world"})
    third = sm.build_session_context()
    assert [m["content"] for m in third["messages"]] == ["hello", "world"]
    assert sm.get_context_cache_stats()["misses"] == 2


def test_build_session_context_cache_is_branch_aware(tmp_path: Path):
    """T032: switching the active leaf must not serve another branch's cache."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    first_id = sm.append_message({"role": "user", "content": "root"})
    sm.append_message({"role": "assistant", "content": "main-child"})
    sm.build_session_context()
    # Branch to the first message and append a different child.
    sm.branch(first_id)
    sm.append_message({"role": "assistant", "content": "alt-child"})
    ctx = sm.build_session_context()
    assert [m["content"] for m in ctx["messages"]] == ["root", "alt-child"]


def test_evidence_segments_split_and_read_across(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """T031: records roll into new segments and remain readable by id."""
    import one.core.session_manager as smod
    monkeypatch.setattr(smod, "EVIDENCE_SEGMENT_BYTES", 300)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    ids = []
    for i in range(6):
        eid, err = manager.append_evidence({"id": f"e{i}", "rawResult": {"text": "x" * 80}})
        assert err is None
        ids.append(eid)
    segment_dir = Path(str(manager.session_file) + ".evidence.d")
    segments = sorted(p.name for p in segment_dir.glob("segment-*.jsonl"))
    assert len(segments) >= 2
    for eid in ids:
        assert manager.read_evidence(eid) is not None
    for eid in ("e0", "e5"):
        record = manager.read_evidence(eid)
        assert record is not None and record["id"] == eid


def test_evidence_manifest_verifies_session(tmp_path: Path):
    """T031: the manifest records the owning session and segment checksums."""
    import json
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_evidence({"id": "a", "rawResult": {"t": "y"}})
    manifest = json.loads((Path(str(manager.session_file) + ".evidence.d") / "manifest.json").read_text())
    assert manifest["sessionId"] == manager.session_id
    assert manifest["segments"]
    assert all("sha256" in s and "name" in s for s in manifest["segments"])


def test_evidence_rotation_keeps_pinned_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """T031: TTL/count rotation never removes a pinned segment."""
    import one.core.session_manager as smod
    monkeypatch.setattr(smod, "EVIDENCE_SEGMENT_BYTES", 200)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    first_id, _ = manager.append_evidence({"id": "old", "rawResult": {"text": "x" * 100}})
    segment_dir = Path(str(manager.session_file) + ".evidence.d")
    first_seg = sorted(p.name for p in segment_dir.glob("segment-*.jsonl"))[0]
    manager.pin_evidence_segment(first_seg)
    # Force rotation with max_segments=1 via settings limits directly.
    for i in range(4):
        manager.append_evidence({"id": f"n{i}", "rawResult": {"text": "x" * 100}})
    manifest = manager._load_evidence_manifest()
    manager._rotate_evidence(manifest, max_segments=1, retention_days=0,
                             max_total=10_000, incoming=0)
    assert any(s["name"] == first_seg for s in manifest["segments"])
    assert manager.read_evidence(first_id) is not None


def test_compaction_snapshot_written_and_validated(tmp_path: Path):
    """T033: a compaction commits a checksummed snapshot sidecar."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    first_id = sm.append_message({"role": "user", "content": "root"})
    sm.append_message({"role": "assistant", "content": "tail one"})
    sm.append_compaction("summary text", first_id, tokens_before=100,
                         reason="auto_preflight", summary_schema="v2",
                         transactional_v2=True)
    snapshot = sm.read_compaction_snapshot()
    assert snapshot is not None
    assert snapshot["summary"] == "summary text"
    assert snapshot["firstKeptEntryId"] == first_id
    assert snapshot["entryCount"] == len(sm._entries)
    # A subsequent append makes the snapshot stale but not corrupt.
    sm.append_message({"role": "assistant", "content": "after"})
    assert sm.read_compaction_snapshot() is None


def test_compaction_snapshot_corruption_is_tolerated(tmp_path: Path):
    """T033: a corrupt snapshot never raises, it degrades to no snapshot."""
    sm = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    first_id = sm.append_message({"role": "user", "content": "root"})
    sm.append_message({"role": "assistant", "content": "tail"})
    sm.append_compaction("s", first_id, tokens_before=1, reason="auto_preflight",
                         summary_schema="v2", transactional_v2=True)
    snapshot_file = Path(str(sm.session_file) + ".snapshot")
    snapshot_file.write_text("{not json", encoding="utf-8")
    assert sm.read_compaction_snapshot() is None


def test_set_evidence_limits_overrides_defaults(tmp_path: Path):
    """T031: configured evidence limits reach rotation via set_evidence_limits.

    Regression: ``_evidence_limits`` read a non-existent ``settings_manager`` and
    always returned the module defaults, so ``evidence.maxSegments``/
    ``retentionDays`` were silently ignored.
    """
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    from one.core.session_manager import (
        EVIDENCE_DEFAULT_MAX_SEGMENTS,
        EVIDENCE_DEFAULT_RETENTION_DAYS,
    )
    assert manager._evidence_limits()[:2] == (EVIDENCE_DEFAULT_MAX_SEGMENTS, EVIDENCE_DEFAULT_RETENTION_DAYS)
    manager.set_evidence_limits(max_segments=7, retention_days=3)
    max_segments, retention_days, total = manager._evidence_limits()
    assert max_segments == 7 and retention_days == 3
    # Invalid values clear the override (defaults apply again).
    manager.set_evidence_limits(max_segments=0, retention_days=-1)
    assert manager._evidence_limits()[:2] == (EVIDENCE_DEFAULT_MAX_SEGMENTS, EVIDENCE_DEFAULT_RETENTION_DAYS)


def test_agent_session_applies_evidence_limits_from_settings(tmp_path: Path):
    """T031/T043: AgentSession pushes evidence.* settings to the session manager."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.settings_manager import SettingsManager
    from one.core.types import ModelInfo

    class _L:
        def get_system_prompt(self, selected_tools=None):
            return "x"

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    settings = SettingsManager.in_memory({"evidence": {"maxSegments": 5, "retentionDays": 2}})
    AgentSession(manager, settings, registry, _L(),
                 ModelInfo("openai", "ev", context_window=16000), "medium")
    assert manager._evidence_limits()[:2] == (5, 2)
