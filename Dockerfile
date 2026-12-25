FROM ghcr.io/astral-sh/uv:0.9.7 AS uv
FROM python:3.12-slim-bookworm AS build
WORKDIR /opt/agentguard
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project --python /usr/local/bin/python

FROM python:3.12-slim-bookworm
WORKDIR /opt/agentguard
ENV PATH="/opt/agentguard/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8000
RUN groupadd -g 10001 agentguard && useradd -u 10001 -g agentguard -M agentguard
COPY --from=build /opt/agentguard/.venv .venv
COPY app app
COPY migrations migrations
COPY policies policies
COPY benchmarks/*.json benchmarks/
COPY benchmarks/results/final_benchmark.json benchmarks/results/
COPY agentguard.py alembic.ini ./
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=8s --start-period=60s --retries=4 CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ['PORT']+'/ready', timeout=6).close()"]
CMD ["python", "-m", "app.serve"]
