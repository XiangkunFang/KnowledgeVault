# ===========================================
# Google Drive MCP Server - Dockerfile
# ===========================================

FROM python:3.12-slim

# 设置工作目录
WORKDIR /app

# 设置环境变量
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # MCP Server 配置
    GDRIVE_CREDS_DIR=/config \
    PORT=8000

# 安装系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 注意：build context 是 MCP-Service/（见 docker-compose.yml），以便 COPY 共享的 lib/
# 复制依赖文件
COPY gdrive-mcp/requirements.txt .

# 安装 Python 依赖
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码 + 共享库
COPY gdrive-mcp/gdrive_mcp_server.py .
COPY lib/ ./lib/

# 创建配置目录
RUN mkdir -p /config

# 暴露端口
EXPOSE 8000

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

# 默认启动命令 (HTTP 模式)
CMD ["python", "gdrive_mcp_server.py", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
