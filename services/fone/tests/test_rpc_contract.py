"""Kontrakt protokołu RPC — fixture'y Fazy 1 przeciw pinowi `one-agent`.

Testy offline (zawsze) walidują, że zamrożone fixture'y nadal mają kształt
zgodny z modelami `fone.models`. Test live (gdy w PATH jest `one` w wersji
równej pinowi z ``Dockerfile``) odtwarza bezpieczne komendy bez modelu
(``get_state``, ``get_messages``, ``get_pending_questions``) i sprawdza
kształt odpowiedzi.

Niezgodność kształtu to FAIL z komunikatem ``protokół dryfował — zobacz
ADR-001`` (ADR-001 w ``TODO.md``). Live test pomija się lokalnie, gdy
zainstalowany `one` różni się od pinu — uruchamiaj go w obrazie Docker
(``docker run --rm fone:local python -m pytest tests/test_rpc_contract.py``).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fone.models import (
    PromptErrorEvent,
    RpcCommand,
    RpcResponse,
    SessionEvent,
    parse_rpc_line,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FIXTURES_DIR = Path(__file__).with_name("fixtures") / "rpc"
_DOCKERFILE = _REPO_ROOT / "Dockerfile"
_COMPOSE = _REPO_ROOT / "compose.yml"
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"

#: Komunikat wymagany przez task kontraktowy (ADR-001).
_DRIFT = "protokół dryfował — zobacz ADR-001"

_EVENT_FIXTURES = ("happy.jsonl", "tool.jsonl", "error.jsonl")
_COMMAND_FIXTURES = (
    "happy_path_cmds.jsonl",
    "tool_call_cmds.jsonl",
    "prompt_error_cmds.jsonl",
)

_REQUIRED_EVENT_TYPES = frozenset({
    "agent_start",
    "agent_end",
    "message_start",
    "message_end",
    "message_update",
    "thinking_delta",
    "tool_call_start",
    "tool_call_end",
    "turn_start",
    "turn_end",
    "prompt_error",
})

_REQUIRED_COMMAND_TYPES = frozenset({
    "prompt",
    "wait_for_idle",
    "get_last_assistant_text",
})

_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _read_jsonl(name: str) -> list[dict[str, Any]]:
    """Wczytaj fixture JSONL, podstawiając placeholdery request_id."""
    path = _FIXTURES_DIR / name
    frames: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        line = line.replace("{{request_id}}", "contract-request")
        try:
            frame = json.loads(line)
        except json.JSONDecodeError as exc:
            pytest.fail(f"{name}:{lineno}: niepoprawny JSON w fixture: {exc}")
        if not isinstance(frame, dict):
            pytest.fail(f"{name}:{lineno}: fixture nie jest obiektem JSON")
        frames.append(frame)
    assert frames, f"{name}: fixture jest pusty"
    return frames


def _event_frames() -> list[dict[str, Any]]:
    return [frame for name in _EVENT_FIXTURES for frame in _read_jsonl(name)]


def _pinned_version() -> str:
    """Zwróć wersję `one-agent` przypiętą w Dockerfile."""
    matches = re.findall(
        r"^ARG\s+ONE_AGENT_VERSION=(\S+)\s*$",
        _DOCKERFILE.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert len(matches) == 1, (
        "Dockerfile musi mieć dokładnie jeden `ARG ONE_AGENT_VERSION=<wersja>`; "
        f"znaleziono: {matches}"
    )
    return matches[0]


def _installed_one_version() -> str | None:
    """Zwróć wersję `one --version` albo ``None``, gdy CLI jest niedostępne."""
    exe = shutil.which("one")
    if exe is None:
        return None
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", f"{proc.stdout}\n{proc.stderr}")
    return match.group(1) if match else None


def _require_pinned_one() -> None:
    """Pomiń live test, jeśli `one` nie jest zainstalowany w wersji z pinu."""
    pinned = _pinned_version()
    installed = _installed_one_version()
    if installed is None:
        pytest.skip("brak `one` w PATH — test kontraktu live pominięty")
    if installed != pinned:
        pytest.skip(
            f"zainstalowany one {installed} != pin {pinned}; "
            "live replay uruchamiaj w obrazie Docker"
        )


def _monorepo_root() -> Path | None:
    """Korzeń monorepo (katalog z `one/config.py`) albo ``None`` w obrazie Docker."""
    for candidate in (_REPO_ROOT, *_REPO_ROOT.parents):
        if (candidate / "one" / "config.py").is_file():
            return candidate
    return None


def test_pin_matches_one_version_in_monorepo() -> None:
    """W monorepo pin kompatybilności musi równać się `VERSION` z `one/config.py`.

    W obrazie Docker robi to assert buildu (`docker build` — instalacja z lokalnego
    źródła); tutaj pilnujemy tego w repo, żeby podniesienie `VERSION` w ONE nie
    przeszło bez aktualizacji pinu FONE (i odwrotnie). W obrazie testowym, gdzie
    źródła ONE nie ma, test pomija się zamiast kłamać.
    """
    root = _monorepo_root()
    if root is None:
        pytest.skip("brak źródła ONE (korzeń monorepo) — sprawdzane przez assert buildu obrazu")

    source = (root / "one" / "config.py").read_text(encoding="utf-8")
    match = re.search(r'^VERSION\s*=\s*"([0-9.]+)"', source, flags=re.MULTILINE)
    assert match, "one/config.py nie deklaruje VERSION w oczekiwanym formacie"
    declared = match.group(1)
    pinned = _pinned_version()
    assert pinned == declared, (
        f"pin ONE_AGENT_VERSION={pinned!r} (services/fone/Dockerfile) != "
        f"one/config.py VERSION={declared!r}; zaktualizuj Dockerfile, compose.yml "
        "i .env.example razem z podbiciem wersji ONE"
    )


# ── Fixture'y eventów ────────────────────────────────────────────────────


@pytest.mark.parametrize("fixture", _EVENT_FIXTURES)
def test_event_fixture_parses_without_shape_drift(fixture: str) -> None:
    """Każda ramka z fixture'ów musi trafić do właściwego modelu."""
    for frame in _read_jsonl(fixture):
        parsed = parse_rpc_line(json.dumps(frame))
        if frame["type"] == "prompt_error":
            assert isinstance(parsed, PromptErrorEvent), _DRIFT
        else:
            assert isinstance(parsed, SessionEvent), _DRIFT
            assert parsed.type == frame["type"], _DRIFT


