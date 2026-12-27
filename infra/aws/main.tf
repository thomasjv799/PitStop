data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_availability_zones" "available" {
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  name = "${var.app_name}-${var.environment}"

  # Web runs through Express Mode; the other two are plain Fargate tasks.
  # Each process is given only the secrets it reads.
  processes = {
    web = {
      enabled = var.enable_web
      command = ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
      secrets = ["DATABASE_URI", "SESSION_SECRET", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"]
    }
    bots = {
      enabled = var.enable_bots
      command = ["python", "main.py"]
      secrets = ["DATABASE_URI", "DISCORD_BOT_TOKEN", "GROQ_API_KEY"]
    }
    sweep = {
      enabled = var.enable_sweep
      command = ["python", "-m", "cron.reminder_sweep"]
      secrets = concat(
        ["DATABASE_URI", "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"],
        var.enable_email ? ["RESEND_API_KEY"] : [],
      )
    }
  }

  enabled = { for name, process in local.processes : name => process if process.enabled }
  tasks   = { for name, process in local.enabled : name => process if name != "web" }

  secret_path = "/${var.app_name}/${var.environment}"
  # Names only. The values are created outside Terraform and never read here,
  # which is what keeps them out of the state file.
  secret_arns = {
    for name in distinct(flatten([for process in local.processes : process.secrets])) :
    name => "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.secret_path}/${name}"
  }

  web_environment = { for name, value in {
    AUTH_MODE          = var.auth_mode
    ADMIN_EMAIL        = var.admin_email
    OIDC_ISSUER        = var.oidc_issuer
    OIDC_PROVIDER_NAME = var.oidc_provider_name
    # Without a custom domain the address is only known after the service
    # exists, so the app derives the callback from the request instead.
    OIDC_REDIRECT_URI  = var.domain == "" ? "" : "https://${var.domain}/auth/callback"
    SESSION_HTTPS_ONLY = "1"
    # uvicorn ignores X-Forwarded-* from anyone but localhost by default. TLS
    # ends at the load balancer, so without this the app builds http://
    # callback URLs and the provider refuses them. Only this network is
    # trusted, so a visitor cannot forge their own address.
    FORWARDED_ALLOW_IPS = aws_vpc.this.cidr_block
    PYTHONUNBUFFERED    = "1"
  } : name => value if value != "" }
}

# ── Images ───────────────────────────────────────────────────────────────

resource "aws_ecr_repository" "app" {
  name = local.name
  # A tag always means the same image, so going back to one really goes back.
  image_tag_mutability = "IMMUTABLE"
  # Lets destroy finish. Images can be rebuilt from the repository.
  force_delete = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 20 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 20 }
      action       = { type = "expire" }
    }]
  })
}

# ── Network ──────────────────────────────────────────────────────────────
# Its own small VPC rather than the default one, which an account may not
# have. Public subnets and no NAT gateway, which would cost more than the app;
# nothing can connect in except through the load balancer.

resource "aws_vpc" "this" {
  cidr_block           = "10.40.0.0/16"
  enable_dns_hostnames = true

  tags = { Name = local.name }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id

  tags = { Name = local.name }
}

resource "aws_subnet" "public" {
  count = 2

  vpc_id            = aws_vpc.this.id
  cidr_block        = cidrsubnet(aws_vpc.this.cidr_block, 8, count.index)
  availability_zone = data.aws_availability_zones.available.names[count.index]

  tags = { Name = "${local.name}-public-${count.index}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }

  tags = { Name = "${local.name}-public" }
}

resource "aws_route_table_association" "public" {
  count = 2

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

# For the bots and the sweep. No ingress rule at all, and only the ports they
# use on the way out: HTTPS, and Postgres on either pooler port.
resource "aws_security_group" "tasks" {
  name_prefix = "${local.name}-tasks-"
  description = "Outbound only"
  vpc_id      = aws_vpc.this.id

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_egress_rule" "tasks" {
  for_each = toset(["443", "5432", "6543"])

  security_group_id = aws_security_group.tasks.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = tonumber(each.key)
  to_port           = tonumber(each.key)
}

# ── Cluster and logs ─────────────────────────────────────────────────────

resource "aws_ecs_cluster" "this" {
  name = local.name
}

# Express Mode places its tasks through the FARGATE capacity provider.
resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE"]
}

resource "aws_cloudwatch_log_group" "process" {
  for_each = local.enabled

  name              = "/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}
