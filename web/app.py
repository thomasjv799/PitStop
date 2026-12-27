"""FastAPI app: dashboard, fleet matrix, timeline, vehicle detail.

Every write goes through db/client.py — the same helpers the bot's tools
call — so the web tier adds no second way to change a vehicle.
"""

import html
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

import psycopg2

from db import client as db
from utils import email_digest, redact
from web import (
    auth, costs, exports, health, mcp_server, oauth, palette, service, sso_mock,
)
from web.config import (
    DOCUMENTS, LONG_LABELS, TIMELINE_FUTURE, TIMELINE_PAST, settings,
)
from web.pages import back as go_back
from web.pages import check_field, load_fleet, page, templates
from web.pages import today as _today

try:                                    # psycopg2 is present in every runtime
    from psycopg2 import errors as pgerrors
except ImportError:                     # pragma: no cover - import-time safety
    pgerrors = None

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent

app = FastAPI(title="PitStop", docs_url=None, redoc_url=None)
app.add_middleware(oauth.OpenToPages)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    max_age=settings.session_max_age,
    https_only=settings.session_https_only,
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(sso_mock.router)
app.include_router(costs.router)
app.include_router(exports.router)
app.include_router(palette.router)
app.include_router(oauth.router)
app.router.routes.append(mcp_server.route)


def _plain_page(title: str, body: str, status_code: int = 503) -> HTMLResponse:
    """A page with its styles inline: when the app cannot serve, neither the
    templates nor the stylesheet can be relied on. `body` must be escaped."""
    return HTMLResponse(
        "<!doctype html><html lang=en><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)} · PitStop</title>"
        "<style>:root{color-scheme:light dark;--text:#14171c;--muted:#535a66;"
        "--bg:#f3f4f6;--panel:#fff;--line:#d5d8de}"
        "@media (prefers-color-scheme: dark){:root{--text:#eceef1;--muted:#a9afb9;"
        "--bg:#0e1013;--panel:#17191d;--line:#3a3e46}}"
        "body{font:1rem/1.6 -apple-system,system-ui,'Segoe UI',Roboto,sans-serif;"
        "max-width:42rem;margin:0 auto;padding:12vh 1.5rem 3rem;"
        "color:var(--text);background:var(--bg)}"
        "h1{font-size:1.5rem;line-height:1.2;letter-spacing:-.015em;margin:0 0 .5rem}"
        "p{color:var(--muted)}li{margin:.5rem 0}"
        "code,pre{font:.875rem/1.5 ui-monospace,Menlo,Consolas,monospace;"
        "overflow-wrap:anywhere}"
        "pre{white-space:pre-wrap;padding:1rem;border:1px solid var(--line);"
        "border-radius:10px;background:var(--panel)}</style>"
        f"<h1>{html.escape(title)}</h1>{body}</html>",
        status_code=status_code,
    )


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    """A person who follows an old link gets a page; anything else gets JSON."""
    if exc.status_code != 404 or "text/html" not in request.headers.get("accept", ""):
        return await http_exception_handler(request, exc)
    return _plain_page(
        "Page not found",
        "<p>The link may be old, or the vehicle may have been renamed or deleted.</p>"
        "<p><a href='/fleet'>Go to the fleet</a></p>",
        status_code=404,
    )


@app.middleware("http")
async def _refuse_when_misconfigured(request: Request, call_next):
    """Serve a readable diagnosis instead of half-working.

    Import-time raises are invisible on a serverless host — the function dies
    before it can answer, and the reason is only in a log you have to go find.
    Refusing every request with the list of what is missing turns that into
    something the browser tells you. Only variable *names* appear; never values.
    """
    if settings.config_errors and request.url.path != "/healthz":
        items = "".join(
            f"<li><code>{html.escape(e)}</code></li>" for e in settings.config_errors
        )
        return _plain_page(
            "PitStop is not configured",
            "<p>The app started but is refusing to serve, because:</p>"
            f"<ul>{items}</ul>"
            "<p>Set these in your host's environment and redeploy — on Vercel, "
            "environment changes only apply to the <em>next</em> build.</p>",
        )
    try:
        return await call_next(request)
    except (db.DatabaseUnavailable, psycopg2.OperationalError) as exc:
        # Every page reads the fleet, so an unset or unreachable database is
        # the likeliest runtime failure. A bare 500 sends you to the logs for
        # something the page can say itself. Narrow on purpose: a genuine bug
        # must still surface as a real error.
        logger.exception("database unavailable serving %s", request.url.path)
        return _plain_page(
            "Cannot reach the database",
            "<p>The app is running, but the query failed:</p>"
            f"<pre>{html.escape(str(exc).strip() or exc.__class__.__name__)}</pre>"
            "<p>Check <code>DATABASE_URI</code>. A variable that exists but is "
            "<em>blank</em> counts as unset. On a host without IPv6 — GitHub "
            "Actions, Vercel — it must be a Supabase <em>pooler</em> URI; the "
            "direct <code>db.&lt;ref&gt;.supabase.co</code> host is IPv6-only.</p>",
        )


