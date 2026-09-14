# VPS Deployment

This guide assumes a Linux Amazon VPS and a deployment path of `/opt/hayes-bot`. Adjust paths if the existing bot already uses a different layout.

## 1. Create a restricted service account

```bash
sudo useradd --system --home /opt/hayes-bot --shell /usr/sbin/nologin hayesbot
sudo mkdir -p /opt/hayes-bot /var/lib/hayes-bot/backups /var/log/hayes-bot
sudo chown -R hayesbot:hayesbot /opt/hayes-bot /var/lib/hayes-bot /var/log/hayes-bot
```

Do not run the bot as root.

## 2. Install the project

```bash
sudo -u hayesbot git clone YOUR_PRIVATE_REPOSITORY /opt/hayes-bot
cd /opt/hayes-bot
sudo -u hayesbot python3 -m venv .venv
sudo -u hayesbot .venv/bin/pip install -e ".[dev]"
```

Use a private repository or another authenticated deployment method. Never place the Discord token in Git.

## 3. Create the protected environment file

```bash
sudo install -o root -g hayesbot -m 640 /dev/null /etc/hayes-bot.env
sudoedit /etc/hayes-bot.env
```

Set:

```text
DISCORD_BOT_TOKEN=replace-with-real-token
DISCORD_GUILD_ID=your-guild-id
DISCORD_ADMIN_ROLE_ID=your-admin-role-id
HAYES_DATABASE_PATH=/var/lib/hayes-bot/hayes.sqlite3
HAYES_TIMEZONE=Asia/Kolkata
HAYES_REGISTERED_CHANNEL_IDS=channel-id-1,channel-id-2
HAYES_RECONCILE_LIMIT=500
HAYES_LOG_LEVEL=INFO
HAYES_REMINDER_USER_ID=discord-user-id-to-ping-every-12-hours
```

The token must be accessible to the `hayesbot` group and must not be readable by other users.

## 4. Enable Discord permissions

In the Discord Developer Portal, enable **Message Content Intent** for the bot. Invite the bot with only the permissions it needs:

- View Channel
- Read Message History
- Send Messages
- Embed Links

Limit the bot to the intended guild and reimbursement channels.

## 5. Install the service

```bash
sudo cp deploy/systemd/hayes-bot.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-backup.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-bot.service
sudo systemctl enable --now hayes-bot-backup.timer
```

Inspect it with:

```bash
systemctl status hayes-bot --no-pager
journalctl -u hayes-bot -f
systemctl list-timers hayes-bot-backup.timer
```

## 6. Verify the first backup

```bash
sudo systemctl start hayes-bot-backup.service
sudo -u hayesbot ls -l /var/lib/hayes-bot/backups
```

Copy at least occasional backups to a separate private location. A backup on the same VPS does not protect against VPS deletion, disk failure, or account loss.

## 7. Safe updates

```bash
cd /opt/hayes-bot
sudo systemctl stop hayes-bot
sudo -u hayesbot git pull --ff-only
sudo -u hayesbot .venv/bin/pip install -e .
sudo systemctl start hayes-bot
journalctl -u hayes-bot -n 100 --no-pager
```

Take a database backup before schema or workflow changes. Do not update production directly from an untested branch.

## Recovery behavior

After a crash or VPS reboot, `systemd` restarts the process. On Discord reconnect, startup reconciliation scans the configured number of recent messages and message IDs prevent duplicate financial rows. Review the logs after recovery and confirm the current status command before finalization.

## Amazon cost reminder

This deployment uses no additional hosted service, but Amazon VPS charges may still apply for compute, storage, public IPv4, snapshots, or data transfer. Confirm free-tier eligibility and configure an AWS billing alert.