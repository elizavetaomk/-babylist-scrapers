"""Albee Baby (albeebaby.com) — large US multi-brand baby retailer.

Shopify store protected by Cloudflare — uses curl_cffi (Chrome TLS impersonation)
to bypass bot detection before hitting the public /collections/{slug}/products.json API.

Collections scraped: strollers, car-seats, high-chairs, baby-carriers.
~400-800 products expected.
"""

from datetime import datetime, timezone
import os
import re
import time

from curl_cffi import requests as cffi_requests
import psycopg2
import psycopg2.extras

STORE_URL    = "https://www.albeebaby.com"
DB_URL       = os.environ.get("DB_URL", "")
SOURCE_STORE = "Albee Baby"
MARKET       = "US"
CURRENCY     = "USD"

COLLECTIONS = ["strollers", "car-seats", "high-chairs", "baby-carriers"]

PRODUCT_TYPE_MAP = {
    "Single Strollers":           ("Pushchairs", "Single Pushchairs"),
    "Double Strollers":           ("Pushchairs", "Double Pushchairs"),
    "Travel Systems":             ("Pushchairs", "Bundle"),
    "Jogging Strollers":          ("Pushchairs", "Jogging Strollers"),
    "Travel Strollers":           ("Pushchairs", "Travel/Compact"),
    "Umbrella Strollers":         ("Pushchairs", "Travel/Compact"),
    "Infant Car Seats":           ("Car Seats",  "Infant Car Seats"),
    "Convertible Car Seats":      ("Car Seats",  "Convertible"),
    "Booster Car Seats":          ("Car Seats",  "Booster Seats"),
    "Booster Seats":              ("Car Seats",  "Booster Seats"),
    "All-in-One Car Seats":       ("Car Seats",  "Convertible"),
    "High Chairs":                ("High Chairs", None),
    "Hook-On Chairs":             ("High Chairs", None),
    "Baby Carriers":              ("Baby Carriers", None),
    "Soft-Structured Carriers":   ("Baby Carriers", None),
    "Wraps":                      ("Baby Carriers", None),
    "Slings":                     ("Baby Carriers", None),
}

SKIP_TYPES = {"Car Seat Accessories", "Stroller Accessories", "Accessories",
              "Replacement Parts", "Spare Parts", "Gift Cards", "Gift Card",
              "Footmuffs", "Liners", "Canopies"}
SKIP_NAME_RE = re.compile(
    r'\baccessor|\breplacement\b|\bspare\b|\bbase only\b|\badd-?on\b|\bextender\b|'
    r'\bcanopy\b|\bcup holder\b|\bfootmuff\b|\bseat liner\b|\brain cover\b|\bgift card\b|'
    r'\binsert\b|\bteething\b|\bbelt\b|\bprotector\b|\blegs?\b',
    re.IGNORECASE,
)

