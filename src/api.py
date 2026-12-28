"""
FastAPI sidecar — exposes pipeline phases as HTTP endpoints for n8n.

Endpoints:
  POST /scrape                — run all scrapers
  POST /score                 — score 'new' jobs via Gemini/Groq
  POST /generate              — generate CV + cover letter for 'queued' jobs
  POST /deliver               — announce ready applications in one Discord message
  POST /discord/interactions  — Discord button interaction webhook
  GET  /health                — liveness check
  GET  /stats                 — pipeline job counts by status and application counts by status
  POST /jobs/score            — score one job (text or URL) without storing it
  POST /jobs/generate         — generate a bundle for one job into .pending/
  GET  /jobs                  — filtered job listing
  GET  /jobs/duplicates       — jobs matching a company + title
  GET  /jobs/{job_id}         — one job with its description and latest application

Claude-authored flow (Claude scores and writes through the MCP server, ApplAI stores and renders):
  POST /jobs/resolve          — fetch/sanitize a posting and report filters and duplicates
  POST /jobs/ingest           — add jobs Claude found (pasted, web search, job alerts) as 'new'
  GET  /scoring/context       — rubric, profile, learned preferences and threshold
  POST /jobs/prefilter        — expire stale jobs and auto-skip 'new' jobs failing a pre-filter
  GET  /jobs/to-score         — 'new' jobs with sanitized descriptions
  POST /jobs/scores           — store Claude's scores (queued or skipped by threshold)
  GET  /generation/context    — CV template, writing rules and profile
  POST /drafts                — render Claude's CV + cover letter into .pending/<draft_id>/
  GET  /drafts/{draft_id}     — a draft's page counts and job
  POST /drafts/{id}/commit    — turn a draft into an application that waits in the dashboard

Company watchlist (public ATS job boards the scrape phase polls):
  POST /watchlist/detect      — find a company's board from its careers URL or name
  POST /watchlist             — watch a board
  GET  /watchlist             — watched companies with their last poll results
  DELETE /watchlist/{id}      — stop watching a board

Applications (application status next to the pipeline status, with dated history):
  POST /applications                      — register an application (existing job or a hand-prepared one)
  POST /applications/{id}/status          — record a status change
  GET  /applications                      — filtered listing
  GET  /applications/similar              — applications to the same company, best role match first
  GET  /applications/unregistered-folders — recent folders that no application points to
  GET  /applications/{id}                 — one application with its history

Dashboard:
  GET  /                                  — the page
  POST /login                             — exchange the API key for a login cookie
  GET  /dashboard                         — waiting applications, interviews, recent changes and counts
  POST /applications/{id}/decision        — dismiss an application that was not sent
  GET  /applications/{id}/documents/{cv|cover_letter} — its PDF

Application forms (Claude answers them; the user's browser fills them; the user submits):
  GET  /applications/{id}/form            — the form's questions, the job, the profile and the answer rules
  POST /applications/{id}/form/answers    — store Claude's answers after checking them
  POST /applications/{id}/fill-link       — the form's link with a token for the browser filler
  GET  /fill/{token}                      — what the filler fills (and /documents/{kind}, /submitted, /fields)
  GET  /userscript/applai-fill.user.js    — the browser filler itself

Without LLM keys, /score, /generate, /jobs/score and /jobs/generate return 503.
All routes except /, /login, /health, /userscript/*, /fill/{token}/* (the token is the credential)
and /discord/interactions (Ed25519-verified) require the X-API-Key header or the login cookie.
"""
from __future__ import annotations

import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from datetime import datetime
from threading import Lock
from typing import Literal, Optional
from urllib.parse import quote, urlsplit

from fastapi import BackgroundTasks, Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

import src.drafts as drafts
import src.forms.service as forms
import src.logger as logger_module
from src.applications import decisions
from src.forms.answers import FORM_RULES, AnswerError
from src.forms.reader import locate
from src.config import get as get_config
import src.database as db
from src.logger import audit, get_logger
from src.api_models import (
    APP_STATUS_PATTERN,
    COUNTRY_PATTERN,
    CV_TEMPLATE_NAME,
    PRIORITY_PATTERN,
    ApplicationEvent,
    ApplicationListResponse,
    ApplicationMatch,
    ApplicationSummary,
    ApplicationWithHistory,
    BoardCandidate,
    DecisionRequest,
    DetectRequest,
    DetectResponse,
    DraftRequest,
    DraftResponse,
    DuplicatesResponse,
    FillData,
    FillDocument,
    FillFieldsReport,
    FillLinkResponse,
    FillSubmittedRequest,
    FormAnswersRequest,
    FormAnswersResponse,
    FormContext,
    GenerateRequest,
    GenerateResponse,
    GenerationContext,
    IngestItem,
    IngestOutcome,
    IngestRequest,
    IngestResponse,
    JobInput,
    JobDetail,
    JobListResponse,
    JobsToScoreResponse,
    JobSummary,
    JobToScore,
    LoginRequest,
    PrefilterResponse,
    RegisterRequest,
    RegisterResponse,
    ResolvedJob,
    ResolveResponse,
    ScoreOutcome,
    ScoreRecord,
    ScoreResponse,
    ScoresRequest,
    ScoresResponse,
    ScoringContext,
    SimilarApplicationsResponse,
    StatusRequest,
    StatusResponse,
    UnregisteredFolder,
    UnregisteredFoldersResponse,
    WatchedCompany,
    WatchlistResponse,
    WatchRequest,
    WatchResponse,
)
from src.documents.cover_letter import CL_RULES, CoverLetterError
from src.documents.cv_generator import CV_RULES, CVGenerationError, CVGenerator
from src.matching.gemini_client import SCORING_RUBRIC, location_text
from src.matching.response_parser import ScoreResult
from src.matching.scorer import (
    MCP_SOURCE,
    apply_score,
    has_ai_keywords,
    is_excluded_title,
    prefilter_new_jobs,
    prefilter_reason,
    title_is_relevant,
)
from src.pipeline import (
    LLMDisabled,
    build_generators,
    cleanup_stale_bundles,
    expire_stale,
    generate_one,
    load_cv_summary,
    phase_deliver,
    phase_generate,
    phase_score,
    phase_scrape,
    resolve_cv_template,
    score_single_job,
)
from src.scrapers import ats
from src.scrapers.single_url import JobFetchError, download, fetch_job_posting, linkedin_job_id
from src.utils.file_manager import PREVIOUS, final_dir, final_filenames, pending_dir, replace_documents
from src.utils.jd_sanitizer import sanitize_jd
from src.utils.locks import PhaseBusy, phase_lock
from src.utils.sanitize import normalize_content, sanitize_job, sanitize_url

log = get_logger(__name__)

app = FastAPI(title="ApplAI API", version="1.0")

_cfg = None
_cfg_lock = Lock()

# Discord signs the timestamp; reject anything older to stop replays
_INTERACTION_MAX_AGE_SECONDS = 300


def _get_cfg():
    global _cfg
    with _cfg_lock:
        if _cfg is None:
            cfg = get_config()
            logger_module.setup(logs_dir=cfg.paths.logs_dir, debug=cfg.debug)
            db.init_db(cfg.paths.db_path).close()
            _cfg = cfg
    return _cfg


_SESSION_COOKIE = "applai_session"
_SESSION_SECONDS = 365 * 24 * 3600


def _same(given: str | None, expected: str) -> bool:
    return bool(given) and secrets.compare_digest(given.encode(), expected.encode())


def _session_value(api_key: str) -> str:
    """Cookie value that proves a login without containing the key; changing the key ends all sessions."""
    return hmac.new(api_key.encode(), b"applai-dashboard-session", hashlib.sha256).hexdigest()


