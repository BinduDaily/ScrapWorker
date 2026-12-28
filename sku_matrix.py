"""Persistent, deterministic SKU generation for the desktop uploader."""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


DEFAULT_SETTINGS_PATH = (
    Path.home() / ".config" / "cn2bd-worker" / "sku_matrix.json"
)
ID_FIELDS = ("category", "brand", "product", "variation")


def default_settings() -> dict[str, Any]:
    return {
        "shop_code": "SKY",
        "starts": {name: 1 for name in ID_FIELDS},
        "categories": [],
        "brands": [],
        "products": {},
        "variants": {},
    }


def _positive_id(value: Any, label: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer from 1 to 999.")
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be an integer from 1 to 999.") from error
    minimum = 0 if allow_zero else 1
    if number < minimum or number > 999:
        raise ValueError(f"{label} must be from {minimum} to 999.")
    return number


def _normal_name(value: str) -> str:
    return " ".join(value.split()).casefold()


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(settings, dict):
        raise ValueError("SKU matrix settings must be an object.")
    normalized = default_settings()
    normalized["shop_code"] = str(settings.get("shop_code", "SKY")).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", normalized["shop_code"]):
        raise ValueError("Shop code must be exactly three letters (A-Z).")

    starts = settings.get("starts", {})
    if not isinstance(starts, dict):
        raise ValueError("SKU starting values must be an object.")
    normalized["starts"] = {
        name: _positive_id(starts.get(name, 1), f"{name.title()} start")
        for name in ID_FIELDS
    }

    for group in ("categories", "brands"):
        entries = settings.get(group, [])
        if not isinstance(entries, list):
            raise ValueError(f"SKU {group} matrix must be a list.")
        clean_entries = []
        seen_names: set[str] = set()
        seen_ids: set[int] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"Each SKU {group} entry must be an object.")
            name = str(entry.get("name", "")).strip()
            if not name:
                continue
            number = _positive_id(entry.get("id"), f"{group.title()} ID")
            key = _normal_name(name)
            if key in seen_names or number in seen_ids:
                raise ValueError(
                    f"SKU {group} names and IDs must each be unique."
                )
            seen_names.add(key)
            seen_ids.add(number)
            clean_entries.append({"name": name, "id": number})
        normalized[group] = clean_entries

    products = settings.get("products", {})
    variants = settings.get("variants", {})
    if not isinstance(products, dict) or not isinstance(variants, dict):
        raise ValueError("Saved SKU assignments must be objects.")
    clean_products: dict[str, dict[str, Any]] = {}
    seen_product_ids: set[tuple[int, int, int]] = set()
    for key, value in products.items():
        if not isinstance(value, dict):
            raise ValueError("Saved product SKU assignments must be objects.")
        category_id = _positive_id(value.get("category_id"), "Category ID")
        brand_id = _positive_id(value.get("brand_id"), "Brand ID", allow_zero=True)
        product_id = _positive_id(value.get("product_id"), "Product ID")
        category_name = str(value.get("category", "")).strip()
        brand_name = str(value.get("brand", "")).strip()
        product_scope = (category_id, brand_id, product_id)
        if product_scope in seen_product_ids:
            raise ValueError("Saved product IDs must be unique within category and brand.")
        seen_product_ids.add(product_scope)
        clean_products[str(key)] = {
            "category_id": category_id,
            "brand_id": brand_id,
            "product_id": product_id,
            "category": category_name,
            "brand": brand_name,
        }

    for group, id_field, name_field in (
        ("categories", "category_id", "category"),
        ("brands", "brand_id", "brand"),
    ):
        historical_names: dict[int, set[str]] = {}
        for assignment in clean_products.values():
            number = assignment[id_field]
            name = _normal_name(assignment[name_field])
            if number and name:
                historical_names.setdefault(number, set()).add(name)
        for entry in normalized[group]:
            owners = historical_names.get(entry["id"], set())
            if owners and _normal_name(entry["name"]) not in owners:
                raise ValueError(
                    f"{group.title()} ID {entry['id']} is reserved by an earlier "
                    "SKU assignment."
                )

    normalized["products"] = clean_products
    clean_variants: dict[str, dict[str, int]] = {}
    for product_key, assignments in variants.items():
        if not isinstance(assignments, dict):
            raise ValueError("Saved variant assignments must be objects.")
        clean_variants[str(product_key)] = {
            str(key): _positive_id(value, "Variation ID")
            for key, value in assignments.items()
        }
    normalized["variants"] = clean_variants
    return normalized


def load_settings(path: Path | None = None) -> dict[str, Any]:
    source = path or DEFAULT_SETTINGS_PATH
    if not source.exists():
        return default_settings()
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read SKU settings from {source}: {error}") from error
    return validate_settings(data)


