"""
Fast test for the GENERATE/SUBMIT step against the open editor tab.

Respects config.SUBMIT_DRY_RUN (default True) — it does Generate -> resolution
-> folder -> Confirm but STOPS before the final Submit, so no job is created.
Flip HEYGEN_SUBMIT_DRY_RUN=0 to actually submit.

Usage:
    python probe_generate_test.py
Writes selectors_dump/generate_test.log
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
def on_status(_p, m): log("   ", m)


def main():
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
        log(f"Editor: {page.url}")
        log(f"resolution={config.RESOLUTION}  dest={'/'.join(config.DEST_FOLDERS)}  DRY_RUN={config.SUBMIT_DRY_RUN}\n")
        try:
            agent._step_generate(page, "gen_test", on_status, [])
            log("\n✅ _step_generate completed")
        except Exception as e:
            log(f"\n❌ _step_generate raised: {e}")
        out = Path(__file__).parent / "selectors_dump"; out.mkdir(exist_ok=True)
        (out / "generate_test.log").write_text("\n".join(LOG) + "\n")
        print(f"\n(log → {out/'generate_test.log'})")


if __name__ == "__main__":
    main()
