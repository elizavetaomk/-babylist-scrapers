from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import json
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.cybex-online.com"
DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

SOURCE_STORE = "Cybex UK"
BRAND_DEFAULT = "Cybex"

# Cybex is Salesforce Commerce Cloud (Demandware) — same platform as Bugaboo
# (see "crapper bugaboo.py"). Its sitemap_index.xml only lists 9 stale URLs
# (checked 2026-09-24), so — like Pramworld's BigCommerce catalogue — target
# category listing pages directly instead. Unlike Pramworld, each category
# page here renders its *entire* product grid server-side in one request (no
# ?start=/&sz= pagination needed — confirmed by comparing a plain fetch
# against a ?sz=200 override, identical count both times). Deliberately
# excludes Sport (bike trailers), Baby Carriers, Accessories and most of
# Home & Living (bouncer/rocker) — same "no cheap accessories, keep the
# high-ticket comparable categories" rule used across every other scraper.
CATEGORY_PATHS = {
    "/en/gb/car-seats/baby-car-seats/":        ("Car Seats", None),
    "/en/gb/car-seats/child-car-seats/":       ("Car Seats", None),
    "/en/gb/car-seats/toddler-car-seats/":     ("Car Seats", None),
    # Despite the name clash with the "no cheap accessories" rule above,
    # this path is entirely ISOFIX bases (Base G3/Base T) — real,
    # price-comparable standalone purchases, not clutter — so it gets its
    # own subcategory rather than the catch-all "Accessories" everything
    # else here deliberately excludes (found 2026-10-08).
    "/en/gb/car-seats/isofix-car-seat-base/":  ("Car Seats", "Base"),
    "/en/gb/prams-and-pushchairs/pushchairs/":         ("Pushchairs", None),
    "/en/gb/prams-and-pushchairs/double-pushchairs/":  ("Pushchairs", None),
    "/en/gb/prams-and-pushchairs/electric-pushchairs/": ("Pushchairs", None),
    "/en/gb/prams-and-pushchairs/travel-pushchairs/":  ("Pushchairs", None),
    "/en/gb/home-and-living/high-chair/":      ("High Chairs", None),
}

BUNDLE_KEYWORDS = ("bundle", "travel system", " + ", "set)")

# Cybex's own titles don't reliably say what a listing actually is — some
# standalone cot attachments for the Gazelle S say "Cot" in the name
# ("Gazelle S Cot - Moss Green"), others don't ("Gazelle S - Stormy Blue",
# same £229.95 accessory price as the ones that do say "Cot"). The
# description is the one place that's consistent: "Attach ... to your
# Gazelle S pushchair" (a real, standalone-buyable cot — tag Carrycots) vs
# "attach the fabrics to your Priam / e-Priam Frame" (a fabric/seat-pack
# that's useless without an existing frame you already own — not a
# comparable product at all, exclude). Found 2026-09-25: 7 of the former,
# 6 of the latter, via a user report on one mislabelled "Gazelle S Cot".
CARRYCOT_DESC_RE = re.compile(r"\battach\b.{0,40}\byour\b.{0,30}(pushchair|stroller)\b", re.IGNORECASE)
FRAME_ACCESSORY_DESC_RE = re.compile(r"\battach\b.{0,60}\byour\b.{0,30}\bframe\b", re.IGNORECASE)


def get_category_product_urls():
    """Each category page's product grid is rendered server-side in full —
    just regex the <a href="/en/gb/p/...html"> links straight off the page,
    same approach as Pramworld's parse_card()."""
    url_to_category = {}
    for path, mapped in CATEGORY_PATHS.items():
        r = requests.get(STORE_URL + path, headers=HEADERS, timeout=30)
        r.raise_for_status()
        urls = set(re.findall(r'href="(/en/gb/p/[a-z0-9.\-]+)"', r.text))
        print(f"  {path} -> {len(urls)} товаров")
        for u in urls:
            url_to_category.setdefault(u, mapped)
        time.sleep(1)
    return url_to_category


def resize_image(url):
    if not url:
        return url
    # Cybex's own CDN honours standard sw/sh resize params (no re-host
    # workaround needed, unlike Bugaboo's CDN which ignores them). Split on
    # the first "?" rather than regex-stripping "?sw="/"&sh=" in place — the
    # naive strip removed the URL's only "?" along with "?sw=", leaving the
    # remaining "&sm=fit&q=85&strip=false" params dangling with no leading
    # "?", then re-appended a *second* "?" at the very end instead of "&"
    # (found 2026-09-25 — every Cybex UK image was broken this way).
    base, _, query = url.partition("?")
    params = [p for p in query.split("&") if p and not p.startswith(("sw=", "sh="))]
    params.append("sw=600")
    params.append("sh=600")
    return f"{base}?{'&'.join(params)}"


