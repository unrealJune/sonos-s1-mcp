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
[[ "$count" -ge 50 ]] || { echo "expected >= 50 tools"; exit 1; }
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

echo "== spotify account link (fake Spotify)"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
SNET="smoke-snet-$$"
SP="smoke-spotify-$$"
cleanup_sp() { docker rm -f "$SP" >/dev/null 2>&1 || true; docker network rm "$SNET" >/dev/null 2>&1 || true; }
trap 'cleanup; cleanup_sp' EXIT
docker network create "$SNET" >/dev/null
docker run -d --name "$SP" --network "$SNET" -p 19100:9100 -v "$HERE/tests:/t:ro" \
  --entrypoint python "$IMAGE" /t/fake_spotify.py >/dev/null
start --network "$SNET" -e MCP_AUTH_TOKEN=smoke -e PUBLIC_URL="http://localhost:$PORT" -e DATA_DIR=/tmp \
  -e SPOTIFY_CLIENT_ID=sp-client -e SPOTIFY_CLIENT_SECRET=sp-secret \
  -e SPOTIFY_ACCOUNTS_URL="http://$SP:9100" -e SPOTIFY_API_URL="http://$SP:9100/v1"
python3 "$HERE/tests/spotify_e2e.py" "http://localhost:$PORT" smoke "http://$SP:9100" "http://localhost:19100" \
  || { docker logs "$NAME"; exit 1; }
cleanup_sp

echo "== oauth mode (fake OIDC provider)"
NET="smoke-net-$$"
IDP="smoke-idp-$$"
cleanup_oauth() { docker rm -f "$IDP" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true; }
trap 'cleanup; cleanup_oauth' EXIT
docker network create "$NET" >/dev/null
for expect in allowed denied; do
  groups=$([[ $expect == allowed ]] && echo "authentik Admins,others" || echo "others")
  docker rm -f "$IDP" >/dev/null 2>&1 || true
  docker run -d --name "$IDP" --network "$NET" -p 19000:9000 -v "$HERE/tests:/t:ro" \
    -e PUBLIC=http://localhost:19000 -e INTERNAL="http://$IDP:9000" -e GROUPS="$groups" \
    --entrypoint python "$IMAGE" /t/fake_oidc.py >/dev/null
  start --network "$NET" -e MCP_AUTH_TOKEN=smoke -e PUBLIC_URL="http://localhost:$PORT" \
    -e OIDC_ISSUER="http://$IDP:9000/" -e OIDC_CLIENT_ID=upstream-client -e OIDC_CLIENT_SECRET=upstream-secret \
    -e OIDC_ALLOWED_GROUPS="authentik Admins" -e DATA_DIR=/tmp
  rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -q '"tools"' || { echo "static token rejected in oauth mode"; exit 1; }
  python3 "$HERE/tests/oauth_e2e.py" "http://localhost:$PORT" "$expect" || { docker logs "$NAME"; exit 1; }
done

echo "smoke test passed"
