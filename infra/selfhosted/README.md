# Self-hosted

Terraform and Docker on one machine: a VPS, a home server, or your laptop for a
look around.

## Try it on your own machine

You need Docker, Terraform 1.11 or newer, and this repository.

```bash
make -C infra init TARGET=selfhosted
```

In `infra/selfhosted/settings.tfvars` set `auth_mode = "dev"` and
`enable_postgres = true`, and give `session_secret` and `postgres_password` a
value each from `openssl rand -hex 32`. Then:

```bash
make -C infra deploy TARGET=selfhosted
docker exec pitstop-production-web python -m scripts.seed_demo   # optional demo data
```

Open http://localhost:8080. Nobody else can: without a domain it listens on
this machine only, which is why sign-in with no password is allowed there.

## Put it on the internet

1. Point a DNS name at the machine and open ports 80 and 443 (443 for UDP too).
2. Set `domain`, `auth_mode = "google"`, `admin_email`, `oidc_client_id` and
   `oidc_client_secret`. [docs/google-oauth.md](../../docs/google-oauth.md) covers the
   Google side. The callback address is `https://<domain>/auth/callback`.
3. Set `database_uri`, or keep `enable_postgres = true`.
4. `make -C infra plan TARGET=selfhosted`, then `deploy`. It does not ask before
   it changes things, so read the plan first.

The certificate is fetched and renewed for you. Cookies become https-only and
the callback address is worked out from `domain`. With a domain set,
`auth_mode` `dev` and `mock` are refused.

A database you bring yourself is never migrated for you, since it may be shared.
Do that by hand with `python -m scripts.migrate --yes`. The bundled one is
migrated whenever the image or its own container changes.

## What runs

Every name starts with `<app_name>-<environment>`, so `pitstop-production-web`.

| Container | When | |
| --- | --- | --- |
| `caddy` | `enable_web` | The only thing with open ports. HTTPS and the proxy |
| `web` | `enable_web` | The app |
| `bots` | `enable_bots` | Discord, and Telegram if enabled |
| `sweep` | `enable_sweep` | Runs the reminders at 01:30 UTC |
| `postgres` | `enable_postgres` | Postgres 17 |
| `migrate` | with `postgres` | Runs for each new image or database container, then exits |

None of them runs as root. Each has a read-only filesystem, no Linux
capabilities, a memory limit and rotated logs. Postgres is on a network with no
way out.

**The sweep** also runs when it starts, if it is past 01:30 UTC, so a machine
that was off at half past one sends that day's reminders late and not a day
late. It looks back two days, so a machine that is off for longer does lose some.
Anything already sent is not sent again.
Disable the GitHub Actions "Reminder Sweep" workflow before turning this on.

## Secrets and state

`settings.tfvars` holds your secrets. Terraform copies them, unencrypted, into
`<name>.tfstate` and its backup in this folder. Git ignores all three and
`run.sh` makes them readable by you alone. Do not share them.

**Keep `<name>.tfstate`**, `pitstop-production.tfstate` for example. It is how
Terraform knows which containers are its own. If it is lost, the next deploy or
destroy stops and says so. Nothing in the database is lost: remove the
containers and networks by hand, then deploy again.

```bash
docker rm -f $(docker ps -aq --filter label=pitstop.stack=pitstop-production)
docker network rm pitstop-production_edge pitstop-production_workers pitstop-production_data
```

The two volumes, `<name>_postgres_data` and `<name>_caddy_data`, are left out of
Terraform on purpose, so that no `terraform destroy` can delete them.

## Day to day

```bash
./run.sh status                          # containers, and the app's own health report
docker logs -f pitstop-production-web
```

Change `settings.tfvars` and run `deploy` again. Turning a service off there
removes it. A setting exported in capitals (`HTTP_PORT=9000`) wins over the file.

**Update.** `git pull`, then `deploy`. With a published image, change `image`
instead.

**Roll back.** Check out the previous commit and `deploy`, or put the previous
`image` back. The image is built or pulled, and the bundled database migrated,
before anything else is touched. If either fails, the old version keeps running.
If the new version does not become healthy, or the bots keep exiting, `deploy`
fails and says why, but the old one is already gone, so roll back then.
Migrations are not undone; they are written so that older code keeps working.

