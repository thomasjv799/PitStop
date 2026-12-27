"""Costs: amounts, yearly sums, the page, and the renew dialog's optional cost."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import psycopg2
import pytest
from fastapi.testclient import TestClient

from db.client import CostsTableMissing
from web import auth, costs
from web.app import app

TODAY = date(2026, 9, 15)
SWIFT = {"id": 1, "nickname": "City Hatch", "registration_number": "XX00AA1001", "status": "ACTIVE"}
SEDAN = {"id": 8, "nickname": "Old Sedan", "registration_number": "XX00AH8008", "status": "ARCHIVED"}


def cost(amount, paid_on, field="insurance_valid_until", vehicle=None, cid=1, note=None):
    vehicle = vehicle or SWIFT
    return {"id": cid, "vehicle_id": vehicle["id"], "expiry_field": field,
            "amount": Decimal(amount), "paid_on": date.fromisoformat(paid_on), "note": note,
            **{k: vehicle[k] for k in ("nickname", "registration_number", "status")}}


# ── amounts ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, expected", [
    ("12500", "12500"), ("12,500", "12500"), ("₹12,500.50", "12500.50"),
    (" ₹ 12 500 ", "12500"), ("\u00a01,25,000", "125000"), ("125,000", "125000"),
    ("1,00,00,000", "10000000"), ("0", "0"), ("150.5", "150.50"), ("007", "7"),
])
def test_amounts_people_type(raw, expected):
    assert costs.parse_amount(raw) == (Decimal(expected), "")


@pytest.mark.parametrize("raw, says", [
    ("-5", "negative"), ("−5", "negative"), ("₹-5", "negative"),
    ("NaN", "such as"), ("Infinity", "such as"), ("1e5", "such as"), ("1_000", "such as"),
    ("+5", "such as"), ("0x10", "such as"), ("१२३", "such as"), ("₹", "such as"),
    ("12,50", "such as"), (",500", "such as"), ("1.2.3", "such as"), ("5.", "such as"),
    ("12.345", "two decimal"), ("10000000.01", "₹1,00,00,000 or less"), ("9" * 400, "or less"),
])
def test_amounts_that_are_refused(raw, says):
    amount, problem = costs.parse_amount(raw)
    assert amount is None and says in problem


def test_a_blank_amount_is_not_a_mistake_by_itself():
    assert costs.parse_amount("") == costs.parse_amount("  ") == (None, "")


@pytest.mark.parametrize("amount, text", [
    ("0", "₹0"), ("150", "₹150"), ("1000", "₹1,000"), ("123456", "₹1,23,456"),
    ("12345678.9", "₹1,23,45,678.90"), ("12500.00", "₹12,500"), ("0.05", "₹0.05"),
])
def test_rupees_are_grouped_the_indian_way(amount, text):
    assert costs.format_rupees(Decimal(amount)) == text


# ── the form ─────────────────────────────────────────────────────────────


GOOD = {"vehicle_id": "1", "field": "pucc_valid_until", "amount": "150",
        "paid_on": "2026-09-15", "note": " Counter 4 "}


def test_a_good_form_is_cleaned():
    checked = costs.validate_cost(GOOD, [1, 8], TODAY)
    assert checked["errors"] == {}
    assert checked["values"] == {"vehicle_id": 1, "field": "pucc_valid_until", "note": "Counter 4",
                                 "amount": Decimal("150"), "paid_on": TODAY}


@pytest.mark.parametrize("field, value", [
    ("vehicle_id", "99"), ("vehicle_id", ""), ("field", "owner_name"), ("amount", ""),
    ("amount", "abc"), ("paid_on", ""), ("paid_on", "soon"), ("paid_on", "2026-09-16"),
    ("paid_on", "0026-09-01"), ("note", "x" * 201), ("note", "a\x00b"),
])
def test_each_mistake_is_reported_on_its_own_field(field, value):
    assert set(costs.validate_cost({**GOOD, field: value}, [1, 8], TODAY)["errors"]) == {field}


# ── a year of costs ──────────────────────────────────────────────────────


def test_a_year_adds_up_by_month_document_and_vehicle():
    rows = [cost("100", "2026-03-01"), cost("300", "2026-03-31", "pucc_valid_until", SEDAN),
            cost("50.50", "2026-08-02"), cost("999", "2025-03-01")]
    c = costs.build_costs(rows, "2026", TODAY)
    assert c["total_text"] == "₹450.50" and len(c["entries"]) == 3
    assert [m["total_text"] for m in c["months"]] == ["", "", "₹400", "", "", "", "", "₹50", "", "", "", ""]
    assert [(g["rows"][0]["label"], g["total_text"], g["share"]) for g in c["documents"]] == [
        ("Pollution (PUCC)", "₹300", "1.0000"), ("Insurance", "₹150.50", "0.5017")]
    # Money spent on a vehicle that has since been archived was still spent.
    assert [(g["name"], g["rows"][0]["archived"]) for g in c["vehicles"]] == [
        ("Old Sedan", True), ("City Hatch", False)]
    assert {e["amount_text"][-3:] for e in c["entries"]} == {".00", ".50"}


def test_two_vehicles_with_one_nickname_can_be_told_apart():
    twin = {**SWIFT, "id": 2, "registration_number": "XX00AA1002"}
    c = costs.build_costs([cost("1", "2026-01-01"), cost("2", "2026-01-01", vehicle=twin)], "", TODAY)
    assert [g["name"] for g in c["vehicles"]] == ["City Hatch · XX00AA1002", "City Hatch · XX00AA1001"]


@pytest.mark.parametrize("raw, year", [
    ("2024", 2024), ("2025", 2026), ("", 2026), ("abc", 2026), ("99999", 2026)])
def test_only_years_with_costs_and_the_current_one_can_be_chosen(raw, year):
    c = costs.build_costs([cost("5", "2024-01-01")], raw, TODAY)
    assert c["years"] == [2026, 2024] and c["year"] == year


def test_a_year_of_free_renewals_does_not_divide_by_zero():
    c = costs.build_costs([cost("0", "2026-01-01")], "", TODAY)
    assert c["total_text"] == "₹0" and c["months"][0]["share"] == "0"


def test_a_running_year_is_compared_with_the_same_days_only():
    rows = [cost("500", "2026-02-01"), cost("200", "2025-09-15"), cost("9000", "2025-09-16")]
    said = costs.compare_years(rows, 2026, TODAY)
    assert said == "₹300 more than the same period in 2025, which came to ₹200"
    assert costs.compare_years(rows[:1] + rows[2:], 2026, TODAY) == ""


def test_a_finished_year_is_compared_whole():
    rows = [cost("100", "2025-01-01"), cost("400", "2024-12-31")]
    assert costs.compare_years(rows, 2025, TODAY) == "₹300 less than 2024, which came to ₹400"
    assert costs.compare_years(rows, 2024, TODAY) == ""
    assert costs.compare_years([cost("5", "2025-01-01"), cost("5", "2024-01-01")], 2025, TODAY) \
        == "The same as 2024"


def test_comparing_on_a_leap_day():
    rows = [cost("5", "2028-02-01"), cost("3", "2027-02-28"), cost("90", "2027-03-01")]
    assert costs.compare_years(rows, 2028, date(2028, 2, 29)).startswith("₹2 more")


# ── the page ─────────────────────────────────────────────────────────────


@pytest.fixture
def client():
    with patch("web.costs.today", return_value=TODAY), \
         patch("db.client.list_vehicle_costs", return_value=[]), \
         patch("db.client.get_all_vehicles_with_expiry", return_value=[SWIFT, SEDAN]), \
         patch("db.client.get_vehicle", return_value=SWIFT):
        c = TestClient(app)
        c.post("/login")
        yield c


def _message(response):
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return query.get("notice", [""])[0], query.get("error", [""])[0]


def test_the_empty_page_offers_a_next_step(client):
    body = client.get("/costs").text
    assert "No costs yet" in body and 'data-dialog-open="cost-dialog"' in body


def test_with_no_vehicles_the_next_step_is_to_add_one(client):
    with patch("db.client.get_all_vehicles_with_expiry", return_value=[]):
        assert 'href="/vehicles/new"' in client.get("/costs").text


def test_what_people_typed_is_escaped(client):
    with patch("db.client.list_vehicle_costs",
               return_value=[cost("5", "2026-01-01", note="<script>x</script>")]):
        body = client.get("/costs").text
    assert "<script>x" not in body and "&lt;script&gt;x" in body


def test_adding_goes_to_the_year_it_was_paid_in(client):
    with patch("db.client.add_vehicle_cost", return_value=5) as add:
        r = client.post("/costs?year=2026", follow_redirects=False,
                        data={**GOOD, "amount": "₹1,25,000", "paid_on": "2024-05-01"})
    assert add.call_args.args[:5] == (
        1, "pucc_valid_until", Decimal("125000"), date(2024, 5, 1), "Counter 4")
    assert r.headers["location"].startswith("/costs?year=2024&")
    assert _message(r)[0] == "₹1,25,000 added for City Hatch, Pollution (PUCC)."


def test_a_mistake_reopens_the_form_with_what_was_typed(client):
    with patch("db.client.add_vehicle_cost") as add:
        body = client.post("/costs?year=2026", data={**GOOD, "amount": "12,50"}).text
    add.assert_not_called()
    assert "data-has-errors" in body and 'value="12,50"' in body
    assert "Enter an amount such as" in body and 'aria-describedby="ce-amount"' in body
    # Reached by POST, and still a page an action can return to.
    assert 'name="back" value="/costs?year=2026"' in body


def test_a_vehicle_deleted_meanwhile_is_a_mistake_on_its_field(client):
    with patch("db.client.add_vehicle_cost", side_effect=psycopg2.errors.ForeignKeyViolation()):
        assert "That vehicle is no longer there." in client.post("/costs", data=GOOD).text


@pytest.mark.parametrize("role", ["admin", "member"])
def test_without_the_table_admins_are_told_how_and_members_whom_to_ask(client, role):
    who = {"sub": "x", "name": "X", "role": role, "approved": True, "mode": "google"}
    app.dependency_overrides[auth.require_approved] = lambda: who
    try:
        with patch("db.client.list_vehicle_costs", side_effect=CostsTableMissing()), \
             patch("db.client.count_pending_web_users", return_value=0):
            r = client.get("/costs")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200 and "Migration 010" in r.text
    assert ("db/migrations/010_vehicle_costs.sql" in r.text) is (role == "admin")
    assert ("Ask an administrator" in r.text) is (role == "member")


# ── renewing with a cost ─────────────────────────────────────────────────


def _renew(client, amount, **outcome):
    with patch("db.client.update_vehicle_field", return_value=True) as update, \
         patch("db.client.add_vehicle_cost", **outcome) as add:
        r = client.post("/vehicles/XX00AA1001/renew", follow_redirects=False, data={
            "field": "pucc_valid_until", "new_date": "2027-09-04", "back": "/fleet", "cost": amount})
    return r, update, add


def test_the_renew_dialog_asks_for_the_cost(client):
    with patch("db.client.get_active_snoozes", return_value=[]), \
         patch("db.client.get_reminder_counts", return_value=[]), \
         patch("db.client.get_last_sweep", return_value=None):
        body = client.get("/fleet").text
    renew = body.split('data-form="renew"')[1].split("</form>")[0]
    assert 'name="cost"' in renew and "What did it cost?" in renew


def test_a_typo_in_the_cost_renews_nothing(client):
    r, update, add = _renew(client, "12,50")
    update.assert_not_called()
    add.assert_not_called()
    notice, error = _message(r)
    assert not notice and error.startswith("Nothing was renewed.")


def test_leaving_the_cost_blank_only_renews(client):
    r, update, add = _renew(client, " ")
    update.assert_called_once()
    add.assert_not_called()
    assert _message(r) == ("Pollution (PUCC) for XX00AA1001 now expires 04 Sep 2027.", "")


@pytest.mark.parametrize("typed, stored", [("₹12,500", "12500"), ("0", "0")])
def test_the_cost_is_saved_as_paid_today(client, typed, stored):
    r, _, add = _renew(client, typed, return_value=1)
    assert add.call_args.args[:4] == (1, "pucc_valid_until", Decimal(stored), TODAY)
    assert _message(r)[0].endswith(f"{typed if stored != '0' else '₹0'} added to costs.")


@pytest.mark.parametrize("failure", [
    CostsTableMissing(), psycopg2.OperationalError("gone"), RuntimeError("boom")])
def test_a_cost_that_cannot_be_saved_leaves_the_renewal_standing(client, failure):
    r, update, _ = _renew(client, "12500", side_effect=failure)
    update.assert_called_once()
    assert r.status_code == 303
    notice, error = _message(r)
    assert "now expires" in notice and "added" not in notice
    assert "₹12,500 was not saved" in error
