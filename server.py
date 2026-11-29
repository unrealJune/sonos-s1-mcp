"""Sonos S1 MCP server.

A self-hosted remote MCP connector that controls a Sonos S1 system over the
local UPnP API (via SoCo). It exposes ten broad tools rather than one per
action, to keep an agent's context small.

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
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from oauth import SCOPE, STATIC_CLIENT_ID, OIDCAuthServer
from spotify_user import OWNER, SpotifyUser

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

# Spotify Web API app credentials (search and account links; playback goes through Sonos).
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
        "Controls a Sonos S1 system on the user's home network. Rooms are addressed by "
        "name (case-insensitive). Group-level actions (play, control, queue) accept any "
        "room in the group and act on the whole group. Call get_system first if unsure "
        "of room names. Several people in the house may use this server; my_spotify "
        "shows only the caller's own Spotify account."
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
def _any_zone() -> SoCo:
    return next(iter(zones().values()))


def _try(fn, default=None):
    """Read a property some players don't have (night sound on a Play:3, ...)."""
    try:
        return fn()
    except Exception:
        return default


def _now_playing(c: SoCo) -> dict:
    track = c.get_current_track_info()
    media = c.get_current_media_info()
    return {
        "state": c.get_current_transport_info().get("current_transport_state"),
        "title": track.get("title") or None,
        "artist": track.get("artist") or None,
        "album": track.get("album") or None,
        "position": track.get("position"),
        "duration": track.get("duration"),
        "station": media.get("channel") or None,
        "album_art": track.get("album_art") or None,
    }


def _match(items, name: str, kind: str):
    key = name.lower()
    hit = next((i for i in items if i.title.lower() == key), None) or next(
        (i for i in items if key in i.title.lower()), None
    )
    if not hit:
        raise ValueError(f"No {kind} matching '{name}'. {kind.capitalize()}s: {', '.join(i.title for i in items)}")
    return hit


def _favorites(c: SoCo):
    return list(MusicLibrary(c).get_sonos_favorites(complete_result=True))


# --------------------------------------------------------------------------
# 1. What's there and what's playing
# --------------------------------------------------------------------------
@tool()
def get_system(room: str | None = None, refresh: bool = False) -> dict:
    """Without room: every group (what it's playing, its volume), every player, and the alarms.
    With room: details for that room's group: track, position, volumes per player, shuffle/repeat/
    crossfade, and sleep timer. refresh=true re-scans the network for speakers."""
    z = zones(refresh=refresh)
    if room:
        c = coordinator(room)
        g = c.group
        return {
            "group": _label(g),
            **_now_playing(c),
            "group_volume": g.volume,
            "group_muted": g.mute,
            "players": [{"name": m.player_name, "volume": m.volume, "muted": m.mute}
                        for m in sorted(g.members, key=lambda m: m.player_name) if m.is_visible],
            "shuffle": c.shuffle,
            "repeat": {False: "off", True: "all", "ONE": "one"}.get(c.repeat, c.repeat),
            "crossfade": c.cross_fade,
            "sleep_timer_s": c.get_sleep_timer(),
        }
    from soco.alarms import get_alarms

    any_zone = next(iter(z.values()))
    groups = []
    for g in any_zone.all_groups:
        if not g.coordinator.is_visible:
            continue
        entry = _group_desc(g)
        np = _try(lambda: _now_playing(g.coordinator), {})
        entry.update({k: np.get(k) for k in ("state", "title", "artist", "station")})
        entry["volume"] = _try(lambda: g.volume)
        groups.append(entry)
    return {
        "system": "S1",
        "groups": groups,
        "players": [{"name": p.player_name, "model": _try(lambda: p.get_speaker_info().get("model_name"))}
                    for p in sorted(z.values(), key=lambda p: p.player_name)],
        "alarms": _try(lambda: [
            {"room": a.zone.player_name, "time": a.start_time.strftime("%H:%M"), "recurrence": a.recurrence,
             "enabled": a.enabled, "volume": a.volume}
            for a in get_alarms(any_zone)
        ], []),
    }


