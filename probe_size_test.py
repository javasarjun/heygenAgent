"""
Fast test harness for the AVATAR SIZE step — run this against an already-open
create-v4 editor tab instead of re-running the whole Streamlit pipeline.

It calls the REAL functions from heygen_automation (so it tests the actual code
path), then, if the step fails, runs per-layer diagnostics: open the layer list,
click each layer, and print the W value it reads — so we can see exactly what
each layer selects.

Usage:
    python probe_size_test.py
"""
from __future__ import annotations

import importlib
from pathlib import Path
from playwright.sync_api import sync_playwright

import config
from inspect_selectors import _urls_to_try
import heygen_automation as agent

importlib.reload(agent)  # pick up latest edits without stale cache


LOG_LINES = []


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG_LINES.append(line)


def on_status(_pptx, msg):
    log("   ", msg)


def diagnostics(page):
    log("\n--- DIAGNOSTICS: replicate the manual flow step-by-step ---")
    base = (page.url or "").split("?")[0]
    if "panel=scene" not in (page.url or ""):
        page.goto(base + "?panel=scene", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
    t = config.STEP_TIMEOUT_MS

    layers = agent._open_layer_panel(page, t)
    n = layers.count()
    log(f"  layer entries found: {n}   url={page.url}")
    if n == 0:
        btn = page.locator('[data-test-id="layer-menu-button"]')
        log(f"  layer-menu-button present: {btn.count()}")
        return

    # Step through each layer: click, report whether a dialog opened + W.
    for phase in ("PRIME PASS", "SELECT PASS"):
        log(f"  == {phase} ==")
        for i in range(n):
            ll = agent._open_layer_panel(page, t)
            if ll.count() <= i:
                log(f"    layer {i}: list not showing ({ll.count()} entries)")
                break
            try:
                ll.nth(i).click(); page.wait_for_timeout(1300)
            except Exception as e:
                log(f"    layer {i}: click failed {e}"); continue
            ps = agent._ps_section(page).count()
            w = agent._read_w(page)
            log(f"    layer {i}: dialog(Position&Size)={ps}  W={w}  url={page.url}")
            closed = agent._close_image_dialog(page)
            log(f"    layer {i}: closed dialog -> {closed}")
            page.wait_for_timeout(500)


def main():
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
        log(f"Editor: {page.url}")
        log(f"Target size: {config.TILE_SIZE_PX}  (AVATAR_LOOK_MATCH={config.AVATAR_LOOK_MATCH})\n")

        # Run the REAL size step across all scenes.
        steps = []
        try:
            agent._step_size(page, "size_test", on_status, steps)
            log("\n✅ _step_size completed")
            log("   final fields:", {k: agent._read_field(page, k) for k in ("X", "Y", "W", "H")})
        except Exception as e:
            log(f"\n❌ _step_size raised: {e}")
            diagnostics(page)

        # Write the full log to a file so it can be reviewed directly.
        out = Path(__file__).parent / "selectors_dump"
        out.mkdir(exist_ok=True)
        (out / "size_test.log").write_text("\n".join(LOG_LINES) + "\n")
        print(f"\n(log written to {out/'size_test.log'})")


if __name__ == "__main__":
    main()
