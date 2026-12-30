"""Configurable SkyBuy -> CN2BD field mapping, shop defaults, and spec hygiene."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_MAPPING_PATH = Path.home() / ".config" / "cn2bd-worker" / "field_mapping.json"

INTERNAL_SPEC_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "code",
        "sku",
        "original sku",
        "product id",
        "item id",
        "offer id",
        "shop",
        "shop id",
        "shop code",
        "store",
        "store id",
        "store name",
        "vendor",
        "vendor id",
        "vendor name",
        "seller",
        "seller id",
        "seller name",
        "seller store",
        "seller level",
        "seller item score",
        "seller delivery score",
        "seller service score",
        "barcode",
        "gtin",
        "platform",
        "source",
        "source data",
        "category id",
        "brand id",
        "slug",
        "product url",
        "canonical url",
        "meta robots",
    }
)

SKYBUY_SOURCE_FIELDS: tuple[str, ...] = (
    "(auto)",
    "Product Name",
    "Short Description",
    "SKU",
    "Original SKU",
    "Slug",
    "Barcode",
    "GTIN",
    "Brand",
    "Category",
    "Price",
    "Buying Price",
    "Wholesale Price",
    "Original Price",
    "Regular Price",
    "Discounted Price",
    "Stock Quantity",
    "MOQ",
    "Weight",
    "Description",
    "Description HTML",
    "Images",
    "Description Images",
    "Specifications",
    "Variants",
    "Bundle Prices",
    "Seller ID",
    "Seller Name",
    "Seller Badges",
    "SEO Title",
    "SEO Description",
    "SEO Keywords",
    "Open Graph Title",
    "Open Graph Description",
)

# (cn2bd_key, display_label, default_source, default_enabled)
DEFAULT_FIELD_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    ("form.name", "Product Name", "Product Name", True),
    ("form.subtitle", "Subtitle / Short Desc", "Short Description", True),
    ("form.sku", "SKU", "SKU", True),
    ("form.barcode", "Barcode / GTIN", "Barcode", True),
    ("form.brand", "Brand", "Brand", True),
    ("form.origin", "Origin Country", "(auto)", True),
    ("form.slug", "Slug", "Slug", True),
    ("form.badge_text", "Badge Text", "Seller Badges", True),
    ("form.base_price_bdt", "Base Price (BDT)", "Price", True),
    ("form.compare_at_price_bdt", "Compare-At Price", "Original Price", True),
    ("form.stock_qty", "Stock Quantity", "Stock Quantity", True),
    ("form.moq", "MOQ", "MOQ", True),
    ("form.approx_weight_kg", "Approx Weight (kg)", "Weight", True),
    ("form.packing_weight_kg", "Packing Weight (kg)", "(auto)", True),
    ("form.unit_type", "Unit Type", "(auto)", True),
    ("form.shipping_category", "Shipping Category", "(auto)", True),
    ("form.meta_title", "Meta Title (SEO)", "SEO Title", True),
    ("form.meta_description", "Meta Description (SEO)", "SEO Description", True),
    ("form.description", "Description (Rich HTML)", "Description HTML", True),
    ("form.shop_id", "Storefront Shop", "(auto)", True),
    ("form.images", "Product Gallery Images", "Images", True),
    ("form.specifications", "Specifications", "Specifications", True),
    ("form.variants", "Variants", "Variants", True),
    ("form.prices", "Bundle / Wholesale Prices", "Bundle Prices", True),
)


def _normalize_spec_key(key: str) -> str:
    spaced = re.sub(r"[_\-]+", " ", str(key or ""))
    return " ".join(spaced.casefold().split())


def is_internal_spec_key(key: str) -> bool:
    """Return True if a specification key is an internal/system ID that should be excluded."""
    norm = _normalize_spec_key(key)
    if not norm:
        return True
    if norm in INTERNAL_SPEC_KEYS:
        return True
    if norm.endswith((" id", " sku", " gtin", " barcode")) and norm not in {"grid id"}:
        return True
    return False


def default_mapping() -> dict[str, Any]:
    return {
        "shop_name": "China",
        "shop_code": "SKY",
        "auto_create_shop": True,
        "exclude_internal_specs": True,
        "include_seller_in_specs": False,
        "include_seller_ratings_in_specs": False,
        "fields": {
            key: {"label": label, "source": source, "enabled": enabled}
            for key, label, source, enabled in DEFAULT_FIELD_SPECS
        },
    }


def validate_mapping(raw: dict[str, Any] | None) -> dict[str, Any]:
    base = default_mapping()
    if not isinstance(raw, dict):
        return base
    shop_name = str(raw.get("shop_name", base["shop_name"]) or "").strip()
    shop_code = str(raw.get("shop_code", base["shop_code"]) or "").strip().upper()
    if shop_code and not re.fullmatch(r"[A-Z0-9_\-]{1,16}", shop_code):
        raise ValueError(
            "Shop code must be 1–16 letters, digits, underscores, or hyphens."
        )
    base["shop_name"] = shop_name
    base["shop_code"] = shop_code
    base["auto_create_shop"] = bool(raw.get("auto_create_shop", True))
    base["exclude_internal_specs"] = bool(raw.get("exclude_internal_specs", True))
    base["include_seller_in_specs"] = bool(raw.get("include_seller_in_specs", False))
    base["include_seller_ratings_in_specs"] = bool(
        raw.get("include_seller_ratings_in_specs", False)
    )
    raw_fields = raw.get("fields")
    if isinstance(raw_fields, dict):
        for key, spec in base["fields"].items():
            entry = raw_fields.get(key)
            if not isinstance(entry, dict):
                continue
            spec["enabled"] = bool(entry.get("enabled", spec["enabled"]))
            source = str(entry.get("source", spec["source"]) or "(auto)").strip()
            if source in SKYBUY_SOURCE_FIELDS:
                spec["source"] = source
    return base


def load_mapping(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_MAPPING_PATH
    if not target.exists():
        return default_mapping()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return default_mapping()
    return validate_mapping(data)


def save_mapping(mapping: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    validated = validate_mapping(mapping)
    target = Path(path) if path is not None else DEFAULT_MAPPING_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(validated, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".field_mapping.", dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return validated


def is_field_enabled(mapping: dict[str, Any] | None, field_key: str) -> bool:
    if not mapping:
        return True
    entry = (mapping.get("fields") or {}).get(field_key)
    if not isinstance(entry, dict):
        return True
    return bool(entry.get("enabled", True))


def field_source_override(mapping: dict[str, Any] | None, field_key: str) -> str | None:
    if not mapping:
        return None
    entry = (mapping.get("fields") or {}).get(field_key)
    if not isinstance(entry, dict):
        return None
    source = str(entry.get("source") or "").strip()
    if not source or source == "(auto)":
        return None
    return source

