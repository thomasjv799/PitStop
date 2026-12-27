# Looks up what the Secrets Store holds. An account has one store, shared by
# everything on it, so Terraform only reads from it: owning it would mean that
# destroy takes other projects' secrets along.

terraform {
  required_providers {
    cloudflare = { source = "cloudflare/cloudflare" }
  }
}

variable "account_id" { type = string }

variable "prefix" {
  description = "The store is shared, so names begin with whose they are."
  type        = string
}

data "cloudflare_secrets_stores" "account" {
  account_id = var.account_id
}

data "cloudflare_secrets_store_secrets" "app" {
  count = length(data.cloudflare_secrets_stores.account.result) > 0 ? 1 : 0

  account_id = var.account_id
  store_id   = data.cloudflare_secrets_stores.account.result[0].id
  search     = var.prefix
}

output "store_id" {
  value = one(data.cloudflare_secrets_store_secrets.app[*].store_id)
}

output "modified" {
  description = "Name, without the prefix, to when it last changed. The API never returns a value."
  value = {
    for secret in flatten(data.cloudflare_secrets_store_secrets.app[*].result) :
    trimprefix(secret.name, var.prefix) => secret.modified if startswith(secret.name, var.prefix)
  }
}
