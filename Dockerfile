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

# 봇이 Discord에 연결돼 있는 동안 갱신하는 heartbeat를 확인한다(bongpal.health).
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3     CMD ["python", "-m", "bongpal.health"]

CMD ["python", "-m", "bongpal.main"]
