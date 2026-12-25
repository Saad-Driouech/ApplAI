"""End-to-end tool tests through the SDK's in-memory client."""
import anyio
import httpx2
import pytest
from mcp import Client
from mcp_types import ElicitResult

from applai_mcp.server import create_server
from conftest import (
    COMMIT, COMMITTED, DRAFT_ID, FORM_CONTEXT, FORM_PLAN, JD, application, body, call, call_error, candidate, draft,
    job, match, resolve_response, watched, with_history,
)

pytestmark = pytest.mark.anyio

READ_ONLY_TOOLS = {"get_scoring_context", "check_duplicate", "list_applications", "get_stats", "get_pipeline_run",
                   "get_application", "get_generation_context", "list_watched_companies", "list_jobs",
                   "get_form_context"}
GATED_TOOLS = {"generate_application", "run_pipeline_phase"}
STORE_TOOLS = {"list_jobs_to_score", "record_scores", "draft_application", "watch_company", "unwatch_company",
               "add_jobs", "register_application", "update_application_status", "record_form_answers"}


async def test_tool_catalogue_and_annotations(make_client):
    async with make_client() as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == READ_ONLY_TOOLS | GATED_TOOLS | STORE_TOOLS
    for name in READ_ONLY_TOOLS:
        assert tools[name].annotations.read_only_hint is True
    for name in tools.keys() - READ_ONLY_TOOLS:
        assert tools[name].annotations.read_only_hint is False
        assert tools[name].annotations.destructive_hint is False
    for name in GATED_TOOLS:
        assert "confirmation_token" in tools[name].input_schema["properties"]
        assert "approval" not in tools[name].input_schema["properties"]  # filled by the resolver
    assert all(t.output_schema for t in tools.values())


class TestScoringContext:
    async def test_posting_text_with_rubric_and_existing_applications(self, make_client, fake_api):
        fake_api.routes["GET /applications/similar"] = {"matches": [match(company="Acme")]}
        async with make_client() as client:
            out = await call(client, "get_scoring_context", {"jd_text": JD, "company": "Acme", "country": "de"})
        assert body(fake_api.calls("POST /jobs/resolve")[0]) == {"description": JD, "company": "Acme", "country": "DE"}
        assert out["posting"]["description"] == JD and out["job"] is None
        assert out["context"]["threshold"] == 6.0 and out["context"]["rubric"].startswith("## Scoring Rubric")
        assert [m["application"]["company"] for m in out["existing_applications"]] == ["Acme"]
        assert dict(fake_api.calls("GET /applications/similar")[0].url.params) == {"company": "Acme",
                                                                                   "title": "AI Engineer"}
        assert "ask before writing" in out["next_step"]

    async def test_pipeline_job_uses_clean_description(self, make_client, fake_api):
        fake_api.routes["GET /jobs/j1"] = {**job(company="SAP"), "description": JD}
        async with make_client() as client:
            out = await call(client, "get_scoring_context", {"job_id": "j1"})
        assert fake_api.calls("GET /jobs/j1")[0].url.params["clean"] == "true"
        assert out["job"]["description"] == JD and out["posting"] is None
        assert fake_api.calls("GET /applications/similar")[0].url.params["company"] == "SAP"

    @pytest.mark.parametrize("args", [{}, {"jd_text": JD, "job_id": "j1"}])
    async def test_requires_exactly_one_source(self, make_client, args):
        async with make_client() as client:
            assert "exactly one" in await call_error(client, "get_scoring_context", args)

    async def test_schema_rejects_non_https_url(self, make_client, fake_api):
        async with make_client() as client:
            await call_error(client, "get_scoring_context", {"url": "http://jobs.example.com/1"})
        assert fake_api.requests == []


