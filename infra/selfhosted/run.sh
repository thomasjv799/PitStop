#!/usr/bin/env bash
# The one entry point for the self-hosted target. Works with the bash 3.2 on macOS.
#   ./run.sh init | validate | plan | deploy | destroy | output | status
#
# Settings come from settings.tfvars, and the environment wins: IMAGE,
# HTTP_PORT and so on override the file, under the same names every target uses.
#
# SETTINGS_DIR is where settings.tfvars and the state are, when that is not
# here. PUBLIC_LOG=1 keeps container logs out of the output.
set -euo pipefail
umask 077 # the state, its backup and the settings all hold secrets

goal="${1:-}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
data="$(cd "${SETTINGS_DIR:-$here}" && pwd)"
cd "$here"

die() {
  echo "selfhosted: $*" >&2
  exit 1
}

case "$goal" in
  init | validate | plan | deploy | destroy | output | status) ;;
  *) die "usage: run.sh init|validate|plan|deploy|destroy|output|status" ;;
esac

command -v terraform >/dev/null || die "terraform is not installed. See https://developer.hashicorp.com/terraform/install"
export TF_IN_AUTOMATION=1 # drops the "you may now run" advice

# ── Settings ─────────────────────────────────────────────────────────────

# Exported settings go in a second file read after the first. On the command
# line they would be in the process list, and as TF_VAR_ the first file wins.
read_settings() {
  [ -f "$data/settings.tfvars" ] || die "no settings at $data/settings.tfvars. Run init first"
  overrides="$(mktemp -d)"
  trap 'rm -rf "$overrides"' EXIT
  local name upper value comma=""
  {
    printf '{\n'
    for name in $(sed -n 's/^variable "\(.*\)" {$/\1/p' variables.tf); do
      upper="$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')"
      value="${!upper:-}"
      # Blank means not set, as it does in the app.
      [ -n "${value//[[:space:]]/}" ] || continue
      printf '%s"%s": "%s"' "$comma" "$name" "$(printf '%s' "$value" | sed 's/[\\"]/\\&/g')"
      comma=$',\n'
    done
    printf '}\n'
  } >"$overrides/environment.tfvars.json"
  settings=(-compact-warnings -var-file="$data/settings.tfvars" -var-file="$overrides/environment.tfvars.json")
}

# `console` applies the variable rules without asking Docker for anything.
evaluate() {
  echo "$1" | terraform console "${settings[@]}" | tr -d '"'
}

check_settings() {
  # It reports a broken rule but still exits 0, so read what it said. It also
  # quotes the line the value is on ("12: ..."), which may hold a secret.
  local problems
  problems="$(evaluate local.name 2>&1 >/dev/null)" || true
  case "$problems" in
    *Error:*)
      printf '%s\n' "$problems" | sed $'s/\033\\[[0-9;]*m//g' | grep -vE '^[^[:alnum:]]*[0-9]+:' >&2
      die "settings are wrong; see above"
      ;;
  esac
  name="$(evaluate local.name)"
  # A file for each stack, so that a second name starts a second stack beside
  # the first and does not replace it.
  state="-state=$data/$name.tfstate"
}

check_complete() {
  local problems
  problems="$(evaluate 'join("; ", local.problems)')"
  [ -z "$problems" ] || die "$problems"
}

# The provider does not look at the current docker context, so both are given
# the same address.
check_docker() {
  local host
  command -v docker >/dev/null || die "Docker is not installed. See https://docs.docker.com/engine/install/"
  host="$(evaluate var.docker_host)"
  [ -n "$host" ] || host="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"
  export DOCKER_HOST="$host"
  unset DOCKER_CONTEXT
  docker version >/dev/null || die "Docker is not answering at $host"
}

is_on() { [ "$(evaluate "var.enable_$1")" = true ]; }

# ── Containers ───────────────────────────────────────────────────────────

# The app's own words. It names settings that are wrong, never their values.
web_health() { docker exec "$name-web" python -m scripts.healthcheck; }

show_logs() { # show_logs <lines> <process>...
  local lines="$1" process
  shift
  # A failed database connection names the host and the user.
  if [ -n "${PUBLIC_LOG:-}" ]; then
    echo "To see why, run on the server: docker logs $name-$1" >&2
    return
  fi
  for process in "$@"; do docker logs --tail "$lines" "$name-$process" >&2 || true; done
}

# A migration that failed stays in the state, and would be reported again
# instead of being tried again.
migration_failed() {
  case "$(docker inspect --format '{{.State.ExitCode}}' "$name-migrate" 2>/dev/null)" in
    "" | 0) return 1 ;;
  esac
}

# Its start time changes with every restart, while its state is "running" for a
# moment each time round. The state is there too because after a while Docker
# waits a minute between two tries.
starts() {
  local process
  for process in "$@"; do
    docker inspect --format '{{.State.StartedAt}} {{.State.Status}}' "$name-$process"
  done
}

# The bots and the sweep have no health check. Docker calls them started the
# moment they run, even when they are about to exit and start over.
check_workers() {
  local before after workers=()
  ! is_on bots || workers+=(bots)
  ! is_on sweep || workers+=(sweep)
  [ "${#workers[@]}" -gt 0 ] || return 0
  echo "Watching for restarts: ${workers[*]}"
  before="$(starts "${workers[@]}")"
  sleep 15
  after="$(starts "${workers[@]}")"
  case "$after" in
    *restarting* | *exited*) ;;
    "$before") return 0 ;;
  esac
  show_logs 5 "${workers[@]}"
  die "a process keeps exiting"
}

