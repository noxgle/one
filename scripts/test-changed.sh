#!/bin/sh
# Run tests related to the current change, with a conservative full-suite fallback.
set -eu

ROOT_DIR=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
cd "$ROOT_DIR"

if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PYTHON="$ROOT_DIR/.venv/bin/python"
else
    PYTHON=python
fi

exec "$PYTHON" "$ROOT_DIR/scripts/test_changed.py" "$@"
