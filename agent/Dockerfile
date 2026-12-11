FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl git nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "uv>=0.13.5,<0.14"

# Install Chromium for the end-to-end tests of the projects. The projects pin
# @playwright/test@1.65.1, which finds this browser through PLAYWRIGHT_BROWSERS_PATH and does
# not download its own.
RUN npx -y playwright@1.65.1 install-deps chromium \
    && npx -y playwright@1.65.1 install chromium-headless-shell \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/* /root/.npm

COPY pyproject.toml uv.lock README.md ./
COPY models.example.json ./
COPY src ./src

RUN uv sync --frozen --no-dev --no-editable \
    && groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid agent --create-home --shell /usr/sbin/nologin agent \
    && mkdir -p /workspace \
    && chown agent:agent /workspace

USER agent

ENV AGENT_HOST=0.0.0.0 \
    AGENT_PORT=8000 \
    AGENT_WORKSPACE=/workspace

EXPOSE 8000

CMD ["agent-server"]
