# Project: fone — produkcyjne API do agenta `one`

## Goal

Produkcyjny, wdrażalny w Dockerze system HTTP API, przez który lokalni i sieciowi klienci mogą korzystać z agenta `one` (`one --mode rpc`): wiele trwałych, wznawialnych po restarcie sesji, zadania typu 202+polling (bez wymaganego SSE na żywo), upload załączników, `steer`/`follow_up`/`abort`, autoryzacja Bearer, limity, trwałość w SQLite, obserwowalność (`/health`, `/ready`, `/metrics`).

Stan docelowy: `docker compose up` → uwierzytelnione API → klient tworzy sesję, wysyła prompty, odbiera wyniki pollingiem, sesje przetrwają restart kontenera.

## Context

Aktualny stan (zweryfikowany inspekcją kodu + `app.log` + źródłem `noxgle/one`):

- `fone/main.py`: FastAPI z `GET /health`, `GET /status`, `POST /prompt`, `POST /prompt/stream` (SSE), `POST /abort`; konfiguracja tylko z `config.json`, ładowana raz przy starcie.
- `fone/rpc_bridge.py`: `OneRPCBridge` (jeden współdzielony proces `one --mode rpc`), `TaskQueue` (FIFO + semafor), `RpcBridgeManager` (singleton). Jeden przebieg testowy przeszedł (`/health`, `/status`, `/prompt` → 200).
- **Wada krytyczna (potwierdzona w `app.log` i w źródle `one/modes/rpc_mode.py`):** model `RpcEvent` wymaga pola `id`, a eventy sesji `one` **nie mają `id`** (`agent_start`, `message_start/end`, `turn_start/end`, `thinking_delta`, `tool_call_start/end`, `message_update`, `turn_end`, `agent_end` — wszystkie lądują w `WARNING: Failed to parse RPC event`). Korelacja działa tylko dla ramek `response` (`{id, type: response, command, success, data?/error?}`).
- **Wada krytyczna 2:** `prompt` zwraca **natychmiastową akceptację** (`success(id, prompt)`), a praca jest asynchroniczna. Barierą ukończenia jest osobna komenda **`wait_for_idle`** (odpowiedź po zakończeniu promptów) albo ramka **`prompt_error {requestId, error}`**. Obecny kod traktuje akceptację jak wynik i nigdy nie kończy poprawnie.
- **Wada 3:** jeden proces `one` = jedna sesja naraz (`new_session`/`switch_session` przebinduje sesję w locie). Wiele sesji wymaga wielu procesów; współdzielenie procesu uniemożliwia wiarygodną atrybucję eventów (tylko `agent_start` niesie `requestId`).
- Serwer aktualnie nie działa; `AGENTS.md` ma nieaktualne ścieżki `/tmp/fone`; brak testów, auth, trwałości, Docker.

Prawdy protokołu (źródło: `https://github.com/noxgle/one`, plik `one/modes/rpc_mode.py`, sekcja RPC w README):

- Komendy stdin (JSON-lines, `id` opcjonalne): `prompt {message, streamingBehavior?, attachments?}`, `steer {message}`, `follow_up {message}` (obie odrzucają obrazki), `abort`, `wait_for_idle` (odłączone zadanie, odpowiedź po idle), `answer_question {questionId|id, answer}`, `get_pending_questions`, `new_session {parentSession?}`, `switch_session {sessionPath}`, `import_session`, `fork`, `get_messages`, `get_last_assistant_text`, `get_state`, `set_model`/`cycle_model`/`get_available_models`, `set_thinking_level`, `set_temperature`, `compact`, `bash`/`abort_bash`, `export_html`/`export_jsonl`, `get_session_stats`, `get_context_usage`, `get_tree`/`get_branch`/`navigate`, `get_queue`, `get_tools`/`get_commands`, komendy extension-UI/settings/login/logout/skills; nieznana komenda → `error(id, typ, "Unknown command: …")`; zły JSON → `error(None, "parse", …)`.
- `prompt` w trakcie streamingu wymaga `streamingBehavior`; błąd asynchroniczny → `{type: prompt_error, requestId, error}`.
- Sesje `one` trwają w `~/.config/one` (lub `ONE_CODING_AGENT_DIR`); flagi CLI: `--session`, `--resume`, `--continue`, `--fork`, `--session-dir`, `--no-session`; katalog roboczy procesu wyznacza projekt.
- Załączniki: ścieżki **po stronie serwera**, max 4 obrazki, limity `one` (10 MB źródło / 5 MiB base64); transient (nie zapisywane w JSONL sesji).
- `one` to alpha 0.1.x — protokół może się zmieniać w wydaniach 0.1. (spec spisany z 0.1.85; aktualny pin obrazu: **0.1.162**, aktualizacja 2026-12-09 — używane ramki RPC bez zmian, addytywne `topP`/`topK` w `get_state`, `set_sampling`, `sampling_change` i kompakcja V2)

## Scope

### In Scope

- Poprawka protokołu RPC (modele `RpcResponse` vs `SessionEvent`, bariera `wait_for_idle`, obsługa `prompt_error`).
- Architektura proces-na-sesję: rejestr sesji, lifecycle procesów, idle-eviction, crash-restart, resume po restarcie.
- REST API v1: CRUD sesji, joby 202 + polling, `abort`/`steer`/`follow_up`, upload załączników, pytania oczekujące (read-only).
- Auth Bearer, rate-limit, timeouty i limity (rozmiar, załączniki, liczba sesji, głębokość kolejki).
- Trwałość: SQLite (WAL) — sesje, joby, transkrypty; recovery po starcie; Idempotency-Key.
- Obserwowalność: logi JSON, `/health`, `/ready`, `/metrics` (Prometheus).
- Konfiguracja z env (12-factor), Dockerfile + compose, HEALTHCHECK, volumes.
- Testy: unit, integracyjne (lokalny `llama.cpp`, ten sam co w `app.log`), kontraktowe, chaos, smoke Docker.
- Shim kompatybilności dla starego `/prompt`; decyzja co do `/prompt/stream` (buforowany replay albo 410).

### Non-Goals

- SSE na żywo jako główny kanał (nie wymagane; co najwyżej buforowany replay).
- Kanał odpowiedzi na pytania agenta (`answer_question` w v1; job blokujący się na pytaniu kończy się stanem `awaiting_input` + abort po timeout).
- Wielowęzłowe skalowanie (cel: jeden węzeł Docker; SQLite wystarczy).
- Pełny sandbox dla narzędzia `bash` agenta poza jail katalogu roboczego (udokumentowane ograniczenie).
- UI graficzne; SDK klienckie w innych językach.
- Migracja danych ze starego systemu (brak trwałych danych do migracji).

## Assumptions

- Lokalny provider `llama.cpp` (model `qwen3.6-…`, jak w `app.log`) jest dostępny do testów integracyjnych; w CI testy integracyjne są oznaczalne i pomijalne bez modelu.
- Start z jednym kluczem API (wiele kluczy/zakresy jako rozszerzenie po v1).
- Retencja jobów/transkryptów: 30 dni (konfigurowalne).
- Jeden węzeł: SQLite + WAL na volume wystarcza; brak Postgres.
- Stary `/prompt` działa synchronicznie na sesji domyślnej do czasu wygaszenia.
- Job zablokowany na pytaniu agenta po `command_timeout` jest abortowany i oznaczany `awaiting_input` z treścią pytania w wyniku.
- Proces `one --mode rpc` nie emituje ramki `ready` — liveness wykrywamy przez `get_state` (ping), nie przez banner.
- Domyślny limit: 8 równoległych sesji (konfigurowalne).
- Wdrożenie: Linux + Docker Compose; TLS terminowany poza aplikacją.

## Open Questions

- Czy upload załączników przez API (`multipart` → katalog serwera → `attachments`) pokrywa wszystkie potrzeby, czy potrzebny jest też tryb „ścieżka serwerowa z allow-listy”?
- Jeden klucz API czy wiele kluczy z zakresami już w v1?
- Docelowy limit równoległych sesji i retencja transkryptów (propozycja: 8 sesji / 30 dni)?

## Tech Stack

- **Python 3.12:** runtime (bez zmian).
- **FastAPI + uvicorn:** HTTP API (bez zmian).
- **Pydantic v2:** modele `RpcResponse` / `SessionEvent` / API (naprawa `fone/models.py`).
- **`one --mode rpc` (pakiet `one-agent`):** silnik agenta, wersja przypięta w obrazie Docker (protokół alpha — pin obowiązkowy).
- **SQLite (WAL, `aiosqlite`):** trwałość sesji/jobów/transkryptów, jeden węzeł.
- **slowapi (lub równoważny token-bucket):** rate-limit.
- **prometheus_client:** `/metrics`.
- **structlog (lub stdlib JSON formatter):** logi strukturalne JSON.
- **Docker + Compose:** wdrożenie; non-root user, HEALTHCHECK, volumes.
- **pytest + httpx:** testy; skrypt `fake-rpc-proces` (udaje stdout `one`) do testów bez modelu.

## Constraints

- Pin wersji `one-agent` w obrazie; każda zmiana wersji wymaga przebiegu testów kontraktowych (protokół alpha).
- Nigdy nie logować sekretów (klucze API, tokeny, treści `login`); odpowiedzi `login` nigdy nie echują kluczy.
- Załączniki: max 4, typy PNG/JPEG/WebP, limity `one`; walidować przed importem.
- `steer`/`follow_up` tylko tekstowe (wymóg `one`).
- Endpointy mutujące idempotentne w obecności `Idempotency-Key`.
- Serwer musi startować też bez modelu (degraded `/ready`, ale `/health` i API administracyjne działają).

## Architecture

```text
klient (localhost/LAN) ──TLS/proxy──▶ FastAPI (Bearer, rate-limit, walidacja)
                                          │ 202 {job_id} / GET /v1/jobs/{id}
                                          ▼
                              SessionManager (rejestr + SQLite)
                                ┌───────────┴───────────┐
                          Worker[s1] … Worker[sN]      JobStore (SQLite WAL)
                          1 proces `one --mode rpc`    queued/running/succeeded/
                          na sesję (cwd-jail, lock,    failed/timeout/aborted/
                          bariera wait_for_idle)       interrupted/awaiting_input
                                └───────────┬───────────┘
                                   transkrypty eventów
                                          ▼
                      /health /ready /metrics, logi JSON
```

- **Warstwa protokołu (`fone/rpc_proto.py`, nowy moduł):** rozdział `RpcResponse` (korelacja po `id`) vs `SessionEvent` (bez `id`) vs `PromptError {requestId}`; czytnik stdout routuje: `response → Future[id]`, `prompt_error → Job[requestId]`, event → magistrala sesji. Nieparsowalne linie → licznik + log (bez zrywania czytnika); stderr procesu → logi (nigdy do parsera).
- **Wzorzec ukończenia promptu:** wyślij `prompt{id=job}` → czekaj na akceptację `response[prompt,success]` → wyślij `wait_for_idle{id=job:barrier}` → zbieraj eventy sesji do `response[wait_for_idle]` (sukces) lub `prompt_error{requestId=job}` (porażka) lub timeout → `abort` → stan `timeout`. Transkrypt = wszystkie eventy w oknie.
- **Worker sesji:** własny proces, `asyncio.Lock` (jedna komenda naraz — eliminuje wyścig atrybucji), env `ONE_CODING_AGENT_DIR=<data>/one-home`, `cwd=<data>/workspaces/<session>`; crash → backoff restart + job `interrupted`; idle > `idle_timeout` → stop procesu (rejestr zostaje); resume = start z tym samym katalogiem/`sessionPath` (fallback: `switch_session`).
- **API v1 (prefix `/v1`):** `POST /v1/sessions`, `GET /v1/sessions`, `GET/DELETE /v1/sessions/{id}`, `POST /v1/sessions/{id}/prompts → 202`, `GET /v1/jobs/{id}`, `GET /v1/jobs?session_id=`, `POST /v1/jobs/{id}/abort`, `POST /v1/sessions/{id}/steer|follow-up|abort`, `POST /v1/sessions/{id}/attachments (multipart)`, `GET /v1/sessions/{id}/pending-questions`, `GET /v1/sessions/{id}/messages`. Legacy: `POST /prompt` (shim → sesja `default`, sync), `/prompt/stream` (buforowany replay SSE albo 410 — decyzja w Fazie 1).
- **Trwałość:** tabele `sessions`, `jobs`, `job_events`, `idempotency_keys`, `schema_version`; start: `running → interrupted`, odbudowa rejestru z `sessions`.
- **Konfiguracja:** `fone/config.py` (nowy) — env > `config.json` > defaults; `config.json` zostaje jako domyślne. Klucze: `FONE_API_KEYS`, `FONE_DATA_DIR`, `FONE_HOST/PORT`, `FONE_MAX_SESSIONS`, timeouty, limity, retencja, CORS.
- **Docker:** multi-stage, non-root, `HEALTHCHECK …/health`, compose: volume danych (SQLite + `one-home` + workspaces + uploads), `env_file`, `restart: unless-stopped`, limity zasobów.

## Architecture Decisions

### ADR-001: Rozdział RpcResponse / SessionEvent + bariera wait_for_idle

**Decision:** Modele protokołu rozdzielone na `RpcResponse` (z `id`, `command`, `success`) i `SessionEvent` (bez `id`); ukończenie promptu wykrywane barierą `wait_for_idle`, nie odpowiedzią akceptacyjną ani szukaniem `id` w eventach.

**Alternatives:**

- Łatanie `RpcEvent.id` jako opcjonalnego i czekanie na `agent_end` bez bariery.
- Traktowanie `turn_end` jako wyniku bez `wait_for_idle`.

**Rationale:** Tak działa `one/modes/rpc_mode.py`: akceptacja jest natychmiastowa, praca asynchroniczna, `wait_for_idle` to jedyna autorytatywna bariera; eventy nie niosą korelacji (potwierdzone w `app.log`).

**Trade-offs:**

- \+: poprawność, odporność na retry/steering w trakcie tury.
- −: 2 rundy komend na prompt; dłuższy, ale deterministyczny czas.

**Consequences:**

- Przepisanie `fone/models.py` (część protokołowa) i czytnika w `fone/rpc_bridge.py`; fixture testowe z realnych kształtów eventów.

### ADR-002: Jeden proces `one` na sesję (pool workers)

**Decision:** `SessionManager` trzyma pool workerów 1:1 (sesja↔proces), szeregowanie komend lockiem w workerze, idle-eviction, crash-restart z backoff.

**Alternatives:**

- Jeden współdzielony proces + `switch_session` przed każdą komendą.
- Kolejka globalna (status quo) z `max_concurrent_tasks=1`.

**Rationale:** Proces `one` ma jedną aktywną sesję; przełączanie w locie przy współbieżności jest wyścigowe, a eventy bez `id` uniemożliwiają atrybucję między sesjami. Wymóg: wiele równoległych sesji.

**Trade-offs:**

- \+: izolacja, prosta atrybucja, niezależny abort/steer, resume.
- −: koszt pamięci/procesu na sesję → cap `FONE_MAX_SESSIONS` + eviction.

### ADR-003: Joby 202 + polling zamiast SSE na żywo

**Decision:** `POST prompt → 202 {job_id}`, wynik przez `GET /v1/jobs/{id}`; transkrypt eventów zapisywany i zwracany w jobie. SSE na żywo nie jest kanałem głównym.

**Alternatives:**

- SSE na żywo (status quo `/prompt/stream`).
- WebSocket.

**Rationale:** Klient nie potrzebuje streamu na żywo; polling jest prosty, trwały (survives restart), cache'owalny i zgodny z limitami; SSE utrudnia durability i resume.

**Trade-offs:**

- \+: trwałość, prostota, idempotencja.
- −: opóźnienie pollingu; buforowany replay SSE najwyżej jako dodatek.

### ADR-004: SQLite (WAL) jako jedyny magazyn trwały

**Decision:** SQLite przez `aiosqlite`, tryb WAL, wolumen Docker, proste wersjonowane migracje SQL.

**Alternatives:**

- Postgres/Redis.
- Pliki JSONL bez DB.

**Rationale:** Jeden węzeł, zero dodatkowych usług w compose, wystarczająca współbieżność zapisów (joby dopisują transkrypt sekwencyjnie w workerze); zapytania to proste klucze.

**Trade-offs:**

- \+: prostota wdrożenia i backupu (jeden plik + volume).
- −: brak skalowania horyzontalnego (poza scopem).

### ADR-005: Bearer API key z env, stały czas porównania

**Decision:** `Authorization: Bearer <key>`, klucze z `FONE_API_KEYS` (nigdy z repo), `hmac.compare_digest`, wyjątek tylko `/health`; brak logowania nagłówków auth i treści sekretów.

**Alternatives:**

- Basic-auth / brak auth za firewallem.
- OAuth/OIDC od razu.

