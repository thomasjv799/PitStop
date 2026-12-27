# Connecting an AI assistant

PitStop is an MCP server, so Claude, ChatGPT, Gemini and other assistants can
answer questions about the fleet and, if you let them, record renewals. It is
part of the web app: on Vercel it is the same project and the same function,
at `https://<your-app>/mcp`. There is nothing else to host.

## Connect it

Give the assistant that address. PitStop's **Connections** page shows it, with
steps for the common ones. You sign in to PitStop as usual, then a page asks
what the assistant may do. There is no token to copy.

| App | Notes |
| --- | --- |
| Claude, Claude Code | |
| ChatGPT | On the web. OpenAI's help pages name the Business, Enterprise and Edu plans; whether personal plans have it is unclear |
| Codex | |
| Gemini app | On the web, for personal accounts in the US only, according to Google |
| Gemini CLI, Antigravity | |
| VS Code, Cursor, Zed, Copilot CLI, Perplexity, Mistral, Copilot Studio | |
| Apps that run inside a web page, and anything else that speaks MCP over HTTP | |
| Anything that only runs a command | `npx mcp-remote https://<your-app>/mcp` |

Codex, Gemini CLI, Claude Code and mcp-remote have been signed in with for
real. The others follow from what their makers publish and are not tested.

Something that cannot register itself (Gemini Enterprise asks an administrator
for a client id and secret) can be registered by hand. Tick PKCE there too:

```bash
curl -X POST https://<your-app>/oauth/register -H 'Content-Type: application/json' \
  -d '{"client_name": "Gemini Enterprise", "redirect_uris": ["https://vertexaisearch.cloud.google.com/oauth-redirect"]}'
```

## What it may do

| | Tools |
| --- | --- |
| Always | `whats_due`, `list_vehicles`, `get_vehicle`, `list_costs` |
| Only if you tick **Make changes too** | `renew_document`, `pause_reminders`, `resume_reminders`, `add_cost` |
| Never | Deleting, archiving or adding vehicles, managing people, settings |

Without the tick the changing tools are not on the server that the assistant talks to,
so they can be neither seen nor called. Changes are recorded as `mcp:<account>`,
beside `web:` and `discord:`.

What an assistant reads is sent to the company that makes it, under the terms
of the person's own account there. That includes owners' names and policy numbers.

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
which assistants refuse. It is switched off in `AUTH_MODE=dev`.

## How the sign-in works

OAuth 2.1 as in the [MCP authorization spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
of 2026-07-28, with PitStop as its own authorization server
([`web/oauth.py`](../web/oauth.py), [`web/oauth_clients.py`](../web/oauth_clients.py),
[`db/connections.py`](../db/connections.py)).

- **Any app may ask; only a person can say yes.** The consent page is the
  safeguard. It always shows where access goes, and warns about every app that
  is not in `KNOWN`, a list of names PitStop can vouch for because the address
  belongs to that company.
- **Apps with a document** (ChatGPT, Claude, VS Code, Cursor, Zed) are
  identified by its https address. PitStop reads it only for somebody who is
  signed in and approved, only from the public internet, and never follows a
  redirect. The return addresses of the busiest are also kept in `_PINNED`, so
  they work when the document cannot be read.
- **Apps that register** (Gemini, Mistral, Copilot Studio) get a client id that
  is their registration, signed. Nothing is stored. Changing `SESSION_SECRET`
  ends all of these; add PitStop to the app again.
- **PKCE (S256)** is required, codes work once and for two minutes, and a
  `resource`, if the app sends one, has to be this server.
- **Keys:** access for an hour, refresh for 60 days and replaced at every use.
  They are random, and only SHA-256 hashes are stored.
- **A refresh key seen again after 30 seconds ends the connection**, because
  either the app or a thief has the newer one. Within 30 seconds it counts as a
  retry after a lost answer. An app that registered with a secret keeps one
  refresh key instead, which is no use without the secret. Google asks for this.
- Every request reads the connection and the account again.

The tables are left out of the [backup](backups.md): connecting again makes
new keys.
