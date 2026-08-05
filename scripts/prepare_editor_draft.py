"""
Create a HeyGen editor draft from one deck, then stop.

This is for selector probing only. It uploads the deck and clicks Create Video,
but it does not add an avatar, does not edit voice, does not generate, and does
not submit.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import heygen_automation as agent


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("deck")
    args = parser.parse_args()

    config.AVATAR_SCENES = "first"
    config.IMPORT_EDITABLE_SLIDE_CONTENT = False
    config.SUBMIT_DRY_RUN = True
    config.CLOSE_TABS_AFTER_JOB = False
    config.FOCUS_TABS_DURING_JOB = True

    steps: list[str] = []

    def status(_pptx: str, message: str) -> None:
        print(message, flush=True)

    print(
        "PREPARE_EDITOR "
        f"cdp={config.CDP_URL} avatar_scenes={config.AVATAR_SCENES} "
        f"import_editable={config.IMPORT_EDITABLE_SLIDE_CONTENT} deck={args.deck}",
        flush=True,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(config.CDP_URL, timeout=15000)
        page = agent._get_heygen_page(browser, status, args.deck, steps, force_new_tab=True)
        agent._step_validate_notes(args.deck, status, steps)
        agent._step_upload(page, args.deck, status, steps)
        agent._step_import_editable_slide_content(page, args.deck, status, steps)
        status(args.deck, "Step 2: leaving avatar unset until editor scene 1")
        agent._step_script_option(page, args.deck, status, steps)
        agent._step_validate_imported_scripts(page, args.deck, status, steps)
        agent._step_create(page, args.deck, status, steps)
        agent._wait_for_editor(page, args.deck, status, steps, config.EDITOR_STEP_TIMEOUT_MS)
        page.bring_to_front()
        print(f"EDITOR_READY {page.url}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