**Rationale:** Wymóg dostępu sieciowego + prostota; OIDC przerost na v1 (odnotować jako rozszerzenie).

### ADR-006: Upload-then-attach dla załączników

**Decision:** Klient wgrywa pliki `multipart` na serwer (`POST …/attachments`, walidacja typu/rozmiaru/limitu), serwer przekazuje **lokalne ścieżki** w `attachments` komendy `prompt`.

**Alternatives:**

- Akceptowanie dowolnych ścieżek serwerowych od klienta.
- Base64 w JSON.

**Rationale:** `one` przyjmuje tylko ścieżki po stronie serwera; dowolne ścieżki = directory traversal; base64 nie jest wspierany przez protokół.

### ADR-007: Jeden serwis Docker + volume (bez orkiestracji procesów na zewnątrz)

**Decision:** Aplikacja zarządza podprocesami `one` wewnątrz kontenera; compose ma jeden serwis + volume; pin wersji `one-agent`.

**Alternatives:**

- Jeden kontener na sesję / sidecary.
- `one` jako usługa zewnętrzna.

**Rationale:** Prostota v1, model procesu-na-sesję jest lekki (subprocess, nie kontener); sidecary mnożą złożoność sieci i discovery.

### ADR-008: Legacy `/prompt` jako shim, `/prompt/stream` jako buforowany replay

**Decision:** `POST /prompt` zostaje jako cienki shim (sesja `default`, odpowiedź synchroniczna). `POST /prompt/stream` zostaje w serii 1.x jako **buforowany replay SSE** po zakończeniu tury (bez streamingu na żywo), oznaczony `deprecated`; docelowym API są joby v1. Usunięcie legacy planowane w 2.0.

**Alternatives:**

- Usunięcie obu od razu.
- `410 Gone` na `/prompt/stream` ze wskazaniem Jobs API.
- Utrzymanie obu bez zmian.

**Rationale:** Nie zrywać istniejących klientów bez okresu przejściowego; streaming na żywo jest technicznie wadliwy i niepotrzebny, a replay zachowuje kształt odpowiedzi SSE dla starych integracji.

**Consequences:**

- `/prompt`, `/prompt/stream`, `/abort` i `/status` mają w OpenAPI `deprecated: true` i tag `legacy` (test `tests/test_openapi_legacy.py`).
- Nowe integracje używają `POST /v1/sessions/{id}/prompts` + `GET /v1/jobs/{id}`; zmiana jest opisana w `CHANGELOG.md`.

## Phases

### Phase 0: Spec-freeze protokołu (bez kodu)

**Objective:** Spisać wiążący kontrakt protokołu na bazie źródła `one`, żeby Fazy 1–2 nie zgadywały.

**Prerequisites:** Dostęp do repo `noxgle/one` (odczyt), `app.log` z realnymi kształtami.

**Expected outcome:** Sekcja kontraktu (komendy/eventy/reguła końca/sesje) zatwierdzona w `TODO.md` jako załącznik decyzji; pin wersji `one-agent`.

**Estimated effort:** 0.5 dnia.

**Confidence:** High.

**Status:** ✅ Done (2026-10-17) — kontrakt w sekcji „Context" (komendy, eventy, reguła końca, sesje) + ADR-001/002; źródło spec: one v0.1.85 (lokalna instalacja), finalny pin w obrazie Docker w Fazie 7.

- [x] **Task:** Katalog komend RPC ze źródła

  - **Description:** Przeczytać `one/modes/rpc_mode.py` (wersja przypięta) i spisać: wszystkie typy komend, wymagane/opcjonalne pola, kształt `response` dla każdej, kody błędów (`parse`, `Unknown command`, `streamingBehavior required`, `steer/follow_up image reject`, `Invalid attachment`). Wynik dopisać do `TODO.md` (podsekcja kontraktu).

  - **Files:** `TODO.md` (załącznik kontraktu)

  - **Dependencies:** None

  - **Acceptance Criteria:**
    - Każda komenda używana w Fazach 1–3 ma udokumentowane pola i odpowiedź.
    - Zapisana przypięta wersja `one-agent`, z której pochodzi spec.

  - **Verification:**
    - `Recenzja: każdy typ komendy z Fazy 1–3 da się wskazać w spisie (grep po nazwie).`

- [x] **Task:** Katalog eventów + reguła końca

  - **Description:** Spisać typy eventów sesji (bez `id`), ich kluczowe pola (`turnId/requestId` w `agent_start`, `assistantMessageEvent` w `message_update`, `isTerminal` w `agent_end`), ramkę `prompt_error {requestId, error}` oraz regułę: akceptacja `prompt` ≠ koniec; koniec = `response[wait_for_idle]` LUB `prompt_error` LUB timeout. Wynik do `TODO.md`.

  - **Files:** `TODO.md` (załącznik kontraktu)

  - **Dependencies:** None

  - **Acceptance Criteria:**
    - Reguła końca jest jednozdaniowa i testowalna.
    - Udokumentowane, które eventy niosą jakąkolwiek korelację.

  - **Verification:**
    - `Recenzja: reguła końca + lista eventów w TODO.md.`

- [x] **Task:** Mechanika sesji i resurrect

  - **Description:** Spisać: pliki/flag CLI sesji (`--session/--resume/--continue/--fork/--session-dir/--no-session`), `ONE_CODING_AGENT_DIR`, komendy `new_session/switch_session/import_session/fork`, pole `sessionFile/sessionId` z `get_state`. Zdefiniować strategię resume fone (ten sam katalog roboczy + `sessionPath`; fallback `switch_session`).

  - **Files:** `TODO.md` (załącznik kontraktu)

  - **Dependencies:** None

  - **Acceptance Criteria:**
    - Strategia resume jest konkretna (kolejność kroków + fallback).
    - Wskazane, skąd wziąć `sessionPath` do zapisu w DB.

  - **Verification:**
    - `Recenzja: strategia resume krok-po-kroku w TODO.md.`

### Phase 1: Poprawka protokołu RPC

**Objective:** Bridge rozumie prawdziwy protokół: parsuje wszystko bez WARNING, koreluje po `id`/`requestId`, kończy prompty barierą.

**Prerequisites:** Phase 0.

**Expected outcome:** `POST /prompt` zwraca pełną odpowiedź ze statusem sukcesu/porażki; zero `Failed to parse` dla znanych eventów; transkrypt zbierany w oknie żądania.

**Estimated effort:** 2–3 dni.

**Confidence:** High (źródło znane).

