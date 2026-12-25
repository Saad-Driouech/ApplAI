"""
LaTeX safety: validation, escaping, and sandboxed compilation.

Two independent layers: validate_tex_file() rejects file-I/O, file-embedding and
code-execution primitives; compile_tex() runs pdflatex or xelatex confined to its
folder (paranoid kpathsea access) with no secrets in its environment. Always
compile through compile_tex().
"""
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

from src.logger import get_logger

log = get_logger(__name__)

# Control words end at a non-letter; keeps \includegraphics distinct from \include
_CMD_END = r"(?![A-Za-z])"

DANGEROUS_PATTERNS = [
    (r"\\write18", "shell escape command execution"),
    (r"\\immediate" + _CMD_END, "immediate write (can execute commands)"),
    (
        r"\\(input|include|InputIfFileExists|IfFileExists|verbatiminput"
        r"|lstinputlisting|includepdf|openin|openout|read|readline"
        r"|newread|newwrite|closein|closeout)" + _CMD_END,
        "file I/O primitive",
    ),
    (r"\\pdf(filedump|filesize|filemoddate|mdfivesum)" + _CMD_END, "file inspection primitive"),
    # These read any file by absolute path into the PDF; openin_any does not restrict them
    (r"\\(pdfobj|pdfximage|XeTeXpdffile|XeTeXpicfile)" + _CMD_END, "file embedding primitive"),
    (r"\\special" + _CMD_END, "driver special (can embed files or run commands)"),
    (r"\\(directlua|luaexec)" + _CMD_END, "Lua code execution"),
    (r"\\catcode" + _CMD_END, "category code manipulation"),
    (r"\\csname" + _CMD_END, "dynamic command construction"),
    (r"\^\^", "TeX character-code escape (can hide commands)"),
    (r"\\url\{[^}]*\|", "pipe in url command"),
]

LATEX_ENGINES = ("pdflatex", "xelatex")  # never LuaLaTeX: it runs Lua code
# '% ApplAI engine: xelatex' is for templates also built in an editor that must not see a '% !TEX program' line
_ENGINE_COMMENT = re.compile(r"^%\s*(?:!\s*TEX\s+(?:TS-)?program\s*=|ApplAI\s+engine\s*:)\s*([A-Za-z]+)",
                             re.IGNORECASE | re.MULTILINE)
_PAGES = re.compile(r"Output written on .*?\((\d+) pages?\b")

_COMPILED_PATTERNS = [(re.compile(p), desc) for p, desc in DANGEROUS_PATTERNS]


class UnsafeLatexError(ValueError):
    """The .tex source contains a forbidden primitive and must not be compiled."""


class LatexCompileError(RuntimeError):
    """pdflatex is unavailable or did not produce a PDF."""


def validate_tex_file(filepath: str) -> dict:
    """
    Check a .tex file for dangerous LaTeX primitives.

    Returns:
        {"safe": bool, "violations": list[str]}
        If safe=False, do NOT compile the file.
    """
    try:
        content = Path(filepath).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {"safe": False, "violations": [f"File not found: {filepath}"]}

    violations = [
        f"{description}: matched '{pattern.pattern}'"
        for pattern, description in _COMPILED_PATTERNS
        if pattern.search(content)
    ]
    return {"safe": len(violations) == 0, "violations": violations}


_LATEX_SPECIALS = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "%": r"\%",
    "_": r"\_",
    "^": r"\textasciicircum{}",
    "~": r"\textasciitilde{}",
}


# Typeset by pdflatex with T1 fontenc and utf8 inputenc: ASCII, Latin-1, Latin Extended-A except the
# letters below, and common typographic punctuation. Anything else (emoji, CJK, symbols) breaks the compile.
_UNSUPPORTED_LATIN = frozenset("ĦħĸĿŀŉŦŧſ")
_PUNCTUATION = frozenset("‘’‚“”„–—…•€‹›†‡‰™")
_HYPHENS = {"‐": "-", "‑": "-", "−": "-"}


