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
The detail parser supports SkyBuy's current Next.js embedded product payload,
including specification dictionaries, variant SKUs/prices/stock, and gallery
images. Numeric search codes are translated to SkyBuy's obfuscated product
page route automatically. A valid `product_url`, `url`, or `href` supplied
with a product record is preferred.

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
Chrome window, and signs in to CN2BD manually unless credentials are supplied by
either manager. It creates missing categories and products, skips existing SKUs
and duplicate slugs, and never updates or overwrites existing products.

Install the browser automation dependency and run, for example:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python sync_cn2bd.py --keyword "sneakers" --limit 20 --max-products 3
```

`--max-products 3` caps the number of products processed by the worker, even if
more products are fetched. Omit it for all fetched products. The worker waits up
to 300 seconds for sign-in in Selenium's Chrome window; change this with
`--login-timeout`. `--export-only` writes the fetched rows as JSON instead of
opening Selenium; the output path must not already exist. SkyBuy `Price` maps to
`form.base_price_bdt`; `Original Price` maps to `form.compare_at_price_bdt`.
Weight values with `g` are converted to kilograms. Products without a positive
selling price are rejected before the browser starts. Full detail fetching is
on by default; `--skip-details` is an explicit opt-out. If an individual
SkyBuy detail page is unavailable or cannot be parsed, the worker warns and
uses that product's listing data, leaving unavailable fields blank; it
continues with the other products.

Chrome must be installed. The owner panel's category and product list pages must
expose a search field inside their table. The script does not use CN2BD's global
search to check categories or SKUs. If a browser action fails, the error
identifies the SKU and the form step where Selenium stopped.
The scraper fetches the long description through SkyBuy's product-description
API using the product code and the header required by SkyBuy's current frontend.
The source HTML is sanitized and copied into CN2BD's rich-text description
field, then verified against its text, images, links, and meaningful rich
structure. Harmless editor-added wrappers and style normalization are tolerated;
missing description content is still treated as a product failure. Plain text
descriptions are also supported.
If the source description or a product detail page is unavailable, the worker
warns, leaves only that field blank, and continues with the remaining available
product data; an optional missing field does not stop the upload queue.
SkyBuy image-only description templates are detected separately from readable
text. Their images are retained both in the rich description and the product
image list. Scripts, unsafe links, event-handler attributes, and unsafe style
values are removed before the rich description is inserted.
Rows missing CN2BD-required product values are reported and skipped individually,
so later valid products in the same queue are still attempted.
The scraper merges listing and detail-page images, collects product-page
specifications and variants, and includes every available specification in the
CN2BD specifications repeater. Variant selling prices are mapped into a
matching CN2BD variant price field when provided by the source; if the form has
no price field, the worker warns and skips only that price while continuing to
fill the rest of the variant. Existing SKU matches and CN2BD's
"slug has already been taken" response are logged and skipped so later products
can continue. The worker does not change a duplicate slug or retry it.
Category lookup reuses an existing exact-name category regardless of its
current parent. The worker applies the source parent-child path only when
creating categories that do not already exist.
Each product is attempted independently: a product or category failure is
recorded immediately and the worker continues when the CN2BD browser session
can be recovered. Partial failures produce a nonzero worker result while
retaining per-product outcomes for retry. A stale element response during
submission is not blindly retried, since CN2BD may already have saved the
product; the worker checks for a redirect or success notification instead.
Product images are uploaded sequentially, with CN2BD's per-file completion
notification confirmed before the next image or product form is submitted.
Cancellation finishes the current product before stopping.

## Worker manager interface

Start the local manager with:

```bash
.venv/bin/python worker_ui.py
```

Open the printed `http://127.0.0.1:8765` address in VS Code's Simple Browser.
Enter the SkyBuy source URL, search keyword, CN2BD owner URL, and optional
sign-in details in the top connection bar. Search
results show each product's image, title, price, and MOQ. The full-width
results, fetched-products, and upload-queue tables are separate tabs with
independent filters and pagination; switching tabs preserves selections.
The side navigation switches between the workflow, numeric limits, and
activity/error log. Failed or unfinished products remain in the queue, where
they can be retried; **Cancel after current** stops safely between products.
Web thumbnails are served through a local endpoint restricted to HTTPS images
from SkyBuy's product-image CDN.
Select no more products than the **Fetch number**, then fetch details; only
those selected products are fetched. Move reviewed products into the upload
queue, then upload selected queued rows. The manager enforces fetch/create
limits and shows live progress/output. Optional CN2BD
username/password fields are cleared after upload begins, never saved, and sent
to the worker over stdin rather than command arguments. Leave both blank to
sign in manually in Selenium's visible Chrome window. The manager listens only
on localhost and only accepts SkyBuy and CN2BD URLs.
Search, fetch, and upload progress is shown in a progress bar and in the verbose
live output. **Reset tables** clears the current result/fetched/upload tables
without deleting the live output. Failures are appended with timestamps and
captured diagnostic output to `worker_errors.log` beside the scripts; the live
output shows the path to the saved error log.

## Native desktop manager

For the native desktop window, install the Python dependencies and Tk support
for the Python version used to create `.venv`, then run:

```bash
sudo apt install python3.14-tk
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python worker_desktop.py
```

On Linux, install the Tk package matching the Python interpreter used by the
virtual environment (for example, `python3.14-tk` for Python 3.14). Windows and
macOS Python installers normally include Tk support. The desktop uses
Tkinter with ttkbootstrap's Flatly theme and Pillow for product thumbnails.
Its aligned top connection bar keeps source/destination URLs, keyword, and
optional credentials together; the sidebar separates Workflow, Settings, and
Activity & errors. The workflow gives results, fetched products, and the upload
queue distinct tabs with consistent filters, selection controls, and visible
product metadata. Fetch/create limits, SKU generation settings, live progress,
and per-product upload outcomes remain available.

The desktop delegates search, fetch, upload, cancellation, progress, and
persistent error logging to the same `WorkerController` used by the local web
manager. Search runs off the UI thread, so the window remains responsive.
Failed or pending products remain queued for retry. **Reset tables** clears
workflow tables without deleting live output.

The desktop Settings page includes the SKU matrix. Its format is
`SHOP-CCCBBBPPPVVV` (for example `SKY-001002019043`): a
three-letter shop code followed by 3-digit category, brand, product, and
variation IDs. Category and brand IDs are assigned automatically, saved, and
editable in their matrices; product/variant assignments remain stable across
retries. Previously assigned category/brand IDs are reserved, so changing a
matrix cannot silently reuse an ID for a different name. The product row uses
variation `000`, and each variant gets its own numbered SKU. Starting values
and the shop code are configurable. Settings are stored in
`~/.config/cn2bd-worker/sku_matrix.json`. This generator is enabled for desktop
uploads; the web manager continues using its existing source SKUs.

The desktop manager uses the same optional credential handling as the web
manager. Both fields must be supplied together. They are not saved or put in
process arguments; the password field is cleared after starting the upload and
the credentials are passed to the worker through a private stdin pipe. If both
fields are blank, sign in manually in Chrome. Any additional sign-in challenge
must still be completed in the visible Selenium-controlled Chrome window.
