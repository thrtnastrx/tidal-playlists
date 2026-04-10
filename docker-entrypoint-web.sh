#!/bin/sh
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p /home/appuser/.tidal_playlist_rotator
  chown -R appuser:appuser /home/appuser/.tidal_playlist_rotator
  exec gosu appuser uvicorn web.main:app --host 0.0.0.0 --port "${WEB_PORT:-8080}"
fi
exec uvicorn web.main:app --host 0.0.0.0 --port "${WEB_PORT:-8080}"
