"""Read-only tools: everything Claude needs to score a job against the profile, and duplicate checks."""
from __future__ import annotations

from typing import Optional

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from applai_mcp.models import (
    ApplicationMatch,
    Company,
    Country,
    DuplicateCheck,
    JdText,
    JobId,
    JobUrl,
    ScoringContextResult,
    Title,
)
from applai_mcp.concurrency import gather
from applai_mcp.state import state

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# May fetch a public URL
READ_ONLY_OPEN = ToolAnnotations(read_only_hint=True, open_world_hint=True)
SAME_ROLE_SIMILARITY = 0.6


def job_payload(jd_text: Optional[str], url: Optional[str], title: Optional[str], company: Optional[str],
                country: Optional[str], city: Optional[str] = None) -> dict:
    if not (jd_text or url):
        raise ToolError("Provide jd_text, url or both")
    payload = {"description": jd_text or "", "url": url, "title": title or "", "company": company or "",
               "country": (country or "").upper(), "city": city or ""}
    return {k: v for k, v in payload.items() if v}


def describe(match: ApplicationMatch) -> str:
    """'AI Engineer: rejected, applied 2026-06-16'."""
    app = match.application
    status = app.app_status or "not sent yet"
    if app.applied_at:
        day = app.applied_at[:10]
        status = f"applied {day}" if status == "applied" else f"{status}, applied {day}"
    return f"{app.title}: {status}"


def register(server: MCPServer) -> None:
    @server.tool(annotations=READ_ONLY_OPEN)
    async def get_scoring_context(
        ctx: Context,
        jd_text: Optional[JdText] = None,
        url: Optional[JobUrl] = None,
        job_id: Optional[JobId] = None,
        title: Optional[Title] = None,
        company: Optional[Company] = None,
        country: Optional[Country] = None,
        city: Optional[str] = None,
    ) -> ScoringContextResult:
        """
        Everything needed to score a job against the candidate profile yourself: the sanitized posting,
        the scoring rubric, the profile, learned preferences and the threshold, plus pipeline duplicates
        and the user's applications to the same company. Give a pipeline job_id, or a posting as a public
        https url, its text (jd_text), or both (the text is used, not fetched). Nothing is stored.
        """
        if bool(job_id) == bool(jd_text or url):
            raise ToolError("Provide exactly one of job_id or a posting (jd_text, url or both)")
        s = state(ctx)
        posting = job = None
        if job_id:
            job, context = await gather(lambda: s.api.get_job(job_id, clean=True), s.api.scoring_context)
            company, title = job.company, job.title
        else:
            posting, context = await gather(
                lambda: s.api.resolve_job(job_payload(jd_text, url, title, company, country, city)),
                s.api.scoring_context,
            )
            company, title = posting.job.company, posting.job.title
        existing = await s.api.similar_applications(company, title) if company else []
        return ScoringContextResult(posting=posting, job=job, context=context, existing_applications=existing)

    @server.tool(annotations=READ_ONLY)
    async def check_duplicate(ctx: Context, company: Company, title: Title) -> DuplicateCheck:
        """
        Check whether a job was already seen or applied to: exact match in the ApplAI pipeline
        (normalized company + title) and fuzzy match against every application to the company.
        """
        s = state(ctx)
        pipeline, applications = await gather(lambda: s.api.duplicates(company, title),
                                              lambda: s.api.similar_applications(company, title))
        same_role = [m for m in applications if (m.title_similarity or 0) >= SAME_ROLE_SIMILARITY]
        parts = []
        if pipeline:
            parts.append(f"pipeline has {len(pipeline)} matching job(s) "
                         f"(status: {', '.join(sorted({j.status for j in pipeline}))})")
        if same_role:
            parts.append(f"{len(same_role)} application(s) for a similar role "
                         f"({'; '.join(describe(m) for m in same_role[:3])})")
        elif applications:
            parts.append(f"{len(applications)} application(s) to this company but for a different role")
        return DuplicateCheck(
            is_duplicate=bool(pipeline or same_role),
            summary="; ".join(parts) or "No matching pipeline job or application",
            pipeline_matches=pipeline,
            applications=applications,
        )
