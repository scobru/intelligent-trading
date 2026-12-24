FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONUTF8=1
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates build-essential git sqlite3 dos2unix \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# one volume at /data, one subdir per agent (persistent_path() uses <agent>/data)
RUN find agents -name start.sh -exec dos2unix {} \; \
    && for a in coordinator perp yield neutral lp dca degen; do \
         mkdir -p /data/$a && rm -rf agents/$a/data && ln -s /data/$a agents/$a/data; \
       done
VOLUME /data
EXPOSE 3000
CMD ["python", "-u", "run.py"]
