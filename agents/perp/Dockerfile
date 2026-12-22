FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=3000

# Install system dependencies, SQLite3, git and build tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    build-essential \
    git \
    sqlite3 \
    dos2unix \
    && rm -rf /var/lib/apt/lists/*

# 1. Install Python dependencies
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 2. Copy project files
COPY . .

# Ensure start.sh has Unix LF line endings and execution permissions
RUN dos2unix ./start.sh && chmod +x ./start.sh

# Directory for persistent SQLite database
RUN mkdir -p /app/data

EXPOSE 3000

CMD ["/bin/bash", "./start.sh"]
