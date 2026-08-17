# TIDAL Playlist Rotator — PySide6 GUI
#
# Build:
#   docker build -t tidal-playlist-rotator .
#
# Run (Linux + X11 — host must allow connections, e.g. xhost +local:docker):
#   docker run --rm -e DISPLAY=$DISPLAY -v /tmp/.X11-unix:/tmp/.X11-unix \
#     -p 8765:8765 -v tidal-data:/home/appuser/.tidal_playlist_rotator \
#     tidal-playlist-rotator
#
# OAuth: register http://<host>:8765/callback in developer.tidal.com; publish 8765; optional env
# TIDAL_DEFAULT_REDIRECT_URI / TIDAL_DEFAULT_SCOPE in compose.
# macOS/Windows Docker Desktop: GUI via X11 is awkward; run the app natively instead.

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QT_QPA_PLATFORM=xcb \
    QT_X11_NO_MITSHM=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libegl1 \
    libxcb-util1 \
    xvfb \
    xauth \
    x11vnc \
    libglib2.0-0 \
    libsm6 \
    libice6 \
    libxkbcommon-x11-0 \
    libxcb-xinerama0 \
    libxcb-cursor0 \
    libxcb-icccm4 \
    libxcb-image0 \
    libxcb-keysyms1 \
    libxcb-randr0 \
    libxcb-render-util0 \
    libxcb-shape0 \
    libxcb-shm0 \
    libxcb-sync1 \
    libxcb-xfixes0 \
    libxcb-xinput0 \
    libxcb-xkb1 \
    libx11-6 \
    libx11-xcb1 \
    libxext6 \
    libxrender1 \
    libfontconfig1 \
    libfreetype6 \
    libdbus-1-3 \
    gosu \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY tidal_playlist_rotator.py notifications.py version.py .
COPY docker-entrypoint.sh /docker-entrypoint.sh

RUN useradd --create-home --uid 1000 appuser \
    && chown -R appuser:appuser /app \
    && chmod +x /docker-entrypoint.sh

# Entrypoint starts as root to chown the named volume (otherwise SQLite cannot create app.db).
ENTRYPOINT ["/docker-entrypoint.sh"]
