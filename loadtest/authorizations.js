// k6 load test: POST /authorizations at a rising, then steady, arrival rate.
//
// Run through Compose (k6 is a container, nothing to install):
//
//   scripts/load_test.sh                       # step search, the supported way
//   RATE=20 docker compose run --rm loadtest   # one step, by hand
//
// Spec, method and the baseline table: design-notes/load-testing.md.
//
// An open model: the ramping-arrival-rate executor starts RATE iterations a
// second whatever the latency, so a slow server gets more requests in flight,
// as it would from a card network. (A closed model, N VUs each waiting for
// its answer, slows down with the server and hides the problem: coordinated
// omission.)
//
// Every value below comes from an environment variable (__ENV), so the same
// script runs from another machine with BASE_URL pointing at the API.

import http from 'k6/http';
import exec from 'k6/execution';
import { Counter, Rate } from 'k6/metrics';

const BASE_URL = (__ENV.BASE_URL || 'http://api:8000').replace(/\/$/, '');
// Where the fake customer listens, as the API (not k6) sees it.
const RECEIVER_URL = (__ENV.RECEIVER_URL || 'http://receiver:9000').replace(/\/$/, '');
const RATE = int('RATE', 10); // swipes per second in the steady phase
const RAMP_S = int('RAMP_S', 20); // 0 -> RATE; warm-up, not judged
const HOLD_S = int('HOLD_S', 60); // RATE held; the thresholds judge this part
const CARDS = int('CARDS', 1000);
// Share of swipes (0-1) sent to one hot card, to see row-lock contention.
// 0, the default: every swipe picks a card uniformly, so locks never queue
// and the test measures the decision path itself.
const HOT_CARD_SHARE = float('HOT_CARD_SHARE', 0);
// 1: register the fake customer as a webhook endpoint in setup, so every
// approval's event is delivered, as in production. Without an endpoint the
// delivery workers have nothing to do and the API gets the CPU they'd use.
const WEBHOOKS = __ENV.WEBHOOKS !== '0';
// The card network gives up after about 1 s (design-notes/load-shedding.md).
// k6's default is 60 s, which would count a lost swipe as merely slow.
const TIMEOUT = __ENV.TIMEOUT || '1s';
// Written by handleSummary; scripts/load_test.sh reads it.
const SUMMARY_FILE = __ENV.SUMMARY_FILE || '/results/summary.json';

// $1,000,000 per card: at any rate this box can serve, no card runs out, so
// insufficient_funds never makes a swipe cheaper than an approval.
const INITIAL_BALANCE_CENTS = 100_000_000;
const MERCHANTS = [
  ['Corner Coffee', '5814'],
  ['Fresh Grocer', '5411'],
  ['City Fuel', '5541'],
  ['Book Nook', '5942'],
  ['Night Owl Diner', '5812'],
  ['Metro Transit', '4111'],
];

function int(name, fallback) {
  const v = __ENV[name];
  if (v === undefined || v === '') return fallback;
  const n = Number(v);
  if (!Number.isInteger(n) || n <= 0) throw new Error(`${name} must be a positive integer, got ${v}`);
  return n;
}

function float(name, fallback) {
  const v = __ENV[name];
  if (v === undefined || v === '') return fallback;
  const n = Number(v);
  if (!(n >= 0 && n <= 1)) throw new Error(`${name} must be between 0 and 1, got ${v}`);
  return n;
}

// Outcome counters, so a summary shows what the server actually did.
const approved = new Counter('authz_approved');
const declined = new Counter('authz_declined');
const shed = new Counter('authz_shed_503');
const timeouts = new Counter('authz_timeouts');
const conflicts = new Counter('authz_conflict_409');
const otherErrors = new Counter('authz_other_errors');
// A decline other than a plain "no" means the run is sized wrong: velocity
// limits too low, cards too poor or missing. Such declines are cheaper than
// approvals, so a run full of them could pass and prove nothing.
const unexpectedDeclines = new Rate('authz_unexpected_declines');

