import csv
import http.client
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import scraper


class ScraperTests(unittest.TestCase):
    def test_numeric_product_code_maps_to_skybuy_product_route(self) -> None:
        self.assertEqual(
            scraper._product_page_code("1038717608943"),
            "abb-06583262153498",
        )
        self.assertEqual(
            scraper._product_page_code("747848841726"),
            "abb-0292393396271",
        )
        self.assertEqual(
            scraper._product_page_code("sky-abc123"),
            "sky-abc123",
        )

    def test_product_mapping_matches_csv_columns(self) -> None:
        product = {
            "code": 12345,
            "title": "Soft Shoe",
            "price": 2499,
            "image": "https://example.com/shoe.jpg",
            "soldCount": 2,
        }

        row = scraper.product_to_row(product, "shoes")

        self.assertEqual(list(row), list(scraper.HEADERS))
        self.assertEqual(row["SKU"], "PRD-12345")
        self.assertEqual(row["Slug"], "soft-shoe")
        self.assertEqual(row["Price"], "BDT\u00a02,499.00")
        self.assertEqual(row["Sold"], "2")
        self.assertEqual(row["Stock"], "")
        self.assertEqual(row["Category"], "shoes")
        self.assertEqual(row["Brand"], "")
        self.assertEqual(row["Description"], "")
        self.assertEqual(row["Images"], '["https://example.com/shoe.jpg"]')

    def test_fetch_products_deduplicates_product_codes(self) -> None:
        page_one = {
            "perPage": 2,
            "totalFound": 4,
            "products": [{"code": 1}, {"code": 2}],
        }
        page_two = {
            "products": [{"code": 2}, {"code": 3}],
        }
        with patch(
            "scraper.fetch_search_page", side_effect=[page_one, page_two]
        ):
            products = scraper.fetch_products("shoes", 0, 2, 20)

        self.assertEqual([product["code"] for product in products], [1, 2, 3])

    def test_product_page_parser_extracts_all_supported_detail_groups(self) -> None:
        markup = """
        <html>
          <head>
            <title>SEO shoe title</title>
            <meta name="description" content="SEO description">
            <meta property="og:title" content="Open Graph shoe">
            <link rel="canonical" href="https://skybuybd.com/product/abb-123">
          </head>
          <body>
            <div class="productDetailsPage">
              <h1>Running shoe</h1>
              <div class="imageSection">
                <img src="https://images.example/main.jpg">
                <img src="https://images.example/side.jpg">
              </div>
              <table id="variationTable">
                <thead><tr><th>Size</th><th>Price</th><th>Quantity</th></tr></thead>
                <tbody><tr><td>42</td><td>500</td><td>8</td></tr></tbody>
              </table>
              <table>
                <tr>
                  <th class="ant-descriptions-item-label"><span>Gross weight</span></th>
                  <td class="ant-descriptions-item-content"><span>0.95 kg</span></td>
                </tr>
                <tr>
                  <th class="ant-descriptions-item-label"><span>Brand</span></th>
                  <td class="ant-descriptions-item-content"><span>Example</span></td>
                </tr>
              </table>
              <div class="productDescriptionTab"><p>Breathable running shoe.</p></div>
            </div>
          </body>
        </html>
        """

        details = scraper.parse_product_page(markup)

        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["title"], "Running shoe")
        self.assertEqual(details["description"], "Breathable running shoe.")
        self.assertEqual(len(details["images"]), 2)
        self.assertEqual(details["specifications"]["Gross weight"], "0.95 kg")
        self.assertEqual(details["specifications"]["Brand"], "Example")
        self.assertEqual(details["variants"][0]["Size"], "42")
        self.assertEqual(details["metadata"]["og:title"], "Open Graph shoe")
        self.assertEqual(
            details["canonical_url"], "https://skybuybd.com/product/abb-123"
        )

    def test_product_page_parser_extracts_next_flight_product_payload(self) -> None:
        product = {
            "code": "abb-747848841726",
            "title": "Canvas shoulder bag",
            "images": ["https://images.example/main.jpg"],
            "thumbnail": {
                "large": "https://images.example/main.jpg",
                "small": "https://images.example/thumb.jpg",
            },
            "meta": {"minimum_order_qty": 3, "category_name": "Bags"},
            "specifications": {"Material": "Oxford cloth", "Brand": "Example"},
            "variation_groups": [{"key": "Color", "options": [{"name": "Blue"}]}],
            "variation_items": [
                {
                    "sku": "VAR-1",
                    "variant": {"Color": "Blue"},
                    "stock_qty": 12,
                    "regular_price": 165,
                    "sale_price": None,
                    "image": "https://images.example/blue.jpg",
                }
            ],
        }
        flight_text = "1:" + json.dumps(product, separators=(",", ":")) + "\n"
        script_data = json.dumps([1, flight_text])
        markup = (
            "<html><head><title>Canvas shoulder bag</title></head><body>"
            "<h1>Canvas shoulder bag</h1>"
            f"<script>self.__next_f.push({script_data})</script>"
            "</body></html>"
        )

        details = scraper.parse_product_page(markup)

        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["title"], "Canvas shoulder bag")
        self.assertEqual(details["metadata"]["product:id"], "abb-747848841726")
        self.assertEqual(details["specifications"]["Material"], "Oxford cloth")
        self.assertEqual(details["images"], [
            "https://images.example/main.jpg",
        ])
        self.assertEqual(details["variants"][0]["image"], "https://images.example/blue.jpg")
        self.assertEqual(details["variants"][0]["Color"], "Blue")
        self.assertEqual(details["variants"][0]["sku"], "VAR-1")
        self.assertEqual(details["variants"][0]["price"], 165)

    def test_product_page_fields_and_brand_category_overrides(self) -> None:
        product = {
            "code": 123,
            "title": "Running shoe",
            "price": 600,
            "images": ["main.jpg", "listing-side.jpg"],
        }
        details = {
            "title": "Running shoe",
            "images": ["main.jpg", "side.jpg"],
            "description": "Comfortable shoe",
            "specifications": {"Brand": "Example", "Height": "2 cm"},
            "variants": [{"Size": "42", "Quantity": "8"}],
            "metadata": {
                "og:title": "SEO shoe",
                "product:price:amount": "600",
                "product:price:currency": "BDT",
            },
        }

        row = scraper.product_to_row(
            product, "shoes", details, category_override="Footwear"
        )

        self.assertEqual(row["Category"], "Footwear")
        self.assertEqual(row["Brand"], "Example")
        self.assertEqual(row["Height"], "2 cm")
        self.assertEqual(row["SEO Title"], "SEO shoe")
        self.assertEqual(row["Page Price"], "BDT\u00a0600.00")
        self.assertEqual(
            row["Images"],
            '["https://skybuybd.com/main.jpg","https://skybuybd.com/side.jpg"]',
        )

    def test_product_mapping_uses_detail_payload_fields_and_page_url(self) -> None:
        row = scraper.product_to_row(
            {
                "code": "abb-747848841726",
                "title": "Canvas shoulder bag",
                "price": 165,
                "image": "https://images.example/main.jpg",
            },
            "bags",
            {
                "product_data": {
                    "meta": {
                        "minimum_order_qty": 3,
                        "category_name": "Women's Shoulder Bags",
                        "weight": 0.2,
                    },
                    "specifications": {"Brand": "Example"},
                    "stock_qty": 35432,
                },
                "product_url": "https://skybuybd.com/product/abb-0292393396271",
            },
        )

        self.assertEqual(row["Product URL"], "https://skybuybd.com/product/abb-0292393396271")
        self.assertEqual(row["Category"], "Women's Shoulder Bags")
        self.assertEqual(row["Brand"], "Example")
        self.assertEqual(row["MOQ"], "3")
        self.assertEqual(row["Weight"], "0.2")
        self.assertEqual(row["Stock Quantity"], "35432")

    def test_heel_height_is_not_mapped_as_product_height(self) -> None:
        row = scraper.product_to_row(
            {
                "code": 124,
                "title": "Boot",
                "specification": {
                    "Gross weight": "0.95 kg",
                    "The heel height": "Low heel (1-3cm)",
                },
            },
            "shoes",
        )

        self.assertEqual(row["Weight"], "0.95 kg")
        self.assertEqual(row["Height"], "")

    def test_price_stock_category_and_brand_fields_are_separate(self) -> None:
        row = scraper.product_to_row(
            {
                "code": 125,
                "title": "Running shoe",
                "price": 80,
                "regular_price": 100,
                "sale_price": 80,
                "stock_qty": 12,
                "brand": "Example",
                "category": "Shoes",
            },
            "running shoes",
        )

        self.assertEqual(row["Price"], "BDT\u00a080.00")
        self.assertEqual(row["Regular Price"], "BDT\u00a0100.00")
        self.assertEqual(row["Original Price"], "BDT\u00a0100.00")
        self.assertEqual(row["Discounted Price"], "BDT\u00a080.00")
        self.assertEqual(row["Discount Percent"], "20.00%")
        self.assertEqual(row["Stock"], "12")
        self.assertEqual(row["Category"], "Shoes")
        self.assertEqual(row["Brand"], "Example")

    def test_description_markup_includes_text_and_embedded_images(self) -> None:
        description, images = scraper.parse_description_markup(
            '<div>Useful shoe details <img src="https://example.com/detail.jpg">'
            "<span>null</span></div>"
        )

        self.assertEqual(description, "Useful shoe details")
        self.assertEqual(images, ["https://example.com/detail.jpg"])

    def test_description_request_sends_the_bcode_header(self) -> None:
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"result":"<p>Source description</p>"}'

        product_code = "abb-974472493914"
        with patch(
            "scraper.urllib.request.urlopen", return_value=FakeResponse()
        ) as urlopen:
            description = scraper.fetch_description_html(product_code, 20)

        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Bcode"), scraper._skybuy_bcode(product_code))
        self.assertEqual(
            request.full_url,
            "https://api.skybuybd.com/v1/customer/description/"
            "abb-974472493914",
        )
        self.assertEqual(description, "<p>Source description</p>")

    def test_description_request_accepts_nested_api_payloads(self) -> None:
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"result":{"html":"<p>Nested source description</p>"}}'

        with patch(
            "scraper.urllib.request.urlopen", return_value=FakeResponse()
        ):
            description = scraper.fetch_description_html("abb-974472493914", 20)

        self.assertEqual(description, "<p>Nested source description</p>")

    def test_image_only_description_is_not_misreported_as_text(self) -> None:
        description, images = scraper.parse_description_markup(
            '<div id="offer-template-0"></div><p>'
            '<img src="https://example.com/detail-1.jpg">'
            '<img data-original="https://example.com/detail-2.jpg">'
            "</p>"
        )

        self.assertEqual(description, "")
        self.assertEqual(
            images,
            [
                "https://example.com/detail-1.jpg",
                "https://example.com/detail-2.jpg",
            ],
        )

    def test_description_html_keeps_supplier_images_and_drops_active_markup(self) -> None:
        sanitized = scraper.sanitize_description_html(
            '<div><script>alert("bad")</script>'
            '<img src="https://cbu01.alicdn.com/detail.jpg" '
            'onerror="alert(1)" width="790" height="500" style="display:block;width:100%;color:#777">'
            '<a href="javascript:alert(1)">Details</a></div>',
            product_title="Leather Shoe",
        )

        # Strips active markup, fixed pixel width/height, risky color/display, and dead <a> wrapper; adds alt!
        self.assertEqual(
            sanitized,
            '<div><img src="https://cbu01.alicdn.com/detail.jpg" '
            'alt="Leather Shoe — detail view 1">Details</div>',
        )

    def test_description_parser_rejects_backslash_placeholder_garbage(self) -> None:
        description, images = scraper.parse_description_markup(
            "<div>\\ &nbsp; \\ \\</div>"
        )

        self.assertEqual(description, "")
        self.assertEqual(images, [])

    def test_description_api_failure_does_not_discard_product_details(self) -> None:
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b"<html>product page</html>"

        details = {
            "description": "",
            "images": [],
            "metadata": {"product:id": "abb-974472493914"},
            "product_data": {"code": "abb-974472493914"},
        }
        with (
            patch("scraper.urllib.request.urlopen", return_value=FakeResponse()),
            patch("scraper.parse_product_page", return_value=details),
            patch(
                "scraper.fetch_description_html",
                side_effect=scraper.ScrapeError("description API unavailable"),
            ),
        ):
            result = scraper.fetch_product_details({"code": "974472493914"}, 20)

        self.assertIs(result, details)
        self.assertEqual(result["description"], "")

    def test_csv_uses_exact_header_order(self) -> None:
        product = {"code": 1, "title": "Test"}
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "products.csv"
            scraper.write_csv([product], "test", output)
            with output.open(encoding="utf-8-sig", newline="") as csv_file:
                header = next(csv.reader(csv_file))

        self.assertEqual(header, list(scraper.HEADERS))

    def test_redirect_handler_blocks_downgrade_foreign_host_userinfo_and_odd_port(self) -> None:
        handler = scraper._SkyBuyRedirectHandler()
        req = urllib.request.Request("https://skybuybd.com/product/abb-1")
        for bad_target in (
            "http://skybuybd.com/product/abb-1",
            "https://evil.example/product/abb-1",
            "https://127.0.0.1/admin",
            "https://user:pass@skybuybd.com/product/abb-1",
            "https://skybuybd.com:8443/product/abb-1",
            "https://skybuybd.com\\@evil.example/",
        ):
            with self.subTest(target=bad_target):
                with self.assertRaises(scraper.ScrapeError):
                    handler.redirect_request(req, None, 302, "Found", {}, bad_target)

        allowed = handler.redirect_request(
            req, None, 302, "Found", {}, "https://www.skybuybd.com/product/abb-2"
        )
        self.assertIsNotNone(allowed)
        self.assertEqual(allowed.full_url, "https://www.skybuybd.com/product/abb-2")

    def test_bounded_body_read_rejects_oversized_response(self) -> None:
        class BigResponse:
            def read(self, size: int = -1) -> bytes:
                return b"x" * (size if size > 0 else 1024)

        with self.assertRaisesRegex(scraper.ScrapeError, "maximum allowed size"):
            scraper._read_bounded_body(BigResponse(), max_bytes=100)

    def test_sanitize_description_html_drops_noscript_bad_urls_and_risky_styles(self) -> None:
        sanitized = scraper.sanitize_description_html(
            '<div>'
            '<noscript><img src="https://cbu01.alicdn.com/sneaky.jpg"></noscript>'
            '<a href="https://skybuybd.com/product/abb-1">Valid</a>'
            '<a href="https://skybuybd.com:8443/bad">Odd port</a>'
            '<a href="https://skybuybd.com/\\bad">Backslash</a>'
            '<p style="display:none">Hidden secret</p>'
            '<p style="color:#111;background-color:#eee;font-size:9px;margin:-20px;position:fixed;display:block;text-align:center">Text</p>'
            '</div>'
        )

        self.assertNotIn("sneaky.jpg", sanitized)
        self.assertNotIn("Hidden secret", sanitized)
        self.assertIn('rel="noopener noreferrer"', sanitized)
        self.assertNotIn(":8443", sanitized)
        self.assertNotIn("\\bad", sanitized)
        self.assertNotIn("margin:-20px", sanitized)
        self.assertNotIn("position:fixed", sanitized)
        self.assertNotIn("color:", sanitized)
        self.assertNotIn("background-color:", sanitized)
        self.assertNotIn("font-size:", sanitized)
        self.assertNotIn("display:", sanitized)
        self.assertIn('style="text-align:center"', sanitized)

    def test_build_clean_description_html_produces_semantic_wcag_markup(self) -> None:
        import field_mapping

        html_out = scraper.build_clean_description_html(
            "School Shoes",
            'Soft leather school shoes.\n{"styleType":"offer-type-1","items":"123,456","usemap":"_sdmap_0"}',
            {"Material": "Leather", "SKU": "PRD-1", "Shop ID": "SHP-1", "Color": "Black"},
            ["https://cbu01.alicdn.com/img1.jpg", "http://insecure.example/bad.jpg"],
            exclude_internal_key=field_mapping.is_internal_spec_key,
        )
        self.assertIn("<h2>Product Overview</h2>", html_out)
        self.assertIn("<p>Soft leather school shoes.</p>", html_out)
        self.assertNotIn("offer-type-1", html_out)
        self.assertNotIn("_sdmap_0", html_out)
        self.assertIn("<h3>Key Specifications</h3>", html_out)
        self.assertIn("<td>Material</td><td>Leather</td>", html_out)
        self.assertIn("<td>Color</td><td>Black</td>", html_out)
        self.assertNotIn("SKU", html_out)
        self.assertNotIn("Shop ID", html_out)
        self.assertIn('<h3>Product Details</h3><p><img src="https://cbu01.alicdn.com/img1.jpg" alt="School Shoes — detail view 1"></p>', html_out)
        self.assertNotIn("insecure.example", html_out)

    def test_csv_formula_neutralization_preserves_negative_numbers(self) -> None:
        products = [
            {
                "code": 1,
                "title": "=SUM(1,2)",
                "brand": "+cmd",
                "category": "@calc",
                "description": "-cmd|foo",
                "price": -12.5,
            }
        ]
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "safe.csv"
            scraper.write_csv(products, "test", output)
            with output.open(encoding="utf-8-sig", newline="") as csv_file:
                row = next(csv.DictReader(csv_file))

        self.assertEqual(row["Product"], "'=SUM(1,2)")
        self.assertEqual(row["Brand"], "'+cmd")
        self.assertEqual(row["Category"], "'@calc")
        self.assertEqual(row["Description"], "'-cmd|foo")
        self.assertEqual(scraper._neutralize_csv_cell("-12.50"), "-12.50")

    def test_image_urls_and_metadata_reject_unsafe_schemes(self) -> None:
        urls = scraper._image_urls(
            [
                "javascript:alert(1)",
                "data:image/svg+xml,<svg>",
                "file:///etc/passwd",
                "https://cbu01.alicdn.com/ok.jpg",
            ]
        )
        self.assertEqual(urls, ["https://cbu01.alicdn.com/ok.jpg"])

        row = scraper.product_to_row(
            {"code": 1, "title": "Test"},
            "shoes",
            {
                "canonical_url": "javascript:alert(1)",
                "metadata": {
                    "og:url": "data:text/html,hi",
                    "og:image": "file:///etc/passwd",
                },
            },
        )
        self.assertEqual(row["Canonical URL"], "")
        self.assertEqual(row["Open Graph URL"], "")
        self.assertEqual(row["Open Graph Image"], "")

    def test_fallback_product_url_uses_obfuscated_page_code(self) -> None:
        row = scraper.product_to_row({"code": 1038717608943, "title": "Shoe"}, "shoes")
        self.assertEqual(
            row["Product URL"],
            "https://skybuybd.com/product/abb-06583262153498",
        )

    def test_fetch_search_page_retries_timeout_and_incomplete_read(self) -> None:
        class GoodResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _size: int = -1):
                return b'{"result":{"products":[{"code":1}]}}'

        with (
            patch(
                "scraper.urllib.request.urlopen",
                side_effect=[
                    TimeoutError("read timed out"),
                    http.client.IncompleteRead(b"partial"),
                    GoodResponse(),
                ],
            ),
            patch("scraper.time.sleep") as sleep_mock,
        ):
            result = scraper.fetch_search_page("shoes", 1, 5)

        self.assertEqual(result["products"], [{"code": 1}])
        self.assertEqual(sleep_mock.call_count, 2)

    def test_retry_delay_honors_retry_after_header_capped(self) -> None:
        self.assertEqual(scraper._retry_delay(0, {"Retry-After": "7"}), 7.0)
        self.assertEqual(
            scraper._retry_delay(0, {"Retry-After": "999"}),
            scraper.MAX_RETRY_AFTER_SECONDS,
        )

    def test_fetch_products_rejects_bool_and_stops_at_limit(self) -> None:
        with self.assertRaises(scraper.ScrapeError):
            scraper.fetch_products("shoes", True, 2, 10)  # type: ignore[arg-type]

        with patch(
            "scraper.fetch_search_page",
            return_value={"perPage": True, "totalFound": 10, "products": [{"code": 1}]},
        ):
            with self.assertRaises(scraper.ScrapeError):
                scraper.fetch_products("shoes", 0, 2, 10)

        calls: list[int] = []

        def fake_page(_kw: str, page: int, _timeout: float):
            calls.append(page)
            return {
                "perPage": 2,
                "totalFound": 20,
                "products": [{"code": page * 10 + 1}, {"code": page * 10 + 2}],
            }

        with patch("scraper.fetch_search_page", side_effect=fake_page):
            products = scraper.fetch_products("shoes", 2, 4, 10)

        self.assertEqual(len(products), 2)
        self.assertEqual(calls, [1])

    def test_next_flight_parser_skips_bad_push_and_matches_expected_code(self) -> None:
        related = {
            "code": "abb-111",
            "title": "Related item",
            "specifications": {"Material": "Cotton"},
            "images": ["https://images.example/related.jpg"],
        }
        target = {
            "code": "abb-222",
            "title": "Target item",
            "specifications": {"Material": "Leather"},
            "images": ["https://images.example/target.jpg"],
        }
        flight_text = (
            "1:" + json.dumps(related, separators=(",", ":")) + "\n"
            "2:" + json.dumps(target, separators=(",", ":")) + "\n"
        )
        script_data = json.dumps([1, flight_text])
        markup = (
            "<html><body><h1>Target item</h1>"
            "<script>self.__next_f.push([unclosed"
            f"</script><script>self.__next_f.push({script_data})</script>"
            "</body></html>"
        )

        details = scraper.parse_product_page(markup, expected_code="222")
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["title"], "Target item")
        self.assertEqual(details["product_data"]["code"], "abb-222")

    def test_product_to_row_keeps_detail_fields_when_listing_is_blank(self) -> None:
        row = scraper.product_to_row(
            {"code": "abb-1", "title": "Bag", "brand": "", "stock_qty": None},
            "bags",
            {"product_data": {"brand": "Acme", "stock_qty": 42}},
        )
        self.assertEqual(row["Brand"], "Acme")
        self.assertEqual(row["Stock"], "42")

    def test_parse_description_markup_keeps_prose_words_null_and_undefined(self) -> None:
        text, _ = scraper.parse_description_markup(
            "<p>Zero null defects and undefined fit issues.</p><span>null</span>"
        )
        self.assertEqual(text, "Zero null defects and undefined fit issues.")

    def test_parse_description_markup_preserves_adjacent_inline_spans(self) -> None:
        text, _ = scraper.parse_description_markup(
            "<div><span>批发价</span><span>¥</span><span>88.00</span></div>"
            "<div>Next item</div>"
        )
        self.assertEqual(text, "批发价¥88.00 Next item")

    def test_fetch_description_html_retries_numeric_code_with_abb_prefix(self) -> None:
        requested_urls: list[str] = []

        class FakeResponse:
            def __init__(self, body: bytes):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit=-1):
                return self._body

        def fake_open(request, timeout):
            requested_urls.append(request.full_url)
            if request.full_url.endswith("/946456112072"):
                return FakeResponse(b'{"result": ""}')
            return FakeResponse(b'{"result": "<p><img src=\\"https://cbu01.alicdn.com/a.jpg\\"></p>"}')

        with patch("scraper._open_url", side_effect=fake_open):
            html = scraper.fetch_description_html("946456112072", 10)

        self.assertIn("cbu01.alicdn.com", html)
        self.assertEqual(len(requested_urls), 2)
        self.assertTrue(requested_urls[1].endswith("/abb-946456112072"))

    def test_product_to_row_reads_case_insensitive_spec_category_and_drops_undefined_og_url(self) -> None:
        row = scraper.product_to_row(
            {"code": "abb-10", "title": "Loafer", "price": 500},
            "fallback",
            {
                "specifications": {"Product Category": "Leather Shoes"},
                "metadata": {"og:url": "https://skybuybd.com/product/undefined"},
            },
        )
        self.assertEqual(row["Category"], "Leather Shoes")
        self.assertEqual(row["Open Graph URL"], "")

    def test_extracts_seller_info_bundle_prices_and_separates_description_images(self) -> None:
        row = scraper.product_to_row(
            {"code": "abb-831", "title": "Loafer", "image": "https://cbu01.alicdn.com/search-thumb.jpg"},
            "shoes",
            {
                "images": ["https://cbu01.alicdn.com/gallery-1.jpg", "https://cbu01.alicdn.com/gallery-2.jpg"],
                "description_images": ["https://cbu01.alicdn.com/desc-banner.jpg"],
                "product_data": {
                    "vendor": {
                        "id": "V-123",
                        "name": "Alpha Store",
                        "store_name": "Alpha Official",
                        "level": 4.9,
                        "item_score": 4.8,
                        "delivery_score": 4.5,
                        "service_score": 4.7,
                    },
                    "quantity_ranges": [
                        {"minimum_qty": 500, "regular_price": 291, "sale_price": None},
                        {"minimum_qty": 1, "regular_price": 315, "sale_price": None},
                    ],
                },
            },
        )
        self.assertEqual(
            json.loads(row["Images"]),
            ["https://cbu01.alicdn.com/gallery-1.jpg", "https://cbu01.alicdn.com/gallery-2.jpg"],
        )
        self.assertEqual(
            json.loads(row["Description Images"]),
            ["https://cbu01.alicdn.com/desc-banner.jpg"],
        )
        self.assertEqual(row["Seller ID"], "V-123")
        self.assertEqual(row["Seller Name"], "Alpha Store")
        self.assertEqual(json.loads(row["Seller Info"])["level"], 4.9)
        self.assertEqual(
            json.loads(row["Bundle Prices"]),
            [
                {"min_qty": 1, "max_qty": "499", "unit_price": "315"},
                {"min_qty": 500, "max_qty": "", "unit_price": "291"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
