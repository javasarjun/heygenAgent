# HeyGen PPT → Video Agent

Automates HeyGen's [ppt-to-video](https://app.heygen.com/avatar/ppt-to-video)
form. Pick one or more `.pptx` files from a course folder in a small Streamlit
UI; the agent drives your **already-open, logged-in Chrome** (via remote
debugging) to upload each deck, attach your avatar, set the script source to
the deck's speaker notes, configure the editor, and submit the render. The UI
can also open a configured HeyGen Projects folder and publish every existing
Draft found there.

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

### Publish drafts already in HeyGen

Set **HeyGen drafts folder URL** in the course settings, then use **Publish all
current drafts** near the top of the main page. The agent traverses the complete
virtualized Draft grid, takes one fixed snapshot of
that Projects folder, opens only cards whose current status is **Draft**, sets
the course resolution, and clicks Submit sequentially. It does not run an
infinite monitor, and it never retries a draft after Submit was clicked.

The normal **Actually submit** toggle also protects this workflow. Turn it off
to open/configure each draft without clicking Submit. The supplied standalone
script's folder is the default; changing the URL is saved per course.

### Verify local submitted status

Use **Check submitted decks against HeyGen** before trusting the green local
submitted count. This read-only audit opens the configured course folder,
clears status filters, incrementally scrolls the folder's virtualized grid, and
collects the canonical title from each ProjectCard link's `aria-label`. Results
distinguish projects that are present, still Draft, failed, ambiguous, or
clearly missing.

The app only enables **Reset clearly missing decks to pending** after the
folder DOM reaches a stable bottom with HeyGen's visible **You've reached the
end** marker. An incomplete check never marks anything missing, and neither does a complete check
where none of the submitted filenames match (a strong signal that the wrong
folder URL was configured). A matching Draft should be published with the
action above, not uploaded again.

### Complete a course until verified

Use **Submit and verify all course decks** for a closed-loop course run. It
starts with the current progress file (for example, 150/350 submitted), queues
only the remaining decks, and returns every recoverable pre-Submit failure to
the queue until the local count reaches the full course total. Speaker-note
failures stop with a clear action item instead of retrying forever.

Only after every local PPTX is submitted does the workflow scan the complete
configured HeyGen folder. Exact missing decks are reset to pending, uploaded
through the normal PPT pipeline, and validated again. A failure after a Submit
click is reconciled against HeyGen instead of being blindly retried. Existing
Draft publishing remains a separate action and is never called by course
completion.

For paced batches, enable **Autopilot** before processing. It caps the run at
the requested lecture count, spaces each start by the configured interval, and
saves each result immediately so successful lectures are marked done as soon as
HeyGen submission completes. With **Process in parallel** enabled, Autopilot
uses one continuously refilled queue up to the configured simultaneous-tab
count when the interval is zero. If an interval is configured, it keeps paced
batches. After every complete round, all recoverable failures become the next
round together; Autopilot never interrupts the current round to focus on one
failed deck. With parallel processing disabled, each round runs one lecture at
a time. Once the whole course reaches 100% submitted, Autopilot automatically
runs the course-folder DOM reconciliation and re-uploads proven-missing decks.
Post-Submit uncertainty is reconciled rather than blindly retried.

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
position, HeyGen drafts folder URL, parallelism, tab-open delay, dry-run, and
recursive search are restored when you switch back to a course and travel with
the course folder if you move it.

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
| `HEYGEN_PUBLISH_FOLDER_URL` | `https://app.heygen.com/projects?folder=…` | Default Projects folder scanned for existing Drafts. |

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
