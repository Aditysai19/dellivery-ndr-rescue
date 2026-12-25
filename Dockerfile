# Dellivery NDR Rescue - container image for the API/UI server.
# STATUS: provided for deployment but NOT yet built/run in this project (TODO).
# The background poller/reminder worker runs in-process when
# BACKGROUND_WORKER_ENABLED=true; keep that false locally unless you mean to call TMS.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY config ./config
COPY eval ./eval
COPY tests ./tests
COPY docs ./docs
COPY pytest.ini README.md DEPLOY.md .env.example ./

EXPOSE 8000

# Render/other platforms inject PORT; local `docker run -p 8000:8000` uses 8000.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
