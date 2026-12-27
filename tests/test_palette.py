"""What the command palette is given, and who may have it. How it behaves is
checked in a browser."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from web import pages
from web.app import app

JSON = {"Accept": "application/json"}
TODAY = pages.today()


def vehicle(vid, nickname, reg, status="ACTIVE", pucc=None):
    return {"id": vid, "nickname": nickname, "registration_number": reg,
            "owner_name": "Asha Menon", "status": status, "pucc_valid_until": pucc}


FLEET = [vehicle(1, "Old", "XX00ZZ9009", "ARCHIVED", TODAY - timedelta(days=400)),
         vehicle(2, "<img src=x>", "XX00AA1001", pucc=TODAY + timedelta(days=5)),
         vehicle(3, None, "XX00AB2002", pucc=TODAY - timedelta(days=5))]


@pytest.fixture
def client():
    def every(include_archived=False):
        return [v for v in FLEET if include_archived or v["status"] != "ARCHIVED"]

    with patch("web.pages.db.get_all_vehicles_with_expiry", side_effect=every), \
         patch("web.pages.db.get_active_snoozes", return_value=[]), \
         patch("web.pages.db.get_reminder_counts", return_value=[]), \
         patch("web.pages.db.get_last_sweep", return_value=None):
        yield TestClient(app, follow_redirects=False)


def sign_in_as(monkeypatch, client, role, approved):
    client.post("/login")
    monkeypatch.setattr("web.auth.current_user", lambda request: {"sub": "g-1", "mode": "google"})
    monkeypatch.setattr("web.auth.db.get_web_user", lambda sub: {
        "email": "a@demo.example", "name": "A", "role": role,
        "approved_at": approved})
    monkeypatch.setattr("web.pages.db.count_pending_web_users", lambda: 0)


def test_nothing_without_approval(client, monkeypatch):
    assert client.get("/palette.json", headers=JSON).status_code == 401
    assert client.get("/palette.json").headers["location"] == "/login"
    sign_in_as(monkeypatch, client, "member", None)
    refused = client.get("/palette.json", headers=JSON)
    assert refused.status_code == 403 and "XX00" not in refused.text
    assert 'id="palette"' not in client.get("/pending").text


def test_vehicles_come_nearest_expiry_first_and_archived_last(client):
    client.post("/login")
    response = client.get("/palette.json", headers=JSON)
    assert response.headers["cache-control"] == "no-store"
    assert [(v["name"], v["status"]) for v in response.json()["vehicles"]] == [
        ("XX00AB2002", "overdue"), ("<img src=x>", "soon"), ("Old", "archived")]
    assert response.json()["vehicles"][0]["url"] == "/vehicles/XX00AB2002"


@pytest.mark.parametrize("role, sees_people", [("admin", True), ("member", False)])
def test_pages_are_the_ones_in_the_nav(client, monkeypatch, role, sees_people):
    sign_in_as(monkeypatch, client, role, "yes")
    urls = [p["url"] for p in client.get("/palette.json", headers=JSON).json()["pages"]]
    assert "/fleet" in urls
    assert ("/admin/users" in urls) is sees_people


def test_every_action_goes_somewhere(client):
    client.post("/login")
    actions = client.get("/palette.json", headers=JSON).json()["actions"]
    assert {"/vehicles/new", "/calendar", "/fleet.csv"} <= {a.get("url") for a in actions}
    for action in actions:
        if "url" in action:
            assert client.get(action["url"]).status_code == 200


def test_both_shells_have_a_button_that_opens_it(client):
    client.post("/login")
    page = client.get("/fleet").text
    assert page.count("data-palette-open") == 2
    assert 'id="fleet-search"' in page
