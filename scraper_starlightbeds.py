"""Starlight Beds — imported from its Awin product datafeed, not scraped.

Unlike every other file in this repo, this store has no scraper logic of
its own: Awin lets a publisher download an advertiser's datafeed even
before that advertiser's program is "Joined" (found 2026-10-20 trying this
on Bugaboo, which turned out not to be on Awin at all, then on Kaliedy
Baby & Nursery Store, which worked). Starlight Beds sells mostly adult
mattresses — only the "Children's"/"Starlight Babies" cot-mattress lines
are in scope for this site, filtered by name below.

AWIN_API_KEY must be set (same publisher-level download token used for
every Awin-sourced store, not store-specific) — without it this scraper
does nothing and leaves existing DB rows untouched.
"""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse, parse_qs
import csv
import gzip
import io
import os
import re
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

DB_URL = os.environ.get("DB_URL", "")
AWIN_API_KEY = os.environ.get("AWIN_API_KEY", "")
AWIN_PUBLISHER_ID = "2969487"

SOURCE_STORE = "Starlight Beds"
BRAND_DEFAULT = "Starlight Beds"

FEED_URL = (
    f"https://ui.awin.com/productdata-darwin-download/publisher/"
    f"{AWIN_PUBLISHER_ID}/{AWIN_API_KEY}/1/feed/F2346.csv.gz"
)

# The feed arrives with inconsistent encoding — some fields are clean
# UTF-8, others got double-encoded (real UTF-8 bytes re-interpreted as
# Windows-1252 and re-encoded) somewhere in Awin's/the merchant's own
# pipeline before we ever see it. A blanket "decode as cp1252, re-encode
# as utf-8" round-trip throws on the clean fields, so instead this is a
# plain find-and-replace of the specific mangled sequences actually seen
# in this feed (checked 2026-10-20 against every non-ASCII run in the
# real file) — safe either way since it never touches already-correct text.
MOJIBAKE_FIXES = [
    ("â„¢", "™"),
    ("â€™", "’"),
    ("â€œ", "“"),
    ("â€“", "–"),
    ("â€”", "—"),
    ("â€˜", "‘"),
    ("Â®", "®"),
    ("Ã©", "é"),
    ("Â ", " "),
    ("Â", ""),
    ("â€", '"'),
]


def fix_text(s):
    if not s:
        return s
    for bad, good in MOJIBAKE_FIXES:
        s = s.replace(bad, good)
    return re.sub(r"\s+", " ", s).strip()


# Only the kids/cot-sized lines are in scope — the other ~900 rows in this
# feed are adult mattresses with no place on a baby/kids aggregator.
# "cot" needs the (?!ton) guard — without it \w* greedily extends "cot"
# into "cotton" and pulls in adult mattresses whose only kids-sounding word
# is a cotton filling. Found 2026-10-21: "Silk Alpaca Blackstar Cashmere
# with Rebound Wool Cotton 1000 Pocket Spring Mattress" (a plain adult
# luxury mattress, zero genuine children's branding) leaked in this way,
# in all 4 of its sizes.
KIDS_RE = re.compile(r"\b(kid|toddler|junior|child|bunk|cot(?!ton)|nursery)\w*\b", re.IGNORECASE)

# Every title ends with the exact dimensions in cm ("...Mattress (75cm by
# 190cm)") — now redundant with product-details.html's own "Dimensions"
# spec row (added 2026-10-20, parsed straight from this same title), so
# strip it here instead of showing it twice. The ft-size name right before
# it ("2ft6 Small Single Mattress") stays — that's what actually tells two
# variants of the same mattress apart.
TRAILING_DIMENSIONS_RE = re.compile(r"\s*\(\d{2,3}\s*(?:cm)?\s*(?:x|by|×)\s*\d{2,3}\s*cm\)\s*$", re.IGNORECASE)

# Several lines also carry "(18cm Deep)" mid-title — unlike the size name,
# this doesn't vary between a line's own size variants, so dropping it never
# makes two already-distinct titles collide (checked 2026-10-20 against the
# full live catalogue: every pair that'd become identical already was,
# depth included — a pre-existing duplicate SKU issue on the merchant's own
# side, not something this introduces). Same redundant-with-the-Depth-spec-
# row reasoning as the dimensions strip above.
DEPTH_PAREN_RE = re.compile(r"\s*\(\d{1,2}(?:\.\d+)?\s*(?:cm|\")\s*deep\)", re.IGNORECASE)

