"""Letting an AI assistant act for somebody: OAuth 2.1 for /mcp.

PitStop is its own authorization server. Who somebody is still comes from the
ordinary sign-in and approval gate (web/auth.py); this adds the question "may
this assistant see your fleet?" and the tokens that follow from a yes.
Written against the MCP authorization spec of 2026-07-28 (docs/mcp.md).

A client's id is the https address of a document describing it. The spec has
the server fetch that document. We accept two clients and keep their details
here instead, so nobody can make this server fetch an address of their
choosing, and nobody else's app can put up our consent page.
"""

import base64
import hashlib
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID

import psycopg2
from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from db import client as db
from db import connections
from web import auth, service
from web.config import settings
from web.pages import INDIA, origin, page, templates
from web.pages import back as go_back

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

READ, WRITE = "fleet:read", "fleet:write"
SCOPES = f"{READ} {WRITE}"

# Where the hosted Claude apps are sent back to. Anthropic says the second
# address may replace the first.
_CLAUDE = re.compile(r"https://claude\.(ai|com)/api/mcp/auth_callback")
# Claude Code listens on this computer, on whatever port is free (RFC 8252).
_LOOPBACK = re.compile(r"http://(localhost|127\.0\.0\.1)(:[0-9]{1,5})?/callback")

CLIENTS = {
    "https://claude.ai/oauth/mcp-oauth-client-metadata": ("Claude", _CLAUDE),
    "https://claude.ai/oauth/claude-code-client-metadata": ("Claude Code", _LOOPBACK),
}

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_PARAMS = ("response_type", "client_id", "redirect_uri", "code_challenge",
           "code_challenge_method", "state", "scope", "resource")

# In the session while somebody signs in half way through connecting.
FLOW_KEY = "connecting"
_FLOW_LIFE = 15 * 60
# The session is a cookie, and a browser drops one over 4 KB.
_FLOW_MAX = 1500
_CONSENT_LIFE = 10 * 60
_BODY_MAX = 8 * 1024

_DOWN = (db.DatabaseUnavailable, psycopg2.Error)


def enabled() -> bool:
    """Not in dev mode, where whoever asks is an administrator."""
    return settings.is_oidc or settings.mock_sso_active


def resource(request: Request) -> str:
    return f"{origin(request)}/mcp"


def client_name(client_id: str) -> str:
    return CLIENTS.get(client_id, ("Unknown app", None))[0]


# ── discovery ────────────────────────────────────────────────────────────


def _not_here() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status.HTTP_404_NOT_FOUND)


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def resource_metadata(request: Request):
    if not enabled():
        return _not_here()
    return {
        "resource": resource(request),
        "resource_name": "PitStop",
        "authorization_servers": [origin(request)],
        "scopes_supported": [READ, WRITE],
        "bearer_methods_supported": ["header"],
    }


@router.get("/.well-known/oauth-authorization-server")
def server_metadata(request: Request):
    if not enabled():
        return _not_here()
    base = origin(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": [READ, WRITE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


# ── asking ───────────────────────────────────────────────────────────────


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="pitstop.mcp.consent")


def _screen(request: Request, status_code: int = 200, **context) -> HTMLResponse:
    response = templates.TemplateResponse(
        request, "connect.html", {"problem": "", **context}, status_code=status_code)
    # A page with an Allow button must not be put inside somebody else's.
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _stop(request: Request, problem: str, status_code: int = 400) -> HTMLResponse:
    """For when sending the browser back would be unsafe, or no use."""
    return _screen(request, status_code, problem=problem)


