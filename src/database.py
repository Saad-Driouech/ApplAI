"""
SQLite database layer for ApplAI.

Schema:
  jobs                — scraped, Claude-added and hand-prepared job records (pipeline status)
  applications        — documents, review decisions and the application status
  application_events  — dated history of application status changes
  application_forms   — the posting's form questions, Claude's answers and the browser filler's link
  scrape_runs         — audit trail of each scraper execution

All queries use parameterised statements (no f-strings in SQL).
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from src.logger import get_logger
from src.matching.language import german_requirement
from src.scrapers.location import OUTSIDE_TARGETS

log = get_logger(__name__)

# Bump this when the schema changes.
SCHEMA_VERSION = 17

# Failed attempts at the current stage (scoring or generation) before a job is marked 'failed'
MAX_ATTEMPTS = 3

# jobs.source for applications prepared outside the pipeline (hand-prep, imports)
MANUAL_SOURCE = "manual"

# Application status (what happened after sending); NULL means not sent
APP_STATUSES = ("applied", "interviewing", "offer", "accepted", "rejected", "withdrawn", "no_response")
CLOSED_STATUSES = ("rejected", "withdrawn", "no_response")
PRIORITIES = ("high", "medium", "low")
EVENT_ORIGINS = ("user", "import", "auto")

# Days without a reply before an 'applied' application becomes 'no_response'
NO_RESPONSE_DAYS = 90

_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

-- ── Jobs ──────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,          -- SHA-256 of (source + external_id)
    external_id     TEXT NOT NULL,             -- board-specific ID / URL hash
    source          TEXT NOT NULL,             -- scraper source_name, "mcp" (added by Claude) or "manual" (hand-prepared)
    title           TEXT NOT NULL,
    company         TEXT NOT NULL,
    city            TEXT,
    country         TEXT NOT NULL,             -- ISO 3166-1 alpha-2
    salary_info     TEXT,
    source_url      TEXT NOT NULL,
    description     TEXT,
    posted_at       TEXT,                      -- ISO-8601, nullable if board hides it
    scraped_at      TEXT NOT NULL,
    score           REAL,                      -- Gemini score 0-10 (NULL = not yet scored)
    score_reasoning TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
                    -- new | queued | generating | ready | delivered | approved | rejected | skipped | failed
    dedup_key       TEXT,                      -- normalized company+title for cross-source dedup
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status   ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_country  ON jobs(country);
CREATE INDEX IF NOT EXISTS idx_jobs_score    ON jobs(score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_scraped  ON jobs(scraped_at DESC);

-- ── Applications ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS applications (
    id              TEXT PRIMARY KEY,          -- UUID
    job_id          TEXT NOT NULL REFERENCES jobs(id),
    cv_path         TEXT,                      -- absolute path to generated PDF
    cover_letter_path TEXT,                    -- absolute path to generated .docx
    generated_at    TEXT,                      -- ISO-8601
    discord_msg_id TEXT,                       -- Discord message ID for the review gate
    user_decision   TEXT,                      -- NULL | "approved" | "rejected" | "gone" (posting closed)
    decision_at     TEXT,
    notion_page_id  TEXT,                      -- unused since Notion was removed
    notes           TEXT
);

CREATE INDEX IF NOT EXISTS idx_apps_job_id ON applications(job_id);
CREATE INDEX IF NOT EXISTS idx_apps_decision ON applications(user_decision);

-- ── Scrape runs ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS scrape_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    jobs_found  INTEGER DEFAULT 0,
    jobs_new    INTEGER DEFAULT 0,
    error       TEXT
);

-- ── Feedback events ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS feedback_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(id),
    event_type  TEXT NOT NULL,             -- "rescue", "approve", "reject"
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_job_id ON feedback_events(job_id);
CREATE INDEX IF NOT EXISTS idx_feedback_type   ON feedback_events(event_type);
"""

