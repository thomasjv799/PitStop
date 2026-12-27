# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project overview

Smart Reminder System is a self-hosted vehicle document expiry tracker. It has three parts:

1. **Bot** — Telegram + Discord listener with a LangGraph / Groq agent. Users can query vehicle data and update expiry dates in natural language.
2. **Cron** — daily GitHub Actions sweep that fires escalating reminders (Telegram by default) for upcoming and overdue document expirations.
3. **Web** — FastAPI app behind Google sign-in with an admin approval gate: dashboard, fleet matrix, 90-day timeline, per-vehicle detail, and renew / snooze / archive / delete.

## Directory structure

```
ai/                  AIProvider ABC + GroqProvider + LangGraph graph
bot/
  message.py         Platform-agnostic Message dataclass (platform, user_id, chat_id, text)
  telegram_bot.py    python-telegram-bot listener
  discord_bot.py     discord.py listener
  functions.py       LangGraph tools exposed to the LLM
backup/              Nightly encrypted backup and its restore script
cron/
  reminder_sweep.py  Daily sweep — escalating schedule, deduplicates via reminder_log
db/
  client.py          psycopg2 helpers for the public schema
  connections.py     Connected assistants and their hashed keys
utils/
  notify.py          notify(msg, platform, chat_id) — routes to Telegram or Discord
web/
  app.py             FastAPI routes — pages, actions, admin
  pages.py           What routes share: page(), back(), load_fleet(), templates
  auth.py            AUTH_MODE=dev|google|oidc|mock; sign-in + the approval gate
  costs.py           /costs, amount parsing and the yearly sums
  sso_mock.py        The dummy identity provider behind AUTH_MODE=mock
  health.py          The database half of /healthz: cached and time-limited
  oauth.py           Connecting an AI assistant: OAuth for /mcp, /connections
  oauth_clients.py   Which app is asking: documents, registration, KNOWN
  mcp_server.py      The MCP endpoint and its tools
  exports.py         The private calendar feed and the fleet CSV
  palette.py         /palette.json, what Cmd/Ctrl+K searches
  config.py          DOCUMENTS, REMINDER_OFFSETS, SNOOZE_OPTIONS, NAV, Settings
  service.py         Pure view-model builders (no DB) — status, queue, timeline,
                     detail, ladder
  templates/         Jinja2 — _shell (nav), _icons, _macros, _dialog,
                     _delete_dialog, _palette; login, pending, dashboard,
                     fleet, timeline, vehicle, vehicle_form, users, costs
  static/            theme.css (tokens + primitives), app.css, app.js,
                     palette.js
tests/               pytest unit tests
main.py              Entrypoint — starts both bot listeners in threads
```

## Common commands

```bash
pip install -r requirements.txt   # install deps
python main.py                    # run both bots
python -m cron.reminder_sweep     # run cron sweep manually
python -m cron.reminder_sweep --dry-run   # rehearse: send and record nothing
python -m web                     # run the web dashboard on :8000
pytest                            # run tests
```

`tests/test_db.py` and the sweep tests in `tests/test_cron.py` need a live
`DATABASE_URI`; everything else runs offline.

Migrations are applied by hand, in order:

```bash
psql "$DATABASE_URI" -f db/migrations/004_vehicle_archive_and_delete.sql
psql "$DATABASE_URI" -f db/migrations/005_web_users.sql
psql "$DATABASE_URI" -f db/migrations/006_enable_rls.sql
psql "$DATABASE_URI" -f db/migrations/010_vehicle_costs.sql   # the costs page needs it
psql "$DATABASE_URI" -f db/migrations/011_mcp_connections.sql # connecting an assistant needs it
```

**Do not point `DATABASE_URI` at Supabase while running `pytest`.** The tests
in `tests/test_db.py` are marked `integration` and write real rows; they skip
when `DATABASE_URI` is unset, which is why the default is to leave it unset
locally.

## Architecture notes

