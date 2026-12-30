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
        history_patch = patch("worker_ui.load_uploaded_history", return_value={})
        history_patch.start()
        self.addCleanup(history_patch.stop)
        mapping_patch = patch(
            "worker_desktop.field_mapping.load_mapping",
            return_value=worker_desktop.field_mapping.default_mapping(),
        )
        mapping_patch.start()
        self.addCleanup(mapping_patch.stop)
        theme_patch = patch("worker_desktop._load_theme_pref", return_value="light")
        theme_patch.start()
        self.addCleanup(theme_patch.stop)
        save_theme_patch = patch("worker_desktop._save_theme_pref")
        save_theme_patch.start()
        self.addCleanup(save_theme_patch.stop)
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
        try:
            worker_desktop.ttk.Style.instance = None
        except AttributeError:
            pass

    def test_tkinter_shell_uses_bootstrap_theme_and_separate_pages(self) -> None:
        self.assertEqual(self.window.style.theme.name, "flatly")
        self.assertEqual(self.window.workspace_tabs.index("end"), 4)
        self.assertEqual(
            set(self.window._page_frames),
            {"workflow", "mapping", "settings", "activity"},
        )
        self.assertEqual(
            set(self.window.nav_buttons),
            {"workflow", "mapping", "settings", "activity"},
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
        self.assertIn("Connection settings saved.", self.window._message_text.get())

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

    def test_save_env_config_creates_updates_and_falls_back_on_readonly(self) -> None:
        import os
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root_env = Path(tmp) / "app" / ".env"
            user_env = Path(tmp) / "home" / ".config" / "cn2bd-worker" / ".env"
            # 1. Creates missing .env with 0o600 permissions.
            self.assertFalse(root_env.exists())
            with (
                patch.object(worker_ui, "ENV_PATH", root_env),
                patch.object(worker_ui, "USER_ENV_PATH", user_env),
            ):
                saved_path = worker_ui.save_env_config(
                    {
                        "base_url": "https://skybuybd.com",
                        "upload_url": "https://cn2bd.com/owner",
                        "keyword": "shoes",
                        "username": "u@example.com",
                        "password": "pw1",
                    }
                )
                self.assertEqual(saved_path, root_env)
                self.assertTrue(root_env.exists())
                self.assertEqual(os.stat(root_env).st_mode & 0o777, 0o600)
                # 2. Updates existing values in place.
                worker_ui.save_env_config({"keyword": "boots", "password": "pw2"})
                content = root_env.read_text(encoding="utf-8")
                self.assertIn("skybuy_keyword=boots", content)
                self.assertIn("cn2bd_user_password=pw2", content)
                self.assertIn("cn2bd_user_email=u@example.com", content)

            # 3. Falls back to USER_ENV_PATH when app install dir is read-only.
            with (
                patch.object(worker_ui, "ENV_PATH", Path(tmp) / "readonly" / ".env"),
                patch.object(worker_ui, "USER_ENV_PATH", user_env),
                patch.object(
                    worker_ui,
                    "_atomic_write_env",
                    side_effect=[PermissionError("read-only"), user_env],
                ),
            ):
                target = worker_ui.save_env_config({"keyword": "hats"})
                self.assertEqual(target, user_env)

    def test_original_sku_mode_toggles_controls_and_allows_upload_with_matrix_error(self) -> None:
        self.window._sku_settings_error = "broken matrix"
        self.window.sku_mode.set("original")
        self.window._update_sku_mode_ui()
        self.assertEqual(str(self.window.shop_code_entry.cget("state")), "disabled")
        collected = self.window._collect_sku_settings()
        self.assertEqual(collected["sku_mode"], "original")

        with patch.object(self.controller, "start_upload", return_value=1234) as start_upload:
            self.window._start_upload(["101"])
        start_upload.assert_called_once()
        self.assertEqual(start_upload.call_args.kwargs["sku_settings"]["sku_mode"], "original")

    def test_summary_counters_reduce_remaining_and_show_reasons_and_sl(self) -> None:
        self.window._upload_queue = {
            "101": {"code": "101", "title": "First", "price": "100", "moq": "1"},
            "202": {"code": "202", "title": "Second", "price": "200", "moq": "1"},
            "303": {"code": "303", "title": "Third", "price": "300", "moq": "1"},
        }
        self.controller._upload_outcomes = {"101": "created", "202": "failed", "303": "running"}
        self.controller._upload_reasons = {
            "101": "Uploaded successfully",
            "202": "SyncError: Category dropdown timed out",
        }
        self.window._refresh()

        self.assertEqual(self.window._processed_text.get(), "2")
        self.assertEqual(self.window._uploaded_text.get(), "1")
        self.assertEqual(self.window._failed_text.get(), "1")
        self.assertEqual(self.window._skipped_text.get(), "0")
        self.assertEqual(self.window._queued_text.get(), "1")

        row2 = self.window._tables["queue"].item("202", "values")
        self.assertEqual(row2[0], "2")
        self.assertIn("Category dropdown timed out", row2[-1])

    def test_bulk_selection_and_connection_collapse_toggle(self) -> None:
        self.window._upload_queue = {
            "101": {"code": "101", "title": "First"},
            "202": {"code": "202", "title": "Second"},
        }
        self.controller._upload_outcomes = {"101": "created", "202": "failed"}
        self.window._refresh()

        self.window._select_failed_in_queue()
        self.assertEqual(self.window._selected_codes("queue"), ["202"])
        self.window._invert_selection("queue")
        self.assertEqual(self.window._selected_codes("queue"), ["101"])
        self.window._remove_done_from_queue()
        self.assertEqual(list(self.window._upload_queue), ["202"])
        self.window._remove_failed_from_queue()
        self.assertEqual(list(self.window._upload_queue), [])

        self.window._toggle_connection_panel()
        self.assertFalse(self.window._connection_expanded.get())
        self.assertIn("▸", self.window._connection_toggle_btn.cget("text"))
        self.window._toggle_connection_panel()
        self.assertTrue(self.window._connection_expanded.get())
        self.assertIn("▾", self.window._connection_toggle_btn.cget("text"))
        # Sidebar drawer toggles cleanly like VS Code
        self.window._toggle_sidebar()
        self.assertFalse(self.window._sidebar_visible.get())
        self.window._toggle_sidebar()
        self.assertTrue(self.window._sidebar_visible.get())

    def test_theme_toggle_switches_light_and_dark_mode(self) -> None:
        self.assertEqual(self.window._theme_name, "light")
        self.window._toggle_theme()
        self.assertEqual(self.window._theme_name, "dark")
        self.assertEqual(self.window.style.theme.name, "darkly")
        self.window._toggle_theme()
        self.assertEqual(self.window._theme_name, "light")
        self.assertEqual(self.window.style.theme.name, "flatly")

    def test_continuous_progress_and_realtime_logs_update_on_retry(self) -> None:
        self.controller._state = "running"
        self.controller._progress = {
            "phase": "upload",
            "current": 1,
            "total": 4,
            "message": "Uploaded product image 3/5 for SKY-1.",
        }
        self.controller._append_log("Checking CN2BD SKU: SKY-1")
        self.controller._append_log("Warning: variant prices skipped")
        self.controller._append_log("Uploaded product image 3/5 for SKY-1.")
        self.window._refresh()

        self.assertGreater(float(self.window.progress_bar.cget("value")), 1.5)
        self.assertGreater(float(self.window.sub_progress_bar.cget("value")), 60.0)
        self.assertIn("warning", str(self.window.sub_progress_bar.cget("style")).casefold())
        self.assertIn("Uploaded product image 3/5", self.window.logs.get("1.0", "end"))

    def test_start_upload_prompts_for_previously_uploaded_products(self) -> None:
        self.window._uploaded_history = {"101": {"sku": "SKY-101", "status": "created"}}
        self.window._upload_queue = {
            "101": {"code": "101", "title": "Old"},
            "202": {"code": "202", "title": "New"},
        }
        self.controller._state = "fetched"
        with (
            patch("worker_desktop.messagebox.askyesno", return_value=False) as prompt,
            patch.object(self.controller, "start_upload", return_value=1234) as start_upload,
        ):
            self.window._start_upload(["101", "202"])
        prompt.assert_called_once()
        start_upload.assert_called_once()
        self.assertEqual(start_upload.call_args.args[0], ["202"])

        with (
            patch("worker_desktop.messagebox.askyesno", return_value=True) as prompt,
            patch.object(self.controller, "start_upload", return_value=1234) as start_upload,
        ):
            self.window._start_upload(["101", "202"])
        prompt.assert_called_once()
        self.assertEqual(start_upload.call_args.args[0], ["101", "202"])

    def test_multi_batch_fetch_and_pipeline_queue_stay_enabled_after_done_or_running(self) -> None:
        # After batch 1 completes, user can select & fetch more from results without re-searching.
        self.controller._state = "completed"
        self.window._items["results"] = [
            {"code": "101", "title": "First"},
            {"code": "202", "title": "Second"},
        ]
        self.window._items["fetched"] = [{"code": "101", "title": "First"}]
        self.window._selected["results"] = {"202"}
        self.window._selected["fetched"] = {"101"}
        self.window._upload_queue = {"999": {"code": "999", "title": "Done"}}
        self.controller._upload_outcomes = {"999": "created"}
        self.window.create_number.set(1)
        self.window._update_buttons()

        self.assertEqual(str(self.window.fetch_button.cget("state")), "normal")
        self.assertEqual(str(self.window.add_queue_button.cget("state")), "normal")

        # Even while an upload is actively running, user can still add fetched items to pipeline!
        self.controller._state = "running"
        self.window._update_buttons()
        self.assertEqual(str(self.window.add_queue_button.cget("state")), "normal")

    def test_fetch_selected_allows_next_batch_and_merges_fetched_rows(self) -> None:
        self.controller._state = "completed"
        self.controller._results = [
            {"code": "101", "title": "First"},
            {"code": "202", "title": "Second"},
        ]
        self.controller._fetched_rows = {"101": ({"code": "101"}, {"SKU": "PRD-101"})}
        with patch.object(self.controller, "_fetch_thread") as thread_mock:
            self.controller.fetch_selected(["202"], 1, "https://cn2bd.com/owner")
            thread_mock.assert_called_once()
        # Existing fetched row is preserved while next batch starts!
        self.assertIn("101", self.controller._fetched_rows)
        self.assertEqual(self.controller._state, "fetching")

    def test_add_to_queue_ignores_already_queued_history_items_and_formats_names(self) -> None:
        self.window._uploaded_history = {
            "101": {
                "sku": "PRD-101",
                "title": "Dragonfly Soft Leather Shoe",
                "status": "created",
                "uploaded_at": "2026-12-30 11:47:30",
            },
            "202": {
                "sku": "PRD-202",
                "title": "Business Casual Loafer",
                "status": "skipped",
                "uploaded_at": "2026-12-30 11:42:18",
            },
        }
        self.window._upload_queue = {"101": {"code": "101", "title": "Dragonfly Soft Leather Shoe"}}
        self.window._items["fetched"] = [
            {"code": "101", "title": "Dragonfly Soft Leather Shoe"},
            {"code": "303", "title": "Brand New Sneaker"},
        ]
        self.window._selected["fetched"] = {"101", "303"}
        with (
            patch.object(
                self.controller,
                "fetched_previews",
                return_value=[
                    {"code": "101", "title": "Dragonfly Soft Leather Shoe"},
                    {"code": "303", "title": "Brand New Sneaker"},
                ],
            ),
            patch("worker_desktop.messagebox.askyesno") as prompt,
        ):
            self.window._add_selected_to_queue()
        # 101 is already queued and 303 is brand new -> NO false history popup!
        prompt.assert_not_called()
        self.assertIn("303", self.window._upload_queue)
        self.assertIn("skipped 1 already queued", self.window._message_text.get())

        # Readable list clearly separates Uploaded vs Exists on CN2BD with titles.
        formatted = self.window._format_history_product_list(["101", "202"])
        self.assertIn("1. [Uploaded] PRD-101 — Dragonfly Soft Leather Shoe (2026-12-30 11:47)", formatted)
        self.assertIn("2. [Exists on CN2BD] PRD-202 — Business Casual Loafer (2026-12-30 11:42)", formatted)

    def test_field_mapping_defaults_toggle_and_upload_forwarding(self) -> None:
        defaults = self.window._collect_field_mapping()
        self.assertEqual(defaults["shop_name"], "China")
        self.assertEqual(defaults["shop_code"], "SKY")
        self.assertTrue(defaults["auto_create_shop"])
        self.assertTrue(defaults["exclude_internal_specs"])
        self.assertFalse(defaults["include_seller_in_specs"])
        self.assertFalse(defaults["include_seller_ratings_in_specs"])

        # Select & toggle a connection row, change transform, and add a one-to-many link.
        self.window._mapping_table.selection_set("Barcode=>form.barcode")
        self.window._on_mapping_row_selected()
        self.window._mapping_row_enabled.set(False)
        self.window._mapping_row_transform.set("text")
        self.window._apply_mapping_row()
        self.window.add_field_connection("Product Name", "form.meta_title", transform="text")

        updated = self.window._collect_field_mapping()
        self.assertFalse(updated["fields"]["form.barcode"]["enabled"])
        self.assertTrue(
            any(
                c["source"] == "Product Name" and c["destination"] == "form.meta_title" and c["transform"] == "text"
                for c in updated["connections"]
            )
        )

        # Verify _start_upload forwards the collected field_mapping to controller.
        self.window.map_shop_name.set("Factory Direct")
        self.window.map_shop_code.set("FD01")
        self.window._upload_queue = {"101": {"code": "101", "title": "First"}}
        self.controller._state = "fetched"
        with patch.object(self.controller, "start_upload", return_value=1234) as start_upload:
            self.window._start_upload(["101"])
        passed = start_upload.call_args.kwargs["field_mapping"]
        self.assertEqual(passed["shop_name"], "Factory Direct")
        self.assertEqual(passed["shop_code"], "FD01")
        self.assertFalse(passed["fields"]["form.barcode"]["enabled"])
        self.assertTrue(any(c["destination"] == "form.meta_title" and c["source"] == "Product Name" for c in passed["connections"]))

    def test_step_cubes_eta_and_stall_diagnostics(self) -> None:
        self.controller._state = "running"
        self.controller._started_at = time.time() - 20.0
        self.controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 2,
            "message": "Uploaded product image 3/5 for PRD-999.",
        }
        self.controller._append_log("Checking CN2BD SKU: PRD-999")
        self.controller._append_log("Using existing CN2BD shop: China (SKY).")
        self.controller._append_log("Info: Syncing 340 variant(s) via Livewire for PRD-999...")
        self.controller._append_log("Warning: CN2BD has no supported variant price field")
        self.controller._append_log("Uploaded product image 3/5 for PRD-999.")
        self.window._refresh()

        self.assertEqual(self.window._cube_states[0], "success")
        self.assertEqual(self.window._cube_states[1], "success")
        self.assertEqual(self.window._cube_states[6], "warning")
        self.assertEqual(self.window._sub_step_label.get(), "Step 8/9")
        self.assertEqual(self.window._sub_task_text.get(), "Img 3/5")
        self.assertTrue(self.window._eta_text.get().startswith("ETA "))
        self.assertIsNotNone(self.window._step_cube_canvas)
        self.assertEqual(len(self.window._step_cube_canvas.find_all()), 9)

        # Simulate a 20s stall on step 8 -> emits verbose developer diagnostic once.
        self.window._last_activity_at = time.monotonic() - 20.0
        self.window._stall_warned_level = 0
        self.window._refresh()
        log_text = self.window.logs.get("1.0", "end")
        self.assertIn("[STALL 20s] PRD-999 stuck at Step 8/9 (Img)", log_text)
        self.assertIn("Waiting 20s on Img", self.window._sub_progress_text.get())


if __name__ == "__main__":
    unittest.main()
