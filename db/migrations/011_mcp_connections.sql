-- AI assistants that somebody has connected to PitStop (docs/mcp.md).
--
-- Run by hand on the hosted database, like every migration here. Until it is,
-- the Connections page says so, /mcp answers 503, and nothing else changes.
--
--     psql "$DATABASE_URI" -f db/migrations/011_mcp_connections.sql
--
-- Safe to run again. The names start with mcp_ because this schema is shared
-- with another project.

CREATE TABLE IF NOT EXISTS public.mcp_connections (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Deleting the account ends its connections.
    subject       TEXT NOT NULL REFERENCES public.web_users(subject) ON DELETE CASCADE,
    -- The AUTH_MODE it was made in, and the approval it was made under. Both
    -- have to match still: see db/connections.py.
    auth_mode     TEXT NOT NULL,
    approved_at   TIMESTAMPTZ NOT NULL,
    client_id     TEXT NOT NULL,
    can_write     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- NULL until the assistant collects its keys.
    connected_at  TIMESTAMPTZ,
    last_used_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS mcp_connections_subject ON public.mcp_connections (subject);

-- Every code and token, as a SHA-256 hash: reading this table gives nobody
-- access. The values are 256 random bits, so a plain hash is enough.
CREATE TABLE IF NOT EXISTS public.mcp_keys (
    hash           TEXT PRIMARY KEY,
    connection_id  UUID NOT NULL REFERENCES public.mcp_connections(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL CHECK (kind IN ('code', 'access', 'refresh')),
    expires_at     TIMESTAMPTZ NOT NULL,
    -- A code or refresh token works once. Used ones are kept until they
    -- expire, because seeing one again means that somebody copied it.
    used_at        TIMESTAMPTZ,
    -- Codes only.
    redirect_uri   TEXT,
    code_challenge TEXT
);

CREATE INDEX IF NOT EXISTS mcp_keys_connection ON public.mcp_keys (connection_id);
CREATE INDEX IF NOT EXISTS mcp_keys_expires ON public.mcp_keys (expires_at);

-- No policies: see 006.
ALTER TABLE public.mcp_connections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.mcp_keys ENABLE ROW LEVEL SECURITY;
