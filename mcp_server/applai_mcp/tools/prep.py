"""Full context for one application, shaped for composing with the Gmail and Calendar connectors."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Annotated, Optional

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from applai_mcp.applications_fs import ApplicationFiles, similarity
from applai_mcp.concurrency import gather
from applai_mcp.models import (
    ApplicationDetail,
    ApplicationDocs,
    ApplicationMatch,
    ApplicationSummary,
    ApplicationWithHistory,
    Company,
    JobDetail,
    JobSummary,
    PrepNote,
)
from applai_mcp.state import state
from applai_mcp.tools.scoring import READ_ONLY, SAME_ROLE_SIMILARITY

MAX_APPLICATIONS = 6
MAX_JD_CHARS = 8_000
MAX_NOTE_CHARS = 6_000
MAX_NOTES_PER_APPLICATION = 4
MAX_PIPELINE_JOBS = 5
MAX_PIPELINE_DESCRIPTIONS = 3
READABLE_SUFFIXES = {".md", ".txt"}
GMAIL_TERMS = ("(interview OR application OR applied OR recruiter OR offer OR assessment "
               "OR rejection OR unfortunately)")


def gmail_query(company: str) -> str:
    # "Michael Page (agency)" is stored that way in ApplAI; emails only say "Michael Page"
    name = re.sub(r"\s*\(agency\)", "", re.sub(r'["\\]', "", company), flags=re.IGNORECASE).strip()
    return f'"{name}" {GMAIL_TERMS} newer_than:180d'


def _read(fs: ApplicationFiles, rel_path: str, limit: int) -> tuple[str, bool]:
    text = fs.read_text(rel_path, max_chars=limit + 1)
    return text[:limit], len(text) > limit


def application_docs(fs: ApplicationFiles, app: ApplicationWithHistory, warnings: list[str]) -> ApplicationDocs:
    """The application with its JD and prep notes; unreadable files become warnings."""
    jd = app.description or ""
    jd_text, jd_truncated = jd[:MAX_JD_CHARS], len(jd) > MAX_JD_CHARS
    prep: list[str] = []
    notes: list[PrepNote] = []
    if app.folder_path:
        try:
            prep = fs.prep_files(app.folder_path)
            if fs.has_jd(app.folder_path):
                jd_text, jd_truncated = _read(fs, f"{app.folder_path}/JD.txt", MAX_JD_CHARS)
            for path in [p for p in prep if PurePosixPath(p).suffix.lower() in READABLE_SUFFIXES]:
                if len(notes) == MAX_NOTES_PER_APPLICATION:
                    break
                content, truncated = _read(fs, path, MAX_NOTE_CHARS)
                notes.append(PrepNote(path=path, content=content, truncated=truncated))
        except (ToolError, OSError) as exc:
            warnings.append(f"Could not read the documents of {app.title}: {exc}")
    read = {n.path for n in notes}
    return ApplicationDocs(
        application=ApplicationSummary(**app.model_dump(include=set(ApplicationSummary.model_fields))),
        events=app.events, jd_text=jd_text or None, jd_truncated=jd_truncated, prep_notes=notes,
        other_prep_files=[p for p in prep if p not in read],
    )


def _role_filter(matches: list[ApplicationMatch], role: Optional[str], warnings: list[str]) -> list[ApplicationMatch]:
    if not role:
        return matches
    kept = [m for m in matches if (m.title_similarity or 0) >= SAME_ROLE_SIMILARITY]
    if matches and not kept:
        warnings.append(f"No application matches the role '{role}'; showing all applications to the company")
        return matches
    return kept


def register(server: MCPServer) -> None:
    @server.tool(annotations=READ_ONLY)
    async def get_application(
        ctx: Context,
        company: Company,
        role: Annotated[Optional[str], Field(min_length=1, max_length=200, description="Narrow to one role")] = None,
    ) -> ApplicationDetail:
        """
        Everything ApplAI knows about the user's applications to a company: status history, the job
        description and interview-prep notes, other pipeline jobs there, plus ready-made search queries
        for the Gmail and Google Calendar connectors. Use it for interview prep and status checks.
        """
        s = state(ctx)
        warnings: list[str] = []
        matches, jobs = await gather(lambda: s.api.similar_applications(company, role),
                                     lambda: s.api.list_jobs(company=company, limit=50))
        applied_jobs = {m.application.job_id for m in matches}
        matches = _role_filter(matches, role, warnings)
        if len(matches) > MAX_APPLICATIONS:
            warnings.append(f"Showing {MAX_APPLICATIONS} of {len(matches)} applications; pass role to narrow them down")
        details = await gather(*(
            lambda m=m: s.api.get_application(m.application.application_id) for m in matches[:MAX_APPLICATIONS]))
        applications = await anyio.to_thread.run_sync(
            lambda: [application_docs(s.fs, app, warnings) for app in details])

        others: list[JobSummary] = [j for j in jobs
                                    if j.id not in applied_jobs and similarity(company, j.company) >= 0.85]
        if role:
            others.sort(key=lambda j: similarity(role, j.title), reverse=True)
        pipeline_jobs = [JobDetail(**j.model_dump()) for j in others[:MAX_PIPELINE_JOBS]]
        full = await gather(*(lambda j=j: s.api.get_job(j.id) for j in pipeline_jobs[:MAX_PIPELINE_DESCRIPTIONS]))
        for i, job in enumerate(full):
            pipeline_jobs[i] = job.model_copy(update={"description": (job.description or "")[:MAX_JD_CHARS]})
        return ApplicationDetail(
            company=company, role=role, found=bool(applications or pipeline_jobs), applications=applications,
            pipeline_jobs=pipeline_jobs, gmail_query=gmail_query(company), calendar_query=company, warnings=warnings,
        )
