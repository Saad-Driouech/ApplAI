"""Tests for src/forms: finding and reading the forms of each ATS, checking answers and the fill plan."""
import functools
import json
import socket
from pathlib import Path

import httpx
import pytest

import src.database as db
from src.forms import answers as fa
from src.forms import service
from src.forms.reader import (FormError, FormField, Posting, locate, parse_ashby, parse_greenhouse, parse_lever,
                              parse_join, parse_personio, parse_recruitee, read_form, resolve)
from src.scrapers import single_url
from tests.test_api_jobs import _insert, cfg  # noqa: F401  (cfg is a fixture)
from tests.test_sent_and_dismissed import waiting_application

FIXTURES = Path(__file__).parent / "fixtures" / "forms"
SUMUP = Posting("greenhouse", "sumup", "8712443002")
TACTO = Posting("ashby", "tacto", "6b175aec-f934-4e19-9c0a-3bbc6c3b4825")
PIGMENT = Posting("lever", "pigment", "89f7a9d0-a339-4cb0-97a9-875694d1e762")
NETLIGHT = Posting("lever", "netlight", "db1dae89-5298-47f4-9021-55af495ed747")
PERSONIO = Posting("personio", "personio", "2919688")
SMAROBIX = Posting("join", "smarobixcom", "17067198-ai-engineer-m-f-d")
QUANTUM = Posting("recruitee", "career.quantum-systems.com", "senior-machine-learning-engineer-mfd-3")


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _page(name):
    return (FIXTURES / name).read_text()


def _by_key(form):
    return {f.key: f for f in form.fields}


class TestLocate:
    @pytest.mark.parametrize("source,external_id,url,expected", [
        ("ats", "greenhouse:sumup:8712443002", "https://sumup.com/careers/positions/8712443002", SUMUP),
        ("ats", "ashby:tacto:6b175aec-f934-4e19-9c0a-3bbc6c3b4825", "", TACTO),
        ("mcp", "x", "https://job-boards.greenhouse.io/sumup/jobs/8712443002?gh_src=li", SUMUP),
        ("mcp", "x", "https://boards.greenhouse.io/embed/job_app?for=sumup&token=8712443002", SUMUP),
        ("mcp", "x", "https://job-boards.eu.greenhouse.io/sumup/jobs/8712443002?utm_source=arbeitnow.com", SUMUP),
        ("mcp", "x", "https://job-boards.eu.greenhouse.io/embed/job_app?for=sumup&token=8712443002", SUMUP),
        ("mcp", "x", "https://jobs.ashbyhq.com/tacto/6B175AEC-F934-4E19-9C0A-3BBC6C3B4825/application", TACTO),
        ("ats", f"lever:pigment:{PIGMENT.posting_id}", f"https://jobs.lever.co/pigment/{PIGMENT.posting_id}", PIGMENT),
        ("mcp", "x", f"https://jobs.lever.co/pigment/{PIGMENT.posting_id}/apply?lever-source=LinkedIn", PIGMENT),
        ("ats", "personio:personio:2919688", "https://personio.jobs.personio.de/job/2919688", PERSONIO),
        ("mcp", "x", "https://personio.jobs.personio.com/job/2919688?language=de&display=en", PERSONIO),
        ("ats", "recruitee:quantumsystemsgmbh:2813734", f"https://{QUANTUM.slug}/o/{QUANTUM.posting_id}", QUANTUM),
        ("", "", f"https://{QUANTUM.slug}/o/{QUANTUM.posting_id}?utm_source=arbeitnow.com&source=Arbeitnow", QUANTUM),
        ("", "", f"{SMAROBIX.apply_url[:-6]}?pid=a06ced45090ea9b50597", SMAROBIX),
        ("mcp", "x", SMAROBIX.apply_url, SMAROBIX),
        ("mcp", "x", "https://acme.recruitee.com/o/ai-engineer/c/new",Posting("recruitee", "acme.recruitee.com", "ai-engineer")),
    ])
    def test_found(self, source, external_id, url, expected):
        assert locate(source, external_id, url) == expected

    def test_lever_eu_boards_keep_their_host(self):
        url = f"https://jobs.eu.lever.co/acme/{PIGMENT.posting_id}"
        for posting in (locate("ats", f"lever:acme:{PIGMENT.posting_id}", url), locate("mcp", "x", url)):
            assert posting.eu and posting.apply_url == f"{url}/apply"

    @pytest.mark.parametrize("source,external_id,url", [
        ("ats", "lever:pigment:not-a-uuid", "https://jobs.lever.co/pigment/x"),
        ("ats", "personio:a.b:2919688", ""),
        ("ats", "greenhouse:sumup:not-a-number", ""),
        ("ats", "greenhouse:../etc:1", ""),
        ("mcp", "x", "https://job-boards.greenhouse.io.evil.com/acme/jobs/123"),
        ("mcp", "x", "https://sumup.com/careers/positions/8712443002?gh_jid=8712443002"),
        ("manual", "x", ""),
        ("ats", "recruitee:acme:123", ""),
        ("mcp", "x", "https://10.0.0.5/o/ai-engineer"),
        ("mcp", "x", "https://acme.recruitee.com:8443/o/ai-engineer"),
        ("mcp", "x", "https://acme.recruitee.com/o/../admin"),
        ("mcp", "x", "https://join.com/companies/acme"),
        ("mcp", "x", "https://join.com/companies/acme/123"),
    ])
    def test_not_supported(self, source, external_id, url):
        assert locate(source, external_id, url) is None

    def test_apply_urls_are_the_hosted_forms(self):
        assert SUMUP.apply_url == "https://job-boards.greenhouse.io/embed/job_app?for=sumup&token=8712443002"
        assert TACTO.apply_url == f"https://jobs.ashbyhq.com/tacto/{TACTO.posting_id}/application"
        assert PIGMENT.apply_url == f"https://jobs.lever.co/pigment/{PIGMENT.posting_id}/apply"
        assert PERSONIO.apply_url == "https://personio.jobs.personio.de/job/2919688/apply?language=en"


