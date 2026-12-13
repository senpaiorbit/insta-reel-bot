"""Repository layer: atomic claims, status transitions, run bookkeeping.

Works against TursoClient (prod) or sqlite3 (tests) through a tiny
protocol: the object must expose ``execute(sql, args)`` and
``query_dicts(sql, args)``. SQL is kept portable (no RETURNING).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

TERMINAL_OK = "COMPLETED"
TERMINAL_FAIL = "FAILED"
ACTIVE_STATES = ("PROCESSING", "DOWNLOADED", "UPLOADED")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_schema(db) -> None:
    schema = SCHEMA_PATH.read_text()
    for stmt in [s.strip() for s in schema.split(";") if s.strip()]:
        db.execute(stmt)
    # Migrate pre-existing DBs that were created before the archive columns.
    # NOTE: idx name must stay globally unique — legacy DBs already have
    # idx_processed_archive on processed_posts, so the reels archive index
    # uses idx_processed_reels_archive (else IF NOT EXISTS is a silent no-op).
    for stmt in (
        "ALTER TABLE processed_reels ADD COLUMN archived INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE processed_reels ADD COLUMN archived_at TEXT",
        "ALTER TABLE processed_reels ADD COLUMN video_hash TEXT",
        "CREATE INDEX IF NOT EXISTS idx_processed_reels_archive"
        " ON processed_reels(status, archived, completed_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_processed_hash"
        " ON processed_reels(video_hash, destination_account)"
        " WHERE video_hash IS NOT NULL AND video_hash != ''",
    ):
        try:
            db.execute(stmt)
        except Exception:
            pass  # column/index already present


def archive_candidates(db, *, destination_account: str = "",
                       older_than_iso: str, only_pk: str = "") -> list[dict]:
    """COMPLETED uploads eligible for archiving that were never archived.

    Rows without a destination_media_id or completed_at are skipped —
    archiving needs the live pk, and age is measured from completed_at.
    only_pk restricts to one destination pk (explicit owner targeting,
    bypasses the age cutoff but keeps every other gate).
    """
    q = ("SELECT source_media_id, source_shortcode, destination_account,"
         " destination_media_id, completed_at FROM processed_reels"
         " WHERE status='COMPLETED' AND COALESCE(archived, 0)=0"
         " AND destination_media_id IS NOT NULL AND destination_media_id != ''"
         " AND completed_at IS NOT NULL AND completed_at != ''")
    args: list = []
    if only_pk:
        # Explicit single-post targeting: the pk itself is globally unique,
        # so the account/age gates add nothing — keep all other gates.
        q += " AND destination_media_id=?"
        args.append(only_pk)
    else:
        q += " AND completed_at < ?"
        args.append(older_than_iso)
        if destination_account:
            q += " AND destination_account=?"
            args.append(destination_account)
    q += " ORDER BY completed_at ASC"
    rows = db.query_dicts(q, tuple(args))
    return [dict(r) for r in rows]


def lookup_by_destination(db, destination_media_id: str) -> dict | None:
    """Read-only lookup of one uploaded post's bookkeeping row (debug)."""
    rows = db.query_dicts(
        "SELECT source_media_id, source_shortcode, destination_account,"
        " destination_media_id, status, completed_at, archived, archived_at"
        " FROM processed_reels WHERE destination_media_id=? LIMIT 1",
        (destination_media_id,),
    )
    return dict(rows[0]) if rows else None


def mark_archived(db, source_media_id: str, destination_account: str) -> None:
    now = utcnow()
    db.execute(
        "UPDATE processed_reels SET archived=1, archived_at=?, updated_at=?"
        " WHERE source_media_id=? AND destination_account=?",
        (now, now, source_media_id, destination_account),
    )


# ---------------- processed_reels ----------------

def is_completed(db, source_media_id: str, destination_account: str) -> bool:
    rows = db.query_dicts(
        "SELECT status FROM processed_reels WHERE source_media_id=? AND destination_account=?",
        (source_media_id, destination_account),
    )
    return bool(rows) and rows[0]["status"] == TERMINAL_OK


def try_claim_reel(db, *, source_media_id: str, shortcode: str = "",
                   username: str = "", destination_account: str = "",
                   stale_sec: int = 1800) -> tuple[bool, str]:
    """Atomically claim a reel. Returns (claimed, reason).

    Reasons: claimed | duplicate | in_progress | reclaimed
    """
    rows = db.query_dicts(
        "SELECT status, updated_at FROM processed_reels WHERE source_media_id=? AND destination_account=?",
        (source_media_id, destination_account),
    )
    now = utcnow()
    if not rows:
        db.execute(
            "INSERT INTO processed_reels (source_media_id, source_shortcode, source_username,"
            " destination_account, status, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'PROCESSING', 1, ?, ?)",
            (source_media_id, shortcode, username, destination_account, now, now),
        )
        return True, "claimed"
    status = rows[0]["status"]
    if status == TERMINAL_OK:
        return False, "duplicate"
    if status in ACTIVE_STATES:
        updated = str(rows[0].get("updated_at") or "")
        try:
            ts = datetime.fromisoformat(updated).timestamp()
            age = time.time() - ts
        except Exception:
            age = 0
        if age < stale_sec:
            return False, "in_progress"
        db.execute(
            "UPDATE processed_reels SET status='PROCESSING', attempts=attempts+1,"
            " last_error='stale lock reclaimed', updated_at=? WHERE source_media_id=?"
            " AND destination_account=?",
            (now, source_media_id, destination_account),
        )
        return True, "reclaimed"
    # FAILED -> allow one more attempt
    db.execute(
        "UPDATE processed_reels SET status='PROCESSING', attempts=attempts+1,"
        " source_shortcode=?, source_username=?, updated_at=? WHERE source_media_id=?"
        " AND destination_account=?",
        (shortcode, username, now, source_media_id, destination_account),
    )
    return True, "claimed"


