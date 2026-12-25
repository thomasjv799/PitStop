"""Taking the dates elsewhere: a private calendar feed and a CSV of the fleet.

A calendar app cannot sign in, so the feed's address is itself the credential.
It is signed rather than stored, and it is only half of the check: each fetch
also reads the account again, so the link stops when the person's access does.
"""

import csv
import io
import logging
import re
import string
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlsplit

import psycopg2
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse
from itsdangerous import BadSignature, URLSafeSerializer

from db import client as db
from web import auth, service
from web.config import DOCUMENTS, settings
from web.pages import page, today

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


# ── the link ─────────────────────────────────────────────────────────────


class _HideFeedLinks(logging.Filter):
    """uvicorn's access log prints the path, and here the path is a credential.

    Whatever stands in front of uvicorn (Vercel, a proxy) keeps its own log
    that this cannot reach; docs/calendar.md says so.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"/calendar/[^/?\s]+", "/calendar/[link]", arg)
                if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(_HideFeedLinks())


def _serializer() -> URLSafeSerializer:
    # Its own salt, so no session cookie or sign-in code can pass for a link.
    return URLSafeSerializer(settings.session_secret, salt="pitstop.calendar.feed")


def _approval_stamp(approved_at: Optional[datetime]) -> int:
    return round(approved_at.timestamp() * 1_000_000) if approved_at else 0


def feed_token(user: dict[str, Any]) -> str:
    """The same link every time, until the account is approved afresh.

    Carrying the moment of approval is what lets one person's link be replaced
    with nothing extra stored: revoke, approve again, and the old one is dead.
    """
    return _serializer().dumps({
        "mode": settings.auth_mode,
        "sub": user["sub"],
        "approved": _approval_stamp(user.get("approved_at")),
    })


def _may_read(token: str) -> bool:
    """Whether this link still belongs to somebody with access."""
    try:
        claims = _serializer().loads(token)
    except BadSignature:
        return False
    # The secret usually outlives a change of AUTH_MODE, and a dev link has no
    # account behind it to check.
    if claims.get("mode") != settings.auth_mode:
        return False
    if settings.auth_mode == "dev":
        return claims.get("sub") == settings.dev_user
    if not (settings.is_oidc or settings.mock_sso_active):
        return False
    row = db.get_web_user(claims.get("sub"))
    return bool(
        row and row["approved_at"]
        and _approval_stamp(row["approved_at"]) == claims.get("approved")
    )


def _origin(request: Request) -> str:
    """Where a calendar app can reach us.

    Behind a proxy that ends TLS the request looks like http://. The registered
    callback has the real address, except in mock mode, where it may name a
    different deployment.
    """
    if settings.is_oidc and settings.oidc_redirect_uri:
        parts = urlsplit(settings.oidc_redirect_uri)
        return f"{parts.scheme}://{parts.netloc}"
    return str(request.base_url).rstrip("/")


# ── the calendar file (RFC 5545) ─────────────────────────────────────────


def _ics_text(value: str) -> str:
    value = value.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    return "".join(ch for ch in value if ch >= " " and ch != "\x7f")


def _fold(line: str) -> str:
    """At most 75 octets a line, never cutting a character in half. The space
    that marks a continuation counts towards its line."""
    out, used = [], 0
    for ch in line:
        size = len(ch.encode())
        if used + size > 75:
            out.append("\r\n ")
            used = 1
        out.append(ch)
        used += size
    return "".join(out)


def _ics_date(day: date) -> str:
    return day.isoformat().replace("-", "")


def _event(row: dict, cell: dict, origin: str, stamp: str) -> list[str]:
    snoozed = cell["status"] == "snoozed"
    note = f"Registration {row['registration_number']}"
    if snoozed:
        until = service.format_long_date(cell["snoozed_until"])
        note += f"\nReminders are snoozed{f' until {until}' if until else ''}."
    title = f"{cell['long_label']} expires: {row['nickname']}"
    lines = [
        "BEGIN:VEVENT",
        # The vehicle and the document, not the date or the registration: a
        # renewal has to move this event, not leave it and add another.
        f"UID:vehicle-{row['id']}-{cell['field']}@pitstop",
        f"DTSTAMP:{stamp}",
        # No SEQUENCE: revisions are not stored, and a number worked out from
        # the date would go backwards when a date is corrected.
        f"LAST-MODIFIED:{stamp}",
        f"DTSTART;VALUE=DATE:{_ics_date(cell['date'])}",
    ]
    # Exclusive, so the next day. Left out it means one day, which is all that
    # can be said about the last day there is.
    if cell["date"] < date.max:
        lines.append(f"DTEND;VALUE=DATE:{_ics_date(cell['date'] + timedelta(days=1))}")
    return lines + [
        f"SUMMARY:{_ics_text(title + (' (snoozed)' if snoozed else ''))}",
        f"DESCRIPTION:{_ics_text(note)}",
        f"URL:{origin}/vehicles/{quote(row['registration_number'], safe='')}",
        "TRANSP:TRANSPARENT",
        # No VALARM. The sweep already sends reminders, and an alarm here would
        # ring on every device of every subscriber, snoozed or not.
        "END:VEVENT",
    ]


def build_calendar(rows: Iterable[dict], origin: str, now: datetime) -> str:
    """Every dated document as an all-day event."""
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//PitStop//Document expiries//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:PitStop expiries",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",        # the same, for clients older than RFC 7986
    ]
    for row in rows:
        for cell in row["cells"]:
            if cell["date"]:
                lines += _event(row, cell, origin, stamp)
    lines.append("END:VCALENDAR")
    return "".join(f"{_fold(line)}\r\n" for line in lines)


@router.get("/calendar", response_class=HTMLResponse)
def calendar(request: Request, user: dict = Depends(auth.require_approved)):
    """The page that hands out the link."""
    link = f"{_origin(request)}/calendar/{feed_token(user)}.ics"
    response = page(
        request, "calendar.html", "timeline", user=user, link=link,
        webcal=f"webcal://{link.split('://', 1)[1]}",
        lasts=settings.session_secret_explicit,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/calendar/{token}.ics")
def calendar_feed(request: Request, token: str):
    """No sign-in: the token is the credential. Every refusal looks the same
    as a page that does not exist, so a link cannot be probed for a reason."""
    try:
        if not _may_read(token):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        rows = service.build_fleet(
            db.get_all_vehicles_with_expiry(), today(), db.get_active_snoozes()
        )
    except (db.DatabaseUnavailable, psycopg2.OperationalError) as exc:
        # Handled here because the app-wide handler logs the path and shows the
        # reason. A calendar app keeps what it has when it gets a 503.
        logger.error("database unavailable for a calendar feed (%s)", type(exc).__name__)
        return Response(status_code=503, headers={"Retry-After": "3600"})
    return Response(
        build_calendar(rows, _origin(request), datetime.now(timezone.utc)),
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'inline; filename="pitstop.ics"',
            "Cache-Control": "private, no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex",
        },
    )


# ── the spreadsheet ──────────────────────────────────────────────────────


_STATUS_WORDS = {"overdue": "Overdue", "soon": "Due soon", "ok": "Clear",
                 "snoozed": "Snoozed", "na": "Not recorded"}

# The wide forms are what a Japanese or Chinese keyboard types, and Excel reads
# them as the ordinary ones.
_FORMULA_STARTS = tuple("=+-@＝＋－＠")
_INVISIBLE = string.whitespace + "\u00a0\u200b\ufeff"


def _csv_cell(value: Any) -> str:
    """Text a spreadsheet will show and not run. A leading apostrophe is how a
    spreadsheet itself marks a cell as text."""
    text = value.isoformat() if isinstance(value, date) else str(value or "")
    risky = text.startswith(("\t", "\r", "\n")) or text.lstrip(_INVISIBLE).startswith(
        _FORMULA_STARTS)
    return f"'{text}" if risky else text


def build_csv(rows: Iterable[dict], vehicles: Iterable[dict]) -> str:
    """One line per vehicle, in the order the fleet page shows them."""
    by_id = {v["id"]: v for v in vehicles}
    out = io.StringIO()
    writer = csv.writer(out)
    header = [label for _, label in service.DETAIL_FIELDS]
    for _, _, long in DOCUMENTS:
        header += [f"{long} expires", f"{long} status"]
    writer.writerow(header)
    for row in rows:
        vehicle = by_id[row["id"]]
        cells = [vehicle.get(key) for key, _ in service.DETAIL_FIELDS]
        for cell in row["cells"]:
            cells += [cell["date"], _STATUS_WORDS[cell["status"]]]
        writer.writerow([_csv_cell(c) for c in cells])
    return out.getvalue()


@router.get("/fleet.csv", dependencies=[Depends(auth.require_approved)])
def fleet_csv(scope: str = "all"):
    """The fleet page as a file, with the same `scope`."""
    day = today()
    if scope == "archived":
        vehicles = db.get_archived_vehicles()
    else:
        vehicles = db.get_all_vehicles_with_expiry()
    rows = service.filter_rows(
        service.build_fleet(vehicles, day, db.get_active_snoozes()), scope)
    part = f"-{scope}" if scope in ("attention", "archived") else ""
    return Response(
        # Excel takes a file without the mark for its own local encoding.
        ("\ufeff" + build_csv(rows, vehicles)).encode(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="pitstop-fleet{part}-{day.isoformat()}.csv"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
