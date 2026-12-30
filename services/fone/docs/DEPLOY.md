# DEPLOY.md — wdrożenie i utrzymanie fone

Dokument operatorski dla wdrożenia kontenerowego (Docker + Compose v2+).
Opisuje konfigurację, dane trwałe, TLS, backup, upgrade i rollback.
Procedury awaryjne znajdują się w [`RUNBOOK.md`](RUNBOOK.md).

> fone mieszka w monorepo `one` w `services/fone/`. Wszystkie polecenia dockerowe
> wykonuj z `services/fone/`, ale **kontekstem buildu jest korzeń repo**
> (`build.context: ../..`): obraz instaluje `one-agent` z kodu tego samego commitu.
> Uruchomienia ONE na hoście wymagają izolacji stanu `ONE_CODING_AGENT_DIR` — dla
> fone jest to `<FONE_DATA_DIR>/one-home` (lokalnie) albo `/data/one-home` (kontener).

---

## 1. Wymagania

- Docker Engine 24+ oraz Docker Compose v2+ (`docker compose version`).
- Min. 2 GB RAM i 2 GB wolnego miejsca na dysku (obraz ~178 MB + dane + backup).
- `one-agent` jest budowany z kodu repozytorium w tym samym commicie; `ARG
  ONE_AGENT_VERSION` w `Dockerfile` (domyślnie równy `VERSION` z `one/config.py`) to
  dokumentowany pin kompatybilności. Build assertuje zgodność zainstalowanej wersji,
  wersji ze źródła i pinu — nie pobiera `one-agent` z PyPI.
