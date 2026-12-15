variable "name" {
  description = "Prefix for resource names and for the SSM parameter path (/<name>/...)."
  type        = string
  default     = "card-authz"
}

variable "region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "instance_type" {
  description = "EC2 instance type for the Docker Compose host. t4g is Graviton (arm64); the AMI architecture follows whatever type is chosen."
  type        = string
  default     = "t4g.large"
}

variable "git_ref" {
  description = "Full 40-character commit SHA to deploy. A SHA (not a branch) so the same plan always deploys the same code."
  type        = string
  # No default on purpose: every apply must say exactly which commit it ships.

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.git_ref))
    error_message = "git_ref must be a full 40-character lowercase hex commit SHA (git rev-parse HEAD)."
  }
}

variable "repo_url" {
  description = "HTTPS URL the instance clones the repository from (must be public: the instance has no Git credentials)."
  type        = string
  default     = "https://github.com/drew-garcia/card-authorization-service.git"
}

variable "root_volume_gb" {
  description = "Size of the instance's root volume in GiB (Docker images and build cache live here)."
  type        = number
  default     = 30
}

variable "db_instance_class" {
  description = "RDS instance class for Postgres."
  type        = string
  default     = "db.t4g.micro"
}

variable "secrets_version" {
  description = "Version number for every write-only secret. Write-only values are only sent to AWS when this changes, so bump it (2, 3, ...) to rotate the Postgres and Grafana passwords together."
  type        = number
  default     = 1

  validation {
    condition     = var.secrets_version >= 1 && floor(var.secrets_version) == var.secrets_version
    error_message = "secrets_version must be a whole number, 1 or more."
  }
}
