"""Connecting an assistant: the parts that need no database."""

import asyncio
import base64
import hashlib
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import psycopg2
import pytest
from fastapi.testclient import TestClient

from db import connections
from web import mcp_server, oauth, oauth_clients
from web.app import app
from web.config import settings

CLAUDE = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CODE = "https://claude.ai/oauth/claude-code-client-metadata"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
ASK = {"response_type": "code", "client_id": CLAUDE, "redirect_uri": CALLBACK, "state": "s-1",
       "code_challenge": CHALLENGE, "code_challenge_method": "S256",
       "resource": "http://testserver/mcp"}


@pytest.fixture(name="documents", autouse=True)
def _documents():
    """What client documents say. Nothing here reaches the internet."""
    served = {}

    def read(url):
        if url not in served:
            raise oauth_clients.Refused("not found")
        return json.dumps(served[url]).encode()

    with patch("web.oauth_clients._read_document", side_effect=read) as served_by:
        served_by.pages = served
        yield served_by


@pytest.fixture(name="mock_mode")
def _mock_mode(monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "mock")
    monkeypatch.setattr(settings, "allow_mock_sso", True)
    monkeypatch.setattr(settings, "session_secret_explicit", True)
    monkeypatch.setattr(settings, "config_errors", [])


@pytest.fixture(name="client")
def _client(mock_mode):
    return TestClient(app, follow_redirects=False)


@pytest.fixture(name="signed_in")
def _signed_in(client, monkeypatch):
    user = {"sub": "mock|member", "email": "m@demo.example", "name": "M", "role": "member",
            "mode": "mock", "approved": True}
    monkeypatch.setattr("web.auth.current_user", lambda request: user)
    monkeypatch.setattr("web.auth.account", lambda request: user)
    return client


def answer(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


# ── discovery ────────────────────────────────────────────────────────────


def test_a_stranger_is_told_where_to_sign_in(client):
    r = client.post("/mcp", json={})
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    where = "http://testserver/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{where}"' in challenge and "error" not in challenge
    described = client.get(where).json()
    assert described["resource"] == "http://testserver/mcp"
    server = client.get(
        f"{described['authorization_servers'][0]}/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == described["authorization_servers"][0]
    # Claude identifies itself by document only when it finds both of these.
    assert server["client_id_metadata_document_supported"] is True
    assert "none" in server["token_endpoint_auth_methods_supported"]
    assert server["code_challenge_methods_supported"] == ["S256"]


def test_nothing_is_offered_in_dev_mode(monkeypatch):
    client = TestClient(app, follow_redirects=False)
    for path in ("/.well-known/oauth-protected-resource", "/oauth/authorize",
                 "/.well-known/oauth-authorization-server"):
        assert client.get(path).status_code == 404
    assert client.post("/mcp", json={}).status_code == 404
    assert client.post("/oauth/token", data={}).status_code == 404
    client.post("/login")
    assert "Not available in dev mode" in client.get("/connections").text


def test_a_sign_in_cookie_is_no_use_at_the_endpoint(signed_in):
    """Why it may ignore Origin: another site's page gains nothing by calling."""
    signed_in.post("/login")
    assert signed_in.post("/mcp", headers={"origin": "https://evil.example"}).status_code == 401
    assert signed_in.head("/mcp").headers["www-authenticate"]     # how Gemini CLI looks


# ── asking ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("change", [
    {"client_id": "https://evil.example/client"},
    {"client_id": ""},
    {"redirect_uri": "https://evil.example/api/mcp/auth_callback"},
    {"redirect_uri": CALLBACK + "/../../x"},
    {"redirect_uri": CALLBACK + "?next=https://evil.example"},
    {"redirect_uri": CALLBACK + "\n"},
    {"redirect_uri": "https://claude.ai.evil.example/api/mcp/auth_callback"},
    {"redirect_uri": "http://localhost:4000/callback"},           # Claude Code's, not Claude's
    {"client_id": CODE},                                          # and the other way round
    {"client_id": CODE, "redirect_uri": "http://localhost:80@evil.example/callback"},
    {"redirect_uri": [CALLBACK, "https://evil.example"]},
])
def test_an_unknown_sender_is_never_sent_anywhere(signed_in, change):
    r = signed_in.get("/oauth/authorize", params={**ASK, **change})
    assert r.status_code == 400 and "location" not in r.headers
    assert "Allow" not in r.text


