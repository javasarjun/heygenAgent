import contextlib
import threading
import unittest
from unittest.mock import MagicMock, patch

import heygen_automation as automation


def _record_log(_on_status, _pptx, message, sink):
    sink.append(message)


class _Clock:
    def __init__(self):
        self.now = 100.0

    def time(self):
        return self.now

    def wait(self, milliseconds):
        self.now += milliseconds / 1000.0


class _Page:
    def __init__(self, url="https://app.heygen.com/create-v4/test"):
        self.url = url
        self.goto_calls = []
        self.evaluate_calls = []
        self.wait_calls = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self.url = url

    def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))

    def wait_for_timeout(self, milliseconds):
        self.wait_calls.append(milliseconds)

    def wait_for_url(self, *_args, **_kwargs):
        return None

    def is_closed(self):
        return self.closed


class _FallbackLocator:
    def __init__(self, dom_click_works=True):
        self.dom_click_works = dom_click_works
        self.click_calls = []
        self.evaluate_calls = []

    def click(self, **kwargs):
        self.click_calls.append(kwargs)
        if not kwargs.get("force"):
            raise automation.PWTimeout("background tab did not repaint")

    def evaluate(self, script, **kwargs):
        self.evaluate_calls.append((script, kwargs))
        if not self.dom_click_works:
            raise RuntimeError("detached")


