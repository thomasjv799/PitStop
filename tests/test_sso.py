"""Single sign-on: the dummy provider's round trip, and which claims a real
provider has to make before an address is trusted. Accounts live in a dict."""

import base64
import json
import re
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from web import sso_mock
from web.app import app
from web.config import GOOGLE_ISSUER, settings


@pytest.fixture
def accounts():
    """web_users, seeded the way scripts/seed_demo.py leaves it."""
    def row(subject, role, approved):
        return {"subject": subject, "email": f"{role}@demo.example", "name": role,
                "role": role, "approved_at": datetime.now() if approved else None}

    rows = {"mock|admin": row("mock|admin", "admin", True),
            "mock|member": row("mock|member", "member", True),
            "g-1": row("g-1", "member", True)}

    def upsert(subject, email, name, bootstrap_admin=False):
        known = rows.setdefault(subject, {
            "subject": subject, "role": "admin" if bootstrap_admin else "member",
            "approved_at": datetime.now() if bootstrap_admin else None})
        known.update(email=email, name=name)
        return known

    with patch("web.auth.db.upsert_web_user", side_effect=upsert), \
         patch("web.auth.db.get_web_user", side_effect=rows.get), \
         patch("web.app.db.count_pending_web_users", return_value=0), \
         patch("web.app.db.get_all_vehicles_with_expiry", return_value=[]), \
         patch("web.app.db.get_active_snoozes", return_value=[]), \
         patch("web.app.db.get_reminder_counts", return_value=[]):
        yield rows


@pytest.fixture
def mock_mode(monkeypatch, accounts):
    monkeypatch.setattr(settings, "auth_mode", "mock")
    monkeypatch.setattr(settings, "allow_mock_sso", True)
    monkeypatch.setattr(settings, "session_secret_explicit", True)
    monkeypatch.setattr(settings, "config_errors", [])
    return accounts


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


def query(response):
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def start(client, email=""):
    r = client.post("/login", data={"email": email})
    assert r.status_code == 303 and r.headers["location"].startswith("/sso/mock?")
    return query(r)


def choose(client, choice="admin", **form):
    """As far as the callback URL, without following it."""
    r = client.post("/sso/mock", data={**start(client), "choice": choice, **form})
    assert r.status_code == 303, r.text
    return r.headers["location"]


def assert_refused(client, response, words="valid"):
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login?error=")
    assert words in client.get(response.headers["location"]).text
    assert client.get("/fleet").headers["location"] == "/login"


# ── the round trip ───────────────────────────────────────────────────────


@pytest.mark.parametrize("persona, lands, people_page", [
    ("admin", "/", 200), ("member", "/", 303), ("new-starter", "/pending", 303),
])
def test_each_demo_identity_ends_up_where_it_should(
        client, mock_mode, persona, lands, people_page):
    r = client.get(choose(client, persona))
    assert r.headers["location"] == lands
    page = client.get(lands)
    assert page.status_code == 200 and "Demo sign-on" in page.text
    with patch("web.app.db.list_web_users", return_value=[]), \
         patch("web.app.db.list_notification_recipients", return_value=[]):
        assert client.get("/admin/users").status_code == people_page


def test_the_provider_page_cannot_pass_for_a_real_one(client, mock_mode):
    page = client.get("/sso/mock?" + urlencode(start(client, "asha@demo.example"))).text
    assert "simulation" in page
    assert 'type="password"' not in page
    assert "asha@demo.example" in page          # what was typed carries over


def test_the_typed_address_stays_out_of_every_url(client, mock_mode):
    r = client.post("/login", data={"email": "asha@demo.example"})
    assert "asha" not in r.headers["location"]
    location = choose(client, "other", name="Asha", email="asha@demo.example")
    assert "asha" not in location and "YXNoYU" not in location


def test_a_made_up_person_waits_for_approval(client, mock_mode):
    r = client.get(choose(client, "other", name="Asha", email="Asha@Demo.example"))
    assert r.headers["location"] == "/pending"
    assert "asha@demo.example" in client.get("/pending").text


def test_checking_again_says_it_looked(client, mock_mode):
    client.get(choose(client, "new-starter"))
    first = client.get("/pending").text
    again = re.search(r'href="(/pending[^"]*)"', first)[1]
    assert "Not approved yet" not in first
    assert "Not approved yet" in client.get(again).text
    assert 'action="/logout"' in first


