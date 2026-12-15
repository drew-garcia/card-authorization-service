# Card authorization service

A portfolio project: a FastAPI service that approves or declines card swipes in real time and stays correct under concurrency, retries and failures. The owner is learning Python and backend engineering by building it, so briefly explain any non-obvious Python or design choice you make.

## Stack

- Python, managed with **uv** only (never pip, poetry or requirements.txt)
- FastAPI and Pydantic v2
- SQLModel on Postgres 17 (SQLAlchemy underneath), migrations with Alembic
- pytest, ruff, pyright
- Redis 7.4 (velocity limits: `src/authz/services/velocity.py`, `design-notes/velocity-limits.md`)
- Load shedding: a cap on requests in flight per API process, 503 past it (`src/authz/api/load_shedding.py`, `design-notes/load-shedding.md`)
- Tracing: OpenTelemetry (FastAPI, SQLAlchemy, httpx, Redis) to Jaeger; trace context is stored on each outbox event so webhooks join the swipe's trace (`src/authz/tracing.py`, `design-notes/tracing.md`)
- Metrics: prometheus-client (multiprocess mode in the API) scraped by Prometheus, shown on a Grafana dashboard provisioned from `docker/grafana/dashboards/authz.json` (`src/authz/metrics.py`, `design-notes/metrics.md`)
- SLOs and alerts: 99% of decisions under 100 ms, 99.9% of webhooks within 60 s; recording and alert rules in `docker/prometheus/rules/`, routed by Alertmanager (`design-notes/slos.md`)
- Load testing: k6 (in a Compose container, `grafana/k6`) on POST /authorizations, ramping-arrival-rate with p99 < 100 ms and errors < 0.1% thresholds; baseline in `design-notes/load-testing.md` (`loadtest/authorizations.js`, `scripts/load_test.sh`)
- AWS: Terraform (`infra/terraform/`, local state) for one EC2 instance running the Compose stack with `docker-compose.aws.yml` on top, RDS Postgres db.t4g.micro and secrets in SSM Parameter Store; no inbound ports, SSM only (`design-notes/aws-deploy.md`)

## Commands

