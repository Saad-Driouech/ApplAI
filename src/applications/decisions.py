"""
Decisions on generated applications, and what they do to the documents in .pending/<app_id>/.

  approved — sent: the documents move to <country>/<Company>/<Role>/
  rejected — not for me: the documents are deleted; teaches the learned preferences
  gone     — the posting closed: the documents are deleted; teaches nothing
"""
from __future__ import annotations

import os
from typing import Optional

import src.database as db
from src.logger import audit, get_logger
from src.utils.file_manager import cleanup_pending, pending_dir, promote_to_final

log = get_logger(__name__)


class DecisionConflict(RuntimeError):
    """The application was already sent or decided."""


def apply_decision(cfg, app_id: str, decision: str) -> bool:
    """
    Record the decision and move or delete the pending documents. Returns False if one was already
    recorded. On failure the decision is released, so it can be retried, and the error re-raised.
    """
    with db.get_conn(cfg.paths.db_path) as conn:
        app = db.get_application(conn, app_id)
        if app is None:
            raise LookupError(f"Application {app_id} not found")
        # The conditional UPDATE lets only one caller win
        if not db.record_user_decision(conn, app_id=app_id, decision=decision):
            return False

    pending = pending_dir(cfg.paths.working_dir, app_id)
    try:
        if decision == "approved":
            _file_documents(cfg, app, pending)
        else:
            cleanup_pending(pending)
            with db.get_conn(cfg.paths.db_path) as conn:
                if decision == "gone":
                    db.expire_job(conn, app["job_id"])
                else:
                    db.update_status(conn, app["job_id"], "rejected")
    except Exception:
        log.error("Applying decision failed for app %s; releasing claim", app_id, exc_info=True)
        with db.get_conn(cfg.paths.db_path) as conn:
            db.release_user_decision(conn, app_id)
        raise
    audit("decision_recorded", app_id=app_id, decision=decision)
    log.info("Decision recorded: app=%s decision=%s", app_id, decision)
    return True


def _file_documents(cfg, app, pending) -> None:
    if app["folder_path"]:
        # Sent with hand-prepared documents: those are the record, and the pending ones expire
        paths = {"cv_path": None, "cover_letter_path": None, "folder_path": app["folder_path"]}
    else:
        paths = promote_to_final(
            pending=pending,
            working_dir=cfg.paths.working_dir,
            country=app["country"] or "",
            company=app["company"] or "",
            title=app["title"] or "",
            candidate_name=os.environ.get("CANDIDATE_NAME", "Candidate"),
        )
    with db.get_conn(cfg.paths.db_path) as conn:
        conn.execute(
            "UPDATE applications SET cv_path = ?, cover_letter_path = ?, folder_path = ? WHERE id = ?",
            (paths["cv_path"], paths["cover_letter_path"], paths["folder_path"], app["application_id"]),
        )
        db.update_status(conn, app["job_id"], "approved")


def file_sent(cfg, app_id: str) -> Optional[str]:
    """File the pending documents of an application that was sent. Returns why that failed, or None."""
    with db.get_conn(cfg.paths.db_path) as conn:
        app = db.get_application(conn, app_id)
    if app["app_status"] is None or app["user_decision"] or not pending_dir(cfg.paths.working_dir, app_id).is_dir():
        return None
    try:
        apply_decision(cfg, app_id, "approved")
    except Exception as exc:
        return f"The status is saved, but filing the documents failed ({type(exc).__name__}); send it again to retry"
    return None


def dismiss(cfg, app_id: str, decision: str) -> None:
    """Close an application that was not sent, as 'rejected' or 'gone'. Raises LookupError or DecisionConflict."""
    with db.get_conn(cfg.paths.db_path) as conn:
        app = db.get_application(conn, app_id)
    if app is not None and app["app_status"]:
        raise DecisionConflict(f"Application {app_id} was already sent (status '{app['app_status']}')")
    if not apply_decision(cfg, app_id, decision):
        raise DecisionConflict(f"Application {app_id} was already decided")
