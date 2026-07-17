#!/usr/bin/env bash
# Bring the whole stack up, run the client scenario, tear it down.
#
# Server logs go to .logs/ rather than stdout — the demo output is the point,
# and interleaved uvicorn noise makes it unreadable.
set -euo pipefail
cd "$(dirname "$0")"

API_PORT=${API_PORT:-8081}
MCP_PORT=${MCP_PORT:-8765}
mkdir -p .logs

cleanup() {
  [[ -n "${API_PID:-}" ]] && kill "$API_PID" 2>/dev/null || true
  [[ -n "${MCP_PID:-}" ]] && kill "$MCP_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

echo "→ REST API      :$API_PORT   (log: .logs/api.log)"
uv run uvicorn obs.api:app --port "$API_PORT" --log-level warning \
  >.logs/api.log 2>&1 &
API_PID=$!

echo "→ MCP server    :$MCP_PORT   (log: .logs/mcp.log)"
MCP_PORT="$MCP_PORT" uv run python -m obs.mcp_server >.logs/mcp.log 2>&1 &
MCP_PID=$!

# Poll readiness rather than sleeping a fixed amount. /healthz only returns
# 200 once the MCP server can reach the API, so this waits on both.
ready=0
for _ in $(seq 60); do
  if curl -sf "http://127.0.0.1:$MCP_PORT/healthz" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 0.25
done
if [[ "$ready" != 1 ]]; then
  echo "stack failed to come up. logs:" >&2
  tail -20 .logs/api.log .logs/mcp.log >&2
  exit 1
fi

MCP_URL="http://127.0.0.1:$MCP_PORT/mcp" uv run python -m obs.client
