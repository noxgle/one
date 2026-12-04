# TODO — Models manager (nowe okno TUI) i API key przy dodawaniu modelu

> **STATUS: COMPLETED** — implemented on branch `one/models-manager`
> (v0.1.160). Full suite green: 3828 passed, 2 skipped; `ruff check .` and
> `git diff --check` clean. Docs build not run here (Node 20 present, Astro needs
> >=22.23.4).

## Goal

W TUI pojawia się nowe okno **Models**, otwierane z command center (Ctrl+P →
„Models”), w którym użytkownik może:

1. zobaczyć wszystkie znane modele (wbudowane i zapisane w `models.json`),
2. **dodać** nowy model (provider, model ID, opcjonalny URL serwera/endpointu,
   opcjonalne okno kontekstu, opcjonalny **API key**),
3. **edytować** istniejący wpis (nadpisać model wbudowany lub zmienić wpis
   `models.json`),
4. **usunąć** model (wpis `models.json` albo trwałe wyłączenie modelu
   wbudowanego).

Konfiguracja Ollama / llama.cpp / Strata zostaje **przeniesiona** z okna
„Select model” (Ctrl+K) do okna Models — picker zostaje wyłącznie wyborem modelu.
Klucz API jest przechowywany **per provider** w `auth.json` (nie w
`models.json`), zgodnie z obecnym `/login`; pole klucza jest częścią formularza
dodawania/edycji modelu.

Docelowo modele wbudowane mają zniknąć; ten plan wprowadza już mechanizm
trwałego wyłączania wpisów wbudowanych (tombstone), ale nie usuwa ich z kodu.

## Context and evidence

- **Confirmed:** `one/modes/tui_mode.py:1938-2133` — `_ModelPicker` (ModalScreen)
  z wyszukiwaniem, filtrem providera, listą `OptionList`, przyciskami
  Session/Default/Cancel oraz rzędem `#model-picker-configure` z przyciskami
  „Configure Ollama”, „Configure llama.cpp”, „Configure Strata”
  (mapowanie `_MODEL_PICKER_CONFIGURE_PROVIDERS`, linie 71-75).
- **Confirmed:** `one/modes/tui_mode.py:2089-2121` — `_ModelPicker.on_button_pressed`
  i `_configure()`; placeholdery `_MODEL_PICKER_PLACEHOLDER_MODELS`
  (`ollama/local`, `llama.cpp/local`, `strata/strata`) otwierają setup zamiast
  aktywować ID.
- **Confirmed:** `one/modes/tui_commands.py:46` — akcja `"model"` = „Select
  model” (Ctrl+K). `one/modes/tui_mode.py:2885-2898` buduje listę akcji,
  `_execute_center_action` (2934-2956) dispatchuje po `action.id`.
- **Confirmed:** `one/modes/tui_mode.py:1762-1903` — `_CommandCenter` (Ctrl+P) z
  podmenu; nowe okno trzeba dodać jako akcję i push_screen, nie podmenu wartości.
- **Confirmed:** `one/modes/local_provider_setup.py:17-259` — `LocalProviderSetup`
  (ModalScreen[bool]): URL, „Fetch server models”, ręczny model ID, Save & use,
  Cancel; zapis przez `local_provider_operation` / `TuiSessionView.command("ui", ...)`.
- **Confirmed:** `one/core/local_provider_setup.py:28` — `LOCAL_PROVIDER_NAMES =
  ("ollama","llama.cpp","strata")`; 31-43 walidacja URL; 120-218 operacje
  `local_provider_config|models|save` (zapis `models.json` + `settings.json`,
  wykrywanie konfliktów projektu, `atomic_write_text`, `set_model`).
- **Confirmed:** `one/core/model_registry.py:38-107` — `BUILTIN_MODELS`;
  109-114 `NO_AUTH_PROVIDERS`/`OPTIONAL_AUTH_PROVIDERS`; 137-209 ładowanie
  `models.json` (`providers.<provider>[{id,url,contextWindow,…}]`);
  241-287 `_dedupe_models` (models.json nadpisuje builtin, zachowuje vision);
  289-318 `all/providers/models_for_provider/find/resolve`;
  439-507 `register_models`; 509-564 `persist_models` (merge, atomic write,
  blokada przy malformed file).
- **Confirmed:** `one/core/model_registry.py` nie ma metody usuwania wpisu ani
  trwałego wyłączania; `ModelInfo` (`one/core/types.py:15-43`) nie ma pola
  `disabled`.
- **Confirmed:** `one/core/auth_storage.py:14-30` — `PROVIDER_ENV_MAP`;
  74-87 `set_runtime_api_key`/`set_stored_api_key`/`remove_stored_api_key`
  (zapis do `auth.json`, `_require_writable`); 110+ `remove_provider_credentials`.
