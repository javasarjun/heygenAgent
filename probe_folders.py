"""
Inspect the destination folder picker in the Generate dialog: is it an
expandable tree, and what's visible? Opens Generate -> Save to, dumps every
FolderRow (text, position, visibility), then Escapes (no submit).

Usage:
    python probe_folders.py
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try

FOLDERS_JS = r"""
() => {
  const rows = [...document.querySelectorAll('[data-pacific-component="FolderRow"]')].map((el, i) => {
    const r = el.getBoundingClientRect();
    return {
      i, text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40),
      x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
      visible: r.width > 0 && r.height > 0,
    };
  });
  return { url: location.href, count: rows.length, rows };
}
"""

def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_folders")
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

        print("Generate…")
        page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I)).first.click()
        page.wait_for_timeout(2000)
        print("Open Save-to picker…")
        save_to = page.locator('xpath=//*[normalize-space(text())="Save to"]/following::*[@role="button"][1]')
        try:
            save_to.first.click(); page.wait_for_timeout(1500)
        except Exception as e:
            print("save-to click failed:", e)

        snap = page.evaluate(FOLDERS_JS)
        (out / "folders.json").write_text(json.dumps(snap, indent=2))
        print(f"\nFolderRows ({snap['count']}):  url={snap['url']}")
        for r in snap["rows"]:
            print(f"  [{r['i']}] y={r['y']} x={r['x']} vis={r['visible']} text={r['text']!r}")

        # Also try clicking the target subfolder directly and re-dump.
        target = config.DEST_FOLDERS[-1] if config.DEST_FOLDERS else "s8"
        print(f"\nTrying to click target '{target}' directly…")
        try:
            row = page.locator('[data-pacific-component="FolderRow"]').filter(
                has_text=re.compile(rf"^\s*{re.escape(target)}\s*$", re.I))
            if row.count() and row.first.is_visible():
                row.first.click(); page.wait_for_timeout(800)
                print(f"  clicked '{target}'.  (look for a highlighted/selected state)")
            else:
                print(f"  '{target}' not directly visible (count={row.count()})")
        except Exception as e:
            print("  err:", e)

        print("Escape (no submit).")
        try: page.keyboard.press("Escape")
        except Exception: pass
    print(f"\nDone → {out}")

if __name__ == "__main__":
    main()
