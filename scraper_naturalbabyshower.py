from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.naturalbabyshower.co.uk"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Natural Baby Shower"
BRAND_DEFAULT = "Natural Baby Shower"


def resize_shopify_image(url):
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


# Large multi-brand nursery retailer (Boori, Obaby, Tutti Bambini, Ergobaby,
# Elvie and others), 6,693 products across 286 distinct Shopify product_type
# values — far broader than BabyList's scope (clothing, dolls, audio-story
# players, scooters, ride-ons...). PRODUCT_TYPE_MAP only lists the ones
# mapping to a real BabyList category; everything else (clothing, toys not
# already covered by an existing site category, generic pushchair/car-seat
# accessories like liners/raincovers/adapters/cupholders/parasols) is
# deliberately left out and skipped, matching the site-wide policy against
# cataloguing cheap accessories nobody price-compares (2026-09-21).
PRODUCT_TYPE_MAP = {
    # Pushchairs / travel systems
    "Strollers":                ("Pushchairs", None),
    "Travel Systems":           ("Pushchairs", "Bundle"),
    "Stroller Bundles":         ("Pushchairs", "Bundle"),
    "Stroller Bundle Boxes":    ("Pushchairs", "Bundle"),
    "Carrycots":                ("Pushchairs", "Carrycots"),
    "Footmuffs":                ("Pushchairs", "Footmuffs"),
    "Pramsuits":                ("Pushchairs", "Footmuffs"),
    "Car Seat Footmuffs":       ("Pushchairs", "Footmuffs"),

    # Car seats
    "Car Seats":                ("Car Seats", None),
    "Car Seat Bases":           ("Car Seats", "Base"),
    "Car Seat Kits":            ("Car Seats", None),

    # Baby carriers
    "Baby Carriers":            ("Baby Carriers", None),

    # Travel cots
    "Travel Cots":              ("Travel Cots", None),

    # High chairs
    "Highchairs":               ("High Chairs", None),
    "Feeding Chairs":           ("High Chairs", None),

    # Baby monitors
    "Baby Monitors":            ("Baby Monitors", None),

    # Kids furniture
    "Cot Beds":                 ("Kids Furniture", "Cribs & Cots"),
    "Cribs":                    ("Kids Furniture", "Cribs & Cots"),
    "Bedside Cribs":            ("Kids Furniture", "Bedside Cribs"),
    "Moses Baskets":            ("Kids Furniture", "Moses Baskets"),
    "Mattresses":               ("Kids Furniture", "Crib Bedding"),
    "Mattress Protectors":      ("Kids Furniture", "Crib Bedding"),
    "Sheets":                   ("Kids Furniture", "Crib Bedding"),
    "Bedding Sets":             ("Kids Furniture", "Crib Bedding"),
    "Cot Bumpers":              ("Kids Furniture", "Crib Bedding"),
    "Wardrobes":                ("Kids Furniture", "Wardrobes"),
    "Changing Units":           ("Kids Furniture", "Changing Tables & Dressers"),
    "Junior Beds":              ("Kids Furniture", "Toddler Beds"),
    "Baby Nests":                ("Kids Furniture", "Crib Accessories"),
    "Sleeping Bags":            ("Kids Furniture", "Sleep & Bedding"),
    "Sleepsack Swaddles":       ("Kids Furniture", "Sleep & Bedding"),
    "Swaddling Wraps":          ("Kids Furniture", "Sleep & Bedding"),
    "Muslin Wraps":             ("Kids Furniture", "Sleep & Bedding"),
    "Blankets":                 ("Kids Furniture", "Sleep & Bedding"),
    "Night Lights":             ("Kids Furniture", "Nursery Decor"),

    # Play & development
    "Baby Bouncers":            ("Play & Development", "Rockers & Bouncers"),
    "Rockers":                  ("Play & Development", "Rockers & Bouncers"),
    "Play Mats":                ("Play & Development", "Playmat"),
    "Play Gyms":                ("Play & Development", "Playmat"),
    "Tummy Time Toys":          ("Play & Development", "Tummy Time"),
    "Comforters":               ("Play & Development", "Comforters"),
    "Books":                    ("Play & Development", "Book"),
    "Outdoor Play":             ("Play & Development", "Outdoor Play"),

    # Nursing & feeding
    "Breast Pumps":             ("Nursing & Feeding", "Breastfeeding"),
    "Nursing Pillows":          ("Nursing & Feeding", "Nursing Pillows"),
    "Nursing Covers":           ("Nursing & Feeding", "Breastfeeding"),
    "Breast Pads":              ("Nursing & Feeding", "Breastfeeding"),
    "Muslin Squares":           ("Nursing & Feeding", "Muslin Squares"),
    "Baby Bottles":             ("Nursing & Feeding", "Feeding Bottles"),
    "Drinking Bottles":         ("Nursing & Feeding", "Feeding Bottles"),
    "Bottle Warmers":           ("Nursing & Feeding", "Sterilisers"),
    "Teethers":                 ("Nursing & Feeding", "Teethers"),
    "Pacifiers":                ("Nursing & Feeding", "Soothers"),
    "Pacifier Clips":           ("Nursing & Feeding", "Soothers"),
    "Pacifier Holders":         ("Nursing & Feeding", "Soothers"),
    "Cutlery":                  ("Nursing & Feeding", "Feeding Sets"),
    "Feeding Sets":             ("Nursing & Feeding", "Feeding Sets"),
    "Plates":                   ("Nursing & Feeding", "Feeding Sets"),
    "Bowls":                    ("Nursing & Feeding", "Feeding Sets"),
    "Cups":                     ("Nursing & Feeding", "Feeding Sets"),
    "Sippy Cups":               ("Nursing & Feeding", "Feeding Sets"),
    "Food Storage":             ("Nursing & Feeding", None),
    "Bibs":                     ("Nursing & Feeding", "Bibs"),

    # Bathtime & changing
    "Changing Mats":            ("Bathtime & Changing", "Changing Mats"),
    "Travel Changing Mats":     ("Bathtime & Changing", "Changing Mats"),
    "Baths":                    ("Bathtime & Changing", "Baby Baths"),
    "Bath Toys":                ("Bathtime & Changing", "Bath Toys"),
    "Bath Towels":              ("Bathtime & Changing", "Hooded Towels"),
    "Potties":                  ("Bathtime & Changing", "Potty Training"),

    # Bags & storage
    "Changing Bags":            ("Bags & Storage", "Changing Bags"),
    "Stroller Organisers":      ("Bags & Storage", "Stroller Organizers"),
}

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
    "naturalbabyshower.co.uk", "natural baby shower",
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


