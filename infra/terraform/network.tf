# ---------------------------------------------------------------------------
# Network: the account's default VPC, no new VPC and no NAT gateway.
#
# Every AWS account has a default VPC in each region with one public subnet
# per availability zone. The instance gets a public IP for outbound traffic
# only (apt, GitHub, Docker Hub, SSM); its security group allows nothing in,
# and we reach it through SSM Session Manager instead of SSH. That saves the
# ~$32/month a NAT gateway would cost.
# ---------------------------------------------------------------------------

data "aws_vpc" "default" {
  default = true
}

# All default subnets in the default VPC (one per AZ). "default-for-az" skips
# any subnets someone added to the default VPC by hand.
data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

# Not every instance type is offered in every AZ (us-east-1e, for one, has no
# Graviton types). This lists the AZs that do offer var.instance_type...
data "aws_ec2_instance_type_offerings" "supported" {
  location_type = "availability-zone"

  filter {
    name   = "instance-type"
    values = [var.instance_type]
  }
}

# ...and this narrows the default subnets to those AZs.
data "aws_subnets" "ec2_candidates" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
  filter {
    name   = "availability-zone"
    values = data.aws_ec2_instance_type_offerings.supported.locations
  }
}

locals {
  # sort() so the choice is stable between runs: the API returns IDs in no
  # guaranteed order, and a different pick would replace the instance.
  # null if the list is empty; the precondition below turns that into a
  # readable error instead of a confusing one from the AWS API.
  ec2_subnet_id = try(sort(data.aws_subnets.ec2_candidates.ids)[0], null)
}

# The chosen subnet, read back for its AZ (RDS is put in the same AZ).
data "aws_subnet" "ec2" {
  id = local.ec2_subnet_id

  lifecycle {
    # Checked before the data source is read.
    precondition {
      condition     = local.ec2_subnet_id != null
      error_message = "No default subnet is in an availability zone that offers ${var.instance_type}."
    }
  }
}

# --- Security groups --------------------------------------------------------
# Rules are separate aws_vpc_security_group_*_rule resources rather than inline
# ingress/egress blocks: each rule is its own resource with its own ID, so
# adding or removing one doesn't rewrite the others, and AWS's newer rule API
# supports descriptions and tags per rule.

resource "aws_security_group" "ec2" {
  name        = "${var.name}-ec2"
  description = "Compose host: no inbound at all (access is via SSM), all outbound"
  vpc_id      = data.aws_vpc.default.id

  tags = { Name = "${var.name}-ec2" }
}

# Deliberately no aws_vpc_security_group_ingress_rule for this group.

# When Terraform creates a security group it removes AWS's built-in allow-all
# egress rule, so outbound traffic has to be allowed explicitly.
resource "aws_vpc_security_group_egress_rule" "ec2_all" {
  security_group_id = aws_security_group.ec2.id
  description       = "All outbound IPv4 (apt, GitHub, Docker Hub, SSM, RDS)"
  ip_protocol       = "-1" # all protocols and ports
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_security_group" "rds" {
  name        = "${var.name}-rds"
  description = "Postgres: inbound 5432 from the Compose host only"
  vpc_id      = data.aws_vpc.default.id

  tags = { Name = "${var.name}-rds" }
}

# Referencing the EC2 security group (instead of a CIDR) means "any network
# interface in that group", so it keeps working if the instance's IP changes.
resource "aws_vpc_security_group_ingress_rule" "rds_from_ec2" {
  security_group_id            = aws_security_group.rds.id
  description                  = "Postgres from the Compose host"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.ec2.id
}

# No egress rule on the RDS group: security groups are stateful, so replies to
# allowed inbound connections go out anyway, and RDS never starts connections.

# RDS needs a subnet group spanning at least two AZs, even for a single-AZ
# instance (it's where a Multi-AZ standby or a restored copy could go).
resource "aws_db_subnet_group" "this" {
  name        = "${var.name}-db"
  description = "Default VPC subnets for ${var.name} Postgres"
  subnet_ids  = data.aws_subnets.default.ids

  tags = { Name = "${var.name}-db" }
}
