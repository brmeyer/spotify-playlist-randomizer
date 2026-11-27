# Spotify Playlist Randomizer

Gives a list of Spotify playlists a new, **purely random order** every day, using a free GitHub Actions schedule.

This changes the playlist's actual stored order, which is the order you see in the app and the order played with shuffle off. It is a uniform random permutation: every ordering is equally likely, with no weighting, artist spreading, or "smart" heuristics.

- `playlists.txt`: the playlists to shuffle (URLs, URIs, or IDs, one per line).
- `spotify_shuffle.py`: the shuffler. Uses only the Python standard library, so there is nothing to install.
- `auth.py`: one-time local login that produces a refresh token.
- `.github/workflows/shuffle.yml`: the daily run (09:23 UTC) plus a manual "Run workflow" button.

## Setup (one time, about 10 minutes)

### 1. Create a Spotify app
1. Go to <https://developer.spotify.com/dashboard> and **Create app**.
   - Redirect URI: `http://127.0.0.1:8888/callback` (exactly this; Spotify no longer accepts `localhost`).
   - APIs used: **Web API**.
2. Open the app's **Settings** and copy the **Client ID** and **Client secret**.

Spotify requires the app owner to have **Premium** for Development Mode apps, which is all you need for personal use.

### 2. Get a refresh token (on your own machine, with a browser)
```bash
SPOTIFY_CLIENT_ID=xxx SPOTIFY_CLIENT_SECRET=yyy python3 auth.py
```
Log in and approve. The script prints a refresh token. Treat it like a password.

### 3. Add GitHub repository secrets
In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Value |
|---|---|
| `SPOTIFY_CLIENT_ID` | from step 1 |
| `SPOTIFY_CLIENT_SECRET` | from step 1 |
| `SPOTIFY_REFRESH_TOKEN` | from step 2 |

### 4. List your playlists
Paste share links into `playlists.txt` (in Spotify: **… → Share → Copy link to playlist**), commit, and push. You can only reorder playlists you own or collaborate on. Album links are rejected.

### 5. Test it
Go to **Actions → Shuffle playlists → Run workflow**, and tick **Dry run** first. The log shows each playlist's size and lists any greyed-out tracks that would be removed. Then run it for real, or wait for the daily schedule. A dry run reads every playlist, which uses a lot of the daily quota (see below), so don't run one on the same day as a real first run.

## How it writes

The shuffled list is written back in batches of 100, Spotify's maximum per request. Spotify resets each track's **"date added"** when this happens.

**Greyed-out tracks are removed.** Tracks that are unavailable in your account's country, or pulled from Spotify, aren't re-added. Neither are local files. Every run logs what it drops, and the backup keeps them, so `--restore` can put greyed-out tracks back. Local files can't be added through the API at all.

As a safety check, if more than half of a playlist would be dropped, that playlist is left untouched and the run fails. That usually means a Spotify outage or API change, not a playlist that's really mostly greyed out.

After every write, the playlist's track count is checked. A mismatch fails the run, and the next run rewrites that playlist.

## Staying within Spotify's daily quota

Development Mode apps get a daily API quota that Spotify doesn't publish. In practice it ran out at about **800 calls in 24 hours**, shared by every app on your developer account. Reading a playlist costs 1 call per 50 tracks and writing costs 1 per 100, so reading *and* writing large playlists every day doesn't fit. The script works around this:

- **It remembers each playlist between runs** in a state file (`.state/`, kept in the Actions cache). When Spotify says a playlist hasn't changed since the last run, the script skips reading it and only writes. That's about **1 call per 100 tracks per day**.
- **Each playlist is re-read once a week anyway**, to catch tracks that have since gone grey. Each playlist gets a different weekday, so these re-reads are spread out. A playlist is also re-read whenever you edit it.
- **There's a per-run call budget**, 600 by default. A playlist is only started if its whole write fits in what's left, so the quota can't run out halfway through a write. Playlists that don't fit wait for the next run and go first then. To change the budget, set a repository variable `SPOTIFY_CALL_BUDGET` (**Settings → Secrets and variables → Actions → Variables**).
- **If a write is interrupted anyway** (the quota runs out or Spotify errors), the state records it, and the next run finishes that playlist before anything else.
- **If a playlist shrinks by more than half** since the last run, it's left alone and the run fails, since that looks like damage. If you deleted the tracks on purpose, delete the `shuffle-state-…` entries under **Actions → Caches** and it will accept the new size.

Each run ends by logging `API calls this run: N`. The first run reads everything, so expect roughly 1 call per 50 tracks + 1 per 100. After that, a day is roughly 1 per 100. **Dry runs read every playlist** that isn't already remembered, so they cost about as much as a first run.

## Backups and undo

Before changing a playlist, its original order is saved to `backups/`. In Actions, these files are uploaded as a run artifact and kept for 14 days.

**To undo a run from GitHub:** go to **Actions → Shuffle playlists → Run workflow** and fill in:
- **restore_run_id**: the run ID, the number at the end of that run's page URL (`…/actions/runs/46057569800`)
- **restore_playlist**: the playlist's link or ID

This puts that playlist back exactly as it was before that run, greyed-out tracks included. Restore one playlist at a time.

**Or locally**, after downloading the run's artifact:

```bash
export SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... SPOTIFY_REFRESH_TOKEN=...
python3 spotify_shuffle.py --restore backups/20261122T092301Z_<playlistid>.json
```

## Running locally

```bash
export SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... SPOTIFY_REFRESH_TOKEN=...
python3 spotify_shuffle.py --dry-run
python3 spotify_shuffle.py
python3 -m unittest discover -s tests     # offline tests, no credentials needed
```

## Notes

- **Cost:** free. A run takes a few minutes at most. In a private repo that uses about 30 of the 2,000 free Actions minutes per month; public repos have unlimited minutes.
- **Use a private repo.** GitHub automatically disables scheduled workflows in *public* repos after 60 days with no commits. Private repos don't have this problem. If you go public, re-enable the workflow from the Actions tab when GitHub emails you about it.
- **Timing:** GitHub's cron can run late by a few minutes to an hour at busy times. To change the time, edit the `cron` line, which is in UTC.
- **If runs fail with `invalid_grant`:** the refresh token was revoked (for example, you removed the app's access in your Spotify account settings). Re-run `auth.py` and update the secret.
- Uses the post-February-2026 Web API endpoints (`/playlists/{id}/items`).
