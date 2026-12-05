# TODO — Niezawodna kompaktacja kontekstu (Compaction Ladder v3)

## Goal

Agent ONE musi działać nieprzerwanie tygodnie, miesiące i lata bez sytuacji, w której tura kończy się błędem z powodu kompaktacji kontekstu. Stan docelowy:

1. Każdy request, którego pełny payload mieści się w zweryfikowanym limicie endpointu wraz z minimalnym outputem i marginesem estymacji, jest wysyłany — bez abortu wyłącznie z powodu planistycznego `input_budget`.
2. Ostatni poziom kompaktacji jest deterministyczny i bezmodelowy: redukuje payload do limitu, gdy istnieje bezpieczna granica, albo jawnie dowodzi, że request jest niemożliwy do zmniejszenia bez naruszenia danych atomowych.
3. Porażka kompaktacji nie mutuje trwałej historii ani evidence; osobny rekord audytowy próby jest dozwolony.
4. Pamięć, ledger, evidence i plik sesji mają twarde capy z rotacją/archiwizacją.
5. Każda redukcja ma atrybucję: tier, powód, tokensBefore/tokensAfter, availableTokens, elapsed.

## Context and evidence

### Confirmed (kod i log)

- Log sesji: `contextWindow=131072`, `outputReserve=16384`, `input_budget=114688`, request `117929`, `outgoingMaxTokens=13143`, `countSource=estimate`, `avgCompactionSec≈168`, `lastCompactionSec≈159`, `failed=3`, `failureReasons={other:3}`.
- `one/core/agent_session.py:4897-4976` — `_preflight_compact`; bramka abortu `tokens > input_budget` w `4954-4959`; guard `_v2_preflight_compactions < 2` w `4929`; strike w `4949-4952`.
- `one/core/agent_session.py:5870-5873` — latch `failure_latch` obejmuje wszystkie powody poza `manual`.
- `one/core/agent_session.py:5880-6430` — `_compact_impl`; fallback extractive tylko dla niepoprawnego outputu; `failure` mapowany w `6408-6428`.
- `one/core/agent_session.py:6432-6505` — `_summarize_context`; `allow_live_stream=False`, twardy timeout providera.
- `one/core/agent_session.py:4208-4216` — rzeczywista ścieżka wysyłki liczy `max_tokens = window - request` i abortuje tylko gdy wynosi 0.
- `one/core/compaction/policy.py:10-40` — `trigger_threshold` i `should_compact`.
- `one/core/compaction/retention.py:56-172` — `plan_retention`; `no_safe_reduction`, `oversized_exchange`, `split_exchange`.
- `one/core/compaction/summary.py` oraz `one/core/compaction/checkpoint.py:109-219` — `generate_checkpoint`, `validate_checkpoint`, `extractive_checkpoint`, `CheckpointFailure`, `_CompactionSummaryTooLarge`.
- `one/core/compaction/constraints.py:27-102` — `extract_constraints`, `render_ledger`, limit 2000 tokenów bez ewiction.
- `one/core/settings_manager.py:28-46` — domyślne `compaction` i `generation.maxOutputTokens=16384`.
- `one/core/session_manager.py:28-34` — `CURRENT_SESSION_VERSION=4`, `EVIDENCE_MAX_RECORD_BYTES=2_000_000`, `EVIDENCE_MAX_SESSION_BYTES=32_000_000`.
- `one/core/session_manager.py:213-234` — `_load` czyta cały JSONL do RAM.
- `one/core/session_manager.py:566-608` — `_append_transactional` przepisuje cały plik przy commicie.
- `one/core/session_manager.py:681-753` — `get_compaction_stats`; `743` mapuje nieznane powody na `other`.
- `one/core/session_manager.py:1083-1103` — `_get_branch` z `insert(0, ...)` = O(n²).
- `one/core/session_manager.py:1116-1202` — `build_session_context`; wołane przy każdym requeście providera.
- `one/core/checkpoints.py:33-37` — `MAX_FILE=1MB`, `MAX_TOTAL=10MB`, `MAX_STORAGE=50MB`, `MAX_PATHS=100` bez ewiction.
- `one/core/context_budget.py:49-125` — `resolve_context_budget`; `input_budget = total - reserve`.
- `one/core/tui_runtime_host.py:605-618` — cache sidebar; `one/core/agent_runtime_facade.py:197-238` — projekcja `compaction_failed` i `compaction_end`.
- `one/modes/tui_mode.py:5048-5087` — `_write_compaction_result`; auto pokazuje tylko jedną linię, brak brancha dla `compaction_failed`.
- Testy: `tests/test_compaction.py`, `tests/test_compaction_v2_failures.py`, `tests/test_compaction_retention.py`, `tests/test_compaction_native_session.py`, `tests/test_compaction_rehydrate_session.py`, `tests/test_session_manager.py`, `tests/test_checkpoints.py`, `tests/test_agent_runtime_facade.py`, `tests/test_tui_rendering.py`, `tests/test_tui_commands.py`, `tests/test_tui_runtime_boundary.py`.

### Assumed (do potwierdzenia w T001/T002/T003)

- Główną przyczyną `failureReasons: other:3` jest timeout kompakcji: summary 4000 tokenów przy ~16 tok/s to ~250 s, a limit transportu to 120 s. Hipoteza silna, niepotwierdzona.
- Exact token counting (`/tokenize`, `/apply-template`) nie działa w tej konfiguracji, więc triggery są estymowane z marginesem 1.15.
- `generation.maxOutputTokens=32768` pochodzi z konfiguracji użytkownika; zmiana na 8192 natychmiast zwiększa `input_budget` do 122880 i pozwala wysłać request 117929.

### Known unknowns

- Czy timeout dotyczy transportu SSE, czy całego `asyncio.wait_for`.
- Czy provider odrzuca `max_tokens` mniejsze niż summary output.
- Realny rozmiar sesji i evidence po tygodniach pracy (brak pomiaru).
- Dokładny narzut serializacji oraz osobne limity wejścia/wyjścia per provider/model nie są jeszcze zmierzone — T003 ma je potwierdzić.

Wartości progów, limity segmentów, `minOutputTokens` i czasy timeoutów w tym dokumencie są propozycją implementacyjną do kalibracji, a nie potwierdzonym zachowaniem wszystkich providerów.

## Scope

