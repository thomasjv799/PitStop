"""/healthz and the sign-in page when the database is the problem."""

import threading
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote_plus

import psycopg2
import pytest
from fastapi.testclient import TestClient

from db import client as db
from web import health
from web.app import app, settings

SECRET = "hunter2hunter2"


@pytest.fixture(autouse=True)
def fresh():
    health.reset()
    yield
    health.reset()


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "config_errors", [])
    monkeypatch.setattr(settings, "config_warnings", [])


# ── /healthz ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("database, status", [
    ("ok", "ok"), ("login refused", "degraded"), ("unreachable", "degraded"),
])
def test_healthz_is_only_ok_when_the_database_lets_us_in(client, configured, database, status):
    with patch("web.health.db.check_login", return_value=database):
        response = client.get("/healthz")
    assert response.status_code == 200      # a restart would not fix the database
    assert response.json() == {
        "status": status, "auth_mode": settings.auth_mode, "database": database}


def test_the_answer_is_remembered_and_then_asked_for_again(monkeypatch):
    with patch("web.health.db.check_login", side_effect=["login refused", "ok"]) as login:
        assert [health.database() for _ in range(5)] == ["login refused"] * 5
        assert login.call_count == 1
        monkeypatch.setattr(health, "REMEMBER", 0)
        assert health.database() == "ok"


def test_a_crowd_causes_one_login():
    def slow():
        time.sleep(0.2)
        return "ok"

    answers = []
    with patch("web.health.db.check_login", side_effect=slow) as login:
        crowd = [threading.Thread(target=lambda: answers.append(health.database()))
                 for _ in range(20)]
        for t in crowd:
            t.start()
        for t in crowd:
            t.join()
    assert answers == ["ok"] * 20 and login.call_count == 1


def test_a_database_that_never_answers_does_not_hold_up_the_probe(monkeypatch):
    monkeypatch.setattr(health, "WAIT", 0.05)
    release = threading.Event()
    with patch("web.health.db.check_login", side_effect=lambda: release.wait(5) and "ok") as login:
        began = time.monotonic()
        assert health.database() == "unreachable"
        assert time.monotonic() - began < 1
        monkeypatch.setattr(health, "ABANDON", 0)       # given up on, not waited for
        health.database()
        assert login.call_count == 2
        release.set()


def test_an_unexpected_failure_is_reported_without_its_text(caplog):
    with patch("web.health.db.check_login", side_effect=RuntimeError(SECRET)):
        assert health.database() == "unreachable"
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


# ── the login itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize("dsn, says", [
    ("", "not configured"),
    (SECRET, "address not valid"),
    (f"postgresql://u:{SECRET}%zz@127.0.0.1:1/x", "address not valid"),
    (f"postgresql://u:{SECRET}@127.0.0.1:1/x", "unreachable"),
])
def test_what_a_bad_address_is_called(monkeypatch, dsn, says):
    monkeypatch.setenv("DATABASE_URI", dsn)
    assert db.check_login() == says


def test_a_password_saved_as_the_address_is_never_repeated(client, monkeypatch, caplog):
    """psycopg2 quotes the bad address in its error, password included."""
    monkeypatch.setenv("DATABASE_URI", SECRET)
    monkeypatch.setattr(db, "_POOL", None)
    client.post("/login")
    page = client.get("/fleet")
    assert page.status_code == 503 and "not a valid connection address" in page.text
    assert SECRET not in page.text and SECRET not in caplog.text


@pytest.mark.integration
def test_against_a_real_server(monkeypatch):
    import os
    from psycopg2.extensions import make_dsn

    assert db.check_login() == "ok"
    monkeypatch.setenv("DATABASE_URI", make_dsn(os.environ["DATABASE_URI"], password="wrong"))
    assert db.check_login() == "login refused"


# ── the sign-in page ─────────────────────────────────────────────────────


@pytest.mark.parametrize("failure, about_the_database", [
    (psycopg2.OperationalError("password authentication failed"), True),
    (db.DatabaseUnavailable("DATABASE_URI is not set"), True),
    (psycopg2.ProgrammingError("relation does not exist"), True),
    (RuntimeError("state mismatch"), False),
])
def test_sign_in_says_when_the_database_is_the_problem(
        client, configured, monkeypatch, failure, about_the_database):
    monkeypatch.setattr(settings, "auth_mode", "google")
    with patch("web.auth.complete_oidc", AsyncMock(side_effect=failure)):
        there = client.get("/auth/callback?code=c&state=s")
    assert there.status_code == 303 and there.headers["location"].startswith("/login?error=")
    assert ("database" in unquote_plus(there.headers["location"])) is about_the_database
    assert str(failure) not in unquote_plus(there.headers["location"])
    assert ("problem with its database" in client.get(there.headers["location"]).text) \
        is about_the_database
