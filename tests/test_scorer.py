"""Tests for src/matching/scorer.py — keyword pre-filter and scoring outcomes."""
import pytest

import src.database as db
from src.matching.gemini_client import BudgetExceeded
from src.matching.response_parser import ScoreParseError, parse_score_response
from src.matching.scorer import Scorer, has_ai_keywords, is_excluded_title, title_is_relevant


class _FakeClient:
    """Stands in for a Tier-1 LLM client: returns a fixed raw reply."""

    def __init__(self, raw):
        self._raw = raw

    def score_job(self, job, cv_summary, user_preferences=""):
        return parse_score_response(self._raw)


@pytest.fixture
def db_with_job(tmp_path):
    path = tmp_path / "t.db"
    db.init_db(path)
    with db.get_conn(path) as conn:
        db.upsert_job(conn, {
            "id": "j1", "external_id": "e1", "source": "test",
            "title": "Machine Learning Engineer", "company": "Acme", "country": "DE",
            "source_url": "https://x", "description": "PyTorch models",
        })
    return path


def _job_row(path):
    with db.get_conn(path) as conn:
        return conn.execute("SELECT status, score, score_reasoning FROM jobs WHERE id = 'j1'").fetchone()


class TestScoringOutcomes:
    def test_unparseable_reply_leaves_job_for_retry(self, db_with_job):
        stats = Scorer(db_with_job, _FakeClient("I think this is a great fit!"), cv_summary="").run()
        assert stats["parse_errors"] == 1 and stats["scored"] == 0
        row = _job_row(db_with_job)
        assert row["status"] == "new" and row["score"] is None

    def test_quota_exhausted_switches_to_fallback(self, db_with_job):
        class _QuotaClient:
            def score_job(self, *args, **kwargs):
                raise BudgetExceeded("quota")

        stats = Scorer(
            db_with_job, _QuotaClient(), cv_summary="",
            fallback_client=_FakeClient('{"score": 7, "reasoning": "fit"}'),
        ).run()
        assert stats["quota_hit"] == 1 and stats["queued"] == 1
        assert _job_row(db_with_job)["status"] == "queued"

    def test_quota_exhausted_without_fallback_stops_batch(self, db_with_job):
        class _QuotaClient:
            def score_job(self, *args, **kwargs):
                raise BudgetExceeded("quota")

        stats = Scorer(db_with_job, _QuotaClient(), cv_summary="").run()
        assert stats["quota_hit"] == 1
        assert _job_row(db_with_job)["status"] == "new"

    def test_location_outside_targets_skipped_without_llm_call(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            conn.execute("UPDATE jobs SET country = 'XX', city = 'Remote · USA only' WHERE id = 'j1'")

        class _MustNotBeCalled:
            def score_job(self, *args, **kwargs):
                raise AssertionError("LLM called for an out-of-target job")

        stats = Scorer(
            db_with_job, _MustNotBeCalled(), cv_summary="", allowed_countries=frozenset({"DE"}),
        ).run()
        assert stats["filtered"] == 1
        with db.get_conn(db_with_job) as conn:
            row = conn.execute("SELECT status, skip_reason FROM jobs WHERE id = 'j1'").fetchone()
        assert tuple(row) == ("skipped", "location")

    def test_excluded_title_skipped_without_llm_call(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            conn.execute("UPDATE jobs SET title = 'Werkstudent Machine Learning (m/w/d)' WHERE id = 'j1'")

        class _MustNotBeCalled:
            def score_job(self, *args, **kwargs):
                raise AssertionError("LLM called for an excluded title")

        stats = Scorer(db_with_job, _MustNotBeCalled(), cv_summary="").run()
        assert stats["filtered"] == 1
        with db.get_conn(db_with_job) as conn:
            row = conn.execute("SELECT status, skip_reason FROM jobs WHERE id = 'j1'").fetchone()
        assert tuple(row) == ("skipped", "title_filter")

    @pytest.mark.parametrize("score,status,skip_reason", [
        (7.0, "queued", None), (6.5, "skipped", "german"), (5.0, "skipped", "low_score"),
    ])
    def test_german_job_needs_the_german_threshold(self, tmp_path, score, status, skip_reason):
        path = tmp_path / "t.db"
        db.init_db(path)
        with db.get_conn(path) as conn:
            db.upsert_job(conn, {
                "id": "j1", "external_id": "e1", "source": "test", "title": "Machine Learning Engineer",
                "company": "Acme", "country": "DE", "source_url": "https://x",
                "description": "PyTorch models. Fließende Deutschkenntnisse (C1) und gute Englischkenntnisse.",
            })
        reply = f'{{"score": {score}, "reasoning": "fit"}}'
        Scorer(path, _FakeClient(reply), cv_summary="", score_threshold=6.0, german_threshold=7.0).run()
        with db.get_conn(path) as conn:
            row = conn.execute("SELECT status, skip_reason, score, german_level FROM jobs WHERE id = 'j1'").fetchone()
        assert tuple(row) == (status, skip_reason, score, "C1")

    def test_german_plus_uses_the_normal_threshold(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            conn.execute("UPDATE jobs SET description = 'PyTorch models. German is a plus.' WHERE id = 'j1'")
        Scorer(db_with_job, _FakeClient('{"score": 6.5, "reasoning": "fit"}'), cv_summary="",
               score_threshold=6.0, german_threshold=7.0).run()
        assert _job_row(db_with_job)["status"] == "queued"

    def test_non_job_skipped_even_with_high_score(self, db_with_job):
        reply = '{"score": 8, "reasoning": "AI product launch", "is_job_posting": false}'
        stats = Scorer(db_with_job, _FakeClient(reply), cv_summary="").run()
        assert stats["not_a_job"] == 1 and stats["queued"] == 0
        with db.get_conn(db_with_job) as conn:
            row = conn.execute("SELECT status, skip_reason FROM jobs WHERE id = 'j1'").fetchone()
        assert tuple(row) == ("skipped", "not_a_job")

    def test_config_error_aborts_batch(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            db.upsert_job(conn, {
                "id": "j2", "external_id": "e2", "source": "test", "title": "Data Scientist",
                "company": "Other", "country": "DE", "source_url": "https://y",
            })

        class _ModelNotFound(Exception):
            status_code = 404

        class _Client:
            calls = 0

            def score_job(self, *args, **kwargs):
                _Client.calls += 1
                raise _ModelNotFound("model_not_found")

        stats = Scorer(db_with_job, _Client(), cv_summary="").run()
        assert _Client.calls == 1 and stats["errors"] == 1 and stats["deferred"] == 1

    def test_batch_size_limits_llm_calls_not_prefilters(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            for i, title in enumerate(["Data Scientist", "Accountant", "Bank Clerk"]):
                db.upsert_job(conn, {
                    "id": f"k{i}", "external_id": f"k{i}", "source": "test", "title": title,
                    "company": f"Co{i}", "country": "DE", "source_url": "https://y",
                })

        class _Counting(_FakeClient):
            calls = 0

            def score_job(self, *args, **kwargs):
                _Counting.calls += 1
                return super().score_job(*args, **kwargs)

        stats = Scorer(
            db_with_job, _Counting('{"score": 8, "reasoning": "fit"}'), cv_summary="", batch_size=1,
        ).run()
        assert _Counting.calls == 1 and stats["scored"] == 1
        assert stats["filtered"] == 2   # both non-AI jobs handled despite the batch limit
        assert stats["deferred"] == 1   # second AI job left for the next run

    def test_repeated_parse_failures_mark_job_failed(self, db_with_job):
        for _ in range(db.MAX_ATTEMPTS):
            Scorer(db_with_job, _FakeClient("no json here"), cv_summary="").run()
        with db.get_conn(db_with_job) as conn:
            row = conn.execute("SELECT status, attempts, last_error FROM jobs WHERE id = 'j1'").fetchone()
        assert row["status"] == "failed" and row["attempts"] == db.MAX_ATTEMPTS
        assert "ScoreParseError" in row["last_error"]

    def test_remote_jobs_pass_location_filter(self, db_with_job):
        with db.get_conn(db_with_job) as conn:
            conn.execute("UPDATE jobs SET country = 'REMOTE', city = 'Remote' WHERE id = 'j1'")
        stats = Scorer(
            db_with_job, _FakeClient('{"score": 8, "reasoning": "fit"}'), cv_summary="",
            allowed_countries=frozenset({"DE"}),
        ).run()
        assert stats["filtered"] == 0 and stats["queued"] == 1

    def test_valid_reply_is_scored(self, db_with_job):
        stats = Scorer(db_with_job, _FakeClient('{"score": 8, "reasoning": "fit"}'), cv_summary="").run()
        assert stats["queued"] == 1
        assert tuple(_job_row(db_with_job)) == ("queued", 8.0, "fit")


class TestHasAiKeywords:
    # ── Positive cases — should match ────────────────────────────────────

    def test_matches_title_machine_learning(self):
        assert has_ai_keywords("Machine Learning Engineer", "") is True

    def test_matches_title_data_scientist(self):
        assert has_ai_keywords("Data Scientist", "") is True

    def test_matches_title_nlp(self):
        assert has_ai_keywords("NLP Researcher", "") is True

    def test_matches_description_pytorch(self):
        assert has_ai_keywords("Software Engineer", "Experience with PyTorch required.") is True

    def test_matches_description_llm(self):
        assert has_ai_keywords("Backend Developer", "We build LLM-powered products.") is True

    def test_matches_description_generative_ai(self):
        assert has_ai_keywords("Product Manager", "Focus on generative AI roadmap.") is True

    def test_matches_description_mlops(self):
        assert has_ai_keywords("Platform Engineer", "MLOps experience preferred.") is True

    def test_matches_description_huggingface(self):
        assert has_ai_keywords("Engineer", "Familiarity with Hugging Face models.") is True

    # ── Negative cases — should not match ────────────────────────────────

    def test_no_match_unrelated_role(self):
        assert has_ai_keywords("Bank Clerk", "Processing invoices and account transactions.") is False

    def test_no_match_accounting(self):
        assert has_ai_keywords("Financial Controller", "Budget management and reporting.") is False

    def test_no_match_empty(self):
        assert has_ai_keywords("", "") is False

    # ── False-positive guard — German words containing short substrings ──

    def test_no_false_positive_german_fragestellungen(self):
        """'Fragestellungen' must not match — it previously triggered 'rag'."""
        assert has_ai_keywords(
            "Projektmanager",
            "Analyse von komplexen Fragestellungen im Bereich Finanzen.",
        ) is False

    @pytest.mark.parametrize("title", ["Sales Manager, Dubai office", "Ajax front-end developer", "Thai cuisine chef"])
    def test_keywords_only_match_whole_words(self, title):
        assert has_ai_keywords(title, "") is False

    @pytest.mark.parametrize("title", ["AI-powered Search Engineer", "Senior AI Engineer", "DL Researcher",
                                       "KI & Automation Lead", "Werkstudent KI-Entwicklung"])
    def test_ai_abbreviations_match_in_title(self, title):
        assert has_ai_keywords(title, "") is True

    def test_ai_ml_abbreviation_matches_in_description(self):
        assert has_ai_keywords("Engineer", "Build our AI/ML platform.") is True

    @pytest.mark.parametrize("text", [
        "Ein Team, das AI als festen Bestandteil der täglichen Arbeit sieht.",
        "We are an AI startup using KI tools and pandas dashboards.",
    ])
    def test_generic_terms_in_description_only_do_not_match(self, text):
        assert has_ai_keywords("Growth Lead (m/w/d)", text) is False

    @pytest.mark.parametrize("text", ["Lösungen mit künstlicher Intelligenz", "Projekte im Bereich Künstliche Intelligenz"])
    def test_german_ai_term_matches_in_description(self, text):
        assert has_ai_keywords("Entwickler (m/w/d)", text) is True

    def test_no_false_positive_training_role(self):
        """A generic 'Training Manager' role without AI context should not match."""
        assert has_ai_keywords(
            "Training Manager",
            "Design and deliver employee onboarding programs.",
        ) is False


class TestIsExcludedTitle:
    @pytest.mark.parametrize("title", [
        "Werkstudent KI-Entwicklung (m/w/d)", "Werkstudentin Data Science", "Working Student - AI",
        "Studentische Hilfskraft Machine Learning", "HiWi Computer Vision",
        "Lead Data Scientist", "KI & Automation Lead", "Tech Lead ML Platform", "Staff ML Engineer",
        "Senior Staff Software Engineer, Agentic Platform", "Principal AI Engineer", "Head of AI",
        "Director of Machine Learning", "VP Engineering", "Vice President, Data Science",
        "Teamleiter KI (m/w/d)", "Projektleitung Data Analytics",
        "AI Internship/ KI Werksstudent (w/m/d)", "Chief AI Officer", "Chief Information Security Officer",
    ])
    def test_excluded(self, title):
        assert is_excluded_title(title) is True

    @pytest.mark.parametrize("title", [
        "Machine Learning Engineer", "Senior AI Engineer", "Junior Data Scientist",
        "AI Engineering Intern", "Leading AI startup hiring ML Engineer", "Staffing Data Analyst",
        "Student Success Manager", "",
    ])
    def test_kept(self, title):
        assert is_excluded_title(title) is False


class TestTitleIsRelevant:
    @pytest.mark.parametrize("title", [
        "Machine Learning Engineer (m/w/d)", "Forward Deployed Engineer", "Junior Data Scientist", "KI-Entwickler",
        "Senior ML Platform Engineer", "Research Engineer, Autonomy", "Perception Engineer", "Agentic Systems Engineer",
    ])
    def test_relevant(self, title):
        assert title_is_relevant(title) is True

    @pytest.mark.parametrize("title", ["Software Engineer", "Lead Data Scientist", "Werkstudent KI", "HTML Developer", ""])
    def test_not_relevant(self, title):
        assert title_is_relevant(title) is False

    def test_forward_deployed_only_counts_in_title(self):
        assert has_ai_keywords("Account Manager", "Work closely with our forward deployed team.") is False


class TestScorePrompt:
    def test_remote_without_requirement_is_not_presented_as_a_country(self):
        from src.matching.gemini_client import build_score_prompt
        prompt = build_score_prompt({"title": "T", "company": "C", "country": "REMOTE", "city": "Remote"}, "cv")
        assert "Location: Remote (no location requirement stated in the listing)" in prompt
        assert "Country:" not in prompt

    def test_remote_requirement_and_onsite_location_shown(self):
        from src.matching.gemini_client import build_score_prompt
        assert "Location: Remote · Worldwide" in build_score_prompt(
            {"country": "REMOTE", "city": "Remote · Worldwide"}, "cv")
        assert "Location: Berlin, DE" in build_score_prompt({"country": "DE", "city": "Berlin"}, "cv")

    def test_guessed_country_not_asserted(self):
        from src.matching.gemini_client import build_score_prompt
        # Unknown towns default to DE; the prompt shows only what the listing says
        assert "Location: Gilching\n" in build_score_prompt({"country": "DE", "city": "Gilching"}, "cv")
        assert "Location: DE\n" in build_score_prompt({"country": "DE", "city": ""}, "cv")

    def test_prompt_treats_profile_constraints_as_blockers(self):
        from src.matching.gemini_client import build_score_prompt
        prompt = build_score_prompt({}, "cv")
        assert "Profile constraints are hard blockers" in prompt
        assert "on-site or hybrid roles in a country where the profile gives no work authorization" in prompt

    def test_german_is_not_a_scoring_blocker(self):
        from src.matching.gemini_client import build_score_prompt
        prompt = build_score_prompt({}, "cv")
        assert "a language other than German" in prompt
        assert "score the fit as if the posting did not require German" in prompt

    def test_prompt_states_location_eligibility_rule(self):
        from src.matching.gemini_client import build_score_prompt
        assert "Location eligibility is a hard blocker" in build_score_prompt({}, "cv")

    def test_prompt_caps_non_ai_roles(self):
        from src.matching.gemini_client import build_score_prompt
        prompt = build_score_prompt({}, "cv")
        assert "are not AI/ML roles: score them 0-3" in prompt
        assert "not how strong the candidate is in general" in prompt

    def test_profile_preferences_override_experience_leniency(self):
        from src.matching.gemini_client import build_score_prompt
        prompt = build_score_prompt({}, "cv")
        assert "soft guidelines" not in prompt
        assert "preferences stated in the candidate profile" in prompt
