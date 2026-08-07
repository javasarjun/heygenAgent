import unittest
from unittest.mock import MagicMock, patch

import heygen_publish as publish


class FolderUrlTests(unittest.TestCase):
    def test_folder_id_is_expanded_to_projects_url(self):
        self.assertEqual(
            publish.normalize_folder_url("abc123"),
            "https://app.heygen.com/projects?folder=abc123",
        )

    def test_full_folder_url_is_normalized(self):
        self.assertEqual(
            publish.normalize_folder_url(
                "http://app.heygen.com/projects?sort=recent&folder=folder-id"
            ),
            "https://app.heygen.com/projects?folder=folder-id",
        )

    def test_non_heygen_url_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "app.heygen.com"):
            publish.normalize_folder_url("https://example.com/projects?folder=abc")

    def test_projects_url_requires_folder_id(self):
        with self.assertRaisesRegex(ValueError, "missing its folder id"):
            publish.normalize_folder_url("https://app.heygen.com/projects")

    def test_signed_out_browser_is_reported_explicitly(self):
        page = MagicMock()
        page.locator.return_value.inner_text.return_value = (
            "Continue with Google\nSign in with Apple\nUse email"
        )

        with self.assertRaisesRegex(RuntimeError, "not logged into HeyGen"):
            publish._assert_logged_in(page)


class DraftDiscoveryTests(unittest.TestCase):
    def test_draft_cards_are_returned_from_dom_snapshot(self):
        page = MagicMock()
        page.evaluate.return_value = [
            {"url": "https://app.heygen.com/create-v4/one", "title": "Lecture 1"},
            {"url": "https://app.heygen.com/create-v4/two", "title": ""},
        ]

        drafts = publish.get_drafts(page)

        self.assertEqual(drafts[0]["title"], "Lecture 1")
        self.assertEqual(drafts[1]["title"], "Draft 2")

    def test_existing_drafts_filter_is_left_untouched(self):
        page = MagicMock()
        page.get_by_role.return_value.count.return_value = 0
        page.evaluate.return_value = True

        self.assertTrue(publish._filter_drafts_and_proofreads(page))
        page.keyboard.press.assert_not_called()

    def test_project_scan_keeps_title_aliases_and_status(self):
        page = MagicMock()
        page.evaluate.return_value = [
            {
                "url": "https://app.heygen.com/video/one",
                "title": "section_1_lecture_1.pptx",
                "status": "Processing",
                "aliases": ["section_1_lecture_1.pptx", "Processing"],
            }
        ]

        projects = publish.get_projects(page)

        self.assertEqual(projects[0].status, "Processing")
        self.assertIn("section_1_lecture_1.pptx", projects[0].aliases)

    def test_existing_all_filter_is_left_untouched(self):
        page = MagicMock()
        page.get_by_role.return_value.count.return_value = 0
        page.evaluate.return_value = True

        self.assertTrue(publish._filter_all_projects(page))
        page.keyboard.press.assert_not_called()


class SubmissionAuditTests(unittest.TestCase):
    def _scan(self, projects, complete=True):
        return publish.FolderProjectScan(
            folder_url="https://app.heygen.com/projects?folder=x",
            projects=projects,
            complete=complete,
            all_filter_selected=complete,
        )

    def test_filename_matches_heygen_title_across_punctuation(self):
        scan = self._scan([
            publish.ProjectRecord(
                url="one",
                title="Section 1 - Lecture 2: Sales & AI",
                status="Processing",
                aliases=["Section 1 - Lecture 2: Sales & AI"],
            )
        ])

        audit = publish.audit_submitted_decks(
            ["section_1_lecture_2_sales_and_ai.pptx"], scan
        )

        self.assertEqual(audit.rows[0].result, "verified")

    def test_filename_matches_heygen_underscored_pptx_suffix(self):
        scan = self._scan([
            publish.ProjectRecord(
                url="one",
                title="section_1_lecture_2_sales_and_ai_pptx",
                status="Draft",
                aliases=["section_1_lecture_2_sales_and_ai_pptx"],
            )
        ])

        audit = publish.audit_submitted_decks(
            ["section_1_lecture_2_sales_and_ai.pptx"], scan
        )

        self.assertEqual(audit.rows[0].result, "draft")

    def test_matching_draft_is_not_treated_as_missing_upload(self):
        scan = self._scan([
            publish.ProjectRecord("one", "lecture_one", "Draft", ["lecture_one"])
        ])

        audit = publish.audit_submitted_decks(["lecture_one.pptx"], scan)

        self.assertEqual(audit.rows[0].result, "draft")

    def test_complete_scan_marks_absent_submission_missing(self):
        scan = self._scan([
            publish.ProjectRecord("one", "present_lecture", "Published", ["present_lecture"])
        ])
        audit = publish.audit_submitted_decks(
            ["present_lecture.pptx", "missing_lecture.pptx"], scan
        )

        self.assertTrue(audit.scan_complete)
        self.assertTrue(audit.folder_match_confirmed)
        self.assertEqual(audit.rows[1].result, "missing")

    def test_complete_but_wrong_folder_never_marks_everything_missing(self):
        scan = self._scan([
            publish.ProjectRecord("other", "unrelated_project", "Published", ["unrelated_project"])
        ])

        audit = publish.audit_submitted_decks(["missing_lecture.pptx"], scan)

        self.assertTrue(audit.scan_complete)
        self.assertFalse(audit.folder_match_confirmed)
        self.assertEqual(audit.rows[0].result, "unverified")
        self.assertIn("verify the folder URL", audit.rows[0].note)

    def test_incomplete_scan_never_marks_absent_submission_missing(self):
        scan = publish.FolderProjectScan(
            folder_url="https://app.heygen.com/projects?folder=x",
            projects=[],
            complete=False,
            all_filter_selected=True,
        )

        audit = publish.audit_submitted_decks(["missing_lecture.pptx"], scan)

        self.assertFalse(audit.scan_complete)
        self.assertEqual(audit.rows[0].result, "unverified")

    def test_trusted_folder_allows_single_retry_key_to_be_missing(self):
        scan = self._scan([])

        audit = publish.audit_submitted_decks(
            ["retry_me.pptx"], scan, trusted_folder=True
        )

        self.assertTrue(audit.folder_match_confirmed)
        self.assertEqual(audit.rows[0].result, "missing")

    def test_duplicate_local_titles_need_enough_heygen_projects(self):
        scan = self._scan([
            publish.ProjectRecord("one", "same_title", "Published", ["same_title"])
        ])

        audit = publish.audit_submitted_decks(
            ["section-a/same_title.pptx", "section-b/same_title.pptx"], scan
        )

        self.assertEqual([row.result for row in audit.rows], ["ambiguous", "ambiguous"])