def _last_sweep() -> Optional[dict]:
    """Never a reason for the dashboard to fail: not knowing shows nothing."""
    try:
        return db.get_last_sweep()
    except Exception as exc:
        logger.warning("could not read the last reminder (%s)", type(exc).__name__)
        return None


def _sweep_health(last_sweep: Optional[dict]) -> dict:
    """Likewise."""
    now = datetime.now(timezone.utc)
    try:
        return service.sweep_health(
            db.get_last_sweep_run(), now, (last_sweep or {}).get("last_sent"))
    except Exception as exc:
        logger.warning("could not read sweep history (%s)", type(exc).__name__)
        return service.sweep_health(None, now)


# ── sign-in ──────────────────────────────────────────────────────────────


@app.get("/login", response_class=HTMLResponse)
def login(request: Request, notice: Optional[str] = None, error: Optional[str] = None):
    if auth.current_user(request):
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    # Nothing about the fleet — not even counts — is shown before sign-in.
    # With Google as the provider anyone can reach this page, and access to
    # the data is the thing approval is meant to gate.
    return templates.TemplateResponse(
        request, "login.html",
        {"settings": settings, "notice": notice, "error": error,
         "labels": [d[2] for d in DOCUMENTS]},
    )


@app.post("/login")
async def start_login(request: Request, email: str = Form("")):
    oauth.tidy(request.session)
    # Named one by one: "anything else" must never mean the dev sign-in, which
    # makes an administrator of whoever asks.
    if settings.auth_mode == "dev":
        return auth.sign_in_dev(request)
    if settings.mock_sso_active:
        return sso_mock.begin(request, email)
    if not settings.is_oidc:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # OIDC_REDIRECT_URI wins when set: behind a proxy that terminates TLS,
    # request.url_for builds an http:// URL the provider will reject.
    redirect_uri = settings.oidc_redirect_uri or str(request.url_for("callback"))
    return await auth.begin_oidc(request, redirect_uri)


@app.get("/auth/callback", name="callback")
async def callback(request: Request):
    if not (settings.is_oidc or settings.mock_sso_active):
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    # Read first: signing in empties the session.
    connecting = oauth.resume(request.session)
    try:
        if settings.mock_sso_active:
            result = sso_mock.complete(request)
        else:
            result = await auth.complete_oidc(request)
    except sso_mock.Cancelled:
        return go_back("/login", notice="Sign-in was cancelled.")
    except sso_mock.Refused as exc:
        return go_back("/login", error=str(exc))
    except (db.DatabaseUnavailable, psycopg2.Error):
        # The provider said yes and we could not look the account up. "Try
        # again" would send people round in circles over something only the
        # owner can fix.
        logger.exception("sign-in failed: database problem")
        return go_back("/login", error=(
            "Sign-in is down because PitStop has a problem with its database. "
            "There is nothing wrong with your account."))
    except Exception:
        logger.exception("sign-in callback failed")
        return RedirectResponse(
            "/login?error=Sign-in+failed.+Please+try+again.",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    destination = (connecting or "/") if result["approved"] else "/pending"
    return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/logout")
def logout(request: Request):
    auth.sign_out(request)
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


# ── pages ────────────────────────────────────────────────────────────────


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    notice: Optional[str] = None,
    error: Optional[str] = None,
    user: dict = Depends(auth.require_approved),
):
    """What is due, soonest first, and what the next 90 days hold."""
    today = _today()
    fleet = load_fleet(today)
    groups = service.queue_groups(fleet)
    last_sweep = _last_sweep()
    return page(
        request, "dashboard.html", "dashboard",
        user=user,
        heading=service.queue_heading(groups) if fleet else "No vehicles yet",
        stats=service.summarise(fleet),
        groups=groups,
        upcoming=service.next_due(fleet), dated=service.has_dates(fleet),
        horizon=service.horizon(fleet, today),
        future=TIMELINE_FUTURE,
        last_reminder=service.last_reminder_line(last_sweep),
        sweep_health=_sweep_health(last_sweep),
        notice=notice, error=error,
    )


