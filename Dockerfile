# Render Free tier optimized: 512MB RAM, 30s timeout
# Use async jobs to bypass 30s limit
FROM python:3.12-slim

# Install Chromium + minimal deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    fonts-liberation \
    libasound2 libatk-bridge2.0-0 libatk1.0-0 \
    libcups2 libdbus-1-3 libdrm2 libgbm1 \
    libnspr4 libnss3 libxcomposite1 libxdamage1 \
    libxfixes3 libxkbcommon0 libxrandr2 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/*

# Use system chromium (saves memory/disk vs Playwright-downloaded browser)
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
ENV CHROMIUM_PATH=/usr/bin/chromium

WORKDIR /app

# Install Python deps first (cache layer)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# No Playwright browser download; we use system chromium

# Copy application code
COPY api.py .
COPY cinesrc_core.py .

# Single worker, ASGI (uvicorn worker required for FastAPI)
# Render sets PORT env var; default 10000
CMD gunicorn -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:${PORT:-10000} --workers 1 --timeout 300 --max-requests 100 api:app