- In scope: polityka triggerów, gate sendability, timeout i streaming kompakcji, latch i guard, deterministyczny fallback, eviction ledger/evidence/checkpointów, wydajność `build_session_context`, snapshot pliku sesji, attributions w stats, komunikaty TUI, testy invariantów i soak.
- Out of scope: zmiana protokołu providerów, server-side compaction OpenAI jako wymóg, migracja danych użytkownika poza automatyczną, przepisywanie V1 na V2 lub odwrotnie, nowe UI poza kompaktacją.

## Git workflow

- Branch: `one/compaction-reliability-v3`
- Utwórz nowy branch od aktualnego `HEAD` przed pierwszą zmianą źródłową.
- Nie implementuj bezpośrednio na `main`, `master` ani innym współdzielonym branchu.
- Nie używaj ponownie ani nie resetuj istniejącego branchu; jeśli nazwa jest zajęta, dodaj sufiks.
- Nie commituj, nie pushuj, nie twórz tagów ani PR bez wyraźnego polecenia.

## Architecture

### Obecny przepływ

1. `prompt()` → preflight → `_preflight_compact` → gate po `input_budget`.
2. `compact()` → `_compact_impl` → `plan_retention` → `generate_checkpoint` (model, non-streaming, thinking dziedziczony) → walidacja → opcjonalna elizja → commit.
3. Porażki: `no_safe_reduction`, `oversized_exchange`, `timeout`, `provider_error`, `oversize`, `invalid_fallback`, `invalid_constraints` → latch.
4. `build_session_context` rekonstruuje historię z całego JSONL przy każdym requeście.

### Docelowy przepływ: Compaction Ladder v3

Drabinka opisuje wyłącznie transformacje zmniejszające payload. Trigger i sendability są osobnymi mechanizmami sterującymi — nie są tierami kompaktacji. Każdy tier transformacyjny mierzy redukcję względem **pełnego payloadu wysyłanego do providera**, a nie wyłącznie liczby wiadomości lub surowej historii.

1. **L0 — trigger i planowanie.** Początkowy próg eksperymentalny: 65% efektywnego okna wejściowego. Próg musi mieć histerezę (np. ponowne uzbrojenie po zejściu poniżej 55%) i być liczony z uwzględnieniem rzeczywistego limitu endpointu/modelu, promptu systemowego, schematów narzędzi oraz narzutu serializacji. Cel po kompaktacji: orientacyjnie 45–55%; wartości trzeba zweryfikować pomiarami, a nie traktować jako gwarancję.
2. **L1 — deterministyczna projekcja/pruning.** Usuwaj z payloadu wyłącznie stare, redundantne lub możliwe do ponownego odczytania wyniki narzędzi. Zostaw krótki digest i `evidenceId`. Nie usuwaj informacji, których nie da się odzyskać z trwałego evidence.
3. **L2 — checkpoint modelowy V2.** `thinking=off`, limit summary 1500–2000 tokenów, streaming wewnętrzny lub jawny timeout. Treść częściowego summary nie jest pokazywana w UI. Stosuj osobny idle-timeout i maksymalny czas całkowity.
4. **L3 — checkpoint extractive.** Deterministyczny, bezmodelowy fallback. Rozdziela fakty potwierdzone, obserwacje/tool results, nierozstrzygnięte zadania, aktywny plan, constraints i referencje evidence. Nie wyprowadza statusu „ukończone” z samego faktu wywołania narzędzia.
5. **L4 — native compaction, opcjonalny.** Tylko dla providerów/endpointów, które faktycznie ją obsługują i dla których zachowanie zostało potwierdzone testem integracyjnym. Nie może być warunkiem poprawności ani jedyną ścieżką ratunkową.
6. **L5 — deterministyczny `force_truncate`.** Ostatnia transformacja projekcji providera do watermarku. Zachowuje krytyczne elementy i markery odwołań; zwraca jawne `impossible`, gdy nierozdzielny element sam przekracza budżet.

**Sendability gate** uruchamia się po planowaniu/transformacjach: oblicza realnie dostępne `max_tokens` i wysyła request, jeżeli pozostaje co najmniej skonfigurowane minimum outputu. Nie jest tierem i nie wlicza się do reguły postępu. Jeśli request już jest wysyłalny, poprawnym wynikiem jest no-op — nie należy uruchamiać kompaktacji tylko po to, aby osiągnąć arbitralny procent redukcji.

**Pętla prób:** jeśli dany tier zwróci `no_safe_reduction`, nie uruchamiaj go ponownie dla niezmienionego wejścia. Zapamiętaj fingerprint wejścia (wersja/ID wiadomości, aktywny branch, schematy narzędzi, model/provider, efektywny budżet i ustawienia kompaktacji); dla tego samego fingerprintu eskaluj do kolejnego tieru albo zastosuj backoff. Zmiana historii, budżetu, narzędzi lub konfiguracji unieważnia ten zapis.

### Niezmienniki (testowalne)

- **INV-P (Progress):** każda faktyczna transformacja payloadu redukuje jego rozmiar co najmniej o 5% albo zwraca jawny powód braku redukcji i eskaluje. Reguła nie dotyczy triggera, sendability gate ani poprawnego no-op.
- **INV-S (Sendability):** jeśli konserwatywnie oszacowany pełny request + `min_output` mieści się w efektywnym limicie wejścia/wyjścia endpointu, request jest wysyłany z dynamicznym `max_tokens`. Nie obiecujemy wysyłki, gdy limit providera jest nieznany albo oszacowanie nie mieści bezpiecznego marginesu.
- **INV-D (Durability):** nieudana transformacja nie zmienia historii, evidence ani snapshotu. Zapis audytowy próby jest dozwolony, ale musi być oddzielony od commitu stanu.
- **INV-B (Boundedness):** aktywny kontekst i magazyny mają limity; rotacja nie usuwa danych przypiętych przez aktywne constraints, snapshoty, checkpointy lub sesje.
- **INV-L (Liveness):** failure latch ogranicza ponawianie płatnych prób dla tego samego wejścia; nie blokuje bezmodelowych tierów ratunkowych. Każda ścieżka ratunkowa ma jednak ograniczoną liczbę wykonań na fingerprint.
- **INV-A (Attribution):** każda próba i każda redukcja zapisuje `tier`, `reason`, `tokensBefore`, `tokensAfter`, `availableTokens`, `elapsedMs`, źródło estymacji oraz fingerprint/wersję payloadu.
- **INV-R (Recoverability):** każdy usunięty z projekcji fragment, który może być potrzebny później, ma trwałe, rozwiązywalne `evidenceId`; aktywne odwołania nie mogą wygasnąć po cichu.

### Decisions

