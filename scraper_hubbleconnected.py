from datetime import datetime, timezone
import html as html_lib
import json
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

STORE_URL = "https://www.hubbleconnected.co.uk"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Hubble Connected"
BRAND_DEFAULT = "Hubble"

# This store doesn't expose a Shopify-style products.json (every path under
# /products.json, /collections/*/products.json etc. returns the storefront
# HTML page instead of JSON — a heavily customised theme/proxy, not a plain
# Shopify install), so products are discovered from each collection page's
# own schema.org ItemList <script type="application/ld+json"> block and then
# fetched individually. Small, stable catalogue (9 products) — hardcoding the
# 3 real collections is more robust than trying to crawl site nav for them.
COLLECTIONS = [
    ("/video-monitors", "Video Monitors", "No-WiFi"),
    ("/wifi-monitors", "Video Monitors", "WiFi"),
    ("/audio", "Audio Monitors", None),
]


def resize_shopcdn_image(url):
    """images.shopcdn.co.uk URLs bake the requested size into the path
    itself (".../<hash>/2000x2000/webp/resize") rather than a query param —
    swap it for a smaller rendition (2000x2000 full-size original confirmed
    ~153KB vs ~60KB at 600x600, both valid) instead of saving the raw
    original into product cards that only ever render at a few hundred px."""
    if not url:
        return url
    return re.sub(r"/\d+x\d+/webp/resize", "/600x600/webp/resize", url)


def clean_description(text):
    """The site's own product description text has no HTML structure at all
    — just a run of feature blurbs joined by literal non-breaking spaces
    (\\xa0) with no other separator, e.g. "...Precious Baby Moments\\xa0Stay
    Connected, Day or Night...". Splitting on \\xa0 recovers the individual
    feature blocks; the first block (usually just the product name/colour
    restated) is kept as a lead line, the rest become "• " bullets so
    formatDescriptionHtml renders them as a list instead of one dense
    paragraph. A residual defect in the source text (the sub-heading and the
    sentence that follows it are still glued together with no space inside
    each block, e.g. "NightFull HD Camera...") is left as-is — safely fixing
    that would require guessing where headings end, which risks corrupting
    genuine terms like "WiFi"."""
    if not text:
        return ""
    text = html_lib.unescape(text)
    parts = [p.strip() for p in text.split("\xa0") if p.strip()]
    if len(parts) <= 1:
        return text.strip()[:2000]
    lines = [parts[0], ""] + [f"• {p}" for p in parts[1:]]
    return "\n".join(lines)[:2000]


