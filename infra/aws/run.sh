#!/usr/bin/env bash
# The one entry point for the AWS target. Works with the bash 3.2 on macOS.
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
  echo "aws: $*" >&2
  exit 1
}

command -v terraform >/dev/null || die "terraform is not installed"
export TF_IN_AUTOMATION=1 # drops the "you may now run" advice

# Never empty, because bash 3.2 treats an empty array as unset under set -u.
settings=(-compact-warnings)
[ -f settings.tfvars ] && settings+=(-var-file=settings.tfvars)
for name in app_name environment domain image auth_mode admin_email oidc_issuer \
  oidc_provider_name enable_web enable_bots enable_sweep enable_email aws_region \
  cpu_architecture log_retention_days; do
  upper="$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')"
  value="${!upper:-}"
  [ -n "$value" ] && settings+=(-var "$name=$value")
done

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

check_login() {
  command -v aws >/dev/null || die "the aws command is not installed"
  aws sts get-caller-identity >/dev/null || die "not signed in to AWS. Set AWS_PROFILE or run 'aws sso login'"
}

# ECS only finds a missing parameter when a task fails to start. Asks which
# names are invalid; no value is decrypted or printed.
check_secrets() {
  local region name invalid missing=""
  region="$(evaluate var.aws_region)"
  for name in $(evaluate 'join(" ", local.required_parameters)'); do
    invalid="$(aws ssm get-parameters --region "$region" --names "$name" \
      --query 'InvalidParameters' --output text)" || die "could not check whether $name exists; see above"
    [ -z "$invalid" ] || missing="$missing $name"
  done
  [ -z "$missing" ] || die "these parameters do not exist yet:$missing. Run ./run.sh secrets"
}

case "$goal" in
  init)
    init
    ;;
  secrets)
    init
    check_settings
    check_login
    region="$(evaluate var.aws_region)"
    # Typed values are not echoed, and reach the AWS CLI on standard input, so
    # they land in neither the shell history nor the process list.
    for name in $(evaluate 'join(" ", local.required_parameters)'); do
      read -rs -p "$name (enter to keep as it is): " value </dev/tty
      echo
      [ -z "$value" ] || printf '%s' "$value" | aws ssm put-parameter --region "$region" \
        --name "$name" --type SecureString --overwrite --value file:///dev/stdin >/dev/null
    done
    ;;
  validate)
    # Leaves any real settings and state out of it.
    for name in $(env | sed -n 's/^\(TF_VAR_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    # Named files, so a private settings.tfvars is not held to the same style.
    terraform fmt -check ./*.tf tests/*.hcl
    terraform init -backend=false -input=false >/dev/null
    terraform validate
    terraform test
    ;;
  plan)
    init
    check_settings
    check_login
    terraform plan -input=false "${settings[@]}"
    ;;
  deploy)
    need_shared_state
    init
    check_settings
    check_login
    check_secrets
    # Asks before changing anything at a terminal; in CI, starting the job was the yes.
    if [ -t 0 ]; then
      terraform apply "${settings[@]}"
    else
      terraform apply -input=false -auto-approve "${settings[@]}"
    fi
    ;;
  destroy)
    need_shared_state
    # CONFIRM answers for a caller that has already asked.
    answer="${CONFIRM:-}"
    if [ -z "$answer" ]; then
      printf 'This deletes everything this target created on AWS. Type aws to continue: '
      read -r answer || true
    fi
    [ "$answer" = "aws" ] || die "nothing was destroyed"
    init
    check_settings
    check_login
    terraform destroy -auto-approve "${settings[@]}"
    ;;
  output)
    init >/dev/null # state may be elsewhere, and this may be a fresh checkout
    terraform output
    ;;
  status)
    init >/dev/null
    # With no state this prints a warning and exits 0, hence the comparison.
    [ "$(terraform output -raw target 2>/dev/null)" = "aws" ] || die "nothing is deployed from here"
    url="$(terraform output -raw web_url)"
    terraform output enabled_processes
    [ -n "$url" ] || exit 0
    # /healthz answers 200 even when misconfigured, so read what it says.
    body="$(curl -fsS --max-time 20 "$url/healthz")" || die "$url is not answering"
    echo "$url $body"
    case "$body" in *'"status":"ok"'*) ;; *) die "the web app is running but not healthy" ;; esac
    ;;
  *)
    die "usage: run.sh init|secrets|validate|plan|deploy|destroy|output|status"
    ;;
esac
