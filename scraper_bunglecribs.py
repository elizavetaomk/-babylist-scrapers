"""Bungle Nursery Cribs — scraped directly from bunglecribs.com's public
Shopify storefront API (/products.json). Found via the Awin US advertiser
directory (2026-11-13, "Bungle Nursery Cribs" / advertiserId 122708) — no
feed access granted for US-market Awin programmes yet, so this is a
direct scrape.

Writes to the shared `products` table with market='US'.

Not a single-brand DTC site like the other new US scrapers this session —
this is a multi-vendor marketplace (Avenlur, Soho Baby, Delta Children,
Naturepedic, AFG, Swaddelini, Bebcare and more, confirmed via each row's
own `vendor` field, which is used as-is rather than a hardcoded brand).
539 raw SKUs across a genuinely wide spread of categories, not just
furniture — mapped by `product_type` to whichever BabySorted category/
subcategory fits (confirmed against the live catalogue's own existing
subcategory names per category, 2026-11-13, rather than inventing new
ones). Only a handful of truly hardware-only types are excluded
(Conversion Kits — crib-to-toddler-bed conversion rail kits, not a
standalone product on their own).

Two product_types need title-level splitting, not a flat 1:1 category
map:
- "Anti UV": beach tents/sun shelters (Outdoor & Active) are mixed in
  with an inflatable travel bathtub/paddling pool (Bathtime & Changing)
  under the same type.
- "Baby Monitor": every row is the Bebcare brand, whose own naming splits
  cleanly ("Motion"/video/camera vs "Hear"/audio) — used to set
  Video Monitors vs Audio Monitors instead of leaving it unset.

"Indoor"/"Outdoor" (92 + 24 rows) are overwhelmingly Avenlur wooden
playsets, jungle gyms, swing sets and balance toys — real, often
high-ticket products ($40-$1300) that happen to have no existing
BabySorted subcategory to slot into, so they're filed under Play &
Development / Outdoor & Active with no subcategory rather than forcing a
bad-fit label onto them.
"""

from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import (
    extract_age_min_months, extract_dimensions_cm, extract_material,
    extract_car_seat_specs, extract_pushchair_flags, extract_weight_kg,
)

STORE_URL = "https://bunglecribs.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Bungle"
BRAND_DEFAULT = "Bungle"
MARKET = "US"

# Flat 1:1 product_type -> (category, subcategory) map. "Anti UV",
# "Baby Monitor", "Baby Strollers" and the Indoor/Outdoor Avenlur lines
# are handled separately in detect_category() since they need a look at
# the title too.
PRODUCT_TYPE_MAP = {
    "Cribs":                ("Kids Furniture", "Cribs & Cots"),
    "Dresser":               ("Kids Furniture", "Changing Tables & Dressers"),
    "Nightstand":            ("Kids Furniture", "Tables & Chairs"),
    "Chifferobe":            ("Kids Furniture", "Wardrobes"),
    "Gliders & Recliners":   ("Kids Furniture", "Nursing Chairs"),
    "Mattress":              ("Kids Furniture", "Mattresses"),
    "Mattresses":            ("Kids Furniture", "Mattresses"),
    "Crib Sheets":           ("Kids Furniture", "Crib Bedding"),
    "Quilts":                ("Kids Furniture", "Crib Bedding"),
    "Soho Baby Bedding":     ("Kids Furniture", "Crib Bedding"),
    "AFG Baby Bedding":      ("Kids Furniture", "Crib Bedding"),
    "Swaddelini":            ("Kids Furniture", "Sleep Sacks"),
    "Arms Out":              ("Kids Furniture", "Sleep Sacks"),
    "Swaddles":              ("Nursing & Feeding", "Muslin Squares"),
    "Car Seats":             ("Car Seats", None),
    "Changing Topper":       ("Bathtime & Changing", "Changing Mats"),
    "Feeding":               ("Nursing & Feeding", None),
    "Bib":                   ("Nursing & Feeding", "Bibs"),
    "Gift Baskets":          ("Baby Gifts", "Sets"),
    "Playthings":            ("Play & Development", "Toys"),
}

DOUBLE_RE = re.compile(r'\b(double|tandem|twin)\b', re.IGNORECASE)


# Parenting/advice books for the adult reader, not a baby's own board
# book — found 2026-11-16 (user-reported on "101 Baby Hacks", filed
# under "Kids Furniture/Sleep & Bedding" purely because its Shopify
# product_type tag is "Swaddelini", the brand's own collection, shared
# with real swaddle sleep sacks). No product_type tag reliably marks
# these — checked all 6 "Swaddelini"-tagged rows, title alone doesn't
# distinguish them ("Tulip Time!" is a real swaddle with no "swaddle" in
# its name either) — but every one of the 3 actual books says "book" in
# its own description, and zero of the real swaddle/support products do,
# so this check runs first regardless of product_type.
BOOK_RE = re.compile(r'\bbook\b', re.IGNORECASE)

