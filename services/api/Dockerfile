FROM python:3.14.2-slim@sha256:1a3c6dbfd2173971abba880c3cc2ec4643690901f6ad6742d0827bae6cefc925 AS api

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY services/api/requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

ENV PYTHONPATH=/app/src
COPY packages/enterpriseops-shared/src/enterpriseops_shared ./src/enterpriseops_shared
COPY services/api/src/enterpriseops_api ./src/enterpriseops_api
RUN python -m enterpriseops_api.simulation.seed && chmod 0444 .data/evidence.sqlite3

USER 10001:10001
CMD ["/bin/sh", "-c", "exec python -m uvicorn enterpriseops_api.main:app --host 0.0.0.0 --port \"${PORT:-8080}\""]

FROM api AS rehearsal-database
COPY services/api/src/enterpriseops_demo ./src/enterpriseops_demo
COPY services/api/migrations ./migrations
CMD ["python", "-m", "enterpriseops_demo.cloud_database"]

FROM api AS runtime
