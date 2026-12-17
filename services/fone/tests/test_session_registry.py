"""Testy jednostkowe `SessionRegistry` i powiązanych klas."""

import json
import time
from pathlib import Path
from typing import Any

import pytest

from fone.sessions import (
    InMemorySessionStore,
    SessionInfo,
    SessionLimitError,
    SessionNotFoundError,
    SessionRegistry,
    SessionState,
    SessionStore,
)


# ── Fixture: kontrolowany time_func ──────────────────────────────────

def _make_time(start: float = 1_000_000.0, step: float = 1.0):
    """Generator timestampów rosnących o ``step`` za każdym razem."""
    current = start
    def time_func() -> float:
        nonlocal current
        val = current
        current += step
        return val
    return time_func


# ── 1. create ────────────────────────────────────────────────────────

class TestCreate:
    def test_creates_session_with_uuid4_hex(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        # uuid4 hex = 32 znaki hex
        assert len(s.session_id) == 32
        int(s.session_id, 16)  # ValueError jeśli nie hex

    def test_create_sets_state_idle(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        s = reg.create()
        assert s.state is SessionState.IDLE

    def test_create_creates_workspace_dir(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        s = reg.create()
        assert s.cwd.is_dir()
        assert s.cwd == tmp_path / "workspaces" / s.session_id

    def test_create_with_name(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        s = reg.create(name="test")
        assert s.name == "test"

    def test_create_with_none_name(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        s = reg.create()
        assert s.name is None


# ── 2. limit ─────────────────────────────────────────────────────────

class TestLimit:
    def test_third_create_raises_with_max_sessions_2(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=2, time_func=_make_time())
        reg.create()
        reg.create()
        with pytest.raises(SessionLimitError) as exc_info:
            reg.create()
        assert exc_info.value.max_sessions == 2


# ── 3. get ───────────────────────────────────────────────────────────

class TestGet:
    def test_get_existing(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        found = reg.get(s.session_id)
        assert found is not None
        assert found.session_id == s.session_id

    def test_get_nonexistent_returns_none(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        assert reg.get("nonexistent") is None


# ── 4. list sorted by created_at ─────────────────────────────────────

class TestList:
    def test_list_sorted_by_created_at(self, tmp_path):
        t = _make_time(start=1000.0, step=10.0)
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=10, time_func=t)
        s1 = reg.create("a")
        s2 = reg.create("b")
        s3 = reg.create("c")
        items = reg.list()
        assert len(items) == 3
        assert items[0].created_at < items[1].created_at < items[2].created_at


# ── 5. remove ────────────────────────────────────────────────────────

class TestRemove:
    def test_remove_existing_returns_true(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        assert reg.remove(s.session_id) is True
        assert reg.get(s.session_id) is None

    def test_remove_workspace_dir_stays(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        cwd = s.cwd
        reg.remove(s.session_id)
        # Katalog workspace NIE zostaje usunięty (świadoma decyzja)
        assert cwd.is_dir()

    def test_remove_nonexistent_returns_false(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        assert reg.remove("nonexistent") is False


# ── 6. touch ─────────────────────────────────────────────────────────

class TestTouch:
    def test_touch_updates_last_used_at(self, tmp_path):
        t = _make_time(start=1000.0, step=1.0)
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        # Pierwszy timestamp = created_at == 1000.0
        assert s.last_used_at == 1000.0
        # touch wywołuje time_func ponownie → 1001.0
        reg.touch(s.session_id)
        updated = reg.get(s.session_id)
        assert updated.last_used_at == 1001.0

    def test_touch_nonexistent_raises(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        with pytest.raises(SessionNotFoundError) as exc_info:
            reg.touch("nonexistent")
        assert exc_info.value.session_id == "nonexistent"


# ── 7. set_state / set_session_path ──────────────────────────────────

class TestSetStateAndSessionPath:
    def test_set_state_changes_state(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        reg.set_state(s.session_id, SessionState.RUNNING)
        updated = reg.get(s.session_id)
        assert updated.state is SessionState.RUNNING

    def test_set_session_path_changes_path(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create()
        reg.set_session_path(s.session_id, "/data/one/sess.jsonl")
        updated = reg.get(s.session_id)
        assert updated.session_path == "/data/one/sess.jsonl"

    def test_set_state_nonexistent_raises(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        with pytest.raises(SessionNotFoundError):
            reg.set_state("nonexistent", SessionState.RUNNING)

    def test_set_session_path_nonexistent_raises(self, tmp_path):
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=_make_time())
        with pytest.raises(SessionNotFoundError):
            reg.set_session_path("nonexistent", "/foo.jsonl")


# ── 8. to_dict serializable ──────────────────────────────────────────

class TestToDict:
    def test_to_dict_is_json_serializable(self, tmp_path):
        t = _make_time()
        reg = SessionRegistry(data_dir=tmp_path, max_sessions=4, time_func=t)
        s = reg.create(name="test")
        d = s.to_dict()
        # json.dumps rzuci TypeError jeśli są nie-serializowalne typy
        raw = json.dumps(d)
        assert isinstance(raw, str)
        # Sprawdź kluczowe typy
        assert isinstance(d["session_id"], str)
        assert isinstance(d["cwd"], str)  # Path → str
        assert isinstance(d["state"], str)  # SessionState → value
        assert isinstance(d["created_at"], float)
        assert isinstance(d["last_used_at"], float)


# ── 9. własny store (fake) ──────────────────────────────────────────

class TestCustomStore:
    def test_custom_store_is_used(self, tmp_path):
        """Przekazany store jest używany zamiast domyślnego."""

        class FakeStore:
            """Prosty fake implementujący SessionStore."""

            def __init__(self) -> None:
                self._data: dict[str, SessionInfo] = {}
                self.save_calls: list[SessionInfo] = []

            def save(self, info: SessionInfo) -> None:
                self._data[info.session_id] = info
                self.save_calls.append(info)

            def get(self, session_id: str) -> SessionInfo | None:
                return self._data.get(session_id)

            def list(self) -> list[SessionInfo]:
                return list(self._data.values())

            def delete(self, session_id: str) -> bool:
                try:
                    del self._data[session_id]
                    return True
                except KeyError:
                    return False

        fake = FakeStore()
        reg = SessionRegistry(
            data_dir=tmp_path,
            max_sessions=4,
            store=fake,
            time_func=_make_time(),
        )
        reg.create(name="fake-test")

        # save() został wywołany dokładnie raz
        assert len(fake.save_calls) == 1
        assert fake.save_calls[0].name == "fake-test"
        assert fake.get(fake.save_calls[0].session_id) is not None
