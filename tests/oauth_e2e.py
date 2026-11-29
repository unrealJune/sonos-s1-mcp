"""End-to-end OAuth test against a running server and tests/fake_oidc.py.

Usage: oauth_e2e.py <server-base-url> <expect: allowed|denied> [token-file]
Plays the MCP client (claude.ai) and the user's browser. Stdlib only.
With token-file, logs in once more at the end and writes that access token
there, for tests that need an OAuth user (spotify_e2e.py).
"""
import base64
import hashlib
import json
import re
import secrets
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

BASE, EXPECT = sys.argv[1].rstrip("/"), sys.argv[2]
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def req(method, url, data=None, headers=None, form=False):
    headers = dict(headers or {})
    body = None
    if data is not None:
        if form:
            body = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        resp = opener.open(r)
    except urllib.error.HTTPError as e:
        resp = e
    return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode()


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)
    print("ok  ", msg)


def mcp_tools(token):
    s, _, body = req("POST", BASE + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                     {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"})
    return s, body


# discovery
s, _, body = req("GET", BASE + "/.well-known/oauth-authorization-server")
meta = json.loads(body)
check(s == 200 and meta.get("registration_endpoint"), "authorization server metadata advertises registration")
s, _, body = req("GET", BASE + "/.well-known/oauth-protected-resource/mcp")
check(json.loads(body)["authorization_servers"][0].rstrip("/") == BASE, "protected resource points at this server")

# registration: hostile redirect refused, claude.ai accepted
s, _, body = req("POST", meta["registration_endpoint"], {"redirect_uris": ["https://evil.example/cb"], "client_name": "x"})
check(s == 400 and "invalid_redirect_uri" in body, "registration with a foreign redirect URI is refused")
s, _, body = req("POST", meta["registration_endpoint"], {
    "redirect_uris": [REDIRECT], "client_name": "Claude", "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
check(s == 201, "claude.ai-style client registers")
client = json.loads(body)

def authorize_url(challenge):
    return meta["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT, "state": "st8",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": BASE + "/mcp"})


def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# authorize -> upstream login -> callback
verifier, challenge = pkce()
s, h, _ = req("GET", authorize_url(challenge))
check(s == 302 and "/authorize" in h["location"], "authorize sends the user to the identity provider")
s, h, _ = req("GET", h["location"])
check(s == 302 and "/oauth/callback" in h["location"], "identity provider redirects back to /oauth/callback")
s, h, page = req("GET", h["location"])

if EXPECT == "denied":
    check(s == 403 and "allowed" in page, "user outside the allowed groups is refused")
    sys.exit(0)

check(s == 200 and "Connect to Sonos" in page and "claude.ai" in page, "consent page names the client's token destination")
check(h.get("x-frame-options") == "DENY", "consent page can't be framed")
fields = dict(re.findall(r'name="(request|consent)" value="([^"]+)"', page))

s, _, _ = req("POST", BASE + "/oauth/consent", {**fields, "consent": "forged", "action": "approve"}, form=True)
check(s == 400, "consent with a forged token is rejected")
s, h, _ = req("POST", BASE + "/oauth/consent", {**fields, "action": "approve"}, form=True)
loc = urlparse(h.get("location", ""))
q = {k: v[0] for k, v in parse_qs(loc.query).items()}
check(s == 302 and loc.geturl().startswith(REDIRECT) and q.get("state") == "st8" and q.get("code"), "approval redirects to claude.ai with code + state")

# token exchange
tok_req = {"grant_type": "authorization_code", "code": q["code"], "redirect_uri": REDIRECT, "code_verifier": "wrong" * 10,
           "client_id": client["client_id"], "client_secret": client["client_secret"]}
s, _, _ = req("POST", meta["token_endpoint"], tok_req, form=True)
check(s == 400, "wrong PKCE verifier is rejected")
s, _, body = req("POST", meta["token_endpoint"], {**tok_req, "code_verifier": verifier}, form=True)
check(s == 200, "code + PKCE verifier exchange for tokens")
tokens = json.loads(body)
s, _, _ = req("POST", meta["token_endpoint"], {**tok_req, "code_verifier": verifier}, form=True)
check(s == 400, "authorization code is single-use")

s, body = mcp_tools(tokens["access_token"])
check(s == 200 and '"tools"' in body, "access token works on /mcp")
s, _ = mcp_tools("s1a_bogus")
check(s == 401, "unknown access token is rejected")

# refresh rotation
ref = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
       "client_id": client["client_id"], "client_secret": client["client_secret"]}
s, _, body = req("POST", meta["token_endpoint"], ref, form=True)
check(s == 200, "refresh token issues new tokens")
new = json.loads(body)
s, _, _ = req("POST", meta["token_endpoint"], ref, form=True)
check(s == 400, "old refresh token is rejected after rotation")
check(mcp_tools(tokens["access_token"])[0] == 401, "old access token dies with its grant")
check(mcp_tools(new["access_token"])[0] == 200, "new access token works")

# revocation
s, _, _ = req("POST", meta["revocation_endpoint"], {"token": new["refresh_token"], "client_id": client["client_id"],
                                                     "client_secret": client["client_secret"]}, form=True)
check(s == 200 and mcp_tools(new["access_token"])[0] == 401, "revoking the refresh token also kills its access token")

if len(sys.argv) > 3:
    verifier, challenge = pkce()
    _, h, _ = req("GET", authorize_url(challenge))  # -> identity provider
    _, h, _ = req("GET", h["location"])  # -> /oauth/callback
    _, _, page = req("GET", h["location"])  # consent page
    fields = dict(re.findall(r'name="(request|consent)" value="([^"]+)"', page))
    _, h, _ = req("POST", BASE + "/oauth/consent", {**fields, "action": "approve"}, form=True)
    code = parse_qs(urlparse(h["location"]).query)["code"][0]
    _, _, body = req("POST", meta["token_endpoint"], {**tok_req, "code": code, "code_verifier": verifier}, form=True)
    with open(sys.argv[3], "w") as f:
        f.write(json.loads(body)["access_token"])
    print("ok   wrote a fresh access token for the next test")
print("oauth e2e passed")
