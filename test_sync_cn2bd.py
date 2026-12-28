import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from selenium.webdriver.common.by import By

import scraper
import sync_cn2bd


class SyncTests(unittest.TestCase):
    def test_build_rows_reuses_scraper_mapping(self) -> None:
        product = {"code": 123, "title": "Running shoe", "price": 25}
        with (
            patch("scraper.fetch_products", return_value=[product]),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            rows = sync_cn2bd.build_rows(
                "shoes", 0, 4, 20, None, None, True
            )
        self.assertEqual(rows[0]["SKU"], "PRD-123")
        self.assertEqual(rows[0]["Category"], "shoes")

    def test_build_rows_fetches_detail_images_specs_and_variants_by_default(self) -> None:
        product = {
            "code": 123,
            "title": "Running shoe",
            "price": 1200,
            "image": "https://images.example/main.jpg",
        }
        details = {
            "images": [
                "https://images.example/side.jpg",
                "https://images.example/detail.jpg",
            ],
            "specifications": {"Material": "Mesh", "Sole": "Rubber"},
            "variants": [{"Size": "42", "Price": "1000", "Quantity": "5"}],
        }
        with (
            patch("scraper.fetch_products", return_value=[product]),
            patch(
                "scraper.fetch_product_details_batch",
                return_value=[details],
            ) as fetch_details,
        ):
            rows = sync_cn2bd.build_rows(
                "shoes", 1, 4, 20, None, None, False
            )

        fetch_details.assert_called_once_with([product], 4, 20)
        self.assertEqual(
            json.loads(rows[0]["Images"]),
            [
                "https://images.example/main.jpg",
                "https://images.example/side.jpg",
                "https://images.example/detail.jpg",
            ],
        )
        self.assertEqual(
            json.loads(rows[0]["Specifications"]),
            {"Material": "Mesh", "Sole": "Rubber"},
        )
        self.assertEqual(
            json.loads(rows[0]["Variants"]),
            [{"Size": "42", "Price": "1000", "Quantity": "5"}],
        )

    def test_build_rows_stops_when_detail_pages_are_unavailable(self) -> None:
        product = {"code": 123, "title": "Running shoe", "price": 1200}
        with (
            patch("scraper.fetch_products", return_value=[product]),
            patch("scraper.fetch_product_details_batch", return_value=[None]),
        ):
            with self.assertRaisesRegex(
                sync_cn2bd.SyncError,
                "Refusing to sync incomplete product data",
            ):
                sync_cn2bd.build_rows(
                    "shoes", 1, 4, 20, None, None, False
                )

    def test_category_path_uses_source_parent_and_search_child(self) -> None:
        self.assertEqual(
            sync_cn2bd.category_path("Shoes", "sneakers"),
            ["Shoes", "Sneakers"],
        )
        self.assertEqual(
            sync_cn2bd.category_path('["Clothing","Shoes","Sneakers"]', "sneakers"),
            ["Clothing", "Shoes", "Sneakers"],
        )

    def test_no_match_panel_text_is_recognized(self) -> None:
        self.assertTrue(sync_cn2bd._is_no_match_message("No results found"))
        self.assertFalse(sync_cn2bd._is_no_match_message("Category search"))

    def test_category_lookup_uses_table_search_not_global_search(self) -> None:
        class FakeDriver:
            selectors = []

            def find_elements(self, _by, selector):
                self.selectors.append(selector)
                return []

        driver = FakeDriver()
        with self.assertRaisesRegex(sync_cn2bd.SyncError, "inside the CN2BD table"):
            sync_cn2bd._find_table_search(driver, By)
        self.assertTrue(driver.selectors)
        self.assertTrue(all(selector.startswith(".fi-ta ") for selector in driver.selectors))

    def test_table_search_replaces_text_without_clear_event(self) -> None:
        events = []

        class FakeSearch:
            value = "previous"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return self.value if name == "value" else None

            def click(self):
                events.append("click")

            def send_keys(self, *values):
                if len(values) == 2 and values[1] == "a":
                    self.value = ""
                    events.append("select-all")
                else:
                    self.value += "".join(values)
                    events.append(("type", self.value))

        search = FakeSearch()

        class FakeDriver:
            def find_elements(self, _by, _selector):
                return [search]

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(FakeDriver())

        result = sync_cn2bd._fill_table_search(
            FakeDriver(),
            "sneakers",
            By,
            type("Stale", (Exception,), {}),
            FakeWait,
            TimeoutError,
        )

        self.assertIs(result, search)
        self.assertEqual(search.value, "sneakers")
        self.assertEqual(events, ["click", "select-all", ("type", "sneakers")])

    def test_table_search_uses_input_event_fallback_when_typing_does_not_stick(self) -> None:
        events = []

        class FakeSearch:
            value = ""

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return self.value if name == "value" else None

            def click(self):
                events.append("click")

            def send_keys(self, *_values):
                events.append("send-keys")

        search = FakeSearch()

        class FakeDriver:
            def find_elements(self, _by, _selector):
                return [search]

            def execute_script(self, _script, _element, value):
                search.value = value
                events.append("input-event-fallback")

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                result = condition(FakeDriver())
                if not result:
                    raise TimeoutError
                return result

        result = sync_cn2bd._fill_table_search(
            FakeDriver(),
            "sneakers",
            By,
            type("Stale", (Exception,), {}),
            FakeWait,
            TimeoutError,
        )

        self.assertIs(result, search)
        self.assertEqual(search.value, "sneakers")
        self.assertIn("input-event-fallback", events)

    def test_missing_categories_are_created_before_each_product(self) -> None:
        events = []
        driver = type(
            "FakeDriver",
            (),
            {
                "current_url": "",
                "get": lambda self, url: setattr(self, "current_url", url),
                "quit": lambda self: None,
            },
        )()

        class FakeOptions:
            def add_argument(self, _argument):
                pass

        class FakeWebDriver:
            ChromeOptions = FakeOptions

            @staticmethod
            def Chrome(options):
                return driver

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                driver.current_url = "https://cn2bd.com/owner"
                return condition(driver)

        def fake_search(_driver, _url, term, *_args):
            events.append(("search", term))
            return False

        def fake_create_category(_driver, name, parent, _parts):
            events.append(("create-category", name, parent))

        def fake_create_product(_driver, row, category, _timeout, _parts):
            events.append(("create-product", row["SKU"], category))

        parts = (
            FakeWebDriver,
            object(),
            object(),
            type("Stale", (Exception,), {}),
            type("Timeout", (Exception,), {}),
            type("WebDriverError", (Exception,), {}),
            FakeWait,
        )
        row = {
            "Category": "Shoes",
            "SKU": "PRD-1",
            "Product Name": "Sneaker",
        }

        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", side_effect=fake_search),
            patch("sync_cn2bd._create_category", side_effect=fake_create_category),
            patch("sync_cn2bd._create_product", side_effect=fake_create_product),
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd.run_sync(
                [row, {**row, "SKU": "PRD-2"}],
                "sneakers",
                max_products=1,
            )

        self.assertEqual(
            events,
            [
                ("search", "Shoes"),
                ("create-category", "Shoes", None),
                ("search", "Sneakers"),
                ("create-category", "Sneakers", "Shoes"),
                ("search", "PRD-1"),
                ("create-product", "PRD-1", "Sneakers"),
            ],
        )

    def test_price_value_removes_currency_format(self) -> None:
        self.assertEqual(sync_cn2bd.money_value("BDT\u00a01,234.50"), "1234.50")
        self.assertEqual(sync_cn2bd.money_value(""), "")

    def test_product_values_map_source_data_to_cn2bd_field_ids(self) -> None:
        row = {
            "Product Name": "Runner",
            "Short Description": "Lightweight shoe",
            "SKU": "PRD-123",
            "Barcode": "123456",
            "GTIN": "9988",
            "Brand": "Example",
            "Description": "A running shoe",
            "Slug": "runner",
            "Price": "BDT 1,200.00",
            "Original Price": "BDT 1,500.00",
            "Stock Quantity": "8",
            "MOQ": "2",
            "Weight": "1.25 kg",
            "SEO Title": "Runner shoes",
            "SEO Description": "Lightweight running shoes",
            "Source Data": '{"originCountry":"China"}',
            "Specifications": (
                '{"Packing Weight":"350 g","Unit Type":"pair",'
                '"Shipping Category":"standard","Material":"mesh"}'
            ),
            "Seller Badges": '[{"name":"Top Seller"}]',
        }

        values = sync_cn2bd.product_form_values(row)

        self.assertEqual(values["form.name"], "Runner")
        self.assertEqual(values["form.sku"], "PRD-123")
        self.assertEqual(values["form.origin"], "China")
        self.assertEqual(values["form.badge_text"], "Top Seller")
        self.assertEqual(values["form.base_price_bdt"], "1200.00")
        self.assertEqual(values["form.compare_at_price_bdt"], "1500.00")
        self.assertEqual(values["form.approx_weight_kg"], "1.25")
        self.assertEqual(values["form.packing_weight_kg"], "0.35")
        self.assertEqual(values["form.unit_type"], "pair")
        self.assertEqual(
            values["form.shipping_category"], "Standard (Category A)"
        )
        self.assertNotIn("form.shop_id", values)
        self.assertNotIn("form.price_buffer_percent", values)

        row["Seller Badges"] = "null"
        row["Stock Quantity"] = "In stock"
        row["Weight"] = "1,500 g"
        values = sync_cn2bd.product_form_values(row)
        self.assertEqual(values["form.badge_text"], "")
        self.assertEqual(values["form.stock_qty"], "")
        self.assertEqual(values["form.approx_weight_kg"], "1.5")

    def test_duplicate_slug_stops_product_as_duplicate_without_retry(self) -> None:
        driver = type(
            "FakeDriver",
            (),
            {
                "current_url": "",
                "get": lambda self, url: setattr(self, "current_url", url),
            },
        )()
        parts = (
            object(),
            By,
            object(),
            object(),
            TimeoutError,
            type("WebDriverError", (Exception,), {}),
            object(),
        )
        row = {"SKU": "PRD-123"}
        with (
            patch(
                "sync_cn2bd.product_form_values",
                return_value={"form.slug": "running-shoes"},
            ),
            patch("sync_cn2bd._set_field_id") as set_field,
            patch("sync_cn2bd._select_id_option"),
            patch("sync_cn2bd._fill_specifications"),
            patch("sync_cn2bd._remove_unused_wholesale_rows"),
            patch("sync_cn2bd._fill_variants"),
            patch("sync_cn2bd._upload_product_images"),
            patch(
                "sync_cn2bd._submit_form",
                side_effect=sync_cn2bd.SyncError(
                    "CN2BD did not confirm the save: The slug has already been taken."
                ),
            ) as submit,
            redirect_stdout(StringIO()),
        ):
            with self.assertRaisesRegex(
                sync_cn2bd.SyncError,
                "Product SKU 'PRD-123'.*duplicate product",
            ):
                sync_cn2bd._create_product(driver, row, "Sneakers", 20, parts)

        submit.assert_called_once()
        self.assertEqual(len(set_field.call_args_list), 1)

    def test_product_form_field_is_found_by_exact_id(self) -> None:
        calls = []

        class FakeInput:
            tag_name = "input"

            def get_attribute(self, _name):
                return None

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def clear(self):
                calls.append("clear")

            def send_keys(self, value):
                calls.append(value)

        target = FakeInput()

        class FakeDriver:
            def find_elements(self, by, value):
                calls.append((by, value))
                return [target]

        class FakeSelect:
            def __init__(self, _element):
                pass

        self.assertTrue(
            sync_cn2bd._set_field_id(
                FakeDriver(), "form.product.name", "Runner", By, FakeSelect
            )
        )
        self.assertEqual(calls, [(By.ID, "form.product.name"), "clear", "Runner"])

    def test_product_field_expands_collapsed_section_before_typing(self) -> None:
        calls = []

        class FakeInput:
            tag_name = "input"
            visible = False

            def get_attribute(self, _name):
                return None

            def is_displayed(self):
                return self.visible

            def is_enabled(self):
                return True

            def find_elements(self, _by, _selector):
                return [section]

            def clear(self):
                calls.append("clear")

            def send_keys(self, value):
                calls.append(value)

        class FakeButton:
            def is_displayed(self):
                return True

            def get_attribute(self, _name):
                return "Expand section"

            def click(self):
                field.visible = True
                calls.append("expand")

        class FakeSection:
            def find_elements(self, _by, _selector):
                return [button]

        class FakeDriver:
            def find_elements(self, _by, _selector):
                return [field]

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(FakeDriver())

        field = FakeInput()
        button = FakeButton()
        section = FakeSection()
        self.assertTrue(
            sync_cn2bd._set_field_id(
                FakeDriver(),
                "form.meta_title",
                "Runner shoes",
                By,
                object(),
                WebDriverWait=FakeWait,
                TimeoutException=TimeoutError,
            )
        )
        self.assertEqual(calls, ["expand", "clear", "Runner shoes"])

    def test_native_select_field_uses_visible_option_text(self) -> None:
        selected = []

        class FakeOption:
            text = "Standard (Category A)"

        class FakeSelectControl:
            tag_name = "select"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def find_elements(self, by, value):
                self.assert_option_query = (by, value)
                return [FakeOption()]

        class FakeDriver:
            def find_elements(self, by, value):
                self.query = (by, value)
                return [FakeSelectControl()]

        class FakeSelect:
            def __init__(self, _element):
                pass

            def select_by_visible_text(self, value):
                selected.append(value)

        self.assertTrue(
            sync_cn2bd._set_field_id(
                FakeDriver(),
                "form.shipping_category",
                "Standard (Category A)",
                By,
                FakeSelect,
            )
        )
        self.assertEqual(selected, ["Standard (Category A)"])

    def test_category_dropdown_uses_combobox_trigger(self) -> None:
        events = []

        class FakeOption:
            text = "Sneakers"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def click(self):
                events.append("select")

        class FakeTrigger:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def click(self):
                events.append("open")

        trigger = FakeTrigger()
        option = FakeOption()

        class FakeContainer:
            tag_name = "div"

            def get_attribute(self, _name):
                return None

            def find_elements(self, by, selector):
                if by == By.TAG_NAME and selector == "select":
                    return []
                if by == By.CSS_SELECTOR and "[role='combobox']" in selector:
                    return [trigger]
                return []

        container = FakeContainer()

        class FakeTarget:
            tag_name = "div"

            def find_elements(self, _by, _selector):
                return [container]

        target = FakeTarget()

        class FakeDriver:
            def execute_script(self, _script, _element):
                events.append("scroll")

            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.category_id":
                    return [target]
                if by == By.CSS_SELECTOR and "[role='option']" in selector:
                    return [option]
                return []

        class FakeSelect:
            def __init__(self, _element):
                pass

        sync_cn2bd._select_id_option(
            FakeDriver(), "form.category_id", "Sneakers", By, FakeSelect
        )
        self.assertEqual(events, ["scroll", "open", "select"])

    def test_category_dropdown_uses_target_when_target_is_combobox(self) -> None:
        events = []

        class FakeOption:
            text = "Sneakers"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def click(self):
                events.append("select")

        class FakeTarget:
            tag_name = "button"

            def get_attribute(self, name):
                return {
                    "role": "combobox",
                    "aria-haspopup": "listbox",
                }.get(name)

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def find_elements(self, _by, _selector):
                return []

            def click(self):
                events.append("open")

        target = FakeTarget()
        option = FakeOption()

        class FakeDriver:
            def execute_script(self, _script, _element):
                events.append("scroll")

            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.category_id":
                    return [target]
                if by == By.CSS_SELECTOR and "[role='option']" in selector:
                    return [option]
                return []

        sync_cn2bd._select_id_option(
            FakeDriver(), "form.category_id", "Sneakers", By, object()
        )
        self.assertEqual(events, ["scroll", "open", "select"])

    def test_category_dropdown_waits_for_async_option_render(self) -> None:
        events = []

        class FakeOption:
            text = "Sneakers"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def click(self):
                events.append("select")

        class FakeTarget:
            tag_name = "button"

            def get_attribute(self, name):
                return {"role": "combobox", "aria-haspopup": "listbox"}.get(name)

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def find_elements(self, _by, _selector):
                return []

            def click(self):
                events.append("open")

        target = FakeTarget()
        option = FakeOption()
        option_queries = 0

        class FakeDriver:
            def execute_script(self, _script, _element):
                events.append("scroll")

            def find_elements(self, by, selector):
                nonlocal option_queries
                if by == By.ID and selector == "form.category_id":
                    return [target]
                if by == By.CSS_SELECTOR and "[role='option']" in selector:
                    option_queries += 1
                    return [option] if option_queries > 1 else []
                return []

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(FakeDriver())

        sync_cn2bd._select_id_option(
            FakeDriver(),
            "form.category_id",
            "Sneakers",
            By,
            object(),
            FakeWait,
            TimeoutError,
        )
        self.assertEqual(events, ["scroll", "open", "select"])

    def test_variant_rows_map_source_attributes_and_generate_unique_skus(self) -> None:
        row = {
            "SKU": "PRD-123",
            "Variants": (
                '[{"Color":"Blue","Size":"M","Stock":"8"},'
                '{"Color":"Red","Size":"L","SKU":"SRC-2"}]'
            ),
        }

        variants = sync_cn2bd._variant_form_rows(row)

        self.assertEqual(variants[0]["name"], "Color: Blue / Size: M")
        self.assertEqual(variants[0]["sku"], "PRD-123-V1")
        self.assertEqual(variants[0]["stock_qty"], "8")
        self.assertEqual(variants[1]["sku"], "SRC-2")

    def test_variant_price_is_normalized_and_retained(self) -> None:
        variants = sync_cn2bd._variant_form_rows(
            {
                "SKU": "PRD-123",
                "Variants": (
                    '[{"Size":"42","Price":"BDT 1,250.00","Quantity":"8"}]'
                ),
            }
        )

        self.assertEqual(variants[0]["price_bdt"], "1250.00")

    def test_variant_price_is_written_to_matching_cn2bd_price_field(self) -> None:
        written = []

        class FakeField:
            def clear(self):
                written.append("clear")

            def send_keys(self, value):
                written.append(value)

        class FakeNameField:
            def get_attribute(self, _name):
                return "form.variants.0.name"

        class FakeContainer:
            def find_elements(self, by, selector):
                if by == By.CSS_SELECTOR and selector.endswith(".name']"):
                    return [FakeNameField()]
                return []

        class FakeDriver:
            def find_elements(self, by, selector):
                if by == By.ID and selector in {
                    "form.variants.0.name",
                    "form.variants.0.sku",
                    "form.variants.0.price_bdt",
                }:
                    return [FakeField()]
                return []

        row = {
            "SKU": "PRD-123",
            "Variants": '[{"Size":"42","Price":"BDT 1,250.00"}]',
        }
        with (
            patch("sync_cn2bd._expand_section"),
            patch("sync_cn2bd._resize_repeater", return_value=FakeContainer()),
        ):
            sync_cn2bd._fill_variants(
                FakeDriver(), row, By, object(), TimeoutError
            )

        self.assertEqual(
            written,
            [
                "clear",
                "Size: 42",
                "clear",
                "PRD-123-V1",
                "clear",
                "1250.00",
            ],
        )

    def test_image_urls_use_all_source_images_and_keep_primary_first(self) -> None:
        row = {
            "Image": "https://images.example/main.jpg",
            "Images": (
                '["https://images.example/extra.jpg",'
                '"https://images.example/main.jpg"]'
            ),
        }

        self.assertEqual(
            sync_cn2bd._image_urls(row),
            [
                "https://images.example/main.jpg",
                "https://images.example/extra.jpg",
            ],
        )

    def test_missing_product_name_is_rejected_before_browser_starts(self) -> None:
        with (
            patch("scraper.fetch_products", return_value=[{"code": 123}]),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            with self.assertRaises(sync_cn2bd.SyncError):
                sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

    def test_missing_price_is_rejected_before_browser_starts(self) -> None:
        with (
            patch(
                "scraper.fetch_products",
                return_value=[{"code": 124, "title": "Product without price"}],
            ),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            with self.assertRaisesRegex(sync_cn2bd.SyncError, "no selling price"):
                sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

    def test_zero_price_is_rejected_before_browser_starts(self) -> None:
        with (
            patch(
                "scraper.fetch_products",
                return_value=[
                    {"code": 125, "title": "Free product", "price": 0}
                ],
            ),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            with self.assertRaisesRegex(sync_cn2bd.SyncError, "no selling price"):
                sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

    def test_main_exports_rows_without_launching_selenium(self) -> None:
        rows = [{"SKU": "PRD-1", "Product Name": "Sneaker"}]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "products.json"
            args = SimpleNamespace(
                keyword="sneakers",
                limit=20,
                workers=4,
                timeout=20,
                category=None,
                brand=None,
                skip_details=False,
                export_only=True,
                output=output,
            )
            with (
                patch("sync_cn2bd.parse_args", return_value=args),
                patch("sync_cn2bd.build_rows", return_value=rows),
                patch("sync_cn2bd.run_sync") as run_sync,
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(sync_cn2bd.main(), 0)

            run_sync.assert_not_called()
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), rows)

    def test_main_passes_product_cap_to_selenium_sync(self) -> None:
        rows = [{"SKU": f"PRD-{number}"} for number in range(1, 4)]
        args = SimpleNamespace(
            keyword="sneakers",
            limit=20,
            workers=4,
            timeout=20,
            category=None,
            brand=None,
            skip_details=False,
            max_products=3,
            login_timeout=300,
            export_only=False,
            output=Path("unused.json"),
        )
        with (
            patch("sync_cn2bd.parse_args", return_value=args),
            patch("sync_cn2bd.build_rows", return_value=rows),
            patch("sync_cn2bd.run_sync") as run_sync,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(sync_cn2bd.main(), 0)

        run_sync.assert_called_once_with(
            rows, "sneakers", 20, max_products=3, login_timeout=300
        )

    def test_export_rows_refuses_to_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "products.json"
            output.write_text("existing", encoding="utf-8")
            with self.assertRaisesRegex(sync_cn2bd.SyncError, "Refusing to overwrite"):
                sync_cn2bd.export_rows([], output)
            self.assertEqual(output.read_text(encoding="utf-8"), "existing")


if __name__ == "__main__":
    unittest.main()
