"""Testy centralnej konfiguracji: env > config.json > defaults i fail-fast."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fone.config import (
    DEFAULT_DATA_DIR,
    AppConfig,
    ConfigError,
    HttpConfig,
    LimitsConfig,
    TimeoutConfig,
    load_api_keys,
    load_config_file,
)
from fone.logging_conf import configure_logging

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _write_config(tmp_path: Path, payload: object) -> Path:
    """Zapisz tymczasowy plik konfiguracji i zwróć jego ścieżkę."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_defaults_without_config_file(tmp_path: Path) -> None:
    """Brak pliku i env oznacza komplet wartości domyślnych."""
    config = AppConfig.load(
        config_path=tmp_path / "missing.json", env={}
    )

    assert config.data_dir == DEFAULT_DATA_DIR
    assert config.config_path == tmp_path / "missing.json"
    assert config.log_level == "INFO"
    assert config.log_format == "json"
    assert config.max_concurrent_tasks == 1
    assert config.timeouts == TimeoutConfig()
    assert config.limits == LimitsConfig()
    assert config.http == HttpConfig()
    assert config.idempotency_ttl == 86400.0
    assert config.event_flush_interval == 1.0
    assert config.rate_limit_prompts == 30
    assert config.rate_limit_default == 300
    assert config.rate_limit_auth == 30
    assert config.rate_limit_window == 60.0


def test_legacy_config_json_still_works(tmp_path: Path) -> None:
    """Dotychczasowy config.json (3 klucze) działa bez zmian."""
    path = _write_config(
        tmp_path,
        {
            "max_concurrent_tasks": 2,
            "command_timeout": 42.5,
            "log_level": "DEBUG",
        },
    )

    config = AppConfig.load(config_path=path, env={})

    assert config.max_concurrent_tasks == 2
    assert config.timeouts.command_timeout == 42.5
    assert config.log_level == "DEBUG"


def test_env_overrides_config_file_and_nested_sections(tmp_path: Path) -> None:
    """Env ma pierwszeństwo; sekcje timeouts/limits/http/rate_limit są czytane."""
    path = _write_config(
        tmp_path,
        {
            "log_level": "WARNING",
            "timeouts": {"accept_timeout": 3.0, "job_wallclock_max": 60.0},
            "limits": {"max_sessions": 2, "max_message_bytes": 1024},
            "http": {"port": 9000, "cors_origins": ["https://a.example"]},
            "rate_limit": {"prompts": 5, "auth": 9, "window": 30.0},
        },
    )

    config = AppConfig.load(
        config_path=path,
        env={
            "FONE_LOG_LEVEL": "ERROR",
            "FONE_PORT": "9100",
            "FONE_MAX_SESSIONS": "3",
            "FONE_RATE_LIMIT_PROMPTS": "7",
            "FONE_RATE_LIMIT_AUTH": "4",
        },
    )

    assert config.log_level == "ERROR"
    assert config.http.port == 9100
    assert config.http.cors_origins == ("https://a.example",)
    assert config.limits.max_sessions == 3
    assert config.limits.max_message_bytes == 1024
    assert config.timeouts.accept_timeout == 3.0
    assert config.timeouts.job_wallclock_max == 60.0
    assert config.rate_limit_prompts == 7
    assert config.rate_limit_auth == 4
    assert config.rate_limit_window == 30.0


def test_fone_config_env_points_to_file(tmp_path: Path) -> None:
    """``FONE_CONFIG`` wybiera plik, gdy ścieżka nie jest podana jawnie."""
    path = _write_config(tmp_path, {"http": {"port": 9999}})

    config = AppConfig.load(env={"FONE_CONFIG": str(path)})

    assert config.config_path == path
    assert config.http.port == 9999


def test_invalid_json_and_non_object_are_rejected(tmp_path: Path) -> None:
    """Uszkodzony JSON i zły typ najwyższego poziomu dają czytelny błąd."""
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_config_file(broken)

    array = tmp_path / "array.json"
    array.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError, match="must be an object"):
        load_config_file(array)