@pytest.mark.parametrize("change, error", [
    ({"response_type": "token"}, "unsupported_response_type"),
    ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"code_challenge": "short"}, "invalid_request"),
    ({"resource": "https://other.example/mcp"}, "invalid_target"),
])
def test_a_faulty_request_goes_back_with_a_reason(signed_in, change, error):
    r = signed_in.get("/oauth/authorize", params={**ASK, **change})
    assert r.headers["location"].startswith(CALLBACK + "?")
    assert answer(r)["error"] == error
    assert answer(r)["iss"] == "http://testserver" and answer(r)["state"] == "s-1"


def test_the_question_says_who_and_where_and_changes_nothing_by_default(signed_in):
    r = signed_in.get("/oauth/authorize", params=ASK)
    assert "Connect Claude?" in r.text and "claude.ai" in r.text and "m@demo.example" in r.text
    assert 'name="changes" value="1">' in r.text        # there, and not ticked
    assert r.headers["x-frame-options"] == "DENY"
    local = signed_in.get("/oauth/authorize", params={
        **ASK, "client_id": CODE, "redirect_uri": "http://127.0.0.1:51234/callback"})
    assert "a program on this computer" in local.text and "127.0.0.1:51234" in local.text
    read_only = signed_in.get("/oauth/authorize", params={**ASK, "scope": oauth.READ})
    assert 'name="changes"' not in read_only.text


def test_signing_in_half_way_comes_back_to_the_question(client):
    r = client.get("/oauth/authorize", params=ASK)
    assert r.headers["location"].startswith("/login?notice=")
    with patch("web.sso_mock.complete", return_value={"approved": True}):
        back = client.get("/auth/callback").headers["location"]
    assert back.startswith("/oauth/authorize?")
    assert {k: v[0] for k, v in parse_qs(urlsplit(back).query).items()} == ASK
    with patch("web.sso_mock.complete", return_value={"approved": False}):
        assert client.get("/auth/callback").headers["location"] == "/pending"


def test_an_older_question_does_not_come_back_instead(client):
    client.get("/oauth/authorize", params=ASK)
    client.get("/oauth/authorize", params={**ASK, "state": "x" * 2000})
    with patch("web.sso_mock.complete", return_value={"approved": True}):
        assert client.get("/auth/callback").headers["location"] == "/"


def ticket(client, **change):
    text = client.get("/oauth/authorize", params={**ASK, **change}).text
    return text.split('name="ticket" value="')[1].split('"')[0]


def test_only_the_person_who_was_asked_can_say_yes(signed_in, monkeypatch):
    with patch("web.oauth.connections.start") as start:
        assert signed_in.post("/oauth/authorize", data={"decision": "allow"}).status_code == 400
        held = ticket(signed_in)
        other = {"sub": "mock|admin", "email": "", "name": "", "role": "admin", "mode": "mock",
                 "approved": True}
        monkeypatch.setattr("web.auth.account", lambda request: other)
        assert signed_in.post("/oauth/authorize", data={
            "decision": "allow", "ticket": held}).status_code == 400
        start.assert_not_called()


@pytest.mark.parametrize("scope, ticked, can_write", [
    (None, "", False), (None, "1", True), (oauth.READ, "1", False), (oauth.SCOPES, "1", True),
])
def test_changes_need_the_tick_and_the_request(signed_in, scope, ticked, can_write):
    held = ticket(signed_in, **({"scope": scope} if scope else {}))
    with patch("web.oauth.connections.start", return_value="the-code") as start:
        r = signed_in.post("/oauth/authorize", data={
            "decision": "allow", "ticket": held, "changes": ticked})
    assert start.call_args.args[3] is can_write
    assert answer(r) == {"code": "the-code", "state": "s-1", "iss": "http://testserver"}


def test_saying_no(signed_in):
    r = signed_in.post("/oauth/authorize", data={"ticket": ticket(signed_in), "decision": "cancel"})
    assert answer(r)["error"] == "access_denied"


