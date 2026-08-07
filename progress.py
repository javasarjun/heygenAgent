"""
Per-course submission-progress tracking.

Maintains a small JSON file INSIDE each course directory
(`<course_dir>/.heygen_progress.json`) that records, per deck (a .pptx file,
keyed by its path relative to the course dir), whether it's been submitted to
HeyGen — either automatically (a real `run_job` success/failure from
`process_files`) or manually (the user clicked "Mark done" for a deck that was
rendered, or should be skipped, outside this tool).

The file lives INSIDE the course folder (not this project's folder) so it
travels with the course if the course folder is moved, renamed, or shared —
and so each course's progress is self-contained. It's a plain JSON dotfile;
safe to .gitignore like any other course-local cache.

This file ALSO holds that course's own submit/render settings (destination
path, resolution, parallel/workers, dry-run, recursive search) — see
`get_settings`/`set_settings` — so switching courses in the UI restores that
course's settings instead of the app's global defaults.

Schema:
    {
      "course_dir": "<abs path, informational only>",
      "updated_at": "<ISO timestamp of last write>",
      "decks": {
        "section1/lecture1.pptx": {
          "status": "submitted" | "failed",   # absent key == pending
          "source": "auto" | "manual",
          "at": "<ISO timestamp>",
          "message": "<free text, e.g. JobResult.message>"
        },
        ...
      },
      "settings": {
        "dest_subpath": "ccfa/s8",     # path under "arjun", slash-separated
        "publish_folder_url": "https://app.heygen.com/projects?folder=...",
        "resolution": "4k",
        "parallel": true,
        "max_workers": 3,
        "tab_open_delay_seconds": 0.0,
        "submit_dry_run": true,
        "recursive": true,
        "avatar_position": "bottom_right",
        "avatar_scenes": "all",
        "import_editable_slide_content": true
      }
    }

Deck keys are POSIX-style paths relative to the course dir (see `rel_key`), so
the JSON is portable across machines/OSes and doesn't embed absolute paths.

Usage (typical Streamlit flow):
    data = load_progress(course_dir)                       # on "Load course"
    key = rel_key(course_dir, pptx_path)
    get_status(data, key)                                   # -> dict, for display
    data = mark_submitted(course_dir, data, key, source="manual")  # writes + returns
    settings = get_settings(data)                           # -> dict, merged w/ defaults
    data = set_settings(course_dir, data, resolution="1080p")  # writes + returns
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from typing import Dict, List, Tuple, Union

import config

PathLike = Union[str, Path]

PROGRESS_FILENAME = ".heygen_progress.json"

# Fallback settings for a course that hasn't saved its own yet (e.g. brand
# new). Derived from config.py's global defaults so a fresh course behaves
# the same as the app always did, until you change something for it.
DEFAULT_SETTINGS = {
    "dest_subpath": "/".join(config.DEST_FOLDERS[1:]) if len(config.DEST_FOLDERS) > 1 else "ccfa/s8",
    "publish_folder_url": config.PUBLISH_FOLDER_URL,
    "resolution": config.RESOLUTION,
    "parallel": config.PARALLEL_JOBS,
    "max_workers": config.MAX_PARALLEL,
    "tab_open_delay_seconds": config.TAB_OPEN_DELAY_SECONDS,
    "submit_dry_run": config.SUBMIT_DRY_RUN,
    "recursive": True,
    "avatar_position": "bottom_right",
    "avatar_scenes": config.AVATAR_SCENES,
    "import_editable_slide_content": config.IMPORT_EDITABLE_SLIDE_CONTENT,
}

# Guards read-modify-write around the JSON file. Streamlit callbacks run on a
# single thread per session, but this keeps concurrent sessions / the batch
# run's completion write from corrupting the file if they ever overlap.
_lock = threading.Lock()


def _progress_path(course_dir: PathLike) -> Path:
    return Path(course_dir).expanduser() / PROGRESS_FILENAME


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _empty(course_dir: PathLike) -> dict:
    return {"course_dir": str(course_dir), "updated_at": None, "decks": {}}


def load_progress(course_dir: PathLike) -> dict:
    """Read the course's progress JSON. Returns an empty skeleton (does NOT
    write anything) if the file doesn't exist yet or can't be parsed — a
    corrupt file is left on disk untouched; the next save overwrites it."""
    p = _progress_path(course_dir)
    if not p.is_file():
        return _empty(course_dir)
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("decks", {})
        return data
    except Exception:
        return _empty(course_dir)


def save_progress(course_dir: PathLike, data: dict) -> None:
    """Write `data` to the course's progress JSON, atomically (write to a
    temp file then rename, so a crash mid-write can't corrupt the file)."""
    data["course_dir"] = str(course_dir)
    data["updated_at"] = _now()
    p = _progress_path(course_dir)
    with _lock:
        tmp = p.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        tmp.replace(p)


