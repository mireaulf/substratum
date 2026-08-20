# One image, two Cloud Run services.  SUBSTRATUM_SERVICE selects which ASGI app
# the container serves: "web" (public board) or "worker" (private, IAM-gated).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY config ./config
COPY migrations ./migrations
COPY alembic.ini ./

# Cloud Run supplies PORT; default for local runs.
ENV PORT=8080 SUBSTRATUM_SERVICE=web
EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn substratum.${SUBSTRATUM_SERVICE}.app:app --host 0.0.0.0 --port ${PORT}"]
