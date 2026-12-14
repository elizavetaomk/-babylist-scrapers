"""Elodie Details (elodiedetails.com) — Swedish baby accessories & strollers brand.

Migrated from Litium CMS to Shopify in 2026-11.
Uses standard Shopify /collections/{slug}/products.json API with ?country=GB for GBP pricing.

Collections scraped: strollers, high-chairs, baby-nests, changing-bags, play-mats,
footmuffs, baby-accessories, elodie-mondo-strollers, elodie-mondo-carry-cots,
elodie-grace-high-chair, elodie-grace-newborn-seat.
~300-350 products expected.
"""

from datetime import datetime, timezone
import os
import re
import time

import psycopg2
import psycopg2.extras
import requests

STORE_URL    = "https://www.elodiedetails.com"
HEADERS      = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
DB_URL       = os.environ.get("DB_URL", "")
SOURCE_STORE = "Elodie Details"
MARKET       = "UK"
CURRENCY     = "GBP"

# (collection_slug, category, subcategory)
COLLECTIONS = [
    ("strollers",                   "Pushchairs",     None),
    ("elodie-mondo-strollers",      "Pushchairs",     "Single Pushchairs"),
    ("elodie-mondo-carry-cots",     "Pushchairs",     "Carrycots"),
    ("high-chairs",                 "High Chairs",    None),
    ("elodie-grace-high-chair",     "High Chairs",    None),
    ("elodie-grace-newborn-seat",   "High Chairs",    "Newborn Inserts"),
    ("baby-nests",                  "Sleep & Bedding", "Moses Baskets & Pods"),
    ("changing-bags",               "Changing Bags",  None),
    ("backpacks",                   "Changing Bags",  None),
    ("play-mats",                   "Toys & Play",    "Play Mats"),
    ("footmuffs",                   "Pushchairs",     "Accessories"),
    ("baby-accessories",            "Nursery",        None),
]

SKIP_NAME_RE = re.compile(
    r'\bspare\s+part|\breplacement\b|\bseat\s+liner\b|\bcanopy\b|'
    r'\bgift\s+card\b|\bmosquito\s+net\b|\brain\s+cover\b',
    re.IGNORECASE,
)

