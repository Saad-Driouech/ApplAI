"""
Checks whether the postings of waiting applications are still online, so the dashboard can set the dead ones
apart. It only records what it found: the user decides what happens to an application.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import httpx

import src.database as db
from src.forms.reader import FormError, Posting, PostingClosed, locate, read_form, resolve
from src.logger import get_logger
from src.scrapers import arbeitsagentur
from src.scrapers.single_url import JobFetchError, PageGone, download

log = get_logger(__name__)

OPEN, CLOSED = "open", "closed"
LINK_DEAD = "link_dead"  # the job board dropped its link; the company may still be hiring

RECHECK_HOURS = 20
MAX_PER_RUN = 60
PAUSE_SECONDS = 1.0  # Arbeitnow answers 429 to quick bursts


def _get_status(url: str, headers: Optional[dict[str, str]] = None) -> int:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ApplAI/1.1)", **(headers or {})}
    return httpx.get(url, headers=headers, timeout=15.0, follow_redirects=False).status_code


def _find(row: Mapping[str, Any]) -> tuple[Optional[Posting], bool]:
    """(the posting on a supported ATS, whether an apply link was followed and works)."""
    if row["apply_url"] and (posting := locate("", "", row["apply_url"])):
        return posting, False
    if posting := locate(row["source"], row["external_id"], row["source_url"]):
        return posting, False
    target = resolve(row["source"], row["source_url"])
    return (locate("", "", target), True) if target else (None, False)


def check(row: Mapping[str, Any]) -> Optional[str]:
    """OPEN, CLOSED or LINK_DEAD, or None when the site gave no clear answer."""
    try:
        posting, followed = _find(row)
        if posting:
            read_form(posting)
            return OPEN
        if followed:
            return OPEN
        if row["source"] == "arbeitsagentur":
            status = _get_status(arbeitsagentur.detail_url(row["external_id"]), arbeitsagentur.HEADERS)
            return {200: OPEN, 404: CLOSED}.get(status)
        if row["source"] == "englishjobs":
            # Its links redirect to other job boards; whether this one still does is all it can tell
            status = _get_status(row["source_url"])
            return OPEN if 300 <= status < 400 else LINK_DEAD if status in (404, 410) else None
        if (row["source_url"] or "").startswith("https://"):
            download(row["source_url"])
            return OPEN
    except (PostingClosed, PageGone):
        return CLOSED
    except (FormError, JobFetchError, httpx.HTTPError) as exc:
        log.info("[postings] No answer for %s: %s", row["source_url"], exc)
    return None


def check_waiting(db_path: Path, *, check: Callable[[Mapping[str, Any]], Optional[str]] = check,
                  pause: float = PAUSE_SECONDS) -> int:
    """Check the waiting applications not checked for RECHECK_HOURS, longest ago first. Returns those not open."""
    before = (datetime.now(timezone.utc) - timedelta(hours=RECHECK_HOURS)).isoformat()
    with db.get_conn(db_path) as conn:
        rows = db.list_postings_to_check(conn, before, MAX_PER_RUN)
    gone = 0
    for i, row in enumerate(rows):
        if i:
            time.sleep(pause)
        state = check(row)
        gone += state in (CLOSED, LINK_DEAD)
        with db.get_conn(db_path) as conn:
            db.save_posting_state(conn, row["application_id"], state)
    log.info("[postings] Checked %d waiting applications, %d no longer open", len(rows), gone)
    return gone
