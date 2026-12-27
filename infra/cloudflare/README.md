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

Terraform creates a Worker named `<app_name>-<environment>`, its version and
deployment, its schedule, its address, and the container application that
Cloudflare bills. The Worker then starts up to three containers of 1 GiB each,
from the same image:

| Container | When it runs |
| --- | --- |
| web | From the first visit until 10 minutes after the last (`enable_web`, on) |
| bots | Always (`enable_bots`, off) |
| sweep | At 01:30 UTC until it finishes (`enable_sweep`, off) |

The address is `https://<name>.<your-subdomain>.workers.dev`, or `domain`,
whose DNS record and certificate Cloudflare adds.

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

Needs Terraform 1.11+, Node 22.18+ and a Workers Paid account. Docker too,
unless `image` is already in Cloudflare's registry.

1. Settings. No secrets go in this file, and git ignores it.

   ```bash
   cd infra/cloudflare
   cp settings.tfvars.example settings.tfvars   # fill in the first three
   ./run.sh init
   npx wrangler login
   ```

   The environment wins over the file, under the same names in capitals
   (`IMAGE`, `ADMIN_EMAIL`, `ENABLE_BOTS`).

   Terraform cannot sign in to Cloudflare itself, so `run.sh` lends it
   Wrangler's sign-in. A `CLOUDFLARE_API_TOKEN` in the environment is used
   instead if there is one. It needs three account permissions, each at Edit:
   Workers Scripts, Containers and Secrets Store.

   `image` is any reference Docker on this machine can pull, or build it here:

   ```bash
   docker build --platform linux/amd64 -t pitstop:"$(git rev-parse --short HEAD)" ../..
   ```

   Cloudflare runs images only from its own registry, and only `linux/amd64`.
   `./run.sh deploy` copies the image there and gives Terraform the digest. An
   image that is already there, as
   `registry.cloudflare.com/<account>/<name>@sha256:<digest>`, is used as it is.

