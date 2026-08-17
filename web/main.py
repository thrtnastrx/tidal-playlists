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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import tidal_playlist_rotator as tidal
import notifications as notify
from version import __version__ as APP_VERSION

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
STATIC_DIR = BASE_DIR / "static"
FAVICON_PATH = STATIC_DIR / "favicon.svg"

# --- shared state (single uvicorn worker) ---
_db: Optional[tidal.DB] = None
_list_logger: Optional["ListLogger"] = None
_tidal: Optional[tidal.TidalClient] = None
_engine: Optional[tidal.PlaylistEngine] = None
_scheduler_started = False
_job_lock = threading.Lock()


class ListLogger:
    """Duck-compatible with AppLogger; stores lines for the web UI and on disk."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.lines: list[str] = []
        self._load()

    def _load(self) -> None:
        try:
            if self.path.is_file():
                text = self.path.read_text(encoding="utf-8", errors="replace")
                self.lines = [ln for ln in text.splitlines() if ln.strip()][-400:]
        except Exception:
            self.lines = []

    def log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {msg}"
        with self._lock:
            self.lines.append(line)
            if len(self.lines) > 500:
                self.lines = self.lines[-400:]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                if self.path.stat().st_size > 512_000:
                    self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
            except Exception:
                pass


def db() -> tidal.DB:
    global _db
    if _db is None:
        _db = tidal.DB(tidal.DB_PATH)
    return _db


def list_logger() -> ListLogger:
    global _list_logger
    if _list_logger is None:
        _list_logger = ListLogger(tidal.APP_DIR / "web.log")
    return _list_logger


def _last_run_status() -> dict[str, Any]:
    """Latest rotation outcome from SQLite (survives process restarts)."""
    latest = db().conn.execute(
        """
        SELECT status, message, run_time_utc
        FROM run_history
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not latest:
        return {"when": None, "ok": None, "summary": "No rotation runs recorded yet."}
    when = str(latest["run_time_utc"] or "")
    prefix = when[:19]
    batch = db().conn.execute(
        """
        SELECT status, message FROM run_history
        WHERE substr(run_time_utc, 1, 19) = ?
        ORDER BY id DESC
        """,
        (prefix,),
    ).fetchall()
    if not batch:
        batch = [latest]
    fail_msgs = [
        str(r["message"] or r["status"])
        for r in batch
        if str(r["status"]) != "success"
    ]
    ok_n = sum(1 for r in batch if str(r["status"]) == "success")
    fail_n = len(batch) - ok_n
    if fail_n:
        summary = f"Failed {fail_n}/{len(batch)} playlist(s): {fail_msgs[0]}"
        ok = False
    else:
        summary = f"Succeeded for {ok_n} playlist(s)."
        ok = True
    return {"when": when, "ok": ok, "summary": summary}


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


def _job_is_running() -> bool:
    return _job_lock.locked()


def _execute_job_and_notify() -> None:
    try:
        ok, msg = _run_job_now()
        job = db().get_config("rotation_job", {}) or {}
        if not isinstance(job, dict):
            job = {}
        job["last_run_utc"] = tidal.utcnow().isoformat()
        db().set_config("rotation_job", job)
        list_logger().log(msg if ok else f"Run failed: {msg}")
        _send_run_notifications(ok, msg)
    except Exception as exc:
        list_logger().log(f"Run failed: {exc}")
        try:
            _send_run_notifications(False, str(exc))
        except Exception:
            pass


def _try_start_job(reason: str) -> bool:
    """Start a background rotation. Returns False if one is already running."""
    if not _job_lock.acquire(blocking=False):
        return False

    def _worker() -> None:
        try:
            list_logger().log(reason)
            _execute_job_and_notify()
        finally:
            _job_lock.release()

    threading.Thread(target=_worker, daemon=True, name="rotation-run").start()
    return True


