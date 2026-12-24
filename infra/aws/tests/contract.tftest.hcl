# Runs against a mocked AWS: no account, no credentials, nothing created.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["ap-south-1a", "ap-south-1b", "ap-south-1c"] }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:ap-south-1:123456789012:repository/mock" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:ap-south-1:123456789012:log-group:mock" }
  }
  mock_resource "aws_ecs_cluster" {
    defaults = { arn = "arn:aws:ecs:ap-south-1:123456789012:cluster/mock" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn                  = "arn:aws:ecs:ap-south-1:123456789012:task-definition/mock:1"
      arn_without_revision = "arn:aws:ecs:ap-south-1:123456789012:task-definition/mock"
    }
  }
  mock_resource "aws_ecs_express_gateway_service" {
    defaults = {
      ingress_paths = [{ access_type = "PUBLIC", endpoint = "https://ng-mock.ecs.ap-south-1.on.aws" }]
    }
  }
}

variables {
  image       = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/pitstop-production:abc123"
  admin_email = "owner@demo.example"
}

run "only_web_by_default" {
  assert {
    condition     = output.enabled_processes == tolist(["web"]) && output.target == "aws"
    error_message = "Only the web app may be on by default."
  }
  assert {
    condition     = length(aws_ecs_service.bots) == 0
    error_message = "The bots must be off by default."
  }
  assert {
    condition     = length(aws_scheduler_schedule.sweep) == 0 && length(aws_ecs_task_definition.task) == 0
    error_message = "The sweep must be off by default."
  }
  assert {
    condition     = output.web_url == "https://ng-mock.ecs.ap-south-1.on.aws"
    error_message = "web_url must be the HTTPS address AWS issued."
  }
  assert {
    condition     = local.web_environment["FORWARDED_ALLOW_IPS"] == aws_vpc.this.cidr_block
    error_message = "Forwarded headers must be trusted from this network and nowhere else."
  }
}

run "bots_and_sweep_can_be_enabled" {
  variables {
    enable_bots  = true
    enable_sweep = true
  }

  assert {
    condition     = output.enabled_processes == tolist(["web", "bots", "sweep"])
    error_message = "All three processes should be reported."
  }
  assert {
    condition = (
      aws_ecs_service.bots[0].desired_count == 1 &&
      aws_ecs_service.bots[0].deployment_maximum_percent == 100 &&
      aws_ecs_service.bots[0].deployment_minimum_healthy_percent == 0 &&
      aws_ecs_service.bots[0].availability_zone_rebalancing == "DISABLED"
    )
    error_message = "No deployment or rebalance may ever run two bots."
  }
  assert {
    condition = (
      aws_scheduler_schedule.sweep[0].schedule_expression == "cron(30 1 * * ? *)" &&
      aws_scheduler_schedule.sweep[0].schedule_expression_timezone == "UTC"
    )
    error_message = "The sweep runs at 01:30 UTC."
  }
  assert {
    condition     = jsondecode(aws_ecs_task_definition.task["bots"].container_definitions)[0].command == ["python", "main.py"]
    error_message = "The bots task must run main.py."
  }
}

run "registry_can_be_created_before_any_image" {
  variables {
    enable_web  = false
    image       = ""
    admin_email = ""
  }

  assert {
    condition     = length(output.enabled_processes) == 0 && output.web_url == ""
    error_message = "With everything off, nothing should run."
  }
}

run "each_process_reads_only_its_own_secrets" {
  variables {
    enable_bots = true
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.execution["web"].policy, "DISCORD_BOT_TOKEN")
    error_message = "The web app has no business reading the bot token."
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.execution["bots"].policy, "SESSION_SECRET")
    error_message = "The bots have no business reading the session secret."
  }
}

run "secrets_are_references_only" {
  variables {
    enable_bots  = true
    enable_sweep = true
    enable_email = true
  }

  assert {
    condition = alltrue(flatten([
      for task in aws_ecs_task_definition.task : [
        for secret in jsondecode(task.container_definitions)[0].secrets :
        startswith(secret.valueFrom, "arn:aws:ssm:ap-south-1:123456789012:parameter/pitstop/production/")
      ]
    ]))
    error_message = "Every task secret must be a parameter ARN."
  }
  assert {
    condition = toset([
      for secret in aws_ecs_express_gateway_service.web[0].primary_container[0].secret : secret.value_from
      ]) == toset([
      for name in ["DATABASE_URI", "SESSION_SECRET", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"] :
      "arn:aws:ssm:ap-south-1:123456789012:parameter/pitstop/production/${name}"
    ])
    error_message = "The web app must get its four secrets, as parameter ARNs."
  }
  assert {
    condition = length(setintersection(
      toset(nonsensitive(keys(local.web_environment))),
      toset([for name in output.secret_parameters : basename(name)]),
    )) == 0
    error_message = "A secret must not be passed as a plain environment variable."
  }
  assert {
    condition     = length(output.secret_parameters) == 8
    error_message = "Everything on needs all eight secrets."
  }
  # A variable or output with one of these names would put a value in the state.
  assert {
    condition = alltrue([
      for name in output.secret_parameters :
      !strcontains(lower(file("variables.tf")), "\"${lower(basename(name))}\"") &&
      !strcontains(lower(file("outputs.tf")), "\"${lower(basename(name))}\"")
    ])
    error_message = "No variable or output may carry a secret."
  }
}

run "custom_domain_fixes_the_callback" {
  variables {
    domain = "fleet.demo.example"
  }

  assert {
    condition = (
      output.web_url == "https://fleet.demo.example" &&
      local.web_environment["OIDC_REDIRECT_URI"] == "https://fleet.demo.example/auth/callback"
    )
    error_message = "A custom domain must set both the address and the sign-in callback."
  }
}

run "dev_sign_in_is_refused" {
  command = plan
  variables {
    auth_mode = "dev"
  }
  expect_failures = [var.auth_mode]
}

run "mock_sign_in_is_refused" {
  command = plan
  variables {
    auth_mode = "mock"
  }
  expect_failures = [var.auth_mode]
}

run "oidc_needs_an_issuer" {
  command = plan
  variables {
    auth_mode = "oidc"
  }
  expect_failures = [var.oidc_issuer]
}

run "missing_image_is_named" {
  command = plan
  variables {
    image = ""
  }
  expect_failures = [var.image]
}
