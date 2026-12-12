# One image, two entry points:
#   service  (default)  uvicorn: Alertmanager webhook + approval page    -> Cloud Run service
#   executor            python -m incidentpilot.executor <id> [--live]    -> Cloud Run job
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app
RUN useradd --create-home --uid 10001 app

COPY pyproject.toml README.md ./
COPY incidentpilot ./incidentpilot
COPY faults ./faults
RUN pip install --no-cache-dir ".[gcp]"

USER app
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn --factory incidentpilot.service:app_from_env --host 0.0.0.0 --port ${PORT}"]
