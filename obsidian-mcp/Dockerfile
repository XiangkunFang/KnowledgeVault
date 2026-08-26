# ===========================================
# Obsidian Vault MCP Server
# 注意：build context 是 MCP-Service/（见 docker-compose.yml），以便 COPY 共享的 lib/
# ===========================================

FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GDRIVE_CREDS_DIR=/config \
    OAUTH_DB_PATH=/data/oauth.db \
    PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY obsidian-mcp/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY obsidian-mcp/obsidian_mcp_server.py \
     obsidian-mcp/vault_index.py \
     obsidian-mcp/oauth.py \
     ./
COPY lib/ ./lib/

# /config = Drive 凭证（宿主机挂载）；/data = OAuth 状态（具名卷，需持久化）
RUN mkdir -p /config /data

EXPOSE 8000

# MCP 端点要鉴权，healthcheck 走单独的 /health
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:${PORT}/health || exit 1

CMD ["python", "obsidian_mcp_server.py", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
