"""
Core browser automation for the HeyGen ppt-to-video form.

Drives an ALREADY-RUNNING Chrome (started with --remote-debugging-port=9222)
via the Chrome DevTools Protocol, so it reuses your logged-in HeyGen session
instead of spinning up a fresh, unauthenticated browser.

Public API:
    process_files(paths, on_status=None) -> list[JobResult]
    run_job(page, pptx_path, on_status=None) -> JobResult

`on_status(pptx_path, message)` is an optional callback used by the Streamlit
UI to stream progress. It is also printed to stdout.

NOTE ON SELECTORS
-----------------
HeyGen's DOM is not public and changes over time, so every step below tries a
few reasonable locators and falls back gracefully. If a step ever breaks,
open the form, inspect the element, and adjust the corresponding locator list
in this file — they are grouped and commented per step.
"""
from __future__ import annotations

import concurrent.futures
import json
import queue
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from playwright.sync_api import (
    Page,
    TimeoutError as PWTimeout,
    sync_playwright,
)

import config
import pptx_notes
from logging_setup import get_logger

_LOGGER = get_logger()
_RUN_LOCK = threading.Lock()
_DIAG_CONTEXT = threading.local()

StatusFn = Callable[[str, str], None]


@dataclass
class JobResult:
    pptx: str
    ok: bool
    message: str = ""
    steps: List[str] = field(default_factory=list)


ResultFn = Callable[[JobResult], None]


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _log(on_status: Optional[StatusFn], pptx: str, msg: str, sink: List[str]):
    sink.append(msg)
    # Rotating file logger (thread-safe) instead of a per-line flushed print,
    # which is what slowed the console down across repeated parallel runs.
    try:
        _LOGGER.info("[%s] %s", Path(pptx).name, msg)
    except Exception:
        pass
    if on_status:
        try:
            on_status(pptx, msg)
        except Exception:
            pass


def _diag(pptx: Optional[str], event: str, **fields) -> None:
    """Write one structured diagnostic record without cluttering the live UI."""
    deck_path = pptx or getattr(_DIAG_CONTEXT, "pptx", None)
    payload = {
        "event": event,
        "deck": Path(deck_path).name if deck_path else None,
        **fields,
    }
    try:
        _LOGGER.info("[DIAG] %s", json.dumps(payload, sort_keys=True, default=str))
    except Exception:
        pass


