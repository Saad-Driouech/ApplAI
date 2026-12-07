"""
Read-only access to the documents of one application folder, <country>/<Company>/<Role>/.

Which applications exist comes from the ApplAI API; this module only opens their files. Prep files in
company-level folders that are not roles (Interviews/, ...) count for every role of that company.
Symlinks inside the root are never followed, and reads are confined to the root.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from difflib import SequenceMatcher
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

_PREP_PATTERN = re.compile(r"prep|interview|_qa\b|negotiation|call_notes", re.IGNORECASE)
_DOC_SUFFIXES = {".md", ".pdf", ".tex", ".docx", ".txt"}
_MAX_DEPTH = 4
_ARCHIVE_DIRS = {"old", "archive", "archived", "backup"}
# One entry per prep document: prefer the format an agent can read
_PREP_FORMAT_RANK = {".md": 0, ".txt": 1, ".tex": 2, ".pdf": 3, ".docx": 4}


def normalize(text: str) -> str:
    """Same normalization as ApplAI's dedup key: lowercase, drop gender suffixes and punctuation."""
    text = text.lower().replace("_", " ")
    text = re.sub(r"\s*[\(\[]\s*(?:m/f/d|f/m/d|m/w/d|w/m/d|f/m/x|all genders?|diverse)\s*[\)\]]\s*", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a: str, b: str) -> float:
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # "SAP" vs "SAP SE": a whole-word prefix/containment is a strong company match
    if re.search(rf"\b{re.escape(a)}\b", b) or re.search(rf"\b{re.escape(b)}\b", a):
        return 0.9
    return round(SequenceMatcher(None, a, b).ratio(), 3)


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


def _is_prep(path: Path) -> bool:
    return path.suffix.lower() in _DOC_SUFFIXES and bool(_PREP_PATTERN.search(path.stem)) and not _is_cv(path)


def _is_role_dir(path: Path) -> bool:
    return any(f.name == "JD.txt" or _is_cv(f) for f in path.iterdir() if f.is_file() and _visible(f))


class ApplicationFiles:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _resolve(self, rel_path: str) -> Path:
        path = (self.root / rel_path).resolve()
        if not path.is_relative_to(self.root):
            raise ToolError(f"Not inside the applications folder: {rel_path}")
        return path

    def has_jd(self, folder_path: str) -> bool:
        return (self._resolve(folder_path) / "JD.txt").is_file()

    def prep_files(self, folder_path: str) -> list[str]:
        """Interview and call prep of a role folder and its company, one path per document."""
        folder = self._resolve(folder_path)
        if not folder.is_dir():
            raise ToolError(f"Folder not found: {folder_path} (moved, renamed or not synced yet)")
        files = list(_files(folder))
        company = folder.parent
        if company.parent.parent == self.root:
            for child in company.iterdir():
                if child == folder or not _visible(child):
                    continue
                if child.is_file():
                    files.append(child)
                elif not _is_role_dir(child):
                    files += _files(child)
        best: dict[tuple[Path, str], Path] = {}
        for f in sorted(files, key=lambda f: _PREP_FORMAT_RANK.get(f.suffix.lower(), 9)):
            if _is_prep(f):
                best.setdefault((f.parent, f.stem), f)
        return sorted(f.relative_to(self.root).as_posix() for f in best.values())

    def read_text(self, rel_path: str, max_chars: int = 20_000) -> str:
        """Read a text file inside the root; anything resolving outside it is refused."""
        path = self._resolve(rel_path)
        if not path.is_file():
            raise ToolError(f"Not a file inside the applications folder: {rel_path}")
        return path.read_text(encoding="utf-8", errors="replace")[:max_chars]
