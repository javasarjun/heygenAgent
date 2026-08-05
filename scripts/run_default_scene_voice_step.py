"""
Run only the production default-scene-voice step on an open HeyGen editor tab.

No upload, no generate, no submit.
"""
from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import heygen_automation as agent


def main() -> int:
    config.AVATAR_SCENES = "first"
    config.SET_VOICE = True
    config.SET_DEFAULT_SCENE_VOICE = True
    config.DEFAULT_SCENE_VOICE = "VA_VOICE.mp4"
    config.DEFAULT_SCENE_VOICE_SPEED = 1

    def status(_pptx: str, message: str) -> None:
        print(message, flush=True)

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(config.CDP_URL, timeout=15000)
        page = None
        for ctx in browser.contexts:
            for candidate in ctx.pages:
                if "app.heygen.com/create-v4/" in (candidate.url or ""):
                    page = candidate
                    break
            if page:
                break
        if page is None:
            print("No create-v4 editor tab open.", flush=True)
            return 1
        page.bring_to_front()
        agent._step_default_scene_voice(page, "open-editor.pptx", status, [])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