class NavigationRegressionTests(unittest.TestCase):
    def test_new_job_tab_is_created_in_background(self):
        context = MagicMock()
        context.pages = []
        session = MagicMock()
        page_session = MagicMock()
        page_session.send.return_value = {
            "targetInfo": {"targetId": "background-target"},
        }
        context.new_cdp_session.return_value = page_session

        def create_target(method, params):
            self.assertEqual(method, "Target.createTarget")
            self.assertTrue(params["background"])
            context.pages.append(_Page(params["url"]))
            return {"targetId": "background-target"}

        session.send.side_effect = create_target
        browser = MagicMock()
        browser.new_browser_cdp_session.return_value = session

        page = automation._new_background_page(browser, context)

        self.assertEqual(page.url, "about:blank")
        session.detach.assert_called_once_with()
        page_session.detach.assert_called_once_with()
        context.new_page.assert_not_called()

    def test_background_page_retries_a_transient_cdp_attach_race(self):
        page = _Page("about:blank")
        context = MagicMock()
        context.pages = [page]
        browser_session = MagicMock()
        browser_session.send.return_value = {"targetId": "background-target"}
        first_page_session = MagicMock()
        first_page_session.send.side_effect = RuntimeError("target not ready")
        second_page_session = MagicMock()
        second_page_session.send.return_value = {
            "targetInfo": {"targetId": "background-target"},
        }
        context.new_cdp_session.side_effect = [first_page_session, second_page_session]
        browser = MagicMock()
        browser.new_browser_cdp_session.return_value = browser_session

        created = automation._new_background_page(browser, context, timeout_ms=1000)

        self.assertIs(created, page)
        self.assertEqual(context.new_cdp_session.call_count, 2)
        first_page_session.detach.assert_called_once_with()
        second_page_session.detach.assert_called_once_with()
        context.new_page.assert_not_called()

    def test_background_page_emulates_focus_without_bringing_tab_forward(self):
        page = MagicMock()
        session = MagicMock()
        page.context.new_cdp_session.return_value = session

        automation._keep_page_active_in_background(page)

        self.assertEqual(
            [call.args for call in session.send.call_args_list],
            [
                ("Page.setWebLifecycleState", {"state": "active"}),
                ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
            ],
        )
        session.detach.assert_called_once_with()
        page.bring_to_front.assert_not_called()

    def test_click_uses_dom_fallback_after_short_actionability_timeout(self):
        locator = _FallbackLocator()

        automation._click_with_dom_fallback(locator, timeout_ms=2500)

        self.assertEqual(
            locator.click_calls,
            [{"timeout": 2500, "no_wait_after": True}],
        )
        self.assertEqual(locator.evaluate_calls[0][1], {"timeout": 2000})

    def test_click_uses_forced_fallback_when_dom_click_is_unavailable(self):
        locator = _FallbackLocator(dom_click_works=False)

        automation._click_with_dom_fallback(locator, timeout_ms=2500)

        self.assertEqual(
            locator.click_calls,
            [
                {"timeout": 2500, "no_wait_after": True},
                {"timeout": 2000, "force": True, "no_wait_after": True},
            ],
        )

    def test_model_combobox_is_reacquired_after_engine_rerender(self):
        page = MagicMock()
        combos = MagicMock()
        engine = MagicMock()
        model = MagicMock()
        combos.count.return_value = 2
        combos.nth.side_effect = [engine, model]
        engine.inner_text.return_value = "Fish"
        model.inner_text.return_value = "Select model"
        page.locator.return_value = combos

        found = automation._visible_combobox(page, 1000, exclude_text="Fish")

        self.assertIs(found, model)
        page.locator.assert_called_with('button[role="combobox"]:visible')

    def test_selected_model_value_must_be_visible(self):
        page = MagicMock()
        combos = MagicMock()
        engine = MagicMock()
        model = MagicMock()
        combos.count.return_value = 2
        combos.nth.side_effect = lambda index: [engine, model][index]
        engine.inner_text.return_value = "Fish"
        model.inner_text.return_value = "s2-pro"
        page.locator.return_value = combos

        self.assertTrue(automation._wait_for_combobox_value(page, "s2-pro", 1000))

    def test_goto_timeout_falls_back_to_location_assignment(self):
        page = _Page("https://app.heygen.com/create-v4/test?panel=scene")
        target = "https://app.heygen.com/create-v4/test?panel=scene&subPanel=voice"

        def timeout(*_args, **_kwargs):
            raise automation.PWTimeout("navigation still pending")

        page.goto = timeout

        changed = automation._goto_if_needed(page, target, timeout=60000)

        self.assertTrue(changed)
        self.assertEqual(page.evaluate_calls[-1][1], target)

    def test_scene_panel_tries_avatar_route_when_plain_route_never_mounts(self):
        clock = _Clock()
        page = _Page()
        page.wait_for_timeout = clock.wait
        base = "https://app.heygen.com/create-v4/test"

        def panel_ready(_page):
            return "subPanel=avatar" in _page.url

        with (
            patch.object(automation.time, "time", side_effect=clock.time),
            patch.object(automation, "_wait_for_draft_loading_clear", return_value=True),
            patch.object(automation, "_scene_panel_ready", side_effect=panel_ready),
        ):
            ready = automation._wait_for_scene_panel(page, base, timeout_ms=10000)

        self.assertTrue(ready)
        self.assertEqual(
            [call[0] for call in page.goto_calls],
            [base + "?panel=scene", base + "?panel=scene&subPanel=avatar"],
        )

    def test_draft_loading_waits_until_overlay_clears(self):
        page = _Page()
        with patch.object(
            automation,
            "_draft_loading_visible",
            side_effect=[True, True, False],
        ):
            cleared = automation._wait_for_draft_loading_clear(page, timeout_ms=5000)

        self.assertTrue(cleared)
        self.assertEqual(page.wait_calls, [1000, 1000])


