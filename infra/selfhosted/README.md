# Self-hosted

Docker Compose on one machine: a VPS, a home server, or your laptop for a look
around.

## Try it on your own machine

You need Docker with Compose 2.24 or newer, and this repository.

```bash
make -C infra init TARGET=selfhosted
```

In `infra/selfhosted/.env` set `AUTH_MODE=dev` and `ENABLE_POSTGRES=true`, and
give `SESSION_SECRET` and `POSTGRES_PASSWORD` a value each from
`openssl rand -hex 32`. Then:

```bash
make -C infra deploy TARGET=selfhosted
infra/selfhosted/run.sh compose exec web python -m scripts.seed_demo   # optional demo data
```

Open http://localhost:8080. Nobody else can: without a domain it listens on
this machine only, which is why sign-in with no password is allowed there.

## Put it on the internet

1. Point a DNS name at the machine and open ports 80 and 443 (443 for UDP too).
2. Set `DOMAIN`, `AUTH_MODE=google`, `ADMIN_EMAIL`, `OIDC_CLIENT_ID` and
   `OIDC_CLIENT_SECRET`. [docs/google-oauth.md](../../docs/google-oauth.md) covers the
   Google side. The callback address is `https://<DOMAIN>/auth/callback`.
3. Set `DATABASE_URI`, or keep `ENABLE_POSTGRES=true`.
4. `make -C infra plan TARGET=selfhosted`, then `deploy`.

The certificate is fetched and renewed for you. Cookies become https-only and
the callback address is worked out from `DOMAIN`. With a domain set,
`AUTH_MODE=dev` and `mock` are refused.

A database you bring yourself is never migrated for you, since it may be shared.
Do that by hand with `python -m scripts.migrate --yes`. The bundled one is
migrated on every deploy.

## What runs

| Service | When | |
| --- | --- | --- |
| `caddy` | `ENABLE_WEB` | The only thing with open ports. HTTPS and the proxy |
| `web` | `ENABLE_WEB` | The app |
| `bots` | `ENABLE_BOTS` | Discord, and Telegram if enabled |
| `sweep` | `ENABLE_SWEEP` | Runs the reminders at 01:30 UTC |
| `postgres` | `ENABLE_POSTGRES` | Postgres 17 in the `postgres_data` volume |
| `migrate` | with `postgres` | Runs once per deploy, then exits |

None of them runs as root. Each has a read-only filesystem, no Linux
capabilities, a memory limit and rotated logs. Postgres is on a network with no
way out.

**The sweep** also runs when it starts, if it is past 01:30 UTC, so a machine
that was off at half past one sends that day's reminders late and not a day
late. It looks back two days, so a machine that is off for longer does lose some.
Anything already sent is not sent again.
Disable the GitHub Actions "Reminder Sweep" workflow before turning this on.

## Day to day

```bash
./run.sh status                 # containers, and the app's own health report
./run.sh compose logs -f web    # anything docker compose can do
```

Change `.env` and run `deploy` again. Turning a service off there stops it.

**Update.** `git pull`, then `deploy`. With a published image, change `IMAGE`
instead.

**Roll back.** Check out the previous commit and `deploy`, or put the previous
`IMAGE` back. The image is built or pulled before anything is stopped. If the
new version does not become healthy, or the bots keep exiting, `deploy` fails
and says why, but the old one is already gone, so roll back then. Migrations are
not undone; they are written so that older code keeps working.

**Back up** the bundled database. Nothing else does:

```bash
./run.sh compose exec -T postgres pg_dump -U pitstop --no-owner pitstop > pitstop.sql
```

That file is also how to move the data somewhere else: `psql "$NEW_URI" -f
pitstop.sql` into an empty database, then set `DATABASE_URI` and
`ENABLE_POSTGRES=false`.

**Remove.** `destroy` removes the containers and networks and keeps the database
and certificates. `DELETE_DATA=yes make -C infra destroy TARGET=selfhosted`
deletes those as well, and there is no undo.

## Deploying from GitHub

Once, on the server: install Docker, make `/opt/pitstop` belonging to the user
you will connect as (that user needs to be able to run Docker), copy this
directory into it, run `./run.sh init` and fill in `.env`. If the image is
private, run `docker login ghcr.io` there with a token that can only read
packages.

Then add the four `SSH_…` secrets to the `selfhosted` GitHub environment. Take
`SSH_KNOWN_HOSTS` from a machine that already trusts the server
(`ssh-keygen -F <host>`), not from a fresh `ssh-keyscan`, which would trust
whoever answers. Being able to run Docker is as good as being root, so treat
that key as a root password.

The workflow sends the compose files and the name of the image. Settings and
secrets stay on the server, and only the `IMAGE` line is changed, after a deploy
that worked. The job log is public for a public repository. It shows the address
and which services run, but never their logs: read those on the server. For an arm64 server set the repository variable `DEPLOY_RUNNER` to
`ubuntu-24.04-arm`.

## Cost

Your own machine: electricity. A VPS with 1 GB of memory is enough for the web
app and bots, and 2 GB with the bundled database, which is usually around 4 to
10 US dollars a month. Check current pricing.

## Limits

- One machine. A deploy means a few seconds of downtime, and if the machine is
  down so is everything on it.
- Two stacks on one machine need a different `ENVIRONMENT`, ports, `EDGE_SUBNET`
  and `PROXY_IP`. Only one can hold ports 80 and 443.
- Behind another proxy or a tunnel, leave `DOMAIN` empty, point it at
  `127.0.0.1:8080`, use `AUTH_MODE=google` and set `OIDC_REDIRECT_URI` to the
  public callback address, which also makes the cookies https-only.
- Use `run.sh`, not `docker compose up`. The compose file starts nothing alone.
