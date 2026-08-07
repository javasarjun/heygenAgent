"""Publish existing HeyGen drafts from one Projects folder.

This is the Streamlit-friendly counterpart of the standalone
``open_heygen_convert_to_published.py`` workflow.  It reuses the agent's
already-running, logged-in Chrome session, opens one background tab, traverses
the complete virtualized Draft grid into a fixed snapshot, and submits each
draft sequentially. It deliberately does not poll forever or retry after a
Submit click, because either behavior can leave a Streamlit run blocked or
accidentally submit the same draft twice.
"""
from __future__ import annotations

import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

import config
import heygen_automation as automation
from logging_setup import get_logger

_LOGGER = get_logger()
StatusFn = Callable[[str], None]


@dataclass
class DraftPublishResult:
    url: str
    title: str
    ok: bool
    submitted: bool
    message: str
    steps: list[str] = field(default_factory=list)


@dataclass
class PublishBatchResult:
    folder_url: str
    discovered: int
    results: list[DraftPublishResult] = field(default_factory=list)

    @property
    def submitted(self) -> int:
        return sum(1 for result in self.results if result.submitted)

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if not result.ok)


@dataclass
class ProjectRecord:
    url: str
    title: str
    status: str
    aliases: list[str] = field(default_factory=list)


@dataclass
class FolderProjectScan:
    folder_url: str
    projects: list[ProjectRecord] = field(default_factory=list)
    complete: bool = False
    all_filter_selected: bool = False


@dataclass
class SubmissionAuditRow:
    deck_key: str
    result: str
    heygen_title: str = ""
    heygen_status: str = ""
    heygen_url: str = ""
    note: str = ""


@dataclass
class SubmissionAuditResult:
    submitted_total: int
    scanned_projects: int
    scan_complete: bool
    folder_match_confirmed: bool = False
    rows: list[SubmissionAuditRow] = field(default_factory=list)

    def count(self, result: str) -> int:
        return sum(1 for row in self.rows if row.result == result)


def normalize_folder_url(value: str) -> str:
    """Return a safe HeyGen Projects folder URL.

    The UI accepts either the full URL copied from HeyGen or just the folder
    id.  Restricting full URLs to HeyGen prevents an accidentally pasted URL
    from making the logged-in automation browse an unrelated site.
    """
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Enter a HeyGen Projects folder URL or folder id.")

    if "://" not in raw and "/" not in raw and "?" not in raw:
        return "https://app.heygen.com/projects?" + urlencode({"folder": raw})

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("The HeyGen folder URL must start with http:// or https://.")
    if (parsed.hostname or "").lower() not in {"heygen.com", "app.heygen.com"}:
        raise ValueError("The folder URL must be on app.heygen.com.")
    if parsed.path.rstrip("/") != "/projects":
        raise ValueError("Expected a HeyGen Projects URL ending in /projects?folder=…")
    folder_ids = parse_qs(parsed.query).get("folder", [])
    if not folder_ids or not folder_ids[0].strip():
        raise ValueError("The HeyGen Projects URL is missing its folder id.")

    return urlunparse(("https", "app.heygen.com", "/projects", "", urlencode({"folder": folder_ids[0]}), ""))


def normalize_project_name(value: str) -> str:
    """Normalize a PPTX filename and HeyGen title for conservative matching."""
    text = Path(str(value or "").strip()).name
    text = re.sub(r"\.(pptx?|mp4|mov)$", "", text, flags=re.I)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold().replace("&", " and ")
    tokens = re.findall(r"[a-z0-9]+", text)
    # HeyGen converts the uploaded ``.pptx`` suffix into a literal ``_pptx``
    # title suffix, while local Path.stem removes the extension entirely.
    if tokens and tokens[-1] in {"ppt", "pptx"}:
        tokens.pop()
    return " ".join(tokens)


def _emit(on_status: Optional[StatusFn], message: str, steps: Optional[list[str]] = None) -> None:
    if steps is not None:
        steps.append(message)
    try:
        _LOGGER.info("[publish-drafts] %s", message)
    except Exception:
        pass
    if on_status:
        try:
            on_status(message)
        except Exception:
            pass


