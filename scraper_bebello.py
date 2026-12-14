from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://bebello.club"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Bebello"
BRAND_DEFAULT = "Bebello"

# Bebello is a single-brand Shopify store selling one product line: a 4-in-1 baby
# bottle washer / steriliser / dryer plus its consumables (descaler / detergent
# tablets). Everything sits under Nursing & Feeding.
CATEGORY = "Nursing & Feeding"

# Handles to skip entirely:
#  - bebello-washer-rent: a monthly rental subscription (vendor "baboodle"), not a
#    one-off purchase — its £28/month "price" would sit misleadingly next to the
#    £299 outright-purchase washer, which is the same physical product.
SKIP_HANDLES = {"bebello-washer-rent"}

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
    "keep an eye out", "early access", "bebello.club",
]


def resize_shopify_image(url):
    """Requests a smaller rendition from Shopify's CDN instead of the full-size
    original — product cards only ever display these at a few hundred px wide,
    but the raw CDN URL can be 300-800KB+ per image."""
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def clean_html(html):
    """Strip tags but keep the structure the frontend's own formatter looks
    for (product-details.html's formatDescriptionHtml): bullet points as
    "\\n• ..." lines and paragraph breaks as blank lines — collapsing
    everything to one flat space-joined string loses list/paragraph
    structure the source HTML actually had."""
    if not html:
        return ""
    text = html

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


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    return any(phrase in text.lower() for phrase in MARKETING_PHRASES)


def generate_description(name, raw_description, category):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = (
        f"You are writing product descriptions for a UK baby feeding products "
        f"comparison website.\n\n"
        f"Product: {name}\n"
        f"Category: {category}\n"
        f"Original text from the retailer: {raw_description}\n\n"
        f"Write a factual, neutral product description (2-3 sentences) that:\n"
        f"- Describes what the product is and its key features\n"
        f"- Does NOT mention the store, buying, shopping, or prices\n"
        f"- Does NOT use 'coming soon' / launch teaser language\n"
        f"- Is useful for a parent comparing products\n"
        f"- Is written in British English\n\n"
        f"Return ONLY the description text, nothing else."
    )
    message = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text.strip()


def enrich_descriptions(products):
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY не задан — пропускаем генерацию описаний.")
        return products
    needs_gen = [p for p in products if is_marketing_copy(p.get("description", ""))]
    if not needs_gen:
        print("Все описания выглядят нормально, генерация не нужна.")
        return products
    print(f"Генерируем описания для {len(needs_gen)} товаров...")
    for i, p in enumerate(needs_gen, 1):
        try:
            p["description"] = generate_description(
                p.get("name", ""), p.get("description", ""), p.get("category", ""),
            )
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        time.sleep(0.3)
    print("Генерация описаний завершена.")
    return products


def get_all_products():
    products = []
    page = 1
    while True:
        for attempt in range(5):
            r = requests.get(
                f"{PRODUCTS_API}?limit=250&page={page}",
                headers=HEADERS,
                timeout=30,
            )
            if r.status_code == 429:
                wait = 30 * (attempt + 1)
                print(f"  Rate limit (429), ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception("Rate limit не снялся после 5 попыток")
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        # Termination relies solely on "if not batch: break" above now —
        # NOT "if len(batch) < limit: break". Shopify's page count can
        # legitimately come up one or two short of the requested limit on a
        # page that still isn't the last one (found 2026-10-20: Natural Baby
        # Shower and Samuel Johnston both returned exactly 249 on page 1,
        # one short of the 250 limit, while page 2 had 250 more — the old
        # check stopped there and the delete-logic then wiped out ~97% of
        # each store's real, still-live catalogue as "no longer valid").
        page += 1
        time.sleep(1)
    return products


def map_subcategory(product_type, tags):
    pt = (product_type or "").lower()
    tags_l = " ".join(tags or []).lower()
    if "washer" in pt or "steriliser" in pt or "sterilizer" in pt:
        return "Sterilisers"
    if "descaler" in tags_l or "detergent" in tags_l or "descaler" in pt:
        return "Cleaning & Descaling"
    return (product_type or "").strip() or None


DIM3_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)
DIM2_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)


def extract_dimensions_cm(text):
    if not text:
        return None
    m = DIM3_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} x {m.group(3)} cm"
    m = DIM2_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} cm"
    return None


MATERIAL_NEGATION_RE = re.compile(r'\b(no|not|non[- ]|without|free\s+from|free\s+of|avoid(?:ing|s)?|excludes?|0\s*%|zero)\s*$', re.IGNORECASE)

