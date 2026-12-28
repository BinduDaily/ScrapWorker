import csv
import json
import tempfile
import unittest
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
            "https://images.example/blue.jpg",
        ])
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
            '["https://skybuybd.com/main.jpg","https://skybuybd.com/side.jpg",'
            '"https://skybuybd.com/listing-side.jpg"]',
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


if __name__ == "__main__":
    unittest.main()
