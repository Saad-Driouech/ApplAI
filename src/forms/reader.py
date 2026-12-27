"""
Read a job's application form from its ATS's public pages, so Claude can answer it before the user opens it.

Only reads: Greenhouse's job board API, the GraphQL queries Ashby's and JOIN's own job pages send, and the
hosted application pages of Lever, Personio and Recruitee. Nothing is filled or sent from here; the user's
browser fills the form and the user submits it.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from src.scrapers.ats import valid_slug
from src.scrapers.single_url import JobFetchError, PageGone, download

# "note" is text the company shows between the questions, not a field
FIELD_TYPES = ("text", "textarea", "email", "phone", "date", "number", "file", "select", "multiselect",
               "boolean", "location", "unsupported", "note")

_USER_AGENT = "Mozilla/5.0 (compatible; ApplAI/1.1)"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_POSTING_ID = {"greenhouse": re.compile(r"^\d{1,20}$"), "ashby": _UUID, "lever": _UUID,
               "personio": re.compile(r"^\d{1,20}$"), "join": re.compile(r"^\d{1,20}-[a-z0-9-]{1,200}$")}
_URL_PATTERNS = (
    # EU boards are also served by the default API and form hosts
    ("greenhouse", re.compile(r"^https://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/(\d+)")),
    ("ashby", re.compile(r"^https://jobs\.ashbyhq\.com/([A-Za-z0-9._-]+)/([0-9a-f-]{36})", re.IGNORECASE)),
    ("lever", re.compile(r"^https://jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9._-]+)/([0-9a-f-]{36})", re.IGNORECASE)),
    ("personio", re.compile(r"^https://([A-Za-z0-9-]+)\.jobs\.personio\.(?:de|com)/job/(\d+)")),
    ("join", re.compile(r"^https://join\.com/companies/([A-Za-z0-9_-]+)/(\d+-[A-Za-z0-9-]+)")),
)
_LEVER_EU_HOST = "jobs.eu.lever.co"
_GREENHOUSE_HOST = re.compile(r"^(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io$")
_ARBEITNOW_JOB = re.compile(r"^(https://www\.arbeitnow\.(?:com|nl|co\.uk|ch|fr)/jobs/companies/[^/?#]+/[^/?#]+)/?(?:[?#]|$)")
# Recruitee serves career sites on {company}.recruitee.com and on the company's own domain
_RECRUITEE_OFFER = re.compile(r"^https://((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})/o/([a-z0-9][a-z0-9-]{0,200})(?:/c/new)?/?(?:[?#]|$)")
_RECRUITEE_FORM = '<form id="offer-application-form"'
_LABEL_CHARS = 200
_MAX_PAGE_BYTES =8 * 1024 * 1024  # career sites inline their styles and translations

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
                "Number": "number", "Location": "location", "Url": "text"}
_GREENHOUSE_TYPES = {"input_text": "text", "textarea": "textarea", "input_file": "file",
                     "multi_value_single_select": "select", "multi_value_multi_select": "multiselect"}
# Personio's money and duration fields are an amount box plus unit dropdowns; the filler picks EUR per year
# and months, so the answer is only the number
_PERSONIO_TYPES = {"text": "text", "option": "select", "multiselect": "multiselect", "date": "date",
                   "money": "number", "duration": "number"}
_PERSONIO_HINTS = {"text": "At most 255 characters.", "money": "Gross EUR per year, digits only.",
                   "duration": "In months, a whole number."}
# JOIN asks one thing per page, /apply/{step}; the field keys are those step names
_JOIN_QUERY = """
query JobScreeningQuestions($input: JobScreeningQuestionsInput!) {
  jobScreeningQuestions(input: $input) {
    questions { question options type position isRequired questionClass }
  }
}
"""
_JOIN_IDS = re.compile(r"\bjobId:(\d+),companyId:(\d+)")  # the page's own job id can differ from the address
_JOIN_DOCUMENT = re.compile(r'\{type:"([A-Z_]+)",constraint:"(REQUIRED|OPTIONAL)"\}')
_JOIN_DOCUMENTS = {"CV": ("cv", "CV"), "COVER_LETTER": ("coverLetter", "Cover letter")}
_JOIN_STEPS = {"WORK_AUTHORIZATION": "workAuthorization", "AVAILABILITY": "startAvailability",
               "SALARY_EXPECTATION": "salaryExpectation"}
_JOIN_TYPES = {"SINGLE_CHOICE": "select", "MULTI_CHOICE": "multiselect", "BOOLEAN": "boolean",
               "INTEGER": "number", "TEXT": "textarea"}
_JOIN_HINTS = {
    "WORK_AUTHORIZATION": "The options mean, in this order: citizen or permanent right to work; a permit for any "
                          "employer until it expires; a permit tied to the current employer; needs sponsorship.",
    "SALARY_EXPECTATION": "Gross EUR per year, digits only.",
}
_NEXT_CHUNK =re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')


class FormError(Exception):
    """The form can't be read: an unsupported ATS, a closed posting or an ATS that failed."""


