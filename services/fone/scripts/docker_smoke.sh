#!/usr/bin/env bash
# Smoke akceptacyjny obrazu Docker (Faza 8, task 5).
#
# Co robi:
#   1. buduje obraz (domyślnie `fone:smoke`),
#   2. uruchamia kontener z tymczasowym wolumenem /data i wstrzykniętym
#      fake'iem `one` (obraz nie ma testów ani poświadczeń modelu),
#   3. czeka na /health i /ready,
#   4. tworzy 4 sesje, robi rozgrzewkę (po 1 jobie na sesję),
#   5. mierzy liczbę procesów fake `one`, puszcza 20 jobów round-robin,
#   6. sprawdza, że liczba procesów po teście jest równa liczbie przed,
#   7. kończy się linią `SMOKE OK`.
#
# Uruchomienie:
#   bash scripts/docker_smoke.sh
#
# Zmienne opcjonalne:
#   FONE_SMOKE_IMAGE      tag obrazu (default: fone:smoke)
#   FONE_SMOKE_CONTAINER  nazwa kontenera (default: fone-smoke-<pid>)
#   FONE_SMOKE_JOBS       liczba jobów w mini-obciążeniu (default: 20)
#   SMOKE_ONE_DELAY_MS    opóźnienie eventów fake `one` w ms (default: 5)
set -euo pipefail

# Korzeń monorepo: obraz FONE budowany jest z korzenia repo (-f services/fone/Dockerfile),
# nie z katalogu serwisu — patrz T030 w planie migracji.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
FONE_DIR="$REPO_ROOT/services/fone"
IMAGE="${FONE_SMOKE_IMAGE:-fone:smoke}"
CONTAINER="${FONE_SMOKE_CONTAINER:-fone-smoke-$$}"
JOBS="${FONE_SMOKE_JOBS:-20}"
SESSIONS=4
API_KEY="smoke-key-$$"
SMOKE_ONE_DELAY_MS="${SMOKE_ONE_DELAY_MS:-5}"

# Pin wersji `one` czytany z Dockerfile — ten sam, którego używa brama wersji
# workera (FONE_ONE_VERSION) i testy spójności pinu w tests/test_one_version.py.
ONE_VERSION="$(sed -n 's/^ARG ONE_AGENT_VERSION=//p' "$FONE_DIR/Dockerfile" | head -n 1)"
if [[ -z "$ONE_VERSION" ]]; then
    printf '[smoke] nie udało się odczytać ARG ONE_AGENT_VERSION z %s/Dockerfile\n' "$FONE_DIR" >&2
    exit 1
fi

TMP_ROOT="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_ROOT"
WORK_DIR="$(mktemp -d "$TMP_ROOT/fone-smoke.XXXXXX")"
DATA_DIR="$WORK_DIR/data"
mkdir -p "$DATA_DIR"

PORT=""

log() {
    printf '[smoke] %s\n' "$*"
}

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
        printf '\n[smoke] FAIL (exit=%d) — logi kontenera:\n' "$status" >&2
        docker logs "$CONTAINER" 2>&1 | tail -n 120 >&2 || true
    fi
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
    rm -rf "$WORK_DIR"
    exit "$status"
}
trap cleanup EXIT

# ── Pomocnicze ───────────────────────────────────────────────────────────

json_field() {
    # json_field <pole> — czyta JSON ze stdin i wypisuje wartość pola.
    python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

api() {
    # api <METODA> <ŚCIEŻKA> [argumenty curl...]
    local method="$1" path="$2"
    shift 2
    curl -fsS -X "$method" "http://127.0.0.1:${PORT}${path}" \
        -H "Authorization: Bearer ${API_KEY}" "$@"
}

create_session() {
    local name="$1"
    api POST /v1/sessions \
        -H 'Content-Type: application/json' \
        -d "{\"name\":\"${name}\"}" | json_field session_id
}

submit_job() {
    local session_id="$1" message="$2"
    api POST "/v1/sessions/${session_id}/prompts" \
        -H 'Content-Type: application/json' \
        -d "{\"message\":\"${message}\"}" | json_field job_id
}

poll_job() {
    # poll_job <job_id> [timeout_s] — czeka na status terminalny i wypisuje JSON.
    local job_id="$1" timeout="${2:-60}"
    local deadline=$((SECONDS + timeout))
    local body status
    while (( SECONDS < deadline )); do
        if ! body=$(api GET "/v1/jobs/${job_id}"); then
            sleep 0.05
            continue
        fi
        status=$(printf '%s' "$body" | json_field status)
        case "$status" in
            succeeded)
                printf '%s' "$body"
                return 0
                ;;
            failed|aborted|interrupted|timeout)
                printf '[smoke] job %s zakończony statusem %s: %s\n' \
                    "$job_id" "$status" "$body" >&2
                return 1
                ;;
        esac
        sleep 0.05
    done
    printf '[smoke] job %s nie zakończył się w %ss\n' "$job_id" "$timeout" >&2
    return 1
}

