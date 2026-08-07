import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import heygen_automation as automation
import heygen_publish as publisher
import heygen_recovery as recovery
import progress


def audit_for(keys, results):
    rows = [
        publisher.SubmissionAuditRow(deck_key=key, result=results.get(key, "verified"))
        for key in keys
    ]
    return publisher.SubmissionAuditResult(
        submitted_total=len(keys),
        scanned_projects=len(keys),
        scan_complete=True,
        folder_match_confirmed=True,
        rows=rows,
    )


class CourseCompletionTests(unittest.TestCase):
    def test_retries_remaining_decks_before_validation_and_never_publishes_drafts(self):
        with tempfile.TemporaryDirectory() as tmp:
            course = Path(tmp)
            paths = [course / f"deck_{index}.pptx" for index in range(3)]
            for path in paths:
                path.write_bytes(b"pptx")
            data = progress.load_progress(course)
            data = progress.mark_submitted(course, data, "deck_0.pptx", source="auto")
            first = [
                automation.JobResult(str(paths[1]), True, "Submitted"),
                automation.JobResult(str(paths[2]), False, "temporary editor failure"),
            ]
            second = [automation.JobResult(str(paths[2]), True, "Submitted")]
            final_audit = audit_for([path.name for path in paths], {})
            recovered = recovery.UploadRecoveryResult(
                ok=True,
                message="complete",
                progress_data=data,
                initial_audit=final_audit,
                final_audit=final_audit,
            )

            def finish_recovery(_course, _paths, current, *_args, **_kwargs):
                recovered.progress_data = current
                return recovered

            with (
                patch.object(recovery.config, "SUBMIT_DRY_RUN", False),
                patch.object(recovery.automation, "process_files", side_effect=[first, second]) as process,
                patch.object(recovery, "recover_missing_uploads", side_effect=finish_recovery) as validate,
                patch.object(recovery.publisher, "publish_folder_drafts") as publish_drafts,
            ):
                result = recovery.complete_course_until_verified(
                    course,
                    paths,
                    data,
                    "https://app.heygen.com/projects?folder=x",
                    parallel=True,
                    max_workers=3,
                    settle_seconds=0,
                    max_attempts=3,
                )

            self.assertTrue(result.ok)
            self.assertEqual(process.call_count, 2)
            self.assertEqual(validate.call_count, 1)
            publish_drafts.assert_not_called()
            self.assertTrue(
                all(progress.get_status(result.progress_data, path.name)["status"] == "submitted"
                    for path in paths)
            )

    def test_validation_does_not_start_when_permanent_failure_blocks_full_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            course = Path(tmp)
            path = course / "bad_notes.pptx"
            path.write_bytes(b"pptx")
            data = progress.load_progress(course)
            failure = automation.JobResult(
                str(path), False, "speaker notes missing on slide 2"
            )
            with (
                patch.object(recovery.config, "SUBMIT_DRY_RUN", False),
                patch.object(recovery.automation, "process_files", return_value=[failure]),
                patch.object(recovery, "recover_missing_uploads") as validate,
            ):
                result = recovery.complete_course_until_verified(
                    course,
                    [path],
                    data,
                    "https://app.heygen.com/projects?folder=x",
                    parallel=False,
                    max_workers=1,
                    settle_seconds=0,
                    max_attempts=2,
                )

            self.assertFalse(result.ok)
            self.assertIn(path.name, result.blocked_keys)
            validate.assert_not_called()


class MissingUploadRecoveryTests(unittest.TestCase):
    def test_recovery_scan_uses_course_folder_dom_inventory(self):
        keys = ["present.pptx"]
        scan = publisher.FolderProjectScan(
            folder_url="https://app.heygen.com/projects?folder=x",
            projects=[publisher.ProjectRecord("one", "present_pptx", "Draft", ["present_pptx"])],
            complete=True,
            all_filter_selected=True,
        )
        with patch.object(
            recovery.publisher, "scan_course_folder_dom", return_value=scan
        ) as scoped:
            result = recovery._scan(keys, scan.folder_url, None)

        self.assertEqual(result.rows[0].result, "draft")
        scoped.assert_called_once()
        self.assertFalse(hasattr(recovery.publisher, "scan_course_folder_projects"))

    def test_proven_missing_deck_is_uploaded_and_finally_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            course = Path(tmp)
            paths = [course / "present.pptx", course / "missing.pptx"]
            for path in paths:
                path.write_bytes(b"pptx")
            data = progress.load_progress(course)
            for path in paths:
                data = progress.mark_submitted(course, data, path.name, source="auto")

            initial = audit_for(
                [path.name for path in paths], {"missing.pptx": "missing"}
            )
            final = audit_for([path.name for path in paths], {})
            upload = [automation.JobResult(str(paths[1]), True, "Submitted")]
            with (
                patch.object(recovery.config, "SUBMIT_DRY_RUN", False),
                patch.object(recovery, "_scan", side_effect=[initial, final]),
                patch.object(recovery.automation, "process_files", return_value=upload) as process,
            ):
                result = recovery.recover_missing_uploads(
                    course,
                    paths,
                    data,
                    "https://app.heygen.com/projects?folder=x",
                    parallel=False,
                    max_workers=1,
                    settle_seconds=0,
                    max_attempts=2,
                )

            self.assertTrue(result.ok)
            self.assertEqual(result.recovered_keys, ["missing.pptx"])
            self.assertEqual(process.call_count, 1)
            submitted_path = process.call_args.args[0]
            self.assertEqual(submitted_path, [str(paths[1])])


if __name__ == "__main__":
    unittest.main()