# --------------------------------------------------------------------------
# 2. Start something playing
# --------------------------------------------------------------------------
Mode = Literal["replace", "play_next", "add_to_end"]


def _spotify_uris(items: list[str]) -> list[str]:
    """Expand artists to their top tracks; keep everything else as given."""
    out = []
    for uri in items:
        if ":artist:" in uri or "/artist/" in uri:
            artist_id = uri.rstrip("/").split("/")[-1].split(":")[-1].split("?")[0]
            top = _spotify_get(f"artists/{artist_id}/top-tracks", {"market": SPOTIFY_MARKET})
            out += [t["uri"] for t in top["tracks"]]
        else:
            out.append(uri)
    return out


@tool()
def play(
    room: str,
    favorite: str | None = None,
    playlist: str | None = None,
    spotify: list[str] | None = None,
    queue_position: int | None = None,
    mode: Mode = "replace",
    shuffle: bool | None = None,
) -> str:
    """Play on the group containing room. Give at most one source:
    - favorite: a Sonos Favorite by title (partial match ok); always replaces what's playing.
    - playlist: a saved Sonos playlist by title.
    - spotify: one or more spotify: URIs or open.spotify.com links (tracks, albums, playlists, artists;
      artists play their top tracks), in order, up to 100.
    - queue_position: jump to this 0-based position in the current queue.
    With no source, resumes what was playing. mode (playlist, spotify): 'replace' clears the queue and
    plays now, 'play_next' inserts after the current track, 'add_to_end' appends.
    shuffle, if given, is set before playing."""
    sources = [n for n, v in (("favorite", favorite), ("playlist", playlist), ("spotify", spotify),
                              ("queue_position", queue_position)) if v is not None]
    if len(sources) > 1:
        raise ValueError(f"Give one source, not {', '.join(sources)}")
    c = coordinator(room)
    where = _label(c.group)
    if shuffle is not None:
        c.shuffle = shuffle

    if favorite is not None:
        match = _match(_favorites(c), favorite, "favorite")
        try:
            c.play_uri(match.get_uri(), match.resource_meta_data, title=match.title)
        except Exception:
            # Containers (albums, playlists) must go through the queue.
            c.clear_queue()
            c.add_to_queue(match.reference)
            c.play_from_queue(0)
        return f"Playing '{match.title}' in {where}"

    if queue_position is not None:
        c.play_from_queue(queue_position)
        return f"Playing queue position {queue_position} in {where}"

    if playlist is None and spotify is None:
        c.play()
        return f"Playing in {where}"

    next_pos = int(c.get_current_track_info().get("playlist_position") or 0) + 1 if mode == "play_next" else 0
    if mode == "replace":
        c.clear_queue()
    if playlist is not None:
        match = _match(c.get_sonos_playlists(complete_result=True), playlist, "playlist")
        c.add_to_queue(match, position=next_pos)
        what = f"playlist '{match.title}'"
    else:
        if not spotify:
            raise ValueError("spotify is empty")
        share = ShareLinkPlugin(c)
        uris = _spotify_uris(spotify)[:100]
        bad = [u for u in uris if not share.is_share_link(u)]
        if bad:
            raise ValueError(f"Not Spotify links or URIs: {bad[:3]}")
        for i, u in enumerate(uris):
            if mode == "play_next":
                share.add_share_link_to_queue(u, position=next_pos + i)
            else:
                share.add_share_link_to_queue(u)
        what = spotify[0] if len(spotify) == 1 else f"{len(uris)} Spotify items"
    if mode == "replace":
        c.play_from_queue(0)
        return f"Playing {what} in {where}"
    return f"Queued {what} ({mode}) in {where}"