def _summaries_with_playlist_names() -> list[notify.PlaylistRunSummary]:
    names: dict[str, str] = {}
    try:
        t = get_tidal()
        if _safe_access_token(t):
            names = {str(p.id): p.name for p in t.get_my_playlists()}
    except Exception as exc:
        list_logger().log(f"Notification: could not load playlist names: {exc}")
    out: list[notify.PlaylistRunSummary] = []
    for s in get_engine().last_run_summaries:
        out.append(
            notify.PlaylistRunSummary(
                playlist_id=s.playlist_id,
                playlist_name=names.get(s.playlist_id, s.playlist_id),
                tracks=list(s.tracks),
                status=s.status,
            )
        )
    return out


def _send_run_notifications(ok: bool, msg: str) -> None:
    settings = notify.merge_notification_settings(db().get_config("notification_settings", {}))
    if not settings.get("enabled"):
        return
    lg = list_logger()
    summaries = _summaries_with_playlist_names()
    errors = notify.send_rotation_notifications(
        settings,
        summaries,
        success=ok,
        summary_line=msg,
        log=lg.log,
    )
    for err in errors:
        lg.log(f"Notification error: {err}")


def _notification_settings_from_form(data: dict[str, Any]) -> dict[str, Any]:
    push_url = str(data.get("push_url") or "").strip()
    push_on = data.get("push_enabled") == "on" or bool(push_url)
    return {
        "enabled": data.get("notify_enabled") == "on",
        "notify_on_success": data.get("notify_on_success") != "off",
        "notify_on_failure": data.get("notify_on_failure") == "on",
        "email_enabled": False,
        "push_enabled": push_on,
        "push_url": push_url,
        "max_tracks_per_playlist": int(data.get("max_tracks_per_playlist") or 50),
    }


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
                if not _try_start_job("Scheduled rotation is due; running job."):
                    list_logger().log("Scheduled rotation skipped; a run is already in progress.")
        except Exception as exc:
            list_logger().log(f"Scheduler error: {exc}")


