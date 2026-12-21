# RUNBOOK.md — procedury awaryjne fone

Runbook dla operatora. Cztery główne scenariusze z komendami „kopiuj-wklej”:
wiszący job, crash-loop workera, pełny wolumen i rotacja klucza API.
Dodatki: restart przy aktywnym jobie, restore backupu, rollback obrazu,
błąd konfiguracji / uszkodzenie DB.

> Semantyka: FONE **nie deklaruje exactly-once**. Restart lub crash pracy agenta
> kończy się stanem `interrupted` (brak automatycznego ponowienia). SQLite + jeden
> wolumen = **jedna replika**: wiele instancji FONE na tej samej bazie nie jest
> wspierane.

> Zasady: najpierw diagnoza, potem działanie. **Nie** wykonuj `docker compose down -v`
> bez backupu — to usuwa wolumen z sesjami, jobami, workspace'ami i `one-home`.

## Szybka ściąga

```bash
# Ustaw raz w swojej sesji shell:
export BASE=http://127.0.0.1:8080
export FONE_API_KEY='...'
export AUTH="Authorization: Bearer $FONE_API_KEY"

docker compose ps
docker compose logs --tail=200 fone
curl -s "$BASE/health"
curl -s -H "$AUTH" "$BASE/ready" | jq .
curl -s -H "$AUTH" "$BASE/metrics" | grep -E 'fone_(worker_restarts|queue_depth|jobs)'
```

Nazwy domyślne: kontener `fone`, wolumen `fone-data`, katalog danych `/data`.
Jeśli używasz `FONE_CONTAINER_NAME` / `FONE_VOLUME_NAME`, podstaw własne.

---

## Scenariusz 1: wiszący job

### Objawy

- `GET /v1/jobs/{id}` długo pokazuje `running` (lub `queued` bez postępu).
- Klient nie dostaje wyniku; rosnąca `fone_queue_depth`.
- Brak nowych eventów w transkrypcie joba.

### Diagnoza

```bash
# 1) Joby w toku.
curl -s -H "$AUTH" "$BASE/v1/jobs?status=running" | jq .

# 2) Szczegóły i transkrypt wybranego joba.
JOB=<job_id>
curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB?include_transcript=true" | jq .

# 3) Logi skorelowane po job_id.
docker compose logs --since=30m fone | grep "$JOB"

# 4) Czy proces one żyje?
docker compose exec fone ps -ef | grep '[o]ne' || true

# 5) Stan kolejki i workerów.
curl -s -H "$AUTH" "$BASE/metrics" | grep -E 'fone_(queue_depth|jobs|worker_restarts)'
```

Sprawdź, czy job nie przekroczył `FONE_JOB_WALLCLOCK_MAX` (domyślnie 1800 s).
Po przekroczeniu manager sam wysyła abort i oznacza job jako `timeout`.

### Działanie

```bash
# 1) Miękkie przerwanie joba (best-effort; nie zabija procesu one).
curl -s -X POST -H "$AUTH" "$BASE/v1/jobs/$JOB/abort" | jq .

# 2) Odczekaj 10–30 s i sprawdź status.
sleep 15
curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB" | jq '.status, .error'

# 3) Jeśli nadal running — przerwij turę na sesji.
SID=<session_id>
curl -s -X POST -H "$AUTH" "$BASE/v1/sessions/$SID/abort" | jq .

# 4) Ostateczność: restart kontenera (zabija procesy one; joby running → interrupted).
docker compose restart fone
```

Po restarcie:

```bash
docker compose ps
curl -s -H "$AUTH" "$BASE/ready" | jq .
curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB" | jq '.status'   # interrupted
```

Wyślij nowy, krótki prompt na tej samej sesji i sprawdź, czy kończy się `succeeded`.
Jeśli problem wraca na tym samym promptcie, upraszczaj treść / zmniejsz rozmiar
kontekstu; jeśli na wszystkich — sprawdź providera modelu i logi `one`.

### Weryfikacja

- Nowy job przechodzi `queued → running → succeeded`.
- `fone_queue_depth` spada.
- Brak nowych `fone_worker_restarts_total` w ciągu 10 min.

### Eskalacja

