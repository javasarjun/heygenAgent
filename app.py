"""
Streamlit UI for the HeyGen ppt-to-video agent.

Run:
    streamlit run app.py

Sidebar: pick/create a course and its submit/render settings (destination
path, resolution, parallelism, dry-run) — all saved per-course and restored
automatically. Main area: this course's stats (total/submitted/remaining/
failed), the deck picker, and the run/results log.
"""
from __future__ import annotations

import os
import re as _re
import time
import csv
import importlib
import io
import json
from pathlib import Path

import streamlit as st

import app_state
import config
import heygen_automation as agent
import pptx_notes
import progress
from logging_setup import log_path

_RES_OPTIONS = ["4k", "1080p", "720p"]
_AVATAR_POSITION_OPTIONS = {
    "Bottom right": {"key": "bottom_right", "x": 1815, "y": 975},
    # HeyGen's rendered video crops tighter than the editor preview at the top.
    # Keep the 210px avatar about 60px below the canvas edge so heads do not clip.
    "Top right": {"key": "top_right", "x": 1815, "y": 165},
}
_AVATAR_POSITION_LABELS = list(_AVATAR_POSITION_OPTIONS.keys())
_AVATAR_SCENE_OPTIONS = {
    "First slide only": "first",
    "All slides": "all",
}
_AVATAR_SCENE_LABELS = list(_AVATAR_SCENE_OPTIONS.keys())


def _avatar_position_label(key: str) -> str:
    for label, spec in _AVATAR_POSITION_OPTIONS.items():
        if spec["key"] == key:
            return label
    return "Bottom right"


def _avatar_scene_label(key: str) -> str:
    for label, value in _AVATAR_SCENE_OPTIONS.items():
        if value == key:
            return label
    return "All slides"


def _apply_avatar_position(key: str):
    label = _avatar_position_label(key)
    spec = _AVATAR_POSITION_OPTIONS[label]
    config.AVATAR_X = spec["x"]
    config.AVATAR_Y = spec["y"]


def _reload_agent_for_run():
    """Pick up automation edits in long-running Streamlit sessions.

    Streamlit reruns app.py on interaction, but imported modules can remain in
    sys.modules. Reloading here prevents an old heygen_automation.run_job from
    driving stale avatar/cleanup behavior after we patch the automation.
    """
    global agent
    agent = importlib.reload(agent)
    return agent

st.set_page_config(page_title="HeyGen PPT → Video Agent", page_icon="🎬", layout="wide")

st.title("🎬 HeyGen PPT → Video Agent")
st.caption(
    "Submits presentations to HeyGen's ppt-to-video form using your existing "
    "logged-in Chrome session (remote debugging)."
)
st.info(
    "Before running: launch Chrome with remote debugging and log into HeyGen:\n\n"
    "```\n"
    "/Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\\n"
    "    --remote-debugging-port=9222 --user-data-dir=\"$HOME/chrome-debug\"\n"
    "```",
    icon="🧭",
)


def _natkey(s: str):
    """Natural sort: 'section2' < 'section10', handles s12/section08 alike."""
    return [int(t) if t.isdigit() else t.lower()
            for t in _re.split(r"(\d+)", str(s))]


def _keep_open(section: str):
    """Callback: remember the section being interacted with so it stays open
    across the rerun that Streamlit triggers on every checkbox change."""
    st.session_state["active_section"] = section


def _do_load(path: Path, recursive_flag: bool):
    """Scan `path` for decks and load (or create) its progress/settings JSON.
    Shared by the "Load course" button, the startup auto-load, and
    "+ Create a new course"."""
    globber = path.rglob if recursive_flag else path.glob
    found = sorted(str(f) for f in globber("*.pptx"))
    st.session_state.course_loaded = True
    st.session_state.loaded_dir = str(path)
    st.session_state.pptx_files = found
    st.session_state.progress = progress.load_progress(path)
    st.session_state.notes_validation = {}
    app_state.remember_course(str(path))  # persists across app restarts


def _settings_seed_key(course_dir: Path, settings: dict) -> str:
    payload = json.dumps(settings, sort_keys=True, default=str)
    return f"{course_dir}|{payload}"


def _deck_cache_key(pptx_path: Path) -> tuple[str, int, int]:
    stat = pptx_path.stat()
    return (str(pptx_path), stat.st_mtime_ns, stat.st_size)


def _validate_deck_notes(pptx_path: Path) -> pptx_notes.DeckNotesValidation:
    cache = st.session_state.setdefault("notes_validation", {})
    cache_key = _deck_cache_key(pptx_path)
    cached = cache.get(str(pptx_path))
    if cached and cached.get("key") == cache_key:
        return cached["result"]
    result = pptx_notes.validate_deck_notes(pptx_path)
    cache[str(pptx_path)] = {"key": cache_key, "result": result}
    return result


