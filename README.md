# HeyGen PPT → Video Agent

Automates HeyGen's [ppt-to-video](https://app.heygen.com/avatar/ppt-to-video)
form. Pick one or more `.pptx` files from a course folder in a small Streamlit
UI; the agent drives your **already-open, logged-in Chrome** (via remote
debugging) to upload each deck, attach your avatar, set the script source to
the deck's speaker notes, configure the editor, and submit the render.

Because it reuses your real browser session over the Chrome DevTools Protocol,
there's no separate login and no headless/unauthenticated browser.

## What each run does

1. Upload the selected `.pptx`.
2. Add avatar `a2_i47owigjmvx2` ("arjun vaid").
3. Use the deck's speaker notes as the script.
4. Create the video, then set voice, motion engine, avatar size/position,
   resolution, and destination folder.
5. Submit the render job, unless dry-run mode is enabled.

## Setup

```bash
cd ~/Claude/Projects/heygen_agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium   # only needed for the Playwright driver libs
```

## Start Chrome in debug mode (once)

Start a dedicated Chrome session for this agent:

```bash
scripts/launch-heygen-chrome.sh
```

Log into HeyGen in that window. Leave it open. The launcher uses a separate
Chrome profile at `~/heygen-agent-chrome-profile` and the same CDP environment
names that this app reads (`HEYGEN_CDP_PORT` / `HEYGEN_CDP_URL`), so it will
not inherit another browser-agent project's `CDP_PORT` setting. It also disables
Chrome's background timer, occlusion, and renderer throttling so parallel editor
tabs continue processing while they are not foregrounded.

To run on a non-default port:

```bash
scripts/launch-heygen-chrome.sh --port 9333
HEYGEN_CDP_PORT=9333 streamlit run app.py
```

## Run the UI

```bash
streamlit run app.py
```

Use the sidebar to load or create courses. Once a course has been loaded, use
**Switch course** to jump back to any remembered course immediately. Tick the
decks you want, then hit **Process**. Status streams live per file.

For paced batches, enable **Autopilot** before processing. It caps the run at
the requested lecture count, spaces each start by the configured interval, and
saves each result immediately so successful lectures are marked done as soon as
HeyGen submission completes. With **Process in parallel** enabled, Autopilot
uses one continuously refilled queue up to the configured simultaneous-tab
count when the interval is zero. If an interval is configured, it keeps paced
batches. With parallel processing disabled, Autopilot runs one lecture at a
time.

Lectures already marked submitted are protected from accidental reruns: select
all leaves them unchecked, their deck checkboxes are disabled, and the run step
filters them out again before sending anything to HeyGen.

Job tabs are closed automatically by default after success or failure to keep
Chrome memory under control during batches and Autopilot. Use **Close job tabs**
in the sidebar to leave editor tabs open when you intentionally want to inspect
them.

**Simultaneous tabs** controls how many decks can run at the same time. Use
**Seconds between opening tabs** to stagger the start of each tab inside a
parallel batch without lowering that simultaneous-tab limit. The default can
also be set with `HEYGEN_TAB_OPEN_DELAY_SECONDS`.

Automation tabs no longer force themselves to the foreground by default, so you
can keep working in another tab/window while Autopilot runs. Use **Focus
automation tabs** in the sidebar when you want to watch the browser or if
HeyGen dropdowns/folder pickers become flaky in background tabs.

## Courses and saved settings

Each course is a directory containing `.pptx` files. The UI remembers loaded
courses in the sidebar. The **Create a new course** form creates the directory
if needed and loads it immediately, and the **Switch course** dropdown brings
old courses back without retyping paths. The new-course form asks for that
course's destination, resolution, avatar position, parallelism, submit mode,
and recursive search before loading it; those values are saved only to the new
course and do not copy the course you were just viewing.

Course progress and render settings are saved inside that course directory as
`.heygen_progress.json`. That means destination path, resolution, avatar
position, parallelism, tab-open delay, dry-run, and recursive search are
restored when you switch back to a course and travel with the course folder if
you move it.

## Command line (no UI)

```bash
python heygen_automation.py /path/to/deck1.pptx /path/to/deck2.pptx
```

## Configuration

All settings live in `config.py`, can be overridden with environment variables,
and can also be read from a local `.env` file. Start from the example:

```bash
cp .env.example .env
```

The main setting you will usually change per presentation is:

| Variable | Example | Purpose |
| --- | --- | --- |
| `HEYGEN_AVATAR_PROFILE` | `vivian` / `arjun` | Pick the avatar preset. `viviana` is accepted as an alias for `vivian`. |
| `HEYGEN_AVATAR_SCENES` | `first` | `first` uses the optimized scene-1 avatar workflow; `all` uses the import-page avatar flow. |
| `HEYGEN_IMPORT_EDITABLE` | `0` | Disable "Import slide content as editable elements". |
| `HEYGEN_DEFAULT_SCENE_VOICE` | `VA_VOICE.mp4` | Voice applied from slide 2 to the non-avatar slides. |
| `HEYGEN_DEFAULT_SCENE_VOICE_SPEED` | `1` | Speed to set before clicking "Update default settings". |
| `HEYGEN_SUBMIT_DRY_RUN` | `1` | `1` stops before final Submit; set `0` only for real renders. |
| `HEYGEN_DEST_FOLDERS` | `arjun,ccfa,s8` | HeyGen destination folder path. |

Low-level avatar overrides are still available when a preset is not enough:
`HEYGEN_AVATAR_NAME`, `HEYGEN_AVATAR_LOOK_MATCH`, `HEYGEN_AVATAR_LOOK_NAME`,
and `HEYGEN_AVATAR_LOOK_INDEX`.

## When selectors break

HeyGen's DOM isn't a public API and changes over time. Every step in
`heygen_automation.py` tries several locators and falls back gracefully. If a
step fails, open the form, inspect the element, and adjust the candidate
locator list in the matching `_step_*` function — they're grouped and
commented per step. The avatar step in particular (`_step_avatar`) is the most
likely to need a tweak; add the right `data-*` attribute or class to
`id_candidates`.
