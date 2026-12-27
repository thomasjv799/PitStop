import argparse
import logging
import sys
from datetime import date
from typing import Iterator, Sequence

from dotenv import load_dotenv

from db import client as db
from utils import redact
from utils.env import env_bool, env_str
from utils.email_digest import select_for_email, send_digest
from utils.notify import notify
from utils.job_runs import track_run

logger = logging.getLogger(__name__)

PRE_OFFSETS  = [-7, -3, -1, 0]
POST_OFFSETS = [1, 3, 7, 15, 30]
ALL_OFFSETS  = PRE_OFFSETS + POST_OFFSETS
CATCH_UP_DAYS = 2

_FIELD_LABELS: dict[str, str] = {
    "insurance_valid_until": "Insurance",
    "pucc_valid_until":      "Pollution (PUCC)",
    "fitness_valid_until":   "Fitness / RC validity",
    "mv_tax_valid_until":    "MV Tax",
    "permit_valid_until":    "Permit",
}


def _build_message(vehicle: dict, label: str, expiry: date, remaining: int) -> str:
    name = vehicle.get("nickname") or vehicle["registration_number"]
    reg  = vehicle["registration_number"]
    doc  = label.split(" / ")[0]          # short, friendly name e.g. "Fitness"
    when = expiry.strftime("%d %b %Y")     # e.g. "30 Jun 2026"

    if remaining < -1:
        timing, closer = f"expired {-remaining} days ago, on {when}", "Please renew it as soon as you can."
    elif remaining == -1:
        timing, closer = f"expired yesterday, on {when}", "Please renew it as soon as you can."
    elif remaining == 0:
        timing, closer = f"is due today, {when}", "Time to get it renewed."
    elif remaining == 1:
        timing, closer = f"is due tomorrow, {when}", "Time to get it renewed."
    else:
        timing, closer = f"is due in {remaining} days, on {when}", "Time to get it renewed."

    return f"🚗 The {doc} for your {name} ({reg}) {timing}. {closer}"


def due_reminders(vehicles: list[dict], today: date) -> Iterator[dict]:
    """Every reminder that should go out today.

    The real sweep and the rehearsal both read from here, so a rehearsal
    cannot drift from what is really sent. It only reads, and it is lazy: the
    sweep sends and logs each one before the next is looked up.
    """
    for v in vehicles:
        for field, label in _FIELD_LABELS.items():
            expiry: date | None = v.get(field)
            if expiry is None:
                continue
            for offset in ALL_OFFSETS:
                # In days, not dates: a far-off expiry must not overflow and
                # stop the sweep for every vehicle after it.
                late = (today - expiry).days - offset
                in_window = 0 <= late <= CATCH_UP_DAYS
                if not in_window:
                    continue
                if db.is_snoozed(v["id"], field):
                    continue
                if db.reminder_already_sent(v["id"], field, expiry, offset):
                    continue
                yield {
                    "vehicle": v, "field": field, "label": label,
                    "expiry": expiry, "offset": offset,
                    "days": (expiry - today).days,
                }


def sweep() -> int:
    with track_run("pitstop.reminder_sweep") as counts:
        return _sweep(counts)


def _sweep(counts: dict) -> int:
    today    = date.today()
    vehicles = db.get_all_vehicles_with_expiry()
    counts["vehicles_checked"] = len(vehicles)
    platform = env_str("CRON_NOTIFY_PLATFORM", "discord")
    chat_id  = (
        env_str("CRON_NOTIFY_CHAT_ID")
        or env_str("DISCORD_CHANNEL_ID")
        or env_str("TELEGRAM_CHAT_ID")
        or None
    )
    # Collected for the email digest: the chat message goes out per document,
    # but five due documents should be one email, not five. send_digest then
    # narrows to the offsets worth mailing about (see EMAIL_OFFSETS).
    fired: list[dict] = []

    for due in due_reminders(vehicles, today):
        v, field, expiry, offset = due["vehicle"], due["field"], due["expiry"], due["offset"]
        notify(_build_message(v, due["label"], expiry, due["days"]),
               platform=platform, chat_id=chat_id)
        counts["reminders_sent"] += 1
        db.log_reminder(v["id"], field, expiry, offset)
        fired.append({
            "nickname": v.get("nickname") or v["registration_number"],
            "registration_number": v["registration_number"],
            "owner_name": v.get("owner_name") or "",
            "label": due["label"],
            "expiry": expiry,
            "days": due["days"],
            "offset": offset,
        })
        # This log is world readable: the sweep runs in GitHub
        # Actions on a public repository. The vehicle id identifies
        # nobody outside the database and debugs just as well.
        logger.info("Sent: vehicle %s %s offset=%d", redact.vehicle(v), field, offset)

    # After the loop, and deliberately last: the reminders are already sent
    # and logged, so a failing mailbox must not take the sweep down with it.
    counts["emails_sent"] = int(send_digest(fired, today) is True)
    return len(fired)


def rehearse() -> int:
    """Say what a sweep would send now, and do none of it.

    Nothing is written either, run history included: a rehearsal recorded as a
    run would hide that the real sweep has stopped.
    """
    vehicles = db.get_all_vehicles_with_expiry()
    due = list(due_reminders(vehicles, date.today()))
    for item in due:
        # World readable, like the line above: ids only.
        logger.info("Would send: vehicle %s %s offset=%d",
                    redact.vehicle(item["vehicle"]), item["field"], item["offset"])
    logger.info("Rehearsal complete. %d vehicle(s) checked, %d reminder(s) would be sent, "
                "%d of them at an emailed offset. Nothing was sent or recorded.",
                len(vehicles), len(due), len(select_for_email(due)))
    return len(due)


def run(argv: Sequence[str] = ()) -> None:
    parser = argparse.ArgumentParser(description="Send the reminders that are due today.")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be sent; send and record nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    load_dotenv()
    if args.dry_run or env_bool("SWEEP_DRY_RUN"):
        rehearse()
        return
    count = sweep()
    logger.info("Sweep complete. %d reminder(s) sent.", count)


if __name__ == "__main__":
    run(sys.argv[1:])
