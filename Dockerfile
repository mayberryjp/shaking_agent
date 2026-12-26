FROM mcr.microsoft.com/playwright/python:v1.51.0-noble

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shaking_poster ./shaking_poster
RUN mkdir -p /data && chown pwuser:pwuser /data
USER pwuser
ENV DATA_DIR=/data
CMD ["python", "-m", "shaking_poster"]
