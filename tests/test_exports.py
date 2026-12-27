"""The calendar feed and the CSV: who may read them, and what is in them."""

import csv
import io
import logging
import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from db import client as db
from web import exports, pages
from web.app import app
from web.config import settings

TODAY = pages.today()
FIELDS = ("insurance_valid_until", "pucc_valid_until", "fitness_valid_until",
          "mv_tax_valid_until", "permit_valid_until")


def vehicle(vid=1, nickname="City Hatch", reg="XX00AA1001", **values):
    return {"id": vid, "nickname": nickname, "registration_number": reg,
            "owner_name": "Asha Menon", "status": "ACTIVE",
            "registration_date": date(2020, 1, 2), "insurance_policy_no": "POL-77",
            **dict.fromkeys(FIELDS), **values}


@pytest.fixture
def world():
    """Vehicles, snoozes and accounts the tests can change as they go."""
    data = {
        "vehicles": [vehicle(insurance_valid_until=TODAY + timedelta(days=5))],
        "archived": [vehicle(9, "Old Van", "XX00ZZ9009", status="ARCHIVED",
                             pucc_valid_until=TODAY)],
        "snoozes": [],
        "users": {"g-1": {"email": "asha@demo.example", "name": "Asha", "role": "member",
                          "approved_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}},
    }
    with patch("web.exports.db.get_all_vehicles_with_expiry",
               side_effect=lambda **k: data["vehicles"]), \
         patch("web.exports.db.get_archived_vehicles", side_effect=lambda: data["archived"]), \
         patch("web.exports.db.get_active_snoozes", side_effect=lambda: data["snoozes"]), \
         patch("web.exports.db.get_reminder_counts", return_value=[]), \
         patch("web.exports.db.get_last_sweep", return_value=None), \
         patch("web.exports.db.get_web_user", side_effect=data["users"].get):
        yield data


@pytest.fixture
def client(world):
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def signed_in(client):
    client.post("/login")
    return client


def link_on(page):
    return urlsplit(re.search(r'value="(http[^"]+\.ics)"', page.text)[1]).path


def google(monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "google")


def person(world, sub="g-1"):
    """The link /calendar would give this account now."""
    return f"/calendar/{exports.feed_token({'sub': sub, **world['users'][sub]})}.ics"


def unfolded(text):
    return text.replace("\r\n ", "").split("\r\n")


def lines_of(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return unfolded(response.content.decode())


# ── who can read the feed ────────────────────────────────────────────────


def test_the_link_on_the_page_opens_without_signing_in(signed_in):
    page = signed_in.get("/calendar")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "webcal://testserver/calendar/" in page.text
    feed = TestClient(app).get(link_on(page))
    assert feed.status_code == 200
    assert feed.headers["content-type"] == "text/calendar; charset=utf-8"
    assert "private" in feed.headers["cache-control"]


def test_every_bad_link_looks_like_a_page_that_does_not_exist(client, world, monkeypatch):
    google(monkeypatch)
    good = person(world)
    assert client.get(good).status_code == 200

    world["users"]["waiting"] = {**world["users"]["g-1"], "approved_at": None}
    removed = exports.feed_token({"sub": "gone", "approved_at": datetime.now()})
    never = client.get("/no-such-page")
    # The first character of the signature: the last one has bits that are
    # ignored, so changing it can leave the link valid.
    signed = good.rindex(".", 0, -4) + 1
    tampered = good[:signed] + ("A" if good[signed] != "A" else "B") + good[signed + 1:]
    for path in (tampered,
                 "/calendar/nonsense.ics", "/calendar/a.b.c.ics",
                 person(world, "waiting"), f"/calendar/{removed}.ics"):
        response = client.get(path)
        assert (response.status_code, response.content) == (404, never.content)
        assert dict(response.headers) == dict(never.headers)


def test_revoking_ends_the_link_and_approving_again_makes_a_new_one(client, world, monkeypatch):
    google(monkeypatch)
    old = person(world)
    account = world["users"]["g-1"]
    account["approved_at"] = None
    assert client.get(old).status_code == 404
    account["approved_at"] = datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert client.get(old).status_code == 404
    assert client.get(person(world)).status_code == 200


@pytest.mark.parametrize("minted, used", [
    ("dev", "google"), ("dev", "mock"), ("mock", "google"), ("google", "dev"), ("google", "oidc"),
])
def test_a_link_works_only_under_the_mode_that_made_it(client, world, monkeypatch, minted, used):
    monkeypatch.setattr(settings, "allow_mock_sso", True)
    monkeypatch.setattr(settings, "session_secret_explicit", True)
    world["users"][settings.dev_user] = world["users"]["g-1"]
    monkeypatch.setattr(settings, "auth_mode", minted)
    link = person(world, settings.dev_user)
    assert client.get(link).status_code == 200
    monkeypatch.setattr(settings, "auth_mode", used)
    assert client.get(link).status_code == 404


def test_a_dev_link_belongs_to_the_configured_dev_user(client, monkeypatch):
    token = exports.feed_token({"sub": "somebody-else"})
    assert client.get(f"/calendar/{token}.ics").status_code == 404


def test_a_session_cookie_is_not_a_link(signed_in):
    assert signed_in.get(f"/calendar/{signed_in.cookies['session']}.ics").status_code == 404


def test_the_link_uses_the_registered_address_behind_a_proxy(client, world, monkeypatch):
    google(monkeypatch)
    monkeypatch.setattr(settings, "oidc_redirect_uri", "https://pitstop.example/auth/callback")
    assert "URL:https://pitstop.example/vehicles/XX00AA1001" in lines_of(client, person(world))


# ── the link stays out of the logs ───────────────────────────────────────


def test_a_database_failure_does_not_log_or_explain(client, world, caplog):
    path = f"/calendar/{exports.feed_token({'sub': settings.dev_user})}.ics"
    with patch("web.exports.db.get_all_vehicles_with_expiry",
               side_effect=db.DatabaseUnavailable("host db.internal refused")):
        response = client.get(path)
    assert (response.status_code, response.content) == (503, b"")
    assert "calendar feed" in caplog.text
    assert path not in caplog.text and "db.internal" not in caplog.text


def test_the_access_log_does_not_hold_the_link(caplog):
    with caplog.at_level(logging.INFO, "uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET",
            "/calendar/secret.token.ics?x=1", "1.1", 200)
    assert "secret" not in caplog.text
    assert "GET /calendar/[link]?x=1 HTTP/1.1" in caplog.text


# ── what the feed says ───────────────────────────────────────────────────


@pytest.fixture
def feed():
    return f"/calendar/{exports.feed_token({'sub': settings.dev_user})}.ics"


def test_an_expiry_is_one_free_all_day_event(client, feed):
    lines = lines_of(client, feed)
    start = TODAY + timedelta(days=5)
    assert f"DTSTART;VALUE=DATE:{start:%Y%m%d}" in lines
    assert f"DTEND;VALUE=DATE:{start + timedelta(days=1):%Y%m%d}" in lines
    assert "SUMMARY:Insurance expires: City Hatch" in lines
    assert "TRANSP:TRANSPARENT" in lines
    assert lines.count("BEGIN:VEVENT") == 1
    assert "BEGIN:VALARM" not in lines


def test_renewing_or_reregistering_moves_the_event(client, world, feed):
    def uid():
        return [line for line in lines_of(client, feed) if line.startswith("UID:")]

    before = uid()
    world["vehicles"][0].update(insurance_valid_until=TODAY + timedelta(days=370),
                                registration_number="XX00AA2222", nickname="Renamed")
    assert uid() == before and len(before) == 1
    assert f"DTSTART;VALUE=DATE:{TODAY + timedelta(days=370):%Y%m%d}" in lines_of(client, feed)


def test_archived_vehicles_are_left_out_and_snoozed_ones_marked(client, world, feed):
    world["snoozes"].append({"vehicle_id": 1, "expiry_field": "insurance_valid_until",
                             "snoozed_until": None, "reason": "private reason",
                             "created_by": "web:somebody"})
    text = "\n".join(lines_of(client, feed))
    assert "SUMMARY:Insurance expires: City Hatch (snoozed)" in text
    for absent in ("Old Van", "private reason", "somebody", "Asha", "POL-77"):
        assert absent not in text


def test_awkward_names_stay_inside_their_line(client, world, feed):
    name = "Näme; with, back\\slash\r\nEND:VEVENT\x07 " + "വണ്ടി🚚" * 20
    world["vehicles"][0]["nickname"] = name
    raw = client.get(feed).content
    assert raw.endswith(b"\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b"") and b"\r" not in raw.replace(b"\r\n", b"")
    for line in raw.split(b"\r\n"):
        assert len(line) <= 75
        line.decode()                       # no character is cut in half
    lines = unfolded(raw.decode())
    assert lines.count("END:VEVENT") == 1
    summary = next(line for line in lines if line.startswith("SUMMARY:"))
    assert summary == ("SUMMARY:Insurance expires: Näme\\; with\\, back\\\\slash\\nEND:VEVENT "
                       + "വണ്ടി🚚" * 20)


def test_the_last_day_there_is_does_not_break_the_feed(client, world, feed):
    world["vehicles"][0]["permit_valid_until"] = date.max
    assert "DTSTART;VALUE=DATE:99991231" in lines_of(client, feed)


# ── the spreadsheet ──────────────────────────────────────────────────────


def rows_of(response):
    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline="")))


def test_csv_has_a_line_per_vehicle_with_dates_and_status(signed_in):
    response = signed_in.get("/fleet.csv")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="pitstop-fleet-{TODAY.isoformat()}.csv"')
    [row] = rows_of(response)
    assert row["Registration"] == "XX00AA1001"
    assert row["Policy no."] == "POL-77"
    assert row["Registered"] == "2020-01-02"
    assert row["Insurance expires"] == (TODAY + timedelta(days=5)).isoformat()
    assert row["Insurance status"] == "Due soon"
    assert (row["Permit expires"], row["Permit status"]) == ("", "Not recorded")


def test_csv_follows_the_fleet_page_scope(signed_in, world):
    world["vehicles"].append(vehicle(2, "Clear", "XX00AB2002",
                                     pucc_valid_until=TODAY + timedelta(days=300)))

    def names(scope):
        return {r["Nickname"] for r in rows_of(signed_in.get(f"/fleet.csv?scope={scope}"))}

    assert names("all") == names("nonsense") == {"City Hatch", "Clear"}
    assert names("attention") == {"City Hatch"}
    assert names("archived") == {"Old Van"}
    page = signed_in.get("/fleet?scope=attention").text
    assert 'href="/fleet.csv?scope=attention"' in page


@pytest.mark.parametrize("text", [
    "=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "  =1+1", "\n=1", "\u00a0=1", "＝1+1",
    "\u3000=1", "\u2003+1", "\u200e@A1",
])
def test_csv_cells_cannot_become_formulas(signed_in, world, text):
    world["vehicles"][0]["nickname"] = text
    assert rows_of(signed_in.get("/fleet.csv"))[0]["Nickname"] == f"'{text}"


def test_csv_leaves_ordinary_text_alone(signed_in, world):
    world["vehicles"][0]["nickname"] = 'Priya\'s "van", 2-door'
    assert rows_of(signed_in.get("/fleet.csv"))[0]["Nickname"] == 'Priya\'s "van", 2-door'


# ── the gate ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/calendar", "/fleet.csv"])
def test_only_approved_accounts_get_in(client, world, monkeypatch, path):
    assert client.get(path).headers["location"] == "/login"
    client.post("/login")
    assert client.get(path).status_code == 200
    monkeypatch.setattr("web.auth.current_user", lambda request: {"sub": "g-1", "mode": "google"})
    world["users"]["g-1"]["approved_at"] = None
    assert client.get(path).headers["location"] == "/pending"
