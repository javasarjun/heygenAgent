"""
Run one live HeyGen dry-run against the logged-in CDP Chrome.

This is intentionally separate from Streamlit so it bypasses stale widget state
while we debug the single-slide avatar workflow.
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
    parser.add_argument("--submit", action="store_true", help="Click final Submit instead of dry-run.")
    args = parser.parse_args()

    config.AVATAR_SCENES = "first"
    config.IMPORT_EDITABLE_SLIDE_CONTENT = False
    config.PARALLEL_JOBS = False
    config.MAX_PARALLEL = 1
    config.SUBMIT_DRY_RUN = not args.submit
    config.CLOSE_TABS_AFTER_JOB = False
    config.FOCUS_TABS_DURING_JOB = True

    def status(_pptx: str, message: str) -> None:
        print(message, flush=True)

    print(
        "LIVE_TEST "
        f"cdp={config.CDP_URL} avatar_scenes={config.AVATAR_SCENES} "
        f"import_editable={config.IMPORT_EDITABLE_SLIDE_CONTENT} "
        f"dry_run={config.SUBMIT_DRY_RUN} deck={args.deck}",
        flush=True,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(config.CDP_URL, timeout=15000)
        page = agent._get_heygen_page(browser, status, args.deck, [], force_new_tab=True)
        result = agent.run_job(page, args.deck, status)
        print(f"LIVE_RESULT ok={result.ok} message={result.message}", flush=True)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
