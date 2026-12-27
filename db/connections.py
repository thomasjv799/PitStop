"""Connected assistants and their keys (db/migrations/011_mcp_connections.sql).

Every read joins the account and compares three things: it is approved, the
approval is the one the connection was made under, and AUTH_MODE has not
changed. So revoking somebody ends their connections at once, and approving
them again does not quietly bring the old ones back.

Callers pass plain codes and tokens. Only their hashes go to the database.
"""

import hashlib
import secrets
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

from db.client import _conn

CODE_LIFE = timedelta(minutes=2)
ACCESS_LIFE = timedelta(hours=1)
# From the last refresh, so a connection in use never runs out.
REFRESH_LIFE = timedelta(days=60)
# An assistant that never got our answer asks again with the same refresh
# token. Within this long that is a retry; after it, a copy.
RETRY_WINDOW = timedelta(seconds=30)

# The joins and conditions above, in one place.
_LIVE = """
    FROM mcp_keys k
    JOIN mcp_connections c ON c.id = k.connection_id
    JOIN web_users u ON u.subject = c.subject AND u.approved_at = c.approved_at
    WHERE k.hash = %(hash)s AND k.kind = %(kind)s AND c.auth_mode = %(mode)s
"""


class TablesMissing(RuntimeError):
    """011 has not been applied yet. Ordinary for a while after a deploy."""


@contextmanager
def _cursor():
    try:
        with _conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
    except psycopg2.errors.UndefinedTable as exc:
        raise TablesMissing("the mcp tables do not exist") from exc


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _issue(cur, connection_id: str, kind: str, life: timedelta, **extra) -> str:
    # The prefix lets a person, or a secret scanner, recognise a leaked one.
    secret = f"pitstop_{kind}_{secrets.token_urlsafe(32)}"
    cur.execute(
        """INSERT INTO mcp_keys (hash, connection_id, kind, expires_at, redirect_uri, code_challenge)
           VALUES (%s, %s, %s, now() + %s, %s, %s)""",
        (_hash(secret), connection_id, kind, life,
         extra.get("redirect_uri"), extra.get("code_challenge")))
    return secret


def _issue_pair(cur, connection_id: str, can_write: bool,
                renewable: bool = True) -> dict[str, Any]:
    cur.execute("DELETE FROM mcp_keys WHERE connection_id = %s AND expires_at < now()",
                (connection_id,))
    return {
        "access": _issue(cur, connection_id, "access", ACCESS_LIFE),
        "refresh": _issue(cur, connection_id, "refresh", REFRESH_LIFE) if renewable else None,
        "can_write": can_write,
    }


def _claim(cur, secret: str, kind: str, mode: str, client_id: str) -> Optional[dict]:
    """Lock a single-use key and return it, or None if it is no good.

    One seen before ends the whole connection: either the assistant or a thief
    has the newer keys, and there is no telling which. Nothing here raises for
    that, because an exception would roll the deletion back.
    """
    # The connection before its keys, which is the order that ending one takes
    # them in. The other way round the two deadlock, and Postgres may cancel
    # the disconnect. A statement of its own, so the next sees what it waited for.
    cur.execute("""SELECT 1 FROM mcp_connections WHERE id =
                   (SELECT connection_id FROM mcp_keys WHERE hash = %s) FOR UPDATE""",
                (_hash(secret),))
    cur.execute(
        f"""SELECT c.id, c.can_write, c.client_id, k.used_at, k.redirect_uri, k.code_challenge,
                   k.expires_at <= now() AS expired,
                   k.used_at < now() - %(retry)s AS copied
            {_LIVE}""",
        {"hash": _hash(secret), "kind": kind, "mode": mode, "retry": RETRY_WINDOW})
    row = cur.fetchone()
    if not row or row["client_id"] != client_id or row["expired"]:
        return None
    if row["used_at"] and (kind == "code" or row["copied"]):
        cur.execute("DELETE FROM mcp_connections WHERE id = %s", (row["id"],))
        return None
    cur.execute("UPDATE mcp_keys SET used_at = COALESCE(used_at, now()) WHERE hash = %s",
                (_hash(secret),))
    return row


