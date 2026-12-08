"""Tests for src/applications/decisions.py: filing sent applications and dismissing the others."""
import uuid

import pytest
from fastapi.testclient import TestClient

import src.api as api
import src.database as db
from src.applications import decisions
from src.feedback.analyzer import analyze
from src.utils.file_manager import pending_dir
from tests.test_api_jobs import KEY, _insert, cfg  # noqa: F401  (cfg is a fixture)

ROLE_DIR = "germany/Acme/ML_Engineer"


@pytest.fixture
def client(cfg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "_cfg", cfg)
    monkeypatch.setenv("CANDIDATE_NAME", "Jane Doe")
    return TestClient(api.app)


@pytest.fixture
def app_id(cfg):  # noqa: F811
    """An application for job j1 that waits for a decision."""
    return waiting_application(cfg, "j1")


def waiting_application(cfg, job_id, **job):  # noqa: F811
    _insert(cfg, job_id, status="delivered", score=7.0, **job)
    app_id = str(uuid.uuid4())
    pending = pending_dir(cfg.paths.working_dir, app_id)
    pending.mkdir(parents=True)
    for name in ("cv.tex", "cv.pdf", "cover_letter.tex", "cover_letter.pdf"):
        (pending / name).write_text(name)
    with db.get_conn(cfg.paths.db_path) as conn:
        db.create_application(conn, {"id": app_id, "job_id": job_id, "cv_path": str(pending / "cv.pdf"),
                                     "cover_letter_path": str(pending / "cover_letter.pdf")})
    return app_id


def _row(cfg, app_id):  # noqa: F811
    with db.get_conn(cfg.paths.db_path) as conn:
        return db.get_application(conn, app_id)


class TestSent:
    def test_status_files_the_documents(self, client, cfg, app_id):  # noqa: F811
        body = client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY).json()
        app = body["application"]
        assert (app["app_status"], app["user_decision"], app["pipeline_status"]) == ("applied", "approved", "approved")
        assert app["folder_path"] == ROLE_DIR and body["filing_error"] is None
        assert (cfg.paths.working_dir / ROLE_DIR / "Jane_Doe_Acme_CV.pdf").is_file()
        assert not pending_dir(cfg.paths.working_dir, app_id).exists()

    def test_other_roles_at_the_company_are_untouched(self, client, cfg, app_id):  # noqa: F811
        earlier = cfg.paths.working_dir / "germany" / "Acme" / "Data_Scientist" / "JD.txt"
        earlier.parent.mkdir(parents=True)
        earlier.write_text("earlier JD")
        for _ in range(2):
            client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY)
        assert earlier.read_text() == "earlier JD"
        assert {p.name for p in earlier.parents[1].iterdir()} == {"Data_Scientist", "ML_Engineer"}

    def test_registering_files_the_documents(self, client, app_id):
        body = client.post("/applications", json={"job_id": "j1"}, headers=KEY).json()
        assert body["application"]["application_id"] == app_id
        assert body["application"]["folder_path"] == ROLE_DIR

    def test_registering_as_not_sent_keeps_it_waiting(self, client, cfg, app_id):  # noqa: F811
        client.post("/applications", json={"job_id": "j1", "status": None}, headers=KEY)
        assert _row(cfg, app_id)["user_decision"] is None
        assert pending_dir(cfg.paths.working_dir, app_id).exists()

    def test_hand_prepared_folder_is_kept(self, client, app_id):
        folder = "germany/Acme/My_Own_Version"
        app = client.post("/applications", json={"job_id": "j1", "folder_path": folder}, headers=KEY).json()["application"]
        assert (app["application_id"], app["folder_path"], app["user_decision"]) == (app_id, folder, "approved")

    def test_filing_failure_keeps_the_status_and_can_be_retried(self, client, cfg, app_id):  # noqa: F811
        cv = pending_dir(cfg.paths.working_dir, app_id) / "cv.pdf"
        cv.unlink()
        body = client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY).json()
        assert body["application"]["app_status"] == "applied" and body["application"]["user_decision"] is None
        assert "FileNotFoundError" in body["filing_error"]

        cv.write_text("cv")
        body = client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY).json()
        assert not body["changed"] and body["filing_error"] is None
        assert body["application"]["folder_path"] == ROLE_DIR


class TestDismiss:
    @pytest.mark.parametrize("decision,status,skip_reason", [("rejected", "rejected", None), ("gone", "skipped", "expired")])
    def test_deletes_the_documents(self, cfg, app_id, decision, status, skip_reason):  # noqa: F811
        decisions.dismiss(cfg, app_id, decision)
        assert not pending_dir(cfg.paths.working_dir, app_id).exists()
        with db.get_conn(cfg.paths.db_path) as conn:
            job = db.get_job_summary(conn, "j1")
        assert (job["user_decision"], job["status"], job["skip_reason"]) == (decision, status, skip_reason)

    def test_only_once(self, cfg, app_id):  # noqa: F811
        decisions.dismiss(cfg, app_id, "gone")
        with pytest.raises(decisions.DecisionConflict):
            decisions.dismiss(cfg, app_id, "rejected")
        assert _row(cfg, app_id)["user_decision"] == "gone"

    def test_refused_once_sent(self, client, cfg, app_id):  # noqa: F811
        client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY)
        with pytest.raises(decisions.DecisionConflict):
            decisions.dismiss(cfg, app_id, "rejected")
        assert (cfg.paths.working_dir / ROLE_DIR / "Jane_Doe_Acme_CV.pdf").is_file()

    def test_unknown_application(self, cfg):  # noqa: F811
        with pytest.raises(LookupError):
            decisions.dismiss(cfg, "missing", "gone")

    def test_gone_teaches_nothing_and_hides_it_from_similar(self, client, cfg, app_id):  # noqa: F811
        decisions.dismiss(cfg, app_id, "gone")
        assert analyze(cfg.paths.db_path).total_decisions == 0
        assert client.get("/applications/similar", params={"company": "Acme"}, headers=KEY).json()["matches"] == []
