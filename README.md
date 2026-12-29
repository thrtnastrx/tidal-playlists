# TIDAL Playlist Rotator

PySide6 desktop app (plus an optional browser UI) that picks random tracks from a **source playlist** or **My Collection** and writes them into one or more **target playlists** on a schedule. Uses the official [TIDAL Open API](https://developer.tidal.com/) (`openapi.tidal.com/v2`), not UI automation.

**Repository:** https://github.com/thrtnastrx/tidal-playlists

## Screenshots

Browser UI rotation job: My Collection as the source, one or more target playlists, repeat avoidance, and the scheduler.

![Browser UI rotation job](docs/screenshots/web-rotation-job.png)

Browser UI notifications and live log. The ntfy topic URL is left blank in the screenshot.

![Browser UI ntfy notifications and log](docs/screenshots/web-notifications-log.png)

## What it does

- **Source:** a playlist you own, or **My Collection** (favorited/saved tracks via `userCollectionTracks`). My Collection is cached locally after the first full download; later runs only page newest favorites until they hit the cache. A full refresh runs at least weekly so unfavorites drop out.
- **Targets:** check **one or more** playlists; each target gets its **own** random pick every run (not the same list copied to every playlist).
- **Repeat avoidance:** optionally skip tracks that appeared in recent successful runs for that target (stored in local SQLite history).
- **Scheduler:** while the app is running, run the job every N hours when **Enable auto-refresh** is on.
- **Notifications:** after a successful run, send **email (SMTP)** and/or **HTTP push** (e.g. [ntfy.sh](https://ntfy.sh)) with each target playlist name and track list.

Data (OAuth tokens, job config, run history) lives in `~/.tidal_playlist_rotator/` (SQLite). In Docker this is the named volume `tidal_rotator_data`.

## TIDAL developer setup

1. Create an app at [developer.tidal.com](https://developer.tidal.com/).
2. Enable these scopes (portal names):

   ```
   user.read collection.read collection.write playlists.read playlists.write
   ```

   `user.read` helps resolve My Collection; re-login after changing scopes.

3. Register **Redirect URI(s)** — must match exactly (host, port, path):

   | UI | Redirect URI |
   |----|----------------|
   | Qt desktop / Docker GUI | `http://<HOST>:8765/callback` |
   | Browser UI (`tidal-web`) | `http://<HOST>:8080/auth/callback` |

   Examples:

   - Local laptop: `http://127.0.0.1:8765/callback`
   - Docker server: `http://172.16.20.208:8765/callback` (use your real IP or DNS name)

4. Enter **Client ID**, **Client Secret**, **Redirect URI**, and **Scope** in the app (API Settings), then **Login to TIDAL**.

   If the browser cannot reach the callback (firewall), paste the full redirect URL from the address bar when prompted.

## Run natively (macOS / Linux)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 tidal_playlist_rotator.py
```

## Docker (recommended for a server)

### First-time setup

```bash
git clone https://github.com/thrtnastrx/tidal-playlists.git
cd tidal-playlists

cp .env.example .env
# Edit .env — redirect URI, notifications, etc.

docker compose up --build -d
```

### Services and ports

| Service | Port | Purpose |
|---------|------|---------|
| `tidal-playlist-rotator` | **8765** | OAuth callback for Qt app |
| `tidal-playlist-rotator` | **5900** | VNC (headless GUI; Xvfb inside container) |
| `tidal-web` (optional) | **8080** | Browser UI |

- **Headless server (default):** connect a VNC client to `<server-ip>:5900` to use the Qt GUI. Set `VNC_PASSWORD` in `.env` on untrusted networks.
- **Host X11 (Linux desktop):** `xhost +local:docker` then  
  `docker compose -f docker-compose.yml -f docker-compose.host-x11.yml up --build`
- **Browser UI only:** `docker compose up -d --build tidal-web` → open `http://<server>:8080`

### Configuration via `.env`

Docker Compose reads a **`.env`** file in this directory automatically. Use it for secrets and server-specific values.

```bash
cp .env.example .env
nano .env
```

**Important:** do **not** put variables like `TIDAL_NOTIFY_ENABLED` or `TIDAL_NTFY_URL` at the **top level** of `docker-compose.yml` (next to `services:`). Compose will reject that. Put them in **`.env`** only (or export them in the shell before `docker compose up`).

| Variable | Description |
|----------|-------------|
| `TIDAL_DEFAULT_REDIRECT_URI` | Default redirect if not yet saved in SQLite |
| `TIDAL_DEFAULT_SCOPE` | Default scope string if not yet saved |
| `TIDAL_NOTIFY_ENABLED` | `1` / `true` to enable notifications via env |
| `TIDAL_NTFY_URL` | Push URL, e.g. `https://ntfy.sh/your-secret-topic` |
| `TIDAL_PUSH_URL` | Alias for push URL |
| `TIDAL_EMAIL_TO` | Comma-separated recipient addresses |
| `TIDAL_EMAIL_FROM` | SMTP From address |
| `SMTP_HOST` | SMTP server |
| `SMTP_PORT` | Usually `587` (STARTTLS) or `465` (SSL) |
| `SMTP_USER` / `SMTP_PASSWORD` | SMTP credentials |
| `WEB_SECRET_KEY` | Session secret for `tidal-web` (change in production) |
| `VNC_PASSWORD` | Optional VNC password |

You can also configure notifications in the Qt app under **Notifications (after rotation)**; settings are saved with **Save Job**.

### Updating on a running server

If the app is deployed at `~/aa-lab/tidal-playlists` (or any clone path):

```bash
cd ~/aa-lab/tidal-playlists
git pull origin main
docker compose config    # validate compose file
docker compose up --build -d
docker compose logs tidal-playlist-rotator --tail 30
```

One-liner:

```bash
cd ~/aa-lab/tidal-playlists && git pull origin main && docker compose up --build -d
```

OAuth tokens and job settings persist in the **`tidal_rotator_data`** volume across rebuilds. You only need to log in again if you change scopes or delete the volume.

**Verify the update:** the main entrypoint should be `tidal_playlist_rotator.py` (not older `tidal_playlist_rotator_v6_6.py` files).

If this directory was originally part of a larger `aa-lab` monorepo, prefer tracking this standalone repo:

```bash
cd ~/aa-lab
docker compose -f tidal-playlists/docker-compose.yml down   # if running from nested path
git clone https://github.com/thrtnastrx/tidal-playlists.git tidal-playlists-new
# migrate .env, then swap directories if desired
```

## Using the Qt app

1. **Save API Settings** → **Login to TIDAL** → **Refresh Playlists**.
2. **Source:** Playlist or **My Collection (saved tracks)**.
3. **Target Playlists:** check every playlist that should be updated each run.
4. Set track count, interval, repeat avoidance, and notifications as needed.
5. **Save Job**, then **Run Now** or enable **auto-refresh while app is open**.

After a successful run, notifications (if enabled) list each target playlist and its tracks (up to the configured max per playlist).

## Project layout

```
tidal_playlist_rotator.py   # Main PySide6 application
notifications.py            # Email / push notification helpers
version.py                  # App version (__version__) — bump when shipping changes
web/                        # Optional FastAPI browser UI
Dockerfile                  # Qt + VNC container
Dockerfile.web              # Browser UI container
docker-compose.yml
docker-compose.host-x11.yml # Optional host X11 override
.env.example                # Template for server .env
requirements.txt            # Qt app dependencies
requirements-web.txt        # Web UI dependencies
docs/screenshots/           # Browser UI screenshots used in this README
```

## Versioning

The app version lives in `version.py` (`__version__`, semver like `1.0.0`). It appears on the web UI header and in the desktop window title. Bump it when you ship a meaningful change (patch for fixes, minor for features, major for breaking changes).

## Pushing changes to GitHub

From the repo root (`tidal-playlists` on `main`):

```bash
git status
git add -A
git commit -m "Describe why you made the change."
git push origin main
```

Repo URL: https://github.com/thrtnastrx/tidal-playlists

## Troubleshooting

| Problem | What to check |
|---------|----------------|
| `additional properties 'TIDAL_…' not allowed` | Move those keys from `docker-compose.yml` into `.env` |
| Playlists not on GitHub / wrong branch | Open branch `main` at https://github.com/thrtnastrx/tidal-playlists |
| OAuth callback never arrives | Firewall allows **TCP 8765** (or **8080** for web); redirect URI matches portal exactly |
| My Collection empty / 400 errors | `collection.read` + `user.read` enabled; log in again after scope changes |
| Container exits immediately | `docker compose logs tidal-playlist-rotator` |

## License

Use and modify as you like for personal/lab use; TIDAL API use is subject to [TIDAL’s developer terms](https://developer.tidal.com/).