def _page_state(page: Optional[Page]) -> dict:
    """Small, safe snapshot of the editor state used in failure diagnostics."""
    if page is None:
        return {"page": "none"}
    try:
        if page.is_closed():
            return {"page": "closed"}
    except Exception:
        pass
    try:
        state = page.evaluate(
            r"""() => {
              const visible = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                  s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
              };
              const sceneItems = [...document.querySelectorAll('[data-scene-item="true"]')];
              const active = sceneItems.find(el => {
                const preview = el.querySelector('[data-pacific-component="TimelineScenePreview"]');
                return el.getAttribute('aria-selected') === 'true' ||
                  Boolean(preview && [...preview.classList].some(c => c.includes('outline-current')));
              });
              const motion = [...document.querySelectorAll('button[aria-haspopup="menu"]')]
                .filter(el => visible(el) && /Avatar\s+(III|IV|V)\b/i.test(el.innerText || ''));
              const se = [...document.querySelectorAll('.moveable-control.moveable-se')]
                .find(visible);
              const seRect = se ? se.getBoundingClientRect() : null;
              return {
                url: location.href,
                title: document.title,
                ready_state: document.readyState,
                visibility: document.visibilityState,
                document_has_focus: document.hasFocus(),
                body_chars: (document.body?.innerText || '').length,
                viewport: `${innerWidth}x${innerHeight}`,
                video_title: document.querySelector('input[placeholder="Untitled Video"]')?.value || null,
                scene_count: sceneItems.length,
                active_scene_id: active?.getAttribute('data-scene-id') || null,
                layer_count: document.querySelectorAll('[data-pacific-component="LayerPreviewDisplay"]').length,
                position_panel_count: document.querySelectorAll('[data-pacific-component="ContextToolbarSection"]').length,
                visible_motion_controls: motion.map(el => (el.innerText || '').trim()),
                se_handle: seRect ? {
                  x: Math.round(seRect.x), y: Math.round(seRect.y),
                  width: Math.round(seRect.width), height: Math.round(seRect.height)
                } : null,
              };
            }"""
        )
    except Exception as exc:
        return {"page_state_error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(state, dict):
        state = {"page_state_error": "snapshot script returned no object"}
    try:
        state["geometry"] = {
            key: _read_field(page, key) for key in ("X", "Y", "W", "H")
        }
    except Exception:
        state["geometry"] = None
    try:
        state["avatar_present"] = _editor_avatar_present(page)
        state["no_avatar_visible"] = _editor_no_avatar_visible(page)
    except Exception:
        pass
    return state


def _diag_page(pptx: Optional[str], event: str, page: Optional[Page], **fields) -> None:
    _diag(pptx, event, **fields, page_state=_page_state(page))


def _failure_category(message: str) -> str:
    text = (message or "").lower()
    rules = [
        ("upload_entry", "upload entry screen"),
        ("avatar_size", "avatar size"),
        ("default_voice", "default scene voice"),
        ("voice", "voice failed"),
        ("motion", "motion"),
        ("avatar", "avatar"),
        ("generate", "generate"),
        ("speaker_notes", "speaker notes"),
        ("page_closed", "page, context or browser has been closed"),
    ]
    for category, marker in rules:
        if marker in text:
            return category
    return "other"


def _with_closed_page_hint(e: Exception) -> str:
    msg = str(e)
    if "Target page, context or browser has been closed" not in msg:
        return msg
    return (
        f"{msg}. Chrome/HeyGen closed this automation tab while it was still "
        "running; lower Simultaneous tabs or add more Seconds between opening tabs."
    )


def _first_visible(page: Page, selectors: List, timeout: int):
    """
    Return the first locator (from a list of Playwright locators or string
    selectors) that becomes visible within `timeout` ms. Raises TimeoutError
    if none appear.
    """
    deadline = time.time() + timeout / 1000.0
    last_err = None
    while time.time() < deadline:
        for sel in selectors:
            loc = page.locator(sel) if isinstance(sel, str) else sel
            try:
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception as e:  # locator not resolvable yet
                last_err = e
        page.wait_for_timeout(300)
    raise PWTimeout(f"None of the candidate locators became visible: {last_err}")


def _click_text(page: Page, text: str, timeout: int, exact: bool = False):
    """Click the first visible element matching case-insensitive text."""
    pattern = re.compile(rf"^\s*{re.escape(text)}\s*$" if exact else re.escape(text), re.I)
    candidates = [
        page.get_by_role("button", name=pattern),
        page.get_by_role("radio", name=pattern),
        page.get_by_text(pattern),
    ]
    loc = _first_visible(page, candidates, timeout)
    loc.click()
    return loc


def _click_with_dom_fallback(locator, timeout_ms: int = 4000):
    """Click a known control without inheriting Playwright's 30s default wait.

    Chrome can stop repainting an occluded editor tab even though its DOM and
    React handlers remain live. Try the normal actionability path briefly, then
    dispatch the element's native click before a final forced Playwright click.
    """
    first_error = None
    try:
        locator.click(timeout=timeout_ms, no_wait_after=True)
        return
    except Exception as e:
        first_error = e
    try:
        locator.evaluate(
            "el => (el.closest('[role=option],[role=menuitem],button') || el).click()",
            timeout=min(timeout_ms, 2000),
        )
        return
    except Exception:
        pass
    try:
        locator.click(
            timeout=min(timeout_ms, 2000),
            force=True,
            no_wait_after=True,
        )
        return
    except Exception:
        raise first_error


# --------------------------------------------------------------------------- #
# Connection / page acquisition
# --------------------------------------------------------------------------- #
_BLOCK_BEFOREUNLOAD_JS = """
(() => {
  try {
    const orig = EventTarget.prototype.addEventListener;
    EventTarget.prototype.addEventListener = function (type, listener, opts) {
      if (type === 'beforeunload') return;            // never register it
      return orig.call(this, type, listener, opts);
    };
    Object.defineProperty(window, 'onbeforeunload', {
      configurable: true, get() { return null; }, set() {},
    });
  } catch (e) {}
})();
"""


def _install_dialog_handler(page: Page):
    """Prevent HeyGen's 'unsaved changes' (beforeunload) dialog from EVER being
    registered. That dialog fires during page.goto navigations; with parallel
    decks, Playwright's dialog handling races and throws an uncaught
    'No dialog is showing' ProtocolError that kills the whole Node process.
    Blocking the handler at the source (an init script that runs before HeyGen's
    scripts on every document) means no dialog ever appears — no race, no crash."""
    try:
        page.add_init_script(_BLOCK_BEFOREUNLOAD_JS)
    except Exception:
        pass
    # Also clear it on the current document (best-effort; addEventListener
    # listeners already attached can't be removed, but onbeforeunload can).
    try:
        page.evaluate("() => { try { window.onbeforeunload = null; } catch(e){} }")
    except Exception:
        pass
    # Backup handler for any other (non-beforeunload) dialogs.
    def _h(dialog):
        try:
            dialog.accept()
        except Exception:
            pass
    try:
        page.on("dialog", _h)
    except Exception:
        pass


def _new_background_page(browser, context, timeout_ms: int = 10000) -> Page:
    """Create a Chrome tab without activating Chrome or requesting OS focus.

    Playwright's ``context.new_page()`` may select the new tab. Trying to undo
    that with ``page.bring_to_front()`` is worse: it brings the entire Chrome
    application over whatever app the user is currently using. CDP exposes an
    explicit background flag, so use it and fail closed if Chrome cannot honor
    the request instead of stealing focus as a fallback.
    """
    session = browser.new_browser_cdp_session()
    target_id = None
    try:
        result = session.send(
            "Target.createTarget",
            {"url": "about:blank", "background": True},
        )
        target_id = result.get("targetId")
        deadline = time.time() + timeout_ms / 1000.0
        inspected_pages = set()
        while time.time() < deadline:
            for page in context.pages:
                page_key = id(page)
                if page_key in inspected_pages:
                    continue
                page_session = None
                try:
                    page_session = context.new_cdp_session(page)
                    info = page_session.send("Target.getTargetInfo")["targetInfo"]
                    if info.get("targetId") == target_id:
                        return page
                except Exception:
                    # The page can appear in context.pages just before Chrome is
                    # ready to attach a page-level CDP session. Keep it eligible
                    # for the next poll; treating that transient attach failure
                    # as a completed inspection loses the new target forever.
                    continue
                else:
                    # A successfully inspected non-matching page has a stable
                    # target id, so it does not need to be probed again.
                    inspected_pages.add(page_key)
                finally:
                    if page_session is not None:
                        try:
                            page_session.detach()
                        except Exception:
                            pass
            time.sleep(0.05)
    except Exception as exc:
        raise RuntimeError(f"Could not create a background Chrome tab: {exc}") from exc
    finally:
        try:
            session.detach()
        except Exception:
            pass

    # Do not fall back to context.new_page(): that is precisely the path that
    # can activate Chrome. Clean up the orphan target and report the failure.
    if target_id:
        cleanup = None
        try:
            cleanup = browser.new_browser_cdp_session()
            cleanup.send("Target.closeTarget", {"targetId": target_id})
        except Exception:
            pass
        finally:
            if cleanup is not None:
                try:
                    cleanup.detach()
                except Exception:
                    pass
    raise RuntimeError("Chrome created a background target, but Playwright did not expose its page.")


def _keep_page_active_in_background(page: Page) -> None:
    """Prevent Chromium from throttling a background HeyGen editor tab.

    Focus emulation affects the document's lifecycle/actionability state only;
    unlike ``bring_to_front()``, it does not activate Chrome at the OS level.
    Both protocol calls are best-effort because older Chrome builds may not
    expose one of them.
    """
    session = None
    try:
        session = page.context.new_cdp_session(page)
        try:
            session.send("Page.setWebLifecycleState", {"state": "active"})
        except Exception:
            pass
        try:
            session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def _goto_if_needed(page: Page, url: str, timeout: int, wait_after_ms: int = 0) -> bool:
    """Navigate only when the current URL is not already the target URL."""
    if (page.url or "") == url:
        if wait_after_ms:
            page.wait_for_timeout(wait_after_ms)
        return False
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    except PWTimeout:
        # HeyGen's create editor can keep a navigation pending while the SPA is
        # alive enough to accept route changes. Fall back to a client-side route
        # assignment and let the caller wait for concrete UI signals.
        if (page.url or "") == url:
            pass
        else:
            try:
                page.evaluate("target => { window.location.href = target; }", url)
            except Exception:
                pass
    if wait_after_ms:
        page.wait_for_timeout(wait_after_ms)
    return True


def _draft_loading_visible(page: Page) -> bool:
    """True when HeyGen's editor overlay is currently blocking pointer input."""
    try:
        return bool(page.evaluate(
            """
            () => {
              const visible = (el) => {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 &&
                  s.visibility !== 'hidden' && s.display !== 'none' &&
                  Number(s.opacity || 1) > 0 &&
                  s.pointerEvents !== 'none';
              };
              return Array.from(document.querySelectorAll(
                '[data-pacific-component="DraftLoadingPrism"],' +
                '[data-pacific-source-file="draft-loading.tsx"]'
              )).some(visible);
            }
            """
        ))
    except Exception:
        return False


def _wait_for_draft_loading_clear(page: Page, timeout_ms: Optional[int] = None) -> bool:
    """Wait until HeyGen's draft-loading overlay stops intercepting clicks."""
    if timeout_ms is None:
        timeout_ms = config.DRAFT_LOADING_TIMEOUT_MS
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if page.is_closed():
            raise RuntimeError("HeyGen tab closed while draft was loading.")
        if not _draft_loading_visible(page):
            return True
        page.wait_for_timeout(1000)
    return False


def _scene_panel_ready(page: Page) -> bool:
    """True when the create editor's Scene / Avatar & Voice panel is mounted."""
    try:
        if _scene_items(page).count() > 0:
            return True
    except Exception:
        pass
    try:
        signals = [
            page.get_by_text(re.compile(r"Avatar\s*&\s*Voice", re.I)),
            page.get_by_text(re.compile(r"Motion Engine", re.I)),
        ]
        return any(loc.count() > 0 and loc.first.is_visible() for loc in signals)
    except Exception:
        return False


def _wait_for_scene_panel(page: Page, base: str, timeout_ms: Optional[int] = None) -> bool:
    """Route to the scene panel and wait for scene-specific UI, not just shell."""
    if timeout_ms is None:
        timeout_ms = config.EDITOR_STEP_TIMEOUT_MS
    urls = [base + "?panel=scene", base + "?panel=scene&subPanel=avatar"]
    deadline = time.time() + timeout_ms / 1000.0
    for index, url in enumerate(urls):
        remaining = max(1000, int((deadline - time.time()) * 1000))
        if remaining <= 1000:
            break
        # Reserve time for later route variants. Otherwise a mounted editor
        # with a broken plain scene route can consume the whole timeout before
        # the avatar sub-panel fallback is ever attempted.
        routes_left = len(urls) - index
        route_budget = remaining if routes_left == 1 else max(1000, remaining // routes_left)
        route_deadline = min(deadline, time.time() + route_budget / 1000.0)
        _goto_if_needed(page, url, route_budget, wait_after_ms=1500)
        while time.time() < route_deadline:
            if page.is_closed():
                raise RuntimeError("HeyGen tab closed while scene panel was loading.")
            if not _wait_for_draft_loading_clear(page, timeout_ms=5000):
                break
            if _scene_panel_ready(page):
                return True
            page.wait_for_timeout(700)
        if _scene_panel_ready(page):
            return True
    return False


def _get_heygen_page(browser, on_status, pptx, steps, force_new_tab: bool = False) -> Page:
    """Open a HeyGen page. If force_new_tab, always open a fresh tab; otherwise
    reuse an existing HeyGen tab when REUSE_EXISTING_TAB is set."""
    contexts = browser.contexts
    context = contexts[0] if contexts else browser.new_context()

    page = None
    if not force_new_tab and config.REUSE_EXISTING_TAB:
        for p in context.pages:
            try:
                if "heygen.com" in (p.url or ""):
                    page = p
                    break
            except Exception:
                continue

    if page is None:
        page = _new_background_page(browser, context)

    _install_dialog_handler(page)
    _keep_page_active_in_background(page)
    _diag_page(pptx, "background_page_pre_navigation", page)
    _log(on_status, pptx, f"Navigating to {config.HEYGEN_URL}", steps)
    _goto_if_needed(page, config.HEYGEN_URL, config.STEP_TIMEOUT_MS)
    # NOTE: HeyGen is a SPA with persistent websocket/polling traffic, so
    # "networkidle" NEVER fires and would hang the full timeout. Do a short,
    # best-effort settle instead; _step_upload then waits for the entry screen.
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except PWTimeout:
        pass
    page.wait_for_timeout(500)
    _diag_page(pptx, "background_page_post_navigation", page)
    return page


# --------------------------------------------------------------------------- #
# The four form steps
# --------------------------------------------------------------------------- #
def _step_validate_notes(pptx_path: str, on_status, steps):
    _log(on_status, pptx_path, "Step 0: validating speaker notes", steps)
    result = pptx_notes.validate_deck_notes(pptx_path)
    if not result.ok:
        raise RuntimeError(f"speaker notes validation failed: {result.short_message()}")
    _log(on_status, pptx_path, f"Speaker notes OK ({result.slide_count} slide(s))", steps)


def _step_upload(page: Page, pptx_path: str, on_status, steps):
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, "Step 1: uploading presentation", steps)

    if not Path(pptx_path).is_file():
        raise RuntimeError(f"File does not exist: {pptx_path}")

    # Confirmed DOM (PptEntryScreen.tsx): an "Upload a Presentation" EntryCard
    # button plus a persistent hidden <input type="file" class="tw-hidden">.
    # Make sure the entry screen is actually rendered before we act.
    entry_candidates = [
        page.get_by_role("button", name=re.compile(r"Upload a Presentation", re.I)),
        page.get_by_text(re.compile(r"Upload a Presentation", re.I)),
    ]
    _diag_page(pptx_path, "upload_entry_wait_start", page)
    try:
        _first_visible(page, entry_candidates, t)
    except PWTimeout:
        # A newly-created background target can occasionally retain a white
        # document even though its URL already changed. Reactivate its lifecycle
        # and reload once before declaring the session/login unavailable.
        _diag_page(pptx_path, "upload_entry_timeout_before_reload", page)
        _keep_page_active_in_background(page)
        try:
            page.reload(wait_until="domcontentloaded", timeout=t)
        except Exception:
            try:
                page.evaluate("() => window.location.reload()")
            except Exception:
                pass
        page.wait_for_timeout(2500)
        try:
            _first_visible(page, entry_candidates, t)
            _diag_page(pptx_path, "upload_entry_recovered_after_reload", page)
        except PWTimeout:
            _diag_page(pptx_path, "upload_entry_failed_after_reload", page)
            raise RuntimeError("Upload entry screen never appeared after one background reload.")

    uploaded = False

    # Method A (most reliable over CDP): set the file directly on the hidden
    # <input type=file>. set_input_files works on hidden inputs and fires the
    # change event React listens for. On the entry screen there is exactly one.
    file_input = page.locator('input[type="file"]')
    if file_input.count() > 0:
        try:
            file_input.first.set_input_files(pptx_path)
            uploaded = True
            _log(on_status, pptx_path, "  uploaded via hidden input", steps)
        except Exception as e:
            _log(on_status, pptx_path, f"  hidden-input upload failed: {e}", steps)

    # Method B: click the card and catch the native file chooser.
    if not uploaded:
        try:
            with page.expect_file_chooser(timeout=10000) as fc_info:
                page.get_by_role(
                    "button", name=re.compile(r"Upload a Presentation", re.I)
                ).first.click()
            fc_info.value.set_files(pptx_path)
            uploaded = True
            _log(on_status, pptx_path, "  uploaded via file chooser", steps)
        except Exception as e:
            raise RuntimeError(f"Upload failed (both methods). Last error: {e}")

    # Wait for the post-upload config screen: avatar selector + script options
    # + "Replace file"/"Create Video" appear once the deck is processed.
    try:
        _first_visible(
            page,
            [page.get_by_text(re.compile(r"Script Options", re.I)),
             page.get_by_role("button", name=re.compile(r"Replace file", re.I)),
             page.get_by_text(re.compile(r"Add avatar", re.I))],
            t,
        )
    except PWTimeout:
        page.wait_for_timeout(3000)
    _log(on_status, pptx_path, "Upload accepted, config screen ready", steps)


def _step_avatar(page: Page, pptx_path: str, on_status, steps, *, editor: bool = False):
    t = config.STEP_TIMEOUT_MS
    if editor:
        _log(on_status, pptx_path, "Step 4a: adding avatar to scene 1", steps)
    else:
        _log(on_status, pptx_path, "Step 2: adding avatar", steps)

    # Open the picker. The trigger button reads "No Avatar  Add avatar"
    # (component PPTAvatarSelector.tsx). Match on "Add avatar".
    def open_picker():
        trigger = page.locator('[data-pacific-component="PPTAvatarSelector"] button').first
        editor_trigger = page.locator(
            '[data-pacific-component="AvatarSelectorButton"], '
            '[data-pacific-component="AvatarSelector"] button'
        ).first
        editor_scene_row = page.locator('[data-pacific-component="SceneRowButton"]').filter(
            has_text=re.compile(r"No Avatar|Add avatar", re.I)
        ).first
        add_btn = page.get_by_role("button", name=re.compile(r"Add avatar", re.I))
        toolbar = page.locator('[data-test-id="avatar-circle-menu-button"] button').first
        picker_candidates = [
            trigger,
            editor_trigger,
            editor_scene_row,
            add_btn,
            page.get_by_text(re.compile(r"Add avatar", re.I)),
            toolbar,
        ]
        if editor:
            picker_candidates = [
                editor_scene_row,
                page.locator('[data-pacific-component="SceneHomePanel"] [data-pacific-component="SceneRowButton"]').filter(
                    has_text=re.compile(r"No Avatar|Add avatar", re.I)
                ).first,
            ]
        _click_with_dom_fallback(_first_visible(
            page,
            picker_candidates,
            t,
        ))
        try:
            _first_visible(page, [page.get_by_text(re.compile(r"Choose Avatar", re.I))], t)
        except PWTimeout:
            pass
        page.wait_for_timeout(800)

    def prepare_picker():
        # Make sure the "My Avatars" tab is active (it is by default).
        try:
            my_tab = page.get_by_role("tab", name=re.compile(r"My Avatars", re.I))
            if my_tab.count() and my_tab.first.is_visible():
                my_tab.first.click()
        except Exception:
            pass

        # Search for the avatar group by name to narrow the list.
        try:
            search = page.get_by_placeholder(re.compile(r"search", re.I))
            search_input = search.first if search.count() and search.first.is_visible() else None
            if search_input is None and editor:
                modal_input = page.locator(
                    '[data-pacific-component="AvatarSelectionModalV2"] input:visible'
                )
                if modal_input.count():
                    search_input = modal_input.first
            if search_input is not None:
                search_input.fill(config.AVATAR_NAME)
                page.wait_for_timeout(1200)
        except Exception:
            pass

    def force_grid_view():
        try:
            grid = page.get_by_role("button", name=re.compile(r"^\s*Grid\s*$", re.I))
            if grid.count() and grid.first.is_visible():
                grid.first.click()
                page.wait_for_timeout(1200)
        except Exception:
            pass

    def find_avatar_row():
        prepare_picker()
        name_pat = re.compile(re.escape(config.AVATAR_NAME), re.I)
        row_loc = page.locator('[data-pacific-component="AvatarGroupTableRow"]').filter(has_text=name_pat)
        try:
            row_loc.first.wait_for(state="visible", timeout=t)
        except PWTimeout:
            raise RuntimeError(
                f"Avatar '{config.AVATAR_NAME}' not found in picker. "
                f"Check HEYGEN_AVATAR_NAME."
            )
        return row_loc

    def find_avatar_grid_card():
        prepare_picker()
        force_grid_view()
        name_pat = re.compile(re.escape(config.AVATAR_NAME), re.I)
        card = page.locator('[data-pacific-component="AvatarGroupGridCard"]').filter(has_text=name_pat)
        try:
            card.first.wait_for(state="visible", timeout=t)
        except PWTimeout:
            raise RuntimeError(
                f"Avatar '{config.AVATAR_NAME}' not found in grid picker. "
                f"Check HEYGEN_AVATAR_NAME."
            )
        return card

    open_picker()

    clicked = False
    how = ""

    def click_look(el, label: str) -> bool:
        """Click a look thumbnail using a few increasingly direct strategies."""
        try:
            el.scroll_into_view_if_needed(timeout=3000)
            page.wait_for_timeout(250)
            try:
                el.click(timeout=5000)
                return True
            except Exception:
                pass
            try:
                img = el.locator("img").first
                if img.count():
                    img.click(timeout=5000, force=True)
                    return True
            except Exception:
                pass
            try:
                el.evaluate(
                    """node => {
                      const target = node.closest('button,[role="button"],[tabindex],a') || node;
                      target.dispatchEvent(new MouseEvent('click', {
                        bubbles: true,
                        cancelable: true,
                        view: window
                      }));
                    }"""
                )
                return True
            except Exception:
                return False
        finally:
            page.wait_for_timeout(800)

    def avatar_state():
        page.wait_for_timeout(1200)
        still_no = False
        try:
            no_avatar = page.get_by_text(re.compile(r"^\s*No Avatar\s*$", re.I))
            still_no = no_avatar.count() > 0 and no_avatar.first.is_visible()
        except Exception:
            still_no = False
        open_modal = False
        try:
            choose = page.get_by_text(re.compile(r"Choose Avatar", re.I))
            open_modal = choose.count() > 0 and choose.first.is_visible()
        except Exception:
            open_modal = False
        if not open_modal:
            try:
                dialog_bits = page.locator('[data-state="open"]').filter(
                    has_text=re.compile(r"Choose Avatar|My Avatars|Public Avatars", re.I)
                )
                open_modal = dialog_bits.count() > 0 and dialog_bits.first.is_visible()
            except Exception:
                pass
        if not open_modal:
            try:
                grid = page.get_by_role("button", name=re.compile(r"^\s*Grid\s*$", re.I))
                close = page.get_by_role("button", name=re.compile(r"^\s*Close\s*$", re.I))
                open_modal = (
                    grid.count() > 0 and grid.first.is_visible() and
                    close.count() > 0 and close.first.is_visible()
                )
            except Exception:
                pass
        return still_no, open_modal

    # HeyGen's List view currently closes the picker without applying a look.
    # Grid view opens a per-look detail grid; its "Choose look" button is the
    # actual commit action.
    match = getattr(config, "AVATAR_LOOK_MATCH", "").strip()
    look_name = getattr(config, "AVATAR_LOOK_NAME", "").strip()
    grid_attempted = False

    def detail_cards():
        return page.locator(
            '[data-pacific-component="PrivatePhotoAvatarCard"], '
            '[data-pacific-component="PrivateVideoAvatarCard"]'
        )

    def scroll_detail_grid() -> bool:
        try:
            moved = page.evaluate(
                """() => {
                  const visible = el => {
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 &&
                      s.display !== "none" && s.visibility !== "hidden";
                  };
                  const cards =
                    '[data-pacific-component="PrivatePhotoAvatarCard"],' +
                    '[data-pacific-component="PrivateVideoAvatarCard"]';
                  const candidates = Array.from(document.querySelectorAll("*"))
                    .filter(el => visible(el) && el.scrollHeight > el.clientHeight + 80)
                    .filter(el => el.querySelector(cards));
                  let best = candidates[0] || document.scrollingElement || document.documentElement;
                  for (const el of candidates) {
                    if (el.scrollHeight > best.scrollHeight) best = el;
                  }
                  const before = best.scrollTop || 0;
                  best.scrollTop = before + Math.max(360, Math.round(best.clientHeight * 0.65));
                  return (best.scrollTop || 0) > before;
                }"""
            )
            page.wait_for_timeout(700)
            return bool(moved)
        except Exception:
            try:
                page.mouse.wheel(0, 500)
                page.wait_for_timeout(700)
                return True
            except Exception:
                return False

    def find_detail_card_by_match():
        seen = 0
        for _ in range(18):
            cards = detail_cards()
            try:
                count = cards.count()
            except Exception:
                count = 0
            fallback = None
            for i in range(count):
                item = cards.nth(i)
                try:
                    html = item.evaluate("e => e.outerHTML")
                    text = item.inner_text(timeout=1000)
                except Exception:
                    continue
                blob = f"{text}\n{html}"
                if match and match in blob:
                    return item, f"detail asset {match}"
                if look_name and re.search(re.escape(look_name), blob, re.I):
                    return item, f"detail look {look_name}"
                if seen == config.AVATAR_LOOK_INDEX:
                    fallback = (item, f"detail index #{config.AVATAR_LOOK_INDEX}")
                seen += 1
            if fallback:
                return fallback
            if not scroll_detail_grid():
                break
        return None, ""

    def click_detail_card(target_card, label: str) -> bool:
        try:
            target_card.scroll_into_view_if_needed(timeout=3000)
            box = target_card.bounding_box()
            if not box:
                raise RuntimeError("target detail card has no bounding box")
            # The "Choose look" pill is hover-rendered in the card center.
            x = box["x"] + box["width"] / 2
            y = box["y"] + box["height"] / 2
            page.mouse.move(x, y)
            page.wait_for_timeout(300)
            try:
                page.mouse.click(x, y)
            except Exception:
                target_card.click(timeout=3000, force=True)
            page.wait_for_timeout(900)
            still_no_avatar, _modal_open = avatar_state()
            return not still_no_avatar
        except Exception as e:
            _log(on_status, pptx_path, f"  {label} click failed: {e}", steps)
            return False

    def try_editor_avatar_modal() -> bool:
        """Editor picker variant recorded from AvatarSelectionModalV2.

        In create-v4, searching shows an avatar montage first. Clicking its
        ImageCell opens detail cards; clicking the PrivateVideoAvatarCard for
        Upload.mov applies the avatar to the selected scene.
        """
        nonlocal how
        prepare_picker()
        modal = page.locator('[data-pacific-component="AvatarSelectionModalV2"]').first
        try:
            modal.wait_for(state="visible", timeout=min(t, 8000))
        except PWTimeout:
            return False

        target_card, found_how = find_detail_card_by_match()
        if target_card is None:
            montage_cell = modal.locator(
                '[data-pacific-component="AvatarLooksFeatureMontage"] '
                '[data-pacific-component="ImageCell"]'
            ).first
            try:
                montage_cell.wait_for(state="visible", timeout=min(t, 8000))
                _log(on_status, pptx_path, "  opening editor avatar look detail", steps)
                click_look(montage_cell, "editor montage")
                try:
                    detail_cards().first.wait_for(state="visible", timeout=8000)
                except PWTimeout:
                    pass
                target_card, found_how = find_detail_card_by_match()
            except Exception as e:
                _log(on_status, pptx_path, f"  editor avatar montage unavailable: {e}", steps)
                return False

        if target_card is None:
            return False
        how = found_how or "editor detail"
        return click_detail_card(target_card, how)

    if editor and try_editor_avatar_modal():
        clicked = True
    elif editor:
        raise RuntimeError("Editor avatar picker did not match the recorded AvatarSelectionModalV2 workflow.")

    try:
        if not clicked:
            card = find_avatar_grid_card()
            grid_attempted = True
            _log(on_status, pptx_path, "  opening Grid avatar look detail", steps)
            click_look(card.first, "grid card")

            try:
                detail_cards().first.wait_for(state="visible", timeout=8000)
            except PWTimeout:
                pass

            target_card, how = find_detail_card_by_match()
            if target_card is not None and click_detail_card(target_card, "detail look"):
                clicked = True
    except Exception as e:
        _log(on_status, pptx_path, f"  grid avatar selection unavailable: {e}", steps)

    if grid_attempted and not clicked:
        raise RuntimeError(
            f"Avatar Grid detail selection did not apply ({config.AVATAR_NAME}, "
            f"look {match or config.AVATAR_LOOK_INDEX})."
        )

    if not clicked:
        row = find_avatar_row()
        looks = row.first.locator('[data-pacific-component="LookThumbnail"]')
    else:
        row = None
        looks = None

    # Preferred: match the look whose thumbnail URL contains the asset id.
    if not clicked and match and looks is not None:
        try:
            n = looks.count()
            _log(on_status, pptx_path, f"  found {n} visible avatar look thumbnail(s)", steps)
            for i in range(n):
                el = looks.nth(i)
                try:
                    html = el.evaluate("e => e.outerHTML")
                except Exception:
                    continue
                if match in html:
                    if click_look(el, f"asset {match}"):
                        clicked = True
                        how = f"asset {match}"
                        break
        except Exception:
            clicked = False
        if not clicked:
            _log(on_status, pptx_path, f"  avatar look asset not applied/found: {match}", steps)

    # Fallback: pick by position within the row.
    if not clicked and looks is not None:
        idx = config.AVATAR_LOOK_INDEX
        try:
            count = looks.count()
            if count > 0:
                target = looks.nth(min(idx, count - 1))
                if click_look(target, f"index #{idx}"):
                    clicked = True
                    how = f"index #{idx}"
        except Exception:
            clicked = False

    if not clicked and row is not None:
        row.first.click()
        how = "row"

    # The picker usually applies immediately. If a confirm button is present,
    # click it; otherwise wait for the modal to close.
    for label in ("Select", "Confirm", "Done", "Save", "Add"):
        try:
            btn = page.get_by_role("button", name=re.compile(rf"^\s*{label}\s*$", re.I))
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                break
        except Exception:
            continue
    try:
        page.get_by_text(re.compile(r"Choose Avatar", re.I)).first.wait_for(
            state="hidden", timeout=8000
        )
    except Exception:
        pass

    # Verify the avatar actually applied. Earlier versions logged success after
    # clicking a thumbnail even when HeyGen left the form at "No Avatar".
    still_no_avatar, modal_open = avatar_state()
    if not still_no_avatar and modal_open:
        try:
            close = page.get_by_role("button", name=re.compile(r"^\s*Close\s*$", re.I))
            if close.count() and close.first.is_visible():
                close.first.click()
            else:
                page.keyboard.press("Escape")
            page.wait_for_timeout(700)
        except Exception:
            pass
        still_no_avatar, modal_open = avatar_state()

    if still_no_avatar or modal_open:
        _log(on_status, pptx_path, "  avatar look click did not apply; retrying avatar row", steps)
        if not modal_open:
            open_picker()
        try:
            row = find_avatar_grid_card()
            retry_how = "grid retry"
        except Exception:
            row = find_avatar_row()
            retry_how = "row retry"
        try:
            row.first.scroll_into_view_if_needed()
            row.first.click(timeout=5000)
            how = retry_how
        except Exception:
            try:
                row.first.evaluate(
                    """node => node.dispatchEvent(new MouseEvent('click', {
                      bubbles: true,
                      cancelable: true,
                      view: window
                    }))"""
                )
                how = retry_how
            except Exception:
                pass
        page.wait_for_timeout(1000)
        still_no_avatar, modal_open = avatar_state()
        if not still_no_avatar and modal_open:
            try:
                close = page.get_by_role("button", name=re.compile(r"^\s*Close\s*$", re.I))
                if close.count() and close.first.is_visible():
                    close.first.click()
                else:
                    page.keyboard.press("Escape")
                page.wait_for_timeout(700)
            except Exception:
                pass
        try:
            page.get_by_text(re.compile(r"Choose Avatar", re.I)).first.wait_for(
                state="hidden", timeout=8000
            )
        except Exception:
            pass
        still_no_avatar, modal_open = avatar_state()

    if still_no_avatar or modal_open:
        raise RuntimeError(
            f"Avatar click did not apply ({config.AVATAR_NAME}, look via {how or 'unknown'}). "
            "Picker/form still shows No Avatar."
        )
    _log(on_status, pptx_path, f"Avatar set ({config.AVATAR_NAME}, look via {how})", steps)


def _step_script_option(page: Page, pptx_path: str, on_status, steps):
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, "Step 3: selecting script option (speaker notes)", steps)
    label = config.SCRIPT_OPTION_LABEL  # "Use speaker notes as your script"
    pattern = re.compile(re.escape(label), re.I)

    # Confirmed DOM: this option is a <button>, not a radio.
    candidates = [
        page.get_by_role("button", name=pattern),
        page.get_by_text(pattern),
        page.get_by_role("radio", name=pattern),
    ]
    loc = _first_visible(page, candidates, t)
    loc.click()
    page.wait_for_timeout(2500)
    _log(on_status, pptx_path, "Script option set to speaker notes", steps)


