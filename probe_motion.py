"""
Probe the Motion Engine control on the HeyGen editor scene panel.

Motion Engine lives on /create-v4/<id>?panel=scene (the "Avatar & Voice" panel)
as a button with aria-haspopup="menu" showing the current engine (e.g. "Avatar V").
We need: the menu options (to confirm "Avatar III") and whether there's an
"apply to all scenes" affordance for motion.

Auto-attaches to the create-v4 tab, opens the Motion Engine menu, and dumps it.
Nothing is submitted.

Usage:
    python probe_motion.py
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


FIND_MOTION_TRIGGER = r"""
() => {
  // Find the "Motion Engine" label, then the nearest following button that
  // opens a menu (aria-haspopup=menu). Return a stable-ish descriptor.
  const labels = [...document.querySelectorAll('div,span,h2,h3,label')]
    .filter(e => /^\s*Motion Engine\s*$/i.test(e.textContent || ''));
  if (!labels.length) return { error: 'no Motion Engine label' };
  const label = labels[0];
  // Search the label's container subtree and following siblings for the button.
  let scope = label.closest('div') || label.parentElement;
  for (let up = 0; up < 4 && scope; up++) {
    const btn = scope.querySelector('button[aria-haspopup="menu"]');
    if (btn) {
      return { found: true, text: (btn.textContent || '').trim(), id: btn.id || null };
    }
    scope = scope.parentElement;
  }
  return { error: 'no menu button near Motion Engine' };
}
"""


def _dump(page, out, step, label):
    snap = page.evaluate(COLLECT_JS)
    stem = out / f"step{step:02d}_{label}"
    stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
    stem.with_suffix(".txt").write_text(render_txt(snap))
    print(f"  captured {snap['count']} elements → {stem.name}.txt")
    return snap


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_motion")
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
            print("❌ No create-v4 editor tab open. Open a project first."); return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]
        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        _dump(page, out, 1, "scene-panel")

        info = page.evaluate(FIND_MOTION_TRIGGER)
        print("Motion trigger:", info)
        if info.get("found"):
            # Click the trigger to open the menu.
            import re
            cur = info.get("text") or ""
            clicked = False
            # Try clicking the button by its current text (aria-haspopup menu).
            try:
                btn = page.locator('button[aria-haspopup="menu"]').filter(
                    has_text=re.compile(re.escape(cur.split()[0]) if cur else "Avatar", re.I))
                if btn.count():
                    btn.first.click(); clicked = True
            except Exception:
                pass
            if not clicked:
                try:
                    page.get_by_text(re.compile(re.escape(cur), re.I)).first.click()
                    clicked = True
                except Exception:
                    pass
            page.wait_for_timeout(1200)
            _dump(page, out, 2, "motion-menu")

    print(f"\nDone. Send me the .txt files in:\n  {out}")


if __name__ == "__main__":
    main()
