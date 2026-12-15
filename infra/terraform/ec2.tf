# ---------------------------------------------------------------------------
# The Compose host: one Ubuntu 24.04 instance that runs docker-compose.yml
# (with docker-compose.aws.yml on top, which swaps the local Postgres for RDS).
# ---------------------------------------------------------------------------

# Reports the CPU architectures an instance type supports, e.g. ["arm64"] for
# t4g.large or ["i386", "x86_64"] for t3.large.
data "aws_ec2_instance_type" "this" {
  instance_type = var.instance_type
}

locals {
  # Canonical names its architectures the Debian way: arm64 and amd64.
  ami_arch = contains(data.aws_ec2_instance_type.this.supported_architectures, "arm64") ? "arm64" : "amd64"
}

# Canonical publishes the latest Ubuntu AMI ID per region and architecture as a
# public SSM parameter, so there's no AMI ID to look up or hard-code.
data "aws_ssm_parameter" "ubuntu_ami" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/${local.ami_arch}/hvm/ebs-gp3/ami-id"
}

resource "aws_instance" "this" {
  # `value` on this data source is marked sensitive (SSM parameters can hold
  # secrets), which would hide the AMI ID in every plan. An AMI ID isn't secret,
  # so we read insecure_value, the same value without the sensitive mark.
  ami                         = data.aws_ssm_parameter.ubuntu_ami.insecure_value
  instance_type               = var.instance_type
  subnet_id                   = data.aws_subnet.ec2.id # a default subnet in an AZ that offers the type (network.tf)
  vpc_security_group_ids      = [aws_security_group.ec2.id]
  iam_instance_profile        = aws_iam_instance_profile.ec2.name
  associate_public_ip_address = true # outbound internet without a NAT gateway; nothing can come in (see network.tf)
  # No key_name: there is no SSH key. Shell access is `aws ssm start-session`.

  metadata_options {
    http_endpoint = "enabled"
    # IMDSv2 only: credentials need a session token from a PUT request, which
    # blocks the classic SSRF trick of making a server GET the metadata URL.
    http_tokens = "required"
    # Each network hop decrements the token response's TTL. A process on the
    # host is 1 hop away; a container on Docker's bridge network is 2. With a
    # limit of 1, containers can't get a token, so they can't read the
    # instance role's credentials. Nothing in the stack needs them.
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true # with the account's default aws/ebs KMS key
    delete_on_termination = true
    # Explicit: default_tags don't reach the root volume in every provider
    # version, and verify-destroyed looks for leftover volumes by tag.
    tags = merge(local.common_tags, { Name = "${var.name}-root" })
  }

  # templatefile() renders user_data.sh.tftpl with these variables; cloud-init
  # runs the result as root on first boot. No secrets are passed here: the
  # script fetches them from SSM, so they never appear in user_data or state.
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    region   = var.region
    name     = var.name
    repo_url = var.repo_url
    git_ref  = var.git_ref
  })
  # user_data only runs on first boot, so changing it (e.g. a new git_ref)
  # replaces the instance rather than editing a script that would never rerun.
  user_data_replace_on_change = true

  # The bootstrap script reads these parameters at boot. Without depends_on the
  # instance could boot before RDS (5-10 minutes to create) and its endpoint
  # parameter exist, and the script would fail.
  depends_on = [
    aws_ssm_parameter.postgres_password,
    aws_ssm_parameter.grafana_admin_password,
    aws_ssm_parameter.rds_endpoint,
    aws_iam_role_policy.read_own_parameters,
    aws_iam_role_policy_attachment.ssm_core,
  ]

  # Review change: the draft ignored changes to `ami`, so a newer Canonical
  # image wouldn't replace the instance. Dropped: this is a short-lived demo
  # host, and a plan should say plainly that it would replace the instance
  # rather than hide it.

  tags = { Name = var.name }
}
