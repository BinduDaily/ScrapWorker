#!/usr/bin/env python3
"""Export SkyBuy search results to the supplied Shopify-style CSV format."""

import argparse
import base64
import csv
import email.utils
import html
import http.client
import json
import math
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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
    "Seller ID",
    "Seller Name",
    "Seller Info",
    "Bundle Prices",
    "Description Images",
)
RETRIES = 3
SITE_URL = "https://skybuybd.com"
MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_RETRY_AFTER_SECONDS = 30.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_DEFAULT_URLOPEN = urllib.request.urlopen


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


def _validate_skybuy_url(url: str) -> str:
    """Validate that a URL is an HTTPS SkyBuy URL with no userinfo or odd port."""
    if not isinstance(url, str) or "\\" in url or _CONTROL_CHARS_RE.search(url):
        raise ScrapeError("SkyBuy URL contains invalid characters.")
    parsed = urllib.parse.urlsplit(url)
    hostname = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError as error:
        raise ScrapeError("SkyBuy URL contains an invalid port.") from error
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not (hostname == "skybuybd.com" or hostname.endswith(".skybuybd.com"))
    ):
        raise ScrapeError("SkyBuy product URL must use the SkyBuy HTTPS site.")
    return url


def _safe_public_url(value: str, base: str = SITE_URL) -> str:
    """Normalize and allowlist an http/https URL, returning empty string if unsafe."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or "\\" in raw or _CONTROL_CHARS_RE.search(raw):
        return ""
    resolved = urllib.parse.urljoin(base, raw)
    if "\\" in resolved or _CONTROL_CHARS_RE.search(resolved):
        return ""
    parsed = urllib.parse.urlsplit(resolved)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    try:
        _ = parsed.port
    except ValueError:
        return ""
    return resolved


class _SkyBuyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop against the SkyBuy HTTPS allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _validate_skybuy_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


_SKYBUY_OPENER = urllib.request.build_opener(_SkyBuyRedirectHandler())


def _open_url(request: urllib.request.Request, timeout: float) -> Any:
    """Open a SkyBuy request with per-hop redirect validation."""
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return _SKYBUY_OPENER.open(request, timeout=timeout)


def _read_bounded_body(response: Any, max_bytes: int = MAX_BODY_BYTES) -> bytes:
    """Read an HTTP response body up to max_bytes to prevent memory exhaustion."""
    try:
        body = response.read(max_bytes + 1)
    except TypeError:
        body = response.read()
    if len(body) > max_bytes:
        raise ScrapeError(
            f"SkyBuy response exceeded maximum allowed size ({max_bytes} bytes)."
        )
    return body


def _retry_delay(attempt: int, headers: Any = None) -> float:
    """Compute retry backoff, honoring Retry-After headers when present."""
    if headers is not None:
        retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
        if retry_after:
            raw = str(retry_after).strip()
            try:
                seconds = float(raw)
                return max(0.0, min(seconds, MAX_RETRY_AFTER_SECONDS))
            except ValueError:
                try:
                    target = email.utils.parsedate_to_datetime(raw)
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=timezone.utc)
                    delta = (target - datetime.now(timezone.utc)).total_seconds()
                    return max(0.0, min(delta, MAX_RETRY_AFTER_SECONDS))
                except (TypeError, ValueError, OverflowError):
                    pass
    return float(2**attempt) + random.uniform(0.0, 0.25)


def fetch_search_page(keyword: str, page: int, timeout: float) -> dict[str, Any]:
    """Fetch one public search-results page from SkyBuy."""
    query = urllib.parse.urlencode({"keyword": keyword, "page": page})
    url = _validate_skybuy_url(f"{API_URL}?{query}")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Origin": "https://skybuybd.com",
            "Referer": "https://skybuybd.com/",
            "User-Agent": USER_AGENT,
        },
    )

    for attempt in range(RETRIES):
        headers = None
        try:
            with _open_url(request, timeout=timeout) as response:
                body = _read_bounded_body(response)
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ScrapeError("SkyBuy returned an unexpected search response.")
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(
                result.get("products"), list
            ):
                raise ScrapeError("SkyBuy returned an unexpected search response.")
            return result
        except urllib.error.HTTPError as error:
            headers = error.headers
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                detail = error.read(300).decode("utf-8", "replace")
                raise ScrapeError(
                    f"SkyBuy API returned HTTP {error.code}: {detail}"
                ) from error
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
            if attempt == RETRIES - 1:
                reason = getattr(error, "reason", error)
                raise ScrapeError(f"Could not reach the SkyBuy API: {reason}") from error
        except UnicodeDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid UTF-8.") from error
        except json.JSONDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid JSON.") from error

        time.sleep(_retry_delay(attempt, headers))

    raise ScrapeError("SkyBuy request failed after all retries.")


def fetch_products(
    keyword: str, limit: int, workers: int, timeout: float
) -> list[dict[str, Any]]:
    """Fetch pages concurrently and keep unique products by code."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ScrapeError("Product limit must be a non-negative integer.")
    first_page = fetch_search_page(keyword, 1, timeout)
    first_products = list(first_page["products"])
    if not first_products:
        return []

    raw_page_size = first_page.get("perPage")
    if raw_page_size is None:
        page_size = len(first_products)
    elif isinstance(raw_page_size, bool) or not isinstance(raw_page_size, int) or raw_page_size < 1:
        raise ScrapeError("SkyBuy returned an invalid page size.")
    else:
        page_size = raw_page_size

    raw_total = first_page.get("totalFound")
    if raw_total is None:
        total = len(first_products)
    elif isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
        raise ScrapeError("SkyBuy returned an invalid result count.")
    else:
        total = raw_total

    unique: dict[str, dict[str, Any]] = {}
    def add_products(items: list[Any]) -> bool:
        for product in items:
            if not isinstance(product, dict) or product.get("code") is None:
                raise ScrapeError("SkyBuy returned a product without a product code.")
            unique[str(product["code"])] = product
            if limit and len(unique) >= limit:
                return True
        return False

    if add_products(first_products):
        return list(unique.values())

    pages = math.ceil(total / page_size)
    if pages <= 1:
        return list(unique.values())

    next_page = 2
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while next_page <= pages and not (limit and len(unique) >= limit):
            batch_end = min(pages + 1, next_page + workers)
            if limit:
                remaining_needed = limit - len(unique)
                max_pages_needed = max(1, math.ceil(remaining_needed / page_size))
                batch_end = min(batch_end, next_page + max_pages_needed)
            batch_pages = list(range(next_page, batch_end))
            results = list(
                executor.map(
                    lambda page: fetch_search_page(keyword, page, timeout),
                    batch_pages,
                )
            )
            for result in results:
                if add_products(result["products"]):
                    break
            next_page = batch_end

    return list(unique.values())