- Poświadczenia providera modelu dla `one` (np. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`)
  przekazywane jako env lub zapisane w `/data/one-home`. Obraz **nie zawiera** sekretów.
- Dla TLS: reverse proxy (nginx/Caddy/Traefik) z certyfikatem.

> `FONE_API_KEYS` to klucze klientów HTTP fone. Nie mieszaj ich z kluczami providera
> modelu (`OPENAI_API_KEY` itd.), które czyta proces `one`.

---

## 2. Szybki start (compose)

```bash
cp .env.example .env
# Uzupełnij .env: FONE_API_KEYS, ew. OPENAI_API_KEY / ANTHROPIC_API_KEY,
# FONE_PUBLISH_ADDR i FONE_PUBLISH_PORT.

docker compose up -d --build
docker compose ps
curl -sf http://127.0.0.1:8080/health
curl -sf -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready
```

Oczekiwane:

- `docker compose ps` → `STATUS: Up ... (healthy)`,
- `/health` → `{"status":"ok","version":"1.0.3"}`,
- `/ready` → `{"ready":true,"checks":{"db":true,"process_pool":true},...}`.

Pierwszy prompt:

```bash
BASE=http://127.0.0.1:8080
AUTH="Authorization: Bearer $FONE_API_KEY"

SID=$(curl -s -X POST "$BASE/v1/sessions" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"deploy-smoke"}' | jq -r .session_id)

JOB=$(curl -s -X POST "$BASE/v1/sessions/$SID/prompts" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: deploy-smoke-1' \
  -d '{"message":"Napisz dwa zdania o Pythonie"}' | jq -r .job_id)

curl -s "$BASE/v1/jobs/$JOB" -H "$AUTH" | jq .
```

Job przechodzi `queued → running → succeeded`. Jeśli provider modelu nie jest
skonfigurowany, job zakończy się `failed`/`upstream_error` — sprawdź logi
(`docker compose logs -f fone`) i konfigurację `one-home`. Jeśli job zakończy się
`failed`/`worker_unavailable`, winny jest proces agenta tej sesji, nie provider:
`error.message` zawiera przyczynę z jego stderr (`docs/RUNBOOK.md`, scenariusz 2).

Zatrzymanie bez utraty danych:

```bash
docker compose down          # wolumen fone-data zostaje
# docker compose down -v    # UWAGA: usuwa wolumen i wszystkie dane
```

---

## 3. Konfiguracja

### Kolejność źródeł

Dla każdej wartości: **`FONE_*` env > `config.json` > defaults**.

Wszystko jest walidowane przy starcie. Błędna wartość kończy proces jedną linią:

```text
Configuration error: FONE_PORT='not-a-port': expected an integer
```

Proces nie startuje — popraw `.env` i uruchom `docker compose up -d --force-recreate`.
Zmiana env w `.env` **nie** jest widoczna po samym `docker compose restart`;
potrzebne jest odtworzenie kontenera.

### `.env`

`.env.example` zawiera wszystkie obsługiwane zmienne (zakomentowane, bez sekretów).
Compose wczytuje `.env` zarówno do podstawień w `compose.yml`, jak i do kontenera
(`env_file`). Plik `.env` musi być poza repozytorium i mieć restrykcyjne uprawnienia:

```bash
chmod 600 .env
```

Najważniejsze zmienne:

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `FONE_API_KEYS` | puste | CSV kluczy Bearer; puste = auth wyłączony (tylko dev) |
| `FONE_DATA_DIR` | `/data` w obrazie | DB, `one-home`, workspace'y, uploady |
| `FONE_HOST` / `FONE_PORT` | `0.0.0.0` / `8080` w obrazie | Bind wewnątrz kontenera |
| `FONE_LOG_LEVEL` / `FONE_LOG_FORMAT` | `INFO` / `json` | Logowanie |
| `FONE_MAX_BODY_BYTES` | 64 MB | Limit body HTTP |
| `FONE_JOB_WALLCLOCK_MAX` | 1800 s | Twardy limit tury joba; 0 wyłącza |
| `FONE_IDLE_TIMEOUT` | 900 s | Eksmisja bezczynnego workera |
| `FONE_MAX_SESSIONS` | 8 | Limit sesji |
| `FONE_MAX_RUNNING_JOBS` | 8 | Globalny semafor jobów |
| `FONE_RATE_LIMIT_PROMPTS` | 30 / 60 s | Limit promptów; 0 wyłącza |
| `FONE_RATE_LIMIT_AUTH` | 30 / 60 s | Limit odrzuconych prób auth (401) na adres klienta; 0 wyłącza |

Pełna lista z opisami: docstring `fone/config.py`.

### Własny `config.json`

Obraz zawiera domyślny `/app/config.json`. Aby użyć własnego:

```yaml
# compose.yml (fragment)
services:
  fone:
    volumes:
      - fone-data:/data
      - ./config.prod.json:/app/config.json:ro
    environment:
      FONE_CONFIG: /app/config.json
```

Plik musi być czytelny dla UID 10001 (`chmod 644`). Preferuj env dla pojedynczych
wartości — mniej miejsc, w których można przypadkowo nadpisać konfigurację.

### Poświadczenia modelu

`one` czyta klucze providerów ze środowiska (np. `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) albo z `/data/one-home/auth.json`.
Najprościej przekazać je przez `.env`:

```dotenv
OPENAI_API_KEY=...
# ANTHROPIC_API_KEY=...
```

Są to sekrety: nie commituj `.env`, nie loguj ich, ogranicz dostęp do hosta.
Logi fone przechodzą przez redakcję, ale najlepiej nie umieszczać kluczy w promptach.

---

## 4. Dane i wolumen

Wszystkie dane trwałe leżą na wolumenie `fone-data` pod `/data`:

```text
/data/
├── fone.db                 # SQLite (WAL; obok fone.db-wal, fone.db-shm)
├── one-home/               # ONE_CODING_AGENT_DIR procesów one
│   ├── auth.json           # może zawierać sekrety providerów
│   ├── models.json
│   ├── settings.json
│   └── sessions/           # historia sesji one
├── workspaces/<session_id>/ # cwd workera sesji
└── uploads/<session_id>/    # załączniki obrazów
```

- **Nie** kopiuj samego `fone.db` — tracisz workspace'y, historię `one` i uploady.
- Wolumen zawiera sekrety (`one-home/auth.json`) — backup traktuj jak dane wrażliwe.
- SQLite działa w WAL; przy kopii „na żywo” użyj mechanizmu backupu SQLite,
  a nie `cp` pliku bazy.
- Nazwa wolumenu może być zmieniona przez `FONE_VOLUME_NAME` (domyślnie `fone-data`).
  Poniższe komendy zakładają domyślną nazwę.

---

## 5. Reverse proxy i TLS

Domyślnie compose publikuje port tylko na `127.0.0.1`. To dobre ustawienie:
przed aplikacją stawiasz nginx/Caddy/Traefik z TLS.

Przykład nginx (proxy na tym samym hoście, bez kontenera):

```nginx
server {
    listen 443 ssl http2;
    server_name fone.example.com;

    ssl_certificate     /etc/letsencrypt/live/fone.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/fone.example.com/privkey.pem;

    client_max_body_size 64m;   # spójne z FONE_MAX_BODY_BYTES

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Legacy SSE (buforowany replay) — bez buforowania proxy.
    # Joby v1 są odpytywane przez GET /v1/jobs/{id}; nie wymagają SSE.
    location = /prompt/stream {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

W `.env` ustaw wtedy:

```dotenv
FONE_PROXY_HEADERS=true
FONE_FORWARDED_ALLOW_IPS=127.0.0.1
# 127.0.0.1/localhost są potrzebne, żeby HEALTHCHECK i lokalne sondy działały.
FONE_TRUSTED_HOSTS=fone.example.com,127.0.0.1,localhost
FONE_CORS_ORIGINS=https://twoja-aplikacja.example.com   # tylko jeśli potrzebny browser
```

Uwagi:

- Jeśli proxy działa w **innym kontenerze**, `FONE_FORWARDED_ALLOW_IPS` musi wskazywać
  adres/network proxy, a nie `127.0.0.1`.
- `FONE_TRUSTED_HOSTS` chroni przed Host-header injection; podaj publiczną nazwę.
  Pamiętaj o `127.0.0.1` i `localhost` — inaczej HEALTHCHECK (`Host: 127.0.0.1:8080`)
  dostanie 400 i kontener będzie `unhealthy`.
- `/metrics` ma wyjątek dla localhost. Jeśli proxy stoi na tym samym hoście i nie
  przekazuje `X-Forwarded-For`, żądania mogą wyglądać jak lokalne — wtedy ogranicz
  `/metrics` na proxy lub wymuś klucz.
- CORS ustawiaj tylko dla realnych originów przeglądarkowych; puste = brak CORS.
- Nie publikuj `0.0.0.0:8080` bez TLS i bez `FONE_API_KEYS`.
- `/health` jest publiczne (liveness). `/ready` i `/metrics` wymagają klucza,
  gdy `FONE_API_KEYS` jest ustawione (localhost ma wyjątek dla `/metrics`).

---

## 6. Backup

### Backup offline (zalecany, spójny)

Zatrzymaj aplikację na czas kopii — gwarantuje spójność SQLite i workspace'ów:

```bash
mkdir -p backups
STAMP=$(date +%Y%m%d-%H%M%S)

docker compose stop fone
docker run --rm \
  -v fone-data:/data:ro \
  -v "$PWD/backups":/backup \
  alpine:3.20 \
  tar czf "/backup/fone-data-$STAMP.tgz" -C /data .

docker compose start fone
ls -lh "backups/fone-data-$STAMP.tgz"
```

Czas niedostępności to zwykle kilka–kilkanaście sekund (zależnie od rozmiaru danych).

### Backup „na żywo” (best-effort)

Jeśli nie możesz zatrzymać serwisu:

```bash
# 1) Spójna kopia SQLite przez API sqlite3 (WAL-safe).
docker compose exec -T fone python - <<'PY'
import sqlite3
src = sqlite3.connect("/data/fone.db")
dst = sqlite3.connect("/data/fone.db.backup")
with dst:
    src.backup(dst)
dst.close()
src.close()
print("sqlite backup ok")
PY

# 2) Kopia reszty danych (workspace, one-home, uploady).
docker run --rm \
  -v fone-data:/data:ro \
  -v "$PWD/backups":/backup \
  alpine:3.20 \
  tar czf "/backup/fone-data-live-$(date +%Y%m%d-%H%M%S).tgz" \
    -C /data --exclude='./fone.db*' .

# 3) Przenieś spójną kopię SQLite z wolumenu do katalogu backupów.
docker run --rm -v fone-data:/data -v "$PWD/backups":/backup alpine:3.20 \
  sh -c 'mv /data/fone.db.backup /backup/fone-db-live.sqlite && ls -lh /backup/fone-db-live.sqlite'
```

Kopia „na żywo” nie jest w pełni atomowa względem workspace'ów. Do celów
odtworzeniowych preferuj backup offline.

### Zasady

- Backup zawiera sekrety (`one-home/auth.json`) — szyfruj i ogranicz dostęp.
- Trzymaj co najmniej 3 ostatnie backupy poza hostem (off-site).
- Regularnie testuj odtworzenie na osobnym wolumenie.
- Nie usuwaj wolumenu (`docker compose down -v`) przed wykonaniem backupu.

---

## 7. Odtwarzanie z backupu

```bash
# 1) Zatrzymaj aplikację (wolumen zostaje).
docker compose down

# 2) Wyczyść wolumen i rozpakuj backup.
docker run --rm \
  -v fone-data:/data \
  -v "$PWD/backups":/backup \
  alpine:3.20 \
  sh -c 'find /data -mindepth 1 -delete && \
         tar xzf /backup/fone-data-YYYYMMDD-HHMMSS.tgz -C /data && \
         chown -R 10001:10001 /data'

# 3) Uruchom i zweryfikuj.
docker compose up -d
docker compose ps
curl -sf http://127.0.0.1:8080/health
curl -sf -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready

# 4) Sprawdź integralność bazy.
docker compose exec -T fone python - <<'PY'
import sqlite3
conn = sqlite3.connect("/data/fone.db")
print(conn.execute("PRAGMA integrity_check").fetchone()[0])
conn.close()
PY
```

Oczekiwane `ok`. Jeśli nie — backup jest uszkodzony; sięgnij po starszy.

> Odtworzenie backupu z inną wersją schematu niż obraz może wymagać migracji.
> Migracje są forward-only; przy rollbacku obrazu często konieczny jest restore
> backupu sprzed upgrade'u (patrz sekcja 9).

---

## 8. Upgrade `one-agent`

W monorepo upgrade ONE = zmiana kodu w repo (lub pinu `ARG ONE_AGENT_VERSION`,
który musi równać się `VERSION` w `one/config.py`). Podniesienie wersji ONE to
potencjalna zmiana protokołu RPC — uruchom testy kontraktu
(`tests/test_rpc_contract*.py`, `tests/test_one_version.py`) i smoke
(`scripts/docker_smoke.sh`) **przed** wdrożeniem.

Procedura:

```bash
# 1) Backup danych (sekcja 6).
# 2) Zaktualizuj kod ONE w repo i pin; build nowego obrazu z osobnym tagiem.
ONE_AGENT_VERSION=0.1.178 \
FONE_IMAGE_TAG=20261217 \
docker compose build --pull

# 3) Sprawdź wersję w obrazie.
docker run --rm --entrypoint one fone:20261209 --version

# 4) Smoke: health/ready i krótki prompt (na nowym obrazie).
FONE_IMAGE_TAG=20261209 docker compose up -d
docker compose ps
curl -sf http://127.0.0.1:8080/health
curl -sf -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready

# 5) Test E2E: utwórz sesję i job, poczekaj na succeeded.
```

Jeśli testy protokołu/E2E przechodzą:

```bash
# W .env ustaw nowe wartości (edytuj istniejące linie, nie duplikuj kluczy):
#   FONE_IMAGE_TAG=20261217
#   ONE_AGENT_VERSION=0.1.178   # brama wersji FONE_ONE_VERSION bierze z tego pinu
docker compose up -d
```

Jeśli nie:

```bash
# Rollback obrazu (poprzedni tag musi być lokalnie).
FONE_IMAGE_TAG=<poprzedni-tag> docker compose up -d
```

Uwagi:

- Nowa wersja `one` może zmienić format sesji w `one-home/sessions`. Przetestuj
  resume istniejącej sesji, nie tylko nową.
- Nie podnoś `one-agent` i fone w jednym kroku — trudniej ustalić przyczynę.
- Build nie potrzebuje PyPI dla `one-agent` (instalacja z lokalnego źródła);
  zależności HTTP FONE (fastapi/uvicorn/...) pobiera z PyPI jak dotąd.
- Jeśli brama wersji zablokuje workery (`/ready` `process_pool: false`, log
  `one version gate`), przyczyną jest zwykle niezgodność `ONE_AGENT_VERSION` /
  `FONE_ONE_VERSION` z wersją zbudowaną w obrazie — porównaj
  `docker run --rm --entrypoint one <obraz> --version`.

---

## 9. Upgrade fone i rollback

### Upgrade

```bash
# 1) Backup (sekcja 6).
# 2) Zbuduj nowy tag.
FONE_IMAGE_TAG=20261209 docker compose build --pull

# 3) Uruchom nowy tag.
FONE_IMAGE_TAG=20261209 docker compose up -d

# 4) Weryfikacja.
docker compose ps
curl -sf http://127.0.0.1:8080/health
curl -sf -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready
```

Migracje SQLite wykonują się automatycznie w lifespan przy starcie. Są
**forward-only** — starszy obraz może nie zrozumieć nowszego schematu.

### Rollback (< 10 min)

```bash
# 1) Poprzedni tag obrazu.
FONE_IMAGE_TAG=<poprzedni-tag> docker compose up -d

# 2) Jeśli stary obraz nie startuje z powodu schematu DB — restore backupu
#    sprzed upgrade'u (sekcja 7), potem uruchom stary tag.
```

Rollback nie wymaga przebudowy, jeśli poprzedni obraz jest lokalnie. Dlatego
nie usuwaj starych tagów przed zakończeniem obserwacji nowej wersji.

---

## 10. Migracje bazy i kolejność startu

Algorytm startu aplikacji (lifespan w `fone/main.py`) — kolejność jest celowa:

1. otwarcie bazy SQLite (`fone.db`, WAL, `busy_timeout`, `foreign_keys=ON`),
2. `store.migrate()` — migracje `fone/migrations/*.sql` rosnąco; błąd schematu
   zatrzymuje aplikację,
3. `session_store.recover()` — sesje aktywne po poprzednim procesie oznaczane
   jako `evicted` (wznawiane leniwie przy kolejnym jobie, z pliku sesji ONE),
4. `job_store.interrupt_active()` — joby `queued`/`running` po poprzednim procesie
   trafiają do stanu `interrupted` (brak automatycznego ponowienia — patrz
   `RUNBOOK.md`, sekwencja „exactly-once” nie jest deklarowana),
5. porządkowanie wygasłych kluczy idempotencji,
6. start legacy mostu RPC i `job_manager.start()` — workerzy spawnują się leniwie
   przy pierwszym jobie, każdy przechodzi bramę wersji `FONE_ONE_VERSION`.

- Pliki: `fone/migrations/*.sql`, stosowane rosnąco przy starcie.
- Każda migracja jest atomowa (`BEGIN IMMEDIATE` + wpis w `schema_version`).
- Baza używa WAL, `busy_timeout` i `foreign_keys=ON`.
- Migracje nie są cofane automatycznie. Przed upgrade'em zawsze rób backup.
- Sprawdzenie wersji:

```bash
docker compose exec -T fone python - <<'PY'
import sqlite3
conn = sqlite3.connect("/data/fone.db")
print(conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])
conn.close()
PY
```

- Integralność:

```bash
docker compose exec -T fone python -c \
  "import sqlite3; print(sqlite3.connect('/data/fone.db').execute('PRAGMA integrity_check').fetchone()[0])"
```

---

## 11. Monitoring i health

| Endpoint | Auth | Znaczenie |
|---|---|---|
| `GET /health` | publiczny | Liveness; 200 gdy proces żyje |
| `GET /ready` | klucz (jeśli ustawiony) | DB + proces `one` + best-effort model; 503 przy degradacji |
| `GET /metrics` | klucz; localhost bez klucza | Metryki Prometheusa |
| `GET /status` | klucz | Status legacy mostu RPC i kolejki |

Healthcheck Dockera/compose testuje tylko `/health` (liveness). Do ruchu
produkcyjnego podłącz readiness pod `/ready` (z kluczem) w swoim orchestratorze
lub monitoringu.

Sugerowane alerty:

- `fone_worker_restarts_total` — gwałtowny wzrost,
- `fone_worker_dead` > 0 (martwi workerzy sesji; podmieniani przy następnym jobie),
- `/ready` = 503 przez > 2 min (powody w `reasons`: `db`, `process_pool`,
  `model_reachable`, `dead_workers`),
- `sum(fone_queue_depth)` rośnie przez > 10 min,
- p99 `fone_job_duration_seconds` zbliża się do `FONE_JOB_WALLCLOCK_MAX`,
- `http_requests_total{code=~"5xx"}` rośnie.

Logi:

```bash
docker compose logs -f fone
docker compose logs --since=30m fone | grep '"level": "ERROR"'
docker compose logs --since=30m fone | grep '<job_id>'
```

Logi są JSON na stdout; zawierają `request_id`, a w kontekście joba także
`session_id` i `job_id`. Sekrety są redagowane, ale nie loguj ich celowo.

Zasoby:

```bash
docker stats fone
docker compose exec fone df -h /data
```

---

## 12. Bezpieczeństwo — checklista

- [ ] TLS przed aplikacją; port fone publikowany tylko na loopback.
- [ ] `FONE_API_KEYS` ustawione i przechowywane w secret-store / `.env` z `chmod 600`.
- [ ] Klucze providerów modelu przekazywane bezpiecznie; nie w obrazie i nie w repo.
- [ ] `FONE_TRUSTED_HOSTS` i `FONE_CORS_ORIGINS` ustawione dla publicznej domeny.
- [ ] Rate limit włączony (`FONE_RATE_LIMIT_*`); body limit spójny z proxy.
- [ ] Limit odrzuconego auth włączony (`FONE_RATE_LIMIT_AUTH`, domyślnie 30 / okno) —
      bez niego błędne klucze Bearer są całkowicie nielimitowane; presję widać w
      `fone_rate_limit_rejected_total{scope="auth"}` z `/metrics`.
- [ ] Przy reverse proxy ustawione `FONE_PROXY_HEADERS` + `FONE_FORWARDED_ALLOW_IPS` —
      inaczej budżet `auth` liczony jest po adresie proxy, a nie po adresie atakującego.
- [ ] Kontener działa jako non-root (UID 10001), bez `--privileged` i bez Docker socket.
- [ ] Rozważ `no-new-privileges` i `read_only: true` (z tmpfs dla `/tmp`).
- [ ] Backup szyfrowany, przechowywany poza hostem, regularnie testowany.
- [ ] Obraz przebudowywany przy CVE w bazowym Pythonie; pin `one-agent` aktualizowany świadomie
      (razem z `VERSION` w `one/config.py` i `FONE_ONE_VERSION`).
- [ ] Testy kontraktowe RPC i smoke obrazu uruchomione przed wdrożeniem nowej wersji ONE.
- [ ] Monitoring `/ready`, restartów workerów i błędów 5xx.

### Zaufanie do workspace'ów

Narzędzie `bash` agenta `one` wykonuje polecenia z uprawnieniami procesu `one`
(użytkownik `appuser` w kontenerze). Workspace per sesja zapewnia separację
**logiczną**, ale nie jest granicą bezpieczeństwa OS: proces może czytać inne
katalogi dostępne dla `appuser`, w tym `/data/one-home` i workspace'y innych sesji.

Dlatego:

- nie montuj do kontenera wrażliwych katalogów hosta,
- nie uruchamiaj kontenera z dodatkowymi uprawnieniami,
- traktuj każdą sesję jak zaufanego klienta; nie wystawiaj API bez auth,
- izolacja hosta opiera się na kontenerze, nie na katalogu workspace.

---

## 13. Ograniczenia

- **Jedna replika.** SQLite + wolumen = brak bezpiecznego skalowania horyzontalnego.
  Nie uruchamiaj dwóch kontenerów na tym samym wolumenie.
- **Brak automatycznego backupu.** Backup to procedura operatorska (sekcja 6).
- **Migracje forward-only.** Rollback obrazu może wymagać restore backupu.
- **Rate limit i metryki są per-proces.** Przy jednej replice to wystarcza.
- **Healthcheck to liveness.** Readiness sprawdzaj osobno.
- **`one-agent` pin wymaga testów integracyjnych** przy każdej zmianie
  (`tests/test_rpc_contract*.py` + `scripts/docker_integration.sh --integration`).
- **Brama wersji jest domyślnie włączona** (`FONE_ONE_VERSION` = pin obrazu). Worker
  niezgodnej wersji nie startuje — to celowe, ale oznacza, że podmiana binarki `one`
  w kontenerze bez aktualizacji pinu zatrzymuje przetwarzanie jobów.
- **Kolejka bez ponawiania jobów.** Joby `queued`/`running` przerwane przez restart
  trafiają do `interrupted`; FONE nie deklaruje semantyki exactly-once — ponowne
  zlecenie jest decyzją klienta (patrz `docs/RPC_USAGE.md`, sekcja bramy wersji).
- **Sekrety w `one-home`.** Backup wolumenu zawiera dane wrażliwe.

---

## 14. Wdrożenie bez Dockera (systemd)

Dla developmentu lub małego wdrożenia na hoście:

```bash
# venv FONE = services/fone/.venv (po instalacji: .venv/bin/pip install -e .)
./.venv/bin/python -m fone.main
```

Przykładowy unit:

```ini
# /etc/systemd/system/fone.service
[Unit]
Description=fone — HTTP bridge for one
After=network.target

[Service]
Type=simple
User=fone
WorkingDirectory=/opt/fone
# Sekrety (FONE_API_KEYS, klucze providera) trzymaj w pliku 0600:
# /etc/fone/fone.env z liniami FONE_API_KEYS=... itd.
EnvironmentFile=/etc/fone/fone.env
Environment=FONE_DATA_DIR=/var/lib/fone
Environment=FONE_HOST=127.0.0.1
Environment=FONE_PORT=8080
Environment=ONE_CODING_AGENT_DIR=/var/lib/fone/one-home
ExecStart=/opt/fone/.venv/bin/python -m fone.main
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now fone
sudo systemctl status fone
```

Wymagania: `one` na `$PATH` użytkownika `fone`, zapisywalny `FONE_DATA_DIR`,
uprawnienia do `one-home`. Nie uruchamiaj jako root.

---

## 15. Szybka ściąga

```bash
# Start / stop
docker compose up -d --build
docker compose down

# Status / logi
docker compose ps
docker compose logs -f fone

# Health
curl -sf http://127.0.0.1:8080/health
curl -sf -H "Authorization: Bearer $FONE_API_KEY" http://127.0.0.1:8080/ready

# Backup offline
docker compose stop fone
docker run --rm -v fone-data:/data:ro -v "$PWD/backups":/backup \
  alpine:3.20 tar czf "/backup/fone-data-$(date +%Y%m%d-%H%M%S).tgz" -C /data .
docker compose start fone

# Rollback obrazu
FONE_IMAGE_TAG=<poprzedni-tag> docker compose up -d
```

Procedury awaryjne: [`RUNBOOK.md`](RUNBOOK.md).
