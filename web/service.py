"""Turning vehicle rows into the dashboard's view model.

Pure functions over plain dicts — no database, no request. The routes fetch
rows and hand them here; the templates only render what comes back.
"""

import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from web.config import (
    DOCUMENTS, REMINDER_CATCH_UP_DAYS, REMINDER_OFFSETS, SOON_DAYS,
    TIMELINE_FUTURE, TIMELINE_PAST,
)

# U+2212 MINUS SIGN — the design uses it for overdue counts, and it lines up
# with digits in a way the ASCII hyphen does not.
MINUS = "−"

# Statuses that put a vehicle in the "needs attention" bucket.
ATTENTION = ("overdue", "soon")


def format_date(value: Optional[date]) -> str:
    """`12 Jan 27` — the compact form the matrix uses."""
    return value.strftime("%d %b %y") if value else ""


def format_long_date(value: Optional[date]) -> str:
    """`12 Jan 2027` — for the action dialog, where there is room."""
    return value.strftime("%d %b %Y") if value else ""


def format_days(days: int) -> str:
    """`5d` ahead, `−11d` behind."""
    return f"{days}d" if days >= 0 else f"{MINUS}{abs(days)}d"


def classify(days: Optional[int], snoozed: bool, soon_days: int = SOON_DAYS) -> str:
    """One of: na, snoozed, overdue, soon, ok.

    Snooze wins over urgency because a snoozed document is deliberately out
    of the reminder cycle — showing it as overdue would re-raise something
    the user already dismissed.
    """
    if days is None:
        return "na"
    if snoozed:
        return "snoozed"
    if days < 0:
        return "overdue"
    if days <= soon_days:
        return "soon"
    return "ok"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def state_text(days: Optional[int], snoozed: bool) -> str:
    """The same fact as the chip, in words. `−11d` is not something a screen
    reader can say, so this is what a document's accessible name ends with."""
    if days is None:
        return "no date recorded"
    if days == 0:
        text = "expires today"
    elif days < 0:
        text = f"overdue by {plural(-days, 'day')}"
    else:
        text = f"due in {plural(days, 'day')}"
    return f"{text}, reminders paused" if snoozed else text


def next_offset(days: Optional[int], fired: Iterable[int] = ()) -> Optional[int]:
    """The next reminder for a document `days` out: unsent, and still sendable.

    The sweep fires at `expiry_date + offset` and looks back
    REMINDER_CATCH_UP_DAYS, so a missed offset inside that window is what goes
    out next, not the one after it.
    """
    if days is None:
        return None
    sent = set(fired)
    ahead = [o for o in REMINDER_OFFSETS
             if o not in sent and o + days >= -REMINDER_CATCH_UP_DAYS]
    return min(ahead) if ahead else None


def next_reminder(expiry: Optional[date], days: Optional[int],
                  fired: Iterable[int]) -> dict[str, Any]:
    """The same, as the fields a page shows. Due now reads as `today`."""
    offset = next_offset(days, fired)
    if expiry is None or days is None or offset is None:
        return {"next_offset": None, "next_offset_date": ""}
    due = offset + days <= 0
    return {"next_offset": offset,
            "next_offset_date": "today" if due else format_date(offset_date(expiry, offset))}


def offset_date(expiry: date, offset: int) -> date:
    try:
        return expiry + timedelta(days=offset)
    except OverflowError:       # 31 Dec 9999, typed to mean "never"
        return date.max


def is_archived(vehicle: dict) -> bool:
    return (vehicle.get("status") or "").lower() == "archived"


def build_cell(
    vehicle: dict,
    field: str,
    short_label: str,
    long_label: str,
    today: date,
    snoozes: dict[tuple[int, str], dict],
    reminders: dict[tuple[int, str, date], dict],
    soon_days: int = SOON_DAYS,
) -> dict[str, Any]:
    """One document of one vehicle, ready to render."""
    expiry = vehicle.get(field)
    snooze = snoozes.get((vehicle["id"], field))
    days = (expiry - today).days if expiry else None
    status = classify(days, snooze is not None, soon_days)

    sent, fired = 0, ()
    if expiry:
        log = reminders.get((vehicle["id"], field, expiry))
        if log:
            sent, fired = int(log["sent"]), log.get("offsets") or ()

    return {
        "field": field,
        "label": short_label,
        "long_label": long_label,
        "date": expiry,
        "date_text": format_date(expiry),
        "long_date_text": format_long_date(expiry),
        "days": days,
        "days_text": format_days(days) if days is not None else "",
        "status": status,
        "state_text": state_text(days, snooze is not None),
        "snooze": snooze,
        "snoozed_until": snooze.get("snoozed_until") if snooze else None,
        "snooze_reason": (snooze.get("reason") if snooze else None) or "",
        "snooze_by": (snooze.get("created_by") if snooze else None) or "",
        "reminders_sent": sent,
        "reminders_total": len(REMINDER_OFFSETS),
        "archived": is_archived(vehicle),
        **next_reminder(expiry, days, fired),
    }


