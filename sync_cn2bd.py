#!/usr/bin/env python3
"""Create missing CN2BD categories and products from SkyBuy search results."""

import argparse
import ipaddress
import json
import mimetypes
import os
import re
import socket
import signal
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import scraper


OWNER_URL = "https://cn2bd.com/owner"
MAX_IMAGE_BYTES = 15 * 1024 * 1024
SEARCH_RESULT_WAIT_SECONDS = 20
REPEATER_WAIT_SECONDS = 30
ERROR_LOG_PATH = Path(__file__).resolve().with_name("worker_errors.log")
_ERROR_LOG_LOCK = threading.Lock()
_CANCEL_REQUESTED = threading.Event()


class SyncError(Exception):
    """Raised when a source record or owner-panel operation cannot be verified."""


def _request_cancel(_signal_number: int, _frame: Any) -> None:
    _CANCEL_REQUESTED.set()


def append_error_log(context: str, details: list[str]) -> Path:
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [f"[{timestamp}] {context}"]
    lines.extend(line.rstrip("\r\n") for line in details if line.strip())
    with _ERROR_LOG_LOCK:
        with ERROR_LOG_PATH.open("a", encoding="utf-8") as log_file:
            log_file.write("\n".join(lines) + "\n")
            log_file.flush()
            os.fsync(log_file.fileno())
    return ERROR_LOG_PATH


_NO_PARENT_CHECK = object()


def _parent_key(value: Any) -> str:
    normalized = _text(value or "")
    return "" if normalized in {"none", "no parent", "root"} else normalized

def build_rows(
    keyword: str,
    limit: int,
    workers: int,
    timeout: float,
    category_override: str | None,
    brand_override: str | None,
    skip_details: bool,
) -> list[dict[str, str]]:
    products = scraper.fetch_products(keyword, limit, workers, timeout)
    details = (
        None
        if skip_details
        else scraper.fetch_product_details_batch(products, workers, timeout)
    )
    return build_rows_from_products(
        products, details, keyword, category_override, brand_override
    )


def build_rows_from_products(
    products: list[dict[str, Any]],
    details: list[dict[str, Any] | None] | None,
    keyword: str,
    category_override: str | None = None,
    brand_override: str | None = None,
) -> list[dict[str, str]]:
    """Map and validate preselected products and their fetched details."""
    if details is not None and len(details) != len(products):
        raise SyncError("SkyBuy product and detail result counts do not match.")
    if details is not None:
        unavailable = [
            str(product.get("code") or "")
            for product, detail in zip(products, details)
            if detail is None
        ]
        if unavailable:
            for code in unavailable:
                print(
                    f"Warning: SkyBuy detail page unavailable for SKU {code}; "
                    "using listing data and leaving unavailable fields blank.",
                    file=sys.stderr,
                )
    rows = [
        scraper.product_to_row(
            product,
            keyword,
            details[index] if details is not None else None,
            category_override,
            brand_override,
        )
        for index, product in enumerate(products)
    ]
    _validate_rows(rows, keyword)
    return rows


def _validate_rows(rows: list[dict[str, str]], keyword: str) -> None:
    seen_skus: set[str] = set()
    for row in rows:
        sku = row.get("SKU", "").strip()
        issues: list[str] = []
        if not row["Product Name"].strip() or not sku:
            issues.append("missing product name or SKU")
        price = money_value(row.get("Price", ""))
        if not price or Decimal(price) <= 0:
            issues.append("missing selling price")
        if not category_path(row.get("Category", ""), keyword):
            issues.append("missing usable category")
        if sku in seen_skus:
            issues.append("duplicate SKU")
        if sku:
            seen_skus.add(sku)
        if issues:
            print(
                f"Warning: Product {sku or '(unknown SKU)'} has "
                f"{'; '.join(issues)}; it will be handled individually during upload.",
                file=sys.stderr,
            )


def _validate_upload_row(row: dict[str, str]) -> None:
    if not row.get("Product Name", "").strip():
        raise SyncError("SkyBuy product is missing its name.")
    if not row.get("SKU", "").strip():
        raise SyncError("SkyBuy product is missing its SKU.")
    price = money_value(row.get("Price", ""))
    if not price or Decimal(price) <= 0:
        raise SyncError("SkyBuy product has no valid selling price.")


def load_rows_file(path: Path, keyword: str) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8") as file:
            data = json.load(file)
    except json.JSONDecodeError as error:
        raise SyncError(f"Selected product rows in {path} are not valid JSON.") from error
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise SyncError("Selected product rows must be a JSON list of objects.")

    required = {
        "SKU",
        "Product Name",
        "Price",
        "Category",
        "Specifications",
        "Variants",
        "Images",
    }
    rows: list[dict[str, str]] = []
    for item in data:
        if not required.issubset(item):
            raise SyncError("Selected product row is missing required fields.")
        if any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in item.items()
        ):
            raise SyncError("Selected product row fields must all be strings.")
        rows.append(item)
    _validate_rows(rows, keyword)
    return rows


def category_names(value: str) -> list[str]:
    """Normalize a source category cell into its ordered category path."""
    if not value.strip():
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = value
    if isinstance(parsed, list):
        names = [str(item).strip() for item in parsed if str(item).strip()]
        return names
    if isinstance(parsed, dict):
        raise SyncError("A product category is structured data, not a category name.")
    name = str(parsed).strip()
    return [name] if name else []


def category_path(value: str, keyword: str) -> list[str]:
    """Use source hierarchy and add the search phrase as a child when needed."""
    names = category_names(value)
    if not names:
        names = [keyword.strip()]
    elif len(names) == 1 and _text(names[0]) != _text(keyword):
        phrase = keyword.strip()
        if phrase:
            names.append(phrase[:1].upper() + phrase[1:])
    return names


def _is_no_match_message(value: str) -> bool:
    body_text = _text(value)
    return any(
        phrase in body_text
        for phrase in (
            "no records found",
            "no results",
            "no matching",
            "no categories found",
            "no categories",
            "no products found",
            "no products",
            "nothing found",
            "no data",
        )
    )


def money_value(value: str) -> str:
    cleaned = re.sub(r"[^0-9.-]", "", value)
    if not cleaned:
        return ""
    try:
        return f"{Decimal(cleaned):.2f}"
    except InvalidOperation as error:
        raise SyncError(f"Invalid price in SkyBuy export: {value!r}") from error


def _safe_image_host(hostname: str) -> None:
    if not hostname or hostname.lower() in {"localhost", "localhost.localdomain"}:
        raise SyncError("Refusing to fetch an image from a local host.")
    try:
        addresses = {entry[4][0] for entry in socket.getaddrinfo(hostname, None)}
    except socket.gaierror as error:
        raise SyncError(f"Could not resolve product image host {hostname}.") from error
    if not addresses or any(
        not ipaddress.ip_address(address).is_global for address in addresses
    ):
        raise SyncError(f"Refusing to fetch a non-public image host: {hostname}")


