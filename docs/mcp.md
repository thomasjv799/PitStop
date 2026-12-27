# Connecting Claude

PitStop is an MCP server, so Claude can answer questions about the fleet and,
if you let it, record renewals. It is part of the web app: on Vercel it is the
same project and the same function, at `https://<your-app>/mcp`. There is
nothing else to host.

## Connect it

- **Claude app or website:** Settings → Connectors → add a custom connector,
  and paste the address from PitStop's **Connections** page.
- **Claude Code:** `claude mcp add --transport http pitstop https://<your-app>/mcp`,
  then type `/mcp` and sign in.

You sign in to PitStop as usual, then a page asks what Claude may do. There is
no token to copy.

## What it may do

| | Tools |
| --- | --- |
| Always | `whats_due`, `list_vehicles`, `get_vehicle`, `list_costs` |
| Only if you tick **Make changes too** | `renew_document`, `pause_reminders`, `resume_reminders`, `add_cost` |
| Never | Deleting, archiving or adding vehicles, managing people, settings |

Without the tick the changing tools are not on the server that Claude talks to,
so they can be neither seen nor called. Changes are recorded as `mcp:<account>`,
beside `web:` and `discord:`.

What Claude reads is sent to Anthropic, under the terms of the person's own
Claude account. That includes owners' names and policy numbers.

## Ending it

- **Connections → Disconnect** ends one connection at once.
- Revoking somebody at `/admin/users` ends all of theirs. Approving them again
  does not bring the old ones back.
- A connection nobody uses for 60 days ends by itself.

## Setting it up

Apply `db/migrations/011_mcp_connections.sql`. Until then the Connections page
says it is not set up, `/mcp` answers 503 to a key, and the rest of the app is
unaffected. There are no new settings, but set `OIDC_REDIRECT_URI`: the public
address comes from it, and behind a proxy the derived one can be `http://`,
which Claude refuses. It is switched off in `AUTH_MODE=dev`.

## How the sign-in works

OAuth 2.1 as in the [MCP authorization spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
of 2026-07-28, with PitStop as its own authorization server
([`web/oauth.py`](../web/oauth.py), [`db/connections.py`](../db/connections.py)).

- **Only Claude can connect.** A client is identified by the https address of a
  document describing it. PitStop knows two, Claude and Claude Code, and holds
  their return addresses itself instead of fetching the document. To add
  another, add it to `CLIENTS`. If Anthropic changes a return address, sign-in
  stops with "did not come from Claude" until that table is updated.
- **PKCE (S256)** is required, codes work once and for two minutes, and a
  `resource`, which Claude always sends, has to be this server.
- **Keys:** access for an hour, refresh for 60 days and replaced at every use.
  They are random, and only SHA-256 hashes are stored.
- **A refresh key seen again after 30 seconds ends the connection**, because
  either Claude or a thief has the newer one. Within 30 seconds it counts as a
  retry after a lost answer.
- Every request reads the connection and the account again.

The tables are left out of the [backup](backups.md): connecting again makes
new keys.