# UK bed-size name ("2ft6 Small Single", "4ft6 Double") — same pattern
# product-details.html's own "Size" spec row already parses from this same
# title. Stored as product_type here too so catalog.html can offer it as a
# filter (added 2026-10-21) the same way it already does for e.g. Kids
# Furniture|Crib Bedding's Mattress/Fitted Sheet/Bedding Set types.
MATTRESS_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?ft\d*(?:\s*by\s*\d+(?:\.\d+)?ft\d*)?\s*(?:Small\s+)?(?:Single|Double|King|Shorty))\s*Mattress\s*$", re.IGNORECASE)


def fetch_feed():
    if not AWIN_API_KEY:
        print("AWIN_API_KEY не задан — пропускаем.")
        return []
    r = requests.get(FEED_URL, timeout=60)
    r.raise_for_status()
    raw = gzip.decompress(r.content)
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)


def process_row(row):
    title = fix_text(row.get("title", ""))
    if not KIDS_RE.search(title):
        return None
    dims_match = TRAILING_DIMENSIONS_RE.search(title)
    title = TRAILING_DIMENSIONS_RE.sub("", title)
    depth_match = DEPTH_PAREN_RE.search(title)
    title = re.sub(r"\s+", " ", DEPTH_PAREN_RE.sub("", title)).strip()
    size_match = MATTRESS_SIZE_RE.search(title)
    product_type = size_match.group(1) if size_match else None
    # King is a full adult bed (150x200cm) — the retailer labels every size
    # in a line "Children's", this one included, but no mainstream UK
    # retailer genuinely markets a king-size mattress as a kids' product.
    # Found 2026-10-21: a user questioning why "5ft King" showed up under
    # Kids Furniture. Small Double (4ft6) stays — a real, normal size for
    # an older child's bed, unlike King.
    if product_type and "king" in product_type.lower():
        return None

    price_raw = (row.get("price") or "").replace("GBP", "").strip()
    if not price_raw:
        return None
    sale_raw = (row.get("sale_price") or "").replace("GBP", "").strip()

    # Google-feed convention: `price` is the regular price, `sale_price`
    # (only present when discounted) is what the customer actually pays —
    # mapped onto this codebase's own price_current (what's paid now) /
    # price_original (crossed-out full price) pair.
    on_sale = bool(sale_raw) and float(sale_raw) < float(price_raw)
    price_current = f"£{float(sale_raw):.2f}" if on_sale else f"£{float(price_raw):.2f}"
    price_original = f"£{float(price_raw):.2f}" if on_sale else None
    discount_type = "sale" if on_sale else "none"

    availability = "in_stock" if row.get("availability") == "in_stock" else "out_of_stock"
    description = build_description(row, dims_match, depth_match)
    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id": f"starlightbeds-{row['id']}",
        "name": title[:250],
        "brand": BRAND_DEFAULT,
        "source_store": SOURCE_STORE,
        "image_url": row.get("image_link") or "",
        "images": [row["image_link"]] if row.get("image_link") else [],
        "image_hover_url": None,
        "product_url": row.get("link") or "",
        "category_url": "https://starlightbeds.co.uk/collections/kids-mattresses",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": "Kids Furniture",
        "subcategory": "Mattresses",
        "product_type": product_type,
        "discount_type": discount_type,
        "price_current": price_current,
        "price_original": price_original,
        "currency": "GBP",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description,
        "age_min_months": age_min_months,
        "dimensions_cm": dimensions_cm,
        "material": material,
    }


# product-details.html's own "Dimensions" spec row (added 2026-10-20) reads
# straight off name+description — stripping the dimensions out of the title
# just above quietly broke it, since the description never carried them in
# the first place. Appending the stripped fragment here instead of
# dropping it keeps that spec row working without re-duplicating it in the
# visible title.
#
# A plain "cm" in description check here is NOT enough — several
# descriptions mention the mattress's *depth* in cm ("18cm thickness"),
# which isn't the footprint dimensions this is actually checking for
# (found 2026-10-20 testing against a real product). Match the exact same
# "NNxNN cm" shape the frontend itself looks for instead.
FOOTPRINT_DIMENSIONS_RE = re.compile(r'\d{2,3}\s*(?:cm)?\s*(?:x|by|×)\s*\d{2,3}\s*cm', re.IGNORECASE)
# Mirrors product-details.html's own "Depth" spec regex exactly, so this
# check only fires a false "already there" on the same text that regex
# would itself treat as the depth — a plain "18cm height" mention (seen in
# some descriptions) doesn't match either, same as the frontend.
DEPTH_MENTION_RE = re.compile(r'\d{1,2}(?:\.\d+)?\s*(?:cm|")\s*(?:deep|thick|thickness|depth)', re.IGNORECASE)


