# Baseline migracji FONE → monorepo ONE

Dokument porównawczy „przed”. Powstaje w Fazie 0 planu migracji (`TODO.md` w korzeniu
repo) i jest punktem odniesienia dla T060 (porównanie obrazów) oraz T040 (kontrakt RPC).
Żadna wartość sekretu (`FONE_API_KEYS`, klucze providera) nie jest tu zapisana.

Data zebrania: 2026-12-17.

## T001 — Repozytoria, wersje, piny

| Element | Wartość |
|---|---|
| Repo ONE (docelowe) | `/home/picon/workspace/one`, branch `main`, HEAD `0b84295510487db20b7663436540a7bc59e0e43f` |
| ONE `VERSION` (`one/config.py:13`) | `0.1.178` |
| Pakiet ONE | `one-agent`, wheel z `pyproject.toml` korzenia, `packages.find include = ["one*"]` |
| Repo FONE (źródłowe) | `/home/picon/workspace/fone`, branch `main`, HEAD `f37f005c2ba2f37357b5c026f7b04514e1b8aa0f`, 5 commitów, **bez remote** |
| FONEdirty tree | 1 plik nieśledzony: `summary.md` (ocena projektu, 2026-12-10) — nie będzie zaimportowany |
| Wersja FONE | `1.0.2` (`CHANGELOG.md`; raportowana przez `/health` jako `{"status":"ok","version":"1.0.2"}`) |
| Pin `ONE_AGENT_VERSION` — `Dockerfile` | `ARG ONE_AGENT_VERSION=0.1.162` (linia 8), instalacja `one-agent==${ONE_AGENT_VERSION}` (linia 29) |
| Pin `ONE_AGENT_VERSION` — `compose.yml` | `${ONE_AGENT_VERSION:-0.1.162}` (linia 8) |
| Pin w `.env.example` | skomentowany: `# ONE_AGENT_VERSION=0.1.162` |
| Obraz lokalny | `fone:local` = `sha256:ccd09180eb888610f3a400c7ac5d13f370c1617e1f9d0eac4fd76323c09cb028`, `User=appuser`, `Entrypoint=[python -m fone.main]` |
| Kontener działający | `fone` (image `fone:local`), `127.0.0.1:4096->8080`, stan `Up (healthy)` |
| `one` w `fone/venv` | importowalny z hosta przez `PYTHONPATH` repo ONE; `bs4` brak w tym venv — wersja raportowana przez `ONE_AGENT_VERSION` w image |

Rozbieżność, którą migracja ma usunąć: obraz FONE instaluje `one-agent==0.1.162` z PyPI,
podczas gdy kod ONE w tym samym commicie to `0.1.178`. Docelowo obraz buduje ONE
z lokalnego źródła tego samego commitu (T030, test wersji T032).

## T002 — Baseline testów FONE

Uruchomione w `/home/picon/workspace/fone` z `ONE_CODING_AGENT_DIR=$(mktemp -d)`:

```text
venv/bin/python -m pytest -q
377 passed, 2 skipped, 7 deselected, 1 warning in 19.92s
```

- `addopts = -m "not integration"` (`pytest.ini`) → 7 testów `integration` pominiętych.
- Ostrzeżenie: `StarletteDeprecationWarning: Using httpx with starlette.testclient is
  deprecated` (z `fastapi/testclient.py`) — znane, nie blokuje.
- Test kontraktowy `tests/test_rpc_contract.py` wymaga `one` w `PATH` równego pinowi
  z `Dockerfile`; przy braku zgodności komunikuje „protokół dryfował — zobacz ADR-001”.

Baseline FONE do porównania po imporcie (T023): **377 passed / 2 skipped / 7 deselected**.

## T003 — Baseline testów ONE

Uruchomione w `/home/picon/workspace/one` z `ONE_CODING_AGENT_DIR=$(mktemp -d)`:

```text
.venv/bin/python -m pytest -q
4260 passed, 2 skipped in 888.74s (0:14:48)
```

## T004 — Inwentarz endpointów HTTP FONE (baseline kontraktu publicznego)

Z `/openapi.json` działającego kontenera oraz `fone/main.py` + `fone/api_*.py`.
OpenAPI `info`: `One RPC Bridge` / `FastAPI proxy HTTP ↔ JSON-lines stdio for
one --mode rpc` / wersja `1.0.2`; 25 schematów. Zapis specyfikacji:
`/tmp/fone_openapi_baseline.json` (do diffu w T060).

