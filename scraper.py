#!/usr/bin/env python3
"""Export SkyBuy search results to the supplied Shopify-style CSV format."""

import argparse
import base64
import csv
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


API_URL = "https://api.skybuybd.com/bcommerce/search"
USER_AGENT = "SkyBuyCatalogCsvExporter/1.0"
HEADERS = (
    "Image",
    "Product",
    "SKU",
    "Slug",
    "GTIN",
    "Barcode",
    "Status",
    "Categories / Brands",
    "Price",
    "Buying Price",
    "Wholesale Price",
    "Original Price",
    "Referral Bonus",
    "Stock",
    "Pre-order",
    "Free Shipping",
    "Backorder",
    "Sold",
    "Weight",
    "Priority",
    "Last Sale",
    "Created",
    "Updated",
    "Product Name",
    "Short Description",
    "Description",
    "Product URL",
    "Images",
    "Specifications",
    "Variants",
    "Description HTML",
    "Category",
    "Brand",
    "MOQ",
    "Rating",
    "Repurchase Rate",
    "Seller Badges",
    "Is Latest",
    "Stock Quantity",
    "Regular Price",
    "Discounted Price",
    "Discount Percent",
    "Height",
    "Length",
    "Width",
    "Availability",
    "Currency",
    "Product ID",
    "SEO Title",
    "SEO Description",
    "SEO Keywords",
    "Meta Category",
    "Meta Robots",
    "Canonical URL",
    "Open Graph Title",
    "Open Graph Description",
    "Open Graph URL",
    "Open Graph Image",
    "Twitter Title",
    "Twitter Description",
    "Page Price",
    "Page Metadata",
    "Source Data",
)
RETRIES = 3
SITE_URL = "https://skybuybd.com"


