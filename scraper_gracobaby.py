"""Graco Baby (gracobaby.com) — largest US baby gear brand. Salesforce Commerce Cloud.

Protected by Cloudflare — uses curl_cffi (Chrome TLS impersonation).
Data extracted from JSON-LD (schema.org/Product) on each product page.

Products scraped via sitemap (SP_XXXXX.html URLs only):
  car-seats/*                       → Car Seats
  strollers/full-size-strollers     → Pushchairs / Single Pushchairs
  strollers/compact-*               → Pushchairs / Single Pushchairs
  strollers/double-strollers        → Pushchairs / Double Pushchairs
  strollers/jogging-strollers       → Pushchairs / Jogging Strollers
  strollers/stroller-wagon          → Pushchairs / Single Pushchairs
  travel-systems/*                  → Pushchairs / Bundle
  home-and-gear/high-chairs         → High Chairs
  home-and-gear/pack-n-play-*       → Kids Furniture / Travel Cots & Playpens
  home-and-gear/bassinets           → Kids Furniture / Bassinets
  home-and-gear/swings-and-jumpers  → Play & Development / Rockers & Bouncers
  home-and-gear/nursery             → Kids Furniture

Skipped: stroller-accessories, infant-car-seat-bases, nursing-and-feeding,
         baby-home-and-gear-sale, best-sellers, shop-by-stage (duplicates).

~130 products expected.
"""

import os
import re
import json
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
from curl_cffi import requests as cffi_requests

STORE_URL = "https://www.gracobaby.com"
SITEMAP_URL = "https://www.gracobaby.com/sitemap_0.xml"

DB_URL = os.environ.get("DB_URL", "")
SOURCE_STORE = "Graco Baby"
BRAND_DEFAULT = "Graco"
MARKET = "US"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


def categorize_url(url):
    """Return (category, subcategory) from the URL path, or (None, None) to skip."""
    path = url.replace(STORE_URL, "").lower()

    # Skip non-product and accessory pages
    skip_patterns = [
        "/stroller-accessories",
        "/infant-car-seat-bases",
        "/nursing-and-feeding",
        "/best-sellers",
        "/shop-by-stage",
        "/baby-home-and-gear-sale",
        # Category landing pages (no SP_ suffix)
    ]
    for pat in skip_patterns:
        if pat in path:
            return None, None

    # Must be a product page (has SP_ in URL)
    if "/sp_" not in path:
        return None, None

    if "/car-seats/toddler-car-seats" in path:
        return "Car Seats", "Booster Seats"
    if "/car-seats/infant-car-seats" in path:
        return "Car Seats", "Infant Car Seats"
    if "/car-seats/belt-positioning-booster" in path:
        return "Car Seats", "Booster Seats"
    if "/car-seats/harness-booster" in path:
        return "Car Seats", "Booster Seats"
    if "/car-seats/booster-car-seats" in path:
        return "Car Seats", "Booster Seats"
    if "/car-seats/rotating-car-seats" in path:
        return "Car Seats", "Rotating Car Seats"
    if "/car-seats" in path:
        return "Car Seats", None

    if "/strollers/double-strollers" in path:
        return "Pushchairs", "Double Pushchairs"
    if "/strollers/jogging-strollers" in path:
        return "Pushchairs", "Jogging Strollers"
    if "/strollers" in path:
        return "Pushchairs", "Single Pushchairs"

    if "/travel-systems" in path:
        return "Pushchairs", "Bundle"

    if "/high-chairs" in path:
        return "High Chairs", None
    if "/pack-n-play" in path or "/pack-n-play-playards" in path:
        return "Kids Furniture", "Travel Cots & Playpens"
    if "/bassinets" in path:
        return "Kids Furniture", "Bassinets"
    if "/swings-and-jumpers" in path:
        return "Play & Development", "Rockers & Bouncers"
    if "/nursery" in path:
        return "Kids Furniture", None

    return None, None


def resize_scene7_image(url):
    """Resize Scene7 CDN image to 600x600."""
    if not url:
        return url
    # Remove existing size params and set our own
    url = re.sub(r'[?&](?:wid|hei|fmt|qlt)=[^&]+', '', url)
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}wid=600&hei=600&fmt=jpg&qlt=85"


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
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:2000]