def _import_editable_slide_content_state(page: Page) -> dict:
    label = "Import slide content as editable elements"
    return page.evaluate(
        """
        (label) => {
          const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
          const visible = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 &&
              s.visibility !== 'hidden' && s.display !== 'none' &&
              Number(s.opacity || 1) > 0;
          };
          const checked = (sw) =>
            sw.getAttribute('aria-checked') === 'true' || sw.checked === true;
          const findSwitch = () => {
            const labels = Array.from(document.querySelectorAll('body *'))
              .filter((el) => visible(el) && norm(el.innerText || el.textContent) === label);
            for (const labelEl of labels) {
              let box = labelEl;
              for (let depth = 0; box && depth < 7; depth += 1, box = box.parentElement) {
                const sw = box.querySelector('[role="switch"], button[aria-checked], input[type="checkbox"]');
                if (sw && visible(sw)) return sw;
              }
            }
            return null;
          };
          const sw = findSwitch();
          if (!sw) return {found: false, checked: null};
          return {found: true, checked: checked(sw)};
        }
        """,
        label,
    )


def _set_import_editable_slide_content(page: Page, desired: bool) -> dict:
    label = "Import slide content as editable elements"
    return page.evaluate(
        """
        ([label, desired]) => {
          const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
          const visible = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 &&
              s.visibility !== 'hidden' && s.display !== 'none' &&
              Number(s.opacity || 1) > 0;
          };
          const checked = (sw) =>
            sw.getAttribute('aria-checked') === 'true' || sw.checked === true;
          const findSwitch = () => {
            const labels = Array.from(document.querySelectorAll('body *'))
              .filter((el) => visible(el) && norm(el.innerText || el.textContent) === label);
            for (const labelEl of labels) {
              let box = labelEl;
              for (let depth = 0; box && depth < 7; depth += 1, box = box.parentElement) {
                const sw = box.querySelector('[role="switch"], button[aria-checked], input[type="checkbox"]');
                if (sw && visible(sw)) return sw;
              }
            }
            return null;
          };
          const sw = findSwitch();
          if (!sw) return {found: false, changed: false, checked: null};
          const wasChecked = checked(sw);
          if (wasChecked !== desired) sw.click();
          return {found: true, changed: wasChecked !== desired, checked: wasChecked};
        }
        """,
        [label, desired],
    )


def _step_import_editable_slide_content(page: Page, pptx_path: str, on_status, steps):
    desired = bool(config.IMPORT_EDITABLE_SLIDE_CONTENT)
    desired_label = "on" if desired else "off"
    _log(
        on_status,
        pptx_path,
        f"Step 2a: import editable slide content -> {desired_label}",
        steps,
    )
    initial = _import_editable_slide_content_state(page)
    if not initial.get("found"):
        raise RuntimeError('"Import slide content as editable elements" toggle not found')
    if initial.get("checked") == desired:
        _log(on_status, pptx_path, f"Import editable slide content already {desired_label}", steps)
        return

    _set_import_editable_slide_content(page, desired)
    page.wait_for_timeout(1500)
    final = _import_editable_slide_content_state(page)
    if not final.get("found") or final.get("checked") != desired:
        raise RuntimeError(
            f"Import editable slide content toggle did not switch to {desired_label}"
        )
    _log(on_status, pptx_path, f"Import editable slide content set to {desired_label}", steps)


def _imported_script_fields(page: Page) -> list[dict]:
    """Visible editable script fields on HeyGen's PPT import screen.

    This intentionally uses broad DOM signals because HeyGen has changed
    component names often. It focuses on editable text controls and ignores
    common UI/search/file inputs.
    """
    return page.evaluate(
        """
        () => {
          const visible = (el) => {
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 20 && r.height > 10 &&
              s.visibility !== 'hidden' && s.display !== 'none' &&
              Number(s.opacity || 1) > 0;
          };
          const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
          const valueOf = (el) => {
            if ('value' in el) return clean(el.value);
            return clean(el.innerText || el.textContent || '');
          };
          const labelOf = (el) => {
            const parts = [];
            let cur = el;
            for (let depth = 0; cur && depth < 5; depth += 1, cur = cur.parentElement) {
              const text = clean(cur.innerText || cur.textContent || '');
              if (text) parts.push(text.slice(0, 200));
            }
            return parts.join(' | ');
          };
          const nodes = Array.from(document.querySelectorAll([
            'textarea',
            '[contenteditable="true"]',
            '[role="textbox"]',
            '.ProseMirror',
            '.tiptap'
          ].join(',')));
          const seen = new Set();
          const out = [];
          for (const el of nodes) {
            if (seen.has(el) || !visible(el)) continue;
            seen.add(el);
            const tag = el.tagName.toLowerCase();
            const type = clean(el.getAttribute('type')).toLowerCase();
            const role = clean(el.getAttribute('role')).toLowerCase();
            const placeholder = clean(el.getAttribute('placeholder'));
            const aria = clean(el.getAttribute('aria-label'));
            const name = clean(el.getAttribute('name')).toLowerCase();
            const text = valueOf(el);
            const chrome = `${placeholder} ${aria} ${name} ${role}`.toLowerCase();
            if (tag === 'input' && type && !['text', 'search'].includes(type)) continue;
            if (/search|avatar|folder|resolution|url|email|password/.test(chrome)) continue;
            out.push({
              text,
              placeholder,
              aria,
              tag,
              role,
              label: labelOf(el),
              x: Math.round(el.getBoundingClientRect().x),
              y: Math.round(el.getBoundingClientRect().y),
            });
          }
          return out.sort((a, b) => a.y - b.y || a.x - b.x);
        }
        """
    )


def _step_validate_imported_scripts(page: Page, pptx_path: str, on_status, steps):
    """Validate what HeyGen imported from speaker notes before Create Video."""
    _log(on_status, pptx_path, "Step 3a: validating HeyGen-imported scene scripts", steps)
    local = pptx_notes.validate_deck_notes(pptx_path)
    expected = local.slide_count
    fields = _imported_script_fields(page)

    # Keep controls that look like slide script editors. If HeyGen exposes only
    # text values without useful labels, fall back to all visible editable text.
    scriptish = [
        f for f in fields
        if re.search(r"script|slide|scene|speaker|notes?", " ".join([
            f.get("placeholder", ""),
            f.get("aria", ""),
            f.get("label", ""),
        ]), re.I)
    ]
    candidates = scriptish or fields

    if not candidates:
        _log(
            on_status,
            pptx_path,
            "  HeyGen import screen exposes no script fields; skipping import-screen script validation",
            steps,
        )
        return
    if expected and len(candidates) < expected:
        _log(
            on_status,
            pptx_path,
            f"  HeyGen import screen shows {len(candidates)} inspectable script field(s), "
            f"expected {expected}; checking visible fields only",
            steps,
        )

    issues = []
    for idx, field in enumerate(candidates[:expected or len(candidates)], start=1):
        text = field.get("text", "")
        issue = pptx_notes.notes_issue(text)
        if issue:
            placeholder = field.get("placeholder", "")
            shown = text or (f"placeholder={placeholder}" if placeholder else "(blank)")
            issues.append(f"scene {idx}: {issue} ({shown[:80]})")

    if issues:
        raise RuntimeError(
            "speaker notes missing: " + "; ".join(issues)
        )
    _log(on_status, pptx_path, f"HeyGen imported scripts OK ({min(len(candidates), expected or len(candidates))} scene(s))", steps)


def _handle_missing_fonts(page: Page, pptx_path: str, on_status, steps,
                          timeout: int = 20000) -> bool:
    """After 'Create Video', HeyGen SOMETIMES interrupts with a 'PPT/PDF to
    Video' font-replacement dialog ("We couldn't find some fonts used in your
    slides…") before the editor opens. If the run doesn't dismiss it, the
    editor URL never appears and the job fails at the voice step.

    The replacement dropdowns are pre-filled (Roboto / Regular), so we just
    click 'Replace Fonts' to keep the text editable and proceed. Polls until the
    editor URL appears (nothing to do), the dialog is handled, or `timeout`.
    Returns True iff the dialog was found and dismissed.
    """
    btn_pat = re.compile(r"^\s*Replace Fonts\s*$", re.I)
    deadline = time.time() + timeout / 1000.0
    while time.time() < deadline:
        if "/create-v4/" in (page.url or ""):
            return False                       # editor already opened; no dialog
        try:
            btn = page.get_by_role("button", name=btn_pat)
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click()
                _log(on_status, pptx_path,
                     "  missing-font dialog detected -> clicked Replace Fonts", steps)
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
    return False


def _step_create(page: Page, pptx_path: str, on_status, steps):
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, "Step 4: creating video", steps)
    # Confirmed button label is "Create Video" (distinct from the sidebar's
    # "CREATE VIDEO" section header, which is a non-button div).
    create_btn = page.get_by_role("button", name=re.compile(r"^\s*Create Video\s*$", re.I))
    _click_with_dom_fallback(_first_visible(
        page,
        [create_btn, page.get_by_role("button", name=re.compile(r"Create Video", re.I))],
        t,
    ))
    # Give the submit a moment to register / job to enqueue.
    page.wait_for_timeout(3000)
    # HeyGen may interrupt with a missing-font dialog before the editor opens;
    # dismiss it (Replace Fonts) so the editor can load.
    _handle_missing_fonts(page, pptx_path, on_status, steps, timeout=20000)
    _log(on_status, pptx_path, "Create video submitted", steps)


def _wait_for_editor(page: Page, pptx_path: str, on_status, steps, t: int):
    """Wait for the create-v4 editor, handling the intermittent font dialog."""
    if page.is_closed():
        raise RuntimeError("HeyGen tab closed before editor opened.")
    _handle_missing_fonts(page, pptx_path, on_status, steps, timeout=5000)
    try:
        page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
    except PWTimeout:
        if _handle_missing_fonts(page, pptx_path, on_status, steps, timeout=10000):
            try:
                page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
            except PWTimeout:
                raise RuntimeError(
                    "Editor (create-v4) never opened after Create Video "
                    "(missing-font dialog handled but editor still didn't load).")
        else:
            raise RuntimeError("Editor (create-v4) never opened after Create Video.")


def _editor_shell_ready(page: Page) -> bool:
    """True when create-v4 has moved past the full-page loading splash."""
    try:
        signals = [
            page.locator('[data-scene-item="true"]'),
            page.locator('[data-test-id="layer-menu-button"]'),
            page.get_by_text(re.compile(r"Avatar\s*&\s*Voice", re.I)),
            page.get_by_text(re.compile(r"Voice Settings", re.I)),
            page.get_by_text(re.compile(r"Motion Engine", re.I)),
        ]
        for loc in signals:
            if loc.count() > 0 and loc.first.is_visible():
                return True
    except Exception:
        pass
    return False