# Same "for the parent, not the baby, single novelty SKU" case as the
# books above — found 2026-11-16 (user-reported on "Postpartum Support
# Bell", a $10 novelty bell, not furniture/bedding at all). "Swaddelini
# Support Bell" is the same product under a second handle (no
# "postpartum" in its own title, only in its description — same as the
# books check above, title alone isn't reliable here either). Bells and
# compression wear are different product types (user-reported), so they
# get their own subcategories rather than one shared bucket, even though
# both sit under the same "Postpartum & Self-Care" category.
BELL_RE = re.compile(r'\b(postpartum|support bell)\b', re.IGNORECASE)
COMPRESSION_RE = re.compile(r'\bcompression sock\b', re.IGNORECASE)


def detect_category(product_type, title, search_text=""):
    t = title.lower()

    if BOOK_RE.search(search_text):
        return "Books", "Parenting Guides"

    if BELL_RE.search(search_text):
        return "Postpartum & Self-Care", "Bells"

    if COMPRESSION_RE.search(search_text):
        return "Postpartum & Self-Care", "Compression Wear"

    if product_type in ("Baby Strollers", "Baby & Toddler > Baby Transport > Baby Strollers"):
        subcat = "Double Pushchairs" if DOUBLE_RE.search(t) else "Single Pushchairs"
        return "Pushchairs", subcat

    if product_type == "Anti UV":
        if "bath" in t or "pool" in t:
            return "Bathtime & Changing", "Baby Baths"
        return "Outdoor & Active", "Outdoor Play"

    if product_type == "Baby Monitor":
        if "video" in t or "camera" in t:
            return "Baby Monitors", "Video Monitors"
        if "audio" in t or "hear" in t:
            return "Baby Monitors", "Audio Monitors"
        return "Baby Monitors", None

    if product_type == "Indoor":
        return "Play & Development", None

    if product_type == "Outdoor":
        if "ride-on" in t or "ride on" in t or "excavator" in t or "tractor" in t:
            return "Outdoor & Active", "Ride-on Toys"
        return "Outdoor & Active", "Outdoor Play"

    return PRODUCT_TYPE_MAP.get(product_type, (None, None))


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def clean_html(html):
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
            r = requests.get(f"{PRODUCTS_API}?limit=250&page={page}", headers=HEADERS, timeout=30)
            if r.status_code == 429:
                wait = 30 * (attempt + 1)
                print(f"  Rate limit (429), ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            if page == 1:
                raise Exception("Rate limit не снялся после 5 попыток (страница 1)")
            print(f"  Rate limit не снялся на странице {page} — считаем, что дальше данных нет")
            break
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        page += 1
        time.sleep(1)
    return products


def process_product(p):
    title = p.get("title", "")
    description = clean_html(p.get("body_html", ""))
    category, subcategory = detect_category(p.get("product_type", ""), title, f"{title} {description}")
    if category is None:
        return None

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

    compare_prices = [float(v["compare_at_price"]) for v in source_variants if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)]
    price_original = f"${max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original else "none"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images[:10] if img.get("src")]

    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm  = extract_dimensions_cm(search_text)
    material       = extract_material(search_text)

    vendor = (p.get("vendor") or "").strip()
    brand = vendor or BRAND_DEFAULT

    result = {
        "external_id":    f"bungle-{handle}",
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
        "market":          MARKET,
        "age_min_months":  age_min_months,
        "dimensions_cm":   dimensions_cm,
        "material":        material,
    }

    if category == "Pushchairs":
        fb, oh, ts, ca = extract_pushchair_flags(search_text, subcategory)
        result["is_from_birth"]    = fb
        result["is_one_hand_fold"] = oh
        result["is_travel_system"] = ts
        result["is_cabin_approved"]= ca
        result["weight_kg"]        = extract_weight_kg(search_text)

    if category == "Car Seats":
        seat_group, is_isofix, is_isize = extract_car_seat_specs(search_text)
        result["seat_group"] = seat_group
        result["is_isofix"]  = is_isofix
        result["is_isize"]   = is_isize

    return result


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
        cur.execute("DELETE FROM products WHERE source_store = %s AND market = %s", (SOURCE_STORE, MARKET))
    print(f"Удалено устаревших: {cur.rowcount} записей")

    DEFAULTS = dict(
        is_from_birth=None, is_one_hand_fold=None, is_travel_system=None,
        is_cabin_approved=None, weight_kg=None,
        is_isofix=None, is_isize=None, seat_group=None,
    )
    for p in in_stock_list:
        for k, v in DEFAULTS.items():
            p.setdefault(k, v)

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, market,
                age_min_months, dimensions_cm, material,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved,
                weight_kg, is_isofix, is_isize, seat_group, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s,
                %(weight_kg)s, %(is_isofix)s, %(is_isize)s, %(seat_group)s, NOW()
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
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                dimensions_cm   = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material        = COALESCE(EXCLUDED.material, products.material),
                is_from_birth   = EXCLUDED.is_from_birth,
                is_one_hand_fold= EXCLUDED.is_one_hand_fold,
                is_travel_system= EXCLUDED.is_travel_system,
                is_cabin_approved=EXCLUDED.is_cabin_approved,
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Bungle (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации: {len(products)}")
    print(f"Исключено (вне охвата/conversion kits/прочее): {excluded}")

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
