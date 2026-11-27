"""Run with: python3 -m unittest discover -s tests"""
import json
import math
import sys
import tempfile
import unittest
import urllib.parse
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import spotify_shuffle as ss  # noqa: E402

ss.log = lambda msg: None  # keep test output readable
ss.gh_warning = lambda msg: None
ss.gh_error = lambda msg: None
ss.time.sleep = lambda s: None  # no real backoff waits in tests

PID = "0123456789abcdefghijkl"
ITEMS = f"/playlists/{PID}/items"
DAY = 20000


class FakeSpotify:
    """In-memory stand-in for the Spotify Web API endpoints the script uses."""

    def __init__(self, entries, owner="me", budget=None):
        self.entries = entries
        self.owner = owner
        self.budget = budget
        self.version = 0
        self.calls = 0
        self.log = Counter()
        self.writes = []
        self.quota_after = None  # raise QuotaExceeded once more than this many calls are made
        self.post_failures = []  # per POST: True = fails but lands, False = fails and doesn't

    @property
    def remaining(self):
        return math.inf if self.budget is None else self.budget - self.calls

    def snap(self):
        return f"s{self.version}"

    def user_edit(self, entries):
        self.entries = entries
        self.version += 1

    def request(self, method, path, params=None, body=None):
        if self.remaining <= 0:
            raise ss.Deferred("budget used up")
        self.calls += 1
        if self.quota_after is not None and self.calls > self.quota_after:
            raise ss.QuotaExceeded("quota used up", 429)
        if path.startswith("http"):
            parsed = urllib.parse.urlparse(path)
            path, params = parsed.path.removeprefix("/v1"), dict(urllib.parse.parse_qsl(parsed.query))
        self.log[(method, path, (params or {}).get("limit"))] += 1

        if path == "/me":
            return {"id": "me"}
        if method == "GET" and path == f"/playlists/{PID}":
            return {"name": "Test", "owner": {"id": self.owner}, "collaborative": False, "snapshot_id": self.snap()}
        if path == ITEMS:
            if method == "GET":
                assert params.get("market") == "from_token", "market is required to see is_playable"
                off, lim = int(params["offset"]), int(params["limit"])
                assert lim <= 50
                return {"items": self.entries[off : off + lim], "total": len(self.entries), "next": None}
            assert body is not None and set(body) == {"uris"}, f"unexpected body {body}"
            assert 1 <= len(body["uris"]) <= 100
            assert all(not u.startswith("spotify:local:") for u in body["uris"])
            new = [track(u) for u in body["uris"]]
            if method == "PUT":
                self.entries = new
            elif method == "POST":
                if self.post_failures:
                    landed = self.post_failures.pop(0)
                    if landed:
                        self.entries += new
                        self.version += 1
                    raise ss.SpotifyError("HTTP 503", 503, ambiguous=True)
                self.entries += new
            self.writes += body["uris"]
            self.version += 1
            return {"snapshot_id": self.snap()}
        raise AssertionError(f"unexpected {method} {path}")

    def reads(self):
        """Full-page item reads (not the 1-item count checks)."""
        return sum(c for (m, p, lim), c in self.log.items() if m == "GET" and p == ITEMS and lim != 1)

    def reset_counts(self):
        self.calls = 0
        self.log.clear()
        self.writes = []


def track(uri, playable=True):
    return {"is_local": False, "item": {"uri": uri, "name": uri, "is_playable": playable}}


def tracks(n, start=0, playable=True):
    return [track(f"spotify:track:{i:022d}", playable) for i in range(start, start + n)]


def local(name):
    return {"is_local": True, "item": {"uri": f"spotify:local:Artist:Album:{name}:200", "name": name}}


def uris_of(entries):
    return [ss.entry_uri(e) for e in entries]


def quiet_day(after, rec):
    """First day after `after` that is not a weekly re-read day for PID."""
    d = after + 1
    while ss.refresh_due(PID, rec, d):
        d += 1
    return d


