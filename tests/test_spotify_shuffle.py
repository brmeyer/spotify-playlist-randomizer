"""Run with: python3 -m unittest discover -s tests"""
import json
import random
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


class FakeSpotify:
    """In-memory stand-in for the Spotify Web API endpoints the script uses."""

    def __init__(self, entries, owner="me"):
        self.entries = entries
        self.owner = owner
        self.snapshot = 0
        self.calls = Counter()

    def _bump(self):
        self.snapshot += 1
        return {"snapshot_id": f"s{self.snapshot}"}

    def request(self, method, path, params=None, body=None):
        if path.startswith("http"):
            parsed = urllib.parse.urlparse(path)
            path, params = parsed.path.removeprefix("/v1"), dict(urllib.parse.parse_qsl(parsed.query))
        self.calls[(method, path)] += 1

        if path == "/me":
            return {"id": "me"}
        if method == "GET" and path == f"/playlists/{PID}":
            return {"name": "Test", "owner": {"id": self.owner}, "collaborative": False,
                    "snapshot_id": f"s{self.snapshot}"}
        if path == f"/playlists/{PID}/items":
            if method == "GET":
                off, lim = int(params["offset"]), int(params["limit"])
                nxt = None
                if off + lim < len(self.entries):
                    nxt = ss.API + f"/playlists/{PID}/items?offset={off + lim}&limit={lim}"
                return {"items": self.entries[off : off + lim], "next": nxt}
            if method == "PUT" and "uris" in body:
                assert len(body["uris"]) <= 100
                assert all(not u.startswith("spotify:local:") for u in body["uris"])
                self.entries = [self._make(u) for u in body["uris"]]
                return self._bump()
            if method == "PUT":
                s, b, ln = body["range_start"], body["insert_before"], body.get("range_length", 1)
                chunk = self.entries[s : s + ln]
                rest = self.entries[:s] + self.entries[s + ln :]
                b = b if b <= s else b - ln
                self.entries = rest[:b] + chunk + rest[b:]
                return self._bump()
            if method == "POST":
                assert len(body["uris"]) <= 100
                self.entries += [self._make(u) for u in body["uris"]]
                return self._bump()
        raise AssertionError(f"unexpected {method} {path}")

    @staticmethod
    def _make(uri):
        return {"is_local": False, "item": {"uri": uri, "name": uri}}


def tracks(n, start=0):
    return [FakeSpotify._make(f"spotify:track:{i:022d}") for i in range(start, start + n)]


def local(name):
    return {"is_local": True, "item": {"uri": f"spotify:local:Artist:Album:{name}:200", "name": name}}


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


class ReorderMovesTests(unittest.TestCase):
    def test_random_permutations_with_duplicates(self):
        rng = random.Random(42)
        for _ in range(300):
            n = rng.randint(0, 40)
            current = [rng.randint(0, n // 2 + 1) for _ in range(n)]
            target = current[:]
            rng.shuffle(target)
            moves = ss.reorder_moves(current, target)
            self.assertLessEqual(len(moves), max(n - 1, 0))
            cur = current[:]
            for s, b in moves:  # simulate Spotify semantics for range_length=1
                item = cur.pop(s)
                cur.insert(b if b <= s else b - 1, item)
            self.assertEqual(cur, target)

    def test_mismatched_contents_rejected(self):
        with self.assertRaises(ValueError):
            ss.reorder_moves([1, 2], [1, 3])


class ShuffleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_replace_mode_large_playlist(self):
        original = tracks(237)
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
        uris = [ss.entry_uri(e) for e in fake.entries]
        self.assertEqual(Counter(uris), Counter(ss.entry_uri(e) for e in original))
        self.assertNotEqual(uris, [ss.entry_uri(e) for e in original])
        self.assertEqual(fake.calls[("POST", f"/playlists/{PID}/items")], 2)  # 100 + 100 + 37
        self.assertEqual(len(list(self.tmp.glob("*.json"))), 1)

    def test_reorder_mode_keeps_local_files(self):
        original = tracks(30) + [local("a"), local("b")]
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
        self.assertEqual(Counter(map(ss.entry_uri, fake.entries)), Counter(map(ss.entry_uri, original)))
        self.assertEqual(fake.calls[("POST", f"/playlists/{PID}/items")], 0)

    def test_unavailable_item_forces_reorder(self):
        original = tracks(10) + [{"is_local": False, "item": None}]
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
        self.assertEqual(len(fake.entries), 11)
        self.assertEqual(fake.calls[("POST", f"/playlists/{PID}/items")], 0)

    def test_dry_run_changes_nothing(self):
        original = tracks(20)
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", True, self.tmp)
        self.assertEqual(fake.entries, original)
        self.assertFalse(any(m != "GET" for m, _ in fake.calls))

    def test_not_owner_refused(self):
        fake = FakeSpotify(tracks(5), owner="someone-else")
        with self.assertRaisesRegex(ss.SpotifyError, "owned by"):
            ss.shuffle_playlist(fake, PID, "me", False, self.tmp)

    def test_restore_round_trip(self):
        original = tracks(150) + [local("x")]
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
        backup = next(self.tmp.glob("*.json"))
        self.assertEqual(json.loads(backup.read_text())["items"][0]["uri"], ss.entry_uri(original[0]))
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(list(map(ss.entry_uri, fake.entries)), list(map(ss.entry_uri, original)))

    def test_restore_after_truncation_uses_replace(self):
        original = tracks(150)
        fake = FakeSpotify(list(original))
        ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
        backup = next(self.tmp.glob("*.json"))
        fake.entries = fake.entries[:100]  # simulate a run that died mid-write
        ss.restore_playlist(fake, backup, "me", False)
        self.assertEqual(list(map(ss.entry_uri, fake.entries)), list(map(ss.entry_uri, original)))

    def test_uniformity(self):
        # Every permutation of 3 items should appear ~1/6 of the time.
        counts = Counter()
        for _ in range(6000):
            fake = FakeSpotify(tracks(3))
            ss.shuffle_playlist(fake, PID, "me", False, self.tmp)
            counts[tuple(map(ss.entry_uri, fake.entries))] += 1
        self.assertEqual(len(counts), 6)
        for c in counts.values():
            self.assertTrue(850 < c < 1150, counts)


if __name__ == "__main__":
    unittest.main()
