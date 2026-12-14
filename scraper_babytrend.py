"""Baby Trend US — scraped directly from babytrend.com's public Shopify
storefront API (/products.json), same approach as scraper_silvercross.py
(the UK Silver Cross scraper) uses for its own Shopify-powered site. No
Awin feed access (not approved yet — see project_babylist_us_expansion
memory) — this scrapes the live site directly, same convention established
for Silver Cross US: real catalogue data now, affiliate wiring once/if
approved.

Writes to the shared `products` table with market='US' (same safety
pattern as scraper_silvercrossus.py: DELETE/upsert scoped to
`source_store = 'Baby Trend' AND market = 'US'`, so this can never touch
UK rows).

Covers Strollers, Car Seats, High Chairs and travel playards/cribs (same
category scope as Silver Cross US) — excludes Accessories, Activity
Centers, Walkers, Swings, Bouncers and Gates (toy/low-ticket categories,
same "deprioritize low-ticket" call as elsewhere in this repo).
"""

from datetime import datetime, timezone
import html as html_module
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://babytrend.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Baby Trend"
BRAND_DEFAULT = "Baby Trend"
MARKET = "US"


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


# product_type is a single flat string on this store's own products.json
# (not a list, unlike Silver Cross US's WooCommerce categories) — a plain
# dict lookup is enough, same style as scraper_silvercross.py's own
# PRODUCT_TYPE_MAP. This is only the *category* gate, not final — every
# Pushchairs match goes through refine_pushchair_subcategory() below,
# since product_type alone turned out to be too coarse (see that
# function's docstring for what it catches that this dict can't).
PRODUCT_TYPE_MAP = {
    # "Travel Cots" is the wrong category for these — a "Nursery Center
    # Playard" is a stationary multi-function nursery piece (bassinet +
    # changer + mobile), not a compact travel cot the way the UK
    # catalogue uses that category (fold-into-a-bag cots like
    # "Maxi-Cosi Merlin Travel Cot"). UK's own equivalent (SnuzPod,
    # Next2Me — bedside/co-sleeping furniture) lives under Kids
    # Furniture, not Travel Cots — matched here 2026-10-26.
    "Nursery Center Playard":        ("Kids Furniture", "Bassinets"),
    "High Chairs & Booster Seats":   ("High Chairs", None),
    "Booster Car Seat":              ("Car Seats", None),
    "Convertible Car Seat":          ("Car Seats", None),
    "Infant Car Seat":               ("Car Seats", None),
    "Jogging Stroller Travel System": ("Pushchairs", None),
    "Jogging Strollers":             ("Pushchairs", None),
    "Stroller Travel System":        ("Pushchairs", None),
    "Modular Stroller Travel System": ("Pushchairs", None),
    "Double Strollers":              ("Pushchairs", None),
    "Strollers":                     ("Pushchairs", None),
    "Baby Strollers":                ("Pushchairs", None),
    "Modular Strollers":             ("Pushchairs", None),
}


def detect_category(product_type, tags):
    """Falls back to the product's own tags when product_type is blank —
    found 2026-10-23 auditing the live catalogue: 2 real products
    ("Snap-N-Go Double Stroller", a Willow playard variant) ship with an
    empty product_type and were silently excluded entirely, even though
    their tags clearly say what they are. Checked every "Accessories"-
    typed product for the same tag overlap first — none exists, so this
    fallback only ever fires for genuinely untyped listings, not
    accessories that happen to share a tag with the real product line."""
    if product_type in PRODUCT_TYPE_MAP:
        return PRODUCT_TYPE_MAP[product_type]
    if product_type:
        return None, None
    tags_lower = {t.lower() for t in tags}
    if "nursery centers" in tags_lower or "playards" in tags_lower:
        return "Kids Furniture", "Bassinets"
    if "strollers" in tags_lower:
        return "Pushchairs", None
    return None, None


