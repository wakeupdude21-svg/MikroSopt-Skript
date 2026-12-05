# ==============================================================================
# Microsoft Rewards Companion & Script — Unified Railway Edition
# Stage 1: Build TypeScript bot & Control API with Node.js 24
# ==============================================================================
FROM node:24-bookworm-slim AS node-builder

WORKDIR /build

COPY package.json package-lock.json tsconfig.json ./
RUN npm ci --include=dev --ignore-scripts

COPY src ./src
COPY scripts ./scripts

RUN npm run build \
    && rm -rf node_modules \
    && npm ci --omit=dev --ignore-scripts \
    && npm cache clean --force

# ==============================================================================
# Stage 2: Python 3.12 + Node.js 24 + Patchright Chromium Runtime
# ==============================================================================
FROM python:3.12-slim-bookworm

ARG INSTALL_SCRIPT_BROWSER=true
ARG INSTALL_PLAYWRIGHT=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    DATABASE_PATH=/data/rewards.db \
    REMINDER_TIMEZONE=Asia/Kathmandu \
    TZ=Asia/Kathmandu \
    PLAYWRIGHT_BROWSERS_PATH=0 \
    FORCE_HEADLESS=1 \
    NODE_OPTIONS=--disable-warning=ExperimentalWarning

WORKDIR /app

# Install tzdata for IANA timezones, ca-certificates, and procps for process management
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    procps \
    && rm -rf /var/lib/apt/lists/*

# Copy Node.js 24 runtime and npm CLI without overwriting Python in /usr/local
COPY --from=node-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=node-builder /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Copy built Microsoft-Rewards-Script assets and production dependencies
COPY --from=node-builder /build/dist ./dist
COPY --from=node-builder /build/node_modules ./node_modules
COPY --from=node-builder /build/scripts ./scripts
COPY package.json package-lock.json config.example.json env.example ./

# Install Patchright Chromium + OS dependencies for headless script execution
RUN if [ "$INSTALL_SCRIPT_BROWSER" = "true" ]; then \
        ./node_modules/.bin/patchright install --with-deps chromium && \
        rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*; \
    fi

# Optional: Install Python Playwright Chromium only if /api/v1/inspect is also enabled
RUN if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
        playwright install --with-deps chromium && \
        rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*; \
    fi

COPY app ./app
COPY .env.example ./.env.example

# Ensure /data exists for local runs; Railway Volume mounts onto /data at runtime
RUN mkdir -p /data /data/sessions /data/diagnostics

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=4)"

CMD ["python", "-m", "app.cli", "run"]
