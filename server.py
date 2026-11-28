"""Sonos S1 MCP server.

A self-hosted remote MCP connector that controls a Sonos S1 system over the
local UPnP API (via SoCo). Tool names mirror the official Sonos connector where
it makes sense, so prompts carry over.

Must run on the same LAN as the speakers. Expose it to Claude through an HTTPS
tunnel (Cloudflare Tunnel, Tailscale Funnel, reverse proxy) — see README.md.
"""

from __future__ import annotations

import functools
import hmac
import os
import threading
import time
from typing import Literal

import httpx
import soco
from soco import SoCo
from soco.music_library import MusicLibrary
from soco.plugins.sharelink import ShareLinkPlugin
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from oauth import SCOPE, OIDCAuthServer
from spotify_user import SpotifyUser

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")
SONOS_HOSTS = [h.strip() for h in os.environ.get("SONOS_HOSTS", "").split(",") if h.strip()]
DISCOVERY_TIMEOUT = int(os.environ.get("SONOS_DISCOVERY_TIMEOUT", "5"))
CACHE_TTL = int(os.environ.get("SONOS_CACHE_TTL", "300"))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))

# OAuth: this server is its own authorization server (with dynamic client
# registration, which claude.ai needs) and delegates login to an OIDC provider
# such as Authentik. See oauth.py.
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # e.g. https://sonos.example.com
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "")  # e.g. https://auth.example.com/application/o/sonos-s1/
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_ALLOWED_GROUPS = [g.strip() for g in os.environ.get("OIDC_ALLOWED_GROUPS", "").split(",") if g.strip()]
ALLOWED_REDIRECT_HOSTS = [
    h.strip()
    for h in os.environ.get("ALLOWED_REDIRECT_HOSTS", "claude.ai,claude.com,localhost,127.0.0.1").split(",")
    if h.strip()
]
DATA_DIR = os.environ.get("DATA_DIR", "/data")

# Spotify Web API app credentials (search only; playback goes through Sonos).
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_MARKET = os.environ.get("SPOTIFY_MARKET", "US")
# Overridable for tests only.
SPOTIFY_ACCOUNTS_URL = os.environ.get("SPOTIFY_ACCOUNTS_URL", "https://accounts.spotify.com").rstrip("/")
SPOTIFY_API_URL = os.environ.get("SPOTIFY_API_URL", "https://api.spotify.com/v1").rstrip("/")

oauth: OIDCAuthServer | None = None
_auth_kwargs = {}
if OIDC_ISSUER:
    missing = [n for n in ("PUBLIC_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET") if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"OIDC_ISSUER is set but {', '.join(missing)} missing")
    oauth = OIDCAuthServer(
        public_url=PUBLIC_URL,
        db_path=f"{DATA_DIR}/oauth.db",
        oidc_issuer=OIDC_ISSUER,
        oidc_client_id=OIDC_CLIENT_ID,
        oidc_client_secret=OIDC_CLIENT_SECRET,
        allowed_groups=OIDC_ALLOWED_GROUPS,
        allowed_redirect_hosts=ALLOWED_REDIRECT_HOSTS,
        static_token=AUTH_TOKEN,
    )
    _auth_kwargs = dict(
        auth_server_provider=oauth,
        auth=AuthSettings(
            issuer_url=PUBLIC_URL,
            resource_server_url=f"{PUBLIC_URL}/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
            # Every token here is issued by this server for this server, and
            # clients may omit the optional `resource` parameter.
            validate_token_resource=False,
        ),
    )

mcp = MCPServer(
    "sonos-s1",
    instructions=(
        "Controls a Sonos S1 system on the user's home network. Players are addressed "
        "by room name (case-insensitive). Group-level actions (play, pause, favorites, "
        "queue) accept any room in the group and act on the whole group. Call "
        "get_households_and_groups_and_players first if unsure of room names."
    ),
    version=os.environ.get("APP_VERSION", "dev"),
    **_auth_kwargs,
)