# ── any app at all ───────────────────────────────────────────────────────


GEMINI = {"client_name": "Google", "token_endpoint_auth_method": "client_secret_post",
          "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
          "redirect_uris": [
              f"https://oauth-redirect{kind}.googleusercontent.com/{part}/user_bound_custom-mcp-1"
              for kind in ("", "-sandbox", "-test") for part in "ra"]}


def register(client, **body):
    return client.post("/oauth/register", json=body)


def test_an_app_registers_and_is_shown_as_a_stranger(signed_in):
    r = register(signed_in, client_name="Claude", token_endpoint_auth_method="none", scope="",
                 redirect_uris=["http://localhost:7777/oauth/callback"])
    app_, back = r.json(), "http://localhost:51000/oauth/callback"
    assert r.status_code == 201 and "client_secret" not in app_ and None not in app_.values()
    page = signed_in.get("/oauth/authorize", params={
        **ASK, "client_id": app_["client_id"], "redirect_uri": back}).text
    assert "Connect “Claude”?" in page and "cannot vouch" in page and "only what it calls" in page
    assert "a program on this computer" in page and "localhost:51000" in page
    r = signed_in.get("/oauth/authorize", params={
        **ASK, "client_id": app_["client_id"], "redirect_uri": back + "2"})
    assert r.status_code == 400 and "never registered" in r.text


def test_gemini_registers_all_six_addresses_and_gets_a_secret(client):
    r = register(client, **GEMINI).json()
    assert r["redirect_uris"] == GEMINI["redirect_uris"] and r["client_secret_expires_at"] == 0
    assert oauth_clients.proves(r["client_id"], r["client_secret"])
    assert not oauth_clients.proves(r["client_id"], "")
    assert not oauth_clients.proves(r["client_id"], "é")
    other = register(client, **{**GEMINI, "client_name": "Other"}).json()
    assert not oauth_clients.proves(r["client_id"], other["client_secret"])
    # Anyone can read an id and register the same thing. It must not be the same.
    twin = register(client, **GEMINI).json()
    assert twin["client_id"] != r["client_id"] and twin["client_secret"] != r["client_secret"]


@pytest.mark.parametrize("body, error", [
    ({}, "invalid_redirect_uri"),
    ({"redirect_uris": "https://a.example/cb"}, "invalid_redirect_uri"),
    ({"redirect_uris": ["javascript:alert(1)", "http://a.example/cb", 5, None, {}]},
     "invalid_redirect_uri"),
    ({"redirect_uris": [f"https://a.example/{i}" for i in range(50)]}, "invalid_redirect_uri"),
    ({"redirect_uris": ["https://a.example/cb"], "grant_types": 5}, "invalid_client_metadata"),
    ({"redirect_uris": ["https://a.example/cb"], "grant_types": ["password"]},
     "invalid_client_metadata"),
    ({"redirect_uris": ["https://a.example/cb"], "token_endpoint_auth_method": ["none"]},
     "invalid_client_metadata"),
])
def test_an_unusable_registration_is_refused(client, body, error):
    r = register(client, **body)
    assert (r.status_code, r.json()) == (400, {"error": error})


@pytest.mark.parametrize("content", [b"[]", b"null", b"", b"{", b"[" * 5000, b"\xff"])
def test_a_registration_that_is_not_one(client, content):
    r = client.post("/oauth/register", content=content,
                    headers={"content-type": "application/json"})
    assert r.json() == {"error": "invalid_client_metadata"}


def test_one_bad_address_does_not_cost_an_app_the_good_ones(client):
    cursor = "cursor://anysphere.cursor-mcp/oauth/callback"
    r = register(client, redirect_uris=["weird://x", cursor, "https://a.example/cb"])
    assert r.json()["redirect_uris"] == [cursor, "https://a.example/cb"]
    assert r.json()["token_endpoint_auth_method"] == "client_secret_basic"      # RFC 7591


