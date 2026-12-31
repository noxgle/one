# Inwentarz komend i zdarzeń RPC ONE–FONE (task T005)

Kontrakt między `fone` a `one --mode rpc`. Źródła: `fone/models.py`,
`fone/rpc_bridge.py`, `fone/worker.py`, `fone/api_session_control.py`,
fixture'y `tests/fixtures/rpc/` oraz `one/modes/rpc_mode.py` /
`one/modes/rpc_types.py` po stronie ONE.

Zmiana którejkolwiek z kolumn „Odpowiedź” albo „Zdarzenia” jest zmianą
kontraktu: wymagane są testy `tests/test_rpc_contract*.py` (T040) i decyzja
odnośnie numeracji protokołu (T043).

## Ramki protokołu (JSON-lines)

| Ramka | Kierunek | Pola | Uwagi |
|---|---|---|---|
| komenda | FONE → ONE | `id`, `type`, pola właściwe typowi | jedna linia JSON na stdin |
| `response` | ONE → FONE | `id`, `type:"response"`, `command`, `success`, `data` \| `error` | `id` = `id` komendy; jedyny nośnik korelacji |
| zdarzenie sesji | ONE → FONE | `type`, `requestId?`, pola właściwe typowi | **bez `id`** — korelacja wyłącznie przez `requestId` |
| `prompt_error` | ONE → FONE | `type:"prompt_error"`, `requestId`, `error` | kanał błędu asynchronicznego; rozwiązuje barierę `wait_for_idle` |
| `done` | ONE → FONE | `type:"done"` | EOF / zamknięcie sesji |

Reguły mostu (`fone/rpc_bridge.py`): routing po `type`; `extra="allow"` w
modelach — nieznane pola nie powodują błędu parsowania; nieznane `type` trafia
do transkryptu jako `SessionEvent`. `fone_rpc_unparseable_total` liczy linie
nieparsowalne.

## Komendy wysyłane przez FONE

| Komenda | Pola żądania | Odpowiedź | Zdarzenia po niej | Gdzie w FONE | Pokrywający test |
|---|---|---|---|---|---|
| `prompt` | `id`, `message`, `attachments?` | `response{command:"prompt", data:{result:"ok"}}` (akceptacja) | `agent_start`, `turn_start`, `assistant_text`, `tool_*`, `turn_end`, `agent_end` | `rpc_bridge.run_prompt`, `main.py` (legacy `/prompt`) | `test_rpc_contract_commands.py::test_prompt_barrier_uses_wait_for_idle_and_get_last_assistant_text`, `::test_prompt_with_attachments_is_forwarded`, `test_prompt_barrier.py` |
| `wait_for_idle` | `id` tylko | `response{command:"wait_for_idle", success}` | — (bariera ukończenia tury) | `rpc_bridge.run_prompt` (barrier `{request_id}:barrier`) | `::test_prompt_barrier_uses_wait_for_idle_and_get_last_assistant_text` |
| `get_last_assistant_text` | `id` tylko | `response{data:{text}}` | — | `rpc_bridge.run_prompt` (`{request_id}:text`) | j.w. (asercja `result_text`) |
| `get_state` | `id` tylko | `response{data:{sessionId, sessionFile, messageCount, model, ...}}` | — | `worker.py` (`:state`, `:ping`) — liveness i ścieżka sesji | `::test_get_state_shape_and_liveness_fields`, `test_worker.py` |
| `get_messages` | `id` tylko | `response{data:{messages:[...]}}` | — | `worker.py` (`:messages`) | `::test_get_messages_returns_messages_list` |
| `get_pending_questions` | `id` tylko | `response{data:{questions:[...]}}` | — | `worker.py` (`:questions`) → `GET /v1/sessions/{id}/pending-questions` | `::test_get_pending_questions_returns_questions_list` |
| `steer` | `id`, `message` | `response{command:"steer", success}` | `queue_update{steering:[...], followUp:[...]}` | `worker.steer` → `POST /v1/sessions/{id}/steer` | `::test_steer_and_follow_up_answer_and_emit_queue_update` |
| `follow_up` | `id`, `message` | `response{command:"follow_up", success}` | `queue_update` | `worker.follow_up` → `POST /v1/sessions/{id}/follow-up` | j.w. |
| `abort` | `id` | `response{command:"abort", success}` | `turn_end{aborted:true}` | `rpc_bridge.send_abort_nowait`, `worker.abort` | `::test_abort_is_answered_and_correlated`, `test_worker.py` |
| `get_protocol_info` | `id` tylko | `response{data:{protocolVersion, minProtocolVersion, maxProtocolVersion, oneVersion, capabilities:[...]}}` | — | `worker._query_protocol_info` (best-effort po pingu liveness) → log, `GET /status.protocol`, `GET /metrics` | `test_protocol_handshake.py` (T043) |