**Status:** ✅ Done (2026-10-17) — 64 testy zielone; dowody: tests/test_protocol_models.py, tests/test_reader_routing.py, tests/test_prompt_barrier.py, tests/test_fake_one.py, tests/test_stream_replay.py, tests/fixtures/rpc/*.jsonl; po code review naprawiono: wyścig prompt_error (wczesna rejestracja waiters), tracked abort-task, /abort → 504. Decyzja /prompt/stream: wariant A (buforowany replay).

- [x] **Task:** Rozdział modeli RpcResponse / SessionEvent

  - **Description:** W `fone/models.py` zastąpić wadliwy `RpcEvent({id!})` modelami: `RpcResponse {id?, type='response', command, success, data?, error?}`, `SessionEvent {type, pozostałe pola luźne (extra=allow), requestId?/turnId?}`, `PromptErrorEvent {type='prompt_error', requestId?, error?}` + dyskryminowany parser linii (najpierw `json.loads`, potem routing po `type`). Zachować wsteczną nazwę `RpcEvent` jako alias deprecated albo usunąć z jawną notką w PR.

  - **Files:** `fone/models.py`, `tests/test_protocol_models.py` (TBD, nowy)

  - **Dependencies:** Phase 0

  - **Acceptance Criteria:**
    - Wszystkie kształty z `app.log` (`agent_start`, `thinking_delta`, `tool_call_*`, `message_*`, `turn_end`, `agent_end`) parsują się bez błędu.
    - Nieznany typ eventu nie zrywa czytnika (parsing lenient, licznik `unknown_events_total`).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_protocol_models.py -q`

- [x] **Task:** Przepisanie czytnika stdout (routing)

  - **Description:** W `fone/rpc_bridge.py`: czytnik dzieli linie na (a) `response` → `Future` po `id`, (b) `prompt_error` → rozstrzygnięcie joba po `requestId`, (c) event → magistrala sesji (bufor okna aktywnego żądania + licznik). Nieparsowalny JSON → warning + licznik, czytnik żyje dalej. stderr procesu → log (DEBUG), nigdy do parsera. Usunąć starą metodę `_handle_event` opartą na `event.id`.

  - **Files:** `fone/rpc_bridge.py`, `tests/test_reader_routing.py` (TBD, nowy, z fake-procesem)

  - **Dependencies:** Task „Rozdział modeli”

  - **Acceptance Criteria:**
    - `response` z nieznanym `id` nie crashuje (log + licznik).
    - 1000 linii śmiecia na stdout nie zabija czytnika ani procesu.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_reader_routing.py -q`

- [x] **Task:** Wzorzec prompt + bariera wait_for_idle

  - **Description:** Zaimplementować `run_prompt(job_id, message, attachments?)`: wyślij `prompt{id=job_id}` → timeout na akceptację (np. 10 s) → wyślij `wait_for_idle{id=job_id:barrier}` → czekaj na `response[wait_for_idle]` (limit `command_timeout`) LUB `prompt_error{requestId=job_id}` → zwróć `{status, transcript, result_text}`. Timeout bariery → `abort` → błąd timeout. Tekst wynikowy = ostatni tekst asystenta (`message_end`/`get_last_assistant_text`).

  - **Files:** `fone/rpc_bridge.py`, `tests/test_prompt_barrier.py` (TBD, fake-proces)

  - **Dependencies:** Task „Przepisanie czytnika”

  - **Acceptance Criteria:**
    - Sukces kończy się tylko po barierze; porażka async (`prompt_error`) jest raportowana z treścią błędu.
    - Timeout zawsze wysyła `abort` i zwalnia zasoby (brak wiszących `Future`).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_prompt_barrier.py -q`

- [x] **Task:** Fixture'y protokołu z realnych kształtów

  - **Description:** Utrwalić w repo zanonimizowane fixture'y (bazujące na kształtach z `app.log`: akceptacja, strumień `thinking_delta`, `tool_call_*`, `turn_end`, `agent_end`, `prompt_error`) jako `tests/fixtures/rpc/*.jsonl` + skrypt `tests/fake_one.py` (czyta komendy z stdin, odtwarza fixture na stdout). Fixture'y są kontraktowym „snapshotem” wersji `one-agent`.

  - **Files:** `tests/fixtures/rpc/` (TBD, nowe), `tests/fake_one.py` (TBD, nowy)

  - **Dependencies:** Task „Rozdział modeli”

  - **Acceptance Criteria:**
    - Fixture'y zawierają min. scenariusz happy-path, scenariusz z tool-call i scenariusz `prompt_error`.
    - `fake_one.py` mówi protokołem (akceptacja + eventy + bariera) tak, że testy Fazy 1 go używają.

  - **Verification:**
    - `venv/bin/python tests/fake_one.py < tests/fixtures/rpc/happy_path_cmds.jsonl | head -5`

- [x] **Task:** Decyzja i realizacja `/prompt/stream`

  - **Description:** Wybrać i wdrożyć: (wariant A, rekomendowany) buforowany replay SSE z zapisanego transkryptu joba + `event: complete`, albo (wariant B) `410 Gone` z JSON-wskazówką do Jobs API. Usunąć wadliwy generator z pollingiem `Future(timeout=1.0)`.

  - **Files:** `fone/main.py`

  - **Dependencies:** Task „Wzorzec prompt + bariera”

  - **Acceptance Criteria:**
    - Endpoint nie wiesza slotu kolejki w nieskończoność; klient zawsze dostaje terminator (`complete` albo `error`).
    - Zachowanie udokumentowane w opisie endpointu (OpenAPI).

  - **Verification:**
    - `curl -s -X POST localhost:8080/prompt/stream -H 'Content-Type: application/json' -d '{"message":"hi"}' | tail -3`

### Phase 2: Sesje jako pool procesów

**Objective:** Wiele równoległych, izolowanych sesji z lifecycle, eviction i resume.

**Prerequisites:** Phase 1.

**Expected outcome:** Równoległe sesje nie mieszają eventów; crash `one` nie kładzie serwisu; nieużywane procesy gasną; restart odtwarza sesje.

**Estimated effort:** 3–4 dni.

**Confidence:** Medium (interakcja z CLI `one`, flagi sesji).

**Status:** ✅ Done (2026-10-17) — 4/4 taski. ✅ SessionRegistry (20 testów); ✅ Worker procesu (supervision 10, bridge_death 5; review F2b → M1/M1b/M3 naprawione; liveness fix `ensure_ready`; cwd-jail best-effort); ✅ Idle-eviction + resume (resume `--session <path>`; `IdleEvictor` + atomowy `evict_if_idle()`; testy: 10 + integracyjny z realnym `one` — PASS; review F2c → M1/M2 naprawione); ✅ Passthrough sterujący (abort/steer/follow_up/get_messages/get_pending_questions; `WorkerNotRunningError`/`ControlCommandError`; status „aborted” z `turn_end{aborted:true}`; testy: 6; review F2d → Major #1 naprawiony). Suite: 115 passed + 1 deselected (integration PASS ~29 s). Dalej: Phase 3 (REST API v1 + auth).

- [x] **Task:** SessionRegistry (metadane, bez DB w tym tasku — in-memory + interfejs store)

  - **Description:** Klasa rejestru: `create(name?) → {session_id, cwd, sessionPath?, created_at, last_used_at, state: idle|running|evicted}`, `get/list/remove`, egzekucja limitu `max_sessions` (odmowa `409` z `Retry-After`-podobną wskazówką). `cwd = <data>/workspaces/<session_id>` tworzone przy sesji.

  - **Files:** `fone/sessions.py` (TBD, nowy), `tests/test_session_registry.py` (TBD)

  - **Dependencies:** Phase 1

  - **Acceptance Criteria:**
    - Przekroczenie limitu zwraca przewidywalny błąd (nie crash).
    - ID sesji: `uuid4` hex; nazwy opcjonalne, unikalność nie wymagana.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_session_registry.py -q`

- [x] **Task:** Worker procesu (spawn, nadzór, cwd-jail, env)

  - **Description:** `SessionWorker`: start `one --mode rpc` z `cwd=workspace sesji`, env `ONE_CODING_AGENT_DIR=<data>/one-home`; ping liveness komendą `get_state`; crash (EOF stdout / exit code) → oznaczony stan, eksponencjalny backoff restartu (max 5 prób), aktywny job → `interrupted`. Stderr → log z tagiem sesji. Blokada: jeden worker = jeden lock szeregujący komendy.

  - **Files:** `fone/worker.py` (TBD, nowy), `fone/rpc_bridge.py` (refactor: wydzielić transport procesu do współdzielenia)

  - **Dependencies:** Task „SessionRegistry”

  - **Acceptance Criteria:**
    - `kill -9` procesu `one` w trakcie joba → job `interrupted`, worker restartuje się i przyjmuje kolejny job.
    - Proces nie widzi plików poza swoim `cwd` (test: prompt `ls ..` nie wychodzi poza workspace w teście integracyjnym — best-effort, udokumentować).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_worker_supervision.py -q` (fake-proces z symulacją crasha)

- [x] **Task:** Idle-eviction + resume

  - **Description:** Evictor: proces bez aktywności > `idle_timeout` (default 15 min) jest zatrzymywany, wpis rejestru przechodzi w `evicted` (zachowuje `cwd` + `sessionPath` z `get_state`). Następny job sesji: start procesu z tym samym `cwd`; resume historii: ten sam katalog sesji `one` (fallback: `switch_session{sessionPath}`). `get_state.sessionFile/sessionId` zapisywane po każdym starcie.

  - **Files:** `fone/sessions.py`, `fone/worker.py`, `tests/test_eviction_resume.py` (TBD)

  - **Dependencies:** Task „Worker procesu”

  - **Acceptance Criteria:**
    - Po eviction i nowym prompcie historia jest kontynuowana (ingu `get_messages` zawiera starsze wpisy — test integracyjny z realnym `one`).
    - Brak wycieku procesów zombie (test: N cykli evict/resume → liczba procesów wraca do bazowej).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_eviction_resume.py -q`

  - **Notes (2026-10-17):** Resume: flaga `--session <path>` przy każdym spawnie (start/restart/crash-restart); na żywym `one` 0.1.85 po resume ten sam `sessionId`/`sessionFile`. `switch_session{sessionPath}` zweryfikowany dogfoodingiem, ale fallbacku NIE zaimplementowano (nie był potrzebny). Eviction: `IdleEvictor` (default 900 s / 30 s) + atomowy `SessionWorker.evict_if_idle()` pod `_lock` (naprawa M1: TOCTOU evictor vs świeży prompt); M2: warning, gdy plik sesji do wznowienia zniknął. Test integracyjny: `venv/bin/python -m pytest -m integration tests/test_integration_evict_resume.py -q` (skip bez `one`/modelu; PASS ~25 s — historia kontynuowana po evict→resume).

- [x] **Task:** Passthrough sterujący na sesję (abort/steer/follow_up/get_state)

  - **Description:** Metody workera: `abort()`, `steer(message)`, `follow_up(message)` (tylko tekst, walidacja), `get_state()`, `get_messages()`, `get_pending_questions()` — wszystkie przez lock sesji, z timeoutem i mapowaniem błędów protokołu na wyjątki domenowe.

  - **Files:** `fone/worker.py`, `tests/test_worker_control.py` (TBD)

  - **Dependencies:** Task „Worker procesu”

  - **Acceptance Criteria:**
    - `steer` z załącznikami odrzucany po stronie API z `422` (nigdy nie dociera do `one`).
    - `abort` w trakcie joba → job `aborted`, worker gotowy na kolejny prompt.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_worker_control.py -q`

  - **Notes (2026-10-17):** `abort()`/`steer()`/`follow_up()` świadomie omijają `_lock` (run_prompt trzyma go przez cały job; sterowanie ma sens w trakcie — realne `one` tylko kolejkuje tekst i emituje `queue_update`). `get_messages`/`get_pending_questions`/`get_state` przez `send_command` (lock). Błędy: brak procesu → `WorkerNotRunningError` (także wyścig z `stop()` — naprawa review F2d Major #1), `success=false` → `ControlCommandError`. Status `aborted` wykrywany po ostatnim `turn_end{aborted:true}` (barrier wciąż success). Text-only: walidacja przed wysłaniem (odrzucenie załączników jako 422 — Faza 3). Testy: `tests/test_worker_control.py` (6, w tym regresyjny T6 na wyścig ze `stop()`).

### Phase 3: REST API v1 + auth

**Objective:** Kompletne, uwierzytelnione API sesji i jobów.

**Prerequisites:** Phase 2.

**Expected outcome:** Klient robi pełny cykl bez dotykania protokołu: klucz → sesja → prompt → polling → wynik; stare `/health` działa bez auth.

**Estimated effort:** 3 dni.

**Confidence:** High.

**Status:** ✅ Done (2026-10-18) — ✅ Auth Bearer + model błędów (`fone/auth.py`, `fone/errors.py`; publiczne tylko GET/HEAD `/health`, `/metrics` z localhost; `hmac.compare_digest`; kody błędów wg planu + `internal`; testy: `test_auth.py` 20; review F3-T1 PASS WITH CONCERNS → M1 HEAD /health + MN1 trailing slash naprawione). ✅ CRUD sesji (`fone/api_sessions.py`, modele v1 w `fone/models.py`, wiring w `fone/main.py` — env `FONE_DATA_DIR`/`FONE_MAX_SESSIONS`; testy: `test_api_sessions.py` 25; review PASS WITH CONCERNS → M1 ekspozycja `cwd`/`session_path` świadomie zaakceptowana [API za auth; kandydat do rewizji w Fazie 5], nity odrzucone; korekty po I rundzie: regresja 409→conflict, 204 bez ciała, modele w OpenAPI). ✅ Joby promptów 202 + polling (`fone/jobs.py` — JobManager, kolejki FIFO per sesja, globalny semafor, IdleEvictor; `fone/api_jobs.py`; modele v1 jobów; wiring w `fone/main.py`; testy: `test_api_jobs.py` 21; fix realnego wyścigu abort vs semafor + komplet testów kontrolnych; review PASS WITH CONCERNS → przyjęte: test abortu queued + zawężenie wyjątków retry abortu; odrzucone findings błędne [exclude_none nie ukrywa 0, submit synchroniczny, evictor już list()]). ✅ Upload załączników (`fone/attachments.py` — AttachmentStore: magic bytes PNG/JPEG/WebP, ≤10 MB, 1–4 pliki, atomowy zapis, ID→ścieżka w obrębie sesji; `fone/api_attachments.py`; resolver w `fone/api_jobs.py`; `--record-attachments` w fake_one; zależność `python-multipart 0.0.32`; testy: `test_attachments.py` 14). ✅ Rate-limit + walidacja wejścia (`fone/ratelimit.py` — przesuwne okno per hash klucza/IP, scope `prompts`/`default`, nagłówki `X-RateLimit-*`/`Retry-After`, `/metrics` Prometheus, env `FONE_RATE_LIMIT_PROMPTS`/`FONE_RATE_LIMIT_DEFAULT`/`FONE_RATE_LIMIT_WINDOW`; cap `message` 32 KB wspólny dla v1/legacy; testy: `test_ratelimit.py` 14). ✅ Shim legacy `/prompt` (`fone/api_legacy.py` — sesja `default`, sync polling, stary kształt odpowiedzi, timeout 504 + abort, `deprecated=True`; testy: `test_legacy_shim.py` 11). ✅ Endpointy sterowania sesją (`fone/api_session_control.py` — steer/follow-up/abort, pending-questions, messages z lazy resume; `JobManager.get_or_create_worker`; `SessionWorker.ensure_control_ready`; testy: `test_session_control.py` 21). Suite: 241 passed + 1 deselected (2 przebiegi). Faza 3 zakończona; dalej Faza 4 (SQLite/recovery).

- [x] **Task:** Auth Bearer + model błędów

  - **Description:** Middleware/zależność FastAPI: wymagany `Authorization: Bearer` (porównanie `hmac.compare_digest` z kluczami `FONE_API_KEYS`), ścieżki publiczne tylko `GET /health` (i `/metrics` tylko z localhost lub kluczem — decyzja w tasku, udokumentować). Ujednolicony format błędu `{success:false, error:{code, message}}` + kody: `unauthorized`, `forbidden`, `not_found`, `conflict`, `rate_limited`, `validation`, `timeout`, `upstream_error`.

  - **Files:** `fone/auth.py` (TBD, nowy), `fone/main.py`, `tests/test_auth.py` (TBD)

  - **Dependencies:** Phase 2

  - **Acceptance Criteria:**
    - Brak nagłówka → `401`; zły klucz → `401` w stałym czasie (brak różnicowania); `/health` bez klucza → `200`.
    - Klucz nigdy nie trafia do logów (test na redakcję nagłówka).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_auth.py -q`

  - **Notes (2026-10-17):** Decyzje: brak `FONE_API_KEYS` → auth WYŁĄCZONY (tryb dev + warning w logu — deployment musi to opisać); klucze czytane per-żądanie; `/metrics` bez klucza tylko z localhost; 401 identyczny dla złego i brakującego klucza; nagłówki auth nigdy nie logowane (test caplog). Istniejące endpointy (`/status`, `/prompt`, `/abort`, `/prompt/stream`) są teraz za auth; `GET/HEAD /health` publiczny. Review: M1 (HEAD /health przez `methods=["GET","HEAD"]`) + MN1 (trailing slash `/health/`) naprawione + testy E2E (`TestClient(..., client=("127.0.0.1", ...))` dla `/metrics`, identyczność body 401).

- [x] **Task:** CRUD sesji

  - **Description:** `POST /v1/sessions {name?} → 201 {session_id,…}`, `GET /v1/sessions`, `GET /v1/sessions/{id}`, `DELETE /v1/sessions/{id}` (stop procesu + tombstone w DB; workspace zachowany do retencji). Walidacja ID (format), `404` dla nieznanych.

  - **Files:** `fone/main.py`, `fone/api_sessions.py` (TBD, nowy router), `tests/test_api_sessions.py` (TBD)

  - **Dependencies:** Task „Auth Bearer”

  - **Acceptance Criteria:**
    - Cykl create→get→delete działa; usunięta sesja zwraca `404` przy prompcie.
    - Limit `max_sessions` → `409 {code: session_limit}`.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_api_sessions.py -q`

  - **Notes (2026-10-18):** Zrealizowane per AC: POST 201 (body = `SessionInfo.to_dict()`), GET 200 (`{sessions:[…]}` sort po `created_at`), GET{id} 200, DELETE 204 (puste ciało). Format ID `^[0-9a-f]{32}$`: zły format → 422 `validation`; poprawny/nieznany → 404 `not_found`; limit → 409 `session_limit` (nowa stała `CODE_SESSION_LIMIT`; generyczne mapowanie `_STATUS_TO_CODE[409]` pozostaje `conflict`). DELETE: opcjonalny hook `get_worker` z `await worker.stop()` w try/except (dead worker nie blokuje), seam `app.state.session_workers` pod kolejny task; workspace nie kasowany (retencja). Wiring w `main.py`: `FONE_DATA_DIR` (default `<repo>/data`), `FONE_MAX_SESSIONS` (default 8). Modele v1 w `fone/models.py` jawnie w OpenAPI. Decyzja: odpowiedzi zawierają `cwd`/`session_path` — świadomie (API uwierzytelnione, przydatne operatorsko i dla uploadu załączników; do rewizji w Fazie 5). Weryfikacja: `pytest tests/test_api_sessions.py -q` → 25 passed; pełna suite → 160 passed + 1 deselected; smoke e2e: create/get/list/delete/404/422/409 OK, generyczny HTTPException(409) → `conflict`.

- [x] **Task:** Joby promptów 202 + polling

  - **Description:** `POST /v1/sessions/{id}/prompts {message, attachments?[], idempotency?} → 202 {job_id, status: queued}`; `GET /v1/jobs/{job_id} → {status, result_text?, transcript?, events_count, error?}`; `GET /v1/jobs?session_id=&status=&limit=`; `POST /v1/jobs/{id}/abort`. Stan `awaiting_input` gdy wykryto pytanie agenta (treść pytania w wyniku). Kolejka per sesja FIFO (głębokość cap → `409`), globalny cap współbieżności.

  - **Files:** `fone/api_jobs.py` (TBD, nowy), `fone/main.py`, `tests/test_api_jobs.py` (TBD)

  - **Dependencies:** Task „CRUD sesji”

  - **Acceptance Criteria:**
    - `POST` wraca < 300 ms bez czekania na model (test czasowy z fake-procesem).
    - Polling pokazuje przejścia `queued → running → succeeded` z tekstem równym ostatniemu tekstowi asystenta z transkryptu.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_api_jobs.py -q`

  - **Notes (2026-10-18):** Zrealizowane per AC. Moduły: `fone/jobs.py` (JobStatus/Job/InMemoryJobStore/JobManager — worker per sesja lazy + resume, kolejka FIFO per sesja, consumer-task per sesja, globalny semafor `max_running_jobs`, `queue_full` przy capie, `awaiting_input` po niepustym `get_pending_questions`, IdleEvictor wpięty), `fone/api_jobs.py` (202/GET/lista/abort, `include_transcript` opt-in). Wiring `main.py`: env `FONE_MAX_QUEUED_PER_SESSION` (10), `FONE_MAX_RUNNING_JOBS` (8), `FONE_IDLE_TIMEOUT` (900); CRUD `get_worker` → `job_manager.get_worker`. Wyścig abort vs globalny semafor naprawiony (re-check ABORTED po wejściu w semafor) + test regresyjny `test_abort_while_waiting_for_global_slot`. Testy: 21 (w tym: <300 ms, queue_full, abort running + reuse, abort queued, global cap, auth, awaiting_input); pełna suite 181 passed (min. 2 przebiegi, stabilnie). Review PASS WITH CONCERNS: przyjęto test abortu queued + zawężenie wyjątków retry abortu; odrzucono findings merytorycznie błędne (m.in. `exclude_none` nie ukrywa `0` — sprawdzone empirycznie; `submit` synchroniczny — brak wyścigu `_ensure_consumer`; `IdleEvictor` już dostaje `list()`). Świadome ograniczenia: brak timeoutu wallclock joba i uploadu (Faza 5/kolejny task); po `shutdown()` job w toku może zostać `running` w ulotnym store; brak endpointów steer/follow-up/abort sesji — domknięte w tasku „Endpointy sterowania sesją”.

- [x] **Task:** Upload załączników

  - **Description:** `POST /v1/sessions/{id}/attachments` (`multipart`, pola `files[]`): walidacja PNG/JPEG/WebP, ≤ 10 MB każdy, max 4 na prompt (przy `prompt` z > 4 → `422` zanim cokolwiek dotrze do `one`); zapis `<data>/uploads/<session>/`; odpowiedź `{attachment_ids, paths}`; `prompt.attachments` przyjmuje ID z tego endpointu (mapowanie ID→ścieżka po stronie serwera). Czyszczenie po retencji.

  - **Files:** `fone/api_attachments.py` (TBD, nowy), `tests/test_attachments.py` (TBD)

  - **Dependencies:** Task „Joby promptów”

  - **Acceptance Criteria:**
    - Plik `.exe` / SVG / > 10 MB → `422`; ścieżka `../` w nazwie → zneutralizowana.
    - Koniec-do-końca: upload PNG → prompt z attachment → `one` dostaje istniejącą ścieżkę (test z fake-procesem asertującym `attachments`).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_attachments.py -q`

  - **Notes (2026-10-18):** Zrealizowane per AC. `fone/attachments.py`: `AttachmentStore` zapisuje do `<data>/uploads/<session_id>/<uuid>.<ext>`; nazwa od klienta ignorowana (path traversal neutralizowany), typ z magic bytes (PNG/JPEG/WebP — spoofowany `Content-Type` odrzucany), limit 10 MB/plik i 1–4 pliki/żądanie, walidacja całej partii przed zapisem + sprzątanie przy błędzie zapisu. `fone/api_attachments.py`: `POST /v1/sessions/{id}/attachments` (multipart `files[]`) → 201 `{attachment_ids, paths}`; nieznana sesja → 404, błędy walidacji → 422. `fone/api_jobs.py`: opcjonalny `attachment_resolver` (w `main.py` = `attachment_store.resolve`) mapuje ID→ścieżki przed utworzeniem joba; nieznane/obce ID → 422 `validation`, więc nic nie trafia do `one`. `tests/fake_one.py`: `--record-attachments PATH` zapisuje `attachments` z promptu (test E2E asertuje istniejącą ścieżkę). Zależność: `python-multipart 0.0.32` (wymagana przez `UploadFile`; brak pliku requirements w repo — przy deployu dołożyć). Testy: 14 (PNG/JPEG/WebP, 4 pliki OK, EXE/SVG/spoof/>10 MB/5 plików/puste → 422, traversal, nieznana sesja 404, auth 401/201, E2E ścieżka, nieznane i obce ID). Suite: 195 passed + 1 deselected (2 przebiegi). Świadome ograniczenia: brak czyszczenia retencyjnego uploadów i brak kasowania uploadów przy DELETE sesji (Faza 5); brak limitu liczby plików na poziomie parsera multipart (DoS — rate-limit w kolejnym tasku).

- [x] **Task:** Rate-limit + walidacja wejścia

  - **Description:** Rate-limit (np. slowapi): `POST prompts` X/min na klucz, reszta wyżej; cap `message` (np. 32 KB → `413/422`); ostre timeouty HTTP klienta. Testy na `429` z nagłówkiem limitu.

  - **Files:** `fone/main.py`, `fone/ratelimit.py` (TBD), `tests/test_ratelimit.py` (TBD)

  - **Dependencies:** Task „Auth Bearer”

  - **Acceptance Criteria:**
    - Przekroczenie limitu → `429 {code: rate_limited}`; liczniki widoczne w `/metrics`.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_ratelimit.py -q`

  - **Notes (2026-10-18):** Zrealizowane per AC. `fone/ratelimit.py`: `RateLimiter` (przesuwne okno, `deque` timestampów, okresowy sweep kubełków) + middleware `install_rate_limit`; tożsamość = SHA-256 klucza API gdy auth włączony, inaczej IP (rotacja dowolnych Bearerów w trybie dev nie tworzy nowych kubełków — test regresyjny). Dwa zakresy: `prompts` (POST `/v1/sessions/{id}/prompts` + legacy `/prompt`, `/prompt/stream`) i `default` (reszta); `/health` i `/metrics` zwolnione. Odpowiedź 429: `{code: rate_limited}` + `Retry-After`, `X-RateLimit-Limit/Remaining/Reset` (nagłówki także na sukcesie). `/metrics` (Prometheus text) eksponuje `fone_rate_limit_allowed_total`, `fone_rate_limit_rejected_total` per scope i `fone_rate_limit_tracked_buckets`; auth: middleware Bearer jest warstwą zewnętrzną (401 nie zużywa limitu), `/metrics` z localhost bez klucza lub z kluczem. Wiring: `install_rate_limit` przed `install_auth`; env `FONE_RATE_LIMIT_PROMPTS` (30/min), `FONE_RATE_LIMIT_DEFAULT` (300/min), `FONE_RATE_LIMIT_WINDOW` (60 s); `<=0` wyłącza limit. Cap `message`: wspólna stała `MAX_PROMPT_MESSAGE_LENGTH = 32768` w `models.py` dla `PromptJobRequest`, `PromptRequest`, `PromptRequestStream` → 422. Testy: 14 (429+headers, per-key, dev-IP, sliding window, Retry-After, exempt, metrics, auth-before-limit, klasyfikacja, cap 32 KB). Suite: 209 passed + 1 deselected (2 przebiegi). Świadome ograniczenia: stan per-proces (multi-worker = osobne liczniki), brak rozproszonego store (Redis w razie potrzeby), 401 nie są rate-limitowane (auth first).

- [x] **Task:** Shim legacy `/prompt`

  - **Description:** Stary `POST /prompt` → sesja `default` (auto-create), synchroniczne czekanie do `command_timeout`, odpowiedź w starym kształcie `PromptResponse` (pola `success/data/error/events`). Oznaczyć `deprecated=True` w OpenAPI.

  - **Files:** `fone/main.py`, `tests/test_legacy_shim.py` (TBD)

  - **Dependencies:** Task „Joby promptów”

  - **Acceptance Criteria:**
    - Stary klient (`curl` z `AGENTS.md`) działa bez zmian; odpowiedź zawiera transkrypt w `events`.

  - **Verification:**
    - `curl -s -X POST localhost:8080/prompt -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"message":"hi"}' | head -c 300`

  - **Notes (2026-10-18):** Zrealizowane per AC. `fone/api_legacy.py`: `build_legacy_prompt_router` — sesja `default` auto-create/reuse (po DELETE odtwarzana), submit przez `JobManager`, polling statusu co 50 ms do `wait_timeout` (= `COMMAND_TIMEOUT`), timeout → best-effort abort + `504 timeout`. Odpowiedź zachowuje stary kształt `PromptResponse` (`success/data/error/events`); `data.status` w słowniku legacy (`completed`/`failed`/`aborted`/`timeout`) + `job_status` v1, `data.id` echo klienta, transkrypt w `events` i `data.events`. `awaiting_input` → `success=true`, `status=completed`, `job_status=awaiting_input` + `question`. `deprecated=True` w OpenAPI. Testy: 11 (`tests/test_legacy_shim.py`) — kształt, OpenAPI, create/reuse/recreate sesji default, echo ID, failed, awaiting_input, timeout+abort+reuse workera, `queue_full` 409, `session_limit` 409, auth 401. Suite: 220 passed + 1 deselected (2 przebiegi). Świadome ograniczenia: synchroniczny shim zajmuje slot workera do timeoutu; `default` liczy się do `FONE_MAX_SESSIONS`; SSE `/prompt/stream` pozostaje na starym bridge'u (poza zakresem shimu).

- [x] **Task:** Endpointy sterowania sesją (steer / follow-up / abort / pending-questions / messages)

  - **Description:** Uzupełnienie luki względem architektury API v1 (linia 112), której nie pokrywał żaden task Fazy 3: `POST /v1/sessions/{id}/steer|follow-up|abort`, `GET /v1/sessions/{id}/pending-questions`, `GET /v1/sessions/{id}/messages`. Komendy sterujące wyłącznie tekstowe (bez załączników), `409` bez żywego workera; odczyt historii wznawia proces z `session_path` po eksmisji; brak historii i workera → pusta lista bez spawnu `one`.

  - **Files:** `fone/api_session_control.py` (nowy), `fone/models.py`, `fone/jobs.py` (`get_or_create_worker`), `fone/worker.py` (`ensure_control_ready`), `fone/main.py`, `tests/test_session_control.py` (nowy)

  - **Dependencies:** Task „Joby promptów” (metody sterujące workera z Fazy 2)

  - **Acceptance Criteria:**
    - steer/follow-up/abort w trakcie tury → `200`; nieznana sesja → `404`; brak workera → `409`; pusty/biały tekst → `422`.
    - `GET messages` po eksmisji zwraca historię (lazy resume), a świeża sesja bez historii → `[]` bez uruchamiania `one`.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_session_control.py -q`

  - **Notes (2026-10-18):** `fone/api_session_control.py`: pięć endpointów; steer/follow-up przekazują tekst przez `SessionWorker`, abort przez `worker.abort()` (job kończy się jako `aborted` na podstawie `turn_end{aborted:true}`). `fone/jobs.py`: `get_or_create_worker` — leniwe tworzenie workera (bez startu procesu) dla odczytu historii po eksmisji. `fone/worker.py`: `ensure_control_ready` — akceptuje READY **i BUSY**, bo `ensure_ready` czeka tylko na READY (przejście READY→BUSY w `run_prompt` powodowało 30-sekundowe timeouty); STOPPED startuje pod `_start_lock`, CRASHED/STARTING czeka na nadzorcę, DEAD → `WorkerDeadError`. Mapowanie błędów: 404 `not_found`, 409 `conflict` (WorkerNotRunning/Dead), 422 `validation` (biały tekst), 504 `timeout`, 502 `upstream_error` (ControlCommandError). `GET messages`: worker istnieje → odczyt; brak workera + `session_path` → lazy resume; brak obu → `[]`. `GET pending-questions`: brak/STOPPED/DEAD workera → `[]` bez spawnu. `tests/fake_one.py`: abort honorowany także przed barierą `wait_for_idle` (`abort_pending`), więc anulowanie tuż po `202` jest deterministyczne. Testy: 21 (`tests/test_session_control.py`) — steer/follow-up/abort w locie, start STOPPED workera, 404/409/422, historia po jobie i po eksmisji (resume z `--session`), puste listy bez spawnu, pytania, auth 401, OpenAPI. Suite: 241 passed + 1 deselected (2 przebiegi). Ograniczenia: abort jest best-effort (wyścig z zakończeniem tury); `GET messages` może jednorazowo uruchomić proces dla sesji z zapisaną historią; `GET messages`/`pending-questions` w trakcie tury czekają na zwolnienie locka workera (`send_command`); endpointy nie tworzą jobów.

### Phase 4: Trwałość (SQLite) + recovery

**Objective:** Nic nie ginie przy restarcie: sesje wznawialne, joby rozliczalne, powtórzone żądania bezpieczne.

**Prerequisites:** Phase 3.

**Expected outcome:** Restart kontenera → joby `running` jako `interrupted`, sesje z historią do wznowienia, powtórzony `POST` z tym samym `Idempotency-Key` nie dubluje pracy.

**Estimated effort:** 2–3 dni.

**Confidence:** High.

**Status:** ✅ Done (2026-10-28) — ✅ Schemat SQLite + migracje (`fone/store.py`, `fone/migrations/001_initial.sql` + `002_idempotency.sql`; WAL/`busy_timeout`/`foreign_keys`/`synchronous=NORMAL`, runner transakcyjny z re-checkiem wersji; migracja w lifespan `fone/main.py`; testy: `test_store.py` 12). ✅ Podpięcie jobów i transkryptów do store (`SQLiteJobStore` + migracja `003_transcript_meta.sql`, przyrostowy zapis eventów przez callback bridge'a, bufor + okresowy flush, cap 5 MB z licznikiem/flagą, leniwe ładowanie transkryptu, recovery `interrupt_active()` w lifespan; testy: `test_job_persistence.py` 6). ✅ Idempotency-Key (`Idempotency-Key` 1–255 znaków, globalny UNIQUE, TTL, replay bez kolejki, konflikt → 422; testy: `test_idempotency.py` 12). ✅ Recovery przy starcie (`SQLiteSessionStore`, sesje `EVICTED` bez spawnu procesów, `fone_recovered_jobs_total`, zapis `session_path` przed długą turą; testy: `test_recovery.py` 5). Suite: 276 passed + 1 deselected (2 przebiegi). Dalej: Phase 5.

- [x] **Task:** Schemat SQLite + migracje

  - **Description:** `fone/store.py` (TBD): tabele `schema_version`, `sessions(id, name, cwd, session_path, state, created_at, last_used_at)`, `jobs(id, session_id, status, message, result_text, error_code, error_msg, created_at, finished_at, idempotency_key UNIQUE)`, `job_events(job_id, seq, event_json)`, indeksy; WAL + `busy_timeout`; migracje wersjonowane `fone/migrations/*.sql` z runnerem przy starcie.

  - **Files:** `fone/store.py`, `fone/migrations/001_initial.sql`, `fone/migrations/002_idempotency.sql`, `fone/main.py`, `tests/test_store.py`, `tests/fixtures/store_v1.sql`

  - **Dependencies:** Phase 3

  - **Acceptance Criteria:**
    - Start na pustym `DATA_DIR` tworzy schemat v1; start na v1 migruje do v2 (test z fixture DB v1).
    - Zabicie procesu w trakcie zapisu nie korumpuje DB (WAL + test crash-reopen).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_store.py -q`

  - **Notes (2026-10-27):** `fone/store.py`: `SQLiteStore` — połączenie per operacja (`isolation_level=None`), `PRAGMA journal_mode=WAL`, `busy_timeout`, `foreign_keys=ON`, `synchronous=NORMAL`; migracje `fone/migrations/NNN_nazwa.sql` stosowane rosnąco w `BEGIN IMMEDIATE` z ponownym sprawdzeniem wersji wewnątrz transakcji (bezpieczny równoległy start procesów), podział instrukcji przez `sqlite3.complete_statement`, walidacja nazw/duplikatów wersji. Schemat: `schema_version`, `sessions`, `jobs` (+`attachments_json`, `question`, `started_at`, indeksy per sesja/status), `job_events(job_id, seq, event_json)` z kaskadą `ON DELETE CASCADE`; migracja v2 dodaje `idempotency_key` + częściowy indeks UNIQUE (NULL dozwolone wielokrotnie). Wiring: `SQLiteStore(_data_dir)` w `fone/main.py`, `store.migrate()` na początku lifespan (błąd schematu zatrzymuje start przed spawnem `one`). Testy: 11 w momencie domknięcia tasku (`tests/test_store.py`) — pusty→v2, idempotencja, kolumny, fixture v1→v2 z zachowaniem danych, UNIQUE klucza, PRAGMA, kaskady, crash-reopen (`os._exit` w trakcie transakcji → `integrity_check=ok`), odrzucenie złych/duplikatów nazw, atomowość nieudanej migracji. Smoke: świeży `FONE_DATA_DIR` → `schema_version [1,2]`, WAL, 17 ścieżek OpenAPI bez zmian. Świadome ograniczenia: migracje tylko forward (brak downgrade); `PRAGMA foreign_keys` ustawiane wyłącznie na połączeniach `SQLiteStore` (surowe `sqlite3.connect` go nie dziedziczy); `job_events` bez indeksu po czasie. Suite: 252 passed + 1 deselected (2 przebiegi). Uwaga: po tasku „Podpięcie jobów…” head schematu to v3 (`003_transcript_meta.sql`), a `tests/test_store.py` liczy 12 testów.

- [x] **Task:** Podpięcie jobów i transkryptów do store

  - **Description:** Worker zapisuje eventy okna żądania do `job_events` na bieżąco (co N eventów / co sekundę), finalizuje `jobs` przy końcu; `GET job` czyta z DB (działa też po restarcie). Cap rozmiaru transkryptu (np. 5 MB/job → dalej tylko licznik + trunc-marker).

  - **Files:** `fone/store.py`, `fone/jobs.py`, `fone/rpc_bridge.py`, `fone/worker.py`, `fone/api_jobs.py`, `fone/api_legacy.py`, `fone/models.py`, `fone/main.py`, `fone/migrations/003_transcript_meta.sql`, `tests/test_job_persistence.py`

  - **Dependencies:** Task „Schemat SQLite”

  - **Acceptance Criteria:**
    - Kill API w trakcie joba → po restarcie job widoczny jako `interrupted` z częściowym transkryptem.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_job_persistence.py -q`

  - **Notes (2026-10-28):** `fone/store.py`: `SQLiteJobStore` (implementuje `JobStore`) — metadane w `jobs` (upsert, FK do `sessions` przez opcjonalny `session_provider`), eventy w `job_events`; bufor `_TranscriptBuffer` z flush co 25 eventów / 1 s, licznikiem `events_count` i limitem `max_transcript_bytes` (domyślnie 5 MB, env `FONE_MAX_TRANSCRIPT_BYTES`). Po przekroczeniu limitu dalsze eventy nie są zapisywane, rośnie tylko licznik, a `transcript_truncated` trafia do API. `get()` ładuje metadane bez transkryptu (leniwe `get_events()`), więc lista jobów nie ciągnie MB z DB. `interrupt_active()` oznacza `queued`/`running` jako `interrupted` z zachowaniem częściowego transkryptu. `fone/migrations/003_transcript_meta.sql`: `events_count` + `transcript_truncated` (ALTER na istniejących jobach z defaultami). `fone/rpc_bridge.py`: `OneRPCBridge.run_prompt(..., on_event=...)` — listener wywoływany w readerze dla każdego `SessionEvent`, wyjątki callbacku logowane bez przerywania stdout; właściwa logika przeniesiona do `_run_prompt`. `fone/worker.py`: przekazuje `on_event` do bridge'a. `fone/jobs.py`: `Job` + `events_count`/`transcript_truncated`/`transcript_loaded`/`idempotency_key`; `JobManager._record_event` (błąd zapisu nie zabija joba), okresowy `_flush_job_events` (env `FONE_JOB_EVENT_FLUSH_INTERVAL`, domyślnie 1 s) i finalny flush przez `save()`; `get(include_transcript=True)` doładowuje transkrypt z DB. `fone/api_jobs.py`: `GET /v1/jobs/{id}?include_transcript=true` czyta z DB; `fone/api_legacy.py`: terminalny job doładowuje transkrypt przed odpowiedzią; `fone/models.py`: `transcript_truncated` w `JobResponse`. `fone/main.py`: `SQLiteJobStore` zamiast `InMemoryJobStore`, `interrupt_active()` w lifespan przed startem `one`. Testy: 6 (`tests/test_job_persistence.py`) — kompletny job + eventy + wiersz sesji, odczyt po „restarcie” (nowy manager/rejestr), przyrostowy zapis przed końcem joba, interrupted z częściowym transkryptem po shutdown + recovery, cap bajtów, flush bufora na `save()`. Smoke: job `running` w DB przed startem → `interrupted` + transkrypt przez API, `schema_version [1,2,3]`, WAL. Suite: 259 passed + 1 deselected (2 przebiegi). Ograniczenia: zapis eventów jest synchroniczny w pętli zdarzeń (małe paczki, WAL); sesje bez joba nie trafiają jeszcze do DB (task „Recovery”); brak retencji/DB cleanup; `interrupt_active()` nie odbudowuje rejestru sesji.

- [x] **Task:** Idempotency-Key

  - **Description:** Nagłówek `Idempotency-Key` na `POST prompts`: ten sam klucz + ten sam `session_id` + ten sam body w 24 h → zwrot istniejącego `job_id` bez nowej pracy; inny body → `422`. Klucze sprzątane po retencji.

  - **Files:** `fone/api_jobs.py`, `fone/jobs.py`, `fone/store.py`, `fone/main.py`, `fone/migrations/002_idempotency.sql`, `tests/test_idempotency.py`

  - **Dependencies:** Task „Podpięcie jobów do store”

  - **Acceptance Criteria:**
    - 3× powtórzony POST → 1 job w DB, 3× ten sam `job_id`.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_idempotency.py -q`

  - **Notes (2026-10-28):** `fone/api_jobs.py`: opcjonalny nagłówek `Idempotency-Key` (trim, 1–255 znaków; pusty/zbyt długi → 422 `validation`); nieznana sesja nadal 404 przed rozwiązaniem załączników. `fone/jobs.py`: `JobManager.submit(..., idempotency_key=...)` — najpierw zwalnia klucze starsze niż TTL (`FONE_IDEMPOTENCY_TTL`, domyślnie 86400 s), potem szuka istniejącego joba; ten sam `session_id` + `message` + rozwiązane `attachments` → zwrot istniejącego joba (także terminalnego), inny zestaw → `IdempotencyConflictError` → 422. Replay omija sprawdzenie `max_queued_per_session`, więc nie zużywa slotu kolejki. `fone/store.py`: `get_by_idempotency_key()`, `release_expired_idempotency_keys()` (UPDATE na `created_at < cutoff`); klucz jest globalny (częściowy indeks UNIQUE z v2, NULL dozwolone wielokrotnie). `fone/main.py`: czyszczenie wygasłych kluczy przy starcie. Testy: 12 (`tests/test_idempotency.py`) — 3× POST → 1 wiersz i ten sam `job_id`, replay po zakończeniu, replay przy pełnej kolejce, konflikt treści/sesji/załączników, wygaśnięcie klucza i zwolnienie wiersza, brak klucza → osobne joby, idempotencja `release_expired...`, trwałość klucza po reopen DB, walidacja nagłówka, OpenAPI. Suite: 271 passed + 1 deselected (2 przebiegi). Ograniczenia: sprzątanie wygasłych kluczy jest leniwe (przy żądaniu z kluczem + start), przestrzeń kluczy jest globalna, wyścig dwóch procesów może ujawnić się jako 500 zamiast 422/replay.

- [x] **Task:** Recovery przy starcie

  - **Description:** Lifespan startup: `UPDATE jobs SET status='interrupted' WHERE status IN ('queued','running')`; odbudowa rejestru z `sessions` (stan `evicted`, bez startu procesów — lazy); log liczby odzyskanych wpisów; metryka `fone_recovered_jobs_total`.

  - **Files:** `fone/main.py`, `fone/sessions.py`, `fone/store.py`, `fone/jobs.py`, `fone/worker.py`, `fone/ratelimit.py`, `tests/test_recovery.py`

  - **Dependencies:** Task „Podpięcie jobów do store”

  - **Acceptance Criteria:**
    - Restart z 2 wiszącymi jobami → oba `interrupted`, serwis przyjmuje nowe żądania < 5 s.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_recovery.py -q`

  - **Notes (2026-10-28):** `fone/store.py`: `SQLiteSessionStore` implementuje `SessionStore` (`save/get/list/delete`) na tabeli `sessions`; `recover()` ustawia wszystkim zapisanym sesjom stan `EVICTED` i zwraca ich liczbę (nieznany stan z DB również traktowany jako `EVICTED`). `delete()` usuwa sesję, a `ON DELETE CASCADE` usuwa powiązane joby i eventy. `fone/sessions.py`: dokumentacja rejestru zaktualizowana pod produkcyjny store. `fone/main.py`: `SQLiteStore` → `SQLiteSessionStore` → `SessionRegistry(store=...)`; w lifespan po migracji `session_store.recover()` (log liczby sesji) i `job_store.interrupt_active()` (log + licznik `_recovery_counters["jobs"]`), zanim wystartuje bridge/manager. `fone/jobs.py` + `fone/worker.py`: `SessionWorker.run_prompt(..., on_ready=...)` i `JobManager._remember_session_path()` zapisują `session_path` zaraz po starcie workera (przed długą turą), więc recovery ma ścieżkę do wznowienia także po zabiciu w trakcie joba. `fone/ratelimit.py`: `build_metrics_router(..., extra_metrics=...)`; `fone/main.py` dokłada `fone_recovered_jobs_total` (counter, suma w ramach procesu). Testy: 5 (`tests/test_recovery.py`) — roundtrip/recover store'u sesji, kaskada delete→jobs/events, restart z 2 wiszącymi jobami (oba `interrupted`, sesje `evicted` z `session_path`, 0 procesów `one` przed pierwszym żądaniem, nowe żądanie < 5 s), replay `Idempotency-Key` po restarcie bez duplikatu, metryka w `/metrics`. Smoke `fone.main`: 2 sesje `running` + 2 joby `running` w DB → start 0.047 s, oba joby `interrupted`, sesje `evicted` z `session_path`, `fone_recovered_jobs_total 2`, schemat `[1,2,3]`, WAL, 17 ścieżek OpenAPI. Suite: 276 passed + 1 deselected (2 przebiegi). Ograniczenia: recovery nie odtwarza procesów (świadomie lazy), oznacza `EVICTED` także sesje wcześniej `IDLE`, metryka resetuje się per proces/start, a usunięcie sesji kasuje też historię jobów (kaskada).

### Phase 5: Hardening i limity

**Objective:** Bezpieczne wystawienie do sieci: capy, timeouty, nagłówki, redakcja sekretów.

**Prerequisites:** Phase 4.

**Expected outcome:** Skan podstawowy (nagłówki, CORS, auth, limity) przechodzi; sekret w prompcie nie ląduje w logach w jawnej postaci (redakcja wzorców).

**Estimated effort:** 1–2 dni.

**Confidence:** High.

**Status:** ✅ Done (2026-10-29) — ✅ Macierz timeoutów + abort (`TimeoutConfig`, wallclock 1800 s, best-effort abort, cleanup futures; `test_timeouts.py` 6). ✅ Capy zasobów i kolejki (`LimitsConfig`, cap bajtów UTF-8, capy sesji/kolejki/semaphore/transkryptu; `test_caps.py` 8). ✅ HTTP hardening (`HttpConfig`, body limit, CORS allow-lista, trusted hosts, nagłówki bezpieczeństwa, bind `127.0.0.1`; `test_http_hardening.py` 7). ✅ Redakcja sekretów (`fone/redact.py`, redakcja logów RPC/500/jobów/restartów; `test_redact.py` 8). Suite: 305 passed + 1 deselected (2 przebiegi). Dalej: Phase 6 (obserwowalność).

- [x] **Task:** Macierz timeoutów + abort

  - **Description:** `command_timeout` (bariera, default 120 s), `accept_timeout` (10 s), `job_wallclock_max` (np. 30 min → abort + `timeout`), `idle_timeout` (15 min). Każdy timeout: wysłanie `abort` do workera, rozliczenie joba, zwolnienie locka. Wszystko z env.

  - **Files:** `fone/config.py`, `fone/worker.py`, `tests/test_timeouts.py`

  - **Dependencies:** Phase 4

  - **Acceptance Criteria:**
    - Zawieszony `one` (fake-proces milczy) → job `timeout` w ≤ `command_timeout + 5 s`, worker przyjmuje kolejny job.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_timeouts.py -q`

  - **Notes (2026-10-29):** `fone/config.py`: helpery env (`env_str/env_int/env_float/env_bool/env_list`) + `TimeoutConfig.from_env()` — `FONE_COMMAND_TIMEOUT` (fallback z `config.json`), `FONE_ACCEPT_TIMEOUT`, `FONE_TEXT_FETCH_TIMEOUT`, `FONE_JOB_WALLCLOCK_MAX` (domyślnie 1800 s, `0` wyłącza), `FONE_IDLE_TIMEOUT`, `FONE_EVICTOR_INTERVAL`; wartości ujemne przycinane do zera, błędne wracają do defaultów (Faza 7 zmieniła to na fail-fast `ConfigError`). `fone/main.py`: `TIMEOUTS` liczone raz przy starcie i przekazane do `RpcBridgeManager` (`accept_timeout`, `text_fetch_timeout`), `JobManager` (pełna macierz + `evictor_interval`) i legacy `wait_timeout`; lokalne `_env_int/_env_float` zastąpione helperami z `config.py`. `fone/rpc_bridge.py`: `send_abort_nowait()` — abort w tle przez `_bg_tasks` (bez czekania na odpowiedź, nigdy nie rzuca); accept-timeout i barrier-timeout wysyłają abort; `run_prompt()` łapie `CancelledError` (wallclock), wysyła abort i w `finally` sprząta `_pending`/`_prompt_waiters` (także `:barrier` i `:text`), więc anulowanie nie zostawia osieroconych futures. `fone/worker.py`: `SessionWorker.abort_nowait()` (best-effort, bez locka). `fone/jobs.py`: `job_wallclock_max` + `JobWallclockExceeded(TimeoutError)`; `_run_prompt_with_wallclock()` używa `asyncio.wait` (nie `wait_for`), żeby odróżnić wallclock od timeoutów protokołu, anuluje task (zwalnia lock workera), wysyła abort i kończy job jako `timeout` z czytelnym komunikatem; `0` wyłącza limit. Testy: 6 (`tests/test_timeouts.py`) — macierz env, wartości błędne/ujemne, accept-timeout + abort + cleanup, barrier-timeout → job `timeout` i kolejny job `succeeded`, wallclock → abort + kolejny job, `job_wallclock_max=0`. Suite: 282 passed + 1 deselected (2 przebiegi). Ograniczenia: abort jest best-effort (proces może go zignorować), a timeouty nie zabijają procesu `one` — nadzór nad crashami pozostaje w `SessionWorker`.

- [x] **Task:** Capy zasobów i kolejki

  - **Description:** `max_sessions` (409), per-sesja `max_queued` (np. 10 → 409), globalny `max_running_jobs`, `max_message_bytes` (32 KB), `max_transcript_bytes` (5 MB). Odpowiedzi błędów z kodami maszynowymi. Wszystko konfigurowalne z env.

  - **Files:** `fone/config.py`, `fone/api_jobs.py`, `fone/sessions.py`, `fone/models.py`, `fone/jobs.py`, `fone/main.py`, `tests/test_caps.py`

  - **Dependencies:** Phase 4

  - **Acceptance Criteria:**
    - Każdy cap ma test: przekroczenie → przewidywalny kod (nie 500).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_caps.py -q`

  - **Notes (2026-10-29):** `fone/config.py`: `LimitsConfig.from_env()` — `FONE_MAX_SESSIONS` (min 1), `FONE_MAX_QUEUED_PER_SESSION` (min 0), `FONE_MAX_RUNNING_JOBS` (min 1), `FONE_MAX_MESSAGE_BYTES` (min 1), `FONE_MAX_TRANSCRIPT_BYTES` (min 0); błędne wartości wracają do defaultów, wartości poniżej minimum są przycinane (Faza 7 zmieniła to na fail-fast `ConfigError`). `fone/models.py`: `MAX_PROMPT_MESSAGE_BYTES` + `validate_message_bytes()` — `max_length` Pydantic liczy znaki, więc walidator dopina limit bajtów UTF-8; użyty w `PromptRequest`, `PromptRequestStream`, `SessionControlRequest` i `PromptJobRequest` (422 `validation` z handlera błędów). `fone/main.py`: `LIMITS` przekazane do `SessionRegistry`, `SQLiteJobStore` i `JobManager`; usunięte lokalne parsowanie env. `fone/jobs.py`: defensywne przycięcie `max_queued_per_session >= 0` i `max_running_jobs >= 1` (semaphore nie może mieć zera miejsc). Testy: 8 (`tests/test_caps.py`) — env/defaulty, przycinanie (od Fazy 7: odrzucenie), cap bajtów (dokładny limit przechodzi, wielobajtowa treść odrzucona), 422 z kodem maszynowym, cap sesji, `max_queued_per_session=0`, clamp `max_running_jobs=0`, truncacja transkryptu. Suite: 290 passed + 1 deselected (2 przebiegi). Ograniczenia: `MAX_PROMPT_MESSAGE_BYTES` jest ustawiany przy starcie z `AppConfig` (zmiana env wymaga restartu), cap dotyczy wyłącznie tekstu promptu (załączniki mają osobny limit), a cap transkryptu liczy bajty JSON i po przekroczeniu zapisuje tylko licznik.

- [x] **Task:** HTTP hardening (CORS, nagłówki, proxy)

  - **Description:** CORS z allow-listy env (default: brak `*` na mutujących), `X-Content-Type-Options`, `Referrer-Policy`, limit rozmiaru body na poziomie serwera, `trusted_hosts`/`proxy_headers` do ustawienia za reverse proxy, bind default `127.0.0.1` (publiczny nasłuch tylko świadomie przez env).

  - **Files:** `fone/main.py`, `fone/config.py`, `fone/http_hardening.py`, `tests/test_http_hardening.py`

  - **Dependencies:** Phase 3

  - **Acceptance Criteria:**
    - Odpowiedzi niosą nagłówki bezpieczeństwa; `Host` spoza allow-listy → `400` gdy skonfigurowano.

  - **Verification:**
    - `curl -sI localhost:8080/health | grep -i x-content-type-options`

  - **Notes (2026-10-29):** `fone/config.py`: `HttpConfig.from_env()` — `FONE_HOST` (default `127.0.0.1`), `FONE_PORT` (1–65535), `FONE_CORS_ORIGINS` (CSV; pusta = brak CORS), `FONE_TRUSTED_HOSTS` (CSV; pusta = brak walidacji), `FONE_PROXY_HEADERS`, `FONE_FORWARDED_ALLOW_IPS`, `FONE_MAX_BODY_BYTES` (default 64 MB). `fone/http_hardening.py`: `BodySizeLimitMiddleware` — szybka ścieżka po `Content-Length` (413 bez czytania body) i licznik w `receive` dla chunked; `install_http_hardening()` dokłada CORS z allow-listy, `TrustedHostMiddleware` i nagłówki `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` (także na odpowiedziach 401/413/429). `fone/main.py`: hardening instalowany po auth (nagłówki obejmują 401/429, preflight CORS przed auth), a `uvicorn.run()` bierze host/port/proxy z `HttpConfig` zamiast twardego `0.0.0.0:8080`. Testy: 7 (`tests/test_http_hardening.py`) — env/defaulty, odrzucenie błędnego portu/body (Faza 7), nagłówki na 200 i 413, dokładny rozmiar body, allow-lista CORS vs obcy origin, brak CORS domyślnie, trusted hosts 200/400. Smoke `fone.main` z `FONE_CORS_ORIGINS`: nagłówki obecne, preflight 200 dla dozwolonego originu. Suite: 297 passed + 1 deselected (2 przebiegi). Ograniczenia: limit body opiera się na `Content-Length` albo zliczaniu `receive` (żądanie bez jednego i drugiego może przejść do aplikacji), trusted hosts/CORS są domyślnie wyłączone, HSTS nie jest ustawiany (TLS terminowany przed aplikacją).

- [x] **Task:** Redakcja sekretów w logach i wynikach

  - **Description:** Helper `redact(text)`: klucze API w nagłówkach (nigdy nie logować), wzorce (`sk-…`, `Bearer …`, `api[_-]?key`), treść komend `login` (nigdy `apiKey` do logu/DB). Testy jednostkowe na próbkach; audyt `grep` po `apiKey|api_key|Authorization` w ścieżkach logowania.

  - **Files:** `fone/redact.py` (nowy), `fone/rpc_bridge.py`, `fone/errors.py`, `fone/jobs.py`, `fone/worker.py`, `fone/main.py`, `tests/test_redact.py`

  - **Dependencies:** Phase 3

  - **Acceptance Criteria:**
    - Żaden test nie przepuszcza jawnego sekreta do logu (caplog assert); `grep -rn "apiKey" fone/ --include=*.py` pokazuje tylko ścieżki z redakcją.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_redact.py -q`

  - **Notes (2026-10-29):** `fone/redact.py`: `REDACTED`, `redact()` (wzorce `api[_-]?key`/`apikey`/`token`/`secret`/`password` w formie `klucz=wartość` i JSON, `Bearer …`, `Basic …`, `Authorization: …`, `sk-…`), `redact_payload()` (rekurencyjnie słowniki/listy; dla `type=login|auth` ukrywa całe `message`/`prompt`, bo może zawierać sam klucz bez etykiety) i `redact_rpc_line()` (JSON-line z fallbackiem tekstowym) oraz `redact_exception()` (traceback z redakcją). Zastosowanie: `fone/rpc_bridge.py` — linia startowa, nieparsowalne linie, `prompt_error`, stderr, wysyłane komendy/prompt/bariera, błędy zapisu abortu, błędy listenera eventów; `fone/errors.py` — handler 500 loguje zredagowany traceback; `fone/jobs.py` — nieoczekiwany błąd joba; `fone/worker.py` — nieudany restart; `fone/main.py` — błąd abortu w legacy. Testy: 8 (`tests/test_redact.py`) — warianty kluczy/nagłówków, `sk-…` bez etykiety, rekurencja i login, linia RPC + błędny JSON, `redact_exception`, caplog dla `send_command(login)`, promptu i handlera 500. Audyt `grep -rn "apiKey|api_key|Authorization" fone/ --include=*.py` pokazuje wyłącznie `redact.py`, `auth.py` (nazwy funkcji/stałych) i `http_hardening.py` (nagłówek CORS). Suite: 305 passed + 1 deselected (2 przebiegi). Ograniczenia: redakcja jest best-effort (nie rozpozna dowolnego wysokentropijnego sekretu bez znanego prefiksu/etykiety), treść promptów i wyników w DB pozostaje bez zmian (to dane użytkownika — redakcja dotyczy logów), a nagłówki auth nie są logowane w ogóle.

### Phase 6: Obserwowalność

**Objective:** Stan serwisu widoczny bez wchodzenia do kontenera: logi, readiness, metryki.

**Prerequisites:** Phase 4 (stany muszą istnieć, żeby je mierzyć).

**Expected outcome:** Dashboard-able `/metrics`, alert-able `/ready`, debug-able logi JSON z korelacją.

**Estimated effort:** 1–2 dni.

**Confidence:** High.

**Status:** ✅ Done (2026-10-29) — ✅ Logi strukturalne JSON (`fone/logging_conf.py`: JSON na stdout, `request_id`/`session_id`/`job_id`, access-log, redakcja; `test_logging.py` 8). ✅ `/ready` + liveness `/health` (`SQLiteStore.ping()`, flaga procesu, best-effort `model_reachable`; `test_ready.py` 7). ✅ Metryki Prometheus (`fone/metrics.py`: HTTP/joby/RPC/restarty/recovery + gauge kolejek/sesji; `test_metrics.py` 4). Suite: 324 passed + 1 deselected. Dalej: Phase 7 (env + Docker).

- [x] **Task:** Logi strukturalne JSON

  - **Description:** Konfiguracja logowania: JSON na stdout (`ts, level, logger, msg, request_id?, session_id?, job_id?`), poziomy z env, access-log z `request_id`. `request_id` middleware (przyjmij `X-Request-ID` albo generuj). Sekrety przez `redact`.

  - **Files:** `fone/logging_conf.py` (nowy), `fone/main.py`, `fone/jobs.py`, `tests/test_logging.py`

  - **Dependencies:** Task „Redakcja sekretów”

  - **Acceptance Criteria:**
    - Każda linia logu to poprawny JSON; pełny cykl promptu da się przefiltrować po `job_id` (test caplog/parsowanie).

  - **Verification:**
    - `venv/bin/python -m fone.main & sleep 3; curl -s localhost:8080/health >/dev/null; kill %1` + sprawdzenie formatu linii

  - **Notes (2026-10-29):** `fone/logging_conf.py`: `JsonFormatter` (`ts` ISO-8601 UTC, `level`, `logger`, `msg`, opcjonalne `request_id`/`session_id`/`job_id`, `exc_info`/`stack_info`; całość przez `redact`), `TextFormatter` dla `FONE_LOG_FORMAT=text`, `RequestIdFilter` (contextvars + `extra=` ma pierwszeństwo), `configure_logging()` (idempotentny handler na root loggerze; poziom `FONE_LOG_LEVEL` > `config.json` > `INFO`), `log_context()` oraz `RequestContextMiddleware` — czysty ASGI: waliduje/przyjmuje `X-Request-ID` (regex, max 128; inaczej UUID), ustawia `request.state.request_id` i contextvar, dokłada nagłówek do odpowiedzi i loguje access-log `METODA ŚCIEŻKA STATUS CZAS` z `request_id` (pełny cykl, także SSE). `fone/main.py`: `configure_logging(level=LOG_LEVEL)` zamiast `basicConfig`, `install_request_id()` jako najbardziej zewnętrzna warstwa (po hardenigu), `uvicorn.run(..., log_config=None, access_log=False)` — JSON handler obejmuje też `uvicorn.error`, a access-log nie dubluje się. `fone/jobs.py`: `_run_job()` owija wykonanie w `log_context(session_id, job_id)` + logi `job started`/`job finished status=...`, więc cały cykl promptu (także logi workera/bridge'a) jest filtrowalny po `job_id`. Testy: 8 (`tests/test_logging.py`) — poprawny JSON i pola, redakcja msg/tracebacku w JSON i text, priorytet `extra`, idempotencja/przełączanie formattera, `X-Request-ID` (przyjęty/UUID/404), access-log z request_id, pełny cykl joba z filtrowaniem po `job_id` i `session_id`. Smoke `python -m fone.main`: wszystkie linie to JSON, `/health` 200 z `x-request-id`, access-log `fone.access` z `request_id`. Suite: 313 passed + 1 deselected. Ograniczenia: access-log mierzy pełny czas odpowiedzi, ale nie loguje query stringa ani rozmiaru body; `X-Request-ID` nie trafia na odpowiedź 500 generowaną przez `ServerErrorMiddleware` (middleware aplikacji jest wewnątrz niego), a przy uruchomieniu przez zewnętrzny `uvicorn` trzeba pamiętać o `--no-access-log`, żeby nie dublować wpisów.

- [x] **Task:** `/ready` (readiness) + rozbudowa `/health`

  - **Description:** `/health` (liveness, bez auth): `{status, version}`. `/ready` (z auth): `{ready, checks: {db, process_pool, model_reachable?}}` — `model_reachable` best-effort (`get_state` na workerze-widmo lub flaga po ostatnim sukcesie), nigdy nie blokuje > 2 s. Degradacja bez modelu: `ready=false` z powodem, ale API administracyjne działa.

  - **Files:** `fone/main.py`, `fone/models.py`, `fone/store.py`, `fone/jobs.py`, `tests/test_ready.py`

  - **Dependencies:** Phase 4

  - **Acceptance Criteria:**
    - Uszkodzona DB (niezapisywalny plik) → `/ready` 503 z `checks.db=false`.
    - Brak modelu → `/health` 200, `/ready` 503 z powodem.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_ready.py -q`

  - **Notes (2026-10-29):** `fone/models.py`: `HealthResponse` uproszczony do liveness `{status, version}` (bez `one_available`), nowy `ReadyResponse` (`ready`, `checks`, `reasons`, `version`). `fone/main.py`: `/health` zawsze 200, gdy proces HTTP odpowiada; `/ready` (poza `PUBLIC_PATHS`, więc z auth) sprawdza: `db` — `store.ping()` w `asyncio.to_thread` z twardym limitem 2 s, `process_pool` — flaga `_running` mostu `one`, `model_reachable` — tylko gdy `JobManager.model_health()` ma dowód (sukces/porażka upstream); brak dowodów = check pominięty, a nie fałszywy alarm. `ready=false` → 503 z listą `reasons`; `/health` pozostaje 200. `fone/store.py`: `ping()` bierze `BEGIN IMMEDIATE` i robi `ROLLBACK` — wykrywa bazę read-only/uszkodzoną bez zmiany danych. `fone/jobs.py`: `model_health()` + `_record_model_outcome()` — sukces/`awaiting_input` ustawia ostatni sukces, `failed` z `upstream_error` ustawia porażkę; porażka nowsza od sukcesu → `reachable=false`, brak dowodów → `None`. Testy: 7 (`tests/test_ready.py`) — liveness/HEAD, ready 200, DB 503 + reason + health 200, model 503 + health 200, auth 401/200, `SQLiteStore.ping()` na sprawnej bazie, śledzenie wyniku modelu. Smoke: `/health` 200 `{"status":"ok","version":"1.0.0"}`, `/ready` 200 `{"ready":true,"checks":{"db":true,"process_pool":true},...}`. Suite: 320 passed + 1 deselected. Ograniczenia: `model_reachable` to flaga z ostatniego joba (bez aktywnego `get_state`), więc po starcie jest pominięta; check `process_pool` patrzy na legacy most `one`, nie na poszczególne workery sesji; przy zajętej bazie `ping()` może czekać do 2 s (potem 503), a wątek SQLite dokończy się w tle.

- [x] **Task:** Metryki Prometheus

  - **Description:** `GET /metrics` (auth jak ustalono w Fazie 3): `http_requests_total{route,code}`, `http_request_duration_seconds`, `fone_jobs_total{status}`, `fone_job_duration_seconds`, `fone_queue_depth{session}`, `fone_sessions{state}`, `fone_rpc_responses_total{command,success}`, `fone_rpc_unparseable_total`, `fone_worker_restarts_total`, `fone_recovered_jobs_total`. Liczniki inkrementowane w istniejących ścieżkach (bez nowych wątków).

  - **Files:** `fone/metrics.py` (nowy), `fone/logging_conf.py`, `fone/jobs.py`, `fone/rpc_bridge.py`, `fone/worker.py`, `fone/sessions.py`, `fone/main.py`, `tests/test_metrics.py`

  - **Dependencies:** Phase 4

  - **Acceptance Criteria:**
    - Po 1 udanym jobie `fone_jobs_total{status="succeeded"} == 1`; scrape Prometheus nie zwraca błędu (test parsowania ekspozycji).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_metrics.py -q`

  - **Notes (2026-10-29):** `fone/metrics.py`: samodzielny, thread-safe rejestr `Counter`/`Gauge`/`Histogram` + `MetricsRegistry` renderujący format Prometheusa (HELP/TYPE, kumulatywne kubełki, `_sum`/`_count`, escapowanie etykiet). Globalne metryki: `http_requests_total{route,code}`, `http_request_duration_seconds` (histogram), `fone_jobs_total{status}`, `fone_job_duration_seconds` (histogram), `fone_rpc_responses_total{command,success}`, `fone_rpc_unparseable_total`, `fone_worker_restarts_total`. `fone/logging_conf.py`: `RequestContextMiddleware` inkrementuje HTTP counter/histogram po zakończeniu odpowiedzi (route z `scope["route"].path`, fallback ścieżka). `fone/jobs.py`: w `finally` joba `fone_jobs_total` + `fone_job_duration_seconds`; `queue_depths()` dla gauge. `fone/sessions.py`: `state_counts()` dla `fone_sessions`. `fone/rpc_bridge.py`: licznik odpowiedzi RPC (command/success) i nieparsowalnych linii. `fone/worker.py`: licznik udanych restartów. `fone/main.py`: `_dynamic_metrics()` dokłada `fone_queue_depth{session}` i `fone_sessions{state}` przy scrape (błąd DB nie wywraca `/metrics`), `_extra_metrics()` łączy je z recovery i rejestrem; `/metrics` nadal z auth/localhost. Testy: 4 (`tests/test_metrics.py`) — render counter/gauge/histogram + parser ekspozycji, RPC response/unparseable, po 1 jobie `fone_jobs_total{status="succeeded"}` rośnie o 1 i scrape się parsuje (HTTP/RPC/job/recovery), restart workera inkrementuje licznik. Smoke: `/metrics` zawiera wszystkie HELP/TYPE, histogram HTTP z kubełkami, `http_requests_total{code="200",route="/health"}`. Suite: 324 passed + 1 deselected. Ograniczenia: metryki są per-proces (brak agregacji wielu workerów uvicorna), etykieta `route` dla nieznanych ścieżek używa surowej ścieżki (potencjalna cardinality), a `http_requests_total` nie zawiera bieżącego scrape'u `/metrics` (zapis po wygenerowaniu body).

### Phase 7: Konfiguracja z env + Docker

**Objective:** `docker compose up` daje działający, skonfigurowany serwis z trwałością.

**Prerequisites:** Phase 5 i 6 (co konfigurować i jak sprawdzać health).

**Expected outcome:** Obraz buduje się reprodukowalnie, dane żyją na volume, restart kontenera nie gubi sesji/jobów, HEALTHCHECK działa.

**Estimated effort:** 2 dni.

**Confidence:** High.

**Status:** ✅ Done (2026-10-30) — ✅ `fone/config.py` (env > config.json > defaults, fail-fast). ✅ Dockerfile (multi-stage, non-root, pin `one-agent`). ✅ compose + wolumen + `.env.example`. ✅ `AGENTS.md` i dokumentacja operatorska (`docs/DEPLOY.md`, `docs/RUNBOOK.md`). Suite: 348 passed + 1 deselected.

- [x] **Task:** `fone/config.py` — env > config.json > defaults

  - **Description:** Scentralizować wszystkie stałe (porty, timeouty, limity, retencja, CORS, ścieżki, klucze) w jednym module z typowaniem i walidacją przy starcie (fail-fast z czytelnym komunikatem). `config.json` jako fallback/defaults. Udokumentować każdą zmienną w docstringu (bazą dokumentacji obrazu).

  - **Files:** `fone/config.py`, `fone/main.py`, `fone/models.py`, `fone/auth.py`, `fone/logging_conf.py`, `config.json`, `tests/test_config.py`, `tests/test_timeouts.py`, `tests/test_caps.py`, `tests/test_http_hardening.py`

  - **Dependencies:** Phase 5

  - **Acceptance Criteria:**
    - Nieustawiona/invalid zmienna → start przerywany z jedną czytelną linią (nie tracebackiem z głębi).
    - `config.json` bez zmian nadal działa jak dziś.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_config.py -q`

  - **Notes (2026-10-30):** `fone/config.py`: `ConfigError`, ścisłe helpery `env_str/env_int/env_float/env_bool/env_list` (pusty env = brak wartości) oraz `_resolve()` realizujący kolejność env > `config.json` > default z walidacją typu, zakresu (`minimum`/`maximum`), skończoności liczb i listy `choices`. `load_config_file()` waliduje JSON i typ najwyższego poziomu; `FONE_CONFIG` pozwala wskazać inny plik. `AppConfig` (frozen dataclass) grupuje: `data_dir`, `config_path`, `log_level`, `log_format`, `max_concurrent_tasks`, `timeouts`, `limits`, `http`, `idempotency_ttl`, `event_flush_interval`, `rate_limit_*`; `TimeoutConfig`/`LimitsConfig`/`HttpConfig` zachowują dotychczasowe API `from_env()` i przyjmują `defaults` z sekcji pliku. `config.json` rozszerzony o `log_format`, `idempotency_ttl`, `job_event_flush_interval` oraz sekcje `timeouts`, `limits`, `http`, `rate_limit`; stary plik z `max_concurrent_tasks`/`command_timeout`/`log_level` działa bez zmian. Docstring modułu dokumentuje każdą zmienną `FONE_*` (baza dla obrazu). `fone/main.py`: jedno `AppConfig.load()` w `try/except ConfigError` → `SystemExit("Configuration error: ...")` (jedna linia, bez tracebacku); wszystkie stałe i limiter biorą wartości z `CONFIG`; `uvicorn.run()` używa `CONFIG.http`. `fone/models.py`: usunięty odczyt env przy imporcie; `set_max_message_bytes()` ustawia limit z `AppConfig` po wczytaniu pliku, `validate_message_bytes()` czyta aktualną wartość. `fone/auth.py`: `load_api_keys` i `ENV_API_KEYS` przeniesione do `config.py` (re-export zachowany). `fone/logging_conf.py`: `configure_logging()` odrzuca nieznany poziom/format przez `ConfigError` zamiast cichego `INFO`/JSON. Testy: 14 (`tests/test_config.py`) — defaults bez pliku, legacy `config.json`, env > plik, sekcje, `FONE_CONFIG`, błędny JSON/typ, błędy env i pliku z nazwą źródła, bool/lista, `choices` logowania, `configure_logging`, data-dir jako plik, pusty env, CSV kluczy, subprocess fail-fast (1 linia, bez tracebacku). Zaktualizowane testy Fazy 5 (`test_timeouts.py`, `test_caps.py`, `test_http_hardening.py`) oczekują teraz `ConfigError` zamiast clampowania/fallbacku. Suite: 348 passed + 1 deselected. Ograniczenia: nieznane klucze `config.json` i nieznane zmienne env są ignorowane (kompatybilność w przód), `FONE_API_KEYS` jest nadal czytane per żądanie (rotacja bez restartu), a zmiana konfiguracji wymaga restartu procesu.

- [x] **Task:** Dockerfile (multi-stage, non-root, pin one-agent)

  - **Description:** Stage build (deps) + runtime (slim python:3.12, non-root `appuser`, tylko runtime-deps), `pip install one-agent==<pin>`, kopiowanie `fone/`, `EXPOSE` + `HEALTHCHECK --interval=15s CMD wget/curl /health`, `ENTRYPOINT` z migracją DB przy starcie. `.dockerignore` (venv, `__pycache__`, `app.log`).

  - **Files:** `Dockerfile`, `.dockerignore`

  - **Dependencies:** Task „config.py”

  - **Acceptance Criteria:**
    - Build bez cache przechodzi; `docker run` jako non-root (UID ≠ 0 w `docker exec whoami`); obraz startuje bez mountów (tryb efemeryczny) i odpowiada na `/health`.

  - **Verification:**
    - `docker build -t fone:test . && docker run -d --name fone-smoke -p 18080:8080 fone:test && sleep 5 && curl -sf localhost:18080/health && docker rm -f fone-smoke`

  - **Notes (2026-10-30):** `Dockerfile`: dwa stage'e — `builder` (`python:3.12-slim`, venv `/opt/venv`, pin `fastapi==0.141.1`, `starlette==1.7.0`, `uvicorn==0.54.0`, `pydantic==2.13.5`, `python-multipart==0.0.32`, `one-agent==0.1.85`) i `runtime` (ten sam slim, `PYTHONUNBUFFERED`, `FONE_DATA_DIR=/data`, `FONE_HOST=0.0.0.0`, `FONE_PORT=8080`, venv z buildera, `appuser` UID/GID 10001, `/app` i `/data` własności appuser). `ARG ONE_AGENT_VERSION` jest powtórzony w stage'u (globalny ARG nie jest widoczny w `RUN`). `HEALTHCHECK` używa `urllib.request` (slim nie ma curl/wget), `ENTRYPOINT ["python", "-m", "fone.main"]` — migracje SQLite wykonuje lifespan przy starcie. `.dockerignore`: venv, `__pycache__`, `data/`, `app.log`, `.env*` (poza `.env.example`), tests/docs. Weryfikacja: `docker build` bez cache — OK; `one --version` w obrazie → `0.1.85`; Python 3.12.16; `whoami` → `appuser`, UID 10001; `docker run` bez mountów → `/health` 200, `docker inspect` → `health=healthy`; rozmiar obrazu 173 MB. Ograniczenia: obraz nie zawiera poświadczeń providera modelu (montowane/env przez operatora), pin `one-agent` wymaga testów integracyjnych przy podnoszeniu, a healthcheck testuje tylko liveness (`/health`), nie readiness (`/ready`). **Aktualizacja 2026-10-31:** pin podniesiony do `0.1.106`; kontrakt live (14 testów) i E2E fone + realny `one` 0.1.106 z lokalnym fake backendem zielone; szczegóły w `CHANGELOG.md` 1.0.1.

- [x] **Task:** compose + volumes + env-template

  - **Description:** `compose.yml`: serwis `fone` (build, `env_file: .env`, volume `fone-data:/data`, `restart: unless-stopped`, limity `cpus/mem`, `healthcheck`), przykładowy `.env.example` (wszystkie klucze z komentarzami, BEZ wartości sekretów), profil/dokumentacja reverse-proxy (TLS) jako komentarze. Dane: `/data/{fone.db, one-home, workspaces, uploads}`.

  - **Files:** `compose.yml`, `.env.example`

  - **Dependencies:** Task „Dockerfile”

  - **Acceptance Criteria:**
    - `docker compose up -d` → healthy w 30 s; restart kontenera → sesje/joby z DB widoczne (test ręczny wg runbooka).
    - `.env.example` nie zawiera sekretów (`grep -i "sk-\|password" .env.example` pusty).

  - **Verification:**
    - `docker compose -f compose.yml up -d --build && sleep 8 && curl -sf localhost:8080/health && docker compose down`

  - **Notes (2026-10-30):** `compose.yml`: serwis `fone` z build args (`ONE_AGENT_VERSION`), tagiem obrazu, opcjonalnym `env_file: .env` (`required: false`, więc `docker compose up` działa też bez pliku), wymuszonym w kontenerze `FONE_DATA_DIR=/data`/`FONE_HOST=0.0.0.0`/`FONE_PORT=8080`, publikacją tylko na loopback (`FONE_PUBLISH_ADDR=127.0.0.1`, port `FONE_PUBLISH_PORT=8080`), wolumenem `fone-data:/data`, `restart: unless-stopped`, `stop_grace_period: 30s`, healthcheckiem `/health`, limitami `cpus: 1.0`/`memory: 1g` i rezerwacją 0.25 CPU/256 MB. W komentarzach: opcjonalne `no-new-privileges`, przykład nginx z TLS i osobną lokalizacją SSE (`proxy_buffering off`), wymagane wtedy `FONE_PROXY_HEADERS`/`FONE_FORWARDED_ALLOW_IPS`/`FONE_TRUSTED_HOSTS`/`FONE_CORS_ORIGINS`/`FONE_API_KEYS` oraz ostrzeżenie przed publikacją 0.0.0.0 bez TLS/auth. `.env.example`: wszystkie zmienne `FONE_*` z `fone/config.py` w komentarzach, sekcje Compose/ścieżki/logowanie/auth/HTTP/timeouty/limity/retencja/rate-limit, bez wartości sekretów. Weryfikacja: `docker compose config` poprawny; `docker compose up -d --build` → kontener `healthy` w ~10 s; `POST /v1/sessions` utworzył sesję; `docker compose restart` → sesja nadal w DB (stan `evicted` po recovery), `/health` 200; `docker compose down -v`; `grep -inE "sk-|password" .env.example` pusty. Ograniczenia: jedna replika (SQLite + wolumen), `deploy.resources` wymaga Compose v2+, przykładowy reverse proxy jest zakomentowany (do wdrożenia przez operatora), a backup wolumenu nie jest automatyzowany (runbook).

- [x] **Task:** Poprawki AGENTS.md i dokumentacja operatorska (wykonuje agent implementujący)

  - **Description:** Zaktualizować `AGENTS.md` (ścieżki workspace, nie `/tmp/fone`; nowe endpointy; env; Docker; „nigdy nie loguj sekretów”), dopisać `docs/DEPLOY.md` (compose, TLS, backup volume, upgrade `one-agent`, rollback) i `docs/RUNBOOK.md` (awarie: wiszący job, crash-loop workera, pełny volume, rotacja klucza). Ten task planuje treść; pliki tworzy agent budujący.

  - **Files:** `AGENTS.md`, `docs/DEPLOY.md`, `docs/RUNBOOK.md`, `.env.example`, `compose.yml` (korekta komentarza SSE)

  - **Dependencies:** Task „compose”

  - **Acceptance Criteria:**
    - `AGENTS.md` nie zawiera `/tmp/fone`; runbook pokrywa 4 scenariusze z komendami kopiuj-wklej.

  - **Verification:**
    - `Recenzja: grep -n "tmp/fone" AGENTS.md pusty; docs/DEPLOY.md i docs/RUNBOOK.md istnieją.`

  - **Notes (2026-10-30):** `AGENTS.md` przepisany na aktualną architekturę: ścieżki repozytorium (bez `/tmp/fone`), pełna lista endpointów v1 + legacy, tabela env z `fone/config.py`, Docker/compose, testy, troubleshooting i zasady dla agentów (m.in. zakaz logowania sekretów, jedna replika, kolejność warstw HTTP). `docs/DEPLOY.md`: wymagania, quick start compose, precedence env > `config.json` > defaults, `.env` i poświadczenia providera modelu (inne niż `FONE_API_KEYS`), layout `/data`, TLS/nginx z osobną lokalizacją legacy SSE, backup offline i live (SQLite backup API + tar), restore, upgrade `one-agent` z pinem i testem E2E, upgrade/rollback fone, migracje forward-only, monitoring (`/health`, `/ready`, `/metrics`, alerty), checklista bezpieczeństwa i ograniczenia (m.in. workspace nie jest granicą OS, `/metrics` localhost za proxy). `docs/RUNBOOK.md`: 4 scenariusze z komendami kopiuj-wklej — wiszący job (diagnoza, abort, restart, weryfikacja), crash-loop workera (logi, metryki, uprawnienia, wersja `one`, rollback), pełny wolumen (df/du, bezpieczne porządki, checkpoint WAL, migracja na większy wolumen), rotacja klucza API (dwa klucze, recreate, weryfikacja 200/401, procedura wycieku) + dodatki restore/rollback/błąd konfiguracji i integralność DB. Skorygowano komentarz SSE w `compose.yml` (istnieje tylko legacy `/prompt/stream`; joby v1 są odpytywane przez polling) oraz dodano do `.env.example` placeholdery kluczy providera i `127.0.0.1,localhost` w przykładzie `FONE_TRUSTED_HOSTS` (inaczej HEALTHCHECK dostaje 400). Weryfikacja: `grep -n "tmp/fone" AGENTS.md` pusty; oba pliki istnieją; `docker compose config` poprawny; test TrustedHost: host publiczny 200, zły 400. Suite bez zmian: 348 passed + 1 deselected. Ograniczenia: dokumentacja opisuje jedną replikę (SQLite + wolumen), nie automatyzuje backupu ani nie zastępuje testów integracyjnych przy podnoszeniu `one-agent`.

### Phase 8: Testy i akceptacja

**Objective:** Dowód, że system działa i wraca po awariach — przed cutover.

**Prerequisites:** Phase 1–7.

**Expected outcome:** Zielona suitka unit + kontrakt, integracja na realnym modelu, chaos zaliczony, smoke na obrazie Docker.

**Estimated effort:** 2–3 dni.

**Confidence:** Medium (zależność od modelu lokalnego).

**Status:** ✅ Done (2026-10-31) — testy jednostkowe rdzenia, kontrakt protokołu, chaos i smoke Docker zakończone; integracja z realnym modelem oznaczona `integration` (lokalnie skip z powodu niedostępnego backendu llama.cpp, logika pokryta testami z fake `one`).

- [x] **Task:** Testy jednostkowe rdzenia (domknięcie pokrycia)

  - **Description:** Uzupełnić braki po Fazach 1–6: parser, bariera, lock workera, state-machine joba, redakcja, config. Cel: cała logika decyzyjna pod testem bez modelu (fake-proces).

  - **Files:** `tests/` (uzupełnienia), `fone/models.py` (walidacja kształtu ramki)

  - **Dependencies:** Phase 1–6

  - **Acceptance Criteria:**
    - `pytest tests/ -q -m "not integration"` zielone; brak testów wymagających sieci/modelu w domyślnym przebiegu.

  - **Verification:**
    - `venv/bin/python -m pytest tests/ -q -m "not integration"`

  - **Notes (2026-10-30):** Domknięto trzy realne braki. (1) `parse_rpc_line` odrzuca teraz poprawny JSON, który nie jest obiektem (lista, liczba, string, `null`, bool) przez `ValueError("RPC line must be a JSON object")` — wcześniej `raw.get` kończyło się `AttributeError` i mylącym logiem; test parametryzowany w `tests/test_protocol_models.py`. (2) Dodano round-trip `RpcCommand.to_json_line()` — pełny kształt komendy (`id`, `type`, `message`, `attachments` + pola opcjonalne jako `null`) jest pinowany testem. (3) Dodano T7 w `tests/test_worker_control.py`: dwa równoległe `SessionWorker.run_prompt` są serializowane przez `_lock` (wrapper na `bridge.run_prompt` mierzy `max_active == 1`), oba kończą `completed`. Zakres pokrycia: parser 28 testów, bariera 6, lock workera 7 (w tym T7), state-machine joba (`test_api_jobs`, `test_idempotency`, `test_job_persistence`, `test_timeouts`: abort queued/running, 409 na terminalnym, `awaiting_input`, `interrupted`, `timeout`), redakcja 8, config 14. Weryfikacja: `pytest tests/ -q -m "not integration"` → 355 passed, 1 deselected; `compileall` OK. Ograniczenie: brak pomiaru coverage (w venv nie ma `pytest-cov`/`coverage`) — „domknięcie” oparte na mapowaniu wymagań na testy, nie na procencie linii.

- [x] **Task:** Testy integracyjne z realnym `one` (llama.cpp)

  - **Description:** Scenariusze oznaczone `@pytest.mark.integration` (skip bez modelu): sesja → prompt → polling → tekst; steer w trakcie; abort; eviction → resume z historią; upload → prompt z attachment; `pending-questions` read-only. Używać taniego, deterministycznego promptu („odpowiedz jednym słowem: ok”).

  - **Files:** `tests/test_integration_one.py` (nowy), `tests/integration_support.py` (nowy), `tests/test_integration_evict_resume.py` (refaktor na helper)

  - **Dependencies:** Phase 2–4

  - **Acceptance Criteria:**
    - Cały plik zielony na hoście z modelem; na hoście bez modelu — wszystkie skip (nie fail).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_integration_one.py -q -m integration`

  - **Notes (2026-10-31):** Dodano 6 scenariuszy API v1 na realnym `one`: prompt → polling → tekst/transkrypt, steer w trakcie, abort, eviction → resume historii, upload PNG → prompt z attachment, `pending-questions`/`messages` bez spawnu procesu. Wspólny `tests/integration_support.py` sprawdza `one`, `models.json` i osiągalność backendu llama.cpp; przy braku któregokolwiek — skip całego modułu (autouse fixture). `test_integration_evict_resume.py` korzysta z tego samego helpera. Weryfikacja lokalna: `pytest tests/test_integration_one.py -q -m integration` → 6 skipped w ~2,4 s; `test_integration_evict_resume.py` → 1 skipped. **Ograniczenie:** backend `192.168.200.19:8089` był nieosiągalny, więc ścieżka z realnym modelem nie została wykonana na tym hoście; testy są gotowe do uruchomienia u operatora z modelem (nie są dowodem jakości modelu).

- [x] **Task:** Testy kontraktowe protokołu (pin wersji)

  - **Description:** Odtworzenie fixture'ów Fazy 1 przeciw zainstalowanej wersji `one-agent` (wersja z `one --version` == pin z Dockerfile); niezgodność kształtów → FAIL z komunikatem „protokół dryfował — zobacz ADR-001”. Uruchamiane też w CI obrazu.

  - **Files:** `tests/test_rpc_contract.py` (nowy)

  - **Dependencies:** Task „Fixture'y protokołu”

  - **Acceptance Criteria:**
    - Zmiana kształtu ramki w nowej wersji `one-agent` jest wykrywana przed wdrożeniem.

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_rpc_contract.py -q`

  - **Notes (2026-10-30):** Dodano `tests/test_rpc_contract.py` (14 testów, 1 skip lokalnie). Część offline (zawsze): wszystkie ramki z `tests/fixtures/rpc/{happy,tool,error}.jsonl` parsują się do właściwych modeli (`SessionEvent` / `PromptErrorEvent`); pokrycie wymaganych typów eventów (`agent_start/end`, `message_start/end/update`, `thinking_delta`, `tool_call_start/end`, `turn_start/end`, `prompt_error`); `turn_end` niesie `ok`/`aborted`/`reason`/`message`/`requestId`; `tool_call_start` i `tool_call_end` mają wspólny `toolCallId` i nazwę narzędzia; `prompt_error` ma `requestId` i `error`; komendy z `*_cmds.jsonl` walidują się jako `RpcCommand` z round-tripem JSON i pokrywają `prompt`/`wait_for_idle`/`get_last_assistant_text`. Pin: Dockerfile `ARG ONE_AGENT_VERSION` musi być semver i być identyczny z defaultem w `compose.yml` oraz komentarzem w `.env.example`. Część live: gdy `one --version` == pin, uruchamia `one --mode rpc` z izolowanym `ONE_CODING_AGENT_DIR` i odtwarza `get_state`, `get_messages`, `get_pending_questions` (bez modelu), sprawdzając `RpcResponse.command/success/data` oraz `sessionId`/`model`/`messages`/`questions`; przy braku `one` lub innym lokalnym `one` (tu 0.1.122 vs pin 0.1.85) test jest skip, bo live replay ma sens tylko w obrazie z pinem. Każda niezgodność kształtu kończy się asercją z komunikatem „protokół dryfował — zobacz ADR-001”. Weryfikacja: `pytest tests/test_rpc_contract.py -q` → 13 passed, 1 skipped; z shimem `one --version` = 0.1.85 → 14 passed (live test faktycznie wykonany). **Aktualizacja 2026-10-31:** pin 0.1.106; live test obejmuje dodatkowo `get_state.preset` i `list_presets` → 14 passed.

- [x] **Task:** Testy chaos (kill/crash/restart)

  - **Description:** (a) `kill -9 one` w trakcie joba → `interrupted` + restart workera; (b) kill API w trakcie joba → po restarcie `interrupted` + częściowy transkrypt; (c) zapełniony volume (symulacja read-only DATA_DIR) → `/ready` 503, brak utraty DB; (d) 3× szybki restart → brak dubli jobów (idempotencja recovery).

  - **Files:** `tests/test_chaos.py` (nowy)

  - **Dependencies:** Phase 4–6

  - **Acceptance Criteria:**
    - Każdy scenariusz kończy się serwisem przyjmującym nowe joby (asercja końcowa: nowy prompt → `succeeded`).

  - **Verification:**
    - `venv/bin/python -m pytest tests/test_chaos.py -q`

  - **Notes (2026-10-31):** Dodano `tests/test_chaos.py` (4 testy, każdy z końcową asercją nowy prompt → `succeeded`). (a) `kill -9` procesu workera w trakcie zawieszonego joba (`fake_one --hang`) → status `interrupted`, `error.code=interrupted`, zachowany częściowy transkrypt (`events_count>0`), worker restartuje (nowy PID, `total_restarts>=1`), a po zwolnieniu hanga nowy prompt kończy się `succeeded`. (b) nagły restart API: pierwszy klient zamyka się bez `interrupt_active` (job zostaje `running`), nowy proces wykonuje startup recovery → `interrupted` + niepusty transkrypt (jawnie `include_transcript=true`), nowy prompt `succeeded`. (c) symulacja pełnego/read-only wolumenu: checkpoint WAL + usunięcie `-wal`/`-shm`, `chmod 0444` na DB i `0555` na katalogu → `SQLiteStore.ping()` rzuca `attempt to write a readonly database`, `/ready` zwraca 503 z `checks.db=false`; po przywróceniu uprawnień `PRAGMA integrity_check=ok`, stary job czytelny, nowy prompt `succeeded`. (d) ten sam `Idempotency-Key` po 3 szybkich restartach nadal wskazuje jeden job (klucz jest kolumną `jobs.idempotency_key`, nie osobną tabelą), brak dubli, nowy klucz tworzy drugi job i kończy `succeeded`. Weryfikacja: `pytest tests/test_chaos.py -q` → 4 passed, powtórzone 3× bez flake. Ograniczenie: (b) symuluje kill przez brak recovery w starym procesie (TestClient shutdown), a nie SIGKILL całego procesu uvicorna — zachowanie DB/startupu jest to samo; (c) `ping()` w WAL potrafi przejść przy samym `chmod` pliku DB, dlatego test czyści WAL i odbiera zapis również katalogowi.

- [x] **Task:** Smoke obrazu Docker + mini-obciążenie

  - **Description:** Na zbudowanym obrazie: health/ready, create session → prompt (fake-łagodny lub krótki z modelem, jeśli dostępny w sieci compose) → polling; potem sekwencyjnie 20 jobów na 4 sesjach (stabilność poolu, brak wycieku procesów: `ps` przed/po równe).

  - **Files:** `scripts/docker_smoke.sh` (nowy), `scripts/smoke_one` (nowy wrapper fake `one`)

  - **Dependencies:** Phase 7

  - **Acceptance Criteria:**
    - Skrypt kończy się `SMOKE OK`; liczba procesów `one` po teście == przed testem.

  - **Verification:**
    - `bash scripts/docker_smoke.sh`

  - **Notes (2026-10-31):** Dodano `scripts/docker_smoke.sh` + `scripts/smoke_one`. Obraz nie zawiera testów ani poświadczeń modelu, dlatego smoke montuje `tests/fake_one.py`, `tests/fixtures/rpc` i wrapper jako `/smoke/one`; wrapper ignoruje `--mode rpc`, przekazuje `--session` i przez `os.execv` uruchamia `fake_one.py` (dzięki temu proces jest identyfikowalny w `/proc/*/cmdline`, bez procesu-wrappera). Skrypt: buduje `fone:smoke`, startuje kontener jako UID/GID użytkownika hosta (wolumen `/data` bez problemów uprawnień), publikuje losowy port na `127.0.0.1`, ustawia `FONE_API_KEYS` (Bearer), `FONE_RATE_LIMIT_PROMPTS=1000`, `PATH=/smoke:...`; czeka na `/health` i `/ready` (z auth — `/ready` nie jest publiczne), tworzy 4 sesje, robi po 1 jobie rozgrzewki (status `succeeded`, `result_text=ok`, `events_count>0`, niepusty transkrypt przez `include_transcript=true`), mierzy procesy fake `one` (bez `ps` — python:3.12-slim go nie ma; skan `/proc/*/cmdline`), puszcza 20 jobów round-robin i porównuje liczbę procesów. Wynik: `/health` 200, `/ready` 200, 4× warmup `succeeded`, 20/20 jobów `succeeded`, procesy przed=5 i po=5 (4 workery sesji + 1 legacy bridge), końcowy `/ready` 200, `SMOKE OK`. Weryfikacja: `bash scripts/docker_smoke.sh` → `SMOKE OK` (build z cache ~kilka s). Ograniczenie: to smoke infrastruktury (pula, API, polling, brak wycieku), a nie test jakości modelu — model zastąpiony deterministycznym fake `one`.

### Phase 9: Cutover i Go/No-Go

**Objective:** Bezpieczne przełączenie na produkcję z drogą powrotu.

**Prerequisites:** Phase 8 zielona.

**Expected outcome:** Decyzja Go/No-Go na faktach + rollback w < 10 min.

**Estimated effort:** 0.5–1 dnia.

**Confidence:** High.

**Status:** ✅ Done (2026-10-31) — decyzja **GO** na podstawie dowodów lokalnych. Legacy zamrożone (`deprecated` w OpenAPI), `CHANGELOG.md` gotowy, kontrakt/chaos/smoke/backup/rollback potwierdzone. Faktyczny deploy, tag produkcyjny i canary pozostają po stronie operatora wg sekcji „Rollout & Rollback”.

- [x] **Task:** Zamrożenie legacy i wpis zmian

  - **Description:** Ostateczna decyzja `/prompt/stream` (replay vs 410) + `deprecated` w OpenAPI dla całego legacy; wpis CHANGELOG (jak go brak — `CHANGELOG.md` TBD) z breaking changes (kształt `events` w shimie, nowe kody błędów, wymagany auth).

  - **Files:** `fone/main.py`, `CHANGELOG.md` (nowy), `tests/test_openapi_legacy.py` (nowy), `TODO.md` (ADR-008)

  - **Dependencies:** Phase 8

  - **Acceptance Criteria:**
    - OpenAPI (`/openapi.json`) nie zawiera nieudokumentowanych tras; legacy oznaczone.

  - **Verification:**
    - `curl -s localhost:8080/openapi.json | venv/bin/python -c "import json,sys; d=json.load(sys.stdin); print([p for p in d['paths']])"`

  - **Notes (2026-10-31):** Decyzja dla `/prompt/stream`: **buforowany replay SSE** (nie `410`), ponieważ zachowuje kształt odpowiedzi dla starych klientów, a streaming na żywo nie jest potrzebny; decyzja zapisana w ADR-008. `POST /prompt`, `POST /prompt/stream`, `POST /abort` i `GET /status` mają teraz w OpenAPI `deprecated: true` oraz tag `legacy`; `/prompt` miał to już wcześniej. `GET /health` zmieniono z `api_route(GET, HEAD)` na `GET` + osobny `HEAD` z `include_in_schema=False` — usunięto duplikat `operationId` (`health_health_get`) i ostrzeżenie FastAPI. Dodano `tests/test_openapi_legacy.py` (4 testy): każda trasa `APIRoute` z `include_in_schema` jest w schemacie, legacy ma `deprecated` + tag, `/v1/*` nie jest deprecated, wszystkie `operationId` są unikalne. `CHANGELOG.md` (1.0.0) opisuje Added/Changed/Deprecated/Fixed, w tym breaking changes: wymagany Bearer auth poza `/health`, nowy kształt `events` w legacy shimie, jednolity envelope błędów z kodami oraz brak live streamingu w `/prompt/stream`. Weryfikacja: `pytest tests/test_openapi_legacy.py -q` → 4 passed; pełny OpenAPI ma 18 ścieżek, 4 legacy oznaczone, `operationId` unikalne; `HEAD /health` nadal 200. Ograniczenie: usunięcie legacy zaplanowano dopiero na 2.0, więc kod pozostaje w serii 1.x.

- [x] **Task:** Checklista Go/No-Go + rollback

  - **Description:** Dopisać do `TODO.md` (sekcja poniżej) wyniki: kontrakt zielony, chaos zaliczony, smoke OK, backup volume zrobiony, tag obrazu zapisany. Rollback = poprzedni tag + restore volume z backupu (komendy w runbooku). Bez tego — No-Go.

  - **Files:** `TODO.md` (ta sekcja), `docs/RUNBOOK.md` (procedura)

  - **Dependencies:** Phase 8

  - **Acceptance Criteria:**
    - Wszystkie Project Acceptance Criteria (poniżej) odhaczone z dowodami (linki do logów/wyciągów).

  - **Verification:**
    - `Recenzja checklisty Go/No-Go w TODO.md.`

  - **Notes (2026-10-31):** **Werdykt: GO (lokalnie).** Dowody: (1) kontrakt `pytest tests/test_rpc_contract.py -q` → 13 passed, 1 skipped; z shimem `one --version=0.1.85` → 14 passed (live `get_state`/`get_messages`/`get_pending_questions`). (2) chaos `pytest tests/test_chaos.py -q` → 4 passed, powtórzone 3× bez flake. (3) smoke `bash scripts/docker_smoke.sh` → `SMOKE OK`, 4 sesje + 20 jobów `succeeded`, procesy fake `one` przed=5 i po=5, `fone_rpc_unparseable_total=0`, logi JSON z `job_id`/`session_id`, końcowy `/ready` 200. (4) realny restart kontenera w trakcie joba (fake `one`, `SMOKE_ONE_DELAY_MS=500`): po restarcie job `interrupted` z `error.code=interrupted` i częściowym transkryptem (1 event), nowy prompt `succeeded` z `result_text=ok`. (5) backup/restore/rollback na sucho: wolumen `fone-rollback-20744-data`, backup `tar czf` (1233 B), `down` + wipe + `tar xzf`, start poprzedniego tagu `fone:local` → healthy, sesja `rollback-drill` nadal widoczna (stan `evicted`). (6) `docker compose up` z `.env.example` (obraz `fone:smoke`) → `healthy` w 6 s, `/health` 200, `/ready` 200. (7) tag wydania: `fone:1.0.0-20261031`, image id `sha256:fc0a362a67b66a0d8dd53bf38f196d3ce8dd6743b64d140e3f2760bf7df06830`. Ograniczenia: testy `integration` z realnym modelem są lokalnie skip (backend llama.cpp nieosiągalny) — logika pokryta fake `one`; faktyczny deploy, tag produkcyjny i canary 1 dzień roboczy wykonuje operator wg „Rollout & Rollback”.

## Rollout & Rollback

1. Zbudować i otagować obraz (`fone:<data>`), przepchnąć testy Fazy 8 na tym tagu.
2. Backup volume danych (`docker run --rm -v fone-data:/data -v $(pwd):/b alpine tar czf /b/fone-data-<data>.tgz /data`).
3. Deploy compose nowym tagiem; odczekać `healthy`; sprawdzić `/ready` i 1 prompt E2E.
4. Canary: 1 klient na v1 przez 1 dzień roboczy; legacy `/prompt` działa równolegle.
5. **Rollback (< 10 min):** poprzedni tag w compose + `down/up`; w razie korupcji DB — restore volume z tgz + `up`. Procedura w `docs/RUNBOOK.md`.

## Observability

- Logi JSON na stdout (zbiera Docker); korelacja `request_id/session_id/job_id`; redakcja sekretów (Faza 5).
- `/health` (liveness, bez auth) → HEALTHCHECK Dockera i compose.
- `/ready` (auth) → readiness: DB zapisywalna, pool żyje, model osiągalny (best-effort, timeout 2 s).
- `/metrics` → Prometheus: żądania, joby wg statusu, czasy, głębokość kolejek, sesje wg stanu, ramki RPC (sukces/błąd/nieparsowalne), restarty workerów, recovery.
- Alerty sugerowane: `fone_worker_restarts_total` spike, `/ready` 503 > 2 min, `queue_depth` rosnąca 10 min, `job_duration_seconds` p99 > timeout.

## Security Considerations

- Bearer auth na wszystkim poza `/health`; klucze tylko z env/secret-store, rotacja procedurą z runbooka (dwa klucze w okresie przejściowym — rozszerzenie po v1, odnotować).
- Reverse proxy z TLS przed aplikacją; w aplikacji bind default `127.0.0.1`, nagłówki bezpieczeństwa, CORS allow-lista, `trusted_hosts`.
- Rate-limit na `POST prompts` i auth-adjacent; capy rozmiarów i kolejek (odporność na zalanie).
- Załączniki tylko przez upload z walidacją (brak dowolnych ścieżek od klienta); workspace per sesja jako jail dla plików agenta.
- Redakcja sekretów w logach/DB; komenda `login` protokołu nieużywana przez API w v1 (klucze modeli zarządza operator `one`, nie klienci API).
- Narzędzie `bash` agenta działa z uprawnieniami procesu `one` — udokumentować w `docs/DEPLOY.md` jako zaufanie do workspace'ów; rozważyć profil read-only `one` jako follow-up po v1.
- Obraz: non-root, pin `one-agent`, rebuild przy CVE w bazowym Pythonie.

## Risks & Mitigations

| Risk | Impact | Likelihood | Mitigation |
|------|--------|------------|------------|
| Dryf protokołu `one` (alpha 0.1.x) | Wysoki (cichy brak parsowania) | Średnie | Pin wersji + testy kontraktowe (Faza 8) + warstwa adapterska `rpc_proto.py` |
| Atrybucja eventów między sesjami | Wysoki (mieszanie transkryptów) | Niskie po ADR-002 | 1 proces/sesja + lock szeregujący |
| Agent pyta (`ask_user`) bez kanału odpowiedzi | Średni (wiszący job) | Średnie | Timeout → abort → stan `awaiting_input` z treścią pytania |
| Wyciek sekretu do logu/transkryptu | Wysoki | Średnie | `redact.py` + audyt grep + testy caplog |
| Crash-loop `one` (zły model/prowadnica) | Średni (sesja niedostępna) | Średnie | Backoff max 5, `/ready` degraded, metryka restartów, runbook |
| Pełny volume / korupcja SQLite | Wysoki | Niskie | WAL + limity transkryptu/retencji + backup przed deployem + `/ready` 503 |
| Przeciążenie (wiele ciężkich promptów) | Średni | Średnie | Capy sesji/kolejek/rate-limit + wallclock abort |
| `bash` agenta poza workspace | Wysoki | Niskie | cwd-jail + dokumentacja; profil read-only jako follow-up |
| TLS/ekspozycja sieciowa błędnie skonfigurowana | Wysoki | Niskie | Bind default localhost + runbook reverse-proxy + checklista Go/No-Go |

## Project Acceptance Criteria

- [x] `POST /v1/sessions/{id}/prompts → 202`, a `GET /v1/jobs/{id}` dochodzi do `succeeded` z tekstem równym ostatniemu tekstowi asystenta z transkryptu (dowód: `tests/test_api_jobs.py::test_submit_and_poll_happy` porównuje `result_text` z ostatnim `message_end` asystenta; `tests/test_integration_one.py::test_prompt_polling_returns_text` — integration, lokalnie skip).
- [x] 4 równoległe sesje nie mieszają transkryptów (dowód: `tests/test_multi_session.py` — 4 różne PID-y, każdy transkrypt ma wyłącznie `requestId` własnego joba).
- [x] Restart kontenera w trakcie joba → job `interrupted` z częściowym transkryptem; sesja wznawialna z historią (dowód: realny `docker restart` z fake `one` → `interrupted`, 1 event w transkrypcie, nowy prompt `succeeded`; `tests/test_chaos.py` (b) + `tests/test_recovery.py::test_restart_interrupts_hung_jobs_and_evicts_sessions`; resume historii: `tests/test_eviction_resume.py`).
- [x] Zero `Failed to parse RPC event` dla znanych kształtów przy pełnym przebiegu (dowód: smoke → `fone_rpc_unparseable_total=0`; `tests/test_reader_routing.py`, `tests/test_metrics.py`).
- [x] Auth: brak klucza → 401 na v1; `/health` → 200 bez klucza (dowód: `tests/test_api_jobs.py::test_jobs_require_auth`, `tests/test_auth.py`, smoke z `FONE_API_KEYS`).
- [x] Timeout zawieszonego `one` → job `timeout` + `abort` wysłany + worker gotowy (dowód: `tests/test_timeouts.py::test_barrier_timeout_marks_timeout_and_releases_worker` i `test_wallclock_timeout_sends_abort_and_releases_worker`).
- [x] `kill -9 one` w trakcie joba → serwis wraca i przyjmuje joby (dowód: `tests/test_chaos.py::test_kill_one_mid_job_interrupts_and_worker_recovers`; realny restart kontenera).
- [x] Powtórzony `POST` z `Idempotency-Key` nie dubluje joba (dowód: `tests/test_idempotency.py`, `tests/test_chaos.py::test_three_quick_restarts_do_not_duplicate_jobs`).
- [x] `/ready` i `/metrics` odpowiadają; linia logu to JSON z `job_id` (dowód: smoke — `/ready` 200, `/metrics` 200, log JSON z `job_id`/`session_id`).
- [x] `docker compose up` z czystego klona + `.env` z przykładu → healthy ≤ 30 s (dowód: compose z `--env-file .env.example` → `healthy` w 6 s; `/health` 200, `/ready` 200).
- [x] Backup + rollback przećwiczone na sucho (dowód: backup/restore wolumenu + start poprzedniego tagu `fone:local` → healthy, sesja `rollback-drill` nadal widoczna; szczegóły w notatce tasku Go/No-Go).

## Estimated Timeline

- Phase 0 (spec): 0.5 dnia — brak zależności, start natychmiast.
- Phase 1 (protokół): 2–3 dni po Fazie 0. Największa niepewność już zredukowana (źródło znane).
- Phase 2 (sesje/procesy): 3–4 dni po Fazie 1. Najtrudniejsza (flagi sesji CLI, crash-semantyka).
- Phase 3 (API v1 + auth): 3 dni po Fazie 2 (częściowo równolegle z końcówką Fazy 2 dla auth/modelu błędów).
- Phase 4 (SQLite/recovery): 2–3 dni po Fazie 3.
- Phase 5 (hardening): 1–2 dni (częściowo równolegle z Fazą 6).
- Phase 6 (obserwowalność): 1–2 dni.
- Phase 7 (Docker): 2 dni po Fazach 5–6.
- Phase 8 (testy): 2–3 dni po wszystkim (integracja czeka na model).
- Phase 9 (cutover): 0.5–1 dnia.
- **Razem: ~3–4 tygodnie dla 1 dewelopera** (bufor na dryf alpha `one` i walkę z modelem lokalnym). Kamienie: M1 „protokół zielony” (koniec F1), M2 „multi-sesja” (koniec F2), M3 „API v1” (koniec F4), M4 „obraz produkcyjny” (koniec F7), M5 „Go/No-Go” (koniec F9).
