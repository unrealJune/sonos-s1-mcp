"""Checks the access tokens Claude brings to /mcp. Authentik issues every one of them.

  claude.ai --login, consent, tokens--> Authentik
  claude.ai --Bearer <JWT>------------> this server (signature, issuer, client, scope, group)

This server has no token endpoint, signing key, or client registration. Claude
and Claude Code are registered in Authentik under the client IDs Anthropic
publishes. Those entries can be shared between MCP servers, so a genuine token
may still be meant for another one: the scope and the group are checked on
every request, and that is what keeps such a token out.
"""

from __future__ import annotations

import asyncio
import json

import jwt
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.types import ASGIApp, Receive, Scope, Send

SCOPE = "sonos"
CLAUDE_CLIENT_IDS = [
    "https://claude.ai/oauth/mcp-oauth-client-metadata",
    "https://claude.ai/oauth/claude-code-client-metadata",
]
# Public-key signatures only, so no shared secret can ever stand in for a key.
ALGORITHMS = ["RS256", "ES256"]
LEEWAY = 30


class TokenChecker:
    """mcp's TokenVerifier: turns a valid JWT into an AccessToken, anything else into None (a 401)."""

    def __init__(self, *, issuer: str, jwks_url: str, client_ids: list[str]) -> None:
        self.issuer = issuer
        self.client_ids = client_ids
        # Caches the published keys, and limits refetching when unknown key IDs turn up.
        self.keys = jwt.PyJWKClient(jwks_url, lifespan=60 * 60, timeout=10)

    async def verify_token(self, token: str) -> AccessToken | None:
        return await asyncio.to_thread(self._check, token)  # fetching the keys blocks

    def _check(self, token: str) -> AccessToken | None:
        try:
            claims = jwt.decode(
                token,
                self.keys.get_signing_key_from_jwt(token),
                algorithms=ALGORITHMS,
                audience=self.client_ids,
                issuer=self.issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError as e:
            print(f"auth: {e}")
            return None
        except (jwt.PyJWTError, ValueError):
            return None
        if not claims["sub"]:
            return None
        aud = claims["aud"]
        scope = claims.get("scope")
        return AccessToken(
            token=token,
            client_id=aud if isinstance(aud, str) else aud[0],
            # An ID token has no scope, so the SDK's scope check refuses it.
            scopes=scope.split() if isinstance(scope, str) else [],
            expires_at=int(claims["exp"]) + LEEWAY,
            subject=claims["sub"],
            claims=claims,
        )


class RequireGroup:
    """Refuses signed-in people who aren't in an allowed group. Runs after the SDK's authentication.

    A plain 403 with no OAuth challenge: signing in again can't fix this, so
    clients shouldn't be told to try. Authentik keeps refreshing tokens for
    someone taken out of the group, and this check is what stops them.
    """

    def __init__(self, app: ASGIApp, groups: list[str]) -> None:
        self.app = app
        self.groups = set(groups)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        user = scope.get("user")
        if isinstance(user, AuthenticatedUser):
            groups = (user.access_token.claims or {}).get("groups")
            if not isinstance(groups, list) or not any(isinstance(g, str) and g in self.groups for g in groups):
                body = json.dumps({"error": "access_denied", "error_description": "Not in an allowed group"}).encode()
                await send({"type": "http.response.start", "status": 403, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
