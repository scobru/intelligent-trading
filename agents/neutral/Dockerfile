FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=3000

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    sqlite3 \
    dos2unix \
    && rm -rf /var/lib/apt/lists/*

# 1. Dipendenze Python
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 2. Codice
COPY . .
RUN dos2unix ./start.sh && chmod +x ./start.sh

# Stato persistente (SQLite, registro coppie, portafoglio paper)
RUN mkdir -p /app/data

EXPOSE 3000

CMD ["/bin/bash", "./start.sh"]
