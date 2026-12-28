#!/usr/bin/env bash
# Smoke-test a built image: health, auth, tool listing, checking Authentik's
# tokens, and per-person Spotify links.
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
HERE="$(cd "$(dirname "$0")/.." && pwd)"
DATA="$(mktemp -d)"
trap 'cleanup; rm -rf "$DATA"' EXIT
# A link from before links were per person; it should become the owner's.
chmod 777 "$DATA"
echo '{"id": "legacy", "display_name": "Legacy", "refresh_token": "stale", "linked_at": "2026-01-01T00:00:00Z"}' \
  > "$DATA/spotify_user.json"
start -e MCP_AUTH_TOKEN=smoke -v "$DATA:/data" -e DATA_DIR=/data -e PUBLIC_URL="http://localhost:$PORT" \
  -e SPOTIFY_CLIENT_ID=sp-client -e SPOTIFY_CLIENT_SECRET=sp-secret
expect_code 401 -X POST "localhost:$PORT/mcp"
expect_code 401 -X POST "localhost:$PORT/mcp" -H "Authorization: Bearer wrong"
count=$(rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["result"]["tools"]))')
echo "tools: $count"
[[ "$count" -eq 10 ]] || { echo "expected 10 tools"; exit 1; }
rpc smoke '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 -c '
import sys, json
tools = {t["name"]: t for t in json.load(sys.stdin)["result"]["tools"]}
props = tools["room_settings"]["inputSchema"]["properties"]
assert {"room", "shuffle", "repeat", "crossfade", "bass", "input"} <= set(props), props
assert tools["room_settings"]["inputSchema"]["required"] == ["room"]
' || { echo "tool input schema wrong"; exit 1; }
curl -s -X POST "localhost:$PORT/mcp" -H "Host: sonos.example.com" -H "Authorization: Bearer smoke" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -q '"tools"' || { echo "public Host header rejected"; exit 1; }
rpc smoke '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_system","arguments":{}}}' \
  | grep -q "No Sonos players found" || { echo "expected clean no-speakers error"; exit 1; }

rpc smoke '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"spotify_account","arguments":{}}}' \
  | grep -q "Legacy" || { echo "the old single Spotify link should belong to the owner"; exit 1; }

echo "== refuses to start half-configured"
refuses() {
  if out=$(docker run --rm "$@" "$IMAGE" 2>&1); then echo "started with: $*"; exit 1; fi
  grep -q "MCP_AUTH" <<<"$out" || { echo "unclear refusal: $out"; exit 1; }
}
refuses -e OIDC_ISSUER=https://auth.example.com/ -e MCP_AUTH_TOKEN=smoke
refuses -e MCP_AUTH_ISSUER=https://auth.example.com/ -e PUBLIC_URL=https://s.example -e MCP_AUTH_JWKS_URL=https://auth.example.com/jwks

echo "== tokens from Authentik (fake), then Spotify links for two people (fake Spotify)"
NET="smoke-net-$$"
IDP="smoke-idp-$$"
SP="smoke-spotify-$$"
cleanup_oauth() {
  docker rm -f "$IDP" "$SP" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$DATA"
}
trap 'cleanup; cleanup_oauth' EXIT
docker network create "$NET" >/dev/null
docker run -d --name "$SP" --network "$NET" -p 19100:9100 -v "$HERE/tests:/t:ro" \
  --entrypoint python "$IMAGE" /t/fake_spotify.py >/dev/null
ISSUER=https://auth.example.test/
docker run -d --name "$IDP" --network "$NET" -p 19000:9000 -v "$HERE/tests:/t:ro" -e ISSUER="$ISSUER" \
  --entrypoint python "$IMAGE" /t/fake_authentik.py >/dev/null
start --network "$NET" -v "$DATA:/data" -e MCP_AUTH_TOKEN=smoke -e PUBLIC_URL="http://localhost:$PORT" \
  -e MCP_AUTH_ISSUER="$ISSUER" -e MCP_AUTH_JWKS_URL="http://$IDP:9000/jwks" \
  -e MCP_AUTH_ALLOWED_GROUPS="authentik Admins" -e DATA_DIR=/data \
  -e SPOTIFY_CLIENT_ID=sp-client -e SPOTIFY_CLIENT_SECRET=sp-secret \
  -e SPOTIFY_ACCOUNTS_URL="http://$SP:9100" -e SPOTIFY_API_URL="http://$SP:9100/v1"
# The static token is "smoke" here too, and auth_e2e.py checks that it's refused.
python3 "$HERE/tests/auth_e2e.py" "http://localhost:$PORT" http://localhost:19000 "$ISSUER" || { docker logs "$NAME"; exit 1; }
python3 "$HERE/tests/spotify_e2e.py" "http://localhost:$PORT" \
  "$(curl -sf 'localhost:19000/token?sub=june')" "$(curl -sf 'localhost:19000/token?sub=julie')" \
  "http://$SP:9100" "http://localhost:19100" || { docker logs "$NAME"; exit 1; }

echo "smoke test passed"
