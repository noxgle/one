#!/usr/bin/env bash
# Testy integracyjne fone w izolowanym kontenerze Docker.
#
# Kontener dostaje własny HOME i one-home wygenerowany z podanych zmiennych.
# Nie używa ~/.config/one z hosta, nie zapisuje adresu backendu w repo,
# a narzędzia agenta (bash/read/write) działają wyłącznie w kontenerze.
#
# Wymagane:
#   FONE_TEST_LLAMA_URL       URL backendu OpenAI-compatible, np. http://host:8089
#
# Opcjonalne:
#   FONE_TEST_PROVIDER        provider w one-home: llama.cpp|strata (default: llama.cpp)
#   FONE_TEST_LLAMA_MODEL     id modelu w one-home (default: local)
#   FONE_TEST_LLAMA_CONTEXT   contextWindow (default: 8192)
#   FONE_TEST_LLAMA_REASONING true/false (default: true)
#   LLAMA_CPP_API_KEY         klucz backendu llama.cpp (opcjonalny)
#   STRATA_API_KEY            klucz backendu Strata (opcjonalny; wysyłany jako Bearer)
#   FONE_TEST_PROMPT_TIMEOUT  timeout tury modelu w sekundach (default: 180)
#   FONE_TEST_BASE_IMAGE      obraz bazowy (default: fone:integration-base)
#   FONE_TEST_IMAGE           obraz testowy (default: fone:integration-test)
#   FONE_TEST_DOCKER_ARGS     dodatkowe argumenty `docker run` (np. --network host)
#   FONE_TEST_ALLOW_SKIPS     1 = nie traktuj pominiętych testów jako błędu
#
# Klucze są przekazywane jako env do kontenera i nie trafiają do one-home.
#
# Przykład (Strata):
#   FONE_TEST_PROVIDER=strata \
#   FONE_TEST_LLAMA_URL=http://192.0.2.10:8080 \
#   FONE_TEST_LLAMA_MODEL=twoj-model \
#   STRATA_API_KEY=... bash scripts/docker_integration.sh
set -euo pipefail

# Korzeń monorepo: oba obrazy FONE budowane są z korzenia repo
# (-f services/fone/Dockerfile oraz -f services/fone/Dockerfile.test) — T030.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
FONE_DIR="$REPO_ROOT/services/fone"
BASE_IMAGE="${FONE_TEST_BASE_IMAGE:-fone:integration-base}"
TEST_IMAGE="${FONE_TEST_IMAGE:-fone:integration-test}"
PROVIDER="${FONE_TEST_PROVIDER:-llama.cpp}"
URL="${FONE_TEST_LLAMA_URL:-}"
MODEL="${FONE_TEST_LLAMA_MODEL:-local}"
CONTEXT="${FONE_TEST_LLAMA_CONTEXT:-8192}"
REASONING="${FONE_TEST_LLAMA_REASONING:-true}"

if [[ -z "$URL" ]]; then
  echo "Błąd: ustaw FONE_TEST_LLAMA_URL (URL backendu OpenAI-compatible)." >&2
  exit 2
fi

case "$PROVIDER" in
  llama.cpp|strata) ;;
  *)
    echo "Błąd: FONE_TEST_PROVIDER musi być llama.cpp albo strata." >&2
    exit 2
    ;;
esac

case "$REASONING" in
  true|false) ;;
  *)
    echo "Błąd: FONE_TEST_LLAMA_REASONING musi być true albo false." >&2
    exit 2
    ;;
esac

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fone-integration.XXXXXX")"
CONFIG_DIR="$WORK_DIR/one-config"
LOG_FILE="$WORK_DIR/pytest.log"
mkdir -p "$CONFIG_DIR"
cleanup() {
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

FONE_TEST_PROVIDER="$PROVIDER" \
FONE_TEST_LLAMA_URL="$URL" \
FONE_TEST_LLAMA_MODEL="$MODEL" \
FONE_TEST_LLAMA_CONTEXT="$CONTEXT" \
FONE_TEST_LLAMA_REASONING="$REASONING" \
python3 - "$CONFIG_DIR" <<'PY'
import json
import os
import sys
from pathlib import Path

config_dir = Path(sys.argv[1])
provider = os.environ["FONE_TEST_PROVIDER"]
url = os.environ["FONE_TEST_LLAMA_URL"]
model = os.environ["FONE_TEST_LLAMA_MODEL"]
context = int(os.environ["FONE_TEST_LLAMA_CONTEXT"])
reasoning = os.environ["FONE_TEST_LLAMA_REASONING"] == "true"

(config_dir / "models.json").write_text(
    json.dumps(
        {
            "providers": {
                provider: [
                    {
                        "id": model,
                        "reasoning": reasoning,
                        "contextWindow": context,
                        "url": url,
                        "toolParser": [
                            {"type": "raw-function-call"},
                            {"type": "json"},
                        ],
                    }
                ]
            }
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
(config_dir / "settings.json").write_text(
    json.dumps(
        {
            "defaultProvider": provider,
            "defaultModel": model,
            "defaultThinkingLevel": "off",
            "defaultTemperature": 0.2,
            "enabledModels": [f"{provider}/{model}"],
            "subagents": {"enabled": False},
            "mcpServers": {},
            "tools": {"maxSteps": 10, "approval": False},
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

# UID 10001 w kontenerze musi móc odczytać konfigurację.
chmod -R a+rX "$WORK_DIR"

echo "==> Buduję obraz bazowy $BASE_IMAGE (one-agent z pinu w Dockerfile)"
docker build -f "$FONE_DIR/Dockerfile" -t "$BASE_IMAGE" "$REPO_ROOT"

echo "==> Buduję obraz testowy $TEST_IMAGE"
docker build \
  -f "$FONE_DIR/Dockerfile.test" \
  --build-arg "FONE_BASE_IMAGE=$BASE_IMAGE" \
  -t "$TEST_IMAGE" \
  "$REPO_ROOT"

read -r -a EXTRA_ARGS <<< "${FONE_TEST_DOCKER_ARGS:-}"

# Zmienne przekazujemy jako `-e NAZWA` (bez wartości w argv); docker run
# pobiera wartość z env procesu uruchamiającego skrypt.
ENV_ARGS=()
for env_var in LLAMA_CPP_API_KEY STRATA_API_KEY FONE_TEST_PROMPT_TIMEOUT; do
  if [[ -n "${!env_var:-}" ]]; then
    ENV_ARGS+=(-e "$env_var")
  fi
done

echo "==> Uruchamiam testy integracyjne w kontenerze"
set +e
docker run --rm \
  -e HOME=/home/appuser \
  -v "$CONFIG_DIR:/home/appuser/.config/one:ro" \
  "${ENV_ARGS[@]}" \
  "${EXTRA_ARGS[@]}" \
  "$TEST_IMAGE" -m integration tests/ -q -p no:cacheprovider "$@" \
  2>&1 | tee "$LOG_FILE"
STATUS=${PIPESTATUS[0]}
set -e

if [[ $STATUS -ne 0 ]]; then
  exit "$STATUS"
fi

if [[ "${FONE_TEST_ALLOW_SKIPS:-0}" != "1" ]] \
  && grep -qE '[0-9]+ skipped' "$LOG_FILE"; then
  echo "Błąd: część testów została pominięta — środowisko nie jest kompletne." >&2
  exit 1
fi

echo "==> Testy integracyjne w Dockerze zakończone"