def create_app() -> FastAPI:
    secret = os.environ.get("WEB_SECRET_KEY", "").strip()
    if len(secret) < 16:
        secret = "dev-insecure-change-WEB_SECRET_KEY-in-production-min-32-chars!!"

    app = FastAPI(title="TIDAL Playlist Rotator (Web)")
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    # Session cookies are a fallback; OAuth PKCE state is also stored in SQLite so
    # login still works when the browser drops the cookie on return from TIDAL.
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        same_site="lax",
        https_only=False,
        max_age=60 * 60 * 12,
    )

    @app.get("/favicon.ico", include_in_schema=False)
    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(FAVICON_PATH, media_type="image/svg+xml")

    @app.on_event("startup")
    def _startup() -> None:
        global _scheduler_started
        if not _scheduler_started:
            _scheduler_started = True
            threading.Thread(target=_scheduler_loop, daemon=True, name="rotation-scheduler").start()
            list_logger().log("Web UI started (scheduler thread active).")

    @app.get("/log")
    async def log_feed() -> JSONResponse:
        last = _last_run_status()
        return JSONResponse(
            {
                "lines": list(list_logger().lines[-80:]),
                "job_running": _job_is_running(),
                "last_run": last,
            }
        )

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
        notification_settings = notify.merge_notification_settings(
            db().get_config("notification_settings", {}) or {}
        )
        # Starlette 0.38+: TemplateResponse(request, name, context) — not (name, context).
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "settings": settings,
                "job": job,
                "notification_settings": notification_settings,
                "playlists": playlists,
                "target_selected_ids": target_selected_ids,
                "source_playlist_id_saved": source_playlist_id_saved,
                "log_lines": list_logger().lines[-80:],
                "default_redirect": os.environ.get("TIDAL_DEFAULT_REDIRECT_URI", "").strip()
                or tidal.DEFAULT_REDIRECT_URI,
                "default_scope": os.environ.get("TIDAL_DEFAULT_SCOPE", "").strip() or tidal.DEFAULT_SCOPE,
                "logged_in": bool(token),
                "job_running": _job_is_running(),
                "app_version": APP_VERSION,
                "last_run": _last_run_status(),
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
        # Cookie session (nice-to-have) + SQLite pending (required for reliable web OAuth).
        request.session["oauth_state"] = state
        request.session["pkce_verifier"] = verifier
        db().set_config(
            "oauth_pending",
            {
                "state": state,
                "code_verifier": verifier,
                "created_at": time.time(),
                "redirect_uri": t.redirect_uri,
            },
        )
        list_logger().log(
            f"OAuth login started; use redirect_uri={t.redirect_uri!r} "
            "(must match developer.tidal.com and the URL you open this site with)."
        )
        return RedirectResponse(auth_url)

    @app.get("/auth/callback")
    async def auth_callback(request: Request) -> RedirectResponse:
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        error = request.query_params.get("error")
        t = get_tidal()

        expected = request.session.get("oauth_state")
        verifier = request.session.get("pkce_verifier")
        pending = db().get_config("oauth_pending", {}) or {}
        if not isinstance(pending, dict):
            pending = {}

        # Prefer cookie session; fall back to SQLite pending keyed by state.
        if (verifier is None or expected is None) and pending:
            age = time.time() - float(pending.get("created_at") or 0)
            if age <= 900 and state and state == pending.get("state"):
                expected = str(pending.get("state") or "")
                verifier = str(pending.get("code_verifier") or "")
                list_logger().log("OAuth: recovered PKCE state from SQLite (browser session cookie missing).")
            elif age > 900:
                list_logger().log("OAuth: pending login expired (>15 min); start Login again.")

        if not verifier or not expected:
            db().set_config("oauth_pending", {})
            return RedirectResponse(
                "/?err="
                + urllib.parse.quote(
                    "OAuth session lost. Open the site at the same host as Redirect URI "
                    "(e.g. http://172.16.22.105:8080), Save settings, then Log in again."
                ),
                303,
            )
        try:
            t.oauth_finish_authorize(code, verifier, expected, state, error)
        except Exception as exc:
            request.session.pop("oauth_state", None)
            request.session.pop("pkce_verifier", None)
            db().set_config("oauth_pending", {})
            return RedirectResponse("/?err=" + urllib.parse.quote(str(exc)), 303)
        request.session.pop("oauth_state", None)
        request.session.pop("pkce_verifier", None)
        db().set_config("oauth_pending", {})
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

    @app.post("/notifications/save")
    async def notifications_save(request: Request) -> RedirectResponse:
        form = await request.form()
        data = dict(form)
        cfg = _notification_settings_from_form(data)
        db().set_config("notification_settings", cfg)
        list_logger().log("Saved notification settings (web).")
        if cfg.get("push_url"):
            list_logger().log(f"ntfy.sh: push URL set to {notify.push_endpoint_label(cfg['push_url'])}")
        return RedirectResponse("/?ok=" + urllib.parse.quote("Notification settings saved."), 303)

    @app.post("/notifications/test-ntfy")
    async def notifications_test_ntfy() -> RedirectResponse:
        stored = db().get_config("notification_settings", {}) or {}
        lg = list_logger()
        lg.log("ntfy.sh: sending test notification…")
        errors = notify.send_ntfy_test(stored, log=lg.log)
        if errors:
            return RedirectResponse("/?err=" + urllib.parse.quote("; ".join(errors)), 303)
        return RedirectResponse("/?ok=" + urllib.parse.quote("ntfy.sh test notification sent."), 303)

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
        if _try_start_job("Manual run started."):
            return RedirectResponse(
                "/?ok="
                + urllib.parse.quote(
                    "Rotation started. My Collection can take several minutes — watch the log below."
                ),
                303,
            )
        return RedirectResponse(
            "/?err=" + urllib.parse.quote("A rotation is already running. Watch the log below."),
            303,
        )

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
