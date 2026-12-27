# The database and certificate volumes are named here but are not Terraform
# resources. Docker makes them on first use, and no `terraform destroy` can
# take the data with it.
#
# Some settings only repeat what Docker picks by itself, such as memory_swap at
# twice the memory. Left out, every plan would report them as a change.
# stop_timeout is Docker's usual ten seconds, because the provider makes it one.

resource "docker_container" "caddy" {
  count = var.enable_web ? 1 : 0

  name  = "${local.name}-caddy"
  image = docker_image.caddy[0].image_id
  user  = "1000:1000"
  # The provider's own way to put a file in a container is refused when the
  # filesystem is read-only, so the file arrives as a variable.
  command = ["sh", "-c", "printf '%s\\n' \"$CADDYFILE\" > /config/Caddyfile && exec caddy run --config /config/Caddyfile"]
  env     = ["SITE_ADDRESS=${local.site_address}", "CADDYFILE=${file("${path.module}/Caddyfile")}"]
  # Lets an unprivileged user listen on 80 and 443 inside the container.
  sysctls = { "net.ipv4.ip_unprivileged_port_start" = "0" }
  tmpfs   = { "/config" = "size=1m,mode=1777" }

  # This directory is writable by anyone in the image, and a new volume copies
  # that, which is what lets user 1000 keep certificates in it.
  volumes {
    volume_name    = "${local.name}_caddy_data"
    container_path = "/data/caddy"
  }

  networks_advanced {
    name         = docker_network.edge[0].id
    ipv4_address = var.proxy_ip
  }

  dynamic "ports" {
    for_each = local.ports
    content {
      ip       = ports.value.ip
      internal = ports.value.internal
      external = ports.value.external
      protocol = ports.value.protocol
    }
  }

  restart               = "unless-stopped"
  read_only             = true
  security_opts         = ["no-new-privileges:true"]
  memory                = 128
  memory_swap           = 256
  destroy_grace_seconds = 10
  stop_timeout          = 10
  log_driver            = "json-file"
  log_opts              = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  labels {
    label = "pitstop.stack"
    value = local.name
  }

  depends_on = [docker_container.app]
}

# web, bots and sweep: one image, three commands.
resource "docker_container" "app" {
  for_each = { for name, process in local.processes : name => process if local.enabled[name] }

  name    = "${local.name}-${each.key}"
  image   = docker_image.app.image_id
  command = each.value.command
  env     = [for name, value in local.environment[each.key] : "${name}=${value}" if value != ""]
  init    = true
  tmpfs   = { "/tmp" = "size=64m,mode=1777" }

  dynamic "networks_advanced" {
    for_each = each.value.networks
    content {
      name    = networks_advanced.value
      aliases = [each.key]
    }
  }

  # Only the web app has something to ask. run.sh watches the other two. The
  # timings are the image's, which Docker fills in even when the check is off.
  healthcheck {
    test           = each.key == "web" ? ["CMD", "python", "-m", "scripts.healthcheck"] : ["NONE"]
    interval       = "30s"
    timeout        = "6s"
    start_period   = "30s"
    start_interval = "2s"
    retries        = 3
  }
  wait         = each.key == "web"
  wait_timeout = 150

  restart               = "unless-stopped"
  read_only             = true
  security_opts         = ["no-new-privileges:true"]
  memory                = each.value.memory
  memory_swap           = each.value.memory * 2
  destroy_grace_seconds = 10
  stop_timeout          = 10
  log_driver            = "json-file"
  log_opts              = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  labels {
    label = "pitstop.stack"
    value = local.name
  }

  depends_on = [docker_container.migrate]
}

resource "docker_container" "postgres" {
  count = var.enable_postgres ? 1 : 0

  name  = "${local.name}-postgres"
  image = docker_image.postgres[0].image_id
  # The image's own postgres user, so nothing in it runs as root.
  user = "70:70"
  env = [
    "POSTGRES_USER=pitstop",
    "POSTGRES_DB=pitstop",
    "POSTGRES_PASSWORD=${var.postgres_password}",
  ]
  shm_size = 128
  tmpfs = {
    "/run/postgresql" = "uid=70,gid=70,mode=0775"
    "/tmp"            = "size=64m,mode=1777"
  }

  volumes {
    volume_name    = "${local.name}_postgres_data"
    container_path = "/var/lib/postgresql/data"
  }

  networks_advanced {
    name    = docker_network.data.id
    aliases = ["postgres"]
  }

  # Over TCP: during first-time setup the server only answers its socket.
  healthcheck {
    test         = ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "pitstop", "-d", "pitstop"]
    interval     = "3s"
    timeout      = "3s"
    start_period = "30s"
    retries      = 20
  }
  wait         = true
  wait_timeout = 120

  restart       = "unless-stopped"
  read_only     = true
  security_opts = ["no-new-privileges:true"]
  memory        = 512
  memory_swap   = 1024
  # Time to write everything out, both when Terraform stops it and when Docker does.
  destroy_grace_seconds = 60
  stop_timeout          = 60
  log_driver            = "json-file"
  log_opts              = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  labels {
    label = "pitstop.stack"
    value = local.name
  }
}

# Runs for each new image and each new Postgres container, which may have an
# empty volume, before anything that needs the tables. It is given
# the bundled database's address and never database_uri, so it cannot be
# pointed at a hosted database by accident.
resource "docker_container" "migrate" {
  count = var.enable_postgres ? 1 : 0

  name     = "${local.name}-migrate"
  image    = docker_image.app.image_id
  command  = ["python", "-m", "scripts.migrate", "--yes"]
  env      = ["DATABASE_URI=${local.bundled_uri}"]
  must_run = false
  attach   = true # wait for it to finish
  restart  = "no"
  init     = true
  tmpfs    = { "/tmp" = "size=64m,mode=1777" }

  networks_advanced {
    name = docker_network.data.id
  }

  healthcheck {
    test         = ["NONE"]
    interval     = "30s"
    timeout      = "6s"
    start_period = "30s"
    retries      = 3
  }

  read_only     = true
  security_opts = ["no-new-privileges:true"]
  memory        = 256
  memory_swap   = 512
  stop_timeout  = 10
  log_driver    = "json-file"
  log_opts      = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  labels {
    label = "pitstop.stack"
    value = local.name
  }

  # What makes it run again for a new Postgres container.
  labels {
    label = "pitstop.database"
    value = docker_container.postgres[0].id
  }

  lifecycle {
    postcondition {
      condition     = self.exit_code == 0
      error_message = "The database migration failed. Nothing that depends on it was changed."
    }
  }

  depends_on = [docker_container.postgres]
}
