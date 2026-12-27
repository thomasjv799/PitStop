"""Letting an AI assistant act for somebody: OAuth 2.1 for /mcp.

PitStop is its own authorization server. Who somebody is still comes from the
ordinary sign-in and approval gate (web/auth.py); this adds the question "may
this assistant see your fleet?" and the tokens that follow from a yes.
Written against the MCP authorization spec of 2026-07-28 (docs/mcp.md).

Any MCP client may ask. Which one it is, and how far to believe it, is in
web/oauth_clients.py. What protects the fleet is the person on the consent
page, an approved account, and changes being off until ticked.
"""

import base64
import binascii
import hashlib
import json
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit
from uuid import UUID

import psycopg2
from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.datastructures import Headers, MutableHeaders

from db import client as db
from db import connections
from web import auth, oauth_clients, service
from web.config import settings
from web.pages import INDIA, origin, page, templates
from web.pages import back as go_back

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

READ, WRITE = "fleet:read", "fleet:write"
SCOPES = f"{READ} {WRITE}"

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_PARAMS = ("response_type", "client_id", "redirect_uri", "code_challenge",
           "code_challenge_method", "state", "scope", "resource")

# In the session while somebody signs in half way through connecting.
FLOW_KEY = "connecting"
_FLOW_LIFE = 15 * 60
# As JSON. The session is a cookie, which makes this a third longer, and a
# browser drops one over 4 KB, the sign-in under way with it.
_FLOW_MAX = 1700
_CONSENT_LIFE = 10 * 60
_BODY_MAX = 8 * 1024

_DOWN = (db.DatabaseUnavailable, psycopg2.Error)


def enabled() -> bool:
    """Not in dev mode, where whoever asks is an administrator."""
    return settings.is_oidc or settings.mock_sso_active


