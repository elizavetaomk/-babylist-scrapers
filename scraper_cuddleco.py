from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.cuddleco.co.uk"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "CuddleCo"
BRAND_DEFAULT = "CuddleCo"

# CuddleCo is a Shopify store (Awin merchant, confirmed 2026-09-29 — profile
# id 23372). Mostly its own nursery-furniture brand, plus a Doona reseller
# range (own "Car Seats"/"Doona Accessories" product_type buckets — the same
# Doona units already scraped directly from doona.shop, kept here anyway for
# price comparison potential) and two smaller resold brands, Mother&Baby
# (feeding/support pillows) and Childhome (high chairs). Deliberately skips
# Toys, Decor (mirrors/storage baskets) and generic accessories (stroller
# liners, carrier capes, clothes hangers) — same "no cheap accessories, keep
# the high-ticket comparable categories" rule used across every other
# scraper.
FURNITURE_TYPE_SUBCATEGORY = {
    "wardrobes": "Wardrobes",
    "triple wardrobe": "Wardrobes",
    "cot bed": "Cribs & Cots",
    "grand cot bed": "Cribs & Cots",
    "mini cot bed": "Cribs & Cots",
    "cribs": "Cribs & Cots",
    "3 drawer dresser and changer": "Changing Tables & Dressers",
    "6 drawer dresser and changer": "Changing Tables & Dressers",
    "changing table": "Changing Tables & Dressers",
    "nursing chairs": "Nursing Chairs",
    "foot stool": "Nursing Chairs",
    "nursing chair & foot stool": "Nursing Chairs",
    "cuddle chair & foot stool": "Nursing Chairs",
    "cuddle chair": "Nursing Chairs",
    "kids chair": "Nursing Chairs",
    "tables": "Tables & Chairs",
    "wall shelves": "Storage & Shelving",
    "standing shelves": "Storage & Shelving",
    "storage box": "Storage & Shelving",
    "storage unit": "Storage & Shelving",
    "clothes stand": "Storage & Shelving",
    "single bed": "Toddler Beds",
    "toddler bed": "Toddler Beds",
    "moses basket": "Moses Baskets",
}


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "complete your purchase", "free delivery", "free shipping",
    "cuddleco.co.uk", "cuddleco.com",
]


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
        f"You are writing product descriptions for a UK baby product comparison website.\n\n"
        f"Product: {name}\n"
        f"Category: {category}\n"
        f"Original text from the retailer: {raw_description}\n\n"
        f"Write a factual, neutral product description (2-3 sentences) that:\n"
        f"- Describes what the product is and its key features\n"
        f"- Does NOT mention the store, buying, shopping, or prices\n"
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


def fetch_existing_descriptions():
    """The raw body_html scraped fresh each night can look like marketing
    copy even when the DB already holds a good AI-generated description
    for the same product from a previous run — without this check that
    description gets thrown away and regenerated for no reason. Found
    2026-10-06 alongside the same issue on scraper_pramworld.py."""
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute("SELECT external_id, description FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing = dict(cur.fetchall())
    cur.close()
    conn.close()
    return existing


def enrich_descriptions(products):
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY не задан — пропускаем генерацию описаний.")
        return products

    existing = fetch_existing_descriptions()
    needs_gen = []
    reused = 0
    for p in products:
        if not is_marketing_copy(p.get("description", "")):
            continue
        old = existing.get(p["external_id"])
        if old and not is_marketing_copy(old):
            p["description"] = old
            reused += 1
            continue
        needs_gen.append(p)
    if reused:
        print(f"Переиспользовано {reused} уже хороших описаний из базы (без обращения к Claude).")

    if not needs_gen:
        print("Все описания выглядят нормально, генерация не нужна.")
        return products
    print(f"Генерируем описания для {len(needs_gen)} товаров...")
    # Same fail-fast fix as scraper_pramworld.py (2026-10-29): an invalid
    # ANTHROPIC_API_KEY fails identically on every single call, so there's
    # no point burning time retrying the dead credential on every
    # remaining product — stop at the first auth failure instead.
    import anthropic
    for i, p in enumerate(needs_gen, 1):
        try:
            p["description"] = generate_description(
                p.get("name", ""), p.get("description", ""), p.get("category", ""),
            )
        except anthropic.AuthenticationError as e:
            print(f"  ANTHROPIC_API_KEY недействителен ({e}) — прекращаем генерацию.")
            break
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        if i % 10 == 0:
            print(f"  {i}/{len(needs_gen)}...")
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


def type_tags(p):
    return [
        t.split(":", 1)[1].strip()
        for t in (p.get("tags") or [])
        if t.startswith("Type:")
    ]


def collection_tags(p):
    return [
        t.split(":", 1)[1].strip()
        for t in (p.get("tags") or [])
        if t.startswith("Collection:")
    ]


COLLECTION_SUBCATEGORY = {
    "Storage": "Storage & Shelving",
    "Bookcases&Shelving": "Storage & Shelving",
    "Dressers": "Changing Tables & Dressers",
    "Beds": "Toddler Beds",
}


def classify(p):
    """Returns (category, subcategory) or None to skip the product entirely."""
    product_type = p.get("product_type", "")
    vendor = (p.get("vendor") or "").strip()
    title_lower = (p.get("title") or "").lower()

    if product_type == "Furniture Sets":
        return ("Kids Furniture", "Bundle")

    if product_type == "Furniture Singles":
        for t in type_tags(p):
            sub = FURNITURE_TYPE_SUBCATEGORY.get(t.lower())
            if sub:
                return ("Kids Furniture", sub)
        for c in collection_tags(p):
            sub = COLLECTION_SUBCATEGORY.get(c)
            if sub:
                return ("Kids Furniture", sub)
        return ("Kids Furniture", None)

    if product_type == "Mattresses":
        return ("Kids Furniture", "Crib Bedding")

    if product_type == "Car Seats":
        # Doona units resold here — same product line already scraped
        # directly from doona.shop, kept for price comparison. Leave
        # subcategory unset: retag_car_seat_strollers.py (runs centrally
        # after all scrapers) tags genuine standalone Doona units as
        # "Car Seat Strollers" — no need to duplicate that logic here.
        return ("Car Seats", None)

    if product_type == "Doona Accessories":
        # Real ISOFIX bases (price-comparable standalone purchases) get
        # their own subcategory; raincovers/bags/footmuffs/sunshades etc.
        # are dropped entirely — same split as scraper_pramworld.py's
        # /car-seats/accessories/ (found 2026-10-08).
        if "isofix base" in title_lower or "iso-fix base" in title_lower:
            return ("Car Seats", "Base")
        return None

    if product_type == "Trikes":
        return ("Outdoor & Active", "Bikes & Trikes")

    if product_type == "Changing Mats":
        return ("Bathtime & Changing", "Changing Mats")

    if product_type == "Other":
        if vendor == "Mother&Baby" and "pillow" in title_lower:
            return ("Nursing & Feeding", "Nursing Pillows")
        if vendor == "Childhome" and "high chair" in title_lower:
            return ("High Chairs", None)
        return None

    # Toys, Decor, empty product_type — skip.
    return None


# Car Seats: same extraction added to scraper_pramworld.py 2026-10-07 — run
# against the raw retailer text at scrape time (before any AI rewrite in
# enrich_descriptions() might drop it), not the stored description, so
# this stays accurate even if the text gets replaced later.
CAR_SEAT_GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'\b(\d{2,3})\s*(?:to|-|\u2013)\s*(\d{2,3})\s*cm\b', re.IGNORECASE)
CAR_SEAT_WEIGHT_RE = re.compile(r'(?:up to|max\.?|maximum)\s*(\d{1,2})\s*kg', re.IGNORECASE)