- **Confirmed:** `one/core/tui_runtime_host.py:1312-1415` — `ui_operation` z
  jawnymi schematami payloadów; operacje `local_provider_*` obsługiwane przez
  `local_provider_operation` z guardem `epoch`; 2043-2073 `TUI_COMMANDS`;
  991-1022 `models_page` (tylko `get_available()`, pagination, byte cap).
- **Confirmed:** `one/modes/tui_mode.py:178-202` — `TuiSessionView.models()`
  pobiera strony `models_page`; 238-243 `command()`.
- **Confirmed:** testy: `tests/test_tui_model_picker.py` (10 testów),
  `tests/test_tui_command_catalog.py:20-57` (dokładna kolejność/ID akcji),
  `tests/test_tui_command_center.py` (przejście „Select model” → picker),
  `tests/test_local_provider_setup.py`, `tests/test_tui_local_provider_setup.py`.
- **Confirmed:** `one/config.py:13` — `VERSION = "0.1.159"`;
  `CHANGELOG.md` ma sekcję `Unreleased`; gałąź robocza `main`.
- **Confirmed:** dokumentacja okna wyboru:
  `website/src/content/docs/handbook/choose-a-mode.md:123-196`;
  `providers-and-authentication.md:58` opisuje „Ctrl+K → Configure Ollama”.
- **Assumed:** użytkownik akceptuje, że klucz API jest wspólny dla providera
  (format `auth.json.apiKeys[provider]`), a nie per model.
- **Assumed:** brak sieciowej walidacji klucza podczas zapisu jest akceptowalny;
  walidacja pozostaje w `/login` i opcjonalnym przycisku „Test” (poza zakresem).

## Scope

- **In scope:** nowe okno Models (lista + formularz add/edit + delete),
  przeniesienie konfiguracji Ollama/llama.cpp/Strata do tego okna, pole API key
  w formularzu, trwałe wyłączanie modeli wbudowanych, operacje core + runtime
  boundary, testy, dokumentacja, CHANGELOG, bump wersji, snapshoty TUI.
- **Out of scope:** usunięcie `BUILTIN_MODELS` z kodu (osobny, późniejszy
  migration task), sieciowa walidacja klucza, import/eksport modeli, zmiany w
  providerach, zarządzanie procesami serwerów lokalnych, zmiany formatu
  `auth.json`.
- **Non-goal:** model picker (Ctrl+K) nadal wybiera model; nie tworzy wpisów.

## Git workflow

- **Branch:** `one/models-manager`
- Utwórz nową gałąź od bieżącego `HEAD` (`main`) przed pierwszą zmianą w źródłach.
- Nie implementuj bezpośrednio na `main`; nie commituj, nie pushuj, nie twórz PR
  bez wyraźnego polecenia.
- Po zakończeniu: `git diff --check`, testy i dokumentacja wg AGENTS.md.

## Architecture

### Warstwy

1. **Core service — `one/core/models_manager.py` (nowy plik).**
   `models_registry_operation(session, operation, payload, *, is_current=...)`
   analogicznie do `local_provider_operation`, zwraca `{"ok": bool, ...}` i nie
   rzuca wyjątków na błędy walidacji. Operacje:
   - `models_entries` — pełna lista wpisów (builtin + `models.json` + tombstone),
     z polami: `provider`, `id`, `url`, `contextWindow`, `reasoning`,
     `inputImage`, `persisted`, `builtin`, `suppressed`, `authConfigured`,
     `requiresApiKey`, `isDefault`, `isCurrent`, `metadataSource`.
   - `models_save` — add/update: walidacja providera
     (`supported_provider_names()`), model ID, URL (ponowne użycie `_url()`),
     opcjonalny `contextWindow`; zapis wpisu do `models.json`; opcjonalny
     `apiKey` → `AuthStorage.set_stored_api_key`; `clearKey` →
     `remove_stored_api_key`; `makeDefault` → `settings_manager` + `set_model`.
   - `models_delete` — usuwa wpis `models.json`; dla wpisu wbudowanego zapisuje
     tombstone `{"id": …, "disabled": true}` w `providers.<provider>`, który
     rejestr odfiltrowuje przy ładowaniu i utrzymuje po restarcie.
   - `models_discover` — opcjonalne „Fetch models” dla providera lokalnego
     (deleguje do `_discover()` z `local_provider_setup`, bez zapisu).
2. **`ModelRegistry` (rozszerzenie).**
   - ładowanie `models.json`: wpisy z `"disabled": true` trafiają do
     `self._suppressed: set[tuple[str, str]]` zamiast do `_models`; po
     `_dedupe_models` odfiltruj `self._models` po `_suppressed`.
   - `upsert_model(provider, entry)` — atomiczny merge do `models.json`
     (zachowanie istniejących pól, aktualizacja `url`, `contextWindow`,
     `reasoning`, `inputImage`; czyszczenie `disabled`), potem odświeżenie
     pamięci przez `reload_persisted()`.
   - `delete_model(provider, model_id)` — usuwa wpis z pliku; dla builtina
     dopisuje tombstone; `reload_persisted()`.
   - `reload_persisted()` — ponowne wczytanie `models.json` bez niszczenia
     `catalog`, `auth`, ścieżki i zebranych błędów; odbudowa `_models` z
     `BUILTIN_MODELS` + wpisów pliku − tombstone.
   - Zachowaj `_models_path_is_locked` i `atomic_write_text` (żadnych
     nieatomowych zapisów; plik 0600).
