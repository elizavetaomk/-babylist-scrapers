"""Chicco USA — scraped directly from chiccousa.com's Salesforce Commerce
Cloud (Demandware/SFRA) storefront. A completely different platform (and
completely separate storefront/catalogue) from the existing UK
scraper_chicco.py, which targets chicco.co.uk running on Shopblocks — same
global brand, two unrelated regional e-commerce stacks.

No products.json-style bulk API exists on SFCC the way it does on
Shopify/WooCommerce/Shopware. Instead this hits the storefront's own
category AJAX endpoint directly —
`/on/demandware.store/Sites-Chicco-Site/default/Search-UpdateGrid?cgid={id}`
— the exact same request the live category page fires to render its
product grid, found by loading a category page and reading its
`data-querystring="cgid=..."` attribute. Each returned product tile embeds
a clean structured JSON blob (`window._gdl.push({...})`, a GA4-style
analytics event) with name/price/category/subcategory already split out —
far easier and more reliable to parse than the surrounding HTML tile
markup itself.

Writes to the shared `products` table with market='US' (same safety
pattern: DELETE/upsert scoped to `source_store = 'Chicco US' AND
market = 'US'`).

Description comes from a second fetch per product (its own PDP, using
`og:description` — same field the UK scraper falls back to, though that
one prefers JSON-LD when present; this site's product pages don't embed
a JSON-LD Product block, so og:description is the only clean single-value
source here). Deliberately NOT attempting age/seat_group extraction here:
the UK scraper's "from birth"/"X months" phrasing doesn't appear on these
pages at all — US Chicco product pages state everything as plain US
weight/height numbers scattered across differently-labelled spec rows per
seat mode (e.g. "Rear-Facing Harness 4-40 lbs.", "Forward-Facing Harness
26.5-65 lbs", in varying phrasing per product), not a single clean
labelled value the way scraper_uppababy.py's customFields or
scraper_babytrend.py's "Technical Details" panel are — reliably parsing
that would need more dedicated regex work than this first pass covers.
"""

from datetime import datetime, timezone
import re
import json
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.chiccousa.com"
GRID_URL = f"{STORE_URL}/on/demandware.store/Sites-Chicco-Site/default/Search-UpdateGrid"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Chicco US"
BRAND_DEFAULT = "Chicco"
MARKET = "US"

# cgid values found by loading each live category page and reading its own
# data-querystring="cgid=..." attribute — not guessable from the URL slug
# (e.g. /shop-our-products/high-chairs-and-boosters/ is actually
# cgid=gear_highchairs_and_hook-ons).
CATEGORY_IDS = {
    "gear_strollers": "Pushchairs",
    "gear_car_seats": "Car Seats",
    "gear_highchairs_and_hook-ons": "High Chairs",
}

# item_category3 from the embedded analytics JSON — only the values worth
# a distinct subcategory map onto our schema; everything else (Rotating,
# All-In-One, Hook Ons & Travel Seats — no UK equivalent split for these)
# stays None, same as most UK car seats/high chairs already do.
SUBCATEGORY_MAP = {
    "Jogging": "Jogging Strollers",
    "Double": "Double Pushchairs",
    # A frame stroller for snapping an infant car seat onto — no seat of
    # its own, same product type as Baby Trend's Snap-N-Go line.
    "Frame": "Bundle",
}


def fetch_category_products(cgid):
    r = requests.get(GRID_URL, params={"cgid": cgid, "start": 0, "sz": 100}, headers=HEADERS, timeout=30)
    r.raise_for_status()
    html = r.text
    chunks = re.split(r'(?=<div class="product" data-pid="\d+">)', html)
    products = []
    for chunk in chunks:
        m_gdl = re.search(r"window\._gdl\.push\((\{.*?\})\);", chunk)
        if not m_gdl:
            continue
        try:
            data = json.loads(m_gdl.group(1)).get("d", {})
        except ValueError:
            continue
        # Each tile ships two <img src="...">: the primary photo, then a
        # second "tile-image-alt" photo the site's own CSS already uses
        # for its hover-swap — free hover image, no extra per-product
        # fetch needed.
        m_imgs = re.findall(r'src="(https://www\.chiccousa\.com/dw/image/v2/[^"]+)"', chunk)
        m_url = re.search(r'class="link" href="([^"]+)"', chunk)
        products.append({
            "gdl": data,
            "image_url": m_imgs[0] if m_imgs else "",
            "image_hover_url": m_imgs[1] if len(m_imgs) > 1 else None,
            "product_path": m_url.group(1) if m_url else "",
        })
    return products


