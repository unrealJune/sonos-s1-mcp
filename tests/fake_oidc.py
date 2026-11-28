"""Minimal OIDC provider for tests: approves every login as a fixed user.

Env: PUBLIC (URL the browser uses), INTERNAL (URL the server uses),
CLIENT_ID, CLIENT_SECRET, GROUPS (comma-separated groups for the user).
"""
import base64
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

PUBLIC = os.environ["PUBLIC"].rstrip("/")
INTERNAL = os.environ["INTERNAL"].rstrip("/")
CLIENT_ID = os.environ.get("CLIENT_ID", "upstream-client")
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "upstream-secret")
GROUPS = [g for g in os.environ.get("GROUPS", "").split(",") if g]
codes = {}


class H(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/.well-known/openid-configuration":
            return self._json({
                "issuer": INTERNAL + "/",
                "authorization_endpoint": PUBLIC + "/authorize",
                "token_endpoint": INTERNAL + "/token",
                "userinfo_endpoint": INTERNAL + "/userinfo",
            })
        if u.path == "/authorize":
            assert q["client_id"] == CLIENT_ID and q["code_challenge_method"] == "S256"
            codes["c1"] = (q["code_challenge"], q["redirect_uri"])
            self.send_response(302)
            self.send_header("Location", q["redirect_uri"] + "?" + urlencode({"code": "c1", "state": q["state"]}))
            self.end_headers()
            return
        if u.path == "/userinfo":
            if self.headers.get("Authorization") != "Bearer upstream-at":
                return self._json({"error": "invalid_token"}, 401)
            return self._json({"sub": "user-1", "preferred_username": "june", "groups": GROUPS})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        auth = base64.b64decode(self.headers.get("Authorization", "Basic ")[6:]).decode()
        if auth != f"{CLIENT_ID}:{CLIENT_SECRET}":
            return self._json({"error": "invalid_client"}, 401)
        challenge, redirect = codes.pop(form.get("code"), (None, None))
        verifier_hash = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if challenge != verifier_hash or redirect != form["redirect_uri"]:
            return self._json({"error": "invalid_grant"}, 400)
        self._json({"access_token": "upstream-at", "token_type": "Bearer", "expires_in": 300})

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", 9000), H).serve_forever()
