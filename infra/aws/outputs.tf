output "web_url" {
  description = "Where the web app answers. Empty when enable_web is off."
  value = !var.enable_web ? "" : (
    var.domain != "" ? "https://${var.domain}" : local.issued_url
  )
}

output "target" {
  value = "aws"
}

output "enabled_processes" {
  value = tolist([for name in ["web", "bots", "sweep"] : name if contains(keys(local.enabled), name)])
}

output "issued_url" {
  description = "The address AWS issued, which works with or without a custom domain."
  value       = local.issued_url
}

output "image_repository" {
  description = "Push images here."
  value       = aws_ecr_repository.app.repository_url
}

output "secret_parameters" {
  description = "Parameter names that must exist for what is enabled. Names, never values."
  value       = local.required_parameters
}

locals {
  issued_url = try(aws_ecs_express_gateway_service.web[0].ingress_paths[0].endpoint, "")

  required_parameters = sort(distinct(flatten([
    for process in local.enabled : [for name in process.secrets : "${local.secret_path}/${name}"]
  ])))
}
