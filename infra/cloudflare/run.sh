#!/usr/bin/env bash
# The one entry point for the Cloudflare target. Works with the bash 3.2 on macOS.
#   ./run.sh init | secrets | validate | plan | deploy | destroy | output | status
#
# Settings come from settings.env, and the environment wins: IMAGE, ADMIN_EMAIL
# and so on, under the same names every target uses.
set -euo pipefail

goal="${1:-}"
cd "$(dirname "${BASH_SOURCE[0]}")"
export WRANGLER_SEND_METRICS=false WRANGLER_HIDE_BANNER=true

config=.wrangler/pitstop/wrangler.json

die() {
  echo "cloudflare: $*" >&2
  exit 1
}

command -v node >/dev/null || die "node is not installed (22.18 or newer)"

# Type stripping, which lets render.mjs share processes.ts with the Worker,
# needs this version.
node -e 'const [a, b] = process.versions.node.split("."); process.exit(a > 22 || (a == 22 && b >= 18) ? 0 : 1)' ||
  die "node 22.18 or newer is needed, this is $(node --version)"

file=/dev/null
[ -f settings.env ] && file=settings.env
# A blank variable, common in CI, must not hide what the file says.
for name in APP_NAME ENVIRONMENT DOMAIN IMAGE AUTH_MODE ADMIN_EMAIL OIDC_ISSUER \
  OIDC_PROVIDER_NAME WORKERS_SUBDOMAIN ENABLE_WEB ENABLE_BOTS ENABLE_SWEEP; do
  [ -n "${!name:-}" ] || unset "$name"
done
render() { node --disable-warning=ExperimentalWarning --env-file="$file" render.mjs "$@"; }
wrangler() { ./node_modules/.bin/wrangler "$@"; }

# Installs exactly what the lock file says, and only when it changed.
packages() {
  if [ ! -f node_modules/.package-lock.json ] || [ package-lock.json -nt node_modules/.package-lock.json ]; then
    npm ci --no-audit --no-fund
  fi
}

check_login() {
  wrangler whoami -c "$config" --json >/dev/null 2>&1 ||
    die "not signed in to Cloudflare. Run 'npx wrangler login' in infra/cloudflare, or set CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID"
}

# --var repeats the address only because Wrangler prints values from the
# config but hides those, and a deploy log may be public.
deploy() {
  wrangler deploy -c "$config" --var "ADMIN_EMAIL:$(render email)" "$@"
}

# The ids of this deployment's containers, found by name.
container_ids() {
  wrangler containers list -c "$config" --json </dev/null |
    node -e 'const all = JSON.parse(require("fs").readFileSync(0, "utf8"));
      for (const { id, name } of all) if (name === process.argv[1]) console.log(id);' "$(render name)"
}

case "$goal" in
  init)
    packages
    ;;
  secrets)
    packages
    render
    check_login
    # Each prompt hides what is typed. The first one offers to create the
    # Worker: say yes, it stays empty until the first deploy.
    for name in $(render secrets); do wrangler secret put "$name" -c "$config"; done
    ;;
  validate)
    packages
    npm run --silent typecheck
    npm run --silent test
    # Bundles and checks the config with made-up settings. An image already in
    # Cloudflare's registry needs no Docker, and --dry-run needs no account.
    render sample
    wrangler deploy -c .wrangler/sample/wrangler.json --dry-run --outdir .wrangler/sample/out
    ;;
  plan)
    packages
    render plan
    check_login
    deploy --dry-run
    # The next deploy renders its own config, with the real image.
    echo "The image is not checked here: $(node -p 'process.env.IMAGE || "see settings.env"')"
    echo "Deployed now:"
    wrangler deployments status -c "$config" || echo "  nothing yet"
    ;;
  deploy)
    packages
    render
    check_login
    deploy
    render output
    ;;
  destroy)
    # CONFIRM answers for a caller that has already asked.
    answer="${CONFIRM:-}"
    if [ -z "$answer" ]; then
      printf 'This deletes the Worker, its containers and its secrets on Cloudflare. Type cloudflare to continue: '
      read -r answer || true
    fi
    [ "$answer" = "cloudflare" ] || die "nothing was destroyed"
    packages
    render
    check_login
    # Deleting the Worker leaves its containers running and billed, and --force
    # only makes Wrangler say so. Look first, while everything still exists, and
    # carry on if the Worker is already gone, so a second run can finish the job.
    ids="$(container_ids)" || die "could not list the containers, so nothing was destroyed"
    # The list is one page long, so finding nothing is not proof on a big account.
    [ -n "$ids" ] || echo "cloudflare: no container named $(render name) was found. Check with 'npx wrangler containers list'; one left behind keeps costing money" >&2
    left=""
    wrangler delete -c "$config" --force || left=" the Worker"
    for id in $ids; do
      wrangler containers delete "$id" -c "$config" </dev/null || left="$left container $id"
    done
    [ -z "$left" ] || die "could not delete:$left. A container left behind keeps costing money"
    ;;
  output)
    render output
    ;;
  status)
    packages
    render
    check_login
    wrangler deployments status -c "$config" || die "nothing is deployed"
    case "$(render output)" in *'"web"'*) ;; *) exit 0 ;; esac
    url="$(render url)"
    [ -n "$url" ] || die "the address is unknown. Set DOMAIN or WORKERS_SUBDOMAIN"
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