_MIGRATIONS = {
    2: [
        "ALTER TABLE jobs ADD COLUMN skip_reason TEXT",
    ],
    3: [
        "ALTER TABLE jobs ADD COLUMN dedup_key TEXT",
        "CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs(dedup_key)",
    ],
    4: [
        # Re-queue jobs whose unparseable LLM reply was stored as score 0
        """
        UPDATE jobs
        SET status = 'new', score = NULL, score_reasoning = NULL, skip_reason = NULL
        WHERE status = 'skipped' AND score = 0 AND score_reasoning LIKE 'Parse error%'
        """,
    ],
    5: [
        lambda conn: _migrate_v5_normalize_text(conn),
    ],
    6: [
        "ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE jobs ADD COLUMN last_error TEXT",
        "ALTER TABLE jobs ADD COLUMN attempted_at TEXT",
    ],
    7: [
        # 'submitted' meant "sent to Discord for review", not applied
        "UPDATE jobs SET status = 'delivered' WHERE status = 'submitted'",
    ],
    8: [
        """
        CREATE TABLE IF NOT EXISTS llm_usage (
            provider  TEXT NOT NULL,
            model     TEXT NOT NULL,
            day       TEXT NOT NULL,           -- provider's quota calendar day
            requests  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (provider, model, day)
        )
        """,
    ],
    9: [
        lambda conn: _migrate_v9_arbeitnow_country(conn),
    ],
    10: [
        lambda conn: _migrate_v10_arbeitnow_posted_at(conn),
    ],
    11: [
        # Remote roles were tagged with an assumed DE
        "UPDATE jobs SET country = 'REMOTE' WHERE country = 'DE' AND lower(city) LIKE 'remote%'",
    ],
    12: [
        # Companies whose public ATS job board the watchlist scraper polls
        """
        CREATE TABLE IF NOT EXISTS watched_companies (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            name                TEXT NOT NULL,
            ats                 TEXT NOT NULL,
            slug                TEXT NOT NULL,
            careers_url         TEXT,
            active              INTEGER NOT NULL DEFAULT 1,
            added_at            TEXT NOT NULL,
            last_checked_at     TEXT,
            last_job_count      INTEGER,
            last_relevant_count INTEGER,
            last_error          TEXT,
            UNIQUE(ats, slug)
        )
        """,
    ],
    13: [
        # Application status next to the pipeline status, with dated history
        "ALTER TABLE applications ADD COLUMN app_status TEXT",
        "ALTER TABLE applications ADD COLUMN applied_at TEXT",
        "ALTER TABLE applications ADD COLUMN applied_at_estimated INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE applications ADD COLUMN status_changed_at TEXT",
        "ALTER TABLE applications ADD COLUMN priority TEXT",
        "ALTER TABLE applications ADD COLUMN folder_path TEXT",  # relative to job_applications/
        "CREATE INDEX IF NOT EXISTS idx_apps_app_status ON applications(app_status)",
        "CREATE INDEX IF NOT EXISTS idx_apps_folder ON applications(folder_path)",
        """
        CREATE TABLE IF NOT EXISTS application_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id  TEXT NOT NULL REFERENCES applications(id),
            status          TEXT NOT NULL,
            changed_at      TEXT,                  -- NULL when the date is unknown
            origin          TEXT NOT NULL,         -- user | import | auto
            note            TEXT,
            created_at      TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_app_events_app ON application_events(application_id)",
    ],
    14: [
        # The posting's form, Claude's answers, and the link the browser filler uses
        """
        CREATE TABLE IF NOT EXISTS application_forms (
            application_id   TEXT PRIMARY KEY REFERENCES applications(id),
            ats              TEXT NOT NULL,
            slug             TEXT NOT NULL,
            posting_id       TEXT NOT NULL,
            apply_url        TEXT NOT NULL,
            fields_json      TEXT NOT NULL,
            compensation     TEXT,
            read_at          TEXT NOT NULL,
            answers_json     TEXT,             -- Claude's answers; profile defaults are not stored
            answered_at      TEXT,
            reported_json    TEXT,             -- fields the filler found on the page but not in fields_json
            token_hash       TEXT,             -- SHA-256 of the filler link's token
            token_expires_at TEXT,
            filled_at        TEXT,
            submitted_at     TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_forms_token ON application_forms(token_hash)",
    ],
    15: [
        # German level the posting requires (C1, fluent...); such jobs need a higher score to be queued
        "ALTER TABLE jobs ADD COLUMN german_level TEXT",
        lambda conn: _recompute_german_levels(conn),
    ],
    16: [
        # German "or" English, and "fluent English and German at B2", no longer count as German requirements
        lambda conn: _recompute_german_levels(conn),
    ],
    17: [
        # Whether the posting is still online: open, closed or link_dead (NULL = not known yet)
        "ALTER TABLE applications ADD COLUMN posting_state TEXT",
        "ALTER TABLE applications ADD COLUMN posting_checked_at TEXT",
    ],
}


def _recompute_german_levels(conn: sqlite3.Connection) -> None:
    """Record the German level every stored posting requires, replacing earlier detections."""
    rows = conn.execute(
        "SELECT id, title, description, german_level FROM jobs WHERE lower(title || ' ' || coalesce(description, '')) "
        "LIKE '%german%' OR lower(title || ' ' || coalesce(description, '')) LIKE '%deutsch%'"
    ).fetchall()
    updates = [(level, r["id"]) for r in rows
               if (level := _german_level(r["title"], r["description"])) != r["german_level"]]
    conn.executemany("UPDATE jobs SET german_level = ? WHERE id = ?", updates)
    log.info("Updated the required German level of %d jobs", len(updates))


def _german_level(title: Optional[str], description: Optional[str]) -> Optional[str]:
    return german_requirement(f"{title or ''}\n{description or ''}")


def _migrate_v10_arbeitnow_posted_at(conn: sqlite3.Connection) -> None:
    """Convert Arbeitnow Unix-timestamp posted_at values to ISO-8601 UTC."""
    from src.scrapers.arbeitnow import _iso_from_epoch

    rows = conn.execute(
        "SELECT id, posted_at FROM jobs WHERE source = 'arbeitnow' AND posted_at GLOB '[0-9]*' AND posted_at NOT LIKE '%-%'"
    ).fetchall()
    conn.executemany("UPDATE jobs SET posted_at = ? WHERE id = ?", [(_iso_from_epoch(r["posted_at"]), r["id"]) for r in rows])
    log.info("Converted posted_at to ISO for %d Arbeitnow jobs", len(rows))


def _migrate_v9_arbeitnow_country(conn: sqlite3.Connection) -> None:
    """Re-derive Arbeitnow countries from the stored location (all were hardcoded DE)."""
    from src.scrapers.location import infer_onsite_country

    rows = conn.execute("SELECT id, city, country FROM jobs WHERE source = 'arbeitnow'").fetchall()
    updates = [(infer_onsite_country(r["city"]), r["id"]) for r in rows]
    changed = [(code, job_id) for (code, job_id), r in zip(updates, rows) if code != r["country"]]
    conn.executemany("UPDATE jobs SET country = ? WHERE id = ?", changed)
    log.info("Re-tagged country for %d Arbeitnow jobs", len(changed))

def _migrate_v5_normalize_text(conn: sqlite3.Connection) -> None:
    """Re-normalize stored text (previously HTML-escaped) and recompute dedup keys."""
    from src.utils.sanitize import CONTENT_FIELDS, normalize_content

    updates = []
    rows = conn.execute(
        "SELECT id, title, company, city, description, salary_info FROM jobs"
    ).fetchall()
    for row in rows:
        fixed = {f: normalize_content(row[f], f) if row[f] is not None else None for f in CONTENT_FIELDS}
        if any(fixed[f] != row[f] for f in CONTENT_FIELDS):
            fixed["dedup_key"] = _compute_dedup_key(fixed["company"] or "", fixed["title"] or "")
            fixed["id"] = row["id"]
            updates.append(fixed)

    conn.executemany(
        """
        UPDATE jobs
        SET title = :title, company = :company, city = :city,
            description = :description, salary_info = :salary_info, dedup_key = :dedup_key
        WHERE id = :id
        """,
        updates,
    )
    log.info("Normalized stored text for %d job records", len(updates))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_dedup_key(company: str, title: str) -> str:
    """
    Normalized key for cross-source duplicate detection.

    Lowercases, removes gender suffixes (m/f/d etc.), strips punctuation,
    and collapses whitespace so that the same role posted on two boards
    maps to the same key.
    """
    def _norm(s: str) -> str:
        s = s.lower().strip()
        # Remove European gender suffixes: (m/f/d), (w/m/d), [all genders], etc.
        s = re.sub(
            r'\s*[\(\[]\s*(?:m/f/d|f/m/d|m/w/d|w/m/d|f/m/x|all genders?|diverse)\s*[\)\]]\s*',
            '',
            s,
            flags=re.IGNORECASE,
        )
        # Replace punctuation with spaces
        s = re.sub(r'[^\w\s]', ' ', s)
        # Collapse whitespace
        s = re.sub(r'\s+', ' ', s).strip()
        return s

    return f"{_norm(company)}|{_norm(title)}"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: Path) -> sqlite3.Connection:
    """
    Initialise (or migrate) the database.
    Returns an open connection; the caller owns the connection lifecycle.
    """
    conn = _connect(db_path)
    conn.executescript(_DDL)

    # Determine current version
    current = 0
    try:
        row = conn.execute(
            "SELECT MAX(version) as v FROM schema_meta"
        ).fetchone()
        if row and row["v"]:
            current = row["v"]
    except sqlite3.OperationalError:
        pass  # schema_meta doesn't exist yet

    # Run pending migrations
    for version in sorted(_MIGRATIONS.keys()):
        if version > current:
            for step in _MIGRATIONS[version]:
                if callable(step):
                    step(conn)
                    continue
                try:
                    conn.execute(step)
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (version, applied_at) VALUES (?, ?)",
                (version, _now()),
            )
            conn.commit()
            log.info("Applied database migration to version %d", version)

    # Record current schema version if fresh DB
    if current == 0:
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, _now()),
        )
        conn.commit()
        log.info("Database initialised at schema version %d", SCHEMA_VERSION)

    # Backfill dedup_key for any rows that predate the column
    _backfill_dedup_keys(conn)

    return conn


