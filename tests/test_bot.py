"""Unit tests: DB dedup, covers, API auth, cleanup. Run: pytest -q.

Uses in-memory sqlite (stdlib) via a tiny shim exposing the same
execute()/query_dicts() protocol the repository expects from TursoClient.
"""

import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import repository as repo  # noqa: E402
from app.instagram import covers as cover_mod  # noqa: E402
from app.instagram.adapter import ReelCandidate, normalize_reel  # noqa: E402
from app.instagram.discovery import filter_candidates  # noqa: E402


class SqliteDB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql, args=()):
        cur = self.conn.execute(sql, tuple(args or ()))
        self.conn.commit()
        return {"rows": []}

    def query_dicts(self, sql, args=()):
        cur = self.conn.execute(sql, tuple(args or ()))
        return [dict(r) for r in cur.fetchall()]


@pytest.fixture
def db():
    d = SqliteDB()
    repo.init_schema(d)
    return d


# ---------- database ----------

def test_insert_and_duplicate(db):
    ok, _ = repo.try_claim_reel(db, source_media_id="111", destination_account="dest")
    assert ok
    ok2, reason = repo.try_claim_reel(db, source_media_id="111", destination_account="dest")
    assert not ok2 and reason == "in_progress"
    repo.mark_status(db, "111", "dest", "COMPLETED", destination_media_id="999")
    ok3, reason3 = repo.try_claim_reel(db, source_media_id="111", destination_account="dest")
    assert not ok3 and reason3 == "duplicate"


def test_hash_dedup_by_content(db):
    repo.try_claim_reel(db, source_media_id="a1", destination_account="dest")
    repo.mark_status(db, "a1", "dest", "COMPLETED",
                     destination_media_id="999", video_hash="hash-1")
    assert repo.completed_by_hash(db, "hash-1", "dest") == "999"
    # another source id with identical bytes must resolve to the same upload
    repo.try_claim_reel(db, source_media_id="a2", destination_account="dest")
    assert repo.completed_by_hash(db, "hash-1", "dest",
                                  exclude_source_media_id="a2") == "999"
    # the unique index stops a second row from owning the same hash
    assert repo.set_video_hash(db, "a2", "dest", "hash-1") is False


def test_hash_dedup_ignores_empty(db):
    for mid in ("b1", "b2", "b3"):
        repo.try_claim_reel(db, source_media_id=mid, destination_account="dest")
        assert repo.set_video_hash(db, mid, "dest", "") is True
    assert repo.completed_by_hash(db, "", "dest") == ""


def test_filter_candidates_skips_owner():
    cands = [
        ReelCandidate(source_media_id="1", shortcode="a", username="wishingtonx_",
                      media_type=2, video_url="http://x"),
        ReelCandidate(source_media_id="2", shortcode="b", username="someoneelse",
                      media_type=2, video_url="http://x"),
    ]
    elig, stats = filter_candidates(
        cands, already_done=lambda m: False, skip_usernames={"wishingtonx_"})
    assert [c.source_media_id for c in elig] == ["2"]
    assert stats["reasons"].get("owner_skipped") == 1


def test_filter_candidates_skips_no_audio():
    cands = [
        ReelCandidate(source_media_id="1", shortcode="a", username="x",
                      media_type=2, video_url="http://x", has_audio=False),
        ReelCandidate(source_media_id="2", shortcode="b", username="x",
                      media_type=2, video_url="http://x", has_audio=True),
    ]
    elig, stats = filter_candidates(cands, already_done=lambda m: False)
    assert [c.source_media_id for c in elig] == ["2"]
    assert stats["reasons"].get("no_audio") == 1


