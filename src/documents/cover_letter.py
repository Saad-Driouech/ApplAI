"""
Cover letter generator: gets tailored body text, fills in the LaTeX template with
known fields, and compiles to PDF via pdflatex.

Pipeline per job:
  1. Read base .tex template and profile_summary.md from disk (dynamic — always latest)
  2. Body text: the Anthropic API (generate) or Claude through the MCP server (render only)
  3. Fill template placeholders programmatically (sender, recipient, date, body)
  4. Validate + compile in a sandbox via latex_safety.compile_tex()
  5. Return path to the generated PDF

All inserted values, including the LLM body, are LaTeX-escaped as plain text, without the characters
the template's fonts cannot typeset (emoji in company names, for example).

Output: {job_folder}/cover_letter.pdf
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.logger import audit, get_logger
from src.utils.file_manager import role_dir
from src.utils.latex_safety import (
    LatexCompileError, UnsafeLatexError, compile_tex, escape_latex, renderable_text,
)

log = get_logger(__name__)

# Shared with Claude through the MCP server, so both writers follow the same rules
CL_RULES = """\
## Cover Letter Rules
- Write exactly 4 paragraphs plus a brief closing line.
- Paragraph 1: Opening hook, why this company/role excites you.
- Paragraph 2: Academic and technical background with specific metrics.
- Paragraph 3: Professional experience and relevant achievements.
- Paragraph 4: Company fit and what you bring to the team.
- Closing: One sentence thanking them and expressing interest in discussing further.
- Total length: 250-400 words.
- Tone: professional, confident, concise. Write like a real person, not a marketing brochure.
- Use specific metrics and achievements from the profile where relevant.
- Write plain text only. Do not escape special characters; formatting is handled for you.
- Do NOT include any salutation (e.g. "Dear..."), subject line, sign-off, or name.
- Return ONLY the body paragraphs separated by blank lines, no markdown, no LaTeX commands.

## Writing Style (STRICT)
- NEVER use em dashes or en dashes. Use commas, periods, or semicolons instead.
- NEVER use "leverage", "spearheaded", "passionate", "thrilled", "excited to", "I am writing to express", "dynamic", "synergy", "cutting-edge", or similar AI cliches.
- Avoid starting sentences with "I am" repeatedly. Vary sentence structure.
- Do not use filler phrases like "I believe", "I am confident that", "I would love to".
- Write in a direct, natural tone. Short sentences are fine. Be specific, not generic.
"""

_CL_SYSTEM_TEMPLATE = """\
You are an expert cover letter writer for the candidate described below.
Never fabricate qualifications or experiences not present in the profile.

## Candidate Profile
{profile}

""" + CL_RULES

_CL_USER_TEMPLATE = """\
Write cover letter body paragraphs for this role:

Title: {title}
Company: {company}
Country: {country}
Scoring Analysis:
{reasoning}