@pytest.mark.parametrize("form", [
    {"name": "", "email": "a@demo.example"}, {"name": "A", "email": "nope"}, {},
    {"choice": "mock|admin"},
])
def test_an_unusable_made_up_person_is_a_field_error(client, mock_mode, form):
    r = client.post("/sso/mock", data={"choice": "other", **start(client), **form})
    assert r.status_code == 400 and "field-error" in r.text


def test_the_owner_address_makes_nobody_an_administrator(client, mock_mode, monkeypatch):
    monkeypatch.setattr(settings, "admin_email", "owner@demo.example")
    r = client.get(choose(client, "other", name="Not them", email="owner@demo.example"))
    assert r.headers["location"] == "/pending"


def test_typing_a_seeded_address_does_not_take_over_that_account(client, mock_mode):
    r = client.get(choose(client, "other", name="admin", email="admin@demo.example"))
    assert r.headers["location"] == "/pending"
    assert mock_mode["mock|admin"]["role"] == "admin"


# ── responses that must not work ─────────────────────────────────────────


def test_cancel_says_so_without_an_error(client, mock_mode):
    r = client.get(choose(client, "cancel"))
    page = client.get(r.headers["location"])
    assert "Sign-in was cancelled." in page.text and "flash-error" not in page.text


def test_a_response_cannot_be_replayed(client, mock_mode):
    location = choose(client, "admin")
    assert client.get(location).headers["location"] == "/"
    client.post("/logout")
    assert_refused(client, client.get(location))


@pytest.mark.parametrize("change", [
    {"code": "tampered"}, {"code": None}, {"code": "é.ü.ñ"},
    {"state": "someone-elses"}, {"state": None}, {"state": "é"},
    {"code": None, "error": "server_error"}, {"code": None, "state": None},
])
def test_a_changed_response_is_refused(client, mock_mode, change):
    params = parse_qs(urlsplit(choose(client, "admin")).query)
    params = {k: v[0] for k, v in params.items()} | change
    url = "/auth/callback?" + urlencode({k: v for k, v in params.items() if v})
    assert_refused(client, client.get(url))


def test_an_expired_code_is_refused(client, mock_mode, monkeypatch):
    location = choose(client, "admin")
    monkeypatch.setattr(sso_mock, "CODE_MAX_AGE", -1)
    assert_refused(client, client.get(location), "expired")


def test_a_code_from_another_attempt_is_refused(client, mock_mode):
    old = parse_qs(urlsplit(choose(client, "admin")).query)["code"][0]
    new = parse_qs(urlsplit(choose(client, "member")).query)["state"][0]
    assert_refused(client, client.get("/auth/callback?" + urlencode({"code": old, "state": new})))


def test_a_code_used_in_another_browser_is_refused(client, mock_mode):
    location = choose(client, "admin")
    other = TestClient(app, follow_redirects=False)
    assert_refused(other, other.get(location))


def test_the_provider_page_needs_a_sign_in_to_belong_to(client, mock_mode):
    assert client.get("/sso/mock").headers["location"].startswith("/login?error=")


# ── staying shut ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("attribute, value", [
    ("auth_mode", "dev"), ("auth_mode", "google"), ("auth_mode", "oidc"),
    ("allow_mock_sso", False), ("session_secret_explicit", False),
])
def test_the_routes_do_not_exist_unless_the_mode_is_on(
        client, mock_mode, monkeypatch, attribute, value):
    monkeypatch.setattr(settings, attribute, value)
    assert client.get("/sso/mock?state=a&nonce=b").status_code == 404
    assert client.post("/sso/mock", data={"choice": "admin"}).status_code == 404


