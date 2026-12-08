"""Tests for src/utils/file_manager.py: role folders and the pending-folder cleanup."""
from datetime import date

import pytest

from src.utils.file_manager import cleanup_pending, final_dir, pending_dir, role_folder_name


class TestFinalDir:
    @pytest.mark.parametrize("title, expected", [
        ("AI Engineer (m/f/d) - Berlin", "AI_Engineer_Berlin"),
        ("ML Engineer [all genders]", "ML_Engineer"),
        ("../../etc", "etc"),
        ("", "Unknown_Role"),
    ])
    def test_role_folder_name(self, title, expected):
        assert role_folder_name(title) == expected

    def test_never_reuses_a_folder_with_files(self, tmp_path):
        names = []
        for _ in range(3):
            dest = final_dir(tmp_path, "DE", "Acme", "AI Engineer")
            dest.mkdir(parents=True)
            (dest / "JD.txt").write_text("x")
            names.append(dest.name)
        dated = f"AI_Engineer_{date.today():%Y-%m}"
        assert names == ["AI_Engineer", dated, f"{dated}_2"]


class TestCleanupPendingGuard:
    def test_refuses_non_pending_folder(self, tmp_path):
        company_dir = tmp_path / "germany" / "Acme_GmbH"
        company_dir.mkdir(parents=True)
        with pytest.raises(ValueError):
            cleanup_pending(company_dir)
        assert company_dir.exists()

    def test_deletes_pending_folder(self, tmp_path):
        pending = pending_dir(tmp_path, "abc")
        pending.mkdir(parents=True)
        cleanup_pending(pending)
        assert not pending.exists()


class TestStalePendingCleanup:
    def test_keeps_bundles_awaiting_decision(self, tmp_path):
        import os
        from src.utils.file_manager import cleanup_stale_pending

        awaiting, orphan = pending_dir(tmp_path, "awaiting"), pending_dir(tmp_path, "orphan")
        for folder in (awaiting, orphan):
            folder.mkdir(parents=True)
            os.utime(folder, (0, 0))  # far older than 72h

        assert cleanup_stale_pending(tmp_path, keep={"awaiting"}) == 1
        assert awaiting.exists() and not orphan.exists()
