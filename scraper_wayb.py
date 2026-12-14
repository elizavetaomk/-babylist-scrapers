"""WAYB (US) — scraped directly from wayb.com's public Shopify storefront
API (/products.json), same approach as scraper_babytrend.py/
scraper_dadadababy.py. No Awin feed access yet (advertiser id 112996
exists but unapplied — see project_babylist_us_expansion memory).

Writes to the shared `products` table with market='US' (same safety
pattern: DELETE/upsert scoped to `source_store = 'WAYB' AND
market = 'US'`).

Tiny, single-product-line catalogue (WAYB makes exactly one car seat,
the Pico, sold as 7 different bundle/pack configurations) but genuinely
high-ticket ($499-$1497) — a premium ultra-portable/travel car seat,
a product type not otherwise represented in the catalogue. Everything
else on the site (bags, standalone accessories, gift cards) is excluded,
same scope-narrowing call as every other scraper here.

No seat_group: checked both products.json and a live product page's full
text for weight/height figures (same "check the live page too" standing
rule as scraper_babytrend.py) and found nothing at all — not even in
prose form. WAYB's site genuinely doesn't publish capacity specs anywhere
in scrapable text (likely an image/infographic instead), so seat_group is
left null rather than guessed from general knowledge of the product that
isn't actually sourced from the site.

age_min_months now runs the same general-purpose extract_age_min_months()
every other scraper here has, for catalogue-wide consistency — added
2026-10-30 despite the same manual check above finding no "from birth"/
"X months"/"X years" phrasing on this site either, so this will likely
keep resolving to None for WAYB specifically. Kept anyway rather than
skipped: a future product description (or a new SKU) stating age in this
site's own prose would otherwise silently go unparsed.

wayb.com Cloudflare-rate-limits aggressively (429 with a 60s
Retry-After) under repeated/rapid requests — get_all_products() below
respects that header rather than guessing a wait time.
"""

from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://wayb.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "WAYB"
BRAND_DEFAULT = "WAYB"
MARKET = "US"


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