def test_ensure_audio_settings_rewrites_upload_settings():
    from app.instagram import uploader

    class FakePost:
        def __init__(self):
            self.calls = []

        def post(self, url, *args, **kwargs):
            self.calls.append((url, kwargs.get("data")))
            return {"ok": True}

    class FakeClient:
        def __init__(self):
            self.private = FakePost()

    cl = FakeClient()
    uploader._ensure_audio_settings(cl)
    payload = ('{"upload_setting_properties":{"video":'
               '{"audio_bit_rate_bps":-1,"audio_codec_type":null}}}')
    cl.private.post("https://i.instagram.com/upload_settings/abc", data=payload)
    rewritten = cl.private.calls[-1][1]
    assert '"audio_bit_rate_bps": 128000' in rewritten
    assert '"audio_codec_type": "aac"' in rewritten


def test_has_audio_track(tmp_path):
    from app.instagram import downloader

    silent = tmp_path / "silent.mp4"
    silent.write_bytes(b"\x00" * 32 + b"hdlr" + b"\x00" * 8 + b"vide" + b"\x00" * 32)
    assert downloader.has_audio_track(str(silent)) is False

    audio = tmp_path / "audio.mp4"
    audio.write_bytes(b"\x00" * 32 + b"hdlr" + b"\x00" * 8 + b"soun" + b"\x00" * 32)
    assert downloader.has_audio_track(str(audio)) is True


def test_cookie_file(monkeypatch):
    import os
    from app.instagram import downloader

    monkeypatch.setenv("SESSION_ID", "sid")
    monkeypatch.setenv("CSRF_TOKEN", "csrf")
    path = downloader._cookie_file()
    assert path and os.path.exists(path)
    with open(path) as fh:
        text = fh.read()
    assert "sessionid\tsid" in text
    assert "csrftoken\tcsrf" in text
    os.unlink(path)


def test_candidate_page_url():
    c = ReelCandidate(source_media_id="1", shortcode="abc")
    assert c.page_url == "https://www.instagram.com/reel/abc/"


def test_different_destination_account(db):
    repo.try_claim_reel(db, source_media_id="111", destination_account="a")
    repo.mark_status(db, "111", "a", "COMPLETED", destination_media_id="1")
    ok, _ = repo.try_claim_reel(db, source_media_id="111", destination_account="b")
    assert ok  # UNIQUE(source_media_id, destination_account)


def test_failed_allows_retry(db):
    repo.try_claim_reel(db, source_media_id="222", destination_account="d")
    repo.mark_status(db, "222", "d", "FAILED", error="boom")
    ok, _ = repo.try_claim_reel(db, source_media_id="222", destination_account="d")
    assert ok


def test_lock_acquire_release(db):
    assert repo.acquire_lock(db, ttl_sec=600)
    assert not repo.acquire_lock(db, ttl_sec=600)
    repo.release_lock(db)
    assert repo.acquire_lock(db, ttl_sec=600)


# ---------- covers ----------

def _make_covers(tmp, names=("a.png", "b.jpg", "c.webp", "note.txt")):
    for n in names:
        (Path(tmp) / n).write_bytes(b"x")
    return tmp


def test_covers_random_and_fixed(tmp_path):
    _make_covers(tmp_path)
    pick = cover_mod.select_cover(mode="random", cover_dir=tmp_path)
    assert pick.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    fixed = tmp_path / "a.png"
    pick2 = cover_mod.select_cover(mode="fixed", cover_dir=tmp_path,
                                   fixed_file=str(fixed))
    assert pick2 == fixed


def test_covers_sequential_persists_in_db(db, tmp_path):
    _make_covers(tmp_path)
    a = cover_mod.select_cover(mode="sequential", cover_dir=tmp_path, db=db)
    b = cover_mod.select_cover(mode="sequential", cover_dir=tmp_path, db=db)
    assert a != b  # counter survived (Turso-backed, not a local file)


def test_covers_missing_dir(tmp_path):
    with pytest.raises(FileNotFoundError):
        cover_mod.select_cover(mode="random", cover_dir=tmp_path / "nope")


# ---------- discovery ----------

def _cand(mid, code="ABC", user="u", mtype=2, url="http://v/x.mp4"):
    return ReelCandidate(source_media_id=mid, shortcode=code, username=user,
                         media_type=mtype, video_url=url)