Zbierz: `job_id`, `session_id`, fragment logów, `docker compose exec fone one --version`,
ostatnie 200 linii logów. Jeśli abort nie działa konsekwentnie — otwórz problem
z etykietą `abort`; restart kontenera jest obejściem, nie rozwiązaniem.

---

## Scenariusz 2: crash-loop workera

### Objawy

- Joby kończą się `failed` z `error.code=worker_unavailable` (kiedyś: ten sam
  stan meldowany jako `upstream_error`) albo `interrupted` krótko po starcie.
- `error.message` joba ma ogon stderr procesu agenta — ostatnia linia to realna
  przyczyna, np. `KeyError: 'id'` (uszkodzony plik sesji) albo `Permission denied`.
- W logach powtarzają się restarty workera sesji, a komunikat `→ DEAD` ma dopisek
  `(last process stderr: ...)`.
- `fone_worker_restarts_total` rośnie; `fone_worker_dead` > 0.
- `/health` nadal 200 (liveness nie zna workerów sesji). `/ready` zwraca 503 z
  `checks.dead_workers: false` i powodem `dead_workers: N session worker(s) are DEAD`.
  `checks.model_reachable` przy tej awarii **nie** się pojawia — to nie jest usterka
  providera. Uwaga: `checks.process_pool` nadal mówi o legacy moście, nie o pulpie
  workerów sesji.

### Diagnoza

```bash
# 1) Stan kontenera i liczba restartów kontenera.
docker compose ps
docker inspect --format 'status={{.State.Status}} restarts={{.RestartCount}}' fone

# 2) Przyczyna z API — bez czytania logów (job zakończony).
curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB" | jq '{status, error}'

# 3) Logi workerów i błędów (INFO wystarczy — DEAD ma przyczynę w komunikacie).
docker compose logs --tail=300 fone | grep -Ei 'fone\.worker|restart|DEAD|traceback|upstream|error'

# 4) Metryki restartów i martwych workerów.
curl -s -H "$AUTH" "$BASE/metrics" | grep -E 'fone_worker_restarts_total|fone_worker_dead'

# 5) Wersja i dostępność one w kontenerze.
docker compose exec fone one --version
docker compose exec fone sh -c 'command -v one; python -c "import one, sys; print(one.__file__)"'

# 6) Uprawnienia i miejsce.
docker compose exec fone sh -c 'id; ls -ld /data /data/one-home /data/workspaces; df -h /data'

# 7) Konfiguracja one-home i plik sesji tej sesji.
docker compose exec fone sh -c 'ls -la /data/one-home; test -r /data/one-home && echo readable'
```

Typowe przyczyny:

| Przyczyna | Sygnał | Działanie |
|---|---|---|
| Brak/zły klucz providera | `401`, `auth`, `no api key` w logach | Popraw env providera / `one-home/auth.json` |
| Brak miejsca | `No space left on device` | Scenariusz 3 |
| Złe uprawnienia `/data` | `Permission denied` | `chown -R 10001:10001 /data` |
| Uszkodzony `one-home` | błąd JSON/parsowania konfiguracji | Backup + odtworzenie `one-home` |
| Uszkodzony plik sesji | `KeyError: 'id'`, `TypeError: string indices` w `error.message` | Backup wolumenu i naprawa/usunięcie pliku JSONL sesji; sesja wraca przy następnym jobie |
| Zły obraz / pin `one-agent` | `ImportError`, `one: not found` | Rollback obrazu (Dodatek B) |
| Model niedostępny | timeouty, `upstream_error` | Sprawdź sieć/providera; nie restartuj w pętli |

### Działanie

```bash
# 1) Jeśli to konfiguracja env — popraw .env i odtwórz kontener.
docker compose up -d --force-recreate

# 2) Jeśli to uprawnienia (tylko po backupie!).
docker compose exec -u 0 fone chown -R 10001:10001 /data

# 3) Jeśli to zawieszony proces one — restart kontenera.
docker compose restart fone

# 4) Jeśli obraz jest uszkodzony — rollback.
FONE_IMAGE_TAG=<poprzedni-tag> docker compose up -d
```

