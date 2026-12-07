"""Tests for the application routes (/applications/*) and the /stats split."""
import os
import time

import pytest
from fastapi.testclient import TestClient

import src.api as api
import src.database as db
from tests.test_api_jobs import KEY, _insert, cfg  # noqa: F401  (cfg is a fixture)

HELSING = {"company": "Helsing", "title": "AI Research Engineer (m/f/d)", "country": "de",
           "folder_path": "germany/Helsing/AI_Research_Engineer", "jd_text": "Build ML <b>systems</b>.",
           "source_url": "https://helsing.ai/jobs/1"}


@pytest.fixture
def client(cfg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "_cfg", cfg)
    return TestClient(api.app)


def _register(client, **overrides):
    resp = client.post("/applications", json={**HELSING, **overrides}, headers=KEY)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("method,path", [
    ("post", "/applications"), ("post", "/applications/a1/status"), ("get", "/applications"),
    ("get", "/applications/a1"), ("get", "/applications/unregistered-folders"),
])
def test_routes_require_api_key(client, method, path):
    assert getattr(client, method)(path).status_code == 401


class TestRegister:
    def test_new_manual_application_defaults_to_applied_now(self, client):
        body = _register(client, applied_at="2026-10-01", priority="high")
        app = body["application"]
        assert body["job_created"] and body["application_created"] and body["status_changed"]
        assert (app["source"], app["pipeline_status"], app["country"]) == ("manual", "approved", "DE")
        assert (app["app_status"], app["applied_at"], app["priority"]) == ("applied", "2026-10-01", "high")
        assert "<b>" not in app["description"] and "systems" in app["description"]
        assert [e["status"] for e in app["events"]] == ["applied"]

    def test_existing_job_by_id(self, client, cfg):  # noqa: F811
        _insert(cfg, "j1", title="ML Engineer", company="Acme", status="approved")
        body = _register(client, job_id="j1", company="", title="", country="", folder_path=None, status=None)
        assert body["application"]["job_id"] == "j1"
        assert body["application"]["app_status"] is None and not body["status_changed"]

    def test_later_status_with_applied_date_writes_both_events(self, client):
        app = _register(client, status="interviewing", applied_at="2026-10-01", note="Recruiter call")["application"]
        assert [(e["status"], e["changed_at"]) for e in app["events"]][0] == ("applied", "2026-10-01")
        assert app["events"][1]["status"] == "interviewing" and app["events"][1]["note"] == "Recruiter call"

    def test_same_company_and_title_reuses_the_job(self, client, cfg):  # noqa: F811
        _insert(cfg, "s1", title="AI Research Engineer", company="Helsing", status="skipped")
        assert _register(client)["application"]["job_id"] == "s1"

    @pytest.mark.parametrize("overrides", [
        {"folder_path": "../outside"}, {"folder_path": "/etc/passwd"}, {"folder_path": "germany"},
        {"country": "Germany"}, {"title": ""}, {"status": "ghosted"}, {"priority": "Medim"},
        {"applied_at": "yesterday"},
    ])
    def test_rejects_bad_input(self, client, overrides):
        assert client.post("/applications", json={**HELSING, **overrides}, headers=KEY).status_code == 422

    def test_unknown_job(self, client):
        assert client.post("/applications", json={"job_id": "missing"}, headers=KEY).status_code == 404

    def test_folder_path_is_normalized(self, client):
        app = _register(client, folder_path="germany/Helsing/./AI_Research_Engineer/")["application"]
        assert app["folder_path"] == "germany/Helsing/AI_Research_Engineer"


class TestRepeatApplications:
    @staticmethod
    def _closed(client, status="rejected", **overrides):
        """A LinkedIn-style application (no folder) sent 2026-04-01 and closed 2026-04-10."""
        app = _register(client, folder_path=None, applied_at="2026-04-01", **overrides)["application"]
        client.post(f"/applications/{app['application_id']}/status", headers=KEY,
                    json={"status": status, "changed_at": "2026-04-10"})
        return app

    @pytest.mark.parametrize("status", ["rejected", "withdrawn", "no_response"])
    def test_applying_again_adds_an_application(self, client, status):
        first = self._closed(client, status)
        body = _register(client, folder_path=None, applied_at="2026-06-16")
        second = body["application"]
        assert body["application_created"] and second["job_id"] == first["job_id"]
        assert (second["app_status"], second["applied_at"]) == ("applied", "2026-06-16")
        assert client.get(f"/applications/{first['application_id']}", headers=KEY).json()["app_status"] == status

    @pytest.mark.parametrize("applied_at", ["2026-04-01", "2026-04-10"])
    def test_older_confirmation_changes_nothing(self, client, applied_at):
        first = self._closed(client)
        body = _register(client, folder_path=None, applied_at=applied_at)
        assert body["application"]["application_id"] == first["application_id"]
        assert body["application"]["app_status"] == "rejected" and not body["status_changed"]

    def test_preparing_again_in_a_new_folder_does_not_reuse_the_closed_one(self, client):
        first = self._closed(client)
        prepared = _register(client, status=None)["application"]
        assert prepared["application_id"] != first["application_id"] and prepared["app_status"] is None
        sent = _register(client)["application"]
        assert (sent["application_id"], sent["app_status"]) == (prepared["application_id"], "applied")

    def test_applied_does_not_replace_a_later_status(self, client):
        _register(client, status="interviewing", applied_at="2026-04-01")
        body = _register(client, applied_at="2026-04-20")
        assert body["application"]["app_status"] == "interviewing" and not body["status_changed"]
        assert len(body["application"]["events"]) == 2


