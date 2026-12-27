"""The dashboard, fleet and timeline: what a visitor finds on each of them."""

import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from web import pages, service
from web.app import app
from web.config import TIMELINE_FUTURE

TODAY = date(2026, 12, 25)
FIELDS = ("insurance_valid_until", "pucc_valid_until", "fitness_valid_until",
          "mv_tax_valid_until", "permit_valid_until")


def veh(vid, *days, today=TODAY, **extra):
    """A vehicle whose documents expire `days` from today, in FIELDS order."""
    row = {"id": vid, "nickname": f"Van {vid}", "registration_number": f"XX00AA{vid:04}",
           "owner_name": "Asha", "status": "ACTIVE"}
    for field, offset in zip(FIELDS, (*days, *[None] * 5)):
        row[field] = None if offset is None else today + timedelta(days=offset)
    return {**row, **extra}


def pause(vid, field, until=None):
    return {"vehicle_id": vid, "expiry_field": field, "snoozed_until": until,
            "reason": "", "created_by": ""}


def fleet(*vehicles, snoozes=()):
    return service.build_fleet(vehicles, TODAY, snoozes)


# ── saying a status in words ─────────────────────────────────────────────


@pytest.mark.parametrize("days, snoozed, said", [
    (None, False, "no date recorded"),
    (-11, False, "overdue by 11 days"),
    (-1, False, "overdue by 1 day"),
    (0, False, "expires today"),
    (1, False, "due in 1 day"),
    (-67, True, "overdue by 67 days, reminders paused"),
])
def test_state_text(days, snoozed, said):
    assert service.state_text(days, snoozed) == said


# ── the queue ────────────────────────────────────────────────────────────


def test_queue_groups_cut_at_today_a_week_and_the_window():
    rows = fleet(veh(1, -1, 0, 7, 8, 30), veh(2, 31, 5), snoozes=[pause(2, "pucc_valid_until")])
    groups = service.queue_groups(rows, 30)
    assert [(g["title"], [i["days"] for i in g["entries"]]) for g in groups] == [
        ("Overdue", [-1]), ("This week", [0, 7]), ("This month", [8, 30]), ("Paused", [5]),
    ]


def test_queue_groups_leave_out_the_empty_ones_and_do_not_call_90_days_a_month():
    rows = service.build_fleet([veh(1, 60)], TODAY, soon_days=90)
    assert [g["title"] for g in service.queue_groups(rows, 90)] == ["Next 90 days"]


@pytest.mark.parametrize("days, heading", [
    ((-1, -2, 3), "2 overdue, 1 due this week"),
    ((-1,), "1 document overdue"),
    ((2, 3), "2 documents due this week"),
    ((20,), "1 document due soon"),
    ((200,), "Nothing is due"),
])
def test_queue_heading(days, heading):
    assert service.queue_heading(service.queue_groups(fleet(veh(1, *days)), 30)) == heading


def test_next_due_skips_what_has_lapsed_or_is_paused():
    rows = fleet(veh(1, -5, 40, 50), snoozes=[pause(1, "pucc_valid_until")])
    assert service.next_due(rows)["days"] == 50
    assert service.next_due(fleet(veh(1, -5))) is None


# ── the horizon ──────────────────────────────────────────────────────────


def test_horizon_holds_today_to_day_90_and_nothing_else():
    h = service.horizon(fleet(veh(1, -1, 0, 6, 7, 90), veh(2, 91)), TODAY)
    assert [(m["days"], m["week"], m["level"]) for m in h["marks"]] == [
        (0, 0, 0), (6, 0, 1), (7, 1, 0), (90, 12, 0)]
    assert h["weeks"] == 13 and h["total"] == 4


def test_a_crowded_week_says_how_many_more_there_are():
    h = service.horizon(fleet(*(veh(n, 3) for n in range(1, 10))), TODAY)
    assert len(h["marks"]) + h["more"][0]["count"] == h["total"] == 9
    places = [(m["week"], m["level"]) for m in h["marks"] + h["more"]]
    assert len(set(places)) == len(places)
    assert max(level for _, level in places) < h["levels"]


@pytest.mark.parametrize("offset", range(0, 366, 5))
def test_horizon_labels_never_leave_the_grid_or_sit_on_today(offset):
    h = service.horizon([], TODAY + timedelta(days=offset))
    weeks = [label["week"] for label in h["labels"]]
    assert weeks == sorted(set(weeks))
    assert all(1 <= week < h["weeks"] - 1 for week in weeks)


