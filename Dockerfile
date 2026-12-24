# syntax=docker/dockerfile:1
#
# Two images from one file (pick with `target:` in docker-compose.yml):
#   runtime: the API, the workers, the migrations and the fake customer.
#            Production dependencies only, runs as a non-root user.
#   tools:   runtime + the dev group (the simulator package), git and curl,
#            for the one-off simulate-and-check run.

# uv is copied in from its own image, pinned to the version that wrote uv.lock.
FROM ghcr.io/astral-sh/uv:0.13.8 AS uv

FROM python:3.12-slim-bookworm AS runtime
COPY --from=uv /uv /uvx /usr/local/bin/

# UV_COMPILE_BYTECODE: compile .pyc at build time, not on every cold start.
# UV_LINK_MODE=copy: the cache is a separate mount, so hard links can't work.
# UV_PYTHON_DOWNLOADS=never: use this image's Python 3.12, never fetch another.
# PYTHONUNBUFFERED: log lines reach `docker compose logs` straight away.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, in their own layer: it's rebuilt only when the lockfile
# changes, not on every source edit. --no-install-workspace leaves out this
# project and the simulator, whose source isn't copied yet.
COPY pyproject.toml uv.lock .python-version ./
COPY simulator/pyproject.toml simulator/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace

# Then the project itself. README.md is the package's readme (pyproject.toml).
COPY README.md alembic.ini ./
COPY migration migration
COPY src src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

# A fixed, unprivileged user. Containers run their command as this user, so
# a bug in the app can't write to /app or install anything.
RUN useradd --system --uid 10001 --no-create-home app
RUN install -d -o app /run/api-keys && install -d -m 0700 -o app /run/webhook-key
USER app

# Exec form (a JSON list): the process is started directly, without a shell
# in between, so it receives SIGTERM from `docker stop`. docker-compose.yml
# overrides this per service.
CMD ["uvicorn", "authz.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--log-config", "src/authz/uvicorn_log_config.json"]


FROM runtime AS tools
USER root

# git: the invariant checker reads the repository with it (rules 6 and 7).
# curl: the simulate script waits for /readyz with it.
# safe.directory: the repository is bind-mounted at /repo and belongs to the
# host's user, and git refuses to read a repository someone else owns.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /repo

COPY simulator simulator
COPY scripts scripts
# All groups this time: dev brings in the simulator package.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked

# `uv run` in the scripts would otherwise re-check the environment against
# the lockfile on every call; it was synced just above and can't change.
ENV UV_NO_SYNC=1