def test_the_routes_do_not_exist_on_a_serverless_host(client, mock_mode, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    assert client.get("/sso/mock?state=a&nonce=b").status_code == 404
    assert client.post("/login").status_code == 404


def test_an_unknown_mode_never_falls_through_to_the_dev_sign_in(client, accounts, monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "gogle")
    assert client.post("/login").status_code == 404
    assert "<button" not in client.get("/login").text
    assert client.get("/fleet").headers["location"] == "/login"


# ── sessions and a change of mode ────────────────────────────────────────


@pytest.mark.parametrize("new_mode", ["google", "oidc", "mock"])
def test_a_dev_session_ends_when_the_mode_changes(client, accounts, monkeypatch, new_mode):
    client.post("/login")
    assert client.get("/fleet").status_code == 200
    monkeypatch.setattr(settings, "auth_mode", new_mode)
    assert client.get("/fleet").headers["location"] == "/login"
    assert client.get("/login").status_code == 200      # and does not loop


@pytest.mark.parametrize("new_mode", ["google", "oidc", "dev"])
def test_a_demo_session_ends_when_the_mode_changes(client, mock_mode, monkeypatch, new_mode):
    client.get(choose(client, "admin"))
    assert client.get("/fleet").status_code == 200
    monkeypatch.setattr(settings, "auth_mode", new_mode)
    assert client.get("/fleet").headers["location"] == "/login"
    assert client.get("/login").status_code == 200


def test_an_existing_google_session_still_works(client, accounts, monkeypatch):
    """The cookie is built by hand: it stands for one issued before this."""
    monkeypatch.setattr(settings, "auth_mode", "google")
    user = {"sub": "g-1", "name": "Asha", "email": "a@demo.example", "mode": "google"}
    data = base64.b64encode(json.dumps({"user": user}).encode())
    client.cookies.set("session", TimestampSigner(settings.session_secret).sign(data).decode())
    assert client.get("/fleet").status_code == 200


# ── real providers ───────────────────────────────────────────────────────


OWNER = "owner@demo.example"


@pytest.fixture
def provider(client, accounts, monkeypatch):
    """Sign in through a real-provider mode with whatever claims it returns."""
    monkeypatch.setattr(settings, "auth_mode", "oidc")
    monkeypatch.setattr(settings, "admin_email", OWNER)

    def sign_in(claims, issuer="https://id.example.com", userinfo=None):
        monkeypatch.setattr(settings, "oidc_issuer", issuer)
        idp = MagicMock()
        idp.authorize_access_token = AsyncMock(return_value={"userinfo": claims})
        idp.userinfo = AsyncMock(
            **({"return_value": userinfo} if userinfo else {"side_effect": RuntimeError("no")}))
        with patch("web.auth.oauth") as registry:
            registry.return_value.create_client.return_value = idp
            return client.get("/auth/callback?code=c&state=s").headers["location"]
    return sign_in


@pytest.mark.parametrize("issuer, claim, lands", [
    (GOOGLE_ISSUER, {}, "/"),
    (GOOGLE_ISSUER, {"email_verified": True}, "/"),
    (GOOGLE_ISSUER, {"email_verified": False}, "/pending"),
    ("https://id.example.com", {}, "/pending"),
    ("https://id.example.com", {"email_verified": True}, "/"),
    ("https://id.example.com", {"email_verified": "true"}, "/"),
    ("https://id.example.com", {"email_verified": "false"}, "/pending"),
    ("https://id.example.com", {"email_verified": 1}, "/pending"),
    ("https://id.example.com", {"email_verified": None}, "/pending"),
])
def test_the_owner_address_counts_only_when_verified(provider, issuer, claim, lands):
    assert provider({"sub": "new", "email": OWNER, **claim}, issuer) == lands


def test_an_address_missing_from_the_token_is_read_from_userinfo(provider):
    full = {"sub": "new", "email": OWNER, "email_verified": True}
    assert provider({"sub": "new"}, userinfo=full) == "/"


@pytest.mark.parametrize("claim, userinfo, lands", [
    ({}, {"sub": "new", "email": OWNER, "email_verified": True}, "/"),
    ({}, {"sub": "new", "email": OWNER}, "/pending"),              # Entra ID
    ({}, {"sub": "other", "email": OWNER, "email_verified": True}, "/pending"),
    ({"email_verified": False},
     {"sub": "new", "email": OWNER, "email_verified": True}, "/pending"),
])
def test_a_token_that_does_not_say_verified_is_checked_with_userinfo(
        provider, claim, userinfo, lands):
    assert provider({"sub": "new", "email": OWNER, **claim}, userinfo=userinfo) == lands


def test_userinfo_about_somebody_else_is_ignored(provider):
    other = {"sub": "other", "email": OWNER, "email_verified": True}
    assert provider({"sub": "new"}, userinfo=other) == "/pending"


def test_userinfo_failing_does_not_stop_the_sign_in(provider):
    assert provider({"sub": "new"}) == "/pending"


def test_a_real_provider_cannot_speak_for_a_demo_account(provider):
    assert provider({"sub": "mock|admin", "email": "x@demo.example"}).startswith("/login?error=")
