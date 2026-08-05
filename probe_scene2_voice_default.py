"""
Probe the first-slide-avatar voice-default workflow in the HeyGen editor.

Purpose
-------
When AVATAR_SCENES=first, scene 1 has the avatar voice, but scenes 2+ can keep
HeyGen's random/default voice. This probe captures and optionally drives:

  scene 2 -> Edit Voice -> Switch -> search VA_VOICE.mp4 -> Select voice
  -> Speed = 1 -> Update default settings

It never clicks Generate/Submit. It only operates on an already-open create-v4
editor tab in the user's logged-in debug Chrome.

Run:
  venv/bin/python probe_scene2_voice_default.py

Useful env overrides:
  HEYGEN_DEFAULT_VOICE_NAME=VA_VOICE.mp4
  HEYGEN_CDP_PORT=9333
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Optional

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import Page, sync_playwright

import config
import heygen_automation as agent
from inspect_selectors import COLLECT_JS, render_txt, _urls_to_try


TARGET_VOICE = getattr(config, "DEFAULT_SCENE_VOICE", None) or __import__(
    "os"
).environ.get("HEYGEN_DEFAULT_VOICE_NAME", "VA_VOICE.mp4")


EXTRA_VOICE_JS = r"""
() => {
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const attrs = (el) => {
    const out = {};
    for (const a of el.attributes || []) {
      if (a.name.startsWith("data-") || a.name.startsWith("aria-") || a.name === "role" || a.name === "type") {
        out[a.name] = a.value;
      }
    }
    return out;
  };
  const labelFor = (el) => {
    const id = el.id;
    if (id) {
      const explicit = document.querySelector(`label[for="${CSS.escape(id)}"]`);
      if (explicit) return clean(explicit.innerText);
    }
    let n = el;
    for (let i = 0; n && i < 5; i++, n = n.parentElement) {
      const text = clean(n.innerText);
      if (/speed|volume|similarity|stability|voice engine|model|accent/i.test(text)) return text.slice(0, 160);
    }
    return "";
  };
  const sliders = Array.from(document.querySelectorAll('[role="slider"], input[type="range"]')).map((el) => {
    const r = el.getBoundingClientRect();
    return {
      tag: el.tagName.toLowerCase(),
      text: clean(el.innerText || el.value || el.getAttribute("aria-valuenow") || ""),
      label: labelFor(el),
      value: el.value || el.getAttribute("aria-valuenow"),
      min: el.min || el.getAttribute("aria-valuemin"),
      max: el.max || el.getAttribute("aria-valuemax"),
      step: el.step || el.getAttribute("aria-valuestep"),
      attrs: attrs(el),
      box: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
    };
  });
  const buttons = Array.from(document.querySelectorAll('button,[role="button"]')).map((el) => {
    const r = el.getBoundingClientRect();
    return {
      text: clean(el.innerText || el.getAttribute("aria-label") || ""),
      attrs: attrs(el),
      visible: r.width > 0 && r.height > 0,
      box: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
    };
  }).filter(b => b.visible && /voice|switch|update|settings|select|speed|annie|va_voice|fish|s2/i.test(b.text));
  return { sliders, buttons };
}
"""


def _dump(page: Page, out: Path, step: int, label: str):
    stem = out / f"step{step:02d}_{label}"
    snap = page.evaluate(COLLECT_JS)
    extra = page.evaluate(EXTRA_VOICE_JS)
    stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
    stem.with_name(stem.name + "_extra").with_suffix(".json").write_text(json.dumps(extra, indent=2))
    stem.with_suffix(".txt").write_text(render_txt(snap))
    try:
        page.screenshot(path=str(stem.with_suffix(".png")), full_page=True)
    except Exception:
        pass
    print(f"  captured {snap['count']} elements -> {stem.name}.txt/.json/.png")
    if extra.get("sliders"):
        print("  sliders:")
        for s in extra["sliders"]:
            print(f"    label={s.get('label')!r} value={s.get('value')!r} box={s.get('box')}")
    return snap, extra


def _first_visible_or_none(page: Page, locators, timeout_ms: int = 2000):
    try:
        return agent._first_visible(page, locators, timeout_ms)
    except Exception:
        return None


def _click_first(page: Page, locators, timeout_ms: int = 3000) -> bool:
    loc = _first_visible_or_none(page, locators, timeout_ms)
    if loc is None:
        return False
    agent._click_with_dom_fallback(loc)
    page.wait_for_timeout(1000)
    return True


def _open_edit_voice(page: Page) -> bool:
    # Prefer explicit controls. Fall back to clicking the current voice card.
    candidates = [
        page.get_by_role("button", name=re.compile(r"Edit Voice|Voice Settings", re.I)),
        page.locator('[data-pacific-component*="Voice" i]').filter(has_text=re.compile(r"Annie|Voice|Switch|Fish", re.I)).first,
        page.get_by_text(re.compile(r"Annie\s*-\s*Lifelike|Voice Engine", re.I)).first,
    ]
    return _click_first(page, candidates, 4000)


def _open_switch_voice(page: Page) -> bool:
    return _click_first(
        page,
        [
            page.get_by_role("button", name=re.compile(r"^\s*Switch\s*$", re.I)),
            page.get_by_text(re.compile(r"^\s*Switch\s*$", re.I)),
        ],
        5000,
    )


def _search_and_select_voice(page: Page, voice_name: str) -> bool:
    search = _first_visible_or_none(
        page,
        [
            page.get_by_placeholder(re.compile(r"Search voices|Search", re.I)),
            page.locator('input:visible').filter(has_text=re.compile("")),
        ],
        5000,
    )
    if search is None:
        return False
    search.fill("")
    search.type(voice_name, delay=25)
    page.wait_for_timeout(1800)

    row_text = re.compile(rf"\b{re.escape(voice_name)}\b", re.I)
    # Click the row/card first; the Select voice button becomes enabled.
    _click_first(
        page,
        [
            page.get_by_text(row_text).first,
            page.locator('[role="button"], button, [data-pacific-component]').filter(has_text=row_text).first,
        ],
        5000,
    )
    page.wait_for_timeout(1000)
    return _click_first(
        page,
        [
            page.get_by_role("button", name=re.compile(r"^\s*Select voice\s*$", re.I)),
            page.get_by_text(re.compile(r"^\s*Select voice\s*$", re.I)),
        ],
        5000,
    )


def _set_speed_one(page: Page) -> Optional[bool]:
    """Best-effort set Speed slider to 1. Returns None if no slider was found."""
    result = page.evaluate(
        r"""
        () => {
          const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
          const sliders = Array.from(document.querySelectorAll('[role="slider"], input[type="range"]'));
          const score = (el) => {
            let text = "";
            let n = el;
            for (let i = 0; n && i < 6; i++, n = n.parentElement) text += " " + clean(n.innerText);
            return /speed/i.test(text) ? 2 : 0;
          };
          const el = sliders.sort((a, b) => score(b) - score(a))[0];
          if (!el || score(el) === 0) return {found:false};
          const before = el.value || el.getAttribute("aria-valuenow");
          if ("value" in el) {
            const max = parseFloat(el.max || el.getAttribute("aria-valuemax") || "2");
            const min = parseFloat(el.min || el.getAttribute("aria-valuemin") || "0");
            const value = Math.max(min, Math.min(max, 1));
            el.value = String(value);
            el.dispatchEvent(new Event("input", {bubbles:true}));
            el.dispatchEvent(new Event("change", {bubbles:true}));
          } else {
            el.setAttribute("aria-valuenow", "1");
            el.dispatchEvent(new Event("input", {bubbles:true}));
            el.dispatchEvent(new Event("change", {bubbles:true}));
          }
          return {found:true, before, after: el.value || el.getAttribute("aria-valuenow")};
        }
        """
    )
    if not result.get("found"):
        return None
    page.wait_for_timeout(1000)
    return True


def _click_update_default(page: Page) -> bool:
    return _click_first(
        page,
        [
            page.get_by_role("button", name=re.compile(r"Update default settings", re.I)),
            page.get_by_text(re.compile(r"Update default settings", re.I)),
        ],
        5000,
    )


def main():
    out = Path(__file__).parent / "selectors_dump" / (
        dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_scene2_voice_default"
    )
    out.mkdir(parents=True, exist_ok=True)
    print(f"Dumps -> {out}")
    print(f"Target voice -> {TARGET_VOICE}\n")

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                print(f"connected via {url}")
                break
            except Exception as e:
                print(f"  failed {url}: {e}")
        if browser is None:
            print("could not connect to Chrome. Is debug Chrome running?")
            return

        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "app.heygen.com/create-v4/" in (p.url or ""):
                    page = p
                    break
            if page:
                break
        if page is None:
            print("No create-v4 editor tab open. Create/import a draft, then rerun.")
            return

        page.bring_to_front()
        base = (page.url or "").split("?")[0]
        print(f"Editor -> {base}")
        step = 0

        page.goto(base + "?panel=scene&subPanel=voice", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        step += 1
        _dump(page, out, step, "voice_panel_before_scene2")

        selected = agent._select_scene(page, 1, timeout_ms=12000)
        print(f"scene 2 selected -> {selected}")
        page.wait_for_timeout(1500)
        step += 1
        _dump(page, out, step, "scene2_voice_subpanel")

        opened = _open_edit_voice(page)
        print(f"edit voice opened -> {opened}")
        page.wait_for_timeout(1500)
        step += 1
        _dump(page, out, step, "edit_voice")

        switched = _open_switch_voice(page)
        print(f"switch modal opened -> {switched}")
        page.wait_for_timeout(1500)
        step += 1
        _dump(page, out, step, "select_voice_modal")

        picked = _search_and_select_voice(page, TARGET_VOICE)
        print(f"voice selected -> {picked}")
        page.wait_for_timeout(2500)
        step += 1
        _dump(page, out, step, "after_voice_select")

        speed = _set_speed_one(page)
        print(f"speed set result -> {speed}")
        page.wait_for_timeout(1000)
        step += 1
        _dump(page, out, step, "after_speed_one")

        updated = _click_update_default(page)
        print(f"update default clicked -> {updated}")
        page.wait_for_timeout(2000)
        step += 1
        _dump(page, out, step, "after_update_default")

    print(f"\nDone. Probe artifacts:\n  {out}")


if __name__ == "__main__":
    main()