def _assert_logged_in(page: Page) -> None:
    """Fail clearly when the debug Chrome profile is showing HeyGen sign-in."""
    try:
        body = page.locator("body").inner_text(timeout=5000)
    except Exception:
        return
    sign_in_markers = (
        "continue with google",
        "sign in with google",
        "sign in with apple",
        "use email",
    )
    lowered = body.casefold()
    if sum(marker in lowered for marker in sign_in_markers) >= 2:
        raise RuntimeError(
            "The Chrome session is not logged into HeyGen. Log into app.heygen.com "
            "in the same debug Chrome profile, then run the check again."
        )


def get_drafts(page: Page) -> list[dict[str, str]]:
    """Return deduplicated Draft cards currently rendered in the folder."""
    found = page.evaluate(
        r"""() => {
          const out = [];
          const seen = new Set();
          const cards = [...document.querySelectorAll(
            '[data-pacific-component="ProjectCard"]'
          )];
          for (const card of cards) {
            const exactDraft = [...card.querySelectorAll('*')].some(el => {
              const own = [...el.childNodes]
                .filter(n => n.nodeType === Node.TEXT_NODE)
                .map(n => (n.textContent || '').trim()).join('');
              return own.toLowerCase() === 'draft';
            });
            if (!exactDraft) continue;
            const a = card.querySelector('a[href*="/create-v4/"]') || card.querySelector('a[href]');
            if (!a || !a.href || seen.has(a.href)) continue;
            seen.add(a.href);
            const titleEl = card.querySelector('[title], h1, h2, h3');
            const title = (titleEl?.getAttribute('title') || titleEl?.textContent || '')
              .trim().replace(/\s+/g, ' ');
            out.push({url: a.href, title: title || `Draft ${out.length + 1}`});
          }
          return out;
        }"""
    )
    return [
        {"url": str(item["url"]), "title": str(item.get("title") or f"Draft {index + 1}")}
        for index, item in enumerate(found or [])
        if isinstance(item, dict) and item.get("url")
    ]


def get_projects(page: Page) -> list[ProjectRecord]:
    """Read every currently-rendered ProjectCard, regardless of status."""
    found = page.evaluate(
        r"""() => {
          const knownStatuses = new Set([
            'draft', 'proofread', 'processing', 'generating', 'published',
            'completed', 'complete', 'failed', 'error'
          ]);
          return [...document.querySelectorAll(
            '[data-pacific-component="ProjectCard"]'
          )].map((card, index) => {
            const link = card.querySelector('a[aria-label][href*="/create-v4/"]') ||
              card.querySelector('a[href]');
            const canonicalTitle = (link?.getAttribute('aria-label') || '')
              .trim().replace(/\s+/g, ' ');
            const ownTexts = [...card.querySelectorAll('*')].map(el =>
              [...el.childNodes]
                .filter(n => n.nodeType === Node.TEXT_NODE)
                .map(n => (n.textContent || '').trim()).join('')
            ).filter(Boolean);
            const status = ownTexts.find(text => knownStatuses.has(text.toLowerCase())) || '';
            const aliases = new Set();
            if (canonicalTitle) aliases.add(canonicalTitle);
            for (const el of card.querySelectorAll('[title], [aria-label], h1, h2, h3, h4')) {
              for (const value of [
                el.getAttribute('title'), el.getAttribute('aria-label'), el.textContent
              ]) {
                const clean = (value || '').trim().replace(/\s+/g, ' ');
                if (clean.length >= 3 && clean.length <= 500 &&
                    !knownStatuses.has(clean.toLowerCase())) aliases.add(clean);
              }
            }
            for (const line of (card.innerText || '').split('\n')) {
              const clean = line.trim().replace(/\s+/g, ' ');
              if (clean.length >= 3 && clean.length <= 500 &&
                  !knownStatuses.has(clean.toLowerCase())) aliases.add(clean);
            }
            const candidates = [...aliases];
            const title = canonicalTitle || candidates.sort((a, b) => b.length - a.length)[0] ||
              `HeyGen project ${index + 1}`;
            return {
              url: link?.href || '',
              title,
              status,
              aliases: [...aliases],
            };
          });
        }"""
    )
    projects: list[ProjectRecord] = []
    for index, item in enumerate(found or []):
        if not isinstance(item, dict):
            continue
        aliases = [str(value) for value in item.get("aliases", []) if str(value).strip()]
        title = str(item.get("title") or (aliases[0] if aliases else f"HeyGen project {index + 1}"))
        projects.append(
            ProjectRecord(
                url=str(item.get("url") or ""),
                title=title,
                status=str(item.get("status") or "").strip(),
                aliases=aliases or [title],
            )
        )
    return projects


