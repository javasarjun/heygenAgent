"""
Selector inspector for the HeyGen ppt-to-video form.

Connects to your ALREADY-RUNNING debug Chrome (port 9222), finds the HeyGen
tab, and — on demand — dumps every interactive element on the page (buttons,
inputs, radios, options, labels, avatar tiles, and anything whose text matches
the keywords we care about) with all the metadata needed to write a reliable
Playwright selector.

HOW TO USE
----------
1. In your debug Chrome, open https://app.heygen.com/avatar/ppt-to-video
2. Run:   python inspect_selectors.py
3. It captures a snapshot of the current page. Then it waits.
4. Perform the NEXT action manually in the browser (e.g. click
   "Upload a presentation" and pick a deck), come back to the terminal, and
   press Enter to capture the new state.
5. Repeat for each stage: after upload / after "Add avatar" (picker open) /
   after selecting the avatar / on the script-options view / before "Create
   video".
6. Type 'q' + Enter to quit.

Everything is written to  selectors_dump/<timestamp>/  as:
   - stepNN_<label>.txt   (human-readable, this is what to send me)
   - stepNN_<label>.json  (raw, full attribute data)

No clicking is done by this script — you drive the real browser, it only
observes. That way the avatar picker, file name, radios, etc. are all in the
exact state you put them in.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

import config

# Elements we always want to see, plus keyword-matched text nodes.
COLLECT_JS = r"""
() => {
  const KEYWORDS = [
    "upload", "presentation", "avatar", "arjun", "speaker notes", "script",
    "create video", "add", "notes", "generate",
    "voice", "engine", "auto", "fish", "model", "s2-pro", "s2 pro",
    "apply", "scene", "all scenes", "settings",
    "radius", "corner", "px", "border", "customize", "background", "shape", "size",
    "width", "height", "aspect", "lock", "transform", "position", "dimension", "fit",
    "generate", "resolution", "1080", "720", "4k", "2k", "folder", "project",
    "confirm", "submit", "title", "quality"
  ];
  const BASE_SEL = [
    "button", "a[href]", "input", "textarea", "select",
    "[role=button]", "[role=radio]", "[role=option]", "[role=tab]",
    "[role=menuitem]", "[role=slider]", "[role=spinbutton]",
    "input[type=range]", "input[type=number]",
    "label", "[contenteditable]",
    "[data-avatar-id]", "[data-id]", "[class*=avatar i]", "[class*=upload i]"
  ].join(",");

  const seen = new Set();
  const out = [];

  const pushEl = (el, reason) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    const r = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    const visible = r.width > 0 && r.height > 0 &&
                    style.visibility !== "hidden" && style.display !== "none";
    const dataAttrs = {};
    for (const a of el.attributes) {
      if (a.name.startsWith("data-") || a.name.startsWith("aria-"))
        dataAttrs[a.name] = a.value;
    }
    const text = (el.innerText || el.value || el.getAttribute("aria-label") ||
                  el.getAttribute("placeholder") || "").trim().slice(0, 120);
    out.push({
      reason,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute("type"),
      role: el.getAttribute("role"),
      id: el.id || null,
      name: el.getAttribute("name"),
      classes: (el.getAttribute("class") || "").split(/\s+/).filter(Boolean).slice(0, 6),
      placeholder: el.getAttribute("placeholder"),
      ariaLabel: el.getAttribute("aria-label"),
      href: el.getAttribute("href"),
      dataAttrs,
      text,
      visible,
      box: { x: Math.round(r.x), y: Math.round(r.y),
             w: Math.round(r.width), h: Math.round(r.height) },
    });
  };

  document.querySelectorAll(BASE_SEL).forEach(el => pushEl(el, "base"));

  // Keyword text matches (walk elements with short-ish text).
  document.querySelectorAll("body *").forEach(el => {
    if (el.children.length > 3) return;               // skip big containers
    const t = (el.innerText || "").trim().toLowerCase();
    if (!t || t.length > 80) return;
    if (KEYWORDS.some(k => t.includes(k))) pushEl(el, "keyword");
  });

  return { url: location.href, title: document.title, count: out.length, elements: out };
}
"""


def suggest_selector(e: dict) -> str:
    """Best-effort Playwright selector suggestion for an element."""
    da = e.get("dataAttrs", {})
    for k in ("data-avatar-id", "data-id", "data-testid", "data-test", "data-qa"):
        if k in da and da[k]:
            return f'[{k}="{da[k]}"]'
    if e.get("id"):
        return f'#{e["id"]}'
    if e.get("ariaLabel"):
        return f'get_by_label("{e["ariaLabel"]}")'
    if e.get("placeholder"):
        return f'get_by_placeholder("{e["placeholder"]}")'
    role = e.get("role") or (
        "button" if e["tag"] == "button" else
        "radio" if (e["tag"] == "input" and e.get("type") == "radio") else None
    )
    if role and e.get("text"):
        return f'get_by_role("{role}", name="{e["text"]}")'
    if e.get("text"):
        return f'get_by_text("{e["text"]}")'
    if e.get("classes"):
        return "." + ".".join(e["classes"][:2])
    return f'<{e["tag"]}>'


def render_txt(snap: dict) -> str:
    lines = [
        f"URL:   {snap['url']}",
        f"TITLE: {snap['title']}",
        f"ELEMENTS: {snap['count']}",
        "=" * 100,
    ]
    # Visible first, then the rest.
    els = sorted(snap["elements"], key=lambda e: (not e["visible"], e["box"]["y"]))
    for e in els:
        vis = "VIS " if e["visible"] else "hid "
        head = f"{vis}<{e['tag']}"
        if e.get("type"):
            head += f" type={e['type']}"
        if e.get("role"):
            head += f" role={e['role']}"
        head += ">"
        text = e["text"].replace("\n", " ⏎ ")
        lines.append(f"{head:38}  text={text!r}")
        meta = []
        if e.get("id"):
            meta.append(f"id={e['id']}")
        if e.get("classes"):
            meta.append("class=" + " ".join(e["classes"]))
        if e.get("dataAttrs"):
            meta.append("data=" + json.dumps(e["dataAttrs"], separators=(",", ":")))
        if meta:
            lines.append("        " + "  ".join(meta))
        lines.append(f"        ➜ suggested: {suggest_selector(e)}")
        lines.append("-" * 100)
    return "\n".join(lines)


def find_page(browser):
    """Attach to a HeyGen tab and make sure it's on the ppt-to-video form."""
    target = config.HEYGEN_URL  # https://app.heygen.com/avatar/ppt-to-video

    page = None
    for ctx in browser.contexts:
        for p in ctx.pages:
            try:
                if "heygen.com" in (p.url or ""):
                    page = p
                    break
            except Exception:
                continue
        if page:
            break

    if page is None:
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()

    page.bring_to_front()
    # Force the ppt-to-video form if we're not already on it.
    if "ppt-to-video" not in (page.url or ""):
        print(f"Navigating tab to {target} …")
        page.goto(target, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
    return page


def _urls_to_try():
    """CDP endpoints to attempt, in order. IPv4 first."""
    urls = [config.CDP_URL]
    for alt in (
        f"http://127.0.0.1:{config.CDP_PORT}",
        f"http://localhost:{config.CDP_PORT}",
    ):
        if alt not in urls:
            urls.append(alt)
    return urls


def capture(page, out_root, step, label, debug):
    """Run the DOM dump and write both files. Returns True on success."""
    label = (label or "snapshot").replace(" ", "-")
    try:
        snap = page.evaluate(COLLECT_JS)
    except Exception as e:
        msg = f"  evaluate failed: {e}"
        print(msg)
        debug.append(msg)
        return False
    stem = out_root / f"step{step:02d}_{label}"
    stem.with_suffix(".json").write_text(json.dumps(snap, indent=2))
    stem.with_suffix(".txt").write_text(render_txt(snap))
    line = f"  captured {snap['count']} elements → {stem.name}.txt"
    print(line)
    debug.append(line + f"  (url={snap['url']})")
    return True


def main():
    out_root = Path(__file__).parent / "selectors_dump" / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root.mkdir(parents=True, exist_ok=True)
    debug: list[str] = [f"start {dt.datetime.now().isoformat()}"]
    debug_path = out_root / "debug.log"
    print(f"Dumps → {out_root}\n")

    def flush_debug():
        debug_path.write_text("\n".join(debug) + "\n")

    with sync_playwright() as pw:
        browser = None
        for url in _urls_to_try():
            try:
                print(f"Connecting to {url} …")
                browser = pw.chromium.connect_over_cdp(url, timeout=15000)
                debug.append(f"connected: {url}")
                print(f"  connected via {url}")
                break
            except Exception as e:
                debug.append(f"connect FAILED {url}: {e}")
                print(f"  failed: {e}")
        if browser is None:
            debug.append("ALL CONNECTION ATTEMPTS FAILED")
            flush_debug()
            print(
                "\n❌ Could not connect to Chrome on any endpoint.\n"
                f"   Make sure Chrome is running with --remote-debugging-port={config.CDP_PORT}\n"
                "   and that no normal Chrome is already holding that profile.\n"
                f"   Verify in a browser: http://127.0.0.1:{config.CDP_PORT}/json/version\n"
                f"   Debug log: {debug_path}"
            )
            return

        # Report what tabs are visible.
        tabs = []
        for ctx in browser.contexts:
            for p in ctx.pages:
                tabs.append(p.url)
        debug.append(f"tabs seen ({len(tabs)}): " + " | ".join(tabs))
        print(f"  {len(tabs)} tab(s) open: " + (", ".join(tabs) or "(none)"))

        page = find_page(browser)
        debug.append(f"attached page url: {page.url}")
        print(f"Attached to: {page.url}\n")

        step = 0
        # Auto-capture the initial state so you ALWAYS get at least one dump.
        step += 1
        capture(page, out_root, step, "initial", debug)
        flush_debug()
        print("  ^ initial state captured automatically.\n")

        print("Now advance the form manually in Chrome, then capture each stage.\n")
        while True:
            try:
                label = input(
                    "Label this snapshot (e.g. after-upload / avatar-picker / "
                    "script-options), or 'q' to quit: "
                ).strip()
            except EOFError:
                break
            if label.lower() in ("q", "quit", "exit"):
                break
            step += 1
            capture(page, out_root, step, label, debug)
            flush_debug()
            print()

    flush_debug()
    print(f"\nDone. Send me everything in:\n  {out_root}\n(including debug.log)")


if __name__ == "__main__":
    main()
