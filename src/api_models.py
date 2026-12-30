"""Request/response models for the single-job, watchlist and application API routes."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

COUNTRY_PATTERN = r"^(?:[A-Z]{2}|REMOTE)$"

_GERMAN_LEVEL = ("German level the posting requires (C2, native, C1, business fluent, fluent, very good); "
                 "null when German is not required or only a plus")


class JobInput(BaseModel):
    """A job given as description text, a public https URL to fetch, or text plus its URL as the posting link."""

    description: str = Field("", max_length=50_000, description="Job description text")
    url: Optional[str] = Field(None, max_length=2000,
                               description="Public https URL of the posting; fetched only when no description is given")
    title: str = Field("", max_length=200)
    company: str = Field("", max_length=150)
    country: str = Field("", max_length=10, description="ISO 3166-1 alpha-2 code or REMOTE")
    city: str = Field("", max_length=100)

    @field_validator("country")
    @classmethod
    def _upper_country(cls, v: str) -> str:
        return v.strip().upper()

    @model_validator(mode="after")
    def _description_or_url(self) -> "JobInput":
        if not (self.description.strip() or self.url):
            raise ValueError("Provide 'description', 'url' or both")
        return self

    @property
    def fetches(self) -> bool:
        """True when the posting must be fetched from url."""
        return not self.description.strip()


class IngestItem(JobInput):
    """A job Claude found (pasted, on the web, in a job alert) to add for scoring."""

    keep: bool = Field(False, description="Add it even if the location, title or AI-keyword pre-filter rejects it")


class IngestRequest(BaseModel):
    jobs: list[IngestItem] = Field(min_length=1, max_length=25)


class IngestOutcome(BaseModel):
    index: int = Field(description="Position in the request")
    status: str = Field(description="inserted, duplicate, filtered (a pre-filter rejects it; resend with keep), "
                                    "needs_text (the URL could not be read; send the text or the employer's posting) "
                                    "or rejected")
    job_id: Optional[str] = None
    existing_job_id: Optional[str] = Field(None, description="The job it duplicates")
    title: str = ""
    company: str = ""
    reason: Optional[str] = None


class IngestResponse(BaseModel):
    inserted: int
    results: list[IngestOutcome]


class JobSummary(BaseModel):
    id: str
    source: str
    title: str
    company: str
    city: Optional[str] = None
    country: Optional[str] = None
    source_url: Optional[str] = None
    posted_at: Optional[str] = None
    scraped_at: Optional[str] = None
    score: Optional[float] = None
    score_reasoning: Optional[str] = None
    status: str
    skip_reason: Optional[str] = None
    last_error: Optional[str] = None
    german_level: Optional[str] = Field(None, description=_GERMAN_LEVEL)
    application_id: Optional[str] = None
    user_decision: Optional[str] = None
    decision_at: Optional[str] = None


class JobDetail(JobSummary):
    description: Optional[str] = None


class ResolvedJob(BaseModel):
    title: str
    company: str
    country: str
    city: str
    source_url: str
    description_chars: int


class ScoreResponse(BaseModel):
    score: float = Field(description="Fit score 0-10")
    threshold: float = Field(description="Pipeline threshold for queueing a job")
    reasoning: str
    must_haves_met: list[str]
    gaps: list[str]
    is_job_posting: bool
    passes_keyword_filter: bool = Field(description="Whether the pipeline's AI-keyword pre-filter would keep it")
    passes_title_filter: bool = Field(
        description="Whether the pipeline's title pre-filter (working-student and above-senior roles) would keep it")
    job: ResolvedJob
    duplicates: list[JobSummary] = Field(description="Existing pipeline jobs with the same company+title")
    sanitizer_flags: list[str] = Field(description="Content the JD sanitizer removed before scoring")


class GenerateRequest(BaseModel):
    job_id: Optional[str] = Field(None, max_length=64, description="Existing job to generate for")
    job: Optional[JobInput] = Field(None, description="New job; title, company and country required")
    cv_template: Optional[str] = Field(
        None, max_length=50, pattern=r"^[A-Za-z0-9_-]+$",
        description="Template name from APPLAI_CV_TEMPLATES; default APPLAI_CV_TEMPLATE",
    )

    @model_validator(mode="after")
    def _job_id_xor_job(self) -> "GenerateRequest":
        if (self.job_id is None) == (self.job is None):
            raise ValueError("Provide exactly one of 'job_id' or 'job'")
        return self


class GenerateResponse(BaseModel):
    job_id: str
    application_id: str
    status: str
    score: Optional[float]
    cv_path: str
    cover_letter_path: str
    approved_dir: str = Field(description="Folder under the working directory that the files move into once applied")


class JobListResponse(BaseModel):
    count: int
    jobs: list[JobSummary]


class DuplicatesResponse(BaseModel):
    dedup_key: str
    matches: list[JobSummary]


# ── Claude-authored flow: Claude scores and writes, ApplAI stores and renders ──

CV_TEMPLATE_NAME = r"^[A-Za-z0-9_-]+$"


class ResolveResponse(BaseModel):
    job: ResolvedJob
    description: str = Field(description="Job description after the prompt-injection filter")
    location: str = Field(description="Location as stated by the source")
    passes_keyword_filter: bool = Field(description="Whether the pipeline's AI-keyword pre-filter would keep it")
    passes_title_filter: bool = Field(
        description="Whether the pipeline's title pre-filter (working-student and above-senior roles) would keep it")
    duplicates: list[JobSummary] = Field(description="Existing pipeline jobs with the same company+title")
    sanitizer_flags: list[str] = Field(description="Content the JD sanitizer removed")


class ScoringContext(BaseModel):
    rubric: str = Field(description="Scoring rubric and guidelines, the same ones the pipeline's scorer uses")
    profile: str = Field(description="Candidate profile summary (profile_summary.md)")
    learned_preferences: str = Field(description="Preferences learned from past approve/reject decisions")
    threshold: float = Field(description="Jobs scoring at or above this are queued for documents")
    target_countries: list[str] = Field(description="Countries the location pre-filter keeps, besides REMOTE")


class PrefilterResponse(BaseModel):
    expired: int = Field(description="Jobs expired for being older than JOB_MAX_AGE_DAYS")
    skipped: int = Field(description="'new' jobs skipped by the location, title or keyword pre-filter")
    remaining: int = Field(description="'new' jobs left to score")


class JobToScore(BaseModel):
    id: str
    title: str
    company: str
    location: str
    source_url: Optional[str] = None
    posted_at: Optional[str] = None
    description: str = Field(description="Sanitized description, first 8000 characters")


class JobsToScoreResponse(BaseModel):
    count: int
    jobs: list[JobToScore]


class ScoreRecord(BaseModel):
    """A score Claude assigned using the rubric from GET /scoring/context."""

    score: float = Field(ge=0, le=10)
    reasoning: str = Field(min_length=1, max_length=2000)
    is_job_posting: bool = True
    scored_by: str = Field("claude", max_length=50, pattern=r"^[A-Za-z0-9 ._-]+$",
                           description="Model that scored it, for the audit log")


class JobScore(ScoreRecord):
    job_id: str = Field(max_length=64)


class ScoresRequest(BaseModel):
    scores: list[JobScore] = Field(min_length=1, max_length=30)


class ScoreOutcome(BaseModel):
    job_id: str
    status: Optional[str] = Field(None, description="New status: queued, or skipped (see skip_reason)")
    skip_reason: Optional[str] = Field(
        None, description="low_score, not_a_job, or german: requires German and below the German threshold")
    german_level: Optional[str] = Field(None, description=_GERMAN_LEVEL)
    error: Optional[str] = Field(None, description="Why the score was not stored")


class ScoresResponse(BaseModel):
    results: list[ScoreOutcome]


class GenerationContext(BaseModel):
    job: Optional[JobDetail] = Field(None, description="The job, with its sanitized description, when job_id was given")
    cv_template: str = Field(description="CV template name, or 'default'")
    cv_max_pages: int = Field(description="Pages of the compiled template; the tailored CV must not exceed it")
    cv_template_tex: str = Field(description="LaTeX source to tailor")
    cv_rules: str
    cover_letter_rules: str
    profile: str
    current_cv_tex: Optional[str] = Field(None, description="LaTeX of the CV that waits for a decision, to revise")
    current_cover_letter_tex: Optional[str] = Field(None, description="LaTeX of its cover letter")


class DraftRequest(BaseModel):
    job_id: Optional[str] = Field(None, max_length=64, description="Existing job to write documents for")
    job: Optional[JobInput] = Field(None, description="New job; title, company and country required")
    score: Optional[ScoreRecord] = Field(None, description="Required when the job has no score yet")
    cv_tex: str = Field(min_length=100, max_length=100_000, description="Complete tailored CV LaTeX source")
    cover_letter_body: str = Field(min_length=200, max_length=10_000,
                                   description="Plain-text body paragraphs separated by blank lines")
    cv_template: Optional[str] = Field(
        None, max_length=50, pattern=CV_TEMPLATE_NAME,
        description="Template name from APPLAI_CV_TEMPLATES; default APPLAI_CV_TEMPLATE",
    )
    revise: bool = Field(False, description="Replace the documents of the job's application that waits for a "
                                            "decision; only when the user asked for it")

    @model_validator(mode="after")
    def _job_id_xor_job(self) -> "DraftRequest":
        if (self.job_id is None) == (self.job is None):
            raise ValueError("Provide exactly one of 'job_id' or 'job'")
        return self


class DraftResponse(BaseModel):
    draft_id: str
    job_id: Optional[str] = Field(None, description="Existing job, or None for a new one created at commit")
    title: str
    company: str
    country: str
    city: str = ""
    score: Optional[float] = None
    score_reasoning: Optional[str] = None
    cv_template: str
    cv_pages: Optional[int] = Field(None, description="Pages in the compiled CV; None if unknown")
    cv_max_pages: int = Field(1, description="Page limit, from the compiled template")
    cover_letter_pages: Optional[int] = None
    warnings: list[str] = Field(default_factory=list)
    committed: bool = False
    is_revision: bool = Field(False, description="Committing replaces the documents of the waiting application")


# ── Company watchlist: public ATS job boards polled by the scrape phase ──

ATS_PATTERN = r"^(?:greenhouse|lever|ashby|smartrecruiters|personio|recruitee|workable)$"
# Dots are allowed here; src/scrapers/ats.py rejects them for ATSs that use the slug as a subdomain
SLUG_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"
HTTPS_URL = r"^https://"


class DetectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=150, description="Company name")
    careers_url: Optional[str] = Field(None, max_length=2000, pattern=HTTPS_URL,
                                       description="Careers page or job board URL; the most reliable way to find the board")


class BoardCandidate(BaseModel):
    ats: str
    slug: str
    found_by: str = Field(description="url: in the careers URL; page: linked from the careers page; "
                                      "guess: guessed from the name and possibly another company's board")
    job_count: int = Field(description="Jobs on the board right now")
    sample_titles: list[str] = Field(description="Up to 3 titles, AI/ML roles first")
    error: Optional[str] = Field(None, description="Why the board could not be read")


class DetectResponse(BaseModel):
    candidates: list[BoardCandidate]


class WatchRequest(BaseModel):
    name: str = Field(min_length=1, max_length=150, description="Company name, used as the jobs' company")
    ats: str = Field(pattern=ATS_PATTERN)
    slug: str = Field(pattern=SLUG_PATTERN, description="Board slug from /watchlist/detect")
    careers_url: Optional[str] = Field(None, max_length=2000, pattern=HTTPS_URL)


class WatchedCompany(BaseModel):
    id: int
    name: str
    ats: str
    slug: str
    careers_url: Optional[str] = None
    active: bool
    added_at: str
    last_checked_at: Optional[str] = Field(None, description="Last scrape that read the board")
    last_job_count: Optional[int] = Field(None, description="Jobs on the board at the last successful read")
    last_relevant_count: Optional[int] = Field(None, description="Of those, jobs whose title passed the pre-filters")
    last_error: Optional[str] = Field(None, description="Error from the last read, if it failed")


class WatchResponse(BaseModel):
    company: WatchedCompany
    added: bool = Field(description="False when the board was already on the watchlist (it is reactivated)")
    job_count: int
    sample_titles: list[str]


class WatchlistResponse(BaseModel):
    count: int
    companies: list[WatchedCompany]


# ── Applications: application status next to the pipeline status ──────────

APP_STATUS_PATTERN = r"^(?:applied|interviewing|offer|accepted|rejected|withdrawn|no_response)$"
PRIORITY_PATTERN = r"^(?:high|medium|low)$"
_DATE_DESCRIPTION = "ISO date or datetime (UTC)"


def _iso_or_none(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    datetime.fromisoformat(v)  # ValueError becomes a 422
    return v


class RegisterRequest(BaseModel):
    """An application: an existing job by job_id, or a new one by company, title and country."""

    job_id: Optional[str] = Field(None, max_length=64, description="Existing job (pipeline, Claude-added or manual)")
    company: str = Field("", max_length=150)
    title: str = Field("", max_length=200)
    country: str = Field("", max_length=10, description="ISO 3166-1 alpha-2 code or REMOTE")
    city: str = Field("", max_length=100)
    source_url: Optional[str] = Field(None, max_length=2000, description="Posting URL")
    jd_text: Optional[str] = Field(None, max_length=50_000, description="Job description, stored on a new job")
    folder_path: Optional[str] = Field(None, max_length=300,
                                       description="Folder relative to job_applications/, e.g. germany/Helsing/AI_Engineer")
    status: Optional[str] = Field("applied", pattern=APP_STATUS_PATTERN,
                                  description="Application status; null registers it as not sent yet")
    applied_at: Optional[str] = Field(None, description=f"When it was sent, {_DATE_DESCRIPTION}; default now")
    priority: Optional[str] = Field(None, pattern=PRIORITY_PATTERN)
    note: Optional[str] = Field(None, max_length=2000)

    @field_validator("applied_at")
    @classmethod
    def _check_date(cls, v: Optional[str]) -> Optional[str]:
        return _iso_or_none(v)

    @field_validator("country")
    @classmethod
    def _upper_country(cls, v: str) -> str:
        return v.strip().upper()

    @model_validator(mode="after")
    def _job_id_or_job(self) -> "RegisterRequest":
        if self.job_id is None:
            if not (self.company.strip() and self.title.strip() and self.country):
                raise ValueError("Provide 'job_id', or 'company', 'title' and 'country'")
            if not re.fullmatch(COUNTRY_PATTERN, self.country):
                raise ValueError("'country' must be an ISO alpha-2 code or REMOTE")
        return self


class StatusRequest(BaseModel):
    status: str = Field(pattern=APP_STATUS_PATTERN)
    changed_at: Optional[str] = Field(None, description=f"When it changed, {_DATE_DESCRIPTION}; default now")
    note: Optional[str] = Field(None, max_length=2000)
    priority: Optional[str] = Field(None, pattern=PRIORITY_PATTERN, description="Also set the priority")

    @field_validator("changed_at")
    @classmethod
    def _check_date(cls, v: Optional[str]) -> Optional[str]:
        return _iso_or_none(v)


class LoginRequest(BaseModel):
    key: str = Field(min_length=1, max_length=500, description="The API key")


class DecisionRequest(BaseModel):
    decision: Literal["rejected", "gone"] = Field(description="rejected: not for me; gone: the posting closed")


class ApplicationEvent(BaseModel):
    status: str
    changed_at: Optional[str] = Field(None, description="Null when the date is unknown (imported)")
    origin: str = Field(description="user, import or auto (no reply for 90 days)")
    note: Optional[str] = None


class ApplicationSummary(BaseModel):
    application_id: str
    job_id: str
    company: str
    title: str
    city: Optional[str] = None
    country: Optional[str] = None
    source: str = Field(description="Job origin: a scraper name, mcp (added by Claude) or manual (hand-prepared)")
    source_url: Optional[str] = None
    pipeline_status: str = Field(description="The job's pipeline status (new … delivered/approved/rejected/skipped)")
    score: Optional[float] = None
    app_status: Optional[str] = Field(None, description="Application status; null means not sent yet")
    applied_at: Optional[str] = None
    applied_at_estimated: bool = Field(False, description="applied_at was inferred from file dates")
    status_changed_at: Optional[str] = None
    priority: Optional[str] = None
    folder_path: Optional[str] = Field(None, description="Documents folder relative to job_applications/")
    user_decision: Optional[str] = Field(None, description="approved (sent), rejected (not for me) or gone "
                                                           "(posting closed); null while it waits")
    decision_at: Optional[str] = None
    generated_at: Optional[str] = None
    last_activity: Optional[str] = None


class ApplicationWithHistory(ApplicationSummary):
    description: Optional[str] = Field(None, description="Job description")
    events: list[ApplicationEvent]


class ApplicationListResponse(BaseModel):
    count: int
    applications: list[ApplicationSummary]


class ApplicationMatch(BaseModel):
    application: ApplicationSummary
    company_similarity: float
    title_similarity: Optional[float] = Field(None, description="Null when no title was given")


class SimilarApplicationsResponse(BaseModel):
    matches: list[ApplicationMatch]


class RegisterResponse(BaseModel):
    application: ApplicationWithHistory
    job_created: bool = Field(description="False when an existing job with the same company+title was reused")
    application_created: bool = Field(description="False when the job's existing application was updated")
    status_changed: bool
    filing_error: Optional[str] = Field(None, description="Why its generated documents were not filed")


class StatusResponse(BaseModel):
    application: ApplicationWithHistory
    changed: bool = Field(description="False when it already had that status")
    filing_error: Optional[str] = Field(None, description="Why its generated documents were not filed")


class UnregisteredFolder(BaseModel):
    path: str
    country: str
    company: str
    role: Optional[str] = None
    last_modified: str


class UnregisteredFoldersResponse(BaseModel):
    count: int
    folders: list[UnregisteredFolder]


# ── Application forms ─────────────────────────────────────────────────────

FormFieldType = Literal["text", "textarea", "email", "phone", "date", "number", "file", "select", "multiselect",
                        "boolean", "location", "unsupported", "note"]


class FormField(BaseModel):
    key: str = Field(description="Identifies the field in answers")
    label: str
    type: FormFieldType = Field(description="location and unsupported fields are left for the user; note is text "
                                            "the company shows, without an answer")
    required: bool
    options: list[str] = Field(default_factory=list, description="For select and multiselect: the allowed values")
    description: str = ""


class FormAnswer(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    value: str | list[str] = Field(description="Empty when the user should fill the field by hand")
    policy: Literal["always", "if_required"] = Field(
        "always", description="if_required fills an optional question only when the form requires it")
    reasoning: str = Field("", max_length=4000, description="Why this answer; shown to the user")
    sources: list[str] = Field(default_factory=list, max_length=20)
    source: Literal["claude", "profile"] = "claude"

    @field_validator("value")
    @classmethod
    def _limit(cls, v: str | list[str]) -> str | list[str]:
        if (isinstance(v, str) and len(v) > 10_000) or (isinstance(v, list) and len(v) > 50):
            raise ValueError("value is too long")
        return v

    @field_validator("sources")
    @classmethod
    def _short_sources(cls, v: list[str]) -> list[str]:
        if any(len(s) > 500 for s in v):
            raise ValueError("each source is at most 500 characters")
        return v


class FormContext(BaseModel):
    application_id: str
    job_id: str
    company: str
    title: str
    city: Optional[str] = None
    country: str
    score: Optional[float] = None
    score_reasoning: Optional[str] = None
    description: str = Field(description="The job description, sanitized")
    salary_info: str = Field("", description="Pay stated by the job board or the ATS, if any")
    ats: Optional[str] = None
    apply_url: Optional[str] = None
    fields: list[FormField] = Field(default_factory=list)
    defaults: list[FormAnswer] = Field(default_factory=list, description="Answers prefilled from the profile")
    answers: list[FormAnswer] = Field(default_factory=list, description="Answers already recorded")
    profile: str
    rules: str
    unavailable: Optional[str] = Field(None, description="Why there is no form to answer; then nothing else applies")


class FormAnswersRequest(BaseModel):
    answers: list[FormAnswer] = Field(max_length=200)
    revise: bool = Field(False, description="Replace recorded answers; only when the user asked for it")


class FormPlanEntry(BaseModel):
    key: str
    label: str
    type: FormFieldType
    required: bool
    value: Optional[str | list[str]] = None
    value_us: Optional[str] = Field(None, description="Dates as MM/DD/YYYY, for forms that take them that way")
    option_index: Optional[list[int]] = Field(None, description="The chosen options' positions, for forms that show "
                                                                "them in another language")
    prepared: Optional[str | list[str]] = Field(None, description="The answer kept back for an optional question")
    reasoning: Optional[str] = None


class FormAnswersResponse(BaseModel):
    application_id: str
    fill: list[FormPlanEntry] = Field(description="Fields the filler fills")
    left_empty: list[FormPlanEntry] = Field(description="Optional sensitive questions, prepared but left empty")
    missing: list[FormPlanEntry] = Field(description="Required fields without an answer: the user fills them")
    by_hand: list[FormPlanEntry] = Field(description="Fields the filler can't set")


class FillLinkResponse(BaseModel):
    url: str = Field(description="The form, with a token for this application in the fragment")
    expires_at: str


class FillDocument(BaseModel):
    url: str
    filename: str


class FillData(FormAnswersResponse):
    ats: str
    company: str
    title: str
    documents: dict[str, FillDocument]
    field_keys: list[str] = Field(description="Every field ApplAI read, answered or not")


class FillFieldsReport(BaseModel):
    fields: list[dict[str, str]] = Field(max_length=200, description="Fields found on the page that ApplAI did not list")


class FillSubmittedRequest(BaseModel):
    url: str = Field("", max_length=2000)
    confirmation: str = Field("", max_length=1000, description="The confirmation text the page showed")