# Pushchair feature extraction — same text-mining approach as
# extract_car_seat_specs() above, for the "Pushchair features" filter
# (Suitable from birth / Travel system compatible / One-hand fold) added
# 2026-10-15. Standalone carrycots/footmuffs are excluded — a claim like
# "this pushchair is suitable from birth" doesn't apply to an accessory
# sold on its own.
PUSHCHAIR_FROM_BIRTH_RE = re.compile(
    r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*(?:lie\s*flat|recline)',
    re.IGNORECASE
)
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE
)
# Cabin-approved used to be its own Pushchairs subcategory, but it's an
# orthogonal feature (a cabin-approved pushchair is still a single
# pushchair, not a distinct form factor the way three-wheeled/jogging/
# twin are) — moved to a Pushchair-features flag 2026-10-15.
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


# Age (months) — applies across every category, not just Car Seats, so it's
# deliberately not gated the way extract_car_seat_specs() is. Kept narrow
# (requires "from", a "+", or parentheses around the number) so it never
# matches an unrelated "12 months warranty"/"2 year guarantee" mention.
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bage\s*suitability:?\s*(?:birth|newborn)\b|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
# Structured "Age Suitability: X months" spec rows (Mamas & Papas product
# pages, found 2026-10-15) state an explicit non-birth age where the old
# prose-only regexes above had nothing to match — a real negative signal
# (this product is NOT from birth), not just an unknown.
AGE_SUITABILITY_MONTHS_RE = re.compile(r'age\s*suitability:?\s*(\d{1,2})\s*months?', re.IGNORECASE)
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


