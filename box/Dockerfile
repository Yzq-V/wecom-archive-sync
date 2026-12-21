FROM python:3.11-slim

WORKDIR /app

COPY box/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY box/agent /app/agent

ENV PYTHONUNBUFFERED=1 \
    ENV_FILE=/app/.env \
    BOX_DATABASE_URL=sqlite:////data/box.db \
    BOX_MEDIA_DIR=/data/downloads \
    BOX_CLIENT_INFO_PATH=/data/client_info.json

RUN mkdir -p /data/downloads
VOLUME ["/data"]

CMD ["python", "-m", "agent"]
