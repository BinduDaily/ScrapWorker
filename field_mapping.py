"""Generic profile-based Source <-> Destination field mapping, export/import, and live field discovery."""

from __future__ import annotations

import html as _html
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

DEFAULT_MAPPING_PATH = Path.home() / ".config" / "cn2bd-worker" / "field_mapping.json"
PROFILES_DIR = Path.home() / ".config" / "cn2bd-worker" / "profiles"
DEFAULT_PROFILE_NAME = "skybuy-to-cn2bd"

TRANSFORMS: tuple[str, ...] = (
    "auto",
    "text",
    "money",
    "number",
    "weight_kg",
    "html",
    "json",
)

DESCRIPTION_MODES: tuple[str, ...] = ("clean", "sanitized", "plain")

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

DEFAULT_SOURCE_CONFIG: dict[str, str] = {
    "base_url": "https://skybuybd.com",
    "route": "/product/{id}",
    "sample_id": "",
}

DEFAULT_DEST_CONFIG: dict[str, str] = {
    "base_url": "https://cn2bd.com/owner",
    "route": "/products/create",
    "sample_id": "",
}


def slugify_profile_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]+", "-", str(name or "").strip().lower()).strip("-_")
    return (cleaned[:48] or DEFAULT_PROFILE_NAME)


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


def default_connections() -> list[dict[str, Any]]:
    conns: list[dict[str, Any]] = []
    for dest_key, _label, src, enabled in DEFAULT_FIELD_SPECS:
        if not src or src == "(auto)":
            continue
        transform = "auto"
        if dest_key in {"form.base_price_bdt", "form.compare_at_price_bdt"}:
            transform = "money"
        elif dest_key in {"form.stock_qty", "form.moq"}:
            transform = "number"
        elif dest_key in {"form.approx_weight_kg", "form.packing_weight_kg"}:
            transform = "weight_kg"
        elif dest_key == "form.description":
            transform = "html"
        elif dest_key in {"form.images", "form.specifications", "form.variants", "form.prices"}:
            transform = "json"
        conns.append(
            {
                "source": src,
                "destination": dest_key,
                "transform": transform,
                "enabled": bool(enabled),
            }
        )
    return conns


def default_mapping() -> dict[str, Any]:
    return {
        "profile_name": DEFAULT_PROFILE_NAME,
        "source_config": dict(DEFAULT_SOURCE_CONFIG),
        "destination_config": dict(DEFAULT_DEST_CONFIG),
        "shop_name": "China",
        "shop_code": "SKY",
        "auto_create_shop": True,
        "exclude_internal_specs": True,
        "include_seller_in_specs": False,
        "include_seller_ratings_in_specs": False,
        "description_mode": "clean",
        "source_fields": [
            {"path": f, "type": "field", "sample": ""}
            for f in SKYBUY_SOURCE_FIELDS
            if f != "(auto)"
        ],
        "destination_fields": [
            {"id": key, "label": label, "type": "field", "required": key in {"form.name", "form.sku", "form.base_price_bdt"}}
            for key, label, _src, _en in DEFAULT_FIELD_SPECS
        ],
        "connections": default_connections(),
        "fields": {
            key: {"label": label, "source": source, "enabled": enabled}
            for key, label, source, enabled in DEFAULT_FIELD_SPECS
        },
    }


def _sync_fields_from_connections(mapping: dict[str, Any]) -> None:
    """Keep legacy `fields` dict synchronized with `connections` for full compatibility."""
    fields = mapping.get("fields")
    if not isinstance(fields, dict):
        return
    conns = mapping.get("connections")
    if not isinstance(conns, list):
        return
    by_dest: dict[str, list[dict[str, Any]]] = {}
    for conn in conns:
        if isinstance(conn, dict) and conn.get("destination"):
            by_dest.setdefault(str(conn["destination"]), []).append(conn)
    for dest_key, entries in by_dest.items():
        if dest_key not in fields:
            continue
        enabled_entries = [e for e in entries if e.get("enabled", True)]
        if enabled_entries:
            fields[dest_key]["enabled"] = True
            fields[dest_key]["source"] = str(enabled_entries[0].get("source") or "(auto)")
        else:
            fields[dest_key]["enabled"] = False