## Opcjonalne komendy grafowe (Task DAG / execution tree, T021–T023)

FONE nie przechowuje ani nie oblicza własnej kopii DAG. Komendy grafowe są
**opcjonalne**: nie należą do `FONE_REQUIRED_COMMANDS`, więc starszy ONE bez
tych capabilities nadal przechodzi handshake jako `ok` dla standardowych
endpointów. Capabilities z `get_protocol_info` są sprawdzane w workerze;
brak komendy zwraca jawny błąd `feature_unavailable` (HTTP 503), nie pusty graf.

| Komenda | Pola żądania | Odpowiedź (data) | Endpoint FONE |
|---|---|---|---|
| `get_task_graph` | `id`, `graphId?` | `{available, graphId, session_id, title, revision, taskCount, dependencyCount, statusCounts}` | — (wewnętrzny podgląd) |
| `get_task_graph_page` | `id`, `graphId?`, `offset?`, `limit?`, `revision?` | `{available, graphId, revision, offset, nextOffset, totalTasks, stale, tasks[], dependencies[], states{}}` | `GET /v1/jobs/{job_id}/task-graph`, `GET /v1/runs/{run_id}/task-graph` |
| `cancel_task` | `id`, `graphId`, `taskId` | `{accepted, graphId, taskId}` | `POST /v1/runs/{run_id}/tasks/{task_id}/cancel` |
| `resume_task` | `id`, `graphId`, `taskId`, `resumeId?` | `{accepted, scheduled, dispatched, idempotent?, graphId, taskId, resumeId?, status?, reason?, willDispatch?}` | `POST /v1/runs/{run_id}/tasks/{task_id}/resume` |
| `run_tree_page` | `id`, `offset?`, `limit?` | strona węzłów bieżącego/ostatniego runu | `GET /v1/jobs/{job_id}/execution-tree` (bez `one_run_id`) |
| `run_history_page` | `id`, `runId`, `offset?`, `limit?` | strona historycznego runu | `GET /v1/runs/{run_id}/execution-tree`, `GET /v1/jobs/{job_id}/execution-tree` (z `one_run_id`) |

Historia używa `run_history_page` dla konkretnego `runId` — `run_tree_page`
czyta tylko bieżący/ostatni run i nie jest zamiennikiem odczytu historycznego.

Live update (T023): zdarzenia `task_ready`, `task_started`, `task_progress`,
`task_completed`, `task_failed`, `task_blocked`, `task_interrupted` oraz
`agent_start`/`agent_end` z polem `runId` są pushowane istniejącym kanałem
`on_event` w trakcie tury i zapisywane w `job_events`. Worker nie odpytuje
`get_task_graph`/`run_tree_page` przez `send_command()` podczas aktywnego
`run_prompt()` (lock workera jest zajęty). `JobManager` mapuje `job_id` na
`one_run_id` (z `agent_start.runId`) i `graph_id` (z `task_*.graphId`)
wyłącznie z jawnych zdarzeń, nigdy z `session_id`; duplikat nie nadpisuje
ustalonego mapowania. Snapshot po zakończeniu joba może użyć zwykłego
`send_command()`.

## Komendy zbriefowane w planie, których FONE nie wysyła

| Komenda | Status w FONE | Uwaga |
|---|---|---|
| `answer_question` | zdefiniowana w `models.RpcCommand` (`question_id`, `answer`), **nigdzie nie wysyłana** | brief wymienia ją obok `get_pending_questions`; FONE wystawia tylko odczyt `GET /v1/sessions/{id}/pending-questions`. Odpowiedź na pytanie użytkownika to follow-up roadmapowy FONE — brak testu, bo brak użycia. |
| `new_session`, `switch_session`, `import_session`, `fork` | nieużywane | FONE zarządza sesjami własną bazą SQLite + osobnym procesem `one` na sesję (`worker.py`); przełączanie sesji wewnątrz procesu ONE nie jest używane. Rejestracja `session_created`/`session_switched` w `SessionEvent` jest tylko odbiorem. |
| zatwierdzanie/odrzucanie narzędzi (`approvalId`) | **obsługiwane od sekcji 19** | `get_pending_approvals` i `approval_resolve` są opcjonalnymi capabilities; endpointy `GET /v1/sessions/{id}/pending-approvals` i `POST /v1/sessions/{id}/approvals/{approvalId}/resolve` delegują do ONE bez własnej kolejki. `tool_approval_request` jest odbierany jako zdarzenie sesji; odpowiedź jest skorelowana przez `approvalId`/`epoch`. |
| `streamingBehavior` (pole `prompt`) | nieużywane | `prompt` jest wysyłany bez tego pola; FONE nie strumieniuje tur v1 (polling jobów), a legacy `/prompt/stream` mapuje zdarzenia SSE z transkryptu. Zostawione jako jawny follow-up, nie jako ukryte założenie. |