def _editor_avatar_present(page: Page) -> bool:
    """True when the selected avatar asset is visible somewhere in create-v4."""
    try:
        look = getattr(config, "AVATAR_LOOK_MATCH", "")
        if not look:
            return False
        return bool(page.evaluate(
            """
            (look) => {
              const visible = (el) => {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 &&
                  s.visibility !== 'hidden' && s.display !== 'none' &&
                  Number(s.opacity || 1) > 0;
              };
              return Array.from(document.images)
                .some((img) => visible(img) && (img.src || '').includes(look));
            }
            """,
            look,
        ))
    except Exception:
        return False


def _editor_no_avatar_visible(page: Page) -> bool:
    try:
        no_avatar = page.get_by_text(re.compile(r"^\s*No Avatar\s*$", re.I))
        return no_avatar.count() > 0 and no_avatar.first.is_visible()
    except Exception:
        return False


def _wait_for_editor_shell(
    page: Page,
    pptx_path: str,
    on_status,
    steps,
    timeout_ms: Optional[int] = None,
):
    """Wait for the editor UI itself, not just the create-v4 URL.

    HeyGen can show the create-v4 URL while the page is still on a full-screen
    loading splash, especially when editable PPT import is disabled.
    """
    if timeout_ms is None:
        timeout_ms = config.EDITOR_SHELL_TIMEOUT_MS
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if page.is_closed():
            raise RuntimeError("HeyGen tab closed while editor was loading.")
        _handle_missing_fonts(page, pptx_path, on_status, steps, timeout=1000)
        if _editor_shell_ready(page):
            return
        page.wait_for_timeout(1000)
    raise RuntimeError("Editor shell did not finish loading after Create Video.")


def _wait_for_editor_avatar(page: Page, timeout_ms: Optional[int] = None) -> bool:
    """Wait for the avatar asset to hydrate in the editor.

    The create-v4 scene UI can briefly show "No Avatar" before the avatar image
    has loaded, so treat that text as a final failure only after this wait.
    """
    if timeout_ms is None:
        timeout_ms = config.EDITOR_AVATAR_TIMEOUT_MS
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if page.is_closed():
            raise RuntimeError("HeyGen tab closed while editor avatar was loading.")
        if _editor_avatar_present(page):
            return True
        page.wait_for_timeout(1000)
    return False


def _step_verify_editor_avatar(page: Page, pptx_path: str, on_status, steps):
    """Confirm the created editor scene has an avatar, not HeyGen's No Avatar state."""
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, "Step 4a: verifying avatar in editor", steps)
    _wait_for_editor(page, pptx_path, on_status, steps, t)
    base = (page.url or "").split("?")[0]
    _goto_if_needed(page, base + "?panel=scene", t)
    _wait_for_editor_shell(page, pptx_path, on_status, steps)
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear after avatar verification.")
    if not _wait_for_editor_avatar(page):
        if _editor_no_avatar_visible(page):
            raise RuntimeError("Avatar was not applied; editor still shows No Avatar.")
        raise RuntimeError("Avatar asset did not finish loading in editor.")
    _log(on_status, pptx_path, "Avatar verified in editor", steps)


def _avatar_looks_circular(page: Page) -> bool:
    """Best-effort visual confirmation for HeyGen's circular avatar framing."""
    match = getattr(config, "AVATAR_LOOK_MATCH", "").strip()
    if not match:
        return False
    try:
        return bool(page.evaluate(
            """
            (match) => {
              const visible = (el) => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 20 && r.height > 20 && s.display !== 'none' &&
                  s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
              };
              const media = [...document.querySelectorAll('img,video')]
                .filter(el => visible(el) && ((el.src || '').includes(match)));
              for (const item of media) {
                let el = item;
                for (let depth = 0; el && depth < 8; depth += 1, el = el.parentElement) {
                  const r = el.getBoundingClientRect();
                  const s = getComputedStyle(el);
                  const radii = [s.borderTopLeftRadius, s.borderTopRightRadius,
                    s.borderBottomRightRadius, s.borderBottomLeftRadius];
                  const round = radii.every(v => v === '50%' || parseFloat(v || '0') >= Math.min(r.width, r.height) * .4);
                  if (round && Math.abs(r.width - r.height) <= 4) return true;
                  if ((s.clipPath || '').toLowerCase().includes('circle')) return true;
                }
              }
              return false;
            }
            """,
            match,
        ))
    except Exception:
        return False


def _select_avatar_circle(page: Page, pptx_path: str, on_status, steps):
    """Select Circle framing for the avatar just added to scene 1."""
    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    circle = re.compile(r"^\s*Circle\s*$", re.I)

    def candidates():
        return [
            page.get_by_role("button", name=circle),
            page.get_by_role("radio", name=circle),
            page.get_by_role("option", name=circle),
            page.locator('[data-value="circle"], [value="circle"], [aria-label="Circle"]'),
            page.get_by_text(circle),
        ]

    if _avatar_looks_circular(page):
        _log(on_status, pptx_path, "  avatar framing -> Circle (already selected)", steps)
        return

    control = None
    try:
        control = _first_visible(page, candidates(), min(t, 5000))
    except PWTimeout:
        toolbar = page.locator('[data-test-id="avatar-circle-menu-button"] button').first
        if toolbar.count():
            _click_with_dom_fallback(toolbar)
            page.wait_for_timeout(700)
        control = _first_visible(page, candidates(), min(t, 5000))

    _click_with_dom_fallback(control)
    page.wait_for_timeout(1200)
    if not _avatar_looks_circular(page):
        selected = False
        try:
            selected = control.get_attribute("aria-checked") == "true" or \
                control.get_attribute("aria-pressed") == "true" or \
                control.get_attribute("data-state") in {"checked", "active", "selected"}
        except Exception:
            pass
        if not selected:
            raise RuntimeError("Circle framing did not become selected for the scene 1 avatar.")
    _log(on_status, pptx_path, "  avatar framing -> Circle", steps)


def _open_avatar_voice_home_panel(page: Page, timeout_ms: Optional[int] = None) -> bool:
    """Open the right-side Avatar & Voice panel for the currently selected scene."""
    if timeout_ms is None:
        timeout_ms = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    deadline = time.time() + timeout_ms / 1000.0

    def home_ready() -> bool:
        try:
            panel = page.locator('[data-pacific-component="SceneHomePanel"]').filter(
                has_text=re.compile(r"Avatar", re.I)
            )
            return panel.count() > 0 and panel.first.is_visible()
        except Exception:
            return False

    if home_ready():
        return True

    while time.time() < deadline:
        try:
            toolbar = page.locator('[data-test-id="avatar-circle-menu-button"]').first
            if toolbar.count() and toolbar.is_visible():
                _click_with_dom_fallback(toolbar, timeout_ms=3000)
                page.wait_for_timeout(1000)
                if home_ready():
                    return True
        except Exception:
            pass
        try:
            page.wait_for_timeout(700)
        except Exception:
            break
    return home_ready()


def _step_add_editor_avatar(page: Page, pptx_path: str, on_status, steps):
    """Add the configured avatar only to scene 1 after the editor renders."""
    t = config.STEP_TIMEOUT_MS
    _wait_for_editor(page, pptx_path, on_status, steps, t)
    _wait_for_editor_shell(page, pptx_path, on_status, steps)
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before adding avatar.")
    base = (page.url or "").split("?")[0]
    if not _wait_for_scene_panel(page, base):
        raise RuntimeError("Editor scene panel did not load before adding avatar.")
    _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=1000)
    _, scene_count = _wait_scene_items(page)
    if scene_count > 1 and not _select_scene(page, 0):
        raise RuntimeError("Scene 1 was not selectable before adding avatar.")
    if not _open_avatar_voice_home_panel(page):
        raise RuntimeError("Avatar & Voice scene home panel did not open before adding avatar.")
    if _editor_avatar_present(page):
        _log(on_status, pptx_path, "Step 4a: scene 1 avatar already present", steps)
    else:
        _step_avatar(page, pptx_path, on_status, steps, editor=True)
    _step_verify_editor_avatar(page, pptx_path, on_status, steps)
    _select_avatar_circle(page, pptx_path, on_status, steps)


def _pick_combobox_option(page, option_text: str, t: int):
    """Open dropdown already open: click the listbox option with EXACT text
    (so 'Fish' does not match 'Starfish')."""
    pat = re.compile(rf"^\s*{re.escape(option_text)}\s*$", re.I)
    listbox = page.get_by_role("listbox")
    candidates = [
        listbox.get_by_role("option", name=pat),
        listbox.get_by_text(pat),
        page.get_by_role("option", name=pat),
        page.get_by_text(pat),
    ]
    _click_with_dom_fallback(_first_visible(page, candidates, t))


def _visible_combobox(page, timeout_ms: int, exclude_text: Optional[str] = None):
    """Return a freshly resolved visible combobox, optionally excluding a value."""
    deadline = time.time() + timeout_ms / 1000.0
    excluded = (exclude_text or "").strip().lower()
    while time.time() < deadline:
        combos = page.locator('button[role="combobox"]:visible')
        try:
            count = combos.count()
        except Exception:
            count = 0
        for i in range(count):
            combo = combos.nth(i)
            try:
                text_value = (combo.inner_text(timeout=1000) or "").strip().lower()
            except Exception:
                continue
            if excluded and text_value == excluded:
                continue
            return combo
        page.wait_for_timeout(250)
    raise PWTimeout("No matching visible voice combobox appeared.")


def _wait_for_combobox_value(page, value: str, timeout_ms: int = 15000) -> bool:
    """Wait for a visible voice combobox to display an exact selected value."""
    deadline = time.time() + timeout_ms / 1000.0
    expected = value.strip().lower()
    while time.time() < deadline:
        combos = page.locator('button[role="combobox"]:visible')
        try:
            for i in range(combos.count()):
                text_value = (combos.nth(i).inner_text(timeout=1000) or "").strip().lower()
                if text_value == expected:
                    return True
        except Exception:
            pass
        page.wait_for_timeout(250)
    return False


def _step_voice(page: Page, pptx_path: str, on_status, steps):
    """After Create Video: open the voice panel, set engine -> Fish,
    model -> s2-pro, then apply to all scenes."""
    if not config.SET_VOICE:
        return
    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    _log(on_status, pptx_path, "Step 5: setting voice", steps)

    # The editor opens at /create-v4/<id>?panel=scene. Wait for it, then go
    # straight to the voice sub-panel via the URL (reliable, no button hunt).
    _wait_for_editor(page, pptx_path, on_status, steps, t)
    base = (page.url or "").split("?")[0]
    _goto_if_needed(page, base + "?panel=scene&subPanel=voice", t)
    page.wait_for_timeout(3000)
    _first_visible(page, [page.get_by_text(re.compile(r"Voice Engine", re.I))], t)
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before setting voice.")

    # Voice Engine: initially the only combobox in the panel. Open + pick Fish.
    engine_combo = _visible_combobox(page, min(t, 15000))
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before opening voice engine.")
    _click_with_dom_fallback(engine_combo)
    page.wait_for_timeout(600)
    _pick_combobox_option(page, config.VOICE_ENGINE, t)
    page.wait_for_timeout(1200)
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear after setting voice engine.")
    if not _wait_for_combobox_value(page, config.VOICE_ENGINE):
        raise RuntimeError(f"Voice engine did not settle on '{config.VOICE_ENGINE}'.")
    _log(on_status, pptx_path, f"  voice engine -> {config.VOICE_ENGINE}", steps)

    # Model selector appears after choosing an engine. It's the combobox that
    # is NOT showing the engine value now.
    try:
        model_combo = _visible_combobox(
            page,
            min(t, 15000),
            exclude_text=config.VOICE_ENGINE,
        )
        if not _wait_for_draft_loading_clear(page):
            raise RuntimeError("Editor draft-loading overlay did not clear before opening voice model.")
        _click_with_dom_fallback(model_combo)
        page.wait_for_timeout(600)
        _pick_combobox_option(page, config.VOICE_MODEL, t)
        page.wait_for_timeout(800)
        if not _wait_for_draft_loading_clear(page):
            raise RuntimeError("Editor draft-loading overlay did not clear after setting voice model.")
        if not _wait_for_combobox_value(page, config.VOICE_MODEL):
            raise RuntimeError(f"Voice model did not settle on '{config.VOICE_MODEL}'.")
        _log(on_status, pptx_path, f"  voice model -> {config.VOICE_MODEL}", steps)
    except Exception as e:
        raise RuntimeError(f"Could not set model '{config.VOICE_MODEL}': {e}")

    # Apply/save the selected voice settings. HeyGen used to expose an
    # "Apply to all scenes" button here; newer editor builds show only
    # "Update default settings". Do not wait a full step timeout for the old
    # label, or the run appears stuck after selecting the model.
    default_scene_voice_from_scene2 = (
        getattr(config, "AVATAR_SCENES", "all") == "first"
        and getattr(config, "SET_DEFAULT_SCENE_VOICE", True)
    )
    if config.APPLY_TO_ALL_SCENES and default_scene_voice_from_scene2:
        _log(
            on_status,
            pptx_path,
            "  keeping avatar voice on scene 1; default voice will be updated from scene 2",
            steps,
        )
    elif config.APPLY_TO_ALL_SCENES:
        apply_candidates = [
            page.get_by_role("button", name=re.compile(r"Apply to all scenes", re.I)),
            page.get_by_text(re.compile(r"Apply to all scenes", re.I)),
        ]
        default_candidates = [
            page.get_by_role("button", name=re.compile(r"Update default settings", re.I)),
            page.get_by_text(re.compile(r"Update default settings", re.I)),
        ]
        try:
            if not _wait_for_draft_loading_clear(page):
                raise RuntimeError("Editor draft-loading overlay did not clear before saving voice settings.")
            _click_with_dom_fallback(_first_visible(page, apply_candidates, 5000))
            page.wait_for_timeout(1500)
            _log(on_status, pptx_path, "  applied voice to all scenes", steps)
        except PWTimeout:
            try:
                if not _wait_for_draft_loading_clear(page):
                    raise RuntimeError("Editor draft-loading overlay did not clear before saving voice settings.")
                _click_with_dom_fallback(_first_visible(page, default_candidates, 5000))
                page.wait_for_timeout(1500)
                _log(on_status, pptx_path, "  updated default voice settings", steps)
            except PWTimeout:
                raise RuntimeError(
                    "Voice settings were selected but neither Apply to all scenes "
                    "nor Update default settings was available."
                )