@app.get("/fleet", response_class=HTMLResponse)
def fleet(
    request: Request,
    scope: str = "all",
    notice: Optional[str] = None,
    error: Optional[str] = None,
    user: dict = Depends(auth.require_approved),
):
    today = _today()
    scope = scope if scope in {"all", "attention", "archived"} else "all"

    if scope == "archived":
        rows = service.build_fleet(db.get_archived_vehicles(), today,
                                   db.get_active_snoozes(), db.get_reminder_counts())
        stats = service.summarise(load_fleet(today))
    else:
        live = load_fleet(today)
        rows = service.filter_rows(live, scope)
        stats = service.summarise(live)

    return page(
        request, "fleet.html", "fleet",
        user=user, rows=[{**row, "card": service.fleet_card(row)} for row in rows],
        stats=stats, scope=scope, notice=notice, error=error,
    )


@app.get("/timeline", response_class=HTMLResponse)
def timeline(request: Request, user: dict = Depends(auth.require_approved)):
    today = _today()
    fleet = load_fleet(today)
    rows = service.timeline_rows(fleet)
    return page(
        request, "timeline.html", "timeline",
        user=user, rows=rows, total=len(fleet), clear=len(fleet) - len(rows),
        groups=service.timeline_groups(fleet),
        upcoming=service.next_due(fleet), dated=service.has_dates(fleet),
        months=service.timeline_months(today),
        today_position=service.TODAY_POSITION, rail_min=service.RAIL_MIN,
        past=TIMELINE_PAST, future=TIMELINE_FUTURE,
    )


# ── adding and editing a vehicle ─────────────────────────────────────────


def _vehicle_form(request: Request, user: dict, *, form: dict, errors: dict,
                  vehicle: Optional[dict] = None, **extra):
    return page(
        request, "vehicle_form.html", "fleet", user=user,
        form=form, errors=errors, vehicle=vehicle,
        mode="edit" if vehicle else "new", **extra,
    )


@app.get("/vehicles/new", response_class=HTMLResponse)
def new_vehicle(request: Request, user: dict = Depends(auth.require_approved)):
    return _vehicle_form(request, user, form=service.blank_form(), errors={})


@app.post("/vehicles/new")
async def create_vehicle(request: Request, user: dict = Depends(auth.require_approved)):
    form = dict(await request.form())
    checked = service.validate_vehicle(form)
    errors = dict(checked["errors"])
    values = checked["values"]

    registration = values["registration_number"]
    if not errors and db.registration_exists(registration):
        errors["registration_number"] = f"{registration} is already tracked."

    if errors:
        return _vehicle_form(request, user, form=form, errors=errors)

    values.pop("_existing", None)
    try:
        db.create_vehicle(values)
    except Exception as exc:
        # The uniqueness check above is racy; the constraint is the real
        # guard, so a violation here is a field error, not a 500.
        if pgerrors and isinstance(exc, pgerrors.UniqueViolation):
            return _vehicle_form(
                request, user, form=form,
                errors={"registration_number": f"{registration} is already tracked."},
            )
        logger.exception("could not create vehicle %s", redact.reg(registration))
        return _vehicle_form(
            request, user, form=form,
            errors={"registration_number": "Could not save that vehicle."},
        )

    logger.info("%s added vehicle %s", auth.actor(user), redact.reg(registration))
    return go_back(f"/vehicles/{registration}", notice=f"{registration} added.")


@app.get("/vehicles/{registration}/edit", response_class=HTMLResponse)
def edit_vehicle(
    request: Request, registration: str,
    user: dict = Depends(auth.require_approved),
):
    vehicle = db.get_vehicle(registration)
    if not vehicle:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No vehicle {registration}")
    return _vehicle_form(
        request, user, form=service.form_from_vehicle(vehicle), errors={}, vehicle=vehicle
    )


