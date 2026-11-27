"""Run with: python3 -m unittest discover -s tests"""
import json
import sys
import tempfile
import unittest
import urllib.parse
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import spotify_shuffle as ss  # noqa: E402

ss.log = lambda msg: None  # keep test output readable

PID = "0123456789abcdefghijkl"
ITEMS = f"/playlists/{PID}/items"


class FakeSpotify:
    """In-memory stand-in for the Spotify Web API endpoints the script uses."""

    def __init__(self, entries, owner="me"):
        self.entries = entries
        self.owner = owner
        self.calls = Counter()
        self.writes = []

    def request(self, method, path, params=None, body=None):
        if path.startswith("http"):
            parsed = urllib.parse.urlparse(path)
            path, params = parsed.path.removeprefix("/v1"), dict(urllib.parse.parse_qsl(parsed.query))
        self.calls[(method, path)] += 1

        if path == "/me":
            return {"id": "me"}
        if method == "GET" and path == f"/playlists/{PID}":
            return {"name": "Test", "owner": {"id": self.owner}, "collaborative": False, "snapshot_id": "s0"}
        if path == ITEMS:
            if method == "GET":
                assert params.get("market") == "from_token", "market is required to see is_playable"
                off, lim = int(params["offset"]), int(params["limit"])
                nxt = None
                if off + lim < len(self.entries):
                    nxt = ss.API + f"{ITEMS}?offset={off + lim}&limit={lim}&market=from_token"
                return {"items": self.entries[off : off + lim], "next": nxt}
            assert body is not None and set(body) == {"uris"}, f"unexpected body {body}"
            assert 1 <= len(body["uris"]) <= 100
            assert all(not u.startswith("spotify:local:") for u in body["uris"])
            self.writes += body["uris"]
            if method == "PUT":
                self.entries = [track(u) for u in body["uris"]]
                return {"snapshot_id": "s1"}
            if method == "POST":
                self.entries += [track(u) for u in body["uris"]]
                return {"snapshot_id": "s1"}
        raise AssertionError(f"unexpected {method} {path}")


def track(uri, playable=True):
    return {"is_local": False, "item": {"uri": uri, "name": uri, "is_playable": playable}}


def tracks(n, start=0, playable=True):
    return [track(f"spotify:track:{i:022d}", playable) for i in range(start, start + n)]


def local(name):
    return {"is_local": True, "item": {"uri": f"spotify:local:Artist:Album:{name}:200", "name": name}}


def uris_of(entries):
    return [ss.entry_uri(e) for e in entries]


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


class ShuffleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def run_shuffle(self, fake, dry_run=False):
        ss.shuffle_playlist(fake, PID, "me", dry_run, self.tmp)

    def test_large_playlist_batches(self):
        original = tracks(3237)
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(original)))
        self.assertNotEqual(uris_of(fake.entries), uris_of(original))
        self.assertEqual(fake.calls[("PUT", ITEMS)], 1)
        self.assertEqual(fake.calls[("POST", ITEMS)], 32)  # 100 + 32*100 covers 3237
        self.assertEqual(len(list(self.tmp.glob("*.json"))), 1)

    def test_greyed_out_tracks_dropped(self):
        good, grey = tracks(20), tracks(3, start=100, playable=False)
        fake = FakeSpotify(good[:10] + grey + good[10:])
        self.run_shuffle(fake)
        self.assertEqual(Counter(uris_of(fake.entries)), Counter(uris_of(good)))
        backup = json.loads(next(self.tmp.glob("*.json")).read_text())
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
        self.run_shuffle(fake, dry_run=True)
        self.assertEqual(fake.entries, original)
        self.assertFalse(any(m != "GET" for m, _ in fake.calls))

    def test_not_owner_refused(self):
        fake = FakeSpotify(tracks(5), owner="someone-else")
        with self.assertRaisesRegex(ss.SpotifyError, "owned by"):
            self.run_shuffle(fake)

    def test_restore_brings_back_order_and_greyed_tracks(self):
        original = tracks(150) + tracks(2, start=500, playable=False) + [local("x")]
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        self.assertEqual(len(fake.entries), 150)
        backup = next(self.tmp.glob("*.json"))
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(uris_of(fake.entries), uris_of(original[:152]))  # local file can't come back

    def test_restore_after_truncation(self):
        original = tracks(150)
        fake = FakeSpotify(list(original))
        self.run_shuffle(fake)
        backup = next(self.tmp.glob("*.json"))
        fake.entries = fake.entries[:100]  # simulate a run that died mid-write
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(uris_of(fake.entries), uris_of(original))

    def test_uniformity(self):
        # Every permutation of 3 items should appear ~1/6 of the time.
        counts = Counter()
        for _ in range(6000):
            fake = FakeSpotify(tracks(3))
            ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
            counts[tuple(uris_of(fake.entries))] += 1
        self.assertEqual(len(counts), 6)
        for c in counts.values():
            self.assertTrue(850 < c < 1150, counts)


if __name__ == "__main__":
    unittest.main()
