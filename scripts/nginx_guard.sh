#!/usr/bin/env bash
# Keep nginx (which fronts every site on this VM) from staying down because of a
# bad config. Runs as root from the hayes-nginx-guard systemd timer.
#
# - Config valid and nginx running: snapshot /etc/nginx as "last good".
# - Config valid but nginx stopped: start it.
# - Config broken: restore the last-good snapshot, retest, start nginx.
# Posts to the Discord webhook (HAYES_HEALTHCHECK_WEBHOOK_URL) whenever it has
# to act. The broken config is kept in $STATE_DIR so the cause can be found.
set -uo pipefail

STATE_DIR=/var/lib/hayes-bot/nginx-guard
GOOD="$STATE_DIR/last-good.tar.gz"
LOG_TAG="hayes-nginx-guard"
mkdir -p "$STATE_DIR"

alert() {
    echo "$LOG_TAG: $1"
    if [ -n "${HAYES_HEALTHCHECK_WEBHOOK_URL:-}" ]; then
        curl -fsS -X POST -H "Content-Type: application/json" \
            -d "{\"content\": \"$1\"}" "$HAYES_HEALTHCHECK_WEBHOOK_URL" >/dev/null \
            || echo "$LOG_TAG: failed to post Discord webhook alert"
    fi
}

if nginx -t >/dev/null 2>&1; then
    if ! systemctl is-active --quiet nginx; then
        systemctl start nginx
        alert "nginx was stopped with a valid config; started it again."
    fi
    tar -czf "$GOOD.tmp" -C / etc/nginx && mv "$GOOD.tmp" "$GOOD"
    exit 0
fi

error=$(nginx -t 2>&1 | grep -m1 emerg)
broken="$STATE_DIR/broken-$(date +%Y%m%d-%H%M%S).tar.gz"
tar -czf "$broken" -C / etc/nginx

if [ ! -f "$GOOD" ]; then
    alert "nginx config is BROKEN and there is no last-good snapshot to restore: $error"
    exit 1
fi

tar -xzf "$GOOD" -C /
if nginx -t >/dev/null 2>&1; then
    systemctl start nginx
    alert "nginx config was BROKEN ($error); restored the last good config and started nginx. Broken copy: $broken"
else
    alert "nginx config is BROKEN and the last-good snapshot also fails: $error"
    exit 1
fi
