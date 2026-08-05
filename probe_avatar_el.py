"""
Identify the AVATAR element on the HeyGen canvas (so we click IT, not the
full-slide PPT image behind it).

When the avatar is selected, react-moveable puts a `.moveable-control-box` over
it. This reads that box's center, then uses elementsFromPoint to reveal the DOM
element stack there — so we can find a stable selector for the avatar itself.

Timed auto-capture (no terminal focus needed):
  1. Attaches to create-v4, goes to ?panel=scene.
  2. Countdown — during it, CLICK the avatar on the canvas so it's selected
     (its box + "N x N" appear). Keep it selected.
  3. Dumps the element stack at the avatar's center.

Usage:
    python probe_avatar_el.py
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try


STACK_JS = r"""
() => {
  const box = document.querySelector('.moveable-control-box');
  if (!box) return { error: 'no .moveable-control-box — select the avatar first' };
  const r = box.getBoundingClientRect();
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const stack = document.elementsFromPoint(cx, cy) || [];
  const describe = (el) => {
    const b = el.getBoundingClientRect();
    const attrs = {};
    for (const a of el.attributes) attrs[a.name] = a.value;
    const data = {};
    for (const k in attrs) if (k.startsWith('data-') || k.startsWith('aria-')) data[k] = attrs[k];
    return {
      tag: el.tagName.toLowerCase(),
      cls: (el.getAttribute('class') || '').slice(0, 120),
      id: el.id || null,
      data,
      box: { x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width), h: Math.round(b.height) },
    };
  };
  return {
    controlBox: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
    center: { x: Math.round(cx), y: Math.round(cy) },
    stack: stack.slice(0, 10).map(describe),
  };
}
"""


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_avatarel")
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

        for step in (1, 2, 3):
            print(f"\n>>> CLICK the avatar so it's selected (box + 'N x N' visible). Capturing in 7s…")
            for s in range(7, 0, -1):
                print(f"    {s}s…", end="\r", flush=True)
                page.wait_for_timeout(1000)
            print(" " * 40, end="\r")
            res = page.evaluate(STACK_JS)
            (out / f"step{step:02d}_stack.json").write_text(json.dumps(res, indent=2))
            if res.get("error"):
                print(f"  {res['error']}")
                continue
            print(f"  control-box {res['controlBox']}  center {res['center']}")
            for i, e in enumerate(res["stack"]):
                print(f"   [{i}] <{e['tag']}> box={e['box']} id={e['id']} data={e['data']} cls={e['cls'][:70]!r}")

    print(f"\nDone. Send me the JSON in:\n  {out}")


if __name__ == "__main__":
    main()
