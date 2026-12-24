# Cloudflare

Runs the PitStop image on [Cloudflare Containers](https://developers.cloudflare.com/containers/),
with a small Worker in front. The app cannot run in a Worker by itself:
psycopg2 is a compiled Python library that needs a real Linux process.

**None of this has been deployed to a real account.** See
[what has not been tried](#what-has-not-been-tried).

Containers have been
[generally available](https://developers.cloudflare.com/changelog/post/2026-04-13-containers-sandbox-ga/)
since April 2026 on the Workers Paid plan. The scheduling policy used here,
`durable_object`, is still marked
[public beta](https://developers.cloudflare.com/containers/configuration/scheduling-policy/).
The older `default` one is deprecated and cannot be switched later, so
starting on it would mean rebuilding.

## What it creates

One Worker named `<app_name>-<environment>`, and up to three containers of
1 GiB each, started from the same image:

| Container | When it runs |
| --- | --- |
| web | From the first visit until 10 minutes after the last (`ENABLE_WEB`, on) |
| bots | Always (`ENABLE_BOTS`, off) |
| sweep | At 01:30 UTC until it finishes (`ENABLE_SWEEP`, off) |

The address is `https://<name>.<your-subdomain>.workers.dev`, or `DOMAIN`.

**Why 10 minutes.** A container is billed while it is up. Ten minutes covers a
visit without a second cold start; the first page after a quiet spell takes
several seconds.

**How the bots stay up.** Nobody sends a bot a request, so Cloudflare would put
it to sleep. A schedule pokes it every five minutes, which also restarts it if
it died, so a crash can mean up to five minutes offline. When you turn the bots
off the schedule goes away and the container stops within about 20 minutes.

**One bot only.** Each container belongs to a Durable Object with a fixed name,
and Cloudflare keeps a single object per name.

## Rough monthly cost

From the [pricing page](https://developers.cloudflare.com/containers/platform/pricing/)
in December 2026; **check current pricing**.

| Item | About |
| --- | --- |
| Workers Paid plan, required | $5 |
| Web, an hour a day | cents beyond what the plan includes |
| Bots, always on | $7 to $10 |
| Sweep, a minute a day | included |

Memory and disk are billed for every second a container is up, processor time
only when used. The bots therefore cost about the same whether busy or idle. A
page left open that keeps asking the server for something keeps web up too.

## Deploy

Needs Node 22.18+ and a Workers Paid account. Docker too, unless `IMAGE` is
already in Cloudflare's registry.

1. Settings. No secrets go in this file, and git ignores it.

   ```bash
   cd infra/cloudflare
   cp settings.env.example settings.env   # fill in IMAGE and ADMIN_EMAIL
   ./run.sh init
   npx wrangler login
   ```

   `IMAGE` is any reference Docker on this machine can pull, or build it here:

   ```bash
   docker build --platform linux/amd64 -t pitstop:"$(git rev-parse --short HEAD)" ../..
   ```

   Deploying copies it to Cloudflare's registry, the only one it runs from. It
   must be `linux/amd64`. A reference of the form
   `registry.cloudflare.com/<account>/<name>@sha256:<digest>` is used as it is.

2. Secrets. This asks for each one that the enabled processes need, without
   showing it. The first prompt offers to create the Worker: say yes.

   ```bash
   ./run.sh secrets
   ```

   They are [Worker secrets](https://developers.cloudflare.com/workers/configuration/secrets/):
   write-only once set, and handed to a container when it starts, each process
   getting only its own. Deploying stops and names any that is missing.
   `RESEND_API_KEY` is optional; set it, if the sweep should send email, with
   `npx wrangler secret put RESEND_API_KEY -c .wrangler/pitstop/wrangler.json`.

   `DATABASE_URI` must be the pooler address. Use the transaction pooler (port
   6543): containers come and go, and each start opens new connections.

3. Deploy.

   ```bash
   ./run.sh plan
   ./run.sh deploy
   ./run.sh status
   ```

4. Register `<web_url>/auth/callback` with the identity provider.

In CI, set `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`. There is no state
file to share: Cloudflare holds the deployed version.

A deployment does not restart running containers. The Worker notices that a
container belongs to an older version, or to older secrets, and replaces it: on
the next visit for web, within five minutes for the bots.

## Roll back

Set `IMAGE` to the previous reference and run `./run.sh deploy`. For the quicker
`npx wrangler rollback -c .wrangler/pitstop/wrangler.json`, the old image must
still be in the registry. Database migrations are separate and do not roll back.

`./run.sh destroy` deletes the Worker, its secrets and its containers. Wrangler
alone leaves the containers running and billed, so check with
`npx wrangler containers list` afterwards. Images stay; remove them with `npx wrangler containers images delete`.

## Trust and headers

TLS ends at Cloudflare and the container speaks plain HTTP, so the app learns
the scheme and the visitor's address only from headers. The Worker throws away
any `X-Forwarded-*` or `Forwarded` header the visitor sent and writes its own,
taking the address from `CF-Connecting-IP`, which Cloudflare sets. That is what
makes it safe for uvicorn to believe them, and what keeps the sign-in callback
on `https`. Nothing can reach the container except through the Worker.

## Why no Terraform, and why Wrangler

Wrangler has to build and upload the image and the Worker in any case, and it
also creates the custom domain and its DNS record. All that would be left for
Terraform is [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/),
a second sign-in in front of the app. That would block calendar apps, which
cannot sign in, from the private calendar link, and it would double the approval step
PitStop already has. If you want it, add it in the Cloudflare dashboard with a
bypass for the calendar path.

Cloudflare now recommends its newer `cf` command for new projects. Wrangler is
used because it is supported, documented for everything here, and has a
`--dry-run` that needs no account.

The settings rules that Terraform checks for AWS are in `render.mjs` here, with
tests in `test/`.

## Limits

- Only `google` and `oidc` sign-in are accepted. `dev` and `mock` ask for no
  password.
- One web container, with no scaling out.
- Cloudflare may restart a container at any time, for example for host upkeep.
- Before `ENABLE_BOTS`, stop the bot wherever else it runs, or both will answer.
- Before `ENABLE_SWEEP`, turn off the GitHub Actions schedule. The sweep must
  finish within 15 minutes, the longest a scheduled run may take.
- `DOMAIN` must be in a zone on the same Cloudflare account.

## What has not been tried

No Cloudflare account was available. What did run, on one machine:

- `./run.sh validate`: types, tests, and a bundle with `--dry-run`, signed out.
- The Worker with a real PitStop container, using `wrangler dev` and Docker.
  Cold start, redirects, cookies and static files worked, and five requests at
  once shared one start. The sign-in callback was `https` with the right host
  even when the visitor sent forged headers. A killed container was replaced on
  the next request, and a new version of the Worker replaced the running one.
  The schedule started the bot and the sweep, and a failing sweep was reported.

Still unproven:

- `deploy`, `secrets`, `status`, `destroy` and rollback against Cloudflare
- the `linux/amd64` build and the copy into Cloudflare's registry. The local
  run used an ARM image
- the bot staying up for days on the five-minute schedule, and stopping after it
  is turned off
- a custom domain, real cold start times, memory use, and the bill
- whether 1 GiB is enough for the bots under load

## Sources

[Container API](https://developers.cloudflare.com/containers/api/durable-object-container/),
[lifecycle](https://developers.cloudflare.com/containers/concepts/architecture/),
[images](https://developers.cloudflare.com/containers/guides/image-management/),
[scheduled containers](https://developers.cloudflare.com/containers/examples/cron/),
[limits](https://developers.cloudflare.com/containers/platform/limits/),
[cron triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/),
[Wrangler configuration](https://developers.cloudflare.com/workers/wrangler/configuration/)
