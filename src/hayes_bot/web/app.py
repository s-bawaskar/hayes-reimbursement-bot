"""Flask adapter for the Discord OAuth2 login flow.

Analogous to `discord/client.py` being the thin framework adapter over
`discord/processor.py`: this file is allowed to import Flask and depend on
`discord_oauth.py`'s real HTTP calls. The identity/authorization shapes it
passes around (`SessionUser`) come from `web/auth.py` and are not redefined
here. `create_app` is a factory, not a module-level app, so tests can build
isolated instances with their own settings.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Callable
from datetime import datetime
from functools import wraps

from flask import Flask, flash, redirect, render_template_string, request, session, url_for

from hayes_bot.calculation import calculate_receipt
from hayes_bot.config import Settings
from hayes_bot.parsing import parse_receipt
from hayes_bot.storage import ReceiptStore
from hayes_bot.web.auth import SessionUser, admin_guild_ids, is_admin
from hayes_bot.web.discord_oauth import (
    build_authorization_url,
    exchange_code_for_token,
    fetch_discord_user,
)
from hayes_bot.workflow import period_for_timestamp

_SUBMIT_TEMPLATE = """
<!doctype html>
<title>Submit a receipt</title>
<h1>Submit a receipt</h1>
{% if error %}<p style="color:red">{{ error }}</p>{% endif %}
<form method="post" action="{{ url_for('submit_receipt') }}">
  <p>
    <label>Existing ticket:
      <select name="ticket_id">
        <option value="">-- select --</option>
        {% for ticket in tickets %}
          <option value="{{ ticket['id'] }}">
            {{ ticket['employee_name'] }} (CID {{ ticket['cid'] }})
          </option>
        {% endfor %}
      </select>
    </label>
  </p>
  <p>Or create a new ticket:</p>
  <p><label>Employee name: <input type="text" name="new_employee_name"></label></p>
  <p><label>CID: <input type="text" name="new_cid"></label></p>
  <p><label>Guild ID: <input type="text" name="new_guild_id"></label></p>
  <p>Receipt text:</p>
  <p><textarea name="content" rows="8" cols="60">{{ content or '' }}</textarea></p>
  <p><button type="submit">Submit</button></p>
</form>
<p>
  <a href="{{ url_for('my_submissions') }}">My submissions</a>
  | <a href="{{ url_for('logout') }}">Log out</a>
</p>
"""

_SUBMISSION_RESULT_TEMPLATE = """
<!doctype html>
<title>Submission result</title>
{% if receipt['status'] == 'approved' %}
  <h1>Approved</h1>
  <p>Approved for ${{ '%.2f' % (receipt['contribution_cents'] / 100) }}.</p>
{% elif receipt['status'] == 'review_required' %}
  <h1>Queued for review</h1>
  <p>This receipt needs admin review before it counts toward any total.</p>
{% else %}
  <h1>Not eligible</h1>
  <p>This receipt did not qualify for reimbursement ($0).</p>
{% endif %}
<p><a href="{{ url_for('submit_form') }}">Submit another</a>
 | <a href="{{ url_for('my_submissions') }}">My submissions</a></p>
"""

_MY_SUBMISSIONS_TEMPLATE = """
<!doctype html>
<title>My submissions</title>
<h1>My submissions</h1>
<table>
  <tr><th>Submitted</th><th>Status</th><th>Amount</th></tr>
  {% for receipt in receipts %}
  <tr>
    <td>{{ receipt['message_created_at'] }}</td>
    <td>{{ receipt['status'] }}</td>
    <td>${{ '%.2f' % (receipt['contribution_cents'] / 100) }}</td>
  </tr>
  {% endfor %}