class PipelineRegressionTests(unittest.TestCase):
    def test_position_size_wait_accepts_late_mounted_geometry_inputs(self):
        clock = _Clock()
        page = _Page()
        page.wait_for_timeout = clock.wait

        with (
            patch.object(automation.time, "time", side_effect=clock.time),
            patch.object(
                automation,
                "_read_field",
                side_effect=[None, None, 664, 664],
            ),
        ):
            dimensions = automation._wait_position_size_values(page, timeout_ms=2000)

        self.assertEqual(dimensions, (664, 664))
        self.assertEqual(clock.now, 100.25)

    def test_avatar_dialog_waits_for_each_layer_geometry_before_classifying_it(self):
        page = _Page()
        section = MagicMock()
        section.count.return_value = 0
        layers = MagicMock()
        layers.count.return_value = 2

        with (
            patch.object(automation, "_ps_section", return_value=section),
            patch.object(automation, "_open_layer_panel", return_value=layers),
            patch.object(automation, "_layer_entries", return_value=layers),
            patch.object(automation, "_click_with_dom_fallback") as click,
            patch.object(automation, "_close_image_dialog"),
            patch.object(
                automation,
                "_wait_position_size_values",
                side_effect=[(1920, 1080), (664, 664)],
            ) as wait_values,
        ):
            opened = automation._open_avatar_dialog(page, 15000)

        self.assertTrue(opened)
        self.assertEqual(click.call_count, 2)
        self.assertEqual(wait_values.call_count, 2)

    def test_completed_default_voice_update_does_not_fail_on_scene_restore_loading(self):
        page = MagicMock()
        page.url = "https://app.heygen.com/create-v4/test?panel=scene&subPanel=voice"
        text_locator = MagicMock()
        text_locator.count.return_value = 1
        page.get_by_text.return_value = text_locator
        steps = []

        with (
            patch.object(automation.config, "SET_VOICE", True),
            patch.object(automation.config, "AVATAR_SCENES", "first"),
            patch.object(automation.config, "SET_DEFAULT_SCENE_VOICE", True),
            patch.object(automation, "_wait_for_editor"),
            patch.object(automation, "_goto_if_needed"),
            patch.object(automation, "_first_visible", return_value=MagicMock()),
            patch.object(automation, "_wait_scene_items", return_value=(MagicMock(), 5)),
            patch.object(automation, "_select_scene", return_value=True),
            patch.object(automation, "_wait_for_draft_loading_clear", return_value=True),
            patch.object(automation, "_set_voice_speed", return_value=True),
            patch.object(automation, "_click_with_dom_fallback"),
            patch.object(automation, "_wait_for_scene_panel", return_value=False),
            patch.object(automation, "_diag_page") as diag_page,
            patch.object(automation, "_log", side_effect=_record_log),
        ):
            automation._step_default_scene_voice(page, "deck.pptx", None, steps)

        self.assertTrue(any("restore deferred to motion" in step for step in steps))
        diag_page.assert_called_once()

    def test_field_edit_uses_dom_events_when_background_actions_do_not_commit(self):
        page = MagicMock()
        inp = MagicMock()

        with (
            patch.object(automation, "_field_input", return_value=inp),
            patch.object(automation, "_read_field", side_effect=[960, 960, 1815]),
        ):
            committed = automation._fill_field(page, "X", 1815, attempts=1)

        self.assertTrue(committed)
        self.assertIn("InputEvent", inp.evaluate.call_args_list[-1].args[0])
        self.assertEqual(inp.evaluate.call_args_list[-1].args[1], 1815)

    def test_avatar_sizing_propagates_resize_verification_failure(self):
        page = _Page()

        with (
            patch.object(automation, "_open_avatar_dialog", return_value=True),
            patch.object(automation, "_set_wh", return_value=False),
        ):
            sized = automation._select_avatar_layer_and_size(page, 210, 15000)

        self.assertFalse(sized)

    def test_committed_avatar_geometry_overrides_transient_helper_failures(self):
        page = _Page()

        with (
            patch.object(automation.config, "SET_POSITION", True),
            patch.object(automation.config, "AVATAR_X", 1815),
            patch.object(automation.config, "AVATAR_Y", 975),
            patch.object(automation, "_drag_resize_avatar", return_value=False),
            patch.object(automation, "_fill_field", return_value=False),
            patch.object(
                automation,
                "_read_field",
                side_effect=[211, 211, 1815, 975],
            ),
            patch.object(automation, "_close_image_dialog") as close_dialog,
        ):
            sized = automation._set_wh(page, 210)

        self.assertTrue(sized)
        close_dialog.assert_not_called()

    def test_incorrect_avatar_geometry_is_not_accepted(self):
        page = _Page()

        with (
            patch.object(automation.config, "SET_POSITION", True),
            patch.object(automation.config, "AVATAR_X", 1815),
            patch.object(automation.config, "AVATAR_Y", 975),
            patch.object(automation, "_drag_resize_avatar", return_value=False),
            patch.object(automation, "_fill_field", return_value=False) as fill_field,
            patch.object(
                automation,
                "_read_field",
                side_effect=[664, 664, 664, 664, 664, 664],
            ),
            patch.object(automation, "_close_image_dialog") as close_dialog,
        ):
            sized = automation._set_wh(page, 210)

        self.assertFalse(sized)
        self.assertEqual(
            [call.args[1] for call in fill_field.call_args_list],
            ["W", "H"],
        )
        close_dialog.assert_not_called()

    def test_square_field_fallback_recovers_a_background_drag_failure(self):
        page = _Page()

        with (
            patch.object(automation.config, "SET_POSITION", False),
            patch.object(automation, "_drag_resize_avatar", return_value=False),
            patch.object(automation, "_fill_field", return_value=True) as fill_field,
            patch.object(
                automation,
                "_read_field",
                side_effect=[664, 664, 210, 210],
            ),
        ):
            sized = automation._set_wh(page, 210)

        self.assertTrue(sized)
        fill_field.assert_called_once_with(page, "W", 210, tol=2, attempts=2)

    def test_already_active_scene_does_not_require_a_click(self):
        page = _Page()
        scenes = MagicMock()
        scene = MagicMock()
        scenes.nth.return_value = scene
        scene.evaluate.return_value = True

        with patch.object(automation, "_wait_scene_items", return_value=(scenes, 5)):
            selected = automation._select_scene(page, 0)

        self.assertTrue(selected)
        scene.scroll_into_view_if_needed.assert_not_called()

    def test_scene_click_error_is_accepted_when_scene_became_active(self):
        page = _Page()
        before_scenes = MagicMock()
        after_scenes = MagicMock()
        before = MagicMock()
        after = MagicMock()
        before_scenes.nth.return_value = before
        after_scenes.nth.return_value = after
        before.evaluate.return_value = False
        after.evaluate.return_value = True
        before.scroll_into_view_if_needed.side_effect = RuntimeError("detached")

        with patch.object(
            automation,
            "_wait_scene_items",
            side_effect=[(before_scenes, 5), (after_scenes, 5)],
        ):
            selected = automation._select_scene(page, 0)

        self.assertTrue(selected)

    def test_motion_menu_remounts_scene_panel_when_trigger_is_missing(self):
        page = _Page()

        with (
            patch.object(
                automation,
                "_open_motion_menu",
                side_effect=[automation.PWTimeout("missing"), None],
            ) as open_menu,
            patch.object(automation, "_open_layer_panel"),
            patch.object(automation, "_return_to_scene_list", return_value=True) as return_scenes,
            patch.object(automation, "_select_scene", return_value=True) as select_scene,
            patch.object(automation, "_open_avatar_voice_home_panel", return_value=True),
            patch.object(automation, "_wait_for_draft_loading_clear", return_value=True),
        ):
            automation._open_motion_menu_with_recovery(
                page,
                "https://app.heygen.com/create-v4/test",
                0,
                15000,
            )

        self.assertEqual(open_menu.call_count, 2)
        return_scenes.assert_called_once()
        select_scene.assert_called_once_with(page, 0, timeout_ms=8000)

    def test_first_scene_sizing_does_not_reclick_active_thumbnail(self):
        page = _Page("https://app.heygen.com/create-v4/test?panel=scene")
        steps = []

        with (
            patch.object(automation.config, "SET_TILE_SIZE", True),
            patch.object(automation.config, "TILE_SIZE_PX", 210),
            patch.object(automation.config, "AVATAR_SCENES", "first"),
            patch.object(automation.config, "APPLY_SIZE_TO_ALL", False),
            patch.object(automation.config, "SET_POSITION", False),
            patch.object(automation, "_wait_for_scene_panel", return_value=True),
            patch.object(automation, "_wait_scene_items", return_value=(object(), 12)),
            patch.object(automation, "_select_scene") as select_scene,
            patch.object(automation, "_select_avatar_layer_and_size", return_value=True) as size_avatar,
            patch.object(automation, "_close_image_dialog"),
            patch.object(automation, "_log", side_effect=_record_log),
        ):
            automation._step_size(page, "deck.pptx", None, steps)

        select_scene.assert_not_called()
        size_avatar.assert_called_once_with(
            page,
            210,
            min(automation.config.STEP_TIMEOUT_MS, automation.config.EDITOR_STEP_TIMEOUT_MS),
        )

    def test_all_scene_sizing_skips_active_first_thumbnail_then_advances(self):
        page = _Page("https://app.heygen.com/create-v4/test?panel=scene")

        with (
            patch.object(automation.config, "SET_TILE_SIZE", True),
            patch.object(automation.config, "TILE_SIZE_PX", 210),
            patch.object(automation.config, "AVATAR_SCENES", "all"),
            patch.object(automation.config, "APPLY_SIZE_TO_ALL", False),
            patch.object(automation.config, "SET_POSITION", False),
            patch.object(automation, "_wait_for_scene_panel", return_value=True),
            patch.object(automation, "_wait_scene_items", return_value=(object(), 3)),
            patch.object(automation, "_return_to_scene_list", return_value=True),
            patch.object(automation, "_select_scene", return_value=True) as select_scene,
            patch.object(automation, "_select_avatar_layer_and_size", return_value=True) as size_avatar,
            patch.object(automation, "_close_image_dialog"),
            patch.object(automation, "_log", side_effect=_record_log),
        ):
            automation._step_size(page, "deck.pptx", None, [])

        self.assertEqual(
            [call.args[1] for call in select_scene.call_args_list],
            [1, 2],
        )
        self.assertEqual(size_avatar.call_count, 3)

    def test_partial_scene_sizing_fails_the_whole_step(self):
        page = _Page("https://app.heygen.com/create-v4/test?panel=scene")

        with (
            patch.object(automation.config, "SET_TILE_SIZE", True),
            patch.object(automation.config, "TILE_SIZE_PX", 210),
            patch.object(automation.config, "AVATAR_SCENES", "all"),
            patch.object(automation.config, "APPLY_SIZE_TO_ALL", False),
            patch.object(automation.config, "SET_POSITION", False),
            patch.object(automation, "_wait_for_scene_panel", return_value=True),
            patch.object(automation, "_wait_scene_items", return_value=(object(), 2)),
            patch.object(automation, "_return_to_scene_list", return_value=True),
            patch.object(automation, "_select_scene", return_value=True),
            patch.object(
                automation,
                "_select_avatar_layer_and_size",
                side_effect=[True, False],
            ),
            patch.object(automation, "_close_image_dialog"),
            patch.object(automation, "_log", side_effect=_record_log),
        ):
            with self.assertRaisesRegex(RuntimeError, "Sized avatar on 1/2"):
                automation._step_size(page, "deck.pptx", None, [])

    def test_run_job_keeps_validation_and_editor_steps_in_order(self):
        expected = [
            "_step_validate_notes",
            "_step_upload",
            "_step_import_editable_slide_content",
            "_step_script_option",
            "_step_validate_imported_scripts",
            "_step_create",
            "_step_add_editor_avatar",
            "_step_voice",
            "_step_default_scene_voice",
            "_step_motion",
            "_step_size",
            "_step_generate",
        ]
        called = []

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(automation.config, "AVATAR_SCENES", "first"))
            stack.enter_context(patch.object(automation, "_log", side_effect=_record_log))
            import_avatar = stack.enter_context(patch.object(automation, "_step_avatar"))
            cleanup = stack.enter_context(
                patch.object(automation, "_step_delete_non_first_avatars")
            )
            for name in expected:
                stack.enter_context(
                    patch.object(
                        automation,
                        name,
                        side_effect=lambda *_args, _name=name, **_kwargs: called.append(_name),
                    )
                )
            result = automation.run_job(_Page(), "deck.pptx")

        self.assertTrue(result.ok)
        self.assertEqual(called, expected)
        import_avatar.assert_not_called()
        cleanup.assert_not_called()

    def test_all_scene_mode_keeps_import_screen_avatar_flow(self):
        called = []
        expected = [
            "_step_validate_notes",
            "_step_upload",
            "_step_import_editable_slide_content",
            "_step_avatar",
            "_step_script_option",
            "_step_validate_imported_scripts",
            "_step_create",
            "_step_verify_editor_avatar",
            "_step_voice",
            "_step_motion",
            "_step_size",
            "_step_generate",
        ]

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(automation.config, "AVATAR_SCENES", "all"))
            stack.enter_context(patch.object(automation, "_log", side_effect=_record_log))
            editor_avatar = stack.enter_context(
                patch.object(automation, "_step_add_editor_avatar")
            )
            cleanup = stack.enter_context(
                patch.object(automation, "_step_delete_non_first_avatars")
            )
            for name in expected:
                stack.enter_context(patch.object(
                    automation,
                    name,
                    side_effect=lambda *_args, _name=name, **_kwargs: called.append(_name),
                ))
            result = automation.run_job(_Page(), "deck.pptx")

        self.assertTrue(result.ok)
        self.assertEqual(called, expected)
        editor_avatar.assert_not_called()
        cleanup.assert_not_called()

    def test_editor_step_retries_then_submits(self):
        page = _Page()

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(automation.config, "EDITOR_STEP_ATTEMPTS", 2))
            stack.enter_context(patch.object(automation.config, "AVATAR_SCENES", "first"))
            stack.enter_context(patch.object(automation, "_log", side_effect=_record_log))
            stack.enter_context(patch.object(automation, "_dump_failure"))
            for name in [
                "_step_validate_notes",
                "_step_upload",
                "_step_import_editable_slide_content",
                "_step_script_option",
                "_step_validate_imported_scripts",
                "_step_create",
                "_step_add_editor_avatar",
                "_step_default_scene_voice",
                "_step_motion",
                "_step_size",
            ]:
                stack.enter_context(patch.object(automation, name))
            voice = stack.enter_context(
                patch.object(
                    automation,
                    "_step_voice",
                    side_effect=[RuntimeError("transient"), None],
                )
            )
            generate = stack.enter_context(patch.object(automation, "_step_generate"))

            result = automation.run_job(page, "deck.pptx")

        self.assertTrue(result.ok)
        self.assertEqual(voice.call_count, 2)
        generate.assert_called_once()
        self.assertTrue(any("retrying step" in message for message in result.steps))

    def test_exhausted_editor_step_blocks_generate_and_submit(self):
        page = _Page()

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(automation.config, "EDITOR_STEP_ATTEMPTS", 2))
            stack.enter_context(patch.object(automation.config, "AVATAR_SCENES", "first"))
            stack.enter_context(patch.object(automation, "_log", side_effect=_record_log))
            stack.enter_context(patch.object(automation._LOGGER, "warning"))
            stack.enter_context(patch.object(automation, "_dump_failure"))
            for name in [
                "_step_validate_notes",
                "_step_upload",
                "_step_import_editable_slide_content",
                "_step_script_option",
                "_step_validate_imported_scripts",
                "_step_create",
                "_step_add_editor_avatar",
            ]:
                stack.enter_context(patch.object(automation, name))
            voice = stack.enter_context(
                patch.object(automation, "_step_voice", side_effect=RuntimeError("still stuck"))
            )
            generate = stack.enter_context(patch.object(automation, "_step_generate"))

            result = automation.run_job(page, "deck.pptx")

        self.assertFalse(result.ok)
        self.assertEqual(voice.call_count, 2)
        generate.assert_not_called()
        self.assertIn("Voice failed after 2 attempt(s)", result.message)


