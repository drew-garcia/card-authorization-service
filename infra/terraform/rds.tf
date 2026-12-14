# ---------------------------------------------------------------------------
# Postgres on RDS, replacing the stack's postgres container. Sized and
# configured as a cheap, disposable demo database: no backups, no final
# snapshot, no deletion protection. Do not reuse these settings for real data.
# ---------------------------------------------------------------------------

resource "aws_db_instance" "this" {
  identifier = "${var.name}-db"

  engine = "postgres"
  # Major version only: AWS picks the newest 17.x and upgrades minors in the
  # maintenance window. Pinning "17.x" would show a diff after every such
  # upgrade (the actual version is in the engine_version_actual attribute).
  engine_version             = "17"
  auto_minor_version_upgrade = true

  instance_class         = var.db_instance_class
  allocated_storage      = 20 # GiB, the gp3 minimum for Postgres
  storage_type           = "gp3"
  storage_encrypted      = true # with the account's default aws/rds KMS key
  multi_az               = false
  publicly_accessible    = false # private address only; reachable from the EC2 security group
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.rds.id]
  # Same AZ as the instance: a cross-AZ hop adds ~0.5-1 ms per query (against
  # a 100 ms decision SLO with several queries each) and AWS bills cross-AZ
  # traffic. Multi-AZ would make this moot, but it's off to halve the cost.
  availability_zone = data.aws_subnet.ec2.availability_zone

  db_name  = "authz_stack" # the database the Compose stack uses
  username = "authz"

  # Write-only: Terraform sends the password to AWS but never stores it in the
  # state or plan. Because it isn't stored, Terraform can't tell when it
  # changes, so it only resends it when password_wo_version changes (see
  # var.secrets_version). The same ephemeral value goes to the SSM parameter
  # in ssm.tf during the same run, so the two always match.
  password_wo         = ephemeral.random_password.db.result
  password_wo_version = var.secrets_version

  # No parameter_group_name: the default parameter group for postgres17
  # already has pg_stat_statements in shared_preload_libraries, which the load
  # test script relies on. (rds.force_ssl is also on by default since PG 15,
  # hence the RDS CA bundle the bootstrap script downloads.)

  # Throwaway-database settings: cheapest, and `terraform destroy` is quick
  # and leaves nothing behind (no snapshots, no retained backups).
  backup_retention_period      = 0 # disables automated backups
  skip_final_snapshot          = true
  deletion_protection          = false
  delete_automated_backups     = true
  apply_immediately            = true # apply changes now, not in the next maintenance window
  performance_insights_enabled = false
  # No enabled_cloudwatch_logs_exports: Postgres logs stay in RDS (viewable in
  # the console) instead of costing CloudWatch ingestion.

  tags = { Name = "${var.name}-db" }
}
