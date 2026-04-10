#!/usr/bin/env python3
"""
TIDAL Playlist Rotator v6.2

macOS-friendly PySide6 GUI skeleton for rotating a target playlist from a source playlist.

Status:
- GUI: implemented
- Local SQLite config/history: implemented
- Scheduler: implemented (runs while app is open)
- TIDAL OAuth/API: scaffolded; requires app registration and endpoint verification

Notes:
- This project intentionally targets TIDAL's official developer platform rather than UI automation.
- Exact user-playlist read/write endpoints/scopes should be verified against the live TIDAL Web API docs
  for the user's app/account, because the platform is still evolving.
"""
from __future__ import annotations

import base64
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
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
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QSpinBox,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "TIDAL Playlist Rotator v6.3"
APP_DIR = Path.home() / ".tidal_playlist_rotator"
DB_PATH = APP_DIR / "app.db"
SETTINGS_PATH = APP_DIR / "settings.json"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
DEFAULT_SCOPE = "playlists.read"
DEFAULT_SOURCE_PLAYLIST_ID = "14e35dff-e944-4103-9da0-75c9d9adf477"
DEFAULT_TARGET_PLAYLIST_ID = "4d61e29f-4afe-465b-8a10-64501d9808fe"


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
        self.conn = sqlite3.connect(self.path)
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
        return json.loads(row["value"])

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
        cooldown_cycles: int,
    ) -> set[str]:
        if cooldown_cycles <= 0:
            return set()
        rows = self.conn.execute(
            """
            SELECT id FROM run_history
            WHERE target_playlist_id = ? AND status = 'success'
            ORDER BY id DESC
            LIMIT ?
            """,
            (target_playlist_id, cooldown_cycles),
        ).fetchall()
        run_ids = [str(r["id"]) for r in rows]
        if not run_ids:
            return set()
        placeholders = ",".join("?" * len(run_ids))
        tracks = self.conn.execute(
            f"SELECT track_id FROM run_tracks WHERE run_id IN ({placeholders})",
            run_ids,
        ).fetchall()
        return {str(r["track_id"]) for r in tracks}


@dataclass
class Playlist:
    id: str
    name: str
    track_count: int = 0


class OAuthCallbackServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765):
        self.host = host
        self.port = port
        self.code: Optional[str] = None
        self.state: Optional[str] = None
        self.error: Optional[str] = None
        self.server: Optional[HTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                parent.code = qs.get("code", [None])[0]
                parent.state = qs.get("state", [None])[0]
                parent.error = qs.get("error", [None])[0]
                body = b"Authentication complete. You can close this window."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args):
                return

        self.server = HTTPServer((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.handle_request, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            try:
                self.server.server_close()
            except Exception:
                pass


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
        # The public docs clearly use /v2 resources. The exact "my playlists" route is
        # not exposed cleanly in the text-rendered docs, so the client probes a small
        # set of plausible read endpoints below and logs the outcome.
        "catalog_playlists": "/playlists",
        "playlist_items": "/playlists/{playlist_id}/relationships/items",
        "playlist_items_alt": "/playlists/{playlist_id}/items",
        "user_playlists_rel": "/users/me/relationships/playlists",
        "user_playlists": "/users/me/playlists",
        "me": "/users/me",
        "create_playlist": "/playlists",
    }

    def __init__(self, db: DB, logger: AppLogger):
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
        self.redirect_uri = settings.get("redirect_uri", DEFAULT_REDIRECT_URI)
        self.scope = settings.get("scope", "")

    def save_settings(self, client_id: str, client_secret: str, redirect_uri: str, scope: str) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri.strip() or DEFAULT_REDIRECT_URI
        self.scope = scope.strip()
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
        state = secrets.token_urlsafe(24)
        code_verifier, code_challenge = self._generate_pkce_pair()
        callback = urllib.parse.urlparse(self.redirect_uri)
        server = OAuthCallbackServer(callback.hostname or "127.0.0.1", callback.port or 8765)
        server.start()

        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
        }
        auth_url = f"{self.AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"
        self.logger.log("Opening browser for TIDAL OAuth login.")
        webbrowser.open(auth_url)

        timeout = time.time() + 180
        while time.time() < timeout and not server.code and not server.error:
            QApplication.processEvents()
            time.sleep(0.2)
        server.stop()

        if server.error:
            raise RuntimeError(f"OAuth error: {server.error}")
        if not server.code:
            raise RuntimeError("OAuth timed out waiting for callback.")
        if server.state != state:
            raise RuntimeError("OAuth state mismatch.")

        self.exchange_code_for_token(server.code, code_verifier)
        self.logger.log("Authenticated successfully.")

    def exchange_code_for_token(self, code: str, code_verifier: str) -> None:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": code_verifier,
        }
        resp = self.session.post(f"{self.AUTH_BASE}/token", data=data, timeout=30)
        if not resp.ok:
            raise RuntimeError(f"Token exchange failed: {resp.status_code} {resp.text}")
        token = resp.json()
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        self.save_token_data(token)

    def refresh_access_token(self) -> None:
        token = self.token_data()
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("No refresh token available.")
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        resp = self.session.post(f"{self.AUTH_BASE}/token", data=data, timeout=30)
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

    def get_my_playlists(self) -> List[Playlist]:
        token = self.token_data()
        granted_scope = token.get("scope", "")
        if granted_scope:
            self.logger.log(f"Granted token scope: {granted_scope}")
        else:
            self.logger.log("Granted token scope was not returned in token payload.")

        candidates = [
            (self.ENDPOINTS["catalog_playlists"], {}),
            (self.ENDPOINTS["catalog_playlists"], {"include": "playlists"}),
            (self.ENDPOINTS["user_playlists_rel"], {}),
            (self.ENDPOINTS["user_playlists"], {}),
        ]

        last_error = None
        for path, params in candidates:
            url = f"{self.API_BASE}{path}"
            self.logger.log(f"Trying playlist endpoint: {url} params={params}")
            try:
                resp = self._get_raw(path, params=params or None)
                preview = resp.text[:400].replace("\\n", " ")
                self.logger.log(f"Playlist endpoint status {resp.status_code}: {preview}")
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                data = resp.json()
                playlists = self._extract_playlists(data)
                if playlists:
                    self.logger.log(f"Loaded {len(playlists)} playlists from {path}.")
                    return playlists
                self.logger.log(f"Endpoint {path} returned no playlists.")
            except Exception as exc:
                last_error = exc
                self.logger.log(f"Playlist endpoint failed: {exc}")

        if last_error:
            raise RuntimeError(
                "Unable to load playlists from TIDAL. Check the log pane for the endpoint/status details."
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

            if not artist_name:
                artists = attrs.get("artists") or []
                if artists and isinstance(artists, list) and isinstance(artists[0], dict):
                    artist_name = artists[0].get("name", "")
            if not artist_name:
                artist_name = attrs.get("artistName", "")

            if track_id:
                tracks.append(
                    {
                        "id": track_id,
                        "name": track_name,
                        "artist": artist_name,
                    }
                )
        return tracks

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

    def get_playlist_tracks(self, playlist_id: str) -> List[dict]:
        candidate_paths = [
            self.ENDPOINTS["playlist_items"].format(playlist_id=playlist_id),
            self.ENDPOINTS["playlist_items_alt"].format(playlist_id=playlist_id),
        ]
        last_error = None
        for path in candidate_paths:
            try:
                all_tracks: List[dict] = []
                page = 1
                params: Optional[dict] = {"include": "item", "page[size]": 20}
                while True:
                    try:
                        data = self._get(path, params=params)
                    except requests.HTTPError as exc:
                        response = getattr(exc, "response", None)
                        if response is not None and response.status_code == 429:
                            retry_after = response.headers.get("Retry-After", "5")
                            self.logger.log(f"Rate limited on {path}; stopping pagination for now (Retry-After={retry_after}).")
                            break
                        raise
                    page_tracks = self._extract_tracks(data)
                    all_tracks.extend(page_tracks)
                    self.logger.log(f"Fetched page {page} from {path}: {len(page_tracks)} tracks (page size request {params.get("page[size]", "default")}).")
                    next_params = self._next_params_from_links(data.get("links"))
                    if not next_params:
                        break
                    params = next_params
                    page += 1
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
        raise NotImplementedError("Playlist write support is still not implemented. Use preview mode for now.")


class PlaylistEngine:
    def __init__(self, db: DB, tidal: TidalClient, logger: AppLogger):
        self.db = db
        self.tidal = tidal
        self.logger = logger
        self.last_selected_tracks: List[dict] = []

    def select_tracks(
        self,
        source_tracks: Sequence[dict],
        count: int,
        target_playlist_id: str,
        cooldown_cycles: int,
    ) -> List[dict]:
        deduped = []
        seen = set()
        for track in source_tracks:
            tid = str(track.get("id", ""))
            if not tid or tid in seen:
                continue
            seen.add(tid)
            deduped.append(track)

        recent_ids = self.db.recent_track_ids(target_playlist_id, cooldown_cycles)
        eligible = [t for t in deduped if str(t.get("id")) not in recent_ids]

        if len(eligible) < count:
            self.logger.log(
                f"Cooldown excluded too many tracks; relaxing selection pool from {len(eligible)} to {len(deduped)}."
            )
            eligible = deduped

        if not eligible:
            raise RuntimeError("No eligible tracks found in source playlist.")

        actual_count = min(count, len(eligible))
        return random.sample(eligible, actual_count)

    def run_rotation(
        self,
        source_playlist_id: str,
        target_playlist_id: str,
        count: int,
        cooldown_cycles: int,
    ) -> Tuple[bool, str]:
        selected: List[dict] = []
        try:
            self.logger.log("Fetching source playlist tracks.")
            source_tracks = self.tidal.get_playlist_tracks(source_playlist_id)
            self.logger.log(f"Fetched {len(source_tracks)} source tracks.")

            selected = self.select_tracks(source_tracks, count, target_playlist_id, cooldown_cycles)
            self.last_selected_tracks = selected
            self.logger.log(f"Selected {len(selected)} tracks for target playlist preview.")

            msg = f"Preview ready with {len(selected)} tracks. Playlist write remains disabled."
            self.db.save_run(source_playlist_id, target_playlist_id, selected, "success", msg)
            self.logger.log(msg)
            return True, msg
        except Exception as exc:
            self.last_selected_tracks = selected
            msg = str(exc)
            self.db.save_run(source_playlist_id, target_playlist_id, selected, "failed", msg)
            self.logger.log(f"Rotation failed: {msg}")
            return False, msg


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.db = DB(DB_PATH)
        self.setWindowTitle(APP_NAME)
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
        self.source_combo = QComboBox()
        self.target_combo = QComboBox()
        self.source_id_edit = QLineEdit()
        self.target_id_edit = QLineEdit()
        self.source_id_edit.setPlaceholderText("Paste source playlist URL or UUID (optional)")
        self.target_id_edit.setPlaceholderText("Paste target playlist URL or UUID (optional)")
        self.track_count_spin = QSpinBox()
        self.track_count_spin.setRange(1, 10000)
        self.track_count_spin.setValue(100)
        self.interval_hours_spin = QSpinBox()
        self.interval_hours_spin.setRange(1, 8760)
        self.interval_hours_spin.setValue(48)
        self.cooldown_spin = QSpinBox()
        self.cooldown_spin.setRange(0, 100)
        self.cooldown_spin.setValue(2)
        self.auto_refresh_check = QCheckBox("Enable auto-refresh while app is open")
        self.run_now_btn = QPushButton("Run Now")
        self.save_job_btn = QPushButton("Save Job")

        config_layout.addWidget(QLabel("Source Playlist"), 0, 0)
        config_layout.addWidget(self.source_combo, 0, 1)
        config_layout.addWidget(QLabel("Target Playlist"), 1, 0)
        config_layout.addWidget(self.target_combo, 1, 1)
        config_layout.addWidget(QLabel("Source Playlist URL/ID"), 2, 0)
        config_layout.addWidget(self.source_id_edit, 2, 1)
        config_layout.addWidget(QLabel("Target Playlist URL/ID"), 3, 0)
        config_layout.addWidget(self.target_id_edit, 3, 1)
        config_layout.addWidget(QLabel("Track Count"), 4, 0)
        config_layout.addWidget(self.track_count_spin, 4, 1)
        config_layout.addWidget(QLabel("Interval Hours"), 5, 0)
        config_layout.addWidget(self.interval_hours_spin, 5, 1)
        config_layout.addWidget(QLabel("Cooldown Cycles"), 6, 0)
        config_layout.addWidget(self.cooldown_spin, 6, 1)
        config_layout.addWidget(self.auto_refresh_check, 7, 0, 1, 2)

        row_btns = QHBoxLayout()
        row_btns.addWidget(self.save_job_btn)
        row_btns.addWidget(self.run_now_btn)
        row_btns.addStretch()
        config_layout.addLayout(row_btns, 8, 0, 1, 2)

        self.save_job_btn.clicked.connect(self.save_job)
        self.run_now_btn.clicked.connect(self.run_now)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Playlist", "ID", "Tracks"])
        self.table.horizontalHeader().setStretchLastSection(True)

        self.preview_table = QTableWidget(0, 3)
        self.preview_table.setHorizontalHeaderLabels(["Track", "Artist", "Track ID"])
        self.preview_table.horizontalHeader().setStretchLastSection(True)

        root.addWidget(credentials_box)
        root.addWidget(config_box)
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

    def _load_saved_form(self) -> None:
        settings = self.db.get_config("tidal_settings", {})
        self.client_id_edit.setText(settings.get("client_id", ""))
        self.client_secret_edit.setText(settings.get("client_secret", ""))
        self.redirect_uri_edit.setText(settings.get("redirect_uri", DEFAULT_REDIRECT_URI))
        self.scope_edit.setText(settings.get("scope", DEFAULT_SCOPE))

        job = self.db.get_config("rotation_job", {})
        self.track_count_spin.setValue(int(job.get("track_count", 100)))
        self.interval_hours_spin.setValue(int(job.get("interval_hours", 48)))
        self.cooldown_spin.setValue(int(job.get("cooldown_cycles", 2)))
        self.auto_refresh_check.setChecked(bool(job.get("auto_refresh", False)))
        self.source_id_edit.setText(job.get("source_playlist_id", DEFAULT_SOURCE_PLAYLIST_ID))
        self.target_id_edit.setText(job.get("target_playlist_id", DEFAULT_TARGET_PLAYLIST_ID))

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
        except Exception as exc:
            QMessageBox.critical(self, "Login failed", str(exc))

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
        current_target = self.target_combo.currentData()

        self.source_combo.clear()
        self.target_combo.clear()
        self.table.setRowCount(0)

        for p in self.playlists:
            self.source_combo.addItem(p.name, p.id)
            self.target_combo.addItem(p.name, p.id)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(p.name))
            self.table.setItem(row, 1, QTableWidgetItem(p.id))
            self.table.setItem(row, 2, QTableWidgetItem(str(p.track_count)))

        self._restore_combo_selection(self.source_combo, current_source)
        self._restore_combo_selection(self.target_combo, current_target)

        job = self.db.get_config("rotation_job", {})
        if job.get("source_playlist_id"):
            self._restore_combo_selection(self.source_combo, job["source_playlist_id"])
        if job.get("target_playlist_id"):
            self._restore_combo_selection(self.target_combo, job["target_playlist_id"])

    @staticmethod
    def _restore_combo_selection(combo: QComboBox, playlist_id: Optional[str]) -> None:
        if not playlist_id:
            return
        idx = combo.findData(playlist_id)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def save_job(self) -> None:
        source_id = extract_playlist_id(self.source_id_edit.text()) or self.source_combo.currentData()
        target_id = extract_playlist_id(self.target_id_edit.text()) or self.target_combo.currentData()
        if not source_id or not target_id:
            QMessageBox.warning(self, "Missing selection", "Choose both source and target playlists, or paste both playlist URLs/IDs.")
            return

        self.source_id_edit.setText(source_id)
        self.target_id_edit.setText(target_id)

        job = {
            "source_playlist_id": source_id,
            "target_playlist_id": target_id,
            "track_count": self.track_count_spin.value(),
            "interval_hours": self.interval_hours_spin.value(),
            "cooldown_cycles": self.cooldown_spin.value(),
            "auto_refresh": self.auto_refresh_check.isChecked(),
            "last_run_utc": self.db.get_config("rotation_job", {}).get("last_run_utc"),
        }
        self.db.set_config("rotation_job", job)
        self.logger.log(f"Saved rotation job. source={source_id} target={target_id}")
        self.statusBar().showMessage("Job saved", 3000)

    def run_now(self) -> None:
        self.save_job()
        job = self.db.get_config("rotation_job", {})
        try:
            ok, msg = self.engine.run_rotation(
                source_playlist_id=job["source_playlist_id"],
                target_playlist_id=job["target_playlist_id"],
                count=int(job["track_count"]),
                cooldown_cycles=int(job["cooldown_cycles"]),
            )
            self._populate_preview_table(self.engine.last_selected_tracks)
            job["last_run_utc"] = utcnow().isoformat()
            self.db.set_config("rotation_job", job)
            if ok:
                self.statusBar().showMessage("Preview generated", 3000)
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
