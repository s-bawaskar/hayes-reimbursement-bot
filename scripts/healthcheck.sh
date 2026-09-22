#!/usr/bin/env bash
# Poll /healthz and alert on Discord (if HAYES_HEALTHCHECK_WEBHOOK_URL is set)
# only when the site's health state actually changes, not on every run -- so
# a prolonged outage doesn't spam the channel every 5 minutes.
# Runs as the hayes-bot-web-healthcheck systemd timer.
set -uo pipefail

URL="${HAYES_HEALTHCHECK_URL:-https://www.hayesvip.shop/healthz}"
STATE_FILE="${HAYES_HEALTHCHECK_STATE_FILE:-/var/lib/hayes-bot/healthcheck_state}"
WEBHOOK_URL="${HAYES_HEALTHCHECK_WEBHOOK_URL:-}"
LOG_TAG="hayes-web-healthcheck"

http_code=$(curl -fsS -o /dev/null -w '%{http_code}' --max-time 10 "$URL" 2>/dev/null)
curl_exit=$?

if [ "$curl_exit" -eq 0 ] && [ "$http_code" = "200" ]; then
    new_state="ok"
else
    new_state="down"
fi

previous_state="unknown"
if [ -f "$STATE_FILE" ]; then
    previous_state=$(cat "$STATE_FILE")
fi
echo "$new_state" > "$STATE_FILE"

if [ "$new_state" = "$previous_state" ]; then
    echo "$LOG_TAG: $new_state (unchanged)"
    exit 0
fi

echo "$LOG_TAG: state changed $previous_state -> $new_state (http_code=$http_code curl_exit=$curl_exit)"

if [ -n "$WEBHOOK_URL" ]; then
    if [ "$new_state" = "down" ]; then
        message="\xf0\x9f\x94\xb4 hayesvip.shop is DOWN (http_code=$http_code)"
    else
        message="\xf0\x9f\x9f\xa2 hayesvip.shop is back up"
    fi
    curl -fsS -X POST -H "Content-Type: application/json" \
        -d "{\"content\": \"$message\"}" "$WEBHOOK_URL" >/dev/null \
        || echo "$LOG_TAG: failed to post Discord webhook alert"
fi