3. **Runtime boundary.**
   - `TuiRuntimeHost`: nowa komenda `models_entries` (paginacja jak
     `models_page`, ale zwraca wszystkie wpisy z rejestru, w tym oznaczenia
     suppressed) oraz operacje UI `models_save`, `models_delete`,
     `models_discover` w `ui_operation` z jawnymi schematami payloadów i
     guardem `epoch`. Zapis/klucz/set_model tylko na owner loop.
   - `TuiSessionView`: `model_entries()` (strony) i `ui("models_save", …)`;
     DTO przez JSON, bez obiektów runtime.
   - `TUI_COMMANDS` uzupełnione o `models_entries`; `_MODELS_PAGE_*` limity
     zachowane.
4. **TUI — `one/modes/models_manager.py` (nowy plik).**
   - `ModelsManager(ModalScreen[None])`: lista wpisów (OptionList) + filtr
     tekstowy/providor, szczegóły wpisu, przyciski `Add`, `Edit`, `Delete`,
     `Set default`, `Close`; obsługa `is_streaming` (blokada zapisu), błędów
     inline, `epoch` guard; Esc zamyka.
   - `ModelEditor(ModalScreen[bool])`: pola `Provider` (Select z
     `supported_provider_names()`), `Model ID`, `Base URL` (opcjonalny; dla
     lokalnych wymagany do aktywacji), `Context window` (opcjonalny int),
     `API key` (`Input(password=True)`, placeholder „leave blank to keep”
     przy edycji), checkboxy `Reasoning`, `Image input`, `Set as default`.
     Dla providerów `ollama|llama.cpp|strata`: przycisk „Fetch models” →
     `models_discover` i wypełnienie Select modeli (bez pobierania modeli).
   - Zapis: `models_save`; klucz nie jest nigdy wyświetlany po zapisie ani
     logowany; błąd zapisu zostawia formularz otwarty.
5. **Punkt wejścia i picker.**
   - `tui_commands.command_actions`: nowa akcja `"models"` („Models”, kategoria
     „Model & agent”, opis „Add, edit, or remove model configurations.”,
     enabled gdy nie streaming).
   - `_execute_center_action`: `action.id == "models"` → push_screen
     `ModelsManager`; akcja `"model"` pozostaje pickerem.
   - `_ModelPicker`: usuń rząd `#model-picker-configure`, CSS
     `#model-picker-configure`, `_MODEL_PICKER_CONFIGURE_PROVIDERS`, przyciski
     configure i `_configure()`; wybór placeholdera (`ollama/local`,
     `llama.cpp/local`, `strata/strata`) otwiera `ModelsManager` z filtrem
     providera (zamiast `LocalProviderSetup`).
   - `LocalProviderSetup` pozostaje w kodzie dla zgodności, ale żaden ekran TUI
     go już nie otwiera; jeśli chcesz całkowicie usunąć plik, to osobny,
     opcjonalny krok (poza zakresem).

### Przepływ danych

`Ctrl+P` → `_CommandCenter` → `_execute_center_action("models")` →
`ModelsManager` → `TuiSessionView.ui("models_save", ...)` →
`TuiRuntimeHost.ui_operation` (walidacja schematu + `epoch`) →
`one/core/models_manager.models_registry_operation` → `ModelRegistry` /
`AuthStorage` / `SettingsManager` → atomowy zapis `models.json`/`auth.json`/
`settings.json` → `reload_persisted()` → `set_model()` (opcjonalnie) →
snapshot/sidebar refresh.

### Klucz API — semantyka

- Klucz jest zapisywany w `auth.json` (`apiKeys[provider]`), więc dotyczy
  wszystkich modeli danego providera; UI pokazuje ostrzeżenie w formularzu.
- Dla `llama.cpp`/`ollama` klucz nadal jest ignorowany przy żądaniach
  (`NO_AUTH_PROVIDERS`); dla `strata` działa jako opcjonalny bearer
  (`OPTIONAL_AUTH_PROVIDERS`); dla chmurowych jest wymagany.
- Puste pole przy edycji = pozostaw obecny klucz; osobny przycisk
  „Remove stored key” wywołuje `clearKey`.
- Klucz nigdy nie trafia do `models.json`, logów, snapshotów ani DTO UI.

### Decisions