def test_filter_skips_duplicates_but_continues():
    cands = [_cand("A"), _cand("B"), _cand("C")]
    eligible, stats = filter_candidates(
        cands, already_done=lambda m: m in {"A", "B"})
    assert [c.source_media_id for c in eligible] == ["C"]
    assert stats["skipped"] == 2


def test_filter_all_duplicates_returns_none():
    cands = [_cand("A"), _cand("B"), _cand("A"), _cand("B")]
    eligible, _ = filter_candidates(cands, already_done=lambda m: True)
    assert eligible == []


def test_normalize_raw_rest_payload():
    raw = {"pk": "123", "code": "XYZ", "media_type": 2,
           "user": {"username": "someone"},
           "video_versions": [{"url": "http://v/1.mp4"}]}
    cand = normalize_reel(raw)
    assert cand and cand.source_media_id == "123"
    assert cand.video_url == "http://v/1.mp4"


def test_normalize_missing_id_returns_none():
    assert normalize_reel({"code": "XYZ"}) is None


def test_best_video_url_prefers_widest():
    from app.instagram.adapter import _best_video_url

    class FakeVer:
        def __init__(self, w, u):
            self.width = w
            self.url = u

    class FakeMedia:
        video_versions = [FakeVer(640, "http://v/lo.mp4"), FakeVer(1080, "http://v/hi.mp4")]

    assert _best_video_url(FakeMedia()) == "http://v/hi.mp4"
    assert _best_video_url({"video_url": "http://v/direct.mp4"}) == "http://v/direct.mp4"
    assert _best_video_url({}) == ""


# ---------- API ----------

def test_health_and_auth():
    from fastapi.testclient import TestClient

    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    client = TestClient(main.app)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ping").json() == {"status": "ok"}
    r = client.post("/upload")
    assert r.status_code in (401, 403)
    r2 = client.post("/upload", headers={"Authorization": "Bearer wrong"})
    assert r2.status_code in (401, 403)