def _filter_drafts_and_proofreads(page: Page) -> bool:
    """Best-effort activation of HeyGen's Drafts & Proofreads filter.

    Draft detection is still exact at the card level; this filter mainly makes
    sure folders with many published videos load their draft cards into the
    rendered list. Returning ``False`` is non-fatal because HeyGen sometimes
    shows all cards without exposing the filter control.
    """
    try:
        filter_button = page.get_by_role("button", name="Filter projects")
        try:
            filter_button.first.wait_for(state="visible", timeout=10_000)
        except Exception:
            pass
        if filter_button.count():
            filter_button.first.evaluate("element => element.click()")
            page.wait_for_timeout(400)
            dialog = page.locator('[role="dialog"]:visible')
            if dialog.count():
                labels = dialog.first.locator("label")
                for index in range(labels.count()):
                    label = labels.nth(index)
                    text = " ".join(label.inner_text().split())
                    checkbox = label.locator('input[type="checkbox"]')
                    if not checkbox.count():
                        continue
                    should_be_checked = bool(
                        re.fullmatch(r"Drafts\s*&\s*Proofreads", text, re.I)
                    )
                    if checkbox.first.is_checked() != should_be_checked:
                        checkbox.first.evaluate("element => element.click()")
                        page.wait_for_timeout(250)
                selected = False
                clean = True
                for index in range(labels.count()):
                    label = labels.nth(index)
                    text = " ".join(label.inner_text().split())
                    checkbox = label.locator('input[type="checkbox"]')
                    if not checkbox.count():
                        continue
                    checked = checkbox.first.is_checked()
                    if re.fullmatch(r"Drafts\s*&\s*Proofreads", text, re.I):
                        selected = checked
                    elif checked:
                        clean = False
                page.keyboard.press("Escape")
                page.wait_for_timeout(800)
                if selected and clean:
                    return True

        active = page.evaluate(
            r"""() => [...document.querySelectorAll('button, [role="combobox"]')]
              .some(el => el.offsetWidth > 0 &&
                /Drafts\s*&\s*Proofreads/i.test(el.textContent || ''))"""
        )
        if active:
            return True
        opened = page.evaluate(
            r"""() => {
              const controls = [...document.querySelectorAll('button, [role="combobox"]')]
                .filter(el => el.offsetWidth > 0 && (
                  /^(all|status|type|filter|drafts?)$/i.test((el.textContent || '').trim()) ||
                  el.getAttribute('aria-haspopup') === 'listbox'
                ));
              if (!controls.length) return false;
              controls[0].click();
              return true;
            }"""
        )
        if not opened:
            return False
        page.wait_for_timeout(500)
        selected = page.evaluate(
            r"""() => {
              const candidates = [...document.querySelectorAll(
                '[role="option"], [role="menuitem"], [data-item-label="true"]'
              )].filter(el => el.offsetWidth > 0 &&
                /^Drafts\s*&\s*Proofreads$/i.test((el.textContent || '').trim()));
              if (!candidates.length) return false;
              candidates[0].click();
              return true;
            }"""
        )
        if selected:
            page.wait_for_timeout(800)
            return True
        page.keyboard.press("Escape")
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return False


