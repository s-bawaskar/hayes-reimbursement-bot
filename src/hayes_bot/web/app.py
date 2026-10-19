"""Flask adapter for the web app, including the Discord OAuth2 login flow.

This file is allowed to import Flask and depend on `discord_oauth.py`'s real
HTTP calls. The identity/authorization shapes it passes around (`SessionUser`)
come from `web/auth.py` and are not redefined here. `create_app` is a factory,
not a module-level app, so tests can build isolated instances with their own
settings.

Authorization model: an admin is a Discord ID hardcoded in
`Settings.sarkaar_discord_ids` (see `web.auth.is_admin`) -- not stored anywhere,
not per-guild. Everyone else gets a `profiles` row (in-game name + CID)
created once after their first login, gated behind `status` ('pending' until
an admin approves it via /staff, then 'approved', or 'disabled' if revoked).
`require_profile` enforces that gate on ordinary content routes.

/staff and /admin both use `require_staff_access`: the hardcoded Sarkaar
admin, plus anyone whose profile role is Manager or Boss. /staff additionally
caps each action by the rank hierarchy in `_actor_rank`/`profile_role_rank`
-- an actor can only edit a strictly lower-ranked target and can never grant
a role above their own rank; the hardcoded Sarkaar admin bypasses that
(`is_root`). /admin (reviewing and rejecting receipts) has no such per-row
cap once past the floor. Neither route uses `require_profile`, so an admin
isn't locked out of /staff by their own profile not being approved yet.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    Response,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from hayes_bot.calculation import calculate_receipt
from hayes_bot.config import Settings
from hayes_bot.discord_dm import DiscordDMError, decision_message, resolve_user_id, send_dm
from hayes_bot.discord_webhook import (
    DISCORD_MESSAGE_LIMIT,
    outstanding_by_staff,
    post_message,
    reminder_message,
    unpaid_staff_names,
    unpaid_tag_messages,
)
from hayes_bot.parsing import parse_employee_record, parse_employee_records, parse_receipt
from hayes_bot.sheets_sync import (
    GspreadClient,
    SheetsConfig,
    read_state,
    sync_all,
    write_state,
)
from hayes_bot.storage import (
    COMMISSION_EXEMPT_ROLES,
    COMMISSION_FINE_CENTS,
    COMMISSION_WAIVE_REASONS,
    DEFAULT_WEEKLY_COMMISSION_CENTS,
    EMPLOYEE_EVENT_TYPES,
    EMPLOYEE_STATUSES,
    FORM_TYPES,
    MAX_STRIKES,
    NOC_STATUSES,
    PROFILE_ROLES,
    REJECTABLE_STATUSES,
    TOW_TRUCK_MODELS,
    ReceiptStore,
    profile_role_rank,
)
from hayes_bot.storage.database import form_fields
from hayes_bot.web.auth import SessionUser, discord_avatar_url, is_admin
from hayes_bot.web.discord_history import build_plan as build_discord_plan
from hayes_bot.web.discord_oauth import (
    DiscordOAuthError,
    build_authorization_url,
    exchange_code_for_token,
    fetch_discord_user,
)
from hayes_bot.workflow import IST, PeriodWindow, period_for_timestamp

_SARKAAR_RANK = profile_role_rank("Sarkaar")
_MANAGER_RANK = profile_role_rank("Manager")
_BOSS_RANK = profile_role_rank("Boss")

# Google Forms intake limits: the whole request, and what's stored per file.
_FORM_MAX_REQUEST_BYTES = 40 * 1024 * 1024
_FORM_MAX_FILE_BYTES = 10 * 1024 * 1024
_FORM_MAX_ANSWERS = 60

# URL slug -> (form_type, page title).
_FORM_PAGES = {
    "applications": ("application", "Applications"),
    "resignations": ("resignation", "Resignations"),
    "contracts": ("contract", "Contracts"),
    "agreements": ("agreement", "Agreements"),
}
_FORM_SLUG_BY_TYPE = {form_type: slug for slug, (form_type, _) in _FORM_PAGES.items()}

# SQLite's INTEGER is a signed 64-bit value; anything larger fails on insert.
_MAX_CENTS = 2**63 - 1


def _parse_dollars_to_cents(value: str, *, field_label: str = "Amount") -> int:
    """Parse a hand-typed dollar amount (e.g. "150" or "150.50") into cents.

    Unlike payout amounts (computed server-side from receipts), a tow truck
    deposit or a commission due is typed by an admin, so it needs the same
    defensive parsing any free-text money field does.
    """
    value = value.strip().replace("$", "").replace(",", "")
    if not value:
        raise ValueError(f"{field_label} is required")
    try:
        dollars = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{field_label} must be a number") from error
    # Decimal accepts "nan"/"inf"; either would crash the int conversion below.
    if not dollars.is_finite():
        raise ValueError(f"{field_label} must be a number")
    if dollars < 0:
        raise ValueError(f"{field_label} can't be negative")
    if dollars * 100 > _MAX_CENTS:
        raise ValueError(f"{field_label} is too large")
    return int((dollars * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _now_ist() -> datetime:
    """Current time in IST; a seam for tests that need a specific weekday/hour."""
    return datetime.now().astimezone(IST)


# The Sunday-evening "commission still pending" banner starts at this IST hour
# and runs until the week closes at midnight.
_COMMISSION_REMINDER_HOUR = 18


def _commission_week_window(week_param: str | None) -> PeriodWindow:
    """The Monday-Sunday IST week Commission Management should show.

    `week_param` is any date string (e.g. from a "prev"/"next" link's `?week=`
    query param); `period_for_timestamp` snaps it to the Monday-Sunday week
    that contains it, same as a receipt's timestamp does. Falls back to today
    (IST) for a missing/unparseable value. Allowed to go one week past the
    current one -- some staff pay their commission in advance, so an admin
    needs to be able to open next week's list early -- but no further than
    that, so this can't be used to pre-generate dues for the distant future.
    """
    now_ist = datetime.now().astimezone(IST)
    current_window = period_for_timestamp(now_ist)
    furthest_allowed = current_window.starts_on + timedelta(days=7)
    target_date: date
    if week_param:
        try:
            target_date = date.fromisoformat(week_param)
        except ValueError:
            target_date = now_ist.date()
    else:
        target_date = now_ist.date()
    window = period_for_timestamp(datetime.combine(target_date, time.min, tzinfo=IST))
    if window.starts_on > furthest_allowed:
        return period_for_timestamp(datetime.combine(furthest_allowed, time.min, tzinfo=IST))
    return window


def _format_ist(value: str) -> str:
    """Render a stored ISO-8601 timestamp (any offset) as readable IST.

    Storage keeps the original instant/offset as-is (correct, unambiguous);
    this is purely a display concern for admins and submitters who are all in
    India Standard Time.
    """
    return datetime.fromisoformat(value).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def _format_ist_date(value: str) -> str:
    """Just the date half of `_format_ist` -- for a table cell that stacks
    date above time instead of one long single-line string, to keep the
    column narrow (see Commission Management's Date Paid column)."""
    return datetime.fromisoformat(value).astimezone(IST).strftime("%d %b %Y")


def _format_ist_time(value: str) -> str:
    """Just the time half of `_format_ist` -- see `_format_ist_date`."""
    return datetime.fromisoformat(value).astimezone(IST).strftime("%I:%M %p IST")


def _session_user() -> SessionUser | None:
    data = session.get("user")
    if data is None:
        return None
    return SessionUser(
        discord_id=data["discord_id"],
        username=data["username"],
        avatar=data.get("avatar"),
    )


def _actor_rank(settings: Settings, store: ReceiptStore, discord_id: str) -> tuple[bool, int]:
    """Where `discord_id` sits in the Staff Management hierarchy.

    Returns (is_root, rank). `is_root` short-circuits every hierarchy check in
    this module (the hardcoded Sarkaar admin is exempt, not just top-ranked --
    see `SARKAAR is ROOT`), independent of whatever their profile's `role`
    column happens to say. Everyone else's rank comes from their own profile
    row, or the bottom rank if they have none.
    """
    if is_admin(settings, discord_id):
        return True, _SARKAAR_RANK
    profile = store.get_profile(discord_id)
    return False, profile_role_rank(profile["role"] if profile is not None else "")


def require_login(view: Callable) -> Callable:
    """Redirect to /login unless a SessionUser is already in the session cookie.

    Only checks "is anyone logged in" -- profile-completion/approval status
    (`require_profile`) and staff status (`require_staff_access`) are
    separate, composed on top of this where a route needs them.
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
    # Flask's session cookie is a plain (non-"permanent") session cookie by
    # default -- no Expires/Max-Age at all, so browsers drop it the moment the
    # browser itself closes, not just the tab. That meant every user had to
    # re-login with Discord constantly. `callback()` sets `session.permanent =
    # True` on login, which switches it to an actual persistent cookie valid
    # for this long.
    app.permanent_session_lifetime = timedelta(days=30)
    # Every POST form also carries a CSRF token (see `check_csrf_token`); Lax
    # is a second layer that keeps the cookie off cross-site POSTs while still
    # sending it on Discord's top-level redirect back to /callback, so the
    # OAuth state check keeps working.
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = settings.discord_redirect_uri.startswith("https://")
    app.jinja_env.filters["ist"] = _format_ist

    def cached_profile(discord_id: str):
        """`store.get_profile`, remembered for the rest of this request.

        The nav context processor and the login decorators each look up the
        same profile on every page. Only those read-only gates use this, so a
        route that edits a profile still reads fresh data from the store.
        """
        cache = g.setdefault("_profile_cache", {})
        if discord_id not in cache:
            cache[discord_id] = store.get_profile(discord_id)
        return cache[discord_id]

    def csrf_token() -> str:
        """This session's CSRF token, created on first use."""
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.after_request
    def keep_pages_fresh(response):
        """Never let the browser reuse a saved copy of a page.

        Without this, Back (or a cached page) shows the list as it was before
        you accepted something, until you refresh it by hand.
        """
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.before_request
    def check_csrf_token():
        """Reject a POST whose form token doesn't match the session's.

        Every state-changing route is a POST, so this one check covers them
        all; a form built on another site can't know the token.
        """
        if request.method != "POST" or not settings.hayes_csrf_enabled:
            return None
        if request.path.startswith("/api/forms/"):
            # Machine-to-machine from Apps Script: no session, authenticated
            # by the shared secret instead (see `form_intake`).
            return None
        expected = session.get("csrf_token")
        submitted = request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected, submitted):
            return ("This form has expired. Go back, reload the page, and try again.", 400)
        return None
    app.jinja_env.filters["ist_date"] = _format_ist_date
    app.jinja_env.filters["ist_time"] = _format_ist_time

    @app.context_processor
    def inject_template_globals() -> dict[str, object]:
        """Make the logged-in user and their admin status available to every
        template's shared nav bar, without every route having to pass them.

        `display_name` prefers the profile's in-game name over the raw Discord
        username -- the Discord username isn't meaningful in a GTA-RP context,
        but a profile doesn't exist yet for someone still on /complete-profile.
        `avatar_url` is always set once logged in, even pre-profile -- it's
        derived from Discord's own avatar hash / default-avatar fallback, not
        anything in `profiles`. `profile_role_label` is None rather than ""
        for someone with a profile but no rank set yet, so templates can use
        a plain truthiness check.
        """
        user = _session_user()
        is_admin_user = is_admin(settings, user.discord_id) if user is not None else False
        profile = cached_profile(user.discord_id) if user is not None else None
        display_name = profile["ingame_name"] if profile is not None else (
            user.username if user is not None else None
        )
        can_manage_staff = is_admin_user or (
            profile is not None and profile["role"] in ("Manager", "Boss")
        )
        avatar_url = (
            discord_avatar_url(user.discord_id, user.avatar) if user is not None else None
        )
        profile_role_label = profile["role"] if profile is not None and profile["role"] else None
        commission_reminder = None
        now_ist = _now_ist()
        if (
            profile is not None
            and profile["status"] == "approved"
            and profile["role"] not in COMMISSION_EXEMPT_ROLES
            and now_ist.weekday() == 6
            and now_ist.hour >= _COMMISSION_REMINDER_HOUR
        ):
            status = _commission_status(profile["discord_id"])
            current = status["current"]
            if current is not None and not current["paid"] and not current["waived"]:
                commission_reminder = current["amount_due_cents"] + current["fine_cents"]
        return {
            "new_form_counts": store.count_new_form_submissions() if can_manage_staff else {},
            "slug_types": {slug: form_type for slug, (form_type, _) in _FORM_PAGES.items()},
            "commission_reminder_cents": commission_reminder,
            "current_user": user,
            "is_admin_user": is_admin_user,
            "display_name": display_name,
            "can_manage_staff": can_manage_staff,
            "avatar_url": avatar_url,
            "profile_role_label": profile_role_label,
        }

    def require_profile(view: Callable) -> Callable:
        """Gate ordinary content routes behind a completed, approved profile.

        No profile yet -> /complete-profile. Profile exists but not approved
        (still 'pending', or 'disabled') -> /pending-approval. Must run after
        `require_login`.
        """

        @wraps(view)
        def wrapped(*args: object, **kwargs: object):
            user = _session_user()
            assert user is not None, "require_profile must run after require_login"
            profile = cached_profile(user.discord_id)
            if profile is None:
                return redirect(url_for("complete_profile_form"))
            if profile["status"] != "approved":
                return redirect(url_for("pending_approval"))
            return view(*args, **kwargs)

        return wrapped

    def require_staff_access(view: Callable) -> Callable:
        """Reject with 403 unless the logged-in user is Manager/Boss/Sarkaar.

        Gates both /staff (grant roles, capped by hierarchy -- see
        `_actor_rank`) and /admin (review and reject receipts, no further
        per-row restriction beyond this floor). Must run after `require_login`.
        """

        @wraps(view)
        def wrapped(*args: object, **kwargs: object):
            user = _session_user()
            assert user is not None, "require_staff_access must run after require_login"
            is_root, rank = _actor_rank(settings, store, user.discord_id)
            if not is_root and rank < _MANAGER_RANK:
                return ("Staff management access required.", 403)
            return view(*args, **kwargs)

        return wrapped

    def require_root(view: Callable) -> Callable:
        """Reject with 403 unless the logged-in user is the hardcoded Sarkaar
        admin specifically -- stricter than `require_staff_access`, since
        audit logs cover every actor including Managers/Bosses themselves and
        so aren't something to hand those ranks visibility into. Must run
        after `require_login`.
        """

        @wraps(view)
        def wrapped(*args: object, **kwargs: object):
            user = _session_user()
            assert user is not None, "require_root must run after require_login"
            if not is_admin(settings, user.discord_id):
                return ("Only the Sarkaar admin can view this page.", 403)
            return view(*args, **kwargs)

        return wrapped

    def require_boss_or_root(view: Callable) -> Callable:
        """Reject with 403 unless the logged-in user is a Boss or the
        hardcoded Sarkaar admin -- gates approving/rejecting a Manager's
        pending Commission/Tow Truck change. A Manager can reach the pages
        `require_staff_access` gates, but never the approval itself; this is
        that stricter floor, one step below `require_root`. Must run after
        `require_login`.
        """

        @wraps(view)
        def wrapped(*args: object, **kwargs: object):
            user = _session_user()
            assert user is not None, "require_boss_or_root must run after require_login"
            is_root, rank = _actor_rank(settings, store, user.discord_id)
            if not is_root and rank < _BOSS_RANK:
                return ("Only a Boss or the Sarkaar admin can approve changes.", 403)
            return view(*args, **kwargs)

        return wrapped

    def _needs_approval(discord_id: str) -> bool:
        """Whether a Commission/Tow Truck edit by this account must queue
        for approval instead of applying immediately -- true for a Manager,
        false for a Boss or the hardcoded Sarkaar admin."""
        is_root, rank = _actor_rank(settings, store, discord_id)
        return not is_root and rank < _BOSS_RANK

    @app.get("/healthz")
    def healthz():
        """Unauthenticated liveness check for uptime monitoring/load balancers.

        Touches the database (not just "did the process start") so a broken
        or locked SQLite file shows up as unhealthy, not a false green.
        """
        try:
            store.get_profile("__healthcheck__")
        except sqlite3.Error:
            # The detail goes to the server log, not to an unauthenticated caller.
            app.logger.exception("Health check database query failed")
            return ({"status": "error"}, 503)
        return ({"status": "ok"}, 200)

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
        try:
            access_token = exchange_code_for_token(code, settings)
            user = fetch_discord_user(access_token)
        except DiscordOAuthError:
            app.logger.warning("Discord OAuth failed during /callback", exc_info=True)
            return (
                "Couldn't finish logging in with Discord. Please try logging in again.",
                502,
            )
        session.permanent = True
        session["user"] = {
            "discord_id": user.discord_id,
            "username": user.username,
            "avatar": user.avatar,
        }
        profile = store.get_profile(user.discord_id)
        if profile is not None:
            store.update_profile_username(user.discord_id, user.username)
            if is_admin(settings, user.discord_id) and profile["role"] != "Sarkaar":
                store.set_profile_role(user.discord_id, "Sarkaar", actor_id=user.discord_id)
        return redirect(url_for("index"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.get("/complete-profile")
    @require_login
    def complete_profile_form():
        user = _session_user()
        assert user is not None
        existing = store.get_profile(user.discord_id)
        if existing is not None:
            destination = "index" if existing["status"] == "approved" else "pending_approval"
            return redirect(url_for(destination))
        return render_template("complete_profile.html", error=None)

    @app.post("/complete-profile")
    @require_login
    def complete_profile_submit():
        user = _session_user()
        assert user is not None
        if store.get_profile(user.discord_id) is not None:
            return redirect(url_for("index"))
        ingame_name = request.form.get("ingame_name", "").strip()
        cid = request.form.get("cid", "").strip()
        is_root = is_admin(settings, user.discord_id)
        status = "approved" if is_root else "pending"
        try:
            store.create_profile(
                user.discord_id,
                username=user.username,
                ingame_name=ingame_name,
                cid=cid,
                status=status,
            )
        except ValueError as error:
            return render_template("complete_profile.html", error=str(error)), 400
        if is_root:
            store.set_profile_role(user.discord_id, "Sarkaar", actor_id=user.discord_id)
        return redirect(url_for("index" if status == "approved" else "pending_approval"))

    @app.get("/pending-approval")
    @require_login
    def pending_approval():
        user = _session_user()
        assert user is not None
        profile = store.get_profile(user.discord_id)
        if profile is None:
            return redirect(url_for("complete_profile_form"))
        if profile["status"] == "approved":
            return redirect(url_for("index"))
        return render_template("pending_approval.html", profile=profile)

    @app.get("/")
    @require_login
    @require_profile
    def index():
        return render_template("index.html")

    def _render_submit_form(*, error: str | None = None, content: str | None = None):
        return (
            render_template("submit.html", error=error, content=content),
            400 if error else 200,
        )

    @app.get("/submit")
    @require_login
    @require_profile
    def submit_form():
        return _render_submit_form()

    @app.post("/submit")
    @require_login
    @require_profile
    def submit_receipt():
        user = _session_user()
        assert user is not None
        content = request.form.get("content", "").strip()
        if not content:
            return _render_submit_form(error="Receipt text is required.")

        parsed = parse_receipt(content)
        calculation = calculate_receipt(parsed)
        submitted_at = datetime.now().astimezone()
        period = period_for_timestamp(submitted_at)
        period_id = store.create_period(period.starts_on.isoformat(), period.ends_on.isoformat())
        receipt_id, _status, _contribution_cents = store.save_web_receipt(
            author_id=user.discord_id,
            submitted_at=submitted_at.isoformat(),
            content=content,
            period_id=period_id,
            parsed=parsed,
            calculation=calculation,
        )
        return redirect(url_for("submission_result", receipt_id=receipt_id))

    @app.get("/submit/<int:receipt_id>")
    @require_login
    @require_profile
    def submission_result(receipt_id: int):
        user = _session_user()
        assert user is not None
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None or receipt["author_id"] != user.discord_id:
            return ("Not found", 404)
        return render_template("submission_result.html", receipt=receipt)

    @app.get("/my-submissions")
    @require_login
    @require_profile
    def my_submissions():
        user = _session_user()
        assert user is not None
        rows = []
        for receipt in store.list_receipts_by_submitter(user.discord_id):
            rejection = (
                store.get_rejection(receipt["id"]) if receipt["status"] == "rejected" else None
            )
            rows.append(
                {
                    "id": receipt["id"],
                    "status": receipt["status"],
                    "contribution_cents": receipt["contribution_cents"],
                    "paid": receipt["payout_id"] is not None,
                    "content": receipt["current_content"],
                    "submitted_at": receipt["message_created_at"],
                    "rejected_by": (
                        _display_name_for(rejection["actor_id"]) if rejection else None
                    ),
                    "reject_reason": rejection["reason"] if rejection else None,
                    "review_reason": _review_reason(receipt),
                }
            )
        payouts = store.list_payouts(user.discord_id)
        profile = store.get_profile(user.discord_id)
        commission = (
            _commission_status(user.discord_id)
            if profile is not None and profile["role"] not in COMMISSION_EXEMPT_ROLES
            else None
        )
        return render_template(
            "my_submissions.html",
            commission=commission,
            unpaid_rows=[row for row in rows if not row["paid"]],
            paid_rows=[row for row in rows if row["paid"]],
            paid_total_cents=store.paid_total_cents(user.discord_id),
            unpaid_total_cents=store.unpaid_total_cents(user.discord_id),
            payouts=payouts,
        )

    def _commission_status(discord_id: str) -> dict[str, object]:
        """This week's commission standing for one staff member.

        Commission dues are otherwise only created when someone opens
        Commission Management, so make sure this week's exist first --
        otherwise a staff member would see nothing until an admin looked.
        """
        window = period_for_timestamp(_now_ist())
        period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
        store.ensure_commission_payments_for_period(
            period_id, amount_due_cents=DEFAULT_WEEKLY_COMMISSION_CENTS
        )
        return store.commission_status_for(discord_id, period_id)

    def _review_reason(receipt: sqlite3.Row) -> str | None:
        """Why the calculation sent a receipt to review, from its stored result."""
        if receipt["status"] != "review_required" or not receipt["calculation_json"]:
            return None
        try:
            return json.loads(receipt["calculation_json"]).get("reason")
        except (ValueError, AttributeError):
            return None

    def _submitter_label(receipt: sqlite3.Row) -> str:
        """Display identity for a receipt's submitter, preferring their profile.

        A profile (in-game name + CID) is the current, correct source once it
        exists. Falls back, in order, to: the old ticket_id/channel_id-based
        ticket lookup (receipts that predate profiles entirely), the Employee
        Records roster (a profile that existed and was since deleted -- its
        receipt/payout history is kept on purpose, see `delete_profile`),
        then the raw Discord ID so the submitter is still traceable.
        """
        profile = store.get_profile(receipt["author_id"])
        if profile is not None:
            return f"{profile['ingame_name']} (CID {profile['cid']})"
        if receipt["ticket_id"] is not None:
            ticket = store.get_ticket(receipt["ticket_id"])
        else:
            ticket = store.get_registered_ticket(receipt["channel_id"])
        if ticket is not None:
            return f"{ticket['employee_name']} (CID {ticket['cid']})"
        record = store.find_employee_record_by_discord_id(receipt["author_id"])
        if record is not None:
            return f"{record['character_name']} (former staff)"
        return receipt["author_id"]

    def _display_name_for(discord_id: str) -> str:
        """Short display name for an actor (e.g. who rejected a receipt, or
        who a payout was recorded for) -- their in-game name if they still
        have a profile, else their most recent Employee Record name if any
        (a deleted profile leaves payout/audit history behind on purpose,
        but the HR roster isn't touched by that deletion), else the raw
        Discord ID as a last resort."""
        profile = store.get_profile(discord_id)
        if profile is not None:
            return profile["ingame_name"]
        record = store.find_employee_record_by_discord_id(discord_id)
        if record is not None:
            return f"{record['character_name']} (former staff)"
        return discord_id

    @app.get("/admin")
    @require_login
    @require_staff_access
    def admin_dashboard():
        receipts_by_author: dict[str, list[sqlite3.Row]] = {}
        for receipt in store.list_all_receipts():
            receipts_by_author.setdefault(receipt["author_id"], []).append(receipt)
        submitters = [
            {
                "discord_id": author_id,
                "label": _submitter_label(receipts[0]),
                "receipt_count": len(receipts),
                "pending_count": sum(
                    1 for r in receipts if r["status"] == "approval_pending"
                ),
                "unpaid_cents": sum(
                    r["contribution_cents"]
                    for r in receipts
                    if r["status"] == "approved" and r["payout_id"] is None
                ),
            }
            for author_id, receipts in receipts_by_author.items()
        ]
        return render_template("admin.html", submitters=submitters)

    @app.get("/admin/submitter/<discord_id>")
    @require_login
    @require_staff_access
    def admin_submitter(discord_id: str):
        receipts = store.list_receipts_by_submitter(discord_id)
        if not receipts:
            return ("Not found", 404)
        rows = []
        for receipt in receipts:
            rejection = (
                store.get_rejection(receipt["id"]) if receipt["status"] == "rejected" else None
            )
            paid = receipt["payout_id"] is not None
            manual = None
            if receipt["status"] == "approved" and receipt["calculation_json"]:
                manual = json.loads(receipt["calculation_json"]).get("manual")
            rows.append(
                {
                    "id": receipt["id"],
                    "status": receipt["status"],
                    "contribution_cents": receipt["contribution_cents"],
                    "can_reject": receipt["status"] in REJECTABLE_STATUSES and not paid,
                    "can_recalculate": receipt["status"] == "review_required",
                    "review_reason": _review_reason(receipt),
                    "paid": paid,
                    "content": receipt["current_content"],
                    "submitted_at": receipt["message_created_at"],
                    "rejected_by": (
                        _display_name_for(rejection["actor_id"]) if rejection else None
                    ),
                    "reject_reason": rejection["reason"] if rejection else None,
                    "manual_approved_by": (
                        _display_name_for(manual["approved_by"]) if manual else None
                    ),
                    "manual_note": manual["note"] if manual else None,
                }
            )
        payouts = []
        for index, payout in enumerate(store.list_payouts(discord_id)):
            paid_at = datetime.fromisoformat(payout["paid_at"])
            within_window = (
                datetime.now().astimezone() - paid_at <= ReceiptStore.UNDO_PAYOUT_WINDOW
            )
            payouts.append(
                {
                    "id": payout["id"],
                    "total_cents": payout["total_cents"],
                    "paid_by": _display_name_for(payout["paid_by"]),
                    "paid_at": payout["paid_at"],
                    "note": payout["note"],
                    "can_undo": index == 0 and within_window,
                }
            )
        return render_template(
            "admin_submitter.html",
            discord_id=discord_id,
            label=_submitter_label(receipts[0]),
            unpaid_rows=[row for row in rows if not row["paid"]],
            paid_rows=[row for row in rows if row["paid"]],
            unpaid_cents=store.unpaid_total_cents(discord_id),
            paid_cents=store.paid_total_cents(discord_id),
            payouts=payouts,
        )

    @app.post("/admin/reject/<int:receipt_id>")
    @require_login
    @require_staff_access
    def admin_reject(receipt_id: int):
        user = _session_user()
        assert user is not None
        reason = request.form.get("reason", "").strip()
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None:
            return ("Receipt not found.", 404)

        try:
            store.reject_receipt(receipt["message_id"], user.discord_id, reason)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Rejected receipt #{receipt_id}: {reason}")
        return redirect(url_for("admin_submitter", discord_id=receipt["author_id"]))

    @app.post("/admin/recalculate/<int:receipt_id>")
    @require_login
    @require_staff_access
    def admin_recalculate(receipt_id: int):
        user = _session_user()
        assert user is not None
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None:
            return ("Receipt not found.", 404)

        try:
            status, contribution_cents = store.recalculate_receipt(
                receipt_id,
                actor_id=user.discord_id,
                parsed=parse_receipt(receipt["current_content"]),
            )
        except ValueError as error:
            return (str(error), 400)

        if status == "approved":
            flash(
                f"Receipt #{receipt_id} recalculated and approved for "
                f"${contribution_cents / 100:.2f}"
            )
        elif status == "review_required":
            flash(
                f"Receipt #{receipt_id} still can't be read automatically. "
                "Use Set Amount to approve it by hand, or reject it with a reason."
            )
        else:
            flash(f"Receipt #{receipt_id} recalculated: not eligible ($0)")
        return redirect(url_for("admin_submitter", discord_id=receipt["author_id"]))

    @app.post("/admin/approve-amount/<int:receipt_id>")
    @require_login
    @require_root
    def admin_approve_amount(receipt_id: int):
        user = _session_user()
        assert user is not None
        receipt = store.get_receipt_by_id(receipt_id)
        if receipt is None:
            return ("Receipt not found.", 404)
        back = redirect(url_for("admin_submitter", discord_id=receipt["author_id"]))
        try:
            amount_cents = _parse_dollars_to_cents(
                request.form.get("amount", ""), field_label="Amount"
            )
            store.approve_receipt_with_amount(
                receipt_id,
                amount_cents,
                actor_id=user.discord_id,
                note=request.form.get("note", ""),
            )
        except ValueError as error:
            flash(str(error))
            return back
        flash(f"Receipt #{receipt_id} approved for ${amount_cents / 100:.2f}.")
        return back

    @app.post("/admin/submitter/<discord_id>/payout")
    @require_login
    @require_staff_access
    def admin_submitter_payout(discord_id: str):
        user = _session_user()
        assert user is not None
        note = request.form.get("note", "").strip()
        try:
            store.record_payout(discord_id, actor_id=user.discord_id, note=note)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Recorded payout for {_display_name_for(discord_id)}.")
        return redirect(url_for("admin_submitter", discord_id=discord_id))

    @app.post("/admin/submitter/<discord_id>/payout/<int:payout_id>/undo")
    @require_login
    @require_staff_access
    def admin_submitter_payout_undo(discord_id: str, payout_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.undo_payout(payout_id, actor_id=user.discord_id, author_id=discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Undid payout for {_display_name_for(discord_id)}.")
        return redirect(url_for("admin_submitter", discord_id=discord_id))

    def _top_current_staff_payout(totals: list[sqlite3.Row]) -> sqlite3.Row | None:
        """The highest-paid row whose author still has a profile.

        A deleted profile leaves its payout history behind on purpose (see
        `delete_profile`), but a departed staffer topping a leaderboard on
        the current management dashboard is misleading -- skip straight to
        the next-highest row that's still current staff.
        """
        return next(
            (row for row in totals if store.get_profile(row["author_id"]) is not None), None
        )

    @app.get("/dashboard")
    @require_login
    @require_staff_access
    def management_dashboard():
        week_window = period_for_timestamp(datetime.now().astimezone(IST))
        period_totals = store.payout_totals_by_author(since=week_window.starts_at.isoformat())
        all_time_totals = store.payout_totals_by_author()
        period_top = _top_current_staff_payout(period_totals)
        all_time_top = _top_current_staff_payout(all_time_totals)
        # Make sure this week's dues exist even if nobody has opened
        # Commission Management yet, so the card isn't a misleading $0.
        store.ensure_commission_payments_for_period(
            store.create_period(
                week_window.starts_on.isoformat(), week_window.ends_on.isoformat()
            ),
            amount_due_cents=DEFAULT_WEEKLY_COMMISSION_CENTS,
        )
        last_week_starts_on = week_window.starts_on - timedelta(days=7)

        stats = {
            "active_staff": store.count_employee_records(status="Active"),
            "period_paid_cents": sum(row["total_cents"] for row in period_totals),
            "all_time_paid_cents": sum(row["total_cents"] for row in all_time_totals),
            "period_top_name": _display_name_for(period_top["author_id"]) if period_top else None,
            "period_top_cents": period_top["total_cents"] if period_top else 0,
            "all_time_top_name": (
                _display_name_for(all_time_top["author_id"]) if all_time_top else None
            ),
            "all_time_top_cents": all_time_top["total_cents"] if all_time_top else 0,
            "pending_commission_this_week_cents": store.unpaid_commission_for_week(
                week_window.starts_on.isoformat(),
                exclude_discord_ids=settings.sarkaar_discord_ids,
            )[1],
            "pending_commission_last_week_cents": store.unpaid_commission_for_week(
                last_week_starts_on.isoformat(),
                exclude_discord_ids=settings.sarkaar_discord_ids,
            )[1],
            "pending_signups": len(store.list_profiles(status="pending")),
        }
        return render_template("dashboard.html", stats=stats, week_window=week_window)

    @app.get("/staff")
    @require_login
    @require_staff_access
    def staff_management():
        user = _session_user()
        assert user is not None
        is_root, actor_rank = _actor_rank(settings, store, user.discord_id)
        grantable_roles = (
            PROFILE_ROLES
            if is_root
            else tuple(role for role in PROFILE_ROLES if profile_role_rank(role) <= actor_rank)
        )

        search = request.args.get("q", "").strip() or None
        status_filter = request.args.get("status", "").strip() or None
        profiles = store.list_profiles(search=search, status=status_filter)
        rows = []
        for profile in profiles:
            can_edit = is_root or actor_rank > profile_role_rank(profile["role"])
            # Deletion is permanent and irreversible (unlike Disable), so it's
            # reserved for the hardcoded Sarkaar admin only -- not the general
            # Manager/Boss hierarchy that can_edit follows -- and never
            # applies to the admin's own row.
            can_delete = is_root and not is_admin(settings, profile["discord_id"])
            rows.append(
                {
                    "profile": profile,
                    "can_edit": can_edit,
                    "can_delete": can_delete,
                }
            )
        # With no filter the list above is already everyone; only re-query
        # when a search or status filter narrowed it.
        all_profiles = profiles if not (search or status_filter) else store.list_profiles()
        counts = {
            "total": len(all_profiles),
            "approved": sum(1 for p in all_profiles if p["status"] == "approved"),
            "pending": sum(1 for p in all_profiles if p["status"] == "pending"),
        }
        return render_template(
            "staff.html",
            rows=rows,
            counts=counts,
            search=search or "",
            status_filter=status_filter or "",
            role_choices=grantable_roles,
        )

    @app.post("/staff/<discord_id>/update")
    @require_login
    @require_staff_access
    def staff_update(discord_id: str):
        user = _session_user()
        assert user is not None
        profile = store.get_profile(discord_id)
        if profile is None:
            return ("Profile not found.", 404)

        is_root, actor_rank = _actor_rank(settings, store, user.discord_id)
        target_rank = profile_role_rank(profile["role"])
        if not (is_root or actor_rank > target_rank):
            return ("You do not have permission to manage this account.", 403)

        role = request.form.get("role", "").strip()
        action = request.form.get("action", "").strip()
        if role and not is_root and profile_role_rank(role) > actor_rank:
            return ("You cannot grant a role above your own rank.", 403)
        try:
            store.set_profile_role(discord_id, role, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)
        if action == "approve":
            store.set_profile_status(discord_id, "approved", actor_id=user.discord_id)
            flash(f"Approved {profile['username']}.")
        elif action == "disable":
            store.set_profile_status(discord_id, "disabled", actor_id=user.discord_id)
            flash(f"Disabled {profile['username']}.")
        else:
            flash(f"Updated {profile['username']}'s role.")
        return redirect(url_for("staff_management"))

    @app.post("/staff/<discord_id>/delete")
    @require_login
    @require_staff_access
    def staff_delete(discord_id: str):
        user = _session_user()
        assert user is not None
        profile = store.get_profile(discord_id)
        if profile is None:
            return ("Profile not found.", 404)

        # Stricter than the Manager/Boss rank hierarchy staff_update follows --
        # deletion is permanent, so only the hardcoded Sarkaar admin may do it,
        # and never against their own (or any other hardcoded admin's) row.
        is_root, _ = _actor_rank(settings, store, user.discord_id)
        if not is_root:
            return ("Only the Sarkaar admin can delete a profile.", 403)
        if is_admin(settings, discord_id):
            return ("The Sarkaar admin's own profile can't be deleted.", 403)

        try:
            store.delete_profile(discord_id, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Deleted {profile['username']}'s profile.")
        return redirect(url_for("staff_management"))

    @app.get("/tow-trucks")
    @require_login
    @require_staff_access
    def tow_truck_management():
        user = _session_user()
        assert user is not None
        search = request.args.get("q", "").strip() or None
        rows = store.list_tow_trucks(search=search)
        assigned_ids = store.tow_truck_assigned_discord_ids()
        assignable_profiles = [
            profile
            for profile in store.list_profiles(status="approved")
            if profile["discord_id"] not in assigned_ids
        ]
        is_root, rank = _actor_rank(settings, store, user.discord_id)
        pending = store.list_pending_changes("tow_truck")
        pending_by_target = {p["target_id"]: p for p in pending if p["action"] == "update"}
        pending_creates = [
            {
                "pending": p,
                "payload": json.loads(p["payload_json"]),
                "assignee_name": _display_name_for(json.loads(p["payload_json"])["discord_id"]),
            }
            for p in pending
            if p["action"] == "create"
        ]
        return render_template(
            "tow_trucks.html",
            rows=rows,
            search=search or "",
            assignable_profiles=assignable_profiles,
            truck_models=TOW_TRUCK_MODELS,
            pending_by_target=pending_by_target,
            pending_creates=pending_creates,
            can_approve_changes=is_root or rank >= _BOSS_RANK,
        )

    @app.post("/tow-trucks")
    @require_login
    @require_staff_access
    def tow_truck_create():
        user = _session_user()
        assert user is not None
        discord_id = request.form.get("discord_id", "").strip()
        if not discord_id:
            flash("Select a staff member.")
            return redirect(url_for("tow_truck_management"))
        try:
            deposit_cents = _parse_dollars_to_cents(
                request.form.get("deposit_amount", ""), field_label="Deposit amount"
            )
            payload = {
                "discord_id": discord_id,
                "deposit_cents": deposit_cents,
                "paid": request.form.get("paid_status") == "paid",
                "date_assigned": request.form.get("date_assigned", ""),
                "truck_model": request.form.get("truck_model", ""),
                "truck_number": request.form.get("truck_number", ""),
            }
            if _needs_approval(user.discord_id):
                store.create_pending_change(
                    area="tow_truck",
                    action="create",
                    target_id=None,
                    payload=payload,
                    summary=f"Add tow truck assignment for {_display_name_for(discord_id)}",
                    requested_by=user.discord_id,
                )
                flash("Submitted for approval.")
                return redirect(url_for("tow_truck_management"))
            store.create_tow_truck(actor_id=user.discord_id, **payload)
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("tow_truck_management"))

        flash("Truck assignment added.")
        return redirect(url_for("tow_truck_management"))

    @app.post("/tow-trucks/<int:tow_truck_id>/update")
    @require_login
    @require_staff_access
    def tow_truck_update(tow_truck_id: int):
        user = _session_user()
        assert user is not None
        existing = store.get_tow_truck(tow_truck_id)
        if existing is None:
            return ("Tow truck assignment not found.", 404)
        try:
            deposit_cents = _parse_dollars_to_cents(
                request.form.get("deposit_amount", ""), field_label="Deposit amount"
            )
            payload = {
                "deposit_cents": deposit_cents,
                "paid": request.form.get("paid_status") == "paid",
                "date_assigned": request.form.get("date_assigned", ""),
                "truck_model": request.form.get("truck_model", ""),
                "truck_number": request.form.get("truck_number", ""),
            }
            if _needs_approval(user.discord_id):
                if store.pending_change_for_target("tow_truck", tow_truck_id) is not None:
                    flash("This assignment already has a change waiting for approval.")
                    return redirect(url_for("tow_truck_management"))
                store.create_pending_change(
                    area="tow_truck",
                    action="update",
                    target_id=tow_truck_id,
                    payload=payload,
                    summary=(
                        "Update tow truck assignment for "
                        f"{_display_name_for(existing['discord_id'])}"
                    ),
                    requested_by=user.discord_id,
                )
                flash("Submitted for approval.")
                return redirect(url_for("tow_truck_management"))
            store.update_tow_truck(tow_truck_id, actor_id=user.discord_id, **payload)
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("tow_truck_management"))

        flash("Truck assignment updated.")
        return redirect(url_for("tow_truck_management"))

    @app.post("/tow-trucks/<int:tow_truck_id>/delete")
    @require_login
    @require_root
    def tow_truck_delete(tow_truck_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.delete_tow_truck(tow_truck_id, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash("Truck assignment deleted.")
        return redirect(url_for("tow_truck_management"))

    @app.get("/commissions")
    @require_login
    @require_staff_access
    def commission_management():
        user = _session_user()
        assert user is not None
        window = _commission_week_window(request.args.get("week"))
        period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
        store.ensure_commission_payments_for_period(
            period_id, amount_due_cents=DEFAULT_WEEKLY_COMMISSION_CENTS
        )
        search = request.args.get("q", "").strip() or None
        rows = store.list_commission_payments(period_id, search=search)
        # Totals reflect the whole week regardless of the search box, so
        # filtering the table never makes the bottom summary look wrong.
        all_rows_this_week = rows if search is None else store.list_commission_payments(period_id)
        # A waived due isn't owed, so it's left out of Total Due and shown
        # on its own instead.
        # Fines are owed on top of the due, so they count in every total.
        total_due_cents = sum(
            row["amount_due_cents"] + row["fine_cents"]
            for row in all_rows_this_week
            if not row["waived"]
        )
        total_waived_cents = sum(
            row["amount_due_cents"] + row["fine_cents"]
            for row in all_rows_this_week
            if row["waived"]
        )
        total_collected_cents = sum(
            row["amount_due_cents"] + row["fine_cents"]
            for row in all_rows_this_week
            if row["paid"]
        )
        total_remaining_cents = total_due_cents - total_collected_cents
        now_ist = datetime.now().astimezone(IST)
        current_window = period_for_timestamp(now_ist)
        furthest_allowed = current_window.starts_on + timedelta(days=7)
        unpaid_mentions = "\n".join(
            f"<@{row['discord_id']}>" for row in rows if not row["paid"] and not row["waived"]
        )
        # Payments made on Monday for the week just ended are easy to mark
        # against the current week by mistake, since that's where this page
        # opens. Point out last week's leftovers so they get marked there.
        last_week_start = current_window.starts_on - timedelta(days=7)
        last_week_unpaid_count = 0
        if window.starts_on == current_window.starts_on:
            last_week_unpaid_count, _ = store.unpaid_commission_for_week(
                last_week_start.isoformat(),
                exclude_discord_ids=settings.sarkaar_discord_ids,
            )
        is_root, rank = _actor_rank(settings, store, user.discord_id)
        pending_by_target = {
            p["target_id"]: p for p in store.list_pending_changes("commission")
        }
        return render_template(
            "commissions.html",
            rows=rows,
            loa_days=store.leave_days_by_discord_id(
                window.starts_on.isoformat(), window.ends_on.isoformat()
            ),
            week_start=window.starts_on,
            week_end=window.ends_on,
            week_value=window.starts_on.isoformat(),
            today=now_ist.date(),
            prev_week=(window.starts_on - timedelta(days=7)).isoformat(),
            next_week=(window.starts_on + timedelta(days=7)).isoformat(),
            is_current_week=window.starts_on == current_window.starts_on,
            is_future_week=window.starts_on > current_window.starts_on,
            is_furthest_week=window.starts_on >= furthest_allowed,
            search=search or "",
            default_amount_cents=DEFAULT_WEEKLY_COMMISSION_CENTS,
            unpaid_mentions=unpaid_mentions,
            total_due_cents=total_due_cents,
            total_collected_cents=total_collected_cents,
            total_remaining_cents=total_remaining_cents,
            total_waived_cents=total_waived_cents,
            week_unpaid_count=sum(
                1 for row in all_rows_this_week if not row["paid"] and not row["waived"]
            ),
            last_week_unpaid_count=last_week_unpaid_count,
            last_week_value=last_week_start.isoformat(),
            waive_reasons=COMMISSION_WAIVE_REASONS,
            fine_cents=COMMISSION_FINE_CENTS,
            pending_by_target=pending_by_target,
            can_approve_changes=is_root or rank >= _BOSS_RANK,
        )

    @app.post("/commissions/<int:commission_id>/toggle-paid")
    @require_login
    @require_staff_access
    def commission_toggle_paid(commission_id: int):
        user = _session_user()
        assert user is not None
        row = store.get_commission_payment(commission_id)
        if row is None:
            return ("Commission due not found.", 404)
        if row["waived"]:
            flash("This commission is waived. Undo the waive before marking it paid.")
            return redirect(url_for("commission_management", week=request.form.get("week", "")))
        new_paid = not bool(row["paid"])
        if _needs_approval(user.discord_id):
            if store.pending_change_for_target("commission", commission_id) is not None:
                flash("This commission due already has a change waiting for approval.")
                return redirect(
                    url_for("commission_management", week=request.form.get("week", ""))
                )
            store.create_pending_change(
                area="commission",
                action="toggle_paid",
                target_id=commission_id,
                payload={"paid": new_paid},
                summary=(
                    f"Mark {row['ingame_name']}'s commission as "
                    f"{'paid' if new_paid else 'unpaid'}"
                ),
                requested_by=user.discord_id,
            )
            flash("Submitted for approval.")
            return redirect(url_for("commission_management", week=request.form.get("week", "")))
        try:
            store.set_commission_paid(commission_id, new_paid, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash(f"Marked {row['ingame_name']}'s commission as {'paid' if new_paid else 'unpaid'}.")
        return redirect(url_for("commission_management", week=request.form.get("week", "")))

    @app.post("/commissions/<int:commission_id>/fine")
    @require_login
    @require_staff_access
    def commission_set_fine(commission_id: int):
        user = _session_user()
        assert user is not None
        row = store.get_commission_payment(commission_id)
        if row is None:
            return ("Commission due not found.", 404)
        decision = request.form.get("decision", "")
        if decision not in ("impose", "waive"):
            return ("Invalid fine decision.", 400)
        if _needs_approval(user.discord_id):
            if store.pending_change_for_target("commission", commission_id) is not None:
                flash("This commission due already has a change waiting for approval.")
                return redirect(
                    url_for("commission_management", week=request.form.get("week", ""))
                )
            store.create_pending_change(
                area="commission",
                action="fine",
                target_id=commission_id,
                payload={"decision": decision},
                summary=(
                    f"Add a ${COMMISSION_FINE_CENTS / 100:,.0f} fine for {row['ingame_name']}"
                    if decision == "impose"
                    else f"Clear {row['ingame_name']}'s fines"
                ),
                requested_by=user.discord_id,
            )
            flash("Submitted for approval.")
            return redirect(url_for("commission_management", week=request.form.get("week", "")))
        try:
            store.set_commission_fine(
                commission_id, decision == "impose", actor_id=user.discord_id
            )
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("commission_management", week=request.form.get("week", "")))

        flash(
            f"Added a ${COMMISSION_FINE_CENTS / 100:,.0f} fine for {row['ingame_name']}."
            if decision == "impose"
            else f"Cleared fines for {row['ingame_name']}."
        )
        return redirect(url_for("commission_management", week=request.form.get("week", "")))

    @app.post("/commissions/<int:commission_id>/waive")
    @require_login
    @require_staff_access
    def commission_waive(commission_id: int):
        user = _session_user()
        assert user is not None
        week = request.form.get("week", "")
        row = store.get_commission_payment(commission_id)
        if row is None:
            return ("Commission due not found.", 404)
        undo = request.form.get("undo") == "1"
        reason = request.form.get("reason", "")
        note = request.form.get("note", "").strip()
        if _needs_approval(user.discord_id):
            if store.pending_change_for_target("commission", commission_id) is not None:
                flash("This commission due already has a change waiting for approval.")
                return redirect(url_for("commission_management", week=week))
            if undo:
                store.create_pending_change(
                    area="commission",
                    action="unwaive",
                    target_id=commission_id,
                    payload={},
                    summary=f"Undo the waive on {row['ingame_name']}'s commission",
                    requested_by=user.discord_id,
                )
            else:
                if reason not in COMMISSION_WAIVE_REASONS or (reason == "Other" and not note):
                    flash("Pick a reason, and add a note if the reason is Other.")
                    return redirect(url_for("commission_management", week=week))
                store.create_pending_change(
                    area="commission",
                    action="waive",
                    target_id=commission_id,
                    payload={"reason": reason, "note": note},
                    summary=(
                        f"Waive {row['ingame_name']}'s commission ({reason}"
                        f"{': ' + note if note else ''})"
                    ),
                    requested_by=user.discord_id,
                )
            flash("Submitted for approval.")
            return redirect(url_for("commission_management", week=week))
        try:
            if undo:
                store.unwaive_commission(commission_id, actor_id=user.discord_id)
            else:
                store.waive_commission(commission_id, reason, note, actor_id=user.discord_id)
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("commission_management", week=week))
        flash(
            f"Undid the waive on {row['ingame_name']}'s commission."
            if undo
            else f"Waived {row['ingame_name']}'s commission ({reason})."
        )
        return redirect(url_for("commission_management", week=week))

    @app.post("/commissions/<int:commission_id>/update")
    @require_login
    @require_staff_access
    def commission_update(commission_id: int):
        user = _session_user()
        assert user is not None
        row = store.get_commission_payment(commission_id)
        if row is None:
            return ("Commission due not found.", 404)
        try:
            amount_cents = _parse_dollars_to_cents(
                request.form.get("amount_due", ""), field_label="Amount due"
            )
            if _needs_approval(user.discord_id):
                if store.pending_change_for_target("commission", commission_id) is not None:
                    flash("This commission due already has a change waiting for approval.")
                    return redirect(
                        url_for("commission_management", week=request.form.get("week", ""))
                    )
                store.create_pending_change(
                    area="commission",
                    action="update",
                    target_id=commission_id,
                    payload={"amount_cents": amount_cents},
                    summary=(
                        f"Update {row['ingame_name']}'s commission due to "
                        f"${amount_cents / 100:.2f}"
                    ),
                    requested_by=user.discord_id,
                )
                flash("Submitted for approval.")
                return redirect(
                    url_for("commission_management", week=request.form.get("week", ""))
                )
            store.update_commission_amount(commission_id, amount_cents, actor_id=user.discord_id)
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("commission_management", week=request.form.get("week", "")))

        flash("Commission due updated.")
        return redirect(url_for("commission_management", week=request.form.get("week", "")))

    @app.post("/commissions/mark-all-paid")
    @require_login
    @require_root
    def commission_mark_all_paid():
        user = _session_user()
        assert user is not None
        window = _commission_week_window(request.form.get("week"))
        period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
        marked = store.mark_all_commissions_paid(period_id, actor_id=user.discord_id)
        flash(
            f"Marked {marked} commission due{'s' if marked != 1 else ''} paid for the week of "
            f"{window.starts_on:%d %b}."
            if marked
            else "Nothing to mark: every due this week is already paid or waived."
        )
        return redirect(url_for("commission_management", week=window.starts_on.isoformat()))

    @app.post("/commissions/<int:commission_id>/delete")
    @require_login
    @require_root
    def commission_delete(commission_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.delete_commission_payment(commission_id, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash("Commission due deleted.")
        return redirect(url_for("commission_management", week=request.form.get("week", "")))

    def _apply_pending_change(pending: sqlite3.Row, *, actor_id: str) -> None:
        """Perform the mutation a pending change describes, via the same
        store methods a Boss/Sarkaar's own immediate edit uses."""
        payload = json.loads(pending["payload_json"])
        if pending["area"] == "tow_truck":
            if pending["action"] == "create":
                store.create_tow_truck(actor_id=actor_id, **payload)
            elif pending["action"] == "update":
                store.update_tow_truck(pending["target_id"], actor_id=actor_id, **payload)
        elif pending["area"] == "commission":
            if pending["action"] == "toggle_paid":
                store.set_commission_paid(pending["target_id"], payload["paid"], actor_id=actor_id)
            elif pending["action"] == "fine":
                store.set_commission_fine(
                    pending["target_id"], payload["decision"] == "impose", actor_id=actor_id
                )
            elif pending["action"] == "waive":
                store.waive_commission(
                    pending["target_id"], payload["reason"], payload["note"], actor_id=actor_id
                )
            elif pending["action"] == "unwaive":
                store.unwaive_commission(pending["target_id"], actor_id=actor_id)
            elif pending["action"] == "update":
                store.update_commission_amount(
                    pending["target_id"], payload["amount_cents"], actor_id=actor_id
                )

    def _redirect_for_pending(pending: sqlite3.Row):
        if pending["area"] == "tow_truck":
            return redirect(url_for("tow_truck_management"))
        return redirect(url_for("commission_management", week=request.form.get("week", "")))

    @app.post("/pending-changes/<int:pending_id>/approve")
    @require_login
    @require_boss_or_root
    def pending_change_approve(pending_id: int):
        user = _session_user()
        assert user is not None
        pending = store.get_pending_change(pending_id)
        if pending is None:
            return ("Pending change not found.", 404)
        if pending["status"] != "pending":
            flash("This change has already been resolved.")
            return _redirect_for_pending(pending)
        # Claim the change before applying it: resolving is atomic, so if two
        # approvers click at once only one of them goes on to apply it.
        try:
            store.resolve_pending_change(pending_id, approved=True, actor_id=user.discord_id)
        except ValueError:
            flash("This change has already been resolved.")
            return _redirect_for_pending(pending)
        try:
            _apply_pending_change(pending, actor_id=user.discord_id)
        except ValueError as error:
            store.reopen_pending_change(pending_id, actor_id=user.discord_id, reason=str(error))
            flash(str(error))
            return _redirect_for_pending(pending)
        flash(f"Approved: {pending['summary']}.")
        return _redirect_for_pending(pending)

    @app.post("/pending-changes/<int:pending_id>/reject")
    @require_login
    @require_boss_or_root
    def pending_change_reject(pending_id: int):
        user = _session_user()
        assert user is not None
        pending = store.get_pending_change(pending_id)
        if pending is None:
            return ("Pending change not found.", 404)
        if pending["status"] != "pending":
            flash("This change has already been resolved.")
            return _redirect_for_pending(pending)
        store.resolve_pending_change(pending_id, approved=False, actor_id=user.discord_id)
        flash(f"Rejected: {pending['summary']}.")
        return _redirect_for_pending(pending)

    @app.get("/employees")
    @require_login
    @require_staff_access
    def employee_records():
        search = request.args.get("q", "").strip() or None
        status_filter = request.args.get("status", "").strip() or None
        rows = store.list_employee_records(search=search, status=status_filter)
        return render_template(
            "employees.html",
            rows=rows,
            search=search or "",
            status_filter=status_filter or "",
            statuses=EMPLOYEE_STATUSES,
            positions=PROFILE_ROLES,
            noc_statuses=NOC_STATUSES,
            today=datetime.now().astimezone(IST).date().isoformat(),
            on_leave_ids=store.on_leave_record_ids(
                datetime.now().astimezone(IST).date().isoformat()
            ),
            role_mismatches=(
                store.role_mismatches()
                if (u := _session_user()) is not None and is_admin(settings, u.discord_id)
                else []
            ),
        )

    @app.post("/employees/sync-roles")
    @require_login
    @require_root
    def employee_records_sync_roles():
        user = _session_user()
        assert user is not None
        changed = store.sync_profile_roles_from_records(actor_id=user.discord_id)
        flash(f"Synced the login role of {len(changed)} staff to their employee record.")
        return redirect(url_for("employee_records"))

    @app.post("/employees")
    @require_login
    @require_staff_access
    def employee_record_create():
        user = _session_user()
        assert user is not None
        fields = parse_employee_record(request.form.get("paste_text", ""))
        try:
            store.create_employee_record(
                character_name=fields.get("character_name", ""),
                character_id=fields.get("character_id", ""),
                phone_number=fields.get("phone_number", ""),
                rockstar_license=fields.get("rockstar_license", ""),
                discord_id=fields.get("discord_id", ""),
                date_joined=datetime.now().astimezone(IST).date().isoformat(),
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("employee_records"))

        flash(f"Added {fields.get('character_name', 'employee')} to the roster.")
        return redirect(url_for("employee_records"))

    @app.post("/employees/fill-missing")
    @require_login
    @require_root
    def employee_records_fill_missing():
        user = _session_user()
        assert user is not None
        records = parse_employee_records(request.form.get("paste_text", ""))
        if not records:
            flash("No employee records found in the pasted text.")
            return redirect(url_for("employee_records"))
        result = store.fill_missing_employee_details(records, actor_id=user.discord_id)
        flash(
            f"Filled missing details for {len(result['updated'])} record(s); "
            f"{len(result['unchanged'])} already complete."
        )
        if result["not_found"]:
            flash("No record with that CID: " + ", ".join(result["not_found"]))
        if result["name_mismatch"]:
            flash("Skipped, name doesn't match the CID: " + "; ".join(result["name_mismatch"]))
        return redirect(url_for("employee_records"))

    @app.post("/employees/<int:record_id>/update")
    @require_login
    @require_staff_access
    def employee_record_update(record_id: int):
        user = _session_user()
        assert user is not None
        if store.get_employee_record(record_id) is None:
            return ("Employee record not found.", 404)
        try:
            store.update_employee_record(
                record_id,
                status=request.form.get("status", ""),
                position=request.form.get("position", ""),
                reason=request.form.get("reason", ""),
                date_joined=request.form.get("date_joined", ""),
                date_left=request.form.get("date_left", ""),
                noc_status=request.form.get("noc_status", ""),
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("employee_records"))

        flash("Employee record updated.")
        return redirect(url_for("employee_records"))

    @app.post("/employees/<int:record_id>/delete")
    @require_login
    @require_root
    def employee_record_delete(record_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.delete_employee_record(record_id, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)

        flash("Employee record deleted.")
        return redirect(url_for("employee_records"))

    @app.get("/employees/<int:record_id>/history")
    @require_login
    @require_staff_access
    def employee_history(record_id: int):
        record = store.get_employee_record(record_id)
        if record is None:
            return ("Employee record not found.", 404)
        overview = store.employee_overview(record_id)
        events = [
            {
                "id": event["id"],
                "type": event["event_type"],
                "date": event["event_date"],
                # A strike shows the window it is active for in the Change column.
                "from_position": event["event_date"]
                if event["event_type"] == "Strike"
                else event["from_position"] or "",
                "to_position": store.strike_end(event["event_date"])
                if event["event_type"] == "Strike"
                else event["to_position"] or "",
                "reason": event["reason"] or "",
                "by": _display_name_for(event["created_by"]),
                "auto": False,
            }
            for event in store.list_employee_events(record_id)
        ]
        # Commission fines/waives come from the commission page, read-only here.
        for item in overview["commission_items"]:
            week = f"week of {item['starts_on']}"
            if item["fine_cents"]:
                events.append(
                    {
                        "id": None,
                        "type": "Commission Fine",
                        "date": item["starts_on"],
                        "from_position": "",
                        "to_position": "",
                        "reason": f"${item['fine_cents'] / 100:,.0f} fine, {week}",
                        "by": "Commissions",
                        "auto": True,
                    }
                )
            if item["waived"]:
                reason = " - ".join(
                    part for part in (item["waive_reason"], item["waive_note"]) if part
                )
                events.append(
                    {
                        "id": None,
                        "type": "Commission Waived",
                        "date": item["starts_on"],
                        "from_position": "",
                        "to_position": "",
                        "reason": f"{week}" + (f": {reason}" if reason else ""),
                        "by": _display_name_for(item["waived_by"]) if item["waived_by"] else "",
                        "auto": True,
                    }
                )
        events.sort(key=lambda e: (e["date"], e["id"] or 0), reverse=True)
        return render_template(
            "employee_history.html",
            record=record,
            events=events,
            overview=overview,
            strikes=overview["strikes"],
            max_strikes=MAX_STRIKES,
            event_types=[t for t in EMPLOYEE_EVENT_TYPES if not t.startswith("LOA")],
            on_leave=record["id"]
            in store.on_leave_record_ids(datetime.now().astimezone(IST).date().isoformat()),
            leave_statuses=EMPLOYEE_STATUSES[1:],
            positions=[p for p in PROFILE_ROLES if p],
            today=datetime.now().astimezone(IST).date().isoformat(),
        )

    @app.post("/employees/<int:record_id>/history")
    @require_login
    @require_staff_access
    def employee_history_add(record_id: int):
        user = _session_user()
        assert user is not None
        if request.form.get("event_type", "").startswith("LOA"):
            # An LOA is always logged as a start/end pair via /leave; a lone
            # half would never pair up.
            flash("Log leave with the Log LOA form.")
            return redirect(url_for("employee_history", record_id=record_id))
        try:
            store.add_employee_event(
                record_id,
                event_type=request.form.get("event_type", ""),
                event_date=request.form.get("event_date", ""),
                reason=request.form.get("reason", ""),
                to_position=request.form.get("to_position", ""),
                leave_status=request.form.get("leave_status", "Left"),
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
        else:
            flash("Added to the history.")
        return redirect(url_for("employee_history", record_id=record_id))

    @app.post("/employees/<int:record_id>/leave")
    @require_login
    @require_staff_access
    def employee_leave_add(record_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.add_employee_leave(
                record_id,
                start_date=request.form.get("start_date", ""),
                end_date=request.form.get("end_date", ""),
                reason=request.form.get("reason", ""),
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
        else:
            flash("LOA logged. They show as LOA on the roster while it runs.")
        return redirect(url_for("employee_history", record_id=record_id))

    @app.post("/employees/<int:record_id>/reinstate")
    @require_login
    @require_staff_access
    def employee_reinstate(record_id: int):
        user = _session_user()
        assert user is not None
        position = request.form.get("position", "")
        note = request.form.get("reason", "").strip()
        reason = " - ".join(
            part for part in (f"Reinstated as {position}" if position else "Reinstated", note) if part
        )
        try:
            store.add_employee_event(
                record_id,
                event_type="Rejoined",
                event_date=request.form.get("event_date", ""),
                reason=reason,
                to_position=position,
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
        else:
            flash("Reinstated. They are Active again; their NOC is back to Pending.")
        return redirect(url_for("employee_history", record_id=record_id))

    @app.post("/employees/<int:record_id>/history/<int:event_id>/delete")
    @require_login
    @require_root
    def employee_history_delete(record_id: int, event_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.delete_employee_event(event_id, actor_id=user.discord_id)
        except ValueError as error:
            return (str(error), 400)
        flash("History entry removed.")
        return redirect(url_for("employee_history", record_id=record_id))

    @app.get("/employees/import-discord-history")
    @require_login
    @require_root
    def employee_import_discord():
        plan = build_discord_plan(
            store.list_employee_records(), store.list_employee_events()
        )
        return render_template(
            "employee_import.html", plan=plan, records=store.list_employee_records()
        )

    @app.post("/employees/import-discord-history")
    @require_login
    @require_root
    def employee_import_discord_run():
        user = _session_user()
        assert user is not None
        # Names the importer matched by hand in the page's dropdowns.
        overrides = {
            key[len("map__"):]: int(value)
            for key, value in request.form.items()
            if key.startswith("map__") and value.isdigit()
        }
        plan = build_discord_plan(
            store.list_employee_records(), store.list_employee_events(), overrides
        )
        added, failed = 0, []
        # Oldest first, so a strike's 1/3, 2/3 chain comes out the way it was issued.
        for row in plan:
            if row.state != "add":
                continue
            try:
                store.add_employee_event(
                    row.record_id,
                    event_type=row.event_type,
                    event_date=row.date,
                    reason=row.reason,
                    to_position=row.to_position,
                    from_position=row.from_position or None,
                    actor_id=user.discord_id,
                    # Past promotions, resignations and comebacks are only logged:
                    # the records already show where those people ended up.
                    record_only=row.event_type in ("Promoted", "Left", "Rejoined"),
                )
            except ValueError as error:
                failed.append(f"{row.record_name} {row.date}: {error}")
            else:
                added += 1
        flash(f"Imported {added} history entries.")
        for line in failed:
            flash(f"Skipped {line}")
        return redirect(url_for("employee_import_discord"))

    def _sheets_state_path() -> Path:
        return Path(settings.hayes_database_path).resolve().parent / "sheets_sync_state.json"

    @app.get("/sheets")
    @require_login
    @require_root
    def sheets():
        config = SheetsConfig.from_settings(settings)
        return render_template(
            "sheets.html",
            config=config,
            state=read_state(_sheets_state_path()),
        )

    @app.post("/sheets/sync")
    @require_login
    @require_root
    def sheets_sync_now():
        user = _session_user()
        assert user is not None
        config = SheetsConfig.from_settings(settings)
        if not config.configured:
            flash("Google Sheets isn't set up on the server yet.")
            return redirect(url_for("sheets"))
        try:
            result = sync_all(store, GspreadClient(config.service_account_file), config)
        except Exception as error:  # noqa: BLE001 - bad key file, no network, etc.
            flash(f"Couldn't connect to Google Sheets ({error}).")
            return redirect(url_for("sheets"))
        write_state(_sheets_state_path(), result)
        store.record_event(
            "sheets_synced",
            actor_id=user.discord_id,
            details={"tabs": len(result.tabs), "errors": result.errors},
        )
        if result.ok:
            flash(f"Synced {len(result.tabs)} tabs to Google Sheets.")
        else:
            flash(f"Synced {len(result.tabs)} tabs; {len(result.errors)} failed (see below).")
        return redirect(url_for("sheets"))

    @app.post("/api/forms/<form_type>")
    def form_intake(form_type: str):
        """Receive one Google Form response from the Apps Script.

        JSON body: {"submitted_at": ISO time, "answers": [{"question", "answer"}],
        "files": [{"question", "filename", "mime_type", "data": base64}]}.
        Authenticated by the shared secret in the X-Forms-Secret header; with
        no secret configured the endpoint refuses everything.
        """
        expected = settings.hayes_forms_webhook_secret
        supplied = request.headers.get("X-Forms-Secret", "")
        if not expected or not secrets.compare_digest(expected, supplied):
            return ({"error": "unauthorized"}, 401)
        if form_type not in FORM_TYPES:
            return ({"error": "unknown form"}, 404)
        if (request.content_length or 0) > _FORM_MAX_REQUEST_BYTES:
            return ({"error": "request too large"}, 413)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("answers"), list):
            return ({"error": "expected JSON with an answers list"}, 400)
        answers = []
        for entry in payload["answers"][:_FORM_MAX_ANSWERS]:
            if not isinstance(entry, dict):
                return ({"error": "bad answer entry"}, 400)
            answers.append(
                {
                    "question": str(entry.get("question", "")).strip()[:500],
                    "answer": str(entry.get("answer", "")).strip()[:5000],
                }
            )
        files = []
        for entry in payload.get("files") or []:
            try:
                data = base64.b64decode(str(entry["data"]), validate=True)
            except (KeyError, TypeError, binascii.Error):
                return ({"error": "bad file data"}, 400)
            if len(data) > _FORM_MAX_FILE_BYTES:
                return ({"error": "file too large"}, 413)
            files.append(
                {
                    "question": str(entry.get("question", ""))[:500],
                    "filename": str(entry.get("filename", "file"))[:200],
                    "mime_type": str(entry.get("mime_type", "application/octet-stream"))[:100],
                    "data": data,
                }
            )
        submitted_at = str(payload.get("submitted_at") or "").strip()
        if not submitted_at:
            submitted_at = datetime.now().astimezone().isoformat()
        submission_id, created = store.create_form_submission(
            form_type=form_type, answers=answers, files=files, submitted_at=submitted_at
        )
        return ({"id": submission_id, "created": created}, 201 if created else 200)

    @app.get("/forms/<slug>")
    @require_login
    @require_staff_access
    def forms_list(slug: str):
        if slug not in _FORM_PAGES:
            return ("Not found.", 404)
        form_type, title = _FORM_PAGES[slug]
        status_filter = request.args.get("status", "").strip() or None
        search = request.args.get("q", "").strip() or None
        return render_template(
            "forms_list.html",
            slug=slug,
            title=title,
            rows=store.list_form_submissions(form_type, status=status_filter, search=search),
            status_filter=status_filter or "",
            search=search or "",
        )

    @app.post("/forms/<slug>/close")
    @require_login
    @require_staff_access
    def forms_close_selected(slug: str):
        """Close several New responses at once as already decided elsewhere
        (e.g. in the old Discord bot). Deliberately leaves Employee Records
        alone -- unlike accepting one response on its own page."""
        if slug not in _FORM_PAGES:
            return ("Not found.", 404)
        user = _session_user()
        assert user is not None
        decision = "Accepted" if request.form.get("decision") == "accept" else "Rejected"
        closed = 0
        for raw_id in request.form.getlist("ids"):
            try:
                store.decide_form_submission(
                    int(raw_id),
                    status=decision,
                    note="Decided in Discord before the website",
                    actor_id=user.discord_id,
                )
            except ValueError:
                continue
            closed += 1
        flash(f"Marked {closed} response(s) {decision.lower()}." if closed else "Nothing selected.")
        return redirect(url_for("forms_list", slug=slug))

    @app.post("/forms/<slug>/remove-duplicates")
    @require_login
    @require_root
    def forms_remove_duplicates(slug: str):
        if slug not in _FORM_PAGES:
            return ("Not found.", 404)
        user = _session_user()
        assert user is not None
        removed = store.remove_duplicate_form_submissions(
            _FORM_PAGES[slug][0], actor_id=user.discord_id
        )
        flash(
            f"Removed {removed} older duplicate response(s)."
            if removed
            else "No duplicates found."
        )
        return redirect(url_for("forms_list", slug=slug))

    @app.get("/forms/submission/<int:submission_id>")
    @require_login
    @require_staff_access
    def form_detail(submission_id: int):
        row = store.get_form_submission(submission_id)
        if row is None:
            return ("Submission not found.", 404)
        files = store.list_form_files(submission_id)
        file_questions = {f["question"] for f in files}
        answers = [
            a for a in json.loads(row["answers_json"]) if a["question"] not in file_questions
        ]
        record = (
            store.find_employee_record_by_character_id(row["character_id"])
            if row["character_id"]
            else None
        )
        slug = _FORM_SLUG_BY_TYPE[row["form_type"]]
        user = _session_user()
        assert user is not None
        is_root, rank = _actor_rank(settings, store, user.discord_id)
        return render_template(
            "form_detail.html",
            row=row,
            slug=slug,
            title=_FORM_PAGES[slug][1],
            answers=answers,
            files=files,
            record=record,
            decided_by=_display_name_for(row["decided_by"]) if row["decided_by"] else None,
            noc_by=_display_name_for(row["noc_issued_by"]) if row["noc_issued_by"] else None,
            can_issue_noc=is_root or rank >= _BOSS_RANK,
            today=_now_ist().date().isoformat(),
        )

    @app.get("/forms/file/<int:file_id>")
    @require_login
    @require_staff_access
    def form_file(file_id: int):
        row = store.get_form_file(file_id)
        if row is None:
            return ("File not found.", 404)
        mime = row["mime_type"]
        inline = mime in ("image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf")
        safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", row["filename"])
        disposition = "inline" if inline else "attachment"
        return Response(
            row["data"],
            mimetype=mime if inline else "application/octet-stream",
            headers={
                "Content-Disposition": f'{disposition}; filename="{safe_name}"',
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
            },
        )

    def _apply_decision_to_roster(row: sqlite3.Row, actor_id: str) -> str | None:
        """What accepting a submission does to the HR roster, matched by CID.

        Application -> a new Active record (unless the CID is already on it);
        resignation -> the existing record becomes Resigned with the date from
        the form and its NOC left Pending. Returns a message, or None.
        """
        cid = row["character_id"] or ""
        if not cid:
            return None
        existing = store.find_employee_record_by_character_id(cid)
        today = _now_ist().date().isoformat()
        if row["form_type"] == "application":
            if existing is not None:
                return None
            store.create_employee_record(
                character_name=row["character_name"] or "",
                character_id=cid,
                phone_number=row["phone_number"] or "",
                discord_id="",
                date_joined=today,
                actor_id=actor_id,
            )
            return "Added to Employee Records."
        if row["form_type"] == "resignation" and existing is not None:
            left = next(
                (
                    a["answer"]
                    for a in json.loads(row["answers_json"])
                    if "date of resignation" in a["question"].lower()
                ),
                "",
            )
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", left):
                left = today
            store.update_employee_record(
                existing["id"],
                status="Resigned",
                position=existing["position"] or "",
                reason=existing["reason"] or "Resigned (form)",
                date_joined=existing["date_joined"] or "",
                date_left=left,
                noc_status="Pending",
                actor_id=actor_id,
            )
            return "Employee Record marked Resigned."
        return None

    def _dm_applicant(row: sqlite3.Row, actor_id: str) -> str:
        """DM the applicant the outcome of an accepted/rejected response and
        remember how it went. Never raises: a failed DM must not undo or block
        the decision, it's recorded on the response (with a Resend button)."""
        text = decision_message(
            row["form_type"], row["status"], row["character_name"] or "", row["note"] or ""
        )
        if text is None:
            return ""
        token = settings.hayes_discord_bot_token
        if not token:
            return "DM not sent (no Discord bot configured)."
        fields = form_fields(json.loads(row["answers_json"]))
        try:
            user_id = resolve_user_id(
                token,
                settings.hayes_discord_guild_id,
                user_id=fields["discord_user_id"],
                username=row["discord_username"] or "",
            )
            send_dm(token, user_id, text)
        except DiscordDMError as error:
            store.record_form_dm(row["id"], status="failed", detail=str(error), actor_id=actor_id)
            return f"DM failed: {error}."
        store.record_form_dm(row["id"], status="sent", detail="", actor_id=actor_id)
        return "Applicant DMed."

    @app.post("/forms/submission/<int:submission_id>/dm")
    @require_login
    @require_staff_access
    def form_resend_dm(submission_id: int):
        user = _session_user()
        assert user is not None
        row = store.get_form_submission(submission_id)
        if row is None:
            return ("Submission not found.", 404)
        if row["status"] == "New":
            flash("Accept or reject the response first.")
        else:
            flash(_dm_applicant(row, user.discord_id) or "Nothing to send.")
        return redirect(url_for("form_detail", submission_id=submission_id))

    @app.post("/forms/submission/<int:submission_id>/decide")
    @require_login
    @require_staff_access
    def form_decide(submission_id: int):
        user = _session_user()
        assert user is not None
        row = store.get_form_submission(submission_id)
        if row is None:
            return ("Submission not found.", 404)
        decision = "Accepted" if request.form.get("decision") == "accept" else "Rejected"
        try:
            store.decide_form_submission(
                submission_id,
                status=decision,
                note=request.form.get("note", ""),
                actor_id=user.discord_id,
            )
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("form_detail", submission_id=submission_id))
        message = f"{decision}."
        message += " " + _dm_applicant(
            store.get_form_submission(submission_id), user.discord_id
        )
        if decision == "Accepted":
            try:
                extra = _apply_decision_to_roster(row, user.discord_id)
            except ValueError as error:
                extra = f"Employee Records not updated: {error}"
            if extra:
                message += " " + extra
        flash(message)
        return redirect(url_for("form_detail", submission_id=submission_id))

    @app.post("/forms/submission/<int:submission_id>/note")
    @require_login
    @require_staff_access
    def form_note(submission_id: int):
        user = _session_user()
        assert user is not None
        try:
            store.set_form_submission_note(
                submission_id, request.form.get("note", ""), actor_id=user.discord_id
            )
        except ValueError as error:
            return (str(error), 404)
        flash("Note saved.")
        return redirect(url_for("form_detail", submission_id=submission_id))

    @app.post("/forms/submission/<int:submission_id>/noc")
    @require_login
    @require_boss_or_root
    def form_issue_noc(submission_id: int):
        user = _session_user()
        assert user is not None
        noc_date = request.form.get("noc_date", "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", noc_date):
            flash("Enter the NOC date.")
            return redirect(url_for("form_detail", submission_id=submission_id))
        position = request.form.get("position", "").strip()
        if not position:
            flash("Enter the position the NOC should name.")
            return redirect(url_for("form_detail", submission_id=submission_id))
        try:
            store.record_noc_issued(
                submission_id, position=position, noc_date=noc_date, actor_id=user.discord_id
            )
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("form_detail", submission_id=submission_id))
        return redirect(url_for("form_noc", submission_id=submission_id))

    @app.get("/forms/submission/<int:submission_id>/noc")
    @require_login
    @require_staff_access
    def form_noc(submission_id: int):
        row = store.get_form_submission(submission_id)
        if row is None or row["form_type"] != "resignation" or not row["noc_issued_at"]:
            return ("No NOC has been issued for this resignation.", 404)
        return render_template(
            "noc.html",
            row=row,
            noc_date=datetime.strptime(row["noc_date"], "%Y-%m-%d").strftime("%d/%m/%Y"),
        )

    def _discord_hook_previews() -> dict[str, object]:
        now_ist = _now_ist()
        exclude = settings.sarkaar_discord_ids
        role_id = settings.hayes_reminder_role_id
        outstanding = outstanding_by_staff(store, now_ist, exclude_discord_ids=exclude)
        return {
            "reminder": reminder_message(
                role_id, unpaid_staff_names(store, now_ist, exclude_discord_ids=exclude)
            ),
            "outstanding": outstanding,
            "tag_messages": unpaid_tag_messages(outstanding),
        }

    def _send_to_discord(
        kind: str, messages: list[str], *, role_ids=(), user_ids=()
    ) -> bool:
        """Post `messages` in order and audit it; flashes and returns False on failure."""
        user = _session_user()
        assert user is not None
        webhook_url = settings.hayes_reminder_webhook_url.strip()
        if not webhook_url:
            flash("No Discord webhook is set up on the server (HAYES_REMINDER_WEBHOOK_URL).")
            return False
        sent = 0
        try:
            for message in messages:
                post_message(
                    webhook_url,
                    message,
                    role_ids=role_ids,
                    user_ids=user_ids,
                    username=settings.hayes_webhook_username,
                    avatar_url=settings.hayes_webhook_avatar_url,
                )
                sent += 1
        except (OSError, RuntimeError) as error:
            flash(f"Discord didn't accept the message ({error}). Sent {sent} of {len(messages)}.")
            ok = False
        else:
            ok = True
        if sent:
            store.record_event(
                "discord_message_sent",
                actor_id=user.discord_id,
                details={"kind": kind, "messages": messages[:sent]},
            )
        return ok

    @app.get("/discord-hook")
    @require_login
    @require_root
    def discord_hook():
        return render_template(
            "discord_hook.html",
            previews=_discord_hook_previews(),
            webhook_configured=bool(settings.hayes_reminder_webhook_url.strip()),
            role_id=settings.hayes_reminder_role_id,
            message_limit=DISCORD_MESSAGE_LIMIT,
        )

    @app.post("/discord-hook/reminder")
    @require_login
    @require_root
    def discord_hook_reminder():
        message = _discord_hook_previews()["reminder"]
        if _send_to_discord(
            "reminder", [message], role_ids=[settings.hayes_reminder_role_id]
        ):
            flash("Reminder sent to Discord.")
        return redirect(url_for("discord_hook"))

    @app.post("/discord-hook/tag-unpaid")
    @require_login
    @require_root
    def discord_hook_tag_unpaid():
        previews = _discord_hook_previews()
        if not previews["tag_messages"]:
            flash("Nobody owes anything right now, so there's no one to tag.")
            return redirect(url_for("discord_hook"))
        user_ids = [entry["discord_id"] for entry in previews["outstanding"]]
        if _send_to_discord("tag_unpaid", previews["tag_messages"], user_ids=user_ids):
            flash(f"Tagged {len(user_ids)} people who still owe.")
        return redirect(url_for("discord_hook"))

    @app.post("/discord-hook/custom")
    @require_login
    @require_root
    def discord_hook_custom():
        content = request.form.get("content", "").strip()
        tag_role = request.form.get("tag_role") == "1"
        if tag_role:
            content = f"{content}\n\n<@&{settings.hayes_reminder_role_id}>"
        if not request.form.get("content", "").strip():
            flash("Write a message first.")
            return redirect(url_for("discord_hook"))
        if len(content) > DISCORD_MESSAGE_LIMIT:
            flash(f"Discord messages can be at most {DISCORD_MESSAGE_LIMIT} characters.")
            return redirect(url_for("discord_hook"))
        # Pings only the staff role (if ticked) and people mentioned by ID;
        # never @everyone/@here.
        user_ids = re.findall(r"<@!?(\d+)>", content)
        if _send_to_discord(
            "custom",
            [content],
            role_ids=[settings.hayes_reminder_role_id] if tag_role else [],
            user_ids=user_ids,
        ):
            flash("Message sent to Discord.")
        return redirect(url_for("discord_hook"))

    @app.get("/audit-logs")
    @require_login
    @require_root
    def audit_logs():
        per_page = 50
        total = store.count_audit_events()
        total_pages = max(1, -(-total // per_page))  # ceiling division
        page = min(max(1, request.args.get("page", 1, type=int) or 1), total_pages)
        # One lookup per distinct actor, not per row: a page of 50 events is
        # usually only a handful of people.
        actor_names: dict[str, str] = {}

        def actor_name(actor_id: str) -> str:
            if actor_id not in actor_names:
                actor_names[actor_id] = _display_name_for(actor_id)
            return actor_names[actor_id]

        rows = [
            {
                "created_at": event["created_at"],
                "event_type": event["event_type"],
                "actor": actor_name(event["actor_id"]) if event["actor_id"] else "System",
                "details": json.loads(event["details_json"]) if event["details_json"] else {},
            }
            for event in store.list_audit_events(limit=per_page, offset=(page - 1) * per_page)
        ]
        return render_template(
            "audit_logs.html",
            rows=rows,
            page=page,
            total_pages=total_pages,
            total=total,
        )

    return app
