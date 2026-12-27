output "web_url" {
  description = "Where the web app answers. Empty when enable_web is off."
  value = !var.enable_web ? "" : (
    local.domain != "" ? "https://${local.domain}" : local.workers_dev_url
  )
}

output "target" {
  value = "cloudflare"
}

output "enabled_processes" {
  value = tolist(local.enabled)
}

output "container_application" {
  description = "Id of what Cloudflare bills. run.sh checks that it is gone after destroy."
  value       = restapi_object.containers.id
}

output "secret_names" {
  description = "Names that must exist in the Secrets Store for what is enabled. Names, never values."
  value       = [for name in local.required_secrets : "${local.secret_prefix}${name}"]
}

locals {
  # Null on an account that has not chosen its workers.dev name yet.
  workers_dev_url = try("https://${trimprefix(cloudflare_worker.app.subdomain.url, "https://")}", "")
}