class TestBatchScoring:
    async def test_list_runs_prefilter_first(self, make_client, fake_api):
        fake_api.routes["POST /jobs/prefilter"] = {"expired": 1, "skipped": 7, "remaining": 2}
        fake_api.routes["GET /jobs/to-score"] = {"count": 1, "jobs": [
            {"id": "j1", "title": "AI Engineer", "company": "Acme", "location": "Berlin, DE", "description": JD}]}
        async with make_client() as client:
            out = await call(client, "list_jobs_to_score", {"limit": 10})
        assert [r.url.path for r in fake_api.requests[:1]] == ["/jobs/prefilter"]
        assert fake_api.calls("GET /jobs/to-score")[0].url.params["limit"] == "10"
        assert out["prefilter"]["skipped"] == 7 and out["jobs"][0]["id"] == "j1"
        assert out["context"]["profile"] == "Profile: LLM agents"

    async def test_record_scores_counts_outcomes(self, make_client, fake_api):
        fake_api.routes["POST /jobs/scores"] = {"results": [
            {"job_id": "j1", "status": "queued"}, {"job_id": "j2", "status": "skipped", "skip_reason": "low_score"},
            {"job_id": "j3", "error": "not found"}]}
        scores = [{"job_id": f"j{i}", "score": 7.0, "reasoning": "fit"} for i in (1, 2, 3)]
        async with make_client() as client:
            out = await call(client, "record_scores", {"scores": scores})
        assert (out["queued"], out["skipped"], out["errors"]) == (1, 1, 1)
        sent = body(fake_api.calls("POST /jobs/scores")[0])["scores"][0]
        assert sent == {"job_id": "j1", "score": 7.0, "reasoning": "fit", "is_job_posting": True, "scored_by": "claude"}

    @pytest.mark.parametrize("scores", [[], [{"job_id": "j1", "score": 11, "reasoning": "x"}],
                                        [{"job_id": f"j{i}", "score": 5, "reasoning": "x"} for i in range(31)]])
    async def test_record_scores_validated(self, make_client, fake_api, scores):
        async with make_client() as client:
            await call_error(client, "record_scores", {"scores": scores})
        assert fake_api.requests == []


class TestAddJobs:
    async def test_sends_each_job_and_counts_outcomes(self, make_client, fake_api):
        fake_api.routes["POST /jobs/ingest"] = {"inserted": 1, "results": [
            {"index": 0, "status": "inserted", "job_id": "m1", "title": "AI Engineer", "company": "Acme"},
            {"index": 1, "status": "needs_text", "reason": "LinkedIn did not return job 1 (HTTP 429)"},
            {"index": 2, "status": "filtered", "title": "Lead AI Engineer", "company": "B", "reason": "Auto-skipped"}]}
        jobs = [{"jd_text": JD, "title": "AI Engineer", "company": "Acme", "country": "de"},
                {"url": "https://www.linkedin.com/comm/jobs/view/1234567/", "company": "LinkedIn Co"},
                {"url": "https://jobs.example.com/2", "keep": True}]
        async with make_client() as client:
            out = await call(client, "add_jobs", {"jobs": jobs})
        sent = body(fake_api.calls("POST /jobs/ingest")[0])["jobs"]
        assert sent[0] == {"description": JD, "title": "AI Engineer", "company": "Acme", "country": "DE", "keep": False}
        assert sent[1] == {"url": "https://www.linkedin.com/comm/jobs/view/1234567/", "company": "LinkedIn Co", "keep": False}
        assert sent[2]["keep"] is True
        assert (out["inserted"], out["needs_text"], out["filtered"], out["duplicates"]) == (1, 1, 1, 0)
        assert "employer's own posting" in out["next_step"]

    @pytest.mark.parametrize("jobs", [
        [], [{"title": "no source"}], [{"jd_text": JD, "url": "https://jobs.example.com/1"}],
        [{"url": "http://jobs.example.com/1"}], [{"jd_text": JD}] * 26,
    ])
    async def test_validated_before_calling_applai(self, make_client, fake_api, jobs):
        async with make_client() as client:
            await call_error(client, "add_jobs", {"jobs": jobs})
        assert fake_api.requests == []


