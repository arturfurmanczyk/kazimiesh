# Pinned, so that the base of the container with the keys changes only when we change it.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN useradd --create-home --uid 10001 app

FROM base AS with-git
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

FROM with-git AS test
COPY requirements-test.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements-test.lock
ENV PYTHONPATH=/app/src
USER app

# The only part that reaches a Docker engine. It has no package beside the Docker client, no key and
# no database; see "Isolation" in README.md.
FROM base AS tester
RUN apt-get update \
    && apt-get install -y --no-install-recommends docker-cli \
    && rm -rf /var/lib/apt/lists/*
COPY src/kazimiesh/__init__.py /app/src/kazimiesh/__init__.py
COPY src/kazimiesh/diagnosis/__init__.py src/kazimiesh/diagnosis/code.py /app/src/kazimiesh/diagnosis/
COPY src/kazimiesh/workshop /app/src/kazimiesh/workshop
ENV PYTHONPATH=/app/src
USER app
ENTRYPOINT ["python", "-m", "kazimiesh.workshop.tester"]

# The last stage: what a build without a target gives.
FROM with-git AS runtime
# Only what the service needs; the test packages stay out.
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip check \
    && python -c 'import importlib.util, sys; sys.exit(any(importlib.util.find_spec(m) for m in ("pytest", "_pytest", "xdist", "pluggy")))'
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*
COPY src/kazimiesh /app/src/kazimiesh
COPY src/kazimierz /app/src/kazimierz
# A new named volume takes the owner of the folder in the image.
RUN mkdir /data /release && chown app:app /data /release && python -m compileall -q /app/src
ENV PYTHONPATH=/app/src KAZIMIESH_BIND=0.0.0.0
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)"]
ENTRYPOINT ["python", "-m", "kazimiesh"]
CMD ["serve"]
