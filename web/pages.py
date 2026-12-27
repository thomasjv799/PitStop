"""What every page route shares: rendering, the way back, and the live fleet.

Kept apart from web/app.py so a feature can have its own router without
importing the application that registers it.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from db import client as db
from web import service
from web.config import (
    ADMIN_NAV, DOCUMENT_FIELDS, DOCUMENTS, NAV, SNOOZE_OPTIONS, SOON_DAYS, settings,
)

logger = logging.getLogger(__name__)

INDIA = timezone(timedelta(hours=5, minutes=30))

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(
    provider_name=settings.oidc_provider_name,
    documents=DOCUMENTS,
    snooze_options=SNOOZE_OPTIONS,
    soon_days=SOON_DAYS,
    detail_inputs=service.DETAIL_INPUTS,
    vehicle_classes=service.VEHICLE_CLASSES,
    fuel_types=service.FUEL_TYPES,
)


def today() -> date:
    # The owners are in India and the hosted app runs on UTC, which is still
    # yesterday there until 05:30.
    return datetime.now(INDIA).date()


def origin(request: Request) -> str:
    """Where the outside world can reach us.

    Behind a proxy that ends TLS the request looks like http://. The registered
    callback has the real address, except in mock mode, where it may name a
    different deployment.
    """
    if settings.is_oidc and settings.oidc_redirect_uri:
        parts = urlsplit(settings.oidc_redirect_uri)
        return f"{parts.scheme}://{parts.netloc}"
    return str(request.base_url).rstrip("/")


def load_fleet(today: date, include_archived: bool = False) -> list[dict]:
    return service.build_fleet(
        db.get_all_vehicles_with_expiry(include_archived=include_archived),
        today,
        db.get_active_snoozes(),
        db.get_reminder_counts(),
        SOON_DAYS,
    )


def nav_for(user: dict) -> tuple[tuple[str, str, str], ...]:
    return NAV + ADMIN_NAV if user.get("role") == "admin" else NAV


def _pending_badge(user: dict) -> int:
    """How many accounts are waiting — shown on the admin's Users tab."""
    if user.get("role") != "admin" or user.get("mode") == "dev":
        return 0
    try:
        return db.count_pending_web_users()
    except Exception:
        logger.warning("could not count pending users", exc_info=True)
        return 0


def page(request: Request, name: str, active: str, *, user: dict, **context):
    return templates.TemplateResponse(request, name, {
        "active": active,
        "user": user,
        "nav": nav_for(user),
        "pending_badge": _pending_badge(user),
        "today_text": service.format_long_date(today()),
        # Every dialog posts this, so an action lands back where it started.
        "back": service.safe_back(f"{quote(request.url.path)}?{request.url.query}"),
        **context,
    })


def back(to: str, *, notice: str = "", error: str = "") -> RedirectResponse:
    to = service.safe_back(to)
    params = {k: v for k, v in (("notice", notice), ("error", error)) if v}
    sep = "&" if "?" in to else "?"
    url = f"{to}{sep}{urlencode(params)}" if params else to
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


def check_field(field: str) -> None:
    if field not in DOCUMENT_FIELDS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown document {field!r}")
