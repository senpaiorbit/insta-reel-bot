"""One-reel pipeline: discover -> filter -> claim -> download -> cover -> upload -> complete.

Crash-safety order: claim (PROCESSING) -> download -> upload -> obtain
destination pk -> mark COMPLETED. Never COMPLETED before Instagram confirms.
Uncertain upload outcomes are NOT blindly retried.

Resilience: walks ALL eligible candidates in feed order. A pick that proves
undownloadable is marked FAILED (retryable later) and the next candidate is
tried, instead of failing the whole run on the first pick.

Publishing: the source Reel's original caption is copied verbatim (template
fallback when empty); like/view counts are hidden unless disabled.
"""

from __future__ import annotations

import hashlib
import logging
import time

from app import activity
from app.database import repository as repo
from app.instagram import covers as cover_mod
from app.instagram import downloader, uploader
from app.instagram.discovery import filter_candidates
from app.notify import notify as _notify

log = logging.getLogger(__name__)


def _safe_notify(settings, text: str, override: bool | None) -> None:
    """Telegram hook that can never break the pipeline."""
    try:
        _notify(settings, text, force=override)
    except Exception as exc:  # noqa: BLE001 - notify must never raise
        log.warning("NOTIFY suppressed: %r", exc)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

# Max per-run video-URL resolutions (each costs Instagram API calls).
MAX_RESOLVE_ATTEMPTS = 5


def resolve_caption(pick, template: str) -> tuple[str, bool]:
    """Use the source Reel's original caption; fall back to the template.

    Returns (caption, copied_from_source).
    """
    original = (getattr(pick, "caption_text", "") or "").strip()
    if original:
        return original[:2200], True
    rendered = (template or "").replace(
        "{username}", getattr(pick, "username", "") or "instagram").replace(
        "{shortcode}", getattr(pick, "shortcode", "") or "")
    return rendered, False


def resolve_caption_for_run(pick, template: str,
                            override: str | None = None) -> tuple[str, bool]:
    """Explicit ?caption= override wins; else source caption / template."""
    if override and override.strip():
        return override.strip()[:2200], False
    return resolve_caption(pick, template)


def _resolve_comment_text(settings, comment_override: str | None = None) -> str:
    """Own-comment text for this run: explicit ?comment= wins, else env."""
    if comment_override and comment_override.strip():
        return comment_override.strip()
    if getattr(settings, "COMMENT_ENABLED", False):
        return (getattr(settings, "COMMENT_TEXT", "") or "").strip()
    return ""


def run_once(*, settings, db, adapter, hide_counts: bool | None = None,
             cover_url_override: str | None = None,
             notify_override: bool | None = None,
             comment_override: str | None = None,
             caption_override: str | None = None) -> dict:
    t0 = time.time()
    run_id = repo.start_run(db)
    _safe_notify(settings, f"▶️ run #{run_id} started", notify_override)
    counters = dict(reels_found=0, reels_skipped=0, reels_attempted=0,
                    reels_uploaded=0, reels_failed=0)
    hide = settings.HIDE_LIKE_VIEW_COUNTS if hide_counts is None else hide_counts
    try:
        dest = settings.DESTINATION_USERNAME or settings.INSTAGRAM_USERNAME
        if not dest:
            raise RuntimeError("DESTINATION_USERNAME (or INSTAGRAM_USERNAME) is not configured")

        candidates = adapter.get_reels(count=settings.REEL_FETCH_COUNT)
        counters["reels_found"] = len(candidates)
        activity.emit(f"DISCOVERY found={len(candidates)}")

        skip_usernames = set()
        if getattr(settings, "SKIP_SELF", True):
            skip_usernames.add(dest.lower())
        for owner in (getattr(settings, "SKIP_OWNER_USERNAMES", "") or "").split(","):
            owner = owner.strip().lstrip("@")
            if owner:
                skip_usernames.add(owner.lower())
        eligible, stats = filter_candidates(
            candidates,
            already_done=lambda mid: repo.is_completed(db, mid, dest),
            skip_usernames=skip_usernames,
            require_audio=False,  # has_audio is unreliable in feed payloads
        )
        counters["reels_skipped"] = stats["skipped"]
        if not eligible:
            activity.emit(f"NO_NEW_REEL skipped={stats['skipped']}")
            repo.finish_run(db, run_id, "no_new_reel", "", **counters)
            return {"status": "no_new_reel", **counters}

        resolved_tried = 0
        last_error = ""
        for pick in eligible:
            claimed, reason = repo.try_claim_reel(
                db, source_media_id=pick.source_media_id, shortcode=pick.shortcode,
                username=pick.username, destination_account=dest,
                stale_sec=settings.STALE_CLAIM_TIMEOUT_SEC,
            )
            log.info("CLAIM media_id=%s result=%s", pick.source_media_id, reason)
            activity.emit(f"CLAIM media_id={pick.source_media_id} result={reason}")
            if not claimed:
                continue

            counters["reels_attempted"] += 1
            pick = adapter.ensure_video_url(pick)
            if not pick.video_url:
                resolved_tried += 1
                last_error = "source reel is not downloadable (no video_url)"
                log.warning("RESOLVE failed media_id=%s", pick.source_media_id)
                activity.emit(f"RESOLVE failed media_id={pick.source_media_id}")
                repo.mark_status(db, pick.source_media_id, dest, "FAILED",
                                 error=last_error)
                counters["reels_failed"] += 1
                if resolved_tried >= MAX_RESOLVE_ATTEMPTS:
                    break
                continue  # try next eligible candidate
            result = _upload_picked(db=db, adapter=adapter, settings=settings,
                                    dest=dest, pick=pick, counters=counters,
                                    run_id=run_id, t0=t0, hide_counts=hide,
                                    cover_url_override=cover_url_override,
                                    notify_override=notify_override,
                                    comment_override=comment_override,
                                    caption_override=caption_override)
            if isinstance(result, dict) and result.get("status") in ("duplicate", "no_audio"):
                continue  # identical or silent content; try next
            return result

        repo.finish_run(db, run_id, "no_new_reel" if not last_error else "failed",
                        last_error, **counters)
        if last_error:
            _safe_notify(settings,
                         f"❌ run #{run_id} failed: {str(last_error)[:200]}",
                         notify_override)
            return {"status": "failed", "error": last_error}
        return {"status": "no_new_reel", **counters}
    except Exception as exc:  # noqa: BLE001 - feed/auth-level failure
        log.error("PIPELINE run failed: %r", exc)
        try:
            repo.finish_run(db, run_id, "failed", str(exc), **counters)
        except Exception:
            pass
        _safe_notify(settings,
                     f"❌ run #{run_id} failed: {type(exc).__name__}: {str(exc)[:200]}",
                     notify_override)
        return {"status": "failed", "error": str(exc)[:500]}


