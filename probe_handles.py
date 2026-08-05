"""
Probe the react-moveable resize HANDLES + dimension readout for the avatar on
the HeyGen canvas, so the agent can drag the avatar to an exact tile size.

Timed auto-capture (no terminal focus needed, so the canvas selection stays):
  1. Attaches to create-v4, goes to ?panel=scene.
  2. Countdown — during it, CLICK the avatar on the canvas so the resize
     handles + "N x N" readout appear. Keep it selected.
  3. Dumps every element whose class contains "moveable" (handles, control box,
     dimension label) with bounding boxes, plus anything showing "N x N".

Usage:
    python probe_handles.py
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try


MOVEABLE_JS = r"""
() => {
  const out = [];
  const push = (el, why) => {
    const r = el.getBoundingClientRect();
    const attrs = {};
    for (const a of el.attributes) attrs[a.name] = a.value;
    out.push({
      why,
      tag: el.tagName.toLowerCase(),
      cls: el.getAttribute('class') || '',
      text: (el.textContent || '').trim().slice(0, 40),
      box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
      attrs,
    });
  };
  document.querySelectorAll('[class*="moveable" i]').forEach(e => push(e, 'moveable'));
  // Dimension readout like "218 x 218".
  document.querySelectorAll('body *').forEach(e => {
    if (e.children.length) return;
    const t = (e.textContent || '').trim();
    if (/^\d{2,4}\s*[x×]\s*\d{2,4}$/.test(t)) push(e, 'dimension');
  });
  return { url: location.href, count: out.length, elements: out };
}
"""


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_handles")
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
        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3500)

        def cap(step):
            snap = page.evaluate(MOVEABLE_JS)
            (out / f"step{step:02d}_moveable.json").write_text(json.dumps(snap, indent=2))
            print(f"  {snap['count']} moveable/dimension elements captured")
            for e in snap["elements"]:
                print(f"    [{e['why']}] <{e['tag']}> cls={e['cls'][:60]!r} box={e['box']} text={e['text']!r}")
            return snap

        for step in (1, 2, 3):
            print(f"\n>>> CLICK the avatar on the canvas so handles + 'N x N' show. Capturing in 7s…")
            for s in range(7, 0, -1):
                print(f"    {s}s…", end="\r", flush=True)
                page.wait_for_timeout(1000)
            print(" " * 40, end="\r")
            cap(step)

    print(f"\nDone. Send me the JSON in:\n  {out}")


if __name__ == "__main__":
    main()
