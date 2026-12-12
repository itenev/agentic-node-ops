# Dockerfile for Hermes Agent
# Multi-stage: pull the docker CLI binary from the official docker:29-cli
# image (client only, never the daemon) so the executor can reach the
# filtered Docker API over DOCKER_HOST=tcp://hermes-docker-proxy:2376.
FROM docker:29-cli AS docker-cli

FROM python:3.12-slim

WORKDIR /app

# Install the docker client binary (no daemon, no plugins)
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

# Install uv for fast, reliable dependency resolution (pinned for reproducibility)
COPY --from=ghcr.io/astral-sh/uv:0.5.25 /uv /bin/uv

# Copy project files (explicit uv.lock required for --frozen)
COPY pyproject.toml uv.lock ./
COPY src/ ./src/

# Install production dependencies only
RUN uv sync --frozen --no-dev

# Ensure logs reach the container log driver immediately
ENV PYTHONUNBUFFERED=1
# Force UTF-8 for all Python I/O and default encodings (alert text contains
# non-ASCII like em-dashes; PYTHONUTF8 makes the default encoding utf-8
# regardless of the container locale)
ENV PYTHONUTF8=1
ENV ALERTS_JSONL_PATH=/var/hermes/alerts.jsonl
ENV ALERT_OFFSET_PATH=/var/hermes/alerts.jsonl.offset
ENV METRICS_PORT=8091

RUN mkdir -p /var/hermes

# metrics endpoint — implemented in task 2.7
EXPOSE 8091

CMD ["uv", "run", "python", "-m", "agentic_node_ops.processor"]