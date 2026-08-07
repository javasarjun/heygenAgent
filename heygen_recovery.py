"""Course-level validation and recovery for missing HeyGen uploads.

Publishing existing drafts intentionally lives in ``heygen_publish`` and is
not part of this workflow. Recovery starts only after every local PPTX is
marked submitted, proves which files are absent from a complete folder scan,
and re-runs the normal PPT-to-video pipeline only for those missing files.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import config
import heygen_automation as automation
import heygen_publish as publisher
import progress


StatusFn = Callable[[str], None]


@dataclass
class UploadRecoveryResult:
    ok: bool
    message: str
    progress_data: dict
    initial_audit: publisher.SubmissionAuditResult
    final_audit: publisher.SubmissionAuditResult
    attempts: int = 0
    recovered_keys: list[str] = field(default_factory=list)
    blocked_keys: dict[str, str] = field(default_factory=dict)
    job_results: list[automation.JobResult] = field(default_factory=list)


@dataclass
class CourseCompletionResult:
    ok: bool
    message: str
    progress_data: dict
    submission_attempts: int = 0
    submitted_keys: list[str] = field(default_factory=list)
    blocked_keys: dict[str, str] = field(default_factory=dict)
    job_results: list[automation.JobResult] = field(default_factory=list)
    recovery: Optional[UploadRecoveryResult] = None


def _emit(on_status: Optional[StatusFn], message: str) -> None:
    if on_status:
        try:
            on_status(message)
        except Exception:
            pass


def _scan(
    keys: list[str],
    folder_url: str,
    on_status: Optional[StatusFn],
    *,
    trusted_folder: bool = False,
):
    scan = publisher.scan_course_folder_dom(
        folder_url,
        on_status=on_status,
        timeout_ms=max(120_000, config.STEP_TIMEOUT_MS * 5),
    )
    audit = publisher.audit_submitted_decks(
        keys, scan, trusted_folder=trusted_folder
    )
    if not audit.scan_complete:
        raise RuntimeError(
            "HeyGen's complete Projects list could not be proven; refusing to "
            "classify or upload missing decks."
        )
    if not audit.folder_match_confirmed and keys:
        raise RuntimeError(
            "None of this course's filenames matched the configured HeyGen folder; "
            "verify the course folder URL before recovery."
        )
    return audit


def _submit_was_attempted(result: automation.JobResult) -> bool:
    return any("clicking Submit" in step for step in result.steps)


def _wait(seconds: float, on_status: Optional[StatusFn], reason: str) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        _emit(on_status, f"{reason} ({int(remaining)}s remaining)…")
        chunk = min(10.0, remaining)
        time.sleep(chunk)
        remaining -= chunk


def recover_missing_uploads(
    course_dir: Path | str,
    pptx_paths: list[Path | str],
    progress_data: dict,
    folder_url: str,
    *,
    parallel: bool,
    max_workers: int,
    tab_open_delay_seconds: float = 0.0,
    on_status: Optional[StatusFn] = None,
    max_attempts: Optional[int] = None,
    settle_seconds: float = 8.0,
    uncertain_checks: int = 3,
) -> UploadRecoveryResult:
    """Validate a fully submitted course and re-upload proven missing decks.

    Recoverable failures before Submit are retried. A failure after the Submit
    click is never uploaded again blindly; the workflow performs repeated full
    folder reconciliations and accepts the deck if it appears. Persistent
    post-Submit ambiguity and speaker-note failures are returned as blocked.
    ``max_attempts=None`` keeps retrying recoverable pre-Submit failures.
    """
    course = Path(course_dir).expanduser()
    path_by_key = {
        progress.rel_key(course, path): Path(path)
        for path in pptx_paths
    }
    all_keys = sorted(path_by_key)
    not_submitted = [
        key for key in all_keys
        if progress.get_status(progress_data, key)["status"] != "submitted"
    ]
    if not_submitted:
        raise RuntimeError(
            f"Recovery starts only after every local PPTX is marked submitted; "
            f"{len(not_submitted)} deck(s) are not submitted yet."
        )
    if config.SUBMIT_DRY_RUN:
        raise RuntimeError("Turn on 'Actually submit' before recovering missing uploads.")

    _emit(on_status, f"Validating all {len(all_keys)} locally submitted PPTX files…")
    initial_audit = _scan(all_keys, folder_url, on_status)
    missing = {
        row.deck_key for row in initial_audit.rows if row.result == "missing"
    }
    if not missing:
        return UploadRecoveryResult(
            ok=True,
            message="Every local PPTX has a matching HeyGen project.",
            progress_data=progress_data,
            initial_audit=initial_audit,
            final_audit=initial_audit,
        )

    _emit(on_status, f"Found {len(missing)} proven-missing deck(s); resetting only those to pending.")
    progress_data = progress.unmark_many(course, progress_data, sorted(missing))
    retryable = set(missing)
    uncertain: dict[str, int] = {}
    blocked: dict[str, str] = {}
    recovered: list[str] = []
    job_results: list[automation.JobResult] = []
    attempts = 0

    while retryable or uncertain:
        if retryable:
            attempts += 1
            if max_attempts is not None and attempts > max(1, int(max_attempts)):
                for key in sorted(retryable):
                    blocked[key] = f"Still failed after {max_attempts} recovery attempt(s)."
                retryable.clear()
                break

            upload_keys = sorted(retryable)
            retryable.clear()
            upload_paths: list[str] = []
            for key in upload_keys:
                path = path_by_key.get(key)
                if path is None or not path.is_file():
                    blocked[key] = "The local PPTX file no longer exists."
                else:
                    upload_paths.append(str(path))
            if upload_paths:
                _emit(
                    on_status,
                    f"Recovery attempt {attempts}: uploading {len(upload_paths)} missing deck(s)…",
                )

                def job_status(path: str, message: str) -> None:
                    _emit(on_status, f"{Path(path).name}: {message}")

                results = automation.process_files(
                    upload_paths,
                    on_status=job_status,
                    parallel=parallel,
                    max_workers=max_workers,
                    tab_open_delay_seconds=tab_open_delay_seconds,
                )
                job_results.extend(results)
                for result in results:
                    key = progress.rel_key(course, result.pptx)
                    if result.ok:
                        progress_data = progress.mark_submitted(
                            course,
                            progress_data,
                            key,
                            source="recovery",
                            message=result.message,
                        )
                        if key not in recovered:
                            recovered.append(key)
                    elif "speaker notes" in result.message.casefold():
                        progress_data = progress.mark_failed(
                            course, progress_data, key, source="recovery", message=result.message
                        )
                        blocked[key] = result.message
                    elif _submit_was_attempted(result):
                        uncertain[key] = 0
                    else:
                        retryable.add(key)

        check_keys = sorted(retryable | set(uncertain))
        if not check_keys:
            continue
        _wait(settle_seconds, on_status, "Waiting for HeyGen to index recovery uploads")
        check_audit = _scan(
            check_keys, folder_url, on_status, trusted_folder=True
        )
        for row in check_audit.rows:
            key = row.deck_key
            if row.result in {"verified", "draft"}:
                progress_data = progress.mark_submitted(
                    course,
                    progress_data,
                    key,
                    source="recovery",
                    message="Found in HeyGen during recovery reconciliation.",
                )
                retryable.discard(key)
                uncertain.pop(key, None)
                if key not in recovered:
                    recovered.append(key)
            elif row.result == "failed":
                retryable.discard(key)
                uncertain.pop(key, None)
                blocked[key] = "The recovered HeyGen project is in a failed state."
            elif key in uncertain:
                uncertain[key] += 1
                if uncertain[key] >= max(1, int(uncertain_checks)):
                    blocked[key] = (
                        "Submit was clicked, but the project did not appear after repeated "
                        "complete scans; automatic retry was suppressed to avoid a duplicate."
                    )
                    uncertain.pop(key, None)

        if retryable:
            _wait(min(30.0, 3.0 * max(1, attempts)), on_status, "Retrying recoverable upload failures")

    _emit(on_status, "Running final full-course HeyGen validation…")
    final_audit = _scan(all_keys, folder_url, on_status)
    final_missing = [row.deck_key for row in final_audit.rows if row.result == "missing"]
    for key in final_missing:
        blocked.setdefault(key, "Still missing after recovery.")
    ok = not blocked and not final_missing
    message = (
        f"Recovery complete: all {len(all_keys)} PPTX files are present in HeyGen."
        if ok
        else f"Recovery stopped with {len(blocked)} deck(s) requiring attention."
    )
    return UploadRecoveryResult(
        ok=ok,
        message=message,
        progress_data=progress_data,
        initial_audit=initial_audit,
        final_audit=final_audit,
        attempts=attempts,
        recovered_keys=sorted(recovered),
        blocked_keys=blocked,
        job_results=job_results,
    )


def complete_course_until_verified(
    course_dir: Path | str,
    pptx_paths: list[Path | str],
    progress_data: dict,
    folder_url: str,
    *,
    parallel: bool,
    max_workers: int,
    tab_open_delay_seconds: float = 0.0,
    on_status: Optional[StatusFn] = None,
    max_attempts: Optional[int] = None,
    settle_seconds: float = 8.0,
) -> CourseCompletionResult:
    """Submit every course deck, then validate and recover missing uploads.

    Every pre-Submit failure remains in the retry queue. The function advances
    to folder validation only after all local progress entries are submitted.
    Draft publishing is deliberately not called from this workflow.
    """
    if config.SUBMIT_DRY_RUN:
        raise RuntimeError("Turn on 'Actually submit' before completing a course.")
    course = Path(course_dir).expanduser()
    path_by_key = {
        progress.rel_key(course, path): Path(path)
        for path in pptx_paths
    }
    all_keys = sorted(path_by_key)
    retryable = {
        key for key in all_keys
        if progress.get_status(progress_data, key)["status"] != "submitted"
    }
    uncertain: dict[str, int] = {}
    blocked: dict[str, str] = {}
    submitted: list[str] = []
    job_results: list[automation.JobResult] = []
    attempts = 0

    _emit(
        on_status,
        f"Course completion started: {len(all_keys) - len(retryable)}/{len(all_keys)} "
        "already submitted locally.",
    )
    while retryable or uncertain:
        if retryable:
            attempts += 1
            if max_attempts is not None and attempts > max(1, int(max_attempts)):
                for key in sorted(retryable):
                    blocked[key] = f"Still failed after {max_attempts} submission attempt(s)."
                retryable.clear()
                break
            keys_this_attempt = sorted(retryable)
            retryable.clear()
            paths_this_attempt: list[str] = []
            for key in keys_this_attempt:
                path = path_by_key[key]
                if not path.is_file():
                    blocked[key] = "The local PPTX file no longer exists."
                else:
                    paths_this_attempt.append(str(path))
            if paths_this_attempt:
                _emit(
                    on_status,
                    f"Submission attempt {attempts}: processing {len(paths_this_attempt)} "
                    f"remaining deck(s)…",
                )

                def job_status(path: str, message: str) -> None:
                    _emit(on_status, f"{Path(path).name}: {message}")

                results = automation.process_files(
                    paths_this_attempt,
                    on_status=job_status,
                    parallel=parallel,
                    max_workers=max_workers,
                    tab_open_delay_seconds=tab_open_delay_seconds,
                )
                job_results.extend(results)
                for result in results:
                    key = progress.rel_key(course, result.pptx)
                    if result.ok:
                        progress_data = progress.mark_submitted(
                            course,
                            progress_data,
                            key,
                            source="auto",
                            message=result.message,
                        )
                        if key not in submitted:
                            submitted.append(key)
                    elif "speaker notes" in result.message.casefold():
                        progress_data = progress.mark_failed(
                            course, progress_data, key, source="validation", message=result.message
                        )
                        blocked[key] = result.message
                    elif _submit_was_attempted(result):
                        uncertain[key] = 0
                    else:
                        progress_data = progress.mark_failed(
                            course, progress_data, key, source="auto", message=result.message
                        )
                        retryable.add(key)

        if uncertain:
            _wait(settle_seconds, on_status, "Reconciling decks whose Submit result was uncertain")
            scan = publisher.scan_course_folder_dom(
                folder_url,
                on_status=on_status,
                timeout_ms=max(120_000, config.STEP_TIMEOUT_MS * 5),
            )
            if not scan.complete or not scan.all_filter_selected:
                _emit(on_status, "Complete reconciliation was not proven; checking again.")
                continue
            uncertain_audit = publisher.audit_submitted_decks(sorted(uncertain), scan)
            for row in uncertain_audit.rows:
                key = row.deck_key
                if row.result in {"verified", "draft"}:
                    progress_data = progress.mark_submitted(
                        course,
                        progress_data,
                        key,
                        source="recovery",
                        message="Found after an uncertain Submit result.",
                    )
                    uncertain.pop(key, None)
                    if key not in submitted:
                        submitted.append(key)
                elif row.result == "failed":
                    blocked[key] = "HeyGen shows the submitted project in a failed state."
                    uncertain.pop(key, None)
                else:
                    uncertain[key] += 1
                    if uncertain[key] >= 3:
                        blocked[key] = (
                            "Submit was clicked but the deck did not appear after three "
                            "complete scans; retry suppressed to avoid a duplicate."
                        )
                        uncertain.pop(key, None)

        if retryable:
            _wait(min(30.0, 3.0 * max(1, attempts)), on_status, "Retrying failed submissions")

    if blocked:
        return CourseCompletionResult(
            ok=False,
            message=(
                f"Course submission stopped with {len(blocked)} deck(s) requiring attention; "
                "folder validation did not run because the local submitted count is incomplete."
            ),
            progress_data=progress_data,
            submission_attempts=attempts,
            submitted_keys=sorted(submitted),
            blocked_keys=blocked,
            job_results=job_results,
        )

    # Re-read the persisted statuses before enforcing the all-submitted gate.
    incomplete = [
        key for key in all_keys
        if progress.get_status(progress_data, key)["status"] != "submitted"
    ]
    if incomplete:
        return CourseCompletionResult(
            ok=False,
            message=f"{len(incomplete)} deck(s) remain non-submitted; validation was not started.",
            progress_data=progress_data,
            submission_attempts=attempts,
            submitted_keys=sorted(submitted),
            blocked_keys={key: "Not submitted" for key in incomplete},
            job_results=job_results,
        )

    _emit(on_status, f"All {len(all_keys)} decks are submitted locally; starting folder validation.")
    recovery = recover_missing_uploads(
        course,
        list(path_by_key.values()),
        progress_data,
        folder_url,
        parallel=parallel,
        max_workers=max_workers,
        tab_open_delay_seconds=tab_open_delay_seconds,
        on_status=on_status,
        max_attempts=max_attempts,
        settle_seconds=settle_seconds,
    )
    return CourseCompletionResult(
        ok=recovery.ok,
        message=recovery.message,
        progress_data=recovery.progress_data,
        submission_attempts=attempts,
        submitted_keys=sorted(submitted),
        blocked_keys=dict(recovery.blocked_keys),
        job_results=job_results + recovery.job_results,
        recovery=recovery,
    )
