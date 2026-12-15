# Spec: the whole stack in Docker Compose

Goal: from a fresh clone, one command starts everything, and a simulation
passes the invariant checker.

```bash
docker compose run --rm --build simulate   # builds, starts the stack, simulates, checks; exit 0 = pass
docker compose up -d --wait                # just the long-running stack
docker compose up -d postgres              # just the database, for native dev and pytest
```

## Services

| service | image | replicas | host port | health check | waits for |
|---|---|---|---|---|---|
| postgres | postgres:17 | 1 | 5433 | `pg_isready` | – |
| migrate (one-off) | runtime | – | – | exits 0 | postgres healthy |
| api | runtime | 1 container, `uvicorn --workers 4` | 8080 | `GET /readyz` (runs `SELECT 1`) | migrate done |
| delivery | runtime | 2 | – | heartbeat file under 15 s old | migrate done, receiver healthy |
| hold-expiry | runtime | 1 | – | heartbeat file | migrate done |
| receiver (fake customer) | runtime | 1 | 9000 | `GET /stats` | – |
| jaeger | jaegertracing/jaeger:2.23.0 | 1 | 16686 (UI), 4318 (OTLP/HTTP) | collector `/status` on 13133 | – (nothing waits for it; `design-notes/tracing.md`) |
| prometheus | prom/prometheus:v3.16.0 | 1 | 9090 | `/-/ready` | – (nothing waits for it; `design-notes/metrics.md`) |
| grafana | grafana/grafana:13.3.3 | 1 | 3000 | `/api/health` | – (starts after prometheus) |
| alertmanager | prom/alertmanager:v0.30.0 | 1 | 9093 | `/-/ready` | – (nothing waits for it; `design-notes/slos.md`) |
| simulate (one-off, profile `sim`) | tools | – | – | – | api, delivery, hold-expiry, receiver healthy |
| toxiproxy (profile `sim`) | ghcr.io/shopify/toxiproxy:2.12.0 | 1 | – (8001 proxy, 8474 API, inside the network only) | `toxiproxy-cli list` | api healthy |
| simulate-stand-in (one-off, profile `sim`) | tools | – | – | – | as simulate, plus toxiproxy healthy |

- **Images.** One multi-stage `Dockerfile`:
  - `runtime` has the app without dev dependencies, runs as a non-root user, and uses an exec-form CMD so SIGTERM reaches the process.
  - `tools` adds the dev group (the simulator package), `git` (the checker reads git for rules 6 and 7) and `curl`.
- **Database.** The stack uses its own database, `authz_stack`, in the same Postgres. The simulation empties every table, so it must never touch the dev `authz` or the tests' `authz_test`. `migrate` creates `authz_stack` if it is missing, because initdb scripts only run when a volume is first created.
- **Configuration.**
  - The containers get `DATABASE_URL` from `environment:` in the compose file, not from `.env`. The host `.env` points at `localhost:5433`, and a fresh clone has none.
  - Every compose variable has a default, so `.env` is optional. `.env.example` lists them.
  - Likewise the services' `OTEL_EXPORTER_OTLP_ENDPOINT` comes from `STACK_OTLP_ENDPOINT` (default `http://jaeger:4318`), so a native-dev value in `.env` can't leak in.
- **Ports.** The API is on 8080, so 8000 stays free for `uv run fastapi dev`. Postgres stays on 5433.

## Connection budget

Each process has a pool of 10 connections (`DB_POOL_SIZE`):

| process | connections |
|---|---|
| api (4 workers × 10) | 40 |
| delivery (2 × 10) | 20 |
| hold-expiry | 10 |
| simulator and checker | a few |
| **total** | **about 75** |

The Postgres default `max_connections` is 100, which leaves no room for scaling. The stack runs Postgres with `max_connections=200`.

This table leaves out the 2 `/metrics` connections each API worker can hold, and the checker's pool. On AWS, RDS db.t4g.micro allows about 80 connections, so `docker-compose.aws.yml` runs 2 API workers and gives hold-expiry a pool of 3. The full count is in `design-notes/aws-deploy.md`, "Connection budget".

## The simulation (`simulate`)

`scripts/simulate_and_check.sh` in compose mode (`--api-url`, `--receiver-url`, `--repo`):

1. Migrate (a no-op), then empty every table (`--reset`), including `webhook_endpoints`.
2. Reset the receiver, register it with `POST /webhook-endpoints`, and give it the new secret.
3. Simulate against `http://api:8000`. The API stays up; the script doesn't start or stop it.
4. Checker pass 1, then wait until every outbox event is delivered. The receiver must report no bad signatures and one applied event per outbox event.
5. Expire every pending hold, then run checker pass 2 and the delivery wait again.

The run log and checker reports land in `./simulator-runs/compose/` on the host. The checker reads the repository from a read-only bind mount at `/repo`.

`simulate-stand-in` runs the same steps, but swipes go through Toxiproxy (`http://toxiproxy:8001`, proxy `api` in `docker/toxiproxy/proxies.json`) with a latency toxic the simulator adds and removes. Everything after `--` in `simulate_and_check.sh` is passed to the simulator. Output: `./simulator-runs/compose-stand-in/`. See `design-notes/stand-in-advices.md`.

## Edge cases

- **Re-runs** start clean: the reset drops old endpoints, and the receiver gets a fresh secret. A stale endpoint or secret would otherwise cause 401s and dead deliveries.
- **Receiver restart.** The receiver keeps its secret in memory, so a restart mid-run loses it. The delivery wait then fails loudly with bad signatures; it doesn't pass by accident.
- **Two simulations at once** on one stack are not supported. Both would reset the same database, and strict mode would fail.
- **Shutdown.** Delivery containers get `stop_grace_period: 30s`, so a worker can finish the batch in hand, as it promises on SIGTERM. Containers use `init: true`, so signals are forwarded and zombie processes are reaped.
- **Health checks** use Python's `urllib`, because the slim image has no curl.
- **Worker heartbeats.** A worker writes its heartbeat only while all of its threads are alive. If a thread dies, the container turns unhealthy. Plain Compose only *reports* `unhealthy`; `restart: unless-stopped` acts only when the process exits. Verified by freezing the hold-expiry process with SIGSTOP: it turned unhealthy after about 30 s and recovered on SIGCONT.
- **Rule 6** (applied migrations unchanged) needs a base commit. The CI job sets `SIM_MIGRATIONS_BASE`; locally the check is skipped, and the report says so.