class TestWatchlist:
    async def test_board_found_on_the_careers_page_is_watched_directly(self, make_client, fake_api):
        fake_api.routes["POST /watchlist/detect"] = {"candidates": [candidate()]}
        fake_api.routes["POST /watchlist"] = {"company": watched(careers_url="https://helsing.ai/careers"),
                                              "added": True, "job_count": 176, "sample_titles": ["AI Research Engineer"]}
        async with make_client() as client:
            out = await call(client, "watch_company", {"name": "Helsing", "careers_url": "https://helsing.ai/careers"})
        assert body(fake_api.calls("POST /watchlist/detect")[0]) == {"name": "Helsing", "careers_url": "https://helsing.ai/careers"}
        assert body(fake_api.calls("POST /watchlist")[0]) == {
            "name": "Helsing", "ats": "greenhouse", "slug": "helsing", "careers_url": "https://helsing.ai/careers"}
        assert out["watched"]["company"]["id"] == 1 and "176 jobs" in out["next_step"]

    async def test_guessed_boards_need_confirmation(self, make_client, fake_api):
        fake_api.routes["POST /watchlist/detect"] = {"candidates": [
            candidate(ats="personio", slug="amazon", found_by="guess", job_count=3)]}
        async with make_client() as client:
            out = await call(client, "watch_company", {"name": "Amazon"})
        assert out["watched"] is None and out["candidates"][0]["slug"] == "amazon"
        assert "different company" in out["next_step"]
        assert fake_api.calls("POST /watchlist") == []

    async def test_no_board_found(self, make_client, fake_api):
        fake_api.routes["POST /watchlist/detect"] = {"candidates": []}
        async with make_client() as client:
            out = await call(client, "watch_company", {"name": "SAP"})
        assert out["watched"] is None and "careers page URL" in out["next_step"]

    async def test_confirmed_board_skips_detection(self, make_client, fake_api):
        fake_api.routes["POST /watchlist"] = {"company": watched(), "added": False, "job_count": 176, "sample_titles": []}
        async with make_client() as client:
            await call(client, "watch_company", {"name": "Helsing", "ats": "greenhouse", "slug": "helsing"})
            assert "both ats and slug" in await call_error(client, "watch_company", {"name": "Helsing", "ats": "lever"})
            await call_error(client, "watch_company", {"name": "X", "ats": "taleo", "slug": "x"})
            await call_error(client, "watch_company", {"name": "X", "ats": "personio", "slug": "evil.com/#"})
        assert fake_api.calls("POST /watchlist/detect") == [] and len(fake_api.calls("POST /watchlist")) == 1

    async def test_list_and_unwatch(self, make_client, fake_api):
        fake_api.routes["GET /watchlist"] = {"count": 1, "companies": [watched(last_job_count=176, last_relevant_count=8)]}
        fake_api.routes["DELETE /watchlist/1"] = watched(active=False)
        async with make_client() as client:
            listed = await call(client, "list_watched_companies", {"include_inactive": True})
            removed = await call(client, "unwatch_company", {"company_id": 1})
        assert listed["count"] == 1 and listed["companies"][0]["last_relevant_count"] == 8
        assert fake_api.calls("GET /watchlist")[0].url.params["include_inactive"] == "true"
        assert removed["active"] is False


class TestCheckDuplicate:
    async def test_pipeline_and_application_matches(self, make_client, fake_api):
        fake_api.routes["GET /jobs/duplicates"] = {"dedup_key": "sap|x", "matches": [job(company="SAP")]}
        fake_api.routes["GET /applications/similar"] = {"matches": [match(app_status="rejected")]}
        async with make_client() as client:
            out = await call(client, "check_duplicate", {"company": "SAP", "title": "Forward Deployed AI Engineer"})
        assert out["is_duplicate"] is True
        assert "pipeline has 1" in out["summary"] and "rejected, applied 2026-09-16" in out["summary"]

    async def test_same_company_other_role_is_not_a_duplicate(self, make_client, fake_api):
        fake_api.routes["GET /applications/similar"] = {"matches": [match(0.3)]}
        async with make_client() as client:
            out = await call(client, "check_duplicate", {"company": "SAP", "title": "Data Analyst"})
        assert out["is_duplicate"] is False and "different role" in out["summary"]


