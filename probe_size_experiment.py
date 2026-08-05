"""
Experiment: find the ASPECT-LOCK toggle in the avatar Image > Position & Size
panel, so we can set W=210 AND H=210 (square) instead of the locked 249x210.

Opens the avatar dialog on the current scene, observes aspect-lock behavior, then
clicks each button in the Position & Size section to see which one lets W=210
stick while H stays 210.

Usage:
    python probe_size_experiment.py
Writes selectors_dump/size_experiment.log
"""
from __future__ import annotations

import importlib
from pathlib import Path

from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try
import heygen_automation as agent

importlib.reload(agent)

LOG = []
def log(*a):
    s = " ".join(str(x) for x in a); print(s, flush=True); LOG.append(s)

def rd(page):
    return {k: agent._read_field(page, k) for k in ("X", "Y", "W", "H")}

def main():
    t = config.STEP_TIMEOUT_MS
    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                browser = pw.chromium.connect_over_cdp(url, timeout=15000); break
            except Exception:
                continue
        if browser is None:
            log("❌ no connect"); return
        page = None
        for ctx in browser.contexts:
            for p in ctx.pages:
                if "create-v4" in (p.url or ""):
                    page = p; break
            if page:
                break
        if page is None:
            log("❌ no create-v4 tab"); return
        page.bring_to_front()
        base = (page.url or "").split("?")[0]
        if "panel=scene" not in (page.url or ""):
            page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)

        log("Opening avatar dialog…")
        if not agent._open_avatar_dialog(page, t):
            log("❌ could not open avatar dialog"); _save(); return
        log("initial:", rd(page))

        # Observe aspect-lock: set H then W and read.
        agent._fill_field(page, "H", 210); log("after H=210:", rd(page))
        agent._fill_field(page, "W", 210); log("after W=210:", rd(page))
        square = rd(page)
        log("=> locked?" , "NO (already square)" if square["W"] == square["H"] == 210 else "YES (aspect-locked)")

        # Enumerate buttons in the Position & Size section.
        sec = agent._ps_section(page).first
        btns = sec.locator("button")
        n = btns.count()
        log(f"\nPosition&Size section has {n} button(s):")
        for i in range(n):
            try:
                b = btns.nth(i).bounding_box()
            except Exception:
                b = None
            log(f"  button {i}: box={b}")

        # Try each button: reset to non-square (H=210 -> W~249), click button,
        # set W=210, and see if H stays 210 (=> that button unlocked aspect).
        for i in range(n):
            try:
                agent._fill_field(page, "H", 210)
                before = rd(page)
                agent._ps_section(page).first.locator("button").nth(i).click()
                page.wait_for_timeout(500)
                agent._fill_field(page, "W", 210)
                after = rd(page)
                log(f"  BTN {i}: before(H=210)={before}  ->afterClick+W210={after}"
                    + ("   <<< UNLOCKS (square!)" if after.get("W") == 210 and after.get("H") == 210 else ""))
                # toggle back
                try:
                    agent._ps_section(page).first.locator("button").nth(i).click()
                    page.wait_for_timeout(300)
                except Exception:
                    pass
            except Exception as e:
                log(f"  BTN {i}: error {e}")
    _save()

def _save():
    out = Path(__file__).parent / "selectors_dump"; out.mkdir(exist_ok=True)
    (out / "size_experiment.log").write_text("\n".join(LOG) + "\n")
    print(f"\n(log → {out/'size_experiment.log'})")

if __name__ == "__main__":
    main()