ARBEITNOW = "https://www.arbeitnow.com/jobs/companies/tacto/builder-munich-1"
PUBLIC_HOSTS = {"www.arbeitnow.com", "jobs.ashbyhq.com", "job-boards.greenhouse.io", "join.com",
                "career.quantum-systems.com"}


@pytest.fixture
def web(monkeypatch):
    """Answer the page downloader's requests with a handler; hosts outside PUBLIC_HOSTS are private."""
    def getaddrinfo(host, port, *args, **kwargs):
        address = "93.184.216.34" if host in PUBLIC_HOSTS else "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(single_url.socket, "getaddrinfo", getaddrinfo)

    def install(handler):
        monkeypatch.setattr(single_url.httpx, "Client",
                            functools.partial(httpx.Client, transport=httpx.MockTransport(handler)))
    return install


def _redirect(target, status=200):
    """Arbeitnow's apply link sends the visitor to target, which answers with status."""
    def handler(req):
        if str(req.url) == f"{ARBEITNOW}/apply":
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(status, text="<html></html>")
    return handler


class TestResolve:
    def test_follows_the_apply_link(self, web):
        target = f"https://jobs.ashbyhq.com/tacto/{TACTO.posting_id}/application?utm_source=arbeitnow.com"
        web(_redirect(target))
        assert resolve("arbeitnow", f"{ARBEITNOW}?ref=x") == target
        assert locate("", "", target) == TACTO

    @pytest.mark.parametrize("source,url", [
        ("arbeitnow", "https://evil.com/jobs/companies/a/b"), ("arbeitnow", "https://www.arbeitnow.com/blog/x"),
        ("arbeitnow", ""), ("mcp", ARBEITNOW),
    ])
    def test_other_links_are_not_requested(self, web, source, url):
        web(lambda req: pytest.fail("requested"))
        assert resolve(source, url) is None

    @pytest.mark.parametrize("handler", [
        lambda req: httpx.Response(410),
        _redirect("https://join.com/companies/acme/1", 404),
        _redirect("https://job-boards.greenhouse.io/acme?error=true"),
    ])
    def test_closed(self, web, handler):
        web(handler)
        with pytest.raises(FormError, match="closed"):
            resolve("arbeitnow", ARBEITNOW)

    def test_private_addresses_are_refused(self, web):
        web(_redirect("https://internal.example.com/admin"))
        with pytest.raises(FormError, match="non-public"):
            resolve("arbeitnow", ARBEITNOW)