- **ADR-001 — Drabinka tierów zamiast przełącznika V1/V2.**
  - Alternatives: tylko V2, tylko V1, przełącznik konfiguracyjny.
  - Rationale: V1 i V2 osobno potrafią nie zredukować kontekstu; drabinka daje gwarancję ostatniego poziomu.
  - Trade-offs: więcej kodu i testów; trzeba utrzymać spójny kontrakt eventów.

- **ADR-002 — Twarda sendability zamiast konserwatywnego `input_budget` w gate.**
  - Alternatives: pozostawić `input_budget`; zwiększyć rezerwę; obniżyć `generation.maxOutputTokens` globalnie.
  - Rationale: `input_budget` jest budżetem planistycznym, a wysyłka i tak dynamicznie zmniejsza `max_tokens`.
  - Trade-offs: ryzyko dłuższych odpowiedzi niż planowano; mitygacja przez `min_output` i ostrzeżenie w UI.

- **ADR-003 — Ostatni poziom redukuje tylko projekcję providera.**
  - Alternatives: mutować trwałą historię; usuwać evidence; obcinać ledger.
  - Rationale: pełna historia i evidence pozostają źródłem prawdy i umożliwiają audyt.
  - Trade-offs: model po kompakcji traci szczegóły; marker i evidenceId wskazują, gdzie je odzyskać.

- **ADR-004 — Bounded retention z archiwizacją do evidence.**
  - Alternatives: twarde failowanie przy przepełnieniu; brak limitów; kompresja.
  - Rationale: długi agent nie może paść z powodu samego wzrostu metadanych.
  - Trade-offs: dodatkowa złożoność odczytu i migracji.

- **ADR-005 — Trigger, tier i sendability to trzy różne pojęcia.**
  - Rationale: trigger decyduje, kiedy planować redukcję; tiery zmieniają payload; sendability decyduje, czy payload można wysłać z bezpiecznym limitem outputu.
  - Consequence: sendability nie jest tierem L4/L5, a no-op dla requestu mieszczącego się w limicie nie jest błędem kompaktacji.

- **ADR-006 — Redukcja dotyczy projekcji, źródło prawdy pozostaje niezmienne.**
  - Rationale: pruning i truncate mogą ograniczyć to, co model widzi w danym requestcie, ale nie mogą niszczyć surowej historii ani dowodów.
  - Consequence: każda utrata szczegółów w projekcji ma marker i trwałe odwołanie do evidence; dane aktywne są pinowane.

- **ADR-007 — Histereza i fingerprint zapobiegają kompaktacji w pętli.**
  - Rationale: identyczna historia z identycznym budżetem nie powinna bez końca ponawiać tieru, który już zwrócił `no_safe_reduction`.
  - Consequence: zapamiętujemy wynik dla fingerprintu wejścia; zmiana istotnych danych unieważnia wynik.

## Implementation plan

### Phase 1 — Observability i atrybucja (prerequisite)

- **Objective:** mieć dane, które pozwalają odróżnić timeout, oversize, provider_error i no_safe_reduction przed dalszymi zmianami.
- **Prerequisites:** brak.
- **Outcome:** pełne statystyki i eventy kompaktacji.
- **Effort / confidence:** S / High

- [x] **T001 — Zachowaj pełny enum powodów kompaktacji w trwałych statystykach**
  - **Description:** `get_compaction_stats` ma agregować `error`, `empty`, `no_model`, `oversize`, `timeout`, `provider_error`, `invalid_fallback`, `invalid_constraints`, `no_safe_reduction`, `oversized_exchange`, `failure_latch`, `busy`, `storage_error` i `other` bez spłaszczania znanych powodów do `other`. Dodać `lastFailure`, `consecutiveFailures` dla faktycznych prób modelowych oraz `sameInputFailureStreak` powiązany z fingerprintem wejścia.
  - **Files:** `one/core/session_manager.py`, `tests/test_session_manager.py`
  - **Dependencies:** None
  - **Acceptance criteria:**
    - Stats zwracają dokładny powód dla każdego z wymienionych przypadków.
    - `consecutiveFailures` rośnie wyłącznie po faktycznej próbie modelowej i resetuje się po sukcesie; `sameInputFailureStreak` resetuje się po zmianie fingerprintu wejścia, nie tylko po dowolnej nowej wiadomości.
    - Skip, `busy`, latch, brak bezpiecznej redukcji i błędy storage są klasyfikowane osobno, a nie liczone jako płatne próby modelowe.
    - Nieznane wartości trafiają do `other`, ale oryginalna wartość jest zachowana w diagnostyce.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_session_manager.py -k compaction`
    - Ręczny test: sesja z trzema wpisami `compaction_failed` o różnych powodach → JSON stats zawiera trzy różne klucze.

- [x] **T002 — Dodaj timeline prób kompaktacji do stats i eventów**
  - **Description:** Rozszerzyć rekordy failed/skipped oraz timeline o `availableTokens`, `tokensBefore`, `tokensAfter`, `tier`, `elapsedMs`, `countSource`, `effectiveContextWindow`, `minOutputTokens` i fingerprint/version wejścia. Rozdziel czas planowania, generowania, walidacji i commitu, jeśli da się to zmierzyć. W eventach przekazywać wyłącznie pola diagnostyczne bez promptu, summary, `raw` i `evidence`.
  - **Files:** `one/core/session_manager.py`, `one/core/agent_session.py`, `one/core/agent_runtime_facade.py`
  - **Dependencies:** T001
  - **Acceptance criteria:**
    - Każdy wpis próby/redukcji zawiera `tier`, powód, rozmiar przed/po i `elapsedMs`, jeśli są znane; skip może mieć `tokensAfter=null`.
    - Rozmiar przed/po odnosi się do pełnego serializowanego payloadu providera lub jawnie wskazuje, że jest to estymacja.
    - Facade nie przepuszcza promptu, summary, `raw` ani `evidence` do eventów.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_agent_runtime_facade.py tests/test_session_manager.py`
    - Sprawdzić w JSONL nowe pola i brak pól wrażliwych.