def tool():
    """Register a tool whose exceptions reach the model as readable errors.

    mcp 2.x replaces unexpected exception text with a generic message; our
    errors (unknown room, missing favorite, UPnP failures) are meant for the
    model, so re-raise them as ToolError.
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ToolError:
                raise
            except Exception as e:
                raise ToolError(str(e) or type(e).__name__) from e

        mcp.tool()(wrapper)
        return fn  # keep the raw function callable from other tools

    return decorator


# --------------------------------------------------------------------------
# Discovery / lookup
# --------------------------------------------------------------------------
_lock = threading.Lock()
_zones: dict[str, SoCo] = {}
_zones_at = 0.0


def _discover() -> dict[str, SoCo]:
    found: set[SoCo] = set()
    for host in SONOS_HOSTS:
        try:
            found |= set(SoCo(host).visible_zones)
            break  # one reachable seed returns the whole topology
        except Exception:
            continue
    if not found:
        found = soco.discover(timeout=DISCOVERY_TIMEOUT, include_invisible=False) or set()
    if not found:
        raise RuntimeError(
            "No Sonos players found. Run with host networking, or set SONOS_HOSTS "
            "to one or more speaker IPs."
        )
    return {z.player_name.lower(): z for z in found}


def zones(refresh: bool = False) -> dict[str, SoCo]:
    global _zones, _zones_at
    with _lock:
        if refresh or not _zones or time.time() - _zones_at > CACHE_TTL:
            _zones = _discover()
            _zones_at = time.time()
        return _zones


def player(name: str) -> SoCo:
    key = name.strip().lower()
    z = zones()
    if key not in z:
        z = zones(refresh=True)
    if key in z:
        return z[key]
    matches = [v for k, v in z.items() if key in k]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Unknown player '{name}'. Known players: {', '.join(sorted(v.player_name for v in z.values()))}")


def coordinator(name: str) -> SoCo:
    return player(name).group.coordinator


def _label(g) -> str:
    """Group name without repeats: SoCo's label lists each speaker in a stereo
    pair or home-theater set, so a pair reads "Room, Room"."""
    names = [g.coordinator.player_name] + sorted(m.player_name for m in g.members)
    return ", ".join(dict.fromkeys(names))


def _group_desc(g) -> dict:
    return {
        "group": _label(g),
        "coordinator": g.coordinator.player_name,
        "players": sorted({m.player_name for m in g.members if m.is_visible}),
    }


# --------------------------------------------------------------------------
# Discovery tools
# --------------------------------------------------------------------------
@tool()
def get_households_and_groups_and_players(refresh: bool = False) -> dict:
    """List every group and player in the Sonos S1 system. Set refresh=true to re-scan the network."""
    z = zones(refresh=refresh)
    any_zone = next(iter(z.values()))
    groups = [_group_desc(g) for g in any_zone.all_groups if g.coordinator.is_visible]
    players = [
        {"name": p.player_name, "ip": p.ip_address, "model": p.get_speaker_info().get("model_name")}
        for p in sorted(z.values(), key=lambda p: p.player_name)
    ]
    return {"system": "S1", "groups": groups, "players": players}


@tool()
def get_now_playing(player_name: str) -> dict:
    """What is playing on the group containing this player: track, artist, album, position, and play state."""
    c = coordinator(player_name)
    track = c.get_current_track_info()
    transport = c.get_current_transport_info()
    media = c.get_current_media_info()
    return {
        "group": _label(c.group),
        "state": transport.get("current_transport_state"),
        "title": track.get("title"),
        "artist": track.get("artist"),
        "album": track.get("album"),
        "position": track.get("position"),
        "duration": track.get("duration"),
        "album_art": track.get("album_art"),
        "station": media.get("channel") or None,
        "play_mode": c.play_mode,
    }


# --------------------------------------------------------------------------
# Playback
# --------------------------------------------------------------------------
@tool()
def play(player_name: str) -> str:
    """Resume playback on the group containing this player."""
    c = coordinator(player_name)
    c.play()
    return f"Playing in {_label(c.group)}"


@tool()
def pause(player_name: str) -> str:
    """Pause playback on the group containing this player."""
    c = coordinator(player_name)
    try:
        c.pause()
    except Exception:
        c.stop()  # some radio streams can't pause
    return f"Paused {_label(c.group)}"


@tool()
def pause_all() -> str:
    """Pause every group in the house."""
    any_zone = next(iter(zones().values()))
    for g in any_zone.all_groups:
        try:
            g.coordinator.pause()
        except Exception:
            pass
    return "Paused all groups"


@tool()
def skip_to_next_track(player_name: str) -> str:
    """Skip to the next track on the group containing this player."""
    coordinator(player_name).next()
    return "Skipped forward"


@tool()
def skip_to_previous_track(player_name: str) -> str:
    """Go back to the previous track on the group containing this player."""
    coordinator(player_name).previous()
    return "Skipped back"


@tool()
def seek(player_name: str, position: str) -> str:
    """Seek within the current track. position is H:MM:SS, e.g. 0:01:30."""
    coordinator(player_name).seek(position)
    return f"Seeked to {position}"


@tool()
def get_play_modes(player_name: str) -> dict:
    """Get shuffle, repeat, and crossfade for the group containing this player."""
    c = coordinator(player_name)
    return {"shuffle": c.shuffle, "repeat": c.repeat, "crossfade": c.cross_fade}


@tool()
def set_play_modes(
    player_name: str,
    shuffle: bool | None = None,
    repeat: Literal["off", "all", "one"] | None = None,
    crossfade: bool | None = None,
) -> dict:
    """Set shuffle, repeat ('off' | 'all' | 'one'), and/or crossfade for the group. Omitted values are unchanged."""
    c = coordinator(player_name)
    if shuffle is not None:
        c.shuffle = shuffle
    if repeat is not None:
        c.repeat = {"off": False, "all": True, "one": "ONE"}[repeat]
    if crossfade is not None:
        c.cross_fade = crossfade
    return get_play_modes(player_name)


# --------------------------------------------------------------------------
# Volume
# --------------------------------------------------------------------------
@tool()
def get_player_volume(player_name: str) -> dict:
    """Get one player's volume (0-100) and mute state."""
    p = player(player_name)
    return {"player": p.player_name, "volume": p.volume, "muted": p.mute}


