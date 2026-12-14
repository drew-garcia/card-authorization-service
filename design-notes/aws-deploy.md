# Deploying to AWS with Terraform

The Compose stack on one EC2 instance, Postgres on RDS, secrets in SSM
Parameter Store. It's a demo deployment: it goes up, runs a short
simulation, gets a dashboard screenshot, and comes down again the same day.
Code: `infra/terraform/`, `docker-compose.aws.yml`, `docker/aws/stack.env`,
`scripts/aws_demo.sh`.

**Status:** the code, offline tests and runbook are done. The real deploy
(apply, simulate, screenshot, destroy) hasn't run yet and is the follow-up.
"Results" below is filled in when it does.

## What gets created

```
              your machine
                   │  aws ssm start-session (shell, Run Command, port 3000)
                   ▼  no inbound ports, no SSH key
 ┌──────────────── default VPC ────────────────────────────────┐
 │  EC2 t4g.large (Ubuntu 24.04, arm64)        RDS db.t4g.micro │
 │  ┌───────────────────────────────┐          Postgres 17      │
 │  │ docker compose (no postgres)  │  5432    authz_stack      │
 │  │ api ×2 workers, delivery ×2,  │ ───────► private, TLS     │
 │  │ hold-expiry, receiver, redis, │ verify-  encrypted        │
 │  │ jaeger, prometheus, grafana,  │ full                      │
 │  │ alertmanager                  │                           │
 │  └───────────────────────────────┘                           │
 │      │ reads /card-authz/* at boot                           │
 └──────┼───────────────────────────────────────────────────────┘
        ▼
   SSM Parameter Store: postgres_password, grafana_admin_password (SecureString),
                        rds_endpoint (String)
```

| file | resources |
|---|---|
| `network.tf` | default VPC lookups, 2 security groups (EC2: no ingress; RDS: 5432 from the EC2 group only), DB subnet group |
| `ec2.tf` | the instance (IMDSv2, hop limit 1, 30 GB encrypted gp3, bootstrap from `user_data.sh.tftpl`) |
| `iam.tf` | instance role and profile: SSM agent policy, read `/card-authz/*`, explicit deny on every other parameter |
| `rds.tf` | Postgres 17, db.t4g.micro, 20 GB gp3, single AZ, no backups, no final snapshot |
| `ssm.tf` | ephemeral passwords → RDS and SSM through write-only arguments |

## The spec, and the delegated first draft

The first draft came from a coding agent working from a short spec (the
plan's "Step 1"): default VPC and no NAT, an Ubuntu AMI matched to the
instance's architecture, IMDSv2 with hop limit 1, the RDS settings above,
and passwords sent through write-only arguments only. The draft is commit
`08a0380`, as written. The review is the next commit. I read every resource:

| finding | severity | change |
|---|---|---|
| `AmazonSSMManagedInstanceCore` allows `ssm:GetParameter(s)` on `*`, so the draft's "read only `/card-authz/*`" policy scoped nothing: the instance could read every parameter in the account | real | an explicit `Deny` on parameter reads outside `/card-authz/*` (a Deny beats any Allow), plus a test |
| If RDS were ever replaced without a `secrets_version` bump, the new database would get that run's fresh password while the SSM parameter kept the old one | latent | `replace_triggered_by = [aws_db_instance.this.id]` on the parameter |
| The bootstrap downloaded the AWS CLI zip without checking its signature | hardening | the AWS CLI snap (snapd verifies it) |
| A failed bootstrap left no trace, so the deploy script would wait 25 minutes for nothing | usability | `set -E` plus an `ERR` trap that writes `/var/lib/card-authz-bootstrap.failed` with the line number |
| Docker's default log driver never rotates | hardening | `daemon.json` caps each container at 3 × 10 MB |
| `ignore_changes = [ami]` hid a pending instance replacement from the plan | taste | removed, so the plan shows a replacement when there is one |
| `.env` repeated settings that belong in the repository | design | `.env` = committed `docker/aws/stack.env` + the 3 SSM values |
| The root volume might not carry `default_tags` | verification | tagged explicitly, so `verify-destroyed` can find a leftover |

The draft got right: write-only secrets, the alphanumeric password, the
subnet chosen from AZs that offer the type (sorted, so the choice is
stable), `depends_on` so the instance boots after its parameters exist, and
RDS in the instance's AZ.

## Decisions

- **Default VPC, public IP, no NAT gateway.** A NAT gateway costs about
  $33/month on its own, more than everything else here put together. The
  instance's public IP is for outbound traffic only (apt, GitHub, Docker
  Hub, SSM): its security group has no ingress rule at all. An account
  without a default VPC fails at plan with "no matching VPC found".
