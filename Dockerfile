# ==============================================================================
# Microsoft Rewards Companion — Railway Edition
# Lightweight Python 3.12 container optimized for Railway Volumes & Cron/Worker
# ==============================================================================
FROM python:3.12-slim-bookworm

ARG INSTALL_PLAYWRIGHT=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    DATABASE_PATH=/data/rewards.db \
    REMINDER_TIMEZONE=Asia/Kathmandu

WORKDIR /app

# Install tzdata for IANA timezones (Asia/Kathmandu) and ca-certificates
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Optional: Install Chromium only when user-directed Playwright inspection is needed
RUN if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
        playwright install --with-deps chromium && \
        rm -rf /var/lib/apt/lists/*; \
    fi

COPY app ./app
COPY .env.example ./.env.example

# Ensure /data exists for local runs; Railway Volume mounts onto /data at runtime
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=4)"

CMD ["python", "-m", "app.cli", "run"]