Job Description (first 2000 chars):
{description}
"""


def _job_field(job: dict, key: str) -> str:
    """A job field with the characters LaTeX cannot typeset removed and the spaces they leave collapsed."""
    return " ".join(renderable_text(job.get(key) or "").split())


def _plain_body(text: str) -> str:
    """Undo LaTeX escapes the LLM may emit, so text is escaped exactly once."""
    return re.sub(r"\\([%&#$_{}])", r"\1", text)


class CoverLetterError(Exception):
    pass


_COUNTRY_NAMES = {
    "DE": "Germany", "AE": "UAE", "SA": "Saudi Arabia",
    "CH": "Switzerland", "QA": "Qatar", "NL": "Netherlands",
    "US": "United States", "GB": "United Kingdom", "FR": "France",
}


class CoverLetterGenerator:
    """
    Generates a tailored PDF cover letter for a specific job.

    Args:
        template_path:     Path to the base .tex cover letter template.
        output_dir:        Base directory where job folders are created.
        profile_path:      Path to profile_summary.md — read fresh on every call.
        candidate_name:    Used in sender info and sign-off.
        candidate_email:   Included in the sender header.
        candidate_address: Street address line (e.g. "Musterstr. 1, 90402 Nuremberg").
        candidate_phone:   Phone number.
        candidate_city:    City the letter is sent from (e.g. "Nuremberg").
        pdflatex_bin:      Path to the pdflatex binary.
    """

    def __init__(
        self,
        template_path: Path,
        output_dir: Path,
        profile_path: Optional[Path],
        candidate_name: str,
        candidate_email: str,
        candidate_address: str = "",
        candidate_phone: str = "",
        candidate_city: str = "",
        pdflatex_bin: str = "pdflatex",
    ):
        self._template = template_path
        self._output_dir = output_dir
        self._profile_path = profile_path
        self._candidate_name = candidate_name
        self._candidate_email = candidate_email
        self._candidate_address = candidate_address
        self._candidate_phone = candidate_phone
        self._candidate_city = candidate_city
        self._pdflatex = pdflatex_bin

        if not template_path.exists():
            raise FileNotFoundError(f"Cover letter template not found: {template_path}")

    def generate(self, job: dict, gemini_reasoning: str = "", output_folder: Path | None = None) -> Path:
        """
        Write the cover letter body for *job* with the document LLM, then render it.

        Returns the path to the compiled .pdf file.
        Raises CoverLetterError on failure.
        """
        return self.render(self._generate_body(job, gemini_reasoning), job, output_folder)

    def render(self, body_text: str, job: dict, output_folder: Path | None = None) -> Path:
        """
        Fill the template with *body_text* (from the LLM or from Claude) and compile it.

        Returns the path to the compiled .pdf file.
        Raises CoverLetterError on failure.
        """
        if not body_text.strip():
            raise CoverLetterError("Cover letter body is empty")
        tex_source = self._fill_template(body_text, job)

        job_folder = output_folder or self._job_folder(job)
        job_folder.mkdir(parents=True, exist_ok=True)

        tex_path = job_folder / "cover_letter.tex"
        tex_path.write_text(tex_source, encoding="utf-8")

        try:
            pdf_path = compile_tex(tex_path, pdflatex_bin=self._pdflatex)
        except UnsafeLatexError as exc:
            log.error("Cover letter failed LaTeX safety check for job %s: %s", job.get("id", "?"), exc)
            raise CoverLetterError(str(exc)) from exc
        except LatexCompileError as exc:
            raise CoverLetterError(str(exc)) from exc
        audit("cover_letter_generated", job_id=job.get("id", "?"), pdf_path=str(pdf_path))
        log.info("Cover letter generated: %s", pdf_path)
        return pdf_path

    def _generate_body(self, job: dict, reasoning: str) -> str:
        from src import claude_bridge

        data = claude_bridge.validate_input(dict(job))

        profile = (
            self._profile_path.read_text(encoding="utf-8")
            if self._profile_path and self._profile_path.exists()
            else ""
        )
        if not profile:
            log.warning(
                "profile_summary.md not found at %s — cover letter will lack candidate context",
                self._profile_path,
            )

        system = _CL_SYSTEM_TEMPLATE.format(profile=profile)
        user = _CL_USER_TEMPLATE.format(
            title=data["title"],
            company=data["company"],
            country=data["country"],
            reasoning=(reasoning or "")[:1000],
            description=(data.get("description") or "")[:2000],
        )

        result = claude_bridge.call_api(system, user, max_tokens=2048)

        if result.get("status") != "success":
            raise CoverLetterError(f"API error: {result.get('error', 'unknown')}")

        output = result.get("output", "").strip()
        if not output:
            raise CoverLetterError("API returned empty cover letter body")

        return output

    def _fill_template(self, body_text: str, job: dict) -> str:
        """Fill the LaTeX template with known fields and LLM-generated body."""
        tex = self._template.read_text(encoding="utf-8")

        company = _job_field(job, "company") or "Company"
        title = _job_field(job, "title") or "Position"
        country = _job_field(job, "country")
        city = _job_field(job, "city")

        country_name = "" if country == "REMOTE" else _COUNTRY_NAMES.get(country, country)
        # Build recipient city line from job city + country
        recipient_city = ""
        if city and not city.lower().startswith("remote"):
            recipient_city = f"{city}, {country_name}" if country_name else city
        elif country_name:
            recipient_city = country_name

        # Sender info
        tex = tex.replace("SENDER-NAME", escape_latex(self._candidate_name))
        tex = tex.replace("SENDER-EMAIL", escape_latex(self._candidate_email))
        tex = tex.replace("SENDER-ADDRESS", escape_latex(self._candidate_address))
        tex = tex.replace("SENDER-PHONE", escape_latex(self._candidate_phone))
        tex = tex.replace("SENDER-CITY", escape_latex(self._candidate_city))

        # Recipient info
        tex = tex.replace("RECIPIENT-COMPANY", escape_latex(company))
        tex = tex.replace("RECIPIENT-NAME", "")
        tex = tex.replace("RECIPIENT-STREET", "")
        tex = tex.replace("RECIPIENT-POSTCODE-CITY", escape_latex(recipient_city))
        tex = tex.replace("RECIPIENT-COUNTRY", "")

        # Date
        tex = tex.replace("LETTER-DATE", datetime.now(timezone.utc).strftime("%d %B %Y"))

        # Subject
        tex = tex.replace("SUBJECT-LINE", f"Application as {escape_latex(title)}")

        # Salutation
        tex = tex.replace("SALUTATION", "Dear Hiring Team,")

        # Body — split LLM output into paragraphs and escape each as plain text
        paragraphs = [
            escape_latex(_plain_body(p.strip()))
            for p in body_text.split("\n\n")
            if p.strip()
        ]

        # Map paragraphs to placeholder slots
        placeholders = [
            "BODY-PARAGRAPH-1",
            "BODY-PARAGRAPH-2",
            "BODY-PARAGRAPH-3",
            "BODY-PARAGRAPH-4",
            "CLOSING-PARAGRAPH",
        ]
        for i, placeholder in enumerate(placeholders):
            if i < len(paragraphs):
                tex = tex.replace(placeholder, paragraphs[i])
            else:
                tex = tex.replace(placeholder, "")

        # Closing
        tex = tex.replace("CLOSING-LINE", "Kind regards,")

        # Clean up lines that are just whitespace + \\ (from empty placeholders)
        tex = re.sub(r'^\s*\\\\\s*$', '', tex, flags=re.MULTILINE)
        # Remove resulting blank lines
        tex = re.sub(r'\n{3,}', '\n\n', tex)

        return tex

    def _job_folder(self, job: dict) -> Path:
        return role_dir(self._output_dir, job.get("country", ""), job.get("company", "unknown"), job.get("title", ""))
