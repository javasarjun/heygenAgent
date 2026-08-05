"""
Probe the "radius" control (slider + number box showing e.g. "105 px") on the
HeyGen editor scene panel.

The control isn't visible until you reveal it (e.g. open the avatar background /
shape / customize area), so this is interactive: it auto-attaches to the
create-v4 editor tab and dumps on demand while YOU open the control.

Usage:
    python probe_radius.py

Steps:
  1. It attaches to the create-v4 tab and goes to ?panel=scene, capturing 'scene'.
  2. In the browser, open/reveal the radius slider (wherever the "105 px" box is).
  3. Back in the terminal, type a label (e.g. 'radius') and press Enter to capture.
  4. 'q' to quit. Send me the .txt files.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_radius")
    out.mkdir(parents=True, exist_ok=True)
    print(f"Dumps → {out}\n")

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                print(f"connected via {url}")
                break
            except Exception as e:
                print(f"  failed {url}: {e}")
        if browser is None:
            print("❌ could not connect to Chrome on 9222"); return

        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""):
                    page = p; break
            if page:
                break
        if page is None:
            print("❌ No create-v4 editor tab open. Open the project first."); return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]
        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)

        def cap(step, label):
            snap = page.evaluate(COLLECT_JS)
            stem = out / f"step{step:02d}_{label}"
            stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
            stem.with_suffix(".txt").write_text(render_txt(snap))
            print(f"  captured {snap['count']} elements → {stem.name}.txt")

        step = 1
        cap(step, "scene")
        print("\nInitial scene captured. Now reveal the radius slider in the browser.")
        print("Then label + Enter here to capture (e.g. 'radius'). 'q' to quit.\n")
        while True:
            label = input("Label (or 'q'): ").strip()
            if label.lower() in ("q", "quit", "exit"):
                break
            step += 1
            cap(step, (label or "snap").replace(" ", "-"))
            print()

    print(f"\nDone. Send me the .txt files in:\n  {out}")


if __name__ == "__main__":
    main()
