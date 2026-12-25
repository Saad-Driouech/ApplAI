"""Shared fixtures: a fake ApplAI API (httpx2.MockTransport), a fake job_applications tree, an in-memory client."""
from __future__ import annotations

import inspect
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client

from applai_mcp.config import Settings
from applai_mcp.server import create_server

JD = "We are hiring an AI Engineer to build LLM agents in Python and ship them to customers. " * 3


def job(**overrides: Any) -> dict:
    base = {"id": "j1", "source": "arbeitnow", "title": "AI Engineer", "company": "Acme", "city": "Berlin",
            "country": "DE", "source_url": "https://jobs.example.com/1", "posted_at": None,
            "scraped_at": "2026-10-20T10:00:00+00:00", "score": 8.0, "score_reasoning": "good", "status": "queued",
            "skip_reason": None, "last_error": None, "application_id": None, "user_decision": None,
            "decision_at": None}
    return {**base, **overrides}


def resolve_response(**overrides: Any) -> dict:
    base = {"job": {"title": "AI Engineer", "company": "Acme", "country": "DE", "city": "",
                    "source_url": "", "description_chars": len(JD)},
            "description": JD, "location": "DE", "passes_keyword_filter": True, "passes_title_filter": True,
            "duplicates": [], "sanitizer_flags": []}
    return {**base, **overrides}


SCORING_CONTEXT = {"rubric": "## Scoring Rubric\n  9-10: ...", "profile": "Profile: LLM agents",
                   "learned_preferences": "", "threshold": 6.0, "target_countries": ["DE", "NL"]}
DRAFT_ID = "0b6c2a1e-5f3d-4c8b-9a7e-1d2f3a4b5c6d"


def draft(**overrides: Any) -> dict:
    base = {"draft_id": DRAFT_ID, "job_id": "j1", "title": "AI Engineer", "company": "Acme", "country": "DE",
            "city": "Berlin", "score": 8.0, "score_reasoning": "good", "cv_template": "default", "cv_pages": 1,
            "cover_letter_pages": 1, "warnings": [], "committed": False}
    return {**base, **overrides}


COMMITTED = {"job_id": "j1", "application_id": DRAFT_ID, "status": "ready", "score": 8.0,
             "cv_path": f"/w/.pending/{DRAFT_ID}/cv.pdf", "cover_letter_path": f"/w/.pending/{DRAFT_ID}/cover_letter.pdf",
             "approved_dir": "germany/Acme/AI_Engineer"}
COMMIT = f"POST /drafts/{DRAFT_ID}/commit"


def application(**overrides: Any) -> dict:
    base = {"application_id": "a1", "job_id": "m1", "company": "SAP", "title": "Forward Deployed AI Engineer",
            "city": None, "country": "DE", "source": "manual", "source_url": None, "pipeline_status": "approved",
            "score": None, "app_status": "applied", "applied_at": "2026-09-16", "applied_at_estimated": False,
            "status_changed_at": "2026-09-16", "priority": None,
            "folder_path": "germany/SAP/Forward_Deployed_AI_Engineer", "last_activity": "2026-09-16"}
    return {**base, **overrides}


def with_history(**overrides: Any) -> dict:
    return {**application(), "description": "Stored JD",
            "events": [{"status": "applied", "changed_at": "2026-09-16", "origin": "user", "note": None}], **overrides}


def match(title_similarity: float | None = 1.0, **overrides: Any) -> dict:
    return {"application": application(**overrides), "company_similarity": 1.0, "title_similarity": title_similarity}


def watched(**overrides: Any) -> dict:
    base = {"id": 1, "name": "Helsing", "ats": "greenhouse", "slug": "helsing", "careers_url": None, "active": True,
            "added_at": "2026-11-25T10:00:00+00:00", "last_checked_at": None, "last_job_count": None,
            "last_relevant_count": None, "last_error": None}
    return {**base, **overrides}


def candidate(**overrides: Any) -> dict:
    base = {"ats": "greenhouse", "slug": "helsing", "found_by": "page", "job_count": 176,
            "sample_titles": ["AI Research Engineer", "Deployed AI Engineer"], "error": None}
    return {**base, **overrides}


GERMAN = {"key": "f-german", "label": "What is your proficiency in German?", "type": "select", "required": True,
          "options": ["C1", "B2", "B1"], "description": ""}
