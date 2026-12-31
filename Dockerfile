FROM python:3.13-slim

# 봇(bongpal)과 Codex(bongpal-ai)를 서로 다른 OS 사용자로 실행한다. bongpal-ai는 봇 프로세스의
# 환경 변수(/proc/<pid>/environ, Discord 토큰)와 DB를 읽을 수 없고, 봇은 Codex 인증 파일을 읽을 수 없다.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin bongpal \
    && useradd --create-home --uid 1001 --shell /usr/sbin/nologin bongpal-ai

# sudo: 봇이 bongpal-codex(시간 제한을 거는 root 소유 래퍼)만 bongpal-ai로 실행하게 한다. bubblewrap: codex 샌드박스.
RUN apt-get update \
    && apt-get install -y --no-install-recommends sudo bubblewrap ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && printf '%s\n' \
        'Defaults:bongpal env_reset' \
        'bongpal ALL=(bongpal-ai) NOPASSWD: /usr/local/bin/bongpal-codex' \
        > /etc/sudoers.d/bongpal-codex \
    && chmod 0440 /etc/sudoers.d/bongpal-codex \
    && visudo -cf /etc/sudoers.d/bongpal-codex

# Codex CLI: 버전과 SHA256을 고정한다 (GitHub 릴리스 rust-v0.180.0).
ARG CODEX_VERSION=0.180.0
RUN set -eux; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x86_64;  sha=5e71d014a798f154f0bf569f7b3b580b6506ddc3981fadbe8c7947c9bb8ea008 ;; \
      arm64) arch=aarch64; sha=4ed8e88d543f90fb5d695303f739f3ec50a515cf1d8cf04f6c24e3d5c9b7409c ;; \
      *) echo "지원하지 않는 아키텍처" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/codex.tgz \
      "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-${arch}-unknown-linux-musl.tar.gz"; \
    echo "${sha}  /tmp/codex.tgz" | sha256sum -c -; \
    tar -xzf /tmp/codex.tgz -C /tmp; \
    install -m 0755 "/tmp/codex-${arch}-unknown-linux-musl" /usr/local/bin/codex; \
    rm -f /tmp/codex.tgz "/tmp/codex-${arch}-unknown-linux-musl"; \
    mkdir -p /home/bongpal-ai/.codex; \
    chown bongpal-ai:bongpal-ai /home/bongpal-ai/.codex; \
    chmod 0700 /home/bongpal-ai /home/bongpal-ai/.codex

COPY --chown=root:root --chmod=0755 deploy/bongpal-codex /usr/local/bin/bongpal-codex

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY src ./src
COPY README.md ./

RUN uv sync --frozen --no-dev \
    && mkdir -p /data \
    && chown -R bongpal:bongpal /app /data \
    && chmod 0700 /data

USER bongpal
ENV PATH="/app/.venv/bin:${PATH}"
VOLUME ["/data"]

# 봇이 Discord에 연결돼 있는 동안 갱신하는 heartbeat를 확인한다(bongpal.health).
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-m", "bongpal.health"]

CMD ["python", "-m", "bongpal.main"]
