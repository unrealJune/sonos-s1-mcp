"""End-to-end Spotify account links for two people, against a running server and tests/fake_spotify.py.

Usage: spotify_e2e.py <server-base-url> <owner-token> <person-token> <fake-spotify-internal-url> <fake-spotify-host-url>

owner-token is MCP_AUTH_TOKEN (the server owner); person-token is an OAuth access
token for someone else in the house. DATA_DIR must start with a legacy
spotify_user.json (one link for the whole server, linked as "Legacy").
"""
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

BASE, OWNER, PERSON, INTERNAL, HOSTURL = (a.rstrip("/") for a in sys.argv[1:6])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def get(url):
    try:
        r = opener.open(url)
    except urllib.error.HTTPError as e:
        r = e
    return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode()


def rpc(token, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    r = urllib.request.Request(BASE + "/mcp", data=body, method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    raw = urllib.request.urlopen(r).read().decode()
    return json.loads(next(line[6:] for line in raw.splitlines() if line.startswith("data: ")))["result"]


def call(token, name, args=None):
    msg = rpc(token, "tools/call", {"name": name, "arguments": args or {}})
    text = msg["content"][0]["text"] if msg.get("content") else ""
    out = msg.get("structuredContent")
    if out is None and text.startswith("{"):
        out = json.loads(text)
    return msg.get("isError", False), out, text


def check(cond, msg):
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)
    print("ok  ", msg)


def link(token, account):
    """Mint a login link as `token`'s caller and approve it in the 'browser' as `account`."""
    err, out, _ = call(token, "spotify_account", {"action": "reconnect"})
    assert not err and out["login_url"].startswith(INTERNAL + "/authorize"), out
    s, h, _ = get(out["login_url"].replace(INTERNAL, HOSTURL) + "&as=" + account)
    assert s == 302 and h["location"].startswith(BASE + "/spotify/callback"), (s, h)
    return out["login_url"], get(h["location"])


tools = rpc(OWNER, "tools/list", {})["tools"]
check(len(tools) == 10, f"the server exposes 10 tools ({len(tools)})")

err, out, _ = call(OWNER, "spotify_account")
check(not err and out["connected"] and out["spotify_user"] == "Legacy", "the old single link now belongs to the owner")
err, out, _ = call(PERSON, "spotify_account")
check(not err and out == {"connected": False}, "someone else in the house doesn't inherit it")

err, _, text = call(PERSON, "my_spotify", {"view": "top_tracks"})
check(err and "spotify_account" in text, "my_spotify explains how to connect when unlinked")

err, out, _ = call(PERSON, "spotify_account", {"action": "connect"})
check(not err and out["connected"] is False and out["login_url"].startswith(INTERNAL + "/authorize"),
      "connect returns a Spotify login URL")
s, _, _ = get(BASE + "/spotify/callback?code=x&state=forged")
check(s == 400, "callback with a forged state is refused")

login, (s, h, page) = link(PERSON, "julie")
check(s == 200 and "Connected as <strong>Julie</strong>" in page, "Julie links her own account")
check(h.get("x-frame-options") == "DENY", "callback page can't be framed")
state = parse_qs(urlparse(login).query)["state"][0]
s, _, _ = get(BASE + "/spotify/callback?code=x&state=" + state)
check(s == 400, "a login link works only once")

err, out, _ = call(OWNER, "spotify_account")
check(out["spotify_user"] == "Legacy", "Julie linking didn't touch the owner's link")
err, out, _ = call(PERSON, "spotify_account", {"action": "connect"})
check(not err and out["spotify_user"] == "Julie" and "login_url" not in out, "connect reports Julie's existing link")

_, (s, _, page) = link(OWNER, "june")
check(s == 200 and "Connected as <strong>June</strong>" in page, "the owner relinks as June")

err, out, _ = call(OWNER, "my_spotify", {"view": "top_tracks", "limit": 3})
check(not err and [t["name"] for t in out["tracks"]] == ["June song 0", "June song 1", "June song 2"],
      "the owner sees June's top tracks (via token refresh)")
err, out, _ = call(PERSON, "my_spotify", {"view": "top_tracks", "limit": 3})
check(not err and [t["name"] for t in out["tracks"]] == ["Julie song 0", "Julie song 1", "Julie song 2"],
      "Julie sees her own top tracks, not June's")
err, out, _ = call(PERSON, "my_spotify", {"view": "top_tracks", "time_range": "long_term", "limit": 2})
check(not err and len(out["tracks"]) == 2, "refresh token rotation is persisted")
err, out, _ = call(PERSON, "my_spotify", {"view": "recently_played"})
check(not err and out["tracks"][0]["name"] == "Julie song 7" and out["tracks"][0]["played_at"], "recently played comes back")
err, out, _ = call(PERSON, "my_spotify", {"view": "now_playing"})
check(not err and out == {"playing": False}, "nothing playing is reported cleanly")

err, _, _ = call(PERSON, "spotify_account", {"action": "disconnect"})
err, _, text = call(PERSON, "my_spotify", {"view": "top_artists"})
check(err and "spotify_account" in text, "disconnect forgets Julie's account")
err, out, _ = call(OWNER, "my_spotify", {"view": "top_artists"})
check(not err and out["artists"], "and leaves June's in place")
print("spotify e2e passed")