- **ADR-001 — Osobny ekran `ModelsManager` zamiast rozbudowy pickera.**
  - **Alternatywy:** (a) dodać tryb edycji do `_ModelPicker`; (b) rozbudować
    `LocalProviderSetup`.
  - **Rationale:** picker ma pozostać szybkim wyborem; CRUD modeli to inny
    przepływ (lista + formularz) i wymaga własnego stanu/błędów.
  - **Trade-offs:** dwa nowe pliki i więcej testów; picker traci przyciski
    konfiguracji, więc użytkownik musi znać Ctrl+P → Models.
- **ADR-002 — Tombstone `"disabled": true` zamiast usuwania `BUILTIN_MODELS`.**
  - **Alternatywy:** (a) brak możliwości usunięcia builtina; (b) natychmiastowe
    usunięcie wpisów z kodu.
  - **Rationale:** spełnia „docelowo wbudowane modele znikną” bez ryzykownej
    migracji i bez łamania dostawców, którzy nie mają wpisów w `models.json`.
  - **Trade-offs:** plik `models.json` zawiera wpisy bez modelu; UI musi je
    oznaczać jako `suppressed` (ukryte z listy pickera).
- **ADR-003 — Klucz per provider w `auth.json`, nie w `models.json`.**
  - **Alternatywy:** (a) nowe pole `apiKey` w `models.json` (plaintext, brak
    wsparcia w formatcie); (b) wymagać `/login` poza formularzem.
  - **Rationale:** spójność z istniejącym `AuthStorage`, uprawnienia 0600,
    brak sekretów w pliku modeli i DTO UI.
  - **Trade-offs:** jeden klucz na providera; zmiana dotyczy wszystkich modeli.
- **ADR-004 — Zapis modelu bez sieciowej walidacji klucza.**
  - **Alternatywy:** walidować przez `/models` przed zapisem (wolniej, wymaga
    sieci/klucza, blokuje offline).
  - **Rationale:** formularz ma działać offline; walidacja pozostaje w
    `/login` i przyszłym przycisku „Test”.
  - **Trade-offs:** możliwy zapis błędnego klucza; użytkownik dostanie błąd
    dopiero przy pierwszym żądaniu.

## Implementation plan

### Phase 1 — Core: rejestr i trwały CRUD
- **Objective:** `ModelRegistry` umie zapisać/edytować/usunąć wpis i wyłączyć
  builtin, a `models.json` pozostaje atomowy i odporny na uszkodzenia.
- **Prerequisites:** brak.
- **Outcome:** nowe metody rejestru + tombstone + testy jednostkowe.
- **Effort / confidence:** M / High

- [x] **S001 — Rozszerz ładowanie rejestru o tombstone i reload**
  - **Description:** W `ModelRegistry.__init__` przy iteracji
    `providers.<provider>`: jeśli `entry.get("disabled") is True`, dodaj
    `(provider, entry["id"])` do `self._suppressed` i `continue`; po
    `_dedupe_models` odfiltruj `self._models` po `_suppressed`. Dodaj
    `reload_persisted()` (ponowne wczytanie pliku i odbudowa `_models` z
    `BUILTIN_MODELS` − `_suppressed` + wpisy pliku), zachowując
    `self.catalog`, `self._auth`, `self._models_path`, `_errors` i
    `_models_path_is_locked`. `all()/get_available()/providers()` muszą
    pomijać wpisy suppressed.
  - **Files:** `one/core/model_registry.py`
  - **Dependencies:** None
  - **Acceptance criteria:**
    - Wpis `{"id": "gpt-4o", "disabled": true}` ukrywa builtin `openai/gpt-4o`
      w `all()`, `get_available()`, `providers()`, `find()`, `resolve()`.
    - `reload_persisted()` po zmianie pliku odzwierciedla nowy stan bez
      utraty `catalog`.
    - Uszkodzony `models.json` nadal blokuje zapis (`RuntimeError`,
      `_models_path_is_locked`).
  - **Verification (for implementer):**
    - `pytest -q tests/test_model_registry_suppression.py` (nowy plik, S009)

- [x] **S002 — Metody `upsert_model` / `delete_model`**
  - **Description:** Dodaj do `ModelRegistry`:
    `upsert_model(provider, entry: dict) -> None` (walidacja `id`, merge do
    `providers[provider]`, aktualizacja `url`, `contextWindow`, `reasoning`,
    `inputImage`, usunięcie `disabled`, `atomic_write_text`, potem
    `reload_persisted()`); `delete_model(provider, model_id) -> None`
    (usuwa wpis z pliku; jeśli `model_id` jest w `BUILTIN_MODELS` lub
    istnieje w `_models`, dopisuje `{"id": model_id, "disabled": true}`).
    Oba muszą respektować `_models_path_is_locked` i rzucać czytelny
    `RuntimeError`/`ValueError`.
  - **Files:** `one/core/model_registry.py`
  - **Dependencies:** S001
  - **Acceptance criteria:**
    - `upsert_model("openai", {"id": "gpt-4.1", "contextWindow": 500000})`
      nadpisuje policzalne pole, nie duplikuje wpisu i przeżywa restart.
    - `delete_model("openai", "gpt-4o")` tworzy tombstone i `find()` zwraca
      `None` również w nowej instancji rejestru.
    - `upsert_model` na wcześniej wyłączonym ID usuwa `disabled`.
    - Plik po zapisie ma poprawne JSON i 0600.
  - **Verification (for implementer):** `pytest -q tests/test_model_registry_suppression.py`