`ask_user` a `tool_approval_request`: dwa osobne mechanizmy briefu. FONE używa
`ask_user` wyłącznie jako zdarzenie sesji (`ask_user`) do wystawienia
`pending-questions`; `tool_approval_request` jest obsługiwany przez osobne,
opcjonalne endpointy approval (sekcja 19) i nigdy nie jest rozstrzygany przez
`answer_question` ani `answer_parent_input`.

Strumień SSE (opcjonalny, T029): `GET /v1/jobs/{job_id}/events` czyta wyłącznie
ścieżkę push `job_events` (bez RPC i bez locka workera). Ramka ma `id:` = numer
sekwencji zdarzenia, `event:` = typ zdarzenia i `data:` = ten sam JSON co w
transkrypcie; `after_seq` / `Last-Event-ID` wznawiają od podanej sekwencji, a
`types=a,b` filtruje typy. Strumień kończy się po statusie terminalnym joba
albo po `max_seconds` (domyślnie 30 s). Jest addytywny względem `GET /v1/jobs`.

Gwarancje i retencja (T044/T045/T058/T060):

- subskrybent jest rejestrowany **przed** odczytem historii, a każda ramka niesie
  trwały `id:` z licznika joba — zdarzenie powstałe w trakcie replayu trafia do
  klienta dokładnie raz (bez luki i bez duplikatu);
- transkrypt joba jest ograniczony bajtowo. Po przekroczeniu limitu zdarzenia
  nadal idą na żywo, ale nie są już zapisywane, więc reconnect odtwarza tylko
  zachowany prefiks;
- pierwsza ramka to `event: stream_meta` z `historyTruncated`,
  `persistedEvents`, `earliestSeq`/`latestSeq` i `replayUnavailable` (true, gdy
  `Last-Event-ID`/`after_seq` wskazuje poza zachowany zakres).
  `Last-Event-ID` to kursor „replay w zachowanym zakresie", nie gwarancja pełnej
  historii; do niezawodnego śledzenia potrzebny jest osobny trwały log zdarzeń
  (wariant B — backlog). Limit transkryptu konfiguruje `FONE_MAX_TRANSCRIPT_BYTES`.

## Błędy, EOF i awarie

| Przypadek | Ramka / efekt | Pokrywający test |
|---|---|---|
| błąd tury | `prompt_error{requestId,error}` → status `failed`, `error` w wyniku, brak `result_text` | `::test_prompt_error_event_shape_and_job_status` |
| komenda nieznana | `response{success:false, error}` | `::test_unknown_command_is_reported_as_failed_response` |
| komenda odrzucona przez agenta | `response{success:false, error}` | `::test_failed_command_reports_error_frame` |
| śmierć subprocessu | `ProcessDiedError` / `TimeoutError`, `exit_event` ustawiony | `::test_process_death_raises_process_died_error`, `test_bridge_death.py` |
| EOF na stdin | zamknięcie procesu, `exit_event` ustawiony | `::test_eof_closes_the_bridge_without_hanging` |
| linia nieparsowalna | licznik `fone_rpc_unparseable_total`, `unparseable_count` | `test_unparseable_line.py`, `scripts/docker_smoke.sh` |
| wersja `one` spoza pinu | worker nie startuje, `/ready.process_pool=false`, jeden zredagowany log | `test_one_version.py` (ADR-M03, T042) |
| `get_protocol_info`: build bez komendy | werdykt `unsupported` (log, `/status.protocol`, `/metrics`); **endpointy bez zmian**, worker startuje | `test_protocol_handshake.py::test_worker_survives_one_without_handshake` |
| `get_protocol_info`: wersja poza zakresem | werdykt `mismatch` (j.w.); worker startuje | `::test_worker_survives_protocol_version_mismatch` |
| `get_protocol_info`: `success:false`, timeout, brak `data` | werdykt `unsupported` (j.w.) | `::test_worker_handshake_without_usable_answer_does_not_break_startup`, `::test_worker_handshake_timeout_is_swallowed` |