def test_concurrent_upload_returns_busy(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    assert main._thread_lock.acquire(blocking=False)
    monkeypatch.setattr(repo, "acquire_lock", lambda db, ttl_sec=600: True)
    monkeypatch.setattr(repo, "release_lock", lambda db, key="upload_lock": None)
    monkeypatch.setattr(main, "get_db", lambda: SqliteDB())
    client = TestClient(main.app)
    try:
        r = client.post("/upload", headers={"Authorization": "Bearer test-secret"})
        assert r.json()["status"] == "busy"
    finally:
        main._thread_lock.release()


# ---------- query-token auth + live activity ----------

def test_upload_accepts_token_param(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    assert main._thread_lock.acquire(blocking=False)
    monkeypatch.setattr(repo, "acquire_lock", lambda db, ttl_sec=600: True)
    monkeypatch.setattr(repo, "release_lock", lambda db, key="upload_lock": None)
    monkeypatch.setattr(main, "get_db", lambda: SqliteDB())
    client = TestClient(main.app)
    try:
        r = client.post("/upload?token=test-secret")
        assert r.json()["status"] == "busy"
        assert client.post("/upload?token=wrong").status_code == 401
        g = client.get("/upload?token=test-secret")
        assert g.json()["status"] == "busy"
    finally:
        main._thread_lock.release()


def test_live_and_activity_auth():
    from fastapi.testclient import TestClient

    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    client = TestClient(main.app)
    assert client.get("/live").status_code == 200  # page shell is public
    assert client.get("/api/activity").status_code == 401
    assert client.get("/api/activity?token=wrong").status_code == 401
    assert client.get("/api/debug").status_code == 401
    assert client.get("/api/debug?token=wrong").status_code == 401


def test_authorized_helper():
    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    assert main._authorized("Bearer test-secret", None)
    assert main._authorized(None, "test-secret")
    assert not main._authorized(None, None)
    assert not main._authorized("Bearer wrong", "also-wrong")


def test_parse_hide_like_defaults_on():
    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    assert main.parse_hide_like(None, True) is True
    assert main.parse_hide_like("", True) is True
    assert main.parse_hide_like("1", True) is True
    assert main.parse_hide_like("0", True) is False
    assert main.parse_hide_like("false", False) is False
    assert main.parse_hide_like("0", False) is False


def test_resolve_caption_prefers_original():
    from app.instagram.adapter import ReelCandidate
    from app.worker import resolve_caption
    pick = ReelCandidate(source_media_id="1", shortcode="ABC", username="u",
                         caption_text="  hello #reels  ")
    caption, copied = resolve_caption(pick, "🎬 via @{username}")
    assert caption == "hello #reels" and copied is True
    empty = ReelCandidate(source_media_id="2", shortcode="XYZ", username="sam",
                          caption_text="   ")
    caption2, copied2 = resolve_caption(empty, "🎬 via @{username} {shortcode}")
    assert caption2 == "🎬 via @sam XYZ" and copied2 is False


def test_compat_patch_never_raises_without_library():
    # This test covers the absent-library no-op. When the library is
    # installed (the normal requirements.txt case) the patch is expected to
    # run, so skip rather than assert the no-op path.
    import importlib.util
    if importlib.util.find_spec("instaharvest_v2") is not None:
        pytest.skip("instaharvest-v2 installed; no-op path not applicable")
    from app.instagram import adapter
    assert adapter.patch_missing_library_imports() == 0


# ---------- cleanup ----------

def test_cleanup_removes_tmp_files():
    from app.instagram import downloader
    fh = tempfile.NamedTemporaryFile(prefix="reel_", suffix=".mp4",
                                     dir="/tmp", delete=False)
    fh.write(b"data")
    fh.close()
    assert Path(fh.name).exists()
    downloader.cleanup(fh.name)
    assert not Path(fh.name).exists()
    downloader.cleanup("/tmp/does-not-exist-xyz.mp4")  # must not raise


# ---------- auto-archive ----------

def _seed_completed(db, src, dest_pk, completed_at, archived=0):
    db.execute(
        "INSERT INTO processed_reels (source_media_id, destination_account,"
        " destination_media_id, status, completed_at, archived)"
        " VALUES (?, 'dest', ?, 'COMPLETED', ?, ?)",
        (src, dest_pk, completed_at, archived),
    )


def test_archive_columns_exist_after_init(db):
    cols = {r["name"] for r in db.query_dicts("PRAGMA table_info(processed_reels)", ())}
    assert {"archived", "archived_at"} <= cols


def test_archive_candidates_age_and_flag(db):
    _seed_completed(db, "old", "pk-old", "2020-01-01T00:00:00+00:00")
    _seed_completed(db, "new", "pk-new", "2999-01-01T00:00:00+00:00")
    _seed_completed(db, "done", "pk-done", "2020-01-01T00:00:00+00:00", archived=1)
    cands = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00")
    assert [c["source_media_id"] for c in cands] == ["old"]


def test_archive_candidates_skip_missing_pk_or_date(db):
    db.execute(
        "INSERT INTO processed_reels (source_media_id, destination_account,"
        " status, completed_at) VALUES ('nopk', 'dest', 'COMPLETED',"
        " '2020-01-01T00:00:00+00:00')", ())
    cands = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00")
    assert cands == []


def test_mark_archived_hides_from_candidates(db):
    _seed_completed(db, "s1", "pk-1", "2020-01-01T00:00:00+00:00")
    repo.mark_archived(db, "s1", "dest")
    cands = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00")
    assert cands == []


class _FakeArchiveAdapter:
    def __init__(self, views):
        self._views = views
        self.archived_pks: list = []

    def get_media_views(self, pk):
        return self._views.get(pk)

    def archive_media(self, pk):
        self.archived_pks.append(pk)
        return True


def _archive_settings():
    from types import SimpleNamespace
    return SimpleNamespace(DESTINATION_USERNAME="dest", INSTAGRAM_USERNAME="")


def test_run_archive_below_threshold(db):
    from app.archiver import run_archive
    _seed_completed(db, "s1", "pk-1", "2020-01-01T00:00:00+00:00")
    res = run_archive(settings=_archive_settings(), db=db,
                      adapter=_FakeArchiveAdapter({"pk-1": 100}),
                      min_age_hr=24, max_views=900)
    assert res["status"] == "ok" and res["archived_count"] == 1
    assert res["archived"][0]["destination_media_id"] == "pk-1"


def test_run_archive_skips_popular_and_unknown(db):
    from app.archiver import run_archive
    _seed_completed(db, "s2", "pk-2", "2020-01-01T00:00:00+00:00")
    _seed_completed(db, "s3", "pk-3", "2020-01-01T00:00:00+00:00")
    res = run_archive(settings=_archive_settings(), db=db,
                      adapter=_FakeArchiveAdapter({"pk-2": 5000}),
                      min_age_hr=24, max_views=900)
    assert res["archived_count"] == 0 and len(res["skipped"]) == 2
    reasons = {s["reason"] for s in res["skipped"]}
    assert reasons == {"popular_enough", "views_unknown"}


def test_run_archive_boundary_keeps_at_threshold(db):
    from app.archiver import run_archive
    _seed_completed(db, "s4", "pk-4", "2020-01-01T00:00:00+00:00")
    res = run_archive(settings=_archive_settings(), db=db,
                      adapter=_FakeArchiveAdapter({"pk-4": 900}),
                      min_age_hr=24, max_views=900)
    assert res["archived_count"] == 0  # >= threshold stays public


def test_archive_route_auth():
    from fastapi.testclient import TestClient

    import app.main as main
    main.settings.UPLOAD_SECRET = "test-secret"
    client = TestClient(main.app)
    assert client.get("/archive").status_code == 401
    assert client.get("/archive?token=wrong").status_code == 401


def test_run_archive_only_pk_targets_one(db):
    from app.archiver import run_archive
    _seed_completed(db, "s1", "pk-1", "2020-01-01T00:00:00+00:00")
    _seed_completed(db, "s2", "pk-2", "2020-01-01T00:00:00+00:00")
    adapter = _FakeArchiveAdapter({"pk-1": 10, "pk-2": 10})
    res = run_archive(settings=_archive_settings(), db=db, adapter=adapter,
                      min_age_hr=24, max_views=900, only_pk="pk-1")
    assert res["checked"] == 1 and res["archived_count"] == 1
    assert adapter.archived_pks == ["pk-1"]


def test_run_archive_only_pk_bypasses_age(db):
    from app.archiver import run_archive
    _seed_completed(db, "fresh", "pk-f", "2999-01-01T00:00:00+00:00")
    res = run_archive(settings=_archive_settings(), db=db,
                      adapter=_FakeArchiveAdapter({"pk-f": 5}),
                      min_age_hr=24, max_views=900, only_pk="pk-f")
    assert res["archived_count"] == 1  # age gate bypassed, views gate kept


def test_run_archive_only_pk_unknown(db):
    from app.archiver import run_archive
    res = run_archive(settings=_archive_settings(), db=db,
                      adapter=_FakeArchiveAdapter({}),
                      min_age_hr=24, max_views=900, only_pk="pk-nope")
    # only_pk for a post the bot never tracked is still attempted as an
    # untracked manual post; unknown views means it is skipped, not archived.
    assert res["checked"] == 1 and res["archived_count"] == 0
    assert res["skipped"][0]["reason"] == "views_unknown"


def test_run_archive_dry_run_archives_nothing(db):
    from app.archiver import run_archive
    _seed_completed(db, "s1", "pk-1", "2020-01-01T00:00:00+00:00")
    adapter = _FakeArchiveAdapter({"pk-1": 42})
    res = run_archive(settings=_archive_settings(), db=db, adapter=adapter,
                      min_age_hr=24, max_views=900, dry_run=True)
    assert res["dry_run"] is True and res["archived_count"] == 0
    assert adapter.archived_pks == []  # no archive call made
    assert res["would_archive"][0]["destination_media_id"] == "pk-1"
    still = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00")
    assert len(still) == 1  # row NOT marked archived


def test_lookup_by_destination(db):
    _seed_completed(db, "s1", "pk-1", "2020-01-01T00:00:00+00:00")
    row = repo.lookup_by_destination(db, "pk-1")
    assert row and row["status"] == "COMPLETED" and row["archived"] == 0
    assert repo.lookup_by_destination(db, "pk-nope") is None


def test_only_pk_ignores_account_and_age(db):
    # Row under a different account and brand-new: only_pk still finds it.
    db.execute(
        "INSERT INTO processed_reels (source_media_id, destination_account,"
        " destination_media_id, status, completed_at)"
        " VALUES ('sx', 'other', 'pk-x', 'COMPLETED', '2999-01-01T00:00:00+00:00')",
        ())
    cands = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00",
                                    only_pk="pk-x")
    assert [c["source_media_id"] for c in cands] == ["sx"]
    # ...while the scheduled path still excludes it.
    sched = repo.archive_candidates(db, destination_account="dest",
                                    older_than_iso="2021-01-01T00:00:00+00:00")
    assert all(c["destination_media_id"] != "pk-x" for c in sched)


def test_only_pk_untracked_manual_post_archives(db):
    from app.archiver import run_archive
    adapter = _FakeArchiveAdapter({"pk-manual": 6})
    res = run_archive(settings=_archive_settings(), db=db, adapter=adapter,
                      min_age_hr=24, max_views=900, only_pk="pk-manual")
    assert res["checked"] == 1 and res["archived_count"] == 1
    assert adapter.archived_pks == ["pk-manual"]
    assert res["archived"][0]["untracked"] is True


def test_only_pk_untracked_popular_stays(db):
    from app.archiver import run_archive
    adapter = _FakeArchiveAdapter({"pk-manual": 5000})
    res = run_archive(settings=_archive_settings(), db=db, adapter=adapter,
                      min_age_hr=24, max_views=900, only_pk="pk-manual")
    assert res["archived_count"] == 0 and adapter.archived_pks == []
    assert res["skipped"][0]["reason"] == "popular_enough"


def test_only_pk_untracked_unknown_views_skipped(db):
    from app.archiver import run_archive
    adapter = _FakeArchiveAdapter({})
    res = run_archive(settings=_archive_settings(), db=db, adapter=adapter,
                      min_age_hr=24, max_views=900, only_pk="pk-manual")
    assert res["archived_count"] == 0 and adapter.archived_pks == []
    assert res["skipped"][0]["reason"] == "views_unknown"


def _stub_archive_adapter(results):
    from app.instagram.adapter import build_adapter
    calls = []

    class FakeClient:
        def post(self, endpoint, **kwargs):
            calls.append((endpoint, kwargs))
            return results[min(len(calls) - 1, len(results) - 1)]

    class FakeMedia:
        _client = FakeClient()

    class FakeIG:
        media = FakeMedia()

    return build_adapter(session_factory=lambda: FakeIG()), calls


def test_archive_media_tries_shapes_until_ok():
    adapter, calls = _stub_archive_adapter([
        {"status": "fail", "reason": "session_expired"},
        {"status": "fail", "reason": "session_expired"},
        {"status": "ok"},
    ])
    assert adapter.archive_media("123") is True
    assert len(calls) == 3
    assert calls[0][0] == "/media/123/only_me/"


def test_archive_media_raises_when_all_shapes_fail():
    import pytest as _pt
    adapter, calls = _stub_archive_adapter([{"status": "fail", "reason": "nope"}])
    with _pt.raises(RuntimeError):
        adapter.archive_media("123")
    assert len(calls) == 3


# ---------- internal auto-upload scheduler ----------

def _sched_settings(**kw):
    from types import SimpleNamespace
    base = dict(AUTO_UPLOAD_ENABLED=True, AUTO_UPLOAD_MIN_SEC=600,
                AUTO_UPLOAD_MAX_SEC=3600, AUTO_UPLOAD_CAPTION="",
                UPLOAD_SECRET="s3cret")
    base.update(kw)
    return SimpleNamespace(**base)


def test_scheduler_delay_within_bounds():
    from app import scheduler
    s = _sched_settings()
    for _ in range(300):
        assert 600 <= scheduler.next_delay(s) <= 3600


def test_scheduler_delay_inverted_bounds_use_min():
    from app import scheduler
    s = _sched_settings(AUTO_UPLOAD_MIN_SEC=3600, AUTO_UPLOAD_MAX_SEC=600)
    assert scheduler.next_delay(s) == 3600


def test_scheduler_build_url(monkeypatch):
    from app import scheduler
    monkeypatch.setenv("PORT", "12345")
    url = scheduler.build_upload_url(_sched_settings())
    assert url.startswith("http://127.0.0.1:12345/upload?")
    assert "token=s3cret" in url
    assert "caption=" not in url


def test_scheduler_build_url_includes_caption(monkeypatch):
    from app import scheduler
    monkeypatch.setenv("PORT", "12345")
    url = scheduler.build_upload_url(
        _sched_settings(AUTO_UPLOAD_CAPTION="hello world"))
    assert "caption=hello+world" in url


def test_scheduler_disabled_returns_none():
    from app import scheduler
    assert scheduler.start(_sched_settings(AUTO_UPLOAD_ENABLED=False)) is None


def test_scheduler_hit_upload_posts_to_own_endpoint(monkeypatch):
    from app import scheduler

    seen = {}

    class FakeResp:
        status = 200

        def read(self, n=-1):
            return b'{"status":"success"}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        return FakeResp()

    monkeypatch.setenv("PORT", "12345")
    monkeypatch.setattr(scheduler.urllib.request, "urlopen", fake_urlopen)
    scheduler._hit_upload(_sched_settings())
    assert seen["url"].startswith("http://127.0.0.1:12345/upload?")
    assert "token=s3cret" in seen["url"]
    assert seen["method"] == "POST"


def test_get_reels_timeline_fallback():
    from app.instagram.adapter import build_adapter

    class FakeFeed:
        def __init__(self):
            self.pages = [
                {"posts": [
                    {"pk": "111", "code": "C1", "media_type": 2,
                     "product_type": "clips", "user": {"username": "u"}},
                    {"pk": "222", "code": "C2", "media_type": 1,
                     "product_type": "feed", "user": {"username": "u"}},
                ], "has_next": True, "end_cursor": "c1"},
                {"posts": [
                    {"pk": "333", "code": "C3", "media_type": 2,
                     "product_type": "clips", "user": {"username": "u"}},
                ], "has_next": False, "end_cursor": None},
            ]
            self.calls = 0

        def get_reels_feed(self, count=20, cursor=None):
            return {"posts": [], "has_next": False, "end_cursor": None, "count": 0}

        def get_timeline(self, count=20, cursor=None):
            page = self.pages[min(self.calls, len(self.pages) - 1)]
            self.calls += 1
            return page

    class FakeIG:
        feed = FakeFeed()

    adapter = build_adapter(session_factory=lambda: FakeIG())
    out = adapter.get_reels(count=10)
    assert [c.source_media_id for c in out] == ["111", "333"]


def test_caption_override_wins_over_source():
    from app.worker import resolve_caption_for_run
    pick = ReelCandidate(source_media_id="1", shortcode="ABC", username="u",
                         caption_text="source caption")
    caption, copied = resolve_caption_for_run(pick, "tmpl", "  my title  ")
    assert caption == "my title" and copied is False
    caption2, copied2 = resolve_caption_for_run(pick, "tmpl", "   ")
    assert caption2 == "source caption" and copied2 is True
