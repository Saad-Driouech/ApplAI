"""Tests for pipeline orchestration (src/pipeline.py)."""
from types import SimpleNamespace
from unittest import mock

import pytest

import src.database as db
import src.pipeline as pipeline


def test_generation_gives_up_after_max_attempts(tmp_path, monkeypatch):
    for name in ("cv.tex", "cl.tex"):
        (tmp_path / name).write_text("template")
    monkeypatch.setenv("APPLAI_CV_TEMPLATE", str(tmp_path / "cv.tex"))
    monkeypatch.setenv("APPLAI_CL_TEMPLATE", str(tmp_path / "cl.tex"))
    cfg = SimpleNamespace(
        paths=SimpleNamespace(db_path=tmp_path / "t.db", working_dir=tmp_path),
        job_max_age_days=30, generate_batch_size=10, documents_llm_enabled=True,
    )
    db.init_db(cfg.paths.db_path)
    with db.get_conn(cfg.paths.db_path) as conn:
        db.upsert_job(conn, {
            "id": "j1", "external_id": "e1", "source": "test", "title": "ML Engineer",
            "company": "Acme", "country": "DE", "source_url": "https://x",
        })
        db.update_status(conn, "j1", "queued")

    with mock.patch("src.documents.cv_generator.CVGenerator.generate", side_effect=RuntimeError("LLM down")):
        for _ in range(db.MAX_ATTEMPTS):
            assert pipeline.phase_generate(cfg) == 0

    with db.get_conn(cfg.paths.db_path) as conn:
        row = conn.execute("SELECT status, attempts, last_error FROM jobs WHERE id = 'j1'").fetchone()
    assert tuple(row) == ("failed", db.MAX_ATTEMPTS, "RuntimeError: LLM down")
    assert not any((tmp_path / ".pending").iterdir())  # failed attempts leave no pending folders


def test_run_all_scores_even_when_scrape_finds_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "phase_scrape", lambda cfg: calls.append("scrape") or 0)
    for phase in ("score", "generate", "deliver"):
        monkeypatch.setattr(pipeline, f"phase_{phase}", lambda cfg, p=phase: calls.append(p))

    pipeline.run_all(cfg=None)
    assert calls == ["scrape", "score", "generate", "deliver"]


def test_llm_phases_refuse_to_run_without_keys(tmp_path):
    cfg = SimpleNamespace(paths=SimpleNamespace(db_path=tmp_path / "t.db", working_dir=tmp_path),
                          scoring_llm_enabled=False, documents_llm_enabled=False,
                          tier1_provider="gemini", document_provider="anthropic")
    with pytest.raises(pipeline.LLMDisabled, match="gemini"):
        pipeline.phase_score(cfg)
    with pytest.raises(pipeline.LLMDisabled, match="anthropic"):
        pipeline.phase_generate(cfg)


def test_run_all_skips_disabled_llm_phases(monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "phase_scrape", lambda cfg: calls.append("scrape"))
    monkeypatch.setattr(pipeline, "phase_deliver", lambda cfg: calls.append("deliver"))

    def disabled(cfg):
        raise pipeline.LLMDisabled("no key")

    monkeypatch.setattr(pipeline, "phase_score", disabled)
    monkeypatch.setattr(pipeline, "phase_generate", disabled)
    pipeline.run_all(cfg=None)
    assert calls == ["scrape", "deliver"]


def _deliver_cfg(tmp_path):
    cfg = SimpleNamespace(
        paths=SimpleNamespace(db_path=tmp_path / "t.db", working_dir=tmp_path),
        discord=SimpleNamespace(bot_token="x", channel_id="1"),
        dashboard_url="https://dash",
    )
    db.init_db(cfg.paths.db_path)
    cv, cl = tmp_path / "cv.pdf", tmp_path / "cl.pdf"
    cv.write_text("cv")
    cl.write_text("cl")
    with db.get_conn(cfg.paths.db_path) as conn:
        db.upsert_job(conn, {
            "id": "j1", "external_id": "e1", "source": "test", "title": "ML Engineer",
            "company": "Acme", "country": "DE", "source_url": "https://x",
        })
        db.update_status(conn, "j1", "ready")
        db.create_application(conn, {"id": "a1", "job_id": "j1", "cv_path": str(cv), "cover_letter_path": str(cl)})
    return cfg


def _job(cfg):
    with db.get_conn(cfg.paths.db_path) as conn:
        return conn.execute(
            "SELECT j.status, j.attempts, a.discord_msg_id FROM jobs j JOIN applications a ON a.job_id = j.id"
        ).fetchone()


class TestDeliver:
    @pytest.fixture
    def discord(self):
        with mock.patch("src.delivery.discord_bot.DiscordDelivery") as discord:
            discord.return_value.send_text.return_value = "m1"
            yield discord.return_value

    def test_announced_once(self, tmp_path, discord):
        cfg = _deliver_cfg(tmp_path)
        assert pipeline.phase_deliver(cfg) == 1
        assert pipeline.phase_deliver(cfg) == 0
        discord.send_text.assert_called_once()
        discord.close.assert_called_once()
        assert tuple(_job(cfg)) == ("delivered", 0, "m1")

    def test_discord_failure_keeps_them_ready(self, tmp_path, discord):
        cfg = _deliver_cfg(tmp_path)
        discord.send_text.side_effect = RuntimeError("Discord down")
        for _ in range(db.MAX_ATTEMPTS + 1):
            with pytest.raises(RuntimeError):
                pipeline.phase_deliver(cfg)
        assert tuple(_job(cfg)) == ("ready", 0, None)

    def test_one_message_for_all(self, tmp_path, discord):
        cfg = _deliver_cfg(tmp_path)
        with db.get_conn(cfg.paths.db_path) as conn:
            db.upsert_job(conn, {
                "id": "j2", "external_id": "e2", "source": "test", "title": "Data Scientist",
                "company": "Other", "country": "DE", "source_url": "https://y",
            })
            db.update_status(conn, "j2", "ready")
            db.create_application(conn, {"id": "a2", "job_id": "j2", "cv_path": str(tmp_path / "cv.pdf"),
                                         "cover_letter_path": str(tmp_path / "cl.pdf")})
        assert pipeline.phase_deliver(cfg) == 2
        [call] = discord.send_text.call_args_list
        assert all(text in call.args[0] for text in ("2 new applications", "Acme", "Other", "https://dash"))
        with db.get_conn(cfg.paths.db_path) as conn:
            statuses = dict(conn.execute("SELECT id, status FROM jobs").fetchall())
        assert statuses == {"j1": "delivered", "j2": "delivered"}

    def test_missing_documents_counted_not_announced(self, tmp_path, discord):
        cfg = _deliver_cfg(tmp_path)
        (tmp_path / "cv.pdf").unlink()
        assert pipeline.phase_deliver(cfg) == 0
        discord.send_text.assert_not_called()
        assert tuple(_job(cfg))[:2] == ("ready", 1)


def test_concurrent_phase_run_is_rejected(tmp_path):
    from src.utils.locks import PhaseBusy, phase_lock

    cfg = SimpleNamespace(paths=SimpleNamespace(db_path=tmp_path / "t.db", working_dir=tmp_path))
    with phase_lock(tmp_path, "deliver"):
        with pytest.raises(PhaseBusy):
            pipeline.phase_deliver(cfg)
    with phase_lock(tmp_path, "deliver"):
        pass  # released after the first holder exits
