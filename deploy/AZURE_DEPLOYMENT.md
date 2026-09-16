# Azure VPS Deployment

This guide targets an Azure Linux VM (Ubuntu 22.04/24.04 LTS) and a deployment path of
`/opt/hayes-bot`. It is written for the **collaborator who has access to the Azure VM** to
follow end to end. The repository owner does not have VM access and cannot complete these
steps; this file plus the checklist at the bottom is the full handoff.

The bot only makes outbound connections to Discord. It does not need a public website,
domain, or incoming application port — the only inbound access the VM needs is SSH for
administration.

## 0. Provision the VM (skip if it already exists)

Using the Azure CLI (or the Portal equivalent):

```bash
az group create --name hayes-bot-rg --location eastus

az vm create \
  --resource-group hayes-bot-rg \
  --name hayes-bot-vm \
  --image Ubuntu2404 \
  --size Standard_B1s \
  --admin-username azureuser \
  --generate-ssh-keys \
  --public-ip-sku Standard
```

`Standard_B1s` (1 vCPU, 1 GiB RAM, burstable) is enough for a single Discord bot process
and keeps cost low. Resize later with `az vm resize` if needed.

### Lock down the network security group

The VM only needs inbound SSH, ideally restricted to the collaborator's IP:

```bash
az vm open-port --resource-group hayes-bot-rg --name hayes-bot-vm \
  --port 22 --priority 100

# Prefer restricting the NSG rule's source to a known IP/CIDR instead of leaving it open to
# 0.0.0.0/0 once the admin's address is known:
az network nsg rule update \
  --resource-group hayes-bot-rg \
  --nsg-name hayes-bot-vmNSG \
  --name default-allow-ssh \
  --source-address-prefixes <admin-ip>/32
```

No other inbound ports are required. Do not open 80/443 unless another service on the same
VM needs them.

### Attach a data disk for the database and backups (recommended)

A managed disk survives VM resizing/reimaging independently of the OS disk:

```bash
az vm disk attach --resource-group hayes-bot-rg --vm-name hayes-bot-vm \
  --name hayes-bot-data --new --size-gb 8

# Then on the VM: partition, format, and mount it at /var/lib/hayes-bot
```

If this is overkill for now, the OS disk is fine — just make sure backups are copied off the
VM (see step 6).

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

The repository is private, so `git clone` needs authentication. Recommended: generate a
deploy key on the VM and add it as a **read-only Deploy Key** on the GitHub repo (Settings →
Deploy keys), rather than reusing a personal account token:

```bash
sudo -u hayesbot ssh-keygen -t ed25519 -C "hayes-bot-vm" -f /opt/hayes-bot/.ssh/id_ed25519 -N ""
sudo -u hayesbot cat /opt/hayes-bot/.ssh/id_ed25519.pub
# Add the printed public key to GitHub: repo -> Settings -> Deploy keys -> Add deploy key
```

Then clone over SSH instead of HTTPS.

## 3. Create the protected environment file

```bash
sudo install -o root -g hayesbot -m 640 /dev/null /etc/hayes-bot.env
sudoedit /etc/hayes-bot.env
```

Set:

```text
DISCORD_BOT_TOKEN=replace-with-real-token
HAYES_DATABASE_PATH=/var/lib/hayes-bot/hayes.sqlite3
HAYES_TIMEZONE=Asia/Kolkata
HAYES_REGISTERED_CHANNEL_IDS=
HAYES_RECONCILE_LIMIT=500
HAYES_LOG_LEVEL=INFO
```

The token must be accessible to the `hayesbot` group and must not be readable by other users.
See the **Credentials checklist** below for exactly which values the repo owner needs to hand
off, and how.

The bot is multi-server: there's no per-guild config in this env file. Each Discord server the
bot is invited to configures its own admin role and reminder target live, via
`/reimbursement setup` (see step 4).

## 4. Enable Discord permissions and invite the bot

In the Discord Developer Portal, enable **Message Content Intent** for the bot. Generate an
OAuth2 invite URL (Application → OAuth2 → URL Generator) with scopes `bot` and
`applications.commands`, and only the bot permissions it needs:

- View Channel
- Read Message History
- Send Messages
- Embed Links
- Add Reactions

