"""Compiles real documents with job text the fonts cannot typeset. Needs pdflatex (the API image has it)."""
import shutil
from pathlib import Path

import pytest

from src.documents.cover_letter import CoverLetterGenerator

TEMPLATE = Path(__file__).parent / "fixtures" / "cover_letter_template.tex"

pytestmark = pytest.mark.skipif(not shutil.which("pdflatex"), reason="pdflatex is not installed")


def test_cover_letter_with_emoji_company_compiles(tmp_path):
    generator = CoverLetterGenerator(
        template_path=TEMPLATE, output_dir=tmp_path, profile_path=None,
        candidate_name="Jane Doe", candidate_email="jane@example.com",
        candidate_address="Hauptstraße 1, 90762 Fürth", candidate_city="Fürth",
    )
    job = {"id": "j1", "company": "Code Compass 🧭", "title": "AI Software Engineer (M/F/D) 🚀",
           "city": "Lübeck", "country": "DE"}
    body = "I build LLM agents 🤖 at Müller & Söhne, near the Café an der Straße.\n\nSecond paragraph ✅."

    pdf = generator.render(body, job, output_folder=tmp_path / "out")

    assert pdf.is_file() and pdf.stat().st_size > 0
    tex = (tmp_path / "out" / "cover_letter.tex").read_text(encoding="utf-8")
    assert r"\textbf{Code Compass}" in tex and "Lübeck, Germany" in tex and "Müller \\& Söhne" in tex
