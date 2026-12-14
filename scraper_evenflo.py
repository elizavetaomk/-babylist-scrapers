"""Evenflo (US) — scraped directly from evenflo.com's public Shopify
storefront API (/products.json), same approach as scraper_babytrend.py.
No Awin feed access (not on the earlier candidate shortlist — found
independently; see project_babylist_us_expansion memory).

Writes to the shared `products` table with market='US' (same safety
pattern: DELETE/upsert scoped to `source_store = 'Evenflo' AND
market = 'US'`).

Major mainstream US brand — strollers, car seats, travel systems, high
chairs, playards. Also sells baby-proofing gear (gates, latches, corner
guards) and Rollplay-branded ride-on toys under the same storefront, both
excluded (out of this catalogue's scope, same "deprioritize
non-core/low-ticket" call as every other scraper here).

A handful of real products ship with an empty product_type (a rotating
convertible car seat, a booster seat, one "Outlet" item with literally
no category tag at all) — caught via a tags fallback, then a last-resort
title check for "car seat" specifically for the one item tags don't help
with either. "Stroller Wagon" and "bundle" tags appear on some products
whose product_type is still the plain "Stroller"/"Travel System" — the
subcategory refiner checks tags, not just product_type, for exactly that
reason (same class of gap found auditing scraper_babytrend.py).
"""

from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://evenflo.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Evenflo"
BRAND_DEFAULT = "Evenflo"
MARKET = "US"

PRODUCT_TYPE_MAP = {
    "Travel System":          ("Pushchairs", "Bundle"),
    "Car Seat Stroller Combos": ("Pushchairs", "Bundle"),
    "Stroller Wagon":         ("Pushchairs", "Stroller Wagon"),
    "Stroller":               ("Pushchairs", None),
    "Convertible Car Seat":   ("Car Seats", None),
    "Infant Car Seat":        ("Car Seats", None),
    "Booster Seat":           ("Car Seats", None),
    "All-In-One Car Seat":    ("Car Seats", None),
    "Car Seat":               ("Car Seats", None),
    "High Chair":             ("High Chairs", None),
    "Booster Chair":          ("High Chairs", None),
    # "Kids Furniture"/"Bassinets", not "Travel Cots" — these are
    # stationary bedside/co-sleeping or nursery-centre pieces, not
    # compact travel cots the way the UK catalogue uses that category
    # (matches UK's own SnuzPod/Next2Me convention, filed under Kids
    # Furniture) — matched 2026-10-26.
    "Bassinet":               ("Kids Furniture", "Bassinets"),
    "Playard & Bassinet":     ("Kids Furniture", "Bassinets"),
}


def detect_category(product_type, tags, title):
    if product_type in PRODUCT_TYPE_MAP:
        return PRODUCT_TYPE_MAP[product_type]
    if product_type:
        # A known type not in the map (Car Seat Accessories, Baby
        # Proofing, Baby Gate, Baby Carrier, Baby Activity Center, etc.)
        # — trust the exclusion.
        return None, None

    tags_lower = {t.lower() for t in tags}
    if any("car seat" in t for t in tags_lower):
        return "Car Seats", None
    if "car seat" in title.lower():
        return "Car Seats", None
    return None, None


def refine_pushchair_subcategory(product_type, tags):
    tags_lower = {t.lower() for t in tags}
    if "stroller wagon" in tags_lower:
        return "Stroller Wagon"
    if product_type == "Stroller" and "bundle" in tags_lower:
        return "Bundle"
    return None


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
                print(f"  Rate limit (429), ждём {wait}с...")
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


# Pushchair feature extraction — ported from scraper_silvercross.py /
# scraper_babytrend.py (same regex set, proven safe there).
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


def extract_pushchair_flags(text, category):
    if not text or category != "Pushchairs":
        return None, None, None, None
    is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


# Age (months) — same general-purpose regex block as every other scraper's
# extract_age_min_months() (see project memory on age_min_months coverage).
# Applied across every category here, not just Car Seats — a fallback
# below for whatever extract_car_seat_specs() further down doesn't already
# resolve from its own narrower lb/"at least N years old" phrasing.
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