@app.post("/vehicles/{registration}/edit")
async def save_vehicle(
    request: Request, registration: str,
    user: dict = Depends(auth.require_approved),
):
    vehicle = db.get_vehicle(registration)
    if not vehicle:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No vehicle {registration}")

    form = dict(await request.form())
    checked = service.validate_vehicle(form, existing_registration=registration)
    errors = dict(checked["errors"])
    values = checked["values"]
    new_registration = values["registration_number"]

    if not errors and db.registration_exists(new_registration, excluding_id=vehicle["id"]):
        errors["registration_number"] = f"{new_registration} is already tracked."

    if errors:
        return _vehicle_form(request, user, form=form, errors=errors, vehicle=vehicle)

    values.pop("_existing", None)
    if not db.update_vehicle(vehicle["id"], values):
        return _vehicle_form(
            request, user, form=form, vehicle=vehicle,
            errors={"registration_number": "Could not save that vehicle."},
        )

    logger.info("%s edited vehicle %s", auth.actor(user), redact.reg(registration))
    return go_back(f"/vehicles/{new_registration}", notice="Changes saved.")


@app.get("/vehicles/{registration}", response_class=HTMLResponse)
def vehicle_detail(
    request: Request,
    registration: str,
    notice: Optional[str] = None,
    error: Optional[str] = None,
    user: dict = Depends(auth.require_approved),
):
    vehicle = db.get_vehicle(registration)
    if not vehicle:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No vehicle {registration}")
    detail = service.build_detail(
        vehicle, _today(), db.get_active_snoozes(), db.get_reminder_offsets(vehicle["id"])
    )
    return page(
        request, "vehicle.html", "fleet",
        user=user, v=detail, notice=notice, error=error,
    )


@app.get("/pending", response_class=HTMLResponse)
def pending(request: Request):
    """Signed in, not yet approved. The only page such an account can see."""
    user = auth.account(request)
    if user["approved"]:
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request, "pending.html", {
            "user": user,
            # The owner is a real person, and has no say over demo accounts.
            "admin_email": "" if user.get("mode") == "mock" else settings.admin_email,
        }
    )


# ── admin: who can see the fleet ─────────────────────────────────────────


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(
    request: Request,
    notice: Optional[str] = None,
    error: Optional[str] = None,
    user: dict = Depends(auth.require_admin),
):
    recipients, recipient_error = [], None
    try:
        recipients = service.build_recipients(db.list_notification_recipients())
    except Exception:
        logger.warning("Could not read the recipient list", exc_info=True)
        recipient_error = "Could not read the recipient list."

    if user.get("mode") == "dev":
        return page(request, "users.html", "users", user=user, users=[], dev=True,
                     recipients=recipients, recipient_error=recipient_error,
                     fallback_to=email_digest.env_recipients(),
                     notice=notice, error=error)
    return page(
        request, "users.html", "users", user=user,
        users=service.build_users(db.list_web_users()), dev=False,
        recipients=recipients, recipient_error=recipient_error,
        fallback_to=email_digest.env_recipients(),
        notice=notice, error=error,
    )


def _other_admins(subject: str) -> int:
    """Administrators left without this one, counting only those who can
    sign in: the dummy provider's accounts cannot once a real one is in use."""
    return db.count_web_admins(
        exclude_subject=subject,
        exclude_prefix=auth.MOCK_PREFIX if settings.is_oidc else None)


@app.post("/admin/users/{subject}/approve")
def approve_user(
    subject: str,
    approved: str = Form("1"),
    user: dict = Depends(auth.require_admin),
):
    want = approved not in ("0", "false", "")
    # Revoking your own approval would lock you out of the page that undoes it.
    if not want and subject == user["sub"]:
        return go_back("/admin/users", error="You cannot revoke your own access.")
    if not want and _other_admins(subject) == 0:
        return go_back("/admin/users", error="That is the last admin — approve someone else first.")
    if not db.set_web_user_approved(subject, want, auth.actor(user)):
        return go_back("/admin/users", error="No such account.")
    logger.info("%s %s %s", auth.actor(user), "approved" if want else "revoked", subject)
    return go_back("/admin/users", notice="Access granted." if want else "Access revoked.")


