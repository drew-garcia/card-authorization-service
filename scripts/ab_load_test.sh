#!/usr/bin/env bash
# Compare two configurations with interleaved k6 runs: A, B, A, B, ...
#
#   scripts/ab_load_test.sh --name pre-ping --rate 25 --pairs 4 \
#       --a "DB_POOL_PRE_PING=true" --b "DB_POOL_PRE_PING=false"
#
# Each arm is a run directory of its own, loadtest-runs/<name>-a and
# <name>-b, filled one step at a time by scripts/load_test.sh (which
# restarts the stack with that arm's variables before each step). Their
# results.md files end with the per-rate summary: passes, p99 per run, and
# API CPU per swipe.
#
# Why interleave: on a shared box the background load drifts over tens of
# minutes. Back-to-back blocks of runs (all of A, then all of B) confounded
# that drift with the change; alternating spreads it over both arms
# (design-notes/optimization-pass.md, "Method").
#
# --a / --b: space-separated VAR=value pairs, passed to load_test.sh's
# environment (anything docker-compose.yml reads). Other options:
# --hold (default 120), --ramp (20). Exit: 1 if any step failed to run.

set -euo pipefail
cd "$(dirname "$0")/.."

name="" rate=25 pairs=4 env_a="" env_b="" hold=120 ramp=20
usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
    case "$1" in
        --name) name="$2"; shift 2 ;;
        --rate) rate="$2"; shift 2 ;;
        --pairs) pairs="$2"; shift 2 ;;
        --a) env_a="$2"; shift 2 ;;
        --b) env_b="$2"; shift 2 ;;
        --hold) hold="$2"; shift 2 ;;
        --ramp) ramp="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done
if [[ -z "$name" || ! "$pairs" =~ ^[1-9][0-9]*$ ]]; then
    usage >&2
    exit 2
fi

status=0
for i in $(seq "$pairs"); do
    for arm in a b; do
        vars="$env_a"
        [[ $arm == b ]] && vars="$env_b"
        echo "== pair $i/$pairs, arm $arm: ${vars:-(defaults)}"
        # env takes the VAR=value words as given; $vars is split on spaces
        # on purpose.
        # shellcheck disable=SC2086
        env $vars scripts/load_test.sh --rate "$rate" --hold "$hold" --ramp "$ramp" \
            --name "$name-$arm" >"loadtest-runs/$name-$arm.log.$i" 2>&1 || status=1
        tail -1 "loadtest-runs/$name-$arm/results.md" 2>/dev/null || true
    done
done

for arm in a b; do
    echo
    echo "== arm $arm: $([[ $arm == a ]] && echo "${env_a:-(defaults)}" || echo "${env_b:-(defaults)}")"
    grep -A3 '^| rate | passed' "loadtest-runs/$name-$arm/results.md" || true
done
exit "$status"
