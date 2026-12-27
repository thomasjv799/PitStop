locals {
  name      = "${var.app_name}-${var.environment}"
  domain    = lower(var.domain)
  real_auth = contains(["google", "oidc"], var.auth_mode)
  telegram  = var.cron_notify_platform == "telegram"

  enabled = { web = var.enable_web, bots = var.enable_bots, sweep = var.enable_sweep }

  # Every setting that still has to be filled in for what is enabled. A blank
  # counts as empty, as it does in the app. Names only, which is why it is safe
  # to take the sensitive mark off.
  missing = nonsensitive([for name, needed in {
    database_uri       = !var.enable_postgres && trimspace(var.database_uri) == ""
    postgres_password  = var.enable_postgres && trimspace(var.postgres_password) == ""
    session_secret     = var.enable_web && trimspace(var.session_secret) == ""
    admin_email        = var.enable_web && local.real_auth && trimspace(var.admin_email) == ""
    oidc_client_id     = var.enable_web && local.real_auth && trimspace(var.oidc_client_id) == ""
    oidc_client_secret = var.enable_web && local.real_auth && trimspace(var.oidc_client_secret) == ""
    groq_api_key       = var.enable_bots && trimspace(var.groq_api_key) == ""
    discord_bot_token  = (var.enable_bots || (var.enable_sweep && !local.telegram)) && trimspace(var.discord_bot_token) == ""
    discord_channel_id = var.enable_sweep && !local.telegram && trimspace("${var.cron_notify_chat_id}${var.discord_channel_id}") == ""
    telegram_bot_token = var.enable_sweep && local.telegram && trimspace(var.telegram_bot_token) == ""
    telegram_chat_id   = var.enable_sweep && local.telegram && trimspace("${var.cron_notify_chat_id}${var.telegram_chat_id}") == ""
  } : name if needed])

  # run.sh prints these before it touches Docker.
  problems = concat(
    nonsensitive(var.database_uri != "") && var.enable_postgres ? ["database_uri and enable_postgres = true are both set: clear one of them"] : [],
    # It goes into a URI, where other characters would need escaping.
    nonsensitive(can(regex("^[A-Za-z0-9]*$", var.postgres_password))) ? [] : ["postgres_password must be letters and digits only"],
    length(local.missing) == 0 ? [] : ["missing: ${join(", ", local.missing)}"],
    anytrue(values(local.enabled)) ? [] : ["nothing is enabled: set enable_web, enable_bots or enable_sweep to true"],
  )

  bundled_uri  = "postgresql://pitstop:${var.postgres_password}@postgres:5432/pitstop"
  database_uri = var.enable_postgres ? local.bundled_uri : var.database_uri

  oidc_redirect_uri = var.oidc_redirect_uri != "" || local.domain == "" ? var.oidc_redirect_uri : "https://${local.domain}/auth/callback"

  # Without a password, answer to this machine's own names and no other. A
  # tunnel or a hostile web page then reaches nothing.
  site_address = local.domain != "" ? local.domain : (
    local.real_auth ? ":80" : "http://localhost:80, http://127.0.0.1:80"
  )

  ports = local.domain == "" ? [
    { ip = "127.0.0.1", internal = 80, external = var.http_port, protocol = "tcp" },
    ] : [
    { ip = var.public_bind, internal = 80, external = var.public_http_port, protocol = "tcp" },
    { ip = var.public_bind, internal = 443, external = var.public_https_port, protocol = "tcp" },
    { ip = var.public_bind, internal = 443, external = var.public_https_port, protocol = "udp" },
  ]

  log_opts = { max-size = "10m", max-file = "3" }

  # Kept apart from the environment below, because Terraform will not loop over
  # anything that is marked sensitive.
  processes = {
    web = {
      command  = ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
      memory   = 384
      networks = [one(docker_network.edge[*].id), docker_network.data.id]
    }
    bots = {
      command  = ["python", "main.py"]
      memory   = 512
      networks = [docker_network.workers.id, docker_network.data.id]
    }
    sweep = {
      # Runs cron.reminder_sweep at 01:30 UTC every day.
      command  = ["python", "-m", "cron.daily"]
      memory   = 256
      networks = [docker_network.workers.id, docker_network.data.id]
    }
  }

  email = {
    RESEND_API_KEY = var.resend_api_key
    EMAIL_FROM     = var.email_from
    EMAIL_TO       = var.email_to
    EMAIL_OFFSETS  = var.email_offsets
    ENABLE_EMAIL   = var.enable_email ? "" : "false" # blank means: when there is a key
  }

  chat = {
    DATABASE_URI       = local.database_uri
    DISCORD_BOT_TOKEN  = var.discord_bot_token
    DISCORD_CHANNEL_ID = var.discord_channel_id
    TELEGRAM_BOT_TOKEN = var.telegram_bot_token
    TELEGRAM_CHAT_ID   = var.telegram_chat_id
  }

  # Each process is given only what it reads.
  environment = {
    web = merge(local.email, {
      # Believe X-Forwarded-Proto from Caddy and from nobody else. Without it
      # the app thinks it is on http and builds a callback URL that sign-in
      # providers reject.
      FORWARDED_ALLOW_IPS = var.proxy_ip
      # Whenever visitors arrive over https, including through another proxy.
      SESSION_HTTPS_ONLY = local.domain != "" || startswith(lower(local.oidc_redirect_uri), "https://") ? "1" : ""
      OIDC_REDIRECT_URI  = local.oidc_redirect_uri
      AUTH_MODE          = var.auth_mode
      # The app wants a second switch before it will use mock. Being reachable
      # from this machine only is what that switch is for.
      ALLOW_MOCK_SSO     = var.auth_mode == "mock" && local.domain == "" ? "1" : ""
      SESSION_SECRET     = var.session_secret
      ADMIN_EMAIL        = var.admin_email
      OIDC_ISSUER        = var.oidc_issuer
      OIDC_PROVIDER_NAME = var.oidc_provider_name
      OIDC_CLIENT_ID     = var.oidc_client_id
      OIDC_CLIENT_SECRET = var.oidc_client_secret
      DATABASE_URI       = local.database_uri
      WEB_SOON_DAYS      = tostring(var.web_soon_days)
    })
    bots = merge(local.chat, {
      DB_APP_NAME     = "pitstop-bots"
      GROQ_API_KEY    = var.groq_api_key
      ENABLE_TELEGRAM = tostring(var.enable_telegram)
    })
    sweep = merge(local.chat, local.email, {
      DB_APP_NAME          = "pitstop-sweep"
      CRON_NOTIFY_PLATFORM = var.cron_notify_platform
      CRON_NOTIFY_CHAT_ID  = var.cron_notify_chat_id
    })
  }
}

