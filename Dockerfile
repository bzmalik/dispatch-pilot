# DESIGN DECISION: slim base + dependencies installed from pyproject BEFORE
# copying the source. Docker caches layers top-down, so editing app code
# reuses the (slow) pip layer and rebuilds in seconds — the single highest-
# leverage Dockerfile habit. python:3.12-slim over alpine because asyncpg
# ships manylinux wheels that "just work" on glibc; alpine/musl means
# compiling C extensions for a ~30MB saving nobody asked for.
FROM python:3.12-slim

WORKDIR /code

COPY pyproject.toml .
RUN pip install --no-cache-dir . && pip install --no-cache-dir ".[dev]"

COPY . .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
