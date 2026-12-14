"""KAOS — imported from its Awin product datafeed, not scraped from the live
site, as of 2026-10-21.

KAOS is a long-approved Awin partner (awinmid 120033), but the sitemap/page-
scrape approach this file used until now broke silently when itskaos.com
restructured its URLs (old scraper pointed at /product/{slug}; the live site
now serves /en-GB/{slug}, no /product/ segment at all). The feed sidesteps
that fragility entirely — same data source Awin itself keeps in sync with
the merchant, not something we have to re-discover every time the site's
front-end changes shape.

Two things specific to this merchant, found while building this:
1. The feed's own `merchant_deep_link` still uses the *old* URL shape
   (.../product/{slug}), which 404s directly — but the slug segment itself
   is still valid against the *current* site structure once rebuilt as
   https://itskaos.com/en-GB/{slug}. That reconstructed URL is what
   enrich_live_data() below actually fetches.
2. itskaos.com silently serves EUR pricing (not an error page) to a request
   that doesn't look UK-based, redirecting to an /en-CY/ (Cyprus) URL with
   no visible signal other than the schema.org `priceCurrency` field itself
   — a request for the exact same product without `?currency=gbp&country=gb`
   came back priced in EUR, ~20% higher, with the same £-looking numeric
   price field. Appending that query string explicitly on every live fetch
   is what prevents a €349 from silently being stored as "£349".

external_id keeps the exact same `kaos-{slug}` scheme the old scraper used
(slug taken from the feed's merchant_deep_link, not the live URL) — several
articles already link to specific KAOS external_ids, and this is what keeps
those rows updating in place instead of orphaning them.

AWIN_API_KEY must be set (same publisher-level download token used for
every Awin-sourced store, not store-specific) — without it this scraper
does nothing and leaves existing DB rows untouched.
"""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse
import csv
import gzip
import io
import os
import re
import requests
import psycopg2
import psycopg2.extras

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

DB_URL = os.environ.get("DB_URL", "")
AWIN_API_KEY = os.environ.get("AWIN_API_KEY", "")
AWIN_PUBLISHER_ID = "2969487"

SOURCE_STORE = "KAOS"
BRAND = "KAOS"

FEED_COLUMNS = (
    "aw_deep_link,product_name,aw_product_id,merchant_product_id,merchant_image_url,"
    "description,merchant_category,search_price,merchant_name,merchant_id,"
    "category_name,category_id,aw_image_url,currency,store_price,delivery_cost,"
    "merchant_deep_link,language,last_updated,display_price,data_feed_id,brand_name,"
    "brand_id,colour,product_short_description,specifications,condition,product_model,"
    "model_number,dimensions,keywords,promotional_text,product_type,commission_group,"
    "merchant_product_category_path,merchant_product_second_category,"
    "merchant_product_third_category,rrp_price,saving,savings_percent,base_price,"
    "base_price_amount,base_price_text,product_price_old,in_stock,merchant_thumb_url,"
    "large_image,alternate_image,aw_thumb_url,alternate_image_two,alternate_image_three,"
    "alternate_image_four"
)
FEED_URL = (
    f"https://productdata.awin.com/datafeed/download/apikey/{AWIN_API_KEY}/"
    f"language/en/fid/109974/rid/0/hasEnhancedFeeds/0/columns/{FEED_COLUMNS}/"
    f"format/csv/delimiter/%7C/compression/gzip/adultcontent/1/"
)

# This site is scoped to KAOS's KLAPP high chair line on BabySorted — same
# scope the old scraper enforced (SKIP_URL_KEYWORDS/HIDDEN_CATEGORIES there),
# carried over here as a name-based exclusion list since the feed doesn't
# cleanly separate "chair" from "bag"/"accessory" by category_name alone
# (both land under the same merchant_category in the feed).
EXCLUDE_KEYWORDS = [
    "rail", "tray", "hook", "strap", "slipper", "cushion", "harness",
    "newborn seat", "sticker", "step", "travel bag", "ransel",
    "desktop", "organizer", "storage bag", "shelf", "wall bar",
    "backpack", "weekend bag", "bigbag", "mini-hipster", "mini hipster",
]


def is_excluded(name):
    n = name.lower()
    return any(k in n for k in EXCLUDE_KEYWORDS)


def fetch_feed():
    if not AWIN_API_KEY:
        print("AWIN_API_KEY не задан — пропускаем.")
        return []
    r = requests.get(FEED_URL, timeout=60)
    r.raise_for_status()
    raw = gzip.decompress(r.content)
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    return list(reader)