class TestParse:
    def test_greenhouse(self):
        fields = _by_key(parse_greenhouse(SUMUP, _fixture("greenhouse_sumup.json")))
        assert (fields["first_name"].type, fields["first_name"].required) == ("text", True)
        assert (fields["email"].type, fields["phone"].type, fields["resume"].type) == ("email", "phone", "file")
        office = fields["question_37795570002"]
        assert office.type == "select" and len(office.options) == 4 and office.required
        # The checkbox's name ends in [] on Greenhouse; the key does not
        assert fields["question_37795569002"].type == "multiselect"
        assert fields["question_37795569002"].options == ["Confirm"]
        assert fields["location"].type == "location"
        assert "latitude" not in fields and "resume_text" not in fields

    def test_ashby_reads_the_survey_form_too(self):
        form = parse_ashby(TACTO, _fixture("ashby_tacto.json"))
        fields = _by_key(form)
        assert fields["_systemfield_resume"].type == "file"
        assert fields["8fa07c8e-4ec0-416d-a269-a499dfe440bc"].type == "date"
        assert fields["a4f7e07d-9c77-45b6-bef5-effb2fa4a96a"].type == "boolean"
        german = fields["039b0d93-4be0-4d6c-ad35-3a6e335ece25"]
        assert german.label == "What is your proficiency in German?"  # non-breaking spaces normalized
        assert german.options == ["C2/Native", "C1", "B2", "B1", "A1/2"]
        consent = fields["_systemfield_data_consent_ack"]
        assert consent.options == ["I agree", "No, I do not agree"] and "contact you" in consent.description

    def test_ashby_link_fields_are_text(self):
        field = {"path": "k", "type": "Url", "title": "LinkedIn\u00a0", "selectableValues": None}
        data = {"data": {"jobPosting": {"applicationForm": {"sections": [
            {"fieldEntries": [{"isRequired": True, "field": field}]}]}}}}
        [f] = parse_ashby(TACTO, data).fields
        assert (f.type, f.label, f.required) == ("text", "LinkedIn", True)

    def test_ashby_closed_posting(self):
        with pytest.raises(FormError):
            parse_ashby(TACTO, {"data": {"jobPosting": None}})

    def test_lever(self):
        fields = _by_key(parse_lever(PIGMENT, _page("lever_pigment.html")))
        assert (fields["resume"].type, fields["resume"].required) == ("file", True)
        assert (fields["name"].label, fields["name"].type, fields["name"].required) == ("Full name", "text", True)
        assert (fields["email"].type, fields["phone"].type, fields["location"].type) == ("email", "phone", "location")
        assert fields["urls[LinkedIn]"].required and not fields["org"].required
        assert fields["opportunityLocationId"].options == ["London", "Paris"]
        assert fields["pronouns"].type == "multiselect" and "Custom" not in fields["pronouns"].options
        work = fields["cards[b224d7ad-7c1c-45c8-a1ee-32481f263157][field0]"]  # radio buttons
        assert (work.type, work.options) == ("select", ["Yes", "No"])
        assert fields["cards[08bd23fd-c814-45b8-85d8-d0125ba72cfe][field2]"].type == "textarea"
        consent = fields["consent[marketing]"]
        assert consent.type == "boolean" and "future job opportunities" in consent.label
        assert not any(k.startswith(("eeo[", "h-captcha", "accountId")) for k in fields)

    def test_lever_card_dropdowns_and_files(self):
        fields = _by_key(parse_lever(NETLIGHT, _page("lever_netlight.html")))
        cv = fields["cards[6528dff1-b5b0-4192-9e1a-b01059b96094][field0]"]
        assert (cv.type, cv.label, cv.required) == ("file", "Your CV", False)
        degree = fields["cards[edf53265-ef66-4df6-856f-9f9eff004afe][field0]"]
        assert degree.type == "select" and degree.required and degree.options[0] == "High School"

    def test_lever_closed_posting(self):
        with pytest.raises(FormError, match="closed"):
            parse_lever(PIGMENT, "<html><body>Not found</body></html>")

    def test_personio(self):
        form = parse_personio(PERSONIO, _page("personio_personio.html"))
        fields = _by_key(form)
        assert [f.key for f in form.fields][:3] == ["first_name", "last_name", "email"]
        assert (fields["email"].type, fields["application.phone"].type) == ("email", "phone")
        german = fields["language_skills_german"]
        assert german.type == "select" and german.options[0] == "A1 (Beginner)" and german.required
        assert fields["preferred_work_location"].type == "multiselect"
        assert fields["do_you_currently_have_the_legal_right_to_work_in_the_country_where_this_job_is_located"]\
            .options == ["Yes", "No"]
        salary, notice = fields["application.expected_salary"], fields["application.notice_period"]
        assert (salary.type, notice.type) == ("number", "number")
        assert "EUR per year" in salary.description and "months" in notice.description
        assert (fields["documents.cv"].type, fields["documents.cv"].label) == ("file", "CV")

    def test_personio_closed_posting(self):
        with pytest.raises(FormError, match="closed"):
            parse_personio(PERSONIO, "<html><script>self.__next_f.push([1,\"0:{}\"])</script></html>")