## Handshake protokołu (T043, addytywny)

`get_protocol_info` (bez pól poza `id`) zwraca `data.protocolVersion` (int, dziś
`1`), `minProtocolVersion`/`maxProtocolVersion`, `oneVersion` (release ONE) i
`capabilities` (posortowany zbiór nazw komend). FONE odpytuje ją **raz**,
best-effort, po pingu liveness (`get_state`) i **po** bramie `--version`
(ADR-M03/T042 jest oceniana na początku `worker.start()`), nigdy w strumieniu
`prompt`:

- werdykty (`fone/protocol_handshake.py`): `ok`, `mismatch` (niedopasowany zakres
  wersji lub brak wymaganej komendy), `unsupported` (brak komendy albo odpowiedź
  bez wartości), `not_queried` (handshake jeszcze nie biegł — stan procesu przed
  pierwszym odpytaniem), `disabled`
  (`FONE_PROTOCOL_HANDSHAKE=false`);
- raportowanie: log `fone.protocol_handshake` (max 3 razy na identyczny werdykt,
  `WARNING` dla `mismatch`/`unsupported`), pole `protocol` w legacy `GET /status`,
  linie `/metrics`: `fone_protocol_handshake_info`, `fone_one_protocol_state`,
  `fone_protocol_handshake_total{state=…}`, `fone_one_protocol_version` i
  `fone_protocol_handshake_age_seconds` (te dwie tylko, gdy handshake realnie
  biegł);
- **brak blokady**: żaden werdykt nie zmienia startu workera, `/ready`, endpointów
  `/v1/*` ani kolejności komend FONE; o starcie decyduje nadal brama `--version`
  (ADR-M03/T042, bez zmian). `/metrics` tylko renderuje zapamiętany werdykt — nie
  wykonuje żadnego RPC.

`FONE_PROTOCOL_HANDSHAKE=false` wyłącza odpytywanie (werdykt `disabled`, zero
RPC);
`FONE_PROTOCOL_TIMEOUT` (domyślnie 10 s, zakres 0.1–60) to limit czasowy całego
handshake'u (deadline obejmuje zapis komendy i odpowiedź); `FONE_SUPPORTED_PROTOCOL_VERSION`
(dziś `1`) i
`FONE_REQUIRED_COMMANDS` to wspierana wersja ramki oraz minimalny zbiór komend,
bez których FONE nie może działać.

`fone_protocol_handshake_total` sumuje oceny w życiu procesu, a zapamiętany
werdykt (`/status.protocol`, `fone_one_protocol_state`) opisuje **ostatniego**
ocenionego workera — niedopasowanie znika z gauge po udanym resecie, ale pozostaje
w liczniku i w logu.

## Wersje aplikacji a zgodność wire protocol

Wersja `one-agent` (`one/config.py:VERSION`), wersja FONE (`fone.__version__`)
i wersja JSON-lines RPC (`FONE_SUPPORTED_PROTOCOL_VERSION`) są trzema osobnymi
wartościami. `get_protocol_info` porównuje zakresy protokołu, a nie numery wydań
aplikacji. `mismatch` i `unsupported` są obecnie diagnostyczne: nie blokują
startu workera ani standardowych endpointów. Brak capability z
`FONE_REQUIRED_COMMANDS` oznacza, że handshake nie może potwierdzić pełnej zgodności;
brak capability opcjonalnej wyłącza tylko zależną funkcję (kontrolowany
`feature_unavailable`). Niezgodny numer protokołu powinien być traktowany jako
sygnał do operatora; nie zmienia automatycznie stanu startu w aktualnej polityce.

