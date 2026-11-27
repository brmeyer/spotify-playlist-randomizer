#!/usr/bin/env python3
"""Give Spotify playlists a new, purely random stored order.

Every playlist listed in playlists.txt is fetched, a uniformly random permutation
is drawn (Fisher-Yates via SystemRandom, no weighting or heuristics), and the
playlist is rewritten in that order.

Two write strategies, chosen per playlist automatically:
  * replace  - rewrite the playlist with the shuffled URI list (fast, a few calls).
               Resets each item's "date added".
  * reorder  - move items one at a time into the shuffled order (<= n-1 calls).
               Used whenever the playlist has local files or unavailable items,
               because those cannot be re-added through the API and a replace
               would silently drop them.

The original order is saved to backups/ before any write, and the result is
re-read and verified afterwards. `--restore FILE` puts a backup's order back.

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
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
WRITE_BATCH = 100  # max URIs per replace/add request
PAGE_SIZE = 50  # max items per GET page
MAX_RETRY_AFTER = 300  # seconds; longer than this and we give up instead of waiting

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
        # repeating it cannot change the result: reads, and full replaces.
        idempotent = method == "GET" or (method == "PUT" and body is not None and "uris" in body)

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

def entry_uri(entry: dict) -> str | None:
    # Current API nests the track/episode under "item"; "track" is the pre-2026 name.
    obj = entry.get("item") or entry.get("track") or {}
    return obj.get("uri")


def entry_name(entry: dict) -> str | None:
    obj = entry.get("item") or entry.get("track") or {}
    return obj.get("name")


def is_replaceable(entry: dict) -> bool:
    """True if the entry can be re-added to a playlist by URI."""
    uri = entry_uri(entry)
    return bool(uri) and not entry.get("is_local") and not uri.startswith("spotify:local:")


def get_items(sp, pid: str) -> list[dict]:
    entries: list[dict] = []
    url: str | None = f"/playlists/{pid}/items"
    params: dict | None = {"limit": PAGE_SIZE, "offset": 0, "additional_types": "track,episode"}
    while url:
        page = sp.request("GET", url, params)
        entries.extend(page.get("items") or [])
        url, params = page.get("next"), None  # `next` already carries the query string
    return entries


def replace_all(sp, pid: str, uris: list[str]) -> None:
    sp.request("PUT", f"/playlists/{pid}/items", body={"uris": uris[:WRITE_BATCH]})
    for i in range(WRITE_BATCH, len(uris), WRITE_BATCH):
        sp.request("POST", f"/playlists/{pid}/items", body={"uris": uris[i : i + WRITE_BATCH]})


def reorder_moves(current: list, target: list) -> list[tuple[int, int]]:
    """Moves (range_start, insert_before) that turn `current` into `target`.

    Works position by position: for slot i, find the wanted element further down
    and move it up into place. At most len-1 moves; duplicates are handled because
    slots before i are already final.
    """
    if Counter(current) != Counter(target):
        raise ValueError("current and target do not contain the same items")
    cur = list(current)
    moves: list[tuple[int, int]] = []
    for i, want in enumerate(target):
        if cur[i] == want:
            continue
        j = cur.index(want, i + 1)
        moves.append((j, i))
        cur.insert(i, cur.pop(j))
    return moves


def apply_moves(sp, pid: str, moves: list[tuple[int, int]], snapshot_id: str | None) -> None:
    for k, (start, before) in enumerate(moves, 1):
        body = {"range_start": start, "insert_before": before, "range_length": 1}
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        resp = sp.request("PUT", f"/playlists/{pid}/items", body=body)
        snapshot_id = resp.get("snapshot_id", snapshot_id)
        if k % 100 == 0:
            log(f"  moved {k}/{len(moves)}")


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
                    {"uri": entry_uri(e), "name": entry_name(e), "is_local": bool(e.get("is_local"))}
                    for e in entries
                ],
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    return path


def verify(sp, pid: str, expected: list, backup: Path | None) -> None:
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
    n = len(entries)
    if n < 2:
        log(f"- {name}: {n} item(s), nothing to shuffle")
        return

    order = list(range(n))
    _rng.shuffle(order)  # uniform Fisher-Yates
    expected = [entry_uri(entries[i]) for i in order]

    unreplaceable = sum(not is_replaceable(e) for e in entries)
    mode = "replace" if unreplaceable == 0 else "reorder"
    why = "" if mode == "replace" else f" ({unreplaceable} local/unavailable item(s) must be kept in place)"

    if dry_run:
        log(f"- {name}: {n} items, would shuffle using {mode}{why}")
        return

    backup = write_backup(backup_dir, pid, meta, entries)
    log(f"- {name}: {n} items, shuffling using {mode}{why}")
    if mode == "replace":
        replace_all(sp, pid, expected)
    else:
        moves = reorder_moves(list(range(n)), order)
        apply_moves(sp, pid, moves, meta.get("snapshot_id"))
    verify(sp, pid, expected, backup)
    log(f"  done, verified")


def restore_playlist(sp, backup_file: Path, me: str, dry_run: bool) -> None:
    data = json.loads(backup_file.read_text(encoding="utf-8"))
    pid = data["playlist_id"]
    meta = check_access(sp, pid, me)
    target = [it["uri"] for it in data["items"]]
    current = [entry_uri(e) for e in get_items(sp, pid)]
    name = meta.get("name") or pid

    if Counter(current) == Counter(target):
        moves = reorder_moves(current, target)
        log(f"- {name}: restoring order from {backup_file} with {len(moves)} move(s)")
        if not dry_run:
            apply_moves(sp, pid, moves, meta.get("snapshot_id"))
    elif all(it["uri"] and not it["is_local"] for it in data["items"]):
        log(f"- {name}: contents differ from backup ({len(current)} now vs {len(target)}); replacing with backup")
        if not dry_run:
            replace_all(sp, pid, target)
    else:
        raise SpotifyError(
            f"{name}: contents differ from the backup and the backup contains local/unavailable "
            f"items that cannot be re-added through the API; restore manually"
        )
    if not dry_run:
        verify(sp, pid, target, None)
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