def _select_voice_from_modal(page: Page, voice_name: str, t: int) -> bool:
    """Select a named voice from the editor's Switch -> Select Voice modal."""
    _first_visible(page, [page.get_by_text(re.compile(r"^\s*Select Voice\s*$", re.I))], t)
    search = _first_visible(
        page,
        [
            page.get_by_placeholder(re.compile(r"Search voices|Search", re.I)),
            page.locator('input:visible').filter(has_text=re.compile("")).first,
        ],
        min(t, 10000),
    )
    search.fill("")
    search.type(voice_name, delay=25)
    page.wait_for_timeout(1800)

    clicked_row = page.evaluate(
        """
        (voiceName) => {
          const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
          const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
          const dialog = dialogs.find(d => /Select Voice/i.test(clean(d.innerText || "")));
          if (!dialog) return false;
          const rows = Array.from(dialog.querySelectorAll('div')).filter(el => {
            const text = clean(el.innerText || "");
            const r = el.getBoundingClientRect();
            return r.width > 300 && r.height >= 40 && text.includes(voiceName);
          });
          rows.sort((a, b) => {
            const ar = a.getBoundingClientRect();
            const br = b.getBoundingClientRect();
            return (ar.height - br.height) || (ar.width - br.width);
          });
          const row = rows[0];
          if (!row) return false;
          const r = row.getBoundingClientRect();
          const evInit = {
            bubbles: true,
            cancelable: true,
            clientX: r.x + r.width / 2,
            clientY: r.y + r.height / 2,
            view: window,
          };
          row.dispatchEvent(new PointerEvent("pointerdown", evInit));
          row.dispatchEvent(new MouseEvent("mousedown", evInit));
          row.dispatchEvent(new PointerEvent("pointerup", evInit));
          row.dispatchEvent(new MouseEvent("mouseup", evInit));
          row.dispatchEvent(new MouseEvent("click", evInit));
          return true;
        }
        """,
        voice_name,
    )
    if not clicked_row:
        voice_pat = re.compile(rf"\b{re.escape(voice_name)}\b", re.I)
        row_candidates = [
            page.locator('[role="dialog"] div').filter(has_text=voice_pat),
            page.get_by_text(voice_pat),
        ]
        row = _first_visible(page, row_candidates, min(t, 10000))
        box = row.bounding_box()
        if not box:
            raise RuntimeError(f"Filtered voice row '{voice_name}' was not visible.")
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.wait_for_timeout(1000)

    enabled = page.evaluate(
        """
        () => {
          const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
          const dialog = Array.from(document.querySelectorAll('[role="dialog"]')).find(
            d => /Select Voice/i.test(clean(d.innerText || ""))
          );
          if (!dialog) return false;
          const btn = Array.from(dialog.querySelectorAll('button')).find(
            el => /^Select voice$/i.test(clean(el.innerText || ""))
          );
          if (!btn || btn.disabled || btn.getAttribute("aria-disabled") === "true") return false;
          const r = btn.getBoundingClientRect();
          btn.dispatchEvent(new PointerEvent("pointerdown", {bubbles:true, cancelable:true, clientX:r.x+r.width/2, clientY:r.y+r.height/2, view:window}));
          btn.dispatchEvent(new MouseEvent("mousedown", {bubbles:true, cancelable:true, clientX:r.x+r.width/2, clientY:r.y+r.height/2, view:window}));
          btn.dispatchEvent(new PointerEvent("pointerup", {bubbles:true, cancelable:true, clientX:r.x+r.width/2, clientY:r.y+r.height/2, view:window}));
          btn.dispatchEvent(new MouseEvent("mouseup", {bubbles:true, cancelable:true, clientX:r.x+r.width/2, clientY:r.y+r.height/2, view:window}));
          btn.click();
          return true;
        }
        """
    )
    if not enabled:
        raise RuntimeError(f"Voice row '{voice_name}' did not enable the Select voice button.")
    page.wait_for_timeout(2200)
    try:
        page.locator('[role="dialog"]').filter(
            has_text=re.compile(r"Select Voice", re.I)
        ).wait_for(state="detached", timeout=min(t, 10000))
    except Exception:
        if page.locator('[role="dialog"]').filter(has_text=re.compile(r"Select Voice", re.I)).count() > 0:
            raise RuntimeError("Select Voice modal stayed open after clicking Select voice.")
    return page.get_by_text(re.compile(rf"\b{re.escape(voice_name)}\b", re.I)).count() > 0


def _set_voice_speed(page: Page, speed: float) -> bool:
    """Set the Edit Voice Speed slider by physically dragging its thumb.

    HeyGen's Radix slider does not accept value/aria mutations as real state
    changes, so click/drag the actual thumb and verify its screen position.
    """
    geom = page.evaluate(
        """
        (speed) => {
          const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
          const labelFor = (el) => {
            let text = "";
            let n = el;
            for (let i = 0; n && i < 6; i++, n = n.parentElement) {
              text += " " + clean(n.innerText);
            }
            return text;
          };
          const sliders = Array.from(document.querySelectorAll('[role="slider"]'));
          const thumb = sliders.find(el => /\\bSpeed\\b/i.test(labelFor(el)));
          if (!thumb) return {found: false};
          let track = thumb.parentElement;
          while (track && track.getBoundingClientRect().width < 40) {
            track = track.parentElement;
          }
          if (!track) return {found: false};
          const min = parseFloat(thumb.getAttribute("aria-valuemin") || "0.5");
          const max = parseFloat(thumb.getAttribute("aria-valuemax") || "1.5");
          const value = Math.max(min, Math.min(max, Number(speed)));
          const frac = Math.max(0, Math.min(1, (value - min) / (max - min)));
          const tr = track.getBoundingClientRect();
          const hr = thumb.getBoundingClientRect();
          return {
            found: true,
            value,
            frac,
            track: {x: tr.x, y: tr.y, w: tr.width, h: tr.height},
            thumb: {x: hr.x, y: hr.y, w: hr.width, h: hr.height},
          };
        }
        """,
        speed,
    )
    if not geom.get("found"):
        return False
    track = geom["track"]
    thumb = geom["thumb"]
    target_x = track["x"] + (track["w"] * geom["frac"])
    y = track["y"] + max(track["h"] / 2, 1)
    start_x = thumb["x"] + thumb["w"] / 2
    start_y = thumb["y"] + thumb["h"] / 2
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(target_x, y, steps=12)
    page.mouse.up()
    page.wait_for_timeout(900)
    after = page.evaluate(
        """
        () => {
          const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
          const labelFor = (el) => {
            let text = "";
            let n = el;
            for (let i = 0; n && i < 6; i++, n = n.parentElement) text += " " + clean(n.innerText);
            return text;
          };
          const thumb = Array.from(document.querySelectorAll('[role="slider"]')).find(
            el => /\\bSpeed\\b/i.test(labelFor(el))
          );
          if (!thumb) return {found: false};
          let track = thumb.parentElement;
          while (track && track.getBoundingClientRect().width < 40) track = track.parentElement;
          const tr = track.getBoundingClientRect();
          const hr = thumb.getBoundingClientRect();
          return {
            found: true,
            track: {x: tr.x, w: tr.width},
            thumbCenterX: hr.x + hr.width / 2,
            value: thumb.getAttribute("aria-valuenow"),
          };
        }
        """
    )
    if not after.get("found"):
        return False
    expected_x = after["track"]["x"] + after["track"]["w"] * geom["frac"]
    return abs(after["thumbCenterX"] - expected_x) <= 8


def _step_default_scene_voice(page: Page, pptx_path: str, on_status, steps):
    """In first-slide-avatar mode, set scene 2's voice as the default for the
    non-avatar scenes. This prevents scenes 2+ from inheriting HeyGen's random
    voice when scene 1 is the only scene with an avatar."""
    if not config.SET_VOICE:
        return
    if getattr(config, "AVATAR_SCENES", "all") != "first":
        return
    if not getattr(config, "SET_DEFAULT_SCENE_VOICE", True):
        return

    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    target_voice = getattr(config, "DEFAULT_SCENE_VOICE", "VA_VOICE.mp4")
    target_speed = float(getattr(config, "DEFAULT_SCENE_VOICE_SPEED", 1))
    _log(on_status, pptx_path, f"Step 5a: default scene voice -> {target_voice}", steps)

    _wait_for_editor(page, pptx_path, on_status, steps, t)
    base = (page.url or "").split("?")[0]
    # Open the voice subpanel BEFORE selecting scene 2. Navigating after the
    # scene click can reset HeyGen's active scene back to scene 1.
    _goto_if_needed(page, base + "?panel=scene&subPanel=voice", t, wait_after_ms=2500)
    _first_visible(page, [page.get_by_text(re.compile(r"^\s*Edit Voice\s*$", re.I))], t)
    _, scene_count = _wait_scene_items(page, timeout_ms=min(t, 12000))
    if scene_count <= 1:
        _log(on_status, pptx_path, "  only one scene detected; default scene voice not needed", steps)
        return
    if not _select_scene(page, 1, timeout_ms=min(t, 12000)):
        raise RuntimeError("Scene 2 could not be selected before default scene voice step.")
    _log(on_status, pptx_path, "  selected scene 2 for default voice", steps)
    page.wait_for_timeout(1500)
    _first_visible(page, [page.get_by_text(re.compile(r"^\s*Edit Voice\s*$", re.I))], t)
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before default scene voice step.")

    current_voice_present = page.get_by_text(
        re.compile(rf"\b{re.escape(target_voice)}\b", re.I)
    ).count() > 0
    if not current_voice_present:
        switch_candidates = [
            page.get_by_role("button", name=re.compile(r"^\s*Switch\s*$", re.I)),
            page.get_by_text(re.compile(r"^\s*Switch\s*$", re.I)),
        ]
        _click_with_dom_fallback(_first_visible(page, switch_candidates, min(t, 10000)))
        page.wait_for_timeout(1200)
        if not _select_voice_from_modal(page, target_voice, t):
            raise RuntimeError(f"Default scene voice '{target_voice}' was not selected.")
        _log(on_status, pptx_path, f"  voice -> {target_voice}", steps)
    else:
        _log(on_status, pptx_path, f"  voice already -> {target_voice}", steps)

    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before setting voice speed.")
    if not _set_voice_speed(page, target_speed):
        raise RuntimeError(f"Could not set default scene voice speed to {target_speed:g}.")
    page.wait_for_timeout(800)
    _log(on_status, pptx_path, f"  speed -> {target_speed:g}", steps)

    update_candidates = [
        page.get_by_role("button", name=re.compile(r"Update default settings", re.I)),
        page.get_by_text(re.compile(r"Update default settings", re.I)),
    ]
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before updating default voice settings.")
    _click_with_dom_fallback(_first_visible(page, update_candidates, min(t, 10000)))
    page.wait_for_timeout(1800)
    _log(on_status, pptx_path, "  updated default voice settings from scene 2", steps)
    # The requested voice/default update is complete at this point. Returning
    # from the voice route can briefly show HeyGen's full loading screen; that
    # cleanup race must not invalidate the completed settings. Motion is the
    # next editor step and already has robust scene-panel recovery of its own.
    restored = False
    try:
        _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=1200)
        if _wait_for_scene_panel(page, base, timeout_ms=min(t, 20000)):
            restored = _select_scene(page, 0, timeout_ms=min(t, 8000))
    except Exception:
        restored = False
    if restored:
        _log(on_status, pptx_path, "  returned to scene 1 after default voice update", steps)
    else:
        _diag_page(pptx_path, "default_voice_scene_restore_deferred", page)
        _log(on_status, pptx_path, "  scene 1 restore deferred to motion recovery", steps)


def _open_motion_menu(page, t: int):
    """Open the Motion Engine menu (button[aria-haspopup=menu] near the label,
    whose text is the current engine value like 'Avatar V')."""
    trigger = page.locator('button[aria-haspopup="menu"]').filter(
        has_text=re.compile(r"Avatar\s+(III|IV|VI|II|IX|XI|V|X|I)\b")
    )
    _click_with_dom_fallback(_first_visible(page, [trigger], t))


def _open_motion_menu_with_recovery(page, base: str, scene_index: int, t: int) -> None:
    """Open Motion Engine, remounting the scene home panel when it is absent."""
    last_error = None
    for attempt in range(3):
        try:
            _open_motion_menu(page, min(t, 6000))
            return
        except Exception as exc:
            last_error = exc
        if attempt == 2:
            break
        # A scene thumbnail may remain selected while the right-hand home panel
        # is blank/stale. Round-trip through Layers to force that panel to mount,
        # then explicitly reselect the intended scene and Avatar & Voice home.
        try:
            _open_layer_panel(page, min(t, 5000))
            page.wait_for_timeout(500)
            _return_to_scene_list(page, base, t)
            _select_scene(page, scene_index, timeout_ms=min(t, 8000))
            _open_avatar_voice_home_panel(page, timeout_ms=min(t, 8000))
            _wait_for_draft_loading_clear(page, timeout_ms=min(t, 8000))
        except Exception:
            pass
    raise RuntimeError(f"Motion Engine control did not recover: {last_error}")


_SCENE_ITEM_SELECTORS = [
    '[data-scene-item="true"]',
    '[data-pacific-component="SceneItem"]',
    '[data-pacific-component="SceneCard"]',
]


def _scene_items(page):
    """Current scene-list items. HeyGen has changed this wrapper a few times;
    return the first locator that actually has rows."""
    for selector in _SCENE_ITEM_SELECTORS:
        loc = page.locator(selector)
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            pass
    return page.locator(_SCENE_ITEM_SELECTORS[0])


def _wait_scene_items(page, timeout_ms: int = 12000):
    """Wait briefly for the scene strip to mount and return its locator/count.
    Do not silently sample once: after panel navigation HeyGen can take several
    seconds to remount the scene list, and a one-shot 0 turns multi-slide decks
    into `scene 1/1` for later steps."""
    deadline = time.time() + timeout_ms / 1000
    last = page.locator(_SCENE_ITEM_SELECTORS[0])
    while time.time() < deadline:
        loc = _scene_items(page)
        try:
            count = loc.count()
        except Exception:
            count = 0
        if count > 0:
            return loc, count
        last = loc
        try:
            page.wait_for_timeout(500)
        except Exception:
            break
    try:
        return last, last.count()
    except Exception:
        return last, 0


def _select_scene(page, index: int, timeout_ms: int = 12000) -> bool:
    scenes, count = _wait_scene_items(page, timeout_ms)
    if count <= index:
        return False
    sc = scenes.nth(index)

    def is_active(item) -> bool:
        """Best-effort check for HeyGen's currently selected timeline scene."""
        try:
            return bool(item.evaluate(
                """el => {
                  const truthy = value => value === 'true' || value === 'page' || value === 'active';
                  if (truthy(el.getAttribute('aria-selected')) ||
                      truthy(el.getAttribute('aria-current')) ||
                      truthy(el.getAttribute('data-selected')) ||
                      el.getAttribute('data-state') === 'active') return true;
                  const preview = el.querySelector(
                    '[data-pacific-component="TimelineScenePreview"]'
                  );
                  return Boolean(preview &&
                    Array.from(preview.classList).some(name =>
                      name === 'tw-outline-current' || name === 'outline-current'
                    ));
                }"""
            ))
        except Exception:
            return False

    # Navigating back to ?panel=scene often activates scene 1 before the strip
    # becomes safely clickable. Treat that as success instead of failing a
    # completed editor step on an unnecessary re-click.
    if is_active(sc):
        return True
    try:
        sc.scroll_into_view_if_needed()
        _click_with_dom_fallback(sc)
        page.wait_for_timeout(900)
        return True
    except Exception:
        # A click can be committed by the DOM fallback even when Playwright
        # subsequently reports a detached/background-tab error. Reacquire the
        # row and accept it if HeyGen now marks the requested scene active.
        try:
            page.wait_for_timeout(500)
            current, current_count = _wait_scene_items(page, min(timeout_ms, 3000))
            return current_count > index and is_active(current.nth(index))
        except Exception:
            return False


def _return_to_scene_list(page, base: str, t: int) -> bool:
    """Recover the scene strip after the layer/image panel was opened.
    Prefer closing/toggling panels in-place; use a route navigation only as a
    fallback because repeated full panel reloads are slow and can race saves."""
    _close_image_dialog(page)
    try:
        layers = _layer_entries(page)
        if layers.count() > 0:
            btn = page.locator('[data-test-id="layer-menu-button"]')
            if btn.count():
                _click_with_dom_fallback(btn.first)
                page.wait_for_timeout(700)
    except Exception:
        pass
    _, count = _wait_scene_items(page, 4000)
    if count > 0:
        return True
    _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=1200)
    _, count = _wait_scene_items(page, 8000)
    return count > 0


