# AGENTS.md

## Project Overview

**fone** — serwis FastAPI, który wystawia HTTP/SSE przed agentem `one` uruchamianym w trybie RPC (`one --mode rpc`, JSON-lines po stdio). Umożliwia tworzenie sesji, zlecania promptów jako jobów w tle, odpytywanie o wynik, sterowanie turą, upload załączników oraz podgląd metryk i stanu gotowości.

**fone jest częścią monorepo `one` i mieszka w `services/fone/`.** Kontekstem buildu
obrazu jest **korzeń repo**: obraz instaluje `one-agent` z lokalnego źródła tego
samego commitu, a nie z PyPI. Instrukcje agenta dla całego repozytorium (ONE) są
w `AGENTS.md` w korzeniu — ten plik dotyczy tylko `services/fone/`.

Najważniejsze cechy:

- pula procesów `one` — jeden worker na sesję, z restartem i eksmisją bezczynnych,
- joby promptów z kolejką FIFO per sesja i globalnym semaforem,
- trwałość w SQLite (sesje, joby, transkrypty, klucze idempotencji),
- logi JSON z korelacją `request_id` / `session_id` / `job_id`,
- `/health` (liveness), `/ready` (readiness), `/metrics` (Prometheus),
- hardening HTTP, rate limit, auth Bearer i redakcja sekretów,
- obraz Docker non-root i `compose.yml` z wolumenem danych.

---

## Project Structure

```
.
├── README.md                 # Instalacja, konfiguracja, API, troubleshooting
├── AGENTS.md                 # Ten plik — instrukcje dla agentów
├── CHANGELOG.md              # Historia zmian i breaking changes
├── pyproject.toml            # Pakiet `fone`; własny pytest (marker `integration`)
├── ruff.toml                 # Własne reguły ruff dla FONE (korzeń ma osobne)
├── Dockerfile                # Multi-stage, non-root; ONE z lokalnego źródła
├── Dockerfile.test           # Obraz testów: runtime + pytest (kontekst = korzeń)
├── compose.yml               # Serwis fone + wolumen fone-data (build.context: ../..)
├── .env.example              # Szablon env (bez sekretów)
├── config.json               # Domyślna konfiguracja (env ma priorytet)
├── docs/
│   ├── DEPLOY.md             # Wdrożenie, TLS, backup, upgrade, rollback
│   ├── RUNBOOK.md            # Awarie i procedury operacyjne
│   ├── RPC_USAGE.md          # Kontrakt RPC ONE–FONE i brama wersji
│   ├── MIGRATION_BASELINE.md # Baseline „przed” migracją do monorepo
│   └── baseline/             # openapi-1.0.3.json (diff weryfikacyjny)
├── scripts/
│   ├── docker_smoke.sh       # Smoke obrazu: health/ready + 20 jobów
│   ├── docker_integration.sh # Izolowane testy integracyjne w Dockerze
│   └── smoke_one             # Wrapper fake `one` dla smoke'a
├── dev/                      # Narzędzia ręcznych testów (dev only, nie w pakiecie/obrazie)
│   ├── README.md             # Start lokalny, użycie klienta czatu, troubleshooting
│   ├── run_local.sh          # API + serwowana strona na loopbacku (fake `one`)
│   └── chat/index.html       # Statyczny klient czatu API v1 (vanilla JS)
├── fone/
│   ├── main.py               # FastAPI, routing, lifespan, entrypoint
│   ├── config.py             # AppConfig: env > config.json > defaults
│   ├── auth.py               # Bearer auth i ścieżki publiczne
│   ├── http_hardening.py     # CORS, trusted hosts, body limit, nagłówki
│   ├── ratelimit.py          # Przesuwne okno + /metrics
│   ├── logging_conf.py       # JSON logi, request_id, access-log
│   ├── metrics.py            # Rejestr metryk Prometheusa
│   ├── redact.py             # Redakcja sekretów w logach
│   ├── models.py             # Modele Pydantic i limity payloadów
│   ├── sessions.py           # SessionRegistry + workspace'y
│   ├── version_gate.py       # Startowa brama wersji procesu one (FONE_ONE_VERSION)
│   ├── worker.py             # SessionWorker (proces one, restart, evict)
│   ├── jobs.py               # JobManager, kolejki, wallclock, idempotencja
│   ├── store.py              # SQLiteStore, migracje, ping()
│   ├── rpc_bridge.py         # OneRPCBridge, TaskQueue, RpcBridgeManager
│   ├── attachments.py        # Upload i walidacja obrazów
│   ├── api_sessions.py       # /v1/sessions
│   ├── api_jobs.py           # /v1/sessions/{id}/prompts, /v1/jobs
│   ├── api_attachments.py    # /v1/sessions/{id}/attachments
│   ├── api_session_control.py# steer/follow-up/abort/messages/questions
│   ├── api_graphs.py         # execution tree, Task DAG, cancel_task
│   ├── api_subagents.py      # subagent policy, parent-input, approvals
│   ├── api_legacy.py         # /prompt, /prompt/stream (deprecated)
│   └── migrations/           # 001..004 SQL (004: jobs.one_run_id/graph_id)
├── tests/                    # pytest; `integration` domyślnie deselected
└── .venv/                    # Lokalne środowisko Python 3.12 (ignorowane)
```