def download_image(
    url: str, folder: Path, timeout: float, image_number: int = 1
) -> Path:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise SyncError("Product image URLs must use HTTPS.")
    _safe_image_host(parsed.hostname)

    class PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self, request, file_pointer, code, message, headers, new_url
        ):
            target = urllib.parse.urlparse(new_url)
            if target.scheme != "https" or not target.hostname:
                raise SyncError("Image download redirected to a non-HTTPS URL.")
            _safe_image_host(target.hostname)
            return super().redirect_request(
                request, file_pointer, code, message, headers, new_url
            )

    request = urllib.request.Request(
        url, headers={"User-Agent": "CN2BDSkyBuySync/1.0", "Accept": "image/*"}
    )
    try:
        opener = urllib.request.build_opener(PublicRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            final_url = urllib.parse.urlparse(response.geturl())
            if final_url.scheme != "https" or not final_url.hostname:
                raise SyncError("Image download redirected to a non-HTTPS URL.")
            content_type = response.headers.get_content_type()
            if content_type not in {
                "image/avif",
                "image/gif",
                "image/jpeg",
                "image/png",
                "image/webp",
            }:
                raise SyncError(f"Product image has unexpected type: {content_type}")
            data = response.read(MAX_IMAGE_BYTES + 1)
    except urllib.error.URLError as error:
        raise SyncError(f"Could not download product image: {error.reason}") from error
    if len(data) > MAX_IMAGE_BYTES:
        raise SyncError("Product image exceeds the 15 MiB upload limit.")
    suffix = mimetypes.guess_extension(content_type) or ".img"
    image_path = folder / f"product-image-{image_number}{suffix}"
    image_path.write_bytes(data)
    return image_path


def _selenium_components():
    try:
        from selenium import webdriver
        from selenium.common.exceptions import (
            StaleElementReferenceException,
            TimeoutException,
            WebDriverException,
        )
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import Select, WebDriverWait
    except ImportError as error:
        raise SyncError(
            "Selenium is required. Install project dependencies with "
            "`python3 -m pip install -r requirements.txt`."
        ) from error
    return (
        webdriver,
        By,
        Select,
        StaleElementReferenceException,
        TimeoutException,
        WebDriverException,
        WebDriverWait,
    )


def _text(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def _label_wrapper(driver: Any, labels: tuple[str, ...], By: Any) -> Any:
    target_names = {_text(label) for label in labels}
    for label in driver.find_elements(By.TAG_NAME, "label"):
        if _text(label.text) not in target_names:
            continue
        wrappers = label.find_elements(
            By.XPATH, "./ancestor::div[contains(@class, 'fi-fo-field-wrp')][1]"
        )
        if wrappers:
            return wrappers[0]
        field_id = label.get_attribute("for")
        if field_id:
            targets = driver.find_elements(By.ID, field_id)
            if targets:
                return targets[0]
        return label
    return None


def _set_field(
    driver: Any,
    labels: tuple[str, ...],
    value: str,
    By: Any,
    required: bool = False,
) -> bool:
    if not value:
        return False
    target = _label_wrapper(driver, labels, By)
    if target is None:
        if required:
            raise SyncError(f"Could not find required form field: {labels[0]}")
        return False
    controls = []
    if getattr(target, "tag_name", "") in {"input", "textarea"}:
        controls = [target]
    else:
        controls = target.find_elements(
            By.CSS_SELECTOR,
            "input:not([type=hidden]), textarea, [contenteditable='true']",
        )
    if not controls:
        if required:
            raise SyncError(f"Form field is not a text input: {labels[0]}")
        return False
    control = controls[0]
    if control.get_attribute("contenteditable") == "true":
        from selenium.webdriver.common.keys import Keys

        control.send_keys(Keys.CONTROL, "a")
    else:
        control.clear()
    control.send_keys(value)
    return True


def _set_field_id(
    driver: Any,
    field_id: str,
    value: str,
    By: Any,
    Select: Any,
    required: bool = False,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
) -> bool:
    if not value:
        return False
    targets = driver.find_elements(By.ID, field_id)
    if not targets:
        if required:
            raise SyncError(f"Could not find required CN2BD field id {field_id!r}.")
        return False
    control = _visible_field_control(targets, By)
    if control is None and WebDriverWait is not None:
        for target in targets:
            sections = target.find_elements(
                By.XPATH,
                "./ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
                "' fi-section ')][1]",
            )
            for section in sections:
                expand = next(
                    (
                        button
                        for button in section.find_elements(By.TAG_NAME, "button")
                        if button.is_displayed()
                        and button.get_attribute("aria-label") == "Expand section"
                    ),
                    None,
                )
                if expand is None:
                    continue
                expand.click()
                try:
                    WebDriverWait(driver, 10).until(
                        lambda browser: _visible_field_control(
                            browser.find_elements(By.ID, field_id), By
                        )
                    )
                except TimeoutException as error:
                    if not required:
                        control = None
                        continue
                    raise SyncError(
                        f"CN2BD field {field_id!r} remained hidden after expanding "
                        "its section."
                    ) from error
                control = _visible_field_control(
                    driver.find_elements(By.ID, field_id), By
                )
                break
            if control is not None:
                break
    if control is None:
        if not required:
            return False
        raise SyncError(
            f"CN2BD field {field_id!r} exists but is not visible and enabled."
        )
    if getattr(control, "tag_name", "") == "select":
        _select_text(control, value, field_id, By, Select)
        return True
    if control.get_attribute("contenteditable") == "true":
        from selenium.webdriver.common.keys import Keys

        control.send_keys(Keys.CONTROL, "a")
    else:
        control.clear()
    control.send_keys(value)
    return True


def _visible_field_control(targets: list[Any], By: Any) -> Any | None:
    for target in targets:
        if getattr(target, "tag_name", "") in {"input", "textarea", "select"} or (
            target.get_attribute("contenteditable") == "true"
        ):
            controls = [target]
        else:
            controls = target.find_elements(
                By.CSS_SELECTOR,
                "input:not([type=hidden]), textarea, select, "
                "[contenteditable='true']",
            )
        for control in controls:
            if control.is_displayed() and control.is_enabled():
                return control
    return None


def _mapping_value(values: dict[str, Any], *names: str) -> str:
    wanted = {_text(name) for name in names}
    for key, value in values.items():
        normalized_key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key))
        if _text(normalized_key) in wanted and value not in (None, ""):
            return str(value)
    return ""


def _json_cell(value: str, default: Any, label: str) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise SyncError(f"SkyBuy {label} is not valid JSON.") from error


def _shipping_category(value: str) -> str:
    normalized = _text(value)
    if normalized in {"standard", "standard category a", "category a"}:
        return "Standard (Category A)"
    if normalized in {
        "battery electronics",
        "battery electronics category b",
        "battery",
        "electronics",
        "category b",
    }:
        return "Battery / Electronics (Category B)"
    if normalized in {"liquid", "special", "liquid special"}:
        return "Liquid / Special"
    if normalized == "restricted":
        return "Restricted"
    return value


def _numeric_value(value: str) -> str:
    match = re.search(r"[0-9]+(?:[.,][0-9]+)*", value)
    if not match:
        return ""
    number = match.group(0)
    if "," in number and "." in number:
        if number.rfind(".") > number.rfind(","):
            number = number.replace(",", "")
        else:
            number = number.replace(".", "").replace(",", ".")
    elif "," in number:
        number = (
            number.replace(",", "")
            if len(number.rsplit(",", 1)[1]) == 3
            else number.replace(",", ".")
        )
    try:
        amount = Decimal(number)
    except InvalidOperation as error:
        raise SyncError(f"Invalid numeric source value: {value!r}") from error
    return f"{amount.normalize():f}"


def _select_text(
    control: Any, value: str, field_id: str, By: Any, Select: Any
) -> None:
    options = control.find_elements(By.TAG_NAME, "option")
    option = next(
        (item for item in options if _text(item.text) == _text(value)),
        None,
    )
    if option is None:
        raise SyncError(
            f"{value!r} is not an available option for CN2BD field {field_id!r}."
        )
    Select(control).select_by_visible_text(option.text)