- [x] **S003 — Serwis `models_registry_operation`**
  - **Description:** Nowy `one/core/models_manager.py` z
    `async def models_registry_operation(session, operation, payload, *,
    is_current=lambda: True) -> dict[str, Any]`. Operacje:
    `models_entries` (bez `is_current`; lista DTO jak w Architecture,
    z `authConfigured` przez `registry.get_provider_auth_status`),
    `models_save`, `models_delete`, `models_discover`. Reużyj `_url()` z
    `local_provider_setup` (import lub wydzielenie do wspólnego helpera —
    unikaj duplikacji walidacji). Zapis: `upsert_model`, opcjonalnie
    `set_stored_api_key`/`remove_stored_api_key`, opcjonalnie
    `set_default_provider/model` + `session.set_model(replace(...))`.
    Wykrywaj konflikt projektu (jak w `local_provider_setup.py:172-176`),
    `is_streaming`/`_is_compacting`, oraz ponowny `is_current()` przed
    commitem. Wszystkie błędy → `{"ok": False, "error": str}`; brak sekretów
    w odpowiedzi.
  - **Files:** `one/core/models_manager.py`, `one/core/local_provider_setup.py`
    (eksport helpera `_url`/wspólny moduł), `one/core/model_registry.py`
  - **Dependencies:** S002
  - **Acceptance criteria:**
    - `models_entries` zwraca builtin i `models.json`, oznacza
      `persisted/builtin/suppressed/isDefault/isCurrent` i nie zawiera kluczy.
    - `models_save` zapisuje wpis + (opcjonalnie) klucz; `apiKey` nigdy nie
      pojawia się w pliku `models.json` ani w wyniku.
    - `models_delete` usuwa wpis; dla builtina ustawia tombstone.
    - `clearKey` usuwa klucz; `makeDefault` ustawia default i aktywuje model.
    - Błąd walidacji nie zmienia plików (`models.json`, `auth.json`,
      `settings.json`).
  - **Verification (for implementer):** `pytest -q tests/test_models_manager.py`

### Phase 2 — Runtime boundary i DTO
- **Objective:** detached TUI może czytać i zapisywać modele bez dotykania
  obiektów runtime i bez wycieku sekretów.
- **Prerequisites:** S003.
- **Outcome:** nowe komendy `TuiRuntimeHost`, `TuiSessionView`, schematy payloadów.
- **Effort / confidence:** M / High

- [x] **S004 — `TuiRuntimeHost`: `models_entries` i operacje UI**
  - **Description:** Dodaj `TUI_COMMANDS` `models_entries` i metodę
    `models_entries(offset, limit)` zwracającą paginowany DTO wszystkich
    wpisów (bez kluczy, z `authConfigured`, `persisted`, `builtin`,
    `suppressed`, `isDefault`, `isCurrent`); zachowaj limity
    `_MODELS_PAGE_SIZE`/`_MODELS_PAGE_MAX_BYTES`. W `ui_operation` dodaj
    schematy `models_save` `{provider, model, url, contextWindow, reasoning,
    inputImage, apiKey, clearKey, makeDefault, epoch}` (typy: str/opcjonalny
    int/bool) i `models_delete` `{provider, model, epoch}` oraz
    `models_discover` `{provider, url, epoch}`; deleguj do
    `models_registry_operation` z guardem `epoch` i `is_current`, tak jak
    `local_provider_*` (linie 1401-1415).
  - **Files:** `one/core/tui_runtime_host.py`
  - **Dependencies:** S003
  - **Acceptance criteria:**
    - `models_entries` jest w `TUI_COMMANDS`, paginuje i nie przekracza limitu
      bajtów; DTO nie zawiera pól klucza.
    - `ui_operation("models_save", ...)` odrzuca brakujące/dodatkowe pola i
      nieaktualny `epoch`.
    - Zapis działa przez owner loop (test z facade/threaded).
  - **Verification (for implementer):**
    `pytest -q tests/test_tui_runtime_boundary.py tests/test_models_manager.py`

- [x] **S005 — `TuiSessionView.model_entries()` i `ui()`**
  - **Description:** Dodaj `async def model_entries()` z pagingiem (analogia
    do `models()` z linii 178-202) zwracające `SimpleNamespace` z polami
    snake_case; upewnij się, że `_models_epoch`/cache nie miesza
    `models_page` z `models_entries` (osobne pola cache lub brak cache).
    `ui("models_save"/"models_delete"/"models_discover", ...)` przechodzi
    przez istniejące `command()`.
  - **Files:** `one/modes/tui_mode.py`
  - **Dependencies:** S004
  - **Acceptance criteria:** detached UI dostaje pełną listę wpisów bez
    wycieku sekretów i bez obiektów runtime; zmiana sesji (`epoch`)
    unieważnia cache.
  - **Verification (for implementer):** `pytest -q tests/test_tui_runtime_boundary.py`

