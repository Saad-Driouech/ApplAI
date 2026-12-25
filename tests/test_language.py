"""Tests for src/matching/language.py — the German level a posting requires."""
import pytest

from src.matching.language import german_requirement


class TestGermanRequirement:
    @pytest.mark.parametrize("text,level", [
        # The three postings of the 2026-12-25 run
        ("Du schreibst präzise, strukturierte Anweisungen und kommunizierst sicher in fließendem Deutsch (C2) "
         "und sehr gutem Englisch. Warum Kertos", "C2"),
        ("Begeisterung für neue Technologien Sehr gute Deutschkenntnisse (mindestens C1-Niveau) und gute "
         "Englischkenntnisse Projektbezogene Reisebereitschaft", "C1"),
        ("Freude an der Zusammenarbeit mit Kunden Sehr gute Deutsch- und Englischkenntnisse (mindestens C1-Niveau) "
         "Projektbezogene Reisebereitschaft innerhalb der DACH-Region Nice-to-have: Erfahrung mit Azure", "C1"),
        ("Fluent German and English required", "fluent"),
        ("You are fluent in English and German", "fluent"),
        ("Verhandlungssichere Deutschkenntnisse", "business fluent"),
        ("Deutsch fließend in Wort und Schrift", "fluent"),
        ("German: C1 or higher", "C1"),
        ("Very good command of German", "very good"),
        ("Native German speaker", "native"),
        ("AI Engineer (fluent German)\nBuild agents", "fluent"),
        # Postings waiting in the dashboard on 2026-12-25
        ("If applying for Germany- it is a requirement that you are able to speak business level or fluent German",
         "fluent"),
        ("Fluent in English and at least C1-level German. This requirement is mandatory.", "C1"),
        ("Sehr gute Deutsch- und gute Englischkenntnisse", "very good"),
        ("Du sprichst und schreibst fließend Deutsch (Niveau C1 oder höher).", "C1"),
        ("German at C1 level or higher and fluent English", "C1"),
    ])
    def test_required(self, text, level):
        assert german_requirement(text) == level

    @pytest.mark.parametrize("text", [
        "German language skills are a plus, but not required",
        "Fluent English; German is a plus",
        "Fluent English, German is a plus",
        "Fluent German would be a big plus",
        "Nice to have: fluent German",
        "Ideally you also speak fluent German",
        "Fließende Deutschkenntnisse sind von Vorteil",
        "Sehr gute Englischkenntnisse, Deutschkenntnisse wünschenswert",
        "Fluent in English or German",
        "Fluent German or English",
        r"Sehr gute Deutsch\- oder Englischkenntnisse ### Unbox you",
    ])
    def test_optional_german_does_not_count(self, text):
        assert german_requirement(text) is None

    @pytest.mark.parametrize("text", [
        "Fluent English and good German skills",   # good German (~B2) is not above the bar
        "English C1, German B2",
        "English (C1) and German (B1)",
        "Fluent English and German at B2 level or higher Full-time presence",
        "Fluent English and German (B1)",
        "Gute Deutschkenntnisse",
        "We work with Deutsche Bahn and are fluent in Python",
        "Fluent English. Germany-based team",
        "",
        None,
    ])
    def test_no_requirement(self, text):
        assert german_requirement(text) is None