class TestListApplications:
    async def test_filters_and_truncation(self, make_client, fake_api):
        fake_api.routes["GET /applications"] = {"count": 3, "applications": [
            application(application_id=f"a{i}") for i in range(3)]}
        async with make_client() as client:
            out = await call(client, "list_applications", {
                "app_status": "applied", "priority": "high", "country": "de", "company": "SAP",
                "since": "2026-09-01", "include_unsent": True, "limit": 2})
        assert (out["count"], out["truncated"], len(out["applications"])) == (2, True, 2)
        assert dict(fake_api.calls("GET /applications")[0].url.params) == {
            "app_status": "applied", "priority": "high", "country": "DE", "company": "SAP", "since": "2026-09-01",
            "include_unsent": "true", "limit": "3"}

    async def test_rejects_pipeline_statuses(self, make_client, fake_api):
        async with make_client() as client:
            await call_error(client, "list_applications", {"app_status": "queued"})
        assert fake_api.requests == []

    async def test_list_jobs_by_pipeline_status(self, make_client, fake_api):
        fake_api.routes["GET /jobs"] = {"count": 1, "jobs": [job()]}
        async with make_client() as client:
            out = await call(client, "list_jobs", {"status": "queued", "min_score": 7})
        assert (out["count"], out["truncated"], out["jobs"][0]["id"]) == (1, False, "j1")
        assert dict(fake_api.calls("GET /jobs")[0].url.params) == {"status": "queued", "min_score": "7.0", "limit": "51"}


class TestRecordApplications:
    REGISTERED = {"application": with_history(), "job_created": True, "application_created": True,
                  "status_changed": True}

    async def test_register_hand_prepared(self, make_client, fake_api):
        fake_api.routes["POST /applications"] = self.REGISTERED
        async with make_client() as client:
            out = await call(client, "register_application", {
                "company": "SAP", "title": "AI Engineer", "country": "de", "folder_path": "germany/SAP/AI_Engineer",
                "applied_at": "2026-12-07", "priority": "high"})
        assert out["application"]["events"][0]["status"] == "applied"
        assert body(fake_api.calls("POST /applications")[0]) == {
            "company": "SAP", "title": "AI Engineer", "country": "DE", "folder_path": "germany/SAP/AI_Engineer",
            "applied_at": "2026-12-07", "priority": "high", "status": "applied"}

    async def test_register_not_sent_yet(self, make_client, fake_api):
        fake_api.routes["POST /applications"] = self.REGISTERED
        async with make_client() as client:
            await call(client, "register_application", {"job_id": "j1", "status": None})
        assert body(fake_api.calls("POST /applications")[0]) == {"job_id": "j1", "status": None}

    async def test_register_needs_a_job(self, make_client, fake_api):
        async with make_client() as client:
            assert "company, title and country" in await call_error(client, "register_application", {"company": "SAP"})
        assert fake_api.requests == []

    async def test_update_status(self, make_client, fake_api):
        fake_api.routes["POST /applications/a1/status"] = {"application": with_history(app_status="rejected"),
                                                           "changed": True}
        async with make_client() as client:
            out = await call(client, "update_application_status", {
                "application_id": "a1", "status": "rejected", "changed_at": "2026-12-01", "note": "Email"})
        assert out["changed"] is True and out["application"]["app_status"] == "rejected"
        assert body(fake_api.calls("POST /applications/a1/status")[0]) == {
            "status": "rejected", "changed_at": "2026-12-01", "note": "Email"}

    async def test_unknown_application(self, make_client, fake_api):
        fake_api.routes["POST /applications/nope/status"] = (404, {"detail": "Application nope not found"})
        async with make_client() as client:
            assert "nope not found" in await call_error(
                client, "update_application_status", {"application_id": "nope", "status": "offer"})


class TestStats:
    async def test_applications_pipeline_and_unregistered_folders(self, make_client, fake_api):
        fake_api.routes["GET /applications/unregistered-folders"] = {"count": 1, "folders": [
            {"path": "germany/Lio/AI_Engineer", "country": "DE", "company": "Lio", "role": "AI Engineer",
             "last_modified": "2026-12-06T10:00:00+00:00"}]}
        async with make_client() as client:
            out = await call(client, "get_stats")
        assert out["application_status_counts"] == {"applied": 3, "rejected": 2}
        assert out["pipeline_status_counts"]["new"] == 4
        assert out["approval_rate"] == 0.5 and out["recommended_threshold"] == 6.5
        assert out["unregistered_folders"] == ["germany/Lio/AI_Engineer"] and out["warnings"] == []

    async def test_folder_check_failure_is_a_warning(self, make_client, fake_api):
        fake_api.routes["GET /applications/unregistered-folders"] = (500, {"detail": "folder not mounted"})
        async with make_client() as client:
            out = await call(client, "get_stats")
        assert out["unregistered_folders"] == [] and "not mounted" in out["warnings"][0]


