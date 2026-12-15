# Offline checks of the properties the design relies on (design-notes/aws-deploy.md).
# `terraform test` runs these against a mocked AWS provider: no credentials,
# no network, nothing created. Each `run` plans the configuration and asserts
# on what the plan would create.
#
#   cd infra/terraform && terraform init -backend=false && terraform test

mock_provider "aws" {
  # Data sources return made-up values; these are the ones the configuration
  # reads, shaped like the real API's answers.
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_vpc" {
    defaults = { id = "vpc-0123456789abcdef0" }
  }
  mock_data "aws_subnets" {
    defaults = { ids = ["subnet-bbbb", "subnet-aaaa"] }
  }
  mock_data "aws_subnet" {
    defaults = { id = "subnet-aaaa", availability_zone = "us-east-1a" }
  }
  mock_data "aws_ec2_instance_type_offerings" {
    defaults = { locations = ["us-east-1a", "us-east-1b"] }
  }
  mock_data "aws_ec2_instance_type" {
    defaults = { supported_architectures = ["arm64"] }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "ami-0123456789abcdef0" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

mock_provider "random" {}

variables {
  git_ref = "0123456789abcdef0123456789abcdef01234567"
}

run "nothing_is_reachable_from_outside" {
  command = plan

  # No ingress rule may point at the instance's security group: the only way
  # in is Session Manager.
  assert {
    condition     = aws_vpc_security_group_ingress_rule.rds_from_ec2.from_port == 5432 && aws_vpc_security_group_ingress_rule.rds_from_ec2.to_port == 5432
    error_message = "The only ingress rule is Postgres, port 5432."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.rds_from_ec2.cidr_ipv4 == null
    error_message = "RDS ingress must come from the instance's security group, never a CIDR."
  }
  assert {
    condition     = aws_db_instance.this.publicly_accessible == false
    error_message = "RDS must not have a public address."
  }
  # (No key_name assertion: it's computed, so unknown at plan time. ec2.tf
  # sets none.)
}

run "the_instance_keeps_its_credentials_to_itself" {
  command = plan

  assert {
    condition     = aws_instance.this.metadata_options[0].http_tokens == "required"
    error_message = "IMDSv2 only."
  }
  assert {
    condition     = aws_instance.this.metadata_options[0].http_put_response_hop_limit == 1
    error_message = "Hop limit 1, so containers can't read the instance role's credentials."
  }
  assert {
    condition     = aws_instance.this.root_block_device[0].encrypted == true
    error_message = "The root volume (which holds .env) must be encrypted."
  }
}

run "secrets_are_secure_strings_and_never_in_state" {
  command = plan

  assert {
    condition     = aws_ssm_parameter.postgres_password.type == "SecureString" && aws_ssm_parameter.grafana_admin_password.type == "SecureString"
    error_message = "Passwords are SecureString parameters."
  }
  # Write-only arguments: only their version is planned and stored. (Whether
  # the real state holds the password is checked after a real apply:
  # scripts/aws_demo.sh check-state reads it from SSM and searches the state.)
  assert {
    condition     = aws_ssm_parameter.postgres_password.value_wo_version == 1 && aws_ssm_parameter.grafana_admin_password.value_wo_version == 1
    error_message = "Passwords go to SSM through value_wo, versioned by var.secrets_version."
  }
  assert {
    condition     = aws_db_instance.this.password_wo_version == 1
    error_message = "The RDS password goes through password_wo, versioned by var.secrets_version."
  }
  assert {
    condition     = aws_db_instance.this.storage_encrypted == true
    error_message = "RDS storage is encrypted."
  }
}

run "destroy_leaves_nothing_behind" {
  command = plan

  assert {
    condition     = aws_db_instance.this.skip_final_snapshot == true && aws_db_instance.this.deletion_protection == false
    error_message = "destroy must not be blocked or leave a final snapshot."
  }
  assert {
    condition     = aws_db_instance.this.backup_retention_period == 0 && aws_db_instance.this.delete_automated_backups == true
    error_message = "No automated backups that outlive the database."
  }
  assert {
    condition     = length(coalesce(aws_db_instance.this.enabled_cloudwatch_logs_exports, [])) == 0
    error_message = "No log exports: their CloudWatch log groups survive a destroy."
  }
  assert {
    condition     = aws_instance.this.root_block_device[0].delete_on_termination == true
    error_message = "The root volume goes with the instance."
  }
}

run "smallest_sizes" {
  command = plan

  assert {
    condition     = aws_db_instance.this.instance_class == "db.t4g.micro" && aws_db_instance.this.multi_az == false
    error_message = "db.t4g.micro, single AZ."
  }
  assert {
    condition     = aws_db_instance.this.db_name == "authz_stack"
    error_message = "The stack's database (docker-compose.aws.yml) is authz_stack."
  }
}

run "the_ami_follows_the_instance_architecture" {
  command = plan

  variables {
    instance_type = "t3.large"
  }

  override_data {
    target = data.aws_ec2_instance_type.this
    values = { supported_architectures = ["i386", "x86_64"] }
  }

  assert {
    condition     = strcontains(data.aws_ssm_parameter.ubuntu_ami.name, "/amd64/")
    error_message = "An x86 instance type must get the amd64 Ubuntu AMI."
  }
}

run "the_subnet_choice_is_stable" {
  command = plan

  # The mocked lookup returns the IDs out of order; the lowest one wins.
  assert {
    condition     = local.ec2_subnet_id == "subnet-aaaa"
    error_message = "The instance's subnet must not depend on the API's ordering."
  }
}

run "git_ref_must_be_a_full_sha" {
  command = plan

  variables {
    git_ref = "main"
  }

  expect_failures = [var.git_ref]
}

run "the_instance_reads_only_its_own_parameters" {
  command = plan

  # AmazonSSMManagedInstanceCore allows ssm:GetParameter* on "*", so the
  # scoping relies on this explicit Deny (iam.tf).
  assert {
    condition = anytrue([
      for st in data.aws_iam_policy_document.read_own_parameters.statement :
      st.effect == "Deny" && contains(st.actions, "ssm:GetParameter") && contains(st.actions, "ssm:GetParametersByPath")
      && st.not_resources == toset(["arn:aws:ssm:us-east-1:123456789012:parameter/card-authz/*"])
    ])
    error_message = "Parameter reads outside /card-authz/* must be explicitly denied."
  }
}