def get_product_urls():
    seen = {}
    for path, subcategory, product_type in COLLECTIONS:
        for attempt in range(5):
            r = requests.get(f"{STORE_URL}{path}", headers=HEADERS, timeout=30)
            if r.status_code == 429:
                wait = 30 * (attempt + 1)
                print(f"  Rate limit (429) на {path}, ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception(f"Rate limit не снялся после 5 попыток на {path}")

        blocks = re.findall(
            r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
            r.text, re.DOTALL,
        )
        found = 0
        for b in blocks:
            try:
                d = json.loads(b)
            except json.JSONDecodeError:
                continue
            if d.get("@type") != "ItemList":
                continue
            for item in d.get("itemListElement", []):
                url = item.get("url")
                if url and url not in seen:
                    seen[url] = (subcategory, product_type)
                    found += 1
        print(f"  {path}: {found} новых товаров")
        time.sleep(1)
    return seen


def fetch_product(url, subcategory, product_type):
    for attempt in range(5):
        r = requests.get(f"{STORE_URL}{url}", headers=HEADERS, timeout=30)
        if r.status_code == 429:
            wait = 30 * (attempt + 1)
            print(f"  Rate limit (429) на {url}, ждём {wait}с...")
            time.sleep(wait)
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
        break
    else:
        raise Exception(f"Rate limit не снялся после 5 попыток на {url}")
    html = r.text

    product_data = None
    for b in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL):
        try:
            d = json.loads(b)
        except json.JSONDecodeError:
            continue
        if d.get("@type") == "Product":
            product_data = d
            break
    if not product_data:
        print(f"  Пропускаем {url}: нет Product JSON-LD")
        return None

    price_m = re.search(r'property="og:price:amount" content="([^"]+)"', html)
    currency_m = re.search(r'property="og:price:currency" content="([^"]+)"', html)
    avail_m = re.search(r'property="og:availability" content="([^"]+)"', html)
    if not price_m or not currency_m:
        print(f"  Пропускаем {url}: нет цены")
        return None

    price_current = f"£{float(price_m.group(1)):.2f}"
    in_stock = bool(avail_m) and "in stock" in avail_m.group(1).lower()

    images = product_data.get("image", [])
    if isinstance(images, str):
        images = [images]
    all_images = [resize_shopcdn_image(i) for i in images if i]

    handle = url.rstrip("/").split("/")[-1]
    name = html_lib.unescape(product_data.get("name", ""))
    description = clean_description(product_data.get("description", ""))
    search_text = f"{name} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm  = extract_dimensions_cm(search_text)
    material       = extract_material(search_text)

    return {
        "external_id":    f"hubble-{handle}",
        "name":           name[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      all_images[0] if all_images else "",
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}{url}",
        "category_url":   f"{STORE_URL}/wifi-monitors",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       "Baby Monitors",
        "subcategory":    subcategory,
        "product_type":   product_type,
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "GBP",
        "availability":   "in_stock" if in_stock else "out_of_stock",
        "in_stock":        in_stock,
        "description":     description,
        "age_min_months":  age_min_months,
        "dimensions_cm":   dimensions_cm,
        "material":        material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    # Защита от массового удаления при сбое скрапинга — если новых in_stock товаров 0,
    # а в БД сейчас есть товары этого магазина, это почти наверняка сбой скрапинга,
    # а не реальная распродажа всего ассортимента за ночь.
    cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing_count = cur.fetchone()[0]
    if len(in_stock_list) == 0 and existing_count > 0:
        print(
            f"ВНИМАНИЕ: 0 товаров помечены как in_stock, но в БД сейчас "
            f"{existing_count} товаров {SOURCE_STORE}. Похоже на сбой скрапинга — "
            f"пропускаем удаление и обновление, чтобы не стереть каталог."
        )
        cur.close()
        conn.close()
        return

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, valid_ids),
        )
        print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, product_url, category_url,
                last_seen_at, category, subcategory, product_type, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, image_hover_url,
                age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = CASE WHEN products.image_url_override THEN products.image_url ELSE EXCLUDED.image_url END,
                images          = CASE WHEN products.image_url_override THEN products.images ELSE EXCLUDED.images END,
                image_hover_url = CASE WHEN products.image_url_override THEN products.image_hover_url ELSE EXCLUDED.image_hover_url END,
                product_url     = EXCLUDED.product_url,
                category_url    = EXCLUDED.category_url,
                last_seen_at    = EXCLUDED.last_seen_at,
                category        = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory     = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                product_type    = CASE WHEN products.category_override THEN products.product_type ELSE EXCLUDED.product_type END,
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
    print("Supabase: готово.")


def main():
    print("=" * 50)
    print("Парсим Hubble Connected")
    print("=" * 50)

    urls = get_product_urls()
    print(f"Всего уникальных товаров: {len(urls)}")

    products = []
    for url, (subcategory, product_type) in urls.items():
        p = fetch_product(url, subcategory, product_type)
        if p:
            products.append(p)
        time.sleep(0.5)

    print(f"После фильтрации: {len(products)} товаров")

    by_bucket = {}
    for p in products:
        key = f"{p['category']} / {p['subcategory'] or '(без подкатегории)'} / {p['product_type'] or '-'}"
        by_bucket.setdefault(key, 0)
        by_bucket[key] += 1
    for bucket, cnt in sorted(by_bucket.items()):
        print(f"  {bucket}: {cnt}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
