#!/bin/sh
set -e

# Headless: virtual framebuffer so Qt's xcb platform can connect (no physical monitor).
# Set USE_XVFB=0 and pass host DISPLAY + /tmp/.X11-unix mount for real desktop X11 (see docker-compose.host-x11.yml).
if [ "${USE_XVFB:-1}" = "1" ] || [ "${USE_XVFB:-}" = "true" ]; then
  export DISPLAY=:99
  Xvfb :99 -screen 0 1280x720x24 -nolisten tcp &
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 25 30 35 40 45 50; do
    if [ -S "/tmp/.X11-unix/X99" ]; then
      break
    fi
    sleep 0.1
  done
  if [ ! -S "/tmp/.X11-unix/X99" ]; then
    echo "docker-entrypoint: Xvfb did not create /tmp/.X11-unix/X99" >&2
    exit 1
  fi
fi

exec python3 /app/tidal_playlist_rotator_v6_6.py "$@"