def _expected_key() -> str:
    expected = _get_cfg().api_key
    if not expected:
        raise HTTPException(status_code=503, detail="APPLAI_API_KEY is not configured")
    return expected


def require_api_key(
    x_api_key: str | None = Header(None),
    session: str | None = Cookie(None, alias=_SESSION_COOKIE),
) -> None:
    """The X-API-Key header, or the dashboard's login cookie."""
    expected = _expected_key()
    if not (_same(x_api_key, expected) or _same(session, _session_value(expected))):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


_auth = [Depends(require_api_key)]


# ── Dashboard ─────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard_page():
    """Serve the web dashboard."""
    html_path = Path(__file__).parent / "static" / "index.html"
    return html_path.read_text(encoding="utf-8")


@app.post("/login", status_code=204)
def login(req: LoginRequest, response: Response, x_forwarded_proto: str | None = Header(None)):
    """Exchange the API key for a login cookie, so the browser does not store the key."""
    expected = _expected_key()
    if not _same(req.key, expected):
        raise HTTPException(status_code=401, detail="Wrong API key")
    response.set_cookie(_SESSION_COOKIE, _session_value(expected), max_age=_SESSION_SECONDS,
                        httponly=True, samesite="strict", secure=x_forwarded_proto == "https")


@app.get("/dashboard", dependencies=_auth)
def dashboard():
    """What the dashboard's first page shows, apart from the list of all applications."""
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        waiting = [dict(r) for r in db.list_waiting_applications(conn)]
    for app in waiting:
        app["revised"] = (pending_dir(cfg.paths.working_dir, app["application_id"]) / f"{PREVIOUS}cv.pdf").is_file()
        external_id = app.pop("external_id", "")
        app["form"] = forms.summary(cfg.paths.db_path, app["application_id"])
        # Only ApplAI's own documents can be uploaded; hand-prepared applications are applied to by hand
        app["fillable"] = bool(app["generated_at"]) and (
            app["form"] is not None or locate(app["source"], external_id, app["source_url"]) is not None)
    with db.get_conn(cfg.paths.db_path) as conn:
        active = [dict(r) for status in ("offer", "interviewing")
                  for r in db.list_applications(conn, app_status=status)]
        changes = [dict(r) for r in db.list_recent_status_changes(conn)]
        counts = db.count_by_application_status(conn)
    return {"counts": counts, "waiting": waiting, "active": active, "recent_changes": changes}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/stats", dependencies=_auth)
def stats():
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as count FROM jobs WHERE source != ? GROUP BY status", (db.MANUAL_SOURCE,)
        ).fetchall()
        by_application_status = db.count_by_application_status(conn)
    return {"jobs": {row["status"]: row["count"] for row in rows}, "by_application_status": by_application_status}


@app.get("/feedback", dependencies=_auth)
def feedback():
    """Analyze approval/rejection history, recommend threshold adjustments, and suggest keywords."""
    from src.feedback.analyzer import analyze
    from src.feedback.preferences import build_preference_context, suggest_keyword_additions
    cfg = _get_cfg()
    report = analyze(cfg.paths.db_path, current_threshold=cfg.score_threshold)
    preferences = build_preference_context(cfg.paths.db_path, since=cfg.preferences_since)
    keyword_suggestions = suggest_keyword_additions(cfg.paths.db_path)
    return {
        "total_decisions": report.total_decisions,
        "overall_approval_rate": round(report.overall_approval_rate, 2),
        "approved": report.total_approved,
        "rejected": report.total_rejected,
        "current_threshold": report.current_threshold,
        "recommended_threshold": report.recommended_threshold,
        "recommendation": report.recommendation_reason,
        "bands": [
            {
                "range": b.label,
                "total": b.total,
                "approved": b.approved,
                "rejected": b.rejected,
                "approval_rate": round(b.approval_rate, 2),
            }
            for b in report.bands
        ],
        "learned_preferences": preferences or "Not enough decisions yet",
        "keyword_suggestions": keyword_suggestions,
    }


@app.get("/scrape-runs", dependencies=_auth)
def scrape_runs():
    """Return the last 30 scrape runs for the dashboard."""
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = conn.execute("""
            SELECT source, started_at, finished_at, jobs_found, jobs_new, error
            FROM scrape_runs
            ORDER BY started_at DESC
            LIMIT 30
        """).fetchall()
    return {"runs": [dict(r) for r in rows]}


# ── Single-job routes (used by the MCP server) ───────────────────────────

_JOB_STATUSES = r"^(new|queued|generating|ready|delivered|approved|rejected|skipped|failed)$"
_DONE_STATUSES = {"generating", "ready", "delivered", "approved", "rejected"}


class JobBlocked(ValueError):
    """The job description failed the prompt-injection filter."""


def _resolve_posting(req: JobInput) -> tuple[dict, list[str]]:
    """
    Sanitized job dict from pasted text (with url kept as the posting link) or a fetched URL
    (explicit fields override fetched ones), plus the JD sanitizer flags. Raises JobFetchError or JobBlocked.
    """
    if req.fetches:
        raw = fetch_job_posting(req.url)
    else:
        raw = {"description": req.description, "source_url": req.url or ""}
    for field in ("title", "company", "city", "country"):
        if getattr(req, field):
            raw[field] = getattr(req, field)
    if not raw.get("external_id"):
        key = f"{raw.get('company', '')}|{raw.get('title', '')}|{raw['description']}"
        raw["external_id"] = hashlib.sha256(key.encode()).hexdigest()[:32]
    job = sanitize_job(raw)

    flags = sanitize_jd(job["description"])
    if flags["blocked"]:
        raise JobBlocked(f"Job description blocked by the prompt-injection filter ({', '.join(flags['flags'])})")
    return job, flags["flags"]


def _resolve_job(req: JobInput) -> tuple[dict, list[str]]:
    """_resolve_posting with fetch failures and severe prompt injection as 422."""
    try:
        return _resolve_posting(req)
    except (JobFetchError, JobBlocked) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


_LLM_DISABLED = "The LLM pipeline is disabled (no API key); Claude scores and writes through the MCP server"


def _score(cfg, job: dict):
    if not cfg.scoring_llm_enabled:
        raise HTTPException(status_code=503, detail=_LLM_DISABLED)
    try:
        return score_single_job(cfg, job)
    except Exception as exc:
        log.error("Single-job scoring failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Scoring failed: {type(exc).__name__}: {exc}")


def _duplicates(cfg, company: str, title: str) -> list[JobSummary]:
    if not (company and title):
        return []
    with db.get_conn(cfg.paths.db_path) as conn:
        return [JobSummary(**dict(r)) for r in db.find_by_dedup_key(conn, company, title)]


@app.post("/jobs/score", dependencies=_auth, response_model=ScoreResponse)
def score_job(req: JobInput):
    """Score one job against the profile. Nothing is stored except the LLM usage counter."""
    cfg = _get_cfg()
    job, sanitizer_flags = _resolve_job(req)
    result = _score(cfg, job)
    return ScoreResponse(
        score=result.score,
        threshold=cfg.score_threshold,
        reasoning=result.reasoning,
        must_haves_met=result.must_haves_met,
        gaps=result.gaps,
        is_job_posting=result.is_job_posting,
        passes_keyword_filter=has_ai_keywords(job["title"], job["description"]),
        passes_title_filter=not is_excluded_title(job["title"]),
        job=_resolved(job),
        duplicates=_duplicates(cfg, job["company"], job["title"]),
        sanitizer_flags=sanitizer_flags,
    )


def _resolved(job: dict) -> ResolvedJob:
    return ResolvedJob(
        title=job["title"], company=job["company"], country=job["country"], city=job["city"],
        source_url=job["source_url"], description_chars=len(job["description"]),
    )


