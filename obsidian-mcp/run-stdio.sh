#!/usr/bin/env bash
# stdio 模式启动器 —— 给本机 Claude Code / Claude Desktop 用。
# 注册方式：claude mcp add obsidian-vault -- /绝对路径/obsidian-mcp/run-stdio.sh
#
# 注意：stdout 只能是 JSON-RPC，任何调试输出都必须走 stderr。
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

set -a
# shellcheck disable=SC1091
[ -f "$HERE/.env" ] && . "$HERE/.env"
set +a

# .env 里的相对路径是相对于本目录
case "${GDRIVE_CREDS_DIR:-}" in
  /*) ;;
  "") ;;
  *) GDRIVE_CREDS_DIR="$HERE/$GDRIVE_CREDS_DIR" ;;
esac
export GDRIVE_CREDS_DIR

exec "$HERE/.venv/bin/python" "$HERE/obsidian_mcp_server.py" --transport stdio