class PostingClosed(FormError):
    """The posting is no longer on its site."""

    def __init__(self, site: str):
        super().__init__(f"The posting is closed or no longer on {site}")


@dataclass(frozen=True)
class Posting:
    ats: str
    slug: str  # the board; on Recruitee the career site's host
    posting_id: str
    eu: bool = False  # Lever boards on its EU instance

    @property
    def apply_url(self) -> str:
        """The hosted form itself: company career pages around Greenhouse forms redirect or block."""
        if self.ats == "greenhouse":
            return f"https://job-boards.greenhouse.io/embed/job_app?for={self.slug}&token={self.posting_id}"
        if self.ats == "lever":
            host = _LEVER_EU_HOST if self.eu else "jobs.lever.co"
            return f"https://{host}/{self.slug}/{self.posting_id}/apply"
        if self.ats == "personio":
            # In English, so the page shows the labels and options the form was read with
            return f"https://{self.slug}.jobs.personio.de/job/{self.posting_id}/apply?language=en"
        if self.ats == "recruitee":
            return f"https://{self.slug}/o/{self.posting_id}/c/new"
        if self.ats == "join":
            return f"https://join.com/companies/{self.slug}/{self.posting_id}/apply"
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
    apply_url: str = ""  # where the form was found, when that is not the posting's own address

    def __post_init__(self) -> None:
        self.apply_url = self.apply_url or self.posting.apply_url


def _valid(ats: str, slug: str, posting_id: str, eu: bool = False) -> Optional[Posting]:
    if ats in _POSTING_ID and valid_slug(ats, slug) and _POSTING_ID[ats].match(posting_id):
        return Posting(ats, slug, posting_id, eu=eu and ats == "lever")
    return None


def locate(source: str, external_id: str, source_url: str) -> Optional[Posting]:
    """The posting on a supported ATS: from a watchlist job's 'ats:slug:id', else from a hosted-form link."""
    url = source_url or ""
    eu = urlsplit(url).netloc == _LEVER_EU_HOST
    if source == "ats":
        parts = (external_id or "").split(":", 2)
        if len(parts) == 3 and (posting := _valid(*parts, eu=eu)):
            return posting
    for ats, pattern in _URL_PATTERNS:
        if match := pattern.match(url):
            return _valid(ats, match.group(1), match.group(2).lower(), eu=eu)
    parts = urlsplit(url)
    if _GREENHOUSE_HOST.match(parts.netloc) and parts.path.endswith("/job_app"):
        query = parse_qs(parts.query)
        return _valid("greenhouse", (query.get("for") or [""])[0], (query.get("token") or [""])[0])
    if match := _RECRUITEE_OFFER.match(url):
        return Posting("recruitee", match.group(1).lower(), match.group(2))
    return None


def _fetch_page(url: str, site: str) -> tuple[str, str]:
    """(final URL, page) through the downloader that refuses non-public addresses. Raises FormError."""
    try:
        return download(url, _MAX_PAGE_BYTES)
    except PageGone as exc:
        raise PostingClosed(site) from exc
    except (JobFetchError, httpx.HTTPError) as exc:
        raise FormError(f"{site} did not answer: {exc or type(exc).__name__}") from exc


def resolve(source: str, source_url: str) -> Optional[str]:
    """Where the apply link of an Arbeitnow job leads, or None for other jobs. Raises FormError."""
    match = _ARBEITNOW_JOB.match(source_url or "") if source == "arbeitnow" else None
    if match is None:
        return None
    url, _ = _fetch_page(f"{match.group(1)}/apply", "Arbeitnow")
    parts = urlsplit(url)
    # Greenhouse sends closed postings to the company's board
    if _GREENHOUSE_HOST.match(parts.netloc) and "error" in parse_qs(parts.query):
        raise PostingClosed("Greenhouse")
    return url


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


