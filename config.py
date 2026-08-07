"""
Central config for the HeyGen ppt-to-video agent.

Edit these values (or override via environment variables) to match your setup.
"""
import os
from pathlib import Path


def _load_dotenv():
    """Load a local .env file without requiring an extra dependency.

    Existing shell environment variables win over values in .env.
    """
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv()


_AVATAR_PRESETS = {
    # Current single-slide avatar workflow default.
    "vivian": {
        "id": "a2_i47owigjmvx2",
        "name": "VIvian",
        "look_match": "a601209700d64277bef4e7736fe66923",
        "look_name": "Upload.mov",
        "look_index": "20",
        "default_scene_voice": "VA_VOICE.mp4",
    },
    # Alias for the spelling used in conversation.
    "viviana": {
        "id": "a2_i47owigjmvx2",
        "name": "VIvian",
        "look_match": "a601209700d64277bef4e7736fe66923",
        "look_name": "Upload.mov",
        "look_index": "20",
        "default_scene_voice": "VA_VOICE.mp4",
    },
    # Original Arjun avatar/look discovered from earlier live DOM dumps.
    "arjun": {
        "id": "a2_i47owigjmvx2",
        "name": "arjun vaid",
        "look_match": "95d21910d3064d9fad607a1a742a1b0d",
        "look_name": "",
        "look_index": "0",
        "default_scene_voice": "arjun vaid professional",
    },
}


AVATAR_PROFILE = os.environ.get("HEYGEN_AVATAR_PROFILE", "vivian").strip().lower()
_AVATAR_DEFAULTS = _AVATAR_PRESETS.get(AVATAR_PROFILE, _AVATAR_PRESETS["vivian"])

# ---------------------------------------------------------------------------
# Chrome remote-debugging endpoint.
# Start Chrome like:
#   /Applications/Google Chrome.app/Contents/MacOS/Google\ Chrome \
#       --remote-debugging-port=9222 --user-data-dir="$HOME/chrome-debug"
# and log into HeyGen in that window first.
# ---------------------------------------------------------------------------
CDP_PORT = int(os.environ.get("HEYGEN_CDP_PORT", "9222"))
# Use 127.0.0.1 (IPv4), NOT localhost. Chrome's debug port binds to IPv4 only;
# "localhost" often resolves to IPv6 (::1) and the connection silently fails.
CDP_URL = os.environ.get("HEYGEN_CDP_URL", f"http://127.0.0.1:{CDP_PORT}")

# The HeyGen ppt-to-video form.
HEYGEN_URL = os.environ.get(
    "HEYGEN_URL", "https://app.heygen.com/avatar/ppt-to-video"
)

# Existing HeyGen drafts can be batch-published from this Projects folder via
# the Streamlit UI. The value from the original standalone workflow remains
# the default, and each course can save its own override.
PUBLISH_FOLDER_URL = os.environ.get(
    "HEYGEN_PUBLISH_FOLDER_URL",
    "https://app.heygen.com/projects?folder=7b653c844ae94bed817714d4ee7f0e68",
)

# Folder that holds your course .pptx files. Shown as the default in the UI.
COURSE_DIR = os.environ.get(
    "HEYGEN_COURSE_DIR", os.path.expanduser("~/Desktop/sucess_plan/CCA-F")
)

# Avatar group to attach to every job. Usually only change
# HEYGEN_AVATAR_PROFILE in .env ("vivian"/"viviana" or "arjun").
AVATAR_ID = os.environ.get("HEYGEN_AVATAR_ID", _AVATAR_DEFAULTS["id"])
# Human-readable name used to find the avatar group in the picker.
AVATAR_NAME = os.environ.get("HEYGEN_AVATAR_NAME", _AVATAR_DEFAULTS["name"])
# HeyGen does NOT expose the API avatar id (a2_...) in the DOM, but each look's
# thumbnail URL contains a stable asset id. We select the look whose thumbnail
# URL contains this string.
# To change looks: run probe_looks.py, open looks_gallery.html, and copy the
# talking_photo id (or thumbnail asset id) of the look you want.
AVATAR_LOOK_MATCH = os.environ.get(
    "HEYGEN_AVATAR_LOOK_MATCH", _AVATAR_DEFAULTS["look_match"]
)
# Optional human-readable look label used inside the avatar group's detail grid.
AVATAR_LOOK_NAME = os.environ.get("HEYGEN_AVATAR_LOOK_NAME", _AVATAR_DEFAULTS["look_name"])
# Fallback if the asset match isn't found: pick a look by position (0-based).
AVATAR_LOOK_INDEX = int(os.environ.get("HEYGEN_AVATAR_LOOK_INDEX", _AVATAR_DEFAULTS["look_index"]))