Dane runtime (poza repozytorium, domyślnie `./data`):

```
data/
├── fone.db                   # SQLite (WAL)
├── one-home/                 # ONE_CODING_AGENT_DIR dla procesów one
├── workspaces/<session_id>/  # cwd workera sesji
└── uploads/<session_id>/     # załączniki obrazów
```

---

## Requirements

- Python 3.12+
- `one` CLI na `$PATH` (`which one`); obraz Docker buduje `one-agent` z kodu tego
  samego commitu, a `ARG ONE_AGENT_VERSION` jest pinem kompatybilności równym
  `VERSION` w `one/config.py` (assert w buildzie i w `tests/test_one_version.py`)
- Lokalne venv FONE: `./.venv/bin/python` (korzeń repo ma osobny `.venv/`)
- Docker + Compose v2+ (opcjonalnie, do wdrożenia kontenerowego)

---

## Quick Start (local)

```bash
# Z katalogu services/fone/
ONE_CODING_AGENT_DIR="$PWD/data/one-home" ./.venv/bin/python -m fone.main
```

Domyślnie: `127.0.0.1:8080`, dane w `./data`, logi JSON na stdout.

```bash
curl -s http://127.0.0.1:8080/health
# {"status":"ok","version":"1.0.3"}

curl -s http://127.0.0.1:8080/ready
# {"ready":true,"checks":{"db":true,"process_pool":true},...}
```

Czytelne logi lokalnie:

```bash
FONE_LOG_FORMAT=text FONE_LOG_LEVEL=DEBUG ONE_CODING_AGENT_DIR="$PWD/data/one-home" \
  ./.venv/bin/python -m fone.main
```

---

## Configuration

**Kolejność źródeł:** `FONE_*` env > `config.json` > defaults. Wszystkie wartości są walidowane przy starcie; błędna konfiguracja kończy proces jedną linią `Configuration error: ...` (bez tracebacku).

