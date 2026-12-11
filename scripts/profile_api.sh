#!/bin/sh
# A py-spy flame graph of the API: the uvicorn supervisor and every worker.
# Runs in the `profile` Compose service, which shares the api container's
# process list (pid: "service:api"); scripts/load_test.sh --profile starts
# it during a step's steady phase.
#
#   PROFILE_SECONDS=60 PROFILE_NAME=<run>/<step>/flame docker compose run --rm profile
#
# Writes $PROFILE_OUT.svg. On-CPU samples only (py-spy's default without
# --idle), so the widths are where the CPU went, not where requests waited.
# py-spy pauses each worker for every sample (a few microseconds): without
# that (--nonblocking) about a third of the stacks came back torn.
set -eu

# The supervisor: the uvicorn process whose parent is the container's init.
master=""
for d in /proc/[0-9]*; do
    pid="${d#/proc/}"
    cmd="$(tr '\0' ' ' <"$d/cmdline" 2>/dev/null || true)"
    case "$cmd" in
        *uvicorn*authz.main:app*)
            ppid="$(awk '/^PPid:/ {print $2}' "$d/status")"
            if [ "$ppid" = "1" ]; then master="$pid"; fi ;;
    esac
done
if [ -z "$master" ]; then
    echo "no uvicorn supervisor found; is this sharing the api's pid namespace?" >&2
    exit 1
fi

mkdir -p "$(dirname "$PROFILE_OUT")"
/app/.venv/bin/py-spy record --pid "$master" --subprocesses \
    --rate 100 --duration "${PROFILE_SECONDS:-60}" \
    --format flamegraph --output "$PROFILE_OUT.svg"
chown "${HOST_UID:-1000}:${HOST_GID:-1000}" "$PROFILE_OUT.svg"