# --------------------------------------------------------------------------
# 3. Transport
# --------------------------------------------------------------------------
@tool()
def control(room: str, action: Literal["pause", "resume", "next", "previous", "seek"], position: str | None = None) -> str:
    """Pause, resume, skip to next/previous track, or seek (position H:MM:SS, e.g. 0:01:30) on the group
    containing room. room='all' with action='pause' pauses every group in the house."""
    if room.strip().lower() == "all":
        if action != "pause":
            raise ValueError("room='all' only works with action='pause'")
        for g in _any_zone().all_groups:
            _try(g.coordinator.pause)
        return "Paused all groups"
    c = coordinator(room)
    if action == "pause":
        try:
            c.pause()
        except Exception:
            c.stop()  # some radio streams can't pause
        return f"Paused {_label(c.group)}"
    if action == "resume":
        c.play()
        return f"Playing in {_label(c.group)}"
    if action == "next":
        c.next()
        return "Skipped forward"
    if action == "previous":
        c.previous()
        return "Skipped back"
    if not position:
        raise ValueError("seek needs position, e.g. 0:01:30")
    c.seek(position)
    return f"Seeked to {position}"


# --------------------------------------------------------------------------
# 4. Volume
# --------------------------------------------------------------------------
@tool()
def set_volume(
    room: str,
    level: int | None = None,
    change: int | None = None,
    mute: bool | None = None,
    whole_group: bool = True,
) -> dict:
    """Set volume to level (0-100), or change it by a delta (e.g. +5, -10), and/or mute/unmute.
    whole_group=true (default) acts on room's whole group, keeping the rooms' relative levels;
    false acts on that one room only."""
    if level is not None and change is not None:
        raise ValueError("Give level or change, not both")
    if level is None and change is None and mute is None:
        raise ValueError("Give level, change, or mute (use get_system to read volumes)")
    target = player(room).group if whole_group else player(room)
    if level is not None:
        target.volume = max(0, min(100, level))
    if change is not None:
        target.set_relative_volume(change)
    if mute is not None:
        target.mute = mute
    name = _label(target) if whole_group else target.player_name
    return {"target": name, "volume": target.volume, "muted": target.mute}


# --------------------------------------------------------------------------
# 5. Grouping
# --------------------------------------------------------------------------
@tool()
def group_rooms(
    room: str | None = None,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    everyone: bool = False,
) -> dict:
    """Change which rooms play together. add: join these rooms into room's group. everyone=true: join
    every room into room's group (party mode). remove: take these rooms out of their groups so each
    plays on its own (room not needed)."""
    if not (add or remove or everyone):
        raise ValueError("Give add, remove, or everyone=true")
    if (add or everyone) and not room:
        raise ValueError("add and everyone need room (the group to join)")
    for name in remove or []:
        player(name).unjoin()
    if everyone:
        player(room).partymode()
    elif add:
        c = coordinator(room)
        for name in add:
            p = player(name)
            if p.uid != c.uid:
                p.join(c)
    time.sleep(1)
    groups = [_group_desc(g) for g in _any_zone().all_groups if g.coordinator.is_visible]
    return {"groups": groups}


# --------------------------------------------------------------------------
# 6. Queue
# --------------------------------------------------------------------------
@tool()
def queue(room: str, action: Literal["show", "remove", "clear"] = "show", position: int | None = None,
          limit: int = 50) -> dict:
    """Show the play queue of room's group (up to limit items), remove the item at a 0-based position,
    or clear it. To play from a position use play(queue_position=...)."""
    c = coordinator(room)
    if action == "remove":
        if position is None:
            raise ValueError("remove needs position")
        c.remove_from_queue(position)
    elif action == "clear":
        c.clear_queue()
    return {"group": _label(c.group), "queue": [
        {"position": i, "title": t.title, "artist": getattr(t, "creator", None), "album": getattr(t, "album", None)}
        for i, t in enumerate(c.get_queue(max_items=max(1, limit)))
    ]}


# --------------------------------------------------------------------------
# 7. Finding music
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


def _clamp(n: int, hi: int = 50) -> int:
    return max(1, min(n, hi))