def process_product(item, category):
    data = item["gdl"]
    # "Accessories" items (e.g. a replacement door cover, a car seat
    # protector) share the same category grid as real products — the
    # analytics block's own item_category2 is "Accessories" for these,
    # distinct from the real category name every genuine product carries.
    if data.get("item_category2") == "Accessories":
        return None

    name = data.get("item_name", "")
    if not name:
        return None

    price = data.get("price")
    if not price:
        return None
    price_current = f"${float(price):.2f}"

    variant = data.get("item_variant", "")
    if not variant or not item["product_path"]:
        return None

    subcategory = SUBCATEGORY_MAP.get(data.get("item_category3"))
    if category == "Pushchairs" and subcategory is None:
        # Matches the UK catalogue's own convention (backfilled
        # 2026-10-26): a Pushchairs-category item with no Jogging/Double/
        # Frame signal is a plain single stroller, not "uncategorised" —
        # leaving it null just makes it invisible to the Pushchairs
        # subcategory filter.
        subcategory = "Single Pushchairs"

    return {
        "external_id":    f"chiccousa-{variant}",
        "name":           name[:250],
        "brand":          data.get("item_brand") or BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      item["image_url"],
        "images":         [item["image_url"]] if item["image_url"] else [],
        "image_hover_url": item["image_hover_url"],
        "product_url":    f"{STORE_URL}{item['product_path']}",
        "category_url":   f"{STORE_URL}/shop-our-products/",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "USD",
        # The category grid only ever lists purchasable products on this
        # platform (no "unavailable" tile class, no strike-through/sale
        # price markers seen anywhere in a full-catalogue check) — every
        # returned tile is treated as in stock.
        "availability":   "in_stock",
        "in_stock":       True,
        "description":    "",
        "market":         MARKET,
        "is_from_birth":  None,
        "is_one_hand_fold": None,
        "is_travel_system": None,
        "is_cabin_approved": None,
        "seat_group":     None,
        "age_min_months": None,
        "dimensions_cm":  None,
        "material":       None,
    }


def fetch_page(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return ""
    except requests.RequestException:
        return ""
    return r.text


def extract_description(page_html):
    m = re.search(r'<meta property="og:description"[^>]*content="([^"]*)"', page_html)
    if not m:
        return ""
    text = m.group(1)
    return (
        text.replace("&amp;", "&").replace("&#39;", "'")
        .replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">")
    ).strip()


# Car Seats: this platform's own og:description is pure marketing copy
# with zero weight/height numbers (verified — 0/8 sampled products had
# any). The real capacity figures live further down the same page in
# plain prose ("...rear-facing (4-40 lbs.) or forward-facing (26.5-65
# lbs.)...") and a spec table. Deliberately restricted to explicit
# "X-Y lbs" RANGES, not every lone "X lbs" on the page — the page also
# prints "Assembled Product Weight: 31.25 lbs." and "Carton Ship Weight:
# 43 lbs." (the SEAT's own shipping weight, not the child's capacity),
# and those only ever appear as single numbers, never as part of a
# written range, so requiring a range is what keeps them out without
# needing to detect and exclude that phrasing specifically. Height is
# similarly restricted to the "up to X"" phrasing actually used on these
# pages, not a bare number-followed-by-quote-mark, since the raw HTML
# itself is full of unrelated width="480"-style quoted attribute values
# that a looser pattern would happily match.
CAR_SEAT_WEIGHT_RANGE_RE = re.compile(r'(\d{1,3}(?:\.\d+)?)\s*(?:to|-)\s*(\d{1,3}(?:\.\d+)?)\s*lbs?\b', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'up to\s*(\d{1,3}(?:\.\d+)?)\s*(?:&quot;|")', re.IGNORECASE)
# "From birth"/"newborn" takes priority over an "at least N years old"
# match even when both appear — an all-in-one seat's overall minimum is
# birth even if one later clause describes a booster sub-mode's own,
# older minimum. Not every product states an age this way at all (a
# plain booster's spec table may only ever give weight/height) — in that
# case this correctly returns None rather than guessing from weight.
CAR_SEAT_AGE_FROM_BIRTH_RE = re.compile(r'\bfrom birth\b|\bnewborns?\b', re.IGNORECASE)
CAR_SEAT_AGE_YEARS_OLD_RE = re.compile(r'at least\s*(\d{1,2})\s*years?\s*old', re.IGNORECASE)


