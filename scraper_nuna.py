"""Nuna (nunababy.com/usa/) — premium Dutch baby gear brand. Magento.

Protected by Cloudflare — uses curl_cffi (Chrome TLS impersonation).
Data extracted from JSON-LD (schema.org/Product) on each product page.
Category determined from URL slug keywords.

Products scraped from US category pages:
  *stroller* / demi* / mixx* / swiv* / tavo* / triv* / trvl* / viaa*
    → Pushchairs (subcategory from slug)
  *travel-system*
    → Pushchairs / Bundle
  pipa* / rava* / exec* / revv* / lumn* / aace*
    → Car Seats
  *highchair* / zaaz*
    → High Chairs
  paal-playard / sena-*
    → Kids Furniture / Travel Cots & Playpens
  *bassinet*
    → Kids Furniture / Bassinets
  *rocker* / leaf-grow* / bryn-newborn*
    → Play & Development / Rockers & Bouncers

Skipped: accessories (pipa-car-seat-base, organic-sheet, etc.),
         BMW collections, warranty, sitemap, storelocator, category pages.

~35-45 products expected.
"""

import os
import re
import json
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
from curl_cffi import requests as cffi_requests

STORE_URL = "https://nunababy.com"
BASE_URL = f"{STORE_URL}/usa"

DB_URL = os.environ.get("DB_URL", "")
SOURCE_STORE = "Nuna"
BRAND_DEFAULT = "Nuna"
MARKET = "US"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

CATEGORY_PAGES = [
    f"{BASE_URL}/strollers/full-size",
    f"{BASE_URL}/strollers/infant",
    f"{BASE_URL}/strollers/lightweight",
    f"{BASE_URL}/strollers/double",
    f"{BASE_URL}/travel-systems",
    f"{BASE_URL}/car-seats/infant",
    f"{BASE_URL}/car-seats/convertible",
    f"{BASE_URL}/car-seats/all-in-one-convertible",
    f"{BASE_URL}/car-seats/booster",
    f"{BASE_URL}/travel-in-home-gear/high-chairs",
    f"{BASE_URL}/travel-in-home-gear/travel-cribs-playards",
    f"{BASE_URL}/travel-in-home-gear/baby-seats-rockers",
]

SKIP_SLUGS = {
    "regionselector", "recalls-rava1", "gift-sets", "all-products",
    "checkout", "accessories", "virtual-car-seat-check", "register-car-seat",
    "nuna-stories", "about", "contact", "find-a-store", "warranty",
    "sustainability", "careers", "press", "affiliates", "sitemap",
    "storelocator", "wardrobe", "limited-warranty-wardrobe",
    "home-and-travel-gear", "car-seats", "strollers", "travel-systems",
    "collections", "all-products",
}

# Accessories to skip by keyword in slug
SKIP_KEYWORDS = [
    "car-seat-base", "organic-sheet", "play-yard-sheet", "sibling-seat",
    "bmw-collection", "flex-system-frame", "pipa-urbn-flex-system",
    "mixx-series-bassinet", "mixxseries-bassinet", "demi-series-bassinet",
    "swiv-triv-series-bassinet", "mixx-series-bassinet",
    "cove-aire-go", "paal-organic", "ivvi",
]


def categorize_slug(slug):
    s = slug.lower()
    # Skip
    for kw in SKIP_KEYWORDS:
        if kw in s:
            return None, None

    # Travel systems first (before stroller check)
    if "travel-system" in s:
        return "Pushchairs", "Bundle"

    # Strollers
    stroller_prefixes = ("stroller", "demi-", "mixx-", "swiv-", "tavo-", "triv-", "trvl-", "viaa-")
    if any(s.startswith(p) or ("stroller" in s) for p in stroller_prefixes):
        # Also check by name pattern
        if "stroller" in s or s.startswith(("demi-", "mixx-", "swiv-", "tavo-", "triv-", "trvl-", "viaa-")):
            if "dubl" in s or "double" in s:
                return "Pushchairs", "Double Pushchairs"
            if "360" in s or "compact" in s or "fold" in s or "easy-fold" in s or "lightweight" in s:
                return "Pushchairs", "Single Pushchairs"
            return "Pushchairs", "Single Pushchairs"

    # Car seats
    car_seat_patterns = ("pipa-", "rava-", "exec-", "revv-", "lumn-", "aace-")
    if any(s.startswith(p) for p in car_seat_patterns):
        return "Car Seats", None

    # High chairs
    if "highchair" in s or "high-chair" in s or s.startswith("zaaz") or s.startswith("bryn-highchair"):
        return "High Chairs", None

    # Playards
    if "playard" in s or s.startswith("sena-"):
        return "Kids Furniture", "Travel Cots & Playpens"

    # Bassinets
    if "bassinet" in s:
        return "Kids Furniture", "Bassinets"

    # Rockers / bouncers
    if "rocker" in s or "leaf-grow" in s or s.startswith("bryn-newborn"):
        return "Play & Development", "Rockers & Bouncers"

    return None, None