FORM_CONTEXT = {
    "application_id": "a1", "job_id": "j1", "company": "Tacto", "title": "Builder", "city": "Munich", "country": "DE",
    "score": 3.0, "score_reasoning": "Internship", "description": JD, "salary_info": "€50K – €60K", "ats": "ashby",
    "apply_url": "https://jobs.ashbyhq.com/tacto/x/application", "fields": [GERMAN],
    "defaults": [{"key": "_systemfield_name", "value": "Jane Doe", "policy": "always", "reasoning": "From the profile",
                  "sources": [], "source": "profile"}],
    "answers": [], "profile": "Profile: German B1", "rules": "Answer every question", "unavailable": None,
}
FORM_PLAN = {"application_id": "a1", "missing": [], "by_hand": [],
             "fill": [{"key": "f-german", "label": GERMAN["label"], "type": "select", "required": True, "value": "B1"}],
             "left_empty": [{"key": "f-salary", "label": "Salary expectations", "type": "text", "required": False,
                             "prepared": "62000", "reasoning": "Munich market"}]}


class FakeApi:
    """Routes '<METHOD> <path>' to a JSON body, a (status, body) tuple, or a callable(request)."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {
            "GET /stats": {"jobs": {"new": 4, "queued": 1, "ready": 2, "approved": 1},
                           "by_application_status": {"applied": 3, "rejected": 2}},
            "GET /applications": {"count": 0, "applications": []},
            "GET /applications/similar": {"matches": []},
            "GET /applications/unregistered-folders": {"count": 0, "folders": []},
            "GET /feedback": {"total_decisions": 4, "overall_approval_rate": 0.5, "current_threshold": 6.0,
                              "recommended_threshold": 6.5, "recommendation": "Raise slightly"},
            "GET /jobs": {"count": 0, "jobs": []},
            "GET /jobs/duplicates": {"dedup_key": "acme|ai engineer", "matches": []},
            "POST /jobs/resolve": resolve_response(),
            "GET /scoring/context": SCORING_CONTEXT,
        }
        self.requests: list[httpx2.Request] = []

    def calls(self, route: str) -> list[httpx2.Request]:
        method, path = route.split(" ", 1)
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        route = self.routes.get(f"{request.method} {request.url.path}")
        if route is None:
            return httpx2.Response(404, json={"detail": "Not Found"})
        if callable(route):
            route = route(request)
        if inspect.isawaitable(route) or isinstance(route, httpx2.Response):
            return route
        status, body = route if isinstance(route, tuple) else (200, route)
        return httpx2.Response(status, json=body)


def body(request: httpx2.Request) -> dict:
    return json.loads(request.content)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake_api() -> FakeApi:
    return FakeApi()


def write(root: Path, rel: str, text: str = "x", mtime: float | None = None) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def apps_dir(tmp_path: Path) -> Path:
    root = tmp_path / "job_applications"
    write(root, "germany/SAP/Forward_Deployed_AI_Engineer/JD.txt",
          "Company: SAP\nNOTE (2026-09-16): apply via referral\nAbout the role...")
    write(root, "germany/SAP/Forward_Deployed_AI_Engineer/Saad_Driouech_SAP_CV.pdf")
    write(root, "germany/Lio/Forward_Deployed_Engineer/JD.txt")
    write(root, "germany/Lio/Forward_Deployed_Engineer/Saad_Driouech_Lio_CV.tex")
    write(root, "germany/Lio/Forward_Deployed_Engineer/Lio_Call_Prep.md", "# Prep")
    write(root, "germany/Lio/Forward_Deployed_Engineer/Lio_Call_Prep.pdf")
    return root


@pytest.fixture
def settings(apps_dir: Path) -> Settings:
    return Settings(applai_api_url="http://applai.test", applai_api_key="test-key",  # pragma: allowlist secret
                    applai_applications_dir=apps_dir, _env_file=None)


@pytest.fixture
def make_client(settings: Settings, fake_api: FakeApi) -> Callable[..., Client]:
    def make(**client_kwargs: Any) -> Client:
        server = create_server(settings, transport=httpx2.MockTransport(fake_api.handler))
        return Client(server, **client_kwargs)
    return make


async def call(client: Client, tool: str, args: dict | None = None) -> dict:
    """Call a tool and return its structured content, failing on tool errors."""
    result = await client.call_tool(tool, args or {})
    assert not result.is_error, result.content
    return result.structured_content


async def call_error(client: Client, tool: str, args: dict | None = None) -> str:
    result = await client.call_tool(tool, args or {})
    assert result.is_error, result.structured_content
    return result.content[0].text
