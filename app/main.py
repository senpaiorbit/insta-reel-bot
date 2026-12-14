"""FastAPI service: /health, /status, /upload, /live activity, /api/debug."""

from __future__ import annotations

import logging
import secrets
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from app import activity
from app import live_page
from app import scheduler
from app.config import get_settings
from app.database import repository as repo
from app.database.db import TursoClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("reelbot")

settings = get_settings()
try:
    logging.getLogger().setLevel(settings.LOG_LEVEL.upper())
except Exception:
    pass

_db: TursoClient | None = None
_thread_lock = threading.Lock()  # application-level guard (same instance)


def get_db() -> TursoClient:
    global _db
    if _db is None:
        _db = TursoClient(settings.TURSO_DATABASE_URL, settings.TURSO_AUTH_TOKEN,
                          timeout=settings.HTTP_TIMEOUT_SEC)
        repo.init_schema(_db)
    return _db


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        try:
            from app.instagram.downloader import sweep_stale_tmp
            sweep_stale_tmp()  # best-effort, never raises
        except Exception as exc:
            log.warning("STARTUP tmp sweep skipped: %r", exc)
        get_db()  # create tables idempotently on startup
        log.info("STARTUP schema ready")
    except Exception as exc:
        log.error("STARTUP schema init failed (will retry per-request): %r", exc)
    try:
        scheduler.start(settings)
    except Exception as exc:  # noqa: BLE001 - scheduler must never block startup
        log.warning("STARTUP auto-upload scheduler skipped: %r", exc)
    yield
    scheduler.stop()
    try:  # shutdown: close the global TursoClient best-effort
        global _db
        _db_local, _db = _db, None
        if _db_local is not None:
            for _meth in ("close", "shutdown"):
                try:
                    _fn = getattr(_db_local, _meth, None)
                    if callable(_fn):
                        _fn()
                        break
                except Exception:
                    continue
    except Exception:
        pass


app = FastAPI(title="Instagram Reel Bot", lifespan=lifespan)


def _tb() -> list[str]:
    """Traceback footprints (filenames + lines only, no values/secrets)."""
    out = []
    for frame in traceback.extract_tb(sys.exc_info()[2])[-4:]:
        out.append(f"{frame.filename.split('/')[-1]}:{frame.lineno}:{frame.name}")
    return out


def _shape(obj: object, depth: int = 0) -> object:
    """Key-shape of nested data: key names + value type names only."""
    if isinstance(obj, dict):
        if depth > 1:
            return {"keys": sorted(obj.keys())[:20]}
        return {k: _shape(v, depth + 1) for k, v in list(obj.items())[:25]}
    if isinstance(obj, list):
        return {"list_len": len(obj),
                "item": _shape(obj[0], depth + 1) if obj else None}
    return type(obj).__name__


def _authorized(authorization: str | None = None, token: str | None = None) -> bool:
    """Bearer header OR ?token= query param (simple UptimeRobot/browser use)."""
    if authorization and authorization.startswith("Bearer "):
        cand = authorization[len("Bearer "):].strip()
        if cand and secrets.compare_digest(cand, settings.UPLOAD_SECRET):
            return True
    if token and secrets.compare_digest(token, settings.UPLOAD_SECRET):
        return True
    return False


def parse_hide_like(value: str | None, default: bool) -> bool:
    """Parse ?hide_like=. Absent -> default (auto-hide ON)."""
    if value is None or value == "":
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


def parse_logbot(value: str | None) -> bool | None:
    """Parse ?logbot= tri-state. Absent -> None (global TELEGRAM_ENABLED wins).

    1/true/yes/on -> True (force Telegram for this run);
    0/false/no/off -> False (silence this run).
    """
    if value is None or value == "":
        return None
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    return None


@app.get("/")
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ping")
@app.head("/ping")
def ping():
    """Ultra-light keep-alive for UptimeRobot: no DB, no Instagram, instant.

    Ping every 5 min to beat Render Free's ~15 min sleep. Use a SEPARATE
    monitor from /upload so wake-ups never trigger uploads.
    """
    return {"status": "ok"}


