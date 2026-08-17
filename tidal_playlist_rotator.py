#!/usr/bin/env python3
"""
TIDAL Playlist Rotator

PySide6 GUI: pick a **playlist** or **My Collection** (saved tracks) as the track pool, choose one or
more **target playlists**, and periodically replace each target with its **own** random subset per run.

Status:
- GUI: implemented
- Local SQLite config/history: implemented
- Scheduler: implemented (runs while app is open)
- TIDAL OAuth/API: openapi.tidal.com v2 — playlists + userCollectionTracks (My Collection); re-login
  after scope changes

Notes:
- Default scopes include user.read + collection.* + playlists.* (portal names). user.read helps resolve
  My Collection resource ids; some catalog calls also need countryCode (see _resolve_user_collection_tracks_resource_id).
- OAuth redirect URI must match developer.tidal.com exactly (e.g. http://HOST:8765/callback on a server).
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from notifications import (
    PlaylistRunSummary,
    default_notification_settings,
    merge_notification_settings,
    send_rotation_notifications,
)
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QSpinBox,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from version import __version__ as APP_VERSION

APP_NAME = "TIDAL Playlist Rotator"
APP_DIR = Path.home() / ".tidal_playlist_rotator"
DB_PATH = APP_DIR / "app.db"
SETTINGS_PATH = APP_DIR / "settings.json"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
# Use the same scope *names* as in developer.tidal.com (not OpenAPI shorthand like r_usr/w_usr).
DEFAULT_SCOPE = (
    "user.read collection.read collection.write playlists.read playlists.write"
)
# Stored in run_history when source is My Collection (favorited tracks), not a playlist UUID.
SOURCE_COLLECTION_SENTINEL = "__my_collection_tracks__"
# Re-download the whole My Collection at least this often so unfavorites drop out of the cache.
COLLECTION_CACHE_FULL_DAYS = 7


def _parse_oauth_callback_query(path: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Extract code, error, state from the request path (?query).
    Handles long JWT-style codes; avoids +/space mishandling in form parsing.
    """
    q = urllib.parse.urlparse(path).query
    if not q:
        return None, None, None
    qs = urllib.parse.parse_qs(q, keep_blank_values=True)
    code = (qs.get("code") or [None])[0]
    err = (qs.get("error") or [None])[0]
    state = (qs.get("state") or [None])[0]
    if not code and "code=" in q:
        try:
            rest = q.split("code=", 1)[1]
            if "&state=" in rest:
                code = urllib.parse.unquote(rest.split("&state=", 1)[0])
            else:
                code = urllib.parse.unquote(rest.split("&", 1)[0])
        except (IndexError, ValueError):
            pass
    if code:
        code = urllib.parse.unquote(code)
    if state:
        state = urllib.parse.unquote(state)
    if err:
        err = urllib.parse.unquote(err)
    return code, err, state