# Age range here lives in a Shopify metafield ("Key Features"/"Specs" bullet
# list) that the bulk /products.json endpoint's body_html does NOT include —
# confirmed 2026-10-15 by diffing a live product page against its own .json
# response, where "Suitable from birth to 22kg" was present on the page but
# absent from body_html entirely. Same extra-request-per-product pattern as
# Pramworld's live #prodDesc fetch, just against a different block.
METAFIELD_RICH_TEXT_RE = re.compile(r'<div class="metafield-rich_text_field">(.*?)</div>', re.DOTALL)

# The PRODUCT's own weight (chassis), never a child weight limit — see
# product-details.html's normalizeSpecs on the site for the full
# reasoning/validation. Same metafield block already fetched for age
# above, so this piggybacks on that request rather than adding a new one.
WEIGHT_PRODUCT_RE = re.compile(r'\bproduct\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_WEIGHS_RE = re.compile(r'\bweigh(?:s|ing)?\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_LIGHT_AT_RE = re.compile(r'\b(?:ultra-?light|lightweight)\s+at\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_CHASSIS_RE = re.compile(r'\bchassis\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_FRAME_RE = re.compile(r'\bframe\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_UNIT_RE = re.compile(r'\bunit\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_RE = re.compile(r'\bweight\s*:\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_EXCLUDE_RE = re.compile(r'(suitab|\bmax|\bchild)', re.IGNORECASE)


def extract_weight_kg(text):
    if not text:
        return None
    for rx in (WEIGHT_PRODUCT_RE, WEIGHT_WEIGHS_RE, WEIGHT_LIGHT_AT_RE,
               WEIGHT_CHASSIS_RE, WEIGHT_FRAME_RE, WEIGHT_UNIT_RE):
        m = rx.search(text)
        if m:
            return float(m.group(1))
    m = WEIGHT_BARE_RE.search(text)
    if m:
        before = text[max(0, m.start() - 25):m.start()]
        if not WEIGHT_BARE_EXCLUDE_RE.search(before):
            return float(m.group(1))
    return None


# The PRODUCT's own physical size (L x W (x H), in cm) — already-formatted
# display string, same reasoning/pattern as extract_weight_kg above.
DIM3_RE = re.compile(
    r'(?:[LW]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(?:[WD]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(?:H\s*)?(\d{2,3}(?:\.\d+)?)\s*cm\b',
    re.IGNORECASE)
DIM2_RE = re.compile(
    r'(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(\d{2,3}(?:\.\d+)?)\s*cm\b',
    re.IGNORECASE)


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

# The PRODUCT's own primary material — shared priority chain across every
# category (not just textiles), same reasoning/validation as the site's
# extractMaterialExtended (product-details.html). A word preceded by a
# negation ("plastic-free", "0% plastic", "avoiding plastic") describes
# what the product is NOT — found on a stainless-steel feeding spoon whose
# copy said "avoiding plastic means no risk for BPA...", which a naive
# word-match wrongly labelled "Plastic". "cotton wool" is a set phrase
# (absorbent cotton balls) almost always used as a comparison baseline
# ("more effective than cotton wool"), not a claim about this product's
# own material — handled as a special case so it falls through to Cotton
# instead of matching Wool.
MATERIAL_PATTERNS = [
    (re.compile(r'organic cotton', re.IGNORECASE), 'Organic Cotton'),
    (re.compile(r'faux leather', re.IGNORECASE), 'Faux Leather'),
    (re.compile(r'stainless steel', re.IGNORECASE), 'Stainless Steel'),
    (re.compile(r'leather', re.IGNORECASE), 'Leather'),
    (re.compile(r'bamboo', re.IGNORECASE), 'Bamboo'),
    (re.compile(r'terry', re.IGNORECASE), 'Terry Cotton'),
    (re.compile(r'muslin', re.IGNORECASE), 'Muslin'),
    (re.compile(r'corduroy', re.IGNORECASE), 'Corduroy'),
    (re.compile(r'velvet', re.IGNORECASE), 'Velvet'),
    (re.compile(r'fleece', re.IGNORECASE), 'Fleece'),
    (re.compile(r'canvas', re.IGNORECASE), 'Canvas'),
    (re.compile(r'linen', re.IGNORECASE), 'Linen'),
    (re.compile(r'jersey', re.IGNORECASE), 'Jersey Cotton'),
    (re.compile(r'wool', re.IGNORECASE), 'Wool'),
    (re.compile(r'cotton', re.IGNORECASE), 'Cotton'),
    (re.compile(r'silicone', re.IGNORECASE), 'Silicone'),
    (re.compile(r'\bwood(en)?\b', re.IGNORECASE), 'Wood'),
    (re.compile(r'plush', re.IGNORECASE), 'Plush'),
    (re.compile(r'polyester', re.IGNORECASE), 'Polyester'),
    (re.compile(r'plastic', re.IGNORECASE), 'Plastic'),
]
MATERIAL_NEGATION_RE = re.compile(
    r'(no|not|non[- ]|without|free\s+from|free\s+of|avoid(?:ing|s)?|excludes?|0\s*%|zero)\s*$',
    re.IGNORECASE)


def extract_material(text):
    if not text:
        return None
    for rx, label in MATERIAL_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        if label == 'Wool' and re.search(r'cotton\s*$', text[max(0, m.start() - 10):m.start()], re.IGNORECASE):
            continue
        before = text[max(0, m.start() - 25):m.start()]
        if MATERIAL_NEGATION_RE.search(before):
            continue
        after_start = m.end()
        if re.match(r'^[- ]free\b', text[after_start:after_start + 6], re.IGNORECASE):
            continue
        return label
    return None


def fetch_pushchair_age(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        blocks = METAFIELD_RICH_TEXT_RE.findall(r.text)
        if not blocks:
            return None
        text = re.sub(r'<[^>]+>', ' ', ' '.join(blocks))
        text = re.sub(r'\s+', ' ', text).strip()
        age = extract_age_min_months(text)
        weight = extract_weight_kg(text)
        if age is None and weight is None:
            return None
        return {"age_min_months": age, "weight_kg": weight}
    except Exception:
        return None


def enrich_pushchair_age(products, max_workers=10):
    targets = [
        p for p in products
        if p["availability"] == "in_stock" and p["category"] == "Pushchairs"
        and p.get("subcategory") not in PUSHCHAIR_ACCESSORY_SUBCATS
        and (p.get("age_min_months") is None or p.get("weight_kg") is None)
    ]
    if not targets:
        return
    print(f"Тянем Age/Weight для {len(targets)} колясок...")
    url_to_product = {p["product_url"]: p for p in targets if p.get("product_url")}
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_pushchair_age, url): url for url in url_to_product}
        for future in as_completed(futures):
            url = futures[future]
            result = future.result()
            if result:
                p = url_to_product[url]
                if result["age_min_months"] is not None:
                    p["age_min_months"] = result["age_min_months"]
                if result["weight_kg"] is not None:
                    p["weight_kg"] = result["weight_kg"]
                found += 1
    print(f"Age/Weight найдены для {found} из {len(targets)} колясок")


# Add-on options sold inside one listing at different prices ("No Base" /
# "With Base", "No Mattress" / "Pocket Sprung Mattress"). Kept as one product,
# the listing compared the cheapest option against other stores but took its
# RRP from the dearer bundle, and the bundle itself was never comparable.
# Each priced option now becomes its own product. The cheapest keeps the
# original title and external_id, so it still matches other stores' standalone
# listings and existing links/favourites keep working. Only single-option
# listings are split; colour x base grids stay one product.
ADDON_OPTION_RE = re.compile(r"\b(base|mattress)\b", re.I)


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def split_addon_variants(p):
    variants = p.get("variants", [])
    options = p.get("options", [])
    if len(variants) < 2 or len(options) != 1 or not ADDON_OPTION_RE.search(options[0].get("name", "")):
        return [p]
    if len({v.get("price") for v in variants}) < 2:
        return [p]
    pool = [v for v in variants if v.get("available")] or variants
    cheapest = min(pool, key=lambda v: float(v.get("price") or 1e9))
    out = []
    for v in variants:
        q = dict(p)
        q["variants"] = [v]
        q["_variant_id"] = v.get("id")
        if v is cheapest:
            q["_id_suffix"] = ""
        else:
            q["title"] = f"{p.get('title', '')} - {v.get('title', '')}"
            q["_id_suffix"] = "--" + slugify(v.get("title", ""))
        img = (v.get("featured_image") or {}).get("src")
        if img:
            q["images"] = [{"src": img}] + [i for i in p.get("images", []) if i.get("src") != img]
        out.append(q)
    return out


# Standalone carrycot / Moses basket stands are accessories, not products
# worth comparing (user, 2026-12-15: "такие товары нам не нужны" about a
# Noordi Carrycot Stand filed under Pushchairs > Carrycots). Sets that
# include the basket/carrycot ("Moses Basket & Stand", "... with Rocking
# Stand", "Stand Set/Bundle") are real products and stay.
STAND_ONLY_RE = re.compile(r"\b(?:carry\s*cot|bassinet|moses(?:\s+basket)?)\s+(?:rocking\s+|folding\s+)?stand\b|\bmistand\b|\bcar\s*seat\s+stand\b", re.IGNORECASE)
STAND_COMBO_RE = re.compile(
    r"\b(?:basket|carry\s*cot|bassinet|crib)\s*(?:&|\+|and)\s*(?:\w+\s+)?stand\b"
    r"|\bstand\s+(?:set|bundle)\b|\bwith\s+(?:a\s+|rocking\s+|folding\s+)?stand\b",
    re.IGNORECASE,
)


def is_stand_only(title):
    return bool(STAND_ONLY_RE.search(title or "")) and not STAND_COMBO_RE.search(title or "")


def process_product(p):
    product_type = p.get("product_type", "")

    if product_type not in PRODUCT_TYPE_MAP:
        return None

    category, subcategory = PRODUCT_TYPE_MAP[product_type]

    title = p.get("title", "")
    if is_stand_only(title):
        return None

    # Natural Baby Shower's own "Feeding Chairs" Shopify product_type lumps
    # real baby highchairs (Stokke Tripp Trapp, CYBEX, KAOS KLAPP...) in
    # with parent-sized nursing/rocking/glider chairs (CuddleCo Etta,
    # Obaby Madison/Denver/Savannah, Gaia Serena/Lyra/Hera, Tutti Bambini
    # Oscar/Harper) — the retailer's own taxonomy doesn't distinguish them,
    # so trusting product_type alone put a nursing chair under "High
    # Chairs" (found 2026-11-10, user spotted a CuddleCo "Cuddle Chair"
    # miscategorized). Every real highchair in this feed says so in its own
    # title ("Highchair"/"High Chair"); the mismatched ones instead say
    # Nursing/Rocking/Feeding/Cuddle/Glider/Recliner Chair — route those to
    # the same Kids Furniture > Nursing Chairs bucket every other store's
    # nursing chairs already use (Mamas & Papas, CuddleCo direct, Samuel
    # Johnston, Silver Cross).
    if category == "High Chairs" and "highchair" not in title.lower().replace(" ", "") \
       and re.search(r"\b(nursing|rocking|glider|recliner|cuddle|feeding)\s+chair\b", title, re.IGNORECASE):
        category, subcategory = "Kids Furniture", "Nursing Chairs"

    handle = p.get("handle", "")
    vendor = p.get("vendor", "") or BRAND_DEFAULT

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
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    seat_group, is_isofix, is_isize = extract_car_seat_specs(f"{title} {description}") if category == "Car Seats" else (None, None, None)
    is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(f"{title} {description}", subcategory) if category == "Pushchairs" else (None, None, None, None)

    # Subcategory detection from name + seat_group
    if category == "Car Seats" and subcategory is None:
        t, sg = title.lower(), (seat_group or "").lower()
        # Slash-format all-in-one: Group 0+/1/2/3
        if re.search(r'group\s+0\+?/1/2/3', sg):
            subcategory = "All-in-One"
        # Slash-format booster: Group 1/2/3 or Group 2/3
        elif re.search(r'group\s+[12]/[23]', sg):
            subcategory = "Booster Seats"
        # Slash-format convertible: Group 0+/1
        elif re.search(r'group\s+0\+?/1$', sg):
            subcategory = "Convertible"
        # Dash/en-dash group notation
        elif re.search(r'group\s+0', sg) or re.search(r'\binfant\b|\bgroup 0\b|\bnewborn.*carrier\b|\b0\+', t):
            subcategory = "Infant Car Seats"
        elif re.search(r'group\s+[12][-–/][23]|group\s+2[-–/]3', sg) \
             or re.search(r'\bbooster\b|\bgroup [12][-–][23]\b|\bgroup 2[-–][23]\b', t):
            subcategory = "Booster Seats"
        # Height-range seat_group: 100cm+ start → Booster
        elif re.search(r'^1[0-9][0-9]-', sg) or re.search(r'^7[0-9]-', sg):
            subcategory = "Booster Seats"
        # Height-range: 40-45cm start, short end (≤90cm) → Infant
        elif re.search(r'^4[0-5]-[6-8][0-9]cm', sg) and not re.search(r'^4[0-5]-[1-9][0-9][0-9]', sg):
            subcategory = "Infant Car Seats"
        # Height-range: 40-45cm start, long end (100cm+) → All-in-One
        elif re.search(r'^4[0-5]-[1-9][0-9][0-9]', sg):
            subcategory = "All-in-One"
        # Height-range: 61cm start → Convertible
        elif re.search(r'^6[0-9]-', sg):
            subcategory = "Convertible"
        # Name-based patterns
        elif re.search(r'\ball[\s-]in[\s-]all\b|\ball\s+stages\b', t):
            subcategory = "All-in-One"
        elif re.search(r'\b360\b', t):
            subcategory = "All-in-One"
        elif re.search(r'\bconvertible\b|\bextended rear\b|\berf\b|\bminikid\b|\bmovekid\b', t):
            subcategory = "Convertible"
    elif category == "High Chairs" and subcategory is None:
        t = title.lower()
        if re.search(r'\bbooster\b', t):
            subcategory = "Booster Seats"
        elif re.search(r'\bhook[\s-]on\b|\bclip[\s-]on\b|\btable\s+high\b', t):
            subcategory = "Hook-On Chairs"
        elif re.search(r'\bportable\b', t):
            subcategory = "Portable High Chairs"
        else:
            subcategory = "Standard High Chairs"
    elif category == "Baby Carriers" and subcategory is None:
        t = title.lower()
        if re.search(r'\bring\s+sling\b', t):
            subcategory = "Ring Slings"
        elif re.search(r'\bwrap\b|\bstretchy\b', t):
            subcategory = "Wraps & Slings"
        elif re.search(r'\bhip\b', t):
            subcategory = "Hip Carriers"
        else:
            subcategory = "Structured Carriers"

    age_min_months = extract_age_min_months(f"{title} {description}")
    weight_kg = extract_weight_kg(f"{title} {description}")
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    return {
        "external_id":    f"naturalbabyshower-{handle}{p.get('_id_suffix', '')}",
        "name":           title[:250],
        "brand":          vendor[:100],
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "product_url":    f"{STORE_URL}/products/{handle}" + (f"?variant={p['_variant_id']}" if p.get("_variant_id") else ""),
        "category_url":   f"{STORE_URL}/collections/all",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "GBP",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "age_min_months": age_min_months,
        "weight_kg":      weight_kg,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
        "seat_group":     seat_group,
        "is_isofix":      is_isofix,
        "is_isize":       is_isize,
        "is_from_birth":    is_from_birth,
        "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system,
        "is_cabin_approved": is_cabin_approved,
        "images":         all_images,
        # Found 2026-11-09 (user noticed hover-swap not working on this
        # store's cards): Shopify's own product.json already returns every
        # image in all_images — just never got surfaced into its own
        # column before, even though catalog.html's card hover-swap reads
        # image_hover_url specifically, not the images array.
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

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
                seat_group, is_isofix, is_isize, is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, age_min_months, weight_kg, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s,
                %(seat_group)s, %(is_isofix)s, %(is_isize)s, %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, %(age_min_months)s, %(weight_kg)s, %(dimensions_cm)s, %(material)s, NOW()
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
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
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
    print("Парсим Natural Baby Shower")
    print("=" * 50)

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    skipped = 0
    for raw in raw_products:
        for p in split_addon_variants(raw):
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
    enrich_pushchair_age(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