def test_invalid_env_value_reports_variable_name(tmp_path: Path) -> None:
    """Błąd env wskazuje zmienną, wartość i oczekiwany zakres."""
    with pytest.raises(ConfigError, match="FONE_PORT=.*not-a-port"):
        AppConfig.load(config_path=tmp_path / "missing.json", env={
            "FONE_PORT": "not-a-port",
        })

    with pytest.raises(ConfigError, match="FONE_MAX_SESSIONS=0"):
        AppConfig.load(config_path=tmp_path / "missing.json", env={
            "FONE_MAX_SESSIONS": "0",
        })


def test_invalid_file_value_reports_section_and_key(tmp_path: Path) -> None:
    """Błąd w pliku wskazuje sekcję i klucz, nie tylko ogólny komunikat."""
    path = _write_config(tmp_path, {"http": {"port": 70000}})

    with pytest.raises(ConfigError, match=r"config\.json:http\.port=70000"):
        AppConfig.load(config_path=path, env={})


def test_bool_and_list_parsing(tmp_path: Path) -> None:
    """Bool akceptuje typowe warianty, a listy są czyszczone z białych znaków."""
    config = AppConfig.load(
        config_path=tmp_path / "missing.json",
        env={
            "FONE_PROXY_HEADERS": "YES",
            "FONE_CORS_ORIGINS": " https://a.example, , https://b.example ",
            "FONE_TRUSTED_HOSTS": "a.example,b.example",
        },
    )

    assert config.http.proxy_headers is True
    assert config.http.cors_origins == (
        "https://a.example",
        "https://b.example",
    )
    assert config.http.trusted_hosts == ("a.example", "b.example")

    with pytest.raises(ConfigError, match="FONE_PROXY_HEADERS"):
        AppConfig.load(
            config_path=tmp_path / "missing.json",
            env={"FONE_PROXY_HEADERS": "maybe"},
        )


def test_log_level_and_format_choices(tmp_path: Path) -> None:
    """Poziom i format logowania są ograniczone do znanych wartości."""
    with pytest.raises(ConfigError, match="FONE_LOG_LEVEL"):
        AppConfig.load(
            config_path=tmp_path / "missing.json",
            env={"FONE_LOG_LEVEL": "VERBOSE"},
        )
    with pytest.raises(ConfigError, match="FONE_LOG_FORMAT"):
        AppConfig.load(
            config_path=tmp_path / "missing.json",
            env={"FONE_LOG_FORMAT": "yaml"},
        )


def test_configure_logging_rejects_unknown_values() -> None:
    """``configure_logging`` waliduje argumenty zamiast cichego fallbacku."""
    with pytest.raises(ConfigError, match="FONE_LOG_LEVEL"):
        configure_logging(level="VERBOSE")
    with pytest.raises(ConfigError, match="FONE_LOG_FORMAT"):
        configure_logging(fmt="yaml")


def test_data_dir_must_be_a_directory(tmp_path: Path) -> None:
    """Ścieżka danych wskazująca plik zatrzymuje start."""
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")

    with pytest.raises(ConfigError, match="not a directory"):
        AppConfig.load(
            config_path=tmp_path / "missing.json",
            env={"FONE_DATA_DIR": str(file_path)},
        )


def test_empty_env_is_treated_as_unset(tmp_path: Path) -> None:
    """Pusty string w env nie nadpisuje wartości z pliku."""
    path = _write_config(tmp_path, {"log_level": "DEBUG"})

    config = AppConfig.load(config_path=path, env={"FONE_LOG_LEVEL": ""})

    assert config.log_level == "DEBUG"


def test_load_api_keys_parses_csv() -> None:
    """Klucze Bearer są centralnie parsowane z CSV."""
    assert load_api_keys({"FONE_API_KEYS": " key-a, key-b ,, "}) == [
        "key-a",
        "key-b",
    ]
    assert load_api_keys({}) == []


def test_entrypoint_fails_fast_with_one_clear_line() -> None:
    """Invalid env kończy import jedną linią ``Configuration error`` bez tracebacku."""
    env = dict(os.environ)
    env.update(
        {
            "FONE_PORT": "not-a-port",
            "FONE_API_KEYS": "",
            "PYTHONPATH": str(_PROJECT_ROOT),
        }
    )

    result = subprocess.run(
        [sys.executable, "-c", "import fone.main"],
        cwd=_PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert "Configuration error" in result.stderr
    assert "FONE_PORT" in result.stderr
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1