def _step_motion(page: Page, pptx_path: str, on_status, steps):
    """Set Motion Engine -> Avatar III for EVERY scene (no apply-to-all exists,
    so we iterate scenes and set each one)."""
    if not config.SET_MOTION:
        return
    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    first_only = getattr(config, "AVATAR_SCENES", "all") == "first"
    scope = "scene 1" if first_only else "all scenes"
    _log(on_status, pptx_path, f"Step 6: Motion Engine -> {config.MOTION_ENGINE} ({scope})", steps)

    try:
        page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
    except PWTimeout:
        raise RuntimeError("Editor (create-v4) not open for motion step.")
    base = (page.url or "").split("?")[0]
    if "subPanel=voice" in (page.url or ""):
        _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=1200)
    if not _wait_for_scene_panel(page, base):
        raise RuntimeError("Editor scene panel did not load before motion step.")
    if not _wait_for_draft_loading_clear(page):
        raise RuntimeError("Editor draft-loading overlay did not clear before motion step.")

    # Exact-match the target menu item (avoid 'Avatar IV'/'Avatar V' collisions).
    target = config.MOTION_ENGINE  # e.g. "Avatar III"
    item_pat = re.compile(rf"^\s*{re.escape(target)}\b")

    scenes, n = _wait_scene_items(page)
    if n == 0:
        n = 1  # single-scene deck with no list; just set the current one
        _log(on_status, pptx_path, "  (no scene list found; setting current scene)", steps)
    _diag_page(pptx_path, "motion_step_ready", page, detected_scenes=n, scope=scope)

    scene_limit = min(n, 1) if first_only else n
    for i in range(scene_limit):
        # Select scene i (skip if there's no list).
        if n > 1 and not _select_scene(page, i):
            raise RuntimeError(f"Scene {i+1}/{n} was not selectable for motion.")

        # In first-scene-only mode HeyGen can discard the just-added avatar
        # while the voice/default-voice panels remount. Motion Engine does not
        # exist for a No Avatar scene, so restore the avatar before looking for
        # the control instead of retrying an impossible selector.
        if first_only and i == 0 and not _editor_avatar_present(page):
            _diag_page(pptx_path, "motion_avatar_missing", page, scene_index=i)
            _log(on_status, pptx_path, "  scene 1 avatar missing; restoring before motion", steps)
            _step_add_editor_avatar(page, pptx_path, on_status, steps)
            _diag_page(pptx_path, "motion_avatar_restored", page, scene_index=i)

        # Open Motion Engine menu and pick the target.
        if not _wait_for_draft_loading_clear(page):
            raise RuntimeError(f"Draft-loading overlay did not clear for motion scene {i+1}/{n}.")
        try:
            _open_motion_menu_with_recovery(page, base, i, t)
        except Exception as exc:
            _diag_page(
                pptx_path,
                "motion_control_failed",
                page,
                scene_index=i,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        page.wait_for_timeout(500)
        item = page.get_by_role("menuitem", name=item_pat)
        _click_with_dom_fallback(_first_visible(page, [item, page.get_by_text(item_pat)], t))
        page.wait_for_timeout(700)
        selected = page.locator('button[aria-haspopup="menu"]').filter(
            has_text=re.compile(rf"^\s*{re.escape(target)}\s*$", re.I)
        )
        if selected.count() == 0:
            raise RuntimeError(f"Motion engine did not settle on '{target}' for scene {i+1}/{n}.")
        _log(on_status, pptx_path, f"  scene {i+1}/{n}: motion -> {target}", steps)


def _ps_section(page):
    """The 'Position & Size' section of the Image detail panel."""
    return page.locator('[data-pacific-component="ContextToolbarSection"]').filter(
        has_text=re.compile(r"Position\s*&\s*Size", re.I))


def _field_input(page, letter: str):
    """Input for a Position & Size field ('X'/'Y'/'W'/'H'), located relative to
    its letter label (ids are dynamic)."""
    sec = _ps_section(page)
    return sec.locator(f'xpath=.//*[normalize-space(text())="{letter}"]/following::input[1]').first


def _wh_inputs(page):
    return _field_input(page, "W"), _field_input(page, "H")


def _read_field(page, letter: str):
    try:
        if _ps_section(page).count() == 0:
            return None
        v = _field_input(page, letter).input_value()
        return int(float(v)) if v not in ("", None) else None
    except Exception:
        return None


def _read_w(page):
    """Current W value if the Image Position&Size panel is open, else None."""
    return _read_field(page, "W")


def _position_size_looks_like_avatar(page) -> bool:
    """True when the open Position & Size panel is for an avatar, not the slide."""
    w = _read_field(page, "W")
    h = _read_field(page, "H")
    return _dimensions_look_like_avatar(w, h)


def _dimensions_look_like_avatar(w: Optional[int], h: Optional[int]) -> bool:
    """Distinguish avatar geometry from the full-slide image geometry."""
    if w is None or h is None:
        return False
    # Imported avatars are often already small. Editor-added avatars start as a
    # large centered square (about 1065x1065). The slide itself is 1920x1080.
    if w < 1000:
        return True
    return abs(w - h) <= 8 and w < 1600


def _wait_position_size_values(page, timeout_ms: int = 5000):
    """Wait for HeyGen's late-mounted Position & Size inputs.

    The panel shell and resize handles can appear before its controlled W/H
    inputs. Sampling immediately made a valid avatar layer look absent and was
    the dominant source of false sizing failures in background tabs.
    """
    deadline = time.time() + max(0, timeout_ms) / 1000.0
    while time.time() < deadline:
        w = _read_field(page, "W")
        h = _read_field(page, "H")
        if w is not None and h is not None:
            return w, h
        page.wait_for_timeout(250)
    w = _read_field(page, "W")
    h = _read_field(page, "H")
    return (w, h) if w is not None and h is not None else None


def _open_layer_panel(page, t: int):
    """Open the layer list via the Layers toolbar button
    (data-test-id="layer-menu-button"). It's a TOGGLE — click once only if the
    list isn't already showing. Returns the LayerPreviewDisplay locator."""
    layers = page.locator('[data-pacific-component="LayerPreviewDisplay"]')
    if layers.count() == 0:
        btn = page.locator('[data-test-id="layer-menu-button"]')
        try:
            if btn.count():
                _click_with_dom_fallback(btn.first)
                layers.first.wait_for(state="visible", timeout=min(t, 5000))
        except Exception:
            pass
    return layers


def _fill_field(page, letter: str, value: int, tol: int = 1, attempts: int = 4) -> bool:
    """Fill a Position & Size field and verify the controlled input accepted it."""
    for _ in range(attempts):
        try:
            inp = _field_input(page, letter)
            inp.click()
            inp.fill(str(value))
            inp.press("Enter")
            inp.evaluate("el => el.blur()")
            page.wait_for_timeout(650)
            got = _read_field(page, letter)
            if got is not None and abs(got - value) <= tol:
                _diag(
                    None,
                    "field_committed_via_fill",
                    field=letter,
                    requested=value,
                    observed=got,
                )
                return True
            inp.click()
            page.keyboard.press("Meta+A")
            page.keyboard.press("Control+A")
            inp.type(str(value), delay=15)
            inp.press("Enter")
            inp.evaluate("el => el.blur()")
            page.wait_for_timeout(650)
            got = _read_field(page, letter)
            if got is not None and abs(got - value) <= tol:
                _diag(
                    None,
                    "field_committed_via_type",
                    field=letter,
                    requested=value,
                    observed=got,
                )
                return True
            # Final background-safe path: update the native input value and
            # dispatch the same bubbling events React observes. This avoids a
            # third actionability-dependent mouse/keyboard sequence when the
            # tab is occluded, while the read-back below still rejects edits
            # that HeyGen did not commit.
            inp.evaluate(
                """(el, value) => {
                  const old = el.value;
                  const setter = Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype, 'value'
                  ).set;
                  setter.call(el, String(value));
                  if (el._valueTracker) el._valueTracker.setValue(old);
                  el.dispatchEvent(new InputEvent('input', {
                    bubbles: true,
                    inputType: 'insertText',
                    data: String(value),
                  }));
                  el.dispatchEvent(new Event('change', {bubbles: true}));
                  el.dispatchEvent(new FocusEvent('blur', {bubbles: true}));
                }""",
                value,
            )
            page.wait_for_timeout(750)
            got = _read_field(page, letter)
            if got is not None and abs(got - value) <= tol:
                _diag(
                    None,
                    "field_committed_via_dom",
                    field=letter,
                    requested=value,
                    observed=got,
                )
                return True
        except Exception:
            pass
        page.wait_for_timeout(350)
    _diag_page(
        None,
        "field_commit_failed",
        page,
        field=letter,
        requested=value,
        observed=_read_field(page, letter),
        attempts=attempts,
    )
    return False


def _drag_resize_avatar(page, target_w: int, target_h: int, tol: int = 2, max_iter: int = 40) -> bool:
    """Free-resize the avatar by DRAGGING its SE handle (the W/H fields are
    aspect-locked when typed, but dragging resizes freely). Uses the live W/H
    fields as feedback to converge on target_w x target_h. Requires the moveable
    handles to be present (click the avatar on canvas first)."""
    se = page.locator('.moveable-control.moveable-se').first
    nw = page.locator('.moveable-control.moveable-nw').first
    if se.count() == 0:
        return False
    for _ in range(max_iter):
        w = _read_field(page, "W")
        h = _read_field(page, "H")
        if w is None or h is None:
            return False
        if abs(w - target_w) <= tol and abs(h - target_h) <= tol:
            return True
        seb = se.bounding_box()
        nwb = nw.bounding_box()
        if not seb or not nwb:
            return False
        screen_w = max(6.0, seb["x"] - nwb["x"])       # box width in screen px
        screen_h = max(6.0, seb["y"] - nwb["y"])
        sx = screen_w / max(1, w)                       # screen px per logical px
        sy = screen_h / max(1, h)
        hx = seb["x"] + seb["width"] / 2
        hy = seb["y"] + seb["height"] / 2
        dx = -(w - target_w) * sx                       # move left to shrink W
        dy = -(h - target_h) * sy                       # move up to shrink H
        dx = max(-60.0, min(60.0, dx))
        dy = max(-60.0, min(60.0, dy))
        if abs(dx) < 1 and abs(dy) < 1:
            break
        page.mouse.move(hx, hy)
        page.mouse.down()
        page.mouse.move(hx + dx, hy + dy, steps=6)
        page.mouse.up()
        page.wait_for_timeout(250)
    w = _read_field(page, "W"); h = _read_field(page, "H")
    return w is not None and abs(w - target_w) <= tol and abs(h - target_h) <= tol


def _set_square_size_by_fields(page, target: int, tol: int = 2) -> bool:
    """Background-safe fallback for a square avatar's locked W/H fields.

    Recent HeyGen builds preserve a square aspect ratio when either dimension
    is committed. Try each field and verify both dimensions after every edit;
    never accept the helper's boolean without reading the resulting geometry.
    """
    for letter in ("W", "H"):
        _fill_field(page, letter, target, tol=tol, attempts=2)
        w = _read_field(page, "W")
        h = _read_field(page, "H")
        if (
            w is not None and h is not None
            and abs(w - target) <= tol and abs(h - target) <= tol
        ):
            return True
    return False


def _set_wh(page, target: int):
    """Resize the avatar to target x target by DRAGGING (free resize), then set
    X/Y by field. Typing W/H is aspect-locked, so we drag instead. The avatar is
    already selected via the layer panel, so its moveable handles should be on
    the canvas — do NOT click the canvas (that grabs the full-slide image)."""
    _drag_resize_avatar(page, target, target)
    w = _read_field(page, "W")
    h = _read_field(page, "H")
    size_matches = (
        w is not None and h is not None
        and abs(w - target) <= 2 and abs(h - target) <= 2
    )
    _diag(
        None,
        "avatar_size_after_drag",
        target=target,
        observed_w=w,
        observed_h=h,
        size_matches=size_matches,
    )
    if not size_matches:
        size_matches = _set_square_size_by_fields(page, target)
        _diag(
            None,
            "avatar_size_after_field_fallback",
            target=target,
            size_matches=size_matches,
        )
    if not config.SET_POSITION:
        return size_matches

    # Do not move a failed large resize to the requested bottom-right position:
    # that can push most of the avatar off-canvas and make the outer retry less
    # likely to reacquire it.
    if not size_matches:
        return False

    # X/Y are not aspect-locked. Keep all edits in the already-selected avatar
    # panel: closing and reopening here can select the slide or reset a correct
    # 210x210 avatar to HeyGen's large centered default.
    for _ in range(3):
        _fill_field(page, "X", config.AVATAR_X)
        _fill_field(page, "Y", config.AVATAR_Y)
        x = _read_field(page, "X")
        y = _read_field(page, "Y")
        # The live Position & Size values are authoritative. The drag/fill
        # helpers can return false after their action was already committed in
        # a throttled background tab (confirmed by failure screenshots).
        if (
            x == config.AVATAR_X and y == config.AVATAR_Y
        ):
            return True
        page.wait_for_timeout(600)

    final_x = _read_field(page, "X")
    final_y = _read_field(page, "Y")
    return final_x == config.AVATAR_X and final_y == config.AVATAR_Y


def _click_avatar_image(page) -> bool:
    """Click the avatar on the canvas, identified by its image asset id
    (AVATAR_LOOK_MATCH is in the avatar <img> src). The <img> overflows its clip
    box, so we click the center of the clip container (overflow:hidden ancestor),
    NOT the img rect — otherwise the click lands on the slide behind it."""
    match = getattr(config, "AVATAR_LOOK_MATCH", "").strip()
    if not match:
        return False
    rect = page.evaluate(
        """(match) => {
            const imgs = [...document.querySelectorAll('img')]
              .filter(i => (i.getAttribute('src') || '').includes(match));
            let best = null, bestArea = 0;
            for (const img of imgs) {
              // Walk up to the clipping container (overflow hidden, bounded).
              let el = img.parentElement, clip = null, hops = 0;
              while (el && hops < 8) {
                const cs = getComputedStyle(el);
                if ((cs.overflow === 'hidden' || cs.overflowX === 'hidden' || cs.overflowY === 'hidden')
                    && el.getBoundingClientRect().width > 20) { clip = el; break; }
                el = el.parentElement; hops++;
              }
              const target = clip || img;
              const r = target.getBoundingClientRect();
              if (r.width < 20 || r.height < 20) continue;
              const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
              if (cx < 0 || cy < 0 || cx > innerWidth || cy > innerHeight) continue;
              const area = r.width * r.height;
              if (area > bestArea) { bestArea = area; best = { x: cx, y: cy }; }
            }
            return best;
        }""",
        match,
    )
    if not rect:
        return False
    page.mouse.click(rect["x"], rect["y"])
    page.wait_for_timeout(1300)
    return True


def _close_image_dialog(page):
    """Close the Image detail dialog so the layer list returns. The close X is an
    <svg> (CloseIcon) at the panel's top-right — svg visibility/actionability
    checks are unreliable, so click it by its bounding-box coordinates."""
    # 1) CloseIcon by coordinates (if present).
    close = page.locator('[data-pacific-component="CloseIcon"]')
    try:
        if close.count():
            b = close.first.bounding_box()
            if b and b["width"] > 0:
                page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
                page.wait_for_timeout(700)
                return True
    except Exception:
        pass
    # 2) The X is an <svg> at the top-right of the image toolbar container —
    #    click that corner directly.
    cont = page.locator('[data-pacific-component="ContextToolbarContentContainer"]')
    try:
        if cont.count():
            b = cont.first.bounding_box()
            if b:
                page.mouse.click(b["x"] + b["width"] - 22, b["y"] + 22)
                page.wait_for_timeout(700)
                return True
    except Exception:
        pass
    # 3) Escape.
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception:
        pass
    return False


def _layer_entries(page):
    return page.locator('[data-pacific-component="LayerPreviewDisplay"]')


def _open_avatar_dialog(page, t: int) -> bool:
    """Open the AVATAR image dialog on the CURRENT scene (Position & Size with
    W < 1000). Uses the buggy-UI sequence: clicking the canvas/avatar layer does
    nothing until the slide layer's dialog has been opened+closed once."""
    existing = (
        _wait_position_size_values(page, timeout_ms=1000)
        if _ps_section(page).count() > 0 else None
    )
    if existing and _dimensions_look_like_avatar(*existing):
        return True
    if _open_layer_panel(page, t).count() == 0:
        return False
    n = _layer_entries(page).count()

    # Phase 1 — PRIME: open the layer that opens a dialog (the slide), close it.
    primed = False
    for i in range(n):
        ll = _open_layer_panel(page, t)
        if ll.count() <= i:
            break
        try:
            _click_with_dom_fallback(ll.nth(i))
        except Exception:
            continue
        # Background editor panels commonly take 2-4 seconds to mount. Wait for
        # the controlled values instead of sampling after a fixed 1.3 seconds.
        if _wait_position_size_values(page, timeout_ms=min(t, 6000)):
            _close_image_dialog(page)
            primed = True
            break
    if not primed:
        return False

    # Phase 2 — now the avatar layer's dialog opens too. Find W < 1000.
    n = _open_layer_panel(page, t).count()
    for i in range(n):
        ll = _open_layer_panel(page, t)
        if ll.count() <= i:
            break
        try:
            _click_with_dom_fallback(ll.nth(i))
        except Exception:
            continue
        dimensions = _wait_position_size_values(page, timeout_ms=min(t, 6000))
        if dimensions and _dimensions_look_like_avatar(*dimensions):
            return True
        _close_image_dialog(page)
    return False


def _select_avatar_layer_and_size(page, target: int, t: int) -> bool:
    """Open the avatar dialog and set its Position & Size."""
    if not _open_avatar_dialog(page, t):
        return False
    return _set_wh(page, target)


def _step_size(page: Page, pptx_path: str, on_status, steps):
    """Set the avatar image tile size to TILE_SIZE_PX via the Image panel's
    numeric W/H fields (selected reliably from the layer list). Uses 'Apply to
    all' if enabled, else loops scenes."""
    if not config.SET_TILE_SIZE:
        return
    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    target = config.TILE_SIZE_PX
    first_only = getattr(config, "AVATAR_SCENES", "all") == "first"
    scope = "scene 1" if first_only else "all scenes"
    _log(on_status, pptx_path, f"Step 6a: tile size -> {target}x{target} ({scope})", steps)

    try:
        page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
    except PWTimeout:
        raise RuntimeError("Editor (create-v4) not open for size step.")

    # Ensure the editor scene view (canvas) is showing.
    base = (page.url or "").split("?")[0]
    if "panel=scene" not in (page.url or ""):
        _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=2500)

    if config.APPLY_SIZE_TO_ALL:
        # Size the avatar on the first scene, then apply to all scenes.
        if not _select_avatar_layer_and_size(page, target, t):
            raise RuntimeError("Avatar layer not found in layer panel.")
        applied = False
        try:
            btn = page.get_by_text(re.compile(r"^\s*Apply to all\s*$", re.I))
            if btn.count() and btn.first.is_visible():
                _click_with_dom_fallback(btn.first)
                page.wait_for_timeout(1200)
                applied = True
        except Exception:
            pass
        if not applied:
            raise RuntimeError("Avatar size was set, but Apply to all was not available.")
        _log(on_status, pptx_path,
             f"  avatar W/H -> {target}  + applied to all",
             steps)
        return

    # Per-scene fallback.
    base = (page.url or "").split("?")[0]
    if not _wait_for_scene_panel(page, base):
        raise RuntimeError("Editor scene panel did not load before avatar sizing.")
    _, scene_count = _wait_scene_items(page)
    if scene_count == 0:
        scene_count = 1
        _log(on_status, pptx_path, "  (no scene list found; sizing current scene only)", steps)
    else:
        _log(on_status, pptx_path, f"  detected {scene_count} scene(s) for sizing", steps)

    ok = 0
    scene_limit = min(scene_count, 1) if first_only else scene_count
    for i in range(scene_limit):
        # The layer/image dialog hides or replaces the scene strip. Recover it
        # in-place between scenes; only fall back to route navigation if HeyGen
        # will not show the scene list again.
        if scene_count > 1:
            if i > 0 and not _return_to_scene_list(page, base, t):
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: scene list not found", steps)
                continue
            # Scene 1 is already active after the motion step. HeyGen can make
            # the active thumbnail briefly unclickable, so do not block sizing
            # on re-clicking it.
            if i > 0 and not _select_scene(page, i):
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: scene item not selectable", steps)
                continue
        try:
            _diag(
                pptx_path,
                "avatar_size_scene_start",
                scene_index=i,
                scene_count=scene_count,
                target=target,
            )
            if _select_avatar_layer_and_size(page, target, t):
                ok += 1
                pos = ""
                if config.SET_POSITION:
                    pos = f", X/Y -> {_read_field(page, 'X')}/{_read_field(page, 'Y')}"
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar W/H -> {target}{pos}", steps)
                _diag(
                    pptx_path,
                    "avatar_size_scene_success",
                    scene_index=i,
                    target=target,
                )
                _close_image_dialog(page)
            else:
                pos = ""
                if config.SET_POSITION:
                    pos = (
                        f" (W/H read {_read_field(page, 'W')}/{_read_field(page, 'H')}, "
                        f"X/Y read {_read_field(page, 'X')}/{_read_field(page, 'Y')})"
                    )
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar size/position failed{pos}", steps)
                _diag_page(
                    pptx_path,
                    "avatar_size_scene_failed",
                    page,
                    scene_index=i,
                    target=target,
                )
                _close_image_dialog(page)
        except Exception as e:
            _diag_page(
                pptx_path,
                "avatar_size_scene_exception",
                page,
                scene_index=i,
                target=target,
                error=f"{type(e).__name__}: {e}",
            )
            _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: size failed ({e})", steps)
    if ok != scene_limit:
        raise RuntimeError(f"Sized avatar on {ok}/{scene_limit} targeted scene(s).")