def start(subject: str, mode: str, client_id: str, can_write: bool,
          redirect_uri: str, code_challenge: str) -> Optional[str]:
    """Record what somebody just allowed and return the one-time code, or None
    if their approval went away while they were deciding."""
    with _cursor() as cur:
        # Tidy up here: it is the one thing that adds connections. What is left
        # behind is what nobody collected, or has not used for REFRESH_LIFE.
        cur.execute("""
            DELETE FROM mcp_connections WHERE id IN (
                SELECT c.id FROM mcp_connections c
                WHERE c.created_at < now() - interval '10 minutes' AND NOT EXISTS (
                    SELECT 1 FROM mcp_keys k WHERE k.connection_id = c.id
                    AND k.kind = 'refresh' AND k.used_at IS NULL AND k.expires_at > now())
                FOR UPDATE SKIP LOCKED)""")
        cur.execute("""
            INSERT INTO mcp_connections (subject, auth_mode, approved_at, client_id, can_write)
            SELECT subject, %(mode)s, approved_at, %(client)s, %(write)s
            FROM web_users WHERE subject = %(subject)s AND approved_at IS NOT NULL
            RETURNING id""",
            {"mode": mode, "client": client_id, "write": can_write, "subject": subject})
        row = cur.fetchone()
        return row and _issue(cur, row["id"], "code", CODE_LIFE,
                              redirect_uri=redirect_uri, code_challenge=code_challenge)


def exchange(code: str, mode: str, client_id: str, redirect_uri: str,
             code_challenge: str) -> Optional[dict[str, Any]]:
    """The first pair of tokens for a code. A wrong guess uses the code up."""
    with _cursor() as cur:
        row = _claim(cur, code, "code", mode, client_id)
        if not row or row["redirect_uri"] != redirect_uri or not secrets.compare_digest(
                row["code_challenge"], code_challenge):
            return None
        cur.execute("UPDATE mcp_connections SET connected_at = now() WHERE id = %s", (row["id"],))
        return _issue_pair(cur, row["id"], row["can_write"])


def refresh(token: str, mode: str, client_id: str,
            rotate: bool = True) -> Optional[dict[str, Any]]:
    """New tokens for a refresh token. An app that also proves itself with a
    secret keeps the one it has (`rotate=False`), with its time extended:
    copying it is no use without the secret, and Google asks for this."""
    with _cursor() as cur:
        if not rotate:
            cur.execute(f"SELECT c.id, c.can_write {_LIVE} AND c.client_id = %(client)s "
                        "AND k.expires_at > now() FOR UPDATE OF c",
                        {"hash": _hash(token), "kind": "refresh", "mode": mode,
                         "client": client_id})
            row = cur.fetchone()
            if not row:
                return None
            cur.execute("UPDATE mcp_keys SET expires_at = now() + %s WHERE hash = %s",
                        (REFRESH_LIFE, _hash(token)))
            return _issue_pair(cur, row["id"], row["can_write"], renewable=False)
        row = _claim(cur, token, "refresh", mode, client_id)
        return row and _issue_pair(cur, row["id"], row["can_write"])


def authenticate(token: str, mode: str) -> Optional[dict[str, Any]]:
    """Whose access token this is, and what it may do."""
    with _cursor() as cur:
        cur.execute(
            f"""SELECT c.id, c.subject, c.can_write, c.client_id,
                       COALESCE(c.last_used_at < now() - interval '5 minutes', TRUE) AS stale
                {_LIVE} AND k.expires_at > now()""",
            {"hash": _hash(token), "kind": "access", "mode": mode})
        row = cur.fetchone()
        if row and row["stale"]:
            cur.execute("UPDATE mcp_connections SET last_used_at = now() WHERE id = %s",
                        (row["id"],))
        return dict(row) if row else None


def revoke(token: str, client_id: str) -> None:
    """End the connection that either kind of token belongs to."""
    with _cursor() as cur:
        cur.execute(
            """DELETE FROM mcp_connections c USING mcp_keys k
               WHERE k.connection_id = c.id AND k.hash = %s
                 AND k.kind IN ('access', 'refresh') AND c.client_id = %s""",
            (_hash(token), client_id))


def list_for(subject: str, mode: str) -> list[dict[str, Any]]:
    """One person's working connections, newest first."""
    with _cursor() as cur:
        cur.execute("""
            SELECT c.id, c.client_id, c.can_write, c.connected_at, c.last_used_at
            FROM mcp_connections c
            JOIN web_users u ON u.subject = c.subject AND u.approved_at = c.approved_at
            WHERE c.subject = %s AND c.auth_mode = %s AND c.connected_at IS NOT NULL
              AND EXISTS (SELECT 1 FROM mcp_keys k WHERE k.connection_id = c.id
                          AND k.kind = 'refresh' AND k.used_at IS NULL AND k.expires_at > now())
            ORDER BY c.connected_at DESC""", (subject, mode))
        return [dict(r) for r in cur.fetchall()]


def disconnect(connection_id: str, subject: str) -> bool:
    """Only ever one's own."""
    with _cursor() as cur:
        cur.execute("DELETE FROM mcp_connections WHERE id = %s AND subject = %s",
                    (connection_id, subject))
        return cur.rowcount > 0
