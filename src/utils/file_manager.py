"""
File management for the generate → approve/reject workflow.

Documents are generated into a temporary `.pending/{app_id}/` folder.
On approval they are promoted to `{country}/{company}/{role}/` with proper naming.
On rejection the pending folder is deleted.
"""
from __future__ import annotations

import re
import shutil
from datetime import date
from pathlib import Path

from src.logger import get_logger
from src.utils.sanitize import sanitize_company_for_path

log = get_logger(__name__)

COUNTRY_FOLDERS = {
    "DE": "germany", "AE": "uae", "SA": "ksa",
    "CH": "switzerland", "NL": "netherlands", "US": "us",
    "QA": "qatar", "GB": "uk", "FR": "france", "IT": "italy", "REMOTE": "remote",
}


def _sanitize_name(name: str) -> str:
    """Turn 'First Last' into 'First_Last', keeping only word characters."""
    return re.sub(r"[^\w]", "_", name.strip()).strip("_")


def pending_dir(working_dir: Path, app_id: str) -> Path:
    return working_dir / ".pending" / app_id


_GENDER_TAG = re.compile(r"\s*[\(\[]\s*(?:(?:[mfwdxn]\s*/\s*)+[mfwdxn]|all genders?|gn)\s*[\)\]]", re.IGNORECASE)


def role_folder_name(title: str) -> str:
    """'AI Engineer (m/f/d) - Berlin' -> 'AI_Engineer_Berlin'."""
    text = _GENDER_TAG.sub("", title or "")
    return re.sub(r"[^\w]+", "_", text).strip("_")[:60].rstrip("_") or "Unknown_Role"


def role_dir(working_dir: Path, country: str, company: str, title: str) -> Path:
    """<country>/<Company>/<Role>/"""
    code = country.upper()
    folder = COUNTRY_FOLDERS.get(code, code.lower() or "other")
    return working_dir / folder / sanitize_company_for_path(company) / role_folder_name(title)


def final_dir(working_dir: Path, country: str, company: str, title: str) -> Path:
    """The role folder, or the first free <Role>_YYYY-MM[_N] when it already holds files."""
    base = role_dir(working_dir, country, company, title)
    dated = f"{base.name}_{date.today():%Y-%m}"
    dest, n = base, 1
    while dest.is_dir() and any(dest.iterdir()):
        dest = base.with_name(dated if n == 1 else f"{dated}_{n}")
        n += 1
    return dest


def final_filenames(candidate_name: str, company: str) -> dict[str, str]:
    """Return a dict of target filenames for the four output files."""
    name = _sanitize_name(candidate_name)
    comp = sanitize_company_for_path(company)
    return {
        "cv_tex": f"{name}_{comp}_CV.tex",
        "cv_pdf": f"{name}_{comp}_CV.pdf",
        "cl_tex": f"{name}_{comp}_Cover_Letter.tex",
        "cl_pdf": f"{name}_{comp}_Cover_Letter.pdf",
    }


def promote_to_final(
    pending: Path,
    working_dir: Path,
    country: str,
    company: str,
    title: str,
    candidate_name: str,
) -> dict[str, str]:
    """
    Move .tex and .pdf files from pending to <country>/<Company>/<Role>/
    with the proper naming convention.

    Returns cv_path and cover_letter_path (absolute) and folder_path (relative to working_dir).
    """
    _require_pending_dir(pending)
    missing = [n for n in ("cv.pdf", "cover_letter.pdf") if not (pending / n).exists()]
    if missing:
        raise FileNotFoundError(f"Pending bundle {pending} is missing {missing}")

    dest = final_dir(working_dir, country, company, title)
    dest.mkdir(parents=True, exist_ok=True)
    names = final_filenames(candidate_name, company)

    file_map = {
        "cv.tex": names["cv_tex"],
        "cv.pdf": names["cv_pdf"],
        "cover_letter.tex": names["cl_tex"],
        "cover_letter.pdf": names["cl_pdf"],
    }

    for src_name, dst_name in file_map.items():
        src = pending / src_name
        if src.exists():
            shutil.copy2(src, dest / dst_name)

    # Clean up pending after successful copy
    cleanup_pending(pending)

    return {
        "cv_path": str(dest / names["cv_pdf"]),
        "cover_letter_path": str(dest / names["cl_pdf"]),
        "folder_path": dest.relative_to(working_dir).as_posix(),
    }


# Prefix of the documents a revision replaced, kept until the next revision or the decision
PREVIOUS = "previous_"


def replace_documents(draft: Path, pending: Path) -> None:
    """Replace a waiting application's documents with a draft's, keeping the replaced ones as previous_*."""
    for folder in (draft, pending):
        _require_pending_dir(folder)
    pending.mkdir(exist_ok=True)
    names = ("cv.tex", "cv.pdf", "cover_letter.tex", "cover_letter.pdf")
    for name in names:
        if (pending / name).exists():
            shutil.copy2(pending / name, pending / f"{PREVIOUS}{name}")
    for name in names:
        if (draft / name).exists():
            shutil.copy2(draft / name, pending / name)
    cleanup_pending(draft)


def _require_pending_dir(pending: Path) -> None:
    """Refuse to operate on anything that is not a `.pending/<app_id>` folder."""
    if pending.parent.name != ".pending" or pending.is_symlink():
        raise ValueError(f"Refusing to treat {pending} as a pending folder")


def cleanup_pending(pending: Path) -> None:
    """Delete a pending folder and all its contents."""
    _require_pending_dir(pending)
    if pending.exists() and pending.is_dir():
        shutil.rmtree(pending)
        log.info("Cleaned up pending folder: %s", pending)


def cleanup_stale_pending(working_dir: Path, keep: set[str], max_age_hours: int = 72) -> int:
    """Delete pending folders older than max_age_hours, except app IDs in *keep*. Returns count deleted."""
    import time
    base = working_dir / ".pending"
    if not base.exists():
        return 0
    cutoff = time.time() - max_age_hours * 3600
    deleted = 0
    for folder in base.iterdir():
        if folder.is_dir() and folder.name not in keep and folder.stat().st_mtime < cutoff:
            shutil.rmtree(folder)
            log.info("Cleaned up stale pending folder: %s", folder.name)
            deleted += 1
    return deleted