# ── the phone's card ─────────────────────────────────────────────────────


def test_a_card_lists_what_needs_doing_then_the_next_date():
    row = fleet(veh(1, 200, -3, 90, 5, 10), snoozes=[pause(1, "permit_valid_until")])[0]
    card = service.fleet_card(row)
    assert [c["days"] for c in card["attention"]] == [-3, 5]
    assert card["next"]["days"] == 90
    assert card["paused"] == 1
    assert service.fleet_card(fleet(veh(1))[0])["dated"] is False


# ── the timeline ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("days", [
    (0, 0, 0, 0, 0), (-400, -300, -200, -61, -60), (86, 87, 88, 89, 90),
    (-2, 18, 24, 60, 75), (1, 2, 3, 4, 5),
])
def test_no_two_chips_in_a_lane_overlap_or_leave_the_rail(days):
    row = service.timeline_rows(fleet(veh(1, *days)))[0]
    assert len(row["marks"]) == 5
    for mark in row["marks"]:
        assert mark["start"] >= 0 and mark["end"] <= 100
        assert mark["lane"] < row["lanes"]
    for lane in range(row["lanes"]):
        spans = sorted((m["start"], m["end"]) for m in row["marks"] if m["lane"] == lane)
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))


def test_a_paused_chip_says_so_and_still_does_not_overlap():
    rows = fleet(veh(1, -400, -400, 60, 61, 62), snoozes=[pause(1, f) for f in FIELDS])
    row = service.timeline_rows(rows)[0]
    assert all(m["text"].endswith(" paused") for m in row["marks"])
    assert all(m["start"] >= 0 and m["end"] <= 100 for m in row["marks"])
    for a in row["marks"]:
        for b in row["marks"]:
            if a is not b and a["lane"] == b["lane"]:
                assert a["end"] <= b["start"] or b["end"] <= a["start"]


def test_months_are_named_where_they_begin():
    months = service.timeline_months(TODAY)
    assert [m["label"] for m in months] == ["Nov", "Dec", "Jan 2027", "Feb", "Mar"]
    assert months[2]["left"] == pytest.approx(service.timeline_position(7), abs=0.01)


def test_the_list_puts_overdue_first_then_goes_month_by_month():
    groups = service.timeline_groups(fleet(veh(1, 70, -400, 0, 8, TIMELINE_FUTURE + 1)))
    assert [(g["title"], [i["days"] for i in g["entries"]]) for g in groups] == [
        ("Overdue", [-400]), ("December 2026", [0]), ("January 2027", [8]), ("March 2027", [70])]


# ── is the sweep still running? ──────────────────────────────────────────


NOW = datetime(2026, 8, 30, 12, 0, tzinfo=timezone.utc)


def _health(ran_days_ago, status, sent_days_ago):
    run = {"started_at": NOW - timedelta(days=ran_days_ago), "status": status, "error_text": None}
    return service.sweep_health(run, NOW, NOW - timedelta(days=sent_days_ago))


@pytest.mark.parametrize("ran, status, sent, state", [
    (6, "ok", 0.1, "ok"),            # the history fell behind; reminders did not
    (6, "ok", 9, "stale"),
    (6, "ok", 4, "stale"),
    (6, "error", 1, "ok"),           # it failed, then a later day's sweep sent some
    (0.5, "error", 0.499, "failed"), # sent by the very sweep that then failed
])
def test_newer_reminders_outweigh_an_old_run(ran, status, sent, state):
    assert _health(ran, status, sent)["state"] == state


def test_a_stale_notice_names_the_newest_evidence():
    assert _health(6, "ok", 4)["days"] == 4


def test_a_reminder_time_without_a_zone_does_not_hide_the_notice():
    run = {"started_at": NOW - timedelta(days=6), "status": "ok", "error_text": None}
    assert service.sweep_health(run, NOW, datetime(2026, 8, 1, 7, 0))["state"] == "stale"


def test_last_reminder_line():
    line = service.last_reminder_line({"last_sent": datetime(2026, 8, 30, 7, 0), "sent": 2})
    assert line == "Reminders last went out on 30 Aug 2026 at 07:00 (2 sent)."
    assert service.last_reminder_line(None) == ""
    assert service.last_reminder_line({"last_sent": None, "sent": 0}) == ""


