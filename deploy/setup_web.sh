#!/usr/bin/env bash
# Idempotent setup for the HAYES web app (Flask via gunicorn, behind nginx) on a
# VM that may be completely fresh.
#
# Uses nginx + certbot rather than Caddy: on a VM that's already hosting another
# site (a very real scenario -- this repo's own production VM already ran nginx
# for an unrelated personal site before this script ever touched it), nginx is
# already the thing bound to 80/443. This script only ever adds/updates its own
# server block (sites-available/hayesvip.shop); it never touches any other
# nginx site already configured on the box.
#
# Run as root: sudo bash deploy/setup_web.sh
#
# Safe to re-run: every step either checks before acting or is naturally idempotent
# (copying a file, `pip install -e .`, `systemctl enable`, `certbot --nginx` when a
# valid cert already exists), and the service-starting steps always restart/reload
# so a re-run after a fix actually takes effect. Cloning the private repo is the
# one step that can't be scripted end-to-end (a deploy key has to be pasted into
# GitHub's UI in between) -- if that hasn't happened yet, this script creates the
# service account, prints the exact next commands, and exits cleanly so you can
# re-run it once the clone is done.
set -euo pipefail

REPO_DIR=/opt/hayes-bot
SERVICE_USER=hayesbot
DOMAIN=hayesvip.shop
WWW_DOMAIN=www.hayesvip.shop
NGINX_SITE_DEST=/etc/nginx/sites-available/hayesvip.shop
NGINX_ENABLED_LINK=/etc/nginx/sites-enabled/hayesvip.shop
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
  sudo -u $SERVICE_USER sh -c "ssh-keyscan -H github.com >> $REPO_DIR/.ssh/known_hosts"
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
    cat > /etc/hayes-bot.env <<ENVEOF
# Placeholder values. sudoedit /etc/hayes-bot.env and replace before this is real.
HAYES_DATABASE_PATH=/var/lib/hayes-bot/hayes.sqlite3

DISCORD_CLIENT_ID=replace-with-oauth-client-id
DISCORD_CLIENT_SECRET=replace-with-oauth-client-secret
DISCORD_REDIRECT_URI=https://$WWW_DOMAIN/callback
FLASK_SECRET_KEY=replace-with-a-long-random-value

# Comma-separated Discord user IDs that are always admins, regardless of the
# profiles table -- bootstraps the first approver. Without at least one real ID
# here, no one can ever reach /staff to approve anyone.
HAYES_SARKAAR_DISCORD_IDS=replace-with-your-discord-id
ENVEOF
    echo "Created /etc/hayes-bot.env with placeholder values."
    ENV_NEEDS_ATTENTION=1
elif grep -q '^DISCORD_CLIENT_ID=replace-with-oauth-client-id$' /etc/hayes-bot.env 2>/dev/null \
    || grep -q '^FLASK_SECRET_KEY=replace-with-a-long-random-value$' /etc/hayes-bot.env 2>/dev/null \
    || grep -q '^HAYES_SARKAAR_DISCORD_IDS=replace-with-your-discord-id$' /etc/hayes-bot.env 2>/dev/null; then
    echo "/etc/hayes-bot.env exists but still has placeholder OAuth/admin values."
    ENV_NEEDS_ATTENTION=1
else
    echo "OK: /etc/hayes-bot.env exists and its OAuth/admin placeholders have been replaced."
fi
if [ "$ENV_NEEDS_ATTENTION" -eq 1 ]; then
    echo "Continuing setup so nginx/TLS/systemd are all in place, but login will not"
    echo "work until you run: sudoedit /etc/hayes-bot.env and fill in the real"
    echo "DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, a generated FLASK_SECRET_KEY"
    echo "(python3 -c \"import secrets; print(secrets.token_hex())\"), and your own"
    echo "Discord user ID in HAYES_SARKAAR_DISCORD_IDS, then:"
    echo "  sudo systemctl restart hayes-web"
fi

log "Installing the hayes-web systemd unit"
install -o root -g root -m 644 "$REPO_DIR/deploy/hayes-web.service" "$SYSTEMD_DIR/hayes-web.service"

log "Reloading systemd and starting/restarting hayes-web"
systemctl daemon-reload
systemctl enable hayes-web
systemctl restart hayes-web

log "Installing nginx and certbot (skipped if already installed)"
if ! command -v nginx >/dev/null 2>&1 || ! command -v certbot >/dev/null 2>&1; then
    apt-get update
    apt-get install -y nginx certbot python3-certbot-nginx
else
    echo "nginx and certbot are already installed."
fi

log "Installing this app's nginx site (leaves every other site on this box untouched)"
# Only write the starter (port 80) site on a first run. Once certbot has added
# its TLS blocks, rewriting would strip them, and hand edits must not be undone.
if [ -f "$NGINX_SITE_DEST" ] && grep -q ssl_certificate "$NGINX_SITE_DEST"; then
    echo "$NGINX_SITE_DEST already has TLS configured; leaving it as is."
    NGINX_SITE_TARGET=/dev/null
else
    NGINX_SITE_TARGET="$NGINX_SITE_DEST"
fi
cat > "$NGINX_SITE_TARGET" <<NGINXEOF
server {
	listen 80;
	listen [::]:80;

	server_name $DOMAIN $WWW_DOMAIN;

	# Google Form responses arrive with their photos attached.
	client_max_body_size 50m;

	location / {
		proxy_pass http://127.0.0.1:8000;
		proxy_set_header Host \$host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
		proxy_set_header X-Forwarded-Proto \$scheme;
	}
}
NGINXEOF
ln -sf "$NGINX_SITE_DEST" "$NGINX_ENABLED_LINK"
nginx -t
systemctl enable nginx
systemctl reload nginx 2>/dev/null || systemctl start nginx
echo "nginx site installed and reloaded."

log "Requesting/renewing the TLS certificate via certbot"
if certbot certificates 2>/dev/null | grep -q "Domains: .*$DOMAIN"; then
    echo "A certificate for $DOMAIN already exists; certbot's own timer handles renewal."
else
    certbot --nginx -d "$DOMAIN" -d "$WWW_DOMAIN" --non-interactive --agree-tos \
        --redirect --no-eff-email -m "admin@$DOMAIN"
fi

log "Final status: hayes-web"
systemctl status hayes-web --no-pager || true
echo "--- last 20 log lines (hayes-web) ---"
journalctl -u hayes-web -n 20 --no-pager || true

log "Final status: nginx"
systemctl status nginx --no-pager || true

log "Done."
if [ "$ENV_NEEDS_ATTENTION" -eq 1 ]; then
    echo "Reminder: /etc/hayes-bot.env still has placeholder OAuth values -- login"
    echo "will not work for real yet. Fill it in, then: sudo systemctl restart hayes-web"
fi
echo "If hayes-web or the certbot step above didn't succeed, that output is almost"
echo "always the actual cause -- a common one is DNS for $DOMAIN/$WWW_DOMAIN not"
echo "having propagated to this VM's IP yet; wait a few minutes and re-run."