def _renderable(c: str) -> bool:
    code = ord(c)
    return (c in "\n\t" or 0x20 <= code < 0x7F
            or (0xA0 <= code <= 0x17F and c not in _UNSUPPORTED_LATIN) or c in _PUNCTUATION)


def renderable_text(text: str, keep: frozenset[str] = frozenset()) -> str:
    """
    *text* without the characters the LaTeX engine and fonts cannot typeset; accented letters stay.
    Other characters become their compatibility form when that renders (full-width letters, ligatures,
    accents outside Latin-1). Characters in *keep* always stay.
    """
    out = []
    for c in unicodedata.normalize("NFC", text):
        if c in keep or _renderable(c):
            out.append(c)
        elif c in _HYPHENS:
            out.append(_HYPHENS[c])
        else:
            out.extend(d for d in unicodedata.normalize("NFKD", c) if _renderable(d))
    return "".join(out)


def escape_latex(text: str) -> str:
    """Make plain text safe to insert into a LaTeX document: unrenderable characters dropped, specials escaped once."""
    return "".join(_LATEX_SPECIALS.get(c, c) for c in renderable_text(text))


def _sandbox_env() -> dict[str, str]:
    """Minimal environment for pdflatex: no secrets, paranoid kpathsea file access."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "openin_any": "p",
        "openout_any": "p",
        "shell_escape": "f",
    }
    for name in ("HOME", "LANG", "LC_ALL"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def template_engine(tex_source: str) -> str:
    """
    Engine named at the top of a template by '% ApplAI engine: xelatex' or '% !TEX program = xelatex';
    pdflatex otherwise.
    """
    match = _ENGINE_COMMENT.search(tex_source[:2000])
    engine = match.group(1).lower() if match else "pdflatex"
    if engine not in LATEX_ENGINES:
        log.warning("Unsupported LaTeX engine '%s' requested; using pdflatex", engine)
        return "pdflatex"
    return engine


def page_count(pdf_path: Path) -> int | None:
    """Pages the engine reported in the log next to *pdf_path*, or None if unknown."""
    try:
        log_text = pdf_path.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _PAGES.findall(log_text)
    return int(matches[-1]) if matches else None


def compile_tex(tex_path: Path, pdflatex_bin: str = "pdflatex", timeout: int = 60) -> Path:
    """
    Validate, then compile *tex_path* to PDF inside its own folder.
    *pdflatex_bin* is the engine binary: pdflatex or xelatex.

    Raises UnsafeLatexError, LatexCompileError, or subprocess.TimeoutExpired.
    """
    check = validate_tex_file(str(tex_path))
    if not check["safe"]:
        raise UnsafeLatexError(f"LaTeX safety violations: {check['violations']}")

    if not shutil.which(pdflatex_bin):
        raise LatexCompileError(
            f"pdflatex not found at '{pdflatex_bin}'. Install texlive-latex-base or equivalent."
        )

    workdir = tex_path.parent
    cmd = [pdflatex_bin, "-no-shell-escape", "-interaction=nonstopmode", tex_path.name]
    env = _sandbox_env()

    # Two passes for cross-references; LaTeX errors on the final pass are fatal
    for pass_num in (1, 2):
        log.debug("pdflatex pass %d: %s", pass_num, tex_path.name)
        proc = subprocess.run(
            cmd, cwd=workdir, env=env, capture_output=True, text=True, timeout=timeout,
        )
    if proc.returncode != 0:
        output_tail = (proc.stdout or proc.stderr or "")[-1500:]
        raise LatexCompileError(f"{Path(pdflatex_bin).name} exited with {proc.returncode}:\n{output_tail}")

    pdf_path = tex_path.with_suffix(".pdf")
    if not pdf_path.exists():
        raise LatexCompileError(f"pdflatex failed — {pdf_path.name} not produced")
    return pdf_path