def rel_key(course_dir: PathLike, pptx_path: PathLike) -> str:
    """Stable, portable key for a deck: its path relative to the course dir,
    with POSIX slashes regardless of OS."""
    course_dir = Path(course_dir).expanduser()
    pptx_path = Path(pptx_path)
    try:
        rel = pptx_path.relative_to(course_dir)
    except ValueError:
        rel = Path(pptx_path.name)  # fallback: file isn't under course_dir
    return rel.as_posix()


def get_status(data: dict, key: str) -> dict:
    """Status dict for one deck. Defaults to pending (never recorded)."""
    return data.get("decks", {}).get(
        key, {"status": "pending", "source": None, "at": None, "message": None}
    )


def set_status(course_dir: PathLike, data: dict, key: str, status: str,
               source: str, message: str = "") -> dict:
    """Update one deck's status in `data` (in place) and persist to disk.
    Returns `data` so callers can chain / keep using the same dict."""
    data.setdefault("decks", {})[key] = {
        "status": status, "source": source, "at": _now(), "message": message,
    }
    save_progress(course_dir, data)
    return data


def mark_submitted(course_dir: PathLike, data: dict, key: str,
                    source: str = "manual", message: str = "") -> dict:
    return set_status(course_dir, data, key, "submitted", source, message)


def mark_failed(course_dir: PathLike, data: dict, key: str,
                 source: str = "auto", message: str = "") -> dict:
    return set_status(course_dir, data, key, "failed", source, message)


def unmark(course_dir: PathLike, data: dict, key: str) -> dict:
    """Reset a deck back to pending by removing its entry, and persist."""
    data.setdefault("decks", {}).pop(key, None)
    save_progress(course_dir, data)
    return data


def unmark_many(course_dir: PathLike, data: dict, keys: List[str]) -> dict:
    """Reset multiple decks back to pending and persist once."""
    decks = data.setdefault("decks", {})
    for key in keys:
        decks.pop(key, None)
    save_progress(course_dir, data)
    return data


def summary(data: dict, keys: List[str]) -> Tuple[int, int]:
    """(submitted_count, total_count), restricted to `keys` so decks removed
    from the course folder (or a stale JSON) don't skew the total."""
    decks: Dict[str, dict] = data.get("decks", {})
    submitted = sum(1 for k in keys if decks.get(k, {}).get("status") == "submitted")
    return submitted, len(keys)


def get_settings(data: dict) -> dict:
    """This course's submit/render settings, merged OVER `DEFAULT_SETTINGS` so
    a course that's never saved a given key (new course, or a key added to
    DEFAULT_SETTINGS after this course was created) still gets a sane value."""
    return {**DEFAULT_SETTINGS, **data.get("settings", {})}


def set_settings(course_dir: PathLike, data: dict, **updates) -> dict:
    """Merge `updates` into this course's saved settings and persist. Only
    keys passed in `updates` are touched; everything else is left as-is.
    Returns `data` so callers can keep using the same dict."""
    current = dict(data.get("settings", {}))
    current.update(updates)
    data["settings"] = current
    save_progress(course_dir, data)
    return data
