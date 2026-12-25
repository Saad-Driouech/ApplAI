"""
German level a posting requires. The candidate speaks B1: a job that requires fluent, very good or C1+ German
needs the higher GERMAN_SCORE_THRESHOLD to be queued and is flagged on the dashboard.
German that is only "a plus" does not count.
"""
from __future__ import annotations

import re
from typing import Optional

_GERMAN = r"(?:german(?!y)|deutsch(?!land))[a-zäöüß]*"
_LEVEL = (
    r"(?P<level>c[12](?![0-9])|fluent(?:ly)?|fluency|native|excellent|very\s+good|flie(?:ß|ss)end[a-z]*"
    r"|verhandlungssicher[a-z]*|sehr\s+gute?[mnrs]?|muttersprach[a-zäöüß]*)"
)
# Words that may stand between the level and "German" in "fluent in English and German", "Deutsch auf C1-Niveau"
_BEFORE_GAP = r"(?:in|of|the|both|command|knowledge|spoken|written|and|und|level|niveau|english|englisch[a-z]*|skills)"
_AFTER_GAP = (
    r"(?:language|languages|skills|kenntnisse|sprachkenntnisse|proficiency|at|on|a|an|the|level|niveau|auf|in"
    r"|wort|und|schrift|written|spoken|and|english|englisch[a-z]*|is|are|required|mandatory|minimum|min"
    r"|mindestens|zwingend|erforderlich|speaker|speaking)"
)
# Level first ("fluent German") or German first ("Deutsch (C1)"). Commas are left out of the gaps:
# in "English C1, German B2" the C1 belongs to English
_REQUIREMENTS = (
    re.compile(rf"(?<![a-zäöüß]){_LEVEL}(?:[\s-]+{_BEFORE_GAP}){{0,4}}[\s-]+{_GERMAN}", re.IGNORECASE),
    re.compile(rf"(?<![a-zäöüß]){_GERMAN}(?:[\s:()/-]+{_AFTER_GAP}){{0,4}}[\s:()/-]+{_LEVEL}", re.IGNORECASE),
)
# Near the requirement, these make German optional or one of two choices
_OPTIONAL = re.compile(
    r"(?<![a-zäöüß])(?:plus|bonus|advantage\w*|nice[\s-]to[\s-]have|preferred|preferably|ideally|idealerweise"
    r"|desirable|beneficial|asset|optional|helpful|von\s+vorteil|vorteilhaft|wünschenswert|gerne\s+gesehen"
    r"|not\s+(?:required|mandatory|necessary|a\s+must)|nicht\s+(?:zwingend|erforderlich|notwendig|vorausgesetzt)"
    r"|keine\s+voraussetzung|or\s+english[a-z]*|english\s+or|oder\s+englisch[a-zäöüß]*|englisch[a-zäöüß]*\s+oder)"
    r"(?![a-zäöüß])",
    re.IGNORECASE,
)
# A lower level right after German: in "Fluent English and German at B2 level" the fluency belongs to English
_LOWER_LEVEL_AFTER = re.compile(
    r"[\s:(),-]*(?:(?:at|auf|on|a|an|the|of|level|niveau|mindestens|minimum|min\.?)\s+){0,3}[ab][12](?![0-9])",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?;•\n]")
_WINDOW = 60

_LABELS = (("c2", "C2"), ("native", "native"), ("mutter", "native"), ("c1", "C1"),
           ("verhandlungssicher", "business fluent"), ("flie", "fluent"), ("fluen", "fluent"),
           ("excellent", "very good"), ("very", "very good"), ("sehr", "very good"))
_RANK = ("very good", "fluent", "business fluent", "C1", "native", "C2")


def _is_optional(text: str, start: int, end: int) -> bool:
    """True if a plus/nice-to-have marker sits next to text[start:end], within its sentence."""
    before = _SENTENCE_END.split(text[max(0, start - _WINDOW):start])[-1]
    after = _SENTENCE_END.split(text[end:end + _WINDOW])[0]
    return bool(_OPTIONAL.search(before) or _OPTIONAL.search(after))


def _label(level: str) -> str:
    level = level.lower()
    return next(label for prefix, label in _LABELS if level.startswith(prefix))


def german_requirement(text: Optional[str]) -> Optional[str]:
    """The highest German level *text* requires ('C2', 'native', 'C1', 'business fluent', 'fluent', 'very good'), or None."""
    text = text or ""
    level_first, german_first = _REQUIREMENTS
    matches = [*((m, True) for m in level_first.finditer(text)), *((m, False) for m in german_first.finditer(text))]
    levels = {
        _label(m.group("level"))
        for m, is_level_first in matches
        if not _is_optional(text, m.start(), m.end())
        and not (is_level_first and _LOWER_LEVEL_AFTER.match(text, m.end()))
    }
    return max(levels, key=_RANK.index) if levels else None
