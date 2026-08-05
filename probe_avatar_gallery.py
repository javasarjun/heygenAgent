"""
Create a gallery of a HeyGen avatar group's detail looks.

This follows the current working picker flow:
Add avatar -> My Avatars -> search name -> Grid -> avatar card -> detail cards.

Usage:
    HEYGEN_CDP_PORT=9333 HEYGEN_AVATAR_NAME='upload.mov' \
      python probe_avatar_gallery.py /path/to/deck.pptx
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

import config
import heygen_automation as agent
from inspect_selectors import _urls_to_try


DETAIL_JS = r"""
() => {
  const visible = el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  const text = el => (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
  return Array.from(document.querySelectorAll('[data-pacific-component="PrivatePhotoAvatarCard"]'))
    .map((card, index) => {
      const r = card.getBoundingClientRect();
      const imgs = Array.from(card.querySelectorAll("img")).map(img => ({
        src: img.getAttribute("src") || "",
        alt: img.getAttribute("alt") || "",
      }));
      return {
        index,
        text: text(card),
        visible: visible(card),
        box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        imgs,
        html: card.outerHTML,
      };
    });
}
"""

SCROLL_DETAIL_JS = r"""
() => {
  const visible = el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  const candidates = Array.from(document.querySelectorAll("*"))
    .filter(el => visible(el) && el.scrollHeight > el.clientHeight + 80)
    .filter(el => el.querySelector('[data-pacific-component="PrivatePhotoAvatarCard"]'));
  let best = candidates[0] || document.scrollingElement || document.documentElement;
  for (const el of candidates) {
    if (el.scrollHeight > best.scrollHeight) best = el;
  }
  const before = best.scrollTop || 0;
  best.scrollTop = before + Math.max(450, Math.round(best.clientHeight * 0.7));
  return {
    before,
    after: best.scrollTop || 0,
    max: Math.max(0, best.scrollHeight - best.clientHeight),
    tag: best.tagName,
    component: best.getAttribute && best.getAttribute("data-pacific-component"),
  };
}
"""


def pick_pptx(argv: list[str]) -> str:
    if len(argv) > 1:
        p = Path(argv[1]).expanduser()
        if not p.is_file():
            print(f"Not a file: {p}")
            sys.exit(1)
        return str(p)
    course = Path(config.COURSE_DIR).expanduser()
    decks = sorted(course.rglob("*.pptx"), key=lambda x: x.stat().st_mtime, reverse=True)
    if not decks:
        print(f"No deck passed and none under {course}.")
        sys.exit(1)
    print(f"Using newest deck: {decks[0]}")
    return str(decks[0])


def main() -> int:
    deck = pick_pptx(sys.argv)
    avatar_name = config.AVATAR_NAME
    out = Path(__file__).parent / "selectors_dump" / (
        dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_avatar_gallery"
    )
    out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = None
        last_err = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                print(f"Connected to {url}")
                break
            except Exception as exc:
                last_err = exc
        if browser is None:
            print(f"Could not connect to Chrome CDP: {last_err}")
            return 1

        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()
        page.goto(config.HEYGEN_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except PWTimeout:
            pass

        print("Uploading deck...")
        agent._step_upload(page, deck, None, [])

        print(f"Opening avatar picker and searching {avatar_name!r}...")
        page.locator('[data-pacific-component="PPTAvatarSelector"] button').first.click()
        page.wait_for_timeout(1000)
        try:
            tab = page.get_by_role("tab", name=re.compile(r"My Avatars", re.I))
            if tab.count() and tab.first.is_visible():
                tab.first.click()
        except Exception:
            pass
        search = page.get_by_placeholder(re.compile(r"search", re.I)).first
        search.fill(avatar_name)
        page.wait_for_timeout(1200)

        grid = page.get_by_role("button", name=re.compile(r"^\s*Grid\s*$", re.I))
        if grid.count() and grid.first.is_visible():
            grid.first.click()
            page.wait_for_timeout(1000)

        name_pat = re.compile(re.escape(avatar_name), re.I)
        card = page.locator('[data-pacific-component="AvatarGroupGridCard"]').filter(has_text=name_pat).first
        card.wait_for(state="visible", timeout=20000)
        card.click(timeout=5000)
        page.wait_for_timeout(1500)

        cards_by_key = {}
        scroll_log = []
        for _ in range(30):
            for card_data in page.evaluate(DETAIL_JS):
                key = json.dumps([
                    card_data.get("text", ""),
                    [img.get("src", "") for img in card_data.get("imgs", [])],
                ])
                if key not in cards_by_key:
                    cards_by_key[key] = card_data
            moved = page.evaluate(SCROLL_DETAIL_JS)
            scroll_log.append(moved)
            page.wait_for_timeout(450)
            if moved["after"] == moved["before"] or moved["after"] >= moved["max"]:
                for card_data in page.evaluate(DETAIL_JS):
                    key = json.dumps([
                        card_data.get("text", ""),
                        [img.get("src", "") for img in card_data.get("imgs", [])],
                    ])
                    if key not in cards_by_key:
                        cards_by_key[key] = card_data
                break

        cards = list(cards_by_key.values())
        for i, card_data in enumerate(cards):
            card_data["index"] = i
        (out / "detail_cards.json").write_text(json.dumps(cards, indent=2))
        (out / "scroll_log.json").write_text(json.dumps(scroll_log, indent=2))
        page.screenshot(path=str(out / "detail_gallery.png"), full_page=True)

        gallery = [
            "<html><body style='font-family:sans-serif;background:#111;color:#eee'>",
            f"<h2>{html.escape(avatar_name)} - detail looks</h2>",
            "<div style='display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:18px'>",
        ]
        for card_data in cards:
            src = ""
            if card_data.get("imgs"):
                src = card_data["imgs"][0].get("src", "")
            label = card_data.get("text", "")
            gallery.append(
                "<div style='background:#222;padding:10px;border-radius:8px'>"
                f"<img src='{html.escape(src)}' style='width:100%;aspect-ratio:1/1;object-fit:cover;border-radius:6px'/>"
                f"<div style='font-size:28px;font-weight:bold;margin-top:8px'>#{card_data['index']}</div>"
                f"<div style='font-size:13px;color:#ccc'>{html.escape(label)}</div>"
                "</div>"
            )
        gallery.append("</div></body></html>")
        (out / "looks_gallery.html").write_text("\n".join(gallery))

        print(f"Captured {len(cards)} detail look card(s).")
        print(f"Gallery: {out / 'looks_gallery.html'}")
        print(f"JSON: {out / 'detail_cards.json'}")
        page.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