def _backfill_dedup_keys(conn: sqlite3.Connection) -> None:
    """Populate dedup_key for existing rows that have NULL."""
    rows = conn.execute(
        "SELECT id, company, title FROM jobs WHERE dedup_key IS NULL"
    ).fetchall()
    if not rows:
        return
    for row in rows:
        key = _compute_dedup_key(row["company"] or "", row["title"] or "")
        conn.execute("UPDATE jobs SET dedup_key = ? WHERE id = ?", (key, row["id"]))
    conn.commit()
    log.info("Backfilled dedup_key for %d existing job records", len(rows))


@contextmanager
def get_conn(db_path: Path) -> Generator[sqlite3.Connection, None, None]:
    """Context manager: opens a connection, commits on success, rolls back on error."""
    conn = _connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ── Job helpers ───────────────────────────────────────────────────────────


def upsert_job(conn: sqlite3.Connection, job: dict[str, Any]) -> bool:
    """
    Insert a new job record.  Returns True if inserted as a new unique job,
    False if it already existed (same source) or is a cross-source duplicate.

    Cross-source deduplication: if a job with the same normalized company+title
    already exists from any other source, this record is inserted as
    status='skipped' / skip_reason='duplicate' so it is never scored again.
    Copies located outside the target countries don't count (see find_by_dedup_key).

    The caller must have sanitized `job` through sanitize.sanitize_job() first.
    """
    job.setdefault("scraped_at", _now())
    job.setdefault("posted_at", None)
    job.setdefault("salary_info", None)
    job.setdefault("description", None)
    job.setdefault("city", None)

    dedup_key = _compute_dedup_key(job.get("company", ""), job.get("title", ""))
    job["dedup_key"] = dedup_key
    job["german_level"] = _german_level(job.get("title"), job.get("description"))

    originals = find_by_dedup_key(conn, job.get("company", ""), job.get("title", ""), country=job.get("country"))
    existing = next((o for o in originals if o["id"] != job["id"]), None)
    if existing:
        # Insert as a skipped duplicate so the audit trail is preserved
        cursor = conn.execute(
            """
            INSERT INTO jobs
                (id, external_id, source, title, company, city, country,
                 salary_info, source_url, description, posted_at, scraped_at,
                 status, skip_reason, dedup_key, german_level)
            VALUES
                (:id, :external_id, :source, :title, :company, :city, :country,
                 :salary_info, :source_url, :description, :posted_at, :scraped_at,
                 'skipped', 'duplicate', :dedup_key, :german_level)
            ON CONFLICT(source, external_id) DO NOTHING
            """,
            job,
        )
        if cursor.rowcount > 0:
            log.debug(
                "Cross-source duplicate skipped: %s @ %s (matches job %s)",
                job.get("title"), job.get("company"), existing["id"],
            )
        return False

    cursor = conn.execute(
        """
        INSERT INTO jobs
            (id, external_id, source, title, company, city, country,
             salary_info, source_url, description, posted_at, scraped_at,
             status, dedup_key, german_level)
        VALUES
            (:id, :external_id, :source, :title, :company, :city, :country,
             :salary_info, :source_url, :description, :posted_at, :scraped_at,
             'new', :dedup_key, :german_level)
        ON CONFLICT(source, external_id) DO NOTHING
        """,
        job,
    )
    return cursor.rowcount > 0


