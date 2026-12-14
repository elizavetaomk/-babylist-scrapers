"""dadada Baby (US) — scraped directly from dadadababy.com's public Shopify
storefront API (/products.json), same approach as scraper_babytrend.py.
No Awin feed access yet (advertiser id 116081 exists but unapplied — see
project_babylist_us_expansion memory).

Writes to the shared `products` table with market='US' (same safety
pattern: DELETE/upsert scoped to `source_store = 'dadada Baby' AND
market = 'US'`).

This is the first US *Kids Furniture* source (cribs, dressers, beds,
mattresses, crib bedding) — every other US store scraped so far has been
Pushchairs/Car Seats/High Chairs. It's a multi-vendor storefront (dadada's
own house brand plus Little Unicorn, Loomwell Home Goods, Newton Baby,
Moonlight etc.), so `brand` comes from each product's own Shopify vendor
field, not a hardcoded default — same approach as scraper_babytrend.py's
"Smart Steps" sub-brand handling.

No age_min_months extraction here: Kids Furniture is explicitly in
product-details.html/compare.html's AGE_IRRELEVANT_CATEGORIES list (age
isn't shown for this category at all), so there's nothing to populate it
for. No live-page spec fetch needed either (unlike scraper_babytrend.py's
car seats) — this store's own body_html already contains a full "Features
and Specifications" bullet list per product; it just needs its embedded
<style>/<script> accordion markup stripped first.
"""

from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://dadadababy.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "dadada Baby"
BRAND_DEFAULT = "dadada Baby"
MARKET = "US"

# Every casing variant of the house brand seen in the vendor field
# normalizes to one consistent brand name, same as the retailer name —
# otherwise the catalogue's brand filter would show "dadada Baby",
# "dadada baby" and "dadadababy" as three separate brands for the exact
# same products.
VENDOR_ALIASES = {
    "dadada baby": BRAND_DEFAULT,
    "dadadababy": BRAND_DEFAULT,
    "dadada Baby": BRAND_DEFAULT,
}

# product_type is a single flat string. "toddler bed" also catches one
# mis-typed non-bed listing ("Muse Bookshelf") — excluded by title in
# process_product() rather than added as a second map key.
PRODUCT_TYPE_MAP = {
    "cribs":                  ("Kids Furniture", "Cribs & Cots"),
    "toddler bed":             ("Kids Furniture", "Beds"),
    "Kids Bed":                ("Kids Furniture", "Beds"),
    "dresser":                 ("Kids Furniture", "Changing Tables & Dressers"),
    "Baby Mattress":           ("Kids Furniture", "Mattresses"),
    "Crib Mattress":           ("Kids Furniture", "Mattresses"),
    "Kids Mattress":           ("Kids Furniture", "Mattresses"),
    "Crib Sheet":              ("Kids Furniture", "Crib Bedding"),
    "Pillowcase Multi Pack":   ("Kids Furniture", "Crib Bedding"),
    "Bedding Set":             ("Kids Furniture", "Crib Bedding"),
    "Toddler Comforter":       ("Kids Furniture", "Crib Bedding"),
}


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def clean_html(html):
    """Same bullet/paragraph-preserving tag strip as scraper_silvercross.py/
    scraper_babytrend.py, with one addition: this store's body_html embeds
    a full <style>...</style> block (accordion CSS) and a <script> block
    on every single product — stripped first so raw CSS/JS text never
    ends up in the stored description."""
    if not html:
        return ""
    text = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.IGNORECASE | re.DOTALL)

    def li_repl(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n• {inner}" if inner else ""
    text = re.sub(r"<li[^>]*>(.*?)</li>", li_repl, text, flags=re.IGNORECASE | re.DOTALL)

    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]

    cleaned = []
    for i, ln in enumerate(lines):
        if ln == "" and cleaned and cleaned[-1].startswith("• "):
            next_nonblank = next((l for l in lines[i + 1:] if l != ""), None)
            if next_nonblank is not None and next_nonblank.startswith("• "):
                continue
        cleaned.append(ln)

    text = "\n".join(cleaned)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:2000]


