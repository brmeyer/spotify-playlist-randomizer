#!/usr/bin/env python3
"""One-time local login: prints the SPOTIFY_REFRESH_TOKEN for spotify_shuffle.py.

Run on a machine with a browser:
    SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... python3 auth.py
(or omit the variables and paste them when prompted).

Your Spotify app must have this exact Redirect URI registered:
    http://127.0.0.1:8888/callback
"""
from __future__ import annotations

import getpass
import http.server
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser

from spotify_shuffle import API, post_token

HOST, PORT = "127.0.0.1", 8888
REDIRECT_URI = f"http://{HOST}:{PORT}/callback"
SCOPES = " ".join(
    [
        "playlist-read-private",
        "playlist-read-collaborative",
        "playlist-modify-private",
        "playlist-modify-public",
    ]
)


def main() -> int:
    client_id = os.environ.get("SPOTIFY_CLIENT_ID") or input("Client ID: ").strip()
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET") or getpass.getpass("Client secret: ").strip()
    state = secrets.token_urlsafe(16)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            q = urllib.parse.parse_qs(parsed.query)
            if q.get("state", [None])[0] != state:
                result["error"] = "state mismatch (possible stale or forged callback)"
            elif "error" in q:
                result["error"] = q["error"][0]
            else:
                result["code"] = q.get("code", [None])[0]
            ok = "code" in result
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"Authorized. You can close this tab and return to the terminal."
                if ok
                else f"Authorization failed: {result.get('error')}".encode()
            )

        def log_message(self, *args):
            pass

    auth_url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "scope": SCOPES,
            "state": state,
            "show_dialog": "true",
        }
    )

    server = http.server.HTTPServer((HOST, PORT), Handler)
    print(f"Opening your browser to authorize. If it doesn't open, visit:\n\n  {auth_url}\n")
    webbrowser.open(auth_url)
    while not result:
        server.handle_request()
    server.server_close()

    if "error" in result:
        print(f"Authorization failed: {result['error']}", file=sys.stderr)
        return 1

    tokens = post_token(
        client_id,
        client_secret,
        {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": REDIRECT_URI},
    )

    req = urllib.request.Request(API + "/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        me = json.loads(r.read())

    print(f"Authorized as {me.get('display_name') or me['id']} ({me['id']}).\n")
    print("Add this as the SPOTIFY_REFRESH_TOKEN repository secret (keep it private):\n")
    print(tokens["refresh_token"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