Worker w stanie `DEAD` nie wymaga restartu usługi: następny job tej sesji podmienia
go na świeży proces (z `--session <plik sesji>`). Wystarczy naprawić przyczynę
podaną w `error.message`. Restart kontenera jest potrzebny tylko wtedy, gdy awaria
dotyczy konfiguracji startowej lub obrazu.

Po każdej zmianie sprawdź:

```bash
docker compose ps
docker compose logs --tail=100 fone
curl -s -H "$AUTH" "$BASE/ready" | jq .
```

### Weryfikacja

```bash
SID=$(curl -s -X POST "$BASE/v1/sessions" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"runbook-crashloop"}' | jq -r .session_id)

JOB=$(curl -s -X POST "$BASE/v1/sessions/$SID/prompts" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"message":"Odpowiedz jednym słowem: OK"}' | jq -r .job_id)

sleep 10
curl -s -H "$AUTH" "$BASE/v1/jobs/$JOB" | jq '.status, .error'
```

Oczekiwane `succeeded`. Brak nowych restartów przez 10 min.

### Eskalacja

Jeśli crash-loop występuje na czystym wolumenie i świeżym obrazie, zbierz
`docker compose logs`, wynik `one --version`, `docker inspect` i wersję obrazu.
To może być niezgodność protokołu RPC — nie podnoś pinu „na ślepo”.

---

## Scenariusz 3: pełny wolumen

### Objawy

- `/ready` → 503 z `checks.db=false`, w logach `database or disk is full`,
  `No space left on device` lub błąd zapisu transkryptu.
- Nowe joby przechodzą w `failed`; uploady zwracają 500/507.
- `df -h /data` pokazuje 100%.

### Diagnoza

```bash
# 1) Miejsce i inody.
docker compose exec fone df -h /data
docker compose exec fone df -i /data

# 2) Co zajmuje miejsce.
docker compose exec fone sh -c 'du -sh /data/* 2>/dev/null | sort -h'
docker compose exec fone sh -c 'ls -lh /data/fone.db* 2>/dev/null'

# 3) Rozmiar wolumenu i kontenerów.
docker system df -v | sed -n '1,40p'

# 4) Czy DB jest sprawna.
docker compose exec -T fone python -c \
  "import sqlite3; print(sqlite3.connect('/data/fone.db').execute('PRAGMA integrity_check').fetchone()[0])"
```

Najczęstsze źródła: stare workspace'y sesji, uploady usuniętych sesji,
duże transkrypty jobów, `one-home/sessions`, WAL.

### Działanie

```bash
# 1) Backup przed jakimkolwiek usuwaniem (offline, patrz DEPLOY.md).
# 2) Bezpieczne porządki — tylko obrazy i cache builda, NIE wolumeny.
docker image prune -f
docker builder prune -f

# 3) Sprawdź, które sesje istnieją, zanim ruszysz workspace'y.
curl -s -H "$AUTH" "$BASE/v1/sessions" | jq -r '.sessions[].session_id'

# 4) Usuń workspace'y osierocone (sesje nieistniejące w API) — po backupie.
#    Najpierw wypisz, potem usuń świadomie:
docker compose exec fone sh -c 'ls -1 /data/workspaces'
# docker compose exec fone rm -rf /data/workspaces/<osierocone_id>

# 5) Uruchom checkpoint WAL (zwalnia miejsce po zamknięciu transakcji).
docker compose exec -T fone python - <<'PY'
import sqlite3
conn = sqlite3.connect("/data/fone.db")
print(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
conn.close()
PY

# 6) Jeśli nadal brak miejsca — przenieś dane na większy wolumen.
docker compose down
docker volume create fone-data-new
docker run --rm \
  -v fone-data:/from:ro \
  -v fone-data-new:/to \
  alpine:3.20 \
  sh -c 'cd /from && tar cf - . | (cd /to && tar xf - && chown -R 10001:10001 /to)'
# W .env: FONE_VOLUME_NAME=fone-data-new
docker compose up -d
```

Po weryfikacji nowego wolumenu stary można usunąć dopiero po wykonaniu backupu:

```bash
docker volume rm fone-data   # tylko po backupie i udanej weryfikacji
```

> Nie usuwaj `fone.db`, `one-home` ani aktywnych workspace'ów „na szybko”.
> Nie uruchamiaj `VACUUM` przy pełnym dysku — potrzebuje miejsca na kopię bazy.

