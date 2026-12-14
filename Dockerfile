FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Tehran \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Upgrade vulnerable glibc, OpenSSL, and libzstd, then install tzdata for Asia/Tehran + Playwright Chromium runtime libs and clean apt cache
RUN apt-get update && apt-get install -y --no-install-recommends --only-upgrade \
    libc6 \
    libc-bin \
    openssl \
    libssl3t64 \
    openssl-provider-legacy \
    libzstd1 \
    && apt-get install -y --no-install-recommends \
    tzdata \
    ca-certificates \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root runtime user
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash appuser

COPY pyproject.toml README.md ./
COPY src ./src
COPY selectors.yaml ./selectors.yaml

ARG PLAYWRIGHT_DOWNLOAD_HOST=""

RUN pip install --no-cache-dir . \
    && playwright install-deps chromium \
    && playwright install chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/* /root/.cache/pip

RUN mkdir -p /app/data /app/artifacts \
    && chown -R appuser:appuser /app/data /app/artifacts

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["lithium-easytrader", "serve"]