# ── the pages ────────────────────────────────────────────────────────────


@pytest.fixture
def visit():
    client = TestClient(app)
    client.post("/login")

    def get(path, *vehicles, snoozes=(), run=None, last=None):
        with patch("web.app.db.get_all_vehicles_with_expiry", return_value=list(vehicles)), \
             patch("web.app.db.get_archived_vehicles", return_value=[]), \
             patch("web.app.db.get_active_snoozes", return_value=list(snoozes)), \
             patch("web.app.db.get_reminder_counts", return_value=[]), \
             patch("web.app.db.get_last_sweep_run", return_value=run), \
             patch("web.app.db.get_last_sweep", return_value=last):
            response = client.get(path)
        assert response.status_code == 200
        return response.text
    return get


def now_veh(vid, *days, **extra):
    return veh(vid, *days, today=pages.today(), **extra)


def test_an_empty_fleet_and_a_clear_one_are_different_pages(visit):
    empty = visit("/")
    assert "Add your first vehicle" in empty and 'href="/vehicles/new"' in empty
    clear = visit("/", now_veh(1, 45))
    assert "Nothing due in the next 30 days" in clear
    assert "Next is Insurance" in clear and 'href="/vehicles/XX00AA0001"' in clear
    undated = visit("/", now_veh(1))
    assert "No dates to watch" in undated and 'href="/fleet"' in undated


def test_only_paused_documents_is_clear_and_still_offers_to_resume(visit):
    body = visit("/", now_veh(7, -5, 60), snoozes=[pause(7, "insurance_valid_until")])
    assert "Nothing due in the next 30 days" in body
    form = re.search(r'<form method="post" action="/vehicles/7/unsnooze">(.*?)</form>', body, re.S)
    assert 'name="field" value="insurance_valid_until"' in form[1]
    assert "Resume</button>" in form[1]
    assert "Renew Insurance for" not in body


@pytest.mark.parametrize("path", ["/", "/timeline"])
def test_when_every_date_is_paused_no_page_claims_there_are_none(visit, path):
    body = visit(path, now_veh(1, 200), snoozes=[pause(1, "insurance_valid_until")])
    assert "every date you have recorded are paused" in body
    assert "None of your vehicles" not in body


def test_each_action_says_what_it_does(visit):
    body = visit("/", now_veh(1, -5))
    assert 'aria-label="Renew Insurance for Van 1"' in body
    assert "Resolve" not in body


def test_horizon_marks_are_named_and_lead_to_the_vehicle(visit):
    body = visit("/", now_veh(1, 45))
    mark = re.search(r'<a class="hz-mark[^>]*>', body)[0]
    assert 'href="/vehicles/XX00AA0001"' in mark
    assert 'aria-label="Insurance · Van 1, due in 45 days, ' in mark


def test_the_dashboard_does_not_contradict_itself_about_reminders(visit):
    now = datetime.now(timezone.utc)
    run = {"started_at": now - timedelta(days=6), "status": "ok", "error_text": None}
    body = visit("/", now_veh(1, 45), run=run,
                 last={"last_sent": now - timedelta(hours=1), "sent": 2})
    assert "Reminders last went out on" in body
    assert "Reminders have stopped" not in body


def test_every_document_in_the_fleet_is_named_with_its_status(visit):
    body = visit("/fleet", now_veh(1, -11, 5, 300, -67),
                 snoozes=[pause(1, "mv_tax_valid_until")])
    for said in ("Insurance for Van 1, overdue by 11 days", "Pollution (PUCC) for Van 1, due in 5 days",
                 "Fitness / RC for Van 1, due in 300 days",
                 "MV Tax for Van 1, overdue by 67 days, reminders paused",
                 "Permit for Van 1, no date recorded"):
        assert f'aria-label="{said}' in body


def test_fleet_empty_states_lead_somewhere(visit):
    assert "Show all vehicles" in visit("/fleet?scope=attention", now_veh(1, 300))
    assert "Show all vehicles" in visit("/fleet?scope=archived", now_veh(1, 300))
    assert "Add a vehicle" in visit("/fleet")


def test_timeline_empty_states_say_which_kind_of_empty(visit):
    assert "No vehicles yet" in visit("/timeline")
    far = visit("/timeline", now_veh(1, 300))
    assert "Nothing in the next 90 days" in far and "Next is Insurance" in far
