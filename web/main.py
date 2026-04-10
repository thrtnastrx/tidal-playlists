"""
Browser-based UI for TIDAL Playlist Rotator.

Register at developer.tidal.com:
  Redirect URI: http://<docker-host>:8080/auth/callback
Set the same value in "Redirect URI" on the settings form.

Set WEB_SECRET_KEY (32+ chars) for session cookies in production.
"""
from __future__ import annotations

import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import tidal_playlist_rotator_v6_6 as tidal

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# --- shared state (single uvicorn worker) ---
_db: Optional[tidal.DB] = None
_list_logger: Optional["ListLogger"] = None
_tidal: Optional[tidal.TidalClient] = None
_engine: Optional[tidal.PlaylistEngine] = None
_scheduler_started = False


class ListLogger:
    """Duck-compatible with AppLogger; stores lines for the web UI."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.lines.append(f"[{stamp}] {msg}")
        if len(self.lines) > 500:
            self.lines = self.lines[-400:]


def db() -> tidal.DB:
    global _db
    if _db is None:
        _db = tidal.DB(tidal.DB_PATH)
    return _db


def list_logger() -> ListLogger:
    global _list_logger
    if _list_logger is None:
        _list_logger = ListLogger()
    return _list_logger


def get_tidal() -> tidal.TidalClient:
    global _tidal
    if _tidal is None:
        _tidal = tidal.TidalClient(db(), list_logger())
    else:
        _tidal.load_settings()
    return _tidal


def get_engine() -> tidal.PlaylistEngine:
    global _engine
    if _engine is None:
        _engine = tidal.PlaylistEngine(db(), get_tidal(), list_logger())
    return _engine


def _safe_access_token(tl: tidal.TidalClient) -> Optional[str]:
    """access_token() may refresh and raise — avoid 500 on the home page."""
    try:
        return tl.access_token()
    except Exception as exc:
        list_logger().log(f"OAuth token check failed: {exc}")
        return None


def _normalize_playlist_id_list(val: Any) -> list[str]:
    """
    Job JSON may store target_playlist_ids as a list, a single string, or rarely a
    non-list scalar — Jinja `p.id in selected` raises TypeError if `selected` is not a list.
    """
    if val is None:
        return []
    if isinstance(val, bool):
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    if isinstance(val, (str, int, float)):
        s = str(val).strip()
        return [s] if s else []
    return []


def _run_job_now() -> tuple[bool, str]:
    job = db().get_config("rotation_job", {})
    t = get_tidal()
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
    return get_engine().run_rotation(
        source_kind=str(job.get("source_kind", "playlist")),
        source_playlist_id=str(job.get("source_playlist_id", "")),
        target_playlist_ids=t_ids,
        count=int(job.get("track_count", 100)),
        exclude_last_n_runs=excl,
    )


def _scheduler_loop() -> None:
    while True:
        time.sleep(60)
        try:
            job = db().get_config("rotation_job", {})
            if not job or not job.get("auto_refresh"):
                continue
            last_run = job.get("last_run_utc")
            interval_hours = int(job.get("interval_hours", 48))
            due = not last_run
            if last_run:
                last_dt = datetime.fromisoformat(last_run)
                due = tidal.utcnow() >= last_dt + timedelta(hours=interval_hours)
            if due:
                list_logger().log("Scheduled rotation is due; running job.")
                ok, msg = _run_job_now()
                job["last_run_utc"] = tidal.utcnow().isoformat()
                db().set_config("rotation_job", job)
                list_logger().log(msg if ok else f"Scheduled run failed: {msg}")
        except Exception as exc:
            list_logger().log(f"Scheduler error: {exc}")


def create_app() -> FastAPI:
    secret = os.environ.get("WEB_SECRET_KEY", "").strip()
    if len(secret) < 16:
        secret = "dev-insecure-change-WEB_SECRET_KEY-in-production-min-32-chars!!"

    app = FastAPI(title="TIDAL Playlist Rotator (Web)")
    app.add_middleware(SessionMiddleware, secret_key=secret, same_site="lax")

    @app.on_event("startup")
    def _startup() -> None:
        global _scheduler_started
        if not _scheduler_started:
            _scheduler_started = True
            threading.Thread(target=_scheduler_loop, daemon=True, name="rotation-scheduler").start()
            list_logger().log("Web UI started (scheduler thread active).")

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Any:
        tl = get_tidal()
        tl.load_settings()
        job = db().get_config("rotation_job", {}) or {}
        settings = db().get_config("tidal_settings", {}) or {}
        if not isinstance(job, dict):
            job = {}
        if not isinstance(settings, dict):
            settings = {}
        playlists: list[tidal.Playlist] = []
        err = request.query_params.get("err")
        if err:
            err = urllib.parse.unquote(err)
        ok = request.query_params.get("ok")
        if ok:
            ok = urllib.parse.unquote(ok)
        token = _safe_access_token(tl)
        if token:
            try:
                playlists = tl.get_my_playlists()
            except Exception as exc:
                list_logger().log(f"Playlist load failed: {exc}")
        raw_targets = job.get("target_playlist_ids")
        if not raw_targets and job.get("target_playlist_id"):
            raw_targets = [job.get("target_playlist_id")]
        target_selected_ids = _normalize_playlist_id_list(raw_targets)
        source_playlist_id_saved = str(job.get("source_playlist_id") or "").strip()
        # Starlette 0.38+: TemplateResponse(request, name, context) — not (name, context).
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "settings": settings,
                "job": job,
                "playlists": playlists,
                "target_selected_ids": target_selected_ids,
                "source_playlist_id_saved": source_playlist_id_saved,
                "log_lines": list_logger().lines[-80:],
                "default_redirect": os.environ.get("TIDAL_DEFAULT_REDIRECT_URI", "").strip()
                or tidal.DEFAULT_REDIRECT_URI,
                "default_scope": os.environ.get("TIDAL_DEFAULT_SCOPE", "").strip() or tidal.DEFAULT_SCOPE,
                "logged_in": bool(token),
                "err": err,
                "ok": ok,
            },
        )

    @app.post("/settings/save")
    async def save_settings(
        request: Request,
        client_id: str = Form(""),
        client_secret: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
    ) -> RedirectResponse:
        get_tidal().save_settings(client_id, client_secret, redirect_uri, scope)
        list_logger().log("Saved API settings (web).")
        return RedirectResponse("/", status_code=303)

    @app.get("/auth/login")
    async def auth_login(request: Request) -> RedirectResponse:
        t = get_tidal()
        if not t.client_id.strip():
            return RedirectResponse("/?err=" + urllib.parse.quote("Set Client ID and save settings first."), 303)
        auth_url, state, verifier = t.oauth_build_authorize()
        request.session["oauth_state"] = state
        request.session["pkce_verifier"] = verifier
        return RedirectResponse(auth_url)

    @app.get("/auth/callback")
    async def auth_callback(request: Request) -> RedirectResponse:
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        error = request.query_params.get("error")
        t = get_tidal()
        expected = request.session.get("oauth_state")
        verifier = request.session.get("pkce_verifier")
        if verifier is None or expected is None:
            return RedirectResponse("/?err=" + urllib.parse.quote("OAuth session lost; try Login again."), 303)
        try:
            t.oauth_finish_authorize(code, verifier, expected, state, error)
        except Exception as exc:
            request.session.pop("oauth_state", None)
            request.session.pop("pkce_verifier", None)
            return RedirectResponse("/?err=" + urllib.parse.quote(str(exc)), 303)
        request.session.pop("oauth_state", None)
        request.session.pop("pkce_verifier", None)
        return RedirectResponse("/?ok=logged_in", 303)

    @app.get("/auth/logout")
    async def auth_logout() -> RedirectResponse:
        """Clear stored tokens so the next login requests scopes from the Scope field (needed after adding collection.read)."""
        db().set_config("oauth_token", {})
        global _tidal
        _tidal = None
        list_logger().log("Logged out (OAuth token cleared). Log in again to pick up scope changes.")
        return RedirectResponse(
            "/?ok=" + urllib.parse.quote("Logged out. Log in again so TIDAL can grant collection.read."),
            303,
        )

    @app.post("/job/save")
    async def job_save(request: Request) -> RedirectResponse:
        form = await request.form()
        data = dict(form)
        source_kind = str(data.get("source_kind") or "playlist")
        if source_kind == "collection":
            source_id = ""
        else:
            raw_src = str(data.get("source_playlist_id") or "").strip()
            if not raw_src:
                raw_src = str(data.get("source_playlist_text") or "").strip()
            source_id = tidal.extract_playlist_id(raw_src) or raw_src
            if not source_id:
                return RedirectResponse(
                    "/?err=" + urllib.parse.quote("Choose a source playlist from the list or paste URL/UUID."),
                    303,
                )
        targets = [str(x).strip() for x in form.getlist("target_ids") if str(x).strip()]
        if not targets:
            return RedirectResponse("/?err=" + urllib.parse.quote("Select at least one target playlist."), 303)
        excl_on = data.get("exclude_recent_runs_enabled") == "on"
        excl_n = int(data.get("exclude_recent_runs") or 5) if excl_on else 0
        job = {
            "source_kind": source_kind,
            "source_playlist_id": source_id,
            "target_playlist_ids": targets,
            "target_playlist_id": targets[0],
            "track_count": int(data.get("track_count") or 100),
            "interval_hours": int(data.get("interval_hours") or 48),
            "exclude_recent_runs_enabled": excl_on,
            "exclude_recent_runs": int(data.get("exclude_recent_runs") or 5),
            "cooldown_cycles": excl_n,
            "auto_refresh": data.get("auto_refresh") == "on",
            "last_run_utc": db().get_config("rotation_job", {}).get("last_run_utc"),
        }
        db().set_config("rotation_job", job)
        list_logger().log(f"Saved rotation job (web): {len(targets)} target(s).")
        return RedirectResponse("/", status_code=303)

    @app.post("/job/run")
    async def job_run() -> RedirectResponse:
        try:
            ok, msg = _run_job_now()
            job = db().get_config("rotation_job", {})
            job["last_run_utc"] = tidal.utcnow().isoformat()
            db().set_config("rotation_job", job)
            if ok:
                return RedirectResponse("/?ok=" + urllib.parse.quote(msg), 303)
            return RedirectResponse("/?err=" + urllib.parse.quote(msg), 303)
        except Exception as exc:
            return RedirectResponse("/?err=" + urllib.parse.quote(str(exc)), 303)

    @app.get("/playlists/refresh")
    async def playlists_refresh() -> RedirectResponse:
        t = get_tidal()
        if not t.access_token():
            return RedirectResponse("/?err=" + urllib.parse.quote("Not logged in."), 303)
        try:
            _ = t.get_my_playlists()
            list_logger().log("Playlists refreshed (web).")
        except Exception as exc:
            return RedirectResponse("/?err=" + urllib.parse.quote(str(exc)), 303)
        return RedirectResponse("/", status_code=303)

    return app


app = create_app()