@tool()
def set_player_volume(player_name: str, volume: int) -> dict:
    """Set one player's volume to an absolute level 0-100."""
    p = player(player_name)
    p.volume = max(0, min(100, volume))
    return get_player_volume(player_name)


@tool()
def adjust_player_volume(player_name: str, delta: int) -> dict:
    """Change one player's volume by delta (e.g. +5 or -10)."""
    p = player(player_name)
    p.set_relative_volume(delta)
    return get_player_volume(player_name)


@tool()
def set_player_mute(player_name: str, muted: bool) -> dict:
    """Mute or unmute one player."""
    player(player_name).mute = muted
    return get_player_volume(player_name)


@tool()
def get_group_volume(player_name: str) -> dict:
    """Get the group volume (0-100) and mute state for the group containing this player."""
    g = player(player_name).group
    return {"group": _label(g), "volume": g.volume, "muted": g.mute}


@tool()
def set_group_volume(player_name: str, volume: int) -> dict:
    """Set the group volume (0-100), keeping relative levels between rooms."""
    g = player(player_name).group
    g.volume = max(0, min(100, volume))
    return get_group_volume(player_name)


@tool()
def adjust_group_volume(player_name: str, delta: int) -> dict:
    """Change the group volume by delta (e.g. +5 or -10)."""
    g = player(player_name).group
    g.set_relative_volume(delta)
    return get_group_volume(player_name)


