#!/usr/bin/env bash
# The self-hosted target. Usage: ./run.sh <goal>, or from the repository:
# make -C infra <goal> TARGET=selfhosted. Works with the bash 3.2 on a Mac.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SETTINGS=${ENV_FILE:-$HERE/.env}
SERVICES="web caddy bots sweep postgres"

usage() {
    cat <<'TEXT'
Usage: ./run.sh <goal>

  init      create .env from the example
  validate  check the settings and files; needs no secrets
  plan      show what deploy would change
  deploy    build or pull the image and start everything that is enabled
  output    print the address, the target and the enabled processes
  status    show the containers and what the web app says about itself
  destroy   remove the containers; the data is kept unless DELETE_DATA=yes
  compose   pass anything else to docker compose, e.g. compose logs -f web
TEXT
}

say() { printf '%s\n' "$*"; }
fail() { printf 'selfhosted: %s\n' "$*" >&2; exit 1; }

# ── settings ─────────────────────────────────────────────────────────────

PROBLEMS=""
MISSING=""
problem() { PROBLEMS="$PROBLEMS  - $1
"; }

# Compose reads the file, so quoting means the same thing here as it does
# there. Sourcing it would run whatever is in it.
RESOLVED=""
read_settings() {
    RESOLVED=$(docker compose --env-file "$SETTINGS" -f "$HERE/docker-compose.yml" \
        config --environment) || fail "could not read $SETTINGS"
}

# get NAME [default]: blank counts as unset, as it does in the app.
get() {
    local value
    value=$(printf '%s\n' "$RESOLVED" | sed -n "s/^$1=//p")
    value=${value%%$'\n'*}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    printf '%s' "${value:-${2:-}}"
}

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
on() { [ "$1" = true ]; }

switch() {
    local value
    value=$(lower "$(get "$1" "$2")")
    case $value in
        true|false) printf '%s' "$value" ;;
        *) printf 'invalid' ;;
    esac
}

need() {
    [ -z "$(get "$1")" ] || return 0
    case "$MISSING " in *" $1 "*) ;; *) MISSING="$MISSING $1" ;; esac
}

load() {
    read_settings
    APP_NAME=$(get APP_NAME pitstop)
    ENVIRONMENT=$(get ENVIRONMENT production)
    IMAGE=$(get IMAGE pitstop:local)
    DOMAIN=$(lower "$(get DOMAIN)")
    # Lower case because the app folds it too: "DEV" is dev.
    AUTH_MODE=$(lower "$(get AUTH_MODE google)")
    ENABLE_WEB=$(switch ENABLE_WEB true)
    ENABLE_BOTS=$(switch ENABLE_BOTS false)
    ENABLE_SWEEP=$(switch ENABLE_SWEEP false)
    ENABLE_POSTGRES=$(switch ENABLE_POSTGRES false)
    DATABASE_URI=$(get DATABASE_URI)
    POSTGRES_PASSWORD=$(get POSTGRES_PASSWORD)
    HTTP_PORT=$(get HTTP_PORT 8080)
    NOTIFY=$(get CRON_NOTIFY_PLATFORM discord)
    ALLOW_MOCK_SSO=""

    check_values
    check_secrets

    if on "$ENABLE_POSTGRES" && [ -z "$DATABASE_URI" ]; then
        DATABASE_URI="postgresql://pitstop:$POSTGRES_PASSWORD@postgres:5432/pitstop"
    fi

    if [ -n "$DOMAIN" ]; then
        PORTS_FILE=docker-compose.public.yml
        SITE_ADDRESS=$DOMAIN
        WEB_URL="https://$DOMAIN"
    else
        PORTS_FILE=docker-compose.local.yml
        WEB_URL="http://localhost:$HTTP_PORT"
        SITE_ADDRESS=":80"
        case $AUTH_MODE in dev|mock)
            # No password, so answer to this machine's own names and no other.
            # A tunnel or a hostile web page then reaches nothing.
            SITE_ADDRESS="http://localhost:80, http://127.0.0.1:80"
        esac
        # The app wants a second switch before it will use mock. Being
        # reachable from this machine only is what that switch is for.
        [ "$AUTH_MODE" != mock ] || ALLOW_MOCK_SSO=1
    fi
    # Secure cookies whenever visitors arrive over https, including through a
    # proxy or tunnel in front of a stack that has no domain of its own.
    SESSION_HTTPS_ONLY=""
    case "$WEB_URL $(get OIDC_REDIRECT_URI)" in *https://*) SESSION_HTTPS_ONLY=1 ;; esac
    CADDYFILE_SUM=$(cksum < "$HERE/Caddyfile" | tr -d ' ')

    # An exported value wins over the file, so compose sees what was checked.
    export APP_NAME ENVIRONMENT IMAGE DOMAIN AUTH_MODE DATABASE_URI HTTP_PORT \
        POSTGRES_PASSWORD SITE_ADDRESS CADDYFILE_SUM ALLOW_MOCK_SSO SESSION_HTTPS_ONLY
}

