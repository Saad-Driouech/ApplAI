"""Tests for the application status helpers in src/database.py"""
from datetime import datetime, timedelta, timezone

import pytest

from src.database import (
    MANUAL_SOURCE,
    close_unanswered,
    count_by_application_status,
    create_application,
    delete_application,
    get_application,
    init_db,
    list_application_events,
    list_applications,
    register_application,
    registered_folder_paths,
    set_application_status,
    set_priority,
    upsert_job,
)
from tests.test_database import _db, _sample_job


def _manual(conn, **overrides):
    args = dict(company="Helsing", title="AI Research Engineer", country="DE",
                folder_path="germany/Helsing/AI_Research_Engineer")
    args.update(overrides)
    return register_application(conn, **args)


class TestMigration:
    def test_v13_adds_columns_and_history_on_an_existing_database(self):
        conn, path = _db()
        job = _sample_job()
        upsert_job(conn, job)
        create_application(conn, {"id": "a1", "job_id": job["id"], "cv_path": None, "cover_letter_path": None})
        conn.execute("DROP TABLE application_events")
        conn.execute("DROP INDEX idx_apps_app_status")
        conn.execute("DROP INDEX idx_apps_folder")
        for col in ("app_status", "applied_at", "applied_at_estimated", "status_changed_at", "priority", "folder_path"):
            conn.execute(f"ALTER TABLE applications DROP COLUMN {col}")
        conn.execute("DELETE FROM schema_meta WHERE version >= 13")
        conn.commit()

        conn = init_db(path)
        row = conn.execute("SELECT app_status, applied_at_estimated, folder_path FROM applications").fetchone()
        assert tuple(row) == (None, 0, None)
        assert conn.execute("SELECT COUNT(*) FROM application_events").fetchone()[0] == 0