def update_score(
    conn: sqlite3.Connection,
    job_id: str,
    score: float,
    reasoning: str,
    new_status: str = "scored",
    skip_reason: Optional[str] = None,
) -> None:
    # A completed score starts the next stage with a clean attempt count
    conn.execute(
        """
        UPDATE jobs
        SET score = ?, score_reasoning = ?, status = ?, skip_reason = ?,
            attempts = 0, last_error = NULL
        WHERE id = ?
        """,
        (score, reasoning, new_status, skip_reason, job_id),
    )


def start_generation(conn: sqlite3.Connection, job_id: str) -> bool:
    """Atomically claim a queued job for generation. Returns False if it is no longer queued."""
    cursor = conn.execute(
        "UPDATE jobs SET status = 'generating', attempted_at = ? WHERE id = ? AND status = 'queued'",
        (_now(), job_id),
    )
    return cursor.rowcount > 0


def complete_stage(conn: sqlite3.Connection, job_id: str, status: str) -> None:
    """Move a job to its next status with a clean attempt count."""
    conn.execute(
        "UPDATE jobs SET status = ?, attempts = 0, last_error = NULL WHERE id = ?",
        (status, job_id),
    )


def record_failure(
    conn: sqlite3.Connection,
    job_id: str,
    retry_status: str,
    error: str,
    max_attempts: int = MAX_ATTEMPTS,
) -> bool:
    """Count a failed attempt; mark the job 'failed' once out of attempts. Returns True if it gave up."""
    conn.execute(
        """
        UPDATE jobs
        SET attempts = attempts + 1,
            last_error = ?,
            status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE ? END
        WHERE id = ?
        """,
        (error[:1000], max_attempts, retry_status, job_id),
    )
    row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return row is not None and row["status"] == "failed"


def recover_interrupted_generation(
    conn: sqlite3.Connection,
    older_than_minutes: int = 30,
    max_attempts: int = MAX_ATTEMPTS,
) -> int:
    """Count jobs stuck in 'generating' (crashed run) as a failed attempt. Returns the count."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)).isoformat()
    stuck = conn.execute(
        "SELECT id FROM jobs WHERE status = 'generating' AND (attempted_at IS NULL OR attempted_at < ?)",
        (cutoff,),
    ).fetchall()
    for row in stuck:
        record_failure(conn, row["id"], "queued", "Generation interrupted (process stopped)", max_attempts)
    return len(stuck)


def update_status(conn: sqlite3.Connection, job_id: str, status: str) -> None:
    conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))


def get_jobs_by_status(
    conn: sqlite3.Connection,
    status: str,
    limit: Optional[int] = 100,
) -> list[sqlite3.Row]:
    """Best score first, then newest. limit=None returns all."""
    return conn.execute(
        "SELECT * FROM jobs WHERE status = ? ORDER BY score DESC, scraped_at DESC LIMIT ?",
        (status, -1 if limit is None else limit),
    ).fetchall()


_JOB_LIST_COLUMNS = (
    "j.id, j.source, j.title, j.company, j.city, j.country, j.source_url, j.posted_at, "
    "j.scraped_at, j.score, j.score_reasoning, j.status, j.skip_reason, j.last_error, j.german_level, "
    "a.id AS application_id, a.user_decision, a.decision_at"
)
# Hand-prepared applications have no generated_at
_LATEST_APPLICATION = (
    "SELECT id FROM applications WHERE job_id = j.id ORDER BY COALESCE(generated_at, applied_at) DESC LIMIT 1"
)


def list_jobs(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = None,
    country: Optional[str] = None,
    company: Optional[str] = None,
    since: Optional[str] = None,
    min_score: Optional[float] = None,
    limit: int = 50,
) -> list[sqlite3.Row]:
    """Filter jobs (newest first) joined with their latest application. company is a substring match."""
    clauses, params = [], []
    if status:
        clauses.append("j.status = ?")
        params.append(status)
    if country:
        clauses.append("j.country = ?")
        params.append(country)
    if company:
        clauses.append("j.company LIKE ? ESCAPE '\\'")
        escaped = company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")
    if since:
        clauses.append("j.scraped_at >= ?")
        params.append(since)
    if min_score is not None:
        clauses.append("j.score >= ?")
        params.append(min_score)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # where is built only from the fixed clauses above; all values are bound parameters
    sql = f"""
        SELECT {_JOB_LIST_COLUMNS}
        FROM jobs j
        LEFT JOIN applications a ON a.id = ({_LATEST_APPLICATION})
        {where}
        ORDER BY j.scraped_at DESC
        LIMIT ?
    """
    return conn.execute(sql, (*params, limit)).fetchall()


def get_job_summary(conn: sqlite3.Connection, job_id: str) -> Optional[sqlite3.Row]:
    """One job joined with its latest application, or None."""
    # Interpolates module constants only; the id is a bound parameter
    sql = f"""
        SELECT {_JOB_LIST_COLUMNS}
        FROM jobs j
        LEFT JOIN applications a ON a.id = ({_LATEST_APPLICATION})
        WHERE j.id = ?
    """  # nosec B608
    return conn.execute(sql, (job_id,)).fetchone()


def find_by_dedup_key(
    conn: sqlite3.Connection, company: str, title: str, country: Optional[str] = None,
) -> list[sqlite3.Row]:
    """
    Original (non-duplicate) jobs whose normalized company+title matches. With the *country* of a job
    in reach, copies that are or will be skipped for their location are left out: they never get scored,
    so they must not block it.
    """
    in_reach = country is not None and country != OUTSIDE_TARGETS
    # Interpolates module constants only; the values are bound parameters
    sql = f"""
        SELECT {_JOB_LIST_COLUMNS}
        FROM jobs j
        LEFT JOIN applications a ON a.id = ({_LATEST_APPLICATION})
        WHERE j.dedup_key = ?
          AND (j.skip_reason IS NULL OR j.skip_reason != 'duplicate')
          AND NOT (? AND (COALESCE(j.skip_reason, '') = 'location' OR (j.status = 'new' AND j.country = ?)))
        ORDER BY j.scraped_at DESC
    """  # nosec B608
    return conn.execute(sql, (_compute_dedup_key(company, title), in_reach, OUTSIDE_TARGETS)).fetchall()


def expire_stale_jobs(conn: sqlite3.Connection, max_age_days: int) -> int:
    """Skip 'new'/'queued' jobs scraped more than max_age_days ago. Returns the count."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    cursor = conn.execute(
        """
        UPDATE jobs SET status = 'skipped', skip_reason = 'expired'
        WHERE status IN ('new', 'queued') AND scraped_at < ?
        """,
        (cutoff,),
    )
    return cursor.rowcount


