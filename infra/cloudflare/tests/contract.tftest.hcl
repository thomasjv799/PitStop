# Runs against a mocked Cloudflare: no account, no token, nothing created.

mock_provider "cloudflare" {
  mock_resource "cloudflare_worker" {
    defaults = {
      id = "0123456789abcdef0123456789abcdef"
    }
  }
}

mock_provider "restapi" {}

# What the Secrets Store holds: everything required, and not the optional one.
override_module {
  target = module.secrets
  outputs = {
    store_id = "store"
    modified = {
      DATABASE_URI       = "2026-01-01T00:00:00Z"
      SESSION_SECRET     = "2026-01-01T00:00:00Z"
      OIDC_CLIENT_ID     = "2026-01-01T00:00:00Z"
      OIDC_CLIENT_SECRET = "2026-01-01T00:00:00Z"
      DISCORD_BOT_TOKEN  = "2026-01-01T00:00:00Z"
      DISCORD_CHANNEL_ID = "2026-01-01T00:00:00Z"
      GROQ_API_KEY       = "2026-01-01T00:00:00Z"
    }
  }
}

variables {
  cloudflare_account_id = "0123456789abcdef0123456789abcdef"
  image                 = "registry.cloudflare.com/0123456789abcdef0123456789abcdef/pitstop@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  admin_email           = "owner@demo.example"
}

run "only_web_by_default" {
  assert {
    condition     = output.enabled_processes == tolist(["web"]) && output.target == "cloudflare"
    error_message = "Only the web app may be on by default."
  }
  assert {
    condition     = length(cloudflare_workers_cron_trigger.app.schedules) == 0
    error_message = "The schedule must be there and empty, or an old one would keep running."
  }
  assert {
    condition     = startswith(output.web_url, "https://") && cloudflare_worker.app.subdomain.enabled
    error_message = "web_url must be the workers.dev address."
  }
  assert {
    condition = nonsensitive([
      for binding in cloudflare_worker_version.app.bindings : binding.text if binding.name == "IMAGE"
    ]) == [var.image]
    error_message = "The Worker must be told which image to start."
  }
}

run "bots_and_sweep_can_be_enabled" {
  variables {
    enable_bots  = true
    enable_sweep = true
  }

  assert {
    condition     = output.enabled_processes == tolist(["web", "bots", "sweep"])
    error_message = "All three processes should be reported."
  }
  assert {
    condition     = cloudflare_workers_cron_trigger.app.schedules[*].cron == tolist(["*/5 * * * *", "30 1 * * *"])
    error_message = "The bots need their tick, and the sweep runs at 01:30 UTC."
  }
}

run "the_container_application_is_what_wrangler_would_create" {
  assert {
    condition = jsondecode(restapi_object.containers.data) == {
      name              = "pitstop-production"
      scheduling_policy = "durable_object"
      durable_objects   = { script_name = "pitstop-production", class_name = "Process" }
    }
    error_message = "The application must belong to the Worker's Process class."
  }
}

run "secrets_are_references_only" {
  variables {
    enable_bots  = true
    enable_sweep = true
  }

  assert {
    condition = toset([
      for binding in cloudflare_worker_version.app.bindings : "${binding.store_id}/${binding.secret_name}"
      if binding.type == "secrets_store_secret"
    ]) == toset([for name in output.secret_names : "store/${name}"])
    error_message = "Every secret must be a reference into the store, and nobody else's may be used."
  }
  assert {
    condition     = length(output.secret_names) == 7
    error_message = "Everything on needs seven secrets; RESEND_API_KEY is optional."
  }
  assert {
    condition     = !contains([for binding in cloudflare_worker_version.app.bindings : binding.type], "secret_text")
    error_message = "A secret_text binding would put a value in the state."
  }
  # A variable or output with one of these names would put a value in the state.
  assert {
    condition = alltrue([
      for name in concat(local.required_secrets, local.optional_secrets) :
      !strcontains(lower(file("variables.tf")), "\"${lower(name)}\"") &&
      !strcontains(lower(file("outputs.tf")), "\"${lower(name)}\"")
    ])
    error_message = "No variable or output may carry a secret."
  }
}

run "an_optional_secret_is_used_once_it_exists" {
  variables {
    enable_sweep = true
  }
  override_module {
    target = module.secrets
    outputs = {
      store_id = "store"
      modified = {
        DATABASE_URI       = "2026-02-02T00:00:00Z"
        SESSION_SECRET     = "2026-02-02T00:00:00Z"
        OIDC_CLIENT_ID     = "2026-02-02T00:00:00Z"
        OIDC_CLIENT_SECRET = "2026-02-02T00:00:00Z"
        DISCORD_BOT_TOKEN  = "2026-02-02T00:00:00Z"
        DISCORD_CHANNEL_ID = "2026-02-02T00:00:00Z"
        RESEND_API_KEY     = "2026-02-02T00:00:00Z"
      }
    }
  }

  assert {
    condition     = contains(cloudflare_worker_version.app.bindings[*].name, "RESEND_API_KEY")
    error_message = "The sweep must get RESEND_API_KEY when it is set."
  }
  assert {
    condition     = local.secrets_changed != sha256(jsonencode({ for name in local.bound_secrets : name => "2026-01-01T00:00:00Z" }))
    error_message = "A changed secret must change the version, or a running container would keep the old one."
  }
}

run "a_missing_secret_is_named" {
  command = plan
  override_module {
    target  = module.secrets
    outputs = { store_id = null, modified = {} }
  }
  expect_failures = [cloudflare_worker_version.app]
}

run "custom_domain_is_the_only_address" {
  variables {
    domain = "fleet.demo.example"
  }

  assert {
    condition = (
      output.web_url == "https://fleet.demo.example" &&
      cloudflare_workers_custom_domain.app[0].hostname == "fleet.demo.example" &&
      !cloudflare_worker.app.subdomain.enabled
    )
    error_message = "Two addresses would mean two sign-in callbacks."
  }
  assert {
    condition     = local.settings.OIDC_REDIRECT_URI == "https://fleet.demo.example/auth/callback"
    error_message = "A custom domain must fix the sign-in callback."
  }
}

run "no_address_while_web_is_off" {
  variables {
    enable_web  = false
    enable_bots = true
    admin_email = ""
    domain      = "fleet.demo.example"
  }

  assert {
    condition = (
      output.web_url == "" &&
      length(cloudflare_workers_custom_domain.app) == 0 &&
      !cloudflare_worker.app.subdomain.enabled
    )
    error_message = "With the web app off nothing should answer."
  }
}

run "dev_sign_in_is_refused" {
  command = plan
  variables {
    auth_mode = "dev"
  }
  expect_failures = [var.auth_mode]
}

run "mock_sign_in_is_refused" {
  command = plan
  variables {
    auth_mode = "mock"
  }
  expect_failures = [var.auth_mode]
}

run "oidc_needs_an_issuer" {
  command = plan
  variables {
    auth_mode = "oidc"
  }
  expect_failures = [var.oidc_issuer]
}

run "missing_settings_are_all_named" {
  command = plan
  variables {
    image                 = ""
    admin_email           = ""
    cloudflare_account_id = ""
  }
  expect_failures = [var.image, var.admin_email, var.cloudflare_account_id]
}

run "only_a_digest_in_cloudflares_registry_is_accepted" {
  command = plan
  variables {
    image = "ghcr.io/demo/pitstop:abc123"
  }
  expect_failures = [var.image]
}
