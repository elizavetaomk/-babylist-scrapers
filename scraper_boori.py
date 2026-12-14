"""Boori (boori.co.uk) — Australian premium nursery furniture brand, UK site. Shopify.

Products scraped:
  Cot Bed / Compact Cot / Oval Cot → Cots & Cribs
  Bassinet                          → Bassinets
  Bedside Bed                       → Bedside Cribs
  Chest of Drawers                  → Wardrobes & Dressers
  Wardrobe                          → Wardrobes & Dressers
  Changer                           → Changing Tables
  Chair                             → Nursing Chairs
  Highchair                         → High Chairs
  Cot Mattress                      → Cot Mattresses
  Storage                           → Storage & Shelving
  Under Bed Drawer                  → Storage & Shelving

Skipped: Toy, Conversion Kit, Quilt Cover Set, Hardware & Spares, Fitted Sheet,
         Bed Accessory, Climbing Furniture, Mattress Protector, Bookcase,
         Desk/Table/Stool (kids furniture), Single/Bunk/Double/Loft/Trundle/Floor Bed,
         Sleeping Bag, Muslins, play and learn, Halo Net, Coverlet, Highchair Accessory,
         Bedside Bed Mattress, Single/Double/Trundle Bed Mattress, chair accessory.

~45 products expected.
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
)

STORE_URL = "https://boori.co.uk"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

SOURCE_STORE = "Boori"
MARKET = "UK"

SKIP_TYPES = {
    "Toy", "Conversion Kit", "Quilt Cover Set", "Hardware & Spares",
    "Fitted Sheet", "Bed Accessory", "Climbing Furniture", "Mattress Protector",
    "Bookcase", "Desk", "Desk Accessory", "Table", "Stool",
    "Single Bed", "Bunk Bed", "Double Bed", "Loft Bed", "Floor Bed", "Trundle Bed",
    "Sleeping Bag", "Muslins", "play and learn", "Halo Net", "Coverlet",
    "Highchair Accessory", "chair accessory",
    "Bedside Bed Mattress", "Single Bed Mattress", "Double Bed Mattress", "Trundle Bed Mattress",
    "Tray", "Sleeper Pad", "Coverlet",
}

PRODUCT_TYPE_MAP = {
    "Cot Bed":           ("Kids Furniture", "Cribs & Cots"),
    "Compact Cot":       ("Kids Furniture", "Cribs & Cots"),
    "Oval Cot":          ("Kids Furniture", "Cribs & Cots"),
    "Bassinet":          ("Kids Furniture", "Bassinets"),
    "Bedside Bed":       ("Kids Furniture", "Bedside Cribs"),
    "Chest of Drawers":  ("Kids Furniture", "Wardrobes"),
    "Wardrobe":          ("Kids Furniture", "Wardrobes"),
    "Changer":           ("Kids Furniture", "Changing Tables & Dressers"),
    "Chair":             ("Kids Furniture", "Nursing Chairs"),
    "Highchair":         ("High Chairs", None),
    "Cot Mattress":      ("Kids Furniture", "Mattresses"),
    "Storage":           ("Kids Furniture", "Storage & Shelving"),
    "Under Bed Drawer":  ("Kids Furniture", "Storage & Shelving"),
}


def detect_category(product_type):
    if product_type in SKIP_TYPES:
        return None, None
    result = PRODUCT_TYPE_MAP.get(product_type)
    if result is None:
        return None, None
    return result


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
    product_type = (p.get("product_type") or "").strip()
    title = p.get("title", "")

    category, subcategory = detect_category(product_type)
    if category is None:
        return None

    handle = p.get("handle", "")
    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = bool(available_variants)
    source_variants = available_variants if available_variants else variants
    prices = [float(v["price"]) for v in source_variants if v.get("price")]
    price_current = f"£{min(prices):.2f}" if prices else None
    if not price_current:
        return None

    compare_prices = [float(v["compare_at_price"]) for v in source_variants if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)]
    price_original = f"£{max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    description = clean_html(p.get("body_html", ""))
    search_text   = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm  = extract_dimensions_cm(search_text)
    material       = extract_material(search_text)

    # Normalize vendor: Boori UK site returns vendor = "Boori UK"
    vendor = re.sub(r'(?i)(\s+UK)+$', '', p.get("vendor") or "").strip()
    brand = vendor or "Boori"

    # Pick cheapest variant colour for name matching
    picked_v = min(source_variants, key=lambda v: float(v.get("price") or 0))
    colour = (picked_v.get("option1") or "").strip()
    if colour.lower() in ("default title", "default", ""):
        colour = ""

    picked_vid = picked_v.get("id")
    all_imgs_raw = p.get("images", [])
    variant_images = [img for img in all_imgs_raw
                      if img.get("src") and (not img.get("variant_ids") or picked_vid in img.get("variant_ids", []))]
    if not variant_images:
        variant_images = all_imgs_raw
    image_url = resize_shopify_image(variant_images[0]["src"]) if variant_images else ""
    all_images = [resize_shopify_image(img["src"]) for img in variant_images[:10] if img.get("src")]

    return {
        "external_id":     f"boori-{handle}",
        "name":            (f"{title} - {colour}" if colour else title)[:250],
        "brand":           brand,
        "source_store":    SOURCE_STORE,
        "image_url":       image_url,
        "images":          all_images,
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":     f"{STORE_URL}/products/{handle}",
        "category_url":    f"{STORE_URL}/collections/nursery-furniture",
        "last_seen_at":    datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":        category,
        "subcategory":     subcategory,
        "discount_type":   discount_type,
        "price_current":   price_current,
        "price_original":  price_original,
        "currency":        "GBP",
        "availability":    "in_stock" if in_stock else "out_of_stock",
        "in_stock":        in_stock,
        "description":     description,
        "market":          MARKET,
        "age_min_months":  age_min_months,
        "dimensions_cm":   dimensions_cm,
        "material":        material,
    }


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

    DEFAULTS = dict(dimensions_cm=None, material=None)
    for p in in_stock_list:
        for k, v in DEFAULTS.items():
            p.setdefault(k, v)

    psycopg2.extras.execute_batch(cur, """
        INSERT INTO products (
            external_id, name, brand, source_store,
            image_url, images, image_hover_url, product_url, category_url,
            last_seen_at, category, subcategory, discount_type,
            price_current, price_original, currency, availability, in_stock,
            description, market, age_min_months,
            dimensions_cm, material, updated_at
        ) VALUES (
            %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
            %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
            %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
            %(price_current)s, %(price_original)s, %(currency)s, %(availability)s, %(in_stock)s,
            %(description)s, %(market)s, %(age_min_months)s,
            %(dimensions_cm)s, %(material)s, NOW()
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
            dimensions_cm=COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
            material=COALESCE(EXCLUDED.material, products.material),
            updated_at=NOW()
    """, in_stock_list, page_size=100)

    print(f"Сохранено: {len(in_stock_list)}")
    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Boori (Shopify UK)")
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
