"""Internal auto-upload scheduler.

The service no longer relies only on an external cron hitting ``/upload``:
a daemon thread wakes at a random interval between ``AUTO_UPLOAD_MIN_SEC``
and ``AUTO_UPLOAD_MAX_SEC`` (default 10 min .. 1 hour) and calls this
service's own ``/upload`` endpoint with ``UPLOAD_SECRET``.

Hitting the public route (instead of calling the pipeline directly) keeps a
single code path for auth, distributed locking and per-run logging.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode

from app import activity

log = logging.getLogger("reelbot.scheduler")

_stop = threading.Event()
_thread: threading.Thread | None = None


def next_delay(settings) -> float:
    """Uniform random delay in seconds, clamped to the configured window."""
    lo = max(1, int(getattr(settings, "AUTO_UPLOAD_MIN_SEC", 600)))
    hi = max(lo, int(getattr(settings, "AUTO_UPLOAD_MAX_SEC", 3600)))
    return random.uniform(lo, hi)


def build_upload_url(settings) -> str:
    """Self-HTTP URL for this service's own ``/upload`` endpoint."""
    port = os.environ.get("PORT", "8000")
    host = os.environ.get("AUTO_UPLOAD_HOST", "127.0.0.1")
    params = {"token": getattr(settings, "UPLOAD_SECRET", "")}
    caption = (getattr(settings, "AUTO_UPLOAD_CAPTION", "") or "").strip()
    if caption:
        params["caption"] = caption
    return f"http://{host}:{port}/upload?{urlencode(params)}"


def _redacted(url: str) -> str:
    return url.split("token=")[0] + "token=<redacted>"


def _hit_upload(settings) -> None:
    url = build_upload_url(settings)
    timeout = float(getattr(settings, "AUTO_UPLOAD_TIMEOUT_SEC", 900))
    activity.emit(f"AUTO-UPLOAD hitting {_redacted(url)}")
    req = urllib.request.Request(url, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read(600).decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read(600).decode("utf-8", "replace")
        status = exc.code
    except Exception as exc:  # noqa: BLE001 - scheduler must never die
        activity.emit(f"AUTO-UPLOAD request failed: {type(exc).__name__}")
        log.warning("AUTO-UPLOAD request failed: %r", exc)
        return
    activity.emit(f"AUTO-UPLOAD response {status}: {body[:300]}")
    log.info("AUTO-UPLOAD response status=%s body=%.300s", status, body)


def _loop(settings) -> None:
    lo = max(1, int(getattr(settings, "AUTO_UPLOAD_MIN_SEC", 600)))
    hi = max(lo, int(getattr(settings, "AUTO_UPLOAD_MAX_SEC", 3600)))
    log.info("AUTO-UPLOAD scheduler started min=%ss max=%ss", lo, hi)
    activity.emit(f"AUTO-UPLOAD scheduler started ({lo}-{hi}s window)")
    while not _stop.is_set():
        delay = next_delay(settings)
        activity.emit(f"AUTO-UPLOAD next run in {delay:.0f}s")
        log.info("AUTO-UPLOAD next run in %.0fs", delay)
        if _stop.wait(delay):
            break
        _hit_upload(settings)
    log.info("AUTO-UPLOAD scheduler stopped")


def start(settings) -> threading.Thread | None:
    """Start the daemon scheduler once. Returns None when disabled."""
    global _thread
    if not bool(getattr(settings, "AUTO_UPLOAD_ENABLED", True)):
        log.info("AUTO-UPLOAD disabled (AUTO_UPLOAD_ENABLED=false)")
        return None
    if _thread is not None and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(
        target=_loop, args=(settings,), name="auto-upload", daemon=True)
    _thread.start()
    return _thread


def stop() -> None:
    _stop.set()


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()