def validate_mapping(raw: dict[str, Any] | None) -> dict[str, Any]:
    base = default_mapping()
    if not isinstance(raw, dict):
        return base
    base["profile_name"] = slugify_profile_name(raw.get("profile_name", DEFAULT_PROFILE_NAME))
    for cfg_key, default_cfg in (
        ("source_config", DEFAULT_SOURCE_CONFIG),
        ("destination_config", DEFAULT_DEST_CONFIG),
    ):
        raw_cfg = raw.get(cfg_key)
        if isinstance(raw_cfg, dict):
            base[cfg_key] = {
                "base_url": str(raw_cfg.get("base_url", default_cfg["base_url"]) or "").strip(),
                "route": str(raw_cfg.get("route", default_cfg["route"]) or "").strip(),
                "sample_id": str(raw_cfg.get("sample_id", default_cfg["sample_id"]) or "").strip(),
            }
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
    desc_mode = str(raw.get("description_mode", "clean") or "clean").strip().lower()
    base["description_mode"] = desc_mode if desc_mode in DESCRIPTION_MODES else "clean"
    raw_fields = raw.get("fields")
    if isinstance(raw_fields, dict):
        for key, spec in base["fields"].items():
            entry = raw_fields.get(key)
            if not isinstance(entry, dict):
                continue
            spec["enabled"] = bool(entry.get("enabled", spec["enabled"]))
            source = str(entry.get("source", spec["source"]) or "(auto)").strip()
            if source:
                spec["source"] = source

    raw_src = raw.get("source_fields")
    if isinstance(raw_src, list) and raw_src:
        cleaned_src: list[dict[str, str]] = []
        seen_paths: set[str] = set()
        for item in raw_src:
            if isinstance(item, dict) and item.get("path"):
                p = str(item["path"]).strip()
                if p and p not in seen_paths:
                    seen_paths.add(p)
                    cleaned_src.append(
                        {
                            "path": p,
                            "type": str(item.get("type") or "field"),
                            "sample": str(item.get("sample") or "")[:120],
                        }
                    )
        if cleaned_src:
            base["source_fields"] = cleaned_src

    raw_dst = raw.get("destination_fields")
    if isinstance(raw_dst, list) and raw_dst:
        cleaned_dst: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw_dst:
            if isinstance(item, dict) and item.get("id"):
                fid = str(item["id"]).strip()
                if fid and fid not in seen_ids:
                    seen_ids.add(fid)
                    cleaned_dst.append(
                        {
                            "id": fid,
                            "label": str(item.get("label") or fid),
                            "type": str(item.get("type") or "text"),
                            "required": bool(item.get("required", False)),
                        }
                    )
        if cleaned_dst:
            base["destination_fields"] = cleaned_dst

    if isinstance(raw.get("connections"), list):
        conns: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for entry in raw["connections"]:
            if not isinstance(entry, dict):
                continue
            src = str(entry.get("source") or "").strip()
            dst = str(entry.get("destination") or "").strip()
            if not src or not dst or (src, dst) in seen_pairs:
                continue
            seen_pairs.add((src, dst))
            transform = str(entry.get("transform") or "auto").strip().lower()
            if transform not in TRANSFORMS:
                transform = "auto"
            conns.append(
                {
                    "source": src,
                    "destination": dst,
                    "transform": transform,
                    "enabled": bool(entry.get("enabled", True)),
                }
            )
        base["connections"] = conns
        _sync_fields_from_connections(base)
    return base


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".mapping.", dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
    _atomic_write_json(target, validated)
    return validated


def list_profiles(profiles_dir: Path | None = None) -> list[str]:
    base_dir = Path(profiles_dir) if profiles_dir is not None else PROFILES_DIR
    names = {DEFAULT_PROFILE_NAME}
    if base_dir.exists():
        for p in base_dir.glob("*.json"):
            names.add(slugify_profile_name(p.stem))
    return sorted(names)


def load_profile(name: str, profiles_dir: Path | None = None) -> dict[str, Any]:
    base_dir = Path(profiles_dir) if profiles_dir is not None else PROFILES_DIR
    slug = slugify_profile_name(name)
    target = base_dir / f"{slug}.json"
    if not target.exists():
        if slug == DEFAULT_PROFILE_NAME:
            return load_mapping()
        data = default_mapping()
        data["profile_name"] = slug
        return data
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        data = default_mapping()
        data["profile_name"] = slug
        return data
    parsed["profile_name"] = slug
    return validate_mapping(parsed)