def _return(request: Request, asked: dict[str, str], **answer) -> RedirectResponse:
    """Back to the assistant. `iss` lets it check who is answering."""
    answer["iss"] = origin(request)
    if asked.get("state"):
        answer["state"] = asked["state"]
    # Every address in CLIENTS is without a query of its own.
    return RedirectResponse(
        f"{asked['redirect_uri']}?{urlencode(answer)}", status.HTTP_303_SEE_OTHER,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _problem(request: Request, asked: dict[str, str]) -> Optional[dict[str, str]]:
    """What is wrong with a request whose client and address are fine."""
    if asked.get("response_type") != "code":
        return {"error": "unsupported_response_type"}
    if asked.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(
            asked.get("code_challenge", "")):
        return {"error": "invalid_request", "error_description": "PKCE with S256 is required"}
    if asked.get("resource", resource(request)) != resource(request):
        return {"error": "invalid_target"}
    return None


def _wants_write(asked: dict[str, str]) -> bool:
    """Naming no scope asks for everything there is."""
    return not asked.get("scope") or WRITE in asked["scope"].split()


def _destination(redirect_uri: str) -> tuple[str, bool]:
    """Where the answer goes, in words, and whether that is this computer."""
    parts = urlsplit(redirect_uri)
    return parts.netloc, bool(_LOOPBACK.fullmatch(redirect_uri))


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize(request: Request):
    if not enabled():
        return _not_here()
    query = request.query_params
    asked = {k: query[k] for k in _PARAMS if k in query}

    # Until both of these check out, nothing is sent anywhere.
    known = CLIENTS.get(asked.get("client_id", ""))
    if not known:
        return _stop(request, "PitStop only connects to Claude and Claude Code. "
                              "The app that sent you here is not one of them.")
    if (any(len(query.getlist(k)) > 1 for k in _PARAMS)
            or not known[1].fullmatch(asked.get("redirect_uri", ""))):
        return _stop(request, "This request did not come from Claude in a form PitStop "
                              "recognises, so it was stopped.")
    problem = _problem(request, asked)
    if problem:
        return _return(request, asked, **problem)

    if not auth.current_user(request):
        if len(urlencode(asked)) <= _FLOW_MAX:
            request.session[FLOW_KEY] = {"asked": asked, "at": int(time.time())}
            notice = f"Sign in to connect {known[0]}."
        else:
            request.session.pop(FLOW_KEY, None)     # an earlier one, for another app
            notice = f"Sign in, then go back to {known[0]} and connect again."
        return go_back("/login", notice=notice)
    user = auth.require_approved(request)

    host, local = _destination(asked["redirect_uri"])
    return _screen(
        request, client=known[0], host=host, local=local, user=user,
        offer_write=_wants_write(asked),
        # Ties the answer to this question and this person, so a form on
        # another site cannot say yes for them.
        ticket=_serializer().dumps({"asked": asked, "sub": user["sub"],
                                    "mode": settings.auth_mode}),
    )


def resume(session: dict[str, Any]) -> Optional[str]:
    """Where to go after signing in, if that interrupted a connection. Goes
    through authorize() again, so nothing remembered here is trusted."""
    flow = session.get(FLOW_KEY)
    if not enabled() or not isinstance(flow, dict) or time.time() - flow["at"] > _FLOW_LIFE:
        return None
    return f"/oauth/authorize?{urlencode(flow['asked'])}"


@router.post("/oauth/authorize", response_class=HTMLResponse)
def decide(
    request: Request, ticket: str = Form(""), decision: str = Form(""),
    changes: str = Form(""), user: dict = Depends(auth.require_approved),
):
    if not enabled():
        return _not_here()
    try:
        claims = _serializer().loads(ticket, max_age=_CONSENT_LIFE)
    except BadSignature:
        claims = {}
    if claims.get("sub") != user["sub"] or claims.get("mode") != settings.auth_mode:
        return _stop(request, "That page was open for too long. Go back to Claude and connect again.")
    asked = claims["asked"]
    if decision != "allow":
        return _return(request, asked, error="access_denied")

    can_write = changes == "1" and _wants_write(asked)
    try:
        code = connections.start(user["sub"], settings.auth_mode, asked["client_id"], can_write,
                                 asked["redirect_uri"], asked["code_challenge"])
    except connections.TablesMissing:
        logger.warning("cannot connect an assistant: migration 011 has not been applied")
        return _stop(request, "Connecting assistants is not set up yet. An administrator can "
                              "see how on the Connections page.", 503)
    if not code:
        return _stop(request, "Your access to PitStop has been removed.", 403)
    logger.info("%s allowed %s (%s)", auth.actor(user), client_name(asked["client_id"]),
                SCOPES if can_write else READ)
    return _return(request, asked, code=code)


# ── tokens ───────────────────────────────────────────────────────────────


def _json(body: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code, {"Cache-Control": "no-store", "Pragma": "no-cache"})


def _refuse(error: str, status_code: int = 400) -> JSONResponse:
    return _json({"error": error}, status_code)


async def _form(request: Request) -> Optional[dict[str, str]]:
    """The fields of a token request, or None when it is not a sound one."""
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _BODY_MAX:
            return None
    try:
        items = parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=20)
    except ValueError:
        return None
    fields = dict(items)
    return fields if len(fields) == len(items) else None


