#!/bin/bash
set -e
BASE=/home/dev/PersonalProject/MCP-Service
cd "$BASE/gcal-mcp" && docker compose up -d