class ParseTests(unittest.TestCase):
    def test_accepted_forms(self):
        for line in [
            f"https://open.spotify.com/playlist/{PID}",
            f"https://open.spotify.com/playlist/{PID}?si=abc123",
            f"https://open.spotify.com/intl-de/playlist/{PID}?si=x",
            f"spotify:playlist:{PID}",
            f"spotify:user:someone:playlist:{PID}",
            PID,
            f"   {PID}   Road trip mix",
        ]:
            self.assertEqual(ss.parse_playlist_ref(line), PID, line)

    def test_ignored_lines(self):
        for line in ["", "   ", "# comment", "  # indented comment"]:
            self.assertIsNone(ss.parse_playlist_ref(line))

    def test_rejects_albums_and_garbage(self):
        with self.assertRaisesRegex(ValueError, "album"):
            ss.parse_playlist_ref(f"https://open.spotify.com/album/{PID}")
        with self.assertRaisesRegex(ValueError, "album"):
            ss.parse_playlist_ref(f"spotify:album:{PID}")
        with self.assertRaises(ValueError):
            ss.parse_playlist_ref("not-an-id")

    def test_file_dedupes(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(f"# hi\n{PID}\nspotify:playlist:{PID}\n")
        self.assertEqual(ss.read_playlist_file(Path(f.name)), [PID])

    def test_quota_error_detection(self):
        self.assertTrue(ss._is_quota_error('{"error":{"status":429,"reason":"QUOTA_EXCEEDED"}}'))
        self.assertTrue(ss._is_quota_error('{"reason":"QUOTA_EXCEEDED"}'))
        self.assertFalse(ss._is_quota_error('{"error":{"status":429,"message":"Too many requests"}}'))
        self.assertFalse(ss._is_quota_error("not json"))

    def test_refresh_days_are_spread_out(self):
        ids = [f"{i:022d}" for i in range(70)]
        days = Counter(next(d for d in range(7) if ss.refresh_due(p, {"full_read_day": -1}, DAY + d)
                            and (DAY + d + ss.zlib.crc32(p.encode())) % 7 == 0) for p in ids)
        self.assertGreaterEqual(len(days), 5)


class ShuffleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = ss.State(self.tmp / "state.json")

    def run_shuffle(self, fake, day=DAY, dry_run=False, state=None):
        ss.shuffle_playlist(fake, PID, "me", state or self.state, day, dry_run, self.tmp / "backups")

    def reload_state(self):
        return ss.State(self.tmp / "state.json")

    # --- basics -------------------------------------------------------------

    def test_large_playlist_batches(self):
        original = tracks(3237)
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))
        self.assertNotEqual(uris_of(fake.entries), uris_of(original))
        self.assertEqual(fake.log[("PUT", ITEMS, None)], 1)
        self.assertEqual(fake.log[("POST", ITEMS, None)], 32)
        self.assertEqual(fake.reads(), 65)
        self.assertEqual(fake.calls, 1 + 65 + 33 + 1)  # meta + reads + writes + count check
        self.assertFalse(self.reload_state().get(PID)["pending"])

    def test_greyed_out_tracks_dropped(self):
        good, grey = tracks(20), tracks(3, start=100, playable=False)
        fake = FakeSpotify(good[:10] + grey + good[10:])
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(good)))
        backup = json.loads(next((self.tmp / "backups").glob("*.json")).read_text())
        self.assertEqual(len(backup["items"]), 23)
        self.assertEqual(sum(1 for it in backup["items"] if it["dropped"]), 3)

    def test_local_and_empty_items_dropped(self):
        good = tracks(10)
        fake = FakeSpotify(good + [local("a"), {"is_local": False, "item": None}])
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(good)))

    def test_missing_is_playable_counts_as_available(self):
        entry = {"is_local": False, "item": {"uri": "spotify:track:" + "x" * 22, "name": "x"}}
        self.assertIsNone(ss.drop_reason(entry))

    def test_relinked_track_written_as_original(self):
        relinked = {
            "is_local": False,
            "item": {"uri": "spotify:track:" + "B" * 22, "is_playable": True,
                     "linked_from": {"uri": "spotify:track:" + "A" * 22}},
        }
        fake = FakeSpotify(tracks(5) + [relinked])
        self.run_shuffle(fake)
        self.assertIn("spotify:track:" + "A" * 22, fake.writes)
        self.assertNotIn("spotify:track:" + "B" * 22, fake.writes)

    def test_refuses_when_most_items_would_be_dropped(self):
        original = tracks(10) + tracks(11, start=100, playable=False)
        fake = FakeSpotify(list(original))
        with self.assertRaisesRegex(ss.SpotifyError, "would be dropped"):
            self.run_shuffle(fake)
        self.assertEqual(fake.entries, original)
        self.assertEqual(fake.writes, [])

    def test_all_greyed_out_is_refused_not_emptied(self):
        original = tracks(3, playable=False)
        fake = FakeSpotify(list(original))
        with self.assertRaises(ss.SpotifyError):
            self.run_shuffle(fake)
        self.assertEqual(fake.entries, original)

    def test_dry_run_changes_nothing(self):
        original = tracks(20) + tracks(2, start=50, playable=False)
        fake = FakeSpotify(list(original))
        ro = ss.State(self.tmp / "state.json", readonly=True)
        self.run_shuffle(fake, dry_run=True, state=ro)
        self.assertEqual(fake.entries, original)
        self.assertFalse(any(m != "GET" for m, _, _ in fake.log))
        self.assertFalse((self.tmp / "state.json").exists())

    def test_not_owner_refused(self):
        fake = FakeSpotify(tracks(5), owner="someone-else")
        with self.assertRaisesRegex(ss.SpotifyError, "owned by"):
            self.run_shuffle(fake)

    # --- remembering playlists between runs ---------------------------------

    def test_unchanged_playlist_is_not_reread(self):
        original = tracks(1000)
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        first_order = uris_of(fake.entries)
        fake.reset_counts()

        day = quiet_day(DAY, self.reload_state().get(PID))
        self.run_shuffle(fake, day=day, state=self.reload_state())
        self.assertEqual(fake.reads(), 0)
        self.assertEqual(fake.calls, 1 + 10 + 1)  # meta + writes + count check
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))
        self.assertNotEqual(uris_of(fake.entries), first_order)

    def test_edited_playlist_is_reread(self):
        fake = FakeSpotify(tracks(300))
        self.run_shuffle(fake)
        fake.user_edit(fake.entries + tracks(5, start=900))
        fake.reset_counts()
        self.run_shuffle(fake, day=quiet_day(DAY, self.reload_state().get(PID)), state=self.reload_state())
        self.assertEqual(fake.reads(), 7)
        self.assertEqual(len(fake.entries), 305)

    def test_weekly_reread_catches_newly_greyed_tracks(self):
        fake = FakeSpotify(tracks(100))
        self.run_shuffle(fake)
        victim = fake.entries[0]["item"]["uri"]
        fake.entries[0]["item"]["is_playable"] = False  # availability changes don't bump snapshot_id
        day = DAY + 1
        while not ss.refresh_due(PID, self.reload_state().get(PID), day):
            day += 1
        self.run_shuffle(fake, day=day, state=self.reload_state())
        self.assertEqual(len(fake.entries), 99)
        self.assertNotIn(victim, uris_of(fake.entries))

    def test_shrunken_playlist_is_left_alone(self):
        fake = FakeSpotify(tracks(200))
        self.run_shuffle(fake)
        fake.user_edit(fake.entries[:60])
        fake.reset_counts()
        with self.assertRaisesRegex(ss.SpotifyError, "Shrinking"):
            self.run_shuffle(fake, day=quiet_day(DAY, self.reload_state().get(PID)), state=self.reload_state())
        self.assertEqual(fake.writes, [])

    # --- failures during writes ---------------------------------------------

    def test_quota_hit_mid_write_is_finished_next_run(self):
        original = tracks(450)
        fake = FakeSpotify(list(original))
        fake.quota_after = 1 + 9 + 2  # meta, 9 reads, PUT, one POST, then quota runs out
        with self.assertRaises(ss.QuotaExceeded):
            self.run_shuffle(fake)
        self.assertEqual(len(fake.entries), 200)
        self.assertTrue(self.reload_state().get(PID)["pending"])

        fake.quota_after = None
        fake.reset_counts()
        self.run_shuffle(fake, day=DAY + 1, state=self.reload_state())
        self.assertEqual(fake.reads(), 0)  # healed from saved state, no re-read
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))
        self.assertFalse(self.reload_state().get(PID)["pending"])

    def test_interrupted_write_plus_user_edit_keeps_both(self):
        original = tracks(450)
        fake = FakeSpotify(list(original))
        fake.quota_after = 12
        with self.assertRaises(ss.QuotaExceeded):
            self.run_shuffle(fake)
        added = tracks(1, start=999)
        fake.user_edit(fake.entries + added)
        fake.quota_after = None
        self.run_shuffle(fake, day=DAY + 1, state=self.reload_state())
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original + added)))

    def test_lost_add_response_that_landed_is_not_duplicated(self):
        original = tracks(350)
        fake = FakeSpotify(list(original))
        fake.post_failures = [True]
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))

    def test_failed_add_that_did_not_land_is_retried(self):
        original = tracks(350)
        fake = FakeSpotify(list(original))
        fake.post_failures = [False, False]
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))

    def test_budget_too_small_defers_before_any_write(self):
        original = tracks(1000)
        fake = FakeSpotify(list(original), budget=25)  # needs 1 + 20 reads + 11 writes
        with self.assertRaises(ss.Deferred):
            self.run_shuffle(fake)
        self.assertEqual(fake.writes, [])
        self.assertEqual(fake.reads(), 1)  # gave up after the first page
        self.assertEqual(fake.entries, original)

    # --- restore ------------------------------------------------------------

    def test_restore_brings_back_order_and_greyed_tracks(self):
        original = tracks(150) + tracks(2, start=500, playable=False) + [local("x")]
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        self.assertEqual(len(fake.entries), 150)
        backup = ss.find_backup(self.tmp / "backups", f"spotify:playlist:{PID}")
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(uris_of(fake.entries), uris_of(original[:152]))  # local file can't come back

    def test_restore_after_truncation(self):
        original = tracks(150)
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        backup = next((self.tmp / "backups").glob("*.json"))
        fake.entries = fake.entries[:100]  # simulate a run that died mid-write
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(uris_of(fake.entries), uris_of(original))

    def test_restore_reads_old_backup_format(self):
        original = tracks(120)
        old = {"playlist_id": PID, "name": "Test", "snapshot_id": "x", "saved_at": "x",
               "items": [{"uri": ss.entry_uri(e), "name": None, "is_local": False} for e in original]}
        f = self.tmp / f"20261127T193536Z_{PID}.json"
        f.write_text(json.dumps(old))
        fake = FakeSpotify(tracks(30))
        ss.restore_playlist(fake, ss.find_backup(self.tmp, PID), "me", False)
        self.assertEqual(uris_of(fake.entries), uris_of(original))

    # --- randomness ---------------------------------------------------------

    def test_uniformity(self):
        # Every permutation of 3 items should appear ~1/6 of the time.
        counts = Counter()
        for _ in range(6000):
            fake = FakeSpotify(tracks(3))
            ss.shuffle_playlist(fake, PID, "me", ss.State(None), DAY, False, self.tmp / "backups")
            counts[tuple(uris_of(fake.entries))] += 1
        self.assertEqual(len(counts), 6)
        for c in counts.values():
            self.assertTrue(850 < c < 1150, counts)


if __name__ == "__main__":
    unittest.main()
