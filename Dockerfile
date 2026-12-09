FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WORKSPACE_DIR=/data/workspace \
    WORKTREE_ROOT=/data/worktrees \
    WORKFLOW_SQLITE_PATH=/data/workspace/workflows.sqlite

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY app ./app
RUN groupadd --system app \
    && useradd --system --gid app --home-dir /nonexistent app \
    && mkdir -p /data/workspace /data/worktrees \
    && chown -R app:app /app /data

USER app
EXPOSE 8000 8001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
