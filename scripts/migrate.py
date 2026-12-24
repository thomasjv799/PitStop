"""Apply every migration, in order: `python -m scripts.migrate`.

Each file is written to be safe to run again, so there is no bookkeeping table
to drift out of step: running this on a complete database changes nothing.

It refuses a database that is not local unless you pass `--yes`. The hosted
database is shared with another project, and "I had the wrong DATABASE_URI
exported" should not be how anyone finds that out.
"""

import argparse
import sys
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
from dotenv import load_dotenv

from utils.env import env_str

MIGRATIONS = Path(__file__).resolve().parent.parent / "db" / "migrations"

# `db` and `postgres` are the service names a compose network gives it.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "db", "postgres"})


def is_local(dsn: str) -> bool:
    return (urlparse(dsn).hostname or "") in LOCAL_HOSTS


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))


def apply_all(dsn: str) -> list[str]:
    """Apply the lot in one transaction, so a failure leaves nothing behind."""
    applied = []
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            for path in migration_files():
                try:
                    cur.execute(path.read_text(encoding="utf-8"))
                except psycopg2.Error as exc:
                    raise RuntimeError(f"{path.name}: {str(exc).strip()}") from exc
                applied.append(path.name)
    finally:
        conn.close()
    return applied


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="allow a database that is not local")
    args = parser.parse_args(argv)

    load_dotenv()
    dsn = env_str("DATABASE_URI")
    if not dsn:
        print("DATABASE_URI is not set.", file=sys.stderr)
        return 2
    if not is_local(dsn) and not args.yes:
        print("That database is not local. Re-run with --yes if you meant it.", file=sys.stderr)
        return 2
    try:
        applied = apply_all(dsn)
    except RuntimeError as exc:
        print(f"Nothing was applied. {exc}", file=sys.stderr)
        return 1
    print(f"Applied {len(applied)} migrations, {applied[0]} to {applied[-1]}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
