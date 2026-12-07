"""Tests for read-only access to the documents of an application folder."""
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from applai_mcp.applications_fs import ApplicationFiles, normalize, similarity
from conftest import write

LIO = "germany/Lio/Forward_Deployed_Engineer"
SAP = "germany/SAP/Forward_Deployed_AI_Engineer"


class TestPrepFiles:
    def test_listed_once_preferring_markdown(self, apps_dir):
        assert ApplicationFiles(apps_dir).prep_files(LIO) == [f"{LIO}/Lio_Call_Prep.md"]

    def test_company_level_prep_counts_but_not_other_roles_or_archives(self, apps_dir):
        write(apps_dir, "germany/SAP/Interviews/2/Interview_Day_Checklist.md")
        write(apps_dir, "germany/SAP/Other_Role/JD.txt")
        write(apps_dir, "germany/SAP/Other_Role/Other_Interview_Prep.md")
        write(apps_dir, "germany/SAP/old/Old_Interview_Prep.md")
        assert ApplicationFiles(apps_dir).prep_files(SAP) == ["germany/SAP/Interviews/2/Interview_Day_Checklist.md"]

    def test_office_temp_files_and_symlinks_ignored(self, apps_dir, tmp_path):
        write(apps_dir, f"{SAP}/~$o_Call_Prep.docx")
        write(tmp_path / "outside", "Secret_Interview_Prep.md")
        (apps_dir / SAP / "link").symlink_to(tmp_path / "outside")
        (apps_dir / "germany/SAP/linked").symlink_to(tmp_path / "outside")
        assert ApplicationFiles(apps_dir).prep_files(SAP) == []

    @pytest.mark.parametrize("rel, message", [("germany/Gone/Role", "not synced yet"), ("../outside", "Not inside")])
    def test_missing_or_outside_folder(self, apps_dir, rel, message):
        with pytest.raises(ToolError, match=message):
            ApplicationFiles(apps_dir).prep_files(rel)


class TestReadText:
    def test_reads_inside_root(self, apps_dir):
        assert ApplicationFiles(apps_dir).read_text(f"{LIO}/Lio_Call_Prep.md") == "# Prep"

    @pytest.mark.parametrize("rel", ["../outside.txt", "/etc/passwd", "germany/../../outside.txt", "germany"])
    def test_refuses_paths_outside_root_or_not_files(self, apps_dir, tmp_path, rel):
        write(tmp_path, "outside.txt", "secret")
        with pytest.raises(ToolError):
            ApplicationFiles(apps_dir).read_text(rel)

    def test_refuses_symlink_escaping_root(self, apps_dir, tmp_path):
        write(tmp_path, "outside.txt", "secret")
        (apps_dir / "escape.txt").symlink_to(tmp_path / "outside.txt")
        with pytest.raises(ToolError):
            ApplicationFiles(apps_dir).read_text("escape.txt")


@pytest.mark.parametrize("a,b,expected", [
    ("AI Engineer (m/w/d)", "ai_engineer", 1.0),
    ("SAP", "SAP SE", 0.9),
    ("", "SAP", 0.0),
])
def test_similarity(a, b, expected):
    assert similarity(a, b) == expected


def test_normalize_matches_applai_dedup_rules():
    assert normalize("  Senior AI-Engineer [all genders] ") == "senior ai engineer"