def expire_job(conn: sqlite3.Connection, job_id: str) -> None:
    """Skip one job whose posting has closed."""
    conn.execute("UPDATE jobs SET status = 'skipped', skip_reason = 'expired' WHERE id = ?", (job_id,))


def job_exists(conn: sqlite3.Connection, source: str, external_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE source = ? AND external_id = ?",
        (source, external_id),
    ).fetchone()
    return row is not None


# ── Application helpers ───────────────────────────────────────────────────


def create_application(conn: sqlite3.Connection, app: dict[str, Any]) -> None:
    sql = """
        INSERT INTO applications
            (id, job_id, cv_path, cover_letter_path, generated_at)
        VALUES
            (:id, :job_id, :cv_path, :cover_letter_path, :generated_at)
    """
    app.setdefault("generated_at", _now())
    conn.execute(sql, app)


def record_user_decision(
    conn: sqlite3.Connection,
    app_id: str,
    decision: str,          # "approved" | "rejected" | "gone"
) -> bool:
    """Atomically record a decision if none exists. Returns True only for the first caller."""
    cursor = conn.execute(
        """
        UPDATE applications
        SET user_decision = ?, decision_at = ?
        WHERE id = ? AND user_decision IS NULL
        """,
        (decision, _now(), app_id),
    )
    return cursor.rowcount > 0


def release_user_decision(conn: sqlite3.Connection, app_id: str) -> None:
    """Undo a claimed decision so the user can retry after a failure."""
    conn.execute(
        "UPDATE applications SET user_decision = NULL, decision_at = NULL WHERE id = ?",
        (app_id,),
    )


# ── Application status helpers ────────────────────────────────────────────


def _check_choice(value: Optional[str], allowed: tuple[str, ...], field: str) -> None:
    if value is not None and value not in allowed:
        raise ValueError(f"'{field}' must be one of: {', '.join(allowed)}")


def manual_job_id(folder_path: Optional[str], company: str, title: str) -> tuple[str, str]:
    """(id, external_id) of a hand-prepared job, keyed by its folder or else its company+title."""
    external_id = hashlib.sha256((folder_path or _compute_dedup_key(company, title)).encode()).hexdigest()
    return hashlib.sha256(f"{MANUAL_SOURCE}:{external_id}".encode()).hexdigest(), external_id


def register_application(
    conn: sqlite3.Connection,
    *,
    job_id: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None,
    country: Optional[str] = None,
    city: Optional[str] = None,
    source_url: Optional[str] = None,
    description: Optional[str] = None,
    folder_path: Optional[str] = None,
    priority: Optional[str] = None,
    sent_at: Optional[str] = None,
) -> dict[str, Any]:
    """
    Find or create the job and its application row; does not set a status.

    Without job_id, a job with the same company+title is reused (any pipeline status),
    else a 'manual' job is inserted. The job's latest application is reused unless it
    belongs to a different folder or was closed before sent_at (a repeat application).
    Returns application_id, job_id, job_created, application_created.
    """
    _check_choice(priority, PRIORITIES, "priority")
    job_created = False
    if job_id:
        if not conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
            raise LookupError(f"Job {job_id} not found")
    else:
        if not (company and title and country):
            raise ValueError("'company', 'title' and 'country' are required without 'job_id'")
        originals = find_by_dedup_key(conn, company, title)
        if originals:
            job_id = originals[0]["id"]
        else:
            job_id, external_id = manual_job_id(folder_path, company, title)
            cursor = conn.execute(
                """
                INSERT INTO jobs
                    (id, external_id, source, title, company, city, country, source_url,
                     description, scraped_at, status, dedup_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?)
                ON CONFLICT(source, external_id) DO NOTHING
                """,
                (job_id, external_id, MANUAL_SOURCE, title, company, city, country, source_url or "",
                 description, _now(), _compute_dedup_key(company, title)),
            )
            job_created = cursor.rowcount > 0

    app = None
    if folder_path:
        app = find_application_by_folder(conn, folder_path)
    if app is None:
        latest = conn.execute(
            "SELECT id, folder_path, app_status, COALESCE(status_changed_at, applied_at, '') AS closed_at "
            "FROM applications WHERE job_id = ? ORDER BY COALESCE(generated_at, applied_at) DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        repeat = (latest and sent_at and latest["app_status"] in CLOSED_STATUSES
                  and sent_at[:10] > latest["closed_at"][:10])
        if latest and not repeat and (folder_path is None or latest["folder_path"] in (None, folder_path)):
            app = latest

    if app is None:
        app_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO applications (id, job_id, folder_path, priority) VALUES (?, ?, ?, ?)",
            (app_id, job_id, folder_path, priority),
        )
        return {"application_id": app_id, "job_id": job_id, "job_created": job_created, "application_created": True}

    conn.execute(
        "UPDATE applications SET folder_path = COALESCE(folder_path, ?), priority = COALESCE(?, priority) WHERE id = ?",
        (folder_path, priority, app["id"]),
    )
    return {"application_id": app["id"], "job_id": job_id, "job_created": job_created, "application_created": False}


