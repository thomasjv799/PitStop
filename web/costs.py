"""What renewals cost: the page, and the arithmetic behind it.

The functions down to the router take plain rows and touch nothing, like the
ones in web/service.py.
"""

import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional

import psycopg2
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from db import client as db
from web import auth, service
from web.config import DOCUMENTS, LONG_LABELS
from web.pages import back as go_back
from web.pages import page

logger = logging.getLogger(__name__)

# Rupees, so Indian time. The hosted app runs on UTC, which until 05:30 is
# still yesterday here: a payment made this morning would count as the future.
INDIA = timezone(timedelta(hours=5, minutes=30))

# One crore. Far above any renewal, so more than this is a slipped finger.
AMOUNT_MAX = Decimal("10000000")
NOTE_MAX = 200

# Digits alone, or grouped the Indian way (1,25,000) or in threes (125,000).
# Checked, not just stripped: "12,50" is a typo, and 1250 would be a guess.
_WHOLE = re.compile(r"[0-9]+|[0-9]{1,2}(,[0-9]{2})*,[0-9]{3}|[0-9]{1,3}(,[0-9]{3})+")

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def today() -> date:
    return datetime.now(INDIA).date()


# ── amounts ──────────────────────────────────────────────────────────────


def format_rupees(amount: Decimal, paise: Optional[bool] = None) -> str:
    """`₹1,23,456`. Paise appear when there are some, unless told otherwise.
    The sign is dropped: a difference is described in words."""
    amount = amount.quantize(Decimal("0.01"))
    if paise is None:
        paise = amount != amount.to_integral_value()
    whole, _, fraction = f"{abs(amount):.{2 if paise else 0}f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    pairs = []
    while head:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + ",".join([*pairs, tail]) + (f".{fraction}" if paise else "")


def parse_amount(raw: str) -> tuple[Optional[Decimal], str]:
    """`(amount, problem)`. Blank is `(None, "")`: whether that is allowed is
    the caller's business. The text is matched before Decimal sees it, which
    would otherwise accept `NaN`, `1e9` and `1_000`."""
    text = "".join(raw.split()).removeprefix("₹")
    if not text:
        return None, ("Enter an amount such as 12,500." if raw.strip() else "")
    if text[0] in "-−":
        return None, "An amount cannot be negative."
    whole, point, fraction = text.partition(".")
    if not _WHOLE.fullmatch(whole) or (point and not re.fullmatch("[0-9]+", fraction)):
        return None, "Enter an amount such as 12,500 or 12,500.50."
    if len(fraction) > 2:
        return None, "Use at most two decimal places."
    amount = Decimal(whole.replace(",", "") + point + fraction)
    if amount > AMOUNT_MAX:
        return None, f"Enter {format_rupees(AMOUNT_MAX)} or less."
    return amount.quantize(Decimal("0.01")), ""


def validate_cost(form: dict, vehicle_ids: Iterable[int], on: date) -> dict[str, Any]:
    """Check the add form. Returns `values` and per-field `errors`."""
    errors: dict[str, str] = {}
    text = {k: str(form.get(k) or "").strip()
            for k in ("vehicle_id", "field", "amount", "paid_on", "note")}

    vehicle = {str(i): i for i in vehicle_ids}.get(text["vehicle_id"])
    if vehicle is None:
        errors["vehicle_id"] = "Choose a vehicle."
    if text["field"] not in LONG_LABELS:
        errors["field"] = "Choose a document."

    amount, problem = parse_amount(text["amount"])
    if amount is None:
        errors["amount"] = problem or "Enter what it cost."

    paid_on, valid = service.parse_optional_date(text["paid_on"])
    if not valid or paid_on is None:
        errors["paid_on"] = "Enter the date it was paid."
    elif paid_on > on:
        errors["paid_on"] = "That date is in the future."
    elif paid_on.year < 2000:       # a two-digit year, or a slip
        errors["paid_on"] = "Check the year."

    if len(text["note"]) > NOTE_MAX:
        errors["note"] = f"Keep the note under {NOTE_MAX} characters."
    elif "\x00" in text["note"]:
        errors["note"] = "Remove the unusual characters from the note."

    return {"errors": errors, "values": {
        "vehicle_id": vehicle, "field": text["field"], "amount": amount,
        "paid_on": paid_on, "note": text["note"]}}