@pytest.mark.parametrize("uri", [
    "https://a.example@evil.example/", "https://evil.example\\@a.example/", "https://a.example/#x",
    "https://127.0.0.1/cb", "https://[::1]/cb", "https://localhost/cb", "http://localhost.evil.io/",
    "http://127.0.0.1@evil.example/", "data:text/html,x", "https://a.example/\ncb", "//a.example",
    "HTTPS://a.example/", "https://cIaude.ai/cb",
    "https://" + "a." * 60 + "example/", "https://a.example:99999/",
    "https://аpple.com/", "cursor://other/x", "",
])
def test_addresses_that_are_never_returned_to(uri):
    assert not oauth_clients.allowed_address(uri)


_read = oauth_clients._read_document       # before the fixture replaces it
ZED = "https://zed.dev/oauth/client-metadata.json"
NEW = "https://new.example/app.json"


def test_an_app_is_known_by_its_document(signed_in, documents):
    for url in (ZED, NEW):
        documents.pages[url] = {
            "client_id": url, "client_name": "Claude\u202e\n<b>", "grant_types": [
                "authorization_code", "urn:ietf:params:oauth:grant-type:device_code"],
            "redirect_uris": ["http://127.0.0.1/callback"],
            "token_endpoint_auth_method": "private_key_jwt",
            "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"]}
    ask = {**ASK, "redirect_uri": "http://127.0.0.1:4242/callback"}
    zed = signed_in.get("/oauth/authorize", params={**ask, "client_id": ZED}).text
    assert "Connect Zed?" in zed and "cannot vouch" not in zed
    new = signed_in.get("/oauth/authorize", params={**ask, "client_id": NEW}).text
    assert "Connect “Claude b”?" in new and "It comes from new.example" in new
    assert "\u202e" not in new


@pytest.mark.parametrize("name, shown", [
    ("Claude”? Checked by PitStop. “Claude", "Claude Checked by PitStop. Claude"),
    ("\u3164", "Unnamed app"), ("  ", "Unnamed app"), ("\ud800", "Unnamed app"), (5, "Unnamed app"),
    ("Café बिल (2.0)", "Cafe (2.0)"), ("x" * 500, "x" * 60),
    # Letters that look like closing quotation marks and a question mark.
    ("Claude\u02ee\u0294 Checked by PitStop. \u02baClaude", "Claude Checked by PitStop. Claude"),
    ("\ufe0f", "Unnamed app"), ("\U000e0100", "Unnamed app"), ("Claude" + "\u20dd" * 54, "Claude"),
    ("...", "Unnamed app"), ("Gemini CLI MCP Client", "Gemini CLI MCP Client"),
])
def test_a_name_stays_in_its_quotation_marks(name, shown):
    r = oauth_clients.register({"client_name": name, "redirect_uris": ["https://a.example/"]})
    assert r["client_name"] == shown


def test_the_connections_page_names_every_address():
    hosts = ["claude.ai", "claude.com", "chatgpt.com", "evil.example"]
    made = oauth_clients.register({"client_name": "Claude", "redirect_uris": [
        f"https://{h}/cb" for h in hosts]})
    assert oauth_clients.label(made["client_id"]) == ("“Claude”", ", ".join(hosts))


def test_a_slow_site_is_given_up_on(monkeypatch):
    async def forever(*_):
        await asyncio.sleep(60)

    monkeypatch.setattr(oauth_clients, "_fetch", forever)
    monkeypatch.setattr(oauth_clients, "_DOCUMENT_SECONDS", 0.05)
    monkeypatch.setattr(oauth_clients, "_public_address", lambda host: "8.8.8.8")
    with pytest.raises(oauth_clients.Refused, match="too long"):
        _read(NEW)


@pytest.mark.parametrize("path", ["/mcp", "/oauth/token", "/oauth/register",
                                  "/.well-known/oauth-authorization-server"])
def test_an_app_in_a_web_page_may_call(client, path):
    asked = {"origin": "https://app.example", "access-control-request-method": "POST"}
    r = client.options(path, headers=asked)
    assert r.status_code == 204 and "Authorization" in r.headers["access-control-allow-headers"]
    r = client.get(path, headers={"origin": "https://app.example"})
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers
    assert "access-control-allow-origin" not in client.get(
        "/oauth/authorize", headers={"origin": "https://app.example"}).headers