class TestRecruitee:
    def _fields(self, name):
        return _by_key(parse_recruitee(QUANTUM, _page(f"recruitee_{name}.html")))

    def test_contact_details_and_questions(self):
        fields = self._fields("quantum_systems")
        q = "candidate.openQuestionAnswers."
        assert {k: (f.type, f.required) for k, f in fields.items()} == {
            "candidate.name": ("text", True), "candidate.email": ("email", True), "candidate.phone": ("phone", True),
            "candidate.photo": ("unsupported", False), "candidate.cv": ("file", True),
            "candidate.coverLetterFile": ("file", False),
            f"{q}7714737.content": ("date", True), f"{q}7714738.content": ("number", True),
            f"{q}7714739.flag": ("boolean", True), f"{q}7714740.flag": ("boolean", True),
            f"{q}7714741.content": ("textarea", True), f"{q}7714742.file": ("file", False),
            f"{q}7714743.content": ("select", False), f"{q}7714744.content": ("select", False),
            f"{q}7714745.content": ("text", False), f"{q}7714746.flag": ("boolean", True),
            "note.7714747": ("note", False), f"{q}7714748.multiContent": ("multiselect", False),
        }
        assert fields["candidate.name"].label == "Full name"
        assert fields[f"{q}7714738.content"].description == "Digits only, in EUR."
        assert fields[f"{q}7714743.content"].options == ["Yes", "No", "Do not want to answer"]

    def test_locations_show_names_not_ids(self):
        field = self._fields("mlr")["candidate.locations.value"]
        assert (field.type, field.options) == ("multiselect", ["Berlin (Berlin, Berlin, Germany)",
                                                               "Munich (Munich, Bayern, Germany)"])

    def test_consent_boxes(self):
        legal = self._fields("anywherenow")["candidate.openQuestionAnswers.7672101.flag"]
        assert (legal.type, legal.required) == ("boolean", True)
        assert legal.label.startswith("Consent By applying") and legal.label.endswith("…")
        assert "after which it will be deleted" in legal.description
        assert self._fields("intersnack")["candidate.agreements.1.consent"].label == "Privacy Policy (intersnack-it.com)"

    def test_notes_and_video_questions(self):
        fields = self._fields("tether")
        assert "do not use AI tools" in fields["note.7106697"].label
        video = fields["candidate.openQuestionAnswers.7106698.content"]
        assert (video.type, video.label) == ("unsupported", "Why are you interested in working at Tether?")

    def test_page_is_read_from_the_company_domain(self, web):
        final = f"https://{QUANTUM.slug}/o/{QUANTUM.posting_id}/c/new"
        web(lambda req: httpx.Response(200, text=_page("recruitee_quantum_systems.html")) if str(req.url) == final
            else httpx.Response(302, headers={"location": final}))
        form = read_form(QUANTUM)
        assert form.apply_url == final and len(form.fields) == 18

    def test_closed_or_not_recruitee(self, web):
        web(lambda req: httpx.Response(404))
        with pytest.raises(FormError, match="closed or no longer on Recruitee"):
            read_form(QUANTUM)
        web(lambda req: httpx.Response(200, text="<html>Our jobs</html>"))
        with pytest.raises(FormError, match="closed or no longer on Recruitee"):
            read_form(QUANTUM)

    def test_private_addresses_are_refused(self, web):
        web(lambda req: pytest.fail("requested"))
        with pytest.raises(FormError, match="non-public"):
            read_form(Posting("recruitee", "intranet.example.com", "x"))