def _parse_oauth_callback_full_url(url: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Parse a full browser URL (http://127.0.0.1:8765/callback?code=...&state=...)."""
    p = urllib.parse.urlparse(url.strip())
    path_q = p.path or "/"
    if p.query:
        path_q = f"{path_q}?{p.query}"
    return _parse_oauth_callback_query(path_q)


def extract_playlist_id(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    m = re.search(r"/playlist/([0-9a-fA-F-]{36})", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9a-fA-F-]{36}", value):
        return value
    return value


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _qt_process_events() -> None:
    """No-op when Qt app is not running (e.g. FastAPI web server importing this module)."""
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


class AppLogger:
    def __init__(self, widget: QPlainTextEdit):
        self.widget = widget

    def log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.widget.appendPlainText(f"[{stamp}] {msg}")


class DB:
    def __init__(self, path: Path):
        self.path = path
        APP_DIR.mkdir(parents=True, exist_ok=True)
        # Web UI + background scheduler thread both use this connection (FastAPI worker + daemon thread).
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS app_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS run_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_playlist_id TEXT NOT NULL,
                target_playlist_id TEXT NOT NULL,
                run_time_utc TEXT NOT NULL,
                track_count INTEGER NOT NULL,
                status TEXT NOT NULL,
                message TEXT
            );

            CREATE TABLE IF NOT EXISTS run_tracks (
                run_id INTEGER NOT NULL,
                track_id TEXT NOT NULL,
                track_name TEXT,
                artist_name TEXT,
                FOREIGN KEY(run_id) REFERENCES run_history(id)
            );

            CREATE TABLE IF NOT EXISTS collection_cache (
                track_id TEXT PRIMARY KEY,
                track_name TEXT,
                artist_name TEXT,
                added_at TEXT,
                updated_utc TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def set_config(self, key: str, value: Any) -> None:
        data = json.dumps(value)
        self.conn.execute(
            "REPLACE INTO app_config(key, value) VALUES(?, ?)",
            (key, data),
        )
        self.conn.commit()

    def get_config(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value FROM app_config WHERE key = ?",
            (key,),
        ).fetchone()
        if not row:
            return default
        raw = row["value"]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Corrupt row (manual edit, partial write, or crash) — avoid crashing the whole app.
            print(
                f"[{APP_NAME}] Ignoring corrupt app_config JSON for key={key!r} (len={len(raw) if raw else 0}).",
                file=sys.stderr,
            )
            return default

    def save_run(
        self,
        source_playlist_id: str,
        target_playlist_id: str,
        selected_tracks: Sequence[dict],
        status: str,
        message: str,
    ) -> int:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO run_history(source_playlist_id, target_playlist_id, run_time_utc, track_count, status, message)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                source_playlist_id,
                target_playlist_id,
                utcnow().isoformat(),
                len(selected_tracks),
                status,
                message,
            ),
        )
        run_id = cur.lastrowid
        for track in selected_tracks:
            cur.execute(
                "INSERT INTO run_tracks(run_id, track_id, track_name, artist_name) VALUES(?, ?, ?, ?)",
                (
                    run_id,
                    str(track.get("id", "")),
                    track.get("name", ""),
                    track.get("artist", ""),
                ),
            )
        self.conn.commit()
        return int(run_id)

    def recent_track_ids(
        self,
        target_playlist_id: str,
        last_n_successful_runs: int,
    ) -> set[str]:
        """Union of track ids from the last N successful runs for this target playlist (SQLite)."""
        if last_n_successful_runs <= 0:
            return set()
        rows = self.conn.execute(
            """
            SELECT id FROM run_history
            WHERE target_playlist_id = ? AND status = 'success'
            ORDER BY id DESC
            LIMIT ?
            """,
            (target_playlist_id, last_n_successful_runs),
        ).fetchall()
        run_ids = [str(r["id"]) for r in rows]
        if not run_ids:
            return set()
        placeholders = ",".join("?" * len(run_ids))
        tracks = self.conn.execute(
            f"SELECT track_id FROM run_tracks WHERE run_id IN ({placeholders})",
            run_ids,
        ).fetchall()
        return {str(t["track_id"]) for t in tracks if t["track_id"]}

    def load_collection_cache(self) -> List[dict]:
        rows = self.conn.execute(
            """
            SELECT track_id, track_name, artist_name, added_at
            FROM collection_cache
            ORDER BY added_at DESC
            """
        ).fetchall()
        return [
            {
                "id": str(r["track_id"]),
                "name": r["track_name"] or "",
                "artist": r["artist_name"] or "",
                "added_at": r["added_at"] or "",
            }
            for r in rows
        ]

    def replace_collection_cache(self, tracks: Sequence[dict]) -> None:
        now = utcnow().isoformat()
        by_id: dict[str, dict] = {}
        for track in tracks:
            tid = str(track.get("id") or "").strip()
            if tid:
                by_id[tid] = track
        cur = self.conn.cursor()
        cur.execute("DELETE FROM collection_cache")
        for tid, track in by_id.items():
            cur.execute(
                """
                INSERT INTO collection_cache(track_id, track_name, artist_name, added_at, updated_utc)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(track_id) DO UPDATE SET
                    track_name=excluded.track_name,
                    artist_name=excluded.artist_name,
                    added_at=excluded.added_at,
                    updated_utc=excluded.updated_utc
                """,
                (
                    tid,
                    track.get("name") or "",
                    track.get("artist") or "",
                    str(track.get("added_at") or ""),
                    now,
                ),
            )
        self.conn.commit()

    def upsert_collection_cache(self, tracks: Sequence[dict]) -> None:
        now = utcnow().isoformat()
        by_id: dict[str, dict] = {}
        for track in tracks:
            tid = str(track.get("id") or "").strip()
            if tid:
                by_id[tid] = track
        cur = self.conn.cursor()
        for tid, track in by_id.items():
            cur.execute(
                """
                INSERT INTO collection_cache(track_id, track_name, artist_name, added_at, updated_utc)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(track_id) DO UPDATE SET
                    track_name=excluded.track_name,
                    artist_name=excluded.artist_name,
                    added_at=excluded.added_at,
                    updated_utc=excluded.updated_utc
                """,
                (
                    tid,
                    track.get("name") or "",
                    track.get("artist") or "",
                    str(track.get("added_at") or ""),
                    now,
                ),
            )
        self.conn.commit()

    def recent_track_ids_union(
        self,
        target_playlist_ids: Sequence[str],
        last_n_successful_runs: int,
    ) -> set[str]:
        """Union of recent track ids across several targets (for multi-destination rotations)."""
        acc: set[str] = set()
        for tid in target_playlist_ids:
            acc |= self.recent_track_ids(str(tid), last_n_successful_runs)
        return acc


@dataclass
class Playlist:
    id: str
    name: str
    track_count: int = 0


class ReusableHTTPServer(ThreadingHTTPServer):
    """Reuse port; serve each request on a worker thread so shutdown never deadlocks the accept loop."""

    allow_reuse_address = True
    daemon_threads = True


class OAuthCallbackServer:
    """
    Local HTTP server for OAuth ?code= / ?error= redirects.

    Uses ThreadingHTTPServer.serve_forever() (same pattern as Python docs). Stops the server from
    a short-lived helper thread after sending the callback response so the main app can continue.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 8765):
        self.host = host
        self.port = port
        # Always listen on all interfaces so Docker port publishing works even when redirect_uri
        # uses the host LAN IP (e.g. http://172.16.20.208:8765/callback).
        self.bind_host = "0.0.0.0"
        self.code: Optional[str] = None
        self.state: Optional[str] = None
        self.error: Optional[str] = None
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self, logger: Optional[Any] = None) -> None:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _dispatch(self, send_body: bool) -> None:
                if logger:
                    p = self.path or ""
                    if "code=" in p or "error=" in p or "/callback" in p:
                        has_code = "code=" in p
                        has_err = "error=" in p
                        logger.log(
                            f"OAuth: HTTP {self.command} path={p[:120]}{'...' if len(p) > 120 else ''} "
                            f"(code_param={'yes' if has_code else 'no'}, error_param={'yes' if has_err else 'no'})"
                        )
                code, err, state = _parse_oauth_callback_query(self.path)
                if not code and not err:
                    self.send_response(204)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                if code:
                    parent.code = code
                if err:
                    q = urllib.parse.urlparse(self.path).query
                    qs = urllib.parse.parse_qs(q)
                    desc = (qs.get("error_description") or [None])[0]
                    parent.error = err if not desc else f"{err}: {desc}"
                parent.state = state
                if logger and code:
                    logger.log("OAuth: received authorization code; finishing token exchange.")
                body = b"Authentication complete. You can close this window."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if send_body:
                    self.wfile.write(body)
                try:
                    self.wfile.flush()
                except Exception:
                    pass

                if parent.server and (parent.code or parent.error):

                    def _shutdown_soon() -> None:
                        time.sleep(0.05)
                        try:
                            parent.server.shutdown()
                        except Exception:
                            pass

                    threading.Thread(target=_shutdown_soon, daemon=True).start()

            def do_GET(self):  # noqa: N802
                self._dispatch(send_body=True)

            def do_HEAD(self):  # noqa: N802
                self._dispatch(send_body=False)

            def log_message(self, format: str, *args):
                return

        try:
            self.server = ReusableHTTPServer((self.bind_host, self.port), Handler)
        except OSError as exc:
            raise RuntimeError(
                f"Cannot listen for OAuth on {self.bind_host}:{self.port} — port may be in use or blocked. ({exc})"
            ) from exc

        if logger:
            a = self.server.server_address
            logger.log(
                f"OAuth: listening on {a[0]}:{a[1]} for redirects to port {self.port} "
                "(redirect URI must match what you registered at developer.tidal.com, including /callback)."
            )

        def serve_loop() -> None:
            try:
                self.server.serve_forever()
            except Exception as exc:
                if parent.code is None and parent.error is None:
                    parent.error = f"local_server:{exc!s}"
                if logger:
                    logger.log(f"OAuth: serve_forever ended: {exc!s}")

        self.thread = threading.Thread(target=serve_loop, daemon=True, name="oauth-callback-http")
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)


class TidalClient:
    """
    TIDAL API scaffold.

    Important:
    The official docs confirm OAuth 2.1 and a JSON:API-style Web API, but the exact user playlist
    write endpoints/scopes should be verified in the live docs/dashboard for your app.

    Update the endpoint paths in ENDPOINTS below after confirming them in TIDAL's API reference.
    """

    AUTH_BASE = "https://auth.tidal.com/v1/oauth2"
    AUTHORIZE_URL = "https://login.tidal.com/authorize"
    API_BASE = "https://openapi.tidal.com/v2"
    ENDPOINTS = {
        # GET /playlists requires filter[owners.id] (use "me" for the authenticated user); see OpenAPI.
        "catalog_playlists": "/playlists",
        "playlist_items": "/playlists/{playlist_id}/relationships/items",
        "playlist_items_alt": "/playlists/{playlist_id}/items",
        "me": "/users/me",
        "create_playlist": "/playlists",
        # My Collection (favorited tracks) — prefer userCollectionTracks; userCollections is deprecated in OpenAPI.
        "user_collection_tracks_catalog": "/userCollectionTracks",
        "user_collection_tracks_items": "/userCollectionTracks/{id}/relationships/items",
        "user_collections_tracks": "/userCollections/{id}/relationships/tracks",
        "catalog_tracks": "/tracks",
    }

    def __init__(self, db: DB, logger: Any):
        self.db = db
        self.logger = logger
        self.session = requests.Session()
        self.client_id = ""
        self.client_secret = ""
        self.redirect_uri = DEFAULT_REDIRECT_URI
        self.scope = ""
        self.load_settings()

    def load_settings(self) -> None:
        settings = self.db.get_config("tidal_settings", {})
        self.client_id = settings.get("client_id", "")
        self.client_secret = settings.get("client_secret", "")
        saved_r = (settings.get("redirect_uri") or "").strip()
        saved_s = (settings.get("scope") or "").strip()
        self.redirect_uri = (
            saved_r
            or (os.environ.get("TIDAL_DEFAULT_REDIRECT_URI") or "").strip()
            or DEFAULT_REDIRECT_URI
        )
        self.scope = (
            saved_s
            or (os.environ.get("TIDAL_DEFAULT_SCOPE") or "").strip()
            or DEFAULT_SCOPE
        )

    def save_settings(self, client_id: str, client_secret: str, redirect_uri: str, scope: str) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri.strip() or DEFAULT_REDIRECT_URI
        self.scope = scope.strip() or DEFAULT_SCOPE
        self.db.set_config(
            "tidal_settings",
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "redirect_uri": self.redirect_uri,
                "scope": self.scope,
            },
        )

    def token_data(self) -> dict:
        return self.db.get_config("oauth_token", {})

    def save_token_data(self, token: dict) -> None:
        self.db.set_config("oauth_token", token)

    def access_token(self) -> Optional[str]:
        token = self.token_data()
        if not token:
            return None
        expires_at = token.get("expires_at")
        if expires_at and time.time() >= float(expires_at) - 60:
            if token.get("refresh_token"):
                self.refresh_access_token()
                token = self.token_data()
            else:
                return None
        return token.get("access_token")

    def _headers(self) -> dict:
        token = self.access_token()
        if not token:
            raise RuntimeError("Not authenticated.")
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.api+json, application/json",
            "Content-Type": "application/vnd.api+json",
        }

    @staticmethod
    def _generate_pkce_pair() -> tuple[str, str]:
        verifier = secrets.token_urlsafe(64)
        verifier = verifier[:128]
        digest = hashlib.sha256(verifier.encode("utf-8")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return verifier, challenge

    def authenticate_interactive(self) -> None:
        if not self.client_id:
            raise RuntimeError("Set Client ID first.")
        effective_scope = (self.scope or "").strip() or DEFAULT_SCOPE
        state = secrets.token_urlsafe(24)
        code_verifier, code_challenge = self._generate_pkce_pair()
        callback = urllib.parse.urlparse(self.redirect_uri)
        server = OAuthCallbackServer(callback.hostname or "127.0.0.1", callback.port or 8765)
        server.start(self.logger)

        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": effective_scope,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
        }
        self.logger.log(
            f"OAuth: redirect_uri={self.redirect_uri!r} scope={effective_scope!r}. "
            "Register this exact redirect URI for your app at developer.tidal.com (including path /callback)."
        )
        auth_url = f"{self.AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"
        self.logger.log(
            "OAuth: open this URL in a web browser (on your PC/phone — not inside the container). "
            "The URL is also copied to the clipboard; paste into Chrome/Edge/Firefox/Safari.\n\n"
            + auth_url
        )
        QApplication.clipboard().setText(auth_url)
        self.logger.log("OAuth: authorize URL copied to clipboard.")
        opened = webbrowser.open(auth_url)
        if not opened:
            self.logger.log("OAuth: webbrowser.open returned False (no browser in container is normal).")
        # Non-blocking hint for Docker/VNC where no browser exists.
        QTimer.singleShot(
            150,
            lambda: QMessageBox.information(
                None,
                "TIDAL login",
                "If no browser window appeared: that is normal in Docker/VNC.\n\n"
                "Use the long URL in the log below, or paste from the clipboard (Ctrl+V) "
                "into a browser on another device.\n\n"
                "After you sign in, TIDAL redirects to your registered callback (port 8765).",
            ),
        )

        timeout = time.time() + 180
        while time.time() < timeout and not server.code and not server.error:
            _qt_process_events()
            time.sleep(0.05)
        server.stop()

        if not server.code and not server.error:
            self.logger.log(
                "OAuth: localhost callback never arrived (firewall or browser). Paste the redirect URL manually."
            )
            pasted, ok = QInputDialog.getText(
                None,
                "Paste OAuth redirect URL",
                "Your browser should redirect to the same host/port you registered (e.g.\n"
                "http://127.0.0.1:8765/callback?code=... or http://YOUR_SERVER_IP:8765/callback?code=...).\n\n"
                "Copy the full URL from the address bar and paste it here, or Cancel.",
                QLineEdit.EchoMode.Normal,
                "",
            )
            if ok and pasted.strip():
                code, err, st = _parse_oauth_callback_full_url(pasted.strip())
                if err:
                    raise RuntimeError(f"OAuth error: {err}")
                if code:
                    server.code = code
                    server.state = st
                    self.logger.log("OAuth: using authorization code from pasted URL.")

        if server.error:
            raise RuntimeError(f"OAuth error: {server.error}")
        if not server.code:
            raise RuntimeError("OAuth timed out waiting for callback.")
        if server.state != state:
            raise RuntimeError("OAuth state mismatch.")

        # Run HTTPS token POST off the GUI thread so Qt stays responsive and processEvents keeps firing.
        # Also avoids accidental cross-thread use of QPlainTextEdit in logger during the request.
        token_data = {
            "grant_type": "authorization_code",
            "code": server.code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": code_verifier,
        }
        self.logger.log(
            "OAuth: exchanging code for tokens at auth.tidal.com (HTTPS). "
            "If this sits here, check proxy/VPN; HTTP(S)_PROXY is ignored for this request."
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self._fetch_oauth_token, token_data)
            while not future.done():
                _qt_process_events()
                time.sleep(0.02)
            resp = future.result()
        self._store_oauth_token_response(resp)
        self.logger.log("Authenticated successfully.")

    def _fetch_oauth_token(self, data: dict) -> requests.Response:
        """
        POST to TIDAL token endpoint. No Qt/logging — safe to call from a worker thread.
        Ignores HTTP(S)_PROXY env vars; misconfigured proxies often hang token exchange.
        """
        return self.session.post(
            f"{self.AUTH_BASE}/token",
            data=data,
            timeout=(25, 120),
            proxies={"http": None, "https": None},
        )

    def _store_oauth_token_response(self, resp: requests.Response) -> None:
        if not resp.ok:
            raise RuntimeError(f"Token exchange failed: {resp.status_code} {resp.text[:4000]}")
        token = resp.json()
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        self.save_token_data(token)
        self.logger.log(
            f"OAuth token received; scope field: {token.get('scope', '(not present)')!r}. "
            "If playlist writes fail with missing scopes, log in again after saving the Scope line."
        )

    def exchange_code_for_token(self, code: str, code_verifier: str) -> None:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": code_verifier,
        }
        self.logger.log("OAuth: exchanging code for access token…")
        resp = self._fetch_oauth_token(data)
        self._store_oauth_token_response(resp)

    def oauth_build_authorize(self) -> tuple[str, str, str]:
        """Build TIDAL authorize URL (PKCE). Returns (auth_url, state, code_verifier)."""
        if not self.client_id:
            raise RuntimeError("Set Client ID first.")
        effective_scope = (self.scope or "").strip() or DEFAULT_SCOPE
        state = secrets.token_urlsafe(24)
        code_verifier, code_challenge = self._generate_pkce_pair()
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": effective_scope,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
        }
        auth_url = f"{self.AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"
        self.logger.log(
            f"OAuth (web): redirect_uri={self.redirect_uri!r} — must match developer.tidal.com exactly."
        )
        return auth_url, state, code_verifier

    def oauth_finish_authorize(
        self,
        code: Optional[str],
        code_verifier: str,
        expected_state: str,
        received_state: Optional[str],
        error: Optional[str] = None,
    ) -> None:
        """Complete OAuth from a browser redirect (e.g. FastAPI /auth/callback)."""
        if error:
            raise RuntimeError(f"OAuth error: {error}")
        if not code:
            raise RuntimeError("Missing authorization code.")
        if received_state is not None and received_state != expected_state:
            raise RuntimeError("OAuth state mismatch.")
        self.exchange_code_for_token(code, code_verifier)
        self.logger.log("Authenticated successfully.")

    def refresh_access_token(self) -> None:
        token = self.token_data()
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("No refresh token available.")
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
        }
        if self.client_secret:
            data["client_secret"] = self.client_secret
        resp = self._fetch_oauth_token(data)
        if not resp.ok:
            raise RuntimeError(f"Token refresh failed: {resp.status_code} {resp.text}")
        new_token = resp.json()
        if "refresh_token" not in new_token:
            new_token["refresh_token"] = refresh_token
        new_token["expires_at"] = time.time() + int(new_token.get("expires_in", 3600))
        self.save_token_data(new_token)
        self.logger.log("Refreshed OAuth token.")

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        url = f"{self.API_BASE}{path}"
        resp = self.session.get(url, headers=self._headers(), params=params, timeout=30)
        if not resp.ok:
            snippet = (resp.text or "")[:1200]
            self.logger.log(f"GET {path} -> {resp.status_code}; body: {snippet}")
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.API_BASE}{path}"
        resp = self.session.post(url, headers=self._headers(), json=payload, timeout=30)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _delete(self, path: str) -> None:
        url = f"{self.API_BASE}{path}"
        resp = self.session.delete(url, headers=self._headers(), timeout=30)
        resp.raise_for_status()

    def _delete_json(self, path: str, payload: dict) -> None:
        """DELETE with JSON body (JSON:API relationship deletes require a body)."""
        url = f"{self.API_BASE}{path}"
        resp = self.session.delete(url, headers=self._headers(), json=payload, timeout=120)
        if not resp.ok:
            self.logger.log(f"DELETE {path} failed: {resp.status_code} {resp.text[:1500]}")
        resp.raise_for_status()

    def _post_write(self, path: str, payload: dict) -> dict:
        url = f"{self.API_BASE}{path}"
        resp = self.session.post(url, headers=self._headers(), json=payload, timeout=120)
        if not resp.ok:
            self.logger.log(f"POST {path} failed: {resp.status_code} {resp.text[:1500]}")
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _with_429_retry(self, label: str, fn):
        max_retries = 6
        retries = 0
        while True:
            try:
                return fn()
            except requests.HTTPError as exc:
                response = getattr(exc, "response", None)
                if response is None or response.status_code != 429 or retries >= max_retries:
                    raise
                retries += 1
                retry_after_raw = response.headers.get("Retry-After", "5")
                try:
                    wait_s = max(1, int(float(retry_after_raw)))
                except Exception:
                    wait_s = 5
                self.logger.log(f"Rate limited ({label}); waiting {wait_s}s ({retries}/{max_retries}).")
                _qt_process_events()
                time.sleep(wait_s)

    def _get_raw(self, path: str, params: Optional[dict] = None) -> requests.Response:
        url = f"{self.API_BASE}{path}"
        resp = self.session.get(url, headers=self._headers(), params=params, timeout=30)
        return resp

    def _extract_playlists(self, data: dict) -> List[Playlist]:
        playlists: List[Playlist] = []
        for item in data.get("data", []):
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes", {}) or {}
            name = (
                attrs.get("name")
                or attrs.get("title")
                or attrs.get("displayName")
                or f"Playlist {item.get('id', '')}"
            )
            track_count = (
                attrs.get("numberOfItems")
                or attrs.get("numberOfTracks")
                or attrs.get("itemCount")
                or 0
            )
            try:
                track_count = int(track_count or 0)
            except Exception:
                track_count = 0
            playlists.append(
                Playlist(
                    id=str(item.get("id")),
                    name=name,
                    track_count=track_count,
                )
            )
        return playlists

    def _fetch_playlists_paginated(self, path: str, base_params: dict) -> List[Playlist]:
        """Follow JSON:API page[cursor] links until exhausted."""
        aggregated: List[Playlist] = []
        params: Optional[dict] = dict(base_params)
        page_num = 1
        while True:
            self.logger.log(f"GET {path} page {page_num} params={params}")
            data = self._get(path, params=params)
            aggregated.extend(self._extract_playlists(data))
            next_params = self._next_params_from_links(data.get("links"))
            if not next_params:
                break
            # Next href may only include page[cursor]; keep filter[owners.id] etc.
            params = {**base_params, **next_params}
            page_num += 1
        return aggregated

    def get_my_playlists(self) -> List[Playlist]:
        token = self.token_data()
        granted_scope = token.get("scope", "")
        if granted_scope:
            self.logger.log(f"Granted token scope: {granted_scope}")
        else:
            self.logger.log("Granted token scope was not returned in token payload.")

        # OpenAPI: GET /playlists needs filter[owners.id]=me (otherwise 400 MISSING_REQUIRED_PARAMETER).
        path = self.ENDPOINTS["catalog_playlists"]
        param_sets: List[dict] = [
            {"filter[owners.id]": "me", "countryCode": "US"},
            {"filter[owners.id]": "me"},
        ]
        last_error: Optional[Exception] = None
        for bp in param_sets:
            try:
                playlists = self._fetch_playlists_paginated(path, bp)
                self.logger.log(f"Loaded {len(playlists)} playlist(s) from {path} with filter[owners.id]=me.")
                return playlists
            except Exception as exc:
                last_error = exc
                self.logger.log(f"Playlist list failed ({bp}): {exc}")

        if last_error:
            raise RuntimeError(
                "Unable to load playlists from TIDAL. Ensure playlists.read scope and try again. "
                "Details are in the log above."
            ) from last_error
        return []

    def _extract_tracks(self, data: dict) -> List[dict]:
        tracks: List[dict] = []
        included_by_key: dict[tuple[str, str], dict] = {}
        for inc in data.get("included", []):
            if isinstance(inc, dict):
                included_by_key[(str(inc.get("type", "")), str(inc.get("id", "")))] = inc

        for item in data.get("data", []):
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes", {}) or {}
            item_type = str(item.get("type", ""))
            track_id = str(item.get("id", ""))
            track_name = attrs.get("title", attrs.get("name", ""))
            artist_name = ""

            if item_type in {"playlistItems", "playlist-items", "items"}:
                rel_track = (((item.get("relationships") or {}).get("item") or {}).get("data"))
                if isinstance(rel_track, dict):
                    rel_key = (str(rel_track.get("type", "")), str(rel_track.get("id", "")))
                    inc = included_by_key.get(rel_key, {})
                    inc_attrs = inc.get("attributes", {}) or {}
                    if rel_track.get("id"):
                        track_id = str(rel_track.get("id"))
                    track_name = inc_attrs.get("title", inc_attrs.get("name", track_name))
                    artists = inc_attrs.get("artists") or []
                    if artists and isinstance(artists, list) and isinstance(artists[0], dict):
                        artist_name = artists[0].get("name", "")
                    if not artist_name:
                        artist_name = inc_attrs.get("artistName", "")

            inc = included_by_key.get((item_type, track_id), {})
            inc_attrs = inc.get("attributes", {}) or {}
            if not track_name:
                track_name = inc_attrs.get("title", inc_attrs.get("name", "")) or ""
            if not artist_name:
                artists = inc_attrs.get("artists") or []
                if artists and isinstance(artists, list) and isinstance(artists[0], dict):
                    artist_name = artists[0].get("name", "")
            if not artist_name:
                artist_name = inc_attrs.get("artistName", "")

            if not artist_name:
                artists = attrs.get("artists") or []
                if artists and isinstance(artists, list) and isinstance(artists[0], dict):
                    artist_name = artists[0].get("name", "")
            if not artist_name:
                artist_name = attrs.get("artistName", "")

            added_at = ""
            meta = item.get("meta") or {}
            if isinstance(meta, dict):
                added_at = str(meta.get("addedAt") or attrs.get("addedAt") or inc_attrs.get("addedAt") or "")

            if track_id:
                tracks.append(
                    {
                        "id": track_id,
                        "name": track_name,
                        "artist": artist_name,
                        "added_at": added_at,
                    }
                )
        return tracks

    def _extract_items_for_removal(self, data: dict) -> List[Tuple[str, str, str]]:
        """Build DELETE payloads: (catalog id, playlist line meta.itemId, JSON:API type tracks|videos)."""
        rows: List[Tuple[str, str, str]] = []
        for item in data.get("data", []):
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type", ""))
            meta = item.get("meta") or {}
            item_id = str(meta.get("itemId", "") or "").strip()

            if item_type in ("tracks", "videos"):
                tid = str(item.get("id", ""))
                if tid and item_id:
                    rows.append((tid, item_id, item_type))
                elif tid and not item_id:
                    self.logger.log(
                        f"Skipping row without meta.itemId (type={item_type}); cannot remove via API."
                    )
                continue

            if item_type in {"playlistItems", "playlist-items", "items"}:
                rel = (((item.get("relationships") or {}).get("item") or {}).get("data"))
                if not isinstance(rel, dict):
                    continue
                tid = str(rel.get("id", ""))
                rtype = str(rel.get("type", "tracks"))
                if rtype not in ("tracks", "videos"):
                    rtype = "tracks"
                if not item_id:
                    item_id = str(meta.get("itemId", "") or item.get("id", "") or "").strip()
                if tid and item_id:
                    rows.append((tid, item_id, rtype))

        return rows

    def _next_params_from_links(self, links: Any) -> Optional[dict]:
        if not isinstance(links, dict):
            return None
        next_link = links.get("next")
        if isinstance(next_link, dict):
            href = next_link.get("href")
        else:
            href = next_link
        if not href:
            return None
        parsed = urllib.parse.urlparse(str(href))
        qd = urllib.parse.parse_qs(parsed.query)
        return {k: v[0] if len(v) == 1 else v for k, v in qd.items()}

    def _paginate_relationship_items(
        self,
        path: str,
        label: str = "items",
        initial_params: Optional[dict] = None,
        stop_when: Optional[Any] = None,
        stats: Optional[dict] = None,
    ) -> List[dict]:
        """GET JSON:API relationship pages (playlist items, user collection items, …)."""
        all_tracks: List[dict] = []
        page = 1
        if initial_params is not None:
            params: Optional[dict] = dict(initial_params)
        else:
            params = {"include": "items", "page[size]": 20}
        retries_used = 0
        max_429_retries = 6
        while True:
            try:
                data = self._get(path, params=params)
            except requests.HTTPError as exc:
                response = getattr(exc, "response", None)
                if response is not None and response.status_code == 429:
                    retries_used += 1
                    retry_after_raw = response.headers.get("Retry-After", "5")
                    try:
                        retry_after = max(1, int(float(retry_after_raw)))
                    except Exception:
                        retry_after = 5
                    if retries_used > max_429_retries:
                        self.logger.log(
                            f"Rate limited on {path}; reached retry cap after {max_429_retries} waits. "
                            f"Proceeding with {len(all_tracks)} tracks fetched so far."
                        )
                        break
                    self.logger.log(
                        f"Rate limited on {path}; waiting {retry_after}s before retry "
                        f"{retries_used}/{max_429_retries}."
                    )
                    _qt_process_events()
                    time.sleep(retry_after)
                    continue
                raise
            page_tracks = self._extract_tracks(data)
            all_tracks.extend(page_tracks)
            if stats is not None:
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                links_meta = ((data.get("links") or {}).get("meta") or {}) if isinstance(data.get("links"), dict) else {}
                total = meta.get("total", links_meta.get("total"))
                if total is not None:
                    stats["total"] = total
            self.logger.log(
                f"Fetched {label} page {page} from {path}: {len(page_tracks)} tracks "
                f"(page[size]={params.get('page[size]', 'default')})."
            )
            if callable(stop_when) and stop_when(page_tracks):
                self.logger.log(f"Stopped {label} paging after {page} page(s) (reached cached tracks).")
                break
            next_params = self._next_params_from_links(data.get("links"))
            if not next_params:
                break
            # Preserve static query keys (e.g. countryCode) if the next href omits them.
            if initial_params:
                merged = dict(initial_params)
                merged.update(next_params)
                params = merged
            else:
                params = next_params
            page += 1
            retries_used = 0
            # Soft throttle — large My Collection fetches hit 429 without a short pause.
            time.sleep(0.15)
        return all_tracks

    def _oauth_scope_hint_for_collection(self) -> str:
        tok = self.token_data()
        scope = tok.get("scope")
        if scope is None or scope == "":
            return (
                "Your OAuth token has no `scope` field. Save API settings (Scope must include "
                "collection.read) and use Log in with TIDAL again."
            )
        scope_s = str(scope)
        scope_parts = scope_s.replace(",", " ").split()
        if "collection.read" in scope_parts:
            return f"Granted scopes include collection.read ({scope_s!r}); if lookups still fail, check developer.tidal.com API product and try again later."
        return (
            f"Granted OAuth scopes: {scope_s!r}. "
            "My Collection needs collection.read — add it to the Scope field, Save API settings, "
            "then Log in with TIDAL again (a token refresh alone may not add new scopes)."
        )

    @staticmethod
    def _json_find_resource_id(obj: Any, resource_type: str) -> Optional[str]:
        """Find first JSON:API resource id where type matches (e.g. userCollectionTracks)."""
        if isinstance(obj, dict):
            if obj.get("type") == resource_type and obj.get("id"):
                return str(obj["id"]).strip()
            for v in obj.values():
                r = TidalClient._json_find_resource_id(v, resource_type)
                if r:
                    return r
        elif isinstance(obj, list):
            for x in obj:
                r = TidalClient._json_find_resource_id(x, resource_type)
                if r:
                    return r
        return None

    def _access_token_jwt_payload(self) -> dict:
        """Decode JWT payload from access_token (no signature verify) for optional id hints."""
        tok = self.access_token()
        if not tok or "." not in tok:
            return {}
        parts = tok.split(".")
        if len(parts) < 2:
            return {}
        try:
            seg = parts[1]
            pad = "=" * (-len(seg) % 4)
            return json.loads(base64.urlsafe_b64decode(seg + pad))
        except Exception:
            return {}

    def _user_resource_id_from_playlists(self) -> Optional[str]:
        """
        TIDAL user id from a user-owned playlist (filter[owners.id]=me). Does not require user.read.
        Used as filter[id] for GET /userCollectionTracks (required) and for legacy userCollections paths.
        """
        path = self.ENDPOINTS["catalog_playlists"]
        for label, params in (
            (
                "include=owners",
                {
                    "filter[owners.id]": "me",
                    "countryCode": "US",
                    "page[size]": 1,
                    "include": "owners",
                },
            ),
            (
                "minimal",
                {"filter[owners.id]": "me", "countryCode": "US", "page[size]": 1},
            ),
        ):
            try:
                data = self._get(path, params=params)
                rows = data.get("data") or []
                if not rows or not isinstance(rows[0], dict):
                    continue
                row0 = rows[0]
                owners_rel = (row0.get("relationships") or {}).get("owners") or {}
                odata = owners_rel.get("data")
                refs: List[dict] = []
                if isinstance(odata, list):
                    refs = [x for x in odata if isinstance(x, dict)]
                elif isinstance(odata, dict):
                    refs = [odata]
                for ref in refs:
                    if str(ref.get("type", "")).lower() in ("users", "user") and ref.get("id"):
                        uid = str(ref["id"]).strip()
                        self.logger.log(f"User id from playlist owners ({label}): {uid!r}")
                        return uid
                for inc_item in data.get("included") or []:
                    if (
                        isinstance(inc_item, dict)
                        and str(inc_item.get("type", "")).lower() in ("users", "user")
                        and inc_item.get("id")
                    ):
                        uid = str(inc_item["id"]).strip()
                        self.logger.log(f"User id from playlists included[] ({label}): {uid!r}")
                        return uid
            except Exception as exc:
                self.logger.log(f"_user_resource_id_from_playlists ({label}): {exc}")
        return None

    def _resolve_user_collection_tracks_resource_id(self, owner_uid: Optional[str] = None) -> str:
        """
        Return the userCollectionTracks resource id for the current user.

        Live API returns 400 unless ``filter[id]`` is set (MISSING_REQUIRED_PARAMETER). We derive the id
        from the authenticated user's playlist owner ref (same as ``me``), then GET the catalog with
        ``filter[id]`` + ``countryCode``. Optionally /users/me + user.read can still help.
        """
        catalog = self.ENDPOINTS["user_collection_tracks_catalog"]

        def first_id_from_data(data: dict) -> Optional[str]:
            rows = data.get("data") or []
            if not isinstance(rows, list):
                return None
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    return str(row["id"]).strip()
            return None

        def try_catalog(label: str, params: Optional[dict]) -> Optional[str]:
            try:
                data = self._get(catalog, params=params)
                rid = first_id_from_data(data)
                if rid:
                    self.logger.log(f"Resolved userCollectionTracks id via GET {catalog} ({label}): {rid}")
                    return rid
                self.logger.log(f"GET {catalog} ({label}) returned empty data array.")
            except Exception as exc:
                self.logger.log(f"GET {catalog} ({label}) failed: {exc}")
            return None

        uid = owner_uid if owner_uid is not None else self._user_resource_id_from_playlists()
        if uid:
            for label, extra in (
                ("filter[id]=user id + countryCode", {"filter[id]": uid, "countryCode": "US"}),
                ("filter[id]=user id only", {"filter[id]": uid}),
            ):
                rid = try_catalog(label, extra)
                if rid:
                    return rid

        try:
            user_doc = self._get(self.ENDPOINTS["me"], params={})
            uct = self._json_find_resource_id(user_doc, "userCollectionTracks")
            if uct:
                self.logger.log(f"Resolved userCollectionTracks id from /users/me: {uct}")
                return uct
        except Exception as exc:
            self.logger.log(f"/users/me (for My Collection id): {exc}")

        jwt_pl = self._access_token_jwt_payload()
        for k in (
            "userCollectionTracksId",
            "uct_id",
            "user_collection_tracks_id",
            "collectionTracksId",
        ):
            v = jwt_pl.get(k)
            if v:
                c = str(v).strip()
                rid = try_catalog(f"JWT {k}", {"filter[id]": c, "countryCode": "US"})
                if rid:
                    return rid
                rid = try_catalog(f"JWT {k} (no country)", {"filter[id]": c})
                if rid:
                    return rid

        hint = self._oauth_scope_hint_for_collection()
        raise RuntimeError(
            "Could not resolve userCollectionTracks id. "
            + hint
            + " TIDAL requires filter[id] on GET /userCollectionTracks; we use your user id from a "
            "user-owned playlist. If you have no playlists, create one or add user.read and re-login."
        )

    def _collection_cache_needs_full_refresh(self, cached: Sequence[dict]) -> bool:
        if not cached:
            return True
        meta = self.db.get_config("collection_cache_meta", {}) or {}
        last_full = str(meta.get("last_full_utc") or "")
        if not last_full:
            return True
        try:
            last_dt = datetime.fromisoformat(last_full.replace("Z", "+00:00"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            return utcnow() - last_dt >= timedelta(days=COLLECTION_CACHE_FULL_DAYS)
        except Exception:
            return True

    def _fetch_collection_tracks_from_api(
        self,
        *,
        known_ids: Optional[set[str]] = None,
        stats: Optional[dict] = None,
    ) -> List[dict]:
        """
        Download My Collection from TIDAL.

        When known_ids is set, pages newest-first and stops after reaching a cached track.
        """
        stop_when = None
        if known_ids:
            def stop_when(page_tracks: List[dict], ids: set[str] = known_ids) -> bool:
                return any(str(t.get("id") or "") in ids for t in page_tracks)

        extra_sort: dict = {"sort": "-addedAt"} if known_ids else {}
        uid = self._user_resource_id_from_playlists()

        uct_id = None
        try:
            uct_id = self._resolve_user_collection_tracks_resource_id(owner_uid=uid)
        except Exception as exc:
            self.logger.log(f"userCollectionTracks id lookup failed: {exc}")

        if uct_id:
            items_path = self.ENDPOINTS["user_collection_tracks_items"].format(id=uct_id)
            params = {"include": "items", "page[size]": 50, "countryCode": "US", **extra_sort}
            try:
                tracks = self._paginate_relationship_items(
                    items_path,
                    label="collection",
                    initial_params=params,
                    stop_when=stop_when,
                    stats=stats,
                )
                if tracks:
                    return tracks
            except Exception as exc:
                if extra_sort:
                    self.logger.log(f"Collection fetch with sort=-addedAt failed ({exc}); retrying unsorted.")
                    tracks = self._paginate_relationship_items(
                        items_path,
                        label="collection",
                        initial_params={"include": "items", "page[size]": 50, "countryCode": "US"},
                        stats=stats,
                    )
                    if tracks:
                        return tracks
                else:
                    self.logger.log(f"GET {items_path}: {exc}")

        if uid:
            dep_path = self.ENDPOINTS["user_collections_tracks"].format(id=uid)
            self.logger.log(f"Falling back to deprecated collection path: {dep_path}")
            try:
                tracks = self._paginate_relationship_items(
                    dep_path,
                    label="collection (userCollections)",
                    initial_params={
                        "countryCode": "US",
                        "locale": "en-US",
                        "include": "tracks",
                        "page[size]": 50,
                        **extra_sort,
                    },
                    stop_when=stop_when,
                    stats=stats,
                )
                if tracks:
                    return tracks
            except Exception as exc:
                self.logger.log(f"GET {dep_path} (legacy userCollections): {exc}")

        if uct_id:
            dep_path = self.ENDPOINTS["user_collections_tracks"].format(id=uct_id)
            self.logger.log(f"Trying deprecated path for collection tracks: {dep_path}")
            tracks = self._paginate_relationship_items(
                dep_path,
                label="collection (deprecated)",
                initial_params={
                    "countryCode": "US",
                    "locale": "en-US",
                    "include": "tracks",
                    "page[size]": 50,
                    **extra_sort,
                },
                stop_when=stop_when,
                stats=stats,
            )
            return tracks
        return []

    def get_my_collection_tracks(self) -> List[dict]:
        """
        Tracks from the user's My Collection (favorited/saved tracks).

        After the first full download, later runs only page newest favorites until they
        hit the cached set. A full refresh runs at least every COLLECTION_CACHE_FULL_DAYS
        (and whenever the API total disagrees with the cache) so unfavorites drop out.
        """
        cached = self.db.load_collection_cache()
        meta = self.db.get_config("collection_cache_meta", {}) or {}
        if not isinstance(meta, dict):
            meta = {}

        if cached and not self._collection_cache_needs_full_refresh(cached):
            self.logger.log(
                f"Collection cache: {len(cached)} track(s); checking TIDAL for newly added favorites."
            )
            stats: dict = {}
            known = {str(t.get("id") or "") for t in cached if t.get("id")}
            try:
                fresh = self._fetch_collection_tracks_from_api(known_ids=known, stats=stats)
            except Exception as exc:
                self.logger.log(f"Incremental collection update failed ({exc}); using cache.")
                return list(cached)
            new = [t for t in fresh if str(t.get("id") or "") not in known]
            if new:
                self.db.upsert_collection_cache(new)
                self.logger.log(f"Collection cache: added {len(new)} new track(s).")
            else:
                self.logger.log("Collection cache: no new favorites since last sync.")
            merged = self.db.load_collection_cache()
            api_total = stats.get("total")
            try:
                api_total_n = int(api_total) if api_total is not None else None
            except (TypeError, ValueError):
                api_total_n = None
            if api_total_n is not None and api_total_n != len(merged):
                self.logger.log(
                    f"Collection cache size {len(merged)} != API total {api_total_n}; "
                    "doing a full refresh so removals are applied."
                )
            else:
                meta.update(
                    {
                        "last_incremental_utc": utcnow().isoformat(),
                        "api_total": api_total_n,
                        "cached_count": len(merged),
                    }
                )
                self.db.set_config("collection_cache_meta", meta)
                return merged

        self.logger.log("Fetching full My Collection from TIDAL (saved locally for later runs).")
        stats = {}
        tracks = self._fetch_collection_tracks_from_api(stats=stats)
        if not tracks and cached:
            self.logger.log("Full collection fetch returned empty; keeping existing cache.")
            return list(cached)
        if not tracks:
            raise RuntimeError(
                "My Collection returned no tracks. Add favorites in TIDAL or check collection.read scope."
            )
        try:
            self.db.replace_collection_cache(tracks)
            unique_n = len({str(t.get("id") or "") for t in tracks if t.get("id")})
            self.db.set_config(
                "collection_cache_meta",
                {
                    "last_full_utc": utcnow().isoformat(),
                    "last_incremental_utc": utcnow().isoformat(),
                    "api_total": stats.get("total"),
                    "cached_count": unique_n,
                },
            )
            self.logger.log(f"Collection cache stored {unique_n} unique track(s).")
        except Exception as exc:
            self.logger.log(f"Collection cache save failed ({exc}); continuing with fetched tracks.")
        return tracks

    def get_playlist_tracks(self, playlist_id: str) -> List[dict]:
        candidate_paths = [
            self.ENDPOINTS["playlist_items"].format(playlist_id=playlist_id),
            self.ENDPOINTS["playlist_items_alt"].format(playlist_id=playlist_id),
        ]
        last_error = None
        for path in candidate_paths:
            try:
                all_tracks = self._paginate_relationship_items(path, label="playlist")
                if all_tracks:
                    return all_tracks
            except Exception as exc:
                last_error = exc
                self.logger.log(f"Track fetch failed for {path}: {exc}")
                continue
        if last_error:
            raise last_error
        return []

    def replace_playlist_tracks(self, playlist_id: str, track_ids: Sequence[str]) -> None:
        """
        Replace all tracks in a user playlist: DELETE existing relationship rows, then POST new track ids.
        Requires OAuth scopes playlists.write (and playlists.read for GET). Use portal scope names; re-login after changing scope.
        """
        path = self.ENDPOINTS["playlist_items"].format(playlist_id=playlist_id)
        removed_total = 0
        self.logger.log("Clearing target playlist (DELETE /playlists/{id}/relationships/items, up to 20 per request).")
        while True:
            data = self._with_429_retry(
                "list playlist items for removal",
                lambda: self._get(path, params={"include": "items", "page[size]": 20}),
            )
            rows = self._extract_items_for_removal(data)
            if not rows:
                raw = data.get("data") or []
                if isinstance(raw, list) and len(raw) > 0:
                    raise RuntimeError(
                        "Playlist returned rows but none could be parsed for removal (missing meta.itemId?). "
                        "See TIDAL JSON:API response for /relationships/items."
                    )
                break
            batch = rows[:20]
            payload = {
                "data": [{"type": r[2], "id": r[0], "meta": {"itemId": r[1]}} for r in batch],
            }
            pl = payload
            self._with_429_retry(
                "delete playlist items",
                lambda pl=pl: self._delete_json(path, pl),
            )
            removed_total += len(batch)
            self.logger.log(f"Removed {len(batch)} item(s) ({removed_total} cleared so far).")

        ids = [str(x).strip() for x in track_ids if str(x).strip()]
        self.logger.log(f"Adding {len(ids)} track(s) (POST /relationships/items, up to 20 per request).")
        # Current OpenAPI accepts appends as {"data":[{"type":"tracks","id":...}]} with no meta.
        # meta.positionBefore must be an existing playlist *item* UUID (not the playlist id);
        # sending the playlist UUID returns 400 "Invalid request".
        for i in range(0, len(ids), 20):
            chunk = ids[i : i + 20]
            payload = {
                "data": [{"type": "tracks", "id": tid} for tid in chunk],
            }
            pl = payload
            self._with_429_retry(
                f"add tracks {i + 1}-{i + len(chunk)}",
                lambda pl=pl: self._post_write(path, pl),
            )
            self.logger.log(f"Added {len(chunk)} track(s) ({min(i + len(chunk), len(ids))}/{len(ids)}).")

        self.logger.log("Playlist update finished.")

    def hydrate_track_metadata(self, tracks: Sequence[dict]) -> List[dict]:
        """Fill title/artist via GET /tracks when collection items only have ids."""
        out = [dict(t) for t in tracks]
        by_id: dict[str, dict] = {}
        for t in out:
            tid = str(t.get("id") or "").strip()
            if tid:
                by_id[tid] = t
        missing = [
            tid
            for tid, t in by_id.items()
            if not str(t.get("name") or "").strip() or str(t.get("name") or "").strip() == tid
        ]
        if not missing:
            return out
        self.logger.log(f"Looking up titles for {len(missing)} track(s) via GET /tracks.")
        for i in range(0, len(missing), 20):
            chunk = missing[i : i + 20]

            def _fetch(ids: List[str] = list(chunk)) -> dict:
                return self._get(
                    self.ENDPOINTS["catalog_tracks"],
                    params={
                        "filter[id]": ",".join(ids),
                        "include": "artists",
                        "countryCode": "US",
                    },
                )

            try:
                data = self._with_429_retry(f"hydrate tracks {i + 1}-{i + len(chunk)}", _fetch)
            except Exception as exc:
                self.logger.log(f"Track title lookup failed: {exc}")
                continue
            included: dict[tuple[str, str], dict] = {}
            for inc in data.get("included") or []:
                if isinstance(inc, dict) and inc.get("id"):
                    included[(str(inc.get("type") or ""), str(inc.get("id")))] = inc
            for row in data.get("data") or []:
                if not isinstance(row, dict):
                    continue
                tid = str(row.get("id") or "").strip()
                if tid not in by_id:
                    continue
                attrs = row.get("attributes") or {}
                title = str(attrs.get("title") or attrs.get("name") or "").strip()
                artist = ""
                rel = ((row.get("relationships") or {}).get("artists") or {}).get("data")
                refs = rel if isinstance(rel, list) else ([rel] if isinstance(rel, dict) else [])
                for ref in refs:
                    if not isinstance(ref, dict):
                        continue
                    inc = included.get((str(ref.get("type") or ""), str(ref.get("id") or "")), {})
                    artist = str((inc.get("attributes") or {}).get("name") or "").strip()
                    if artist:
                        break
                if title:
                    by_id[tid]["name"] = title
                if artist:
                    by_id[tid]["artist"] = artist
            time.sleep(0.1)
        named = sum(1 for t in out if str(t.get("name") or "").strip() and str(t.get("name")).strip() != str(t.get("id") or ""))
        self.logger.log(f"Resolved titles for {named}/{len(out)} selected track(s).")
        return out


class PlaylistEngine:
    def __init__(self, db: DB, tidal: TidalClient, logger: Any):
        self.db = db
        self.tidal = tidal
        self.logger = logger
        self.last_selected_tracks: List[dict] = []
        self.last_run_summaries: List[PlaylistRunSummary] = []

    def select_tracks(
        self,
        source_tracks: Sequence[dict],
        count: int,
        exclude_last_n_runs: int,
        recent_ids: set[str],
    ) -> List[dict]:
        deduped = []
        seen = set()
        for track in source_tracks:
            tid = str(track.get("id", ""))
            if not tid or tid in seen:
                continue
            seen.add(tid)
            deduped.append(track)

        eligible = [t for t in deduped if str(t.get("id")) not in recent_ids]

        if exclude_last_n_runs > 0 and recent_ids:
            self.logger.log(
                f"Excluding {len(recent_ids)} unique track id(s) from recent successful "
                f"run(s) across the selected target playlist(s) (local history)."
            )

        if len(eligible) < count:
            self.logger.log(
                f"Recent-run exclusion left only {len(eligible)} candidate(s); "
                f"relaxing to full source pool ({len(deduped)} tracks)."
            )
            eligible = deduped

        if not eligible:
            raise RuntimeError("No eligible tracks found in source.")

        actual_count = min(count, len(eligible))
        return random.sample(eligible, actual_count)

    def run_rotation(
        self,
        source_kind: str,
        source_playlist_id: str,
        target_playlist_ids: Sequence[str],
        count: int,
        exclude_last_n_runs: int,
    ) -> Tuple[bool, str]:
        tgts: List[str] = []
        src_key = source_playlist_id
        combined_preview: List[dict] = []
        self.last_run_summaries = []
        try:
            tgts = [str(x).strip() for x in target_playlist_ids if str(x).strip()]
            if not tgts:
                raise RuntimeError("No target playlists selected.")

            if source_kind == "collection":
                self.logger.log("Fetching My Collection tracks.")
                source_tracks = self.tidal.get_my_collection_tracks()
                src_key = SOURCE_COLLECTION_SENTINEL
            else:
                self.logger.log("Fetching source playlist tracks.")
                source_tracks = self.tidal.get_playlist_tracks(source_playlist_id)
                src_key = source_playlist_id

            self.logger.log(f"Fetched {len(source_tracks)} source tracks.")

            failures: List[str] = []
            for tgt in tgts:
                sel: List[dict] = []
                try:
                    recent_ids = (
                        self.db.recent_track_ids(tgt, exclude_last_n_runs)
                        if exclude_last_n_runs > 0
                        else set()
                    )
                    sel = self.select_tracks(
                        source_tracks, count, exclude_last_n_runs, recent_ids
                    )
                    sel = self.tidal.hydrate_track_metadata(sel)
                    if source_kind == "collection":
                        try:
                            self.db.upsert_collection_cache(sel)
                        except Exception:
                            pass
                    combined_preview.extend(sel)
                    ids = [str(t.get("id", "")) for t in sel]
                    self.logger.log(
                        f"Selected {len(sel)} tracks for target {tgt}; writing playlist."
                    )
                    self.tidal.replace_playlist_tracks(tgt, ids)
                    one = f"Updated playlist {tgt} with {len(sel)} tracks."
                    self.db.save_run(src_key, tgt, sel, "success", one)
                    self.last_run_summaries.append(
                        PlaylistRunSummary(playlist_id=tgt, playlist_name="", tracks=list(sel))
                    )
                except Exception as exc:
                    msg = str(exc)
                    self.db.save_run(src_key, tgt, sel, "failed", msg)
                    self.last_run_summaries.append(
                        PlaylistRunSummary(
                            playlist_id=tgt,
                            playlist_name="",
                            tracks=list(sel),
                            status="failed",
                        )
                    )
                    self.logger.log(f"Rotation failed on target {tgt}: {msg}")
                    failures.append(f"{tgt}: {msg}")

            self.last_selected_tracks = combined_preview
            if failures:
                ok_n = len(tgts) - len(failures)
                msg = (
                    f"Updated {ok_n}/{len(tgts)} playlist(s); "
                    f"{len(failures)} failed: {'; '.join(failures)}"
                )
                self.logger.log(msg)
                return False, msg

            msg = f"Updated {len(tgts)} playlist(s) with up to {count} track(s) each (independent random picks)."
            self.logger.log(msg)
            return True, msg
        except Exception as exc:
            self.last_selected_tracks = combined_preview
            msg = str(exc)
            self.logger.log(f"Rotation failed: {msg}")
            if tgts:
                for tgt in tgts:
                    self.db.save_run(src_key, tgt, [], "failed", msg)
            return False, msg


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.db = DB(DB_PATH)
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(980, 700)

        self.log_widget = QPlainTextEdit()
        self.log_widget.setReadOnly(True)
        self.logger = AppLogger(self.log_widget)
        self.tidal = TidalClient(self.db, self.logger)
        self.engine = PlaylistEngine(self.db, self.tidal, self.logger)
        self.playlists: List[Playlist] = []

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_schedule)
        self.timer.start(60_000)

        self._build_ui()
        self._load_saved_form()
        self.logger.log("App started.")
        QTimer.singleShot(400, self._maybe_auto_refresh_playlists)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        credentials_box = QGroupBox("TIDAL API Settings")
        cred_form = QFormLayout(credentials_box)
        self.client_id_edit = QLineEdit()
        self.client_secret_edit = QLineEdit()
        self.client_secret_edit.setEchoMode(QLineEdit.Password)
        self.redirect_uri_edit = QLineEdit(DEFAULT_REDIRECT_URI)
        self.scope_edit = QLineEdit()
        cred_form.addRow("Client ID", self.client_id_edit)
        cred_form.addRow("Client Secret", self.client_secret_edit)
        cred_form.addRow("Redirect URI", self.redirect_uri_edit)
        cred_form.addRow("Scope", self.scope_edit)

        cred_buttons = QHBoxLayout()
        self.save_api_btn = QPushButton("Save API Settings")
        self.login_btn = QPushButton("Login to TIDAL")
        self.refresh_btn = QPushButton("Refresh Playlists")
        cred_buttons.addWidget(self.save_api_btn)
        cred_buttons.addWidget(self.login_btn)
        cred_buttons.addWidget(self.refresh_btn)
        cred_buttons.addStretch()
        cred_form.addRow("", cred_buttons)

        self.save_api_btn.clicked.connect(self.save_api_settings)
        self.login_btn.clicked.connect(self.login_to_tidal)
        self.refresh_btn.clicked.connect(self.refresh_playlists)

        config_box = QGroupBox("Rotation Config")
        config_layout = QGridLayout(config_box)
        self.source_kind_combo = QComboBox()
        self.source_kind_combo.addItem("Playlist", "playlist")
        self.source_kind_combo.addItem("My Collection (saved tracks)", "collection")
        self.source_kind_combo.currentIndexChanged.connect(self._apply_source_kind_ui)

        self.source_combo = QComboBox()
        self.source_id_edit = QLineEdit()
        self.source_id_edit.setPlaceholderText("Paste source playlist URL or UUID (optional)")
        self.target_list = QListWidget()
        self.target_list.setMinimumHeight(140)
        self.target_list.setToolTip("Check every playlist that should receive the same random track pick each run.")
        self.track_count_spin = QSpinBox()
        self.track_count_spin.setRange(1, 10000)
        self.track_count_spin.setValue(100)
        self.interval_hours_spin = QSpinBox()
        self.interval_hours_spin.setRange(1, 8760)
        self.interval_hours_spin.setValue(48)
        self.exclude_recent_check = QCheckBox("Exclude tracks that appeared in the last")
        self.exclude_recent_runs_spin = QSpinBox()
        self.exclude_recent_runs_spin.setRange(1, 500)
        self.exclude_recent_runs_spin.setValue(5)
        self.exclude_recent_suffix = QLabel("successful runs for this target (saved in local history)")
        self.exclude_recent_suffix.setWordWrap(True)
        exclude_h = QHBoxLayout()
        exclude_h.addWidget(self.exclude_recent_check)
        exclude_h.addWidget(self.exclude_recent_runs_spin)
        exclude_h.addWidget(self.exclude_recent_suffix)
        exclude_h.addStretch()
        self.exclude_recent_check.setChecked(True)
        self.exclude_recent_check.toggled.connect(self.exclude_recent_runs_spin.setEnabled)

        self.auto_refresh_check = QCheckBox("Enable auto-refresh while app is open")
        self.run_now_btn = QPushButton("Run Now")
        self.save_job_btn = QPushButton("Save Job")

        config_layout.addWidget(QLabel("Source"), 0, 0)
        config_layout.addWidget(self.source_kind_combo, 0, 1)
        config_layout.addWidget(QLabel("Source Playlist"), 1, 0)
        config_layout.addWidget(self.source_combo, 1, 1)
        config_layout.addWidget(QLabel("Source Playlist URL/ID"), 2, 0)
        config_layout.addWidget(self.source_id_edit, 2, 1)
        config_layout.addWidget(QLabel("Target Playlists"), 3, 0, Qt.AlignTop)
        config_layout.addWidget(self.target_list, 3, 1)
        config_layout.addWidget(QLabel("Track Count"), 4, 0)
        config_layout.addWidget(self.track_count_spin, 4, 1)
        config_layout.addWidget(QLabel("Interval Hours"), 5, 0)
        config_layout.addWidget(self.interval_hours_spin, 5, 1)
        config_layout.addWidget(QLabel("Repeat avoidance"), 6, 0)
        config_layout.addLayout(exclude_h, 6, 1)
        config_layout.addWidget(self.auto_refresh_check, 7, 0, 1, 2)

        row_btns = QHBoxLayout()
        row_btns.addWidget(self.save_job_btn)
        row_btns.addWidget(self.run_now_btn)
        row_btns.addStretch()
        config_layout.addLayout(row_btns, 8, 0, 1, 2)

        self.save_job_btn.clicked.connect(self.save_job)
        self.run_now_btn.clicked.connect(self.run_now)

        notify_box = QGroupBox("Notifications (after rotation)")
        notify_form = QFormLayout(notify_box)
        self.notify_enable_check = QCheckBox("Send notification when a run finishes")
        self.notify_success_check = QCheckBox("On success")
        self.notify_failure_check = QCheckBox("On failure")
        self.notify_success_check.setChecked(True)
        notify_when = QHBoxLayout()
        notify_when.addWidget(self.notify_success_check)
        notify_when.addWidget(self.notify_failure_check)
        notify_when.addStretch()

        self.email_enable_check = QCheckBox("Email (SMTP)")
        self.smtp_host_edit = QLineEdit()
        self.smtp_host_edit.setPlaceholderText("smtp.gmail.com")
        self.smtp_port_spin = QSpinBox()
        self.smtp_port_spin.setRange(1, 65535)
        self.smtp_port_spin.setValue(587)
        self.smtp_tls_check = QCheckBox("Use STARTTLS (uncheck for SMTPS on port 465)")
        self.smtp_tls_check.setChecked(True)
        self.smtp_user_edit = QLineEdit()
        self.smtp_pass_edit = QLineEdit()
        self.smtp_pass_edit.setEchoMode(QLineEdit.Password)
        self.email_from_edit = QLineEdit()
        self.email_to_edit = QLineEdit()
        self.email_to_edit.setPlaceholderText("you@example.com, other@example.com")

        self.push_enable_check = QCheckBox("Push (HTTP — ntfy.sh, Slack webhook, etc.)")
        self.push_url_edit = QLineEdit()
        self.push_url_edit.setPlaceholderText("https://ntfy.sh/your-secret-topic")
        self.notify_max_tracks_spin = QSpinBox()
        self.notify_max_tracks_spin.setRange(5, 500)
        self.notify_max_tracks_spin.setValue(50)
        self.notify_max_tracks_spin.setToolTip("Max tracks listed per playlist in the message body.")

        notify_form.addRow("", self.notify_enable_check)
        notify_form.addRow("When", notify_when)
        notify_form.addRow("", self.email_enable_check)
        notify_form.addRow("SMTP host", self.smtp_host_edit)
        notify_form.addRow("SMTP port", self.smtp_port_spin)
        notify_form.addRow("", self.smtp_tls_check)
        notify_form.addRow("SMTP user", self.smtp_user_edit)
        notify_form.addRow("SMTP password", self.smtp_pass_edit)
        notify_form.addRow("From", self.email_from_edit)
        notify_form.addRow("To", self.email_to_edit)
        notify_form.addRow("", self.push_enable_check)
        notify_form.addRow("Push URL", self.push_url_edit)
        notify_form.addRow("Max tracks / playlist in message", self.notify_max_tracks_spin)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Playlist", "ID", "Tracks"])
        self.table.horizontalHeader().setStretchLastSection(True)

        self.preview_table = QTableWidget(0, 3)
        self.preview_table.setHorizontalHeaderLabels(["Track", "Artist", "Track ID"])
        self.preview_table.horizontalHeader().setStretchLastSection(True)

        root.addWidget(credentials_box)
        root.addWidget(config_box)
        root.addWidget(notify_box)
        root.addWidget(QLabel("Playlists"))
        root.addWidget(self.table, 1)
        root.addWidget(QLabel("Preview Selection"))
        root.addWidget(self.preview_table, 1)
        root.addWidget(QLabel("Log"))
        root.addWidget(self.log_widget, 1)

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Ready")

        menubar = self.menuBar()
        file_menu = menubar.addMenu("File")
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        self._apply_source_kind_ui()

    def _apply_source_kind_ui(self) -> None:
        use_playlist = self.source_kind_combo.currentData() == "playlist"
        self.source_combo.setEnabled(use_playlist)
        self.source_id_edit.setEnabled(use_playlist)

    def _checked_target_playlist_ids(self) -> List[str]:
        out: List[str] = []
        for i in range(self.target_list.count()):
            it = self.target_list.item(i)
            if it.checkState() == Qt.Checked:
                pid = it.data(Qt.UserRole)
                if pid:
                    out.append(str(pid))
        return out

    def _set_targets_checked(self, ids: Sequence[str]) -> None:
        want = {str(x) for x in ids if x}
        for i in range(self.target_list.count()):
            it = self.target_list.item(i)
            pid = str(it.data(Qt.UserRole) or "")
            it.setCheckState(Qt.Checked if pid in want else Qt.Unchecked)

    def _load_saved_form(self) -> None:
        settings = self.db.get_config("tidal_settings", {})
        self.client_id_edit.setText(settings.get("client_id", ""))
        self.client_secret_edit.setText(settings.get("client_secret", ""))
        saved_r = (settings.get("redirect_uri") or "").strip()
        saved_s = (settings.get("scope") or "").strip()
        self.redirect_uri_edit.setText(
            saved_r
            or (os.environ.get("TIDAL_DEFAULT_REDIRECT_URI") or "").strip()
            or DEFAULT_REDIRECT_URI
        )
        self.scope_edit.setText(
            saved_s or (os.environ.get("TIDAL_DEFAULT_SCOPE") or "").strip() or DEFAULT_SCOPE
        )

        job = self.db.get_config("rotation_job", {})
        self.track_count_spin.setValue(int(job.get("track_count", 100)))
        self.interval_hours_spin.setValue(int(job.get("interval_hours", 48)))
        legacy_n = int(job.get("cooldown_cycles", 5))
        n_runs = int(job.get("exclude_recent_runs", legacy_n))
        self.exclude_recent_runs_spin.setValue(max(1, min(500, n_runs)))
        if "exclude_recent_runs_enabled" in job:
            self.exclude_recent_check.setChecked(bool(job["exclude_recent_runs_enabled"]))
        else:
            self.exclude_recent_check.setChecked(legacy_n > 0)
        self.exclude_recent_runs_spin.setEnabled(self.exclude_recent_check.isChecked())
        self.auto_refresh_check.setChecked(bool(job.get("auto_refresh", False)))
        sk = job.get("source_kind", "playlist")
        idx = 1 if sk == "collection" else 0
        self.source_kind_combo.setCurrentIndex(idx)
        self.source_id_edit.setText(job.get("source_playlist_id", "") or "")
        self._apply_source_kind_ui()
        self._load_notification_form(self.db.get_config("notification_settings", {}))

    def _notification_settings_from_form(self) -> dict:
        return {
            "enabled": self.notify_enable_check.isChecked(),
            "notify_on_success": self.notify_success_check.isChecked(),
            "notify_on_failure": self.notify_failure_check.isChecked(),
            "email_enabled": self.email_enable_check.isChecked(),
            "smtp_host": self.smtp_host_edit.text().strip(),
            "smtp_port": self.smtp_port_spin.value(),
            "smtp_use_tls": self.smtp_tls_check.isChecked(),
            "smtp_user": self.smtp_user_edit.text().strip(),
            "smtp_password": self.smtp_pass_edit.text(),
            "email_from": self.email_from_edit.text().strip(),
            "email_to": self.email_to_edit.text().strip(),
            "push_enabled": self.push_enable_check.isChecked(),
            "push_url": self.push_url_edit.text().strip(),
            "max_tracks_per_playlist": self.notify_max_tracks_spin.value(),
        }

    def _load_notification_form(self, settings: dict) -> None:
        cfg = {**default_notification_settings(), **(settings or {})}
        self.notify_enable_check.setChecked(bool(cfg.get("enabled")))
        self.notify_success_check.setChecked(bool(cfg.get("notify_on_success", True)))
        self.notify_failure_check.setChecked(bool(cfg.get("notify_on_failure")))
        self.email_enable_check.setChecked(bool(cfg.get("email_enabled")))
        self.smtp_host_edit.setText(str(cfg.get("smtp_host") or ""))
        self.smtp_port_spin.setValue(int(cfg.get("smtp_port") or 587))
        self.smtp_tls_check.setChecked(bool(cfg.get("smtp_use_tls", True)))
        self.smtp_user_edit.setText(str(cfg.get("smtp_user") or ""))
        self.smtp_pass_edit.setText(str(cfg.get("smtp_password") or ""))
        self.email_from_edit.setText(str(cfg.get("email_from") or ""))
        self.email_to_edit.setText(str(cfg.get("email_to") or ""))
        self.push_enable_check.setChecked(bool(cfg.get("push_enabled")))
        self.push_url_edit.setText(str(cfg.get("push_url") or ""))
        self.notify_max_tracks_spin.setValue(int(cfg.get("max_tracks_per_playlist") or 50))

    def _effective_notification_settings(self) -> dict:
        return merge_notification_settings(self._notification_settings_from_form())

    def _summaries_with_playlist_names(self) -> List[PlaylistRunSummary]:
        names = {str(p.id): p.name for p in self.playlists}
        out: List[PlaylistRunSummary] = []
        for s in self.engine.last_run_summaries:
            out.append(
                PlaylistRunSummary(
                    playlist_id=s.playlist_id,
                    playlist_name=names.get(s.playlist_id, s.playlist_id),
                    tracks=list(s.tracks),
                    status=s.status,
                )
            )
        return out

    def _send_run_notifications(self, ok: bool, msg: str) -> None:
        settings = self._effective_notification_settings()
        if not settings.get("enabled"):
            return
        summaries = self._summaries_with_playlist_names()

        def _work() -> list[str]:
            return send_rotation_notifications(
                settings,
                summaries,
                success=ok,
                summary_line=msg,
                log=self.logger.log,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_work)
            while not future.done():
                QApplication.processEvents()
                time.sleep(0.02)
            errors = future.result()

        if not errors:
            if settings.get("email_enabled"):
                self.logger.log(f"Notification: email sent to {settings.get('email_to', '')!r}.")
        for err in errors:
            self.logger.log(f"Notification error: {err}")

    def save_api_settings(self) -> None:
        self.tidal.save_settings(
            self.client_id_edit.text(),
            self.client_secret_edit.text(),
            self.redirect_uri_edit.text(),
            self.scope_edit.text(),
        )
        self.logger.log("Saved API settings.")
        self.statusBar().showMessage("API settings saved", 3000)

    def login_to_tidal(self) -> None:
        try:
            self.save_api_settings()
            self.tidal.authenticate_interactive()
            self.statusBar().showMessage("Authenticated", 3000)
            self.refresh_playlists()
        except Exception as exc:
            QMessageBox.critical(self, "Login failed", str(exc))

    def _maybe_auto_refresh_playlists(self) -> None:
        if not self.tidal.access_token():
            self.logger.log("Not logged in — use Login to TIDAL, then playlists load automatically.")
            return
        try:
            self.playlists = self.tidal.get_my_playlists()
            self._populate_playlist_widgets()
            self.logger.log(f"Loaded {len(self.playlists)} playlists (auto-fetch).")
            self.statusBar().showMessage("Playlists loaded", 3000)
        except Exception as exc:
            self.logger.log(f"Auto playlist fetch failed (use Refresh Playlists): {exc}")

    def refresh_playlists(self) -> None:
        try:
            self.playlists = self.tidal.get_my_playlists()
            self._populate_playlist_widgets()
            self.logger.log(f"Loaded {len(self.playlists)} playlists.")
            self.statusBar().showMessage("Playlists refreshed", 3000)
        except Exception as exc:
            QMessageBox.critical(self, "Refresh failed", str(exc))

    def _populate_preview_table(self, tracks: Sequence[dict]) -> None:
        self.preview_table.setRowCount(0)
        for track in tracks:
            row = self.preview_table.rowCount()
            self.preview_table.insertRow(row)
            self.preview_table.setItem(row, 0, QTableWidgetItem(str(track.get("name", ""))))
            self.preview_table.setItem(row, 1, QTableWidgetItem(str(track.get("artist", ""))))
            self.preview_table.setItem(row, 2, QTableWidgetItem(str(track.get("id", ""))))

    def _populate_playlist_widgets(self) -> None:
        current_source = self.source_combo.currentData()
        checked = self._checked_target_playlist_ids()

        self.source_combo.clear()
        self.target_list.clear()
        self.table.setRowCount(0)

        for p in self.playlists:
            self.source_combo.addItem(p.name, p.id)
            item = QListWidgetItem(p.name)
            item.setData(Qt.UserRole, p.id)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            self.target_list.addItem(item)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(p.name))
            self.table.setItem(row, 1, QTableWidgetItem(p.id))
            self.table.setItem(row, 2, QTableWidgetItem(str(p.track_count)))

        self._restore_combo_selection(self.source_combo, current_source)
        self._set_targets_checked(checked)

        job = self.db.get_config("rotation_job", {})
        if job.get("source_playlist_id"):
            self._restore_combo_selection(self.source_combo, job["source_playlist_id"])
        t_ids = job.get("target_playlist_ids")
        if not t_ids and job.get("target_playlist_id"):
            t_ids = [job["target_playlist_id"]]
        if t_ids:
            self._set_targets_checked(t_ids)

    @staticmethod
    def _restore_combo_selection(combo: QComboBox, playlist_id: Optional[str]) -> None:
        if not playlist_id:
            return
        idx = combo.findData(playlist_id)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def save_job(self) -> None:
        source_kind = str(self.source_kind_combo.currentData() or "playlist")
        if source_kind == "collection":
            source_id = ""
        else:
            source_id = extract_playlist_id(self.source_id_edit.text()) or self.source_combo.currentData()
            if not source_id:
                QMessageBox.warning(
                    self,
                    "Missing source",
                    "Choose a source playlist or paste its URL/UUID.",
                )
                return
            self.source_id_edit.setText(source_id)

        target_ids = self._checked_target_playlist_ids()
        if not target_ids:
            QMessageBox.warning(
                self,
                "Missing targets",
                "Check one or more target playlists in the list.",
            )
            return

        excl_on = self.exclude_recent_check.isChecked()
        excl_n = self.exclude_recent_runs_spin.value() if excl_on else 0
        job = {
            "source_kind": source_kind,
            "source_playlist_id": source_id,
            "target_playlist_ids": target_ids,
            "target_playlist_id": target_ids[0],
            "track_count": self.track_count_spin.value(),
            "interval_hours": self.interval_hours_spin.value(),
            "exclude_recent_runs_enabled": excl_on,
            "exclude_recent_runs": self.exclude_recent_runs_spin.value(),
            "cooldown_cycles": excl_n,
            "auto_refresh": self.auto_refresh_check.isChecked(),
            "last_run_utc": self.db.get_config("rotation_job", {}).get("last_run_utc"),
        }
        self.db.set_config("rotation_job", job)
        self.db.set_config("notification_settings", self._notification_settings_from_form())
        self.logger.log(
            f"Saved rotation job. source={source_kind} targets={len(target_ids)} playlist(s)"
        )
        self.statusBar().showMessage("Job saved", 3000)

    def run_now(self) -> None:
        self.save_job()
        job = self.db.get_config("rotation_job", {})
        try:
            en = job.get("exclude_recent_runs_enabled")
            if en is None:
                en = int(job.get("cooldown_cycles", 0)) > 0
            if en:
                excl = int(job.get("exclude_recent_runs", job.get("cooldown_cycles", 5)))
            else:
                excl = 0
            t_ids = job.get("target_playlist_ids")
            if not t_ids:
                tid = job.get("target_playlist_id", "")
                t_ids = [tid] if tid else []
            ok, msg = self.engine.run_rotation(
                source_kind=str(job.get("source_kind", "playlist")),
                source_playlist_id=str(job.get("source_playlist_id", "")),
                target_playlist_ids=t_ids,
                count=int(job["track_count"]),
                exclude_last_n_runs=excl,
            )
            self._populate_preview_table(self.engine.last_selected_tracks)
            job["last_run_utc"] = utcnow().isoformat()
            self.db.set_config("rotation_job", job)
            self._send_run_notifications(ok, msg)
            if ok:
                self.statusBar().showMessage("Playlist updated", 3000)
            else:
                QMessageBox.warning(self, "Rotation failed", msg)
        except NotImplementedError as exc:
            QMessageBox.information(self, "Endpoint update required", str(exc))
        except Exception as exc:
            QMessageBox.critical(self, "Rotation failed", str(exc))

    def check_schedule(self) -> None:
        job = self.db.get_config("rotation_job", {})
        if not job or not job.get("auto_refresh"):
            return
        last_run = job.get("last_run_utc")
        interval_hours = int(job.get("interval_hours", 48))
        due = False
        if not last_run:
            due = True
        else:
            last_dt = datetime.fromisoformat(last_run)
            due = utcnow() >= last_dt + timedelta(hours=interval_hours)
        if due:
            self.logger.log("Scheduled rotation is due; running job.")
            self.run_now()


def main() -> int:
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
