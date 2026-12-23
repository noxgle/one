# syntax=docker/dockerfile:1.7
# Production image for FONE built from the monorepo root (migration task T030).
#
# Build context is the repository root:
#   docker build -f services/fone/Dockerfile -t fone:local .
#
# ONE is installed from the local source of the *same commit* — never from PyPI.
# `ONE_AGENT_VERSION` is metadata only: it must equal `VERSION` in `one/config.py`
# of that commit, and `tests/test_one_version.py` fails when they disagree.
#
# Two stages (deps venv + minimal runtime), non-root UID/GID 10001, SIGTERM
# shutdown, /health healthcheck, data on /data.

ARG PYTHON_VERSION=3.12
ARG ONE_AGENT_VERSION=0.1.182

# ── Stage 1: resolve ONE + FONE together in one venv ─────────────────────
FROM python:${PYTHON_VERSION}-slim AS builder

# An ARG declared before FROM is not visible inside a stage — repeat it.
ARG ONE_AGENT_VERSION

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

# ONE: exactly the files the build backend needs (see the root Dockerfile).
COPY pyproject.toml README.md LICENSE /build/one/
COPY one /build/one/one

# FONE: package metadata plus the package itself (SQL migrations are package data).
COPY services/fone/pyproject.toml services/fone/README.md /build/fone/
COPY services/fone/fone /build/fone/fone

# Single resolution step: FONE pins its HTTP stack, ONE pins its own stack.
# `one-agent` here is a local directory reference, not a PyPI download.
RUN pip install --upgrade pip \
    && pip install /build/one /build/fone \
    && pip check \
    && python -c "import importlib.metadata as m, pathlib; \
expected = '${ONE_AGENT_VERSION}'; \
actual = m.version('one-agent'); \
source = pathlib.Path('/build/one/one/config.py').read_text(); \
import re; declared = re.search(r'VERSION = \"([0-9.]+)\"', source).group(1); \
print('one-agent installed:', actual, 'declared in source:', declared, 'pin:', expected); \
assert actual == declared == expected, \
  f'one-agent version mismatch: installed={actual} source={declared} pin={expected}; ' \
  'update ONE_AGENT_VERSION in services/fone/Dockerfile and compose.yml' \
"

# ── Stage 2: minimal runtime ─────────────────────────────────────────────
FROM python:${PYTHON_VERSION}-slim AS runtime

ARG ONE_AGENT_VERSION
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.source="https://github.com/noxgle/one" \
    org.opencontainers.image.title="fone" \
    org.opencontainers.image.version=$VERSION \
    org.opencontainers.image.revision=$REVISION \
    org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    FONE_DATA_DIR=/data \
    FONE_HOST=0.0.0.0 \
    FONE_PORT=8080 \
    FONE_ONE_VERSION=${ONE_AGENT_VERSION}

# Non-root: UID/GID 10001; app and data directories writable by appuser.
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --create-home \
        --home-dir /home/appuser --shell /usr/sbin/nologin appuser \
    && mkdir -p /app /data \
    && chown -R appuser:appuser /app /data

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY --chown=appuser:appuser services/fone/fone /app/fone
COPY --chown=appuser:appuser services/fone/config.json /app/config.json

USER appuser
EXPOSE 8080
STOPSIGNAL SIGTERM

# Healthcheck without curl/wget: python:3.12-slim ships only the interpreter.
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"]

ENTRYPOINT ["python", "-m", "fone.main"]
