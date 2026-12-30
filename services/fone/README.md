# fone

**fone** to serwis HTTP/SSE, który wystawia agenta [`one`](https://github.com/noxgle/one)
uruchamianego w trybie RPC (`one --mode rpc`, JSON-lines po stdio) jako asynchroniczne
API jobów. Jeden proces `one` obsługuje jedną sesję; fone zarządza pulą workerów,
kolejką, trwałością i bezpieczeństwem dostępu.

> **Lokalizacja:** fone jest częścią monorepo `one` i mieszka w `services/fone/`.
> Poprzednie, samodzielne repozytorium `fone` jest archiwalne — jego historia jest
> zachowana w historii tego repo (`git log -- services/fone`). Build obrazu używa
> **kontekstu korzenia repo**, a obraz instaluje `one-agent` z lokalnego źródła
> tego samego commitu (nie z PyPI).

Najważniejsze możliwości:

- sesje agenta i joby promptów (`202 Accepted` + polling),
- kolejka FIFO per sesja i globalny semafor wykonania,
- trwałość w SQLite: sesje, joby, transkrypty, klucze idempotencji,
- załączniki obrazów (PNG/JPEG/WebP),
- sterowanie turą: `steer`, `follow-up`, `abort`, pytania agenta,
- `/health` (liveness), `/ready` (readiness), `/metrics` (Prometheus),
- auth Bearer, rate limit, CORS, trusted hosts, limit body i redakcja sekretów w logach,
- obraz Docker non-root, w którym `one-agent` jest zbudowany z kodu tego samego
  commitu, a zgodność wersji assertuje build obrazu i `tests/test_one_version.py`.

## Jak to działa

```text
klient HTTP ──Bearer──▶ fone (FastAPI)
                         ├─ SQLite: data/fone.db
                         ├─ workspace: data/workspaces/<session_id>/
                         └─ worker sesji ──JSON-lines──▶ one --mode rpc
                                                          └──▶ provider modelu
```

- `POST /v1/sessions/{id}/prompts` tworzy job i zwraca `job_id`.
- Job przechodzi `queued → running → succeeded` (lub inny stan terminalny).
- Wynik odczytujesz przez `GET /v1/jobs/{job_id}`; transkrypt dołączasz przez
  `?include_transcript=true`.
- Bezczynne workery są eksmitowane po `FONE_IDLE_TIMEOUT`; sesja może zostać
  wznowiona z pliku sesji `one`.

## Wymagania

### Wariant Docker (zalecany)

- Docker Engine 24+ i Docker Compose v2+ (`docker compose version`),
- ok. 2 GB RAM i 2 GB wolnego miejsca (obraz ~178 MB + dane + backup),
- poświadczenia providera modelu albo lokalny backend (llama.cpp / Ollama),
- wolny port `8080` na hoście (zmienialny przez `FONE_PUBLISH_PORT`).

### Wariant lokalny (development)

- Python 3.12+,
- `one` (pakiet `one-agent` z tego repo) dostępny w `PATH` — najprościej przez venv
  korzenia: `.venv/bin/one` w katalogu `one/`,
- provider modelu: klucz API chmury albo lokalny serwer OpenAI-compatible,
- Linux/macOS; na Windowsie użyj WSL2 lub Dockera.

> `ARG ONE_AGENT_VERSION` w `Dockerfile` to **dokumentowany pin kompatybilności**,
> który musi równać się `VERSION` w `one/config.py` tego samego commitu. Build
> obrazu i `tests/test_one_version.py` FAIL-ują przy rozbieżności. Zmiana wersji
> ONE to potencjalna zmiana protokołu RPC — uruchom testy kontraktu i smoke.

---

## Szybki start: Docker (zalecane)

Wszystkie polecenia dockerowe wykonuj z `services/fone/` (tam leży `compose.yml`).
Kontekstem buildu jest **korzeń repo** (`build.context: ../..` w `compose.yml`),
więc obraz zawiera kod ONE z tego samego commitu.

### 1. Przygotuj `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Wygeneruj klucz klienta fone:

```bash
openssl rand -hex 32
```

Otwórz `.env` i ustaw wygenerowaną wartość:

```dotenv
FONE_API_KEYS=<wygenerowany-klucz>
```

To jest klucz **klientów HTTP fone**. Nie myl go z kluczami providera modelu
(`OPENAI_API_KEY` itd.), które czyta proces `one`.

Jeśli używasz chmury, dopisz w `.env` klucz providera, np.:

```dotenv
OPENAI_API_KEY=<klucz-providera>
```

> `FONE_API_KEYS` puste oznacza **wyłączone uwierzytelnianie**. To dopuszczalne
> tylko lokalnie na loopbacku. Nigdy nie publikuj takiego serwisu na sieć.

### 2. Zbuduj obraz

```bash
docker compose build
```

Sprawdź wersję agenta w obrazie:

```bash
docker run --rm --entrypoint one fone:local --version
# 0.1.178
```

Jeśli w `.env` ustawisz `FONE_IMAGE_TAG`, użyj tagu `fone:<FONE_IMAGE_TAG>`
zamiast `fone:local`.

### 3. Skonfiguruj providera i model w `one-home`

fone uruchamia workery z `ONE_CODING_AGENT_DIR=/data/one-home` (wolumen `fone-data`).
Konfiguracja z hostowego `~/.config/one` **nie jest** używana. Najpewniejszy sposób
to uruchomienie TUI `one` na tym samym wolumenie:

```bash
docker compose run --rm -it \
  -e ONE_CODING_AGENT_DIR=/data/one-home \
  --entrypoint one fone
```

W TUI:

1. `/login` — dodaj poświadczenia providera (albo użyj klucza z `.env`),
2. `/model` — wybierz providera i model,
3. `/exit` — zakończ.

Ustawienia zapiszą się w wolumenie (`models.json`, `settings.json`, ewentualnie
`auth.json`). Ten krok trzeba wykonać raz; przy kolejnych startach konfiguracja
jest już na wolumenie.

### 4. Uruchom serwis

```bash
docker compose up -d
docker compose ps
```

Oczekiwany status: `Up ... (healthy)`. Healthcheck startuje po ok. 10 s.

### 5. Sprawdź health i readiness

```bash
curl -s http://127.0.0.1:8080/health
# {"status":"ok","version":"1.0.3"}
```

`/ready` wymaga Bearer, gdy ustawiono `FONE_API_KEYS`:

```bash
export FONE_API_KEY='<ten-sam-klucz-co-w-.env>'
curl -s -H "Authorization: Bearer $FONE_API_KEY" \
  http://127.0.0.1:8080/ready
```

Oczekiwane:

```json
{"ready":true,"checks":{"db":true,"process_pool":true},"reasons":[],"version":"1.0.3"}
```

`checks.model_reachable` pojawia się dopiero, gdy fone ma dowód sukcesu lub
porażki providera; brak dowodów nie jest fałszywym alarmem.

### 6. Wyślij pierwszy prompt

Wymagany jest `jq` (albo zamień parsowanie na Python).

```bash
BASE=http://127.0.0.1:8080
AUTH="Authorization: Bearer $FONE_API_KEY"

SID=$(curl -s -X POST "$BASE/v1/sessions" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"pierwsza-sesja"}' | jq -r .session_id)

JOB=$(curl -s -X POST "$BASE/v1/sessions/$SID/prompts" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: pierwszy-prompt' \
  -d '{"message":"Napisz dwa zdania o Pythonie"}' | jq -r .job_id)

while :; do
  BODY=$(curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB?include_transcript=true")
  STATUS=$(printf '%s' "$BODY" | jq -r .status)
  case "$STATUS" in
    succeeded|failed|timeout|aborted|interrupted|awaiting_input) break ;;
  esac
  sleep 1
done

printf '%s' "$BODY" | jq '{status, result_text, error, events_count}'
```

Job powinien zakończyć się `succeeded`, a `result_text` zawierać odpowiedź modelu.
Jeśli dostajesz `failed` z `error.code=upstream_error`, wróć do kroku 3 — provider
lub model nie są poprawnie skonfigurowane. `error.code=worker_unavailable` to
inny problem: proces agenta nie wstał — czytaj `error.message` (zawiera przyczynę
z stderr procesu) i patrz `docs/RUNBOOK.md`, scenariusz 2.

### 7. Zatrzymanie

```bash
docker compose down          # zatrzymuje kontener, wolumen fone-data zostaje
# docker compose down -v    # UWAGA: usuwa wolumen i wszystkie dane
```

Po zmianie `.env` samo `docker compose restart` **nie wystarczy** — kontener
zachowuje stare env. Użyj:

```bash
docker compose up -d --force-recreate
```

---

## Instalacja lokalna (development)

### 1. Venv FONE (osobny od venv korzenia)

```bash
python3 --version                     # wymagane 3.12+
python3 -m venv .venv                 # w services/fone/
./.venv/bin/python -m pip install -e '.[dev]'
```

FONE **nie** deklaruje zależności od `one-agent`: uruchamia ONE jako osobny proces
znaleziony na `$PATH`. Najpewniej współdziel venv korzenia repo:

### 2. Zapewnij `one` w `PATH`

```bash
# z korzenia repo:
python3 -m venv .venv && ./.venv/bin/pip install -e '.[dev]'

export PATH="/home/picon/workspace/one/.venv/bin:$PATH"   # dopasuj do swojej ścieżki
one --version                                             # == VERSION z one/config.py
```

### 3. Skonfiguruj `one-home`

Lokalnie fone również używa `<FONE_DATA_DIR>/one-home`, domyślnie
`./data/one-home`. Uruchom TUI na tym katalogu:

```bash
mkdir -p data/one-home
ONE_CODING_AGENT_DIR="$PWD/data/one-home" one
```

W TUI: `/login`, `/model`, `/exit`.

Alternatywa, jeśli masz już działającą konfigurację `one` na hoście:

```bash
cp ~/.config/one/models.json data/one-home/
cp ~/.config/one/settings.json data/one-home/
# opcjonalnie, jeśli nie używasz kluczy z env:
# cp ~/.config/one/auth.json data/one-home/
```

### 4. Uruchom fone

Tryb developerski, bez auth, tylko loopback:

```bash
ONE_CODING_AGENT_DIR="$PWD/data/one-home" FONE_LOG_FORMAT=text ./.venv/bin/python -m fone.main
```

Domyślnie: `127.0.0.1:8080`, dane w `./data`, logi tekstowe na stdout.

Z auth:

```bash
export FONE_API_KEY="$(openssl rand -hex 32)"
export FONE_API_KEYS="$FONE_API_KEY"
ONE_CODING_AGENT_DIR="$PWD/data/one-home" FONE_LOG_FORMAT=text ./.venv/bin/python -m fone.main
```

> Aplikacja **nie wczytuje `.env` automatycznie** — robi to tylko Docker Compose.
> Dla uruchomienia lokalnego wyeksportuj zmienne w shellu albo wczytaj plik
> świadomie: `set -a; . ./.env; set +a`.

### 5. Zweryfikuj

```bash
curl -s http://127.0.0.1:8080/health
curl -s -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready
```

Pierwszy prompt: użyj skryptu z sekcji Docker (krok 6), ustawiając
`BASE=http://127.0.0.1:8080` i — jeśli auth jest wyłączone — pomijając nagłówek
`Authorization`.

---

## Konfiguracja

### Kolejność źródeł i walidacja

Dla każdej wartości obowiązuje kolejność:

1. zmienna środowiskowa `FONE_*` (najwyższy priorytet),
2. wartość z `config.json`,
3. wartość domyślna z `fone/config.py`.

Pusty string w env jest traktowany jak brak wartości. Wszystkie wartości są
walidowane przy starcie; błąd kończy proces jedną linią, np.:

```text
Configuration error: FONE_PORT='not-a-port': expected an integer
```

Po zmianie konfiguracji zrestartuj proces. W Dockerze użyj
`docker compose up -d --force-recreate`, a nie `restart`.

### Zmienne środowiskowe

Pełne opisy znajdują się w docstringu `fone/config.py`. Poniżej najważniejsze.

#### Compose (nie są odczytywane przez aplikację jako `FONE_*`)

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `FONE_PUBLISH_ADDR` | `127.0.0.1` | Adres publikacji portu na hoście; loopback = bezpieczniej |
| `FONE_PUBLISH_PORT` | `8080` | Port na hoście |
| `FONE_CONTAINER_NAME` | `fone` | Nazwa kontenera |
| `FONE_IMAGE_TAG` | `local` | Tag obrazu (`fone:<tag>`) |
| `FONE_VOLUME_NAME` | `fone-data` | Nazwa wolumenu danych |
| `ONE_AGENT_VERSION` | `0.1.178` | Build arg i dokumentowany pin: wersja `one-agent` zbudowana z kodu tego commitu (musi równać się `VERSION` w `one/config.py`) |
| `FONE_ONE_VERSION` | `0.1.178` (z obrazu/compose) | Startowa brama wersji procesu `one`: niezgodna wersja = worker nie startuje; puste = brama wyłączona |

#### Aplikacja

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `FONE_CONFIG` | `config.json` | Ścieżka pliku konfiguracji |
| `FONE_DATA_DIR` | `./data` (obraz: `/data`) | Baza, `one-home`, workspace'y, uploady |
| `FONE_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` |
| `FONE_LOG_FORMAT` | `json` | `json` (produkcja) lub `text` (development) |
| `FONE_API_KEYS` | puste | CSV kluczy Bearer; puste = auth wyłączony (tylko dev) |
| `FONE_HOST` | `127.0.0.1` (obraz: `0.0.0.0`) | Adres nasłuchu HTTP |
| `FONE_PORT` | `8080` | Port nasłuchu HTTP |
| `FONE_CORS_ORIGINS` | puste | CSV originów CORS; puste = brak CORS |
| `FONE_TRUSTED_HOSTS` | puste | CSV dozwolonych nagłówków `Host` |
| `FONE_PROXY_HEADERS` | `false` | Czy ufać nagłówkom `X-Forwarded-*` |
| `FONE_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Adresy proxy uprawnione do `X-Forwarded-*` |
| `FONE_MAX_BODY_BYTES` | `67108864` (64 MB) | Limit body HTTP |
| `FONE_MAX_CONCURRENT_TASKS` | `1` | Równoległe zadania legacy mostu RPC |
| `FONE_COMMAND_TIMEOUT` | `120` s | Limit odpowiedzi komendy RPC |
| `FONE_ACCEPT_TIMEOUT` | `10` s | Limit akceptacji promptu |
| `FONE_TEXT_FETCH_TIMEOUT` | `10` s | Limit pobrania tekstu odpowiedzi |
| `FONE_JOB_WALLCLOCK_MAX` | `1800` s | Twardy limit tury joba; `0` wyłącza |
| `FONE_IDLE_TIMEOUT` | `900` s | Eksmisja bezczynnego workera |
| `FONE_EVICTOR_INTERVAL` | `30` s | Interwał skanowania bezczynnych workerów |
| `FONE_MAX_SESSIONS` | `8` | Maksymalna liczba sesji |
| `FONE_MAX_QUEUED_PER_SESSION` | `10` | Maksymalna kolejka jobów jednej sesji |
| `FONE_MAX_RUNNING_JOBS` | `8` | Globalny limit równoległych jobów |
| `FONE_MAX_MESSAGE_BYTES` | `32768` | Limit promptu w bajtach UTF-8 |
| `FONE_MAX_TRANSCRIPT_BYTES` | `5242880` (5 MB) | Limit transkryptu; `0` = bez zapisu eventów |
| `FONE_IDEMPOTENCY_TTL` | `86400` s | Retencja kluczy `Idempotency-Key` |
| `FONE_JOB_EVENT_FLUSH_INTERVAL` | `1.0` s | Interwał flushowania eventów joba |
| `FONE_RATE_LIMIT_PROMPTS` | `30` / okno | Limit promptów; `0` wyłącza |
| `FONE_RATE_LIMIT_DEFAULT` | `300` / okno | Limit pozostałych żądań; `0` wyłącza |
| `FONE_RATE_LIMIT_AUTH` | `30` / okno | Limit odrzuconych prób uwierzytelniania (401), liczony po adresie klienta; `0` wyłącza |
| `FONE_RATE_LIMIT_WINDOW` | `60` s | Długość okna rate-limitu |
| `FONE_ONE_VERSION` | puste (compose: `0.1.178` z `ONE_AGENT_VERSION`) | Startowa brama wersji procesu `one`: worker nie startuje, gdy `one --version` zwraca inną wersję, a `/ready` melduje `process_pool: false`. Puste = brama wyłączona |

Zmienne providera modelu czyta proces `one`, nie fone:

```dotenv
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GEMINI_API_KEY=...
```

### `config.json`

Domyślny plik `config.json` zawiera wartości z tabeli powyżej. Obsługiwane klucze
najwyższego poziomu: `data_dir`, `log_level`, `log_format`,
`max_concurrent_tasks`, `command_timeout`, `idempotency_ttl`,
`job_event_flush_interval` oraz sekcje `timeouts`, `limits`, `http`, `rate_limit`.
Nieznane klucze są ignorowane, znane są walidowane typem i zakresem.

Przykład własnej konfiguracji `config.prod.json`:

```json
{
  "log_level": "WARNING",
  "timeouts": {
    "job_wallclock_max": 3600,
    "idle_timeout": 1800
  },
  "limits": {
    "max_sessions": 16,
    "max_running_jobs": 4
  },
  "http": {
    "trusted_hosts": ["fone.example.com"],
    "proxy_headers": true
  },
  "rate_limit": {
    "prompts": 60,
    "default": 600,
    "window": 60
  }
}
```

Podmontuj go w Compose:

```yaml
services:
  fone:
    volumes:
      - fone-data:/data
      - ./config.prod.json:/app/config.json:ro
    environment:
      FONE_CONFIG: /app/config.json
```

Plik musi być czytelny dla UID 10001 (`chmod 644`). Env ma pierwszeństwo przed
plikiem — nie duplikuj tych samych ustawień w obu miejscach.

### `one-home`: provider i model

fone przekazuje każdemu workerowi `ONE_CODING_AGENT_DIR=<FONE_DATA_DIR>/one-home`.
Katalog zawiera konfigurację `one`:

```text
data/one-home/
├── auth.json       # poświadczenia providerów (może zawierać sekrety)
├── models.json     # definicje modeli
├── settings.json   # domyślny provider/model, narzędzia, MCP
└── sessions/       # historia sesji one
```

Konfiguracja hostowego `~/.config/one` nie działa dla fone. Skonfiguruj katalog
`data/one-home` (lokalnie) albo `/data/one-home` na wolumenie (Docker) — najprościej
przez TUI `one`:

```bash
# lokalnie
ONE_CODING_AGENT_DIR="$PWD/data/one-home" one

# Docker
docker compose run --rm -it \
  -e ONE_CODING_AGENT_DIR=/data/one-home \
  --entrypoint one fone
```

W TUI użyj `/login` (poświadczenia), `/model` (provider i model) oraz `/exit`.

#### Ręczna konfiguracja — przykład llama.cpp

Dla lokalnego backendu OpenAI-compatible możesz zamiast TUI utworzyć pliki
ręcznie. Przykład `data/one-home/models.json`:

```json
{
  "providers": {
    "llama.cpp": [
      {
        "id": "local",
        "reasoning": false,
        "contextWindow": 8192,
        "url": "http://127.0.0.1:8080",
        "toolParser": [
          {"type": "raw-function-call"},
          {"type": "json"}
        ]
      }
    ]
  }
}
```

`data/one-home/settings.json`:

```json
{
  "defaultProvider": "llama.cpp",
  "defaultModel": "local",
  "defaultThinkingLevel": "off",
  "enabledModels": ["llama.cpp/local"],
  "subagents": {"enabled": false},
  "mcpServers": {},
  "tools": {"maxSteps": 5, "approval": false}
}
```

Dostosuj `id`, `url`, `contextWindow` i `reasoning` do swojego backendu. Dla
providerów chmurowych wygodniej użyć TUI (`/login`, `/model`) — unikniesz
ręcznego zgadywania nazw modeli. W Dockerze pliki te muszą znaleźć się na
wolumenie pod `/data/one-home/`; dlatego najprościej skonfigurować je przez TUI.

> `auth.json` i inne pliki w `one-home` mogą zawierać sekrety. Nie commituj ich,
> nie wklejaj do logów, a backup traktuj jak dane wrażliwe.

### Bezpieczeństwo

- **Auth**: ustaw `FONE_API_KEYS` (CSV). Klient wysyła
  `Authorization: Bearer <klucz>`. Puste = auth wyłączony — tylko development.
- **Sieć**: domyślnie Compose publikuje port tylko na `127.0.0.1`. Nie ustawiaj
  `FONE_PUBLISH_ADDR=0.0.0.0` bez TLS i bez kluczy.
- **TLS**: postaw nginx/Caddy/Traefik przed fone; konfiguracja i przykład nginx
  są w [`docs/DEPLOY.md`](docs/DEPLOY.md) (sekcja 5).
- **Proxy**: przy reverse proxy ustaw `FONE_PROXY_HEADERS=true`,
  `FONE_FORWARDED_ALLOW_IPS` i `FONE_TRUSTED_HOSTS`.
- **Rate limit**: `FONE_RATE_LIMIT_PROMPTS` i `FONE_RATE_LIMIT_DEFAULT`;
  `/health` i `/metrics` są zwolnione z limitu.
- **Brute-force kluczy Bearer**: odrzucone `401` konsumują osobny budżet `auth`
  liczony po adresie klienta (`FONE_RATE_LIMIT_AUTH`, domyślnie 30 / okno) — po
  jego wyczerpaniu serwer odpowiada `429` z `Retry-After` zamiast `401`. Budżet
  jest osobny od budżetu poprawnego klucza, więc atak nie odbiera dostępu
  prawowitemu klientowi; presja jest widoczna w `/metrics` jako
  `fone_rate_limit_*_total{scope="auth"}`.
- **`/metrics`**: bez klucza tylko z localhosta. Przy scrapowaniu przez sieć
  dodaj Bearer.
- **Sekrety**: `.env` poza repozytorium, `chmod 600`; logi fone przechodzą przez
  redakcję, ale nie umieszczaj kluczy w promptach.
- **Piaskownica**: workspace sesji nie jest granicą OS. Agent może uruchamiać
  narzędzia (w tym `bash`) z uprawnieniami procesu `one`. Uruchamiaj kontener
  jako non-root (obraz domyślnie `appuser`, UID 10001) i ogranicz uprawnienia
  wolumenu oraz sieci.

---

## API

Base URL: `http://127.0.0.1:8080`. Wszystkie żądania JSON:
`Content-Type: application/json`. Przy włączonym auth dołączaj
`Authorization: Bearer <klucz>`.

| Metoda | Ścieżka | Opis |
|---|---|---|
| `GET`/`HEAD` | `/health` | Liveness, publiczne, zawsze 200 gdy proces żyje |
| `GET` | `/ready` | Readiness: DB, proces `one`, best-effort model; 503 przy degradacji |
| `GET` | `/metrics` | Metryki Prometheusa (auth; localhost bez klucza) |
| `POST` | `/v1/sessions` | Utwórz sesję (`{"name": "..."}` opcjonalnie) |
| `GET` | `/v1/sessions` | Lista sesji |
| `GET`/`DELETE` | `/v1/sessions/{id}` | Szczegóły / usunięcie wpisu (workspace zostaje) |
| `POST` | `/v1/sessions/{id}/prompts` | Zleć job promptu (202); opcjonalny `Idempotency-Key` |
| `GET` | `/v1/jobs/{job_id}` | Stan joba; `?include_transcript=true` dołącza eventy |
| `GET` | `/v1/jobs` | Lista jobów (`session_id`, `status`, `limit`) |
| `POST` | `/v1/jobs/{job_id}/abort` | Przerwij job (202) |
| `POST` | `/v1/sessions/{id}/attachments` | Multipart `files[]` (1–4 pliki PNG/JPEG/WebP, każdy ≤ 10 MB) |
| `POST` | `/v1/sessions/{id}/steer` | Wstrzyknij tekst do bieżącej tury |
| `POST` | `/v1/sessions/{id}/follow-up` | Tekst po zakończeniu bieżącej tury |
| `POST` | `/v1/sessions/{id}/abort` | Przerwij turę sesji |
| `GET` | `/v1/sessions/{id}/messages` | Historia wiadomości |
| `GET` | `/v1/sessions/{id}/pending-questions` | Pytania oczekujące na odpowiedź |
| `GET` | `/v1/jobs/{job_id}/execution-tree` | Drzewo wykonania joba (historia przez `run_history_page`, fallback `run_tree_page` bez `one_run_id`) |
| `GET` | `/v1/runs/{run_id}/execution-tree` | Historyczne drzewo wykonania runu |
| `GET` | `/v1/jobs/{job_id}/task-graph` | Task DAG joba (odczyt z ONE, bez lokalnej kopii) |
| `GET` | `/v1/runs/{run_id}/task-graph` | Task DAG runu (`session_id`, `graph_id`, `revision`) |
| `POST` | `/v1/runs/{run_id}/tasks/{task_id}/cancel` | Delegacja `cancel_task` do ONE |
| `POST` | `/v1/runs/{run_id}/tasks/{task_id}/resume` | Delegacja jawnego, idempotentnego `resume_task` (409 dla nieznanego stanu) |
| `GET` | `/v1/jobs/{job_id}/events` | Opcjonalny strumień SSE zdarzeń joba (`after_seq`/`Last-Event-ID`, filtr `types`) – tylko ścieżka push, bez locka workera; pierwsza ramka `stream_meta` opisuje retencję (`historyTruncated`/`replayUnavailable`) |
| `GET`/`PUT` | `/v1/sessions/{id}/subagent-policy` | Odczyt/zmiana `SubagentPolicy` (`global`/`run`) przez RPC |
| `GET` | `/v1/sessions/{id}/pending-parent-inputs` | Oczekujące pytania subagentów (`request_parent_input`) |
| `POST` | `/v1/sessions/{id}/parent-inputs/{requestId}/answer` | Odpowiedź na parent input (idempotentna, nigdy nie zatwierdza narzędzia) |
| `GET` | `/v1/sessions/{id}/pending-approvals` | Aktywne approval z atrybucją źródła |
| `POST` | `/v1/sessions/{id}/approvals/{approvalId}/resolve` | Rozstrzygnięcie approval (`approved`/`reason`/`epoch`) |
| `POST` | `/prompt`, `/prompt/stream`, `/abort` | Legacy, deprecated — używaj API v1 |

Endpointy grafu i polityki/mediacji/approval są addytywnymi, **opcjonalnymi**
capabilities: starszy ONE bez tych komend nadal startuje, a te endpointy zwracają
kontrolowany `feature_unavailable` (HTTP 503). FONE pozostaje adapterem — nie
przechowuje DAG, polityki, kolejki pytań ani stanu approval. Kontrakt:
[`docs/RPC_USAGE.md`](docs/RPC_USAGE.md).

### Stany joba

`queued`, `running`, `succeeded`, `failed`, `timeout`, `aborted`, `interrupted`,
`awaiting_input`. Stany terminalne: wszystkie poza `queued` i `running`.
Zdarzenia `task_*` i `agent_start`/`agent_end` z `runId` są zapisywane w
`job_events`; `JobManager` mapuje `job_id` na `one_run_id`/`graph_id` wyłącznie
z jawnych zdarzeń, nigdy z `session_id`.

### Błędy

Ujednolicony kształt:

```json
{
  "success": false,
  "error": {
    "code": "validation",
    "message": "Opis błędu"
  }
}
```

Kody: `validation` (422), `unauthorized` (401), `forbidden` (403),
`rate_limited` (429), `not_found` (404), `conflict` (409),
`session_limit` / `queue_full` (409), `timeout` (504), `upstream_error`,
`worker_unavailable` (409), `feature_unavailable` (503), `internal`.

`worker_unavailable` (job `failed` lub 409 na sterowaniu sesją) znaczy, że proces
agenta dla tej sesji nie wstał: crash-loop, uszkodzony plik sesji, brak uprawnień
do `one-home`. `error.message` zawiera wtedy ogon stderr procesu (zredagowany,
ostatnia linia = przyczyna), np. `KeyError: 'id'`. To NIE jest awaria providera —
dla niej jest `upstream_error`, który jako jedyny wpływa na `checks.model_reachable`.

### Przykład: załącznik i sterowanie turą

```bash
# upload (zwraca attachment_ids i paths)
curl -s -X POST "$BASE/v1/sessions/$SID/attachments" \
  -H "$AUTH" -F 'files[]=@obraz.png'

# prompt z załącznikiem — użyj attachment_ids, nie paths
curl -s -X POST "$BASE/v1/sessions/$SID/prompts" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"message":"Opisz obraz","attachments":["<attachment_id>"]}'

# wstrzyknięcie tekstu do bieżącej tury
curl -s -X POST "$BASE/v1/sessions/$SID/steer" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"message":"Dodaj przykład kodu."}'
```

`Idempotency-Key` (1–255 znaków) pozwala bezpiecznie powtórzyć żądanie: w oknie
`FONE_IDEMPOTENCY_TTL` zwrócony zostanie ten sam job.

---

## Dane i trwałość

Wszystkie dane trwałe leżą w `FONE_DATA_DIR` (lokalnie `./data`, w obrazie `/data`):

```text
data/
├── fone.db                  # SQLite (WAL; obok fone.db-wal, fone.db-shm)
├── one-home/                # konfiguracja i sesje one
├── workspaces/<session_id>/ # cwd workera sesji
└── uploads/<session_id>/    # załączniki obrazów
```

- Nie kopiuj samego `fone.db` „na żywo” — użyj mechanizmu backupu SQLite; tracisz
  też workspace'y, historię `one` i uploady.
- Po restarcie joby w stanie `running` przechodzą w `interrupted`, a sesje
  aktywne w `evicted` (możliwy resume).
- SQLite + wolumen = **jedna replika**. Nie skaluj fone horyzontalnie.
- Backup, restore i rollback: [`docs/DEPLOY.md`](docs/DEPLOY.md) (sekcje 6 i 9).

---

## Eksploatacja

```bash
docker compose logs -f fone        # logi JSON z request_id/session_id/job_id
docker compose ps                  # status i healthcheck
docker compose restart fone        # restart bez zmiany env
docker compose up -d --force-recreate  # po zmianie .env
```

- Liveness: `GET /health` — zawsze 200, gdy proces odpowiada.
- Readiness: `GET /ready` — 503 z listą `reasons`, gdy DB lub pula procesów jest
  niezdatna.
- Metryki: `GET /metrics` — m.in. `fone_rpc_unparseable_total`,
  `fone_recovered_jobs_total`, głębokość kolejek.
### Wersjonowanie FONE i ONE

- Wersja **fone** (SemVer) ma jedno źródło: `fone/__init__.py:__version__`. Czytają
  ją `pyproject.toml` (spójność pilnuje `tests/test_versioning.py`), OpenAPI
  (`/openapi.json`) i `GET /health`.
- Wersja **one** to osobny pakiet (`one-agent`, `one/config.py:VERSION` w korzeniu
  repo). FONE **nie** zależy od niego — `one` jest procesem na `$PATH`, a pin
  kompatybilności to `ONE_AGENT_VERSION` (równy `VERSION`) + `FONE_ONE_VERSION`
  (brama wersji workera).
- `/health` raportuje wersję fone. Wersję `one` i stan bramy wersji raportuje
  `/metrics`: `fone_build_info{fone_version=…,one_expected_version=…}` oraz
  `fone_one_version_gate_state{state="ok|mismatch|unchecked|disabled"}`.
- **Zmiana tylko testów FONE nie podbija wersji ONE.** Testy-only / refactor-only /
  comment-only zmiany w `services/fone` nie wymagają wpisu w CHANGELOG korzenia ani
  podbicia `VERSION` ONE. Podbicie wersji fone wymaga wpisu w `services/fone/CHANGELOG.md`;
  podbicie wersji ONE wymaga wpisu w CHANGELOG korzenia i aktualizacji pinu
  (`Dockerfile`, `compose.yml`, `.env.example`) — `tests/test_rpc_contract.py` i
  `tests/test_versioning.py` zatrzymują niezgodność.
- Tagi release (`one-v*`, `fone-v*`) tylko na wyraźne żądanie użytkownika.

- Upgrade `one-agent`: zmień pin, zbuduj obraz z osobnym tagiem, uruchom testy
  kontraktu i smoke, dopiero potem wdróż. Procedura:
  [`docs/DEPLOY.md`](docs/DEPLOY.md) (sekcja 8).
- Awarie i procedury: [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

---

## Testy

### Testy jednostkowe (host)

```bash
./.venv/bin/python -m compileall -q fone tests
./.venv/bin/python -m pytest -q
```

Domyślnie testy `integration` są pomijane (`addopts = -m "not integration"` w
`pyproject.toml` FONE — konfiguracja pytest FONE jest osobna od konfiguracji
korzenia, która ma własne markery `smoke`/`slow`/`snapshot`).

Kontrakt RPC i brama wersji (bez sieci, bez providera):

```bash
./.venv/bin/python -m pytest -q tests/test_rpc_contract.py \
  tests/test_rpc_contract_commands.py tests/test_one_version.py
```

### Testy integracyjne w Dockerze (zalecane)

Testy z realnym `one` i modelem uruchamiaj w izolowanym kontenerze — nie używają
hostowego `~/.config/one`, a narzędzia agenta działają tylko wewnątrz kontenera:

```bash
FONE_TEST_LLAMA_URL=http://adres-backendu:8089 \
  bash scripts/docker_integration.sh
```

Skrypt:

1. buduje obraz bazowy z aktualnego źródła (ten sam `one-agent` co produkcja),
2. buduje `Dockerfile.test` (runtime + pytest),
3. generuje tymczasowy `one-home` z `models.json` i `settings.json`,
4. uruchamia `pytest -m integration` z własnym `HOME` i `/tmp`,
5. usuwa konfigurację po zakończeniu — adres backendu nie trafia do repo.

Wymagany jest tylko `FONE_TEST_LLAMA_URL`; provider wybiera
`FONE_TEST_PROVIDER` (domyślnie `llama.cpp`, dla serwera Strata ustaw
`strata`). Opcjonalnie:

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `FONE_TEST_PROVIDER` | `llama.cpp` | Provider w `one-home`: `llama.cpp` lub `strata` |
| `FONE_TEST_LLAMA_MODEL` | `local` | `id` modelu w `one-home` |
| `FONE_TEST_LLAMA_CONTEXT` | `8192` | `contextWindow` modelu |
| `FONE_TEST_LLAMA_REASONING` | `true` | Czy model wspiera reasoning |
| `LLAMA_CPP_API_KEY` | puste | Klucz backendu llama.cpp (przekazywany jako env) |
| `STRATA_API_KEY` | puste | Klucz backendu Strata (Bearer; przekazywany jako env) |
| `FONE_TEST_PROMPT_TIMEOUT` | `180` | Timeout jednej tury modelu w sekundach |
| `FONE_TEST_DOCKER_ARGS` | puste | Dodatkowe argumenty `docker run` (np. `--network host`) |
| `FONE_TEST_ALLOW_SKIPS` | `0` | `1` = nie traktuj pominiętych testów jako błędu |

Przykład dla Strata (wolny model lokalny):

```bash
FONE_TEST_PROVIDER=strata \
FONE_TEST_LLAMA_URL=http://adres-backendu:8080 \
FONE_TEST_LLAMA_MODEL=twoj-model \
FONE_TEST_PROMPT_TIMEOUT=600 \
STRATA_API_KEY=... bash scripts/docker_integration.sh
```

Klucze są przekazywane do kontenera jako env i nie trafiają do `one-home`
ani do repozytorium.

Pełny suite jednostkowy w tym samym obrazie:

```bash
docker run --rm -e HOME=/home/appuser fone:integration-test \
  -m "not integration" tests/ -q -p no:cacheprovider
```

### Testy integracyjne na hoście (development)

Wymagają realnego `one` w wersji zgodnej z pinem oraz konfiguracji w
`~/.config/one`. Część testów potrzebuje osiągalnego modelu (i wtedy jest
pomijana, gdy go brak), a `tests/test_integration_local_provider.py` używa
lokalnego backendu OpenAI-compatible i nie wymaga zewnętrznego modelu:

```bash
PATH="/home/picon/workspace/one/.venv/bin:$PATH" \
  ./.venv/bin/python -m pytest -q -m integration tests/test_rpc_live_contract.py
```

`tests/test_rpc_live_contract.py` uruchamia **realny** proces `one --mode rpc`
z kontrolowanym, lokalnym providerem (`scripts/fake_openai_provider.py` z korzenia
repo) — bez sieci i bez płatnych wywołań. Bez osiągalnego providera test jest
pomijany z czytelnym powodem, nie FAIL-uje.

### Smoke obrazu Docker

Smoke obrazu Docker (fake `one`, bez poświadczeń modelu):

```bash
bash scripts/docker_smoke.sh
# ...
# SMOKE OK
```

Smoke buduje `fone:smoke`, tworzy 4 sesje, wykonuje 20 jobów i sprawdza, że liczba
procesów `one` nie rośnie, `fone_rpc_unparseable_total=0` oraz że wersja `one`
w obrazie równa się pinowi `ONE_AGENT_VERSION` (kontekst buildu = korzeń repo).

---

## Rozwiązywanie problemów

| Objaw | Co sprawdzić | Rozwiązanie |
|---|---|---|
| `Configuration error: ...` przy starcie | Komunikat wskazuje zmienną/klucz | Popraw `.env` lub `config.json`; odtwórz kontener |
| `address already in use` | `ss -tlnp sport = :8080` | Zmień `FONE_PORT` / `FONE_PUBLISH_PORT` |
| `/ready` 503, `checks.db=false` | Uprawnienia i miejsce na wolumenie | Sprawdź `/data`, `df -h`, uprawnienia UID 10001 |
| `/ready` 503, `checks.process_pool=false` | Legacy most `one` nie wystartował albo brama wersji go zablokowała | Logi (`one version gate`), `one --version` vs `FONE_ONE_VERSION`, katalog `one-home` |
| Job `failed`, `error.code=upstream_error` | Provider/model, klucz API, osiągalność backendu | Popraw `one-home` (TUI `/login`, `/model`) i logi |
| Job `failed`, `error.code=worker_unavailable` | Proces agenta nie wstał; `error.message` ma ogon stderr (przyczyna) | Napraw przyczynę (np. plik sesji, uprawnienia `one-home`); następny job tej sesji spawnuje świeżego workera — `docs/RUNBOOK.md` scenariusz 2 |
| `/ready` 503, `checks.dead_workers=true`→`false` | `fone_worker_dead` z `/metrics`, logi `fone.worker` (`→ DEAD (last process stderr: ...)`) | Awaria workera sesji; podmieniana przy następnym jobie. `model_reachable` przy tym pozostaje nietknięty |
| Job wisi w `running` | `GET /v1/jobs?status=running`, logi po `job_id` | `POST /v1/jobs/{id}/abort`; sprawdź providera |
| Worker crash-loop | Logi `fone.worker`, `one --version`, uprawnienia `one-home` | Napraw konfigurację, restart kontenera |
| 401 | Czy `FONE_API_KEYS` ustawione; nagłówek Bearer | Wyślij poprawny klucz albo wyłącz auth lokalnie |
| Dużo `401`, potem `429` na tych samych ścieżkach | Budżet `auth` wyczerpany przez nieudane próby logowania z tego adresu | `fone_rate_limit_rejected_total{scope="auth"}` z `/metrics`; odczekaj okno albo zwiększ `FONE_RATE_LIMIT_AUTH` |
| 429 | Rate limit | Odczekaj okno lub zwiększ `FONE_RATE_LIMIT_*` |
| 413 | Body większe niż `FONE_MAX_BODY_BYTES` | Zmniejsz upload lub zwiększ limit |
| Zmiany `.env` nie działają | `docker compose restart` nie odtwarza kontenera | `docker compose up -d --force-recreate` |
| TUI `one` nie widzi konfiguracji | Zły `ONE_CODING_AGENT_DIR` | fone używa `<data>/one-home`; ustaw tę samą ścieżkę |
| `/metrics` zwraca 401 | Scrape spoza localhosta | Dodaj Bearer albo scrapuj z localhosta |

Więcej: [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

---

## Struktura projektu

| Ścieżka | Odpowiedzialność |
|---|---|
| `fone/main.py` | FastAPI, routing, lifespan, entrypoint |
| `fone/config.py` | Konfiguracja: env > `config.json` > defaults |
| `fone/version_gate.py` | Startowa brama wersji procesu `one` (patrz `docs/RPC_USAGE.md`) |
| `fone/jobs.py` | Kolejki, semafor, wallclock, idempotencja, recovery |
| `fone/worker.py` | Proces `one` na sesję, restart, eksmisja, resume |
| `fone/rpc_bridge.py` | JSON-lines po stdio, korelacja `id`, timeouty, abort |
| `fone/store.py` | SQLite (WAL), migracje, transkrypty |
| `fone/sessions.py` | Rejestr sesji i workspace'y |
| `fone/api_*.py` | Endpointy HTTP v1 i legacy (`api_graphs.py` — Task DAG/execution tree, `api_subagents.py` — polityka/parent-input/approval) |
| `fone/auth.py`, `fone/ratelimit.py`, `fone/http_hardening.py` | Bezpieczeństwo HTTP |
| `fone/logging_conf.py`, `fone/metrics.py`, `fone/redact.py` | Logi, metryki, redakcja |
| `Dockerfile`, `compose.yml` | Obraz non-root i uruchomienie kontenera |
| `Dockerfile.test`, `scripts/docker_integration.sh` | Izolowane testy integracyjne w Dockerze |
| `docs/DEPLOY.md`, `docs/RUNBOOK.md` | Wdrożenie i procedury operacyjne |
| `docs/RPC_USAGE.md` | Kontrakt RPC ONE–FONE: komendy, zdarzenia, brama wersji |
| `docs/MIGRATION_BASELINE.md`, `docs/baseline/` | Baseline „przed” migracji do monorepo (testy, OpenAPI, katalog RPC) |
| `tests/` | Testy jednostkowe, kontrakt RPC, chaos, integracyjne |

---

## Dokumentacja

- [`AGENTS.md`](AGENTS.md) — architektura, konwencje i instrukcje dla agentów,
- [`docs/DEPLOY.md`](docs/DEPLOY.md) — wdrożenie, TLS, backup, upgrade, rollback,
- [`docs/RUNBOOK.md`](docs/RUNBOOK.md) — awarie i procedury operacyjne,
- [`docs/RPC_USAGE.md`](docs/RPC_USAGE.md) — kontrakt RPC z ONE i brama wersji,
- [`CHANGELOG.md`](CHANGELOG.md) — historia zmian,
- [`TODO.md`](TODO.md) — **backlog produktowy i ADR-y FONE: to jest źródło prawdy
  dla zadań tego serwisu.** Plan migracji do monorepo leży w innym pliku — `TODO.md`
  w **korzeniu** repo `one` — i nie jest drugim rejestrem zadań FONE,
- [dokumentacja `one`](https://github.com/noxgle/one) — providerzy, modele, sesje.