def extract_car_seat_specs(page_html, category):
    if not page_html or category != "Car Seats":
        return None, None
    text = re.sub(r'<script[^>]*>.*?</script>', ' ', page_html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<style[^>]*>.*?</style>', ' ', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text)

    weights = set()
    for m in CAR_SEAT_WEIGHT_RANGE_RE.finditer(text):
        weights.add(float(m.group(1)))
        weights.add(float(m.group(2)))
    seat_group = None
    if weights:
        heights = [float(m.group(1)) for m in CAR_SEAT_HEIGHT_RE.finditer(text)]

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


# Pushchair feature extraction — ported from scraper_silvercross.py /
# scraper_babytrend.py (same regex set, proven safe there). Only runs
# once the real description has been fetched (this platform's grid tile
# carries no description at all), so it lives in enrich_descriptions()
# below, not process_product().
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
# Applied across every category here, not just Car Seats — a fallback in
# enrich_descriptions() below for whatever extract_car_seat_specs() above
# doesn't already resolve from its own narrower lb/"at least N years old"
# phrasing.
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


def enrich_descriptions(products):
    print(f"Докачиваем описания для {len(products)} товаров...")
    for i, p in enumerate(products, 1):
        page_html = fetch_page(p["product_url"])
        p["description"] = extract_description(page_html)
        search_text = f"{p['name']} {p['description']}"
        (p["is_from_birth"], p["is_one_hand_fold"],
         p["is_travel_system"], p["is_cabin_approved"]) = extract_pushchair_flags(search_text, p["category"])
        p["seat_group"], car_seat_age_min_months = extract_car_seat_specs(page_html, p["category"])
        p["age_min_months"] = car_seat_age_min_months if car_seat_age_min_months is not None else extract_age_min_months(search_text)
        p["dimensions_cm"] = extract_dimensions_cm(search_text)
        p["material"] = extract_material(search_text)
        if i % 20 == 0:
            print(f"  {i}/{len(products)}...")
        time.sleep(0.4)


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
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, seat_group, age_min_months,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, %(seat_group)s, %(age_min_months)s,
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
    print("Скрапим Chicco US (Salesforce Commerce Cloud)")
    print("=" * 50)

    all_products = []
    for cgid, category in CATEGORY_IDS.items():
        raw = fetch_category_products(cgid)
        print(f"  {category}: {len(raw)} товаров из грида")
        for item in raw:
            processed = process_product(item, category)
            if processed:
                all_products.append(processed)
        time.sleep(1)

    print(f"После фильтрации (убраны Accessories): {len(all_products)}")

    by_cat = {}
    for p in all_products:
        key = (p["category"], p["subcategory"])
        by_cat.setdefault(key, 0)
        by_cat[key] += 1
    for cat, cnt in sorted(by_cat.items(), key=lambda x: -x[1]):
        print(f"  {cat}: {cnt}")

    enrich_descriptions(all_products)
    save_to_supabase(all_products)
    print("Готово!")


if __name__ == "__main__":
    main()