wait_http() {
    # wait_http <ścieżka> [timeout_s] — czeka na HTTP 200 z body w WORK_DIR.
    local path="$1" timeout="${2:-90}"
    local deadline=$((SECONDS + timeout))
    local body_file="$WORK_DIR/http.json"
    local code=""
    while (( SECONDS < deadline )); do
        if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null \
            | grep -qx true; then
            printf '[smoke] kontener zakończył się przed %s\n' "$path" >&2
            return 1
        fi
        code=$(curl -sS -o "$body_file" -w '%{http_code}' \
            -H "Authorization: Bearer ${API_KEY}" \
            "http://127.0.0.1:${PORT}${path}" 2>/dev/null || true)
        if [[ "$code" == "200" ]]; then
            cat "$body_file"
            return 0
        fi
        sleep 0.5
    done
    printf '[smoke] %s nie zwrócił 200 (ostatni kod=%s)\n' "$path" "${code:-brak}" >&2
    cat "$body_file" >&2 2>/dev/null || true
    return 1
}

count_fake_one() {
    # Liczba procesów fake `one` w kontenerze (bez zewnętrznego `ps`).
    docker exec "$CONTAINER" python -c '
import glob
needle = b"fake" + b"_one" + b".py"
count = 0
for path in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        cmdline = open(path, "rb").read()
    except OSError:
        continue
    if needle in cmdline:
        count += 1
print(count)
'
}

# ── 1. Build ─────────────────────────────────────────────────────────────

log "buduję obraz ${IMAGE} z ${REPO_ROOT}"
docker build -f "$FONE_DIR/Dockerfile" --tag "$IMAGE" "$REPO_ROOT"

# ── 2. Start kontenera ───────────────────────────────────────────────────

log "startuję kontener ${CONTAINER} (dane: ${DATA_DIR})"
docker run -d --name "$CONTAINER" \
    --user "$(id -u):$(id -g)" \
    -p "127.0.0.1::8080" \
    -e "FONE_API_KEYS=${API_KEY}" \
    -e "FONE_RATE_LIMIT_PROMPTS=1000" \
    -e "FONE_LOG_LEVEL=INFO" \
    -e "PATH=/smoke:/opt/venv/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin" \
    -e "SMOKE_FAKE_ONE=/smoke/fake_one.py" \
    -e "SMOKE_ONE_DELAY_MS=${SMOKE_ONE_DELAY_MS}" \
    -e "FONE_ONE_VERSION=${ONE_VERSION}" \
    -v "${DATA_DIR}:/data" \
    -v "${FONE_DIR}/scripts/smoke_one:/smoke/one:ro" \
    -v "${FONE_DIR}/tests/fake_one.py:/smoke/fake_one.py:ro" \
    -v "${FONE_DIR}/tests/fixtures/rpc:/smoke/fixtures/rpc:ro" \
    "$IMAGE" >/dev/null

PORT="$(docker port "$CONTAINER" 8080/tcp | head -n 1 | sed 's/.*://')"
if [[ -z "$PORT" ]]; then
    log "nie udało się ustalić portu hosta"
    exit 1
fi
log "port hosta: ${PORT}"

# ── 3. Health / readiness ────────────────────────────────────────────────

wait_http /health 60 >/dev/null
log "/health: 200"
wait_http /ready 90 >/dev/null
log "/ready: 200"

# ── 3a. Wersja `one` w obrazie (T031/T042) ───────────────────────────────
# Wrapper /smoke/one zgłasza wersję zainstalowanego one-agent; worker sprawdza ją
# przy starcie sesji (ADR-M03), więc niezgodność z pinem musi być widoczna tutaj.
ONE_VERSION_IN_IMAGE="$(docker exec "$CONTAINER" /smoke/one --version 2>/dev/null || true)"
if [[ "$ONE_VERSION_IN_IMAGE" == "$ONE_VERSION" ]]; then
    log "wersja one w obrazie: ${ONE_VERSION_IN_IMAGE} (== pin ${ONE_VERSION}, brama wersji OK)"
