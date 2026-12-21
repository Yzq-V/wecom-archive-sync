FROM python:3.11-slim

WORKDIR /app

COPY cloud/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY cloud/app /app/app

ENV PYTHONUNBUFFERED=1 \
    ENV_FILE=/app/.env \
    DATABASE_URL=sqlite:////data/wecom_cloud.db \
    MEDIA_DIR=/data/media

RUN mkdir -p /data/media
VOLUME ["/data"]

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