def _confirm_possible_delete(page):
    for label in ("Delete", "Remove", "Confirm", "OK"):
        try:
            btn = page.get_by_role("button", name=re.compile(rf"^\s*{label}\s*$", re.I))
            if btn.count() and btn.first.is_visible():
                _click_with_dom_fallback(btn.first)
                page.wait_for_timeout(700)
                return True
        except Exception:
            continue
    return False


def _delete_selected_avatar(page) -> bool:
    """Delete the currently selected avatar layer in the editor."""
    try:
        page.keyboard.press("Delete")
        page.wait_for_timeout(900)
        _confirm_possible_delete(page)
    except Exception:
        pass
    try:
        if _ps_section(page).count() == 0:
            return True
    except Exception:
        pass
    try:
        page.keyboard.press("Backspace")
        page.wait_for_timeout(900)
        _confirm_possible_delete(page)
    except Exception:
        pass
    try:
        return _ps_section(page).count() == 0
    except Exception:
        return True


def _step_delete_non_first_avatars(page: Page, pptx_path: str, on_status, steps):
    """Keep avatar on slide/scene 1 only by deleting avatar layers from scenes 2+."""
    if getattr(config, "AVATAR_SCENES", "all") != "first":
        return
    t = min(config.STEP_TIMEOUT_MS, config.EDITOR_STEP_TIMEOUT_MS)
    _log(on_status, pptx_path, "Step 6b: deleting avatar from scenes 2+", steps)

    try:
        page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
    except PWTimeout:
        raise RuntimeError("Editor (create-v4) not open for avatar delete step.")

    base = (page.url or "").split("?")[0]
    if not _wait_for_scene_panel(page, base):
        raise RuntimeError("Editor scene panel did not load before avatar delete step.")
    _, scene_count = _wait_scene_items(page)
    if scene_count <= 1:
        _log(on_status, pptx_path, "  only one scene detected; nothing to delete", steps)
        return

    deleted = 0
    already_clear = 0
    skipped = 0
    for i in range(1, scene_count):
        if i > 1 and not _return_to_scene_list(page, base, t):
            _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: scene list not found", steps)
            skipped += 1
            continue
        if not _select_scene(page, i):
            _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: scene item not selectable", steps)
            skipped += 1
            continue
        try:
            if not _open_avatar_dialog(page, t):
                if _editor_no_avatar_visible(page) or not _editor_avatar_present(page):
                    _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar already absent", steps)
                    already_clear += 1
                else:
                    _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar layer did not open", steps)
                    skipped += 1
                _close_image_dialog(page)
                continue
            if _delete_selected_avatar(page):
                deleted += 1
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar deleted", steps)
            else:
                skipped += 1
                _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar delete not confirmed", steps)
            _close_image_dialog(page)
        except Exception as e:
            skipped += 1
            _log(on_status, pptx_path, f"  scene {i+1}/{scene_count}: avatar delete failed ({e})", steps)
            _close_image_dialog(page)

    expected = scene_count - 1
    completed = deleted + already_clear
    if skipped > 0 or completed != expected:
        raise RuntimeError(
            f"Removed or confirmed absent avatars on {completed}/{expected} non-first scene(s)."
        )


def _step_radius(page: Page, pptx_path: str, on_status, steps):
    """Set the avatar Radius (px) on every scene. The control is a text input
    (the box next to the Radius slider), located relative to the 'Radius' label
    so we don't depend on its dynamic radix id."""
    if not config.SET_RADIUS:
        return
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, f"Step 7: Radius -> {config.RADIUS_PX}px (all scenes)", steps)

    try:
        page.wait_for_url(re.compile(r"/create-v4/"), timeout=t)
    except PWTimeout:
        raise RuntimeError("Editor (create-v4) not open for radius step.")
    base = (page.url or "").split("?")[0]
    _goto_if_needed(page, base + "?panel=scene", t, wait_after_ms=3000)

    # The Radius input is the first <input> after the "Radius" label. The Zoom
    # input comes later, so following::input[1] is unambiguous.
    radius_xpath = 'xpath=//*[normalize-space(text())="Radius"]/following::input[1]'
    value = str(config.RADIUS_PX)

    scenes = page.locator('[data-scene-item="true"]')
    n = scenes.count()
    if n == 0:
        n = 1
        _log(on_status, pptx_path, "  (no scene list found; setting current scene)", steps)

    set_count = 0
    for i in range(n):
        if page.locator('[data-scene-item="true"]').count() > i:
            try:
                sc = page.locator('[data-scene-item="true"]').nth(i)
                sc.scroll_into_view_if_needed()
                sc.click()
                page.wait_for_timeout(900)
            except Exception:
                pass
        try:
            inp = page.locator(radius_xpath).first
            inp.wait_for(state="visible", timeout=8000)
            inp.click()
            inp.fill(value)
            inp.press("Enter")
            inp.press("Tab")  # commit on blur
            page.wait_for_timeout(500)
            set_count += 1
            _log(on_status, pptx_path, f"  scene {i+1}/{n}: radius -> {value}px", steps)
        except Exception as e:
            _log(on_status, pptx_path, f"  scene {i+1}/{n}: radius input not found ({e})", steps)

    if set_count != n:
        raise RuntimeError(f"Set radius on {set_count}/{n} scene(s).")


def _set_resolution(page: Page, resolution: str, timeout: int):
    """Pick the target resolution in the Generate dialog.

    The resolution control is an animated portal popover. If background tabs
    stop rendering it reliably, use DOM fallbacks rather than foregrounding
    Chrome and interrupting the user's work.
    """
    res_pat = re.compile(rf"^\s*{re.escape(resolution)}\s*$", re.I)
    res_combo = page.get_by_role("combobox").filter(
        has_text=re.compile(r"\d+p|4k|2k", re.I))

    def _current():
        try:
            return res_combo.first.inner_text() if res_combo.count() else ""
        except Exception:
            return ""

    # Already on the target value? (HeyGen may remember the last-used one.)
    if res_pat.search(_current() or ""):
        return

    last_err = None
    for _ in range(4):
        page.wait_for_timeout(300)
        try:
            _first_visible(page, [res_combo], 8000).click()
            page.wait_for_timeout(500)
            opt = _first_visible(page, [
                page.get_by_role("option", name=res_pat),
                page.get_by_role("listbox").get_by_text(res_pat),
                page.get_by_text(res_pat),
            ], 8000)
            try:
                opt.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            opt.click()
            page.wait_for_timeout(400)
            if res_pat.search(_current() or ""):   # confirm it actually changed
                return
        except PWTimeout as e:
            last_err = e
            try:                                    # close half-open popover
                page.keyboard.press("Escape")
            except Exception:
                pass
            page.wait_for_timeout(400)
    raise PWTimeout(
        f"resolution '{resolution}' option never became selectable "
        f"(dropdown did not render): {last_err}")


def _step_generate(page: Page, pptx_path: str, on_status, steps):
    """Submit the render: Generate -> Resolution (4k) -> destination folder
    (walks config.DEST_FOLDERS, e.g. arjun/ccfa/<sub>, any depth) -> Confirm
    -> Submit. Dry-run stops before Submit."""
    if not config.SUBMIT_JOB:
        return
    t = config.STEP_TIMEOUT_MS
    _log(on_status, pptx_path, "Step 7: generate/submit", steps)

    # Some HeyGen popovers are animated portals. Keep the job in the background;
    # DOM fallbacks handle throttled tabs without activating Chrome.
    page.wait_for_timeout(300)

    # 1. Open the submit dialog.
    _first_visible(page, [page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I))], t).click()
    _first_visible(page, [page.get_by_text(re.compile(r"Resolution", re.I))], t)
    page.wait_for_timeout(800)

    # 2. Resolution -> config.RESOLUTION (robust to background-tab throttling).
    _set_resolution(page, config.RESOLUTION, t)
    _log(on_status, pptx_path, f"  resolution -> {config.RESOLUTION}", steps)

    # 3. Destination folder: open the "Save to" picker. Target the button by its
    #    "Save to" LABEL, not its current value — HeyGen remembers the last-used
    #    folder, so the button text isn't always "My Projects".
    save_to = page.locator('xpath=//*[normalize-space(text())="Save to"]/following::*[@role="button"][1]')
    _first_visible(page, [
        save_to,
        page.get_by_role("button", name=re.compile(r"My Projects|Projects|arjun|ccfa", re.I)),
    ], t).click()
    page.wait_for_timeout(900)
    # The picker is an expandable tree. Expand each parent to reveal the next
    # child, then select the final folder. Clicking an already-expanded folder
    # COLLAPSES it, so only click a parent if its child isn't already visible.
    def _row(name):
        return page.locator('[data-pacific-component="FolderRow"]').filter(
            has_text=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I))

    def _vis(name):
        r = _row(name)
        try:
            return r.count() > 0 and r.first.is_visible()
        except Exception:
            return False

    def _expand(name):
        """Expand a folder by clicking its LEFTMOST button (the chevron)."""
        try:
            row = _row(name).first
            btns = row.locator("button")
            best_i, best_x = None, None
            for i in range(btns.count()):
                b = btns.nth(i).bounding_box()
                if b and (best_x is None or b["x"] < best_x):
                    best_x, best_i = b["x"], i
            if best_i is not None:
                btns.nth(best_i).click()
                return True
        except Exception:
            pass
        return False

    path = config.DEST_FOLDERS
    for i in range(len(path) - 1):
        parent, child = path[i], path[i + 1]
        if _vis(child):
            continue                                   # already expanded
        try:
            _first_visible(page, [_row(parent)], 8000)
        except PWTimeout:
            _log(on_status, pptx_path, f"  folder '{parent}' not found", steps)
            continue
        _expand(parent)                                # click chevron
        page.wait_for_timeout(900)
    # Select the destination (last) folder by clicking its row.
    try:
        _first_visible(page, [_row(path[-1])], 8000).click()
        page.wait_for_timeout(600)
        _log(on_status, pptx_path, f"  selected folder '{path[-1]}'", steps)
    except PWTimeout:
        _log(on_status, pptx_path, f"  destination folder '{path[-1]}' not found", steps)
    # Confirm the folder selection.
    try:
        conf = page.get_by_role("button", name=re.compile(r"^\s*Confirm\s*$", re.I))
        _first_visible(page, [conf], 8000).click()
        page.wait_for_timeout(700)
    except PWTimeout:
        pass
    _log(on_status, pptx_path, f"  destination -> {'/'.join(config.DEST_FOLDERS)}", steps)

    # 4. Submit (unless dry-run).
    if config.SUBMIT_DRY_RUN:
        _log(on_status, pptx_path, "  DRY RUN — not clicking Submit", steps)
        return
    _log(on_status, pptx_path, "  clicking Submit", steps)
    _first_visible(page, [page.get_by_role("button", name=re.compile(r"^\s*Submit\s*$", re.I))], t).click()
    page.wait_for_timeout(2500)
    _log(on_status, pptx_path, "  ✅ submitted", steps)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _dump_failure(page: Page, pptx_path: str, steps: List[str]) -> Optional[str]:
    """Save a screenshot + HTML of the current page for debugging."""
    try:
        import datetime as _dt
        out = Path(__file__).parent / "selectors_dump" / "failures"
        out.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        base = out / f"{stamp}_{Path(pptx_path).stem[:40]}"
        try:
            page.screenshot(path=str(base) + ".png", full_page=True)
        except Exception:
            pass
        try:
            (Path(str(base) + ".html")).write_text(page.content())
        except Exception:
            pass
        (Path(str(base) + ".log")).write_text(
            f"url: {page.url}\n\n" + "\n".join(steps)
        )
        steps.append(f"  (failure dump saved: {base}.png / .html)")
        return str(base)
    except Exception:
        return None


