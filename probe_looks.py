"""
Enumerate the "looks" of your avatar group in the HeyGen avatar picker.

Goal: find which look corresponds to avatar id a2_i47owigjmvx2 so the agent can
select the exact version of you, not just look #0.

It drives: reset tab → upload a deck → open "Add avatar" → search your name →
dump every LookThumbnail in your row (index, image URL, alt/title, any attrs),
both collapsed and after expanding the "+N" more button.

Usage:
    python probe_looks.py "/path/to/deck.pptx"
    python probe_looks.py           # newest .pptx found under config.COURSE_DIR (recursive)

Nothing is submitted (no Create Video). Send me the printed dump / the JSON file.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

import config
from inspect_selectors import _urls_to_try
import heygen_automation as agent


LOOKS_JS = r"""
(name) => {
  const rows = Array.from(document.querySelectorAll('[data-pacific-component="AvatarGroupTableRow"]'));
  const row = rows.find(r => (r.innerText||'').toLowerCase().includes(name.toLowerCase()));
  if (!row) return { error: "row not found", rowsSeen: rows.map(r => (r.innerText||'').split('\n')[0]) };
  const looks = Array.from(row.querySelectorAll('[data-pacific-component="LookThumbnail"]'));
  const dumpImgs = (el) => Array.from(el.querySelectorAll('img')).map(im => ({
    src: im.getAttribute('src'), srcset: im.getAttribute('srcset'), alt: im.getAttribute('alt')
  }));
  return {
    rowText: row.innerText,
    lookCount: looks.length,
    looks: looks.map((b, i) => {
      const attrs = {}; for (const a of b.attributes) attrs[a.name] = a.value;
      const r = b.getBoundingClientRect();
      return {
        index: i,
        text: (b.innerText||'').trim(),
        title: b.getAttribute('title'),
        ariaLabel: b.getAttribute('aria-label'),
        visible: r.width > 0 && r.height > 0,
        imgs: dumpImgs(b),
        attrs,
      };
    }),
    rowImgs: dumpImgs(row),
  };
}
"""


def pick_pptx(argv) -> str:
    if len(argv) > 1:
        p = Path(argv[1]).expanduser()
        if not p.is_file():
            print(f"Not a file: {p}"); sys.exit(1)
        return str(p)
    course = Path(config.COURSE_DIR).expanduser()
    decks = sorted(course.rglob("*.pptx"), key=lambda x: x.stat().st_mtime, reverse=True)
    if not decks:
        print(f"No deck passed and none under {course}. Run: python probe_looks.py /path/deck.pptx")
        sys.exit(1)
    print(f"Using newest deck: {decks[0]}")
    return str(decks[0])


def find_id(dump: dict, avatar_id: str):
    hits = []
    for lk in dump.get("looks", []):
        blob = json.dumps(lk)
        if avatar_id in blob:
            hits.append(lk["index"])
    return hits


def main():
    deck = pick_pptx(sys.argv)
    out = Path(__file__).parent / "selectors_dump" / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_looks")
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

        # Attach to a heygen tab, reset to the entry screen.
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "heygen.com" in (p.url or ""):
                    page = p; break
            if page:
                break
        if page is None:
            page = (browser.contexts[0] if browser.contexts else browser.new_context()).new_page()
        page.bring_to_front()
        page.goto(config.HEYGEN_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except PWTimeout:
            pass

        # Upload + reach the config screen using the real agent step.
        print("Uploading deck to reach the config screen…")
        agent._step_upload(page, deck, None, [])
        page.wait_for_timeout(1500)

        # Open avatar picker.
        print("Opening avatar picker…")
        page.get_by_role("button", name=re.compile(r"Add avatar", re.I)).first.click()
        try:
            page.get_by_text(re.compile(r"Choose Avatar", re.I)).first.wait_for(timeout=15000)
        except PWTimeout:
            pass
        # Search for the name.
        try:
            s = page.get_by_placeholder(re.compile(r"search", re.I))
            if s.count():
                s.first.fill(config.AVATAR_NAME); page.wait_for_timeout(1200)
        except Exception:
            pass

        collapsed = page.evaluate(LOOKS_JS, config.AVATAR_NAME)
        (out / "looks_collapsed.json").write_text(json.dumps(collapsed, indent=2))

        # Detail-view dump JS: after opening the group, grab every look tile
        # (a clickable element containing an <img>) with its image URL + order.
        DETAIL_JS = r"""
        () => {
          const tiles = [];
          const seen = new Set();
          document.querySelectorAll('img').forEach(img => {
            const src = img.getAttribute('src') || '';
            if (!/heygen\.ai/.test(src)) return;
            // nearest clickable ancestor
            let el = img, hops = 0, clickable = null;
            while (el && hops < 6) {
              const tag = el.tagName ? el.tagName.toLowerCase() : '';
              if (tag === 'button' || el.getAttribute('role') === 'button' || tag === 'a') { clickable = el; break; }
              el = el.parentElement; hops++;
            }
            const host = clickable || img;
            if (seen.has(host)) return; seen.add(host);
            const r = host.getBoundingClientRect();
            tiles.push({
              order: tiles.length,
              src,
              alt: img.getAttribute('alt') || '',
              inSidebar: r.x < 200,
              visible: r.width > 0 && r.height > 0,
              box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
              hostTag: host.tagName ? host.tagName.toLowerCase() : null,
              hostComponent: host.getAttribute ? host.getAttribute('data-pacific-component') : null,
            });
          });
          return { url: location.href, tiles };
        }
        """

        # Try to expand the "+N" more button to render remaining looks.
        try:
            row = page.locator('[data-pacific-component="AvatarGroupTableRow"]').filter(
                has_text=re.compile(re.escape(config.AVATAR_NAME), re.I)).first
            more = row.locator('[data-pacific-component="LookThumbnail"]').filter(
                has_text=re.compile(r"^\+\d+$"))
            if more.count() and more.first.is_visible():
                print("Expanding '+N' looks…")
                more.first.click()
                page.wait_for_timeout(1500)
        except Exception as e:
            print(f"  expand failed (non-fatal): {e}")

        # Dump the detail view (all look tiles with their images).
        page.wait_for_timeout(800)
        detail = page.evaluate(DETAIL_JS)
        (out / "looks_detail.json").write_text(json.dumps(detail, indent=2))

        looks = [t for t in detail.get("tiles", []) if not t["inSidebar"] and t["visible"]]
        print("\n================= LOOK TILES (detail view) =================")
        for t in looks:
            print(f"[{t['order']}] {t['src'][:110]}")
        print(f"\n{len(looks)} content look-tiles captured.")
        print(f"Full dumps: {out}")

        # Write a simple HTML gallery so you can SEE each look and its index.
        gallery = ["<html><body style='font-family:sans-serif;background:#111;color:#eee'>",
                   "<h2>arjun vaid — looks (index shown under each)</h2>",
                   "<div style='display:flex;flex-wrap:wrap;gap:16px'>"]
        for i, t in enumerate(looks):
            gallery.append(
                f"<div style='text-align:center'><img src='{t['src']}' "
                f"style='width:160px;height:160px;object-fit:cover;border-radius:8px'/>"
                f"<div style='font-size:20px;font-weight:bold'>{i}</div></div>"
            )
        gallery.append("</div></body></html>")
        (out / "looks_gallery.html").write_text("\n".join(gallery))
        print(f"\nOpen this to see each look with its index:\n  {out/'looks_gallery.html'}")


if __name__ == "__main__":
    main()
