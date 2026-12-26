"""Tests for the form routes: Claude's context and answers, the filler link, and the filler's own routes."""
import pytest

import src.database as db
from src.forms import service
from src.forms.reader import parse_ashby, parse_greenhouse
from tests.test_api_jobs import KEY, cfg  # noqa: F401  (cfg is a fixture)
from tests.test_forms import TACTO, _fixture
from tests.test_sent_and_dismissed import client, waiting_application  # noqa: F401  (fixtures)

GERMAN = "039b0d93-4be0-4d6c-ad35-3a6e335ece25"
CONSENT = "_systemfield_data_consent_ack"


def _read(posting):
    if posting.ats == "greenhouse":
        return parse_greenhouse(posting, _fixture("greenhouse_sumup.json"))
    form = parse_ashby(posting, _fixture("ashby_tacto.json"))
    form.compensation = "€50K – €60K"
    return form


@pytest.fixture
def tacto(cfg, monkeypatch):  # noqa: F811
    """A waiting application for the Tacto posting, whose form is read from the saved fixture."""
    monkeypatch.setattr(service, "read_form", _read)
    monkeypatch.setenv("CANDIDATE_EMAIL", "jane@example.com")
    monkeypatch.setenv("CANDIDATE_PHONE", "+49 1")
    return waiting_application(cfg, "j1", source="ats", external_id=f"ashby:tacto:{TACTO.posting_id}",
                               title="Builder", company="Tacto")


def _link(client, app_id):  # noqa: F811
    url = client.post(f"/applications/{app_id}/fill-link", headers=KEY).json()["url"]
    return url.split("#applai=")[1]


@pytest.mark.parametrize("method,path", [
    ("get", "/applications/a1/form"), ("post", "/applications/a1/form/answers"), ("post", "/applications/a1/fill-link"),
])
def test_claude_and_dashboard_routes_need_the_key(client, method, path):  # noqa: F811
    assert getattr(client, method)(path).status_code == 401


class TestContext:
    def test_fields_defaults_and_pay(self, client, tacto):  # noqa: F811
        body = client.get(f"/applications/{tacto}/form", headers=KEY).json()
        assert body["ats"] == "ashby" and body["apply_url"] == TACTO.apply_url and body["unavailable"] is None
        assert {f["key"] for f in body["fields"]} >= {GERMAN, CONSENT}
        defaults = {d["key"]: d["value"] for d in body["defaults"]}
        assert defaults["_systemfield_name"] == "Jane Doe" and defaults["_systemfield_resume"] == "cv"
        assert body["salary_info"] == "€50K – €60K" and "Salary" in body["rules"]

    def test_unsupported_posting(self, client, cfg):  # noqa: F811
        app_id = waiting_application(cfg, "j2")
        body = client.get(f"/applications/{app_id}/form", headers=KEY).json()
        assert body["fields"] == [] and "Greenhouse, Ashby, Lever and Personio" in body["unavailable"]

    def test_missing_application(self, client):  # noqa: F811
        assert client.get("/applications/nope/form", headers=KEY).status_code == 404


class TestAnswers:
    def _post(self, client, app_id, answers, revise=False):  # noqa: F811
        return client.post(f"/applications/{app_id}/form/answers", json={"answers": answers, "revise": revise},
                           headers=KEY)

    def test_plan(self, client, tacto):  # noqa: F811
        body = self._post(client, tacto, [{"key": GERMAN, "value": "B1"},
                                          {"key": CONSENT, "value": "I agree", "policy": "always"}]).json()
        fill = {e["key"]: e["value"] for e in body["fill"]}
        assert fill[GERMAN] == "B1" and fill[CONSENT] == "I agree"  # consent is required on this form
        assert "Preferred Start Date" in [e["label"] for e in body["missing"]]

    def test_problems_are_listed(self, client, tacto):  # noqa: F811
        resp = self._post(client, tacto, [{"key": GERMAN, "value": "C3"}, {"key": "nope", "value": "x"}])
        assert resp.status_code == 422 and "C3" not in resp.json()["detail"].split(":")[0]
        assert "Unknown field key 'nope'" in resp.json()["detail"]

    def test_replaced_only_with_revise(self, client, tacto):  # noqa: F811
        self._post(client, tacto, [{"key": GERMAN, "value": "B1"}])
        assert self._post(client, tacto, [{"key": GERMAN, "value": "B2"}]).status_code == 409
        assert self._post(client, tacto, [{"key": GERMAN, "value": "B2"}], revise=True).status_code == 200

    def test_not_for_sent_applications(self, client, tacto):  # noqa: F811
        client.post(f"/applications/{tacto}/status", json={"status": "applied"}, headers=KEY)
        assert self._post(client, tacto, [{"key": GERMAN, "value": "B1"}]).status_code == 409


