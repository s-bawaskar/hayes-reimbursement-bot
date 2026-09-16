# HAYES VIP Reimbursement Bot

An auditable Discord workflow for calculating HAYES VIP material reimbursements from text receipts posted in reimbursement tickets.

This project starts as an integration-friendly foundation. The reimbursement feature can later be merged into the existing Discord bot or deployed as a separate bot on the same VM. That decision is intentionally deferred until the existing bot's language, library, database, and deployment model are inspected.

## Core Rules

- Receipt messages are text; no OCR or image processing is used.
- Customer repair prices, labor, selling price, discounts, subtotal, and profit are never used as reimbursement values.
- Reimbursement is calculated only from the versioned HAYES material-consumption rules.
- The database is the source of truth; weekly totals are derived from stored receipt records.
- Discord message IDs make processing idempotent.
- Ambiguous or unrecognized receipts are sent for admin review and do not silently affect totals.
- Currency is stored and calculated as integer cents.
- Weekly periods run Monday through Sunday in `Asia/Kolkata` (IST).
- Finalized periods are immutable through normal message processing.

## Architecture

```mermaid
flowchart TD
    D[Discord reimbursement ticket] --> E[Discord event handlers]
    E --> P[Deterministic receipt parser]
    P --> V[Validation and review classification]
    V --> C[Versioned HAYES calculation engine]
    C --> DB[(SQLite database)]
    DB --> T[Weekly totals and audit history]
    T --> U[Discord status message]
    A[Admin slash commands] --> DB
    A --> U
    R[Startup reconciliation] --> E
```

The controlling boundaries are:

1. **Discord adapter** receives events and renders status.
2. **Parser** converts receipt text into validated domain data.
3. **Calculation engine** applies only the active HAYES ruleset.
4. **Storage layer** persists receipts, versions, periods, and audit events.
5. **Workflow layer** handles weekly periods, review, finalization, and corrections.

The calculation engine must not depend on Discord. This lets it be proven with ordinary unit tests before it is connected to live reimbursement activity.

## Planned Technology

- Python 3.12+
- `discord.py` 2.x
- SQLite with WAL mode and foreign keys
- `pydantic` for validated configuration and domain inputs
- `pytest` for tests
- `ruff` for linting and formatting
- `zoneinfo` with timezone `Asia/Kolkata`

SQLite is sufficient for one bot process and keeps the system free and simple. PostgreSQL can be considered later if the deployment becomes multi-process or needs remote concurrent access.

## Project Layout

```text
src/hayes_bot/
  calculation/       # Versioned HAYES rules and pure calculation engine
  discord/           # Events, slash commands, permissions, embeds
  parsing/           # Receipt detection, normalization, validation
  storage/           # SQLite schema, migrations, repositories
  workflow/          # Periods, reconciliation, review, finalization
  config.py           # Environment-backed configuration
  main.py             # Application entry point
tests/                # Calculation, parser, storage, and workflow tests
```

## Hosting on an Azure VM

The deployment target is an Azure Linux VM, running the bot as a `systemd` service. The repo
owner does not have direct access to this VM; a collaborator with Azure access owns the final
setup steps, following [deploy/AZURE_DEPLOYMENT.md](deploy/AZURE_DEPLOYMENT.md). The bot makes
an outbound encrypted connection to Discord, so it normally needs no port forwarding, public
website, domain, or incoming application port — only SSH for administration.

```text
Azure VM
  +-- systemd-managed bot process
  +-- SQLite database in persistent storage
  +-- rotating logs
  +-- daily database backups
  +-- 5-minute auto-deploy check against origin/main
  +-- outbound connection to Discord
```

