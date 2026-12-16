FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --chmod=0644 requirements.txt .
RUN python3 -m venv /opt/venv && pip install --no-cache-dir -r requirements.txt
COPY --chmod=0644 app.py stories.py media.py bot.py bot_choices.py telegram_media.py catalog.py music.py music_bot.py index.html music.html ./
RUN chmod 0755 /app && mkdir -p /home/node/downloads && chown node:node /home/node/downloads
USER node
RUN AIRTUBE_PASSWORD=build-validation-only python -c "import app, bot; from pathlib import Path; Path('index.html').read_text(); Path('music.html').read_text()"
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8080","--no-access-log"]
