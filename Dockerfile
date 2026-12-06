FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CI=true \
    BROWSER_CHANNEL=chromium \
    HEADLESS_MODE=false

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    xauth \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY bot.py auth.py ./

RUN mkdir -p /app/epic_browser_data

CMD ["xvfb-run", "-a", "--server-args=-screen 0 1920x1080x24", "python", "bot.py"]