def _check_existing(cfg, job_id: str) -> dict:
    """The job row, if documents can still be generated for it (404/409 otherwise)."""
    with db.get_conn(cfg.paths.db_path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    job = dict(row)
    if job["status"] in _DONE_STATUSES:
        raise HTTPException(status_code=409, detail=f"Job {job_id} already has documents (status '{job['status']}')")
    if job["skip_reason"] == "duplicate":
        originals = _duplicates(cfg, job["company"], job["title"])
        raise HTTPException(status_code=409, detail={
            "message": f"Job {job_id} is a duplicate; generate for the original instead",
            "existing_job_id": originals[0].id if originals else None,
        })
    return job


def _queue_existing(cfg, job_id: str, claude_score: Optional[ScoreResult] = None) -> dict:
    """Queue an existing job for documents, scoring it first (with *claude_score* if given) when unscored."""
    job = _check_existing(cfg, job_id)
    if job["score"] is None:
        # Hold the score lock so a concurrent phase_score cannot re-score this row
        with phase_lock(cfg.paths.db_path.parent, "score"):
            result = claude_score or _score(cfg, job)
            with db.get_conn(cfg.paths.db_path) as conn:
                db.update_score(conn, job_id, result.score, result.reasoning, new_status="queued")
    else:
        with db.get_conn(cfg.paths.db_path) as conn:
            db.complete_stage(conn, job_id, "queued")

    with db.get_conn(cfg.paths.db_path) as conn:
        return dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


def _reject_existing(conn, job: dict) -> None:
    originals = db.find_by_dedup_key(conn, job["company"], job["title"], country=job["country"])
    if originals or db.job_exists(conn, MCP_SOURCE, job["external_id"]):
        raise HTTPException(status_code=409, detail={
            "message": "This job already exists; pass its job_id to generate for it",
            "existing_job_id": originals[0]["id"] if originals else job["id"],
        })


def _resolve_new(cfg, req: JobInput) -> dict:
    """A new job ready to insert with source 'mcp' (422 for missing fields, 409 if it already exists)."""
    from src.scrapers.base import _job_id

    job, _ = _resolve_job(req)
    if not (job["title"] and job["company"]):
        raise HTTPException(status_code=422, detail="'title' and 'company' are required to generate documents")
    if not re.fullmatch(COUNTRY_PATTERN, job["country"]):
        raise HTTPException(status_code=422, detail="'country' must be an ISO alpha-2 code or REMOTE")
    job.update(id=_job_id(MCP_SOURCE, job["external_id"]), source=MCP_SOURCE)
    with db.get_conn(cfg.paths.db_path) as conn:
        _reject_existing(conn, job)
    return job


def _insert_new(cfg, job: dict, result: ScoreResult) -> dict:
    """Insert a resolved new job already scored, as 'queued'."""
    with db.get_conn(cfg.paths.db_path) as conn:
        if not db.upsert_job(conn, job):
            _reject_existing(conn, job)
        db.update_score(conn, job["id"], result.score, result.reasoning, new_status="queued")
        return dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone())


def _queue_new(cfg, req: JobInput) -> dict:
    job = _resolve_new(cfg, req)  # before spending an LLM call
    # Score before inserting so the row is never visible to phase_score as 'new'
    return _insert_new(cfg, job, _score(cfg, job))


def _ingest_one(cfg, index: int, item: IngestItem, skip_linkedin: bool) -> IngestOutcome:
    from src.scrapers.base import _job_id

    if skip_linkedin and item.fetches and linkedin_job_id(item.url):
        return IngestOutcome(index=index, status="needs_text", title=item.title, company=item.company,
                             reason="Not tried: LinkedIn refused an earlier job in this batch (likely rate-limited); "
                                    "find the employer's own posting or paste the job description text")
    try:
        job, _ = _resolve_posting(item)
    except JobFetchError as exc:
        return IngestOutcome(index=index, status="needs_text", title=item.title, company=item.company, reason=str(exc))
    except JobBlocked as exc:
        return IngestOutcome(index=index, status="rejected", title=item.title, company=item.company, reason=str(exc))
    outcome = IngestOutcome(index=index, status="rejected", title=job["title"], company=job["company"])
    if not (job["title"] and job["company"]):
        return outcome.model_copy(update={"reason": "'title' and 'company' are required"})
    if not re.fullmatch(COUNTRY_PATTERN, job["country"]):
        return outcome.model_copy(update={"reason": "'country' must be an ISO alpha-2 code or REMOTE"})

    job.update(id=_job_id(MCP_SOURCE, job["external_id"]), source=MCP_SOURCE)
    with db.get_conn(cfg.paths.db_path) as conn:
        originals = db.find_by_dedup_key(conn, job["company"], job["title"], country=job["country"])
        if originals or db.job_exists(conn, MCP_SOURCE, job["external_id"]):
            return outcome.model_copy(update={"status": "duplicate",
                                              "existing_job_id": originals[0]["id"] if originals else job["id"]})
        skip = prefilter_reason(job, cfg.allowed_countries)
        if skip and not item.keep:
            return outcome.model_copy(update={"status": "filtered", "reason": skip[1]})
        db.upsert_job(conn, job)
    return outcome.model_copy(update={"status": "inserted", "job_id": job["id"]})


@app.post("/jobs/ingest", dependencies=_auth, response_model=IngestResponse)
def ingest_jobs(req: IngestRequest):
    """
    Add jobs found outside the scrapers as 'new', for scoring with the scraped ones. Each job is
    resolved, de-duplicated and pre-filtered on its own; one bad job does not fail the batch.
    """
    cfg = _get_cfg()
    results: list[IngestOutcome] = []
    linkedin_limited = False
    for index, item in enumerate(req.jobs):
        outcome = _ingest_one(cfg, index, item, skip_linkedin=linkedin_limited)
        # After one rate-limited LinkedIn request, more would only extend the block
        linkedin_limited |= outcome.status == "needs_text" and bool(item.url and linkedin_job_id(item.url))
        results.append(outcome)
    inserted = sum(r.status == "inserted" for r in results)
    audit("jobs_ingested", requested=len(req.jobs), inserted=inserted)
    return IngestResponse(inserted=inserted, results=results)


@app.post("/jobs/generate", dependencies=_auth, response_model=GenerateResponse)
def generate_job(req: GenerateRequest):
    """Generate CV + cover letter for one job into .pending/; it then waits in the dashboard."""
    cfg = _get_cfg()
    if not cfg.documents_llm_enabled:
        raise HTTPException(status_code=503, detail=_LLM_DISABLED)
    cv_template = _cv_template_path(req.cv_template)

    try:
        with phase_lock(cfg.paths.db_path.parent, "generate"):
            generators = build_generators(cfg, cv_template)
            if generators is None:
                raise HTTPException(status_code=503, detail="CV or cover letter template is not configured")
            job = _queue_existing(cfg, req.job_id) if req.job_id else _queue_new(cfg, req.job)
            try:
                app_id = generate_one(cfg, job, *generators)
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Generation failed: {type(exc).__name__}: {exc}")
            if app_id is None:
                raise HTTPException(status_code=409, detail=f"Job {job['id']} was claimed by another run")
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    with db.get_conn(cfg.paths.db_path) as conn:
        app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        status = conn.execute("SELECT status FROM jobs WHERE id = ?", (job["id"],)).fetchone()["status"]
    audit("job_generated_on_demand", job_id=job["id"], app_id=app_id)
    return GenerateResponse(
        job_id=job["id"],
        application_id=app_id,
        status=status,
        score=job["score"],
        cv_path=app_row["cv_path"],
        cover_letter_path=app_row["cover_letter_path"],
        approved_dir=_approved_dir(cfg, job),
    )