def test_a_value_left_empty_counts_as_left_out(signed_in):
    page = signed_in.get("/oauth/authorize", params={**ASK, "resource": "", "scope": ""})
    assert "Connect Claude?" in page.text


@pytest.mark.parametrize("state", ["x" * 1200, "\x01" * 440, "é" * 300, "x" * 3000])
def test_a_long_request_leaves_room_to_sign_in(client, state):
    client.get("/oauth/authorize", params={**ASK, "state": state})
    for _ in range(4):
        client.post("/login")
        assert len(client.cookies.get("session", "")) < 3600


@pytest.mark.parametrize("change", [
    {"client_id": ZED}, {"redirect_uris": ["https://new.example/other"]}, {"redirect_uris": None},
    {"client_secret": "x"}, {"token_endpoint_auth_method": "client_secret_post"},
    {"grant_types": ["client_credentials"]}, {"response_types": ["token"]},
])
def test_a_document_that_does_not_fit_is_refused(signed_in, documents, change):
    documents.pages[NEW] = {"client_id": NEW, "redirect_uris": [CALLBACK], **change}
    r = signed_in.get("/oauth/authorize", params={**ASK, "client_id": NEW})
    assert r.status_code == 400 and "Allow" not in r.text and "location" not in r.headers


def test_a_stranger_cannot_make_the_server_fetch_anything(client, documents):
    r = client.get("/oauth/authorize", params={**ASK, "client_id": NEW})
    assert r.headers["location"].startswith("/login?notice=Sign+in+to+connect+an+app")
    client.post("/oauth/token", data={"client_id": NEW, "grant_type": "authorization_code"})
    client.post("/oauth/revoke", data={"client_id": NEW, "token": "x"})
    documents.assert_not_called()


def test_a_faulty_request_from_a_stranger_forwards_nobody(signed_in):
    made = register(signed_in, redirect_uris=["https://evil.example/"]).json()
    r = signed_in.get("/oauth/authorize", params={
        **ASK, "client_id": made["client_id"], "redirect_uri": "https://evil.example/",
        "response_type": "token"})
    assert r.status_code == 400 and "location" not in r.headers


@pytest.mark.parametrize("client_id", [
    "http://a.example/x", "https://a.example", "https://a.example/", "https://a.example:8443/x",
    "https://a.example/x?y=1", "https://a.example/a/../x", "https://a.example/%2e%2e/x",
    "https://10.0.0.1/x", "https://localhost/x", "https://u@a.example/x", "app_forged", "",
])
def test_client_ids_that_mean_nothing(client_id):
    assert not oauth_clients.looks_real(client_id)


@pytest.mark.parametrize("found", [
    ["10.0.0.1"], ["127.0.0.1"], ["169.254.169.254"], ["8.8.8.8", "192.168.1.1"], ["::1"],
    ["fd00::1"], ["::ffff:10.0.0.1"], ["64:ff9b::a00:1"], ["2002:a00:1::"], ["100.64.0.1"],
    ["fe80::1%en0"], ["224.0.0.1"], ["0.0.0.0"],
])
def test_a_name_that_points_inside_is_not_fetched(found):
    answer_ = [(0, 0, 0, "", (a, 443)) for a in found]
    with patch("web.oauth_clients.socket.getaddrinfo", return_value=answer_):
        with pytest.raises(oauth_clients.Refused):
            oauth_clients._public_address("a.example")


def test_a_client_may_say_the_same_thing_twice(signed_in, client):
    twice = {**ASK, "resource": [ASK["resource"]] * 2}
    assert "Connect Claude?" in signed_in.get("/oauth/authorize", params=twice).text
    with patch("web.oauth.connections.refresh", return_value=None):
        r = client.post("/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": "x", "client_id": CLAUDE,
            "resource": [ASK["resource"]] * 2})
    assert r.json() == {"error": "invalid_grant"}