# Car Seats: this store states capacity in lb/inches, not the UK's
# Group/kg system, scattered across per-mode phrases in the description
# ("rear-facing (4-50 lb, 17-48 in. tall), forward-facing (30-65 lb,
# 35-49 in. tall)..."). Deliberately restricted to explicit "X-Y lb"
# RANGES rather than every lone "X lb" in the text — a standalone number
# risks picking up an unrelated figure (a price, a SKU-ish digit) that
# happens to be followed by "lb" by coincidence, while a written range is
# unambiguously a capacity figure. Verified against the full 28-product
# catalogue (2026-10-26): every listing yielded at least one match, with
# no contamination from non-capacity numbers.
CAR_SEAT_WEIGHT_RANGE_RE = re.compile(r'(\d{1,3}(?:\.\d+)?)\s*(?:to|-)\s*(\d{1,3}(?:\.\d+)?)\s*lbs?\b', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'(\d{2,3}(?:\.\d+)?)\s*in(?!\w)\.?', re.IGNORECASE)
# "From birth"/"newborn" takes priority over an "at least N years old"
# match even when both appear — an all-in-one seat's overall minimum is
# birth even if one later clause describes a booster sub-mode's own,
# older minimum (e.g. "From birth to ten-years-old... booster mode for
# children at least 4 years old"). Checked against the full 28-product
# catalogue (2026-10-26): 5/28 state an age this way.
CAR_SEAT_AGE_FROM_BIRTH_RE = re.compile(r'\bfrom birth\b|\bnewborns?\b', re.IGNORECASE)
CAR_SEAT_AGE_YEARS_OLD_RE = re.compile(r'at least\s*(\d{1,2})\s*years?\s*old', re.IGNORECASE)


def extract_car_seat_specs(text, category):
    if not text or category != "Car Seats":
        return None, None
    weights = set()
    for m in CAR_SEAT_WEIGHT_RANGE_RE.finditer(text):
        weights.add(float(m.group(1)))
        weights.add(float(m.group(2)))
    seat_group = None
    if weights:
        heights = [float(h) for h in CAR_SEAT_HEIGHT_RE.findall(text)]

        def fmt(n):
            return str(int(n)) if n == int(n) else str(n)

        seat_group = f"{fmt(min(weights))}-{fmt(max(weights))} lb"
        if heights:
            seat_group += f', up to {fmt(max(heights))}"'

    if CAR_SEAT_AGE_FROM_BIRTH_RE.search(text):
        age_min_months = 0
    else:
        age_match = CAR_SEAT_AGE_YEARS_OLD_RE.search(text)
        age_min_months = int(age_match.group(1)) * 12 if age_match else None

    return seat_group, age_min_months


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
    tags = p.get("tags", []) or []
    title = p.get("title", "")

    category, subcategory = detect_category(product_type, tags, title)
    if category is None:
        return None
    if category == "Pushchairs":
        refined = refine_pushchair_subcategory(product_type, tags)
        if refined:
            subcategory = refined
        elif subcategory is None:
            # Matches the UK catalogue's own convention (backfilled
            # 2026-10-26): a Pushchairs-category item with no Bundle/
            # Stroller Wagon signal is a plain single stroller, not
            # "uncategorised" — leaving it null just makes it invisible
            # to the Pushchairs subcategory filter.
            subcategory = "Single Pushchairs"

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
    all_images = [resize_shopify_image(img["src"]) for img in images[:10] if img.get("src")]

    description = clean_html(p.get("body_html", ""))

    search_text = f"{title} {description}"
    is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(search_text, category)
    seat_group, car_seat_age_min_months = extract_car_seat_specs(search_text, category)
    age_min_months = car_seat_age_min_months if car_seat_age_min_months is not None else extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id":    f"evenflo-{handle}",
        "name":           title[:250],
        # A handful of SKUs ship with "Evenflo® Company, Inc" as the raw
        # Shopify vendor string instead of plain "Evenflo" — same product,
        # same brand, just a corporate-registration variant of the name
        # that silently split the brand grouping in two. Catalogue is
        # 100% Evenflo's own products, so the default is always correct.
        "brand":          BRAND_DEFAULT,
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
        "market":         MARKET,
        "is_from_birth":  is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "seat_group":     seat_group,
        "age_min_months": age_min_months,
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
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, seat_group, age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, %(seat_group)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
                is_from_birth   = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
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
    print("Скрапим Evenflo US (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации: {len(products)}")
    print(f"Исключено (baby-proofing/gates/toys/accessories/вне охвата): {excluded}")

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
