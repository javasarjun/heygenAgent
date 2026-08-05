"""
Probe the LAYER panel (?panel=layer) to find a reliable way to select the
avatar element (so we can open its Image > Position & Size and set W/H).

Selecting the avatar by clicking the canvas is flaky (often grabs the slide),
but the layer panel lists the scene's elements — clicking the avatar layer
should select it reliably.

This navigates to ?panel=layer and dumps the layer list entries.

Usage:
    python probe_layer.py
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try


LAYERS_JS = r"""
() => {
  // Grab likely layer-row elements: things with a data-* mentioning layer, or
  // list rows inside a panel, plus any element whose text names an element type.
  const out = [];
  const push = (el, why) => {
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 12) return;
    const attrs = {};
    for (const a of el.attributes) attrs[a.name] = a.value;
    const data = {};
    for (const k in attrs) if (k.startsWith('data-') || k.startsWith('aria-')) data[k] = attrs[k];
    out.push({
      why,
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      text: (el.innerText || '').trim().replace(/\n/g, ' ⏎ ').slice(0, 70),
      cls: (el.getAttribute('class') || '').slice(0, 80),
      data,
      box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
    });
  };
  document.querySelectorAll('[class*="layer" i], [data-pacific-component*="layer" i], [data-pacific-source-file*="layer" i], [data-pacific-component*="Layer"]').forEach(e => push(e, 'layer-cls'));
  // Rows that look like a list (role or draggable) mentioning avatar/image/text.
  document.querySelectorAll('[draggable="true"], [role="listitem"], [role="button"], li').forEach(e => {
    const t = (e.innerText || '').toLowerCase();
    if (/avatar|image|video|text|shape|slide|background/.test(t) && (e.innerText||'').length < 60) push(e, 'row');
  });
  return { url: location.href, count: out.length, elements: out };
}
"""


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_layer")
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

        for label, query in [("panel-layer", "?panel=layer"), ("panel-scene", "?panel=scene")]:
            page.goto(base + query, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
            res = page.evaluate(LAYERS_JS)
            (out / f"{label}.json").write_text(json.dumps(res, indent=2))
            print(f"\n=== {label}  url={res['url']} ({res['count']} candidates) ===")
            for e in res["elements"]:
                print(f"  [{e['why']}] <{e['tag']}> role={e['role']} box={e['box']} text={e['text']!r} data={e['data']}")

    print(f"\nDone. Send me the JSON in:\n  {out}")


if __name__ == "__main__":
    main()