@app.post("/admin/users/{subject}/role")
def set_role(
    subject: str,
    role: str = Form("member"),
    user: dict = Depends(auth.require_admin),
):
    if role not in ("admin", "member"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown role {role!r}")
    if role == "member" and _other_admins(subject) == 0:
        return go_back("/admin/users", error="That is the last admin — promote someone else first.")
    if not db.set_web_user_role(subject, role):
        return go_back("/admin/users", error="No such account.")
    logger.info("%s set %s to %s", auth.actor(user), subject, role)
    return go_back("/admin/users", notice=f"Role set to {role}.")


@app.post("/admin/users/{subject}/delete")
def delete_user(subject: str, user: dict = Depends(auth.require_admin)):
    """Remove the account row. They can sign in again, but land unapproved."""
    if subject == user["sub"]:
        return go_back("/admin/users", error="You cannot remove your own account.")
    if _other_admins(subject) == 0:
        return go_back("/admin/users", error="That is the last admin.")
    if not db.delete_web_user(subject):
        return go_back("/admin/users", error="No such account.")
    logger.warning("%s removed account %s", auth.actor(user), subject)
    return go_back("/admin/users", notice="Account removed.")


# ── admin: who receives the reminder digest ──────────────────────────────


@app.post("/admin/recipients")
def add_recipient(
    email: str = Form(""),
    name: str = Form(""),
    user: dict = Depends(auth.require_admin),
):
    """Add a mailbox to the reminder digest."""
    checked = service.validate_recipient({"email": email, "name": name})
    if not checked["ok"]:
        return go_back("/admin/users", error=next(iter(checked["errors"].values())))

    values = checked["values"]
    try:
        row = db.add_notification_recipient(
            values["email"], values["name"] or "", auth.actor(user)
        )
    except Exception:
        logger.exception("Could not add recipient %s", redact.email(values["email"]))
        return go_back("/admin/users", error="Could not add that address.")

    if row is None:
        return go_back("/admin/users", error="Could not add that address.")
    if row.get("inserted") is False:
        # Already present — the insert reactivated it rather than failing.
        return go_back("/admin/users",
                     notice=f"{values['email']} was already on the list; emails are on.")
    logger.info("%s added digest recipient %s", auth.actor(user),
                redact.email(values["email"]))
    return go_back("/admin/users", notice=f"{values['email']} will receive the reminder digest.")


@app.post("/admin/recipients/{recipient_id}/active")
def set_recipient_active(
    recipient_id: int,
    active: str = Form("1"),
    user: dict = Depends(auth.require_admin),
):
    want = active not in ("0", "false", "")
    if not db.set_notification_recipient_active(recipient_id, want):
        return go_back("/admin/users", error="No such recipient.")
    logger.info("%s %s recipient %s", auth.actor(user),
                "resumed" if want else "paused", recipient_id)
    return go_back("/admin/users",
                 notice="Emails resumed." if want else "Emails paused for that address.")


@app.post("/admin/recipients/{recipient_id}/delete")
def remove_recipient(recipient_id: int, user: dict = Depends(auth.require_admin)):
    if not db.delete_notification_recipient(recipient_id):
        return go_back("/admin/users", error="No such recipient.")
    logger.info("%s removed digest recipient %s", auth.actor(user), recipient_id)
    return go_back("/admin/users", notice="Removed from the reminder digest.")


@app.get("/healthz")
def healthz():
    """Deliberately reachable even when misconfigured, and it names only the
    missing variables — never their values.

    A database that cannot be used makes this "degraded", still with a 200:
    the app is running, and restarting it would not bring the database back.
    """
    if settings.config_errors:
        return {"status": "misconfigured", "blocking": settings.config_errors,
                "warnings": settings.config_warnings}
    database = health.database()
    body = {"status": "ok", "auth_mode": settings.auth_mode, "database": database}
    if settings.config_warnings:
        body["warnings"] = settings.config_warnings
    if settings.config_warnings or database != health.OK:
        body["status"] = "degraded"
    return body


# ── actions ──────────────────────────────────────────────────────────────


@app.post("/vehicles/{registration}/renew")
def renew(
    registration: str,
    field: str = Form(...),
    new_date: str = Form(...),
    cost: str = Form(""),
    back: str = Form("/"),
    user: dict = Depends(auth.require_approved),
):
    """Set a new expiry date.

    Writing a new date is all that is needed to restart the reminder cycle:
    reminder_log is keyed on the expiry date, so rows against the old date
    stop matching and the sweep begins again at −7d.

    The cost is optional and checked first, so a typo in it changes nothing.
    It is saved second and separately: failing to save it never undoes, or
    hides, a renewal that happened.
    """
    check_field(field)
    parsed, _ = service.parse_optional_date(new_date)
    if parsed is None:
        return go_back(back, error=f"{new_date!r} is not a valid date.")
    amount, problem = costs.parse_amount(cost)
    if problem:
        return go_back(back, error=f"Nothing was renewed. Check the cost: {problem}")

    if not db.update_vehicle_field(registration, field, parsed.isoformat()):
        return go_back(back, error=f"No vehicle {registration}.")

    logger.info("%s renewed %s.%s to %s", auth.actor(user), redact.reg(registration),
                field, parsed)
    notice = (f"{LONG_LABELS[field]} for {registration} now expires "
              f"{service.format_long_date(parsed)}.")
    if amount is None:
        return go_back(back, notice=notice)
    not_saved = costs.record_renewal(registration, field, amount, auth.actor(user))
    if not_saved:
        return go_back(back, notice=notice, error=not_saved)
    return go_back(back, notice=f"{notice} {costs.format_rupees(amount)} added to costs.")


@app.post("/vehicles/{vehicle_id}/snooze")
def snooze(
    vehicle_id: int,
    field: str = Form(...),
    duration: str = Form("30"),
    reason: str = Form(""),
    back: str = Form("/"),
    user: dict = Depends(auth.require_approved),
):
    """Suppress reminders for one document — for N days, or indefinitely."""
    check_field(field)
    if duration == "forever":
        until, window = None, "indefinitely"
    else:
        try:
            days = int(duration)
        except ValueError:
            return go_back(back, error=f"{duration!r} is not a number of days.")
        if days < 1:
            return go_back(back, error="Snooze at least one day.")
        try:
            until = _today() + timedelta(days=days)
        except OverflowError:
            return go_back(back, error="That is too many days. Pause it indefinitely instead.")
        window = f"until {service.format_long_date(until)}"

    try:
        db.snooze_reminder(vehicle_id, field, until, reason.strip(), auth.actor(user))
    except psycopg2.errors.ForeignKeyViolation:
        return go_back(back, error="That vehicle is no longer there.")
    logger.info("%s snoozed %s.%s %s", auth.actor(user), vehicle_id, field, window)
    return go_back(back, notice=f"{LONG_LABELS[field]} snoozed {window}.")


@app.post("/vehicles/{vehicle_id}/unsnooze")
def unsnooze(
    vehicle_id: int,
    field: str = Form(...),
    back: str = Form("/"),
    user: dict = Depends(auth.require_approved),
):
    check_field(field)
    if not db.unsnooze_reminder(vehicle_id, field):
        return go_back(back, error="That document was not snoozed.")
    logger.info("%s unsnoozed %s.%s", auth.actor(user), vehicle_id, field)
    return go_back(back, notice=f"{LONG_LABELS[field]} is back in the reminder cycle.")


@app.post("/vehicles/{registration}/archive")
def archive(
    registration: str,
    archived: str = Form("1"),
    user: dict = Depends(auth.require_approved),
):
    """Archive or restore. Reversible: the row and its history stay put."""
    want = archived not in ("0", "false", "")
    if not db.set_vehicle_archived(registration, want):
        return go_back("/fleet", error=f"No vehicle {registration}.")
    logger.info("%s %s %s", auth.actor(user), "archived" if want else "restored",
                redact.reg(registration))
    if want:
        return go_back("/fleet", notice=f"{registration} archived — it will not be reminded about.")
    return go_back(f"/vehicles/{registration}", notice=f"{registration} restored.")


@app.post("/vehicles/{registration}/delete")
def delete(
    registration: str,
    confirm: str = Form(""),
    user: dict = Depends(auth.require_approved),
):
    """Permanently remove a vehicle, its reminder history and its costs.

    The typed registration must match — this is the one action in the app
    with no undo, and a misplaced click should not be enough to trigger it.
    """
    if confirm.strip().upper() != registration.upper():
        return go_back(
            f"/vehicles/{registration}",
            error="Type the registration exactly to confirm deletion.",
        )
    if not db.delete_vehicle(registration):
        return go_back("/fleet", error=f"No vehicle {registration}.")
    logger.warning("%s permanently deleted %s", auth.actor(user), redact.reg(registration))
    return go_back("/fleet", notice=f"{registration}, its reminder history and any costs were deleted.")
