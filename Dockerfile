FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /app/pyproject.toml
RUN pip install --upgrade pip && pip install -e .

# Usuario sin privilegios con uid/gid 1000 (el del usuario por defecto en WSL2
# Ubuntu): docker-compose monta ./outputs y el codigo, asi los ficheros generados
# quedan con el mismo propietario que en el host y no como root.
RUN groupadd --gid 1000 app && useradd --uid 1000 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY --chown=app:app . /app
RUN mkdir -p /app/outputs && chown app:app /app/outputs

USER app

EXPOSE 8000 8001