def test_event_fixtures_cover_required_types() -> None:
    """Zestaw fixture'ów musi pokrywać wszystkie typy wymagane przez klienta."""
    seen = {frame["type"] for frame in _event_frames()}
    missing = _REQUIRED_EVENT_TYPES - seen
    assert not missing, f"{_DRIFT}: brak fixture'ów dla typów: {sorted(missing)}"


def test_turn_end_carries_completion_fields() -> None:
    """``turn_end`` musi nieść komplet pól używanych przez barierę joba."""
    frames = [frame for frame in _event_frames() if frame["type"] == "turn_end"]
    assert frames, f"{_DRIFT}: brak ramki turn_end"
    for frame in frames:
        parsed = parse_rpc_line(json.dumps(frame))
        assert isinstance(parsed, SessionEvent), _DRIFT
        dump = parsed.model_dump(by_alias=True)
        for key in ("ok", "aborted", "reason", "message", "requestId"):
            assert key in dump, f"{_DRIFT}: turn_end bez pola {key}"
        assert isinstance(dump["ok"], bool), _DRIFT
        assert isinstance(dump["aborted"], bool), _DRIFT
        assert isinstance(dump["reason"], str) and dump["reason"], _DRIFT


def test_tool_call_frames_have_correlation_ids() -> None:
    """Start i koniec wywołania narzędzia muszą mieć wspólny ``toolCallId``."""
    frames = [
        frame for frame in _event_frames()
        if frame["type"] in ("tool_call_start", "tool_call_end")
    ]
    assert frames, f"{_DRIFT}: brak ramek tool_call_*"
    starts = {
        frame.get("toolCallId")
        for frame in frames if frame["type"] == "tool_call_start"
    }
    ends = {
        frame.get("toolCallId")
        for frame in frames if frame["type"] == "tool_call_end"
    }
    assert None not in starts | ends, f"{_DRIFT}: tool_call_* bez toolCallId"
    assert starts == ends, f"{_DRIFT}: niedopasowane toolCallId {starts} != {ends}"
    for frame in frames:
        assert frame.get("tool"), f"{_DRIFT}: tool_call_* bez nazwy narzędzia"


def test_prompt_error_carries_request_and_error() -> None:
    """``prompt_error`` musi pozwalać skorelować błąd z requestem."""
    frames = [
        frame for frame in _read_jsonl("error.jsonl")
        if frame["type"] == "prompt_error"
    ]
    assert frames, f"{_DRIFT}: brak ramki prompt_error"
    for frame in frames:
        parsed = parse_rpc_line(json.dumps(frame))
        assert isinstance(parsed, PromptErrorEvent), _DRIFT
        assert parsed.request_id, f"{_DRIFT}: prompt_error bez requestId"
        assert parsed.error, f"{_DRIFT}: prompt_error bez error"


# ── Fixture'y komend ─────────────────────────────────────────────────────


@pytest.mark.parametrize("fixture", _COMMAND_FIXTURES)
def test_command_fixtures_parse_as_rpc_command(fixture: str) -> None:
    """Każda komenda z fixture'ów musi przejść przez ``RpcCommand``."""
    for frame in _read_jsonl(fixture):
        command = RpcCommand.model_validate(frame)
        assert command.type in _REQUIRED_COMMAND_TYPES, (
            f"{_DRIFT}: nieznany typ komendy {command.type!r}"
        )
        if command.type == "prompt":
            assert command.message, f"{_DRIFT}: prompt bez message"
        roundtrip = RpcCommand.model_validate_json(command.to_json_line())
        assert roundtrip == command, f"{_DRIFT}: komenda nie przeżyła round-tripu JSON"