def mark_status(db, source_media_id: str, destination_account: str, status: str,
                destination_media_id: str = "", error: str = "",
                video_hash: str = "") -> None:
    now = utcnow()
    if status == TERMINAL_OK:
        db.execute(
            "UPDATE processed_reels SET status='COMPLETED', destination_media_id=?,"
            " last_error='', updated_at=?, completed_at=?,"
            " video_hash=COALESCE(NULLIF(?, ''), video_hash)"
            " WHERE source_media_id=? AND destination_account=?",
            (destination_media_id, now, now, video_hash, source_media_id,
             destination_account),
        )
    else:
        db.execute(
            "UPDATE processed_reels SET status=?, last_error=?, updated_at=?"
            " WHERE source_media_id=? AND destination_account=?",
            (status, (error or "")[:2000], now, source_media_id, destination_account),
        )


def completed_by_hash(db, video_hash: str, destination_account: str,
                      exclude_source_media_id: str = "") -> str:
    """Return the destination pk of a COMPLETED upload with this content hash."""
    if not video_hash:
        return ""
    q = ("SELECT destination_media_id FROM processed_reels"
         " WHERE video_hash=? AND destination_account=? AND status='COMPLETED'"
         " AND destination_media_id IS NOT NULL AND destination_media_id != ''")
    args: list = [video_hash, destination_account]
    if exclude_source_media_id:
        q += " AND source_media_id != ?"
        args.append(exclude_source_media_id)
    q += " LIMIT 1"
    rows = db.query_dicts(q, tuple(args))
    return str(rows[0]["destination_media_id"]) if rows else ""


def set_video_hash(db, source_media_id: str, destination_account: str,
                   video_hash: str) -> bool:
    """Store the content hash. False means another row already owns it."""
    if not video_hash:
        return True
    try:
        db.execute(
            "UPDATE processed_reels SET video_hash=?, updated_at=?"
            " WHERE source_media_id=? AND destination_account=?",
            (video_hash, utcnow(), source_media_id, destination_account),
        )
        return True
    except Exception:  # unique idx_processed_hash conflict
        return False


# ---------------- bot_runs ----------------

def start_run(db) -> int:
    db.execute("INSERT INTO bot_runs (status) VALUES ('running')")
    rows = db.query_dicts("SELECT id FROM bot_runs ORDER BY id DESC LIMIT 1", ())
    return int(rows[0]["id"])


def finish_run(db, run_id: int, status: str, error: str = "", **counters) -> None:
    sets = ["status=?", "finished_at=?", "error_message=?"]
    args: list = [status, utcnow(), (error or "")[:2000]]
    for key in ("reels_found", "reels_skipped", "reels_attempted",
                "reels_uploaded", "reels_failed"):
        if key in counters:
            sets.append(f"{key}=?")
            args.append(int(counters[key]))
    args.append(run_id)
    db.execute(f"UPDATE bot_runs SET {', '.join(sets)} WHERE id=?", tuple(args))


def last_successful_upload_at(db) -> str | None:
    rows = db.query_dicts(
        "SELECT MAX(completed_at) AS ts FROM processed_reels WHERE status='COMPLETED'", ()
    )
    return rows[0]["ts"] if rows else None


def counts(db) -> dict:
    total = db.query_dicts("SELECT COUNT(*) AS c FROM processed_reels", ())[0]["c"]
    done = db.query_dicts(
        "SELECT COUNT(*) AS c FROM processed_reels WHERE status='COMPLETED'", ())[0]["c"]
    failed_runs = db.query_dicts(
        "SELECT COUNT(*) AS c FROM bot_runs WHERE status='failed'", ())[0]["c"]
    last = db.query_dicts(
        "SELECT * FROM bot_runs ORDER BY id DESC LIMIT 1", ())
    return {
        "processed_total": int(total),
        "processed_completed": int(done),
        "failed_runs": int(failed_runs),
        "last_run": dict(last[0]) if last else None,
        "last_successful_upload_at": last_successful_upload_at(db),
    }


# ---------------- distributed lock + cover counter ----------------

def acquire_lock(db, key: str = "upload_lock", ttl_sec: int = 600) -> bool:
    rows = db.query_dicts("SELECT value, updated_at FROM bot_settings WHERE key=?", (key,))
    now = utcnow()
    if not rows:
        db.execute("INSERT INTO bot_settings (key, value, updated_at) VALUES (?, ?, ?)",
                   (key, "locked", now))
        return True
    try:
        age = time.time() - datetime.fromisoformat(str(rows[0]["updated_at"])).timestamp()
    except Exception:
        age = ttl_sec + 1
    if age < ttl_sec and rows[0]["value"] == "locked":
        return False
    db.execute("UPDATE bot_settings SET value='locked', updated_at=? WHERE key=?", (now, key))
    return True


def release_lock(db, key: str = "upload_lock") -> None:
    db.execute(
        "UPDATE bot_settings SET value='free', updated_at=? WHERE key=?", (utcnow(), key)
    )


def next_cover_index(db, total: int) -> int:
    rows = db.query_dicts("SELECT value FROM bot_settings WHERE key='cover_index'", ())
    idx = int(rows[0]["value"]) if rows and str(rows[0]["value"]).isdigit() else 0
    chosen = idx % max(total, 1)
    db.execute(
        "INSERT INTO bot_settings (key, value, updated_at) VALUES ('cover_index', ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (str(idx + 1), utcnow()),
    )
    return chosen