def _lever_templates(form: Tag) -> dict[str, list[dict[str, Any]]]:
    """Each custom card's field specs by card id; the card's inputs are named cards[id][field{index}]."""
    templates = {}
    for node in form.select('input[name$="[baseTemplate]"]'):
        match = re.fullmatch(r"cards\[([0-9a-f-]{36})\]\[baseTemplate\]", node.get("name", ""))
        try:
            spec = json.loads(node.get("value") or "{}")
        except ValueError:
            continue
        if match and isinstance(spec, dict):
            templates[match.group(1)] = spec.get("fields") or []
    return templates


def _lever_description(templates: dict[str, list[dict[str, Any]]], key: str) -> str:
    match = re.fullmatch(r"cards\[([0-9a-f-]{36})\]\[field(\d+)\]", key)
    specs = templates.get(match.group(1), []) if match else []
    if match and int(match.group(2)) < len(specs):
        return _text(specs[int(match.group(2))].get("description"))
    return ""


def _lever_kind(el: Tag, key: str, inputs: list[Tag]) -> str:
    if el.name in ("select", "textarea"):
        return "textarea" if el.name == "textarea" else "select"
    kind = el.get("type") or "text"
    if kind == "checkbox":
        return "boolean" if key.startswith("consent[") and len(inputs) == 1 else "multiselect"
    if key in ("phone", "location"):
        return key
    return {"radio": "select", "file": "file", "email": "email", "text": "text"}.get(kind, "unsupported")


def _answer_text(el: Tag) -> str:
    """What a checkbox or radio button shows next to it."""
    label = el.find_parent("label")
    shown = (label.select_one(".application-answer-alternative") or label) if label else None
    return _label(shown.get_text(" ") if shown else "") or _label(el.get("value"))


def _lever_fields(form: Tag) -> list[FormField]:
    # The voluntary EEO survey is left to the user, as on Greenhouse
    templates = _lever_templates(form)
    fields, seen = [], set()
    for li in form.select("li.application-question"):
        if li.find_parent(class_="eeo-section"):
            continue
        el = next((n for n in li.find_all(["input", "select", "textarea"])
                   if n.get("name") and n.get("type") != "hidden"), None)
        if el is None or el["name"] in seen or el["name"].startswith(("eeo[", "surveysResponses")):
            continue
        key = el["name"]
        seen.add(key)
        inputs = [n for n in li.find_all("input", attrs={"name": key}) if n.get("type") in ("checkbox", "radio")]
        kind = _lever_kind(el, key, inputs)
        required = bool(li.select_one(".required, .required-field")) or el.has_attr("required")
        label_node = li.select_one(".application-label")
        if label_node:
            for mark in label_node.select(".required"):
                mark.extract()
        label = _label(label_node.get_text(" ") if label_node else "") or (_answer_text(inputs[0]) if inputs else key)
        if el.name == "select":
            options = [_label(o.get_text(" ")) for o in el.find_all("option") if o.get("value")]
        elif kind in ("select", "multiselect"):
            options = [_answer_text(n) for n in inputs]
        else:
            options = []
        fields.append(FormField(key=key, label=label, type=kind, required=required, options=options,
                                description=_lever_description(templates, key)))
    for box in form.select("textarea[name=comments]"):
        section = box.find_parent(class_="section")
        heading = section.find("h4") if section else None
        label = _label(heading.get_text(" ")) if heading else "Additional information"
        fields.append(FormField(key="comments", label=label, type="textarea", required=box.has_attr("required"),
                                description=_label(box.get("placeholder"))))
    return fields


def parse_lever(posting: Posting, page: str) -> Form:
    form = BeautifulSoup(page, "html.parser").find("form", id="application-form")
    if form is None:
        raise PostingClosed("Lever")
    return Form(posting, _lever_fields(form))


def _personio_form(page: str) -> Optional[dict[str, Any]]:
    """The form spec in the data the Next.js page streams to the browser."""
    payload = "".join(json.loads(m.group(1)) for m in _NEXT_CHUNK.finditer(page))
    start = payload.find('"form":{"fields":')
    if start < 0:
        return None
    try:
        form, _ = json.JSONDecoder().raw_decode(payload, start + len('"form":'))
    except ValueError:
        return None
    return form if isinstance(form, dict) else None