FROM_BIRTH_RE     = re.compile(r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*recline', re.IGNORECASE)
ONE_HAND_FOLD_RE  = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
TRAVEL_SYSTEM_RE  = re.compile(r'car seat adapt|click[\s-]?in|travel system', re.IGNORECASE)
CABIN_RE          = re.compile(r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b', re.IGNORECASE)

AGE_BIRTH_RE         = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
AGE_FROM_MONTHS_RE   = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE   = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE    = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE    = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE   = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE  = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)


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
        (AGE_FOR_AGES_MONTHS_RE, 1), (AGE_FOR_AGES_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            g = m.group(1) or m.group(2)
            return int(g) * mult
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


SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def fetch_json(url, retries=4):
    for attempt in range(retries):
        resp = SESSION.get(url, timeout=25)
        if resp.status_code == 429:
            wait = 2 ** attempt * 3
            print(f"    429 — sleeping {wait}s")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError(f"Failed after {retries} retries: {url}")


def fetch_collection(slug):
    products, page = [], 1
    while True:
        url = f"{STORE_URL}/collections/{slug}/products.json?limit=250&page={page}&country=GB"
        data = fetch_json(url)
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


def build_row(product, default_category, default_subcategory):
    title = product.get("title", "").strip()
    if not title:
        return None
    if SKIP_NAME_RE.search(title):
        return None

    # Determine category from product_type first, fallback to collection default
    ptype = product.get("product_type", "").strip()
    category_map = {
        "Strollers":       ("Pushchairs",     "Single Pushchairs"),
        "High Chairs":     ("High Chairs",    None),
        "Changing Bags":   ("Changing Bags",  None),
        "Baby Bags":       ("Changing Bags",  None),
        "Backpacks":       ("Changing Bags",  None),
        "Play Mats":       ("Toys & Play",    "Play Mats"),
        "Baby Nests":      ("Sleep & Bedding", "Moses Baskets & Pods"),
    }
    if ptype in category_map:
        category, subcategory = category_map[ptype]
    else:
        category, subcategory = default_category, default_subcategory

    variant  = pick_variant(product.get("variants", [{}]))
    price    = float(variant.get("price") or 0)
    if price <= 0:
        return None
    compare  = float(variant.get("compare_at_price")) if variant.get("compare_at_price") else None
    in_stock = bool(variant.get("available"))
    availability = "in_stock" if in_stock else "out_of_stock"

    images   = [resize_shopify_image(img["src"]) for img in product.get("images", []) if img.get("src")]
    body     = strip_html(product.get("body_html") or "")
    tags     = " ".join(product.get("tags") or [])
    full_text = f"{title} {body} {tags}"

    is_from_birth     = bool(FROM_BIRTH_RE.search(full_text))   if category == "Pushchairs" else None
    is_one_hand_fold  = bool(ONE_HAND_FOLD_RE.search(full_text)) if category == "Pushchairs" else None
    is_travel_system  = bool(TRAVEL_SYSTEM_RE.search(full_text)) if category == "Pushchairs" else None
    is_cabin_approved = bool(CABIN_RE.search(full_text))         if category == "Pushchairs" else None
    age_min_months    = extract_age_min_months(full_text)

    brand  = product.get("vendor") or "Elodie"
    handle = product.get("handle", "")

    # Discount
    discount_type = None
    if compare and compare > price:
        pct = round((compare - price) / compare * 100)
        discount_type = f"Save {pct}%"

    return {
        "external_id":      f"elodie-{handle}",
        "name":             title,
        "brand":            brand,
        "source_store":     SOURCE_STORE,
        "image_url":        images[0] if images else None,
        "product_url":      f"{STORE_URL}/products/{handle}",
        "category":         category,
        "subcategory":      subcategory,
        "badge":            None,
        "discount_type":    discount_type,
        "price_current":    f"£{price:.2f}",
        "price_original":   f"£{compare:.2f}" if compare and compare > price else None,
        "currency":         CURRENCY,
        "availability":     availability,
        "in_stock":         in_stock,
        "description":      body[:1000] if body else None,
        "market":           MARKET,
        "is_from_birth":    is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "is_isofix":        None,
        "age_min_months":   age_min_months,
    }


def save_to_db(products):
    if not DB_URL:
        print("DB_URL not set — skipping DB write")
        return

    in_stock_list = [p for p in products if p["in_stock"]]
    valid_ids     = [p["external_id"] for p in in_stock_list]
    print(f"Товаров для сохранения: {len(in_stock_list)}")

    if len(in_stock_list) == 0:
        conn = psycopg2.connect(DB_URL)
        cur  = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s", (SOURCE_STORE,))
        existing = cur.fetchone()[0]
        cur.close(); conn.close()
        if existing > 0:
            print(f"ВНИМАНИЕ: 0 товаров помечены как in_stock, но в БД сейчас {existing} товаров {SOURCE_STORE}. "
                  "Похоже на сбой скрапинга — пропускаем удаление и обновление, чтобы не стереть каталог.")
            return

    conn = psycopg2.connect(DB_URL)
    cur  = conn.cursor()
    now  = datetime.now(timezone.utc)

    for p in in_stock_list:
        cur.execute("""
            INSERT INTO products (
                external_id, name, brand, source_store, image_url, product_url,
                category, subcategory, badge, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, market,
                is_from_birth, is_one_hand_fold, is_travel_system,
                is_cabin_approved, is_isofix, age_min_months,
                last_seen_at, created_at, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s, %(image_url)s, %(product_url)s,
                %(category)s, %(subcategory)s, %(badge)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s,
                %(is_cabin_approved)s, %(is_isofix)s, %(age_min_months)s,
                %(last_seen_at)s, %(created_at)s, %(updated_at)s
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name=EXCLUDED.name, brand=EXCLUDED.brand, image_url=EXCLUDED.image_url,
                product_url=EXCLUDED.product_url, category=EXCLUDED.category,
                subcategory=EXCLUDED.subcategory, badge=EXCLUDED.badge,
                discount_type=EXCLUDED.discount_type, price_current=EXCLUDED.price_current,
                price_original=EXCLUDED.price_original, currency=EXCLUDED.currency,
                availability=EXCLUDED.availability, in_stock=EXCLUDED.in_stock,
                description=EXCLUDED.description, age_min_months=EXCLUDED.age_min_months,
                last_seen_at=%(last_seen_at)s, updated_at=%(updated_at)s
        """, {**p, "last_seen_at": now, "created_at": now, "updated_at": now})

    # Delete products no longer in valid list
    cur.execute(
        "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
        (SOURCE_STORE, valid_ids)
    )

    conn.commit()
    cur.close()
    conn.close()
    print(f"Сохранено: {len(in_stock_list)}")


def main():
    print("=" * 50)
    print(f"Парсим {SOURCE_STORE}")
    print("=" * 50)

    seen_handles = set()
    all_products = []

    for slug, default_cat, default_subcat in COLLECTIONS:
        print(f"\nКоллекция: {slug}")
        try:
            raw = fetch_collection(slug)
        except Exception as e:
            print(f"  Ошибка загрузки коллекции {slug}: {e}")
            continue

        for p in raw:
            handle = p.get("handle", "")
            if handle in seen_handles:
                continue
            seen_handles.add(handle)

            row = build_row(p, default_cat, default_subcat)
            if row:
                all_products.append(row)
                status = "✓" if row["in_stock"] else "✗"
                print(f"  {status} {row['name'][:60]} | {row['price_current']}")

        time.sleep(1)

    print(f"\nИтого: {len(all_products)} продуктов")
    by_cat = {}
    for p in all_products:
        k = p["category"]
        by_cat[k] = by_cat.get(k, 0) + 1
    for k, v in sorted(by_cat.items()):
        print(f"  {k}: {v}")

    save_to_db(all_products)
    print("Готово!")


if __name__ == "__main__":
    main()
