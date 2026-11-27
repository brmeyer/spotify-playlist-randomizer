#!/usr/bin/env python3
"""Give Spotify playlists a new, purely random stored order.

Every playlist listed in playlists.txt gets a uniformly random permutation
(Fisher-Yates via SystemRandom, no weighting or heuristics) and is rewritten in
that order: one replace call for the first 100 items, then add calls of 100.
Rewriting resets each item's "date added".

Items that can't be played or re-added are DROPPED, not re-added:
greyed-out tracks, local files, and items Spotify returns no data for.

Spotify Development Mode apps have a daily API quota, so this script spends as
few calls as it can:
  * Playlist contents are remembered in a state file between runs. A playlist is
    only re-read when Spotify reports it changed (its snapshot_id differs), and
    otherwise once a week, on a day that's different for each playlist, to catch
    newly greyed-out tracks. A normal day costs only the writes.
  * After writing, only the item count is checked (one call).
  * A per-run call budget stops the script from starting a write it might not be
    able to finish. Playlists that don't fit wait for the next run.
  * If a write is interrupted anyway, the state file records it and the next run
    finishes it before anything else.

The original order is saved to backups/ before any write. `--restore FILE`
writes a backup's items back in their saved order.

Standard library only. Credentials come from the environment:
  SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
(run auth.py once to obtain the refresh token).
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
WRITE_BATCH = 100  # max URIs per replace/add request
PAGE_SIZE = 50  # max items per GET page
MAX_RETRY_AFTER = 300  # seconds; longer than this and we give up instead of waiting
DEFAULT_CALL_BUDGET = 600  # per run; the observed Development Mode quota was ~800 calls/day
REFRESH_DAYS = 7  # re-read each playlist at least this often, even if unchanged
# Refuse to rewrite a playlist if more than this share of it would be dropped:
# that points to an API change or outage, not to a playlist that's mostly greyed out.
MAX_DROP_FRACTION = 0.5
# Refuse to shuffle a playlist that shrank below this share of its last known size
# since our last run: that is more likely a broken write than a deliberate cleanup.
MIN_KEEP_FRACTION = 0.5

_rng = random.SystemRandom()
_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_URL_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[A-Za-z-]+/)?(?:embed/)?([a-z]+)/([A-Za-z0-9]+)"
)


class SpotifyError(Exception):
    def __init__(self, msg: str, status: int | None = None, ambiguous: bool = False):
        super().__init__(msg)
        self.status = status
        # True when the request may or may not have taken effect (lost response).
        self.ambiguous = ambiguous


class QuotaExceeded(SpotifyError):
    """Spotify's daily quota is used up; nothing more can be done this run."""


class Deferred(Exception):
    """Not enough call budget left to finish this playlist; try next run."""


def log(msg: str) -> None:
    print(msg, flush=True)


def _annotate(kind: str, msg: str) -> None:
    prefix = f"::{kind}::" if os.environ.get("GITHUB_ACTIONS") == "true" else f"{kind.upper()}: "
    print(prefix + msg, file=sys.stderr, flush=True)


def gh_error(msg: str) -> None:
    _annotate("error", msg)


def gh_warning(msg: str) -> None:
    _annotate("warning", msg)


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


def _is_quota_error(detail: str) -> bool:
    try:
        body = json.loads(detail)
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    reason = err.get("reason") if isinstance(err, dict) else None
    return (reason or body.get("reason")) == "QUOTA_EXCEEDED"


class Spotify:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, budget: int | None = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.budget = budget
        self.calls = 0  # Web API requests made, including retries
        self._access_token: str | None = None

    @property
    def remaining(self) -> float:
        return math.inf if self.budget is None else self.budget - self.calls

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
        # Requests whose outcome is unknown (5xx / network error) are retried here only
        # when repeating them can't change the result: reads and full replaces. Adds are
        # handed back to the caller marked `ambiguous`, so it can check before retrying.
        idempotent = method in ("GET", "PUT")

        reauthed = False
        attempt = 0
        while True:
            attempt += 1
            if self.remaining <= 0:
                raise Deferred(f"call budget of {self.budget} used up")
            if self._access_token is None:
                self._refresh()
            self.calls += 1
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
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After") or 5)
                    if _is_quota_error(detail):
                        hours = wait / 3600
                        raise QuotaExceeded(
                            f"Spotify's API quota is used up (resets in about {hours:.1f}h)", 429
                        ) from None
                    if wait > MAX_RETRY_AFTER or attempt > 8:
                        raise SpotifyError(f"rate limited for {wait}s on {method} {url}: {detail}", 429) from None
                    log(f"  rate limited, waiting {wait}s")
                    time.sleep(wait + 1)
                    continue
                if e.code >= 500 and idempotent and attempt <= 5:
                    time.sleep(2 ** attempt)
                    continue
                raise SpotifyError(
                    f"{method} {url} -> HTTP {e.code}: {detail}", e.code, ambiguous=e.code >= 500
                ) from None
            except urllib.error.URLError as e:
                if idempotent and attempt <= 5:
                    time.sleep(2 ** attempt)
                    continue
                raise SpotifyError(f"{method} {url} failed: {e.reason}", ambiguous=True) from None