class TestRegister:
    def test_inserts_a_manual_job_and_application(self):
        conn, _ = _db()
        result = _manual(conn, priority="high", description="JD text")
        assert result["job_created"] and result["application_created"]
        job = conn.execute("SELECT source, status, description FROM jobs WHERE id = ?", (result["job_id"],)).fetchone()
        assert tuple(job) == (MANUAL_SOURCE, "approved", "JD text")
        app = get_application(conn, result["application_id"])
        assert app["app_status"] is None and app["priority"] == "high"
        assert app["folder_path"] == "germany/Helsing/AI_Research_Engineer"

    def test_links_to_a_job_with_the_same_company_and_title(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        result = _manual(conn, company="Acme GmbH", title="ML Engineer (m/f/d)", folder_path=None)
        assert result["job_id"] == job["id"] and not result["job_created"]

    def test_reuses_the_pipeline_application_of_a_job(self):
        conn, _ = _db()
        job = _sample_job()
        upsert_job(conn, job)
        create_application(conn, {"id": "gen", "job_id": job["id"], "cv_path": None, "cover_letter_path": None})
        result = register_application(conn, job_id=job["id"], folder_path="germany/Acme_GmbH")
        assert result["application_id"] == "gen" and not result["application_created"]
        assert get_application(conn, "gen")["folder_path"] == "germany/Acme_GmbH"

    def test_is_idempotent_by_folder(self):
        conn, _ = _db()
        first, second = _manual(conn), _manual(conn, priority="low")
        assert second["application_id"] == first["application_id"]
        assert not second["application_created"]
        assert get_application(conn, first["application_id"])["priority"] == "low"
        assert registered_folder_paths(conn) == {"germany/Helsing/AI_Research_Engineer"}

    def test_another_folder_of_the_same_role_gets_its_own_application(self):
        conn, _ = _db()
        first = _manual(conn)
        second = _manual(conn, folder_path="germany/Helsing/AI_Research_Engineer_2")
        assert second["job_id"] == first["job_id"]
        assert second["application_id"] != first["application_id"]

    def test_scraped_copy_is_then_skipped_as_duplicate(self):
        conn, _ = _db()
        _manual(conn)
        scraped = _sample_job(source="ats", ext_id="h1")
        scraped.update(company="Helsing", title="AI Research Engineer (m/w/d)")
        assert upsert_job(conn, scraped) is False
        row = conn.execute("SELECT status, skip_reason FROM jobs WHERE source = 'ats'").fetchone()
        assert tuple(row) == ("skipped", "duplicate")

    @pytest.mark.parametrize("kwargs, error", [
        ({"job_id": "missing"}, LookupError),
        ({"company": "X", "title": "Y"}, ValueError),
        ({"company": "X", "title": "Y", "country": "DE", "priority": "urgent"}, ValueError),
    ])
    def test_rejects_bad_input(self, kwargs, error):
        conn, _ = _db()
        with pytest.raises(error):
            register_application(conn, **kwargs)


class TestStatus:
    def test_history_and_applied_date(self):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        assert set_application_status(conn, app_id, "applied", changed_at="2026-10-01", estimated=True)
        assert set_application_status(conn, app_id, "interviewing", changed_at="2026-10-10", note="Call with CTO")
        app = get_application(conn, app_id)
        assert (app["app_status"], app["applied_at"], app["applied_at_estimated"]) == ("interviewing", "2026-10-01", 1)
        assert app["status_changed_at"] == "2026-10-10"
        events = [tuple(e)[:4] for e in list_application_events(conn, app_id)]
        assert events == [("applied", "2026-10-01", "user", None), ("interviewing", "2026-10-10", "user", "Call with CTO")]

    def test_same_status_is_a_no_op(self):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        set_application_status(conn, app_id, "applied", changed_at="2026-10-01")
        assert set_application_status(conn, app_id, "applied", changed_at="2026-10-02") is False
        assert len(list_application_events(conn, app_id)) == 1

    def test_unknown_date_keeps_applied_at_empty(self):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        set_application_status(conn, app_id, "rejected", origin="import")
        app = get_application(conn, app_id)
        assert app["applied_at"] is None and app["status_changed_at"] is None
        assert list_application_events(conn, app_id)[0]["origin"] == "import"

    @pytest.mark.parametrize("status, origin", [("ghosted", "user"), ("applied", "gmail")])
    def test_rejects_bad_values(self, status, origin):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        with pytest.raises(ValueError):
            set_application_status(conn, app_id, status, origin=origin)

    def test_unknown_application(self):
        conn, _ = _db()
        with pytest.raises(LookupError):
            set_application_status(conn, "missing", "applied")

    def test_priority(self):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        set_priority(conn, app_id, "medium")
        assert get_application(conn, app_id)["priority"] == "medium"
        with pytest.raises(ValueError):
            set_priority(conn, app_id, "Medim")


class TestCloseUnanswered:
    @staticmethod
    def _days_ago(days):
        return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()

    def _app(self, conn, name, *changes):
        app_id = _manual(conn, company=name, folder_path=f"germany/{name}")["application_id"]
        for status, days in changes:
            set_application_status(conn, app_id, status, changed_at=days and self._days_ago(days))
        return app_id

    def test_marks_only_old_applied_ones(self):
        conn, _ = _db()
        old = self._app(conn, "Old", ("applied", 91))
        kept = {
            self._app(conn, "Recent", ("applied", 89)): "applied",
            self._app(conn, "Undated", ("applied", None)): "applied",
            self._app(conn, "Talking", ("applied", 200), ("interviewing", 150)): "interviewing",
            self._app(conn, "Corrected", ("applied", 200), ("no_response", 110), ("applied", 1)): "applied",
        }
        assert close_unanswered(conn) == 1
        app = get_application(conn, old)
        assert (app["app_status"], app["status_changed_at"]) == ("no_response", self._days_ago(1))
        assert list_application_events(conn, old)[-1]["origin"] == "auto"
        assert {i: get_application(conn, i)["app_status"] for i in kept} == kept
        assert close_unanswered(conn) == 0

    def test_accepts_full_timestamps(self):
        conn, _ = _db()
        app_id = _manual(conn)["application_id"]
        set_application_status(conn, app_id, "applied", changed_at="2026-01-05T10:12:01.455550+00:00")
        assert close_unanswered(conn) == 1
        assert get_application(conn, app_id)["status_changed_at"] == "2026-04-05"


class TestListing:
    def _seed(self, conn):
        ids = {}
        for company, status, date, priority in (
            ("Helsing", "applied", "2026-10-01", "high"),
            ("Mistral", "rejected", "2026-11-01", "low"),
            ("SAP", None, None, None),
        ):
            app_id = _manual(conn, company=company, folder_path=f"germany/{company}", priority=priority)["application_id"]
            if status:
                set_application_status(conn, app_id, status, changed_at=date)
            ids[company] = app_id
        return ids

    def test_filters_and_order(self):
        conn, _ = _db()
        self._seed(conn)
        assert [r["company"] for r in list_applications(conn)] == ["Mistral", "Helsing"]
        assert [r["company"] for r in list_applications(conn, include_unsent=True)] == ["Mistral", "Helsing", "SAP"]
        assert [r["company"] for r in list_applications(conn, app_status="applied")] == ["Helsing"]
        assert [r["company"] for r in list_applications(conn, priority="low")] == ["Mistral"]
        assert [r["company"] for r in list_applications(conn, since="2026-10-15")] == ["Mistral"]
        assert [r["company"] for r in list_applications(conn, company="hel")] == ["Helsing"]
        assert count_by_application_status(conn) == {"applied": 1, "rejected": 1}

    def test_delete_removes_history(self):
        conn, _ = _db()
        ids = self._seed(conn)
        assert delete_application(conn, ids["Helsing"]) is True
        assert delete_application(conn, ids["Helsing"]) is False
        assert conn.execute("SELECT COUNT(*) FROM application_events WHERE application_id = ?",
                            (ids["Helsing"],)).fetchone()[0] == 0
