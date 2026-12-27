output "web_url" {
  description = "Where the web app answers. Empty when enable_web is off."
  value = !var.enable_web ? "" : (
    local.domain != "" ? "https://${local.domain}" : "http://localhost:${var.http_port}"
  )
}

output "target" {
  value = "selfhosted"
}

output "enabled_processes" {
  value = tolist([for name in ["web", "bots", "sweep"] : name if local.enabled[name]])
}
