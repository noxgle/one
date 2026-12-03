# TODO — Provider adapter: Strata

## Goal

Dodać do ONE natywny provider `strata` dla lokalnego serwera
[Strata](https://github.com/Niko1221/Strata) (`strata launch`), oparty na
istniejącym `LlamaCppAdapter`, z możliwością podania klucza API (`STRATA_API_KEY`,
`--api-key`, `/login strata`), ale działający także bez klucza (domyślny tryb
lokalny Strata).

## Context and evidence

- **Confirmed:** `one/providers/llama_cpp.py` — `LlamaCppAdapter` dziedziczy po
  `OpenAICompatibleAdapter`, włącza native tools, dodaje `chat_template_kwargs`
  (`enable_thinking`), liczy tokeny przez `/apply-template` + `/tokenize` i czyta
  okno kontekstu z `/props` → `/slots?model=` → `/v1/models`
  (`memory.effective.n_ctx` / `meta.n_ctx`).
- **Confirmed:** `one/providers/registry.py` — `supported_provider_names()` i
  `build_provider_registry()`; `LLAMA_CPP_BASE_URL` domyślnie
  `http://127.0.0.1:8080`.
- **Confirmed:** `one/core/auth_storage.py:14-28` — `PROVIDER_ENV_MAP`;
  `one/core/model_registry.py:97` — `NO_AUTH_PROVIDERS = {"llama.cpp", "ollama"}`
  oraz cztery miejsca zależne od tego zbioru (`_has_usable_auth`,
  `select_default`, `get_api_key_and_headers`, `requires_api_key`).
- **Confirmed:** `one/core/model_catalog.py:37` — `SUPPORTED_PROVIDERS`.
- **Confirmed:** `one/core/agent_session.py:3610,3617,3698` — logika
  `_enrich_model_context` jest twardo ograniczona do `{"llama.cpp", "ollama",
  "chatgpt"}`; `one/providers/openai_compatible.py:360` — `stream_options`
  tylko dla `{"openai", "azure-openai", "llama.cpp"}`.
- **Confirmed (Strata docs, dostęp 2026-12-03):** serwer udostępnia OpenAI Chat
  Completions `POST /v1/chat/completions`, `GET /v1/models`, `GET /props`,
  `GET /slots`, `GET /health`; domyślny adres `http://127.0.0.1:8080`; klucz API
  jest opcjonalny (bearer), a bez klucza serwer nadal odpowiada. Obsługuje
  `chat_template_kwargs.enable_thinking` oraz `reasoning_effort`
  `none|low|medium|high`. `/v1/models` zwraca `max_model_len`,
  `context_length`, `max_context_length`, `meta.n_ctx`.
  Źródła: `docs/DETAILS.md`, `docs/AI_REFERENCE.md`, `docs/TERMINAL_LAUNCH.md`
  (repo `Niko1221/Strata`, gałąź `main`).
- **Assumed:** Strata nie udostępnia `/apply-template` ani `/tokenize`
  (nie ma ich w dokumentacji API), więc dokładne liczenie tokenów trzeba wyłączyć.
- **Assumed:** identyfikator modelu to `strata` (przykład z dokumentacji) lub ID
  załadowanego modelu; użytkownik może wpisać dowolne ID (dynamic resolution).

## Scope

- **In scope:** nowy adapter `strata`, rejestracja providera, opcjonalny klucz
  API, flagi CLI, konfiguracja lokalnego providera w TUI, testy, dokumentacja,
  CHANGELOG, bump wersji, snapshoty TUI.
- **Out of scope:** zmiany w silniku Strata, zarządzanie procesem `strata launch`,
  Anthropic/Responses API Strata, mapowanie poziomów `reasoning_effort`
  (osobny, opcjonalny task), Windows-specific zachowanie.

## Git workflow

- **Branch:** `one/strata-provider-adapter`
- Utwórz nową gałąź od bieżącego `HEAD` przed pierwszą zmianą w źródłach.
- Nie implementuj bezpośrednio na `main`/`master`; nie commituj, nie pushuj i nie
  twórz PR bez wyraźnego polecenia.

## Architecture

Nowy `StrataAdapter(LlamaCppAdapter)` z `name = "strata"` ponownie używa całego
transportu HTTP/SSE, serializacji narzędzi i normalizacji odpowiedzi. Nadpisuje
tylko to, co różni się od llama.cpp:

- `count_request_tokens` → `None` (brak `/apply-template`/`/tokenize`; unika
  dwóch nieudanych POST-ów z timeoutem 5 s na każde żądanie),
- `get_context_window` → najpierw odziedziczony łańcuch `/props` → `/slots` →
  `/v1/models`, potem dodatkowe pola Strata (`max_model_len`,
  `context_length`, `max_context_length`),
- `with_base_url` → zwraca `StrataAdapter`.

Klucz API: nowy zbiór `OPTIONAL_AUTH_PROVIDERS = {"strata"}` w
`one/core/model_registry.py`. Provider jest dostępny bez klucza, ale gdy klucz
jest ustawiony (runtime/stored/env), jest wysyłany jako `Authorization: Bearer`.

### Decisions

- **ADR-001 — Opcjonalny klucz zamiast `NO_AUTH_PROVIDERS`:**
  - **Alternatywy:** (a) dodać `strata` do `NO_AUTH_PROVIDERS` — klucz nigdy nie
    byłby wysyłany; (b) wymagać klucza jak dla chmury — psułoby domyślny lokalny
    start Strata bez klucza.
  - **Rationale:** Strata działa lokalnie bez klucza, ale po włączeniu
    `--api-key`/`--access lan` wymaga bearera. Nowy zbiór modeluje to wprost.
  - **Trade-offs:** `get_provider_auth_status("strata").configured` będzie
    `True` także bez klucza; `requiresApiKey` = `False`.
- **ADR-002 — Dziedziczenie po `LlamaCppAdapter`:**
  - **Alternatywy:** osobny adapter na `OpenAICompatibleAdapter` (duplikacja
    logiki kontekstu i `chat_template_kwargs`).
  - **Rationale:** Strata jest pochodną llama.cpp; wspólny kod ogranicza
    rozbieżności.
  - **Trade-offs:** dziedziczone `count_request_tokens` trzeba jawnie wyłączyć.
- **ADR-003 — Bez mapowania `reasoning_effort`:** zostaje
  `supports_reasoning_effort=False` i `chat_template_kwargs.enable_thinking`
  (obsługiwane przez Strata). Mapowanie `minimal→low`, `xhigh→high` to
  opcjonalny S010.

## Implementation plan

### Phase 1 — Adapter i rejestracja
- **Objective:** `strata` jest rozpoznawany przez rejestr i potrafi rozmawiać z
  serwerem Strata.
- **Prerequisites:** brak.
- **Outcome:** `one/providers/strata.py`, wpis w rejestrze, model wbudowany.
- **Effort / confidence:** S / High

- [x] **S001 — Utwórz `StrataAdapter`**
  - **Description:** Nowy plik `one/providers/strata.py` z klasą
    `StrataAdapter(LlamaCppAdapter)`, `name = "strata"`, konstruktor
    `(base_url, *, supports_reasoning_effort=False, default_temperature=None)`
    wołający `super().__init__("strata", base_url, ...)`; `with_base_url`
    zwraca `StrataAdapter`; `count_request_tokens` zwraca `None`;
    `get_context_window` wywołuje `super()` i przy `None` czyta
    `max_model_len` / `context_length` / `max_context_length` z `/v1/models`
    (zachowując `meta.n_ctx`).
  - **Files:** `one/providers/strata.py`
  - **Dependencies:** None
  - **Acceptance criteria:**
    - `StrataAdapter("http://127.0.0.1:8080")` ma `name == "strata"`,
      `supports_native_tools is True`, jest instancją `LlamaCppAdapter`.
    - `_build_payload(..., thinking_level="off")` zawiera
      `chat_template_kwargs == {"enable_thinking": False}`.
    - `count_request_tokens(...)` zwraca `None` bez wykonywania HTTP.
  - **Verification (for implementer):**
    - `pytest -q tests/test_strata_adapter.py` (po S007)

- [x] **S002 — Zarejestruj providera i env**
  - **Description:** `one/providers/registry.py`: import `StrataAdapter`, dodaj
    `"strata"` do `supported_provider_names()`, `strata_base =
    os.getenv("STRATA_BASE_URL", "http://127.0.0.1:8080")`, wpis
    `"strata": StrataAdapter(strata_base)`. `one/core/auth_storage.py`: dodaj
    `"strata": "STRATA_API_KEY"` do `PROVIDER_ENV_MAP`.
  - **Files:** `one/providers/registry.py`, `one/core/auth_storage.py`
  - **Dependencies:** S001
  - **Acceptance criteria:**
    - `build_provider_registry()["strata"]` to `StrataAdapter`.
    - `AuthStorage.in_memory().env_var_for_provider("strata") == "STRATA_API_KEY"`.
    - `STRATA_BASE_URL` nadpisuje domyślny adres.
  - **Verification (for implementer):** `pytest -q tests/test_strata_adapter.py`

- [x] **S003 — Model wbudowany i katalog**
  - **Description:** `one/core/model_registry.py`: dodaj
    `ModelInfo("strata", "strata", reasoning=True, context_window=None,
    base_url=None, tool_parser=[{"type": "raw-function-call"}, {"type": "json"}])`
    do `BUILTIN_MODELS`. `one/core/model_catalog.py`: dodaj `"strata"` do
    `SUPPORTED_PROVIDERS`.
  - **Files:** `one/core/model_registry.py`, `one/core/model_catalog.py`
  - **Dependencies:** S002
  - **Acceptance criteria:**
    - `ModelRegistry.create(AuthStorage.in_memory(), <tmp>/models.json).find("strata", "strata")`
      zwraca model z `base_url is None`.
    - `"strata" in SUPPORTED_PROVIDERS`.
  - **Verification (for implementer):** `pytest -q tests/test_strata_adapter.py`

### Phase 2 — Opcjonalny klucz API i konfiguracja
- **Objective:** klucz jest używany, gdy ustawiony, a brak klucza nie blokuje
  lokalnego użycia.
- **Prerequisites:** S002.
- **Outcome:** `OPTIONAL_AUTH_PROVIDERS`, poprawne nagłówki, CLI/TUI.
- **Effort / confidence:** M / Medium

- [x] **S004 — Polityka opcjonalnego klucza**
  - **Description:** W `one/core/model_registry.py` dodaj
    `OPTIONAL_AUTH_PROVIDERS: set[str] = {"strata"}` i uwzględnij go w:
    `_has_usable_auth` (zwraca `True`), `select_default` (dynamic resolution jak
    dla `NO_AUTH_PROVIDERS`), `get_api_key_and_headers` (klucz jeśli jest, inaczej
    `{"ok": True, "apiKey": "", "headers": {}}`), `requires_api_key`
    (`False`).
  - **Files:** `one/core/model_registry.py`
  - **Dependencies:** S003
  - **Acceptance criteria:**
    - Bez klucza: `get_api_key_and_headers(strata_model)["ok"] is True` i
      `apiKey == ""`.
    - Z `STRATA_API_KEY=abc`: `apiKey == "abc"`.
    - `requires_api_key("strata") is False`; `get_available()` zawiera `strata`.
    - `llama.cpp`/`ollama` zachowują dotychczasowe zachowanie.
  - **Verification (for implementer):**
    `pytest -q tests/test_strata_adapter.py tests/test_auth_and_cli.py`

- [x] **S005 — Kontekst i usage w sesji**
  - **Description:** `one/core/agent_session.py`: dodaj `"strata"` do zbiorów w
    liniach ~3610 i ~3617 oraz do warunku `server_context_window` w ~3698.
    `one/providers/openai_compatible.py:360`: dodaj `"strata"` do zbioru
    `stream_options.include_usage`.
  - **Files:** `one/core/agent_session.py`, `one/providers/openai_compatible.py`
  - **Dependencies:** S004
  - **Acceptance criteria:**
    - `_enrich_model_context` dla `provider="strata"` woła
      `get_context_window` i ustawia `server_context_window`.
    - Strumień `strata` wysyła `stream_options={"include_usage": True}`.
  - **Verification (for implementer):**
    `pytest -q tests/test_strata_adapter.py tests/test_context_budget.py`

- [x] **S006 — CLI `--strata-url`**
  - **Description:** `one/cli/args.py`: pole `strata_url`, `add_argument("--strata-url")`,
    wpis w `_VALUE_FLAGS`, przekazanie do `ParsedArgs`. `one/cli/main.py`: po
    `--llama-cpp-url` ustaw `os.environ["STRATA_BASE_URL"] = parsed.strata_url`.
  - **Files:** `one/cli/args.py`, `one/cli/main.py`
  - **Dependencies:** S002
  - **Acceptance criteria:**
    - `one --strata-url http://host:8080 --provider strata --model strata`
      ustawia `STRATA_BASE_URL`.
    - `one run --strata-url ... <task>` poprawnie rozdziela flagę od zadania.
  - **Verification (for implementer):**
    `pytest -q tests/test_auth_and_cli.py tests/test_cli_args.py` (jeśli istnieje)

- [x] **S007 — Konfiguracja lokalnego providera (TUI/CLI)**
  - **Description:** `one/core/local_provider_setup.py`: dopuść `"strata"` w
    walidacji providera, w `_discover` (endpoint `/v1/models` jak llama.cpp) i w
    normalizacji URL (bez obcinania `/v1`). `one/modes/tui_mode.py`: dodaj
    przycisk „Configure Strata” (`model-picker-strata`) i obsługę w
    `on_button_pressed`/`_configure`. Jeśli UI ma pozostać bez zmian, udokumentuj
    to jako świadome ograniczenie i poprowadź konfigurację przez `/login strata`.
  - **Files:** `one/core/local_provider_setup.py`, `one/modes/tui_mode.py`
  - **Dependencies:** S004
  - **Acceptance criteria:**
    - `local_provider_operation(..., {"provider": "strata", ...})` nie zwraca
      „Choose ollama or llama.cpp”.
    - Zapis ustawia `defaultProvider=strata` i `models.json` z URL.
  - **Verification (for implementer):**
    `pytest -q tests/test_local_provider_setup.py tests/test_tui_local_provider_setup.py`

### Phase 3 — Testy, dokumentacja, wydanie
- **Objective:** pokrycie testami i spójna dokumentacja/wersja.
- **Prerequisites:** S001–S007.
- **Outcome:** testy, docs, CHANGELOG, bump, snapshoty.
- **Effort / confidence:** M / High

- [x] **S008 — Testy adaptera i integracji**
  - **Description:** Nowy `tests/test_strata_adapter.py` (wszystkie HTTP mockowane,
    bez sieci): domyślne pola, `with_base_url`, payload z native tools i
    `chat_template_kwargs`, `count_request_tokens is None`, `get_context_window`
    z `/props`, fallback `/slots`, fallback `/v1/models` (`meta.n_ctx`,
    `max_model_len`), rejestracja w `build_provider_registry`, opcjonalny klucz
    (bez klucza / z `STRATA_API_KEY`), `requires_api_key is False`. Rozszerz
    `tests/test_extra_providers.py` o `strata` w mapie env.
  - **Files:** `tests/test_strata_adapter.py`, `tests/test_extra_providers.py`
  - **Dependencies:** S001–S007
  - **Acceptance criteria:** nowe testy przechodzą; brak realnych połączeń
    sieciowych; `llama.cpp`/`ollama` bez regresji.
  - **Verification (for implementer):**
    `export ONE_CODING_AGENT_DIR="$(mktemp -d)"` a następnie
    `.venv/bin/python -m pytest -q tests/test_strata_adapter.py tests/test_extra_providers.py tests/test_auth_and_cli.py`

- [x] **S009 — Dokumentacja, CHANGELOG, wersja, snapshoty**
  - **Description:** Zaktualizuj
    `website/src/content/docs/reference/one-config-reference.md` (lista
    providerów, `NO_AUTH_PROVIDERS`, przykład `strata`),
    `website/src/content/docs/reference/environment.md` (`STRATA_BASE_URL`,
    `STRATA_API_KEY`), `website/src/content/docs/reference/cli.md`
    (`--strata-url`) — najlepiej przez
    `.venv/bin/python scripts/generate_docs_reference.py` z izolowanym stanem.
    Dodaj wpis `Unreleased` w `CHANGELOG.md`, podbij `one/config.py:VERSION`
    (zmiana user-visible) i regeneruj snapshoty TUI
    (`ONE_UPDATE_SNAPSHOTS=1 .venv/bin/python -m pytest -q tests/test_tui_snapshots.py`).
  - **Files:** `website/src/content/docs/reference/*.md`, `CHANGELOG.md`,
    `one/config.py`, `tests/snapshots/*` (generowane)
  - **Dependencies:** S008
  - **Acceptance criteria:** brak driftu generatora; CHANGELOG opisuje nowy
    provider; wersja podbita; snapshoty zrecenzowane.
  - **Verification (for implementer):**
    `.venv/bin/python scripts/generate_docs_reference.py` (bez diffu po
    commitcie), `git diff --check`

### Phase 4 — Weryfikacja końcowa
- **Objective:** pełna zielona bramka.
- **Prerequisites:** S001–S009.
- **Outcome:** potwierdzona zgodność z AGENTS.md.
- **Effort / confidence:** S / High

- [ ] **S010 (opcjonalny, NIE ZREALIZOWANY) — Mapowanie `reasoning_effort`**
  - **Description:** Rozważ `supports_reasoning_effort=True` dla Strata z mapą
    `minimal→low`, `xhigh→high` (Strata: `none|low|medium|high`). Wymaga
    rozszerzenia `_REASONING_EFFORT_BY_LEVEL` lub nadpisania w adapterze.
  - **Files:** `one/providers/strata.py`, `one/providers/openai_compatible.py`
  - **Dependencies:** S001
  - **Acceptance criteria:** `thinking_level="minimal"` daje
    `reasoning_effort="low"`; `off` nie wysyła pola.
  - **Verification (for implementer):** `pytest -q tests/test_strata_adapter.py`

- [x] **S011 — Pełna weryfikacja**
  - **Description:** Uruchom pełną bramkę z AGENTS.md w izolowanym stanie.
  - **Files:** —
  - **Dependencies:** S008, S009
  - **Acceptance criteria:** wszystkie kroki zielone.
  - **Verification (for implementer):**
    `export ONE_CODING_AGENT_DIR="$(mktemp -d)"`;
    `.venv/bin/python -m pytest -q`;
    `.venv/bin/ruff check .`;
    `git diff --check`

## Risks and mitigations

- **Risk:** `count_request_tokens` dziedziczone z llama.cpp wysyła nieistniejące
  endpointy i dodaje opóźnienie. **Mitigation:** S001 nadpisuje je na `None`.
- **Risk:** `OPTIONAL_AUTH_PROVIDERS` zmienia semantykę `configured` w
  `doctor`/TUI. **Mitigation:** S004 + testy w S008; `requiresApiKey=False` jest
  spójne z lokalnym użyciem.
- **Risk:** Strata może zwracać `usage` tylko przy `stream_options`.
  **Mitigation:** S005 dodaje `strata` do zbioru `include_usage`.
- **Risk:** brak `/apply-template` → estymator tokenów mniej dokładny.
  **Mitigation:** kalibracja z realnego `usage` (S005) i istniejąca kompaktacja.

## Open questions / blockers

- **Rozstrzygnięte (S007):** TUI ma osobny przycisk „Configure Strata”, który
  przekazuje istniejący ekran konfiguracji serwera lokalnego; `/login strata` i
  `--strata-url` działają dodatkowo. Wybór wbudowanego symbolu `strata/strata`
  otwiera ten ekran zamiast aktywować id, którego serwer nie serwuje.
- **Rozstrzygnięte (S003):** `strata` trafił do `SUPPORTED_PROVIDERS`, ale
  models.dev nie ma wpisu Strata, więc katalog nic nie dopasowuje — ścieżka
  katalogowa pozostaje nieszkodliwa i gotowa na przyszły wpis.
- **Otwarte (S010, celowo poza zakresem):** mapowanie `reasoning_effort`
  (`minimal→low`, `xhigh→high`). Strata przyjmuje `chat_template_kwargs`, a
  istniejące mapowanie poziomów nie rozróżnia `minimal`/`xhigh`; pozostawione
  jako osobna zmiana, aby nie mieszać semantyki myślenia z adapterem.

## Project acceptance criteria

- [x] `one --provider strata --model strata` łączy się z lokalnym serwerem Strata
      bez klucza i odpowiada. Zweryfikowane pełną bramką testów oraz żywym
      przebiegiem CLI z podstawionym serwerem (`/v1/chat/completions`, `/props`,
      `/v1/models`) — odpowiedź zwrócona, `EXIT=0`.
- [x] Po ustawieniu `STRATA_API_KEY` (lub `--api-key`) żądania zawierają
      `Authorization: Bearer <key>`. Zweryfikowane: przechwycony nagłówek
      `authorization: Bearer <key>`; bez klucza żądanie idzie bez `Authorization`.
- [x] Okno kontekstu jest odczytywane z serwera i widoczne w TUI. Zweryfikowane:
      `/props` → `131072`, fallback `/v1/models` (`max_model_len`), serwer
      nieosiągalny → `None` (wygrywa skonfigurowane `contextWindow`).
- [x] `pytest -q`, `ruff check .`, `git diff --check` zielone; dokumentacja i
      CHANGELOG zaktualizowane; wersja podbita (`0.1.158` → `0.1.159`),
      snapshoty TUI zregenerowane, `generate_docs_reference.py` bez dryfu,
      `npm run build` + `npm run check:links` (Node 22.23.4) zielone, indeks
      Pagefind zawiera „strata”.