class TestApiErrors:
    @pytest.mark.parametrize("status,detail,expected", [
        (401, "Invalid or missing API key", "APPLAI_API_KEY"),
        (409, {"message": "This job already exists", "existing_job_id": "j9"}, "existing job_id: j9"),
        (422, [{"loc": ["body", "url"], "msg": "bad url"}], "url: bad url"),
        (502, "Scoring failed: quota", "ApplAI error 502: Scoring failed: quota"),
    ])
    async def test_http_errors_become_actionable_tool_errors(self, make_client, fake_api, status, detail, expected):
        fake_api.routes["POST /jobs/resolve"] = (status, {"detail": detail})
        async with make_client() as client:
            assert expected in await call_error(client, "get_scoring_context", {"jd_text": JD})

    @pytest.mark.parametrize("exc,expected", [
        (httpx2.ConnectError("refused"), "docker compose up"),
        (httpx2.ReadTimeout("slow"), "did not answer within"),
    ])
    async def test_transport_errors(self, make_client, fake_api, exc, expected):
        def fail(request):
            raise exc
        fake_api.routes["POST /jobs/resolve"] = fail
        async with make_client() as client:
            assert expected in await call_error(client, "get_scoring_context", {"jd_text": JD})


CV_TEX = "\\documentclass{article}\\begin{document}" + "Tailored CV. " * 20 + "\\end{document}"
BODY = "First paragraph about the role. " * 10 + "\n\n" + "Second paragraph. " * 5


@pytest.fixture
def draft_routes(fake_api):
    fake_api.routes[f"GET /drafts/{DRAFT_ID}"] = draft()
    fake_api.routes[COMMIT] = COMMITTED


async def test_generation_context(make_client, fake_api):
    fake_api.routes["GET /generation/context"] = {
        "job": {**job(), "description": JD}, "cv_template": "1page", "cv_template_tex": "\\documentclass...",
        "cv_rules": "## Rules", "cover_letter_rules": "## Cover Letter Rules", "profile": "Profile"}
    async with make_client() as client:
        out = await call(client, "get_generation_context", {"job_id": "j1", "cv_template": "1page"})
    assert dict(fake_api.calls("GET /generation/context")[0].url.params) == {"job_id": "j1", "cv_template": "1page"}
    assert out["cv_rules"] == "## Rules" and out["job"]["id"] == "j1" and "draft_application" in out["next_step"]