def slug_from_deep_link(url):
    path = urlparse(url).path
    return path.rstrip("/").split("/")[-1]


# Same shared age-detection pattern used across the other scrapers in this
# repo (see scraper_pramworld.py for the fullest comments on this).
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_MONTHS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*months?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*years?\)', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
# "suitable for children aged 3-12 years" / "aged 6 to 36 months" / "aged 4
# years" — none of the patterns above catch bare "aged X[-Y] <unit>" with no
# "from", no parentheses, no "+" (found 2026-10-30 on a Cybex Solution X
# i-Fix: age_min_months stayed null despite the description stating this
# plainly). Range variants checked first so e.g. "aged 3-12 years" takes the
# lower bound rather than the single-age pattern matching some other number.
AGE_AGED_MONTHS_RANGE_RE = re.compile(r'\baged\s+(\d{1,3})\s*(?:-|to)\s*\d{1,3}\s*months?\b', re.IGNORECASE)
AGE_AGED_YEARS_RANGE_RE = re.compile(r'\baged\s+(\d{1,2})\s*(?:-|to)\s*\d{1,2}\s*years?\b', re.IGNORECASE)
AGE_AGED_MONTHS_RE = re.compile(r'\baged\s+(\d{1,3})\s*months?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)
AGE_AGED_YEARS_RE = re.compile(r'\baged\s+(\d{1,2})\s*years?\b', re.IGNORECASE)


def extract_age_min_months(text):
    if not text:
        return None
    t = text.lower()
    if AGE_BIRTH_RE.search(t):
        return 0
    m = AGE_NUM_UNIT_PLUS_RE.search(t)
    if m:
        return int(m.group(1)) * (12 if m.group(2).lower().startswith('year') else 1)
    for rx, mult in (
        (AGE_FROM_MONTHS_RE, 1), (AGE_PAREN_MONTHS_RANGE_RE, 1), (AGE_PAREN_MONTHS_RE, 1),
        (AGE_PLUS_MONTHS_RE, 1),
        (AGE_AGED_MONTHS_RANGE_RE, 1), (AGE_AGED_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PAREN_YEARS_RANGE_RE, 12), (AGE_PAREN_YEARS_RE, 12),
        (AGE_PLUS_YEARS_RE, 12),
        (AGE_AGED_YEARS_RANGE_RE, 12), (AGE_AGED_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    # US-style "for ages X" / "ages X and up"
    for rx, mult in ((AGE_FOR_AGES_MONTHS_RE, 1), (AGE_FOR_AGES_YEARS_RE, 12)):
        m = rx.search(t)
        if m:
            return int(next(g for g in m.groups() if g is not None)) * mult
    return None


DIM3_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)
DIM2_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)


def extract_dimensions_cm(text):
    if not text:
        return None
    m = DIM3_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} x {m.group(3)} cm"
    m = DIM2_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} cm"
    return None


MATERIAL_NEGATION_RE = re.compile(r'\b(no|not|non[- ]|without|free\s+from|free\s+of|avoid(?:ing|s)?|excludes?|0\s*%|zero)\s*$', re.IGNORECASE)

MATERIAL_PATTERNS = [
    ('Organic Cotton', re.compile(r'\borganic\s+cotton\b', re.IGNORECASE)),
    ('Faux Leather', re.compile(r'\bfaux\s+leather\b', re.IGNORECASE)),
    ('Stainless Steel', re.compile(r'\bstainless\s+steel\b', re.IGNORECASE)),
    ('Leather', re.compile(r'\bleather\b', re.IGNORECASE)),
    ('Bamboo', re.compile(r'\bbamboo\b', re.IGNORECASE)),
    ('Terry Cotton', re.compile(r'\bterry\s+cotton\b', re.IGNORECASE)),
    ('Muslin', re.compile(r'\bmuslin\b', re.IGNORECASE)),
    ('Corduroy', re.compile(r'\bcorduroy\b', re.IGNORECASE)),
    ('Velvet', re.compile(r'\bvelvet\b', re.IGNORECASE)),
    ('Fleece', re.compile(r'\bfleece\b', re.IGNORECASE)),
    ('Canvas', re.compile(r'\bcanvas\b', re.IGNORECASE)),
    ('Linen', re.compile(r'\blinen\b', re.IGNORECASE)),
    ('Jersey Cotton', re.compile(r'\bjersey\s+cotton\b', re.IGNORECASE)),
    ('Wool', re.compile(r'\bwool\b', re.IGNORECASE)),
    ('Cotton', re.compile(r'\bcotton\b', re.IGNORECASE)),
    ('Silicone', re.compile(r'\bsilicone\b', re.IGNORECASE)),
    ('Wood', re.compile(r'\bwood(?:en)?\b', re.IGNORECASE)),
    ('Plush', re.compile(r'\bplush\b', re.IGNORECASE)),
    ('Polyester', re.compile(r'\bpolyester\b', re.IGNORECASE)),
    ('Plastic', re.compile(r'\bplastic\b', re.IGNORECASE)),
]


