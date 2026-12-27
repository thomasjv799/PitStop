# Backups

`.github/workflows/backup.yml` runs every night at about 01:47 IST. It saves
six tables from the live database: `vehicles`, `reminder_log`,
`reminder_snooze`, `web_users`, `notification_recipients` and `vehicle_costs`.
Each file is kept on GitHub for 90 days.

The bots' chat memory and the shared `ops.job_runs` history are not saved, and
nor is anything belonging to DropHunter, which shares the database.

Every night the backup is restored into a throwaway database before it is
encrypted. If a table is missing, the restore fails or there are no vehicles,
nothing is saved and Discord is told.

## The private key

This repository is public, so **anyone signed in to GitHub can download the
files**. They are encrypted with `backup/public-cert.pem`, which can only lock
them. Opening one needs the private key, which is not on GitHub.

**Without the private key every backup is useless.** Keep a copy somewhere
other than the computer it was made on, such as a password manager.

### Replacing the key

1. Make a new pair. This stops if today's file already exists, because
   overwriting a private key loses every backup made with it.

   ```bash
   K=~/.config/pitstop/backup-private-key-$(date +%F).pem; test ! -e "$K" && openssl req -x509 -newkey rsa:4096 -sha256 -nodes -days 36500 -subj "/CN=PitStop backup" -keyout "$K" -out backup/public-cert.pem && chmod 600 "$K"
   ```

2. Copy the new private key to your password manager.
3. Commit `backup/public-cert.pem`, run the Backup workflow, and restore that
   backup with the new key.

**If the old key was lost,** the older backups cannot be opened by anyone.

**If the old key was exposed,** whoever has it can open every older backup
still on GitHub. They hold names, registrations and email addresses. After
step 3, delete each older run of the Backup workflow. Copies already
downloaded cannot be recalled.

## Restoring

This needs Docker, OpenSSL and an **empty** database. The script refuses one
that already has any of these tables, so it cannot overwrite live data.

1. Download a backup. List them, then use the run's number:

   ```bash
   gh run list --workflow Backup --status success
   gh run download RUN_NUMBER --dir restored
   ```

2. Restore it:

   ```bash
   DATABASE_URI="postgresql://…" backup/restore.sh restored/pitstop-RUN_NUMBER/pitstop.dump.cms ~/.config/pitstop/backup-private-key.pem
   ```

3. Add the tables that are not backed up:

   ```bash
   DATABASE_URI="postgresql://…" python -m scripts.migrate
   ```

   For a hosted database, apply the files in `db/migrations/` with `psql`
   instead, in order. They are safe to run again.

If the live database still exists and only some rows are wrong, restore into a
local database and copy those rows across by hand.

## If the backups stop

- **GitHub pauses scheduled workflows in a public repository after 60 days
  without a commit.** Nothing fails, so Discord hears nothing. It has already
  happened to the reminder sweep. Turn it back on under Actions, Backup,
  Enable workflow.
- **A paused Supabase project** makes the run fail, and Discord is told.
- `DATABASE_URI` must be the session pooler (port 5432). `pg_dump` does not
  work through the transaction pooler.
- After a major Postgres upgrade, change `IMAGE` in `backup/common.sh`.

A new table in `db/migrations/` must be added to `TABLES` in
`backup/common.sh` or to the exceptions in `tests/test_backup.py`. A test
fails until it is.
