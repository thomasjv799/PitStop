"""PitStop for AI assistants: the MCP endpoint at /mcp and its tools.

Who is asking comes from the access token (web/oauth.py), never from the
model. A connection without permission to change things gets a server without
the changing tools, so they are neither listed nor callable. There are no
tools to delete or archive a vehicle, or to touch accounts, on purpose.

The writes are the ones the web pages make, through the same functions.
"""

import asyncio
import functools
import inspect
import logging
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional
from weakref import WeakKeyDictionary

import anyio
import psycopg2
from pydantic import Field
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from db import client as db
from db import connections
from utils import redact
from utils.env import env_int
from web import costs, oauth, service
from web.config import DOCUMENT_FIELDS, settings
from web.pages import load_fleet, today

logger = logging.getLogger(__name__)

# What a request's `scope` carries once it has been let in.
_WHO = "pitstop.connection"

_BODY_MAX = 64 * 1024

# An assistant may call many tools at once. Each holds at most one database
# connection, and one is left for the pages.
_AT_ONCE = max(1, env_int("DB_POOL_MAX", 8) - 1)
_QUEUE_MAX = 50
_building = threading.Lock()
_limiters: "WeakKeyDictionary[Any, anyio.CapacityLimiter]" = WeakKeyDictionary()

INSTRUCTIONS = (
    "PitStop tracks when the documents of a small fleet of vehicles in India expire: insurance, "
    "pollution (PUCC), fitness/RC, MV tax and permit. Dates are YYYY-MM-DD in Indian time and "
    "money is in rupees. Vehicles are named by registration, such as XX00AB2002. Before changing "
    "anything, say which vehicle and document and what the new value will be."
)

# Plain words for the model, and the columns behind them.
_FIELDS = dict(zip(("insurance", "pollution", "fitness", "mv_tax", "permit"), DOCUMENT_FIELDS))
_NAMES = {field: name for name, field in _FIELDS.items()}
Document = Literal["insurance", "pollution", "fitness", "mv_tax", "permit"]

_STATUS = {"na": "not_recorded", "soon": "due_soon", "ok": "clear", "snoozed": "reminders_paused"}


# ── what the tools return ────────────────────────────────────────────────


def _document(cell: dict) -> dict[str, Any]:
    out = {
        "document": _NAMES[cell["field"]],
        "expires_on": cell["date"],
        "days_left": cell["days"],
        "status": _STATUS.get(cell["status"], cell["status"]),
    }
    if cell["snooze"]:
        out["reminders_paused_until"] = cell["snoozed_until"] or "indefinitely"
        out["pause_reason"] = cell["snooze_reason"]
    return out


def _vehicle(row: dict) -> dict[str, Any]:
    return {
        "registration": row["registration_number"], "name": row["nickname"],
        "owner": row["owner_name"], "archived": row["archived"],
        "documents": [_document(c) for c in row["cells"]],
    }


def _cost(row: dict) -> dict[str, Any]:
    return {
        "registration": row["registration_number"], "document": _NAMES.get(row["expiry_field"]),
        "amount": row["amount"], "paid_on": row["paid_on"], "note": row["note"] or "",
    }