def parse_product_page(
    markup: str, expected_code: str | None = None
) -> dict[str, Any] | None:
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
    product_data = _next_flight_product(nodes, expected_code=expected_code)
    detail_root = next(
        (node for node in nodes if "productDetailsPage" in classes(node)), None
    )
    if not product_data and (not detail_root or not heading):
        return None

    images: list[str] = []
    if product_data:
        gallery_sources: list[Any] = [product_data.get("images")]
        thumbnail = product_data.get("thumbnail")
        if isinstance(thumbnail, dict):
            large_thumb = first_present(
                thumbnail.get("large"),
                thumbnail.get("url"),
                thumbnail.get("src"),
            )
            if large_thumb:
                gallery_sources.append(large_thumb)
        elif isinstance(thumbnail, str) and thumbnail:
            gallery_sources.append(thumbnail)
        images.extend(_image_urls(*gallery_sources))
    if not images:
        image_section = next(
            (node for node in nodes if "imageSection" in classes(node)), None
        )
        if image_section:
            for node in image_section.descendants():
                if node.tag == "img":
                    raw_image = node.attrs.get("src") or node.attrs.get("data-src")
                    image = _safe_public_url(raw_image) if raw_image else ""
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
            if isinstance(attributes, dict) and attributes:
                clean_attrs = {
                    str(k).strip(): str(v).strip()
                    for k, v in attributes.items()
                    if str(k).strip() and v not in (None, "") and str(v).strip()
                }
                if clean_attrs:
                    variant["attributes"] = clean_attrs
            for key in ("sku", "stock_qty", "image"):
                if item.get(key) is not None:
                    variant[key] = item[key]
            weight = first_present(
                item.get("approx_weight_kg"),
                item.get("weight_kg"),
                item.get("weight"),
            )
            if weight is not None:
                variant["weight"] = weight
            bundle_ranges = first_present(
                item.get("quantity_ranges"),
                item.get("bundle_prices"),
                item.get("price_tiers"),
            )
            if isinstance(bundle_ranges, list) and bundle_ranges:
                variant["bundle_prices"] = _extract_bundle_prices(
                    {"quantity_ranges": bundle_ranges}
                )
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