- **SSM instead of SSH.** No key pair and no port 22. Shells, commands
  (`aws ssm send-command`) and the Grafana tunnel all go through the SSM
  agent, which only connects outbound.
- **IMDSv2, hop limit 1.** A container on Docker's bridge network is 2 hops
  from the metadata service, so it can't get a token and can't read the
  instance role's credentials. Nothing in the stack needs them, and an SSRF
  in the API couldn't reach them either.
- **Secrets never in state.** `ephemeral "random_password"` produces a value
  that Terraform never writes to state or plan files. It reaches AWS only
  through `password_wo` and `value_wo`, which are sent only when
  `secrets_version` changes. `scripts/aws_demo.sh check-state` checks it on
  the real state: it reads each password from SSM and greps the state for it.
- **Alphanumeric passwords.** `docker-compose.aws.yml` puts the password
  straight into `DATABASE_URL`, and alembic reads that URL through
  ConfigParser (`migration/env.py`), which treats `%` as interpolation. 32
  letters and digits is about 190 bits.
- **`sslmode=verify-full`.** RDS 17 requires TLS, and libpq's default
  (`prefer`) would satisfy that. But `prefer` accepts any certificate, so it
  can't tell RDS from something in the middle. verify-full checks the chain
  against AWS's CA bundle (downloaded at boot and mounted read-only) and the
  hostname.
- **Disposable database.** `backup_retention_period = 0`,
  `skip_final_snapshot`, no deletion protection, and no log exports (their
  CloudWatch log groups would outlive a destroy). Never reuse these for real
  data.
- **Graviton (t4g.large).** It's cheaper per vCPU, every wheel in `uv.lock`
  has an aarch64 build, and every image is multi-arch. The AMI's
  architecture comes from the instance type, so `instance_type=t3.large`
  just works. 8 GB, because the stack without Postgres peaked near 2.9 GB in
  the 100k run (Jaeger 1.5 GB of it) plus about 1 GB for a simulate run.
- **Local state.** One person and one short-lived deployment. A team would
  use an S3 backend with locking. The state holds account and resource IDs
  but no secrets, and it's gitignored either way.
- **Build on the instance.** `docker compose up --build` builds the images
  there. Pushing to ECR would make boots faster and the images identical
  everywhere, but it adds a registry and a push step for a one-off demo.

## Connection budget on db.t4g.micro

RDS sets `max_connections` from memory: about 80 for 1 GB, minus 3 that RDS
reserves for itself. Compose's `max_connections=200` isn't available. The
worst case, with every pool full:

| process | local stack | AWS (`stack.env`, override) |
|---|---|---|
| api: workers × (pool 10 + 2 for /metrics) | 4 × 12 = 48 | 2 × 12 = 24 |
| delivery: 2 × pool 10 (can't go below `DELIVERY_CONCURRENCY` 8) | 20 | 20 |
| hold-expiry (uses 2) | 10 | 3 |
| checker (SQLAlchemy default 5 + 10) | 15 | 15 |
| simulator, migrate | 2 | 2 |
| **total** | **95** | **64** |

`tests/unit/test_compose_aws_override.py` renders the merged configuration
and fails if this total goes over 70. Two workers also suits 2 vCPUs.

## Cost

us-east-1 on-demand, roughly:

| | $/hour |
|---|---|
| EC2 t4g.large | 0.067 |
| RDS db.t4g.micro | 0.016 |
| public IPv4 | 0.005 |
| EBS 30 + 20 GB gp3 | 0.006 |
| **total** | **≈ 0.09** |

A few hours of demo comes to about $1. The $20 budget alert is the backstop
for a forgotten `destroy`: at $0.09/hour, $20 is about 9 days. t4g
instances default to unlimited CPU credits, so a sustained burst above the
30% baseline costs a little extra; a 3-minute simulation doesn't register.

## Runbook

**One-time: the $20 budget (by hand).** Billing and Cost Management →
Budgets → Create budget → "Use a template" → *Monthly cost budget*, amount
$20, your email for alerts → Create (the template adds alerts on actual
and forecasted spend). `aws_demo.sh preflight`
refuses to continue unless a cost budget of at most $20 with at least one
alert exists. The budget is not in Terraform: it should outlive every
deploy and destroy.

**Tools:** terraform ≥ 1.11, AWS CLI v2, the Session Manager plugin, and
credentials for a sandbox account (`AWS_PROFILE=...`). The IAM user needs to
create EC2, RDS, IAM roles, security groups and SSM parameters, and to read
Budgets.

```bash
git push                              # the instance clones the pushed commit
scripts/aws_demo.sh preflight         # tools, account, budget, commit pushed, fmt, validate
scripts/aws_demo.sh plan              # READ every resource it prints
scripts/aws_demo.sh apply             # exactly the saved plan (RDS takes ~5-10 min)
scripts/aws_demo.sh check-state       # passwords in SSM, not in terraform.tfstate
scripts/aws_demo.sh wait              # SSM agent online, bootstrap done
scripts/aws_demo.sh up                # build and start the stack (first build ~5-10 min)
scripts/aws_demo.sh simulate          # 180 s at 10/s, then the checker (SIM_SECONDS, SIM_RATE)
scripts/aws_demo.sh screenshot        # -> docs/images/dashboard-aws.png
scripts/aws_demo.sh destroy           # asks you to type "destroy", then:
scripts/aws_demo.sh verify-destroyed  # asks AWS for every kind of resource; exit 1 if any is left
```

For a shell on the instance, use `terraform -chdir=infra/terraform output -raw shell_command`.
Inside it, run `cd /opt/card-authz && sudo docker compose ps`.

## What doesn't work on AWS

These scripts reach the Postgres container directly (`docker compose exec
postgres`, `restart postgres`, or a Toxiproxy in front of it), and there
isn't one:

- `chaos/restart_postgres.sh` and `chaos/pg_latency.sh`
- the Postgres parts of `chaos/kill_delivery_worker.sh` and `chaos/stop_redis.sh`
- `scripts/load_test.sh`, `ab_load_test.sh` and `long_run.sh` (pg_stat_statements and connection sampling)
- `scripts/redis_fault_bash.sh`

The `simulate`, `simulate-stand-in` and `loadtest` services only use
`DATABASE_URL` or the API, so they work. Failure tests against RDS would
use RDS's own tools (reboot with failover, or a Toxiproxy on the
instance), which is future work.

## Edge cases handled

- **A commit that isn't pushed:** preflight refuses. The instance would fail to check it out.
- **Applying a plan nobody read:** `apply` takes only the saved `tfplan`, and deletes it afterwards.
- **A missing secret on the instance:** `${POSTGRES_PASSWORD:?}` stops Compose
  instead of connecting with an empty password (tested).
- **`--reset` against the wrong database:** `simulate_and_check.sh --reset`
  used to TRUNCATE whatever `DATABASE_URL` named. With the database now
  remote, it runs the load test reset's name guard first (`*_stack`,
  `*_test`, `*_sim`), before migrating anything (tested).
- **Docker Hub's anonymous pull limit**, shared across an EC2 IP's previous
  users: `up` retries the pull 3 times.
- **No AZ offers the instance type:** a precondition says so, instead of a
  cryptic API error.
- **Rotating a password:** bump `secrets_version`. RDS and SSM change in
  the same apply, but the instance's `.env` was written at boot, so also
  `-replace=aws_instance.this` (or rerun the bootstrap's SSM step).

## Not done yet

- The real run: apply, simulate, screenshot, destroy, `verify-destroyed`.
- Remote state (S3 with locking) before anyone else applies.
- Images from ECR instead of building on the instance.
- RDS metrics (CloudWatch) on the Grafana dashboard. Postgres now has no
  exporter at all.
- Alertmanager routing off the instance (SNS or email). Today an alert on
  AWS is only visible through the tunnel.

## Results

To be filled in by the follow-up run: apply time, bootstrap and first-build
time, the simulation's checker result and decision latency on a t4g.large
next to the local box, the screenshot, and the `verify-destroyed` output.