def _filter_all_projects(page: Page) -> bool:
    """Select the top-level All filter before a completeness-sensitive scan."""
    try:
        # Current Projects UI uses a filter popover. No checked checkboxes means
        # "all projects"; the trigger's numeric badge is the active-filter count.
        filter_button = page.get_by_role("button", name="Filter projects")
        try:
            filter_button.first.wait_for(state="visible", timeout=10_000)
        except Exception:
            pass
        if filter_button.count():
            # Background CDP tabs can fail Playwright's foreground/actionability
            # checks even while the control is fully rendered. A DOM click still
            # dispatches the React handler and avoids bringing the tab forward.
            filter_button.first.evaluate("element => element.click()")
            page.wait_for_timeout(400)
            dialog = page.locator('[role="dialog"]:visible')
            if dialog.count():
                checked = dialog.first.locator('input[type="checkbox"]:checked')
                while checked.count():
                    checked.first.evaluate("element => element.click()")
                    page.wait_for_timeout(250)
                    checked = dialog.first.locator('input[type="checkbox"]:checked')
                page.keyboard.press("Escape")
                page.wait_for_timeout(800)
                # Reopen once to prove the UI accepted the clear operation.
                filter_button.first.evaluate("element => element.click()")
                page.wait_for_timeout(300)
                verify_dialog = page.locator('[role="dialog"]:visible')
                clear = bool(
                    verify_dialog.count()
                    and verify_dialog.first.locator('input[type="checkbox"]:checked').count() == 0
                )
                page.keyboard.press("Escape")
                if clear:
                    return True

        active = page.evaluate(
            r"""() => [...document.querySelectorAll('button, [role="combobox"]')]
              .some(el => el.offsetWidth > 0 &&
                (el.getAttribute('role') === 'combobox' ||
                 /^(listbox|menu)$/.test(el.getAttribute('aria-haspopup') || '')) &&
                /^All(?:\s+(?:projects|videos))?$/i.test((el.textContent || '').trim()))"""
        )
        if active:
            return True
        opened = page.evaluate(
            r"""() => {
              const controls = [...document.querySelectorAll('button, [role="combobox"]')]
                .filter(el => el.offsetWidth > 0 && (
                  /Drafts\s*&\s*Proofreads|^(?:all|status|type|filter|drafts?)$/i
                    .test((el.textContent || '').trim()) ||
                  el.getAttribute('aria-haspopup') === 'listbox'
                )).sort((a, b) => {
                  const score = el => /Drafts\s*&\s*Proofreads|^all/i
                    .test((el.textContent || '').trim()) ? 0 : 1;
                  return score(a) - score(b);
                });
              if (!controls.length) return false;
              controls[0].click();
              return true;
            }"""
        )
        if not opened:
            return False
        page.wait_for_timeout(500)
        selected = page.evaluate(
            r"""() => {
              const candidates = [...document.querySelectorAll(
                '[role="option"], [role="menuitem"], [data-item-label="true"]'
              )].filter(el => el.offsetWidth > 0 &&
                /^All(?:\s+(?:projects|videos))?$/i.test((el.textContent || '').trim()));
              if (!candidates.length) return false;
              candidates[0].click();
              return true;
            }"""
        )
        if selected:
            page.wait_for_timeout(800)
            return True
        page.keyboard.press("Escape")
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return False


def _scroll_project_list(page: Page) -> dict:
    """Advance the Projects grid by one overlapping viewport.

    HeyGen virtualizes this grid. Jumping directly to ``scrollHeight`` can
    replace several intermediate rows before they are observed, producing a
    plausible but incomplete scan. Incremental scrolling keeps every row in
    the DOM long enough for ``get_projects`` to collect it.
    """
    return page.evaluate(
        r"""() => {
          const endReached = () => [...document.querySelectorAll('*')].some(el => {
            if ((el.textContent || '').trim() !== "You've reached the end") return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          });
          let loadedMore = false;
          const more = [...document.querySelectorAll('button')].find(el =>
            el.offsetWidth > 0 && el.offsetHeight > 0 &&
            /^(load|show) more$/i.test((el.textContent || '').trim()) && !el.disabled
          );
          if (more) {
            more.click();
            loadedMore = true;
          }
          const card = document.querySelector('[data-pacific-component="ProjectCard"]');
          let target = card?.parentElement || null;
          while (target && target !== document.body &&
                 target.scrollHeight <= target.clientHeight + 80) {
            target = target.parentElement;
          }
          if (!target || target === document.body) {
            target = [document.scrollingElement, ...document.querySelectorAll('*')]
              .filter(el => el && el.scrollHeight > el.clientHeight + 80)
              .sort((a, b) =>
                (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight)
              )[0] || document.scrollingElement;
          }
          if (!target) return {
            loadedMore, atBottom: true, height: 0, position: 0,
            endReached: endReached()
          };
          const step = Math.max(320, Math.floor(target.clientHeight * 0.75));
          const maximum = Math.max(0, target.scrollHeight - target.clientHeight);
          target.scrollTop = Math.min(maximum, target.scrollTop + step);
          const position = target.scrollTop;
          const atBottom = position >= maximum - 8;
          return {
            loadedMore, atBottom, height: target.scrollHeight, position,
            endReached: endReached()
          };
        }"""
    ) or {"loadedMore": False, "atBottom": False, "height": 0}


