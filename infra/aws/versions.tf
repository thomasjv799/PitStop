terraform {
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.71 added cpu_architecture to the Express Mode resource.
      version = "~> 6.75"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      app         = var.app_name
      environment = var.environment
      managed_by  = "terraform"
    }
  }
}
