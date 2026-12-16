FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/root

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb util-linux ca-certificates curl procps \
    libgtk-3-0 libdbus-glib-1-2 libdbus-1-3 libasound2 \
    libx11-6 libx11-xcb1 libxcb1 libxcb-shm0 libxcomposite1 libxcursor1 \
    libxdamage1 libxext6 libxfixes3 libxi6 libxrandr2 libxrender1 libxss1 \
    libxt6 libxtst6 libxkbcommon0 libnss3 libnspr4 \
    libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 libcups2 libdrm2 libgbm1 \
    libpango-1.0-0 libpangocairo-1.0-0 libcairo2 libcairo-gobject2 \
    libgdk-pixbuf-2.0-0 libglib2.0-0 libfontconfig1 libfreetype6 \
    fonts-liberation fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -U pip && pip install -r requirements.txt

# Browser + geoip database + fingerprint model: baked into the image (large, ~2.4 GB browser)
RUN python -m camoucat fetch

COPY . .
RUN mkdir -p /data/profiles /data/boards /data/fails

ENV PROFILE_ROOT=/data/profiles \
    DATA_DIR=/data
EXPOSE 8080
CMD ["python", "-u", "main.py"]
