# Rules about a value that is wrong whatever else is true live here, and every
# goal applies them. What is missing, and every rule about a secret, is in
# local.problems in main.tf. That way a half-configured stack can still be
# removed, and Terraform never quotes the line a secret is on, which it does
# when a rule here is broken.

# ── The contract: the same names in every target ─────────────────────────

variable "app_name" {
  description = "First half of every container, network and volume name."
  type        = string
  default     = "pitstop"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.app_name))
    error_message = "app_name must be lower-case letters, digits and hyphens."
  }
}

variable "environment" {
  description = "Second half of every name."
  type        = string
  default     = "production"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.environment))
    error_message = "environment must be lower-case letters, digits and hyphens."
  }
}

variable "domain" {
  description = "Public host name, without a scheme. Empty means this machine only."
  type        = string
  default     = ""

  validation {
    condition     = var.domain == "" || can(regex("^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$", lower(var.domain)))
    error_message = "domain must be a bare name such as pitstop.example.com, without https:// or a path."
  }
}

variable "image" {
  description = "Container image. A name ending in :local is built from this checkout, anything else is pulled."
  type        = string
  default     = "pitstop:local"

  validation {
    condition     = var.image != ""
    error_message = "image must not be empty."
  }
}

variable "auth_mode" {
  description = "google, or oidc for any other provider. dev and mock have no password."
  type        = string
  default     = "google"

  # Spelled exactly, because the app reads both a blank value and DEV as dev.
  validation {
    condition     = contains(["google", "oidc", "dev", "mock"], var.auth_mode)
    error_message = "auth_mode must be google, oidc, dev or mock, in lower case."
  }

  validation {
    condition     = var.domain == "" || !contains(["dev", "mock"], lower(trimspace(var.auth_mode)))
    error_message = "This auth_mode signs anyone in with no password, so it cannot be used with a domain. Use google or oidc."
  }
}

variable "admin_email" {
  description = "Approved as an admin on first sign-in."
  type        = string
  default     = ""
  sensitive   = true # an address, and plans end up in public CI logs
}

variable "oidc_issuer" {
  description = "Issuer URL. Empty means Google."
  type        = string
  default     = ""

  validation {
    condition     = var.oidc_issuer == "" || startswith(var.oidc_issuer, "https://")
    error_message = "oidc_issuer must start with https://."
  }

  validation {
    condition     = var.oidc_issuer != "" || var.auth_mode != "oidc"
    error_message = "oidc_issuer is required when auth_mode is oidc."
  }
}

variable "oidc_provider_name" {
  description = "Name shown on the sign-in button. Empty means Google."
  type        = string
  default     = ""
}

variable "enable_web" {
  description = "Run the web app and the proxy in front of it."
  type        = bool
  default     = true
}

variable "enable_bots" {
  description = "Run the Discord bot. Only one copy may exist anywhere, so stop it elsewhere first."
  type        = bool
  default     = false
}

variable "enable_sweep" {
  description = "Run the daily reminder sweep at 01:30 UTC. Off because GitHub Actions already does."
  type        = bool
  default     = false
}

# ── Secrets, under the same names as everywhere else ─────────────────────

variable "database_uri" {
  description = "A database you already have. Leave empty with enable_postgres."
  type        = string
  default     = ""
  sensitive   = true
}

variable "session_secret" {
  type      = string
  default   = ""
  sensitive = true
}

variable "oidc_client_id" {
  type      = string
  default   = ""
  sensitive = true
}

variable "oidc_client_secret" {
  type      = string
  default   = ""
  sensitive = true
}

variable "discord_bot_token" {
  type      = string
  default   = ""
  sensitive = true
}

variable "discord_channel_id" {
  type      = string
  default   = ""
  sensitive = true
}

variable "groq_api_key" {
  type      = string
  default   = ""
  sensitive = true
}

variable "resend_api_key" {
  description = "No email is sent while this is empty."
  type        = string
  default     = ""
  sensitive   = true
}

# ── Self-hosted only ─────────────────────────────────────────────────────

variable "docker_host" {
  description = "Where Docker runs. Empty means wherever the docker command points now."
  type        = string
  default     = ""

  validation {
    condition     = var.docker_host == "" || can(regex("^(unix|ssh|tcp)://", var.docker_host))
    error_message = "docker_host must start with unix://, ssh:// or tcp://."
  }
}

variable "http_port" {
  description = "Port on this machine when domain is empty."
  type        = number
  default     = 8080
}

variable "public_bind" {
  description = "Address to listen on when domain is set."
  type        = string
  default     = "0.0.0.0"
}

variable "public_http_port" {
  type    = number
  default = 80
}

variable "public_https_port" {
  type    = number
  default = 443
}

variable "edge_subnet" {
  description = "The network between the proxy and the web app."
  type        = string
  default     = "10.231.24.0/28"
}

variable "proxy_ip" {
  description = "The proxy's address inside edge_subnet, the only one the web app trusts."
  type        = string
  default     = "10.231.24.10"
}

variable "oidc_redirect_uri" {
  description = "Set only when another proxy is in front. Otherwise worked out from domain."
  type        = string
  default     = ""
}

variable "enable_postgres" {
  description = "Run the database here too."
  type        = bool
  default     = false
}

variable "postgres_password" {
  type      = string
  default   = ""
  sensitive = true
}

variable "enable_telegram" {
  type    = bool
  default = false
}

variable "telegram_bot_token" {
  type      = string
  default   = ""
  sensitive = true
}

variable "telegram_chat_id" {
  type      = string
  default   = ""
  sensitive = true
}

variable "cron_notify_platform" {
  description = "Where the reminders go."
  type        = string
  default     = "discord"

  validation {
    condition     = contains(["discord", "telegram"], var.cron_notify_platform)
    error_message = "cron_notify_platform must be discord or telegram."
  }
}

variable "cron_notify_chat_id" {
  description = "A channel or chat for the reminders, when not the usual one."
  type        = string
  default     = ""
  sensitive   = true
}

variable "enable_email" {
  description = "false keeps resend_api_key but sends no email."
  type        = bool
  default     = true
}

variable "email_from" {
  type      = string
  default   = ""
  sensitive = true
}

variable "email_to" {
  type      = string
  default   = ""
  sensitive = true
}

variable "email_offsets" {
  type    = string
  default = "-7,-1"
}

variable "web_soon_days" {
  type    = number
  default = 30
}