@tool()
def set_group_mute(player_name: str, muted: bool) -> dict:
    """Mute or unmute the whole group containing this player."""
    g = player(player_name).group
    g.mute = muted
    return get_group_volume(player_name)


# --------------------------------------------------------------------------
# Grouping
# --------------------------------------------------------------------------
@tool()
def add_players_to_group(target_player: str, players_to_add: list[str]) -> dict:
    """Join players_to_add into the group that target_player is in."""
    c = coordinator(target_player)
    for name in players_to_add:
        p = player(name)
        if p.uid != c.uid:
            p.join(c)
    time.sleep(1)
    return _group_desc(player(target_player).group)


@tool()
def remove_players_from_group(players: list[str]) -> str:
    """Take the given players out of their groups so each plays on its own."""
    for name in players:
        player(name).unjoin()
    return f"Ungrouped: {', '.join(players)}"


@tool()
def group_all_players(target_player: str) -> dict:
    """Party mode: join every player in the house into target_player's group."""
    player(target_player).partymode()
    time.sleep(1)
    return _group_desc(player(target_player).group)


# --------------------------------------------------------------------------
# Favorites, playlists, queue
# --------------------------------------------------------------------------
def _favorites(c: SoCo):
    return list(MusicLibrary(c).get_sonos_favorites(complete_result=True))


@tool()
def get_favorites(player_name: str | None = None) -> dict:
    """List the household's Sonos Favorites by title."""
    c = player(player_name) if player_name else next(iter(zones().values()))
    return {"favorites": [f.title for f in _favorites(c)]}


@tool()
def play_favorite(player_name: str, favorite: str) -> str:
    """Play a Sonos Favorite (by title, case-insensitive, partial match ok) on the group containing this player."""
    c = coordinator(player_name)
    favs = _favorites(c)
    key = favorite.lower()
    match = next((f for f in favs if f.title.lower() == key), None) or next(
        (f for f in favs if key in f.title.lower()), None
    )
    if not match:
        raise ValueError(f"No favorite matching '{favorite}'. Favorites: {', '.join(f.title for f in favs)}")
    try:
        c.play_uri(match.get_uri(), match.resource_meta_data, title=match.title)
    except Exception:
        # Containers (albums, playlists) must go through the queue.
        c.clear_queue()
        c.add_to_queue(match.reference)
        c.play_from_queue(0)
    return f"Playing '{match.title}' in {_label(c.group)}"


@tool()
def get_playlists() -> dict:
    """List Sonos playlists saved in the S1 system."""
    any_zone = next(iter(zones().values()))
    return {"playlists": [p.title for p in any_zone.get_sonos_playlists(complete_result=True)]}


@tool()
def play_playlist(player_name: str, playlist: str, shuffle: bool = False) -> str:
    """Replace the queue with a saved Sonos playlist and play it."""
    c = coordinator(player_name)
    pls = c.get_sonos_playlists(complete_result=True)
    key = playlist.lower()
    match = next((p for p in pls if p.title.lower() == key), None) or next(
        (p for p in pls if key in p.title.lower()), None
    )
    if not match:
        raise ValueError(f"No playlist matching '{playlist}'. Playlists: {', '.join(p.title for p in pls)}")
    c.clear_queue()
    c.add_to_queue(match)
    c.shuffle = shuffle
    c.play_from_queue(0)
    return f"Playing playlist '{match.title}' in {_label(c.group)}"


@tool()
def get_queue(player_name: str, limit: int = 50) -> dict:
    """Show the play queue for the group containing this player."""
    c = coordinator(player_name)
    return {"group": _label(c.group), "queue": [
        {"index": i, "title": t.title, "artist": getattr(t, "creator", None), "album": getattr(t, "album", None)}
        for i, t in enumerate(c.get_queue(max_items=limit))
    ]}


