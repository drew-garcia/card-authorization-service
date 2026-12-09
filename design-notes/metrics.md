# Metrics: Prometheus and a Grafana dashboard

**What:** `prometheus-client` metrics in the API and the delivery worker, Prometheus scraping them every 5 s, and a 6-panel Grafana dashboard provisioned from the repository. Logs say what happened to one swipe and traces show where its time went; metrics answer "how is the whole thing doing right now".

**Where:**
- `src/authz/metrics.py`: every metric object, `status_class()`, `registry()`, `mark_process_dead()`
- `src/authz/api/metrics.py`: `GET /metrics` on the API
- `src/authz/api/authorizations.py`, `api/load_shedding.py`, `services/circuit_breaker.py`, `workers/delivery.py`: where values are recorded
- `src/authz/services/backlog.py` + `src/authz/backlog_metrics.py`: backlog gauges read from Postgres on each scrape, served by both the API's `/metrics` and the delivery worker's metrics server (`src/authz/workers/metrics.py`, `METRICS_PORT`), so they outlive a stopped worker (`design-notes/slos.md`)
- migration `607da4e737a2`: partial index `ix_webhook_deliveries_dead`
- `docker/prometheus/prometheus.yml`, `docker/grafana/provisioning/`, `docker/grafana/dashboards/authz.json`
- `prometheus` and `grafana` in `docker-compose.yml`

```bash
docker compose up -d --wait                          # Prometheus and Grafana are part of the stack
SIM_SECONDS=120 docker compose run --rm --build simulate
open http://localhost:3000                           # the dashboard is Grafana's home page
open http://localhost:9090/targets                   # api + one target per delivery replica, all UP
curl -s localhost:8080/metrics | grep authz_         # the API's raw metrics
```

## The metrics

| metric | type | labels | recorded in |
|---|---|---|---|
| `authz_decisions_total` | counter | `decision`, `decline_reason` (`""` when approved) | the authorizations route, after `authorize()` returns |
| `authz_decision_duration_seconds` | histogram | `decision` | the same, around `authorize()` |
| `authz_load_shed_total` | counter | `tier` | `LoadShedMiddleware`, on each 503 |
| `authz_circuit_breaker_state` | gauge, one series per process | `circuit` (+ `pid` in multiprocess mode) | `CircuitBreaker`, on every transition and at construction |
| `authz_circuit_breaker_transitions_total` | counter | `circuit`, `state` (the state entered) | the same |
| `authz_webhook_attempts_total` | counter | `outcome` (delivered/failed), `status_class` (2xx…5xx, `error` = no response) | the delivery worker's sender |
| `authz_webhook_event_lag_seconds` | histogram | | the sender, on a 2xx: event `created_at` → now |
| `authz_webhook_dead_total` | counter | | the worker loop, from `BatchResult.dead` |
| `authz_webhook_deliveries` | gauge (from Postgres) | `status` (pending/dead) | on each scrape, by the API and the workers (`authz/backlog_metrics.py`) |
| `authz_outbox_unpublished` | gauge (from Postgres) | | the same |
| `authz_webhook_oldest_waiting_age_seconds` | gauge (from Postgres) | | the same |
| `authz_holds_overdue` | gauge (from Postgres) | | the same: pending holds older than `HOLD_EXPIRY_SECONDS`, which the hold expiry worker (no metrics of its own) should have released |
| `authz_hold_oldest_overdue_seconds` | gauge (from Postgres) | | the same: how far past the window the oldest pending hold is |

Labels are small closed sets only. No card id, endpoint id or URL: each distinct value is its own time series, and a URL can hold a token.

## The dashboard

`Card authorization`, 15 minutes, refreshing every 5 s:

1. **Decisions per second, by result**: approved, declined by reason, and `shed (503)`, stacked.
2. **Decision latency**: p50, p95, p99, with the network's 1 s timeout as a red line.
3. **Webhook event lag**: delivered p50/p95, plus the oldest waiting event's age.
4. **Webhook attempts per second**: by outcome and status class.
5. **Dead deliveries**: dead now, newly dead per minute, and pending for context.
6. **Circuit breaker state**: one row per API process: closed, half-open or open.

The JSON in the repository is the source of truth. Grafana loads it at startup (`allowUiUpdates: false`), so an edit made in the UI can't be saved over it. Change the JSON and restart Grafana, or export from the UI and commit the result.