2. The [secrets](#secrets).

   ```bash
   ./run.sh secrets
   ```

3. Deploy.

   ```bash
   ./run.sh plan
   ./run.sh deploy
   ./run.sh status
   ```

4. Register `<web_url>/auth/callback` with the identity provider.

A deployment does not restart running containers. The Worker notices that a
container belongs to an older version and replaces it: on the next visit for
web, within five minutes for the bots.

## Secrets

Kept in Cloudflare's [Secrets Store](https://developers.cloudflare.com/secrets-store/)
(open beta), as `<app_name>_<environment>_<NAME>` with every hyphen turned into
an underscore. Terraform is given only the names, so no value reaches the state
file. The Worker reads them when it starts a container, and hands each process
only its own.

| Process | Needs |
| --- | --- |
| web | `DATABASE_URI` `SESSION_SECRET` `OIDC_CLIENT_ID` `OIDC_CLIENT_SECRET` |
| bots | `DATABASE_URI` `DISCORD_BOT_TOKEN` `GROQ_API_KEY` |
| sweep | `DATABASE_URI` `DISCORD_BOT_TOKEN` `DISCORD_CHANNEL_ID`, and `RESEND_API_KEY` if it should send email |

`./run.sh secrets` asks for each one that the enabled processes use, without
showing it. The value lands in neither the shell history nor the process list.
`plan` and `deploy` stop and name any that is missing.

After changing a secret, run `./run.sh deploy`. Terraform sees that it was
changed, though not to what, and makes a new version, which is what replaces
the running containers.

An account has one store for everything on it. `run.sh` creates it if there is
none, and Terraform never owns it, so `destroy` leaves the secrets alone. Delete
them in the dashboard, or with the ids that the first two commands print:

```bash
npx wrangler secrets-store store list --remote
npx wrangler secrets-store secret list <store id> --remote --per-page 100
npx wrangler secrets-store secret delete <store id> --secret-id <id> --remote
```

Without `--remote` Wrangler only touches a local copy.

`DATABASE_URI` must be the pooler address. Use the transaction pooler (port
6543): containers come and go, and each start opens new connections.

## State

By default state is a file in this folder, which is fine for one person on one
machine. To share it, or to deploy from CI (`run.sh` refuses to without it),
create a private [R2](https://developers.cloudflare.com/r2/) bucket, an R2 API
token for that bucket, and a `backend.hcl` here, which git ignores.
`TF_BACKEND_CONFIG=/path/to/file` works too.

```hcl
bucket       = "your-state-bucket"
key          = "pitstop/production/cloudflare.tfstate"
region       = "auto"
endpoints    = { s3 = "https://<account id>.r2.cloudflarestorage.com" }
access_key   = "..." # or AWS_ACCESS_KEY_ID in the environment
secret_key   = "..." # or AWS_SECRET_ACCESS_KEY
use_lockfile = true

# R2 speaks the S3 protocol but is not AWS.
skip_credentials_validation = true
skip_metadata_api_check     = true
skip_region_validation      = true
skip_requesting_account_id  = true
skip_s3_checksum            = true
```

These come from Cloudflare's
[own instructions](https://developers.cloudflare.com/terraform/advanced-topics/remote-backend/).
Any other S3 bucket works as well, as [the AWS target](../aws/README.md#state)
shows. If local state already exists, `./run.sh init` stops and says so; move it
once with `terraform init -migrate-state -backend-config=backend.hcl`.

One state is one copy. Changing `app_name` or `environment` renames what is
there and does not start a second copy. For that, use another checkout or a
`backend.hcl` with another `key`.

## Roll back

Set `image` to the previous reference and run `./run.sh deploy`. The digest that
ran is printed by each deployment, and using it skips the copy. Database
migrations are separate and do not roll back.

`./run.sh destroy` deletes the container application first, then the Worker, and
then asks Cloudflare whether anything of that name is still there. An
application outlives its Worker and keeps costing money, so if the script
reports one, delete it with `npx wrangler containers delete <id>`. The secrets
stay, and so do the images: `npx wrangler containers images list`, then
`npx wrangler containers images delete <image>:<tag>`.

## Trust and headers

TLS ends at Cloudflare and the container speaks plain HTTP, so the app learns
the scheme and the visitor's address only from headers. The Worker throws away
any `X-Forwarded-*` or `Forwarded` header the visitor sent and writes its own,
taking the address from `CF-Connecting-IP`, which Cloudflare sets. That is what
makes it safe for uvicorn to believe them, and what keeps the sign-in callback
on `https`. Nothing can reach the container except through the Worker.

## What is Terraform and what is not

Everything that exists on Cloudflare because of this target is in Terraform's
state, except the secrets and the copied images.

One object goes through a second provider. Cloudflare's own provider has no
resource for a container application; the
[API reference](https://developers.cloudflare.com/api/resources/containers/subresources/applications/methods/create/)
says creating one "is not implemented in Terraform". It is a single request
though, so `restapi_object` from
[mastercard/restapi](https://registry.terraform.io/providers/Mastercard/restapi/latest)
sends it. That way it is planned and destroyed with the rest, which matters
because it is the part that costs money. Once Cloudflare's provider can do it,
that block and the provider can go.

Three things stay outside, because Terraform has no way to do them:

- Copying the image. `wrangler containers push` knows how to sign in to that
  registry.
- Asking Cloudflare to prepare the image and waiting for it, which Wrangler
  does before each of its own deployments. `api.mjs` makes the same request.
- Bundling the Worker's TypeScript, with esbuild.

Two things differ from what Wrangler would send. Terraform has no field for the
map of image names, so the Worker gets the digest as an ordinary setting,
`IMAGE`. And the Worker finds its containers through `ctx.exports` rather than a
binding, because Cloudflare refuses a version that binds a class no deployment
has created yet.

There is no [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)
in front. It would block calendar apps, which cannot sign in, from the private
calendar link, and double the approval step PitStop already has.

## Limits

- Only `google` and `oidc` sign-in are accepted. `dev` and `mock` ask for no
  password.
- One web container, with no scaling out.
- Terraform does not see changes made in the dashboard to the deployment or the
  container application. If the application was deleted there, `plan` says so.
- Cloudflare may restart a container at any time, for example for host upkeep.
- Before `enable_bots`, stop the bot wherever else it runs, or both will answer.
- Before `enable_sweep`, turn off the GitHub Actions schedule. The sweep must
  finish within 15 minutes, the longest a scheduled run may take.
- `domain` must be in a zone on the same Cloudflare account.

## What has not been tried

No Cloudflare account was available. What did run, on one machine:

- `./run.sh validate`: types, tests, the bundle, formatting, schema checks and
  Terraform's tests against mocked providers
- `run.sh` with the real providers against a stand-in for Cloudflare's API,
  written from the API reference: secrets, first deployment, a second one that
  changed nothing, a new image, a changed secret, bots and sweep on and off, a
  custom domain, a missing secret, and destroy, also when a step was refused or
  the state was lost, and a change of `app_name`. State went through the S3 backend to a stand-in too
- Wrangler 4.177 against the same stand-in, to compare. The schedule, the
  address, the image preparation and the exported class were the same. The
  application request names the script and class, where Wrangler looks up the
  namespace id. Both forms are in the API reference
- the copy of an image, into a local registry
- the Worker with a real PitStop container, using `wrangler dev` and Docker. It
  started from the `IMAGE` setting, with secrets from a local Secrets Store. The
  schedule started the bot, and a new version replaced the running web container.
  The code that starts and replaces a container was reworked after that, and has
  since run only in the unit tests

The stand-in only knows what the documentation says. Still unproven:

- anything against Cloudflare itself. The first thing to watch is whether it
  starts an image that was passed as a setting: the documentation says to take
  the reference from `ctx.container.images`, which holds the same string, and
  Terraform cannot fill that map
- whether creating a version and then deploying it creates the container class.
  Wrangler does both in one request. Its messages say that deploying a version is
  what creates the class, but it refuses to upload a version without an image map
  before the container application exists, which is what Terraform does the first
  time
- whether a second `plan` is empty. That depends on what the real API sends back
- the token permissions, Wrangler's sign-in lent to Terraform, and R2 for state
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
[Workers and Terraform](https://developers.cloudflare.com/workers/platform/infrastructure-as-code/),
[class exports](https://developers.cloudflare.com/durable-objects/reference/durable-objects-migrations/),
[`ctx.exports`](https://developers.cloudflare.com/workers/runtime-apis/context/)