def build_row(
    vehicle: dict,
    today: date,
    snoozes: dict[tuple[int, str], dict],
    reminders: dict[tuple[int, str, date], dict],
    soon_days: int = SOON_DAYS,
) -> dict[str, Any]:
    cells = [
        build_cell(vehicle, field, short, long, today, snoozes, reminders, soon_days)
        for field, short, long in DOCUMENTS
    ]
    statuses = {c["status"] for c in cells}
    return {
        "id": vehicle["id"],
        "nickname": vehicle.get("nickname") or vehicle["registration_number"],
        "registration_number": vehicle["registration_number"],
        "owner_name": vehicle.get("owner_name") or "",
        "archived": is_archived(vehicle),
        "cells": cells,
        # A row's own worst status, used for sorting and for the filter.
        "worst": (
            "overdue" if "overdue" in statuses
            else "soon" if "soon" in statuses
            else "ok"
        ),
        "soonest": min(
            (c["days"] for c in cells if c["days"] is not None and c["status"] != "snoozed"),
            default=None,
        ),
    }


def index_snoozes(rows: Iterable[dict]) -> dict[tuple[int, str], dict]:
    return {(r["vehicle_id"], r["expiry_field"]): dict(r) for r in rows}


def index_reminders(rows: Iterable[dict]) -> dict[tuple[int, str, date], dict]:
    return {
        (r["vehicle_id"], r["expiry_field"], r["expiry_date"]): dict(r) for r in rows
    }


def build_fleet(
    vehicles: Iterable[dict],
    today: date,
    snooze_rows: Iterable[dict] = (),
    reminder_rows: Iterable[dict] = (),
    soon_days: int = SOON_DAYS,
) -> list[dict[str, Any]]:
    """Every vehicle as a matrix row, nearest expiry first."""
    snoozes = index_snoozes(snooze_rows)
    reminders = index_reminders(reminder_rows)
    rows = [build_row(v, today, snoozes, reminders, soon_days) for v in vehicles]
    # Vehicles with nothing dated at all sink to the bottom rather than
    # sorting alongside the most urgent.
    rows.sort(key=lambda r: (r["soonest"] is None, r["soonest"] or 0, r["nickname"]))
    return rows


def summarise(rows: Iterable[dict]) -> dict[str, int]:
    """Fleet counts for the header and the sign-in panel.

    `overdue` and `soon` are disjoint vehicle counts — a vehicle with one
    overdue document and one due next week is counted once, as overdue —
    so `overdue + soon` is the number of vehicles needing attention.
    """
    rows = list(rows)
    return {
        "total": len(rows),
        "overdue": sum(1 for r in rows if r["worst"] == "overdue"),
        "soon": sum(1 for r in rows if r["worst"] == "soon"),
        "attention": sum(1 for r in rows if r["worst"] in ATTENTION),
    }


def filter_rows(rows: Iterable[dict], scope: str) -> list[dict]:
    """`all` or `attention` — the two filter buttons on the header."""
    rows = list(rows)
    if scope == "attention":
        return [r for r in rows if r["worst"] in ATTENTION]
    return rows


# ── where an action returns to ───────────────────────────────────────────


def safe_back(raw: str) -> str:
    """`raw` if it is a path on this site, otherwise `/`.

    The value comes back to us in a form field, so it is untrusted. The raw
    string is judged before anything is trimmed: browsers drop tabs and
    newlines from a URL and read a backslash as a slash, so `/\\t/evil` and
    `/\\\\evil` both mean `//evil`, which is another host.

    An old notice or error is dropped, or it would reappear beside the new one.
    """
    if (
        not raw.startswith("/")
        or raw.startswith("//")
        or "\\" in raw
        or not raw.isprintable()
    ):
        return "/"
    parts = urlsplit(raw)
    query = urlencode([
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in ("notice", "error")
    ])
    return f"{parts.path}?{query}" if query else parts.path


# ── the action queue (dashboard) ─────────────────────────────────────────


