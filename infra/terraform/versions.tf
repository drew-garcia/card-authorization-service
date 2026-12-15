terraform {
  # 1.10 added ephemeral resources (values that are never written to state or
  # plan files); 1.11 added write-only arguments (password_wo, value_wo), which
  # are the only place an ephemeral value can be sent to AWS. We need both.
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0" # any 6.x, never 7.0 (a major version may break things)
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7" # 3.7 added `ephemeral "random_password"`
    }
  }

  # No backend block: state is kept in a local terraform.tfstate file next to
  # this code. Fine for one person; a team would move it to S3 with locking.
  # Because every secret goes through write-only arguments, the state holds no
  # passwords, but it still lists account IDs and resource IDs: don't commit it.
}
