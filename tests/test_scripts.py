"""The guards on the scripts that write to a database. No database needed."""

from unittest.mock import patch

import pytest

from scripts import migrate, seed_demo

HOSTED = "postgresql://u:p@pooler.example.com:5432/postgres"


@pytest.mark.parametrize("dsn, local", [
    ("postgresql://u:p@localhost:5432/x", True),
    ("postgresql://u:p@127.0.0.1/x", True),
    ("postgresql://u:p@db:5432/x", True),
    (HOSTED, False),
    ("postgresql://u:p@localhost.example.com/x", False),
    ("", False),
])
def test_what_counts_as_local(dsn, local):
    assert migrate.is_local(dsn) is local


def test_migrate_refuses_a_hosted_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URI", HOSTED)
    with patch("scripts.migrate.psycopg2.connect") as connect:
        assert migrate.main([]) == 2
        connect.assert_not_called()


def test_seed_refuses_a_hosted_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URI", HOSTED)
    with patch("scripts.seed_demo.psycopg2.connect") as connect:
        assert seed_demo.main() == 2
        connect.assert_not_called()


def test_migrations_are_numbered_without_gaps_or_repeats():
    numbers = [int(p.name[:3]) for p in migrate.migration_files()]
    assert numbers == list(range(1, len(numbers) + 1))