> **Status po T063 (2026-12-18):** baseline jest w repo jako
> `docs/baseline/openapi-1.0.2.json` i jest pilnowany przez test
> `tests/test_openapi_baseline.py` (pełny rekurencyjny diff: brak usuniętych
> ścieżek, metod, kodów odpowiedzi i pól schematów; dodania i zmiany tylko w
> jawnej allow-listcie). Jedyna delta po migracji: addytywne pole `protocol` w
> `StatusResponse` (T043) oraz rozszerzony opis `GET /status` — obie
> udokumentowane w allow-listcie tego testu. Zmiana kontraktu wymagająca usunięcia
> lub zmiany pola musi najpierw trafić do allow-listy z numerem tasku i decyzją.
>
> **Re-freeze 1.0.3 (2026-12-20, issue #58):** baseline zamrożony ponownie jako
> `docs/baseline/openapi-1.0.3.json` (`BASELINE_VERSION` w tym samym teście).
> Diff względem `openapi-1.0.2.json` to wyłącznie pola wersji (`info.version`,
> defaulty `version` w `HealthResponse`/`ReadyResponse`, teraz single-source z
> `fone/__init__.py`) oraz delty z allow-listy: `protocol`/`ProtocolStatus` (T043)
> i opis `checks` w `ReadyResponse` (addytywny klucz `checks.dead_workers`).
> Kształt kontraktu, kody odpowiedzi i zestaw pól — identyczne. To pierwszy
> re-freeze: reguła „nazwa pliku = wersja w jego contents” pozostaje spełniona.

| Metoda | Ścieżka | Kody | Deprecated |
|---|---|---|---|
| GET | `/health` | 200 | nie |
| GET | `/ready` | 200, 503 | nie |
| GET | `/status` | 200 | **tak** |
| POST | `/prompt` | 200, 422 | **tak** |
| POST | `/prompt/stream` | 200, 422 | **tak** (SSE) |
| POST | `/abort` | 200, 422 | **tak** |
| POST | `/v1/sessions` | 201, 422 | nie |
| GET | `/v1/sessions` | 200 | nie |
| GET | `/v1/sessions/{session_id}` | 200, 422 | nie |
| DELETE | `/v1/sessions/{session_id}` | 204, 422 | nie |
| POST | `/v1/sessions/{session_id}/prompts` | 202, 422 | nie |
| POST | `/v1/sessions/{session_id}/steer` | 200, 422 | nie |
| POST | `/v1/sessions/{session_id}/follow-up` | 200, 422 | nie |
| POST | `/v1/sessions/{session_id}/abort` | 200, 422 | nie |
| GET | `/v1/sessions/{session_id}/messages` | 200, 422 | nie |
| GET | `/v1/sessions/{session_id}/pending-questions` | 200, 422 | nie |
| POST | `/v1/sessions/{session_id}/attachments` | 201, 422 | nie |
| GET | `/v1/jobs` | 200, 422 | nie |
| GET | `/v1/jobs/{job_id}` | 200, 422 | nie |
| POST | `/v1/jobs/{job_id}/abort` | 202, 422 | nie |

Endpointy nierejestrowane w OpenAPI: `GET /metrics` (Prometheus, dodawany poza
`openapi()`), `HEAD /health`, `/docs`, `/openapi.json`.
Uwierzytelnianie: Bearer (`FONE_API_KEYS`); `/health` dostępne bez klucza,
`/ready` i ścieżki `/v1/*` wymagają klucza (próg T042/T060 mierzy `/ready` 503/unauthorized).

Tabele SQLite (migracje 001–003): `sessions`, `jobs`, `job_events` (+ indeksy
`idx_jobs_session_created`, `idx_jobs_status`), warstwa idempotencji (002),
metadane transkryptu (003). Schemat **nie zmienia się** w fazie importu — warunkuje
rollback bez migracji wstecznej.

## T005 — Katalog komend RPC używanych przez FONE

Protokół: JSON-lines przez stdin/stdout procesu `one --mode rpc`; ramka odpowiedzi
`{"id","type":"response","command","success","data","error"}`; zdarzenia sesji
(bez `id`) są strumieniem niezależnym od korelacji.

### Komendy, które FONE rzeczywiście wysyła

| Komenda | Miejsce w kodzie FONE | Zastosowanie |
|---|---|---|
| `prompt` (`message`, `attachments`) | `fone/worker.py:545` (`_send_control`), `fone/worker.py:606` | uruchomienie tury, `steer`, `follow_up` |
| `wait_for_idle` | `fone/rpc_bridge.py` (bariera po `prompt`) | bariera końca tury, korelacja `id` |
| `get_last_assistant_text` | `fone/worker.py` (ścieżka wyniku joba) | treść odpowiedzi joba |
| `get_state` | `fone/worker.py:518`, `fone/worker.py:637` (`get_state`) | przechwycenie `sessionFile`/`sessionId`, ping liveness |
| `get_messages` | `fone/worker.py:607` | historia sesji, projekcja transkryptu |
| `get_pending_questions` | `fone/worker.py:620` | `GET /v1/sessions/{id}/pending-questions` |
| `steer` | `fone/worker.py` (`_send_control("steer", …)`) | `POST /v1/sessions/{id}/steer` |
| `follow_up` | `fone/worker.py` (`_send_control("follow_up", …)`) | `POST /v1/sessions/{id}/follow-up` |
| `abort` | `fone/worker.py:563`, `fone/rpc_bridge.py:687` | `POST /v1/jobs/{id}/abort`, `POST /v1/sessions/{id}/abort` |

FONE **nie używa** (stan na 2026-12-17): `answer_question`, `get_tool_approval` /
`set_tool_approval`, `new_session`, `switch_session`, `import_session`, `fork`,
`compact`, `bash`, `set_model`, `set_preset`, `get_tools`, `get_queue`, `get_tree`.
Konsekwencja: brak API do **odpowiedzi** na pytania agenta (luka funkcjonalna
z `fone/TODO.md` i oceny `summary.md`) — poza zakresem importu, do decyzji po migracji.

### Zdarzenia sesji, które FONE konsumuje

`turn_end`, `message_update` (z `agent_message_event.text_delta`), `queue_update`,
`agent_start`, `prompt_error {requestId,error}`, `session_state`/statusy narzędzi
oraz ramki `response`. Pełny katalog zdarzeń ONE: `one/modes/rpc_mode.py`.

### Komendy dostępne w ONE (do testów kontraktowych T040)

Z `one/modes/rpc_mode.py` (linia: dyspozycjoner `ctype`): `prompt` (204), `steer` (277),
`follow_up` (284), `abort` (291), `run_tree_page` (294), `cancel_run`/`cancel_run_subtree`
(296), `new_session` (303), `inspect_subagent_timeout` (307), `get_state` (314),
`list_presets` (349), `set_preset` (357), `set_model` (368), `cycle_model` (375),
`get_available_models` (378), `set_thinking_level` (381), `cycle_thinking_level` (384),
`set_temperature` (387), `set_sampling` (396), `set_steering_mode` (426),
`set_follow_up_mode` (429), `compact` (432), `set_auto_compaction` (435),
`set_auto_retry` (438), `abort_retry` (448), `bash` (450), `abort_bash` (453),
`get_session_stats` (456), `export_html` (458), `export_jsonl` (461),
`import_session` (464), `switch_session` (468), `fork` (472), `get_fork_messages` (476),
`get_last_assistant_text` (478), `set_session_name` (480), `get_tree` (483),
`get_branch` (485), `navigate` (487), `get_messages` (497), `get_context_usage` (499),
`wait_for_idle` (501), `reload_resources` (505), `get_queue` (508), `get_tools` (510),
`get_commands` (517), `get_extension_ui` (526), `request_extension_ui` (528),
`respond_extension_ui` (536), `clear_extension_ui` (544), `get_theme` (547),
`set_theme` (49), `get_settings` (552), `set_config_value` (554), `get_retry_settings`
(561), `get_tool_approval` (563), `set_tool_approval`/`set_agent_autonomy` (589),
`get_agent_autonomy` (606); fallback `Unknown command` (781).

**Brak handshake wersji protokołu**: `grep protocol_version|agent_version`
w `one/modes/rpc_mode.py` — zero wyników. `get_tools` (510) zwraca `capabilities`
narzędzi, nie protokołu. Dlatego ADR-M03: addytywny startowy check wersji workera
(T042) zamiast handshake; jawny handshake to T043 (Blocked).

> **Status po T043 (zrealizowane, addytywne):** ten akapit opisuje stan „przed”.
> ONE ma dziś komendę `get_protocol_info` (`PROTOCOL_VERSION = 1`,
> `minProtocolVersion`/`maxProtocolVersion`, `oneVersion`, `capabilities`), a FONE
> odpytuje ją best-effort przy starcie workera i raportuje wynik w logu,
> `/status.protocol` oraz `/metrics` (`fone_one_protocol_state`,
> `fone_protocol_handshake_total`), bez blokady workera. Brama `--version`
> (ADR-M03/T042) pozostała bez zmian i nadal decyduje o starcie. Szczegóły:
> `docs/RPC_USAGE.md` i `fone/protocol_handshake.py`.

## Wnioski do wykorzystania w późniejszych fazach

1. Pin PyPI (`0.1.162`) i `VERSION` repo (`0.1.178`) są rozjechane — T030/T032 to domykają.
2. Kontrakt HTTP ma zostać bit-compatybilny; baseline OpenAPI to `/tmp/fone_openapi_baseline.json`
   (T060 robi diff) — 20 operacji + `/metrics` poza OpenAPI.
3. FONE używa 9 typów komend RPC; testy kontraktowe T040 muszą objąć je wszystkie,
   plus awarię subprocessu i EOF.
4. `/ready` jest miejscem, w którym T042 zamelduje odmianę startu workera
   (`process_pool: false`) bez zmiany kształtu `/v1/*`.

---

## T060 — Porównanie obrazu monorepo z dotychczasowym obrazem (raport, 2026-12-18)

Środowisko: lokalny host (Linux Mint 22.3, Docker), **nie** produkcyjny staging — oba obrazy
uruchomione lokalnie jako ephemeralne kontenery z `FONE_API_KEYS=` (bez kluczy) i
własnym `FONE_DATA_DIR`. Porównanie powtarzalne: `python3 /tmp/cmp_fone.py <base> <tag>`
(normalizacja UUID/timestampów), `diff` raportów.

| Obraz | ID | `fone` | `one --version` w obrazie |
|---|---|---|---|
| stary (`fone:1.0.2-20261209`, z poprzedniego repo) | `ccd09180eb88` | 1.0.2 | `0.1.162` (pin PyPI) |
| nowy (`fone:local`, build z korzenia monorepo) | `97ea794488c3` | 1.0.2 | `0.1.178` (ten sam commit) |

### Kontrakt publiczny

| Element | Wynik |
|---|---|
| `/openapi.json` | **identyczny bajtowo** (25470 B, 18 ścieżek, 25 schematów, `cmp` bez różnic) |
| `/health`, `/ready`, `/status` (legacy) | identyczne kształty i kody |
| `POST /v1/sessions` → `POST …/prompts` (202 + polling `GET /v1/jobs/{id}`) | identyczne kody i pola |
| idempotency (replay tego samego klucza) | identyczne kody |
| `steer` / `follow_up` / `abort` / `messages` / `questions` / `workspaces` / `stats` | identyczne kody |
| załączniki (multipart) | identyczny kod |
| kody błędów: 404 (nieznana sesja/job), 405 (zła metoda), 422/201 (`{"title":123}`), 401 (brak klucza) | identyczne |
| legacy `/prompt`, `/prompt/stream` (SSE) | identyczna sekwencja eventów (`agent_start` → `message_start` → …) |

Różnice w `diff` raportu: tylko wartości UUID (`requestId`, `session_id`) i timestampy —
oczekiwane, nie są częścią kontraktu.

### Różnica świadoma (zaakceptowana)

`GET /metrics` nowego obrazu ma dwie dodatkowe metryki: `fone_build_info`
(wersja FONE + oczekiwana wersja `one`) i `fone_one_version_gate_state`
(stan bramy wersji, ADR-M03/T042). To format Prometheus, poza OpenAPI i poza
`/v1/*` — adytywna zmiana, nie zmienia żadnego publicznego responseu `/v1/*`.

### Współdzielony wolumen (T061, kopia lokalna)

Stary obraz utworzył dane w wolumenie (`fone.db`, `one-home/`, `workspaces/`), potem
uruchomiono na nim nowy obraz: `SQLite schema ready (version=3)`, `Recovered 3 session(s)
as evicted`, sesje i joby widoczne w API (`GET /v1/sessions`, `GET /v1/jobs`),
`/ready` 200. Brak migracji wstecznej i brak błędów schematu — potwierdza brak zmian
schematu w fazie importu.

### Rollback (T062/T063)

Na tym samym wolumenie uruchomiono ponownie **stary** obraz: `/ready` 200, joby i sesje
widoczne, `GET /v1/jobs/{id}` → 200, log bez tracebacku. Rollback obrazu bez migracji
bazy jest wykonalny (migracje są forward-only; przy nowszym schematu wymagany byłby
restore backupu — `RUNBOOK.md`, Dodatek A/B).

### Restart przy aktywnym jobie (T062)

`docker restart` kontenera monorepo podczas joba w stanie `running`: graceful shutdown
(`one stopping…`, `Application shutdown complete`), po starcie `Recovered 1 session(s) as
evicted` i `Marked 1 active job(s) as interrupted`; `GET /v1/jobs/{id}` →
`status=interrupted` z `error.code=interrupted` („Service restarted before job
completion"), zero tracebacków, `/ready` 200, kolejny job na tej samej (wznawionej)
sesji kończy się `succeeded`. Semantyka exactly-once **nie** jest deklarowana.

### Ograniczenia tego raportu

- Ćwiczenia wykonano lokalnie na ephemeralnych kontenerach i kopii wolumenu, nie na
  produkcyjnym stagingu i nie na produkcyjnej kopii danych (brak autoryzacji do
  środowiska produkcyjnego). Procedura i kolejność są w `DEPLOY.md` (sekcje 6–10) i
  `RUNBOOK.md` (Dodatki A/B); do zamknięcia T061/T062 na produkcyjnym stagingu
  pozostaje powtórzenie tych samych kroków na kopii `fone-data`.
- Obrazy porównano w konfiguracji bez kluczy API i bez providera modelu (fake `one`
  w smoke, fake provider w testach kontraktowych).