def _weight_kg(value: str) -> str:
    match = re.search(
        r"([0-9]+(?:[.,][0-9]+)*)\s*(kg|kilograms?|g|grams?)?",
        value,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    number = match.group(1)
    if "," in number and "." in number:
        if number.rfind(".") > number.rfind(","):
            number = number.replace(",", "")
        else:
            number = number.replace(".", "").replace(",", ".")
    elif "," in number:
        number = (
            number.replace(",", "")
            if len(number.rsplit(",", 1)[1]) == 3
            else number.replace(",", ".")
        )
    try:
        amount = Decimal(number)
    except InvalidOperation as error:
        raise SyncError(f"Invalid weight in SkyBuy data: {value!r}") from error
    unit = (match.group(2) or "").lower()
    if unit in {"g", "gram", "grams"}:
        amount /= 1000
    return f"{amount.normalize():f}"


def product_form_values(row: dict[str, str]) -> dict[str, str]:
    specifications = _json_cell(row["Specifications"], {}, "specifications")
    source = _json_cell(row["Source Data"], {}, "source data")
    if not isinstance(specifications, dict) or not isinstance(source, dict):
        raise SyncError("SkyBuy specifications/source data are not JSON objects.")
    badges = _json_cell(row["Seller Badges"], [], "seller badges")
    if badges is None:
        badge_text = ""
    elif isinstance(badges, dict):
        badge_text = str(
            badges.get("name") or badges.get("label") or badges.get("text") or ""
        )
    elif isinstance(badges, list):
        badge_text = ", ".join(
            str(
                item.get("name")
                or item.get("label")
                or item.get("text")
                or ""
            )
            if isinstance(item, dict)
            else str(item)
            for item in badges
            if item
        )
    else:
        badge_text = str(badges)

    description = row.get("Description", "").strip()
    if re.search(r"<[a-z][^>]*>", description, flags=re.IGNORECASE):
        description, _ = scraper.parse_description_markup(description)
    if not description and row.get("Description HTML", "").strip():
        description, _ = scraper.parse_description_markup(row["Description HTML"])

    return {
        "form.name": row["Product Name"],
        "form.subtitle": row["Short Description"],
        "form.sku": row["SKU"],
        "form.barcode": row["Barcode"] or row["GTIN"],
        "form.brand": row["Brand"],
        "form.origin": _mapping_value(
            source, "origin", "origin country", "country of origin"
        )
        or _mapping_value(
            specifications, "origin", "origin country", "country of origin"
        ),
        "form.description": description,
        "form.slug": row["Slug"],
        "form.badge_text": badge_text,
        "form.base_price_bdt": money_value(row["Price"]),
        "form.compare_at_price_bdt": money_value(row["Original Price"]),
        "form.stock_qty": _numeric_value(row["Stock Quantity"]),
        "form.moq": _numeric_value(row["MOQ"]),
        "form.approx_weight_kg": _weight_kg(row["Weight"]),
        "form.packing_weight_kg": _weight_kg(
            _mapping_value(
                specifications,
                "packing weight",
                "packing weight per item",
                "package weight",
                "package weight per item",
            )
        ),
        "form.unit_type": _mapping_value(
            source, "unit type", "unit"
        )
        or _mapping_value(specifications, "unit type", "unit"),
        "form.shipping_category": _shipping_category(
            _mapping_value(source, "shipping category")
            or _mapping_value(specifications, "shipping category")
        ),
        "form.meta_title": row["SEO Title"],
        "form.meta_description": row["SEO Description"],
    }


def _normalized_description(value: Any) -> str:
    return " ".join(str(value or "").split())


def _verify_description_field(
    driver: Any,
    description: str,
    By: Any,
) -> None:
    targets = driver.find_elements(By.ID, "form.description")
    control = _visible_field_control(targets, By)
    if control is None:
        raise SyncError("CN2BD description field is not visible after filling.")
    actual = driver.execute_script(
        "return arguments[0].value ?? arguments[0].innerText ?? "
        "arguments[0].textContent ?? '';",
        control,
    )
    if _normalized_description(actual) != _normalized_description(description):
        raise SyncError(
            "CN2BD description does not match the complete SkyBuy description."
        )


def _select_named_option(
    driver: Any,
    field_label: str,
    name: str,
    By: Any,
    Select: Any,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
) -> None:
    target = _label_wrapper(driver, (field_label,), By)
    if target is None:
        raise SyncError(f"Could not find the required {field_label} field.")
    if getattr(target, "tag_name", "") == "select":
        Select(target).select_by_visible_text(name)
        return
    selects = target.find_elements(By.TAG_NAME, "select")
    if selects:
        Select(selects[0]).select_by_visible_text(name)
        return
    _open_dropdown(driver, target, name, By, field_label)
    option = _wait_for_dropdown_option(
        driver, name, By, field_label, WebDriverWait, TimeoutException
    )
    option.click()


def _open_dropdown(
    driver: Any,
    container: Any,
    name: str,
    By: Any,
    description: str,
) -> None:
    triggers = (
        [container] if _is_dropdown_trigger(container) else []
    ) + container.find_elements(
        By.CSS_SELECTOR,
        "button, [role='button'], [role='combobox'], "
        "[aria-haspopup='listbox'], input[aria-autocomplete]",
    )
    trigger = next(
        (
            item
            for item in triggers
            if item.is_displayed() and item.is_enabled()
        ),
        None,
    )
    if trigger is None:
        raise SyncError(
            f"{description} has no visible native select, button, or combobox."
        )
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
        trigger,
    )
    trigger.click()
    if getattr(trigger, "tag_name", "") in {"input", "textarea"}:
        trigger.clear()
        trigger.send_keys(name)


def _is_dropdown_trigger(element: Any) -> bool:
    tag_name = getattr(element, "tag_name", "").casefold()
    role = element.get_attribute("role")
    return (
        tag_name == "button"
        or role in {"button", "combobox"}
        or element.get_attribute("aria-haspopup") == "listbox"
        or bool(element.get_attribute("aria-autocomplete"))
    )


def _wait_for_dropdown_option(
    driver: Any,
    name: str,
    By: Any,
    description: str,
    WebDriverWait: Any | None,
    TimeoutException: Any | None,
) -> Any:
    def find_option(browser: Any) -> Any | None:
        options = browser.find_elements(
            By.CSS_SELECTOR, "[role='option'], button, li"
        )
        return next(
            (
                item
                for item in options
                if item.is_displayed() and _text(item.text) == _text(name)
            ),
            None,
        )

    option = find_option(driver)
    if option is not None:
        return option
    if WebDriverWait is not None and TimeoutException is not None:
        try:
            option = WebDriverWait(driver, 10).until(find_option)
        except TimeoutException as error:
            raise SyncError(
                f"{name!r} did not appear in the {description} dropdown."
            ) from error
        if option is not None:
            return option
    raise SyncError(f"{name!r} is not available in the {description} dropdown.")


def _select_id_option(
    driver: Any,
    field_id: str,
    name: str,
    By: Any,
    Select: Any,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
) -> None:
    targets = driver.find_elements(By.ID, field_id)
    if not targets:
        raise SyncError(f"Could not find CN2BD dropdown id {field_id!r}.")
    target = targets[0]
    if getattr(target, "tag_name", "") == "select":
        _select_text(target, name, field_id, By, Select)
        return
    containers = target.find_elements(
        By.XPATH, "./ancestor::div[contains(@class, 'fi-fo-field-wrp')][1]"
    )
    container = containers[0] if containers else target
    selects = container.find_elements(By.TAG_NAME, "select")
    if selects:
        _select_text(selects[0], name, field_id, By, Select)
        return
    _open_dropdown(
        driver, container, name, By, f"CN2BD dropdown id {field_id!r}"
    )
    option = _wait_for_dropdown_option(
        driver,
        name,
        By,
        f"CN2BD dropdown id {field_id!r}",
        WebDriverWait,
        TimeoutException,
    )
    option.click()


def _find_table_search(driver: Any, By: Any) -> Any:
    selectors = (
        ".fi-ta input.fi-ta-search-field",
        ".fi-ta input[type='search']",
        ".fi-ta input[placeholder*='Search']",
        ".fi-ta input[aria-label*='Search']",
    )
    for selector in selectors:
        matches = driver.find_elements(By.CSS_SELECTOR, selector)
        search = next(
            (
                item
                for item in matches
                if item.is_displayed() and item.is_enabled()
            ),
            None,
        )
        if search:
            return search
    fallback_selector = (
        ".fi-ta input:not([type='hidden']):not([type='checkbox'])"
    )
    fallback = [
        item
        for item in driver.find_elements(By.CSS_SELECTOR, fallback_selector)
        if item.is_displayed() and item.is_enabled()
    ]
    if len(fallback) == 1:
        return fallback[0]
    visible_inputs = []
    for item in fallback:
        attributes = (
            "type",
            "name",
            "id",
            "placeholder",
            "aria-label",
            "class",
        )
        visible_inputs.append(
            ", ".join(
                f"{attribute}={item.get_attribute(attribute)!r}"
                for attribute in attributes
                if item.get_attribute(attribute)
            )
        )
    raise SyncError(
        "Could not find a visible search field inside the CN2BD table "
        f"(visible input candidates: {visible_inputs or 'none'})."
    )