def _approved_dir(cfg, job: dict) -> str:
    """Where the documents go once applied, relative to the working directory (same rule as promote_to_final)."""
    folder = final_dir(cfg.paths.working_dir, job["country"] or "", job["company"] or "", job["title"] or "")
    return folder.relative_to(cfg.paths.working_dir).as_posix()


# ── Claude-authored flow: Claude scores and writes, ApplAI stores and renders ──

def _cv_template_path(name: Optional[str]) -> Path:
    try:
        return resolve_cv_template(name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _clean_description(text: Optional[str]) -> str:
    """The description as the scorer sees it: injection stripped, blocked text dropped."""
    if not text:
        return ""
    result = sanitize_jd(text)
    return "" if result["blocked"] else result["clean_text"]


def _claude_score(record: ScoreRecord) -> ScoreResult:
    return ScoreResult(score=record.score, reasoning=record.reasoning, must_haves_met=[], gaps=[],
                       raw_response="", is_job_posting=record.is_job_posting)


@app.post("/jobs/resolve", dependencies=_auth, response_model=ResolveResponse)
def resolve_job(req: JobInput):
    """Fetch or take a posting, sanitize it, and report the pre-filters and duplicates. No LLM call."""
    cfg = _get_cfg()
    job, sanitizer_flags = _resolve_job(req)
    return ResolveResponse(
        job=_resolved(job),
        description=_clean_description(job["description"]),
        location=location_text(job),
        passes_keyword_filter=has_ai_keywords(job["title"], job["description"]),
        passes_title_filter=not is_excluded_title(job["title"]),
        duplicates=_duplicates(cfg, job["company"], job["title"]),
        sanitizer_flags=sanitizer_flags,
    )


@app.get("/scoring/context", dependencies=_auth, response_model=ScoringContext)
def scoring_context():
    from src.feedback.preferences import build_preference_context

    cfg = _get_cfg()
    return ScoringContext(
        rubric=SCORING_RUBRIC,
        profile=load_cv_summary(cfg),
        learned_preferences=build_preference_context(cfg.paths.db_path, since=cfg.preferences_since),
        threshold=cfg.score_threshold,
        target_countries=sorted(cfg.allowed_countries),
    )


@app.post("/jobs/prefilter", dependencies=_auth, response_model=PrefilterResponse)
def prefilter_jobs():
    """Expire stale jobs, then skip 'new' jobs that fail the location, title or keyword pre-filter."""
    cfg = _get_cfg()
    try:
        with phase_lock(cfg.paths.db_path.parent, "score"):
            expired = expire_stale(cfg)
            skipped, remaining = prefilter_new_jobs(cfg.paths.db_path, cfg.allowed_countries)
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return PrefilterResponse(expired=expired, skipped=skipped, remaining=len(remaining))


@app.get("/jobs/to-score", dependencies=_auth, response_model=JobsToScoreResponse)
def jobs_to_score(limit: int = Query(30, ge=1, le=50)):
    """
    'new' jobs with sanitized descriptions: jobs Claude added and AI/ML titles first, then the rest,
    newest first in each group. Run POST /jobs/prefilter first.
    """
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = [dict(r) for r in db.get_jobs_by_status(conn, "new", limit=None)]
    rows.sort(key=lambda r: not (r["source"] == MCP_SOURCE or title_is_relevant(r["title"])))
    jobs = [
        JobToScore(
            id=r["id"], title=r["title"], company=r["company"], location=location_text(r),
            source_url=r["source_url"], posted_at=r["posted_at"],
            description=_clean_description(r["description"])[:3000],
        )
        for r in rows[:limit]
    ]
    return JobsToScoreResponse(count=len(jobs), jobs=jobs)


@app.post("/jobs/scores", dependencies=_auth, response_model=ScoresResponse)
def record_scores(req: ScoresRequest):
    """
    Store Claude's scores for 'new' jobs: queued at or above the threshold (the German threshold for jobs that
    require fluent or C1+ German), skipped otherwise.
    """
    cfg = _get_cfg()
    results = []
    try:
        with phase_lock(cfg.paths.db_path.parent, "score"):
            for item in req.scores:
                with db.get_conn(cfg.paths.db_path) as conn:
                    row = conn.execute("SELECT status, german_level FROM jobs WHERE id = ?", (item.job_id,)).fetchone()
                    if row is None or row["status"] != "new":
                        error = "not found" if row is None else f"status is '{row['status']}'; only 'new' jobs are scored"
                        results.append(ScoreOutcome(job_id=item.job_id, error=error))
                        continue
                    status, skip_reason = apply_score(conn, item.job_id, _claude_score(item), cfg.score_threshold,
                                                      cfg.german_score_threshold)
                audit("job_scored", job_id=item.job_id, score=item.score, scored_by=item.scored_by)
                results.append(ScoreOutcome(job_id=item.job_id, status=status, skip_reason=skip_reason,
                                            german_level=row["german_level"]))
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return ScoresResponse(results=results)


@app.get("/generation/context", dependencies=_auth, response_model=GenerationContext)
def generation_context(
    job_id: Optional[str] = Query(None, max_length=64),
    cv_template: Optional[str] = Query(None, max_length=50, pattern=CV_TEMPLATE_NAME),
):
    """
    What Claude needs to write the documents: the CV template, the writing rules and the profile, plus the
    current documents when the job's application still waits for a decision.
    """
    cfg = _get_cfg()
    template_path = _cv_template_path(cv_template)
    if not template_path.is_file():
        raise HTTPException(status_code=503, detail="CV template is not configured")
    job, current = None, {}
    if job_id:
        job = _job_detail(cfg, job_id)
        job.description = _clean_description(job.description)
        current = _current_documents(cfg, job_id)
    return GenerationContext(
        **current,
        job=job,
        cv_template=cv_template or "default",
        cv_max_pages=CVGenerator(template_path, cfg.paths.working_dir).template_pages() or 1,
        cv_template_tex=template_path.read_text(encoding="utf-8"),
        cv_rules=CV_RULES,
        cover_letter_rules=CL_RULES,
        profile=load_cv_summary(cfg),
    )


def _waiting_application(cfg, job_id: str):
    with db.get_conn(cfg.paths.db_path) as conn:
        return db.get_waiting_application(conn, job_id)


def _current_documents(cfg, job_id: str) -> dict[str, str]:
    waiting = _waiting_application(cfg, job_id)
    if waiting is None:
        return {}
    folder = pending_dir(cfg.paths.working_dir, waiting["id"])
    return {f"current_{name}_tex": (folder / f"{name}.tex").read_text(encoding="utf-8")
            for name in ("cv", "cover_letter") if (folder / f"{name}.tex").is_file()}


def _draft_response(record: dict) -> DraftResponse:
    job, score = record["job"], record["score"] or {}
    cv_max_pages = record.get("cv_max_pages") or 1
    warnings = []
    for name, pages, limit in (("CV", record["cv_pages"], cv_max_pages),
                               ("Cover letter", record["cover_letter_pages"], 1)):
        if pages is None:
            warnings.append(f"{name} page count unknown; check the PDF")
        elif pages > limit:
            warnings.append(f"{name} is {pages} pages; it must fit on {limit} page{'s' if limit > 1 else ''}")
    return DraftResponse(
        draft_id=record["draft_id"],
        job_id=record["job_id"],
        title=job["title"],
        company=job["company"],
        country=job["country"] or "",
        city=job.get("city") or "",
        score=score.get("score", job.get("score")),
        score_reasoning=score.get("reasoning", job.get("score_reasoning")),
        cv_template=record["cv_template"] or "default",
        cv_pages=record["cv_pages"],
        cv_max_pages=cv_max_pages,
        cover_letter_pages=record["cover_letter_pages"],
        warnings=warnings,
        committed=bool(record["committed_at"]),
        is_revision=bool(record.get("revises")),
    )


def _load_draft(cfg, draft_id: str) -> dict:
    try:
        return drafts.load_draft(cfg.paths.working_dir, draft_id)
    except drafts.DraftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/drafts", dependencies=_auth, response_model=DraftResponse)
def create_draft(req: DraftRequest):
    """
    Render Claude's CV LaTeX and cover letter body into .pending/<draft_id>/ and report page counts.
    The database is not touched until the draft is committed. With revise=true, the draft replaces the
    documents of the job's application that still waits for a decision.
    """
    cfg = _get_cfg()
    generators = build_generators(cfg, _cv_template_path(req.cv_template))
    if generators is None:
        raise HTTPException(status_code=503, detail="CV or cover letter template is not configured")
    waiting = _waiting_application(cfg, req.job_id) if req.job_id else None
    if req.revise and not waiting:
        raise HTTPException(status_code=409, detail="This job has no application waiting for a decision to revise")
    if waiting and not req.revise:
        # A revision must be asked for explicitly, so a wrong job_id can't overwrite documents
        raise HTTPException(status_code=409, detail="This job's application waits for a decision; its documents "
                                                    "are only replaced with revise=true, when the user asked for it")
    if waiting:
        job, new_job = _job_detail(cfg, req.job_id).model_dump(), None
    elif req.job_id:
        job, new_job = _check_existing(cfg, req.job_id), None
    else:
        job = new_job = _resolve_new(cfg, req.job)
    if job.get("score") is None and req.score is None:
        raise HTTPException(status_code=422, detail="This job has no score yet; score it and pass 'score'")

    cleanup_stale_bundles(cfg)
    meta = {
        "job_id": req.job_id,
        "revises": waiting["id"] if waiting else None,
        "new_job": new_job,
        "job": {k: job.get(k) for k in ("title", "company", "country", "city", "score", "score_reasoning")},
        "score": req.score.model_dump() if req.score else None,
        "cv_template": req.cv_template,
        "cv_max_pages": generators[0].template_pages(),
    }
    try:
        record = drafts.create_draft(cfg.paths.working_dir, *generators, job, req.cv_tex, req.cover_letter_body, meta)
    except (CVGenerationError, CoverLetterError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=422, detail=f"Rendering failed: {exc}")
    return _draft_response(record)


@app.get("/drafts/{draft_id}", dependencies=_auth, response_model=DraftResponse)
def get_draft(draft_id: str):
    return _draft_response(_load_draft(_get_cfg(), draft_id))


def _commit_revision(cfg, record: dict) -> GenerateResponse:
    """Replace the waiting application's documents with the draft's; it keeps its id and status."""
    draft_id, app_id = record["draft_id"], record["revises"]
    waiting = _waiting_application(cfg, record["job_id"])
    if waiting is None or waiting["id"] != app_id:
        raise HTTPException(status_code=409, detail="The application was decided in the meantime; its documents stay")
    replace_documents(pending_dir(cfg.paths.working_dir, draft_id), pending_dir(cfg.paths.working_dir, app_id))
    with db.get_conn(cfg.paths.db_path) as conn:
        conn.execute("UPDATE applications SET generated_at = ? WHERE id = ?", (db._now(), app_id))
    audit("documents_revised", app_id=app_id, draft_id=draft_id)
    return GenerateResponse(
        job_id=record["job_id"],
        application_id=app_id,
        status=waiting["status"],
        score=record["job"]["score"],
        cv_path=waiting["cv_path"],
        cover_letter_path=waiting["cover_letter_path"],
        approved_dir=_approved_dir(cfg, record["job"]),
    )


@app.post("/drafts/{draft_id}/commit", dependencies=_auth, response_model=GenerateResponse)
def commit_draft(draft_id: str):
    """
    Create or queue the draft's job and register the draft as a 'ready' application. It shows in the
    dashboard at once; the next deliver run announces it on Discord. A revision only replaces the documents.
    """
    cfg = _get_cfg()
    record = _load_draft(cfg, draft_id)
    try:
        with phase_lock(cfg.paths.db_path.parent, "generate"):
            if record["committed_at"]:
                raise HTTPException(status_code=409, detail=f"Draft {draft_id} was already committed")
            if record.get("revises"):
                return _commit_revision(cfg, record)
            claude_score = _claude_score(ScoreRecord(**record["score"])) if record["score"] else None
            if record["job_id"]:
                job = _queue_existing(cfg, record["job_id"], claude_score)
            else:
                job = _insert_new(cfg, record["new_job"], claude_score)
            with db.get_conn(cfg.paths.db_path) as conn:
                if not db.start_generation(conn, job["id"]):
                    raise HTTPException(status_code=409, detail=f"Job {job['id']} was claimed by another run")
                db.create_application(conn, {
                    "id": draft_id,
                    "job_id": job["id"],
                    "cv_path": record["cv_path"],
                    "cover_letter_path": record["cover_letter_path"],
                })
                db.complete_stage(conn, job["id"], "ready")
            drafts.mark_committed(cfg.paths.working_dir, record)
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    audit("draft_committed", draft_id=draft_id, job_id=job["id"])
    return GenerateResponse(
        job_id=job["id"],
        application_id=draft_id,
        status="ready",
        score=job["score"],
        cv_path=record["cv_path"],
        cover_letter_path=record["cover_letter_path"],
        approved_dir=_approved_dir(cfg, job),
    )


@app.get("/jobs", dependencies=_auth, response_model=JobListResponse)
def list_jobs(
    status: Optional[str] = Query(None, pattern=_JOB_STATUSES),
    country: Optional[str] = Query(None, pattern=COUNTRY_PATTERN),
    company: Optional[str] = Query(None, min_length=1, max_length=150),
    since: Optional[str] = Query(None, description="ISO date or datetime (UTC) on scraped_at"),
    min_score: Optional[float] = Query(None, ge=0, le=10),
    limit: int = Query(50, ge=1, le=500),
):
    if since:
        try:
            datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=422, detail="'since' must be an ISO date or datetime")
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = db.list_jobs(
            conn, status=status, country=country, company=company,
            since=since, min_score=min_score, limit=limit,
        )
    jobs = [JobSummary(**dict(r)) for r in rows]
    return JobListResponse(count=len(jobs), jobs=jobs)


