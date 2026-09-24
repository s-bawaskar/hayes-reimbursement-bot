#!/usr/bin/env bash
# Pull and apply new commits from origin/main, then restart the web app if anything changed.
# Runs as root via the hayes-bot-deploy systemd timer; git/pip run as the hayesbot service
# user so the working tree and venv stay owned by the same account the app runs as.
#
# A new commit is tested before it's deployed: it's checked out into a throwaway git
# worktree and the test suite runs against that code. If the tests fail, the live
# checkout isn't touched, and that commit is remembered so the timer doesn't re-run the
# suite against it every 5 minutes -- the next push gets tested fresh.
set -euo pipefail

REPO_DIR=/opt/hayes-bot
SERVICE_USER=hayesbot
LOG_TAG="hayes-bot-deploy"
FAILED_REV_FILE=/var/lib/hayes-bot/deploy-failed-rev

cd "$REPO_DIR"

as_service_user() {
    runuser -u "$SERVICE_USER" -- "$@"
}

as_service_user git fetch origin main --quiet

LOCAL_REV=$(as_service_user git rev-parse HEAD)
REMOTE_REV=$(as_service_user git rev-parse origin/main)

if [ "$LOCAL_REV" = "$REMOTE_REV" ]; then
    echo "$LOG_TAG: up to date ($LOCAL_REV)"
    exit 0
fi

if [ -f "$FAILED_REV_FILE" ] && [ "$(cat "$FAILED_REV_FILE")" = "$REMOTE_REV" ]; then
    echo "$LOG_TAG: $REMOTE_REV already failed its tests; waiting for a new push"
    exit 0
fi

echo "$LOG_TAG: testing $REMOTE_REV before deploying"
CHECK_DIR=$(as_service_user mktemp -d -t hayes-deploy-check.XXXXXX)
cleanup() {
    as_service_user git worktree remove --force "$CHECK_DIR" >/dev/null 2>&1 || true
    rm -rf "$CHECK_DIR"
}
trap cleanup EXIT

as_service_user git worktree add --detach --quiet "$CHECK_DIR" "$REMOTE_REV"
# pytest comes from the "dev" extra; install it into the app venv if it's missing.
if ! as_service_user "$REPO_DIR/.venv/bin/python" -c "import pytest" >/dev/null 2>&1; then
    as_service_user "$REPO_DIR/.venv/bin/pip" install --quiet "pytest>=8,<9"
fi
# PYTHONPATH puts the new commit's source ahead of the installed (current) package.
if ! (cd "$CHECK_DIR" && as_service_user env PYTHONPATH="$CHECK_DIR/src" \
        "$REPO_DIR/.venv/bin/python" -m pytest -q -p no:cacheprovider); then
    echo "$REMOTE_REV" > "$FAILED_REV_FILE"
    echo "$LOG_TAG: tests FAILED for $REMOTE_REV; not deploying (still running $LOCAL_REV)"
    exit 1
fi
rm -f "$FAILED_REV_FILE"

echo "$LOG_TAG: tests passed; updating $LOCAL_REV -> $REMOTE_REV"
as_service_user git pull --ff-only origin main
as_service_user "$REPO_DIR/.venv/bin/pip" install -e .

if [ -f /etc/systemd/system/hayes-web.service ]; then
    systemctl restart hayes-web
    echo "$LOG_TAG: restarted hayes-web at $REMOTE_REV"
fi
