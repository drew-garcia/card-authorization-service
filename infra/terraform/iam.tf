# ---------------------------------------------------------------------------
# The instance's identity. EC2 can't hold an IAM role directly: it gets an
# instance profile, a wrapper around one role, and the instance reads the
# role's short-lived credentials from the metadata service (IMDSv2, ec2.tf).
# ---------------------------------------------------------------------------

# Trust policy: who may assume this role. Only the EC2 service, on behalf of
# instances this profile is attached to.
data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ec2" {
  name               = "${var.name}-ec2"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_instance_profile" "ec2" {
  name = "${var.name}-ec2"
  role = aws_iam_role.ec2.name
}

# AWS's managed policy for the SSM agent (preinstalled on Ubuntu AMIs): lets
# the instance register with Systems Manager so Session Manager shells, port
# forwarding and Run Command work without SSH or any inbound port.
resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.ec2.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

locals {
  own_parameters_arn = "arn:${data.aws_partition.current.partition}:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${var.name}/*"
}

# Read this deployment's own parameters (/<name>/*) and nothing else.
# SecureString parameters here are encrypted with the AWS-managed aws/ssm KMS
# key, whose key policy already lets any principal in the account decrypt
# through SSM, so no kms:Decrypt statement is needed. (A customer-managed key
# would need one.)
#
# Review fix: AmazonSSMManagedInstanceCore (above) itself allows
# ssm:GetParameter and ssm:GetParameters on "*", so the Allow alone scoped
# nothing: the instance could read every parameter in the account and
# region. An explicit Deny beats any Allow in IAM, so the second statement
# denies every parameter read outside /<name>/*. (A custom copy of the managed
# policy without those actions would work too, but would stop getting AWS's
# updates to it.)
data "aws_iam_policy_document" "read_own_parameters" {
  statement {
    sid       = "ReadOwnParameters"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = [local.own_parameters_arn]
  }

  statement {
    sid    = "DenyEveryOtherParameter"
    effect = "Deny"
    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
      "ssm:GetParameterHistory",
    ]
    not_resources = [local.own_parameters_arn]
  }
}

# An inline policy (aws_iam_role_policy) lives and dies with the role, which
# suits a policy that only makes sense for this one role.
resource "aws_iam_role_policy" "read_own_parameters" {
  name   = "read-own-ssm-parameters"
  role   = aws_iam_role.ec2.id
  policy = data.aws_iam_policy_document.read_own_parameters.json
}