# Wrong whatever else is true. Checked by every goal.
check_values() {
    local name
    [[ $APP_NAME =~ ^[a-z0-9][a-z0-9-]*$ ]] ||
        problem "APP_NAME must be lower-case letters, digits and hyphens"
    [[ $ENVIRONMENT =~ ^[a-z0-9][a-z0-9-]*$ ]] ||
        problem "ENVIRONMENT must be lower-case letters, digits and hyphens"
    [[ -z $DOMAIN || $DOMAIN =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] ||
        problem "DOMAIN must be a bare name such as pitstop.example.com, without https:// or a path"
    [[ $HTTP_PORT =~ ^[0-9]+$ ]] || problem "HTTP_PORT must be a number"
    for name in ENABLE_WEB ENABLE_BOTS ENABLE_SWEEP ENABLE_POSTGRES; do
        [ "${!name}" != invalid ] || problem "$name must be true or false"
    done
    case $AUTH_MODE in
        google|oidc) ;;
        dev|mock)
            [ -z "$DOMAIN" ] ||
                problem "AUTH_MODE=$AUTH_MODE signs anyone in with no password, so it cannot be used with a DOMAIN. Use google or oidc" ;;
        *) problem "AUTH_MODE must be google, oidc, dev or mock" ;;
    esac
    case $NOTIFY in discord|telegram) ;; *) problem "CRON_NOTIFY_PLATFORM must be discord or telegram" ;; esac
    if on "$ENABLE_POSTGRES" && [ -n "$DATABASE_URI" ]; then
        problem "DATABASE_URI and ENABLE_POSTGRES=true are both set. Clear one of them"
    fi
    # It goes into a URI, where other characters would need escaping.
    [[ -z $POSTGRES_PASSWORD || $POSTGRES_PASSWORD =~ ^[A-Za-z0-9]+$ ]] ||
        problem "POSTGRES_PASSWORD must be letters and digits only"
}

# Needed to start, not to validate.
check_secrets() {
    MISSING=""
    if on "$ENABLE_POSTGRES"; then need POSTGRES_PASSWORD; else need DATABASE_URI; fi
    if on "$ENABLE_WEB"; then
        need SESSION_SECRET
        case $AUTH_MODE in google|oidc)
            need ADMIN_EMAIL; need OIDC_CLIENT_ID; need OIDC_CLIENT_SECRET
        esac
    fi
    if on "$ENABLE_BOTS"; then need DISCORD_BOT_TOKEN; need GROQ_API_KEY; fi
    if on "$ENABLE_SWEEP"; then
        if [ "$NOTIFY" = telegram ]; then
            need TELEGRAM_BOT_TOKEN
            [ -n "$(get CRON_NOTIFY_CHAT_ID)" ] || need TELEGRAM_CHAT_ID
        else
            need DISCORD_BOT_TOKEN
            [ -n "$(get CRON_NOTIFY_CHAT_ID)" ] || need DISCORD_CHANNEL_ID
        fi
    fi
}

stop_on_problems() {
    [ -z "$PROBLEMS" ] || fail "these settings need fixing:
$PROBLEMS"
}