@tool()
def play_from_queue(player_name: str, index: int) -> str:
    """Start playing the queue at the given 0-based index."""
    coordinator(player_name).play_from_queue(index)
    return f"Playing queue item {index}"


@tool()
def remove_from_queue(player_name: str, index: int) -> str:
    """Remove the queue item at the given 0-based index."""
    coordinator(player_name).remove_from_queue(index)
    return f"Removed queue item {index}"


@tool()
def clear_queue(player_name: str) -> str:
    """Empty the play queue for the group containing this player."""
    coordinator(player_name).clear_queue()
    return "Queue cleared"


# --------------------------------------------------------------------------
# Inputs, sound settings, sleep timer, alarms
# --------------------------------------------------------------------------
@tool()
def switch_to_tv(player_name: str) -> str:
    """Switch a home theater player (Playbar, Beam, Playbase...) to its TV input."""
    p = player(player_name)
    p.switch_to_tv()
    return f"{p.player_name} switched to TV"


@tool()
def switch_to_line_in(player_name: str) -> str:
    """Switch to the line-in input of a player that has one (Play:5, Connect, Port...)."""
    p = player(player_name)
    p.switch_to_line_in()
    return f"{p.player_name} switched to line-in"


@tool()
def get_night_sound_and_speech_enhancement(player_name: str) -> dict:
    """Get night sound and speech enhancement on a home theater player."""
    p = player(player_name)
    return {"player": p.player_name, "night_sound": p.night_mode, "speech_enhancement": p.dialog_mode}


@tool()
def set_night_sound_and_speech_enhancement(
    player_name: str, night_sound: bool | None = None, speech_enhancement: bool | None = None
) -> dict:
    """Turn night sound and/or speech enhancement on or off on a home theater player."""
    p = player(player_name)
    if night_sound is not None:
        p.night_mode = night_sound
    if speech_enhancement is not None:
        p.dialog_mode = speech_enhancement
    return get_night_sound_and_speech_enhancement(player_name)


@tool()
def get_eq(player_name: str) -> dict:
    """Get bass, treble (-10..10) and loudness for a player."""
    p = player(player_name)
    return {"player": p.player_name, "bass": p.bass, "treble": p.treble, "loudness": p.loudness}


@tool()
def set_eq(player_name: str, bass: int | None = None, treble: int | None = None, loudness: bool | None = None) -> dict:
    """Set bass and/or treble (-10..10) and/or loudness for a player."""
    p = player(player_name)
    if bass is not None:
        p.bass = max(-10, min(10, bass))
    if treble is not None:
        p.treble = max(-10, min(10, treble))
    if loudness is not None:
        p.loudness = loudness
    return get_eq(player_name)


@tool()
def get_sleep_timer(player_name: str) -> dict:
    """Seconds remaining on the group's sleep timer (null if none)."""
    return {"seconds_remaining": coordinator(player_name).get_sleep_timer()}


@tool()
def set_sleep_timer(player_name: str, minutes: int | None) -> str:
    """Set the group's sleep timer in minutes, or null to cancel it."""
    c = coordinator(player_name)
    c.set_sleep_timer(minutes * 60 if minutes else None)
    return f"Sleep timer {'set to ' + str(minutes) + ' min' if minutes else 'cancelled'} for {_label(c.group)}"


@tool()
def list_alarms() -> dict:
    """List alarms configured in the S1 system."""
    from soco.alarms import get_alarms

    any_zone = next(iter(zones().values()))
    return {"alarms": [
        {
            "id": a.alarm_id,
            "room": a.zone.player_name,
            "time": a.start_time.strftime("%H:%M"),
            "recurrence": a.recurrence,
            "enabled": a.enabled,
            "volume": a.volume,
        }
        for a in get_alarms(any_zone)
    ]}


# --------------------------------------------------------------------------
# Spotify (uses the Spotify account linked in the Sonos S1 app)
# --------------------------------------------------------------------------
_sp_token: tuple[str, float] = ("", 0.0)


