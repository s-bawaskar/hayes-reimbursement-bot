# Azure VPS Deployment

This guide covers deploying the HAYES web app to an Azure Linux VM (Ubuntu 22.04/24.04
LTS). gunicorn serves `hayes_bot.web.app:create_app()` on `127.0.0.1:8000`, **nginx**
reverse-proxies `hayesvip.shop`/`www.hayesvip.shop` to it, and **certbot** obtains and
auto-renews the TLS certificate (its own installed systemd timer handles renewal, no
cron entry needed). Login is "Sign in with Discord" via OAuth2 -- this is unrelated to
running a Discord bot; the app never connects to Discord's gateway.

**Why nginx and not Caddy**: the original plan here used Caddy, which is simpler to
configure for a single-purpose VM. In practice, this repo's own production VM
(`hayesvip.shop`) turned out to already be running nginx for an unrelated personal
site on the same box, already bound to 80/443 -- a genuinely likely scenario for
anyone reusing a VM they already have rather than provisioning a dedicated one.
`setup_web.sh` therefore uses nginx + certbot, the same tooling most people already
have if they're already hosting something else, and only ever writes/manages its own
`sites-available/hayesvip.shop` file -- it never touches any other site's nginx config
already on the box.

## Automated setup

Run as root, safe to re-run after fixing something or after the manual clone step below:

```bash
sudo bash deploy/setup_web.sh
```

It handles a **completely fresh VM**:

1. Checks it's running as root.
2. Creates the `hayesbot` system user and `/opt/hayes-bot`, `/var/lib/hayes-bot`,
   `/var/log/hayes-bot` if they don't exist yet (idempotent -- skipped if already there).
3. Checks whether `/opt/hayes-bot` is actually a git checkout. **If not**, it prints the
   exact `ssh-keygen`/deploy-key/`git clone` commands and exits cleanly -- cloning a
   private repo needs a deploy key pasted into GitHub's UI, which is the one step that
   genuinely can't be scripted unattended. Re-run the script once that's done.
4. Creates the venv and runs `pip install -e .` if the venv doesn't exist yet.
5. Creates `/etc/hayes-bot.env` with placeholder values if it doesn't exist (or warns if
   it still has placeholder OAuth values) -- the script continues either way so nginx/TLS/
   systemd all get set up in the same run, but login won't work until real secrets are in.
6. Copies `deploy/hayes-web.service` to `/etc/systemd/system/`, `daemon-reload`s, enables
   and restarts `hayes-web`.
7. Installs `nginx`/`certbot`/`python3-certbot-nginx` from the standard Ubuntu archive
   (no third-party repo needed), skipped if already installed.
8. Writes `/etc/nginx/sites-available/hayesvip.shop` (a plain HTTP reverse-proxy block to
   `127.0.0.1:8000`) and symlinks it into `sites-enabled` -- every other site already
   configured on the box is left completely alone. Validates with `nginx -t`, reloads.
9. Runs `certbot --nginx -d hayesvip.shop -d www.hayesvip.shop`, skipped if a certificate
   for the domain already exists (checked via `certbot certificates`) -- certbot's own
   `--nginx` plugin edits the site file in place to add the SSL server block and the
   HTTP->HTTPS redirect, the same way it would if you ran it by hand.
10. Prints `systemctl status` and the last 20 log lines for `hayes-web`, plus nginx's
    status, unconditionally -- even if something above failed -- so a failure is visible
    immediately instead of requiring a follow-up SSH session to diagnose.

### What this script cannot do (outside the repo, do these yourself)

- **DNS**: add an A record for `hayesvip.shop` (and `www.hayesvip.shop`) at your
  registrar, pointed at this VM's public IP. certbot can't complete its HTTP-01
  challenge (and so can't obtain a TLS certificate) until this resolves correctly.
- **Azure NSG**: open inbound 80 and 443 on this VM's NSG (its resource group/VM name
  depend on how it was created -- check the Networking blade shown in the Portal, or
  `az vm show`/`az network nsg list` if unsure which NSG is attached):
  ```bash
  az vm open-port --resource-group <this-vm's-resource-group> --name <this-vm's-name> --port 80 --priority 110
  az vm open-port --resource-group <this-vm's-resource-group> --name <this-vm's-name> --port 443 --priority 120
  ```
