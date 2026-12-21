# `dev/` — narzędzia lokalne FONE (nie produkcyjne)

Ten katalog zawiera pomocnicze rzeczy do ręcznego testowania serwisu FONE na
localhostzie. **Nic stąd nie trafia do pakietu Pythona ani obrazu Dockera**:
`pyproject.toml` obejmuje wyłącznie `fone*`, a `Dockerfile` kopiuje tylko
`fone/` i `config.json`.

Nie uruchamiaj tego na interfejsie niebędącym loopbackiem.

---

## `dev/chat/index.html` — statyczny klient czatu

Pojedynczy plik HTML + vanilla JS (bez frameworka, bez buildu). Służy do
sprawdzenia „czy da się realnie pogadać” przez API v1: tworzenie sesji,
zlecenie promptu jako joba, polling wyniku, historia wiadomości, sterowanie
turą.

### Uruchomienie FONE

Najprościej — oba procesy naraz (API + serwowana strona), worker to prawdziwy
`one` z `$PATH`:

```bash
bash services/fone/dev/run_local.sh
# api : http://127.0.0.1:8080/health
# chat: http://127.0.0.1:5173/index.html
```

Domyślnie workerem jest **prawdziwy `one`** z `$PATH` (model skonfigurowany w
`data/one-home` — patrz „Model workera”). Tryb bez modelu i bez sieci:
`FONE_FAKE_ONE=1 bash services/fone/dev/run_local.sh` (fake `one`, odpowiedzi
z fikstur, np. zawsze `ok`).

### Model workera (provider + model)

Worker `one` ma własny katalog stanu: `ONE_CODING_AGENT_DIR` =
`services/fone/data/one-home` (ignorowany przez gita, poza pakietem i obrazem).
Provider i model utrwalone w dwóch plikach:

`data/one-home/settings.json`

```json
{ "defaultProvider": "llama.cpp", "defaultModel": "qwen4-iq3s" }
```

`data/one-home/models.json`

```json
{ "providers": { "llama.cpp": [ { "id": "qwen4-iq3s", "url": "http://192.0.2.1:8089" } ] } }
```

(`192.0.2.1` to adres dokumentacyjny z RFC 5737 — pod adres swojego serwera modelu.)

Co realnie decyduje o działaniu:

- **`url` to katalog główny serwera, bez `/v1`** — adapter llama.cpp sam dokleja
  `/v1/chat/completions` (oraz `/v1/models`, `/props`). Wpisanie `…/v1` daje 404.
  Adres z `/v1` (jak w dokumentacji OpenAI-compatible) to adres dla klienta, nie baza dla `one`.
- `url` w `models.json` wygrywa z envem; bez `url` baza bierze się z
  `LLAMA_CPP_BASE_URL` (domyślnie `http://127.0.0.1:8080`).
- `llama.cpp` i `ollama` nie potrzebują klucza; pozostali providerzy: `auth.json`
  w katalogu workera albo `--api-key` / `LLAMA_CPP_API_KEY` / `STRATA_API_KEY`.
- Zmiana tych plików nie wymaga restartu FONE — `one` czyta je przy starcie
  swojego procesu (restart workera: idle `FONE_IDLE_TIMEOUT` albo usunięcie sesji
  i `Nowa sesja`).
- Bez edycji plików: `LLAMA_CPP_BASE_URL=http://192.0.2.1:8089 bash services/fone/dev/run_local.sh`
  (worker dziedziczy środowisko skryptu).

Którego modelu realnie użyto — transkrypt joba:

```bash
JOB=$(curl -s "http://127.0.0.1:8080/v1/jobs?limit=1" | jq -r '.jobs[0].job_id')
curl -s "http://127.0.0.1:8080/v1/jobs/$JOB?include_transcript=true" \
  | jq -r '.transcript[] | select(.type=="message_end" and .message.role=="assistant") | .message | "\(.provider) \(.model)"'
# np.: llama.cpp qwen4-iq3s
```

Ten sam katalog stanu poza FONE:

```bash
ONE_CODING_AGENT_DIR="$PWD/services/fone/data/one-home" one --print "jedno zdanie o Warszawie"
```

Ręcznie (prawdziwy FONE z lokalnym `one` na `$PATH`), bez kluczy API i tylko na loopbacku:

```bash
cd services/fone
FONE_API_KEYS= FONE_ONE_VERSION= FONE_RATE_LIMIT_DEFAULT=0 FONE_RATE_LIMIT_PROMPTS=0 \
FONE_LOG_FORMAT=text \
FONE_CORS_ORIGINS=http://127.0.0.1:5173,http://localhost:5173 \
ONE_CODING_AGENT_DIR="$PWD/data/one-home" \
./.venv/bin/python -m fone.main
```

`FONE_CORS_ORIGINS` jest wymagany, bo strona działa z innego originu niż API
(puste CORS = przeglądarka zablokuje żądania). Alternatywa bez CORS: serwować
stronę z tego samego originu co API. `FONE_ONE_VERSION=` wyłącza bramę wersji
workera (przydatne, gdy lokalne `one` ma inną wersję niż pin obrazu).

### Uruchomienie strony

```bash
python3 -m http.server 5173 --directory services/fone/dev/chat
# przeglądarka: http://127.0.0.1:5173/index.html
```

(`run_local.sh` robi to samo w tle).

### Użycie