### Phase 3 — TUI: okno Models
- **Objective:** użytkownik ma pełny CRUD modeli i klucz API w formularzu;
  picker nie konfiguruje już providerów.
- **Prerequisites:** S005.
- **Outcome:** `one/modes/models_manager.py`, nowa akcja w command center,
  oczyszczony `_ModelPicker`.
- **Effort / confidence:** L / Medium

- [x] **S006 — `ModelsManager` (lista)**
  - **Description:** Nowy plik `one/modes/models_manager.py` z
    `ModelsManager(ModalScreen[None])`: ładowanie przez
    `session.model_entries()` dla detached `TuiSessionView` lub bezpośrednio
    `await models_registry_operation(session, "models_entries", {})` dla
    in-process `AgentSession` (zgodnie z istniejącym wzorcem
    `action_show_model_picker`); lista `OptionList` z oznaczeniem `●` dla bieżącego,
    `(builtin)`/`(models.json)`/`(disabled)` w etykiecie, filtr tekstowy,
    szczegóły (provider/id, URL, context, reasoning/vision, auth), przyciski
    `Add model`, `Edit`, `Delete`, `Set default`, `Close`. Blokada akcji przy
    `is_streaming`, błędy inline, Esc/Ctrl+P zamyka. Zachowaj wzorce
    `LocalProviderSetup` (`_active`, `_valid`, `on_unmount` anuluje taski).
  - **Files:** `one/modes/models_manager.py`
  - **Dependencies:** S005
  - **Acceptance criteria:**
    - Lista pokazuje builtin + `models.json`; tombstone nie jest pokazywany
      jako model (chyba że widok „show disabled” — opcjonalne).
    - `Delete` wymaga potwierdzenia (przycisk `Delete` → `Confirm delete?`
      Yes/No) i odświeża listę.
    - `Set default` ustawia default i aktywuje model; błąd nie zamyka okna.
  - **Verification (for implementer):** `pytest -q tests/test_tui_models_screen.py`

- [x] **S007 — `ModelEditor` (add/edit + API key)**
  - **Description:** W tym samym pliku `ModelEditor(ModalScreen[bool])` z
    polami: Provider (`Select` z `supported_provider_names()`), Model ID
    (wymagane), Base URL (opcjonalne; walidacja `http(s)`), Context window
    (opcjonalny int > 0), API key (`Input(password=True)`, placeholder
    „Leave blank to keep current key” przy edycji), `Reasoning`, `Image input`,
    `Set as default`. Dla `ollama|llama.cpp|strata` przycisk „Fetch models” →
    `models_discover` i Select z wynikami (bez pobierania modeli). Zapis →
    `models_save`; `Remove stored key` → `clearKey=True`. Formularz nie
    wyświetla zapisanego klucza; po sukcesie `dismiss(True)` i odświeżenie
    listy. Edycja builtina zapisuje override w `models.json`.
  - **Files:** `one/modes/models_manager.py`
  - **Dependencies:** S006
  - **Acceptance criteria:**
    - Dodanie modelu z kluczem zapisuje `models.json` i `auth.json`;
      klucz nie jest widoczny w UI po zapisie.
    - Edycja z pustym kluczem zachowuje obecny; `Remove stored key` usuwa.
    - Duplikat `(provider,id)` aktualizuje istniejący wpis.
    - Nieprawidłowy URL/ID/kontekst pokazuje błąd i nie zapisuje.
  - **Verification (for implementer):** `pytest -q tests/test_tui_models_screen.py`

- [x] **S008 — Command center + oczyszczenie pickera**
  - **Description:** `one/modes/tui_commands.py`: akcja `"models"` =
    „Models” (kategoria „Model & agent”, opis „Add, edit, or remove model
    configurations.”, aliasy `modele`, `konfiguracja-modeli`; nie używaj
    aliasu `model`, bo koliduje z akcją „Select model”), enabled gdy nie
    streaming. `tui_mode._execute_center_action`: obsłuż
    `"models"` → `self.app.push_screen(ModelsManager())` (import lokalny, by
    uniknąć cyklu). W `_ModelPicker` usuń rząd `#model-picker-configure`,
    CSS, `_MODEL_PICKER_CONFIGURE_PROVIDERS`, `_configure`, przyciski
    configure; zmianę `on_button_pressed`; `_MODEL_PICKER_PLACEHOLDER_MODELS`
    → otwiera `ModelsManager` (z opcjonalnym `provider` filtrem).
  - **Files:** `one/modes/tui_commands.py`, `one/modes/tui_mode.py`
  - **Dependencies:** S007
  - **Acceptance criteria:**
    - Ctrl+P → „Models” otwiera nowe okno; Ctrl+K otwiera wyłącznie picker
      (bez przycisków Configure).
    - Wybór placeholdera `llama.cpp/local` itd. otwiera Models z filtrem
      providera i nie aktywuje placeholdera.
    - Akcja Models jest disabled z komunikatem przy streamingu.
    - Stare przyciski/stałe nie pozostają martwe (grep bez trafień).
  - **Verification (for implementer):**
    `pytest -q tests/test_tui_command_catalog.py tests/test_tui_command_center.py tests/test_tui_model_picker.py`

