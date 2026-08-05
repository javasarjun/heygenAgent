"""
Probe the "Image · Position & Size" detail panel (W/H numeric fields) that
appears when the avatar image is selected on the HeyGen canvas.

Selecting the avatar image opens ?panel=scene&detailMenu=imageDetail with a
panel containing X / Y / rotation / W / H inputs. Setting W & H to 210 is the
clean way to resize (no dragging).

This probe:
  1. Attaches to create-v4, goes to ?panel=scene.
  2. TIMED capture: during the countdown, CLICK the avatar image so the "Image"
     panel opens. Keep it selected. Dumps 'image-panel'.
  3. Also navigates directly to ?panel=scene&detailMenu=imageDetail and dumps
     'via-url' — to test whether the agent can open the panel by URL alone.

Usage:
    python probe_image.py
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
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_image")
    out.mkdir(parents=True, exist_ok=True)
    print(f"Dumps → {out}\n")

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                print(f"connected via {url}")
                break
            except Exception:
                continue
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
            print("❌ No create-v4 editor tab open."); return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]

        def cap(label):
            snap = page.evaluate(COLLECT_JS)
            stem = out / f"{label}"
            stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
            stem.with_suffix(".txt").write_text(render_txt(snap))
            print(f"  captured {snap['count']} → {label}.txt")
            # Print inputs (candidate W/H/X/Y fields).
            for e in snap["elements"]:
                if e["tag"] == "input":
                    print(f"    <input> value={e['text']!r} id={e.get('id')} ph={e.get('placeholder')}")
            return snap

        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)

        # Poll until the Image panel is open AND the selected element is the
        # AVATAR (W < 1000), not the full slide (W = 1920). Live feedback so you
        # know which element you've grabbed.
        NUMS_JS = "() => Array.from(document.querySelectorAll('input[type=number]')).map(i => i.value)"
        print("\n>>> In the browser, select the AVATAR image (your round headshot),")
        print("    NOT the slide. The Image panel should show W ~288. Waiting up to 150s…\n")
        found_avatar = False
        for i in range(150):
            has_panel = False
            nums = []
            try:
                has_panel = page.get_by_text(re.compile(r"Position\s*&\s*Size", re.I)).count() > 0
                if has_panel:
                    nums = [int(float(v)) for v in page.evaluate(NUMS_JS) if v not in ("", None)]
            except Exception:
                pass
            # Heuristic: avatar W/H are equal and < 1000 (e.g. 288). Slide is 1920x1080.
            avatarish = has_panel and any(100 <= n <= 800 for n in nums) and 1920 not in nums
            print(f"    t={i}s panel={has_panel} nums={nums}            ", end="\r", flush=True)
            if avatarish:
                found_avatar = True
                print(f"\n  ✓ Avatar image selected — inputs {nums}  (url {page.url})")
                break
            page.wait_for_timeout(1000)

        page.wait_for_timeout(400)
        cap("step01_image-panel")
        if not found_avatar:
            print("\n  ⚠ Didn't confirm the avatar (W<1000). If you had the AVATAR selected,")
            print("    send the dump anyway; otherwise re-run and pick the round headshot.")

    print(f"\nDone. Send me the .txt files in:\n  {out}")


if __name__ == "__main__":
    main()
