#!/bin/sh
set -e

# Named volumes are often root-owned; app runs as appuser and needs write access for SQLite.
if [ "$(id -u)" = "0" ]; then
  mkdir -p /home/appuser/.tidal_playlist_rotator
  chown -R appuser:appuser /home/appuser/.tidal_playlist_rotator
  exec gosu appuser "$0" "$@"
fi

# Headless: Xvfb :99 + optional x11vnc on 5900 so you can use a VNC client to see the Qt GUI.
# Set USE_XVFB=0 and use docker-compose.host-x11.yml to use the host's real X11 instead.
if [ "${USE_XVFB:-1}" = "1" ] || [ "${USE_XVFB:-}" = "true" ]; then
  export DISPLAY=:99
  rm -f /tmp/.X99-lock "/tmp/.X11-unix/X99" 2>/dev/null || true
  Xvfb :99 -screen 0 1280x720x24 -nolisten tcp &
  i=0
  while [ "$i" -lt 100 ]; do
    if [ -S "/tmp/.X11-unix/X99" ]; then
      break
    fi
    i=$((i + 1))
    sleep 0.1
  done
  if [ ! -S "/tmp/.X11-unix/X99" ]; then
    echo "docker-entrypoint: Xvfb did not create /tmp/.X11-unix/X99" >&2
    exit 1
  fi

  if [ "${VNC_ENABLED:-1}" = "1" ] || [ "${VNC_ENABLED:-}" = "true" ]; then
    if [ -n "${VNC_PASSWORD:-}" ]; then
      x11vnc -display :99 -forever -shared -listen 0.0.0.0 -rfbport 5900 -passwd "$VNC_PASSWORD" &
    else
      x11vnc -display :99 -forever -shared -nopw -listen 0.0.0.0 -rfbport 5900 &
    fi
  fi

  exec python3 /app/tidal_playlist_rotator_v6_6.py "$@"
else
  exec python3 /app/tidal_playlist_rotator_v6_6.py "$@"
fi
