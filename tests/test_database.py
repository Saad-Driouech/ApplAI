"""Tests for src/database.py"""
import hashlib
import tempfile
from pathlib import Path

import pytest

from src.database import (
    _compute_dedup_key,
    create_application,
    expire_stale_jobs,
    get_conn,
    get_jobs_by_status,
    get_recent_skipped,
    init_db,
    job_exists,
    record_failure,
    record_feedback_event,
    rescue_job,
    recover_interrupted_generation,
    start_generation,
    update_score,
    update_status,
    upsert_job,
)


def _db():
    tmp = tempfile.mktemp(suffix=".db")
    conn = init_db(Path(tmp))
    return conn, Path(tmp)


def _sample_job(source="indeed", ext_id="j001"):
    job_id = hashlib.sha256(f"{source}:{ext_id}".encode()).hexdigest()
    return {
        "id": job_id,
        "external_id": ext_id,
        "source": source,
        "title": "ML Engineer",
        "company": "Acme GmbH",
        "city": "Berlin",
        "country": "DE",
        "salary_info": "80k-100k EUR",
        "source_url": "https://indeed.com/viewjob?jk=j001",
        "description": "Build ML pipelines.",
        "posted_at": "2026-03-01",
    }


class TestUpsertJob:
    def test_insert_new_job(self):
        conn, _ = _db()
        job = _sample_job()
        assert upsert_job(conn, job) is True

    def test_dedup_returns_false(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        assert upsert_job(conn, job) is False

    def test_job_exists(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        assert job_exists(conn, "indeed", "j001") is True
        assert job_exists(conn, "indeed", "notexist") is False


class TestScoring:
    def test_update_score(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_score(conn, job["id"], 8.5, "Great fit", "queued")
        rows = get_jobs_by_status(conn, "queued")
        assert len(rows) == 1
        assert rows[0]["score"] == pytest.approx(8.5)

    def test_skip_below_threshold(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_score(conn, job["id"], 3.0, "Poor fit", "skipped")
        assert get_jobs_by_status(conn, "skipped")[0]["score"] == pytest.approx(3.0)
        assert get_jobs_by_status(conn, "queued") == []


class TestApplications:
    def test_create_application(self):
        import uuid
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        app_id = str(uuid.uuid4())
        create_application(conn, {
            "id": app_id,
            "job_id": job["id"],
            "cv_path": "/tmp/cv.pdf",
            "cover_letter_path": "/tmp/cl.docx",
        })
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ?", (app_id,)
        ).fetchone()
        assert row is not None
        assert row["cv_path"] == "/tmp/cv.pdf"


class TestDedupKey:
    def test_basic_normalization(self):
        assert _compute_dedup_key("OpenAI", "Senior ML Engineer") == "openai|senior ml engineer"

    def test_gender_suffix_stripped(self):
        base = _compute_dedup_key("Acme", "ML Engineer")
        assert _compute_dedup_key("Acme", "ML Engineer (m/f/d)") == base
        assert _compute_dedup_key("Acme", "ML Engineer (w/m/d)") == base
        assert _compute_dedup_key("Acme", "ML Engineer (f/m/d)") == base
        assert _compute_dedup_key("Acme", "ML Engineer [all genders]") == base

    def test_case_insensitive(self):
        assert _compute_dedup_key("GOOGLE", "DATA SCIENTIST") == _compute_dedup_key("google", "data scientist")

    def test_punctuation_stripped(self):
        assert _compute_dedup_key("Meta, Inc.", "AI/ML Engineer") == _compute_dedup_key("Meta Inc", "AI ML Engineer")

    def test_different_companies_differ(self):
        assert _compute_dedup_key("OpenAI", "ML Engineer") != _compute_dedup_key("DeepMind", "ML Engineer")


class TestCrossSourceDedup:
    def test_same_job_different_source_is_duplicate(self):
        conn, path = _db()
        job1 = _sample_job(source="remotive", ext_id="r-001")
        job1["title"] = "Senior ML Engineer"
        job1["company"] = "OpenAI"

        job2_id = hashlib.sha256("remoteok:rok-001".encode()).hexdigest()
        job2 = {**job1, "id": job2_id, "external_id": "rok-001", "source": "remoteok",
                "source_url": "https://remoteok.com/job/1"}

        upsert_job(conn, job1)
        result = upsert_job(conn, job2)

        assert result is False
        row = conn.execute("SELECT status, skip_reason FROM jobs WHERE id = ?", (job2_id,)).fetchone()
        assert row["status"] == "skipped"
        assert row["skip_reason"] == "duplicate"

    def test_duplicate_chain_prevented(self):
        """A duplicate of a duplicate should not block a new real job."""
        conn, path = _db()
        # Insert a duplicate record directly
        dup_id = hashlib.sha256("src1:ext1".encode()).hexdigest()
        conn.execute(
            """INSERT INTO jobs (id, external_id, source, title, company, country,
               source_url, scraped_at, status, skip_reason, dedup_key)
               VALUES (?, 'ext1', 'src1', 'ML Eng', 'Acme', 'DE',
               'https://example.com', datetime('now'), 'skipped', 'duplicate', 'acme|ml eng')""",
            (dup_id,),
        )
        conn.commit()

        # A new real job with same key should still insert as 'new' (not blocked by the duplicate)
        new_id = hashlib.sha256("src2:ext2".encode()).hexdigest()
        new_job = {
            "id": new_id, "external_id": "ext2", "source": "src2",
            "title": "ML Eng", "company": "Acme", "country": "DE",
            "source_url": "https://example2.com",
        }
        result = upsert_job(conn, new_job)
        assert result is True
        row = conn.execute("SELECT status FROM jobs WHERE id = ?", (new_id,)).fetchone()
        assert row["status"] == "new"

    def test_truly_different_jobs_not_deduped(self):
        conn, _ = _db()
        job1 = _sample_job(source="remotive", ext_id="r-001")
        job1["title"] = "ML Engineer"
        job1["company"] = "OpenAI"

        job2_id = hashlib.sha256("remoteok:rok-002".encode()).hexdigest()
        job2 = {**job1, "id": job2_id, "external_id": "rok-002", "source": "remoteok",
                "title": "Data Scientist", "company": "DeepMind",
                "source_url": "https://remoteok.com/job/2"}

        upsert_job(conn, job1)
        result = upsert_job(conn, job2)
        assert result is True

    @pytest.mark.parametrize("prefiltered", [False, True])
    def test_copy_outside_the_target_countries_does_not_block(self, prefiltered):
        conn, _ = _db()
        abroad = {**_sample_job(ext_id="nyc"), "city": "New York", "country": "XX"}
        assert upsert_job(conn, abroad) is True
        if prefiltered:
            update_score(conn, abroad["id"], 0.0, "Auto-skipped", "skipped", skip_reason="location")

        assert upsert_job(conn, {**abroad, **_sample_job(ext_id="berlin")}) is True
        # Further copies, at home or abroad, are duplicates again
        assert upsert_job(conn, _sample_job(source="arbeitnow", ext_id="berlin2")) is False
        assert upsert_job(conn, {**abroad, "id": "p", "external_id": "paris"}) is False

    def test_copy_abroad_that_was_queued_still_blocks(self):
        conn, _ = _db()
        abroad = {**_sample_job(ext_id="nyc"), "country": "XX"}
        upsert_job(conn, abroad)
        update_score(conn, abroad["id"], 8.0, "Good", "queued")
        assert upsert_job(conn, _sample_job(ext_id="berlin")) is False


class TestExpireStaleJobs:
    def test_expires_old_new_and_queued_only(self):
        conn, _ = _db()
        jobs = {name: _sample_job(ext_id=name) for name in ("old_new", "old_queued", "old_delivered", "fresh_new")}
        for name, job in jobs.items():
            job["title"] = name  # distinct dedup keys
            upsert_job(conn, job)
        update_status(conn, jobs["old_queued"]["id"], "queued")
        update_status(conn, jobs["old_delivered"]["id"], "delivered")
        for name in ("old_new", "old_queued", "old_delivered"):
            conn.execute("UPDATE jobs SET scraped_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (jobs[name]["id"],))

        assert expire_stale_jobs(conn, max_age_days=30) == 2
        status = {r["title"]: (r["status"], r["skip_reason"]) for r in conn.execute("SELECT * FROM jobs")}
        assert status["old_new"] == ("skipped", "expired")
        assert status["old_queued"] == ("skipped", "expired")
        assert status["old_delivered"] == ("delivered", None)
        assert status["fresh_new"] == ("new", None)


class TestAttempts:
    def _job(self, conn, status="queued"):
        job = _sample_job()
        upsert_job(conn, job)
        update_status(conn, job["id"], status)
        return job["id"]

    def _row(self, conn, job_id):
        return conn.execute("SELECT status, attempts, last_error FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def test_failed_after_max_attempts(self):
        conn, _ = _db()
        job_id = self._job(conn)
        assert record_failure(conn, job_id, "queued", "boom 1") is False
        assert record_failure(conn, job_id, "queued", "boom 2") is False
        assert tuple(self._row(conn, job_id)) == ("queued", 2, "boom 2")
        assert record_failure(conn, job_id, "queued", "boom 3") is True
        assert tuple(self._row(conn, job_id)) == ("failed", 3, "boom 3")

    def test_successful_score_resets_attempts(self):
        conn, _ = _db()
        job_id = self._job(conn, status="new")
        record_failure(conn, job_id, "new", "parse error")
        update_score(conn, job_id, 7.0, "fit", "queued")
        assert tuple(self._row(conn, job_id)) == ("queued", 0, None)

    def test_claim_only_succeeds_once(self):
        conn, _ = _db()
        job_id = self._job(conn)
        assert start_generation(conn, job_id) is True
        assert start_generation(conn, job_id) is False

    def test_recovers_only_stale_generating_jobs(self):
        conn, _ = _db()
        stale = self._job(conn)
        start_generation(conn, stale)
        conn.execute("UPDATE jobs SET attempted_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (stale,))
        fresh = _sample_job(ext_id="fresh")
        fresh["title"] = "Other"
        upsert_job(conn, fresh)
        update_status(conn, fresh["id"], "queued")
        start_generation(conn, fresh["id"])

        assert recover_interrupted_generation(conn, older_than_minutes=30) == 1
        assert tuple(self._row(conn, stale))[:2] == ("queued", 1)
        assert self._row(conn, fresh["id"])["status"] == "generating"


class TestMigrations:
    def test_v4_requeues_jobs_wrongly_scored_zero_by_parse_errors(self):
        conn, path = _db()
        victim, real_low = _sample_job(ext_id="a"), _sample_job(ext_id="b")
        real_low["title"] = "Other role"
        upsert_job(conn, victim)
        upsert_job(conn, real_low)
        update_score(conn, victim["id"], 0.0, "Parse error — see raw_response", "skipped")
        update_score(conn, real_low["id"], 2.0, "Parse error — see raw_response", "skipped")
        # Pretend the DB is still at schema v3
        conn.execute("DELETE FROM schema_meta WHERE version >= 4")
        conn.commit()

        conn = init_db(path)
        rows = {r["id"]: r for r in conn.execute("SELECT id, status, score FROM jobs")}
        assert rows[victim["id"]]["status"] == "new" and rows[victim["id"]]["score"] is None
        # A score the old regex actually recovered is a real (low) score — left alone
        assert rows[real_low["id"]]["status"] == "skipped"


class TestTextMigration:
    def test_v5_decodes_stored_text_and_recomputes_dedup_key(self):
        conn, path = _db()
        job = _sample_job()
        job.update(company="AT&amp;T Labs", title="R&amp;D Engineer",
                   description="Youâ\u0080\u0099ll build models")
        upsert_job(conn, job)
        conn.execute("DELETE FROM schema_meta WHERE version >= 5")
        conn.commit()

        conn = init_db(path)
        row = conn.execute("SELECT company, title, description, dedup_key FROM jobs").fetchone()
        assert row["company"] == "AT&T Labs"
        assert row["title"] == "R&D Engineer"
        assert row["description"] == "You’ll build models"
        assert row["dedup_key"] == _compute_dedup_key("AT&T Labs", "R&D Engineer")


class TestStatusRename:
    def test_v7_renames_submitted_to_delivered(self):
        conn, path = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_status(conn, job["id"], "submitted")
        conn.execute("DELETE FROM schema_meta WHERE version >= 7")
        conn.commit()
        conn = init_db(path)
        assert conn.execute("SELECT status FROM jobs").fetchone()["status"] == "delivered"


class TestArbeitnowCountryMigration:
    def test_v9_retags_foreign_locations(self):
        conn, path = _db()
        for ext, city in (("a", "London"), ("b", "Berlin")):
            job = _sample_job(source="arbeitnow", ext_id=ext)
            job.update(title=f"Role {ext}", city=city)
            upsert_job(conn, job)
        conn.execute("DELETE FROM schema_meta WHERE version >= 9")
        conn.commit()
        conn = init_db(path)
        assert dict(conn.execute("SELECT city, country FROM jobs").fetchall()) == {"London": "XX", "Berlin": "DE"}


class TestRemoteCountryMigration:
    def test_v11_tags_remote_rows(self):
        conn, path = _db()
        for ext, city in (("a", "Remote"), ("b", "Remote · Worldwide"), ("c", "Berlin")):
            job = _sample_job(ext_id=ext)
            job.update(title=f"Role {ext}", city=city)
            upsert_job(conn, job)
        conn.execute("DELETE FROM schema_meta WHERE version >= 11")
        conn.commit()
        conn = init_db(path)
        assert dict(conn.execute("SELECT city, country FROM jobs").fetchall()) == {
            "Remote": "REMOTE", "Remote · Worldwide": "REMOTE", "Berlin": "DE"}


class TestGermanLevel:
    def test_recorded_on_insert(self):
        conn, _ = _db()
        job = _sample_job(ext_id="de")
        job["description"] = "Build LLM agents. Verhandlungssichere Deutschkenntnisse."
        upsert_job(conn, job)
        assert conn.execute("SELECT german_level FROM jobs").fetchone()[0] == "business fluent"

    def test_v15_backfills_existing_jobs(self):
        conn, path = _db()
        for ext, description in (("c1", "Deutsch auf C1-Niveau"), ("plus", "German is a plus"), ("none", "Python")):
            job = _sample_job(ext_id=ext)
            job.update(title=f"Role {ext}", description=description)
            upsert_job(conn, job)
        conn.execute("UPDATE jobs SET german_level = NULL")
        conn.execute("UPDATE jobs SET german_level = 'fluent' WHERE external_id = 'plus'")  # an earlier wrong detection
        conn.execute("DELETE FROM schema_meta WHERE version >= 15")
        conn.commit()
        conn = init_db(path)
        assert dict(conn.execute("SELECT external_id, german_level FROM jobs").fetchall()) == {
            "c1": "C1", "plus": None, "none": None}


class TestWatchlist:
    def test_v12_creates_the_table_on_an_existing_database(self):
        conn, path = _db()
        conn.execute("DROP TABLE watched_companies")
        conn.execute("DELETE FROM schema_meta WHERE version >= 12")
        conn.commit()
        conn = init_db(path)
        assert conn.execute("SELECT COUNT(*) FROM watched_companies").fetchone()[0] == 0

    def test_add_list_deactivate_and_reactivate(self):
        from src.database import add_watched_company, deactivate_watched_company, list_watched_companies

        conn, _ = _db()
        cid, new = add_watched_company(conn, "Helsing", "greenhouse", "helsing", "https://helsing.ai/jobs")
        assert new is True
        add_watched_company(conn, "DeepL", "ashby", "deepl")
        assert [r["name"] for r in list_watched_companies(conn)] == ["DeepL", "Helsing"]

        assert deactivate_watched_company(conn, cid) is True
        assert deactivate_watched_company(conn, cid) is False
        assert [r["name"] for r in list_watched_companies(conn)] == ["DeepL"]
        assert len(list_watched_companies(conn, active_only=False)) == 2

        again, new = add_watched_company(conn, "Helsing AI", "greenhouse", "helsing")
        assert (again, new) == (cid, False)
        row = [r for r in list_watched_companies(conn) if r["id"] == cid][0]
        assert row["name"] == "Helsing AI" and row["careers_url"] == "https://helsing.ai/jobs"

    def test_failed_check_keeps_the_last_counts(self):
        from src.database import add_watched_company, get_watched_company, record_watch_check

        conn, _ = _db()
        cid, _ = add_watched_company(conn, "Helsing", "greenhouse", "helsing")
        record_watch_check(conn, cid, 175, 12)
        record_watch_check(conn, cid, None, None, "HTTPStatusError: 404")
        row = get_watched_company(conn, cid)
        assert (row["last_job_count"], row["last_relevant_count"]) == (175, 12)
        assert row["last_error"] == "HTTPStatusError: 404" and row["last_checked_at"]


class TestFeedback:
    def test_record_and_retrieve_feedback_event(self):
        import uuid
        conn, path = _db()
        job = _sample_job()
        upsert_job(conn, job)
        record_feedback_event(conn, job["id"], "rescue")
        row = conn.execute(
            "SELECT event_type FROM feedback_events WHERE job_id = ?", (job["id"],)
        ).fetchone()
        assert row["event_type"] == "rescue"

    def test_get_recent_skipped(self):
        conn, path = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_score(conn, job["id"], 3.0, "Low fit", "skipped", skip_reason="low_score")
        rows = get_recent_skipped(conn, days=7)
        assert len(rows) == 1
        assert rows[0]["skip_reason"] == "low_score"

    def test_get_recent_skipped_excludes_old(self):
        conn, path = _db()
        job = _sample_job()
        upsert_job(conn, job)
        # Manually set scraped_at to 30 days ago
        conn.execute("UPDATE jobs SET scraped_at = datetime('now', '-30 days') WHERE id = ?", (job["id"],))
        update_score(conn, job["id"], 3.0, "Old", "skipped", skip_reason="low_score")
        rows = get_recent_skipped(conn, days=7)
        assert len(rows) == 0

    def test_skip_reason_persisted(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_score(conn, job["id"], 0.0, "No AI keywords", "skipped", skip_reason="keyword_filter")
        row = conn.execute("SELECT skip_reason FROM jobs WHERE id = ?", (job["id"],)).fetchone()
        assert row["skip_reason"] == "keyword_filter"


class TestRescue:
    def test_digest_excludes_duplicates_and_expired(self):
        conn, _ = _db()
        for reason in ("low_score", "location", "duplicate", "expired"):
            job = _sample_job(ext_id=reason)
            job["title"] = reason
            upsert_job(conn, job)
            update_score(conn, job["id"], 3.0, "x", "skipped", skip_reason=reason)
        assert {r["skip_reason"] for r in get_recent_skipped(conn)} == {"low_score", "location"}

    def test_rescue_is_atomic_and_resets_state(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        update_score(conn, job["id"], 3.0, "x", "skipped", skip_reason="location")
        conn.execute("UPDATE jobs SET attempts = 2 WHERE id = ?", (job["id"],))
        assert rescue_job(conn, job["id"]) is True
        assert rescue_job(conn, job["id"]) is False  # second click: already queued
        row = conn.execute("SELECT status, skip_reason, attempts FROM jobs").fetchone()
        assert tuple(row) == ("queued", None, 0)