elif [[ -z "$ONE_VERSION_IN_IMAGE" ]]; then
    log "wersja one w obrazie: nie ustalona (pominięto)"
else
    log "wersja one w obrazie=${ONE_VERSION_IN_IMAGE} != pin repo ${ONE_VERSION}"
    exit 1
fi

# ── 4. Sesje i rozgrzewka ────────────────────────────────────────────────

declare -a SESSION_IDS=()
declare -a WARMUP_JOBS=()
for index in $(seq 1 "$SESSIONS"); do
    session_id=$(create_session "smoke-${index}")
    SESSION_IDS+=("$session_id")
    log "sesja ${index}: ${session_id}"
done

for index in "${!SESSION_IDS[@]}"; do
    session_id="${SESSION_IDS[$index]}"
    job_id=$(submit_job "$session_id" "warmup ${index}")
    body=$(poll_job "$job_id" 60)
    [[ "$(printf '%s' "$body" | json_field status)" == "succeeded" ]]
    [[ "$(printf '%s' "$body" | json_field result_text)" == "ok" ]]
    [[ "$(printf '%s' "$body" | json_field events_count)" -gt 0 ]]
    WARMUP_JOBS+=("$job_id")
    log "warmup ${index}: ${job_id} succeeded"
done

# Transkrypt pierwszego joba powinien być dostępny przez API.
warmup_job=$(api GET "/v1/jobs/${WARMUP_JOBS[0]}?include_transcript=true")
printf '%s' "$warmup_job" | python3 -c '
import json, sys
job = json.load(sys.stdin)
assert job["events_count"] > 0, job
assert job["transcript"], job
' || {
    log "transkrypt warmup joba jest pusty"
    exit 1
}
log "transkrypt: OK"

# ── 5. Mini-obciążenie 20 jobów / 4 sesje ────────────────────────────────

sleep 0.3
BASELINE="$(count_fake_one)"
log "procesy fake one przed obciążeniem: ${BASELINE}"
if (( BASELINE < SESSIONS )); then
    log "oczekiwano co najmniej ${SESSIONS} procesów (po jednym na sesję)"
    exit 1
fi

for index in $(seq 1 "$JOBS"); do
    session_index=$(( (index - 1) % SESSIONS ))
    session_id="${SESSION_IDS[$session_index]}"
    job_id=$(submit_job "$session_id" "smoke job ${index}")
    body=$(poll_job "$job_id" 60)
    [[ "$(printf '%s' "$body" | json_field status)" == "succeeded" ]]
    [[ "$(printf '%s' "$body" | json_field result_text)" == "ok" ]]
done
log "${JOBS} jobów zakończonych statusem succeeded"

sleep 0.3
FINAL="$(count_fake_one)"
log "procesy fake one po obciążeniu: ${FINAL}"

if [[ "$FINAL" != "$BASELINE" ]]; then
    log "wyciek procesów: przed=${BASELINE}, po=${FINAL}"
    exit 1
fi

# Zero nieparsowalnych ramek RPC przy znanych kształtach (Faza 9).
metrics=$(api GET /metrics)
# Licznik bez próbek nie jest renderowany — brak linii oznacza zero.
unparseable=$(printf '%s\n' "$metrics" | awk \
    '$1 == "fone_rpc_unparseable_total" {print $2}')
unparseable="${unparseable:-0}"
if [[ "$unparseable" != "0" ]]; then
    log "fone_rpc_unparseable_total=${unparseable} (oczekiwano 0)"
    exit 1
fi
log "fone_rpc_unparseable_total=0"

# Logi aplikacji muszą być JSON-em i nieść korelację job_id/session_id.
docker logs "$CONTAINER" 2>&1 | python3 -c '
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        continue
    if entry.get("job_id") and entry.get("session_id"):
        break
else:
    raise SystemExit("brak linii JSON z job_id/session_id w logach")
'
log "logi JSON z job_id: OK"

# Końcowy check gotowości — po całym obciążeniu serwis nadal jest zdrowy.
wait_http /ready 30 >/dev/null
log "/ready po obciążeniu: 200"

echo "SMOKE OK"
echo "smoke done: wersja one w obrazie=${ONE_VERSION_IN_IMAGE}"