JOIN_PAGE = ('<script>x={flow:$R[49]={jobId:16900517,companyId:190473,companySlug:"smarobixcom"},documentsConfig:$R[319]='
             '[$R[320]={type:"CV",constraint:"REQUIRED"},$R[321]={type:"COVER_LETTER",constraint:"OPTIONAL"}]}</script>')


class TestJoin:
    def _client(self, seen):
        def handler(req):
            seen.append((str(req.url), json.loads(req.content)["variables"]["input"]))
            return httpx.Response(200, json=_fixture("join_smarobix.json"))
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_keys_are_the_steps_of_the_form(self, web):
        web(lambda req: httpx.Response(200, text=JOIN_PAGE))
        seen = []
        form = read_form(SMAROBIX, self._client(seen))
        assert [(f.key, f.type, f.required) for f in form.fields] == [
            ("cv", "file", True), ("coverLetter", "file", False), ("workAuthorization", "select", True),
            ("startAvailability", "select", True), ("salaryExpectation", "number", False),
            ("question-1001", "select", True), ("question-1002", "select", True), ("question-1003", "multiselect", True)]
        # The page's own job id, not the one in the address
        assert seen == [("https://join.com/candidate-api/graphql?operationName=JobScreeningQuestions",
                         {"jobId": 16900517, "companyId": 190473, "paginationPage": {"page": 1, "pageSize": 100}})]
        fields = _by_key(form)
        assert "until it expires" in fields["workAuthorization"].description
        assert fields["question-1001"].options[1] == "2-3 years"
        got = {k: a.value for k, a in fa.profile_defaults(form.fields, "Jane Doe", "j@x.de", "1").items()}
        assert got == {"cv": "cv", "coverLetter": "cover_letter"}

    def test_an_answer_without_data_is_asked_again(self, web, monkeypatch):
        web(lambda req: httpx.Response(200, text=JOIN_PAGE))
        monkeypatch.setattr("src.forms.reader.time.sleep", lambda s: None)
        replies = [{"data": None}, _fixture("join_smarobix.json")]
        client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=replies.pop(0))))
        assert len(read_form(SMAROBIX, client).fields) == 8 and not replies

    def test_types_the_filler_cannot_set(self):
        questions = [{"question": "Q", "options": None, "type": t, "position": i, "isRequired": False, "questionClass": None}
                     for i, t in enumerate(("DATE", "FILE", "BOOLEAN", "TEXT", "NEW_KIND"), 1)]
        form = parse_join(SMAROBIX, "", {"data": {"jobScreeningQuestions": {"questions": questions}}})
        assert [f.type for f in form.fields] == ["file", "unsupported", "unsupported", "boolean", "textarea", "unsupported"]

    def test_closed_or_unreadable(self, web):
        web(lambda req: httpx.Response(410))
        with pytest.raises(FormError, match="closed or no longer on JOIN"):
            read_form(SMAROBIX, self._client([]))
        web(lambda req: httpx.Response(200, text="<html></html>"))
        with pytest.raises(FormError, match="could not be read"):
            read_form(SMAROBIX, self._client([]))
        with pytest.raises(FormError, match="did not return"):
            parse_join(SMAROBIX, "", {"data": None, "errors": [{}]})

    def test_plan_gives_option_positions(self):
        fields = [_field("workAuthorization", type="select", required=True, options=["A", "B", "C"]),
                  _field("question-1003", type="multiselect", required=True, options=["A", "B", "C"])]
        answers = fa.merged(fields, {}, [{"key": "workAuthorization", "value": "B"},
                                         {"key": "question-1003", "value": ["A", "C"]}])
        assert [e["option_index"] for e in fa.plan(fields, answers)["fill"]] == [[1], [0, 2]]