def set_application_status(
    conn: sqlite3.Connection,
    application_id: str,
    status: str,
    *,
    changed_at: Optional[str] = None,
    estimated: bool = False,
    note: Optional[str] = None,
    origin: str = "user",
) -> bool:
    """
    Record a status change with its date (None = unknown). Returns False when the
    application already has that status. The first 'applied' also sets applied_at.
    """
    _check_choice(status, APP_STATUSES, "status")
    _check_choice(origin, EVENT_ORIGINS, "origin")
    row = conn.execute(
        "SELECT app_status, applied_at FROM applications WHERE id = ?", (application_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"Application {application_id} not found")
    if row["app_status"] == status:
        return False
    conn.execute(
        """
        INSERT INTO application_events (application_id, status, changed_at, origin, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (application_id, status, changed_at, origin, note, _now()),
    )
    conn.execute(
        "UPDATE applications SET app_status = ?, status_changed_at = ? WHERE id = ?",
        (status, changed_at, application_id),
    )
    if status == "applied" and row["applied_at"] is None and changed_at:
        set_applied_at(conn, application_id, changed_at, estimated=estimated)
    return True


def close_unanswered(conn: sqlite3.Connection, days: int = NO_RESPONSE_DAYS) -> int:
    """
    Set 'applied' applications with no change for that many days to 'no_response', dated the day
    the wait ended. Undated ones are left alone. Returns the count.
    """
    today = datetime.now(timezone.utc).date()
    rows = conn.execute(
        """
        SELECT id, max(substr(applied_at, 1, 10), substr(COALESCE(status_changed_at, ''), 1, 10)) AS since
        FROM applications WHERE app_status = 'applied' AND applied_at IS NOT NULL
        """
    ).fetchall()
    closed = 0
    for row in rows:
        ended = date.fromisoformat(row["since"]) + timedelta(days=days)
        if ended <= today:
            closed += set_application_status(conn, row["id"], "no_response", changed_at=ended.isoformat(),
                                             note=f"No reply for {days} days", origin="auto")
    return closed


def set_applied_at(conn: sqlite3.Connection, application_id: str, applied_at: str, *, estimated: bool = False) -> None:
    conn.execute(
        "UPDATE applications SET applied_at = ?, applied_at_estimated = ? WHERE id = ?",
        (applied_at, int(estimated), application_id),
    )


def set_priority(conn: sqlite3.Connection, application_id: str, priority: Optional[str]) -> None:
    _check_choice(priority, PRIORITIES, "priority")
    conn.execute("UPDATE applications SET priority = ? WHERE id = ?", (priority, application_id))


_APPLICATION_COLUMNS = (
    "a.id AS application_id, a.job_id, j.company, j.title, j.city, j.country, j.source, j.source_url, "
    "j.status AS pipeline_status, j.score, a.app_status, a.applied_at, a.applied_at_estimated, "
    "a.status_changed_at, a.priority, a.folder_path, a.user_decision, a.decision_at, a.generated_at, a.cv_path, "
    "a.cover_letter_path"
)
# Most recent activity on an application, for sorting and 'since' filters
_LAST_ACTIVITY = "COALESCE(a.status_changed_at, a.applied_at, a.decision_at, a.generated_at)"


def list_applications(
    conn: sqlite3.Connection,
    *,
    app_status: Optional[str] = None,
    priority: Optional[str] = None,
    country: Optional[str] = None,
    company: Optional[str] = None,
    since: Optional[str] = None,
    include_unsent: bool = False,
    limit: int = 100,
) -> list[sqlite3.Row]:
    """Applications joined with their job, most recent activity first. company is a substring match."""
    clauses, params = [], []
    if app_status:
        clauses.append("a.app_status = ?")
        params.append(app_status)
    elif not include_unsent:
        clauses.append("a.app_status IS NOT NULL")
    if priority:
        clauses.append("a.priority = ?")
        params.append(priority)
    if country:
        clauses.append("j.country = ?")
        params.append(country)
    if company:
        clauses.append("j.company LIKE ? ESCAPE '\\'")
        escaped = company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")
    if since:
        clauses.append(f"{_LAST_ACTIVITY} >= ?")
        params.append(since)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # where is built only from the fixed clauses above; all values are bound parameters
    sql = f"""
        SELECT {_APPLICATION_COLUMNS}, {_LAST_ACTIVITY} AS last_activity
        FROM applications a JOIN jobs j ON j.id = a.job_id
        {where}
        ORDER BY last_activity IS NULL, last_activity DESC
        LIMIT ?
    """  # nosec B608
    return conn.execute(sql, (*params, limit)).fetchall()


def list_waiting_applications(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Applications neither sent nor dismissed, best score first, then newest."""
    # Interpolates module constants only
    sql = f"""
        SELECT {_APPLICATION_COLUMNS}, j.score_reasoning, j.posted_at, j.external_id, j.german_level,
               a.posting_state
        FROM applications a JOIN jobs j ON j.id = a.job_id
        WHERE a.app_status IS NULL AND a.user_decision IS NULL
        ORDER BY j.score DESC, a.generated_at DESC
    """  # nosec B608
    return conn.execute(sql).fetchall()


def list_postings_to_check(conn: sqlite3.Connection, checked_before: str, limit: int) -> list[sqlite3.Row]:
    """Waiting applications whose posting was never checked or not since checked_before, longest ago first."""
    return conn.execute(
        """
        SELECT a.id AS application_id, j.source, j.external_id, j.source_url, f.apply_url
        FROM applications a JOIN jobs j ON j.id = a.job_id
        LEFT JOIN application_forms f ON f.application_id = a.id
        WHERE a.app_status IS NULL AND a.user_decision IS NULL AND j.source_url != ''
          AND (a.posting_checked_at IS NULL OR a.posting_checked_at < ?)
        ORDER BY a.posting_checked_at IS NOT NULL, a.posting_checked_at, j.score DESC
        LIMIT ?
        """,
        (checked_before, limit),
    ).fetchall()


def save_posting_state(conn: sqlite3.Connection, application_id: str, state: Optional[str]) -> None:
    """Record a check of the posting; without a clear answer (None) the last known state stays."""
    conn.execute("UPDATE applications SET posting_state = coalesce(?, posting_state), posting_checked_at = ? WHERE id = ?",
                 (state, _now(), application_id))


def get_waiting_application(conn: sqlite3.Connection, job_id: str) -> Optional[sqlite3.Row]:
    """The job's generated application that waits for a decision, or None. Its documents can still be replaced."""
    return conn.execute(
        """
        SELECT a.id, a.cv_path, a.cover_letter_path, j.status
        FROM applications a JOIN jobs j ON j.id = a.job_id
        WHERE a.job_id = ? AND a.generated_at IS NOT NULL AND a.app_status IS NULL AND a.user_decision IS NULL
          AND j.status IN ('ready', 'delivered')
        ORDER BY a.generated_at DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()


def list_recent_status_changes(conn: sqlite3.Connection, days: int = 7, limit: int = 20) -> list[sqlite3.Row]:
    """Status changes recorded in the last days, newest first, without imported and automatic ones."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return conn.execute(
        """
        SELECT e.application_id, j.company, j.title, e.status, e.changed_at, e.note
        FROM application_events e
        JOIN applications a ON a.id = e.application_id
        JOIN jobs j ON j.id = a.job_id
        WHERE e.origin = 'user' AND e.created_at >= ?
        ORDER BY e.id DESC LIMIT ?
        """,
        (cutoff, limit),
    ).fetchall()


def get_application(conn: sqlite3.Connection, application_id: str) -> Optional[sqlite3.Row]:
    """One application joined with its job, or None."""
    sql = f"""
        SELECT {_APPLICATION_COLUMNS}, {_LAST_ACTIVITY} AS last_activity
        FROM applications a JOIN jobs j ON j.id = a.job_id
        WHERE a.id = ?
    """  # nosec B608
    return conn.execute(sql, (application_id,)).fetchone()


def list_application_events(conn: sqlite3.Connection, application_id: str) -> list[sqlite3.Row]:
    """Status history, oldest first (undated events in insertion order)."""
    return conn.execute(
        """
        SELECT status, changed_at, origin, note, created_at FROM application_events
        WHERE application_id = ? ORDER BY id
        """,
        (application_id,),
    ).fetchall()


def find_application_by_folder(conn: sqlite3.Connection, folder_path: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT id, job_id, folder_path FROM applications WHERE folder_path = ?", (folder_path,)
    ).fetchone()


def registered_folder_paths(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT folder_path FROM applications WHERE folder_path IS NOT NULL").fetchall()
    return {r["folder_path"] for r in rows}


def count_by_application_status(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT app_status, COUNT(*) AS n FROM applications WHERE app_status IS NOT NULL GROUP BY app_status"
    ).fetchall()
    return {r["app_status"]: r["n"] for r in rows}


def delete_application(conn: sqlite3.Connection, application_id: str) -> bool:
    """Delete an application, its history and its form. Returns False if it did not exist."""
    conn.execute("DELETE FROM application_events WHERE application_id = ?", (application_id,))
    conn.execute("DELETE FROM application_forms WHERE application_id = ?", (application_id,))
    return conn.execute("DELETE FROM applications WHERE id = ?", (application_id,)).rowcount > 0


# ── Application forms ─────────────────────────────────────────────────────


def save_form(conn: sqlite3.Connection, application_id: str, *, ats: str, slug: str, posting_id: str,
              apply_url: str, fields_json: str, compensation: str) -> None:
    """Store (or refresh) the posting's form; answers, token and dates stay."""
    conn.execute(
        """
        INSERT INTO application_forms (application_id, ats, slug, posting_id, apply_url, fields_json,
                                       compensation, read_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(application_id) DO UPDATE SET
            ats = excluded.ats, slug = excluded.slug, posting_id = excluded.posting_id,
            apply_url = excluded.apply_url, fields_json = excluded.fields_json,
            compensation = excluded.compensation, read_at = excluded.read_at
        """,
        (application_id, ats, slug, posting_id, apply_url, fields_json, compensation, _now()),
    )


def get_form(conn: sqlite3.Connection, application_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM application_forms WHERE application_id = ?", (application_id,)).fetchone()


def save_form_answers(conn: sqlite3.Connection, application_id: str, answers_json: str) -> None:
    conn.execute("UPDATE application_forms SET answers_json = ?, answered_at = ? WHERE application_id = ?",
                 (answers_json, _now(), application_id))


def set_fill_token(conn: sqlite3.Connection, application_id: str, token_hash: str, expires_at: str) -> None:
    """A new filler link replaces the previous one."""
    conn.execute("UPDATE application_forms SET token_hash = ?, token_expires_at = ? WHERE application_id = ?",
                 (token_hash, expires_at, application_id))


def get_form_by_token(conn: sqlite3.Connection, token_hash: str) -> Optional[sqlite3.Row]:
    """The form whose filler link is token_hash and has not expired."""
    return conn.execute(
        "SELECT * FROM application_forms WHERE token_hash = ? AND token_expires_at > ?", (token_hash, _now()),
    ).fetchone()


def mark_form(conn: sqlite3.Connection, application_id: str, column: str, value: Optional[str] = None) -> None:
    """Set filled_at, submitted_at (to now) or reported_json (to value)."""
    if column not in ("filled_at", "submitted_at", "reported_json"):
        raise ValueError(f"Unknown form column {column}")
    # Interpolates one of three fixed column names only
    sql = f"UPDATE application_forms SET {column} = ? WHERE application_id = ?"  # nosec B608
    conn.execute(sql, (value if column == "reported_json" else _now(), application_id))


# ── Scrape run helpers ────────────────────────────────────────────────────


def start_scrape_run(conn: sqlite3.Connection, source: str) -> int:
    cursor = conn.execute(
        "INSERT INTO scrape_runs (source, started_at) VALUES (?, ?)",
        (source, _now()),
    )
    conn.commit()
    return cursor.lastrowid  # type: ignore[return-value]


def finish_scrape_run(
    conn: sqlite3.Connection,
    run_id: int,
    jobs_found: int,
    jobs_new: int,
    error: Optional[str] = None,
) -> None:
    conn.execute(
        """
        UPDATE scrape_runs
        SET finished_at = ?, jobs_found = ?, jobs_new = ?, error = ?
        WHERE id = ?
        """,
        (_now(), jobs_found, jobs_new, error, run_id),
    )


# ── Watchlist helpers ─────────────────────────────────────────────────────


def add_watched_company(
    conn: sqlite3.Connection, name: str, ats: str, slug: str, careers_url: Optional[str] = None,
) -> tuple[int, bool]:
    """Watch a company's board, reactivating it if it was unwatched. Returns (id, newly added)."""
    row = conn.execute("SELECT id FROM watched_companies WHERE ats = ? AND slug = ?", (ats, slug)).fetchone()
    if row:
        conn.execute(
            "UPDATE watched_companies SET active = 1, name = ?, careers_url = COALESCE(?, careers_url) WHERE id = ?",
            (name, careers_url, row["id"]),
        )
        return row["id"], False
    cursor = conn.execute(
        "INSERT INTO watched_companies (name, ats, slug, careers_url, added_at) VALUES (?, ?, ?, ?, ?)",
        (name, ats, slug, careers_url, _now()),
    )
    return cursor.lastrowid, True  # type: ignore[return-value]


def list_watched_companies(conn: sqlite3.Connection, active_only: bool = True) -> list[sqlite3.Row]:
    sql = "SELECT * FROM watched_companies"
    if active_only:
        sql += " WHERE active = 1"
    return conn.execute(sql + " ORDER BY name COLLATE NOCASE").fetchall()


def get_watched_company(conn: sqlite3.Connection, company_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM watched_companies WHERE id = ?", (company_id,)).fetchone()


def deactivate_watched_company(conn: sqlite3.Connection, company_id: int) -> bool:
    cursor = conn.execute("UPDATE watched_companies SET active = 0 WHERE id = ? AND active = 1", (company_id,))
    return cursor.rowcount > 0


def record_watch_check(
    conn: sqlite3.Connection, company_id: int, job_count: Optional[int], relevant_count: Optional[int],
    error: Optional[str] = None,
) -> None:
    """Store the outcome of polling one board; counts are kept from the last success when it failed."""
    conn.execute(
        """
        UPDATE watched_companies
        SET last_checked_at = ?, last_error = ?,
            last_job_count = COALESCE(?, last_job_count),
            last_relevant_count = COALESCE(?, last_relevant_count)
        WHERE id = ?
        """,
        (_now(), error, job_count, relevant_count, company_id),
    )


# ── LLM usage helpers ─────────────────────────────────────────────────────


def get_llm_usage(conn: sqlite3.Connection, provider: str, model: str, day: str) -> int:
    row = conn.execute(
        "SELECT requests FROM llm_usage WHERE provider = ? AND model = ? AND day = ?",
        (provider, model, day),
    ).fetchone()
    return row["requests"] if row else 0


def increment_llm_usage(conn: sqlite3.Connection, provider: str, model: str, day: str) -> None:
    conn.execute(
        """
        INSERT INTO llm_usage (provider, model, day, requests) VALUES (?, ?, ?, 1)
        ON CONFLICT(provider, model, day) DO UPDATE SET requests = requests + 1
        """,
        (provider, model, day),
    )


# ── Feedback helpers ─────────────────────────────────────────────────────


def record_feedback_event(
    conn: sqlite3.Connection,
    job_id: str,
    event_type: str,
) -> None:
    conn.execute(
        "INSERT INTO feedback_events (job_id, event_type, created_at) VALUES (?, ?, ?)",
        (job_id, event_type, _now()),
    )


def get_recent_skipped(
    conn: sqlite3.Connection,
    days: int = 7,
    limit: int = 10,
) -> list[sqlite3.Row]:
    """Recently skipped jobs worth offering for rescue (not duplicates or expired), best score first."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return conn.execute(
        """
        SELECT id, title, company, country, score, skip_reason, source_url
        FROM jobs
        WHERE status = 'skipped'
          AND COALESCE(skip_reason, '') NOT IN ('duplicate', 'expired')
          AND scraped_at >= ?
        ORDER BY score DESC
        LIMIT ?
        """,
        (cutoff, limit),
    ).fetchall()


def rescue_job(conn: sqlite3.Connection, job_id: str) -> bool:
    """Atomically move a skipped job to 'queued'. Returns False if it was not skipped."""
    cursor = conn.execute(
        """
        UPDATE jobs SET status = 'queued', skip_reason = NULL, attempts = 0, last_error = NULL
        WHERE id = ? AND status = 'skipped'
        """,
        (job_id,),
    )
    return cursor.rowcount > 0
