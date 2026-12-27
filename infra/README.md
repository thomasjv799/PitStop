# Deploying PitStop

One container image, three places to run it. Every target takes the same
settings and prints the same outputs. Each has its own directory and its own
state, so working on one can never change another.

```bash
make -C infra validate TARGET=selfhosted   # check the files; needs no credentials
make -C infra plan     TARGET=selfhosted   # show what would change
make -C infra deploy   TARGET=selfhosted
```

The other goals are `init`, `output`, `status` and `destroy`. `destroy` makes
you type the target's name.

## Choosing

| | [selfhosted](selfhosted/README.md) | [aws](aws/README.md) | [cloudflare](cloudflare/README.md) |
| --- | --- | --- | --- |
| What it is | Terraform and Docker on a machine you have | Managed containers | Containers behind Cloudflare's network |
| You look after | The machine, its updates, backups | The AWS account | The Cloudflare account |
| Database | Yours, or one it runs for you | Yours | Yours |
| Password-free sign-in for a trial | On localhost only | Never | Never |
| Good for | A home server or a small VPS, and trying it out | An existing AWS account | A domain already on Cloudflare |

Costs are in each target's README. The Vercel deployment in
[docs/deploy-vercel.md](../docs/deploy-vercel.md) is separate and still works,
but it cannot run the bots.

## Settings

Every target is Terraform and takes these as variables in its
`settings.tfvars`. The same name in capitals in the environment wins over the
file.

| Setting | Default | |
| --- | --- | --- |
| `app_name`, `environment` | `pitstop`, `production` | Name everything that is created |
| `domain` | empty | The public name |
| `image` | | Which container image to run |
| `auth_mode` | `google` | Or `oidc`. `dev` and `mock` have no password, so only selfhosted allows them, and only without a domain |
| `admin_email` | | The first administrator |
| `oidc_issuer`, `oidc_provider_name` | Google | The sign-in provider |
| `enable_web` | `true` | |
| `enable_bots` | `false` | Discord, and optionally Telegram |
| `enable_sweep` | `false` | Daily reminders at 01:30 UTC. GitHub Actions already sends them, so turn that off first |

Secrets have the same names everywhere, no defaults, and are never committed:
`DATABASE_URI`, `SESSION_SECRET`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
`DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `GROQ_API_KEY`, `RESEND_API_KEY`.
The self-hosted target keeps them in `settings.tfvars` and in its state file,
both on the server and ignored by git.

## Moving from one target to another

The database is outside all of this, so the old and the new target can run side
by side on the same data. (The exception is the self-hosted target's bundled
Postgres. Move that data first; its README says how.)

1. Deploy the new target with `enable_bots` and `enable_sweep` off. Two copies
   of the bots would both answer every message.
2. Give it the same `SESSION_SECRET` and nobody has to sign in again.
3. Open its `web_url` and check that `/healthz` says `"status":"ok"`. The status
   code is 200 even when it is misconfigured or cannot log in to the database,
   so read the body.
4. Add the new `https://<domain>/auth/callback` to the sign-in provider and
   leave the old one there.
5. Turn the bots and the sweep off on the old target, then on for the new one.
6. Move the DNS record. Wait at least as long as its TTL.
7. `make -C infra destroy TARGET=<old>`, then remove the old callback address.

Until step 7, going back is moving the DNS record back.

## From GitHub

**Actions, Deploy, Run workflow.** Pick a target and an action. The default,
`validate`, changes nothing and needs nothing. `plan` and `deploy` read from the
GitHub environment named after the target. Create it under Settings,
Environments, add yourself as a required reviewer, and limit it to `main` and to
tags named `v*`.

| Target | Secrets | Variables |
| --- | --- | --- |
| selfhosted | `SSH_HOST`, `SSH_USER`, `SSH_PRIVATE_KEY`, `SSH_KNOWN_HOSTS` | optional `SSH_PORT`, `DEPLOY_PATH` |
| aws | `TF_BACKEND_HCL`, `ADMIN_EMAIL` | `AWS_ROLE_ARN`, `AWS_REGION`, any setting above in upper case |
| cloudflare | `CLOUDFLARE_API_TOKEN`, `TF_BACKEND_HCL`, `ADMIN_EMAIL` | `CLOUDFLARE_ACCOUNT_ID`, any setting above in upper case |

The application secrets are not among them. Each target keeps its own copy, set
once as its README describes, so a deploy never handles them.

`deploy` builds the image from the chosen commit and pushes it to
`ghcr.io/<owner>/<repo>:<commit>`. A new GHCR package is private, so either make
it public or give the target a way to pull it. AWS can only use a public one.

To roll back, tag the commit that worked (`git tag v1.2 <commit>`, then push the
tag) and run the workflow from that tag. An image that is already published is
used again, not rebuilt.

`TF_BACKEND_HCL` is the text of a Terraform backend file, saying where the state
is kept. The runner is deleted after each run and state left on it would go too,
so aws and cloudflare refuse to deploy without it. For Cloudflare it can point
at an R2 bucket; its README has an example. A self-hosted server keeps its own
state and does not need this.

The Cloudflare token needs Workers Scripts, Containers and Secrets Store, each
at Edit.

This repository is public and so are its job logs. Secrets are masked in them;
addresses and domains are not.