Pełna lista zmiennych i opisów znajduje się w docstringu `fone/config.py` (to baza dokumentacji obrazu). Najważniejsze:

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `FONE_CONFIG` | `config.json` | Ścieżka pliku konfiguracji |
| `FONE_DATA_DIR` | `./data` | Baza, `one-home`, workspace'y, uploady |
| `FONE_HOST` / `FONE_PORT` | `127.0.0.1` / `8080` | Bind HTTP |
| `FONE_LOG_LEVEL` / `FONE_LOG_FORMAT` | `INFO` / `json` | Logowanie (`text` tylko lokalnie) |
| `FONE_API_KEYS` | puste | CSV kluczy Bearer; puste = auth wyłączony (dev) |
| `FONE_CORS_ORIGINS` | puste | CSV allow-listy CORS |
| `FONE_TRUSTED_HOSTS` | puste | CSV dozwolonych nagłówków `Host` |
| `FONE_PROXY_HEADERS` / `FONE_FORWARDED_ALLOW_IPS` | `false` / `127.0.0.1` | Reverse proxy |
| `FONE_MAX_BODY_BYTES` | 64 MB | Limit body HTTP |
| `FONE_COMMAND_TIMEOUT` | 120 s | Bariera odpowiedzi RPC |
| `FONE_JOB_WALLCLOCK_MAX` | 1800 s | Twardy limit tury joba; 0 wyłącza |
| `FONE_IDLE_TIMEOUT` | 900 s | Eksmisja bezczynnego workera |
| `FONE_MAX_SESSIONS` | 8 | Limit sesji |
| `FONE_MAX_QUEUED_PER_SESSION` | 10 | Limit kolejki sesji |
| `FONE_MAX_RUNNING_JOBS` | 8 | Globalny semafor jobów |
| `FONE_MAX_MESSAGE_BYTES` | 32768 | Limit promptu w UTF-8 |
| `FONE_MAX_TRANSCRIPT_BYTES` | 5 MB | Limit transkryptu (0 = bez zapisu) |
| `FONE_IDEMPOTENCY_TTL` | 86400 s | Retencja `Idempotency-Key` |
| `FONE_RATE_LIMIT_PROMPTS` / `_DEFAULT` / `_AUTH` / `_WINDOW` | 30 / 300 / 30 / 60 s | Rate limit; 0 = bez limitu. `_AUTH` liczy odrzucone 401 po adresie klienta |

`config.json` obsługuje klucze najwyższego poziomu (`max_concurrent_tasks`, `command_timeout`, `log_level`, `log_format`, `data_dir`, `idempotency_ttl`, `job_event_flush_interval`) oraz sekcje `timeouts`, `limits`, `http`, `rate_limit`. Nieznane klucze są ignorowane.

Po zmianie konfiguracji **zrestartuj proces** i sprawdź `/ready`.

---

## API Reference

| Metoda | Ścieżka | Opis |
|---|---|---|
| `GET`/`HEAD` | `/health` | Liveness, publiczne, zawsze 200 gdy proces żyje |
| `GET` | `/ready` | Readiness: DB, proces `one`, best-effort model; 503 przy degradacji |
| `GET` | `/metrics` | Metryki Prometheusa (auth; localhost bez klucza) |
| `GET` | `/status` | Status legacy mostu RPC i kolejki |
| `POST` | `/v1/sessions` | Utwórz sesję (`{"name": "..."}` opcjonalnie) |
| `GET` | `/v1/sessions` | Lista sesji |
| `GET`/`DELETE` | `/v1/sessions/{id}` | Szczegóły / usunięcie wpisu (workspace zostaje) |
| `POST` | `/v1/sessions/{id}/prompts` | Zleć job promptu (202); opcjonalny `Idempotency-Key` |
| `GET` | `/v1/jobs/{job_id}` | Stan joba; `?include_transcript=true` dołącza eventy |
| `GET` | `/v1/jobs` | Lista jobów (`session_id`, `status`, `limit`) |
| `POST` | `/v1/jobs/{job_id}/abort` | Przerwij job (202) |
| `POST` | `/v1/sessions/{id}/attachments` | Multipart `files[]` (PNG/JPEG/WebP) |
| `POST` | `/v1/sessions/{id}/steer` | Wstrzyknij tekst do bieżącej tury |
| `POST` | `/v1/sessions/{id}/follow-up` | Tekst po zakończeniu bieżącej tury |
| `POST` | `/v1/sessions/{id}/abort` | Przerwij turę sesji |
| `GET` | `/v1/sessions/{id}/messages` | Historia wiadomości |
| `GET` | `/v1/sessions/{id}/pending-questions` | Pytania oczekujące na odpowiedź |
| `POST` | `/prompt`, `/prompt/stream`, `/abort` | Legacy, deprecated |

Przykład joba:

```bash
SID=$(curl -s -X POST http://127.0.0.1:8080/v1/sessions \
  -H 'Content-Type: application/json' -d '{"name":"demo"}' | jq -r .session_id)

JOB=$(curl -s -X POST "http://127.0.0.1:8080/v1/sessions/$SID/prompts" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"message":"Napisz dwa zdania o Pythonie"}' | jq -r .job_id)

curl -s "http://127.0.0.1:8080/v1/jobs/$JOB?include_transcript=true" | jq .
```

Błędy mają ujednolicony kształt:

```json
{"success": false, "error": {"code": "validation", "message": "..."}}
```

