# Changelog

Wszystkie istotne zmiany w projekcie `fone`. Format oparty na
[Keep a Changelog](https://keepachangelog.com/pl/1.1.0/), wersjonowanie
zgodne z [Semantic Versioning](https://semver.org/lang/pl/).

## [Unreleased]

### Changed

- **Niezależne wydania FONE (#134).** Wersja dystrybucji `fone` jest teraz
  dynamicznie pobierana przez setuptools z `fone.__version__`, a workflow
  `.github/workflows/fone-release.yml` obsługuje osobne tagi `fone-vX.Y.Z`,
  weryfikację testów/artefaktów i publikację Trusted Publishing bez wyzwalania
  wydania `one-agent`.

> Wersja serwisu podniesiona do **1.0.3** (`fone/__init__.py`, `pyproject.toml`,
> `/health`, OpenAPI) — poniższy blok jest treścią tego wydania; nagłówek
> `## [Unreleased]` jest celowo zachowany (pilnuje go `tests/test_protocol_handshake.py`).

### Added

- **Poprawki po drugim przeglądzie Phase 9 (R9-004/R9-005/R9-006)** — metadane
  strumienia SSE są teraz pierwszym elementem produkowanym przez
  `JobManager.job_event_stream()` po zarejestrowaniu subskrybenta, więc nie mogą
  być nieaktualne względem zdarzenia z okna połączenia. Limit transkryptu jest
  liczony w bajtach UTF-8 również po restarcie magazynu
  (`LENGTH(CAST(event_json AS BLOB))`). Błąd `append_events()` nie ginie już
  cicho: metadane zawierają `persistenceGap`, `persistedThroughSeq`,
  `latestProducedSeq` i `persistenceFailures`, a po luce strumień wysyła świeżą
  ramkę `stream_meta`, żeby klient mógł wznowić po najwyższej wyprodukowanej
  sekwencji.

- **Poprawki po przeglądzie Phase 9 (P9-004/P9-005, T044/T045/T058/T060)** —
  strumień SSE `GET /v1/jobs/{job_id}/events` rejestruje subskrybenta przed
  odczytem historii i deduplikuje ramki po trwałym numerze sekwencji joba, więc
  zdarzenie powstałe w trakcie replayu trafia do klienta dokładnie raz. Pierwsza
  ramka `event: stream_meta` jawnie opisuje retencję: `historyTruncated`,
  `persistedEvents`, `earliestSeq`/`latestSeq` oraz `replayUnavailable` (gdy
  `Last-Event-ID`/`after_seq` wskazuje poza zachowany zakres). Limit transkryptu
  jest teraz naprawdę egzekwowany przez magazyn SQLite (licznik
  `stored_bytes`), a obcięcie transkryptu nie zatrzymuje już licznika zdarzeń
  ani sekwencji SSE. `TaskResumeResponse` zyskuje addytywne pola `scheduled` i
  `dispatched`, rozdzielające przyjęcie żądania od faktycznego uruchomienia
  próby.

- **Faza 9 (T029): jawne wznowienie taska i opcjonalny strumień SSE zdarzeń** —
  `resume_task` jako opcjonalna capability grafowa (`id`, `graphId`, `taskId`,
  `resumeId?`), delegowana przez `POST /v1/runs/{run_id}/tasks/{task_id}/resume`
  (409 dla `accepted: false`, np. `external_state_unknown`; 503 bez capability).
  Nowy `GET /v1/jobs/{job_id}/events` to opcjonalny strumień SSE nad
  zapisanymi/na żywo `job_events`: ramki `id:`/`event:`/`data:`, wznowienie
  przez `after_seq` lub `Last-Event-ID`, filtr `types`, zakończenie po statusie
  terminalnym joba lub `max_seconds`; czyta wyłącznie ścieżkę push i nie
  pozyskuje locka workera ani nie wysyła RPC. FONE nadal nie przechowuje grafu.

- **Adapter polityki subagentów, mediacji pytań i approval (sekcja 19, T037)** —
  opcjonalne capabilities `get_subagent_policy`, `set_subagent_policy`,
  `get_pending_parent_inputs`, `answer_parent_input` oraz
  `get_pending_approvals`, `approval_resolve` są wykrywane w handshake i nie
  należą do `FONE_REQUIRED_COMMANDS`; starszy ONE nadal startuje i obsługuje
  standardowe endpointy, a nowe endpointy zwracają kontrolowany
  `feature_unavailable` (503). Nowe endpointy:
  `GET/PUT /v1/sessions/{id}/subagent-policy`,
  `GET /v1/sessions/{id}/pending-parent-inputs`,
  `POST /v1/sessions/{id}/parent-inputs/{requestId}/answer`,
  `GET /v1/sessions/{id}/pending-approvals`,
  `POST /v1/sessions/{id}/approvals/{approvalId}/resolve`. FONE pozostaje
  wyłącznie adapterem: nie przechowuje własnej polityki, kolejki pytań ani
  stanu approval; odpowiedzi `answer_parent_input` i `approval_resolve`
  omijają lock aktywnego promptu. Kontrakt w `docs/RPC_USAGE.md`.

- **Graph API v1 i referencje job → run/graph (T019–T023)** — addytywna
  migracja `004_job_run_refs.sql` dodaje nullable `jobs.one_run_id` oraz
  `jobs.graph_id` (FONE nie przechowuje DAG ani nie uruchamia subagentów;
  tabele `tasks`/`dependencies`/`attempts` pozostają wyłącznie w ONE).
  Zdarzenia `task_*` i `agent_start`/`agent_end` z `runId` są pushowane przez
  istniejący kanał `on_event` i zapisywane w `job_events`; `job_id` jest
  jawnie mapowany na `one_run_id`/`graph_id` z tych zdarzeń, nigdy z
  `session_id`. Opcjonalne komendy grafowe (`get_task_graph`,
  `get_task_graph_page`, `cancel_task`, `run_tree_page`, `run_history_page`)
  są wykrywane w handshake jako capabilities i nie należą do
  `FONE_REQUIRED_COMMANDS`: starszy ONE nadal startuje i obsługuje standardowe
  endpointy, a endpointy grafowe zwracają kontrolowany status
  `feature_unavailable` (503). Nowe endpointy REST:
  `GET /v1/jobs/{job_id}/execution-tree`, `GET /v1/runs/{run_id}/execution-tree`,
  `GET /v1/jobs/{job_id}/task-graph`, `GET /v1/runs/{run_id}/task-graph`,
  `POST /v1/runs/{run_id}/tasks/{task_id}/cancel` (deleguje do `cancel_task`).
  Kontrakt RPC: `docs/RPC_USAGE.md`.

- **Migracja do monorepo `one`** — fone mieszka w `services/fone/`, a obraz buduje
  `one-agent` z kodu tego samego commitu (`docker build -f services/fone/Dockerfile .`
  z korzenia repo). `ARG ONE_AGENT_VERSION` jest teraz **pinem kompatybilności**,
  który musi równać się `VERSION` w `one/config.py`; pilnują go assert buildu obrazu,
  `tests/test_rpc_contract.py::test_pin_matches_one_version_in_monorepo`
  i `tests/test_versioning.py`.
- **Startowa brama wersji procesu `one`** (`fone/version_gate.py`,
  `FONE_ONE_VERSION`): przy niezgodnej wersji worker nie spawnuje procesu, log ma
  jeden zredagowany komunikat, `/ready` melduje `process_pool: false`. Brama jest
  wyłączona przy pustym `FONE_ONE_VERSION` (kompatybilność w przód).
- **Osobne wersjonowanie FONE i ONE** (`fone/__init__.py:__version__`): `/health`
  i OpenAPI raportują wersję fone, a wersja/pin `one` jest raportowany osobno przez
  `/metrics` (`fone_build_info`, `fone_one_version_gate_state`).
- `scripts/test.sh fone` i `scripts/test.sh fone-rpc` — pulpity FONE uruchamiane
  własnym venvem (`services/fone/.venv`, override `FONE_PYTHON`).
- Selektor `scripts/test_changed.py` rozpoznaje granicę ONE–FONE: zmiana
  `services/fone/**` wymaga suicie FONE (nie testów korzenia), a zmiana
  `one/core/**` lub `one/modes/rpc_mode.py` dodatkowo kontraktu RPC FONE.
- **Handshake protokołu RPC (T043)** — `fone/protocol_handshake.py` plus a
  best-effort `get_protocol_info` query in `fone/worker.py` (once per worker, after
  the liveness ping, never in the `prompt` stream). The verdict
  (`ok`/`mismatch`/`unsupported`/`not_queried`/`disabled`) is reported in the
  `fone.protocol_handshake` log, in the new additive `protocol` object of legacy
  `GET /status` and in `/metrics` (`fone_protocol_handshake_info`,
  `fone_one_protocol_state`, `fone_protocol_handshake_total{state=…}`,
  `fone_one_protocol_version` and `fone_protocol_handshake_age_seconds`; the last two
  appear only once the query actually ran). No verdict blocks the worker, `/ready` or
  `/v1/*`; the `FONE_ONE_VERSION` gate stays the only start-blocking check.
  `FONE_PROTOCOL_HANDSHAKE=false` skips the query entirely (verdict `disabled`, zero
  RPC); `FONE_PROTOCOL_TIMEOUT` (default 10 s, range 0.1–60) is a deadline for the whole
  handshake, including the write of the command. `/status.protocol` describes the last
  evaluated worker, while `fone_protocol_handshake_total` accumulates every evaluation
  in the process lifetime. Review fixes: `not_queried`/`disabled` became real states
  instead of one `unknown`, a `protocolVersion` outside FONE's range reported `ok` when
  `maxProtocolVersion` was absent, and a handshake whose process died marked the worker
  READY on a dead bridge. Guide: `services/fone/docs/RPC_USAGE.md`.
- CI path-based `.github/workflows/fone.yml`: `fone-unit`, `fone-rpc-contract`
  oraz `fone-image` (build obrazu z korzenia + smoke) uruchamiane tylko dla ścieżek
  granicznych.
- **`services/fone/dev/` — narzędzia ręcznych testów (dev only, loopback)**:
  `dev/chat/index.html` to pojedynczy statyczny klient czatu (vanilla JS, bez buildu)
  do rozmowy przez API v1: `POST /v1/sessions`, `POST /v1/sessions/{id}/prompts` z
  `Idempotency-Key`, polling `GET /v1/jobs/{id}` do statusu końcowego, historia
  `GET /v1/sessions/{id}/messages` oraz `steer` / `follow-up` / `abort`; `dev/run_local.sh`
  startuje API + serwowaną stronę, domyślnie z prawdziwym `one` z `$PATH` (provider
  i model workera w `data/one-home`: `settings.json` + `models.json`, llama.cpp z
  katalogu głównego serwera, bez `/v1`); `FONE_FAKE_ONE=1` podmienia workera na fake
  (`scripts/smoke_one` + `tests/fake_one.py`), bez poświadczeń providera;
  `dev/README.md` opisuje konfigurację (`FONE_CORS_ORIGINS` dla originu strony,
  puste `FONE_API_KEYS`, `FONE_RATE_LIMIT_*=0`), model workera i troubleshootowanie
  (CORS, 422 bez JSON-owego `Content-Type`, 409 bez żywego workera).
  Katalog nie wchodzi do pakietu (`pyproject.toml` obejmuje tylko `fone*`) ani obrazu
  (`Dockerfile` kopiuje `fone/` i `config.json`); potwierdzono rozmowę w Firefox
  (status `running` → `succeeded`, odpowiedź agenta, historia sesji) — z fake workerem
  oraz z modelem `llama.cpp` / `qwen4-iq3s` (potwierdzonym w transkrypcie joba).
- `tests/test_openapi_baseline.py` (T063) — kontrakt OpenAPI względem zamrożonego
  baseline'u `docs/baseline/openapi-1.0.3.json` (T004): brak usuniętych ścieżek,
  metod, kodów odpowiedzi i pól schematów; dodania i zmiany wyłącznie w jawnej
  allow-listcie z numerem tasku (dziś: addytywne pole `protocol` w `StatusResponse`,
  opis `GET /status` z T043 i opis `checks` w `ReadyResponse` z issue #58).
  Test FAILuje również na martwym wpisie allow-listy. Baseline został zamrożony
  ponownie w 1.0.3: diff względem `openapi-1.0.2.json` to wyłącznie pola wersji
  (`info.version` oraz defaulty `version` w `HealthResponse`/`ReadyResponse`, teraz
  single-source z `fone/__init__.py`) plus delty z allow-listy — zero zmian kształtu
  kontraktu.

### Changed

- `Dockerfile.test` buduje obraz testowy z kontekstu korzenia repo; osobny
  `Dockerfile.test.dockerignore` został usunięty na rzecz reguł w `.dockerignore`
  korzenia.
- `services/fone/.dockerignore` został usunięty (T063) jako konfiguracja martwa:
  oba obrazy FONE są budowane z kontekstu korzenia repo (`compose.yml:
  context: ../..`, `docker build -f services/fone/Dockerfile … <korzeń>`), a
  deny-all `.dockerignore` korzenia nie dopuszcza tego pliku do kontekstu.
  `services/fone/.gitignore` pozostaje (pilnuje `data/`, `backups/`, `venv/`,
  `.env.*`). Selektor `scripts/test_changed.py` nie mapuje już tej ścieżki.

### Fixed

- **Odmowa uwierzytelniania nie była poza limitem** (issue #71). Auth jest
  warstwą zewnętrzną względem rate-limitu (`install_rate_limit` przed
  `install_auth`), więc żądanie odrzucone przez 401 nigdy nie docierało do
  limitera: 50 różnych błędnych kluczy Bearer dawało 50 x 401, zero 429 i zero
  liczników (`fone_rate_limit_tracked_buckets 1` = tylko poprawny klucz), a
  powtarzanie tego samego błędnego klucza też było nielimitowane. Poprawka nie
  zmienia kolejności warstw i nie zdejmuje nic z budżetu poprawnego klucza:
  `fone/auth.py` dostaje opcjonalny zaczep `on_auth_failure`, a `fone/main.py`
  podaje mu `auth_failure_guard(rate_limiter)` — osobny zakres `auth`
  (`AUTH_SCOPE`) liczony wyłącznie po adresie klienta (`client_identity`), z
  `Retry-After` i nagłówkami `X-RateLimit-*` po wyczerpaniu okna. Konfiguracja:
  `FONE_RATE_LIMIT_AUTH` / `rate_limit.auth` (domyślnie 30 / okno; `0` wyłącza
  limit i zachowuje dotychczasowe zachowanie 401). Presja brute-force jest teraz
  widoczna w `/metrics` jako `fone_rate_limit_allowed_total` i
  `fone_rate_limit_rejected_total` z etykietą `scope="auth"` — wcześniej te
  liczniki dowodziły, że atak jest niewidoczny.
  `tests/test_ratelimit.py::test_unauthorized_requests_are_not_rate_limited`
  zamykał tę lukę (asercja: 3 x 401 bez limitu); został zastąpiony dwunastoma
  testami budżetu `auth` (per-IP, ten sam zły klucz, osobność od budżetu
  poprawnego klucza, izolacja adresów klientów, przesuwne okno, `0` = bez zmian,
  widoczność w metrykach, `client_identity` niezależny od tokena, oraz to, że
  `GET/HEAD /health` i dozwolony scrape `/metrics` z localhosta nie marnują tego
  budżetu, a scrape `/metrics` bez klucza spoza localhosta jest nim objęty).
  Publiczne kontrakty HTTP i OpenAPI bez zmian: `/metrics` nie wchodzi do OpenAPI,
  a kody odpowiedzi istniejących operacji pozostały identyczne.

- **Anulowanie oczekującego joba przy użyciu SQLite** (issue #69). Job anulowany
  w kolejce sesji lub podczas oczekiwania na globalny semafor pozostaje w stanie
  `aborted`. Jego prompt nie trafia do workera.

- **Awaria agenta nie udaje awarii providera** (issue #58). Martwy worker sesji był
  raportowany jako `failed` / `upstream_error`, a `_record_model_outcome()` liczył go
  do `model_health()`, więc `GET /ready` meldował `model_reachable: false` z powodem
  `model_reachable: last upstream job failed` — uszkodzony plik JSONL sesji wyglądał
  jak awaria providera/modelu. Nowy, addytywny kod `worker_unavailable` (`fone/errors.py`,
  `fone/jobs.py`, `fone/api_session_control.py`): job `failed` z tym kodem oraz
  `409 worker_unavailable` dla `steer` / `follow-up` / `abort` / `messages` na martwym
  workerze. `upstream_error` pozostaje jedynym kodem wpływającym na `model_reachable`.
  OpenAPI nietknięte: `JobError.code` jest plain `str` (bez enuma), kody odpowiedzi i
  kształty schematów bez zmian.
- **Przyczyna zgonu procesu w komunikacie błędu** (issue #58). `fone/rpc_bridge.py`
  logował stderr procesu wyłącznie w `DEBUG`, więc operator widział tylko
  `Worker dead after 5 attempts`, a realny `KeyError: 'id'` tkwił w logu. Most
  zachowuje teraz ogon stderr (`stderr_tail`, `deque` z limitem linii, każda linia
  zredagowana przez `fone.redact` i obcięta do limitu znaków), podaje go w
  `ProcessDiedError` (plus `primary_cause()`), nadzorca workera zapamiętuje go jako
  `cause` w `WorkerDeadError` (nowy addytywny argument), a `JobManager` zapisuje go do
  `job.error_message` → `GET /v1/jobs/{id}` → `error.message`. Ten sam powód trafia do
  logu `WARNING` (`→ DEAD (last process stderr: ...)`) i do komunikatu 409.
  Bez ogona tekst błędu jest identyczny jak wcześniej.
- **Martwy worker widoczny w `/ready` i `/metrics`** (issue #58). Readiness sprawdzał
  legacy most RPC (`checks.process_pool`) i best-effort `model_reachable`, więc awaria
  workera sesji była niewidoczna dla monitoringu. Addytywny klucz `checks.dead_workers`
  (pojawia się tylko przy awarii) z powodem `dead_workers: N session worker(s) are DEAD`
  oraz gauge `fone_worker_dead` liczony przy scrapie z `JobManager.dead_worker_count()`.
  `/health` i liveness Dockera bez zmian. Klucz nie zmienia kształtu `checks`
  (`dict[str, bool | null]`).
- **Martwy worker nie blokował sesji na zawsze** (`fone/jobs.py`): worker, który
  wyczerpał próby restartu, zostaje w stanie `DEAD` na zawsze — `ensure_ready()`
  zgłasza `WorkerDeadError` i nigdy więcej nie spawnuje procesu. Ponieważ taki
  obiekt pozostawał w pulpie workerów, każdy następny job tej sesji kończył się
  `failed` / `upstream_error` z komunikatem `Worker dead after 5 attempts` aż do
  restartu procesu FONE, więc sesja była bezpowrotnie martwa nawet wtedy, gdy
  przyczyna crashu zniknęła (np. naprawiony plik JSONL sesji). `JobManager` tworzy
  teraz workera przez `_worker_for_job()`: martwy wpis jest zatrzymywany i
  zastąpiony świeżym workerem z tym samym `session_path` z rejestru, a sesja wraca
  do pracy bez restartu serwisu. Podmiana dotyczy wyłącznie stanu `DEAD` — workerzy
  `READY`/`STOPPED`/`CRASHED` są reuse'owani jak wcześniej (resume i nadzorca bez
  zmian), podmiana zachodzi raz, a kontrakt `WorkerDeadError` w `fone/worker.py`
  pozostaje nienaruszony. Nowe testy: `tests/test_dead_worker_recovery.py`
  (domenowe + HTTP, także `GET /v1/sessions/{id}/messages` po podmianie; bez
  poprawki job kończy `failed` z `upstream_error`).

### Notes

- Testy `integration` (marker) pozostają opt-in i wymagają osiągalnego backendu
  modelu: `services/fone/scripts/docker_integration.sh`.
- Publiczne kontrakty HTTP (`/health`, `/ready`, `/metrics`, `/v1/*`, legacy) bez
  zmian poza opisanymi wyżej polami wersji w `/metrics`.
- Review T043/T063 naprawił CI po stronie FONE: w jobsie `fone-rpc-contract`
  executable `one` jest eksportowany przez `PATH` w bloku `run:` (wartość `env:`
  Actions traktuje dosłownie, więc `${PATH}` nie był rozwijany i jobs raportował
  brak venvu FONE). `scripts/test_changed.py` dołącza `tests/test_protocol_handshake.py`
  do zestawu kontraktów FONE, a macierz `test-changed` w `.github/workflows/ci.yml`
  instaluje FONE własnym venvem — bez interpretera selektor wychodzi z kodem 2 zamiast
  udawać, że serwis był testowany.
- Testy liczące procesy przez `/proc` (`test_recovery.py`, `test_eviction_resume.py`,
  `test_worker_supervision.py`) mają `@pytest.mark.skipif` dla platform innych niż
  Linux: bez `/proc` ich jedynym wynikiem był `FileNotFoundError` (sygnał macierzy
  test-changed na macOS), a zwracanie stąd `0` udawałoby brak wycieku procesów.
  Na Linuksie biegają jak wcześniej.
- Bariera `get_state` w `tests/test_rpc_contract_commands.py` czeka na konkretne
  zdarzenie (predykat zamiast samego typu) i FAILuje komunikatem kontraktowym, gdy
  zdarzenie nie dołączyło do strumienia. Wcześniej `queue_update` wysłany przez
  `steer` spełniał oczekiwanie postawione przez `follow_up` i maskował faktyczny
  brak zdarzenia.
- Job `fone-image` (build obrazu z korzenia + smoke) był pomijany w każdym runie:
  krok `changes`/`detect` w `.github/workflows/fone.yml` drukował `image=true` tylko
  na stdout, a warunek `fone-image` czyta `steps.detect.outputs.image`, czyli wyłącznie
  `$GITHUB_OUTPUT`. Decyzja jest teraz zapisywana do `$GITHUB_OUTPUT` (test
  `tests/test_test_changed.py::test_workflow_job_outputs_are_actually_exported`
  pilnuje, że każdy output joba jest faktycznie eksportowany).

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