class TestReadForm:
    def _client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_greenhouse_closed(self):
        with pytest.raises(FormError, match="closed"):
            read_form(SUMUP, self._client(lambda req: httpx.Response(404)))

    def test_ashby_posts_the_public_query(self):
        seen = {}

        def handler(req):
            seen.update(json.loads(req.content)["variables"])
            return httpx.Response(200, json=_fixture("ashby_tacto.json"))

        form = read_form(TACTO, self._client(handler))
        assert seen == {"organizationHostedJobsPageName": "tacto", "jobPostingId": TACTO.posting_id}
        assert len(form.fields) == 12

    @pytest.mark.parametrize("posting,page", [(PIGMENT, "lever_pigment.html"), (PERSONIO, "personio_personio.html")])
    def test_lever_and_personio_read_the_hosted_form(self, posting, page):
        seen = []

        def handler(req):
            seen.append(str(req.url))
            return httpx.Response(200, text=_page(page))

        assert read_form(posting, self._client(handler)).fields
        assert seen == [posting.apply_url]

    def test_lever_closed(self):
        with pytest.raises(FormError, match="closed or no longer on Lever"):
            read_form(PIGMENT, self._client(lambda req: httpx.Response(404)))

    def test_network_error(self):
        def handler(req):
            raise httpx.ConnectError("down")

        with pytest.raises(FormError, match="did not answer"):
            read_form(TACTO, self._client(handler))


def _field(key="k", label="Question", type="text", required=False, options=None, description=""):
    return FormField(key, label, type, required, options or [], description)