### Weryfikacja

```bash
docker compose exec fone df -h /data
curl -s -H "$AUTH" "$BASE/ready" | jq .
# Nowy prompt E2E:
SID=$(curl -s -X POST "$BASE/v1/sessions" -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"name":"runbook-disk"}' | jq -r .session_id)
curl -s -X POST "$BASE/v1/sessions/$SID/prompts" -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"message":"OK"}' | jq .
```

Oczekiwane: `ready=true`, nowy job `succeeded`, `df` poniżej 100%.

### Eskalacja

Jeśli wolumen rośnie mimo porządków, sprawdź, czy nie ma pętli restartów
(Scenariusz 2) i czy transkrypty nie są zbyt duże. Rozważ obniżenie
`FONE_MAX_TRANSCRIPT_BYTES` (0 = brak zapisu eventów) i krótszy
`FONE_IDEMPOTENCY_TTL`.

---

## Scenariusz 4: rotacja klucza API

`FONE_API_KEYS` to CSV kluczy Bearer. Klucze są czytane **per żądanie**,
ale zmiana `.env` wymaga odtworzenia kontenera (env procesu nie zmienia się
przy `docker compose restart`). Rotacja dwufazowa minimalizuje ryzyko.

### Przygotowanie

```bash
# Wygeneruj nowy klucz bez zapisu w historii shella.
read -r -s -p 'Nowy klucz API: ' NEW_KEY; echo
printf '%s\n' "$NEW_KEY" | wc -c   # kontrola długości
```

### Działanie

```bash
# 1) Dodaj nowy klucz OBOK starego w .env (nie usuwaj starego).
#    FONE_API_KEYS=stary_klucz,nowy_klucz

# 2) Odtwórz kontener, żeby wczytał env.
docker compose up -d --force-recreate
docker compose ps

# 3) Sprawdź oba klucze.
OLD_KEY='...'
curl -s -o /dev/null -w 'old=%{http_code}\n' \
  -H "Authorization: Bearer $OLD_KEY" "$BASE/status"
curl -s -o /dev/null -w 'new=%{http_code}\n' \
  -H "Authorization: Bearer $NEW_KEY" "$BASE/status"
```

Oczekiwane `old=200` i `new=200`.

```bash
# 4) Przełącz klientów na nowy klucz. Poczekaj, aż stare połączenia wygasną.
# 5) Usuń stary klucz z .env (zostaw tylko nowy).
#    FONE_API_KEYS=nowy_klucz

docker compose up -d --force-recreate

# 6) Weryfikacja: stary 401, nowy 200.
curl -s -o /dev/null -w 'old=%{http_code}\n' \
  -H "Authorization: Bearer $OLD_KEY" "$BASE/status"
curl -s -o /dev/null -w 'new=%{http_code}\n' \
  -H "Authorization: Bearer $NEW_KEY" "$BASE/status"
```

Oczekiwane `old=401`, `new=200`.

### Jeśli klucz wyciekł

```bash
# 1) Natychmiast usuń klucz z .env i odtwórz kontener.
docker compose up -d --force-recreate

# 2) Sprawdź, czy nie było nieautoryzowanego ruchu (401/429, nietypowe IP).
docker compose logs --since=24h fone | grep -E '"status": (401|403|429)' | tail -50

# 3) Jeśli wyciekły również klucze providera modelu — obróć je u providera.
# 4) Przejrzyj joby i transkrypty pod kątem nietypowych promptów.
```

### Uwagi

- Puste `FONE_API_KEYS` = auth **wyłączony**. Nigdy nie zostawiaj tego w produkcji.
- Nie umieszczaj kluczy w `config.json` ani w obrazie — tylko env/secret-store.
- `docker compose restart` nie wczyta nowego `.env`; użyj `up -d --force-recreate`.
- Rotacja powoduje krótką przerwę (jedna replika). Zaplanuj ją poza szczytem.

### Weryfikacja

- Stary klucz → 401, nowy → 200.
- Brak błędów `Configuration error` w logach.
- Nowy job E2E działa.

---

## Dodatek A0: restart przy aktywnym jobie (przećwiczone 2026-12-18)