class TestDraftApplication:
    async def test_existing_job(self, make_client, fake_api):
        fake_api.routes["POST /drafts"] = draft()
        async with make_client() as client:
            out = await call(client, "draft_application", {"job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY})
        assert body(fake_api.calls("POST /drafts")[0]) == {
            "job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY, "cv_template": None, "score": None,
            "revise": False}
        assert out["draft"]["draft_id"] == DRAFT_ID and "generate_application" in out["next_step"]

    async def test_revise_is_passed_only_with_a_job_id(self, make_client, fake_api):
        fake_api.routes["POST /drafts"] = draft(is_revision=True)
        async with make_client() as client:
            await call(client, "draft_application",
                       {"job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY, "revise": True})
            error = await call_error(client, "draft_application",
                                     {"jd_text": JD, "cv_tex": CV_TEX, "cover_letter_body": BODY, "revise": True})
        assert body(fake_api.calls("POST /drafts")[0])["revise"] is True
        assert "revise needs the job_id" in error and len(fake_api.calls("POST /drafts")) == 1

    async def test_new_posting_with_score(self, make_client, fake_api):
        fake_api.routes["POST /drafts"] = draft(job_id=None)
        args = {"jd_text": JD, "title": "AI Engineer", "company": "Acme", "country": "de", "cv_tex": CV_TEX,
                "cover_letter_body": BODY, "score": {"score": 7.5, "reasoning": "fit", "scored_by": "claude-opus"}}
        async with make_client() as client:
            await call(client, "draft_application", args)
        sent = body(fake_api.calls("POST /drafts")[0])
        assert sent["job"] == {"description": JD, "title": "AI Engineer", "company": "Acme", "country": "DE"}
        assert sent["score"] == {"score": 7.5, "reasoning": "fit", "is_job_posting": True, "scored_by": "claude-opus"}

    async def test_text_with_url_sends_both(self, make_client, fake_api):
        fake_api.routes["POST /drafts"] = draft(job_id=None)
        args = {"jd_text": JD, "url": "https://jobs.example.com/1", "title": "AI Engineer", "company": "Acme",
                "country": "DE", "cv_tex": CV_TEX, "cover_letter_body": BODY}
        async with make_client() as client:
            await call(client, "draft_application", args)
        job = body(fake_api.calls("POST /drafts")[0])["job"]
        assert (job["description"], job["url"]) == (JD, "https://jobs.example.com/1")

    async def test_warnings_ask_for_a_fix(self, make_client, fake_api):
        fake_api.routes["POST /drafts"] = draft(cv_pages=2, warnings=["CV is 2 pages; it must fit on one page"])
        async with make_client() as client:
            out = await call(client, "draft_application", {"job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY})
        assert out["next_step"].startswith("Fix these problems") and "2 pages" in out["next_step"]

    async def test_render_error_is_actionable(self, make_client, fake_api):
        detail = "Rendering failed: pdflatex exited with 1:\n" + "x" * 900 + "\n! Undefined control sequence."
        fake_api.routes["POST /drafts"] = (422, {"detail": detail})
        async with make_client() as client:
            error = await call_error(client, "draft_application",
                                     {"job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY})
        assert "Undefined control sequence" in error

    @pytest.mark.parametrize("args", [{"job_id": "j1", "jd_text": JD}, {}])
    async def test_requires_exactly_one_source(self, make_client, args):
        async with make_client() as client:
            assert "exactly one" in await call_error(
                client, "draft_application", {**args, "cv_tex": CV_TEX, "cover_letter_body": BODY})

    @pytest.mark.parametrize("args", [{"cv_template": "../../etc/passwd"}, {"cv_tex": "too short"}])
    async def test_schema_rejects_bad_input(self, make_client, fake_api, args):
        async with make_client() as client:
            await call_error(client, "draft_application",
                             {"job_id": "j1", "cv_tex": CV_TEX, "cover_letter_body": BODY, **args})
        assert fake_api.requests == []


@pytest.mark.usefixtures("draft_routes")
class TestGenerateApplicationTokenFlow:
    async def test_preview_then_confirm(self, make_client, fake_api):
        fake_api.routes["GET /applications/similar"] = {"matches": [match()]}
        async with make_client() as client:
            first = await call(client, "generate_application", {"draft_id": DRAFT_ID})
            assert first["status"] == "confirmation_required"
            details = first["preview"]["details"]
            assert details["Score"] == "8.0/10" and details["Pages"] == "CV 1 (limit 1), cover letter 1"
            assert details["Existing applications"] == "Forward Deployed AI Engineer: applied 2026-09-16"
            assert fake_api.calls(COMMIT) == []

            done = await call(client, "generate_application",
                              {"draft_id": DRAFT_ID, "confirmation_token": first["confirmation_token"]})
        assert done["status"] == "done" and done["result"]["application_id"] == DRAFT_ID
        assert done["message"] == ("The application for job j1 waits in your dashboard. Once you applied, "
                                   "its files move into job_applications/germany/Acme/AI_Engineer/.")
        assert "dashboard" in first["preview"]["side_effects"][-1]
        assert len(fake_api.calls(COMMIT)) == 1
        assert len(fake_api.calls(f"GET /drafts/{DRAFT_ID}")) == 1  # the preview is not recomputed on confirm

    async def test_revision_preview(self, make_client, fake_api):
        fake_api.routes[f"GET /drafts/{DRAFT_ID}"] = draft(is_revision=True)
        async with make_client() as client:
            preview = (await call(client, "generate_application", {"draft_id": DRAFT_ID}))["preview"]
        assert preview["action"].startswith("Revise the application")
        assert len(preview["side_effects"]) == 1 and preview["side_effects"][0].startswith("Replace the current CV")

    async def test_new_job_and_warnings_shown_in_preview(self, make_client, fake_api):
        fake_api.routes[f"GET /drafts/{DRAFT_ID}"] = draft(job_id=None, cv_pages=2, warnings=["CV is 2 pages"])
        async with make_client() as client:
            preview = (await call(client, "generate_application", {"draft_id": DRAFT_ID}))["preview"]
        assert preview["details"]["Warnings"] == "CV is 2 pages"
        assert "source 'mcp'" in preview["side_effects"][0]

    async def test_token_cannot_be_reused_or_moved_to_another_draft(self, make_client, fake_api):
        other = DRAFT_ID.replace("0b6c", "1b6c")
        async with make_client() as client:
            token = (await call(client, "generate_application", {"draft_id": DRAFT_ID}))["confirmation_token"]
            assert "does not match" in await call_error(
                client, "generate_application", {"draft_id": other, "confirmation_token": token})
            await call(client, "generate_application", {"draft_id": DRAFT_ID, "confirmation_token": token})
            assert "already used" in await call_error(
                client, "generate_application", {"draft_id": DRAFT_ID, "confirmation_token": token})
        assert len(fake_api.calls(COMMIT)) == 1

    async def test_committed_draft_rejected_at_preview(self, make_client, fake_api):
        fake_api.routes[f"GET /drafts/{DRAFT_ID}"] = draft(committed=True)
        async with make_client() as client:
            assert "already used" in await call_error(client, "generate_application", {"draft_id": DRAFT_ID})

    async def test_schema_rejects_malformed_draft_id(self, make_client, fake_api):
        async with make_client() as client:
            await call_error(client, "generate_application", {"draft_id": "../../etc"})
        assert fake_api.requests == []


@pytest.mark.usefixtures("draft_routes")
class TestGenerateApplicationElicitation:
    @pytest.mark.parametrize("response,status,committed", [
        (ElicitResult(action="accept", content={"approve": True}), "done", 1),
        (ElicitResult(action="accept", content={"approve": False}), "declined", 0),
        (ElicitResult(action="decline"), "declined", 0),
        (ElicitResult(action="cancel"), "cancelled", 0),
    ])
    async def test_user_decides(self, make_client, fake_api, response, status, committed):
        prompts = []

        async def answer(ctx, params):
            prompts.append(params.message)
            return response

        async with make_client(elicitation_callback=answer) as client:
            out = await call(client, "generate_application", {"draft_id": DRAFT_ID})
        assert out["status"] == status and out["confirmation_token"] is None
        assert "Generate an application for AI Engineer at Acme" in prompts[0]
        assert len(fake_api.calls(COMMIT)) == committed

    async def test_tokens_are_ignored_when_the_client_can_elicit(self, make_client, fake_api):
        async def decline(ctx, params):
            return ElicitResult(action="decline")

        async with make_client(elicitation_callback=decline) as client:
            out = await call(client, "generate_application", {"draft_id": DRAFT_ID, "confirmation_token": "1.2.3"})
        assert out["status"] == "declined"
        assert fake_api.calls(COMMIT) == []

    async def test_token_mode_overrides_elicitation(self, settings, fake_api):
        async def never(ctx, params):
            raise AssertionError("token mode must not elicit")

        server = create_server(settings.model_copy(update={"confirmation_mode": "token"}),
                               transport=httpx2.MockTransport(fake_api.handler))
        async with Client(server, elicitation_callback=never) as client:
            first = await call(client, "generate_application", {"draft_id": DRAFT_ID})
            assert first["status"] == "confirmation_required"
            done = await call(client, "generate_application",
                              {"draft_id": DRAFT_ID, "confirmation_token": first["confirmation_token"]})
        assert done["status"] == "done" and len(fake_api.calls(COMMIT)) == 1


async def _wait_for_run(client, run_id):
    with anyio.fail_after(2):
        while True:
            run = (await call(client, "get_pipeline_run", {"run_id": run_id}))["runs"][0]
            if run["status"] != "running":
                return run
            await anyio.sleep(0.01)


class TestPipelinePhases:
    async def test_confirmed_phase_runs_in_background(self, make_client, fake_api):
        fake_api.routes["POST /score"] = {"scored": 3, "queued": 1}
        async with make_client() as client:
            preview = await call(client, "run_pipeline_phase", {"phase": "score"})
            assert preview["preview"]["details"] == {"Jobs currently 'new'": 4}
            started = await call(client, "run_pipeline_phase",
                                 {"phase": "score", "confirmation_token": preview["confirmation_token"]})
            assert started["status"] == "done" and started["result"]["status"] == "running"
            run = await _wait_for_run(client, started["result"]["run_id"])
            assert (run["status"], run["result"]) == ("succeeded", {"scored": 3, "queued": 1})
            assert len((await call(client, "get_pipeline_run"))["runs"]) == 1

    async def test_busy_phase_fails_with_server_message(self, make_client, fake_api):
        fake_api.routes["POST /deliver"] = (409, {"detail": "Pipeline phase 'deliver' is already running"})
        async with make_client() as client:
            token = (await call(client, "run_pipeline_phase", {"phase": "deliver"}))["confirmation_token"]
            started = await call(client, "run_pipeline_phase", {"phase": "deliver", "confirmation_token": token})
            run = await _wait_for_run(client, started["result"]["run_id"])
        assert run["status"] == "failed" and "already running" in run["error"]

    async def test_second_start_while_running_is_refused(self, make_client, fake_api):
        release = anyio.Event()

        async def slow(request):
            await release.wait()
            return httpx2.Response(200, json={"new_jobs": 0})
        fake_api.routes["POST /scrape"] = slow
        async with make_client() as client:
            for attempt in range(2):
                token = (await call(client, "run_pipeline_phase", {"phase": "scrape"}))["confirmation_token"]
                args = {"phase": "scrape", "confirmation_token": token}
                if attempt == 0:
                    run_id = (await call(client, "run_pipeline_phase", args))["result"]["run_id"]
                else:
                    assert run_id in await call_error(client, "run_pipeline_phase", args)
            release.set()
            assert (await _wait_for_run(client, run_id))["status"] == "succeeded"

    async def test_unknown_phase_and_run(self, make_client):
        async with make_client() as client:
            await call_error(client, "run_pipeline_phase", {"phase": "drop_tables"})
            assert "Unknown run_id" in await call_error(client, "get_pipeline_run", {"run_id": "nope"})


class TestForms:
    async def test_context(self, make_client, fake_api):
        fake_api.routes["GET /applications/a1/form"] = FORM_CONTEXT
        async with make_client() as client:
            out = await call(client, "get_form_context", {"application_id": "a1", "refresh": True})
        assert fake_api.calls("GET /applications/a1/form")[0].url.params["refresh"] == "true"
        assert out["fields"][0]["options"] == ["C1", "B2", "B1"] and out["salary_info"] == "€50K – €60K"
        assert "salary" in out["next_step"] and "record_form_answers" in out["next_step"]

    async def test_record_answers(self, make_client, fake_api):
        fake_api.routes["POST /applications/a1/form/answers"] = FORM_PLAN
        async with make_client() as client:
            out = await call(client, "record_form_answers", {"application_id": "a1", "answers": [
                {"key": "f-german", "value": "B1"},
                {"key": "f-salary", "value": "62000", "policy": "if_required", "reasoning": "Munich market",
                 "sources": ["https://www.levels.fyi"]}]})
        sent = body(fake_api.calls("POST /applications/a1/form/answers")[0])
        assert sent["revise"] is False and sent["answers"][1]["policy"] == "if_required"
        assert out["left_empty"][0]["prepared"] == "62000" and "Fill & open" in out["next_step"]

    @pytest.mark.parametrize("status,detail", [
        (409, "This application's form is already answered; answers are only replaced with revise=true"),
        (422, "Fix these answers: 'German': value must be one of ['C1', 'B2', 'B1']"),
    ])
    async def test_problems_reach_claude(self, make_client, fake_api, status, detail):
        fake_api.routes["POST /applications/a1/form/answers"] = (status, {"detail": detail})
        async with make_client() as client:
            text = await call_error(client, "record_form_answers",
                                    {"application_id": "a1", "answers": [{"key": "f-german", "value": "A1"}]})
        assert detail.split(":")[0] in text