- **Discord Developer Portal**: add `https://www.hayesvip.shop/callback` under that
  application's OAuth2 -> Redirects, exactly as written -- Discord rejects any callback
  URI not registered there first.
- **Production secrets**: `sudoedit /etc/hayes-bot.env` and fill in the real
  `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, a freshly generated
  `FLASK_SECRET_KEY`, and your own Discord user ID in `HAYES_SARKAAR_DISCORD_IDS`
  (without it, no one can ever reach `/staff`). You can do this before or after
  running `setup_web.sh` -- it creates that file with placeholders if it's missing
  and warns if they're still placeholders, but starts the service either way; just
  `sudo systemctl restart hayes-web` after editing if you fill them in afterward.

## Environment variables

Live in `/etc/hayes-bot.env`:

```text
HAYES_DATABASE_PATH=/var/lib/hayes-bot/hayes.sqlite3

DISCORD_CLIENT_ID=replace-with-oauth-client-id
DISCORD_CLIENT_SECRET=replace-with-oauth-client-secret
DISCORD_REDIRECT_URI=https://www.hayesvip.shop/callback
FLASK_SECRET_KEY=replace-with-a-long-random-value

# Comma-separated Discord user IDs that are always admins, regardless of the
# profiles table -- bootstraps the first approver. Without at least one real ID
# here, no one can ever reach /staff to approve anyone.
HAYES_SARKAAR_DISCORD_IDS=replace-with-your-discord-id