class HtmlNode:
    """A small HTML tree node used to read the server-rendered product page."""

    def __init__(self, tag: str, attrs: dict[str, str | None]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[Any] = []

    def text(self) -> str:
        parts: list[str] = []
        pending: list[Any] = list(reversed(self.children))
        while pending:
            child = pending.pop()
            if isinstance(child, str):
                parts.append(child)
            else:
                pending.extend(reversed(child.children))
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    def descendants(self) -> list["HtmlNode"]:
        found: list[HtmlNode] = []
        pending = list(reversed(self.children))
        while pending:
            child = pending.pop()
            if isinstance(child, HtmlNode):
                found.append(child)
                pending.extend(reversed(child.children))
        return found


class ProductPageParser(HTMLParser):
    """Build a compact tree for extracting product-page fields."""

    VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = HtmlNode("document", {})
        self.stack = [self.root]

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        node = HtmlNode(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.stack[-1].children.append(HtmlNode(tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


class ScrapeError(Exception):
    """Raised when SkyBuy returns an invalid or unsuccessful response."""


def fetch_search_page(keyword: str, page: int, timeout: float) -> dict[str, Any]:
    """Fetch one public search-results page from SkyBuy."""
    query = urllib.parse.urlencode({"keyword": keyword, "page": page})
    request = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={
            "Accept": "application/json",
            "Origin": "https://skybuybd.com",
            "Referer": "https://skybuybd.com/",
            "User-Agent": USER_AGENT,
        },
    )

    for attempt in range(RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ScrapeError("SkyBuy returned an unexpected search response.")
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(
                result.get("products"), list
            ):
                raise ScrapeError("SkyBuy returned an unexpected search response.")
            return result
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                detail = error.read(300).decode("utf-8", "replace")
                raise ScrapeError(
                    f"SkyBuy API returned HTTP {error.code}: {detail}"
                ) from error
        except urllib.error.URLError as error:
            if attempt == RETRIES - 1:
                raise ScrapeError(f"Could not reach the SkyBuy API: {error.reason}") from error
        except json.JSONDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid JSON.") from error

        time.sleep(2**attempt)

    raise ScrapeError("SkyBuy request failed after all retries.")


def fetch_products(
    keyword: str, limit: int, workers: int, timeout: float
) -> list[dict[str, Any]]:
    """Fetch pages concurrently and keep unique products by code."""
    first_page = fetch_search_page(keyword, 1, timeout)
    products = first_page["products"]
    if not products:
        return []

    page_size = first_page.get("perPage") or len(products)
    total = first_page.get("totalFound") or len(products)
    if not isinstance(page_size, int) or page_size < 1:
        raise ScrapeError("SkyBuy returned an invalid page size.")
    if not isinstance(total, int) or total < 0:
        raise ScrapeError("SkyBuy returned an invalid result count.")
    pages = math.ceil(total / page_size)
    if limit:
        pages = min(pages, math.ceil(limit / page_size))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        remaining_pages = executor.map(
            lambda page: fetch_search_page(keyword, page, timeout),
            range(2, pages + 1),
        )
        for result in remaining_pages:
            products.extend(result["products"])

    unique: dict[str, dict[str, Any]] = {}
    for product in products:
        if not isinstance(product, dict) or product.get("code") is None:
            raise ScrapeError("SkyBuy returned a product without a product code.")
        unique[str(product["code"])] = product
        if limit and len(unique) >= limit:
            break
    return list(unique.values())


def parse_product_page(markup: str) -> dict[str, Any] | None:
    """Extract public product details and SEO metadata from a product page."""
    parser = ProductPageParser()
    parser.feed(markup)
    nodes = parser.root.descendants()

    def classes(node: HtmlNode) -> set[str]:
        return set((node.attrs.get("class") or "").split())

    meta: dict[str, str] = {}
    for node in nodes:
        if node.tag != "meta":
            continue
        key = node.attrs.get("property") or node.attrs.get("name")
        content = node.attrs.get("content")
        if key and content is not None:
            meta[key.lower()] = content.strip()

    title = next((node.text() for node in nodes if node.tag == "title"), "")
    heading = next((node.text() for node in nodes if node.tag == "h1"), "")
    product_data = _next_flight_product(nodes)
    detail_root = next(
        (node for node in nodes if "productDetailsPage" in classes(node)), None
    )
    if not product_data and (not detail_root or not heading):
        return None

    images: list[str] = []
    if product_data:
        images.extend(
            _image_urls(
                product_data.get("images"),
                product_data.get("thumbnail"),
                [
                    item.get("image")
                    for item in product_data.get("variation_items", [])
                    if isinstance(item, dict)
                ],
            )
        )
    image_section = next(
        (node for node in nodes if "imageSection" in classes(node)), None
    )
    if image_section:
        for node in image_section.descendants():
            if node.tag == "img":
                image = node.attrs.get("src") or node.attrs.get("data-src")
                if image and image not in images:
                    images.append(image)

    specifications = dict((product_data or {}).get("specifications") or {})
    for row in nodes:
        if row.tag != "tr":
            continue
        children = row.descendants()
        labels = [
            node.text()
            for node in children
            if "ant-descriptions-item-label" in classes(node)
        ]
        values = [
            node.text()
            for node in children
            if "ant-descriptions-item-content" in classes(node)
        ]
        for label, value in zip(labels, values):
            if label and value:
                specifications[label] = value

    description_node = next(
        (node for node in nodes if "productDescriptionTab" in classes(node)), None
    )
    description = description_node.text() if description_node else ""

    canonical = next(
        (
            node.attrs.get("href", "")
            for node in nodes
            if node.tag == "link"
            and "canonical" in (node.attrs.get("rel") or "").lower().split()
        ),
        "",
    )

    variant_rows: list[dict[str, str]] = []
    variant_table = next(
        (
            node
            for node in nodes
            if node.tag == "table" and node.attrs.get("id") == "variationTable"
        ),
        None,
    )
    if variant_table:
        table_rows = [node for node in variant_table.descendants() if node.tag == "tr"]
        headers: list[str] = []
        for row in table_rows:
            cells = [node for node in row.children if isinstance(node, HtmlNode)]
            labels = [cell.text() for cell in cells if cell.tag == "th"]
            values = [cell.text() for cell in cells if cell.tag == "td"]
            if labels:
                headers = labels
            elif values and any(values):
                variant_rows.append(
                    {
                        headers[index] if index < len(headers) else f"Field {index + 1}": value
                        for index, value in enumerate(values)
                    }
                )

    variants = variant_rows
    if product_data:
        variants = []
        for item in product_data.get("variation_items") or []:
            if not isinstance(item, dict):
                continue
            attributes = item.get("variant")
            variant = dict(attributes) if isinstance(attributes, dict) else {}
            for key in ("sku", "stock_qty", "image"):
                if item.get(key) is not None:
                    variant[key] = item[key]
            price = first_present(item.get("sale_price"), item.get("regular_price"))
            if price is not None:
                variant["price"] = price
            variants.append(variant)
    if product_data and product_data.get("code"):
        meta.setdefault("product:id", str(product_data["code"]))
    return {
        "title": heading or (product_data or {}).get("title") or title,
        "description": description or str((product_data or {}).get("description") or ""),
        "images": images,
        "specifications": specifications,
        "variants": variants,
        "product_data": product_data or {},
        "metadata": meta,
        "page_title": title,
        "canonical_url": canonical,
    }


def _next_flight_product(nodes: list[HtmlNode]) -> dict[str, Any] | None:
    """Find the product record embedded in Next.js Flight script payloads."""
    marker = "self.__next_f.push("
    for node in nodes:
        if node.tag != "script":
            continue
        script = "".join(
            child for child in node.children if isinstance(child, str)
        )
        search_from = 0
        while (marker_at := script.find(marker, search_from)) >= 0:
            array_start = script.find("[", marker_at + len(marker))
            if array_start < 0:
                break

            depth = 0
            in_string = False
            escaped = False
            array_end = -1
            for index in range(array_start, len(script)):
                char = script[index]
                if in_string:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                    continue
                if char == '"':
                    in_string = True
                elif char == "[":
                    depth += 1
                elif char == "]":
                    depth -= 1
                    if depth == 0:
                        array_end = index + 1
                        break
            if array_end < 0:
                break

            search_from = array_end
            try:
                flight_payload = json.loads(script[array_start:array_end])
            except json.JSONDecodeError:
                continue
            if not isinstance(flight_payload, list) or len(flight_payload) < 2:
                continue
            flight_text = flight_payload[1]
            if not isinstance(flight_text, str):
                continue

            for record in flight_text.splitlines():
                separator = record.find(":")
                if separator < 0:
                    continue
                try:
                    value = json.loads(record[separator + 1 :])
                except json.JSONDecodeError:
                    continue
                product = _find_product_record(value)
                if product:
                    return product
    return None


def _find_product_record(value: Any) -> dict[str, Any] | None:
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            if (
                isinstance(current.get("title"), str)
                and isinstance(current.get("specifications"), dict)
                and (
                    "variation_groups" in current
                    or "variation_items" in current
                    or "images" in current
                )
            ):
                return current
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return None


def fetch_product_details(
    product: dict[str, Any], timeout: float
) -> dict[str, Any] | None:
    """Fetch one public product page; return None if the page is unavailable."""
    code = str(product.get("code") or "")
    if not code:
        return None
    page_url = first_present(
        product.get("product_url"),
        product.get("url"),
        product.get("href"),
    )
    if page_url:
        url = urllib.parse.urljoin(SITE_URL, str(page_url))
        parsed_url = urllib.parse.urlparse(url)
        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname is None
            or not (
                parsed_url.hostname == "skybuybd.com"
                or parsed_url.hostname.endswith(".skybuybd.com")
            )
        ):
            raise ScrapeError("SkyBuy product URL must use the SkyBuy HTTPS site.")
        path_code = parsed_url.path.rsplit("/", 1)[-1]
    else:
        path_code = _product_page_code(code)
        url = f"{SITE_URL}/product/{urllib.parse.quote(path_code, safe='-')}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "text/html",
            "Referer": f"{SITE_URL}/",
            "User-Agent": USER_AGENT,
        },
    )

    for attempt in range(RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                markup = response.read().decode("utf-8", "replace")
            details = parse_product_page(markup)
            if details:
                details["product_url"] = url
                product_id = (details.get("metadata") or {}).get("product:id")
                if not product_id:
                    product_id = (details.get("product_data") or {}).get("code")
                if product_id:
                    try:
                        description_markup = fetch_description_html(
                            str(product_id), timeout
                        )
                    except ScrapeError as error:
                        print(
                            f"Warning: Could not fetch description for SKU "
                            f"{code}: {error}",
                            file=sys.stderr,
                        )
                    else:
                        if description_markup:
                            description, images = parse_description_markup(
                                description_markup
                            )
                            details["description"] = (
                                description or details["description"]
                            )
                            details["description_html"] = description_markup
                            details["images"].extend(
                                image
                                for image in images
                                if image not in details["images"]
                            )
            return details
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                raise ScrapeError(
                    f"SkyBuy product page returned HTTP {error.code} for {path_code}."
                ) from error
        except urllib.error.URLError as error:
            if attempt == RETRIES - 1:
                raise ScrapeError(
                    f"Could not load product page {path_code}: {error.reason}"
                ) from error
        time.sleep(2**attempt)

    return None


def _product_page_code(code: str) -> str:
    """Translate a numeric catalog code to SkyBuy's obfuscated page code."""
    if code.startswith("sky-"):
        return code
    numeric_code = code.removeprefix("abb-")
    if not numeric_code.isdigit():
        return code if code.startswith("abb-") else f"abb-{code}"
    return "abb-0" + "".join(str((int(digit) + 5) % 10) for digit in numeric_code)


def fetch_description_html(product_id: str, timeout: float) -> str:
    """Fetch the product's public long-description HTML."""
    url = (
        "https://api.skybuybd.com/v1/customer/description/"
        + urllib.parse.quote(product_id, safe="-")
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Origin": SITE_URL,
            "Referer": f"{SITE_URL}/",
            "User-Agent": USER_AGENT,
            "bcode": _skybuy_bcode(product_id),
        },
    )

    for attempt in range(RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ScrapeError("SkyBuy returned an unexpected description response.")
            result = payload.get("result")
            return result if isinstance(result, str) else ""
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return ""
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                raise ScrapeError(
                    f"SkyBuy description endpoint returned HTTP {error.code}."
                ) from error
        except urllib.error.URLError as error:
            if attempt == RETRIES - 1:
                raise ScrapeError(
                    f"Could not load description for {product_id}: {error.reason}"
                ) from error
        except json.JSONDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid description JSON.") from error
        time.sleep(2**attempt)

    return ""


def _skybuy_bcode(product_code: str) -> str:
    """Encode the product code into the header SkyBuy's description API expects."""
    encoded = base64.b64encode(product_code.lower().encode("utf-8")).decode("ascii")
    return (encoded[:1] + str(len(product_code) % 9) + encoded[1:])[::-1]


def parse_description_markup(markup: str) -> tuple[str, list[str]]:
    """Extract readable description text and images from source HTML."""
    parser = ProductPageParser()
    parser.feed(markup)
    text = re.sub(
        r"\b(?:null|undefined)\b",
        "",
        parser.root.text(),
        flags=re.IGNORECASE,
    ).strip()
    images: list[str] = []
    for node in parser.root.descendants():
        if node.tag == "img":
            image = node.attrs.get("src") or node.attrs.get("data-src")
            if image and image not in images:
                images.append(image)
    return text, images


def fetch_product_details_batch(
    products: list[dict[str, Any]], workers: int, timeout: float
) -> list[dict[str, Any] | None]:
    """Fetch detail pages with bounded concurrency while preserving product order."""
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(
            executor.map(
                lambda product: fetch_product_details(product, timeout), products
            )
        )


def value_text(value: Any) -> str:
    """Turn a source field into a concise CSV cell without inventing a value."""
    if value is None or value == "":
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def json_cell(value: Any) -> str:
    """Serialize a structured field for storage in one CSV cell."""
    if value is None or value == "" or value == [] or value == {}:
        return ""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def first_present(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "" and value != [] and value != {}:
            return value
    return None


def _image_urls(*sources: Any) -> list[str]:
    urls: list[str] = []
    for source in sources:
        candidates = source if isinstance(source, list) else [source]
        for candidate in candidates:
            if isinstance(candidate, dict):
                candidate = first_present(
                    candidate.get("url"),
                    candidate.get("src"),
                    candidate.get("image"),
                    candidate.get("large"),
                    candidate.get("medium"),
                    candidate.get("small"),
                )
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            url = urllib.parse.urljoin(SITE_URL, candidate.strip())
            if url not in urls:
                urls.append(url)
    return urls


def _decimal_value(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", "").replace("৳", "").strip())
    except InvalidOperation:
        return None


def _dimension_from_specifications(
    specifications: dict[str, Any], dimension: str
) -> Any:
    allowed_labels = {
        "weight": {"weight", "gross weight", "net weight", "product weight"},
        "height": {"height", "product height", "item height", "package height"},
        "length": {"length", "product length", "item length", "package length"},
        "width": {"width", "product width", "item width", "package width"},
    }
    for label, value in specifications.items():
        normalized = re.sub(r"[^a-z ]", " ", str(label).lower())
        normalized = re.sub(r"\s+", " ", normalized).strip()
        if normalized in allowed_labels[dimension] and value:
            return value
    return None


def make_slug(title: str, code: str) -> str:
    """Create a URL-friendly slug, with the product code as a fallback."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")
    return slug or f"item-{code}"


def format_price(value: Any) -> str:
    """Format the API's price in the same style as the sample CSV."""
    amount = _decimal_value(value)
    if amount is None:
        return value_text(value)
    return f"BDT\u00a0{amount:,.2f}"


def product_to_row(
    product: dict[str, Any],
    keyword: str,
    details: dict[str, Any] | None = None,
    category_override: str | None = None,
    brand_override: str | None = None,
) -> dict[str, str]:
    """Map listing and product-page data to the expanded CSV columns."""
    details = details or {}
    product = {**(details.get("product_data") or {}), **product}
    code = str(product["code"])
    metadata = details.get("metadata") or {}
    specifications = dict(product.get("specification") or {})
    specifications.update(product.get("specifications") or {})
    specifications.update(details.get("specifications") or {})
    title = str(first_present(details.get("title"), product.get("title")) or "")
    description = str(
        first_present(details.get("description"), product.get("description")) or ""
    )
    short_description = str(
        first_present(
            product.get("short_description"),
            product.get("shortDescription"),
            product.get("summary"),
            description[:240] if description else None,
        )
        or ""
    )
    images = _image_urls(
        product.get("image"),
        details.get("images"),
        product.get("images"),
        (metadata.get("og:image"),),
    )
    primary_image = str(images[0]) if images else str(product.get("image") or "")
    category = first_present(
        category_override,
        product.get("category"),
        product.get("categories"),
        (product.get("meta") or {}).get("category_name")
        if isinstance(product.get("meta"), dict)
        else None,
        specifications.get("Product category"),
        keyword,
    )
    brand = first_present(
        product.get("brand"),
        product.get("brandName"),
        specifications.get("Brand"),
        brand_override,
    )
    stock = first_present(
        product.get("stock"),
        product.get("stock_qty"),
        product.get("stockQuantity"),
        product.get("quantity"),
    )
    product_meta = product.get("meta")
    if isinstance(product_meta, dict):
        stock = first_present(stock, product_meta.get("stock_qty"))
    regular_price = first_present(
        product.get("regular_price"),
        product.get("original_price"),
        product.get("originalPrice"),
        product.get("compare_at_price"),
    )
    discounted_price = first_present(
        product.get("discounted_price"),
        product.get("discountedPrice"),
        product.get("sale_price"),
        product.get("salePrice"),
    )
    weight = first_present(
        product.get("weight"),
        product_meta.get("weight") if isinstance(product_meta, dict) else None,
        _dimension_from_specifications(specifications, "weight"),
    )
    height = first_present(
        product.get("height"),
        product_meta.get("height") if isinstance(product_meta, dict) else None,
        _dimension_from_specifications(specifications, "height"),
    )
    length = first_present(
        product.get("length"),
        product_meta.get("length") if isinstance(product_meta, dict) else None,
        _dimension_from_specifications(specifications, "length"),
    )
    width = first_present(
        product.get("width"),
        product_meta.get("width") if isinstance(product_meta, dict) else None,
        _dimension_from_specifications(specifications, "width"),
    )
    original_amount = _decimal_value(regular_price)
    discounted_amount = _decimal_value(discounted_price)
    discount_percent = product.get("discount_percent")
    if discount_percent is None and original_amount and discounted_amount:
        if original_amount > 0 and discounted_amount < original_amount:
            discount_percent = (
                (original_amount - discounted_amount) / original_amount * 100
            )
    discount_percent_value = _decimal_value(discount_percent)
    path_code = code if code.startswith("abb-") else f"abb-{code}"
    product_url = str(
        first_present(
            details.get("product_url"),
            details.get("canonical_url"),
            f"{SITE_URL}/product/{urllib.parse.quote(path_code, safe='-')}",
        )
    )
    category_text = value_text(category)
    brand_text = value_text(brand)
    sku = value_text(first_present(product.get("sku"), f"PRD-{code}"))
    slug = value_text(first_present(product.get("slug"), make_slug(title, code)))
    combined_category_brand = ", ".join(
        value for value in (category_text, brand_text) if value
    )
    page_price = metadata.get("product:price:amount")
    page_currency = metadata.get("product:price:currency")
    page_title = details.get("page_title") or metadata.get("og:title") or title

    row = {header: "" for header in HEADERS}
    row.update(
        {
            "Image": primary_image,
            "Product": title,
            "SKU": sku,
            "Slug": slug,
            "GTIN": value_text(first_present(product.get("gtin"), product.get("GTIN"))),
            "Barcode": value_text(product.get("barcode")),
            "Status": value_text(product.get("status") or "active"),
            "Categories / Brands": combined_category_brand or category_text,
            "Price": format_price(first_present(product.get("price"), page_price)),
            "Buying Price": format_price(product.get("buying_price")),
            "Wholesale Price": format_price(product.get("wholesale_price")),
            "Original Price": format_price(regular_price),
            "Referral Bonus": format_price(product.get("referral_bonus")),
            "Stock": value_text(stock),
            "Pre-order": value_text(first_present(product.get("pre_order"), product.get("preOrder"))),
            "Free Shipping": value_text(
                first_present(product.get("free_shipping"), product.get("freeShipping"))
            ),
            "Backorder": value_text(product.get("backorder")),
            "Sold": value_text(product.get("soldCount")),
            "Weight": value_text(weight),
            "Priority": value_text(product.get("priority")),
            "Last Sale": value_text(first_present(product.get("last_sale"), product.get("lastSale"))),
            "Created": value_text(product.get("created_at") or product.get("createdAt")),
            "Updated": value_text(product.get("updated_at") or product.get("updatedAt")),
            "Product Name": title,
            "Short Description": short_description,
            "Description": description,
            "Product URL": product_url,
            "Images": json_cell(images),
            "Specifications": json_cell(specifications),
            "Variants": json_cell(
                first_present(
                    details.get("variants"),
                    product.get("variants"),
                    product.get("variation_groups"),
                )
            ),
            "Description HTML": value_text(details.get("description_html")),
            "Category": category_text,
            "Brand": brand_text,
            "MOQ": value_text(
                first_present(
                    product.get("moq"),
                    product.get("MOQ"),
                    product_meta.get("minimum_order_qty")
                    if isinstance(product_meta, dict)
                    else None,
                )
            ),
            "Rating": value_text(product.get("rating")),
            "Repurchase Rate": value_text(product.get("repurchaseRate")),
            "Seller Badges": json_cell(product.get("sellerBadges")),
            "Is Latest": value_text(product.get("isLatest")),
            "Stock Quantity": value_text(stock),
            "Regular Price": format_price(regular_price),
            "Discounted Price": format_price(discounted_price),
            "Discount Percent": (
                f"{discount_percent_value:.2f}%"
                if discount_percent_value is not None
                else value_text(discount_percent)
            ),
            "Height": value_text(height),
            "Length": value_text(length),
            "Width": value_text(width),
            "Availability": value_text(
                first_present(product.get("availability"), metadata.get("product:availability"))
            ),
            "Currency": value_text(
                first_present(product.get("currency"), page_currency, "BDT")
            ),
            "Product ID": value_text(
                first_present(
                    product.get("_id"),
                    product.get("code"),
                    metadata.get("product:id"),
                )
            ),
            "SEO Title": value_text(first_present(metadata.get("og:title"), page_title)),
            "SEO Description": value_text(metadata.get("description")),
            "SEO Keywords": value_text(metadata.get("keywords")),
            "Meta Category": value_text(metadata.get("category")),
            "Meta Robots": value_text(metadata.get("robots")),
            "Canonical URL": value_text(details.get("canonical_url")),
            "Open Graph Title": value_text(metadata.get("og:title")),
            "Open Graph Description": value_text(metadata.get("og:description")),
            "Open Graph URL": value_text(metadata.get("og:url")),
            "Open Graph Image": value_text(metadata.get("og:image")),
            "Twitter Title": value_text(metadata.get("twitter:title")),
            "Twitter Description": value_text(metadata.get("twitter:description")),
            "Page Price": format_price(page_price),
            "Page Metadata": json_cell(metadata),
            "Source Data": json_cell(product),
        }
    )
    return row


def write_csv(
    products: list[dict[str, Any]],
    keyword: str,
    output: Path,
    details: list[dict[str, Any] | None] | None = None,
    category_override: str | None = None,
    brand_override: str | None = None,
) -> None:
    """Write products with the original columns plus every added data field."""
    with output.open("w", encoding="utf-8-sig", newline="") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=HEADERS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(
            product_to_row(
                product,
                keyword,
                details[index] if details else None,
                category_override,
                brand_override,
            )
            for index, product in enumerate(products)
        )


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export products from a SkyBuy search/category to CSV."
    )
    parser.add_argument(
        "--keyword",
        required=True,
        help='SkyBuy search phrase or category slug, for example "sneakers".',
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("skybuy_products.csv"),
        help="Output CSV path (default: skybuy_products.csv).",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        default=0,
        help="Maximum number of products (default: all results returned by SkyBuy).",
    )
    parser.add_argument(
        "--workers",
        type=positive_int,
        default=4,
        help="Parallel page requests, from 1 to 8 (default: 4).",
    )
    parser.add_argument(
        "--timeout",
        type=positive_int,
        default=20,
        help="HTTP timeout in seconds (default: 20).",
    )
    parser.add_argument(
        "--category",
        help="Category to write in the Category column (defaults to the search keyword).",
    )
    parser.add_argument(
        "--brand",
        help="Brand to write when the source does not provide a brand.",
    )
    parser.add_argument(
        "--skip-details",
        action="store_true",
        help="Skip individual product pages; faster, but omits their extra page data.",
    )
    args = parser.parse_args()
    if args.workers > 8:
        parser.error("--workers must be between 1 and 8")
    return args


def main() -> int:
    args = parse_args()
    try:
        products = fetch_products(args.keyword, args.limit, args.workers, args.timeout)
        details = (
            []
            if args.skip_details
            else fetch_product_details_batch(products, args.workers, args.timeout)
        )
        if details:
            missing_details = sum(detail is None for detail in details)
            if missing_details:
                print(
                    f"Note: {missing_details} product detail page(s) were unavailable; "
                    "their page-only fields are blank.",
                    file=sys.stderr,
                )
        write_csv(
            products,
            args.keyword,
            args.output,
            details or None,
            args.category,
            args.brand,
        )
    except (ScrapeError, OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print(f"Exported {len(products)} products to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