def get_product_urls():
    """Collect unique product URLs from all category pages."""
    prod_urls = {}  # slug -> (url, category, subcategory)

    for cat_url in CATEGORY_PAGES:
        r = cffi_requests.get(cat_url, impersonate="chrome131", headers=HEADERS, timeout=20)
        if r.status_code != 200:
            print(f"  Skip {cat_url}: {r.status_code}")
            continue

        links = re.findall(r'href=["\'](https://nunababy\.com/usa/([^"\'/?#]+)/?)["\']', r.text)
        for full_url, slug in links:
            if not slug or slug in SKIP_SLUGS:
                continue
            clean_url = full_url.rstrip("/")
            if slug not in prod_urls:
                cat, sub = categorize_slug(slug)
                if cat:
                    prod_urls[slug] = (clean_url, cat, sub)
        time.sleep(1)

    return list(prod_urls.values())


def resize_nuna_image(url):
    """Resize Nuna Magento CDN image to 600x600."""
    if not url:
        return url
    # Replace size params
    url = re.sub(r'height=\d+', 'height=600', url)
    url = re.sub(r'width=\d+', 'width=600', url)
    url = re.sub(r'canvas=\d+:\d+', 'canvas=600:600', url)
    return url


AGE_BIRTH_RE = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)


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
    # US-style "for ages X" / "ages X and up"
    for rx, mult in ((AGE_FOR_AGES_MONTHS_RE, 1), (AGE_FOR_AGES_YEARS_RE, 12)):
        m = rx.search(t)
        if m:
            return int(next(g for g in m.groups() if g is not None)) * mult
    return None


def extract_pushchair_flags(text):
    t = (text or "").lower()
    is_from_birth = bool(re.search(r'\bfrom\s+(?:birth|newborn)\b|\bnewborn\s+ready\b|\bfrom birth\b', t))
    is_one_hand_fold = bool(re.search(r'\bone[- ]hand\s+fold\b', t))
    is_travel_system = bool(re.search(r'\btravel\s+system\b|\bcar\s+seat\s+compatible\b', t))
    is_cabin_approved = bool(re.search(r'\bcabin\b|\bairline\b', t))
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


