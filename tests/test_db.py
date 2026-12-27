"""The database helpers, against a real Postgres.

These used to assert on the owner's live rows ("there are 7 vehicles"), so
they could only pass on one database and wrote to it when they did. They now
build their own from the migrations and the demo seed, and refuse a database
that is not local or already holds vehicles this suite did not put there.
"""

import os
from datetime import date, timedelta
from unittest.mock import patch

import psycopg2
import pytest

from db import client
from scripts import migrate, seed_demo
from web import pages

pytestmark = pytest.mark.integration

DEMO_REGS = {v[0] for v in seed_demo.VEHICLES}


@pytest.fixture(scope="module", autouse=True)
def database():
    dsn = os.environ["DATABASE_URI"]
    if not migrate.is_local(dsn):
        pytest.fail("the integration tests write rows; point DATABASE_URI at a local database")
    migrate.apply_all(dsn)
    conn = psycopg2.connect(dsn)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT registration_number FROM vehicles")
        present = {r[0] for r in cur.fetchall()}
    if not present:
        seed_demo.seed(conn, pages.today())
    elif present != DEMO_REGS:
        pytest.fail("this database holds vehicles that are not the demo ones")
    yield conn
    conn.close()


@pytest.fixture
def execute(database):
    def run(sql, params=()):
        with database, database.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else cur.rowcount
    return run


@pytest.fixture
def vehicle_id(execute):
    return execute("SELECT id FROM vehicles WHERE registration_number = 'XX00AA1001'")[0][0]


def _regs(rows):
    return {r["registration_number"] for r in rows}


# ── building a database ──────────────────────────────────────────────────


def test_running_the_migrations_again_changes_nothing(execute):
    before = execute("SELECT count(*) FROM vehicles")
    applied = migrate.apply_all(os.environ["DATABASE_URI"])
    assert applied == sorted(applied) and applied[0] == "001_baseline.sql"
    assert execute("SELECT count(*) FROM vehicles") == before


def test_every_table_has_row_level_security(execute):
    """Supabase serves `public` to anyone with the publishable key."""
    exposed = execute(
        """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity""")
    assert exposed == []


def test_the_seed_refuses_a_database_that_has_vehicles(database):
    with pytest.raises(RuntimeError, match="already has vehicles"):
        seed_demo.seed(database, pages.today())


# ── reading vehicles ─────────────────────────────────────────────────────


def test_archived_vehicles_are_left_out():
    from db.client import get_archived_vehicles, get_vehicles_filtered
    assert _regs(get_vehicles_filtered("all")) == DEMO_REGS - {"XX00AH8008"}
    assert _regs(get_archived_vehicles()) == {"XX00AH8008"}


@pytest.mark.parametrize("filter_type, value, expected", [
    ("by_owner", "Asha", {"XX00AA1001", "XX00AB2002"}),
    ("by_registration", "XX00AC3003", {"XX00AC3003"}),
    ("by_nickname", "cab", {"XX00AE5005"}),
])
def test_filtering_by_value(filter_type, value, expected):
    from db.client import get_vehicles_filtered
    assert _regs(get_vehicles_filtered(filter_type, value=value)) == expected


def test_filtering_by_expiry():
    from db.client import get_vehicles_filtered
    assert "XX00AC3003" in _regs(get_vehicles_filtered("expiring_soon", days=30))
    expired = _regs(get_vehicles_filtered("expired"))
    assert "XX00AB2002" in expired and "XX00AF6006" not in expired


def test_unknown_filter_is_rejected():
    from db.client import get_vehicles_filtered
    with pytest.raises(ValueError, match="Unknown filter_type"):
        get_vehicles_filtered("bad_filter")


# ── writing ──────────────────────────────────────────────────────────────


def test_only_expiry_dates_can_be_updated_by_field():
    from db.client import update_vehicle_field
    with pytest.raises(ValueError, match="not updatable"):
        update_vehicle_field("XX00AA1001", "owner_name", "2027-01-01")


def test_a_vehicle_can_be_created_edited_archived_and_deleted():
    reg = "XX00ZZ9999"
    client.delete_vehicle(reg)
    row = client.create_vehicle({"registration_number": reg, "nickname": "Temp"})
    assert row["status"] == "ACTIVE"
    with pytest.raises(psycopg2.errors.UniqueViolation):
        client.create_vehicle({"registration_number": reg})
    assert client.update_vehicle(row["id"], {"nickname": "Renamed"})["nickname"] == "Renamed"
    assert client.set_vehicle_archived(reg, True)
    assert client.get_vehicle(reg, include_archived=False) is None
    client.log_reminder(row["id"], "pucc_valid_until", pages.today(), 0)
    assert client.delete_vehicle(reg)
    assert client.get_vehicle(reg) is None


