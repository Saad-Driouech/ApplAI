"""Tests for src/feedback/preferences.py"""
import hashlib
import tempfile
import uuid
from pathlib import Path

import pytest

from src.database import (
    get_conn,
    init_db,
    record_feedback_event,
    update_score,
    upsert_job,
    create_application,
    record_user_decision,
)
from src.feedback.preferences import _tokenize_title, build_preference_context, suggest_keyword_additions


def _db():
    tmp = tempfile.mktemp(suffix=".db")
    init_db(Path(tmp))
    return Path(tmp)


def _make_job(db_path, title, company="Acme", country="DE", source="remotive", ext_id=None):
    ext_id = ext_id or title.replace(" ", "-").lower()
    job_id = hashlib.sha256(f"{source}:{ext_id}".encode()).hexdigest()
    job = {
        "id": job_id,
        "external_id": ext_id,
        "source": source,
        "title": title,
        "company": company,
        "city": "Remote",
        "country": country,
        "source_url": "https://example.com",
    }
    with get_conn(db_path) as conn:
        upsert_job(conn, job)
        update_score(conn, job_id, 7.5, "Good fit", "queued")
    return job_id


def _approve(db_path, job_id):
    app_id = str(uuid.uuid4())
    with get_conn(db_path) as conn:
        create_application(conn, {
            "id": app_id,
            "job_id": job_id,
            "cv_path": "/tmp/cv.pdf",
            "cover_letter_path": "/tmp/cl.pdf",
        })
        record_user_decision(conn, app_id, "approved")


def _reject(db_path, job_id):
    app_id = str(uuid.uuid4())
    with get_conn(db_path) as conn:
        create_application(conn, {
            "id": app_id,
            "job_id": job_id,
            "cv_path": "/tmp/cv.pdf",
            "cover_letter_path": "/tmp/cl.pdf",
        })
        record_user_decision(conn, app_id, "rejected")


class TestTokenizeTitle:
    def test_basic_tokenization(self):
        tokens = _tokenize_title("Senior ML Engineer")
        assert "senior" in tokens
        assert "engineer" in tokens

    def test_stop_words_removed(self):
        tokens = _tokenize_title("ML Engineer at Acme and more")
        assert "and" not in tokens
        assert "at" not in tokens

    def test_short_words_removed(self):
        tokens = _tokenize_title("AI ML DL")
        # Words shorter than 3 chars are excluded
        assert "ai" not in tokens
        assert "ml" not in tokens
        assert "dl" not in tokens

    def test_gender_suffix_words_removed(self):
        tokens = _tokenize_title("ML Engineer (m/f/d)")
        assert "m" not in tokens
        assert "f" not in tokens
        assert "d" not in tokens


class TestBuildPreferenceContext:
    def test_hand_prepared_jobs_are_not_counted(self):
        db_path = _db()
        for i in range(3):
            _approve(db_path, _make_job(db_path, f"ML Engineer {i}", ext_id=f"job-{i}"))
        for i in range(3):
            _approve(db_path, _make_job(db_path, f"Manual Role {i}", source="manual", ext_id=f"m-{i}"))
        assert build_preference_context(db_path) == ""  # 3 pipeline decisions < MIN_DECISIONS

    def test_returns_empty_below_threshold(self):
        db_path = _db()
        # Only 3 decisions — below MIN_DECISIONS=5
        for i in range(3):
            job_id = _make_job(db_path, f"ML Engineer {i}", ext_id=f"job-{i}")
            _approve(db_path, job_id)
        result = build_preference_context(db_path)
        assert result == ""

    def test_returns_context_with_enough_decisions(self):
        db_path = _db()
        # 6 decisions — above threshold
        for i in range(4):
            job_id = _make_job(db_path, f"Senior ML Engineer {i}", ext_id=f"approve-{i}")
            _approve(db_path, job_id)
        for i in range(2):
            job_id = _make_job(db_path, f"Junior Sales Intern {i}", ext_id=f"reject-{i}")
            _reject(db_path, job_id)

        result = build_preference_context(db_path)
        assert result != ""
        assert "User Preferences" in result
        assert "6" in result  # total decisions shown in header

    def test_includes_country_preferences(self):
        db_path = _db()
        for i in range(3):
            job_id = _make_job(db_path, f"ML Engineer {i}", country="DE", ext_id=f"de-{i}")
            _approve(db_path, job_id)
        for i in range(3):
            job_id = _make_job(db_path, f"Sales Rep {i}", country="SA", ext_id=f"sa-{i}")
            _reject(db_path, job_id)

        result = build_preference_context(db_path)
        assert "DE" in result
        assert "SA" in result

    def test_since_ignores_earlier_decisions_and_rescues(self):
        db_path = _db()
        for i in range(6):
            _approve(db_path, _make_job(db_path, f"Technical Lead {i}", ext_id=f"old-{i}"))
        rescued = _make_job(db_path, "Growth Lead", ext_id="rescued")
        with get_conn(db_path) as conn:
            record_feedback_event(conn, rescued, "rescue")

        assert build_preference_context(db_path) != ""
        assert build_preference_context(db_path, since="2999-01-01") == ""

    def test_since_keeps_decisions_on_or_after_the_date(self):
        db_path = _db()
        for i in range(5):
            _approve(db_path, _make_job(db_path, f"ML Engineer {i}", ext_id=f"new-{i}"))
        assert "5 past decisions" in build_preference_context(db_path, since="2000-01-01")


class TestSuggestKeywordAdditions:
    def test_returns_empty_when_no_rescued_jobs(self):
        db_path = _db()
        result = suggest_keyword_additions(db_path)
        assert result == []

    def test_suggests_words_from_rescued_keyword_filtered_jobs(self):
        db_path = _db()
        # Create two keyword-filtered jobs with the same unusual title word, then rescue them
        for i in range(2):
            job_id = _make_job(db_path, f"Quantitative Researcher {i}", ext_id=f"quant-{i}")
            with get_conn(db_path) as conn:
                conn.execute(
                    "UPDATE jobs SET skip_reason='keyword_filter', status='skipped' WHERE id=?",
                    (job_id,),
                )
            with get_conn(db_path) as conn:
                record_feedback_event(conn, job_id, "rescue")

        suggestions = suggest_keyword_additions(db_path)
        assert "quantitative" in suggestions or "researcher" in suggestions


def test_closed_postings_teach_nothing():
    db_path = _db()
    for i in range(5):
        _approve(db_path, _make_job(db_path, f"Robotics Engineer {i}", ext_id=f"r{i}"))
    for i in range(2):
        job_id = _make_job(db_path, f"Compiler Engineer {i}", ext_id=f"c{i}")
        with get_conn(db_path) as conn:
            create_application(conn, {"id": f"gone{i}", "job_id": job_id, "cv_path": None, "cover_letter_path": None})
            record_user_decision(conn, f"gone{i}", "gone")
    context = build_preference_context(db_path)
    assert "learned from 5 past decisions" in context and "Compiler" not in context


class TestRescueDoubleCounting:
    def test_rescued_then_rejected_counts_once_as_rejection(self):
        db_path = _db()
        for i in range(5):
            _approve(db_path, _make_job(db_path, f"Robotics Engineer {i}", ext_id=f"r{i}"))
        job_id = _make_job(db_path, "Sales Engineer", ext_id="s1")
        with get_conn(db_path) as conn:
            record_feedback_event(conn, job_id, "rescue")
        _reject(db_path, job_id)
        context = build_preference_context(db_path)
        assert "learned from 6 past decisions" in context
