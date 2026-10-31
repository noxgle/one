# syntax=docker/dockerfile:1.7
# Obraz produkcyjny fone: dwa stage'e (deps + runtime), non-root, pin one-agent.
#
# Wersja `one-agent` jest przypięta do protokołu RPC zamrożonego w Fazie 0.
# Podmiana pinu wymaga uruchomienia testów integracyjnych z realnym `one`.

ARG PYTHON_VERSION=3.12
ARG ONE_AGENT_VERSION=0.1.106

# ── Stage 1: zależności runtime w osobnym venv ───────────────────────────
FROM python:${PYTHON_VERSION}-slim AS builder

# ARG zadeklarowany globalnie nie jest widoczny w stage'u — powtórz go tutaj.
ARG ONE_AGENT_VERSION

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

RUN pip install --upgrade pip \
    && pip install \
        fastapi==0.141.1 \
        starlette==1.7.0 \
        uvicorn==0.54.0 \
        pydantic==2.13.5 \
        python-multipart==0.0.32 \
        one-agent==${ONE_AGENT_VERSION}

# ── Stage 2: minimalny runtime ───────────────────────────────────────────
FROM python:${PYTHON_VERSION}-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    FONE_DATA_DIR=/data \
    FONE_HOST=0.0.0.0 \
    FONE_PORT=8080

# Non-root: UID/GID 10001, katalog danych i aplikacji zapisywalne dla appuser.
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --create-home \
        --home-dir /home/appuser --shell /usr/sbin/nologin appuser \
    && mkdir -p /app /data \
    && chown -R appuser:appuser /app /data

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY --chown=appuser:appuser fone /app/fone
COPY --chown=appuser:appuser config.json /app/config.json

USER appuser
EXPOSE 8080
STOPSIGNAL SIGTERM

# Healthcheck bez curl/wget: python:3.12-slim ma tylko interpreter.
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"]

ENTRYPOINT ["python", "-m", "fone.main"]
