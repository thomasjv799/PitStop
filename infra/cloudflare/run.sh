#!/usr/bin/env bash
# The one entry point for the Cloudflare target. Works with the bash 3.2 on macOS.
#   ./run.sh init | secrets | validate | plan | deploy | destroy | output | status
#
# Settings come from settings.tfvars, and the environment wins: IMAGE,
# ADMIN_EMAIL and so on override the file, under the same names every target uses.
set -euo pipefail

goal="${1:-}"

# A relative path means relative to where the caller is, not to this folder.
backend="${TF_BACKEND_CONFIG:-}"
case "$backend" in "" | /*) ;; *) backend="$PWD/$backend" ;; esac

cd "$(dirname "${BASH_SOURCE[0]}")"
[ -n "$backend" ] || { [ -f backend.hcl ] && backend="$PWD/backend.hcl"; } || true

die() {
  echo "cloudflare: $*" >&2
  exit 1
}

command -v terraform >/dev/null || die "terraform is not installed"
command -v node >/dev/null || die "node is not installed (22.18 or newer)"
# The tests run TypeScript directly, which needs this version.
node -e 'const [a, b] = process.versions.node.split("."); process.exit(a > 22 || (a == 22 && b >= 18) ? 0 : 1)' ||
  die "node 22.18 or newer is needed, this is $(node --version)"
export TF_IN_AUTOMATION=1 # drops the "you may now run" advice
export WRANGLER_SEND_METRICS=false WRANGLER_HIDE_BANNER=true

# Never empty, because bash 3.2 treats an empty array as unset under set -u.
settings=(-compact-warnings)
[ -f settings.tfvars ] && settings+=(-var-file=settings.tfvars)
for name in app_name environment domain image auth_mode admin_email oidc_issuer \
  oidc_provider_name enable_web enable_bots enable_sweep cloudflare_account_id; do
  upper="$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')"
  value="${!upper:-}"
  [ -n "$value" ] && settings+=(-var "$name=$value")
done

wrangler() { ./node_modules/.bin/wrangler "$@"; }

# The provider reports whose token it was, and a CI log may be public.
hide_author() {
  trap '' INT TERM # Ctrl-C is for Terraform, which still has state to save
  sed -E 's/(author_email[^"]*)"[^"]*"/\1"(hidden)"/g'
}

# What was asked for, which need not be in Cloudflare's registry yet.
image="${IMAGE:-}"
if [ -z "$image" ] && [ -f settings.tfvars ]; then
  image="$(sed -n 's/^[[:space:]]*image[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' settings.tfvars)"
fi
image="${image:-${TF_VAR_image:-}}" # Terraform's own way, which the file outranks

is_managed() {
  case "$image" in registry.cloudflare.com/*@sha256:*) ;; *) return 1 ;; esac
}

# Terraform accepts only a digest in Cloudflare's registry. Where the real one is
# not known yet, or does not matter, this stands in for it. The last -var wins.
use_placeholder() {
  settings+=(-var "image=registry.cloudflare.com/0/not-copied-yet@sha256:$(printf '%064d' 0)")
}

# Installs exactly what the lock file says, and only when it changed.
packages() {
  if [ ! -f node_modules/.package-lock.json ] || [ package-lock.json -nt node_modules/.package-lock.json ]; then
    npm ci --no-audit --no-fund
  fi
}

# Terraform reads the bundled Worker, even to destroy it.
build() {
  packages
  npm run --silent build
}

init() {
  if [ -n "$backend" ]; then
    [ -f "$backend" ] || die "state settings file not found: $backend"
    printf 'terraform {\n  backend "s3" {}\n}\n' >backend.tf
    terraform init -input=false -backend-config="$backend"
  else
    terraform init -input=false
  fi
}

# A runner's disk is thrown away. State kept there would be lost, and the next
# run would try to create everything a second time.
need_shared_state() {
  if [ -n "${CI:-}" ] && [ -z "$backend" ]; then
    die "refusing to $goal from CI without shared state. Set TF_BACKEND_CONFIG (see README.md)"
  fi
}

# `console` applies the variable rules without credentials, so a missing
# setting is named here rather than after a login.
evaluate() {
  echo "$1" | terraform console "${settings[@]}" | tr -d '"'
}

check_settings() {
  # It reports a broken rule but still exits 0, so read what it said.
  local problems
  problems="$(evaluate local.name 2>&1 >/dev/null)" || true
  case "$problems" in
    *Error:*)
      echo "$problems" >&2
      die "settings are missing or wrong; see above"
      ;;
  esac
}

# Terraform cannot sign in by itself, so without a token it borrows Wrangler's.
check_login() {
  if [ -z "${CLOUDFLARE_API_TOKEN:-}" ]; then
    CLOUDFLARE_API_TOKEN="$(wrangler auth token --json 2>/dev/null |
      node -p 'JSON.parse(require("fs").readFileSync(0, "utf8")).token || process.exit(1)' 2>/dev/null)" ||
      die "not signed in to Cloudflare. Run 'npx wrangler login' in infra/cloudflare, or set CLOUDFLARE_API_TOKEN"
  fi
  CLOUDFLARE_ACCOUNT_ID="$(evaluate var.cloudflare_account_id)"
  export CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID
  export REST_API_BEARER="$CLOUDFLARE_API_TOKEN" # the restapi provider's name for it
  node api.mjs check || die "the sign-in does not work for this account"
}

# Cloudflare runs images only from its own registry. Building this one line
# gives a copy with a single platform, whatever the original was.
copy_image() {
  local repository tag
  command -v docker >/dev/null || die "docker is needed to copy $image to Cloudflare's registry"
  repository="$(evaluate local.name)"
  echo "FROM $image" | docker build --platform linux/amd64 --provenance=false -t "$repository:copy" - ||
    die "could not read the image $image"
  [ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$repository:copy")" = linux/amd64 ] ||
    die "$image is not built for linux/amd64, the only platform Cloudflare runs"
  # Named by content, so no deployment overwrites the image of an earlier one.
  tag="$repository:$(docker image inspect --format '{{.Id}}' "$repository:copy" | cut -c 8-23)"
  docker tag "$repository:copy" "$tag"
  wrangler containers push "$tag" || die "could not push to Cloudflare's registry"
  image="$(docker image inspect --format '{{join .RepoDigests "\n"}}' "registry.cloudflare.com/$CLOUDFLARE_ACCOUNT_ID/$tag" |
    grep "^registry.cloudflare.com/$CLOUDFLARE_ACCOUNT_ID/$repository@" | head -n 1)" || true
  is_managed || die "the image was pushed, but its digest is unknown"
  settings+=(-var "image=$image")
  echo "Running as $image"
}

case "$goal" in
  init)
    build
    init
    ;;
  secrets)
    build
    init
    use_placeholder
    check_settings
    check_login
    prefix="$(evaluate local.secret_prefix)"
    # Typed values are not echoed, and go to Node on standard input, so they
    # land in neither the shell history nor the process list.
    for name in $(evaluate 'join(" ", concat(local.required_secrets, local.optional_secrets))'); do
      read -rs -p "$name (enter to keep as it is): " value </dev/tty
      echo
      [ -z "$value" ] || printf '%s' "$value" | node api.mjs secret "$prefix$name"
    done
    echo "Run ./run.sh deploy for a changed secret to reach what is running."
    ;;
  validate)
    build
    npm run --silent typecheck
    npm run --silent test
    # Leaves any real settings and state out of it.
    for name in $(env | sed -n 's/^\(TF_VAR_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    # Named files, so a private settings.tfvars is not held to the same style.
    terraform fmt -check ./*.tf secrets/*.tf tests/*.hcl
    terraform init -backend=false -input=false >/dev/null
    terraform validate
    terraform test
    ;;
  plan)
    build
    init
    if [ -n "$image" ] && ! is_managed; then
      use_placeholder
      echo "$image is copied to Cloudflare's registry on deploy. The plan shows a placeholder for it."
    fi
    check_settings
    check_login
    terraform plan -input=false "${settings[@]}" | hide_author
    ;;
  deploy)
    need_shared_state
    build
    init
    if [ -n "$image" ] && ! is_managed; then
      use_placeholder
      check_settings
      check_login
      copy_image
    else
      check_settings
      check_login
    fi
    node api.mjs prepare "$image" || die "nothing was deployed"
    # Asks before changing anything at a terminal; in CI, starting the job was the yes.
    if [ -t 0 ]; then
      terraform apply "${settings[@]}"
    else
      terraform apply -input=false -auto-approve "${settings[@]}" | hide_author
    fi
    ;;
  destroy)
    need_shared_state
    # CONFIRM answers for a caller that has already asked.
    answer="${CONFIRM:-}"
    if [ -z "$answer" ]; then
      printf 'This deletes the Worker and its containers on Cloudflare. Secrets and copied images stay. Type cloudflare to continue: '
      read -r answer || true
    fi
    [ "$answer" = "cloudflare" ] || die "nothing was destroyed"
    build
    init
    use_placeholder
    check_settings
    check_login
    id="$(terraform output -raw container_application 2>/dev/null)" || id=""
    failed=""
    terraform destroy -auto-approve "${settings[@]}" | hide_author || failed=1
    # A container outlives its Worker and keeps costing money, so ask Cloudflare,
    # above all after a failure. The state may be empty or out of date.
    left="$(node api.mjs left "$(evaluate local.name)" "$id")" ||
      die "could not check for containers left behind. Look with 'npx wrangler containers list'"
    [ -z "$left" ] || die "still there and still billed: $(echo "$left" | tr "\n" " ")- delete with 'npx wrangler containers delete <id>'"
    [ -z "$failed" ] || die "not everything was deleted; see above. Running destroy again is safe"
    ;;
  output)
    init >/dev/null # state may be elsewhere, and this may be a fresh checkout
    terraform output
    ;;
  status)
    init >/dev/null
    # With no state this prints a warning and exits 0, hence the comparison.
    [ "$(terraform output -raw target 2>/dev/null)" = "cloudflare" ] || die "nothing is deployed from here"
    terraform output enabled_processes
    case "$(terraform output -json enabled_processes)" in *'"web"'*) ;; *) exit 0 ;; esac
    url="$(terraform output -raw web_url)"
    [ -n "$url" ] || die "the account has no workers.dev name yet. Choose one in the dashboard, or set domain"
    # /healthz answers 200 even when misconfigured, so read what it says. This
    # wakes the container, so allow for a cold start.
    body="$(curl -fsS --max-time 60 "$url/healthz")" || die "$url is not answering"
    echo "$url $body"
    case "$body" in *'"status":"ok"'*) ;; *) die "the web app is running but not healthy" ;; esac
    ;;
  *)
    die "usage: run.sh init|secrets|validate|plan|deploy|destroy|output|status"
    ;;
esac