def _tokens(request: Request, form: dict[str, str]) -> JSONResponse:
    client_id = form.get("client_id", "")
    if client_id not in CLIENTS:
        return _refuse("invalid_client", 401)
    if form.get("resource", resource(request)) != resource(request):
        return _refuse("invalid_target")

    grant, pair = form.get("grant_type"), None
    if grant == "refresh_token":
        pair = connections.refresh(form.get("refresh_token", ""), settings.auth_mode, client_id)
    elif grant != "authorization_code":
        return _refuse("unsupported_grant_type")
    elif _VERIFIER.fullmatch(form.get("code_verifier", "")):
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        pair = connections.exchange(form.get("code", ""), settings.auth_mode, client_id,
                                    form.get("redirect_uri", ""), challenge)

    if not pair:
        return _refuse("invalid_grant")
    return _json({
        "access_token": pair["access"],
        "token_type": "Bearer",
        "expires_in": int(connections.ACCESS_LIFE.total_seconds()),
        "refresh_token": pair["refresh"],
        "scope": SCOPES if pair["can_write"] else READ,
    })


async def _answer(request: Request, handler) -> Response:
    """Runs a token handler, whose failures must be JSON and give nothing away."""
    if not enabled():
        return _not_here()
    form = await _form(request)
    if form is None:
        return _refuse("invalid_request")
    try:
        return await run_in_threadpool(handler, request, form)
    except (*_DOWN, connections.TablesMissing) as exc:
        logger.error("%s failed (%s)", request.url.path, type(exc).__name__)
        return _refuse("temporarily_unavailable", 503)


@router.post("/oauth/token")
async def token(request: Request):
    return await _answer(request, _tokens)


def _revoke(_request: Request, form: dict[str, str]) -> Response:
    if form.get("client_id") not in CLIENTS:
        return _refuse("invalid_client", 401)
    if form.get("token"):
        connections.revoke(form["token"], form["client_id"])
    # The same answer whether or not it existed (RFC 7009).
    return _json({})


@router.post("/oauth/revoke")
async def revoke(request: Request):
    return await _answer(request, _revoke)


# ── the Connections page ─────────────────────────────────────────────────


def _when(moment) -> str:
    return service.format_long_date(moment.astimezone(INDIA).date()) if moment else ""


@router.get("/connections", response_class=HTMLResponse)
def connections_page(
    request: Request, notice: Optional[str] = None, error: Optional[str] = None,
    user: dict = Depends(auth.require_approved),
):
    state, rows = "off", []
    if enabled():
        try:
            rows, state = connections.list_for(user["sub"], settings.auth_mode), "ready"
        except connections.TablesMissing:
            state = "missing"
    return page(
        request, "connections.html", "", user=user, notice=notice, error=error, state=state,
        address=resource(request),
        connections=[{
            "id": r["id"], "name": client_name(r["client_id"]), "can_write": r["can_write"],
            "connected": _when(r["connected_at"]), "used": _when(r["last_used_at"]),
        } for r in rows],
    )


@router.post("/connections/{connection_id}/disconnect")
def disconnect(connection_id: UUID, user: dict = Depends(auth.require_approved)):
    try:
        gone = connections.disconnect(str(connection_id), user["sub"])
    except connections.TablesMissing:
        gone = False
    if not gone:
        return go_back("/connections", error="That was already disconnected.")
    logger.info("%s disconnected an assistant", auth.actor(user))
    return go_back("/connections", notice="Disconnected. It can no longer see your fleet.")
