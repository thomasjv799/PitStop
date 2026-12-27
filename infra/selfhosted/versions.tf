terraform {
  required_version = ">= 1.11"

  required_providers {
    docker = {
      source  = "kreuzwerker/docker"
      version = "~> 4.7"
    }
  }
}

# Without a host this reads DOCKER_HOST, which run.sh sets to whatever the
# docker command itself is using.
provider "docker" {
  host = var.docker_host == "" ? null : var.docker_host
}
