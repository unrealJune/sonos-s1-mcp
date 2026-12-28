"""Token checks against a running server and tests/fake_authentik.py. Stdlib only.

Usage: auth_e2e.py <server-base-url> <fake-authentik-url> <issuer>
"""
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

BASE, IDP, ISSUER = sys.argv[1].rstrip("/"), sys.argv[2].rstrip("/"), sys.argv[3]
CLAUDE_CODE = "https://claude.ai/oauth/claude-code-client-metadata"


def req(url, data=None, token=None):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, headers=headers)
    try:
        resp = urllib.request.urlopen(r)
    except urllib.error.HTTPError as e:
        resp = e
    return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode()


def mint(**claims):
    return req(f"{IDP}/token?{urlencode(claims)}")[2]


def tools(token=None):
    return req(BASE + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token)


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)
    print("ok  ", msg)


# where to sign in
s, h, _ = tools()
challenge = h.get("www-authenticate", "")
check(s == 401 and f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in challenge,
      "no token: 401 that points at the metadata")
check('scope="sonos offline_access"' in challenge, "the challenge asks for a refresh token too")
s, _, body = req(BASE + "/.well-known/oauth-protected-resource/mcp")
meta = json.loads(body)
check(meta["resource"] == BASE + "/mcp" and meta["authorization_servers"] == [ISSUER], "metadata names Authentik as the issuer")
for path in ("/.well-known/oauth-authorization-server", "/register", "/authorize", "/token", "/oauth/callback"):
    check(req(BASE + path)[0] == 404, f"{path} is gone: nothing here issues tokens")

# good tokens
s, _, body = tools(mint())
check(s == 200 and '"tools"' in body, "Claude's token works")
check(tools(mint(aud=CLAUDE_CODE))[0] == 200, "Claude Code's token works")

# tokens that aren't valid here
for name, claims in {
    "another client": {"aud": "some-other-client"},
    "another issuer": {"iss": "https://elsewhere.example/"},
    "an expired token": {"ttl": -300},
    "a token that never expires": {"drop": "exp"},
    "a token with no subject": {"drop": "sub"},
    "someone else's key": {"sign": "stranger"},
    "an unknown key ID": {"kid": "k2"},
    "a shared-secret signature": {"sign": "hmac"},
    "no signature": {"sign": "none"},
}.items():
    check(tools(mint(**claims))[0] == 401, f"{name} is refused")
for junk in ("nonsense", "a.b.c", "smoke"):
    check(tools(junk)[0] == 401, f"{junk!r} is refused")

# genuine tokens meant for something or someone else
for name, claims in {
    "another MCP server's scope": {"scope": "passmint offline_access"},
    "a scope that only starts the same": {"scope": "sonos-lite"},
    "an ID token (no scope)": {"drop": "scope"},
}.items():
    s, h, _ = tools(mint(**claims))
    check(s == 403 and "insufficient_scope" in h.get("www-authenticate", ""), f"{name} is forbidden")
for name, claims in {
    "someone outside the group": {"groups": "readsmart-users"},
    "a group that differs in case": {"groups": "Authentik admins"},
    "no groups": {"groups": ""},
    "a token without the groups claim": {"drop": "groups"},
}.items():
    s, h, _ = tools(mint(**claims))
    check(s == 403 and "www-authenticate" not in h, f"{name} is forbidden, and not told to sign in again")
print("auth e2e passed")