AGE_BIRTH_RE = re.compile(r'\bfrom\s+(?:newborn|birth)\b|\bnewborns?\b', re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
LBS_RE = re.compile(r'(\d+)\s*(?:–|-|to)\s*(\d+)\s*(?:lbs?|pounds?)', re.IGNORECASE)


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
    is_from_birth = bool(re.search(r'\bfrom\s+(?:birth|newborn)\b|\bnewborn\s+ready\b', t))
    is_one_hand_fold = bool(re.search(r'\bone[- ]hand\s+fold\b', t))
    is_travel_system = bool(re.search(r'\btravel\s+system\b|\bcar\s+seat\s+compatible\b', t))
    is_cabin_approved = bool(re.search(r'\bcabin\b|\bairline\b', t))
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


def get_sitemap_urls():
    r = cffi_requests.get(SITEMAP_URL, impersonate="chrome131", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return re.findall(r'<loc>([^<]+)</loc>', r.text)


def scrape_product(url, category, subcategory):
    r = cffi_requests.get(url, impersonate="chrome131", headers=HEADERS, timeout=30)
    if r.status_code != 200:
        return None
    html = r.text

    # Extract JSON-LD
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

    offers = product_ld.get("offers", {})
    price_str = str(offers.get("price", "")).strip()
    try:
        price_val = float(price_str)
        price_current = f"${price_val:.2f}"
    except (ValueError, TypeError):
        return None

    availability_raw = offers.get("availability", "")
    in_stock = "InStock" in availability_raw
    availability = "in_stock" if in_stock else "out_of_stock"

    sku = product_ld.get("sku") or product_ld.get("mpn") or ""

    # Extract images from JSON-LD + page
    images_raw = product_ld.get("image", [])
    if isinstance(images_raw, str):
        images_raw = [images_raw]
    elif isinstance(images_raw, dict):
        images_raw = [images_raw.get("url", "")]

    all_images = [resize_scene7_image(img) for img in images_raw if img]
    image_url = all_images[0] if all_images else ""

    # Description from page (JSON-LD description is often generic)
    description = ""
    # Try to find product-specific description in page HTML
    desc_match = re.search(r'"description"\s*:\s*"([^"]{50,})"', html)
    if desc_match:
        description = desc_match.group(1)
        description = description.encode('utf-8').decode('unicode_escape', errors='ignore')
    if not description:
        description = clean_html(product_ld.get("description", ""))

    description = description[:2000]
    search_text = f"{name} {description}"
    age_min_months = extract_age_min_months(search_text)

    # Extract SP_ id from URL
    sp_match = re.search(r'/(SP_\d+)\.html', url, re.IGNORECASE)
    external_id = f"gracobaby-{sp_match.group(1)}" if sp_match else f"gracobaby-{sku}"

    result = {
        "external_id":    external_id,
        "name":           name[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    url,
        "category_url":   url.rsplit("/", 1)[0],
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "USD",
        "availability":   availability,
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
    print("Скрапим Graco Baby (Cloudflare + JSON-LD)")
    print("=" * 50)

    all_urls = get_sitemap_urls()
    print(f"Всего URL в sitemap: {len(all_urls)}")

    # Deduplicate and filter
    seen = set()
    to_scrape = []
    for url in all_urls:
        if url in seen:
            continue
        seen.add(url)
        category, subcategory = categorize_url(url)
        if category:
            to_scrape.append((url, category, subcategory))

    print(f"Товаров к скрапингу: {len(to_scrape)}")
    by_cat = {}
    for _, cat, sub in to_scrape:
        key = f"{cat} / {sub or '—'}"
        by_cat[key] = by_cat.get(key, 0) + 1
    for k, v in sorted(by_cat.items()):
        print(f"  {k}: {v}")

    products = []
    errors = 0
    for i, (url, category, subcategory) in enumerate(to_scrape):
        try:
            p = scrape_product(url, category, subcategory)
            if p:
                products.append(p)
                print(f"  [{i+1}/{len(to_scrape)}] ✓ {p['name'][:60]} | {p['price_current']} | {'✓' if p['in_stock'] else '✗'}")
            else:
                print(f"  [{i+1}/{len(to_scrape)}] skip {url[-60:]}")
        except Exception as e:
            errors += 1
            print(f"  [{i+1}/{len(to_scrape)}] ERROR {url[-50:]}: {e}")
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