@app.get("/live")
def live():
    """Live activity page. Open as /live?token=YOUR_SECRET and watch runs."""
    return HTMLResponse(live_page.LIVE_HTML,
                        headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/activity")
def api_activity(token: str | None = None,
                 authorization: str | None = Header(default=None)):
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        info = repo.counts(get_db())
    except Exception as exc:
        return {"events": activity.recent(), "last_run": None,
                "db_error": str(exc)[:200],
                "service_time": time.strftime("%H:%M:%S")}
    return {"events": activity.recent(), "last_run": info.get("last_run"),
            "processed_completed": info.get("processed_completed"),
            "service_time": time.strftime("%H:%M:%S")}


@app.get("/api/scheduler")
def api_scheduler(token: str | None = None,
                  authorization: str | None = Header(default=None)):
    """Internal auto-upload scheduler status. Token-gated."""
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    return {
        "enabled": bool(settings.AUTO_UPLOAD_ENABLED),
        "running": scheduler.is_running(),
        "min_sec": settings.AUTO_UPLOAD_MIN_SEC,
        "max_sec": settings.AUTO_UPLOAD_MAX_SEC,
    }


@app.api_route("/turso_check", methods=["GET", "POST"])
def turso_check(token: str | None = None,
                authorization: str | None = Header(default=None)):
    """Turso connectivity + table counts + lock states. Token-gated.

    Never exposes secrets. Never raises raw (catch-all -> failed JSON).
    """
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        db = get_db()
        db.execute("SELECT 1")
        tables: dict = {}
        for name in ("processed_reels", "bot_runs", "bot_settings"):
            rows = db.query_dicts(f"SELECT COUNT(*) AS c FROM {name}", ())
            tables[name] = int(rows[0]["c"]) if rows else 0
        locks: dict = {}
        try:
            rows = db.query_dicts(
                "SELECT key, value, updated_at FROM bot_settings"
                " WHERE key IN ('upload_lock','archive_lock')", ())
            for r in rows:
                locks[r["key"]] = {"value": r["value"],
                                     "updated_at": r["updated_at"]}
        except Exception:
            pass
        out: dict = {"status": "ok", "tables": tables, "locks": locks}
        try:
            out["counts"] = repo.counts(db)
        except Exception:
            pass
        return JSONResponse(out, status_code=200)
    except Exception as exc:
        log.error("TURSO_CHECK failed: %r", exc)
        return JSONResponse({"status": "failed",
                             "error": f"{type(exc).__name__}: {str(exc)[:200]}"},
                            status_code=500)


@app.api_route("/reconnect", methods=["GET", "POST"])
def reconnect(token: str | None = None,
              authorization: str | None = Header(default=None)):
    """Force a fresh Instagram login; report login status. Token-gated.

    Reports account, validate_session outcome, and whether a TOTP seed is
    configured (boolean only — never values). Never raises raw.
    """
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        from app.instagram.totp import resolve_totp_seed
        totp_configured = bool(resolve_totp_seed(settings))
    except Exception:
        totp_configured = False
    account = settings.DESTINATION_USERNAME or settings.INSTAGRAM_USERNAME or ""
    try:
        from app.instagram.client import create_client
        adapter = create_client(settings)
        try:
            me = adapter._ig.account.get_current_user()
            account = getattr(me, "username", None) or account or "unknown"
        except Exception:
            pass
        try:
            validator = getattr(getattr(adapter._ig, "auth", adapter._ig),
                                "validate_session", None)
            validate = str(validator()) if callable(validator) else "unavailable"
        except Exception as exc:
            validate = f"failed: {type(exc).__name__}"
        activity.emit(f"RECONNECT ok account={account}")
        return JSONResponse({"status": "ok", "account": account,
                             "validate": validate,
                             "totp_configured": totp_configured},
                            status_code=200)
    except Exception as exc:
        log.error("RECONNECT failed: %r", exc)
        activity.emit(f"RECONNECT failed: {type(exc).__name__}")
        return JSONResponse({"status": "failed", "account": account,
                             "validate": "failed",
                             "totp_configured": totp_configured,
                             "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
                            status_code=500)


@app.get("/api/debug")
def api_debug(token: str | None = None,
              authorization: str | None = Header(default=None),
              media_pk: str | None = None,
              db_lookup: str | None = None):
    """Token-gated Instagram probe. With media_pk: lean existence check only.
    With db_lookup=<destination_media_id>: our own bookkeeping row for that
    uploaded post (status/completed_at/archived) — no Instagram call."""
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    out: dict = {}
    if db_lookup:
        try:
            row = repo.lookup_by_destination(get_db(), db_lookup)
            out["db_row"] = row if row is not None else {"found": False}
        except Exception as exc:
            out["db_row"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        return out
    try:
        from app.instagram.client import create_client
        adapter = create_client(settings)
        out["auth"] = "ok"
        if media_pk:
            try:
                getter = getattr(getattr(adapter._ig, "media", None), "get_info", None)
                info = getter(media_pk) if callable(getter) else None
                code = getattr(info, "code", None) if info is not None else None
                if code is None and isinstance(info, dict):
                    code = info.get("code")
                out["media_verify"] = {
                    "pk": media_pk,
                    "exists": info is not None,
                    "code": code,
                }
            except Exception as exc:
                out["media_verify"] = {
                    "pk": media_pk,
                    "exists": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
            return out
        try:
            me = adapter._ig.account.get_current_user()
            out["account"] = getattr(me, "username", None) or "unknown"
        except Exception as exc:
            out["account"] = f"unreadable: {type(exc).__name__}: {str(exc)[:200]}"
        for name, call in (
            ("reels_feed", lambda: adapter._ig.feed.get_reels_feed(count=12)),
            ("timeline", lambda: adapter._ig.feed.get_timeline(count=5)),
        ):
            try:
                raw = call()
                if isinstance(raw, dict):
                    posts = raw.get("posts", raw.get("items", []))
                    out[name] = {
                        "keys": sorted(raw.keys())[:15],
                        "posts": len(posts),
                        "has_next": raw.get("has_next", raw.get("more_available")),
                    }
                else:
                    out[name] = {"type": type(raw).__name__}
            except Exception as exc:
                out[name] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        gql = getattr(adapter._ig, "graphql", None)
        if gql is None:
            out["graphql_layer"] = "missing"
        else:
            try:
                raw = gql.get_reels_trending_v2(count=12)
                posts = raw.get("posts", []) if isinstance(raw, dict) else []
                out["graphql_reels"] = {"posts": len(posts)}
            except Exception as exc:
                out["graphql_reels"] = {
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                    "tb": _tb()}
        try:
            raw = adapter._ig.feed.get_reels_feed(count=3)
            posts = raw.get("posts", raw.get("items", [])) if isinstance(raw, dict) else []
            if posts:
                out["reel_shape"] = _shape(posts[0])
                code = posts[0].get("shortcode") or posts[0].get("code") or ""
                if code:
                    for pname, pcall in (
                        ("media_by_shortcode",
                         lambda: adapter._ig.media.get_by_shortcode(code)),
                        ("public_by_shortcode",
                         lambda: adapter._ig.public.get_post_by_shortcode(code)),
                    ):
                        try:
                            detail = pcall()
                            det = detail.to_dict() if hasattr(detail, "to_dict") else detail
                            keys = sorted(det.keys())[:30] if isinstance(det, dict) else []
                            has_video = bool(
                                (det.get("video_url") if isinstance(det, dict) else ""))
                            out[pname] = {"keys": keys, "has_video_url": has_video}
                        except Exception as exc:
                            out[pname] = {
                                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            else:
                out["reel_shape"] = {"empty": True}
        except Exception as exc:
            out["reel_shape"] = {
                "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        who = settings.DESTINATION_USERNAME or settings.INSTAGRAM_USERNAME or ""
        if who:
            try:
                user = adapter._ig.users.get_by_username(who)
                out["self_profile"] = {
                    "username": getattr(user, "username", None),
                    "followers": getattr(user, "followers", None),
                }
            except Exception as exc:
                out["self_profile"] = {
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                    "tb": _tb()}
        else:
            out["self_profile"] = {"skipped": "no username configured"}
    except Exception as exc:
        out["auth"] = f"failed: {type(exc).__name__}: {str(exc)[:300]}"
    return out


@app.api_route("/archive", methods=["GET", "POST"])
def archive(token: str | None = None,
            min_age_hr: int | None = None,
            max_views: int | None = None,
            only_pk: str | None = None,
            dry_run: int | None = None,
            logbot: str | None = None,
            authorization: str | None = Header(default=None)):
    """One auto-archive pass. GET works from a browser; hit every 24h.

    Archives COMPLETED uploads older than min_age_hr (default 24) whose
    live view count is below max_views (default 900). Unknown view counts
    are skipped, never archived. only_pk targets one destination media id
    (bypasses the age cutoff, keeps all other gates). dry_run=1 reports
    what would happen without archiving anything.
    """
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    age = min_age_hr if min_age_hr is not None else settings.ARCHIVE_MIN_AGE_HR
    views = max_views if max_views is not None else settings.ARCHIVE_MAX_VIEWS
    if _thread_lock.locked():
        activity.emit("BUSY — overlapping /archive call rejected")
        return JSONResponse({"status": "busy"}, status_code=429)
    db = get_db()
    try:
        if not repo.acquire_lock(db, key="archive_lock",
                                 ttl_sec=settings.UPLOAD_LOCK_TIMEOUT_SEC):
            activity.emit("BUSY — archive lock held, rejecting")
            return JSONResponse({"status": "busy"}, status_code=429)
    except Exception as exc:
        log.error("ARCHIVE lock acquire failed: %r", exc)
        return JSONResponse({"status": "failed", "error": "lock_unavailable"},
                            status_code=503)
    if not _thread_lock.acquire(blocking=False):
        try:
            repo.release_lock(db, key="archive_lock")
        except Exception:
            pass
        return JSONResponse({"status": "busy"}, status_code=429)
    try:
        activity.emit("ARCHIVE request accepted — starting pass")
        from app.archiver import run_archive
        from app.instagram.client import create_client
        from app.notify import notify as _notify_archive
        logbot_override = parse_logbot(logbot)
        try:
            _notify_archive(settings, "▶️ archive pass started", force=logbot_override)
        except Exception:
            pass
        adapter = create_client(settings)
        result = run_archive(settings=settings, db=db, adapter=adapter,
                             min_age_hr=age, max_views=views,
                             dry_run=bool(dry_run), only_pk=only_pk or "")
        try:
            _notify_archive(
                settings,
                f"✅ archive pass done: {result.get('archived', '?')} archived"
                f" / {result.get('checked', '?')} checked",
                force=logbot_override)
        except Exception:
            pass
        return JSONResponse(result, status_code=200)
    except Exception as exc:
        log.error("ARCHIVE pass crashed: %r", exc)
        activity.emit(f"ARCHIVE pass crashed: {type(exc).__name__}")
        try:
            from app.notify import notify as _notify_archive_err
            _notify_archive_err(
                settings,
                f"❌ archive pass crashed: {type(exc).__name__}: {str(exc)[:200]}",
                force=parse_logbot(logbot))
        except Exception:
            pass
        return JSONResponse({"status": "failed",
                             "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
                            status_code=500)
    finally:
        _thread_lock.release()
        try:
            repo.release_lock(db, key="archive_lock")
        except Exception:
            pass


@app.api_route("/upload", methods=["GET", "POST"])
def upload(token: str | None = None,
           hide_like: str | None = None,
           cover_url: str | None = None,
           comment: str | None = None,
           caption: str | None = None,
           logbot: str | None = None,
           authorization: str | None = Header(default=None)):
    """Trigger one upload cycle. GET works from a browser address bar.
    hide_like: 1 (default) hides like/view counts, 0 leaves them visible.
    cover_url: optional per-upload cover image URL; falls back to COVER_URL
    env when absent. URL covers are downloaded once and cached in
    /tmp/covers until the URL changes (overrides COVER_MODE when set).
    comment: optional per-upload comment text; falls back to COMMENT_TEXT
    env (gated by COMMENT_ENABLED) when absent.
    caption: optional per-upload caption/title; overrides the copied source
    caption and the REEL_CAPTION template for this run only.
    logbot: 1 forces a Telegram log for this run, 0 silences it
    (absent = global TELEGRAM_ENABLED wins).
    Example: /upload?token=SECRET&caption=hello&logbot=1."""
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    hide = parse_hide_like(hide_like, settings.HIDE_LIKE_VIEW_COUNTS)
    if _thread_lock.locked():
        activity.emit("BUSY — overlapping /upload call rejected")
        return JSONResponse({"status": "busy"}, status_code=429)
    db = get_db()
    try:
        if not repo.acquire_lock(db, ttl_sec=settings.UPLOAD_LOCK_TIMEOUT_SEC):
            activity.emit("BUSY — distributed lock held, rejecting")
            return JSONResponse({"status": "busy"}, status_code=429)
    except Exception as exc:
        log.error("LOCK acquire failed: %r", exc)
        return JSONResponse({"status": "failed", "error": "lock_unavailable"},
                            status_code=503)
    if not _thread_lock.acquire(blocking=False):
        try:
            repo.release_lock(db)
        except Exception:
            pass
        return JSONResponse({"status": "busy"}, status_code=429)
    try:
        activity.emit(f"UPLOAD request accepted — starting pipeline (hide_like={int(hide)})")
        from app.instagram.client import create_client
        from app.worker import run_once
        adapter = create_client(settings)
        # Per-upload ?cover_url= overrides settings.COVER_URL for this run
        # only (explicit pass-through, no global mutation).
        cover_override = (cover_url.strip()
                          if cover_url and cover_url.strip()
                          else getattr(settings, "COVER_URL", ""))
        # Per-upload ?comment= overrides the comment text for this run
        # only (explicit pass-through, no global mutation).
        comment_override = (comment.strip()
                            if comment and comment.strip()
                            else None)
        # Per-upload ?caption= overrides the copied/template caption for
        # this run only (explicit pass-through, no global mutation).
        caption_override = (caption.strip()
                            if caption and caption.strip()
                            else None)
        result = run_once(settings=settings, db=db, adapter=adapter,
                          hide_counts=hide,
                          cover_url_override=cover_override,
                          notify_override=parse_logbot(logbot),
                          comment_override=comment_override,
                          caption_override=caption_override)
        code = 200 if result.get("status") in ("success", "no_new_reel") else 500
        return JSONResponse(result, status_code=code)
    except Exception as exc:
        log.error("UPLOAD crashed: %r", exc)
        activity.emit(f"UPLOAD crashed: {type(exc).__name__}")
        return JSONResponse({"status": "failed",
                             "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
                            status_code=500)
    finally:
        _thread_lock.release()
        try:
            repo.release_lock(db)
        except Exception:
            pass


def _instagrapi_client():
    import urllib.parse

    from instagrapi import Client
    cl = Client()
    try:
        cl.login_by_sessionid(settings.SESSION_ID)
    except Exception:
        cl.login_by_sessionid(urllib.parse.unquote(settings.SESSION_ID))
    return cl


def _mp4_handlers(data: bytes) -> list[str]:
    out = []
    i = 0
    while True:
        j = data.find(b"hdlr", i)
        if j < 0:
            return out
        out.append(data[j + 12:j + 16].decode(errors="replace"))
        i = j + 4


@app.get("/api/audio_check")
def audio_check(pk: str, token: str | None = None,
                authorization: str | None = Header(default=None)):
    """Admin: report whether one published reel kept its audio."""
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        cl = _instagrapi_client()
        m = cl.media_info(pk)
        cm = getattr(m, "clips_metadata", None)
        music = getattr(cm, "music_info", None) if cm is not None else None

        def _g(obj, name):
            if obj is None:
                return None
            if isinstance(obj, dict):
                return obj.get(name)
            return getattr(obj, name, None)

        import httpx

        from app.instagram.adapter import _best_video_url
        from app.instagram.client import create_client
        web_handlers = None
        try:
            a = create_client(settings)
            web = a._ig.media.get_by_shortcode(m.code)
            wurl = _best_video_url(web)
            if wurl:
                web_handlers = _mp4_handlers(
                    httpx.get(str(wurl), timeout=60).content)
        except Exception as exc:  # noqa: BLE001 - diagnostic only
            web_handlers = [f"error:{type(exc).__name__}"]

        dash = getattr(m, "dash_info", None)
        dash_manifest = getattr(dash, "video_dash_manifest", None) if dash else None
        return {"pk": str(m.pk), "code": m.code,
                "has_audio": bool(m.has_audio),
                "should_mute_audio": _g(music, "should_mute_audio"),
                "should_mute_audio_reason": _g(music, "should_mute_audio_reason"),
                "uses_original_audio": _g(music, "uses_original_audio"),
                "song": _g(music, "song_name"),
                "artist": _g(music, "artist_name"),
                "video_url": str(m.video_url or "")[:120],
                "web_handlers": web_handlers,
                "dash_manifest": (dash_manifest or "")[:700]}
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {str(exc)[:200]}"},
                            status_code=500)


@app.get("/api/admin/reels")
def admin_reels(mode: str = "delete", keep: int = 0, token: str | None = None,
                authorization: str | None = Header(default=None)):
    """Admin: delete or archive the account's own reels.

    mode=delete|archive; keep=N keeps the N newest and processes the rest.
    """
    if not _authorized(authorization, token):
        raise HTTPException(status_code=401, detail="unauthorized")
    if mode not in ("delete", "archive"):
        raise HTTPException(status_code=400, detail="mode must be delete|archive")
    try:
        cl = _instagrapi_client()
        medias = cl.user_medias(cl.user_id, amount=200)
        medias = sorted(medias, key=lambda m: int(m.pk), reverse=True)
        targets = medias[keep:] if keep > 0 else medias
        results = []
        for m in targets:
            try:
                ok = (cl.media_archive(m.pk) if mode == "archive"
                      else cl.media_delete(m.pk))
                results.append({"pk": str(m.pk), "code": m.code, "ok": bool(ok)})
            except Exception as exc:  # noqa: BLE001 - continue with the rest
                results.append({"pk": str(m.pk), "code": m.code,
                                "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
        return {"mode": mode, "keep": keep, "total": len(medias),
                "processed": len(results), "results": results}
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {str(exc)[:200]}"},
                            status_code=500)
