import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import worker_desktop
import worker_ui


class WorkerDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.controller = worker_ui.WorkerController()
        self.controller._state = "results"
        self.controller._results = [
            {"code": 101, "title": "First", "price": 100, "moq": 2},
            {"code": 202, "title": "Second", "price": 200, "moq": 3},
        ]
        self.window = worker_desktop.WorkerDesktopWindow(self.controller)
        self.window.fetch_number.setValue(1)
        self.window._populate_table(
            self.window.results_table,
            self.controller.results(),
            fetched=False,
        )

    def tearDown(self) -> None:
        self.window.close()

    def test_native_window_displays_products_and_enforces_fetch_limit(self) -> None:
        table = self.window.results_table
        self.assertEqual(table.rowCount(), 2)

        self.window._select_first(table, 2)
        self.window._update_buttons()
        self.assertEqual(
            self.window._selected_codes(table),
            ["101", "202"],
        )
        self.assertFalse(self.window.fetch_button.isEnabled())

        self.window._select_first(table, 1)
        self.window._update_buttons()
        self.assertEqual(self.window._selected_codes(table), ["101"])
        self.assertTrue(self.window.fetch_button.isEnabled())
        self.assertEqual(self.window.create_number.value(), 1)

    def test_native_tables_use_checkboxes_and_can_clear_selection(self) -> None:
        table = self.window.results_table
        self.assertEqual(table.columnCount(), 5)
        self.window._select_first(table, 1)
        self.assertEqual(self.window._selected_codes(table), ["101"])

        self.window._clear_table_selection(table)

        self.assertEqual(self.window._selected_codes(table), [])

    def test_native_tabs_paginate_filter_and_preserve_selection(self) -> None:
        products = [
            {
                "code": str(index),
                "title": f"Product {index}",
                "price": str(index * 10),
                "moq": 2,
            }
            for index in range(31)
        ]
        self.window._populate_table(
            self.window.results_table,
            products,
            fetched=False,
        )

        self.assertEqual(self.window.workspace_tabs.count(), 3)
        self.assertEqual(
            self.window._table_views["results"]["page_label"].text(),
            "1–10 of 31",
        )
        self.assertTrue(self.window.results_table.isRowHidden(10))

        self.window._change_page("results", 1)

        self.assertEqual(
            self.window._table_views["results"]["page_label"].text(),
            "11–20 of 31",
        )
        self.assertFalse(self.window.results_table.isRowHidden(10))
        self.window.results_table.item(10, 0).setCheckState(
            worker_desktop.Qt.CheckState.Checked
        )
        self.window.workspace_tabs.setCurrentIndex(1)
        self.window.workspace_tabs.setCurrentIndex(0)
        self.assertEqual(
            self.window._selected_codes(self.window.results_table),
            ["10"],
        )

        self.window._table_views["results"]["filter"].setText("Product 22")

        self.assertEqual(
            self.window._table_views["results"]["page_label"].text(),
            "1–1 of 1",
        )
        self.assertFalse(self.window.results_table.isRowHidden(22))
        self.assertEqual(
            self.window._selected_codes(self.window.results_table),
            ["10"],
        )

    def test_native_progress_bar_displays_worker_progress(self) -> None:
        self.controller._progress = {
            "phase": "upload",
            "current": 2,
            "total": 5,
            "message": "Checking CN2BD SKU: PRD-2",
        }

        self.window._refresh()

        self.assertEqual(self.window.progress_bar.maximum(), 5)
        self.assertEqual(self.window.progress_bar.value(), 2)
        self.assertEqual(
            self.window.progress_label.text(),
            "Checking CN2BD SKU: PRD-2",
        )

    def test_native_sidebar_navigates_workflow_settings_and_activity(self) -> None:
        self.assertEqual(self.window.sidebar.count(), 3)
        self.assertEqual(self.window.main_pages.currentIndex(), 0)

        self.window.sidebar.setCurrentRow(1)
        self.assertEqual(self.window.main_pages.currentIndex(), 1)

        self.window.sidebar.setCurrentRow(2)
        self.assertEqual(self.window.main_pages.currentIndex(), 2)
        self.assertFalse(self.window.logs.isHidden())

        self.window.sidebar.setCurrentRow(0)
        self.assertEqual(self.window.main_pages.currentIndex(), 0)

    def test_sku_settings_edit_shop_starts_and_category_brand_matrices(self) -> None:
        self.window.sku_shop_code.setText("ABC")
        self.window.sku_start_values["product"].setValue(19)
        for table, name, number in (
            (self.window.sku_category_table, "Shoes", 1),
            (self.window.sku_brand_table, "Nike", 2),
        ):
            table.setRowCount(1)
            table.setItem(0, 0, worker_desktop.QTableWidgetItem(name))
            table.setItem(0, 1, worker_desktop.QTableWidgetItem(str(number)))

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

    def test_terminal_upload_keeps_failed_queue_for_retry(self) -> None:
        self.controller._state = "failed"
        self.controller._return_code = 1
        self.controller._started_at = 123.0
        self.controller._upload_outcomes = {"101": "failed"}
        self.controller._results = []
        self.controller._fetched_rows = {}
        self.controller._progress = {
            "phase": "upload",
            "current": 1,
            "total": 3,
            "message": "Upload finished with errors.",
        }
        self.window._upload_queue = {
            "101": {
                "code": "101",
                "title": "Old fetched product",
                "price": "100",
            }
        }
        self.window._render_upload_queue()
        self.assertEqual(self.window.upload_queue_table.rowCount(), 1)

        self.window._refresh()

        self.assertEqual(self.window.upload_queue_table.rowCount(), 1)
        self.assertEqual(self.window.results_table.rowCount(), 0)
        self.assertEqual(self.window.fetched_table.rowCount(), 0)
        self.assertEqual(
            self.window._upload_queue["101"]["upload_status"],
            "failed",
        )
        self.assertTrue(self.window.retry_button.isEnabled())
        self.assertIn("remain queued for retry", self.window.message_label.text())

    def test_reset_tables_clears_all_native_tables(self) -> None:
        with patch(
            "worker_desktop.QMessageBox.question",
            return_value=worker_desktop.QMessageBox.StandardButton.Yes,
        ):
            self.window._reset_tables()

        self.assertEqual(self.window.results_table.rowCount(), 0)
        self.assertEqual(self.window.fetched_table.rowCount(), 0)
        self.assertEqual(self.window.upload_queue_table.rowCount(), 0)
        self.assertEqual(self.controller.status()["state"], "idle")

    def test_thumbnail_requests_are_limited_to_expected_https_hosts(self) -> None:
        self.assertTrue(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://cbu01.alicdn.com/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "http://cbu01.alicdn.com/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://example.com/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://user@cbu01.alicdn.com/product.jpg"
            )
        )
        self.assertFalse(
            worker_desktop.WorkerDesktopWindow._is_allowed_image_url(
                "https://cbu01.alicdn.com:8443/product.jpg"
            )
        )

    def test_move_to_upload_queue_and_password_field_are_native(self) -> None:
        self.controller._state = "fetched"
        self.controller._fetch_number = 2
        product = {"code": 101, "title": "First", "price": 100, "moq": 2}
        row = {
            "SKU": "PRD-101",
            "Product Name": "First",
            "Price": "100",
            "Category": "sneakers",
            "Images": "[]",
            "Specifications": "{}",
            "Variants": "[]",
        }
        self.controller._fetched_rows = {"101": (product, row)}
        self.window.fetch_number.setValue(2)
        previews = self.controller.fetched_previews()
        self.window._populate_table(
            self.window.fetched_table,
            previews,
            fetched=True,
        )
        self.window._select_first(self.window.fetched_table, 1)
        self.window._add_selected_to_queue()

        self.assertEqual(self.window.upload_queue_table.rowCount(), 1)
        self.assertEqual(
            self.window._selected_codes(self.window.upload_queue_table),
            ["101"],
        )
        self.window._update_buttons()
        self.assertTrue(self.window.upload_button.isEnabled())
        self.assertEqual(
            self.window.password.echoMode(),
            self.window.password.EchoMode.Password,
        )


if __name__ == "__main__":
    unittest.main()
