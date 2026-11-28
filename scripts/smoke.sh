#!/usr/bin/env bash
# Smoke-test a built image: health, auth, OAuth metadata, tool listing.
# Usage: scripts/smoke.sh <image>
set -euo pipefail
IMAGE="${1:?usage: smoke.sh <image>}"
PORT=18080
NAME="sonos-s1-mcp-smoke-$$"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

start() {
  cleanup
  docker run -d --name "$NAME" --read-only --tmpfs /tmp -p "$PORT:8080" "$@" "$IMAGE" >/dev/null
  for _ in $(seq 1 60); do
    curl -sf "localhost:$PORT/healthz" >/dev/null && return 0
    sleep 0.5
  done
  docker logs "$NAME"; echo "server did not become healthy"; exit 1
}
rpc() {
  curl -s -X POST "localhost:$PORT/mcp" -H "Authorization: Bearer $1" \
    -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
    -d "$2" | sed -n 's/^data: //p'
}
expect_code() {
  local want=$1; shift
  local got; got=$(curl -s -o /dev/null -w '%{http_code}' "$@")
  [[ "$got" == "$want" ]] || { echo "expected $want, got $got: $*"; exit 1; }
}

echo "== static token mode"
start -e MCP_AUTH_TOKEN=smoke
expect_code 401 -X POST "localhost:$PORT/mcp"
expect_code 401 -X POST "localhost:$PORT/mcp" -H "Authorization: Bearer wrong"
count=$(rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["result"]["tools"]))')
echo "tools: $count"
[[ "$count" -ge 40 ]] || { echo "expected >= 40 tools"; exit 1; }
rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 -c '
import sys, json
tools = {t["name"]: t for t in json.load(sys.stdin)["result"]["tools"]}
props = tools["set_play_modes"]["inputSchema"]["properties"]
assert {"player_name", "shuffle", "repeat", "crossfade"} <= set(props), props
assert tools["set_play_modes"]["inputSchema"]["required"] == ["player_name"]
' || { echo "tool input schema wrong"; exit 1; }
curl -s -X POST "localhost:$PORT/mcp" -H "Host: sonos.example.com" -H "Authorization: Bearer smoke" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -q '"tools"' || { echo "public Host header rejected"; exit 1; }
rpc smoke '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_households_and_groups_and_players","arguments":{}}}' \
  | grep -q "No Sonos players found" || { echo "expected clean no-speakers error"; exit 1; }

echo "== oauth mode"
start -e MCP_AUTH_TOKEN=smoke -e PUBLIC_URL=https://sonos.example.com \
  -e AUTHENTIK_ISSUER=https://auth.example.com/application/o/sonos-s1
curl -s -i -X POST "localhost:$PORT/mcp" | grep -qi 'resource_metadata="https://sonos.example.com/.well-known/oauth-protected-resource/mcp"' \
  || { echo "missing WWW-Authenticate resource_metadata"; exit 1; }
curl -s "localhost:$PORT/.well-known/oauth-protected-resource/mcp" \
  | grep -q '"authorization_servers":\["https://auth.example.com/application/o/sonos-s1/"\]' \
  || { echo "bad protected resource metadata"; exit 1; }
rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -q '"tools"' || { echo "static token rejected in oauth mode"; exit 1; }

echo "smoke test passed"