def _plain(value: Any) -> Any:
    """Database values as JSON types."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    return value.isoformat() if isinstance(value, (date, datetime)) else value


# ── the tools ────────────────────────────────────────────────────────────


class Refused(Exception):
    """Something the model should hear about, in words meant for it."""


def _find(registration: str, include_archived: bool = True) -> dict:
    vehicle = db.get_vehicle(service.normalise_registration(registration))
    if not vehicle:
        raise Refused("There is no vehicle with that registration. list_vehicles shows them all.")
    if service.is_archived(vehicle) and not include_archived:
        raise Refused("That vehicle is archived. It has to be restored in PitStop first.")
    return vehicle


def _amount(rupees: float) -> Decimal:
    amount, problem = costs.parse_amount(format(Decimal(str(rupees)), "f"))
    if amount is None:
        raise Refused(problem or "Enter an amount.")
    return amount


def _date(raw: str) -> date:
    value, _ = service.parse_optional_date(raw)
    if value is None:
        raise Refused("That is not a usable date. Write it as YYYY-MM-DD.")
    return value


Registration = Annotated[
    str, Field(description="Registration mark, such as XX00AB2002. Spaces do not matter.")]
Rupees = Annotated[float, Field(description="Amount in rupees, with at most two decimal places")]


def whats_due(_who) -> dict[str, Any]:
    """What needs attention: every document that is overdue or due soon, most urgent first, and
    the next one to expire after today. Documents whose reminders were paused on purpose are
    listed apart, whatever their date."""
    rows = load_fleet(today())
    due = service.queue_items(rows)
    upcoming = service.next_due(rows)

    def line(item):
        return {"registration": item["registration_number"], "name": item["nickname"],
                **_document(item)}

    return {"today": today(), "vehicles": len(rows),
            "needs_attention": [line(i) for i in due if i["status"] != "snoozed"],
            "reminders_paused": [line(i) for i in due if i["status"] == "snoozed"],
            "next_expiry": line(upcoming) if upcoming else None}


def list_vehicles(
    _who, include_archived: Annotated[bool, Field(description="Also list archived vehicles")] = False,
) -> dict[str, Any]:
    """Every vehicle with the expiry date and status of each document, nearest expiry first."""
    return {"today": today(),
            "vehicles": [_vehicle(r) for r in load_fleet(today(), include_archived)]}


def get_vehicle(_who, registration: Registration) -> dict[str, Any]:
    """Everything recorded about one vehicle: make, model, insurer, policy and permit numbers,
    and for each document the reminders already sent and the next one."""
    vehicle = _find(registration)
    detail = service.build_detail(
        vehicle, today(), db.get_active_snoozes(), db.get_reminder_offsets(vehicle["id"]))
    facts = {f["key"]: vehicle[f["key"]] for f in service.detail_fields(vehicle) if not f["empty"]}
    facts.pop("status", None)
    return {**facts, "archived": detail["archived"], "documents": [
        {**_document(d), "reminders": d["reminder_text"]} for d in detail["documents"]]}


def list_costs(
    _who,
    year: Annotated[
        Optional[int], Field(description="Calendar year of payment. Leave out for every year.")] = None,
    registration: Annotated[Optional[str], Field(description="Only this vehicle")] = None,
) -> dict[str, Any]:
    """What renewals have cost, newest first (up to 200), with the total of all that match."""
    mark = _find(registration)["registration_number"] if registration else None
    rows = [r for r in db.list_vehicle_costs()
            if (year is None or r["paid_on"].year == year)
            and (mark is None or r["registration_number"] == mark)]
    return {"total": sum((r["amount"] for r in rows), Decimal(0)), "count": len(rows),
            "costs": [_cost(r) for r in rows[:200]]}


def renew_document(
    who, registration: Registration, document: Document,
    new_expiry_date: Annotated[str, Field(description="YYYY-MM-DD")],
    cost: Annotated[
        Optional[float], Field(description="What it cost in rupees, recorded as paid today")] = None,
) -> dict[str, Any]:
    """Set a document's new expiry date after it was renewed. Replaces the date that was there;
    the answer includes the old one. Reminders start over for the new date, unless they are
    paused: a pause stays until resume_reminders."""
    vehicle, field = _find(registration, include_archived=False), _FIELDS[document]
    # Checked first, so a mistake in either changes nothing.
    new, amount = _date(new_expiry_date), None if cost is None else _amount(cost)
    mark = vehicle["registration_number"]
    pause = service.index_snoozes(db.get_active_snoozes()).get((vehicle["id"], field))
    if not db.update_vehicle_field(mark, field, new.isoformat()):
        raise Refused("That vehicle is no longer there.")
    logger.info("%s renewed %s.%s to %s", who, redact.reg(mark), field, new)
    not_saved = costs.record_renewal(mark, field, amount, who) if amount is not None else ""
    return {"registration": mark, "document": document, "previous_expiry": vehicle[field],
            "expires_on": new, "cost_saved": amount is not None and not not_saved,
            **({"warning": not_saved} if not_saved else {}),
            **({"reminders_paused_until": pause["snoozed_until"] or "indefinitely"}
               if pause else {})}


def pause_reminders(
    who, registration: Registration, document: Document,
    days: Annotated[
        Optional[int], Field(description="How many days, 1 to 3650. Leave out for indefinitely.")] = None,
    reason: Annotated[str, Field(description="Why, in a few words")] = "",
) -> dict[str, Any]:
    """Stop reminding about one document for a while. Its expiry date does not change."""
    vehicle = _find(registration, include_archived=False)
    if days is not None and not 1 <= days <= 3650:
        raise Refused("Pause for between 1 and 3650 days, or leave days out.")
    reason = reason.strip()
    if len(reason) > costs.NOTE_MAX or "\x00" in reason:
        raise Refused(f"Keep the reason under {costs.NOTE_MAX} characters.")
    until = today() + timedelta(days=days) if days else None
    db.snooze_reminder(vehicle["id"], _FIELDS[document], until, reason, who)
    logger.info("%s snoozed %s.%s", who, vehicle["id"], _FIELDS[document])
    return {"registration": vehicle["registration_number"], "document": document,
            "reminders_paused_until": until or "indefinitely"}


def resume_reminders(who, registration: Registration, document: Document) -> dict[str, Any]:
    """Start reminding about a paused document again."""
    vehicle = _find(registration)
    if not db.unsnooze_reminder(vehicle["id"], _FIELDS[document]):
        raise Refused("Reminders for that document were not paused.")
    logger.info("%s unsnoozed %s.%s", who, vehicle["id"], _FIELDS[document])
    return {"registration": vehicle["registration_number"], "document": document,
            "reminders": "on"}


def add_cost(
    who, registration: Registration, document: Document, amount: Rupees,
    paid_on: Annotated[str, Field(description="YYYY-MM-DD, not in the future")],
    note: Annotated[str, Field(description="Optional")] = "",
) -> dict[str, Any]:
    """Record what was paid for a document without changing its expiry date. Calling it twice
    records it twice."""
    vehicle = _find(registration)
    checked = costs.validate_cost(
        {"vehicle_id": vehicle["id"], "field": _FIELDS[document], "note": note,
         "paid_on": paid_on, "amount": str(_amount(amount))}, [vehicle["id"]], today())
    if checked["errors"]:
        raise Refused(" ".join(checked["errors"].values()))
    v = checked["values"]
    cost_id = db.add_vehicle_cost(
        v["vehicle_id"], v["field"], v["amount"], v["paid_on"], v["note"], who)
    logger.info("%s added cost %s", who, cost_id)
    return {"registration": vehicle["registration_number"], "document": document,
            "amount": v["amount"], "paid_on": v["paid_on"]}


READING = (whats_due, list_vehicles, get_vehicle, list_costs)
# With whether each can overwrite something, and whether repeating it is harmless.
CHANGING = ((renew_document, True, False), (pause_reminders, True, True),
            (resume_reminders, False, True), (add_cost, False, False))


# ── the server ───────────────────────────────────────────────────────────


def _run(fn, who: str, arguments: dict[str, Any]) -> Any:
    from mcp.server.mcpserver.exceptions import ToolError

    try:
        return _plain(fn(who, **arguments))
    except Refused as exc:
        raise ToolError(str(exc)) from None
    except db.CostsTableMissing:
        raise ToolError("Costs are not set up in PitStop yet.") from None
    except Exception as exc:
        # The type only, to the log and nobody else: messages can hold the
        # database address or somebody's row.
        logger.error("tool %s failed (%s)", fn.__name__, type(exc).__name__)
        raise ToolError("PitStop could not do that just now. Nothing more is known; check "
                        "whether it happened before trying again.") from None


def _limiter() -> anyio.CapacityLimiter:
    """Where calls wait for their turn: on the event loop, not in a thread,
    because every page needs those. One per loop, as it has to be."""
    loop = asyncio.get_running_loop()
    if loop not in _limiters:
        _limiters[loop] = anyio.CapacityLimiter(_AT_ONCE)
    return _limiters[loop]


def _server(can_write: bool):
    with _building:
        return _build(can_write)


@functools.lru_cache(maxsize=2)
def _build(can_write: bool):
    """On first use. The library is slow to load, and most requests to this
    app are for pages."""
    from mcp.server.mcpserver import Context, MCPServer
    from mcp_types import ToolAnnotations

    server = MCPServer("pitstop", title="PitStop", instructions=INSTRUCTIONS,
                       log_level=None, subscriptions=False)

    def register(fn, annotations):
        async def run(ctx, **arguments):
            who = ctx.request_context.request.scope[_WHO]
            return await anyio.to_thread.run_sync(
                functools.partial(_run, fn, who, arguments), limiter=_limiter())

        # The library reads the signature: `who` becomes the request context,
        # so it is not something a model can fill in.
        _, *rest = inspect.signature(fn).parameters.values()
        run.__signature__ = inspect.Signature(
            [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context),
             *rest], return_annotation=dict[str, Any])
        run.__annotations__ = {**{p.name: p.annotation for p in rest},
                               "ctx": Context, "return": dict[str, Any]}
        run.__name__, run.__doc__ = fn.__name__, inspect.getdoc(fn)
        server.tool(annotations=annotations)(run)

    for fn in READING:
        register(fn, ToolAnnotations(read_only_hint=True, open_world_hint=False))
    for fn, overwrites, repeatable in CHANGING if can_write else ():
        register(fn, ToolAnnotations(read_only_hint=False, destructive_hint=overwrites,
                                     idempotent_hint=repeatable, open_world_hint=False))
    return server


async def _serve(connection: dict[str, Any], scope, receive, send) -> None:
    server = _server(connection["can_write"])
    from mcp.server.transport_security import TransportSecuritySettings

    # One app per request, with no session to remember, so any instance can
    # answer any request. A serverless host may never run a start-up hook.
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=_BODY_MAX,
        # Origin is checked below. Which hosts reach us is the proxy's business.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with app.router.lifespan_context(app):
        await app({**scope, _WHO: f"mcp:{connection['subject']}"}, receive, send)


class _Endpoint:
    """Lets a request in, then hands it to the server for what it may do."""

    async def __call__(self, scope, receive, send):
        request, headers = Request(scope), Headers(scope=scope)
        if not oauth.enabled():
            await JSONResponse({"detail": "Not Found"}, 404)(scope, receive, send)
            return

        # A browser names the page that is asking. Assistants do not call from
        # pages, so only our own and Claude's are let through.
        allowed = {oauth.origin(request), "https://claude.ai", "https://claude.com"}
        if any(o not in allowed for o in headers.getlist("origin")):
            await JSONResponse({"error": "origin not allowed"}, 403)(scope, receive, send)
            return

        kind, _, token = headers.get("authorization", "").partition(" ")
        token = token.strip()
        connection, busy = None, JSONResponse(
            {"error": "temporarily unavailable"}, 503, {"Retry-After": "30"})
        if _limiter().statistics().tasks_waiting >= _QUEUE_MAX:
            await busy(scope, receive, send)
            return
        try:
            if kind.lower() == "bearer" and token.startswith("pitstop_access_"):
                connection = await anyio.to_thread.run_sync(
                    connections.authenticate, token, settings.auth_mode, limiter=_limiter())
        except (db.DatabaseUnavailable, psycopg2.Error, connections.TablesMissing) as exc:
            logger.error("mcp request failed (%s)", type(exc).__name__)
            await busy(scope, receive, send)
            return
        if connection:
            await _serve(connection, scope, receive, send)
            return

        base = oauth.origin(request)
        challenge = (f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp", '
                     f'scope="{oauth.SCOPES}"')
        if token:
            challenge += ', error="invalid_token"'
        await JSONResponse({"error": "sign in to PitStop to use this"}, 401, {
            "WWW-Authenticate": challenge, "Cache-Control": "no-store"})(scope, receive, send)


# A plain route and not a decorated one: the MCP library answers for itself.
route = Route("/mcp", endpoint=_Endpoint())