def is_component_part(name):
    """Cybex's modular pushchairs (Gazelle S, Mios, Priam, e-Priam) sell the
    frame and the seat unit as separate purchasable listings alongside the
    complete pushchair — same category page, same site. A bare "Gazelle S
    Seat Unit - Stormy Blue" or "Priam Frame - Style Collection - Matt
    Black" is a spare/component, not a comparable complete product, so it
    shouldn't share a category with an actual pushchair (found 2026-09-25:
    14 of these had slipped into "Pushchairs"). Check only the base name
    before the first dash — "Balios S Lux - Almond Beige (Taupe Frame)" is
    a genuine complete pushchair that merely *describes* its frame colour
    parenthetically after the dash, so a bare "frame" substring anywhere in
    the full name would wrongly exclude it too."""
    base = re.split(r" - | – ", name, maxsplit=1)[0].strip().lower()
    if "seat unit" in base:
        return True
    if base.endswith("frame") or "frame style" in base:
        return True
    return False


def clean_description(text):
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text).strip()
    return text[:2000]


AGE_RANGE_LI_RE = re.compile(r'<li class="b-product_info-list_item">Age range:\s*([^<]+)</li>', re.IGNORECASE)


def fetch_product(path):
    """Returns a raw dict from one product page's JSON-LD, or None if the
    page has no Product schema (a handful of URLs are "configure your own
    bundle" pages with only WebPage/site-nav JSON-LD, not a fixed-price
    product — skip those rather than guessing a price)."""
    url = STORE_URL + path
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            return None
        blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', r.text, re.S)
        product = None
        for b in blocks:
            try:
                data = json.loads(b)
            except json.JSONDecodeError:
                continue
            graph = data.get("@graph", [data]) if isinstance(data, dict) else []
            for item in graph:
                if isinstance(item, dict) and item.get("@type") == "Product":
                    product = item
                    break
            if product:
                break
        if not product:
            return None

        offers = product.get("offers") or {}
        price = offers.get("price")
        if not price:
            return None

        availability_raw = (offers.get("availability") or "").lower()
        in_stock = "instock" in availability_raw

        images = product.get("image") or []
        image_urls = [
            resize_image(img.get("url") or img.get("contentUrl"))
            for img in images if isinstance(img, dict) and (img.get("url") or img.get("contentUrl"))
        ]

        sku = product.get("sku") or path.rstrip(".html").rsplit("/", 1)[-1]
        name = (product.get("name") or "").strip()
        if is_component_part(name):
            return None

        description = clean_description(product.get("description", ""))

        # Age range lives in the page's own spec list, not the JSON-LD
        # description above — found 2026-10-16: "Age range: From birth to
        # approx. 4 years" sits in a plain <li>, invisible to the JSON-LD
        # parsing this function otherwise relies on. Kept out of the
        # persisted `description` (would read as a stray fragment to a
        # reader) — only fed to the age/flag extractors below.
        age_range_match = AGE_RANGE_LI_RE.search(r.text)
        age_range_text = age_range_match.group(1) if age_range_match else ""

        return {
            "external_id":  f"cybex-{sku}",
            "name":         name[:250],
            "brand":        BRAND_DEFAULT,
            "source_store": SOURCE_STORE,
            "image_url":    image_urls[0] if image_urls else "",
            "images":       image_urls[:10],
            "image_hover_url": image_urls[1] if len(image_urls) > 1 else None,
            "product_url":  url,
            "category_url": url,
            "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "discount_type": "none",
            "price_current":  f"£{float(price):.2f}",
            "price_original": None,
            "currency":     offers.get("priceCurrency", "GBP"),
            "availability": "in_stock" if in_stock else "out_of_stock",
            "in_stock":     in_stock,
            "description":  description,
            "age_min_months": extract_age_min_months(f"{name} {description} {age_range_text}"),
            "weight_kg": extract_weight_kg(f"{name} {description} {age_range_text}"),
            "dimensions_cm": extract_dimensions_cm(f"{name} {description} {age_range_text}"),
            "material": extract_material(f"{name} {description} {age_range_text}"),
            "bundle_items": None,
            "_age_range_text": age_range_text,
        }
    except Exception as e:
        print(f"  Ошибка на {url}: {e}")
        return None


# Car Seats: same extraction added to scraper_pramworld.py 2026-10-07 — run
# against the raw retailer description at scrape time (before any AI
# rewrite might drop it), not the stored description, so this stays
# accurate even if the text gets replaced later. Category isn't known
# until fetch_all_products() maps the URL, so this runs there instead of
# inside fetch_product() itself.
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