@app.get("/jobs/duplicates", dependencies=_auth, response_model=DuplicatesResponse)
def job_duplicates(
    company: str = Query(..., min_length=1, max_length=150),
    title: str = Query(..., min_length=1, max_length=200),
):
    cfg = _get_cfg()
    return DuplicatesResponse(
        dedup_key=db._compute_dedup_key(company, title),
        matches=_duplicates(cfg, company, title),
    )


def _job_detail(cfg, job_id: str) -> JobDetail:
    with db.get_conn(cfg.paths.db_path) as conn:
        row = db.get_job_summary(conn, job_id)
        if row:
            description = conn.execute("SELECT description FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
    if not row:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return JobDetail(**dict(row), description=description)


@app.get("/jobs/{job_id}", dependencies=_auth, response_model=JobDetail)
def get_job(job_id: str, clean: bool = Query(False, description="Description after the prompt-injection filter")):
    detail = _job_detail(_get_cfg(), job_id)
    if clean:
        detail.description = _clean_description(detail.description)
    return detail


# ── Applications ──────────────────────────────────────────────────────────

# "SAP" vs "SAP SE" scores 0.9
_SAME_COMPANY = 0.85


def _application(conn, application_id: str) -> ApplicationWithHistory:
    row = db.get_application(conn, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Application {application_id} not found")
    description = conn.execute("SELECT description FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()[0]
    events = [ApplicationEvent(**dict(e)) for e in db.list_application_events(conn, application_id)]
    return ApplicationWithHistory(**dict(row), description=description, events=events)


def _folder_path(cfg, folder_path: Optional[str]) -> Optional[str]:
    from src.applications.folders import ApplicationFolders

    if not folder_path:
        return None
    try:
        return ApplicationFolders(cfg.paths.working_dir).relative(folder_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/applications", dependencies=_auth, response_model=RegisterResponse)
def register_application(req: RegisterRequest):
    """
    Register an application; a new company+title becomes a 'manual' job unless one already exists.
    'applied' never replaces an existing status; applying again after a closed one adds an application.
    """
    cfg = _get_cfg()
    folder_path = _folder_path(cfg, req.folder_path)
    now = db._now()
    being_sent = req.status == "applied" or (req.status is None and folder_path)
    try:
        with db.get_conn(cfg.paths.db_path) as conn:
            result = db.register_application(
                conn,
                job_id=req.job_id,
                company=normalize_content(req.company, "company") or None,
                title=normalize_content(req.title, "title") or None,
                country=req.country or None,
                city=normalize_content(req.city, "city") or None,
                source_url=sanitize_url(req.source_url or "") or None,
                description=normalize_content(req.jd_text, "description") if req.jd_text else None,
                folder_path=folder_path,
                priority=req.priority,
                sent_at=req.applied_at or (now if being_sent else None),
            )
            app_id = result["application_id"]
            changed = False
            unsent = _application(conn, app_id).app_status is None
            if req.status and (unsent or req.status != "applied"):
                applied_at = req.applied_at or now
                if req.status != "applied" and req.applied_at and unsent:
                    db.set_application_status(conn, app_id, "applied", changed_at=applied_at)
                changed = db.set_application_status(
                    conn, app_id, req.status,
                    changed_at=applied_at if req.status == "applied" else now, note=req.note,
                )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    audit("application_registered", app_id=app_id, job_id=result["job_id"], status=req.status,
          job_created=result["job_created"], application_created=result["application_created"])
    filing_error = decisions.file_sent(cfg, app_id)
    with db.get_conn(cfg.paths.db_path) as conn:
        application = _application(conn, app_id)
    return RegisterResponse(application=application, job_created=result["job_created"],
                            application_created=result["application_created"], status_changed=changed,
                            filing_error=filing_error)


@app.post("/applications/{application_id}/status", dependencies=_auth, response_model=StatusResponse)
def update_application_status(application_id: str, req: StatusRequest):
    """
    Record a status change (and optionally the priority) and file the application's generated documents.
    The same status again only retries the filing.
    """
    return _set_status(_get_cfg(), application_id, req.status, changed_at=req.changed_at, note=req.note,
                       priority=req.priority)


def _set_status(cfg, application_id: str, status: str, *, changed_at: Optional[str] = None,
                note: Optional[str] = None, priority: Optional[str] = None) -> StatusResponse:
    try:
        with db.get_conn(cfg.paths.db_path) as conn:
            changed = db.set_application_status(
                conn, application_id, status, changed_at=changed_at or db._now(), note=note,
            )
            if priority:
                db.set_priority(conn, application_id, priority)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    audit("application_status", app_id=application_id, status=status, changed=changed)
    filing_error = decisions.file_sent(cfg, application_id)
    with db.get_conn(cfg.paths.db_path) as conn:
        application = _application(conn, application_id)
    return StatusResponse(application=application, changed=changed, filing_error=filing_error)


@app.get("/applications", dependencies=_auth, response_model=ApplicationListResponse)
def list_applications(
    app_status: Optional[str] = Query(None, pattern=APP_STATUS_PATTERN),
    priority: Optional[str] = Query(None, pattern=PRIORITY_PATTERN),
    country: Optional[str] = Query(None, pattern=COUNTRY_PATTERN),
    company: Optional[str] = Query(None, min_length=1, max_length=150),
    since: Optional[str] = Query(None, description="ISO date or datetime (UTC) on the last activity"),
    include_unsent: bool = Query(False, description="Also list applications not sent yet (no status)"),
    limit: int = Query(100, ge=1, le=500),
):
    if since:
        try:
            datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=422, detail="'since' must be an ISO date or datetime")
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = db.list_applications(conn, app_status=app_status, priority=priority, country=country,
                                    company=company, since=since, include_unsent=include_unsent, limit=limit)
    applications = [ApplicationSummary(**dict(r)) for r in rows]
    return ApplicationListResponse(count=len(applications), applications=applications)


@app.get("/applications/similar", dependencies=_auth, response_model=SimilarApplicationsResponse)
def similar_applications(
    company: str = Query(..., min_length=1, max_length=150),
    title: Optional[str] = Query(None, min_length=1, max_length=200),
):
    """Applications to the same company (fuzzy), best role match first; dismissed ones are left out."""
    from src.applications.folders import similarity

    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = db.list_applications(conn, include_unsent=True, limit=-1)
    matches = []
    for row in rows:
        company_similarity = similarity(company, row["company"])
        dismissed = row["app_status"] is None and row["user_decision"] in ("rejected", "gone")
        if company_similarity < _SAME_COMPANY or dismissed:
            continue
        matches.append(ApplicationMatch(application=ApplicationSummary(**dict(row)),
                                        company_similarity=company_similarity,
                                        title_similarity=similarity(title, row["title"]) if title else None))
    matches.sort(key=lambda m: (m.title_similarity or 0, m.company_similarity), reverse=True)
    return SimilarApplicationsResponse(matches=matches)


@app.get("/applications/unregistered-folders", dependencies=_auth, response_model=UnregisteredFoldersResponse)
def unregistered_folders(days: int = Query(30, ge=1, le=3650, description="Only folders changed in the last N days")):
    """Application folders changed recently that no application points to (hand-prep not registered)."""
    from datetime import timedelta, timezone

    from src.applications.folders import ApplicationFolders

    cfg = _get_cfg()
    try:
        records = ApplicationFolders(cfg.paths.working_dir).scan()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    with db.get_conn(cfg.paths.db_path) as conn:
        registered = db.registered_folder_paths(conn)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    folders = [
        UnregisteredFolder(path=r.path, country=r.country, company=r.company, role=r.role,
                           last_modified=r.last_modified.isoformat())
        for r in records
        if r.path not in registered and r.last_modified >= cutoff
    ]
    return UnregisteredFoldersResponse(count=len(folders), folders=folders)


@app.get("/applications/{application_id}", dependencies=_auth, response_model=ApplicationWithHistory)
def get_application(application_id: str):
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        return _application(conn, application_id)


@app.post("/applications/{application_id}/decision", status_code=204, dependencies=_auth)
def dismiss_application(application_id: str, req: DecisionRequest):
    """Close an application that was not sent and delete its generated documents."""
    try:
        decisions.dismiss(_get_cfg(), application_id, req.decision)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except decisions.DecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))


DocumentKind = Literal["cv", "cover_letter", "previous_cv", "previous_cover_letter"]
_NO_STORE = {"Cache-Control": "no-store"}


def _document(application_id: str, kind: str) -> tuple[Path, str]:
    """The PDF's path and its upload name; previous_* is the version before the last revision."""
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        row = db.get_application(conn, application_id)
    document = kind.removeprefix("previous_")
    path = Path((row and row[f"{document}_path"]) or "")
    if kind != document:
        path = path.with_name(f"{PREVIOUS}{path.name}")
    path = path.resolve()
    if path.suffix != ".pdf" or not path.is_relative_to(cfg.paths.working_dir.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="Document not found")
    name = final_filenames(os.environ.get("CANDIDATE_NAME", "Candidate"), row["company"])[
        "cv_pdf" if document == "cv" else "cl_pdf"]
    return path, f"Previous_{name}" if kind != document else name


@app.get("/applications/{application_id}/documents/{kind}", dependencies=_auth, status_code=307)
def application_document_link(application_id: str, kind: DocumentKind):
    """Redirect to a URL ending in the upload name: phone browsers save PDFs under the URL's last part."""
    _, name = _document(application_id, kind)
    return RedirectResponse(f"/applications/{quote(application_id, safe='')}/documents/{kind}/{quote(name)}",
                            status_code=307, headers=_NO_STORE)


@app.get("/applications/{application_id}/documents/{kind}/{filename}", dependencies=_auth,
         response_class=FileResponse)
def application_document(application_id: str, kind: DocumentKind, filename: str):
    """The PDF itself; the file name in the URL is only for the browser."""
    path, name = _document(application_id, kind)
    return FileResponse(path, media_type="application/pdf", content_disposition_type="inline", filename=name,
                        headers=_NO_STORE)


# ── Application forms (Claude answers, the user's browser fills, the user submits) ──


@app.get("/applications/{application_id}/form", dependencies=_auth, response_model=FormContext)
def form_context(application_id: str, refresh: bool = Query(False, description="Read the form from the ATS again")):
    """What Claude needs to answer the application's form: its questions, the job, the profile and the rules."""
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        row = db.get_application(conn, application_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Application {application_id} not found")
        job = conn.execute("SELECT description, salary_info, score_reasoning FROM jobs WHERE id = ?",
                           (row["job_id"],)).fetchone()
    base = {k: row[k] for k in ("application_id", "job_id", "company", "title", "city", "country", "score")}
    base.update(score_reasoning=job["score_reasoning"], description=_clean_description(job["description"]),
                profile=load_cv_summary(cfg), rules=FORM_RULES)
    try:
        form = forms.ensure_form(cfg.paths.db_path, application_id, refresh=refresh)
    except forms.FormUnavailable as exc:
        return FormContext(**base, salary_info=job["salary_info"] or "", unavailable=str(exc))
    return FormContext(
        **base,
        salary_info="; ".join(filter(None, [job["salary_info"], form["compensation"]])),
        ats=form["ats"],
        apply_url=form["apply_url"],
        fields=[asdict(f) for f in forms.fields(form)],
        defaults=[a.as_dict() for a in forms.defaults(form).values()],
        answers=forms.stored_answers(form),
    )


@app.post("/applications/{application_id}/form/answers", dependencies=_auth, response_model=FormAnswersResponse)
def record_form_answers(application_id: str, req: FormAnswersRequest):
    """Store Claude's answers after checking them against the form; returns what the filler will fill."""
    cfg = _get_cfg()
    try:
        plan = forms.record_answers(cfg.paths.db_path, application_id, [a.model_dump() for a in req.answers],
                                    revise=req.revise)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (forms.NotWaiting, forms.AnswersExist, forms.FormUnavailable) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except AnswerError as exc:
        raise HTTPException(status_code=422, detail="Fix these answers: " + "; ".join(exc.problems))
    audit("form_answered", app_id=application_id, answers=len(req.answers), revise=req.revise)
    return FormAnswersResponse(application_id=application_id, **plan)


@app.post("/applications/{application_id}/fill-link", dependencies=_auth, response_model=FillLinkResponse)
def fill_link(application_id: str):
    """The form's link with a token that lets the browser filler read this one application's answers."""
    cfg = _get_cfg()
    try:
        url, expires_at = forms.issue_link(cfg.paths.db_path, application_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (forms.NotWaiting, forms.FormUnavailable) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    audit("fill_link", app_id=application_id)
    return FillLinkResponse(url=url, expires_at=expires_at)


def _filling(token: str):
    """The form and application a filler token opens; the token is the only credential of these routes."""
    cfg = _get_cfg()
    form = forms.form_for_token(cfg.paths.db_path, token)
    if form is None:
        raise HTTPException(status_code=404, detail="This link expired or was replaced: open the form again from "
                                                    "the ApplAI dashboard")
    with db.get_conn(cfg.paths.db_path) as conn:
        application = db.get_application(conn, form["application_id"])
    return cfg, form, application


@app.get("/fill/{token}", response_model=FillData)
def fill_data(token: str):
    """What the browser filler fills, for the application the token belongs to."""
    cfg, form, application = _filling(token)
    if application["app_status"] is not None:
        raise HTTPException(status_code=409, detail="This application is already recorded as sent")
    documents = {}
    for kind in ("cv", "cover_letter"):
        try:
            _, name = _document(application["application_id"], kind)
        except HTTPException:
            continue
        documents[kind] = FillDocument(url=f"/fill/{quote(token, safe='')}/documents/{kind}", filename=name)
    with db.get_conn(cfg.paths.db_path) as conn:
        db.mark_form(conn, form["application_id"], "filled_at")
    audit("form_filled", app_id=form["application_id"])
    return FillData(application_id=form["application_id"], ats=form["ats"], company=application["company"],
                    title=application["title"], documents=documents,
                    field_keys=[f.key for f in forms.fields(form)], **forms.fill_plan(form))


@app.get("/fill/{token}/documents/{kind}", response_class=FileResponse)
def fill_document(token: str, kind: Literal["cv", "cover_letter"]):
    _, form, _ = _filling(token)
    path, name = _document(form["application_id"], kind)
    return FileResponse(path, media_type="application/pdf", filename=name, headers=_NO_STORE)


@app.post("/fill/{token}/submitted")
def fill_submitted(token: str, req: FillSubmittedRequest):
    """The filler saw the ATS's confirmation after the user submitted: record the application as sent."""
    cfg, form, application = _filling(token)
    result = None
    if application["app_status"] is None:
        result = _set_status(cfg, form["application_id"], "applied", note="Sent with the ApplAI form filler")
    with db.get_conn(cfg.paths.db_path) as conn:
        db.mark_form(conn, form["application_id"], "submitted_at")
    audit("form_submitted", app_id=form["application_id"], confirmation=req.confirmation[:200])
    return {"recorded": result is not None and result.changed,
            "folder_path": result.application.folder_path if result else application["folder_path"],
            "filing_error": result.filing_error if result else None}


@app.post("/fill/{token}/fields", status_code=204)
def fill_fields(token: str, req: FillFieldsReport):
    """Fields the filler found on the page that the form ApplAI read did not list."""
    cfg, form, _ = _filling(token)
    with db.get_conn(cfg.paths.db_path) as conn:
        db.mark_form(conn, form["application_id"], "reported_json", json.dumps(req.fields)[:20_000])


@app.get("/userscript/applai-fill.user.js", include_in_schema=False)
def userscript():
    """The browser filler for Tampermonkey or the Userscripts app; it holds no secret, only the dashboard's address."""
    base = (_get_cfg().dashboard_url or "").rstrip("/")
    if not base.startswith("https://"):
        raise HTTPException(status_code=503, detail="DASHBOARD_URL is not configured")
    source = (Path(__file__).parent / "static" / "applai-fill.user.js").read_text(encoding="utf-8")
    script = source.replace("__APPLAI_BASE__", base).replace("__APPLAI_HOST__", urlsplit(base).hostname or "")
    return Response(script, media_type="text/javascript; charset=utf-8", headers=_NO_STORE)


# ── Company watchlist ─────────────────────────────────────────────────────


@app.post("/watchlist/detect", dependencies=_auth, response_model=DetectResponse)
def detect_board(req: DetectRequest):
    """Find a company's public ATS job board, from its careers URL or by guessing slugs from its name."""
    with ats.board_client() as get:
        candidates = ats.detect_ats(get, req.name, req.careers_url, download=download)
    return DetectResponse(candidates=[BoardCandidate(**vars(c)) for c in candidates])


@app.post("/watchlist", dependencies=_auth, response_model=WatchResponse)
def watch_company(req: WatchRequest):
    """Add a board to the watchlist after checking that it can be read and has jobs."""
    with ats.board_client() as get:
        board = ats.probe(get, ats.Candidate(req.ats, req.slug, "url"))
    if board.error or not board.job_count:
        raise HTTPException(status_code=422, detail=f"Board {req.ats}/{req.slug} has no readable jobs"
                                                    + (f": {board.error}" if board.error else ""))
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        company_id, added = db.add_watched_company(conn, req.name.strip(), req.ats, req.slug, req.careers_url)
        row = db.get_watched_company(conn, company_id)
    audit("watchlist_add", company=req.name, ats=req.ats, slug=req.slug, added=added)
    return WatchResponse(company=WatchedCompany(**dict(row)), added=added,
                         job_count=board.job_count, sample_titles=board.sample_titles)


@app.get("/watchlist", dependencies=_auth, response_model=WatchlistResponse)
def list_watchlist(include_inactive: bool = Query(False)):
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        rows = db.list_watched_companies(conn, active_only=not include_inactive)
    companies = [WatchedCompany(**dict(r)) for r in rows]
    return WatchlistResponse(count=len(companies), companies=companies)


@app.delete("/watchlist/{company_id}", dependencies=_auth, response_model=WatchedCompany)
def unwatch_company(company_id: int):
    """Stop polling a board; it stays listed as inactive and can be re-added."""
    cfg = _get_cfg()
    with db.get_conn(cfg.paths.db_path) as conn:
        if not db.get_watched_company(conn, company_id):
            raise HTTPException(status_code=404, detail=f"Watched company {company_id} not found")
        db.deactivate_watched_company(conn, company_id)
        row = db.get_watched_company(conn, company_id)
    audit("watchlist_remove", company=row["name"], ats=row["ats"], slug=row["slug"])
    return WatchedCompany(**dict(row))


@app.post("/scrape", dependencies=_auth)
def scrape():
    cfg = _get_cfg()
    try:
        new_jobs = phase_scrape(cfg)
        return {"new_jobs": new_jobs}
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/score", dependencies=_auth)
def score():
    cfg = _get_cfg()
    try:
        stats = phase_score(cfg)
        return stats
    except LLMDisabled as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/generate", dependencies=_auth)
def generate():
    cfg = _get_cfg()
    try:
        generated = phase_generate(cfg)
        return {"generated": generated}
    except LLMDisabled as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/deliver", dependencies=_auth)
def deliver():
    cfg = _get_cfg()
    try:
        delivered = phase_deliver(cfg)
        return {"delivered": delivered}
    except PhaseBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/digest", dependencies=_auth)
def digest():
    """Send a digest of recently skipped jobs to Discord for review."""
    cfg = _get_cfg()
    from src.delivery.discord_bot import DiscordDelivery

    with db.get_conn(cfg.paths.db_path) as conn:
        rows = db.get_recent_skipped(conn, days=7)

    jobs = [dict(r) for r in rows]
    if not jobs:
        return {"sent": 0, "message": "No recently skipped jobs to review"}

    discord = DiscordDelivery(
        bot_token=cfg.discord.bot_token,
        channel_id=cfg.discord.channel_id,
    )
    try:
        discord.send_skipped_digest(jobs)
    finally:
        discord.close()

    return {"sent": len(jobs)}


@app.post("/discord/interactions")
async def discord_interactions(
    request: Request,
    background_tasks: BackgroundTasks,
    x_signature_ed25519: str = Header(None),
    x_signature_timestamp: str = Header(None),
):
    """
    Receives Discord button interactions (Rescue, in the skipped-jobs digest).

    Discord requires:
      1. Ed25519 signature verification on every request.
      2. A response within 3 seconds.

    We ACK immediately (type 6 = deferred message update) and process
    the rescue in a background task.
    """
    body = await request.body()
    cfg = _get_cfg()

    if not _verify_discord_signature(
        cfg.discord.public_key,
        x_signature_ed25519 or "",
        x_signature_timestamp or "",
        body,
    ):
        return Response(content="Invalid request signature", status_code=401)
    if not _timestamp_fresh(x_signature_timestamp):
        return Response(content="Stale request timestamp", status_code=401)

    payload = json.loads(body)
    interaction_type = payload.get("type")

    # Type 1 — Discord PING (sent when registering the URL)
    if interaction_type == 1:
        return {"type": 1}

    # Type 3 — button click
    if interaction_type == 3:
        user = payload.get("member", {}).get("user") or payload.get("user") or {}
        if cfg.discord.allowed_user_ids and user.get("id") not in cfg.discord.allowed_user_ids:
            # Ephemeral reply, visible only to the clicker
            return {"type": 4, "data": {"content": "You are not allowed to use these buttons.", "flags": 64}}

        custom_id = payload.get("data", {}).get("custom_id", "")
        msg_id = payload.get("message", {}).get("id", "")

        if custom_id.startswith("rescue_"):
            job_id = custom_id[len("rescue_"):]
            background_tasks.add_task(_process_rescue, job_id, msg_id)
            # Deferred message update — no loading spinner, we'll edit the message ourselves
            return {"type": 6}
        if custom_id.startswith(("approve_", "reject_")):
            # Buttons on messages sent before the dashboard
            content = f"Applications are decided in the dashboard now. {cfg.dashboard_url}".strip()
            return {"type": 4, "data": {"content": content, "flags": 64}}
        return Response(content="Unknown interaction", status_code=400)

    return Response(content="Unhandled interaction type", status_code=400)


def _timestamp_fresh(timestamp: str | None) -> bool:
    try:
        return abs(time.time() - int(timestamp)) <= _INTERACTION_MAX_AGE_SECONDS
    except (TypeError, ValueError):
        return False


def _verify_discord_signature(
    public_key_hex: str, signature_hex: str, timestamp: str, body: bytes
) -> bool:
    if not public_key_hex or not signature_hex or not timestamp:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        key = Ed25519PublicKey.from_public_bytes(binascii.unhexlify(public_key_hex))
        key.verify(binascii.unhexlify(signature_hex), timestamp.encode() + body)
        return True
    except Exception:
        return False


def _process_rescue(job_id: str, msg_id: str) -> None:
    """Background task: rescue a skipped job by changing its status to 'queued'."""
    cfg = _get_cfg()

    with db.get_conn(cfg.paths.db_path) as conn:
        row = conn.execute(
            "SELECT id, title, company, status FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()

    if not row:
        log.warning("Rescue received for unknown job_id=%s", job_id)
        return

    with db.get_conn(cfg.paths.db_path) as conn:
        if not db.rescue_job(conn, job_id):
            log.info("Job %s is no longer skipped, ignoring rescue", job_id)
            return
        db.record_feedback_event(conn, job_id, "rescue")

    # Update Discord message to confirm rescue
    from src.delivery.discord_bot import DiscordDelivery
    discord = DiscordDelivery(
        bot_token=cfg.discord.bot_token,
        channel_id=cfg.discord.channel_id,
    )
    try:
        discord._http.patch(
            f"{discord._base_url}/channels/{discord._channel_id}/messages/{msg_id}",
            headers={**discord._headers, "Content-Type": "application/json"},
            content=json.dumps({
                "embeds": [{
                    "title": "Job Rescued",
                    "description": f"**{row['title']}** @ {row['company']} has been queued for document generation.",
                    "color": 0x57F287,  # green
                }],
                "components": [],
            }),
        )
    finally:
        discord.close()

    audit("job_rescued", job_id=job_id, title=row["title"], company=row["company"])
    log.info("Job rescued: %s — %s @ %s", job_id, row["title"], row["company"])