# --------------------------------------------------------------------------- #
# State between runs
# --------------------------------------------------------------------------- #

class State:
    """Per-playlist memory between runs, stored as JSON.

    playlists[pid] = {
      "name", "uris": current (or intended) order, "snapshot_id": Spotify's version
      after our last write, "pending": True while a write is unfinished,
      "full_read_day": day number of the last full read, "last_shuffled": ISO time
    }
    """

    def __init__(self, path: Path | None, readonly: bool = False):
        self.path = path
        self.readonly = readonly
        self.data: dict = {"version": 1, "playlists": {}}
        if path and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if loaded.get("version") == 1:
                    self.data = loaded
            except ValueError:
                gh_warning(f"state file {path} is unreadable; starting fresh")

    def get(self, pid: str) -> dict | None:
        return self.data["playlists"].get(pid)

    def put(self, pid: str, rec: dict) -> None:
        self.data["playlists"][pid] = rec
        self.save()

    def save(self) -> None:
        if not self.path or self.readonly:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)


def today_number() -> int:
    return int(time.time() // 86400)


def refresh_due(pid: str, rec: dict, today: int) -> bool:
    """Weekly full re-read, on a fixed weekday per playlist so they don't all land together."""
    last = rec.get("full_read_day", -10**9)
    if last == today:
        return False
    return today - last >= REFRESH_DAYS or (today + zlib.crc32(pid.encode())) % REFRESH_DAYS == 0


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


def write_cost(n: int) -> int:
    """Calls needed to write n items and check the result."""
    return max(1, math.ceil(n / WRITE_BATCH)) + 1


def _items_page(sp, pid: str, offset: int, limit: int) -> dict:
    # Pages are requested explicitly rather than by following `next`, which Spotify
    # rewrites and which can drop query parameters such as `market`.
    return sp.request(
        "GET",
        f"/playlists/{pid}/items",
        {
            "limit": limit,
            "offset": offset,
            "additional_types": "track,episode",
            # A market is what makes Spotify report `is_playable`, i.e. which tracks are greyed out.
            "market": "from_token",
        },
    )


def playlist_total(sp, pid: str) -> int:
    return int(_items_page(sp, pid, 0, 1).get("total", 0))


def get_items(sp, pid: str, reserve_for_writes: bool = False) -> list[dict]:
    """Read every item. With reserve_for_writes, give up after the first page (raising
    Deferred) if the budget can't also cover rewriting the playlist afterwards."""
    first = _items_page(sp, pid, 0, PAGE_SIZE)
    total = int(first.get("total", 0))
    pages_left = max(0, math.ceil(total / PAGE_SIZE) - 1)
    needed = pages_left + (write_cost(total) if reserve_for_writes else 0)
    if needed > sp.remaining:
        raise Deferred(f"needs about {needed} more calls, {int(sp.remaining)} left in this run's budget")
    entries = list(first.get("items") or [])
    for offset in range(PAGE_SIZE, total, PAGE_SIZE):
        entries.extend(_items_page(sp, pid, offset, PAGE_SIZE).get("items") or [])
    return entries


def _post_batch(sp, pid: str, batch: list[str], before: int) -> dict:
    """Append one batch. If the response is lost, check whether it landed before retrying,
    so an interrupted request can never duplicate tracks."""
    for attempt in range(3):
        try:
            return sp.request("POST", f"/playlists/{pid}/items", body={"uris": batch})
        except SpotifyError as e:
            if not e.ambiguous or isinstance(e, QuotaExceeded):
                raise
            time.sleep(2 ** attempt)
            total = playlist_total(sp, pid)
            if total == before + len(batch):
                log(f"  add at position {before} failed with {e.status or 'a network error'} but did land")
                return {}
            if total != before:
                raise SpotifyError(
                    f"playlist {pid} has {total} items after an interrupted add; expected {before} "
                    f"or {before + len(batch)}"
                ) from None
            log(f"  add at position {before} failed with {e.status or 'a network error'}; retrying")
    raise SpotifyError(f"adding items to {pid} at position {before} kept failing")


def write_all(sp, pid: str, uris: list[str], on_progress=None) -> str | None:
    """Replace the playlist's contents with `uris`. Returns the final snapshot_id
    if Spotify reported one. `on_progress(snapshot_id)` is called after each call."""
    resp = sp.request("PUT", f"/playlists/{pid}/items", body={"uris": uris[:WRITE_BATCH]})
    snap = resp.get("snapshot_id")
    if on_progress:
        on_progress(snap)
    for i in range(WRITE_BATCH, len(uris), WRITE_BATCH):
        resp = _post_batch(sp, pid, uris[i : i + WRITE_BATCH], i)
        snap = resp.get("snapshot_id")  # None if unknown (lost response)
        if on_progress:
            on_progress(snap)
    return snap


def check_access(sp, pid: str, me: str) -> dict:
    meta = sp.request("GET", f"/playlists/{pid}")
    owner = (meta.get("owner") or {}).get("id")
    if owner != me and not meta.get("collaborative"):
        raise SpotifyError(
            f"playlist {pid} ({meta.get('name')!r}) is owned by {owner!r}, not you ({me!r}); "
            f"Spotify only allows reordering playlists you own or collaborate on"
        )
    return meta


def write_backup(backup_dir: Path, pid: str, name: str | None, snapshot: str | None, items: list[dict]) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = backup_dir / f"{stamp}_{pid}.json"
    path.write_text(
        json.dumps(
            {"playlist_id": pid, "name": name, "snapshot_id": snapshot, "saved_at": stamp, "items": items},
            indent=1,
        ),
        encoding="utf-8",
    )
    return path


def shuffle_playlist(sp, pid: str, me: str, state: State, today: int, dry_run: bool, backup_dir: Path) -> None:
    meta = check_access(sp, pid, me)
    name = meta.get("name") or pid
    snap = meta.get("snapshot_id")
    rec = state.get(pid)
    unchanged = bool(rec and snap and rec.get("snapshot_id") == snap)
    pending = bool(rec and rec.get("pending"))

    if unchanged and (pending or not refresh_due(pid, rec, today)):
        # Spotify says the playlist is exactly as we left it, so we already know its contents.
        uris = list(rec["uris"])
        how = "finishing an interrupted write" if pending else "contents unchanged since last run"
        if write_cost(len(uris)) > sp.remaining:
            raise Deferred(f"needs {write_cost(len(uris))} calls, {int(sp.remaining)} left in this run's budget")
        backup_items = [{"uri": u, "name": None, "dropped": None} for u in uris]
        dropped: list[dict] = []
        full_read_day = rec.get("full_read_day")
    else:
        entries = get_items(sp, pid, reserve_for_writes=not dry_run)
        n = len(entries)
        keep = [entry_uri(e) for e in entries if drop_reason(e) is None]
        dropped = [e for e in entries if drop_reason(e) is not None]
        backup_items = [{"uri": entry_uri(e), "name": entry_name(e), "dropped": drop_reason(e)} for e in entries]
        full_read_day = today

        if n and len(dropped) / n > MAX_DROP_FRACTION:
            raise SpotifyError(
                f"{name}: {len(dropped)} of {n} items would be dropped as unavailable. That is more "
                f"than {MAX_DROP_FRACTION:.0%}, which suggests an API problem; playlist left unchanged"
            )
        if pending:
            # A write was interrupted and the playlist was also changed since. Keep everything
            # we meant to write, plus anything added in the meantime.
            extras = Counter(keep) - Counter(rec["uris"])
            uris = list(rec["uris"]) + list(extras.elements())
            how = "repairing an interrupted write"
        else:
            last_count = len(rec["uris"]) if rec else 0
            if last_count and n < MIN_KEEP_FRACTION * last_count:
                raise SpotifyError(
                    f"{name}: has {n} items but had {last_count} after the last run. Shrinking by "
                    f"more than {1 - MIN_KEEP_FRACTION:.0%} looks like damage, so it was left unchanged. "
                    f"If the cleanup was deliberate, delete .state/ (or the Actions cache) to accept it"
                )
            uris = keep
            how = "re-read" if rec else "first read"

    if len(uris) < 2 and not dropped:
        log(f"- {name}: {len(uris)} item(s), nothing to shuffle")
        return

    _rng.shuffle(uris)  # uniform Fisher-Yates
    drop_note = f", dropping {len(dropped)} unavailable" if dropped else ""

    if dry_run:
        log(f"- {name}: {len(uris)} items ({how}), would shuffle{drop_note}")
        for e in dropped:
            log(f"    would drop: {entry_name(e) or entry_uri(e) or '(unknown)'} [{drop_reason(e)}]")
        return

    backup = write_backup(backup_dir, pid, name, snap, backup_items)
    log(f"- {name}: {len(uris)} items ({how}), shuffling{drop_note}")
    for e in dropped:
        log(f"    dropped: {entry_name(e) or entry_uri(e) or '(unknown)'} [{drop_reason(e)}]")

    new_rec = {
        "name": name,
        "uris": uris,
        "snapshot_id": snap,
        "pending": True,
        "full_read_day": full_read_day,
        "last_shuffled": (rec or {}).get("last_shuffled"),
    }
    state.put(pid, new_rec)

    def progress(s: str | None) -> None:
        # Track the playlist's version during the write, so that if it's interrupted the
        # next run can tell whether anyone touched the playlist in between.
        new_rec["snapshot_id"] = s
        state.save()

    final_snap = write_all(sp, pid, uris, progress)

    total = playlist_total(sp, pid)
    if total != len(uris):
        raise SpotifyError(
            f"{name}: expected {len(uris)} items after writing, found {total}. The next run will "
            f"rewrite it; original order saved in {backup}"
        )
    if final_snap is None:
        final_snap = sp.request("GET", f"/playlists/{pid}").get("snapshot_id")
    new_rec.update(
        snapshot_id=final_snap,
        pending=False,
        last_shuffled=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    state.put(pid, new_rec)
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
    if dry_run:
        return
    write_all(sp, pid, uris)
    total = playlist_total(sp, pid)
    if total != len(uris):
        raise SpotifyError(f"{name}: expected {len(uris)} items after restoring, found {total}")
    log("  restored, verified")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def client_from_env(budget: int | None) -> Spotify:
    names = ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN")
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"missing environment variable(s): {', '.join(missing)} (see README)")
    return Spotify(*(os.environ[n] for n in names), budget=budget)


def run(sp, ids: list[str], state: State, today: int, dry_run: bool, backup_dir: Path) -> int:
    me = sp.request("GET", "/me")["id"]
    log(f"Shuffling {len(ids)} playlist(s) for {me}{' (dry run)' if dry_run else ''}")

    # Unfinished writes first, then whatever has waited longest (never-shuffled first),
    # so playlists deferred for budget reasons go first next time.
    def priority(pid: str):
        rec = state.get(pid) or {}
        return (not rec.get("pending"), rec.get("last_shuffled") or "")

    failures, deferred = 0, []
    for i, pid in enumerate(sorted(ids, key=priority)):
        try:
            shuffle_playlist(sp, pid, me, state, today, dry_run, backup_dir)
        except QuotaExceeded as e:
            rest = len(ids) - i
            gh_error(f"{e}. Stopping; {rest} playlist(s) not done this run will go first next run.")
            failures += 1
            break
        except Deferred as e:
            deferred.append(pid)
            name = (state.get(pid) or {}).get("name") or pid
            gh_warning(f"{name}: deferred to the next run ({e})")
        except SpotifyError as e:
            failures += 1
            gh_error(str(e))

    log(f"API calls this run: {sp.calls}" + (f" of a {sp.budget} budget" if sp.budget else ""))
    if failures:
        gh_error(f"{failures} of {len(ids)} playlist(s) failed")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--playlists", type=Path, default=here / "playlists.txt", help="playlist list file")
    p.add_argument("--backup-dir", type=Path, default=here / "backups", help="where to save original orders")
    p.add_argument("--state", type=Path, default=here / ".state" / "state.json", help="state file between runs")
    p.add_argument(
        "--budget",
        type=int,
        default=int(os.environ.get("SPOTIFY_CALL_BUDGET") or DEFAULT_CALL_BUDGET),
        help=f"max Web API calls this run (default {DEFAULT_CALL_BUDGET}, or $SPOTIFY_CALL_BUDGET); 0 = unlimited",
    )
    p.add_argument("--dry-run", action="store_true", help="report what would happen; change nothing")
    p.add_argument(
        "--restore",
        type=Path,
        metavar="BACKUP",
        help="restore one playlist from a backup file, or from the newest backup of "
        "--restore-playlist in a backup directory",
    )
    p.add_argument("--restore-playlist", metavar="PLAYLIST", help="playlist URL/URI/ID, with --restore DIR")
    args = p.parse_args(argv)

    if args.restore:
        backup = find_backup(args.restore, args.restore_playlist)
        sp = client_from_env(None)
        me = sp.request("GET", "/me")["id"]
        restore_playlist(sp, backup, me, args.dry_run)
        return 0

    ids = read_playlist_file(args.playlists)
    if not ids:
        raise SystemExit(f"no playlists listed in {args.playlists}")
    sp = client_from_env(args.budget or None)
    state = State(args.state, readonly=args.dry_run)
    return run(sp, ids, state, today_number(), args.dry_run, args.backup_dir)


def find_backup(path: Path, playlist: str | None) -> Path:
    if path.is_file():
        return path
    if not path.is_dir():
        raise SystemExit(f"{path} is not a backup file or directory")
    pid = parse_playlist_ref(playlist or "")
    if not pid:
        raise SystemExit("--restore with a directory needs --restore-playlist")
    matches = sorted(path.rglob(f"*_{pid}.json"))
    if not matches:
        raise SystemExit(f"no backup for playlist {pid} under {path}")
    return matches[-1]


if __name__ == "__main__":
    sys.exit(main())