# Tags carry real subcategory signal that product_type alone misses
# entirely — found 2026-10-23 when the user flagged a "3-in-1 Stroller
# Wagon" sitting in plain Pushchairs with no subcategory. Baby Trend tags
# every stroller-wagon hybrid "Stroller Wagons" and every 3-wheel model
# "3 Wheel Standard Stroller"/"3 Wheel Standard Travel Systems", neither
# of which shows up in product_type (which just says "Strollers" for
# most of them). "Stroller Wagon" has no UK precedent (not a UK product
# category) so it's a new subcategory; "Three-Wheeled" reuses the
# existing one. Checked for tag/type overlaps against the full live
# catalogue before settling this order — Bundle (a full travel system,
# i.e. includes a car seat) and Jogging Strollers both take priority over
# Three-Wheeled when a product is tagged both, same as the UK catalogue
# already treats "Bundle" as the overriding signal once a listing
# includes a car seat; Stroller Wagon takes priority over everything,
# including Bundle, since the wagon form factor is the more informative
# thing to tell a shopper filtering the catalogue.
def refine_pushchair_subcategory(product_type, tags, title):
    tags_lower = {t.lower() for t in tags}
    title_lower = title.lower()

    # The Snap-N-Go line is a wheeled frame you snap an infant car seat
    # onto — no seat of its own, so "Double Pushchairs" (two kids sitting
    # side by side in built-in seats) is the wrong read of "Double" here;
    # it's two separate car-seat slots on one frame. No UK equivalent
    # subcategory exists (not a UK product type) — found 2026-10-23, user
    # flagged both the single and double variant as wrongly categorized.
    if any("snap-n-go" in t for t in tags_lower) or "snap-n-go" in title_lower:
        return "Bundle"
    if "stroller wagons" in tags_lower:
        return "Stroller Wagon"
    if (product_type in ("Jogging Strollers", "Jogging Stroller Travel System")
            or "jogger" in tags_lower or "joggers" in tags_lower or "jogger" in title_lower):
        return "Jogging Strollers"
    if product_type in ("Stroller Travel System", "Modular Stroller Travel System"):
        return "Bundle"
    if (product_type == "Double Strollers" or "double strollers" in tags_lower
            or "twins" in tags_lower or "double" in title_lower):
        return "Double Pushchairs"
    if "3 wheel standard stroller" in tags_lower or "3 wheel standard travel systems" in tags_lower:
        return "Three-Wheeled"
    return None


def clean_html(html):
    """Ported verbatim from scraper_silvercross.py — strips tags but keeps
    bullet points as "\\n• ..." and paragraph breaks, which
    product-details.html's formatDescriptionHtml looks for."""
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
        # Relies solely on "if not batch: break" — NOT a short-page check.
        # Found 2026-10-20 on two other Shopify stores in this repo that a
        # still-non-final page can legitimately come up short of `limit`.
        page += 1
        time.sleep(1)
    return products


# Car Seats — same text-mining as every other car-seat-selling scraper in
# this repo (ported verbatim from scraper_silvercross.py).
CAR_SEAT_GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'\b(\d{2,3})\s*(?:to|-|–)\s*(\d{2,3})\s*cm\b', re.IGNORECASE)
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


# Pushchair feature extraction — ported verbatim from scraper_silvercross.py.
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


def extract_pushchair_flags(text, subcategory):
    if not text or subcategory in PUSHCHAIR_ACCESSORY_SUBCATS:
        return None, None, None, None
    is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


# Age (months) — ported verbatim from scraper_silvercross.py.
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


# US car seats state capacity in lb/inches, not the UK's Group/kg system —
# extract_car_seat_specs() above (ported from the UK scrapers) correctly
# finds nothing for this store's copy, not because it's broken but because
# the underlying measurement convention is different. The real weight/
# height numbers do exist on the site — just not in products.json at all,
# only in a "Technical Details" spec list on the live product page (a
# Shopify rich-text metafield), found by comparing the API response
# against the live page directly. Fetches one page per Car Seats product
# (25 of them) to pull it.
CAR_SEAT_US_MIN_WEIGHT_RE = re.compile(r'minimum weight recommendation\D{0,15}?(\d+(?:\.\d+)?)\s*lb', re.IGNORECASE)
CAR_SEAT_US_MAX_WEIGHT_RE = re.compile(r'maximum weight recommendation\D{0,15}?(\d+(?:\.\d+)?)\s*lb', re.IGNORECASE)
CAR_SEAT_US_MAX_HEIGHT_RE = re.compile(r'maximum height recommendation\D{0,15}?(\d+(?:\.\d+)?)', re.IGNORECASE)
CAR_SEAT_US_ANY_WEIGHT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*lb', re.IGNORECASE)


