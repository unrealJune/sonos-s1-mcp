"""End-to-end Spotify account link against a running server and tests/fake_spotify.py.

Usage: spotify_e2e.py <server-base-url> <mcp-token> <fake-spotify-internal-url> <fake-spotify-host-url>
"""
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

BASE, TOKEN, INTERNAL, HOSTURL = (a.rstrip("/") for a in sys.argv[1:5])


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


def call(name, args=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": args or {}}}).encode()
    r = urllib.request.Request(BASE + "/mcp", data=body, method="POST", headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    raw = urllib.request.urlopen(r).read().decode()
    msg = json.loads(next(line[6:] for line in raw.splitlines() if line.startswith("data: ")))["result"]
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


err, _, text = call("get_my_top_tracks")
check(err and "connect_spotify_account" in text, "listening tools explain how to connect when unlinked")

err, out, text = call("connect_spotify_account")
check(not err and out["connected"] is False and out["login_url"].startswith(INTERNAL + "/authorize"), "connect returns a Spotify login URL")
login = out["login_url"]
state = parse_qs(urlparse(login).query)["state"][0]

s, _, _ = get(BASE + "/spotify/callback?code=x&state=forged")
check(s == 400, "callback with a forged state is refused")

s, h, _ = get(login.replace(INTERNAL, HOSTURL))
check(s == 302 and h["location"].startswith(BASE + "/spotify/callback"), "Spotify sends the browser back to /spotify/callback")
s, h, page = get(h["location"])
check(s == 200 and "Connected as <strong>June</strong>" in page, "callback links the account")
check(h.get("x-frame-options") == "DENY", "callback page can't be framed")
s, _, _ = get(BASE + "/spotify/callback?code=x&state=" + state)
check(s == 400, "a login link works only once")

err, out, _ = call("connect_spotify_account")
check(not err and out["connected"] and out["spotify_user"] == "June" and "login_url" not in out, "connect reports the existing link")

err, out, text = call("get_my_top_tracks", {"limit": 5})
check(not err and [t["name"] for t in out["tracks"]] == [f"Song {i}" for i in range(5)], "top tracks come back (via token refresh)")
err, out, _ = call("get_my_top_tracks", {"time_range": "long_term", "limit": 2})
check(not err and len(out["tracks"]) == 2, "refresh token rotation is persisted")
err, out, _ = call("get_my_recently_played")
check(not err and out["tracks"][0]["played_at"], "recently played comes back")
err, out, _ = call("get_my_spotify_playback")
check(not err and out == {"playing": False}, "nothing playing is reported cleanly")

err, _, _ = call("disconnect_spotify_account")
err, _, text = call("get_my_top_artists")
check(err and "connect_spotify_account" in text, "disconnect forgets the account")
print("spotify e2e passed")