def _close_job_page(page: Optional[Page], pptx_path: str, on_status: Optional[StatusFn], steps: List[str]):
    """Close an automation-created editor tab to release Chrome memory."""
    if not config.CLOSE_TABS_AFTER_JOB or page is None:
        return
    try:
        if not page.is_closed():
            page.close(run_before_unload=False)
            _log(on_status, pptx_path, "  closed job tab", steps)
    except Exception as e:
        try:
            _log(on_status, pptx_path, f"  could not close job tab: {e}", steps)
        except Exception:
            pass


def run_job(page: Page, pptx_path: str, on_status: Optional[StatusFn] = None) -> JobResult:
    steps: List[str] = []
    job_started = time.monotonic()
    _DIAG_CONTEXT.pptx = pptx_path
    _diag(
        pptx_path,
        "job_started",
        avatar_profile=config.AVATAR_PROFILE,
        avatar_scenes=getattr(config, "AVATAR_SCENES", "all"),
        tile_size_px=config.TILE_SIZE_PX,
        set_position=config.SET_POSITION,
        avatar_x=config.AVATAR_X,
        avatar_y=config.AVATAR_Y,
        editor_step_attempts=config.EDITOR_STEP_ATTEMPTS,
        submit_dry_run=config.SUBMIT_DRY_RUN,
    )

    def run_editor_step(label: str, step):
        attempts = max(1, int(config.EDITOR_STEP_ATTEMPTS))
        last_error = None
        for attempt in range(1, attempts + 1):
            attempt_started = time.monotonic()
            _diag(
                pptx_path,
                "editor_step_attempt_started",
                step=label,
                attempt=attempt,
                attempts=attempts,
            )
            try:
                step(page, pptx_path, on_status, steps)
                _diag(
                    pptx_path,
                    "editor_step_attempt_succeeded",
                    step=label,
                    attempt=attempt,
                    attempts=attempts,
                    duration_s=round(time.monotonic() - attempt_started, 3),
                )
                return
            except Exception as e:
                last_error = e
                _diag_page(
                    pptx_path,
                    "editor_step_attempt_failed",
                    page,
                    step=label,
                    attempt=attempt,
                    attempts=attempts,
                    duration_s=round(time.monotonic() - attempt_started, 3),
                    error_type=type(e).__name__,
                    error=_with_closed_page_hint(e),
                )
                if attempt >= attempts:
                    break
                _log(
                    on_status,
                    pptx_path,
                    f"{label} attempt {attempt}/{attempts} failed: "
                    f"{_with_closed_page_hint(e)}; retrying step",
                    steps,
                )
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(250)
                except Exception:
                    pass
        raise RuntimeError(
            f"{label} failed after {attempts} attempt(s): "
            f"{_with_closed_page_hint(last_error)}"
        )

    try:
        first_scene_avatar = getattr(config, "AVATAR_SCENES", "all") == "first"
        _step_validate_notes(pptx_path, on_status, steps)
        _step_upload(page, pptx_path, on_status, steps)
        _step_import_editable_slide_content(page, pptx_path, on_status, steps)
        if first_scene_avatar:
            _log(on_status, pptx_path, "Step 2: leaving avatar unset until editor scene 1", steps)
        else:
            _step_avatar(page, pptx_path, on_status, steps)
        _step_script_option(page, pptx_path, on_status, steps)
        _step_validate_imported_scripts(page, pptx_path, on_status, steps)
        _step_create(page, pptx_path, on_status, steps)
        if first_scene_avatar:
            run_editor_step("Scene 1 avatar", _step_add_editor_avatar)
        else:
            _step_verify_editor_avatar(page, pptx_path, on_status, steps)
        run_editor_step("Voice", _step_voice)
        if first_scene_avatar:
            run_editor_step("Default scene voice", _step_default_scene_voice)
        run_editor_step("Motion", _step_motion)
        run_editor_step("Avatar size", _step_size)  # size auto-sets radius (=size/2)
        _step_generate(page, pptx_path, on_status, steps)
        _log(on_status, pptx_path, "✅ Done", steps)
        _diag(
            pptx_path,
            "job_succeeded",
            duration_s=round(time.monotonic() - job_started, 3),
            completed_steps=len(steps),
        )
        _DIAG_CONTEXT.pptx = None
        return JobResult(pptx=pptx_path, ok=True, message="Submitted", steps=steps)
    except Exception as e:
        failure_dump = _dump_failure(page, pptx_path, steps)
        failure_message = _with_closed_page_hint(e)
        _diag_page(
            pptx_path,
            "job_failed",
            page,
            duration_s=round(time.monotonic() - job_started, 3),
            completed_steps=len(steps),
            error_type=type(e).__name__,
            error=failure_message,
            failure_category=_failure_category(failure_message),
            failure_dump=failure_dump,
        )
        msg = f"❌ Failed: {failure_message}"
        # WARNING level so failures still surface on the (quiet) console.
        try:
            _LOGGER.warning("[%s] %s", Path(pptx_path).name, msg)
        except Exception:
            pass
        _log(on_status, pptx_path, msg, steps)
        _DIAG_CONTEXT.pptx = None
        return JobResult(pptx=pptx_path, ok=False, message=failure_message, steps=steps)


def _run_deck_isolated(pptx_path: str, on_status: Optional[StatusFn]) -> JobResult:
    """
    Fully self-contained job for one deck: its OWN Playwright connection + tab.
    Safe to run in a worker thread (sync Playwright objects aren't shared across
    threads — each thread creates and uses its own). All workers attach to the
    same debug Chrome over CDP, each opening a separate tab.
    """
    steps: List[str] = []
    page = None
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(
                    config.CDP_URL, timeout=config.STEP_TIMEOUT_MS
                )
            except Exception as e:
                raise RuntimeError(
                    f"Could not connect to Chrome at {config.CDP_URL} "
                    f"(--remote-debugging-port={config.CDP_PORT}?): {e}"
            )
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = _new_background_page(browser, context)  # its own fresh tab
            try:
                _install_dialog_handler(page)
                _keep_page_active_in_background(page)
                _log(on_status, pptx_path, f"Opening new tab → {config.HEYGEN_URL}", steps)
                _goto_if_needed(page, config.HEYGEN_URL, config.STEP_TIMEOUT_MS)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except PWTimeout:
                    pass
                page.wait_for_timeout(400)
                _diag_page(pptx_path, "isolated_page_post_navigation", page)
                res = run_job(page, pptx_path, on_status)
                res.steps = steps + res.steps
                return res
            finally:
                _close_job_page(page, pptx_path, on_status, steps)
    except Exception as e:
        failure_message = _with_closed_page_hint(e)
        _diag_page(
            pptx_path,
            "isolated_job_failed",
            page,
            error_type=type(e).__name__,
            error=failure_message,
            failure_category=_failure_category(failure_message),
        )
        _log(on_status, pptx_path, f"❌ Failed: {failure_message}", steps)
        return JobResult(pptx=pptx_path, ok=False, message=failure_message, steps=steps)


def _notify_result(on_result: Optional[ResultFn], result: JobResult):
    if on_result is None:
        return
    try:
        on_result(result)
    except Exception as e:
        _LOGGER.warning("Result callback failed for %s: %s", Path(result.pptx).name, e)


def _process_parallel(
    paths,
    on_status,
    max_workers,
    tab_open_delay_seconds: float = 0.0,
    on_result: Optional[ResultFn] = None,
) -> List[JobResult]:
    """Run decks concurrently, each in its own tab. Status is funneled through a
    thread-safe queue and replayed on THIS (calling) thread so a Streamlit UI
    can update its widgets safely."""
    q: "queue.Queue[tuple]" = queue.Queue()
    tab_open_delay_seconds = max(0.0, float(tab_open_delay_seconds or 0.0))

    def q_status(pptx, msg):
        q.put((pptx, msg))

    def drain():
        while True:
            try:
                pptx, msg = q.get_nowait()
            except queue.Empty:
                break
            if on_status:
                on_status(pptx, msg)

    results: dict = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {}
        for idx, p in enumerate(paths):
            if idx > 0 and tab_open_delay_seconds > 0:
                if on_status:
                    on_status(
                        p,
                        f"⏱ Waiting {tab_open_delay_seconds:g}s before opening this tab",
                    )
                deadline = time.time() + tab_open_delay_seconds
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    drain()
                    time.sleep(min(0.25, remaining))
            futs[ex.submit(_run_deck_isolated, p, q_status)] = p
        pending = set(futs)
        while pending:
            drain()
            done = {f for f in pending if f.done()}
            pending -= done
            for f in done:
                p = futs[f]
                try:
                    result = f.result()
                except Exception as e:
                    result = JobResult(pptx=p, ok=False, message=str(e))
                results[p] = result
                _notify_result(on_result, result)
            time.sleep(0.15)
        drain()  # flush any remaining messages
    return [results[p] for p in paths]


def _process_sequential(paths, on_status, on_result: Optional[ResultFn] = None) -> List[JobResult]:
    """Connect once and run each deck in turn (a new tab per deck if configured)."""
    results: List[JobResult] = []
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(
                config.CDP_URL, timeout=config.STEP_TIMEOUT_MS
            )
        except Exception as e:
            raise RuntimeError(
                f"Could not connect to Chrome at {config.CDP_URL}. "
                f"Is it running with --remote-debugging-port={config.CDP_PORT}? "
                f"({e})"
        )
        for path in paths:
            steps: List[str] = []
            page = None
            try:
                page = _get_heygen_page(
                    browser, on_status, path, steps,
                    force_new_tab=config.NEW_TAB_PER_JOB,
                )
                res = run_job(page, path, on_status)
                res.steps = steps + res.steps
            except Exception as e:
                failure_message = _with_closed_page_hint(e)
                _log(on_status, path, f"❌ Failed: {failure_message}", steps)
                res = JobResult(pptx=path, ok=False, message=failure_message, steps=steps)
            finally:
                if config.NEW_TAB_PER_JOB:
                    _close_job_page(page, path, on_status, steps)
            results.append(res)
            _notify_result(on_result, res)
    return results


def autopilot_batches(paths, parallel: bool, max_workers: int, interval_seconds: float):
    """Plan paced Autopilot groups without idling free parallel workers.

    With no requested interval, submit the whole queue to one bounded executor;
    it immediately starts the next deck whenever any worker becomes free. A
    positive interval keeps the explicit paced-batch behavior.
    """
    paths = list(paths)
    if not paths:
        return []
    batch_size = min(max(1, int(max_workers)), len(paths)) if parallel else 1
    if parallel and batch_size > 1 and interval_seconds <= 0:
        return [paths]
    return [paths[i:i + batch_size] for i in range(0, len(paths), batch_size)]


def autopilot_retry_paths(results: List[JobResult]) -> List[str]:
    """Build the next Autopilot round after the current round is complete.

    Preserve round order and include every recoverable failure exactly once.
    Speaker-note failures require a file fix, and any result that reached the
    explicit Submit marker must be reconciled instead of blindly retried.
    """
    retry: List[str] = []
    seen = set()
    for result in results:
        if result.ok or result.pptx in seen:
            continue
        if "speaker notes" in result.message.casefold():
            continue
        if any("clicking Submit" in step for step in result.steps):
            continue
        seen.add(result.pptx)
        retry.append(result.pptx)
    return retry


def process_files(
    paths: List[str],
    on_status: Optional[StatusFn] = None,
    parallel: Optional[bool] = None,
    max_workers: Optional[int] = None,
    tab_open_delay_seconds: Optional[float] = None,
    on_result: Optional[ResultFn] = None,
) -> List[JobResult]:
    """
    Process one or more decks against HeyGen.

    parallel: None → use config.PARALLEL_JOBS. When True and >1 deck, each deck
    runs concurrently in its own tab (own CDP connection). Otherwise sequential.
    max_workers: cap on simultaneous tabs (None → config.MAX_PARALLEL).
    tab_open_delay_seconds: seconds to wait between starting tabs in a parallel
    batch (None → config.TAB_OPEN_DELAY_SECONDS).
    on_result: optional callback invoked on the calling thread as each deck
    finishes, useful for persisting long-running Autopilot progress immediately.
    """
    paths = list(paths)
    run_id = uuid.uuid4().hex[:12]
    batch_started = time.monotonic()
    if not _RUN_LOCK.acquire(blocking=False):
        msg = "Another HeyGen run is already active; refusing to start a second loop."
        _diag(None, "batch_rejected", run_id=run_id, deck_count=len(paths), error=msg)
        for path in paths:
            _log(on_status, path, f"❌ Failed: {msg}", [])
        return [JobResult(pptx=path, ok=False, message=msg) for path in paths]
    try:
        if parallel is None:
            parallel = config.PARALLEL_JOBS
        if max_workers is None:
            max_workers = config.MAX_PARALLEL
        if tab_open_delay_seconds is None:
            tab_open_delay_seconds = config.TAB_OPEN_DELAY_SECONDS

        effective_workers = max(1, min(int(max_workers), max(1, len(paths))))
        _diag(
            None,
            "batch_started",
            run_id=run_id,
            deck_count=len(paths),
            parallel=bool(parallel and len(paths) > 1),
            max_workers=effective_workers,
            tab_open_delay_seconds=float(tab_open_delay_seconds),
            avatar_profile=config.AVATAR_PROFILE,
            avatar_scenes=getattr(config, "AVATAR_SCENES", "all"),
            tile_size_px=config.TILE_SIZE_PX,
            submit_dry_run=config.SUBMIT_DRY_RUN,
        )
        if parallel and len(paths) > 1:
            results = _process_parallel(
                paths,
                on_status,
                effective_workers,
                tab_open_delay_seconds,
                on_result,
            )
        else:
            results = _process_sequential(paths, on_status, on_result)

        succeeded = sum(1 for result in results if result.ok)
        failed = len(results) - succeeded
        categories = Counter(
            _failure_category(result.message) for result in results if not result.ok
        )
        summary = {
            "run_id": run_id,
            "duration_s": round(time.monotonic() - batch_started, 3),
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "success_rate_pct": round(100.0 * succeeded / len(results), 1) if results else 100.0,
            "failure_categories": dict(sorted(categories.items())),
        }
        _diag(None, "batch_finished", **summary)
        summary_text = (
            f"BATCH SUMMARY run_id={run_id} success={succeeded}/{len(results)} "
            f"({summary['success_rate_pct']}%) duration={summary['duration_s']}s "
            f"failure_categories={summary['failure_categories']}"
        )
        if failed:
            _LOGGER.warning(summary_text)
        else:
            _LOGGER.info(summary_text)
        return results
    except Exception as e:
        _diag(
            None,
            "batch_crashed",
            run_id=run_id,
            duration_s=round(time.monotonic() - batch_started, 3),
            error_type=type(e).__name__,
            error=str(e),
        )
        raise
    finally:
        _RUN_LOCK.release()


if __name__ == "__main__":
    import sys

    files = sys.argv[1:]
    if not files:
        print("usage: python heygen_automation.py <deck1.pptx> [deck2.pptx ...]")
        raise SystemExit(1)
    out = process_files(files)
    for r in out:
        print(("OK  " if r.ok else "FAIL") + f"  {r.pptx}  {r.message}")