def save_profile(mapping: dict[str, Any], profiles_dir: Path | None = None) -> dict[str, Any]:
    validated = validate_mapping(mapping)
    base_dir = Path(profiles_dir) if profiles_dir is not None else PROFILES_DIR
    slug = slugify_profile_name(validated.get("profile_name", DEFAULT_PROFILE_NAME))
    validated["profile_name"] = slug
    _atomic_write_json(base_dir / f"{slug}.json", validated)
    _atomic_write_json(DEFAULT_MAPPING_PATH, validated)
    return validated


def delete_profile(name: str, profiles_dir: Path | None = None) -> bool:
    slug = slugify_profile_name(name)
    if slug == DEFAULT_PROFILE_NAME:
        raise ValueError(f"Cannot delete the default profile '{DEFAULT_PROFILE_NAME}'.")
    base_dir = Path(profiles_dir) if profiles_dir is not None else PROFILES_DIR
    target = base_dir / f"{slug}.json"
    if target.exists():
        target.unlink()
        return True
    return False


def export_profile(mapping: dict[str, Any], out_path: Path) -> Path:
    validated = validate_mapping(mapping)
    target = Path(out_path)
    _atomic_write_json(target, validated)
    return target


def import_profile(in_path: Path, profiles_dir: Path | None = None) -> dict[str, Any]:
    target = Path(in_path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Mapping file must contain a JSON object.")
    validated = validate_mapping(raw)
    if not raw.get("profile_name"):
        validated["profile_name"] = slugify_profile_name(target.stem)
    return save_profile(validated, profiles_dir=profiles_dir)


def is_field_enabled(mapping: dict[str, Any] | None, field_key: str) -> bool:
    if not mapping:
        return True
    conns = mapping.get("connections")
    if isinstance(conns, list) and conns:
        matching = [
            c for c in conns
            if isinstance(c, dict) and str(c.get("destination")) == field_key
        ]
        if matching:
            return any(bool(c.get("enabled", True)) for c in matching)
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


def resolve_source_value(row: dict[str, Any], source_path: str) -> Any:
    """Resolve a row key or dot/bracket path against `row` and its `Source Data` JSON."""
    if not source_path:
        return ""
    if source_path in row:
        return row[source_path]
    # Try dot/index path into Source Data JSON
    raw_source = row.get("Source Data", "")
    data: Any = {}
    if isinstance(raw_source, str) and raw_source.strip():
        try:
            data = json.loads(raw_source)
        except json.JSONDecodeError:
            data = {}
    elif isinstance(raw_source, dict):
        data = raw_source
    cur: Any = data
    for part in re.split(r"\.", source_path):
        if cur is None:
            return ""
        match = re.fullmatch(r"([^\[\]]*)(?:\[(\d*)\])?", part)
        if not match:
            return ""
        key, idx_str = match.group(1), match.group(2)
        if key:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                return ""
        if idx_str is not None:
            if isinstance(cur, list) and cur:
                idx = int(idx_str) if idx_str else 0
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return ""
            else:
                return ""
    return "" if cur is None else cur


def apply_transform(value: Any, transform: str = "auto") -> str:
    t = str(transform or "auto").strip().lower()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value or "").strip()
    if not text:
        return ""
    if t == "json":
        try:
            return json.dumps(json.loads(text), ensure_ascii=False)
        except json.JSONDecodeError:
            return json.dumps(text, ensure_ascii=False)
    if t == "money":
        cleaned = re.sub(r"[^0-9.\-]", "", text)
        try:
            return f"{float(cleaned):.2f}" if cleaned else ""
        except ValueError:
            return ""
    if t == "number":
        m = re.search(r"[0-9]+(?:\.[0-9]+)?", text.replace(",", ""))
        return m.group(0) if m else ""
    if t == "weight_kg":
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(kg|kilograms?|g|grams?)?", text, flags=re.I)
        if not m:
            return ""
        val = float(m.group(1))
        unit = (m.group(2) or "").lower()
        if unit in {"g", "gram", "grams"}:
            val /= 1000.0
        return f"{val:g}"
    if t == "html":
        return text
    if t == "text":
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _html.unescape(text))).strip()
    return text


