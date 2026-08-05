"""
Self-driving selector probe for the HeyGen ppt-to-video form.

Unlike inspect_selectors.py (where YOU click and it observes), this script
drives the flow itself so there's no ambiguity about which tab is active:

  1. Connect to the debug Chrome (127.0.0.1:9222).
  2. Pick the ppt-to-video tab and reset it to the landing screen.
  3. Upload a real .pptx (confirmed hidden <input type=file>).
  4. Auto-capture the screen that appears  → step_after-upload.txt
  5. Try to open the avatar picker ("Add avatar").
  6. Auto-capture that                      → step_avatar-picker.txt

It does NOT click "Create video" — nothing is submitted.

Usage:
    python auto_probe.py /path/to/some_deck.pptx
    python auto_probe.py            # scans config.COURSE_DIR for the newest .pptx

Send me the resulting selectors_dump/<timestamp>/ folder.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

import config
# Reuse the DOM-dump JS + renderers from the inspector.
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


def pick_pptx(argv) -> str:
    if len(argv) > 1:
        p = Path(argv[1]).expanduser()
        if not p.is_file():
            print(f"Not a file: {p}")
            sys.exit(1)
        return str(p)
    course = Path(config.COURSE_DIR).expanduser()
    decks = sorted(course.glob("*.pptx"), key=lambda x: x.stat().st_mtime, reverse=True)
    if not decks:
        print(f"No .pptx passed and none found in {course}.")
        print("Run:  python auto_probe.py /path/to/deck.pptx")
        sys.exit(1)
    print(f"Using newest deck in course dir: {decks[0].name}")
    return str(decks[0])


def capture(page, out_root, step, label, debug):
    snap = page.evaluate(COLLECT_JS)
    stem = out_root / f"step{step:02d}_{label}"
    stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
    stem.with_suffix(".txt").write_text(render_txt(snap))
    line = f"captured {snap['count']} elements → {stem.name}.txt (url={snap['url']})"
    print("  " + line)
    debug.append(line)
    return snap


def pick_tab(browser, debug):
    """Return a ppt-to-video page, preferring one already showing the entry."""
    heygen_pages = []
    for ctx in browser.contexts:
        for p in ctx.pages:
            try:
                if "heygen.com" in (p.url or ""):
                    heygen_pages.append(p)
            except Exception:
                continue
    debug.append(f"heygen tabs: {len(heygen_pages)}")
    # Prefer a tab whose DOM currently has the Upload entry.
    for p in heygen_pages:
        try:
            has_entry = p.evaluate(
                "() => !!Array.from(document.querySelectorAll('button,span'))"
                ".find(e => /Upload a Presentation/i.test(e.innerText||''))"
            )
            if has_entry:
                return p
        except Exception:
            continue
    if heygen_pages:
        return heygen_pages[0]
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    return ctx.new_page()


def main():
    pptx = pick_pptx(sys.argv)
    out_root = Path(__file__).parent / "selectors_dump" / dt.datetime.now().strftime("%Y%m%d_%H%M%S_probe")
    out_root.mkdir(parents=True, exist_ok=True)
    debug: list[str] = [f"start {dt.datetime.now().isoformat()}", f"deck: {pptx}"]
    t = config.STEP_TIMEOUT_MS

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                debug.append(f"connected: {url}")
                break
            except Exception as e:
                debug.append(f"connect FAILED {url}: {e}")
        if browser is None:
            (out_root / "debug.log").write_text("\n".join(debug))
            print("❌ could not connect to Chrome on 9222. See debug.log")
            return

        page = pick_tab(browser, debug)
        page.bring_to_front()
        # Reset to a known landing state so the upload entry is present.
        print(f"Resetting tab to {config.HEYGEN_URL}")
        page.goto(config.HEYGEN_URL, wait_until="domcontentloaded", timeout=t)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        capture(page, out_root, 1, "initial", debug)

        # --- Upload -------------------------------------------------------
        print("Uploading deck…")
        upload_btn = page.get_by_role("button", name=re.compile(r"Upload a Presentation", re.I))
        uploaded = False
        try:
            with page.expect_file_chooser(timeout=8000) as fc:
                upload_btn.first.click()
            fc.value.set_files(pptx)
            uploaded = True
            debug.append("upload via file chooser")
        except PWTimeout:
            fi = page.locator('input[type="file"]')
            if fi.count():
                fi.first.set_input_files(pptx)
                uploaded = True
                debug.append("upload via hidden input")
        debug.append(f"uploaded: {uploaded}")

        # Wait for the post-upload screen to build.
        page.wait_for_timeout(6000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        capture(page, out_root, 2, "after-upload", debug)

        # --- Open avatar picker ------------------------------------------
        print("Trying to open avatar picker…")
        opened = False
        for pat in (r"Add avatar", r"Add Avatar", r"^\s*Avatar\s*$", r"Select avatar", r"Change avatar"):
            loc = page.get_by_role("button", name=re.compile(pat, re.I))
            try:
                if loc.count() and loc.first.is_visible():
                    loc.first.click()
                    opened = True
                    debug.append(f"clicked avatar trigger: {pat}")
                    break
            except Exception:
                continue
        if not opened:
            # Fall back to any clickable text match.
            try:
                page.get_by_text(re.compile(r"Add avatar", re.I)).first.click()
                opened = True
                debug.append("clicked avatar trigger via text")
            except Exception:
                debug.append("could not find avatar trigger")
        page.wait_for_timeout(3000)
        capture(page, out_root, 3, "avatar-picker", debug)

        (out_root / "debug.log").write_text("\n".join(debug) + "\n")

    print(f"\nDone (no video submitted). Dump folder:\n  {out_root}")


if __name__ == "__main__":
    main()