# Script source. HeyGen offers a radio to use the deck's speaker notes.
SCRIPT_OPTION_LABEL = os.environ.get(
    "HEYGEN_SCRIPT_OPTION", "Use speaker notes as your script"
)
# On the PPT/PDF config screen: "Import slide content as editable elements".
IMPORT_EDITABLE_SLIDE_CONTENT = os.environ.get("HEYGEN_IMPORT_EDITABLE", "1") != "0"

# --- Voice settings (applied in the editor after "Create Video") ------------
# After Create Video, the editor opens at /create-v4/<id>?panel=scene. We open
# the voice panel and set the engine + model, then apply to all scenes.
SET_VOICE = os.environ.get("HEYGEN_SET_VOICE", "1") != "0"
VOICE_ENGINE = os.environ.get("HEYGEN_VOICE_ENGINE", "Fish")   # Auto -> Fish
VOICE_MODEL = os.environ.get("HEYGEN_VOICE_MODEL", "s2-pro")    # model
APPLY_TO_ALL_SCENES = os.environ.get("HEYGEN_APPLY_ALL_SCENES", "1") != "0"
# In first-slide-avatar mode, non-avatar scenes can keep HeyGen's random voice.
# Select this voice on scene 2, set speed, then update default settings so the
# remaining non-avatar scenes inherit it.
SET_DEFAULT_SCENE_VOICE = os.environ.get("HEYGEN_SET_DEFAULT_SCENE_VOICE", "1") != "0"
DEFAULT_SCENE_VOICE = os.environ.get(
    "HEYGEN_DEFAULT_SCENE_VOICE", _AVATAR_DEFAULTS["default_scene_voice"]
)
DEFAULT_SCENE_VOICE_SPEED = float(os.environ.get("HEYGEN_DEFAULT_SCENE_VOICE_SPEED", "1"))

# --- Motion Engine (per-scene setting on the scene/Avatar&Voice panel) -------
# There is NO "apply to all scenes" for Motion Engine, so we loop every scene
# and set it. Menu options: Avatar V / Avatar IV / Avatar III.
SET_MOTION = os.environ.get("HEYGEN_SET_MOTION", "1") != "0"
MOTION_ENGINE = os.environ.get("HEYGEN_MOTION_ENGINE", "Avatar III")

# --- Avatar tile size (Image panel numeric W/H fields) -----------------------
# Selecting the avatar layer opens Image > Position & Size with numeric W/H
# inputs. We set both to TILE_SIZE_PX (setting size auto-sets radius max=size/2).
# The avatar is picked from the layer list by checking W < 1000 (vs 1920 slide).
SET_TILE_SIZE = os.environ.get("HEYGEN_SET_TILE_SIZE", "1") != "0"
TILE_SIZE_PX = int(os.environ.get("HEYGEN_TILE_SIZE_PX", "210"))   # W and H
# Also set the avatar position (X, Y) in the Image panel. Desired bottom-right
# placement for a 210x210 avatar. The Streamlit UI can override these per
# course via its Avatar position setting.
SET_POSITION = os.environ.get("HEYGEN_SET_POSITION", "1") != "0"
AVATAR_X = int(os.environ.get("HEYGEN_AVATAR_X", "1815"))
AVATAR_Y = int(os.environ.get("HEYGEN_AVATAR_Y", "975"))
# Loop every scene and size each avatar (reliable). Set "1" to instead size
# scene 1 once and click "Apply to all" (only if that button is present).
APPLY_SIZE_TO_ALL = os.environ.get("HEYGEN_APPLY_SIZE_TO_ALL", "0") != "0"
# Avatar placement policy in the HeyGen editor.
#   all   -> keep the selected avatar on every imported scene
#   first -> create without an avatar, then add/size it only on editor scene 1
AVATAR_SCENES = os.environ.get("HEYGEN_AVATAR_SCENES", "all").strip().lower()

# --- Avatar radius --------------------------------------------------------
# Setting the tile size (W/H = 210) auto-sets radius to size/2 (=105), so the
# explicit radius step is disabled by default. Set "1" to re-enable it.
SET_RADIUS = os.environ.get("HEYGEN_SET_RADIUS", "0") != "0"
RADIUS_PX = int(os.environ.get("HEYGEN_RADIUS_PX", "105"))

# Reuse an existing tab already on the HeyGen domain instead of opening a new
# one. Set to "0" to always open a fresh tab.
REUSE_EXISTING_TAB = os.environ.get("HEYGEN_REUSE_TAB", "1") != "0"

# Open each deck in its OWN new tab (recommended for batch runs). Set "0" to
# reuse one tab.
NEW_TAB_PER_JOB = os.environ.get("HEYGEN_NEW_TAB_PER_JOB", "1") != "0"
# Close tabs created by the automation after each job. Keep this on for
# Autopilot/batches; HeyGen editor tabs are heavy and will otherwise accumulate
# memory quickly. Set "0" if you need to inspect every completed editor tab.
CLOSE_TABS_AFTER_JOB = os.environ.get("HEYGEN_CLOSE_TABS_AFTER_JOB", "1") != "0"
# Legacy compatibility flag used only by manual probe scripts. The production
# Streamlit automation never calls bring_to_front; jobs must not interrupt the
# user's work in another application.
FOCUS_TABS_DURING_JOB = os.environ.get("HEYGEN_FOCUS_TABS_DURING_JOB", "0") != "0"

