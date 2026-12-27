"""The backup, end to end: save, encrypt, decrypt, restore, compare."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql

from scripts import migrate

ROOT = Path(__file__).parent.parent
TABLES = re.search(r'^TABLES="(.*)"', (ROOT / "backup/common.sh").read_text(), re.M)[1].split()

# Made by migrations and deliberately left out.
NOT_BACKED_UP = {
    "chat_messages",    # the bots' short-term memory
    "chat_summary",
    "mcp_connections",  # signing in again makes a new one
    "mcp_keys",
    "ops.job_runs",     # shared run history, written by several projects
}


def test_every_table_is_backed_up_or_left_out_on_purpose():
    made = set()
    for path in (ROOT / "db/migrations").glob("*.sql"):
        made |= {n.removeprefix("public.") for n in re.findall(
            r"CREATE TABLE (?:IF NOT EXISTS )?([\w.]+)", path.read_text(encoding="utf-8"))}
    assert made == set(TABLES) | NOT_BACKED_UP


def test_the_workflow_cannot_publish_anything_unencrypted():
    text = (ROOT / ".github/workflows/backup.yml").read_text(encoding="utf-8")
    assert re.findall(r"^\s+path: (.*)$", text, re.M) == ["pitstop.dump.cms"]
    assert "retention-days: 90" in text
    assert "if: failure() || cancelled()" in text
    assert "PRIVATE KEY" not in (ROOT / "backup/public-cert.pem").read_text(encoding="utf-8")


def _run(script, *args, **env):
    return subprocess.run(
        ["bash", str(ROOT / "backup" / script), *map(str, args)], check=False,
        capture_output=True, text=True, timeout=180, env={**os.environ, **env})


def _new_key(folder, name):
    key, cert = folder / f"{name}.key", folder / f"{name}.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=test", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    return key, cert


def _query(uri, statement):
    conn = psycopg2.connect(uri)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(statement)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


@pytest.fixture(name="source", scope="module")
def _source():
    """A seeded database of its own, so other tests cannot change it midway."""
    if not shutil.which("docker"):
        pytest.skip("docker is not installed")
    server = os.environ["DATABASE_URI"]
    yield from _database(server, "backup_source", seeded=True)


@pytest.fixture(name="empty")
def _empty():
    yield from _database(os.environ["DATABASE_URI"], "backup_target")


def _database(server, name, seeded=False):
    if not migrate.is_local(server):
        pytest.fail("these tests create and drop databases; point DATABASE_URI at a local server")
    uri = server.rsplit("/", 1)[0] + "/" + name
    drop = sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
    conn = psycopg2.connect(server)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(drop)
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        if seeded:
            for module in ("scripts.migrate", "scripts.seed_demo"):
                subprocess.run([sys.executable, "-m", module], check=True, cwd=ROOT,
                               capture_output=True, env={**os.environ, "DATABASE_URI": uri})
        yield uri
        cur.execute(drop)
    conn.close()


@pytest.mark.integration
def test_a_backup_restores_exactly(source, empty, tmp_path):
    key, cert = _new_key(tmp_path, "mine")
    _query(source, "INSERT INTO notification_recipients (email, name) "
                   "VALUES ('backup@example.com', 'Zoë “Z” ₹')")
    sealed = tmp_path / "pitstop.dump.cms"
    saved = _run("backup.sh", sealed, DATABASE_URI=source, BACKUP_CERT=str(cert))
    assert saved.returncode == 0, saved.stderr
    assert b"PGDMP" not in sealed.read_bytes() and b"Family Van" not in sealed.read_bytes()

    restored = _run("restore.sh", sealed, key, DATABASE_URI=empty)
    assert restored.returncode == 0, restored.stderr
    for table in TABLES:
        rows = f"SELECT to_jsonb(t) FROM {table} t ORDER BY 1"
        before = _query(source, rows)
        assert before and _query(empty, rows) == before, table

    exposed = "SELECT relname FROM pg_class WHERE relkind = 'r' AND NOT relrowsecurity " \
              "AND relnamespace = 'public'::regnamespace"
    assert _query(empty, exposed) == []
    # Ids carry on from where they were, and links between tables still hold.
    _query(empty, "INSERT INTO vehicles (registration_number, nickname, owner_name) "
                  "VALUES ('XX00NEW', 'New', 'Asha Menon')")
    _query(empty, "DELETE FROM vehicles WHERE registration_number = 'XX00AB2002'")
    assert _query(empty, "SELECT count(*) FROM vehicle_costs c LEFT JOIN vehicles v "
                         "ON v.id = c.vehicle_id WHERE v.id IS NULL") == [(0,)]

    # A second restore would overwrite: refused, and nothing changes.
    count = _query(empty, "SELECT count(*) FROM vehicles")
    again = _run("restore.sh", sealed, key, DATABASE_URI=empty)
    assert again.returncode != 0 and "already has PitStop tables" in again.stderr
    assert _query(empty, "SELECT count(*) FROM vehicles") == count


@pytest.mark.integration
def test_another_key_cannot_open_it(source, empty, tmp_path):
    _, cert = _new_key(tmp_path, "mine")
    other, _ = _new_key(tmp_path, "other")
    sealed = tmp_path / "pitstop.dump.cms"
    assert _run("backup.sh", sealed, DATABASE_URI=source, BACKUP_CERT=str(cert)).returncode == 0
    refused = _run("restore.sh", sealed, other, DATABASE_URI=empty)
    assert refused.returncode != 0
    assert _query(empty, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") == [(0,)]


@pytest.mark.integration
def test_a_backup_that_would_be_incomplete_is_not_saved(empty, tmp_path):
    if not shutil.which("docker"):
        pytest.skip("docker is not installed")
    _, cert = _new_key(tmp_path, "mine")
    sealed = tmp_path / "pitstop.dump.cms"
    failed = _run("backup.sh", sealed, DATABASE_URI=empty, BACKUP_CERT=str(cert),
                  GITHUB_ACTIONS="true")
    assert failed.returncode != 0 and not sealed.exists()
    # The public log says what failed and nothing about the database.
    assert "Reading the database failed" in failed.stderr
    assert "host.docker.internal" not in failed.stderr and "vehicles" not in failed.stderr
