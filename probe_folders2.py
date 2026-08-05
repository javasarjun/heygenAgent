"""
Find how folders expand in the Generate destination picker: dump a folder row's
inner controls (chevron?), click the row, and see what changes.

Usage: python probe_folders2.py   (opens Generate, Escapes at end — no submit)
"""
from __future__ import annotations
import json, re
from pathlib import Path
from playwright.sync_api import sync_playwright
import config
from inspect_selectors import _urls_to_try

_LOG = []
def print(*a, **k):  # tee to file
    import builtins
    builtins.print(*a, **k)
    _LOG.append(" ".join(str(x) for x in a))

ROWS_JS = r"""
() => [...document.querySelectorAll('[data-pacific-component="FolderRow"]')].map((el,i)=>{
  const r = el.getBoundingClientRect();
  return { i, text:(el.innerText||'').trim().replace(/\s+/g,' ').slice(0,30),
           x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width) };
});
"""

ROW_DETAIL_JS = r"""
(name) => {
  const row = [...document.querySelectorAll('[data-pacific-component="FolderRow"]')]
    .find(e => (e.innerText||'').trim().toLowerCase().startsWith(name.toLowerCase()));
  if(!row) return {error:'row not found'};
  const kids = [...row.querySelectorAll('*')].filter(e=>{
    const tag=e.tagName.toLowerCase();
    return tag==='button'||tag==='svg'||e.getAttribute('role')||/chevron|arrow|expand|caret|toggle/i.test(e.getAttribute('class')||'');
  }).slice(0,12).map(e=>{
    const r=e.getBoundingClientRect();
    return { tag:e.tagName.toLowerCase(), role:e.getAttribute('role'),
             cls:(e.getAttribute('class')||'').slice(0,50),
             x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height) };
  });
  const rb = row.getBoundingClientRect();
  return { rowBox:{x:Math.round(rb.x),y:Math.round(rb.y),w:Math.round(rb.width),h:Math.round(rb.height)}, kids };
}
"""

def main():
    with sync_playwright() as pw:
        browser=None
        for url in _urls_to_try():
            try: browser=pw.chromium.connect_over_cdp(url,timeout=15000); break
            except Exception: continue
        if not browser: print("no connect"); return
        page=None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""): page=p; break
            if page: break
        if not page: print("no tab"); return
        page.bring_to_front()
        page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I)).first.click()
        page.wait_for_timeout(2000)
        page.locator('xpath=//*[normalize-space(text())="Save to"]/following::*[@role="button"][1]').first.click()
        page.wait_for_timeout(1500)

        print("ROWS before:", json.dumps(page.evaluate(ROWS_JS)))
        print("\narjun row detail:", json.dumps(page.evaluate(ROW_DETAIL_JS, "arjun"), indent=2))

        # Click the arjun row (center) and see what appears.
        row = page.locator('[data-pacific-component="FolderRow"]').filter(has_text=re.compile(r"^\s*arjun\s*$", re.I))
        print("\nClicking arjun row center…")
        try: row.first.click(); page.wait_for_timeout(1500)
        except Exception as e: print("click err", e)
        print("ROWS after center-click:", json.dumps(page.evaluate(ROWS_JS)))

        # Try clicking the CHEVRON button (first button inside the row, ~x722).
        try:
            chev = row.first.locator("button").first
            print("\nClicking arjun's first inner button (chevron)…")
            chev.click(); page.wait_for_timeout(1500)
            print("ROWS after chevron click:", json.dumps(page.evaluate(ROWS_JS)))
        except Exception as e:
            print("chevron err", e)

        try: page.keyboard.press("Escape")
        except Exception: pass
    print("\nDone (no submit).")
    out = Path(__file__).parent / "selectors_dump"; out.mkdir(exist_ok=True)
    (out / "folders2.log").write_text("\n".join(_LOG) + "\n")

if __name__ == "__main__":
    main()
