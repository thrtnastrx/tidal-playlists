#!/bin/sh
set -e

# Headless: virtual framebuffer so Qt's xcb can connect. Use xvfb-run -a so each
# start picks a *free* display (avoids "Server is already active for display 99"
# and stale /tmp/.X99-lock after container restarts).
# Set USE_XVFB=0 and use docker-compose.host-x11.yml for a real host X11 session.
if [ "${USE_XVFB:-1}" = "1" ] || [ "${USE_XVFB:-}" = "true" ]; then
  exec xvfb-run -a -s "-screen 0 1280x720x24 -nolisten tcp" \
    python3 /app/tidal_playlist_rotator_v6_6.py "$@"
else
  exec python3 /app/tidal_playlist_rotator_v6_6.py "$@"
fi
