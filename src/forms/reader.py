"""
Read a job's application form from its ATS's public API, so Claude can answer it before the user opens it.

Only reads: Greenhouse's job board API and the GraphQL query Ashby's own job page sends. Nothing is
filled or sent from here; the user's browser fills the form and the user submits it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup

from src.scrapers.ats import valid_slug

SUPPORTED_ATS = ("greenhouse", "ashby")
FIELD_TYPES = ("text", "textarea", "email", "phone", "date", "number", "file", "select", "multiselect",
               "boolean", "location", "unsupported")

_USER_AGENT = "Mozilla/5.0 (compatible; ApplAI/1.1)"
_POSTING_ID = {"greenhouse": re.compile(r"^\d{1,20}$"),
               "ashby": re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")}
_URL_PATTERNS = (
    ("greenhouse", re.compile(r"^https://(?:job-boards|boards)\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/(\d+)")),
    ("ashby", re.compile(r"^https://jobs\.ashbyhq\.com/([A-Za-z0-9._-]+)/([0-9a-f-]{36})", re.IGNORECASE)),
)

_ASHBY_QUERY = """
query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
  jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) {
    id
    scrapeableCompensationSalarySummary
    compensationTierSummary
    applicationForm { ...Form }
    surveyForms { ...Form }
  }
}
fragment Form on FormRender {
  sections {
    isHidden
    fieldEntries { ... on FormFieldEntry { isRequired isHidden descriptionHtml field } }
  }
}
"""
_ASHBY_TYPES = {"String": "text", "Email": "email", "Phone": "phone", "LongText": "textarea", "File": "file",
                "Date": "date", "Boolean": "boolean", "ValueSelect": "select", "MultiValueSelect": "multiselect",
                "Number": "number", "Location": "location"}
_GREENHOUSE_TYPES = {"input_text": "text", "textarea": "textarea", "input_file": "file",
                     "multi_value_single_select": "select", "multi_value_multi_select": "multiselect"}


class FormError(Exception):
    """The form can't be read: an unsupported ATS, a closed posting or an ATS that failed."""


@dataclass(frozen=True)
class Posting:
    ats: str
    slug: str
    posting_id: str

    @property
    def apply_url(self) -> str:
        """The hosted form itself: company career pages around Greenhouse forms redirect or block."""
        if self.ats == "greenhouse":
            return f"https://job-boards.greenhouse.io/embed/job_app?for={self.slug}&token={self.posting_id}"
        return f"https://jobs.ashbyhq.com/{self.slug}/{self.posting_id}/application"


@dataclass
class FormField:
    key: str
    label: str
    type: str
    required: bool
    options: list[str] = field(default_factory=list)
    description: str = ""


@dataclass
class Form:
    posting: Posting
    fields: list[FormField]
    compensation: str = ""


def _valid(ats: str, slug: str, posting_id: str) -> Optional[Posting]:
    if ats in SUPPORTED_ATS and valid_slug(ats, slug) and _POSTING_ID[ats].match(posting_id):
        return Posting(ats, slug, posting_id)
    return None


def locate(source: str, external_id: str, source_url: str) -> Optional[Posting]:
    """The posting on a supported ATS: from a watchlist job's 'ats:slug:id', else from a hosted-form link."""
    if source == "ats":
        parts = (external_id or "").split(":", 2)
        if len(parts) == 3 and (posting := _valid(*parts)):
            return posting
    url = source_url or ""
    for ats, pattern in _URL_PATTERNS:
        if match := pattern.match(url):
            return _valid(ats, match.group(1), match.group(2).lower())
    parts = urlsplit(url)
    if parts.netloc in ("job-boards.greenhouse.io", "boards.greenhouse.io") and parts.path.endswith("/job_app"):
        query = parse_qs(parts.query)
        return _valid("greenhouse", (query.get("for") or [""])[0], (query.get("token") or [""])[0])
    return None


def _text(html: Optional[str]) -> str:
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True) if html else ""


def _label(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "").replace(" ", " ")).strip()


def _greenhouse_fields(data: dict[str, Any]) -> list[FormField]:
    # Demographic and compliance questions are voluntary everywhere, so they are always left to the user
    fields = []
    for question in (data.get("questions") or []) + (data.get("location_questions") or []):
        inputs = [f for f in question.get("fields") or [] if f.get("type") != "input_hidden"]
        if not inputs:
            continue
        first = inputs[0]  # Resume/CV lists the file upload before the paste-in textarea
        key = first["name"].removesuffix("[]")
        kind = _GREENHOUSE_TYPES.get(first.get("type"), "unsupported")
        if key in ("email", "phone", "location"):
            kind = key
        fields.append(FormField(key=key, label=_label(question.get("label")), type=kind,
                                required=bool(question.get("required")),
                                options=[_label(v["label"]) for v in first.get("values") or []],
                                description=_text(question.get("description"))))
    return fields


def _ashby_fields(posting: dict[str, Any]) -> list[FormField]:
    forms = [posting.get("applicationForm")] + list(posting.get("surveyForms") or [])
    fields = []
    for form in filter(None, forms):
        for section in form.get("sections") or []:
            if section.get("isHidden"):
                continue
            for entry in section.get("fieldEntries") or []:
                spec = entry.get("field") or {}
                if entry.get("isHidden") or spec.get("isDeactivated") or not spec.get("path"):
                    continue
                fields.append(FormField(key=spec["path"], label=_label(spec.get("title")),
                                        type=_ASHBY_TYPES.get(spec.get("type"), "unsupported"),
                                        required=bool(entry.get("isRequired")),
                                        options=[_label(v.get("label")) for v in spec.get("selectableValues") or []],
                                        description=_text(entry.get("descriptionHtml"))))
    return fields


def parse_greenhouse(posting: Posting, data: dict[str, Any]) -> Form:
    return Form(posting, _greenhouse_fields(data))


def parse_ashby(posting: Posting, data: dict[str, Any]) -> Form:
    job = (data.get("data") or {}).get("jobPosting")
    if not job:
        raise FormError("The posting is closed or no longer on Ashby")
    compensation = job.get("scrapeableCompensationSalarySummary") or job.get("compensationTierSummary") or ""
    return Form(posting, _ashby_fields(job), compensation=_label(compensation))


def read_form(posting: Posting, client: Optional[httpx.Client] = None) -> Form:
    """The posting's questions as the hosted form shows them. Raises FormError."""
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                                    timeout=15.0, follow_redirects=True)
    try:
        if posting.ats == "greenhouse":
            resp = client.get(f"https://boards-api.greenhouse.io/v1/boards/{posting.slug}/jobs/{posting.posting_id}",
                              params={"questions": "true"})
            if resp.status_code == 404:
                raise FormError("The posting is closed or no longer on Greenhouse")
            resp.raise_for_status()
            return parse_greenhouse(posting, resp.json())
        resp = client.post("https://jobs.ashbyhq.com/api/non-user-graphql", params={"op": "ApiJobPosting"},
                           json={"operationName": "ApiJobPosting", "query": _ASHBY_QUERY,
                                 "variables": {"organizationHostedJobsPageName": posting.slug,
                                               "jobPostingId": posting.posting_id}})
        resp.raise_for_status()
        return parse_ashby(posting, resp.json())
    except httpx.HTTPError as exc:
        raise FormError(f"{posting.ats} did not answer: {type(exc).__name__}") from exc
    finally:
        if own:
            client.close()
