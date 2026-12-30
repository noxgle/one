"""Centralna konfiguracja Fone — env > ``config.json`` > defaults.

Kolejność źródeł dla każdej wartości:

1. zmienna środowiskowa ``FONE_*`` (najwyższy priorytet),
2. wartość z pliku ``config.json`` (domyślnie obok katalogu pakietu),
3. wartość domyślna zdefiniowana w tym module.

Wszystkie wartości są walidowane przy starcie. Błąd konfiguracji podnosi
``ConfigError``; entrypoint ``python -m fone.main`` zamienia go na
``SystemExit`` z jedną czytelną linią (bez tracebacku z głębi aplikacji).

Zmienne środowiskowe
--------------------
``FONE_CONFIG``
    Ścieżka do pliku JSON z konfiguracją (domyślnie ``config.json``
    w katalogu projektu).
``FONE_DATA_DIR``
    Katalog danych trwałych: baza SQLite, ``one-home``, workspace'y sesji
    i uploady (domyślnie ``./data``).
``FONE_LOG_LEVEL``
    Poziom logowania: ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR`` albo
    ``CRITICAL`` (domyślnie ``INFO``).
``FONE_LOG_FORMAT``
    ``json`` (domyślnie, produkcja) albo ``text`` (lokalny development).
``FONE_MAX_CONCURRENT_TASKS``
    Liczba równoległych zadań legacy mostu RPC (domyślnie 1).
``FONE_COMMAND_TIMEOUT``
    Limit czasu odpowiedzi komendy RPC w sekundach (domyślnie 120).
``FONE_ACCEPT_TIMEOUT``
    Limit czasu akceptacji promptu w sekundach (domyślnie 10).
``FONE_PROTOCOL_HANDSHAKE``
    Odpytywanie `get_protocol_info` przy starcie workera (T043); ``false``
    pomija handshake entirely i melduje werdykt ``disabled`` (domyślnie true).
``FONE_PROTOCOL_TIMEOUT``
    Limit czasowy jednej komendy handshake w sekundach, zakres 0.1–60
    (domyślnie 10).
``FONE_TEXT_FETCH_TIMEOUT``
    Limit czasu pobrania tekstu odpowiedzi w sekundach (domyślnie 10).
``FONE_JOB_WALLCLOCK_MAX``
    Twardy limit czasu całej tury joba w sekundach; ``0`` wyłącza limit
    (domyślnie 1800).
``FONE_IDLE_TIMEOUT``
    Czas bezczynności workera do eksmisji w sekundach (domyślnie 900).
``FONE_EVICTOR_INTERVAL``
    Interwał skanowania bezczynnych workerów w sekundach (domyślnie 30).
``FONE_MAX_SESSIONS``
    Maksymalna liczba sesji (domyślnie 8).
``FONE_MAX_QUEUED_PER_SESSION``
    Maksymalna liczba jobów oczekujących w kolejce jednej sesji
    (domyślnie 10).
``FONE_MAX_RUNNING_JOBS``
    Globalny limit równolegle wykonywanych jobów (domyślnie 8).
``FONE_MAX_MESSAGE_BYTES``
    Limit treści promptu w bajtach UTF-8 (domyślnie 32768).
``FONE_MAX_TRANSCRIPT_BYTES``
    Limit rozmiaru transkryptu joba w bajtach; ``0`` oznacza brak zapisu
    eventów, tylko licznik (domyślnie 5 MB).
``FONE_HOST``
    Adres nasłuchu HTTP (domyślnie ``127.0.0.1``; publiczny nasłuch tylko
    świadomie).
``FONE_PORT``
    Port nasłuchu HTTP w zakresie 1–65535 (domyślnie 8080).
``FONE_CORS_ORIGINS``
    Lista originów CORS rozdzielona przecinkami; pusta = brak CORS.
``FONE_TRUSTED_HOSTS``
    Lista dozwolonych nagłówków ``Host`` rozdzielona przecinkami; pusta =
    brak walidacji.
``FONE_PROXY_HEADERS``
    ``true``/``false`` — czy ufać nagłówkom ``X-Forwarded-*``
    (domyślnie ``false``).
``FONE_FORWARDED_ALLOW_IPS``
    Lista adresów proxy uprawnionych do ustawiania ``X-Forwarded-*``
    (domyślnie ``127.0.0.1``).
``FONE_MAX_BODY_BYTES``
    Maksymalny rozmiar body żądania HTTP w bajtach (domyślnie 64 MB).
``FONE_IDEMPOTENCY_TTL``
    Retencja kluczy idempotencji w sekundach (domyślnie 86400).
``FONE_JOB_EVENT_FLUSH_INTERVAL``
    Interwał flushowania eventów joba do bazy w sekundach (domyślnie 1.0).
``FONE_RATE_LIMIT_PROMPTS``
    Limit promptów na okno; ``0`` wyłącza limit (domyślnie 30).
``FONE_RATE_LIMIT_DEFAULT``
    Limit pozostałych żądań na okno; ``0`` wyłącza limit (domyślnie 300).
``FONE_RATE_LIMIT_AUTH``
    Limit odrzuconych prób uwierzytelniania na okno, liczony po adresie
    klienta (issue #71); ``0`` wyłącza limit (domyślnie 30).
``FONE_RATE_LIMIT_WINDOW``
    Długość okna rate-limitu w sekundach (domyślnie 60).
``FONE_API_KEYS``
    Lista kluczy Bearer rozdzielona przecinkami; pusta = uwierzytelnianie
    wyłączone (tylko tryb development).
``FONE_ONE_VERSION``
    Oczekiwana wersja procesu `one` (brama startowa workera, ADR-M03). Puste
    (domyślne) = brama wyłączona i zachowanie identyczne jak przed migracją.
    Przy niezgodności worker nie startuje, a ``/ready`` zgłasza
    ``process_pool: false``.

Plik ``config.json``
--------------------
Klucze najwyższego poziomu: ``data_dir``, ``log_level``, ``log_format``,
``max_concurrent_tasks``, ``command_timeout``, ``idempotency_ttl``,
``job_event_flush_interval`` oraz sekcje ``timeouts``, ``limits``,
``http`` i ``rate_limit``. Nieznane klucze są ignorowane (kompatybilność
w przód), ale znane klucze są walidowane typem i zakresem.
"""
from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Katalog projektu (rodzic katalogu pakietu ``fone``).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
#: Domyślna ścieżka pliku konfiguracji.
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
#: Domyślny katalog danych trwałych.
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
#: Domyślny limit treści promptu w bajtach UTF-8.
DEFAULT_MAX_MESSAGE_BYTES = 32768

