"""Arm's Reach — scraped directly from armsreach.com's public Shopify
storefront API (/products.json). Found via the Awin US advertiser
directory (2026-11-13, "Arm's Reach Co-sleeper" / advertiserId 125888) —
no feed access granted for US-market Awin programmes yet, so this is a
direct scrape.

Writes to the shared `products` table with market='US'.

A legacy single-product-line brand (co-sleeper bassinets) whose storefront
is overwhelmingly spare parts for its own catalogue (45 raw SKUs, only 5
are the actual bassinet models — screws, wheels, replacement rails,
carrying bags, leg extensions etc. make up the rest). Classified by
keyword rather than product_type (every row's product_type is blank):
titles ending in "Bassinet" with no accessory-prefix word are the 5 real
models; "mattress"/"sheet"/"mobile" are kept too (2026-11-13 correction —
see scraper_hush.py's docstring for the same "mattresses/bedding are a
real catalogued category, don't treat them as accessory noise" point);
pure hardware (screws, wheels, straps, rails, carrying bags, leg
extensions, storage baskets, cloth covers, "shipping protection") stays
excluded — there's no BabySorted category a $5 replacement screw kit
belongs in, and it's not something anyone comparison-shops for.
"""

from datetime import datetime, timezone
import re
import os
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

STORE_URL = "https://armsreach.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Arm's Reach"
BRAND = "Arm's Reach"
MARKET = "US"

HARDWARE_EXCLUDE_RE = re.compile(
    r'\bscrews?\b|\bwheels?\b|\bstrap\b|\brails?\b|\bextensions?\b|\bcarrying bag\b|'
    r'\bstorage basket\b|\bcloth\b|\bside panel\b|\bshipping protection\b|\bbars?\b|'
    r'\breplacement\b',
    re.IGNORECASE
)


def detect_category(title):
    t = title.lower()
    if HARDWARE_EXCLUDE_RE.search(t):
        return None, None
    if "mobile" in t:
        # Matches the subcategory other stores already use for cot
        # mobiles (checked 2026-11-16, user-reported on this bare-None
        # listing) — "Toys" is where Mamas & Papas/Natural Baby Shower's
        # own cot mobiles already sit under Play & Development.
        return "Play & Development", "Toys"
    if "mattress" in t:
        return "Kids Furniture", "Mattresses"
    # Found 2026-11-16 (user-reported): these two were lumped into one
    # generic "Crib Bedding" bucket, but every "sheet" listing here is
    # literally a fitted/flat sheet — split it into its own subcategory
    # so it reads correctly rather than under a catch-all label. "Nest"
    # items (a soft sleeping-nest insert / mattress-support replacement)
    # aren't sheets, so they keep the old bucket.
    if "sheet" in t:
        return "Kids Furniture", "Sheets"
    if "nest" in t:
        return "Kids Furniture", "Crib Bedding"
    if "bassinet" in t:
        return "Kids Furniture", "Bassinets"
    return None, None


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
    r = requests.get(f"{PRODUCTS_API}?limit=250", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("products", [])


def process_product(p):
    title = p.get("title", "")
    category, subcategory = detect_category(title)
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
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm  = extract_dimensions_cm(search_text)
    material       = extract_material(search_text)

    return {
        "external_id":    f"armsreach-{handle}",
        "name":           title[:250],
        "brand":          BRAND,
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

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, market, age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Arm's Reach (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    products = [p for p in products if p]
    print(f"После фильтрации: {len(products)}")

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

