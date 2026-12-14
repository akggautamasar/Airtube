FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv && pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
RUN mkdir -p /home/node/downloads && chown node:node /home/node/downloads
USER node
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8080","--no-access-log"]
