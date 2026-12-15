provider "aws" {
  region = var.region

  # Added to every resource this provider creates that supports tags, so the
  # whole deployment can be found (and costed) by tag in the AWS console.
  default_tags {
    tags = local.common_tags
  }
}

locals {
  # Project is what scripts/aws_demo.sh verify-destroyed searches for after a
  # destroy, so it follows var.name.
  common_tags = {
    Project   = var.name
    ManagedBy = "terraform"
    Repo      = "drew-garcia/card-authorization-service"
  }
}

# The random provider needs no configuration; it runs locally.
provider "random" {}

# Who and where we are, for building ARNs in iam.tf without hard-coding the
# account ID. aws_partition gives "aws" (or "aws-cn"/"aws-us-gov" elsewhere).
data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