Kody m.in.: `validation` (422), `unauthorized` (401), `rate_limited` (429), `not_found` (404), `session_limit` / `queue_full` (409), `conflict` / `worker_unavailable` (409), `timeout` (504). `worker_unavailable` = proces agenta sesji nie wstał (ogon stderr z przyczyną w `message`); `upstream_error` = awaria providera/modelu i jedyny kod liczący się do `model_reachable`.

---

## Architecture

### Components

1. **FastAPI app** (`main.py`) — routing, lifespan, migracje przy starcie, recovery sesji/jobów.
2. **AppConfig** (`config.py`) — jedno miejsce walidacji env/pliku/defaults.
3. **SessionRegistry** (`sessions.py`) — metadane sesji w SQLite + katalogi workspace.
4. **JobManager** (`jobs.py`) — kolejka FIFO per sesja, globalny semaphore, wallclock, idempotencja, `model_health()`.
5. **SessionWorker** (`worker.py`) — jeden proces `one` na sesję; start/restart z backoffem, idle eviction, resume przez `--session`.
6. **OneRPCBridge** (`rpc_bridge.py`) — JSON-lines po stdio, korelacja `id`, bariery promptu, timeouty i abort.
7. **SQLiteStore** (`store.py`) — WAL, migracje, transkrypty, `ping()` dla readiness.
8. **Warstwy HTTP** — rate limit → auth → hardening (CORS/trusted hosts/body limit/nagłówki) → request context (najbardziej zewnętrzny).

### Job data flow

```
POST /v1/sessions/{id}/prompts
  → JobManager.submit (walidacja, idempotencja, cap kolejki)
  → asyncio.Queue sesji
  → _consume → globalny semaphore
  → SessionWorker.run_prompt
  → OneRPCBridge → one --mode rpc (stdin/stdout JSON-lines)
  → eventy zapisywane w SQLite (flush co FONE_JOB_EVENT_FLUSH_INTERVAL)
  → GET /v1/jobs/{id} (polling) / abort
```

### Persistence and recovery

- Każde połączenie SQLite ustawia WAL, `busy_timeout`, `foreign_keys=ON`.
- Migracje `fone/migrations/*.sql` są stosowane rosnąco i atomowo przy starcie.
- Po restarcie aktywne sesje przechodzą w `evicted` (możliwy resume), a joby w stanie `running` → `interrupted`.
- Klucze idempotencji starsze niż TTL są zwalniane przy starcie i przy nowych żądaniach.

---

## Docker / Compose

```bash
cp .env.example .env      # uzupełnij FONE_API_KEYS i dane providera modelu
docker compose up -d --build
docker compose ps         # STATUS: healthy
curl -sf http://127.0.0.1:8080/health
docker compose logs -f fone
```

- Obraz: `python:3.12-slim`, non-root `appuser` (UID/GID 10001); `one-agent` z lokalnego
  źródła tego commitu (`docker build -f services/fone/Dockerfile .` z korzenia).
- Brama wersji workera: `FONE_ONE_VERSION` (compose ustawia go z `ONE_AGENT_VERSION`).
  Niezgodna wersja = worker nie startuje, `/ready` melduje `process_pool: false`.
- Wolumen: `fone-data:/data`; publikacja portu domyślnie tylko na `127.0.0.1`.
- Healthcheck co 15 s; limity `cpus: 1.0`, `memory: 1g`.
- Szczegóły wdrożenia, TLS, backup i upgrade: `docs/DEPLOY.md`.
- Awarie i procedury: `docs/RUNBOOK.md`.

---

## Testing

Dwa poziomy, zgodnie z `AGENTS.md` w korzeniu repo: szybkie testy powiązane ze
zmianą podczas pracy oraz jeden pełny wymagany gate przed otwarciem PR albo
oznaczeniem go jako gotowy. Pełny suite jednostkowy FONE to ~40 s i należy do
stage 2; nie uruchamiaj go po każdej drobnej edycji ani po każdym podzadaniu.
Marker `integration` (realny backend modelu) pozostaje opcjonalny i nigdy nie jest
bramą.

### Stage 1 — podczas pracy

