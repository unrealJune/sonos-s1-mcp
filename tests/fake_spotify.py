"""Minimal Spotify accounts + Web API for tests. Stdlib only.

/authorize approves at once, as the account named by its `as` parameter
(default june), so tests can link different people; tokens expire in 30 s (so
the server refreshes on every call) and refresh tokens rotate.
Env: CLIENT_ID, CLIENT_SECRET.
"""
import base64
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

CLIENT_ID = os.environ.get("CLIENT_ID", "sp-client")
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "sp-secret")
codes, refresh, access = {}, {}, {}  # code -> (redirect, account); token -> account


def track(n, who="june"):
    return {"name": f"{who.capitalize()} song {n}", "uri": f"spotify:track:{n:022d}",
            "artists": [{"name": "June"}], "album": {"name": "Demo"}}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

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
        if u.path == "/authorize":
            assert q["client_id"] == CLIENT_ID and "user-top-read" in q["scope"], q
            code = secrets.token_urlsafe(8)
            codes[code] = (q["redirect_uri"], q.get("as", "june"))
            self.send_response(302)
            self.send_header("Location", q["redirect_uri"] + "?" + urlencode({"code": code, "state": q["state"]}))
            self.end_headers()
            return
        who = access.get(self.headers.get("Authorization", "")[7:])
        if not who:
            return self._json({"error": "invalid token"}, 401)
        if u.path == "/v1/me":
            return self._json({"id": who, "display_name": who.capitalize()})
        if u.path == "/v1/me/top/tracks":
            return self._json({"items": [track(i, who) for i in range(int(q.get("limit", 20)))]})
        if u.path == "/v1/me/top/artists":
            return self._json({"items": [{"name": "June", "genres": ["bedroom pop"], "uri": "spotify:artist:1"}]})
        if u.path == "/v1/me/player/recently-played":
            return self._json({"items": [{"track": track(7, who), "played_at": "2026-11-28T10:00:00Z"}]})
        if u.path == "/v1/me/player":
            self.send_response(204)
            self.end_headers()
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
        if self.headers.get("Authorization") != "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode():
            return self._json({"error": "invalid_client"}, 401)
        g = form.get("grant_type")
        who = "app"
        if g == "authorization_code":
            redirect, who = codes.pop(form.get("code"), (None, None))
            if redirect != form.get("redirect_uri"):
                return self._json({"error": "invalid_grant"}, 400)
        elif g == "refresh_token":
            who = refresh.pop(form.get("refresh_token"), None)
            if not who:
                return self._json({"error": "invalid_grant"}, 400)
        elif g != "client_credentials":
            return self._json({"error": "unsupported_grant_type"}, 400)
        a, r = secrets.token_urlsafe(8), secrets.token_urlsafe(8)
        access[a] = who
        out = {"access_token": a, "token_type": "Bearer", "expires_in": 30}
        if g != "client_credentials":
            refresh[r] = who
            out["refresh_token"] = r
        self._json(out)


HTTPServer(("0.0.0.0", 9100), H).serve_forever()
