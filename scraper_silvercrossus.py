"""Silver Cross US — scraped directly from silvercrossus.com's public
WooCommerce Store API (/wp-json/wc/store/v1/products), not via Awin.

No Awin feed access yet (program applied to but not approved/connected as of
2026-10-21 — see project_babylist_us_expansion memory) — this scrapes the
live site's own public product API instead, same as any UK store scraper in
this repo. Produces plain (non-affiliate) deep links for now; wire in an
awinmid once the Awin program is actually approved.

Writes to the shared `products` table with `market='US'` (column added
2026-10-21 specifically to make this safe — every row this scraper touches
is tagged, and `DELETE`/upsert below are scoped to
`source_store = 'Silver Cross US' AND market = 'US'` so this can never
collide with or delete UK rows). Frontend-side market filtering
(catalog.html etc. only showing the active market) is separate work, not
yet wired as of this scraper's creation — see project_babylist_us_expansion
memory for status.

WooCommerce Store API notes:
- `/wp-json/wc/store/v1/products?per_page=100&page=N` is public, no API key
  needed, paginated via X-WP-TotalPages response header.
- `prices.price` is in minor units (cents) — divide by
  10 ** prices.currency_minor_unit to get the real decimal amount.
- Every product on this site is WooCommerce type="variable" (has colour/
  size variants) but the base product listing's own `prices` already
  reflects one representative (lowest) variant price — good enough for a
  catalogue card; per-variant pricing isn't pulled here.
- `categories` is noisy — alongside real category tags ("Strollers", "High
  Chairs", "Bassinet", "Travel Cribs") every product also carries marketing
  taxonomy ("im Looking For", "Sale", "Collection", seasonal tags) and a
  per-product-line "X Accessories" tag. CATEGORY_PRIORITY below picks the
  first real match in a fixed priority order rather than trusting category
  order from the API.
"""

from datetime import datetime, timezone
import os
import re
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://silvercrossus.com"
API_URL = f"{STORE_URL}/wp-json/wc/store/v1/products"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

DB_URL = os.environ.get("DB_URL", "")

SOURCE_STORE = "Silver Cross US"
BRAND_DEFAULT = "Silver Cross"
MARKET = "US"

# Checked in this order; first match wins. Real product-type categories
# first, generic/marketing tags ("Accessories", "Sale", "im Looking For",
# "Collection", seasonal) deliberately excluded from this list so they
# never override a genuine category match.
CATEGORY_PRIORITY = [
    ("High Chairs", "High Chairs", None),
    # "Kids Furniture"/"Bassinets", not "Travel Cots" — Sleep & Go is a
    # stationary bedside/co-sleeping bassinet in practice, not a compact
    # travel cot the way the UK catalogue uses that category (matches
    # UK's own SnuzPod/Next2Me convention, filed under Kids Furniture) —
    # changed 2026-10-26, overriding the note this comment used to make
    # about "Travel Cots" being the dominant UK convention for this tag.
    ("Travel Cribs", "Kids Furniture", "Bassinets"),
    ("Bassinet", "Pushchairs", "Carrycots"),
    ("Stroller and Bassinet Bundle", "Pushchairs", "Bundle"),
    ("Strollers", "Pushchairs", None),
    ("Reef Stroller", "Pushchairs", None),
    ("Wave Stroller", "Pushchairs", None),
    ("Jet Stroller", "Pushchairs", None),
]


# Pushchair feature extraction — ported verbatim from scraper_silvercross.py
# (the UK scraper already has this for the same product line; this store
# never got it since it was written separately). Drives catalog.html's
# "Suitable from birth / Travel system compatible / One-hand fold / Cabin
# approved" Pushchairs filters — without this, these US listings (several
# of which are explicitly "Compact"/"Travel" strollers) never matched any
# of those filters even though the product copy states it.
PUSHCHAIR_FROM_BIRTH_RE = re.compile(
    r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*(?:lie\s*flat|recline)',
    re.IGNORECASE
)
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE
)
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE
)
PUSHCHAIR_ACCESSORY_SUBCATS = {"Carrycots", "Footmuffs"}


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


def extract_pushchair_flags(text, subcategory):
    if not text or subcategory in PUSHCHAIR_ACCESSORY_SUBCATS:
        return None, None, None, None
    is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


# Age (months) — same regex set as scraper_silvercross.py, kept narrow
# (requires "from", a "+", or parentheses around the number) so it never
# matches an unrelated "12 months warranty" mention.
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bage\s*suitability:?\s*(?:birth|newborn)\b|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_MONTHS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*months?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*years?\)', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
# "suitable for children aged 3-12 years" / "aged 6 to 36 months" / "aged 4
# years" — none of the patterns above catch bare "aged X[-Y] <unit>" with no
# "from", no parentheses, no "+" (found 2026-10-30 on a Cybex Solution X
# i-Fix: age_min_months stayed null despite the description stating this
# plainly). Range variants checked first so e.g. "aged 3-12 years" takes the
# lower bound rather than the single-age pattern matching some other number.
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