# Age (months) — applies across every category, not just Car Seats, so
# (unlike extract_car_seat_specs) it runs inside fetch_product() itself,
# before category is even known. Kept narrow (requires "from", a "+", or
# parentheses around the number) so it never matches an unrelated "12
# months warranty"/"2 year guarantee" mention.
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


# The PRODUCT's own weight (chassis), never a child weight limit — see
# product-details.html's normalizeSpecs on the site for the full
# reasoning/validation.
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


def fetch_all_products(url_to_category, max_workers=10):
    products = []
    total = len(url_to_category)
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_product, path): path for path in url_to_category}
        for future in as_completed(futures):
            path = futures[future]
            result = future.result()
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{total}...")
            if result is None:
                continue
            desc = result.get("description") or ""
            category, subcategory = url_to_category[path]
            # Both regexes can match the SAME description — a genuine
            # carrycot's text is "Attach ... to your Gazelle S pushchair
            # frame", which contains "frame" right after "pushchair", so
            # it satisfies FRAME_ACCESSORY_DESC_RE too. Only exclude when
            # it's NOT also a carrycot match (found 2026-09-25: without
            # this guard, all 7 genuine carrycots got wrongly excluded).
            if (
                category == "Pushchairs"
                and FRAME_ACCESSORY_DESC_RE.search(desc)
                and not CARRYCOT_DESC_RE.search(desc)
            ):
                continue
            if subcategory is None and any(kw in result["name"].lower() for kw in BUNDLE_KEYWORDS):
                subcategory = "Bundle"
            # Cybex sells standalone carrycot accessories ("Priam Fold Lux
            # Carry Cot", "Mios/Coya Fold Lux Carry Cot") through the same
            # pushchairs category pages as complete pushchairs — a real,
            # comparable product, just needs the same subcategory used
            # elsewhere on the site for standalone carrycots (found
            # 2026-09-25: 12 of these had no subcategory at all).
            if category == "Pushchairs" and subcategory is None and (
                "carry cot" in result["name"].lower()
                or CARRYCOT_DESC_RE.search(desc)
            ):
                subcategory = "Carrycots"
            result["category"] = category
            result["subcategory"] = subcategory
            result["product_type"] = None
            if category == "Car Seats":
                seat_group, is_isofix, is_isize = extract_car_seat_specs(f"{result['name']} {desc}")
                result["seat_group"] = seat_group
                result["is_isofix"] = is_isofix
                result["is_isize"] = is_isize
            else:
                result["seat_group"] = None
                result["is_isofix"] = None
                result["is_isize"] = None
            if category == "Pushchairs":
                age_range_text = result.get("_age_range_text") or ""
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(f"{result['name']} {desc} {age_range_text}", subcategory)
                result["is_from_birth"] = is_from_birth
                result["is_one_hand_fold"] = is_one_hand_fold
                result["is_travel_system"] = is_travel_system
                result["is_cabin_approved"] = is_cabin_approved
            else:
                result["is_from_birth"] = None
                result["is_one_hand_fold"] = None
                result["is_travel_system"] = None
                result["is_cabin_approved"] = None
            products.append(result)
    return products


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
        print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, product_url, category_url,
                last_seen_at, category, subcategory, product_type, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, image_hover_url, age_min_months, weight_kg, dimensions_cm, material, bundle_items,
                seat_group, is_isofix, is_isize,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s, %(age_min_months)s, %(weight_kg)s, %(dimensions_cm)s, %(material)s, %(bundle_items)s,
                %(seat_group)s, %(is_isofix)s, %(is_isize)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, NOW()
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
                product_type    = CASE WHEN products.category_override THEN products.product_type ELSE EXCLUDED.product_type END,
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                dimensions_cm   = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material        = COALESCE(EXCLUDED.material, products.material),
                bundle_items    = COALESCE(EXCLUDED.bundle_items, products.bundle_items),
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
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
    print("Supabase: готово.")


def main():
    print("=" * 50)
    print("Парсим Cybex UK")
    print("=" * 50)

    url_to_category = get_category_product_urls()
    print(f"Всего уникальных товаров по категориям: {len(url_to_category)}")

    products = fetch_all_products(url_to_category)
    print(f"Успешно распарсено: {len(products)} товаров")

    for p in products:
        flag = "in_stock" if p["availability"] == "in_stock" else "out_of_stock"
        print(f"  [{flag}] {p['name']} — {p['price_current']} "
              f"({p['category']} / {p['subcategory'] or 'без подкатегории'})")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