- [x] **T003 — Ustal wiarygodny rozmiar pełnego payloadu i efektywny limit endpointu**
  - **Description:** Zaimplementuj wspólną funkcję/metadane określające `effectiveContextWindow`, osobne input/output caps i `serializedRequestTokens`/estymację. Uwzględnij system prompt, tool schemas, provider-specific wrapping, multimodal parts oraz margines, gdy tokenizer jest tylko estymatorem. Nie zakładaj, że `contextWindow` z konfiguracji równa się limitowi konkretnego endpointu.
  - **Files:** `one/core/context_budget.py`, adaptery providerów, `tests/test_provider_payloads.py`, `tests/test_compaction.py`
  - **Dependencies:** T002
  - **Acceptance criteria:**
    - Sendability i INV-P używają tego samego modelu pomiaru payloadu.
    - Źródło pomiaru (`exact|estimate`) i zastosowany margines są zapisywane w telemetry.
    - Nieznany limit/cap skutkuje ostrożnym fallbackiem lub jawnym `unknown_limit`, nigdy fałszywą gwarancją sendability.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_provider_payloads.py tests/test_compaction.py -k budget`

### Phase 2 — Usunięcie ślepych uliczek (P0)

- **Objective:** żadna automatyczna ścieżka nie może zablokować ratowania tury; jednocześnie identyczna, nieskuteczna próba nie może wykonywać się w pętli ani ponownie płacić za ten sam wynik.
- **Prerequisites:** T001, T002.
- **Outcome:** deterministyczne zachowanie przy błędach i przy pełnym oknie.
- **Effort / confidence:** M / High
- **Trigger rollout:** start od `triggerPercent=65`, `rearmPercent=55`; traktuj jako wartości eksperymentalne i kalibruj na realnych payloadach. Nie ustawiaj 55–60% jako niezmiennego defaultu bez pomiarów.

- [x] **T009 — Bezpieczny pruning wyników narzędzi w projekcji (L1)**
  - **Description:** Dodaj deterministyczną politykę wyboru przestarzałych/redundantnych `toolResult` do elizji. Przed usunięciem z projekcji zapisz/zweryfikuj trwałe evidence, a w miejscu wyniku pozostaw digest, typ narzędzia, identyfikatory oraz `evidenceId`. Nie uznawaj dowolnego starego wyniku za bezwartościowy tylko na podstawie wieku.
  - **Files:** `one/core/compaction/retention.py`, `one/core/session_manager.py`, `one/core/agent_session.py`, `tests/test_compaction_retention.py`, `tests/test_session_manager.py`
  - **Dependencies:** T002, T003
  - **Acceptance criteria:**
    - Pruning dotyczy wyłącznie projekcji requestu; oryginalna historia pozostaje niezmieniona.
    - Każdy pruned wynik ma odczytywalny evidenceId i zachowany digest.
    - Brak evidence oznacza brak pruning tego wyniku.
    - Payload jest mierzony przed/po i tier jest pomijany, jeżeli nie daje realnej redukcji.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction_retention.py tests/test_session_manager.py -k evidence`

- [x] **T010 — Ogranicz latch wyłącznie do płatnych prób modelowych**
  - **Description:** Latch ma ograniczać wyłącznie kolejne płatne próby modelowe dla tego samego fingerprintu. `auto_preflight` i `context_limit_retry` nie mogą zostać zatrzymane przed ścieżką bezmodelową. Przy aktywnym latchu pomiń kolejną płatną próbę modelową i eskaluj do L3/L4/L5 zgodnie z polityką, ale ogranicz liczbę prób ratunkowych dla jednego fingerprintu i nie powtarzaj tieru, który już zwrócił ten sam wynik.
  - **Files:** `one/core/agent_session.py`, `tests/test_compaction_v2_failures.py`
  - **Dependencies:** T001, T009
  - **Acceptance criteria:**
    - `auto_preflight` i `context_limit_retry` nie są blokowane przed bezmodelowymi tierami ratunkowymi.
    - Rekord `failure_latch` powstaje dla płatnej próby, ale nie jest liczony jako nowa próba modelowa.
    - Latch jest kluczowany fingerprintem; zmiana historii/budżetu/modelu/narzędzi może odblokować nową próbę.
    - Test regresyjny potwierdza ratowanie tury po dwóch porażkach modelowych i brak nieskończonej pętli fallbacków.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction_v2_failures.py tests/test_compaction.py -k latch`

- [x] **T011 — Guard preflight licz tylko realne próby bez postępu**
  - **Description:** Zastąpić licznik prób mechanizmem opartym o tier i fingerprint. Licznik płatnych prób zwiększać tylko po rzeczywistym wywołaniu modelu bez postępu. Nie zwiększać dla `busy`, `failure_latch`, `no_safe_reduction` przed wywołaniem modelu ani dla poprawnego no-op. Dla tej samej wersji historii tier, który nie dał redukcji, oznaczyć jako wyczerpany i eskalować/backoffować zamiast powtarzać go przy każdym provider request.
  - **Files:** `one/core/agent_session.py`, `tests/test_compaction.py`
  - **Dependencies:** T010
  - **Acceptance criteria:**
    - Dwa skipy `busy` nie blokują trzeciej realnej kompaktacji.
    - `no_safe_reduction` dla niezmienionego fingerprintu nie powoduje ponownego uruchomienia tego samego tieru przy kolejnym requeście.
    - Zmiana historii/budżetu/provider/modelu/schematu narzędzi unieważnia poprzedni wynik guardu.
    - Guard ogranicza pętlę compact→grow→compact, ale nie blokuje jednokrotnej eskalacji do następnego tieru.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py -k preflight_guard`

