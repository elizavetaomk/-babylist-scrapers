"""Joolz US — scraped directly from joolz.com's live site. Found via the
Awin US advertiser directory (2026-11-13, "Joolz US" / advertiserId
81553) — no feed access granted for US-market Awin programmes yet, so
this is a direct scrape, same as the rest of this repo's US stores.

Not a Shopify storefront (no /products.json) — joolz.com runs on
Salesforce Commerce Cloud/Demandware (confirmed via the `dwsid` session
cookie and the SFCC-style robots.txt disallow list: /*Product-Show*,
/*product-detail* etc.). No public product feed or sitemap was found
(root sitemap.xml 404s), so product discovery is the US strollers
category page itself (https://www.joolz.com/us/en/strollers) — each
product tile carries a `data-pid` and a stable `/us/en/strollers/{pid}.html`
link. Only this one category page is scraped, not /us/en/bundles — that
page's "bundles" are the same stroller models paired with accessories,
which would just duplicate what's already listed here under a second URL.

Each product page embeds full schema.org Product JSON-LD (price,
currency, availability, dimensions in inches, description, color) inside
a `@graph` array alongside unrelated WebSite/Organization schema blocks —
parsed by scanning @graph for `@type: Product`, not a naive single-regex
grab, since the page has 3 separate <script type="application/ld+json">
blocks and only one holds the per-product data.

Colour-variant pages, not separate models: 3 of this category's 7 pids
(440200-M, 440270, 440272 as of 2026-11-13) all return the identical name
("Joolz Aer² lightweight stroller") and price ($549) — same stroller,
different colourway, each with its own pid/page (same pattern already
seen on Amazon's Jovikids listings). Deduped by (name, price) before
saving, same approach as scraper_amazon_sellersprogramme.py's main() —
keeps the first page seen per duplicate group, so the catalogue doesn't
show the same stroller three times.

Writes to the shared `products` table with market='US'.
"""

from datetime import datetime, timezone
import json
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.joolz.com"
CATEGORY_URL = f"{STORE_URL}/us/en/strollers"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"}

SOURCE_STORE = "Joolz US"
BRAND = "Joolz"
MARKET = "US"

PRODUCT_HREF_RE = re.compile(r'href="(/us/en/strollers/([^"/]+)\.html)"')


def get_category_pids():
    r = requests.get(CATEGORY_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    seen = {}
    for href, pid in PRODUCT_HREF_RE.findall(r.text):
        seen[pid] = href
    return seen


def fetch_product(pid, href):
    url = f"{STORE_URL}{href}"
    for attempt in range(5):
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 429:
            wait = 20 * (attempt + 1)
            print(f"  {pid}: rate limit (429), ждём {wait}с...")
            time.sleep(wait)
            continue
        r.raise_for_status()
        break
    else:
        print(f"  {pid}: rate limit не снялся, пропускаем")
        return None, url

    for raw in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', r.text, re.DOTALL):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        graph = data.get("@graph") if isinstance(data, dict) else None
        if not graph:
            continue
        for item in graph:
            if item.get("@type") == "Product":
                return item, url
    return None, url


# Same "bundle" check as scraper_kaos.py — only one model on this category
# page is a named collaboration bundle ("Joolz Aer2 x Wildride Boho
# bundle"), everything else is a plain single stroller.
DOUBLE_RE = re.compile(r'\b(double|tandem|twin)\b', re.IGNORECASE)


def refine_pushchair_subcategory(name):
    n = name.lower()
    if "bundle" in n:
        return "Bundle"
    if DOUBLE_RE.search(n):
        return "Double Pushchairs"
    return "Single Pushchairs"


# Same shared pattern set as scraper_mima.py/scraper_mockingbird.py.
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


def extract_pushchair_flags(text):
    is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
AGE_AGED_MONTHS_RE = re.compile(r'\baged\s+(\d{1,3})\s*months?\b', re.IGNORECASE)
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
        (AGE_FROM_MONTHS_RE, 1), (AGE_PLUS_MONTHS_RE, 1), (AGE_AGED_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PLUS_YEARS_RE, 12), (AGE_AGED_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    return None


# cm-only, same as every other scraper in this repo — Joolz's own
# height/width/depth fields are in inches, which this deliberately does
# not convert (matches scraper_summerinfant.py/babytrend.py/joovy.py: none
# of them convert inches either, dimensions_cm just stays null for an
# inches-only spec rather than silently relabelling a converted unit as
# the original one).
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
    ('Faux Leather', re.compile(r'\bfaux\s+leather\b', re.IGNORECASE)),
    ('Leather', re.compile(r'\bleather\b', re.IGNORECASE)),
    ('Aluminum', re.compile(r'\baluminu?m\b', re.IGNORECASE)),
    ('Mesh', re.compile(r'\bmesh\b', re.IGNORECASE)),
    ('Canvas', re.compile(r'\bcanvas\b', re.IGNORECASE)),
    ('Cotton', re.compile(r'\bcotton\b', re.IGNORECASE)),
    ('Wood', re.compile(r'\bwood(?:en)?\b', re.IGNORECASE)),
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
        return label
    return None


def process_pid(pid, href):
    item, url = fetch_product(pid, href)
    if not item:
        return None

    name = (item.get("name") or "").strip()
    if not name:
        return None

    offers = item.get("offers") or {}
    price = offers.get("price")
    if price is None:
        return None
    price_current = f"${float(price):.2f}"

    in_stock = str(offers.get("availability", "")).endswith("InStock")
    availability = "in_stock" if in_stock else "out_of_stock"

    description = (item.get("description") or "").strip()
    image_url = item.get("image") or ""
    if isinstance(image_url, list):
        image_url = image_url[0] if image_url else ""

    search_text = f"{name} {description}"
    is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(search_text)
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id":    f"joolzus-{pid}",
        "name":           name[:250],
        "brand":          BRAND,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         [image_url] if image_url else [],
        "image_hover_url": None,
        "product_url":    url,
        "category_url":   CATEGORY_URL,
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       "Pushchairs",
        "subcategory":    refine_pushchair_subcategory(name),
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "USD",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description[:2000],
        "market":         MARKET,
        "is_from_birth":  is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "age_min_months": age_min_months,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
        # used only for the (name, price) dedup pass in main(), stripped
        # before saving
        "_dedup_key": (name, price_current),
    }


def save_to_supabase(products):
    for p in products:
        p.pop("_dedup_key", None)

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
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
    print("Скрапим Joolz US (live category + product pages)")
    print("=" * 50)

    pids = get_category_pids()
    print(f"Найдено pid на странице категории: {len(pids)}")

    products = []
    for pid, href in pids.items():
        p = process_pid(pid, href)
        if p:
            products.append(p)
            print(f"  {pid}: OK ({p['name']}, {p['price_current']})")
        else:
            print(f"  {pid}: пропущен")
        time.sleep(2)

    # Colour-variant pages collapse to one row per (name, price) — see
    # module docstring.
    seen_keys = set()
    deduped = []
    for p in products:
        key = p["_dedup_key"]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(p)
    print(f"После дедупликации по (название, цена): {len(deduped)} из {len(products)}")

    save_to_supabase(deduped)
    print("Готово!")


if __name__ == "__main__":
    main()
