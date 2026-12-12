FROM python:3.11-slim-bookworm@sha256:0f6686ddd2ccdb042d2b5b15f1cc6f015b2fdf5dc159fcccd9d4ad9d70904898
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY assigned_tool.py workflow_tracing.py observe.py cloud_identity.py incident_runtime.py service.py ./
USER 10001:10001
CMD ["/bin/sh", "-c", "exec python -m uvicorn service:from_environment --factory --no-access-log --host 0.0.0.0 --port \"${PORT:-8080}\""]
