locals {
  name = "${var.app_name}-${var.environment}"

  # The Worker reads the same file, so both agree on commands, schedules and secrets.
  processes = jsondecode(file("${path.module}/src/processes.json"))
  switches  = { web = var.enable_web, bots = var.enable_bots, sweep = var.enable_sweep }
  enabled   = [for name in ["web", "bots", "sweep"] : name if local.switches[name]]

  domain = var.enable_web ? var.domain : ""

  settings = {
    IMAGE              = var.image
    ENABLED            = join(",", local.enabled)
    AUTH_MODE          = var.auth_mode
    ADMIN_EMAIL        = var.admin_email
    OIDC_ISSUER        = var.oidc_issuer
    OIDC_PROVIDER_NAME = var.oidc_provider_name
    OIDC_REDIRECT_URI  = local.domain == "" ? "" : "https://${local.domain}/auth/callback"
    SECRETS_CHANGED    = local.secrets_changed
  }
}

# ── Secrets: looked up, never held ───────────────────────────────────────

module "secrets" {
  source = "./secrets"

  account_id = var.cloudflare_account_id
  prefix     = local.secret_prefix
}

locals {
  secret_prefix = "${replace(local.name, "-", "_")}_"

  required_secrets = sort(distinct(flatten([for name in local.enabled : local.processes[name].secrets])))
  optional_secrets = sort(distinct(flatten([for name in local.enabled : try(local.processes[name].optionalSecrets, [])])))

  missing_secrets = setsubtract(local.required_secrets, keys(module.secrets.modified))
  bound_secrets = concat(
    local.required_secrets,
    [for name in local.optional_secrets : name if contains(keys(module.secrets.modified), name)],
  )

  # Changing a secret changes this, which makes a new version, which is how a
  # running container finds out that it is out of date.
  secrets_changed = sha256(jsonencode({ for name in local.bound_secrets : name => try(module.secrets.modified[name], "") }))
}

# ── The Worker ───────────────────────────────────────────────────────────

resource "cloudflare_worker" "app" {
  account_id    = var.cloudflare_account_id
  name          = local.name
  observability = { enabled = true }

  subdomain = {
    # One address only: two would mean two sign-in callbacks to register.
    enabled          = var.enable_web && local.domain == ""
    previews_enabled = false
  }
}

resource "cloudflare_worker_version" "app" {
  account_id         = var.cloudflare_account_id
  worker_id          = cloudflare_worker.app.id
  compatibility_date = "2026-12-22"
  main_module        = "index.js"

  modules = [{
    name         = "index.js"
    content_type = "application/javascript+module"
    content_file = "${path.module}/dist/index.js" # run.sh builds it
  }]

  containers = [{ class_name = "Process" }]
  exports    = { Process = { type = "durable-object", storage = "sqlite" } }

  bindings = concat(
    # Identifies the version, so a container that an older one started can be
    # recognised and replaced.
    [{ type = "version_metadata", name = "VERSION" }],
    [for name, value in local.settings : { type = "plain_text", name = name, text = value } if value != ""],
    [for name in local.bound_secrets : {
      type        = "secrets_store_secret"
      name        = name
      store_id    = module.secrets.store_id
      secret_name = "${local.secret_prefix}${name}"
    }],
  )

  lifecycle {
    precondition {
      condition     = length(local.missing_secrets) == 0
      error_message = "These secrets are not set yet: ${join(", ", local.missing_secrets)}. Run ./run.sh secrets"
    }
  }
}

resource "cloudflare_workers_deployment" "app" {
  account_id  = var.cloudflare_account_id
  script_name = cloudflare_worker.app.name
  strategy    = "percentage"
  versions    = [{ version_id = cloudflare_worker_version.app.id, percentage = 100 }]

  # What Wrangler asks for: let a running sweep finish, but not for ever.
  code_update_strategy = { mode = "deferred", max_delay = 300 }

  lifecycle {
    # The API reference does not list it in what is read back, so every plan
    # would want to deploy again. A new deployment still sends it.
    ignore_changes = [code_update_strategy]
  }
}

# ── The container application ────────────────────────────────────────────

# A new Worker has a new class, though the request below would read the same.
# Watching the Worker directly misses one that was deleted outside Terraform.
resource "terraform_data" "worker" {
  triggers_replace = cloudflare_worker.app.id
}

# The one object the Cloudflare provider cannot create. It is what Cloudflare
# bills, and it outlives its Worker unless it is deleted, so it has to be in the
# state like everything else.
resource "restapi_object" "containers" {
  path         = "/accounts/${var.cloudflare_account_id}/containers/applications"
  id_attribute = "result/id"

  data = jsonencode({
    name = local.name
    # The older "default" policy is deprecated and cannot be changed later.
    scheduling_policy = "durable_object"
    durable_objects   = { script_name = local.name, class_name = "Process" }
  })

  # The API answers with more than it was sent, in an envelope.
  ignore_server_additions = true
  # None of these can be changed on an existing application.
  force_new = ["name", "scheduling_policy", "durable_objects"]

  # The class exists only once a version that declares it is deployed.
  depends_on = [cloudflare_workers_deployment.app]

  lifecycle {
    replace_triggered_by = [terraform_data.worker]

    # The provider blanks the id, and carries on, when the object is gone.
    postcondition {
      condition     = self.id != ""
      error_message = "The container application was deleted outside Terraform. Run 'terraform state rm restapi_object.containers' and deploy again."
    }
  }
}

# ── What calls the Worker ────────────────────────────────────────────────

# After the application, so nothing arrives before it exists.

resource "cloudflare_workers_custom_domain" "app" {
  count = local.domain == "" ? 0 : 1

  account_id = var.cloudflare_account_id
  hostname   = local.domain
  service    = cloudflare_worker.app.name

  depends_on = [restapi_object.containers]
}

# Always here, even when empty: the provider does nothing when this is removed,
# which would leave the old schedule running.
resource "cloudflare_workers_cron_trigger" "app" {
  account_id  = var.cloudflare_account_id
  script_name = cloudflare_worker.app.name
  schedules   = [for name in local.enabled : { cron = local.processes[name].cron } if can(local.processes[name].cron)]

  depends_on = [restapi_object.containers]
}
