"""UPPAbaby (US) — scraped directly from uppababy.com's Shopware Store API
(back.uppababy.com/store-api/), not Shopify/WooCommerce like every other
scraper in this repo. Found via the site's own embedded window.__NUXT__
config, which includes a public storefront access token (sw-access-key) —
same class of discovery as finding a brand's awin cookie param in its page
source, just for a different purpose. No Awin feed access (not on the
earlier candidate shortlist — a much bigger, better-known brand found
independently; see project_babylist_us_expansion memory for status).

Writes to the shared `products` table with market='US' (same safety
pattern as every other US scraper: DELETE/upsert scoped to
`source_store = 'UPPAbaby' AND market = 'US'`).

By far the richest product data of any scraper in this repo: Shopware's
customFields carry structured label_heading_N/label_value_N pairs
("Age"/"From birth", "Weight"/"4 lbs - 30 lbs", "Height"/'Max 32"') on
every single product — no live-page fetch or regex-on-marketing-copy
needed at all (contrast scraper_babytrend.py's car seats, which needed
both). age_min_months is parsed from the Age label; seat_group for Car
Seats is built directly from the Weight/Height labels.

Each catalogue "product" here is a configurable parent with many colour-
variant children — the parent's own available/stock fields are always
False/0 (it's not itself purchasable, a colour is), so in-stock and price
are both resolved from the cheapest *available* child instead, same
min-across-variants convention as scraper_babytrend.py/
scraper_dadadababy.py use for Shopify variants.
"""

from datetime import datetime, timezone
import re
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://uppababy.com"
API_URL = "https://back.uppababy.com/store-api/product-listing"
SW_ACCESS_KEY = "SWSCATR5VFG1C3EWUKJ2TLFOZQ"

HEADERS = {
    "sw-access-key": SW_ACCESS_KEY,
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0",
}

DB_URL = os.environ.get("DB_URL", "")

SOURCE_STORE = "UPPAbaby"
BRAND_DEFAULT = "UPPAbaby"
MARKET = "US"

# Category IDs from the site's own /category tree (fetched once via the
# Store API — these are stable Shopware entity ids, not slugs, so they
# don't need re-discovering unless UPPAbaby restructures their catalogue).
# Each maps straight onto an existing category in our schema except
# Strollers, whose subcategory gets refined per-product below (double vs
# plain) same as every other Pushchairs-selling scraper.
CATEGORY_MAP = {
    "0191ea9e25757aecb347a4678e62f8ec": "Pushchairs",    # Strollers
    "0191eaa92c707968becff2567ae27d71": "Car Seats",      # Car Seats
    # "Kids Furniture", not "Travel Cots" — the Remi is a stationary
    # bedside bassinet, not a compact travel cot the way the UK catalogue
    # uses that category — matched 2026-10-26.
    "0191fb3f377a760e8b5996475a387aae": "Kids Furniture",  # At-Home > Playard
    "0191fb3f52437623af23bc19fa9cf312": "High Chairs",    # At-Home > High Chair
}

DOUBLE_RE = re.compile(r"\b(duo|double|twin|tandem)\b", re.IGNORECASE)