# Process multiple decks CONCURRENTLY, each in its own tab (own CDP connection
# to the same Chrome). Set "0" to process one at a time.
PARALLEL_JOBS = os.environ.get("HEYGEN_PARALLEL", "1") != "0"
# Max simultaneous tabs. Keep modest to avoid overloading upload/render or
# tripping rate limits.
MAX_PARALLEL = int(os.environ.get("HEYGEN_MAX_PARALLEL", "3"))
# Seconds to wait between launching each automation tab inside a parallel
# batch. This does not lower the maximum number of simultaneous tabs; it only
# staggers their startup so uploads/editor loads don't all hit HeyGen at once.
TAB_OPEN_DELAY_SECONDS = float(os.environ.get("HEYGEN_TAB_OPEN_DELAY_SECONDS", "0"))

# --- Generate / submit the render job ----------------------------------------
# After all edits, click Generate -> set resolution -> pick destination folder
# -> Confirm -> Submit.
SUBMIT_JOB = os.environ.get("HEYGEN_SUBMIT", "1") != "0"
# dry-run does everything EXCEPT the final Submit click (no job/credits).
# Now defaults to ACTUALLY submitting; set HEYGEN_SUBMIT_DRY_RUN=1 to dry-run.
SUBMIT_DRY_RUN = os.environ.get("HEYGEN_SUBMIT_DRY_RUN", "0") != "0"
RESOLUTION = os.environ.get("HEYGEN_RESOLUTION", "4k")
# Destination folder path under "My Projects", expanded/selected segment by
# segment in HeyGen's "Save to" folder tree (see _step_generate). "arjun" is
# the fixed root; everything after it is configurable — via the Streamlit UI
# ("Destination path (under arjun)", slash-separated, e.g. "ccfa/s8") or by
# overriding this env var directly (comma-separated, full path incl. "arjun").
DEST_FOLDERS = [s.strip() for s in os.environ.get(
    "HEYGEN_DEST_FOLDERS", "arjun,ccfa,s8").split(",") if s.strip()]

# Generous default so slow uploads / network don't trip the run.
STEP_TIMEOUT_MS = int(os.environ.get("HEYGEN_STEP_TIMEOUT_MS", "60000"))

# Editor steps use short, complete retries. A job may submit only after every
# configured editor step succeeds; a failed final attempt fails the whole job.
EDITOR_STEP_ATTEMPTS = int(os.environ.get("HEYGEN_EDITOR_STEP_ATTEMPTS", "2"))
EDITOR_STEP_TIMEOUT_MS = int(os.environ.get("HEYGEN_EDITOR_STEP_TIMEOUT_MS", "15000"))
DRAFT_LOADING_TIMEOUT_MS = int(os.environ.get("HEYGEN_DRAFT_LOADING_TIMEOUT_MS", "20000"))
EDITOR_SHELL_TIMEOUT_MS = int(os.environ.get("HEYGEN_EDITOR_SHELL_TIMEOUT_MS", "45000"))
EDITOR_AVATAR_TIMEOUT_MS = int(os.environ.get("HEYGEN_EDITOR_AVATAR_TIMEOUT_MS", "30000"))

# --- Logging -----------------------------------------------------------------
# All step messages go to a ROTATING file so repeated batch runs don't bloat a
# single file (or the Streamlit console) and slow things down. The live per-deck
# view in the UI is driven separately by the on_status callback, so console
# logging defaults to WARNING-and-up to keep stdout quiet during long runs.
LOG_DIR = os.environ.get(
    "HEYGEN_LOG_DIR", os.path.join(os.path.dirname(__file__), "logs"))
LOG_FILE = os.environ.get("HEYGEN_LOG_FILE", "heygen_agent.log")
LOG_LEVEL = os.environ.get("HEYGEN_LOG_LEVEL", "INFO")           # file level
# Single capped file measured in LINES: once it grows past LOG_MAX_LINES the
# OLDEST lines are dropped in place. Keep enough history for a complete batch
# plus structured diagnostics and its final success-rate summary.
LOG_MAX_LINES = int(os.environ.get("HEYGEN_LOG_MAX_LINES", "5000"))
# Console handler: on by default but only WARNING+ (set to INFO for verbose CLI
# runs; the file always has the full INFO stream). Set to "0" to silence stdout.
LOG_TO_CONSOLE = os.environ.get("HEYGEN_LOG_TO_CONSOLE", "1") != "0"
LOG_CONSOLE_LEVEL = os.environ.get("HEYGEN_LOG_CONSOLE_LEVEL", "WARNING")
