"""
Small persistent APP-level settings — not per-course data (that's progress.py,
which lives inside each course folder). This module remembers which course
directories you've used, so `app.py` can:
  - pre-fill the "Course directory" field with your last course, and
  - auto-load that course on startup,
instead of starting fresh (empty path, click "Load course") every time the
Streamlit process restarts and wipes `st.session_state`.

Stored NEXT TO this file (`.heygen_app_state.json`, project-local, gitignored)
— this is about the app remembering YOU across restarts, not about a course.

Schema:
    {
      "last_course_dir": "<abs path or null>",
      "recent_course_dirs": ["<abs path>", ...],   # most-recent-first, capped
      "course_names": {"<abs path>": "<user-given label>", ...}  # optional
    }

`course_names` is purely a display label set by "+ Create a new course" (or
left unset for courses you just pointed the "Load course" flow at directly) —
it does NOT identify the course; the directory path is still the only key.
Per-course SUBMIT SETTINGS (destination, resolution, etc.) are NOT stored
here — those live in that course's own `.heygen_progress.json` (see
`progress.get_settings`/`set_settings`), so they travel with the course.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import List, Optional

_STATE_PATH = Path(__file__).resolve().parent / ".heygen_app_state.json"
_MAX_RECENT = 8

_lock = threading.Lock()


def _empty() -> dict:
    return {"last_course_dir": None, "recent_course_dirs": [], "course_names": {}}


def load() -> dict:
    """Read the app state file. Returns an empty skeleton (does NOT write
    anything) if it doesn't exist yet or can't be parsed — a corrupt file is
    left on disk untouched; the next save overwrites it."""
    if not _STATE_PATH.is_file():
        return _empty()
    try:
        with _STATE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("last_course_dir", None)
        data.setdefault("recent_course_dirs", [])
        data.setdefault("course_names", {})
        return data
    except Exception:
        return _empty()


def _save(data: dict) -> None:
    with _lock:
        tmp = _STATE_PATH.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        tmp.replace(_STATE_PATH)  # atomic on POSIX


def remember_course(course_dir: str, name: Optional[str] = None) -> dict:
    """Record `course_dir` as the last-used course and move it to the front
    of the recent list (deduped, capped at _MAX_RECENT). Persists to disk.
    Call this every time a course is (successfully) loaded, manual or auto.
    `name`, if given, is saved as that course's display label (e.g. from the
    "+ Create a new course" form); pass None to leave any existing label
    untouched."""
    data = load()
    course_dir = str(course_dir)
    data["last_course_dir"] = course_dir
    recent: List[str] = [c for c in data.get("recent_course_dirs", []) if c != course_dir]
    recent.insert(0, course_dir)
    data["recent_course_dirs"] = recent[:_MAX_RECENT]
    if name:
        data.setdefault("course_names", {})[course_dir] = name
    _save(data)
    return data


def forget_course(course_dir: str) -> dict:
    """Remove `course_dir` from the recent list (e.g. it no longer exists on
    disk). If it was the last-used course, fall back to the next-most-recent.
    Leaves its display name (if any) alone — restored if it's ever loaded
    again, e.g. after the folder reappears."""
    data = load()
    course_dir = str(course_dir)
    data["recent_course_dirs"] = [c for c in data.get("recent_course_dirs", []) if c != course_dir]
    if data.get("last_course_dir") == course_dir:
        data["last_course_dir"] = data["recent_course_dirs"][0] if data["recent_course_dirs"] else None
    _save(data)
    return data


def display_name(data: dict, course_dir: str) -> str:
    """Human-friendly label for a course: its saved name if set, else the
    directory path as-is."""
    return data.get("course_names", {}).get(str(course_dir), str(course_dir))
