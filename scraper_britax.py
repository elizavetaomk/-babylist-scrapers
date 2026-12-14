"""Britax US (us.britax.com) — premium US car seat & stroller brand. Craft CMS.

Protected by Cloudflare — uses curl_cffi (Chrome TLS impersonation).
Data extracted from JSON-LD + data-src image attributes on each product page.

Products scraped via sitemap:
  /shop/car-seats/*    → Car Seats
  /shop/strollers/*    → Pushchairs (Single/Compact)
  /shop/travel-systems/* → Pushchairs / Bundle

Skipped: /shop/car-seat-accessories/, /shop/stroller-accessories/,
         /shop/parts/, /shop/retired/ (discontinued).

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

STORE_URL = "https://us.britax.com"
SITEMAP_INDEX = "https://us.britax.com/sitemap.xml"

DB_URL = os.environ.get("DB_URL", "")
SOURCE_STORE = "Britax"
BRAND_DEFAULT = "Britax"
MARKET = "US"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# Sitemaps to include (by keyword in URL)
INCLUDE_SITEMAPS = ["bscarSeats", "bsstrollers", "bstravelSystems", "productPages"]
# productPages section also has car seats/strollers


def categorize_url(url):
    path = url.lower()
    if any(x in path for x in ["/car-seat-accessories", "/stroller-accessories", "/parts/", "/retired/"]):
        return None, None
    if "/shop/car-seats" in path:
        return "Car Seats", None
    if "/shop/strollers" in path:
        return "Pushchairs", "Single Pushchairs"
    if "/shop/travel-systems" in path:
        return "Pushchairs", "Bundle"
    return None, None


def get_product_urls():
    r = cffi_requests.get(SITEMAP_INDEX, impersonate="chrome131", headers=HEADERS, timeout=20)
    r.raise_for_status()
    sitemap_urls = re.findall(r'<loc>([^<]+)</loc>', r.text)

    urls = set()
    for sm_url in sitemap_urls:
        if not any(key in sm_url for key in INCLUDE_SITEMAPS):
            continue
        r2 = cffi_requests.get(sm_url, impersonate="chrome131", headers=HEADERS, timeout=20)
        if r2.status_code != 200:
            continue
        page_urls = re.findall(r'<loc>([^<]+)</loc>', r2.text)
        for u in page_urls:
            if u.startswith(f"{STORE_URL}/shop/") and not u.endswith(".pdf"):
                urls.add(u)
        time.sleep(0.5)
    return list(urls)


def clean_text(text):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()[:2000]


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
    is_from_birth = bool(re.search(r'\bfrom\s+(?:birth|newborn)\b|\bnewborn\s+ready\b', t))
    is_one_hand_fold = bool(re.search(r'\bone[- ]hand\s+(?:fold|rapidfold)\b', t))
    is_travel_system = bool(re.search(r'\btravel\s+system\b|\bcar\s+seat\s+compatible\b', t))
    is_cabin_approved = bool(re.search(r'\bcabin\b|\bairline\b', t))
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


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
            # Also check @graph
            if data.get("@graph"):
                for item in data["@graph"]:
                    if isinstance(item, dict) and item.get("@type") == "Product":
                        product_ld = item
                        break
            if product_ld:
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

    sku = product_ld.get("sku", "")
    slug = url.split("/shop/")[-1].split("/")[0] if "/shop/" in url else sku
    external_id = f"britax-{sku}" if sku else f"britax-{slug}"

    # Extract product images from data-src (lazy load) — salsify CDN
    all_images = []
    # First: salsify ATF images in data-src
    salsify_imgs = re.findall(r'data-src=["\']([^"\']+salsify-products[^"\']+\.(?:jpg|webp|png)[^"\']*)["\']', html, re.IGNORECASE)
    for img in salsify_imgs:
        clean = img.strip()
        if clean and clean not in all_images:
            all_images.append(clean)

    # Also check srcset for 1x variants (without ' 2x' suffix)
    srcset_imgs = re.findall(r'(?:src|srcset)=["\']([^"\']+salsify-products[^"\']+/(?!_[^/]+2x)[^"\']+\.(?:jpg|webp|png))["\']', html, re.IGNORECASE)
    for img in srcset_imgs:
        clean = img.strip()
        if clean and clean not in all_images:
            all_images.append(clean)

    # Fallback: use OG image or JSON-LD image
    if not all_images:
        og_img = re.findall(r'<meta[^>]*(?:og:image|twitter:image)[^>]*content=["\']([^"\']+)["\']', html)
        if og_img:
            all_images = [og_img[0]]

    image_url = all_images[0] if all_images else ""

    # Description: search in dataLayer or page content
    description = ""
    # Try dataLayer item_name context
    dl = re.findall(r'dataLayer\.push\(({.*?})\)', html, re.DOTALL)
    # Try visible text from product description section
    desc_section = re.findall(r'<div[^>]*class=["\'][^"\']*(?:product-description|description|body-text)[^"\']*["\'][^>]*>(.*?)</div>', html, re.DOTALL | re.IGNORECASE)
    if desc_section:
        description = clean_text(desc_section[0])[:2000]
    if not description:
        description = clean_text(product_ld.get("description", ""))[:2000]

    search_text = f"{name} {description}"
    age_min_months = extract_age_min_months(search_text)

    result = {
        "external_id":    external_id,
        "name":           name[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    url,
        "category_url":   f"{STORE_URL}/shop/{'car-seats' if category == 'Car Seats' else 'strollers'}",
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
    print("Скрапим Britax US (Cloudflare + JSON-LD)")
    print("=" * 50)

    all_urls = get_product_urls()
    print(f"Всего URL к скрапингу: {len(all_urls)}")

    to_scrape = []
    for url in all_urls:
        category, subcategory = categorize_url(url)
        if category:
            to_scrape.append((url, category, subcategory))

    # Sort by category for nicer logging
    to_scrape.sort(key=lambda x: (x[1], x[2] or ""))
    print(f"Товаров после фильтрации: {len(to_scrape)}")

    products = []
    errors = 0
    for i, (url, category, subcategory) in enumerate(to_scrape):
        try:
            p = scrape_product(url, category, subcategory)
            if p:
                products.append(p)
                print(f"  [{i+1}/{len(to_scrape)}] ✓ {p['name'][:60]} | {p['price_current']} | {'✓' if p['in_stock'] else '✗'}")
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