### Phase 4 — Testy, dokumentacja, wydanie
- **Objective:** pokrycie, dokumentacja i spójna wersja.
- **Prerequisites:** S001–S008.
- **Outcome:** nowe/rozszerzone testy, docs, CHANGELOG, bump, snapshoty.
- **Effort / confidence:** M / High

- [x] **S009 — Testy core**
  - **Description:** Nowe `tests/test_models_manager.py`: `models_entries`
    (builtin + persisted + suppressed, bez kluczy), `models_save`
    (dodanie/edycja, klucz w `auth.json`, brak klucza w `models.json`,
    `clearKey`, `makeDefault`), `models_delete` (wpis i builtin tombstone),
    walidacje (provider, URL, ID, kontekst), konflikt projektu, streaming,
    `is_current=False` bez mutacji. Nowy
    `tests/test_model_registry_suppression.py`: filtr, reload, upsert,
    delete, malformed file. Testy bez sieci (mock `httpx` tylko dla
    `models_discover`).
  - **Files:** `tests/test_models_manager.py`,
    `tests/test_model_registry_suppression.py`
  - **Dependencies:** S001–S008
  - **Acceptance criteria:** testy przechodzą; brak realnych połączeń;
    `auth.json`/`models.json` używają `tmp_path` i `ONE_CODING_AGENT_DIR`.
  - **Verification (for implementer):**
    `export ONE_CODING_AGENT_DIR="$(mktemp -d)"` a następnie
    `.venv/bin/python -m pytest -q tests/test_models_manager.py tests/test_model_registry_suppression.py`

- [x] **S010 — Testy TUI i runtime**
  - **Description:** Nowy `tests/test_tui_models_screen.py`: otwarcie z
    command center, lista, add (z kluczem), edit (pusty klucz), remove key,
    delete z potwierdzeniem, błąd zapisu nie zamyka, streaming blokuje,
    rozmiary 120×40 i 60×20. Rozszerz
    `tests/test_tui_command_catalog.py` (nowa akcja i kolejność),
    `tests/test_tui_command_center.py` (Models → `ModelsManager`),
    `tests/test_tui_model_picker.py` (brak configure, placeholder →
    Models), `tests/test_tui_local_provider_setup.py` (brak wejścia z
    pickera), `tests/test_tui_runtime_boundary.py` (`models_entries`,
    `models_save` przez facade, epoch).
  - **Files:** `tests/test_tui_models_screen.py`,
    `tests/test_tui_command_catalog.py`, `tests/test_tui_command_center.py`,
    `tests/test_tui_model_picker.py`, `tests/test_tui_local_provider_setup.py`,
    `tests/test_tui_runtime_boundary.py`
  - **Dependencies:** S009
  - **Acceptance criteria:** testy keyboard-only (pilot.press), brak
    ambient host state, brak sekretów w snapshotach/logach.
  - **Verification (for implementer):**
    `.venv/bin/python -m pytest -q tests/test_tui_models_screen.py tests/test_tui_command_catalog.py tests/test_tui_command_center.py tests/test_tui_model_picker.py tests/test_tui_runtime_boundary.py`

- [x] **S011 — Dokumentacja, CHANGELOG, wersja, snapshoty**
  - **Description:** Zaktualizuj
    `website/src/content/docs/handbook/choose-a-mode.md` (nowa sekcja
    „Models manager (Ctrl+P → Models)”, picker bez Configure, opis klucza
    per provider), `website/src/content/docs/handbook/providers-and-authentication.md`
    (ścieżka dodawania modelu z kluczem) oraz `website/src/content/docs/reference/one-config-reference.md`
    (`models.json` + `disabled` tombstone, `auth.json` apiKeys). Dodaj wpis
    `Unreleased`/`Changed` w `CHANGELOG.md`, podbij `one/config.py:VERSION`
    z `0.1.159` na `0.1.160` (zmiana user-visible) i regeneruj snapshoty TUI
    (`ONE_UPDATE_SNAPSHOTS=1 .venv/bin/python -m pytest -q tests/test_tui_snapshots.py`).
    Jeśli inventory CLI/settings się zmienia, uruchom
    `scripts/generate_docs_reference.py` z izolowanym stanem.
  - **Files:** `website/src/content/docs/handbook/choose-a-mode.md`,
    `website/src/content/docs/handbook/providers-and-authentication.md`,
    `website/src/content/docs/reference/one-config-reference.md`,
    `CHANGELOG.md`, `one/config.py`, `tests/snapshots/*` (generowane)
  - **Dependencies:** S010
  - **Acceptance criteria:** dokumentacja zgodna z UI (brak wzmianek o
    „Ctrl+K → Configure Ollama”); brak driftu generatora; wersja podbita;
    snapshoty zregenerowane.
  - **Verification (for implementer):**
    `ONE_UPDATE_SNAPSHOTS=1 .venv/bin/python -m pytest -q tests/test_tui_snapshots.py`

