# Service level objectives and alerts

**What:** two SLOs, measured from the existing metrics with Prometheus recording rules, and alerts that page when an SLO is at risk or when an outage produces no events for the SLOs to measure. Based on the Google SRE book, chapter 4 ("Service Level Objectives"), and the SRE workbook's "Alerting on SLOs" (multiwindow, multi-burn-rate alerts).

**Where:**
- `docker/prometheus/rules/slo.yml`: the SLIs as recording rules (error ratio per window)
- `docker/prometheus/rules/alerts.yml`: every alert, with severity, summary and runbook link
- `docker/prometheus/rules/tests/alerts.test.yml`: `promtool test rules` cases; `tests/unit/test_alert_rules.py` runs them in pytest
- `src/authz/api/metrics.py`: the API's `/metrics` now also serves the webhook backlog from the database
- `src/authz/metrics.py`: `authz_decisions_shed_total` (shed swipes), and the backlog metric families shared by the API and the workers
- `src/authz/db.py`: `get_metrics_engine()`, a one-connection engine for that backlog read
- `scripts/alert_drill.sh`: stops the delivery workers and checks that the alerts fire and resolve (run in CI's `compose` job)
- the dashboard's top row: the SLIs, error budget left, burn rates, firing alerts

```bash
docker compose run --rm --build simulate   # stack up, webhook endpoint registered
open http://localhost:9090/alerts          # every rule, inactive
scripts/alert_drill.sh                     # stop delivery: both alerts fire within ~2.5 min, then resolve
```

## The SLOs

| SLO | SLI: good events / valid events | target | error budget |
|---|---|---|---|
| Decision latency | swipes decided in under 100 ms / swipes answered (decided **or shed**) | 99% | 1% |
| Webhook delivery | deliveries made within 60 s of the event being written / deliveries made **or marked dead** | 99.9% | 0.1% |

Measured where the metrics already were (`design-notes/metrics.md`):

- **Latency** from `authz_decision_duration_seconds`: the `le="0.1"` bucket is the good count, `_count` the total. 100 ms is an existing bucket boundary, so the count is exact, not interpolated (a test checks the bucket stays). Shed swipes come from the new `authz_decisions_shed_total`.
- **Delivery** from `authz_webhook_event_lag_seconds` (event `created_at` → the endpoint's 2xx, retries included), with the `le="60.0"` bucket as the good count, plus `authz_webhook_dead_total` as bad events. A delivery is one (event, endpoint) pair: with two endpoints, an event counts twice, once for each customer who should receive it.

Why these choices:

| choice | why |
|---|---|
| A shed swipe (503) is a bad event | From the network's side a 503 is a failed decision: it stands in for the swipe (approves up to $50 blind). Without this, a flood that sheds half the swipes would look like a healthy latency SLO, because only the swipes that got through are timed. Owner's decision, 2026-12-09 |
| A dead delivery is a bad event | It will never arrive without a replay. Leaving it out would reward giving up |
| Retries of a `network_request_id` count | They're counted as answers already (`metrics.md`). A replayed answer is fast, so a retry storm slightly *improves* the latency SLI. Acceptable: the network sees each answer |
| 409s and 500s are not counted | They aren't decisions, so they aren't timed (`metrics.md`). A burst of 500s is invisible to this SLO. An availability SLO (non-5xx / all) would be the next one to add |
| Latency is `authorize()` time, not end to end | Time queued for a threadpool thread before the route runs isn't included. Under overload that queue is real; the simulator's own timing is the end-to-end view |
| A slow customer endpoint burns the delivery budget | The SLO is about what the customer experiences. A customer whose endpoint is down for 2 minutes makes their events late, and the alert says so. If one bad customer keeps paging, the fix is per-endpoint SLIs (an `endpoint` label is unbounded, so it would need a different design) or excluding endpoints that answer 5xx, not a quieter alert |
| The period is the data we have | Prometheus keeps a day here (`PROMETHEUS_RETENTION`), so the dashboard's budget is over 24 h. A real SLO period is 28–30 days; the burn rates below are defined against a 30-day budget, as in the workbook, and work the same whatever the period |
| No Alertmanager | Nothing to route pages to on a dev stack. Prometheus evaluates the rules and shows them firing at `/alerts`; the dashboard lists firing alerts. Adding Alertmanager later needs only an `alerting:` block in `prometheus.yml`. Owner's decision, 2026-12-09 |

## The alerts

A **burn rate** is how fast the error budget is being spent: at 1 it lasts exactly the SLO period, at 14.4 a 30-day budget's 2% goes in an hour. Each SLO alert needs a long window *and* a short one to be over the threshold: the long one shows it has been bad for a while, and the short one (1/12 of it) lets the alert resolve within minutes of the fix. That's the workbook's recommended setup:

| alert | fires when | for | severity |
|---|---|---|---|
| `DecisionLatencySLOFastBurn` | latency error ratio over 1 h and 5 m both > 14.4 × 1% | 1m | page |
| `DecisionLatencySLOSlowBurn` | over 6 h and 30 m both > 6 × 1% | 5m | page |
| `WebhookDeliverySLOFastBurn` | delivery error ratio over 1 h and 5 m both > 14.4 × 0.1% | 1m | page |
| `WebhookDeliverySLOSlowBurn` | over 6 h and 30 m both > 6 × 0.1% | 5m | page |
| `WebhookDeliveryStalled` | the oldest undelivered event is older than 60 s | 1m | page |
| `DeliveryWorkersDown` | no delivery worker target is up | 1m | page |
| `WebhookDeliveriesDied` | a delivery went dead in the last 10 minutes | – | page |
| `WebhookDeadDeliveriesPresent` | dead deliveries exist (from the database) | 5m | ticket |
| `ApiDown` | the API target isn't up | 1m | page |
| `BacklogMetricsMissing` | no target reports the webhook backlog | 2m | ticket |

The workbook's third tier (burn 1 over 3 days, a ticket) is left out: Prometheus here keeps one day.

## Edge cases

These shaped the design. Each one is covered by a promtool case or a pytest test.

| case | what would go wrong | what happens |
|---|---|---|
| **Delivery workers stopped** (the "done when") | Nothing is delivered, so the lag histogram observes nothing: the delivery SLI is 0/0, not high, and the burn-rate alerts stay silent | `WebhookDeliveryStalled` fires on the *waiting* events: `authz_webhook_oldest_waiting_age_seconds > 60`. Burn rates only see events that finished; outages need an alert on events that haven't |
| …and the backlog gauge came only from the workers | Their `/metrics` disappears with them, so the gauge, and every alert on it, would vanish at exactly the moment it should fire | The API's `/metrics` serves the backlog too (read from Postgres, as the workers do). Rules take `max()` across targets, since they all report the same number. `BacklogMetricsMissing` fires if no target reports it at all |
| …and stopped replicas leave no `up == 0` | Delivery targets come from Docker DNS (`dns_sd_configs`); a stopped replica's address disappears, and its target with it. `up{job="delivery"} == 0` never matches | `DeliveryWorkersDown` is `absent(up{job="delivery"} == 1)`: "is any worker up?" rather than "is one down?". One replica of two down is not an outage, and doesn't fire (tested) |
| API overloaded, pool exhausted | The backlog read on the API's `/metrics` would queue behind swipes for a database connection (30 s by default). The scrape times out, Prometheus marks the API down, all API metrics vanish and `ApiDown` fires: the wrong alert at the worst time | The read uses its own one-connection engine (`get_metrics_engine()`): it waits at most 1 s for its connection and 2 s to connect, with the read's own 2 s statement timeout. On any failure the backlog is left out of that scrape and the rest is served. One extra connection per API worker (Postgres `max_connections` is 200) |
| Every swipe shed | Nothing is decided, so the duration histogram has no series. `sum()` of nothing is nothing, and `nothing + shed` is nothing too: the ratio would vanish | Each term is `... or vector(0)`, so the ratio is 1.0 and the fast burn fires (tested) |
| A process that never shed | A labelled counter has no series until its first increment | `authz_decisions_shed_total` has no labels, so it exists at 0 from the start |
| The first swipes after a restart | A labelled series appears on its first increment, already holding a count. rate() has no earlier sample to compare it with, so the swipes before the first scrape would be missing from the SLI (seen live: 20 swipes, ratio NaN) | Both `decision` series of the latency histogram are created at 0 when the process starts (`authz/metrics.py`; tested) |
| No traffic | 0 / 0 | NaN, which is never above a threshold: no traffic burns no budget (tested) |
| API down | No swipes are decided or timed, so the latency SLO has no events | `ApiDown`. The API is a static target, so `up == 0` exists; `absent(... == 1)` also covers it being missing |
| No webhook endpoint registered | Events wait in the outbox | `WebhookDeliveryStalled` fires after 2 minutes of traffic. That's correct: nothing is being delivered. Register an endpoint |
| A dead delivery | Counted on the worker that marked it, and only while that worker is up | Two alerts: `WebhookDeliveriesDied` (page) on the counter's increase, for anything newly dead; `WebhookDeadDeliveriesPresent` (ticket) on the database count, which survives worker restarts and clears on replay |
| `le` label values | Prometheus 3 stores histogram `le` values as floats: `60` is `"60.0"` | The rules match `le="0.1"` and `le="60.0"`, checked live against the stack |
| A low-traffic stack | One slow swipe out of ten in five minutes is a 10% error ratio | The long window's `and` and the `for:` dampen it, but a nearly idle dev stack can still page on a handful of slow swipes. The workbook's fix for low traffic is synthetic traffic or a minimum event count; not added yet |

## Error budget policy

Short, since this is a portfolio project, but it says what the numbers are for:

- **Budget left (dashboard):** work as normal. Releases, experiments and load tests can spend it.
- **Budget spent over the period:** reliability work comes first. No feature changes to the decision path until the SLI has recovered.
- **A page:** follow the runbook below, and write down the cause in `design-notes/bugs.md` if it was a bug.

## Runbooks

### DecisionLatencySLOFastBurn / DecisionLatencySLOSlowBurn

Too many swipes slower than 100 ms, or shed.

1. Dashboard: is it **latency** (the p99 line is up) or **shedding** (`shed (503)` in decisions per second)?
2. Shedding: the API is at its in-flight cap (`design-notes/load-shedding.md`). Look for a traffic spike, or for something slow holding the slots.
3. Slow: open a slow swipe in Jaeger (`authz.request_id`) and see where the time goes. The usual causes are hot-card row locks, the database pool (`DB_POOL_SIZE`), and Redis (a velocity check that waits up to the 50 ms timeout; check the circuit breaker panel).
4. Fast burn: act now. Slow burn: the same causes at a lower rate, so it can wait for working hours if the fast burn is quiet.

### WebhookDeliverySLOFastBurn / WebhookDeliverySLOSlowBurn

Too many webhook deliveries arriving more than 60 s late, or going dead.

1. Dashboard, **webhook attempts**: failures by status class. 5xx or `error` means the customer endpoint is failing, and retries with backoff make events late. 2xx with high lag means we're slow.
2. Customer failing: check their endpoint (`GET /webhook-endpoints/{id}`). Nothing to fix on our side, but the customer should know.
3. We're slow: is the backlog growing (pending, unpublished)? Check that every delivery worker is up (`DELIVERY_REPLICAS`), and look at the circuit breaker and Postgres.

### WebhookDeliveryStalled

An event has waited more than 60 s for delivery, and it's still waiting. This is the alert that fires when the delivery workers stop.

1. `DeliveryWorkersDown` firing too? Start them: `docker compose up -d --wait delivery`. Check why they stopped: `docker compose ps -a delivery`, then `docker compose logs delivery`.
2. Workers up: is `unpublished` growing on the dashboard (fan-out stuck), or `pending` (sends failing)? See the webhook attempts panel, and the worker logs for `delivery batch failed`.
3. No webhook endpoint registered: events wait in the outbox by design. Register one (`POST /webhook-endpoints`).
4. It resolves once the oldest waiting event is delivered.

### DeliveryWorkersDown

Prometheus scrapes no delivery worker. Events pile up in the outbox; `WebhookDeliveryStalled` follows a minute later if swipes keep coming.

1. `docker compose ps -a delivery`: did they exit, are they restarting, or are they unhealthy (heartbeat)?
2. `docker compose logs --tail 100 delivery` for the reason. Then `docker compose up -d --wait delivery`.
3. If the workers are running but not scraped, check `http://localhost:9090/targets` (metrics port 9100).

### WebhookDeliveriesDied / WebhookDeadDeliveriesPresent

Deliveries used all their attempts (`DELIVERY_MAX_ATTEMPTS`, default 8, about 4 minutes of backoff) and won't be retried.

1. Find them and their last error: `SELECT event_id, endpoint_id, attempts, last_error FROM webhook_deliveries WHERE status = 'dead'`, or `GET /events/{event_id}/deliveries`.
2. Fix the cause (usually the customer endpoint), then replay each event: `POST /events/{event_id}/replay`. `WebhookDeadDeliveriesPresent` clears when none is left dead.

### ApiDown

Prometheus can't scrape the API. The network can't reach it either, and stands in for every swipe.

1. `docker compose ps api`, then `docker compose logs --tail 100 api`. Is it running, and does `/readyz` pass (database)?
2. Running but the scrape fails: `curl -sv localhost:8080/metrics`. A scrape that takes longer than 4 s fails, so look at the backlog read (`could not read the webhook backlog` in the logs).

### BacklogMetricsMissing

No target is reporting the webhook backlog, so `WebhookDeliveryStalled` and `WebhookDeadDeliveriesPresent` can't fire. The watcher itself is blind.

1. Is the API up (`ApiDown`)? The backlog comes from it and from every delivery worker.
2. If it's up, the database read is failing: look for `could not read the webhook backlog for /metrics` in `docker compose logs api delivery`, and check Postgres.

## Not done

- An availability SLO (non-5xx answers / all answers): 500s are invisible to the latency SLO.
- Alertmanager and real notification routes.
- A minimum-traffic guard on the burn-rate alerts (see "A low-traffic stack" above).
- Per-endpoint delivery SLIs, so that one failing customer doesn't spend everyone's budget.