def fetch_technical_details_text(product_url):
    """Pulls the plain text out of the "Technical Details" disclosure's
    <ul> on the live product page. Not present in products.json at all."""
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return ''
    except requests.RequestException:
        return ''
    html = r.text
    idx = html.find('Technical Details')
    if idx == -1:
        return ''
    # The heading and its <ul> sit close together in the page source — a
    # generous window avoids depending on exact DOM nesting depth.
    chunk = html[idx:idx + 6000]
    m = re.search(r'metafield-rich_text_field">(.*?)</ul>', chunk, re.IGNORECASE | re.DOTALL)
    if not m:
        return ''
    text = re.sub(r'<li>', ' | ', m.group(1), flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = html_module.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


def extract_us_car_seat_specs(tech_text):
    if not tech_text:
        return None, None
    min_m = CAR_SEAT_US_MIN_WEIGHT_RE.search(tech_text)
    max_m = CAR_SEAT_US_MAX_WEIGHT_RE.search(tech_text)
    if min_m and max_m:
        min_w, max_w = float(min_m.group(1)), float(max_m.group(1))
    else:
        # Some SKUs (boosters especially) don't have a single labelled
        # "Minimum/Maximum weight recommendation" line — fall back to the
        # spread across every "X lb" figure on the spec list (rear-facing/
        # forward-facing mode weights included).
        weights = [float(x) for x in CAR_SEAT_US_ANY_WEIGHT_RE.findall(tech_text)]
        if not weights:
            return None, None
        min_w, max_w = min(weights), max(weights)

    def fmt(n):
        return str(int(n)) if n == int(n) else str(n)

    seat_group = f"{fmt(min_w)}-{fmt(max_w)} lb"
    height_m = CAR_SEAT_US_MAX_HEIGHT_RE.search(tech_text)
    if height_m:
        seat_group += f', up to {fmt(float(height_m.group(1)))}"'

    # A car seat whose own spec sheet states a minimum weight this low is,
    # as a matter of the stated spec (not a guess), usable from a very
    # young newborn — full-term babies average ~5.5-8 lb, so a 4-5 lb
    # minimum is the seat manufacturer's own "from birth" threshold, the
    # same fact the UK AGE_BIRTH_RE regex looks for in prose form ("from
    # birth"/"newborn") just expressed here as a number instead of a word.
    age_min_months = 0 if min_w <= 5 else None
    return seat_group, age_min_months


def process_product(p):
    product_type = p.get("product_type", "")
    tags = p.get("tags", []) or []
    title = p.get("title", "")

    category, subcategory = detect_category(product_type, tags)
    if category is None:
        return None
    if category == "Pushchairs":
        subcategory = refine_pushchair_subcategory(product_type, tags, title)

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
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    search_text = f"{title} {description}"
    seat_group, is_isofix, is_isize = extract_car_seat_specs(search_text) if category == "Car Seats" else (None, None, None)
    if category == "Pushchairs":
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(search_text, subcategory)
    else:
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = (None, None, None, None)
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id":    f"babytrend-{handle}",
        "name":           title[:250],
        # Sub-brand (e.g. "Smart Steps") vs the parent "Baby Trend" — use
        # the storefront's own vendor field rather than hardcoding, same
        # as not every scraper in this repo assumes one brand per store.
        "brand":          p.get("vendor") or BRAND_DEFAULT,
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
        "age_min_months": age_min_months,
        "seat_group":     seat_group,
        "is_isofix":      is_isofix,
        "is_isize":       is_isize,
        "is_from_birth":    is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def enrich_car_seat_specs(products):
    car_seats = [p for p in products if p["category"] == "Car Seats"]
    print(f"Докачиваем Technical Details для {len(car_seats)} автокресел...")
    filled = 0
    for i, p in enumerate(car_seats, 1):
        tech_text = fetch_technical_details_text(p["product_url"])
        seat_group, age_min_months = extract_us_car_seat_specs(tech_text)
        if seat_group:
            p["seat_group"] = seat_group
            filled += 1
        if age_min_months is not None and p["age_min_months"] is None:
            p["age_min_months"] = age_min_months
        if i % 10 == 0:
            print(f"  {i}/{len(car_seats)}...")
        time.sleep(0.5)
    print(f"Спеки найдены для {filled}/{len(car_seats)} автокресел.")


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["availability"] == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    # Scoped to source_store AND market — same belt-and-braces as
    # scraper_silvercrossus.py, so this can never touch a UK row.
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
                age_min_months, seat_group, is_isofix, is_isize,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved,
                dimensions_cm, material,
                updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(market)s,
                %(age_min_months)s, %(seat_group)s, %(is_isofix)s, %(is_isize)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s,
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
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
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
    print("Скрапим Baby Trend US (Shopify products.json)")
    print("=" * 50)

    raw = get_all_products()
    print(f"Всего из API: {len(raw)}")

    products = [process_product(p) for p in raw]
    excluded = sum(1 for p in products if p is None)
    products = [p for p in products if p]
    print(f"После фильтрации (strollers/car seats/high chairs/playards): {len(products)}")
    print(f"Исключено (accessories/toys/вне охвата): {excluded}")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    enrich_car_seat_specs(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
