"""
Selector probe for the HeyGen video EDITOR screen (after "Create Video").

We need selectors for the voice settings:
  - Voice engine: change from "Auto" to "Fish"
  - Model: "s2-pro"
  - "Apply to all scenes"

Unlike the ppt entry probes, this screen only exists after a project is created,
so YOU drive the browser and this tool observes on demand (no auto-submitting).

HOW TO USE
----------
1. Get one deck to the editor / "Create Video" screen (run the agent on a single
   deck, or do it manually). Leave that tab open.
2. Run:  python probe_voice.py
3. It lists all open tabs. Type the index of the EDITOR tab.
4. Capture snapshots as you reveal the controls, labeling each:
     - 'editor'          (initial editor view)
     - 'voice-panel'     (after opening the voice settings)
     - 'engine-dropdown' (after opening the voice-engine selector showing Auto/Fish/...)
     - 'model-dropdown'  (after opening the model selector showing s2-pro/...)
     - 'apply-all'       (view where the "Apply to all scenes" control is visible)
   Press Enter after each; type 'q' to quit.

Dumps go to selectors_dump/<timestamp>_voice/. Send me the .txt files.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


def _dump(page, out, step, label):
    snap = page.evaluate(COLLECT_JS)
    stem = out / f"step{step:02d}_{label}"
    stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
    stem.with_suffix(".txt").write_text(render_txt(snap))
    print(f"  captured {snap['count']} elements → {stem.name}.txt")
    return snap


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_voice")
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

        # Auto-find the editor tab (app.heygen.com/create-v4/<id>).
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""):
                    page = p
                    break
            if page:
                break
        if page is None:
            print("❌ No create-v4 editor tab open. Create a video first, then rerun.")
            print("   Open tabs:")
            for ctx in browser.contexts:
                for p in ctx.pages:
                    print("   -", (p.url or "")[:100])
            return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]  # .../create-v4/<id>
        print(f"Editor: {base}\n")

        # The two panel states are just query params — navigate to each and dump.
        step = 0
        for label, query in [
            ("scene-panel", "?panel=scene"),
            ("voice-panel", "?panel=scene&subPanel=voice"),
        ]:
            target = base + query
            print(f"→ {target}")
            page.goto(target, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)  # editor is heavy; let it render
            step += 1
            _dump(page, out, step, label)

        # Best-effort: open the voice-engine dropdown (current value likely
        # "Auto") to reveal the options (Fish, ...). Non-fatal if it misses.
        try:
            import re
            trigger = page.get_by_text(re.compile(r"^\s*Auto\s*$", re.I))
            if trigger.count() and trigger.first.is_visible():
                print("→ opening engine dropdown (clicking 'Auto')")
                trigger.first.click()
                page.wait_for_timeout(1500)
                step += 1
                _dump(page, out, step, "engine-open")
        except Exception as e:
            print(f"  engine-open best-effort failed (non-fatal): {e}")

    print(f"\nDone. Send me the .txt files in:\n  {out}")


if __name__ == "__main__":
    main()
