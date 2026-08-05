"""
Observe what the Layers toolbar button (data-test-id="layer-menu-button") does:
does it open the layer list (LayerPreviewDisplay entries) or a dropdown menu?

No interaction needed — just have the create-v4 editor tab open on a scene.

Usage:
    python probe_layerbtn.py
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try


DUMP_JS = r"""
() => {
  const q = (s) => document.querySelectorAll(s).length;
  const rows = [];
  document.querySelectorAll('[data-pacific-component*="Layer" i], [class*="layer" i]').forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.width < 15 || r.height < 10) return;
    rows.push({
      comp: el.getAttribute('data-pacific-component'),
      tag: el.tagName.toLowerCase(),
      text: (el.innerText||'').trim().replace(/\n/g,' ⏎ ').slice(0,50),
      box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
    });
  });
  return {
    url: location.href,
    counts: {
      LayerPreviewDisplay: q('[data-pacific-component="LayerPreviewDisplay"]'),
      SceneElementLayer: q('[data-pacific-component="SceneElementLayer"]'),
      ContextToolbarSection: q('[data-pacific-component="ContextToolbarSection"]'),
    },
    rows: rows.slice(0, 20),
  };
}
"""


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_layerbtn")
    out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000); break
            except Exception:
                continue
        if browser is None:
            print("❌ could not connect"); return
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""):
                    page = p; break
            if page:
                break
        if page is None:
            print("❌ No create-v4 tab"); return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]
        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)

        btn = page.locator('[data-test-id="layer-menu-button"]')
        print("layer-menu-button count:", btn.count())
        if btn.count():
            bb = btn.first.bounding_box()
            print("  button box:", bb)
            btn.first.click()
            page.wait_for_timeout(2500)

        res = page.evaluate(DUMP_JS)
        (out / "after_click.json").write_text(json.dumps(res, indent=2))
        print("\nAfter clicking Layers button:")
        print("  url:", res["url"])
        print("  counts:", res["counts"])
        for r in res["rows"]:
            print(f"   <{r['tag']}> comp={r['comp']} box={r['box']} text={r['text']!r}")

    print(f"\nDone → {out}")


if __name__ == "__main__":
    main()
