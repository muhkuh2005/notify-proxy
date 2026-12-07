#!/usr/bin/env bash
# Triggers a Coolify deployment through its deploy webhook and polls the
# deployment until it reaches a terminal state. action.yml passes the inputs
# as environment variables. Missing or unusable configuration fails the step:
# a green deploy job must mean the deployment actually finished.
set -euo pipefail

LABEL="${LABEL:-coolify}"
WEBHOOK_URL="${WEBHOOK_URL:-}"
COOLIFY_TOKEN="${COOLIFY_TOKEN:-}"
POLL_INTERVAL_SECONDS="${POLL_INTERVAL_SECONDS:-5}"
POLL_MAX_ATTEMPTS="${POLL_MAX_ATTEMPTS:-144}"

# Bounds every request, so the attempt limit also bounds the wall time.
CURL_TIMEOUTS=(--connect-timeout 10 --max-time 30)

fail() {
  echo "::error::$LABEL: $*"
  exit 1
}

# Server-supplied text goes into the log on one line, so it cannot start a
# line with "::" and be run as a workflow command.
one_line() {
  local text="${1//$'\r'/ }"
  printf '%s' "${text//$'\n'/ }"
}

# Prints the value a jq filter selects. Runners without jq fall back to the
# first "<key>": "<value>" pair in the body.
json_field() {
  local filter="$1" key="$2" body="$3"
  if command -v jq >/dev/null 2>&1; then
    jq -r "$filter" 2>/dev/null <<<"$body" || true
  else
    grep -oE "\"$key\"[[:space:]]*:[[:space:]]*\"[^\"]+\"" <<<"$body" \
      | head -n 1 | sed -E 's/.*"([^"]+)"$/\1/' || true
  fi
}

poll_deployment() {
  local base="$1" uuid="$2"
  local attempt=0 last_status="" resp code body status

  echo "⏳ $LABEL: polling deployment $uuid"
  while [ "$attempt" -lt "$POLL_MAX_ATTEMPTS" ]; do
    # A failed request counts as "no status yet": the next attempt retries,
    # and the attempt limit still ends the loop.
    resp=$(curl -sS -L "${CURL_TIMEOUTS[@]}" -w '\n%{http_code}' \
      -X GET "$base/api/v1/deployments/$uuid" \
      -H "Authorization: Bearer $COOLIFY_TOKEN" \
      -H "Accept: application/json" || true)
    code="${resp##*$'\n'}"
    body="${resp%$'\n'*}"
    # Client errors other than "not found yet" or "slow down" do not go away
    # by retrying (e.g. a token without read access): fail now.
    if [[ "$code" =~ ^4[0-9][0-9]$ && "$code" != 404 && "$code" != 408 && "$code" != 429 ]]; then
      fail "status request rejected with HTTP $code: $(one_line "${body:0:300}")"
    fi
    status=$(one_line "$(json_field '.status // empty' status "$body")")

    if [ -z "$status" ]; then
      echo "   [attempt $((attempt + 1))] $LABEL: no status in response yet (HTTP $code)"
    elif [ "$status" != "$last_status" ]; then
      echo "   [attempt $((attempt + 1))] $LABEL: status=$status"
      last_status="$status"
    fi

    case "$status" in
      finished)
        echo "✅ $LABEL: deployment finished (uuid=$uuid)"
        return 0
        ;;
      failed | failed-with-errors | error)
        fail "deployment failed (status=$status, uuid=$uuid)"
        ;;
      cancelled-by-user | cancelled)
        fail "deployment cancelled (status=$status, uuid=$uuid)"
        ;;
    esac

    attempt=$((attempt + 1))
    sleep "$POLL_INTERVAL_SECONDS"
  done

  fail "polling timed out after $((POLL_MAX_ATTEMPTS * POLL_INTERVAL_SECONDS))s (last_status=${last_status:-unknown}, uuid=$uuid)"
}

[ -n "$WEBHOOK_URL" ] || fail "webhook URL is empty (is the webhook secret set?)"
[ -n "$COOLIFY_TOKEN" ] || fail "Coolify API token is empty (is the token secret set?)"
[[ "$POLL_INTERVAL_SECONDS" =~ ^(0|[1-9][0-9]{0,4})$ ]] \
  || fail "poll_interval_seconds must be a whole number of seconds (0-99999)"
[[ "$POLL_MAX_ATTEMPTS" =~ ^[1-9][0-9]{0,4}$ ]] \
  || fail "poll_max_attempts must be a whole number (1-99999)"

# A secret pasted with surrounding quotes or whitespace still yields the URL.
CLEAN_URL=$(grep -oE "https?://[^[:space:]\"'/]+[^[:space:]\"']*" <<<"$WEBHOOK_URL" | head -n 1 || true)
[ -n "$CLEAN_URL" ] || fail "could not parse an http(s) URL from the webhook secret"
BASE=$(grep -oE '^https?://[^/]+' <<<"$CLEAN_URL")

# Only the host is logged, without any user:password@ part: the cleaned URL
# can differ from the stored secret, and GitHub masks only the exact value.
LOG_HOST="${BASE#*://}"
LOG_HOST="${LOG_HOST##*@}"
echo "🚀 $LABEL: triggering deployment on $LOG_HOST"
# Coolify 4.2.0 rejects GET on /api/v1/deploy with 405; --post30x keeps
# the method across redirects, which -L would otherwise downgrade to GET.
if ! RESP=$(curl -sS -L "${CURL_TIMEOUTS[@]}" --post301 --post302 -X POST "$CLEAN_URL" \
  -H "Authorization: Bearer $COOLIFY_TOKEN" \
  -H "Accept: application/json"); then
  fail "trigger request failed"
fi

UUID=$(one_line "$(json_field '(.deployments[0].deployment_uuid // .deployment_uuid // .uuid // empty)' deployment_uuid "$RESP")")
if [ -z "$UUID" ]; then
  # The body is the only clue why Coolify refused (e.g. "Unauthenticated.").
  # Coolify does not echo the bearer token; the excerpt keeps the log short.
  fail "no deployment_uuid in the webhook response: $(one_line "${RESP:0:300}")"
fi
echo "   deployment_uuid=$UUID"

poll_deployment "$BASE" "$UUID"