def get_all_products():
    products = []
    page = 1
    while True:
        for attempt in range(5):
            r = requests.get(
                f"{PRODUCTS_API}?limit=250&page={page}",
                headers=HEADERS,
                timeout=30,
            )
            if r.status_code == 429:
                wait = 30 * (attempt + 1)
                print(f"  Rate limit (429), ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception("Rate limit не снялся после 5 попыток")
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        page += 1
        time.sleep(1)
    return products


# Crib Bedding "type" nested filter (catalog.html's SUBCATEGORY_TYPES)
# matches against this column, but this store's raw Shopify product_type
# field holds a totally different, catalogue-irrelevant taxonomy —
# nothing here ever set this column, leaving the filter dead for every
# Little Unicorn bedding item. Names are consistent enough to classify
# directly (verified against the full live Crib Bedding catalogue,
# 2026-10-26: all 45 products matched). Scoped to Crib Bedding only —
# this taxonomy (Fitted Sheet/Bedding Set/Bedspread/Pillowcase/Mattress/
# Mattress Cover) doesn't mean anything for dressers, beds or cribs.
def detect_crib_bedding_type(title, subcategory):
    if subcategory != "Crib Bedding":
        return None
    title_l = title.lower()
    if "fitted sheet" in title_l:
        return "Fitted Sheet"
    if "pillowcase" in title_l:
        return "Pillowcase"
    if "bedding" in title_l and ("set" in title_l or "piece" in title_l):
        return "Bedding Set"
    if "comforter" in title_l:
        return "Bedspread"
    if "crib sheet" in title_l:
        return "Fitted Sheet"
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


def process_product(p):
    product_type = p.get("product_type", "")
    title = p.get("title", "")
    title_l = title.lower()

    if product_type == "toddler bed" and "bookshelf" in title_l:
        return None
    # A changing tray (a small accessory that clips onto a dresser, ~$119)
    # is tagged product_type="dresser" for at least one SKU ("Changing
    # Tray for Soho, Bliss & Merry Dressers") instead of the "changing
    # tray" type used elsewhere on the site — found 2026-10-23 auditing
    # the live catalogue, it was sitting in Changing Tables & Dressers
    # next to $400-700 actual dressers. Title-based exclusion catches it
    # regardless of which product_type the site happens to tag it with.
    if "changing tray" in title_l:
        return None
    if product_type not in PRODUCT_TYPE_MAP:
        return None
    category, subcategory = PRODUCT_TYPE_MAP[product_type]

    handle = p.get("handle", "")

    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = len(available_variants) > 0
    availability = "in_stock" if in_stock else "out_of_stock"

    source_variants = available_variants if available_variants else variants
    prices = [float(v["price"]) for v in source_variants if v.get("price")]
    price_current = f"${min(prices):.2f}" if prices else None
    if not price_current:
        return None

    compare_prices = [
        float(v["compare_at_price"])
        for v in source_variants
        if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)
    ]
    price_original = f"${max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    vendor = (p.get("vendor") or "").strip()
    brand = VENDOR_ALIASES.get(vendor, vendor) or BRAND_DEFAULT

    product_type_value = detect_crib_bedding_type(title, subcategory)

    return {
        "external_id":    f"dadadababy-{handle}",
        "name":           title[:250],
        "brand":          brand,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images,
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
        "category_url":   f"{STORE_URL}/collections/all",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "USD",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "market":         MARKET,
        "product_type":   product_type_value,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["availability"] == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND market = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, MARKET, valid_ids),
        )
    else:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND market = %s",
            (SOURCE_STORE, MARKET),
        )
    print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, market, product_type, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s, %(product_type)s, %(dimensions_cm)s, %(material)s, NOW()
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
                market          = EXCLUDED.market,
                product_type    = COALESCE(EXCLUDED.product_type, products.product_type),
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
    print("Скрапим dadada Baby US (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации (cribs/beds/dressers/mattresses/crib bedding): {len(products)}")
    print(f"Исключено (wallpaper/баскеты/gift cards/вне охвата): {excluded}")

    by_cat = {}
    for p in products:
        key = (p["category"], p["subcategory"])
        by_cat.setdefault(key, 0)
        by_cat[key] += 1
    for cat, cnt in sorted(by_cat.items(), key=lambda x: -x[1]):
        print(f"  {cat}: {cnt}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
