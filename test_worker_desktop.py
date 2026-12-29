import threading
import time
import unittest
from unittest.mock import patch

import tkinter as tk

import worker_desktop
import worker_ui


class WorkerDesktopTests(unittest.TestCase):
    def setUp(self) -> None:
        settings_patch = patch(
            "worker_desktop.sku_matrix.load_settings",
            return_value=worker_desktop.sku_matrix.default_settings(),
        )
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        env_patch = patch(
            "worker_ui.load_env_config",
            return_value={
                "base_url": "",
                "upload_url": "",
                "keyword": "",
                "username": "",
                "password": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.controller = worker_ui.WorkerController()
        self.controller._state = "results"
        self.controller._results = [
            {"code": 101, "title": "First", "price": 100, "moq": 2},
            {"code": 202, "title": "Second", "price": 200, "moq": 3},
        ]
        try:
            self.window = worker_desktop.WorkerDesktopWindow(self.controller)
        except tk.TclError as error:
            self.skipTest(f"Tk desktop display is unavailable: {error}")
        self.addCleanup(self._close_window)
        self.window._refresh()

    def _close_window(self) -> None:
        if self.window.winfo_exists():
            self.window._close()

    def test_tkinter_shell_uses_bootstrap_theme_and_separate_pages(self) -> None:
        self.assertEqual(self.window.style.theme.name, "flatly")
        self.assertEqual(self.window.workspace_tabs.index("end"), 3)
        self.assertEqual(set(self.window._page_frames), {"workflow", "settings", "activity"})
        self.assertEqual(
            set(self.window.nav_buttons),
            {"workflow", "settings", "activity"},
        )

    def test_selection_and_fetch_limits_enable_only_valid_fetch(self) -> None:
        self.window.fetch_number.set(1)
        self.window.create_number.set(1)
        self.window._select_available("results")
        self.window._update_buttons()

        self.assertEqual(self.window._selected_codes("results"), ["101"])
        self.assertEqual(str(self.window.fetch_button.cget("state")), "normal")

        self.window._selected["results"] = {"101", "202"}
        self.window._update_buttons()

        self.assertEqual(str(self.window.fetch_button.cget("state")), "disabled")

    def test_filter_does_not_discard_hidden_selection(self) -> None:
        self.window._selected["results"] = {"101"}
        self.window._filters["results"].set("Second")
        self.window._render_table("results")

        self.assertEqual(self.window._selected_codes("results"), ["101"])
        self.assertEqual(self.window._tables["results"].get_children(), ("202",))

    def test_progress_and_summary_reflect_controller_values(self) -> None:
        self.controller._progress = {
            "phase": "upload",
            "current": 2,
            "total": 5,
            "message": "Checking CN2BD SKU: PRD-2",
        }
        self.controller._upload_outcomes = {"101": "created", "202": "failed"}

        self.window._refresh()

        self.assertEqual(float(self.window.progress_bar.cget("maximum")), 5.0)
        self.assertEqual(float(self.window.progress_bar.cget("value")), 2.0)
        self.assertEqual(self.window._progress_text.get(), "Checking CN2BD SKU: PRD-2")
        self.assertEqual(self.window._uploaded_text.get(), "1")
        self.assertEqual(self.window._failed_text.get(), "1")

    def test_skybuy_search_runs_off_the_tk_event_thread(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def delayed_search(_base_url: str, _keyword: str) -> list[dict[str, str]]:
            entered.set()
            release.wait(timeout=2)
            return []

        with patch.object(self.controller, "search", side_effect=delayed_search):
            started = time.monotonic()
            self.window._search()
            elapsed = time.monotonic() - started
            self.assertTrue(entered.wait(timeout=1))
            self.assertLess(elapsed, 0.2)
            self.assertTrue(self.window._searching)
            release.set()

            deadline = time.monotonic() + 1
            while self.window._searching and time.monotonic() < deadline:
                self.window._refresh()
                time.sleep(0.01)

        self.assertFalse(self.window._searching)

    def test_sku_settings_collect_shop_start_and_matrix_values(self) -> None:
        self.window.sku_shop_code.set("ABC")
        self.window.sku_start_values["product"].set(19)
        self.window._matrix_tables["categories"].insert(
            "", "end", values=("Shoes", 1)
        )
        self.window._matrix_tables["brands"].insert("", "end", values=("Nike", 2))

        settings = self.window._collect_sku_settings()

        self.assertEqual(settings["shop_code"], "ABC")
        self.assertEqual(settings["starts"]["product"], 19)
        self.assertEqual(settings["categories"], [{"name": "Shoes", "id": 1}])
        self.assertEqual(settings["brands"], [{"name": "Nike", "id": 2}])

    def test_upload_is_blocked_until_invalid_sku_settings_are_saved(self) -> None:
        self.window._sku_settings_error = "invalid saved matrix"
        with (
            patch.object(self.controller, "start_upload") as start_upload,
            patch.object(self.window, "_show_message") as show_message,
        ):
            self.window._start_upload(["101"])

        start_upload.assert_not_called()
        show_message.assert_called_once()
        self.assertIn("save a valid SKU matrix", show_message.call_args.args[0])

    def test_start_upload_marks_selected_queue_status_pending(self) -> None:
        self.controller._state = "fetched"
        self.controller._fetch_number = 2
        self.controller._fetched_rows = {
            "101": (
                {"code": 101, "title": "First"},
                {
                    "SKU": "PRD-101",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        self.window._upload_queue = {
            "101": {"code": "101", "title": "First", "upload_status": "failed"}
        }
        self.window._selected["queue"] = {"101"}
        self.window.username.set("owner@example.com")
        self.window.password.set("secret-pass")
        with patch.object(self.controller, "start_upload", return_value=1234):
            self.window._start_upload(["101"])

        self.assertEqual(self.window._upload_queue["101"]["upload_status"], "pending")
        self.assertEqual(self.window.username.get(), "owner@example.com")
        self.assertEqual(self.window.password.get(), "secret-pass")

    def test_terminal_failure_keeps_queue_entry_available_for_retry(self) -> None:
        self.controller._state = "failed"
        self.controller._return_code = 1
        self.controller._upload_outcomes = {"101": "failed"}
        self.controller._progress = {
            "phase": "upload",
            "current": 1,
            "total": 1,
            "message": "Upload finished with errors.",
        }
        self.window._upload_queue = {
            "101": {"code": "101", "title": "Old fetched product"}
        }

        self.window._refresh()

        self.assertEqual(len(self.window._upload_queue), 1)
        self.assertEqual(
            self.window._upload_queue["101"]["upload_status"], "failed"
        )
        self.assertEqual(self.window._tables["queue"].get_children(), ("101",))
        self.assertIn("remain queued for retry", self.window._message_text.get())

    def test_queue_cannot_be_cleared_during_upload(self) -> None:
        self.controller._state = "running"
        self.window._upload_queue = {
            "101": {"code": "101", "title": "Product"}
        }

        self.window._refresh()

        self.assertEqual(str(self.window.clear_queue_button.cget("state")), "disabled")

    def test_search_failure_message_is_not_misreported_as_upload_failure(self) -> None:
        self.controller._state = "failed"
        self.controller._progress = {
            "phase": "search",
            "current": 0,
            "total": 0,
            "message": "Search failed: source unavailable",
        }

        self.window._refresh()

        self.assertEqual(
            self.window._message_text.get(),
            "Search failed: source unavailable",
        )

    def test_reset_clears_workflow_tables_and_preserves_logs(self) -> None:
        with (
            patch("worker_desktop.messagebox.askyesno", return_value=True),
            patch.object(self.controller, "reset_tables") as reset,
        ):
            self.window._reset_tables()

        reset.assert_called_once()
        self.assertEqual(self.window._upload_queue, {})

    def test_thumbnail_requests_are_limited_to_expected_https_host(self) -> None:
        self.assertTrue(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://cbu01.alicdn.com/img/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "http://cbu01.alicdn.com/img/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://example.com/img/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://user@cbu01.alicdn.com/img/product.jpg"
            )
        )

    def test_search_recovers_from_unexpected_exception_and_preserves_queue(self) -> None:
        self.window._upload_queue = {"101": {"code": "101", "title": "Queued"}}
        self.window._selected["queue"] = {"101"}
        with patch.object(
            self.controller, "search", side_effect=RuntimeError("unexpected crash")
        ):
            self.window._search()
            deadline = time.monotonic() + 1
            while self.window._searching and time.monotonic() < deadline:
                self.window._refresh()
                time.sleep(0.01)

        self.assertFalse(self.window._searching)
        self.assertEqual(set(self.window._upload_queue), {"101"})
        self.assertEqual(self.window._selected["queue"], {"101"})
        self.assertIn("unexpected crash", self.window._message_text.get())

    def test_refresh_survives_callback_exception_and_reschedules_poll(self) -> None:
        def boom() -> None:
            raise RuntimeError("callback blew up")

        self.window._ui_callbacks.put(boom)
        self.window._refresh()

        self.assertIsNotNone(self.window._poll_job)
        self.assertIn("callback blew up", self.window._message_text.get())

    def test_load_and_save_env_config_round_trip(self) -> None:
        loaded = {
            "base_url": "https://skybuybd.com",
            "upload_url": "https://cn2bd.com/owner",
            "keyword": "boots",
            "username": "user@example.com",
            "password": "pw",
        }
        with patch("worker_ui.load_env_config", return_value=loaded):
            self.window._load_env_config(show_message=True)
        self.assertEqual(self.window.keyword.get(), "boots")
        self.assertEqual(self.window.username.get(), "user@example.com")
        self.assertEqual(self.window.password.get(), "pw")

        with patch("worker_ui.save_env_config") as save_mock:
            self.window._save_env_config()
        save_mock.assert_called_once_with(loaded)
        self.assertIn("Saved configuration to .env", self.window._message_text.get())

    def test_load_env_config_clears_missing_credentials(self) -> None:
        self.window.username.set("old@example.com")
        self.window.password.set("oldpw")
        with patch(
            "worker_ui.load_env_config",
            return_value={
                "base_url": "",
                "upload_url": "",
                "keyword": "",
                "username": "",
                "password": "",
            },
        ):
            self.window._load_env_config(show_message=True)
        self.assertEqual(self.window.username.get(), "")
        self.assertEqual(self.window.password.get(), "")


if __name__ == "__main__":
    unittest.main()
