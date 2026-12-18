"""Testy kontraktowe RPC z REALNYM procesem `one --mode rpc` (T041).

Warstwa ponad `test_rpc_contract_commands.py`: zamiast mockowanego klienta
uruchamiamy prawdziwy proces ONE i sprawdzamy kształt ramek, barierę
`wait_for_idle` i korelację `id`/`requestId` dokładnie tak, jak konsumuje je
`fone/rpc_bridge.py`.

Provider jest kontrolowany i lokalny — żadnej sieci publicznej, żadnych płatnych
wywołań:
  * domyślnie: loopback fake OpenAI provider z `scripts/fake_openai_provider.py`
    (serwer HTTP na 127.0.0.1, deterministyczna odpowiedź kończąca turę),
  * opcjonalnie: realny backend OpenAI-compatible (np. llama.cpp) podany przez
    `FONE_TEST_LLAMA_URL` + `FONE_TEST_LLAMA_MODEL`, używany gdy jest osiągalny.

Uruchomienie:
    cd services/fone && .venv/bin/python -m pytest -q tests/test_rpc_live_contract.py -m integration
    FONE_TEST_LLAMA_URL=http://192.168.200.19:8089 FONE_TEST_LLAMA_MODEL=qwen4-iq3s \
      bash services/fone/scripts/docker_integration.sh

Testy są oznaczone markerem `integration`, więc domyślny suite je deselectuje
(`addopts = -m "not integration"`). Niekompletne środowisko → `skip` z czytelnym
powodem, nigdy FAIL.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from fone.models import RpcCommand
from fone.rpc_bridge import OneRPCBridge, ProcessDiedError
from fone.version_gate import (
    DEFAULT_RPC_COMMAND,
    parse_expected_version,
    version_command_for,
)

pytestmark = pytest.mark.integration

#: Marker błędu kontraktu — wskazuje dokument (T005) i ADR-001.
_DRIFT = "protokół dryfował — zobacz services/fone/docs/RPC_USAGE.md (T005) i ADR-001"

#: Katalog pakietu FONE: `services/fone/` w monorepo albo `/app` w obrazie testowym.
_FONE_ROOT = Path(__file__).resolve().parents[1]

#: Prompt, który nie generuje dużego transkryptu.
CHEAP_PROMPT = "Odpowiedz jednym slowem: ok"

#: Odpowiedź fake providera: tura kończy się natychmiast narzędziem `finish`.
_FINISH_REPLY = '{"tool":"finish","args":{"summary":"ok","goal_success":true}}'

#: Backend, który na pewno nie istnieje (RFC 5737 TEST-NET-1) — scenariusz błędu.
UNREACHABLE_URL = "http://192.0.2.1:9"

PROMPT_TIMEOUT = float(os.getenv("FONE_TEST_PROMPT_TIMEOUT", "180"))


# ── Środowisko testowe ────────────────────────────────────────────────────


def _monorepo_root() -> Path | None:
    """Korzeń monorepo: katalog zawierający `one/config.py` (albo None w obrazie)."""
    for candidate in (_FONE_ROOT, *_FONE_ROOT.parents):
        if (candidate / "one" / "config.py").is_file():
            return candidate
    return Path("/app") if Path("/app/fone").is_dir() else None


def _fake_provider_module_path() -> Path:
    """Ścieżka `scripts/fake_openai_provider.py` w korzeniu monorepo."""
    root = _monorepo_root()
    if root is None:
        return Path("scripts/fake_openai_provider.py")
    return root / "scripts" / "fake_openai_provider.py"


def _candidate_one_commands() -> list[list[str]]:
    """Kandydaci na realny executalbe `one`.

    FONE celowo NIE zależy od pakietu `one-agent` (ONE jest procesem na `$PATH`),
    więc w monorepo szukamy najpierw venva ONE z tego samego repo.
    """
    override = os.getenv("FONE_TEST_ONE_COMMAND")
    if override:
        return [shlex.split(override)]

    candidates: list[list[str]] = []
    root = _monorepo_root()
    repo_venv = (root / ".venv" / "bin" / "one") if root is not None else None
    if repo_venv.exists():
        candidates.append([str(repo_venv), *DEFAULT_RPC_COMMAND[1:]])
    found = shutil.which("one")
    if found:
        candidates.append([found, *DEFAULT_RPC_COMMAND[1:]])
    return candidates


def _working_one_command() -> list[str] | None:
    """Pierwszy kandydat odpowiadający `--version` (exit 0).

    To ten sam probe, którego używa startowa brama wersji workera (ADR-M03),
    więc test potwierdza jednocześnie, że worker FONE znajdzie ten proces.
    """
    for candidate in _candidate_one_commands():
        try:
            # Ten sam probe co startowa brama wersji workera (ADR-M03):
            # `<exec z komendy spawnu> --version`.
            probe = subprocess.run(
                version_command_for(candidate),
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0 and probe.stdout.strip():
            return candidate
    return None


def _load_fake_provider():
    """Załaduj `scripts/fake_openai_provider.py` (korzeń monorepo albo obraz /app)."""
    candidates = [
        Path(os.getenv("FONE_TEST_FAKE_PROVIDER", "")),
        _fake_provider_module_path(),
        Path("/app/scripts/fake_openai_provider.py"),
    ]
    for path in candidates:
        if path and path.is_file():
            spec = importlib.util.spec_from_file_location("fone_fake_openai_provider", path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.FakeOpenAIProvider
    return None


def _backend_reachable(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


@contextmanager
def _one_home(tmp_path: Path, *, provider: str, model: str, base_url: str) -> Iterator[Path]:
    """Izolowany one-home: własny models.json + settings.json, bez stanu hosta."""
    home = tmp_path / "one-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    provider: [
                        {
                            "id": model,
                            "url": base_url,
                            "contextWindow": int(os.getenv("FONE_TEST_LLAMA_CONTEXT", "32768")),
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # `defaultThinkingLevel` jest celowo pominięty: poziom "off"/"on" powoduje,
    # że adapter llama.cpp wysyła `chat_template_kwargs.enable_thinking`, a serwery
    # ustawiające `reasoning_effort` po swojej stronie odrzucają takie połączenie.
    (home / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": provider,
                "defaultModel": model,
                "defaultTemperature": 0.2,
                "enabledModels": [f"{provider}/{model}"],
                "subagents": {"enabled": False},
                "mcpServers": {},
                "tools": {"maxSteps": 6, "approval": False},
            }
        ),
        encoding="utf-8",
    )
    yield home


def _home_env(home: Path, *, loopback_key: bool) -> dict[str, str]:
    """Środowisko spawnu: izolowany one-home, bez sekrecji hosta."""
    values = {
        "ONE_CODING_AGENT_DIR": str(home),
        "HOME": str(home / "home"),
        "PYTHONUTF8": "1",
        # Klucz do loopback fake providera — nie jest sekretem i nie trafia do logów.
        "OPENAI_API_KEY": "fake-loopback" if loopback_key else "",
    }
    return {key: value for key, value in values.items() if value}


@contextmanager
def _live_process(tmp_path: Path, *, base_url: str | None = None) -> Iterator[tuple]:
    """Spawn realnego `one --mode rpc` z kontrolowanym providerem.

    Yields: (rpc_command, env, provider_requests, uses_loopback_fake).
    """
    one_command = _working_one_command()
    if one_command is None:
        pytest.skip("real `one` executable not available (no --version probe succeeded)")

    configured = base_url if base_url is not None else os.getenv("FONE_TEST_LLAMA_URL", "")
    provider = os.getenv("FONE_TEST_PROVIDER", "llama.cpp")
    model = os.getenv("FONE_TEST_LLAMA_MODEL", "local")

    if configured and _backend_reachable(configured):
        with _one_home(tmp_path, provider=provider, model=model, base_url=configured) as home:
            yield [*one_command, "--provider", provider, "--model", model], _home_env(
                home, loopback_key=False
            ), [], False
        return

    if base_url is not None:
        # Wymuszony nieosiągalny backend: bez fake providera, requesty nie padną.
        with _one_home(tmp_path, provider=provider, model=model, base_url=base_url) as home:
            yield [*one_command, "--provider", provider, "--model", model], _home_env(
                home, loopback_key=False
            ), [], False
        return

    fake_cls = _load_fake_provider()
    if fake_cls is None:
        pytest.skip("scripts/fake_openai_provider.py not found (no controllable provider)")
    fake = fake_cls([_FINISH_REPLY])
    with fake as started:
        with _one_home(tmp_path, provider="openai", model="gpt-4.1", base_url=started.base_url) as home:
            yield [*one_command, "--provider", "openai", "--model", "gpt-4.1"], _home_env(
                home, loopback_key=True
            ), started.requests, True


@pytest.fixture(scope="module")
def _require_live_environment() -> None:
    """Pomiń cały moduł, gdy brak realnego `one` albo kontroli nad providerem."""
    if _working_one_command() is None:
        pytest.skip("real `one` executable not available")
    if not os.getenv("FONE_TEST_LLAMA_URL") and _load_fake_provider() is None:
        pytest.skip("no controllable provider (scripts/fake_openai_provider.py missing)")


def _assert_response_frame(frame: dict, *, command: str, request_id: str) -> None:
    missing = {"id", "type", "command", "success"} - set(frame)
    assert not missing, f"{_DRIFT}: ramka odpowiedzi brakuje pól {sorted(missing)}: {frame}"
    assert frame["type"] == "response", f"{_DRIFT}: type != response: {frame}"
    assert frame["command"] == command, f"{_DRIFT}: command={frame['command']!r} != {command!r}"
    assert frame["id"] == request_id, f"{_DRIFT}: id {frame['id']!r} != {request_id!r}"
    assert isinstance(frame["success"], bool), f"{_DRIFT}: success nie jest bool: {frame}"


def _dockerfile_path() -> Path | None:
    """Ścieżka Dockerfile FONE: monorepo albo obraz testowy (/app)."""
    for path in (_FONE_ROOT / "Dockerfile", Path("/app/Dockerfile")):
        if path.is_file():
            return path
    return None


def _dockerfile_pin() -> str | None:
    """Pin wersji `one` z Dockerfile FONE (albo None, gdy pliku nie ma)."""
    pin_path = _dockerfile_path()
    if pin_path is None:
        return None
    match = re.search(r"^ARG ONE_AGENT_VERSION=(\S+)", pin_path.read_text(encoding="utf-8"), re.M)
    return match.group(1) if match else None


# ── Testy ────────────────────────────────────────────────────────────────


def test_real_process_answers_get_state_with_correlated_frame(
    tmp_path: Path, _require_live_environment
) -> None:
    """Start realnego procesu i `get_state`: ramka `response` z danymi sesji."""
    with _live_process(tmp_path) as (command, env, _requests, _fake):
        bridge = OneRPCBridge(
            command_timeout=PROMPT_TIMEOUT,
            accept_timeout=30.0,
            text_fetch_timeout=30.0,
            rpc_command=command,
            cwd=tmp_path,
            env=env,
            log_tag="live-state",
        )

        async def run() -> dict:
            await bridge.start()
            try:
                return await bridge.send_command(RpcCommand(id="live-state-1", type="get_state"))
            finally:
                await bridge.stop()

        frame = asyncio.run(run())

    _assert_response_frame(frame, command="get_state", request_id="live-state-1")
    assert frame["success"] is True, f"{_DRIFT}: realny `one` odrzucił get_state: {frame}"
    data = frame["data"]
    assert isinstance(data, dict), f"{_DRIFT}: data get_state nie jest obiektem: {data!r}"
    for key in ("sessionId", "sessionFile", "messageCount"):
        assert key in data, f"{_DRIFT}: get_state bez {key!r}: {sorted(data)}"


def test_real_turn_completes_through_wait_for_idle_barrier(
    tmp_path: Path, _require_live_environment
) -> None:
    """Pełna tura na żywym procesie: akceptacja → eventy bez `id` → bariera → tekst."""
    with _live_process(tmp_path) as (command, env, requests, uses_fake):
        bridge = OneRPCBridge(
            command_timeout=PROMPT_TIMEOUT,
            accept_timeout=60.0,
            text_fetch_timeout=30.0,
            rpc_command=command,
            cwd=tmp_path,
            env=env,
            log_tag="live-turn",
        )
        events: list[dict] = []

        async def run() -> dict:
            await bridge.start()
            try:
                return await bridge.run_prompt(
                    "live-turn-1", CHEAP_PROMPT, on_event=lambda event: events.append(dict(event))
                )
            finally:
                await bridge.stop()

        result = asyncio.run(run())

    if uses_fake:
        assert requests, f"{_DRIFT}: loopback provider nie otrzymał żądania: {requests!r}"
    assert result["status"] == "completed", f"{_DRIFT}: tura nie zakończona: {result}"
    assert result["result_text"] == "ok", (
        f"{_DRIFT}: result_text={result['result_text']!r} (oczekiwano 'ok' z kontrolowanego providera)"
    )

    types = {event["type"] for event in events}
    required = {"agent_start", "turn_start", "turn_end", "agent_end"}
    assert required <= types, f"{_DRIFT}: brakuje zdarzeń tury {sorted(required - types)}: {types}"

    # Korelacja realnego procesu: `requestId` niosą `agent_start` i `agent_end`
    # (nie każde zdarzenie pośrednie — `turn_end` go nie zawiera). `id` komendy
    # nigdy nie pojawia się w zdarzeniach sesji.
    for name in ("agent_start", "agent_end"):
        event = next(event for event in events if event["type"] == name)
        assert "id" not in event, f"{_DRIFT}: zdarzenie {name} ma pole `id`: {event}"
        assert event.get("requestId") == "live-turn-1", (
            f"{_DRIFT}: {name} nie koreluje z requestId: {event}"
        )
    turn_end = next(event for event in events if event["type"] == "turn_end")
    assert "id" not in turn_end, f"{_DRIFT}: zdarzenie sesji ma pole `id`: {turn_end}"
    assert turn_end.get("ok") is True, f"{_DRIFT}: turn_end.ok nie jest True: {turn_end}"
    assert result["event_count"] == len(events), (
        f"{_DRIFT}: event_count={result['event_count']} != {len(events)}"
    )
    assert bridge.unparseable_count == 0, (
        f"{_DRIFT}: realny proces wysłał linie nieparsowalne: {bridge.unparseable_count}"
    )


def test_real_process_answers_control_commands_with_correlated_frames(
    tmp_path: Path, _require_live_environment
) -> None:
    """`steer`, `follow_up`, `get_pending_questions`, `abort`: ramki `response` z `id`."""
    with _live_process(tmp_path) as (command, env, _requests, _fake):
        bridge = OneRPCBridge(
            command_timeout=PROMPT_TIMEOUT,
            accept_timeout=60.0,
            text_fetch_timeout=30.0,
            rpc_command=command,
            cwd=tmp_path,
            env=env,
            log_tag="live-control",
        )

        async def run() -> dict[str, dict]:
            await bridge.start()
            frames: dict[str, dict] = {}
            try:
                # Najpierw tura (sterowanie ma sens na żywej sesji), potem komendy.
                await bridge.run_prompt("live-ctl-turn", CHEAP_PROMPT)
                for name, fields in (
                    ("steer", {"message": "nowa instrukcja"}),
                    ("follow_up", {"message": "nastepna tura"}),
                    ("get_pending_questions", {}),
                    ("abort", {}),
                ):
                    frames[name] = await bridge.send_command(
                        RpcCommand(id=f"live-ctl-{name}", type=name, **fields)
                    )
                return frames
            finally:
                await bridge.stop()

        frames = asyncio.run(run())

    for name, frame in frames.items():
        _assert_response_frame(frame, command=name, request_id=f"live-ctl-{name}")
        assert frame["success"] is True, (
            f"{_DRIFT}: realny `one` nie obsługuje {name!r}: {frame.get('error')!r}"
        )
    questions = (frames["get_pending_questions"].get("data") or {}).get("questions")
    assert isinstance(questions, list), f"{_DRIFT}: data.questions nie jest listą: {questions!r}"


def test_real_process_reports_prompt_error_on_unreachable_provider(
    tmp_path: Path, _require_live_environment
) -> None:
    """Provider niedostępny: bariera rozwiązywana albo tura `failed` — bez craszu mostu."""
    with _live_process(tmp_path, base_url=UNREACHABLE_URL) as (command, env, _requests, _fake):
        bridge = OneRPCBridge(
            command_timeout=90.0,
            accept_timeout=30.0,
            text_fetch_timeout=15.0,
            rpc_command=command,
            cwd=tmp_path,
            env=env,
            log_tag="live-error",
        )
        routed: list[str] = []
        original_route = bridge._route_line

        def spy(line: str) -> None:
            routed.append(line)
            original_route(line)

        bridge._route_line = spy  # type: ignore[method-assign]

        async def run() -> dict | str:
            await bridge.start()
            try:
                return await bridge.run_prompt("live-err-1", CHEAP_PROMPT)
            except (ProcessDiedError, TimeoutError) as exc:
                return f"{type(exc).__name__}"
            finally:
                await bridge.stop()

        outcome = asyncio.run(run())

    if isinstance(outcome, dict):
        assert outcome["status"] == "failed", (
            f"{_DRIFT}: tura z niedostępnym providerem nie jest failed: {outcome['status']}"
        )
        assert isinstance(outcome["error"], str) and outcome["error"], (
            f"{_DRIFT}: brak komunikatu błędu: {outcome}"
        )
    else:
        # Śmierć procesu bez bariery też jest dopuszczalnym zachowaniem —
        # istotne, że most to wykrywa zamiast wisieć.
        assert outcome in {"ProcessDiedError", "TimeoutError"}, f"{_DRIFT}: {outcome!r}"

    for line in routed:
        if '"prompt_error"' not in line:
            continue
        frame = json.loads(line)
        assert frame.get("requestId") == "live-err-1", (
            f"{_DRIFT}: prompt_error.requestId nie koreluje: {frame}"
        )
        assert isinstance(frame.get("error"), str) and frame["error"], (
            f"{_DRIFT}: prompt_error.error pusty: {frame}"
        )
    assert bridge.unparseable_count == 0, f"{_DRIFT}: nieparsowalne linie: {bridge.unparseable_count}"


def test_real_process_exits_on_stdin_close(tmp_path: Path, _require_live_environment) -> None:
    """EOF na stdin kończy realny proces; most to zauważa (exit_event)."""
    with _live_process(tmp_path) as (command, env, _requests, _fake):
        bridge = OneRPCBridge(
            command_timeout=30.0,
            accept_timeout=30.0,
            rpc_command=command,
            cwd=tmp_path,
            env=env,
            log_tag="live-eof",
        )

        async def run() -> bool:
            await bridge.start()
            try:
                assert bridge._process is not None and bridge._process.stdin is not None
                bridge._process.stdin.close()
                await asyncio.wait_for(bridge.exit_event.wait(), timeout=30.0)
                return True
            finally:
                await bridge.stop()

        exited = asyncio.run(run())

    assert exited is True, f"{_DRIFT}: EOF nie zamknął realnego procesu `one`"


def test_spawned_version_matches_the_repo_pin(tmp_path: Path, _require_live_environment) -> None:
    """Wersja realnego procesu = pin z Dockerfile/compose (podstawa bramy ADR-M03)."""
    one_command = _working_one_command()
    assert one_command is not None
    probe = subprocess.run(
        version_command_for(one_command), text=True, capture_output=True, timeout=30, check=False
    )
    assert probe.returncode == 0, f"{_DRIFT}: `one --version` błąd: {probe.stderr[:200]}"
    actual = probe.stdout.strip()

    pin = _dockerfile_pin()
    if pin is None:
        pytest.skip("no ARG ONE_AGENT_VERSION pin reachable (container layout?)")

    assert parse_expected_version(pin) == pin, f"{_DRIFT}: pin {pin!r} nie jest pełnym semver"
    assert actual == pin, (
        f"wersja `one` ({actual}) != pin FONE ({pin}); zaktualizuj ONE_AGENT_VERSION "
        "w services/fone/Dockerfile i compose.yml albo przebuduj obraz z tego commitu"
    )