- Sync dependencies: `uv sync`
- Add a dependency: `uv add <pkg>` (dev only: `uv add --dev <pkg>`)
- Run the API: `uv run fastapi dev` (entrypoint set in `pyproject.toml`)
- Tests: `uv run pytest`; coverage as CI measures it (fails under `fail_under`): `uv run pytest --cov --ignore=tests/concurrency`, then `uv run coverage html` for `htmlcov/`
- Lint and format: `uv run ruff check .` and `uv run ruff format .`
- Type check: `uv run pyright` (strict on the core modules listed under `[tool.pyright]` in `pyproject.toml`)
- Databases only (for native dev and pytest): `docker compose up -d postgres redis`, then `uv run alembic upgrade head`
- Whole stack in Docker: `docker compose up -d --wait`; simulate and check it end to end: `docker compose run --rm --build simulate` (empties the stack's own `authz_stack` database; `SIM_SECONDS`, `SIM_RATE`, `SIM_CARDS` set the run); for a 10-minute run, put `VELOCITY_MAX_AUTHORIZATIONS=1000 VELOCITY_DAILY_LIMIT_CENTS=100000000` on that same `run` command (it recreates the api with them), or most swipes stop at `velocity_exceeded` (`design-notes/velocity-limits.md`, "Sizing a simulation")
- Stand-in run (Toxiproxy adds 1.5 s to swipes, the network approves up to $50 and sends advices): `docker compose run --rm --build simulate-stand-in` (`SIM_LATENCY_MS`, `SIM_TOXIC_STREAM=upstream|downstream`; `design-notes/stand-in-advices.md`)
- Redis failure runs (stop, kill, pause, latency through a Toxiproxy in front of Redis; each a 60 s simulate-and-check plus fail-open assertions): `scripts/redis_fault_bash.sh all` (or name scenarios; `--list`), uses `docker-compose.faults.yml` and stops the stack's Redis, results in `simulator-runs/redis-faults/` (`design-notes/bugs.md`, "Failure bug bash")
- New migration: `uv run alembic revision --autogenerate -m "<what changed>"`
- Logs: JSON lines with a `request_id` (`src/authz/logging.py`); follow one swipe with `docker compose logs --no-log-prefix api delivery | jq -c 'select(.request_id=="<id>")'`
- Traces: Jaeger UI at http://localhost:16686 with the stack up (find a swipe by tag `authz.request_id=<id>`); native runs trace when `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`
- Metrics: Grafana dashboard at http://localhost:3000 and Prometheus at http://localhost:9090 with the stack up; raw: `curl localhost:8080/metrics`. Edit the dashboard JSON in the repository, not in the UI
- Alerts: http://localhost:9090/alerts and Alertmanager at http://localhost:9093; rule unit tests: `scripts/test_alert_rules.sh` (Docker only); end to end (stop delivery, alerts fire, start, they resolve): `scripts/check_alerts.sh`
- Load test: `scripts/load_test.sh` (step search over `--rates "10 15 20"`, `--hold`, `--name`; empties `authz_stack` each step, raises the velocity limits, samples CPU and DB connections), results in `loadtest-runs/<name>/results.md`; one step by hand: `RATE=20 docker compose run --rm loadtest`; `--repeat N` runs each rate N times, `--profile` adds a py-spy flame graph (`step-*/flame.svg`), and every step saves its top statements from pg_stat_statements (`step-*/pg_stat_statements.csv`)
- Compare two configurations: `scripts/ab_load_test.sh --name <x> --rate 25 --pairs 4 --a "VAR=1" --b "VAR=2"` (interleaved runs, because this box drifts; method and results in `design-notes/optimization-pass.md`)
- Delivery chaos (failure test 1): `chaos/kill_delivery_worker.sh` kills a delivery worker mid-request during a 60 s simulate-and-check, restarts it, and prints PASS only with zero events lost and zero effects duplicated; `all` adds `kill-all` and `pause` (`--list`; `SIM_SECONDS`, `DELAY_MS`, `DOWN_FOR`), results in `simulator-runs/chaos/` (`design-notes/bugs.md`, "Failure test 1")
- Postgres restart (failure test 2): `chaos/restart_postgres.sh` restarts Postgres 20 s into a 60 s simulate-and-check and records the recovery time (Postgres ready to the API serving; PASS needs at most `MAX_LAG` 5 s, no request failing after Postgres is ready, the checker, and no webhook lost); `all` adds `stop`, `kill`, `pause`, `restart-no-preping` and the `idle-restart` pre-ping A/B (`--list`; `SIM_SECONDS`, `SIM_RATE`, `DOWN_FOR`), results in `simulator-runs/chaos-postgres/` (`design-notes/bugs.md`, "Failure test 2")
- Stop Redis (failure test 3): `chaos/stop_redis.sh` stops Redis 20 s into a 60 s simulate-and-check for 15 s and judges the fail-open policy (nothing flagged before, every approval in the outage flagged, limits back within `RECOVERY_SECONDS` 10 s, no card over its limits afterwards with the outage counted, no 5xx or extra timeouts, workers healthy) plus the checker; `all` adds `kill`, `flap` and the `flush` control (Redis loses its windows: the checker must catch it) (`--list`; `SIM_RATE`, `DOWN_FOR`), results in `simulator-runs/chaos-redis/` (`design-notes/bugs.md`, "Failure test 3"). Keep the box otherwise idle while it runs: CPU-heavy work alongside (pyright, pytest) shows up as timeouts
- Postgres latency (failure test 4): `chaos/pg_latency.sh` adds 300 ms between the api and Postgres (Toxiproxy, `docker-compose.pg-faults.yml`) for 20 s of a 60 s simulate-and-check with stand-in on, and judges timeouts, fallback approvals, load shedding and recovery plus the checker; `all` adds `latency-300-up` and `locked-cards` (every card row locked 8 s: `lock_timeout` fires) (`--list`; `SIM_RATE`, `LATENCY_MS`, `FAULT_FOR`), results in `simulator-runs/chaos-pg-latency/` (`design-notes/bugs.md`, "Failure test 4")
- AWS demo: `scripts/aws_demo.sh preflight|plan|apply|check-state|wait|up|simulate|screenshot|destroy|verify-destroyed` (needs AWS credentials and a hand-made $20 budget; `apply` only applies the saved plan, so read `plan` first; always finish with `destroy`, which ends with `verify-destroyed`). Terraform checks offline: `cd infra/terraform && terraform fmt -check -recursive && terraform validate && terraform test`
- Invariant checker: `uv run authz-check-invariants` (add `--log <run.jsonl>` after a simulator run); simulate and check end to end: `scripts/simulate_and_check.sh --reset` on a throwaway database (`--seconds`, `--rate`, `--cards`)

## Layout

Some of these don't exist yet. Create a folder only when a task needs it.

- `src/authz/schemas.py`: request and response models
- `src/authz/models.py`: database tables
- `src/authz/api/`: routers. Thin: validate input, call a service, return the result. No SQL here.
- `src/authz/services/`: all business logic; each operation runs in one transaction
- `src/authz/workers/`: background workers (delivery, hold expiry)
- `tests/`: `unit/`, `integration/`, `concurrency/`
- `infra/terraform/`: the AWS deployment; `tests/` holds its mocked-provider `terraform test` files
- `design-notes/`: the owner's notes, including `agent-log.md`

## Hard rules

1. Money is always an integer number of cents (`int` in Python, `BIGINT` in Postgres). Never use float for amounts. Amount fields end in `_cents`.
2. Every change to a card's balance, a hold or the ledger happens inside one database transaction, together with its outbox event (once the outbox exists).
3. Never read a balance, check it in Python, then write it back. Balance changes use a row lock or a conditional `UPDATE ... WHERE available_cents >= :amount`.
4. Network IDs (`network_request_id`, `network_capture_id`, `network_reversal_id`, `advice_id`) are idempotency keys. A repeat with the same body returns the original response; a repeat with a different body returns 409.
5. Every ledger transaction's entries sum to zero.
6. Never edit a migration that has already been applied. Add a new one.
7. No secrets in code. Config comes from environment variables through the settings module; `.env` is gitignored.

## How we work together

- **The owner writes the correctness core.** Don't write or rewrite code that locks rows, changes balances, handles idempotency, or posts to the ledger unless explicitly asked. You may review it, point out bugs, and propose tests that could break it.
- **Everything else goes through tests.** For scaffolding, migrations, Docker Compose, the simulator, dashboards and Terraform: outline your plan before large changes, keep diffs small, and don't call a task done until tests, ruff and pyright pass (and the invariant checker, once it exists).
- Never weaken, skip or delete a failing test to make it pass. Don't remove `xfail` markers unless asked.
- If something is ambiguous, ask instead of guessing.
- End each task with a 2-3 line summary: what you changed, and anything you weren't sure about. The owner copies it into `design-notes/agent-log.md`.

## Code style

- Type hints on every function; pyright must pass.
- Services take a database session as an argument; routes never contain SQL.
- Tests that touch the database run against real Postgres. Don't mock the database.
- Every new behavior gets a test, including its failure case. Anything concurrency-sensitive gets a concurrency test.