class TestFiller:
    def test_fill_data(self, client, tacto):  # noqa: F811
        client.post(f"/applications/{tacto}/form/answers", json={"answers": [
            {"key": GERMAN, "value": "B1"}, {"key": "8fa07c8e-4ec0-416d-a269-a499dfe440bc", "value": "2027-02-01"}]},
            headers=KEY)
        token = _link(client, tacto)
        body = client.get(f"/fill/{token}").json()  # no API key: the token is the credential
        assert (body["ats"], body["company"], body["title"]) == ("ashby", "Tacto", "Builder")
        assert len(body["field_keys"]) == 12 and GERMAN in body["field_keys"]
        dates = [e for e in body["fill"] if e["type"] == "date"]
        assert dates[0]["value_us"] == "02/01/2027"
        assert body["documents"]["cv"]["filename"] == "Jane_Doe_Tacto_CV.pdf"
        pdf = client.get(body["documents"]["cv"]["url"])
        assert pdf.status_code == 200 and pdf.content == b"cv.pdf"

    def test_unknown_or_replaced_token(self, client, tacto):  # noqa: F811
        token = _link(client, tacto)
        _link(client, tacto)
        for path in (f"/fill/{token}", f"/fill/{token}/documents/cv", "/fill/" + "x" * 40):
            assert client.get(path).status_code == 404
        assert client.post(f"/fill/{token}/submitted", json={}).status_code == 404

    def test_submitted_records_and_files_once(self, client, cfg, tacto):  # noqa: F811
        token = _link(client, tacto)
        first = client.post(f"/fill/{token}/submitted", json={"confirmation": "Application submitted"}).json()
        assert first["recorded"] is True and first["filing_error"] is None
        again = client.post(f"/fill/{token}/submitted", json={}).json()
        assert again["recorded"] is False
        app = client.get(f"/applications/{tacto}", headers=KEY).json()
        assert app["app_status"] == "applied" and app["events"][-1]["note"] == "Sent with the ApplAI form filler"
        assert client.get(f"/fill/{token}").status_code == 409

    def test_reported_fields_are_kept(self, client, cfg, tacto):  # noqa: F811
        token = _link(client, tacto)
        assert client.post(f"/fill/{token}/fields", json={"fields": [{"key": "new-field"}]}).status_code == 204
        with db.get_conn(cfg.paths.db_path) as conn:
            assert "new-field" in db.get_form(conn, tacto)["reported_json"]

    def test_no_link_for_unsupported_postings(self, client, cfg):  # noqa: F811
        app_id = waiting_application(cfg, "j2")
        assert client.post(f"/applications/{app_id}/fill-link", headers=KEY).status_code == 409


class TestDashboard:
    def test_waiting_cards_show_the_form(self, client, cfg, tacto):  # noqa: F811
        other = waiting_application(cfg, "j2")
        client.post(f"/applications/{tacto}/form/answers", json={"answers": [{"key": GERMAN, "value": "B1"}]},
                    headers=KEY)
        waiting = {w["application_id"]: w for w in client.get("/dashboard", headers=KEY).json()["waiting"]}
        assert waiting[tacto]["fillable"] and waiting[tacto]["form"]["answered"]
        assert [a["label"] for a in waiting[tacto]["form"]["answers"]] == ["What is your proficiency in German?"]
        assert not waiting[other]["fillable"] and waiting[other]["form"] is None
        assert "external_id" not in waiting[tacto]


class TestUserscript:
    def test_needs_the_dashboard_address(self, client, cfg):  # noqa: F811
        cfg.dashboard_url = ""
        assert client.get("/userscript/applai-fill.user.js").status_code == 503

    def test_points_at_the_dashboard(self, client, cfg):  # noqa: F811
        cfg.dashboard_url = "https://applai.example.ts.net:8443/"
        script = client.get("/userscript/applai-fill.user.js").text
        assert "// @connect      applai.example.ts.net" in script
        assert 'const BASE = "https://applai.example.ts.net:8443";' in script
        assert "__APPLAI_" not in script and "// @version" in script