def _upload_picked(*, db, adapter, settings, dest, pick, counters,
                   run_id: int, t0: float, hide_counts: bool,
                   cover_url_override: str | None = None,
                   notify_override: bool | None = None,
                   comment_override: str | None = None,
                   caption_override: str | None = None) -> dict:
    """Download -> cover -> upload -> COMPLETED for a resolved candidate."""
    video_path = None
    cover_label = ""
    try:
        repo.mark_status(db, pick.source_media_id, dest, "DOWNLOADED")
        try:
            video_path = downloader.download_reel(
                pick.video_url, page_url=pick.page_url,
                timeout=settings.HTTP_TIMEOUT_SEC,
                max_bytes=settings.MAX_VIDEO_BYTES)
            activity.emit("DOWNLOAD yt-dlp ok")
        except Exception as exc:  # noqa: BLE001 - fall back to direct GET
            log.warning("YTDLP failed, falling back to direct: %r", exc)
            activity.emit("DOWNLOAD yt-dlp failed, using direct GET")
            video_path = downloader.download_to_tmp(
                pick.video_url, timeout=settings.HTTP_TIMEOUT_SEC,
                max_bytes=settings.MAX_VIDEO_BYTES)
        activity.emit(f"DOWNLOADED media_id={pick.source_media_id}")
        if not downloader.has_audio_track(video_path):
            repo.mark_status(db, pick.source_media_id, dest, "FAILED",
                             error="source video has no audio track")
            counters["reels_failed"] += 1
            activity.emit(f"SKIP no_audio media_id={pick.source_media_id}")
            log.info("SKIP no_audio media_id=%s", pick.source_media_id)
            return {"status": "no_audio", "source_media_id": pick.source_media_id}

        # Content-hash dedup: the same video can surface under a different
        # media id (reposts); never publish identical bytes twice.
        video_hash = _sha256_file(video_path)
        existing_pk = repo.completed_by_hash(
            db, video_hash, dest, exclude_source_media_id=pick.source_media_id)
        if existing_pk:
            repo.mark_status(db, pick.source_media_id, dest, "COMPLETED",
                             destination_media_id=existing_pk)
            counters["reels_skipped"] += 1
            activity.emit(f"DUPLICATE video already uploaded as {existing_pk}")
            log.info("DUPLICATE media_id=%s hash=%s existing=%s",
                     pick.source_media_id, video_hash[:12], existing_pk)
            return {"status": "duplicate",
                    "source_media_id": pick.source_media_id,
                    "destination_media_id": existing_pk}
        if not repo.set_video_hash(db, pick.source_media_id, dest, video_hash):
            repo.mark_status(db, pick.source_media_id, dest, "COMPLETED")
            counters["reels_skipped"] += 1
            activity.emit("DUPLICATE video hash owned by another run")
            log.info("DUPLICATE media_id=%s hash=%s (hash conflict)",
                     pick.source_media_id, video_hash[:12])
            return {"status": "duplicate",
                    "source_media_id": pick.source_media_id}

        # COVER_URL env (or per-upload ?cover_url= override) wins over
        # COVER_MODE when set; downloaded once and cached until URL changes.
        effective_cover_url = (cover_url_override
                               if cover_url_override is not None
                               else getattr(settings, "COVER_URL", ""))
        cover = cover_mod.select_cover(
            mode=settings.COVER_MODE, cover_dir=settings.COVER_DIR,
            fixed_file=settings.COVER_FILE, db=db,
            cover_url=effective_cover_url or "")
        cover_mod.validate_cover(cover)
        cover_label = str(cover)
        log.info("COVER selected=%s", cover_label)
        activity.emit(f"COVER selected={cover_label}")

        overridden = bool(caption_override and caption_override.strip())
        caption, copied = resolve_caption_for_run(
            pick, settings.REEL_CAPTION, caption_override)
        activity.emit("CAPTION " + ("overridden by ?caption=" if overridden
                                    else ("copied original" if copied
                                          else "template fallback")))
        # SHARE_TO_FEED (default True): reel preview also appears in the
        # profile grid / post count. False = Reels tab only.
        share = getattr(settings, "SHARE_TO_FEED", True)
        if share is None:
            share = True
        dest_pk = uploader.upload_reel(
            adapter, video_path=video_path, cover_path=cover_label,
            caption=caption, duration=pick.duration,
            hide_counts=hide_counts, share_to_feed=bool(share))
        repo.mark_status(db, pick.source_media_id, dest, "COMPLETED",
                         destination_media_id=dest_pk, video_hash=video_hash)
        # Own comment + pin (additive, best-effort): explicit ?comment=
        # wins, else COMMENT_ENABLED + COMMENT_TEXT env. Never fails upload.
        comment_id = ""
        comment_posted = False
        try:
            comment_text = _resolve_comment_text(settings, comment_override)
            if comment_text:
                comment_id = adapter.comment_and_pin(dest_pk, comment_text) or ""
                comment_posted = bool(comment_id)
        except Exception as exc:  # noqa: BLE001 - comment must never raise
            log.warning("COMMENT hook failed dest=%s: %r", dest_pk, exc)
            comment_id = ""
            comment_posted = False
        counters["reels_uploaded"] = 1
        log.info("DATABASE completed media_id=%s dest=%s", pick.source_media_id, dest_pk)
        activity.emit(f"UPLOAD success destination_media_id={dest_pk}")
        activity.emit(f"DATABASE completed media_id={pick.source_media_id}")
        repo.finish_run(db, run_id, "success", "", **counters)
        elapsed = round(time.time() - t0, 1)
        _safe_notify(
            settings,
            f"✅ run #{run_id} uploaded {pick.shortcode or pick.source_media_id}"
            f" → {dest_pk} in {elapsed}s",
            notify_override)
        return {
            "status": "success",
            "source_media_id": pick.source_media_id,
            "source_shortcode": pick.shortcode,
            "destination_media_id": dest_pk,
            "cover": cover_label,
            "caption_copied": copied,
            "caption_override": bool(caption_override and caption_override.strip()),
            "like_hidden": hide_counts,
            "shared_to_feed": bool(share),
            "comment_id": comment_id,
            "comment_posted": comment_posted,
            "elapsed_sec": elapsed,
        }
    except Exception as exc:  # noqa: BLE001 - must record + cleanup
        kind = adapter.classify_error(exc) if hasattr(adapter, "classify_error") else "unknown"
        log.error("PIPELINE failed media_id=%s kind=%s err=%r",
                  pick.source_media_id, kind, exc)
        activity.emit(f"FAILED media_id={pick.source_media_id} kind={kind}")
        repo.mark_status(db, pick.source_media_id, dest, "FAILED", error=f"{kind}: {exc}")
        counters["reels_failed"] = 1
        repo.finish_run(db, run_id, "failed", f"{kind}: {exc}", **counters)
        _safe_notify(
            settings,
            f"❌ run #{run_id} failed"
            f" {pick.shortcode or pick.source_media_id}:"
            f" {kind}: {str(exc)[:200]}",
            notify_override)
        return {"status": "failed", "error": f"{kind}: {exc}",
                "source_media_id": pick.source_media_id}
    finally:
        downloader.cleanup(video_path)
