"""Stands in for Authentik in tests: publishes signing keys and signs whatever token a test asks for.

GET /jwks                      the public key
GET /token?sub=..&groups=a,b   a signed access token; other parameters override or drop claims
Env: ISSUER (the tokens' `iss`).
"""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = os.environ["ISSUER"]
CLAUDE = "https://claude.ai/oauth/mcp-oauth-client-metadata"
KEY, STRANGER = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
JWK = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1", "use": "sig", "alg": "RS256"}


def token(q):
    claims = {"iss": q.get("iss", ISSUER), "sub": q.get("sub", "user-1"), "aud": q.get("aud", CLAUDE),
              "exp": int(time.time()) + int(q.get("ttl", 3600)), "scope": q.get("scope", "sonos offline_access"),
              "groups": [g for g in q.get("groups", "authentik Admins").split(",") if g]}
    for name in q.get("drop", "").split(","):
        claims.pop(name, None)
    headers = {"kid": q.get("kid", "k1")}
    how = q.get("sign", "good")
    if how == "none":
        return jwt.encode(claims, None, algorithm="none", headers=headers)
    if how == "hmac":
        return jwt.encode(claims, "k" * 64, algorithm="HS256", headers=headers)
    return jwt.encode(claims, STRANGER if how == "stranger" else KEY, algorithm="RS256", headers=headers)


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        body = {"/jwks": lambda: json.dumps({"keys": [JWK]}), "/token": lambda: token(q)}.get(u.path)
        self.send_response(200 if body else 404)
        self.end_headers()
        self.wfile.write(body().encode() if body else b"")

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "9000"))), H).serve_forever()
