"""
Record what YOU do in the HeyGen editor, so the agent can replicate it exactly.

Installs a click recorder in the create-v4 tab. As you perform the reliable
avatar workflow by hand, it logs each click's element (tag, data-pacific-
component, data-test-id, text, aria-label) and the resulting URL. Records are
kept in localStorage so they survive HeyGen's panel navigations.

Usage:
    python probe_record.py
Then, in the browser, do the flow you want automated. For the single-slide
avatar optimization, start from a create-v4 editor with no avatar selected:
scene 1 -> add avatar -> choose the configured look -> circle -> size/position.
Watch this terminal print each click live.
Press Ctrl+C here when done.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try
import heygen_automation as agent


RECORDER_JS = r"""
() => {
  if (window.__recInstalled) return;
  window.__recInstalled = true;
  const desc = (n) => {
    if (!n || !n.getAttribute) return null;
    return {
      tag: n.tagName ? n.tagName.toLowerCase() : '',
      comp: n.getAttribute('data-pacific-component'),
      testid: n.getAttribute('data-test-id') || n.getAttribute('data-testid'),
      aria: n.getAttribute('aria-label'),
      role: n.getAttribute('role'),
      text: (n.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40),
      cls: (n.getAttribute('class') || '').slice(0, 70),
    };
  };
  const put = (rec) => {
    const store = JSON.parse(localStorage.getItem('__rec') || '[]');
    store.push(rec); localStorage.setItem('__rec', JSON.stringify(store));
  };
  const onClick = (e) => {
    const chain = [];
    let node = e.target, hops = 0;
    while (node && hops < 5) { chain.push(desc(node)); node = node.parentElement; hops++; }
    put({ kind: 'click', t: Date.now(), url: location.href,
          x: Math.round(e.clientX), y: Math.round(e.clientY), chain });
  };
  const onChange = (e) => {
    const el = e.target;
    if (!el || el.tagName !== 'INPUT') return;
    // Label = nearest preceding letter/label text in the field group.
    let lbl = '';
    let g = el.parentElement, hops = 0;
    while (g && hops < 4 && !lbl) {
      const t = (g.innerText || '').trim();
      if (t && t.length <= 20) lbl = t.replace(/\s+/g, ' ');
      g = g.parentElement; hops++;
    }
    put({ kind: e.type, t: Date.now(), url: location.href,
          value: el.value, itype: el.getAttribute('type'), label: lbl });
  };
  document.addEventListener('click', onClick, true);
  document.addEventListener('change', onChange, true);
  document.addEventListener('input', onChange, true);
}
"""


def fmt(ev):
    panel = ev["url"].split("?", 1)[1] if "?" in ev.get("url", "") else ""
    kind = ev.get("kind", "click")
    if kind in ("change", "input"):
        return f"[{panel}] {kind.upper():6} field={ev.get('label')!r} value={ev.get('value')!r}"
    # click
    tag = None
    for n in ev.get("chain", []):
        if not n:
            continue
        ident = n.get("comp") or n.get("testid") or n.get("aria") or (n.get("text") or None)
        if ident:
            tag = f"<{n['tag']}> comp={n.get('comp')} testid={n.get('testid')} aria={n.get('aria')} text={n.get('text')!r}"
            break
    if not tag:
        n0 = next((n for n in ev.get("chain", []) if n), {})
        tag = f"<{n0.get('tag')}> cls={n0.get('cls')!r}"
    return f"CLICK @({ev.get('x')},{ev.get('y')}) [{panel}]  {tag}"


def main():
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_record")
    out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000); break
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

        # Fresh recording; install on this page and all future navigations.
        page.evaluate("() => localStorage.removeItem('__rec')")
        page.add_init_script(RECORDER_JS)
        page.evaluate(RECORDER_JS)

        print("● RECORDING. Do the target editor flow in the browser now.")
        print("  Single-slide avatar flow: scene 1 -> add avatar -> choose look -> circle -> size/position.")
        print("  Press Ctrl+C here when finished.\n")

        seen = 0
        last_fields = None
        try:
            while True:
                try:
                    # Re-install in case of a navigation, then read the log.
                    page.evaluate(RECORDER_JS)
                    store = page.evaluate("() => JSON.parse(localStorage.getItem('__rec') || '[]')")
                except Exception:
                    store = []
                while seen < len(store):
                    print(f"  {seen+1:2d}. " + fmt(store[seen]))
                    seen += 1
                # Snapshot the Position & Size fields (independent of DOM events).
                try:
                    if agent._ps_section(page).count() > 0:
                        fields = tuple(agent._read_field(page, k) for k in ("X", "Y", "W", "H"))
                        if fields != last_fields:
                            print(f"      FIELDS X/Y/W/H = {fields}")
                            last_fields = fields
                except Exception:
                    pass
                time.sleep(0.4)
        except KeyboardInterrupt:
            store = page.evaluate("() => JSON.parse(localStorage.getItem('__rec') || '[]')")
            (out / "recording.json").write_text(json.dumps(store, indent=2))
            print(f"\n\nSaved {len(store)} clicks → {out/'recording.json'}")


if __name__ == "__main__":
    main()