def resize_media_url(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600"


def clean_html(html):
    """Same bullet/paragraph-preserving strip used by every other scraper
    in this repo — ported for consistency, not because this store's
    description HTML needed anything special beyond that."""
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


def fetch_category_products(category_id):
    body = {
        "limit": 100,
        "associations": {
            "media": {"associations": {"media": {}}},
            "children": {"limit": 50},
        },
    }
    r = requests.post(f"{API_URL}/{category_id}", headers=HEADERS, json=body, timeout=30)
    r.raise_for_status()
    return r.json().get("elements", [])


# label_value_1 is always "Age" when present, in plain English prose —
# same shape as a normal product description's age mention, so the
# existing UK-style regex set still applies, just against a much
# cleaner, pre-isolated string instead of free marketing text.
AGE_BIRTH_RE = re.compile(r"\bfrom\s+birth\b|\bbirth\s+to\b|\bnewborns?\b", re.IGNORECASE)
# A dash-separated range ("6 - 10 years") only has "years" once, at the
# end — the plain \d+\s+years? pattern below would grab the 10 (the
# number actually adjacent to the unit), i.e. the wrong (maximum) end of
# the range. Checked this is the only range shape across the live
# catalogue (found via Alta V2's "Approximately 6 - 10 years" — every
# other range phrases each side with its own unit, e.g. "4 months to 3
# years", which the plain patterns already resolve correctly to the
# first/minimum figure), but it's checked before the plain patterns on
# principle regardless.
# "to" also needs to be accepted as a range separator, not just the dash —
# "aged 6 to 36 months" (single shared unit at the end, same shape as the
# dash case above) was falling through to AGE_FROM_MONTHS_RE and grabbing
# the 36 (the max) instead of the 6 (the min). Found 2026-10-30 alongside
# the same "aged X to Y <unit>" gap fixed across the other scrapers.
AGE_RANGE_YEARS_RE = re.compile(r"\b(\d{1,2})\s*(?:[-–]|to)\s*\d{1,2}\s+years?\b", re.IGNORECASE)
AGE_RANGE_MONTHS_RE = re.compile(r"\b(\d{1,2})\s*(?:[-–]|to)\s*\d{1,2}\s+months?\b", re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r"\b(\d{1,2})\s+months?\b", re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r"\b(\d{1,2})\s+years?\b", re.IGNORECASE)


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


def extract_age_min_months(age_label_value):
    if not age_label_value:
        return None
    t = age_label_value.lower()
    if AGE_BIRTH_RE.search(t):
        return 0
    m = AGE_RANGE_MONTHS_RE.search(t)
    if m:
        return int(m.group(1))
    m = AGE_RANGE_YEARS_RE.search(t)
    if m:
        return int(m.group(1)) * 12
    m = AGE_FROM_MONTHS_RE.search(t)
    if m:
        return int(m.group(1))
    m = AGE_FROM_YEARS_RE.search(t)
    if m:
        return int(m.group(1)) * 12
    return None


# Pushchair feature extraction — ported from scraper_silvercross.py /
# scraper_babytrend.py (same regex set, proven safe there). is_from_birth
# is deliberately NOT reused here — this store already derives it more
# precisely from age_min_months below, which beats a text-keyword guess.
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE
)
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE
)


def extract_pushchair_flags(text):
    if not text:
        return None, None, None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_one_hand_fold, is_travel_system, is_cabin_approved


