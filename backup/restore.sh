#!/usr/bin/env bash
# Put a backup into an empty database.
#
#     DATABASE_URI=postgresql://… backup/restore.sh pitstop.dump.cms PRIVATE_KEY
#
# All or nothing. It refuses a database that already has any of these tables,
# so it cannot overwrite live data.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
. "$ROOT/backup/common.sh"

FILE=${1:-} KEY=${2:-}
[ -n "$FILE" ] && [ -n "$KEY" ] || die "usage: DATABASE_URI=… backup/restore.sh BACKUP PRIVATE_KEY"
[ -r "$FILE" ] || die "cannot read $FILE"
[ -r "$KEY" ] || die "cannot read $KEY"
[ -n "${DATABASE_URI:-}" ] || die "DATABASE_URI is not set"
need
start_work

quietly "Decrypting (is this the right key?)" openssl cms -decrypt -binary -inform DER \
  -in "$FILE" -inkey "$KEY" -out "$WORK/dump"

start_postgres
TARGET=$(reachable_uri "$DATABASE_URI")
names=$(printf "'%s'," $TABLES)
quietly "Reaching the database" in_box "$TARGET" psql -XAtc \
  "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename IN (${names%,})" >"$WORK/found"
[ "$(cat "$WORK/found")" = 0 ] ||
  die "that database already has PitStop tables. Restore into an empty one, then copy across what you need."

quietly "Restoring" in_box "$TARGET" pg_restore --exit-on-error --single-transaction \
  --no-owner --no-acl <"$WORK/dump"

for t in $TABLES; do
  quietly "The data was restored, but counting $t" \
    in_box "$TARGET" psql -XAtc "SELECT count(*) FROM public.$t" >"$WORK/count"
  echo "$t: $(cat "$WORK/count") rows"
done
echo "Restored. Now run python -m scripts.migrate against it for the tables that are not backed up."