- [x] **T012 — Gate sendability: okno minus minimalny output zamiast input_budget**
  - **Description:** Porównuj konserwatywnie oszacowany, pełny payload requestu + `min_output` z efektywnym limitem konkretnego endpointu/modelu (uwzględniając osobne limity input/output providera, narzut serializacji, prompt systemowy, tool schemas i multimodal payload). Dodaj `compaction.send.minOutputTokens` z trybem `auto` oraz override per model/provider. W trybie `auto` wartość jest ograniczana przez skonfigurowany output cap i znane limity providera; nie zakładaj sztywno 4096 dla każdego modelu. `input_budget` pozostaje budżetem planowania.
  - **Files:** `one/core/settings_manager.py`, `one/core/agent_session.py`, `one/core/context_budget.py`, `tests/test_compaction.py`
  - **Dependencies:** T002, T003
  - **Acceptance criteria:**
    - Request 117929 przy rzeczywistym limicie 131072 i znanym wsparciu endpointu jest uznany za wysyłalny, z `max_tokens` obliczonym z pozostałego budżetu.
    - Abort z powodu budżetu następuje tylko wtedy, gdy pozostały budżet jest mniejszy niż efektywne `minOutputTokens` albo nie da się wiarygodnie ustalić bezpiecznego limitu.
    - `minOutputTokens` obsługuje `auto` i override; jawna wartość jest walidowana jako int >= 1 i nie może przekraczać limitu providera.
    - Testy obejmują fixed overhead promptu/tool schemas i estymację z marginesem.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py -k sendability`
    - Test z fake providerem: request powyżej `input_budget`, ale poniżej okna, nie kończy tury błędem.

- [x] **T013 — Kompakcja z idle-timeout i thinking off**
  - **Description:** Dla `purpose=compaction` użyj streamingu wewnętrznego z sinkiem albo jawnego timeoutu. Wprowadź osobny idle-timeout oraz maksymalny wall-clock duration. Idle timer resetuje wyłącznie znaczący postęp (np. delta treści), nie heartbeat/puste eventy; maksymalny czas całkowity nie może być wyłączony. Wymuś `thinking=off` i `maxSummaryOutputTokens=1500–2000`. Nie renderuj delty summary ani thinking w UI.
  - **Files:** `one/core/agent_session.py`, `one/core/settings_manager.py`, `one/providers/openai_compatible.py`, `tests/test_compaction.py`
  - **Dependencies:** T002
  - **Acceptance criteria:**
    - Kompakcja nie dziedziczy `thinking_level` użytkownika.
    - Brak jednego sztywnego, zbyt krótkiego timeoutu transportowego; osobny idle watchdog i maksymalny czas całkowity są konfigurowalne oraz testowane.
    - Heartbeat bez postępu nie podtrzymuje operacji w nieskończoność.
    - Test fake streamu z aktywnymi deltami trwającego ponad 150 s nie wpada w idle-timeout, ale test przekroczenia wall-clock kończy operację.
    - Summary nie przekracza `summary.maxOutputTokens`.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py tests/test_provider_payloads.py -k compaction`
    - Test z opóźnionym fake providerem: 150 s bez timeoutu, przy aktywnych delta.

- [x] **T014 — Fallback extractive przy timeout/provider_error/oversize**
  - **Description:** Zdefiniuj jawne mapowanie błędów na fallback. Dla błędów generowania zależnych od modelu (timeout, przejściowy provider/network error, HTTP 5xx, pusty/niepoprawny output, oversize) spróbuj raz `generate_checkpoint(model_enabled=False)`. Nie uruchamiaj fallbacku po `_RunAdmissionError`, `_AbortSignal`, `asyncio.CancelledError` ani po błędzie integralności/storage/commitu; te przypadki muszą zachować stan i zwrócić precyzyjny błąd. Fallback nie może maskować pierwotnego powodu w telemetrii.
  - **Files:** `one/core/agent_session.py`, `one/core/compaction/checkpoint.py`, `tests/test_compaction_v2_failures.py`
  - **Dependencies:** T003, T013
  - **Acceptance criteria:**
    - Timeout/provider 5xx/niepoprawny output nie kończy się `compaction_failed`, jeśli extractive mieści się w budżecie i commit jest bezpieczny.
    - Abort, admission error, anulowanie, błąd integralności i błąd zapisu nadal propagują bez ukrywania przyczyny.
    - W statystykach widoczny jest pierwotny błąd modelu oraz użyty fallback.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction_v2_failures.py -k fallback`

- [x] **T015 — Dynamiczny outgoing max_tokens i brak sztucznego abortu**
  - **Description:** Usunąć abort wynikający wyłącznie z planistycznego `input_budget`. Oblicz `max_tokens = min(generation.maxOutputTokens, provider_output_cap, effective_window - serialized_request_tokens)`. Uwzględnij input/output limits endpointu i nie zakładaj, że każdy provider akceptuje dowolnie małe `max_tokens`. Wyemituj ostrzeżenie z liczbami, gdy dostępny output jest mniejszy niż konfiguracja. Jeśli estymacja jest przybliżona, zachowaj konfigurowalny margines bezpieczeństwa.
  - **Files:** `one/core/agent_session.py`, `one/core/context_budget.py`, `tests/test_compaction.py`
  - **Dependencies:** T012
  - **Acceptance criteria:**
    - Request 117929 + output 13143 jest wysłany, jeśli rzeczywisty limit endpointu i konserwatywna estymacja potwierdzają sendability.
    - Abort tylko gdy pozostały budżet jest poniżej efektywnego minimum lub przekroczono niezależny limit providera.
    - `max_tokens` nigdy nie przekracza limitu modelu/provider output cap.
    - Ostrzeżenie zawiera liczby, źródło estymacji i nie zawiera treści requestu.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py -k oversized_provider_request`

### Phase 3 — Deterministyczna redukcja awaryjna (L5)

- **Objective:** ostatni poziom redukcji nie wymaga modelu; mieści payload w limicie, gdy istnieje bezpieczna granica redukcji, a w przeciwnym razie zwraca jawne `impossible` z diagnostyką.
- **Prerequisites:** T012, T015.
- **Outcome:** brak cichego abortu i brak fałszywej gwarancji dla nierozdzielnych, pojedynczych elementów większych od limitu.
- **Effort / confidence:** M / Medium

- [x] **T020 — Czysty planner `force_truncate`**
  - **Description:** Dodać czysty planner operujący na dokładnie tej projekcji, którą wysyła provider, przyjmujący limity endpointu, estymator payloadu i wymagany output. Zachowuje system prompt, tool schemas wymagane do replay, ostatnią wiadomość użytkownika, aktywny plan, aktywne/pinowane constraints, najnowsze bezpieczne granice tool/native replay oraz `evidenceId`. Stare wyniki narzędzi zastępuje markerem + digest + evidenceId tylko wtedy, gdy evidence istnieje i jest odczytywalne. Nie tnie arbitralnie nierozdzielnych elementów; w razie potrzeby zwraca `impossible`. Nie mutuje wejścia.
  - **Files:** `one/core/compaction/retention.py`, `one/core/compaction/__init__.py`, `tests/test_compaction_retention.py`
  - **Dependencies:** T003, T012
  - **Acceptance criteria:**
    - Dla losowych danych wynik mieści się w budżecie albo zwraca jawne `impossible` z elementem/blokadą, która uniemożliwia redukcję.
    - Mierzy pełny payload (system, narzędzia, wiadomości i narzut) z konserwatywnym marginesem.
    - Nie przecina par native replay ani innych atomowych struktur provider payload.
    - Zachowuje ostatnią wiadomość użytkownika, aktywne constraints, aktywny plan i referencje evidence.
    - Testy obejmują pojedynczą wiadomość/tool result/native payload większy od limitu.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction_retention.py`
    - Property-based test na 1000 syntetycznych historii.

- [x] **T021 — Podłącz `force_truncate` jako L5 po extractive/native**
  - **Description:** Po L1/L2/L3 i ewentualnym, potwierdzonym L4 native fallback uruchom `force_truncate` jako L5. Zastosuj wynik do projekcji requestu; zapisz osobny audytowy rekord/event `strategy=truncate`, `tier=L5`, marker i `elidedEntryIds`/`evidenceIds`. Nie zmieniaj oryginalnych wiadomości ani evidence. Commit metadanych musi być transakcyjny i nie może być warunkiem poprawności samej wysyłki, jeżeli awaria zapisu audytu nie powinna niszczyć requestu.
  - **Files:** `one/core/agent_session.py`, `one/core/session_manager.py`, `tests/test_compaction.py`
  - **Dependencies:** T020
  - **Acceptance criteria:**
    - Po L5 request mieści się, jeśli wszystkie wymagane atomowe elementy mieszczą się w limicie; w przeciwnym razie zwracane jest `impossible` z dokładnym powodem.
    - Trwała historia i evidence są nietknięte; projekcja zawiera markery i resolvable `evidenceIds`.
    - Event/audyt zawiera `strategy=truncate`, `tier=L5` oraz pomiar przed/po.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py -k truncate`