FROM_BIRTH_RE      = re.compile(r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*recline', re.IGNORECASE)
ONE_HAND_FOLD_RE   = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
TRAVEL_SYSTEM_RE   = re.compile(r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system', re.IGNORECASE)
CABIN_RE           = re.compile(r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b|\bFAA[\s-]?approved\b', re.IGNORECASE)
LATCH_RE           = re.compile(r'\bLATCH\b|lower anchors|isofix', re.IGNORECASE)

AGE_BIRTH_RE         = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
AGE_FROM_MONTHS_RE   = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE   = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE    = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE    = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)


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
        (AGE_FROM_MONTHS_RE, 1), (AGE_PLUS_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PLUS_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    return None


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def strip_html(html):
    if not html:
        return ""
    text = re.sub(r'<[^>]+>', ' ', html)
    for ent, rep in (('&amp;', '&'), ('&nbsp;', ' '), ('&lt;', '<'), ('&gt;', '>')):
        text = text.replace(ent, rep)
    return re.sub(r'\s+', ' ', text).strip()


SESSION = cffi_requests.Session(impersonate="chrome")


def fetch_json(url, retries=4):
    for attempt in range(retries):
        resp = SESSION.get(url, timeout=20)
        if resp.status_code == 429:
            wait = 2 ** attempt * 3
            print(f"    429 — sleeping {wait}s")
            time.sleep(wait)
            continue
        if resp.status_code == 403:
            print(f"    403 on {url} — Cloudflare block, skipping")
            return None
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError(f"Failed after {retries} retries: {url}")


def fetch_collection(slug):
    products, page = [], 1
    while True:
        url = f"{STORE_URL}/collections/{slug}/products.json?limit=250&page={page}"
        data = fetch_json(url)
        if data is None:
            print(f"    Collection /{slug} blocked or unavailable, skipping")
            break
        batch = data.get("products", [])
        if not batch:
            break
        products.extend(batch)
        if len(batch) < 250:
            break
        page += 1
        time.sleep(1.5)
    return products


def pick_variant(variants):
    available = [v for v in variants if v.get("available")]
    pool = available if available else variants
    return min(pool, key=lambda v: float(v.get("price") or 0))


def build_row(product):
    ptype = product.get("product_type", "")
    if ptype in SKIP_TYPES:
        return None
    mapping = PRODUCT_TYPE_MAP.get(ptype)
    if not mapping:
        return None

    title = product.get("title", "")
    if SKIP_NAME_RE.search(title):
        return None

    category, subcategory = mapping

    variant  = pick_variant(product.get("variants", [{}]))
    price    = float(variant.get("price") or 0)
    compare  = float(variant.get("compare_at_price") or 0) if variant.get("compare_at_price") else None
    in_stock = bool(variant.get("available"))

    images   = [resize_shopify_image(img["src"]) for img in product.get("images", []) if img.get("src")]
    body     = strip_html(product.get("body_html") or "")
    tags     = " ".join(product.get("tags") or [])
    full_text = f"{title} {body} {tags}"

    is_from_birth     = bool(FROM_BIRTH_RE.search(full_text))    if category == "Pushchairs" else None
    is_one_hand_fold  = bool(ONE_HAND_FOLD_RE.search(full_text)) if category == "Pushchairs" else None
    is_travel_system  = bool(TRAVEL_SYSTEM_RE.search(full_text)) if category == "Pushchairs" else None
    is_cabin_approved = bool(CABIN_RE.search(full_text))         if category in ("Pushchairs", "Car Seats") else None
    is_isofix         = bool(LATCH_RE.search(full_text))         if category == "Car Seats" else None
    age_min_months    = extract_age_min_months(full_text)

    if compare and compare > price:
        discount_type = "sale"
    else:
        compare       = None
        discount_type = None

    return {
        "external_id":      str(product["id"]),
        "name":             title,
        "brand":            product.get("vendor", "") or SOURCE_STORE,
        "source_store":     SOURCE_STORE,
        "market":           MARKET,
        "currency":         CURRENCY,
        "category":         category,
        "subcategory":      subcategory,
        "product_type":     ptype,
        "product_url":      f"{STORE_URL}/products/{product['handle']}",
        "image_url":        images[0] if images else "",
        "image_hover_url":  images[1] if len(images) > 1 else None,
        "images":           images[:10],
        "price_current":    f"${price:.2f}",
        "price_original":   f"${compare:.2f}" if compare else None,
        "discount_type":    discount_type,
        "in_stock":         in_stock,
        "availability":     "in_stock" if in_stock else "out_of_stock",
        "description":      body[:2000] if body else None,
        "is_from_birth":    is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "is_isofix":        is_isofix,
        "age_min_months":   age_min_months,
        "last_seen_at":     datetime.now(timezone.utc),
    }


def main():
    print(f"[{datetime.now()}] Albee Baby scraper starting")

    seen_ids, all_rows = set(), []
    for coll in COLLECTIONS:
        print(f"  Fetching /{coll}...")
        products = fetch_collection(coll)
        print(f"    {len(products)} products")
        for p in products:
            if p["id"] in seen_ids:
                continue
            seen_ids.add(p["id"])
            row = build_row(p)
            if row:
                all_rows.append(row)

    print(f"  {len(all_rows)} rows to upsert (after filtering)")

    if not all_rows:
        print("  No products fetched — Cloudflare may have blocked all collections. Exiting without DB changes.")
        return

    if not DB_URL:
        print("  No DB_URL — dry run, first 3 rows:")
        for r in all_rows[:3]:
            print(" ", r["name"], r["category"], r["subcategory"], r["price_current"])
        return

    valid_ids = [r["external_id"] for r in all_rows]
    conn = psycopg2.connect(DB_URL)
    cur  = conn.cursor()

    upsert_sql = """
        INSERT INTO products (
            external_id, name, brand, source_store, market, currency,
            category, subcategory, product_type, product_url,
            image_url, image_hover_url, images,
            price_current, price_original, discount_type,
            in_stock, availability, description,
            is_from_birth, is_one_hand_fold, is_travel_system,
            is_cabin_approved, is_isofix, age_min_months,
            last_seen_at
        ) VALUES (
            %(external_id)s, %(name)s, %(brand)s, %(source_store)s, %(market)s, %(currency)s,
            %(category)s, %(subcategory)s, %(product_type)s, %(product_url)s,
            %(image_url)s, %(image_hover_url)s, %(images)s,
            %(price_current)s, %(price_original)s, %(discount_type)s,
            %(in_stock)s, %(availability)s, %(description)s,
            %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s,
            %(is_cabin_approved)s, %(is_isofix)s, %(age_min_months)s,
            %(last_seen_at)s
        )
        ON CONFLICT (external_id) DO UPDATE SET
            name             = EXCLUDED.name,
            brand            = EXCLUDED.brand,
            category         = EXCLUDED.category,
            subcategory      = EXCLUDED.subcategory,
            product_type     = EXCLUDED.product_type,
            product_url      = EXCLUDED.product_url,
            image_url        = EXCLUDED.image_url,
            image_hover_url  = EXCLUDED.image_hover_url,
            images           = EXCLUDED.images,
            price_current    = EXCLUDED.price_current,
            price_original   = EXCLUDED.price_original,
            discount_type    = EXCLUDED.discount_type,
            in_stock         = EXCLUDED.in_stock,
            availability     = EXCLUDED.availability,
            description      = EXCLUDED.description,
            is_from_birth    = EXCLUDED.is_from_birth,
            is_one_hand_fold = EXCLUDED.is_one_hand_fold,
            is_travel_system = EXCLUDED.is_travel_system,
            is_cabin_approved = EXCLUDED.is_cabin_approved,
            is_isofix        = EXCLUDED.is_isofix,
            age_min_months   = EXCLUDED.age_min_months,
            last_seen_at     = EXCLUDED.last_seen_at
    """
    psycopg2.extras.execute_batch(cur, upsert_sql, all_rows, page_size=100)

    cur.execute("""
        DELETE FROM products
        WHERE source_store = %s
          AND external_id != ALL(%s)
    """, (SOURCE_STORE, valid_ids))
    deleted = cur.rowcount

    conn.commit()
    cur.close()
    conn.close()

    print(f"  Upserted {len(all_rows)}, deleted {deleted} stale rows")
    print(f"[{datetime.now()}] Done")


if __name__ == "__main__":
    main()