# Age (months) — same general-purpose regex block as every other scraper's
# extract_age_min_months() (see project memory on age_min_months coverage).
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bage\s*suitability:?\s*(?:birth|newborn)\b|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_SUITABILITY_MONTHS_RE = re.compile(r'age\s*suitability:?\s*(\d{1,2})\s*months?', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_MONTHS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*months?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*years?\)', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
AGE_AGED_MONTHS_RANGE_RE = re.compile(r'\baged\s+(\d{1,3})\s*(?:-|to)\s*\d{1,3}\s*months?\b', re.IGNORECASE)
AGE_AGED_YEARS_RANGE_RE = re.compile(r'\baged\s+(\d{1,2})\s*(?:-|to)\s*\d{1,2}\s*years?\b', re.IGNORECASE)
AGE_AGED_MONTHS_RE = re.compile(r'\baged\s+(\d{1,3})\s*months?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)
AGE_AGED_YEARS_RE = re.compile(r'\baged\s+(\d{1,2})\s*years?\b', re.IGNORECASE)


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
        (AGE_SUITABILITY_MONTHS_RE, 1),
        (AGE_FROM_MONTHS_RE, 1), (AGE_PAREN_MONTHS_RANGE_RE, 1), (AGE_PAREN_MONTHS_RE, 1),
        (AGE_PLUS_MONTHS_RE, 1),
        (AGE_AGED_MONTHS_RANGE_RE, 1), (AGE_AGED_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PAREN_YEARS_RANGE_RE, 12), (AGE_PAREN_YEARS_RE, 12),
        (AGE_PLUS_YEARS_RE, 12),
        (AGE_AGED_YEARS_RANGE_RE, 12), (AGE_AGED_YEARS_RE, 12),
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


def get_all_products():
    products = []
    page = 1
    while True:
        for attempt in range(6):
            r = requests.get(
                f"{PRODUCTS_API}?limit=250&page={page}",
                headers=HEADERS,
                timeout=30,
            )
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 30 * (attempt + 1)))
                print(f"  Rate limit (429), ждём {wait}с (Retry-After)...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception("Rate limit не снялся после 6 попыток")
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        page += 1
        time.sleep(2)
    return products


FAA_RE = re.compile(r'\bFAA[\s-]?approved\b|\bFAA[\s-]?certified\b|\bcabin[\s-]?approved\b', re.IGNORECASE)
LATCH_RE = re.compile(r'\bLATCH\b|lower anchors|isofix', re.IGNORECASE)
SEAT_WEIGHT_LBS_RE = re.compile(
    r'\bweigh(?:s|ing)?\s+(?:just\s+|only\s+)?(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)\b'
    r'|\bat\s+just\s+(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)\b'
    r'|(\d+(?:\.\d+)?)\s*[\-–]?(?:lbs?|pounds?)\s+(?:travel\s+)?car\s+seat\b'
    r'|(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)\.\s+(?:travel|car\b)',
    re.IGNORECASE,
)
_CAPACITY_GUARD_RE = re.compile(r'up\s+to|max(?:imum)?|weight\s+limit|support|capac|child|kid', re.IGNORECASE)

def _extract_seat_weight_kg(text):
    for m in SEAT_WEIGHT_LBS_RE.finditer(text):
        before = text[max(0, m.start() - 25):m.start()]
        if _CAPACITY_GUARD_RE.search(before):
            continue
        lbs = float(next(g for g in m.groups() if g is not None))
        return round(lbs * 0.453592, 3)
    return None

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
    product_type = p.get("product_type", "")
    if not product_type.startswith("Car Seats"):
        return None

    title = p.get("title", "")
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

    compare_prices = [
        float(v["compare_at_price"])
        for v in source_variants
        if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)
    ]
    price_original = f"${max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    # Capped at 10 — this product's own images array runs 40-81 entries
    # (every colour variant's full photo set all bundled into one
    # product), far more than any card/gallery here actually shows.
    all_images = [resize_shopify_image(img["src"]) for img in images[:10] if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    tags_str = " ".join(p.get("tags") or [])
    search_text = f"{title} {description} {tags_str}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)
    is_cabin_approved = True if FAA_RE.search(search_text) else None
    is_isofix = True if LATCH_RE.search(search_text) else None
    weight_kg = _extract_seat_weight_kg(search_text)

    return {
        "external_id":    f"wayb-{handle}",
        "name":           title[:250],
        "brand":          p.get("vendor") or BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images,
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
        "category_url":   f"{STORE_URL}/collections/car-seats",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       "Car Seats",
        "subcategory":    None,
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "USD",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "market":         MARKET,
        "age_min_months": age_min_months,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
        "is_cabin_approved": is_cabin_approved,
        "is_isofix":      is_isofix,
        "weight_kg":      weight_kg,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["availability"] == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    # Safety guard: if no in_stock products found but DB has records, skip deletion
    if len(in_stock_list) == 0:
        conn = psycopg2.connect(DB_URL)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s AND market = %s", (SOURCE_STORE, MARKET))
        existing = cur.fetchone()[0]
        cur.close(); conn.close()
        if existing > 0:
            print(f"ВНИМАНИЕ: 0 товаров в наличии, но в БД {existing} записей {SOURCE_STORE}. "
                  "Похоже на временный сток-аут — пропускаем удаление, чтобы не стереть каталог.")
            return

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND market = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, MARKET, valid_ids),
        )
    else:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND market = %s",
            (SOURCE_STORE, MARKET),
        )
    print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, market, age_min_months, dimensions_cm, material,
                is_cabin_approved, is_isofix, weight_kg, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s,
                %(is_cabin_approved)s, %(is_isofix)s, %(weight_kg)s, NOW()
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
                is_cabin_approved = EXCLUDED.is_cabin_approved,
                is_isofix       = EXCLUDED.is_isofix,
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим WAYB US (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации (Portable Car Seats only): {len(products)}")
    print(f"Исключено (bags/accessories/gift card/вне охвата): {excluded}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