The VM keeps the bot online without depending on any local machine being on. It runs under a
non-root service user, restarts after crashes, and reconciles registered channel history after
restarts or outages. A `systemd` timer polls `origin/main` every 5 minutes and redeploys
automatically when there's something new — see "Automatic updates" in
[deploy/AZURE_DEPLOYMENT.md](deploy/AZURE_DEPLOYMENT.md#7-updates); nothing needs to be pushed
to the VM by hand once that timer is enabled.

The VM may not be free. Azure billing depends on the VM size/region, storage, public IP,
snapshots, and free-tier eligibility. Check the Azure Cost Management + Billing blade and
configure a budget alert before production use.

## Existing Bot Integration

We will decide later whether to:

1. Add this feature as an isolated module in the existing bot process, or
2. Run it as a separate bot/service on the same VM.

The reimbursement code is being structured to support both options. Do not share the existing bot's token, credentials, or private keys in this repository or chat.

Before integration, inspect the existing bot's:

- Language and Discord library
- Startup command and service manager
- Database technology
- Environment-variable conventions
- Discord intents and permissions
- Memory and disk usage on the VM

Separate `systemd` services are preferred over Docker for a small VM unless Docker is already part of the existing deployment. This minimizes memory and operational overhead.

## Data and Audit Model

The planned SQLite schema will include:

- Registered reimbursement channels and employees
- Monday-Sunday reimbursement periods
- One receipt record per Discord message ID
- Append-only receipt content/calculation versions
- Versioned HAYES rulesets
- Audit events for processing, edits, deletions, reviews, and finalization
- Bot-owned Discord status messages

The weekly total is calculated from eligible stored receipts, not from an increment-only counter. A receipt edit updates its version and recalculates the period. A deletion excludes an open-period receipt while preserving its history. Duplicate message processing is prevented by a unique Discord message ID.

## Weekly and Finalization Workflow

Message timestamps are converted to IST to select the period. A channel may contain receipts from multiple weeks.

Finalization is per ticket (per registered channel), not global. Each registered channel tracks
its own OPEN/FINALIZED state for a given week, so one employee's ticket can be finalized early
while other tickets in the same week remain open for review.

Recommended administrative sequence, run inside the ticket's channel:

```text
/reimbursement unresolved
  -> resolve invalid and duplicate receipts in this ticket
  -> verify calculated total with /reimbursement status
  -> /reimbursement finalize   (or /reimbursement finalize-early before Sunday)
  -> this ticket's period becomes immutable; other tickets are unaffected
```

Messages edited, deleted, or posted in a finalized ticket's channel create an exception requiring
explicit admin review. They must not silently rewrite an already approved payment.

## HAYES Rules Still Required

The authoritative rules have now been supplied and are encoded in the pure calculation engine. The current rules include:

- Exactly `100%` reimbursement/discount is required for eligibility.
- Any known percentage other than exactly `100%` is `INELIGIBLE_PERCENTAGE` and contributes `$0`.
- Missing or malformed percentage is `REVIEW_REQUIRED` and contributes `$0`.
- Customer prices, subtotal, discount amount, receipt total, labor, and profit are ignored.
- Engine and Body support Minor, Moderate, Heavy, Severe, and Extreme.
- Door, Window, Tyre, Motor Oil, and Radiator have explicit individual rules.
- Radiator is explicitly excluded and always contributes `$0`.
- Positive integer quantity scales the complete material rule.
- Unknown repairs, unknown severities, unsupported combinations, and invalid quantities require review.

The immutable ruleset is versioned as `hayes-authoritative-2026-09-14`. Receipt parsing will normalize source notation such as `-100%` into the positive eligibility value `100` before passing it to the engine. The pure engine does not parse raw text and does not interpret customer pricing.

## Current Implementation Status

Completed:

- Pure calculation domain models.
- Immutable authoritative material prices and repair rules.
- Eligibility gate before material lookup.
- Detailed material usage per repair line.
- Safe review results for unknown or invalid input.
- Deterministic parser for the supplied Discord receipt format.
- Safe aliases for `Win`, `Oil`, `Tire`, and documented severity abbreviations.
- Transactional SQLite storage for periods, receipts, receipt versions, and audit events.
- Idempotent Discord-message identity with edit history and deletion tombstones.
- IST Monday-Sunday period calculation with timezone data available on Windows and Linux.
- Finalization guard that blocks unresolved receipts and routes later messages to review.
- Environment-backed configuration with secret validation.
- Framework-neutral Discord message processor for registered channels, edits, and deletes.
- Receipt-candidate gate that ignores ordinary conversation before database writes.
- Persistent Ticket King ticket registration by channel ID, employee name, and CID.
- Mandatory admin review: calculated receipts remain pending at `$0` until approved.
- Reaction review: admins can use ✅ to approve or ❗ to reject a pending receipt.
- Live `discord.py` client with raw edit/delete recovery and bounded startup reconciliation.
- Protected `/reimbursement status`, `/reimbursement approve`, `/reimbursement reject`, `/reimbursement finalize`, `/reimbursement add`, and `/reimbursement subtract` slash commands.
- Manual `/reimbursement add` / `/reimbursement subtract` adjustments (with a required reason) for corrections that fall outside normal receipt processing, fully audited and blocked once a ticket is finalized.
- Multi-server support: `/reimbursement setup` configures a per-server admin role and optional reminder user, stored in the database; commands sync automatically to every server the bot joins. Admin checks, `/reimbursement unresolved`, and `/reimbursement reset` are all scoped to the calling server, so servers cannot see or affect each other's data.
- Azure VM deployment templates with a restricted `systemd` service and verified daily SQLite backups.
- 110 independent unit tests covering calculation, parser, persistence, workflow, and adapter rules.

Validation:

```bash
python -m pytest -q
python -m ruff check src tests
```

The live client is now wired, but it must not be started against production until the Discord application has Message Content Intent enabled. The parser, calculation engine, storage repository, weekly workflow, and message processor remain independently testable.

Run locally after configuring `.env`:

```bash
python -m hayes_bot
```

## Adding the bot to a server

The bot is multi-server: it can be invited to any number of Discord servers, and each server
configures its own admin role and reminder target independently — nothing about one server's
setup or data is visible to another.

1. Generate an OAuth2 invite URL in the Discord Developer Portal (Application → OAuth2 → URL
   Generator) with scopes `bot` and `applications.commands`, and bot permissions: View Channel,
   Read Message History, Send Messages, Embed Links, Add Reactions. Use it to invite the bot to
   the server.
2. In that server, someone with the **Manage Server** permission (or the server owner) runs:
   ```text
   /reimbursement setup admin_role:@YourAdminRole reminder_user:@SomeoneOptional
   ```
   `reminder_user` is optional; leave it out to skip the 12-hour unresolved-receipt reminder for
   that server. This is a one-time step per server and can be re-run later to change the role.
3. An admin registers each Ticket King channel dynamically from inside the ticket:

```text
/reimbursement register employee_name:Rizwan Ahmed Mirza cid:1874
```

An administrator runs `/reimbursement register cid:<CID>` in the current Ticket King ticket. The bot stores the channel ID, guild ID, channel name as the employee label, CID, registering administrator, and registration time in SQLite. Every later Ticket King ticket gets its own channel ID and can be registered independently; all tickets may remain under the same Discord category. Startup reconciliation scans at most `HAYES_RECONCILE_LIMIT` messages per registered channel; increase it deliberately when recovering older history.

`HAYES_REGISTERED_CHANNEL_IDS` is an optional comma-separated allowlist for initial testing or migration, shared across every server the bot is in — normal operation uses per-server `/reimbursement register` instead.

Receipt review workflow:

```text
Receipt posted
  -> calculated and stored as APPROVAL_PENDING ($0 in total)
  -> admin reacts with ✅
  -> APPROVED and added to the weekly total
```

An administrator can react with ❗ to reject a receipt, or use `/reimbursement approve` and `/reimbursement reject` as slash-command fallbacks. Rejected receipts remain in history and contribute `$0`. Editing an approved receipt resets it to `APPROVAL_PENDING`, so the changed calculation must be reviewed again. Finalization is scoped to the ticket (channel) the command is run in and is blocked while that ticket has any receipt still pending or requiring review; other tickets in the same week are unaffected. Finalization is allowed before Sunday, for that ticket only, through `/reimbursement finalize` or the explicit `/reimbursement finalize-early` command once its review is complete.

For Azure VM installation, see [deploy/AZURE_DEPLOYMENT.md](deploy/AZURE_DEPLOYMENT.md). The service and backup timer templates are in `deploy/systemd/`.

## Security

- Store the Discord token in an environment variable or protected service environment file.
- Never commit `.env`, database files, backups, or private keys.
- Restrict administrative commands by each server's own configured admin role and verify authorization in code; `/reimbursement setup` itself requires Discord's Manage Server permission, and the server owner always retains admin access as a safety net.
- Restrict processing to explicitly registered channels.
- Scope cross-channel admin operations (`/reimbursement unresolved`, `/reimbursement reset`, the unresolved-receipt reminder) to the calling server only, so one server can never see or delete another's data.
- Run the service as a non-root user.
- Keep the database and backups outside publicly served directories.
- Log every administrative action and ruleset change.

## Development Roadmap

1. Supply and approve the complete HAYES ruleset.
2. Implement and test the pure calculation engine.
3. Implement conservative receipt parsing and review states.
4. Add SQLite schema, migrations, repositories, and audit history.
5. Add Discord event handling and startup reconciliation.
6. Add status embeds, review commands, and finalization.
7. Run in observation mode against anonymized real receipts.
8. Deploy to the Azure VM with backups, service restart, and recovery testing.

## Local Development Setup

This is for running the bot locally during development/testing only. Production hosting is
the Azure VM described above, run via `systemd`, not a machine that has to stay on.

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\\Scripts\\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env         # Windows
python -m hayes_bot
```

Do not put a real Discord token in source control. The bot should not be connected to production Discord until the calculation rules and test fixtures are approved. Once verified, point production traffic at the bot instance running on the Azure VM and stop running a local instance against the same guild/token to avoid duplicate event handling.

## Testing Requirements

The test suite must prove that:

- Customer prices do not affect reimbursement.
- Every calculation uses a known ruleset version.
- Reprocessing the same Discord message is idempotent.
- Editing a receipt never creates a second receipt.
- Deleting an open-period receipt recalculates the total.
- Finalized totals do not change without an explicit correction.
- Ambiguous receipts cannot contribute to totals.
- Period boundaries are correct in IST.
