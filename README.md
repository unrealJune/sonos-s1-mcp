# sonos-s1-mcp

A self-hosted remote MCP connector for **Sonos S1** systems. The official Sonos connector works through the Sonos cloud, and that cloud only supports S2. This server talks to your speakers directly over the local UPnP API (via [SoCo](https://github.com/SoCo/SoCo)), so it has to run on the same LAN as your speakers.

It exposes ten broad tools rather than one per action, so it costs an agent little context:

| Tool | What it does |
|---|---|
| `get_system` | Every group (what's playing, volume), player, and alarm; or, for one room, track, volumes, play modes, and sleep timer |
| `play` | Play a Sonos Favorite, a Sonos playlist, Spotify links/URIs, or a queue position; or resume. Replace, play next, or add to end |
| `control` | Pause, resume, next, previous, seek; `room="all"` pauses the whole house |
| `set_volume` | Set or nudge volume and mute, for a group or a single room |
| `group_rooms` | Add rooms to a group, take them out, or group everything |
| `queue` | Show, remove from, or clear a group's queue |
| `find_music` | List Sonos Favorites or playlists, or search Spotify |
| `room_settings` | Shuffle, repeat, crossfade, sleep timer, EQ, night sound, speech enhancement, TV/line-in input |
| `spotify_account` | Link, check, or unlink *your own* Spotify account |
| `my_spotify` | Your top tracks/artists, recently played, current playback, Liked Songs, playlists, followed artists |

Speakers are addressed by room name (case-insensitive; a partial match works if only one room matches). Group actions accept any room in the group.

## Deploy

### Image

Multi-arch images (amd64, arm64) are published to GHCR:

- `ghcr.io/unrealjune/sonos-s1-mcp:edge` is rebuilt from `main` on every push and nightly.
- `ghcr.io/unrealjune/sonos-s1-mcp:X.Y.Z`, `:X.Y`, and `:latest` are built on every automatic release (see Development).

### Helm (Kubernetes)

The chart is published as an OCI artifact on every release, with chart version = app version = image tag:

```bash
helm install sonos oci://ghcr.io/unrealjune/charts/sonos-s1-mcp --version 0.2.0 \
  --set hostNetwork=true \
  --set publicUrl=https://sonos.example.com \
  --set auth.issuer=https://auth.example.com/ \
  --set auth.jwksUrl=https://auth.example.com/application/o/claude/jwks/ \
  --set 'auth.allowedGroups={sonos-users}' \
  --set existingSecret=sonos-s1-mcp   # Spotify keys (optional)
```

Discovery needs the pod on the speakers' network. Use `hostNetwork=true`, or set `sonos.hosts` to a speaker IP the pod can route to. See [`values.yaml`](charts/sonos-s1-mcp/values.yaml) for ingress and other options.

### Docker Compose

```bash
cp .env.example .env   # fill it in (see below)
docker compose up -d --build
curl localhost:8080/healthz
```

Compose uses `network_mode: host` so that SSDP discovery can find the speakers. If you set `SONOS_HOSTS` to a speaker IP, you can drop host networking and publish port 8080 instead. Giving the speakers DHCP reservations is a good idea either way.

## Expose it over HTTPS

claude.ai calls custom connectors from Anthropic's servers, so the endpoint must be reachable from the public internet over TLS. Any of these work: a Cloudflare Tunnel, Tailscale Funnel, or your existing reverse proxy pointing `https://sonos.example.com` → `http://<host>:8080`.

**Don't put Authentik forward-auth or an outpost in front of `/mcp`.** The server checks bearer tokens itself. A login redirect in front of it breaks the MCP client.

## Auth: tokens from Authentik

Authentik signs people in and issues Claude's tokens. This server only checks them: it has no token endpoint and no client registration.

```
claude.ai ──login, consent──▶ Authentik ──tokens──▶ claude.ai
claude.ai ──Bearer token────▶ sonos-s1-mcp   checks signature, issuer, client, scope, group
```

Only **Claude** and **Claude Code** can connect. They identify themselves with client IDs that Anthropic publishes, and each has to exist in Authentik:

1. **In Authentik**, create a scope mapping named `sonos` that returns the person's groups: `return {"groups": [g.name for g in request.user.groups.all()]}`.
2. Create two **public** OAuth2 providers with **global** issuer mode, an RS256 signing key, the `authorization_code` and `refresh_token` grants, and the `sonos` and `offline_access` scopes. Give each an application, and bind the groups that may sign in.

   | Client ID | Redirect URI |
   |---|---|
   | `https://claude.ai/oauth/mcp-oauth-client-metadata` | `https://claude.ai/api/mcp/auth_callback` (strict) |
   | `https://claude.ai/oauth/claude-code-client-metadata` | `http://(localhost\|127\.0\.0\.1):[0-9]{1,5}/callback` (regex) |

   Authentik allows each client ID once, so all your MCP servers share these two. Each server needs its own scope.
3. **Serve `/.well-known/oauth-authorization-server` on Authentik's host.** Claude uses those client IDs only when it finds `"client_id_metadata_document_supported": true` and `"token_endpoint_auth_methods_supported": ["none"]` there, and [Authentik doesn't publish that yet](https://github.com/goauthentik/authentik/issues/27431). A static JSON file that points at Authentik's own endpoints is enough.
4. **Configure the server**: set `PUBLIC_URL`, `MCP_AUTH_ISSUER`, `MCP_AUTH_JWKS_URL`, and `MCP_AUTH_ALLOWED_GROUPS`.
5. **In Claude**, go to Settings → Connectors → Add custom connector and enter `https://sonos.example.com/mcp`. For Claude Code:

   ```bash
   claude mcp add --transport http sonos-s1 https://sonos.example.com/mcp
   ```

The group is checked on every request. Authentik puts the current groups in each new token, so someone removed from the group loses access when their token runs out.

**Upgrading from 0.4 or earlier:** `OIDC_*` and `ALLOWED_REDIRECT_HOSTS` (`oidc.*` in the chart) are gone, and the server won't start with only those set. Everyone reconnects once. You can delete `oauth.db`.

### Static-token mode

With `MCP_AUTH_ISSUER` unset, the server accepts one shared secret instead: `MCP_AUTH_TOKEN`, sent as `Authorization: Bearer …` or `?token=…`. With `MCP_AUTH_ISSUER` set, that token is ignored.

## Spotify

Playback goes through the Spotify account that's **linked in your Sonos S1 app**. `play` (with `spotify=[...]`) accepts `spotify:` URIs and `open.spotify.com` links for tracks, albums, playlists, and artists (artists play their top tracks). It can replace the queue, play next, or add to the end. Spotify items saved as Sonos Favorites also work through `play` with `favorite=`.

Spotify search (`find_music` with `source="spotify"`) uses the Spotify Web API through the client-credentials flow, so it needs only an app key and no Spotify login:

1. Sign in at <https://developer.spotify.com/dashboard> with any Spotify account and click **Create app**.
2. Enter any name and description. For the redirect URI, enter any valid URL such as `https://localhost/callback`; it's never used. Under APIs, tick **Web API**, accept the terms, and save.
3. Open the app's **Settings** and copy the **Client ID**. Then click **View client secret** and copy that too.
4. Set `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET`. With the Helm chart, put them in a Secret referenced from `extraEnvFrom`.

Without those keys, you can still paste Spotify links into `play`.

### Your listening (optional)

`my_spotify` shows Claude your Spotify listening: top tracks and artists over 4 weeks, 6 months or all time (the 4-week list is the closest the API gets to On Repeat, which Spotify doesn't expose), recently played, current playback, Liked Songs, playlists, and followed artists. `play` queues any of those on the speakers. Access is read-only.

**Everyone in the house links their own account.** Each Authentik login is a separate person, so your Claude sees your listening and theirs sees theirs. Your link is the same from Claude and Claude Code. To add someone, give them an Authentik login in an allowed group; they add the connector in their own claude.ai and ask Claude to connect their Spotify.

1. In the Spotify app's **Settings**, add the redirect URI `<PUBLIC_URL>/spotify/callback`, e.g. `https://sonos.example.com/spotify/callback`.
2. While the app is in development mode, only accounts listed under **User Management** can link (the app owner's own account is allowed already). Add each household member's Spotify email there.
3. Ask Claude to connect your Spotify. `spotify_account` returns a one-time login link, valid for 15 minutes, tied to whoever asked. Open it and approve.

Refresh tokens are stored in `DATA_DIR/spotify_users.json`, so keep `DATA_DIR` on a persistent volume. A `spotify_user.json` from an older version (one link for the whole server) is moved to the static-token owner on startup; people who sign in through Authentik link again. To unlink, ask Claude to disconnect your Spotify, and remove the app at <https://www.spotify.com/account/apps/>.

## Development

- `scripts/smoke.sh <image>` checks health, 401s, and tool listing, then the token checks (`tests/auth_e2e.py`) against a fake Authentik (`tests/fake_authentik.py`): signature, issuer, client, expiry, scope, and group. Last come Spotify account links for two people (`tests/spotify_e2e.py`) against a fake Spotify. CI runs it on every PR.
- Dependabot opens weekly PRs for pip, the Docker base image, and GitHub Actions. Every update (patch, minor, and major) gets auto-merge, and it merges only after the required `ci-ok` check passes. An hourly sweep re-arms any PR that GitHub dropped auto-merge on.
- Auto-merging GitHub Actions bumps needs an `AUTOMERGE_TOKEN` secret, because the built-in token can't merge workflow-file changes. Create a fine-grained PAT scoped to this repo with **Contents**, **Pull requests**, and **Workflows** set to read/write. Add it as both an Actions secret and a Dependabot secret.
- **Releases are automatic.** Every push to `main` that changes something shippable gets the next version from [`scripts/next-version.sh`](scripts/next-version.sh): `feat:` bumps the minor version, `type!:` or `BREAKING CHANGE` bumps the major version (the minor while on 0.x), and anything else (fixes, Dependabot bumps) bumps the patch. The run tags `vX.Y.Z`, creates a GitHub release, and publishes the image and chart. Changes only to CI, docs, or scripts don't release. A nightly run picks up merges that didn't trigger `push`.

## Caveats

- Verified against a live S1 household (stereo pair, sub, Play:3, Connect).
- Spotify share-link playback depends on SoCo matching your linked Spotify account. If adding to the queue fails with a UPnP error 800, check that Spotify is linked in the S1 app and try updating SoCo.