def _collect_all_projects(page: Page, timeout_ms: int) -> tuple[list[ProjectRecord], bool]:
    """Collect a virtualized/infinite Projects list until its bottom is stable."""
    page.evaluate(
        r"""() => {
          const card = document.querySelector('[data-pacific-component="ProjectCard"]');
          let target = card?.parentElement || null;
          while (target && target !== document.body &&
                 target.scrollHeight <= target.clientHeight + 80) {
            target = target.parentElement;
          }
          if (target && target !== document.body) target.scrollTop = 0;
        }"""
    )
    page.wait_for_timeout(500)
    deadline = time.monotonic() + timeout_ms / 1000.0
    seen: dict[str, ProjectRecord] = {}
    stable_bottom_passes = 0
    previous_height = -1

    while time.monotonic() < deadline:
        before_count = len(seen)
        for index, project in enumerate(get_projects(page)):
            key = project.url or f"{normalize_project_name(project.title)}|{index}"
            if key not in seen:
                seen[key] = project
            else:
                existing = seen[key]
                existing.aliases = list(dict.fromkeys(existing.aliases + project.aliases))
                if project.status:
                    existing.status = project.status

        scroll = _scroll_project_list(page)
        page.wait_for_timeout(800)
        grew = len(seen) > before_count or int(scroll.get("height", 0)) > previous_height
        previous_height = max(previous_height, int(scroll.get("height", 0)))
        if scroll.get("atBottom") and not scroll.get("loadedMore") and not grew:
            stable_bottom_passes += 1
        else:
            stable_bottom_passes = 0
        if stable_bottom_passes >= 4 and scroll.get("endReached"):
            return list(seen.values()), True

    for index, project in enumerate(get_projects(page)):
        key = project.url or f"{normalize_project_name(project.title)}|final|{index}"
        seen.setdefault(key, project)
    return list(seen.values()), False