MATERIAL_PATTERNS = [
    ('Organic Cotton', re.compile(r'\borganic\s+cotton\b', re.IGNORECASE)),
    ('Faux Leather', re.compile(r'\bfaux\s+leather\b', re.IGNORECASE)),
    ('Stainless Steel', re.compile(r'\bstainless\s+steel\b', re.IGNORECASE)),
    ('Leather', re.compile(r'\bleather\b', re.IGNORECASE)),
    ('Bamboo', re.compile(r'\bbamboo\b', re.IGNORECASE)),
    ('Terry Cotton', re.compile(r'\bterry\s+cotton\b', re.IGNORECASE)),
    ('Muslin', re.compile(r'\bmuslin\b', re.IGNORECASE)),
    ('Corduroy', re.compile(r'\bcorduroy\b', re.IGNORECASE)),
    ('Velvet', re.compile(r'\bvelvet\b', re.IGNORECASE)),
    ('Fleece', re.compile(r'\bfleece\b', re.IGNORECASE)),
    ('Canvas', re.compile(r'\bcanvas\b', re.IGNORECASE)),
    ('Linen', re.compile(r'\blinen\b', re.IGNORECASE)),
    ('Jersey Cotton', re.compile(r'\bjersey\s+cotton\b', re.IGNORECASE)),
    ('Wool', re.compile(r'\bwool\b', re.IGNORECASE)),
    ('Cotton', re.compile(r'\bcotton\b', re.IGNORECASE)),
    ('Silicone', re.compile(r'\bsilicone\b', re.IGNORECASE)),
    ('Wood', re.compile(r'\bwood(?:en)?\b', re.IGNORECASE)),
    ('Plush', re.compile(r'\bplush\b', re.IGNORECASE)),
    ('Polyester', re.compile(r'\bpolyester\b', re.IGNORECASE)),
    ('Plastic', re.compile(r'\bplastic\b', re.IGNORECASE)),
]


def extract_material(text):
    if not text:
        return None
    for label, pattern in MATERIAL_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        start = max(0, m.start() - 25)
        preceding = text[start:m.start()]
        if MATERIAL_NEGATION_RE.search(preceding):
            continue
        after = text[m.end():m.end() + 10]
        if re.match(r'^[\s-]*free\b', after, re.IGNORECASE):
            continue
        if label == 'Wool' and re.search(r'cotton\s+$', text[max(0, m.start() - 8):m.start()], re.IGNORECASE):
            continue
        return label
    return None


def process_product(p):
    title = p.get("title", "")
    handle = p.get("handle", "")
    if handle in SKIP_HANDLES:
        return None

    vendor = p.get("vendor", "") or BRAND_DEFAULT
    # The store's own vendor field is "Bebello.club" — normalise to the clean brand.
    if vendor.lower().replace(".", "").replace(" ", "") == "bebelloclub":
        vendor = BRAND_DEFAULT
    product_type = (p.get("product_type") or "").strip()
    tags = p.get("tags", [])

    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = len(available_variants) > 0
    availability = "in_stock" if in_stock else "out_of_stock"

    source_variants = available_variants if available_variants else variants
    prices = [float(v["price"]) for v in source_variants if v.get("price")]
    price_current = f"£{min(prices):.2f}" if prices else None
    if not price_current:
        return None

    compare_prices = [
        float(v["compare_at_price"])
        for v in source_variants
        if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)
    ]
    price_original = f"£{max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = (
        "sale"
        if price_original and max(compare_prices) > min(prices)
        else "none"
    )

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    return {
        "external_id":    f"bebello-{handle}",
        "name":           title[:250],
        "brand":          vendor[:100],
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
        "category_url":   f"{STORE_URL}/collections/all",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       CATEGORY,
        "subcategory":    map_subcategory(product_type, tags),
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "GBP",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "age_min_months": None,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def is_url_alive(url):
    """Shopify products.json can list products whose pages 404. HEAD always
    returns 200 on Shopify (quirk), so validate with GET."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if r.url.rstrip("/") != url.rstrip("/") and "/products/" not in r.url:
            return False  # redirected away from the product page
        return r.status_code == 200
    except Exception:
        return False


def filter_dead_urls(products):
    alive, dead = [], []
    for p in products:
        if is_url_alive(p["product_url"]):
            alive.append(p)
        else:
            dead.append(p["name"])
        time.sleep(0.3)
    if dead:
        print(f"Пропущено {len(dead)} товаров с недоступным URL:")
        for name in dead:
            print(f"  - {name}")
    return alive


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    in_stock_list = filter_dead_urls(in_stock_list)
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
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, image_hover_url, age_min_months,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s, %(age_min_months)s,
                %(dimensions_cm)s, %(material)s, NOW()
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
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                age_min_months  = EXCLUDED.age_min_months,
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
    print("Парсим Bebello")
    print("=" * 50)

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    for p in raw_products:
        processed = process_product(p)
        if processed:
            products.append(processed)

    print(f"После фильтрации: {len(products)} товаров")
    for p in products:
        flag = "in_stock" if p["availability"] == "in_stock" else "out_of_stock"
        print(f"  [{flag}] {p['name']} — {p['price_current']} "
              f"({p['subcategory'] or 'без подкатегории'})")

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