class TestStatus:
    def test_change_no_op_and_priority(self, client):
        app_id = _register(client)["application"]["application_id"]
        resp = client.post(f"/applications/{app_id}/status", headers=KEY,
                           json={"status": "rejected", "changed_at": "2026-11-02", "priority": "low"})
        assert resp.status_code == 200 and resp.json()["changed"]
        app = resp.json()["application"]
        assert (app["app_status"], app["status_changed_at"], app["priority"]) == ("rejected", "2026-11-02", "low")
        again = client.post(f"/applications/{app_id}/status", json={"status": "rejected"}, headers=KEY)
        assert again.json()["changed"] is False

    def test_unknown_application(self, client):
        assert client.post("/applications/nope/status", json={"status": "offer"}, headers=KEY).status_code == 404

    def test_get_one(self, client):
        app_id = _register(client)["application"]["application_id"]
        assert client.get(f"/applications/{app_id}", headers=KEY).json()["events"][0]["origin"] == "user"
        assert client.get("/applications/nope", headers=KEY).status_code == 404


class TestListing:
    def test_filters(self, client):
        _register(client, applied_at="2026-10-01")
        _register(client, company="Mistral", title="Applied AI", folder_path="france/Mistral", country="FR",
                  status=None, priority="low")
        listed = client.get("/applications", headers=KEY).json()
        assert [a["company"] for a in listed["applications"]] == ["Helsing"]
        unsent = client.get("/applications", params={"include_unsent": True}, headers=KEY).json()
        assert unsent["count"] == 2
        assert client.get("/applications", params={"priority": "low", "include_unsent": True},
                          headers=KEY).json()["applications"][0]["company"] == "Mistral"
        assert client.get("/applications", params={"since": "soon"}, headers=KEY).status_code == 422

    def test_stats_split_pipeline_and_applications(self, client, cfg):  # noqa: F811
        _insert(cfg, "j1", status="new")
        _register(client)
        stats = client.get("/stats", headers=KEY).json()
        assert stats["jobs"] == {"new": 1}
        assert stats["by_application_status"] == {"applied": 1}


class TestSimilar:
    def test_same_company_ranked_by_role(self, client, cfg):  # noqa: F811
        _register(client)
        _register(client, title="Data Analyst", folder_path="germany/Helsing/Data_Analyst", status=None)
        _register(client, company="Mistral", title="AI Engineer", folder_path="france/Mistral/AI_Engineer")
        _insert(cfg, "r1", title="Sales Lead", company="Helsing", status="rejected")
        with db.get_conn(cfg.paths.db_path) as conn:
            db.create_application(conn, {"id": "rej", "job_id": "r1", "cv_path": None, "cover_letter_path": None})
            db.record_user_decision(conn, "rej", "rejected")
        matches = client.get("/applications/similar", params={"company": "Helsing GmbH", "title": "Data Analyst"},
                             headers=KEY).json()["matches"]
        assert [m["application"]["title"] for m in matches] == ["Data Analyst", "AI Research Engineer (m/f/d)"]
        assert matches[0]["title_similarity"] == 1.0 and matches[0]["company_similarity"] == 0.9

    def test_without_title(self, client):
        _register(client)
        [match] = client.get("/applications/similar", params={"company": "Helsing"}, headers=KEY).json()["matches"]
        assert match["title_similarity"] is None


def test_job_shows_its_most_recent_hand_prepared_application(client):
    newer = _register(client, folder_path="germany/Helsing/B", applied_at="2026-06-16")["application"]
    _register(client, folder_path="germany/Helsing/A", applied_at="2026-04-10")
    job = client.get(f"/jobs/{newer['job_id']}", headers=KEY).json()
    assert job["application_id"] == newer["application_id"]


class TestUnregisteredFolders:
    def _folder(self, cfg, rel, age_days=0):  # noqa: F811
        folder = cfg.paths.working_dir / rel
        folder.mkdir(parents=True)
        cv = folder / "Saad_Driouech_X_CV.pdf"
        cv.write_text("pdf")
        stamp = time.time() - age_days * 86400
        os.utime(cv, (stamp, stamp))

    def test_lists_recent_folders_without_an_application(self, client, cfg):  # noqa: F811
        self._folder(cfg, "germany/Helsing/AI_Research_Engineer")
        self._folder(cfg, "germany/Lio/Forward_Deployed_Engineer")
        self._folder(cfg, "germany/Old_Co", age_days=90)
        self._folder(cfg, ".pending/abc")
        _register(client)
        body = client.get("/applications/unregistered-folders", headers=KEY).json()
        assert [f["path"] for f in body["folders"]] == ["germany/Lio/Forward_Deployed_Engineer"]
        wide = client.get("/applications/unregistered-folders", params={"days": 365}, headers=KEY).json()
        assert {f["path"] for f in wide["folders"]} == {"germany/Lio/Forward_Deployed_Engineer", "germany/Old_Co"}
