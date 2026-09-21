#!/usr/bin/env bash
# Idempotent setup for the HAYES web app (Flask via gunicorn, behind Caddy) on a
# VM that may be completely fresh -- this VM runs the website only; the Discord
# bot is hosted elsewhere and this script never touches/starts hayes-bot.
#
# Run as root: sudo bash deploy/setup_web.sh
#
# Safe to re-run: every step either checks before acting or is naturally idempotent
# (copying a file, `pip install -e .`, `systemctl enable`), and the service-starting
# steps always restart/reload so a re-run after a fix actually takes effect. Cloning
# the private repo is the one step that can't be scripted end-to-end (a deploy key
# has to be pasted into GitHub's UI in between) -- if that hasn't happened yet, this
# script creates the service account, prints the exact next commands, and exits
# cleanly so you can re-run it once the clone is done.
set -euo pipefail

REPO_DIR=/opt/hayes-bot
SERVICE_USER=hayesbot
CADDYFILE_DEST=/etc/caddy/Caddyfile
SYSTEMD_DIR=/etc/systemd/system
GIT_REMOTE="git@github.com:s-bawaskar/hayes-reimbursement-bot.git"

log() {
    echo
    echo "==> $1"
}

if [ "$(id -u)" -ne 0 ]; then
    echo "This script must be run as root: sudo bash deploy/setup_web.sh" >&2
    exit 1
fi

log "Ensuring the hayesbot service account and directories exist"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --home "$REPO_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
    echo "Created system user: $SERVICE_USER"
else
    echo "User $SERVICE_USER already exists."
fi
mkdir -p "$REPO_DIR" /var/lib/hayes-bot/backups /var/log/hayes-bot
chown -R "$SERVICE_USER:$SERVICE_USER" "$REPO_DIR" /var/lib/hayes-bot /var/log/hayes-bot

log "Checking the repository is cloned"
if [ ! -d "$REPO_DIR/.git" ]; then
    cat <<EOF

$REPO_DIR isn't a git checkout yet. Cloning a private repo needs a deploy key
approved in GitHub's UI, which can't happen inside an unattended script -- do this
now (still as root, or open a new shell), then re-run this script:

  sudo -u $SERVICE_USER ssh-keygen -t ed25519 -C "$(hostname)-web" -f $REPO_DIR/.ssh/id_ed25519 -N ""
  sudo -u $SERVICE_USER cat $REPO_DIR/.ssh/id_ed25519.pub
  # Copy that key to: https://github.com/s-bawaskar/hayes-reimbursement-bot/settings/keys
  #   -> Add deploy key (read-only is enough)
  sudo -u $SERVICE_USER ssh-keyscan -H github.com >> $REPO_DIR/.ssh/known_hosts
  sudo -u $SERVICE_USER git clone $GIT_REMOTE $REPO_DIR

Then re-run: sudo bash $REPO_DIR/deploy/setup_web.sh
EOF
    exit 0
fi
echo "OK: $REPO_DIR is a git checkout."

log "Ensuring the virtualenv exists and the project is installed"
if [ ! -x "$REPO_DIR/.venv/bin/python" ]; then
    runuser -u "$SERVICE_USER" -- python3 -m venv "$REPO_DIR/.venv"
    echo "Created venv at $REPO_DIR/.venv"
fi
runuser -u "$SERVICE_USER" -- "$REPO_DIR/.venv/bin/pip" install -e "$REPO_DIR"

log "Checking /etc/hayes-bot.env"
ENV_NEEDS_ATTENTION=0
if [ ! -f /etc/hayes-bot.env ]; then
    install -o root -g "$SERVICE_USER" -m 640 /dev/null /etc/hayes-bot.env
    cat > /etc/hayes-bot.env <<'ENVEOF'