`FONE_ONE_VERSION` jest osobnym, opcjonalnym **dokładnym** pinem wersji aplikacji,
nie negocjacją protokołu. Obraz FONE budowany z tego samego commitu zachowuje pin
`ONE_AGENT_VERSION == one/config.py:VERSION` i przekazuje go jako
`FONE_ONE_VERSION`, aby odrzucić niezamierzony mixed build. W niezależnych
instalacjach i upgrade'ach administrator może pozostawić `FONE_ONE_VERSION`
puste; wtedy handshake/capabilities raportują zgodność, a niezgodność wersji
aplikacji sama w sobie nie blokuje startu. Przed takim upgrade'em operator musi
uruchomić RPC contract suite i potwierdzić wymagane capabilities. Aktualny
handshake nie egzekwuje minimalnej wersji aplikacji ani macierzy wspieranych
wydań — nie należy przedstawiać go jako gwarancji kompatybilności wszystkich
starszych/nowszych kombinacji.

Wydania są niezależne: ONE taguje się jako `vX.Y.Z`, FONE jako `fone-vX.Y.Z`.
Tag ONE uruchamia tylko root release workflow, tag FONE tylko workflow FONE;
`one-agent` nie jest zależnością Pythonową FONE. Sama zmiana pakietu FONE nie
wymaga bumpa/tagu ONE i odwrotnie.

## Weryfikacja spójności tego dokumentu

- `tests/test_rpc_contract_commands.py::test_command_catalog_is_covered_by_this_module`
  wylicza katalog komend i FAILuje, gdy komenda z tabeli nie ma testu.
- Tabela musi odpowiadać `grep -n '"type": "' fone/*.py` (typy komend wysyłanych).
- `tests/test_protocol_handshake.py::test_documented_handshake_states_match_the_module`
  i `::test_documented_metric_names_match_the_module` porównują sekcję handshake'u
  tego dokumentu z `HANDSHAKE_STATES` i `HANDSHAKE_METRIC_NAMES` — lista nazw w
  dokumencie nie może dryfować od kodu (review T043).


## Polityka subagentów, mediacja pytań i approval (sekcja 19)

FONE pozostaje wyłącznie adapterem REST: nie utrzymuje własnej kopii
`SubagentPolicy`, kolejki `request_parent_input` ani stanu approval. Wszystkie
odczyty i zapisy idą przez nowe opcjonalne komendy RPC ONE, wykrywane w
handshake (`FONE_OPTIONAL_POLICY_COMMANDS`, `FONE_OPTIONAL_APPROVAL_COMMANDS`).
Brak tych capabilities nie blokuje workera ani standardowych endpointów; nowe
endpointy zwracają wtedy kontrolowany status `feature_unavailable` (503).

| Komenda RPC ONE | Payload | Odpowiedź `data` | Endpoint FONE |
| --- | --- | --- | --- |
| `get_subagent_policy` | — | `enabled`, `effectiveEnabled`, `processCapabilityEnabled`, `settingsEnabled`, `runEnabled`, `hardDisabled`, `pausedReason`, `dispatchPaused`, `source` | `GET /v1/sessions/{id}/subagent-policy` |
| `set_subagent_policy` | `enabled`, `scope` (`global`/`run`) | jak wyżej | `PUT /v1/sessions/{id}/subagent-policy` |
| `get_pending_parent_inputs` | — | `requests[]` (`requestId`, `taskId`, `attemptId`, `graphId`, `question`, ...) | `GET /v1/sessions/{id}/pending-parent-inputs` |
| `answer_parent_input` | `requestId`, `answer`, `cancelled`, `resolution` | `accepted`, `requestId`, `idempotent`, `status`, `resolution`, `answeredBy` | `POST /v1/sessions/{id}/parent-inputs/{requestId}/answer` |
| `get_pending_approvals` | — | `approvals[]` z `approvalId`, `tool`, `origin`, `sessionId`, `taskId`, `attemptId`, `graphId`, `runNodeId`, `subagent` | `GET /v1/sessions/{id}/pending-approvals` |
| `approval_resolve` | `approvalId`, `approved`, `reason`, `epoch` | `accepted` | `POST /v1/sessions/{id}/approvals/{approvalId}/resolve` |

`answer_parent_input` i `approval_resolve` omijają lock aktywnego promptu
(analogicznie do `cancel_task`), więc odpowiedź dociera do ONE także w trakcie
tury. `get_pending_parent_inputs` jest odczytem po zdarzeniach push w
istniejącym kanale zdarzeń; nie odpytuje aktywnego promptu przez lock.
`answer_parent_input` nigdy nie zatwierdza narzędzia, a `answer_question` nigdy
nie rozstrzyga approval. `source` polityki (`enabled`, `settings`, `run`,
`process_capability`) pozwala odróżnić twarde `--no-subagents` od wyłączenia
ustawieniem lub zakresem runa.
