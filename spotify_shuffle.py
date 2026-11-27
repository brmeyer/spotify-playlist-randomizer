#!/usr/bin/env python3
"""Give Spotify playlists a new, purely random stored order.

Every playlist listed in playlists.txt is fetched, a uniformly random permutation
is drawn (Fisher-Yates via SystemRandom, no weighting or heuristics), and the
playlist is rewritten in that order: one replace call for the first 100 items,
then add calls of 100 for the rest. Rewriting resets each item's "date added".

Items that can't be played or re-added are DROPPED, not re-added:
  * greyed-out tracks (unavailable in your account's country, or pulled from Spotify)
  * local files, and items Spotify returns no data for

The original order (including dropped items) is saved to backups/ before any
write, and the result is re-read and verified afterwards. `--restore FILE`
writes a backup's items back in their saved order.

Standard library only. Credentials come from the environment:
  SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
(run auth.py once to obtain the refresh token).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
WRITE_BATCH = 100  # max URIs per replace/add request
PAGE_SIZE = 50  # max items per GET page
MAX_RETRY_AFTER = 300  # seconds; longer than this and we give up instead of waiting
# Refuse to rewrite a playlist if more than this share of it would be dropped:
# that points to an API change or outage, not to a playlist that's mostly greyed out.
MAX_DROP_FRACTION = 0.5

_rng = random.SystemRandom()
_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_URL_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[A-Za-z-]+/)?(?:embed/)?([a-z]+)/([A-Za-z0-9]+)"
)


class SpotifyError(Exception):
    pass


def log(msg: str) -> None:
    print(msg, flush=True)


def gh_error(msg: str) -> None:
    """Print an error, annotated for GitHub Actions when running there."""
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") == "true" else "ERROR: "
    print(prefix + msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# playlists.txt parsing
# --------------------------------------------------------------------------- #

def parse_playlist_ref(line: str) -> str | None:
    """Return the playlist ID from a line of playlists.txt, or None for blank/comment lines.

    Accepts a share URL (https://open.spotify.com/playlist/<id>?si=...), a URI
    (spotify:playlist:<id>) or a bare 22-character ID. Anything after the first
    whitespace is ignored, so `<url>  # Road trip` is fine.
    """
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    token = s.split()[0]

    m = _URL_RE.search(token)
    if m:
        kind, pid = m.groups()
    elif token.startswith("spotify:"):
        parts = token.split(":")
        kind, pid = parts[-2], parts[-1]
    else:
        kind, pid = "playlist", token

    if kind != "playlist":
        raise ValueError(
            f"{token!r} is a Spotify {kind}, not a playlist. Only playlists you own "
            f"(or collaborate on) can be reordered."
        )
    if not _ID_RE.match(pid):
        raise ValueError(f"{token!r} does not look like a Spotify playlist URL, URI or ID")
    return pid


def read_playlist_file(path: Path) -> list[str]:
    ids: list[str] = []
    errors: list[str] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            pid = parse_playlist_ref(line)
        except ValueError as e:
            errors.append(f"{path}:{n}: {e}")
            continue
        if pid and pid not in ids:
            ids.append(pid)
    if errors:
        raise SystemExit("\n".join(errors))
    return ids


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #

def _basic_auth(client_id: str, client_secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()


def post_token(client_id: str, client_secret: str, form: dict) -> dict:
    """POST to the accounts token endpoint and return the JSON response."""
    req = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode(form).encode(),
        headers={
            "Authorization": _basic_auth(client_id, client_secret),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise SpotifyError(f"token request failed ({e.code}): {e.read().decode(errors='replace')}") from None


class Spotify:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._access_token: str | None = None

    def _refresh(self) -> None:
        resp = post_token(
            self.client_id,
            self.client_secret,
            {"grant_type": "refresh_token", "refresh_token": self.refresh_token},
        )
        self._access_token = resp["access_token"]
        new_rt = resp.get("refresh_token")
        if new_rt and new_rt != self.refresh_token:
            log(
                "NOTE: Spotify issued a new refresh token. The old one normally keeps working, "
                "but if runs start failing with invalid_grant, re-run auth.py and update the secret."
            )
            self.refresh_token = new_rt

    def request(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        url = path if path.startswith("http") else API + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        # A request whose outcome is unknown (5xx / network error) is only retried when
        # repeating it cannot change the result: reads, and full replaces. Adds are not
        # retried, so a lost response can't duplicate tracks.
        idempotent = method in ("GET", "PUT")

        reauthed = False
        attempt = 0
        while True:
            attempt += 1
            if self._access_token is None:
                self._refresh()
            req = urllib.request.Request(
                url,
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bearer {self._access_token}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:500]
                if e.code == 401 and not reauthed:
                    self._access_token, reauthed = None, True
                    continue
                if e.code == 429 and attempt <= 8:
                    wait = int(e.headers.get("Retry-After") or 5)
                    if wait > MAX_RETRY_AFTER:
                        raise SpotifyError(f"rate limited for {wait}s on {method} {url}: {detail}") from None
                    log(f"  rate limited, waiting {wait}s")
                    time.sleep(wait + 1)
                    continue
                if e.code >= 500 and idempotent and attempt <= 5:
                    time.sleep(2 ** attempt)
                    continue
                raise SpotifyError(f"{method} {url} -> HTTP {e.code}: {detail}") from None
            except urllib.error.URLError as e:
                if idempotent and attempt <= 5:
                    time.sleep(2 ** attempt)
                    continue
                raise SpotifyError(f"{method} {url} failed: {e.reason}") from None


# --------------------------------------------------------------------------- #
# Playlist operations
# --------------------------------------------------------------------------- #

def _obj(entry: dict) -> dict:
    # Current API nests the track/episode under "item"; "track" is the pre-2026 name.
    return entry.get("item") or entry.get("track") or {}


def entry_uri(entry: dict) -> str | None:
    """The URI to write back for this entry.

    Reading with a market applies Spotify's track relinking: a track may come back
    as a substitute version, with the playlist's real track in `linked_from`.
    Writing the real one back keeps the playlist's contents exactly as they were.
    """
    obj = _obj(entry)
    return (obj.get("linked_from") or {}).get("uri") or obj.get("uri")


def entry_name(entry: dict) -> str | None:
    return _obj(entry).get("name")


def drop_reason(entry: dict) -> str | None:
    """Why this entry won't be re-added, or None if it will be."""
    obj = _obj(entry)
    uri = entry_uri(entry)
    if entry.get("is_local") or (uri or "").startswith("spotify:local:"):
        return "local file"
    if not obj or not uri:
        return "no data from Spotify"
    if obj.get("is_playable") is False:
        return "unavailable (greyed out)"
    return None


def get_items(sp, pid: str) -> list[dict]:
    entries: list[dict] = []
    url: str | None = f"/playlists/{pid}/items"
    params: dict | None = {
        "limit": PAGE_SIZE,
        "offset": 0,
        "additional_types": "track,episode",
        # A market is what makes Spotify report `is_playable`, i.e. which tracks are greyed out.
        "market": "from_token",
    }
    while url:
        page = sp.request("GET", url, params)
        entries.extend(page.get("items") or [])
        url, params = page.get("next"), None  # `next` already carries the query string
    return entries


def replace_all(sp, pid: str, uris: list[str]) -> None:
    sp.request("PUT", f"/playlists/{pid}/items", body={"uris": uris[:WRITE_BATCH]})
    for i in range(WRITE_BATCH, len(uris), WRITE_BATCH):
        sp.request("POST", f"/playlists/{pid}/items", body={"uris": uris[i : i + WRITE_BATCH]})


def check_access(sp, pid: str, me: str) -> dict:
    meta = sp.request("GET", f"/playlists/{pid}")
    owner = (meta.get("owner") or {}).get("id")
    if owner != me and not meta.get("collaborative"):
        raise SpotifyError(
            f"playlist {pid} ({meta.get('name')!r}) is owned by {owner!r}, not you ({me!r}); "
            f"Spotify only allows reordering playlists you own or collaborate on"
        )
    return meta


def write_backup(backup_dir: Path, pid: str, meta: dict, entries: list[dict]) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = backup_dir / f"{stamp}_{pid}.json"
    path.write_text(
        json.dumps(
            {
                "playlist_id": pid,
                "name": meta.get("name"),
                "snapshot_id": meta.get("snapshot_id"),
                "saved_at": stamp,
                "items": [
                    {"uri": entry_uri(e), "name": entry_name(e), "dropped": drop_reason(e)}
                    for e in entries
                ],
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    return path


def verify(sp, pid: str, expected: list[str], backup: Path | None) -> None:
    actual = [entry_uri(e) for e in get_items(sp, pid)]
    if actual != expected:
        where = f" Original order saved in {backup}; restore with --restore." if backup else ""
        raise SpotifyError(
            f"verification failed for {pid}: expected {len(expected)} items in the new order, "
            f"found {len(actual)} that do not match.{where}"
        )


def shuffle_playlist(sp, pid: str, me: str, dry_run: bool, backup_dir: Path) -> None:
    meta = check_access(sp, pid, me)
    name = meta.get("name") or pid
    entries = get_items(sp, pid)

    keep = [e for e in entries if drop_reason(e) is None]
    dropped = [e for e in entries if drop_reason(e) is not None]
    n = len(entries)

    if len(keep) < 2 and not dropped:
        log(f"- {name}: {n} item(s), nothing to shuffle")
        return
    if n and len(dropped) / n > MAX_DROP_FRACTION:
        raise SpotifyError(
            f"{name}: {len(dropped)} of {n} items would be dropped as unavailable. That is more "
            f"than {MAX_DROP_FRACTION:.0%}, which suggests an API problem; playlist left unchanged"
        )

    uris = [entry_uri(e) for e in keep]
    _rng.shuffle(uris)  # uniform Fisher-Yates

    drop_note = f", dropping {len(dropped)} unavailable" if dropped else ""
    if dry_run:
        log(f"- {name}: {n} items, would shuffle {len(uris)}{drop_note}")
        for e in dropped:
            log(f"    would drop: {entry_name(e) or entry_uri(e) or '(unknown)'} [{drop_reason(e)}]")
        return

    backup = write_backup(backup_dir, pid, meta, entries)
    log(f"- {name}: {n} items, shuffling {len(uris)}{drop_note}")
    for e in dropped:
        log(f"    dropped: {entry_name(e) or entry_uri(e) or '(unknown)'} [{drop_reason(e)}]")
    replace_all(sp, pid, uris)
    verify(sp, pid, uris, backup)
    log("  done, verified")


def restore_playlist(sp, backup_file: Path, me: str, dry_run: bool) -> None:
    data = json.loads(backup_file.read_text(encoding="utf-8"))
    pid = data["playlist_id"]
    meta = check_access(sp, pid, me)
    name = meta.get("name") or pid
    # Greyed-out tracks can be written back; local files and data-less items cannot.
    items = data["items"]
    uris = [
        it["uri"]
        for it in items
        if it.get("uri")
        and not it["uri"].startswith("spotify:local:")
        and it.get("dropped") not in ("local file", "no data from Spotify")
    ]
    skipped = len(items) - len(uris)
    note = f" ({skipped} local/unknown item(s) can't be restored)" if skipped else ""
    log(f"- {name}: restoring {len(uris)} item(s) in their order from {backup_file}{note}")
    if not dry_run:
        replace_all(sp, pid, uris)
        verify(sp, pid, uris, None)
        log("  restored, verified")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def client_from_env() -> Spotify:
    names = ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN")
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"missing environment variable(s): {', '.join(missing)} (see README)")
    return Spotify(*(os.environ[n] for n in names))


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--playlists", type=Path, default=here / "playlists.txt", help="playlist list file")
    p.add_argument("--backup-dir", type=Path, default=here / "backups", help="where to save original orders")
    p.add_argument("--dry-run", action="store_true", help="report what would happen; change nothing")
    p.add_argument("--restore", type=Path, metavar="BACKUP_JSON", help="restore one playlist from a backup file")
    args = p.parse_args(argv)

    sp = client_from_env()
    me = sp.request("GET", "/me")["id"]

    if args.restore:
        restore_playlist(sp, args.restore, me, args.dry_run)
        return 0

    ids = read_playlist_file(args.playlists)
    if not ids:
        raise SystemExit(f"no playlists listed in {args.playlists}")
    log(f"Shuffling {len(ids)} playlist(s) for {me}{' (dry run)' if args.dry_run else ''}")

    failures = 0
    for pid in ids:
        try:
            shuffle_playlist(sp, pid, me, args.dry_run, args.backup_dir)
        except SpotifyError as e:
            failures += 1
            gh_error(str(e))
    if failures:
        gh_error(f"{failures} of {len(ids)} playlist(s) failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
