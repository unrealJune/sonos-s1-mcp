"""OAuth 2.1 authorization server for MCP clients, with login delegated to an OIDC provider.

MCP clients such as claude.ai need dynamic client registration, which Authentik
doesn't offer. So, like passmint, this server is its own authorization server:

  claude.ai --register/authorize--> this server --login--> Authentik (OIDC)
                                         |  group check + consent page
  claude.ai <--code, tokens------------- +

Authentik sees one fixed confidential client (this server). Tokens issued here
are opaque random strings stored as SHA-256 hashes in SQLite; refresh tokens
rotate on every use. Revoking a grant, or deleting the database, signs clients
out.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "sonos"
STATIC_CLIENT_ID = "static-token"  # client_id on the AccessToken for MCP_AUTH_TOKEN callers
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
CODE_TTL = 5 * 60
REQUEST_TTL = 15 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients  (client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL,
                                     verifier TEXT NOT NULL, subject TEXT, username TEXT, consent TEXT,
                                     expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS codes    (code_hash TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tokens   (token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL,
                                     client_id TEXT NOT NULL, subject TEXT, scopes TEXT NOT NULL,
                                     resource TEXT, expires_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS tokens_grant ON tokens(grant_id);
"""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>
 body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1.25rem;color:#1d1d1f}}
 h1{{font-size:1.4rem;margin:0 0 1rem}} .muted{{color:#6e6e73;font-size:.9rem}}
 .warn{{background:#fff4e5;border-radius:.5rem;padding:.75rem 1rem}}
 .row{{display:flex;gap:.75rem;margin-top:1.5rem}}
 button{{font:inherit;padding:.6rem 1.2rem;border-radius:.5rem;border:1px solid #c7c7cc;background:#fff;cursor:pointer}}
 button.primary{{background:#1d1d1f;color:#fff;border-color:#1d1d1f}}
 code{{font-size:.9em}}
 @media (prefers-color-scheme:dark){{body{{background:#1c1c1e;color:#f2f2f7}}.warn{{background:#3a2a10}}
  button{{background:#2c2c2e;color:#f2f2f7;border-color:#48484a}}button.primary{{background:#f2f2f7;color:#1c1c1e}}}}
</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>"""
    return HTMLResponse(
        doc,
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"},
    )


class OIDCAuthServer:
    """Implements mcp's OAuthAuthorizationServerProvider plus the login callback and consent routes."""

    def __init__(
        self,
        *,
        public_url: str,
        db_path: str,
        oidc_issuer: str,
        oidc_client_id: str,
        oidc_client_secret: str,
        allowed_groups: list[str],
        allowed_redirect_hosts: list[str],
        static_token: str = "",
    ) -> None:
        self.public_url = public_url.rstrip("/")
        self.callback_url = f"{self.public_url}/oauth/callback"
        self.oidc_issuer = oidc_issuer.rstrip("/") + "/"
        self.oidc_client_id = oidc_client_id
        self.oidc_client_secret = oidc_client_secret
        self.allowed_groups = set(allowed_groups)
        self.allowed_redirect_hosts = {h.lower() for h in allowed_redirect_hosts}
        self.static_token = static_token
        self._oidc: dict | None = None

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ db
    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _purge(self) -> None:
        now = int(time.time())
        with self._lock:
            for table in ("requests", "codes", "tokens"):
                self._db.execute(f"DELETE FROM {table} WHERE expires_at < ?", (now,))

    async def _discovery(self) -> dict:
        if self._oidc is None:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.get(f"{self.oidc_issuer}.well-known/openid-configuration")
                r.raise_for_status()
                self._oidc = r.json()
        return self._oidc

    # ------------------------------------------------------- registration
    def _redirect_allowed(self, uri: str) -> bool:
        u = urlparse(uri)
        host = (u.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return host in self.allowed_redirect_hosts and u.scheme in ("http", "https")
        return u.scheme == "https" and host in self.allowed_redirect_hosts

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        rows = self._q("SELECT info FROM clients WHERE client_id = ?", (client_id,))
        return OAuthClientInformationFull.model_validate_json(rows[0][0]) if rows else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in (client_info.redirect_uris or []) if not self._redirect_allowed(str(u))]
        if bad:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=f"redirect URIs not allowed on this server: {', '.join(bad)}",
            )
        self._q(
            "INSERT INTO clients (client_id, info, created_at) VALUES (?, ?, ?)",
            (client_info.client_id, client_info.model_dump_json(), int(time.time())),
        )
        print(f"oauth: registered client {client_info.client_id} ({client_info.client_name or 'unnamed'})")

    # ------------------------------------------------------ authorization
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._purge()
        oidc = await self._discovery()
        request_id = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self._q(
            "INSERT INTO requests (id, client_id, params, verifier, expires_at) VALUES (?, ?, ?, ?, ?)",
            (request_id, client.client_id, params.model_dump_json(), verifier, int(time.time()) + REQUEST_TTL),
        )
        return oidc["authorization_endpoint"] + "?" + urlencode(
            {
                "response_type": "code",
                "client_id": self.oidc_client_id,
                "redirect_uri": self.callback_url,
                "scope": "openid profile email",
                "state": request_id,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

    def _load_request(self, request_id: str | None):
        if not request_id:
            return None
        rows = self._q(
            "SELECT client_id, params, verifier, subject, username, consent FROM requests WHERE id = ? AND expires_at > ?",
            (request_id, int(time.time())),
        )
        if not rows:
            return None
        client_id, params, verifier, subject, username, consent = rows[0]
        return {
            "client_id": client_id,
            "params": AuthorizationParams.model_validate_json(params),
            "verifier": verifier,
            "subject": subject,
            "username": username,
            "consent": consent,
        }

    async def handle_callback(self, request: Request) -> Response:
        """GET /oauth/callback: Authentik redirects here after login."""
        request_id = request.query_params.get("state")
        pending = self._load_request(request_id)
        if not pending:
            return _page("Request expired", "<p>This connection request expired. Start again from Claude.</p>", 400)
        if request.query_params.get("error"):
            return self._deny_redirect(request_id, pending, "access_denied")
        code = request.query_params.get("code")
        if not code:
            return _page("Sign-in failed", "<p>Authentik did not return a code.</p>", 400)

        oidc = await self._discovery()
        async with httpx.AsyncClient(timeout=10) as http:
            tok = await http.post(
                oidc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.callback_url,
                    "code_verifier": pending["verifier"],
                },
                auth=(self.oidc_client_id, self.oidc_client_secret),
            )
            if tok.status_code != 200:
                print(f"oauth: upstream token exchange failed: {tok.status_code} {tok.text[:200]}")
                return _page("Sign-in failed", "<p>Could not complete sign-in with Authentik.</p>", 502)
            info = await http.get(
                oidc["userinfo_endpoint"], headers={"Authorization": f"Bearer {tok.json()['access_token']}"}
            )
            if info.status_code != 200:
                return _page("Sign-in failed", "<p>Could not read your Authentik profile.</p>", 502)
            user = info.json()

        username = user.get("preferred_username") or user.get("email") or user.get("sub")
        groups = set(user.get("groups") or [])
        if self.allowed_groups and not (groups & self.allowed_groups):
            print(f"oauth: denied {username}: not in {sorted(self.allowed_groups)}")
            self._q("DELETE FROM requests WHERE id = ?", (request_id,))
            return _page(
                "Not allowed",
                f"<p><strong>{html.escape(username)}</strong> isn't in a group allowed to control the speakers.</p>",
                403,
            )

        consent = secrets.token_urlsafe(24)
        self._q(
            "UPDATE requests SET subject = ?, username = ?, consent = ? WHERE id = ?",
            (user["sub"], username, consent, request_id),
        )
        client = await self.get_client(pending["client_id"])
        name = (client.client_name if client else None) or "An app"
        redirect = urlparse(str(pending["params"].redirect_uri))
        loopback = redirect.hostname in ("localhost", "127.0.0.1", "::1")
        return _page(
            "Connect to Sonos",
            f"""<p><strong>{html.escape(name)}</strong> wants to control the Sonos speakers as
<strong>{html.escape(username)}</strong>: play, pause, change volume, group rooms, and change what's playing.</p>
<p class="muted">The app named itself; this server hasn't verified that name. Its tokens go to
<code>{html.escape(redirect.netloc)}</code>.</p>
{'<p class="warn">This sends tokens to a program on your own computer. Approve only if you just started this yourself.</p>' if loopback else ''}
<form method="post" action="/oauth/consent">
 <input type="hidden" name="request" value="{html.escape(request_id)}">
 <input type="hidden" name="consent" value="{html.escape(consent)}">
 <div class="row"><button class="primary" type="submit" name="action" value="approve">Approve</button>
 <button type="submit" name="action" value="deny">Deny</button></div>
</form>""",
        )

    async def handle_consent(self, request: Request) -> Response:
        """POST /oauth/consent."""
        form = await request.form()
        request_id = str(form.get("request") or "")
        pending = self._load_request(request_id)
        if (
            not pending
            or not pending["consent"]
            or not hmac.compare_digest(str(form.get("consent") or ""), pending["consent"])
        ):
            return _page("Request expired", "<p>This connection request expired. Start again from Claude.</p>", 400)
        if form.get("action") != "approve":
            return self._deny_redirect(request_id, pending, "access_denied")

        self._q("DELETE FROM requests WHERE id = ?", (request_id,))
        params: AuthorizationParams = pending["params"]
        code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=time.time() + CODE_TTL,
            client_id=pending["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=pending["subject"],
        )
        self._q(
            "INSERT INTO codes (code_hash, data, expires_at) VALUES (?, ?, ?)",
            (_hash(code), auth_code.model_dump_json(), int(auth_code.expires_at)),
        )
        print(f"oauth: consent approved for {pending['username']} (client {pending['client_id']})")
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), status_code=302
        )

    def _deny_redirect(self, request_id: str, pending: dict, error: str) -> Response:
        self._q("DELETE FROM requests WHERE id = ?", (request_id,))
        params: AuthorizationParams = pending["params"]
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), error=error, state=params.state), status_code=302
        )

    # -------------------------------------------------------------- codes
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        rows = self._q(
            "SELECT data FROM codes WHERE code_hash = ? AND expires_at > ?", (_hash(authorization_code), int(time.time()))
        )
        if not rows:
            return None
        code = AuthorizationCode.model_validate_json(rows[0][0])
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:  # single use, even under concurrent redemption
            gone = self._db.execute("DELETE FROM codes WHERE code_hash = ?", (_hash(authorization_code.code),)).rowcount
        if not gone:
            raise TokenError(error="invalid_grant", error_description="authorization code already used")
        return self._issue(client.client_id, authorization_code.subject, authorization_code.scopes, authorization_code.resource)

    # ------------------------------------------------------------- tokens
    def _issue(self, client_id: str, subject: str | None, scopes: list[str], resource: str | None) -> OAuthToken:
        grant = secrets.token_urlsafe(12)
        access, refresh = f"s1a_{secrets.token_urlsafe(32)}", f"s1r_{secrets.token_urlsafe(32)}"
        now = int(time.time())
        for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            self._q(
                "INSERT INTO tokens (token_hash, kind, grant_id, client_id, subject, scopes, resource, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_hash(token), kind, grant, client_id, subject, " ".join(scopes), resource, now + ttl),
            )
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes)
        )

    def _load_token(self, token: str, kind: str):
        rows = self._q(
            "SELECT client_id, subject, scopes, resource, expires_at FROM tokens"
            " WHERE token_hash = ? AND kind = ? AND expires_at > ?",
            (_hash(token), kind, int(time.time())),
        )
        return rows[0] if rows else None

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self._load_token(refresh_token, "refresh")
        if not row or row[0] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=row[0], subject=row[1], scopes=row[2].split(), resource=row[3], expires_at=row[4]
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        # Rotate: the old grant (its access and refresh token) ends here.
        rows = self._q("SELECT grant_id FROM tokens WHERE token_hash = ?", (_hash(refresh_token.token),))
        if not rows:
            raise TokenError(error="invalid_grant", error_description="refresh token already used")
        self._q("DELETE FROM tokens WHERE grant_id = ?", (rows[0][0],))
        return self._issue(client.client_id, refresh_token.subject, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.static_token and hmac.compare_digest(token.encode(), self.static_token.encode()):
            return AccessToken(token=token, client_id=STATIC_CLIENT_ID, scopes=[SCOPE])
        row = self._load_token(token, "access")
        if not row:
            return None
        return AccessToken(
            token=token, client_id=row[0], subject=row[1], scopes=row[2].split(), resource=row[3], expires_at=row[4]
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        rows = self._q("SELECT grant_id FROM tokens WHERE token_hash = ?", (_hash(token.token),))
        if rows:
            self._q("DELETE FROM tokens WHERE grant_id = ?", (rows[0][0],))