def resource(request: Request) -> str:
    return f"{origin(request)}/mcp"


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
        "registration_endpoint": f"{base}/oauth/register",
        "scopes_supported": [READ, WRITE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(oauth_clients.METHODS),
        "revocation_endpoint_auth_methods_supported": list(oauth_clients.METHODS),
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


class OpenToPages:
    """Lets an app that runs inside a web page call these addresses (CORS).

    Any page, because none of them looks at a cookie: what a page can do here
    it could do from anywhere. The consent page is not among them."""

    PATHS = ("/mcp", "/oauth/token", "/oauth/register", "/oauth/revoke",
             "/.well-known/oauth-")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(self.PATHS):
            await self.app(scope, receive, send)
            return
        asked = Headers(scope=scope)
        if scope["method"] == "OPTIONS" and "access-control-request-method" in asked:
            await Response(status_code=204, headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, DELETE",
                "Access-Control-Allow-Headers":
                    "Authorization, Content-Type, Accept, Last-Event-ID, Mcp-Session-Id, "
                    "Mcp-Protocol-Version, Mcp-Method, Mcp-Name",
                "Access-Control-Max-Age": "3600"})(scope, receive, send)
            return

        async def answer(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Access-Control-Allow-Origin"] = "*"
                headers["Access-Control-Expose-Headers"] = "WWW-Authenticate, Mcp-Session-Id"
            await send(message)

        await self.app(scope, receive, answer)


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
    to = asked["redirect_uri"]
    return RedirectResponse(
        f"{to}{'&' if '?' in to else '?'}{urlencode(answer)}", status.HTTP_303_SEE_OTHER,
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


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize(request: Request):
    if not enabled():
        return _not_here()
    query = request.query_params
    # One with no value counts as left out (RFC 6749, 3.1).
    asked = {k: query[k] for k in _PARAMS if query.get(k)}

    client_id = asked.get("client_id", "")
    known = oauth_clients.KNOWN.get(client_id)

    if (any(len(set(query.getlist(k))) > 1 for k in _PARAMS)
            or not oauth_clients.looks_real(client_id)):
        return _stop(request, "PitStop does not recognise the app that sent you here. If you "
                              "connected it before, remove PitStop from it and add it again.")
    if not auth.current_user(request):
        if len(json.dumps(asked)) <= _FLOW_MAX:
            request.session[FLOW_KEY] = {"asked": asked, "at": int(time.time())}
            notice = f"Sign in to connect {known or 'an app'}."
        else:
            request.session.pop(FLOW_KEY, None)     # an earlier one, for another app
            notice = f"Sign in, then go back to {known or 'the app'} and connect again."
        return go_back("/login", notice=notice)
    user = auth.require_approved(request)

    # Until this checks out, nothing is sent anywhere.
    try:
        client = oauth_clients.find(client_id, asked.get("redirect_uri", ""))
    except oauth_clients.Refused as exc:
        return _stop(request, str(exc))
    problem = _problem(request, asked)
    if problem:
        # Sending people on without a click, to wherever a stranger's app
        # says, would lend our address to anybody's link.
        return _return(request, asked, **problem) if client.known else _stop(
            request, f"The app asked in a way PitStop does not support ({problem['error']}).")

    return _screen(
        request, client=client, host=urlsplit(asked["redirect_uri"]).netloc, user=user,
        local=not asked["redirect_uri"].startswith("https://"),
        offer_write=_wants_write(asked),
        # Ties the answer to this question and this person, so a form on
        # another site cannot say yes for them.
        ticket=_serializer().dumps({"asked": asked, "sub": user["sub"],
                                    "mode": settings.auth_mode}),
    )


def tidy(session: dict[str, Any]) -> None:
    """Make room before a sign-in: drop a connection given up on, and all but
    the last of the sign-ins that were never finished."""
    if not resume(session):
        session.pop(FLOW_KEY, None)
    for key in [k for k in session if k.startswith("_state_")][:-1]:
        session.pop(key)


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
        return _stop(request, "That page was open for too long. Go back to the app and connect again.")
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
    # Not the name an app gives itself, which could say anything.
    logger.info("%s allowed %s (%s)", auth.actor(user),
                oauth_clients.KNOWN.get(asked["client_id"], "another app"),
                SCOPES if can_write else READ)
    return _return(request, asked, code=code)


# ── tokens ───────────────────────────────────────────────────────────────


def _json(body: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code, {"Cache-Control": "no-store", "Pragma": "no-cache"})


def _refuse(error: str, status_code: int = 400) -> JSONResponse:
    response = _json({"error": error}, status_code)
    if status_code == 401:
        response.headers["WWW-Authenticate"] = 'Basic realm="PitStop"'
    return response


async def _body(request: Request, kind: str) -> Optional[str]:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != kind:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _BODY_MAX:
            return None
    try:
        return body.decode()
    except ValueError:
        return None


async def _form(request: Request) -> Optional[dict[str, str]]:
    """The fields of a token request, or None when it is not a sound one."""
    body = await _body(request, "application/x-www-form-urlencoded")
    if body is None:
        return None
    try:
        # A set: some clients say the same `resource` twice.
        items = set(parse_qsl(body, keep_blank_values=True, max_num_fields=20))
    except ValueError:
        return None
    fields = {k: v for k, v in items if v}
    if len(fields) != len([v for _, v in items if v]):
        return None

    kind, _, value = request.headers.get("authorization", "").partition(" ")
    if kind.lower() == "basic":
        try:
            name, _, secret = base64.b64decode(value, validate=True).decode().partition(":")
        except (binascii.Error, ValueError):
            return None
        name, secret = unquote_plus(name), unquote_plus(secret)
        if fields.get("client_secret") or fields.get("client_id", name) != name:
            return None
        fields |= {"client_id": name, "client_secret": secret}
    return fields


def _tokens(request: Request, form: dict[str, str]) -> JSONResponse:
    client_id = form.get("client_id", "")
    if not oauth_clients.proves(client_id, form.get("client_secret", "")):
        return _refuse("invalid_client", 401)
    if form.get("resource", resource(request)) != resource(request):
        return _refuse("invalid_target")

    grant, pair = form.get("grant_type"), None
    if grant == "refresh_token":
        pair = connections.refresh(
            form.get("refresh_token", ""), settings.auth_mode, client_id,
            rotate=not oauth_clients.is_confidential(client_id))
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
        # The same one again, for an app that keeps its own: some forget it
        # when an answer leaves it out.
        "refresh_token": pair["refresh"] or form["refresh_token"],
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
    if not oauth_clients.proves(form.get("client_id", ""), form.get("client_secret", "")):
        return _refuse("invalid_client", 401)
    if form.get("token"):
        connections.revoke(form["token"], form["client_id"])
    # The same answer whether or not it existed (RFC 7009).
    return _json({})


@router.post("/oauth/revoke")
async def revoke(request: Request):
    return await _answer(request, _revoke)


@router.post("/oauth/register")
async def register(request: Request):
    """For an app without a document of its own (RFC 7591)."""
    if not enabled():
        return _not_here()
    body = await _body(request, "application/json")
    try:
        return _json(oauth_clients.register(json.loads(body or "null")), 201)
    except oauth_clients.Refused as exc:
        return _refuse(str(exc))
    except (ValueError, RecursionError):
        return _refuse("invalid_client_metadata")


# ── the Connections page ─────────────────────────────────────────────────


def _guides(address: str) -> list[tuple[str, str, str]]:
    """How to add it to the assistants people ask about: name, steps, command."""
    return [
        ("Claude", "Settings, then Connectors. Add a custom connector and paste the address.", ""),
        ("ChatGPT", "On the web, open chatgpt.com/plugins, press the plus, choose Add custom MCP "
                    "server and paste the address. OpenAI decides which plans have this.", ""),
        ("Gemini", "On the web, Settings, Connected Apps, then Custom apps. Google only offers "
                   "this in some countries. Gemini CLI works everywhere: run this, then type "
                   "/mcp auth pitstop.", f"gemini mcp add --transport http pitstop {address}"),
        ("Claude Code", "Run this, then type /mcp and sign in.",
         f"claude mcp add --transport http pitstop {address}"),
        ("Codex", "Run this. It opens the sign-in by itself, or run codex mcp login pitstop.",
         f"codex mcp add pitstop --url {address}"),
        ("VS Code, Cursor and others", "Add a remote (HTTP) MCP server with the address. If an app "
                                       "only takes a command, use this one.",
         f"npx mcp-remote {address}"),
    ]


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
        address=resource(request), guides=_guides(resource(request)),
        connections=[{
            "id": r["id"], "app": oauth_clients.label(r["client_id"]), "can_write": r["can_write"],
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
