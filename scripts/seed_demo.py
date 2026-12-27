"""Fill an empty local database with made-up vehicles: `python -m scripts.seed_demo`.

Dates are relative to today, so the demo always has something overdue, due
soon and clear. Registrations use the unissued series `XX00`. It never touches
a database that is not local or that already holds a vehicle, and there is no
flag to change that.
"""

import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import Json

from scripts.migrate import is_local
from utils.env import env_str

# registration, nickname, owner, maker, model, class, fuel, status, and days
# until expiry for insurance, PUCC, fitness, MV tax and permit.
VEHICLES = (
    ("XX00AA1001", "City Hatch", "Asha Menon", "Maruti Suzuki", "Swift", "LMV", "Petrol", "ACTIVE",
     (136, 5, 670, 213, None)),
    ("XX00AB2002", "Family Van", "Asha Menon", "Toyota", "Innova", "LMV", "Diesel", "ACTIVE",
     (70, -11, 900, 24, None)),
    ("XX00AC3003", "Weekend Bike", "Ravi Das", "Honda", "Highness CB350", "MCWG", "Petrol", "ACTIVE",
     (3, 160, 2400, None, None)),
    ("XX00AD4004", "Delivery Truck", "Fleet Operations", "Tata", "Ace Gold", "LGV", "Diesel", "ACTIVE",
     (80, 134, -2, -67, 18)),
    ("XX00AE5005", "Airport Cab", "Fleet Operations", "Hyundai", "Aura", "LMV-T", "CNG", "ACTIVE",
     (201, 48, 301, 95, 60)),
    ("XX00AF6006", "Runabout", "Meera Iyer", "Tata", "Nexon EV", "LMV", "Electric", "ACTIVE",
     (320, None, 1900, 2100, None)),
    ("XX00AG7007", "Site Pickup", "Fleet Operations", "Mahindra", "Bolero", "LGV", "Diesel", "ACTIVE",
     (0, 40, 510, 122, 400)),
    ("XX00AH8008", "Old Sedan", "Ravi Das", "Honda", "City", "LMV", "Petrol", "ARCHIVED",
     (-400, -380, -20, None, None)),
)
FIELDS = ("insurance_valid_until", "pucc_valid_until", "fitness_valid_until",
          "mv_tax_valid_until", "permit_valid_until")

# registration, document, days ago, rupees, note. Spread so that there are at
# least two calendar years whatever today is, and never a date in the future.
COSTS = (
    ("XX00AE5005", "permit_valid_until", 0, "2500", "Tourist permit"),
    ("XX00AA1001", "mv_tax_valid_until", 38, "6850", None),
    ("XX00AF6006", "insurance_valid_until", 45, "24310.50", "Zero depreciation cover"),
    ("XX00AD4004", "pucc_valid_until", 49, "150", None),
    ("XX00AE5005", "insurance_valid_until", 96, "31200", None),
    ("XX00AG7007", "mv_tax_valid_until", 121, "8900", None),
    ("XX00AE5005", "fitness_valid_until", 160, "1450", "Includes the retest"),
    ("XX00AA1001", "insurance_valid_until", 229, "14275", None),
    ("XX00AD4004", "insurance_valid_until", 285, "38640", None),
    ("XX00AB2002", "insurance_valid_until", 295, "19980", None),
    ("XX00AC3003", "insurance_valid_until", 362, "3120", None),
    ("XX00AG7007", "insurance_valid_until", 400, "21750", None),
    ("XX00AE5005", "insurance_valid_until", 461, "28900", None),
    ("XX00AH8008", "insurance_valid_until", 470, "9400", "Last year before it was put away"),
    ("XX00AA1001", "insurance_valid_until", 594, "13100", None),
    ("XX00AD4004", "insurance_valid_until", 650, "35200", None),
)

# subject, email, name, role, approved. The mock| subjects belong to the dummy
# SSO provider; the administrator has to exist here because that provider can
# never create one.
ACCOUNTS = (
    ("mock|admin", "admin@demo.example", "Demo Admin", "admin", True),
    ("mock|member", "member@demo.example", "Demo Member", "member", True),
    ("demo|waiting", "waiting@demo.example", "Nila Joseph", "member", False),
)


def _after(today: date, days: Optional[int]) -> Optional[date]:
    return None if days is None else today + timedelta(days=days)


def seed_costs(cur, today: date) -> None:
    cur.executemany(
        """INSERT INTO vehicle_costs
               (vehicle_id, expiry_field, amount, paid_on, note, created_by)
           SELECT id, %s, %s, %s, %s, 'web:demo' FROM vehicles WHERE registration_number = %s""",
        [(field, amount, today - timedelta(days=ago), note, reg)
         for reg, field, ago, amount, note in COSTS])


def seed(conn, today: date) -> int:
    """Insert the demo rows. Raises if any vehicle is already there."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM vehicles")
        if cur.fetchone()[0]:
            raise RuntimeError("this database already has vehicles; nothing was changed")

        ids = {}
        for *details, days in VEHICLES:
            cur.execute(
                f"""INSERT INTO vehicles (registration_number, nickname, owner_name, manufacturer,
                        model, vehicle_class, fuel_type, status, registration_date, rto, state,
                        emission_norms, insurance_company, {', '.join(FIELDS)})
                    VALUES ({', '.join(['%s'] * 18)}) RETURNING id""",
                (*details, today - timedelta(days=1500), "Demo RTO", "Demo State", "BS VI",
                 "Example General", *(_after(today, d) for d in days)),
            )
            ids[details[0]] = cur.fetchone()[0]

        cur.execute(
            """INSERT INTO reminder_snooze (vehicle_id, expiry_field, reason, created_by)
               VALUES (%s, 'mv_tax_valid_until', 'Being sold', 'web:demo')""",
            (ids["XX00AD4004"],))
        for reg, field, days, offsets in (
            ("XX00AB2002", "pucc_valid_until", -11, (-7, -3, -1, 0, 1, 3, 7)),
            ("XX00AA1001", "pucc_valid_until", 5, (-7,)),
            ("XX00AC3003", "insurance_valid_until", 3, (-7, -3)),
        ):
            for offset in offsets:
                due = today + timedelta(days=days)
                cur.execute(
                    """INSERT INTO reminder_log
                           (vehicle_id, expiry_field, expiry_date, trigger_offset, sent_at)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (ids[reg], field, due, offset, due + timedelta(days=offset)))

        seed_costs(cur, today)

        for subject, email, name, role, approved in ACCOUNTS:
            cur.execute(
                """INSERT INTO web_users (subject, email, name, role, approved_at, approved_by)
                   VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END, %s)
                   ON CONFLICT (subject) DO NOTHING""",
                (subject, email, name, role, approved, "seed" if approved else None))

        now = datetime.now(timezone.utc)
        cur.execute(
            """INSERT INTO ops.job_runs (id, job_name, started_at, finished_at, status, counts)
               VALUES (%s, 'pitstop.reminder_sweep', %s, %s, 'ok', %s)""",
            (str(uuid.uuid4()), now - timedelta(hours=6), now - timedelta(hours=6),
             Json({"vehicles_checked": 7, "reminders_sent": 2, "emails_sent": 1})))
    return len(VEHICLES)


def main() -> int:
    load_dotenv()
    dsn = env_str("DATABASE_URI")
    if not dsn or not is_local(dsn):
        print("The demo data only goes into a local database. Check DATABASE_URI.", file=sys.stderr)
        return 2
    conn = psycopg2.connect(dsn)
    try:
        count = seed(conn, date.today())
    except RuntimeError as exc:
        print(f"Stopped: {exc}.", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"Added {count} demo vehicles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
