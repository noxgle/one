#!/usr/bin/env bash
# Lokalny start FONE do testów ręcznych (dev tylko, loopback).
#
# Worker to prawdziwy `one` z $PATH, więc potrzebny dostęp do modelu (provider
# i model w services/fone/data/one-home — settings.json / models.json).
# FONE_FAKE_ONE=1 podmienia workera na fake (scripts/smoke_one +
# tests/fake_one.py) i rozmowa działa bez żadnego modelu. Bez kluczy API FONE
# i bez rate limitu.
#
# Uruchamianie: bash services/fone/dev/run_local.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FONE_DIR="$(cd "$HERE/.." && pwd)"
PORT="${FONE_PORT:-8080}"
CHAT_PORT="${CHAT_PORT:-5173}"
FAKE_ONE="${FONE_FAKE_ONE:-0}"

cd "$FONE_DIR"

if [ ! -x .venv/bin/python ]; then
  echo "Brak .venv — utwórz: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
  exit 1
fi

mkdir -p data/one-home

# Wolne porty zanim cokolwiek wystartuje — bez tracebacku Pythona w polowie startu.
require_port() {
  local port="$1" name="$2"
  if ss -H -tln "sport = :$port" 2>/dev/null | grep -q ":$port"; then
    echo "Port $port ($name) jest zajety: $(ss -H -tlnp "sport = :$port" 2>/dev/null | grep -oE 'users:.*' | head -1)" >&2
    echo "Zabij dotychczasowy proces albo podaj inny port, np.:" >&2
    echo "  FONE_PORT=18080 CHAT_PORT=5273 bash services/fone/dev/run_local.sh" >&2
    exit 1
  fi
}
require_port "$PORT" "FONE API"
require_port "$CHAT_PORT" "serwer strony"

if [ "$FAKE_ONE" != "0" ]; then
  # `one` na $PATH = wrapper fake (scripts/smoke_one + tests/fake_one.py), w
  # katalogu tymczasowym, żeby do repo nie wchodził plik o nazwie `one`.
  BIN_DIR="$(mktemp -d)"
  ln -s "$FONE_DIR/scripts/smoke_one" "$BIN_DIR/one"
  export PATH="$BIN_DIR:$PATH"
  export SMOKE_FAKE_ONE="$FONE_DIR/tests/fake_one.py"
  trap 'kill "$CHAT_PID" 2>/dev/null || true; rm -rf "$BIN_DIR"' EXIT
  echo "worker: fake one (scripts/smoke_one); FONE_FAKE_ONE=0 = prawdziwy one z \$PATH"
else
  trap 'kill "$CHAT_PID" 2>/dev/null || true' EXIT
  # Provider/model workera czytane z ONE_CODING_AGENT_DIR (settings.json +
  # models.json). URL-i providerów można też nadpisać envem, bo worker
  # dziedziczy środowisko tego skryptu.
  echo "worker: prawdziwy one z \$PATH ($(command -v one || echo 'one NIE NA PATH'))"
  echo "model : patrz $FONE_DIR/data/one-home/{settings.json,models.json}"
  if [ -n "${LLAMA_CPP_BASE_URL:-}" ]; then
    echo "llama.cpp base URL (env, nadpisuje models.json): $LLAMA_CPP_BASE_URL"
  fi
fi
export FONE_PORT="$PORT"
export FONE_HOST=127.0.0.1
export FONE_API_KEYS=""                 # auth wyłączony (dev)
export FONE_ONE_VERSION=""              # brama wersji workera wyłączona
export FONE_RATE_LIMIT_DEFAULT=0
export FONE_RATE_LIMIT_PROMPTS=0
export FONE_LOG_FORMAT=text
export FONE_CORS_ORIGINS="http://127.0.0.1:$CHAT_PORT,http://localhost:$CHAT_PORT"
export ONE_CODING_AGENT_DIR="$FONE_DIR/data/one-home"

python3 -m http.server "$CHAT_PORT" --directory "$HERE/chat" &
CHAT_PID=$!

echo "chat: http://127.0.0.1:$CHAT_PORT/index.html"
echo "api : http://127.0.0.1:$PORT/health"
exec .venv/bin/python -m fone.main
