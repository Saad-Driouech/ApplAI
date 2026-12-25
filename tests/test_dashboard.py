"""Tests for the dashboard: login cookie, first-page data, dismissing and PDFs."""
import pytest

import src.database as db
from tests.test_api_jobs import KEY, _insert, cfg  # noqa: F401  (cfg is a fixture)
from tests.test_sent_and_dismissed import app_id, client, waiting_application  # noqa: F401  (fixtures)


@pytest.mark.parametrize("method,path", [
    ("get", "/dashboard"), ("post", "/applications/a1/decision"), ("get", "/applications/a1/documents/cv"),
    ("get", "/applications/a1/documents/cv/Jane_Doe_Acme_CV.pdf"),
])
def test_routes_require_login(client, method, path):  # noqa: F811
    assert getattr(client, method)(path).status_code == 401


def test_page_is_public_and_loads_nothing_from_other_sites(client):  # noqa: F811
    page = client.get("/")
    assert page.status_code == 200
    assert "https://" not in page.text and "http://" not in page.text


class TestLogin:
    def test_cookie_replaces_the_key(self, client):  # noqa: F811
        resp = client.post("/login", json={"key": "test-key"})
        cookie = resp.headers["set-cookie"].lower()
        assert resp.status_code == 204 and "httponly" in cookie and "samesite=strict" in cookie
        assert "test-key" not in cookie and "secure" not in cookie
        assert client.get("/dashboard").status_code == 200

    def test_secure_behind_https(self, client):  # noqa: F811
        resp = client.post("/login", json={"key": "test-key"}, headers={"X-Forwarded-Proto": "https"})
        assert "secure" in resp.headers["set-cookie"].lower()

    def test_wrong_key(self, client):  # noqa: F811
        resp = client.post("/login", json={"key": "wrong"})
        assert resp.status_code == 401 and "set-cookie" not in resp.headers

    def test_changing_the_key_ends_the_session(self, client, cfg):  # noqa: F811
        client.post("/login", json={"key": "test-key"})
        cfg.api_key = "new-key"  # pragma: allowlist secret
        assert client.get("/dashboard").status_code == 401

    def test_no_configured_key_fails_closed(self, client, cfg):  # noqa: F811
        cfg.api_key = ""
        assert client.post("/login", json={"key": "x"}).status_code == 503


class TestFirstPage:
    def test_waiting_best_score_first(self, client, cfg, app_id):  # noqa: F811
        best = waiting_application(cfg, "j2", title="AI Engineer", company="Best")
        with db.get_conn(cfg.paths.db_path) as conn:
            db.update_score(conn, "j2", 9.0, "Great fit", "delivered")
        dismissed = waiting_application(cfg, "j3", title="Other", company="Other")
        client.post(f"/applications/{dismissed}/decision", json={"decision": "gone"}, headers=KEY)

        waiting = client.get("/dashboard", headers=KEY).json()["waiting"]
        assert [w["application_id"] for w in waiting] == [best, app_id]
        assert waiting[0]["score_reasoning"] == "Great fit"

    def test_german_level_shown(self, client, cfg, app_id):  # noqa: F811
        waiting_application(cfg, "j2", title="AI Engineer", company="Kertos",
                            description="Build LLM features. Du kommunizierst in fließendem Deutsch (C2).")
        levels = {w["company"]: w["german_level"] for w in client.get("/dashboard", headers=KEY).json()["waiting"]}
        assert levels == {"Kertos": "C2", "Acme": None}

    def test_active_changes_and_counts(self, client, cfg, app_id):  # noqa: F811
        for status in ("applied", "interviewing"):
            client.post(f"/applications/{app_id}/status", json={"status": status}, headers=KEY)
        other = client.post("/applications", json={"company": "Old", "title": "ML", "country": "DE",
                                                   "applied_at": "2026-01-01"}, headers=KEY).json()
        with db.get_conn(cfg.paths.db_path) as conn:
            db.set_application_status(conn, other["application"]["application_id"], "no_response", origin="auto")

        body = client.get("/dashboard", headers=KEY).json()
        assert body["waiting"] == []
        assert [a["application_id"] for a in body["active"]] == [app_id]
        assert [c["status"] for c in body["recent_changes"]] == ["applied", "interviewing", "applied"]
        assert body["counts"] == {"interviewing": 1, "no_response": 1}


class TestDecision:
    def test_dismiss_then_conflict(self, client, app_id):  # noqa: F811
        url = f"/applications/{app_id}/decision"
        assert client.post(url, json={"decision": "rejected"}, headers=KEY).status_code == 204
        assert client.post(url, json={"decision": "gone"}, headers=KEY).status_code == 409

    def test_bad_input(self, client, app_id):  # noqa: F811
        assert client.post("/applications/missing/decision", json={"decision": "gone"}, headers=KEY).status_code == 404
        # 'approved' is only recorded by sending
        resp = client.post(f"/applications/{app_id}/decision", json={"decision": "approved"}, headers=KEY)
        assert resp.status_code == 422


class TestDocuments:
    def test_pdf_before_and_after_sending(self, client, app_id):  # noqa: F811
        for _ in range(2):
            resp = client.get(f"/applications/{app_id}/documents/cover_letter", headers=KEY)
            assert (resp.status_code, resp.text) == (200, "cover_letter.pdf")
            assert resp.headers["content-disposition"] == 'inline; filename="Jane_Doe_Acme_Cover_Letter.pdf"'
            assert resp.headers["cache-control"] == "no-store"
            client.post(f"/applications/{app_id}/status", json={"status": "applied"}, headers=KEY)

    def test_link_ends_in_the_upload_name(self, client, app_id):  # noqa: F811
        # Phone browsers save an inline PDF under the last part of its URL
        resp = client.get(f"/applications/{app_id}/documents/cv", headers=KEY, follow_redirects=False)
        assert resp.status_code == 307 and resp.headers["cache-control"] == "no-store"
        assert resp.headers["location"] == f"/applications/{app_id}/documents/cv/Jane_Doe_Acme_CV.pdf"
        assert client.get(resp.headers["location"], headers=KEY).text == "cv.pdf"

    def test_only_pdfs_inside_the_working_dir(self, client, cfg, app_id, tmp_path_factory):  # noqa: F811
        outside = tmp_path_factory.mktemp("outside") / "cv.pdf"
        outside.write_text("x")
        profile = cfg.paths.working_dir / "profile.md"
        profile.write_text("x")
        link = cfg.paths.working_dir / "link.pdf"
        link.symlink_to(outside)
        for path in (outside, profile, link, None):
            with db.get_conn(cfg.paths.db_path) as conn:
                conn.execute("UPDATE applications SET cv_path = ? WHERE id = ?", (path and str(path), app_id))
            assert client.get(f"/applications/{app_id}/documents/cv", headers=KEY).status_code == 404

    @pytest.mark.parametrize("path", ["missing/documents/cv", "missing/documents/tex"])
    def test_unknown(self, client, path):  # noqa: F811
        assert client.get(f"/applications/{path}", headers=KEY).status_code in (404, 422)