require_ready() {
    [ -f "$SETTINGS" ] || fail "no settings at $SETTINGS. Run init first"
    load
    if [ -n "$MISSING" ]; then
        problem "missing:$MISSING"
    fi
    if ! on "$ENABLE_WEB" && ! on "$ENABLE_BOTS" && ! on "$ENABLE_SWEEP"; then
        problem "nothing is enabled. Set ENABLE_WEB, ENABLE_BOTS or ENABLE_SWEEP to true"
    fi
    stop_on_problems
}

# For the goals that must still work on a stack whose settings are incomplete.
load_what_there_is() {
    [ -f "$SETTINGS" ] || fail "no settings at $SETTINGS. Run init first"
    load
    stop_on_problems
}

# ── compose ──────────────────────────────────────────────────────────────

compose() {
    # The project name is passed too, or COMPOSE_PROJECT_NAME in the shell
    # could point destroy at somebody else's containers.
    docker compose --env-file "$SETTINGS" -p "$APP_NAME-$ENVIRONMENT" \
        -f "$HERE/docker-compose.yml" -f "$HERE/$PORTS_FILE" "$@"
}

is_enabled() {
    case $1 in
        web|caddy) on "$ENABLE_WEB" ;;
        bots) on "$ENABLE_BOTS" ;;
        sweep) on "$ENABLE_SWEEP" ;;
        postgres) on "$ENABLE_POSTGRES" ;;
    esac
}

services() {   # services enabled|disabled
    local service
    for service in $SERVICES; do
        if is_enabled "$service"; then
            [ "$1" = disabled ] || printf '%s ' "$service"
        else
            [ "$1" = enabled ] || printf '%s ' "$service"
        fi
    done
}

is_local_image() { case $IMAGE in *:local) true ;; *) false ;; esac; }

# ── goals ────────────────────────────────────────────────────────────────

goal_init() {
    if [ -f "$SETTINGS" ]; then
        say "$SETTINGS already exists and was left alone."
    else
        (umask 077 && cp "$HERE/.env.example" "$SETTINGS")
        say "Created $SETTINGS. Fill it in, then run validate and deploy."
        say "For SESSION_SECRET and POSTGRES_PASSWORD use: openssl rand -hex 32"
    fi
}

goal_validate() {
    local file address
    if [ ! -f "$SETTINGS" ]; then
        SETTINGS=$HERE/.env.example
        say "No .env yet, so checking .env.example."
    fi
    load
    stop_on_problems
    # Quiet matters: without it the resolved secrets are printed.
    for file in docker-compose.local.yml docker-compose.public.yml; do
        PORTS_FILE=$file compose --profile '*' config --quiet
    done
    say "Compose files are valid."
    if docker info >/dev/null 2>&1; then
        for address in "http://localhost:80, http://127.0.0.1:80" pitstop.example.com; do
            docker run --rm --network none --user 1000:1000 -e "SITE_ADDRESS=$address" \
                -v "$HERE/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2-alpine \
                caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 ||
                fail "the Caddyfile is not valid for the address $address"
        done
        say "Caddyfile is valid."
    else
        say "Docker is not running, so the Caddyfile was not checked."
    fi
    [ -z "$MISSING" ] || say "Still needed before deploy:$MISSING"
}

goal_plan() {
    local service
    require_ready
    goal_output
    say "image = \"$IMAGE\""
    say ""
    if is_local_image; then
        say "The image would be built from this checkout."
    else
        say "The image would be pulled."
    fi
    say "Services that would run: $(services enabled)"
    for service in $(services disabled); do
        [ -z "$(compose ps -aq "$service")" ] || say "Would be removed: $service"
    done
    ! on "$ENABLE_POSTGRES" || say "Database migrations would be applied to the bundled Postgres."
    say ""
    say "Running now:"
    compose ps -a
}

