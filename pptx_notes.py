"""Speaker-notes validation for PowerPoint decks.

The app only needs to know whether every slide has useful narration notes
before sending the deck to HeyGen. Reading the .pptx package directly keeps
this dependency-free and avoids pulling in PowerPoint automation.
"""
from __future__ import annotations

from dataclasses import dataclass
import posixpath
import re
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET


_REL_NS = {"r": "http://schemas.openxmlformats.org/package/2006/relationships"}
_A_NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
_SLIDE_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_PLACEHOLDER_RE = re.compile(
    r"^\s*(?:slide|slides?)\s*(?:#|number|no\.?)?\s*\d+\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SlideNotesIssue:
    slide_number: int
    message: str


@dataclass(frozen=True)
class DeckNotesValidation:
    pptx: str
    ok: bool
    slide_count: int
    issues: tuple[SlideNotesIssue, ...]
    error: str | None = None

    @property
    def issue_count(self) -> int:
        return len(self.issues)

    def short_message(self, max_items: int = 3) -> str:
        if self.error:
            return self.error
        if self.ok:
            return f"{self.slide_count} slide(s) have speaker notes"
        shown = ", ".join(
            f"slide {issue.slide_number}: {issue.message}"
            for issue in self.issues[:max_items]
        )
        remaining = len(self.issues) - max_items
        if remaining > 0:
            shown += f", +{remaining} more"
        return shown


def validate_deck_notes(pptx_path: str | Path) -> DeckNotesValidation:
    path = Path(pptx_path)
    try:
        with zipfile.ZipFile(path) as zf:
            slide_names = _slide_names(zf.namelist())
            issues: list[SlideNotesIssue] = []
            for idx, slide_name in enumerate(slide_names, start=1):
                notes_name = _notes_slide_name(zf, slide_name)
                if not notes_name:
                    issues.append(SlideNotesIssue(idx, "missing notes"))
                    continue
                if notes_name not in zf.namelist():
                    issues.append(SlideNotesIssue(idx, "notes part missing"))
                    continue
                notes_text = _notes_text(zf.read(notes_name))
                issue = _notes_issue(notes_text)
                if issue:
                    issues.append(SlideNotesIssue(idx, issue))
            return DeckNotesValidation(
                pptx=str(path),
                ok=not issues,
                slide_count=len(slide_names),
                issues=tuple(issues),
            )
    except Exception as e:
        return DeckNotesValidation(
            pptx=str(path),
            ok=False,
            slide_count=0,
            issues=(),
            error=f"could not validate speaker notes: {e}",
        )


def _slide_names(names: Iterable[str]) -> list[str]:
    return sorted(
        (name for name in names if _SLIDE_RE.match(name)),
        key=lambda name: int(_SLIDE_RE.match(name).group(1)),  # type: ignore[union-attr]
    )


def _notes_slide_name(zf: zipfile.ZipFile, slide_name: str) -> str | None:
    rels_name = posixpath.join(
        posixpath.dirname(slide_name),
        "_rels",
        posixpath.basename(slide_name) + ".rels",
    )
    if rels_name not in zf.namelist():
        return None
    rels = ET.fromstring(zf.read(rels_name))
    for rel in rels.findall("r:Relationship", _REL_NS):
        if "notesSlide" not in rel.attrib.get("Type", ""):
            continue
        target = rel.attrib.get("Target", "")
        if not target:
            return None
        if target.startswith("/"):
            return posixpath.normpath(target.lstrip("/"))
        return posixpath.normpath(posixpath.join(posixpath.dirname(slide_name), target))
    return None


def _notes_text(notes_xml: bytes) -> str:
    root = ET.fromstring(notes_xml)
    pieces = [node.text or "" for node in root.findall(".//a:t", _A_NS)]
    return " ".join(piece.strip() for piece in pieces if piece and piece.strip())


def _notes_issue(text: str) -> str | None:
    normalized = re.sub(r"\s+", " ", text).strip()
    if not normalized:
        return "empty notes"
    if _PLACEHOLDER_RE.fullmatch(normalized):
        return "placeholder only"
    return None


def notes_issue(text: str) -> str | None:
    """Public wrapper for validating imported script text outside the .pptx.

    HeyGen can sometimes import a scene script as empty text or as a simple
    placeholder like "Slide 1" even when the source deck has speaker notes.
    The automation uses this to validate what HeyGen actually imported.
    """
    return _notes_issue(text)