def extract_car_seat_specs(text):
    if not text:
        return None, None, None
    is_isize = bool(CAR_SEAT_ISIZE_RE.search(text))
    is_isofix = bool(CAR_SEAT_ISOFIX_RE.search(text))
    group_match = CAR_SEAT_GROUP_RE.search(text)
    if group_match:
        seat_group = f"Group {group_match.group(1)}"
    else:
        height_match = CAR_SEAT_HEIGHT_RE.search(text)
        weight_match = CAR_SEAT_WEIGHT_RE.search(text)
        parts = []
        if height_match:
            parts.append(f"{height_match.group(1)}-{height_match.group(2)}cm")
        if weight_match:
            parts.append(f"up to {weight_match.group(1)}kg")
        seat_group = ", ".join(parts) if parts else None
    if seat_group is None and not is_isofix and not is_isize:
        return None, None, None
    return seat_group, is_isofix, is_isize


# Age (months) — applies across every category, not just Car Seats, so it's
# deliberately not gated the way extract_car_seat_specs() is. Kept narrow
# (requires "from", a "+", or parentheses around the number) so it never
# matches an unrelated "12 months warranty"/"2 year guarantee" mention.
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_MONTHS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*months?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*years?\)', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
# "5 years+"/"10 months+" — the + sits after the unit word here, not
# after the number the way AGE_PLUS_MONTHS_RE/AGE_PLUS_YEARS_RE above
# expect ("5+ years"). Found 2026-10-20 checking Play & Development/
# Outdoor & Active coverage: toy and scooter listings consistently use
# this word order ("ideal companion for children aged 5 years+").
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
    result = classify(p)
    if result is None:
        return None
    category, subcategory = result

    title = p.get("title", "")
    handle = p.get("handle", "")
    vendor = (p.get("vendor") or "").strip() or BRAND_DEFAULT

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
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    images = p.get("images", [])
    image_urls = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    seat_group, is_isofix, is_isize = extract_car_seat_specs(f"{title} {description}") if category == "Car Seats" else (None, None, None)
    age_min_months = extract_age_min_months(f"{title} {description}")
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    return {
        "external_id":      f"cuddleco-{handle}",
        "name":             title[:250],
        "brand":            vendor[:100],
        "source_store":     SOURCE_STORE,
        "image_url":        image_urls[0] if image_urls else "",
        "images":           image_urls[:10],
        "image_hover_url":  image_urls[1] if len(image_urls) > 1 else None,
        "product_url":      f"{STORE_URL}/products/{handle}",
        "category_url":     f"{STORE_URL}/collections/all",
        "last_seen_at":     datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":         category,
        "subcategory":      subcategory,
        "discount_type":    discount_type,
        "price_current":    price_current,
        "price_original":   price_original,
        "currency":         "GBP",
        "availability":     availability,
        "in_stock":         in_stock,
        "description":      description,
        "age_min_months": age_min_months,
        "seat_group":     seat_group,
        "is_isofix":      is_isofix,
        "is_isize":       is_isize,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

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
    else:
        cur.execute("DELETE FROM products WHERE source_store = %s", (SOURCE_STORE,))
    print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description,
                seat_group, is_isofix, is_isize, age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s,
                %(seat_group)s, %(is_isofix)s, %(is_isize)s, %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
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
    print("Парсим CuddleCo")
    print("=" * 50)

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    skipped = 0
    for p in raw_products:
        processed = process_product(p)
        if processed:
            products.append(processed)
        else:
            skipped += 1

    print(f"После фильтрации: {len(products)} товаров (пропущено: {skipped})")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
