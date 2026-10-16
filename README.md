# HAYES VIP Reimbursement Manager

An auditable web app for HAYES VIP staff to submit material-reimbursement receipts,
for admins to review/approve/pay them out, and for management to run staff records,
tow truck assignments, commissions, and audit history. Login is "Sign in with Discord"
OAuth; the app itself has no Discord bot component.

## Core Rules

- Receipt content is plain text; no OCR or image processing is used.
- Customer repair prices, labor, selling price, discounts, subtotal, and profit are never used as reimbursement values.
- Reimbursement is calculated only from the versioned HAYES material-consumption rules.
- The database is the source of truth; weekly totals are derived from stored receipt records.
- Ambiguous or unrecognized receipts are sent for admin review and do not silently affect totals.
- Currency is stored and calculated as integer cents.
- Weekly periods run Monday through Sunday in `Asia/Kolkata` (IST).
- Finalized periods are immutable through normal processing.

## Architecture

```mermaid
flowchart TD
    S[Staff submits receipt via web form] --> P[Deterministic receipt parser]
    P --> V[Validation and review classification]
    V --> C[Versioned HAYES calculation engine]
    C --> DB[(SQLite database)]
    DB --> T[Weekly totals and audit history]
    A[Admin dashboard: review / approve / reject / payout] --> DB
    M[Management: staff, tow trucks, commissions, audit log] --> DB
    L[Sign in with Discord OAuth2] --> DB
```

The controlling boundaries are:

1. **Parser** converts submitted receipt text into validated domain data.
2. **Calculation engine** applies only the active HAYES ruleset, independent of any web/UI concern.
3. **Storage layer** persists receipts, versions, periods, profiles, tow trucks, commissions, and audit events.
4. **Workflow layer** handles weekly periods, review, finalization, and corrections.
5. **Web layer** (Flask) is the only adapter: OAuth login, receipt submission, admin review, and management screens.

The calculation engine must not depend on Flask or Discord. This lets it be proven with ordinary unit tests independent of the web adapter.

## Technology

- Python 3.12+
- Flask + gunicorn, behind nginx with certbot-managed TLS
- SQLite with WAL mode and foreign keys
- `pydantic` for validated configuration and domain inputs
- Discord OAuth2 for login/identity only (no gateway connection, no bot)
- `pytest` for tests, `ruff` for linting

## Project Layout

```text
src/hayes_bot/
  calculation/       # Versioned HAYES rules and pure calculation engine
  parsing/           # Receipt and employee-record detection, normalization, validation
  storage/           # SQLite schema, migrations, repositories
  workflow/          # Periods, reconciliation, review, finalization
  web/               # Flask app: OAuth login, submission, admin/staff/tow-truck/commission UI
  config.py          # Environment-backed configuration
tests/                # Calculation, parser, storage, workflow, and web tests
```

## Roles and Access

- **Staff**: sign in with Discord, complete a one-time in-game name + CID profile, and submit receipts once approved.
- **Admins** (`/admin`): review submitted receipts (clean 100% receipts are auto-approved), reject or reverse them, and record or undo payouts.
- **Manager/Boss** (`/staff`, `/dashboard`): manage staff profiles and roles (capped by rank -- an actor can only edit a strictly lower-ranked target), tow trucks, commissions, and employee records. Manager edits to commissions/tow trucks require Boss/Sarkaar approval.
- **Sarkaar** (hardcoded via `HAYES_SARKAAR_DISCORD_IDS`): unrestricted root access; bootstraps the very first approver since there's no one else to approve them.

Every administrative action is logged to the audit log (`/audit-logs`, Sarkaar only).

## Weekly Periods and Payouts

Timestamps are converted to IST to select the Monday-Sunday period; commission dues use
the same weeks. Payouts are per submitter: recording one sweeps every approved, unpaid
receipt into it, and a paid receipt can no longer be rejected. Only the most recent
payout can be undone, and only within 24 hours.

## HAYES Rules

Encoded in the pure calculation engine (`hayes-authoritative-2026-09-14`):

- Exactly `100%` reimbursement/discount is required for eligibility.
- Any known percentage other than exactly `100%` is `INELIGIBLE_PERCENTAGE` and contributes `$0`.
- Missing or malformed percentage is `REVIEW_REQUIRED` and contributes `$0`.
- Customer prices, subtotal, discount amount, receipt total, labor, and profit are ignored.
- Engine and Body support Minor, Moderate, Heavy, Severe, and Extreme.
- Door, Window, Tyre, Motor Oil, and Radiator have explicit individual rules.
- Radiator is explicitly excluded and always contributes `$0`.
- Positive integer quantity scales the complete material rule.
- Unknown repairs, unknown severities, unsupported combinations, and invalid quantities require review.

## Local Development Setup

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env         # Windows: cp on macOS/Linux
flask --app "hayes_bot.web.app:create_app()" run --debug
```

Do not put real Discord OAuth credentials or `FLASK_SECRET_KEY` values in source control.

## Deployment

Production is an Azure VM running the web app under `systemd` (gunicorn behind nginx,
TLS via certbot), with database backups, an uptime health check, an nginx guard that
restores the last good config if nginx breaks, and an auto-deploy timer that picks up pushes to
`main`. See [deploy/AZURE_DEPLOYMENT.md](deploy/AZURE_DEPLOYMENT.md) for the full setup.

## Security

- Store OAuth/session secrets in a protected environment file, never in source control.
- Never commit `.env`, database files, backups, or private keys.
- Restrict administrative and management routes by role, enforced server-side, not just hidden in the UI.
- Run the service as a non-root user.
- Keep the database and backups outside publicly served directories.
- Log every administrative action and ruleset change to the audit log.

## Testing Requirements

The test suite must prove that:

- Customer prices do not affect reimbursement.
- Every calculation uses a known ruleset version.
- Reprocessing the same receipt is idempotent.
- Editing a receipt never creates a second receipt.
- Deleting an open-period receipt recalculates the total.
- Finalized totals do not change without an explicit, audited correction.
- Ambiguous receipts cannot contribute to totals.
- Period boundaries are correct in IST.

```bash
python -m pytest -q
python -m ruff check src tests
```