def _build_route_url(base_url: str, route: str, sample_id: str = "") -> str:
    base = str(base_url or "").strip().rstrip("/")
    rt = str(route or "").strip()
    if not base:
        raise ValueError("Enter a valid Base URL (starting with http:// or https://).")
    if "{id}" in rt:
        if not sample_id:
            raise ValueError("Enter a sample Item ID to substitute into '{id}'.")
        rt = rt.replace("{id}", urllib.parse.quote(sample_id.strip(), safe=""))
    if rt.startswith(("http://", "https://")):
        url = rt
    else:
        url = f"{base}/{rt.lstrip('/')}" if rt else base
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid URL: {url!r} (only http:// and https:// allowed).")
    return url


def extract_json_fields(obj: Any, prefix: str = "", *, max_depth: int = 3, max_fields: int = 120) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def _walk(node: Any, path: str, depth: int) -> None:
        if len(out) >= max_fields or depth > max_depth:
            return
        if isinstance(node, dict):
            for key, val in node.items():
                if len(out) >= max_fields:
                    return
                sub_path = f"{path}.{key}" if path else str(key)
                if isinstance(val, dict) and val and depth < max_depth:
                    _walk(val, sub_path, depth + 1)
                elif isinstance(val, list):
                    if sub_path not in seen:
                        seen.add(sub_path)
                        out.append({"path": f"{sub_path}[]", "type": f"list({len(val)})", "sample": str(val[0])[:80] if val else ""})
                    if val and isinstance(val[0], dict) and depth < max_depth:
                        _walk(val[0], f"{sub_path}[]", depth + 1)
                else:
                    if sub_path not in seen:
                        seen.add(sub_path)
                        out.append({"path": sub_path, "type": type(val).__name__, "sample": str(val)[:80] if val is not None else ""})
        elif isinstance(node, list) and node:
            _walk(node[0], f"{path}[]" if path else "[]", depth + 1)

    _walk(obj, prefix, 0)
    return out


class _FormFieldParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.labels: dict[str, str] = {}
        self.fields: list[dict[str, Any]] = []
        self._in_label_for: str | None = None
        self._label_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "label" and attr.get("for"):
            self._in_label_for = attr["for"]
            self._label_buf = []
        elif t in {"input", "select", "textarea"}:
            ftype = attr.get("type", "text" if t == "input" else t).lower()
            if ftype in {"hidden", "submit", "button", "reset", "csrf"}:
                return
            fid = attr.get("id") or attr.get("name")
            if not fid:
                return
            self.fields.append(
                {
                    "id": fid,
                    "label": attr.get("aria-label") or attr.get("placeholder") or fid,
                    "type": ftype,
                    "required": "required" in attr,
                }
            )

    def handle_data(self, data: str) -> None:
        if self._in_label_for is not None:
            self._label_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "label" and self._in_label_for is not None:
            text = " ".join("".join(self._label_buf).split()).strip(" *:")
            if text:
                self.labels[self._in_label_for] = text
            self._in_label_for = None
            self._label_buf = []


def extract_html_form_fields(page_html: str) -> list[dict[str, Any]]:
    parser = _FormFieldParser()
    parser.feed(page_html or "")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in parser.fields:
        fid = item["id"]
        if fid in seen:
            continue
        seen.add(fid)
        label = parser.labels.get(fid) or item["label"]
        result.append(
            {
                "id": fid,
                "label": label,
                "type": item["type"],
                "required": bool(item["required"]),
            }
        )
    return result


def fetch_source_fields(
    source_config: dict[str, str],
    *,
    timeout: float = 20.0,
) -> list[dict[str, str]]:
    """Discover live fields from a source URL/API using a sample item ID."""
    base_url = str(source_config.get("base_url") or "").strip()
    route = str(source_config.get("route") or "").strip()
    sample_id = str(source_config.get("sample_id") or "").strip()
    url = _build_route_url(base_url, route, sample_id)
    host = urllib.parse.urlparse(url).netloc.lower()

    # SkyBuy fast path: reuse scraper's rich product detail extractor
    if "skybuybd.com" in host and sample_id:
        try:
            import scraper as _scraper

            detail = _scraper.fetch_product_details({"code": sample_id}, timeout=timeout)
            if isinstance(detail, dict) and detail:
                return extract_json_fields(detail)
        except Exception:
            pass

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ScrapyFieldMapper/1.0 (+https://fintech-point.com)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        body = resp.read(2_000_000).decode("utf-8", errors="replace")
    if "json" in ctype or body.lstrip().startswith(("{", "[")):
        data = json.loads(body)
        return extract_json_fields(data)
    # Try Next.js / Nuxt embedded JSON first, else fallback to HTML meta/form tags
    next_match = re.search(
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', body, flags=re.S | re.I
    )
    if next_match:
        try:
            return extract_json_fields(json.loads(next_match.group(1)))
        except json.JSONDecodeError:
            pass
    html_fields = extract_html_form_fields(body)
    if html_fields:
        return [
            {"path": f["id"], "type": f["type"], "sample": f["label"]}
            for f in html_fields
        ]
    # Meta tags fallback for generic product pages
    metas = re.findall(r'<meta[^>]+(?:name|property)=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']', body, flags=re.I)
    if metas:
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for k, v in metas[:80]:
            if k not in seen:
                seen.add(k)
                out.append({"path": f"meta.{k}", "type": "meta", "sample": _html.unescape(v)[:80]})
        return out
    raise ValueError(f"No structured JSON or form fields found at {url}.")


def fetch_destination_fields(
    dest_config: dict[str, str],
    *,
    username: str | None = None,
    password: str | None = None,
    timeout: float = 25.0,
) -> list[dict[str, Any]]:
    """Discover live form fields from a destination URL (HTTP first, Selenium when auth required)."""
    base_url = str(dest_config.get("base_url") or "").strip()
    route = str(dest_config.get("route") or "").strip()
    sample_id = str(dest_config.get("sample_id") or "").strip()
    url = _build_route_url(base_url, route, sample_id)

    # 1. Try lightweight HTTP GET first (works for public HTML forms)
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "ScrapyFieldMapper/1.0 (+https://fintech-point.com)"},
        )
        with urllib.request.urlopen(req, timeout=min(timeout, 15.0)) as resp:
            final_url = resp.geturl() or url
            body = resp.read(2_000_000).decode("utf-8", errors="replace")
        if "/login" not in final_url.lower():
            parsed = extract_html_form_fields(body)
            if len(parsed) >= 2:
                return parsed
    except (urllib.error.URLError, TimeoutError, OSError):
        pass

    # 2. Fall back to headless Selenium when auth/JS/Livewire rendering is required
    if not username or not password:
        raise ValueError(
            "Destination route requires login or JS rendering. Enter email & password in the sidebar Connection drawer and retry."
        )
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    opts = webdriver.ChromeOptions()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1440,960")
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(timeout)
    try:
        login_url = f"{base_url.rstrip('/')}/login"
        driver.get(login_url)
        WebDriverWait(driver, 20).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "input[type='email'], input[id*='email']")
        )
        email_el = driver.find_element(By.CSS_SELECTOR, "input[type='email'], input[id*='email']")
        pw_el = driver.find_element(By.CSS_SELECTOR, "input[type='password']")
        email_el.send_keys(username)
        pw_el.send_keys(password)
        pw_el.submit()
        WebDriverWait(driver, 25).until(lambda d: "/login" not in d.current_url)
        driver.get(url)
        WebDriverWait(driver, 25).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "input, select, textarea")
        )
        raw_fields = driver.execute_script(
            "const out = []; const seen = new Set();"
            "const labels = {};"
            "document.querySelectorAll('label[for]').forEach(l => {"
            "  const t = (l.textContent || '').replace(/[*:\\s]+/g, ' ').trim();"
            "  if (t) labels[l.getAttribute('for')] = t;"
            "});"
            "document.querySelectorAll('input, select, textarea').forEach(el => {"
            "  const t = (el.type || el.tagName).toLowerCase();"
            "  if (['hidden', 'submit', 'button', 'reset', 'search'].includes(t)) return;"
            "  const fid = el.id || el.name;"
            "  if (!fid || seen.has(fid) || fid.startsWith('fi-')) return;"
            "  seen.add(fid);"
            "  out.push({id: fid, label: labels[fid] || el.getAttribute('aria-label') || el.placeholder || fid, type: t, required: !!el.required});"
            "});"
            "return out;"
        )
        if isinstance(raw_fields, list) and raw_fields:
            return raw_fields
        return extract_html_form_fields(driver.page_source)
    finally:
        driver.quit()