goal_deploy() {
    local enabled disabled
    require_ready
    enabled=$(services enabled)
    disabled=$(services disabled)

    # Everything that can fail for outside reasons comes first, while the old
    # version is still serving.
    if is_local_image; then
        [ -f "$HERE/../../Dockerfile" ] ||
            fail "IMAGE=$IMAGE is built from the repository, and this is not a full checkout"
        docker build -t "$IMAGE" "$HERE/../.."
    else
        docker pull "$IMAGE"
    fi

    if on "$ENABLE_POSTGRES"; then
        compose up -d --wait --wait-timeout 120 postgres
        compose run --rm migrate
    fi
    # Turning a service off has to stop it. Compose leaves it running.
    # shellcheck disable=SC2086
    [ -z "$disabled" ] || compose --profile '*' rm --stop --force $disabled

    # shellcheck disable=SC2086
    if ! compose up -d --no-build --remove-orphans --wait --wait-timeout 150 $enabled; then
        ! on "$ENABLE_WEB" || web_health || true
        fail "something did not start. See: ./run.sh compose logs"
    fi
    check_workers
    say ""
    goal_output
    ! on "$ENABLE_WEB" || web_health
}

# The bots and the sweep have no health check, and compose calls them started
# the moment they run, even when they are about to exit and start over.
check_workers() {
    local service before after workers=""
    ! on "$ENABLE_BOTS" || workers="bots"
    ! on "$ENABLE_SWEEP" || workers="$workers sweep"
    [ -n "$workers" ] || return 0
    before=$(for service in $workers; do restarts "$service"; done)
    say "Watching for restarts: $workers"
    sleep 15
    after=$(for service in $workers; do restarts "$service"; done)
    [ "$before" = "$after" ] || {
        # A failed database connection names the host and the user.
        [ -z "${PUBLIC_LOG:-}" ] ||
            fail "a process keeps exiting. To see why, run on the server: ./run.sh compose logs $workers"
        for service in $workers; do compose logs --no-log-prefix --tail 5 "$service" >&2; done
        fail "a process keeps exiting. The last lines of its log are above"
    }
}

# Its start time changes with every restart, unlike its state, which is
# "running" for a moment each time round.
restarts() {
    local id
    id=$(compose ps -aq "$1")
    docker inspect --format '{{.RestartCount}} {{.State.StartedAt}}' "$id"
}

# The app's own words. It names settings that are wrong, never their values.
web_health() { compose exec -T web python -m scripts.healthcheck; }

goal_output() {
    local list=""
    if on "$ENABLE_WEB"; then list="$list, \"web\""; else WEB_URL=""; fi
    ! on "$ENABLE_BOTS" || list="$list, \"bots\""
    ! on "$ENABLE_SWEEP" || list="$list, \"sweep\""
    say "web_url = \"$WEB_URL\""
    say "target = \"selfhosted\""
    say "enabled_processes = [${list#, }]"
}

goal_status() {
    compose ps -a
    if on "$ENABLE_WEB"; then
        say ""
        web_health || fail "the web app is not healthy"
    fi
}

goal_destroy() {
    if [ "${DELETE_DATA:-}" = yes ]; then
        compose --profile '*' down --remove-orphans --volumes
        say "Removed, with the database and certificates."
    else
        compose --profile '*' down --remove-orphans
        say "Removed. The database and certificate volumes were kept."
        say "To delete those too, run destroy again with DELETE_DATA=yes."
    fi
}

# ── main ─────────────────────────────────────────────────────────────────

goal=${1:-}
case $goal in
    ""|-h|--help|help) usage; [ -n "$goal" ] || exit 2; exit 0 ;;
    init|validate|plan|deploy|output|status|destroy|compose) ;;
    *) usage >&2; fail "unknown goal: $goal" ;;
esac

# Also called from a Makefile and over SSH, so a relative path is relative to
# wherever that was.
case $SETTINGS in /*) ;; *) SETTINGS=$PWD/$SETTINGS ;; esac

command -v docker >/dev/null 2>&1 || fail "Docker is not installed. See https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || fail "the Docker Compose plugin is not installed"

case $goal in
    init|validate|plan|deploy) "goal_$goal" ;;
    output|status|destroy) load_what_there_is; "goal_$goal" ;;
    compose) shift; load_what_there_is; compose "$@" ;;
esac
