# shellcheck shell=bash disable=SC2034  # used by the scripts that source it
# Shared by backup.sh and restore.sh. Sourced, not run.

# Everything PitStop owns that cannot be made again. The database is shared
# with DropHunter, so tables are named, never "all of them". A test fails when
# a migration adds a table that is in neither this list nor its exceptions.
TABLES="vehicles reminder_log reminder_snooze web_users notification_recipients vehicle_costs"

# Same major version as the hosted server: pg_dump refuses a newer one.
IMAGE=postgres:17-alpine

die() { echo "error: $*" >&2; exit 1; }

# Runs a step with its error output held back. The workflow's log is public,
# and Postgres puts host names, user names and row values in its messages.
quietly() {
  local what=$1; shift
  "$@" 2>"$WORK/stderr" && return 0
  if [ -n "${GITHUB_ACTIONS:-}" ]; then
    echo "The message is hidden because this log is public. Run the script on your own computer to see it." >&2
  else
    cat "$WORK/stderr" >&2
  fi
  die "$what failed"
}

# Inside a container, localhost is the container.
reachable_uri() {
  printf '%s' "$1" | sed -E 's#(@|//)(localhost|127\.0\.0\.1)([:/])#\1host.docker.internal\3#'
}

need() {
  command -v docker >/dev/null || die "docker is needed"
  command -v openssl >/dev/null || die "openssl is needed"
  docker info >/dev/null 2>&1 || die "docker is not running"
}

# A private Postgres with no published port, holding data only while we run.
start_postgres() {
  BOX=$(docker run -d --rm --add-host host.docker.internal:host-gateway \
    --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD="$(openssl rand -hex 16)" "$IMAGE") ||
    die "could not start Postgres"
  local tries=0
  # Over TCP: the image's setup phase answers on the socket, then restarts.
  until docker exec "$BOX" pg_isready -q -h 127.0.0.1 -U postgres; do
    tries=$((tries + 1)); [ "$tries" -lt 60 ] || die "Postgres did not start"
    sleep 0.5
  done
}

# in_box URI TOOL [ARGS]: a Postgres client against URI. "postgres" is the
# throwaway database itself. The address goes in through the environment,
# but the client gets it as an argument: on a shared Linux computer, other users
# could see it with ps while this runs.
in_box() {
  local uri=$1; shift
  URI=$uri docker exec -i -e URI -e PGUSER=postgres "$BOX" \
    sh -c 'tool=$1; shift; exec "$tool" -d "$URI" "$@"' sh "$@"
}

start_work() {
  umask 077
  WORK=$(mktemp -d); BOX=""
  trap 'rm -rf "$WORK"; [ -z "$BOX" ] || docker rm -fv "$BOX" >/dev/null 2>&1 || true' EXIT
}
