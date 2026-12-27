# Runs against a mocked Docker: no daemon, nothing created.

mock_provider "docker" {
  mock_resource "docker_container" {
    defaults = { exit_code = 0 }
  }
}

variables {
  database_uri       = "postgresql://u:p@db.example/x"
  session_secret     = "session"
  admin_email        = "owner@demo.example"
  oidc_client_id     = "id"
  oidc_client_secret = "client"
}

run "only_web_by_default_and_only_on_this_machine" {
  assert {
    condition     = output.enabled_processes == tolist(["web"]) && output.target == "selfhosted" && output.web_url == "http://localhost:8080"
    error_message = "Only the web app may be on by default, on localhost."
  }
  assert {
    condition     = keys(docker_container.app) == ["web"] && length(docker_container.postgres) + length(docker_container.migrate) == 0
    error_message = "Nothing but web and its proxy may run by default."
  }
  assert {
    condition     = [for port in docker_container.caddy[0].ports : port.ip] == ["127.0.0.1"]
    error_message = "Without a domain nothing may listen beyond this machine."
  }
  assert {
    condition     = nonsensitive(local.environment.web.FORWARDED_ALLOW_IPS) == var.proxy_ip && nonsensitive(local.environment.web.SESSION_HTTPS_ONLY) == ""
    error_message = "Only the proxy is trusted, and plain http needs plain cookies."
  }
}

run "a_domain_is_public_and_https" {
  variables {
    domain = "Pitstop.Example.com"
  }

  assert {
    condition     = output.web_url == "https://pitstop.example.com" && local.site_address == "pitstop.example.com"
    error_message = "The address must follow the domain, in lower case."
  }
  assert {
    condition     = [for port in docker_container.caddy[0].ports : "${port.external}/${port.protocol}"] == ["80/tcp", "443/tcp", "443/udp"]
    error_message = "A domain needs ports 80 and 443."
  }
  assert {
    condition = (
      nonsensitive(local.environment.web.SESSION_HTTPS_ONLY) == "1" &&
      nonsensitive(local.environment.web.OIDC_REDIRECT_URI) == "https://pitstop.example.com/auth/callback"
    )
    error_message = "A domain must set secure cookies and the callback."
  }
}

run "a_domain_means_secure_cookies_whatever_the_callback_says" {
  variables {
    domain            = "pitstop.example.com"
    oidc_redirect_uri = "http://elsewhere.example/auth/callback"
  }

  assert {
    condition     = nonsensitive(local.environment.web.SESSION_HTTPS_ONLY) == "1"
    error_message = "With a domain the cookies must be https-only."
  }
}

run "https_in_front_of_us_also_means_secure_cookies" {
  variables {
    oidc_redirect_uri = "https://elsewhere.example/auth/callback"
  }

  assert {
    condition     = nonsensitive(local.environment.web.SESSION_HTTPS_ONLY) == "1" && local.site_address == ":80"
    error_message = "Another proxy's https must set secure cookies."
  }
}

run "without_a_password_only_this_machine_is_answered" {
  variables {
    auth_mode   = "mock"
    admin_email = ""
  }

  assert {
    condition     = local.site_address == "http://localhost:80, http://127.0.0.1:80" && nonsensitive(local.environment.web.ALLOW_MOCK_SSO) == "1"
    error_message = "mock must answer to localhost only, and needs its second switch."
  }
}

run "everything_on" {
  variables {
    enable_bots         = true
    enable_sweep        = true
    enable_postgres     = true
    database_uri        = ""
    postgres_password   = "abc123"
    discord_bot_token   = "discord"
    groq_api_key        = "groq"
    cron_notify_chat_id = "42"
  }

  assert {
    condition     = output.enabled_processes == tolist(["web", "bots", "sweep"])
    error_message = "All three processes should be reported."
  }
  assert {
    condition = alltrue([
      for container in concat(values(docker_container.app), docker_container.caddy, docker_container.postgres, docker_container.migrate) :
      container.read_only && contains(container.security_opts, "no-new-privileges:true") &&
      one(container.capabilities).drop == toset(["ALL"]) && container.memory > 0 && container.memory_swap == container.memory * 2 &&
      container.stop_timeout >= 10 &&
      container.log_opts["max-size"] == "10m"
    ])
    error_message = "Every container must be read-only, unprivileged, limited in memory and logs, and given time to stop."
  }
  assert {
    condition     = contains([for label in docker_container.migrate[0].labels : label.value], docker_container.postgres[0].id)
    error_message = "A new database container may be empty, so the migration must run again for it."
  }
  assert {
    condition     = docker_container.caddy[0].user == "1000:1000" && docker_container.postgres[0].user == "70:70"
    error_message = "Neither may run as root."
  }
  assert {
    condition     = docker_network.data.internal && [for network in docker_container.postgres[0].networks_advanced : network.name] == [docker_network.data.id]
    error_message = "The database must have no way out."
  }
  assert {
    condition     = nonsensitive(local.environment.web.DATABASE_URI) == "postgresql://pitstop:abc123@postgres:5432/pitstop"
    error_message = "The app must use the bundled database."
  }
  assert {
    condition     = nonsensitive(local.environment.sweep.CRON_NOTIFY_CHAT_ID) == "42"
    error_message = "The sweep must be told where to send reminders."
  }
  assert {
    condition = length(setintersection(keys(local.environment.web), ["DISCORD_BOT_TOKEN", "GROQ_API_KEY"])) == 0 && length(setintersection(
      concat(keys(local.environment.bots), keys(local.environment.sweep)), ["SESSION_SECRET", "OIDC_CLIENT_SECRET"]
    )) == 0 && !contains(keys(local.environment.sweep), "GROQ_API_KEY")
    error_message = "Each process may be given only the secrets it reads."
  }
  assert {
    condition     = alltrue([for container in concat(values(docker_container.app), docker_container.postgres, docker_container.migrate) : issensitive(container.env)])
    error_message = "A plan must never show an environment with secrets in it."
  }
}

