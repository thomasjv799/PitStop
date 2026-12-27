# AWS

Runs the PitStop image on Amazon ECS with Fargate. The web app uses
[ECS Express Mode](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-overview.html),
which supplies the load balancer, certificate and an HTTPS address without a
domain. (App Runner used to do this job; AWS
[closed it to new customers](https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html).)

**None of this has been applied to a real account.** See
[what has not been tried](#what-has-not-been-tried).

## What it creates

| Part | When |
| --- | --- |
| ECR repository: scanned on push, tags cannot be overwritten, last 20 images kept | always |
| VPC with two public subnets, no NAT gateway; an empty ECS cluster | always |
| Web: an Express Mode service, 1 to 2 tasks. ECS adds the load balancer, certificate, scaling and security groups | `enable_web` (on) |
| Bots: one Fargate task, nothing can connect to it, never two at once | `enable_bots` (off) |
| Sweep: a Fargate task started by EventBridge Scheduler at 01:30 UTC | `enable_sweep` (off) |
| A log group kept 30 days and an execution role for each enabled process | with the process |

The network is its own rather than the default VPC, because an account may not
have one and because the web app then knows exactly which addresses to trust
for forwarded headers.

## Rough monthly cost

List prices for a small region; **check current pricing** for yours
([Fargate](https://aws.amazon.com/fargate/pricing/),
[load balancer](https://aws.amazon.com/elasticloadbalancing/pricing/),
[public IPv4](https://aws.amazon.com/vpc/pricing/)).

| Item | About |
| --- | --- |
| Web task, 0.25 vCPU and 0.5 GB, always on | $9 |
| Load balancer | $17 to $22 |
| Public IPv4 addresses, two or three for the balancer and one per task | $11 to $15 |
| Bots, 0.25 vCPU and 1 GB plus an address | $15 |
| Sweep, a minute a day | cents |

Roughly $40 for the web app, $55 with the bots. The load balancer and the
addresses cost the same however little the app is used.

## Deploy

Needs Terraform 1.11+, the AWS CLI signed in, and Docker to push the image.

1. Settings. No secrets go in this file, and git ignores it.

   ```bash
   cd infra/aws
   cp settings.tfvars.example settings.tfvars   # fill in admin_email and aws_region
   ```

   The environment wins over the file, under the same names in capitals
   (`IMAGE`, `ADMIN_EMAIL`, `ENABLE_BOTS`).

2. Create the registry, with nothing running yet.

   ```bash
   ENABLE_WEB=false ./run.sh deploy
   ```

3. Build and push. The architecture must match `cpu_architecture`; a Mac builds
   ARM unless told otherwise.

   ```bash
   repo="$(terraform output -raw image_repository)"
   tag="$(git rev-parse --short HEAD)"
   aws ecr get-login-password --region ap-south-1 |
     docker login --username AWS --password-stdin "${repo%%/*}"
   docker build --platform linux/amd64 -t "$repo:$tag" ../..
   docker push "$repo:$tag"
   ```

4. Put `<repo>:<tag>` in `settings.tfvars` as `image`.

5. Set the [secrets](#secrets) and deploy.

   ```bash
   ./run.sh secrets
   ./run.sh plan
   ./run.sh deploy
   ./run.sh status
   ```

6. Register `<web_url>/auth/callback` with the identity provider.

To use an image from somewhere else, it must be publicly readable. The roles
can pull only from this repository, and no registry login is configured.

## Secrets

Kept in SSM Parameter Store as `SecureString`, under
`/<app_name>/<environment>/<NAME>`. Terraform is given only the names, so no
value reaches the state file. ECS reads them when a task starts
([how](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/secrets-envvar-ssm-paramstore.html)),
and each process can read only its own.

| Process | Needs |
| --- | --- |
| web | `DATABASE_URI` `SESSION_SECRET` `OIDC_CLIENT_ID` `OIDC_CLIENT_SECRET` |
| bots | `DATABASE_URI` `DISCORD_BOT_TOKEN` `GROQ_API_KEY` |
| sweep | `DATABASE_URI` `DISCORD_BOT_TOKEN` `DISCORD_CHANNEL_ID`, and `RESEND_API_KEY` with `enable_email` |

Set the ones the enabled processes need. It asks for each without showing it,
and passes it to `aws ssm put-parameter` on standard input, so a value lands in
neither the shell history nor the process list.

```bash
./run.sh secrets
```

`DATABASE_URI` must be the pooler address: these subnets are IPv4 only.

A changed secret reaches the app when its task restarts:

```bash
aws ecs update-service --cluster pitstop-production \
  --service pitstop-production-web --force-new-deployment
```

## State

By default state is a file in this folder, which is fine for one person on one
machine. To share it, or to deploy from CI (`run.sh` refuses to without it),
create a private, versioned S3 bucket and a `backend.hcl` here, which git
ignores. `TF_BACKEND_CONFIG=/path/to/file` works too.

```hcl
bucket       = "your-state-bucket"
key          = "pitstop/production/aws.tfstate"
region       = "ap-south-1"
encrypt      = true
use_lockfile = true
```

Locking uses [S3 itself](https://developer.hashicorp.com/terraform/language/backend/s3#state-locking);
no DynamoDB table is needed. If local state already exists, `./run.sh init`
stops and says so; move it once with
`terraform init -migrate-state -backend-config=backend.hcl`.

## Roll back

Set `image` to the previous tag and run `./run.sh deploy`. Tags cannot be
overwritten, so the old tag is the old image. If a new web version never
becomes healthy, Express Mode keeps the old one serving. Database migrations
are separate and do not roll back.

`./run.sh destroy` removes everything here except the secrets, which are
deleted with `aws ssm delete-parameter`.

## Custom domain

`domain` sets the address and the sign-in callback, but Express Mode has
[no setting for a domain](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-advanced-customization.html#express-service-add-custom-domain),
and its listener rule belongs to ECS, so these steps are by hand:

1. Deploy without `domain` first.
2. Request an ACM certificate for the name in the same region.
3. On the load balancer's HTTPS listener, add that certificate, and add the
   name to the host condition of the service's rule.
4. Point DNS at the load balancer.
5. Set `domain`, deploy, and register the new callback.

## Limits

- Only `google` and `oidc` sign-in are accepted. `dev` and `mock` ask for no
  password.
- Before `enable_bots`, stop the bot wherever else it runs, or both will answer.
- Before `enable_sweep`, turn off the GitHub Actions schedule. `reminder_log`
  prevents most duplicates, but two sweeps at the same moment could both send.
- Updating the bots leaves a gap of about a minute, because the old one stops
  first.
- Not included: a web firewall, alarms, a database, private subnets.

## What has not been tried

No AWS account was available. What did run:

- `./run.sh validate`: formatting, schema checks and tests against a mocked
  provider
- the web command behind forwarded headers, on one machine. The sign-in callback
  is `https` only when the sender's network is trusted, as it is set up here
- the script's checks for missing settings, sign-in and missing secrets, the
  last with a stand-in for the `aws` command

Still unproven:

- creating anything: Express Mode, the network, the roles or the schedule
- whether a second `plan` is empty. No security group is set for web, because ECS
  makes its own; the provider may show that as a change each time
- that these permissions are enough in practice, and are not too narrow
- the sign-in callback through the real load balancer
- `./run.sh secrets`, the custom domain steps, the S3 state, and how rollback behaves
- `destroy`. Express Mode removes its load balancer itself; if that is slow,
  deleting the VPC may fail and need a second run

## Sources

[Express Mode resources and defaults](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-work.html),
[Terraform resource](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/ecs_express_gateway_service),
[infrastructure role](https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AmazonECSInfrastructureRoleforExpressGatewayServices.html),
[zone rebalancing](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-rebalancing.html),
[Scheduler and ECS](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/tasks-scheduled-eventbridge-scheduler.html)
