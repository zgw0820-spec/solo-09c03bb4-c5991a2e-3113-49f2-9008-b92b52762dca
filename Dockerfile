FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ARTIFACT_DATA_DIR=/data

WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data && \
    adduser --system --uid 1001 appuser && \
    chown -R appuser /srv /data

USER appuser
EXPOSE 8000

CMD ["python", "-m", "app"]