```bash
# Zmieniany moduł albo jedno zachowanie (bez sieci i providera):
./.venv/bin/python -m pytest -q tests/test_worker_control.py
./.venv/bin/python -m pytest -q -k "abort or steer"
./.venv/bin/python -m pytest -q --lf
./.venv/bin/python -m compileall -q fone tests
```

Zmiana po stronie ONE lub na granicy ONE–FONE: z korzenia repo
`scripts/test-changed.sh --base origin/main` (wypisuje wykryte zmiany, zastosowane
reguły, wybrane testy i powód fallbacku do pełnego suite) oraz
`scripts/test.sh fone-rpc` (kontrakt RPC i pin wersji).

### Stage 2 — przed otwarciem PR, oznaczeniem go jako gotowy albo releasem

```bash
./.venv/bin/python -m compileall -q fone tests
./.venv/bin/python -m pytest -q
./.venv/bin/ruff check .

# Kontrakt RPC i brama wersji (bez sieci i providera, uruchamiany też z korzenia
# jako `scripts/test.sh fone-rpc`):
./.venv/bin/python -m pytest -q tests/test_rpc_contract.py tests/test_rpc_contract_commands.py \
  tests/test_one_version.py

# Testy integracyjne w izolowanym kontenerze (wymaga backendu modelu):
FONE_TEST_LLAMA_URL=http://adres-backendu:8089 \
  bash scripts/docker_integration.sh

# Pełny suite jednostkowy w obrazie testowym (build z KORZENIA repo):
#   docker build -f services/fone/Dockerfile -t fone:local .
#   docker build -f services/fone/Dockerfile.test --build-arg FONE_BASE_IMAGE=fone:local \
#     -t fone:integration-test .
docker run --rm -e HOME=/home/appuser fone:integration-test \
  -m "not integration" tests/ -q -p no:cacheprovider

# Smoke obrazu Docker (fake `one`, bez modelu; health/ready + 20 jobów):
bash scripts/docker_smoke.sh
```

Konfiguracja pytest FONE (`[tool.pytest.ini_options]` w `pyproject.toml`) domyślnie
deselectuje marker `integration`; jest niezależna od konfiguracji pytest korzenia. Pełny suite jednostkowy musi być zielony w stage 2 (przed otwarciem PR lub oznaczeniem go jako gotowy) i jest bramą CI w `fone.yml` (`fone-unit`, `fone-rpc-contract`, `fone-image`); podczas pracy wystarcza test zmienianego modułu, a przy zmianie granicy ONE–FONE również suite kontraktu RPC. Testy integracyjne uruchamiaj przez `scripts/docker_integration.sh`: skrypt buduje `Dockerfile.test`, generuje tymczasowy `one-home` i nie dotyka hostowego `~/.config/one`. Provider wybiera `FONE_TEST_PROVIDER` (`llama.cpp`/`strata`); klucze przekazuj przez `LLAMA_CPP_API_KEY`/`STRATA_API_KEY`, a timeout wolnego modelu przez `FONE_TEST_PROMPT_TIMEOUT`. Smoke Dockera montuje `tests/fake_one.py` i `scripts/smoke_one` jako `/smoke/one` — nie wymaga poświadczeń providera i kończy się `SMOKE OK`.

---

## Troubleshooting

| Objaw | Co sprawdzić |
|---|---|
| `Configuration error: ...` przy starcie | Komunikat wskazuje zmienną/klucz; popraw env lub `config.json` |
| `address already in use` | `ss -tlnp sport = :8080`; zmień `FONE_PORT` |
| `/ready` 503, `checks.db=false` | Uprawnienia/pełny wolumen; `docker compose exec fone python -c "import sqlite3; sqlite3.connect('/data/fone.db').execute('select 1')"` |
| `/ready` 503, `checks.process_pool=false` | Most `one` nie wystartował albo zablokowała go brama wersji; sprawdź logi (`one version gate`) oraz `one --version` vs `FONE_ONE_VERSION` |
| `/ready` 503, `checks.dead_workers=false` | `fone_worker_dead` i logi `fone.worker` (`→ DEAD (last process stderr: ...)`); awaria workera sesji, podmieniana przy następnym jobie |
| Job wisi | `GET /v1/jobs?status=running`, logi po `job_id`, `POST /v1/jobs/{id}/abort` |
| Worker crash-loop | Logi `fone.worker`, `one --version`, katalog `/data/one-home`; `error.message` joba ma przyczynę z stderr procesu |
| 401 | Ustaw `FONE_API_KEYS`; klucze są czytane per żądanie |
| 429 | Rate limit; zwiększ `FONE_RATE_LIMIT_*` lub odczekaj okno. Po serii 401 z tego samego adresu: budżet `auth` (`FONE_RATE_LIMIT_AUTH`) |
| 413 | Zmniejsz body albo zwiększ `FONE_MAX_BODY_BYTES` |
| Dużo logów | `FONE_LOG_LEVEL=WARNING`; JSON i tak filtruje się po `job_id` |