def test_reminder_log_round_trip_and_repeat(vehicle_id, execute):
    from db.client import log_reminder, reminder_already_sent
    args = (vehicle_id, "insurance_valid_until", date(2099, 1, 1), -999)
    assert not reminder_already_sent(*args)
    log_reminder(*args)
    log_reminder(*args)  # must not raise
    assert reminder_already_sent(*args)
    assert execute("DELETE FROM reminder_log WHERE trigger_offset = -999") == 1


def test_snooze_round_trip(vehicle_id):
    field = "insurance_valid_until"
    client.snooze_reminder(vehicle_id, field, pages.today() + timedelta(days=5), "test", "web:test")
    assert client.is_snoozed(vehicle_id, field)
    assert client.unsnooze_reminder(vehicle_id, field)
    assert not client.is_snoozed(vehicle_id, field)


def test_a_new_account_waits_for_approval(execute):
    row = client.upsert_web_user("test|new", "new@demo.example", "New", False)
    assert row["approved_at"] is None and row["role"] == "member"
    assert client.set_web_user_approved("test|new", True, "web:test")
    assert client.get_web_user("test|new")["approved_at"] is not None
    assert execute("DELETE FROM web_users WHERE subject = 'test|new'") == 1


# ── what renewals cost ───────────────────────────────────────────────────


@pytest.fixture
def web():
    """The real app on the real database, signed in as the dev administrator."""
    from fastapi.testclient import TestClient
    from web.app import app
    client = TestClient(app)
    client.post("/login")
    return client


@pytest.fixture
def spare():
    """A vehicle of our own, so renewing it disturbs none of the demo rows."""
    client.delete_vehicle("XX00ZZ7777")
    yield client.create_vehicle({"registration_number": "XX00ZZ7777", "nickname": "Spare"})
    client.delete_vehicle("XX00ZZ7777")


@pytest.fixture
def no_costs_table(database, execute):
    execute("DROP TABLE vehicle_costs")
    yield
    migrate.apply_all(os.environ["DATABASE_URI"])
    with database, database.cursor() as cur:
        seed_demo.seed_costs(cur, pages.today())


def _add(web, vehicle, **form):
    return web.post("/costs", follow_redirects=False, data={
        "vehicle_id": vehicle["id"], "field": "pucc_valid_until", "amount": "12,500.50",
        "paid_on": "2024-02-29", "note": "Counter 4", **form})


def _renew(web, cost):
    return web.post("/vehicles/XX00ZZ7777/renew", data={
        "field": "pucc_valid_until", "new_date": "2031-05-06", "cost": cost, "back": "/fleet"})


def test_the_demo_costs_cover_two_years_and_an_archived_vehicle():
    from db.client import list_vehicle_costs
    rows = list_vehicle_costs()
    assert len({r["paid_on"].year for r in rows}) >= 2
    assert max(r["paid_on"] for r in rows) <= pages.today()
    assert "XX00AH8008" in _regs(rows)
    assert [r["paid_on"] for r in rows] == sorted((r["paid_on"] for r in rows), reverse=True)


def test_a_cost_is_added_listed_and_removed_through_the_page(web, spare, execute):
    r = _add(web, spare)
    assert r.headers["location"].startswith("/costs?year=2024&notice=")
    page = web.get("/costs?year=2024").text
    assert "₹12,500.50" in page and "Counter 4" in page and "Spare" in page
    (cost_id, by), = execute("SELECT id, created_by FROM vehicle_costs WHERE vehicle_id = %s", (spare["id"],))
    assert by.startswith("web:")
    assert "Cost deleted." in web.post(f"/costs/{cost_id}/delete", data={"back": "/costs"}).text
    assert "There is no such cost" in web.post(f"/costs/{cost_id}/delete", data={"back": "/costs"}).text


def test_archiving_keeps_a_vehicles_costs_and_deleting_it_removes_them(web, spare, execute):
    _add(web, spare)
    client.set_vehicle_archived("XX00ZZ7777", True)
    assert "₹12,500.50" in web.get("/costs?year=2024").text
    client.delete_vehicle("XX00ZZ7777")
    assert execute("SELECT count(*) FROM vehicle_costs WHERE vehicle_id = %s", (spare["id"],)) == [(0,)]


@pytest.mark.parametrize("column, value", [
    ("amount", "-1"), ("amount", "NaN"), ("expiry_field", "owner_name")])
def test_the_table_refuses_what_the_form_should_have(database, vehicle_id, column, value):
    row = {"expiry_field": "pucc_valid_until", "amount": "1", column: value}
    with pytest.raises(psycopg2.errors.CheckViolation), database, database.cursor() as cur:
        cur.execute("""INSERT INTO vehicle_costs (vehicle_id, expiry_field, amount, paid_on)
                       VALUES (%s, %s, %s, '2024-01-01')""",
                    (vehicle_id, row["expiry_field"], row["amount"]))


def test_a_renewal_records_what_it_cost(web, spare, execute):
    assert "₹1,250 added to costs." in _renew(web, "₹1,250").text
    assert execute("SELECT amount::text, expiry_field FROM vehicle_costs WHERE vehicle_id = %s",
                   (spare["id"],)) == [("1250.00", "pucc_valid_until")]


