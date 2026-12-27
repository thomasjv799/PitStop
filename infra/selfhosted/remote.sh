#!/usr/bin/env bash
# The server's half of .github/workflows/deploy.yml. The workflow unpacks this
# directory into a temporary one on the server and runs it from there:
#   remote.sh plan|deploy <image> <deploy path>
# The server's settings and state stay where they are. Only the image line of
# the settings is ever changed.
set -euo pipefail

fresh="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
action="${1:-}"
image="${2:-}"
path="${3:-}"

die() {
  echo "remote: $*" >&2
  exit 1
}

case "$action" in plan | deploy) ;; *) die "the action must be plan or deploy" ;; esac
[[ $image =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || die "that is not an image reference"
case "$path" in /*) ;; *) die "DEPLOY_PATH must be an absolute path" ;; esac
settings="$path/settings.tfvars"
[ -f "$settings" ] ||
  die "there is no $settings on the server. Set it up once by hand, see infra/selfhosted/README.md"

# Exported, so it wins over the file for this run.
export IMAGE="$image" SETTINGS_DIR="$path"
# What this prints ends up in a job log that anyone can read.
export PUBLIC_LOG=1

if [ "$action" = plan ]; then
  exec bash "$fresh/run.sh" plan
fi

# Terraform reads every .tf file there, so one that no longer exists has to go.
rm -f "$path"/*.tf
cp "$fresh"/*.tf "$fresh"/{run.sh,Caddyfile,.terraform.lock.hcl} "$path/"
image_line='^[[:space:]]*image[[:space:]]*='
echo "Replacing $(grep "$image_line" "$settings" || echo 'the default image')"
bash "$path/run.sh" deploy

# Only after it worked, so a failed deploy leaves the last good image on record.
umask 077
{
  grep -v "$image_line" "$settings" || true
  printf 'image = "%s"\n' "$image"
} >"$settings.new"
mv "$settings.new" "$settings"