class DraftProcessingTests(unittest.TestCase):
    def _page(self):
        page = MagicMock()
        page.url = "https://app.heygen.com/create-v4/one"
        return page

    def test_dry_run_sets_resolution_without_clicking_submit(self):
        page = self._page()
        visible = [MagicMock(), MagicMock(), MagicMock()]

        with (
            patch.object(publish.automation, "_first_visible", side_effect=visible),
            patch.object(publish.automation, "_click_with_dom_fallback") as click,
            patch.object(publish.automation, "_set_resolution") as set_resolution,
        ):
            result = publish._process_draft(
                page,
                {"url": page.url, "title": "Lecture 1"},
                1,
                1,
                resolution="4k",
                dry_run=True,
                on_status=None,
            )

        self.assertTrue(result.ok)
        self.assertFalse(result.submitted)
        click.assert_called_once()
        set_resolution.assert_called_once_with(page, "4k", publish.config.STEP_TIMEOUT_MS)
        page.keyboard.press.assert_called_once_with("Escape")

    def test_live_run_clicks_generate_then_submit(self):
        page = self._page()
        generate = MagicMock()
        resolution_label = MagicMock()
        submit = MagicMock()

        with (
            patch.object(
                publish.automation,
                "_first_visible",
                side_effect=[generate, generate, resolution_label, submit],
            ),
            patch.object(publish.automation, "_click_with_dom_fallback") as click,
            patch.object(publish.automation, "_set_resolution"),
            patch.object(publish, "_visible_error", return_value=None),
        ):
            result = publish._process_draft(
                page,
                {"url": page.url, "title": "Lecture 1"},
                1,
                1,
                resolution="1080p",
                dry_run=False,
                on_status=None,
            )

        self.assertTrue(result.ok)
        self.assertTrue(result.submitted)
        self.assertEqual(click.call_count, 2)
        self.assertIs(click.call_args_list[0].args[0], generate)
        self.assertIs(click.call_args_list[1].args[0], submit)

    def test_failure_after_submit_warns_against_blind_retry(self):
        page = self._page()
        locators = [MagicMock(), MagicMock(), MagicMock(), MagicMock()]

        with (
            patch.object(publish.automation, "_first_visible", side_effect=locators),
            patch.object(publish.automation, "_click_with_dom_fallback"),
            patch.object(publish.automation, "_set_resolution"),
            patch.object(publish, "_visible_error", return_value="Render failed"),
            patch.object(publish.automation, "_dump_failure"),
        ):
            result = publish._process_draft(
                page,
                {"url": page.url, "title": "Lecture 1"},
                1,
                1,
                resolution="4k",
                dry_run=False,
                on_status=None,
            )

        self.assertFalse(result.ok)
        self.assertTrue(result.submitted)
        self.assertIn("verify this draft in HeyGen before retrying", result.message)


class BatchResultTests(unittest.TestCase):
    def test_summary_counts_submitted_and_failed_results(self):
        batch = publish.PublishBatchResult(
            folder_url="https://app.heygen.com/projects?folder=x",
            discovered=2,
            results=[
                publish.DraftPublishResult("one", "One", True, True, "ok"),
                publish.DraftPublishResult("two", "Two", False, False, "failed"),
            ],
        )

        self.assertEqual(batch.submitted, 1)
        self.assertEqual(batch.failed, 1)


if __name__ == "__main__":
    unittest.main()
