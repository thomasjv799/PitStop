"""A connected assistant from start to finish, against a real Postgres."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from db import client as db
from db import connections
from tests.test_db import database, execute  # noqa: F401  pylint: disable=unused-import
from tests.test_mcp import (  # noqa: F401  pylint: disable=unused-import
    ASK, CALLBACK, CLAUDE, CODE, VERIFIER, _mock_mode, answer, ticket,
)
from web.app import app
from web.pages import today

pytestmark = pytest.mark.integration

HEADERS = {"accept": "application/json, text/event-stream"}


@pytest.fixture(name="person")
def _person(mock_mode, execute):  # noqa: F811  pylint: disable=redefined-outer-name
    """A browser signed in as the demo member."""
    execute("DELETE FROM mcp_connections")
    execute("UPDATE web_users SET approved_at = now() WHERE subject = 'mock|member'")
    client = TestClient(app, follow_redirects=False)
    start = answer(client.post("/login"))
    client.get(client.post("/sso/mock", data={**start, "choice": "member"}).headers["location"])
    yield client
    execute("DELETE FROM mcp_connections")


def token(client, **form):
    return client.post("/oauth/token", data={"client_id": CLAUDE, **form})


def code_for(client, changes=""):
    r = client.post("/oauth/authorize", data={
        "ticket": ticket(client), "decision": "allow", "changes": changes})
    return answer(r)["code"]


def redeem(client, code_, **change):
    return token(client, **{"grant_type": "authorization_code", "code": code_,
                            "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **change})


def connect(client, changes=""):
    r = redeem(client, code_for(client, changes))
    assert r.status_code == 200, r.text
    return r.json()


def renew(client, refresh_token):
    return token(client, grant_type="refresh_token", refresh_token=refresh_token)


def rpc(keys, method, **params):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return TestClient(app).post("/mcp", json=body, headers={
        **HEADERS, "authorization": f"Bearer {keys['access_token']}",
        "mcp-protocol-version": "2025-06-18"})


def call(keys, tool, **arguments):
    result = rpc(keys, "tools/call", name=tool, arguments=arguments).json()["result"]
    if result.get("isError"):
        return result["content"][0]["text"]
    return result["structuredContent"]


# ── keys ─────────────────────────────────────────────────────────────────


def test_connecting_gives_a_key_that_reads(person):
    keys = connect(person)
    assert keys["scope"] == "fleet:read" and keys["expires_in"] == 3600
    names = {t["name"] for t in rpc(keys, "tools/list").json()["result"]["tools"]}
    assert "whats_due" in names and "renew_document" not in names
    assert call(keys, "whats_due")["vehicles"] > 0
    page = person.get("/connections").text
    assert "Claude</h2>" in page and "Can see your fleet." in page


def test_without_the_tick_a_change_is_not_possible(person, execute):  # noqa: F811
    keys = connect(person)
    before = execute("SELECT id, insurance_valid_until FROM vehicles ORDER BY id")
    reg = db.get_all_vehicles_with_expiry()[0]["registration_number"]
    r = rpc(keys, "tools/call", name="renew_document", arguments={
        "registration": reg, "document": "insurance", "new_expiry_date": "2030-01-01"}).json()
    assert "error" in r or r["result"]["isError"]
    assert execute("SELECT id, insurance_valid_until FROM vehicles ORDER BY id") == before


@pytest.mark.parametrize("change", [
    {"code_verifier": "w" * 43}, {"code_verifier": ""}, {"redirect_uri": CALLBACK + "x"},
    {"client_id": CODE}, {"code": "pitstop_code_x"},
])
def test_a_code_needs_everything_it_was_made_with(person, change):
    r = redeem(person, code_for(person), **change)
    assert (r.status_code, r.json()) == (400, {"error": "invalid_grant"})


def test_a_code_used_twice_ends_the_connection(person):
    code = code_for(person)
    keys = redeem(person, code).json()
    assert redeem(person, code).json() == {"error": "invalid_grant"}
    assert rpc(keys, "tools/list").status_code == 401
    assert renew(person, keys["refresh_token"]).json() == {"error": "invalid_grant"}


def test_a_late_code_is_refused(person, execute):  # noqa: F811
    code = code_for(person)
    execute("UPDATE mcp_keys SET expires_at = now()")
    assert redeem(person, code).json() == {"error": "invalid_grant"}


def test_an_access_key_runs_out_and_the_refresh_key_replaces_it(person, execute):  # noqa: F811
    first = connect(person, "1")
    execute("UPDATE mcp_keys SET expires_at = now() WHERE kind = 'access'")
    refused = rpc(first, "tools/list")
    assert refused.status_code == 401
    assert 'error="invalid_token"' in refused.headers["www-authenticate"]
    second = renew(person, first["refresh_token"]).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["scope"] == "fleet:read fleet:write"
    assert rpc(second, "tools/list").status_code == 200


def test_a_copied_refresh_key_ends_the_connection_but_a_retry_does_not(
        person, execute):  # noqa: F811
    first = connect(person)
    second = renew(person, first["refresh_token"]).json()
    assert renew(person, first["refresh_token"]).status_code == 200       # a lost answer
    late = connections.RETRY_WINDOW + timedelta(seconds=1)
    execute("UPDATE mcp_keys SET used_at = used_at - %s WHERE used_at IS NOT NULL", (late,))
    assert renew(person, first["refresh_token"]).json() == {"error": "invalid_grant"}
    assert rpc(second, "tools/list").status_code == 401
    assert renew(person, second["refresh_token"]).json() == {"error": "invalid_grant"}


def test_one_kind_of_key_is_not_another(person):
    keys = connect(person)
    swapped = {"access_token": keys["refresh_token"]}
    assert rpc(swapped, "tools/list").status_code == 401
    assert renew(person, keys["access_token"]).json() == {"error": "invalid_grant"}


def test_losing_approval_ends_it_for_good(person, execute):  # noqa: F811
    keys = connect(person)
    execute("UPDATE web_users SET approved_at = NULL WHERE subject = 'mock|member'")
    assert rpc(keys, "tools/list").status_code == 401
    assert renew(person, keys["refresh_token"]).json() == {"error": "invalid_grant"}
    execute("UPDATE web_users SET approved_at = now() WHERE subject = 'mock|member'")
    assert rpc(keys, "tools/list").status_code == 401


def test_a_key_from_another_sign_in_mode_is_no_good(person, monkeypatch):
    keys = connect(person)
    assert connections.authenticate(keys["access_token"], "mock")
    assert connections.authenticate(keys["access_token"], "google") is None


def test_disconnecting(person, execute):  # noqa: F811
    keys = connect(person)
    path = f"/connections/{execute('SELECT id FROM mcp_connections')[0][0]}/disconnect"
    assert connections.disconnect(path.split("/")[2], "mock|admin") is False
    assert "notice" in person.post(path).headers["location"]
    assert rpc(keys, "tools/list").status_code == 401
    assert "error" in person.post(path).headers["location"]


def test_claude_can_disconnect_itself(person):
    keys = connect(person)
    form = {"client_id": CODE, "token": keys["refresh_token"]}
    assert person.post("/oauth/revoke", data=form).status_code == 200    # not that client's
    assert rpc(keys, "tools/list").status_code == 200
    assert person.post("/oauth/revoke", data={**form, "client_id": CLAUDE}).status_code == 200
    assert rpc(keys, "tools/list").status_code == 401


def test_an_app_that_registered_goes_all_the_way(person, execute):  # noqa: F811
    """With a secret, so its refresh key stays the same, as Google asks."""
    back = "https://a.example/cb?x=1"
    made = person.post("/oauth/register", json={
        "client_name": "Gem", "redirect_uris": [back],
        "token_endpoint_auth_method": "client_secret_post"}).json()
    who = {"client_id": made["client_id"], "client_secret": made["client_secret"]}
    held = ticket(person, client_id=made["client_id"], redirect_uri=back)
    r = person.post("/oauth/authorize", data={"ticket": held, "decision": "allow"})
    assert r.headers["location"].startswith(back + "&code=")
    form = {"grant_type": "authorization_code", "code": answer(r)["code"],
            "redirect_uri": back, "code_verifier": VERIFIER}
    assert token(person, **form, client_id=made["client_id"]).json() == {"error": "invalid_client"}
    keys = token(person, **form, **who).json()
    assert rpc(keys, "tools/list").status_code == 200

    again = {"grant_type": "refresh_token", "refresh_token": keys["refresh_token"]}
    execute("UPDATE mcp_keys SET expires_at = now() + interval '1 day' WHERE kind = 'refresh'")
    for _ in range(3):
        fresh = token(person, **again, **who).json()
        assert fresh["refresh_token"] == keys["refresh_token"]
        assert rpc(fresh, "tools/list").status_code == 200
    assert execute("SELECT expires_at > now() + interval '50 days' FROM mcp_keys "
                   "WHERE kind = 'refresh'") == [(True,)]
    assert renew(person, keys["refresh_token"]).json() == {"error": "invalid_grant"}   # not Claude's
    page = person.get("/connections").text
    assert "“Gem”</h2>" in page and "Answers go to a.example" in page


def test_no_key_is_stored_in_the_clear(person, execute):  # noqa: F811
    keys = connect(person)
    stored = str(execute("SELECT * FROM mcp_keys")) + str(execute("SELECT * FROM mcp_connections"))
    assert keys["access_token"] not in stored and keys["refresh_token"] not in stored


def test_many_calls_at_once_wait_their_turn(person):
    """The pool raises when it is empty, and Claude calls tools in parallel."""
    keys = connect(person)
    with ThreadPoolExecutor(20) as pool:
        answers = list(pool.map(lambda _: rpc(keys, "tools/call", name="list_vehicles",
                                              arguments={}), range(40)))
    assert all(r.status_code == 200 and not r.json()["result"].get("isError") for r in answers)


@pytest.mark.parametrize("end", ["disconnect", "revoke", "copied key", "account"])
def test_ending_a_connection_beats_a_refresh_under_way(
        person, execute, monkeypatch, end):  # noqa: F811
    """They used to lock in opposite orders, and Postgres cancelled the ending."""
    if end == "account":
        execute("INSERT INTO web_users (subject, email, name, approved_at) "
                "VALUES ('mock|tmp', '', 'T', now()) "
                "ON CONFLICT (subject) DO UPDATE SET approved_at = now()")
        who = "mock|tmp"
    else:
        who = "mock|member"
    args = ("mock", CLAUDE)
    code = connections.start(who, *args, False, CALLBACK, ASK["code_challenge"])
    old = connections.exchange(code, *args, CALLBACK, ASK["code_challenge"])["refresh"]
    new = connections.refresh(old, *args)["refresh"]
    execute("UPDATE mcp_keys SET used_at = used_at - interval '1 hour' WHERE used_at IS NOT NULL")
    held, issue = threading.Event(), connections._issue

    def slowly(*a, **k):
        held.set()
        time.sleep(0.1)
        return issue(*a, **k)

    monkeypatch.setattr(connections, "_issue", slowly)
    ident = execute("SELECT id FROM mcp_connections WHERE subject = %s", (who,))[0][0]
    ending = {"disconnect": lambda: connections.disconnect(ident, who),
              "revoke": lambda: connections.revoke(new, CLAUDE),
              "copied key": lambda: connections.refresh(old, *args),
              "account": lambda: db.delete_web_user(who)}[end]
    with ThreadPoolExecutor(1) as pool:
        refreshing = pool.submit(connections.refresh, new, *args)
        assert held.wait(5)
        ending()
        refreshing.result()
    assert execute("SELECT 1 FROM mcp_connections WHERE id = %s", (ident,)) == []


def test_a_burst_of_refreshes_waits_for_a_connection(person, execute, monkeypatch):  # noqa: F811
    db.close_pool()
    monkeypatch.setenv("DB_POOL_MAX", "2")
    keys = connect(person)
    with ThreadPoolExecutor(10) as pool:
        codes = [r.status_code for r in pool.map(
            lambda _: renew(person, keys["refresh_token"]), range(10))]
    db.close_pool()
    assert codes == [200] * 10


def test_approving_twice_keeps_the_connection(person):
    keys = connect(person)
    assert db.set_web_user_approved("mock|member", True, "web:other")
    assert rpc(keys, "tools/list").status_code == 200


# ── tools ────────────────────────────────────────────────────────────────


@pytest.fixture(name="scratch")
def _scratch(database, execute):  # noqa: F811  pylint: disable=redefined-outer-name
    """A vehicle of its own, gone afterwards."""
    execute("INSERT INTO vehicles (registration_number, nickname, insurance_valid_until) "
            "VALUES ('XX00MC0001', 'Scratch', %s)", (today() - timedelta(days=3),))
    yield "XX00MC0001"
    execute("DELETE FROM vehicles WHERE registration_number = 'XX00MC0001'")


def test_the_reading_tools(person, scratch):
    keys = connect(person)
    due = call(keys, "whats_due")["needs_attention"]
    mine = next(d for d in due if d["registration"] == scratch)
    assert (mine["document"], mine["days_left"], mine["status"]) == ("insurance", -3, "overdue")
    assert scratch in {v["registration"] for v in call(keys, "list_vehicles")["vehicles"]}
    one = call(keys, "get_vehicle", registration="xx00 mc-0001")
    assert one["nickname"] == "Scratch" and len(one["documents"]) == 5
    assert call(keys, "list_costs", registration=scratch) == {"total": 0, "count": 0, "costs": []}
    assert "no vehicle" in call(keys, "get_vehicle", registration="ZZ99")


def test_the_changing_tools(person, scratch, execute):  # noqa: F811
    keys, ins = connect(person, "1"), {"registration": scratch, "document": "insurance"}

    bad = call(keys, "renew_document", **ins, new_expiry_date="2031-01-31", cost=-1)
    assert "negative" in bad and db.get_vehicle(scratch)["insurance_valid_until"] < today()
    assert "YYYY-MM-DD" in call(keys, "renew_document", **ins, new_expiry_date="31/01/2031")

    done = call(keys, "renew_document", **ins, new_expiry_date="2031-01-31", cost=12500.5)
    assert done["expires_on"] == "2031-01-31" and done["cost_saved"] is True
    assert done["previous_expiry"] == (today() - timedelta(days=3)).isoformat()

    call(keys, "add_cost", **ins, amount=99.5, paid_on="2020-02-02", note="old")
    costs = call(keys, "list_costs", registration=scratch)
    assert (costs["total"], costs["count"]) == (12600, 2)
    assert "future" in call(keys, "add_cost", **ins, amount=1, paid_on="2090-01-01")

    until = call(keys, "pause_reminders", **ins, days=10, reason="sold")["reminders_paused_until"]
    assert until == (today() + timedelta(days=10)).isoformat()
    assert execute("SELECT DISTINCT created_by FROM vehicle_costs UNION "
                   "SELECT created_by FROM reminder_snooze WHERE reason = 'sold'") >= [
                       ("mcp:mock|member",)]
    again = call(keys, "renew_document", **ins, new_expiry_date="2031-02-28")
    assert again["reminders_paused_until"] == until
    due = call(keys, "whats_due")
    assert scratch in {d["registration"] for d in due["reminders_paused"]}
    assert scratch not in {d["registration"] for d in due["needs_attention"]}
    assert call(keys, "resume_reminders", **ins)["reminders"] == "on"
    assert "not paused" in call(keys, "resume_reminders", **ins)

    db.set_vehicle_archived(scratch, True)
    assert "archived" in call(keys, "renew_document", **ins, new_expiry_date="2032-01-01")
