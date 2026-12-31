#!/usr/bin/env bash
# Detached server-side supervisor. It owns the lifetime of the remote job.
set -Eeuo pipefail

JOB_DIR=${1:?job directory required}
REPORT_DIR=${2:?report directory required}
source "$JOB_DIR/job.env"

REPORT_FILE="$REPORT_DIR/$JOB_ID.txt"
JOB_REPORT_DIR="$JOB_DIR/report"
PATCH_DIR="$JOB_DIR/patches"
CONTAINER_NAME="onejob-$JOB_ID"
RUN_UID=$(id -u)
RUN_GID=$(id -g)
IMAGE_KIND="job"
IMAGE="onejob:$JOB_ID"
CONTAINER_STARTED=0
JOB_EXIT=0

promote_report() {
  local job_report="$JOB_REPORT_DIR/$JOB_ID.txt"
  if [[ -f "$job_report" && ! -f "$REPORT_FILE" ]]; then
    install -m 600 "$job_report" "$REPORT_FILE.tmp"
    mv -f "$REPORT_FILE.tmp" "$REPORT_FILE"
  fi
}

write_failure_report() {
  if [[ ! -f "$REPORT_FILE" ]]; then
    umask 077
    {
      printf 'Job ID: %s\nStatus: failed\nError: remote runner failed before ONE produced a report (exit code %s).\n' "$JOB_ID" "$1"
    } > "$REPORT_FILE"
    chmod 600 "$REPORT_FILE"
  fi
}

cleanup() {
  local code=$?
  if [[ $CONTAINER_STARTED -eq 1 ]]; then
    docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi
  if [[ "$IMAGE_KIND" == "job" ]]; then
    docker image rm -f "$IMAGE" >/dev/null 2>&1 || true
  fi
  promote_report
  write_failure_report "$code"
  rm -rf -- "$JOB_DIR"
  exit "$code"
}
trap cleanup EXIT

mkdir -p "$REPORT_DIR" "$JOB_DIR/workspace" "$JOB_REPORT_DIR" "$PATCH_DIR"
chmod 700 "$REPORT_DIR" "$JOB_DIR" "$JOB_DIR/config" "$JOB_DIR/workspace" "$JOB_REPORT_DIR" "$PATCH_DIR"

if [[ "$RUN_UID" == "0" ]]; then
  RUN_UID=10000
  RUN_GID=10000
  chown -R "$RUN_UID:$RUN_GID" "$JOB_DIR"
  chown "$RUN_UID:$RUN_GID" "$REPORT_DIR"
fi

case "$ONE_SOURCE" in
  pypi|github)
    docker build --pull \
      --build-arg "ONEJOB_SOURCE=$ONE_SOURCE" \
      --build-arg "ONEJOB_VERSION=$ONE_VERSION" \
      --build-arg "ONEJOB_REF=$ONE_REF" \
      -t "$IMAGE" -f "$JOB_DIR/scripts/Dockerfile" "$JOB_DIR/scripts"
    ;;
  ghcr)
    IMAGE="ghcr.io/noxgle/one:$ONE_VERSION"
    IMAGE_KIND="shared"
    docker pull "$IMAGE"
    ;;
  *)
    echo "Unsupported ONE source: $ONE_SOURCE" >&2
    exit 2
    ;;
esac

COMMON_MOUNTS=(
  --mount "type=bind,src=$JOB_DIR/metadata.json,dst=/tmp/onejob-metadata.json,readonly"
  --mount "type=bind,src=$JOB_DIR/scripts,dst=/tmp/onejob-scripts,readonly"
  --mount "type=bind,src=$JOB_DIR/workspace,dst=/workspace"
)

# Clone and branch creation run in a trusted helper container. The GitHub token
# is mounted here, but it is never mounted into the ONE worker container.
PREPARE_MOUNTS=("${COMMON_MOUNTS[@]}")
if [[ -f "$JOB_DIR/github-token" ]]; then
  PREPARE_MOUNTS+=(--mount "type=bind,src=$JOB_DIR/github-token,dst=/tmp/onejob-github-token,readonly")
fi
docker run --rm --user "$RUN_UID:$RUN_GID" \
  "${PREPARE_MOUNTS[@]}" \
  -e "ONEJOB_META_FILE=/tmp/onejob-metadata.json" -e "ONEJOB_TOKEN_FILE=/tmp/onejob-github-token" --entrypoint python "$IMAGE" /tmp/onejob-scripts/git.py prepare

