FROM python:3.12-slim
RUN python -m pip install --no-cache-dir pytest==8.4.2 ruff==0.12.12
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/tmp/project/src RUFF_CACHE_DIR=/tmp/ruff
USER 65534:65534