</table>
<p><a href="{{ url_for('submit_form') }}">Submit another</a></p>
"""

_ADMIN_TEMPLATE = """
<!doctype html>
<title>Admin dashboard</title>
<h1>Admin dashboard</h1>
{% for message in get_flashed_messages() %}
  <p style="color:green">{{ message }}</p>
{% endfor %}
{% for author_id, rows in grouped.items() %}
  <h2>{{ author_id }}</h2>
  <table>
    <tr><th>Ticket</th><th>Status</th><th>Amount</th><th>Action</th></tr>
    {% for row in rows %}
    <tr>
      <td>{{ row['ticket_label'] }}</td>
      <td>{{ row['status'] }}</td>
      <td>${{ '%.2f' % (row['contribution_cents'] / 100) }}</td>
      <td>
        {% if row['can_reject'] %}
        <form method="post" action="{{ url_for('admin_reject', receipt_id=row['id']) }}">
          <input type="text" name="reason" placeholder="Reason" required>
          <button type="submit">Reject</button>
        </form>
        {% endif %}
      </td>
    </tr>
    {% endfor %}
  </table>
{% endfor %}
<p><a href="{{ url_for('index') }}">Home</a></p>
"""


def _session_user() -> SessionUser | None:
    data = session.get("user")
    if data is None:
        return None
    return SessionUser(discord_id=data["discord_id"], username=data["username"])


def require_login(view: Callable) -> Callable:
    """Redirect to /login unless a SessionUser is already in the session cookie.

    Only checks "is anyone logged in" -- per-guild admin authorization
    (`web.auth.is_admin`) is a Phase 4 concern for whichever routes need it.
    """

    @wraps(view)
    def wrapped(*args: object, **kwargs: object):
        if _session_user() is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def create_app(settings: Settings | None = None, store: ReceiptStore | None = None) -> Flask:
    settings = settings or Settings()
    if not settings.flask_secret_key:
        raise ValueError("FLASK_SECRET_KEY must be set to run the web app")
    store = store or ReceiptStore(settings.hayes_database_path)

    app = Flask(__name__)
    app.secret_key = settings.flask_secret_key

    @app.get("/login")
    def login():
        state = secrets.token_urlsafe(32)
        session["oauth_state"] = state
        return redirect(build_authorization_url(settings, state=state))

    @app.get("/callback")
    def callback():
        expected_state = session.pop("oauth_state", None)
        state = request.args.get("state")
        code = request.args.get("code")
        if not code or not state or not expected_state or state != expected_state:
            return ("Invalid or expired login attempt.", 400)
        access_token = exchange_code_for_token(code, settings)
        user = fetch_discord_user(access_token)
        session["user"] = {"discord_id": user.discord_id, "username": user.username}
        return redirect(url_for("index"))

    @app.get("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.get("/")
    @require_login
    def index():
        user = _session_user()
        assert user is not None
        return f"logged in as {user.username}"

    def _render_submit_form(*, error: str | None = None, content: str | None = None):
        return (
            render_template_string(
                _SUBMIT_TEMPLATE, tickets=store.list_tickets(), error=error, content=content
            ),
            400 if error else 200,
        )

    @app.get("/submit")
    @require_login
    def submit_form():
        return _render_submit_form()

    @app.post("/submit")
    @require_login
    def submit_receipt():
        user = _session_user()
        assert user is not None
        content = request.form.get("content", "").strip()
        ticket_id_raw = request.form.get("ticket_id", "").strip()
        new_employee_name = request.form.get("new_employee_name", "").strip()
        new_cid = request.form.get("new_cid", "").strip()
        new_guild_id = request.form.get("new_guild_id", "").strip()

        if not content:
            return _render_submit_form(error="Receipt text is required.")

        try:
            if new_employee_name or new_cid or new_guild_id:
                ticket_id = store.create_ticket(
                    employee_name=new_employee_name,
                    cid=new_cid,
                    created_by=user.discord_id,
                    guild_id=new_guild_id,
                )
            elif ticket_id_raw:
                ticket_id = int(ticket_id_raw)
            else:
                return _render_submit_form(
                    error="Select an existing ticket or fill in both new-ticket fields.",
                    content=content,
                )
        except ValueError as error:
            return _render_submit_form(error=str(error), content=content)

        parsed = parse_receipt(content)
        calculation = calculate_receipt(parsed)
        submitted_at = datetime.now().astimezone()
        period = period_for_timestamp(submitted_at)
        period_id = store.create_period(period.starts_on.isoformat(), period.ends_on.isoformat())
        try:
            receipt_id, _status, _contribution_cents = store.save_web_receipt(
                ticket_id=ticket_id,
                author_id=user.discord_id,
                submitted_at=submitted_at.isoformat(),
                content=content,
                period_id=period_id,
                parsed=parsed,
                calculation=calculation,
            )
        except ValueError as error:
            return _render_submit_form(error=str(error), content=content)

        return redirect(url_for("submission_result", receipt_id=receipt_id))

    @app.get("/submit/<int:receipt_id>")
    @require_login
    def submission_result(receipt_id: int):
        user = _session_user()
        assert user is not None
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None or receipt["author_id"] != user.discord_id:
            return ("Not found", 404)
        return render_template_string(_SUBMISSION_RESULT_TEMPLATE, receipt=receipt)

    @app.get("/my-submissions")
    @require_login
    def my_submissions():
        user = _session_user()
        assert user is not None
        receipts = store.list_receipts_by_submitter(user.discord_id)
        return render_template_string(_MY_SUBMISSIONS_TEMPLATE, receipts=receipts)

    def require_admin(view: Callable) -> Callable:
        """Reject with 403 unless the logged-in user administers at least one guild.

        This only gates page/route access ("is this person an admin of anything").
        Whether they may act on one specific receipt is a separate, per-receipt
        check (`is_admin` against that receipt's own resolved guild) done inside
        the route itself, since the two are not the same question -- an admin of
        guild A must not be able to act on guild B's data just by reaching this
        route.
        """

        @wraps(view)
        def wrapped(*args: object, **kwargs: object):
            user = _session_user()
            assert user is not None, "require_admin must run after require_login"
            if not admin_guild_ids(store, user.discord_id):
                return ("Admin access required.", 403)
            return view(*args, **kwargs)

        return wrapped

    def _ticket_label(receipt: sqlite3.Row) -> str:
        if receipt["ticket_id"] is not None:
            ticket = store.get_ticket(receipt["ticket_id"])
        else:
            ticket = store.get_registered_ticket(receipt["channel_id"])
        if ticket is None:
            return "Unknown ticket"
        return f"{ticket['employee_name']} (CID {ticket['cid']})"

    @app.get("/admin")
    @require_login
    @require_admin
    def admin_dashboard():
        user = _session_user()
        assert user is not None
        my_admin_guilds = admin_guild_ids(store, user.discord_id)
        grouped: dict[str, list[dict[str, object]]] = {}
        for receipt in store.list_all_receipts():
            guild_id = store.get_receipt_guild_id(receipt["id"])
            can_reject = (
                receipt["status"] in ("approval_pending", "approved")
                and guild_id is not None
                and guild_id in my_admin_guilds
            )
            grouped.setdefault(receipt["author_id"], []).append(
                {
                    "id": receipt["id"],
                    "ticket_label": _ticket_label(receipt),
                    "status": receipt["status"],
                    "contribution_cents": receipt["contribution_cents"],
                    "can_reject": can_reject,
                }
            )
        return render_template_string(_ADMIN_TEMPLATE, grouped=grouped)

    @app.post("/admin/reject/<int:receipt_id>")
    @require_login
    @require_admin
    def admin_reject(receipt_id: int):
        user = _session_user()
        assert user is not None
        reason = request.form.get("reason", "").strip()
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None:
            return ("Receipt not found.", 404)

        guild_id = store.get_receipt_guild_id(receipt_id)
        if guild_id is None or not is_admin(store, user.discord_id, guild_id):
            return ("You do not have admin permission over this receipt's guild.", 403)

        try:
            store.reject_receipt(receipt["message_id"], user.discord_id, reason)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Rejected receipt #{receipt_id}: {reason}")
        return redirect(url_for("admin_dashboard"))

    return app