def _documents(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """Every dated document, flattened out of its vehicle, soonest first."""
    out = [
        {
            **cell,
            "vehicle_id": row["id"],
            "nickname": row["nickname"],
            "registration_number": row["registration_number"],
            "owner_name": row["owner_name"],
            "headline": _headline(cell),
        }
        for row in rows for cell in row["cells"] if cell["date"]
    ]
    out.sort(key=lambda i: (i["days"], i["nickname"]))
    return out


def queue_items(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """Every document that needs doing, most urgent first.

    One entry per *document*, not per vehicle — a vehicle with two lapsed
    documents is two things to deal with, and collapsing them would hide one.
    Snoozed documents come last: they are shown so a snooze can be undone,
    not because they need action.
    """
    items = [i for i in _documents(rows) if i["status"] in ("overdue", "soon", "snoozed")]
    items.sort(key=lambda i: i["status"] == "snoozed")      # stable: still soonest first
    return items


def _headline(cell: dict) -> str:
    """`Pollution (PUCC) expired 11 days ago` — one document in one line."""
    label, days = cell["long_label"], cell["days"]
    if days is None:
        return f"{label} has no date recorded"
    if days < 0:
        text = f"{label} expired {plural(-days, 'day')} ago"
    elif days == 0:
        text = f"{label} expires today"
    else:
        text = f"{label} due in {plural(days, 'day')}"
    return f"{text}, reminders paused" if cell["status"] == "snoozed" else text


THIS_WEEK = 7


def queue_groups(rows: Iterable[dict], soon_days: int = SOON_DAYS) -> list[dict[str, Any]]:
    """The queue cut where the urgency changes. Empty groups are left out."""
    items = queue_items(rows)
    # The window is configurable, so the last group only claims to be a month
    # when it is about one.
    later = "This month" if THIS_WEEK < soon_days <= 31 else f"Next {soon_days} days"
    groups = (
        ("overdue", "Overdue", [i for i in items if i["status"] == "overdue"]),
        ("week", "This week",
         [i for i in items if i["status"] == "soon" and i["days"] <= THIS_WEEK]),
        ("month", later,
         [i for i in items if i["status"] == "soon" and i["days"] > THIS_WEEK]),
        ("paused", "Paused", [i for i in items if i["status"] == "snoozed"]),
    )
    return [{"key": k, "title": t, "entries": found} for k, t, found in groups if found]


def queue_heading(groups: Iterable[dict]) -> str:
    """`2 overdue, 3 due this week` — the page's one-line answer."""
    count = {g["key"]: len(g["entries"]) for g in groups}
    overdue, week, month = (count.get(k, 0) for k in ("overdue", "week", "month"))
    if overdue and week:
        return f"{overdue} overdue, {week} due this week"
    if overdue:
        return f"{plural(overdue, 'document')} overdue"
    if week:
        return f"{plural(week, 'document')} due this week"
    if month:
        return f"{plural(month, 'document')} due soon"
    return "Nothing is due"


def next_due(rows: Iterable[dict]) -> Optional[dict[str, Any]]:
    """The first document still ahead of us that nobody has paused."""
    return next((i for i in _documents(rows)
                 if i["days"] >= 0 and i["status"] != "snoozed"), None)


def has_dates(rows: Iterable[dict]) -> bool:
    """Whether anything is dated at all. With `next_due` empty, this tells "no
    dates recorded" from "all that is left is paused"."""
    return any(_documents(rows))


# ── the horizon (dashboard) ──────────────────────────────────────────────


# Weeks, because a day is under four pixels wide on a phone and a mark has to
# be something you can hit. The most a week stacks before the rest become "+N".
HORIZON_LEVELS = 4


def horizon(rows: Iterable[dict], today: date) -> dict[str, Any]:
    """What expires in the next 90 days, one column per week.

    Documents that have already lapsed are not on it: it looks ahead, and the
    overdue list is right beside it.
    """
    weeks = TIMELINE_FUTURE // 7 + 1
    columns: list[list[dict]] = [[] for _ in range(weeks)]
    for item in _documents(rows):
        if 0 <= item["days"] <= TIMELINE_FUTURE:
            columns[item["days"] // 7].append(item)

    marks, more = [], []
    for week, items in enumerate(columns):
        shown = items if len(items) <= HORIZON_LEVELS else items[:HORIZON_LEVELS - 1]
        marks += [{**item, "week": week, "level": level} for level, item in enumerate(shown)]
        if len(items) > len(shown):
            more.append({"week": week, "level": len(shown), "count": len(items) - len(shown),
                         "from_text": format_long_date(today + timedelta(days=week * 7))})

    labels = []
    for month in _month_starts(today, today + timedelta(days=TIMELINE_FUTURE)):
        week = (month - today).days // 7
        # The first column belongs to the word "Today", the last has no room.
        # On a phone "Today" reaches into the second as well.
        if 1 <= week < weeks - 1:
            labels.append({"week": week, "label": month.strftime("%b"), "tight": week == 1})
    return {
        "weeks": weeks,
        "levels": max([len(c) for c in columns if len(c) <= HORIZON_LEVELS]
                      + [HORIZON_LEVELS for _ in more] + [1]),
        "marks": marks, "more": more, "labels": labels,
        "total": sum(len(c) for c in columns),
    }


def _month_starts(first: date, last: date) -> list[date]:
    """The 1st of every month from `first` to `last`, both included."""
    out, at = [], first.replace(day=1)
    while at <= last:
        if at >= first:
            out.append(at)
        at = (at + timedelta(days=32)).replace(day=1)
    return out


# ── a vehicle as a card (the fleet, on a phone) ──────────────────────────


def fleet_card(row: dict) -> dict[str, Any]:
    """What a card shows: the documents to act on, then the next date after them."""
    dated = sorted((c for c in row["cells"] if c["date"]), key=lambda c: c["days"])
    return {
        "attention": [c for c in dated if c["status"] in ATTENTION],
        "next": next((c for c in dated if c["status"] == "ok"), None),
        "paused": sum(1 for c in dated if c["status"] == "snoozed"),
        "dated": bool(dated),
    }


# ── the timeline page ────────────────────────────────────────────────────


def timeline_position(days: int) -> float:
    """Where a document sits on the −60d…+90d rail, as a percentage.

    Anything outside the window is clamped to its edge so a long-overdue
    document still appears rather than being drawn off the rail.
    """
    span = TIMELINE_PAST + TIMELINE_FUTURE
    pct = (days + TIMELINE_PAST) / span * 100
    return max(0.0, min(100.0, pct))


TODAY_POSITION = TIMELINE_PAST / (TIMELINE_PAST + TIMELINE_FUTURE) * 100


# The narrowest the rail is ever drawn, in pixels; app.css holds it to that.
# Chips are placed as if it were that narrow, so on any wider screen they only
# get further apart.
RAIL_MIN = 520


def _chip_width(text: str) -> float:
    """A generous guess at a 12px chip's width, as a percentage of the rail."""
    return (len(text) * 7 + 22) / RAIL_MIN * 100


def _place(marks: list[dict]) -> int:
    """Give each mark a side and a lane so that no two overlap.

    A chip hangs to the right of its date, or to the left when it would run off
    the end. Returns how many lanes that took.
    """
    lanes: list[float] = []      # where each lane is next free
    for mark in marks:
        width = _chip_width(mark["text"])
        mark["flipped"] = mark["left"] + width > 100
        mark["start"] = mark["left"] - width if mark["flipped"] else mark["left"]
        mark["end"] = mark["start"] + width
    for mark in sorted(marks, key=lambda m: m["start"]):
        lane = next((n for n, free in enumerate(lanes) if free <= mark["start"]), len(lanes))
        if lane == len(lanes):
            lanes.append(0)
        lanes[lane] = mark["end"]
        mark["lane"] = lane
    return len(lanes)


def timeline_rows(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """Only vehicles with something inside the window, each with its marks."""
    out = []
    for row in rows:
        marks = []
        for cell in row["cells"]:
            days = cell["days"]
            if days is None:
                continue
            # Overdue documents are never dropped, however stale — those are
            # exactly the ones that must not vanish off the rail. They pin to
            # the left edge instead. Only far-future dates are filtered out.
            if days > TIMELINE_FUTURE:
                continue
            clamped = days < -TIMELINE_PAST
            # Off the scale, the year is the only clue to how long ago it was.
            when = cell["date_text"] if clamped else cell["date"].strftime("%d %b")
            marks.append({
                **cell,
                "left": round(timeline_position(days), 2),
                "clamped": clamped,
                # Grey alone would leave a pause to colour.
                "text": f"{cell['label']} {when}" + (" paused" if cell["status"] == "snoozed" else ""),
            })
        if marks:
            marks.sort(key=lambda m: m["days"])
            out.append({**row, "marks": marks, "lanes": _place(marks)})
    return out


def timeline_months(today: date) -> list[dict[str, Any]]:
    """Where each month begins on the rail."""
    out = []
    for month in _month_starts(today - timedelta(days=TIMELINE_PAST),
                               today + timedelta(days=TIMELINE_FUTURE)):
        left = round(timeline_position((month - today).days), 2)
        # January carries the year, since that is where it changes. A month
        # beginning at the very end has a line but no room for its name.
        name = month.strftime("%b %Y" if month.month == 1 else "%b")
        out.append({"left": left, "label": name if left <= 90 else ""})
    return out


def timeline_groups(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """The same documents as a list: what has lapsed, then month by month.

    A paused document past its date is not counted as overdue, here or on the
    dashboard."""
    def paused(item: dict) -> bool:
        return item["days"] < 0 and item["status"] == "snoozed"

    groups: list[dict[str, Any]] = []
    items = sorted(_documents(rows), key=lambda i: (i["days"] >= 0, paused(i)))
    for item in items:
        if item["days"] > TIMELINE_FUTURE:
            continue
        if item["days"] < 0:
            title = "Expired, reminders paused" if paused(item) else "Overdue"
        else:
            title = item["date"].strftime("%B %Y")
        if not groups or groups[-1]["title"] != title:
            groups.append({"title": title, "entries": []})
        groups[-1]["entries"].append(item)
    return groups


# ── the vehicle detail page ──────────────────────────────────────────────


# Everything on the vehicle row that is not one of the five expiry columns,
# in the order the detail page lists them.
DETAIL_FIELDS = (
    ("registration_number", "Registration"),
    ("nickname", "Nickname"),
    ("owner_name", "Owner"),
    ("manufacturer", "Manufacturer"),
    ("model", "Model"),
    ("vehicle_class", "Class"),
    ("fuel_type", "Fuel"),
    ("emission_norms", "Emission norms"),
    ("rto", "RTO"),
    ("state", "State"),
    ("registration_date", "Registered"),
    ("insurance_company", "Insurer"),
    ("insurance_policy_no", "Policy no."),
    ("permit_type", "Permit type"),
    ("permit_no", "Permit no."),
    ("status", "Status"),
)


def detail_fields(vehicle: dict) -> list[dict[str, str]]:
    """The non-expiry columns, formatted, with empties shown as such."""
    out = []
    for key, label in DETAIL_FIELDS:
        value = vehicle.get(key)
        if isinstance(value, date):
            text = format_long_date(value)
        elif value in (None, ""):
            text = "—"
        else:
            text = str(value)
        out.append({"key": key, "label": label, "value": text, "empty": text == "—"})
    return out


# Which columns sit together on the vehicle page.
DETAIL_GROUPS = (
    ("Vehicle", ("nickname", "manufacturer", "model", "vehicle_class", "fuel_type",
                 "emission_norms")),
    ("Registration", ("registration_number", "owner_name", "registration_date", "rto",
                      "state", "status")),
    ("Insurance", ("insurance_company", "insurance_policy_no")),
    ("Permit", ("permit_type", "permit_no")),
)


def detail_groups(vehicle: dict, archived: bool) -> list[dict[str, Any]]:
    """The same fields, grouped, with the empty ones set apart."""
    fields = {f["key"]: f for f in detail_fields(vehicle)}
    fields["status"] = {**fields["status"], "empty": False,
                        "value": "Archived" if archived else "Active"}
    return [{
        "title": title,
        "filled": [fields[k] for k in keys if not fields[k]["empty"]],
        "missing": [fields[k] for k in keys if fields[k]["empty"]],
    } for title, keys in DETAIL_GROUPS]


def _count(days: int) -> str:
    return f"{days} day{'' if days == 1 else 's'}"


def offset_words(offset: int) -> str:
    if offset == 0:
        return "On the expiry day"
    return f"{_count(abs(offset))} {'before' if offset < 0 else 'after'}"


STEP_TEXT = {"sent": "Sent", "missed": "Missed", "next": "Next",
             "upcoming": "Upcoming", "off": "Off"}


def ladder(cell: dict, fired: set[int], reminders_on: bool = True) -> list[dict[str, Any]]:
    """The nine cron offsets for one document, and what became of each.

    `fired` is the set of trigger_offsets already logged against this
    document's *current* expiry date. An offset that passed without a log row
    was missed, unless the sweep is still inside its catch-up window.
    """
    steps, days = [], cell["days"]
    can_send = [] if days is None or not reminders_on else [
        o for o in REMINDER_OFFSETS
        if o not in fired and o + days >= -REMINDER_CATCH_UP_DAYS]
    for offset in REMINDER_OFFSETS:
        if offset in fired:
            state = "sent"
        elif offset in can_send:
            state = "next" if offset == can_send[0] else "upcoming"
        else:
            ahead = days is not None and offset + days >= -REMINDER_CATCH_UP_DAYS
            state = "off" if ahead else "missed"
        sign = "−" if offset < 0 else "+"
        steps.append({
            "offset": offset,
            "label": f"{sign}{abs(offset)}d",
            "fired": offset in fired,
            "date_text": format_date(offset_date(cell["date"], offset)) if cell["date"] else "",
            "long_date_text": (
                format_long_date(offset_date(cell["date"], offset)) if cell["date"] else ""),
            "when": offset_words(offset),
            "state": state,
            "state_text": STEP_TEXT[state],
            "is_next": state == "next",
            "due": days is not None and offset + days <= 0,
        })
    return steps


def _status_text(cell: dict) -> str:
    """A document's standing in words: `11 days overdue`, `Clear`."""
    days = cell["days"]
    if cell["status"] == "na":
        return "No date"
    if cell["status"] == "snoozed":
        return "Paused"
    if days < 0:
        return f"{_count(-days)} overdue"
    if cell["status"] == "ok":
        return "Clear"
    return f"{_count(days)} left" if days else "Expires today"


def _reminder_text(cell: dict, steps: list[dict], archived: bool) -> str:
    """The ladder in a sentence, so nobody has to decode it."""
    sent = sum(1 for s in steps if s["state"] == "sent")
    missed = sum(1 for s in steps if s["state"] == "missed")
    text = f"{sent} of {len(steps)} reminders sent{f', {missed} missed' if missed else ''}."
    if archived:
        return f"{text} Off while the vehicle is archived."
    if cell["status"] == "snoozed":
        until = format_long_date(cell["snoozed_until"]) or "someone resumes them"
        reason = f" Reason: {cell['snooze_reason']}" if cell["snooze_reason"] else ""
        return f"{text} Paused until {until}.{reason}"
    upcoming = next((s for s in steps if s["is_next"]), None)
    if not upcoming:
        return f"{text} There are no more to send."
    if upcoming["due"]:
        return f"{text} The next is due today."
    return f"{text} Next on {upcoming['long_date_text']}."


def _urgency(cell: dict) -> tuple[int, int]:
    """Nearest expiry first, then what was paused, then what has no date."""
    rank = {"snoozed": 1, "na": 2}.get(cell["status"], 0)
    return rank, cell["days"] or 0


def index_fired(log_rows: Iterable[dict]) -> dict[tuple[str, date], set[int]]:
    """reminder_log rows → {(field, expiry_date): {offsets fired}}."""
    out: dict[tuple[str, date], set[int]] = {}
    for row in log_rows:
        key = (row["expiry_field"], row["expiry_date"])
        out.setdefault(key, set()).add(int(row["trigger_offset"]))
    return out


def build_detail(
    vehicle: dict,
    today: date,
    snooze_rows: Iterable[dict] = (),
    log_rows: Iterable[dict] = (),
    soon_days: int = SOON_DAYS,
) -> dict[str, Any]:
    """One vehicle: every column, plus each document's reminder ladder."""
    snoozes = index_snoozes(snooze_rows)
    fired = index_fired(log_rows)
    row = build_row(vehicle, today, snoozes, {}, soon_days)

    documents = []
    for cell in row["cells"]:
        already = fired.get((cell["field"], cell["date"]), set()) if cell["date"] else set()
        steps = ladder(cell, already,
                       reminders_on=not row["archived"] and cell["status"] != "snoozed")
        documents.append({
            **cell,
            "reminders_sent": len(already),
            **next_reminder(cell["date"], cell["days"], already),
            "ladder": steps,
            "status_text": _status_text(cell),
            "reminder_text": _reminder_text(cell, steps, row["archived"]),
        })
    documents.sort(key=_urgency)

    return {
        **row,
        "groups": detail_groups(vehicle, row["archived"]),
        "documents": documents,
    }


# ── accounts (admin page) ────────────────────────────────────────────────


def build_users(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """web_users rows, formatted for the admin table."""
    out = []
    for row in rows:
        approved = row["approved_at"] is not None
        out.append({
            "subject": row["subject"],
            "email": row["email"],
            "name": row["name"] or row["email"],
            "role": row["role"],
            "approved": approved,
            "state": "Approved" if approved else "Awaiting approval",
            "approved_text": format_long_date(row["approved_at"].date()) if approved else "",
            "created_text": format_long_date(row["created_at"].date()),
            "last_seen_text": format_long_date(row["last_seen_at"].date()),
        })
    return out


# ── creating and editing a vehicle ───────────────────────────────────────


# Free-text columns the add/edit form writes. Kept apart from DOCUMENTS so a
# form field can never be routed into an expiry column, or the reverse.
DETAIL_INPUTS = (
    ("nickname", "Nickname"),
    ("owner_name", "Owner"),
    ("manufacturer", "Manufacturer"),
    ("model", "Model"),
    ("vehicle_class", "Class"),
    ("fuel_type", "Fuel type"),
    ("emission_norms", "Emission norms"),
    ("rto", "RTO"),
    ("state", "State"),
    ("insurance_company", "Insurer"),
    ("insurance_policy_no", "Policy number"),
    ("permit_type", "Permit type"),
    ("permit_no", "Permit number"),
)
DETAIL_INPUT_FIELDS = tuple(f for f, _ in DETAIL_INPUTS)

# Suggestions only — the columns are free text, and a vehicle whose class or
# fuel is not on these lists still saves.
VEHICLE_CLASSES = ("LMV", "LGV", "MCWG", "HGV", "HPV", "Trailer", "Other")
FUEL_TYPES = ("Petrol", "Diesel", "CNG", "LPG", "Electric", "Hybrid", "Other")

REGISTRATION_MAX = 20


def normalise_registration(raw: str) -> str:
    """`kl 04-as 1371` → `KL04AS1371`.

    Indian registration marks get written with spaces and hyphens in every
    combination; the database holds one canonical form so the bot, the cron
    sweep and the web app all agree on what a vehicle is called.
    """
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())


def parse_optional_date(raw: str) -> tuple[Optional[date], bool]:
    """`(value, ok)`. An empty string is a legitimate 'no date'.

    Years far out are refused: they are typos, and at the end of the calendar
    the reminder dates cannot be worked out."""
    raw = (raw or "").strip()
    if not raw:
        return None, True
    try:
        value = date.fromisoformat(raw)
    except ValueError:
        return None, False
    return (value, True) if 1900 <= value.year <= 2100 else (None, False)


def validate_vehicle(form: dict, existing_registration: Optional[str] = None) -> dict:
    """Check an add/edit submission and return cleaned values plus errors.

    Pure: it never touches the database, so uniqueness is not decided here —
    the route asks the database and adds that error itself. `errors` is keyed
    by field name so the template can mark the offending input.
    """
    errors: dict[str, str] = {}
    values: dict[str, Any] = {}

    registration = normalise_registration(form.get("registration_number", ""))
    if not registration:
        errors["registration_number"] = "A registration number is required."
    elif len(registration) > REGISTRATION_MAX:
        errors["registration_number"] = (
            f"That registration is longer than {REGISTRATION_MAX} characters."
        )
    elif not any(c.isdigit() for c in registration):
        errors["registration_number"] = "A registration number needs at least one digit."
    values["registration_number"] = registration

    for field, label in DETAIL_INPUTS:
        text = (form.get(field) or "").strip()
        if len(text) > 120:
            errors[field] = f"{label} is too long (120 characters max)."
        values[field] = text or None

    for field, label in (("registration_date", "Registration date"),) + tuple(
        (f, long) for f, _, long in DOCUMENTS
    ):
        parsed, ok = parse_optional_date(form.get(field, ""))
        if not ok:
            errors[field] = f"{label} is not a valid date."
        values[field] = parsed

    # An expiry that predates the vehicle's own registration is a typo, not a
    # lapsed document — flag it rather than silently tracking nonsense.
    registered = values.get("registration_date")
    if registered:
        for field, _, long in DOCUMENTS:
            expiry = values.get(field)
            if expiry and expiry < registered:
                errors[field] = f"{long} expires before the vehicle was registered."

    values["_existing"] = existing_registration
    return {"values": values, "errors": errors, "ok": not errors}


def form_from_vehicle(vehicle: dict) -> dict[str, str]:
    """A vehicle row as form values, for prefilling the edit form."""
    out = {"registration_number": vehicle.get("registration_number") or ""}
    for field, _ in DETAIL_INPUTS:
        out[field] = vehicle.get(field) or ""
    for field in ("registration_date",) + tuple(f for f, _, _ in DOCUMENTS):
        value = vehicle.get(field)
        out[field] = value.isoformat() if isinstance(value, date) else ""
    return out


def blank_form() -> dict[str, str]:
    keys = (
        ("registration_number",)
        + DETAIL_INPUT_FIELDS
        + ("registration_date",)
        + tuple(f for f, _, _ in DOCUMENTS)
    )
    return {k: "" for k in keys}


# ── is the sweep still running? ──────────────────────────────────────────


# The sweep is daily, and GitHub can start it hours late. Two days is one
# whole missed run.
SWEEP_STALE_AFTER = timedelta(days=2)


def sweep_health(
    run: Optional[dict], now: datetime, last_sent: Optional[datetime] = None,
) -> dict[str, Any]:
    """Whether reminders are going out, judged by the newest recorded run.

    `last_sent` is the newest reminder in reminder_log. Only a sweep sends one,
    so a reminder newer than the newest run means the run history is what has
    fallen behind, and the reminder is the better evidence.

    `state` is ok, stale, failed or unknown. Unknown covers both "never
    recorded" and "could not read", and is not a fault: a new installation has
    no history, and the history table is optional.
    """
    started = (run or {}).get("started_at")
    if not started:
        return {"state": "unknown"}

    if last_sent is not None:
        sent = last_sent.astimezone()       # a time without a zone is server time
        # A sweep that failed part way also sent some, moments after it began.
        # That is no proof of recovery; one from a later day is.
        recovered = sent.date() > started.astimezone().date()
        if sent > started and (recovered or run.get("status") != "error"):
            started, run = sent, {"status": "ok"}

    # Staleness first: if it failed and then stopped, stopping is the news.
    state = "ok"
    if now - started > SWEEP_STALE_AFTER:
        state = "stale"
    elif run.get("status") == "error":
        state = "failed"

    # The sweep stores only an exception class here. Anything that does not
    # look like one could hold personal data, so it is not shown.
    error = run.get("error_text") or ""
    # Both in server time, so the date and "days ago" agree with each other.
    ran_on, today = started.astimezone().date(), now.astimezone().date()
    return {
        "state": state,
        "when": format_long_date(ran_on),
        "days": (today - ran_on).days,
        "error": error if error.isidentifier() else "",
    }


def last_reminder_line(sweep: Optional[dict]) -> str:
    """`Reminders last went out on 30 Aug 2026 at 07:00 (2 sent).`, or ''.

    About reminders, not sweeps: a sweep with nothing due sends nothing, and
    leaves no trace here.
    """
    sent_at = (sweep or {}).get("last_sent")
    if not isinstance(sent_at, datetime):
        return ""
    # Server time, like the notice, so the two never name different days.
    stamp = sent_at.astimezone().strftime("%d %b %Y at %H:%M")
    return f"Reminders last went out on {stamp} ({int(sweep.get('sent') or 0)} sent)."


# ── digest recipients ────────────────────────────────────────────────────


# Deliberately permissive: the job is to catch a typo, not to adjudicate
# RFC 5322. Anything that survives this still has to be deliverable.
_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;.]+(\.[^@\s,;.]+)+$")

EMAIL_MAX = 254


def normalise_email(raw: str) -> str:
    """Lowercased and trimmed — one mailbox, one row, one copy of the digest."""
    return (raw or "").strip().lower()


def validate_recipient(form: dict) -> dict:
    """Check an add-recipient submission. Pure: uniqueness is the database's
    job, and the route adds that error itself."""
    errors: dict[str, str] = {}
    email = normalise_email(form.get("email", ""))
    name = (form.get("name") or "").strip()

    if not email:
        errors["email"] = "An email address is required."
    elif len(email) > EMAIL_MAX:
        errors["email"] = "That address is too long."
    elif not _EMAIL_RE.match(email):
        errors["email"] = f"{email!r} does not look like an email address."

    if len(name) > 120:
        errors["name"] = "That name is too long (120 characters max)."

    return {"values": {"email": email, "name": name or None},
            "errors": errors, "ok": not errors}


def build_recipients(rows: Iterable[dict]) -> list[dict[str, Any]]:
    """notification_recipients rows, formatted for the admin table."""
    out = []
    for row in rows:
        out.append({
            "id": row["id"],
            "email": row["email"],
            "name": row["name"] or "",
            "active": bool(row["active"]),
            "added_text": format_long_date(row["created_at"].date()),
            "added_by": row["created_by"] or "",
        })
    return out
