# alert-monitor/Dockerfile
#
# Single-stage build for the campaign-metric alert monitor.
# The image is STATELESS: no .env, no config.yaml, no monitor.db are baked in.
# Secrets come from env_file (.env) and config/state come from bind mounts at runtime.
#
# - Base: python:3.12-slim. The pinned wheels (incl. lxml==6.1.1) ship prebuilt wheels
#   for the supported runtime, so no build-essential/libxml2 are needed. Only add those
#   apt packages if a dependency pin ever rolls back to a version without a wheel.
# - Non-root user (UID 10001 "monitor") so the app cannot write outside the mounted
#   volume. DB write permissions are granted on the mounted ./data path.
# - CMD runs main.py (APScheduler daemon). main.py handles SIGINT/SIGTERM with a clean
#   scheduler.shutdown() + store.close(), so no tini/init is required (no sub-processes).

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install dependencies first (layer-cached; wheels only, no build tools needed).
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App code only. State (monitor.db) and secrets/config live on mounts/env at runtime.
COPY . /app

# Run as an unprivileged user who can still write the mounted volume.
RUN useradd --create-home --uid 10001 monitor \
    && mkdir -p /app/data \
    && chown -R monitor:monitor /app
USER monitor

# Daemon entrypoint. tini optional (not required here; main.py handles SIGTERM).
CMD ["python", "main.py"]