## Choices and edge cases

| case | what happens | why |
|---|---|---|
| 4 uvicorn workers, one scrape target | `PROMETHEUS_MULTIPROC_DIR` (a tmpfs in the api container): each process writes its values to files there, and `/metrics` sums them with a `MultiProcessCollector` built per scrape | without it a scrape reaches one worker at random and shows about a quarter of the traffic, different every time. `tests/concurrency/test_metrics_multiprocess.py` checks that the sums are exact on every scrape |
| Stale files from an earlier run | a tmpfs is empty every time the container starts | prometheus_client requires a clean directory at startup; a bind mount or volume would mix in old totals |
| A worker stops cleanly | the lifespan calls `mark_process_dead`, which removes its breaker gauge; its counters stay in the totals | what it counted still happened, but a stopped process has no breaker state |
| A worker crashes (no lifespan shutdown) | its last breaker state lingers until the container restarts | a known prometheus_client limit; uvicorn starts a replacement, which reports its own row |
| Retries of a `network_request_id` | counted again in `authz_decisions_total` | the route can't tell a replay from a new decision without a change in `authorize()` (owner-core). So the panel shows answers per second, and a retry storm shows up as volume. Owner's decision, 2026-12-08 |
| 409 (same id, different body) and 500s | not decisions: not counted or timed | the request logs and traces cover them |
| What latency measures | `authorize()` only, from the route | it excludes time waiting for a threadpool thread and shed requests. The network's own clock, as the simulator measures it, is the end-to-end view |
| Overload | `/metrics` is exempt from load shedding, excluded from tracing and logged at DEBUG, like the health probes | a shed scrape would blank the dashboard exactly when it matters, and a trace per scrape is noise |
| Event lag during a stall | the histogram goes quiet (nothing is delivered, so nothing is observed), but `oldest waiting` keeps climbing | that's why lag is measured two ways |
| No endpoint registered | events wait in the outbox, so `oldest waiting` grows from the first swipe | it really is undelivered; register an endpoint |
| Lag and clock skew | `oldest waiting` is computed in SQL with Postgres's `now()`, the clock that wrote `created_at`. The histogram uses the worker's clock and clamps at 0 | in Compose they share the host clock; elsewhere the gauge is the trustworthy one |
| Dead deliveries | a counter (rate of new deaths) and a gauge from the database (dead right now) | the gauge survives worker restarts and drops when an event is replayed; the counter shows when it happened |
| Scrape cost | each count reads a partial index (pending, dead, unpublished), so it stays cheap however many delivered rows pile up. The dead index is new (`607da4e737a2`); a test checks that the count uses it | without it, every scrape by every replica would seq-scan `webhook_deliveries` |
| Database slow or down during a scrape | the backlog query runs with `SET LOCAL statement_timeout = 2s`; on any error it logs and leaves those series out | the worker's own counters are still served, and the panels show a gap rather than a stale number |
| 2 delivery replicas | Prometheus finds them with `dns_sd_configs` (Docker's DNS returns one address per replica); counters are summed; database gauges, which every replica reports identically, take `max()` | scaling `DELIVERY_REPLICAS` needs no config change |
| Breaker open → half-open | changes when the next swipe asks `allow()` after the reset time, not on a timer | that's how the breaker works; with no traffic the gauge stays open, and nothing is decided differently meanwhile |
| Ports | Prometheus 9090 and Grafana 3000 on 127.0.0.1, like every other published port; the delivery workers' 9100 isn't published | `/metrics` on the API's port is also reachable by anyone who can reach the API; fine on localhost, put it behind the network edge in a real deployment |
| Grafana login | anonymous Viewer; admin password from `GRAFANA_ADMIN_PASSWORD` (default `admin`, local only, like `POSTGRES_PASSWORD`) | hard rule 7: no credentials in code beyond the documented local defaults |

## Not done

- Alerting: done in `design-notes/slos.md` (two SLOs, burn-rate alerts, stall, workers down, dead deliveries; the API now serves the backlog gauges too). Not yet: an alert on a breaker open for more than a minute.
- The hold expiry worker exposes no metrics (holds expired per run would be the one worth having).
- Advices (stand-in decisions) aren't counted by outcome. `authz_advices_total{outcome}` would show how often the network stands in.
