#!/usr/bin/env bash
# Save PitStop's tables to one encrypted file.
#
#     DATABASE_URI=postgresql://… backup/backup.sh pitstop.dump.cms
#
# The dump is restored into a throwaway database before it is encrypted, so a
# file only exists if it is known to work. backup/public-cert.pem can encrypt
# but not decrypt; the matching private key is not in this repository.
set -euo pipefail
cd "$(dirname "$0")/.."
. backup/common.sh

OUT=${1:-}
[ -n "$OUT" ] || die "usage: DATABASE_URI=… backup/backup.sh OUTPUT"
[ -n "${DATABASE_URI:-}" ] || die "DATABASE_URI is not set"
CERT=${BACKUP_CERT:-backup/public-cert.pem}
[ -r "$CERT" ] || die "no certificate at $CERT"
need
start_work
start_postgres

args=()
for t in $TABLES; do args+=(-t "public.$t"); done

# --strict-names: a missing table is a failure, not a smaller backup.
quietly "Reading the database" in_box "$(reachable_uri "$DATABASE_URI")" pg_dump --format=custom --strict-names \
  --no-owner --no-acl --lock-wait-timeout=30s "${args[@]}" >"$WORK/dump"

quietly "The test restore" in_box postgres pg_restore --exit-on-error --single-transaction \
  --no-owner --no-acl <"$WORK/dump"
quietly "Counting vehicles" in_box postgres psql -XAtc "SELECT count(*) FROM vehicles" >"$WORK/count"
[ "$(cat "$WORK/count")" -gt 0 ] || die "the backup has no vehicles in it, so it was not saved"

quietly "Encrypting" openssl cms -encrypt -binary -aes-256-cbc -outform DER \
  -in "$WORK/dump" -out "$WORK/sealed" -recip "$CERT" -keyopt rsa_padding_mode:oaep
mv "$WORK/sealed" "$OUT"
echo "Saved an encrypted backup of 6 tables. It was restored once as a test."
