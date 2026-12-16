FROM python:3.11-slim-bookworm@sha256:0f6686ddd2ccdb042d2b5b15f1cc6f015b2fdf5dc159fcccd9d4ad9d70904898 AS dependencies
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY services/supervisor/requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
FROM dependencies AS reviewer
COPY services/readiness/requirements.txt /tmp/readiness-requirements.txt
RUN python -m venv /opt/readiness && /opt/readiness/bin/pip install --no-cache-dir --only-binary=:all: -r /tmp/readiness-requirements.txt

FROM dependencies AS supervisor
COPY packages/enterpriseops-shared/src/enterpriseops_shared ./enterpriseops_shared
COPY services/supervisor/src/enterpriseops_supervisor ./enterpriseops_supervisor
USER 10001:10001
CMD ["/bin/sh", "-c", "exec python -m uvicorn enterpriseops_supervisor.service:from_environment --factory --no-access-log --host 0.0.0.0 --port \"${PORT:-8080}\""]

FROM supervisor AS readiness-supervisor
COPY services/readiness/src/enterpriseops_readiness ./enterpriseops_readiness
COPY --from=reviewer /opt/readiness /opt/readiness
ENV ENTERPRISEOPS_READINESS_PYTHON=/opt/readiness/bin/python HOME=/tmp

FROM supervisor AS runtime
