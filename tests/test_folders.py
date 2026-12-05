"""Tests for src/applications/folders.py"""
import os

import pytest

from src.applications.folders import ApplicationFolders, similarity


def _file(root, rel, text="x", mtime=None):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def root(tmp_path):
    _file(tmp_path, "germany/Helsing/AI_Engineer/JD.txt",
          "Company: Helsing GmbH\nRole: AI Engineer (m/f/d)\nLocation: Munich\nABOUT\nTeam: ignored\n")
    _file(tmp_path, "germany/Helsing/AI_Engineer/Saad_Driouech_Helsing_CV.pdf", mtime=1_760_000_000)
    _file(tmp_path, "germany/Helsing/Interviews/Call_Prep.md")
    _file(tmp_path, "germany/Acme/Saad_Driouech_Acme_CV.pdf", mtime=1_750_000_000)
    _file(tmp_path, "germany/Acme/old/Saad_Driouech_Acme_CV.pdf")
    _file(tmp_path, "uae/ZDF/Saad_Driouech_ZDF_Resume.docx")
    _file(tmp_path, "remote/Lio/Saad_Driouech_Lio_CV.tex")
    _file(tmp_path, ".pending/abc/cv.pdf")
    _file(tmp_path, "resumes/master_CV.pdf")
    return tmp_path


def test_scan_layouts_countries_and_dates(root):
    records = {r.path: r for r in ApplicationFolders(root).scan()}
    assert set(records) == {"germany/Helsing/AI_Engineer", "germany/Acme", "uae/ZDF", "remote/Lio"}
    helsing = records["germany/Helsing/AI_Engineer"]
    assert (helsing.country, helsing.company, helsing.role) == ("DE", "Helsing", "AI Engineer")
    assert helsing.jd_header == {"company": "Helsing GmbH", "role": "AI Engineer (m/f/d)", "location": "Munich"}
    assert helsing.cv_pdf_modified.timestamp() == 1_760_000_000
    acme = records["germany/Acme"]
    assert acme.role is None and acme.cv_pdf_modified.timestamp() == 1_750_000_000
    assert records["remote/Lio"].country == "REMOTE" and records["remote/Lio"].cv_pdf_modified is None
    assert records["uae/ZDF"].has_cv


@pytest.mark.parametrize("rel, expected", [
    ("germany/Helsing/AI_Engineer", "germany/Helsing/AI_Engineer"),
    ("germany/Helsing/./New_Role/", "germany/Helsing/New_Role"),
    ("germany/Helsing/AI_Research_Engineer-ML_Engineering ", "germany/Helsing/AI_Research_Engineer-ML_Engineering "),
])
def test_relative_accepts_paths_inside_the_root(root, rel, expected):
    assert ApplicationFolders(root).relative(rel) == expected


@pytest.mark.parametrize("rel", ["/etc/passwd", "../x/y", "germany", "germany/../../etc", ""])
def test_relative_refuses_unsafe_or_shallow_paths(root, rel):
    with pytest.raises(ValueError):
        ApplicationFolders(root).relative(rel)


def test_similarity():
    assert similarity("SAP", "SAP SE") == 0.9
    assert similarity("AI Engineer (m/w/d)", "AI_Engineer") == 1.0
    assert similarity("", "x") == 0.0
