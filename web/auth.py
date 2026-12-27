"""Sign-in and the approval gate.

`AUTH_MODE=google` runs Google's OIDC authorization-code flow, and `oidc` the
same flow against another provider. `mock` swaps the provider for a dummy one
served by this app (web/sso_mock.py). `dev` short-circuits it all to DEV_USER
so the app runs locally with no provider. Every path ends in the same place: a
`user` dict in the signed session.

Signing in and being allowed to see anything are two separate things.
Anyone with a Google account can complete the flow; they land in
`web_users` with `approved_at` NULL and see the waiting-room page until an
admin approves them. The account is re-read from the database on every
gated request, so revoking access takes effect on the next page load rather
than whenever the visitor's session happens to expire.
"""

import logging
from typing import Any, Mapping, Optional

from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse

from db import client as db
from utils import redact
from web.config import settings

logger = logging.getLogger(__name__)

SESSION_KEY = "user"

# Accounts made by the dummy provider. No real provider may use the prefix.
MOCK_PREFIX = "mock|"

_oauth = None  # pylint: disable=invalid-name


def oauth():
    """The Authlib client, built lazily so `dev` never imports authlib."""
    global _oauth
    if _oauth is None:
        from authlib.integrations.starlette_client import OAuth

        if not settings.oidc_client_id:
            raise RuntimeError(f"AUTH_MODE={settings.auth_mode} needs OIDC_CLIENT_ID")
        registry = OAuth()
        registry.register(
            name="idp",
            server_metadata_url=(
                f"{settings.oidc_issuer}/.well-known/openid-configuration"
            ),
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
            client_kwargs={"scope": settings.oidc_scopes},
        )
        _oauth = registry
    return _oauth


# ── session ──────────────────────────────────────────────────────────────


def current_user(request: Request) -> Optional[dict[str, Any]]:
    """Who the session says this is, if the current mode would have said so.

    A session outlives a change of AUTH_MODE, because the secret that signs it
    does not change with it. Without the comparison a leftover dev session
    would still be an administrator after switching to Google.
    """
    user = request.session.get(SESSION_KEY)
    if not isinstance(user, dict) or user.get("mode") != settings.auth_mode:
        return None
    return user


def _deny(request: Request, location: str, detail: str) -> HTTPException:
    """Redirect a browser, but give a fetch() an honest status code."""
    if request.headers.get("accept", "").startswith("application/json"):
        return HTTPException(status.HTTP_403_FORBIDDEN, detail)
    return HTTPException(
        status.HTTP_303_SEE_OTHER, detail, headers={"Location": location}
    )


def require_user(request: Request) -> dict[str, Any]:
    """Signed in — but not necessarily allowed to see anything."""
    user = current_user(request)
    if user:
        return user
    if request.headers.get("accept", "").startswith("application/json"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    raise HTTPException(
        status.HTTP_303_SEE_OTHER, "Not signed in", headers={"Location": "/login"}
    )


def account(request: Request) -> dict[str, Any]:
    """The live account behind the session.

    In dev mode there is no `web_users` row and no database dependency: the
    single local user is an approved admin by construction.
    """
    user = require_user(request)
    if user.get("mode") == "dev":
        return {**user, "role": "admin", "approved": True}

    row = db.get_web_user(user["sub"])
    if row is None:
        # The account was deleted while the session was still alive.
        request.session.pop(SESSION_KEY, None)
        raise _deny(request, "/login", "Account no longer exists")
    return {
        **user,
        "email": row["email"],
        "name": row["name"] or user.get("name", ""),
        "role": row["role"],
        "approved": row["approved_at"] is not None,
        "approved_at": row["approved_at"],
    }


def require_approved(request: Request) -> dict[str, Any]:
    """The gate on every page that shows fleet data."""
    user = account(request)
    if not user["approved"]:
        raise _deny(request, "/pending", "Awaiting approval")
    return user


def require_admin(request: Request) -> dict[str, Any]:
    user = require_approved(request)
    if user["role"] != "admin":
        raise _deny(request, "/", "Admins only")
    return user


def actor(user: dict[str, Any]) -> str:
    """`web:<sub>` — how this user is recorded on rows they change."""
    return f"web:{user.get('sub', 'unknown')}"


# ── signing in ───────────────────────────────────────────────────────────


def sign_in_dev(request: Request) -> RedirectResponse:
    request.session.clear()
    request.session[SESSION_KEY] = {
        "sub": settings.dev_user,
        "name": settings.dev_user_name,
        "email": "",
        "mode": "dev",
    }
    logger.info("dev sign-in as %s", settings.dev_user)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


async def begin_oidc(request: Request, redirect_uri: str):
    return await oauth().create_client("idp").authorize_redirect(request, redirect_uri)


def sign_in_account(
    request: Request, *, subject: str, email: str, name: str, is_owner: bool
) -> dict[str, Any]:
    """Record the account, start a fresh session, and report where it stands."""
    row = db.upsert_web_user(
        subject=subject, email=email, name=name or email, bootstrap_admin=is_owner,
    )
    # Nothing from before sign-in carries over, half-finished flows included.
    request.session.clear()
    request.session[SESSION_KEY] = {
        "sub": subject,
        "name": row["name"] or email,
        "email": email,
        "mode": settings.auth_mode,
    }
    approved = row["approved_at"] is not None
    logger.info(
        "%s sign-in as %s (role=%s, approved=%s)",
        settings.auth_mode, redact.email(email), row["role"], approved,
    )
    return {"approved": approved, "role": row["role"]}


def email_is_verified(claims: Mapping[str, Any]) -> bool:
    """Whether the provider vouches for the address.

    Google always sends the claim, so its absence there is a quirk of the
    response. Elsewhere it can mean nobody checked — Entra ID never sends it —
    and an unchecked address must not be able to claim ADMIN_EMAIL.
    """
    if "email_verified" not in claims:
        return settings.issuer_is_google
    return claims["email_verified"] is True or claims["email_verified"] == "true"


async def _with_email(client, token, claims: Mapping[str, Any]) -> Mapping[str, Any]:
    """Fill in what the ID token left out: the address, or whether it is verified.

    Okta may issue a "thin" ID token beside an access token, and expects the
    rest to be read from userinfo. A response about anybody else is ignored.
    """
    vouched = "email_verified" in claims or settings.issuer_is_google
    if claims.get("email") and vouched:
        return claims
    try:
        extra = await client.userinfo(token=token)
    except Exception as exc:
        logger.warning("could not read userinfo (%s)", type(exc).__name__)
        return claims
    return {**claims, **extra} if extra.get("sub") == claims.get("sub") else claims


async def complete_oidc(request: Request) -> dict[str, Any]:
    """Finish the flow, record the account, and report where to go next."""
    client = oauth().create_client("idp")
    token = await client.authorize_access_token(request)
    claims = token.get("userinfo")
    if claims:
        claims = await _with_email(client, token, claims)
    else:
        claims = await client.userinfo(token=token)

    subject = claims.get("sub")
    if not subject:
        raise RuntimeError("identity provider returned no subject claim")
    if subject.startswith(MOCK_PREFIX):
        # Those rows belong to the dummy provider, and one is an administrator.
        raise RuntimeError("identity provider returned a reserved subject")
    email = claims.get("email") or ""
    is_owner = bool(
        settings.admin_email
        and email.lower() == settings.admin_email
        and email_is_verified(claims)
    )
    return sign_in_account(
        request, subject=subject, email=email, name=claims.get("name") or "",
        is_owner=is_owner,
    )


def sign_out(request: Request) -> None:
    request.session.clear()