### Phase 4 — Ograniczony wzrost dla tygodni/lat

- **Objective:** rozmiar ledger, evidence, pliku sesji i checkpointów jest ograniczony i rotowany.
- **Prerequisites:** T021.
- **Outcome:** brak nieograniczonego wzrostu i brak O(n²) przy każdym requeście.
- **Effort / confidence:** L / Medium

- [x] **T030 — Ewiction i archiwizacja ledgera ograniczeń**
  - **Description:** Gdy ledger przekracza `constraints.maxTokens`, archiwizuj superseded/nieaktywne wpisy z provenance. Aktywne, bezpieczeństwa-krytyczne i jawnie przypięte przez użytkownika constraints pozostają w kontekście lub w kompaktowej reprezentacji; nie mogą wygasnąć z powodu wieku. Archiwizacja zapisuje trwałe evidence i referencję. Dodaj `constraints.overflowPolicy=archive|fail` oraz klasyfikację `active|superseded|archived`.
  - **Files:** `one/core/compaction/constraints.py`, `one/core/session_manager.py`, `tests/test_checkpoints.py`, `tests/test_compaction.py`
  - **Dependencies:** T021
  - **Acceptance criteria:**
    - Renderowany ledger mieści się w limicie bez usuwania aktywnych/safety-critical constraints; jeśli aktywne constraints same przekraczają limit, zgłaszane jest jawne `invalid_constraints`/`impossible`, nie ciche ucięcie.
    - Zarchiwizowane wpisy są odzyskiwalne przez evidenceId wraz z provenance i statusem.
    - `fail` nadal zgłasza `invalid_constraints`; `archive` nie archiwizuje danych aktywnych.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction.py -k constraints`

- [x] **T031 — Segmentacja i rotacja evidence**
  - **Description:** Podziel sidecar evidence na segmenty po 8 MB z manifestem. `read_evidence` używa indeksu/manifestu. Dodaj `evidence.retentionDays` i `maxSegments`, ale rotacja/TTL obejmuje wyłącznie dane nieprzypięte. Evidence referencjonowane przez aktywny ledger, snapshot, checkpoint, branch lub marker sesji jest pinowane/ref-counted i nie może zostać usunięte. Jeśli dane zostaną wygaszone po zwolnieniu referencji, zwróć jawne `evidenceExpired`.
  - **Files:** `one/core/session_manager.py`, `tests/test_session_manager.py`
  - **Dependencies:** T002
  - **Acceptance criteria:**
    - Zapis działa po przekroczeniu obecnego limitu dzięki segmentacji/rotacji i twardemu globalnemu capowi.
    - Odczyt po evidenceId działa między segmentami i weryfikuje manifest/checksum.
    - Rotacja nigdy nie usuwa pinowanych/aktywnie referencjonowanych danych.
    - Wygasłe/unavailable evidence zwraca jawny błąd/stan, nigdy pustą treść bez ostrzeżenia.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_session_manager.py -k evidence`

- [x] **T032 — Wydajność `build_session_context`**
  - **Description:** Zastąp `insert(0, ...)` w `_get_branch` przez append i `reversed`. Cache snapshotu kluczuj co najmniej aktywnym branch/leaf, wersją historii, providerem/modelem, tool schemas i ustawieniami wpływającymi na projekcję/budżet. Unieważniaj przy append/rewrite/fork/switch branch/tool schema/settings change. Statystyki licz inkrementalnie.
  - **Files:** `one/core/session_manager.py`, `tests/test_session_manager.py`
  - **Dependencies:** T002
  - **Acceptance criteria:**
    - Czas `build_session_context` jest liniowy w liczbie wiadomości.
    - Dwa identyczne wywołania pod rząd nie przeliczają historii, jeśli nie zmienił się żaden element cache key.
    - Cache nie miesza danych pomiędzy branchami ani pomiędzy różnymi konfiguracjami provider/model/tool schemas.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_session_manager.py`
    - Benchmark na 100k wiadomości: < 200 ms.

- [x] **T033 — Snapshot roboczy pliku sesji po kompakcji**
  - **Description:** Po commicie zapisz snapshot zawierający summary, tail, plan, ledger, model/preset, branch/fork metadata, compaction markers, native replay boundary, evidence manifest references i `firstKeptEntryId`. Zapisz snapshot do pliku tymczasowego, flush/fsync, checksum, atomowo podmień manifest; dopiero po potwierdzeniu trwałości archiwizuj/rotuj stary JSONL. Zaimplementuj recovery po SIGINT/ENOSPC między etapami. Load = snapshot + właściwy ogon dla danego branch; brak snapshotu = dotychczasowa ścieżka.
  - **Files:** `one/core/session_manager.py`, `tests/test_session_manager.py`, `tests/test_compaction.py`
  - **Dependencies:** T031, T032
  - **Acceptance criteria:**
    - Restart po kompakcji odtwarza semantycznie identyczny kontekst dla każdego branch/fork, wraz z metadanymi i evidence references.
    - Brak snapshotu nie psuje starych sesji.
    - Awaria w dowolnym punkcie snapshot/manifest/archive pozwala odzyskać poprzedni lub nowy kompletny stan; nigdy stan częściowy.
    - Rozmiar aktywnego pliku jest ograniczony przez snapshot + tail; archiwum ma osobną politykę retencji.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_session_manager.py -k snapshot`
    - Test restartu: zapis, restart, porównanie wiadomości.