`docker restart` / `docker compose restart` albo SIGTERM wysyłają się do procesu
`fone.main`. Oczekiwane, udokumentowane zachowanie:

1. lifespan zamyka kolejkę i most RPC (`one stopping…`, `Application shutdown
   complete`) — procesy `one` są kończone, job w toku **nie** dokańcza się;
2. przy następnym starcie: `Recovered N session(s) as evicted` (sesje ONE wznawiane
   leniwie z pliku sesji) oraz `Marked N active job(s) as interrupted`;
3. `GET /v1/jobs/{id}` zwraca `status: "interrupted"` z
   `error.code: "interrupted"` i komunikatem „Service restarted before job
   completion” — stan jest jednoznaczny, nigdy `running` w zawieszeniu;
4. kolejny job na tej samej sesji działa (sesja wznawia się przy pierwszym jobie);
5. w logach brak tracebacku i brak sekretów.

```bash
docker compose restart fone
curl -s -H "$AUTH" "$BASE/ready" | jq .              # ready: true
curl -s -H "$AUTH" "$BASE/v1/jobs/<job_id>" | jq '{status, error}'
docker compose logs --tail=40 fone | grep -E 'Recovered|interrupted'
```

Nie ponawiaj automatycznie joba, który mógł wywołać akcje zewnętrzne: klient decyduje
o ponowieniu, wysyłając **nowy** prompt (stary klucz idempotencji odtwarza tylko
warstwę HTTP, nie wykonanie agenta). FONE nie deklaruje exactly-once.

Wynik ćwiczenia na obrazie monorepo (fake `one`, wolumen testowy) w
[`MIGRATION_BASELINE.md`](MIGRATION_BASELINE.md) — sekcje „Restart przy aktywnym
jobie” i „Rollback”.

---

## Dodatek A: restore backupu

```bash
docker compose down

docker run --rm \
  -v fone-data:/data \
  -v "$PWD/backups":/backup \
  alpine:3.20 \
  sh -c 'find /data -mindepth 1 -delete && \
         tar xzf /backup/fone-data-YYYYMMDD-HHMMSS.tgz -C /data && \
         chown -R 10001:10001 /data'

docker compose up -d
curl -s "$BASE/health"
curl -s -H "$AUTH" "$BASE/ready" | jq .

docker compose exec -T fone python -c \
  "import sqlite3; print(sqlite3.connect('/data/fone.db').execute('PRAGMA integrity_check').fetchone()[0])"
```

Oczekiwane `ok`. Szczegóły backupu: [`DEPLOY.md`](DEPLOY.md#6-backup).

---

## Dodatek B: rollback obrazu

```bash
# Poprzedni tag musi być lokalnie (docker images | grep fone).
FONE_IMAGE_TAG=<poprzedni-tag> docker compose up -d

docker compose ps
curl -s "$BASE/health"
curl -s -H "$AUTH" "$BASE/ready" | jq .
```

Jeśli starszy obraz nie startuje z powodu nowszego schematu DB — restore backupu
sprzed upgrade'u (Dodatek A), potem uruchom stary tag. Migracje są forward-only.

---

## Dodatek C: błąd konfiguracji / uszkodzenie DB

### `Configuration error: ...`

```bash
docker compose logs --tail=20 fone
```

Proces kończy się jedną linią wskazującą zmienną/klucz. Popraw `.env` lub
`config.json`, następnie:

```bash
docker compose up -d --force-recreate
docker compose ps
```

### Uszkodzona DB

```bash
# 1) Zatrzymaj aplikację.
docker compose stop fone

# 2) Sprawdź integralność.
docker compose run --rm --no-deps --entrypoint python fone -c \
  "import sqlite3; print(sqlite3.connect('/data/fone.db').execute('PRAGMA integrity_check').fetchone()[0])"

# 3) Jeśli wynik != ok — restore backupu (Dodatek A).
# 4) Jeśli nie ma backupu — pozostaje odbudowa z dostępnych danych;
#    nie usuwaj plików bez kopii.
```

### `address already in use`

```bash
ss -tlnp sport = :8080
# Zmień FONE_PUBLISH_PORT w .env i uruchom ponownie:
docker compose up -d --force-recreate
```