def scrape_product(url, category, subcategory):
    r = cffi_requests.get(url, impersonate="chrome131", headers=HEADERS, timeout=30)
    if r.status_code != 200:
        return None
    html = r.text

    # Extract JSON-LD Product
    ld_blocks = re.findall(r'<script[^>]*application/ld\+json[^>]*>([\s\S]*?)</script>', html)
    product_ld = None
    for block in ld_blocks:
        try:
            data = json.loads(block)
            if data.get("@type") == "Product":
                product_ld = data
                break
        except Exception:
            pass

    if not product_ld:
        return None

    name = product_ld.get("name", "").strip()
    if not name:
        return None

    # Offers is a list of color variants
    offers_raw = product_ld.get("offers", [])
    if isinstance(offers_raw, dict):
        offers_raw = [offers_raw]

    # Find in-stock offers and get minimum price
    in_stock_offers = [
        o for o in offers_raw
        if "InStock" in str(o.get("availability", ""))
        and float(str(o.get("price", 0))) > 0
    ]
    all_valid_offers = [
        o for o in offers_raw
        if float(str(o.get("price", 0))) > 0
    ]

    source_offers = in_stock_offers if in_stock_offers else all_valid_offers
    if not source_offers:
        return None

    prices = [float(str(o["price"])) for o in source_offers]
    price_current = f"${min(prices):.2f}"
    in_stock = bool(in_stock_offers)

    sku = source_offers[0].get("sku", "") or source_offers[0].get("mpn", "")
    slug = url.split("/usa/")[-1]
    external_id = f"nuna-{slug}"

    image_url = resize_nuna_image(product_ld.get("image", ""))
    description = product_ld.get("description", "")[:2000]
    search_text = f"{name} {description}"
    age_min_months = extract_age_min_months(search_text)

    # Category URL mapping
    cat_url_map = {
        "Car Seats": f"{BASE_URL}/car-seats",
        "Pushchairs": f"{BASE_URL}/strollers",
        "High Chairs": f"{BASE_URL}/travel-in-home-gear/high-chairs",
        "Kids Furniture": f"{BASE_URL}/travel-in-home-gear/travel-cribs-playards",
        "Play & Development": f"{BASE_URL}/travel-in-home-gear/baby-seats-rockers",
    }

    result = {
        "external_id":    external_id,
        "name":           name[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         [image_url] if image_url else [],
        "image_hover_url": None,
        "product_url":    url,
        "category_url":   cat_url_map.get(category, BASE_URL),
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "USD",
        "availability":   "in_stock" if in_stock else "out_of_stock",
        "in_stock":       in_stock,
        "description":    description,
        "market":         MARKET,
        "age_min_months": age_min_months,
    }

    if category == "Pushchairs":
        fb, oh, ts, ca = extract_pushchair_flags(search_text)
        result["is_from_birth"] = fb
        result["is_one_hand_fold"] = oh
        result["is_travel_system"] = ts
        result["is_cabin_approved"] = ca

    return result


def save_to_db(products):
    in_stock_list = [p for p in products if p["in_stock"]]
    valid_ids = [p["external_id"] for p in in_stock_list]
    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    if valid_ids:
        cur.execute("DELETE FROM products WHERE source_store=%s AND market=%s AND external_id!=ALL(%s)",
                    (SOURCE_STORE, MARKET, valid_ids))
    else:
        cur.execute("DELETE FROM products WHERE source_store=%s AND market=%s", (SOURCE_STORE, MARKET))
    print(f"Удалено устаревших: {cur.rowcount}")

    pushchair = [p for p in in_stock_list if p.get("is_from_birth") is not None]
    other = [p for p in in_stock_list if p.get("is_from_birth") is None]

    if pushchair:
        psycopg2.extras.execute_batch(cur, """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency, availability, in_stock,
                description, market, age_min_months,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved,
                updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s, %(availability)s, %(in_stock)s,
                %(description)s, %(market)s, %(age_min_months)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s,
                NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name=EXCLUDED.name, brand=EXCLUDED.brand, image_url=EXCLUDED.image_url,
                images=EXCLUDED.images, image_hover_url=EXCLUDED.image_hover_url,
                product_url=EXCLUDED.product_url, last_seen_at=EXCLUDED.last_seen_at,
                category=CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory=CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                discount_type=EXCLUDED.discount_type, price_current=EXCLUDED.price_current,
                price_original=EXCLUDED.price_original, currency=EXCLUDED.currency,
                availability=EXCLUDED.availability, in_stock=EXCLUDED.in_stock,
                description=EXCLUDED.description, market=EXCLUDED.market,
                age_min_months=COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                is_from_birth=EXCLUDED.is_from_birth, is_one_hand_fold=EXCLUDED.is_one_hand_fold,
                is_travel_system=EXCLUDED.is_travel_system, is_cabin_approved=EXCLUDED.is_cabin_approved,
                updated_at=NOW()
        """, pushchair, page_size=100)

    if other:
        psycopg2.extras.execute_batch(cur, """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency, availability, in_stock,
                description, market, age_min_months, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s, %(availability)s, %(in_stock)s,
                %(description)s, %(market)s, %(age_min_months)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name=EXCLUDED.name, brand=EXCLUDED.brand, image_url=EXCLUDED.image_url,
                images=EXCLUDED.images, image_hover_url=EXCLUDED.image_hover_url,
                product_url=EXCLUDED.product_url, last_seen_at=EXCLUDED.last_seen_at,
                category=CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory=CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                discount_type=EXCLUDED.discount_type, price_current=EXCLUDED.price_current,
                price_original=EXCLUDED.price_original, currency=EXCLUDED.currency,
                availability=EXCLUDED.availability, in_stock=EXCLUDED.in_stock,
                description=EXCLUDED.description, market=EXCLUDED.market,
                age_min_months=COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                updated_at=NOW()
        """, other, page_size=100)

    print(f"Сохранено: {len(in_stock_list)}")
    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Nuna (Cloudflare + JSON-LD)")
    print("=" * 50)

    to_scrape = get_product_urls()
    print(f"Товаров к скрапингу: {len(to_scrape)}")

    by_planned = {}
    for _, cat, sub in to_scrape:
        key = f"{cat} / {sub or '—'}"
        by_planned[key] = by_planned.get(key, 0) + 1
    for k, v in sorted(by_planned.items()):
        print(f"  {k}: {v}")

    products = []
    errors = 0
    for i, (url, category, subcategory) in enumerate(to_scrape):
        try:
            p = scrape_product(url, category, subcategory)
            if p:
                products.append(p)
                print(f"  [{i+1}/{len(to_scrape)}] ✓ {p['name'][:55]} | {p['price_current']} | {'✓' if p['in_stock'] else '✗'}")
            else:
                print(f"  [{i+1}/{len(to_scrape)}] skip {url.split('/')[-1]}")
        except Exception as e:
            errors += 1
            print(f"  [{i+1}/{len(to_scrape)}] ERROR {url.split('/')[-1]}: {e}")
        time.sleep(1.5)

    print(f"\nИтого: {len(products)} продуктов, {errors} ошибок")
    by_final = {}
    for p in products:
        key = f"{p['category']} / {p['subcategory'] or '—'}"
        by_final[key] = by_final.get(key, 0) + 1
    for k, v in sorted(by_final.items()):
        print(f"  {k}: {v}")

    save_to_db(products)
    print("Готово!")


if __name__ == "__main__":
    main()