#: Nazwa zmiennej z kluczami Bearer (czytana per żądanie).
ENV_API_KEYS = "FONE_API_KEYS"

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LOG_FORMATS = ("json", "text")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """Niepoprawna konfiguracja — start aplikacji jest przerywany."""


def _parse_value(
    kind: str,
    label: str,
    raw: Any,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    choices: Sequence[str] | None = None,
) -> Any:
    """Sparsuj i zwaliduj pojedynczą wartość konfiguracji.

    Args:
        kind: ``str``, ``path``, ``int``, ``float``, ``bool`` albo ``list``.
        label: Czytelna nazwa źródła (np. ``FONE_PORT`` albo
            ``config.json:http.port``) używana w komunikacie błędu.
        raw: Surowa wartość z env albo z pliku JSON.
        minimum: Dolna granica (włącznie) dla wartości liczbowych.
        maximum: Górna granica (włącznie) dla wartości liczbowych.
        choices: Dozwolone wartości dla ``kind="str"``.

    Raises:
        ConfigError: Wartość ma zły typ, jest poza zakresem albo spoza
            listy dozwolonych wartości.
    """
    if kind == "str":
        if not isinstance(raw, str):
            raise ConfigError(f"{label}={raw!r}: expected a string")
        if choices is not None and raw not in choices:
            allowed = ", ".join(choices)
            raise ConfigError(f"{label}={raw!r}: expected one of: {allowed}")
        return raw

    if kind == "path":
        if not isinstance(raw, (str, os.PathLike)):
            raise ConfigError(f"{label}={raw!r}: expected a filesystem path")
        return Path(raw).expanduser()

    if kind == "int":
        if isinstance(raw, bool):
            raise ConfigError(f"{label}={raw!r}: expected an integer")
        if isinstance(raw, float) and not raw.is_integer():
            raise ConfigError(f"{label}={raw!r}: expected an integer")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"{label}={raw!r}: expected an integer") from None
        if minimum is not None and value < minimum:
            raise ConfigError(f"{label}={value}: must be >= {minimum:g}")
        if maximum is not None and value > maximum:
            raise ConfigError(f"{label}={value}: must be <= {maximum:g}")
        return value

    if kind == "float":
        if isinstance(raw, bool):
            raise ConfigError(f"{label}={raw!r}: expected a number")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"{label}={raw!r}: expected a number") from None
        if not math.isfinite(value):
            raise ConfigError(f"{label}={raw!r}: expected a finite number")
        if minimum is not None and value < minimum:
            raise ConfigError(f"{label}={value:g}: must be >= {minimum:g}")
        if maximum is not None and value > maximum:
            raise ConfigError(f"{label}={value:g}: must be <= {maximum:g}")
        return value

    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            normalized = raw.strip().lower()
            if normalized in _TRUTHY:
                return True
            if normalized in _FALSY:
                return False
        raise ConfigError(
            f"{label}={raw!r}: expected a boolean (true/false, yes/no, on/off)"
        )

    if kind == "list":
        if isinstance(raw, str):
            items: list[Any] = raw.split(",")
        elif isinstance(raw, (list, tuple)):
            items = list(raw)
        else:
            raise ConfigError(
                f"{label}={raw!r}: expected a list or comma-separated string"
            )
        values: list[str] = []
        for item in items:
            if not isinstance(item, str):
                raise ConfigError(
                    f"{label}={item!r}: list items must be strings"
                )
            stripped = item.strip()
            if stripped:
                values.append(stripped)
        return values

    raise AssertionError(f"unknown config kind: {kind}")


