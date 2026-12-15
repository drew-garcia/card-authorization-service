output "instance_id" {
  description = "EC2 instance ID (the --target for aws ssm start-session / send-command)."
  value       = aws_instance.this.id
}

output "rds_endpoint" {
  description = "RDS Postgres hostname (private; reachable only from the instance)."
  value       = aws_db_instance.this.address
}

output "region" {
  description = "Region everything was deployed to."
  value       = var.region
}

# Forwards localhost:13000 on your machine to port 3000 on the instance through
# Session Manager (no open ports). Needs the AWS CLI and its Session Manager
# plugin installed locally. Then open http://localhost:13000.
output "grafana_tunnel_command" {
  description = "Run locally to reach Grafana at http://localhost:13000 (not 3000: the local stack uses it)."
  value       = "aws ssm start-session --target ${aws_instance.this.id} --region ${var.region} --document-name AWS-StartPortForwardingSession --parameters '{\"portNumber\":[\"3000\"],\"localPortNumber\":[\"13000\"]}'"
}

output "git_ref" {
  description = "The commit the instance checked out."
  value       = var.git_ref
}

output "shell_command" {
  description = "Run locally for a root shell on the instance (Session Manager, no SSH)."
  value       = "aws ssm start-session --target ${aws_instance.this.id} --region ${var.region}"
}
