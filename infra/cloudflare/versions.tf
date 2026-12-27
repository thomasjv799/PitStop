terraform {
  required_version = ">= 1.11"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.30"
    }
    # Only for the container application, which the provider above cannot create.
    restapi = {
      source  = "Mastercard/restapi"
      version = "~> 3.0"
    }
  }
}

# Both take the API token from the environment, where run.sh puts it, so it is
# in no variable and no plan.
provider "cloudflare" {}

provider "restapi" {
  uri                   = "https://api.cloudflare.com/client/v4"
  create_returns_object = true
  update_method         = "PATCH"
}
