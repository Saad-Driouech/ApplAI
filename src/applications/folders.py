"""
Read-only index of the job_applications/ folders.

Layouts: nested <country>/<Company>/<Role_Slug>/ (JD.txt, CV, prep files)
         flat   <country>/<Company>/ (CV + cover letter; also where approved bundles are promoted)
Hidden folders (.pending), archive folders and symlinks are skipped.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

from src.utils.file_manager import COUNTRY_FOLDERS

FOLDER_COUNTRIES = {folder: code for code, folder in COUNTRY_FOLDERS.items()}
_ARCHIVE_DIRS = {"old", "archive", "archived", "backup"}
_MAX_DEPTH = 4
_HEADER_KEYS = {"company", "role", "location", "url"}
_HEADER_LINES = 20


def normalize(text: str) -> str:
    """Lowercase, drop gender suffixes, underscores and punctuation (as the dedup key does)."""
    text = text.lower().replace("_", " ")
    text = re.sub(r"\s*[\(\[]\s*(?:m/f/d|f/m/d|m/w/d|w/m/d|f/m/x|all genders?|diverse)\s*[\)\]]\s*", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a: Optional[str], b: Optional[str]) -> float:
    a, b = normalize(a or ""), normalize(b or "")
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # "SAP" vs "SAP SE": a whole-word containment is a strong match
    if re.search(rf"\b{re.escape(a)}\b", b) or re.search(rf"\b{re.escape(b)}\b", a):
        return 0.9
    return round(SequenceMatcher(None, a, b).ratio(), 3)


@dataclass
class FolderRecord:
    country: str
    company: str                      # folder name with underscores as spaces
    role: Optional[str]               # None for the flat layout
    path: str                         # relative to the root, posix
    has_jd: bool
    has_cv: bool
    last_modified: datetime
    cv_pdf_modified: Optional[datetime] = None
    jd_header: dict[str, str] = field(default_factory=dict)


def _visible(path: Path) -> bool:
    if path.name.startswith((".", "~$")) or path.is_symlink():
        return False
    return not (path.is_dir() and path.name.lower() in _ARCHIVE_DIRS)


def _files(directory: Path, depth: int = _MAX_DEPTH) -> Iterator[Path]:
    for child in sorted(directory.iterdir()):
        if not _visible(child):
            continue
        if child.is_file():
            yield child
        elif child.is_dir() and depth > 0:
            yield from _files(child, depth - 1)


def _is_cv(path: Path) -> bool:
    stem = path.stem.lower()
    return ("_cv" in stem or "_resume" in stem) and path.suffix.lower() in {".pdf", ".tex", ".docx"}


def _is_cover_letter(path: Path) -> bool:
    return "cover_letter" in path.stem.lower()


def _is_role_dir(path: Path) -> bool:
    return any(f.name == "JD.txt" or _is_cv(f) for f in path.iterdir() if f.is_file() and _visible(f))


def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def parse_jd_header(jd: Path) -> dict[str, str]:
    """`Company:`, `Role:`, `Location:` and `URL:` lines at the top of a JD.txt."""
    header: dict[str, str] = {}
    with jd.open(encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= _HEADER_LINES:
                break
            m = re.match(r"^\s*([A-Za-z]+)\s*:\s*(.+?)\s*$", line)
            if m and m.group(1).lower() in _HEADER_KEYS:
                header.setdefault(m.group(1).lower(), m.group(2)[:300])
    return header


def _display(name: str) -> str:
    return name.replace("_", " ").strip()


class ApplicationFolders:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _record(self, country: str, company_dir: Path, files: list[Path], role_dir: Optional[Path]) -> FolderRecord:
        home = role_dir or company_dir
        jd = next((f for f in files if f.name == "JD.txt" and f.parent == home), None)
        pdfs = [f for f in files if _is_cv(f) and f.suffix.lower() == ".pdf"]
        mtimes = [f.stat().st_mtime for f in files] or [home.stat().st_mtime]
        return FolderRecord(
            country=country,
            company=_display(company_dir.name),
            role=_display(role_dir.name) if role_dir else None,
            path=self._rel(home),
            has_jd=jd is not None,
            has_cv=any(_is_cv(f) for f in files),
            last_modified=datetime.fromtimestamp(max(mtimes), timezone.utc),
            cv_pdf_modified=min((_mtime(f) for f in pdfs), default=None),
            jd_header=parse_jd_header(jd) if jd else {},
        )

    def _company_records(self, country: str, company_dir: Path) -> list[FolderRecord]:
        direct = [f for f in company_dir.iterdir() if f.is_file() and _visible(f)]
        roles = [d for d in sorted(company_dir.iterdir()) if d.is_dir() and _visible(d) and _is_role_dir(d)]
        records = [self._record(country, company_dir, list(_files(r)), r) for r in roles]
        if any(_is_cv(f) or _is_cover_letter(f) for f in direct) or (not roles and direct):
            records.append(self._record(country, company_dir, direct, None))
        return records

    def scan(self) -> list[FolderRecord]:
        if not self.root.is_dir():
            raise FileNotFoundError(f"Applications folder not found: {self.root}")
        records: list[FolderRecord] = []
        for country_dir in sorted(self.root.iterdir()):
            if not (country_dir.is_dir() and _visible(country_dir)):
                continue
            country = FOLDER_COUNTRIES.get(country_dir.name.lower())
            if country is None:
                continue  # resumes/, certificates/, logs/...
            for company_dir in sorted(country_dir.iterdir()):
                if company_dir.is_dir() and _visible(company_dir):
                    records.extend(self._company_records(country, company_dir))
        return records

    def relative(self, rel_path: str) -> str:
        """Normalized <country>/<Company>[/...] path inside the root; it need not exist yet (sync lag)."""
        rel_path = rel_path.strip()
        path = (self.root / rel_path).resolve()
        if (rel_path.startswith(("/", "\\")) or not path.is_relative_to(self.root)
                or len(path.relative_to(self.root).parts) < 2):
            raise ValueError(f"Not a <country>/<Company> folder inside the applications folder: {rel_path}")
        return self._rel(path)
