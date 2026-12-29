import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import worker_ui


class WorkerUiTests(unittest.TestCase):
    def test_base_url_must_be_supported_skybuy_host(self) -> None:
        self.assertEqual(
            worker_ui.validate_base_url("https://skybuybd.com/"),
            "https://skybuybd.com",
        )
        with self.assertRaisesRegex(ValueError, "https://skybuybd.com"):
            worker_ui.validate_base_url("https://example.com")

    def test_thumbnail_url_is_limited_to_product_cdn_images(self) -> None:
        image_url = "https://cbu01.alicdn.com/img/ibank/product.jpg"
        self.assertEqual(worker_ui.validate_thumbnail_url(image_url), image_url)
        for invalid_url in (
            "http://cbu01.alicdn.com/img/ibank/product.jpg",
            "https://example.com/img/ibank/product.jpg",
            "https://cbu01.alicdn.com/products/product.jpg",
        ):
            with self.subTest(url=invalid_url):
                with self.assertRaises(ValueError):
                    worker_ui.validate_thumbnail_url(invalid_url)

    def test_thumbnail_fetch_requires_a_safe_image_response(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = (
            "https://cbu01.alicdn.com/img/ibank/product.jpg"
        )
        response.headers.get_content_type.return_value = "image/svg+xml"
        response.headers.get.return_value = "12"
        response.read.return_value = b"<svg></svg>"
        opener = MagicMock()
        opener.open.return_value = response

        with patch("worker_ui.urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "did not return an image"):
                worker_ui.fetch_thumbnail(response.geturl.return_value)

    def test_search_keyword_is_required(self) -> None:
        with self.assertRaisesRegex(ValueError, "keyword"):
            worker_ui.WorkerController().search("https://skybuybd.com", " ")

    def test_search_limit_and_create_limit_cannot_exceed_fetch_limit(self) -> None:
        self.assertEqual(worker_ui.parse_limit("3", "Fetch number", 40), 3)
        with self.assertRaisesRegex(ValueError, "cannot exceed 3"):
            worker_ui.parse_limit("4", "Create number", 3)

    def test_only_selected_search_products_are_fetched(self) -> None:
        products = [
            {"code": 1, "title": "First", "price": 100, "moq": 2},
            {"code": 2, "title": "Second", "price": 200, "moq": 3},
            {"code": 3, "title": "Third", "price": 300, "moq": 4},
        ]
        details = {
            "images": ["https://images.example/main.jpg"],
            "specifications": {"Material": "Mesh"},
            "variants": [{"size": "42"}],
        }
        row = {
            "SKU": "PRD-2",
            "Product Name": "Second",
            "Price": "BDT 200.00",
            "Category": "sneakers",
            "Images": json.dumps(details["images"]),
            "Specifications": json.dumps(details["specifications"]),
            "Variants": json.dumps(details["variants"]),
        }
        controller = worker_ui.WorkerController()
        with (
            patch("worker_ui.scraper.fetch_products", return_value=products),
            patch(
                "worker_ui.scraper.fetch_product_details", return_value=details
            ) as fetch_details,
            patch(
                "worker_ui.sync_cn2bd.build_rows_from_products",
                return_value=[row],
            ),
        ):
            results = controller.search("https://skybuybd.com", "sneakers")
            self.assertEqual(len(results), 3)
            controller.fetch_selected(
                ["2"], 1, "https://cn2bd.com/owner"
            )
            deadline = time.monotonic() + 3
            while controller.status()["state"] == "fetching" and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertEqual(controller.status()["state"], "fetched")
        fetch_details.assert_called_once_with(products[1], worker_ui.REQUEST_TIMEOUT)
        fetched = controller.fetched_previews()
        self.assertEqual(len(fetched), 1)
        self.assertEqual(fetched[0]["code"], "2")
        self.assertEqual(fetched[0]["title"], "Second")
        self.assertEqual(fetched[0]["price"], "200")
        self.assertEqual(fetched[0]["moq"], "3")
        self.assertEqual(fetched[0]["specification_count"], 1)
        self.assertEqual(controller.status()["progress"]["current"], 1)
        self.assertEqual(controller.status()["progress"]["total"], 1)

    def test_fetch_rejects_more_selected_products_than_fetch_number(self) -> None:
        controller = worker_ui.WorkerController()
        products = [{"code": 1}, {"code": 2}]
        with patch("worker_ui.scraper.fetch_products", return_value=products):
            controller.search("https://skybuybd.com", "sneakers")
        with self.assertRaisesRegex(ValueError, "cannot exceed the fetch number"):
            controller.fetch_selected(
                ["1", "2"], 1, "https://cn2bd.com/owner"
            )

    def test_fetch_keeps_successful_products_when_another_detail_fails(self) -> None:
        controller = worker_ui.WorkerController()
        products = [{"code": 1}, {"code": 2}]
        row = {
            "SKU": "PRD-1",
            "Product Name": "First",
            "Price": "BDT 100",
            "Category": "shoes",
            "Images": "[]",
            "Specifications": "{}",
            "Variants": "[]",
        }

        def fetch_details(product, _timeout):
            if product["code"] == 2:
                raise worker_ui.scraper.ScrapeError("detail endpoint unavailable")
            return {"description": "Complete description"}

        with (
            patch("worker_ui.scraper.fetch_products", return_value=products),
            patch("worker_ui.scraper.fetch_product_details", side_effect=fetch_details),
            patch(
                "worker_ui.sync_cn2bd.build_rows_from_products",
                return_value=[row],
            ),
            tempfile.TemporaryDirectory() as directory,
        ):
            error_log = Path(directory) / "worker_errors.log"
            with patch.object(worker_ui.sync_cn2bd, "ERROR_LOG_PATH", error_log):
                controller.search("https://skybuybd.com", "shoes")
                controller.fetch_selected(
                    ["1", "2"], 2, "https://cn2bd.com/owner"
                )
                deadline = time.monotonic() + 3
                while (
                    controller.status()["state"] == "fetching"
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                error_contents = error_log.read_text(encoding="utf-8")

        self.assertEqual(controller.status()["state"], "fetched")
        self.assertEqual(controller.status()["fetched_count"], 1)
        self.assertEqual(controller.fetched_previews()[0]["code"], "1")
        self.assertIn("detail endpoint unavailable", error_contents)

    def test_upload_rejects_create_count_greater_than_fetch_count(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "One",
                    "Price": "BDT 1.00",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        with self.assertRaisesRegex(ValueError, "cannot exceed the fetch number"):
            controller.start_upload(["1"], 2)

    def test_start_upload_passes_only_selected_rows_to_worker(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 2
        controller._fetched_rows = {
            str(code): (
                {"code": code},
                {
                    "SKU": f"PRD-{code}",
                    "Product Name": f"Product {code}",
                    "Price": "BDT 100.00",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
            for code in (1, 2)
        }
        process = MagicMock()
        process.pid = 1234
        process.stdout = []
        process.wait.return_value = 0
        captured_rows = []

        def fake_popen(command, **_kwargs):
            rows_path = command[command.index("--input-rows") + 1]
            with open(rows_path, encoding="utf-8") as file:
                captured_rows.extend(json.load(file))
            return process

        with patch("worker_ui.subprocess.Popen", side_effect=fake_popen) as popen:
            pid = controller.start_upload(["2"], 2)

        self.assertEqual(pid, 1234)
        self.assertEqual([row["SKU"] for row in captured_rows], ["PRD-2"])
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--max-products") + 1], "2")
        self.assertEqual(
            command[command.index("--owner-url") + 1],
            "https://cn2bd.com/owner",
        )

    def test_desktop_sku_settings_transform_rows_before_upload(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Runner",
                    "Price": "BDT 100.00",
                    "Category": "Shoes",
                    "Brand": "Nike",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": '[{"Color":"Blue"}]',
                },
            )
        }
        settings = worker_ui.sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 1}]
        settings["brands"] = [{"name": "Nike", "id": 2}]
        process = MagicMock()
        process.pid = 1236
        process.stdout = []
        process.wait.return_value = 0
        captured_rows = []

        def fake_popen(command, **_kwargs):
            rows_path = command[command.index("--input-rows") + 1]
            with open(rows_path, encoding="utf-8") as file:
                captured_rows.extend(json.load(file))
            return process

        with (
            patch("worker_ui.sku_matrix.save_settings") as save_settings,
            patch("worker_ui.subprocess.Popen", side_effect=fake_popen),
        ):
            controller.start_upload(["1"], 1, sku_settings=settings)

        self.assertEqual(captured_rows[0]["SKU"], "SKY-001002001000")
        self.assertEqual(
            json.loads(captured_rows[0]["Variants"])[0]["sku"],
            "SKY-001002001001",
        )
        self.assertEqual(
            controller._upload_sku_to_code["SKY-001002001000"],
            "1",
        )
        save_settings.assert_called_once()

    def test_retry_upload_rejects_products_already_created_or_skipped(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "failed"
        controller._fetch_number = 2
        controller._fetched_rows = {
            code: (
                {"code": int(code)},
                {
                    "SKU": f"PRD-{code}",
                    "Product Name": f"Product {code}",
                    "Price": "BDT 100",
                    "Category": "shoes",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
            for code in ("1", "2")
        }
        controller._upload_outcomes = {"1": "created", "2": "failed"}

        with self.assertRaisesRegex(ValueError, "cannot be uploaded again"):
            controller.start_upload(["1"], 2)

    def test_start_upload_marks_selected_outcomes_pending(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Product 1",
                    "Price": "BDT 100.00",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        process = MagicMock()
        process.pid = 1234
        process.stdout = []
        process.wait.return_value = 0

        with patch("worker_ui.subprocess.Popen", return_value=process):
            controller.start_upload(["1"], 1)

        self.assertEqual(controller.status()["upload_outcomes"], {"1": "pending"})

    def test_credentials_are_sent_through_stdin_not_worker_arguments(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Product 1",
                    "Price": "BDT 100.00",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }

        class FakeStdin:
            data = ""

            def write(self, value):
                self.data += value

            def flush(self):
                pass

            def close(self):
                pass

        process = MagicMock()
        process.pid = 1235
        process.stdout = []
        process.wait.return_value = 0
        process.stdin = FakeStdin()
        with patch("worker_ui.subprocess.Popen", return_value=process) as popen:
            controller.start_upload(
                ["1"],
                1,
                username="owner@example.com",
                password="not-in-argv",
            )

        command = popen.call_args.args[0]
        self.assertIn("--credentials-stdin", command)
        self.assertNotIn("owner@example.com", command)
        self.assertNotIn("not-in-argv", command)
        self.assertEqual(
            json.loads(process.stdin.data),
            {"username": "owner@example.com", "password": "not-in-argv"},
        )

    def test_reset_tables_clears_products_but_keeps_live_output(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._results = [{"code": 1, "title": "Product"}]
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Product",
                    "Price": "100",
                    "Category": "shoes",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        controller._append_log("Previous run output")

        controller.reset_tables()

        status = controller.status()
        self.assertEqual(status["state"], "idle")
        self.assertEqual(status["result_count"], 0)
        self.assertEqual(status["fetched_count"], 0)
        self.assertEqual(status["progress"]["message"], "Ready")
        self.assertEqual(
            [entry["line"] for entry in controller.logs_after(0)],
            ["Previous run output"],
        )

    def test_reset_tables_is_rejected_while_worker_is_busy(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        with self.assertRaisesRegex(ValueError, "current worker"):
            controller.reset_tables()

    def test_stop_requests_graceful_cancellation_of_current_product(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._process = MagicMock(pid=4321)
        controller._process.poll.return_value = None

        with patch("worker_ui.os.killpg") as killpg:
            message = controller.stop()

        self.assertIn("current product will finish first", message)
        self.assertEqual(controller.status()["state"], "stopping")
        killpg.assert_called_once_with(4321, worker_ui.signal.SIGINT)

    def test_upload_progress_counts_products_and_finishes_at_total(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._results = [{"code": 1, "title": "Product"}]
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Product",
                    "Price": "100",
                    "Category": "shoes",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 2,
            "message": "Starting upload worker",
        }

        class FakeProcess:
            stdout = [
                "Checking CN2BD SKU: PRD-1\n",
                "Checking CN2BD SKU: PRD-2\n",
                "Sync complete: created 2 product(s).\n",
            ]

            def wait(self):
                return 0

        controller._read_output(FakeProcess())

        status = controller.status()
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["progress"]["current"], 2)
        self.assertEqual(status["progress"]["total"], 2)
        self.assertIn("Upload complete", status["progress"]["message"])
        self.assertEqual(status["result_count"], 1)
        self.assertEqual(status["fetched_count"], 1)

    def test_failed_upload_retains_products_for_retry(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._results = [{"code": 1, "title": "Product"}]
        controller._fetched_rows = {"1": ({"code": 1}, {})}
        controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 1,
            "message": "Starting upload worker",
        }

        class FakeProcess:
            stdout = []

            def wait(self):
                return 1

        controller._read_output(FakeProcess())

        status = controller.status()
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["result_count"], 1)
        self.assertEqual(status["fetched_count"], 1)
        self.assertIn("Retry failed products", status["progress"]["message"])

    def test_upload_outcomes_are_exposed_and_successes_are_not_retriable(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._fetched_rows = {
            code: (
                {"code": int(code)},
                {"SKU": f"PRD-{code}"},
            )
            for code in ("1", "2")
        }
        controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 2,
            "message": "Starting upload worker",
        }

        class FakeProcess:
            stdout = [
                "Product outcome: PRD-1 | created\n",
                "Product outcome: PRD-2 | failed | Image upload failed\n",
            ]

            def wait(self):
                return 1

        with tempfile.TemporaryDirectory() as directory:
            error_log = Path(directory) / "worker_errors.log"
            with patch.object(worker_ui.sync_cn2bd, "ERROR_LOG_PATH", error_log):
                controller._read_output(FakeProcess())

        self.assertEqual(
            controller.status()["upload_outcomes"],
            {"1": "created", "2": "failed"},
        )
        self.assertEqual(controller.status()["fetched_count"], 2)

    def test_failed_upload_persists_worker_output(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 1,
            "message": "Starting upload worker",
        }

        class FakeProcess:
            stdout = [
                "Creating product: PRD-8 - Test product\n",
                "Error: CN2BD did not add an 'Add to images' row.\n",
            ]

            def wait(self):
                return 1

        with tempfile.TemporaryDirectory() as directory:
            error_log = Path(directory) / "worker_errors.log"
            with patch.object(worker_ui.sync_cn2bd, "ERROR_LOG_PATH", error_log):
                controller._read_output(FakeProcess())
                controller._read_output(FakeProcess())

            contents = error_log.read_text(encoding="utf-8")

        self.assertEqual(contents.count("Upload worker failed; exit code 1."), 2)
        self.assertIn("Creating product: PRD-8 - Test product", contents)
        self.assertIn("CN2BD did not add an 'Add to images' row", contents)
        self.assertTrue(
            any("Error details saved to" in entry["line"]
                for entry in controller.logs_after(0))
        )

    def test_thumbnail_url_rejects_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            worker_ui.validate_thumbnail_url("https://cbu01.alicdn.com/img/../secret.jpg")

    def test_thumbnail_fetch_rejects_malformed_content_length(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://cbu01.alicdn.com/img/ibank/product.jpg"
        response.headers.get_content_type.return_value = "image/jpeg"
        response.headers.get.return_value = "not-a-number"
        opener = MagicMock()
        opener.open.return_value = response

        with patch("worker_ui.urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "invalid Content-Length"):
                worker_ui.fetch_thumbnail(response.geturl.return_value)

    def test_start_upload_allows_completed_state_for_remaining_products(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "completed"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 2
        controller._upload_outcomes = {"1": "created"}
        controller._fetched_rows = {
            code: (
                {"code": int(code)},
                {
                    "SKU": f"PRD-{code}",
                    "Product Name": f"Product {code}",
                    "Price": "BDT 100.00",
                    "Category": "sneakers",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
            for code in ("1", "2")
        }
        process = MagicMock()
        process.pid = 2222
        process.stdout = []
        process.wait.return_value = 0

        with patch("worker_ui.subprocess.Popen", return_value=process):
            pid = controller.start_upload(["2"], 2)

        self.assertEqual(pid, 2222)
        self.assertEqual(controller.status()["upload_outcomes"]["2"], "pending")

    def test_start_upload_does_not_persist_sku_settings_on_popen_failure(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Runner",
                    "Price": "BDT 100.00",
                    "Category": "Shoes",
                    "Brand": "Nike",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        settings = worker_ui.sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 1}]
        settings["brands"] = [{"name": "Nike", "id": 2}]

        with (
            patch("worker_ui.sku_matrix.save_settings") as save_settings,
            patch("worker_ui.subprocess.Popen", side_effect=OSError("boom")),
        ):
            with self.assertRaisesRegex(ValueError, "Could not start worker"):
                controller.start_upload(["1"], 1, sku_settings=settings)

        save_settings.assert_not_called()

    def test_start_upload_rejects_sku_generation_error_rows(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "fetched"
        controller._keyword = "sneakers"
        controller._upload_url = "https://cn2bd.com/owner"
        controller._fetch_number = 1
        controller._fetched_rows = {
            "1": (
                {"code": 1},
                {
                    "SKU": "PRD-1",
                    "Product Name": "Runner",
                    "Price": "BDT 100.00",
                    "Category": "Shoes",
                    "Images": "[]",
                    "Specifications": "{}",
                    "Variants": "[]",
                },
            )
        }
        bad_row = {
            "SKU": "PRD-1",
            "SKU Generation Error": "Missing brand",
        }
        with (
            patch(
                "worker_ui.sku_matrix.apply_sku_matrix",
                return_value=([bad_row], worker_ui.sku_matrix.default_settings()),
            ),
            patch("worker_ui.subprocess.Popen") as popen,
        ):
            with self.assertRaisesRegex(ValueError, "SKU generation failed"):
                controller.start_upload(
                    ["1"], 1, sku_settings=worker_ui.sku_matrix.default_settings()
                )

        popen.assert_not_called()
        self.assertEqual(controller.status()["state"], "fetched")


class WorkerHttpHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = worker_ui.WorkerController()
        self.token = "test-secret-token"
        self.server = worker_ui.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            worker_ui.make_handler(self.controller, self.token),
        )
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            data = response.read()
            resp_headers = {k.lower(): v for k, v in response.getheaders()}
            return response.status, resp_headers, data
        finally:
            conn.close()

    def test_rejects_invalid_host_on_get_and_post(self) -> None:
        status_get, headers_get, _ = self._request(
            "GET", "/api/status", headers={"Host": "evil.example:80"}
        )
        status_post, _, _ = self._request(
            "POST",
            "/api/stop",
            body=b"",
            headers={"Host": "evil.example:80", "X-Worker-Token": self.token},
        )
        self.assertEqual(status_get, 403)
        self.assertEqual(headers_get.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers_get.get("referrer-policy"), "no-referrer")
        self.assertEqual(status_post, 403)

    def test_rejects_cross_origin_and_missing_token_on_post(self) -> None:
        host = f"127.0.0.1:{self.port}"
        status_origin, _, _ = self._request(
            "POST",
            "/api/stop",
            body=b"{}",
            headers={
                "Host": host,
                "Origin": "https://attacker.example",
                "X-Worker-Token": self.token,
            },
        )
        status_fetch_site, _, _ = self._request(
            "POST",
            "/api/stop",
            body=b"{}",
            headers={
                "Host": host,
                "Sec-Fetch-Site": "cross-site",
                "X-Worker-Token": self.token,
            },
        )
        status_token, _, _ = self._request(
            "POST",
            "/api/stop",
            body=b"{}",
            headers={"Host": host},
        )
        self.assertEqual(status_origin, 403)
        self.assertEqual(status_fetch_site, 403)
        self.assertEqual(status_token, 403)

    def test_root_sets_security_headers_and_image_rejects_traversal(self) -> None:
        host = f"127.0.0.1:{self.port}"
        status_root, headers_root, body = self._request("GET", "/", headers={"Host": host})
        self.assertEqual(status_root, 200)
        self.assertEqual(headers_root.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers_root.get("referrer-policy"), "no-referrer")
        self.assertIn(b"SKU mode", body)
        self.assertIn(b"Keep original scraped SKU", body)

        status_img, _, _ = self._request(
            "GET",
            "/api/image?url=https%3A%2F%2Fcbu01.alicdn.com%2Fimg%2F..%2Fsecret.jpg",
            headers={"Host": host},
        )
        self.assertEqual(status_img, 400)

    def test_empty_body_allowed_for_stop_and_reset(self) -> None:
        host = f"127.0.0.1:{self.port}"
        headers = {"Host": host, "X-Worker-Token": self.token}
        status_stop, _, _ = self._request("POST", "/api/stop", body=b"", headers=headers)
        status_reset, _, _ = self._request("POST", "/api/reset", body=b"", headers=headers)
        self.assertEqual(status_stop, 200)
        self.assertEqual(status_reset, 200)

    def test_env_config_helpers_preserve_unrelated_lines_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("# comment\nOTHER_KEY=keep\ncn2bd_user_email=old@x.com\n")
            worker_ui.save_env_config(
                {
                    "upload_url": "https://cn2bd.com/owner",
                    "username": "new@x.com",
                    "password": "p w#1",
                },
                env_file,
            )
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
            text = env_file.read_text()
            self.assertIn("# comment", text)
            self.assertIn("OTHER_KEY=keep", text)
            loaded = worker_ui.load_env_config(env_file)
            self.assertEqual(loaded["upload_url"], "https://cn2bd.com/owner")
            self.assertEqual(loaded["username"], "new@x.com")
            self.assertEqual(loaded["password"], "p w#1")
            self.assertEqual(loaded["keyword"], "")

            with self.assertRaises(ValueError):
                worker_ui.save_env_config({"username": "bad\nINJECTED=1"}, env_file)

    def test_env_endpoint_requires_token_and_saves_config(self) -> None:
        host = f"127.0.0.1:{self.port}"
        status_unauth, _, _ = self._request("GET", "/api/env", headers={"Host": host})
        self.assertEqual(status_unauth, 403)

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            with patch.object(worker_ui, "ENV_PATH", env_file):
                status_save, _, _ = self._request(
                    "POST",
                    "/api/env",
                    body=json.dumps(
                        {
                            "upload_url": "https://cn2bd.com/owner",
                            "username": "admin@x.com",
                            "password": "secret",
                        }
                    ).encode("utf-8"),
                    headers={"Host": host, "X-Worker-Token": self.token},
                )
                self.assertEqual(status_save, 200)
                status_get, _, raw = self._request(
                    "GET",
                    "/api/env",
                    headers={"Host": host, "X-Worker-Token": self.token},
                )
                self.assertEqual(status_get, 200)
                data = json.loads(raw.decode("utf-8"))
                self.assertEqual(data["username"], "admin@x.com")
                self.assertEqual(data["password"], "secret")

    def test_sku_settings_endpoint_persists_sku_mode(self) -> None:
        host = f"127.0.0.1:{self.port}"
        status_unauth, _, _ = self._request(
            "GET", "/api/sku-settings", headers={"Host": host}
        )
        self.assertEqual(status_unauth, 403)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "sku_matrix.json"
            with patch.object(worker_ui.sku_matrix, "DEFAULT_SETTINGS_PATH", settings_path):
                status_save, _, raw_save = self._request(
                    "POST",
                    "/api/sku-settings",
                    body=json.dumps({"sku_mode": "original"}).encode("utf-8"),
                    headers={"Host": host, "X-Worker-Token": self.token},
                )
                self.assertEqual(status_save, 200)
                self.assertEqual(json.loads(raw_save.decode("utf-8"))["sku_mode"], "original")

                status_get, _, raw_get = self._request(
                    "GET",
                    "/api/sku-settings",
                    headers={"Host": host, "X-Worker-Token": self.token},
                )
                self.assertEqual(status_get, 200)
                self.assertEqual(json.loads(raw_get.decode("utf-8"))["sku_mode"], "original")

    def test_short_outcome_reason_and_uploaded_history_persistence(self) -> None:
        self.assertEqual(
            worker_ui.short_outcome_reason(
                "SyncError: Product SKU 'SKY-1' failed: SyncError: Missing image"
            ),
            "Missing image",
        )
        with tempfile.TemporaryDirectory() as tmp:
            history_path = Path(tmp) / "uploaded_history.json"
            worker_ui.save_uploaded_history(
                {"101": {"code": "101", "sku": "SKY-1", "status": "created"}},
                history_path,
            )
            self.assertEqual(history_path.stat().st_mode & 0o777, 0o600)
            loaded = worker_ui.load_uploaded_history(history_path)
            self.assertEqual(loaded["101"]["sku"], "SKY-1")

    def test_controller_records_failure_reasons_and_progress_on_outcome(self) -> None:
        controller = worker_ui.WorkerController()
        controller._state = "running"
        controller._upload_sku_to_code = {"SKY-1": "1", "SKY-2": "2"}
        controller._fetched_rows = {
            "1": ({"code": "1"}, {"SKU": "SKY-1", "Product Name": "One"}),
            "2": ({"code": "2"}, {"SKU": "SKY-2", "Product Name": "Two"}),
        }
        controller._progress = {
            "phase": "upload",
            "current": 0,
            "total": 2,
            "message": "Starting",
        }

        class FakeProc:
            stdout = [
                "Checking CN2BD SKU: SKY-1\n",
                "Product outcome: SKY-1 | failed | SyncError: Category timeout\n",
                "Checking CN2BD SKU: SKY-2\n",
                "Product outcome: SKY-2 | created\n",
            ]

            def wait(self):
                return 1

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                worker_ui, "UPLOADED_HISTORY_PATH", Path(tmp) / "history.json"
            ):
                controller._read_output(FakeProc())
                saved = worker_ui.load_uploaded_history(Path(tmp) / "history.json")
        st = controller.status()
        self.assertEqual(st["progress"]["current"], 2)
        self.assertEqual(st["upload_outcomes"], {"1": "failed", "2": "created"})
        self.assertEqual(st["upload_reasons"]["1"], "SyncError: Category timeout")
        self.assertEqual(saved["2"]["sku"], "SKY-2")


if __name__ == "__main__":
    unittest.main()
