# Changelog

Wszystkie istotne zmiany w projekcie `fone`. Format oparty na
[Keep a Changelog](https://keepachangelog.com/pl/1.1.0/), wersjonowanie
zgodne z [Semantic Versioning](https://semver.org/lang/pl/).

## [1.0.2] — 2026-12-09

Aktualizacja agenta: `one-agent` 0.1.106 → 0.1.162 (PyPI, 2026-12-05).

### Changed

- Pin `one-agent` w `Dockerfile`, `compose.yml` i `.env.example` podniesiony
  do **0.1.162**; wersja fone podniesiona do **1.0.2**.
- Protokół RPC fone pozostaje kompatybilny: kontrakt live przechodzi na
  0.1.162, a nowe elementy (`topP`/`topK` w `get_state`, `set_sampling`,
  `sampling_change`, kompakcja V2) są addytywne i niewymagane przez fone.
- `scripts/docker_integration.sh` obsługuje provider `strata`
  (`FONE_TEST_PROVIDER`), klucze `LLAMA_CPP_API_KEY`/`STRATA_API_KEY`
  przekazywane jako env oraz `FONE_TEST_PROMPT_TIMEOUT` dla wolnych modeli.
- `tests/integration_support.py` wykrywa backendy wszystkich providerów
  z `models.json` (wcześniej tylko `llama.cpp`), dzięki czemu Strata nie jest
  pomijana.

### Added

- `Dockerfile.test` i `scripts/docker_integration.sh`: testy integracyjne
  w izolowanym kontenerze (własny `HOME`, tymczasowy `one-home`, brak
  zależności od hostowego `~/.config/one`).
- Test abortu czeka na event `agent_start`, zanim wyśle abort — `one` 0.1.106
  resetuje `_abort_requested` na starcie tury, więc abort wysłany w luce
  między `202 Accepted` a startem tury był gubiony.

### Fixed

- Startupowy ping workera używa `accept_timeout` (zamiast `command_timeout`).
  `send_command` przyjmuje opcjonalny `timeout`; dotyczy to `_spawn_and_ping`
  i weryfikacji liveness w `ensure_ready`.
- Anulowanie `SessionWorker.start()` w trakcie spawnu (np. przez
  `job_wallclock_max`) nie zostawia żywego procesu w stanie `STOPPED`;
  worker przechodzi w `READY`, więc kolejny job nie tworzy duplikatu procesu.
- Test wallclocka rozgrzewa workera, aby mierzyć zawieszoną turę, a nie czas
  startu procesu w Dockerze.

### Verified

- `pytest tests/test_rpc_contract.py -q` z `one` 0.1.162 w `PATH`:
  **14 passed** (live replay komend RPC).
- Host: **377 passed, 2 skipped, 7 deselected**.
- Docker (`fone:integration-test`): **378 passed, 8 deselected**.
- Docker + realny `one` 0.1.162 + Strata: **8 passed** testów integracyjnych
  (`scripts/docker_integration.sh`, `FONE_TEST_PROMPT_TIMEOUT=600`), w tym
  local-provider E2E, abort, steer, załączniki i eviction→resume.
- Docker smoke (fake `one`): **SMOKE OK**; `/ready` 200, 20/20 jobów
  `succeeded`, brak wzrostu liczby procesów.

## [1.0.1] — 2026-10-31

Aktualizacja zależności agenta: `one-agent` 0.1.85 → 0.1.106.

### Changed

- Pin `one-agent` w `Dockerfile`, `compose.yml` i `.env.example` podniesiony
  do **0.1.106** (wydanie z 2026-10-26).
- Protokół RPC używany przez fone pozostaje kompatybilny wstecz: ramki
  `turn_end`/`agent_end`/`message_*`/`tool_call_*` nie zmieniły kształtu.
  Nowe wydanie dodaje addytywnie pole `preset` w odpowiedzi `get_state`
  oraz komendy `list_presets`/`set_preset`; fone ich nie wymaga, ale
  kontrakt live je weryfikuje.
- Obraz zawiera nowe zależności runtime `one` (`beautifulsoup4`, `lxml`,
  `markdownify`) używane przez narzędzie `web_connect`.

### Verified

- `pytest tests/test_rpc_contract.py -q` z `one` 0.1.106 w `PATH`:
  **14 passed** (live `get_state`, `get_messages`,
  `get_pending_questions`, `list_presets`).
- E2E: fone + realny `one` 0.1.106 + lokalny OpenAI-compatible backend
  (bez zewnętrznego modelu): dwa prompty w jednej sesji → `succeeded`,
  `result_text=ok`, transkrypt z `turn_end`/`agent_end`, historia
  wiadomości dostępna przez API.

## [1.0.0] — 2026-10-31

Pierwsze wydanie v1: serwis HTTP/SSE przed agentem `one` w trybie RPC.
Wydanie zamyka fazy 0–8 z `TODO.md` i jest punktem cutover z legacy mostu
RPC na API jobów.

### Added

- API v1 sesji: `POST/GET /v1/sessions`, `GET/DELETE /v1/sessions/{id}`.
- Joby promptów: `POST /v1/sessions/{id}/prompts` (202) + polling
  `GET /v1/jobs/{id}` i `GET /v1/jobs`; transkrypty przez
  `?include_transcript=true`.
- Idempotencja `POST` przez nagłówek `Idempotency-Key` (retencja
  `FONE_IDEMPOTENCY_TTL`).
- Sterowanie sesją: `steer`, `follow-up`, `abort`, `messages`,
  `pending-questions`.
- Upload załączników PNG/JPEG/WebP (`multipart files[]`) i przekazywanie
  ich w promptach przez `attachments`.
- Trwałość SQLite (WAL): sesje, joby, eventy, transkrypty i klucze
  idempotencji; recovery po restarcie (joby `running` → `interrupted`).
- Pula procesów `one`: jeden worker na sesję, restart z backoffem, idle
  eviction i wznawianie historii przez `--session`.
- `GET /health` (liveness, publiczny), `GET /ready` (readiness: DB, proces
  `one`, best-effort model), `GET /metrics` (Prometheus) i `GET /status`
  (legacy most RPC).
- Logi JSON z korelacją `request_id` / `session_id` / `job_id` i redakcją
  sekretów; `FONE_LOG_FORMAT=text` tylko do pracy lokalnej.
- Bezpieczeństwo HTTP: Bearer auth, rate limit, CORS allow-lista,
  trusted hosts, limit body, nagłówki bezpieczeństwa.
- Obraz Docker non-root (UID/GID 10001) z pinem `one-agent`, compose z
  wolumenem `fone-data` i healthcheckiem; `scripts/docker_smoke.sh`.

### Changed

- **Breaking:** w trybie produkcyjnym wymagany jest `FONE_API_KEYS`.
  Wszystkie endpointy poza `GET/HEAD /health` zwracają 401 bez ważnego
  nagłówka `Authorization: Bearer <klucz>`.
- **Breaking:** legacy `POST /prompt` jest teraz shimem nad kolejką jobów.
  Pole `events` zawiera znormalizowane ramki protokołu (`SessionEvent`),
  a nie surowe linie RPC; odpowiedź dostaje `job_id`, `session_id`,
  `job_status` i `event_count`. Status `awaiting_input` jest mapowany na
  legacy `completed`.
- **Breaking:** błędy mają jednolity kształt
  `{"success": false, "error": {"code": "...", "message": "..."}}`.
  Kody: `unauthorized`, `forbidden`, `not_found`, `conflict`,
  `session_limit`, `queue_full`, `rate_limited`, `validation`, `timeout`,
  `upstream_error`, `internal`.
- **Breaking:** `POST /prompt/stream` nie strumieniuje zdarzeń na żywo.
  Zachowany jest buforowany replay SSE po zakończeniu tury (event
  `complete`); nowe integracje powinny używać jobów v1.
- Domyślne logi są w formacie JSON; format tekstowy jest opt-in.
- Konfiguracja jest walidowana fail-fast: `FONE_*` env > `config.json` >
  defaults; błędna wartość zatrzymuje start komunikatem
  `Configuration error: ...`.

### Deprecated

- `POST /prompt`, `POST /prompt/stream`, `POST /abort` i `GET /status` są
  oznaczone jako `deprecated` w OpenAPI i mają tag `legacy`. Pozostają
  dostępne w serii 1.x jako okres przejściowy; planowane usunięcie w 2.0.
- Nowe integracje powinny korzystać wyłącznie z `/v1/*`, `/health`,
  `/ready` i `/metrics`.

### Fixed

- Parser RPC odrzuca poprawny JSON, który nie jest obiektem, czytelnym
  `ValueError` zamiast `AttributeError`.
- `HEAD /health` działa bez duplikatu `operationId` w OpenAPI.
- Recovery nie duplikuje jobów przy powtórzonym `Idempotency-Key` po
  restarcie.
- `kill -9` procesu `one` kończy job jako `interrupted`, restartuje workera
  i pozwala przyjąć kolejny prompt.
