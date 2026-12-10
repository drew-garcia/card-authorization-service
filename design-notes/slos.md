# SLOs and alerts

**What:** two service level objectives, recording rules that measure them, burn-rate alerts on each, alerts for the failures the SLIs can't see (a stalled or stopped delivery worker, dead deliveries, the API's metrics going missing, a stalled hold expiry worker), and Alertmanager to route them. Built on the metrics in `design-notes/metrics.md`.

| SLO | objective | error budget |
|---|---|---|
| Decision latency | 99% of swipes answered in under 100 ms | 1% |
| Webhook delivery | 99.9% of events delivered within 60 s of being written | 0.1% |

**Where:**
- `docker/prometheus/rules/slo.yml`: recording rules, the SLIs as error ratios over 5m, 30m, 1h and 6h
- `docker/prometheus/rules/alerts.yml`: the alerts, each with a runbook section below
- `docker/prometheus/rules/tests/alerts.test.yml`: promtool unit tests; `scripts/test_alert_rules.sh` runs them (CI job `alert-rules`)
- `tests/unit/test_alert_rules.py`: the thresholds are real histogram bucket edges, and every alert has a severity and a runbook section that exists
- `docker/alertmanager/alertmanager.yml`, plus the `alertmanager` service in `docker-compose.yml`
- `src/authz/backlog_metrics.py`, `src/authz/api/metrics.py`: the API serves the webhook backlog and the overdue holds too (see "The key problem" below)
- `scripts/check_alerts.sh`: end to end. Stop the delivery workers, the alerts fire; start them, they resolve.
- After editing a rule file: `docker compose restart prometheus`. The rules are bind-mounted and read at startup, and the lifecycle reload endpoint is off, so `docker compose up` alone (nothing in the service's config changed) keeps the old rules.
- Dashboard: three stat panels at the bottom (both SLIs over the last hour, and the number of alerts firing)

```bash
scripts/test_alert_rules.sh             # configs + rule unit tests, seconds, Docker only
scripts/check_alerts.sh                 # the real stack: stop delivery -> alerts fire -> start -> resolve
open http://localhost:9090/alerts       # every rule, inactive / pending / firing
open http://localhost:9093              # what Alertmanager holds, inhibited ones included
```

## From the SRE book's SLO chapter

The ideas these choices come from (Google SRE book, chapter 4, "Service Level Objectives"):

- **SLI, SLO, SLA.** An *indicator* is a measured quantity: the share of requests faster than X. An *objective* is a target for it: 99%. An *agreement* is a contract with consequences when the objective is missed. This project has SLIs and SLOs, no SLA.
- **Measure what users feel.** For a card network the decision has to arrive fast. For the customer the webhook has to arrive soon after the swipe. So: one latency SLI on swipes and one freshness SLI on events. CPU or queue depth would be causes, not symptoms.
- **Percentiles, not averages.** "99% under 100 ms" is a statement about the tail. An average hides the slow 1% that turns into network timeouts.
- **Not 100%.** Every objective leaves an error budget: the 1% or 0.1% that may miss. 100% isn't achievable, and chasing it stops every change. The budget is what risky work (deploys, experiments) spends, and alerts measure how fast it is going.
- **Few SLOs, defined precisely.** Each SLI below names exactly which events count (valid) and which are bad, how they're aggregated and over what window. Vague SLIs get argued about during incidents.
- **Don't pick the target from today's performance.** Pick it from what the user needs, keep a safety margin, and tighten it later if needed.

## The SLIs, precisely

**Decision latency**
- valid = answers to `POST /authorizations` (`authz_decision_duration_seconds_count`) + swipes shed with a 503 (`authz_load_shed_total{tier="sheddable"}`)
- bad = answers slower than 100 ms + shed swipes
- measured: by the API around `authorize()`, summed over every uvicorn worker

**Webhook delivery**
- valid = deliveries the customer accepted with a 2xx (`authz_webhook_event_lag_seconds_count`)
- bad = those whose 2xx came more than 60 s after the event's `created_at`, retries and backoff included
- measured: by each delivery worker, summed over replicas

Both thresholds are bucket edges (`DECISION_DURATION_BUCKETS` has 0.1, `WEBHOOK_EVENT_LAG_BUCKETS` has 60), so the ratio counts exactly the events under the threshold instead of interpolating. Removing either bucket would quietly change the SLI, so `tests/unit/test_alert_rules.py` fails if one goes.

## The key problem: the alert must not depend on the thing that broke

Before this change, the backlog gauges (oldest waiting event, pending and dead counts) were served only by the delivery worker. Stop every worker and:
- the worker's `/metrics` goes with it, so the backlog series vanish
- the lag histogram records only successful deliveries, so it records nothing

An alert on those series doesn't fire when delivery stops. It goes *quiet*, which looks exactly like "fine".

So now the API's `/metrics` serves the same backlog gauges. They come from the same read-only query (`services/backlog.py`, 2 s statement timeout, series left out on a database error). Rules take `max()` across the API and any replicas. When the workers stop, the API keeps reporting `oldest waiting` climbing, and `WebhookDeliveryStalled` fires.

`DeliveryWorkersDown` adds a second, independent signal: `absent(up{job="delivery"} == 1)`. It fires even with no traffic, when nothing is late yet.

## Burn-rate alerting

The **burn rate** is how fast the budget is going: 1 means exactly the budget is spent over the SLO period, 10 means ten times as fast. Following the SRE workbook's multi-window, multi-burn-rate recipe:

| alert | long window | short window | burn rate | budget used before it fires (30-day period) | severity |
|---|---|---|---|---|---|
| …BudgetBurnFast | 1h | 5m | 14.4 | 2% in 1 h | page |
| …BudgetBurnSlow | 6h | 30m | 6 | 5% in 6 h | ticket |

- **Why two windows each.** The long window means there's enough evidence. The short one means it's still happening, so the alert clears minutes after a problem ends instead of an hour later.
- **Thresholds.** The threshold is burn rate × budget:
  - decision fast: 14.4 × 1% = 14.4% of swipes bad
  - delivery fast: 14.4 × 0.1% = 1.44% of deliveries late
- **Windows scaled to the stack.** Prometheus keeps 1 day of data here (`PROMETHEUS_RETENTION`), so the workbook's third tier (3 days at 1×) and any "budget left this month" panel are out of reach. The burn rates mean the same as against a 30-day period; the stack just can't remember that long. A real deployment would add long-term storage and the 3-day tier.

## Edge cases

| case | what happens | why |
|---|---|---|
| Every delivery worker stopped, traffic flowing | `DeliveryWorkersDown` fires after 1 m. `WebhookDeliveryStalled` fires once the oldest event is over 60 s, plus 1 m. Alertmanager inhibits the stall, because one cause gets one page. | the backlog now comes from the API, so it keeps climbing (see "The key problem") |
| Every worker stopped, no traffic | only `DeliveryWorkersDown` fires | nothing is late yet, but the next swipe will be |
| Workers come back after a stall | the late events are delivered with lag > 60 s and enter the histogram; the fast burn can fire briefly | they really missed the objective. The 5m window clears it soon after |
| One replica of two down | no page | delivery goes on. `up` per target is on Prometheus's targets page. With a replica count to compare against, a ticket alert would be the next step |
| Worker running but its sends fail (customer down) | events wait and retry with backoff, so `WebhookDeliveryStalled` fires | from the customer's side it is late either way. `authz_webhook_attempts_total{outcome="failed"}` on the dashboard tells "their endpoint" from "our worker" |
| An endpoint whose secret the customer no longer has | every delivery to it gets 401 and retries with backoff, so `WebhookDeliveryStalled` fires and stays firing until they go dead | found while building `scripts/check_alerts.sh`: endpoints left in `authz_stack` from earlier runs kept 40 deliveries pending. Correct: those events really aren't delivered. The script now starts from a reset database |
| A delivery that goes dead | `WebhookDeliveriesDead` fires at once (ticket) | dead events never get delivered, so the lag SLI never sees them; this alert is their only signal |
| Idle stack | error ratios are absent, not 0/0 = NaN; no burn alert; the dashboard shows "no traffic" | `/ (valid > 0)` in the rules. An SLO says nothing about zero events |
| Before the first shed | `authz_load_shed_total` has no series yet | `or vector(0)`, otherwise `decisions + <nothing>` would blank the whole ratio |
| Shed swipes | count as bad events | a swipe turned away hasn't been answered in 100 ms. Without this, the SLO would look healthy exactly while the API refuses traffic. Owner's decision, 2026-12-09 |
| Sheds that aren't swipes | `tier="sheddable"` also covers other non-critical routes (card and hold reads, webhook admin) | the counter has no route label. Swipes are almost all of that traffic. A `route` label would make it exact |
| Critical-tier sheds (advices, captures, reversals) | not in the decision SLO | they aren't swipe decisions; a promtool test checks they're left out |
| Retries of a `network_request_id` | each answer counts | as in metrics.md: the route can't tell a replay from a new decision |
| 409s and 500s | not in the decision SLI | not decisions. A 500 storm shows in the request logs and traces, and an availability SLO would be the next one to add |
| Latency seen by the network | larger than this SLI | this times `authorize()` only, not the network hop or waiting for a threadpool thread. The simulator measures the network's view |
| Worker restarts | counters reset to 0 | `rate()` handles resets |
| Clock skew between worker and database | the lag histogram clamps at 0; `oldest waiting` uses Postgres's clock | as in metrics.md |
| Le label format | `le=~"60(\\.0*)?"` | Prometheus 3 stores `le="60"`, older versions the client's `"60.0"`; the regex takes both and no other bucket (unit-tested) |
| API's metrics missing | `ApiScrapeDown` (page) | the decision SLI, the stall alert and the dead count all read the API. Without it they'd go quiet, and quiet is not fine |
| API scrape during pool exhaustion | the scrape answers at once, backlog included | the backlog read has its own pool (`db.get_metrics_engine`: 1 connection, 1 spare, 1 s `pool_timeout`), so it never waits behind swipes for a request connection. Before, it queued on the request pool and, past Prometheus's 4 s timeout, the whole scrape failed while the API was overloaded, which is when the decision SLO matters most. If the scrape pool itself is stuck, that one scrape leaves the backlog out after 1 s and serves the rest (`tests/integration/test_api_metrics.py`) |
| Hold expiry worker stopped or failing | `HoldExpiryStalled` (ticket) after 10 minutes of overdue holds | that worker exports no metrics, so the signal is the work it left undone: `authz_holds_overdue`, pending holds past `HOLD_EXPIRY_SECONDS`, read from the database by the API and the delivery workers (partial index `ix_holds_pending_created_at`, so a scrape stays cheap). A healthy worker clears them within one interval (60 s), so the gauge only blips; the promtool tests check that blips don't fire. It's a ticket because the window is days long: a stall costs a customer more time with money held, not a declined swipe now |
| Prometheus or Alertmanager down | nothing alerts | nothing watches the watcher in a single-machine stack. A real deployment adds an external dead man's switch (an always-firing alert that pages when it *stops* arriving) |
| Low traffic | one slow event out of 50 is 2%, over the delivery fast-burn line | burn rates are noisy on small numbers. At this stack's load it hasn't mattered. Under real low traffic, require a minimum event count per window |

## Runbooks

### DecisionLatencyBudgetBurn
Swipes are slow or being shed.
1. Dashboard "Decision latency" and "Decisions per second". Is it shed 503s (overload) or slow answers?
2. Slow answers: open a slow swipe in Jaeger (`authz.request_id`). Is the time in SQL (lock waits on a hot card, pool exhaustion) or Redis (circuit breaker panel)?
3. Shedding: is traffic above what `API_WORKERS × MAX_IN_FLIGHT_REQUESTS` can serve? Scale the API, or find what made requests slower (shedding follows latency).

### WebhookDeliveryBudgetBurn
Deliveries are arriving more than 60 s after their event.
1. "Webhook attempts per second": failures by status class. 5xx or `error` means the customer's endpoint is failing, and retries with backoff push events past 60 s.
2. All 2xx but late: the workers can't keep up. Check "oldest waiting" and pending. Scale `DELIVERY_REPLICAS` or `DELIVERY_CONCURRENCY`.
3. Right after a stall or a restart this is expected for a few minutes: the backlog is being delivered late.

### WebhookDeliveryStalled
An event has waited more than 60 s.
1. `DeliveryWorkersDown` firing too? Start the workers (`docker compose up -d delivery`). This alert is inhibited while that one fires.
2. Workers up: check their logs (`docker compose logs delivery | jq`) for send failures or database errors, and the attempts panel for the customer's status codes.
3. `authz_outbox_unpublished` growing and pending flat: events aren't being fanned out. Is a webhook endpoint registered?

### DeliveryWorkersDown
No delivery worker answers Prometheus.
1. `docker compose ps delivery`: stopped, restarting, or unhealthy (the heartbeat check)?
2. `docker compose logs delivery`: a crash at startup is usually the database or settings (`DELIVERY_CONCURRENCY` larger than the pool is refused).
3. Running but not scraped: check `METRICS_PORT` (9100) and http://localhost:9090/targets.

Nothing is lost while they're down: events wait in the outbox and go out when a worker starts.

### WebhookDeliveriesDead
Deliveries used up every attempt (`DELIVERY_MAX_ATTEMPTS`).
1. Find them: `SELECT event_id, endpoint_id, last_error FROM webhook_deliveries WHERE status = 'dead'`.
2. Fix the cause, usually the customer's endpoint, then `POST /events/{id}/replay`. The alert resolves when the dead count reaches 0.

### ApiScrapeDown
Prometheus can't scrape `api:8000/metrics`.
1. `docker compose ps api` and `curl -s localhost:8080/readyz`. If the API is down, swipes are failing: that's the incident.
2. API up but the scrape fails: http://localhost:9090/targets shows the error. The backlog read has its own small pool and gives up after 1 s, so a timeout points at the process itself: every threadpool thread busy, or the event loop starved for CPU (`docker stats`).
3. While this fires, the decision SLO, the stall alert and the dead count are blind.

### HoldExpiryStalled
Pending holds are past the expiry window (`HOLD_EXPIRY_SECONDS`, 7 days by default) and nothing is releasing them. Their cents are still subtracted from the cards' `available_cents`.
1. `docker compose ps hold-expiry`: is it running and healthy? Its heartbeat file drives the health check.
2. `docker compose logs --no-log-prefix hold-expiry | jq -c 'select(.level=="ERROR")'`: a failing run logs `hold expiry run failed` with the cause and retries every interval.
3. Running but behind: `authz_holds_overdue` falling means it is catching up (a batch at a time, `HOLD_EXPIRY_BATCH_SIZE`). Flat means it is stuck. `SELECT pid, state, wait_event, query FROM pg_stat_activity WHERE query ILIKE '%holds%'` shows whether its batch is waiting on locks.
4. The alert resolves once the count is back to 0. `authz_hold_oldest_overdue_seconds` on the dashboard shows how late the worst hold is.

### VelocityChecksSkipped
More than 5% of velocity checks were skipped for 5 minutes: Redis is down, paused, out of memory or slower than the 50 ms timeout. Swipes are still decided on the balance alone, and every approval is flagged `velocity_unchecked` (design-notes/redis-failure-policy.md), so no money is wrong, but there is no limit on how often or how much a stolen card can spend.
1. `docker compose ps redis` and `docker compose exec redis redis-cli ping`. `LOADING` means it is replaying its append-only file after a restart; that should take well under a second (bug 12 in design-notes/bugs.md).
2. `sum by (reason) (rate(authz_velocity_checks_total{result="skipped"}[5m]))`: `error` is refused or broken connections, `timeout` is a slow or paused Redis, `circuit_open` is the breaker skipping calls after either. `authz_circuit_breaker_state{circuit="redis"}` shows each API worker's breaker.
3. The review queue: `SELECT count(*) FROM authorizations WHERE review_reason = 'velocity_unchecked' AND created_at > now() - interval '1 hour'`.
4. Once Redis is back the breakers close within about 5 s, and the hold expiry worker adds the flagged approvals to the windows (`velocity backfill`), so the outage's swipes count against each card's limits again.

## Not done
- No real receiver: Alertmanager's `page` and `ticket` receivers are empty. Add a webhook, Slack or PagerDuty receiver, with its URL or key in a file (`url_file`), not in the config.
- No dead man's switch for Prometheus and Alertmanager themselves.
- No 30-day budget view or 3-day burn tier (1 day of retention).
- No availability SLO (5xx share) and no route label on the shed counter.
