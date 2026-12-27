"""Connecting an assistant: the parts that need no database."""

import asyncio
import base64
import hashlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import psycopg2
import pytest
from fastapi.testclient import TestClient

from db import connections
from web import mcp_server, oauth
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


def test_other_web_pages_cannot_call_it(client):
    assert client.post("/mcp", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/mcp", headers={"origin": "https://claude.ai"}).status_code == 401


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
