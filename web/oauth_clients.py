"""Which app is asking to connect, and where its answer may be sent.

Any MCP client can connect. There are two ways for one to say who it is:

- A document. Its client id is an https address that describes it (ChatGPT,
  Claude, VS Code, Cursor, Zed). Whoever controls that site vouches for it.
- Registration (RFC 7591), for the ones without a document (Gemini, Mistral,
  Copilot Studio). Anybody can claim any name this way.

Neither gives an app access to anything. A person does, on the consent page,
which is why that page must never present a claim as a fact.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from itsdangerous import BadSignature, URLSafeSerializer

from web.config import settings

logger = logging.getLogger(__name__)

# Names we can vouch for, because the address belongs to that company.
KNOWN = {
    "https://claude.ai/oauth/mcp-oauth-client-metadata": "Claude",
    "https://claude.ai/oauth/claude-code-client-metadata": "Claude Code",
    "https://chatgpt.com/oauth/client.json": "ChatGPT",
    "https://chatgpt.com/oauth/codex/client.json": "Codex",
    "https://vscode.dev/oauth/client-metadata.json": "VS Code",
    "https://github.com/copilot/cli/client-metadata.json": "GitHub Copilot CLI",
    "https://cursor.com/oauth/mcp-client.json": "Cursor",
    "https://zed.dev/oauth/client-metadata.json": "Zed",
    "https://antigravity.google/oauth/client-metadata.json": "Google Antigravity",
    "https://www.perplexity.ai/.well-known/mcp-client.json": "Perplexity",
}

# Return addresses copied from the busiest documents, so that those keep
# working when the document cannot be read. The document is still asked about
# any other address. Cursor's is one that it uses and its document leaves out.
_CURSOR_APP = "cursor://anysphere.cursor-mcp/oauth/callback"
_PINNED = {
    "https://claude.ai/oauth/mcp-oauth-client-metadata": (
        "https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"),
    "https://claude.ai/oauth/claude-code-client-metadata": (
        "http://localhost/callback", "http://127.0.0.1/callback"),
    "https://chatgpt.com/oauth/client.json": (
        "https://chatgpt.com/connector_platform_oauth_redirect",),
    "https://chatgpt.com/oauth/codex/client.json": (
        "http://localhost/callback", "http://127.0.0.1/callback"),
    "https://cursor.com/oauth/mcp-client.json": (_CURSOR_APP,),
}

SECRET_METHODS = ("client_secret_basic", "client_secret_post")
METHODS = ("none", *SECRET_METHODS)

_LOOPBACK = ("localhost", "127.0.0.1", "::1")
_HOST = re.compile(r"(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_URI_MAX, _HOST_MAX, _URIS_MAX, _NAME_MAX, _ID_MAX = 500, 100, 12, 60, 1000
_DOCUMENT_MAX = 10 * 1024
_LOOKUP_SECONDS, _DOCUMENT_SECONDS = 3, 6
_PREFIX = "app_"

# Looking up a name cannot be cancelled, so a slow one is left behind in here
# and not in a thread that a page needs.
_lookups = ThreadPoolExecutor(4, thread_name_prefix="client-lookup")


class Refused(Exception):
    """In words for the person looking at the page, or a developer."""


@dataclass(frozen=True)
class Client:
    name: str
    known: bool             # we vouch for the name
    site: str               # who published its document, or "" if nobody did
    redirect_uris: tuple[str, ...]

    def may_return_to(self, uri: str) -> bool:
        return allowed_address(uri) and any(_same(uri, own) for own in self.redirect_uris)


# ── addresses ────────────────────────────────────────────────────────────


def is_loopback(uri: str) -> bool:
    return uri.startswith("http://")        # the only http that is allowed


def allowed_address(uri: Any) -> bool:
    """Somewhere on https, or a program on the person's own computer. No other
    scheme: `javascript:` is one, and any app may claim an invented one."""
    if uri == _CURSOR_APP:
        return True
    # Browsers and urlsplit disagree about these characters, so none of them.
    if (not isinstance(uri, str) or len(uri) > _URI_MAX or not uri.isascii()
            or re.search(r"[\x00-\x20\x7f\\#]", uri)):
        return False
    try:
        parts = urlsplit(uri)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        return False
    host = parts.hostname or ""
    if uri.startswith("http://"):
        host_ok = host in _LOOPBACK
    else:
        host_ok = uri.startswith("https://") and bool(_HOST.fullmatch(host))
    # Lower case only: the consent page shows this host, and a capital i there
    # is the same shape as a small L.
    return (host_ok and port_ok and "@" not in parts.netloc
            and parts.netloc == parts.netloc.lower() and len(host) <= _HOST_MAX)


def _same(uri: str, own: str) -> bool:
    """Exactly the same, except for the port on this computer: an app takes
    whichever is free (RFC 8252)."""
    if uri == own:
        return True
    if not (is_loopback(uri) and is_loopback(own) and allowed_address(own)):
        return False
    a, b = urlsplit(uri), urlsplit(own)
    return (a.hostname, a.path or "/", a.query) == (b.hostname, b.path or "/", b.query)


def clean_name(value: Any) -> str:
    """A name that stays inside the quotation marks it is shown in.

    Plain letters, digits and a little punctuation. Accents come off, and
    other scripts go: Unicode has letters that look like quotation marks, and
    some that look like nothing. The address beside it is what counts."""
    text = unicodedata.normalize("NFKD", value) if isinstance(value, str) else ""
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = " ".join(re.sub(r"[^A-Za-z0-9_.,:+&/()-]", " ", text).split())[:_NAME_MAX].strip()
    return text if re.search("[A-Za-z0-9]", text) else ""


# ── documents ────────────────────────────────────────────────────────────


def _site(client_id: str) -> str:
    """The host of a well-formed document address, or ""."""
    if not allowed_address(client_id) or not client_id.startswith("https://"):
        return ""
    parts = urlsplit(client_id)
    dotted = {".", ".."} & set(parts.path.replace("%2e", ".").replace("%2E", ".").split("/"))
    if parts.netloc != parts.hostname or parts.query or len(parts.path) < 2 or dotted:
        return ""
    return parts.netloc


def _public_address(host: str) -> str:
    """An address of `host` on the public internet. All of them have to be, or
    a name could point at something inside our own network."""
    asked = _lookups.submit(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    try:
        found = {info[4][0] for info in asked.result(_LOOKUP_SECONDS)}
    except (OSError, UnicodeError, TimeoutError):
        asked.cancel()      # if it has not begun, leave its place to another
        raise Refused(f"{host} could not be found.") from None
    for text in found:
        address = ipaddress.ip_address(text.partition("%")[0])
        # These carry an IPv4 address inside, which may be a private one.
        inner = address.version == 6 and (
            address.ipv4_mapped or address.sixtofour or address.teredo
            or address in ipaddress.ip_network("64:ff9b::/96"))
        if inner or not address.is_global or address.is_multicast:
            raise Refused(f"{host} is not on the public internet.")
    # IPv4 first: not every host this runs on has a way out over IPv6.
    return sorted(found, key=lambda a: (":" in a, a))[0]


async def _fetch(host: str, address: str, path: str) -> bytes:
    target, body = f"[{address}]" if ":" in address else address, b""
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as http:
        async with http.stream(
            "GET", f"https://{target}{path}",
            headers={"Host": host, "Accept": "application/json",
                     "Accept-Encoding": "identity", "User-Agent": "PitStop"},
            # The certificate still has to be the name's.
            extensions={"sni_hostname": host},
        ) as response:
            if response.status_code != 200 or "content-encoding" in response.headers:
                raise Refused(f"{host} did not describe the app.")
            async for chunk in response.aiter_raw():
                body += chunk
                if len(body) > _DOCUMENT_MAX:
                    raise Refused(f"{host} sent too much.")
    return body


def _read_document(url: str) -> bytes:
    """Fetch it from the very address that was checked, so that looking the
    name up again cannot give another. No redirects, no proxy, no cookies.

    Async only because that can be stopped: the limits an ordinary request
    takes are per read, and a server may send one byte at a time for ever."""
    host = _site(url)
    address = _public_address(host)
    try:
        return asyncio.run(asyncio.wait_for(
            _fetch(host, address, urlsplit(url).path), _DOCUMENT_SECONDS))
    except TimeoutError:
        raise Refused(f"{host} took too long to answer.") from None


def _from_document(client_id: str, site: str) -> Client:
    try:
        document = json.loads(_read_document(client_id))
    except (httpx.HTTPError, ValueError, RecursionError) as exc:
        logger.warning("could not read a client document (%s)", type(exc).__name__)
        raise Refused(f"PitStop could not read how {site} describes the app.") from None
    if not isinstance(document, dict) or document.get("client_id") != client_id:
        raise Refused(f"{site} describes a different app.")

    def lists(key, default):
        value = document.get(key, default)
        return value if isinstance(value, list) else []

    methods = lists("token_endpoint_auth_methods_supported",
                    [document.get("token_endpoint_auth_method", "none")])
    if ("client_secret" in document or "none" not in methods
            or "code" not in lists("response_types", ["code"])
            or "authorization_code" not in lists("grant_types", ["authorization_code"])):
        raise Refused(f"The app from {site} wants to sign in in a way PitStop does not support.")
    return Client(
        name=KNOWN.get(client_id) or clean_name(document.get("client_name")) or site,
        known=client_id in KNOWN, site=site,
        redirect_uris=tuple(u for u in lists("redirect_uris", []) if allowed_address(u)))


# ── registration ─────────────────────────────────────────────────────────


def _serializer() -> URLSafeSerializer:
    return URLSafeSerializer(settings.session_secret, salt="pitstop.mcp.client")


def _registered(client_id: str) -> Optional[tuple[str, list[str], str]]:
    if not client_id.startswith(_PREFIX) or len(client_id) > _ID_MAX:
        return None
    try:
        name, uris, method, _ = _serializer().loads(client_id.removeprefix(_PREFIX))
    except BadSignature:
        return None
    return name, uris, method


def _secret(client_id: str) -> str:
    key = f"pitstop.mcp.client-secret:{settings.session_secret}".encode()
    return hmac.new(key, client_id.encode(), hashlib.sha256).hexdigest()


def register(asked: Any) -> dict[str, Any]:
    """The answer to a registration request.

    The client id is the registration, signed. Nothing is stored, so signing
    up a million times fills nothing, and no clean-up can break a connection.
    Changing SESSION_SECRET ends them all.
    """
    if not isinstance(asked, dict):
        raise Refused("invalid_client_metadata")
    uris = asked.get("redirect_uris")
    if not isinstance(uris, list) or len(uris) > _URIS_MAX:
        raise Refused("invalid_redirect_uri")
    # Dropping one we cannot accept is allowed, and kinder than refusing an
    # app for the one of its addresses that it may never use.
    uris = [u for u in dict.fromkeys(u for u in uris if isinstance(u, str))
            if allowed_address(u)]
    if not uris:
        raise Refused("invalid_redirect_uri")
    method = asked.get("token_endpoint_auth_method") or SECRET_METHODS[0]
    grants = asked.get("grant_types") or ["authorization_code"]
    if (method not in METHODS or not isinstance(grants, list)
            or "authorization_code" not in grants):
        raise Refused("invalid_client_metadata")

    name = clean_name(asked.get("client_name")) or "Unnamed app"
    # The random part makes the id, and so the secret, this app's alone. The
    # rest of the id can be read by anyone, and registered again.
    client_id = _PREFIX + _serializer().dumps([name, uris, method, secrets.token_urlsafe(12)])
    if len(client_id) > _ID_MAX:
        raise Refused("invalid_redirect_uri")
    return {
        "client_id": client_id, "client_name": name, "redirect_uris": uris,
        "token_endpoint_auth_method": method, "response_types": ["code"],
        "grant_types": ["authorization_code", "refresh_token"],
        **({"client_secret": _secret(client_id), "client_secret_expires_at": 0}
           if method != "none" else {}),
    }


# ── the questions the rest of the app asks ───────────────────────────────


def looks_real(client_id: str) -> bool:
    """Worth signing in for. Reads nothing from the internet, so a stranger
    cannot make this server fetch anything."""
    return bool(_registered(client_id) or _site(client_id))


def find(client_id: str, redirect_uri: str) -> Client:
    """The app asking to be answered at `redirect_uri`, or Refused. May fetch
    its document, so only for somebody who has signed in and been approved."""
    client = None
    registration, site = _registered(client_id), _site(client_id)
    if registration:
        client = Client(registration[0], False, "", tuple(registration[1]))
    elif site:
        client = Client(KNOWN.get(client_id, ""), True, site, _PINNED.get(client_id, ()))
        if not client.may_return_to(redirect_uri):
            client = _from_document(client_id, site)
    if not client:
        raise Refused("PitStop does not recognise the app that sent you here.")
    if not client.may_return_to(redirect_uri):
        raise Refused("The app asked for the answer to go somewhere it never registered.")
    return client


def is_confidential(client_id: str) -> bool:
    registration = _registered(client_id)
    return bool(registration and registration[2] != "none")


def proves(client_id: str, secret: str) -> bool:
    """Whether a token request comes with the credentials its client has."""
    if is_confidential(client_id):
        return hmac.compare_digest(secret.encode(), _secret(client_id).encode())
    return looks_real(client_id) and not secret


def label(client_id: str) -> tuple[str, str]:
    """`(name, where)` for the Connections page. `where` is empty for a name
    that we vouch for."""
    if client_id in KNOWN:
        return KNOWN[client_id], ""
    registration = _registered(client_id)
    if registration:
        # Every one. Leaving some out would let an app hide the one it uses.
        hosts = dict.fromkeys(
            "this computer" if is_loopback(u) else urlsplit(u).netloc for u in registration[1])
        return f"“{registration[0]}”", ", ".join(hosts)
    site = _site(client_id)
    return (site, site) if site else ("Unknown app", "")
