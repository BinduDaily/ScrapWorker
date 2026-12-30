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
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import field_mapping as _field_mapping_mod
import scraper


OWNER_URL = "https://cn2bd.com/owner"
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_ERROR_LOG_BYTES = 5 * 1024 * 1024
SEARCH_RESULT_WAIT_SECONDS = 20
REPEATER_WAIT_SECONDS = 30
ERROR_LOG_PATH = Path(__file__).resolve().with_name("worker_errors.log")
_ERROR_LOG_LOCK = threading.Lock()
_CANCEL_REQUESTED = threading.Event()


class SyncError(Exception):
    """Raised when a source record or owner-panel operation cannot be verified."""


def _request_cancel(_signal_number: int, _frame: Any) -> None:
    if _CANCEL_REQUESTED.is_set():
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        raise KeyboardInterrupt("Forced abort on second interrupt.")
    _CANCEL_REQUESTED.set()


def append_error_log(context: str, details: list[str]) -> Path:
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [f"[{timestamp}] {context}"]
    lines.extend(line.rstrip("\r\n") for line in details if line.strip())
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    with _ERROR_LOG_LOCK:
        try:
            if (
                ERROR_LOG_PATH.exists()
                and ERROR_LOG_PATH.stat().st_size >= MAX_ERROR_LOG_BYTES
            ):
                backup_path = ERROR_LOG_PATH.with_name(f"{ERROR_LOG_PATH.name}.1")
                os.replace(ERROR_LOG_PATH, backup_path)
                try:
                    os.chmod(backup_path, 0o600)
                except OSError:
                    pass
        except OSError:
            pass
        fd = os.open(
            ERROR_LOG_PATH,
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(ERROR_LOG_PATH, 0o600)
        except OSError:
            pass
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


def _validate_image_url(url: str, *, redirect: bool = False) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    try:
        port = parsed.port
    except ValueError as error:
        raise SyncError(
            "Image download redirected to an invalid URL port."
            if redirect
            else "Product image URL has an invalid port."
        ) from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise SyncError(
            "Image download redirected to a disallowed URL."
            if redirect
            else "Product image URLs must use HTTPS."
        )
    _safe_image_host(parsed.hostname)
    return parsed


def _has_valid_image_signature(data: bytes, content_type: str) -> bool:
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if content_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if content_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if content_type == "image/avif":
        return (
            len(data) >= 12
            and data[4:8] == b"ftyp"
            and data[8:12] in {b"avif", b"avis", b"mif1", b"msf1"}
        )
    return False


def download_image(
    url: str, folder: Path, timeout: float, image_number: int = 1
) -> Path:
    _validate_image_url(url, redirect=False)

    class PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self, request, file_pointer, code, message, headers, new_url
        ):
            _validate_image_url(new_url, redirect=True)
            return super().redirect_request(
                request, file_pointer, code, message, headers, new_url
            )

    request = urllib.request.Request(
        url, headers={"User-Agent": "CN2BDSkyBuySync/1.0", "Accept": "image/*"}
    )
    try:
        opener = urllib.request.build_opener(PublicRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            _validate_image_url(response.geturl(), redirect=True)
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
    if not _has_valid_image_signature(data, content_type):
        raise SyncError(
            f"Product image payload does not match declared type: {content_type}"
        )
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
        control.send_keys(value)
        return True
    if _js_set_value(driver, control, value):
        return True
    control.clear()
    control.send_keys(value)
    return True


_RICH_EDITOR_RESOLVER_JS = """
const findRichEditor = (element) => {
    const collectData = (node) => {
        const list = [];
        try {
            const alpineData = window.Alpine?.$data(node);
            if (alpineData) list.push(alpineData);
        } catch {
            // Alpine may not expose component data for every ancestor.
        }
        if (Array.isArray(node._x_dataStack)) {
            for (const stackItem of node._x_dataStack) {
                if (stackItem && typeof stackItem === "object") {
                    list.push(stackItem);
                }
            }
        }
        return list;
    };
    const candidates = [];
    let ownerData = null;
    for (let node = element; node; node = node.parentElement) {
        for (const data of collectData(node)) {
            if (!ownerData && (typeof data.getEditor === "function" || typeof data.$getEditor === "function")) {
                ownerData = data;
            }
            for (const getter of [data.getEditor, data.$getEditor]) {
                if (typeof getter === "function") {
                    try {
                        const resolved = getter.call(data);
                        if (resolved) candidates.push(resolved);
                    } catch {
                        // Editor may not be ready yet.
                    }
                }
            }
            candidates.push(
                data.editor,
                data.editorInstance,
                data.tiptap,
                data.quill,
                data.ckEditor,
                ...Object.values(data)
            );
        }
    }
    return { candidates, ownerData };
};
"""


def _js_click(driver: Any, element: Any) -> None:
    """Click via JS to bypass Filament v4 overlays/tooltips; fallback for test doubles."""
    execute = getattr(driver, "execute_script", None)
    if callable(execute) and execute("arguments[0].click(); return true;", element):
        return
    element.click()


def _js_set_value(driver: Any, element: Any, value: str) -> bool:
    """Set input/textarea value via native prototype setter to avoid slow/hanging send_keys."""
    execute = getattr(driver, "execute_script", None)
    if not callable(execute):
        return False
    return bool(
        execute(
            "const el = arguments[0];"
            "const val = arguments[1];"
            "if (!el) return false;"
            "const tag = (el.tagName || '').toLowerCase();"
            "const proto = tag === 'textarea' "
            "  ? HTMLTextAreaElement.prototype "
            "  : HTMLInputElement.prototype;"
            "const desc = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (desc && desc.set) { desc.set.call(el, val); } else { el.value = val; }"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "el.dispatchEvent(new Event('blur', {bubbles: true}));"
            "return true;",
            element,
            value,
        )
    )


def _set_field_id(
    driver: Any,
    field_id: str,
    value: str,
    By: Any,
    Select: Any,
    required: bool = False,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
    html_value: bool = False,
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
                _js_click(driver, expand)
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
        if html_value:
            insert_mode = driver.execute_script(
                _RICH_EDITOR_RESOLVER_JS
                + """
                const element = arguments[0];
                const content = arguments[1];
                const emitInput = (target) => {
                    target.dispatchEvent(new InputEvent("input", {
                        bubbles: true,
                        inputType: "insertFromPaste"
                    }));
                    target.dispatchEvent(new Event("change", { bubbles: true }));
                };
                const { candidates } = findRichEditor(element);
                const tiptap = candidates.find(
                    (candidate) => candidate?.commands?.setContent
                );
                if (tiptap) {
                    tiptap.commands.setContent(content, true);
                    emitInput(tiptap.view?.dom || element);
                    return "tiptap";
                }
                const quill = candidates.find(
                    (candidate) => candidate?.clipboard?.dangerouslyPasteHTML
                );
                if (quill) {
                    quill.clipboard.dangerouslyPasteHTML(content);
                    emitInput(quill.root || element);
                    return "quill";
                }
                const tinyMce = window.tinymce?.get(element.id);
                if (tinyMce?.setContent) {
                    tinyMce.setContent(content);
                    emitInput(tinyMce.getBody());
                    return "tinymce";
                }
                element.focus();
                const selection = window.getSelection();
                const range = document.createRange();
                range.selectNodeContents(element);
                selection.removeAllRanges();
                selection.addRange(range);
                if (document.execCommand("insertHTML", false, content)) {
                    emitInput(element);
                    return "execCommand";
                }
                return false;
                """,
                control,
                value,
            )
            if insert_mode is False:
                raise SyncError(
                    f"CN2BD field {field_id!r} does not expose a supported rich-text editor API."
                )
            return True
        from selenium.webdriver.common.keys import Keys

        control.send_keys(Keys.CONTROL, "a")
        control.send_keys(value)
        return True
    if _js_set_value(driver, control, value):
        return True
    control.clear()
    control.send_keys(value)
    return True


def _set_description_field(
    driver: Any,
    value: str,
    By: Any,
    Select: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
    *,
    required: bool,
) -> None:
    is_html = bool(re.search(r"<[a-z][^>]*>", value, flags=re.IGNORECASE))
    if is_html:
        value = scraper.sanitize_description_html(value)
    _set_field_id(
        driver,
        "form.description",
        value,
        By,
        Select,
        required=required,
        WebDriverWait=WebDriverWait,
        TimeoutException=TimeoutException,
        html_value=is_html,
    )
    if value:
        _verify_description_field(
            driver, value, By, WebDriverWait, TimeoutException
        )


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

    description_html = row.get("Description HTML", "").strip()
    description = row.get("Description", "").strip()
    if description_html:
        description = scraper.sanitize_description_html(description_html)
    elif re.search(r"<[a-z][^>]*>", description, flags=re.IGNORECASE):
        description = scraper.sanitize_description_html(description)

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


def _description_signature(
    markup: str,
    *,
    sanitize: bool = True,
) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    inspected = scraper.sanitize_description_html(markup) if sanitize else markup
    text, images = scraper.parse_description_markup(inspected)
    links = re.findall(
        r"<a\b[^>]*\bhref=\"([^\"]*)\"",
        inspected,
        flags=re.IGNORECASE,
    )
    meaningful_tags = (
        "blockquote", "caption", "h1", "h2", "h3", "h4", "hr", "li",
        "ol", "table", "tbody", "td", "th", "thead", "tr", "ul",
    )
    structure = []
    for tag in meaningful_tags:
        count = len(
            re.findall(rf"<{tag}(?:\s|/?>)", inspected, flags=re.IGNORECASE)
        )
        structure.append(f"{tag}:{count}")
    return (
        _normalized_description(text),
        tuple(images),
        tuple(links),
        tuple(structure),
    )


def _verify_description_field(
    driver: Any,
    description: str,
    By: Any,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
) -> None:
    is_html = bool(
        re.search(r"<[a-z][^>]*>", description, flags=re.IGNORECASE)
    )
    expected_signature = _description_signature(description) if is_html else None
    last_observation: tuple[Any, Any] | None = None

    def observe(browser: Any) -> bool:
        nonlocal last_observation
        targets = browser.find_elements(By.ID, "form.description")
        control = _visible_field_control(targets, By)
        if control is None:
            last_observation = (None, None)
            return False
        observed = browser.execute_script(
            _RICH_EDITOR_RESOLVER_JS
            + """
            const element = arguments[0];
            const { candidates, ownerData } = findRichEditor(element);
            const countDocImages = (node) => {
                if (!node || typeof node !== "object") return 0;
                let count = node.type === "image" ? 1 : 0;
                if (Array.isArray(node.content)) {
                    for (const child of node.content) count += countDocImages(child);
                }
                return count;
            };
            const checkStateSynced = (html) => {
                if (!ownerData || ownerData.state === undefined || ownerData.state === null) {
                    return true;
                }
                const state = ownerData.state;
                if (typeof state === "string") {
                    return state.length > 0 || html.length === 0;
                }
                if (typeof state === "object" && state.type === "doc") {
                    const expectedImgs = (html.match(/<img\\b/gi) || []).length;
                    if (expectedImgs > 0) {
                        return countDocImages(state) >= expectedImgs;
                    }
                    const textLen = JSON.stringify(state).replace(/[{}"\\[\\]:,]/g, "").length;
                    return textLen > 0;
                }
                return true;
            };
            const tiptap = candidates.find((candidate) => candidate?.getHTML);
            if (tiptap) {
                const html = tiptap.getHTML();
                return { html, stateSynced: checkStateSynced(html) };
            }
            const quill = candidates.find(
                (candidate) => candidate?.root?.innerHTML !== undefined
            );
            if (quill) {
                const html = quill.root.innerHTML;
                return { html, stateSynced: checkStateSynced(html) };
            }
            const ckEditor = candidates.find((candidate) => candidate?.getData);
            if (ckEditor) {
                const html = ckEditor.getData();
                return { html, stateSynced: checkStateSynced(html) };
            }
            const tinyMce = window.tinymce?.get(element.id);
            if (tinyMce?.getContent) {
                const html = tinyMce.getContent();
                return { html, stateSynced: checkStateSynced(html) };
            }
            const html = element.value ?? element.innerHTML ?? element.innerText ??
                element.textContent ?? "";
            return { html, stateSynced: true };
            """,
            control,
        )
        if isinstance(observed, dict):
            actual = observed.get("html", "")
            state_synced = bool(observed.get("stateSynced", True))
        else:
            actual = observed
            state_synced = True
        last_observation = (control, actual)
        if is_html:
            return (
                state_synced
                and _description_signature(str(actual or ""), sanitize=False)
                == expected_signature
            )
        return state_synced and (
            _normalized_description(actual) == _normalized_description(description)
        )

    if observe(driver):
        return
    if WebDriverWait is not None and TimeoutException is not None:
        try:
            WebDriverWait(driver, 8).until(observe)
            return
        except TimeoutException:
            pass

    if last_observation is None:
        observe(driver)
    if last_observation == (None, None):
        raise SyncError("CN2BD description field is not visible after filling.")

    actual = last_observation[1]
    if is_html:
        actual_signature = _description_signature(
            str(actual or ""), sanitize=False
        )
        if expected_signature is None:
            raise SyncError("Could not inspect the source rich description.")
        (
            expected_text,
            expected_images,
            expected_links,
            expected_structure,
        ) = expected_signature
        (
            actual_text,
            actual_images,
            actual_links,
            actual_structure,
        ) = actual_signature
        structure_changes = [
            f"{expected.split(':', 1)[0]} "
            f"{expected.split(':', 1)[1]}/{actual.split(':', 1)[1]}"
            for expected, actual in zip(expected_structure, actual_structure)
            if expected != actual
        ]
        detail = (
            f"text characters {len(actual_text)}/{len(expected_text)}, "
            f"images {len(actual_images)}/{len(expected_images)}, "
            f"image URLs match {actual_images == expected_images}, "
            f"links {len(actual_links)}/{len(expected_links)}"
            + (
                f", rich structure {', '.join(structure_changes)}"
                if structure_changes
                else ""
            )
        )
    else:
        detail = (
            f"text characters {len(_normalized_description(actual))}/"
            f"{len(_normalized_description(description))}"
        )
    if detail:
        raise SyncError(
            "CN2BD description does not match the complete SkyBuy description "
            f"({detail})."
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
) -> Any | None:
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
    get_attr = getattr(trigger, "get_attribute", None)
    if (
        callable(get_attr)
        and get_attr("aria-controls")
        and get_attr("aria-expanded") == "false"
    ):
        driver.execute_script("arguments[0].click();", trigger)
    if getattr(trigger, "tag_name", "") in {"input", "textarea"}:
        trigger.clear()
        trigger.send_keys(name)
    return trigger


def _is_dropdown_trigger(element: Any) -> bool:
    tag_name = getattr(element, "tag_name", "").casefold()
    role = element.get_attribute("role")
    return (
        tag_name == "button"
        or role in {"button", "combobox"}
        or element.get_attribute("aria-haspopup") == "listbox"
        or bool(element.get_attribute("aria-autocomplete"))
    )


def _dropdown_option_text(item: Any) -> str:
    text = _text(getattr(item, "text", ""))
    if text:
        return text
    return _text(item.get_attribute("textContent") or "")


def _wait_for_dropdown_option(
    driver: Any,
    name: str,
    By: Any,
    description: str,
    WebDriverWait: Any | None,
    TimeoutException: Any | None,
    panel_id: str | None = None,
) -> Any:
    wanted = _text(name)
    searched = False

    def search_scope(browser: Any) -> Any:
        if panel_id:
            panels = browser.find_elements(By.ID, panel_id)
            if panels:
                return panels[0]
        return browser

    def find_option(browser: Any) -> Any | None:
        nonlocal searched
        scope = search_scope(browser)
        try:
            options = scope.find_elements(
                By.CSS_SELECTOR, "[role='option'], button, li"
            )
            for item in options:
                try:
                    if item.is_displayed() and _dropdown_option_text(item) == wanted:
                        return item
                except Exception as error:
                    if type(error).__name__ == "StaleElementReferenceException":
                        continue
                    raise
            if panel_id and not searched:
                inputs = scope.find_elements(
                    By.CSS_SELECTOR,
                    "input[aria-label='Search'], input[placeholder*='search' i], input[type='search'], input[type='text']",
                )
                search_input = next(
                    (
                        inp
                        for inp in inputs
                        if inp.is_displayed() and inp.is_enabled()
                    ),
                    None,
                )
                if search_input is not None:
                    searched = True
                    search_input.clear()
                    search_input.send_keys(name)
        except Exception as error:
            if type(error).__name__ == "StaleElementReferenceException":
                return None
            raise
        return None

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
        By.XPATH,
        "./ancestor::div["
        "contains(concat(' ', normalize-space(@class), ' '), ' fi-select-input-ctn ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' fi-fo-field-wrp ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' fi-fo-field ')"
        "][1]",
    )
    container = containers[0] if containers else target
    selects = container.find_elements(By.TAG_NAME, "select")
    if selects:
        _select_text(selects[0], name, field_id, By, Select)
        return
    description = f"CN2BD dropdown id {field_id!r}"
    trigger = _open_dropdown(driver, container, name, By, description)
    trigger_attr = getattr(trigger, "get_attribute", None)
    target_attr = getattr(target, "get_attribute", None)
    panel_id = (
        trigger_attr("aria-controls")
        if callable(trigger_attr)
        else (target_attr("aria-controls") if callable(target_attr) else None)
    )
    option = _wait_for_dropdown_option(
        driver,
        name,
        By,
        description,
        WebDriverWait,
        TimeoutException,
        panel_id=panel_id,
    )
    if panel_id:
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
            option,
        )
    option.click()
    if (
        callable(trigger_attr)
        and panel_id
        and trigger_attr("aria-expanded") == "true"
    ):
        driver.execute_script("arguments[0].click();", option)