def _notes_report_rows(
    course_dir: Path,
    results: dict[str, pptx_notes.DeckNotesValidation],
) -> list[dict[str, str | int]]:
    rows: list[dict[str, str | int]] = []
    for path, result in sorted(results.items(), key=lambda item: _natkey(item[0])):
        pptx_path = Path(path)
        try:
            rel = str(pptx_path.relative_to(course_dir))
        except ValueError:
            rel = pptx_path.name
        if result.ok:
            rows.append({
                "status": "OK",
                "pptx": rel,
                "slide": "",
                "issue": "",
                "slide_count": result.slide_count,
            })
        elif result.error:
            rows.append({
                "status": "FIX",
                "pptx": rel,
                "slide": "",
                "issue": result.error,
                "slide_count": result.slide_count,
            })
        else:
            for issue in result.issues:
                rows.append({
                    "status": "FIX",
                    "pptx": rel,
                    "slide": issue.slide_number,
                    "issue": issue.message,
                    "slide_count": result.slide_count,
                })
    return rows


def _notes_report_csv(rows: list[dict[str, str | int]]) -> str:
    out = io.StringIO()
    fieldnames = ["status", "pptx", "slide", "issue", "slide_count"]
    writer = csv.DictWriter(out, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def _sync_notes_failures(
    course_dir: Path,
    data: dict,
    results: dict[str, pptx_notes.DeckNotesValidation],
) -> dict:
    """Persist notes-validation failures into the normal deck status map.

    This makes missing/placeholder speaker notes show up as failed decks, while
    automatically clearing that validation failure after the user fixes a deck.
    """
    for path, result in results.items():
        key = progress.rel_key(course_dir, path)
        status = progress.get_status(data, key)
        if result.ok:
            if status["status"] == "failed" and status.get("source") == "validation":
                data = progress.unmark(course_dir, data, key)
            continue
        message = f"speaker notes missing: {result.short_message()}"
        if (
            status["status"] != "failed"
            or status.get("source") != "validation"
            or status.get("message") != message
        ):
            data = progress.mark_failed(course_dir, data, key, source="validation", message=message)
    return data


def _course_label(state: dict, course_dir: str) -> str:
    name = app_state.display_name(state, course_dir)
    if name == course_dir:
        return course_dir
    return f"{name} - {course_dir}"


def _switch_course():
    choice = st.session_state.get("_course_switcher")
    course_dir = st.session_state.get("_course_switcher_paths", {}).get(choice)
    if not course_dir:
        return
    path = Path(os.path.expanduser(course_dir))
    if not path.is_dir():
        st.session_state["_course_switch_error"] = f"Directory not found: {path}"
        app_state.forget_course(str(path))
        return
    settings = progress.get_settings(progress.load_progress(path))
    st.session_state["_course_switch_error"] = None
    st.session_state["course_dir_input"] = str(path)
    st.session_state["set_recursive"] = settings["recursive"]
    st.session_state["_recursive_seeded_for"] = str(path)
    _do_load(path, settings["recursive"])


def _seed_course_settings_controls(course_dir: Path, settings: dict):
    """Reset the sidebar setting widgets when a different course is loaded.
    Without this, Streamlit can keep the previous course's widget values in
    session_state and then auto-save them into a freshly-created course."""
    seed_key = _settings_seed_key(course_dir, settings)
    if st.session_state.get("_settings_seeded_for") == seed_key:
        return
    resolution = settings["resolution"] if settings["resolution"] in _RES_OPTIONS else _RES_OPTIONS[0]
    st.session_state["set_dest_subpath"] = settings["dest_subpath"]
    st.session_state["set_resolution"] = resolution
    st.session_state["set_parallel"] = settings["parallel"]
    st.session_state["set_max_workers"] = min(6, max(1, int(settings["max_workers"])))
    st.session_state["set_tab_open_delay_seconds"] = max(
        0.0, float(settings.get("tab_open_delay_seconds", 0.0))
    )
    st.session_state["set_really_submit"] = not settings["submit_dry_run"]
    st.session_state["set_avatar_position"] = _avatar_position_label(settings["avatar_position"])
    st.session_state["set_avatar_scenes"] = _avatar_scene_label(settings.get("avatar_scenes", "all"))
    st.session_state["set_import_editable_slide_content"] = settings.get(
        "import_editable_slide_content", config.IMPORT_EDITABLE_SLIDE_CONTENT
    )
    st.session_state["_settings_seeded_for"] = seed_key


def _new_course_settings_from_form() -> dict:
    resolution = st.session_state.get("new_course_resolution", progress.DEFAULT_SETTINGS["resolution"])
    if resolution not in _RES_OPTIONS:
        resolution = progress.DEFAULT_SETTINGS["resolution"]
    return {
        "dest_subpath": "/".join(
            s.strip()
            for s in st.session_state.get(
                "new_course_dest_subpath", progress.DEFAULT_SETTINGS["dest_subpath"]
            ).split("/")
            if s.strip()
        ),
        "resolution": resolution,
        "parallel": st.session_state.get("new_course_parallel", progress.DEFAULT_SETTINGS["parallel"]),
        "max_workers": st.session_state.get(
            "new_course_max_workers", progress.DEFAULT_SETTINGS["max_workers"]
        ),
        "tab_open_delay_seconds": max(
            0.0,
            float(
                st.session_state.get(
                    "new_course_tab_open_delay_seconds",
                    progress.DEFAULT_SETTINGS["tab_open_delay_seconds"],
                )
            ),
        ),
        "submit_dry_run": not st.session_state.get(
            "new_course_really_submit", not progress.DEFAULT_SETTINGS["submit_dry_run"]
        ),
        "recursive": st.session_state.get("new_course_recursive", progress.DEFAULT_SETTINGS["recursive"]),
        "avatar_position": _AVATAR_POSITION_OPTIONS[
            st.session_state.get(
                "new_course_avatar_position",
                _avatar_position_label(progress.DEFAULT_SETTINGS["avatar_position"]),
            )
        ]["key"],
        "avatar_scenes": _AVATAR_SCENE_OPTIONS[
            st.session_state.get(
                "new_course_avatar_scenes",
                _avatar_scene_label(progress.DEFAULT_SETTINGS["avatar_scenes"]),
            )
        ],
        "import_editable_slide_content": st.session_state.get(
            "new_course_import_editable_slide_content",
            progress.DEFAULT_SETTINGS["import_editable_slide_content"],
        ),
    }


def _reset_new_course_form_settings():
    st.session_state["new_course_dest_subpath"] = progress.DEFAULT_SETTINGS["dest_subpath"]
    st.session_state["new_course_resolution"] = progress.DEFAULT_SETTINGS["resolution"]
    st.session_state["new_course_parallel"] = progress.DEFAULT_SETTINGS["parallel"]
    st.session_state["new_course_max_workers"] = progress.DEFAULT_SETTINGS["max_workers"]
    st.session_state["new_course_tab_open_delay_seconds"] = progress.DEFAULT_SETTINGS[
        "tab_open_delay_seconds"
    ]
    st.session_state["new_course_really_submit"] = not progress.DEFAULT_SETTINGS["submit_dry_run"]
    st.session_state["new_course_recursive"] = progress.DEFAULT_SETTINGS["recursive"]
    st.session_state["new_course_avatar_position"] = _avatar_position_label(
        progress.DEFAULT_SETTINGS["avatar_position"]
    )
    st.session_state["new_course_avatar_scenes"] = _avatar_scene_label(
        progress.DEFAULT_SETTINGS["avatar_scenes"]
    )
    st.session_state["new_course_import_editable_slide_content"] = progress.DEFAULT_SETTINGS[
        "import_editable_slide_content"
    ]


def _create_new_course():
    """on_click callback (not inline `if st.button(...)`) so it's allowed to
    write st.session_state["course_dir_input"] — Streamlit forbids setting a
    keyed widget's state after that widget has rendered in the SAME script
    run, but callbacks run before the rerun's script body, so this is safe."""
    st.session_state["_new_course_error"] = None
    name = st.session_state.get("new_course_name", "").strip()
    raw_dir = st.session_state.get("new_course_dir", "").strip()
    if not raw_dir:
        st.session_state["_new_course_error"] = "Enter a directory path."
        return
    new_path = Path(os.path.expanduser(raw_dir))
    if not new_path.exists():
        try:
            new_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            st.session_state["_new_course_error"] = f"Couldn't create {new_path}: {e}"
            return
    elif not new_path.is_dir():
        st.session_state["_new_course_error"] = f"{new_path} exists but isn't a directory."
        return
    settings = _new_course_settings_from_form()
    data = progress.load_progress(new_path)
    data = progress.set_settings(new_path, data, **settings)
    app_state.remember_course(str(new_path), name=name or None)
    st.session_state["course_dir_input"] = str(new_path)
    st.session_state["set_recursive"] = settings["recursive"]
    st.session_state["_recursive_seeded_for"] = str(new_path)
    st.session_state.pop("_settings_seeded_for", None)
    _do_load(new_path, settings["recursive"])
    _reset_new_course_form_settings()


# --------------------------------------------------------------------------- #
# Sidebar: course picker + this course's settings
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.header("📂 Course")

    _app_state = app_state.load()
    _default_course_dir = _app_state.get("last_course_dir") or config.COURSE_DIR
    if "course_dir_input" not in st.session_state:
        st.session_state["course_dir_input"] = _default_course_dir

    _recent_dirs = _app_state.get("recent_course_dirs", [])
    if _recent_dirs:
        _recent_labels = [_course_label(_app_state, d) for d in _recent_dirs]
        st.session_state["_course_switcher_paths"] = dict(zip(_recent_labels, _recent_dirs))
        current_dir = st.session_state["course_dir_input"]
        current_index = _recent_dirs.index(current_dir) if current_dir in _recent_dirs else 0
        st.selectbox(
            "Switch course",
            options=_recent_labels,
            index=current_index,
            key="_course_switcher",
            on_change=_switch_course,
            help="Pick any remembered course. The selected course loads immediately.",
        )
        if st.session_state.get("_course_switch_error"):
            st.error(st.session_state["_course_switch_error"])

    course_dir = st.text_input("Course directory", key="course_dir_input",
                               help="Remembered across restarts — your last "
                                    "loaded course is pre-filled and auto-loads below.")
    course_dir = course_dir or config.COURSE_DIR

    with st.expander("🆕 Create a new course", expanded=False):
        st.caption(
            "Set up a new course from scratch. These values are saved to that "
            "course only and do not copy the currently loaded course."
        )
        st.text_input("Course name (optional)", key="new_course_name",
                      placeholder="e.g. CCFA Season 8")
        st.text_input("Directory path", key="new_course_dir",
                      placeholder="/Users/you/Desktop/courses/NewCourse")
        if "new_course_dest_subpath" not in st.session_state:
            _reset_new_course_form_settings()
        st.text_input(
            "Destination path (under arjun)",
            key="new_course_dest_subpath",
            help="Saved only for this new course.",
        )
        st.selectbox(
            "Resolution",
            _RES_OPTIONS,
            key="new_course_resolution",
            help="Saved only for this new course.",
        )
        st.selectbox(
            "Avatar position",
            _AVATAR_POSITION_LABELS,
            key="new_course_avatar_position",
            help="Saved only for this new course.",
        )
        st.selectbox(
            "Avatar scenes",
            _AVATAR_SCENE_LABELS,
            key="new_course_avatar_scenes",
            help="Saved only for this new course.",
        )
        st.toggle(
            "Import slide content as editable elements",
            key="new_course_import_editable_slide_content",
            help="Saved only for this new course.",
        )
        st.toggle(
            "Process in parallel",
            key="new_course_parallel",
            help="Saved only for this new course.",
        )
        st.slider(
            "Simultaneous tabs",
            1,
            6,
            key="new_course_max_workers",
            disabled=not st.session_state.get("new_course_parallel", True),
        )
        st.number_input(
            "Seconds between opening tabs",
            min_value=0.0,
            max_value=300.0,
            step=1.0,
            key="new_course_tab_open_delay_seconds",
            disabled=not st.session_state.get("new_course_parallel", True),
            help="Saved only for this new course. Staggers startup inside each parallel batch.",
        )
        st.toggle(
            "Actually submit",
            key="new_course_really_submit",
            help="Off = dry run for this new course.",
        )
        st.checkbox(
            "Search subfolders",
            key="new_course_recursive",
            help="Used when this new course is loaded.",
        )
        st.button("➕ Create & load course", on_click=_create_new_course,
                  width="stretch")
        if st.session_state.get("_new_course_error"):
            st.error(st.session_state["_new_course_error"])

    with st.expander("ℹ️ App config", expanded=False):
        st.text_input("CDP URL", value=config.CDP_URL, disabled=True,
                      help="Set HEYGEN_CDP_URL / HEYGEN_CDP_PORT env var to change.")
        st.text_input("Avatar group", value=config.AVATAR_NAME, disabled=True)
        st.text_input(
            "Avatar look",
            value=getattr(config, "AVATAR_LOOK_NAME", "") or config.AVATAR_LOOK_MATCH,
            disabled=True,
        )
        st.text_input("HeyGen URL", value=config.HEYGEN_URL, disabled=True)
        st.text_input("Script option", value=config.SCRIPT_OPTION_LABEL, disabled=True)

    st.divider()

    dir_path = Path(os.path.expanduser(course_dir))
    if not dir_path.is_dir():
        if str(dir_path) == _app_state.get("last_course_dir"):
            app_state.forget_course(str(dir_path))  # remembered course no longer exists
        st.error(f"Directory not found: {dir_path}")
        st.stop()

    # "Search subfolders" is rendered on every run (even before a course is
    # loaded), so unlike the settings widgets below it never gets Streamlit's
    # automatic reset-on-remount when you switch courses — it's a persistent
    # keyed widget that otherwise keeps showing whichever course you last
    # touched it in. Fix: explicitly reseed its keyed session_state from the
    # NEW course's saved settings whenever dir_path changes, right before the
    # widget renders (setting a keyed widget's state is only allowed BEFORE
    # that key's widget has been instantiated in the current run).
    _peek_settings = progress.get_settings(progress.load_progress(dir_path))
    if st.session_state.get("_recursive_seeded_for") != str(dir_path):
        st.session_state["set_recursive"] = _peek_settings["recursive"]
        st.session_state["_recursive_seeded_for"] = str(dir_path)
    recursive = st.checkbox("Search subfolders", key="set_recursive",
                            help="Course decks are usually nested per section.")

    load_clicked = st.button("📂 Load course", type="primary", width="stretch")
    if st.session_state.get("course_loaded") and st.session_state.get("loaded_dir") == str(dir_path):
        st.caption(f"✅ Loaded — `{dir_path.name}`")
    elif st.session_state.get("course_loaded"):
        st.caption("⚠️ Directory changed — click **Load course** to refresh.")
    else:
        st.caption("Scans the directory and loads/creates its progress JSON.")

    if load_clicked:
        st.session_state.pop("_settings_seeded_for", None)
        _do_load(dir_path, recursive)
    elif "course_loaded" not in st.session_state:
        # First run of this Streamlit session (fresh process/tab): resume the
        # last course you had loaded instead of starting empty — this is what
        # persists across `streamlit run` restarts, since st.session_state
        # itself doesn't survive them but app_state.json (read into
        # course_dir_input's default above) does.
        _do_load(dir_path, recursive)

    if not st.session_state.get("course_loaded") or st.session_state.get("loaded_dir") != str(dir_path):
        st.stop()

    data = st.session_state.progress  # this course's progress dict (mutated + saved in place)
    course_settings = progress.get_settings(data)
    _seed_course_settings_controls(dir_path, course_settings)

    st.divider()
    st.subheader("⚙️ Course settings")
    st.caption(f"Saved for `{dir_path.name}` — restored automatically next time you load it.")

    dest_subpath = st.text_input(
        "Destination path (under arjun)",
        key="set_dest_subpath",
        help="Folder path under 'arjun', slash-separated, e.g. 'ccfa/s8'. "
             "Each segment must be expandable in HeyGen's 'Save to' folder tree.",
    )
    resolution = st.selectbox(
        "Resolution", _RES_OPTIONS,
        key="set_resolution",
    )
    avatar_position_label = st.selectbox(
        "Avatar position",
        _AVATAR_POSITION_LABELS,
        key="set_avatar_position",
        help="Where to place the 210px avatar on each slide.",
    )
    avatar_scene_label = st.selectbox(
        "Avatar scenes",
        _AVATAR_SCENE_LABELS,
        key="set_avatar_scenes",
        help="Keep avatar on every slide, or add it only to editor scene 1.",
    )
    import_editable_slide_content = st.toggle(
        "Import slide content as editable elements",
        key="set_import_editable_slide_content",
        help="Controls HeyGen's import-screen toggle before Create Video.",
    )
    parallel = st.toggle("Process in parallel", key="set_parallel",
                         help="Open every selected deck at once, each in its own tab.")
    max_workers = st.slider("Simultaneous tabs", 1, 6, key="set_max_workers",
                            disabled=not parallel)
    tab_open_delay_seconds = st.number_input(
        "Seconds between opening tabs",
        min_value=0.0,
        max_value=300.0,
        step=1.0,
        key="set_tab_open_delay_seconds",
        disabled=not parallel,
        help="Wait this long between starting each tab in a parallel batch.",
    )
    if parallel:
        st.caption(
            f"Up to {max_workers} deck(s) can run at the same time"
            + (
                f"; starts are staggered by {tab_open_delay_seconds:g}s."
                if tab_open_delay_seconds > 0
                else "."
            )
        )
    really_submit = st.toggle("Actually submit", key="set_really_submit",
                              help="Off = dry run (does everything except the final Submit click).")
    if not really_submit:
        st.caption("🧪 Dry run: jobs are configured but NOT submitted.")
    close_tabs_after_job = st.toggle(
        "Close job tabs",
        value=config.CLOSE_TABS_AFTER_JOB,
        help="On keeps Chrome memory low by closing tabs after success or failure.",
    )
    focus_tabs_during_job = st.toggle(
        "Focus automation tabs",
        value=config.FOCUS_TABS_DURING_JOB,
        help="On makes HeyGen tabs visible/active. Off lets you keep working elsewhere.",
    )
    st.caption(
        ("Tabs close after each job" if close_tabs_after_job else "Tabs stay open after each job")
        + " · "
        + ("automation tabs will take focus" if focus_tabs_during_job else "automation stays in background when possible")
    )

    # Apply submit settings to config (read at run time by the agent).
    _dest_segments = [s.strip() for s in dest_subpath.split("/") if s.strip()]
    config.DEST_FOLDERS = ["arjun"] + _dest_segments
    config.RESOLUTION = resolution
    config.SUBMIT_DRY_RUN = not really_submit
    config.CLOSE_TABS_AFTER_JOB = close_tabs_after_job
    config.FOCUS_TABS_DURING_JOB = focus_tabs_during_job
    config.TAB_OPEN_DELAY_SECONDS = float(tab_open_delay_seconds)
    avatar_position_key = _AVATAR_POSITION_OPTIONS[avatar_position_label]["key"]
    avatar_scenes = _AVATAR_SCENE_OPTIONS[avatar_scene_label]
    _apply_avatar_position(avatar_position_key)
    config.AVATAR_SCENES = avatar_scenes
    config.IMPORT_EDITABLE_SLIDE_CONTENT = import_editable_slide_content

    # Auto-save: whenever any of the above differs from what's stored for
    # this course, persist the new values into its .heygen_progress.json
    # immediately (no separate "Save" button/step).
    _current_settings = {
        "dest_subpath": "/".join(_dest_segments),
        "resolution": resolution,
        "parallel": parallel,
        "max_workers": max_workers,
        "tab_open_delay_seconds": float(tab_open_delay_seconds),
        "submit_dry_run": not really_submit,
        "recursive": recursive,
        "avatar_position": avatar_position_key,
        "avatar_scenes": avatar_scenes,
        "import_editable_slide_content": import_editable_slide_content,
    }
    if _current_settings != {k: course_settings[k] for k in _current_settings}:
        data = progress.set_settings(dir_path, data, **_current_settings)
        st.session_state.progress = data

# --------------------------------------------------------------------------- #
# Stats
# --------------------------------------------------------------------------- #
pptx_files = [Path(p) for p in st.session_state.pptx_files]
if not pptx_files:
    st.warning(f"No .pptx files found in {dir_path}")
    st.stop()

all_keys = [progress.rel_key(dir_path, f) for f in pptx_files]
notes_validation = {str(f): _validate_deck_notes(f) for f in pptx_files}
invalid_notes = {
    path: result
    for path, result in notes_validation.items()
    if not result.ok
}
data = _sync_notes_failures(dir_path, data, notes_validation)
st.session_state.progress = data
notes_report_rows = _notes_report_rows(dir_path, notes_validation)
submitted_n, total_n = progress.summary(data, all_keys)
failed_n = sum(1 for k in all_keys if progress.get_status(data, k)["status"] == "failed")
remaining_n = total_n - submitted_n

st.subheader(f"📊 {dir_path.name}")
m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Total decks", total_n)
m2.metric("Submitted", submitted_n)
m3.metric("Remaining", remaining_n)
m4.metric("Failed last run", failed_n)
m5.metric("Notes issues", len(invalid_notes))
st.progress(submitted_n / total_n if total_n else 0.0)

st.subheader("Speaker Notes Report")
if invalid_notes:
    bad_slide_count = sum(result.issue_count or 1 for result in invalid_notes.values())
    st.warning(
        f"{len(invalid_notes)} presentation(s) need speaker-note fixes before processing "
        f"({bad_slide_count} slide-level issue(s))."
    )
else:
    st.success("All loaded presentations have usable speaker notes on every slide.")

report_col1, report_col2 = st.columns([1, 1])
with report_col1:
    st.download_button(
        "Download speaker-notes report",
        data=_notes_report_csv(notes_report_rows),
        file_name=f"{dir_path.name}_speaker_notes_report.csv",
        mime="text/csv",
        width="stretch",
    )
with report_col2:
    if st.button("Refresh speaker-notes scan", width="stretch"):
        st.session_state.notes_validation = {}
        st.rerun()

with st.expander("View speaker-notes report", expanded=bool(invalid_notes)):
    fix_rows = [row for row in notes_report_rows if row["status"] == "FIX"]
    if fix_rows:
        st.dataframe(fix_rows, width="stretch", hide_index=True)
    else:
        st.dataframe(notes_report_rows, width="stretch", hide_index=True)

st.divider()

# --------------------------------------------------------------------------- #
# File listing + selection
# --------------------------------------------------------------------------- #
# Group decks by their section folder (immediate parent relative to course dir).
groups: dict[str, list[Path]] = {}
for f in pptx_files:
    try:
        rel_parent = str(f.parent.relative_to(dir_path))
    except ValueError:
        rel_parent = "."
    section = rel_parent if rel_parent != "." else "(top level)"
    groups.setdefault(section, []).append(f)

section_names = sorted(groups.keys(), key=_natkey)

st.subheader(f"Select presentations ({len(pptx_files)} in {len(section_names)} sections)")

marked_keys = [
    key for key in all_keys
    if progress.get_status(data, key)["status"] != "pending"
]
col1, col2, col3 = st.columns(3)
with col1:
    if st.button("Select all sections", width="stretch"):
        for s in section_names:
            st.session_state[f"sec_{s}"] = True
            for f in groups[s]:
                key = progress.rel_key(dir_path, f)
                already_done = progress.get_status(data, key)["status"] == "submitted"
                st.session_state[f"chk_{f}"] = not already_done and notes_validation[str(f)].ok
with col2:
    if st.button("Clear all", width="stretch"):
        for s in section_names:
            st.session_state[f"sec_{s}"] = False
            for f in groups[s]:
                st.session_state[f"chk_{f}"] = False
with col3:
    if st.button(
        f"Unmark all ({len(marked_keys)})",
        disabled=not marked_keys,
        width="stretch",
        help="Reset every loaded deck back to pending. Missing speaker-note failures will reappear until the deck is fixed.",
    ):
        st.session_state.progress = progress.unmark_many(dir_path, data, marked_keys)
        for s in section_names:
            st.session_state[f"sec_{s}"] = False
            st.session_state.pop(f"_sec_prev_{s}", None)
            for f in groups[s]:
                st.session_state[f"chk_{f}"] = False
        st.rerun()

selected: list[str] = []
for section in section_names:
    files = sorted(groups[section], key=lambda p: _natkey(p.name))
    keys_here = [progress.rel_key(dir_path, f) for f in files]
    picked_here = sum(
        1
        for f in files
        if st.session_state.get(f"chk_{f}", False)
        and progress.get_status(data, progress.rel_key(dir_path, f))["status"] != "submitted"
        and notes_validation[str(f)].ok
    )
    loaded_here, _ = progress.summary(data, keys_here)
    notes_issues_here = sum(1 for f in files if not notes_validation[str(f)].ok)
    header = (
        f"📁 {section}  ·  {len(files)} deck(s)"
        + (f"  ·  ✅ {loaded_here}/{len(files)} loaded" if loaded_here else "")
        + (f"  ·  ⚠️ {notes_issues_here} notes issue(s)" if notes_issues_here else "")
        + (f"  ·  {picked_here} selected" if picked_here else "")
    )
    # Keep the section the user is working in expanded; collapse the rest.
    is_open = st.session_state.get("active_section") == section
    with st.expander(header, expanded=is_open):
        # "Select whole section" toggle — drives the child checkboxes.
        sec_key = f"sec_{section}"
        sec_on = st.checkbox("Select whole section", key=sec_key,
                             on_change=_keep_open, args=(section,))
        if st.session_state.get(f"_sec_prev_{section}") != sec_on:
            for f in files:
                key = progress.rel_key(dir_path, f)
                already_done = progress.get_status(data, key)["status"] == "submitted"
                st.session_state[f"chk_{f}"] = sec_on and not already_done and notes_validation[str(f)].ok
            st.session_state[f"_sec_prev_{section}"] = sec_on
        for f in files:
            key = progress.rel_key(dir_path, f)
            status = progress.get_status(data, key)
            already_done = status["status"] == "submitted"
            notes_result = notes_validation[str(f)]
            notes_ok = notes_result.ok
            if (already_done or not notes_ok) and st.session_state.get(f"chk_{f}", False):
                st.session_state[f"chk_{f}"] = False
            label = f"{f.name}  ·  {f.stat().st_size // 1024} KB"
            if already_done:
                label = f"✅ {label}  _(loaded — {status['source']})_"
            elif not notes_ok:
                label = f"📝⚠️ {label}  _(speaker notes: {notes_result.short_message()})_"
            elif status["status"] == "failed":
                label = f"⚠️ {label}  _(last run failed)_"
            row = st.columns([5, 1])
            with row[0]:
                if st.checkbox(label, key=f"chk_{f}",
                               disabled=already_done or not notes_ok,
                               help=None if notes_ok else notes_result.short_message(),
                               on_change=_keep_open, args=(section,)):
                    if not already_done and notes_ok:
                        selected.append(str(f))
                if not notes_ok:
                    st.error(f"Fix speaker notes before processing: {notes_result.short_message()}")
            with row[1]:
                if status["status"] == "submitted":
                    if st.button("Unmark", key=f"mark_{f}",
                                 help="Reset this deck back to pending"):
                        st.session_state.progress = progress.unmark(dir_path, data, key)
                        st.rerun()
                else:
                    if st.button("Mark done", key=f"mark_{f}",
                                 help="Manually mark as loaded to HeyGen "
                                      "(e.g. it was rendered outside this tool)"):
                        st.session_state.progress = progress.mark_submitted(
                            dir_path, data, key, source="manual")
                        st.rerun()

st.divider()

autopilot = st.toggle(
    "Autopilot",
    value=False,
    help="Process selected lectures in paced batches. Parallel mode uses simultaneous tabs.",
)
if autopilot:
    ap_col1, ap_col2 = st.columns(2)
    with ap_col1:
        autopilot_limit = st.number_input(
            "Lectures to process",
            min_value=1,
            max_value=500,
            value=20,
            step=1,
            help="Autopilot will stop sooner if fewer pending lectures are selected.",
        )
    with ap_col2:
        autopilot_interval_min = st.number_input(
            "Start next batch every (minutes)",
            min_value=0.0,
            value=0.0,
            step=0.5,
            help="Keep at 0 for a continuously refilled worker pool; increase only when HeyGen needs pacing.",
        )
    autopilot_batch_size = min(max_workers, len(selected)) if parallel else 1
    st.caption(
        (
            f"Autopilot runs up to {autopilot_batch_size} lecture(s) at a time, "
            f"opens tabs {tab_open_delay_seconds:g}s apart, skips already-submitted lectures, "
            "and saves each completed batch immediately."
        )
        if parallel
        else (
            "Autopilot runs sequentially, skips already-submitted lectures, "
            "and marks each successful lecture done immediately."
        )
    )
else:
    autopilot_limit = len(selected)
    autopilot_interval_min = 0.0
    autopilot_batch_size = min(max_workers, len(selected)) if parallel else 1

run_count = min(len(selected), int(autopilot_limit))
run = st.button(
        (
            f"🛫 Autopilot {run_count} presentation(s)"
            if autopilot
            else f"🚀 Process {len(selected)} presentation(s)"
    )
    + (
        (
            f" · {autopilot_batch_size} at a time every {autopilot_interval_min:g} min"
            if parallel and autopilot_batch_size > 1
            else f" · 1 every {autopilot_interval_min:g} min"
        )
        if autopilot and run_count > 1
        else (
            (
                f" · {min(max_workers, len(selected))} at a time"
                + (
                    f" · {tab_open_delay_seconds:g}s apart"
                    if tab_open_delay_seconds > 0
                    else ""
                )
            )
            if parallel and len(selected) > 1
            else ""
        )
    ),
    type="primary",
    disabled=len(selected) == 0,
)

# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
if run:
    runnable_selected = [
        p for p in selected
        if progress.get_status(data, progress.rel_key(dir_path, p))["status"] != "submitted"
    ]
    skipped_done = len(selected) - len(runnable_selected)
    if skipped_done:
        st.info(f"Skipped {skipped_done} already-submitted lecture(s).")
    run_count = min(len(runnable_selected), int(autopilot_limit))
    run_paths = runnable_selected[:run_count] if autopilot else runnable_selected
    if not run_paths:
        st.warning("Nothing to process: selected lectures are already marked submitted.")
        st.stop()
    # One status placeholder per file, updated live via the callback.
    placeholders = {p: st.empty() for p in run_paths}
    history: dict[str, list[str]] = {p: [] for p in run_paths}
    wait_box = st.empty()

    for p in run_paths:
        placeholders[p].markdown(f"**{Path(p).name}** — ⏳ queued")

    def on_status(pptx: str, msg: str):
        history.setdefault(pptx, []).append(msg)
        recent = "  \n".join(history[pptx][-6:])
        placeholders[pptx].markdown(f"**{Path(pptx).name}**\n\n{recent}")

    def save_result(r):
        """Persist one completed lecture immediately, so autopilot progress
        survives later failures or an interrupted run."""
        prog = st.session_state.progress
        key = progress.rel_key(dir_path, r.pptx)
        if r.ok:
            prog = progress.mark_submitted(dir_path, prog, key, source="auto", message=r.message)
        else:
            prog = progress.mark_failed(dir_path, prog, key, source="auto", message=r.message)
        st.session_state.progress = prog

    results = []
    agent = _reload_agent_for_run()
    st.caption(
        "Automation runtime: "
        f"avatar_scenes={config.AVATAR_SCENES}, "
        f"import_editable_slide_content={config.IMPORT_EDITABLE_SLIDE_CONTENT}"
    )
    if autopilot:
        interval_seconds = float(autopilot_interval_min) * 60
        last_start = None
        batch_size = min(max_workers, len(run_paths)) if parallel else 1
        batches = agent.autopilot_batches(
            run_paths,
            parallel=parallel,
            max_workers=max_workers,
            interval_seconds=interval_seconds,
        )
        spinner_msg = (
            (
                f"Autopilot running {batch_size} tabs at a time"
                + (
                    f", opening tabs {tab_open_delay_seconds:g}s apart"
                    if tab_open_delay_seconds > 0
                    else ""
                )
                + "... keep Chrome visible."
            )
            if parallel and batch_size > 1
            else "Autopilot running… keep Chrome visible."
        )
        with st.spinner(spinner_msg):
            for batch_idx, batch_paths in enumerate(batches, start=1):
                if last_start is not None and interval_seconds > 0:
                    wait_until = last_start + interval_seconds
                    while True:
                        remaining = wait_until - time.time()
                        if remaining <= 0:
                            break
                        mins, secs = divmod(int(remaining), 60)
                        wait_box.info(
                            f"Autopilot waiting {mins}m {secs:02d}s before batch {batch_idx}/{len(batches)}."
                        )
                        time.sleep(min(30, max(1, remaining)))
                wait_box.empty()
                for path in batch_paths:
                    placeholders[path].markdown(
                        f"**{Path(path).name}** — ▶️ starting batch {batch_idx}/{len(batches)}"
                    )
                last_start = time.time()
                try:
                    batch_results = agent.process_files(
                        batch_paths,
                        on_status=on_status,
                        parallel=parallel,
                        max_workers=batch_size,
                        tab_open_delay_seconds=tab_open_delay_seconds,
                        on_result=save_result,
                    )
                except Exception as e:
                    batch_results = [
                        agent.JobResult(
                            pptx=path,
                            ok=False,
                            message=str(e),
                            steps=[f"❌ Failed: {e}"],
                        )
                        for path in batch_paths
                    ]
                    for result in batch_results:
                        save_result(result)
                    for path in batch_paths:
                        on_status(path, f"❌ Failed: {e}")
                results.extend(batch_results)
                for result in batch_results:
                    if result.ok:
                        placeholders[result.pptx].markdown(
                            f"**{Path(result.pptx).name}** — ✅ submitted and marked done"
                        )
                    else:
                        placeholders[result.pptx].markdown(
                            f"**{Path(result.pptx).name}** — ❌ failed and marked failed"
                        )
        wait_box.empty()
    else:
        spinner_msg = (
            (
                f"Driving {min(max_workers, len(run_paths))} tabs in parallel"
                + (
                    f", opening tabs {tab_open_delay_seconds:g}s apart"
                    if tab_open_delay_seconds > 0
                    else ""
                )
                + "... keep Chrome visible."
            )
            if parallel and len(run_paths) > 1
            else "Driving Chrome… keep the debug window visible."
        )
        with st.spinner(spinner_msg):
            try:
                results = agent.process_files(
                    run_paths, on_status=on_status,
                    parallel=parallel, max_workers=max_workers,
                    tab_open_delay_seconds=tab_open_delay_seconds,
                )
            except Exception as e:
                st.error(str(e))
                st.stop()

        # Persist results into this course's progress JSON (source="auto"), so
        # the stats/badges above reflect what just ran.
        for r in results:
            save_result(r)

    st.divider()
    st.subheader("Results")
    ok = sum(1 for r in results if r.ok)
    st.write(f"**{ok}/{len(results)} submitted successfully**")
    st.caption(f"📄 Full run log: `{log_path()}`")
    st.caption("Progress saved to the course's .heygen_progress.json — "
              "stats/badges above refresh on your next click.")
    for r in results:
        icon = "✅" if r.ok else "❌"
        with st.expander(f"{icon} {Path(r.pptx).name} — {r.message}"):
            st.code("\n".join(r.steps) or "(no steps recorded)")
