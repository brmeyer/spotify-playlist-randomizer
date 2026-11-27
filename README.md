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
Go to **Actions → Shuffle playlists → Run workflow**, and tick **Dry run** first. The log shows each playlist and which write method it would use. Then run it for real, or wait for the daily schedule.

## How it writes

The method is chosen automatically for each playlist:

- **replace** (the normal case): the shuffled list is written back in batches of 100, which takes a handful of API calls. Spotify resets each track's **"date added"** when this happens.
- **reorder**: used when a playlist contains **local files** or **unavailable/greyed-out tracks**. These can't be re-added through the API, so a replace would silently delete them. Instead, items are moved one at a time into the random order, so nothing is lost. This takes up to one API call per track and is slower, but it is still well within limits for a daily run.

After every write, the playlist is re-read and checked against the intended order. A mismatch fails the run with an error.

## Backups and undo

Before changing a playlist, its original order is saved to `backups/`. In Actions, these files are uploaded as a run artifact and kept for 14 days. To undo a run, download the artifact from that run's page and use the backup file:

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

- **Cost:** free. A run takes well under a minute for replace-mode playlists. In a private repo that uses about 30 of the 2,000 free Actions minutes per month; public repos have unlimited minutes.
- **Use a private repo.** GitHub automatically disables scheduled workflows in *public* repos after 60 days with no commits. Private repos don't have this problem. If you go public, re-enable the workflow from the Actions tab when GitHub emails you about it.
- **Timing:** GitHub's cron can run late by a few minutes to an hour at busy times. To change the time, edit the `cron` line, which is in UTC.
- **If runs fail with `invalid_grant`:** the refresh token was revoked (for example, you removed the app's access in your Spotify account settings). Re-run `auth.py` and update the secret.
- Uses the post-February-2026 Web API endpoints (`/playlists/{id}/items`).
