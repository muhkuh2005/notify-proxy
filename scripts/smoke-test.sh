#!/usr/bin/env bash
# Build the Docker image, start it the way production does and check that it
# serves: /health answers {"status": "ok"}, /admin accepts the admin password
# and rejects a request without credentials. Used by `make smoke` and by CI.
#
#   IMAGE       tag to build and run (default notify-proxy:smoke)
#   SKIP_BUILD  set to 1 to test an already built IMAGE
#   WAIT_SECS   how long to wait for /health (default 60)
set -euo pipefail

IMAGE="${IMAGE:-notify-proxy:smoke}"
WAIT_SECS="${WAIT_SECS:-60}"
ADMIN_USER=admin
RUN_ID="notify-proxy-smoke-$$-${RANDOM}"
CONTAINER="${RUN_ID}"
VOLUME="${RUN_ID}"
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
}
trap cleanup EXIT

cd "$(dirname "$0")/.."

# Random per run, never written to disk or passed on a command line.
ADMIN_PASSWORD="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
if [ -n "${GITHUB_ACTIONS:-}" ]; then
  echo "::add-mask::${ADMIN_PASSWORD}"
fi

if [ "${SKIP_BUILD:-0}" != 1 ]; then
  docker build -t "${IMAGE}" .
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

echo "Waiting up to ${WAIT_SECS}s for ${BASE}/health ..."
deadline=$((SECONDS + WAIT_SECS))
body=""
until body="$(curl -fsS --max-time 2 "${BASE}/health" 2>/dev/null)"; do
  running || fail "container exited before /health answered"
  [ "${SECONDS}" -lt "${deadline}" ] || fail "/health did not answer within ${WAIT_SECS}s"
  sleep 1
done

python3 -c 'import json, sys; sys.exit(json.loads(sys.argv[1]).get("status") != "ok")' "${body}" \
  || fail "/health returned ${body}, expected {\"status\": \"ok\"}"
echo "ok: /health -> ${body}"

status_of() {
  curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "$@"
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
