FROM python:3.13-slim

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin bongpal

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY src ./src
COPY README.md ./

RUN uv sync --frozen --no-dev \
    && mkdir -p /data \
    && chown -R bongpal:bongpal /app /data

USER bongpal
ENV PATH="/app/.venv/bin:${PATH}"
VOLUME ["/data"]

CMD ["python", "-m", "bongpal.main"]