def parse_personio(posting: Posting, page: str) -> Form:
    form = _personio_form(page)
    if form is None:
        raise PostingClosed("Personio")
    fields = []
    for spec in sorted(form.get("fields") or [], key=lambda s: s.get("sortOrder") or 0):
        key, kind = spec.get("name") or "", spec.get("type")
        if not key:
            continue
        mapped = _PERSONIO_TYPES.get(kind, "unsupported")
        if key == "email":
            mapped = "email"
        elif key in ("phone", "application.phone"):
            mapped = "phone"
        options = spec.get("options")
        fields.append(FormField(key=key, label=_label(spec.get("label")), type=mapped,
                                required=bool(spec.get("required")),
                                options=[_label(v) for v in options.values()] if isinstance(options, dict) else [],
                                description=_PERSONIO_HINTS.get(kind, "") if mapped not in ("email", "phone") else ""))
    for doc in sorted(form.get("documentCategories") or [], key=lambda d: d.get("sortOrder") or 0):
        if doc.get("name"):
            fields.append(FormField(key=f"documents.{doc['name']}", label=_label(doc.get("label")), type="file",
                                    required=bool(doc.get("required"))))
    return Form(posting, fields)


def _recruitee_key(el: Tag) -> str:
    """The input's name; video questions only have it in their id."""
    match = re.match(r"input-(candidate\..+?)-radix", el.get("id") or "")
    return el.get("name") or (match.group(1) if match else "")


def _recruitee_kind(el: Tag, key: str) -> str:
    if key == "candidate.photo" or not el.get("name"):
        return "unsupported"
    if el.name in ("select", "textarea"):
        return el.name
    kind = el.get("type") or "text"
    if kind in ("radio", "checkbox"):
        if key.endswith((".flag", ".consent")):
            return "boolean"
        return "select" if kind == "radio" else "multiselect"
    return {"tel": "phone"}.get(kind, kind if kind in ("text", "email", "date", "number", "file") else "unsupported")


def _recruitee_label(form: Tag, el: Tag) -> str:
    if el.get("type") == "checkbox" and _recruitee_kind(el, _recruitee_key(el)) == "boolean":
        node = el.find_next_sibling("div")  # a consent box: its text follows it
    elif el.get("type") in ("radio", "checkbox"):
        fieldset = el.find_parent("fieldset")
        node = fieldset.find("legend") if fieldset else None
    else:
        node = form.find("label", attrs={"for": el.get("id")})
    text = _label(node.get_text(" ").replace("\ufeff", "")) if node else ""
    return re.sub(r"\s*\*$", "", text)


def _recruitee_fields(form: Tag) -> list[FormField]:
    fields, seen = [], set()
    for el in form.find_all(["input", "select", "textarea"]):
        key = _recruitee_key(el)
        if el.get("type") == "hidden":
            # Every question starts with its hidden id; one without inputs is text from the company
            if key.endswith(".openQuestionId") and len(el.parent.find_all(["input", "select", "textarea"])) == 1:
                fields.append(FormField(key=f"note.{el.get('value')}", label=_label(el.parent.get_text(" ")),
                                        type="note", required=False))
            continue
        if not key or key in seen:
            continue
        seen.add(key)
        kind, text = _recruitee_kind(el, key), _recruitee_label(form, el)
        label = text if len(text) <= _LABEL_CHARS else text[:_LABEL_CHARS].rstrip() + "…"
        description = text if label != text else ""
        options = []
        if kind == "select" and el.name == "select":
            options = [_label(o.get_text(" ")) for o in el.find_all("option") if o.get("value")]
        elif kind in ("select", "multiselect"):
            options = [_label(o.get_text(" ")) for n in form.find_all("input", attrs={"name": key})
                       if (o := form.find("label", attrs={"for": n.get("id")}))]
        elif kind == "number":
            unit = _label(el.parent.get_text(" "))
            description = f"Digits only, in {unit}." if unit else "Digits only."
        fields.append(FormField(key=key, label=label or key, type=kind, required=el.has_attr("required"),
                                options=options, description=description))
    return fields