def audit_submitted_decks(
    submitted_keys: list[str],
    scan: FolderProjectScan,
    *,
    trusted_folder: bool = False,
) -> SubmissionAuditResult:
    """Compare local submitted markers with exact normalized HeyGen titles.

    A missing result is emitted only after a complete scan with the All filter
    confirmed. An incomplete scan can never authorize resetting local state.
    """
    aliases: dict[str, list[ProjectRecord]] = defaultdict(list)
    for project in scan.projects:
        values = list(dict.fromkeys([project.title, *project.aliases]))
        for value in values:
            normalized = normalize_project_name(value)
            if normalized and project not in aliases[normalized]:
                aliases[normalized].append(project)

    local_names = [normalize_project_name(Path(key).name) for key in submitted_keys]
    local_counts = Counter(local_names)
    complete_scan = scan.complete and scan.all_filter_selected
    folder_match_confirmed = trusted_folder or any(aliases.get(name) for name in local_names)
    safe_to_classify_missing = complete_scan and folder_match_confirmed
    rows: list[SubmissionAuditRow] = []
    for deck_key, normalized in zip(submitted_keys, local_names):
        matches = aliases.get(normalized, [])
        if not matches:
            result = "missing" if safe_to_classify_missing else "unverified"
            rows.append(
                SubmissionAuditRow(
                    deck_key=deck_key,
                    result=result,
                    note=(
                        "No matching HeyGen project was found."
                        if result == "missing"
                        else (
                            "Not found, but no submitted deck matched this folder; verify the folder URL."
                            if complete_scan and not folder_match_confirmed
                            else "Not found, but the folder scan was incomplete; local status was not changed."
                        )
                    ),
                )
            )
            continue

        if local_counts[normalized] > len(matches):
            rows.append(
                SubmissionAuditRow(
                    deck_key=deck_key,
                    result="ambiguous",
                    heygen_title=matches[0].title,
                    heygen_status=matches[0].status,
                    heygen_url=matches[0].url,
                    note=(
                        f"{local_counts[normalized]} local submitted decks share this title, "
                        f"but only {len(matches)} matching HeyGen project(s) were found."
                    ),
                )
            )
            continue

        non_drafts = [
            project
            for project in matches
            if project.status.casefold() not in {"draft", "proofread"}
        ]
        project = non_drafts[0] if non_drafts else matches[0]
        status = project.status.casefold()
        if status in {"draft", "proofread"}:
            result = "draft"
            note = "The project exists in HeyGen but still needs to be published."
        elif status in {"failed", "error"}:
            result = "failed"
            note = "The project exists in HeyGen but shows a failure state."
        else:
            result = "verified"
            note = "Matching project found in HeyGen."
        rows.append(
            SubmissionAuditRow(
                deck_key=deck_key,
                result=result,
                heygen_title=project.title,
                heygen_status=project.status or "present",
                heygen_url=project.url,
                note=note,
            )
        )

    return SubmissionAuditResult(
        submitted_total=len(submitted_keys),
        scanned_projects=len(scan.projects),
        scan_complete=complete_scan,
        folder_match_confirmed=folder_match_confirmed,
        rows=rows,
    )


def _wait_for_projects(page: Page, timeout_ms: int) -> list[dict[str, str]]:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PWTimeout:
        pass
    page.locator("body").wait_for(state="visible", timeout=timeout_ms)
    _assert_logged_in(page)
    page.wait_for_timeout(800)
    _filter_drafts_and_proofreads(page)

    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        _assert_logged_in(page)
        drafts = get_drafts(page)
        if drafts:
            return drafts
        cards = page.locator('[data-pacific-component="ProjectCard"]')
        if cards.count() > 0:
            return []
        empty = page.get_by_text(re.compile(r"no projects|folder is empty|nothing here", re.I))
        try:
            if empty.count() and empty.first.is_visible():
                return []
        except Exception:
            pass
        page.wait_for_timeout(500)
    return get_drafts(page)


def _wait_for_editor(page: Page, timeout_ms: int) -> None:
    generate = page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I))
    automation._first_visible(page, [generate], timeout_ms)
    page.wait_for_function(
        r"""() => {
          const button = [...document.querySelectorAll('button')].find(
            el => /^\s*Generate\s*$/i.test(el.textContent || '') && el.offsetWidth > 0
          );
          return Boolean(button && !button.disabled);
        }""",
        timeout=timeout_ms,
    )


def _visible_error(page: Page) -> Optional[str]:
    return page.evaluate(
        r"""() => {
          const selectors = [
            '[role="alert"]', '[role="alertdialog"]',
            '[class*="toast"]', '[class*="Toast"]',
            '[class*="notification"]', '[class*="Notification"]'
          ];
          for (const selector of selectors) {
            for (const el of document.querySelectorAll(selector)) {
              const box = el.getBoundingClientRect();
              const text = (el.textContent || '').trim().replace(/\s+/g, ' ');
              if (box.width > 0 && box.height > 0 && /error|fail|unable|couldn't/i.test(text)) {
                return text.slice(0, 240);
              }
            }
          }
          return null;
        }"""
    )