def _spotify_get(path: str, params: dict) -> dict:
    global _sp_token
    if not (SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET):
        raise RuntimeError("Spotify search needs SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")
    if time.time() > _sp_token[1] - 60:
        r = httpx.post(
            f"{SPOTIFY_ACCOUNTS_URL}/api/token",
            data={"grant_type": "client_credentials"},
            auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
            timeout=10,
        )
        r.raise_for_status()
        j = r.json()
        _sp_token = (j["access_token"], time.time() + j["expires_in"])
    r = httpx.get(
        f"{SPOTIFY_API_URL}/{path}",
        params=params,
        headers={"Authorization": f"Bearer {_sp_token[0]}"},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def _artists(item: dict) -> str:
    return ", ".join(a["name"] for a in item.get("artists", []))


@tool()
def search_spotify(
    query: str,
    type: Literal["track", "album", "artist", "playlist"] = "track",
    limit: int = 10,
) -> dict:
    """Search Spotify. Returns items with a spotify: URI to pass to play_spotify."""
    data = _spotify_get("search", {"q": query, "type": type, "limit": max(1, min(limit, 50)), "market": SPOTIFY_MARKET})
    out = []
    for item in data[f"{type}s"]["items"]:
        if not item:
            continue
        entry = {"name": item["name"], "uri": item["uri"]}
        if type in ("track", "album"):
            entry["artist"] = _artists(item)
        if type == "track":
            entry["album"] = item["album"]["name"]
        if type == "playlist":
            entry["owner"] = (item.get("owner") or {}).get("display_name")
        out.append(entry)
    return {"results": out}


@tool()
def play_spotify(
    player_name: str,
    uri: str,
    mode: Literal["replace", "play_next", "add_to_end"] = "replace",
) -> str:
    """Play a Spotify track, album, playlist, or artist (spotify: URI or open.spotify.com link) on the
    group containing this player. mode: 'replace' clears the queue and plays now, 'play_next' inserts
    after the current track, 'add_to_end' appends. Artists play their top tracks."""
    c = coordinator(player_name)
    share = ShareLinkPlugin(c)
    uris = [uri]
    if ":artist:" in uri or "/artist/" in uri:
        artist_id = uri.rstrip("/").split("/")[-1].split(":")[-1].split("?")[0]
        top = _spotify_get(f"artists/{artist_id}/top-tracks", {"market": SPOTIFY_MARKET})
        uris = [t["uri"] for t in top["tracks"]]
    elif not share.is_share_link(uri):
        raise ValueError(f"Not a Spotify link or URI: {uri}")

    if mode == "replace":
        c.clear_queue()
        for u in uris:
            share.add_share_link_to_queue(u)
        c.play_from_queue(0)
        return f"Playing {uri} in {_label(c.group)}"
    if mode == "play_next":
        cur = int(c.get_current_track_info().get("playlist_position") or 0)
        for i, u in enumerate(uris):
            share.add_share_link_to_queue(u, position=cur + 1 + i)
        return f"Queued {uri} to play next in {_label(c.group)}"
    for u in uris:
        share.add_share_link_to_queue(u)
    return f"Added {uri} to the end of the queue in {_label(c.group)}"


# --------------------------------------------------------------------------
# Your Spotify listening (read-only, needs a one-time account link)
# --------------------------------------------------------------------------
spotify_user = SpotifyUser(
    client_id=SPOTIFY_CLIENT_ID,
    client_secret=SPOTIFY_CLIENT_SECRET,
    public_url=PUBLIC_URL,
    data_dir=DATA_DIR,
    accounts_url=SPOTIFY_ACCOUNTS_URL,
    api_url=SPOTIFY_API_URL,
)
TimeRange = Literal["short_term", "medium_term", "long_term"]


def _track(t: dict) -> dict:
    return {"name": t["name"], "artist": _artists(t), "album": (t.get("album") or {}).get("name"), "uri": t["uri"]}


def _clamp(n: int, hi: int = 50) -> int:
    return max(1, min(n, hi))


@tool()
def connect_spotify_account(reconnect: bool = False) -> dict:
    """Link the user's Spotify account (read-only) so the listening tools work. Returns the current
    link, or a login URL the user must open in their browser; it expires after 15 minutes and works once.
    Pass reconnect=True to link a different account."""
    st = spotify_user.status()
    if st["connected"] and not reconnect:
        return {**st, "note": "Already connected. Pass reconnect=True to link a different account."}
    return {**st, "login_url": spotify_user.login_url(),
            "note": "Ask the user to open login_url and approve; then the listening tools work."}


@tool()
def disconnect_spotify_account() -> str:
    """Forget the linked Spotify account (deletes the stored token)."""
    spotify_user.disconnect()
    return "Spotify account disconnected. Remove the app's access at spotify.com/account/apps to revoke it fully."


@tool()
def get_my_top_tracks(time_range: TimeRange = "short_term", limit: int = 20) -> dict:
    """The user's most-played Spotify tracks. short_term ≈ last 4 weeks (closest to On Repeat),
    medium_term ≈ 6 months, long_term ≈ all time."""
    data = spotify_user.get("me/top/tracks", {"time_range": time_range, "limit": _clamp(limit)})
    return {"time_range": time_range, "tracks": [_track(t) for t in data["items"]]}


@tool()
def get_my_top_artists(time_range: TimeRange = "short_term", limit: int = 20) -> dict:
    """The user's most-played Spotify artists, with genres. short_term ≈ last 4 weeks,
    medium_term ≈ 6 months, long_term ≈ all time."""
    data = spotify_user.get("me/top/artists", {"time_range": time_range, "limit": _clamp(limit)})
    return {"time_range": time_range, "artists": [
        {"name": a["name"], "genres": a.get("genres", []), "uri": a["uri"]} for a in data["items"]]}


@tool()
def get_my_recently_played(limit: int = 30) -> dict:
    """Tracks the user recently played on Spotify (any device, newest first; up to 50).
    Plays through Sonos may not appear here."""
    data = spotify_user.get("me/player/recently-played", {"limit": _clamp(limit)})
    return {"tracks": [{**_track(i["track"]), "played_at": i["played_at"]} for i in data["items"]]}


@tool()
def get_my_spotify_playback() -> dict:
    """What the user is playing on Spotify right now (phone, computer, Connect devices), if anything.
    For the Sonos speakers use get_now_playing instead."""
    data = spotify_user.get("me/player", {"additional_types": "track,episode"})
    if not data or not data.get("item"):
        return {"playing": False}
    item = data["item"]
    out = {"playing": bool(data.get("is_playing")), "device": (data.get("device") or {}).get("name"),
           "progress_s": (data.get("progress_ms") or 0) // 1000, "shuffle": data.get("shuffle_state"),
           "repeat": data.get("repeat_state")}
    if item.get("type") == "track":
        out["track"] = _track(item)
    else:
        out["episode"] = {"name": item["name"], "show": (item.get("show") or {}).get("name"), "uri": item["uri"]}
    return out


@tool()
def get_my_liked_songs(limit: int = 30, offset: int = 0) -> dict:
    """The user's Liked Songs on Spotify, most recently liked first."""
    data = spotify_user.get("me/tracks", {"limit": _clamp(limit), "offset": max(0, offset), "market": SPOTIFY_MARKET})
    return {"total": data.get("total"), "tracks": [{**_track(i["track"]), "added_at": i["added_at"]}
                                                   for i in data["items"] if i.get("track")]}


@tool()
def get_my_spotify_playlists(limit: int = 50, offset: int = 0) -> dict:
    """Playlists in the user's Spotify library (their own and followed). Pass a uri to play_spotify."""
    data = spotify_user.get("me/playlists", {"limit": _clamp(limit), "offset": max(0, offset)})
    return {"total": data.get("total"), "playlists": [
        {"name": p["name"], "owner": (p.get("owner") or {}).get("display_name"), "uri": p["uri"],
         "tracks": (p.get("tracks") or p.get("items") or {}).get("total")}
        for p in data["items"] if p]}


@tool()
def get_my_followed_artists(limit: int = 50) -> dict:
    """Artists the user follows on Spotify."""
    data = spotify_user.get("me/following", {"type": "artist", "limit": _clamp(limit)})
    return {"artists": [{"name": a["name"], "genres": a.get("genres", []), "uri": a["uri"]}
                        for a in data["artists"]["items"]]}


@tool()
def play_spotify_tracks(
    player_name: str,
    uris: list[str],
    mode: Literal["replace", "play_next", "add_to_end"] = "replace",
) -> str:
    """Queue several Spotify tracks (spotify: URIs or links, e.g. from get_my_top_tracks) on the group
    containing this player, in order. mode works as in play_spotify. Up to 100 tracks."""
    if not uris:
        raise ValueError("uris is empty")
    uris = uris[:100]
    c = coordinator(player_name)
    share = ShareLinkPlugin(c)
    bad = [u for u in uris if not share.is_share_link(u)]
    if bad:
        raise ValueError(f"Not Spotify links or URIs: {bad[:3]}")
    if mode == "replace":
        c.clear_queue()
    pos = int(c.get_current_track_info().get("playlist_position") or 0) if mode == "play_next" else 0
    for i, u in enumerate(uris):
        if mode == "play_next":
            share.add_share_link_to_queue(u, position=pos + 1 + i)
        else:
            share.add_share_link_to_queue(u)
    if mode == "replace":
        c.play_from_queue(0)
        return f"Playing {len(uris)} tracks in {_label(c.group)}"
    return f"Queued {len(uris)} tracks ({mode}) in {_label(c.group)}"


# --------------------------------------------------------------------------
# HTTP app + auth
# --------------------------------------------------------------------------
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request):
    return PlainTextResponse("ok")