run "a_failed_migration_stops_the_deploy" {
  # Its own state, or it would find the migration above already done.
  state_key = "failed_migration"
  variables {
    enable_postgres   = true
    database_uri      = ""
    postgres_password = "abc123"
  }
  override_resource {
    target = docker_container.migrate
    values = { exit_code = 1 }
  }
  expect_failures = [docker_container.migrate]
}

run "missing_settings_are_all_named" {
  command = plan
  variables {
    database_uri         = ""
    session_secret       = ""
    admin_email          = ""
    oidc_client_id       = ""
    oidc_client_secret   = " " # blank is missing too
    enable_bots          = true
    enable_sweep         = true
    cron_notify_platform = "telegram"
  }
  expect_failures = [docker_image.app]

  assert {
    condition = join("", local.problems) == join("", ["missing: ", join(", ", [
      "admin_email", "database_uri", "discord_bot_token", "groq_api_key", "oidc_client_id",
      "oidc_client_secret", "session_secret", "telegram_bot_token", "telegram_chat_id",
    ])])
    error_message = "Every missing setting must be named at once."
  }
}

run "without_the_web_app_there_is_no_edge" {
  variables {
    enable_web          = false
    enable_sweep        = true
    discord_bot_token   = "discord"
    cron_notify_chat_id = "42"
  }

  assert {
    condition     = length(docker_network.edge) == 0 && length(docker_container.caddy) == 0 && keys(docker_container.app) == ["sweep"]
    error_message = "A fixed address range nothing uses could still clash with another network."
  }
}

run "the_discord_sweep_needs_a_token_and_a_channel" {
  command = plan
  variables {
    enable_web   = false
    enable_sweep = true
  }
  expect_failures = [docker_image.app]

  assert {
    condition     = local.missing == ["discord_bot_token", "discord_channel_id"]
    error_message = "The sweep must ask for its token and channel, and nothing of the web app's."
  }
}

run "problems_never_show_a_value" {
  command = plan
  variables {
    enable_web        = false
    enable_postgres   = true
    postgres_password = "not/allowed"
  }
  expect_failures = [docker_image.app]

  assert {
    condition     = length(local.problems) == 3 && !strcontains(join("", local.problems), "not/allowed") && !strcontains(join("", local.problems), "u:p@")
    error_message = "Two databases, a bad password and nothing enabled must all be reported, without the values."
  }
}

run "dev_is_refused_with_a_domain" {
  command = plan
  variables {
    auth_mode = "dev"
    domain    = "pitstop.example.com"
  }
  expect_failures = [var.auth_mode]
}

run "mock_is_refused_with_a_domain" {
  command = plan
  variables {
    auth_mode = "mock"
    domain    = "pitstop.example.com"
  }
  expect_failures = [var.auth_mode]
}

run "auth_mode_is_spelled_exactly" {
  command = plan
  variables {
    auth_mode = " DEV"
  }
  expect_failures = [var.auth_mode]
}

run "blank_auth_mode_is_not_dev" {
  command = plan
  variables {
    auth_mode = ""
  }
  expect_failures = [var.auth_mode]
}

run "domain_is_a_bare_name" {
  command = plan
  variables {
    domain = "https://pitstop.example.com"
  }
  expect_failures = [var.domain]
}

run "reminders_go_to_discord_or_telegram" {
  command = plan
  variables {
    cron_notify_platform = "email"
  }
  expect_failures = [var.cron_notify_platform]
}