def save_settings(settings: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = path or DEFAULT_SETTINGS_PATH
    normalized = validate_settings(settings)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=target.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(normalized, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_name, target)
    except OSError:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return normalized


def _allocate_matrix_id(
    entries: list[dict[str, Any]],
    name: str,
    start: int,
    group: str,
    reserved_ids: set[int] | None = None,
) -> int:
    key = _normal_name(name)
    for entry in entries:
        if _normal_name(entry["name"]) == key:
            return entry["id"]
    used = {entry["id"] for entry in entries}
    used.update(reserved_ids or ())
    for number in range(start, 1000):
        if number not in used:
            entries.append({"name": " ".join(name.split()), "id": number})
            return number
    raise ValueError(f"No {group} IDs remain in the configured 3-digit range.")


def _allocate_assignment(
    assignments: dict[str, int],
    key: str,
    start: int,
    label: str,
    scope_prefix: str | None = None,
) -> int:
    if key in assignments:
        return assignments[key]
    used = {
        value
        for assignment_key, value in assignments.items()
        if scope_prefix is None or assignment_key.startswith(scope_prefix)
    }
    for number in range(start, 1000):
        if number not in used:
            assignments[key] = number
            return number
    raise ValueError(f"No {label} IDs remain in the configured 3-digit range.")


def _variant_records(row: dict[str, str]) -> list[dict[str, Any]]:
    raw = row.get("Variants", "").strip()
    if not raw:
        return []
    try:
        variants = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("Variant data is not valid JSON.") from error
    if isinstance(variants, dict):
        nested = next(
            (
                value
                for key, value in variants.items()
                if key.casefold() in {"variants", "items", "rows"}
                and isinstance(value, list)
            ),
            None,
        )
        variants = nested if nested is not None else [variants]
    if not isinstance(variants, list):
        raise ValueError("Variant data must be a list.")
    records: list[dict[str, Any]] = []
    for variant in variants:
        if isinstance(variant, dict):
            records.append(dict(variant))
        elif isinstance(variant, str) and variant.strip():
            records.append({"name": variant.strip()})
        else:
            raise ValueError("Each variant must be an object or non-empty name.")
    return records


def _variant_key(variant: dict[str, Any], occurrence: int) -> str:
    source_sku = str(variant.get("sku") or variant.get("variant_sku") or "").strip()
    if source_sku:
        return f"sku:{source_sku.casefold()}"
    ignored = {
        "image",
        "price",
        "sale_price",
        "regular_price",
        "stock",
        "stock_qty",
        "stock_quantity",
        "quantity",
        "sku",
        "variant_sku",
        "weight",
    }
    identity = {
        key: value
        for key, value in sorted(variant.items())
        if key.casefold().replace(" ", "_") not in ignored and value not in (None, "")
    }
    if not identity:
        identity = {"position": occurrence}
    return "attributes:" + json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def apply_sku_matrix(
    rows: list[dict[str, str]], settings: dict[str, Any]
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    state = validate_settings(settings)
    output: list[dict[str, str]] = []
    for source_row in rows:
        row = dict(source_row)
        row.pop("SKU Generation Error", None)
        try:
            source_sku = row.get("SKU", "").strip()
            if not source_sku:
                raise ValueError("Product is missing its source SKU.")
            category = row.get("Category", "").strip() or "Uncategorized"
            brand = row.get("Brand", "").strip()
            variants = _variant_records(row)
            variation_start = state["starts"]["variation"]
            if len(variants) > 1000 - variation_start:
                raise ValueError(
                    "This product has more variants than the configured "
                    "3-digit variation range can represent."
                )

            product_key = source_sku.casefold()
            product_assignment = state["products"].get(product_key)
            if product_assignment is None:
                reserved_category_ids = {
                    item["category_id"] for item in state["products"].values()
                }
                reserved_brand_ids = {
                    item["brand_id"]
                    for item in state["products"].values()
                    if item["brand_id"]
                }
                category_id = _allocate_matrix_id(
                    state["categories"],
                    category,
                    state["starts"]["category"],
                    "category",
                    reserved_category_ids,
                )
                brand_id = (
                    _allocate_matrix_id(
                        state["brands"],
                        brand,
                        state["starts"]["brand"],
                        "brand",
                        reserved_brand_ids,
                    )
                    if brand
                    else 0
                )
                product_scope = (category_id, brand_id)
                used_product_ids = {
                    item["product_id"]
                    for item in state["products"].values()
                    if (item["category_id"], item["brand_id"]) == product_scope
                }
                product_id = next(
                    (
                        number
                        for number in range(state["starts"]["product"], 1000)
                        if number not in used_product_ids
                    ),
                    None,
                )
                if product_id is None:
                    raise ValueError(
                        "No product IDs remain in this category and brand matrix."
                    )
                product_assignment = {
                    "category_id": category_id,
                    "brand_id": brand_id,
                    "product_id": product_id,
                    "category": _normal_name(category),
                    "brand": _normal_name(brand),
                }
                state["products"][product_key] = product_assignment
            category_id = product_assignment["category_id"]
            brand_id = product_assignment["brand_id"]
            product_id = product_assignment["product_id"]
            prefix = (
                f"{state['shop_code']}-{category_id:03d}"
                f"{brand_id:03d}{product_id:03d}"
            )
            row["SKU"] = f"{prefix}000"

            variant_assignments = state["variants"].setdefault(product_key, {})
            occurrences: dict[str, int] = {}
            for variant in variants:
                identity = _variant_key(variant, 1)
                occurrences[identity] = occurrences.get(identity, 0) + 1
                identity = f"{identity}#{occurrences[identity]}"
                variation_id = _allocate_assignment(
                    variant_assignments,
                    identity,
                    variation_start,
                    "variation",
                )
                variant["sku"] = f"{prefix}{variation_id:03d}"
            row["Variants"] = json.dumps(
                variants, ensure_ascii=False, separators=(",", ":")
            )
        except ValueError as error:
            row["SKU Generation Error"] = str(error)
        output.append(row)
    return output, state