# ONE receives task + model configuration and the workspace, but no GitHub token
# and no Docker socket. Its root filesystem is read-only except /tmp and mounts.
docker run -d --name "$CONTAINER_NAME" --init \
  --user "$RUN_UID:$RUN_GID" \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 \
  --memory 4g --cpus 2 \
  --read-only --tmpfs /tmp:rw,nosuid,nodev,size=1g \
  --workdir /workspace \
  --mount "type=bind,src=$JOB_DIR/config,dst=/config" \
  --mount "type=bind,src=$JOB_DIR/TODO.txt,dst=/tmp/onejob-TODO.txt,readonly" \
  --mount "type=bind,src=$JOB_DIR/scripts,dst=/tmp/onejob-scripts,readonly" \
  --mount "type=bind,src=$JOB_DIR/workspace,dst=/workspace" \
  --mount "type=bind,src=$JOB_REPORT_DIR,dst=/tmp/onejob-reports" \
  -e "HOME=/config" -e "ONE_CODING_AGENT_DIR=/config" -e "USER=onejob" -e "LOGNAME=onejob" \
  -e "ONEJOB_ID=$JOB_ID" -e "ONEJOB_TASK_FILE=/tmp/onejob-TODO.txt" \
  -e "ONEJOB_REPORT_PATH=/tmp/onejob-reports/$JOB_ID.txt" \
  --entrypoint python "$IMAGE" /tmp/onejob-scripts/worker.py >/dev/null
CONTAINER_STARTED=1

set +e
WORKER_EXIT=$(docker wait "$CONTAINER_NAME" 2>/dev/null)
WAIT_EXIT=$?
set -e
if [[ $WAIT_EXIT -ne 0 || ! "$WORKER_EXIT" =~ ^[0-9]+$ ]]; then
  WORKER_EXIT=125
fi
docker rm "$CONTAINER_NAME" >/dev/null 2>&1 || true
CONTAINER_STARTED=0

if [[ "$WORKER_EXIT" == "0" && "$PULL_REQUEST" == "true" ]]; then
  # Export commits in a token-free helper. Only patch files cross into the
  # publisher, never the worker's mutable .git directory or Git configuration.
  if ! docker run --rm --user "$RUN_UID:$RUN_GID" \
    --mount "type=bind,src=$JOB_DIR/metadata.json,dst=/tmp/onejob-metadata.json,readonly" \
    --mount "type=bind,src=$JOB_DIR/scripts,dst=/tmp/onejob-scripts,readonly" \
    --mount "type=bind,src=$JOB_DIR/workspace,dst=/workspace" \
    --mount "type=bind,src=$PATCH_DIR,dst=/tmp/onejob-patches" \
    --mount "type=bind,src=$JOB_REPORT_DIR,dst=/tmp/onejob-reports" \
    -e "ONEJOB_META_FILE=/tmp/onejob-metadata.json" -e "ONEJOB_PATCH_DIR=/tmp/onejob-patches" \
    -e "ONEJOB_REPORT_PATH=/tmp/onejob-reports/$JOB_ID.txt" \
    --entrypoint python "$IMAGE" /tmp/onejob-scripts/git.py export; then
    JOB_EXIT=1
  fi

  if compgen -G "$PATCH_DIR/*.patch" >/dev/null; then
    PUBLISH_MOUNTS=(
      --mount "type=bind,src=$JOB_DIR/metadata.json,dst=/tmp/onejob-metadata.json,readonly"
      --mount "type=bind,src=$JOB_DIR/scripts,dst=/tmp/onejob-scripts,readonly"
      --mount "type=bind,src=$PATCH_DIR,dst=/tmp/onejob-patches,readonly"
      --mount "type=bind,src=$JOB_REPORT_DIR,dst=/tmp/onejob-reports"
      --mount "type=bind,src=$JOB_DIR/github-token,dst=/tmp/onejob-github-token,readonly"
    )
    if ! docker run --rm --user "$RUN_UID:$RUN_GID" \
      "${PUBLISH_MOUNTS[@]}" \
      -e "ONEJOB_ID=$JOB_ID" -e "ONEJOB_META_FILE=/tmp/onejob-metadata.json" \
      -e "ONEJOB_PATCH_DIR=/tmp/onejob-patches" -e "ONEJOB_TOKEN_FILE=/tmp/onejob-github-token" \
      -e "ONEJOB_REPORT_PATH=/tmp/onejob-reports/$JOB_ID.txt" \
      --entrypoint python "$IMAGE" /tmp/onejob-scripts/git.py publish; then
      JOB_EXIT=1
    fi
  fi
fi

if [[ "$WORKER_EXIT" != "0" ]]; then
  echo "ONE worker exited with status $WORKER_EXIT; GitHub publication skipped." >&2
  JOB_EXIT="$WORKER_EXIT"
fi
exit "$JOB_EXIT"