- [x] **T034 — Ewiction preimages checkpointów**
  - **Description:** `CheckpointManager` ma ewiction FIFO do `MAX_STORAGE` z licznikiem `evicted`. Nie usuwa aktywnego checkpointu ani checkpointów przypiętych przez aktywną sesję, undo/recovery, snapshot lub branch. Najpierw usuwa wyłącznie nieprzypięte, najstarsze preimages.
  - **Files:** `one/core/checkpoints.py`, `tests/test_checkpoints.py`
  - **Dependencies:** T002
  - **Acceptance criteria:**
    - Po przekroczeniu `MAX_STORAGE` najstarsze preimages są usuwane.
    - Aktywny i referencjonowany checkpoint pozostaje.
    - Jeśli limitu nie da się dotrzymać bez usunięcia przypiętych danych, zapis zwraca jawny `storage_limit` zamiast łamać odwołania.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_checkpoints.py -k evict`

### Phase 5 — TUI i UX

- **Objective:** użytkownik widzi prawdziwą przyczynę i postęp kompaktacji.
- **Prerequisites:** T001, T002.
- **Outcome:** brak mylących komunikatów i 160 s ciszy.
- **Effort / confidence:** M / High

- [x] **T040 — Poprawne komunikaty failure/skip/auto-summary**
  - **Description:** `_write_compaction_result` ma obsługiwać `compaction_failed`, mapować konkretne `skipReason` (`no_safe_reduction`, `oversized_exchange`, `failure_latch`, `busy`, `already_sendable`, `impossible`, `backoff`) i rozróżniać no-op od błędu. Dla `auto` pokazuj krótkie podsumowanie statusu/tieru i opcjonalnie bounded checkpoint summary (np. pierwsze 4 KB) z adnotacją o skróceniu. Nigdy nie pokazuj częściowego summary/model thinking. Dla `manual` zachowaj dotychczasowe zachowanie.
  - **Files:** `one/modes/tui_mode.py`, `tests/test_tui_rendering.py`
  - **Dependencies:** T001
  - **Acceptance criteria:**
    - Każdy `skipReason` ma własny komunikat; `already_sendable` jest informacją/no-op, nie warningiem.
    - `compaction_failed` jest widoczne z powodem i informacją, czy tura została uratowana fallbackiem.
    - Auto pokazuje bounded status/checkpoint, nie surową treść promptu ani pełne summary.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_tui_rendering.py -k compaction`

- [x] **T041 — Event `compaction_progress` i spinner**
  - **Description:** Rdzeń emituje `compaction_progress` z `phase` (`planning|pruning|summarizing|validating|rehydrating|truncating|committing`), `tier`, `elapsedMs`, `attempt`. Facade przepuszcza wyłącznie te pola. Throttle'uj aktualizacje, aby nie powodować render churn. TUI pokazuje status w `#waiting_status`.
  - **Files:** `one/core/agent_session.py`, `one/core/agent_runtime_facade.py`, `one/modes/tui_mode.py`, `tests/test_agent_runtime_facade.py`, `tests/test_tui_runtime_boundary.py`
  - **Dependencies:** T002, T040
  - **Acceptance criteria:**
    - Podczas kompaktacji widać fazę i upływ czasu.
    - Event nie zawiera treści promptu ani summary.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_agent_runtime_facade.py tests/test_tui_runtime_boundary.py -k compaction`

- [x] **T042 — Nie eksponuj thinking ani częściowych wyników modelu**
  - **Description:** Nie dodawaj eventu `compaction_thinking_delta`. Postęp użytkownika ma opierać się na fazach, czasie i tierze z T041, nie na wewnętrznym reasoning ani częściowym checkpoint summary. `thinking=off` pozostaje domyślną i wymuszoną polityką kompaktacji.
  - **Files:** `one/core/agent_session.py`, `one/core/agent_runtime_facade.py`, `one/modes/tui_mode.py`, `tests/test_agent_runtime_facade.py`, `tests/test_tui_rendering.py`
  - **Dependencies:** T013, T041
  - **Acceptance criteria:**
    - Żaden event/UI nie ujawnia thinking, promptu ani delty częściowego summary.
    - Użytkownik nadal widzi fazę, tier i elapsed time.
    - Wyłączenie/odwołanie operacji nie pozostawia otwartego statusu.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_agent_runtime_facade.py tests/test_tui_rendering.py -k compaction`

