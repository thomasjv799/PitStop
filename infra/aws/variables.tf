# ── The contract: the same names in every target ─────────────────────────

variable "app_name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "pitstop"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,14}[a-z0-9]$", var.app_name))
    error_message = "app_name must be 2 to 16 lowercase letters, digits or hyphens, starting with a letter."
  }
}

variable "environment" {
  description = "Second half of every resource name, so two copies can share an account."
  type        = string
  default     = "production"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,10}[a-z0-9]$", var.environment))
    error_message = "environment must be 2 to 12 lowercase letters, digits or hyphens, starting with a letter."
  }
}

variable "domain" {
  description = "Custom host name, without a scheme. Empty uses the HTTPS address AWS issues. See the README: AWS needs manual steps for this."
  type        = string
  default     = ""

  validation {
    condition     = var.domain == "" || can(regex("^[a-z0-9.-]+\\.[a-z]{2,}$", var.domain))
    error_message = "domain is a bare host name such as fleet.example.com, with no https:// and no path."
  }
}

variable "image" {
  description = "Container image reference, built for cpu_architecture. May be empty only while every process is off."
  type        = string
  default     = ""

  validation {
    condition     = var.image != "" || !(var.enable_web || var.enable_bots || var.enable_sweep)
    error_message = "image is required while any process is enabled. For the first run, turn enable_web off to create the registry, push, then deploy again."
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

# ── AWS only ─────────────────────────────────────────────────────────────

variable "aws_region" {
  description = "Region for everything. Pick the one nearest the database."
  type        = string
  default     = "ap-south-1"
}

variable "cpu_architecture" {
  description = "X86_64 or ARM64. Must match how the image was built."
  type        = string
  default     = "X86_64"

  validation {
    condition     = contains(["X86_64", "ARM64"], var.cpu_architecture)
    error_message = "cpu_architecture must be X86_64 or ARM64."
  }
}

variable "enable_email" {
  description = "Give the sweep RESEND_API_KEY so it sends the email digest. ECS will not start a task whose parameter is missing, so this is a choice rather than a guess."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "How long CloudWatch keeps logs."
  type        = number
  default     = 30
}