def _resolve(
    kind: str,
    env_name: str,
    file_key: str | None,
    file_values: Mapping[str, Any] | None,
    default: Any,
    *,
    env: Mapping[str, str] | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
    choices: Sequence[str] | None = None,
    file_prefix: str = "",
) -> Any:
    """Rozwiąż wartość według kolejności env > plik > default.

    Pusty string w env jest traktowany jak brak wartości (12-factor).
    """
    source = os.environ if env is None else env
    raw_env = source.get(env_name)
    if raw_env is not None and raw_env != "":
        return _parse_value(
            kind,
            env_name,
            raw_env,
            minimum=minimum,
            maximum=maximum,
            choices=choices,
        )
    if (
        file_values is not None
        and file_key is not None
        and file_key in file_values
    ):
        return _parse_value(
            kind,
            f"config.json:{file_prefix}{file_key}",
            file_values[file_key],
            minimum=minimum,
            maximum=maximum,
            choices=choices,
        )
    return _parse_value(
        kind,
        f"default:{env_name}",
        default,
        minimum=minimum,
        maximum=maximum,
        choices=choices,
    )


def env_str(
    name: str,
    default: str,
    *,
    choices: Sequence[str] | None = None,
    source: Mapping[str, str] | None = None,
) -> str:
    """Odczytaj string z env (pusty string = brak wartości).

    Raises:
        ConfigError: Gdy wartość spoza ``choices``.
    """
    return _resolve("str", name, None, None, default, env=source, choices=choices)


def env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    source: Mapping[str, str] | None = None,
) -> int:
    """Odczytaj int z env i zwaliduj zakres.

    Raises:
        ConfigError: Gdy wartość nie jest liczbą całkowitą albo jest poza
            zakresem.
    """
    return _resolve(
        "int",
        name,
        None,
        None,
        default,
        env=source,
        minimum=minimum,
        maximum=maximum,
    )


def env_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    source: Mapping[str, str] | None = None,
) -> float:
    """Odczytaj float z env i zwaliduj zakres.

    Raises:
        ConfigError: Gdy wartość nie jest skończoną liczbą albo jest poza
            zakresem.
    """
    return _resolve(
        "float",
        name,
        None,
        None,
        default,
        env=source,
        minimum=minimum,
        maximum=maximum,
    )


def env_bool(
    name: str,
    default: bool,
    *,
    source: Mapping[str, str] | None = None,
) -> bool:
    """Odczytaj bool z env (``1/true/yes/on`` = True, ``0/false/no/off`` = False)."""
    return _resolve("bool", name, None, None, default, env=source)


def env_list(
    name: str,
    default: Sequence[str] = (),
    *,
    source: Mapping[str, str] | None = None,
) -> list[str]:
    """Odczytaj listę rozdzieloną przecinkami (puste elementy pomijane)."""
    return _resolve("list", name, None, None, list(default), env=source)


