"""Joovy (joovy.com) — US baby gear brand. Shopify.

Products scraped:
  stroller        → Pushchairs / Single Pushchairs
  double stroller → Pushchairs / Double Pushchairs
  triple stroller → Pushchairs / Triple Pushchairs (rare)
  highchair       → High Chairs
  playard         → Kids Furniture / Travel Cots & Playpens
  trike           → Outdoor & Active

Skipped: car seat adapter, rain cover, parts, parent organizer, helmet,
         accessory, walker, bike, toy, toys, October Sale, Cart,
         Front Adapter, Insurance, Rear Seat, (empty type).
"""

from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.joovy.com"
PRODUCTS_API = f"{STORE_URL}/collections/all/products.json"

DB_URL = os.environ.get("DB_URL", "")
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

SOURCE_STORE = "Joovy"
BRAND_DEFAULT = "Joovy"
MARKET = "US"

PRODUCT_TYPE_MAP = {
    "stroller":        ("Pushchairs",        "Single Pushchairs"),
    "double stroller": ("Pushchairs",        "Double Pushchairs"),
    "triple stroller": ("Pushchairs",        "Double Pushchairs"),
    "highchair":       ("High Chairs",       None),
    "playard":         ("Kids Furniture",    "Travel Cots & Playpens"),
    "trike":           ("Outdoor & Active",  "Bikes & Trikes"),
}

SKIP_TYPES = {
    "car seat adapter", "rain cover", "parts", "parent organizer", "helmet",
    "accessory", "walker", "bike", "toy", "toys", "October Sale", "Cart",
    "Front Adapter", "Insurance", "Rear Seat", "",
}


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
            nxt = next((l for l in lines[i + 1:] if l != ""), None)
            if nxt and nxt.startswith("• "):
                continue
        cleaned.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned)).strip()[:2000]


AGE_BIRTH_RE = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
# US-style: "for ages 2", "ages 2 and up", "ages 2 & up"
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)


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
        (AGE_FOR_AGES_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PLUS_YEARS_RE, 12),
        (AGE_FOR_AGES_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            val = next(g for g in m.groups() if g is not None)
            return int(val) * mult
    return None


def extract_pushchair_flags(text):
    t = (text or "").lower()
    is_from_birth = bool(re.search(r'\bfrom\s+(?:birth|newborn)\b|\bnewborn\s+ready\b', t))
    is_one_hand_fold = bool(re.search(r'\bone[- ]hand\s+fold\b|\bone[- ]hand\s+collapse\b', t))
    is_travel_system = bool(re.search(r'\btravel\s+system\b|\bcar\s+seat\s+compatible\b', t))
    is_cabin_approved = bool(re.search(r'\bcabin\b|\bairline\b|\bplane\b', t))
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


def get_all_products():
    products, page = [], 1
    while True:
        r = requests.get(f"{PRODUCTS_API}?limit=250&page={page}", headers=HEADERS, timeout=30)
        r.raise_for_status()
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        page += 1
        time.sleep(1)
    return products


def process_product(p):
    product_type = (p.get("product_type") or "").strip().lower()

    if product_type in SKIP_TYPES or product_type not in PRODUCT_TYPE_MAP:
        return None

    category, subcategory = PRODUCT_TYPE_MAP[product_type]
    title = p.get("title", "")
    handle = p.get("handle", "")

    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = bool(available_variants)
    source_variants = available_variants if available_variants else variants
    prices = [float(v["price"]) for v in source_variants if v.get("price")]
    price_current = f"${min(prices):.2f}" if prices else None
    if not price_current:
        return None

    compare_prices = [float(v["compare_at_price"]) for v in source_variants if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)]
    price_original = f"${max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images[:10] if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)

    result = {
        "external_id":    f"joovy-{handle}",
        "name":           title[:250],
        "brand":          p.get("vendor") or BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images,
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
        "category_url":   f"{STORE_URL}/collections/{category.lower().replace(' ', '-')}",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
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

    pushchair_products = [p for p in in_stock_list if p.get("is_from_birth") is not None]
    other_products = [p for p in in_stock_list if p.get("is_from_birth") is None]

    if pushchair_products:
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
        """, pushchair_products, page_size=100)

    if other_products:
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
        """, other_products, page_size=100)

    print(f"Сохранено: {len(in_stock_list)}")
    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Joovy (Shopify)")
    print("=" * 50)
    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")
    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    by_cat = {}
    for p in products:
        key = f"{p['category']} / {p['subcategory'] or '—'}"
        by_cat[key] = by_cat.get(key, 0) + 1
    print(f"Принято: {len(products)}, исключено: {excluded}")
    for k, v in sorted(by_cat.items()):
        print(f"  {k}: {v}")
    save_to_db(products)
    print("Готово!")


if __name__ == "__main__":
    main()