**Back up** the bundled database. Nothing else does:

```bash
docker exec pitstop-production-postgres pg_dump -U pitstop --no-owner pitstop > pitstop.sql
```

That file is also how to move the data somewhere else: `psql "$NEW_URI" -f
pitstop.sql` into an empty database, then set `database_uri` and
`enable_postgres = false`.

**Remove.** `destroy` removes the containers and networks and keeps the database
and certificates. `DELETE_DATA=yes make -C infra destroy TARGET=selfhosted`
deletes those as well, and there is no undo.

## Coming from the Docker Compose version

The volumes have the same names, so the data carries over.

1. `docker compose -p pitstop-production down`. Do not add `-v`, which deletes
   the data.
2. `./run.sh init`, then copy each value from `.env` into `settings.tfvars`. The
   names are the same in lower case, and text goes in double quotes. Keep the
   same `postgres_password`.
3. `./run.sh deploy`, then delete `.env`.

## Deploying from GitHub

Once, on the server: install Docker and Terraform, make `/opt/pitstop` belonging
to the user you will connect as (that user needs to be able to run both), copy
this directory into it, run `./run.sh init` and fill in `settings.tfvars`. If
the image is private, run `docker login ghcr.io` there with a token that can only
read packages.

Then add the four `SSH_…` secrets to the `selfhosted` GitHub environment. Take
`SSH_KNOWN_HOSTS` from a machine that already trusts the server
(`ssh-keygen -F <host>`), not from a fresh `ssh-keyscan`, which would trust
whoever answers. Being able to run Docker is as good as being root, so treat
that key as a root password.

The workflow sends the name of the image and the Terraform files, which replace
every `.tf` file in that directory. Settings,
secrets and state stay on the server, and only the `image` line is changed,
after a deploy that worked. The job log is public for a public repository. It
shows the plan with every secret hidden, but never the containers' logs: read
those on the server. For an arm64 server set the repository variable
`DEPLOY_RUNNER` to `ubuntu-24.04-arm`.

## Another machine over SSH

`docker_host = "ssh://user@server"` runs everything on that machine from this
one. Your SSH key and `known_hosts` must already work without a question.
Settings and state stay here, and without a `domain` the port opens on the
server's own localhost.

Run `destroy` before you change `docker_host`, or switch the docker command to
another machine. Otherwise the old stack keeps running where it was, and two
bots would answer every message.

## Cost

Your own machine: electricity. A VPS with 1 GB of memory is enough for the web
app and bots, and 2 GB with the bundled database, which is usually around 4 to
10 US dollars a month. Check current pricing.

## Limits

- One machine. A deploy means a few seconds of downtime, and if the machine is
  down so is everything on it.
- Two stacks on one machine need a different `environment`, ports, `edge_subnet`
  and `proxy_ip`. Only one can hold ports 80 and 443. To remove the one in
  `settings.tfvars` after renaming it, use the old name:
  `ENVIRONMENT=production ./run.sh destroy`.
- Behind another proxy or a tunnel, leave `domain` empty, point it at
  `127.0.0.1:8080`, use `auth_mode = "google"` and set `oidc_redirect_uri` to the
  public callback address, which also makes the cookies https-only.
- Use `run.sh`, not `terraform apply`. The Docker provider cannot limit the
  number of processes in a container, so `run.sh` does that after each deploy
  (200 each, except for the short-lived `migrate`). It also builds the image,
  runs the migration while the old version is still up, and notices a bot that
  keeps exiting.
- `caddy:2-alpine` and `postgres:17-alpine` are fetched once. For a newer one,
  `docker pull` it and `deploy`.

## What has not been tried

All of `run.sh` and `remote.sh` was run on a Mac with Docker Desktop, including
failed migrations, crashing bots, data kept across a destroy, a move from the
Compose version, and `ssh://` to a test SSH server. Still unproven:

- an ordinary Linux server. If `plan` always shows a change there right after a
  `deploy`, Docker picked a default that differs from the one written down in
  `containers.tf`
- a certificate from a real authority. HTTPS was tried with Caddy's own
- the GitHub workflow against a real server
- the bots with real tokens. The sweep ran, with no reminders due
- `cgroup` limits and volume ownership with rootless Docker or Podman
