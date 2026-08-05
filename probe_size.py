"""
Probe the avatar TILE SIZE control (e.g. 288 x 288 -> 210 x 210) in the HeyGen
editor. Setting the size auto-adjusts the Radius, so size is the real lever.

The size / transform box appears when the avatar is SELECTED on the canvas, so
this is interactive: it auto-attaches to the create-v4 tab and dumps on demand
while you reveal the control.

Usage:
    python probe_size.py

Steps:
  1. Attaches to create-v4, goes to ?panel=scene, captures 'scene'.
  2. In the browser, CLICK the avatar on the canvas so its size/transform box
     (showing the 288 x 288 dimensions) appears. If there's a size field or a
     right-panel "Avatar" section with width/height, open it.
  3. Back in the terminal, type 'size' + Enter to capture. Repeat for any
     sub-state (e.g. after clicking a W/H field). 'q' to quit.

Send me the .txt files.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_size")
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
            # Print any element whose text looks like a WxH / dimension value.
            import re
            for e in snap["elements"]:
                tx = (e.get("text") or "")
                if re.search(r"\b\d{2,4}\s*[x×]\s*\d{2,4}\b", tx) or tx.strip().isdigit():
                    print(f"    · <{e['tag']}> text={tx!r}")
            print(f"  captured {snap['count']} elements → {stem.name}.txt")

        cap(1, "scene")
        # TIMED auto-capture: you keep working in the browser (no terminal
        # focus needed, so the canvas selection / size toolbar stays visible).
        rounds = [
            (2, "select-avatar", "CLICK the avatar on the canvas so the 288x288 size box appears"),
            (3, "size-visible", "keep it selected / open any width-height field"),
            (4, "size-visible2", "leave it as-is (second capture to be safe)"),
        ]
        for step, label, hint in rounds:
            print(f"\n>>> {hint}")
            for s in range(7, 0, -1):
                print(f"    capturing in {s}s… (stay in the browser)", end="\r", flush=True)
                page.wait_for_timeout(1000)
            print(" " * 60, end="\r")
            cap(step, label)

    print(f"\nDone. Send me the .txt files in:\n  {out}")


if __name__ == "__main__":
    main()