---

## Agent Notes

- Pracuj z katalogu `services/fone/`; używaj `./.venv/bin/python` do operacji Python FONE.
  Testy i buildy ONE (pakiet `one/`) uruchamiaj z korzenia repo, jego `.venv/` i
  `scripts/test.sh` — patrz `AGENTS.md` w korzeniu.
- Nie kolekcjonuj testów FONE testami korzenia i odwrotnie: pytest i ruff mają
  osobne konfiguracje (`pyproject.toml` korzenia, `pyproject.toml` + `ruff.toml` FONE).
- Zmiana `one/modes/rpc_mode.py` lub `one/core/**` wymaga uruchomienia testów FONE
  (kontrakt + integracja) — patrz sekcja Testing i `docs/RPC_USAGE.md`.
- **Nigdy** nie zapisuj sekretów (kluczy API, tokenów) do plików ani logów. Logi przechodzą przez `fone.redact`; nowe miejsca logowania też muszą.
- Nie commituj `.env`, `data/`, `venv/`, `app.log`.
- Zmiana konfiguracji wymaga restartu; błędne env zatrzymuje start (fail-fast).
- Wersjonowanie jest niezależne: FONE bierze wersję wyłącznie z
  `fone/__init__.py:__version__`, a `pyproject.toml` pobiera ją przez setuptools
  `dynamic.version`; ONE bierze wersję z `one/config.py:VERSION`. Tag ONE to
  `vX.Y.Z`, tag FONE to `fone-vX.Y.Z`; wydanie jednego pakietu nie wymaga wydania
  drugiego. Wpisy zmian trafiają podczas developmentu do właściwego `Unreleased`,
  a wersję podbija się przy przygotowaniu wydania tego pakietu, nie przy każdym
  user-visible PR. Testy/refactor/comments i docs-only nie wymagają bumpa, chyba że
  zmieniają publikowany artefakt lub wydanie ma je obejmować.
- `ONE_AGENT_VERSION` pozostaje dokładnym pinem obrazu FONE zbudowanego z tego
  samego commitu i musi zgadzać się z `one/config.py:VERSION`; sprawdzają to build
  obrazu i `tests/test_rpc_contract.py`. Dla instalacji niezależnych pin
  `FONE_ONE_VERSION` można wyłączyć (pustą wartością), gdy zgodność potwierdzają
  protokół RPC i wymagane capabilities. Handshake `get_protocol_info` jest
  diagnostyczny: mismatch/unsupported nie blokują startu workera; brak wymaganej
  capability powinien blokować tylko użycie zależnej funkcji. `one-agent` nie jest
  zależnością Pythonową FONE.
- Nie dodawaj `one-agent` do zależności FONE (`pyproject.toml`) ani instalacji
  `one-agent==<pin>` z PyPI w `Dockerfile` — ONE jest procesem na `$PATH`.
- Nie skaluj horyzontalnie: SQLite + wolumen = jedna replika.
- Zachowaj kolejność warstw HTTP (rate limit → auth → hardening → request context) i nie loguj nagłówków `Authorization`.
- Stage 1 (podczas pracy): test zmienianego modułu lub focused selekcja `-k`; stage 2
  (przed otwarciem PR lub oznaczeniem go jako gotowy): pełny suite jednostkowy,
  `./.venv/bin/ruff check .` i `scripts/test.sh fone-rpc` z korzenia. Testy
  integracyjne tylko z realnym `one` i zawsze opcjonalne.
