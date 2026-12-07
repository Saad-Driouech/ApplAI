"""Applications (what was sent and what happened since), pipeline jobs and search statistics."""
from __future__ import annotations

from datetime import date
from typing import Annotated, Optional

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from applai_mcp.concurrency import degrade, gather
from applai_mcp.models import (
    ApplicationId,
    ApplicationList,
    AppStatus,
    Company,
    Country,
    JdText,
    JobId,
    JobList,
    JobUrl,
    PipelineStatus,
    Priority,
    RegisterResult,
    Stats,
    StatusResult,
    Title,
)
from applai_mcp.state import state
from applai_mcp.tools.batch import STORE
from applai_mcp.tools.scoring import READ_ONLY

CompanyFilter = Annotated[Optional[str], Field(min_length=1, max_length=150, description="Case-insensitive substring")]
Limit = Annotated[int, Field(ge=1, le=200)]
Note = Annotated[Optional[str], Field(max_length=2000, description="Short note kept in the status history")]


def _iso(day: Optional[date]) -> Optional[str]:
    return day.isoformat() if day else None


def register(server: MCPServer) -> None:
    @server.tool(annotations=READ_ONLY)
    async def list_applications(
        ctx: Context,
        app_status: Optional[AppStatus] = None,
        priority: Optional[Priority] = None,
        country: Optional[Country] = None,
        company: CompanyFilter = None,
        since: Annotated[Optional[date], Field(description="Only applications active on or after this date")] = None,
        include_unsent: Annotated[bool, Field(description="Also list applications prepared but not sent yet")] = False,
        limit: Limit = 50,
    ) -> ApplicationList:
        """
        List the user's job applications with their status, most recent activity first. Covers every
        application: ApplAI's, hand-prepared ones and those sent through LinkedIn or agencies.
        For jobs that have no documents yet, use list_jobs.
        """
        found = await state(ctx).api.list_applications(
            app_status=app_status, priority=priority, country=country.upper() if country else None, company=company,
            since=_iso(since), include_unsent="true" if include_unsent else None, limit=limit + 1)
        return ApplicationList(count=min(len(found), limit), truncated=len(found) > limit, applications=found[:limit])

    @server.tool(annotations=READ_ONLY)
    async def list_jobs(
        ctx: Context,
        status: Annotated[PipelineStatus, Field(description="Pipeline status, e.g. queued = waiting for documents")],
        country: Optional[Country] = None,
        company: CompanyFilter = None,
        since: Annotated[Optional[date], Field(description="Only jobs scraped on or after this date")] = None,
        min_score: Annotated[Optional[float], Field(ge=0, le=10)] = None,
        limit: Limit = 50,
    ) -> JobList:
        """List jobs in the ApplAI pipeline by status, newest first."""
        found = await state(ctx).api.list_jobs(
            status=status, country=country.upper() if country else None, company=company, since=_iso(since),
            min_score=min_score, limit=limit + 1)
        return JobList(count=min(len(found), limit), truncated=len(found) > limit, jobs=found[:limit])

    @server.tool(annotations=STORE)
    async def register_application(
        ctx: Context,
        job_id: Optional[JobId] = None,
        company: Optional[Company] = None,
        title: Optional[Title] = None,
        country: Optional[Country] = None,
        city: Annotated[Optional[str], Field(max_length=100)] = None,
        folder_path: Annotated[Optional[str], Field(
            max_length=300, description="Documents folder under job_applications/: <country>/<Company>/<Role>")] = None,
        source_url: Optional[JobUrl] = None,
        jd_text: Optional[JdText] = None,
        status: Annotated[Optional[AppStatus], Field(description="null = prepared but not sent yet")] = "applied",
        applied_at: Annotated[Optional[date], Field(description="When it was sent; default today")] = None,
        priority: Optional[Priority] = None,
        note: Note = None,
    ) -> RegisterResult:
        """
        Record an application in ApplAI: one the user sent themselves (pass job_id if ApplAI has the job),
        or a hand-prepared one (company, title, country, folder_path). Use it only for applications the
        user told you about or the Gmail status check (automation/status_check.md) finds. Scraped copies of
        the same job are skipped from then on. Applying again after a rejection adds a second application;
        registering an older one again changes nothing.
        """
        if not job_id and not (company and title and country):
            raise ToolError("Provide job_id, or company, title and country")
        payload = {
            "job_id": job_id, "company": company, "title": title, "country": country.upper() if country else None,
            "city": city, "folder_path": folder_path, "source_url": source_url, "jd_text": jd_text,
            "applied_at": _iso(applied_at), "priority": priority, "note": note,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        payload["status"] = status
        return await state(ctx).api.register_application(payload)

    @server.tool(annotations=STORE)
    async def update_application_status(
        ctx: Context,
        application_id: ApplicationId,
        status: AppStatus,
        changed_at: Annotated[Optional[date], Field(description="When it changed; default today")] = None,
        note: Note = None,
        priority: Optional[Priority] = None,
    ) -> StatusResult:
        """
        Record what happened to an application (interview, offer, rejection...). Only after the user
        said so or confirmed it, never from an email alone, unless the user started the Gmail status check
        (automation/status_check.md). With several applications to one company, ask which one.
        Repeating the current status changes nothing except the priority.
        """
        payload = {"status": status, "changed_at": _iso(changed_at), "note": note, "priority": priority}
        return await state(ctx).api.set_application_status(
            application_id, {k: v for k, v in payload.items() if v is not None})

    @server.tool(annotations=READ_ONLY)
    async def get_stats(ctx: Context) -> Stats:
        """
        Overview of the job search: applications by status, pipeline jobs by status, approval rate and
        threshold advice from past decisions, and recent application folders that are not registered.
        """
        s = state(ctx)
        warnings: list[str] = []
        counts, feedback, unregistered = await gather(
            s.api.stats, s.api.feedback, degrade(s.api.unregistered_folders, warnings, []))
        decisions = feedback.get("total_decisions")
        return Stats(
            application_status_counts=counts["by_application_status"],
            pipeline_status_counts=counts["jobs"],
            approval_rate=feedback.get("overall_approval_rate") if decisions else None,
            decisions=decisions,
            current_threshold=feedback.get("current_threshold"),
            recommended_threshold=feedback.get("recommended_threshold"),
            threshold_recommendation=feedback.get("recommendation"),
            unregistered_folders=unregistered,
            warnings=warnings,
        )