def test_a_missing_costs_table_never_poisons_the_pool(no_costs_table):
    for _ in range(12):             # more than the pool holds
        with pytest.raises(client.CostsTableMissing):
            client.list_vehicle_costs()
    assert client.get_vehicle("XX00AA1001")


def test_without_the_table_the_page_explains_and_renewals_still_work(spare, no_costs_table, web):
    page = web.get("/costs")
    assert page.status_code == 200
    assert "010_vehicle_costs.sql" in page.text
    body = _renew(web, "1250").text
    assert client.get_vehicle("XX00ZZ7777")["pucc_valid_until"] == date(2031, 5, 6)
    assert "now expires 06 May 2031" in body
    assert "The cost of ₹1,250 was not saved" in body and "added to costs" not in body
    location = _add(web, spare).headers["location"]
    assert "That cost was not saved." in web.get(location).text


# ── chat memory ──────────────────────────────────────────────────────────


@pytest.fixture
def chat_user(execute):
    uid = "test:chat"
    yield uid
    execute("DELETE FROM chat_messages WHERE user_id = %s", (uid,))
    execute("DELETE FROM chat_summary WHERE user_id = %s", (uid,))


def test_chat_context_is_empty_for_a_new_user(chat_user):
    from db.client import get_chat_context
    assert get_chat_context(chat_user) == {"summary": None, "messages": []}


def test_chat_save_and_retrieve(chat_user):
    from db.client import get_chat_context, get_message_count, save_turn
    save_turn(chat_user, "What expires soon?", "Your PUCC is due in 7 days.")
    assert get_message_count(chat_user) == 2
    assert {m["role"] for m in get_chat_context(chat_user)["messages"]} == {"user", "assistant"}


# ── the sweep: its history, and a rehearsal ──────────────────────────────


def test_the_newest_sweep_run_is_read(execute):
    from db.client import get_last_sweep_run
    execute("""INSERT INTO ops.job_runs (id, job_name, started_at, status, error_text) VALUES
               (gen_random_uuid(), 'pitstop.reminder_sweep', '2199-01-01', 'error', 'TestError'),
               (gen_random_uuid(), 'somebody.elses_job', '2199-01-02', 'ok', NULL)""")
    try:
        run = get_last_sweep_run()
        assert (run["status"], run["error_text"]) == ("error", "TestError")
        assert run["started_at"].tzinfo
    finally:
        execute("DELETE FROM ops.job_runs WHERE started_at > '2198-01-01'")


def test_a_missing_history_table_reads_as_unknown(execute):
    from db.client import get_last_sweep_run
    execute("ALTER TABLE ops.job_runs RENAME TO job_runs_away")
    try:
        assert get_last_sweep_run() == {"status": "unknown"}
    finally:
        execute("ALTER TABLE ops.job_runs_away RENAME TO job_runs")


def test_history_we_may_not_read_is_unknown():
    with client._conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SET ROLE pg_monitor")      # exists everywhere, owns nothing
        conn.commit()
        try:
            with patch("db.client._conn") as borrowed:
                borrowed.return_value.__enter__.return_value = conn
                borrowed.return_value.__exit__.return_value = False
                assert client.get_last_sweep_run() == {"status": "unknown"}
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("RESET ROLE")


def test_a_rehearsal_leaves_every_table_as_it_was(execute, monkeypatch):
    from cron import reminder_sweep

    def snapshot():
        tables = execute("""SELECT table_schema || '.' || table_name FROM information_schema.tables
                            WHERE table_schema IN ('public', 'ops') AND table_type = 'BASE TABLE'""")
        return {t: execute(f"SELECT count(*), md5(string_agg(t::text, '|' ORDER BY t::text)) FROM {t} t")
                for (t,) in tables}

    monkeypatch.setattr(reminder_sweep, "load_dotenv", lambda: None)
    before = snapshot()
    assert {"public.reminder_log", "ops.job_runs"} <= set(before)
    assert reminder_sweep.rehearse() > 0
    reminder_sweep.run(["--dry-run"])
    assert snapshot() == before


def test_a_dropped_connection_reads_as_the_database_being_unavailable(execute):
    client.get_all_vehicles_with_expiry()
    execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
               WHERE datname = current_database() AND pid <> pg_backend_pid()""")
    with pytest.raises(psycopg2.OperationalError):
        client.get_all_vehicles_with_expiry()
    assert client.get_all_vehicles_with_expiry()


def test_dummy_administrators_do_not_count_once_sign_in_is_real(execute):
    execute("""INSERT INTO web_users (subject, email, role, approved_at)
               VALUES ('mock|guard', 'guard@example.com', 'admin', now())
               ON CONFLICT DO NOTHING RETURNING 1""")
    everyone = client.count_web_admins()
    assert client.count_web_admins(exclude_prefix="mock|") < everyone


def test_reminder_counts_say_which_reminders_went_out():
    assert all(len(r["offsets"]) == r["sent"] for r in client.get_reminder_counts())