| Element | Co robi |
|---|---|
| `Base URL` | adres FONE; domyślnie `http://127.0.0.1:8080` (zapis w localStorage) |
| `Bearer key` | puste = auth wyłączony; inaczej `Authorization: Bearer …` |
| `Nowa sesja` | `POST /v1/sessions` z `{"name":"dev-chat"}` |
| `Sesje` | `GET /v1/sessions` — lista do przełączania |
| `Wyślij` / Enter | `POST /v1/sessions/{id}/prompts` z `{"message": …}` i `Idempotency-Key` (UUID) |
| `Follow-up` | `POST /v1/sessions/{id}/follow-up` |
| `Steer` | `POST /v1/sessions/{id}/steer` (aktywne tylko gdy job trwa) |
| `Abort` | `POST /v1/jobs/{id}/abort`, a bez joba `POST /v1/sessions/{id}/abort` |
| `Historia sesji` | `GET /v1/sessions/{id}/messages` |
| Shift+Enter | nowa linia w polu wiadomości |
| „Surowe odpowiedzi API” | `<details>` z ciałem odpowiedzi i transkryptem joba |

FONE v1 **nie streamuje tokenów**: UI co sekundę odpytuje `GET /v1/jobs/{id}`
i wyświetla linie statusu (`queued`, `running`, …) aż do statusu końcowego
(`succeeded`, `failed`, `timeout`, `aborted`, `interrupted`, `awaiting_input`),
potem odpowiedź agenta lub błąd.

### Co widać przy typowej rozmowie

```
SYSTEM  FONE 1.0.3 · sesji w rejestrze: 1
TY      odpowiedz jednym slowem: ok
STATUS  status: running · events: 0 → succeeded
AGENT   ok
```

Z `FONE_FAKE_ONE=1` (fake `one`) odpowiedź agenta jest z góry ustalona — to test
transportu, nie modelu. Z prawdziwym `one` (domyślnie) treść zależy od providera:
job może skończyć się jako `succeeded`, a w odpowiedzi znajdzie się komunikat o
braku dostępu do modelu (np. `Provider/model unavailable …`) — to stan
workera/ONE, nie błąd HTTP. Który model realnie odpowiedział, widać w transkrypcie
joba (patrz „Model workera”).

### Rozwiązywanie problemów

| Objaw | Przyczyna |
|---|---|
| `Address already in use` (8080 lub 5173) | inny instans trzyma port. `run_local.sh` sprawdza to przed startem i wypisuje, kto go trzyma. Zatrzymaj ten proces (`ss -tlnp 'sport = :8080'` → `kill <pid>`) albo zmień porty razem: `FONE_PORT=18080 CHAT_PORT=5273 bash services/fone/dev/run_local.sh` (`FONE_CORS_ORIGINS` jest ustawiany pod `CHAT_PORT`) |
| `Fetch do … nieudany: NetworkError … (CORS?)` | brak `FONE_CORS_ORIGINS` dla originu strony albo inny port |
| `422 validation: … JSON decode error` | żądanie bez `Content-Type: application/json` lub ciało niebędące JSON-em (FONE parsuje ciało tylko dla JSON-owego Content-Type) |
| `409 conflict` przy `steer`/`follow-up`/`abort` | brak żywego workera sesji — worker startuje przy pierwszym `Wyślij` (lub przy historii, gdy sesja ma zapisany `session_path`) |
| `409 worker_unavailable` przy `steer`/`follow-up`/`abort` | worker tej sesji jest w stanie `DEAD` (wyczerpane próby restartu); komunikat błędu ma ogon stderr procesu, czyli prawdziwą przyczynę |
| `429` | rate limit — `FONE_RATE_LIMIT_*=0` lokalnie |
| `413` | `FONE_MAX_MESSAGE_BYTES` (domyślnie 32768) |
| worker nie startuje | `one` na `$PATH`, `ONE_CODING_AGENT_DIR`, brama `FONE_ONE_VERSION` |
| job `failed` / `worker_unavailable`, komunikat `Worker dead after N attempts (last process stderr: ...)` | worker tej sesji wyczerpał próby restartu nadzorcy (`SessionWorker.max_restarts`, domyślnie 5, bez klucza env). Restart instancji **nie jest potrzebny**: następny `Wyślij` na tej sesji podmienia martwego workera na świeży proces. Trzeba naprawić przyczynę z `error.message` (zwykle plik JSONL sesji — dwa następne wiersze). Jeśli przyczyna nie znika, worker znowu padnie po `max_restarts` |
| odpowiedź agenta `Provider/model unavailable: llama.cpp/local` | sesję obsłużył wcześniej **fake** `one` (`FONE_FAKE_ONE=1`), który dopisał wiersze `assistant` z modelem `local`. Prawdziwy `one` przy wznowieniu odtwarza model z historii, a `local` nie istnieje u providera. Rozwiązanie: `Nowa sesja`, albo usunięcie z pliku sesji wierszy `type=message` o `role=assistant` z `"model": "local"` (z kopią zapasową) i restart instancji FONE, żeby worker spawnował się od nowa |
| `KeyError: 'id'` w `error.message` / logu workera, worker umiera przy starcie | plik sesji ma nagłówek `version: 4` i dopisane wiersze bez `id`/`type`/`timestamp` (np. dopisane przez fake `one`, który celowo pisze uproszczony format: `persist({"role": …, "message": …})` w `tests/fake_one.py` — bez nagłówka sesji i bez pól ONE). Loader ONE ≥ 0.1.179 naprawia takie wiersze przy odczycie (github.com/noxgle/one/issues/58). Naprawa ręczna: usuń wiersze bez `id`, zostawiając pierwszy wiersz nagłówka (z kopią zapasową), albo `Nowa sesja` |

Testy automatyczne FONE (`scripts/test.sh fone`, `scripts/test.sh fone-rpc`) nie
używają tego pliku i nie wymagają przeglądarki.