- **Entry point:** `main.py` runs the Discord bot on the main thread (blocking, required) and starts the Telegram bot in a daemon thread only when `ENABLE_TELEGRAM` is truthy. Telegram is disabled by default (blocked in India).
- **Platform routing:** `bot/message.py` defines `Message(platform, user_id, chat_id, text)`. Both bot listeners normalise incoming messages to this dataclass before passing to the agent. Reply routing uses `msg.platform` + `msg.chat_id` — the agent is platform-agnostic.
- **AI layer:** `GroqProvider` implements the `AIProvider` ABC. The LangGraph graph in `ai/graph.py` has nodes: `load_memory → agent → execute_tools → save_memory`. Tools are defined in `bot/functions.py`.
- **Cron (`cron/reminder_sweep.py`):** Fires at offsets `[-7, -3, -1, 0, +1, +3, +7, +15, +30]` days relative to each document's expiry date. Each `(vehicle_id, expiry_field, expiry_date, trigger_offset)` is unique-constrained in `reminder_log` — if a row already exists the reminder was already sent. Renewing a document (changing the expiry date) naturally creates new rows with the new date, resetting the cycle.
- **Rehearsal and sweep health:** `due_reminders()` is the one selector behind both the sweep and `--dry-run` / `SWEEP_DRY_RUN=1`. A rehearsal writes nothing at all, `ops.job_runs` included, or it would hide that the real sweep has stopped. The dashboard warns when the newest recorded run is over two days old or failed (`service.sweep_health`); unknown shows nothing.
- **Database:** Supabase Postgres 17 — the shared `DropHunter_DB` project (ref and region in the Supabase dashboard, not recorded here — this repo is public), `public` schema, via psycopg2. Moved off the homelab box in Aug 2026 when its SSD failed; the homelab Postgres was the original home and Supabase was only a backup target. Connection string via `DATABASE_URI`.
  - **Use a pooler host.** `db.<ref>.supabase.co` has no A record at all — Supabase made direct connections IPv6-only, with IPv4 a paid add-on — and GitHub-hosted runners and Vercel functions are both IPv4-only. A direct URI there fails to *resolve*, not to authenticate, which reads as a timeout and sends you looking at credentials. Same database, same password, same psycopg2; only the hostname and the `postgres.<ref>` username format differ. Session pooler on 5432 for the sweep and local; transaction pooler on 6543 for serverless.
  - `db.dsn_warning()` detects a direct host and is logged at pool creation and appended to the `OperationalError`, so the failure explains itself. `python -m scripts.check_db` validates a candidate URI — host, port, A/AAAA records, a real query, and whether `web_users` exists — without printing the password.
  - `db/client.py` keeps a `ThreadedConnectionPool` (`DB_POOL_MIN`/`DB_POOL_MAX`), created lazily so importing the module never needs `DATABASE_URI`. A remote database makes the old connect-per-query pattern cost a TLS handshake per call, and a dashboard render makes four.
  - The project is **shared with DropHunter** — `games`, `watches`, `price_history`, `allowed_users` and friends live in the same schema. Migrations here affect that project's database too.
  - `vehicles.status` is `NOT NULL DEFAULT 'ACTIVE'` and every row holds `'ACTIVE'`. Archiving writes `'ARCHIVED'`; restoring writes `'ACTIVE'`, never NULL, which the constraint rejects. Comparisons are case-insensitive.
  - The live `vehicles` table carries eight VAHAN-sourced columns beyond the expiry dates: `manufacturer`, `model`, `emission_norms`, `rto`, `state`, `insurance_company`, `insurance_policy_no`, `permit_no`. `tests/test_schema_contract.py` pins the column list so it cannot drift silently.
  - **Row-level security** is enabled on every table by `006_enable_rls.sql`, with no policies. Supabase exposes `public` through PostgREST to `anon` and `authenticated`; neither role has `BYPASSRLS`, so no policies means no access — which is right, because nothing here uses the anon key. `postgres` (what `DATABASE_URI` connects as) and `service_role` (DropHunter's backup) both carry `BYPASSRLS`, so applications are unaffected. Add policies only if a browser client is ever pointed at this database. Reverse one table with `ALTER TABLE public.<t> DISABLE ROW LEVEL SECURITY;`.
- **Notifications (`utils/notify.py`):** `notify(msg, platform, chat_id)` dispatches to the correct sender. Cron uses `CRON_NOTIFY_PLATFORM` + `CRON_NOTIFY_CHAT_ID` to decide where alerts go (default: Telegram).
- **Web (`web/`):** FastAPI + Jinja2, sharing `db/client.py` with the bots so there is no second path that writes a vehicle row. Pages: `/` dashboard (a heading that says what is due, a 90-day horizon by week, then the queue grouped overdue / this week / this month / paused), `/fleet` (the five-column matrix; cards at 900px and under), `/timeline` (a −60d…+90d rail; a list by month at 1100px and under), `/vehicles/{registration}` (every column plus each document's reminder ladder), `/costs` (a year's spend by month, document and vehicle), `/admin/users`.
- **Web view model (`web/service.py`):** pure functions over plain dicts — no database, no request. Status, chips, the action queue, the horizon, timeline positions and lanes (chips are placed as if the rail were `RAIL_MIN` wide, which the CSS enforces, so they cannot overlap), the ladder and the detail page are all built here, which is where the expiry rules are tested. Routes fetch rows and hand them over; templates render only what comes back.
- **Web auth (`web/auth.py`):** four modes. `AUTH_MODE=dev` signs in as `DEV_USER` with no IdP and treats them as an approved admin — local work only. `AUTH_MODE=google` runs Google's OIDC flow (setup: `docs/google-oauth.md`); `oidc` is the same flow for any other issuer and `mock` a dummy provider (both in `docs/sso.md`). The callback URL is derived from the request unless `OIDC_REDIRECT_URI` is set — behind a TLS-terminating proxy the derived value is `http://` and Google rejects it with `redirect_uri_mismatch`. **Signing in and being allowed to see anything are separate.** Anyone with a Google account can complete the flow and lands in `web_users` with `approved_at` NULL, seeing only `/pending`; an admin approves them at `/admin/users`. `ADMIN_EMAIL` is auto-approved as an admin on its first sign-in only — otherwise nobody could approve the first account. The account is re-read from the database on every gated request, so revoking access takes effect on the next page load. Actions are attributed as `web:<sub>`, matching the bots' `platform:id` shape.
- **Dummy SSO (`web/sso_mock.py`):** `AUTH_MODE=mock` lets anyone sign in as anyone, so `settings.mock_sso_active` also requires `ALLOW_MOCK_SSO=1`, an explicit `SESSION_SECRET` and a non-serverless host; the routes 404 otherwise. Subjects are `mock|<persona>`, or `mock|u-<hash>` for a typed identity. It never bootstraps an admin: Demo Admin exists only because `scripts/seed_demo.py` creates it.
- **Sessions belong to a mode:** `auth.current_user` rejects a session whose `mode` is not the current `AUTH_MODE`, because `account()` treats `dev` as an administrator. Compare modes by name and never as "not dev".
- **`email_verified`:** a missing claim is trusted only when the issuer is Google. Entra ID never sends it, so `ADMIN_EMAIL` cannot bootstrap there; `docs/sso.md` has the one-off SQL.
- **Archive vs delete:** `vehicles.status = 'archived'` hides a vehicle from the fleet, the cron sweep and the bot while keeping the row — reversible, and the default suggestion. Permanent deletion requires the registration typed back and cascades `reminder_log`, `reminder_snooze` and `vehicle_costs`. Both are reachable from the fleet list's per-row actions (edit / archive-or-restore / delete) as well as the vehicle page; `_delete_dialog.html` is shared between the two and filled from the trigger's `data-reg`/`data-nickname`. Every vehicle query filters on `status IS DISTINCT FROM 'archived'`, which leaves rows holding any other value — NULL included — alone.
- **Design:** `web/static/theme.css` holds the tokens, base elements and primitives; `web/static/app.css` holds the shell and page layouts and introduces no colour of its own (`tests/test_web_styles.py` enforces that, the 12px floor, and that only `transform` and `opacity` animate). Each colour is written once as `light-dark(light, dark)`, so a theme only switches `color-scheme`: `data-theme="light"|"dark"` once the viewer picks, the OS otherwise. `applyTheme` in `base.html` runs before first paint so a dark viewer never sees a white flash, and keeps the two `theme-color` metas in step. System font, no third-party request. Red/amber/green mean overdue / due soon / clear and nothing else, bar destructive buttons: errors, account states and the dev banner are ink. The one decorative idea is the number plate, `plate()` in `_macros.html`.
- **Icons:** `_icons.html`, `{{ icon("name", size) }}`, one stroke set. An unknown name draws nothing, so a new `NAV` entry works before it has an icon (the nav key is the icon name).
- **Dialogs:** native `<dialog class="dialog">` opened through `PitStop.dialog.open/close` in `app.js`, or `data-dialog-open="id"` and `data-action="close"` with no script. Centred on a wide screen, animated by CSS; at 640px and under it is a bottom sheet positioned by a spring in `app.js`, because a CSS transition cannot be caught mid-flight or take over a finger's speed. Only `[data-sheet-handle]` drags, so the body scrolls normally. Anything started from the keyboard is instant.
- **Returning after an action:** `_page` gives every template `back`, its own path and query, and the dialogs post it. `_back()` runs everything through `service.safe_back`, which accepts only a path on this site and drops an old `notice`/`error`.
- **Today is Indian time** everywhere in the web app: use `web/pages.py:today()`, never `date.today()`. The hosted app runs on UTC, which is still yesterday in India until 05:30. The SQL in `db/client.py` does the same with `AT TIME ZONE`.
- **The next reminder** comes from `service.next_reminder` only. It follows the sweep: the first offset not yet sent, counting back `REMINDER_CATCH_UP_DAYS`. The dashboard, dialog and vehicle page once worked it out separately and disagreed.
- **Breakpoints are in em**, so larger browser text switches to the narrow layout as a small window does.
- **The phone shell** (900px and under) is a top bar plus a bottom tab bar. The tab bar is a sibling of the other bars, not a child: `backdrop-filter` on an ancestor would become what `position: fixed` is measured from.
- **Vehicle CRUD:** `/vehicles/new` and `/vehicles/{registration}/edit` share `vehicle_form.html`. Validation lives in `service.validate_vehicle` (pure — it never touches the database); the route adds the uniqueness error after asking `db.registration_exists`, and still catches the `UniqueViolation` because that pre-check is racy. Registration marks are normalised to alphanumerics-only uppercase (`kl 04-as 1371` → `KL04AS1371`) so the bot, the sweep and the web app agree on what a vehicle is called. `db.create_vehicle`/`update_vehicle` write only `_WRITABLE_COLS` — identity and lifecycle columns are not form fields.
- **Route order matters:** `/vehicles/new` must stay declared above `/vehicles/{registration}`, or "new" gets matched as a registration.
- **Costs (`web/costs.py`):** what each renewal cost, in `vehicle_costs` (migration `010`). Code ships before its migration, so the table may be absent: `db.CostsTableMissing` is raised, the page explains (admins see the command, members are told to ask), and everything else works. The renew dialog takes an optional cost. It is parsed before the renewal, so a typo changes nothing, and written after it as a separate write, so a failure leaves the renewal standing and the message says the cost was not saved; never fold the two together. Amounts are `Decimal`, matched by a regex before `Decimal` sees them, and shown with Indian grouping by `format_rupees`. A running year is only compared with the same days of the year before. Costs of archived vehicles still count; deleting a vehicle deletes its costs. The bots do not read or write costs.
- **Calendar feed and CSV (`web/exports.py`, `docs/calendar.md`):** `/calendar/<token>.ics` has no sign-in, so the link is a credential. The token is signed, not stored, and carries the subject, the `AUTH_MODE` and `approved_at`; every fetch re-reads the account and any refusal is the same 404. Binding `approved_at` is how one link is replaced without a migration: revoke, then approve again. Never log the path: the route handles its own database errors, and a filter masks uvicorn's access log. Event UIDs come from the vehicle id and the field, so a renewal moves the event. `/fleet.csv` takes the fleet page's `scope`, and `_csv_cell` disarms formulas.
- **MCP server (`web/mcp_server.py`, `web/oauth.py`, `db/connections.py`, `docs/mcp.md`):** `/mcp` is part of the web app, so it runs on Vercel with it: stateless, one MCP app per request, nothing in memory that matters. PitStop is its own OAuth server. Any app may ask (`web/oauth_clients.py`): by a document at an https address, or by registering, where the client id is the signed registration and nothing is stored. The consent page is the safeguard, so it must never show a self-chosen name as a fact; only `KNOWN` names are. Documents are fetched only for an approved, signed-in person, from the address that was checked (`_read_document`); do not fetch anywhere else. A connection without write permission is served by an `MCPServer` that does not hold the changing tools; do not replace that with a check inside a tool. Never add a tool that deletes, archives or touches accounts. The account comes from the token, never a tool argument. Every key lookup goes through `_LIVE`, which binds the approval stamp and `AUTH_MODE`. `_claim` returns None and never raises on reuse, because raising would roll back the deletion that reuse must cause. Tool failures are logged by type only. `_turns` keeps parallel calls inside the pool, which raises when empty. Off in dev mode. Tables may be absent: `connections.TablesMissing`.
- **Command palette (`web/palette.py`, `_palette.html`, `palette.js`):** Cmd+K on Apple, Ctrl+K elsewhere, or any `[data-palette-open]`. It has its own `<dialog>` because it never animates and is never a sheet, and it leaves the key alone while another dialog is open. The index loads once per page view on first open and is searched in the browser; a new page or action goes in `NAV` or `_ACTIONS`. Nicknames are user input, so labels are text nodes, never `innerHTML`. Recent vehicles live in `sessionStorage` under a hash of the account and are cleared at sign-out.
- **Email digest (`utils/email_digest.py`):** one email per sweep, through Resend, from `aiassistant@thomasjvarghese.com` (the `thomasjvarghese.com` domain is verified there). The sweep fires per document, which is right for a chat message and wrong for email — five due documents would be five emails — so the sweep collects what it sent and posts a single digest at the end. `build_digest` is pure and returns `(subject, html, text)`; only `send_digest` touches the network. It swallows its own errors and is called last, because by then the reminders have already gone out and been logged. Skipped entirely when `RESEND_API_KEY` is unset, so local runs never mail anyone. Recipients live in `notification_recipients` and are managed at `/admin/users` — adding someone is a form field, not a redeploy. The managed list is the source of truth; `EMAIL_TO` is the fallback for before anyone is added and for when that one read fails. Addresses are stored lowercased under a unique index on `lower(email)`, so one mailbox receives one copy; re-adding reactivates rather than failing, and `RETURNING (xmax = 0) AS inserted` tells a new recipient from a revived one. **Email fires on only a subset of the nine offsets** — `EMAIL_OFFSETS`, default `-7,-1` (a week before, then the day before). Discord still gets all nine; a chat message is cheap and scrolls away, while at every offset a single unrenewed document would land in the inbox nine times over five weeks. The consequence is that a lapsed document stops emailing after `-1`; add `7` for one follow-up. The footer sentence is generated from whatever `EMAIL_OFFSETS` holds, so the email never describes a cadence it does not have. The `Idempotency-Key` is derived from the payload — day, sorted recipients, subject and text — not from the day alone. Resend answers **409 Conflict** when a key is reused with different content, so a date-only key meant adding a recipient turned a legitimate send into a hard error. Hashing keeps the property that matters (re-running the same sweep does not send twice) without blocking a genuinely different digest. A 409 is now logged as a plain warning rather than a traceback. The HTML is table-and-inline-styles only — no flexbox, grid or stylesheet survives an email client — and header/footer cells carry `colspan="2"` to span the two-column item rows.
- **Backup (`backup/`, `docs/backups.md`):** `.github/workflows/backup.yml` dumps PitStop's six tables every night, test-restores the dump, encrypts it with `backup/public-cert.pem` and keeps it as an artifact for 90 days. The repository is public, so artifacts are too: never upload anything unencrypted, and never print Postgres errors in that log. The private key is the owner's and is not in the repository or in GitHub. A new table must be added to `TABLES` in `backup/common.sh`. DropHunter's `cron/supabase_backup.py` is **not** a backup of this data: it copies the old home server *into* Supabase, which is now the live database, so running it could overwrite live rows. It stays switched off.

## Environment variables

```
DATABASE_URI            postgresql://user:pass@localhost:5432/homelab
DISCORD_BOT_TOKEN       required (primary transport)
DISCORD_CHANNEL_ID      required — cron alert target for Discord
ENABLE_TELEGRAM         1/true/yes to re-enable Telegram (default off; blocked in India)
TELEGRAM_BOT_TOKEN      from @BotFather (only used when ENABLE_TELEGRAM set)
TELEGRAM_CHAT_ID        your chat ID
GROQ_API_KEY            from console.groq.com
AI_PROVIDER             groq
CRON_NOTIFY_PLATFORM    discord | telegram (default discord)
CRON_NOTIFY_CHAT_ID     override for cron chat ID
SWEEP_DRY_RUN           1 to rehearse the sweep (default off)

AUTH_MODE               dev | google | oidc | mock (default dev — signs in as DEV_USER)
ALLOW_MOCK_SSO          1 to permit AUTH_MODE=mock; never on a serverless host
DEV_USER                username used by AUTH_MODE=dev
SESSION_SECRET          required whenever AUTH_MODE is not "dev"
ADMIN_EMAIL             owner's Google address — auto-approved as admin once
OIDC_CLIENT_ID          Google OAuth client id
OIDC_CLIENT_SECRET      Google OAuth client secret
OIDC_ISSUER             defaults to https://accounts.google.com
WEB_HOST / WEB_PORT     dev server bind (default 127.0.0.1:8000)
WEB_SOON_DAYS           "due soon" window in days (default 30)
```

## Identity sequences after a restore

The rows brought back from the DropHunter backup in August 2026 carried explicit ids, which does **not**
advance the identity sequence. `reminder_log` held ids up to 40 while its
sequence sat at 3, so every insert drew an id that already existed and collided
on the primary key.

It failed silently because the insert used `ON CONFLICT DO NOTHING` with no
target, and that swallows *any* unique violation. The sweep sent its reminders,
logged "2 reminder(s) sent", and wrote nothing — so the same reminders would
have fired again every day, forever.

Two guards now:

- `db/client.py` names the intended constraint, so a primary-key collision
  raises instead of disappearing. Pinned by a test.
- `db/migrations/008_resync_identity_sequences.sql` re-syncs every sequence to
  `max(id)`. It is idempotent — **run it after any restore or bulk import.**
  It predates `vehicle_costs`; `010` ends with the same step for that table.

## Reading environment variables

Always through `utils/env.py` (`env_str`, `env_int`, `env_bool`, `env_list`),
never `os.getenv` directly. `os.getenv(name, default)` returns the default
only when a variable is **absent** — present-but-empty comes back as `""`, so
`int(os.getenv("WEB_SOON_DAYS", "30"))` raises rather than yielding 30.

That is not hypothetical: adding a key and leaving the value blank is ordinary
in the Vercel, Railway and GitHub Actions UIs, and it took down the first
Vercel deploy at import time with `FUNCTION_INVOCATION_FAILED`. The helpers
treat blank as absent and a malformed number as absent-with-a-warning, because
a bad tuning value should not stop the app booting.

`tests/test_env.py` imports the whole config with every setting set to the
empty string, which is what the failure actually looked like.

## Sessions on a serverless host

`SESSION_SECRET` must be set explicitly anywhere the app runs as more than one
process — which on Vercel is always. The app generates one when it is missing,
and that is only safe for a single local process, where the cost is that
sessions do not survive a restart. On serverless each instance generates its
own, so a cookie signed by one instance fails to verify on the next: you sign
in, and the second page you open bounces back to `/login`.

This is about how many processes exist, not which auth mode is configured, so
it is enforced in dev mode too. `web/config.py:on_serverless()` detects the
platform from `VERCEL` / `AWS_LAMBDA_FUNCTION_NAME` / `FUNCTION_TARGET` /
`K_SERVICE` and turns a generated secret into a blocking config error there.

## Logging and PII

`utils/redact.py` keeps identifying data out of log lines. This matters most
for the cron sweep, which runs in GitHub Actions on a **public** repository —
its job log is world readable — but the same rule is applied throughout.

- `redact.vehicle(row)` → `#7`. Preferred: an id identifies nobody outside the
  database and debugs just as well. The sweep uses this.
- `redact.reg("KL04AS1371")` → `KL04••••71`, for the web routes that only hold
  the mark. Keeps the RTO prefix and last two digits, enough to tell vehicles
  apart in a log.
- `redact.email(addr)` → `t•••@gmail.com`. The domain survives because "did it
  reach the right provider" is a real question; the local part does not.
- `redact.text(body)` → `<25 chars>`. The bots used to log up to 80 characters
  of whatever a user typed.

Opaque identifiers are deliberately **not** masked: the OIDC subject and the
`web:<sub>` actor string are the audit trail, and masking them would lose who
did what without gaining any privacy.

One known gap: a psycopg2 `UniqueViolation` message embeds the conflicting key
value, so a duplicate-registration error logged with `exc_info` can carry the
mark. That path is web-only, where logs are private to the host.

## Deployment

- **Web app → Vercel.** `api/index.py` is the ASGI entrypoint, `api/requirements.txt` is a **web-only** dependency set (the bots' AI stack would blow past the 250 MB bundle cap for code the web app never calls), and `vercel.json` sets `includeFiles: "web/**"` — without it the app imports fine and then 500s on the first template render. Use Supabase's **transaction** pooler (port 6543) with `DB_POOL_MIN=0`: each invocation may be a fresh instance, and `ThreadedConnectionPool` otherwise opens connections eagerly on every cold start. Full notes in `docs/deploy-vercel.md`.
- **Bots cannot run on Vercel.** `main.py` holds open Discord/Telegram connections; a serverless function is killed between requests. They need a process host.
- **Cron stays on GitHub Actions** and is unaffected by where the web app lives.
- **Other targets → `infra/`.** `make -C infra <goal> TARGET=aws|cloudflare|selfhosted` runs `infra/<target>/run.sh <goal>`. Each target has its own directory and state but the same setting names, secret names and outputs (`web_url`, `target`, `enabled_processes`), so a new setting goes into all three. `validate` must never need credentials: CI runs it for every target it finds.
- **One image, three commands** (`Dockerfile`): the bots by default, `uvicorn web.app:app …` for the web app, `python -m cron.reminder_sweep` for the sweep. Packages are copied by name, so a new top-level package needs a `COPY` line. `scripts/healthcheck.py` reads the body of `/healthz`, because that returns 200 even when misconfigured. `/healthz` also logs in to the database (`web/health.py`): `degraded` means running without a usable database, which the container probes accept on purpose, because a restart would not fix it.
- **Self-hosted (`infra/selfhosted/`)** is Terraform (kreuzwerker/docker) behind Caddy, run only through `run.sh`, which applies in two steps so a failed migration leaves the old version running. Settings and secrets are in `settings.tfvars`, state in `<app>-<environment>.tfstate`; git ignores both. The data volumes are deliberately not Terraform resources, and no `backend "local"` may be declared, because `terraform init` then empties the state. It refuses `auth_mode` dev or mock with a `domain`; the web app trusts `X-Forwarded-*` from Caddy's fixed address alone; the bundled Postgres migrates itself but a `DATABASE_URI` database is never migrated for you. `cron/daily.py` is its scheduler, off by default because GitHub Actions already sweeps.
- **Cloudflare (`infra/cloudflare/`)** is Terraform. The container application goes through the restapi provider because the Cloudflare provider cannot create it. `src/processes.json` is read by both Terraform and the Worker. Secrets live in Cloudflare Secrets Store, and changing one needs a deploy. Never run against a real account yet.
- **Deploy workflow** (`.github/workflows/deploy.yml`) is manual only. `validate` needs nothing; `plan` and `deploy` use the GitHub environment named after the target.

## GitHub Actions

- **Reminder Sweep** (`.github/workflows/reminder_sweep.yml`) — self-hosted runner, runs daily at 07:00 IST (01:30 UTC). Routes to Discord. Secrets: `DATABASE_URI`, `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`.
- `workflow_dispatch` is enabled. A manual run is a rehearsal unless you clear `dry_run`; scheduled runs are always real.