# Optional: Discord webhook for the Sunday 6 PM IST commission reminder (see
# "Commission reminder" below). Unset, the reminder only logs.
HAYES_REMINDER_WEBHOOK_URL=https://discord.com/api/webhooks/...
# Optional: role tagged by the reminder. Defaults to the staff role.
# HAYES_REMINDER_ROLE_ID=998649460705988688
```

`DISCORD_CLIENT_ID`/`DISCORD_CLIENT_SECRET`/`DISCORD_REDIRECT_URI` come from a Discord
application's **OAuth2** page (Application -> OAuth2 -> General). Generate
`FLASK_SECRET_KEY` with `python -c "import secrets; print(secrets.token_hex())"`.

`HAYES_SARKAAR_DISCORD_IDS` is the entire admin bootstrap: there is no admin-granting UI
for the very first admin (something has to approve the first approver), so at least one
real Discord ID must be listed here before anyone can reach `/staff`. Everyone else signs
in with Discord, fills in an in-game name + CID once, and sits at `pending` until a
`HAYES_SARKAAR_DISCORD_IDS` admin approves them from `/staff`.

## Updates

### Automatic (`hayes-bot-deploy.timer`)

Every 5 minutes, `scripts/auto_deploy.sh` runs as a `systemd` oneshot: it fetches
`origin/main`, and if there are new commits, runs the test suite against them first (in a
throwaway `git worktree`, so the live checkout isn't touched), then fast-forwards,
reinstalls the package, and restarts `hayes-web`. If it's already up to date it's a no-op.
If the tests fail, nothing is deployed and the log says `tests FAILED for <sha>`; that
commit is recorded in `/var/lib/hayes-bot/deploy-failed-rev` so it isn't re-tested every
5 minutes, and the next push is tested fresh. Nothing runs if the pull
wouldn't be a clean fast-forward (e.g. the VM's checkout has diverged) -- the script
aborts before touching the running service, so a bad state on the VM never gets silently
overwritten.

```bash
sudo cp deploy/systemd/hayes-bot-deploy.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-deploy.timer /etc/systemd/system/
sudo chmod +x /opt/hayes-bot/scripts/auto_deploy.sh
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-bot-deploy.timer
```

Watch it with:

```bash
journalctl -u hayes-bot-deploy -f
systemctl list-timers hayes-bot-deploy.timer
```

A push to `main` should show up on the VM within about 5 minutes with no one needing to
SSH in. Take a database backup before schema or workflow changes -- do not merge
untested changes to `main` while the deploy timer is enabled, since it ships them within
minutes with no review gate in between.

### Manual

```bash
cd /opt/hayes-bot
sudo systemctl stop hayes-web
sudo -u hayesbot git pull --ff-only
sudo -u hayesbot .venv/bin/pip install -e .
sudo systemctl start hayes-web
journalctl -u hayes-web -n 100 --no-pager
```

## Backups

```bash
sudo cp deploy/systemd/hayes-bot-backup.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-bot-backup.timer
sudo systemctl start hayes-bot-backup.service   # verify the first run
sudo -u hayesbot ls -l /var/lib/hayes-bot/backups
```

A backup on the same VM does not protect against VM deletion or disk failure, so each
nightly backup is also uploaded to Azure Blob Storage when `HAYES_BACKUP_SAS_URL` is set
in `/etc/hayes-bot.env`:

1. Create a Storage account (Standard, LRS is fine) and a **private** container, e.g.
   `db-backups`.
2. Under the storage account's **Data management → Lifecycle management**, add a rule
   that deletes blobs 60 days after creation, so off-site copies don't pile up forever.
3. On the container, **Shared access tokens**: signing method *Account key*, permissions
   **Create** and **Write** only (not Read, Delete, or List), expiry about a year out,
   HTTPS only. Copy the **Blob SAS URL**.
4. On the VM, add `HAYES_BACKUP_SAS_URL=<that URL>` to `/etc/hayes-bot.env`, then run
   `sudo systemctl start hayes-bot-backup.service` and check
   `journalctl -u hayes-bot-backup -n 5` for `Uploaded backup off-site`.

The token can only add files, so a compromised VM can't read or delete the off-site
copies. Put a reminder in your calendar to make a new token before this one expires --
once it does, the backup service fails (visible in `systemctl --failed`) and backups
stay local-only until it's replaced. The SAS token is never printed to the journal.

## Uptime monitoring

`GET /healthz` is an unauthenticated liveness check (touches the database, not just "is
the process running") returning `{"status": "ok"}` / 200, or 503 if the database is
unreachable. `scripts/healthcheck.sh` polls it every 5 minutes and only alerts on
Discord when the state actually *changes* (up->down or down->up), not on every failed
check, so an outage doesn't spam the channel:

```bash
sudo cp deploy/systemd/hayes-web-healthcheck.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-web-healthcheck.timer /etc/systemd/system/
sudo chmod +x /opt/hayes-bot/scripts/healthcheck.sh
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-web-healthcheck.timer
```

Alerts are optional: without a webhook configured, state changes still land in
`journalctl -u hayes-web-healthcheck`, just not on Discord. To also get a Discord ping,
create a webhook in whatever channel/server you want alerts in (Server Settings ->
Integrations -> Webhooks -> New Webhook -> Copy URL) and add its URL to
`/etc/hayes-bot.env`:

```
HAYES_HEALTHCHECK_WEBHOOK_URL=https://discord.com/api/webhooks/...
```

The next timer run picks up the env file fresh; no restart necessary. Verify with:

```bash
sudo systemctl start hayes-web-healthcheck.service
journalctl -u hayes-web-healthcheck -n 5 --no-pager
```

## nginx guard

nginx fronts every site on this VM, so one bad config line takes all of them down. nginx
only reads its config on start or reload, so a broken edit can sit unnoticed until the
next restart (the daily `apt-daily-upgrade` restarts it). This happened on 2026-10-16: a
repeated `client_max_body_size` line made the 06:11 UTC restart fail and both sites went
dark for about 3 hours.

`scripts/nginx_guard.sh` runs as root every 2 minutes (`hayes-nginx-guard.timer`):

- Config valid: saves a snapshot of `/etc/nginx` to `/var/lib/hayes-bot/nginx-guard/last-good.tar.gz`, and starts nginx if it is stopped.
- Config broken: keeps a copy of the broken config as `broken-<timestamp>.tar.gz` in that folder, restores the last-good snapshot, and starts nginx.
- Posts to `HAYES_HEALTHCHECK_WEBHOOK_URL` (if set) whenever it has to act.

```bash
sudo cp deploy/systemd/hayes-nginx-guard.service deploy/systemd/hayes-nginx-guard.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-nginx-guard.timer
```

When hand-editing nginx on the VM, always run `sudo nginx -t` before `sudo systemctl reload nginx`.
`deploy/setup_web.sh` only writes the starter site file on a first run; once certbot has
added TLS it leaves the file alone.

## Commission reminder

Every Sunday at 6 PM IST, `scripts/commission_reminder.py` posts to the
`HAYES_REMINDER_WEBHOOK_URL` webhook. It tags the staff role (`HAYES_REMINDER_ROLE_ID`,
default `998649460705988688`) and either lists who still hasn't paid this week's
commission or says everyone has. It follows the same rules as the site's Sunday banner:
approved staff only, no Manager/Boss/Sarkaar, none of the `HAYES_SARKAAR_DISCORD_IDS`.
It posts at most once per week, and only on Sunday from 6 PM IST, so a catch-up run after
a reboot on Monday doesn't post a stale reminder.

```bash
sudo cp deploy/systemd/hayes-web-reminder.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-web-reminder.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-web-reminder.timer
systemctl list-timers hayes-web-reminder.timer --no-pager
```

To send a test post right away (any day; doesn't count as this week's reminder):

```bash
sudo systemd-run --wait --pipe -p User=hayesbot -p EnvironmentFile=/etc/hayes-bot.env   /opt/hayes-bot/.venv/bin/python /opt/hayes-bot/scripts/commission_reminder.py   --database /var/lib/hayes-bot/hayes.sqlite3 --state-file /tmp/reminder-test --force
```

## Google Sheets sync

The site writes its data into "Site ..." tabs of the shop's existing spreadsheets (Roster,
Commission, Tow, plus employee records/history and the audit log) every 15 minutes, and on
demand from the root-only **Google Sheets** page. Hand-made tabs are never touched.

1. In Google Cloud, enable the Google Sheets API and create a service account + JSON key.
2. Share each spreadsheet with the service account's email as **Editor**.
3. Put the key on the VM and set the env vars in `/etc/hayes-bot.env`:

```bash
sudo install -o hayesbot -g hayesbot -m 600 sheets-key.json /etc/hayes-sheets-key.json
# /etc/hayes-bot.env
HAYES_GOOGLE_SERVICE_ACCOUNT_FILE=/etc/hayes-sheets-key.json
HAYES_SHEET_ROSTER_ID=<id or full URL>
HAYES_SHEET_COMMISSION_ID=<id or full URL>
HAYES_SHEET_TOW_ID=<id or full URL>
# HAYES_SHEET_RECORDS_ID=   (employee records; defaults to the roster workbook)
HAYES_SHEET_HISTORY_ID=<id or full URL>   # employee history + audit log
```

4. Install the dependency and the timer, then restart the site:

```bash
/opt/hayes-bot/.venv/bin/pip install -e /opt/hayes-bot
sudo cp deploy/systemd/hayes-web-sheets-sync.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-web-sheets-sync.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-web-sheets-sync.timer
```

## Azure cost reminder

Charges apply for compute, storage, public IP, snapshots, and data transfer. Check the
Azure Cost Management + Billing blade and set a budget alert before leaving this running
unattended.

## Confirming it's live

1. `systemctl status hayes-web` shows `active (running)`.
2. `curl -s https://hayesvip.shop/healthz` returns `{"status": "ok"}`.
3. "Sign in with Discord" on the site completes and lands on `/pending` or the dashboard.
4. `journalctl -u hayes-web -n 50 --no-pager` shows a clean startup with no repeated
   errors.

---

## Credentials checklist

The repo owner should send whoever runs this setup the following values, **not** by
pasting them in plain chat/Discord -- use a password manager share (1Password,
Bitwarden) or a secret-sharing tool:

| Value | Where to get it | Required? |
|---|---|---|
| `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` | Discord Developer Portal -> Application -> OAuth2 -> General | Yes |
| SSH access to the Azure VM | Whoever provisioned it | N/A |
| GitHub deploy key / repo access | Generated on the VM (per `setup_web.sh`'s prompt) and approved in GitHub by whoever has repo admin | Yes |

Nothing above should ever be committed to git -- `.env` and `*.sqlite3` are already in
`.gitignore`. The only file that should reference these values is `/etc/hayes-bot.env` on
the VM itself, owned by `root:hayesbot` with mode `640`.
