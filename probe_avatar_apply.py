"""
Probe HeyGen avatar picker behavior without creating a video.

It uploads a deck, opens the avatar picker, searches the configured avatar,
clicks the configured look asset, and writes before/after DOM snapshots so we
can see whether HeyGen now requires a separate "Add avatar"/Apply action.

Usage:
    HEYGEN_CDP_PORT=9333 python probe_avatar_apply.py /path/to/deck.pptx
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

import config
import heygen_automation as agent
from inspect_selectors import _urls_to_try


SNAPSHOT_JS = r"""
([name, asset]) => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none";
  };
  const text = (el) => (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
  const rows = Array.from(document.querySelectorAll('[data-pacific-component="AvatarGroupTableRow"]'));
  const row = rows.find(r => text(r).toLowerCase().includes(name.toLowerCase()));
  const looks = row ? Array.from(row.querySelectorAll('[data-pacific-component="LookThumbnail"]')) : [];
  const buttons = Array.from(document.querySelectorAll('button,[role="button"]'))
    .filter(visible)
    .map((b, i) => {
      const r = b.getBoundingClientRect();
      return {
        i,
        tag: b.tagName.toLowerCase(),
        text: text(b),
        aria: b.getAttribute("aria-label"),
        component: b.getAttribute("data-pacific-component"),
        disabled: b.disabled || b.getAttribute("aria-disabled") === "true",
        box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        hasAsset: (b.outerHTML || "").includes(asset),
      };
    });
  return {
    url: location.href,
    chooseAvatarVisible: !!Array.from(document.querySelectorAll("body *")).find(
      el => visible(el) && /^Choose Avatar$/i.test(text(el))
    ),
    noAvatarVisible: !!Array.from(document.querySelectorAll("body *")).find(
      el => visible(el) && /^No Avatar$/i.test(text(el))
    ),
    rowText: row ? text(row) : null,
    rowHtml: row ? row.outerHTML : null,
    lookCount: looks.length,
    looks: looks.map((el, i) => {
      const r = el.getBoundingClientRect();
      const imgs = Array.from(el.querySelectorAll("img")).map(img => ({
        src: img.getAttribute("src"),
        alt: img.getAttribute("alt"),
      }));
      return {
        i,
        text: text(el),
        component: el.getAttribute("data-pacific-component"),
        visible: visible(el),
        selected: el.getAttribute("aria-selected") || el.getAttribute("data-selected") || el.className,
        hasAsset: (el.outerHTML || "").includes(asset),
        box: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
        imgs,
      };
    }),
    buttons,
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


def write_json(out: Path, name: str, data: dict) -> None:
    (out / f"{name}.json").write_text(json.dumps(data, indent=2))


def main() -> int:
    deck = pick_pptx(sys.argv)
    out = Path(__file__).parent / "selectors_dump" / (
        dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_avatar_apply"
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

        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "heygen.com" in (p.url or ""):
                    page = p
                    break
            if page:
                break
        if page is None:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()

        page.bring_to_front()
        page.goto(config.HEYGEN_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except PWTimeout:
            pass

        print("Uploading deck...")
        agent._step_upload(page, deck, None, [])
        page.wait_for_timeout(1000)

        def open_picker_and_search():
            print("Opening avatar picker...")
            page.locator('[data-pacific-component="PPTAvatarSelector"] button').first.click()
            try:
                page.get_by_text(re.compile(r"Choose Avatar", re.I)).first.wait_for(timeout=15000)
            except PWTimeout:
                pass
            try:
                tab = page.get_by_role("tab", name=re.compile(r"My Avatars", re.I))
                if tab.count() and tab.first.is_visible():
                    tab.first.click()
            except Exception:
                pass
            try:
                search = page.get_by_placeholder(re.compile(r"search", re.I))
                if search.count() and search.first.is_visible():
                    search.first.fill(config.AVATAR_NAME)
                    page.wait_for_timeout(1200)
            except Exception:
                pass

        def is_no_avatar_visible() -> bool:
            snap = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
            return bool(snap.get("noAvatarVisible"))

        open_picker_and_search()

        before = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
        write_json(out, "before_click", before)
        try:
            page.screenshot(path=str(out / "before_click.png"), full_page=True)
        except Exception:
            pass
        print(f"Before click: row={before.get('rowText')!r}, looks={before.get('lookCount')}")

        row = page.locator('[data-pacific-component="AvatarGroupTableRow"]').filter(
            has_text=re.compile(re.escape(config.AVATAR_NAME), re.I)
        ).first
        looks = row.locator('[data-pacific-component="LookThumbnail"]')
        clicked = False
        if before.get("lookCount"):
            for i in range(looks.count()):
                el = looks.nth(i)
                try:
                    html = el.evaluate("e => e.outerHTML")
                except Exception:
                    continue
                if config.AVATAR_LOOK_MATCH in html:
                    print(f"Clicking configured asset at visible look index {i}...")
                    el.scroll_into_view_if_needed()
                    el.click(timeout=5000)
                    clicked = True
                    break
            if not clicked:
                idx = min(config.AVATAR_LOOK_INDEX, max(looks.count() - 1, 0))
                print(f"Asset not found; clicking fallback index {idx}...")
                looks.nth(idx).click(timeout=5000)
        else:
            print("List row not visible; skipping list-thumbnail click.")

        page.wait_for_timeout(1500)
        after = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
        write_json(out, "after_click", after)
        print(
            "After click: "
            f"chooseAvatarVisible={after.get('chooseAvatarVisible')}, "
            f"noAvatarVisible={after.get('noAvatarVisible')}"
        )
        print("Visible buttons after click:")
        for b in after.get("buttons", []):
            label = b.get("text") or b.get("aria") or ""
            if label or b.get("hasAsset"):
                print(f"  - {label!r} component={b.get('component')} disabled={b.get('disabled')}")

        try:
            page.screenshot(path=str(out / "after_click.png"), full_page=True)
        except Exception:
            pass

        trial_results = []
        if is_no_avatar_visible():
            print("Trying every visible look index...")
            for trial_idx in range(before.get("lookCount") or 0):
                open_picker_and_search()
                row = page.locator('[data-pacific-component="AvatarGroupTableRow"]').filter(
                    has_text=re.compile(re.escape(config.AVATAR_NAME), re.I)
                ).first
                trial_looks = row.locator('[data-pacific-component="LookThumbnail"]')
                try:
                    trial_looks.nth(trial_idx).click(timeout=5000)
                except Exception as exc:
                    trial_results.append({"index": trial_idx, "error": str(exc)})
                    continue
                page.wait_for_timeout(1300)
                snap = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
                ok = not bool(snap.get("noAvatarVisible")) and not bool(snap.get("chooseAvatarVisible"))
                trial_results.append({
                    "index": trial_idx,
                    "applied": ok,
                    "noAvatarVisible": snap.get("noAvatarVisible"),
                    "chooseAvatarVisible": snap.get("chooseAvatarVisible"),
                    "buttons": [
                        b for b in snap.get("buttons", [])
                        if b.get("text") or b.get("aria") or b.get("hasAsset")
                    ],
                })
                print(
                    f"  index {trial_idx}: applied={ok}, "
                    f"noAvatarVisible={snap.get('noAvatarVisible')}, "
                    f"chooseAvatarVisible={snap.get('chooseAvatarVisible')}"
                )
                if ok:
                    break
            write_json(out, "try_all_results", {"results": trial_results})

        if is_no_avatar_visible():
            print("Trying Grid view asset click...")
            open_picker_and_search()
            try:
                grid = page.get_by_role("button", name=re.compile(r"^\s*Grid\s*$", re.I))
                if grid.count() and grid.first.is_visible():
                    grid.first.click()
                    page.wait_for_timeout(1200)
            except Exception as exc:
                print(f"  Grid toggle failed: {exc}")
            grid_before = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
            write_json(out, "grid_before_click", grid_before)
            try:
                page.screenshot(path=str(out / "grid_before_click.png"), full_page=True)
            except Exception:
                pass
            target = page.locator(f'img[src*="{config.AVATAR_LOOK_MATCH}"]').first
            if target.count():
                target.scroll_into_view_if_needed()
                target.click(timeout=5000, force=True)
                page.wait_for_timeout(1500)
            grid_after = page.evaluate(SNAPSHOT_JS, [config.AVATAR_NAME, config.AVATAR_LOOK_MATCH])
            write_json(out, "grid_after_click", grid_after)
            print(
                "Grid after click: "
                f"chooseAvatarVisible={grid_after.get('chooseAvatarVisible')}, "
                f"noAvatarVisible={grid_after.get('noAvatarVisible')}"
            )
            try:
                page.screenshot(path=str(out / "grid_after_click.png"), full_page=True)
            except Exception:
                pass
        print(f"Probe output: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