def _find_table_search(driver: Any, By: Any) -> Any:
    selectors = (
        ".fi-ta input.fi-ta-search-field",
        ".fi-ta input[type='search']",
        ".fi-ta input[placeholder*='Search']",
        ".fi-ta input[aria-label*='Search']",
        "main input[wire\\:model*='search']",
        "main input[x-model*='search']",
        "[role='search'] input",
        "input[type='search']",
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
    last_value = ""
    for attempt in range(2):
        search = _wait_for_table_search(
            driver, By, WebDriverWait, TimeoutException
        )
        try:
            _set_via_native_setter = callable(getattr(driver, "execute_script", None))
            if _set_via_native_setter:
                driver.execute_script(
                    "const input = arguments[0];"
                    "const value = arguments[1];"
                    "const setter = Object.getOwnPropertyDescriptor("
                    "HTMLInputElement.prototype, 'value').set;"
                    "setter.call(input, value);"
                    "input.dispatchEvent(new Event('input', {bubbles: true}));"
                    "input.dispatchEvent(new Event('change', {bubbles: true}));",
                    search,
                    search_term,
                )
            else:
                from selenium.webdriver.common.keys import Keys

                search.click()
                search.send_keys(Keys.CONTROL, "a")
                search.send_keys(search_term)
            try:
                WebDriverWait(driver, 8).until(
                    lambda browser: _find_table_search(browser, By)
                    .get_attribute("value")
                    .strip()
                    == search_term
                )
                return _find_table_search(driver, By)
            except TimeoutException:
                current = _find_table_search(driver, By)
                last_value = current.get_attribute("value").strip()
                if last_value != search_term and _set_via_native_setter:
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
    refresh_errors: tuple[type[BaseException], ...] = (
        TimeoutException,
        StaleElementReferenceException,
        RuntimeError,
        OSError,
    )
    try:
        from selenium.common.exceptions import WebDriverException as _WDE

        refresh_errors = refresh_errors + (_WDE,)
    except ImportError:
        pass

    search_error: SyncError | None = None
    for attempt in range(3):
        if attempt:
            try:
                driver.refresh()
            except refresh_errors:
                driver.get(url)
            time.sleep(1)
        else:
            driver.get(url)
        if "/login" in (getattr(driver, "current_url", "") or ""):
            raise SyncError(
                "CN2BD session expired (redirected to the login page)."
            )
        initial_tables = driver.find_elements(By.CSS_SELECTOR, "table")
        initial_table_text = initial_tables[0].text if initial_tables else ""
        try:
            search = _fill_table_search(
                driver,
                search_term,
                By,
                StaleElementReferenceException,
                WebDriverWait,
                TimeoutException,
            )
            search_error = None
            break
        except SyncError as error:
            if "/login" in (getattr(driver, "current_url", "") or ""):
                raise SyncError(
                    "CN2BD session expired (redirected to the login page)."
                ) from error
            search_error = error
    else:
        raise SyncError(
            f"CN2BD table search remained unavailable after 3 reload attempts "
            f"at {url}: {search_error}"
        ) from search_error
    from selenium.webdriver.common.keys import Keys

    search_wire_model = ""
    get_attr = getattr(search, "get_attribute", None)
    if callable(get_attr):
        search_wire_model = str(get_attr("wire:model.live.debounce.500ms") or get_attr("wire:model.live") or "")
    if not search_wire_model:
        search.send_keys(Keys.ENTER)

    unverified_since: float | None = None

    def completed_search(browser: Any) -> str | None:
        nonlocal unverified_since
        if "/login" in (getattr(browser, "current_url", "") or ""):
            return "session_expired"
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
                unverified_since = None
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
            tables = browser.find_elements(By.CSS_SELECTOR, "table")
            if tables and tables[0].text != initial_table_text:
                now = time.monotonic()
                if unverified_since is None:
                    unverified_since = now
                    return None
                if now - unverified_since >= 12.0:
                    return "unverified"
                return None
            unverified_since = None
            return None
        except StaleElementReferenceException:
            return None

    try:
        result = WebDriverWait(driver, SEARCH_RESULT_WAIT_SECONDS).until(
            completed_search
        )
    except TimeoutException as error:
        if "/login" in (getattr(driver, "current_url", "") or ""):
            raise SyncError(
                "CN2BD session expired (redirected to the login page)."
            ) from error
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
        raise SyncError(
            f"CN2BD search timed out without a verifiable match or empty state "
            f"for {search_term!r}; refusing to assume it is missing."
        ) from error
    if result == "session_expired":
        raise SyncError(
            "CN2BD session expired (redirected to the login page)."
        )
    if result == "unverified":
        raise SyncError(
            f"CN2BD search results for {search_term!r} were unverified (no exact "
            "match and no empty state); refusing to assume it is missing."
        )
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


def _find_existing_product(
    driver: Any,
    products_url: str,
    row: dict[str, str],
    sku: str,
    By: Any,
    StaleElementReferenceException: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> tuple[str, str] | None:
    """Check CN2BD for an existing product before creating categories or filling forms.

    Order:
    1. Slug
    2. Product Name / Title
    3. SKU
    """
    checks: list[tuple[str, str]] = []
    slug = str(row.get("Slug", "") or "").strip()
    title = str(row.get("Product Name", "") or "").strip()
    if slug:
        checks.append(("slug", slug))
    if title:
        checks.append(("title", title))
    if sku and sku != "(unknown SKU)":
        checks.append(("sku", sku))

    for kind, value in checks:
        try:
            found = _search_index(
                driver,
                products_url,
                value,
                By,
                StaleElementReferenceException,
                WebDriverWait,
                TimeoutException,
            )
        except SyncError as error:
            low = _text(str(error))
            if "session expired" in low:
                raise
            if kind in {"slug", "title"} and "multiple exact records" in low:
                return (kind, value)
            if kind in {"slug", "title"}:
                print(
                    f"Info: Pre-flight {kind} check for {sku} was inconclusive; "
                    "continuing to next duplicate check."
                )
                continue
            raise
        if found:
            return (kind, value)
    return None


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
    def find_submit() -> Any:
        for button in driver.find_elements(By.TAG_NAME, "button"):
            try:
                if button.is_displayed() and (
                    _text(button.text).startswith("create")
                    or _text(button.text) == "save"
                ):
                    return button
            except StaleElementReferenceException:
                continue
        return None

    submit = find_submit()
    if submit is None:
        raise SyncError("Could not find a visible Create or Save button.")
    old_url = driver.current_url or ""
    old_notifications: list[str] = []
    for item in driver.find_elements(
        By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
    ):
        try:
            old_notifications.append(item.text)
        except StaleElementReferenceException:
            continue
    _wait_for_livewire_idle(driver, By, timeout=3.0)
    _scroll_to_center(driver, submit)
    try:
        _js_click(driver, submit)
    except StaleElementReferenceException:
        pass

    def has_new_notification(browser: Any) -> bool:
        try:
            for item in browser.find_elements(
                By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
            ):
                txt = item.text
                if txt and txt not in old_notifications and "upload complete" not in _text(txt):
                    return True
            return False
        except StaleElementReferenceException:
            return False

    try:
        WebDriverWait(driver, 30).until(
            lambda browser: browser.current_url != old_url
            or has_new_notification(browser)
        )
        current_url = driver.current_url or ""
        if current_url == old_url:
            notifications: list[str] = []
            for item in driver.find_elements(
                By.CSS_SELECTOR,
                "[role='alert'], .fi-no-notification, .fi-fo-field-wrp-error-message, .fi-fo-field-error-message",
            ):
                try:
                    if item.is_displayed():
                        raw = item.text.strip()
                        if raw and raw not in old_notifications and "upload complete" not in _text(raw):
                            notifications.append(_text(raw))
                except StaleElementReferenceException:
                    continue
            if not any(
                keyword in notification
                for notification in notifications
                for keyword in ("created", "saved", "success")
            ):
                detail = "; ".join(notifications) or "no confirmation text"
                raise SyncError(
                    f"CN2BD showed a notification but did not confirm a successful save ({detail})."
                )
        elif "/login" in current_url:
            raise SyncError("CN2BD returned to the login page instead of saving the form.")
    except (TimeoutException, StaleElementReferenceException) as error:
        current_url = getattr(driver, "current_url", "") or ""
        if "/create" in old_url and "/edit" in current_url:
            return
        alerts: list[str] = []
        for item in driver.find_elements(
            By.CSS_SELECTOR,
            "[role='alert'], .fi-fo-field-wrp-error-message, .fi-fo-field-error-message, [data-validation-error]",
        ):
            try:
                if item.is_displayed() and item.text.strip():
                    raw = item.text.strip()
                    if "upload complete" not in _text(raw):
                        alerts.append(raw)
            except StaleElementReferenceException:
                continue
        detail = "; ".join(alerts) or "The form did not confirm submission."
        raise SyncError(f"CN2BD did not confirm the save: {detail}") from error


def _create_category(
    driver: Any, name: str, parent: str | None, parts: tuple[Any, ...]
) -> None:
    _, By, _, _, TimeoutException, _, WebDriverWait = parts
    driver.get(f"{OWNER_URL}/categories/create")
    if not _set_field(
        driver,
        ("Category Name", "Name"),
        name,
        By,
        required=True,
    ):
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


def _variant_form_rows(row: dict[str, str]) -> list[dict[str, Any]]:
    records = _variant_records(row)
    result: list[dict[str, Any]] = []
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
            "image",
            "image url",
            "image path",
            "thumbnail",
            "attributes",
            "bundle prices",
            "quantity ranges",
            "price tiers",
            "id",
            "variant id",
            "is active",
        )
    }
    for index, record in enumerate(records, start=1):
        structured_attrs: dict[str, str] = {}
        raw_attrs = record.get("attributes")
        if isinstance(raw_attrs, dict):
            for ak, av in raw_attrs.items():
                ak_text = str(ak or "").strip()
                av_text = _cell_text(av)
                if ak_text and av_text:
                    structured_attrs[ak_text] = av_text
        if not structured_attrs:
            for key, value in record.items():
                norm_key = _text(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key)))
                if norm_key in ignored_keys or norm_key in {"name", "variant name", "title", "variant", "option", "value"}:
                    continue
                val_text = _cell_text(value)
                if val_text and not isinstance(value, (dict, list)):
                    structured_attrs[str(key).strip()] = val_text
        name = _mapping_value(
            record, "name", "variant name", "title", "variant", "option", "value"
        )
        if not name:
            name = " / ".join(
                f"{key}: {val}"
                for key, val in structured_attrs.items()
                if val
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
        raw_image = record.get("image") or record.get("image_path") or record.get("image_url") or ""
        image_url = ""
        if isinstance(raw_image, dict):
            image_url = _mapping_value(raw_image, "url", "src", "large", "medium", "image")
        elif isinstance(raw_image, str):
            image_url = raw_image.strip()
        if image_url and not image_url.lower().startswith("https://"):
            if image_url.startswith("//"):
                image_url = f"https:{image_url}"
            else:
                image_url = ""
        raw_bundles = record.get("bundle_prices") or record.get("quantity_ranges") or []
        bundle_prices: list[dict[str, str]] = []
        if isinstance(raw_bundles, list):
            for tier in raw_bundles:
                if not isinstance(tier, dict):
                    continue
                min_qty = _cell_text(tier.get("min_qty") or tier.get("minimum_qty"))
                max_qty = _cell_text(tier.get("max_qty"))
                unit_p = money_value(
                    _cell_text(
                        tier.get("unit_price")
                        or tier.get("unit_price_bdt")
                        or tier.get("sale_price")
                        or tier.get("regular_price")
                        or tier.get("price")
                    )
                )
                if min_qty and unit_p:
                    bundle_prices.append(
                        {
                            "min_qty": min_qty,
                            "max_qty": max_qty,
                            "unit_price_bdt": unit_p,
                            "customer_classification": "retail" if min_qty == "1" else "wholesale",
                            "variant_sku": sku,
                        }
                    )
        result.append(
            {
                "name": name,
                "sku": sku,
                "stock_qty": _numeric_value(stock),
                "approx_weight_kg": weight,
                "price_bdt": price,
                "attributes": structured_attrs,
                "image": image_url,
                "bundle_prices": bundle_prices,
            }
        )
    return result


def _variant_option_summary(row: dict[str, str]) -> dict[str, list[str]]:
    """Collect ordered unique AttributeGroup -> [values] summary across product variants."""
    summary: dict[str, list[str]] = {}
    if not row.get("Variants"):
        return summary
    try:
        variants = _variant_form_rows(row)
    except SyncError:
        return summary
    for variant in variants:
        attrs = variant.get("attributes") or {}
        if not isinstance(attrs, dict):
            continue
        for group, value in attrs.items():
            g = str(group or "").strip()
            v = str(value or "").strip()
            if not g or not v:
                continue
            bucket = summary.setdefault(g, [])
            if v not in bucket:
                bucket.append(v)
    return summary


def _scroll_to_center(driver: Any, element: Any) -> None:
    execute = getattr(driver, "execute_script", None)
    if callable(execute):
        execute(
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


def _wait_for_livewire_idle(driver: Any, By: Any, timeout: float = 3.0) -> None:
    """Briefly wait for visible Livewire loading indicators to disappear."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            indicators = driver.find_elements(
                By.CSS_SELECTOR,
                "[wire\\:loading]:not([style*='display: none'])",
            )
            if not any(
                getattr(item, "is_displayed", lambda: False)()
                for item in indicators
            ):
                return
        except Exception:
            return
        time.sleep(0.1)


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
    count_label = "file inputs" if row_selector == "input[type='file']" else "rows"
    container = _repeater_container(driver, container_id, By)
    stale_retries = 0
    while len(container.find_elements(By.CSS_SELECTOR, row_selector)) < target_count:
        _wait_for_livewire_idle(driver, By, timeout=2.0)
        container = _repeater_container(driver, container_id, By)
        previous_count = len(container.find_elements(By.CSS_SELECTOR, row_selector))
        if previous_count >= target_count:
            break
        button = _repeater_add_button(container, add_label, By)
        _scroll_to_center(driver, button)
        _js_click(driver, button)
        try:
            WebDriverWait(driver, REPEATER_WAIT_SECONDS).until(
                lambda _browser: len(
                    _repeater_container(driver, container_id, By).find_elements(
                        By.CSS_SELECTOR, row_selector
                    )
                )
                > previous_count
            )
            stale_retries = 0
        except TimeoutException as error:
            current_count = len(
                _repeater_container(driver, container_id, By).find_elements(
                    By.CSS_SELECTOR, row_selector
                )
            )
            if stale_retries < 2 and current_count <= previous_count:
                stale_retries += 1
                time.sleep(0.4)
                container = _repeater_container(driver, container_id, By)
                continue
            raise SyncError(
                f"CN2BD did not add a {add_label!r} row "
                f"({count_label}: {current_count}; expected more than "
                f"{previous_count}) at {driver.current_url}."
            ) from error
        container = _repeater_container(driver, container_id, By)
    delete_retries = 0
    while len(container.find_elements(By.CSS_SELECTOR, row_selector)) > target_count:
        _wait_for_livewire_idle(driver, By, timeout=2.0)
        container = _repeater_container(driver, container_id, By)
        previous_count = len(container.find_elements(By.CSS_SELECTOR, row_selector))
        if previous_count <= target_count:
            break
        delete_buttons = container.find_elements(
            By.CSS_SELECTOR, "button[aria-label='Delete']"
        )
        button = next((item for item in delete_buttons if item.is_displayed()), None)
        if button is None:
            raise SyncError(f"Could not remove an unused row in {container_id!r}.")
        _scroll_to_center(driver, button)
        _js_click(driver, button)
        try:
            WebDriverWait(driver, 15).until(
                lambda _browser: len(
                    _repeater_container(driver, container_id, By).find_elements(
                        By.CSS_SELECTOR, row_selector
                    )
                )
                < previous_count
            )
            delete_retries = 0
        except TimeoutException as error:
            current_count = len(
                _repeater_container(driver, container_id, By).find_elements(
                    By.CSS_SELECTOR, row_selector
                )
            )
            if delete_retries < 2 and current_count >= previous_count:
                delete_retries += 1
                time.sleep(0.4)
                container = _repeater_container(driver, container_id, By)
                continue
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
    _wait_for_livewire_idle(driver, By, timeout=2.0)
    _scroll_to_center(driver, expand)
    _js_click(driver, expand)
    try:
        WebDriverWait(driver, 15).until(
            lambda _browser: any(
                button.get_attribute("aria-label") == "Collapse section"
                for button in sections[0].find_elements(By.TAG_NAME, "button")
            )
        )
    except TimeoutException:
        _js_click(driver, expand)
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


def _seller_spec_pairs(
    row: dict[str, str],
    *,
    include_identity: bool = False,
    include_ratings: bool = False,
) -> list[tuple[str, str]]:
    """Build optional seller specification pairs (excluded by default for clean specs)."""
    if not include_identity and not include_ratings:
        return []
    raw_info = row.get("Seller Info", "")
    info = _json_cell(raw_info, {}, "seller info") if raw_info else {}
    if not isinstance(info, dict):
        info = {}
    if not info:
        source_data = _json_cell(row.get("Source Data", ""), {}, "source data")
        if isinstance(source_data, dict) and isinstance(source_data.get("vendor"), dict):
            info = dict(source_data["vendor"])
    mapping: list[tuple[str, Any]] = []
    if include_identity:
        mapping.extend(
            (
                ("Seller ID", info.get("id") or row.get("Seller ID", "")),
                ("Seller Store", info.get("store_name") or info.get("name") or row.get("Seller Name", "")),
            )
        )
    if include_ratings:
        mapping.extend(
            (
                ("Seller Level", info.get("level")),
                ("Seller Item Score", info.get("item_score")),
                ("Seller Delivery Score", info.get("delivery_score")),
                ("Seller Service Score", info.get("service_score")),
            )
        )
    return [
        (label, _cell_text(val))
        for label, val in mapping
        if val not in (None, "") and _cell_text(val)
    ]


def _bundle_price_rows(row: dict[str, str]) -> list[dict[str, str]]:
    """Parse normalized wholesale/bundle price tiers for CN2BD form.prices."""
    raw_tiers = row.get("Bundle Prices", "")
    tiers = _json_cell(raw_tiers, [], "bundle prices") if raw_tiers else []
    if not isinstance(tiers, list):
        tiers = []
    if not tiers:
        source_data = _json_cell(row.get("Source Data", ""), {}, "source data")
        if isinstance(source_data, dict):
            ranges = source_data.get("quantity_ranges")
            if isinstance(ranges, list):
                tiers = scraper._extract_bundle_prices(source_data)
    result: list[dict[str, str]] = []
    for tier in tiers:
        if not isinstance(tier, dict):
            continue
        min_qty = _cell_text(tier.get("min_qty") or tier.get("minimum_qty"))
        max_qty = _cell_text(tier.get("max_qty"))
        unit_price = money_value(
            _cell_text(
                tier.get("unit_price")
                or tier.get("unit_price_bdt")
                or tier.get("sale_price")
                or tier.get("regular_price")
                or tier.get("price")
            )
        )
        if not min_qty or not unit_price:
            continue
        classification = str(tier.get("customer_classification") or "").strip().lower()
        if classification not in {"retail", "wholesale", "vip"}:
            classification = "retail" if min_qty == "1" else "wholesale"
        variant_sku = _cell_text(tier.get("variant_sku") or tier.get("variant_target"))
        entry: dict[str, str] = {
            "min_qty": min_qty,
            "max_qty": max_qty,
            "unit_price_bdt": unit_price,
            "customer_classification": classification,
        }
        if variant_sku:
            entry["variant_sku"] = variant_sku
        result.append(entry)
    if row.get("Variants"):
        try:
            for variant in _variant_form_rows(row):
                for v_tier in variant.get("bundle_prices") or []:
                    if isinstance(v_tier, dict):
                        result.append(dict(v_tier))
        except SyncError:
            pass
    return result


def _fill_specifications(
    driver: Any,
    row: dict[str, str],
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
    field_mapping: dict[str, Any] | None = None,
) -> None:
    specifications = _json_cell(row["Specifications"], {}, "specifications")
    if not isinstance(specifications, dict):
        raise SyncError("SkyBuy specifications must be a JSON object.")
    exclude_internal = (
        bool(field_mapping.get("exclude_internal_specs", True))
        if field_mapping is not None
        else True
    )
    include_seller = (
        bool(field_mapping.get("include_seller_in_specs", False))
        if field_mapping is not None
        else False
    )
    include_ratings = (
        bool(field_mapping.get("include_seller_ratings_in_specs", False))
        if field_mapping is not None
        else False
    )
    pairs = [
        (_cell_text(key), _cell_text(value))
        for key, value in specifications.items()
        if _cell_text(key)
        and _cell_text(value)
        and (not exclude_internal or not _field_mapping_mod.is_internal_spec_key(key))
    ]
    existing_keys = {key.casefold() for key, _ in pairs}
    for label, value in _seller_spec_pairs(
        row,
        include_identity=include_seller,
        include_ratings=include_ratings,
    ):
        if label.casefold() not in existing_keys:
            pairs.append((label, value))
            existing_keys.add(label.casefold())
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


def _variant_livewire_payload(variants: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    payload: dict[str, dict[str, Any]] = {}
    for index, variant in enumerate(variants, start=1):
        stock_raw = str(variant.get("stock_qty") or "").strip()
        try:
            stock_val: int = int(float(stock_raw)) if stock_raw else 0
        except ValueError:
            stock_val = 0
        weight_raw = str(variant.get("approx_weight_kg") or "").strip()
        try:
            weight_val: float | None = float(weight_raw) if weight_raw else None
        except ValueError:
            weight_val = None
        price_raw = str(variant.get("price_bdt") or "").strip()
        try:
            price_val: float | None = float(price_raw) if price_raw else None
        except ValueError:
            price_val = None
        entry: dict[str, Any] = {
            "name": str(variant.get("name") or "").strip(),
            "sku": str(variant.get("sku") or "").strip(),
            "unit_price_bdt": price_val,
            "stock_qty": stock_val,
            "approx_weight_kg": weight_val,
        }
        attrs = variant.get("attributes")
        if isinstance(attrs, dict) and attrs:
            entry["attributes_json"] = {"attributes": dict(attrs)}
        payload[f"v-{index}"] = entry
    return payload


def _upload_variant_images(
    driver: Any,
    variants: list[dict[str, Any]],
    folder: Path,
    timeout: float,
    By: Any,
    StaleElementReferenceException: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> int:
    """Download unique variant images in parallel and upload to matching image_path inputs."""
    urls_needed = list(
        dict.fromkeys(
            str(v.get("image") or "").strip()
            for v in variants
            if str(v.get("image") or "").strip().lower().startswith("https://")
        )
    )
    if not urls_needed:
        return 0
    inputs = driver.find_elements(
        By.CSS_SELECTOR,
        "input[id^='form.variants.'][id$='.image_path'] input[type='file'], "
        "[id^='form.variants.'][id$='.image_path'] input[type='file']",
    )
    if not inputs:
        return 0
    downloaded: dict[str, Path] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            url: pool.submit(download_image, url, folder, timeout, idx)
            for idx, url in enumerate(urls_needed, start=101)
        }
        for url, fut in futures.items():
            try:
                downloaded[url] = fut.result()
            except Exception as exc:
                print(f"Warning: Could not download variant image {url}: {exc}")
    uploaded = 0
    for idx, variant in enumerate(variants):
        url = str(variant.get("image") or "").strip()
        local_path = downloaded.get(url)
        if local_path is None:
            continue
        sku_key = str(variant.get("sku") or "").strip()
        row_inputs = driver.find_elements(
            By.CSS_SELECTOR,
            f"[id^='form.variants.v-{idx + 1}.image_path'] input[type='file'], "
            "input[type='file'][id*='variants']",
        )
        target = row_inputs[0] if row_inputs else (inputs[idx] if idx < len(inputs) else None)
        if target is None:
            continue
        try:
            target.send_keys(str(local_path))
            uploaded += 1
        except (StaleElementReferenceException, Exception) as exc:
            print(f"Warning: Variant image upload skipped for {sku_key}: {exc}")
    if uploaded:
        print(f"Info: Uploaded {uploaded} variant image(s).")
    return uploaded


def _sync_prices_via_livewire(
    driver: Any,
    tiers: list[dict[str, str]],
    WebDriverWait: Any,
    TimeoutException: Any,
) -> bool:
    """Bulk-write product & per-variant bundle price tiers into Livewire data.prices."""
    execute = getattr(driver, "execute_script", None)
    if not callable(execute):
        return False
    payload: dict[str, dict[str, Any]] = {}
    for index, tier in enumerate(tiers, start=1):
        try:
            min_qty = int(float(tier.get("min_qty") or 1))
        except ValueError:
            continue
        max_raw = str(tier.get("max_qty") or "").strip()
        try:
            max_qty = int(float(max_raw)) if max_raw else None
        except ValueError:
            max_qty = None
        try:
            price = float(tier.get("unit_price_bdt") or 0)
        except ValueError:
            continue
        payload[f"p-{index}"] = {
            "product_variant_id": None,
            "variant_target": tier.get("variant_sku") or None,
            "min_qty": min_qty,
            "max_qty": max_qty,
            "unit_price_bdt": price,
            "customer_classification": tier.get("customer_classification") or "wholesale",
            "is_active": True,
        }
    try:
        started = execute(
            "const rows = arguments[0];"
            "const comps = window.Livewire && typeof window.Livewire.all === 'function'"
            "  ? window.Livewire.all() : [];"
            "const comp = comps.find(c => c && c.$wire && c.$wire.data && 'prices' in c.$wire.data);"
            "if (!comp) return false;"
            "window.__scrapyPricesDone = false;"
            "comp.$wire.set('data.prices', rows, false);"
            "Promise.resolve(comp.$wire.$refresh())"
            "  .then(() => { window.__scrapyPricesDone = true; })"
            "  .catch(() => { window.__scrapyPricesDone = true; });"
            "return true;",
            payload,
        )
        if started is not True:
            return False
        WebDriverWait(driver, 20).until(
            lambda d: d.execute_script("return window.__scrapyPricesDone === true;")
        )
        return True
    except (TimeoutException, Exception):
        return False


def _sync_variants_via_livewire(
    driver: Any,
    variants: list[dict[str, str]],
    WebDriverWait: Any,
    TimeoutException: Any,
) -> bool:
    """Bulk-write variant rows into Filament/Livewire state in one round-trip.

    Avoids N sequential 'Add to variants' clicks (which crash Chrome on 300+
    variant products) and guarantees Livewire receives non-empty name/sku values.
    Returns True if handled via Livewire, False if caller should fall back to DOM.
    """
    execute = getattr(driver, "execute_script", None)
    if not callable(execute):
        return False
    payload = _variant_livewire_payload(variants)
    try:
        started = execute(
            "const rows = arguments[0];"
            "const comps = window.Livewire && typeof window.Livewire.all === 'function'"
            "  ? window.Livewire.all() : [];"
            "const comp = comps.find(c => c && c.$wire && c.$wire.data && 'variants' in c.$wire.data);"
            "if (!comp) return false;"
            "window.__scrapyVariantsDone = false;"
            "window.__scrapyVariantsErr = null;"
            "comp.$wire.set('data.variants', rows, false);"
            "Promise.resolve(comp.$wire.$refresh())"
            "  .then(() => { window.__scrapyVariantsDone = true; })"
            "  .catch(e => { window.__scrapyVariantsErr = String(e); window.__scrapyVariantsDone = true; });"
            "return true;",
            payload,
        )
        if started is not True:
            return False
        wait_seconds = max(20, min(60, 12 + len(variants) // 10))
        WebDriverWait(driver, wait_seconds).until(
            lambda d: d.execute_script("return window.__scrapyVariantsDone === true;")
        )
        result = execute(
            "const comps = window.Livewire.all();"
            "const comp = comps.find(c => c && c.$wire && c.$wire.data && 'variants' in c.$wire.data);"
            "const data = (comp && comp.$wire && comp.$wire.data && comp.$wire.data.variants) || {};"
            "const vals = Object.values(data);"
            "const valid = vals.filter(v => v && String(v.name || '').trim() && String(v.sku || '').trim()).length;"
            "return {err: window.__scrapyVariantsErr, total: vals.length, valid: valid};"
        )
    except (TimeoutException, Exception):
        return False
    if not isinstance(result, dict):
        return False
    if result.get("err"):
        return False
    expected = len(variants)
    return int(result.get("total", -1)) == expected and int(result.get("valid", -1)) == expected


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
    if variants:
        print(f"Info: Syncing {len(variants)} variant(s) via Livewire for {row['SKU']}...")
    t_var = time.monotonic()
    if _sync_variants_via_livewire(driver, variants, WebDriverWait, TimeoutException):
        if variants:
            priced = sum(1 for v in variants if v.get("price_bdt"))
            print(
                f"Info: Synced {len(variants)} variant(s) ({priced} with unit_price_bdt) in "
                f"{time.monotonic() - t_var:.1f}s for {row['SKU']}."
            )
        return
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
    execute = getattr(driver, "execute_script", None)
    for index, variant in enumerate(variants):
        prefix = name_fields[index].get_attribute("id").rsplit(".", 1)[0]
        for suffix, value in variant.items():
            if suffix in {"attributes", "image", "bundle_prices"} or not value or not isinstance(value, str):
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
            if callable(execute):
                execute(
                    "const input = arguments[0];"
                    "const value = arguments[1];"
                    "if (input && input.value !== value) {"
                    "  const setter = Object.getOwnPropertyDescriptor("
                    "    HTMLInputElement.prototype, 'value').set;"
                    "  setter.call(input, value);"
                    "}"
                    "if (input) {"
                    "  input.dispatchEvent(new Event('input', {bubbles: true}));"
                    "  input.dispatchEvent(new Event('change', {bubbles: true}));"
                    "  input.dispatchEvent(new Event('blur', {bubbles: true}));"
                    "}",
                    fields[0],
                    value,
                )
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


def _fill_bundle_prices(
    driver: Any,
    row: dict[str, str],
    By: Any,
    Select: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    tiers = _bundle_price_rows(row)
    if not tiers:
        _remove_unused_wholesale_rows(driver, By, WebDriverWait, TimeoutException)
        return
    if _sync_prices_via_livewire(driver, tiers, WebDriverWait, TimeoutException):
        v_count = sum(1 for t in tiers if t.get("variant_sku"))
        print(f"Info: Synced {len(tiers)} price tier(s) ({v_count} variant-specific).")
        return
    row_selector = "input[id^='form.prices.'][id$='.min_qty']"
    container = _resize_repeater(
        driver,
        "form.prices",
        row_selector,
        len(tiers),
        "Add to prices",
        By,
        WebDriverWait,
        TimeoutException,
    )
    min_fields = container.find_elements(By.CSS_SELECTOR, row_selector)
    if len(min_fields) < len(tiers):
        raise SyncError("CN2BD did not expose all wholesale price tier rows.")
    for index, tier in enumerate(tiers):
        prefix = min_fields[index].get_attribute("id").rsplit(".", 1)[0]
        for suffix in ("min_qty", "max_qty", "unit_price_bdt"):
            value = tier.get(suffix, "")
            if not value:
                continue
            matches = driver.find_elements(By.ID, f"{prefix}.{suffix}")
            if matches:
                _set_control_value(matches[0], value)
                if callable(getattr(driver, "execute_script", None)):
                    driver.execute_script(
                        "const input = arguments[0];"
                        "const value = arguments[1];"
                        "if (input && input.value !== value) {"
                        "  const setter = Object.getOwnPropertyDescriptor("
                        "    HTMLInputElement.prototype, 'value').set;"
                        "  setter.call(input, value);"
                        "}"
                        "if (input) {"
                        "  input.dispatchEvent(new Event('input', {bubbles: true}));"
                        "  input.dispatchEvent(new Event('change', {bubbles: true}));"
                        "}",
                        matches[0],
                        value,
                    )
        cls_matches = driver.find_elements(
            By.ID, f"{prefix}.customer_classification"
        )
        if cls_matches and tier.get("customer_classification"):
            cls_value = tier["customer_classification"]
            try:
                Select(cls_matches[0]).select_by_value(cls_value)
            except Exception:
                pass


def _select_shop_option(
    driver: Any,
    shop_name: str,
    By: Any,
    Select: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
) -> None:
    """Best-effort selection of the CN2BD storefront shop (e.g. 'skybuy')."""
    if not shop_name:
        return
    _wait_for_livewire_idle(driver, By, timeout=2.0)
    try:
        _select_id_option(
            driver,
            "form.shop_id",
            shop_name,
            By,
            Select,
            WebDriverWait,
            TimeoutException,
        )
    except SyncError as error:
        print(f"Warning: Could not select CN2BD shop {shop_name!r}: {error}")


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
    if len(urls) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(urls))) as pool:
            paths = list(
                pool.map(
                    lambda pair: download_image(pair[1], folder, timeout, pair[0]),
                    enumerate(urls, start=1),
                )
            )
    else:
        paths = [download_image(urls[0], folder, timeout, 1)]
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
        if _CANCEL_REQUESTED.is_set():
            raise SyncError("Upload cancelled while uploading product images.")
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
        _wait_for_image_upload(
            driver,
            path.name,
            By,
            WebDriverWait,
            TimeoutException,
            StaleElementReferenceException,
        )
        print(
            f"Uploaded product image {index + 1}/{len(paths)} "
            f"for {row['SKU']}."
        )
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


def _wait_for_image_upload(
    driver: Any,
    filename: str,
    By: Any,
    WebDriverWait: Any,
    TimeoutException: Any,
    StaleElementReferenceException: Any,
) -> None:
    expected_filename = _text(filename)
    toast_seen_at: float | None = None

    def upload_completed(browser: Any) -> bool:
        nonlocal toast_seen_at
        if _CANCEL_REQUESTED.is_set():
            return True
        try:
            notifications = browser.find_elements(
                By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
            )
            toast_complete = any(
                expected_filename in _text(notification.text)
                and "upload complete" in _text(notification.text)
                for notification in notifications
                if notification.is_displayed()
            )
            if toast_complete:
                now = time.monotonic()
                if toast_seen_at is None:
                    toast_seen_at = now
                error_items = browser.find_elements(
                    By.CSS_SELECTOR,
                    ".filepond--item[data-filepond-item-state='processing-error']",
                )
                if any(
                    expected_filename in _text(getattr(item, "text", ""))
                    or not _text(getattr(item, "text", ""))
                    for item in error_items
                ):
                    raise SyncError(
                        f"CN2BD failed to attach uploaded image {filename!r}."
                    )
                pending_items = browser.find_elements(
                    By.CSS_SELECTOR,
                    ".filepond--item[data-filepond-item-state='processing'], "
                    ".filepond--item[data-filepond-item-state='processing-queued']",
                )
                if pending_items and (now - toast_seen_at) < 4.0:
                    return False
                return True
            complete_items = browser.find_elements(
                By.CSS_SELECTOR,
                ".filepond--item[data-filepond-item-state='processing-complete']",
            )
            if any(
                expected_filename in _text(item.text) for item in complete_items
            ):
                return True
            return False
        except StaleElementReferenceException:
            return False

    try:
        WebDriverWait(driver, 45).until(upload_completed)
    except TimeoutException as error:
        messages = [
            _text(item.text)
            for item in driver.find_elements(
                By.CSS_SELECTOR, "[role='alert'], .fi-no-notification"
            )
            if item.is_displayed() and item.text.strip()
        ]
        detail = "; ".join(messages) or "No upload-complete notification appeared."
        raise SyncError(
            f"CN2BD did not confirm upload of {filename!r}: {detail}"
        ) from error
    if _CANCEL_REQUESTED.is_set():
        raise SyncError("Upload cancelled while waiting for image upload.")


def _derive_shop_code(shop_name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", str(shop_name or "")).upper()
    return (cleaned[:6] or "SHOP")


def _ensure_shop(
    driver: Any,
    shop_name: str,
    shop_code: str,
    owner_url: str,
    seen_shops: set[str],
    parts: tuple[Any, ...],
    *,
    auto_create: bool = True,
) -> str:
    """Check CN2BD /shops for an existing shop (by name or code); create if missing."""
    name = str(shop_name or "").strip()
    if not name:
        return ""
    code = str(shop_code or "").strip().upper() or _derive_shop_code(name)
    cache_key = name.casefold()
    if cache_key in seen_shops:
        return name

    _, By, Select, StaleElementReferenceException, TimeoutException, _, WebDriverWait = parts
    shops_url = f"{owner_url}/shops"
    found = False
    for term in (name, code):
        if not term:
            continue
        try:
            if _search_index(
                driver,
                shops_url,
                term,
                By,
                StaleElementReferenceException,
                WebDriverWait,
                TimeoutException,
            ):
                found = True
                break
        except SyncError as error:
            low = _text(str(error))
            if "session expired" in low:
                raise
            if "multiple exact records" in low:
                found = True
                break
            print(f"Info: Shop check for {term!r} was inconclusive: {error}")

    if found:
        print(f"Using existing CN2BD shop: {name} ({code}).")
        seen_shops.add(cache_key)
        return name

    if not auto_create:
        print(f"Warning: CN2BD shop {name!r} not found and auto-create is disabled.")
        return name

    print(f"Creating CN2BD shop: {name} ({code})")
    driver.get(f"{shops_url}/create")
    _set_field_id(
        driver,
        "form.name",
        name,
        By,
        Select,
        required=True,
        WebDriverWait=WebDriverWait,
        TimeoutException=TimeoutException,
    )
    _set_field_id(
        driver,
        "form.code",
        code,
        By,
        Select,
        required=True,
        WebDriverWait=WebDriverWait,
        TimeoutException=TimeoutException,
    )
    try:
        _set_field_id(
            driver,
            "form.status",
            "active",
            By,
            Select,
            required=False,
            WebDriverWait=WebDriverWait,
            TimeoutException=TimeoutException,
        )
    except SyncError:
        pass
    _submit_form(
        driver, By, WebDriverWait, TimeoutException, StaleElementReferenceException
    )
    print(f"Created CN2BD shop: {name} ({code}).")
    seen_shops.add(cache_key)
    return name


def _ensure_brand(
    driver: Any,
    brand_name: str,
    owner_url: str,
    seen_brands: set[str],
    parts: tuple[Any, ...],
) -> str:
    """Check CN2BD /brands for an existing brand; create if missing (graceful on legacy sites)."""
    name = str(brand_name or "").strip()
    if not name:
        return ""
    cache_key = name.casefold()
    if cache_key in seen_brands:
        return name

    _, By, Select, StaleElementReferenceException, TimeoutException, _, WebDriverWait = parts
    brands_url = f"{owner_url}/brands"
    try:
        driver.get(brands_url)
        cur = str(getattr(driver, "current_url", "") or "").lower()
        title = str(getattr(driver, "title", "") or "").lower()
        if "/login" in cur:
            raise SyncError("CN2BD session expired (redirected to the login page).")
        if "404" in title or "not found" in title:
            return ""
        found = _search_index(
            driver,
            brands_url,
            name,
            By,
            StaleElementReferenceException,
            WebDriverWait,
            TimeoutException,
        )
    except SyncError as error:
        low = _text(str(error))
        if "session expired" in low:
            raise
        if "multiple exact records" in low:
            seen_brands.add(cache_key)
            return name
        if "404" in low or "not found" in low or "could not find" in low:
            return ""
        print(f"Info: Brand check for {name!r} was inconclusive: {error}")
        return name

    if found:
        print(f"Using existing CN2BD brand: {name}.")
        seen_brands.add(cache_key)
        return name

    print(f"Creating CN2BD brand: {name}")
    try:
        driver.get(f"{brands_url}/create")
        _set_field_id(
            driver, "form.name", name, By, Select, required=True,
            WebDriverWait=WebDriverWait, TimeoutException=TimeoutException,
        )
        _submit_form(
            driver, By, WebDriverWait, TimeoutException, StaleElementReferenceException
        )
        print(f"Created CN2BD brand: {name}.")
        seen_brands.add(cache_key)
        return name
    except SyncError as error:
        print(f"Warning: Could not create CN2BD brand {name!r}: {error}")
        return ""


def _ensure_attribute_groups(
    driver: Any,
    row: dict[str, str],
    owner_url: str,
    seen_groups: dict[str, set[str]],
    parts: tuple[Any, ...],
) -> None:
    """Create missing Attribute Groups & Values on /owner/attribute-groups if supported."""
    summary = _variant_option_summary(row)
    if not summary or "__unsupported__" in seen_groups:
        return

    _, By, Select, StaleElementReferenceException, TimeoutException, _, WebDriverWait = parts
    groups_url = f"{owner_url}/attribute-groups"
    for group_name, values in summary.items():
        gkey = group_name.casefold()
        existing_vals = seen_groups.get(gkey)
        missing_vals = [v for v in values if not existing_vals or v.casefold() not in existing_vals]
        if existing_vals is not None and not missing_vals:
            continue
        try:
            if existing_vals is None:
                driver.get(groups_url)
                title = str(getattr(driver, "title", "") or "").lower()
                if "/login" in str(getattr(driver, "current_url", "") or "").lower():
                    raise SyncError("CN2BD session expired (redirected to the login page).")
                if "404" in title or "not found" in title:
                    seen_groups["__unsupported__"] = set()
                    return
                found = _search_index(
                    driver,
                    groups_url,
                    group_name,
                    By,
                    StaleElementReferenceException,
                    WebDriverWait,
                    TimeoutException,
                )
                if found:
                    seen_groups[gkey] = {v.casefold() for v in values}
                    continue
                print(f"Creating CN2BD attribute group: {group_name} ({len(values)} values)")
                driver.get(f"{groups_url}/create")
                _set_field_id(
                    driver, "form.name", group_name, By, Select, required=True,
                    WebDriverWait=WebDriverWait, TimeoutException=TimeoutException,
                )
                display_type = "color" if gkey in {"color", "colour"} else "select"
                try:
                    execute = getattr(driver, "execute_script", None)
                    if callable(execute):
                        execute(
                            "const comp = (window.Livewire?.all() || []).find(c => c?.$wire?.data && 'values' in c.$wire.data);"
                            "if (!comp) return false;"
                            "comp.$wire.set('data.display_type', arguments[0], false);"
                            "const vals = {};"
                            "arguments[1].forEach((v, i) => {"
                            "  vals['av-' + (i + 1)] = {value: v, slug: '', color_hex: null, is_active: true};"
                            "});"
                            "comp.$wire.set('data.values', vals, false);"
                            "return true;",
                            display_type,
                            values[:80],
                        )
                except Exception:
                    pass
                _submit_form(
                    driver, By, WebDriverWait, TimeoutException, StaleElementReferenceException
                )
                seen_groups[gkey] = {v.casefold() for v in values}
        except SyncError as error:
            low = _text(str(error))
            if "session expired" in low:
                raise
            if "404" in low or "not found" in low or "could not find" in low:
                seen_groups["__unsupported__"] = set()
                return
            print(f"Info: Attribute group {group_name!r} sync skipped: {error}")


def _create_product(
    driver: Any,
    row: dict[str, str],
    category: str,
    timeout: float,
    parts: tuple[Any, ...],
    field_mapping: dict[str, Any] | None = None,
    shop_name: str | None = None,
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
        if field_mapping is not None:
            special_dests = {
                "form.images",
                "form.specifications",
                "form.variants",
                "form.prices",
                "form.shop_id",
            }
            conns = field_mapping.get("connections")
            if isinstance(conns, list) and conns:
                for conn in conns:
                    if not isinstance(conn, dict) or not conn.get("enabled", True):
                        continue
                    dst = str(conn.get("destination") or "").strip()
                    src = str(conn.get("source") or "").strip()
                    if not dst or not src or dst in special_dests:
                        continue
                    raw_val = _field_mapping_mod.resolve_source_value(row, src)
                    transform = str(conn.get("transform") or "auto")
                    if transform == "auto":
                        text_val = str(raw_val or "").strip()
                        if dst in {"form.base_price_bdt", "form.compare_at_price_bdt"}:
                            values[dst] = money_value(text_val)
                        elif dst in {"form.stock_qty", "form.moq"}:
                            values[dst] = _numeric_value(text_val)
                        elif dst in {"form.approx_weight_kg", "form.packing_weight_kg"}:
                            values[dst] = _weight_kg(text_val)
                        elif dst == "form.description" and text_val:
                            values[dst] = (
                                scraper.sanitize_description_html(
                                    text_val, product_title=row.get("Product Name", "")
                                )
                                if "<" in text_val
                                else text_val
                            )
                        else:
                            values[dst] = text_val
                    else:
                        values[dst] = _field_mapping_mod.apply_transform(raw_val, transform)
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.description"):
                desc_mode = str(field_mapping.get("description_mode", "clean") or "clean").lower()
                raw_desc_html = row.get("Description HTML", "").strip()
                raw_desc_text = row.get("Description", "").strip()
                title = row.get("Product Name", "").strip()
                if desc_mode == "clean":
                    parsed_text, parsed_imgs = (
                        scraper.parse_description_markup(raw_desc_html)
                        if raw_desc_html
                        else ("", [])
                    )
                    desc_imgs = list(parsed_imgs)
                    if not desc_imgs and row.get("Description Images"):
                        extra = _json_cell(row.get("Description Images", ""), [], "description images")
                        if isinstance(extra, list):
                            desc_imgs = [str(u).strip() for u in extra if str(u).strip()]
                    specs_obj = _json_cell(row.get("Specifications", ""), {}, "specifications")
                    exclude_fn = (
                        _field_mapping_mod.is_internal_spec_key
                        if field_mapping.get("exclude_internal_specs", True)
                        else None
                    )
                    rebuilt = scraper.build_clean_description_html(
                        title,
                        raw_desc_text or parsed_text,
                        specs_obj if isinstance(specs_obj, dict) else None,
                        desc_imgs,
                        exclude_internal_key=exclude_fn,
                        variant_summary=_variant_option_summary(row),
                    )
                    if rebuilt:
                        values["form.description"] = rebuilt
                    elif raw_desc_html:
                        values["form.description"] = scraper.sanitize_description_html(
                            raw_desc_html, product_title=title
                        )
                elif desc_mode == "plain":
                    plain_text = raw_desc_text or (
                        scraper.parse_description_markup(raw_desc_html)[0]
                        if raw_desc_html
                        else ""
                    )
                    values["form.description"] = plain_text
                elif desc_mode == "sanitized" and raw_desc_html:
                    values["form.description"] = scraper.sanitize_description_html(
                        raw_desc_html, product_title=title
                    )
            for field_id in list(values.keys()):
                if not _field_mapping_mod.is_field_enabled(field_mapping, field_id):
                    values[field_id] = ""
                    continue
                if isinstance(conns, list) and conns:
                    continue
                override_src = _field_mapping_mod.field_source_override(
                    field_mapping, field_id
                )
                if override_src and override_src in row:
                    raw_val = str(row.get(override_src) or "").strip()
                    if field_id in {"form.base_price_bdt", "form.compare_at_price_bdt"}:
                        values[field_id] = money_value(raw_val)
                    elif field_id in {"form.stock_qty", "form.moq"}:
                        values[field_id] = _numeric_value(raw_val)
                    elif field_id in {"form.approx_weight_kg", "form.packing_weight_kg"}:
                        values[field_id] = _weight_kg(raw_val)
                    else:
                        values[field_id] = raw_val
        if not values["form.description"].strip():
            print(
                f"Warning: SkyBuy provided no description content for SKU "
                f"{row['SKU']}; leaving the CN2BD description field blank."
            )
        elif (
            row.get("Description HTML", "").strip()
            and not scraper.parse_description_markup(
                row["Description HTML"]
            )[0]
        ):
            print(
                f"Info: SkyBuy description for SKU {row['SKU']} contains no "
                "readable text; copying its rich HTML/images to CN2BD."
            )
        driver.get(f"{OWNER_URL}/products/create")
        with tempfile.TemporaryDirectory(prefix="cn2bd-image-") as directory:
            deferred_description = values.get("form.description", "")
            for field_id, value in values.items():
                if field_id == "form.description":
                    continue
                if field_mapping is not None and not _field_mapping_mod.is_field_enabled(
                    field_mapping, field_id
                ):
                    continue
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
                    },
                    WebDriverWait=WebDriverWait,
                    TimeoutException=TimeoutException,
                )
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
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.shop_id"):
                target_shop = shop_name or (
                    str(field_mapping.get("shop_name", "") or "").strip()
                    if field_mapping is not None
                    else "China"
                )
                step = "selecting the shop"
                _select_shop_option(
                    driver,
                    target_shop,
                    By,
                    parts[2],
                    WebDriverWait,
                    TimeoutException,
                )
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.brand") and values.get("form.brand"):
                try:
                    brand_selects = driver.find_elements(By.ID, "form.brand_id")
                except Exception:
                    brand_selects = []
                if brand_selects:
                    step = "selecting the brand"
                    try:
                        _select_id_option(
                            driver,
                            "form.brand_id",
                            values["form.brand"],
                            By,
                            parts[2],
                            WebDriverWait,
                            TimeoutException,
                        )
                    except SyncError as brand_err:
                        print(f"Warning: Could not select CN2BD brand {values['form.brand']!r}: {brand_err}")
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.specifications"):
                step = "filling specifications"
                print(f"Info: Filling specifications for {row['SKU']}...")
                _fill_specifications(
                    driver, row, By, WebDriverWait, TimeoutException,
                    field_mapping=field_mapping,
                )
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.variants"):
                step = "filling variants"
                _fill_variants(
                    driver, row, By, WebDriverWait, TimeoutException
                )
                try:
                    _upload_variant_images(
                        driver,
                        _variant_form_rows(row),
                        Path(directory),
                        timeout,
                        By,
                        StaleElementReferenceException,
                        WebDriverWait,
                        TimeoutException,
                    )
                except Exception as vimg_err:
                    print(f"Warning: Variant image upload skipped: {vimg_err}")
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.prices"):
                step = "filling wholesale bundle prices"
                print(f"Info: Filling bundle prices for {row['SKU']}...")
                _fill_bundle_prices(
                    driver, row, By, parts[2], WebDriverWait, TimeoutException
                )
            if _field_mapping_mod.is_field_enabled(field_mapping, "form.images"):
                step = "uploading images"
                if row.get("Images"):
                    print(f"Info: Uploading product images ({len(_image_urls(row))}) for {row['SKU']}...")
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
            if deferred_description and _field_mapping_mod.is_field_enabled(
                field_mapping, "form.description"
            ):
                step = "filling field 'form.description'"
                _set_description_field(
                    driver,
                    deferred_description,
                    By,
                    parts[2],
                    WebDriverWait,
                    TimeoutException,
                    required=True,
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
    driver: Any,
    username: str,
    password: str,
    By: Any,
    WebDriverWait: Any | None = None,
    TimeoutException: Any | None = None,
) -> None:
    if WebDriverWait is not None and TimeoutException is not None:
        try:
            WebDriverWait(driver, 15).until(
                lambda browser: bool(
                    browser.find_elements(By.ID, "form.email")
                    and browser.find_elements(By.ID, "form.password")
                )
            )
        except TimeoutException as error:
            raise SyncError(
                "CN2BD login page did not expose its expected sign-in fields."
            ) from error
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
    owner_url: str | None = None,
    field_mapping: dict[str, Any] | None = None,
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
    for flag in (
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--no-first-run",
        "--mute-audio",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-features=Translate,MediaRouter",
    ):
        options.add_argument(flag)
    driver = None
    active_owner_url = owner_base_url(owner_url) if owner_url else OWNER_URL
    try:
        driver = webdriver.Chrome(options=options)
        login_url = f"{active_owner_url}/login"
        driver.get(login_url)
        if username and password:
            _login_with_credentials(
                driver,
                username,
                password,
                By,
                WebDriverWait,
                parts[4],
            )
            username = ""
            password = ""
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
        seen_shops: set[str] = set()
        seen_brands: set[str] = set()
        seen_attr_groups: dict[str, set[str]] = {}
        active_mapping = (
            _field_mapping_mod.validate_mapping(field_mapping)
            if field_mapping is not None
            else _field_mapping_mod.load_mapping()
        )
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
                duplicate = _find_existing_product(
                    driver,
                    f"{active_owner_url}/products",
                    row,
                    sku,
                    By,
                    StaleElementReferenceException,
                    WebDriverWait,
                    parts[4],
                )
                if duplicate is not None:
                    match_kind, match_value = duplicate
                    skipped_products += 1
                    if match_kind == "slug":
                        reason = f"Duplicate slug already on CN2BD: {match_value}"
                        print(f"Skipping duplicate product slug for SKU: {sku} ({match_value})")
                    elif match_kind == "title":
                        reason = f"Duplicate title already on CN2BD: {match_value}"
                        print(f"Skipping duplicate product title for SKU: {sku} ({match_value})")
                    else:
                        reason = f"Duplicate SKU already on CN2BD: {match_value}"
                        print(f"Skipping existing product SKU: {sku}")
                    print(f"Product outcome: {sku} | skipped | {reason}")
                    continue
                resolved_shop = ""
                if _field_mapping_mod.is_field_enabled(active_mapping, "form.shop_id"):
                    resolved_shop = _ensure_shop(
                        driver,
                        str(active_mapping.get("shop_name", "") or "China"),
                        str(active_mapping.get("shop_code", "") or "SKY"),
                        active_owner_url,
                        seen_shops,
                        parts,
                        auto_create=bool(active_mapping.get("auto_create_shop", True)),
                    )
                if _field_mapping_mod.is_field_enabled(active_mapping, "form.brand") and row.get("Brand", "").strip():
                    _ensure_brand(
                        driver,
                        row.get("Brand", "").strip(),
                        active_owner_url,
                        seen_brands,
                        parts,
                    )
                if _field_mapping_mod.is_field_enabled(active_mapping, "form.variants") and row.get("Variants"):
                    _ensure_attribute_groups(
                        driver,
                        row,
                        active_owner_url,
                        seen_attr_groups,
                        parts,
                    )
                path = category_path(row["Category"], keyword)
                category, created_for_product = _ensure_category_path(
                    driver,
                    path,
                    active_owner_url,
                    seen_categories,
                    parts,
                )
                created_categories += created_for_product
                print(f"Creating product: {sku} - {row['Product Name']}")
                if active_mapping is not None and field_mapping is not None:
                    _create_product(
                        driver,
                        row,
                        category,
                        timeout,
                        parts,
                        field_mapping=active_mapping,
                        shop_name=resolved_shop,
                    )
                else:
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
                    print(f"Product outcome: {sku} | skipped | Duplicate slug already on CN2BD")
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
                if "session expired" in normalized_error:
                    print(
                        "Error: Stopping upload batch because the CN2BD session expired."
                    )
                    break
                try:
                    driver.get(active_owner_url)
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
    parser.add_argument(
        "--field-mapping",
        type=Path,
        help="Optional JSON file overriding SkyBuy -> CN2BD field mapping & shop defaults.",
    )
    args = parser.parse_args()
    if args.workers > 8:
        parser.error("--workers must be between 1 and 8")
    return args


def main() -> int:
    args = parse_args()
    _CANCEL_REQUESTED.clear()
    signal.signal(signal.SIGINT, _request_cancel)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_cancel)
    owner_url = getattr(args, "owner_url", OWNER_URL)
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
                if owner_url != OWNER_URL:
                    sync_options["owner_url"] = owner_url
                if username and password:
                    sync_options["username"] = username
                    sync_options["password"] = password
                mapping_path = getattr(args, "field_mapping", None)
                if mapping_path is not None and Path(mapping_path).exists():
                    sync_options["field_mapping"] = _field_mapping_mod.load_mapping(
                        Path(mapping_path)
                    )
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