def map_category(categories):
    names = {c["name"] for c in categories}
    for tag, category, subcategory in CATEGORY_PRIORITY:
        if tag in names:
            return category, subcategory
    # Falls through for pure-accessory listings (rain covers, organisers,
    # cup holders etc. tagged only "X Accessories") — out of scope for now,
    # same call as KAOS's accessory exclusion.
    return None, None


def fetch_all_products():
    products = []
    page = 1
    while True:
        r = requests.get(API_URL, headers=HEADERS, params={"per_page": 100, "page": page}, timeout=30)
        if r.status_code != 200:
            break
        batch = r.json()
        if not batch:
            break
        products.extend(batch)
        total_pages = int(r.headers.get("X-WP-TotalPages", "1"))
        print(f"  Страница {page}/{total_pages}: {len(batch)} товаров")
        if page >= total_pages:
            break
        page += 1
    return products


def process_product(p):
    # "Bassinet Stand for Wave / Reef / Breez / Cove Strollers" is a
    # display-stand accessory, but it's tagged with both an accessory
    # category AND a model-line tag ("Reef Stroller"/"Wave Stroller") that
    # CATEGORY_PRIORITY treats as "this is the real stroller" — found
    # 2026-10-23 auditing the live catalogue, it was the one product that
    # slipped through into Pushchairs as a result. Its sibling "Wave
    # Bassinet Stand" only carries accessory tags and is correctly
    # excluded already; this is the one inconsistently-tagged exception.
    if "stand" in p.get("name", "").lower() and "bassinet" in p.get("name", "").lower():
        return None

    category, subcategory = map_category(p.get("categories", []))
    if category is None:
        return None
    # "Jet Double Stroller Accessory Bundle" has no WooCommerce category
    # tag that says "double" (only "Jet Stroller"/"Strollers"/"Sale"/
    # "Travel Essentials") — same gap as Baby Trend's title-based double
    # detection, applied here since there's no structured signal to use
    # instead. Doesn't override an existing subcategory (e.g. Carrycots).
    if category == "Pushchairs" and subcategory is None and "double" in p.get("name", "").lower():
        subcategory = "Double Pushchairs"

    minor = p.get("prices", {}).get("currency_minor_unit", 2)
    price_raw = p.get("prices", {}).get("price")
    if not price_raw:
        return None
    price_current = f"${int(price_raw) / (10 ** minor):.2f}"

    sale_raw = p.get("prices", {}).get("sale_price")
    regular_raw = p.get("prices", {}).get("regular_price")
    price_original = None
    discount_type = "none"
    if p.get("on_sale") and sale_raw and regular_raw and int(regular_raw) > int(sale_raw):
        price_original = f"${int(regular_raw) / (10 ** minor):.2f}"
        discount_type = "sale"

    images = [img["src"] for img in p.get("images", []) if img.get("src")]

    import html as html_module
    description = (p.get("short_description") or p.get("description") or "")
    description = re.sub(r"<[^>]+>", " ", description)
    description = html_module.unescape(description)
    description = re.sub(r"\s+", " ", description).strip()[:2000]

    name = html_module.unescape((p.get("name") or ""))

    availability = "in_stock" if p.get("is_in_stock") else "out_of_stock"

    age_text = f"{name} {description}"
    if category == "Pushchairs":
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(age_text, subcategory)
    else:
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = (None, None, None, None)
    age_min_months = extract_age_min_months(age_text)
    dimensions_cm = extract_dimensions_cm(age_text)
    material = extract_material(age_text)

    return {
        "external_id": f"silvercrossus-{p['slug']}",
        "name": name[:250],
        "brand": BRAND_DEFAULT,
        "source_store": SOURCE_STORE,
        "image_url": images[0] if images else "",
        "images": images[:10],
        "image_hover_url": images[1] if len(images) > 1 else None,
        "product_url": p.get("permalink") or "",
        "category_url": f"{STORE_URL}/category/strollers/",
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": category,
        "subcategory": subcategory,
        "discount_type": discount_type,
        "price_current": price_current,
        "price_original": price_original,
        "currency": "USD",
        "availability": availability,
        "in_stock": availability == "in_stock",
        "description": description,
        "market": MARKET,
        "age_min_months": age_min_months,
        "is_from_birth": is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["availability"] == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    # Scoped to source_store AND market — belt-and-braces against ever
    # touching a UK row, even though external_id's own "silvercrossus-"
    # prefix already makes collision with any UK store's ids essentially
    # impossible.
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
                availability, in_stock, description, market,
                age_min_months, is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved,
                dimensions_cm, material,
                updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(age_min_months)s, %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s,
                %(dimensions_cm)s, %(material)s,
                NOW()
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
                is_from_birth   = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("=" * 50)
    print("Скрапим Silver Cross US (WooCommerce Store API)")
    print("=" * 50)

    raw = fetch_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации (strollers/bassinets/travel cribs/high chairs): {len(products)}")
    print(f"Исключено (чистые аксессуары, вне охвата): {excluded}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
