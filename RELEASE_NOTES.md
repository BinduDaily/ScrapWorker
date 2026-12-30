# Release Notes & Patch History — Scrapy - the scrapper

- **Product:** Scrapy - the scrapper
- **Latest Version:** `1.0.6`
- **Release Date:** `30 December 2026`
- **Copyright:** `© 2026 Fintech Point`

---

## v1.0.6 — 30 December 2026 (Patch)
- **Linux App Icon & Dock Fix:** set `className="scrapy"` (`WM_CLASS=Scrapy`) and `iconphoto=None` on `ttk.Window`, loaded multi-resolution `16–256px` window icons via `iconphoto(True, ...)`.
- **SKU Matrix Persistence Fix:** added `merge_with_saved()`, reloaded Settings matrix tables after upload and on tab switch, and stopped stale UI saves from clearing prior categories/brands/products.
- **`commerce-suite` Sync Alignment:** added `_ensure_brand()`/`form.brand_id`, `_ensure_attribute_groups()`, structured variant `attributes`/`image`/`weight`/`bundle_prices`, `_upload_variant_images()`, per-variant `variant_target` bundle tiers, and templated descriptions (`Highlights`, `Key Specifications`, `Available Options`, `Product Details`).
- **Rebuilt package:** `scrapy-the-scrapper_1.0.6_all.deb` (supersedes `1.0.5`).

---

## v1.0.5 — 30 December 2026 (Patch)
- **VS Code-style Desktop Shell:** slim top bar with search, collapsible sidebar, `▾ CONNECTION` drawer under Settings, and full-height work area.
- **Generic Side-by-Side Field Mapper:** named profiles, Export/Import JSON, configurable Source/Destination routes, live `Fetch fields`, interactive `tk.Canvas` links, one-to-many mappings, and transform rules.
- **Step-Cube Progress Bar, ETA & Stall Diagnostics:** `Overall` + ETA, `Step x/9` + 9-cube single-row Git-style status strip, step timings, and 15s/35s/65s stuck-step watchdog diagnostics.
- **User-Friendly Connection Settings:** auto-creates config (`0o600`) with read-only fallback to `~/.config/cn2bd-worker/.env`; removes `.env` jargon from UI.
- **Description hygiene:** strips `_sdmap_` widget JSON and ignores `<map>`/`<area>`; adds `extract_related_offer_ids()`.
- **Variant Price Upload Fix (`unit_price_bdt`):** `_variant_livewire_payload()` now uploads `unit_price_bdt` (`Variant Price (BDT)`) directly to CN2BD instead of omitting it.
- **Rebuilt package:** `scrapy-the-scrapper_1.0.5_all.deb` (supersedes `1.0.4`).

---

## v1.0.4 — 30 December 2026 (Patch)
- **CN2BD shop check, auto-create & select (`_ensure_shop`):** checks `/owner/shops` by name then code (defaults: `China` / `SKY`), auto-creates missing shops via `/owner/shops/create`, and selects on upload.
- **Clean Specifications hygiene:** filters internal/system IDs out of Specifications by default; seller identity/ratings are opt-in (OFF by default).
- **New `Field mapping` tab (`SkyBuy → CN2BD`):** configure shop defaults, spec hygiene toggles, and per-field Enable/Skip + source overrides (WCAG 2.2 AAA `TCombobox` styling).
- **Livewire bulk variant sync:** single `$wire.$refresh()` write for `data.variants` (live-verified 340 variants in `3.64s`), fixing empty `name`/`sku` validation failures and 340-click Chrome crashes.
- **Rebuilt package:** `scrapy-the-scrapper_1.0.4_all.deb` (supersedes `1.0.3`).

---

## v1.0.3 — 30 December 2026 (Patch)
- **Fixed silent no-op uploads in modular builds (`buddy/` & `Scrapy_Deploy/`):** added missing `__main__` guards in `buddy/sync/cli.py` and `buddy/scraper/exporter.py`, and propagated `PYTHONPATH=ROOT/src` into child upload subprocess.
- **Repository hygiene:** standardized `.gitignore` and untracked `__pycache__/*.pyc` and `worker_errors.log`.
- **Rebuilt package:** `scrapy-the-scrapper_1.0.3_all.deb` (supersedes `1.0.2`).

---

## v1.0.2 — 30 December 2026 (Patch)
- **Performance optimizations:** concurrent image downloads (`ThreadPoolExecutor`), lighter Chrome flags, zero-JSON tuple polling signatures, adaptive `250ms`/`750ms` polling, LRU thumbnail cache (`160`), and mtime-cached `load_uploaded_history()`.

---

## v1.0.1 — 30 December 2026 (Patch)
- **Fixed fetch hang (`Fetching · 0%`) in modular builds (`buddy/` & `Scrapy_Deploy/`):**
  - Restored exact original helper signatures in `buddy/scraper/extractors.py` (`first_present(*values)`, `value_text`, `_decimal_value` with `৳` stripping, `_image_urls(*sources)`), fixing `TypeError: argument of type 'NoneType' is not a container or iterable` during `fetch_product_details()`.
- **Hardened `_fetch_thread()` across all 3 folders:**
  - Now catches unexpected `Exception` errors, logs `{type(error).__name__}: {error}`, persists to `worker_errors.log`, and always transitions cleanly out of `"fetching"` instead of hanging silently.
- **Added regression test:** `test_extractor_helpers_match_original_signatures_and_fetch_never_hangs`.
- **Rebuilt & updated:** `scrapy-the-scrapper_1.0.1_all.deb` and user-level `~/.local/bin/scrapy`.

---

## v1.0.0 — 30 December 2026 (Initial Official Release)
- **Official Brand Identity:** Python Blue (`#3776AB`), Python Yellow (`#FFD43B`), Dark Navy (`#0F172A`), and Gray (`#64748B`), with official app icons (`16–512px`), `favicon.ico`, logo mark, and horizontal lockup.
- **SkyBuy Scraper Hardening:** Gallery vs. description image isolation, seller ID & scores, bundle/wholesale pricing, `abb-` description API fallback, and block-aware inline-`<span>` HTML parsing (fixes Dragonfly `397/415` mismatch).
- **CN2BD Filament v4 Sync:** Rich-editor Alpine resolver + ProseMirror state sync, `_js_click` / `_js_set_value` hardening, FilePond upload grace window, stale-toast filtering, and table search fix.
- **Smart Duplicate Detection:** Local upload history prompt first (with recognizable `[Uploaded]` vs `[Exists on CN2BD]` product labels and timestamps), followed by live pre-flight CN2BD checks strictly in order **Slug → Title → SKU** before creating categories or filling forms.
- **Continuous Multi-Batch Pipeline:** Fetch additional batches from existing results without re-searching, stage more fetched products into the queue even while an upload is running, and track per-batch progress accurately.
- **SKU Mode Management:** Choose between `generate` (`SHOP-CCCBBBPPPVVV` matrix) and `original` (preserve scraped SKUs) in Settings with live preview.
- **WCAG 2.2 AAA Desktop UI:** Light & Dark mode with flat hairline borders, zero nested solid boxes, vivid focus rings, `>= 7.0:1` text/button contrast, keyboard navigation, SL columns, zebra striping, smooth scrolling, and continuous + semantic sub-progress bars.
- **Security:** Atomic `0o600` `.env` & history writes, strict HTTPS/host/SSRF/magic-bytes validation, formula-neutralized CSV export, and redacted rotating error logs.