# ── summary ──────────────────────────────────────────────────────────────


def _total(rows: Iterable[dict]) -> Decimal:
    return sum((r["amount"] for r in rows), Decimal(0))


def _bars(groups: list[dict]) -> list[dict]:
    """Add each group's total, its text, and its length against the longest."""
    for g in groups:
        g["total"] = _total(g["rows"])
        g["total_text"] = format_rupees(g["total"])
    longest = max((g["total"] for g in groups), default=Decimal(0))
    for g in groups:
        g["share"] = f"{g['total'] / longest:.4f}" if longest else "0"
    return groups


def _grouped(rows: list[dict], key: str) -> list[dict]:
    """Rows by `key`, costliest first."""
    groups: dict[Any, dict] = {}
    for r in rows:
        groups.setdefault(r[key], {"key": r[key], "rows": []})["rows"].append(r)
    return sorted(_bars(list(groups.values())), key=lambda g: -g["total"])


def compare_years(rows: list[dict], year: int, on: date) -> str:
    """How `year` stands against the one before, or "" when that would mislead.

    A year still running is held against the same days of the last one, never
    all of it. With nothing recorded for those days there is no comparison:
    that is far more likely to mean nobody wrote it down than that it was free.
    """
    before = [r for r in rows if r["paid_on"].year == year - 1]
    running = year == on.year
    if running:
        before = [r for r in before
                  if (r["paid_on"].month, r["paid_on"].day) <= (on.month, on.day)]
    now = [r for r in rows if r["paid_on"].year == year]
    if not before or not now:
        return ""
    period = f"the same period in {year - 1}" if running else str(year - 1)
    change = _total(now) - _total(before)
    if not change:
        return f"The same as {period}"
    return (f"{format_rupees(change)} {'more' if change > 0 else 'less'} than {period}, "
            f"which came to {format_rupees(_total(before))}")


def build_costs(rows: list[dict], raw_year: str, on: date) -> dict[str, Any]:
    """Everything the page shows for one year. A year with nothing in it, or a
    value that is not a year, falls back to the current one."""
    years = sorted({r["paid_on"].year for r in rows} | {on.year}, reverse=True)
    year = next((y for y in years if str(y) == raw_year), on.year)
    chosen = [{**r,
               "name": r["nickname"] or r["registration_number"],
               "archived": (r["status"] or "").upper() == db.ARCHIVED,
               "label": LONG_LABELS.get(r["expiry_field"], r["expiry_field"]),
               "paid_text": service.format_long_date(r["paid_on"])}
              for r in rows if r["paid_on"].year == year]
    # One entry with paise puts them on all, so the column still lines up.
    paise = any(r["amount"] != r["amount"].to_integral_value() for r in chosen)
    for r in chosen:
        r["amount_text"] = format_rupees(r["amount"], paise)

    months = _bars([
        {"label": label, "rows": [r for r in chosen if r["paid_on"].month == number]}
        for number, label in enumerate(MONTHS, 1)
    ])
    for m in months:      # whole rupees: twelve of these stand side by side
        m["total_text"] = format_rupees(m["total"], False) if m["rows"] else ""

    vehicles = _grouped(chosen, "vehicle_id")
    names = [g["rows"][0]["name"] for g in vehicles]
    for g, name in zip(vehicles, names):    # two vehicles may share a nickname
        mark = g["rows"][0]["registration_number"]
        g["name"] = f"{name} · {mark}" if names.count(name) > 1 else name

    return {
        "any": bool(rows), "years": years, "year": year,
        "total_text": format_rupees(_total(chosen)),
        "comparison": compare_years(rows, year, on),
        "months": months,
        "documents": _grouped(chosen, "expiry_field"),
        "vehicles": vehicles,
        "entries": chosen,
    }


# ── writing, from the renew dialog ───────────────────────────────────────