@tool()
def find_music(
    source: Literal["favorites", "playlists", "spotify"],
    query: str | None = None,
    type: Literal["track", "album", "artist", "playlist"] = "track",
    limit: int = 10,
) -> dict:
    """List the household's Sonos Favorites or saved Sonos playlists (query filters by title), or search
    Spotify (query required; type picks tracks, albums, artists, or playlists). Pass a result to play:
    favorites as favorite=, playlists as playlist=, Spotify results' uri in spotify=[...]."""
    if source in ("favorites", "playlists"):
        z = _any_zone()
        items = _favorites(z) if source == "favorites" else z.get_sonos_playlists(complete_result=True)
        titles = [i.title for i in items if not query or query.lower() in i.title.lower()]
        return {source: titles}
    if not query:
        raise ValueError("Spotify search needs query")
    data = _spotify_get("search", {"q": query, "type": type, "limit": _clamp(limit), "market": SPOTIFY_MARKET})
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


# --------------------------------------------------------------------------
# 8. Room and group settings
# --------------------------------------------------------------------------
@tool()
def room_settings(
    room: str,
    shuffle: bool | None = None,
    repeat: Literal["off", "all", "one"] | None = None,
    crossfade: bool | None = None,
    sleep_minutes: int | None = None,
    bass: int | None = None,
    treble: int | None = None,
    loudness: bool | None = None,
    night_sound: bool | None = None,
    speech_enhancement: bool | None = None,
    input: Literal["tv", "line_in"] | None = None,
) -> dict:
    """Read or change settings; omitted values stay as they are, and the current settings come back.
    For room's group: shuffle, repeat, crossfade, sleep_minutes (0 cancels the timer).
    For the one room: bass and treble (-10..10), loudness; on home theater players night_sound and
    speech_enhancement; input switches to the TV (Playbar, Beam...) or line-in (Play:5, Connect...)."""
    p = player(room)
    c = p.group.coordinator
    if shuffle is not None:
        c.shuffle = shuffle
    if repeat is not None:
        c.repeat = {"off": False, "all": True, "one": "ONE"}[repeat]
    if crossfade is not None:
        c.cross_fade = crossfade
    if sleep_minutes is not None:
        c.set_sleep_timer(sleep_minutes * 60 if sleep_minutes > 0 else None)
    if bass is not None:
        p.bass = max(-10, min(10, bass))
    if treble is not None:
        p.treble = max(-10, min(10, treble))
    if loudness is not None:
        p.loudness = loudness
    if night_sound is not None:
        p.night_mode = night_sound
    if speech_enhancement is not None:
        p.dialog_mode = speech_enhancement
    if input == "tv":
        p.switch_to_tv()
    elif input == "line_in":
        p.switch_to_line_in()
    out = {
        "room": p.player_name,
        "group": _label(p.group),
        "shuffle": c.shuffle,
        "repeat": {False: "off", True: "all", "ONE": "one"}.get(c.repeat, c.repeat),
        "crossfade": c.cross_fade,
        "sleep_timer_s": c.get_sleep_timer(),
        "bass": p.bass,
        "treble": p.treble,
        "loudness": p.loudness,
    }
    for key, read in (("night_sound", lambda: p.night_mode), ("speech_enhancement", lambda: p.dialog_mode)):
        value = _try(read)
        if value is not None:
            out[key] = value
    return out


# --------------------------------------------------------------------------
# 9-10. Your Spotify listening (read-only, one link per person)
# --------------------------------------------------------------------------
spotify_user = SpotifyUser(
    client_id=SPOTIFY_CLIENT_ID,
    client_secret=SPOTIFY_CLIENT_SECRET,
    public_url=PUBLIC_URL,
    data_dir=DATA_DIR,
    accounts_url=SPOTIFY_ACCOUNTS_URL,
    api_url=SPOTIFY_API_URL,
)


