# sonos-s1-mcp

A self-hosted remote MCP connector for **Sonos S1** systems. The official Sonos connector works through the Sonos cloud, and that cloud only supports S2. This server talks to your speakers directly over the local UPnP API (via [SoCo](https://github.com/SoCo/SoCo)), so it has to run on the same LAN as your speakers.

Tool names follow the official connector's where possible (`get_households_and_groups_and_players`, `get_now_playing`, `adjust_group_volume`, `add_players_to_group`, …). There are 40 tools in total:

| Area | Tools |
|---|---|
| System | `get_households_and_groups_and_players`, `get_now_playing` |
| Playback | `play`, `pause`, `pause_all`, `skip_to_next_track`, `skip_to_previous_track`, `seek`, `get_play_modes`, `set_play_modes` |
| Volume | `get/set/adjust_player_volume`, `set_player_mute`, `get/set/adjust_group_volume`, `set_group_mute` |
| Grouping | `add_players_to_group`, `remove_players_from_group`, `group_all_players` |
| Library | `get_favorites`, `play_favorite`, `get_playlists`, `play_playlist`, `get_queue`, `play_from_queue`, `remove_from_queue`, `clear_queue` |
| Spotify | `search_spotify`, `play_spotify` |
| Home theater / sound | `switch_to_tv`, `switch_to_line_in`, `get/set_night_sound_and_speech_enhancement`, `get_eq`, `set_eq` |
| Misc | `get_sleep_timer`, `set_sleep_timer`, `list_alarms` |

Speakers are addressed by room name (case-insensitive; a partial match works if only one room matches). Group actions accept any room in the group.

## Deploy

### Image

Multi-arch images (amd64, arm64) are published to GHCR:

- `ghcr.io/unrealjune/sonos-s1-mcp:edge` is rebuilt from `main` on every push and nightly.
- `ghcr.io/unrealjune/sonos-s1-mcp:X.Y.Z`, `:X.Y`, and `:latest` are built on every automatic release (see Development).

### Helm (Kubernetes)

The chart is published as an OCI artifact on every release, with chart version = app version = image tag:

```bash
helm install sonos oci://ghcr.io/unrealjune/charts/sonos-s1-mcp --version 0.1.0 \
  --set hostNetwork=true \
  --set publicUrl=https://sonos.example.com \
  --set authentik.issuer=https://auth.example.com/application/o/sonos-s1 \
  --set authentik.clientId=<client-id> \
  --set existingSecret=sonos-s1-mcp   # holds SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET / MCP_AUTH_TOKEN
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

**Don't put Authentik forward-auth or an outpost in front of `/mcp`.** The server does its own OAuth bearer validation. A login redirect in front of it breaks the MCP client.

## Authentik OAuth

The server acts as an OAuth *resource server*. It advertises Authentik as its authorization server at `/.well-known/oauth-protected-resource/mcp` and checks Authentik-signed JWTs against Authentik's JWKS.

1. **Authentik → Applications → Providers → Create → OAuth2/OpenID Provider**
   - Client type: **Confidential**
   - Redirect URIs (strict): `https://claude.ai/api/mcp/auth_callback`
   - Signing key: choose one (this is required, because access tokens must be signed JWTs)
   - Scopes: `openid`, `profile`, `email`, `offline_access` (for refresh tokens)
2. **Applications → Create.** Use slug `sonos-s1` and attach the provider. To limit access to your own household, bind a group or user policy to the application.
3. In `.env`, set:
   ```
   PUBLIC_URL=https://sonos.example.com
   AUTHENTIK_ISSUER=https://auth.example.com/application/o/sonos-s1
   AUTHENTIK_CLIENT_ID=<client id from step 1>
   ```
4. **claude.ai → Settings → Connectors → Add custom connector**
   - URL: `https://sonos.example.com/mcp`
   - Advanced settings: paste the Authentik **Client ID** and **Client Secret**. Authentik doesn't support dynamic client registration, so these fields are required.
   - Click Connect. You'll be sent to Authentik to log in, then back to Claude.

For **Claude Code** or other clients, you can also set `MCP_AUTH_TOKEN`. It's accepted as a static bearer token alongside OAuth:

```bash
claude mcp add --transport http sonos-s1 https://sonos.example.com/mcp --header "Authorization: Bearer $MCP_AUTH_TOKEN"
```

If `AUTHENTIK_ISSUER` is unset, the server runs in static-token-only mode and accepts `Authorization: Bearer …` or `?token=…`.

## Spotify

Playback goes through the Spotify account that's **linked in your Sonos S1 app**. `play_spotify` accepts `spotify:` URIs and `open.spotify.com` links for tracks, albums, playlists, and artists (artists play their top tracks). It can replace the queue, play next, or add to the end. Spotify items saved as Sonos Favorites also work through `play_favorite`.

`search_spotify` uses the Spotify Web API. Create an app at <https://developer.spotify.com/dashboard> and set `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`. It only uses the client-credentials flow, so no Spotify user login is involved. Without those keys, you can still paste links into `play_spotify`.

## Development

- `scripts/smoke.sh <image>` checks health, 401s, OAuth metadata, and tool listing. CI runs it on every PR.
- Dependabot opens weekly PRs for pip, the Docker base image, and GitHub Actions. Every update (patch, minor, and major) gets auto-merge, and it merges only after the required `ci-ok` check passes. An hourly sweep re-arms any PR that GitHub dropped auto-merge on.
- Auto-merging GitHub Actions bumps needs an `AUTOMERGE_TOKEN` secret, because the built-in token can't merge workflow-file changes. Create a fine-grained PAT scoped to this repo with **Contents**, **Pull requests**, and **Workflows** set to read/write. Add it as both an Actions secret and a Dependabot secret.
- **Releases are automatic.** Every push to `main` that changes something shippable gets the next version from [`scripts/next-version.sh`](scripts/next-version.sh): `feat:` bumps the minor version, `type!:` or `BREAKING CHANGE` bumps the major version (the minor while on 0.x), and anything else (fixes, Dependabot bumps) bumps the patch. The run tags `vX.Y.Z`, creates a GitHub release, and publishes the image and chart. Changes only to CI, docs, or scripts don't release. A nightly run picks up merges that didn't trigger `push`.

## Caveats

- So far it has been tested only for startup, auth, OAuth metadata, and tool listing. It has **not** been tested against real S1 speakers or a live Authentik yet. Expect a round of fixes the first time you run it at home.
- Some MCP clients look up OAuth metadata at `https://auth.example.com/.well-known/oauth-authorization-server/application/o/sonos-s1/` (RFC 8414 path insertion), and Authentik doesn't serve that path. If claude.ai can't find the authorization server, add a rewrite on your proxy from that path to `/application/o/sonos-s1/.well-known/openid-configuration`.
- Spotify share-link playback depends on SoCo matching your linked Spotify account. If adding to the queue fails with a UPnP error 800, check that Spotify is linked in the S1 app and try updating SoCo.
