"""Read-only links to Spotify accounts, one per person, so Claude can see their listening.

Spotify's Web API only exposes listening data (top tracks, recently played,
liked songs, ...) to a user-authorized token. Each person links once: a tool
returns a Spotify login URL whose `state` is a single-use nonce bound to the
caller, Spotify sends the browser to /spotify/callback, and the refresh token
lands in DATA_DIR/spotify_users.json under that caller's key. Only callers
already authorized on /mcp can mint a nonce, so the callback itself needs no
login. Scopes are read-only; nothing here can change a Spotify library or
playback.

Callers are keyed by who they are on /mcp (see server.py `_caller`), so one
household member never sees another's listening.
"""

from __future__ import annotations

import html
import json
import os
import secrets
import threading
import time
from urllib.parse import urlencode

import httpx
from starlette.responses import HTMLResponse

SCOPES = [
    "user-top-read",
    "user-read-recently-played",
    "user-read-currently-playing",
    "user-read-playback-state",
    "user-library-read",
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-follow-read",
]
STATE_TTL = 15 * 60
OWNER = "owner"  # the caller in static-token mode, and the home of a link made before links were per person


class NotLinked(RuntimeError):
    pass


class SpotifyUser:
    def __init__(self, *, client_id: str, client_secret: str, public_url: str, data_dir: str,
                 accounts_url: str, api_url: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = f"{public_url}/spotify/callback" if public_url else ""
        self.path = os.path.join(data_dir, "spotify_users.json")
        self.accounts_url = accounts_url
        self.api_url = api_url
        self._lock = threading.Lock()
        self._states: dict[str, tuple[float, str]] = {}  # state -> (expires_at, user key)
        self._access: dict[str, tuple[str, float]] = {}  # user key -> (access token, expires_at)
        self._migrate(os.path.join(data_dir, "spotify_user.json"))

    # ------------------------------------------------------------ storage
    def _migrate(self, legacy: str) -> None:
        """Earlier versions kept one link for the whole server; it becomes the owner's."""
        try:
            with open(legacy) as f:
                data = json.load(f)
        except (FileNotFoundError, ValueError):
            return
        with self._lock:
            links = self._load_all()
            links.setdefault(OWNER, data)
            self._save_all(links)
        os.replace(legacy, legacy + ".migrated")
        print(f"spotify: moved the single linked account ({data.get('display_name') or data.get('id')}) to the owner")

    def _load_all(self) -> dict[str, dict]:
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save_all(self, links: dict[str, dict]) -> None:
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(links, f)
        os.replace(tmp, self.path)

    def _load(self, user: str) -> dict | None:
        return self._load_all().get(user)

    def _save(self, user: str, data: dict | None) -> None:
        links = self._load_all()
        if data is None:
            links.pop(user, None)
            self._access.pop(user, None)
        else:
            links[user] = data
        self._save_all(links)

    def status(self, user: str) -> dict:
        data = self._load(user)
        if not data:
            return {"connected": False}
        return {"connected": True, "spotify_user": data.get("display_name") or data.get("id"),
                "since": data.get("linked_at")}

    def disconnect(self, user: str) -> None:
        with self._lock:
            self._save(user, None)

    # ------------------------------------------------------------ login
    def login_url(self, user: str) -> str:
        if not (self.client_id and self.client_secret):
            raise RuntimeError("Spotify needs SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")
        if not self.redirect_uri:
            raise RuntimeError("Linking Spotify needs PUBLIC_URL (the callback must be reachable from your browser).")
        now = time.time()
        state = secrets.token_urlsafe(24)
        with self._lock:
            self._states = {s: v for s, v in self._states.items() if v[0] > now}
            self._states[state] = (now + STATE_TTL, user)
        return f"{self.accounts_url}/authorize?" + urlencode({
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
            "show_dialog": "true",
        })

    async def handle_callback(self, request) -> HTMLResponse:
        q = request.query_params
        state = q.get("state", "")
        with self._lock:
            expires, user = self._states.pop(state, (0.0, ""))
        if expires < time.time():
            return _page("Link expired", "This Spotify link expired or was already used. Ask Claude for a new one.", 400)
        if q.get("error") or not q.get("code"):
            return _page("Not connected", f"Spotify said: {html.escape(q.get('error', 'no code'))}. Nothing was saved.", 400)
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.post(f"{self.accounts_url}/api/token", auth=(self.client_id, self.client_secret), data={
                "grant_type": "authorization_code", "code": q["code"], "redirect_uri": self.redirect_uri})
            if r.status_code != 200:
                return _page("Not connected", "Spotify refused the login code. Nothing was saved.", 502)
            tok = r.json()
            me = await http.get(f"{self.api_url}/me", headers={"Authorization": f"Bearer {tok['access_token']}"})
        if me.status_code != 200:
            hint = (" If the Spotify app is in development mode, add this account under User Management "
                    "in the Spotify developer dashboard.") if me.status_code == 403 else ""
            return _page("Not connected", f"Spotify would not return the account (HTTP {me.status_code}).{hint}", 502)
        prof = me.json()
        with self._lock:
            self._save(user, {
                "id": prof.get("id"),
                "display_name": prof.get("display_name"),
                "refresh_token": tok["refresh_token"],
                "scope": tok.get("scope", ""),
                "linked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            self._access[user] = (tok["access_token"], time.time() + tok.get("expires_in", 3600))
        name = prof.get("display_name") or prof.get("id")
        return _page("Spotify connected", f"Connected as <strong>{html.escape(str(name))}</strong>. "
                     "You can close this tab and go back to Claude.")

    # ------------------------------------------------------------ API
    def _token(self, user: str) -> str:
        with self._lock:
            token, expires = self._access.get(user, ("", 0.0))
            if token and time.time() < expires - 60:
                return token
            data = self._load(user)
            if not data:
                raise NotLinked("Your Spotify account isn't connected. Call spotify_account with action='connect'.")
            r = httpx.post(f"{self.accounts_url}/api/token", auth=(self.client_id, self.client_secret), data={
                "grant_type": "refresh_token", "refresh_token": data["refresh_token"]}, timeout=10)
            if r.status_code in (400, 401):
                self._save(user, None)
                raise NotLinked("Spotify revoked the connection. Call spotify_account with action='connect' to link it again.")
            r.raise_for_status()
            tok = r.json()
            if tok.get("refresh_token") and tok["refresh_token"] != data["refresh_token"]:
                self._save(user, {**data, "refresh_token": tok["refresh_token"]})
            self._access[user] = (tok["access_token"], time.time() + tok.get("expires_in", 3600))
            return tok["access_token"]

    def get(self, user: str, path: str, params: dict | None = None) -> dict | None:
        r = httpx.get(f"{self.api_url}/{path}", params=params or {},
                      headers={"Authorization": f"Bearer {self._token(user)}"}, timeout=10)
        if r.status_code == 204:
            return None
        if r.status_code == 403:
            raise RuntimeError(f"Spotify refused {path} (403). The app may lack access to this data, "
                               "or the account isn't allowed in the app's User Management.")
        r.raise_for_status()
        return r.json()


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
           f"<title>{html.escape(title)}</title><body style='font:16px system-ui;max-width:32em;margin:4em auto;padding:0 1em'>"
           f"<h1 style='font-size:1.3em'>{html.escape(title)}</h1><p>{body}</p>")
    return HTMLResponse(doc, status, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                              "Content-Security-Policy": "frame-ancestors 'none'",
                                              "Referrer-Policy": "no-referrer"})
