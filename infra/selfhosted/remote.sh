#!/usr/bin/env bash
# The server's half of .github/workflows/deploy.yml. The workflow unpacks this
# directory into a temporary one on the server and runs it from there:
#   remote.sh plan|deploy <image> <deploy path>
# The server's own .env stays where it is. Only its IMAGE line is ever changed.
set -euo pipefail

FRESH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ACTION=${1:-}
IMAGE=${2:-}
DEPLOY_PATH=${3:-}

fail() { printf 'remote: %s\n' "$*" >&2; exit 1; }

case $ACTION in plan|deploy) ;; *) fail "the action must be plan or deploy" ;; esac
[[ $IMAGE =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || fail "that is not an image reference"
case $DEPLOY_PATH in /*) ;; *) fail "DEPLOY_PATH must be an absolute path" ;; esac
[ -f "$DEPLOY_PATH/.env" ] ||
    fail "there is no $DEPLOY_PATH/.env on the server. Set it up once by hand, see infra/selfhosted/README.md"

# Exported, so it wins over the file for this run.
export IMAGE ENV_FILE="$DEPLOY_PATH/.env"
# What this prints ends up in a job log that anyone can read.
export PUBLIC_LOG=1

if [ "$ACTION" = plan ]; then
    exec bash "$FRESH/run.sh" plan
fi

for file in run.sh Caddyfile docker-compose.yml docker-compose.local.yml docker-compose.public.yml; do
    cp "$FRESH/$file" "$DEPLOY_PATH/$file"
done
printf 'Replacing %s\n' "$(sed -n 's/^IMAGE=/image: /p' "$ENV_FILE" | tail -n 1)"
bash "$DEPLOY_PATH/run.sh" deploy

# Only after it worked, so a failed deploy leaves the last good image on record.
umask 077
{ grep -v '^IMAGE=' "$ENV_FILE" || true; printf 'IMAGE=%s\n' "$IMAGE"; } > "$ENV_FILE.new"
mv "$ENV_FILE.new" "$ENV_FILE"
