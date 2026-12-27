"""Tests for src/postings.py: finding waiting applications whose posting is no longer online."""
import httpx
import pytest

import src.database as db
from src import postings
from src.forms.reader import FormError, PostingClosed
from src.scrapers.single_url import JobFetchError, PageGone
from tests.test_api_jobs import KEY, cfg  # noqa: F401  (cfg is a fixture)
from tests.test_sent_and_dismissed import client, waiting_application  # noqa: F401  (fixtures)

ASHBY = "https://jobs.ashbyhq.com/tacto/6b175aec-f934-4e19-9c0a-3bbc6c3b4825"


def _row(source="mcp", external_id="x", source_url="https://jobs.example.com/1", apply_url=None):
    return {"source": source, "external_id": external_id, "source_url": source_url, "apply_url": apply_url}


def _raise(exc):
    def fail(*args, **kwargs):
        raise exc
    return fail


class TestCheck:
    @pytest.mark.parametrize("outcome,expected", [
        (None, postings.OPEN), (PostingClosed("Ashby"), postings.CLOSED), (FormError("ashby did not answer"), None),
    ])
    @pytest.mark.parametrize("row", [_row(source_url=ASHBY), _row("arbeitnow", apply_url=f"{ASHBY}/application")])
    def test_supported_ats(self, monkeypatch, row, outcome, expected):
        seen = []

        def read_form(posting):
            seen.append((posting.ats, posting.slug))
            if outcome:
                raise outcome

        monkeypatch.setattr(postings, "read_form", read_form)
        monkeypatch.setattr(postings, "resolve", _raise(AssertionError("the stored form is enough")))
        assert postings.check(row) == expected and seen == [("ashby", "tacto")]

    def test_arbeitnow_link(self, monkeypatch):
        row = _row("arbeitnow", source_url="https://www.arbeitnow.com/jobs/companies/a/b")
        monkeypatch.setattr(postings, "resolve", lambda *a: "https://join.com/companies/acme/1")
        assert postings.check(row) == postings.OPEN
        monkeypatch.setattr(postings, "resolve", _raise(PostingClosed("Arbeitnow")))
        assert postings.check(row) == postings.CLOSED

    @pytest.mark.parametrize("source,status,expected", [
        ("arbeitsagentur", 200, "open"), ("arbeitsagentur", 404, "closed"), ("arbeitsagentur", 503, None),
        ("englishjobs", 302, "open"), ("englishjobs", 404, "link_dead"), ("englishjobs", 429, None),
    ])
    def test_job_boards(self, monkeypatch, source, status, expected):
        monkeypatch.setattr(postings, "_get_status", lambda *a: status)
        assert postings.check(_row(source, "10000-1-S")) == expected

    def test_other_pages(self, monkeypatch):
        monkeypatch.setattr(postings, "download", lambda url: (url, "<html>"))
        assert postings.check(_row()) == postings.OPEN
        monkeypatch.setattr(postings, "download", _raise(PageGone("404")))
        assert postings.check(_row()) == postings.CLOSED
        for exc in (JobFetchError("403"), httpx.ConnectError("down")):
            monkeypatch.setattr(postings, "download", _raise(exc))
            assert postings.check(_row()) is None


def _states(cfg):  # noqa: F811
    with db.get_conn(cfg.paths.db_path) as conn:
        return dict(conn.execute("SELECT job_id, posting_state FROM applications").fetchall())


class TestCheckWaiting:
    def test_records_and_rechecks_only_later(self, cfg):  # noqa: F811
        waiting_application(cfg, "j1", source_url="https://a.example.com")
        waiting_application(cfg, "j2", source_url="https://b.example.com")
        sent = waiting_application(cfg, "j3", source_url="https://c.example.com")
        with db.get_conn(cfg.paths.db_path) as conn:
            db.set_application_status(conn, sent, "applied")
        answers = {"https://a.example.com": "closed", "https://b.example.com": "open"}
        path = cfg.paths.db_path
        assert postings.check_waiting(path, check=lambda r: answers[r["source_url"]], pause=0) == 1
        assert _states(cfg) == {"j1": "closed", "j2": "open", "j3": None}
        assert postings.check_waiting(path, check=_raise(AssertionError("checked again")), pause=0) == 0

    def test_no_answer_keeps_the_last_state(self, cfg):  # noqa: F811
        waiting_application(cfg, "j1")
        path = cfg.paths.db_path
        for state, expected in (("closed", "closed"), (None, "closed"), ("open", "open")):
            with db.get_conn(path) as conn:
                conn.execute("UPDATE applications SET posting_checked_at = '2000-01-01'")
            postings.check_waiting(path, check=lambda r, s=state: s, pause=0)
            assert _states(cfg) == {"j1": expected}


def test_closed_postings_are_only_flagged(client, cfg):  # noqa: F811
    """The check can be wrong, so the application keeps waiting with its form and documents."""
    app_id = waiting_application(cfg, "j1", source_url=ASHBY)
    assert postings.check_waiting(cfg.paths.db_path, check=lambda r: "closed", pause=0) == 1
    [app] = client.get("/dashboard", headers=KEY).json()["waiting"]
    assert (app["application_id"], app["posting_state"], app["fillable"]) == (app_id, "closed", True)
    assert client.get(f"/applications/{app_id}/documents/cv", headers=KEY).status_code == 200