class ParallelSchedulingRegressionTests(unittest.TestCase):
    def test_failure_categories_are_stable_for_batch_feedback(self):
        self.assertEqual(
            automation._failure_category(
                "Avatar size failed after 2 attempt(s): Sized avatar on 0/1"
            ),
            "avatar_size",
        )
        self.assertEqual(
            automation._failure_category("Motion failed after 2 attempt(s)"),
            "motion",
        )
        self.assertEqual(
            automation._failure_category("Upload entry screen never appeared"),
            "upload_entry",
        )

    def test_process_files_logs_batch_success_rate_and_failure_categories(self):
        results = [
            automation.JobResult(pptx="ok.pptx", ok=True, message="Submitted"),
            automation.JobResult(
                pptx="size.pptx",
                ok=False,
                message="Avatar size failed after 2 attempt(s)",
            ),
            automation.JobResult(
                pptx="motion.pptx",
                ok=False,
                message="Motion failed after 2 attempt(s)",
            ),
        ]

        with (
            patch.object(automation, "_process_sequential", return_value=results),
            patch.object(automation, "_diag") as diag,
            patch.object(automation._LOGGER, "warning"),
        ):
            returned = automation.process_files(
                [result.pptx for result in results],
                parallel=False,
            )

        self.assertIs(returned, results)
        finished = [
            call for call in diag.call_args_list
            if len(call.args) >= 2 and call.args[1] == "batch_finished"
        ]
        self.assertEqual(len(finished), 1)
        fields = finished[0].kwargs
        self.assertEqual(fields["total"], 3)
        self.assertEqual(fields["succeeded"], 1)
        self.assertEqual(fields["failed"], 2)
        self.assertEqual(fields["success_rate_pct"], 33.3)
        self.assertEqual(
            fields["failure_categories"],
            {"avatar_size": 1, "motion": 1},
        )

    def test_zero_interval_autopilot_uses_one_continuous_queue(self):
        paths = ["a.pptx", "b.pptx", "c.pptx", "d.pptx"]

        batches = automation.autopilot_batches(
            paths,
            parallel=True,
            max_workers=2,
            interval_seconds=0,
        )

        self.assertEqual(batches, [paths])

    def test_paced_autopilot_keeps_explicit_batches(self):
        paths = ["a.pptx", "b.pptx", "c.pptx", "d.pptx"]

        batches = automation.autopilot_batches(
            paths,
            parallel=True,
            max_workers=2,
            interval_seconds=60,
        )

        self.assertEqual(batches, [paths[:2], paths[2:]])

    def test_autopilot_next_round_contains_all_safe_failures_in_order(self):
        results = [
            automation.JobResult("ok.pptx", True, "Submitted"),
            automation.JobResult("voice.pptx", False, "Voice failed"),
            automation.JobResult(
                "uncertain.pptx",
                False,
                "page closed",
                steps=["Step 7", "  clicking Submit"],
            ),
            automation.JobResult(
                "notes.pptx", False, "speaker notes missing on slide 2"
            ),
            automation.JobResult("motion.pptx", False, "Motion failed"),
            automation.JobResult("voice.pptx", False, "Voice failed again"),
        ]

        retry = automation.autopilot_retry_paths(results)

        self.assertEqual(retry, ["voice.pptx", "motion.pptx"])

    def test_parallel_pool_refills_a_free_slot_before_slowest_job_finishes(self):
        second_started = threading.Event()
        third_started = threading.Event()
        callback_paths = []

        def fake_run(path, _on_status):
            if path == "a.pptx":
                second_started.wait(1)
            elif path == "b.pptx":
                second_started.set()
                third_started.wait(1)
            else:
                third_started.set()
            return automation.JobResult(pptx=path, ok=True)

        with patch.object(automation, "_run_deck_isolated", side_effect=fake_run):
            results = automation._process_parallel(
                ["a.pptx", "b.pptx", "c.pptx"],
                on_status=None,
                max_workers=2,
                on_result=lambda result: callback_paths.append(result.pptx),
            )

        self.assertTrue(third_started.is_set())
        self.assertEqual([result.pptx for result in results], ["a.pptx", "b.pptx", "c.pptx"])
        self.assertCountEqual(callback_paths, ["a.pptx", "b.pptx", "c.pptx"])


if __name__ == "__main__":
    unittest.main()
