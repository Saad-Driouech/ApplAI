"""
The form of an application that waits: read once from the ATS, answered by Claude, and filled in the
user's browser through a link that works for that one application and expires. ApplAI never submits.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import src.database as db
from src.forms import answers as form_answers
from src.forms.reader import Form, FormError, FormField, Posting, locate, read_form, resolve

TOKEN_HOURS = 2
UNSUPPORTED = ("ApplAI fills Greenhouse, Ashby, Lever, Personio, Recruitee and JOIN forms only; this posting is on "
               "another site, so apply by hand")


class FormUnavailable(Exception):
    """There is no form to work with; the message says why."""


class NotWaiting(Exception):
    """The application was sent or dismissed; its form is no longer filled or answered."""


class AnswersExist(Exception):
    """Answers are only replaced with revise=true."""


def _application(conn, application_id: str):
    row = conn.execute(
        """
        SELECT a.id, a.app_status, a.user_decision, j.source, j.external_id, j.source_url
        FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.id = ?
        """,
        (application_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"Application {application_id} not found")
    return row


def _require_waiting(app) -> None:
    if app["app_status"] is not None or app["user_decision"] is not None:
        raise NotWaiting("This application was already sent or dismissed")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def fields(form_row) -> list[FormField]:
    return [FormField(**f) for f in json.loads(form_row["fields_json"])]


def stored_answers(form_row) -> list[dict[str, Any]]:
    return json.loads(form_row["answers_json"]) if form_row["answers_json"] else []


def defaults(form_row) -> dict[str, form_answers.Answer]:
    env = os.environ
    return form_answers.profile_defaults(fields(form_row), env.get("CANDIDATE_NAME", ""),
                                         env.get("CANDIDATE_EMAIL", ""), env.get("CANDIDATE_PHONE", ""))


def ensure_form(db_path: Path, application_id: str, *, refresh: bool = False,
                read: Optional[Callable[[Posting], Form]] = None):
    """The stored form, read from the ATS first if there is none (or refresh). Raises FormUnavailable."""
    read = read or read_form
    with db.get_conn(db_path) as conn:
        app = _application(conn, application_id)
        row = db.get_form(conn, application_id)
    if row is not None and not refresh:
        return row
    posting = locate(app["source"], app["external_id"], app["source_url"])
    try:
        if posting is None and (url := resolve(app["source"], app["source_url"])):
            posting = locate("", "", url)
        if posting is None:
            raise FormUnavailable(UNSUPPORTED)
        form = read(posting)
    except FormError as exc:
        raise FormUnavailable(str(exc)) from exc
    with db.get_conn(db_path) as conn:
        db.save_form(conn, application_id, ats=posting.ats, slug=posting.slug, posting_id=posting.posting_id,
                     apply_url=form.apply_url, fields_json=json.dumps([asdict(f) for f in form.fields]),
                     compensation=form.compensation)
        return db.get_form(conn, application_id)


def fill_plan(form_row) -> dict[str, list[dict[str, Any]]]:
    return form_answers.plan(fields(form_row), form_answers.merged(fields(form_row), defaults(form_row),
                                                                   stored_answers(form_row)))


def record_answers(db_path: Path, application_id: str, raw: list[dict[str, Any]], *, revise: bool) -> dict[str, Any]:
    """
    Check and store Claude's answers. Raises AnswerError, AnswersExist, NotWaiting or FormUnavailable;
    returns the fill plan.
    """
    with db.get_conn(db_path) as conn:
        _require_waiting(_application(conn, application_id))
    row = ensure_form(db_path, application_id)
    if row["answers_json"] and not revise:
        raise AnswersExist("This application's form is already answered; answers are only replaced with "
                           "revise=true, when the user asked for it")
    checked = form_answers.validate(fields(row), raw)
    with db.get_conn(db_path) as conn:
        db.save_form_answers(conn, application_id, json.dumps([a.as_dict() for a in checked]))
        row = db.get_form(conn, application_id)
    return fill_plan(row)


def summary(db_path: Path, application_id: str) -> Optional[dict[str, Any]]:
    """What the dashboard shows about the form, or None when it was never read."""
    with db.get_conn(db_path) as conn:
        row = db.get_form(conn, application_id)
    if row is None:
        return None
    by_key = {f.key: f for f in fields(row)}
    answers = form_answers.merged(fields(row), defaults(row), stored_answers(row))
    plan = fill_plan(row)
    return {
        "ats": row["ats"],
        "answered": bool(row["answers_json"]),
        "filled_at": row["filled_at"],
        "fill_count": len(plan["fill"]),
        "left_empty": plan["left_empty"],
        "missing": [e["label"] for e in plan["missing"]],
        "by_hand": [e["label"] for e in plan["by_hand"]],
        "answers": [{"label": by_key[k].label, "value": a.value, "policy": a.policy, "reasoning": a.reasoning,
                     "source": a.source, "required": by_key[k].required}
                    for k, a in answers.items() if a.source == "claude"],
    }


def issue_link(db_path: Path, application_id: str) -> tuple[str, str]:
    """(link to the form with a new token, expiry). Raises NotWaiting or FormUnavailable."""
    with db.get_conn(db_path) as conn:
        _require_waiting(_application(conn, application_id))
    row = ensure_form(db_path, application_id)
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(hours=TOKEN_HOURS)).isoformat()
    with db.get_conn(db_path) as conn:
        db.set_fill_token(conn, application_id, _hash(token), expires)
    return f"{row['apply_url']}#applai={token}", expires


def form_for_token(db_path: Path, token: str):
    """The form whose link holds this token and has not expired, or None."""
    if not token or len(token) > 100:
        return None
    with db.get_conn(db_path) as conn:
        return db.get_form_by_token(conn, _hash(token))