def _caller() -> str:
    """Whose Spotify link a call uses. Each OAuth login is its own person; the static token
    (and static-token-only mode) is the server owner."""
    tok = get_access_token()
    if tok is None or tok.client_id == STATIC_CLIENT_ID:
        return OWNER
    if not tok.subject:
        raise ToolError("This connection doesn't say who you are. Disconnect and reconnect the connector.")
    return f"sub:{tok.subject}"


def _track(t: dict) -> dict:
    return {"name": t["name"], "artist": _artists(t), "album": (t.get("album") or {}).get("name"), "uri": t["uri"]}


@tool()
def spotify_account(action: Literal["status", "connect", "reconnect", "disconnect"] = "status") -> dict:
    """Your own Spotify link, which my_spotify needs (each person in the house links their own).
    'connect' returns a login URL the user must open and approve (works once, expires in 15 minutes);
    'reconnect' links a different account; 'disconnect' forgets the link."""
    user = _caller()
    st = spotify_user.status(user)
    if action == "status":
        return st
    if action == "disconnect":
        spotify_user.disconnect(user)
        return {"connected": False, "note": "Disconnected. Remove the app at spotify.com/account/apps to revoke it fully."}
    if st["connected"] and action == "connect":
        return {**st, "note": "Already connected. Use action='reconnect' to link a different account."}
    return {**st, "login_url": spotify_user.login_url(user),
            "note": "Ask the user to open login_url and approve; then my_spotify works."}


@tool()
def my_spotify(
    view: Literal["top_tracks", "top_artists", "recently_played", "now_playing", "liked_songs", "playlists",
                  "followed_artists"],
    time_range: Literal["short_term", "medium_term", "long_term"] = "short_term",
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """The caller's own Spotify listening (needs spotify_account connect once). Views: top_tracks and
    top_artists (time_range: short_term ≈ 4 weeks, closest to On Repeat; medium_term ≈ 6 months;
    long_term ≈ all time), recently_played (any device; Sonos plays may be missing), now_playing (on
    their phone/computer, not the speakers), liked_songs, playlists, followed_artists. offset pages
    liked_songs and playlists. Every item has a uri to pass to play(spotify=[...])."""
    user = _caller()
    n = _clamp(limit)
    if view == "top_tracks":
        data = spotify_user.get(user, "me/top/tracks", {"time_range": time_range, "limit": n})
        return {"time_range": time_range, "tracks": [_track(t) for t in data["items"]]}
    if view == "top_artists":
        data = spotify_user.get(user, "me/top/artists", {"time_range": time_range, "limit": n})
        return {"time_range": time_range, "artists": [
            {"name": a["name"], "genres": a.get("genres", []), "uri": a["uri"]} for a in data["items"]]}
    if view == "recently_played":
        data = spotify_user.get(user, "me/player/recently-played", {"limit": n})
        return {"tracks": [{**_track(i["track"]), "played_at": i["played_at"]} for i in data["items"]]}
    if view == "now_playing":
        data = spotify_user.get(user, "me/player", {"additional_types": "track,episode"})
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
    if view == "liked_songs":
        data = spotify_user.get(user, "me/tracks", {"limit": n, "offset": max(0, offset), "market": SPOTIFY_MARKET})
        return {"total": data.get("total"), "tracks": [{**_track(i["track"]), "added_at": i["added_at"]}
                                                       for i in data["items"] if i.get("track")]}
    if view == "playlists":
        data = spotify_user.get(user, "me/playlists", {"limit": n, "offset": max(0, offset)})
        return {"total": data.get("total"), "playlists": [
            {"name": p["name"], "owner": (p.get("owner") or {}).get("display_name"), "uri": p["uri"],
             "tracks": (p.get("tracks") or p.get("items") or {}).get("total")}
            for p in data["items"] if p]}
    data = spotify_user.get(user, "me/following", {"type": "artist", "limit": n})
    return {"artists": [{"name": a["name"], "genres": a.get("genres", []), "uri": a["uri"]}
                        for a in data["artists"]["items"]]}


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
