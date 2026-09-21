#!/usr/bin/env bash
# Pull and apply new commits from origin/main, then restart the bot if anything changed.
# Runs as root via the hayes-bot-deploy systemd timer; git/pip run as the hayesbot service
# user so the working tree and venv stay owned by the same account the bot runs as.
set -euo pipefail

REPO_DIR=/opt/hayes-bot
SERVICE_USER=hayesbot
LOG_TAG="hayes-bot-deploy"

cd "$REPO_DIR"

runuser -u "$SERVICE_USER" -- git fetch origin main --quiet

LOCAL_REV=$(runuser -u "$SERVICE_USER" -- git rev-parse HEAD)
REMOTE_REV=$(runuser -u "$SERVICE_USER" -- git rev-parse origin/main)

if [ "$LOCAL_REV" = "$REMOTE_REV" ]; then
    echo "$LOG_TAG: up to date ($LOCAL_REV)"
    exit 0
fi

echo "$LOG_TAG: updating $LOCAL_REV -> $REMOTE_REV"
runuser -u "$SERVICE_USER" -- git pull --ff-only origin main
runuser -u "$SERVICE_USER" -- "$REPO_DIR/.venv/bin/pip" install -e .

# This same script/repo can be checked out on a bot-only VM, a web-only VM, or one
# running both -- restart whichever of hayes-bot/hayes-web is actually installed
# here rather than assuming both, so it doesn't abort partway on a VM missing one
# of them. Checking the unit file directly, rather than `systemctl list-unit-files`,
# since the latter exits 0 even when nothing matches.
if [ -f /etc/systemd/system/hayes-bot.service ]; then
    systemctl restart hayes-bot
    echo "$LOG_TAG: restarted hayes-bot at $REMOTE_REV"
fi
if [ -f /etc/systemd/system/hayes-web.service ]; then
    systemctl restart hayes-web
    echo "$LOG_TAG: restarted hayes-web at $REMOTE_REV"
fi