@mcp.custom_route("/spotify/callback", methods=["GET"])
async def spotify_callback(request: Request):
    return await spotify_user.handle_callback(request)


if oauth:

    @mcp.custom_route("/oauth/callback", methods=["GET"])
    async def oauth_callback(request: Request):
        return await oauth.handle_callback(request)

    @mcp.custom_route("/oauth/consent", methods=["POST"])
    async def oauth_consent(request: Request):
        return await oauth.handle_consent(request)


class TokenAuth(BaseHTTPMiddleware):
    """Static-token mode (used only when OIDC_ISSUER is unset). Accept `Authorization: Bearer <token>` or `?token=<token>`.

    claude.ai custom connectors can't send static headers, so the query-param
    form lets you paste a URL like https://sonos.example.com/mcp?token=...
    """

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/healthz":
            return PlainTextResponse("ok")
        if request.url.path == "/spotify/callback":  # guarded by its single-use state instead
            return await call_next(request)
        if AUTH_TOKEN:
            header = request.headers.get("authorization", "")
            supplied = header[7:] if header.lower().startswith("bearer ") else request.query_params.get("token", "")
            if not hmac.compare_digest(supplied.encode(), AUTH_TOKEN.encode()):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def main() -> None:
    import uvicorn

    app = mcp.streamable_http_app(
        stateless_http=True,
        host=HOST,
        # Auth (OAuth / bearer) is the access control. DNS-rebinding protection
        # would 421 requests arriving via the public hostname or k8s probes.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if oauth:
        print(f"OAuth server at {PUBLIC_URL} (login via {OIDC_ISSUER}, groups {OIDC_ALLOWED_GROUPS or 'any'})")
    else:
        if not AUTH_TOKEN:
            print("WARNING: no auth configured — anyone who can reach this server can control your speakers.")
        app.add_middleware(TokenAuth)
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