- [x] **T043 — Panel zdrowia kontekstu**
  - **Description:** Sidebar pokazuje `ledgerUsage`, `evidenceUsage`, `sessionBytes`, `avgGrowthTokensPerTurn`, `consecutiveFailures`, `lastFailure`, `lastTier`; ostrzeżenie przy 70% każdego capa.
  - **Files:** `one/core/tui_runtime_host.py`, `one/modes/tui_mode.py`, `tests/test_tui_rendering.py`
  - **Dependencies:** T031, T033
  - **Acceptance criteria:**
    - Wartości pochodzą z realnych statystyk.
    - Brak wycieku ścieżek i treści.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_tui_rendering.py -k sidebar`

### Phase 6 — Weryfikacja i rollout

- **Objective:** dowieść invariantów i bezpiecznie wydać zmianę.
- **Prerequisites:** wszystkie fazy powyżej.
- **Outcome:** zielone testy, dokumentacja, changelog.
- **Effort / confidence:** M / High

- [x] **T050 — Harness soak i fault injection**
  - **Description:** Harness generujący do 200k wiadomości (30% `toolResult` po 12k znaków) i przepuszczający je przez ladder. Wstrzykiwanie: idle timeout, wall-clock timeout, HTTP 500, błąd auth/quota, ENOSPC, SIGINT podczas snapshot/manifest/archive, restart, zmiana branch/fork i oversized atomowy payload. Asercje INV-P/S/D/B/L/A/R po każdej turze. Mierz request po serializacji/estymacji, nie tylko liczbę message tokens.
  - **Files:** `tests/test_compaction_soak.py`, `scripts/` (nowy runner), `tests/conftest.py` jeśli nodig
  - **Dependencies:** T003, T009, T021, T030, T031, T032, T033, T034
  - **Acceptance criteria:**
    - Każda iteracja kończy się wysyłalnym requestem albo jawnym `impossible` z metrykami i przyczyną atomowej blokady.
    - Brak utraty historii/evidence/branch state po fault injection; po restarcie stan jest poprzedni albo kompletnie nowy.
    - Brak powtarzania tego samego nieudanego tieru dla niezmienionego fingerprintu.
    - Czas preflight nie rośnie kwadratowo; raport zawiera peak RSS, p50/p95 czasu, bytes on disk, tier counts, cache hit rate i rozmiar pełnego payloadu.
  - **Verification (for implementer):**
    - `.venv/bin/python -m pytest -q tests/test_compaction_soak.py`
    - Raport: peak RSS, czas preflight, rozmiary plików, liczba tierów.

- [x] **T051 — Walidacja końcowa i dokumentacja**
  - **Description:** Uruchomić pełny zestaw, ruff i `git diff --check`. Zaktualizować `website/src/content/docs/library/compaction.md`, `reference/settings.md`, `one-config-reference.md` oraz `CHANGELOG.md` (Unreleased) zgodnie z AGENTS.md. Zmianę `one/config.py:VERSION` wykonać wyłącznie, jeśli polityka wydawnicza projektu/AGENTS.md wymaga bumpa w tym PR; nie podbijaj wersji automatycznie w ramach samej implementacji.
  - **Files:** `website/src/content/docs/library/compaction.md`, `website/src/content/docs/reference/settings.md`, `website/src/content/docs/reference/one-config-reference.md`, `CHANGELOG.md`, `one/config.py`
  - **Dependencies:** T050, T042
  - **Acceptance criteria:**
    - `.venv/bin/python -m pytest -q` zielone.
    - `.venv/bin/ruff check .` czyste.
    - `git diff --check` czyste.
    - Dokumentacja opisuje nowe ustawienia, limity providerów, zachowanie `impossible`, pinning evidence i INV.
    - Wersja projektu jest zmieniana zgodnie z repo release policy, a nie domyślnie.
  - **Verification (for implementer):**
    - `scripts/test-changed.sh --base origin/main`
    - Pełny `.venv/bin/python -m pytest -q` przed merge.

## Rollout and rollback

- Rollout: najpierw feature flag `compaction.ladderV3=true`, domyślnie false do zakończenia T050. Włączaj stopniowo (testy, dogfood, mały procent sesji), z telemetry tierów i sendability.
- Rollback: wyłączenie flagi przywraca dotychczasową ścieżkę. Nie usuwaj snapshotów/archiwów podczas rollbacku; starszy kod ma ignorować nieznane, opcjonalne typy audytowe.
- Migracja: niedestrukcyjna i lazy; stare sesje ładują się dotychczasową ścieżką. Przed rotacją musi istnieć zweryfikowany snapshot/manifest.
- Promote to default dopiero po soak, crash-recovery i potwierdzeniu limitów providerów; możliwość wyłączenia poszczególnych tierów pozostaje.

## Risks and mitigations

- **Risk:** Obniżenie `generation.maxOutputTokens` pogarsza jakość odpowiedzi. **Mitigation:** zmiana tylko w gate/min_output; globalny default bez zmian.
- **Risk:** Deterministyczne obcięcie gubi ważny kontekst. **Mitigation:** projekcja-only, marker + evidenceId, pinowanie aktywnych references, jawne `impossible` dla atomowych payloadów.
- **Risk:** Pruning tool results usuwa jedyne źródło ważnego faktu. **Mitigation:** prune tylko po potwierdzeniu durable evidence; digest + evidenceId w projekcji.
- **Risk:** Latch/skip tworzy pętlę lub blokuje ratowanie. **Mitigation:** fingerprint + histereza/backoff, rozdzielenie płatnych prób i bezmodelowych tierów, bounded fallback.
- **Risk:** `min_output` jest za duże lub za małe dla modelu. **Mitigation:** auto/per-model config, respektowanie endpoint caps, testy payloadu i ostrzeżenie.
- **Risk:** Rotacja evidence usuwa aktywne constraints/references. **Mitigation:** pin/refcount i usuwanie tylko nieprzypiętych danych.
- **Risk:** Snapshot pliku sesji psuje stare sesje lub crash recovery. **Mitigation:** temp + fsync + checksum + atomic manifest swap, archiwizacja dopiero po trwałym snapshot; testy SIGINT/ENOSPC.
- **Risk:** Cache zwraca kontekst z innego branch/modelu. **Mitigation:** cache key z branch/version/provider/model/tool schemas/settings oraz pełna invalidacja.
- **Risk:** Soak testy są wolne. **Mitigation:** mark `slow`, uruchamiane nocą; osobne krótkie property/regression tests w CI.

## Open questions / blockers

- Jaki jest rzeczywisty limit input/output dla każdego wspieranego endpointu/provider/modelu i jak dokładnie liczony jest narzut tool schemas/multimodal payload? T002/T003/T012.
- Czy timeout obejmuje SSE idle czy cały wall-clock request? T002/T013.
- Jakie błędy providerowe powinny uruchamiać extractive fallback, a które powinny być traktowane jako konfiguracja/integrity failure? T014.
- Czy istnieje atomowa granica podziału dla każdego typu provider payload/native replay? T020.
- Jak długo przechowywać evidence nieprzypięte i jak zwalniać referencje po usunięciu branch/snapshot? T030/T031.
- Czy native compaction jest potwierdzone dla konkretnego adaptera/endpointu? Pozostaje opcjonalne L4; bez potwierdzenia tier jest pomijany.

## Project acceptance criteria

- [ ] Request, którego pełny payload mieści się w zweryfikowanym limicie endpointu wraz z minimalnym outputem i marginesem estymacji, jest wysyłany; sam `input_budget` nie jest powodem abortu.
- [ ] Jeśli atomiczny payload przekracza limit i nie ma bezpiecznej granicy redukcji, system zwraca jawne `impossible`, nie obcina po cichu danych.
- [ ] Po porażkach modelowych zwykła tura próbuje ograniczonych ścieżek model-free; latch blokuje ponowne płatne próby dla tego samego fingerprintu.
- [ ] Ten sam skip/failure nie uruchamia się ponownie w pętli dla niezmienionego wejścia.
- [ ] `compaction_failed` i każdy `skipReason` mają czytelny komunikat w TUI; UI nie ujawnia thinking ani częściowych promptów/summary.
- [ ] Auto-kompaktacja pokazuje bounded status/checkpoint bez ujawniania wrażliwej treści.
- [ ] Ledger, evidence, plik sesji i checkpointy mają capy; aktywne/pinowane odwołania nie są usuwane przez rotację.
- [ ] Snapshoty są crash-safe, zachowują branch/fork semantics i pozwalają na recovery po SIGINT/ENOSPC.
- [ ] `build_session_context` jest liniowe i cache’owane z poprawną invalidacją.
- [x] Wszystkie INV-P/S/D/B/L/A/R są pokryte testami; soak przechodzi.
- [ ] Pełny suite, ruff i `git diff --check` są zielone; dokumentacja zaktualizowana.
