# SkyBuy CSV scraper

This small Python 3 script exports SkyBuy search results to a CSV that keeps the
original columns from `products_export.csv` and adds product detail, category,
brand, stock, price, image, variant, specification, and SEO columns. It uses
SkyBuy's public search endpoint and the Python standard library; there are no
packages to install.

```bash
python3 scraper.py --keyword "sneakers" --output sneakers.csv
python3 scraper.py --keyword "bags" --limit 100 --output bags.csv
python3 scraper.py --keyword "sneakers" --category "Footwear" --brand "Example" \
  --output sneakers.csv
```

The public API returns up to 2,000 matching results for a search, in pages of
40. `--limit` can reduce the number exported. By default, the script also
requests each product page to collect its extra images, specifications,
variants, description (when exposed), and SEO metadata. `--skip-details`
disables those extra requests. `--workers` controls concurrent requests (1–8,
default 4). Respect SkyBuy's terms and avoid excessive repeated runs.

The export includes product name, descriptions, product URL, all available
images, specifications, variants, category, brand, MOQ, rating, seller badges,
stock, regular/discounted price, dimensions, and SEO/Open Graph/Twitter fields.
The original columns remain at the start; new columns are appended. Structured
fields such as `Images`, `Specifications`, `Variants`, `Page Metadata`, and
`Source Data` are JSON strings inside their CSV cells.

Category uses a source category/specification when available, otherwise the
search keyword; `--category` sets an explicit category. Brand is taken from
source data/specifications when present; `--brand` supplies a fallback. Fields
the public source does not provide (for example barcode, stock, or a discount)
are left blank rather than guessed. Unavailable product pages are reported and
their page-only fields remain blank.

Deduplicating products uses a dictionary keyed by product code, so lookup is
average O(1) per product. Fetching and writing `n` products still takes O(n)
total work because every product must be read and exported.

Run the local tests with:

```bash
python3 -m unittest
```

## Sync to CN2BD

`sync_cn2bd.py` fetches SkyBuy product data, opens a visible Selenium-controlled
Chrome window, and lets you sign in to CN2BD yourself. Credentials are not passed
to the script or stored. After sign-in, it checks categories and SKUs and creates
missing categories and products. It is intentionally create-only: existing SKUs
stop the run rather than being updated or overwritten.

Install the browser automation dependency and run, for example:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python sync_cn2bd.py --keyword "sneakers" --limit 20 --max-products 3
```

`--max-products 3` caps the number of products processed by the worker, even if
more products are fetched. Omit it for all fetched products. The worker waits up
to 300 seconds for manual sign-in in Selenium's Chrome window; change this with
`--login-timeout`. `--export-only` writes the fetched rows as JSON instead of
opening Selenium; the output path must not already exist. SkyBuy `Price` maps to
`form.base_price_bdt`; `Original Price` maps to `form.compare_at_price_bdt`.
Weight values with `g` are converted to kilograms. Products without a positive
selling price are rejected before the browser starts. Full detail fetching is
on by default; `--skip-details` is an explicit opt-out. If SkyBuy's detail page
is unavailable or its markup cannot be parsed, a full sync stops before
launching Chrome; use `--skip-details` only to explicitly accept listing-only
data.

Chrome must be installed. The owner panel's category and product list pages must
expose a search field inside their table. The script does not use CN2BD's global
search to check categories or SKUs. If a browser action fails, the error
identifies the SKU and the form step where Selenium stopped.
The scraper merges listing and detail-page images, collects product-page
specifications and variants, and includes every available specification in the
CN2BD specifications repeater. Variant selling prices are mapped into a
matching CN2BD variant price field when provided by the source; if the source
provides a variant price but the form has no price field, the worker stops
instead of silently dropping that price. Existing SKU matches stop before
creation. CN2BD's "slug has already been taken" validation is also treated as a
duplicate product and stops the run; the worker does not change the slug or
retry.