def build_description(row, dims_match, depth_match):
    description = fix_text(row.get("description", ""))[:2000]
    if dims_match and not FOOTPRINT_DIMENSIONS_RE.search(description):
        description = f"{description} {dims_match.group(0).strip()}".strip()
    if depth_match and not DEPTH_MENTION_RE.search(description):
        description = f"{description} {depth_match.group(0).strip()}".strip()
    return description


# The Google-feed's own price/sale_price columns turned out unreliable —
# checked 2026-10-20 after a user asked whether feed prices actually match
# the live store: the base `price` matched live for every product spot-
# checked, but `sale_price` was empty on 18 of 69 products that DO have a
# real compare_at_price discount live on the site right now. Rather than
# trust the feed's discount fields at all, re-fetch each product's own
# Shopify products.json (same one-extra-request-per-product pattern used
# elsewhere in this repo for live enrichment) and use its price/
# compare_at_price for the specific variant instead — the feed's `price`
# was accurate, but this is strictly more trustworthy since it's the
# store's own live data, not a once-a-day feed snapshot.
def fetch_live_price(product_url):
    try:
        parsed = urlparse(product_url)
        handle = parsed.path.rstrip("/").split("/")[-1]
        variant_id = parse_qs(parsed.query).get("variant", [None])[0]
        r = requests.get(f"https://{parsed.netloc}/products/{handle}.json", headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        product = r.json().get("product", {})
        variants = product.get("variants", [])
        v = next((v for v in variants if str(v["id"]) == variant_id), None) if variant_id else (variants[0] if variants else None)
        if not v or v.get("price") is None:
            return None
        price = float(v["price"])
        compare_at = float(v["compare_at_price"]) if v.get("compare_at_price") else None
        on_sale = compare_at is not None and compare_at > price
        # This store's products.json doesn't expose a variant "available"
        # field at all (found 2026-10-20 — v.get("available") was silently
        # None for every product, which briefly marked the whole catalogue
        # out of stock and deleted it). Stock status stays sourced from the
        # feed's own `availability`, which was already accurate; only price
        # fields come from this live fetch.
        result = {
            "price_current": f"£{price:.2f}",
            "price_original": f"£{compare_at:.2f}" if on_sale else None,
            "discount_type": "sale" if on_sale else "none",
        }
        # The feed only ever gave us one photo (image_link) — found
        # 2026-10-21 a user noticed every product showed just a single
        # image. Colour/pattern is a separate Shopify *product* per line
        # here (size is the only thing that varies between this product's
        # own variants, see TRAILING_DIMENSIONS_RE's comment above), so
        # every image on the product belongs to every size variant alike —
        # no per-variant filtering needed, unlike Ready Steady Bed.
        images = [img["src"] for img in product.get("images", []) if img.get("src")]
        if images:
            result["images"] = images[:10]
            result["image_url"] = images[0]
            if len(images) > 1:
                result["image_hover_url"] = images[1]
        return result
    except Exception:
        return None


def enrich_live_prices(products, max_workers=10):
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fetch_live_price, p["product_url"]): p for p in products if p.get("product_url")}
        for fut in as_completed(futures):
            p = futures[fut]
            live = fut.result()
            if live:
                p.update(live)
                found += 1
    print(f"Живая цена найдена для {found} из {len(products)} товаров")


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["availability"] == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, valid_ids),
        )
    else:
        cur.execute("DELETE FROM products WHERE source_store = %s", (SOURCE_STORE,))
    print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, product_type, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description,
                age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = EXCLUDED.image_url,
                images          = EXCLUDED.images,
                image_hover_url = EXCLUDED.image_hover_url,
                product_url     = EXCLUDED.product_url,
                category_url    = EXCLUDED.category_url,
                last_seen_at    = EXCLUDED.last_seen_at,
                category        = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory     = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                product_type    = EXCLUDED.product_type,
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                dimensions_cm   = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material        = COALESCE(EXCLUDED.material, products.material),
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Импортируем Starlight Beds (Awin datafeed)")
    print("=" * 50)

    rows = fetch_feed()
    print(f"Всего строк в фиде: {len(rows)}")

    products = [process_row(r) for r in rows]
    products = [p for p in products if p]
    print(f"После фильтрации (детские матрасы): {len(products)}")

    enrich_live_prices(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