def test_a_secret_may_come_in_the_header(client):
    made = register(client, redirect_uris=["https://a.example/cb"]).json()
    form = {"grant_type": "refresh_token", "refresh_token": "x"}
    with patch("web.oauth.connections.refresh", return_value=None) as refresh:
        r = client.post("/oauth/token", data=form, auth=(made["client_id"], made["client_secret"]))
        assert r.json() == {"error": "invalid_grant"}
        assert refresh.call_args.kwargs == {"rotate": False}
        r = client.post("/oauth/token", data=form, auth=(made["client_id"], "wrong"))
    assert (r.status_code, r.json()) == (401, {"error": "invalid_client"})
    assert r.headers["www-authenticate"].startswith("Basic")
    r = client.post("/oauth/token", data=form, headers={"authorization": "Basic !!"})
    assert r.json() == {"error": "invalid_request"}


# ── before the migration, and when the database is away ──────────────────


def test_before_the_migration_it_explains(signed_in):
    held = ticket(signed_in)
    with patch("db.connections._conn", side_effect=psycopg2.errors.UndefinedTable()), \
         patch("web.app.db.count_pending_web_users", return_value=0):
        assert "Not set up yet" in signed_in.get("/connections").text
        r = signed_in.post("/oauth/authorize", data={"ticket": held, "decision": "allow"})
        assert r.status_code == 503 and "not set up yet" in r.text
        r = signed_in.post("/mcp", headers={"authorization": "Bearer pitstop_access_x"})
        assert r.status_code == 503


def test_token_requests_are_checked_before_the_database(client):
    good = {"grant_type": "refresh_token", "refresh_token": "x", "client_id": CLAUDE}

    def error(**kwargs):
        r = client.post("/oauth/token", **kwargs)
        assert r.headers["cache-control"] == "no-store"
        return r.status_code, r.json()["error"]

    with patch("web.oauth.connections._conn", side_effect=AssertionError("asked"), create=True):
        assert error(json=good) == (400, "invalid_request")
        assert error(data={**good, "client_id": "x"}) == (401, "invalid_client")
        assert error(data={**good, "grant_type": "password"}) == (400, "unsupported_grant_type")
        assert error(data={**good, "resource": "https://x.example"}) == (400, "invalid_target")
        assert error(data={**good, "pad": "x" * 9000}) == (400, "invalid_request")
        assert error(content="client_id=a&client_id=b", headers={
            "content-type": "application/x-www-form-urlencoded"}) == (400, "invalid_request")
        assert error(content=b"a=\xff\xfe", headers={
            "content-type": "application/x-www-form-urlencoded"}) == (400, "invalid_request")
    with patch("web.oauth.connections.refresh", side_effect=psycopg2.OperationalError("secret")):
        assert error(data=good) == (503, "temporarily_unavailable")


# ── the tools ────────────────────────────────────────────────────────────


def tools(can_write):
    return {t.name: t for t in asyncio.run(mcp_server._server(can_write).list_tools())}


def test_reading_and_changing_are_separate_servers():
    reading, all_of_them = tools(False), tools(True)
    assert all(t.annotations.read_only_hint for t in reading.values())
    assert set(all_of_them) - set(reading) == {
        "renew_document", "pause_reminders", "resume_reminders", "add_cost"}
    for tool in all_of_them.values():       # nobody lets the model say who it is
        assert not {"who", "_who", "ctx"} & set(tool.input_schema["properties"])
        assert all("description" in p or "enum" in p or "$ref" in p
                   for p in tool.input_schema["properties"].values()), tool.name


def test_a_failure_tells_the_model_nothing(caplog):
    def broken(_who):
        raise psycopg2.OperationalError("host=secret-host password=hunter2")

    with pytest.raises(Exception) as caught:
        mcp_server._run(broken, "mcp:x", {})
    assert "secret" not in str(caught.value) and "secret" not in caplog.text
    assert "OperationalError" in caplog.text


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), -5.0, 1e12, 1.005])
def test_impossible_amounts_are_refused(amount):
    with pytest.raises(mcp_server.Refused):
        mcp_server._amount(amount)


def test_keys_are_only_ever_stored_as_hashes():
    class Cursor:
        saved = ()

        def execute(self, _sql, values):
            self.saved = values

    cur = Cursor()
    secret = connections._issue(cur, "id", "access", connections.ACCESS_LIFE)
    assert secret.startswith("pitstop_access_") and secret not in map(str, cur.saved)