def _wait_for_table_search(
    driver: Any,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> Any:
    def find_search(browser: Any) -> Any:
        try:
            return _find_table_search(browser, By)
        except SyncError:
            return False

    try:
        return WebDriverWait(driver, SEARCH_RESULT_WAIT_SECONDS).until(find_search)
    except TimeoutException as error:
        try:
            _find_table_search(driver, By)
            discovery_detail = ""
        except SyncError as discovery_error:
            discovery_detail = f" {discovery_error}"
        raise SyncError(
            "Timed out waiting for a visible search field inside the CN2BD "
            f"table at {driver.current_url}.{discovery_detail}"
        ) from error


def _fill_table_search(
    driver: Any,
    search_term: str,
    By: Any,
    StaleElementReferenceException: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> Any:
    from selenium.webdriver.common.keys import Keys

    last_value = ""
    for attempt in range(2):
        search = _wait_for_table_search(
            driver, By, WebDriverWait, TimeoutException
        )
        try:
            search.click()
            search.send_keys(Keys.CONTROL, "a")
            search.send_keys(search_term)
            try:
                WebDriverWait(driver, 5).until(
                    lambda browser: _find_table_search(browser, By)
                    .get_attribute("value")
                    .strip()
                    == search_term
                )
                return _find_table_search(driver, By)
            except TimeoutException:
                current = _find_table_search(driver, By)
                last_value = current.get_attribute("value").strip()
                if last_value != search_term:
                    driver.execute_script(
                        "const input = arguments[0];"
                        "const value = arguments[1];"
                        "const setter = Object.getOwnPropertyDescriptor("
                        "HTMLInputElement.prototype, 'value').set;"
                        "setter.call(input, value);"
                        "input.dispatchEvent(new Event('input', {bubbles: true}));"
                        "input.dispatchEvent(new Event('change', {bubbles: true}));",
                        current,
                        search_term,
                    )
                WebDriverWait(driver, 8).until(
                    lambda browser: _find_table_search(browser, By)
                    .get_attribute("value")
                    .strip()
                    == search_term
                )
                return _find_table_search(driver, By)
        except StaleElementReferenceException:
            if attempt == 1:
                raise SyncError(
                    f"CN2BD replaced the table search control while entering "
                    f"{search_term!r}."
                )
        except TimeoutException as error:
            try:
                last_value = _find_table_search(
                    driver, By
                ).get_attribute("value").strip()
            except (SyncError, StaleElementReferenceException):
                last_value = ""
            if attempt == 1:
                raise SyncError(
                    f"CN2BD table search did not retain {search_term!r}; "
                    f"the current value is {last_value!r}."
                ) from error
    raise SyncError(
        f"CN2BD table search did not retain {search_term!r}; "
        f"the current value is {last_value!r}."
    )


def _search_index(
    driver: Any,
    url: str,
    search_term: str,
    By: Any,
    StaleElementReferenceException: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
    expected_parent: str | None | object = _NO_PARENT_CHECK,
) -> bool:
    driver.get(url)
    initial_tables = driver.find_elements(By.CSS_SELECTOR, "table")
    initial_table_text = initial_tables[0].text if initial_tables else ""
    search = _fill_table_search(
        driver,
        search_term,
        By,
        StaleElementReferenceException,
        WebDriverWait,
        TimeoutException,
    )
    from selenium.webdriver.common.keys import Keys

    search.send_keys(Keys.ENTER)

    def completed_search(browser: Any) -> str | None:
        try:
            if _is_no_match_message(browser.find_element(By.TAG_NAME, "body").text):
                return "empty"
            rows = browser.find_elements(By.CSS_SELECTOR, "table tbody tr")
            matching_rows = []
            for row in rows:
                cells = row.find_elements(By.TAG_NAME, "td")
                if any(_text(cell.text) == _text(search_term) for cell in cells):
                    matching_rows.append(row)
            if matching_rows:
                if expected_parent is _NO_PARENT_CHECK:
                    return "ambiguous" if len(matching_rows) > 1 else "match"
                matching_parents = [
                    _category_parent_name(browser, row, By)
                    for row in matching_rows
                ]
                if any(parent is None for parent in matching_parents):
                    return "parent_unverified" if len(matching_rows) == 1 else "ambiguous"
                expected = _parent_key(expected_parent)
                exact = [
                    parent for parent in matching_parents
                    if _parent_key(parent) == expected
                ]
                if len(exact) > 1:
                    return "ambiguous"
                if exact:
                    return "match"
                return "parent_mismatch"
            empty_states = browser.find_elements(
                By.CSS_SELECTOR, ".fi-ta-empty-state, [data-empty-state]"
            )
            if any(state.is_displayed() for state in empty_states):
                return "empty"
            if rows:
                tables = browser.find_elements(By.CSS_SELECTOR, "table")
                if tables and tables[0].text != initial_table_text:
                    return "unverified"
                return None
            tables = browser.find_elements(By.CSS_SELECTOR, "table")
            if tables and tables[0].text != initial_table_text:
                return "unverified"
            return None
        except StaleElementReferenceException:
            return None

    try:
        result = WebDriverWait(driver, SEARCH_RESULT_WAIT_SECONDS).until(
            completed_search
        )
    except TimeoutException as error:
        try:
            current_value = _find_table_search(driver, By).get_attribute("value").strip()
        except SyncError:
            current_value = ""
        if current_value != search_term:
            raise SyncError(
                f"CN2BD did not apply the search for {search_term!r}; "
                f"the current value is {current_value!r}."
            ) from error
        rows = driver.find_elements(By.CSS_SELECTOR, "table tbody tr")
        matching_rows = [
            row
            for row in rows
            if any(
                _text(cell.text) == _text(search_term)
                for cell in row.find_elements(By.TAG_NAME, "td")
            )
        ]
        if matching_rows:
            if expected_parent is _NO_PARENT_CHECK:
                return True
            parents = [
                _category_parent_name(driver, row, By) for row in matching_rows
            ]
            if any(parent is None for parent in parents):
                if len(matching_rows) == 1:
                    print(
                        f"CN2BD has one exact category named {search_term!r}, but "
                        "its table does not expose a parent; reusing that category."
                    )
                    return True
                raise SyncError(
                    f"CN2BD has multiple categories named {search_term!r}, but "
                    "the table does not expose parents to disambiguate them."
                ) from error
            if any(
                _parent_key(parent) == _parent_key(expected_parent)
                for parent in parents
            ):
                return True
            raise SyncError(
                f"CN2BD category {search_term!r} exists, but not under the "
                f"expected parent {expected_parent or '(root)'!r}."
            ) from error
        print(
            f"CN2BD returned no verifiable exact match for {search_term!r}; "
            "treating it as missing."
        )
        return False
    if result == "unverified":
        print(
            f"CN2BD search results did not contain an exact match for "
            f"{search_term!r}; treating it as missing."
        )
        return False
    if result == "ambiguous":
        raise SyncError(f"Multiple exact records found for {search_term!r}.")
    if result == "parent_mismatch":
        raise SyncError(
            f"CN2BD category {search_term!r} exists, but not under the "
            f"expected parent {expected_parent or '(root)'!r}."
        )
    if result == "parent_unverified":
        print(
            f"CN2BD has one exact category named {search_term!r}, but its table "
            "does not expose a parent; reusing that category."
        )
        return True
    return result == "match"


def _category_parent_name(driver: Any, row: Any, By: Any) -> str | None:
    parent_labels = {"parent", "parent category", "parent category name"}
    for attribute in ("data-parent-category", "data-parent"):
        value = row.get_attribute(attribute)
        if value is not None:
            return _text(value)

    tables = driver.find_elements(By.CSS_SELECTOR, "table")
    if not tables:
        return None
    headers = tables[0].find_elements(By.CSS_SELECTOR, "thead th")
    header_names = [_text(header.text) for header in headers]
    parent_index = next(
        (index for index, name in enumerate(header_names) if name in parent_labels),
        None,
    )
    cells = row.find_elements(By.TAG_NAME, "td")
    if parent_index is not None:
        if parent_index < len(cells):
            return _text(cells[parent_index].text)
        return ""
    for index, cell in enumerate(cells):
        label = _text(cell.get_attribute("data-label") or "")
        if label in parent_labels:
            return _text(cell.text)
    return None


def _submit_form(
    driver: Any,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
    StaleElementReferenceException: Any,
) -> None:
    buttons = driver.find_elements(By.TAG_NAME, "button")
    submit = next(
        (
            button
            for button in buttons
            if button.is_displayed()
            and (_text(button.text).startswith("create") or _text(button.text) == "save")
        ),
        None,
    )
    if submit is None:
        raise SyncError("Could not find a visible Create or Save button.")
    old_url = driver.current_url
    old_notifications = [
        item.text
        for item in driver.find_elements(
            By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
        )
    ]
    try:
        submit.click()
    except StaleElementReferenceException:
        pass

    def has_new_notification(browser: Any) -> bool:
        try:
            return bool(
                [
                    item
                    for item in browser.find_elements(
                        By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
                    )
                    if item.text not in old_notifications
                ]
            )
        except StaleElementReferenceException:
            return False

    try:
        WebDriverWait(driver, 15).until(
            lambda browser: browser.current_url != old_url
            or has_new_notification(browser)
        )
        if driver.current_url == old_url:
            try:
                notifications = [
                    _text(item.text)
                    for item in driver.find_elements(
                        By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
                    )
                    if item.is_displayed()
                ]
            except StaleElementReferenceException:
                notifications = []
            if not any(
                keyword in notification
                for notification in notifications
                for keyword in ("created", "saved", "success")
            ):
                raise SyncError(
                    "CN2BD showed a notification but did not confirm a successful save."
                )
        elif "/login" in driver.current_url:
            raise SyncError("CN2BD returned to the login page instead of saving the form.")
    except TimeoutException as error:
        try:
            alerts = [
                item.text
                for item in driver.find_elements(
                    By.CSS_SELECTOR, "[role='alert'], .fi-fo-field-wrp-error-message"
                )
                if item.is_displayed() and item.text.strip()
            ]
        except StaleElementReferenceException:
            alerts = []
        detail = "; ".join(alerts) or "The form did not confirm submission."
        raise SyncError(f"CN2BD did not confirm the save: {detail}") from error


def _create_category(
    driver: Any, name: str, parent: str | None, parts: tuple[Any, ...]
) -> None:
    _, By, _, _, TimeoutException, _, WebDriverWait = parts
    driver.get(f"{OWNER_URL}/categories/create")
    if not _set_field(driver, ("Category Name",), name, By, required=True):
        raise SyncError("Could not fill the Category Name field.")
    _set_field(
        driver,
        ("Slug",),
        scraper.make_slug(name, name),
        By,
        required=True,
    )
    if parent:
        _select_named_option(
            driver,
            "Parent Category",
            parent,
            By,
            parts[2],
            WebDriverWait,
            TimeoutException,
        )
    _submit_form(
        driver,
        By,
        WebDriverWait,
        TimeoutException,
        parts[3],
    )


def _cell_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return ""
    return str(value).strip()


def _variant_records(row: dict[str, str]) -> list[dict[str, Any]]:
    variants = _json_cell(row["Variants"], [], "variants")
    if variants is None:
        return []
    if isinstance(variants, dict):
        for key, value in variants.items():
            if _text(str(key)) in {"variants", "items", "rows"} and isinstance(
                value, list
            ):
                variants = value
                break
        else:
            variants = [variants]
    if not isinstance(variants, list):
        raise SyncError("SkyBuy variants must be a list of variant records.")
    records = []
    for item in variants:
        if isinstance(item, dict):
            records.append(item)
        elif isinstance(item, str) and item.strip():
            records.append({"name": item.strip()})
        else:
            raise SyncError("SkyBuy variants must contain named variant records.")
    return records


def _variant_form_rows(row: dict[str, str]) -> list[dict[str, str]]:
    records = _variant_records(row)
    result = []
    ignored_keys = {
        _text(name)
        for name in (
            "sku",
            "variant sku",
            "stock",
            "stock quantity",
            "stock qty",
            "quantity",
            "weight",
            "weight kg",
            "approx weight kg",
            "price",
            "price bdt",
            "unit price",
            "unit price bdt",
            "selling price",
            "sale price",
        )
    }
    for index, record in enumerate(records, start=1):
        name = _mapping_value(
            record, "name", "variant name", "title", "variant", "option", "value"
        )
        if not name:
            name = " / ".join(
                f"{key}: {_cell_text(value)}"
                for key, value in record.items()
                if _text(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key)))
                not in ignored_keys
                and _cell_text(value)
            )
        if not name:
            raise SyncError(f"SkyBuy variant {index} has no usable name or options.")
        sku = _mapping_value(record, "sku", "variant sku")
        if not sku:
            sku = f"{row['SKU']}-V{index}"
        stock = _mapping_value(
            record, "stock quantity", "stock qty", "stock", "quantity"
        )
        weight = _weight_kg(
            _mapping_value(record, "weight", "weight kg", "approx weight kg")
        )
        price = money_value(
            _mapping_value(
                record, "selling price", "sale price", "unit price", "price"
            )
        )
        result.append(
            {
                "name": name,
                "sku": sku,
                "stock_qty": _numeric_value(stock),
                "approx_weight_kg": weight,
                "price_bdt": price,
            }
        )
    return result