# The provider has no setting for this one. It lasts as long as the container.
limit_processes() {
  local ids
  ids="$(docker ps -q --filter "label=pitstop.stack=$name")"
  [ -n "$ids" ] || return 0
  # shellcheck disable=SC2086
  docker update --pids-limit 200 $ids >/dev/null
}

# ── Goals ────────────────────────────────────────────────────────────────

deploy() {
  local image applied=yes limited=yes first=(-target=docker_image.app)
  image="$(evaluate var.image)"

  # Everything that can fail for outside reasons comes first, while the old
  # version is still serving. Docker does this part because it knows how to
  # sign in to a private registry, and looks for a newer image of the same name.
  case "$image" in
    *:local)
      [ -f ../../Dockerfile ] || die "$image is built from the repository, and this is not a full checkout"
      # Provenance holds the time, which would make every build a new image.
      docker build --provenance=false -t "$image" ../..
      ;;
    *) docker pull "$image" ;;
  esac

  # On its own, because Terraform would otherwise remove the old containers
  # before it knows whether the migration works.
  ! is_on web || first+=(-target='docker_image.caddy[0]')
  if is_on postgres; then
    first+=(-target='docker_container.migrate[0]')
    ! migration_failed || first+=(-replace='docker_container.migrate[0]')
  fi
  terraform apply -input=false -auto-approve "$state" "${settings[@]}" "${first[@]}" || {
    limit_processes || true # Postgres may be new
    ! migration_failed || show_logs 20 migrate
    die "nothing was changed for the web app, the bots or the sweep"
  }

  terraform apply -input=false -auto-approve "$state" "${settings[@]}" || applied=""
  # Whatever did start gets its limit. Docker refuses for one that is just
  # restarting, which is better explained by the checks below.
  limit_processes || limited=""
  [ -n "$applied" ] || {
    ! is_on web || web_health || true
    die "something did not start. See: docker logs $name-web (or -caddy, -bots, -sweep, -postgres)"
  }
  check_workers
  [ -n "$limited" ] || die "could not limit the number of processes; see above"
  ! is_on web || web_health
}

case "$goal" in
  init)
    if [ -f "$data/settings.tfvars" ]; then
      echo "$data/settings.tfvars already exists and was left alone."
    else
      cp settings.tfvars.example "$data/settings.tfvars"
      echo "Created $data/settings.tfvars. Fill it in, then run plan and deploy."
      echo "For session_secret and postgres_password use: openssl rand -hex 32"
    fi
    terraform init -input=false
    ;;
  validate)
    # Leaves any real settings and state out of it.
    for name in $(env | sed -n 's/^\(TF_VAR_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    # Named files, so a private settings.tfvars is not held to the same style.
    terraform fmt -check ./*.tf tests/*.hcl
    terraform init -backend=false -input=false >/dev/null
    terraform validate
    terraform test
    if docker info >/dev/null 2>&1; then
      for address in "http://localhost:80, http://127.0.0.1:80" pitstop.example.com; do
        docker run --rm -i --network none --user 1000:1000 -e "SITE_ADDRESS=$address" \
          caddy:2-alpine caddy validate --adapter caddyfile --config /dev/stdin \
          <Caddyfile >/dev/null 2>&1 || die "the Caddyfile is not valid for the address $address"
      done
      echo "The Caddyfile is valid."
    else
      echo "Docker is not running, so the Caddyfile was not checked."
    fi
    ;;
  plan | deploy)
    terraform init -input=false
    read_settings
    check_settings
    check_complete
    check_docker
    if [ "$goal" = deploy ]; then
      deploy
    else
      again=(-lock=false) # leaves no lock file beside the state
      ! migration_failed || again+=(-replace='docker_container.migrate[0]')
      case "$(evaluate var.image)" in
        *:local) echo "The image is built on deploy. If the code changed, everything that uses it is replaced too." ;;
      esac
      terraform plan -input=false "$state" "${settings[@]}" "${again[@]}"
    fi
    ;;
  destroy)
    # CONFIRM answers for a caller that has already asked.
    answer="${CONFIRM:-}"
    if [ -z "$answer" ]; then
      printf 'This removes the containers. Type selfhosted to continue: '
      read -r answer || true
    fi
    [ "$answer" = selfhosted ] || die "nothing was destroyed"
    terraform init -input=false
    read_settings
    check_settings
    check_docker
    terraform destroy -auto-approve "$state" "${settings[@]}"
    # With the state file lost, Terraform removes nothing and calls it a success.
    left="$(docker ps -aq --filter "label=pitstop.stack=$name")"
    [ -z "$left" ] || die "containers of $name are still there, but not in $data/$name.tfstate. See 'Secrets and state' in README.md"
    if [ "${DELETE_DATA:-}" = yes ]; then
      docker volume rm --force "${name}_postgres_data" "${name}_caddy_data"
      echo "Removed, with the database and certificates."
    else
      echo "Removed. The database and certificate volumes were kept."
      echo "To delete those too, run destroy again with DELETE_DATA=yes."
    fi
    ;;
  output | status)
    terraform init -input=false >/dev/null
    read_settings
    check_settings
    # With no state this prints a warning and exits 0, hence the comparison.
    [ "$(terraform output "$state" -raw target 2>/dev/null)" = selfhosted ] || die "$name is not deployed from here"
    terraform output "$state"
    [ "$goal" = status ] || exit 0
    check_docker
    docker ps -a --filter "label=pitstop.stack=$name"
    [ -z "$(terraform output "$state" -raw web_url)" ] || web_health || die "the web app is not healthy"
    ;;
esac