def _next_flight_product(
    nodes: list[HtmlNode], expected_code: str | None = None
) -> dict[str, Any] | None:
    """Find the product record embedded in Next.js Flight script payloads."""
    marker = "self.__next_f.push("
    fallback: dict[str, Any] | None = None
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
                search_from = marker_at + len(marker)
                continue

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
                search_from = marker_at + len(marker)
                continue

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
                product = _find_product_record(value, expected_code=expected_code)
                if product:
                    if expected_code and _record_matches_code(product, expected_code):
                        return product
                    if fallback is None:
                        fallback = product
    return fallback


def _record_matches_code(record: dict[str, Any], expected_code: str) -> bool:
    code = str(record.get("code") or "").strip().lower()
    target = str(expected_code).strip().lower()
    if not code or not target:
        return False
    return (
        code == target
        or code.removeprefix("abb-") == target.removeprefix("abb-")
    )


def _find_product_record(
    value: Any, expected_code: str | None = None
) -> dict[str, Any] | None:
    pending = [value]
    fallback: dict[str, Any] | None = None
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
                if expected_code and _record_matches_code(current, expected_code):
                    return current
                if fallback is None:
                    fallback = current
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return fallback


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
        url = _validate_skybuy_url(urllib.parse.urljoin(SITE_URL, str(page_url)))
        path_code = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    else:
        path_code = _product_page_code(code)
        url = _validate_skybuy_url(
            f"{SITE_URL}/product/{urllib.parse.quote(path_code, safe='-')}"
        )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "text/html",
            "Referer": f"{SITE_URL}/",
            "User-Agent": USER_AGENT,
        },
    )

    for attempt in range(RETRIES):
        headers = None
        try:
            with _open_url(request, timeout=timeout) as response:
                markup = _read_bounded_body(response).decode("utf-8", "replace")
            try:
                details = parse_product_page(markup, expected_code=code)
            except TypeError:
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
                            description, description_images = parse_description_markup(
                                description_markup
                            )
                            details["description"] = (
                                description or details["description"]
                            )
                            details["description_html"] = sanitize_description_html(
                                description_markup
                            )
                            details["description_images"] = description_images
                            related_offers = extract_related_offer_ids(
                                description_markup
                            )
                            if related_offers:
                                details["related_offers"] = related_offers
                            if not details.get("images"):
                                details["images"] = list(description_images)
            return details
        except urllib.error.HTTPError as error:
            headers = error.headers
            if error.code == 404:
                return None
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                raise ScrapeError(
                    f"SkyBuy product page returned HTTP {error.code} for {path_code}."
                ) from error
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
            if attempt == RETRIES - 1:
                reason = getattr(error, "reason", error)
                raise ScrapeError(
                    f"Could not load product page {path_code}: {reason}"
                ) from error
        time.sleep(_retry_delay(attempt, headers))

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
    url = _validate_skybuy_url(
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
        headers = None
        try:
            with _open_url(request, timeout=timeout) as response:
                body = _read_bounded_body(response)
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ScrapeError("SkyBuy returned an unexpected description response.")
            extracted = _extract_description_payload(payload)
            if not extracted and product_id.isdigit():
                return fetch_description_html(f"abb-{product_id}", timeout)
            return extracted
        except urllib.error.HTTPError as error:
            headers = error.headers
            if error.code == 404:
                if product_id.isdigit():
                    return fetch_description_html(f"abb-{product_id}", timeout)
                return ""
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES - 1:
                raise ScrapeError(
                    f"SkyBuy description endpoint returned HTTP {error.code}."
                ) from error
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
            if attempt == RETRIES - 1:
                reason = getattr(error, "reason", error)
                raise ScrapeError(
                    f"Could not load description for {product_id}: {reason}"
                ) from error
        except UnicodeDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid description UTF-8.") from error
        except json.JSONDecodeError as error:
            raise ScrapeError("SkyBuy returned invalid description JSON.") from error
        time.sleep(_retry_delay(attempt, headers))

    return ""


def _skybuy_bcode(product_code: str) -> str:
    """Encode the product code into the header SkyBuy's description API expects."""
    encoded = base64.b64encode(product_code.lower().encode("utf-8")).decode("ascii")
    return (encoded[:1] + str(len(product_code) % 9) + encoded[1:])[::-1]


def _extract_description_payload(payload: dict[str, Any]) -> str:
    """Extract a text or HTML description from supported SkyBuy API shapes."""
    for key in ("result", "data", "description", "content", "html", "detail"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            nested = _extract_description_payload(value)
            if nested:
                return nested
        if isinstance(value, list):
            parts = []
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    nested = _extract_description_payload(item)
                    if nested:
                        parts.append(nested)
            if parts:
                return "\n".join(parts)
    return ""


_SDMAP_WIDGET_RE = re.compile(
    r'\{\s*"styleType"\s*:\s*"[^"]*"[^{}]*?"usemap"\s*:\s*"_sdmap_[^"]*"[^{}]*\}|'
    r'\{\s*"usemap"\s*:\s*"_sdmap_[^"]*"[^{}]*?"styleType"\s*:\s*"[^"]*"[^{}]*\}|'
    r'\{[^{}]*?"styleType"\s*:\s*"offer-type-[^"]*"[^{}]*\}',
    flags=re.IGNORECASE | re.DOTALL,
)


def extract_related_offer_ids(markup: str) -> list[str]:
    """Extract unique 1688/SkyBuy cross-sell offer IDs from embedded sdmap JSON widgets."""
    if not markup or "styleType" not in markup:
        return []
    offer_ids: list[str] = []
    seen: set[str] = set()
    for match in _SDMAP_WIDGET_RE.finditer(markup):
        raw_blob = html.unescape(match.group(0))
        try:
            data = json.loads(raw_blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        raw_items = data.get("items")
        if isinstance(raw_items, str):
            tokens = [tok.strip() for tok in raw_items.split(",")]
        elif isinstance(raw_items, list):
            tokens = [str(tok).strip() for tok in raw_items]
        else:
            tokens = []
        for token in tokens:
            if token and token.isdigit() and token not in seen:
                seen.add(token)
                offer_ids.append(token)
    return offer_ids


def _strip_sdmap_widgets(text: str) -> str:
    """Remove embedded 1688 offer-widget JSON strings from visible description text."""
    if not text or "styleType" not in text:
        return text
    return _SDMAP_WIDGET_RE.sub("", text)


def parse_description_markup(markup: str) -> tuple[str, list[str]]:
    """Extract readable description text and images from source HTML."""
    parser = ProductPageParser()
    parser.feed(markup)
    ignored_tags = {"script", "style", "template", "svg", "noscript", "map", "area"}
    block_tags = {
        "article", "blockquote", "br", "caption", "div", "footer", "h1", "h2",
        "h3", "h4", "header", "hr", "li", "ol", "p", "section", "table",
        "tbody", "td", "th", "thead", "tr", "ul",
    }
    text_parts: list[str] = []

    def collect(node: HtmlNode) -> None:
        if node.tag in ignored_tags:
            return
        if node.tag in block_tags:
            text_parts.append(" ")
        for child in node.children:
            if isinstance(child, str):
                stripped = child.strip().lower()
                if stripped in {"null", "undefined"}:
                    continue
                text_parts.append(_strip_sdmap_widgets(child))
            else:
                collect(child)
        if node.tag in block_tags:
            text_parts.append(" ")

    collect(parser.root)
    text = re.sub(r"\s+", " ", _strip_sdmap_widgets("".join(text_parts))).strip(" \t\r\n|")
    text = re.sub(r"^[\\|/.\s]+$", "", text).strip()
    if text.lower() in {"null", "undefined"}:
        text = ""
    images: list[str] = []
    for node in parser.root.descendants():
        if node.tag == "img":
            raw_image = (
                node.attrs.get("src")
                or node.attrs.get("data-src")
                or node.attrs.get("data-original")
                or node.attrs.get("data-lazy-src")
            )
            image = _safe_public_url(raw_image) if raw_image else ""
            if image and image not in images:
                images.append(image)
    if text and not re.search(r"[^\W\d_]", text, flags=re.UNICODE):
        text = ""
    return text, images


_HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
    flags=re.IGNORECASE,
)


def sanitize_description_html(markup: str, *, product_title: str = "") -> str:
    """Keep useful rich-description markup while enforcing WCAG 2.2 AA & safety."""
    parser = ProductPageParser()
    parser.feed(markup)
    allowed_tags = {
        "a", "b", "blockquote", "br", "caption", "div", "em", "h1", "h2",
        "h3", "h4", "hr", "i", "img", "li", "ol", "p", "span", "strong",
        "table", "tbody", "td", "th", "thead", "tr", "u", "ul",
    }
    void_tags = {"br", "hr", "img"}
    blocked_tags = {
        "area", "embed", "form", "iframe", "map", "noscript", "object", "script", "style",
        "svg", "template",
    }
    allowed_attributes = {"alt", "href", "src", "title"}
    allowed_style = {
        "font-style", "font-weight", "margin", "margin-bottom", "margin-top",
        "max-width", "text-align", "vertical-align",
    }
    non_negative_style = {
        "margin", "margin-bottom", "margin-top", "max-width",
    }
    output: list[str] = []
    image_counter = 0

    def safe_url(attribute: str, value: str) -> str:
        raw = value.strip()
        if not raw or "\\" in raw or _CONTROL_CHARS_RE.search(raw):
            return ""
        resolved = urllib.parse.urljoin(SITE_URL, raw)
        if "\\" in resolved or _CONTROL_CHARS_RE.search(resolved):
            return ""
        parsed = urllib.parse.urlsplit(resolved)
        hostname = (parsed.hostname or "").lower()
        try:
            port = parsed.port
        except ValueError:
            return ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
            or not (
                hostname == "skybuybd.com"
                or hostname.endswith(".skybuybd.com")
                or hostname == "alicdn.com"
                or hostname.endswith(".alicdn.com")
            )
        ):
            return ""
        if attribute == "src" and parsed.hostname is None:
            return ""
        return html.escape(resolved, quote=True)

    def safe_style(value: str) -> str:
        declarations = []
        for declaration in value.split(";"):
            name, separator, content = declaration.partition(":")
            name = name.strip().lower()
            content = content.strip()
            if (
                separator
                and name in allowed_style
                and re.fullmatch(r"[\w\s#.,%()-]+", content)
                and not re.search(r"url|expression|javascript", content, re.I)
            ):
                if name in non_negative_style and re.search(r"(?:^|\s)-", content):
                    continue
                declarations.append(f"{name}:{content}")
        return ";".join(declarations)

    def render(node: HtmlNode) -> None:
        nonlocal image_counter
        for child in node.children:
            if isinstance(child, str):
                cleaned = _strip_sdmap_widgets(child)
                if cleaned:
                    output.append(html.escape(cleaned, quote=False))
                continue
            tag = child.tag.lower()
            if tag in blocked_tags:
                continue
            raw_style = str(child.attrs.get("style") or "")
            if raw_style and _HIDDEN_STYLE_RE.search(raw_style):
                continue
            if tag not in allowed_tags:
                render(child)
                continue
            attributes: list[str] = []
            has_href = False
            has_alt = False
            has_src = False
            for name, raw_value in child.attrs.items():
                name = name.lower()
                value = str(raw_value or "").strip()
                if not value:
                    continue
                if name in {"href", "src"}:
                    value = safe_url(name, value)
                    if not value:
                        continue
                    if tag == "a" and name == "href":
                        has_href = True
                    if tag == "img" and name == "src":
                        has_src = True
                elif name == "style":
                    value = safe_style(value)
                    if not value:
                        continue
                    value = html.escape(value, quote=True)
                elif name in allowed_attributes and name not in {"href", "src"}:
                    if tag == "img" and name == "alt":
                        has_alt = True
                    value = html.escape(value, quote=True)
                else:
                    continue
                attributes.append(f' {name}="{value}"')
            if tag == "a" and not has_href:
                render(child)
                continue
            if tag == "img":
                if not has_src:
                    continue
                image_counter += 1
                if not has_alt and product_title.strip():
                    alt_text = f"{product_title.strip()} — detail view {image_counter}"
                    attributes.append(f' alt="{html.escape(alt_text, quote=True)}"')
            if has_href:
                attributes.append(' rel="noopener noreferrer"')
            output.append(f"<{tag}{''.join(attributes)}>")
            if tag not in void_tags:
                render(child)
                output.append(f"</{tag}>")

    render(parser.root)
    return "".join(output).strip()


def build_clean_description_html(
    title: str,
    description_text: str = "",
    specifications: dict[str, Any] | None = None,
    images: list[str] | None = None,
    *,
    exclude_internal_key: Any | None = None,
    variant_summary: dict[str, list[str]] | None = None,
    max_images: int = 20,
) -> str:
    """Build templated, semantic, WCAG 2.2 AA product description HTML for TipTap/CN2BD."""
    parts: list[str] = []
    clean_title = " ".join(str(title or "").split()).strip() or "Product"

    # 1. Overview paragraphs & bullet highlights (strip _sdmap_ JSON & placeholder garbage)
    raw_text = _strip_sdmap_widgets(str(description_text or "")).strip()
    paragraphs = [
        re.sub(r"\s+", " ", p).strip()
        for p in re.split(r"(?:\r?\n\s*){2,}|\r?\n+", raw_text)
        if p and re.search(r"[^\W\d_]", p, flags=re.UNICODE)
    ]
    if paragraphs:
        parts.append("<h2>Product Overview</h2>")
        bullet_items: list[str] = []
        prose_items: list[str] = []
        for para in paragraphs:
            if re.match(r"^(?:[-*•·✓✔▪▸]|(?:\d+[.)]))\s+", para):
                bullet_items.append(re.sub(r"^(?:[-*•·✓✔▪▸]|(?:\d+[.)]))\s+", "", para).strip())
            else:
                prose_items.append(para)
        for para in prose_items:
            parts.append(f"<p>{html.escape(para, quote=False)}</p>")
        if bullet_items:
            parts.append("<h3>Highlights</h3><ul>")
            for item in bullet_items:
                parts.append(f"<li>{html.escape(item, quote=False)}</li>")
            parts.append("</ul>")

    # 2. Key Specifications table (excludes internal IDs when filter provided)
    spec_rows: list[tuple[str, str]] = []
    if isinstance(specifications, dict):
        for k, v in specifications.items():
            key_text = " ".join(str(k or "").split()).strip()
            val_text = " ".join(str(v or "").split()).strip()
            if not key_text or not val_text:
                continue
            if callable(exclude_internal_key) and exclude_internal_key(key_text):
                continue
            spec_rows.append((key_text, val_text))
    if spec_rows:
        parts.append("<h3>Key Specifications</h3>")
        parts.append("<table><thead><tr><th>Feature</th><th>Details</th></tr></thead><tbody>")
        for key_text, val_text in spec_rows:
            parts.append(
                f"<tr><td>{html.escape(key_text, quote=False)}</td>"
                f"<td>{html.escape(val_text, quote=False)}</td></tr>"
            )
        parts.append("</tbody></table>")

    # 3. Available variant options summary (grouped cleanly by attribute name)
    if isinstance(variant_summary, dict):
        option_rows = [
            (str(group).strip(), [str(v).strip() for v in vals if str(v).strip()])
            for group, vals in variant_summary.items()
            if str(group).strip() and isinstance(vals, (list, tuple)) and any(str(v).strip() for v in vals)
        ]
        if option_rows:
            parts.append("<h3>Available Options</h3><ul>")
            for group, vals in option_rows:
                joined = ", ".join(vals[:20]) + (f" (+{len(vals) - 20} more)" if len(vals) > 20 else "")
                parts.append(
                    f"<li><strong>{html.escape(group, quote=False)}:</strong> "
                    f"{html.escape(joined, quote=False)}</li>"
                )
            parts.append("</ul>")

    # 4. Detail gallery images with descriptive alt text (HTTPS skybuybd/alicdn only)
    safe_images: list[str] = []
    for raw_url in images or []:
        url = _safe_public_url(str(raw_url or "").strip())
        if not url or url in safe_images:
            continue
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "https" and (
            host == "skybuybd.com"
            or host.endswith(".skybuybd.com")
            or host == "alicdn.com"
            or host.endswith(".alicdn.com")
        ):
            safe_images.append(url)
        if len(safe_images) >= max_images:
            break
    if safe_images:
        parts.append("<h3>Product Details</h3>")
        for idx, url in enumerate(safe_images, start=1):
            alt = html.escape(f"{clean_title} — detail view {idx}", quote=True)
            src = html.escape(url, quote=True)
            parts.append(f'<p><img src="{src}" alt="{alt}"></p>')

    return "".join(parts).strip()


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
            url = _safe_public_url(candidate)
            if url and url not in urls:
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


def _extract_seller_info(product: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized seller/vendor details from SkyBuy product_data."""
    vendor = product.get("vendor")
    if not isinstance(vendor, dict):
        vendor = {}
    meta = product.get("meta") if isinstance(product.get("meta"), dict) else {}
    seller_id = value_text(first_present(vendor.get("id"), meta.get("vendor_id")))
    store_name = value_text(first_present(vendor.get("store_name"), vendor.get("name")))
    seller_name = value_text(first_present(vendor.get("name"), vendor.get("store_name")))
    info: dict[str, Any] = {}
    if seller_id:
        info["id"] = seller_id
    if seller_name:
        info["name"] = seller_name
    if store_name:
        info["store_name"] = store_name
    for key in ("level", "item_score", "delivery_score", "service_score"):
        val = vendor.get(key)
        if val not in (None, ""):
            info[key] = val
    return info


def _extract_bundle_prices(product: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert SkyBuy quantity_ranges into sorted wholesale price tiers."""
    raw_ranges = first_present(
        product.get("quantity_ranges"),
        product.get("bundle_prices"),
        product.get("price_tiers"),
    )
    if not isinstance(raw_ranges, list):
        return []
    parsed: list[tuple[int, str]] = []
    seen_min: set[int] = set()
    for item in raw_ranges:
        if not isinstance(item, dict):
            continue
        raw_min = first_present(item.get("minimum_qty"), item.get("min_qty"))
        try:
            min_qty = int(raw_min)
        except (TypeError, ValueError):
            continue
        if isinstance(raw_min, bool) or min_qty < 1 or min_qty in seen_min:
            continue
        raw_price = first_present(
            item.get("sale_price"),
            item.get("regular_price"),
            item.get("unit_price"),
            item.get("price"),
        )
        amount = _decimal_value(raw_price)
        if amount is None or amount <= 0:
            continue
        seen_min.add(min_qty)
        price_text = f"{amount:.2f}".rstrip("0").rstrip(".") if amount == amount.to_integral() else f"{amount:.2f}"
        parsed.append((min_qty, price_text))
    parsed.sort(key=lambda pair: pair[0])
    tiers: list[dict[str, Any]] = []
    for idx, (min_qty, unit_price) in enumerate(parsed):
        max_qty = str(parsed[idx + 1][0] - 1) if idx + 1 < len(parsed) else ""
        tiers.append(
            {
                "min_qty": min_qty,
                "max_qty": max_qty,
                "unit_price": unit_price,
            }
        )
    return tiers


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
    source_product = product
    detail_data = details.get("product_data") or {}
    product = dict(detail_data)
    for key, value in source_product.items():
        if value is not None and value != "" and value != [] and value != {}:
            product[key] = value
        elif key not in product:
            product[key] = value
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
    # Prefer product-page gallery images over the search-result thumbnail.
    detail_images = _image_urls(details.get("images"))
    if detail_images:
        images = detail_images
    else:
        images = _image_urls(
            product.get("images"),
            product.get("image"),
            (metadata.get("og:image"),),
        )
    primary_image = str(images[0]) if images else str(product.get("image") or "")
    seller_info = _extract_seller_info(product)
    bundle_prices = _extract_bundle_prices(product)
    description_images = _image_urls(details.get("description_images"))
    spec_lookup = {
        str(k).strip().casefold(): v
        for k, v in specifications.items()
        if v not in (None, "")
    }
    category = first_present(
        category_override,
        product.get("category"),
        product.get("categories"),
        (product.get("meta") or {}).get("category_name")
        if isinstance(product.get("meta"), dict)
        else None,
        spec_lookup.get("product category"),
        keyword,
    )
    brand = first_present(
        product.get("brand"),
        product.get("brandName"),
        spec_lookup.get("brand"),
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
    path_code = _product_page_code(code)
    product_url = str(
        first_present(
            details.get("product_url"),
            _safe_public_url(str(details.get("canonical_url") or "")),
            f"{SITE_URL}/product/{urllib.parse.quote(path_code, safe='-')}",
        )
    )
    canonical_url = _safe_public_url(str(details.get("canonical_url") or ""))
    if canonical_url.rstrip("/").endswith("/undefined"):
        canonical_url = ""
    og_url = _safe_public_url(str(metadata.get("og:url") or ""))
    if og_url.rstrip("/").endswith("/undefined"):
        og_url = ""
    og_image = _safe_public_url(str(metadata.get("og:image") or ""))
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
            "Canonical URL": value_text(canonical_url),
            "Open Graph Title": value_text(metadata.get("og:title")),
            "Open Graph Description": value_text(metadata.get("og:description")),
            "Open Graph URL": value_text(og_url),
            "Open Graph Image": value_text(og_image),
            "Twitter Title": value_text(metadata.get("twitter:title")),
            "Twitter Description": value_text(metadata.get("twitter:description")),
            "Page Price": format_price(page_price),
            "Page Metadata": json_cell(metadata),
            "Source Data": json_cell(product),
            "Seller ID": seller_info.get("id", ""),
            "Seller Name": seller_info.get("name", "") or seller_info.get("store_name", ""),
            "Seller Info": json_cell(seller_info) if seller_info else "",
            "Bundle Prices": json_cell(bundle_prices) if bundle_prices else "",
            "Description Images": json_cell(description_images) if description_images else "",
        }
    )
    return row


def _neutralize_csv_cell(value: str) -> str:
    """Neutralize leading spreadsheet formula triggers while keeping negative numbers."""
    if not value:
        return value
    first = value[0]
    if first in ("=", "+", "@", "\t", "\r"):
        return "'" + value
    if first == "-" and not re.fullmatch(r"-\d+(?:[.,]\d+)*%?", value.strip()):
        return "'" + value
    return value


def write_csv(
    products: list[dict[str, Any]],
    keyword: str,
    output: Path,
    details: list[dict[str, Any] | None] | None = None,
    category_override: str | None = None,
    brand_override: str | None = None,
) -> None:
    """Atomically write products with formula neutralization to CSV."""
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", dir=output.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8-sig", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=HEADERS, extrasaction="ignore")
            writer.writeheader()
            for index, product in enumerate(products):
                row = product_to_row(
                    product,
                    keyword,
                    details[index] if details else None,
                    category_override,
                    brand_override,
                )
                writer.writerow(
                    {
                        key: _neutralize_csv_cell(value)
                        if isinstance(value, str)
                        else value
                        for key, value in row.items()
                    }
                )
            csv_file.flush()
            os.fsync(csv_file.fileno())
        os.replace(temporary_name, output)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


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
