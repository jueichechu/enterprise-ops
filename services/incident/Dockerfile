FROM python:3.11-slim-bookworm@sha256:0f6686ddd2ccdb042d2b5b15f1cc6f015b2fdf5dc159fcccd9d4ad9d70904898
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY services/incident/requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY packages/enterpriseops-shared/src/enterpriseops_shared ./enterpriseops_shared
COPY services/incident/src/enterpriseops_incident ./enterpriseops_incident
USER 10001:10001
CMD ["/bin/sh", "-c", "exec python -m uvicorn enterpriseops_incident.service:from_environment --factory --no-access-log --host 0.0.0.0 --port \"${PORT:-8080}\""]
