FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir --retries 10 --timeout 120 --prefer-binary -r requirements.txt

COPY . .
RUN mkdir -p /tmp/telegram-drive-bot \
    && useradd --create-home --uid 10001 botuser \
    && chown -R botuser:botuser /app /tmp/telegram-drive-bot

USER botuser
EXPOSE 10000
CMD ["python", "main.py"]
