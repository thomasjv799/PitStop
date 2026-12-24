# ── Web ──────────────────────────────────────────────────────────────────

resource "aws_ecs_express_gateway_service" "web" {
  count = var.enable_web ? 1 : 0

  service_name            = "${local.name}-web"
  cluster                 = aws_ecs_cluster.this.name
  execution_role_arn      = aws_iam_role.execution["web"].arn
  infrastructure_role_arn = aws_iam_role.infrastructure[0].arn
  cpu                     = "256"
  memory                  = "512"
  cpu_architecture        = var.cpu_architecture
  health_check_path       = "/healthz"
  wait_for_steady_state   = true

  primary_container {
    image          = var.image
    container_port = 8000
    command        = local.processes.web.command

    aws_logs_configuration = [{
      log_group         = aws_cloudwatch_log_group.process["web"].name
      log_stream_prefix = "web"
    }]

    dynamic "environment" {
      # The names are not private, only the address among the values is.
      for_each = toset(nonsensitive(keys(local.web_environment)))
      content {
        name  = environment.value
        value = local.web_environment[environment.value]
      }
    }

    dynamic "secret" {
      for_each = local.processes.web.secrets
      content {
        name       = secret.value
        value_from = local.secret_arns[secret.value]
      }
    }
  }

  # No security group: ECS then makes one that admits only its load balancer.
  network_configuration = [{
    subnets         = aws_subnet.public[*].id
    security_groups = null
  }]

  # The default ceiling is 20 tasks, each holding its own database pool.
  scaling_target = [{
    min_task_count            = 1
    max_task_count            = 2
    auto_scaling_metric       = "AVERAGE_CPU"
    auto_scaling_target_value = 70
  }]

  # The roles must outlive the service or it sticks in DRAINING, and the route
  # must exist first: ECS reads it to decide that the address is public.
  depends_on = [
    aws_iam_role_policy.execution,
    aws_iam_role_policy_attachment.infrastructure,
    aws_route_table_association.public,
    aws_ecs_cluster_capacity_providers.this,
  ]
}

# ── Bots and sweep ───────────────────────────────────────────────────────

resource "aws_ecs_task_definition" "task" {
  for_each = local.tasks

  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.execution[each.key].arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }

  container_definitions = jsonencode([{
    name        = each.key
    image       = var.image
    command     = each.value.command
    essential   = true
    environment = [{ name = "PYTHONUNBUFFERED", value = "1" }]
    secrets     = [for name in each.value.secrets : { name = name, valueFrom = local.secret_arns[name] }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.process[each.key].name
        awslogs-region        = var.aws_region
        awslogs-stream-prefix = each.key
      }
    }
  }])
}

resource "aws_ecs_service" "bots" {
  count = var.enable_bots ? 1 : 0

  name            = "${local.name}-bots"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.task["bots"].arn
  launch_type     = "FARGATE"
  desired_count   = 1

  # Two bots would answer every message twice, so the old one stops before the
  # new one starts. Rebalancing between zones starts first and stops second,
  # so it is off for the same reason.
  deployment_maximum_percent         = 100
  deployment_minimum_healthy_percent = 0
  availability_zone_rebalancing      = "DISABLED"

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.tasks.id]
    assign_public_ip = true # the way out, in place of a NAT gateway
  }

  depends_on = [aws_iam_role_policy.execution, aws_route_table_association.public]
}

resource "aws_scheduler_schedule" "sweep" {
  count = var.enable_sweep ? 1 : 0

  name                         = "${local.name}-sweep"
  description                  = "Daily reminder sweep, 07:00 IST"
  schedule_expression          = "cron(30 1 * * ? *)"
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_ecs_cluster.this.arn
    role_arn = aws_iam_role.scheduler[0].arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.task["sweep"].arn
      launch_type         = "FARGATE"
      task_count          = 1

      network_configuration {
        subnets          = aws_subnet.public[*].id
        security_groups  = [aws_security_group.tasks.id]
        assign_public_ip = true
      }
    }

    # Covers a failure to start. reminder_log stops a repeat from sending twice.
    retry_policy {
      maximum_retry_attempts       = 3
      maximum_event_age_in_seconds = 3600
    }
  }

  depends_on = [aws_iam_role_policy.scheduler]
}
