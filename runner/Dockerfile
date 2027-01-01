# syntax=docker/dockerfile:1.7
# Runner service (PLAN-058). Build context is ./runner only.
# Chrome and gitleaks are added with the sync jobs that need them.
FROM python:3.12-slim

# Fixed IDs: the host settings folder grants read access to group 10001.
RUN groupadd -g 10001 runner && useradd -u 10001 -g runner -d /app runner

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY runner/ ./runner/

# A new named volume copies this ownership.
RUN mkdir -p /data /settings && chown runner:runner /data
USER runner

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RUNNER_DATA_DIR=/data \
    RUNNER_SETTINGS_DIR=/settings

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python", "-m", "runner", "health"]

CMD ["python", "-m", "runner", "serve"]