# Placeholder values. sudoedit /etc/hayes-bot.env and replace before this is real.
#
# DISCORD_BOT_TOKEN is required by Settings() even though this VM only runs the
# website -- the bot is hosted elsewhere. Any non-empty value works; the web app
# never reads it.
DISCORD_BOT_TOKEN=unused-web-only-deployment
HAYES_DATABASE_PATH=/var/lib/hayes-bot/hayes.sqlite3
HAYES_TIMEZONE=Asia/Kolkata
HAYES_REGISTERED_CHANNEL_IDS=
HAYES_RECONCILE_LIMIT=500
HAYES_LOG_LEVEL=INFO

DISCORD_CLIENT_ID=replace-with-oauth-client-id
DISCORD_CLIENT_SECRET=replace-with-oauth-client-secret
DISCORD_REDIRECT_URI=https://www.hayesvip.shop/callback
FLASK_SECRET_KEY=replace-with-a-long-random-value
ENVEOF
    echo "Created /etc/hayes-bot.env with placeholder values."
    ENV_NEEDS_ATTENTION=1
elif grep -q '^DISCORD_CLIENT_ID=replace-with-oauth-client-id$' /etc/hayes-bot.env 2>/dev/null \
    || grep -q '^FLASK_SECRET_KEY=replace-with-a-long-random-value$' /etc/hayes-bot.env 2>/dev/null; then
    echo "/etc/hayes-bot.env exists but still has placeholder OAuth values."
    ENV_NEEDS_ATTENTION=1
else
    echo "OK: /etc/hayes-bot.env exists and its OAuth placeholders have been replaced."
fi
if [ "$ENV_NEEDS_ATTENTION" -eq 1 ]; then
    echo "Continuing setup so Caddy/TLS/systemd are all in place, but login will not"
    echo "work until you run: sudoedit /etc/hayes-bot.env and fill in the real"
    echo "DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, and a generated FLASK_SECRET_KEY"
    echo "(python3 -c \"import secrets; print(secrets.token_hex())\"), then:"
    echo "  sudo systemctl restart hayes-web"
fi

log "Installing Caddy (skipped if already installed)"
if command -v caddy >/dev/null 2>&1; then
    echo "Caddy is already installed: $(caddy version)"
else
    apt-get update
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        | tee /etc/apt/sources.list.d/caddy-stable.list
    apt-get update
    apt-get install -y caddy
    echo "Installed: $(caddy version)"
fi

log "Installing the Caddyfile and validating it"
install -o root -g root -m 644 "$REPO_DIR/deploy/Caddyfile" "$CADDYFILE_DEST"
caddy validate --config "$CADDYFILE_DEST"
echo "Caddyfile installed at $CADDYFILE_DEST and validated."

log "Installing the hayes-web systemd unit"
install -o root -g root -m 644 "$REPO_DIR/deploy/hayes-web.service" "$SYSTEMD_DIR/hayes-web.service"

log "Reloading systemd and starting/restarting hayes-web"
systemctl daemon-reload
systemctl enable hayes-web
systemctl restart hayes-web

log "Starting or reloading Caddy"
systemctl enable caddy
if systemctl is-active --quiet caddy; then
    systemctl reload caddy
else
    systemctl start caddy
fi

log "Final status: hayes-web"
systemctl status hayes-web --no-pager || true
echo "--- last 20 log lines (hayes-web) ---"
journalctl -u hayes-web -n 20 --no-pager || true

log "Final status: caddy"
systemctl status caddy --no-pager || true
echo "--- last 20 log lines (caddy) ---"
journalctl -u caddy -n 20 --no-pager || true

log "Done."
if [ "$ENV_NEEDS_ATTENTION" -eq 1 ]; then
    echo "Reminder: /etc/hayes-bot.env still has placeholder OAuth values -- login"
    echo "will not work for real yet. Fill it in, then: sudo systemctl restart hayes-web"
fi
echo "If hayes-web shows anything other than 'active (running)' above, the log tail"
echo "is almost always the actual cause."