def test_command_fixtures_cover_required_types() -> None:
    """Fixture'y komend muszą pokrywać prompt i barierę ``wait_for_idle``."""
    seen = {
        RpcCommand.model_validate(frame).type
        for name in _COMMAND_FIXTURES
        for frame in _read_jsonl(name)
    }
    missing = _REQUIRED_COMMAND_TYPES - seen
    assert not missing, f"{_DRIFT}: brak fixture'ów komend: {sorted(missing)}"


# ── Pin wersji ───────────────────────────────────────────────────────────


def test_dockerfile_pin_is_semver() -> None:
    """Pin musi być pełną wersją semver, a nie zakresem."""
    pinned = _pinned_version()
    assert _SEMVER.match(pinned), f"ONE_AGENT_VERSION={pinned!r} nie jest wersją x.y.z"


def test_pin_consistent_across_dockerfile_compose_and_env_example() -> None:
    """Dockerfile, compose i ``.env.example`` nie mogą się rozjechać."""
    pinned = _pinned_version()

    compose_match = re.search(
        r"ONE_AGENT_VERSION:\s*\$\{ONE_AGENT_VERSION:-([^}]+)\}",
        _COMPOSE.read_text(encoding="utf-8"),
    )
    assert compose_match, "compose.yml nie zawiera defaultu ONE_AGENT_VERSION"
    assert compose_match.group(1).strip() == pinned, (
        f"compose.yml pinuje {compose_match.group(1).strip()!r}, "
        f"Dockerfile {pinned!r}"
    )

    env_match = re.search(
        r"^#\s*ONE_AGENT_VERSION=(\S+)\s*$",
        _ENV_EXAMPLE.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert env_match, ".env.example nie dokumentuje ONE_AGENT_VERSION"
    assert env_match.group(1) == pinned, (
        f".env.example podaje {env_match.group(1)!r}, Dockerfile {pinned!r}"
    )


# ── Live replay (bez modelu) ─────────────────────────────────────────────


def test_live_rpc_response_contract(tmp_path: Path) -> None:
    """Odtwórz bezpieczne komendy na zainstalowanym, przypiętym `one`."""
    _require_pinned_one()
    exe = shutil.which("one")
    assert exe is not None

    commands = [
        RpcCommand(id="contract-state", type="get_state"),
        RpcCommand(id="contract-messages", type="get_messages"),
        RpcCommand(id="contract-questions", type="get_pending_questions"),
        # `one-agent` 0.1.106 dodaje presety; pole jest addytywne, a komenda
        # pozwala wykryć dryf protokołu przed wdrożeniem nowego pinu.
        RpcCommand(id="contract-presets", type="list_presets"),
    ]
    payload = "".join(f"{command.to_json_line()}\n" for command in commands)
    env = {
        **os.environ,
        "ONE_CODING_AGENT_DIR": str(tmp_path / "one-home"),
    }

    try:
        proc = subprocess.run(
            [exe, "--mode", "rpc"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=tmp_path,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{_DRIFT}: `one --mode rpc` nie odpowiedział w 30 s")

    responses: dict[str, RpcResponse] = {}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            # `one` wypisuje też diagnostykę MCP poza protokołem.
            continue
        try:
            frame = parse_rpc_line(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(frame, RpcResponse) and frame.id:
            responses[frame.id] = frame

    for command in commands:
        response = responses.get(command.id)
        assert response is not None, (
            f"{_DRIFT}: brak odpowiedzi na {command.type} (id={command.id}); "
            f"stdout={proc.stdout[:500]!r}"
        )
        assert response.command == command.type, (
            f"{_DRIFT}: odpowiedź na {command.type} ma command={response.command!r}"
        )
        assert response.success is True, (
            f"{_DRIFT}: {command.type} zwróciło success=False: {response.error}"
        )
        assert isinstance(response.data, dict), (
            f"{_DRIFT}: {command.type} zwróciło data={type(response.data).__name__}"
        )

    state = responses["contract-state"].data
    assert isinstance(state.get("sessionId"), str) and state["sessionId"], (
        f"{_DRIFT}: get_state bez sessionId"
    )
    assert isinstance(state.get("model"), dict), f"{_DRIFT}: get_state bez model"
    preset = state.get("preset")
    assert isinstance(preset, dict), f"{_DRIFT}: get_state bez preset"
    assert isinstance(preset.get("id"), str) and preset["id"], (
        f"{_DRIFT}: get_state.preset bez id"
    )
    assert isinstance(preset.get("name"), str) and preset["name"], (
        f"{_DRIFT}: get_state.preset bez name"
    )

    messages = responses["contract-messages"].data
    assert isinstance(messages.get("messages"), list), (
        f"{_DRIFT}: get_messages bez listy messages"
    )

    questions = responses["contract-questions"].data
    assert isinstance(questions.get("questions"), list), (
        f"{_DRIFT}: get_pending_questions bez listy questions"
    )

    presets = responses["contract-presets"].data
    assert isinstance(presets.get("presets"), list) and presets["presets"], (
        f"{_DRIFT}: list_presets bez niepustej listy presets"
    )
    assert all(
        isinstance(item, dict) and item.get("id") and item.get("name")
        for item in presets["presets"]
    ), f"{_DRIFT}: list_presets zwraca wpis bez id/name"
