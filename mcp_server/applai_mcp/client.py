"""Async client for the ApplAI FastAPI service."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx2

from applai_mcp import errors
from applai_mcp.config import Settings
from applai_mcp.models import (
    ApplicationMatch,
    ApplicationSummary,
    ApplicationWithHistory,
    BoardCandidate,
    Draft,
    FormContext,
    FormPlan,
    GenerateResult,
    GenerationContext,
    IngestOutcome,
    JobDetail,
    JobSummary,
    JobToScore,
    PrefilterResult,
    RegisterResult,
    ResolvedPosting,
    ScoreOutcome,
    ScoringContext,
    StatusResult,
    WatchedCompany,
    WatchResult,
)

PHASES = ("scrape", "score", "generate", "deliver")


class ApplAIClient:
    def __init__(self, settings: Settings, transport: httpx2.AsyncBaseTransport | None = None):
        self._settings = settings
        self._base_url = str(settings.applai_api_url).rstrip("/")
        self._http = httpx2.AsyncClient(
            base_url=self._base_url,
            headers={"X-API-Key": settings.applai_api_key.get_secret_value()},
            timeout=settings.request_timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, *, timeout: float | None = None, **kwargs: Any) -> Any:
        timeout = timeout or self._settings.request_timeout_seconds
        try:
            resp = await self._http.request(method, path, timeout=timeout, **kwargs)
        except httpx2.RequestError as exc:
            raise errors.from_transport(exc, self._base_url, timeout) from exc
        if resp.status_code >= 400:
            raise errors.from_response(resp)
        return resp.json()

    async def resolve_job(self, payload: dict[str, Any]) -> ResolvedPosting:
        return ResolvedPosting.model_validate(await self._request("POST", "/jobs/resolve", json=payload))

    async def ingest(self, jobs: list[dict[str, Any]]) -> list[IngestOutcome]:
        # Fetches each URL in turn
        data = await self._request("POST", "/jobs/ingest", json={"jobs": jobs},
                                   timeout=self._settings.generate_timeout_seconds)
        return [IngestOutcome.model_validate(r) for r in data["results"]]

    async def scoring_context(self) -> ScoringContext:
        return ScoringContext.model_validate(await self._request("GET", "/scoring/context"))

    async def prefilter(self) -> PrefilterResult:
        return PrefilterResult.model_validate(await self._request("POST", "/jobs/prefilter"))

    async def jobs_to_score(self, limit: int) -> list[JobToScore]:
        data = await self._request("GET", "/jobs/to-score", params={"limit": limit})
        return [JobToScore.model_validate(j) for j in data["jobs"]]

    async def record_scores(self, scores: list[dict[str, Any]]) -> list[ScoreOutcome]:
        data = await self._request("POST", "/jobs/scores", json={"scores": scores})
        return [ScoreOutcome.model_validate(r) for r in data["results"]]

    async def generation_context(self, job_id: str | None, cv_template: str | None) -> GenerationContext:
        params = {k: v for k, v in (("job_id", job_id), ("cv_template", cv_template)) if v}
        return GenerationContext.model_validate(await self._request("GET", "/generation/context", params=params))

    async def create_draft(self, payload: dict[str, Any]) -> Draft:
        # Compiling two documents with pdflatex takes longer than a read
        data = await self._request("POST", "/drafts", json=payload, timeout=self._settings.generate_timeout_seconds)
        return Draft.model_validate(data)

    async def get_draft(self, draft_id: str) -> Draft:
        return Draft.model_validate(await self._request("GET", f"/drafts/{quote(draft_id, safe='')}"))

    async def commit_draft(self, draft_id: str) -> GenerateResult:
        return GenerateResult.model_validate(
            await self._request("POST", f"/drafts/{quote(draft_id, safe='')}/commit"))

    async def form_context(self, application_id: str, refresh: bool = False) -> FormContext:
        # Reading the form from the ATS the first time is a network call on ApplAI's side
        data = await self._request("GET", f"/applications/{quote(application_id, safe='')}/form",
                                   params={"refresh": "true"} if refresh else None,
                                   timeout=self._settings.generate_timeout_seconds)
        return FormContext.model_validate(data)

    async def record_form_answers(self, application_id: str, payload: dict[str, Any]) -> FormPlan:
        return FormPlan.model_validate(
            await self._request("POST", f"/applications/{quote(application_id, safe='')}/form/answers", json=payload))

    async def get_job(self, job_id: str, clean: bool = False) -> JobDetail:
        params = {"clean": "true"} if clean else None
        return JobDetail.model_validate(await self._request("GET", f"/jobs/{quote(job_id, safe='')}", params=params))

    async def list_jobs(self, **filters: Any) -> list[JobSummary]:
        params = {k: v for k, v in filters.items() if v is not None}
        data = await self._request("GET", "/jobs", params=params)
        return [JobSummary.model_validate(j) for j in data["jobs"]]

    async def duplicates(self, company: str, title: str) -> list[JobSummary]:
        data = await self._request("GET", "/jobs/duplicates", params={"company": company, "title": title})
        return [JobSummary.model_validate(j) for j in data["matches"]]

    async def stats(self) -> dict[str, dict[str, int]]:
        """Counts under 'jobs' (pipeline status) and 'by_application_status'."""
        return await self._request("GET", "/stats")

    async def list_applications(self, **filters: Any) -> list[ApplicationSummary]:
        params = {k: v for k, v in filters.items() if v is not None}
        data = await self._request("GET", "/applications", params=params)
        return [ApplicationSummary.model_validate(a) for a in data["applications"]]

    async def get_application(self, application_id: str) -> ApplicationWithHistory:
        return ApplicationWithHistory.model_validate(
            await self._request("GET", f"/applications/{quote(application_id, safe='')}"))

    async def similar_applications(self, company: str, title: str | None = None) -> list[ApplicationMatch]:
        params = {k: v for k, v in (("company", company), ("title", title)) if v}
        data = await self._request("GET", "/applications/similar", params=params)
        return [ApplicationMatch.model_validate(m) for m in data["matches"]]

    async def unregistered_folders(self) -> list[str]:
        return [f["path"] for f in (await self._request("GET", "/applications/unregistered-folders"))["folders"]]

    async def register_application(self, payload: dict[str, Any]) -> RegisterResult:
        return RegisterResult.model_validate(await self._request("POST", "/applications", json=payload))

    async def set_application_status(self, application_id: str, payload: dict[str, Any]) -> StatusResult:
        return StatusResult.model_validate(await self._request(
            "POST", f"/applications/{quote(application_id, safe='')}/status", json=payload))

    async def feedback(self) -> dict[str, Any]:
        return await self._request("GET", "/feedback")

    async def detect_board(self, name: str, careers_url: str | None) -> list[BoardCandidate]:
        payload = {k: v for k, v in (("name", name), ("careers_url", careers_url)) if v}
        # Reads the careers page and probes several ATS boards
        data = await self._request("POST", "/watchlist/detect", json=payload, timeout=self._settings.generate_timeout_seconds)
        return [BoardCandidate.model_validate(c) for c in data["candidates"]]

    async def watch(self, payload: dict[str, Any]) -> WatchResult:
        return WatchResult.model_validate(await self._request("POST", "/watchlist", json=payload))

    async def watchlist(self, include_inactive: bool = False) -> list[WatchedCompany]:
        params = {"include_inactive": "true"} if include_inactive else None
        data = await self._request("GET", "/watchlist", params=params)
        return [WatchedCompany.model_validate(c) for c in data["companies"]]

    async def unwatch(self, company_id: int) -> WatchedCompany:
        return WatchedCompany.model_validate(await self._request("DELETE", f"/watchlist/{int(company_id)}"))

    async def run_phase(self, phase: str) -> dict[str, Any]:
        if phase not in PHASES:
            raise ValueError(f"Unknown phase {phase!r}")
        return await self._request("POST", f"/{phase}", timeout=self._settings.phase_timeout_seconds)