class TestAnswers:
    def test_profile_defaults(self):
        fields = parse_greenhouse(SUMUP, _fixture("greenhouse_sumup.json")).fields
        got = {k: a.value for k, a in fa.profile_defaults(fields, "Jane Doe", "j@x.de", "+49 1").items()}
        assert got == {"first_name": "Jane", "last_name": "Doe", "email": "j@x.de", "phone": "+49 1",
                       "resume": "cv", "cover_letter": "cover_letter"}

    def test_profile_defaults_on_lever_and_personio(self):
        lever = parse_lever(PIGMENT, _page("lever_pigment.html")).fields
        got = {k: a.value for k, a in fa.profile_defaults(lever, "Jane Doe", "j@x.de", "+49 1").items()}
        assert got == {"name": "Jane Doe", "email": "j@x.de", "phone": "+49 1", "resume": "cv"}
        personio = parse_personio(PERSONIO, _page("personio_personio.html")).fields
        got = {k: a.value for k, a in fa.profile_defaults(personio, "Jane Doe", "j@x.de", "+49 1").items()}
        assert got == {"first_name": "Jane", "last_name": "Doe", "email": "j@x.de", "application.phone": "+49 1",
                       "documents.cv": "cv"}

    def test_profile_defaults_on_recruitee(self):
        fields = parse_recruitee(QUANTUM, _page("recruitee_quantum_systems.html")).fields
        got = {k: a.value for k, a in fa.profile_defaults(fields, "Jane Doe", "j@x.de", "+49 1").items()}
        assert got == {"candidate.name": "Jane Doe", "candidate.email": "j@x.de", "candidate.phone": "+49 1",
                       "candidate.cv": "cv", "candidate.coverLetterFile": "cover_letter"}

    def test_labels_decide_between_first_last_and_full_name(self):
        fields = [_field("_systemfield_name", "First Name"), _field("a1", "Last Name"), _field("a2", "Nachname"),
                  _field("a3", "Legal First Name"), _field("a4", "Name of your university")]
        got = {k: a.value for k, a in fa.profile_defaults(fields, "Jane van Doe", "j@x.de", "").items()}
        assert got == {"_systemfield_name": "Jane", "a1": "van Doe", "a2": "van Doe", "a3": "Jane"}
        full = fa.profile_defaults([_field("_systemfield_name", "Full Name")], "Jane van Doe", "", "")
        assert full["_systemfield_name"].value == "Jane van Doe"

    def test_notes_take_no_answer_and_are_not_filled(self):
        note = _field("note.1", "Please do not use AI tools", type="note")
        with pytest.raises(fa.AnswerError):
            fa.validate([note], [{"key": "note.1", "value": "OK"}])
        assert fa.plan([note], {}) == {"fill": [], "left_empty": [], "missing": [], "by_hand": []}
        assert "not to use AI" in fa.FORM_RULES

    @pytest.mark.parametrize("field,value,expected", [
        (_field(type="select", options=["Yes, I’m willing to relocate", "No"]), "yes, i’m  willing to relocate",
         "Yes, I’m willing to relocate"),
        (_field(type="boolean"), "true", "Yes"),
        (_field(type="date"), "2027-02-01", "2027-02-01"),
        (_field(type="multiselect", options=["Confirm"]), ["confirm"], ["Confirm"]),
        (_field(type="file"), "cover_letter", "cover_letter"),
        (_field(type="number"), "65000", "65000"),
        (_field(type="text"), "", ""),
    ])
    def test_values_are_normalized(self, field, value, expected):
        assert fa.validate([field], [{"key": "k", "value": value}])[0].value == expected

    @pytest.mark.parametrize("field,value", [
        (_field(type="select", options=["Yes", "No"]), "Maybe"),
        (_field(type="date"), "01/02/2027"),
        (_field(type="file"), "portfolio"),
        (_field(type="number"), "65k"),
        (_field(type="boolean"), "sure"),
        (_field(type="unsupported"), "anything"),
        (_field(type="text"), ["a", "b"]),
    ])
    def test_bad_values(self, field, value):
        with pytest.raises(fa.AnswerError):
            fa.validate([field], [{"key": "k", "value": value}])

    def test_every_problem_is_reported(self):
        with pytest.raises(fa.AnswerError) as err:
            fa.validate([_field(type="date")], [{"key": "k", "value": "x"}, {"key": "nope", "value": "y"}])
        assert len(err.value.problems) == 2

    @pytest.mark.parametrize("label", [
        "What are your salary expectations?", "What is your notice period?", "Preferred Start Date",
        "Gender", "Do you agree to allow Acme to contact you about job opportunities for up to 2 years?",
        "Gehaltsvorstellung",
    ])
    def test_sensitive_questions_are_forced_to_if_required(self, label):
        answer = fa.validate([_field(label=label)], [{"key": "k", "value": "x", "policy": "always"}])[0]
        assert answer.policy == "if_required"

    @pytest.mark.parametrize("label", ["Are you available to work from our office?", "How did you hear about us?",
                                       "Please review our Privacy Notice",
                                       "Name Pronunciation | How do you pronounce your name?"])
    def test_ordinary_questions_keep_their_policy(self, label):
        assert fa.validate([_field(label=label)], [{"key": "k", "value": "x"}])[0].policy == "always"

    def test_plan(self):
        fields = [
            _field("salary", "What are your salary expectations?"),
            _field("salary_required", "Expected salary", required=True),
            _field("motivation", "Anything else?"),
            _field("office", "Office?", type="select", required=True, options=["Berlin"]),
            _field("city", "Location", type="location"),
            _field("start", "Start", type="date", required=True),
        ]
        answers = fa.merged(fields, {}, [
            {"key": "salary", "value": "65000", "policy": "if_required", "reasoning": "Market"},
            {"key": "salary_required", "value": "65000", "policy": "if_required"},
            {"key": "motivation", "value": "Thanks", "policy": "always"},
            {"key": "start", "value": "2027-02-01"},
        ])
        plan = fa.plan(fields, answers)
        assert [e["key"] for e in plan["fill"]] == ["salary_required", "motivation", "start"]
        assert plan["fill"][2]["value_us"] == "02/01/2027"
        assert plan["left_empty"] == [{"key": "salary", "label": "What are your salary expectations?", "type": "text",
                                       "required": False, "prepared": "65000", "reasoning": "Market"}]
        assert [e["key"] for e in plan["missing"]] == ["office"]
        assert [e["key"] for e in plan["by_hand"]] == ["city"]