def parse_recruitee(posting: Posting, page: str, url: str = "") -> Form:
    start = page.find(_RECRUITEE_FORM)
    if start < 0:
        raise PostingClosed("Recruitee")
    form = BeautifulSoup(page[start:page.find("</form>", start)], "html.parser").form
    return Form(posting, _recruitee_fields(form), apply_url=url)


def parse_join(posting: Posting, page: str, data: dict[str, Any]) -> Form:
    # Contact details come from the user's JOIN account
    fields = [FormField(key=_JOIN_DOCUMENTS[kind][0], label=_JOIN_DOCUMENTS[kind][1], type="file",
                        required=constraint == "REQUIRED")
              for kind, constraint in dict(_JOIN_DOCUMENT.findall(page)).items() if kind in _JOIN_DOCUMENTS]
    if not any(f.key == "cv" for f in fields):
        fields.insert(0, FormField(key="cv", label="CV", type="file", required=True))
    questions = ((data.get("data") or {}).get("jobScreeningQuestions") or {}).get("questions")
    if questions is None:
        raise FormError("JOIN did not return the questions")
    for q in sorted(questions, key=lambda q: q.get("position") or 0):
        group = q.get("questionClass") or ""
        kind = _JOIN_TYPES.get(q.get("type"), "unsupported")
        fields.append(FormField(key=_JOIN_STEPS.get(group) or f"question-{q['position']}", label=_label(q.get("question")),
                                type=kind, required=bool(q.get("isRequired")),
                                options=[_label(o) for o in q.get("options") or []] if "select" in kind else [],
                                description=_JOIN_HINTS.get(group, "Digits only." if kind == "number" else "")))
    return Form(posting, fields)


def _read_join(posting: Posting, client: httpx.Client) -> Form:
    _, page = _fetch_page(posting.apply_url, "JOIN")
    ids = _JOIN_IDS.search(page)
    if ids is None:
        raise FormError("JOIN's application page could not be read")
    variables = {"input": {"jobId": int(ids.group(1)), "companyId": int(ids.group(2)),
                           "paginationPage": {"page": 1, "pageSize": 100}}}
    data: dict[str, Any] = {}
    for attempt in range(2):  # now and then it answers without data
        if attempt:
            time.sleep(1)
        resp = client.post("https://join.com/candidate-api/graphql", params={"operationName": "JobScreeningQuestions"},
                           json={"operationName": "JobScreeningQuestions", "query": _JOIN_QUERY, "variables": variables})
        resp.raise_for_status()
        data = resp.json()
        if data.get("data"):
            break
    return parse_join(posting, page, data)


def parse_greenhouse(posting: Posting, data: dict[str, Any]) -> Form:
    return Form(posting, _greenhouse_fields(data))


def parse_ashby(posting: Posting, data: dict[str, Any]) -> Form:
    job = (data.get("data") or {}).get("jobPosting")
    if not job:
        raise PostingClosed("Ashby")
    compensation = job.get("scrapeableCompensationSalarySummary") or job.get("compensationTierSummary") or ""
    return Form(posting, _ashby_fields(job), compensation=_label(compensation))


def read_form(posting: Posting, client: Optional[httpx.Client] = None) -> Form:
    """The posting's questions as the hosted form shows them. Raises FormError."""
    if posting.ats == "recruitee":
        url, page = _fetch_page(posting.apply_url, "Recruitee")  # may be a company's own domain
        return parse_recruitee(posting, page, url)
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                                    timeout=15.0, follow_redirects=True)
    try:
        if posting.ats == "join":
            return _read_join(posting, client)
        if posting.ats == "greenhouse":
            resp = client.get(f"https://boards-api.greenhouse.io/v1/boards/{posting.slug}/jobs/{posting.posting_id}",
                              params={"questions": "true"})
            if resp.status_code == 404:
                raise PostingClosed("Greenhouse")
            resp.raise_for_status()
            return parse_greenhouse(posting, resp.json())
        if posting.ats in ("lever", "personio"):
            resp = client.get(posting.apply_url, headers={"Accept": "text/html"})
            if resp.status_code == 404:
                raise PostingClosed(posting.ats.capitalize())
            resp.raise_for_status()
            parse = parse_lever if posting.ats == "lever" else parse_personio
            return parse(posting, resp.text)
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