def _process_draft(
    page: Page,
    draft: dict[str, str],
    index: int,
    total: int,
    *,
    resolution: str,
    dry_run: bool,
    on_status: Optional[StatusFn],
) -> DraftPublishResult:
    title = draft["title"]
    url = draft["url"]
    steps: list[str] = []
    submit_clicked = False
    _emit(on_status, f"Draft {index}/{total}: {title}", steps)
    try:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=config.STEP_TIMEOUT_MS)
        except PWTimeout:
            if "/create-v4/" not in (page.url or ""):
                raise
        _wait_for_editor(page, config.STEP_TIMEOUT_MS)
        _emit(on_status, "  editor ready", steps)

        generate = page.get_by_role("button", name=re.compile(r"^\s*Generate\s*$", re.I))
        automation._click_with_dom_fallback(
            automation._first_visible(page, [generate], config.STEP_TIMEOUT_MS)
        )
        automation._first_visible(
            page,
            [page.get_by_text(re.compile(r"^\s*Resolution\s*$", re.I))],
            config.STEP_TIMEOUT_MS,
        )
        automation._set_resolution(page, resolution, config.STEP_TIMEOUT_MS)
        _emit(on_status, f"  resolution -> {resolution}", steps)

        if dry_run:
            _emit(on_status, "  DRY RUN — not clicking Submit", steps)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return DraftPublishResult(
                url=url,
                title=title,
                ok=True,
                submitted=False,
                message="Dry run completed; Submit was not clicked",
                steps=steps,
            )

        submit = page.get_by_role("button", name=re.compile(r"^\s*Submit\s*$", re.I))
        submit = automation._first_visible(page, [submit], config.STEP_TIMEOUT_MS)
        page.wait_for_function(
            r"""() => [...document.querySelectorAll('button')].some(
              el => /^\s*Submit\s*$/i.test(el.textContent || '') &&
                el.offsetWidth > 0 && !el.disabled
            )""",
            timeout=config.STEP_TIMEOUT_MS,
        )
        automation._click_with_dom_fallback(submit)
        submit_clicked = True
        page.wait_for_timeout(2500)
        error = _visible_error(page)
        if error:
            raise RuntimeError(f"HeyGen reported an error after Submit: {error}")
        _emit(on_status, "  ✅ submitted", steps)
        return DraftPublishResult(
            url=url,
            title=title,
            ok=True,
            submitted=True,
            message="Render submitted",
            steps=steps,
        )
    except Exception as exc:
        # Never retry once Submit was clicked: the response can arrive after a
        # timeout, and a retry could charge for or publish the same draft twice.
        message = f"{exc}"
        if submit_clicked:
            message += " (Submit was clicked; verify this draft in HeyGen before retrying.)"
        _emit(on_status, f"  ❌ {message}", steps)
        try:
            automation._dump_failure(page, f"publish_{index}_{title}", steps)
        except Exception:
            pass
        return DraftPublishResult(
            url=url,
            title=title,
            ok=False,
            submitted=submit_clicked,
            message=message,
            steps=steps,
        )


def scan_course_folder_dom(
    folder_url: str,
    *,
    on_status: Optional[StatusFn] = None,
    timeout_ms: int = 300_000,
) -> FolderProjectScan:
    """Inventory one configured course folder from its rendered DOM.

    Collects each virtualized ProjectCard's canonical ``a[aria-label]`` while
    incrementally scrolling. ``complete`` requires cleared status filters, a
    stable bottom, and HeyGen's visible "You've reached the end" marker.
    """
    target = normalize_folder_url(folder_url)
    page: Optional[Page] = None
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(
                config.CDP_URL, timeout=config.STEP_TIMEOUT_MS
            )
        except Exception as exc:
            raise RuntimeError(
                f"Could not connect to Chrome at {config.CDP_URL}. "
                "Start the debug Chrome session and log into HeyGen first."
            ) from exc
        if not browser.contexts:
            raise RuntimeError("Chrome is connected but has no browser context.")

        try:
            page = automation._new_background_page(browser, browser.contexts[0])
            automation._install_dialog_handler(page)
            automation._keep_page_active_in_background(page)
            _emit(on_status, "Opening the configured HeyGen course folder for a DOM audit…")
            try:
                page.goto(target, wait_until="domcontentloaded", timeout=config.STEP_TIMEOUT_MS)
            except PWTimeout:
                if "/projects" not in (page.url or ""):
                    raise
            try:
                page.wait_for_load_state("domcontentloaded", timeout=config.STEP_TIMEOUT_MS)
            except PWTimeout:
                pass
            page.locator("body").wait_for(state="visible", timeout=config.STEP_TIMEOUT_MS)
            _assert_logged_in(page)
            page.wait_for_timeout(1000)
            all_selected = _filter_all_projects(page)
            _emit(
                on_status,
                "Course folder status filters cleared."
                if all_selected
                else "Could not clear course folder status filters; missing results will be suppressed.",
            )
            projects, reached_stable_end = _collect_all_projects(page, max(5_000, timeout_ms))
            if not projects:
                page.wait_for_timeout(1000)
                _assert_logged_in(page)
            complete = all_selected and reached_stable_end
            _emit(
                on_status,
                f"Scanned {len(projects)} HeyGen project card(s)"
                + (
                    "; visible end marker reached."
                    if complete
                    else "; folder DOM traversal did not reach the end marker."
                ),
            )
            return FolderProjectScan(
                folder_url=target,
                projects=projects,
                complete=complete,
                all_filter_selected=all_selected,
            )
        finally:
            if page is not None and config.CLOSE_TABS_AFTER_JOB:
                try:
                    page.close(run_before_unload=False)
                except Exception:
                    pass