class TestService:
    def _read(self, posting):
        name = "greenhouse_sumup.json" if posting.ats == "greenhouse" else "ashby_tacto.json"
        parse = parse_greenhouse if posting.ats == "greenhouse" else parse_ashby
        return parse(posting, _fixture(name))

    def _app(self, cfg):  # noqa: F811
        app_id = waiting_application(cfg, "j1", source="ats", external_id="ashby:tacto:" + TACTO.posting_id)
        return app_id

    def test_form_is_read_once(self, cfg, monkeypatch):  # noqa: F811
        app_id, calls = self._app(cfg), []
        read = lambda p: calls.append(p) or self._read(p)  # noqa: E731
        service.ensure_form(cfg.paths.db_path, app_id, read=read)
        row = service.ensure_form(cfg.paths.db_path, app_id, read=read)
        assert calls == [TACTO] and row["apply_url"] == TACTO.apply_url

    def test_form_behind_an_arbeitnow_link(self, cfg, web):  # noqa: F811
        app_id = waiting_application(cfg, "j1", source="arbeitnow", source_url=ARBEITNOW)
        web(_redirect(f"https://jobs.ashbyhq.com/tacto/{TACTO.posting_id}/application"))
        row = service.ensure_form(cfg.paths.db_path, app_id, read=self._read)
        assert (row["ats"], row["apply_url"]) == ("ashby", TACTO.apply_url)

    def test_arbeitnow_link_to_an_unsupported_or_closed_posting(self, cfg, web):  # noqa: F811
        app_id = waiting_application(cfg, "j1", source="arbeitnow", source_url=ARBEITNOW)
        web(_redirect("https://join.com/companies/acme/1"))
        with pytest.raises(service.FormUnavailable, match="another site"):
            service.ensure_form(cfg.paths.db_path, app_id, read=self._read)
        web(lambda req: httpx.Response(410))
        with pytest.raises(service.FormUnavailable, match="closed"):
            service.ensure_form(cfg.paths.db_path, app_id, read=self._read)

    def test_unsupported_posting(self, cfg):  # noqa: F811
        app_id = waiting_application(cfg, "j2")
        with pytest.raises(service.FormUnavailable, match="Personio, Recruitee and JOIN"):
            service.ensure_form(cfg.paths.db_path, app_id, read=self._read)

    def test_answers_are_replaced_only_with_revise(self, cfg, monkeypatch):  # noqa: F811
        app_id = self._app(cfg)
        monkeypatch.setattr(service, "read_form", self._read)
        answer = [{"key": "039b0d93-4be0-4d6c-ad35-3a6e335ece25", "value": "B1"}]
        service.record_answers(cfg.paths.db_path, app_id, answer, revise=False)
        with pytest.raises(service.AnswersExist):
            service.record_answers(cfg.paths.db_path, app_id, answer, revise=False)
        plan = service.record_answers(cfg.paths.db_path, app_id, [{**answer[0], "value": "B2"}], revise=True)
        assert {"key": answer[0]["key"], "value": "B2"}.items() <= next(
            e for e in plan["fill"] if e["key"] == answer[0]["key"]).items()

    def test_link_works_for_one_application_until_it_expires(self, cfg, monkeypatch):  # noqa: F811
        app_id = self._app(cfg)
        monkeypatch.setattr(service, "read_form", self._read)
        url, _ = service.issue_link(cfg.paths.db_path, app_id)
        token = url.split("#applai=")[1]
        assert url.startswith(TACTO.apply_url)
        assert service.form_for_token(cfg.paths.db_path, token)["application_id"] == app_id
        assert service.form_for_token(cfg.paths.db_path, token + "x") is None
        newer, _ = service.issue_link(cfg.paths.db_path, app_id)
        assert service.form_for_token(cfg.paths.db_path, token) is None  # a new link replaces the old one
        with db.get_conn(cfg.paths.db_path) as conn:
            conn.execute("UPDATE application_forms SET token_expires_at = '2000-01-01T00:00:00+00:00'")
        assert service.form_for_token(cfg.paths.db_path, newer.split("#applai=")[1]) is None

    def test_sent_applications_get_no_link(self, cfg, monkeypatch):  # noqa: F811
        app_id = self._app(cfg)
        monkeypatch.setattr(service, "read_form", self._read)
        with db.get_conn(cfg.paths.db_path) as conn:
            db.set_application_status(conn, app_id, "applied")
        with pytest.raises(service.NotWaiting):
            service.issue_link(cfg.paths.db_path, app_id)
