# ── The contract: the same names in every target ─────────────────────────

variable "app_name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "pitstop"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,18}[a-z0-9]$", var.app_name))
    error_message = "app_name must be 2 to 20 lowercase letters, digits or hyphens, starting with a letter."
  }
}

variable "environment" {
  description = "Second half of every resource name, so two copies can share an account."
  type        = string
  default     = "production"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,18}[a-z0-9]$", var.environment))
    error_message = "environment must be 2 to 20 lowercase letters, digits or hyphens, starting with a letter."
  }
}

variable "domain" {
  description = "Custom host name, without a scheme. Its zone must be on the same account. Empty uses the workers.dev address."
  type        = string
  default     = ""

  validation {
    condition     = var.domain == "" || can(regex("^[a-z0-9.-]+\\.[a-z]{2,}$", var.domain))
    error_message = "domain is a bare host name such as fleet.example.com, with no https:// and no path."
  }
}

variable "image" {
  description = "Container image in Cloudflare's own registry, by digest. run.sh deploy copies any other image there first and passes the digest."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^registry\\.cloudflare\\.com/[^/]+/.+@sha256:[0-9a-f]{64}$", var.image))
    error_message = "image is required. For Terraform it is registry.cloudflare.com/<account>/<name>@sha256:<digest>; ./run.sh deploy takes any image and turns it into that."
  }
}

variable "auth_mode" {
  description = "google, or oidc for any other provider."
  type        = string
  default     = "google"

  # An allow list, so a new passwordless mode is refused here by default.
  validation {
    condition     = contains(["google", "oidc"], var.auth_mode)
    error_message = "auth_mode must be google or oidc. dev and mock sign people in with no password and must never be on the internet."
  }
}

variable "admin_email" {
  description = "Approved as an admin on first sign-in. Without it nobody can approve anyone."
  type        = string
  default     = ""
  sensitive   = true # an address, and plans end up in public CI logs

  validation {
    condition     = var.admin_email != "" || !var.enable_web
    error_message = "admin_email is required while enable_web is on."
  }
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
  description = "Run the web app."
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

# ── Cloudflare only ──────────────────────────────────────────────────────

variable "cloudflare_account_id" {
  description = "The account to deploy to. Not a secret."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.cloudflare_account_id))
    error_message = "cloudflare_account_id is required: the 32 characters shown as Account ID in the Cloudflare dashboard."
  }
}