- [x] **S012 — Pełna weryfikacja**
  - **Description:** Uruchom pełną bramkę z AGENTS.md w izolowanym stanie;
    sprawdź `git diff --check`; potwierdź brak martwych referencji do
    usuniętych przycisków (`grep model-picker-configure`).
  - **Files:** —
  - **Dependencies:** S011
  - **Acceptance criteria:** wszystkie kroki zielone.
  - **Verification (for implementer):**
    `export ONE_CODING_AGENT_DIR="$(mktemp -d)"`;
    `.venv/bin/python -m pytest -q`;
    `.venv/bin/ruff check .`;
    `git diff --check`

## Rollout and rollback

- Zmiana jest lokalna dla TUI/core; brak migracji danych.
- Rollback: usuń nowe pliki i przywróć `_ModelPicker`/akcję katalogu;
  `models.json` z tombstone jest kompatybilny wstecz (starsze wersje zignorują
  `disabled` i pokażą builtin — to akceptowalne, dopóki tombstone nie jest
  jedynym sposobem usunięcia).
- Przed pierwszym uruchomieniem po wdrożeniu zalecany backup
  `~/.config/one/models.json` i `auth.json` (poza kodem; użytkownik).

## Risks and mitigations

- **Risk:** zapis `models.json` psuje istniejące wpisy lub uprawnienia.
  **Mitigation:** `atomic_write_text`, `ensure_private_file(0600)`, walidacja
  całego pliku przed zapisem, testy malformed/locked (S001, S009).
- **Risk:** klucz API wycieknie do DTO/logów/snapshotów.
  **Mitigation:** klucz tylko w `AuthStorage`; `models_entries` nie zawiera
  klucza; formularz go nie odczytuje; testy asercji braku sekretu (S009, S010).
- **Risk:** tombstone builtina zdezorientuje użytkownika, bo model „znika” z
  pickera. **Mitigation:** Models pokazuje wpisy suppressed w trybie
  „show disabled” (opcjonalne) / co najmniej komunikat po usunięciu.
- **Risk:** usunięcie bieżącego/default modelu zostawi sesję w złym stanie.
  **Mitigation:** `models_delete` blokuje usunięcie modelu bieżącego/default
  albo po usunięciu przełącza na pierwszy dostępny i czyści default; wybór w
  S003 z testem.
- **Risk:** rozjazd schematów `ui_operation` i UI. **Mitigation:** jawne
  schematy + testy `test_tui_runtime_boundary.py`.
- **Risk:** usunięcie przycisków configure łamie istniejące testy TUI.
  **Mitigation:** S008/S010 aktualizują testy i snapshoty w tym samym commicie.

## Open questions / blockers

- **Otwarte (nieblokujące):** czy `ModelsManager` ma pokazywać providerów bez
  żadnego wpisu (lista `supported_provider_names()`), czy tylko tych z
  modelami? Rekomendacja: Select providerów w formularzu pokazuje wszystkich
  wspieranych; lista pokazuje tylko wpisy.
- **Otwarte (nieblokujące):** docelowe usunięcie `BUILTIN_MODELS` z kodu —
  osobny migration task po ustabilizowaniu tombstone; poza tym planem.
- **Rozstrzygnięte:** „docelowo wbudowane modele znikną” realizujemy przez
  trwałe wyłączanie (tombstone), bez natychmiastowego usuwania z kodu.

## Project acceptance criteria

- [x] Ctrl+P → „Models” otwiera okno z listą wszystkich wpisów; Ctrl+K nadal
      otwiera wyłącznie picker bez przycisków Configure.
- [x] Dodanie modelu z API key zapisuje `models.json` i `auth.json`; klucz nie
      jest widoczny po zapisie ani w żadnym DTO/logu.
- [x] Edycja modelu (w tym builtina) trwale nadpisuje wpis; usunięcie wpisu
      `models.json` znika po restarcie, a usunięcie builtina tworzy tombstone i
      znika z pickera po restarcie.
- [x] Konfiguracja Ollama / llama.cpp / Strata dostępna jest wyłącznie z okna
      Models (formularz + opcjonalny „Fetch models”).
- [x] `pytest -q`, `ruff check .`, `git diff --check` zielone; CHANGELOG i
      dokumentacja zaktualizowane; wersja `0.1.160`; snapshoty TUI
      zregenerowane.