def record_renewal(registration: str, field: str, amount: Decimal, actor: str) -> str:
    """Save the cost of a renewal that has already happened. Returns "" or a
    sentence saying it was not saved.

    Nothing escapes: any error page here would report a renewal that did
    happen as one that failed."""
    lost = f"The cost of {format_rupees(amount)} was not saved"
    try:
        vehicle = db.get_vehicle(registration)
        if not vehicle:
            return f"{lost}, because the vehicle is no longer there."
        db.add_vehicle_cost(vehicle["id"], field, amount, today(), "", actor)
    except db.CostsTableMissing:
        logger.warning("cost not saved: migration 010 has not been applied")
        return f"{lost}, because costs are not set up yet. The Costs page says how."
    except Exception as exc:
        # The type only: a Postgres message can quote the row.
        logger.error("cost not saved (%s)", type(exc).__name__)
        return f"{lost}. Add it on the Costs page."
    return ""


# ── routes ───────────────────────────────────────────────────────────────


router = APIRouter()


def _render(request: Request, user: dict, form: Optional[dict] = None,
            errors: Optional[dict] = None, **messages):
    try:
        rows = db.list_vehicle_costs()
    except db.CostsTableMissing:
        logger.warning("costs page: migration 010 has not been applied")
        return page(request, "costs.html", "costs", user=user, missing=True, **messages)
    vehicles = db.get_all_vehicles_with_expiry(include_archived=True)
    on = today()
    return page(
        request, "costs.html", "costs", user=user, missing=False,
        c=build_costs(rows, request.query_params.get("year", ""), on),
        vehicles=sorted(vehicles, key=lambda v: (
            (v["status"] or "").upper() == db.ARCHIVED,
            (v["nickname"] or v["registration_number"]).lower())),
        archived=db.ARCHIVED, today=on.isoformat(), note_max=NOTE_MAX,
        document_labels=[(f, long) for f, _, long in DOCUMENTS],
        form=form or {"paid_on": on.isoformat()}, errors=errors or {}, **messages,
    )


@router.get("/costs", response_class=HTMLResponse)
def costs_page(
    request: Request,
    notice: Optional[str] = None,
    error: Optional[str] = None,
    user: dict = Depends(auth.require_approved),
):
    return _render(request, user, notice=notice, error=error)


@router.post("/costs")
def add_cost(
    request: Request,
    vehicle_id: str = Form(""),
    field: str = Form(""),
    amount: str = Form(""),
    paid_on: str = Form(""),
    note: str = Form(""),
    user: dict = Depends(auth.require_approved),
):
    form = {"vehicle_id": vehicle_id, "field": field, "amount": amount,
            "paid_on": paid_on, "note": note}
    known = {v["id"]: v for v in db.get_all_vehicles_with_expiry(include_archived=True)}
    checked = validate_cost(form, known, today())
    if checked["errors"]:
        return _render(request, user, form, checked["errors"])

    v = checked["values"]
    try:
        cost_id = db.add_vehicle_cost(
            v["vehicle_id"], v["field"], v["amount"], v["paid_on"], v["note"], auth.actor(user))
    except db.CostsTableMissing:
        return go_back("/costs", error="That cost was not saved.")
    except psycopg2.errors.ForeignKeyViolation:      # deleted since the page loaded
        return _render(request, user, form, {"vehicle_id": "That vehicle is no longer there."})

    logger.info("%s added cost %s", auth.actor(user), cost_id)
    vehicle = known[v["vehicle_id"]]
    # To the year it was paid in, or the new entry would be nowhere to be seen.
    return go_back(f"/costs?year={v['paid_on'].year}", notice=(
        f"{format_rupees(v['amount'])} added for "
        f"{vehicle['nickname'] or vehicle['registration_number']}, {LONG_LABELS[v['field']]}."))


@router.post("/costs/{cost_id}/delete")
def delete_cost(
    cost_id: int,
    back: str = Form("/costs"),
    user: dict = Depends(auth.require_approved),
):
    try:
        deleted = db.delete_vehicle_cost(cost_id)
    except db.CostsTableMissing:
        deleted = False
    if not deleted:
        return go_back(back, error="There is no such cost. It may already have been deleted.")
    logger.info("%s deleted cost %s", auth.actor(user), cost_id)
    return go_back(back, notice="Cost deleted.")
