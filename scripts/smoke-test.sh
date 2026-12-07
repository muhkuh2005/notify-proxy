#!/usr/bin/env bash
# Build the Docker image, start it the way production does and check that it
# serves: /health answers {"status": "ok"}, /admin accepts the admin password
# and rejects a request without credentials. Used by `make smoke` and by CI.
#
# Needs docker (with a local daemon: the port is published on 127.0.0.1) and
# curl on the host.
#
#   SMOKE_IMAGE      test this already built image instead of building one
#   SMOKE_WAIT_SECS  how long to wait for /health (default 60)
set -euo pipefail

WAIT_SECS="${SMOKE_WAIT_SECS:-60}"
ADMIN_USER=admin
RUN_ID="notify-proxy-smoke-$$-${RANDOM}"
CONTAINER="${RUN_ID}"
VOLUME="${RUN_ID}"
IID_FILE=""
started=0
passed=0

fail() {
  echo "smoke test FAILED: $*" >&2
  exit 1
}

cleanup() {
  if [ "${started}" = 1 ]; then
    if [ "${passed}" != 1 ]; then
      echo "---- docker logs ${CONTAINER} ----" >&2
      docker logs "${CONTAINER}" >&2 || true
      echo "---- end of docker logs ----" >&2
    fi
    docker rm -f "${CONTAINER}" >/dev/null 2>&1 || true
  fi
  docker volume rm -f "${VOLUME}" >/dev/null 2>&1 || true
  if [ -n "${IID_FILE}" ]; then
    # Drop the untagged image this run built (the build cache stays). Without
    # -f, an image that also carries a tag is left alone.
    [ ! -s "${IID_FILE}" ] || docker rmi "$(cat "${IID_FILE}")" >/dev/null 2>&1 || true
    rm -f "${IID_FILE}"
  fi
}
trap cleanup EXIT

cd "$(dirname "$0")/.."

# Random per run, never written to disk or passed on a command line.
ADMIN_PASSWORD="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
if [ -n "${GITHUB_ACTIONS:-}" ]; then
  echo "::add-mask::${ADMIN_PASSWORD}"
fi

if [ -n "${SMOKE_IMAGE:-}" ]; then
  IMAGE="${SMOKE_IMAGE}"
else
  # Run the image by ID, not by a shared tag that a parallel build could move.
  IID_FILE="$(mktemp)"
  docker build --iidfile "${IID_FILE}" .
  IMAGE="$(cat "${IID_FILE}")"
fi

# A fresh named volume for /data, so the SQLite file is created the same way
# as in production (a new named volume inherits the image's ownership of /data).
docker volume create "${VOLUME}" >/dev/null
started=1
ADMIN_PASSWORD="${ADMIN_PASSWORD}" docker run -d \
  --name "${CONTAINER}" \
  -e ADMIN_PASSWORD \
  -v "${VOLUME}:/data" \
  -p 127.0.0.1::8000 \
  "${IMAGE}" >/dev/null

running() {
  [ "$(docker inspect -f '{{.State.Running}}' "${CONTAINER}")" = true ]
}

# Docker drops the port mapping of a container that already exited.
PORT="$(docker port "${CONTAINER}" 8000/tcp 2>/dev/null | head -n1 | sed 's/.*://')" || true
if [ -z "${PORT}" ]; then
  running || fail "container exited right after start"
  fail "container port 8000 is not published"
fi
BASE="http://127.0.0.1:${PORT}"

# --noproxy: an http_proxy from the environment must not catch 127.0.0.1.
http() {
  curl --noproxy '*' -sS --max-time 5 "$@"
}

echo "Waiting up to ${WAIT_SECS}s for ${BASE}/health ..."
deadline=$((SECONDS + WAIT_SECS))
body=""
until body="$(http -f "${BASE}/health" 2>/dev/null)"; do
  running || fail "container exited before /health answered"
  [ "${SECONDS}" -lt "${deadline}" ] || fail "/health did not answer within ${WAIT_SECS}s"
  sleep 1
done

echo "${body}" | grep -Eq '"status" *: *"ok"' \
  || fail "/health returned ${body}, expected {\"status\": \"ok\"}"
echo "ok: /health -> ${body}"

status_of() {
  http -o /dev/null -w '%{http_code}' "$@" || true
}

# Credentials go to curl on stdin (-K -) so they stay out of the process list.
code="$(printf 'user = "%s:%s"\n' "${ADMIN_USER}" "${ADMIN_PASSWORD}" | status_of -K - "${BASE}/admin")"
[ "${code}" = 200 ] || fail "/admin with the admin password returned ${code}, expected 200"
echo "ok: /admin with credentials -> 200"

code="$(status_of "${BASE}/admin")"
[ "${code}" = 401 ] || fail "/admin without credentials returned ${code}, expected 401"
echo "ok: /admin without credentials -> 401"

passed=1
echo "smoke test passed"