def process_product(p, category):
    cf = p.get("translated", {}).get("customFields") or {}
    name = p.get("translated", {}).get("name") or p.get("name") or ""
    if not name:
        return None

    children = p.get("children") or []
    available_children = [c for c in children if c.get("available")]
    source_children = available_children if available_children else children
    prices = [
        c["calculatedPrice"]["unitPrice"]
        for c in source_children
        if c.get("calculatedPrice") and c["calculatedPrice"].get("unitPrice")
    ]
    if not prices:
        # No variants (or none priced) — fall back to the parent's own
        # price, still skipped below if it's zero (the "build a bundle"
        # configurator entries have no direct price at any level).
        parent_price = (p.get("calculatedPrice") or {}).get("unitPrice")
        if parent_price:
            prices = [parent_price]
    if not prices or min(prices) <= 0:
        return None
    price_current = f"${min(prices):.2f}"

    list_prices = [
        c["calculatedPrice"]["listPrice"]["price"]
        for c in source_children
        if c.get("calculatedPrice") and c["calculatedPrice"].get("listPrice")
    ]
    price_original = f"${max(list_prices):.2f}" if list_prices and max(list_prices) > min(prices) else None
    discount_type = "sale" if price_original else "none"

    in_stock = len(available_children) > 0
    availability = "in_stock" if in_stock else "out_of_stock"

    images = []
    for m in p.get("media") or []:
        media = m.get("media") or {}
        url = media.get("url")
        if url:
            images.append(resize_media_url(url))
    images = images[:10]
    cover = ((p.get("cover") or {}).get("media") or {}).get("url")
    image_url = resize_media_url(cover) if cover else (images[0] if images else "")
    image_hover_url = images[1] if len(images) > 1 else None

    description = clean_html(p.get("translated", {}).get("description") or "")
    slug = cf.get("concatenated_slug_seo") or (p.get("productNumber") or "").lower().replace(" ", "-")

    # label_heading_N/label_value_N aren't fixed-position (High Chairs
    # only use slot 1 for Age; Playard uses 1=Age, 2=Height, no Weight;
    # Strollers/Car Seats use all three) — read whichever slot actually
    # says "Age"/"Weight"/"Height" rather than assuming a position.
    labels = {}
    for i in (1, 2, 3):
        heading = (cf.get(f"label_heading_{i}") or "").strip().lower()
        value = (cf.get(f"label_value_{i}") or "").strip()
        if heading and value:
            labels[heading] = value

    age_min_months = extract_age_min_months(labels.get("age"))

    seat_group = None
    if category == "Car Seats":
        parts = [labels[k] for k in ("weight", "height") if k in labels]
        seat_group = ", ".join(parts) if parts else None

    subcategory = "Bassinets" if category == "Kids Furniture" else None
    is_from_birth = None
    is_one_hand_fold = is_travel_system = is_cabin_approved = None
    if category == "Pushchairs":
        if "bundle" in name.lower():
            subcategory = "Bundle"
        elif DOUBLE_RE.search(name):
            subcategory = "Double Pushchairs"
        else:
            # Matches the UK catalogue's own convention (backfilled
            # 2026-10-26): a Pushchairs-category item with no
            # double/bundle/etc. signal is a plain single stroller, not
            # "uncategorised" — leaving it null just makes it invisible
            # to the Pushchairs subcategory filter.
            subcategory = "Single Pushchairs"
        is_from_birth = (age_min_months == 0) or None
        is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(f"{name} {description}")

    dimensions_cm = extract_dimensions_cm(f"{name} {description}")
    material = extract_material(f"{name} {description}")

    return {
        "external_id":    f"uppababy-{slug}",
        "name":           name[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         images,
        "image_hover_url": image_hover_url,
        "product_url":    f"{STORE_URL}/{slug}",
        "category_url":   f"{STORE_URL}/{slug.split('/')[0]}" if "/" in slug else STORE_URL,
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
        "market":         MARKET,
        "age_min_months": age_min_months,
        "seat_group":     seat_group,
        "is_from_birth":  is_from_birth,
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
                age_min_months, seat_group, is_from_birth,
                is_one_hand_fold, is_travel_system, is_cabin_approved,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(age_min_months)s, %(seat_group)s, %(is_from_birth)s,
                %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s,
                %(dimensions_cm)s, %(material)s, NOW()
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
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_from_birth   = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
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
    print("Скрапим UPPAbaby US (Shopware Store API)")
    print("=" * 50)

    all_products = []
    for category_id, category in CATEGORY_MAP.items():
        raw = fetch_category_products(category_id)
        print(f"  {category}: {len(raw)} товаров из API")
        for p in raw:
            processed = process_product(p, category)
            if processed:
                all_products.append(processed)

    print(f"После фильтрации (убраны $0/configurator-записи): {len(all_products)}")

    by_cat = {}
    for p in all_products:
        key = (p["category"], p["subcategory"])
        by_cat.setdefault(key, 0)
        by_cat[key] += 1
    for cat, cnt in sorted(by_cat.items(), key=lambda x: -x[1]):
        print(f"  {cat}: {cnt}")

    save_to_supabase(all_products)
    print("Готово!")


if __name__ == "__main__":
    main()