def load_api_keys(env: Mapping[str, str] | None = None) -> list[str]:
    """Wczytaj klucze Bearer z ``FONE_API_KEYS`` (lista po przecinku)."""
    source = os.environ if env is None else env
    raw = source.get(ENV_API_KEYS, "") or ""
    return [key.strip() for key in raw.split(",") if key.strip()]


def load_config_file(path: Path | None = None) -> dict[str, Any]:
    """Wczytaj plik JSON z konfiguracją.

    Brak pliku oznacza pustą konfigurację (same defaults). Błąd składni,
    uprawnień albo zły typ najwyższego poziomu kończy się ``ConfigError``.

    Raises:
        ConfigError: Plik istnieje, ale nie jest poprawnym obiektem JSON.
    """
    resolved = DEFAULT_CONFIG_PATH if path is None else Path(path)
    if not resolved.exists():
        return {}
    try:
        with open(resolved, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {resolved}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{resolved}: invalid JSON at line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from None
    if not isinstance(data, dict):
        raise ConfigError(
            f"{resolved}: top-level JSON value must be an object, "
            f"got {type(data).__name__}"
        )
    return data


def _section(config: Mapping[str, Any], name: str) -> dict[str, Any]:
    """Zwróć sekcję pliku konfiguracji (pusta, gdy jej nie ma)."""
    value = config.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(
            f"config.json: section {name!r} must be an object, "
            f"got {type(value).__name__}"
        )
    return dict(value)


@dataclass(frozen=True)
class TimeoutConfig:
    """Macierz timeoutów procesu `one` i jobów.

    Attributes:
        command_timeout: Maksymalny czas oczekiwania na odpowiedź komendy
            (bariera ``wait_for_idle``); domyślnie 120 s.
        accept_timeout: Maksymalny czas akceptacji promptu; domyślnie 10 s.
        text_fetch_timeout: Maksymalny czas pobrania tekstu asystenta.
        job_wallclock_max: Twardy limit czasu całej tury joba; po nim
            worker dostaje abort, a job kończy się jako ``timeout``.
            0 wyłącza limit.
        idle_timeout: Czas bezczynności workera do eksmisji; domyślnie 15 min.
        evictor_interval: Interwał skanowania bezczynnych workerów.
        protocol_handshake: Odpytywać `get_protocol_info` (T043); ``false``
            pomija handshake entirely (werdykt ``disabled``, zero RPC) —
            FONE działa dalej dokładnie jak przed T043.
        protocol_timeout: Deadline pojedynczej komendy handshake w sekundach
            (0.1–60); limituje zarówno odpowiedź jak i cały handshake.
    """

    command_timeout: float = 120.0
    accept_timeout: float = 10.0
    text_fetch_timeout: float = 10.0
    job_wallclock_max: float = 1800.0
    idle_timeout: float = 900.0
    evictor_interval: float = 30.0
    protocol_handshake: bool = True
    protocol_timeout: float = 10.0

    @classmethod
    def from_env(
        cls,
        *,
        command_timeout: float | None = None,
        defaults: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        file_prefix: str = "",
    ) -> TimeoutConfig:
        """Zbuduj konfigurację timeoutów (env > plik > defaults).

        Args:
            command_timeout: Opcjonalny fallback dla ``command_timeout``
                (zachowanie zgodności z ``config.json`` i starym API).
            defaults: Wartości z sekcji ``timeouts`` pliku konfiguracji.
            env: Opcjonalne źródło env (domyślnie ``os.environ``).
            file_prefix: Prefiks etykiety błędu dla wartości z pliku.
        """
        values = dict(defaults or {})
        if command_timeout is not None:
            values.setdefault("command_timeout", command_timeout)
        return cls(
            command_timeout=_resolve(
                "float",
                "FONE_COMMAND_TIMEOUT",
                "command_timeout",
                values,
                cls.command_timeout,
                env=env,
                minimum=0.0,
                file_prefix=file_prefix,
            ),
            accept_timeout=_resolve(
                "float",
                "FONE_ACCEPT_TIMEOUT",
                "accept_timeout",
                values,
                cls.accept_timeout,
                env=env,
                minimum=0.0,
                file_prefix=file_prefix,
            ),
            text_fetch_timeout=_resolve(
                "float",
                "FONE_TEXT_FETCH_TIMEOUT",
                "text_fetch_timeout",
                values,
                cls.text_fetch_timeout,
                env=env,
                minimum=0.0,
                file_prefix=file_prefix,
            ),
            job_wallclock_max=_resolve(
                "float",
                "FONE_JOB_WALLCLOCK_MAX",
                "job_wallclock_max",
                values,
                cls.job_wallclock_max,
                env=env,
                minimum=0.0,
                file_prefix=file_prefix,
            ),
            idle_timeout=_resolve(
                "float",
                "FONE_IDLE_TIMEOUT",
                "idle_timeout",
                values,
                cls.idle_timeout,
                env=env,
                minimum=0.0,
                file_prefix=file_prefix,
            ),
            evictor_interval=_resolve(
                "float",
                "FONE_EVICTOR_INTERVAL",
                "evictor_interval",
                values,
                cls.evictor_interval,
                env=env,
                minimum=0.01,
                file_prefix=file_prefix,
            ),
            protocol_handshake=_resolve(
                "bool",
                "FONE_PROTOCOL_HANDSHAKE",
                "protocol_handshake",
                values,
                cls.protocol_handshake,
                env=env,
                file_prefix=file_prefix,
            ),
            protocol_timeout=_resolve(
                "float",
                "FONE_PROTOCOL_TIMEOUT",
                "protocol_timeout",
                values,
                cls.protocol_timeout,
                env=env,
                minimum=0.1,
                maximum=60.0,
                file_prefix=file_prefix,
            ),
        )


@dataclass(frozen=True)
class LimitsConfig:
    """Limity zasobów, kolejki i rozmiarów payloadów.

    Attributes:
        max_sessions: Maksymalna liczba sesji; przekroczenie → 409
            ``session_limit``.
        max_queued_per_session: Maksymalna liczba jobów oczekujących
            w kolejce jednej sesji; przekroczenie → 409 ``queue_full``.
        max_running_jobs: Globalny limit równolegle wykonywanych jobów
            (semaphore).
        max_message_bytes: Maksymalny rozmiar treści promptu w UTF-8;
            przekroczenie → 422 ``validation``.
        max_transcript_bytes: Maksymalny rozmiar transkryptu joba w bajtach;
            0 oznacza brak zapisu eventów (tylko licznik).
    """

    max_sessions: int = 8
    max_queued_per_session: int = 10
    max_running_jobs: int = 8
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    max_transcript_bytes: int = 5 * 1024 * 1024

    @classmethod
    def from_env(
        cls,
        *,
        defaults: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        file_prefix: str = "",
    ) -> LimitsConfig:
        """Zbuduj limity (env > sekcja ``limits`` > defaults).

        Raises:
            ConfigError: Wartość nie jest liczbą całkowitą albo jest poza
                dozwolonym zakresem.
        """
        values = dict(defaults or {})
        return cls(
            max_sessions=_resolve(
                "int",
                "FONE_MAX_SESSIONS",
                "max_sessions",
                values,
                cls.max_sessions,
                env=env,
                minimum=1,
                file_prefix=file_prefix,
            ),
            max_queued_per_session=_resolve(
                "int",
                "FONE_MAX_QUEUED_PER_SESSION",
                "max_queued_per_session",
                values,
                cls.max_queued_per_session,
                env=env,
                minimum=0,
                file_prefix=file_prefix,
            ),
            max_running_jobs=_resolve(
                "int",
                "FONE_MAX_RUNNING_JOBS",
                "max_running_jobs",
                values,
                cls.max_running_jobs,
                env=env,
                minimum=1,
                file_prefix=file_prefix,
            ),
            max_message_bytes=_resolve(
                "int",
                "FONE_MAX_MESSAGE_BYTES",
                "max_message_bytes",
                values,
                cls.max_message_bytes,
                env=env,
                minimum=1,
                file_prefix=file_prefix,
            ),
            max_transcript_bytes=_resolve(
                "int",
                "FONE_MAX_TRANSCRIPT_BYTES",
                "max_transcript_bytes",
                values,
                cls.max_transcript_bytes,
                env=env,
                minimum=0,
                file_prefix=file_prefix,
            ),
        )


@dataclass(frozen=True)
class HttpConfig:
    """Konfiguracja warstwy HTTP: bind, CORS, trusted hosts i body limit.

    Attributes:
        host: Adres nasłuchu; domyślnie ``127.0.0.1`` (publiczny tylko
            świadomie przez ``FONE_HOST``).
        port: Port nasłuchu (1–65535).
        cors_origins: Allow-lista originów CORS; pusta = brak CORS.
        trusted_hosts: Allow-lista nagłówków ``Host``; pusta = brak walidacji.
        proxy_headers: Czy ufać nagłówkom ``X-Forwarded-*`` (reverse proxy).
        forwarded_allow_ips: Adresy proxy, którym wolno ustawiać nagłówki.
        max_body_bytes: Maksymalny rozmiar body żądania w bajtach.
    """

    host: str = "127.0.0.1"
    port: int = 8080
    cors_origins: tuple[str, ...] = ()
    trusted_hosts: tuple[str, ...] = ()
    proxy_headers: bool = False
    forwarded_allow_ips: str = "127.0.0.1"
    max_body_bytes: int = 64 * 1024 * 1024

    @classmethod
    def from_env(
        cls,
        *,
        defaults: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        file_prefix: str = "",
    ) -> HttpConfig:
        """Zbuduj konfigurację HTTP (env > sekcja ``http`` > defaults).

        Raises:
            ConfigError: Port albo limit body jest poza zakresem, a wartości
                bool/list mają zły typ.
        """
        values = dict(defaults or {})
        return cls(
            host=_resolve(
                "str",
                "FONE_HOST",
                "host",
                values,
                cls.host,
                env=env,
                file_prefix=file_prefix,
            ),
            port=_resolve(
                "int",
                "FONE_PORT",
                "port",
                values,
                cls.port,
                env=env,
                minimum=1,
                maximum=65535,
                file_prefix=file_prefix,
            ),
            cors_origins=tuple(
                _resolve(
                    "list",
                    "FONE_CORS_ORIGINS",
                    "cors_origins",
                    values,
                    list(cls.cors_origins),
                    env=env,
                    file_prefix=file_prefix,
                )
            ),
            trusted_hosts=tuple(
                _resolve(
                    "list",
                    "FONE_TRUSTED_HOSTS",
                    "trusted_hosts",
                    values,
                    list(cls.trusted_hosts),
                    env=env,
                    file_prefix=file_prefix,
                )
            ),
            proxy_headers=_resolve(
                "bool",
                "FONE_PROXY_HEADERS",
                "proxy_headers",
                values,
                cls.proxy_headers,
                env=env,
                file_prefix=file_prefix,
            ),
            forwarded_allow_ips=_resolve(
                "str",
                "FONE_FORWARDED_ALLOW_IPS",
                "forwarded_allow_ips",
                values,
                cls.forwarded_allow_ips,
                env=env,
                file_prefix=file_prefix,
            ),
            max_body_bytes=_resolve(
                "int",
                "FONE_MAX_BODY_BYTES",
                "max_body_bytes",
                values,
                cls.max_body_bytes,
                env=env,
                minimum=1,
                file_prefix=file_prefix,
            ),
        )


@dataclass(frozen=True)
class AppConfig:
    """Pełna konfiguracja aplikacji rozwiązana przy starcie.

    Attributes:
        data_dir: Katalog danych trwałych (DB, ``one-home``, workspace'y).
        config_path: Ścieżka użytego pliku ``config.json``.
        log_level: Poziom logowania (nazwa ``logging``).
        log_format: ``json`` albo ``text``.
        max_concurrent_tasks: Równoległość legacy mostu RPC.
        timeouts: Macierz timeoutów.
        limits: Limity sesji, kolejki i payloadów.
        http: Bind, CORS, trusted hosts i body limit.
        idempotency_ttl: Retencja kluczy idempotencji w sekundach.
        event_flush_interval: Interwał flushowania eventów joba.
        rate_limit_prompts: Limit promptów na okno (0 = bez limitu).
        rate_limit_default: Limit pozostałych żądań na okno (0 = bez limitu).
        rate_limit_auth: Limit odrzuconych prób auth na okno, liczony po
            adresie klienta (0 = bez limitu; issue #71).
        rate_limit_window: Długość okna rate-limitu w sekundach.
    """

    data_dir: Path
    config_path: Path
    log_level: str
    log_format: str
    max_concurrent_tasks: int
    timeouts: TimeoutConfig
    limits: LimitsConfig
    http: HttpConfig
    idempotency_ttl: float
    event_flush_interval: float
    rate_limit_prompts: int
    rate_limit_default: int
    rate_limit_auth: int
    rate_limit_window: float
    one_version: str | None

    @classmethod
    def load(
        cls,
        *,
        config_path: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> AppConfig:
        """Wczytaj i zwaliduj całą konfigurację.

        Args:
            config_path: Jawna ścieżka pliku; gdy pominięta, używana jest
                ``FONE_CONFIG`` albo ``config.json`` w katalogu projektu.
            env: Opcjonalne źródło env (domyślnie ``os.environ``); ułatwia
                testy bez modyfikowania procesu.

        Raises:
            ConfigError: Niepoprawny plik, typ albo zakres którejkolwiek
                wartości.
        """
        source = os.environ if env is None else env
        if config_path is None:
            configured = source.get("FONE_CONFIG") or ""
            config_path = Path(configured).expanduser() if configured else DEFAULT_CONFIG_PATH
        else:
            config_path = Path(config_path).expanduser()

        file_config = load_config_file(config_path)

        timeout_values = _section(file_config, "timeouts")
        if "command_timeout" in file_config:
            # Zgodność z dotychczasowym config.json (klucz najwyższego poziomu).
            timeout_values.setdefault(
                "command_timeout", file_config["command_timeout"]
            )
        limit_values = _section(file_config, "limits")
        http_values = _section(file_config, "http")
        rate_values = _section(file_config, "rate_limit")

        data_dir = _resolve(
            "path",
            "FONE_DATA_DIR",
            "data_dir",
            file_config,
            DEFAULT_DATA_DIR,
            env=source,
        )
        if data_dir.exists() and not data_dir.is_dir():
            raise ConfigError(
                f"data directory {data_dir} exists but is not a directory"
            )

        return cls(
            data_dir=data_dir,
            config_path=config_path,
            log_level=_resolve(
                "str",
                "FONE_LOG_LEVEL",
                "log_level",
                file_config,
                "INFO",
                env=source,
                choices=_LOG_LEVELS,
            ),
            log_format=_resolve(
                "str",
                "FONE_LOG_FORMAT",
                "log_format",
                file_config,
                "json",
                env=source,
                choices=_LOG_FORMATS,
            ),
            max_concurrent_tasks=_resolve(
                "int",
                "FONE_MAX_CONCURRENT_TASKS",
                "max_concurrent_tasks",
                file_config,
                1,
                env=source,
                minimum=1,
            ),
            timeouts=TimeoutConfig.from_env(
                defaults=timeout_values,
                env=source,
                file_prefix="timeouts.",
            ),
            limits=LimitsConfig.from_env(
                defaults=limit_values,
                env=source,
                file_prefix="limits.",
            ),
            http=HttpConfig.from_env(
                defaults=http_values,
                env=source,
                file_prefix="http.",
            ),
            idempotency_ttl=_resolve(
                "float",
                "FONE_IDEMPOTENCY_TTL",
                "idempotency_ttl",
                file_config,
                86400.0,
                env=source,
                minimum=0.0,
            ),
            event_flush_interval=_resolve(
                "float",
                "FONE_JOB_EVENT_FLUSH_INTERVAL",
                "job_event_flush_interval",
                file_config,
                1.0,
                env=source,
                minimum=0.01,
            ),
            rate_limit_prompts=_resolve(
                "int",
                "FONE_RATE_LIMIT_PROMPTS",
                "prompts",
                rate_values,
                30,
                env=source,
                minimum=0,
                file_prefix="rate_limit.",
            ),
            rate_limit_default=_resolve(
                "int",
                "FONE_RATE_LIMIT_DEFAULT",
                "default",
                rate_values,
                300,
                env=source,
                minimum=0,
                file_prefix="rate_limit.",
            ),
            rate_limit_auth=_resolve(
                "int",
                "FONE_RATE_LIMIT_AUTH",
                "auth",
                rate_values,
                30,
                env=source,
                minimum=0,
                file_prefix="rate_limit.",
            ),
            rate_limit_window=_resolve(
                "float",
                "FONE_RATE_LIMIT_WINDOW",
                "window",
                rate_values,
                60.0,
                env=source,
                minimum=1.0,
                file_prefix="rate_limit.",
            ),
            # Domyślnie puste = brama wersji wyłączona (12-factor: pusty env znaczy
            # "brak wartości", patrz _resolve). Nie ma wartości domyślnej, żeby
            # FONE nie zakładał z góry wersji ONE innej niż ta w obrazie.
            one_version=_resolve(
                "str",
                "FONE_ONE_VERSION",
                "one_version",
                file_config,
                "",
                env=source,
            ),
        )