def _scroll_to_center(driver: Any, element: Any) -> None:
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
        element,
    )


def _repeater_container(driver: Any, container_id: str, By: Any) -> Any:
    matches = driver.find_elements(By.ID, container_id)
    if not matches:
        raise SyncError(f"Could not find CN2BD repeater id {container_id!r}.")
    return matches[0]


def _repeater_add_button(container: Any, label: str, By: Any) -> Any:
    button = next(
        (
            item
            for item in container.find_elements(By.TAG_NAME, "button")
            if item.is_displayed() and _text(item.text) == _text(label)
        ),
        None,
    )
    if button is None:
        raise SyncError(f"Could not find the {label!r} repeater control.")
    return button


def _resize_repeater(
    driver: Any,
    container_id: str,
    row_selector: str,
    target_count: int,
    add_label: str,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> Any:
    container = _repeater_container(driver, container_id, By)
    while len(container.find_elements(By.CSS_SELECTOR, row_selector)) < target_count:
        previous_count = len(container.find_elements(By.CSS_SELECTOR, row_selector))
        button = _repeater_add_button(container, add_label, By)
        _scroll_to_center(driver, button)
        button.click()
        try:
            WebDriverWait(driver, REPEATER_WAIT_SECONDS).until(
                lambda _browser: len(
                    _repeater_container(driver, container_id, By).find_elements(
                        By.CSS_SELECTOR, row_selector
                    )
                )
                > previous_count
            )
        except TimeoutException as error:
            current_count = len(
                _repeater_container(driver, container_id, By).find_elements(
                    By.CSS_SELECTOR, row_selector
                )
            )
            raise SyncError(
                f"CN2BD did not add a {add_label!r} row "
                f"(file inputs: {current_count}; expected more than "
                f"{previous_count}) at {driver.current_url}."
            ) from error
        container = _repeater_container(driver, container_id, By)
    while len(container.find_elements(By.CSS_SELECTOR, row_selector)) > target_count:
        previous_count = len(container.find_elements(By.CSS_SELECTOR, row_selector))
        delete_buttons = container.find_elements(
            By.CSS_SELECTOR, "button[aria-label='Delete']"
        )
        button = next((item for item in delete_buttons if item.is_displayed()), None)
        if button is None:
            raise SyncError(f"Could not remove an unused row in {container_id!r}.")
        _scroll_to_center(driver, button)
        button.click()
        try:
            WebDriverWait(driver, 10).until(
                lambda _browser: len(
                    _repeater_container(driver, container_id, By).find_elements(
                        By.CSS_SELECTOR, row_selector
                    )
                )
                < previous_count
            )
        except TimeoutException as error:
            raise SyncError(f"CN2BD did not remove an empty {container_id!r} row.") from error
        container = _repeater_container(driver, container_id, By)
    return container


def _expand_section(
    driver: Any,
    heading_id: str,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    headings = driver.find_elements(By.ID, heading_id)
    if not headings:
        raise SyncError(f"Could not find CN2BD section heading {heading_id!r}.")
    sections = headings[0].find_elements(
        By.XPATH,
        "./ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
        "' fi-section ')][1]",
    )
    if not sections:
        return
    expand = next(
        (
            button
            for button in sections[0].find_elements(By.TAG_NAME, "button")
            if button.get_attribute("aria-label") == "Expand section"
        ),
        None,
    )
    if expand is None:
        return
    expand.click()
    try:
        WebDriverWait(driver, 10).until(
            lambda _browser: any(
                button.get_attribute("aria-label") == "Collapse section"
                for button in sections[0].find_elements(By.TAG_NAME, "button")
            )
        )
    except TimeoutException as error:
        raise SyncError(f"Could not expand CN2BD section {heading_id!r}.") from error


def _set_control_value(control: Any, value: str) -> None:
    control.clear()
    control.send_keys(value)


def _fill_specifications(
    driver: Any,
    row: dict[str, str],
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    specifications = _json_cell(row["Specifications"], {}, "specifications")
    if not isinstance(specifications, dict):
        raise SyncError("SkyBuy specifications must be a JSON object.")
    pairs = [
        (_cell_text(key), _cell_text(value))
        for key, value in specifications.items()
        if _cell_text(key) and _cell_text(value)
    ]
    section = _repeater_container(
        driver, "form.specifications::data::section", By
    )
    table = section.find_elements(By.ID, "form.specifications_json")
    if not table:
        raise SyncError("Could not find the CN2BD specifications table.")
    row_selector = "input[aria-label='Attribute']"
    attributes = section.find_elements(By.CSS_SELECTOR, row_selector)
    if pairs:
        section = _resize_repeater(
            driver,
            "form.specifications::data::section",
            row_selector,
            len(pairs),
            "Add row",
            By,
            WebDriverWait,
            TimeoutException,
        )
        attributes = section.find_elements(By.CSS_SELECTOR, row_selector)
        values = section.find_elements(By.CSS_SELECTOR, "input[aria-label='Value']")
        if len(attributes) < len(pairs) or len(values) < len(pairs):
            raise SyncError("CN2BD did not expose all specification row inputs.")
        for index, (name, value) in enumerate(pairs):
            _set_control_value(attributes[index], name)
            _set_control_value(values[index], value)


def _fill_variants(
    driver: Any,
    row: dict[str, str],
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    variants = _variant_form_rows(row)
    _expand_section(
        driver,
        "form.product-variants::data::section-heading",
        By,
        WebDriverWait,
        TimeoutException,
    )
    container_id = "form.variants"
    row_selector = "input[id^='form.variants.'][id$='.name']"
    container = _resize_repeater(
        driver,
        container_id,
        row_selector,
        len(variants),
        "Add to variants",
        By,
        WebDriverWait,
        TimeoutException,
    )
    name_fields = container.find_elements(By.CSS_SELECTOR, row_selector)
    missing_price_fields = 0
    for index, variant in enumerate(variants):
        prefix = name_fields[index].get_attribute("id").rsplit(".", 1)[0]
        for suffix, value in variant.items():
            if not value:
                continue
            field_suffixes = {
                "price_bdt": (
                    "price_bdt",
                    "unit_price_bdt",
                    "base_price_bdt",
                    "price",
                )
            }.get(suffix, (suffix,))
            fields = next(
                (
                    matches
                    for field_suffix in field_suffixes
                    if (matches := driver.find_elements(
                        By.ID, f"{prefix}.{field_suffix}"
                    ))
                ),
                [],
            )
            if not fields:
                if suffix in {"name", "sku"}:
                    raise SyncError(
                        f"CN2BD variant row is missing its required "
                        f"{suffix!r} field."
                    )
                if suffix == "price_bdt":
                    missing_price_fields += 1
                continue
            _set_control_value(fields[0], value)
    if missing_price_fields:
        print(
            "Warning: CN2BD has no supported variant price field; skipped "
            f"variant prices for {missing_price_fields} variant(s) on {row['SKU']}."
        )


def _image_urls(row: dict[str, str]) -> list[str]:
    images = _json_cell(row["Images"], [], "images")
    if images is None:
        images = []
    if not isinstance(images, list):
        raise SyncError("SkyBuy images must be a JSON list.")
    urls = []
    for image in images:
        if isinstance(image, str):
            url = image.strip()
        elif isinstance(image, dict):
            url = _mapping_value(image, "url", "src", "image")
        else:
            url = ""
        if url and url not in urls:
            urls.append(url)
    primary = row["Image"].strip()
    if primary:
        urls = [primary] + [url for url in urls if url != primary]
    return urls


def _set_switch(
    driver: Any,
    button: Any,
    checked: bool,
    label: str,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    state = button.get_attribute("aria-checked")
    if state not in {"true", "false"}:
        raise SyncError(f"CN2BD {label} toggle does not expose its checked state.")
    if (state == "true") != checked:
        _scroll_to_center(driver, button)
        driver.execute_script("arguments[0].click();", button)
        expected_state = "true" if checked else "false"
        try:
            WebDriverWait(driver, 10).until(
                lambda _browser: button.get_attribute("aria-checked")
                == expected_state
            )
        except TimeoutException as error:
            raise SyncError(
                f"CN2BD {label} toggle did not change to {expected_state}."
            ) from error


def _remove_unused_wholesale_rows(
    driver: Any,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    _resize_repeater(
        driver,
        "form.prices",
        "input[id^='form.prices.'][id$='.min_qty']",
        0,
        "Add to prices",
        By,
        WebDriverWait,
        TimeoutException,
    )


def _upload_product_images(
    driver: Any,
    row: dict[str, str],
    timeout: float,
    By: Any,
    folder: Path,
    WebDriverException: Any,
    StaleElementReferenceException: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    urls = _image_urls(row)
    if not urls:
        raise SyncError(
            f"Product {row['SKU']!r} has no image, but CN2BD requires one."
        )
    paths = [
        download_image(url, folder, timeout, index)
        for index, url in enumerate(urls, start=1)
    ]
    container_id = "form.product-images::data::section"
    container = _repeater_container(driver, container_id, By)
    row_selector = "input[type='file']"
    container = _resize_repeater(
        driver,
        container_id,
        row_selector,
        len(paths),
        "Add to images",
        By,
        WebDriverWait,
        TimeoutException,
    )
    custom_switches = container.find_elements(
        By.CSS_SELECTOR, "button[id^='form.images.'][id$='.is_custom']"
    )
    if len(custom_switches) < len(paths):
        raise SyncError("CN2BD did not expose all Custom Upload switches.")
    custom_ids = [item.get_attribute("id") for item in custom_switches[: len(paths)]]
    for switch_id in custom_ids:
        controls = driver.find_elements(By.ID, switch_id)
        if not controls:
            raise SyncError("CN2BD refreshed a product image toggle unexpectedly.")
        _set_switch(
            driver, controls[0], True, "Custom Upload", WebDriverWait, TimeoutException
        )
    files = _repeater_container(driver, container_id, By).find_elements(
        By.CSS_SELECTOR, row_selector
    )
    if len(files) < len(paths):
        raise SyncError("CN2BD did not expose all product image upload inputs.")
    for index, path in enumerate(paths):
        for attempt in range(2):
            current_files = _repeater_container(
                driver, container_id, By
            ).find_elements(By.CSS_SELECTOR, row_selector)
            if len(current_files) <= index:
                raise SyncError(
                    f"CN2BD no longer exposes product image input {index + 1}."
                )
            try:
                current_files[index].send_keys(str(path))
                break
            except StaleElementReferenceException as error:
                if attempt == 1:
                    raise SyncError(
                        f"CN2BD kept replacing product image input {index + 1} "
                        f"for SKU {row['SKU']!r}."
                    ) from error
            except WebDriverException as error:
                raise SyncError(
                    f"Could not upload product image {index + 1} for "
                    f"SKU {row['SKU']!r}: {type(error).__name__}: {error}"
                ) from error
    container = _repeater_container(driver, container_id, By)
    primary_switches = container.find_elements(
        By.CSS_SELECTOR, "button[id^='form.images.'][id$='.is_primary']"
    )
    if len(primary_switches) < len(paths):
        raise SyncError("CN2BD did not expose all Primary switches.")
    primary_ids = [item.get_attribute("id") for item in primary_switches[: len(paths)]]
    for index, switch_id in enumerate(primary_ids):
        controls = driver.find_elements(By.ID, switch_id)
        if not controls:
            raise SyncError("CN2BD refreshed a product image toggle unexpectedly.")
        _set_switch(
            driver,
            controls[0],
            index == 0,
            "Primary",
            WebDriverWait,
            TimeoutException,
        )


def _create_product(
    driver: Any,
    row: dict[str, str],
    category: str,
    timeout: float,
    parts: tuple[Any, ...],
) -> None:
    (
        _,
        By,
        _,
        StaleElementReferenceException,
        TimeoutException,
        WebDriverException,
        WebDriverWait,
    ) = parts
    step = "opening the product form"
    try:
        values = product_form_values(row)
        if not values["form.description"].strip():
            if row.get("Description HTML", "").strip():
                print(
                    f"Warning: SkyBuy description for SKU {row['SKU']} contains "
                    "no readable text; leaving only the CN2BD text description "
                    "field blank."
                )
            else:
                print(
                    f"Warning: SkyBuy provided no description text for SKU "
                    f"{row['SKU']}; leaving the CN2BD description field blank."
                )
        driver.get(f"{OWNER_URL}/products/create")
        with tempfile.TemporaryDirectory(prefix="cn2bd-image-") as directory:
            for field_id, value in values.items():
                step = f"filling field {field_id!r}"
                _set_field_id(
                    driver,
                    field_id,
                    value,
                    By,
                    parts[2],
                    required=field_id in {
                        "form.name",
                        "form.sku",
                        "form.base_price_bdt",
                    }
                    or (field_id == "form.description" and bool(value)),
                    WebDriverWait=WebDriverWait,
                    TimeoutException=TimeoutException,
                )
                if field_id == "form.description" and value:
                    _verify_description_field(driver, value, By)
            step = "selecting the category"
            _select_id_option(
                driver,
                "form.category_id",
                category,
                By,
                parts[2],
                WebDriverWait,
                TimeoutException,
            )
            step = "filling specifications"
            _fill_specifications(
                driver, row, By, WebDriverWait, TimeoutException
            )
            step = "removing unused wholesale rows"
            _remove_unused_wholesale_rows(
                driver, By, WebDriverWait, TimeoutException
            )
            step = "filling variants"
            _fill_variants(
                driver, row, By, WebDriverWait, TimeoutException
            )
            step = "uploading images"
            _upload_product_images(
                driver,
                row,
                timeout,
                By,
                Path(directory),
                WebDriverException,
                StaleElementReferenceException,
                WebDriverWait,
                TimeoutException,
            )
            step = "submitting the product form"
            _submit_form(
                driver,
                By,
                WebDriverWait,
                TimeoutException,
                StaleElementReferenceException,
            )
    except WebDriverException as error:
        raise SyncError(
            f"Product SKU {row['SKU']!r} failed while {step} "
            f"at {driver.current_url}: {type(error).__name__}: {error}"
        ) from error
    except SyncError as error:
        if "slug has already been taken" in _text(str(error)):
            raise SyncError(
                f"Product SKU {row['SKU']!r} was not created: CN2BD rejected its "
                "slug as already taken. Treating this as a duplicate product; "
                "the worker will not alter the slug or retry."
            ) from error
        raise


def _login_with_credentials(
    driver: Any, username: str, password: str, By: Any
) -> None:
    email_fields = driver.find_elements(By.ID, "form.email")
    password_fields = driver.find_elements(By.ID, "form.password")
    if not email_fields or not password_fields:
        raise SyncError("CN2BD login page did not expose its expected sign-in fields.")
    email_fields[0].clear()
    email_fields[0].send_keys(username)
    password_fields[0].clear()
    password_fields[0].send_keys(password)
    submit = next(
        (
            button
            for button in driver.find_elements(By.CSS_SELECTOR, "form#form button[type='submit']")
            if button.is_displayed() and button.is_enabled()
        ),
        None,
    )
    if submit is None:
        raise SyncError("CN2BD login page did not expose its sign-in button.")
    submit.click()


def _ensure_category_path(
    driver: Any,
    path: list[str],
    owner_url: str,
    seen_categories: set[tuple[str, str | None]],
    parts: tuple[Any, ...],
) -> tuple[str, int]:
    _, By, _, StaleElementReferenceException, _, _, WebDriverWait = parts
    created_count = 0
    for index, name in enumerate(path):
        parent = path[index - 1] if index else None
        category = (name, parent)
        if category in seen_categories:
            continue
        print(f"Checking CN2BD category: {name}")
        exists = _search_index(
            driver,
            f"{owner_url}/categories",
            name,
            By,
            StaleElementReferenceException,
            WebDriverWait,
            parts[4],
        )
        if exists:
            print(
                f"Using existing CN2BD category: {name} "
                "(existing parent retained)."
            )
        else:
            print(f"Creating CN2BD category: {name}")
            _create_category(driver, name, parent, parts)
            created_count += 1
            print(f"Created CN2BD category: {name}")
        seen_categories.add(category)
    return path[-1], created_count


def run_sync(
    rows: list[dict[str, str]],
    keyword: str,
    timeout: float = 20,
    max_products: int | None = None,
    login_timeout: float = 300,
    username: str | None = None,
    password: str | None = None,
) -> None:
    if max_products is not None and max_products < 1:
        raise SyncError("The maximum product count must be positive.")
    if login_timeout < 1:
        raise SyncError("The login timeout must be positive.")
    username = username.strip() if username is not None else ""
    if bool(username) != bool(password):
        raise SyncError("Provide both CN2BD username and password, or leave both blank.")
    if max_products is not None:
        rows = rows[:max_products]
    parts = _selenium_components()
    (
        webdriver,
        By,
        _,
        StaleElementReferenceException,
        _,
        WebDriverException,
        WebDriverWait,
    ) = parts
    options = webdriver.ChromeOptions()
    options.add_argument("--start-maximized")
    driver = None
    owner_url = OWNER_URL
    try:
        driver = webdriver.Chrome(options=options)
        login_url = f"{owner_url}/login"
        driver.get(login_url)
        if username and password:
            _login_with_credentials(
                driver,
                username,
                password,
                By,
            )
        try:
            WebDriverWait(driver, login_timeout).until(
                lambda browser: "/login" not in browser.current_url
            )
        except parts[4] as error:
            raise SyncError(
                f"CN2BD login was not completed within {login_timeout:g} seconds; "
                "no records were synced. Check the credentials or complete any "
                "additional sign-in step in Chrome."
            ) from error

        seen_categories: set[tuple[str, str | None]] = set()
        created_categories = 0
        created_products = 0
        skipped_products = 0
        failed_products = 0
        cancelled = False
        recovery_error: WebDriverException | None = None
        for index, row in enumerate(rows, start=1):
            if _CANCEL_REQUESTED.is_set():
                cancelled = True
                print(
                    f"Cancellation requested; {len(rows) - index + 1} "
                    "product(s) remain unprocessed."
                )
                break
            sku = row.get("SKU", "").strip() or "(unknown SKU)"
            print(f"Checking CN2BD SKU: {sku}")
            try:
                generation_error = row.get("SKU Generation Error", "").strip()
                if generation_error:
                    raise SyncError(f"SKU generation failed: {generation_error}")
                _validate_upload_row(row)
                path = category_path(row["Category"], keyword)
                category, created_for_product = _ensure_category_path(
                    driver,
                    path,
                    owner_url,
                    seen_categories,
                    parts,
                )
                created_categories += created_for_product
                exists = _search_index(
                    driver,
                    f"{owner_url}/products",
                    sku,
                    By,
                    StaleElementReferenceException,
                    WebDriverWait,
                    parts[4],
                )
                if exists:
                    skipped_products += 1
                    print(f"Skipping existing product SKU: {sku}")
                    print(f"Product outcome: {sku} | skipped")
                    continue
                print(f"Creating product: {sku} - {row['Product Name']}")
                _create_product(driver, row, category, timeout, parts)
                created_products += 1
                print(f"Created product: {sku}")
                print(f"Product outcome: {sku} | created")
            except (SyncError, WebDriverException, OSError, ValueError) as error:
                normalized_error = _text(str(error))
                if "slug has already been taken" in normalized_error or (
                    "slug" in normalized_error and "already taken" in normalized_error
                ):
                    skipped_products += 1
                    print(f"Skipping duplicate product slug for SKU: {sku}")
                    print(f"Product outcome: {sku} | skipped")
                    continue

                failed_products += 1
                detail = f"{type(error).__name__}: {error}"
                print(f"Error: Product SKU {sku} failed: {detail}")
                print(f"Product outcome: {sku} | failed | {detail}")
                try:
                    append_error_log(
                        f"Product upload failed for {sku}",
                        [detail],
                    )
                except OSError as log_error:
                    print(
                        f"Error: Could not persist failure details for {sku}: "
                        f"{log_error}"
                    )
                try:
                    driver.get(owner_url)
                    if "/login" in driver.current_url:
                        raise SyncError(
                            "CN2BD returned to the login page while recovering."
                        )
                except (SyncError, WebDriverException) as error:
                    recovery_error = error if isinstance(error, WebDriverException) else None
                    print(
                        f"Error: Could not recover the CN2BD browser after {sku}: "
                        f"{type(error).__name__}: {error}"
                    )
                    break
        print(
            f"Sync complete: created {created_categories} categories/subcategories "
            f"and {created_products} product(s); skipped {skipped_products} "
            f"duplicate product(s); failed {failed_products} product(s)."
        )
        if recovery_error is not None:
            raise SyncError(
                "Upload stopped because the CN2BD browser could not be recovered; "
                "remaining products were not attempted."
            ) from recovery_error
        if failed_products or cancelled:
            reason = (
                f"{failed_products} product(s) failed"
                if failed_products
                else "upload was cancelled"
            )
            if cancelled and failed_products:
                reason += " and cancellation was requested"
            raise SyncError(f"Upload finished with {reason}.")
    except WebDriverException as error:
        raise SyncError(f"CN2BD browser automation failed: {error}") from error
    finally:
        if driver is not None:
            try:
                driver.quit()
            except WebDriverException as error:
                print(
                    "Warning: Could not close the CN2BD browser cleanly: "
                    f"{type(error).__name__}: {error}"
                )


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def owner_base_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value.strip())
    try:
        port = parsed.port
    except ValueError as error:
        raise argparse.ArgumentTypeError("must use a valid HTTPS port") from error
    if (
        parsed.scheme != "https"
        or parsed.hostname != "cn2bd.com"
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or not (parsed.path == "/owner" or parsed.path.startswith("/owner/"))
    ):
        raise argparse.ArgumentTypeError(
            "must be an HTTPS CN2BD owner URL, such as https://cn2bd.com/owner"
        )
    return "https://cn2bd.com/owner"


def export_rows(rows: list[dict[str, str]], output: Path) -> Path:
    try:
        with output.open("x", encoding="utf-8") as stream:
            json.dump(rows, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except FileExistsError as error:
        raise SyncError(
            f"Refusing to overwrite {output}; choose another --output path."
        ) from error
    return output


def read_login_credentials(stream: Any) -> tuple[str | None, str | None]:
    raw = stream.read(16 * 1024 + 1)
    if len(raw) > 16 * 1024:
        raise SyncError("Sign-in details from the manager exceeded the allowed size.")
    if not raw:
        return None, None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SyncError("Could not read sign-in details from the manager.") from error
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("username"), str)
        or not isinstance(payload.get("password"), str)
    ):
        raise SyncError("Sign-in details from the manager were incomplete.")
    username = payload["username"].strip()
    password = payload["password"]
    if not username or not password:
        raise SyncError("Sign-in details from the manager were incomplete.")
    return username, password


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch SkyBuy products and create missing CN2BD products."
    )
    parser.add_argument("--keyword", required=True, help="SkyBuy search phrase/category.")
    parser.add_argument("--limit", type=positive_int, default=0)
    parser.add_argument("--workers", type=positive_int, default=4)
    parser.add_argument("--timeout", type=positive_int, default=20)
    parser.add_argument("--category", help="Override the category for every product.")
    parser.add_argument("--brand", help="Fallback brand when SkyBuy has none.")
    parser.add_argument(
        "--owner-url",
        type=owner_base_url,
        default=OWNER_URL,
        help="CN2BD owner URL (default: https://cn2bd.com/owner).",
    )
    parser.add_argument("--skip-details", action="store_true")
    parser.add_argument(
        "--max-products",
        type=positive_int,
        help="Create at most this many products (useful for a small UI test).",
    )
    parser.add_argument(
        "--login-timeout",
        type=positive_int,
        default=300,
        help="Seconds to wait for sign-in in the Selenium browser.",
    )
    parser.add_argument("--credentials-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--managed-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Write the fetched products to JSON without opening Selenium.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("cn2bd_sync.json"),
        help="JSON export path used with --export-only (refuses to overwrite).",
    )
    parser.add_argument(
        "--input-rows",
        type=Path,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()
    if args.workers > 8:
        parser.error("--workers must be between 1 and 8")
    return args


def main() -> int:
    global OWNER_URL
    args = parse_args()
    _CANCEL_REQUESTED.clear()
    signal.signal(signal.SIGINT, _request_cancel)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_cancel)
    OWNER_URL = getattr(args, "owner_url", OWNER_URL)
    try:
        username, password = (
            read_login_credentials(sys.stdin)
            if getattr(args, "credentials_stdin", False)
            else (None, None)
        )
        input_rows = getattr(args, "input_rows", None)
        rows = (
            load_rows_file(input_rows, args.keyword)
            if input_rows
            else build_rows(
                args.keyword,
                args.limit,
                args.workers,
                args.timeout,
                args.category,
                args.brand,
                args.skip_details,
            )
        )
        print(f"Fetched {len(rows)} products from SkyBuy.")
        if rows:
            if args.export_only:
                output = export_rows(rows, args.output)
                print(f"Exported products to {output}")
            else:
                sync_options: dict[str, Any] = {
                    "max_products": args.max_products,
                    "login_timeout": args.login_timeout,
                }
                if username and password:
                    sync_options["username"] = username
                    sync_options["password"] = password
                run_sync(rows, args.keyword, args.timeout, **sync_options)
    except (scraper.ScrapeError, SyncError, OSError, ValueError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr)
        if not getattr(args, "managed_worker", False):
            try:
                log_path = append_error_log(
                    "Standalone worker failed", [f"Error: {error}"]
                )
            except OSError as log_error:
                print(
                    f"Could not persist error details to {ERROR_LOG_PATH}: "
                    f"{log_error}",
                    file=sys.stderr,
                )
            else:
                print(f"Error details saved to {log_path}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