# ── Images ───────────────────────────────────────────────────────────────
# run.sh builds or pulls the app's image first, so this finds it already here.
# None is deleted with the stack: other things on the machine may use them.

resource "docker_image" "app" {
  name         = var.image
  keep_locally = true

  lifecycle {
    precondition {
      condition     = length(local.problems) == 0
      error_message = join(". ", local.problems)
    }
  }
}

resource "docker_image" "caddy" {
  count = var.enable_web ? 1 : 0

  name         = "caddy:2-alpine"
  keep_locally = true
}

resource "docker_image" "postgres" {
  count = var.enable_postgres ? 1 : 0

  name         = "postgres:17-alpine"
  keep_locally = true
}

# ── Networks ─────────────────────────────────────────────────────────────

# Caddy and the web app only. The address range is fixed because the web app
# has to know which address is the proxy.
resource "docker_network" "edge" {
  count = var.enable_web ? 1 : 0

  name = "${local.name}_edge"

  ipam_config {
    subnet  = var.edge_subnet
    gateway = cidrhost(var.edge_subnet, 1) # Docker's own choice, see containers.tf
  }
}

# A way out to Discord, Groq and Resend, with no way in to the web app.
resource "docker_network" "workers" {
  name = "${local.name}_workers"
}

# The database. No route to the internet.
resource "docker_network" "data" {
  name     = "${local.name}_data"
  internal = true
}
