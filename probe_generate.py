"""
Capture the Generate/Submit dialog DOM (resolution + folder selectors) WITHOUT
submitting a job. Clicks Generate, dumps the dialog, tries to open the
resolution dropdown and dumps its options, then closes the dialog (Escape).

Usage:
    python probe_generate.py
Writes dumps to selectors_dump/<ts>_generate/. Nothing is submitted.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_generate")
    out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000); break
            except Exception:
                continue
        if browser is None:
            print("❌ no connect"); return
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""):
                    page = p; break
            if page:
                break
        if page is None:
            print("❌ no create-v4 tab"); return
        page.bring_to_front()

        def cap(label):
            snap = page.evaluate(COLLECT_JS)
            stem = out / label
            stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
            stem.with_suffix(".txt").write_text(render_txt(snap))
            print(f"  captured {snap['count']} -> {label}.txt")

        print("Clicking Generate…")
        page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I)).first.click()
        page.wait_for_timeout(2500)
        cap("step01_dialog")

        # Try to open the resolution dropdown: click the element showing the
        # current resolution (e.g. 1080p / 720p).
        print("Opening resolution dropdown…")
        opened = False
        for pat in (r"1080p", r"720p", r"1080", r"Resolution"):
            loc = page.get_by_text(re.compile(pat, re.I))
            try:
                if loc.count() and loc.first.is_visible():
                    loc.first.click(); page.wait_for_timeout(1200); opened = True
                    break
            except Exception:
                continue
        cap("step02_resolution_open")

        # Also open the folder/destination picker (My Projects) if present.
        print("Opening destination (My Projects)…")
        try:
            mp = page.get_by_text(re.compile(r"My Projects", re.I))
            if mp.count() and mp.first.is_visible():
                mp.first.click(); page.wait_for_timeout(1200)
        except Exception:
            pass
        cap("step03_folders")

        # Close WITHOUT submitting.
        print("Closing dialog (Escape) — nothing submitted.")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    print(f"\nDone (no submit). Dumps → {out}")


if __name__ == "__main__":
    main()
