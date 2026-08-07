# AGENTS.md — heygen_agent harness notes

Context and hard-won knowledge for this project so future sessions don't have
to rediscover it. Read this first before changing the automation.

## What this project does

Automates HeyGen's ppt-to-video form (https://app.heygen.com/avatar/ppt-to-video)
by driving the user's **already-running, logged-in Chrome** over the Chrome
DevTools Protocol (CDP). A Streamlit UI lists `.pptx` files from a course dir
and submits selected ones. Per deck, the flow is:

1. Upload the presentation.
2. Add avatar → select the user's avatar ("arjun vaid"), specific look.
3. Set script option to "Use speaker notes as your script".
4. Click "Create Video".
5. In the editor: set voice (engine + model, applied to all scenes), motion
   engine (per scene), avatar tile size + position (per scene).
6. Generate → set resolution → pick destination folder → Confirm → Submit.

The pipeline has grown well past the original 4 steps (see "Pipeline / step
order" below) — the list above is the original happy-path summary, kept for
orientation; treat the `run_job()` step order as the source of truth.

## File inventory

Core app/runtime:

| File | Purpose |
| --- | --- |
| `app.py` | Streamlit UI, `layout="wide"`. **Sidebar**: course picker (recent-courses dropdown, directory input, "+ Create a new course" form, collapsed "App config") and, once a course is loaded, its "⚙️ Course settings" (destination path, resolution, parallel/workers, dry-run, recursive — auto-saved per course). **Main area**: stats row (`st.metric` × 4: total/submitted/remaining/failed) + progress bar, the deck picker (grouped by section, ✅/⚠️ status badges, "select whole section", per-deck "Mark done"/"Unmark"), the run button, and results. See "Course loading / progress tracking" for the sidebar's load-gate mechanics. Entry: `streamlit run app.py`. |
| `heygen_automation.py` | Core CDP automation (~1300 lines). Public entry `process_files()` → `_process_parallel()` / `_process_sequential()` → `_run_deck_isolated()` (parallel) or `_get_heygen_page()` (sequential) → `run_job()` → the `_step_*` pipeline. See "Pipeline / step order" and "Codebase map" below. |
| `heygen_publish.py` | One-pass publisher for Draft cards already inside a HeyGen Projects folder. `publish_folder_drafts()` opens a background CDP tab, incrementally traverses the complete virtualized grid, snapshots exact `Draft` cards, opens each editor sequentially, sets the configured resolution, and clicks Submit unless dry-run is on. It intentionally does not poll forever or retry after Submit. The Streamlit action and folder URL are configured per course. |
| `heygen_recovery.py` | Closed-loop course completion and upload reconciliation. `complete_course_until_verified()` retries every recoverable non-submitted deck until the local course reaches total submitted, then calls `recover_missing_uploads()` to run a proven-complete HeyGen folder audit and re-upload exact missing files. Post-Submit uncertainty is reconciled rather than blindly retried. It never calls the separate Draft publisher. |
| `config.py` | All settings, every one env-overridable (`HEYGEN_*`). Single source of truth for CDP endpoint, avatar identity, voice/motion/size/position targets, parallelism, submit/dry-run, logging. Read at import time by `app.py` and mutated at runtime by the UI before calling `process_files`. |
| `progress.py` | Per-course submission-progress AND per-course submit/render settings, both in `.heygen_progress.json` written INSIDE the course dir. `load_progress`/`save_progress`, `rel_key` (portable POSIX-relative deck key), `get_status`/`set_status`/`mark_submitted`/`mark_failed`/`unmark`, `summary` (submitted/total counts), `get_settings`/`set_settings`/`DEFAULT_SETTINGS` (destination path, resolution, parallel/workers, dry-run, recursive — see "Course loading / progress tracking"). Used by `app.py`'s Load-course flow, the "+ Create a new course" form, the Submit/render controls, and the run-results handler. |
| `app_state.py` | Persistent APP-level settings — NOT per-course (that's `progress.py`). Remembers `last_course_dir`, a capped/deduped `recent_course_dirs` list, and optional `course_names` labels in `.heygen_app_state.json` next to `app.py`, so a Streamlit restart (which wipes `st.session_state`) doesn't reset the course picker to empty. `load`/`remember_course`/`forget_course`/`display_name`. See "Course loading / progress tracking" below. |
| `logging_setup.py` | `get_logger()` / `log_path()`. One process-wide rotating, line-capped log file (`config.LOG_DIR/LOG_FILE`, default 500 lines) so parallel runs don't spam stdout or grow unbounded. Console handler defaults to WARNING+; the file gets full INFO. Replaced per-line `print(..., flush=True)` calls that slowed parallel runs. |
| `inspect_selectors.py` | Manual DOM inspector: you drive the browser, it dumps interactive elements on Enter. Home of `_urls_to_try` (IPv4-first CDP URL candidates) and `COLLECT_JS`/`render_txt`, both imported by most probes. |
| `README.md` | User-facing setup/run instructions. |
| `requirements.txt` | Python deps (Playwright, Streamlit, etc.). |
| `.gitignore` | Excludes `venv/`, `logs/`, `selectors_dump/`, etc. |

Probe scripts (`probe_*.py`) — throwaway/reusable DOM-discovery tools, run manually with `python probe_X.py`, never wired into `app.py`. None of them submit a job unless noted. Kept because re-running a targeted probe is much faster than re-running the whole pipeline when a selector breaks:

| File | Purpose |
| --- | --- |
| `auto_probe.py` | Self-driving: uploads a deck + auto-captures after-upload / avatar-picker screens. |
| `probe_looks.py` | Enumerates the avatar group's "looks" (drives upload → Add avatar → search → dump `LookThumbnail`s), writes `looks_gallery.html` so the user can pick a look by index → feeds `config.AVATAR_LOOK_MATCH`. |
| `probe_avatar_el.py` | Timed capture: identifies the avatar's DOM element on the canvas via `elementsFromPoint` at the react-moveable control box center, so clicks target the avatar and not the underlying slide image. |
| `probe_handles.py` | Timed capture of the react-moveable resize handles + "N x N" dimension readout (early/abandoned drag-resize investigation; see Step 6a-OLD). |
| `probe_image.py` | Probes the "Image · Position & Size" panel (X/Y/rotation/W/H numeric inputs) that opens when the avatar is selected; also tests opening it directly via `?panel=scene&detailMenu=imageDetail`. |
| `probe_layer.py` | Probes the layer panel (`?panel=layer`) to find a reliable way to select the avatar (clicking the canvas directly is flaky). |
| `probe_layerbtn.py` | Observes what the Layers toolbar button (`data-test-id="layer-menu-button"`) actually does (opens the layer list vs. a dropdown). |
| `probe_size.py` | Interactive: probes the avatar tile-size control revealed on canvas selection (precursor to the numeric W/H approach). |
| `probe_size_experiment.py` | Investigates the aspect-lock behavior of the W/H fields (why typing W collapses H) — led to the drag-resize final approach. |
| `probe_size_test.py` | Fast test harness that calls the REAL `_step_size` code path against an already-open editor tab and, on failure, runs per-layer diagnostics. Writes `selectors_dump/size_test.log`. |
| `probe_motion.py` | Probes the Motion Engine menu (button `aria-haspopup="menu"`) and its options. |
| `probe_radius.py` | Interactive: probes the Radius slider/number-box control (disabled step by default; kept for `HEYGEN_SET_RADIUS=1`). |
| `probe_voice.py` | Interactive, you drive: probes the editor's Voice Settings panel (engine dropdown, model dropdown, "Apply to all scenes"). Lists open tabs and lets you pick the editor tab. |
| `probe_folders.py` | Dumps the destination folder picker (`FolderRow` entries) in the Generate dialog, no submit. |
| `probe_folders2.py` | Follow-up: clicks a folder row's inner controls to find the expand/chevron affordance. |
| `probe_generate.py` | Captures the full Generate/Submit dialog DOM (resolution + folder selectors) without submitting; writes to `selectors_dump/<ts>_generate/`. |
| `probe_generate_test.py` | Fast test of the real Generate/Submit step against an open editor tab; respects `config.SUBMIT_DRY_RUN` (stops before the final Submit unless dry-run is off). Writes `selectors_dump/generate_test.log`. |
| `probe_record.py` | Installs a click recorder (persisted in `localStorage`) in the editor tab that logs every click's element (tag/`data-pacific-component`/`data-test-id`/text/aria-label) + resulting URL as the user manually performs a flow — used to reverse-engineer buggy UI sequences (e.g. the layer-panel priming trick in Step 6a-OLD). |

Generated / runtime directories (not source, gitignored):

| Path | Purpose |
| --- | --- |
| `selectors_dump/` | Timestamped DOM dumps from the probes; `failures/` gets screenshot+HTML+step-log on any `run_job` exception (`_dump_failure`). |
| `logs/` | Rotating `heygen_agent.log` written by `logging_setup.py`. |
| `.heygen_app_state.json` | Written by `app_state.py` next to `app.py` — last/recent course directories, so restarting Streamlit doesn't reset the course picker. |
| `venv/` | Local virtualenv (per README setup). |
| `__pycache__/` | Python bytecode cache. |

## Pipeline / step order

`run_job(page, pptx_path, on_status)` in `heygen_automation.py` runs these
`_step_*` functions in order, appending human-readable messages to a `steps`
list (returned in `JobResult.steps`, and dumped on failure):

1. `_step_upload` — set the hidden file input.
2. `_step_avatar` — open "Add avatar", search, click the matching look.
3. `_step_script_option` — click "Use speaker notes as your script".
4. `_step_create` — click "Create Video"; handles the intermittent missing-fonts
   interstitial (`_handle_missing_fonts`) before returning.
5. `_step_voice` — navigate to `?panel=scene&subPanel=voice`, set engine (Fish)
   + model (s2-pro), "Apply to all scenes". Re-checks for the missing-fonts
   dialog since it can appear late.
6. `_step_motion` — loop `[data-scene-item="true"]` scenes, set Motion Engine
   ("Avatar III") per scene (no apply-to-all exists for this control).
7. `_step_size` — loop scenes; per scene, open the avatar's Image/layer dialog
   (`_open_avatar_dialog`) and drag-resize (`_drag_resize_avatar`) to
   `TILE_SIZE_PX`, then set X/Y via `_fill_field`. (Setting size auto-sets
   radius = size/2, so `_step_radius` is skipped by default — see
   `config.SET_RADIUS`.)
8. `_step_generate` — click Generate, set resolution, expand the destination
   folder tree (`_expand`/`_row`/`_vis` helpers), Confirm, then Submit (unless
   `config.SUBMIT_DRY_RUN`).

Any exception anywhere in this chain is caught by `run_job`, which calls
`_dump_failure` (screenshot + HTML + steps-so-far to
`selectors_dump/failures/`) and returns a failed `JobResult` — it does not
raise, so one bad deck doesn't kill a batch.

`process_files(paths, on_status, parallel, max_workers)` is the only function
`app.py` calls. It dispatches to:
- `_process_parallel` — `ThreadPoolExecutor(max_workers)`, each worker calls
  `_run_deck_isolated` (own `connect_over_cdp` + own new tab; sync Playwright
  objects aren't thread-safe so nothing is shared across threads). Status
  messages are funneled through a `queue.Queue` and drained/replayed on the
  calling thread (`drain()`) so Streamlit widgets are only ever touched from
  the main thread.
- `_process_sequential` — one `connect_over_cdp`, loops decks via
  `_get_heygen_page` (new tab per deck if `config.NEW_TAB_PER_JOB`, else
  reuses/resets one tab).

Results come back as `List[JobResult]` in input order regardless of path.

### Existing-draft publishing workflow

This is separate from the PPT upload pipeline above. The main page's
**Publish existing HeyGen drafts** action calls
`heygen_publish.publish_folder_drafts()` with the course's saved
`publish_folder_url`, resolution, and submit/dry-run setting. It takes a single
complete virtual-grid snapshot of `[data-pacific-component="ProjectCard"]` cards that contain an exact
`Draft` label, then processes those editor URLs sequentially:

1. Open the draft editor and wait for an enabled Generate button.
2. Open Generate and set the course resolution using the core automation's
   proven resolution selector.
3. In dry-run mode, stop before Submit and close the modal.
4. Otherwise click Submit once and report the result. Never automatically retry
   after that click; a timeout could still represent an accepted render.

The default folder came from `open_heygen_convert_to_published.py` and can be
overridden with `HEYGEN_PUBLISH_FOLDER_URL` or the per-course sidebar setting.
The workflow uses one background tab and respects `CLOSE_TABS_AFTER_JOB`.

### Submitted-status reconciliation

The main page's **Verify submitted decks in HeyGen** action is read-only. It
calls `scan_course_folder_dom()` to open the configured course folder, clear
status filters, and incrementally scroll the virtualized grid. Every mounted
ProjectCard's `a[aria-label][href*="/create-v4/"]` is accumulated until the
stable bottom and visible "You've reached the end" marker are both observed.
It then calls `audit_submitted_decks()` to compare exact normalized HeyGen title
aliases. Exact conservative matches are used;
punctuation, underscores, case, accents, and `.pptx` are normalized, but fuzzy
matches are not accepted.

Audit results are `verified`, `draft`, `failed`, `missing`, `ambiguous`, or
`unverified`. `missing` is only possible when the folder DOM reached the end
marker AND at least one submitted filename matched a project in the folder
(the folder-identity anchor). The UI only
enables resetting those clearly missing keys to pending; Draft matches are
never reset because that would cause a duplicate upload. If the debug Chrome
is signed out of HeyGen, the scanner raises a clear login error instead of
reporting zero cards.

### Closed-loop course completion

The main page's **Complete course until verified** action calls
`heygen_recovery.complete_course_until_verified()`. It ignores the manual deck
selection and operates on the complete loaded course: already-submitted keys
are skipped, every other valid PPTX is processed, and recoverable failures are
placed back into the queue. The HeyGen folder audit is gated until every local
key is `submitted`. It then resets only proven `missing` keys, uploads those
files through `heygen_automation.process_files()`, and performs a final full
folder audit. A failure after the explicit `clicking Submit` marker is scanned
for repeatedly and is never blindly retried. Speaker-note failures and
persistent post-Submit ambiguity stop as explicit blocked items.

This workflow does **not** call `publish_folder_drafts()`; Draft publishing
remains a separate user action.

Autopilot uses the same completion semantics for its selected queue but keeps
round boundaries: it processes every path in the current round, saves successes
immediately, then constructs the next round from all recoverable failures in
their original order. It never pauses the round to retry one deck. If the queue
completion brings the entire loaded course to 100% submitted, Autopilot calls
`recover_missing_uploads()` for the final folder-DOM reconciliation. If other
course decks remain pending, it reports that reconciliation is deferred.

## Course loading / progress tracking

`app.py` no longer scans the course directory unconditionally. The flow is
now: enter a course dir (in the **sidebar**) → click **"📂 Load course"** →
the main-area stats/deck list/submit controls appear (gated by
`st.session_state.course_loaded` + `loaded_dir` matching the current
`dir_path`; changing the dir text without reloading shows a "directory
changed" warning instead of stale decks).

**Sidebar vs. main area** (redesigned from an earlier single-column layout):
the ENTIRE course-picker + load-gate + "⚙️ Course settings" block lives inside
one `with st.sidebar:` context manager in `app.py`. This is purely a
rendering-target choice — `with` blocks don't create a new Python scope, so
`dir_path`, `data`, `recursive`, `parallel`, `max_workers`, `resolution`,
etc. are all ordinary script-level variables still readable by the main-area
code below the `with` block. Same for control flow: the `st.stop()` calls for
"directory not found" / "no course loaded yet" still halt the WHOLE script
(not just the sidebar) exactly as before — `st.stop()` isn't scoped to
whichever container it's called from. The main area (stats row via
`st.metric` × 4 — total/submitted/remaining/failed — deck picker, run button,
results) only ever renders once a course has successfully passed the
sidebar's load-gate.

- Loading scans `*.pptx` (recursive or not, per the "Search subfolders"
  checkbox) and calls `progress.load_progress(dir_path)`, which reads (or
  creates the skeleton for) `<course_dir>/.heygen_progress.json` — **the file
  lives inside the course folder itself**, not the project folder, so it
  travels with the course if moved/renamed/shared. Deliberate choice (see
  chat history): keeps progress self-contained per course rather than a
  central store keyed by path.
- Deck keys are `progress.rel_key(course_dir, pptx_path)` — the path relative
  to the course dir with POSIX slashes (portable across OSes), e.g.
  `"section1/lecture1.pptx"`.
- Each deck's status is `"pending"` (default, no entry), `"submitted"`, or
  `"failed"`, plus `source` (`"auto"` = a real `run_job` result, `"manual"` =
  user clicked the button), a timestamp, and a message.
- **Manual marking**: every deck row has a "Mark done" / "Unmark" button
  (`progress.mark_submitted(..., source="manual")` / `progress.unmark(...)`)
  for decks rendered outside this tool, or ones you want to skip/force-hide
  from "still needs doing". Writes to disk immediately (atomic tmp-file +
  `Path.replace`) and calls `st.rerun()` so the badge updates in the same
  click.
- **Automatic marking**: after `process_files()` returns, `app.py` loops
  `results` and calls `progress.mark_submitted(..., source="auto")` /
  `progress.mark_failed(..., source="auto")` per deck, keyed by
  `r.pptx` (an absolute path — `rel_key` re-derives the relative key from it).
  This only updates `st.session_state.progress` in memory + on disk; the
  deck-list badges rendered earlier in that same script pass are already
  drawn, so they visually refresh on the user's *next* interaction (Streamlit
  reruns top-to-bottom on every widget event) — a caption after the Results
  section says so explicitly rather than forcing an extra `st.rerun()` there
  (which would need `results` stashed in session_state to survive the rerun;
  not done — deemed not worth the complexity).
- Counters: `progress.summary(data, keys)` returns `(submitted_count,
  total_count)` for a given key list — used for the overall course progress
  bar (`st.progress(...)`, "X/Y decks loaded to HeyGen") and per-section
  counts in each section's expander header.
- A stale/corrupt JSON is never fatal: `load_progress` catches parse errors
  and falls back to an empty skeleton rather than crashing the UI (the bad
  file is left on disk; the next save overwrites it).

**Persisting the course across app restarts** (`app_state.py`): `progress.py`
tracks per-deck status, but nothing above it remembered which course dir you'd
even *pointed at* — restarting `streamlit run app.py` wiped `st.session_state`
and the "Course directory" field went back to `config.COURSE_DIR`. Fixed by a
second, separate JSON (`app_state.py`, `.heygen_app_state.json`, project-local
not course-local — this is the app remembering YOU, not course data):
- `_app_state = app_state.load()` at the top of `app.py`; the "Course
  directory" text input (`key="course_dir_input"`) defaults to
  `last_course_dir` if set, else `config.COURSE_DIR`.
- A "Recent courses" selectbox appears in Settings when there's history
  (`recent_course_dirs`, deduped/most-recent-first/capped at 8); picking one
  sets `st.session_state["course_dir_input"]` via `_apply_recent_pick`
  (an `on_change` callback — has to run BEFORE the text_input widget reads its
  keyed session_state value on the same rerun, which `on_change` guarantees).
- **Auto-load on session start**: if `"course_loaded" not in st.session_state`
  (i.e. this is a fresh browser tab / just-restarted process) and the current
  `dir_path` is valid, `app.py` calls the same `_do_load()` the button uses —
  no click required. The button still exists for explicitly re-scanning
  (picking up new files) or switching courses.
- Every successful load (button OR auto) calls
  `app_state.remember_course(str(path))`, which persists `last_course_dir` +
  pushes it to the front of `recent_course_dirs`.
- If the remembered `last_course_dir` no longer exists on disk (moved/deleted),
  `app.py` calls `app_state.forget_course` before showing the "Directory not
  found" error, so it won't keep trying to auto-load a dead path.

**Creating a new course** (the "🆕 Create a new course" expander, above the
Precondition banner): a small form (optional name label + directory path).
On "➕ Create & load course":
- Its logic lives in `_create_new_course`, registered via `on_click=` rather
  than an inline `if st.button(...):` — Streamlit raises
  `StreamlitAPIException` if you assign `st.session_state["course_dir_input"]`
  (a keyed widget's state) AFTER that widget has already rendered in the same
  script run, which the inline pattern would do (the "Course directory" input
  in Settings renders earlier in the script). Callbacks run BEFORE the
  rerun's script body, so writing that key from inside one is safe — this is
  the same trick `_apply_recent_pick` uses for the "Recent courses" picker.
- Creates the directory (`Path.mkdir(parents=True, exist_ok=True)`) if it
  doesn't exist yet.
- Calls `app_state.remember_course(path, name=...)` (labels it in
  `recent_course_dirs`/`course_names` if a name was given) then `_do_load`
  (the same helper the "Load course" button and startup auto-load use) —
  so a new course is immediately loaded, no second click needed.
- A brand-new course's `.heygen_progress.json` doesn't exist on disk yet
  (`load_progress` just returns an in-memory skeleton); it's written on the
  first actual save (e.g. the settings auto-save below, or marking a deck).

**Per-course submit/render settings** (`progress.get_settings`/`set_settings`,
stored under the `"settings"` key in the SAME `.heygen_progress.json` as deck
progress — so a course's destination path, resolution, parallelism, and
dry-run choice travel with it, not with the app):
- `progress.DEFAULT_SETTINGS` is the fallback for keys a course has never
  saved — derived from `config.py`'s globals (`DEST_FOLDERS`, `RESOLUTION`,
  `PARALLEL_JOBS`, `MAX_PARALLEL`, `SUBMIT_DRY_RUN`) plus `recursive: True`,
  so a fresh course behaves like the app always did until you change
  something for it.
- `app.py` reads `course_settings = progress.get_settings(data)` right after
  the deck list (`data` = `st.session_state.progress`) and uses it to default
  every Submit/render widget (destination path, resolution, "Process in
  parallel", "Simultaneous tabs", "Actually submit") AND the "Search
  subfolders" checkbox (via a cheap `progress.load_progress(dir_path)` peek
  BEFORE the course is loaded, so the checkbox default is right even on the
  very first render).
- **Auto-save, no explicit save step**: after rendering those widgets, `app.py`
  builds `_current_settings` from their current values and compares it to
  `course_settings`; if anything differs, `progress.set_settings(dir_path,
  data, **_current_settings)` writes immediately. This mirrors the "Mark
  done"/"Unmark" buttons' immediate-write pattern rather than needing a
  separate "Save settings" button.
- Switching to a different course (Load course / recent-courses picker / a
  new course) re-reads that course's own saved settings — nothing bleeds
  across courses because everything lives in each course's own JSON file.

**Gotcha found via `streamlit.testing.v1.AppTest` (see below): a keyless
widget's `value=` argument does NOT reset it on every rerun.** Passing a new
`value=` to `st.checkbox`/`st.text_input`/etc. only seeds it the FIRST time
that call site renders; after that, Streamlit's own session_state for that
widget wins on every subsequent rerun, no matter what `value=` you pass —
UNLESS the widget goes a run without rendering at all, which flushes its
state so the next render is "fresh" again. This is why the destination path /
resolution / parallel / workers / dry-run widgets correctly reset per course
with no explicit key: they live AFTER the `if loaded_dir != dir_path:
st.stop()` gate, so during the one transitional rerun where you've typed a
new course path but not yet clicked "Load course", they don't render at all
and Streamlit discards their state — the next render (after Load) is fresh
and picks up the new course's `value=`. The **"Search subfolders" checkbox is
the one exception**: it's rendered unconditionally, every run, ABOVE that
gate (its value is needed to know how to scan BEFORE a course is loaded), so
it never gets flushed between course switches and kept showing whichever
course's value you'd last interacted with. Fixed by giving it an explicit
`key="set_recursive"` and manually reseeding `st.session_state["set_recursive"]`
from the newly-selected course's peeked settings whenever `dir_path` changes,
right before the checkbox renders (setting a keyed widget's state is only
legal BEFORE that key's widget instantiates in the current run — reseeding
pre-render satisfies that). If you add more settings widgets that must render
before the load-gate, they'll need the same explicit reseed-on-dir_path-change
treatment, not just a `value=` argument.
- **How this was actually verified** (don't just reason about Streamlit
  rerun/widget-identity semantics from memory — it's easy to get backwards):
  `pip install streamlit playwright --break-system-packages`, then drive
  `app.py` with `streamlit.testing.v1.AppTest.from_file("app.py")` —
  `at.run()`, `at.text_input(key=...).set_value(...).run()`,
  `at.button`/`at.checkbox`/`at.toggle`/`at.slider`/`at.selectbox` to read/set
  widgets by label, `at.session_state[...]`, `at.exception`. Caught this exact
  bug by scripting: load course A → edit settings → switch to course B →
  assert B shows DEFAULTS not A's edits → switch back to A → assert A's edits
  survived. **Always copy the project to a scratch dir first** (or otherwise
  isolate `app_state._STATE_PATH`) before running `AppTest` — it executes
  `app.py` for real, including all its file I/O, and `app_state.py`'s
  `_STATE_PATH` is a module-level constant resolved from `app.py`'s real
  location, so an unisolated test run reads/writes the user's ACTUAL
  `.heygen_app_state.json` (this has real course paths in it once the app's
  been used — verify it's untouched after any test run).

## CRITICAL gotchas (these cost real debugging time)

1. **Connect to `127.0.0.1`, NOT `localhost`.** Chrome's `--remote-debugging-port`
   binds to IPv4 only; `localhost` often resolves to IPv6 `::1` and the CDP
   connection silently fails. `config.CDP_URL` defaults to `http://127.0.0.1:9222`.
   The probes try IPv4 first then fall back (`inspect_selectors._urls_to_try`).

2. **Never wait for `networkidle` on HeyGen.** It's a SPA with persistent
   websocket/polling traffic, so `networkidle` NEVER fires and hangs the full
   timeout (this caused a 60s failure). Use `domcontentloaded` + a short (~6s)
   best-effort `networkidle` wrapped in try/except, then wait for a specific
   element (e.g. the "Upload a Presentation" entry). See `_get_heygen_page`.

3. **Multiple ppt-to-video tabs.** The user often has several HeyGen tabs open.
   Attaching to "the first heygen tab" may grab the wrong one. `auto_probe` and
   the agent reset the chosen tab to `HEYGEN_URL` before acting.

   Batch runs open **one new tab per deck** (`config.NEW_TAB_PER_JOB`, default
   on) and leave them open after submitting. Set `HEYGEN_NEW_TAB_PER_JOB=0` to
   reuse a single tab.

   **beforeunload dialog crash (parallel):** HeyGen shows an "unsaved changes"
   (beforeunload) dialog during `page.goto` navigations. With multiple decks
   navigating at once, Playwright's default auto-dialog handling races and throws
   an uncaught `Page.handleJavaScriptDialog: No dialog is showing` ProtocolError
   that kills the Node process. A `page.on("dialog", accept)` handler is NOT
   enough — the dialog is already gone by the time `accept()` runs, so accept()
   itself throws the same race. REAL FIX: prevent the beforeunload handler from
   ever being registered — `_install_dialog_handler` injects an init script
   (`_BLOCK_BEFOREUNLOAD_JS`) that overrides `EventTarget.addEventListener` to
   drop `beforeunload` registrations, on every document, before HeyGen's scripts
   run. No dialog ever appears → no race. Installed before the first goto in both
   `_get_heygen_page` and `_run_deck_isolated`. (Worker crashes are isolated —
   each parallel deck has its own driver — so only that deck fails, not the batch.)

   **Parallel processing** (`config.PARALLEL_JOBS`, default on): decks run
   concurrently via a `ThreadPoolExecutor` (`MAX_PARALLEL`, default 3). Sync
   Playwright objects aren't thread-safe, so each worker thread makes its OWN
   `connect_over_cdp` to the same Chrome and opens its own tab
   (`_run_deck_isolated`). Status is funneled through a `queue.Queue` and
   replayed on the calling (Streamlit) thread so widget updates stay on the main
   thread — never call `st.*` from a worker thread. `process_files(paths,
   on_status, parallel, max_workers)` dispatches to `_process_parallel` or
   `_process_sequential`; results are returned in input order.

4. **Upload: set the hidden input directly.** The entry screen has a persistent
   hidden `<input type=file class=tw-hidden>` (exactly one on the entry screen).
   `input.set_input_files(path)` fires the change event React listens for and is
   more reliable than the file-chooser dance. File-chooser click is the fallback.

## Confirmed selectors (verified from live DOM dumps)

Step 1 — Upload (component `PptEntryScreen.tsx`):
- Trigger button text: **"Upload a Presentation"** (note: also a "Generate a
  Presentation" card exists — match "Upload" only).
- Real target: hidden `input[type="file"]` (one on entry screen).
- Post-upload "ready" signals: text "Script Options", button "Replace file",
  text "Add avatar".

Step 2 — Avatar (component `PPTAvatarSelector.tsx`):
- Open picker: button matching **"Add avatar"** (button reads "No Avatar / Add avatar").
- Modal heading: **"Choose Avatar"**; tabs: `role=tab` "My Avatars" (default) / "Public Avatars".
- Search: `input` with `placeholder="Search"`.
- Avatar group rows: `[data-pacific-component="AvatarGroupTableRow"]`, filter by
  name text (user's is **"arjun vaid"**, "8 looks").
- Looks within a row: `[data-pacific-component="LookThumbnail"]` (4 inline + a
  "+4" button; clicking "+4" replaces the row with a detail view).

Step 3 — Script option:
- It is a **`<button>`**, not a radio: **"Use speaker notes as your script"**
  (the other option is "Generate a script automatically").

Step 4 — Submit:
- Button **"Create Video"** (distinct from the sidebar's non-button "CREATE VIDEO" header).
- **Missing-font dialog (intermittent):** after Create Video, HeyGen SOMETIMES
  shows a "PPT/PDF to Video" interstitial ("We couldn't find some fonts used in
  your slides…") with per-font Replacement/Style dropdowns (pre-filled
  Roboto/Regular) and **"Replace Fonts"** / "Use Defaults" buttons — INSTEAD of
  landing on the editor. If not dismissed, `create-v4` never opens and the run
  fails at Step 5 ("Editor (create-v4) never opened after Create Video").
  `_handle_missing_fonts` polls for the **"Replace Fonts"** button and clicks it
  (defaults are fine). Called both at the end of `_step_create` and, since the
  dialog can appear late, again in `_step_voice` before the URL wait (with a
  retry). Whether it appears depends on the deck's fonts, which is why it hit
  only some decks.

Step 5 — Voice (editor screen, after Create Video):
- Editor URL: `app.heygen.com/create-v4/<id>?panel=scene`. The voice sub-panel
  is `?panel=scene&subPanel=voice` — navigate there by URL (reliable) rather
  than hunting the voice button.
- "Voice Settings" section. **Voice Engine** = `button[role=combobox]` (shows
  "Auto"); opening it reveals a `[role=listbox]` with: Auto, Cartesia, Starfish,
  **Fish**, ElevenLabs, Panda, Orca, ElevenLabs V3, Mockingbird. Match "Fish"
  EXACTLY (anchored regex) — "Starfish" contains "fish".
- **Model** selector: does NOT exist until an engine is chosen. After picking
  Fish, a second combobox appears; the model combobox is the one NOT showing the
  engine value. Pick option **"s2-pro"** (confirm exact option text on first run).
- **Apply to all scenes**: `<button>` "Apply to all scenes" in
  `VoicePanelActions.tsx` (alongside "Update default settings").
- Config: `SET_VOICE`, `VOICE_ENGINE` (Fish), `VOICE_MODEL` (s2-pro),
  `APPLY_TO_ALL_SCENES`. Implemented in `_step_voice`.
- OPEN: the model-selector DOM was inferred (model appears only post-Fish); if a
  run fails at the model step, the failure dump captures that screen — read it
  and pin the exact combobox/option selectors.

Step 6 — Motion Engine (per-scene, on `?panel=scene` / "Avatar & Voice"):
- Control: `button[aria-haspopup="menu"]` showing the current engine (e.g.
  "Avatar V"); id is a dynamic `radix-:rX:` (don't rely on it). Located by
  filtering menu-buttons whose text is `Avatar <roman-numeral>`.
- Menu items: `div role=menuitem` — "Avatar V · Moves like you…", "Avatar IV ·
  Generic motion…", **"Avatar III · Applies lip sync."** Match target EXACTLY
  (anchored) so "Avatar III" doesn't hit "Avatar IV/V".
- **No "apply to all scenes"** exists for motion → it is PER-SCENE. `_step_motion`
  loops `[data-scene-item="true"]` (each has `data-scene-id`), clicks each scene
  to select it, then sets Motion Engine. Config: `SET_MOTION`, `MOTION_ENGINE`
  (default "Avatar III").
Step 6a — Tile SIZE (drag-resize via Image panel — FINAL working approach):
- The W/H numeric fields are ASPECT-LOCKED when typed (setting W collapses it),
  but DRAGGING the avatar's corner handle does a FREE resize (→ true 210x210).
  So: select the avatar via the layer panel, then DRAG, using the live W/H
  fields as feedback. Do NOT type W/H.
- Flow (`_set_wh` → `_drag_resize_avatar`): after `_open_avatar_dialog` selects
  the avatar layer, the react-moveable handles are ALREADY on the canvas
  (`.moveable-control.moveable-se` / `.moveable-nw`) — do NOT click the canvas to
  surface them (that grabs the full slide). Compute screen-px-per-logical from
  the nw→se handle span vs the W field, drag the SE handle by
  `-(W-target)*scale` / `-(H-target)*scale`, re-read W/H, iterate until within
  tol (±2). Confirmed: 288x288 → drag → 211x211 (target 210).
- POSITION: X/Y are NOT aspect-locked — set them by field after resizing
  (`AVATAR_X=1815`, `AVATAR_Y=975`, `SET_POSITION`). Confirmed final:
  X=1815, Y=975, W≈210.
- `_read_field(page, letter)` / `_fill_field` handle any X/Y/W/H field via its
  letter label. `probe_size_test.py` / `probe_size_experiment.py` iterate fast.
- (Superseded numeric approach kept below for reference.)

Step 6a-OLD — Tile SIZE (numeric W/H via Image panel — superseded, aspect-locked):
- IMPORTANT: there IS a numeric panel. Selecting an image element opens
  `?panel=layer&detailMenu=imageDetail` → "Image · Position & Size" with
  `input[type=number]` fields X / Y / rotation / W / H (+ Opacity, Pan & Zoom)
  and an "Apply to all" control. Set W & H directly — no dragging.
  (The earlier react-moveable drag approach was abandoned; too imprecise.)
- SELECTION is the hard part. Best method (`_click_avatar_image`): the avatar
  `<img>` on the canvas has src `.../talking_photo/<AVATAR_LOOK_MATCH>/...` — the
  SAME asset id used for the avatar look. So `[data-canvas-wrap] img[src*=<id>]`
  finds the avatar; click its bounding-box center (the img has
  pointer-events:none, so click by coordinates, not the element) to select it and
  open the Image detail. Fallback: the LAYER PANEL.
- Layer panel: click the Layers toolbar button `[data-test-id="layer-menu-button"]`
  (a TOGGLE — click once only; a second click closes it). It opens `?panel=layer`
  with `[data-pacific-component="LayerPreviewDisplay"]` entries (no text labels).
  Order: **layer 0 = canvas/avatar, layer 1 = image/slide** (may vary).
  NOTE: navigating to `?panel=layer` by URL with nothing selected redirects to
  `?panel=scene` — must use the toolbar button.
- BUGGY-UI SEQUENCE (this is the whole trick — verified by recording the user):
  clicking the CANVAS/avatar layer does nothing until the IMAGE/slide layer's
  dialog has been opened AND closed once. So `_select_avatar_layer_and_size`:
  (1) PRIME — click the layer that actually opens a dialog (the slide), then
  close it; (2) SELECT — click each layer, read W, size the one with W < 1000.
- CLOSE button: the X is a bare `<svg>` at the panel's top-right, NOT the
  `CloseIcon` component, and svg visibility checks are unreliable. `_close_image_dialog`
  clicks `CloseIcon` by bounding-box coords, else the top-right corner of
  `ContextToolbarContentContainer` (right-22, top+22), else Escape.
- Select avatar layer by W value. `_click_avatar_image` (click canvas by asset
  id) was NOT reliable (the img overflows its clip box → click lands on slide);
  the layer-panel sequence is the reliable path.
- All scenes: `APPLY_SIZE_TO_ALL` defaults to 0 → loop every scene doing the
  sequence per scene. ("Apply to all" button was not reliably present.)
- Editing the avatar container div's inline style (width/border-radius) changes
  it VISUALLY only — HeyGen renders from project data (the W/H numbers), so it
  doesn't persist. Must use the numeric W/H inputs.
- Test harness: `probe_size_test.py` runs just `_step_size` against the open tab
  and writes `selectors_dump/size_test.log`. `probe_record.py` records the user's
  clicks (element chain + URL) to reverse-engineer buggy flows — very effective.
- W/H inputs: found relative to their letter labels within the Position & Size
  `ContextToolbarSection`:
  `xpath=.//*[normalize-space(text())="W"]/following::input[1]` (and "H").
- Apply to all: `_step_size` sizes scene 1 then clicks "Apply to all"
  (`APPLY_SIZE_TO_ALL`, default on); set to 0 to loop scenes instead.
- Setting size auto-sets radius max = size/2 (210 → 105); the radius step still
  runs after to force 105. Config: `SET_TILE_SIZE`, `TILE_SIZE_PX`,
  `APPLY_SIZE_TO_ALL`.
- Probes: `probe_image.py` (Image panel W/H, waits + confirms avatar via W<1000),
  `probe_layer.py` (layer list). `probe_handles.py`/`probe_size.py` were for the
  abandoned drag approach.

Step 7 — Avatar Radius (DISABLED by default): setting the tile size to 210
auto-sets radius = size/2 = 105, so `_step_radius` is no longer called from
run_job and `SET_RADIUS` defaults to 0. Kept for reference / re-enable via
`HEYGEN_SET_RADIUS=1`. Details below:
- Under the avatar shape presets ("Original" / "Circle", `SceneMenuButton`) sits
  a "Radius" label + a text `<input>` (the box next to the slider, shows e.g.
  "95") with a "px" suffix, plus a `span role=slider`. There's also a "Zoom" %
  input right after it.
- The input's id is a dynamic `radix-:rX:` — target it relative to the label:
  `xpath=//*[normalize-space(text())="Radius"]/following::input[1]` (the Zoom
  input is later, so `[1]` is the radius box). Set via `fill()` + Enter + Tab.
- Per-scene (no apply-to-all) → `_step_radius` loops `[data-scene-item="true"]`.
  Config: `SET_RADIUS`, `RADIUS_PX` (default 105).
- Caveat: the radius slider reported `aria-valuemax=101`, yet the box accepts
  105 (user confirmed). We type into the box, not drag the slider, so the
  slider's max doesn't constrain us.

- After radius, the agent STOPS (no render). Order: voice → motion → radius. All
  autosave, so navigating between `?subPanel=voice` and `?panel=scene` is safe.
  (Motion and radius are both per-scene on `?panel=scene`; they iterate scenes
  separately for clarity — fine for small decks.)

Step 8 — Generate / Submit (`_step_generate`, `SubmitModalSelectors.tsx`):
- Click **Generate** button (editor top-right, text "Generate").
- Resolution: `<button role=combobox>` showing "1080p" (distinct from the Format
  "MP4" combobox — pick the one whose text matches `\d+p|4k|2k`). Opens a
  `role=listbox` with 720p / 1080p / **4k** → click the target option.
- Destination: "Save to" is a `<div role=button>` whose text is the LAST-USED
  folder (NOT always "My Projects" — HeyGen remembers). Target it by the
  "Save to" LABEL: `xpath=//*[normalize-space(text())="Save to"]/following::*[@role="button"][1]`.
- Folder picker is an EXPANDABLE TREE of `[data-pacific-component="FolderRow"]`.
  To EXPAND a folder, click its LEFTMOST button (the chevron) — NOT the row
  centre (that selects) and NOT the far-right button. `_expand` finds the
  min-x button in the row. Only expand a parent if its child isn't already
  visible (clicking an expanded folder's chevron would collapse it). To SELECT
  the destination, click the final folder's row. Then click **Confirm**
  (`FolderModalContent`), then **Submit**.
- Discovered via `probe_record.py` (folder clicks) — center/left-edge/DOM-first
  button all failed; the recording showed the leftmost chevron button is it.
- Final **Submit** button. `SUBMIT_DRY_RUN` (default TRUE for safety) does
  everything EXCEPT Submit. Config: `SUBMIT_JOB`, `RESOLUTION` (4k),
  `DEST_FOLDERS` (arjun,ccfa,s8), `SUBMIT_DRY_RUN`.
- **`DEST_FOLDERS` is a full path, any depth**, walked segment-by-segment in
  `_step_generate` (expand each parent via `_expand`, select the last segment).
  "arjun" is the fixed root; the Streamlit UI's "Destination path (under
  arjun)" text input takes the REST of the path as a slash-separated string
  (e.g. `ccfa/s8`, or `otherclient/2026`) and `app.py` rebuilds
  `config.DEST_FOLDERS = ["arjun"] + segments` from it each run — so the
  destination isn't limited to `arjun/ccfa/<x>` anymore, any folder tree under
  "arjun" works. To change the fixed root itself, edit `config.DEST_FOLDERS`'s
  default or set `HEYGEN_DEST_FOLDERS` (comma-separated, full path incl. root).
- Streamlit UI exposes: destination path (under arjun), resolution, and an
  "Actually submit" toggle (off = dry run). These mutate `config.*` before
  `process_files`.
- Test harness: `probe_generate_test.py` (respects dry-run). `probe_generate.py`
  dumps the dialog without submitting.

## Avatar look selection — important

- The API avatar id the user gave (`a2_i47owigjmvx2`) is **NOT present anywhere
  in the DOM**. Do not try to match on it.
- Each look's thumbnail URL contains a stable asset id, e.g.
  `.../talking_photo/<id>/<thumb>.WEBP`.
- The user's chosen look ("#4" in the gallery) has id
  **`95d21910d3064d9fad607a1a742a1b0d`** → `config.AVATAR_LOOK_MATCH`.
  `_step_avatar` clicks the `LookThumbnail` whose `outerHTML` contains this
  string; falls back to `AVATAR_LOOK_INDEX` (3), then to clicking the row.
- To change the look later: run `python probe_looks.py`, open the printed
  `looks_gallery.html`, pick the index, and set `HEYGEN_AVATAR_LOOK_MATCH` to
  that look's `talking_photo` id (or thumbnail asset id).

## Debugging workflow (reuse, don't reinvent)

- Need a selector you don't have? Run `auto_probe.py` (drives upload + captures
  after-upload/avatar-picker) or `inspect_selectors.py` (manual, you drive).
- Run failed mid-flow? Check `selectors_dump/failures/` — the agent saves a
  full-page screenshot + HTML + step log on any exception (`_dump_failure`).
- The DOM dump format lists each element's tag/role/text/id/classes/`data-*`
  attrs and a suggested Playwright selector.

## Environment / run

- Chrome must be started with `--remote-debugging-port=9222` and logged into HeyGen.
- `python -m venv venv && source venv/bin/activate && pip install -r requirements.txt`
  then `python -m playwright install chromium` (driver libs).
- UI: `streamlit run app.py`. CLI: `python heygen_automation.py deck1.pptx [deck2 ...]`.
- Existing drafts: configure **HeyGen drafts folder URL** in the UI and use
  **Publish all current drafts** (or its dry-run variant).
- Course dir default: `~/Desktop/sucess_plan/CCA-F` (UI searches subfolders).

## House rules for editing this harness

- Keep selectors resilient: prefer role+text or `data-pacific-component`, with
  fallbacks; the HeyGen DOM changes over time.
- Never submit during probing (`probe_looks.py` / `auto_probe.py` must not click
  "Create Video").
- When a selector breaks, re-dump the relevant screen before editing — don't guess.
