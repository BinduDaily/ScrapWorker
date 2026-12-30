import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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

    def test_build_rows_uses_listing_when_detail_pages_are_unavailable(self) -> None:
        product = {"code": 123, "title": "Running shoe", "price": 1200}
        with (
            patch("scraper.fetch_products", return_value=[product]),
            patch("scraper.fetch_product_details_batch", return_value=[None]),
        ):
            rows = sync_cn2bd.build_rows(
                "shoes", 1, 4, 20, None, None, False
            )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Product Name"], "Running shoe")
        self.assertEqual(rows[0]["Description"], "")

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
        self.assertTrue(
            all(
                selector.startswith(".fi-ta ")
                or selector.startswith("main ")
                or selector.startswith("[role='search']")
                or selector == "input[type='search']"
                or selector.startswith(".fi-ta input")
                for selector in driver.selectors
            )
        )

    def test_category_creation_accepts_cn2bd_generic_name_label(self) -> None:
        parts = (object(), By, object(), object(), TimeoutError, object(), object())
        driver = type(
            "FakeDriver",
            (),
            {"get": lambda self, url: setattr(self, "current_url", url)},
        )()
        with (
            patch("sync_cn2bd._set_field", return_value=True) as set_field,
            patch("sync_cn2bd._submit_form"),
        ):
            sync_cn2bd._create_category(driver, "Shoes", None, parts)

        self.assertEqual(
            set_field.call_args_list[0].args[1],
            ("Category Name", "Name"),
        )

    def test_table_search_uses_single_unlabeled_visible_text_input(self) -> None:
        class FakeSearch:
            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

        search = FakeSearch()

        class FakeDriver:
            def find_elements(self, _by, selector):
                if selector.endswith(
                    "input:not([type='hidden']):not([type='checkbox'])"
                ):
                    return [search]
                return []

        self.assertIs(sync_cn2bd._find_table_search(FakeDriver(), By), search)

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

    def test_table_search_waits_for_late_rendered_control(self) -> None:
        class FakeSearch:
            value = ""

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return self.value if name == "value" else None

            def click(self):
                pass

            def send_keys(self, *values):
                self.value = "".join(values)

        search = FakeSearch()
        lookups = 0

        class FakeDriver:
            def find_elements(self, _by, _selector):
                nonlocal lookups
                lookups += 1
                return [search] if lookups > 4 else []

        driver = FakeDriver()

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                for _ in range(10):
                    result = condition(driver)
                    if result:
                        return result
                raise TimeoutError

        result = sync_cn2bd._fill_table_search(
            driver,
            "PRD-613639573822",
            By,
            type("Stale", (Exception,), {}),
            FakeWait,
            TimeoutError,
        )

        self.assertIs(result, search)
        self.assertEqual(search.value, "PRD-613639573822")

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

        def fake_search(_driver, _url, term, *_args, **kwargs):
            events.append(("search", term, kwargs.get("expected_parent")))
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
            "Price": "BDT 100.00",
        }

        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", side_effect=fake_search),
            patch("sync_cn2bd._ensure_shop", return_value="China"),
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
                ("search", "Sneaker", None),
                ("search", "PRD-1", None),
                ("search", "Shoes", None),
                ("create-category", "Shoes", None),
                ("search", "Sneakers", None),
                ("create-category", "Sneakers", "Shoes"),
                ("create-product", "PRD-1", "Sneakers"),
            ],
        )

    def test_existing_category_is_reused_when_reached_under_another_parent(self) -> None:
        events = []
        canvas_searches = 0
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

        def fake_search(_driver, _url, term, *_args, **kwargs):
            nonlocal canvas_searches
            events.append(("search", term, kwargs.get("expected_parent")))
            if term == "Canvas shoes":
                canvas_searches += 1
                return canvas_searches == 2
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
        rows = [
            {
                "Category": "Men's sneakers",
                "SKU": "PRD-MEN",
                "Product Name": "Men's canvas shoe",
                "Price": "BDT 100.00",
            },
            {
                "Category": "Women's casual shoes",
                "SKU": "PRD-WOMEN",
                "Product Name": "Women's canvas shoe",
                "Price": "BDT 100.00",
            },
        ]

        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", side_effect=fake_search),
            patch("sync_cn2bd._ensure_shop", return_value="China"),
            patch("sync_cn2bd._create_category", side_effect=fake_create_category),
            patch("sync_cn2bd._create_product", side_effect=fake_create_product),
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd.run_sync(rows, "canvas shoes")

        self.assertEqual(canvas_searches, 2)
        self.assertEqual(
            [event for event in events if event[0] == "create-category"],
            [
                ("create-category", "Men's sneakers", None),
                ("create-category", "Canvas shoes", "Men's sneakers"),
                ("create-category", "Women's casual shoes", None),
            ],
        )
        self.assertIn(
            ("search", "Canvas shoes", None),
            events,
        )
        self.assertEqual(
            [event for event in events if event[0] == "create-product"],
            [
                ("create-product", "PRD-MEN", "Canvas shoes"),
                ("create-product", "PRD-WOMEN", "Canvas shoes"),
            ],
        )

    def test_existing_skus_and_slug_conflicts_are_skipped(self) -> None:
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

        def fake_search(_driver, _url, term, *_args, **_kwargs):
            return term == "PRD-EXISTS"

        def fake_create_product(_driver, row, _category, _timeout, _parts):
            events.append(row["SKU"])
            if row["SKU"] == "PRD-SLUG":
                raise sync_cn2bd.SyncError(
                    "Product SKU 'PRD-SLUG' was not created: slug as already taken."
                )

        parts = (
            FakeWebDriver,
            object(),
            object(),
            type("Stale", (Exception,), {}),
            type("Timeout", (Exception,), {}),
            type("WebDriverError", (Exception,), {}),
            FakeWait,
        )
        rows = [
            {
                "Category": "Shoes",
                "SKU": sku,
                "Product Name": f"Product {sku}",
                "Price": "BDT 100.00",
            }
            for sku in ("PRD-EXISTS", "PRD-SLUG", "PRD-CREATED")
        ]
        output = StringIO()
        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", side_effect=fake_search),
            patch("sync_cn2bd._ensure_shop", return_value="China"),
            patch("sync_cn2bd._create_category"),
            patch("sync_cn2bd._create_product", side_effect=fake_create_product),
            redirect_stdout(output),
        ):
            sync_cn2bd.run_sync(rows, "sneakers")

        self.assertEqual(events, ["PRD-SLUG", "PRD-CREATED"])
        self.assertIn("Skipping existing product SKU: PRD-EXISTS", output.getvalue())
        self.assertIn("skipped 2 duplicate product(s)", output.getvalue())

    def test_preflight_checks_slug_then_title_then_sku_before_category_or_form(self) -> None:
        calls: list[str] = []
        created: list[str] = []
        ensured_categories: list[str] = []

        class FakeDriver:
            current_url = "https://cn2bd.com/owner"

            def __init__(self, options=None):
                pass

            def set_page_load_timeout(self, _timeout):
                pass

            def get(self, _url):
                pass

            def quit(self):
                pass

        class FakeWebDriver:
            ChromeOptions = staticmethod(lambda: type("Opts", (), {"add_argument": lambda self, _a: None})())
            Chrome = FakeDriver

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(FakeDriver())

        def fake_search(_driver, _url, term, *_args, **_kwargs):
            calls.append(term)
            if term == "dup-slug":
                return True
            if term == "dup-title-slug":
                raise sync_cn2bd.SyncError(
                    "CN2BD search results for 'dup-title-slug' were unverified."
                )
            if term == "Existing Title":
                return True
            return False

        def fake_ensure_cat(_driver, path, *_args):
            ensured_categories.append(path[-1])
            return path[-1], 0

        def fake_create_product(_driver, row, *_args):
            created.append(row["SKU"])

        parts = (
            FakeWebDriver,
            object(),
            object(),
            type("Stale", (Exception,), {}),
            type("Timeout", (Exception,), {}),
            type("WebDriverError", (Exception,), {}),
            FakeWait,
        )
        rows = [
            {"Category": "Shoes", "SKU": "S1", "Slug": "dup-slug", "Product Name": "Title 1", "Price": "BDT 100"},
            {"Category": "Shoes", "SKU": "S2", "Slug": "dup-title-slug", "Product Name": "Existing Title", "Price": "BDT 100"},
            {"Category": "Shoes", "SKU": "S3", "Slug": "fresh-slug", "Product Name": "Fresh Title", "Price": "BDT 100"},
        ]
        output = StringIO()
        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", side_effect=fake_search),
            patch("sync_cn2bd._ensure_shop", return_value="China"),
            patch("sync_cn2bd._ensure_category_path", side_effect=fake_ensure_cat),
            patch("sync_cn2bd._create_product", side_effect=fake_create_product),
            redirect_stdout(output),
        ):
            sync_cn2bd.run_sync(rows, "sneakers")

        # Slug checked first -> title checked on inconclusive slug -> SKU checked only for fresh row.
        self.assertEqual(
            calls,
            ["dup-slug", "dup-title-slug", "Existing Title", "fresh-slug", "Fresh Title", "S3"],
        )
        # Category path and form creation skipped entirely for both duplicates!
        self.assertEqual(len(ensured_categories), 1)
        self.assertEqual(created, ["S3"])
        self.assertIn("Duplicate slug already on CN2BD: dup-slug", output.getvalue())
        self.assertIn("Duplicate title already on CN2BD: Existing Title", output.getvalue())

    def test_preflight_treats_ambiguous_slug_or_title_as_duplicate_and_propagates_session_expired(self) -> None:
        def fake_ambiguous(*_args, **_kwargs):
            raise sync_cn2bd.SyncError("Multiple exact records found for 'same-title'.")

        with patch("sync_cn2bd._search_index", side_effect=fake_ambiguous):
            match = sync_cn2bd._find_existing_product(
                object(),
                "https://cn2bd.com/owner/products",
                {"Slug": "", "Product Name": "same-title"},
                "S9",
                object(),
                RuntimeError,
                object(),
                TimeoutError,
            )
        self.assertEqual(match, ("title", "same-title"))

        def fake_expired(*_args, **_kwargs):
            raise sync_cn2bd.SyncError("CN2BD session expired (redirected to the login page).")

        with (
            patch("sync_cn2bd._search_index", side_effect=fake_expired),
            self.assertRaisesRegex(sync_cn2bd.SyncError, "session expired"),
        ):
            sync_cn2bd._find_existing_product(
                object(),
                "https://cn2bd.com/owner/products",
                {"Slug": "any-slug", "Product Name": "any-title"},
                "S9",
                object(),
                RuntimeError,
                object(),
                TimeoutError,
            )

    def test_category_parent_column_is_read_for_link_verification(self) -> None:
        class FakeCell:
            def __init__(self, text):
                self.text = text

            def get_attribute(self, _name):
                return None

        class FakeTable:
            def find_elements(self, _by, selector):
                if selector == "thead th":
                    return [FakeCell("Category"), FakeCell("Parent Category")]
                return []

        class FakeRow:
            def find_elements(self, _by, selector):
                if selector == "td":
                    return [FakeCell("Men's sneakers"), FakeCell("Men's shoes")]
                return []

            def get_attribute(self, _name):
                return None

        class FakeDriver:
            def find_elements(self, _by, selector):
                return [FakeTable()] if selector == "table" else []

        self.assertEqual(
            sync_cn2bd._category_parent_name(FakeDriver(), FakeRow(), By),
            "men s shoes",
        )

    def test_category_lookup_matches_name_and_expected_parent(self) -> None:
        class FakeCell:
            def __init__(self, text):
                self.text = text

            def get_attribute(self, _name):
                return None

        class FakeTable:
            text = "Category Parent Category"

            def find_elements(self, _by, selector):
                if selector == "thead th":
                    return [FakeCell("Category"), FakeCell("Parent Category")]
                return []

        class FakeRow:
            def find_elements(self, _by, selector):
                return (
                    [FakeCell("Men's sneakers"), FakeCell("Men's shoes")]
                    if selector == "td"
                    else []
                )

            def get_attribute(self, _name):
                return None

        table = FakeTable()
        row = FakeRow()
        driver = type(
            "FakeDriver",
            (),
            {
                "current_url": "",
                "get": lambda self, url: setattr(self, "current_url", url),
                "find_elements": lambda self, _by, selector: (
                    [table]
                    if selector == "table"
                    else [row]
                    if selector == "table tbody tr"
                    else []
                ),
                "find_element": lambda self, _by, _selector: FakeCell("Category list"),
            },
        )()

        class FakeSearch:
            def send_keys(self, *_keys):
                pass

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(driver)

        with (
            patch("sync_cn2bd._fill_table_search", return_value=FakeSearch()),
            redirect_stdout(StringIO()),
        ):
            self.assertTrue(
                sync_cn2bd._search_index(
                    driver,
                    "https://cn2bd.com/owner/categories",
                    "Men's sneakers",
                    By,
                    type("Stale", (Exception,), {}),
                    FakeWait,
                    TimeoutError,
                    expected_parent="Men's shoes",
                )
            )
            with self.assertRaisesRegex(sync_cn2bd.SyncError, "expected parent"):
                sync_cn2bd._search_index(
                    driver,
                    "https://cn2bd.com/owner/categories",
                    "Men's sneakers",
                    By,
                    type("Stale", (Exception,), {}),
                    FakeWait,
                    TimeoutError,
                    expected_parent="Women's shoes",
                )

    def test_table_search_accepts_generic_livewire_search_input(self) -> None:
        class FakeSearch:
            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, _name):
                return None

        search = FakeSearch()
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, selector: (
                    [search] if "wire" in selector else []
                )
            },
        )()

        found = sync_cn2bd._find_table_search(driver, By)

        self.assertIs(found, search)

    def test_unique_existing_category_is_reused_if_parent_column_is_missing(self) -> None:
        class FakeCell:
            text = "Shoes"

            def get_attribute(self, _name):
                return None

        class FakeTable:
            text = "Category"

            def find_elements(self, _by, selector):
                return [FakeCell()] if selector == "thead th" else []

        class FakeRow:
            def find_elements(self, _by, selector):
                return [FakeCell()] if selector == "td" else []

            def get_attribute(self, _name):
                return None

        table = FakeTable()
        row = FakeRow()
        driver = type(
            "FakeDriver",
            (),
            {
                "current_url": "",
                "get": lambda self, url: setattr(self, "current_url", url),
                "find_elements": lambda self, _by, selector: (
                    [table]
                    if selector == "table"
                    else [row]
                    if selector == "table tbody tr"
                    else []
                ),
                "find_element": lambda self, _by, _selector: FakeCell(),
            },
        )()

        class FakeSearch:
            def send_keys(self, *_keys):
                pass

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(driver)

        with (
            patch("sync_cn2bd._fill_table_search", return_value=FakeSearch()),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertTrue(
                sync_cn2bd._search_index(
                    driver,
                    "https://cn2bd.com/owner/categories",
                    "Shoes",
                    By,
                    type("Stale", (Exception,), {}),
                    FakeWait,
                    TimeoutError,
                    expected_parent="Footwear",
                )
            )
        self.assertIn("reusing that category", output.getvalue())

    def test_credentials_read_from_private_stdin_payload(self) -> None:
        username, password = sync_cn2bd.read_login_credentials(
            StringIO('{"username":"owner@example.com","password":"private"}')
        )
        self.assertEqual(username, "owner@example.com")
        self.assertEqual(password, "private")
        with self.assertRaisesRegex(sync_cn2bd.SyncError, "incomplete"):
            sync_cn2bd.read_login_credentials(StringIO('{"username":"owner"}'))

    def test_login_credentials_fill_cn2bd_sign_in_form(self) -> None:
        class FakeField:
            value = ""

            def clear(self):
                self.value = ""

            def send_keys(self, value):
                self.value = value

        class FakeButton:
            clicked = False

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def click(self):
                self.clicked = True

        email = FakeField()
        password = FakeField()
        submit = FakeButton()

        class FakeDriver:
            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.email":
                    return [email]
                if by == By.ID and selector == "form.password":
                    return [password]
                if by == By.CSS_SELECTOR:
                    return [submit]
                return []

        sync_cn2bd._login_with_credentials(
            FakeDriver(), "owner@example.com", "private", By
        )
        self.assertEqual(email.value, "owner@example.com")
        self.assertEqual(password.value, "private")
        self.assertTrue(submit.clicked)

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
        self.assertEqual(values["form.description"], "A running shoe")
        self.assertNotIn("form.shop_id", values)
        self.assertNotIn("form.price_buffer_percent", values)

        row["Seller Badges"] = "null"
        row["Stock Quantity"] = "In stock"
        row["Weight"] = "1,500 g"
        values = sync_cn2bd.product_form_values(row)
        self.assertEqual(values["form.badge_text"], "")
        self.assertEqual(values["form.stock_qty"], "")
        self.assertEqual(values["form.approx_weight_kg"], "1.5")

    def test_description_html_is_used_when_plain_text_is_missing(self) -> None:
        row = {
            "Product Name": "Runner",
            "Short Description": "",
            "Description": "",
            "Description HTML": (
                "<p>Full first paragraph.</p><p>Full second paragraph.</p>"
            ),
            "SKU": "PRD-123",
            "Barcode": "",
            "GTIN": "",
            "Brand": "",
            "Slug": "runner",
            "Price": "100",
            "Original Price": "",
            "Stock Quantity": "",
            "MOQ": "",
            "Weight": "",
            "SEO Title": "",
            "SEO Description": "",
            "Specifications": "{}",
            "Source Data": "{}",
            "Seller Badges": "[]",
        }

        values = sync_cn2bd.product_form_values(row)

        self.assertEqual(
            values["form.description"],
            "<p>Full first paragraph.</p><p>Full second paragraph.</p>",
        )

    def test_image_only_rich_description_is_preserved_for_cn2bd(self) -> None:
        row = {
            "Product Name": "Runner",
            "Short Description": "",
            "Description": "",
            "Description HTML": (
                '<div><img src="https://cbu01.alicdn.com/detail.jpg" '
                'style="display:block;width:100%;height:auto"></div>'
            ),
            "SKU": "PRD-123",
            "Barcode": "",
            "GTIN": "",
            "Brand": "",
            "Slug": "runner",
            "Price": "100",
            "Original Price": "",
            "Stock Quantity": "",
            "MOQ": "",
            "Weight": "",
            "SEO Title": "",
            "SEO Description": "",
            "Specifications": "{}",
            "Source Data": "{}",
            "Seller Badges": "[]",
        }

        values = sync_cn2bd.product_form_values(row)

        self.assertEqual(
            values["form.description"],
            '<div><img src="https://cbu01.alicdn.com/detail.jpg"></div>',
        )

    def test_description_html_is_inserted_into_rich_editor(self) -> None:
        class FakeControl:
            tag_name = "div"
            html = ""

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        scripts = []
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, script, element, *args: (
                    scripts.append(script),
                    setattr(element, "html", args[0])
                    if "commands.setContent(content, true)" in script
                    else element.html,
                )[1],
            },
        )()
        description = (
            '<p>Product details</p>'
            '<img src="https://cbu01.alicdn.com/detail.jpg">'
        )

        sync_cn2bd._set_description_field(
            driver,
            description,
            By,
            object(),
            object(),
            TimeoutError,
            required=True,
        )

        self.assertEqual(control.html, description)
        self.assertIn("commands.setContent(content, true)", scripts[0])

    def test_description_verification_rejects_truncated_text(self) -> None:
        class FakeControl:
            tag_name = "textarea"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

        control = FakeControl()
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, _script, _control: "Short text",
            },
        )()

        with self.assertRaisesRegex(sync_cn2bd.SyncError, "complete SkyBuy description"):
            sync_cn2bd._verify_description_field(
                driver, "Short text that was truncated", By
            )

    def test_description_verification_accepts_editor_wrapper_normalization(self) -> None:
        class FakeControl:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        expected = (
            '<div style="width:100%"><img '
            'src="https://cbu01.alicdn.com/detail.jpg"></div>'
        )
        actual = (
            '<p><img src="https://cbu01.alicdn.com/detail.jpg"></p>'
        )
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, _script, _control: actual,
            },
        )()

        sync_cn2bd._verify_description_field(driver, expected, By)

    def test_description_verification_accepts_merged_adjacent_inline_spans(self) -> None:
        class FakeControl:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        expected = (
            "<div><span>批发价</span><span>¥</span><span>88.00</span></div>"
            '<p><img src="https://cbu01.alicdn.com/detail.jpg"></p>'
        )
        # TipTap/ProseMirror strips <span> wrappers and merges adjacent text nodes.
        actual = (
            "<p>批发价¥88.00</p>"
            '<p><img src="https://cbu01.alicdn.com/detail.jpg"></p>'
        )
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, _script, _control: actual,
            },
        )()

        sync_cn2bd._verify_description_field(driver, expected, By)

    def test_description_verification_ignores_empty_editor_linebreaks(self) -> None:
        class FakeControl:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        image_urls = [
            f"https://cbu01.alicdn.com/detail-{index}.jpg"
            for index in range(1, 4)
        ]
        expected = "<div>" + "<br>".join(
            f'<img src="{url}">' for url in image_urls
        ) + "</div>"
        actual = "<div>" + "".join(
            f'<img src="{url}">' for url in image_urls
        ) + "</div>"
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, _script, _control: actual,
            },
        )()

        sync_cn2bd._verify_description_field(driver, expected, By)

    def test_description_verification_rejects_missing_rich_content_images(self) -> None:
        class FakeControl:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        expected = (
            '<p><img src="https://cbu01.alicdn.com/first.jpg">'
            '<img src="https://cbu01.alicdn.com/second.jpg"></p>'
        )
        actual = '<p><img src="https://cbu01.alicdn.com/first.jpg"></p>'
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, _script, _control: actual,
            },
        )()

        with self.assertRaisesRegex(sync_cn2bd.SyncError, "images 1/2"):
            sync_cn2bd._verify_description_field(driver, expected, By)

    def test_sync_continues_after_a_product_failure_and_logs_it(self) -> None:
        created = []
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

        def fake_create_product(_driver, row, _category, _timeout, _parts):
            if row["SKU"] == "PRD-FAIL":
                raise sync_cn2bd.SyncError("Image 3 upload failed.")
            created.append(row["SKU"])

        parts = (
            FakeWebDriver,
            object(),
            object(),
            type("Stale", (Exception,), {}),
            type("Timeout", (Exception,), {}),
            type("WebDriverError", (Exception,), {}),
            FakeWait,
        )
        rows = [
            {
                "Category": "Shoes",
                "SKU": "PRD-MISSING-PRICE",
                "Product Name": "Missing price",
                "Price": "",
            },
            {
                "Category": "Shoes",
                "SKU": "PRD-SKU-ERROR",
                "Product Name": "Invalid generated SKU",
                "Price": "BDT 100.00",
                "SKU Generation Error": "variation range overflow",
            },
            *(
                {
                    "Category": "Shoes",
                    "SKU": sku,
                    "Product Name": sku,
                    "Price": "BDT 100.00",
                }
                for sku in ("PRD-FAIL", "PRD-NEXT")
            ),
        ]
        output = StringIO()
        with (
            patch("sync_cn2bd._selenium_components", return_value=parts),
            patch("sync_cn2bd._search_index", return_value=False),
            patch("sync_cn2bd._ensure_shop", return_value="China"),
            patch("sync_cn2bd._create_category"),
            patch("sync_cn2bd._create_product", side_effect=fake_create_product),
            patch("sync_cn2bd.append_error_log") as append_error_log,
            redirect_stdout(output),
        ):
            with self.assertRaisesRegex(
                sync_cn2bd.SyncError, r"3 product\(s\) failed"
            ):
                sync_cn2bd.run_sync(rows, "sneakers")

        self.assertEqual(created, ["PRD-NEXT"])
        self.assertIn(
            "Product outcome: PRD-MISSING-PRICE | failed",
            output.getvalue(),
        )
        self.assertIn("Product outcome: PRD-SKU-ERROR | failed", output.getvalue())
        self.assertIn("Product outcome: PRD-FAIL | failed", output.getvalue())
        self.assertIn("Product outcome: PRD-NEXT | created", output.getvalue())
        self.assertEqual(append_error_log.call_count, 3)

    def test_missing_description_does_not_block_product_creation(self) -> None:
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
        values = {
            "form.name": "Runner",
            "form.sku": "PRD-123",
            "form.base_price_bdt": "1200",
            "form.description": "",
        }
        with (
            patch("sync_cn2bd.product_form_values", return_value=values),
            patch("sync_cn2bd._set_field_id") as set_field,
            patch("sync_cn2bd._select_id_option"),
            patch("sync_cn2bd._fill_specifications"),
            patch("sync_cn2bd._remove_unused_wholesale_rows"),
            patch("sync_cn2bd._fill_variants"),
            patch("sync_cn2bd._upload_product_images"),
            patch("sync_cn2bd._submit_form") as submit,
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd._create_product(
                driver, {"SKU": "PRD-123"}, "Shoes", 20, parts
            )

        self.assertEqual(set_field.call_count, len(values) - 1)
        self.assertNotIn(
            "form.description",
            [call.args[1] for call in set_field.call_args_list],
        )
        submit.assert_called_once()

    def test_submit_continues_confirmation_after_stale_click_and_redirect(self) -> None:
        stale_error = type("FakeStaleElementReferenceException", (Exception,), {})
        timeout_error = type("FakeTimeoutException", (Exception,), {})

        class FakeSubmitButton:
            text = "Create"

            def __init__(self, driver):
                self.driver = driver
                self.click_count = 0

            def is_displayed(self):
                return True

            def click(self):
                self.click_count += 1
                self.driver.current_url = (
                    "https://cn2bd.com/owner/products/2845/edit"
                )
                raise stale_error("The submit button was replaced after save.")

        class FakeDriver:
            current_url = "https://cn2bd.com/owner/products/create"

            def __init__(self):
                self.submit = FakeSubmitButton(self)

            def find_elements(self, by, selector):
                if by == By.TAG_NAME and selector == "button":
                    return [self.submit]
                return []

        class FakeWait:
            def __init__(self, driver, _timeout):
                self.driver = driver

            def until(self, condition):
                if not condition(self.driver):
                    raise timeout_error()

        driver = FakeDriver()
        sync_cn2bd._submit_form(
            driver, By, FakeWait, timeout_error, stale_error
        )

        self.assertEqual(driver.submit.click_count, 1)
        self.assertTrue(driver.current_url.endswith("/products/2845/edit"))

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
                return_value={
                    "form.slug": "running-shoes",
                    "form.description": "A complete product description",
                },
            ),
            patch("sync_cn2bd._set_field_id") as set_field,
            patch("sync_cn2bd._verify_description_field"),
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
        self.assertEqual(len(set_field.call_args_list), 2)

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

    def test_unavailable_optional_field_does_not_block_product_creation(self) -> None:
        class FakeInput:
            tag_name = "input"

            def get_attribute(self, _name):
                return None

            def is_displayed(self):
                return False

            def is_enabled(self):
                return True

            def find_elements(self, _by, _selector):
                return [section]

        class FakeButton:
            def is_displayed(self):
                return True

            def get_attribute(self, _name):
                return "Expand section"

            def click(self):
                pass

        class FakeSection:
            def find_elements(self, _by, _selector):
                return [button]

        class FakeDriver:
            def find_elements(self, _by, _selector):
                return [field]

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, _condition):
                raise TimeoutError()

        field = FakeInput()
        button = FakeButton()
        section = FakeSection()
        self.assertFalse(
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
        with self.assertRaisesRegex(sync_cn2bd.SyncError, "remained hidden"):
            sync_cn2bd._set_field_id(
                FakeDriver(),
                "form.name",
                "Runner shoes",
                By,
                object(),
                required=True,
                WebDriverWait=FakeWait,
                TimeoutException=TimeoutError,
            )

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

    def test_variant_without_cn2bd_price_field_keeps_other_variant_data(self) -> None:
        written = []

        class FakeField:
            def clear(self):
                written.append("clear")

            def send_keys(self, value):
                written.append(value)

        class FakeNameField:
            def __init__(self, index):
                self.index = index

            def get_attribute(self, _name):
                return f"form.variants.{self.index}.name"

        class FakeContainer:
            def find_elements(self, by, selector):
                if by == By.CSS_SELECTOR and selector.endswith(".name']"):
                    return [FakeNameField(0), FakeNameField(1)]
                return []

        class FakeDriver:
            def find_elements(self, by, selector):
                if by == By.ID and selector in {
                    "form.variants.0.name",
                    "form.variants.0.sku",
                    "form.variants.1.name",
                    "form.variants.1.sku",
                }:
                    return [FakeField()]
                return []

        row = {
            "SKU": "PRD-123",
            "Variants": (
                '[{"Size":"42","Price":"BDT 1,250.00"},'
                '{"Size":"43","Price":"BDT 1,300.00"}]'
            ),
        }
        with (
            patch("sync_cn2bd._expand_section"),
            patch("sync_cn2bd._resize_repeater", return_value=FakeContainer()),
            redirect_stdout(StringIO()) as output,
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
                "Size: 43",
                "clear",
                "PRD-123-V2",
            ],
        )
        self.assertEqual(output.getvalue().count("Warning:"), 1)
        self.assertIn("skipped variant prices for 2 variant(s)", output.getvalue())

    def test_repeater_scrolls_add_control_to_center_before_clicking(self) -> None:
        events = []
        rows = []

        class FakeButton:
            text = "Add to images"

            def is_displayed(self):
                return True

            def click(self):
                events.append("click")
                rows.append(object())

        button = FakeButton()

        class FakeContainer:
            def find_elements(self, by, selector):
                if by == By.CSS_SELECTOR and selector == "input[type='file']":
                    return rows
                if by == By.TAG_NAME and selector == "button":
                    return [button]
                return []

        container = FakeContainer()

        class FakeDriver:
            def execute_script(self, script, element):
                self.assert_element = element
                events.append(("scroll", script))

            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.images":
                    return [container]
                return []

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(driver)

        driver = FakeDriver()
        result = sync_cn2bd._resize_repeater(
            driver,
            "form.images",
            "input[type='file']",
            1,
            "Add to images",
            By,
            FakeWait,
            TimeoutError,
        )

        self.assertIs(result, container)
        self.assertEqual(len(rows), 1)
        self.assertEqual(events[1][1], "arguments[0].click(); return true;")
        self.assertEqual(events[2], "click")
        self.assertIs(driver.assert_element, button)
        self.assertIn("block: 'center'", events[0][1])

    def test_repeater_add_failure_reports_input_count_and_url(self) -> None:
        class FakeButton:
            text = "Add to images"

            def is_displayed(self):
                return True

            def click(self):
                pass

        class FakeContainer:
            def find_elements(self, by, selector):
                if by == By.TAG_NAME and selector == "button":
                    return [FakeButton()]
                return []

        container = FakeContainer()

        class FakeDriver:
            current_url = "https://cn2bd.com/owner/products/create"

            def execute_script(self, _script, _element):
                pass

            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.images":
                    return [container]
                return []

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, _condition):
                raise TimeoutError()

        with self.assertRaisesRegex(
            sync_cn2bd.SyncError,
            r"file inputs: 0; expected more than 0.*owner/products/create",
        ):
            sync_cn2bd._resize_repeater(
                FakeDriver(),
                "form.images",
                "input[type='file']",
                1,
                "Add to images",
                By,
                FakeWait,
                TimeoutError,
            )

    def test_switch_scrolls_to_center_before_clicking(self) -> None:
        events = []

        class FakeButton:
            state = "false"

            def get_attribute(self, _name):
                return self.state

            def click(self):
                raise AssertionError("The intercepted native click must not be used.")

        button = FakeButton()

        class FakeDriver:
            def execute_script(self, script, element):
                events.append(("scroll", element, script))
                if "arguments[0].click()" in script:
                    element.state = "true"

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                return condition(driver)

        driver = FakeDriver()
        sync_cn2bd._set_switch(
            driver, button, True, "Primary", FakeWait, TimeoutError
        )

        self.assertEqual(len(events), 2)
        self.assertIs(events[0][1], button)
        self.assertIn("block: 'center'", events[0][2])
        self.assertIs(events[1][1], button)
        self.assertEqual(button.state, "true")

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

    def test_image_upload_reacquires_replaced_file_inputs(self) -> None:
        uploaded = []
        notifications = []
        wait_calls = []
        input_version = [0]
        web_driver_error = type("FakeWebDriverException", (Exception,), {})
        stale_element_error = type(
            "FakeStaleElementReferenceException", (web_driver_error,), {}
        )

        class FakeFile:
            def __init__(self, version):
                self.version = version

            def send_keys(self, path):
                if self.version != input_version[0]:
                    raise stale_element_error("file input was replaced")
                uploaded.append(path)
                notifications.append(
                    type(
                        "FakeNotification",
                        (),
                        {
                            "text": f"{Path(path).name} Upload complete",
                            "is_displayed": lambda self: True,
                        },
                    )()
                )
                input_version[0] += 1

        class FakeSwitch:
            def __init__(self, switch_id):
                self.switch_id = switch_id

            def get_attribute(self, name):
                return self.switch_id if name == "id" else None

        image_count = 8
        custom_switches = [
            FakeSwitch(f"form.images.{index}.is_custom")
            for index in range(image_count)
        ]
        primary_switches = [
            FakeSwitch(f"form.images.{index}.is_primary")
            for index in range(image_count)
        ]
        switches = {
            switch.switch_id: switch
            for switch in custom_switches + primary_switches
        }

        class FakeContainer:
            file_input_queries = 0

            def find_elements(self, by, selector):
                if by == By.CSS_SELECTOR and selector == "input[type='file']":
                    self.file_input_queries += 1
                    return [FakeFile(input_version[0]) for _ in range(image_count)]
                if by == By.CSS_SELECTOR and selector.endswith(".is_custom']"):
                    return custom_switches
                if by == By.CSS_SELECTOR and selector.endswith(".is_primary']"):
                    return primary_switches
                return []

        container = FakeContainer()

        class FakeDriver:
            def find_elements(self, by, selector):
                if by == By.ID and selector in switches:
                    return [switches[selector]]
                if (
                    by == By.CSS_SELECTOR
                    and selector == "[role='alert'], .fi-no-notification"
                ):
                    return notifications
                return []

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                wait_calls.append(True)
                result = condition(FakeDriver())
                if not result:
                    raise TimeoutError("condition not met")
                return result

        image_urls = [
            f"https://images.example/{index}.jpg"
            for index in range(image_count)
        ]
        row = {
            "SKU": "PRD-123",
            "Image": image_urls[0],
            "Images": json.dumps(image_urls),
        }
        with (
            patch(
                "sync_cn2bd.download_image",
                side_effect=lambda _url, _folder, _timeout, idx: Path(
                    f"image{idx - 1}.jpg"
                ),
            ),
            patch("sync_cn2bd._repeater_container", return_value=container),
            patch("sync_cn2bd._resize_repeater", return_value=container),
            patch("sync_cn2bd._set_switch"),
        ):
            sync_cn2bd._upload_product_images(
                FakeDriver(),
                row,
                10,
                By,
                Path("/tmp"),
                web_driver_error,
                stale_element_error,
                FakeWait,
                TimeoutError,
            )

        self.assertEqual(
            uploaded,
            [f"image{index}.jpg" for index in range(image_count)],
        )
        self.assertEqual(len(wait_calls), image_count)
        self.assertEqual(len(notifications), image_count)
        self.assertGreaterEqual(
            container.file_input_queries, image_count + 1
        )

    def test_image_upload_fails_before_submit_without_completion_confirmation(self) -> None:
        class FakeDriver:
            def find_elements(self, _by, _selector):
                return []

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, condition):
                if not condition(FakeDriver()):
                    raise TimeoutError("condition not met")

        with self.assertRaisesRegex(
            sync_cn2bd.SyncError,
            "did not confirm upload of 'product-image-1.jpg'",
        ):
            sync_cn2bd._wait_for_image_upload(
                FakeDriver(),
                "product-image-1.jpg",
                By,
                FakeWait,
                TimeoutError,
                type("Stale", (Exception,), {}),
            )

    def test_missing_product_name_does_not_discard_other_products(self) -> None:
        with (
            patch(
                "scraper.fetch_products",
                return_value=[
                    {"code": 123},
                    {"code": 124, "title": "Running shoe", "price": 1200},
                ],
            ),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            rows = sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Product Name"], "")
        self.assertEqual(rows[1]["Product Name"], "Running shoe")

    def test_missing_price_does_not_discard_other_products(self) -> None:
        with (
            patch(
                "scraper.fetch_products",
                return_value=[
                    {"code": 124, "title": "Product without price"},
                    {"code": 125, "title": "Running shoe", "price": 1200},
                ],
            ),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            rows = sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Price"], "")
        self.assertTrue(rows[1]["Price"])

    def test_zero_price_is_reported_without_discarding_row(self) -> None:
        with (
            patch(
                "scraper.fetch_products",
                return_value=[
                    {"code": 125, "title": "Free product", "price": 0}
                ],
            ),
            patch("scraper.fetch_product_details_batch", return_value=[]),
        ):
            rows = sync_cn2bd.build_rows("shoes", 0, 4, 20, None, None, True)

        self.assertEqual(rows[0]["Price"], "BDT 0.00")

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

    def test_standalone_main_persists_failure_details(self) -> None:
        args = SimpleNamespace(
            owner_url=sync_cn2bd.OWNER_URL,
            credentials_stdin=False,
            input_rows=None,
            keyword="sneakers",
            limit=20,
            workers=4,
            timeout=20,
            category=None,
            brand=None,
            skip_details=False,
            export_only=False,
            output=Path("unused.json"),
            max_products=1,
            login_timeout=300,
            managed_worker=False,
        )
        with tempfile.TemporaryDirectory() as directory:
            error_log = Path(directory) / "worker_errors.log"
            with (
                patch("sync_cn2bd.parse_args", return_value=args),
                patch(
                    "sync_cn2bd.build_rows",
                    side_effect=sync_cn2bd.SyncError("test upload failure"),
                ),
                patch.object(sync_cn2bd, "ERROR_LOG_PATH", error_log),
                redirect_stderr(StringIO()),
            ):
                self.assertEqual(sync_cn2bd.main(), 1)

            contents = error_log.read_text(encoding="utf-8")

        self.assertIn("Standalone worker failed", contents)
        self.assertIn("test upload failure", contents)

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

    def test_set_description_field_sanitizes_html_and_fails_closed_without_editor(self) -> None:
        class FakeControl:
            tag_name = "div"
            html = ""

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

        control = FakeControl()
        captured = []
        driver = type(
            "FakeDriver",
            (),
            {
                "find_elements": lambda self, _by, _selector: [control],
                "execute_script": lambda self, script, element, *args: (
                    captured.append((script, args[0] if args else None)),
                    False,
                )[1],
            },
        )()
        with self.assertRaisesRegex(
            sync_cn2bd.SyncError, "supported rich-text editor API"
        ):
            sync_cn2bd._set_description_field(
                driver,
                '<p>Hello</p><script>alert(1)</script>',
                By,
                object(),
                object(),
                TimeoutError,
                required=True,
            )
        self.assertTrue(captured)
        self.assertNotIn("<script", captured[0][1])
        self.assertNotIn("innerHTML-fallback", captured[0][0])

    def test_validate_image_url_and_magic_bytes(self) -> None:
        with self.assertRaisesRegex(sync_cn2bd.SyncError, "disallowed URL"):
            sync_cn2bd._validate_image_url(
                "https://user:pass@images.example/a.jpg", redirect=True
            )
        with self.assertRaisesRegex(sync_cn2bd.SyncError, "disallowed URL"):
            sync_cn2bd._validate_image_url(
                "https://images.example:8443/a.jpg", redirect=True
            )
        self.assertTrue(
            sync_cn2bd._has_valid_image_signature(
                b"\x89PNG\r\n\x1a\nxxxx", "image/png"
            )
        )
        self.assertFalse(
            sync_cn2bd._has_valid_image_signature(
                b"<html>not an image</html>", "image/png"
            )
        )

    def test_search_index_fails_on_login_redirect_and_timeout(self) -> None:
        class FakeDriver:
            current_url = "https://cn2bd.com/owner/login"

            def get(self, _url):
                pass

            def find_elements(self, _by, _selector):
                return []

        with self.assertRaisesRegex(sync_cn2bd.SyncError, "session expired"):
            sync_cn2bd._search_index(
                FakeDriver(),
                "https://cn2bd.com/owner/categories",
                "Shoes",
                By,
                type("Stale", (Exception,), {}),
                type("Wait", (), {"__init__": lambda self, d, t: None, "until": lambda self, c: None}),
                TimeoutError,
            )

        class FakeSearch:
            def send_keys(self, *_keys):
                pass

            def get_attribute(self, name):
                return "Shoes" if name == "value" else ""

        class TimeoutDriver:
            current_url = "https://cn2bd.com/owner/categories"

            def get(self, _url):
                pass

            def find_elements(self, _by, _selector):
                return []

        class TimeoutWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, _condition):
                raise TimeoutError("timed out")

        with (
            patch("sync_cn2bd._fill_table_search", return_value=FakeSearch()),
            patch("sync_cn2bd._find_table_search", return_value=FakeSearch()),
            self.assertRaisesRegex(sync_cn2bd.SyncError, "refusing to assume it is missing"),
        ):
            sync_cn2bd._search_index(
                TimeoutDriver(),
                "https://cn2bd.com/owner/categories",
                "Shoes",
                By,
                type("Stale", (Exception,), {}),
                TimeoutWait,
                TimeoutError,
            )

    def test_submit_form_treats_edit_redirect_after_stale_as_success(self) -> None:
        stale_error = type("Stale", (Exception,), {})
        timeout_error = type("Timeout", (Exception,), {})

        class FakeButton:
            text = "Create"

            def is_displayed(self):
                return True

            def click(self):
                driver.current_url = "https://cn2bd.com/owner/products/999/edit"

        class FakeDriver:
            current_url = "https://cn2bd.com/owner/products/create"

            def find_elements(self, by, selector):
                if by == By.TAG_NAME and selector == "button":
                    return [FakeButton()]
                return []

        class FakeWait:
            def __init__(self, _d, _t):
                pass

            def until(self, _cond):
                raise stale_error("re-rendered")

        driver = FakeDriver()
        sync_cn2bd._submit_form(driver, By, FakeWait, timeout_error, stale_error)

    def test_append_error_log_sets_private_mode_and_rotates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "worker_errors.log"
            log_path.write_bytes(b"x" * 16)
            with (
                patch.object(sync_cn2bd, "ERROR_LOG_PATH", log_path),
                patch.object(sync_cn2bd, "MAX_ERROR_LOG_BYTES", 10),
            ):
                sync_cn2bd.append_error_log("Test rotation", ["detail"])
            backup = Path(directory) / "worker_errors.log.1"
            self.assertTrue(backup.exists())
            self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)

    def test_wait_for_image_upload_waits_for_filepond_pending_item(self) -> None:
        class FakeItem:
            def __init__(self, text, displayed=True):
                self.text = text
                self._displayed = displayed

            def is_displayed(self):
                return self._displayed

        pending = [FakeItem("uploading")]

        class FakeDriver:
            def find_elements(self, by, selector):
                if selector == "[role='alert'], .fi-no-notification":
                    return [FakeItem("product-image-1.jpg Upload complete")]
                if "processing-queued" in selector:
                    return pending
                if "processing-error" in selector:
                    return []
                return []

        class FakeWait:
            def __init__(self, _d, _t):
                pass

            def until(self, cond):
                if cond(FakeDriver()):
                    return True
                raise TimeoutError("still pending")

        with self.assertRaisesRegex(sync_cn2bd.SyncError, "did not confirm upload"):
            sync_cn2bd._wait_for_image_upload(
                FakeDriver(),
                "product-image-1.jpg",
                By,
                FakeWait,
                TimeoutError,
                type("Stale", (Exception,), {}),
            )

    def test_second_ctrl_c_restores_default_handler_and_raises(self) -> None:
        sync_cn2bd._CANCEL_REQUESTED.clear()
        try:
            sync_cn2bd._request_cancel(2, None)
            self.assertTrue(sync_cn2bd._CANCEL_REQUESTED.is_set())
            with patch("sync_cn2bd.signal.signal") as mock_signal:
                with self.assertRaises(KeyboardInterrupt):
                    sync_cn2bd._request_cancel(2, None)
            mock_signal.assert_called_once()
        finally:
            sync_cn2bd._CANCEL_REQUESTED.clear()

    def test_rich_editor_resolver_supports_filament_v4_get_editor_and_state_sync(self) -> None:
        self.assertIn("_x_dataStack", sync_cn2bd._RICH_EDITOR_RESOLVER_JS)
        self.assertIn("data.getEditor", sync_cn2bd._RICH_EDITOR_RESOLVER_JS)
        self.assertIn("data.$getEditor", sync_cn2bd._RICH_EDITOR_RESOLVER_JS)

        class FakeControl:
            tag_name = "div"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else ""

        html = '<p><img src="https://cbu01.alicdn.com/a.jpg"></p>'
        observations = iter(
            [
                {"html": html, "stateSynced": False},
                {"html": html, "stateSynced": True},
            ]
        )

        class FakeDriver:
            def find_elements(self, _by, _value):
                return [FakeControl()]

            def execute_script(self, _script, *_args):
                return next(observations)

        class PollingWait:
            def __init__(self, _d, _t):
                pass

            def until(self, cond):
                if cond(FakeDriver()):
                    return True
                raise TimeoutError("state not synced")

        sync_cn2bd._verify_description_field(
            FakeDriver(), html, By, PollingWait, TimeoutError
        )

    def test_category_dropdown_scopes_to_aria_controls_panel_and_uses_text_content(self) -> None:
        events = []

        class FakeOption:
            text = ""

            def is_displayed(self):
                return True

            def get_attribute(self, name):
                return "Office shoes" if name == "textContent" else None

            def click(self):
                events.append("select")

        class FakePanel:
            def find_elements(self, _by, selector):
                events.append(f"panel:{selector}")
                if "role='option'" in selector:
                    return [FakeOption()]
                return []

        class FakeTrigger:
            tag_name = "button"
            expanded = "false"

            def is_displayed(self):
                return True

            def is_enabled(self):
                return True

            def get_attribute(self, name):
                if name == "aria-controls":
                    return "fi-select-panel-1"
                if name == "aria-expanded":
                    return self.expanded
                if name == "role":
                    return "combobox"
                return None

            def click(self):
                self.expanded = "true"
                events.append("open")

            def find_elements(self, _by, _value):
                return []

        class FakeDriver:
            def find_elements(self, by, value):
                if by == By.ID and value == "form.category_id":
                    return [FakeTrigger()]
                if by == By.ID and value == "fi-select-panel-1":
                    return [FakePanel()]
                return []

            def execute_script(self, script, *_args):
                if "scrollIntoView" in script:
                    events.append("scroll")
                return None

        sync_cn2bd._select_id_option(
            FakeDriver(),
            "form.category_id",
            "Office shoes",
            By,
            object,
        )
        self.assertIn("open", events)
        self.assertIn("select", events)
        self.assertTrue(any(e.startswith("panel:") for e in events))

    def test_resize_repeater_retries_when_livewire_resets_row_count(self) -> None:
        counts = iter([2, 1, 1, 2, 2, 3, 3])

        class FakeButton:
            text = "Add to images"

            def is_displayed(self):
                return True

            def click(self):
                pass

        class FakeContainer:
            def find_elements(self, _by, selector):
                if selector == "button":
                    return [FakeButton()]
                if selector == "input[type='file']":
                    return [object()] * next(counts, 3)
                return []

        class FakeDriver:
            current_url = "https://cn2bd.com/owner/products/create"

            def find_elements(self, _by, _value):
                return [FakeContainer()]

            def execute_script(self, *_args):
                return None

        wait_calls = 0

        class FakeWait:
            def __init__(self, _driver, _timeout):
                pass

            def until(self, _cond):
                nonlocal wait_calls
                wait_calls += 1
                if wait_calls == 1:
                    raise TimeoutError("livewire morph reset")
                return True

        with patch("sync_cn2bd.time.sleep"):
            sync_cn2bd._resize_repeater(
                FakeDriver(),
                "form.product-images::data::section",
                "input[type='file']",
                3,
                "Add to images",
                By,
                FakeWait,
                TimeoutError,
            )
        self.assertGreaterEqual(wait_calls, 2)

    def test_search_index_waits_past_transient_table_change_before_unverified(self) -> None:
        class FakeSearch:
            def get_attribute(self, name):
                if name == "wire:model.live.debounce.500ms":
                    return "tableSearch"
                return "SKY-999" if name == "value" else ""

            def send_keys(self, *_keys):
                pass

        class FakeCell:
            def __init__(self, text):
                self.text = text

        class FakeRow:
            def __init__(self, text):
                self._text = text

            def find_elements(self, _by, _tag):
                return [FakeCell(self._text)]

        class FakeTable:
            def __init__(self, text):
                self.text = text

        polls = 0

        class FakeDriver:
            current_url = "https://cn2bd.com/owner/products"

            def get(self, _url):
                pass

            def find_elements(self, _by, selector):
                nonlocal polls
                if selector == "table":
                    return [FakeTable("initial" if polls == 0 else "updating")]
                if selector == "table tbody tr":
                    return [FakeRow("SKY-999" if polls >= 2 else "OLD-SKU")]
                return []

            def find_element(self, _by, _tag):
                return FakeTable("body")

        class PollingWait:
            def __init__(self, _d, _t):
                pass

            def until(self, cond):
                nonlocal polls
                for _ in range(4):
                    polls += 1
                    res = cond(FakeDriver())
                    if res:
                        return res
                raise TimeoutError("timed out")

        with patch("sync_cn2bd._fill_table_search", return_value=FakeSearch()):
            found = sync_cn2bd._search_index(
                FakeDriver(),
                "https://cn2bd.com/owner/products",
                "SKY-999",
                By,
                type("Stale", (Exception,), {}),
                PollingWait,
                TimeoutError,
            )
        self.assertTrue(found)

    def test_seller_spec_pairs_and_bundle_price_rows(self) -> None:
        row = {
            "Seller ID": "V-99",
            "Seller Name": "Shoe Factory",
            "Seller Info": json.dumps(
                {
                    "id": "V-99",
                    "store_name": "Shoe Factory",
                    "level": 4.9,
                    "item_score": 4.8,
                    "delivery_score": 4.2,
                    "service_score": 4.5,
                }
            ),
            "Bundle Prices": json.dumps(
                [
                    {"min_qty": 1, "max_qty": "499", "unit_price": "315"},
                    {"min_qty": 500, "max_qty": "", "unit_price": "291"},
                ]
            ),
        }
        # Seller specs are opt-in (empty by default for clean CN2BD specifications).
        self.assertEqual(sync_cn2bd._seller_spec_pairs(row), [])
        pairs = dict(
            sync_cn2bd._seller_spec_pairs(
                row, include_identity=True, include_ratings=True
            )
        )
        self.assertEqual(pairs["Seller ID"], "V-99")
        self.assertEqual(pairs["Seller Store"], "Shoe Factory")
        self.assertEqual(pairs["Seller Level"], "4.9")
        tiers = sync_cn2bd._bundle_price_rows(row)
        self.assertEqual(
            tiers,
            [
                {
                    "min_qty": "1",
                    "max_qty": "499",
                    "unit_price_bdt": "315.00",
                    "customer_classification": "retail",
                },
                {
                    "min_qty": "500",
                    "max_qty": "",
                    "unit_price_bdt": "291.00",
                    "customer_classification": "wholesale",
                },
            ],
        )

    def test_fill_bundle_prices_populates_cn2bd_price_tiers(self) -> None:
        filled: dict[str, str] = {}
        selected_cls: list[str] = []

        class FakeInput:
            def __init__(self, field_id):
                self.field_id = field_id

            def get_attribute(self, name):
                return self.field_id if name == "id" else ""

            def click(self):
                pass

            def clear(self):
                pass

            def send_keys(self, value):
                filled[self.field_id] = value

        class FakeContainer:
            def find_elements(self, _by, _selector):
                return [
                    FakeInput("form.prices.r1.min_qty"),
                    FakeInput("form.prices.r2.min_qty"),
                ]

        class FakeDriver:
            def find_elements(self, by, value):
                if by == By.ID:
                    return [FakeInput(value)]
                return []

        class FakeSelect:
            def __init__(self, _el):
                pass

            def select_by_value(self, value):
                selected_cls.append(value)

        row = {
            "Bundle Prices": json.dumps(
                [
                    {"min_qty": 1, "max_qty": "499", "unit_price": "315"},
                    {"min_qty": 500, "max_qty": "", "unit_price": "291"},
                ]
            )
        }
        with patch("sync_cn2bd._resize_repeater", return_value=FakeContainer()):
            sync_cn2bd._fill_bundle_prices(
                FakeDriver(), row, By, FakeSelect, object, TimeoutError
            )
        self.assertEqual(filled["form.prices.r1.min_qty"], "1")
        self.assertEqual(filled["form.prices.r1.max_qty"], "499")
        self.assertEqual(filled["form.prices.r1.unit_price_bdt"], "315.00")
        self.assertEqual(filled["form.prices.r2.min_qty"], "500")
        self.assertEqual(filled["form.prices.r2.unit_price_bdt"], "291.00")
        self.assertNotIn("form.prices.r2.max_qty", filled)
        self.assertEqual(selected_cls, ["retail", "wholesale"])

    def test_ensure_shop_reuses_existing_creates_missing_and_respects_auto_create(self) -> None:
        parts = (object(), By, object(), RuntimeError, TimeoutError, RuntimeError, object())
        driver = type(
            "FakeDriver",
            (),
            {"get": lambda self, url: setattr(self, "current_url", url)},
        )()

        # 1. Existing shop found by code ("SKY") after name lookup returns False.
        seen: set[str] = set()
        searches: list[str] = []

        def fake_search_found_by_code(_driver, _url, term, *_args):
            searches.append(term)
            return term == "SKY"

        with (
            patch("sync_cn2bd._search_index", side_effect=fake_search_found_by_code),
            patch("sync_cn2bd._submit_form") as submit_form,
            redirect_stdout(StringIO()),
        ):
            name = sync_cn2bd._ensure_shop(
                driver, "China", "SKY", "https://cn2bd.com/owner", seen, parts
            )
        self.assertEqual(name, "China")
        self.assertEqual(searches, ["China", "SKY"])
        self.assertIn("china", seen)
        submit_form.assert_not_called()

        # 2. Missing shop auto-created on /owner/shops/create.
        seen2: set[str] = set()
        filled_fields: dict[str, str] = {}

        def fake_set_field_id(_driver, fid, val, *_args, **_kwargs):
            filled_fields[fid] = val

        with (
            patch("sync_cn2bd._search_index", return_value=False),
            patch("sync_cn2bd._set_field_id", side_effect=fake_set_field_id),
            patch("sync_cn2bd._submit_form") as submit_form,
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd._ensure_shop(
                driver, "New Shop", "NSH", "https://cn2bd.com/owner", seen2, parts
            )
        self.assertEqual(driver.current_url, "https://cn2bd.com/owner/shops/create")
        self.assertEqual(filled_fields["form.name"], "New Shop")
        self.assertEqual(filled_fields["form.code"], "NSH")
        self.assertEqual(filled_fields["form.status"], "active")
        submit_form.assert_called_once()

        # 3. auto_create=False skips creation.
        with (
            patch("sync_cn2bd._search_index", return_value=False),
            patch("sync_cn2bd._submit_form") as submit_form,
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd._ensure_shop(
                driver,
                "Missing",
                "MIS",
                "https://cn2bd.com/owner",
                set(),
                parts,
                auto_create=False,
            )
        submit_form.assert_not_called()

        # 4. session expired fails fast.
        with (
            patch(
                "sync_cn2bd._search_index",
                side_effect=sync_cn2bd.SyncError("CN2BD session expired"),
            ),
            self.assertRaisesRegex(sync_cn2bd.SyncError, "session expired"),
        ):
            sync_cn2bd._ensure_shop(
                driver, "China", "SKY", "https://cn2bd.com/owner", set(), parts
            )

    def test_fill_specifications_filters_internal_ids_by_default(self) -> None:
        recorded: list[tuple[str, str]] = []
        attrs: list[object] = []
        vals: list[object] = []

        class FakeSection:
            def find_elements(self, by, selector):
                if by == By.ID and selector == "form.specifications_json":
                    return [object()]
                if selector == "input[aria-label='Attribute']":
                    return attrs
                if selector == "input[aria-label='Value']":
                    return vals
                return []

        section = FakeSection()

        def fake_resize(_d, _container_id, _row_selector, count, *_a):
            attrs[:] = [f"attr_{i}" for i in range(count)]
            vals[:] = [f"val_{i}" for i in range(count)]
            return section

        def fake_set_control(el, value):
            recorded.append((str(el), value))

        row = {
            "Specifications": json.dumps(
                {
                    "Material": "Leather",
                    "Color": "Black",
                    "Heel Height": "3cm",
                    "SKU": "PRD-101",
                    "Shop ID": "SHP-1",
                    "Vendor ID": "VND-9",
                    "Seller ID": "SEL-2",
                    "Product ID": "101",
                    "Barcode": "1234567890",
                }
            ),
            "Seller ID": "SEL-2",
            "Seller Name": "Secret Store",
        }
        with (
            patch("sync_cn2bd._repeater_container", return_value=section),
            patch("sync_cn2bd._resize_repeater", side_effect=fake_resize),
            patch("sync_cn2bd._set_control_value", side_effect=fake_set_control),
        ):
            sync_cn2bd._fill_specifications(object(), row, By, object, TimeoutError)

        keys = [v for el, v in recorded if el.startswith("attr_")]
        values = [v for el, v in recorded if el.startswith("val_")]
        self.assertEqual(keys, ["Material", "Color", "Heel Height"])
        self.assertEqual(values, ["Leather", "Black", "3cm"])

        # Opt-in seller identity & ratings work when explicitly enabled.
        recorded.clear()
        with (
            patch("sync_cn2bd._repeater_container", return_value=section),
            patch("sync_cn2bd._resize_repeater", side_effect=fake_resize),
            patch("sync_cn2bd._set_control_value", side_effect=fake_set_control),
        ):
            sync_cn2bd._fill_specifications(
                object(),
                row,
                By,
                object,
                TimeoutError,
                field_mapping={
                    "exclude_internal_specs": True,
                    "include_seller_in_specs": True,
                    "include_seller_ratings_in_specs": False,
                },
            )
        opt_in_keys = [v for el, v in recorded if el.startswith("attr_")]
        self.assertIn("Seller ID", opt_in_keys)
        self.assertIn("Seller Store", opt_in_keys)
        self.assertNotIn("SKU", opt_in_keys)
        self.assertNotIn("Shop ID", opt_in_keys)

    def test_create_product_honors_field_mapping_toggles_and_source_override(self) -> None:
        set_fields: dict[str, str] = {}
        mapping = {
            "shop_name": "China",
            "exclude_internal_specs": True,
            "include_seller_in_specs": False,
            "include_seller_ratings_in_specs": False,
            "fields": {
                "form.barcode": {"enabled": False, "source": "Barcode"},
                "form.badge_text": {"enabled": True, "source": "Brand"},
                "form.specifications": {"enabled": False, "source": "Specifications"},
                "form.prices": {"enabled": False, "source": "Bundle Prices"},
                "form.variants": {"enabled": False, "source": "Variants"},
                "form.images": {"enabled": False, "source": "Images"},
                "form.description": {"enabled": False, "source": "Description HTML"},
            },
        }
        row = {
            "SKU": "PRD-77",
            "Product Name": "Mapped Shoe",
            "Short Description": "Short",
            "Price": "1200",
            "Original Price": "1500",
            "Barcode": "999",
            "GTIN": "",
            "Brand": "Apex",
            "Category": "Shoes",
            "Slug": "mapped-shoe",
            "Stock Quantity": "10",
            "MOQ": "1",
            "Weight": "0.5 kg",
            "SEO Title": "Mapped Shoe SEO",
            "SEO Description": "SEO Desc",
            "Seller Badges": "[]",
            "Source Data": "{}",
            "Images": "[]",
            "Specifications": "{}",
            "Variants": "[]",
            "Description": "Desc",
            "Description HTML": "<p>Desc</p>",
        }
        driver = type("FakeDriver", (), {"get": lambda self, _url: None})()
        parts = (object(), By, object(), RuntimeError, TimeoutError, RuntimeError, object())
        with (
            patch(
                "sync_cn2bd._set_field_id",
                side_effect=lambda _d, fid, val, *_a, **_kw: set_fields.__setitem__(fid, val),
            ),
            patch("sync_cn2bd._select_id_option"),
            patch("sync_cn2bd._select_shop_option") as sel_shop,
            patch("sync_cn2bd._fill_specifications") as fill_specs,
            patch("sync_cn2bd._fill_bundle_prices") as fill_prices,
            patch("sync_cn2bd._fill_variants") as fill_vars,
            patch("sync_cn2bd._upload_product_images") as upload_imgs,
            patch("sync_cn2bd._set_description_field") as set_desc,
            patch("sync_cn2bd._submit_form"),
            redirect_stdout(StringIO()),
        ):
            sync_cn2bd._create_product(
                driver,
                row,
                "Shoes",
                10,
                parts,
                field_mapping=mapping,
                shop_name="Custom Shop",
            )

        self.assertNotIn("form.barcode", set_fields)
        self.assertEqual(set_fields["form.badge_text"], "Apex")
        sel_shop.assert_called_once()
        self.assertEqual(sel_shop.call_args.args[1], "Custom Shop")
        fill_specs.assert_not_called()
        fill_prices.assert_not_called()
        fill_vars.assert_not_called()
        upload_imgs.assert_not_called()
        set_desc.assert_not_called()

    def test_fill_variants_uses_livewire_bulk_sync_without_clicking_add_340_times(self) -> None:
        captured: dict[str, object] = {}

        class FakeDriver:
            def execute_script(self, script, *args):
                if "comp.$wire.set('data.variants'" in script:
                    captured["payload"] = args[0]
                    return True
                if "__scrapyVariantsDone === true" in script:
                    return True
                if "valid: valid" in script:
                    payload = captured["payload"]
                    return {"err": None, "total": len(payload), "valid": len(payload)}
                return None

        class FakeWait:
            def __init__(self, _driver, timeout):
                captured["timeout"] = timeout

            def until(self, cond):
                return cond(FakeDriver())

        variants = [
            {"Color": f"C{i % 20}", "Size": str(30 + i % 17), "SKU": f"V-{i}", "Stock": "5", "Price": "250"}
            for i in range(340)
        ]
        row = {"SKU": "PRD-679426970543", "Variants": json.dumps(variants)}
        out = StringIO()
        with (
            patch("sync_cn2bd._expand_section"),
            patch("sync_cn2bd._resize_repeater") as resize_mock,
            redirect_stdout(out),
        ):
            sync_cn2bd._fill_variants(FakeDriver(), row, By, FakeWait, TimeoutError)

        # Single bulk Livewire write instead of 340 sequential repeater clicks!
        resize_mock.assert_not_called()
        payload = captured["payload"]
        self.assertEqual(len(payload), 340)
        self.assertEqual(payload["v-1"]["sku"], "V-0")
        self.assertEqual(payload["v-1"]["unit_price_bdt"], 250.0)
        self.assertEqual(payload["v-1"]["stock_qty"], 5)
        self.assertIsNone(payload["v-1"]["approx_weight_kg"])
        self.assertIn("340 with unit_price_bdt", out.getvalue())

    def test_variant_separates_attributes_image_weight_and_bundle_prices(self) -> None:
        row = {
            "SKU": "PRD-77",
            "Variants": json.dumps(
                [
                    {
                        "Color": "Black",
                        "Size": "40",
                        "SKU": "V-BLK-40",
                        "Stock": "12",
                        "Price": "850",
                        "Weight": "500 g",
                        "image": "https://cbu01.alicdn.com/black.jpg",
                        "bundle_prices": [
                            {"min_qty": 10, "max_qty": "49", "unit_price": "790"}
                        ],
                    }
                ]
            ),
            "Bundle Prices": json.dumps(
                [{"min_qty": 1, "max_qty": "9", "unit_price": "850"}]
            ),
        }
        variants = sync_cn2bd._variant_form_rows(row)
        v = variants[0]
        self.assertNotIn("image", v["name"].lower())
        self.assertNotIn("http", v["name"].lower())
        self.assertEqual(v["name"], "Color: Black / Size: 40")
        self.assertEqual(v["attributes"], {"Color": "Black", "Size": "40"})
        self.assertEqual(v["image"], "https://cbu01.alicdn.com/black.jpg")
        self.assertEqual(v["approx_weight_kg"], "0.5")
        self.assertEqual(v["price_bdt"], "850.00")

        lw = sync_cn2bd._variant_livewire_payload(variants)["v-1"]
        self.assertEqual(lw["attributes_json"], {"attributes": {"Color": "Black", "Size": "40"}})
        self.assertEqual(lw["unit_price_bdt"], 850.0)
        self.assertEqual(lw["approx_weight_kg"], 0.5)

        tiers = sync_cn2bd._bundle_price_rows(row)
        self.assertEqual(len(tiers), 2)
        self.assertNotIn("variant_sku", tiers[0])
        self.assertEqual(tiers[1]["variant_sku"], "V-BLK-40")

        summary = sync_cn2bd._variant_option_summary(row)
        self.assertEqual(summary, {"Color": ["Black"], "Size": ["40"]})

    def test_ensure_brand_creates_missing_and_skips_404_gracefully(self) -> None:
        parts = (object(), By, object(), RuntimeError, TimeoutError, RuntimeError, object())
        driver = type(
            "FakeDriver",
            (),
            {"current_url": "https://cn2bd.com/owner/brands", "title": "Brands", "get": lambda self, u: setattr(self, "current_url", u)},
        )()
        seen: set[str] = set()
        with (
            patch("sync_cn2bd._search_index", return_value=False),
            patch("sync_cn2bd._set_field_id") as set_field,
            patch("sync_cn2bd._submit_form") as submit,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(
                sync_cn2bd._ensure_brand(driver, "Apex", "https://cn2bd.com/owner", seen, parts),
                "Apex",
            )
        set_field.assert_called_once()
        submit.assert_called_once()
        self.assertIn("apex", seen)

        legacy = type(
            "LegacyDriver",
            (),
            {"current_url": "https://cn2bd.com/owner/brands", "title": "404 Not Found", "get": lambda self, u: None},
        )()
        self.assertEqual(
            sync_cn2bd._ensure_brand(legacy, "Apex", "https://cn2bd.com/owner", set(), parts),
            "",
        )

    def test_sync_prices_via_livewire_sets_variant_target(self) -> None:
        captured: dict[str, object] = {}

        class FakeDriver:
            def execute_script(self, script, *args):
                if "comp.$wire.set('data.prices'" in script:
                    captured["payload"] = args[0]
                    return True
                return True

        class FakeWait:
            def __init__(self, _d, _t):
                pass

            def until(self, cond):
                return cond(FakeDriver())

        tiers = [
            {"min_qty": "1", "max_qty": "9", "unit_price_bdt": "850.00", "customer_classification": "retail"},
            {"min_qty": "10", "max_qty": "", "unit_price_bdt": "790.00", "customer_classification": "wholesale", "variant_sku": "V-BLK-40"},
        ]
        self.assertTrue(sync_cn2bd._sync_prices_via_livewire(FakeDriver(), tiers, FakeWait, TimeoutError))
        payload = captured["payload"]
        self.assertIsNone(payload["p-1"]["variant_target"])
        self.assertEqual(payload["p-2"]["variant_target"], "V-BLK-40")
        self.assertEqual(payload["p-2"]["unit_price_bdt"], 790.0)


if __name__ == "__main__":
    unittest.main()