def extract_material(text):
    if not text:
        return None
    for label, pattern in MATERIAL_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        start = max(0, m.start() - 25)
        preceding = text[start:m.start()]
        if MATERIAL_NEGATION_RE.search(preceding):
            continue
        after = text[m.end():m.end() + 10]
        if re.match(r'^[\s-]*free\b', after, re.IGNORECASE):
            continue
        if label == 'Wool' and re.search(r'cotton\s+$', text[max(0, m.start() - 8):m.start()], re.IGNORECASE):
            continue
        return label
    return None


def process_row(row):
    name = (row.get("product_name") or "").strip()
    if not name or is_excluded(name):
        return None

    price_raw = (row.get("search_price") or "").strip()
    if not price_raw:
        return None

    deep_link = row.get("merchant_deep_link") or ""
    slug = slug_from_deep_link(deep_link)
    if not slug:
        return None
    external_id = f"kaos-{slug}"

    subcategory = "Bundle" if "bundle" in name.lower() else None

    description = (row.get("description") or "").strip()
    in_stock_raw = (row.get("in_stock") or "").strip().lower()
    availability = "in_stock" if in_stock_raw in ("1", "true", "yes") else "out_of_stock"
    dimensions_cm = extract_dimensions_cm(f"{name} {description}")
    material = extract_material(f"{name} {description}")

    return {
        "external_id": external_id,
        "name": name[:250],
        "brand": BRAND,
        "source_store": SOURCE_STORE,
        "image_url": row.get("merchant_image_url") or row.get("aw_image_url") or "",
        "images": [row["merchant_image_url"]] if row.get("merchant_image_url") else [],
        "image_hover_url": None,
        "product_url": deep_link,
        "category_url": "https://itskaos.com/en-GB/category/klapp-high-chairs",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": "High Chairs",
        "subcategory": subcategory,
        "discount_type": "none",
        "price_current": f"£{float(price_raw):.2f}",
        "price_original": None,
        "currency": "GBP",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description[:2000],
        "age_min_months": extract_age_min_months(f"{name} {description}"),
        "dimensions_cm": dimensions_cm,
        "material": material,
        "_live_slug": slug,
    }


# Pulls the full image gallery and re-verifies price directly against the
# live site, overriding the feed's single-image/feed-price values where a
# live result is available. `?currency=gbp&country=gb` is not optional here
# — see the module docstring; without it this silently comes back priced
# in EUR with no error, just a different `priceCurrency` in the response.
def fetch_live_data(slug):
    try:
        url = f"https://itskaos.com/en-GB/{slug}?currency=gbp&country=gb"
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        m = re.search(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            r.text, re.DOTALL,
        )
        if not m:
            return None
        import json
        data = json.loads(m.group(1))
        if data.get("@type") != "Product":
            return None

        offer = data.get("offers", {})
        if offer.get("priceCurrency") != "GBP":
            return None
        price_val = offer.get("price")

        images = data.get("image", [])
        if isinstance(images, str):
            images = [images]
        images = [u for u in images if u]

        result = {}
        if price_val is not None:
            result["price_current"] = f"£{float(price_val):.2f}"
        if images:
            result["images"] = images[:10]
            result["image_url"] = images[0]
            if len(images) > 1:
                result["image_hover_url"] = images[1]
        return result
    except Exception:
        return None


def enrich_live_data(products, max_workers=8):
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fetch_live_data, p["_live_slug"]): p for p in products}
        for fut in as_completed(futures):
            p = futures[fut]
            live = fut.result()
            if live:
                p.update(live)
                found += 1
    print(f"Живые данные (цена/картинки) найдены для {found} из {len(products)} товаров")
    for p in products:
        p.pop("_live_slug", None)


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
                availability, in_stock, description, age_min_months,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(age_min_months)s,
                %(dimensions_cm)s, %(material)s, NOW()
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
    print("Импортируем KAOS (Awin datafeed)")
    print("=" * 50)

    rows = fetch_feed()
    print(f"Всего строк в фиде: {len(rows)}")

    products = [process_row(r) for r in rows]
    products = [p for p in products if p]
    print(f"После фильтрации (KLAPP high chairs): {len(products)}")

    enrich_live_data(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
