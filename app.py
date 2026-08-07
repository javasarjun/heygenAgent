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
import heygen_publish as publisher
import heygen_recovery as recovery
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


def _reload_publisher_for_run():
    """Pick up publisher edits in an already-running Streamlit process."""
    global publisher
    publisher = importlib.reload(publisher)
    return publisher


def _reload_recovery_for_run():
    """Reload the closed-loop course workflow and its browser dependencies."""
    global agent, publisher, recovery
    agent = importlib.reload(agent)
    publisher = importlib.reload(publisher)
    recovery = importlib.reload(recovery)
    return recovery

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
    st.session_state["set_publish_folder_url"] = settings["publish_folder_url"]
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
        "publish_folder_url": st.session_state.get(
            "new_course_publish_folder_url",
            progress.DEFAULT_SETTINGS["publish_folder_url"],
        ).strip(),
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
    st.session_state["new_course_publish_folder_url"] = progress.DEFAULT_SETTINGS[
        "publish_folder_url"
    ]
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
        st.text_input(
            "HeyGen drafts folder URL",
            key="new_course_publish_folder_url",
            help="Projects folder whose existing Draft cards can be batch-published.",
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
    publish_folder_url = st.text_input(
        "HeyGen drafts folder URL",
        key="set_publish_folder_url",
        help="Paste the Projects folder URL containing drafts to publish, or just its folder id.",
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
    really_submit = st.toggle(
        "Actually submit",
        key="set_really_submit",
        help="Controls both presentation processing and draft publishing. Off stops before every final Submit click.",
    )
    if not really_submit:
        st.caption("🧪 Dry run: jobs are configured but NOT submitted.")
    close_tabs_after_job = st.toggle(
        "Close job tabs",
        value=config.CLOSE_TABS_AFTER_JOB,
        help="On keeps Chrome memory low by closing tabs after success or failure.",
    )
    st.caption(
        ("Tabs close after each job" if close_tabs_after_job else "Tabs stay open after each job")
        + " · automation tabs stay in the background"
    )

    # Apply submit settings to config (read at run time by the agent).
    _dest_segments = [s.strip() for s in dest_subpath.split("/") if s.strip()]
    config.DEST_FOLDERS = ["arjun"] + _dest_segments
    config.PUBLISH_FOLDER_URL = publish_folder_url.strip()
    config.RESOLUTION = resolution
    config.SUBMIT_DRY_RUN = not really_submit
    config.CLOSE_TABS_AFTER_JOB = close_tabs_after_job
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
        "publish_folder_url": publish_folder_url.strip(),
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
all_file_keys = [progress.rel_key(dir_path, path) for path in pptx_files]
submitted_file_keys = [
    key for key in all_file_keys
    if progress.get_status(data, key)["status"] == "submitted"
]

st.subheader("🔎 Verify submitted decks in HeyGen")
st.caption(
    "Read-only check: scrolls this course's configured HeyGen folder to its visible "
    "end marker and compares each ProjectCard aria-label with local PPTX filenames."
)
audit_status_box = st.empty()
audit_context = (
    str(dir_path),
    publish_folder_url.strip(),
    tuple(sorted(submitted_file_keys)),
)
stored_audit = st.session_state.get("_submission_audit")
if stored_audit and stored_audit.get("context") != audit_context:
    st.session_state.pop("_submission_audit", None)
    stored_audit = None

audit_button = st.button(
    f"🔎 Check {len(submitted_file_keys)} submitted deck(s) against HeyGen",
    disabled=not submitted_file_keys or not bool(publish_folder_url.strip()),
    help="Does not publish, upload, or modify any HeyGen project.",
)
if audit_button:
    audit_history: list[str] = []

    def on_audit_status(message: str):
        audit_history.append(message)
        audit_status_box.markdown("  \n".join(audit_history[-8:]))

    publisher = _reload_publisher_for_run()
    try:
        with st.spinner("Reading every ProjectCard from the configured course folder DOM…"):
            folder_scan = publisher.scan_course_folder_dom(
                publish_folder_url,
                on_status=on_audit_status,
                timeout_ms=300_000,
            )
            submission_audit = publisher.audit_submitted_decks(
                submitted_file_keys,
                folder_scan,
            )
    except Exception as e:
        st.error(f"Submission verification could not start: {e}")
    else:
        stored_audit = {"context": audit_context, "result": submission_audit}
        st.session_state["_submission_audit"] = stored_audit

if stored_audit:
    submission_audit = stored_audit["result"]
    audit_metrics = st.columns(5)
    audit_metrics[0].metric("Verified present", submission_audit.count("verified"))
    audit_metrics[1].metric("Still Draft", submission_audit.count("draft"))
    audit_metrics[2].metric("Missing", submission_audit.count("missing"))
    audit_metrics[3].metric("Failed", submission_audit.count("failed"))
    audit_metrics[4].metric(
        "Uncertain",
        submission_audit.count("ambiguous") + submission_audit.count("unverified"),
    )
    if not submission_audit.scan_complete:
        st.warning(
            "The course folder DOM did not reach HeyGen's visible end marker. "
            "No local deck was classified as missing or made resettable."
        )
    elif not submission_audit.folder_match_confirmed:
        st.warning(
            "The folder scan completed, but none of the locally submitted filenames matched "
            "a HeyGen project title. Verify that this course has the correct HeyGen folder URL; "
            "nothing was classified as missing."
        )
    elif submission_audit.count("missing"):
        st.error(
            f"{submission_audit.count('missing')} locally submitted deck(s) were not found "
            "in the complete HeyGen folder scan."
        )
    elif submission_audit.count("ambiguous") or submission_audit.count("unverified"):
        st.warning("Every result needs review before the local progress state can be trusted.")
    else:
        st.success("Every locally submitted deck has a matching project in HeyGen.")

    if submission_audit.count("draft"):
        st.warning(
            f"{submission_audit.count('draft')} matching project(s) still show Draft. "
            "Use the publishing action below; do not re-upload those PPTX files."
        )
    if submission_audit.count("failed"):
        st.error(f"{submission_audit.count('failed')} matching HeyGen project(s) show a failure state.")

    problem_rows = [row for row in submission_audit.rows if row.result != "verified"]
    display_rows = problem_rows or submission_audit.rows
    with st.expander(
        "Review verification results"
        + (f" ({len(problem_rows)} needing attention)" if problem_rows else ""),
        expanded=bool(problem_rows),
    ):
        st.dataframe(
            [
                {
                    "local_deck": row.deck_key,
                    "result": row.result,
                    "heygen_title": row.heygen_title,
                    "heygen_status": row.heygen_status,
                    "note": row.note,
                }
                for row in display_rows
            ],
            width="stretch",
            hide_index=True,
        )

    missing_keys = [
        row.deck_key for row in submission_audit.rows if row.result == "missing"
    ]
    if st.button(
        f"Reset {len(missing_keys)} clearly missing deck(s) to pending",
        disabled=(
            not submission_audit.scan_complete
            or not submission_audit.folder_match_confirmed
            or not missing_keys
        ),
        help="Only exact non-matches from a proven complete scan are eligible.",
    ):
        st.session_state.progress = progress.unmark_many(dir_path, data, missing_keys)
        st.session_state.pop("_submission_audit", None)
        st.rerun()

st.divider()

st.subheader("📣 Publish existing HeyGen drafts")
st.caption(
    "Checks the configured HeyGen Projects folder once, opens every item whose "
    "current status is Draft, and submits it at this course's resolution."
)
st.code(publish_folder_url or "(no HeyGen folder configured)", language=None)
publish_status_box = st.empty()
publish_button = st.button(
    (
        "📣 Publish all current drafts"
        if really_submit
        else "🧪 Test draft publishing (do not Submit)"
    ),
    disabled=not bool(publish_folder_url.strip()),
    help=(
        "Publishes every Draft card found across the complete folder grid."
        if really_submit
        else "Opens and configures every Draft, but stops before Submit."
    ),
)
if publish_button:
    st.session_state.pop("_submission_audit", None)
    publish_history: list[str] = []

    def on_publish_status(message: str):
        publish_history.append(message)
        publish_status_box.markdown("  \n".join(publish_history[-8:]))

    publisher = _reload_publisher_for_run()
    try:
        with st.spinner("Checking the HeyGen folder and processing drafts in a background tab…"):
            publish_batch = publisher.publish_folder_drafts(
                publish_folder_url,
                resolution=resolution,
                dry_run=not really_submit,
                on_status=on_publish_status,
            )
    except Exception as e:
        st.error(f"Draft publishing could not start: {e}")
    else:
        if publish_batch.discovered == 0:
            st.success("No Draft items found in that HeyGen folder.")
        else:
            successful = sum(1 for result in publish_batch.results if result.ok)
            if publish_batch.failed:
                st.error(
                    f"Processed {len(publish_batch.results)} draft(s): "
                    f"{successful} succeeded, {publish_batch.failed} failed."
                )
            elif really_submit:
                st.success(f"Submitted {publish_batch.submitted} draft(s) for rendering.")
            else:
                st.success(
                    f"Dry run completed for {successful} draft(s); no Submit buttons were clicked."
                )
            for result in publish_batch.results:
                icon = "✅" if result.ok else "❌"
                with st.expander(f"{icon} {result.title} — {result.message}"):
                    st.code("\n".join(result.steps) or "(no steps recorded)")
                    st.markdown(f"[Open draft in HeyGen]({result.url})")
        st.caption(f"📄 Full run log: `{log_path()}`")

st.divider()

if not pptx_files:
    st.warning(f"No .pptx files found in {dir_path}")
    st.stop()

all_keys = all_file_keys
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

st.subheader("♻️ Complete course until verified")
st.caption(
    "Processes every deck that is not yet submitted, retries recoverable failures until "
    "the full local course is submitted, then scans the complete HeyGen folder and "
    "re-uploads only proven-missing PPTX files. Draft publishing remains separate."
)
completion_status_box = st.empty()
completion_disabled_reason = None
if not really_submit:
    completion_disabled_reason = "Turn on Actually submit."
elif invalid_notes:
    completion_disabled_reason = f"Fix speaker notes in {len(invalid_notes)} deck(s) first."
elif not publish_folder_url.strip():
    completion_disabled_reason = "Configure the HeyGen Projects folder URL."

complete_course_button = st.button(
    f"♻️ Submit and verify all {len(pptx_files)} course deck(s)",
    type="primary",
    disabled=completion_disabled_reason is not None,
    help=completion_disabled_reason or (
        "Runs until every recoverable deck succeeds, then validates the folder and "
        "uploads exact missing matches. Does not publish existing Drafts."
    ),
)
if completion_disabled_reason:
    st.caption(completion_disabled_reason)

if complete_course_button:
    completion_history: list[str] = []

    def on_completion_status(message: str):
        completion_history.append(message)
        completion_status_box.markdown("  \n".join(completion_history[-10:]))

    recovery_runner = _reload_recovery_for_run()
    try:
        with st.spinner(
            "Completing the course, then reconciling every PPTX against HeyGen…"
        ):
            completion_result = recovery_runner.complete_course_until_verified(
                dir_path,
                pptx_files,
                st.session_state.progress,
                publish_folder_url,
                parallel=parallel,
                max_workers=max_workers,
                tab_open_delay_seconds=tab_open_delay_seconds,
                on_status=on_completion_status,
                max_attempts=None,
            )
    except Exception as e:
        st.error(f"Course completion could not continue: {e}")
    else:
        st.session_state.progress = completion_result.progress_data
        data = completion_result.progress_data
        st.session_state["_course_completion_result"] = completion_result
        if completion_result.recovery is not None:
            st.session_state["_submission_audit"] = {
                "context": (
                    str(dir_path),
                    publish_folder_url.strip(),
                    tuple(sorted(all_file_keys)),
                ),
                "result": completion_result.recovery.final_audit,
            }
        if completion_result.ok:
            st.success(completion_result.message)
        else:
            st.error(completion_result.message)
        st.write(
            f"Submission attempts: **{completion_result.submission_attempts}** · "
            f"newly submitted/reconciled: **{len(completion_result.submitted_keys)}**"
        )
        if completion_result.recovery is not None:
            st.write(
                f"Missing after initial validation: "
                f"**{completion_result.recovery.initial_audit.count('missing')}** · "
                f"recovered: **{len(completion_result.recovery.recovered_keys)}** · "
                f"missing after final validation: "
                f"**{completion_result.recovery.final_audit.count('missing')}**"
            )
        if completion_result.blocked_keys:
            st.dataframe(
                [
                    {"deck": key, "reason": reason}
                    for key, reason in sorted(completion_result.blocked_keys.items())
                ],
                width="stretch",
                hide_index=True,
            )
        st.caption(f"📄 Full run log: `{log_path()}`")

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
            "saves each completed batch immediately, then starts a new round containing "
            "only the failed lectures."
        )
        if parallel
        else (
            "Autopilot runs sequentially, skips already-submitted lectures, "
            "marks each successful lecture done immediately, then retries failures only "
            "after the full round finishes."
        )
    )
    st.caption(
        "When the whole course reaches 100% submitted, Autopilot automatically runs the "
        "course-folder DOM reconciliation and re-uploads proven-missing PPTX files."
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
            if not config.SUBMIT_DRY_RUN:
                prog = progress.mark_submitted(
                    dir_path, prog, key, source="auto", message=r.message
                )
        else:
            prog = progress.mark_failed(dir_path, prog, key, source="auto", message=r.message)
        st.session_state.progress = prog

    results = []
    autopilot_round_count = 0
    autopilot_blocked: dict[str, str] = {}
    autopilot_recovery_result = None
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
            round_paths = list(run_paths)
            while round_paths:
                autopilot_round_count += 1
                current_round = autopilot_round_count
                round_results = []
                round_batch_size = min(max_workers, len(round_paths)) if parallel else 1
                batches = agent.autopilot_batches(
                    round_paths,
                    parallel=parallel,
                    max_workers=max_workers,
                    interval_seconds=interval_seconds,
                )
                wait_box.info(
                    f"Autopilot round {current_round}: {len(round_paths)} deck(s), "
                    f"{len(batches)} batch(es)."
                )
                for batch_idx, batch_paths in enumerate(batches, start=1):
                    if last_start is not None and interval_seconds > 0:
                        wait_until = last_start + interval_seconds
                        while True:
                            remaining = wait_until - time.time()
                            if remaining <= 0:
                                break
                            mins, secs = divmod(int(remaining), 60)
                            wait_box.info(
                                f"Round {current_round}: waiting {mins}m {secs:02d}s "
                                f"before batch {batch_idx}/{len(batches)}."
                            )
                            time.sleep(min(30, max(1, remaining)))
                    for path in batch_paths:
                        placeholders[path].markdown(
                            f"**{Path(path).name}** — ▶️ round {current_round}, "
                            f"batch {batch_idx}/{len(batches)}"
                        )
                    last_start = time.time()
                    try:
                        batch_results = agent.process_files(
                            batch_paths,
                            on_status=on_status,
                            parallel=parallel,
                            max_workers=round_batch_size,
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
                    round_results.extend(batch_results)
                    for result in batch_results:
                        if result.ok:
                            placeholders[result.pptx].markdown(
                                f"**{Path(result.pptx).name}** — ✅ submitted in round {current_round}"
                            )
                        else:
                            placeholders[result.pptx].markdown(
                                f"**{Path(result.pptx).name}** — ❌ failed in round {current_round}; "
                                "waiting for round to finish"
                            )

                retry_paths = agent.autopilot_retry_paths(round_results)
                uncertain_results = []
                for result in round_results:
                    if result.ok:
                        continue
                    key = progress.rel_key(dir_path, result.pptx)
                    if "speaker notes" in result.message.casefold():
                        autopilot_blocked[key] = result.message
                    elif any("clicking Submit" in step for step in result.steps):
                        uncertain_results.append(result)

                if uncertain_results:
                    wait_box.info(
                        f"Round {current_round} finished; reconciling "
                        f"{len(uncertain_results)} uncertain Submit result(s) before retrying."
                    )
                    time.sleep(8)
                    live_publisher = _reload_publisher_for_run()
                    try:
                        uncertain_scan = live_publisher.scan_course_folder_dom(
                            publish_folder_url,
                            on_status=lambda message: wait_box.info(message),
                            timeout_ms=300_000,
                        )
                        uncertain_keys = [
                            progress.rel_key(dir_path, result.pptx)
                            for result in uncertain_results
                        ]
                        uncertain_audit = live_publisher.audit_submitted_decks(
                            uncertain_keys,
                            uncertain_scan,
                            trusted_folder=True,
                        )
                    except Exception as e:
                        for result in uncertain_results:
                            key = progress.rel_key(dir_path, result.pptx)
                            autopilot_blocked[key] = f"Submit result uncertain; reconciliation failed: {e}"
                    else:
                        result_by_key = {
                            progress.rel_key(dir_path, result.pptx): result
                            for result in uncertain_results
                        }
                        for row in uncertain_audit.rows:
                            result = result_by_key[row.deck_key]
                            if row.result in {"verified", "draft"}:
                                st.session_state.progress = progress.mark_submitted(
                                    dir_path,
                                    st.session_state.progress,
                                    row.deck_key,
                                    source="recovery",
                                    message="Found in HeyGen after an uncertain Submit result.",
                                )
                                placeholders[result.pptx].markdown(
                                    f"**{Path(result.pptx).name}** — ✅ found in HeyGen after reconciliation"
                                )
                            else:
                                autopilot_blocked[row.deck_key] = (
                                    "Submit was clicked but the deck was not found; automatic retry "
                                    "suppressed to avoid a duplicate."
                                )

                # The entire round has completed before any failed path enters
                # the next round. Preserve input order and remove duplicates.
                round_paths = list(dict.fromkeys(retry_paths))
                if round_paths:
                    wait_box.warning(
                        f"Round {current_round} complete: {len(round_paths)} failed deck(s) "
                        "will form the next round."
                    )
                    if interval_seconds <= 0:
                        time.sleep(3)

            latest_progress = st.session_state.progress
            course_fully_submitted = all(
                progress.get_status(latest_progress, key)["status"] == "submitted"
                for key in all_file_keys
            )
            if course_fully_submitted and not autopilot_blocked and really_submit:
                wait_box.info(
                    "All course decks are submitted; starting course-folder DOM reconciliation."
                )
                recovery_runner = _reload_recovery_for_run()
                try:
                    autopilot_recovery_result = recovery_runner.recover_missing_uploads(
                        dir_path,
                        pptx_files,
                        latest_progress,
                        publish_folder_url,
                        parallel=parallel,
                        max_workers=max_workers,
                        tab_open_delay_seconds=tab_open_delay_seconds,
                        on_status=lambda message: wait_box.info(message),
                        max_attempts=None,
                    )
                except Exception as e:
                    autopilot_blocked["course_reconciliation"] = str(e)
                else:
                    st.session_state.progress = autopilot_recovery_result.progress_data
                    st.session_state["_submission_audit"] = {
                        "context": (
                            str(dir_path),
                            publish_folder_url.strip(),
                            tuple(sorted(all_file_keys)),
                        ),
                        "result": autopilot_recovery_result.final_audit,
                    }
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
    if autopilot:
        final_selected_submitted = sum(
            1
            for path in run_paths
            if progress.get_status(
                st.session_state.progress,
                progress.rel_key(dir_path, path),
            )["status"] == "submitted"
        )
        st.write(
            f"**{final_selected_submitted}/{len(run_paths)} selected decks submitted** "
            f"after **{autopilot_round_count} round(s)** "
            f"({len(results)} total processing attempt(s))."
        )
        if autopilot_recovery_result is not None:
            if autopilot_recovery_result.ok:
                st.success(autopilot_recovery_result.message)
            else:
                st.error(autopilot_recovery_result.message)
            st.write(
                f"Folder reconciliation recovered "
                f"**{len(autopilot_recovery_result.recovered_keys)}** missing deck(s); "
                f"final missing: **{autopilot_recovery_result.final_audit.count('missing')}**."
            )
        elif final_selected_submitted == len(run_paths):
            remaining_course = sum(
                1
                for key in all_file_keys
                if progress.get_status(st.session_state.progress, key)["status"] != "submitted"
            )
            if remaining_course:
                st.info(
                    f"This Autopilot queue succeeded. Course reconciliation will run after "
                    f"the remaining {remaining_course} course deck(s) are submitted."
                )
        if autopilot_blocked:
            st.error(f"{len(autopilot_blocked)} item(s) require attention.")
            st.dataframe(
                [
                    {"deck": key, "reason": reason}
                    for key, reason in sorted(autopilot_blocked.items())
                ],
                width="stretch",
                hide_index=True,
            )
        data = st.session_state.progress
    else:
        ok = sum(1 for r in results if r.ok)
        st.write(f"**{ok}/{len(results)} submitted successfully**")
    st.caption(f"📄 Full run log: `{log_path()}`")
    st.caption("Progress saved to the course's .heygen_progress.json — "
              "stats/badges above refresh on your next click.")
    for r in results:
        icon = "✅" if r.ok else "❌"
        with st.expander(f"{icon} {Path(r.pptx).name} — {r.message}"):
            st.code("\n".join(r.steps) or "(no steps recorded)")
