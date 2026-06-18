"""Email and HTTP push notifications after playlist rotation runs."""
from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, List, Optional, Sequence

import requests


@dataclass
class PlaylistRunSummary:
    playlist_id: str
    playlist_name: str
    tracks: List[dict] = field(default_factory=list)
    status: str = "success"


def default_notification_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "notify_on_success": True,
        "notify_on_failure": False,
        "email_enabled": False,
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_use_tls": True,
        "smtp_user": "",
        "smtp_password": "",
        "email_from": "",
        "email_to": "",
        "push_enabled": False,
        "push_url": "",
        "push_title": "TIDAL Playlist Rotator",
        "max_tracks_per_playlist": 50,
    }


def format_rotation_report(
    summaries: Sequence[PlaylistRunSummary],
    *,
    success: bool,
    summary_line: str,
    max_tracks_per_playlist: int = 50,
) -> tuple[str, str]:
    """Return (subject, plain-text body)."""
    if success:
        subject = f"TIDAL rotator: updated {len(summaries)} playlist(s)"
    else:
        subject = "TIDAL rotator: rotation failed"

    lines = [summary_line, ""]
    if not summaries:
        lines.append("(No playlist details.)")
    else:
        for item in summaries:
            title = item.playlist_name or item.playlist_id
            lines.append(f"=== {title} ===")
            lines.append(f"ID: {item.playlist_id}")
            lines.append(f"Status: {item.status}")
            lines.append(f"Tracks ({len(item.tracks)}):")
            cap = max(1, int(max_tracks_per_playlist))
            shown = item.tracks[:cap]
            for i, tr in enumerate(shown, 1):
                name = (tr.get("name") or "").strip() or "(unknown)"
                artist = (tr.get("artist") or "").strip()
                tid = tr.get("id", "")
                if artist:
                    lines.append(f"  {i}. {artist} — {name} [{tid}]")
                else:
                    lines.append(f"  {i}. {name} [{tid}]")
            extra = len(item.tracks) - len(shown)
            if extra > 0:
                lines.append(f"  … and {extra} more track(s)")
            lines.append("")

    return subject, "\n".join(lines).strip()


def send_rotation_notifications(
    settings: dict[str, Any],
    summaries: Sequence[PlaylistRunSummary],
    *,
    success: bool,
    summary_line: str,
    log: Optional[Callable[[str], None]] = None,
) -> list[str]:
    """Send configured email and/or push notifications. Returns non-fatal error messages."""
    cfg = {**default_notification_settings(), **(settings or {})}
    if not cfg.get("enabled"):
        return []

    if success and not cfg.get("notify_on_success", True):
        return []
    if not success and not cfg.get("notify_on_failure", False):
        return []

    max_tracks = int(cfg.get("max_tracks_per_playlist") or 50)
    subject, body = format_rotation_report(
        summaries,
        success=success,
        summary_line=summary_line,
        max_tracks_per_playlist=max_tracks,
    )

    errors: list[str] = []
    if cfg.get("email_enabled"):
        try:
            _send_email(cfg, subject, body)
            if log:
                log(f"Notification: email sent to {cfg.get('email_to', '')!r}.")
        except Exception as exc:
            errors.append(f"email: {exc}")
            if log:
                log(f"Notification: email failed — {exc}")

    if cfg.get("push_enabled"):
        try:
            _send_push(cfg, subject, body)
            if log:
                log("Notification: push sent.")
        except Exception as exc:
            errors.append(f"push: {exc}")
            if log:
                log(f"Notification: push failed — {exc}")

    if cfg.get("enabled") and not cfg.get("email_enabled") and not cfg.get("push_enabled"):
        errors.append("notifications enabled but neither email nor push is turned on")
    return errors


def _send_email(cfg: dict[str, Any], subject: str, body: str) -> None:
    host = (cfg.get("smtp_host") or "").strip()
    to_raw = (cfg.get("email_to") or "").strip()
    from_addr = (cfg.get("email_from") or "").strip()
    if not host or not to_raw or not from_addr:
        raise RuntimeError("SMTP host, From, and To are required for email notifications.")

    recipients = [x.strip() for x in to_raw.replace(";", ",").split(",") if x.strip()]
    if not recipients:
        raise RuntimeError("No valid To addresses.")

    port = int(cfg.get("smtp_port") or 587)
    use_tls = bool(cfg.get("smtp_use_tls", True))
    user = (cfg.get("smtp_user") or "").strip()
    password = cfg.get("smtp_password") or ""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    if use_tls and port == 465:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=context, timeout=60) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
        return

    with smtplib.SMTP(host, port, timeout=60) as smtp:
        if use_tls:
            smtp.starttls(context=ssl.create_default_context())
        if user:
            smtp.login(user, password)
        smtp.send_message(msg)


def _send_push(cfg: dict[str, Any], subject: str, body: str) -> None:
    url = (cfg.get("push_url") or "").strip()
    if not url:
        raise RuntimeError("Push URL is required (e.g. https://ntfy.sh/your-topic).")

    title = (cfg.get("push_title") or "TIDAL Playlist Rotator").strip()
    # ntfy.sh and many webhooks accept raw body + Title header; cap size for mobile.
    payload = body if len(body) <= 3800 else body[:3800] + "\n…(truncated)"
    resp = requests.post(
        url,
        data=payload.encode("utf-8"),
        headers={
            "Title": subject or title,
            "Content-Type": "text/plain; charset=utf-8",
        },
        timeout=30,
        proxies={"http": None, "https": None},
    )
    if not resp.ok:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