def scan_folder_projects(
    folder_url: str,
    *,
    on_status: Optional[StatusFn] = None,
    timeout_ms: int = 300_000,
) -> FolderProjectScan:
    """Backward-compatible alias for the folder-scoped DOM inventory."""
    return scan_course_folder_dom(
        folder_url, on_status=on_status, timeout_ms=timeout_ms
    )


def publish_folder_drafts(
    folder_url: str,
    *,
    resolution: Optional[str] = None,
    dry_run: Optional[bool] = None,
    on_status: Optional[StatusFn] = None,
    max_drafts: Optional[int] = None,
) -> PublishBatchResult:
    """Process one complete snapshot of Draft cards sequentially."""
    target = normalize_folder_url(folder_url)
    target_resolution = resolution or config.RESOLUTION
    target_dry_run = config.SUBMIT_DRY_RUN if dry_run is None else bool(dry_run)
    page: Optional[Page] = None

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(
                config.CDP_URL, timeout=config.STEP_TIMEOUT_MS
            )
        except Exception as exc:
            raise RuntimeError(
                f"Could not connect to Chrome at {config.CDP_URL}. "
                "Start the debug Chrome session and log into HeyGen first."
            ) from exc
        if not browser.contexts:
            raise RuntimeError("Chrome is connected but has no browser context.")

        context = browser.contexts[0]
        try:
            page = automation._new_background_page(browser, context)
            automation._install_dialog_handler(page)
            automation._keep_page_active_in_background(page)
            _emit(on_status, "Opening the HeyGen Projects folder…")
            try:
                page.goto(target, wait_until="domcontentloaded", timeout=config.STEP_TIMEOUT_MS)
            except PWTimeout:
                if "/projects" not in (page.url or ""):
                    raise
            _wait_for_projects(page, min(config.STEP_TIMEOUT_MS, 20_000))
            if not _filter_drafts_and_proofreads(page):
                raise RuntimeError(
                    "Could not confirm HeyGen's Drafts & Proofreads filter; "
                    "no drafts were submitted."
                )
            projects, complete = _collect_all_projects(
                page, max(120_000, config.STEP_TIMEOUT_MS * 5)
            )
            if not complete:
                raise RuntimeError(
                    "Could not traverse the complete HeyGen Drafts list; "
                    "no drafts were submitted."
                )
            drafts = [
                {"url": project.url, "title": project.title}
                for project in projects
                if project.url and project.status.casefold() in {"draft", "proofread"}
            ]
            discovered = len(drafts)
            if max_drafts is not None:
                drafts = drafts[: max(0, int(max_drafts))]
            _emit(on_status, f"Found {discovered} draft(s) in the folder.")

            results = [
                _process_draft(
                    page,
                    draft,
                    index,
                    len(drafts),
                    resolution=target_resolution,
                    dry_run=target_dry_run,
                    on_status=on_status,
                )
                for index, draft in enumerate(drafts, start=1)
            ]
            return PublishBatchResult(folder_url=target, discovered=discovered, results=results)
        finally:
            if page is not None and config.CLOSE_TABS_AFTER_JOB:
                try:
                    page.close(run_before_unload=False)
                except Exception:
                    pass