export const options = {
  scenarios: {
    swipes: {
      executor: 'ramping-arrival-rate',
      startRate: 0,
      timeUnit: '1s',
      stages: [
        { target: RATE, duration: `${RAMP_S}s` },
        { target: RATE, duration: `${HOLD_S}s` },
      ],
      // Each iteration lasts at most the 1 s timeout, so RATE VUs is enough
      // when the server keeps up; maxVUs leaves room for slow seconds. If
      // even that runs out, k6 drops iterations, and a threshold fails the
      // run: it didn't deliver the rate it claims to have tested.
      preAllocatedVUs: Math.ceil(RATE * 1.5) + 5,
      maxVUs: RATE * 4 + 20,
    },
  },
  // Thresholds judge the steady phase only: the ramp warms caches and pools.
  thresholds: {
    // The SLO: 99% of decisions under 100 ms (design-notes/slos.md). Every
    // steady request counts, a shed 503 or a timeout too.
    'http_req_duration{phase:steady}': ['p(99)<100'],
    // Errors under 0.1%: a 503, a 409, a 5xx or a timeout. A decline is a
    // 200 and counts as success (see setResponseCallback below).
    'http_req_failed{phase:steady}': ['rate<0.001'],
    // k6 couldn't start an iteration on time: the load wasn't delivered.
    dropped_iterations: ['count==0'],
    authz_unexpected_declines: ['rate<0.01'],
    // Not limits: listed so the summary includes these submetrics (k6 only
    // keeps tagged submetrics that a threshold names). Successful answers
    // only, for the latency table.
    'http_req_duration{phase:steady,expected_response:true}': ['max>=0'],
    'http_reqs{phase:steady}': ['count>=0'],
    'authz_approved{phase:steady}': ['count>=0'],
    'authz_declined{phase:steady}': ['count>=0'],
    'authz_shed_503{phase:steady}': ['count>=0'],
    'authz_timeouts{phase:steady}': ['count>=0'],
    'authz_conflict_409{phase:steady}': ['count>=0'],
    'authz_other_errors{phase:steady}': ['count>=0'],
  },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

// Only 200 is a success. k6's default also accepts 2xx/3xx, which is the same
// here, but stating it keeps a future 201 or 202 from passing by accident.
http.setResponseCallback(http.expectedStatuses(200));

const apiKey = __ENV.API_KEY_FILE ? open(__ENV.API_KEY_FILE).trim() : __ENV.API_KEY;
if (!apiKey) throw new Error('Set API_KEY or API_KEY_FILE');
const jsonHeaders = { 'Content-Type': 'application/json' };
const apiHeaders = { ...jsonHeaders, Authorization: `Bearer ${apiKey}` };

function postJson(url, body, phase, headers = jsonHeaders) {
  return http.post(url, JSON.stringify(body), {
    headers,
    redirects: 0,
    tags: { phase },
    timeout: '10s',
  });
}

// Setup calls run while the API is idle, but a burst can still be shed by
// its load shedder; a 503 is safe to send again (nothing was written).
function postUntilAdmitted(url, body) {
  for (let attempt = 1; attempt <= 25; attempt++) {
    const res = postJson(url, body, 'setup', apiHeaders);
    if (res.status !== 503) return res;
  }
  throw new Error(`${url}: still shed after 25 attempts`);
}

function registerReceiver() {
  // The order matters: /reset puts the receiver's secret back to its
  // default, and the new endpoint's secret only exists once it's created
  // (the same steps as src/authz/simulator/stack.py, register_receiver).
  const reset = postJson(`${RECEIVER_URL}/reset`, {}, 'setup');
  if (reset.status !== 204) throw new Error(`receiver reset: ${reset.status}`);
  const created = postUntilAdmitted(`${BASE_URL}/webhook-endpoints`, {
    url: `${RECEIVER_URL}/events`,
    max_in_flight: 8,
  });
  if (created.status !== 201) throw new Error(`webhook endpoint: ${created.status} ${created.body}`);
  const configured = postJson(`${RECEIVER_URL}/config`, { secret: created.json('secret') }, 'setup');
  if (configured.status !== 200) throw new Error(`receiver config: ${configured.status}`);
}

export function setup() {
  if (WEBHOOKS) registerReceiver();
  const cardIds = [];
  for (let i = 0; i < CARDS; i++) {
    const res = postUntilAdmitted(`${BASE_URL}/cards`, { initial_balance_cents: INITIAL_BALANCE_CENTS });
    if (res.status !== 201 && res.status !== 200) {
      throw new Error(`POST /cards: ${res.status} ${res.body}`);
    }
    cardIds.push(res.json('id'));
  }
  // A random prefix per run, so network IDs never repeat across runs: a
  // repeat would be answered from the idempotency path (cheaper) or be a 409.
  const runId = `${Date.now().toString(36)}${Math.floor(Math.random() * 1e9).toString(36)}`;
  // The steady phase's wall-clock window, for the CPU and connection
  // samples taken outside k6. The scenario starts right after setup returns.
  const startedAtMs = Date.now();
  return {
    cardIds,
    runId,
    rate: RATE,
    rampS: RAMP_S,
    holdS: HOLD_S,
    steadyFromMs: startedAtMs + RAMP_S * 1000,
    steadyToMs: startedAtMs + (RAMP_S + HOLD_S) * 1000,
    webhooks: WEBHOOKS,
    hotCardShare: HOT_CARD_SHARE,
  };
}

function pickCard(cardIds) {
  if (HOT_CARD_SHARE > 0 && Math.random() < HOT_CARD_SHARE) return cardIds[0];
  return cardIds[Math.floor(Math.random() * cardIds.length)];
}

export default function (data) {
  const elapsedMs = Date.now() - exec.scenario.startTime;
  const phase = elapsedMs < RAMP_S * 1000 ? 'ramp' : 'steady';
  const [merchant, mcc] = MERCHANTS[Math.floor(Math.random() * MERCHANTS.length)];
  const body = {
    // iterationInTest is unique across all VUs of this run; max 64 chars.
    network_request_id: `k6-${data.runId}-${exec.scenario.iterationInTest}`,
    card_id: pickCard(data.cardIds),
    // $1 to $80, whole cents.
    amount_cents: 100 + Math.floor(Math.random() * 7_900),
    currency: 'USD',
    merchant_name: merchant,
    merchant_category_code: mcc,
  };
  const res = http.post(`${BASE_URL}/authorizations`, JSON.stringify(body), {
    headers: apiHeaders,
    redirects: 0,
    tags: { phase, name: 'POST /authorizations' },
    timeout: TIMEOUT,
  });

  if (res.status === 200) {
    const decision = res.json('decision');
    if (decision === 'approved') {
      approved.add(1, { phase });
      unexpectedDeclines.add(false, { phase });
    } else {
      declined.add(1, { phase, reason: res.json('decline_reason') || '' });
      unexpectedDeclines.add(true, { phase });
    }
  } else if (res.status === 503) {
    shed.add(1, { phase });
  } else if (res.status === 409) {
    conflicts.add(1, { phase });
  } else if (res.status === 0 && res.error_code === 1050) {
    // 1050: request timeout (k6's error codes).
    timeouts.add(1, { phase });
  } else {
    otherErrors.add(1, { phase, status: String(res.status) });
  }
}

export function handleSummary(data) {
  const steady = data.metrics['http_req_duration{phase:steady}'];
  const failed = data.metrics['http_req_failed{phase:steady}'];
  const reqs = data.metrics['http_reqs{phase:steady}'];
  const ms = (v) => (v === undefined ? '-' : `${v.toFixed(1)} ms`);
  const breached = Object.entries(data.metrics)
    .filter(([, m]) => m.thresholds && Object.values(m.thresholds).some((t) => !t.ok))
    .map(([name]) => name);
  const lines = [
    '',
    `k6 POST /authorizations at ${RATE}/s (ramp ${RAMP_S} s, hold ${HOLD_S} s, ${CARDS} cards)`,
    `  steady requests: ${reqs ? reqs.values.count : 0}`,
    `  steady latency:  p50 ${ms(steady && steady.values.med)}  p95 ${ms(steady && steady.values['p(95)'])}  p99 ${ms(steady && steady.values['p(99)'])}`,
    `  steady errors:   ${failed ? (failed.values.rate * 100).toFixed(3) : '-'}%`,
    `  thresholds:      ${breached.length === 0 ? 'all passed' : `FAILED: ${breached.join(', ')}`}`,
    '',
  ];
  return {
    stdout: lines.join('\n'),
    [SUMMARY_FILE]: JSON.stringify(data, null, 2),
  };
}
