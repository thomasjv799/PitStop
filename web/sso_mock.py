"""A dummy identity provider, for trying single sign-on without a real one.

It plays both halves of an OpenID Connect sign-in: the provider's page, where
you pick who to be, and the callback check, where the app verifies what came
back. The round trip has the same shape as the real thing — state, nonce, a
short-lived code — and ends at the same approval gate.

It checks no password, so it answers only while `settings.mock_sso_active`.
That is tested on every request; otherwise these routes do not exist.
"""

import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer

from web import auth, service
from web.config import settings
from web.pages import templates

FLOW_KEY = "mock_sso"               # what the app remembers while you are away
IDENTITY_KEY = "mock_sso_identity"  # what the provider knows about you
CODE_MAX_AGE = 120                  # seconds

# scripts/seed_demo.py creates the first two, already approved. Without the
# seed all three land in the waiting room: nothing here can approve anybody.
PERSONAS: dict[str, dict[str, str]] = {
    "admin": {"name": "Demo Admin", "email": "admin@demo.example",
              "about": "Approved administrator"},
    "member": {"name": "Demo Member", "email": "member@demo.example",
               "about": "Approved member"},
    "new-starter": {"name": "New Starter", "email": "new.starter@demo.example",
                    "about": "Waits for approval"},
}

_TRY_AGAIN = "That sign-in was not valid or has expired. Please try again."



class Cancelled(Exception):
    """The visitor backed out on the provider's page."""


class Refused(Exception):
    """The response failed a check. The message is safe to show."""


def _only_when_active() -> None:
    if not settings.mock_sso_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


router = APIRouter(dependencies=[Depends(_only_when_active)], include_in_schema=False)


def _serializer() -> URLSafeTimedSerializer:
    # Its own salt, so a session cookie cannot pass for a code or the reverse.
    return URLSafeTimedSerializer(settings.session_secret, salt="pitstop.mock-sso.code")


def _see_other(path: str, **params: str) -> RedirectResponse:
    query = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(f"{path}{query}", status_code=status.HTTP_303_SEE_OTHER)


def _typed_subject(email: str) -> str:
    """A stable subject for a typed address.

    Hashed because subjects are written to logs, and prefixed so no address
    can be chosen that lands on a seeded account.
    """
    return f"{auth.MOCK_PREFIX}u-{hashlib.sha256(email.encode()).hexdigest()[:16]}"


# ── the app's side ───────────────────────────────────────────────────────


def begin(request: Request, email: str = "") -> RedirectResponse:
    """Remember what to expect back, and send the visitor to the provider."""
    flow = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24)}
    request.session.pop(IDENTITY_KEY, None)
    # The address travels in the session: URLs end up in access logs.
    # Only plain characters: the others take six bytes each in a cookie of 4 KB.
    hint = email.strip()[:service.EMAIL_MAX]
    request.session[FLOW_KEY] = {**flow, "hint": hint if hint.isascii() else ""}
    return _see_other("/sso/mock", **flow)


def _same(left: Any, right: Any) -> bool:
    return secrets.compare_digest(str(left).encode(), str(right).encode())


def complete(request: Request) -> dict[str, Any]:
    """Check the provider's response and sign the account in."""
    # Taken out before anything is checked, so no response works twice.
    flow = request.session.pop(FLOW_KEY, None)
    identity = request.session.pop(IDENTITY_KEY, None)
    params = request.query_params

    if not flow or not _same(params.get("state", ""), flow["state"]):
        raise Refused(_TRY_AGAIN)
    if params.get("error") == "access_denied":
        raise Cancelled()
    try:
        code = _serializer().loads(params.get("code", ""), max_age=CODE_MAX_AGE)
    except BadSignature as exc:     # SignatureExpired is one of these
        raise Refused(_TRY_AGAIN) from exc
    if not (
        identity
        and _same(code["state"], flow["state"])
        and _same(code["nonce"], flow["nonce"])
        and _same(code["sub"], identity["sub"])
    ):
        raise Refused(_TRY_AGAIN)

    return auth.sign_in_account(
        request, subject=identity["sub"], email=identity["email"],
        name=identity["name"],
        # Never, even for ADMIN_EMAIL: the address was typed, not proven.
        is_owner=False,
    )


# ── the provider's side ──────────────────────────────────────────────────


def _provider_page(request: Request, *, state: str, nonce: str, form: dict,
                   errors: dict, status_code: int = 200):
    return templates.TemplateResponse(
        request, "sso_mock.html",
        {"personas": PERSONAS, "state": state, "nonce": nonce,
         "form": form, "errors": errors},
        status_code=status_code,
    )


@router.get("/sso/mock", response_class=HTMLResponse)
def choose(request: Request, state: str = "", nonce: str = ""):
    if not state or not nonce:
        return _see_other("/login", error="Start from the sign-in page.")
    hint = (request.session.get(FLOW_KEY) or {}).get("hint", "")
    return _provider_page(request, state=state, nonce=nonce,
                          form={"email": hint, "name": ""}, errors={})


@router.post("/sso/mock")
def decide(
    request: Request,
    choice: str = Form(""), state: str = Form(""), nonce: str = Form(""),
    email: str = Form(""), name: str = Form(""),
):
    # The only place this ever sends anyone. There is no redirect_uri to
    # tamper with, and OIDC_REDIRECT_URI may name a real deployment.
    if choice == "cancel":
        return _see_other("/auth/callback", error="access_denied", state=state)

    if choice in PERSONAS:
        persona = PERSONAS[choice]
        identity = {"sub": f"{auth.MOCK_PREFIX}{choice}",
                    "email": persona["email"], "name": persona["name"]}
    else:
        checked = service.validate_recipient({"email": email, "name": name})
        errors = dict(checked["errors"])
        if not name.strip():
            errors["name"] = "A name is required."
        if errors:
            return _provider_page(request, state=state, nonce=nonce,
                                  form={"email": email, "name": name},
                                  errors=errors, status_code=400)
        values = checked["values"]
        identity = {"sub": _typed_subject(values["email"]), **values}

    request.session[IDENTITY_KEY] = identity
    code = _serializer().dumps({"state": state, "nonce": nonce, "sub": identity["sub"]})
    return _see_other("/auth/callback", code=code, state=state)
