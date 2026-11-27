FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY nagios_mcp/ ./nagios_mcp/

RUN uv sync --frozen --no-dev --no-install-project

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "python", "-m", "nagios_mcp", "--config", "/app/nagios_config.yaml", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000"]