Use that URL to invite the bot to each server it should run in. In every server, once invited,
someone with the **Manage Server** permission (or the server owner) must run
`/reimbursement setup admin_role:@YourAdminRole` once to enable admin commands there — see
[README.md#adding-the-bot-to-a-server](../README.md#adding-the-bot-to-a-server).

## 5. Install the service

```bash
sudo cp deploy/systemd/hayes-bot.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-backup.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-backup.timer /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-deploy.service /etc/systemd/system/
sudo cp deploy/systemd/hayes-bot-deploy.timer /etc/systemd/system/
sudo chmod +x /opt/hayes-bot/scripts/auto_deploy.sh
sudo systemctl daemon-reload
sudo systemctl enable --now hayes-bot.service
sudo systemctl enable --now hayes-bot-backup.timer
sudo systemctl enable --now hayes-bot-deploy.timer
```

`hayes-bot-deploy.timer` is what makes pushes to `main` show up on the VM automatically (see
"Automatic updates" below) — it's optional if you'd rather deploy by hand every time, but most
people want it enabled.

Inspect it with:

```bash
systemctl status hayes-bot --no-pager
journalctl -u hayes-bot -f
systemctl list-timers hayes-bot-backup.timer hayes-bot-deploy.timer
```

## 6. Verify the first backup

```bash
sudo systemctl start hayes-bot-backup.service
sudo -u hayesbot ls -l /var/lib/hayes-bot/backups
```

Copy at least occasional backups to a separate private location outside this VM (e.g. an
Azure Storage account with a lifecycle policy, or `az storage blob upload`). A backup on the
same VM does not protect against VM deletion, disk failure, or account loss.

## 7. Updates

### Automatic (if `hayes-bot-deploy.timer` is enabled)

Every 5 minutes, `scripts/auto_deploy.sh` runs as a `systemd` oneshot: it fetches `origin/main`,
and if there are new commits, fast-forwards, reinstalls the package, and restarts `hayes-bot`.
If it's already up to date it's a no-op. Nothing runs if the pull wouldn't be a clean
fast-forward (e.g. the VM's checkout has diverged) — the script aborts before touching the
running service, so a bad state on the VM never gets silently overwritten.

Watch it with:

```bash
journalctl -u hayes-bot-deploy -f
systemctl list-timers hayes-bot-deploy.timer
```

A push to `main` should show up on the VM (and in `journalctl -u hayes-bot`) within about 5
minutes with no one needing to SSH in.

### Manual (works regardless, and is the only option without the timer)

```bash
cd /opt/hayes-bot
sudo systemctl stop hayes-bot
sudo -u hayesbot git pull --ff-only
sudo -u hayesbot .venv/bin/pip install -e .
sudo systemctl start hayes-bot
journalctl -u hayes-bot -n 100 --no-pager
```

Take a database backup before schema or workflow changes, automatic or manual. Do not merge
untested changes to `main` if the deploy timer is enabled — it will ship them within minutes
with no review gate in between.

## Recovery behavior

After a crash or VM reboot, `systemd` restarts the process. On Discord reconnect, startup
reconciliation scans the configured number of recent messages and message IDs prevent
duplicate financial rows. Review the logs after recovery and confirm the current status
command before finalization.

## Confirming it's live

Once the service is running:

1. `systemctl status hayes-bot` shows `active (running)`.
2. The bot shows as online in the Discord server.
3. Run `/reimbursement setup admin_role:@YourAdminRole` once in that server (see step 4), then
   `/reimbursement status` in a registered channel and confirm it responds.
4. `journalctl -u hayes-bot -n 50 --no-pager` shows a clean startup with no repeated
   reconnect/auth errors.

That's the confirmation that hosting on the Azure VM actually works end to end — it can't be
verified from a machine without VM access, so this step is the collaborator's to run and
report back on.

## Azure cost reminder

`Standard_B1s` plus a small managed disk is normally within or close to Azure's free-tier/
low-cost range, but charges still apply for compute, storage, public IP, snapshots, and data
transfer. Check the Azure Cost Management + Billing blade and set a budget alert before
leaving this running unattended.

---

## Credentials checklist (repo owner → collaborator handoff)

The repo owner should send the collaborator the following values, **not** by pasting them in
plain chat/Discord — use a password manager share (1Password, Bitwarden), or a secret-sharing
tool, since `DISCORD_BOT_TOKEN` grants full control of the bot account.

| Value | Where the owner gets it | Required? |
|---|---|---|
| `DISCORD_BOT_TOKEN` | Discord Developer Portal → Application → Bot → Reset/Copy Token | Yes |
| `HAYES_REGISTERED_CHANNEL_IDS` | Optional allowlist; channels are normally registered later via `/reimbursement register` | No |
| SSH access to the Azure VM | Collaborator already has this | N/A |
| GitHub deploy key / repo access | Collaborator generates the key on the VM (step 2) and the owner (or whoever has repo admin) approves it in GitHub | Yes |

The bot is multi-server, so there's no guild ID, admin role ID, or reminder user ID to hand off
as secrets — those are configured live, per server, by whoever has Manage Server permission
there, by running `/reimbursement setup` (see step 4 above). Nothing sensitive about that step
needs to go through the owner at all.

Nothing above should ever be committed to git — `.env` and `*.sqlite3` are already in
`.gitignore`. The only file that should reference these values is `/etc/hayes-bot.env` on the
VM itself, owned by `root:hayesbot` with mode `640`.
