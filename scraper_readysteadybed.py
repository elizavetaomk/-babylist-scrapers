"""Ready Steady Bed — imported from its Awin product datafeed, not scraped.

Same "feed access doesn't require program approval" approach as
scraper_starlightbeds.py (see that file's docstring for how this was
found). This feed is one row per colour variant, not per product — rows
sharing the same merchant_deep_link are the same physical item in
different colours, with product_name itself NOT naming the colour
(merchant_product_id does, as a trailing descriptor after a SKU-code
prefix like "ZK ZK3 Alfresco Stone" → "Alfresco Stone"), so that's
stripped out and appended to the name per row.

AWIN_API_KEY must be set (same publisher-level download token as every
Awin-sourced store) — without it this scraper does nothing.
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

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

DB_URL = os.environ.get("DB_URL", "")
AWIN_API_KEY = os.environ.get("AWIN_API_KEY", "")
AWIN_PUBLISHER_ID = "2969487"

SOURCE_STORE = "Ready Steady Bed"
BRAND_DEFAULT = "Ready Steady Bed"

FEED_COLUMNS = (
    "data_feed_id,merchant_id,merchant_name,aw_product_id,aw_deep_link,aw_image_url,"
    "aw_thumb_url,category_id,category_name,brand_id,brand_name,merchant_product_id,"
    "merchant_category,product_name,description,merchant_deep_link,merchant_image_url,"
    "currency,search_price,stock_quantity,condition,alternate_image,stock_status"
)
FEED_URL = (
    f"https://productdata.awin.com/datafeed/download/apikey/{AWIN_API_KEY}/"
    f"fid/113387/format/csv/language/en/delimiter/%2C/compression/gzip/"
    f"adultcontent/1/columns/{FEED_COLUMNS}/"
)

CATEGORY_MAP = {
    "Furniture > Chairs > Bean Bag Chairs":                       "Soft Seating",
    "Home & Garden":                                              "Soft Seating",
    "Furniture > Futons > Futon Pads":                            "Beds",
    "Furniture > Futons":                                         "Beds",
    "Furniture > Baby & Toddler Furniture > Play Sofas":          "Soft Seating",
    "Furniture > Outdoor Furniture > Outdoor Seating > Outdoor Sofas": "Soft Seating",
    "Furniture > Baby & Toddler Furniture > Baby & Toddler Furniture Sets": "Bundle",
    "Home & Garden > Linens & Bedding > Bedding > Bed Sheets":    "Crib Bedding",
}


def fix_text(s):
    if not s:
        return s
    # \x92 (Windows-1252 right single quote) leaking through as a raw
    # control byte — found 2026-10-20, this feed's own apostrophes ("Children\x92s").
    s = s.replace("\x92", "’").replace("\x93", "“").replace("\x94", "”")
    return re.sub(r"\s+", " ", s).strip()


# Strips the leading SKU-code tokens (all-caps/digits/symbols, no lowercase
# letter) off merchant_product_id, leaving just the readable colour/style
# descriptor — "ZK ZK3 Alfresco Stone" → "Alfresco Stone". Verified against
# all 84 real product groups in this feed (2026-10-20) before relying on it.
def variant_suffix(merchant_product_id):
    # Some rows carry an internal "#RSB" tag stuck on the end (found
    # 2026-10-20) — not meant for a customer-facing name.
    merchant_product_id = re.sub(r"#\w+\s*$", "", merchant_product_id).strip()
    tokens = merchant_product_id.split()
    i = 0
    while i < len(tokens) and not any(c.islower() for c in tokens[i]):
        i += 1
    return " ".join(tokens[i:]) or merchant_product_id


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
    merchant_cat = row.get("merchant_category", "")
    subcategory = CATEGORY_MAP.get(merchant_cat)
    if subcategory is None:
        return None

    base_name = fix_text(row.get("product_name", ""))
    suffix = fix_text(variant_suffix(row.get("merchant_product_id", "")))
    name = f"{base_name} - {suffix}" if suffix else base_name

    price_raw = (row.get("search_price") or "").strip()
    if not price_raw:
        return None

    stock_status = (row.get("stock_status") or "").strip().lower()
    availability = "in_stock" if stock_status == "in stock" else "out_of_stock"
    description = fix_text(row.get("description", ""))[:2000]
    search_text = f"{name} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id": f"readysteadybed-{row['aw_product_id']}",
        "name": name[:250],
        "brand": BRAND_DEFAULT,
        "source_store": SOURCE_STORE,
        "image_url": row.get("merchant_image_url") or "",
        "images": [row["merchant_image_url"]] if row.get("merchant_image_url") else [],
        "image_hover_url": None,
        "product_url": row.get("merchant_deep_link") or "",
        "category_url": "https://readysteadybed.co.uk/collections/kids",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": "Kids Furniture",
        "subcategory": subcategory,
        "discount_type": "none",
        "price_current": f"£{float(price_raw):.2f}",
        "price_original": None,
        "currency": row.get("currency") or "GBP",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description,
        "age_min_months": age_min_months,
        "dimensions_cm": dimensions_cm,
        "material": material,
    }


# This feed never carries a sale/compare-at price at all (process_row
# above always sets discount_type="none") — checked 2026-10-20 after a user
# asked whether feed prices match the live store: 185 of 212 products
# turned out to have a real, live compare_at_price discount the feed just
# doesn't expose. Re-fetches each product's own Shopify products.json for
# the specific variant instead of trusting the feed's price at all — same
# pattern as scraper_starlightbeds.py's enrich_live_prices().
def fetch_live_price(product_url):
    try:
        parsed = urlparse(product_url)
        handle = parsed.path.rstrip("/").split("/")[-1]
        variant_id = parse_qs(parsed.query).get("variant", [None])[0]
        r = requests.get(f"https://{parsed.netloc}/products/{handle}.json", headers=HTTP_HEADERS, timeout=20)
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
        # This store's products.json also has no variant "available" field
        # (same gap found in scraper_starlightbeds.py 2026-10-20 — trusting
        # it here marked the whole catalogue out of stock and deleted it).
        # Stock status stays sourced from the feed's own `stock_status`.
        result = {
            "price_current": f"£{price:.2f}",
            "price_original": f"£{compare_at:.2f}" if on_sale else None,
            "discount_type": "sale" if on_sale else "none",
        }
        # The feed only ever gave us one photo (merchant_image_url) — found
        # 2026-10-21 a user noticed every product showed just a single
        # image. Unlike Starlight Beds, colour IS a variant here (not a
        # separate product), and this product's own images array mixes
        # every colour's photos together — Shopify tags each colour-specific
        # shot with the matching variant_ids, while genuinely shared shots
        # (detail/lifestyle photos reused across every colour) carry an
        # empty variant_ids list. Keep this variant's own photo first, then
        # the shared ones; drop every other colour's photos.
        images_data = product.get("images", [])
        own_image = next((img["src"] for img in images_data if v["id"] in (img.get("variant_ids") or [])), None)
        shared_images = [img["src"] for img in images_data if not img.get("variant_ids")]
        images = ([own_image] if own_image else []) + [s for s in shared_images if s != own_image]
        if not images:
            images = [img["src"] for img in images_data if img.get("src")]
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
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description,
                age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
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
    print("Импортируем Ready Steady Bed (Awin datafeed)")
    print("=" * 50)

    rows = fetch_feed()
    print(f"Всего строк в фиде: {len(rows)}")

    products = [process_row(r) for r in rows]
    products = [p for p in products if p]
    print(f"После классификации: {len(products)}")

    enrich_live_prices(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
